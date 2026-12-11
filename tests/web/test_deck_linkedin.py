"""Tests for web/deck_linkedin.py — the LinkedIn weekly deck data layer (slice 1).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_deck_linkedin.py

Synthetic DB via ATTRIBUTION_DB_PATH. These are the ADVERSARIAL cases — the ones real
data cannot supply, or supplies only by luck:

  1. the format rule classifies all six formats off (content_category, URN type)
  2. OPEN VOCABULARY: DOCUMENT / ALBUM / LINK+ugcPost / a value invented today all land in
     `unclassified` — never mislabelled into a real format, never dropped
  3. the split always reconciles to the week's post count
  4. the unclassified warning fires above the share threshold and stays quiet below it,
     while the detail is reported either way
  5. the fold boundary: 139 / exactly 140 / 141
  6. no caption, and whitespace-only caption, assert NOTHING about the fold
  7. an empty-format week renders an honest empty state — not a blank, not a fabrication,
     not a post borrowed from another format
  8. a reach-absent post is NOT ranked as 0 and is reported as awaiting metrics
  9. week EDGES under ET: a post at 22:00 ET Saturday belongs to the week that is ending,
     even though its UTC date is already the next week
 10. et_hour is DST-correct (a fixed -4 offset would pass July and fail January)
 11. the article slide names the page-view absence; the rolling median degrades to None
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="deck_li_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import api  # noqa: E402
from web import deck  # noqa: E402
from web import deck_linkedin as li  # noqa: E402

CAP = "2026-07-26T00:00:00+00:00"
MAIN = "Founder Prime"          # in api.MAIN_HANDLES
WEEK = "2026-W30"                 # Sun 2026-07-19 .. Sat 2026-07-25
S, E = deck._week_bounds(WEEK)


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


def conn_():
    c = db.get_connection()
    db.register_week_day(c)
    return c


def add(conn, pid, *, category, urn="share", published, reach=None, impressions=None,
        engagements=None, caption=None, native=None):
    """One LinkedIn post + (optionally) its metric snapshot, shaped like the real rows."""
    native = native if native is not None else f"urn:li:{urn}:{abs(hash(pid)) % 10**18}"
    cid = f"sprout:{pid}"
    conn.execute(
        "INSERT INTO content(content_id, title, pipeline, origin) VALUES(?,?, 'alt', 'sprout')",
        (cid, caption),
    )
    conn.execute(
        "INSERT INTO posts(post_id, content_id, platform, handle, handle_type, post_format, "
        "content_category, permalink, native_post_id, source, published_at) "
        "VALUES(?,?, 'linkedin', ?, 'main', 'LINKEDIN_PERSONAL_POST', ?,?,?, 'sprout', ?)",
        (pid, cid, MAIN, category, f"https://linkedin.com/feed/update/{native}", native, published),
    )
    if reach is not None or impressions is not None or engagements is not None:
        conn.execute(
            "INSERT INTO post_metrics(post_id, captured_at, source_system, reach, impressions, "
            "engagements) VALUES(?,?, 'sprout', ?,?,?)",
            (pid, CAP, reach, impressions, engagements),
        )


def fmt_of(conn, pid):
    return conn.execute(
        f"SELECT {li.LI_FORMAT_CASE} FROM posts p WHERE p.post_id = ?", (pid,)
    ).fetchone()[0]


# --------------------------------------------------------------------------- #
def test_format_rule_all_six():
    reset_db()
    c = conn_()
    cases = [
        ("v", "VIDEO", "share",   "video"),
        ("v2", "VIDEO", "ugcPost", "video"),     # VIDEO wins regardless of URN
        ("p", "POLL",  "ugcPost", "poll"),
        ("b", "PHOTO", "share",   "bsu"),
        ("c", "PHOTO", "ugcPost", "carousel"),
        ("t", "TEXT",  "share",   "text"),
        ("l", "LINK",  "share",   "text"),       # LINK folds into text
        ("a", "TEXT",  "ugcPost", "article"),
    ]
    for pid, cat, urn, _ in cases:
        add(c, pid, category=cat, urn=urn, published="2026-07-20T12:00:00Z", reach=10)
    c.commit()
    for pid, cat, urn, want in cases:
        got = fmt_of(c, pid)
        assert got == want, f"{cat}+{urn} should be {want}, got {got}"
    c.close()
    print("  ok: all six formats classify off (content_category, URN type)")


def test_open_vocabulary_falls_to_unclassified():
    """The rule must never guess. Anything it does not name is unclassified."""
    reset_db()
    c = conn_()
    cases = [
        ("d", "DOCUMENT", "ugcPost"),   # real — 1 exists in production
        ("d2", "DOCUMENT", "share"),
        ("al", "ALBUM", "ugcPost"),     # real — IG/Threads today, could reach LI
        ("al2", "ALBUM", "share"),
        ("lu", "LINK", "ugcPost"),      # LINK is text only on `share`
        ("pu", "POLL", "share"),        # POLL is named, so this stays poll (control)
        ("new", "NEWSLETTER_THING", "share"),   # a value invented after this code shipped
        ("none", None, "share"),        # no category at all
    ]
    for pid, cat, urn in cases:
        add(c, pid, category=cat, urn=urn, published="2026-07-20T12:00:00Z", reach=10)
    c.commit()
    for pid, cat, urn in cases:
        got = fmt_of(c, pid)
        if cat == "POLL":
            assert got == "poll", "POLL is a named arm and must stay poll"
            continue
        assert got == "unclassified", \
            f"{cat}+{urn} must be unclassified (never guessed into a format), got {got}"
    counts = li.format_counts(c, api, deck, S, E)
    assert counts["unclassified"] == 7, f"expected 7 unclassified, got {counts['unclassified']}"
    assert li.reconciles(counts), "the split must account for every post"
    detail = {(d["content_category"], d["urn_type"]) for d in counts["unclassified_detail"]}
    assert ("DOCUMENT", "ugcPost") in detail and ("NEWSLETTER_THING", "share") in detail, \
        f"the residue must be NAMED, got {detail}"
    c.close()
    print("  ok: DOCUMENT/ALBUM/LINK+ugcPost/unknown/NULL -> unclassified, named, reconciling")


def test_unclassified_warning_threshold():
    reset_db()
    c = conn_()
    # 19 classified + 1 unclassified = 5% exactly -> NOT above the threshold, so quiet.
    for i in range(19):
        add(c, f"ok{i}", category="PHOTO", urn="share", published="2026-07-20T12:00:00Z", reach=10)
    add(c, "bad", category="DOCUMENT", urn="ugcPost", published="2026-07-20T12:00:00Z", reach=10)
    c.commit()
    counts = li.format_counts(c, api, deck, S, E)
    assert counts["unclassified_share"] == 0.05, counts["unclassified_share"]
    assert counts["warning"] is None, "at exactly the threshold the warning stays quiet"
    assert counts["unclassified_detail"], "but the residue is still named"
    # One more unclassified pushes it over.
    add(c, "bad2", category="ALBUM", urn="share", published="2026-07-20T12:00:00Z", reach=10)
    c.commit()
    counts = li.format_counts(c, api, deck, S, E)
    assert counts["warning"] is not None, "above the threshold it must warn"
    assert "did not match any known LinkedIn format" in counts["warning"]
    assert li.reconciles(counts)
    c.close()
    print("  ok: unclassified warning fires above the share threshold, quiet at it, named always")


def test_fold_boundary():
    assert li.fold_state("x" * 139)["beyond_fold"] is False
    assert li.fold_state("x" * 140)["beyond_fold"] is False, \
        "exactly at the fold is NOT beyond it"
    st = li.fold_state("x" * 141)
    assert st["beyond_fold"] is True
    assert len(st["visible_text"]) == 140 and len(st["beyond_fold_text"]) == 1
    assert st["chars"] == 141
    assert "typical fold" in st["note"], "the wording must stay hedged, never a verdict"
    # No truncation boolean anywhere in the contract.
    assert "truncated" not in " ".join(st.keys())
    print("  ok: fold boundary 139/140/141; wording hedged; no truncation verdict")


def test_fold_asserts_nothing_without_a_caption():
    for empty in (None, "", "   ", "\n\t "):
        st = li.fold_state(empty)
        assert st["has_caption"] is False, f"{empty!r} must not count as a caption"
        assert st["beyond_fold"] is None, "no caption -> no fold claim at all"
        assert st["chars"] is None and st["note"] is None
    print("  ok: absent/blank caption asserts nothing about the fold (None, never False)")


def test_empty_format_week_is_honest():
    reset_db()
    c = conn_()
    add(c, "b1", category="PHOTO", urn="share", published="2026-07-20T12:00:00Z", reach=500)
    c.commit()
    vid = li.top_by_format(c, api, deck, S, E, "video")
    assert vid["items"] == [], "no videos -> no items"
    assert vid["empty"] is True
    assert vid["empty_note"] == "No video posts published this week."
    assert vid["cohort_n"] == 0
    # and it must not have borrowed the BSU
    assert all(x["format"] == "bsu" for x in li.top_by_format(c, api, deck, S, E, "bsu")["items"])
    c.close()
    print("  ok: empty format renders an honest empty state, borrows nothing")


def test_reach_absent_is_not_ranked_as_zero():
    reset_db()
    c = conn_()
    add(c, "has", category="PHOTO", urn="share", published="2026-07-20T12:00:00Z", reach=900)
    # metric row exists but reach is NULL (Sprout captured impressions only)
    add(c, "null", category="PHOTO", urn="share", published="2026-07-20T12:00:00Z",
        reach=None, impressions=50)
    c.commit()
    top = li.top_by_format(c, api, deck, S, E, "bsu")
    ids = [x["post_id"] for x in top["items"]]
    assert ids == ["has"], f"a reach-absent post must not be ranked, got {ids}"
    assert top["unranked_absent"] == 1
    assert "awaiting their first metrics" in (top["absent_note"] or "")
    # the absent post, if surfaced anywhere, carries the explicit flag rather than a 0
    shaped = li._shape({"post_id": "x", "fmt": "bsu", "permalink": None, "published_at": None,
                        "reach": None, "impressions": None, "engagements": None,
                        "likes": None, "comments": None, "shares": None, "caption": None})
    assert shaped["reach"] is None and shaped["reach_absent"] is True, \
        "absent reach must stay None with an explicit flag — never coerced to 0"
    c.close()
    print("  ok: reach-absent post is unranked + flagged, never sorted as 0")


def test_week_edges_under_et():
    """The ET convention decides membership, not the UTC date prefix."""
    reset_db()
    c = conn_()
    # 2026-07-19T02:00Z == Sat 2026-07-18 22:00 ET -> the week BEFORE W30.
    add(c, "before", category="PHOTO", urn="share", published="2026-07-19T02:00:00Z", reach=10)
    # 2026-07-26T03:00Z == Sat 2026-07-25 23:00 ET -> still inside W30.
    add(c, "inside", category="PHOTO", urn="share", published="2026-07-26T03:00:00Z", reach=20)
    # plainly inside
    add(c, "mid", category="PHOTO", urn="share", published="2026-07-22T12:00:00Z", reach=30)
    c.commit()
    ids = {x["post_id"] for x in li.top_by_format(c, api, deck, S, E, "bsu")["items"]}
    assert "before" not in ids, "a 22:00-ET-Saturday post belongs to the ending week, not W30"
    assert {"inside", "mid"} <= ids, f"both in-week posts must be present, got {ids}"
    assert li.format_counts(c, api, deck, S, E)["total"] == 2, "week count follows ET membership"
    c.close()
    print("  ok: ET week edges — UTC-next-day post still counts to the week that is ending")


def test_et_hour_is_dst_correct():
    reset_db()
    c = conn_()
    li.register_et_hour(c)
    # 12:00Z is 08:00 EDT in July but 07:00 EST in January. A fixed -4 offset gets January wrong.
    assert c.execute("SELECT et_hour('2026-07-15T12:00:00Z')").fetchone()[0] == 8
    assert c.execute("SELECT et_hour('2026-01-15T12:00:00Z')").fetchone()[0] == 7
    assert c.execute("SELECT et_hour(NULL)").fetchone()[0] is None
    assert c.execute("SELECT et_hour('not-a-timestamp')").fetchone()[0] is None, \
        "a bad row degrades to NULL, never takes the query down"
    c.close()
    print("  ok: et_hour is DST-correct and degrades on bad input")


def test_articles_state_the_page_view_absence():
    reset_db()
    c = conn_()
    add(c, "a1", category="TEXT", urn="ugcPost", published="2026-07-20T12:00:00Z", reach=100)
    add(c, "b1", category="PHOTO", urn="share", published="2026-07-20T12:00:00Z", reach=300)
    c.commit()
    a = li.articles(c, api, deck, S, E)
    assert a["in_feed_reach"] == 100 and a["week_reach"] == 400
    assert a["in_feed_share"] == 0.25
    assert a["metric_shown"] == "in-feed reach"
    assert a["absent_metric"] == "article page views"
    low = a["absence_note"].lower()
    assert "page views" in low and "not available" in low, \
        "the slide must NAME the absence, not quietly omit it"
    assert "not a stand-in" in low, "and must refuse in-feed reach as a proxy for readership"
    c.close()
    print("  ok: article slide names the page-view absence and refuses the proxy")


def test_rolling_median_degrades_to_none():
    reset_db()
    c = conn_()
    add(c, "b1", category="PHOTO", urn="share", published="2026-07-20T12:00:00Z", reach=100)
    c.commit()
    med = li.rolling_medians(c, api, deck, WEEK)
    for f in li.FORMATS:
        assert med["by_format"][f]["median_reach"] is None, \
            "no history must give None, never 0 (0 would read as 'reaches nobody')"
        assert med["by_format"][f]["label"].endswith("—")
    assert med["window"]["weeks"] == 10
    c.close()
    print("  ok: rolling median with no history is None/em-dash, never 0")


def test_bottom_excludes_tops():
    reset_db()
    c = conn_()
    for i, rc in enumerate([10, 20, 30, 40, 50, 60]):
        add(c, f"b{i}", category="PHOTO", urn="share",
            published="2026-07-20T12:00:00Z", reach=rc)
    c.commit()
    top = li.top_by_format(c, api, deck, S, E, "bsu")
    bot = li.bottom_performers(c, api, deck, S, E)
    top_ids = {x["post_id"] for x in top["items"]}
    bot_ids = {x["post_id"] for x in bot["items"]}
    assert top_ids == {"b5", "b4", "b3"}, top_ids
    assert bot_ids == {"b0", "b1", "b2"}, bot_ids
    assert not (top_ids & bot_ids), "a post must never headline both ends of the deck"
    c.close()
    print("  ok: bottom performers exclude every displayed top")


def test_timing_is_labelled_correlational():
    reset_db()
    c = conn_()
    add(c, "m", category="PHOTO", urn="share", published="2026-07-20T12:00:00Z",
        reach=10, impressions=100)
    c.commit()
    t = li.timing(c, api, deck)
    assert "Correlational" in t["label"]
    assert "not an experiment" in t["note"]
    assert "NOT found" in t["tested_and_rejected"] and "business-hours" in t["tested_and_rejected"].lower()
    c.close()
    print("  ok: timing carries the correlational label and the dead business-hours hypothesis")


def test_assemble_token_completeness_and_empty_states():
    """The spec and the assembler must agree exactly, and an empty cohort must render its
    empty NOTE while its numbered slots render the em dash — never 0, never a blank box."""
    reset_db()
    c = conn_()
    add(c, "b1", category="PHOTO", urn="share", published="2026-07-20T12:00:00Z", reach=500)
    add(c, "b2", category="PHOTO", urn="share", published="2026-07-21T12:00:00Z", reach=400)
    c.commit()
    d = li.assemble(c, api, deck, WEEK)
    t = d["tokens"]
    spec = {r["token"] for r in li.token_spec()} - {"li_trend_table"}
    assert spec == set(t), (
        f"spec/assemble mismatch: missing={sorted(spec - set(t))} extra={sorted(set(t) - spec)}")
    # video cohort is empty this fixture-week
    assert t["li_video_empty"] == "No video posts published this week."
    for i in (1, 2, 3):
        assert t[f"li_video_{i}_reach"] == li.EM, "an empty slot is an em dash, never 0"
        assert t[f"li_video_{i}_link"] == ""
    # the populated cohort has real numbers and no empty note
    assert t["li_bsu_1_reach"] == "500" and t["li_bsu_2_reach"] == "400"
    assert t["li_bsu_3_reach"] == li.EM, "only two BSUs exist; the third slot must be absent"
    assert t["li_bsu_empty"] == ""
    assert "0" not in {t["li_video_1_reach"], t["li_video_2_reach"]}
    c.close()
    print("  ok: spec == assemble tokens; empty cohorts render notes + em dashes, never 0")


def test_assemble_surfaces_unclassified():
    reset_db()
    c = conn_()
    for i in range(5):
        add(c, f"b{i}", category="PHOTO", urn="share",
            published="2026-07-20T12:00:00Z", reach=100)
    add(c, "doc", category="DOCUMENT", urn="ugcPost",
        published="2026-07-20T12:00:00Z", reach=100)
    c.commit()
    d = li.assemble(c, api, deck, WEEK)
    note = d["tokens"]["li_unclassified_note"]
    assert note, "an unclassified post must never be silent on the deck"
    assert "did not match" in note
    assert d["counts"]["total"] == 6 and d["counts"]["unclassified"] == 1
    # the split line shows only real formats and must not absorb the unclassified post
    assert "Unclassified" not in d["tokens"]["li_format_split"]
    assert sum(d["counts"]["by_format"].values()) == 5
    c.close()
    print("  ok: unclassified surfaces in its own note and never joins the format split")


def test_assemble_fold_marker_long_vs_short():
    reset_db()
    c = conn_()
    long_cap = "L" * 400
    short_cap = "S" * 50
    add(c, "long", category="TEXT", urn="share", published="2026-07-20T12:00:00Z",
        reach=900, caption=long_cap)
    add(c, "short", category="TEXT", urn="share", published="2026-07-21T12:00:00Z",
        reach=800, caption=short_cap)
    add(c, "nocap", category="TEXT", urn="share", published="2026-07-22T12:00:00Z",
        reach=700, caption=None)
    c.commit()
    t = li.assemble(c, api, deck, WEEK)["tokens"]
    # ranked by reach: long(900), short(800), nocap(700)
    assert t["li_text_1_visible"] == long_cap[:140]
    assert t["li_text_1_beyond"] == long_cap[140:]
    assert "typical fold" in t["li_text_1_fold_note"]
    assert t["li_text_2_visible"] == short_cap
    assert t["li_text_2_beyond"] == "", "a short post renders NO dimmed tail"
    assert t["li_text_2_fold_note"] == "", "a short post makes no fold claim"
    assert t["li_text_3_visible"] == "(no caption)"
    assert t["li_text_3_beyond"] == "" and t["li_text_3_fold_note"] == ""
    c.close()
    print("  ok: fold marker renders on the long post, absent on short and caption-less")


def test_assemble_never_defaults_to_an_incomplete_week():
    reset_db()
    c = conn_()
    add(c, "b1", category="PHOTO", urn="share", published="2026-07-20T12:00:00Z", reach=10)
    c.commit()
    d = li.assemble(c, api, deck)
    end = deck._week_bounds(d["week"])[1]
    cur_start = deck._week_start(__import__("datetime").datetime.now(
        __import__("datetime").timezone.utc).date())
    assert __import__("datetime").date.fromisoformat(end) < cur_start, \
        f"default week {d['week']} must be entirely in the past"
    assert d["week"] == d["default_week"]
    c.close()
    print("  ok: assemble never defaults to the in-progress week")


def test_trend_note_is_slide_length():
    """compute_trends enumerates every missing week per metric — useful in the payload,
    unreadable on a slide. The token must summarise; the detail stays in the dict."""
    reset_db()
    c = conn_()
    add(c, "b1", category="PHOTO", urn="share", published="2026-07-20T12:00:00Z", reach=10)
    c.commit()
    d = li.assemble(c, api, deck, WEEK)
    note = d["tokens"]["li_trend_note"]
    assert len(note) < 400, f"trend note must be slide-length, got {len(note)} chars"
    if note:
        assert "no data in" in note, "a gap must be named as an absence"
        assert "never counted as 0" in note, "and explicitly distinguished from zero"
    c.close()
    print("  ok: trend note is slide-length and names gaps as absences, not zeros")


def test_trend_is_post_level_with_named_grains():
    """Slide 8 is post-level by decision. Followers stays account-level; every other column
    is a post-level weekly sum, and each column NAMES its grain so two bases can never be
    read as one."""
    reset_db()
    c = conn_()
    # selected week: 2 posts, sums 300 reach / 900 impressions / 30 engagements
    add(c, "a", category="PHOTO", urn="share", published="2026-07-20T12:00:00Z",
        reach=100, impressions=400, engagements=10)
    add(c, "b", category="TEXT", urn="share", published="2026-07-21T12:00:00Z",
        reach=200, impressions=500, engagements=20)
    # one trailing week (2026-W29 = 07-12..07-18): 1 post, reach 50
    add(c, "prev", category="PHOTO", urn="share", published="2026-07-15T12:00:00Z",
        reach=50, impressions=80, engagements=5)
    c.commit()
    tr = li.post_level_trend(c, api, deck, WEEK)
    grains = {col["key"]: col["grain"] for col in tr["columns"]}
    assert grains["followers"] == "account-level snapshot"
    assert grains["posts"] == "posts published"
    for m in ("impressions", "reach", "engagements"):
        assert grains[m] == "post-level sum", f"{m} must be labelled post-level"
    assert "no account-level series" in tr["basis_note"]
    cur = tr["current"]
    assert cur["week"] == WEEK and cur["is_current"] is True
    assert (cur["posts"], cur["reach"], cur["impressions"], cur["engagements"]) == (2, 300, 900, 30)
    # the average is over TRAILING weeks only — the selected week must not be folded in
    assert all(not r["is_current"] for r in tr["history"])
    assert len(tr["history"]) == li.MEDIAN_WEEKS
    assert tr["average"]["reach"] == 50, "one trailing week has reach 50; gaps are skipped"
    assert tr["difference"]["reach"] == 250, "difference = current - average"
    # rows run oldest -> newest and end on the selected week
    assert tr["rows"][-1]["is_current"] and len(tr["rows"]) == li.TREND_ROWS
    t = li.assemble(c, api, deck, WEEK)["tokens"]
    assert t["li_trend_h_reach"] == "Reach (post-level sum)"
    assert t["li_trend_h_followers"] == "Followers (account-level snapshot)"
    assert t["li_trend_basis"] == li.TREND_BASIS_NOTE
    assert t[f"li_trend_w{li.TREND_ROWS}_posts"] == "2", "last row is the selected week"
    assert t["li_trend_diff_reach"].startswith("+")
    c.close()
    print("  ok: slide 8 is post-level with one named grain per column")


def test_trend_zero_posts_is_real_but_absent_sums_are_not():
    """A week with no posts genuinely had 0 posts — that renders 0. Its SUMS, however, were
    never captured, and must not render 0 (which would assert it reached nobody)."""
    reset_db()
    c = conn_()
    add(c, "a", category="PHOTO", urn="share", published="2026-07-20T12:00:00Z", reach=100)
    c.commit()
    t = li.assemble(c, api, deck, WEEK)["tokens"]
    # row 1 is the oldest trailing week — empty in this fixture
    assert t["li_trend_w1_posts"] == "0", "a zero post count is a real, sayable value"
    for m in ("impressions", "reach", "engagements", "followers"):
        assert t[f"li_trend_w1_{m}"] == li.EM, \
            f"{m} was never captured that week — must be an em dash, not 0"
    c.close()
    print("  ok: 0 posts renders 0; uncaptured sums render em dashes")


def main() -> int:
    tests = [
        test_format_rule_all_six,
        test_open_vocabulary_falls_to_unclassified,
        test_unclassified_warning_threshold,
        test_fold_boundary,
        test_fold_asserts_nothing_without_a_caption,
        test_empty_format_week_is_honest,
        test_reach_absent_is_not_ranked_as_zero,
        test_week_edges_under_et,
        test_et_hour_is_dst_correct,
        test_articles_state_the_page_view_absence,
        test_rolling_median_degrades_to_none,
        test_bottom_excludes_tops,
        test_timing_is_labelled_correlational,
        test_assemble_token_completeness_and_empty_states,
        test_assemble_surfaces_unclassified,
        test_assemble_fold_marker_long_vs_short,
        test_assemble_never_defaults_to_an_incomplete_week,
        test_trend_note_is_slide_length,
        test_trend_is_post_level_with_named_grains,
        test_trend_zero_posts_is_real_but_absent_sums_are_not,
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
