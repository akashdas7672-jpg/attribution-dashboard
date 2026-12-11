"""Additive FB cascade — INSERTs FB proposals into the LIVE match_proposals WITHOUT
dropping it, preserving the IG rows AND the review-accept stamps.

Why a separate runner (not scripts/run_orphans.py): cmd_run there DROP-rebuilds
match_proposals from a SCHEMA constant that doesn't even carry the stamp columns
(accepted_by_user/accepted_at, lazy-ALTERed 2026-06-11), so a rebuild destroys the 608
accept-stamps folded in via step 0b. FB orphan_content_ids are DISJOINT from the IG ones
(collision = 0), so FB proposals INSERT additively with zero PK conflict and zero impact
on the existing rows or stamps.

Guardrails on every write:
  * back up attribution.db first (Phase-0 style, WAL-safe, to backups/);
  * re-assert collision = 0 against the LIVE match_proposals immediately before insert
    (abort if any FB orphan id now exists there);
  * `run` defaults to DRY-RUN — projected rows on a WAL-safe COPY of the live DB, the live
    DB is never opened for writing; --apply runs the real cascade and INSERTs into the live DB;
  * explicit-column INSERT of the 23 cascade columns ONLY — the 2 stamp columns are omitted,
    so new FB rows get NULL stamps and the existing stamped rows are never rewritten.

Stages mirror run_orphans (resumable; state under var/fb_orphans_run/):
  derive   v_fb_orphan_candidates -> manifest.json
  assets   Drive-fetch FB orphan media (reuses fetch_orphan_media; the long stage)
  hydrate  FBGraphThumbnailSource -> var/fb_thumbs cache (BUC-paced)
  run      cascade -> ADDITIVE insert  (DEFAULT dry-run; --apply to write)

Usage: ./.venv/bin/python scripts/run_fb_orphans.py <derive|assets|hydrate|run> [--apply]
Local only; nothing to hosted.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Sequence

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from db import db  # noqa: E402
from matcher import PHASH_TAU, match_orphan  # noqa: E402
from matcher.fb_thumbs import FBGraphThumbnailSource  # noqa: E402
from scripts.pilot_live import (  # noqa: E402
    DiskCachedEmbeddings, _pace_sleep, _safe, fetch_orphan_media,
)

RUN = ROOT / "var" / "fb_orphans_run"
MANIFEST = RUN / "manifest.json"
ASSETS = RUN / "assets"
FB_THUMBS_DIR = ROOT / "var" / "fb_thumbs"
EMB_CACHE = ROOT / "var" / "pilot_live" / "emb"
TOP_N = 8

# The 23 columns the cascade fills (the run_orphans SCHEMA order). The live table ALSO has
# accepted_by_user / accepted_at (lazy ALTER 2026-06-11) — DELIBERATELY omitted here so
# additive FB rows get NULL stamps and the existing stamped rows are never touched.
PROPOSAL_COLUMNS = (
    "orphan_content_id", "candidate_media_id", "candidate_post_id", "rank",
    "phash_distance", "cosine", "hook_hit", "emb_top1", "corroborated", "decision",
    "accepted_by", "confidence", "abstain_reason", "matched_candidate_id",
    "orphan_title", "orphan_asset_type", "orphan_image", "candidate_image",
    "candidate_permalink", "candidate_published_at", "candidate_format", "tau", "generated_at",
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _wal_safe_copy(src: Path, dst: Path) -> None:
    """SQLite online backup — captures the full live state incl. the -wal sidecar."""
    s = sqlite3.connect(str(src)); d = sqlite3.connect(str(dst))
    try:
        s.backup(d)
    finally:
        d.close(); s.close()


# ---------------- derive ----------------
def fb_manifest(conn) -> List[dict]:
    orphans: Dict[str, dict] = {}
    for r in conn.execute(
        "SELECT orphan_content_id, orphan_title, orphan_asset_type, orphan_drive_url, "
        "candidate_native_media_id, candidate_post_id, candidate_permalink, "
        "candidate_published_at, candidate_post_type FROM v_fb_orphan_candidates "
        "ORDER BY orphan_content_id, candidate_published_at"
    ):
        o = orphans.setdefault(r["orphan_content_id"], {
            "content_id": r["orphan_content_id"], "title": r["orphan_title"],
            "asset_type": r["orphan_asset_type"], "drive_url": r["orphan_drive_url"],
            "candidates": []})
        o["candidates"].append({
            "media_id": r["candidate_native_media_id"], "post_id": r["candidate_post_id"],
            "permalink": r["candidate_permalink"], "published_at": r["candidate_published_at"],
            "format": r["candidate_post_type"]})
    return list(orphans.values())


def cmd_derive() -> int:
    conn = db.get_connection()
    try:
        man = fb_manifest(conn)
    finally:
        conn.close()
    RUN.mkdir(parents=True, exist_ok=True)
    MANIFEST.write_text(json.dumps({"generated": _now(), "orphans": man}, indent=1))
    pairs = sum(len(o["candidates"]) for o in man)
    print(f"fb-derive: {len(man)} FB orphans | {pairs} (orphan,candidate) pairs -> {MANIFEST}")
    return 0


def _load_manifest() -> List[dict]:
    return json.loads(MANIFEST.read_text())["orphans"]


# ---------------- assets / hydrate (the live-fetch stages; run before --apply) ----------------
def _fetch_orphan_retry(session, r) -> tuple:
    """Per-orphan retry-then-skip isolation — one erroring/wedged orphan can't crash or hang
    the batch. Each Drive call inside fetch_orphan_media is already (connect,read)-timeout
    bounded; this adds a retry then a hard skip, mirroring the hardened probe."""
    for attempt in (1, 2):
        try:
            return fetch_orphan_media(session, r["content_id"], r["title"] or "", r["drive_url"], ASSETS)
        except Exception as exc:  # noqa: BLE001 — isolate: skip this orphan, keep the batch moving
            if attempt == 2:
                print(f"  [skip] {r['content_id']}: {exc!r}", file=sys.stderr, flush=True)
                return (None, 0)
            time.sleep(2)


def cmd_assets() -> int:
    from ingest import drive  # noqa: PLC0415
    man = [o for o in _load_manifest() if o["candidates"]]
    session = drive._authorized_session()  # noqa: SLF001
    ASSETS.mkdir(parents=True, exist_ok=True)
    stats = Counter(); t0 = time.time()
    for i, r in enumerate(man, 1):
        ts = time.time()
        asset_type, got = _fetch_orphan_retry(session, r)          # retry-then-skip per orphan
        stats["cached" if asset_type == "cached" else
              ("unresolvable" if asset_type is None else ("ok" if got else "empty"))] += 1
        dt = time.time() - ts
        if dt > 10:                                                # heartbeat: a slow orphan is visible
            print(f"  [slow {dt:.0f}s] {r['content_id']} -> {asset_type}/{got}", flush=True)
        if i % 25 == 0 or i == len(man):
            print(f"  == {i}/{len(man)} {dict(stats)} ({time.time()-t0:.0f}s)", flush=True)
    print(f"fb-assets done: {dict(stats)}")
    return 0


def cmd_hydrate() -> int:
    man = _load_manifest()
    ids = sorted({c["media_id"] for o in man for c in o["candidates"]})
    todo = [i for i in ids if not (FB_THUMBS_DIR / i).is_dir()]
    print(f"fb-hydrate: {len(ids)} distinct candidate ids, {len(ids)-len(todo)} cached, {len(todo)} to fetch")
    src = FBGraphThumbnailSource(FB_THUMBS_DIR)   # (connect,read) tuple timeout + retry-then-skip inside
    ok = 0; t0 = time.time()
    for i, mid in enumerate(todo, 1):
        ts = time.time()
        ok += bool(src.thumbnails_for(mid))
        dt = time.time() - ts
        if dt > 5:                                # heartbeat: a slow candidate is visible
            print(f"  [slow {dt:.0f}s] {mid}", flush=True)
        if i % 20 == 0 or i == len(todo):
            print(f"  {i}/{len(todo)} (ok {ok}, fail {i-ok}) {time.time()-t0:.0f}s", flush=True)
        time.sleep(_pace_sleep(0.0))
    print(f"fb-hydrate done: ok {ok}, fail {len(todo)-ok}")
    return 0


def _orphan_images(content_id: str) -> list:
    odir = ASSETS / _safe(content_id)
    return sorted(odir.glob("*.jpg")) if odir.is_dir() else []


# ---------------- guardrails ----------------
def backup_local_db() -> Path:
    bdir = ROOT / "backups"; bdir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    bpath = bdir / f"attribution-pre-fbcascade-{stamp}.db"
    _wal_safe_copy(Path(db.get_db_path()), bpath)
    return bpath


def foldable_text_orphans(conn, orphan_ids: Sequence[str]) -> set:
    """Manifest orphans whose match_proposals rows are ALL unstamped text-tier
    rows (scripts/run_title_orphans.py). These may be folded forward — deleted so
    the visual cascade lands as case owner; the text runner then triages them
    visual-owned and stays away. Without this, text rows for FB orphans would
    permanently trip assert_disjoint: a one-way deadlock between the runners.
    An orphan with ANY accept stamp or any non-text row is NOT foldable — that
    is a human-decided or visual-owned case, and still hard-aborts."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(match_proposals)")}
    if "method" not in cols or "accepted_at" not in cols:
        return set()  # pre-text-tier table: nothing to fold
    rows = conn.execute(
        "SELECT orphan_content_id oid, "
        "  SUM(CASE WHEN COALESCE(method,'') <> 'text' THEN 1 ELSE 0 END) other_rows, "
        "  SUM(CASE WHEN accepted_at IS NOT NULL THEN 1 ELSE 0 END) stamped "
        "FROM match_proposals GROUP BY orphan_content_id").fetchall()
    wanted = set(orphan_ids)
    return {r[0] for r in rows if r[0] in wanted and not r[1] and not r[2]}


def fold_forward_text_rows(conn, foldable: set) -> int:
    """DELETE the foldable_text_orphans rows (apply runs only — a dry-run never
    mutates). Returns rows deleted."""
    folded = 0
    ids = sorted(foldable)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        ph = ",".join("?" * len(chunk))
        folded += conn.execute(
            f"DELETE FROM match_proposals WHERE orphan_content_id IN ({ph}) "
            "AND method = 'text'", chunk).rowcount
    return folded


def assert_disjoint(conn, orphan_ids: Sequence[str], ignore: set = frozenset()) -> int:
    """Re-assert collision = 0: no FB orphan id may already exist in
    match_proposals, except ids in `ignore` (foldable text-tier cases — deleted
    on apply, hypothetically folded on dry-run). Any other clash is a real abort."""
    present = {r[0] for r in conn.execute("SELECT DISTINCT orphan_content_id FROM match_proposals")}
    clash = sorted((set(orphan_ids) & present) - set(ignore))
    if clash:
        raise SystemExit(f"ABORT: collision assumption broke — {len(clash)} FB orphan id(s) "
                         f"already in match_proposals: {clash[:5]}")
    return len(present)


def additive_insert(conn, rows: List[tuple]) -> None:
    cols = ",".join(PROPOSAL_COLUMNS)
    ph = ",".join("?" * len(PROPOSAL_COLUMNS))
    conn.executemany(f"INSERT INTO match_proposals ({cols}) VALUES ({ph})", rows)


# ---------------- proposal rows ----------------
def _projected_rows(manifest: List[dict], generated_at: str) -> List[tuple]:
    """DRY-RUN placeholders — top-TOP_N candidates per orphan, NO match scores (the real run
    fills phash/cosine/decision). Proves the additive-INSERT shape + count + stamp survival
    without the expensive match."""
    rows = []
    for o in manifest:
        for rank, c in enumerate(o["candidates"][:TOP_N]):
            rows.append((o["content_id"], c["media_id"], c["post_id"], rank,
                         None, None, None, 0, 0, "dry_run_projection",
                         None, None, "dry_run_projection", None,
                         o["title"], o["asset_type"], None, None,
                         c["permalink"], c["published_at"], c["format"], PHASH_TAU, generated_at))
    return rows


def _real_rows(manifest: List[dict], generated_at: str) -> List[tuple]:
    """--apply: the real cascade (pHash + embeddings) over cached assets/thumbnails. Vision
    adjudication on the abstain residue is a follow-up enhancement (mirrors run_orphans)."""
    thumbs = FBGraphThumbnailSource(FB_THUMBS_DIR)
    embeddings = DiskCachedEmbeddings(EMB_CACHE)
    rows = []
    for i, o in enumerate(manifest, 1):
        cid = o["content_id"]
        res = match_orphan(cid, _orphan_images(cid), [c["media_id"] for c in o["candidates"]],
                           thumbnails=thumbs, embeddings=embeddings)
        if not res.proposals:
            continue
        by_media = {c["media_id"]: c for c in o["candidates"]}
        scored = [p for p in res.proposals if p.evidence.cosine is not None]
        emb1 = max(scored, key=lambda p: p.evidence.cosine).candidate_id if scored else None
        for rank, p in enumerate(res.proposals[:TOP_N]):
            c = by_media[p.candidate_id]
            rows.append((cid, p.candidate_id, c["post_id"], rank,
                         p.evidence.phash_distance, p.evidence.cosine,
                         (None if p.evidence.hook_hit is None else int(p.evidence.hook_hit)),
                         int(p.candidate_id == emb1), 0, res.decision,
                         res.accepted_by, res.confidence, res.abstain_reason,
                         res.matched_candidate_id, o["title"], o["asset_type"], None, None,
                         c["permalink"], c["published_at"], c["format"], PHASH_TAU, generated_at))
        if i % 25 == 0:
            print(f"  matched {i}/{len(manifest)}", flush=True)
    return rows


# ---------------- run (additive insert; dry by default) ----------------
def cmd_run(apply: bool) -> int:
    man = [o for o in _load_manifest() if o["candidates"]]
    orphan_ids = [o["content_id"] for o in man]
    generated_at = _now()
    print(f"fb-run [{'APPLY' if apply else 'DRY-RUN'}]: {len(man)} FB orphans with candidates")

    # guardrail 1 — back up before any LIVE write (apply only; the dry-run never opens the
    # live DB for writing, so there is nothing to protect).
    if apply:
        backup = backup_local_db()
        print(f"  backup: {backup.name} ({backup.stat().st_size} bytes)")
    else:
        print("  backup: skipped (dry-run writes a throwaway copy, not the live DB; runs on --apply)")

    live = db.get_connection()
    try:
        foldable = foldable_text_orphans(live, orphan_ids)
        if foldable and apply:
            folded = fold_forward_text_rows(live, foldable)
            live.commit()
            print(f"  fold-forward: {len(foldable)} text-tier case(s) ({folded} rows) yielded to the visual cascade")
        elif foldable:
            print(f"  fold-forward (dry-run): {len(foldable)} unstamped text-tier case(s) would yield")
        n_orphans = assert_disjoint(live, orphan_ids, ignore=foldable)
        live_rows = live.execute("SELECT COUNT(*) FROM match_proposals").fetchone()[0]
        live_stamps = live.execute(
            "SELECT COUNT(*) FROM match_proposals WHERE accepted_at IS NOT NULL").fetchone()[0]
    finally:
        live.close()
    print(f"  collision re-check: 0 OK (live: {n_orphans} orphans, {live_rows} rows, {live_stamps} stamps)")

    if apply:
        rows = _real_rows(man, generated_at)
        target = Path(db.get_db_path()); discard = None
    else:
        rows = _projected_rows(man, generated_at)
        RUN.mkdir(parents=True, exist_ok=True)
        target = RUN / "dryrun_copy.db"
        _wal_safe_copy(Path(db.get_db_path()), target)  # the live DB is never opened for writing
        discard = target

    conn = sqlite3.connect(str(target)); conn.row_factory = sqlite3.Row
    try:
        if not apply and foldable:
            # Simulate the fold ON THE THROWAWAY COPY: apply deletes these text
            # rows before inserting, so the dry-run must too — otherwise the
            # projected insert PK-collides with the still-present text rows for
            # any foldable orphan sharing a candidate (both tiers key FB
            # candidates by the same native_post_id).
            folded_copy = fold_forward_text_rows(conn, foldable)
            print(f"  fold-forward simulated on the copy: {folded_copy} text row(s)")
        before = conn.execute("SELECT COUNT(*) FROM match_proposals").fetchone()[0]
        before_st = conn.execute("SELECT COUNT(*) FROM match_proposals WHERE accepted_at IS NOT NULL").fetchone()[0]
        additive_insert(conn, rows)
        conn.commit()
        after = conn.execute("SELECT COUNT(*) FROM match_proposals").fetchone()[0]
        after_st = conn.execute("SELECT COUNT(*) FROM match_proposals WHERE accepted_at IS NOT NULL").fetchone()[0]
        fb = conn.execute("SELECT COUNT(*) FROM match_proposals "
                          "WHERE orphan_content_id IN (SELECT orphan_content_id FROM v_fb_orphan_candidates)").fetchone()[0]
        cols = [r[1] for r in conn.execute("PRAGMA table_info(match_proposals)")]
    finally:
        conn.close()

    print(f"\n  {'(on a COPY — live untouched)' if not apply else '(on the LIVE db)'}")
    print(f"  rows   : {before} -> {after}   (+{after-before} FB)")
    print(f"  IG rows: {after-fb}   (was {before}; preserved = {after-fb == before})")
    print(f"  stamps : {before_st} -> {after_st}   (preserved = {before_st == after_st})")
    print(f"  stamp cols present: accepted_by_user={'accepted_by_user' in cols} accepted_at={'accepted_at' in cols}")
    print(f"  FB rows inserted: {fb}")
    if discard:
        discard.unlink()
        print(f"  dry-run copy discarded; LIVE match_proposals unchanged.")
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    apply = "--apply" in argv
    stage = next((a for a in argv if not a.startswith("-")), None)
    if stage == "derive":
        return cmd_derive()
    if stage == "assets":
        return cmd_assets()
    if stage == "hydrate":
        return cmd_hydrate()
    if stage == "run":
        return cmd_run(apply)
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
