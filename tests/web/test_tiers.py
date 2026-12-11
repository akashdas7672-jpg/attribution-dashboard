"""Tests for the four-way handle tiers (api._tier + /api/split `tiers` + per-row tier).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_tiers.py

Builds a synthetic single-snapshot DB (temp via ATTRIBUTION_DB_PATH) with handles in
every tier — including localized variants whose BASE name is Founder's Main / Video
Experience — and calls the REAL web.api. Covers:
  • _tier ordering: a language/region marker (keyword OR Arabic script) wins over the
    base channel name, so "FounderHQ Video Experience Español" and "Founder Prime Brasil"
    and "المؤسس الأول" all classify INTERNATIONAL, not video_experience / founder_main.
  • Founder's Main = the 5 English flagship forms only; plain "FounderHQ Video Experience"
    is its own tier; everything else is alt.
  • /api/split additively returns `tiers`, and they RECONCILE to the untouched 2-way
    split: founder_main+video_experience == main, international+alt == alt (posts, handles,
    views, impressions) — the invariant that keeps View A's old numbers accounted for.
  • /api/leaderboard and /api/channels rows carry the additive 4-way `tier` field.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="tiers_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import api  # noqa: E402

CAP = "2026-06-08T00:00:00+00:00"

# (handle, expected_tier, views, impressions). Localized Founder/Video handles are
# deliberately included to prove "language wins" over the base channel name.
SEED = [
    ("Founder Prime",                  "founder_main",        1000, 2000),
    ("Founder Prime",                  "founder_main",         500,  800),
    ("FounderHQ",                          "founder_main",         300,  600),
    ("FounderHQ Video Experience",         "video_experience", 2000, 3000),
    ("FounderHQ Video Experience",         "video_experience", 1500, 2500),
    ("FounderHQ Video Experience Español", "international",      100,  200),  # base=video_exp
    ("المؤسس الأول",                  "international",       50,  120),  # arabic script
    ("Founder Prime Brasil",           "international",       80,  150),  # base=founder_main
    ("Attention Economy",            "alt",                400,  700),
    ("Attention Economy",            "alt",                200,  300),
    ("Morning Thoughts",                 "alt",                 90,  110),
]


def seed():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for sfx in ("", "-wal", "-shm"):
        p = Path(str(path) + sfx)
        if p.exists():
            p.unlink()
    db.init_db()
    conn = db.get_connection()
    for i, (handle, _tier, views, impr) in enumerate(SEED):
        pid = f"p{i}"
        conn.execute(
            "INSERT INTO posts(post_id, content_id, platform, handle, handle_type, post_format, source) "
            "VALUES(?, NULL, 'tiktok', ?, 'alt', 'TIKTOK_VIDEO', 'sprout')", (pid, handle))
        conn.execute("UPDATE posts SET published_at=? WHERE post_id=?", ("2026-06-05T12:00:00Z", pid))
        conn.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views, impressions) "
                     "VALUES(?, ?, 'sprout', ?, ?)", (pid, CAP, views, impr))
    conn.commit()
    conn.close()


def _split():
    return api.split(platform=None, format=None, start=None, end=None, include_replies=False)


# --------------------------------------------------------------------------- #
def test_tier_ordering_language_first():
    # Language/region marker beats the base channel name (the whole point of the order).
    assert api._tier("FounderHQ Video Experience Español") == "international"
    assert api._tier("Founder Prime Brasil") == "international"
    assert api._tier("المؤسس الأول") == "international"            # arabic script, no latin kw
    assert api._tier("founderhqarabic") == "international"             # lowercase threads form
    assert api._tier("FounderHQ Video Experience بالعربي") == "international"
    print("  ok: language/region wins over base name (keyword + arabic-script)")


def test_tier_exact_and_alt():
    for h in ("Founder Prime", "Founder Pr-I-Me", "FounderHQ", "founderhq", "founderprime"):
        assert api._tier(h) == "founder_main", h
    assert api._tier("FounderHQ Video Experience") == "video_experience"
    for h in ("Attention Economy", "Team FounderHQ", "Morning Thoughts", "Tea with FounderHQ", None, ""):
        assert api._tier(h) == "alt", repr(h)
    print("  ok: 5 flagship forms -> founder_main; plain VX -> video_experience; rest -> alt")


def test_split_tier_counts():
    seed()
    t = _split()["tiers"]
    assert t["founder_main"]["posts"] == 3 and t["founder_main"]["handles"] == 2, t["founder_main"]
    assert t["video_experience"]["posts"] == 2 and t["video_experience"]["handles"] == 1, t["video_experience"]
    assert t["international"]["posts"] == 3 and t["international"]["handles"] == 3, t["international"]
    assert t["alt"]["posts"] == 3 and t["alt"]["handles"] == 2, t["alt"]
    assert t["founder_main"]["total_views"] == 1800 and t["video_experience"]["total_views"] == 3500
    assert t["international"]["total_views"] == 230 and t["alt"]["total_views"] == 690
    print("  ok: per-tier posts/handles/views match the seeded fixture")


def test_split_reconciles_to_2way():
    seed()
    d = _split()
    m, a, t = d["main"], d["alt"], d["tiers"]
    KS = ("posts", "handles", "total_views", "total_impressions")
    for k in KS:
        assert t["founder_main"][k] + t["video_experience"][k] == m[k], (k, "main")
        assert t["international"][k] + t["alt"][k] == a[k], (k, "alt")
    # concrete sanity: 2-way main = 5 posts / 3 handles, alt = 6 posts / 5 handles
    assert m["posts"] == 5 and m["handles"] == 3 and a["posts"] == 6 and a["handles"] == 5
    print("  ok: founder_main+video_experience==main, international+alt==alt (full reconcile)")


def test_rows_carry_tier_field():
    seed()
    lb = api.leaderboard(platform=None, format=None, start=None, end=None, include_replies=False, limit=50)
    assert lb["rows"] and all(r["tier"] == api._tier(r["handle"]) for r in lb["rows"]), "leaderboard tier"
    ch = api.channels(platform=None, format=None, start=None, end=None, include_replies=False, limit=50)
    assert ch["rows"] and all(r["tier"] == api._tier(r["handle"]) for r in ch["rows"]), "channels tier"
    # legacy 2-way handle_type is still present (fallback web/ui depends on it)
    assert all("handle_type" in r and r["handle_type"] in ("main", "alt") for r in ch["rows"])
    print("  ok: leaderboard + channels rows carry additive 4-way `tier` (handle_type intact)")


def main() -> int:
    tests = [
        test_tier_ordering_language_first,
        test_tier_exact_and_alt,
        test_split_tier_counts,
        test_split_reconciles_to_2way,
        test_rows_carry_tier_field,
    ]
    failed = 0
    for fn in tests:
        print(f"\n{fn.__name__}:")
        try:
            fn()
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
