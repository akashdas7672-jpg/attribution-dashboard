"""Production cascade over the IG orphans — suggest-only proposals for review.

The 434 run (2026-06-10 GO): every IG orphan (IG_ORPHAN_WHERE) gets the full
cascade — pHash tau=10 -> REST multimodalembedding@001 -> Gemini-VISION
agreement on the abstain residue (measured first; docs/PILOT-LIVE.md) — against
the byte caches built by the labeled pilot. Output is DATA, never writes:
  * `match_proposals` table in attribution.db (top-8 ranked proposals per
    orphan with per-layer evidence + the orphan's decision) — rides the
    existing DB-sync runbook to the hosted service.
  * `var/review_media/` — flat image pack (o_<orphan>.jpg, c_<media_id>.jpg)
    served by the hosted review queue (synced separately, tar over ssh).
The review queue renders matches as evidence-backed PROPOSALS — accept is the
only write and stays human + admin + WRITE_ENABLED gated. Orphans with zero
scoreable proposals are counted in the report but kept out of the queue
(nothing to look at).

Stages (resumable; state under var/orphans_run/ + the shared caches):
  derive    DB -> var/orphans_run/manifest.json (windows from v_orphan_candidates)
  hydrate   fetch any candidate thumbnails missing from var/thumbs (BUC-paced)
  assets    Drive-fetch orphan media (stills + sampled frames; the long stage)
  run       offline cascade + vision residue -> match_proposals + review_media
  status    progress counts

Usage: ./.venv/bin/python scripts/run_orphans.py <derive|hydrate|assets|run|status>
"""
from __future__ import annotations

import json
import shutil
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from db import db  # noqa: E402
from matcher import (  # noqa: E402
    DECISION_MATCH, GraphThumbnailSource, PHASH_TAU, match_orphan,
)
from matcher.sources import HookSignalProvider  # noqa: E402
from scripts.pilot_live import (  # noqa: E402 — shared harness pieces
    DiskCachedEmbeddings, THUMBS_DIR, _pace_sleep, _safe, fetch_orphan_media,
)

RUN = ROOT / "var" / "orphans_run"
MANIFEST = RUN / "manifest.json"
ASSETS = RUN / "assets"
MEDIA = ROOT / "var" / "review_media"
EMB_CACHE = ROOT / "var" / "pilot_live" / "emb"   # shared vector cache
VISION_CACHE = RUN / "vision_cache.json"
TOP_N = 8          # proposals persisted per orphan (matches the queue's render cap)
SHORTLIST_K = 5    # vision adjudication shortlist


# --------------------------------------------------------------------------- #
# derive
# --------------------------------------------------------------------------- #
def cmd_derive() -> int:
    from ingest.backfill_content import IG_ORPHAN_WHERE  # noqa: PLC0415

    conn = db.get_connection()
    try:
        orphans = {r["content_id"]: dict(r) for r in conn.execute(
            f"SELECT content_id, title, source_drive_url drive_url, asset_type, "
            f"date_done, platform FROM content WHERE {IG_ORPHAN_WHERE}")}
        windows: Dict[str, list] = {}
        for r in conn.execute(
            "SELECT orphan_content_id, candidate_post_id, candidate_native_media_id, "
            "candidate_permalink, candidate_published_at, candidate_post_type "
            "FROM v_orphan_candidates ORDER BY candidate_published_at"
        ):
            windows.setdefault(r["orphan_content_id"], []).append({
                "media_id": r["candidate_native_media_id"],
                "post_id": r["candidate_post_id"],
                "permalink": r["candidate_permalink"],
                "published_at": r["candidate_published_at"],
                "format": r["candidate_post_type"],
            })
    finally:
        conn.close()
    rows = []
    for cid, o in sorted(orphans.items()):
        cands = [c for c in windows.get(cid, []) if c["media_id"]]
        rows.append({**o, "candidates": cands})
    n_cand = [r for r in rows if r["candidates"]]
    distinct = {c["media_id"] for r in rows for c in r["candidates"]}
    RUN.mkdir(parents=True, exist_ok=True)
    MANIFEST.write_text(json.dumps({
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tau": PHASH_TAU,
        "counts": {"ig_orphans": len(rows), "with_candidates": len(n_cand),
                   "distinct_candidate_ids": len(distinct)},
        "orphans": rows}, indent=1))
    print(f"derive: {len(rows)} IG orphans | with candidates {len(n_cand)} "
          f"| distinct candidate ids {len(distinct)} -> {MANIFEST}")
    return 0


def _manifest() -> dict:
    return json.loads(MANIFEST.read_text())


# --------------------------------------------------------------------------- #
# hydrate — only the candidate ids the labeled pilot didn't already cache
# --------------------------------------------------------------------------- #
def cmd_hydrate() -> int:
    man = _manifest()
    ids = sorted({c["media_id"] for r in man["orphans"] for c in r["candidates"]})
    todo = [i for i in ids if not (THUMBS_DIR / i).is_dir()]
    print(f"hydrate: {len(ids)} distinct ids, {len(ids) - len(todo)} cached, {len(todo)} to fetch")
    src = GraphThumbnailSource(THUMBS_DIR)
    ok = fail = 0
    for i, media_id in enumerate(todo, 1):
        ok += bool(src.thumbnails_for(media_id))
        fail = i - ok
        if i % 20 == 0 or i == len(todo):
            print(f"  {i}/{len(todo)} (ok {ok}, fail {fail}) usage {src.last_usage_pct:.0f}%",
                  flush=True)
        time.sleep(_pace_sleep(src.last_usage_pct))
    print(f"hydrate done: ok {ok}, fail {fail}")
    return 0


# --------------------------------------------------------------------------- #
# assets — Drive orphan media (the long, resumable stage)
# --------------------------------------------------------------------------- #
def cmd_assets() -> int:
    from ingest import drive  # noqa: PLC0415

    man = _manifest()
    session = drive._authorized_session()  # noqa: SLF001 — production runner, same auth as ingest
    ASSETS.mkdir(parents=True, exist_ok=True)
    todo = [r for r in man["orphans"] if r["candidates"]]
    stats = Counter()
    t0 = time.time()
    for i, r in enumerate(todo, 1):
        asset_type, got = fetch_orphan_media(session, r["content_id"], r["title"] or "",
                                             r["drive_url"], ASSETS)
        stats["cached" if asset_type == "cached" else
              ("unresolvable" if asset_type is None else ("ok" if got else "empty"))] += 1
        if asset_type != "cached":
            print(f"  [{i}/{len(todo)}] {r['content_id']}: {asset_type} -> {got}", flush=True)
        if i % 25 == 0:
            print(f"  == {i}/{len(todo)} {dict(stats)} ({time.time() - t0:.0f}s)", flush=True)
    print(f"assets done: {dict(stats)}")
    return 0


# --------------------------------------------------------------------------- #
# run — offline cascade + vision residue -> proposals table + image pack
# --------------------------------------------------------------------------- #
class DictHookSignals(HookSignalProvider):
    """Precomputed vision hits for the abstain residue (one dict per orphan)."""

    def __init__(self, by_orphan: Dict[str, Dict[str, bool]]):
        self._by_orphan = by_orphan

    def hits(self, orphan_id: str, candidate_ids: Sequence[str]) -> Dict[str, bool]:
        rec = self._by_orphan.get(orphan_id, {})
        return {c: rec[c] for c in candidate_ids if c in rec}


def _orphan_images(content_id: str) -> list:
    odir = ASSETS / _safe(content_id)
    return sorted(odir.glob("*.jpg")) if odir.is_dir() else []


def _rep_image(content_id: str) -> Optional[Path]:
    odir = ASSETS / _safe(content_id)
    if not odir.is_dir():
        return None
    stills = sorted(odir.glob("still*.jpg")) or sorted(odir.glob("*.jpg"))
    return stills[0] if stills else None


SCHEMA = """
CREATE TABLE match_proposals (
  orphan_content_id     TEXT NOT NULL,
  candidate_media_id    TEXT NOT NULL,
  candidate_post_id     TEXT,
  rank                  INTEGER NOT NULL,
  phash_distance        INTEGER,
  cosine                REAL,
  hook_hit              INTEGER,
  emb_top1              INTEGER NOT NULL DEFAULT 0,
  corroborated          INTEGER NOT NULL DEFAULT 0,
  decision              TEXT NOT NULL,
  accepted_by           TEXT,
  confidence            TEXT,
  abstain_reason        TEXT,
  matched_candidate_id  TEXT,
  orphan_title          TEXT,
  orphan_asset_type     TEXT,
  orphan_image          TEXT,
  candidate_image       TEXT,
  candidate_permalink   TEXT,
  candidate_published_at TEXT,
  candidate_format      TEXT,
  tau                   INTEGER NOT NULL,
  generated_at          TEXT NOT NULL,
  PRIMARY KEY (orphan_content_id, candidate_media_id)
)
"""


def cmd_run() -> int:
    from matcher.vision import GeminiVisionAdjudicator  # noqa: PLC0415

    man = _manifest()
    thumbs = GraphThumbnailSource(THUMBS_DIR, token="")  # offline: cache only
    embeddings = DiskCachedEmbeddings(EMB_CACHE)
    MEDIA.mkdir(parents=True, exist_ok=True)
    generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    todo = [r for r in man["orphans"] if r["candidates"]]
    no_window = len(man["orphans"]) - len(todo)

    # Pass 1 — pHash + embeddings only.
    pass1 = {}
    t0 = time.time()
    for i, r in enumerate(todo, 1):
        imgs = _orphan_images(r["content_id"])
        res = match_orphan(r["content_id"], imgs, [c["media_id"] for c in r["candidates"]],
                           thumbnails=thumbs, embeddings=embeddings)
        pass1[r["content_id"]] = res
        if i % 25 == 0 or i == len(todo):
            print(f"  pass1 {i}/{len(todo)} ({time.time() - t0:.0f}s)", flush=True)

    # Vision adjudication on the abstain residue (embedding top-K shortlist).
    residue = [r for r in todo
               if pass1[r["content_id"]].decision != DECISION_MATCH
               and any(p.evidence.cosine is not None for p in pass1[r["content_id"]].proposals)]
    reps = {r["content_id"]: _rep_image(r["content_id"]) for r in residue}
    adj = GeminiVisionAdjudicator({k: v for k, v in reps.items() if v}, thumbs, VISION_CACHE)
    vision_hits: Dict[str, Dict[str, bool]] = {}
    print(f"vision residue: {len(residue)} orphans", flush=True)
    for i, r in enumerate(residue, 1):
        cid = r["content_id"]
        scored = sorted((p for p in pass1[cid].proposals if p.evidence.cosine is not None),
                        key=lambda p: -p.evidence.cosine)
        hits = adj.hits(cid, [p.candidate_id for p in scored[:SHORTLIST_K]])
        if hits:
            vision_hits[cid] = hits
        if i % 10 == 0 or i == len(residue):
            print(f"  vision {i}/{len(residue)}", flush=True)

    # Pass 2 — final decisions with the residue hooks in place.
    hooks = DictHookSignals(vision_hits)
    final = {}
    for r in todo:
        cid = r["content_id"]
        if cid in vision_hits:
            final[cid] = match_orphan(cid, _orphan_images(cid),
                                      [c["media_id"] for c in r["candidates"]],
                                      thumbnails=thumbs, embeddings=embeddings, hooks=hooks)
        else:
            final[cid] = pass1[cid]

    # Persist: match_proposals table + flat image pack.
    conn = db.get_connection()
    try:
        # DROP-rebuild guard (2026-07-10): this table is no longer IG-only — it
        # carries human accept-stamps (2026-06-11+), the additive FB cascade
        # (run_fb_orphans.py), and the text tier (run_title_orphans.py). A blind
        # DROP destroys all of it. Refuse when anything non-rebuildable exists.
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                              "AND name='match_proposals'").fetchone()
        if exists:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(match_proposals)")}
            probes = []
            if "accepted_at" in cols:
                probes.append(("accept-stamped rows",
                               "SELECT COUNT(*) FROM match_proposals WHERE accepted_at IS NOT NULL"))
            if "method" in cols:
                probes.append(("text-tier rows",
                               "SELECT COUNT(*) FROM match_proposals WHERE method = 'text'"))
            probes.append(("FB cascade rows",
                           "SELECT COUNT(*) FROM match_proposals WHERE candidate_media_id LIKE '%\\_%' ESCAPE '\\'"))
            blockers = [(what, conn.execute(sql).fetchone()[0]) for what, sql in probes]
            blockers = [(w, n) for w, n in blockers if n]
            if blockers:
                raise SystemExit(
                    "ABORT: match_proposals holds data a DROP-rebuild would destroy — "
                    + ", ".join(f"{n} {w}" for w, n in blockers)
                    + ". Fold these forward (or archive the table) before re-running "
                      "the IG cascade; see scripts/run_title_orphans.py coexistence notes.")
        conn.execute("DROP TABLE IF EXISTS match_proposals")
        conn.execute(SCHEMA)
        n_rows = 0
        for r in todo:
            cid = r["content_id"]
            res = final[cid]
            if not res.proposals:
                continue
            by_media = {c["media_id"]: c for c in r["candidates"]}
            scored = [p for p in res.proposals if p.evidence.cosine is not None]
            emb1 = max(scored, key=lambda p: p.evidence.cosine).candidate_id if scored else None
            picked = [c for c, h in vision_hits.get(cid, {}).items() if h]
            vis_pick = picked[0] if len(picked) == 1 else None
            rep = _rep_image(cid)
            orphan_img = None
            if rep:
                orphan_img = f"o_{_safe(cid)}.jpg"
                if not (MEDIA / orphan_img).is_file():
                    shutil.copyfile(rep, MEDIA / orphan_img)
            for rank, p in enumerate(res.proposals[:TOP_N]):
                cand = by_media[p.candidate_id]
                thumb = thumbs.thumbnails_for(p.candidate_id)
                cand_img = None
                if thumb:
                    cand_img = f"c_{p.candidate_id}.jpg"
                    if not (MEDIA / cand_img).is_file():
                        shutil.copyfile(thumb[0], MEDIA / cand_img)
                conn.execute(
                    "INSERT INTO match_proposals VALUES "
                    "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (cid, p.candidate_id, cand["post_id"], rank,
                     p.evidence.phash_distance, p.evidence.cosine,
                     (None if p.evidence.hook_hit is None else int(p.evidence.hook_hit)),
                     int(p.candidate_id == emb1),
                     int(vis_pick is not None and p.candidate_id == vis_pick == emb1),
                     res.decision, res.accepted_by, res.confidence, res.abstain_reason,
                     res.matched_candidate_id, r["title"], r["asset_type"], orphan_img,
                     cand_img, cand["permalink"], cand["published_at"], cand["format"],
                     PHASH_TAU, generated_at))
                n_rows += 1
        conn.commit()
    finally:
        conn.close()

    # Distribution report.
    matches = [c for c, res in final.items() if res.decision == DECISION_MATCH]
    by_layer = Counter(final[c].accepted_by for c in matches)
    abstains = {c: res for c, res in final.items() if res.decision != DECISION_MATCH}
    by_reason = Counter(res.abstain_reason for res in abstains.values())
    with_props = sum(1 for res in final.values() if res.proposals)
    print("\n" + "=" * 64)
    print(f"ORPHAN RUN — {len(man['orphans'])} IG orphans (tau={PHASH_TAU})")
    print("=" * 64)
    print(f"  no window/candidates (not scored) : {no_window}")
    print(f"  cascaded                          : {len(todo)}")
    print(f"  MATCHES (proposals, human-gated)  : {len(matches)} "
          f"({', '.join(f'{k}:{v}' for k, v in by_layer.items())})")
    print(f"  abstains                          : {len(abstains)} "
          f"({', '.join(f'{k}:{v}' for k, v in by_reason.items())})")
    print(f"  …with reviewable proposals        : {with_props - len(matches)}")
    print(f"  match_proposals rows              : {n_rows} | media files: "
          f"{len(list(MEDIA.glob('*.jpg')))}")
    summary = {"generated_at": generated_at, "tau": PHASH_TAU,
               "orphans": len(man["orphans"]), "no_window": no_window,
               "cascaded": len(todo), "matches": dict(by_layer),
               "abstains": dict(by_reason), "rows": n_rows}
    (RUN / "summary.json").write_text(json.dumps(summary, indent=1))
    return 0


def cmd_status() -> int:
    if not MANIFEST.is_file():
        print("status: run `derive` first")
        return 0
    man = _manifest()
    todo = [r for r in man["orphans"] if r["candidates"]]
    ids = {c["media_id"] for r in todo for c in r["candidates"]}
    hydrated = sum(1 for i in ids if (THUMBS_DIR / i).is_dir())
    assets = sum(1 for r in todo if (ASSETS / _safe(r["content_id"])).is_dir()
                 and any((ASSETS / _safe(r["content_id"])).glob("*.jpg")))
    print(f"orphans {len(man['orphans'])} (cascadeable {len(todo)}) | "
          f"thumbs {hydrated}/{len(ids)} | assets {assets}/{len(todo)}")
    return 0


def main(argv: Optional[list] = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    cmds = {"derive": cmd_derive, "hydrate": cmd_hydrate, "assets": cmd_assets,
            "run": cmd_run, "status": cmd_status}
    if len(argv) != 1 or argv[0] not in cmds:
        print(__doc__)
        return 2
    return cmds[argv[0]]()


if __name__ == "__main__":
    raise SystemExit(main())
