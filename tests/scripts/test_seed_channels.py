"""Tests for scripts/seed_channels.py — the channels/ownership seed.

Asserts idempotency (re-run adds nothing), the discovered+docs+platform channel
sources, the Social Media Advice close-and-open handover (Mateo -> Shay), the
missing-person degrade (warn + skip, never crash), and the credential guard (the
seed file must never contain login material — the source docs do).
    ./.venv/bin/python tests/scripts/test_seed_channels.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="seed_test_")) / "t.db")

from db import db  # noqa: E402
from scripts import seed_channels  # noqa: E402

PEOPLE = ["corey.knight", "mateo.grant", "shfreelance2010@example.com",
          "bram.ford", "emmett.ross", "bella.kent", "sam.avery",
          "jjfreelance@example.com", "larry",
          "perplexity-computers"]  # julia deliberately missing (skip path)

POSTS = [
    ("p1", "youtube", "Social Media Advice", "2026-05-01T10:00:00Z"),
    ("p2", "tiktok", "Social Media Advice", "2026-06-30T10:00:00Z"),
    ("p3", "facebook", "Positive Signal", "2026-06-15T10:00:00Z"),
    ("p4", "instagram", "BrightSide", "2026-06-20T10:00:00Z"),
    ("p5", "", "", "2026-06-20T10:00:00Z"),          # empty -> excluded
    ("p6", "podcast", "", "2026-06-20T10:00:00Z"),   # empty handle -> excluded
    # the automated entities' rule-covered accounts
    ("p7", "threads", "founderprime", "2026-06-20T10:00:00Z"),
    ("p8", "x", "Team FounderHQ", "2026-06-20T10:00:00Z"),
    ("p9", "x", "FounderHQ Video Experience", "2026-06-20T10:00:00Z"),
    ("p10", "facebook", "FounderHQ Video Experience", "2026-06-20T10:00:00Z"),
    ("p11", "instagram", "FounderHQ Video Experience", "2026-06-20T10:00:00Z"),
    # Arabic-script accounts (must NOT collapse to '' / collide with Latin FVVE)
    ("p12", "facebook", "المؤسس الأول", "2026-06-20T10:00:00Z"),
    ("p13", "instagram", "FounderHQ Video Experience بالعربي", "2026-06-20T10:00:00Z"),
    ("p14", "youtube", "المؤسس الأول", "2026-06-20T10:00:00Z"),
    # Español + Brazil (Larry intl grants). Brazil YT has no platform fallback,
    # so it exercises unowned -> Larry; Español FB exercises the handle grant
    # overriding the platform:facebook fallback.
    ("p15", "facebook", "Founder Prime - Español", "2026-06-20T10:00:00Z"),
    ("p16", "youtube", "FounderHQ Brasil", "2026-06-20T10:00:00Z"),
]


def _fresh_conn():
    db.init_db()
    conn = db.get_connection()
    conn.execute("DROP TABLE IF EXISTS seed_registry_applied")  # seed bookkeeping
    conn.execute("DELETE FROM channel_ownership")
    conn.execute("DELETE FROM channels")
    conn.execute("DELETE FROM posts")
    conn.execute("DELETE FROM people")
    for pid in PEOPLE:
        conn.execute("INSERT INTO people (person_id, display_name, active) VALUES (?,?,1)",
                     (pid, pid.split("@")[0].replace(".", " ").title()))
    for pid, platform, handle, ts in POSTS:
        conn.execute("INSERT INTO posts (post_id, platform, handle, source, published_at) "
                     "VALUES (?,?,?,?,?)", (pid, platform, handle, "sprout", ts))
    conn.commit()
    return conn


def test_seed_and_idempotency():
    conn = _fresh_conn()
    s1 = seed_channels.seed(conn)
    assert s1["channels_posts"] == 14, s1                      # p5/p6 excluded (empty)
    assert s1["channels_platform"] == 4, s1                    # facebook/instagram/snapchat/threads
    assert s1["channels_docs"] == len(seed_channels.DOC_CHANNELS), s1  # no fixture collisions
    assert s1["ownership_added"] > 0, s1
    # julia is missing from people -> her grants skip with a warning, no crash
    assert any(p == "julia.fenn" for p, _ in s1["ownership_missing_person"]), s1

    s2 = seed_channels.seed(conn)
    assert s2["channels_posts"] == 0 and s2["channels_docs"] == 0, s2
    assert s2["channels_platform"] == 0 and s2["ownership_added"] == 0, s2
    assert s2["ownership_skipped_existing"] == s1["ownership_added"], s2
    conn.close()
    print("  ok: seed is idempotent (second run adds nothing)")


def test_handover_close_and_open():
    conn = _fresh_conn()
    seed_channels.seed(conn)
    rows = [dict(r) for r in conn.execute(
        "SELECT person_id, effective_from, effective_to FROM channel_ownership "
        "WHERE channel_id = 'youtube:social-media-advice' ORDER BY effective_from")]
    assert rows == [
        {"person_id": "mateo.grant", "effective_from": "2026-04-07",
         "effective_to": "2026-06-26"},
        {"person_id": "shfreelance2010@example.com", "effective_from": "2026-06-27",
         "effective_to": None},
    ], rows
    # effective-dated lookup on the two fixture posts
    owner_on = lambda cid, d: [r["person_id"] for r in conn.execute(  # noqa: E731
        "SELECT person_id FROM channel_ownership WHERE channel_id = ? "
        "AND effective_from <= ? AND (effective_to IS NULL OR effective_to >= ?)",
        (cid, d, d))]
    assert owner_on("youtube:social-media-advice", "2026-05-01") == ["mateo.grant"]
    assert owner_on("tiktok:social-media-advice", "2026-06-30") == ["shfreelance2010@example.com"]
    conn.close()
    print("  ok: Social Media Advice handover is closed-and-opened, never rewritten")


def test_platform_grants_and_brands():
    conn = _fresh_conn()
    seed_channels.seed(conn)
    fb = [r["person_id"] for r in conn.execute(
        "SELECT person_id FROM channel_ownership WHERE channel_id = 'platform:facebook'")]
    # Emmett's platform:facebook grant was RETIRED (Rafael 2026-07-09: never on
    # Español) — only Bella owns the FB fallback now.
    assert sorted(fb) == ["bella.kent"], fb
    ig = [r["person_id"] for r in conn.execute(
        "SELECT person_id FROM channel_ownership WHERE channel_id = 'platform:instagram'")]
    # julia skipped (not in fixture people); bram/emmett/sam remain
    assert sorted(ig) == ["bram.ford", "emmett.ross", "sam.avery"], ig
    brand = conn.execute("SELECT brand FROM channels WHERE channel_id = "
                         "'facebook:positive-signal'").fetchone()
    assert brand and brand["brand"] == "Positive Signal", dict(brand or {})
    # UI edits survive re-seed: brand fill is NULL-only
    conn.execute("UPDATE channels SET brand = 'Custom' WHERE channel_id = "
                 "'facebook:positive-signal'")
    conn.commit()
    seed_channels.seed(conn)
    brand = conn.execute("SELECT brand FROM channels WHERE channel_id = "
                         "'facebook:positive-signal'").fetchone()
    assert brand["brand"] == "Custom"
    conn.close()
    print("  ok: platform grants land on fallback channels; brand fill never clobbers")


def test_automated_entities_flow_through_ownership():
    """Larry + Perplexity seed as channel OWNERS of the handles their
    auto_credit rules cover — one uniform model, from the rules' Jun-1 floor."""
    conn = _fresh_conn()
    seed_channels.seed(conn)
    own = lambda cid: {(r["person_id"], r["effective_from"], r["effective_to"])  # noqa: E731
                       for r in conn.execute(
                           "SELECT person_id, effective_from, effective_to "
                           "FROM channel_ownership WHERE channel_id = ?", (cid,))}
    # Larry: the whole Threads platform (the rule covers every account there)
    assert ("larry", "2026-06-01", None) in own("platform:threads"), own("platform:threads")
    # Larry: @teamfounderhq + @founderhqtv on X
    assert ("larry", "2026-06-01", None) in own("x:team-founderhq")
    assert ("larry", "2026-06-01", None) in own("x:founderhq-video-experience")
    # Perplexity co-owns FVVE FB alongside Corey's Jun-27 FVVE grant
    fb = own("facebook:founderhq-video-experience")
    assert ("perplexity-computers", "2026-06-01", None) in fb, fb
    assert ("corey.knight", "2026-06-27", None) in fb, fb
    # Arabic accounts stay SEPARATE channels (unicode-aware key + slug) with Larry
    arabic_ig = conn.execute(
        "SELECT channel_id FROM channels WHERE platform='instagram' AND handle LIKE '%عرب%'"
    ).fetchone()
    assert arabic_ig and arabic_ig["channel_id"] != "instagram:founderhq-video-experience", \
        dict(arabic_ig or {})
    assert ("larry", "2026-06-01", None) in own(arabic_ig["channel_id"])
    fb_ar = conn.execute("SELECT channel_id FROM channels WHERE platform='facebook' "
                         "AND handle='المؤسس الأول'").fetchone()
    yt_ar = conn.execute("SELECT channel_id FROM channels WHERE platform='youtube' "
                         "AND handle='المؤسس الأول'").fetchone()
    assert fb_ar and yt_ar and fb_ar["channel_id"] != yt_ar["channel_id"]
    assert "unnamed" not in fb_ar["channel_id"], fb_ar["channel_id"]
    assert ("larry", "2026-06-01", None) in own(fb_ar["channel_id"])
    assert ("larry", "2026-06-01", None) in own(yt_ar["channel_id"])
    conn.close()
    print("  ok: Larry/Perplexity own their rule-covered handles (Arabic kept distinct)")


def test_intl_larry_grants_and_emmett_fb_retirement():
    """Español + Brazil handles -> Larry (Rafael 2026-07-09), effective 2026-06-01,
    on the platforms they exist on; and Emmett's platform:facebook grant is
    RETIRED (deleted, not closed) and never resurrected by a re-seed."""
    conn = _fresh_conn()
    s = seed_channels.seed(conn)
    own = lambda cid: {(r["person_id"], r["effective_from"], r["effective_to"])  # noqa: E731
                       for r in conn.execute(
        "SELECT person_id, effective_from, effective_to FROM channel_ownership "
        "WHERE channel_id = ?", (cid,))}
    # Español FB: Larry owns it at handle level (overrides the platform fallback).
    es_fb = seed_channels.channel_id_for("facebook", "Founder Prime - Español", "handle")
    assert ("larry", "2026-06-01", None) in own(es_fb), own(es_fb)
    # Brazil YT: no platform:youtube fallback, so this is the unowned -> Larry case.
    br_yt = seed_channels.channel_id_for("youtube", "FounderHQ Brasil", "handle")
    assert ("larry", "2026-06-01", None) in own(br_yt), own(br_yt)
    # Emmett is NOT on platform:facebook (retired); still on platform:instagram.
    assert not own("platform:facebook") & {("emmett.ross", "2026-06-27", None)}
    assert ("emmett.ross", "2026-06-27", None) in own("platform:instagram")
    assert s["ownership_retired"] == 1, s
    # Re-seed: retirement is bookkept (runs once); a re-added row is NOT resurrected.
    s2 = seed_channels.seed(conn)
    assert s2["ownership_retired"] == 0 and s2["ownership_added"] == 0, s2
    assert not own("platform:facebook") & {("emmett.ross", "2026-06-27", None)}
    conn.close()
    print("  ok: Español/Brazil -> Larry; Emmett FB retired (deleted, not resurrected)")


def test_ui_corrections_survive_reseed():
    """The seed applies each grant at most ONCE ever (bookkept) — deletions and
    date corrections made in the UI must never be resurrected by a re-run."""
    conn = _fresh_conn()
    seed_channels.seed(conn)
    # UI deletes a seeded grant entirely...
    conn.execute("DELETE FROM channel_ownership WHERE channel_id = "
                 "'youtube:social-media-advice' AND person_id = 'mateo.grant'")
    # ...date-corrects another...
    conn.execute("UPDATE channel_ownership SET effective_from = '2026-05-01' "
                 "WHERE channel_id = 'tiktok:social-media-advice' "
                 "AND person_id = 'mateo.grant'")
    # ...and clears a seeded brand.
    conn.execute("UPDATE channels SET brand = NULL WHERE channel_id = "
                 "'facebook:positive-signal'")
    conn.commit()
    s = seed_channels.seed(conn)
    assert s["ownership_added"] == 0 and s["brands_filled"] == 0, s
    assert not conn.execute(
        "SELECT 1 FROM channel_ownership WHERE channel_id = "
        "'youtube:social-media-advice' AND person_id = 'mateo.grant'").fetchone(), \
        "deleted grant resurrected"
    row = conn.execute(
        "SELECT effective_from FROM channel_ownership WHERE channel_id = "
        "'tiktok:social-media-advice' AND person_id = 'mateo.grant'").fetchone()
    assert row["effective_from"] == "2026-05-01", "date correction reverted"
    brand = conn.execute("SELECT brand FROM channels WHERE channel_id = "
                         "'facebook:positive-signal'").fetchone()
    assert brand["brand"] is None, "cleared brand re-applied"
    conn.close()
    print("  ok: UI deletions / date corrections / brand clears survive re-seed")


def test_no_credentials_in_seed():
    """The source Drive docs contain plaintext logins; the seed must carry handle
    NAMES only. Guard the file against the leak shapes that matter: secret
    assignments, and any email literal that isn't a known canonical person_id."""
    import re
    raw = (ROOT / "scripts" / "seed_channels.py").read_text(encoding="utf-8")
    src = raw.lower()
    for needle in ("password", "passwd", "pwd:", "login:", "2fa", "recovery",
                   "authenticator", "one-time", "backup code"):
        assert needle not in src, f"credential-shaped content in seed: {needle!r}"
    # secret-assignment shapes anywhere on a line (catches "user@x.com : hunter2")
    assert not re.search(r"(pass(word)?|pwd|secret|token|otp|pin)\s*[:=]", src), \
        "secret-assignment shape in seed"
    # every email literal must be a known canonical person_id — nothing else
    # (login emails from the docs would show up here)
    emails = set(re.findall(r"[\w.+-]+@[\w-]+\.[\w.]+", raw))
    allowed = {"jjfreelance@example.com", "shfreelance2010@example.com"}
    assert emails <= allowed, f"unexpected email literals in seed: {emails - allowed}"
    print("  ok: no credential-shaped content in the seed source")


def main() -> int:
    tests = [test_seed_and_idempotency, test_handover_close_and_open,
             test_platform_grants_and_brands, test_automated_entities_flow_through_ownership,
             test_intl_larry_grants_and_emmett_fb_retirement,
             test_ui_corrections_survive_reseed, test_no_credentials_in_seed]
    failed = 0
    for fn in tests:
        try:
            fn()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {fn.__name__}: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 52)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
