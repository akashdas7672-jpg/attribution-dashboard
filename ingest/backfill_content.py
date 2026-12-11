"""One-time, idempotent backfill of structured columns onto `content` (COALESCE-safe).

READ-ONLY against ClickUp and Drive; the only writes are to the local SQLite DB. NOT
part of the daily ingest — run it explicitly. Re-running is safe: a non-null new value
refreshes the column, a null never clobbers an existing value.

Fills:
  - content.platform   — the ClickUp Platform dropdown (field 2d8d8722-…), per ticket,
                         canonicalized (see _PLATFORM_CANON) and read STRICTLY: only a value
                         matching a real dropdown option is accepted, so free text / a pasted
                         URL can never land in platform. (Distinct from content.sub_type, the
                         ClickUp "Asset Type" dropdown.)
                         --normalize-platforms rewrites existing values through the same map.
  - content.date_done  — day-precise (YYYY-MM-DD) of the ticket's ClickUp date_done.
  - content.asset_type / content.primary_asset_file_id — for the IG "orphans" (IG-titled
                         main-pipeline content with a Drive link but no matched post):
                         resolve the Drive folder (or file) to its primary renderable asset
                         and classify it static | video | carousel.

--dry-run does the same ClickUp/Drive reads and prints the same counts but writes NOTHING
(it does not even apply the schema migration), so it is safe verification evidence.

Usage:
  python ingest/backfill_content.py --dry-run             # compute + report, write nothing
  python ingest/backfill_content.py --dry-run --limit 20  # sample the Drive classify step
  python ingest/backfill_content.py                        # apply to attribution.db
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from db import db            # noqa: E402
from ingest import clickup   # noqa: E402
from ingest import drive     # noqa: E402
from ingest import predicates as _TC

# The per-ticket Platform dropdown. The build brief warned it was historically sparse, so
# this backfill READS it and REPORTS coverage (+ disagreement with the list-name platform)
# rather than trusting the 100%-coverage assumption.
FIELD_PLATFORM = "96205876-5a6c-a7cf-f00d-796c25410335"

# IG "orphan" = IG-titled main-pipeline content carrying a Drive link but no matched post.
# Same predicate the recon used (count = 434) so the asset-type split is comparable.
IG_ORPHAN_WHERE = (
    "(title LIKE '[IG%' OR title LIKE '%IG REEL%' OR lower(title) LIKE '%instagram%') "
    "AND source_drive_url LIKE '%drive.google%' "
    "AND " + _TC.unlinked_sql("content")
)

# Facebook analogue of IG_ORPHAN_WHERE — the single source for "FB orphan". FB orphans
# are identified by content.platform (Phase 0 set it reliably) rather than title markers,
# which are inconsistent for FB ("[FB Reel]" vs bare "FB BSU - ...").
FB_ORPHAN_WHERE = (
    "lower(coalesce(platform, '')) = 'facebook' "
    "AND source_drive_url LIKE '%drive.google%' "
    "AND " + _TC.unlinked_sql("content")
)

_VIDEO_PREFIX = "video/"
_IMAGE_PREFIX = "image/"


# --------------------------------------------------------------------------- #
# Platform canonicalization
# --------------------------------------------------------------------------- #
# Documented canonical vocabulary for content.platform. Format aliases collapse to the
# underlying social platform; the non-social destinations (podcast / article / international
# fv) are kept as distinct, documented categories. Social values align with the
# posts.platform vocabulary (instagram|youtube|x|tiktok|linkedin|facebook|threads|substack|
# snapchat|bluesky).
_PLATFORM_CANON = {
    "instagram": "instagram",
    "facebook": "facebook",
    "youtube": "youtube",
    "yt shorts": "youtube",                  # Shorts is a YouTube format -> collapse to youtube
    "tiktok": "tiktok",
    "linkedin": "linkedin",
    "substack": "substack",
    "threads": "threads",
    "snapchat": "snapchat",
    "x": "x",
    "twitter": "x",
    "x - twitter": "x",
    "podcast": "podcast",                    # kept: distinct destination, not a social platform
    "article": "article",                    # kept: content type, not a social platform
    "international fv": "international fv",   # kept: international-accounts grouping
}


def normalize_platform_value(value) -> Optional[str]:
    """A stored/dropdown platform value -> canonical, case-stable, or None.

    None when empty OR non-label junk: a value containing '://' or '/', or longer than 30
    chars, is free text pasted into the dropdown (e.g. a permalink), never a real option. A
    clean-but-unknown label passes through lowercased so a newly-added real dropdown option
    is not silently dropped. Idempotent: a canonical input returns unchanged."""
    if not value:
        return None
    v = str(value).strip().lower()
    if not v or "://" in v or "/" in v or len(v) > 30:
        return None
    return _PLATFORM_CANON.get(v, v)


def platform_for_task(task: dict) -> Optional[str]:
    """Canonical platform for a task, read STRICTLY from the Platform dropdown: only a value
    that matches a real dropdown OPTION is accepted (the guard — free text / a URL pasted into
    the field matches no option -> None), then canonicalized."""
    field = clickup._find_field(task, FIELD_PLATFORM)
    if not field:
        return None
    value = field.get("value")
    if value in (None, ""):
        return None
    for opt in (field.get("type_config") or {}).get("options") or []:
        if value in (opt.get("id"), opt.get("orderindex")):
            return normalize_platform_value(opt.get("name"))
    return None  # value matched no option -> never write free-text / junk to platform


def normalize_existing_platforms(conn, dry_run: bool) -> list:
    """Rewrite existing content.platform values through the canonical map (junk -> NULL).
    Returns [(old, new, count)] for every value that changed. Pure DB-side; no network."""
    rows = conn.execute(
        "SELECT platform, COUNT(*) n FROM content WHERE platform IS NOT NULL GROUP BY platform"
    ).fetchall()
    changes = []
    for r in rows:
        old, n = r["platform"], r["n"]
        new = normalize_platform_value(old)
        if new != old:
            changes.append((old, new, n))
            if not dry_run:
                conn.execute(
                    "UPDATE content SET platform = :new WHERE platform = :old",
                    {"new": new, "old": old},
                )
    return changes


# --------------------------------------------------------------------------- #
# Pure classifier (no network) — unit-tested in tests/ingest/test_backfill_content.py
# --------------------------------------------------------------------------- #
def _size(child: dict) -> int:
    try:
        return int(child.get("size") or 0)
    except (TypeError, ValueError):
        return 0


def classify_asset(title: Optional[str], children: list) -> tuple:
    """(asset_type, primary_asset_file_id) from a folder's children (or a single file as a
    one-element list).

    PRIMARY ASSET = the largest video; else the largest image; else None.
    ASSET TYPE:
      * title contains 'carousel'  -> 'carousel'  (a carousel may include a video tile, so
                                      the title wins over the has-video rule)
      * any video present          -> 'video'     (a reel, possibly + a cover image)
      * no video, >= 2 images      -> 'carousel'  (multiple still tiles)
      * no video, exactly 1 image  -> 'static'    (BSU / quote graphic)
      * nothing renderable         -> None
    """
    title_l = (title or "").lower()
    videos = [c for c in children if (c.get("mimeType") or "").startswith(_VIDEO_PREFIX)]
    images = [c for c in children if (c.get("mimeType") or "").startswith(_IMAGE_PREFIX)]
    primary = max(videos, key=_size) if videos else (max(images, key=_size) if images else None)

    if "carousel" in title_l:
        asset_type: Optional[str] = "carousel"
    elif videos:
        asset_type = "video"
    elif len(images) >= 2:
        asset_type = "carousel"
    elif len(images) == 1:
        asset_type = "static"
    else:
        asset_type = None
    return asset_type, (primary.get("id") if primary else None)


def _children_for(url: Optional[str], file_id: Optional[str]) -> list:
    """Resolve a content row's Drive link to a list of child files for classify_asset:
    a folder -> its children; a file -> a one-element list of that file's own meta."""
    if drive.classify_url(url) == "folder":
        fid = drive.extract_file_id(url)
        return drive.list_folder_children(fid) if fid else []
    fid = file_id or drive.extract_file_id(url)
    meta = drive.get_file_meta(fid) if fid else None
    return [meta] if meta else []


# --------------------------------------------------------------------------- #
# Phase 1 — ClickUp Platform + date_done (one streaming pass, no per-ticket calls)
# --------------------------------------------------------------------------- #
def pull_clickup_meta() -> dict:
    """Stream every in-scope ClickUp ticket ONCE -> {task_id: {platform, date_done,
    list_platforms}}. platform is the dropdown label normalized lowercase; date_done is
    day-precise; list_platforms is the location-derived platform(s) for a cross-check."""
    cfg = clickup.load_config()
    client = clickup.ClickUpClient(cfg["token"])
    by_id, by_name = clickup.build_platform_maps(client.list_lists(cfg["folder_id"]))
    scope = [clickup.PARENT_EVENTS_LIST_ID] + list(by_id.keys())
    meta: dict = {}
    for task in client.iter_team_tasks(cfg["workspace_id"], scope):
        if clickup.should_skip_task(task.get("name")):
            continue
        dd_iso = clickup.ms_to_iso(task.get("date_done"))
        meta[str(task.get("id"))] = {
            "platform": platform_for_task(task),   # strict + canonical (guards out free-text/junk)
            "date_done": dd_iso[:10] if dd_iso else None,
            "list_platforms": clickup.task_platforms(task, by_id, by_name),
        }
    return meta


def apply_clickup_meta(conn, meta: dict, dry_run: bool) -> dict:
    """COALESCE-safe update of content.platform / content.date_done by clickup_task_id."""
    rows = conn.execute(
        "SELECT content_id, clickup_task_id FROM content "
        "WHERE clickup_task_id IS NOT NULL AND clickup_task_id <> ''"
    ).fetchall()
    s = {"content_rows": 0, "matched_task": 0, "platform_set": 0, "date_done_set": 0,
         "dropdown_disagrees_listname": 0, "dropdown_missing_has_listname": 0}
    for r in rows:
        s["content_rows"] += 1
        m = meta.get(str(r["clickup_task_id"]))
        if not m:
            continue
        s["matched_task"] += 1
        plat, list_plats = m["platform"], (m["list_platforms"] or [])
        if plat:
            s["platform_set"] += 1
            if list_plats and plat not in [p.lower() for p in list_plats]:
                s["dropdown_disagrees_listname"] += 1
        elif list_plats:
            s["dropdown_missing_has_listname"] += 1
        if m["date_done"]:
            s["date_done_set"] += 1
        if not dry_run:
            conn.execute(
                "UPDATE content SET platform = COALESCE(:platform, platform), "
                "date_done = COALESCE(:date_done, date_done) WHERE content_id = :cid",
                {"platform": plat, "date_done": m["date_done"], "cid": r["content_id"]},
            )
    return s


# --------------------------------------------------------------------------- #
# Phase 2 — Drive asset classification for the IG orphans
# --------------------------------------------------------------------------- #
def classify_ig_orphans(conn, dry_run: bool, limit: Optional[int]) -> dict:
    rows = conn.execute(
        f"SELECT content_id, title, source_drive_url, source_drive_file_id "
        f"FROM content WHERE {IG_ORPHAN_WHERE} ORDER BY content_id"
    ).fetchall()
    s = {"orphans": len(rows), "processed": 0, "video": 0, "carousel": 0, "static": 0,
         "unclassified": 0, "primary_found": 0, "folders": 0, "files": 0, "empty": 0}
    for i, r in enumerate(rows):
        if limit is not None and i >= limit:
            break
        s["processed"] += 1
        s["folders" if drive.classify_url(r["source_drive_url"]) == "folder" else "files"] += 1
        try:
            children = _children_for(r["source_drive_url"], r["source_drive_file_id"])
        except requests.RequestException:
            children = []
        if not children:
            s["empty"] += 1
        atype, primary = classify_asset(r["title"], children)
        s[atype if atype in ("video", "carousel", "static") else "unclassified"] += 1
        if primary:
            s["primary_found"] += 1
        if not dry_run:
            conn.execute(
                "UPDATE content SET asset_type = COALESCE(:atype, asset_type), "
                "primary_asset_file_id = COALESCE(:primary, primary_asset_file_id) "
                "WHERE content_id = :cid",
                {"atype": atype, "primary": primary, "cid": r["content_id"]},
            )
    return s


# --------------------------------------------------------------------------- #
# Run
# --------------------------------------------------------------------------- #
def run(dry_run: bool, limit: Optional[int], skip_clickup: bool, skip_drive: bool) -> int:
    # dry-run touches the DB in no way at all (no migration, no UPDATE, no commit).
    if not dry_run:
        db.init_db()  # applies the additive platform/date_done/asset_type/primary_asset_file_id columns
    conn = db.get_connection()
    try:
        print(f"{'DRY-RUN: ' if dry_run else ''}backfill content columns "
              f"(read-only against ClickUp/Drive; writes only the local DB).")

        if not skip_clickup:
            print("\n[phase 1] ClickUp Platform + date_done …")
            meta = pull_clickup_meta()
            print(f"  streamed in-scope tickets   : {len(meta)}")
            s = apply_clickup_meta(conn, meta, dry_run)
            print(f"  content rows w/ task id     : {s['content_rows']}")
            print(f"  matched a streamed ticket   : {s['matched_task']}")
            print(f"  platform (dropdown) set     : {s['platform_set']}")
            print(f"  date_done set               : {s['date_done_set']}")
            print(f"  dropdown != list-name       : {s['dropdown_disagrees_listname']}  "
                  f"(dropdown empty but list-name present: {s['dropdown_missing_has_listname']})")

        if not skip_drive:
            print("\n[phase 2] Drive asset classification (IG orphans) …")
            if not drive.drive_available():
                print("  Drive not configured (no token.json) — SKIPPED. "
                      "Run `python ingest/drive.py authorize` first.")
            else:
                s = classify_ig_orphans(conn, dry_run, limit)
                print(f"  IG orphans (recon: 434)     : {s['orphans']}")
                print(f"  processed                   : {s['processed']}  "
                      f"(folders {s['folders']} / files {s['files']}; empty fetch {s['empty']})")
                print(f"  asset_type video            : {s['video']}")
                print(f"            carousel          : {s['carousel']}")
                print(f"            static            : {s['static']}")
                print(f"            unclassified      : {s['unclassified']}")
                print(f"  primary_asset_file_id found : {s['primary_found']}")

        if dry_run:
            print("\nDRY-RUN: no DB writes (schema unchanged).")
        else:
            conn.commit()
            print("\nCommitted to attribution.db.")
    finally:
        conn.close()
    return 0


def run_normalize(dry_run: bool) -> int:
    """One-time: rewrite existing content.platform through the canonical map (junk -> NULL).
    Prints the before distribution, the remaps, and the resulting after distribution.
    Pure DB-side — no ClickUp/Drive calls."""
    if not dry_run:
        db.init_db()
    conn = db.get_connection()
    try:
        before = {r["platform"]: r["n"] for r in conn.execute(
            "SELECT platform, COUNT(*) n FROM content WHERE platform IS NOT NULL GROUP BY platform"
        )}
        changes = normalize_existing_platforms(conn, dry_run)
        if not dry_run:
            conn.commit()
        # Projected after (works for dry-run too; equals the real after on an applied run).
        after: dict = dict(before)
        for old, new, n in changes:
            after[old] = after.get(old, 0) - n
            if new is not None:
                after[new] = after.get(new, 0) + n
        after = {k: v for k, v in after.items() if v > 0}

        print(f"{'DRY-RUN: ' if dry_run else ''}platform normalization — {len(changes)} value(s) remapped:")
        for old, new, n in sorted(changes, key=lambda c: -c[2]):
            print(f"  {old!r:48} -> {('NULL' if new is None else repr(new)):14} ({n} row(s))")
        print("\n  BEFORE -> AFTER (content.platform distribution):")
        for p in sorted(set(before) | set(after), key=lambda k: -after.get(k, 0)):
            print(f"    {p:18} {before.get(p, 0):>4} -> {after.get(p, 0):>4}")
        null_now = sum(n for old, new, n in changes if new is None)
        if null_now:
            print(f"  (+{null_now} row(s) set to NULL — junk/non-label values)")
        print("\nDRY-RUN: no DB writes." if dry_run else "\nCommitted to attribution.db.")
        return 0
    finally:
        conn.close()


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Backfill content.platform/date_done/asset_type/primary_asset_file_id "
                    "(read-only against ClickUp/Drive; writes only attribution.db)."
    )
    parser.add_argument("--dry-run", action="store_true", help="Compute + report; write nothing.")
    parser.add_argument("--limit", type=int, default=None, help="Cap the Drive-classify step to N orphans.")
    parser.add_argument("--skip-clickup", action="store_true", help="Skip phase 1 (Platform/date_done).")
    parser.add_argument("--skip-drive", action="store_true", help="Skip phase 2 (asset classification).")
    parser.add_argument("--normalize-platforms", action="store_true",
                        help="One-time: rewrite existing content.platform through the canonical "
                             "map (junk -> NULL) and print before/after. No ClickUp/Drive calls.")
    args = parser.parse_args(argv)
    if args.normalize_platforms:
        return run_normalize(args.dry_run)
    try:
        return run(dry_run=args.dry_run, limit=args.limit,
                   skip_clickup=args.skip_clickup, skip_drive=args.skip_drive)
    except clickup.ConfigError as exc:
        print(f"[backfill] {exc}", file=sys.stderr)
        return 2
    except requests.HTTPError as exc:
        print(f"[backfill] ClickUp API error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
