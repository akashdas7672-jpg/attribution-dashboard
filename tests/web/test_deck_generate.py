"""Tests for web/deck_generate.py — the Slides clone-populate token layer (slice 2a).

No network, no pytest (pure functions only — no Drive/Slides calls). Run:
    ./.venv/bin/python tests/web/test_deck_generate.py

Covers the guarantees the deck generation rests on:
  1. token consistency — the tokens INTRODUCED by tokenization are exactly the tokens FILLED
     by generate (no drift, so no stray {{token}} and no orphan value).
  2. completeness — build_token_values returns EVERY token; generate clears every token even
     when a value is missing (-> "") so a literal {{token}} can never reach the output.
  3. static-untouched — generate only ever searches for {{token}} strings, and no token map
     entry targets the static slides' literals (10-week avg / Thank you / headers).
  4. data -> token formatting (reach -> 868K, followers -> 11.7M, pct -> -24.4%, week range).
  5. data -> token MAPPING from an /api/deck-shaped payload, incl. blanks for absent slots
     and absent manual fields.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from web import deck_generate as g  # noqa: E402

TOKEN_RE = re.compile(r"\{\{([a-z0-9_]+)\}\}")

DECK = {
    "platform_label": "Instagram",
    "week_start": "2026-06-15", "week_end": "2026-06-21",
    "prev_week_start": "2026-06-08", "prev_week_end": "2026-06-14",
    "title": {"followers": 11_700_000},
    "wow": {"reach": {"pct": -24.4}, "impressions": {"pct": -18.9},
            "interactions": {"pct": -40.7}, "views": {"pct": -16.4}},
    "performers": {
        # statics: the typed second metric reads IMPRESSIONS (distinct from views here, to prove
        # the per-kind field selection); reels read VIEWS (distinct from impressions here).
        "static": {"top": [{"reach": 868_336, "impressions": 2_000_000, "views": 999, "editor": {"display_name": "Bárbara Kent"}},
                           {"reach": 621_885, "impressions": 1_600_000, "views": 999, "editor": None}],
                   "bottom": [{"reach": 788, "impressions": 5_000, "views": 999, "editor": None}]},
        "video": {"top": [{"reach": 1_149_428, "views": 1_700_000, "impressions": 111, "editor": {"display_name": "Bram Ford"}}],
                  "bottom": [{"reach": 200_000, "views": 250_000, "impressions": 111, "editor": None}]},
    },
}


def test_token_consistency():
    introduced = set()
    for _lit, repl in g.TOKENIZE_REPLACE:
        introduced |= set(TOKEN_RE.findall(repl))
    for _oid, text in g.TOKENIZE_POSITIONAL:
        introduced |= set(TOKEN_RE.findall(text))
    assert introduced == set(g.TOKENS), (
        f"tokenize introduces {introduced ^ set(g.TOKENS)} not matched by TOKENS")
    print("  ok: tokens introduced by tokenization == tokens filled by generate (no drift)")


def test_build_values_complete_and_clean():
    vals = g.build_token_values(DECK)
    assert set(vals.keys()) == set(g.TOKENS), set(vals.keys()) ^ set(g.TOKENS)
    assert all("{{" not in v for v in vals.values()), vals
    print("  ok: build_token_values returns every token, no nested {{ }}")


def test_generate_requests_only_target_tokens():
    reqs = g.replace_requests(g.build_token_values(DECK))
    seen = []
    for r in reqs:
        text = r["replaceAllText"]["containsText"]["text"]
        m = re.fullmatch(r"\{\{([a-z0-9_]+)\}\}", text)
        assert m and m.group(1) in g.TOKENS, f"request targets non-token text: {text!r}"
        seen.append(m.group(1))
    assert set(seen) == set(g.TOKENS) and len(seen) == len(g.TOKENS), "one request per token"
    print("  ok: generate searches ONLY {{token}} strings (static slides never matched)")


def test_static_slides_never_tokenized():
    # No tokenize entry may target a static-slide literal, and the positional objectIds are the
    # known dynamic ones (Reels-slide shoutouts + Posts bodies) — never slides 9/10.
    for lit, _repl in g.TOKENIZE_REPLACE:
        for forbidden in g.STATIC_SLIDE_LITERALS:
            assert forbidden not in lit, f"tokenize targets static literal: {lit!r}"
    assert set(oid for oid, _t in g.TOKENIZE_POSITIONAL) == {
        "g4098ae9ce22_0_184", "g4098ae9ce22_0_185",
        "g4098ae9ce22_0_138", "g4098ae9ce22_0_140"}, "unexpected positional objectIds"
    print("  ok: static slides (10-week avg / Thank you) are never tokenized")


def test_formatting():
    assert g.fmt_k(868_336) == "868K", g.fmt_k(868_336)
    assert g.fmt_k(1_149_428) == "1.1M", g.fmt_k(1_149_428)
    assert g.fmt_k(621_885) == "621K", "TRUNCATED, not rounded (the platform/manual convention)"
    assert g.fmt_k(788) == "788" and g.fmt_k(None) == "" and g.fmt_k(0) == "0"
    # Truncation is the convention the team checks against: IG shows 11,765,497 as 11.7M and
    # the manual deck wrote 1,860,698 as 1.8m (W28 audit) — rounding would overstate both.
    assert g.fmt_k(11_765_497) == "11.7M" and g.fmt_k(1_860_698) == "1.8M"
    assert g.fmt_k(1_999_999) == "1.9M", "never round up across a headline boundary"
    assert g.fmt_followers(11_700_000) == "11.7M"
    assert g.fmt_pct(-24.4) == "-24.4%" and g.fmt_pct(7.5) == "+7.5%"
    assert g.fmt_pct(0) == "0%" and g.fmt_pct(None) == ""
    assert g.fmt_range("2026-06-15", "2026-06-21") == "June 15th - 21st", g.fmt_range("2026-06-15", "2026-06-21")
    assert g.fmt_range("2026-06-29", "2026-07-05") == "June 29th - July 5th"
    assert g.fmt_short_range("2026-06-15", "2026-06-21") == "6/15-6/21"
    assert g.fmt_range(None, "2026-06-21") == ""
    print("  ok: formatting (reach K/M, followers, pct sign, week ranges)")


def test_data_to_token_mapping():
    v = g.build_token_values(DECK)
    assert v["platform"] == "INSTAGRAM", v["platform"]
    assert v["week_range"] == "June 15th - 21st"
    assert v["tw_range"] == "6/15-6/21" and v["pw_range"] == "6/8-6/14"
    assert v["followers"] == "11.7M"
    assert v["static_top1_reach"] == "868K" and v["static_top2_reach"] == "621K"
    assert v["static_bot1_reach"] == "788"
    assert v["video_top1_reach"] == "1.1M" and v["video_bot1_reach"] == "200K"
    assert v["video_top2_reach"] == "", "absent performer slot -> blank, not a stray token"
    # refinement (3): the second typed metric reads IMPRESSIONS for statics (label "impressions",
    # correct on every platform) and VIEWS for reels — NOT the other field (fixture decouples them).
    assert v["static_top1_views"] == "2.0M" and v["static_top2_views"] == "1.6M", v   # impressions, not views 999
    assert v["static_bot1_views"] == "5K"
    assert v["video_top1_views"] == "1.7M" and v["video_bot1_views"] == "250K", v     # views, not impressions 111
    assert v["video_top2_views"] == "", "absent performer slot -> blank views, not a stray token"
    # FIRST NAME only — the team's own shoutout voice, and the length the template's
    # Shoutout boxes were designed around (full names clipped the edge-hanging s5 box).
    assert v["static_top1_editor"] == "Bárbara" and v["video_top1_editor"] == "Bram"
    assert v["static_top2_editor"] == "" and v["video_top2_editor"] == "", "no editor -> blank"
    assert v["wow_reach"] == "-24.4%" and v["wow_views"] == "-18.9%" and v["wow_interactions"] == "-40.7%"
    # manual absent -> the posts blocks blank; a missing WoW figure ships as the em-dash
    # no-data blank (the slide-8 furniture reads "Followers: {{wow_followers}}" — an empty
    # value renders a trailing-colon orphan that looks broken).
    assert v["wow_followers"] == "—" and v["tw_posts_block"] == "" and v["pw_posts_block"] == ""
    print("  ok: /api/deck payload -> token values (blanks for absent slots + manual)")


def test_manual_fields_fill():
    v = g.build_token_values(DECK, {"wow_followers": "+1.2%", "posts_tw": "6/15 - Reel\nTotal: 7",
                                    "posts_pw": "6/8 - BSU"})
    assert v["wow_followers"] == "+1.2%"
    assert v["tw_posts_block"] == "6/15 - Reel\nTotal: 7" and v["pw_posts_block"] == "6/8 - BSU"
    print("  ok: manual params fill their tokens when supplied")


def test_posts_block_formatting():
    # refinement (1): ticket-side production cadence -> the master's Posts-slide voice
    prod = {"has_data": True,
            "per_day": [{"date": "2026-06-16", "types": ["Reel", "Reel"]},
                        {"date": "2026-06-17", "types": ["Carousel", "BSU"]}],
            "totals": {"bsu": 1, "carousel": 1, "reel": 2, "total": 4}, "trial_reels": 12}
    block = g.posts_block(prod)
    assert "6/16 - Reel + Reel" in block and "6/17 - Carousel + BSU" in block, block
    assert "Total: 4" in block and "1 BSU" in block and "1 Carousels" in block and "2 Reels" in block, block
    assert "( 12 Trial Reels )" in block, block
    # With slot stats the trial line carries the live-link bridging receipt; without them
    # (quiet weeks / older payloads) the bare form above stands.
    slotted = g.posts_block({**prod, "curated_slots": 8, "ticketed_slots": 7})
    assert "( 12 Trial Reels — 7/8 curated slots live-linked )" in slotted, slotted
    # no typed cadence -> empty (caller keeps the manual block; never a fabricated/half-empty block)
    assert g.posts_block({"has_data": False}) == "" and g.posts_block(None) == "" and g.posts_block({}) == ""
    print("  ok: posts_block formats ticket cadence; empty when no typed data (degrade to manual)")


def test_posts_block_postside_formatting():
    # post-side fallback: BROAD Reel-vs-in-feed split only, never BSU/Carousel, + published note
    prod = {"has_data": True,
            "per_day": [{"date": "2026-06-16", "reel": 10, "static": 1},
                        {"date": "2026-06-20", "reel": 1, "static": 0}],
            "totals": {"reel": 11, "static": 1, "total": 12}, "trial_reels": 4}
    b = g.posts_block_postside(prod)
    assert "6/16 - 10 Reels + 1 In-feed" in b and "6/20 - 1 Reel" in b, b   # singular for 1
    assert "Total: 12" in b and "11 Reels" in b and "1 In-feed" in b, b
    assert "( 4 Trial Reels )" in b and "Published posts" in b, b
    b2 = g.posts_block_postside({**prod, "curated_slots": 3, "ticketed_slots": 0})
    assert "( 4 Trial Reels — 0/3 curated slots live-linked )" in b2, b2
    assert "BSU" not in b and "Carousel" not in b, "post-side must never show BSU/Carousel"
    assert g.posts_block_postside({"has_data": False}) == "" and g.posts_block_postside(None) == ""
    print("  ok: post-side block = broad split + note; never BSU/Carousel; empty when no data")


def test_posts_block_for_ladder():
    # ticket present -> ticket-side wins (no post-side note)
    deck_ticket = {"post_counts": {"production": {
        "this_week": {"has_data": True, "per_day": [{"date": "2026-06-16", "types": ["BSU"]}],
                      "totals": {"bsu": 1, "carousel": 0, "reel": 0, "total": 1}, "trial_reels": 2},
        "this_week_postside": {"has_data": True, "per_day": [{"date": "2026-06-16", "reel": 5, "static": 1}],
                               "totals": {"reel": 5, "static": 1, "total": 6}, "trial_reels": 2}}}}
    b1 = g.posts_block_for(deck_ticket, "this_week")
    assert "1 BSU" in b1 and "Published posts" not in b1, "ticket-side wins when present"
    # ticket absent -> post-side fallback
    deck_post = {"post_counts": {"production": {
        "this_week": {"has_data": False, "per_day": [], "totals": {"bsu": 0, "carousel": 0, "reel": 0, "total": 0}, "trial_reels": 2},
        "this_week_postside": {"has_data": True, "per_day": [{"date": "2026-06-16", "reel": 5, "static": 1}],
                               "totals": {"reel": 5, "static": 1, "total": 6}, "trial_reels": 2}}}}
    b2 = g.posts_block_for(deck_post, "this_week")
    assert "Published posts" in b2 and "5 Reels" in b2, "post-side fallback when ticket absent"
    # both absent -> blank
    deck_empty = {"post_counts": {"production": {"this_week": {"has_data": False}, "this_week_postside": {"has_data": False}}}}
    assert g.posts_block_for(deck_empty, "this_week") == "", "both empty -> blank"
    print("  ok: ladder = ticket-side -> post-side fallback -> blank")




def _shoutout_ops_by_oid(reqs):
    """{objectId: [op_kind,...]} for a shoutout_requests result."""
    out = {}
    for r in reqs:
        (kind, body), = r.items()
        out.setdefault(body["objectId"], []).append(
            (kind, body.get("text")) if kind == "insertText" else (kind,))
    return out


def test_shoutout_requests_user_text_verbatim():
    """A user line lands EXACTLY as written (delete + insert on the slot's box) — including
    text with no furniture, emoji, or anything else. Never generated, never decorated."""
    values = {"static_top1_editor": "Bram Ford", "static_top2_editor": "",
              "video_top1_editor": "Bram Ford", "video_top2_editor": "Bram Ford"}
    user = {"static_top1": "Huge week Corey — 3 of the top 5 \U0001faf6"}
    ops = _shoutout_ops_by_oid(g.shoutout_requests(values, user))
    oid = dict((s, o) for s, _t, o in g.SHOUTOUT_SLOTS)["static_top1"]
    assert ops[oid][0] == ("deleteText",), ops
    assert ops[oid][1] == ("insertText", "Huge week Corey — 3 of the top 5 \U0001faf6"), ops
    # a line longer than the box's proven envelope ALSO gets a fit-size op — verbatim text,
    # provably fitting, never clipped (the Slides API cannot enable shrink-on-overflow).
    assert ops[oid][2] == ("updateTextStyle",), ops
    print("  ok: user shoutout text lands verbatim (delete + insert + fit-size, exact string)")


def test_shoutout_requests_explicit_clear_and_empty_credit():
    """'' from the user = an explicit clear (delete only). No user entry + no editor credit =
    the furniture is cleared too — 'Shoutout  \U0001faf6' around an empty name never ships."""
    values = {"static_top1_editor": "Bram Ford", "static_top2_editor": "",
              "video_top1_editor": "", "video_top2_editor": "Bram Ford"}
    ops = _shoutout_ops_by_oid(g.shoutout_requests(values, {"video_top2": ""}))
    slot_oid = dict((s, o) for s, _t, o in g.SHOUTOUT_SLOTS)
    assert ops[slot_oid["video_top2"]] == [("deleteText",)], "explicit '' -> cleared"
    assert ops[slot_oid["static_top2"]] == [("deleteText",)], "empty credit -> cleared"
    assert ops[slot_oid["video_top1"]] == [("deleteText",)], "empty credit -> cleared"
    assert slot_oid["static_top1"] not in ops, "a credited slot with no user entry is untouched"
    print("  ok: explicit '' clears; empty-credit furniture cleared; credited slots untouched")


def test_reach_line_requests_compact_one_liner():
    """The six headline boxes are rewritten to the compact one-liner — both metrics, a lone
    metric, and the CLEARED empty slot (no more 'Accounts reached:  viewers ( views)'
    furniture around an absent performer)."""
    values = {"static_top1_reach": "1.8M", "static_top1_views": "4.0M",
              "video_top1_reach": "785K", "video_top1_views": "1.0M",
              "video_top2_reach": "", "video_top2_views": "826K",
              # every other slot empty -> cleared
              }
    by_oid = {}
    for r in g.reach_line_requests(values):
        (kind, body), = r.items()
        by_oid.setdefault(body["objectId"], []).append(
            (kind, body.get("text")) if kind == "insertText" else (kind,))
    oid = {rt: o for rt, _vt, _lbl, o in g.REACH_LINE_SLOTS}
    # long lines carry a third op — the computed fit-size that guarantees a one-line fit
    # (the Slides API cannot enable shrink-on-overflow, so the guarantee is ours).
    assert by_oid[oid["static_top1_reach"]] == [
        ("deleteText",), ("insertText", "Reached 1.8M \u00b7 4.0M impressions"),
        ("updateTextStyle",)], by_oid[oid["static_top1_reach"]]
    assert by_oid[oid["video_top1_reach"]] == [
        ("deleteText",), ("insertText", "Reached 785K \u00b7 1.0M views"),
        ("updateTextStyle",)], by_oid[oid["video_top1_reach"]]
    assert by_oid[oid["video_top2_reach"]] == [
        ("deleteText",), ("insertText", "826K views")], "short lone metric -> template size"
    assert by_oid[oid["static_bot1_reach"]] == [("deleteText",)], "absent performer -> cleared"
    assert len(by_oid) == 6, "every headline box gets exactly one override"
    # the fit math itself: the 31-char static line must land far below 18pt on a 221pt box,
    # and any line at/below the master's own sample length keeps the template's 18pt.
    assert g._fit_pt("Reached 1.8M \u00b7 4.0M impressions", "g4098ae9ce22_0_148") <= 13
    assert g._fit_pt("Reached 999K \u00b7 30.9M views", "g4098ae9ce22_0_175") >= 16
    assert g._fit_pt("826K views", "g4098ae9ce22_0_177") == g.BOX_BASE_PT
    print("  ok: reach headlines rewritten compact + fit-sized; empty slots cleared")


def test_apply_text_overrides_batches_once():
    """apply_text_overrides sends ONE batchUpdate carrying shoutout + reach-line ops; fully
    credited shoutout slots contribute no ops (their token fill stands)."""
    calls = []
    class _Resp:
        status_code = 200
        def json(self):
            return {}
    class _Sess:
        def post(self, url, **k):
            calls.append(k.get("json"))
            return _Resp()
    values = {t: "Someone" for _s, t, _o in g.SHOUTOUT_SLOTS}
    out = g.apply_text_overrides(_Sess(), "PID", values, None)
    assert len(calls) == 1, "one combined batchUpdate"
    kinds = [list(r.keys())[0] for r in calls[0]["requests"]]
    # credited shoutouts keep their token fill; the two NARROW boxes (s3 #2 + the
    # edge-hanging s5 #2) get a conservative fit-size op; 6 reach boxes clear (empty values).
    assert kinds.count("deleteText") == 6 and kinds.count("insertText") == 0, kinds
    assert kinds.count("updateTextStyle") == 2 and out["ops"] == 8, (out, kinds)
    print("  ok: one combined batch; narrow-box credits fit-sized; reach lines rewritten")




def test_reach_line_benchmark_message_on_empty_top1():
    """A zero-qualifier TOP slide carries the honest under-benchmark message on its #1 line
    (fit-sized), instead of going blank; the #2 line still clears."""
    values = {}   # nothing qualified -> every reach token empty
    msgs = {"video": "No Reel reached the 800K benchmark this week — closest: 785K reached (1.0M views)"}
    by_oid = {}
    for r in g.reach_line_requests(values, msgs):
        (kind, body), = r.items()
        by_oid.setdefault(body["objectId"], []).append(
            (kind, body.get("text")) if kind == "insertText" else (kind,))
    oid = {rt: o for rt, _vt, _lbl, o in g.REACH_LINE_SLOTS}
    v1 = by_oid[oid["video_top1_reach"]]
    assert v1[0] == ("deleteText",) and v1[1][0] == "insertText", v1
    assert v1[1][1].startswith("No Reel reached the 800K benchmark"), v1
    assert v1[2] == ("updateTextStyle",), "the long message must be fit-sized"
    assert by_oid[oid["video_top2_reach"]] == [("deleteText",)], "empty #2 still clears"
    assert by_oid[oid["static_top1_reach"]] == [("deleteText",)], "no message -> cleared"
    print("  ok: under-benchmark message lands on the #1 line, fit-sized; others clear")


def test_reach_line_absence_message_on_empty_bot1():
    """The *_bot1_reach twin of the top-slide mechanism (team decision 2026-08-03): an empty
    BOTTOM slide carries its bottom_absence message on the bot1 line (fit-sized), instead of
    rendering title-over-nothing — the 2026-W31 silent vanish. Coexists with the top-slide
    under-benchmark message in the same request batch; a bottom WITH a performer is
    untouched by absence_msgs."""
    values = {"video_bot1_reach": "371K", "video_bot1_views": "505K"}   # reels bottom EXISTS
    msgs = {"static": "No in-feed post reached the 1M benchmark this week — closest: 940K reached"}
    absence = {"static": "All 4 in-feed posts cleared the 1M accounts-reached bar this week "
                         "— no bottom performer to show.",
               "video": None}   # a populated bottom never gets an absence line
    by_oid = {}
    for r in g.reach_line_requests(values, msgs, absence):
        (kind, body), = r.items()
        by_oid.setdefault(body["objectId"], []).append(
            (kind, body.get("text")) if kind == "insertText" else (kind,))
    oid = {rt: o for rt, _vt, _lbl, o in g.REACH_LINE_SLOTS}
    # the empty static bot1 line carries the absence message, fit-sized (it's long)
    sb = by_oid[oid["static_bot1_reach"]]
    assert sb[0] == ("deleteText",) and sb[1][0] == "insertText", sb
    assert sb[1][1].startswith("All 4 in-feed posts cleared the 1M"), sb
    assert sb[2] == ("updateTextStyle",), "the absence message must be fit-sized"
    # the top-slide mechanism still works in the same batch
    st = by_oid[oid["static_top1_reach"]]
    assert st[1][0] == "insertText" and st[1][1].startswith("No in-feed post reached"), st
    # the POPULATED video bottom renders its compact line — absence never overwrites data
    vb = by_oid[oid["video_bot1_reach"]]
    assert vb[1] == ("insertText", "Reached 371K · 505K views"), vb
    print("  ok: absence message lands on the empty bot1 line; populated bottoms untouched")


def test_reach_line_requests_unchanged_without_absence_msgs():
    """Byte-shape regression pin for every OTHER platform: calling reach_line_requests the
    way pre-threshold code did (no absence_msgs) must clear empty bot1 lines EXACTLY as
    before — deleteText only, no inserted text. This is the non-interference contract for
    YouTube/LinkedIn/Facebook-generic renders."""
    for call in (lambda v: g.reach_line_requests(v),
                 lambda v: g.reach_line_requests(v, {}),
                 lambda v: g.reach_line_requests(v, {}, {})):
        by_oid = {}
        for r in call({}):
            (kind, body), = r.items()
            by_oid.setdefault(body["objectId"], []).append(kind)
        oid = {rt: o for rt, _vt, _lbl, o in g.REACH_LINE_SLOTS}
        assert by_oid[oid["static_bot1_reach"]] == ["deleteText"], by_oid
        assert by_oid[oid["video_bot1_reach"]] == ["deleteText"], by_oid
    print("  ok: no absence_msgs -> empty bot1 lines clear exactly as before (deleteText only)")


def main() -> int:
    tests = [
        test_token_consistency,
        test_build_values_complete_and_clean,
        test_generate_requests_only_target_tokens,
        test_static_slides_never_tokenized,
        test_formatting,
        test_data_to_token_mapping,
        test_manual_fields_fill,
        test_posts_block_formatting,
        test_posts_block_postside_formatting,
        test_posts_block_for_ladder,
        test_shoutout_requests_user_text_verbatim,
        test_shoutout_requests_explicit_clear_and_empty_credit,
        test_reach_line_requests_compact_one_liner,
        test_apply_text_overrides_batches_once,
        test_reach_line_benchmark_message_on_empty_top1,
        test_reach_line_absence_message_on_empty_bot1,
        test_reach_line_requests_unchanged_without_absence_msgs,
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
    print("\n" + "=" * 52)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
