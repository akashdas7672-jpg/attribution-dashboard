"""Tests for /api/reach — Insights Layer 1 (within-cohort reach ranking).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_reach.py

Builds a synthetic single-snapshot DB (temp via ATTRIBUTION_DB_PATH) with three
deliberately-shaped cohorts and calls the REAL web.api.reach():
  • TIKTOK_VIDEO  (video, heavy-tailed, n=25) -> ranked by VIEWS, NOT low-signal
  • INSTAGRAM_MEDIA (static, near-uniform, n=25) -> ranked by IMPRESSIONS, low_signal
    (was INSTAGRAM_STORY until 2026-09-25: stories are now excluded everywhere as
    a format A.I.R.'s corpus does not contain — api.NON_CORPUS_FORMATS — so a
    cohort built from them is empty. INSTAGRAM_MEDIA is the same shape of thing:
    non-video, ranked by impressions, and a format A.I.R. actually holds.)
  • YOUTUBE_VIDEO (n=5) -> below the cohort floor -> thin_cohorts, never ranked
Covers: within-cohort ranking + top_pct + n; format-native metric (views vs
impressions, never cross-format raw); low-signal flag; thin-cohort handling;
window_counts + illusion_90_all; alt-only note.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="reach_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import api  # noqa: E402

CAP = "2026-06-07T00:00:00+00:00"   # single snapshot -> anchor 2026-06-07


def seed():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for sfx in ("", "-wal", "-shm"):
        p = Path(str(path) + sfx)
        if p.exists():
            p.unlink()
    db.init_db()
    conn = db.get_connection()

    def post(pid, platform, fmt, pub):
        conn.execute(
            "INSERT INTO posts(post_id, content_id, platform, handle, handle_type, post_format, source) "
            "VALUES(?, NULL, ?, '@alt', 'alt', ?, 'sprout')", (pid, platform, fmt))
        conn.execute("UPDATE posts SET published_at=? WHERE post_id=?", (pub + "T12:00:00Z", pid))

    def metric(pid, *, views=None, impressions=None):
        conn.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views, impressions) "
                     "VALUES(?, ?, 'sprout', ?, ?)", (pid, CAP, views, impressions))

    # Strong, heavy-tailed VIDEO cohort (published within 7d): 20 small + 5 large views.
    small = list(range(1, 21))                      # 1..20
    large = [500, 1000, 2000, 5000, 50000]          # the tail
    for i, v in enumerate(small + large):
        pid = f"tk{i}"; post(pid, "tiktok", "TIKTOK_VIDEO", "2026-06-05"); metric(pid, views=v)

    # Flat, near-uniform STATIC cohort (published within 30d, not 7d): impressions ~equal.
    for i in range(25):
        pid = f"st{i}"; post(pid, "instagram", "INSTAGRAM_MEDIA", "2026-05-20"); metric(pid, impressions=10000 + i)

    # Thin cohort (published within 90d, not 30d): only 5 -> below floor.
    for i in range(5):
        pid = f"yt{i}"; post(pid, "youtube", "YOUTUBE_VIDEO", "2026-04-01"); metric(pid, views=1000)

    conn.commit(); conn.close()


def r_all():
    return api.reach(window="all", platform=None, include_replies=False, limit=40)


# --------------------------------------------------------------------------- #
def test_within_cohort_ranking_and_metric():
    seed()
    d = r_all()
    by_fmt = {}
    for row in d["rows"]:
        by_fmt.setdefault(row["post_format"], []).append(row)
    tk = by_fmt.get("TIKTOK_VIDEO", [])
    assert tk, "video cohort must be ranked"
    top = max(tk, key=lambda x: x["value"]) if tk else None
    top = [x for x in tk if x["rank_in_cohort"] == 1][0]
    assert top["metric"] == "views", "video cohort ranks by VIEWS"
    assert top["value"] == 50000, f"top video by views should be 50000: {top['value']}"
    assert top["cohort_n"] == 25 and top["top_pct"] == 4, top   # round(1/25*100)=4
    st = [x for x in d["rows"] if x["post_format"] == "INSTAGRAM_MEDIA"]
    assert st and st[0]["metric"] == "impressions", "static cohort ranks by IMPRESSIONS (never cross-format raw)"
    print("  ok: within-cohort ranking; video->views, static->impressions; top_pct + n correct")


def test_low_signal_flag():
    seed()
    d = r_all()
    cmap = {(c["platform"], c["post_format"]): c for c in d["cohorts"]}
    assert cmap[("instagram", "INSTAGRAM_MEDIA")]["low_signal"] is True, "near-uniform cohort must be low-signal"
    assert cmap[("tiktok", "TIKTOK_VIDEO")]["low_signal"] is False, "heavy-tailed cohort must NOT be low-signal"
    # the low-signal flag is carried onto the post rows too (for greying)
    st_rows = [x for x in d["rows"] if x["post_format"] == "INSTAGRAM_MEDIA"]
    assert st_rows and all(x["low_signal"] for x in st_rows)
    print("  ok: near-uniform cohort flagged low_signal; heavy-tailed not")


def test_thin_cohort_excluded_from_ranking():
    seed()
    d = r_all()
    assert not any(x["post_format"] == "YOUTUBE_VIDEO" for x in d["rows"]), "thin cohort must NOT be ranked in rows"
    thin = {(t["platform"], t["post_format"]): t["n"] for t in d["thin_cohorts"]}
    assert thin.get(("youtube", "YOUTUBE_VIDEO")) == 5, f"thin cohort listed with raw n: {d['thin_cohorts']}"
    assert d["cohort_floor"] == 20
    print("  ok: thin cohort (n<floor) excluded from ranking, shown raw in thin_cohorts")


def test_window_counts_and_illusion():
    seed()
    d = r_all()
    wc = d["window_counts"]
    assert wc == {"7": 25, "30": 50, "90": 55, "all": 55}, wc
    assert d["illusion_90_all"] is True, "90d == all (no older history) -> illusion flag true"
    assert d["coverage"]["earliest_with_metric"] == "2026-04-01", d["coverage"]
    assert d["alt_only_note"] is True
    print("  ok: window_counts distinct (7<30<90); illusion_90_all true; alt-only note present")


def test_platform_filter():
    seed()
    d = api.reach(window="all", platform="tiktok", include_replies=False, limit=40)
    assert all(x["platform"] == "tiktok" for x in d["rows"]), "platform filter must scope rows"
    assert d["window_counts"]["all"] == 25, "only the 25 tiktok posts under the tiktok filter"
    print("  ok: platform filter scopes ranking + counts")


def main() -> int:
    tests = [
        test_within_cohort_ranking_and_metric,
        test_low_signal_flag,
        test_thin_cohort_excluded_from_ranking,
        test_window_counts_and_illusion,
        test_platform_filter,
    ]
    failed = 0
    for t in tests:
        print(f"\n{t.__name__}:")
        try:
            t()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 50)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
