"""Seed the channels registry + effective-dated ownership.

    ./.venv/bin/python scripts/seed_channels.py [--dry-run]

Idempotent (INSERT OR IGNORE on channels; ownership keyed by (channel, person,
effective_from); brand/notes only fill NULLs) — safe to re-run, and it never
clobbers UI edits. The seed is a STARTING POINT, not truth: everything it writes
is correctable in the Channel Owners screen.

Sources, in order:
1. DISCOVERED — every distinct (platform, handle) in posts, plus the Sprout profile
   roster (data/sprout_profiles.csv) for tracked profiles that haven't posted yet.
2. DRIVE DOCS — alt handles enumerated from "Alt Handle Logins" and "Handle Setup
   April 7" (HANDLE NAMES ONLY — those docs contain plaintext account credentials,
   which are deliberately never read into this file, the DB, or any log).
3. OWNERSHIP —
   * origin owners from "Handle Setup April 7" (effective 2026-04-07), including
     Corey's April priorities corroborated by her "Day to Day Structure" doc;
   * current owners from Rafael's "Priority lists" (updated Jun 27) — that doc is
     NOT accessible to this account, so the mapping is seeded exactly as stated in
     the build brief and marked so in `note`;
   * the one known handover (Social Media Advice: Mateo -> Shay) is encoded as
     a CLOSED April range + an open Jun-27 range — the strict close-and-open shape.
   Platform-level grants ("Bella -> Facebook") land on kind='platform' fallback
   channels; several people sharing a platform is faithfully seeded as concurrent
   co-ownership (the priority list really does assign IG to four people).
"""
from __future__ import annotations

import argparse
import csv
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from db import db  # noqa: E402
from ingest.auto_credit import CREDIT_START  # noqa: E402 — the automated rules' global floor
from ingest.sprout import NETWORK_TO_PLATFORM  # noqa: E402
from web.registry import KNOWN_PLATFORMS, channel_id_for, handle_key  # noqa: E402

ROSTER_CSV = ROOT / "data" / "sprout_profiles.csv"

APR7 = "2026-04-07"   # Handle Setup April 7 (origin owners)
JUN27 = "2026-06-27"  # Priority lists update (current owners)
JUN26 = "2026-06-26"  # last day of a range closed by the Jun-27 handover

SRC_DISCOVERED = "discovered"
SRC_ROSTER = "discovered:sprout-roster"
SRC_ALT_LOGINS = "drive:alt-handle-logins"
SRC_SETUP = "drive:handle-setup-apr7"
SEED_SETUP = "seed:handle-setup-apr7"
SEED_D2D = "seed:day-to-day-structure-apr"
SEED_PRIORITY = "seed:priority-list-jun27"
SEED_AUTO = "seed:auto-credit-rules"
NOTE_PRIORITY = "per build brief — Priority lists doc inaccessible to this account"

# ---------------------------------------------------------------------------- #
# Drive-doc channels (HANDLE NAMES ONLY — no credentials, ever). `handle` is the
# best-known posts.handle join string: where the account already posts, the EXACT
# Sprout display name; where it doesn't yet, the doc's name (correctable in-UI
# once Sprout starts reporting it). @handles ride in notes for recognisability.
# ---------------------------------------------------------------------------- #
DOC_CHANNELS = [
    # --- Alt Handle Logins (Corey's five alt brands) ---
    ("Morning Thoughts", "tiktok", "Morning Thoughts", "Morning Thoughts", SRC_ALT_LOGINS, "@morningthoughts", 1),
    ("Morning Thoughts", "instagram", "Morning Thoughts", "Morning Thoughts", SRC_ALT_LOGINS, "@morningthoughts", 1),
    ("MoAlt Moments", "tiktok", "MoAlt Moments", "MoAlt Moments", SRC_ALT_LOGINS, "@moalt.moments", 1),
    ("MoAlt Moments", "instagram", "MoAlt Moments", "MoAlt Moments", SRC_ALT_LOGINS, "@moaltmoments", 1),
    ("Action Daily", "tiktok", "Action Daily", "Action Daily", SRC_ALT_LOGINS, "@actiondaily", 1),
    ("Action Daily", "instagram", "Action Daily", "Action Daily", SRC_ALT_LOGINS, "@actiondaily", 1),
    ("Ask The Page", "tiktok", "Ask The Page", "Ask The Page", SRC_ALT_LOGINS, "@ask.the.page (TikTok only)", 1),
    ("AstroAlt", "tiktok", "AstroAlt", "AstroAlt", SRC_ALT_LOGINS, "@astroalt2", 1),
    ("AstroAlt", "instagram", "AstroAlt", "AstroAlt", SRC_ALT_LOGINS, "@astro.alt", 1),
    # --- Handle Setup April 7 ---
    ("shoppinglive01", "instagram", "shoppinglive01", "Live Shopping", SRC_SETUP, "@shoppinglive01", 1),
    ("shoppinglive01", "tiktok", "shopping.live.01", "Live Shopping", SRC_SETUP, "@shopping.live.01", 1),
    ("motivationmoments01", "instagram", "motivationmoments01", "Motivation Moments", SRC_SETUP, "@motivationmoments01", 1),
    ("motivationmoments01", "tiktok", "motivation.moments", "Motivation Moments", SRC_SETUP, "@motivation.moments", 1),
    ("Dailyinspire1 (YouTube Shorts)", "youtube", "Dailyinspire1", "Daily Inspire", SRC_SETUP, "YT Shorts channel made by Nell (name unconfirmed)", 1),
    ("hopefeed2026 (YouTube Shorts)", "youtube", "hopefeed2026", "Hope Feed", SRC_SETUP, "YT Shorts channel made by Nell (name unconfirmed)", 1),
    ("socialtips40", "instagram", "socialtips40", "Social Media Advice", SRC_SETUP, "@socialtips40 (IG side of Social Media Advice)", 1),
    ("FounderHQ Insight Feed", "threads", "FounderHQinsightfeed", "FounderHQ Insight Feed", SRC_SETUP, "@founderhqinsightfeed", 1),
    ("FounderHQ Insight Feed", "instagram", "FounderHQinsightfeed", "FounderHQ Insight Feed", SRC_SETUP, "@founderhqinsightfeed", 1),
    ("FounderHQ Insight Feed", "tiktok", "founderhqinsightf", "FounderHQ Insight Feed", SRC_SETUP, "@founderhqinsightf (doc flags handle as pending)", 1),
    ("content.tips.daily", "instagram", "content.tips.daily", "Social Content Tips", SRC_SETUP, "@content.tips.daily", 1),
    ("content.tips.daily", "tiktok", "content.tips.daily", "Social Content Tips", SRC_SETUP, "@content.tips.daily", 1),
    ("CreatorsMakers-fv (YouTube)", "youtube", "CreatorsMakers-fv", "Makers & Builders", SRC_SETUP, "YT side of makers.and.builders", 1),
    ("Weekly Rant", "threads", "weeklyrant", "Weekly Rant", SRC_SETUP, "@weeklyrant", 1),
    ("Weekly Rant", "tiktok", "weekly.rant", "Weekly Rant", SRC_SETUP, "@weekly.rant", 1),
    ("Weekly Rant", "youtube", "WeeklyRant", "Weekly Rant", SRC_SETUP, "YT Shorts WeeklyRant", 1),
    ("One Life", "instagram", "onelifepage", "One Life", SRC_SETUP, "@onelifepage", 1),
    ("One Life", "threads", "onelifepage", "One Life", SRC_SETUP, "@onelifepage", 1),
    ("One Life", "tiktok", "onelifepage2", "One Life", SRC_SETUP, "@onelifepage2", 1),
    ("TrainingA1", "instagram", "TrainingA1", "The Grit (training)", SRC_SETUP, "Train - COOKED (training account, dead)", 0),
    ("TrainingA1", "tiktok", "TrainingA1", "The Grit (training)", SRC_SETUP, "Train - COOKED (training account, dead)", 0),
    ("TrainingB2", "instagram", "TrainingB2", "Be Accountable (training)", SRC_SETUP, "Train - COOKED (training account, dead)", 0),
    ("TrainingB2", "tiktok", "TrainingB2", "Be Accountable (training)", SRC_SETUP, "Train - COOKED (training account, dead)", 0),
]

# Platform-level fallback channels: facebook/instagram/snapchat carry the Jun-27
# priority grants; threads carries Larry's whole-platform rule (see below).
PLATFORM_CHANNELS = ["facebook", "instagram", "snapchat", "threads"]

# brand labels for channels that already exist via discovery (fill-if-NULL).
BRAND_LABELS = {
    "Uncalt": [("tiktok", "Uncle Alt"), ("instagram", "UncleAlt"), ("facebook", "Uncalt")],
    "Positive Signal": [(p, "Positive Signal") for p in
                               ("facebook", "youtube", "instagram", "tiktok", "x")],
    "FounderHQ Video Experience": [(p, "FounderHQ Video Experience") for p in
                                 ("facebook", "x", "instagram", "youtube", "tiktok")],
    "Bright Side": [("instagram", "BrightSide"), ("instagram", "Bright Side"),
                     ("facebook", "BrightSide")],
    "Attention Economy": [("tiktok", "Attention Economy"),
                              ("youtube", "Attention Economy Shorts"),
                              ("facebook", "Attention Economy Clips")],
    "Social Media Advice": [("youtube", "Social Media Advice"), ("tiktok", "Social Media Advice")],
    "Willow Market TV": [("facebook", "Willow Market TV"), ("youtube", "WillowMarketTV")],
    "Daily Inspire": [("instagram", "dailyinspire1"), ("tiktok", "Dailyinspire1"),
                        ("facebook", "Daily Inspire")],
    "Hope Feed": [("instagram", "hopefeed2026"), ("tiktok", "Hopefeed"),
                       ("facebook", "Hope Feed")],
    "Morning Thoughts": [("youtube", "Morning Thoughts"), ("facebook", "Morning Thoughts")],
    "Makers & Builders": [("instagram", "makers.and.builders"), ("tiktok", "makers.and.builders"),
                          ("facebook", "Makers & Builders")],
    "Weekly Rant": [("facebook", "Weekly Rant"), ("instagram", "Weekly Rant")],
}

# ---------------------------------------------------------------------------- #
# Ownership: explicit effective-dated ranges. (platform, handle) | 'platform:<p>',
# person_id, from, to (None = current), source, note.
# ---------------------------------------------------------------------------- #
def _handles(brand_pairs, extra=()):
    return list(brand_pairs) + list(extra)


OWNERSHIP = []


def _own(pairs, person, frm, to, source, note=None):
    for platform, handle in pairs:
        OWNERSHIP.append((platform, handle, person, frm, to, source, note))


# --- Origin owners: Handle Setup April 7 (open unless later superseded) ---
_own([("instagram", "shoppinglive01"), ("tiktok", "shopping.live.01"),
      ("instagram", "motivationmoments01"), ("tiktok", "motivation.moments")],
     "corey.knight", APR7, None, SEED_SETUP, "set up w/ Nell")
_own([("instagram", "dailyinspire1"), ("tiktok", "Dailyinspire1"),
      ("youtube", "Dailyinspire1"),
      ("instagram", "hopefeed2026"), ("tiktok", "Hopefeed"),
      ("youtube", "hopefeed2026")],
     "bram.ford", APR7, None, SEED_SETUP, None)
# Social Media Advice: Mateo's origin range is CLOSED by the Jun-27 handover to
# Shay — the one seeded reassignment, in the strict close-and-open shape.
_own([("youtube", "Social Media Advice"), ("tiktok", "Social Media Advice"),
      ("instagram", "socialtips40")],
     "mateo.grant", APR7, JUN26, SEED_SETUP, "set up w/ Nell; handed to Shay Jun 27")
_own([("threads", "FounderHQinsightfeed"), ("instagram", "FounderHQinsightfeed"),
      ("tiktok", "founderhqinsightf")],
     "mateo.grant", APR7, None, SEED_SETUP, "set up w/ Nell")
_own([("instagram", "content.tips.daily"), ("tiktok", "content.tips.daily"),
      ("instagram", "makers.and.builders"), ("tiktok", "makers.and.builders"),
      ("youtube", "CreatorsMakers-fv")],
     "emmett.ross", APR7, None, SEED_SETUP, None)
# --- Corey's April priorities ("Day to Day Structure", Priorities from Rafael) ---
_own([("tiktok", "Morning Thoughts"), ("instagram", "Morning Thoughts"),
      ("youtube", "Morning Thoughts"),
      ("tiktok", "Action Daily"), ("instagram", "Action Daily"),
      ("tiktok", "MoAlt Moments"), ("instagram", "MoAlt Moments"),
      ("tiktok", "AstroAlt"), ("instagram", "AstroAlt"),
      ("tiktok", "Ask The Page")],
     "corey.knight", APR7, None, SEED_D2D, "April priorities from Rafael (Corey's doc)")

# --- Current owners: Priority lists (Rafael, updated Jun 27) — per build brief ---
_own([("platform", "facebook")], "bella.kent", JUN27, None, SEED_PRIORITY, NOTE_PRIORITY)
_own([("platform", "instagram")], "bram.ford", JUN27, None, SEED_PRIORITY, NOTE_PRIORITY)
_own(BRAND_LABELS["Uncalt"], "bram.ford", JUN27, None, SEED_PRIORITY, NOTE_PRIORITY)
# Emmett: platform:instagram only. The original priority-list reading ALSO gave
# him platform:facebook — CORRECTED 2026-07-09 (Rafael): he was never on Español,
# so the platform-FB fallback credited him Español posts with no historical truth.
# The stale row is removed by RETIREMENTS below; his MPL + handle grants stay.
_own([("platform", "instagram")],
     "emmett.ross", JUN27, None, SEED_PRIORITY, NOTE_PRIORITY)
_own(BRAND_LABELS["Positive Signal"], "emmett.ross", JUN27, None, SEED_PRIORITY, NOTE_PRIORITY)
_own(BRAND_LABELS["FounderHQ Video Experience"], "corey.knight", JUN27, None, SEED_PRIORITY, NOTE_PRIORITY)
_own([("platform", "instagram")], "julia.fenn", JUN27, None, SEED_PRIORITY, NOTE_PRIORITY)
_own(BRAND_LABELS["Bright Side"], "julia.fenn", JUN27, None, SEED_PRIORITY, NOTE_PRIORITY)
_own([("platform", "instagram")], "sam.avery", JUN27, None, SEED_PRIORITY, NOTE_PRIORITY)
_own([("platform", "snapchat")], "jjfreelance@example.com", JUN27, None, SEED_PRIORITY, NOTE_PRIORITY)
_own(BRAND_LABELS["Attention Economy"], "jjfreelance@example.com", JUN27, None, SEED_PRIORITY, NOTE_PRIORITY)
_own(_handles(BRAND_LABELS["Social Media Advice"], [("instagram", "socialtips40")]),
     "shfreelance2010@example.com", JUN27, None, SEED_PRIORITY, NOTE_PRIORITY)
_own(BRAND_LABELS["Willow Market TV"], "shfreelance2010@example.com", JUN27, None, SEED_PRIORITY, NOTE_PRIORITY)

# --- Automated entities: owners of the handles their auto_credit rules cover ---
# Same ownership model as humans — their posting volume flows through the exact
# effective-dated attribution everyone else gets; the AUTOMATED badge is the only
# difference. Effective from the rules' global floor (auto_credit.CREDIT_START).
# Larry's Threads rule covers the WHOLE platform (every account, Arabic included
# via the Arabic rule), so it seeds as the platform:threads fallback owner — new
# Threads handles are covered automatically, exactly like the rule. The
# @founderhq text-only X rule is deliberately NOT seeded: it is per-post
# (text-vs-video), not per-handle, and ownership is channel-granular.
_own([("platform", "threads")], "larry", CREDIT_START, None, SEED_AUTO,
     "auto_credit: every Threads account -> Larry")
_own([("x", "Team FounderHQ"), ("x", "FounderHQ Video Experience")],
     "larry", CREDIT_START, None, SEED_AUTO,
     "auto_credit: @teamfounderhq + @founderhqtv on X -> Larry")
_own([("facebook", "المؤسس الأول"), ("instagram", "FounderHQ Video Experience بالعربي"),
      ("youtube", "المؤسس الأول")],
     "larry", CREDIT_START, None, SEED_AUTO,
     "auto_credit: FV Arabic, all platforms -> Larry")
# Español + Brazil -> Larry (Rafael 2026-07-09: "all espanol / all Brazil / all
# arabic … not hindi"). Handle-level on the platforms these accounts exist on;
# Threads (founderhqespanol/founderhqbrazil) is already Larry via platform:threads,
# and Arabic is seeded above — so only the non-Threads handles are added here.
# Effective from CREDIT_START so Larry's international coverage is uniform.
# NOTE: Hindi is DELIBERATELY excluded (no Hindi account exists yet anyway; if
# one appears it stays unowned until explicitly assigned — never a fallback grab).
_own([("facebook", "Founder Prime - Español"),
      ("instagram", "FounderHQ Video Experience Español"),
      ("facebook", "Founder Prime Brasil"),
      ("instagram", "FounderHQ Video Experience Brasil"),
      ("youtube", "FounderHQ Brasil")],
     "larry", CREDIT_START, None, SEED_AUTO,
     "Español + Brazil, all platforms -> Larry (Rafael 2026-07-09)")
_own([("facebook", "FounderHQ Video Experience")], "perplexity-computers",
     CREDIT_START, None, SEED_AUTO,
     "auto_credit: FVVE FB -> Perplexity (rule scopes in-feed FACEBOOK_POST; "
     "ownership is channel-granular so the page seeds whole)")


# ---------------------------------------------------------------------------- #
# RETIREMENTS — ownership grants the team has explicitly RETRACTED (a correction,
# not a handover: there's no correct history to preserve, so the range is DELETED,
# not closed). Applied at most ONCE each (bookkept, key 'retire|...'), so a
# re-run never re-deletes a range the team may have re-created in the UI, and —
# crucially — the ADD loop's own bookkeeping means the retired grant is never
# re-added by a re-seed either. Each: (channel_id, person_id, effective_from, reason).
# ---------------------------------------------------------------------------- #
RETIREMENTS = [
    ("platform:facebook", "emmett.ross", JUN27,
     "Rafael 2026-07-09: Emmett was never on Español; the platform-FB fallback "
     "credited him Español posts with no historical truth. MPL + handle grants keep."),
]


# ---------------------------------------------------------------------------- #
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _cid(platform: str, handle: str) -> str:
    if platform == "platform":
        return channel_id_for(handle, None, "platform")
    return channel_id_for(platform, handle, "handle")


def _load_key_map(conn) -> dict:
    """(platform, handle_key) -> channel_id for every existing handle channel.
    Dedupes by the drift-tolerant key: Sprout display-name variants of one account
    ("Bright Side" vs "BrightSide") must stay ONE channel, or ownership would
    double-credit its posts."""
    return {(r["platform"], handle_key(r["handle"])): r["channel_id"]
            for r in conn.execute(
                "SELECT channel_id, platform, handle FROM channels WHERE kind = 'handle'")}


def _ensure_channel(conn, key_map, display_name, platform, handle,
                    brand, source, notes, is_active=1) -> tuple[str, bool]:
    key = (platform, handle_key(handle))
    if key in key_map:
        return key_map[key], False
    channel_id = _cid(platform, handle)
    cur = conn.execute(
        "INSERT OR IGNORE INTO channels (channel_id, display_name, platform, handle, "
        "kind, brand, is_active, source, notes, created_at) "
        "VALUES (?,?,?,?,'handle',?,?,?,?,?)",
        (channel_id, display_name, platform, handle, brand, is_active,
         source, notes, _now_iso()))
    key_map[key] = channel_id
    # rowcount 0 = a slug collision with an existing row the key_map didn't cover
    # (different handle_key, same slug) — report honestly, don't count a create
    return channel_id, bool(cur.rowcount)


# Seed bookkeeping: every ownership grant / brand fill is applied AT MOST ONCE,
# ever — recorded here by key. Without this, a re-run would resurrect rows the
# team deliberately deleted or date-corrected in the UI (the exact-row probe
# can't tell "never seeded" from "seeded then corrected"). Lives in the same
# SQLite file; created by the seed itself (nothing else reads it).
def _applied_keys(conn) -> set:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS seed_registry_applied ("
        "  seed_key   TEXT PRIMARY KEY,"
        "  applied_at TEXT)")
    return {r["seed_key"] for r in conn.execute("SELECT seed_key FROM seed_registry_applied")}


def _mark_applied(conn, key: str) -> None:
    conn.execute("INSERT OR IGNORE INTO seed_registry_applied (seed_key, applied_at) "
                 "VALUES (?, ?)", (key, _now_iso()))


def seed(conn, dry_run: bool = False) -> dict:
    stats = {"channels_posts": 0, "channels_roster": 0, "channels_docs": 0,
             "channels_platform": 0, "brands_filled": 0, "ownership_added": 0,
             "ownership_skipped_existing": 0, "ownership_missing_person": [],
             "ownership_missing_channel": [], "ownership_retired": 0}

    key_map = _load_key_map(conn)

    # 1) DISCOVERED — every distinct (platform, handle) that has posted. Name-drift
    # variants of one account dedupe onto the first-seen channel via handle_key.
    for r in conn.execute(
            "SELECT platform, handle, COUNT(*) AS n FROM posts "
            "WHERE COALESCE(handle,'') != '' AND COALESCE(platform,'') != '' "
            "GROUP BY platform, handle ORDER BY n DESC"):
        if r["platform"] not in KNOWN_PLATFORMS:
            continue
        _, created = _ensure_channel(conn, key_map, r["handle"], r["platform"],
                                     r["handle"], None, SRC_DISCOVERED, None)
        stats["channels_posts"] += 1 if created else 0

    # 2) Sprout profile roster — tracked profiles that haven't posted yet.
    if ROSTER_CSV.exists():
        with ROSTER_CSV.open() as fh:
            for row in csv.DictReader(fh):
                platform = NETWORK_TO_PLATFORM.get((row.get("Type") or "").strip().lower())
                name = (row.get("Name") or "").strip()
                if not platform or not name or platform not in KNOWN_PLATFORMS:
                    continue
                _, created = _ensure_channel(conn, key_map, name, platform, name,
                                             None, SRC_ROSTER, None)
                stats["channels_roster"] += 1 if created else 0

    # 3) Drive-doc alt handles (names only).
    for display, platform, handle, brand, source, notes, active in DOC_CHANNELS:
        _, created = _ensure_channel(conn, key_map, display, platform, handle,
                                     brand, source, notes, active)
        stats["channels_docs"] += 1 if created else 0

    # 4) Platform-level fallback channels.
    for platform in PLATFORM_CHANNELS:
        cid = channel_id_for(platform, None, "platform")
        cur = conn.execute(
            "INSERT OR IGNORE INTO channels (channel_id, display_name, platform, handle, "
            "kind, brand, is_active, source, notes, created_at) "
            "VALUES (?,?,?,NULL,'platform',NULL,1,?,?,?)",
            (cid, f"{platform.title()} (whole platform)", platform, SEED_PRIORITY,
             "fallback owner: covers posts with no handle-level owner", _now_iso()))
        stats["channels_platform"] += 1 if cur.rowcount else 0

    applied = _applied_keys(conn)

    # 5) Brand labels on discovered channels — applied at most ONCE per channel
    # (bookkept), and only into NULL: a brand the team cleared in the UI stays
    # cleared on re-run.
    for brand, pairs in BRAND_LABELS.items():
        for platform, handle in pairs:
            cid = key_map.get((platform, handle_key(handle)))
            if not cid:
                continue
            key = f"brand|{cid}"
            if key in applied:
                continue
            cur = conn.execute(
                "UPDATE channels SET brand = ? WHERE channel_id = ? AND brand IS NULL",
                (brand, cid))
            stats["brands_filled"] += cur.rowcount or 0
            _mark_applied(conn, key)
            applied.add(key)

    # 6) Ownership ranges — resolved through the SAME drift-tolerant key map, so a
    # grant lands on the deduped channel whatever spelling the seed data used.
    # Each grant applies at most ONCE ever (bookkept): UI deletions and date
    # corrections are never resurrected by a re-run.
    people = {r["person_id"] for r in conn.execute("SELECT person_id FROM people")}
    for platform, handle, person, frm, to, source, note in OWNERSHIP:
        if platform == "platform":
            cid = channel_id_for(handle, None, "platform")
        else:
            cid = key_map.get((platform, handle_key(handle))) or _cid(platform, handle)
        key = f"own|{cid}|{person}|{frm}"
        if key in applied:
            stats["ownership_skipped_existing"] += 1
            continue
        if person not in people:
            stats["ownership_missing_person"].append((person, cid))
            continue
        if not conn.execute("SELECT 1 FROM channels WHERE channel_id = ?", (cid,)).fetchone():
            stats["ownership_missing_channel"].append(cid)
            continue
        if not conn.execute(
                "SELECT 1 FROM channel_ownership WHERE channel_id = ? AND person_id = ? "
                "AND effective_from = ?", (cid, person, frm)).fetchone():
            conn.execute(
                "INSERT INTO channel_ownership (channel_id, person_id, effective_from, "
                "effective_to, source, note, created_at, created_by) "
                "VALUES (?,?,?,?,?,?,?,'seed')",
                (cid, person, frm, to, source, note, _now_iso()))
            stats["ownership_added"] += 1
        else:
            stats["ownership_skipped_existing"] += 1
        _mark_applied(conn, key)
        applied.add(key)

    # 7) Retirements — delete retracted ownership ranges, once each (bookkept).
    # Runs AFTER the add loop so a same-run add-then-retire (fresh DB) nets to
    # deleted; on an existing DB the add is already bookkept-skipped and this
    # just removes the stale row.
    for cid, person, frm, reason in RETIREMENTS:
        key = f"retire|{cid}|{person}|{frm}"
        if key in applied:
            continue
        conn.execute(
            "DELETE FROM channel_ownership WHERE channel_id = ? AND person_id = ? "
            "AND effective_from = ?", (cid, person, frm))
        stats["ownership_retired"] += 1
        _mark_applied(conn, key)
        applied.add(key)

    if dry_run:
        conn.rollback()
    else:
        conn.commit()
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true",
                    help="report what would be seeded, write nothing")
    args = ap.parse_args()

    db.init_db()  # boot-equivalent: makes sure the registry tables exist
    conn = db.get_connection()
    try:
        stats = seed(conn, dry_run=args.dry_run)
    finally:
        conn.close()

    mode = "DRY RUN — nothing written" if args.dry_run else "seeded"
    print(f"[seed_channels] {mode} into {db.get_db_path()}")
    print(f"  channels from posts:    +{stats['channels_posts']}")
    print(f"  channels from roster:   +{stats['channels_roster']}")
    print(f"  channels from docs:     +{stats['channels_docs']}")
    print(f"  platform channels:      +{stats['channels_platform']}")
    print(f"  brand labels filled:     {stats['brands_filled']}")
    print(f"  ownership ranges added: +{stats['ownership_added']} "
          f"(skipped existing: {stats['ownership_skipped_existing']})")
    print(f"  ownership ranges retired: -{stats['ownership_retired']}")
    for person, cid in stats["ownership_missing_person"]:
        print(f"  WARNING: person '{person}' not in people — skipped ownership of {cid}")
    for cid in stats["ownership_missing_channel"]:
        print(f"  WARNING: channel '{cid}' missing — ownership skipped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
