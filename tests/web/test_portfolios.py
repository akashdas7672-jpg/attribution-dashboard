"""A.I.R.'s portfolios, and the two accuracy bugs fixed alongside them (2026-09-24).

Run: ./.venv/bin/python tests/web/test_portfolios.py

Three things, all one story — Pulse reflects A.I.R.'s hierarchy and A.I.R.'s
numbers, rather than a local approximation of either:

1. PORTFOLIO FILTER. A.I.R.'s hierarchy is Portfolio -> Brand -> Handle and the
   replica now carries EVERY portfolio, so a view is scoped by selection, never
   by what was ingested. Default is FounderHQ alone. Willow Market posts must
   therefore be absent from the default view — the legacy setup counted them
   inside FounderHQ as `alt`, which is the thing being removed.

2. METRIC SOURCE PRECEDENCE. `latest_metrics_cte` used to take MAX(views) ACROSS
   sources, silently reporting whichever provider counts most generously.
   Measured on production the day it was fixed: TikTok @uncalt over 30 days read
   2.3M in Pulse and 1,371,059 in A.I.R., because Sprout's TikTok "views" and
   A.I.R.'s native figure are different metrics. A.I.R. now wins — PER FIELD, so
   a partial source (A.I.R.'s Meta overlay) merges instead of evicting.

3. NAIVE TIMESTAMPS ARE UTC. A.I.R. stores published_at timezone-naive on a UTC
   database; written bare, JavaScript reads it as LOCAL and every post shifts by
   the viewer's offset.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="pf_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import api  # noqa: E402

CAP = "2026-06-08T00:00:00+00:00"
LATER = "2026-06-09T00:00:00+00:00"

# (post_id, platform, handle, brand, portfolio, [(source, captured, views, impressions)])
SEED = [
    ("gv1", "tiktok", "founderhq", "FounderHQ™", "FounderHQ",
     [("air", CAP, 9_758_415, None)]),
    # The production case: one post carrying BOTH sources. A.I.R. says 1,371,059;
    # Sprout says 2.3M. MAX across sources reported Sprout's.
    ("gv2", "tiktok", "uncalt", "FV Unofficial", "FounderHQ",
     [("air", CAP, 1_371_059, None), ("sprout", LATER, 2_300_000, None)]),
    # A.I.R.'s Meta overlay carries views but no impressions; the older Sprout
    # snapshot carries impressions. Neither may evict the other.
    ("gv3", "instagram", "founderhq", "FounderHQ™", "FounderHQ",
     [("meta", LATER, 500, None), ("sprout", CAP, 400, 900)]),
    ("wl1", "facebook", "Willow Market TV", "Willow Market", "Willow Market",
     [("air", CAP, 50_000, None)]),
    ("wl2", "youtube", "willowmarkettv", "Willow Market", "Willow Market",
     [("air", CAP, 20_000, None)]),
    ("vf1", "instagram", "valleypals", "ValleyPals™", "ValleyPals",
     [("air", CAP, 7_000, None)]),
    # A Sprout-only row the replica has not reached: no portfolio at all.
    ("sp1", "tiktok", "Some Clip Page", None, None,
     [("sprout", CAP, 1_000, None)]),
]

FAILS: list[str] = []


def check(name: str, got, want) -> None:
    if got != want:
        FAILS.append(f"{name}: got {got!r}, want {want!r}")


def seed() -> None:
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for sfx in ("", "-wal", "-shm"):
        p = Path(str(path) + sfx)
        if p.exists():
            p.unlink()
    db.init_db()
    conn = db.get_connection()
    for pid, plat, handle, brand, portfolio, metrics in SEED:
        conn.execute(
            "INSERT INTO posts(post_id, content_id, platform, handle, handle_type, brand, "
            "portfolio, post_format, source, published_at) "
            "VALUES(?, NULL, ?, ?, 'alt', ?, ?, ?, 'air', ?)",
            (pid, plat, handle, brand, portfolio, f"{plat.upper()}_VIDEO",
             "2026-06-05T12:00:00+00:00"))
        for src, cap, views, impr in metrics:
            conn.execute(
                "INSERT INTO post_metrics(post_id, captured_at, source_system, views, impressions) "
                "VALUES(?, ?, ?, ?, ?)", (pid, cap, src, views, impr))
    conn.commit()
    conn.close()


def _channels(portfolios=None):
    return api.channels(platform=None, format=None, start=None, end=None,
                        include_replies=False, portfolios=portfolios, limit=200)


# --------------------------------------------------------------------------- #
def test_air_wins_over_sprout_per_field():
    seed()
    # Keyed by the PAIR — "founderhq" is a different channel on TikTok and on
    # Instagram, which is the whole point of the channel grain.
    rows = {(r["platform"], r["handle"]): r for r in _channels()["rows"]}
    # THE headline case: A.I.R.'s figure, not Sprout's larger one.
    check("A.I.R. beats Sprout", rows[("tiktok", "uncalt")]["total_views"], 1_371_059)
    check("A.I.R.-only post unchanged", rows[("tiktok", "founderhq")]["total_views"], 9_758_415)
    print("  ok: A.I.R.'s number wins over Sprout's, even when Sprout's is larger and newer")


def test_a_partial_source_merges_rather_than_evicts():
    seed()
    lb = api.leaderboard(platform=None, format=None, start=None, end=None,
                         include_replies=False, limit=50)
    row = next(r for r in lb["rows"] if r["post_id"] == "gv3")
    # meta ranks above sprout and supplies views; it has NO impressions, so the
    # older sprout snapshot still supplies that column.
    check("views from the better source", row["views"], 500)
    check("impressions survive from the other", row["impressions"], 900)
    print("  ok: a source with only some columns merges — it never blanks the rest")


def test_default_portfolio_excludes_willow_market():
    seed()
    handles = {r["handle"] for r in _channels("FounderHQ")["rows"]}
    check("Willow Market is out", "Willow Market TV" in handles, False)
    check("ValleyPals is out", "valleypals" in handles, False)
    check("FounderHQ is in", "founderhq" in handles, True)
    # A row with no A.I.R. portfolio rides with the default and is COUNTED as such.
    check("unattributed rides with the default", "Some Clip Page" in handles, True)
    print("  ok: the default view is FounderHQ only — Willow Market is no longer counted inside it")


def test_selecting_more_portfolios_widens_without_reingest():
    seed()
    one = {r["handle"] for r in _channels("FounderHQ")["rows"]}
    two = {r["handle"] for r in _channels("FounderHQ,Willow Market")["rows"]}
    three = {r["handle"] for r in _channels("FounderHQ,Willow Market,ValleyPals")["rows"]}
    check("adding Willow Market adds its handles", sorted(two - one),
          ["Willow Market TV", "willowmarkettv"])
    check("adding ValleyPals adds its handle", sorted(three - two), ["valleypals"])
    check("every portfolio is present when none is named", len(_channels()["rows"]), 7)
    print("  ok: widening the selection widens the view — every portfolio is already loaded")


def test_non_default_selection_drops_the_unattributed():
    seed()
    wl = _channels("Willow Market")
    handles = {r["handle"] for r in wl["rows"]}
    check("only Willow Market", sorted(handles), ["Willow Market TV", "willowmarkettv"])
    check("unattributed does NOT leak in", "Some Clip Page" in handles, False)
    print("  ok: unattributed rows ride with the default portfolio only, never with every selection")


def test_scope_is_reported_with_the_answer():
    seed()
    d = api.split(platform=None, format=None, start=None, end=None,
                  include_replies=False, portfolios="FounderHQ")
    sc = d["portfolio_scope"]
    check("selection reported", sc["selected"], ["FounderHQ"])
    check("default named", sc["default"], "FounderHQ")
    check("unattributed counted", sc["unattributed"], 1)
    # Per-brand blocks, the grain A.I.R.'s hierarchy actually has.
    check("brands keyed by A.I.R.'s name", sorted(d["brands"]),
          ["(unattributed)", "FV Unofficial", "FounderHQ™"])
    check("brand carries its portfolio", d["brands"]["FounderHQ™"]["portfolio"], "FounderHQ")
    print("  ok: every answer reports what the portfolio selection admitted, and what it could not place")


def test_naive_timestamps_are_stamped_utc():
    from datetime import datetime, timezone  # noqa: PLC0415

    from ingest import air_replica as R  # noqa: PLC0415

    naive = datetime(2026, 4, 28, 13, 2, 32)
    check("naive gets a zone", R._iso(naive), "2026-04-28T13:02:32+00:00")  # noqa: SLF001
    aware = datetime(2026, 4, 28, 13, 2, 32, tzinfo=timezone.utc)
    check("aware is untouched", R._iso(aware), "2026-04-28T13:02:32+00:00")  # noqa: SLF001
    check("None stays None", R._iso(None), None)  # noqa: SLF001
    print("  ok: A.I.R.'s naive UTC timestamps are written with their offset")


if __name__ == "__main__":
    for fn in (test_air_wins_over_sprout_per_field,
               test_a_partial_source_merges_rather_than_evicts,
               test_default_portfolio_excludes_willow_market,
               test_selecting_more_portfolios_widens_without_reingest,
               test_non_default_selection_drops_the_unattributed,
               test_scope_is_reported_with_the_answer,
               test_naive_timestamps_are_stamped_utc):
        fn()
    if FAILS:
        print("\nFAIL\n  " + "\n  ".join(FAILS))
        sys.exit(1)
    print("\nPASS")
