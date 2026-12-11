"""Tests for ingest/title_parse.py — parser pinned on REAL production titles.

The corpus below is sampled from the 2026-07-10 hosted copy (matchable orphans),
including every drift the parser must tolerate: bracket variants, bare tags,
month-separator variants, the swapped "- April | 2026", ISO dates, campaign
suffixes, and the "Jane 2026" typo that must stay UNPARSED (never guessed).

Also covers the backfill: scope (clickup+main only), deterministic re-parse
(title fix self-heals), and dry-run writing nothing.

No network. Run: ./.venv/bin/python tests/ingest/test_title_parse.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp()
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "title_parse_test.db")

from db import db                    # noqa: E402
from ingest.title_parse import parse_title, backfill  # noqa: E402

FAILURES = []


def check(name, got, want):
    if got != want:
        FAILURES.append(f"{name}: got {got!r}, want {want!r}")


# --------------------------------------------------------------------------- #
# 1. Parser — real-world corpus, one case per drift family
# --------------------------------------------------------------------------- #
CASES = [
    # canonical convention
    ("[IG] Reel - people lose because they want it fast | June - 2026",
     ("instagram", "reel", "2026-06", "people lose because they want it fast")),
    # format inside the bracket, no month
    ("[FB Reel] What do we define as success?",
     ("facebook", "reel", None, "What do we define as success?")),
    # bare [FB], month "May - 2026"
    ("[FB] We love blaming others... | May - 2026",
     ("facebook", None, "2026-05", "We love blaming others...")),
    # leading space in bracket + SWAPPED month ("- April | 2026") — the bare
    # month tail comes OFF the hook (it was date debris, not prose)
    ("[ IG Carousel] Don't Swipe- April | 2026",
     ("instagram", "carousel", "2026-04", "Don't Swipe")),
    # campaign suffix (no month) stays out of the hook
    ("[IG Carousel] When i hear someone complain about their parents | Tea with FounderHQ 108",
     ("instagram", "carousel", None, "When i hear someone complain about their parents")),
    # month without dash ("June 2026")
    ("[FB Reel]  What do you think right now is the fastest way to make $100,000? | June 2026",
     ("facebook", "reel", "2026-06", "What do you think right now is the fastest way to make $100,000?")),
    # bare tag, no bracket
    ("IG BSU- The next era of billion dollar corporations",
     ("instagram", "bsu", None, "The next era of billion dollar corporations")),
    # ISO date in a podcast title; hook is the date -> no matchable hook
    ("[Podcast] - 2026-05-15 | My First Million Podcast",
     ("podcast", None, "2026-05", None)),
    # ISO date as a MID segment + campaign tail
    ("[IG CAROUSEL] Stop dwelling on your losses | 2026-05-11 | Recording Lyrical Lemonade",
     ("instagram", "carousel", "2026-05", "Stop dwelling on your losses")),
    # format OUTSIDE the bracket: "[IG] BSU - hook"
    ("[IG] BSU - Folding after a bad day | July - 2026",
     ("instagram", "bsu", "2026-07", "Folding after a bad day")),
    # FB Text
    ("[FB Text] Too many people burn out ...| April - 2026",
     ("facebook", "text", "2026-04", "Too many people burn out ...")),
    # the "Jane 2026" TYPO: month must stay None — never guessed
    ("[FB Reel] Share this with someone who needs encouragement | Jane 2026",
     ("facebook", "reel", None, "Share this with someone who needs encouragement")),
    # uppercase format token
    ("[IG REEL] When you're an outsider, you can break things | June - 2026",
     ("instagram", "reel", "2026-06", "When you're an outsider, you can break things")),
    # hook prose must NOT classify format ("Real" != reel; "text" mid-hook ignored)
    ("[IG] Real Knicks Fans Get It... | April - 2026",
     ("instagram", None, "2026-04", "Real Knicks Fans Get It...")),
    ("[FB] You get good at things by “doing.”  | May - 2026",
     ("facebook", None, "2026-05", "You get good at things by “doing.”")),
    # WHOLE-TITLE bracket wrap: month + pipe INSIDE the one bracket (105-title
    # production family the strict bracket regex can never close on)
    ("[ IG BSU + Fear is f*cking you up + April | 2026]",
     ("instagram", "bsu", "2026-04", "Fear is f*cking you up")),
    # wrapped family, >40-char bracket + POD tag + trailing space before ]
    ("[POD + How to Build Confidence and Self-Esteem + June - 2026 ]",
     ("podcast", None, "2026-06", "How to Build Confidence and Self-Esteem")),
    # ISO date BEFORE the first pipe stays out of the hook (review finding)
    (" [FB Reel] You Don't have time- 2026-04-06 | Tea with FounderHQ 108",
     ("facebook", "reel", "2026-04", "You Don't have time")),
    # month-year tail with NO pipe at all
    ("[IG BSU] Life is how you choose to see it- April - 2026",
     ("instagram", "bsu", "2026-04", "Life is how you choose to see it")),
    # bare month PROSE (no separator) must survive the trailing-month excision
    ("[IG] Reel - Why I love April | June - 2026",
     ("instagram", "reel", "2026-06", "Why I love April")),
    # BRACES are the same tag convention: these leaked into the hook whole and left
    # title_format NULL (2026-09 finding)
    ("{IG Reel} Nobody is coming to save you | June - 2026",
     ("instagram", "reel", "2026-06", "Nobody is coming to save you")),
    ("{BSU} Kindness is the strategy | May - 2026",
     (None, "bsu", "2026-05", "Kindness is the strategy")),
    ("{IG Carousel} Three things I got wrong at 25",
     ("instagram", "carousel", None, "Three things I got wrong at 25")),
    # a MIXED pair is not a tag — never guessed
    ("{IG Reel] Nobody is coming to save you", (None, None, None, "{IG Reel] Nobody is coming to save you")),
    # no tag at all
    ("Some untagged ticket title", (None, None, None, "Some untagged ticket title")),
    # empty / None
    ("", (None, None, None, None)),
    (None, (None, None, None, None)),
]

for title, (plat, fmt, month, hook) in CASES:
    p = parse_title(title)
    check(f"platform of {title!r}", p["title_platform"], plat)
    check(f"format of {title!r}", p["title_format"], fmt)
    check(f"month of {title!r}", p["title_month"], month)
    check(f"hook of {title!r}", p["title_hook"], hook)


# --------------------------------------------------------------------------- #
# 2. Backfill — scope, determinism, dry-run
# --------------------------------------------------------------------------- #
db.init_db()
conn = db.get_connection()
conn.execute("INSERT INTO content (content_id, title, pipeline, origin, platform) "
             "VALUES ('c1', '[IG] Reel - hello world | June - 2026', 'main', 'clickup', NULL)")
conn.execute("INSERT INTO content (content_id, title, pipeline, origin, platform) "
             "VALUES ('c2', '[FB BSU] out of scope clip', 'event', 'clickup', NULL)")
conn.execute("INSERT INTO content (content_id, title, pipeline, origin) "
             "VALUES ('sprout:1', '[IG] Reel - a caption lookalike', 'alt', 'sprout')")
conn.execute("INSERT INTO content (content_id, title, pipeline, origin, platform) "
             "VALUES ('c3', '[FB Reel] dropdown disagrees | May 2026', 'main', 'clickup', 'instagram')")
conn.commit()

# dry-run: report only, no writes
s = backfill(conn, dry_run=True)
check("dry-run scope rows", s["rows"], 2)
row = conn.execute("SELECT title_platform FROM content WHERE content_id='c1'").fetchone()
check("dry-run wrote nothing", row["title_platform"], None)

# apply
s = backfill(conn, dry_run=False)
conn.commit()
check("scope rows", s["rows"], 2)
check("platform parsed", s["platform"], 2)
check("fills-null-dropdown", s["platform_fills_null_dropdown"], 1)   # c1
check("disagrees-dropdown", s["platform_disagrees_dropdown"], 1)     # c3 fb-vs-instagram

r = dict(conn.execute("SELECT title_platform tp, title_format tf, title_month tm, title_hook th "
                      "FROM content WHERE content_id='c1'").fetchone())
check("c1 columns", (r["tp"], r["tf"], r["tm"], r["th"]),
      ("instagram", "reel", "2026-06", "hello world"))

# out-of-scope rows untouched
for cid in ("c2", "sprout:1"):
    r = conn.execute(f"SELECT title_platform FROM content WHERE content_id='{cid}'").fetchone()
    check(f"{cid} out of scope", r["title_platform"], None)

# deterministic re-parse: a fixed title overwrites stale values (no COALESCE staleness)
conn.execute("UPDATE content SET title='[FB] Text - corrected | July - 2026' WHERE content_id='c1'")
backfill(conn, dry_run=False)
conn.commit()
r = dict(conn.execute("SELECT title_platform tp, title_format tf, title_month tm "
                      "FROM content WHERE content_id='c1'").fetchone())
check("re-parse self-heals", (r["tp"], r["tf"], r["tm"]), ("facebook", "text", "2026-07"))

conn.close()

if FAILURES:
    print(f"FAIL ({len(FAILURES)}):")
    for f in FAILURES:
        print("  -", f)
    sys.exit(1)
print(f"OK — parser corpus ({len(CASES)} titles) + backfill scope/determinism/dry-run")
