"""posts.duration_secs backfill from A.I.R. — the half of the corpus air_posts skips.

air_posts INSERTS only rows whose post_key we do not already hold (17,711 of
88,604 in the 2025-01-01 preview). The other 57,262 arrive from Sprout first, and
A.I.R. knows many of their runtimes. Until this pass existed, duration was
populated ONLY on A.I.R.-originated rows, so a ticket with a perfectly good Drive
duration scored no duration bonus purely because its candidate happened to come
from Sprout — an asymmetry with no defensible reason.

The tests pin the three properties that make an UPDATE pass over the whole posts
table safe:

  * it fills NULLs and NEVER overwrites;
  * it matches on post_key ONLY — the dedup index's own canonical id — so a row
    can only be enriched from the A.I.R. record for the same real post;
  * A.I.R.'s 0 and -1 sentinels never become durations.

A.I.R. is not dialled: `_fetch` is monkeypatched. No pytest.

    python3 tests/ingest/test_air_durations.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="airdur_")) / "t.db")
os.environ["AIR_DATABASE_URL"] = "postgres://stub/never-dialled"

from db import db  # noqa: E402
from ingest import air_durations as AD  # noqa: E402
from web.post_key import post_key  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


# Two spellings of ONE real Instagram post — exactly what post_key exists to bridge.
SPROUT_URL = "https://www.instagram.com/p/AAAAAAAAAAA/"
AIR_URL = "https://instagram.com/reel/AAAAAAAAAAA/?igsh=tracking"
OTHER_URL = "https://www.instagram.com/p/BBBBBBBBBBB/"
HAS_URL = "https://www.instagram.com/p/CCCCCCCCCCC/"
UNSEEN_URL = "https://www.instagram.com/p/ZZZZZZZZZZZ/"

db.init_db()
c = db.get_connection()


def held(pid, url, *, source="sprout", duration=None):
    c.execute(
        "INSERT INTO posts(post_id, platform, permalink, post_key, source, duration_secs) "
        "VALUES(?,?,?,?,?,?)", (pid, "instagram", url, post_key(url), source, duration))


held("sp1", SPROUT_URL)                       # Sprout row, no duration — the target
held("sp2", OTHER_URL)                        # Sprout row A.I.R. has no duration for
held("sp3", HAS_URL, duration=99.0)           # already has one — must not be touched
held("nokey", "https://example.com/opaque")   # post_key abstains
c.commit()
c.close()

AIR_ROWS = [
    # A.I.R.'s spelling of the SAME post as sp1 — different URL form, same key.
    {"post_url": AIR_URL, "duration_seconds": 42},
    # A different real duration for a post we already have one for.
    {"post_url": HAS_URL, "duration_seconds": 7},
    # Sentinels A.I.R. writes that are NOT durations.
    {"post_url": OTHER_URL, "duration_seconds": 0},
    {"post_url": "https://www.instagram.com/p/DDDDDDDDDDD/", "duration_seconds": -1},
    # A post we do not hold at all.
    {"post_url": UNSEEN_URL, "duration_seconds": 55},
    # Unkeyable.
    {"post_url": "https://example.com/opaque-air", "duration_seconds": 33},
]
AD._fetch = lambda dsn, since: list(AIR_ROWS)  # noqa: SLF001

print("keying — post_key bridges the two URL forms, nothing else does:")
check("A.I.R.'s /reel/ + tracking form reduces to the SAME key as Sprout's /p/ form",
      post_key(AIR_URL), post_key(SPROUT_URL))
dry = AD.run(dry_run=True)
check("all six A.I.R. rows read", dry["air_rows"], 6)
check("sentinels are dropped before keying — 0 and -1 are not durations",
      dry["keyed"], 3)
check("an unkeyable A.I.R. URL is counted, not silently absorbed",
      dry["unkeyable"], 1)

print()
print("a dry run measures and writes nothing:")
check("it reports what it would fill", dry["updated"], 1)
c = db.get_connection()
check("...and the table is untouched",
      c.execute("SELECT duration_secs FROM posts WHERE post_id='sp1'").fetchone()[0], None)
c.close()

print()
print("the real pass:")
stats = AD.run()
c = db.get_connection()
got = {r[0]: r[1] for r in c.execute("SELECT post_id, duration_secs FROM posts")}
check("the Sprout row is enriched across the URL-form gap — this is the 57,262\n"
      "        already_held posts air_posts skips", got["sp1"], 42.0)
check("NEVER OVERWRITES: a row that already had a duration keeps its own value,\n"
      "        even though A.I.R. offered a different one (99.0 vs 7)", got["sp3"], 99.0)
check("...and that row is counted as already_had, not as an update",
      stats["already_had"], 1)
check("a sentinel-only A.I.R. record leaves ours NULL rather than writing 0.0 —\n"
      "        two zero-second clips would read as a perfect length match",
      got["sp2"], None)
check("a keyless row of ours is never touched", got["nokey"], None)
check("exactly one row updated", stats["updated"], 1)
check("a post A.I.R. has but we do not is not inserted — this pass creates\n"
      "        nothing; that is air_posts' job and its portfolio gate",
      c.execute("SELECT COUNT(*) FROM posts").fetchone()[0], 4)
c.close()

print()
print("idempotence — a second pass is a no-op, so it is safe on every sync:")
again = AD.run()
check("nothing left to fill", again["updated"], 0)
check("...and the two now-filled rows report as already_had", again["already_had"], 2)
c = db.get_connection()
check("values unchanged",
      c.execute("SELECT duration_secs FROM posts WHERE post_id='sp1'").fetchone()[0], 42.0)
c.close()

print()
print("degradation — every failure is a no-op with a stated reason:")
AD._fetch = lambda dsn, since: []  # noqa: SLF001
check("A.I.R. without the duration_seconds column is a clean skip, not a raise",
      AD.run()["skipped"], "A.I.R. returned no duration-bearing rows")
_saved = os.environ.pop("AIR_DATABASE_URL")
check("no DSN -> no-op, matching air_meta / air_insights",
      AD.run()["skipped"], "AIR_DATABASE_URL is not set")
os.environ["AIR_DATABASE_URL"] = _saved

print()
print("wiring:")
from web import scheduler, syncjob  # noqa: E402
check("it is a sync source", "air_durations" in syncjob.SOURCES, True)
check("...with a runner", "air_durations" in syncjob.RUNNERS, True)
check("AFTER air_posts — this run's new rows must be reachable",
      syncjob.SOURCES.index("air_posts") < syncjob.SOURCES.index("air_durations"), True)
check("BEFORE title_orphans — the matcher must see the filled column this run",
      syncjob.SOURCES.index("air_durations") < syncjob.SOURCES.index("title_orphans"), True)
check("the cron scheduler agrees",
      scheduler.SOURCES.index("air_posts") < scheduler.SOURCES.index("air_durations")
      < scheduler.SOURCES.index("title_orphans"), True)

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)
