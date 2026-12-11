"""Review queue API — matcher proposals for human review.

TWO sources, auto-selected per request:
  * LIVE (preferred): the `match_proposals` table written by
    scripts/run_orphans.py — the production cascade over the IG orphans (top-8
    ranked proposals per orphan, per-layer evidence, the orphan's decision).
    The table travels inside attribution.db via the normal DB-sync runbook;
    its media pack is a flat directory of jpgs (REVIEW_MEDIA_DIR, default
    var/review_media locally, /data/review_media hosted) synced separately.
  * FIXTURES (fallback, and the permanent test bed): the pilot set under
    tests/fixtures/pilot/ (REVIEW_FIXTURE_DIR to override), re-scored through
    matcher.match_orphan on every fresh process.

The AGREEMENT signal (embedding top-1 == the residue vision pick) is surfaced
as corroborating evidence on a proposal card — by decision it is NEVER an
auto-confirm tier here, even though the matcher core accepts on it: the queue
re-ranks nothing, it only explains. Accept is the dashboard's second write
path: confirm-before-write (preview resolves the full plan, accept re-resolves
and 422s unless ready), MEMBER-TIER behind WRITE_ENABLED (flattened 2026-06-11
— audit stamps replaced the admin gate: accepts record accepted_by_user/
accepted_at on match_proposals, dismissals record dismissed_by). It sets the
orphan ticket's Live Link via ingest.clickup_write.set_live_link with
read-back verification.
"""
from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from matcher import PHASH_TAU, FixtureThumbnailSource, NpzEmbeddingProvider, RecordedHookSignals, match_orphan
from web import credit

_DEFAULT_FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "pilot"
_DEFAULT_MEDIA = Path(__file__).resolve().parent.parent / "var" / "review_media"
_IMAGE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*\.jpg$")
# Drive file/folder id shape (the thumbnail proxy accepts nothing else — no paths).
_DRIVE_ID = re.compile(r"^[A-Za-z0-9_-]{10,}$")
_TOP_PROPOSALS = 8

_cache: dict[str, Any] = {}  # one matcher run per process; fixtures are immutable

# Permalink-domain fallback for the mirror row's platform (candidate_post_id's
# '<platform>:' prefix is preferred; this catches prefix-less legacy rows).
_DOMAIN_PLATFORMS = (
    ("facebook.com", "facebook"), ("instagram.com", "instagram"),
    ("tiktok.com", "tiktok"), ("youtube.com", "youtube"), ("youtu.be", "youtube"),
    ("threads", "threads"), ("linkedin.com", "linkedin"),
    ("x.com", "x"), ("twitter.com", "x"),
)


def _candidate_platform(candidate_post_id: Optional[str],
                        permalink: Optional[str]) -> str:
    """The accepted candidate's platform, for the write-through mirror row.
    Post ids follow the ingest's '<platform>:<...>' convention; the permalink
    domain is the fallback; 'instagram' last (the queue's original platform —
    the hardcoded default that mislabeled FB accepts before this resolver)."""
    pid = (candidate_post_id or "")
    if ":" in pid:
        prefix = pid.split(":", 1)[0].strip().lower()
        if prefix:
            return prefix
    link = (permalink or "").lower()
    for domain, platform in _DOMAIN_PLATFORMS:
        if domain in link:
            return platform
    return "instagram"


def _fixture_dir() -> Path:
    return Path(os.environ.get("REVIEW_FIXTURE_DIR") or _DEFAULT_FIXTURES)


def _media_dir() -> Path:
    return Path(os.environ.get("REVIEW_MEDIA_DIR") or _DEFAULT_MEDIA)


# Proposal evidence snapshotted INTO the dismissal row at dismiss time. The
# calibration loop reads rejects from here: the live join to match_proposals is
# NOT durable (run_title_orphans/run_fb_orphans delete unstamped rows on
# re-runs, and they cannot see this state file), so a dismissal must carry its
# own tier/band/method context or the reject side of precision rots.
_DISMISS_CTX_COLUMNS = (
    ("ctx_decision", "TEXT"),        # match | abstain (the case decision)
    ("ctx_tier", "TEXT"),            # accepted_by: phash|agreement|title_exact|title_strong
    ("ctx_method", "TEXT"),          # NULL = visual cascade, 'text' = title matcher
    ("ctx_confidence", "TEXT"),
    ("ctx_rank", "INTEGER"),
    ("ctx_matched", "INTEGER"),      # 1 = this candidate WAS the case's match
    ("ctx_cosine", "REAL"),
    ("ctx_text_score", "REAL"),
    ("ctx_phash_distance", "INTEGER"),
    ("ctx_tau", "INTEGER"),
    ("ctx_abstain_reason", "TEXT"),
    ("ctx_platform", "TEXT"),
    ("ctx_orphan_title", "TEXT"),
)


def _state_conn() -> sqlite3.Connection:
    """Review-workflow state (proposal dismissals) in its OWN sqlite file inside
    the media dir — deliberately NOT attribution.db: the data DB is query_only in
    this process and gets wholesale-replaced by the manual sync runbook, while
    review state must survive every sync. Never exposed by the image endpoint
    (its allowlist regex only serves .jpg)."""
    path = _media_dir() / "review_state.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS dismissals ("
        " orphan_content_id  TEXT NOT NULL,"
        " candidate_media_id TEXT NOT NULL,"
        " dismissed_at       TEXT NOT NULL,"
        " dismissed_by       TEXT,"
        " PRIMARY KEY (orphan_content_id, candidate_media_id))")
    # lazy migration — state files created before the audit / context columns
    for col, typ in (("dismissed_by", "TEXT"),) + _DISMISS_CTX_COLUMNS:
        try:
            conn.execute(f"ALTER TABLE dismissals ADD COLUMN {col} {typ}")
        except sqlite3.OperationalError:
            pass
    return conn


def _dismiss_context(db_conn: Callable, orphan_id: str,
                     candidates: list) -> dict[str, tuple]:
    """Per-candidate context tuple (ordered like _DISMISS_CTX_COLUMNS) for the
    dismissal snapshot. Best-effort: a fixture case, an absent table, or any DB
    error yields no context — the dismissal itself is never blocked on this."""
    out: dict[str, tuple] = {}
    try:
        with db_conn() as conn:
            ph = ",".join("?" * len(candidates))
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM match_proposals "
                "WHERE orphan_content_id = ? AND candidate_media_id IN (" + ph + ")",
                [orphan_id, *candidates])]
            platform: dict[str, Optional[str]] = {}
            post_ids = [r["candidate_post_id"] for r in rows if r.get("candidate_post_id")]
            if post_ids:
                try:  # posts may be absent (test DBs seed proposals only)
                    ph2 = ",".join("?" * len(post_ids))
                    platform = {r["post_id"]: r["platform"] for r in conn.execute(
                        f"SELECT post_id, platform FROM posts WHERE post_id IN ({ph2})",
                        post_ids)}
                except sqlite3.Error:
                    platform = {}
            for r in rows:
                out[r["candidate_media_id"]] = (
                    r.get("decision"), r.get("accepted_by"), r.get("method"),
                    r.get("confidence"), r.get("rank"),
                    1 if r.get("candidate_media_id") == r.get("matched_candidate_id") else 0,
                    r.get("cosine"), r.get("text_score"), r.get("phash_distance"),
                    r.get("tau"), r.get("abstain_reason"),
                    platform.get(r.get("candidate_post_id")), r.get("orphan_title"))
    except (HTTPException, sqlite3.Error):
        return {}
    return out


def _dismissals() -> dict[str, set]:
    try:
        with _state_conn() as conn:
            out: dict[str, set] = {}
            for r in conn.execute("SELECT orphan_content_id, candidate_media_id FROM dismissals"):
                out.setdefault(r["orphan_content_id"], set()).add(r["candidate_media_id"])
            return out
    except sqlite3.Error:
        return {}


def _dismissal_meta() -> dict[str, dict]:
    """Who dismissed each case, and when (the latest stamp per orphan) — the
    audit line the UI renders next to the dismissed state."""
    try:
        with _state_conn() as conn:
            out: dict[str, dict] = {}
            for r in conn.execute(
                "SELECT orphan_content_id, MAX(dismissed_at) AS at, dismissed_by AS by_ "
                "FROM dismissals GROUP BY orphan_content_id"
            ):
                out[r["orphan_content_id"]] = {"at": r["at"], "by": r["by_"]}
            return out
    except sqlite3.Error:
        return {}


def claimed_by_other_ticket(conn, permalink: str, orphan_id: str) -> Optional[str]:
    """The candidate-availability guard, SHARED by every accept entrance (the review
    queue's accept and the suggestions affirm). Returns the error message, or None.

    The same published post can sit in MANY cases' shortlists (visual + text tiers
    and the suggestion pass share one candidate inventory), and a proposal goes
    stale the moment another ticket claims the post. A second accept would silently
    steal the mirrored posts row (make_post_id keys on the permalink; the upsert's
    content_id is last-writer-wins) and ownership would oscillate on every later
    sync. Re-checked HERE, at accept time, by identity key — the one chokepoint
    every tier and every staleness path goes through. One function: copying this
    into a second entrance is exactly the drift the live-link work exists to remove."""
    from web.api import post_key  # noqa: PLC0415 - lazy: api imports review
    key = post_key(permalink) or permalink
    for r in conn.execute(
        "SELECT content_id, permalink FROM posts "
        "WHERE source = 'clickup' AND permalink IS NOT NULL "
        "  AND content_id IS NOT NULL AND content_id <> ?",
        (orphan_id,),
    ):
        if (post_key(r["permalink"]) or r["permalink"]) == key:
            return (f"this post is already linked to another ticket "
                    f"(content {r['content_id']}) — accepting would steal "
                    f"its attribution; dismiss this proposal instead")
    return None


def _month_label(date_done: Optional[str]) -> Optional[str]:
    if not date_done or len(date_done) < 7:
        return None
    months = ("January", "February", "March", "April", "May", "June", "July",
              "August", "September", "October", "November", "December")
    try:
        return f"{months[int(date_done[5:7]) - 1]} {date_done[:4]}"
    except (ValueError, IndexError):
        return None


_CTX_BLANK = {"month": None, "editor_credit": None, "orphan_drive_url": None,
              "platform": None, "title_hook": None}


def _title_hooks(conn, orphan_ids: list) -> dict[str, Optional[str]]:
    """content.title_hook per orphan — the text tier's similarity key, which its
    review pane compares against the caption. Its own try/except: title_hook is a
    migrated column, and a DB predating the migration must not blank the rest of
    the orphan context."""
    try:
        marks = ",".join("?" * len(orphan_ids))
        return {r["content_id"]: r["title_hook"] for r in conn.execute(
            f"SELECT content_id, title_hook FROM content WHERE content_id IN ({marks})",
            orphan_ids)}
    except sqlite3.Error:
        return {}


def _orphan_context(db_conn: Callable, orphan_ids: list) -> dict[str, dict]:
    """month + the resolved editor credit + the ticket's Drive asset URL per
    orphan (whose attribution an accept updates).

    The editor credit is resolved with web.credit's strict precedence
    (assignee -> Ideator -> asset-drop) across the ticket's task-id siblings —
    an orphan IS the Drive-asset content row, whose credit lives on the sibling
    `clickup:<id>` row, so reading the orphan's own row alone (the old bug)
    missed real assignees. The Drive-OWNER last-resort tier is NOT done here —
    it is a network call the case endpoint adds only when this is None. The
    Drive URL is the cascade-time source_drive_url already on the content row
    (local read, no fetch); None when the orphan has no Drive asset."""
    out = {oid: dict(_CTX_BLANK) for oid in orphan_ids}
    if not orphan_ids:
        return out
    marks = ",".join("?" * len(orphan_ids))
    try:
        with db_conn() as conn:
            orphan_task: dict[str, Optional[str]] = {}
            for r in conn.execute(
                f"SELECT content_id, date_done, source_drive_url, clickup_task_id, platform "
                f"FROM content WHERE content_id IN ({marks})",
                orphan_ids,
            ):
                out[r["content_id"]]["month"] = _month_label(r["date_done"])
                out[r["content_id"]]["orphan_drive_url"] = r["source_drive_url"] or None
                # platform is the orphan ticket's real platform (the display layer
                # otherwise only had case_type/asset-type, which reads "unknown").
                out[r["content_id"]]["platform"] = r["platform"] or None
                orphan_task[r["content_id"]] = r["clickup_task_id"]
            # task-id -> all its content rows (the orphan <-> credit-row bridge),
            # fetched once for the whole batch.
            task_ids = sorted({t for t in orphan_task.values() if t})
            sibs: dict[str, list] = {}
            if task_ids:
                tmarks = ",".join("?" * len(task_ids))
                for r in conn.execute(
                    f"SELECT content_id, clickup_task_id FROM content "
                    f"WHERE clickup_task_id IN ({tmarks})",
                    task_ids,
                ):
                    sibs.setdefault(r["clickup_task_id"], []).append(r["content_id"])
            hooks = _title_hooks(conn, orphan_ids)
            for oid in orphan_ids:
                tid = orphan_task.get(oid)
                cids = [oid] + [c for c in sibs.get(tid, []) if c != oid]
                out[oid]["editor_credit"] = credit.resolve_editor_credit(conn, cids)
                out[oid]["title_hook"] = hooks.get(oid)
    except (HTTPException, sqlite3.Error):
        pass  # context is decoration; the queue must render without a DB
    return out


def _candidate_context(db_conn: Callable, post_ids: list) -> dict[str, dict]:
    """caption + latest views/impressions per candidate post (the human's context
    for 'is this the same creative?')."""
    out: dict[str, dict] = {}
    if not post_ids:
        return out
    marks = ",".join("?" * len(post_ids))
    try:
        with db_conn() as conn:
            for r in conn.execute(
                "SELECT p.post_id, ct.title caption FROM posts p "
                "LEFT JOIN content ct ON ct.content_id = p.content_id "
                f"WHERE p.post_id IN ({marks})",
                post_ids,
            ):
                out[r["post_id"]] = {"caption": r["caption"], "views": None, "impressions": None}
            # MAX-collapse: the view returns one row PER source_system at a post's
            # latest captured_at (sprout + meta since air_meta activated) — last-row-
            # wins here would let a meta row's NULL views blank a card at random.
            for r in conn.execute(
                f"SELECT post_id, MAX(views) AS views, MAX(impressions) AS impressions "
                f"FROM v_post_metrics_latest WHERE post_id IN ({marks}) GROUP BY post_id",
                post_ids,
            ):
                if r["post_id"] in out:
                    out[r["post_id"]]["views"] = r["views"]
                    out[r["post_id"]]["impressions"] = r["impressions"]
    except (HTTPException, sqlite3.Error):
        pass
    return out


def _case_dismissed(rows: list, dismissed: set) -> bool:
    """A match case clears when its matched candidate is dismissed; an abstain
    clears when every shown proposal is dismissed."""
    head = rows[0]
    if head["decision"] == "match":
        return head["matched_candidate_id"] in dismissed
    return bool(rows) and all(r["candidate_media_id"] in dismissed for r in rows)


def _live_rows(db_conn: Callable) -> Optional[list]:
    """All match_proposals rows (rank-ordered), or None when the table is absent
    or empty — which flips the queue to the fixture source."""
    try:
        with db_conn() as conn:
            present = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='match_proposals'"
            ).fetchone()
            if not present:
                return None
            rows = conn.execute(
                "SELECT * FROM match_proposals ORDER BY orphan_content_id, rank"
            ).fetchall()
            return [dict(r) for r in rows] or None
    except (HTTPException, sqlite3.Error):
        return None  # no DB on this deployment yet -> fixture fallback


def _live_cases(rows: list) -> dict:
    """Group table rows into per-orphan cases (rank 0 carries the decision)."""
    cases: dict[str, dict] = {}
    for r in rows:
        cases.setdefault(r["orphan_content_id"], []).append(r)
    return cases


def _live_summary(orphan_id: str, rows: list) -> dict:
    head = rows[0]
    return {
        "orphan_id": orphan_id,
        "case_type": head["orphan_asset_type"] or "unknown",
        "note": head["orphan_title"],
        "decision": head["decision"],
        "accepted_by": head["accepted_by"],
        # The human audit stamp (member-tier accept) — .get(): live tables
        # migrate these columns lazily on the first accept.
        "accepted_by_user": head.get("accepted_by_user"),
        "accepted_at": head.get("accepted_at"),
        "confidence": head["confidence"],
        "abstain_reason": head["abstain_reason"],
        "matched_candidate_id": head["matched_candidate_id"],
        "orphan_image": (f"/api/review/image/{head['orphan_image']}"
                         if head["orphan_image"] else None),
        "n_proposals": len(rows),
        "best_phash_distance": head["phash_distance"],
        # Text-tier cases (scripts/run_title_orphans.py) — .get(): the three
        # columns are lazily ALTERed, absent on pre-text-tier tables/fixtures.
        "method": head.get("method"),
        "rationale": head.get("rationale"),
    }


def _live_proposal(r: dict, tau: int) -> dict:
    return {
        "candidate_id": r["candidate_media_id"],
        "thumbnail": (f"/api/review/image/{r['candidate_image']}"
                      if r["candidate_image"] else None),
        "permalink": r["candidate_permalink"],
        "published_at": r["candidate_published_at"],
        "format": r["candidate_format"],
        "evidence": {
            "phash_distance": r["phash_distance"],
            "cosine": round(r["cosine"], 4) if r["cosine"] is not None else None,
            "hook_hit": (None if r["hook_hit"] is None else bool(r["hook_hit"])),
            # hook~caption similarity (text tier); .get(): lazily ALTERed column
            "text_score": (round(r["text_score"], 4)
                           if r.get("text_score") is not None else None),
        },
        "phash_pass": r["phash_distance"] is not None and r["phash_distance"] <= tau,
        "corroborated": bool(r["corroborated"]),
        "is_match": r["candidate_media_id"] == r["matched_candidate_id"],
    }


def _load() -> dict[str, Any]:
    """Run the matcher over every fixture case once and cache the rendered queue."""
    fix = _fixture_dir()
    if _cache.get("dir") == str(fix) and "cases" in _cache:
        return _cache
    _cache.clear()
    _cache["dir"] = str(fix)
    gt_path = fix / "ground_truth.json"
    if not gt_path.is_file():
        _cache["available"] = False
        _cache["reason"] = (
            "fixture set not present in this deployment (and the live candidate-thumbnail "
            "source is intentionally unwired) — the review queue has nothing to score"
        )
        _cache["cases"] = []
        return _cache

    import json

    gt = json.loads(gt_path.read_text())
    thumbs = FixtureThumbnailSource(fix / "img")
    emb = NpzEmbeddingProvider(fix / "emb.npz")
    hooks = RecordedHookSignals(gt_path)
    candidates = gt["candidate_field"]

    cases = {}
    for q in gt["queries"]:
        result = match_orphan(q["query"], [fix / "img" / f"{q['query']}.jpg"], candidates,
                              thumbnails=thumbs, embeddings=emb, hooks=hooks)
        hook_hits = hooks.hits(q["query"], candidates)
        scored = [p for p in result.proposals if p.evidence.cosine is not None]
        emb_top1 = max(scored, key=lambda p: p.evidence.cosine).candidate_id if scored else None
        picked = [c for c, hit in hook_hits.items() if hit]
        hook_pick = picked[0] if len(picked) == 1 else None
        cases[q["query"]] = {
            "gt": q, "result": result,
            "emb_top1": emb_top1, "hook_pick": hook_pick,
            "agrees": emb_top1 is not None and emb_top1 == hook_pick,
        }
    _cache["available"] = True
    _cache["reason"] = None
    _cache["cases"] = cases
    _cache["image_names"] = {p.name for p in (fix / "img").glob("*.jpg")} | (
        {p.name for p in (fix / "frames").glob("*.jpg")} if (fix / "frames").is_dir() else set()
    )
    return _cache


def _proposal_public(p, case) -> dict:
    ev = p.evidence
    return {
        "candidate_id": p.candidate_id,
        "thumbnail": f"/api/review/image/{p.candidate_id}.jpg",
        "evidence": {
            "phash_distance": ev.phash_distance,
            "cosine": round(ev.cosine, 4) if ev.cosine is not None else None,
            "hook_hit": ev.hook_hit,
        },
        "phash_pass": ev.phash_distance is not None and ev.phash_distance <= PHASH_TAU,
        # Corroboration ONLY (never an auto-confirm tier in this queue): both
        # escalation layers independently point at this candidate.
        "corroborated": case["agrees"] and p.candidate_id == case["emb_top1"],
        "is_match": p.candidate_id == case["result"].matched_candidate_id,
    }


def _case_summary(orphan_id: str, case: dict) -> dict:
    r, q = case["result"], case["gt"]
    return {
        "orphan_id": orphan_id,
        "case_type": q["type"],
        "note": q["note"],
        "decision": r.decision,
        "accepted_by": r.accepted_by,
        "confidence": r.confidence,
        "abstain_reason": r.abstain_reason,
        "matched_candidate_id": r.matched_candidate_id,
        "orphan_image": f"/api/review/image/{orphan_id}.jpg",
        "orphan_drive_url": None,  # fixtures carry no real Drive links
        "editor_credit": None,     # fixtures carry no credits/people rows
        "n_proposals": len(r.proposals),
        "best_phash_distance": (r.proposals[0].evidence.phash_distance if r.proposals else None),
    }


class AcceptInputs(BaseModel):
    orphan_id: str
    candidate_id: str


class DismissInputs(BaseModel):
    orphan_id: str
    candidate_id: Optional[str] = None   # one proposal…
    all: bool = False                    # …or every proposal of the case
    undo: bool = False


def attach(app: FastAPI, db_conn: Callable, require_writes: Callable[[], None],
           writes_enabled: Callable[[], bool],
           session_email: Optional[Callable] = None) -> None:
    """Wire the review endpoints onto the app. db_conn / write helpers /
    session_email come from web.api (dependency injection keeps this module
    import-cycle-free). session_email(request) -> the signed-in email for the
    accept/dismiss audit stamps."""
    _who = session_email or (lambda _req: None)

    @app.get("/api/review/queue")
    def review_queue() -> dict:
        live = _live_rows(db_conn)
        if live:
            cases = _live_cases(live)
            # Queue-global tau is the VISUAL cascade's pHash threshold. Text-tier
            # rows carry tau=0 (no pHash ran) — if one happened to sort first,
            # every visual phash_pass flag would compute against 0.
            tau = next((r["tau"] for r in live if (r.get("method") or "") != "text"),
                       PHASH_TAU)
            ctx = _orphan_context(db_conn, list(cases.keys()))
            dis = _dismissals()
            dmeta = _dismissal_meta()
            out_cases = []
            for oid, rows in cases.items():
                s = _live_summary(oid, rows)
                s.update(ctx.get(oid, dict(_CTX_BLANK)))
                s["dismissed"] = _case_dismissed(rows, dis.get(oid, set()))
                meta = dmeta.get(oid) if s["dismissed"] else None
                s["dismissed_by"] = (meta or {}).get("by")
                s["dismissed_at"] = (meta or {}).get("at")
                out_cases.append(s)
            return {
                "available": True,
                "reason": None,
                "source": "live-cascade",
                "generated_at": live[0]["generated_at"],
                "tau": tau,
                "writes_enabled": writes_enabled(),
                "counts": {
                    "total": len(out_cases),
                    "matches": sum(1 for c in out_cases
                                   if c["decision"] == "match" and not c["accepted_at"]
                                   and not c["dismissed"]),
                    "abstains": sum(1 for c in out_cases
                                    if c["decision"] != "match" and not c["accepted_at"]
                                    and not c["dismissed"]),
                    # Accepted cases leave matches/abstains for their own bucket —
                    # decision-agnostic (accept renders on abstain cases too), mirrors
                    # `dismissed`. accepted_at is already in the summary (no new plumbing).
                    "matched": sum(1 for c in out_cases
                                   if c["accepted_at"] and not c["dismissed"]),
                    "dismissed": sum(1 for c in out_cases if c["dismissed"]),
                },
                "cases": out_cases,
            }
        data = _load()
        return {
            "available": data["available"],
            "reason": data["reason"],
            "source": "pilot-fixtures",
            "tau": PHASH_TAU,
            "writes_enabled": writes_enabled(),
            "cases": [_case_summary(oid, c) for oid, c in data["cases"].items()],
        }

    @app.get("/api/review/case/{orphan_id}")
    def review_case(orphan_id: str) -> dict:
        live = _live_rows(db_conn)
        if live:
            rows = _live_cases(live).get(orphan_id)
            if not rows:
                raise HTTPException(status_code=404, detail=f"unknown review case: {orphan_id}")
            tau = rows[0]["tau"]
            out = _live_summary(orphan_id, rows)
            out["tau"] = tau
            out.update(_orphan_context(db_conn, [orphan_id]).get(
                orphan_id, dict(_CTX_BLANK)))
            # Drive-owner LAST RESORT (network call, outside any held DB conn):
            # only when assignee/Ideator/asset-drop were all empty AND the orphan
            # has a Drive asset. resolve_file_meta gates on DRIVE_ALLOWED_ROOTS,
            # so an out-of-allowlist file yields no owner -> stays uncredited.
            if out.get("editor_credit") is None and out.get("orphan_drive_url"):
                try:
                    from ingest import drive  # lazy: keep the Drive stack off the hot path

                    out["editor_credit"] = credit.drive_owner_credit(
                        drive.resolve_file_meta(out["orphan_drive_url"]))
                except Exception:  # noqa: BLE001 — owner inference is best-effort
                    pass
            dis = _dismissals().get(orphan_id, set())
            out["dismissed"] = _case_dismissed(rows, dis)
            meta = _dismissal_meta().get(orphan_id) if out["dismissed"] else None
            out["dismissed_by"] = (meta or {}).get("by")
            out["dismissed_at"] = (meta or {}).get("at")
            emb_top1 = next((r["candidate_media_id"] for r in rows if r["emb_top1"]), None)
            hook_pick = next((r["candidate_media_id"] for r in rows if r["hook_hit"]), None)
            out["agreement"] = {"emb_top1": emb_top1, "hook_pick": hook_pick,
                                "agrees": emb_top1 is not None and emb_top1 == hook_pick}
            cctx = _candidate_context(db_conn, [r["candidate_post_id"] for r in rows
                                                if r["candidate_post_id"]])
            props = []
            for r in rows[:_TOP_PROPOSALS]:
                p = _live_proposal(r, tau)
                p.update(cctx.get(r["candidate_post_id"],
                                  {"caption": None, "views": None, "impressions": None}))
                p["dismissed"] = r["candidate_media_id"] in dis
                props.append(p)
            out["proposals"] = props
            return out
        data = _load()
        case = data["cases"].get(orphan_id)
        if not case:
            raise HTTPException(status_code=404, detail=f"unknown review case: {orphan_id}")
        out = _case_summary(orphan_id, case)
        out["tau"] = PHASH_TAU
        out["agreement"] = {"emb_top1": case["emb_top1"], "hook_pick": case["hook_pick"],
                            "agrees": case["agrees"]}
        out["proposals"] = [_proposal_public(p, case)
                            for p in case["result"].proposals[:_TOP_PROPOSALS]]
        return out

    @app.get("/api/review/image/{name}")
    def review_image(name: str):
        """Queue media, allowlisted by exact filename — no paths, no traversal.
        Live pack first (flat dir), then the fixture set."""
        if not _IMAGE_NAME.match(name):
            raise HTTPException(status_code=404, detail="unknown image")
        live = _media_dir() / name
        if live.is_file():
            return FileResponse(live, media_type="image/jpeg")
        data = _load()
        if name not in data.get("image_names", set()):
            raise HTTPException(status_code=404, detail="unknown image")
        fix = _fixture_dir()
        for sub in ("img", "frames"):
            p = fix / sub / name
            if p.is_file():
                return FileResponse(p, media_type="image/jpeg")
        raise HTTPException(status_code=404, detail="unknown image")

    @app.get("/api/review/asset/{orphan_id}")
    def review_asset(orphan_id: str) -> dict:
        """The TICKET side of a case: the orphan's Drive asset resolved into a
        renderable shape — single-file thumbnail, folder bundle (names + thumbs),
        link-only (out-of-allowlist / Drive unconfigured), an honest 'no asset', or
        a fetch error. Read-only; the Drive stack is imported lazily and EVERY
        failure degrades to a state the UI can show, so this never 500s on a Drive
        hiccup. The reviewer always gets Open-in-Drive when a URL exists."""
        none = {"orphan_id": orphan_id, "has_asset": False, "url": None, "kind": None,
                "configured": None, "in_allowlist": False, "name": None,
                "thumb_url": None, "bundle": None, "truncated": False, "error": None}
        url = None
        try:
            with db_conn() as conn:
                row = conn.execute(
                    "SELECT source_drive_url FROM content WHERE content_id = ?",
                    (orphan_id,),
                ).fetchone()
                if row:
                    url = row["source_drive_url"] or None
        except (HTTPException, sqlite3.Error):
            pass  # no DB / fixture orphan / no content row -> honest "no asset"
        if not url:
            return none
        try:
            from ingest import drive  # noqa: PLC0415 — lazy: keep Drive off the hot path

            a = drive.resolve_asset(url)
        except Exception as exc:  # noqa: BLE001 — resolve_asset is graceful, but never 500
            return {**none, "has_asset": True, "url": url,
                    "error": f"asset lookup failed: {exc}"}
        # Single-file preview is bumped to a larger size; bundle tiles use Drive's
        # default. thumb_url is None unless the file is in-root AND has a thumbnail.
        thumb_url = None
        if a["kind"] == "file" and a["in_allowed_roots"] and a["has_thumbnail"]:
            thumb_url = f"/api/review/drive-thumb/{a['file_id']}?size=320"
        bundle = None
        if a["children"] is not None:
            bundle = [
                {"file_id": c["id"], "name": c["name"], "mime": c["mimeType"],
                 "has_thumbnail": c["has_thumbnail"],
                 "thumb_url": (f"/api/review/drive-thumb/{c['id']}"
                               if c["has_thumbnail"] else None)}
                for c in a["children"]
            ]
        return {
            "orphan_id": orphan_id, "has_asset": True, "url": url,
            "kind": a["kind"], "configured": a["configured"],
            "in_allowlist": a["in_allowed_roots"], "name": a["name"],
            "thumb_url": thumb_url, "bundle": bundle,
            "truncated": a["truncated"], "error": a["error"],
        }

    @app.get("/api/review/drive-thumb/{file_id}")
    def review_drive_thumb(file_id: str, size: Optional[int] = None):
        """Proxy a Drive file's thumbnail bytes. ALLOWLIST-GATED inside
        drive.fetch_thumbnail (only files under DRIVE_ALLOWED_ROOTS ever fetch),
        so this is safe to key by bare file id: it's the same preview a signed-in
        reviewer could open in Drive, and the OAuth token never leaves the server.
        404 when unavailable so the <img> onError fallback takes over in the UI."""
        if not _DRIVE_ID.match(file_id or ""):
            raise HTTPException(status_code=404, detail="unknown file")
        try:
            from ingest import drive  # noqa: PLC0415 — lazy

            got = drive.fetch_thumbnail(file_id, size=size)
        except Exception:  # noqa: BLE001 — never surface a Drive error as a 500
            got = None
        if not got:
            raise HTTPException(status_code=404, detail="no thumbnail")
        content, ctype = got
        return Response(content=content, media_type=ctype,
                        headers={"Cache-Control": "private, max-age=3600"})

    def _accept_plan(inputs: AcceptInputs) -> dict:
        """Resolve everything the write would use — NO write. Fixture orphans have
        no ClickUp task and fixture candidates carry no permalink, so they resolve
        ready=False; live v_orphan_candidates rows resolve fully once they flow."""
        plan: dict[str, Any] = {
            "orphan_id": inputs.orphan_id, "candidate_id": inputs.candidate_id,
            "clickup_task_id": None, "task_url": None, "orphan_title": None,
            "live_link": None, "platform": None, "ready": False,
            "errors": [], "warnings": [],
        }
        try:
            with db_conn() as conn:
                row = conn.execute(
                    "SELECT clickup_task_id, clickup_url, title FROM content WHERE content_id = ?",
                    (inputs.orphan_id,),
                ).fetchone()
                if row:
                    plan["clickup_task_id"] = row["clickup_task_id"]
                    plan["task_url"] = row["clickup_url"]
                    plan["orphan_title"] = row["title"]
                # Live proposals key candidates by IG media id; the legacy/fixture
                # path used candidate_post_id — accept either, then fall back to
                # the proposal table's own recorded permalink. candidate_post_id
                # rides along: its '<platform>:' prefix is the mirror row's
                # platform (the FB queue exposed the old instagram default).
                link = conn.execute(
                    "SELECT candidate_permalink, candidate_post_id FROM v_orphan_candidates "
                    "WHERE orphan_content_id = ? AND "
                    "(candidate_post_id = ? OR candidate_native_media_id = ?)",
                    (inputs.orphan_id, inputs.candidate_id, inputs.candidate_id),
                ).fetchone()
                if link and link["candidate_permalink"]:
                    plan["live_link"] = link["candidate_permalink"]
                    plan["platform"] = _candidate_platform(link["candidate_post_id"],
                                                           link["candidate_permalink"])
                elif _live_rows(db_conn):
                    row = conn.execute(
                        "SELECT candidate_permalink, candidate_post_id FROM match_proposals "
                        "WHERE orphan_content_id = ? AND candidate_media_id = ?",
                        (inputs.orphan_id, inputs.candidate_id),
                    ).fetchone()
                    if row and row["candidate_permalink"]:
                        plan["live_link"] = row["candidate_permalink"]
                        plan["platform"] = _candidate_platform(row["candidate_post_id"],
                                                               row["candidate_permalink"])
                # Candidate-availability guard: the same published post can sit
                # in MANY cases' shortlists (visual + text tiers share one
                # candidate inventory), and a proposal goes stale the moment
                # another case claims the post. A second accept would silently
                # steal the mirrored posts row (make_post_id keys on the
                # permalink; the upsert's content_id is last-writer-wins) and
                # ownership would oscillate on every later sync. Re-check HERE,
                # at accept time, by identity key — the one chokepoint every
                # tier and every staleness path goes through.
                if plan["live_link"]:
                    claimed = claimed_by_other_ticket(conn, plan["live_link"], inputs.orphan_id)
                    if claimed:
                        plan["errors"].append(claimed)
        except (HTTPException, sqlite3.Error) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            plan["errors"].append(f"database unavailable: {detail}")
        if not plan["clickup_task_id"]:
            plan["errors"].append(
                "orphan has no ClickUp task — fixture cases and unlinked rows can't be written")
        if not plan["live_link"]:
            plan["errors"].append(
                "candidate has no permalink in the candidate inventory (fixture candidates carry none)")
        plan["ready"] = not plan["errors"]
        return plan

    @app.post("/api/review/dismiss")
    def review_dismiss(inputs: DismissInputs, request: Request = None) -> dict:
        """Mark a proposal (or a whole case) "not a match". Review-workflow state
        ONLY — recorded in the local review_state.db, never written to ClickUp,
        not gated by WRITE_ENABLED, reversible with undo. Open to any signed-in
        member (it's triage, not attribution); each dismissal is stamped with
        WHO (dismissed_by = session email) — the audit that replaced tiers."""
        if not inputs.all and not inputs.candidate_id:
            raise HTTPException(status_code=422, detail="pass candidate_id or all=true")
        targets: list[str] = []
        if inputs.all:
            live = _live_rows(db_conn) or []
            targets = [r["candidate_media_id"] for r in live
                       if r["orphan_content_id"] == inputs.orphan_id]
            if not targets:
                raise HTTPException(status_code=404, detail=f"unknown case: {inputs.orphan_id}")
        else:
            targets = [inputs.candidate_id]
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        who = _who(request) or "anonymous"
        # snapshot the proposal's evidence into the dismissal — the calibration
        # loop's reject record must survive matcher re-runs (which delete
        # unstamped proposal rows) and the sync runbook's DB replacement.
        ctx = {} if inputs.undo else _dismiss_context(db_conn, inputs.orphan_id, targets)
        ctx_cols = ",".join(c for c, _ in _DISMISS_CTX_COLUMNS)
        ctx_ph = ",".join("?" * len(_DISMISS_CTX_COLUMNS))
        empty_ctx = (None,) * len(_DISMISS_CTX_COLUMNS)
        with _state_conn() as conn:
            for cand in targets:
                if inputs.undo:
                    conn.execute("DELETE FROM dismissals WHERE orphan_content_id=? "
                                 "AND candidate_media_id=?", (inputs.orphan_id, cand))
                else:
                    conn.execute(
                        "INSERT OR REPLACE INTO dismissals "
                        "(orphan_content_id, candidate_media_id, dismissed_at, dismissed_by, "
                        f"{ctx_cols}) VALUES (?,?,?,?,{ctx_ph})",
                        (inputs.orphan_id, cand, now, who) + (ctx.get(cand) or empty_ctx))
            conn.commit()
        if not inputs.undo:
            from web import usage  # noqa: PLC0415

            usage.bump(_who(request), "dismissals")
        return {"orphan_id": inputs.orphan_id, "dismissed": not inputs.undo,
                "candidates": targets, "dismissed_by": None if inputs.undo else who}

    @app.post("/api/review/accept/preview")
    def review_accept_preview(inputs: AcceptInputs) -> dict:
        """Confirm-before-write step 1: the full resolved plan, never a write."""
        require_writes()
        return _accept_plan(inputs)

    @app.post("/api/review/accept")
    def review_accept(inputs: AcceptInputs, request: Request = None) -> dict:
        """The write: re-resolve the plan, refuse unless ready, set the Live Link
        via the dedicated field endpoint, then READ IT BACK and report
        verification. MEMBER-TIER: the audit stamp (accepted_by_user/accepted_at
        on match_proposals) is the accountability, not a gate."""
        require_writes()
        plan = _accept_plan(inputs)
        if not plan["ready"]:
            raise HTTPException(status_code=422, detail={
                "message": "Match not accepted — the plan is not writable.",
                "errors": plan["errors"], "plan": plan,
            })
        from ingest import clickup_write as cw

        try:
            cfg = cw.load_write_config()
        except cw.WriteConfigError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        client = cw.shared_client(cfg["token"])
        try:
            cw.set_live_link(client, plan["clickup_task_id"], plan["live_link"])
            verification = cw.verify_live_link(client, plan["clickup_task_id"], plan["live_link"])
        except Exception as exc:  # noqa: BLE001 — surface, never swallow, a write failure
            raise HTTPException(status_code=502, detail=f"ClickUp error: {exc}")
        # Write-through: the accepted link reflects in our own DB instantly (the
        # post row + link-state flip the next ingest would write — same keys),
        # carrying the audit stamp into match_proposals in the same transaction.
        from web import writethrough  # noqa: PLC0415

        who = _who(request) or "anonymous"
        mirrored = writethrough.record_accepted_link(plan["orphan_id"], plan["live_link"],
                                                     platform=plan.get("platform") or "instagram",
                                                     accepted_by=who)
        from web import usage  # noqa: PLC0415

        usage.bump(_who(request), "accepts")
        return {
            "accepted": True,
            "orphan_id": plan["orphan_id"],
            "candidate_id": plan["candidate_id"],
            "clickup_task_id": plan["clickup_task_id"],
            "live_link": plan["live_link"],
            "platform": plan.get("platform"),
            "accepted_by": who,
            "verification": verification,
            "mirrored": mirrored,
        }
