"""Tests for /api/editor/{id}/posts — the per-editor work-table + worklist surface.

Verifies the things that matter for that endpoint:
  * linked vs needs-link CLASSIFICATION (and unlinked items are SHOWN, not hidden)
  * it reuses the SAME post_key matcher as /api/editors (format-variant Live Links match)
  * asset_provider_fallback credits surface with their method intact
  * NO cross-editor leakage (one editor's posts never include another's)
  * its totals are CONSISTENT with /api/editors for the same person
  * filters (from/to/platform) scope linked-ness exactly like the other panels
  * a non-editor / unknown id 404s

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_editor_posts.py

Temp DB via ATTRIBUTION_DB_PATH (real attribution.db untouched).
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

# Point BOTH db.py and web/api.py at a throwaway DB before importing them.
_TMP = tempfile.mkdtemp(prefix="editor_posts_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from fastapi import HTTPException  # noqa: E402

from db import db  # noqa: E402
from web import api  # noqa: E402


# --------------------------------------------------------------------------- #
# Seed helpers
# --------------------------------------------------------------------------- #
IG_AAA = "https://www.instagram.com/p/AAA/"
IG_ZZZ = "https://www.instagram.com/p/ZZZ/"


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    if path.exists():
        path.unlink()
    db.init_db()


def add_editor(c, person_id="ed", name="Ed Itor", email="ed@agency.com"):
    c.execute(
        "INSERT INTO people(person_id, display_name, drive_email, active) VALUES(?,?,?,1)",
        (person_id, name, email),
    )


def add_sprout_post(c, post_id, permalink, *, platform="instagram", handle="founderhq",
                    post_format="INSTAGRAM_REEL", published_at="2026-05-01",
                    impressions=None, views=None, reach=None, engagements=None):
    """A metric-bearing Sprout post (its own sprout: content row) at `permalink`."""
    c.execute("INSERT INTO content(content_id, origin) VALUES(?, 'sprout')", ("sprout:" + post_id,))
    c.execute(
        "INSERT INTO posts(post_id, content_id, platform, handle, post_format, permalink, source, published_at) "
        "VALUES(?,?,?,?,?,?, 'sprout', ?)",
        (post_id, "sprout:" + post_id, platform, handle, post_format, permalink, published_at),
    )
    c.execute(
        "INSERT INTO post_metrics(post_id, captured_at, source_system, impressions, views, reach, engagements) "
        "VALUES(?, '2026-05-02', 'sprout', ?,?,?,?)",
        (post_id, impressions, views, reach, engagements),
    )


def credit_clickup(c, task_id, *, person="ed", method="assignee",
                   live_permalink=None, live_platform="instagram", title=None, clickup_status=None):
    """Credit `person` (editor) on a ClickUp ticket. If `live_permalink` is given, the
    ticket has a Live-Link post (its post_key is what the matcher compares)."""
    cid = "clickup:" + task_id
    c.execute(
        "INSERT INTO content(content_id, origin, pipeline, clickup_task_id, clickup_url, title, clickup_status) "
        "VALUES(?, 'clickup', 'main', ?, ?, ?, ?)",
        (cid, task_id, f"https://app.clickup.com/t/{task_id}", title or f"Title {task_id}", clickup_status),
    )
    c.execute(
        "INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
        "VALUES(?,?,'editor','clickup',?)",
        (cid, person, method),
    )
    if live_permalink:
        c.execute(
            "INSERT INTO posts(post_id, content_id, platform, permalink, source) VALUES(?,?,?,?, 'clickup')",
            ("cp_" + task_id, cid, live_platform, live_permalink),
        )
    return cid


def call(person_id, **overrides):
    kw = dict(platform=None, format=None, start=None, end=None, include_replies=False)
    kw.update(overrides)
    return api.editor_posts(person_id, **kw)


def by_content(res):
    return {r["content_id"]: r for r in res["rows"]}


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #
def test_linked_item_classified_with_metrics():
    reset_db()
    c = db.get_connection()
    add_editor(c)
    add_sprout_post(c, "sp1", IG_AAA, impressions=500000, reach=250000)
    credit_clickup(c, "T1", live_permalink=IG_AAA)  # Live Link == sprout permalink -> match
    c.commit(); c.close()

    res = call("ed")
    assert res["count"] == 1, res
    r = res["rows"][0]
    assert r["status"] == "linked", r
    assert r["impressions"] == 500000 and r["reach"] == 250000, r
    assert r["platform"] == "instagram" and r["post_format"] == "INSTAGRAM_REEL", r
    assert r["is_video"] is True, r
    assert r["has_live_link"] is True and r["live_link_matched"] is True, r
    assert r["clickup_url"] == "https://app.clickup.com/t/T1", r
    # totals gained the completed-denominator fields (coverage honesty): the
    # seeded ticket carries no clickup_status, so it counts as unstatused and
    # its linked item lands in linked_not_complete (the UI bar clamps at 100%).
    assert res["totals"] == {"content": 1, "completed": 0, "unstatused": 1, "linked": 1,
                             "completed_linked": 0, "linked_not_complete": 1, "needs_link": 0,
                             # the worklist splits three ways: a Live Link that EXISTS but
                             # does not resolve is ours to fix, not the editor's to redo
                             # (tests/web/test_link_state_split.py). Zero here — this
                             # ticket's link resolves.
                             "link_unresolved": 0,
                             "needs_asset": 0, "fallback": 0,
                             # all-time denominator behind the QUEUE counts, so the UI can
                             # name each tab's universe instead of comparing two numbers blind
                             "content_all_time": 1}, res["totals"]
    print("  ok: linked item classified, carries the matched Sprout post's metrics + format")


def test_needs_link_no_live_link_shown_with_ticket():
    reset_db()
    c = db.get_connection()
    add_editor(c)
    credit_clickup(c, "T2")  # credited, but NO Live-Link post anywhere
    c.commit(); c.close()

    res = call("ed")
    assert res["count"] == 1, res
    r = res["rows"][0]
    assert r["status"] == "needs_link", r
    assert r["has_live_link"] is False and r["live_link_matched"] is False, r
    assert r["post_id"] is None and r["impressions"] is None, r
    assert r["clickup_url"] == "https://app.clickup.com/t/T2", "worklist needs the ticket deep link"
    assert res["totals"]["needs_link"] == 1 and res["totals"]["linked"] == 0, res["totals"]
    print("  ok: no-Live-Link item is SHOWN as needs_link with a ClickUp deep link")


def test_clickup_status_surfaces_on_rows():
    # Part B: each row carries the per-ticket ClickUp pipeline status (null-safe). The UI
    # shows it on needs-link rows so "standby" (not started) reads differently from a
    # "complete" ticket that's still missing a link (a real hygiene gap).
    reset_db()
    c = db.get_connection()
    add_editor(c)
    credit_clickup(c, "TS", clickup_status="standby")                            # needs-link, standby
    add_sprout_post(c, "sp1", IG_AAA, impressions=200000)
    credit_clickup(c, "TC", live_permalink=IG_AAA, clickup_status="complete")    # linked, complete
    credit_clickup(c, "TN")                                                      # needs-link, no status
    c.commit(); c.close()

    rows = by_content(call("ed"))
    assert rows["clickup:TS"]["clickup_status"] == "standby" and rows["clickup:TS"]["status"] == "needs_link", rows["clickup:TS"]
    assert rows["clickup:TC"]["clickup_status"] == "complete", rows["clickup:TC"]
    assert rows["clickup:TN"]["clickup_status"] is None, "graceful: null when not populated yet"
    print("  ok: rows carry per-ticket clickup_status (null-safe when unpopulated)")


def test_needs_link_when_live_link_does_not_match():
    reset_db()
    c = db.get_connection()
    add_editor(c)
    add_sprout_post(c, "sp1", IG_AAA, impressions=100000)
    credit_clickup(c, "T3", live_permalink=IG_ZZZ)  # Live Link present, post_key ig:ZZZ != ig:AAA
    c.commit(); c.close()

    r = call("ed")["rows"][0]
    assert r["status"] == "needs_link", r
    assert r["has_live_link"] is True, "the Live Link exists..."
    assert r["live_link_matched"] is False, "...but its post_key matched no Sprout post"
    print("  ok: a Live Link that yields no post_key match -> needs_link (has_live_link=True)")


def test_post_key_reuse_format_variant_matches():
    # The whole point of reuse: a youtu.be Live Link must match a youtube.com/watch?v Sprout
    # post — exactly as /api/editors does, because it's the SAME post_key() join.
    reset_db()
    c = db.get_connection()
    add_editor(c)
    add_sprout_post(c, "sp1", "https://www.youtube.com/watch?v=QFakeFak050",
                    platform="youtube", post_format="YOUTUBE_VIDEO", impressions=400000)
    credit_clickup(c, "T", live_permalink="https://youtu.be/QFakeFak050?si=abc", live_platform="youtube")
    c.commit(); c.close()

    r = call("ed")["rows"][0]
    assert r["status"] == "linked" and r["impressions"] == 400000, r
    print("  ok: post_key matcher reused — youtu.be Live Link matches watch?v Sprout post")


def test_fallback_method_surfaces():
    reset_db()
    c = db.get_connection()
    add_editor(c)
    add_sprout_post(c, "sp1", IG_AAA, impressions=200000)
    credit_clickup(c, "TA", method="assignee", live_permalink=IG_AAA)        # linked, high-conf
    credit_clickup(c, "TF", method="asset_provider_fallback")                # needs-link, low-conf
    c.commit(); c.close()

    res = call("ed")
    rows = by_content(res)
    assert rows["clickup:TA"]["attribution_method"] == "assignee", rows["clickup:TA"]
    assert rows["clickup:TF"]["attribution_method"] == "asset_provider_fallback", rows["clickup:TF"]
    assert rows["clickup:TF"]["status"] == "needs_link", "fallback item still surfaces, not hidden"
    assert res["totals"]["fallback"] == 1 and res["totals"]["content"] == 2, res["totals"]
    print("  ok: asset_provider_fallback credits surface with method intact")


def test_no_cross_editor_leakage():
    reset_db()
    c = db.get_connection()
    add_editor(c, "ed")
    add_editor(c, "other", "Other Ed", "other@agency.com")
    add_sprout_post(c, "spA", IG_AAA, impressions=111)
    add_sprout_post(c, "spB", IG_ZZZ, impressions=222)
    credit_clickup(c, "TA", person="ed", live_permalink=IG_AAA)
    credit_clickup(c, "TB", person="other", live_permalink=IG_ZZZ)
    c.commit(); c.close()

    ed = call("ed")
    other = call("other")
    assert {r["content_id"] for r in ed["rows"]} == {"clickup:TA"}, ed["rows"]
    assert {r["content_id"] for r in other["rows"]} == {"clickup:TB"}, other["rows"]
    assert ed["rows"][0]["impressions"] == 111, "ed must not inherit other's metrics"
    assert other["rows"][0]["impressions"] == 222, other["rows"][0]
    print("  ok: per-editor scoped — no cross-editor leakage")


def test_totals_consistent_with_editors_endpoint():
    # The per-post totals must agree with the aggregate /api/editors row (same matcher).
    reset_db()
    c = db.get_connection()
    add_editor(c)
    add_sprout_post(c, "sp1", IG_AAA, impressions=300000)
    credit_clickup(c, "TA", live_permalink=IG_AAA)               # linked
    credit_clickup(c, "TN")                                      # needs-link (no live link)
    credit_clickup(c, "TF", method="asset_provider_fallback")    # needs-link + fallback
    c.commit(); c.close()

    ep = call("ed")["totals"]
    agg = next(r for r in api.editors(platform=None, format=None, start=None, end=None,
                                      include_replies=False, limit=200)["rows"] if r["person_id"] == "ed")
    assert ep["content"] == agg["content_count"], (ep, agg)
    assert ep["linked"] == agg["linked_items"], (ep, agg)
    assert ep["fallback"] == agg["fallback_items"], (ep, agg)
    print(f"  ok: totals match /api/editors (content={ep['content']}, linked={ep['linked']}, fallback={ep['fallback']})")


def test_linked_stays_linked_when_window_excludes_metrics():
    # Classification is ALL-TIME: a working Live Link stays "linked" even when the active
    # date window excludes its post. Only the DISPLAYED metrics are scoped out.
    reset_db()
    c = db.get_connection()
    add_editor(c)
    add_sprout_post(c, "sp1", IG_AAA, published_at="2026-05-01", impressions=300000)
    credit_clickup(c, "T", live_permalink=IG_AAA)
    c.commit(); c.close()

    r0 = call("ed")["rows"][0]  # no window
    assert r0["status"] == "linked" and r0["in_window"] is True and r0["impressions"] == 300000, r0

    res = call("ed", end="2026-04-30")  # window EXCLUDES the post's publish date
    r = res["rows"][0]
    assert r["status"] == "linked", "a working Live Link stays linked (all-time classification)"
    assert r["in_window"] is False, r
    assert r["impressions"] is None and r["views"] is None, "metrics scoped out of the window"
    # The QUEUE is window-stable: a ticket needing no link still needs none. The range-scoped
    # STAT is a different question — this item carries no resolvable content date, so it sits
    # outside every window and the in-range `linked` count is 0. Two universes, both stated.
    assert res["totals"]["needs_link"] == 0, "needs_link is window-stable (a QUEUE, all-time)"
    assert res["totals"]["content_all_time"] == 1, res["totals"]
    assert r["in_range"] is False, "undated content cannot sit inside a window"
    assert res["totals"]["linked"] == 0, "the range-scoped STAT excludes it; the row stays linked"
    print("  ok: row stays linked + queue stable, while the range-scoped stat scopes out")


def test_needs_link_count_stable_across_windows():
    # The headline guarantee: the worklist (needs_link) is identical across windows; only the
    # metrics move. (Mirrors 'Bram's needs-link count stable across 7d / 30d / All time'.)
    reset_db()
    c = db.get_connection()
    add_editor(c)
    add_sprout_post(c, "sp1", IG_AAA, published_at="2026-05-01", impressions=300000)
    credit_clickup(c, "TL", live_permalink=IG_AAA)   # linked all-time
    credit_clickup(c, "TN")                          # genuinely needs a link
    c.commit(); c.close()
    counts = {
        "all": call("ed")["totals"]["needs_link"],
        "excl": call("ed", end="2026-04-30")["totals"]["needs_link"],
        "incl": call("ed", start="2026-05-01", end="2026-05-01")["totals"]["needs_link"],
    }
    assert len(set(counts.values())) == 1, f"needs_link must be window-stable: {counts}"
    assert counts["all"] == 1, counts
    print(f"  ok: needs_link stable across windows (= {counts['all']}); only metrics move")


def test_profile_stats_agree_with_editors_card_across_windows():
    # THE 2026-07-22 cross-screen guarantee. The card (/api/editors) and the profile
    # (/api/editor/{id}/posts) must read the SAME ClickUp-coverage numbers for the same
    # editor at the same range. They used to disagree at a narrow window: the card's stat
    # windowed while the profile ran window-stable. Both now scope on the content-date axis.
    reset_db()
    c = db.get_connection()
    add_editor(c)
    add_sprout_post(c, "sp1", IG_AAA, published_at="2026-05-01", impressions=500000)
    # a completed, Live-Link-matched ticket whose content date (went_live_at) is 2026-05-01
    cid = credit_clickup(c, "T1", live_permalink=IG_AAA, clickup_status="complete")
    c.execute("UPDATE content SET went_live_at='2026-05-01' WHERE content_id=?", (cid,))
    # a second completed ticket, dated in a DIFFERENT month, no link
    cid2 = credit_clickup(c, "T2", clickup_status="complete")
    c.execute("UPDATE content SET went_live_at='2026-07-15' WHERE content_id=?", (cid2,))
    # a THIRD ticket that went live in APRIL but whose Live-Link post is the MAY sp1 — the
    # union (either-axis) case: in a May-only window its content date is out but its post is
    # in, so it must count toward `content` on BOTH screens identically (slice-1 review).
    cid3 = credit_clickup(c, "T3", live_permalink=IG_AAA, clickup_status="complete")
    c.execute("UPDATE content SET went_live_at='2026-04-10' WHERE content_id=?", (cid3,))
    c.commit(); c.close()

    for start, end in [(None, None), ("2026-05-01", "2026-05-31"), ("2026-07-01", "2026-07-31"),
                       ("2026-04-25", "2026-05-10")]:
        prof = call("ed", start=start, end=end)["totals"]
        card = next(r for r in api.editors(platform=None, format=None, start=start, end=end,
                                           include_replies=False, limit=200)["rows"]
                    if r["person_id"] == "ed")
        assert prof["content"] == card["content_count"], ("content", start, end, prof, card)
        assert prof["completed"] == card["completed_count"], ("completed", start, end, prof, card)
        assert prof["completed_linked"] == card["completed_linked"], ("linked", start, end, prof, card)
    print("  ok: profile stats equal the card's across windows, incl. the either-axis union case")


def test_404_for_unknown_or_non_editor():
    reset_db()
    c = db.get_connection()
    add_editor(c)
    credit_clickup(c, "T1", live_permalink=IG_AAA)
    # a person who exists but is only a repurposer (not an editor)
    c.execute("INSERT INTO people(person_id, display_name, active) VALUES('rep','Rep Urposer',1)")
    c.execute("INSERT INTO content(content_id, origin) VALUES('clickup:R','clickup')")
    c.execute("INSERT INTO credits(content_id, person_id, role, source) VALUES('clickup:R','rep','repurposer','clickup')")
    c.commit(); c.close()

    for bad in ("ghost", "rep"):
        try:
            call(bad)
            assert False, f"expected 404 for {bad!r}"
        except HTTPException as exc:
            assert exc.status_code == 404, exc
    print("  ok: unknown id and non-editor both 404")


def test_needs_asset_flags_and_totals():
    """The asset-link hygiene view: rows at ASSET-EXPECTED statuses (ready to
    post / complete) with no Drive url anywhere flag needs_asset; a task-id
    sibling carrying the url clears it; earlier statuses never count."""
    reset_db()
    conn = db.get_connection()
    add_editor(conn)
    # complete, no drive url anywhere -> NEEDS ASSET
    credit_clickup(conn, "T1", clickup_status="complete")
    # ready to post, url on a task-id SIBLING row -> covered
    credit_clickup(conn, "T2", clickup_status="ready to post")
    conn.execute("INSERT INTO content(content_id, origin, clickup_task_id, source_drive_url) "
                 "VALUES('DRIVEFILE2','clickup','T2','https://drive.google.com/file/d/F2/view')")
    # in progress, no url -> the asset legitimately may not exist yet
    credit_clickup(conn, "T3", clickup_status="in progress")
    # complete with its OWN url -> covered
    credit_clickup(conn, "T4", clickup_status="complete")
    conn.execute("UPDATE content SET source_drive_url='https://drive.google.com/file/d/F4/view' "
                 "WHERE content_id='clickup:T4'")
    conn.commit()
    conn.close()
    res = call("ed")
    rows = by_content(res)
    assert rows["clickup:T1"]["needs_asset"] is True and rows["clickup:T1"]["has_asset_link"] is False
    assert rows["clickup:T2"]["needs_asset"] is False and rows["clickup:T2"]["has_asset_link"] is True
    assert rows["clickup:T3"]["needs_asset"] is False, "in-progress never counts"
    assert rows["clickup:T4"]["needs_asset"] is False
    assert res["totals"]["needs_asset"] == 1, res["totals"]
    # the all-up pipeline count on /api/editors agrees (T1 only)
    ed_totals = api.editors(platform=None, format=None, start=None, end=None,
                            include_replies=False, limit=200)["totals"]
    assert ed_totals["needs_asset"] == 1, ed_totals
    print("  ok: needs_asset = scoped statuses w/o any Drive url; sibling url clears; totals agree")


def main() -> int:
    tests = [
        test_linked_item_classified_with_metrics,
        test_needs_link_no_live_link_shown_with_ticket,
        test_clickup_status_surfaces_on_rows,
        test_needs_link_when_live_link_does_not_match,
        test_post_key_reuse_format_variant_matches,
        test_fallback_method_surfaces,
        test_no_cross_editor_leakage,
        test_totals_consistent_with_editors_endpoint,
        test_needs_asset_flags_and_totals,
        test_linked_stays_linked_when_window_excludes_metrics,
        test_needs_link_count_stable_across_windows,
        test_profile_stats_agree_with_editors_card_across_windows,
        test_404_for_unknown_or_non_editor,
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
