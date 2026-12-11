"""Tests for /api/insights/readiness — the SERVER-COMPUTED join-integrity gate.

The gate was a hardcoded `met: false / "partial"` constant in the Insights screen;
no data change could ever flip it. It now measures the permalink merge the gate has
always described: Live-Link (clickup-source) posts that post_key-resolve and merge to
a metric-bearing Sprout post sharing the key. Kliper rows (structurally permalink-less)
are reported separately, never mixed into the denominator; A.I.R. attach coverage is
secondary evidence with an explicit 'pending' state before the first meta sync.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_insights_readiness.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="readiness_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ.pop("DRIVER_MODEL_ENABLED", None)

from db import db  # noqa: E402
from web import api  # noqa: E402

FB_SPROUT = "https://www.facebook.com/649999999999006/posts/1899999999999002"
FB_LIVE = "https://www.facebook.com/founder/posts/1899999999999002"   # same story, other page ns
IG = "https://www.instagram.com/p/AAA/"


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


def seed():
    c = db.get_connection()
    # metric-bearing sprout posts: one FB (story shape), one IG
    c.execute("INSERT INTO posts(post_id, platform, source, permalink, published_at) "
              "VALUES('facebook:sp','facebook','sprout',?, '2026-06-01')", (FB_SPROUT,))
    c.execute("INSERT INTO posts(post_id, platform, source, permalink, published_at) "
              "VALUES('instagram:sp','instagram','sprout',?, '2026-06-01')", (IG,))
    for pid in ("facebook:sp", "instagram:sp"):
        c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, impressions) "
                  "VALUES(?, '2026-06-02','sprout',100)", (pid,))
    # Live-Link posts: merged (FB across page namespaces), merged (IG), keyed-unmerged,
    # opaque (pfbid -> unkeyed), and a scheduled row that must be EXCLUDED.
    rows = [
        ("facebook:cu1", FB_LIVE, "published"),
        ("instagram:cu2", IG, "published"),
        ("instagram:cu3", "https://www.instagram.com/p/ZZZ/", "published"),      # keyed, no sprout post
        ("facebook:cu4", "https://www.facebook.com/g/posts/pfbid0RB", "published"),  # opaque
        ("instagram:cu5", IG, "scheduled"),                                      # excluded
    ]
    for pid, url, state in rows:
        c.execute("INSERT INTO posts(post_id, platform, source, permalink, post_state) "
                  "VALUES(?, ?, 'clickup', ?, ?)", (pid, pid.split(":")[0], url, state))
    # kliper rows: permalink-less, structurally outside the merge
    c.execute("INSERT INTO posts(post_id, platform, source) VALUES('kliper:k1','instagram','kliper')")
    c.commit()
    c.close()


def test_join_integrity_counts_and_rate():
    reset_db()
    seed()
    d = api.insights_readiness()
    ji = d["join_integrity"]
    # denominator: 4 non-scheduled Live-Link posts; keyed: cu1, cu2, cu3; merged: cu1, cu2
    assert ji["live_link"] == {"total": 4, "keyed": 3, "merged": 2, "rate": 0.5}, ji["live_link"]
    assert ji["met"] is False and ji["threshold"] == 0.8, ji
    assert ji["kliper"] == {"posts": 1, "with_permalink": 0}, ji["kliper"]
    print("  ok: live-link merge measured (fb spine counts, opaque abstains, scheduled excluded)")


def test_air_attach_pending_then_active():
    reset_db()
    seed()
    ji = api.insights_readiness()["join_integrity"]
    assert ji["air_attach"]["status"] == "pending" and ji["air_attach"]["with_meta"] == 0, ji
    c = db.get_connection()
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views) "
              "VALUES('facebook:sp','2026-06-03','meta',500)")
    c.commit()
    c.close()
    ji = api.insights_readiness()["join_integrity"]
    a = ji["air_attach"]
    assert a["status"] == "active" and a["with_meta"] == 1 and a["platform_posts"] == 2, a
    print("  ok: air_attach pending before the first meta sync, active after")


def test_attribution_coverage_is_all_time_distinct_one_grain():
    """The gate used to divide a WINDOWED numerator (editorTotals.linked_items) by an
    ALL-TIME denominator (content_count) client-side — 57% at 30d, 86% unfiltered for
    the same data. It's now server-computed, all-time and cross-editor DISTINCT.

    Scenario: content C1 is credited to BOTH editors (multi-credit) and linked; C2 is
    credited to ed1 and linked; C3 is credited to ed2 and NOT linked. The honest
    denominator counts C1 once (distinct = 3), not twice (the buggy per-editor sum = 4)."""
    api._coverage_cache["token"] = None      # the matcher is memoized; force a recompute
    reset_db()
    c = db.get_connection()
    # two linked sprout-content items (self-match path: credit on sprout content -> its
    # own metrics) and one unlinked clickup item.
    for cid in ("sprout:p1", "sprout:p2"):
        c.execute("INSERT INTO content(content_id, title) VALUES(?, ?)", (cid, cid))
        c.execute("INSERT INTO posts(post_id, platform, source, content_id, permalink) "
                  "VALUES(?, 'instagram', 'sprout', ?, ?)",
                  (cid, cid, f"https://www.instagram.com/p/{cid[-2:]}/"))
        c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, impressions) "
                  "VALUES(?, '2026-06-02', 'sprout', 100)", (cid,))
    c.execute("INSERT INTO content(content_id, title, clickup_status) VALUES('clickup:t3','t3','complete')")
    # credits: C1 (sprout:p1) to BOTH editors; C2 (sprout:p2) to ed1; C3 (clickup:t3) to ed2.
    for pid, cid in [("ed1", "sprout:p1"), ("ed2", "sprout:p1"),
                     ("ed1", "sprout:p2"), ("ed2", "clickup:t3")]:
        c.execute("INSERT INTO people(person_id, display_name) VALUES(?, ?) "
                  "ON CONFLICT(person_id) DO NOTHING", (pid, pid))
        c.execute("INSERT INTO credits(content_id, person_id, role) VALUES(?, ?, 'editor')", (cid, pid))
    c.commit()
    c.close()

    ac = api.insights_readiness()["attribution_coverage"]
    # denominator counts C1 ONCE despite two editors: distinct = {p1, p2, t3} = 3
    assert ac["content"] == 3, ac
    assert ac["linked"] == 2, ac              # {p1, p2}; t3 has no metric post
    assert ac["rate"] == round(2 / 3, 4), ac
    assert ac["met"] is True and ac["threshold"] == 0.6, ac
    assert "distinct" in ac["grain"], ac
    print("  ok: coverage is all-time + cross-editor DISTINCT (multi-credit counted once)")


def test_attribution_coverage_unmet_below_threshold():
    api._coverage_cache["token"] = None
    reset_db()
    c = db.get_connection()
    # 1 linked, 4 unlinked -> 1/5 = 0.20 < 0.60
    c.execute("INSERT INTO content(content_id, title) VALUES('sprout:p1','p1')")
    c.execute("INSERT INTO posts(post_id, platform, source, content_id, permalink) "
              "VALUES('sprout:p1','instagram','sprout','sprout:p1','https://www.instagram.com/p/p1/')")
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, impressions) "
              "VALUES('sprout:p1','2026-06-02','sprout',100)")
    c.execute("INSERT INTO people(person_id, display_name) VALUES('ed1','ed1')")
    c.execute("INSERT INTO credits(content_id, person_id, role) VALUES('sprout:p1','ed1','editor')")
    for i in range(4):
        cid = f"clickup:u{i}"
        c.execute("INSERT INTO content(content_id, title, clickup_status) VALUES(?, ?, 'complete')", (cid, cid))
        c.execute("INSERT INTO credits(content_id, person_id, role) VALUES(?, 'ed1', 'editor')", (cid,))
    c.commit()
    c.close()
    ac = api.insights_readiness()["attribution_coverage"]
    assert ac["content"] == 5 and ac["linked"] == 1, ac
    assert ac["rate"] == 0.2 and ac["met"] is False, ac
    print("  ok: coverage gate honestly reads unmet below the threshold")


def test_met_flips_at_threshold_and_flag_reads_env():
    reset_db()
    c = db.get_connection()
    # 5 Live-Link posts, ALL merged -> rate 1.0 >= 0.8
    for i in range(5):
        url = f"https://www.instagram.com/p/CODE{i}/"
        c.execute("INSERT INTO posts(post_id, platform, source, permalink) "
                  f"VALUES('instagram:sp{i}','instagram','sprout',?)", (url,))
        c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, impressions) "
                  f"VALUES('instagram:sp{i}','2026-06-02','sprout',1)")
        c.execute("INSERT INTO posts(post_id, platform, source, permalink) "
                  f"VALUES('instagram:cu{i}','instagram','clickup',?)", (url,))
    c.commit()
    c.close()
    d = api.insights_readiness()
    assert d["join_integrity"]["met"] is True, d["join_integrity"]
    assert d["driver_model"]["enabled_flag"] is False
    os.environ["DRIVER_MODEL_ENABLED"] = "true"
    try:
        assert api.insights_readiness()["driver_model"]["enabled_flag"] is True
    finally:
        os.environ.pop("DRIVER_MODEL_ENABLED", None)
    print("  ok: met flips at the threshold; DRIVER_MODEL_ENABLED read per request")


def main() -> int:
    tests = [
        test_join_integrity_counts_and_rate,
        test_air_attach_pending_then_active,
        test_attribution_coverage_is_all_time_distinct_one_grain,
        test_attribution_coverage_unmet_below_threshold,
        test_met_flips_at_threshold_and_flag_reads_env,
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
