"""Tests for web/deck_threads_x.py — the Threads + X weekly deck data layer.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_deck_threads_x.py

Synthetic DB via ATTRIBUTION_DB_PATH. These are the ADVERSARIAL cases — the ones real data
cannot supply, or supplies only by luck (hosted W21..W30 has no duplicate in any top-5, no
NULL-impressions post in W30, and no empty week at all):

  1. WEEK EDGES under ET: a post at 22:00 ET Saturday belongs to the week that is ENDING,
     though its UTC date is already the next week — and one at 20:00 ET Sunday-before does
     not leak in
  2. REPLY / RETWEET LEAKAGE: a TWITTER_REPLY and a RETWEET_COMMENT with huge impressions
     must not enter the X top-N, must not be counted, and the exclusion must be STATED
     with a count
  3. THREADS MUST NOT BORROW X'S DISCLAIMER: the Threads exclusion note says nothing was
     excluded
  4. HANDLE PREDICATE: a non-flagship handle's viral post cannot leak into a flagship
     top-N — tested for an alt handle, for a MAIN-but-not-flagship handle (FounderHQ Video
     Experience), and for the SECOND flagship-set Threads account (@founderprime)
  5. NULL IMPRESSIONS NEVER RANK: a post with no impressions is not sorted as 0, is not in
     the top-N, and is reported as awaiting metrics
  6. EMPTY WEEK: an honest empty state, never a fabricated entry or a post borrowed from
     another week/platform
  7. CENSOR-VARIANT DUPLICATES inside one top-N are DISCLOSED, both copies shown, higher
     impressions keeps its rank — and the guard is inert when the lines merely rhyme
  8. THE GUARD CANNOT OVER-FIRE: pinned against the measured corpus — the highest-scoring
     genuinely-DIFFERENT pair in 10 weeks x 2 platforms (0.587) must not fire, and the
     threshold must clear it with margin
  9. LINK-ONLY CAPTIONS are never compared (two bare t.co links are not duplicates)
 10. SCOPE VALIDATION: a flagship handle outside the established predicates is refused
 11. 0 IS REAL FOR `posts`, ABSENT FOR SUMS — in the trend table and the overview
 12. TOKENS: every SLIDE_SPEC token is filled by assemble(), and no token renders "None"
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="deck_tx_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import api  # noqa: E402
from web import deck  # noqa: E402
from web import deck_threads_x as tx  # noqa: E402

WEEK = "2026-W30"                 # Sun 2026-07-19 .. Sat 2026-07-25
S, E = deck._week_bounds(WEEK)
X_FLAG = "Founder Prime"        # tx.FLAGSHIP_HANDLE['x'], real casing
TH_FLAG = "founderhq"               # tx.FLAGSHIP_HANDLE['threads']

_fails: list[str] = []


def check(cond, msg):
    if cond:
        print(f"  ok   {msg}")
    else:
        print(f"  FAIL {msg}")
        _fails.append(msg)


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


def add(conn, pid, *, platform, handle, published, impressions=None, engagements=None,
        caption=None, post_format=None, metrics=True):
    """One Threads/X post + (optionally) its metric snapshot, shaped like the real rows."""
    post_format = post_format or ("THREADS_POST" if platform == "threads" else "TWEET")
    cid = f"sprout:{pid}"
    conn.execute(
        "INSERT INTO content(content_id, title, pipeline, origin) VALUES(?,?, 'alt', 'sprout')",
        (cid, caption),
    )
    conn.execute(
        "INSERT INTO posts(post_id, content_id, platform, handle, handle_type, post_format, "
        "permalink, native_post_id, source, published_at) VALUES(?,?,?,?, 'alt', ?,?,?, "
        "'sprout', ?)",
        (pid, cid, platform, handle, post_format, f"https://example.test/{pid}", pid, published),
    )
    if metrics:
        conn.execute(
            "INSERT INTO post_metrics(post_id, captured_at, source_system, impressions, "
            "engagements) VALUES(?, '2026-07-26T00:00:00+00:00', 'sprout', ?, ?)",
            (pid, impressions, engagements),
        )
    conn.commit()


# --------------------------------------------------------------------------- #
print("\n== 1. week edges under ET ==")
reset_db()
c = conn_()
# 2026-07-26T02:00Z == Sat 2026-07-25 22:00 ET -> belongs to W30, the week that is ending.
add(c, "x:t:edge_in", platform="x", handle=X_FLAG, published="2026-07-26T02:00:00Z",
    impressions=999, caption="saturday 22:00 ET, inside W30")
# 2026-07-19T02:00Z == Sat 2026-07-18 22:00 ET -> the PRIOR week, must not leak in.
add(c, "x:t:edge_out", platform="x", handle=X_FLAG, published="2026-07-19T02:00:00Z",
    impressions=888, caption="saturday 22:00 ET, W29 — must not appear")
# 2026-07-20T01:00Z == Sun 2026-07-19 21:00 ET -> first day of W30, inside.
add(c, "x:t:edge_open", platform="x", handle=X_FLAG, published="2026-07-20T01:00:00Z",
    impressions=777, caption="sunday 21:00 ET, opens W30")
top = tx.top_posts(c, api, deck, "x", S, E)
ids = [i["post_id"] for i in top["items"]]
check("x:t:edge_in" in ids, "22:00 ET Saturday post belongs to the week that is ending")
check("x:t:edge_out" not in ids, "22:00 ET Saturday of the PRIOR week does not leak in")
check("x:t:edge_open" in ids, "21:00 ET Sunday opens the week")
check(tx.overview(c, api, deck, "x", S, E)["published"] == 2,
      "week-edge posts counted once, in the right week")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 2. reply / retweet leakage into the X top-N ==")
reset_db()
c = conn_()
add(c, "x:t:real", platform="x", handle=X_FLAG, published="2026-07-22T12:00:00Z",
    impressions=100, caption="a real tweet")
add(c, "x:t:reply", platform="x", handle=X_FLAG, published="2026-07-22T13:00:00Z",
    impressions=9_000_000, caption="a reply that would top the slide",
    post_format="TWITTER_REPLY")
add(c, "x:t:rt", platform="x", handle=X_FLAG, published="2026-07-22T14:00:00Z",
    impressions=8_000_000, caption="a quote-retweet that would top the slide",
    post_format="RETWEET_COMMENT")
top = tx.top_posts(c, api, deck, "x", S, E)
ids = [i["post_id"] for i in top["items"]]
check(ids == ["x:t:real"], "TWITTER_REPLY and RETWEET_COMMENT never enter the X top-N")
check(tx.overview(c, api, deck, "x", S, E)["impressions"] == 100,
      "excluded formats are not summed into the week either")
check(top["excluded_replies"] == 2, "the exclusion carries the week's count (2)")
check("excluded" in top["exclusion_note"] and "2 X post(s)" in top["exclusion_note"],
      "the X exclusion is STATED on the slide, with its count, not silent")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 3. Threads must not borrow X's disclaimer ==")
note = tx.exclusion_note("threads")
check("Nothing is excluded" in note, "Threads states that nothing was excluded")
check("repl" not in note.lower().replace("reply or repost type", ""),
      "Threads note does not claim a reply exclusion it did not make")

# --------------------------------------------------------------------------- #
print("\n== 4. the handle predicate ==")
reset_db()
c = conn_()
add(c, "x:t:flag", platform="x", handle=X_FLAG, published="2026-07-22T12:00:00Z",
    impressions=100, caption="the flagship post")
add(c, "x:t:alt", platform="x", handle="Team FounderHQ", published="2026-07-22T13:00:00Z",
    impressions=5_000_000, caption="an alt account going viral")
add(c, "x:t:fvve", platform="x", handle="FounderHQ Video Experience",
    published="2026-07-22T14:00:00Z", impressions=4_000_000,
    caption="MAIN_HANDLES but NOT flagship — must not leak")
add(c, "th:flag", platform="threads", handle=TH_FLAG, published="2026-07-22T12:00:00Z",
    impressions=100, caption="the flagship threads post")
add(c, "th:second", platform="threads", handle="founderprime",
    published="2026-07-22T13:00:00Z", impressions=3_000_000,
    caption="the SECOND flagship-set account — excluded by the 2026-07-27 scope decision")
xt = tx.top_posts(c, api, deck, "x", S, E)
tt = tx.top_posts(c, api, deck, "threads", S, E)
check([i["post_id"] for i in xt["items"]] == ["x:t:flag"],
      "an alt handle's viral post cannot enter the flagship X top-N")
check("x:t:fvve" not in [i["post_id"] for i in xt["items"]],
      "a MAIN-but-not-flagship handle cannot enter the flagship X top-N")
check([i["post_id"] for i in tt["items"]] == ["th:flag"],
      "the second flagship-set Threads account cannot enter the top-N")
check(tt["scope"]["posts_excluded_other_handles"] == 1,
      "the scope note counts what the handle choice excluded (1)")
check("not included" in tt["scope"]["note"] and "@founderhq" in tt["scope"]["note"],
      "the scope is STATED, naming the account and the exclusion")
check(tx.overview(c, api, deck, "threads", S, E)["impressions"] == 100,
      "the second account's impressions are not summed into the week")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 5. a NULL-impressions post never enters a ranking ==")
reset_db()
c = conn_()
add(c, "th:has", platform="threads", handle=TH_FLAG, published="2026-07-22T12:00:00Z",
    impressions=50, caption="has impressions")
add(c, "th:null", platform="threads", handle=TH_FLAG, published="2026-07-22T13:00:00Z",
    impressions=None, engagements=9_999_999, caption="NULL impressions, huge engagements")
add(c, "th:nosnap", platform="threads", handle=TH_FLAG, published="2026-07-22T14:00:00Z",
    caption="no metrics row at all", metrics=False)
top = tx.top_posts(c, api, deck, "threads", S, E)
ids = [i["post_id"] for i in top["items"]]
check(ids == ["th:has"], "a NULL-impressions post is not ranked, not even last")
check(top["unranked_absent"] == 1, "it is counted as unranked_absent")
check(top["absent_note"] and "awaiting" in top["absent_note"],
      "the absent post is NAMED, not silently dropped")
check(all(i["impressions"] is not None for i in top["items"]),
      "no ranked item carries a fabricated impressions value")
check(top["reconciles"], "rankable + absent + zero-valued accounts for the whole cohort")
ov = tx.overview(c, api, deck, "threads", S, E)
check(ov["published"] == 3 and ov["posts_with_metrics"] == 2,
      "published counts all 3; the sums cover the 2 with a snapshot")
check(ov["partial_coverage"] and "no metrics snapshot yet" in ov["coverage_note"],
      "the coverage gap is stated rather than implied away")
check(ov["denominators"]["impressions_posts"] == 1,
      "the impressions denominator counts only posts that actually reported impressions")
# A REPORTED zero is a THIRD state: not rankable, but not "awaiting metrics" either.
# Added last so it cannot disturb the counts asserted above.
add(c, "th:zero", platform="threads", handle=TH_FLAG, published="2026-07-22T15:00:00Z",
    impressions=0, caption="Sprout reported zero impressions")
top0 = tx.top_posts(c, api, deck, "threads", S, E)
check("th:zero" not in [i["post_id"] for i in top0["items"]],
      "a reported-0 post cannot head a Top slide")
check(top0["zero_valued"] == 1 and top0["unranked_absent"] == 1,
      "a reported 0 and an absent value are counted as DIFFERENT states")
check(top0["reconciles"], "the three buckets still account for the whole cohort")
check("reported 0 impressions" in (top0["absent_note"] or ""),
      "the reported-0 post is named on the slide, not silently swallowed")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 6. an empty week is an honest empty state ==")
reset_db()
c = conn_()
add(c, "th:other", platform="threads", handle=TH_FLAG, published="2026-07-12T12:00:00Z",
    impressions=500, caption="a post from W29 — must not be borrowed")
add(c, "x:t:other", platform="x", handle=X_FLAG, published="2026-07-22T12:00:00Z",
    impressions=500, caption="an X post — must not be borrowed by the Threads slide")
top = tx.top_posts(c, api, deck, "threads", S, E)
check(top["empty"] and top["items"] == [], "an empty week renders no items")
check(top["empty_note"] == "No Threads posts published this week.",
      "the empty state is a sentence, not a blank panel")
check(tx.overview(c, api, deck, "threads", S, E)["published"] == 0,
      "an empty week counts 0 published — 0 is real here")
check(tx.overview(c, api, deck, "threads", S, E)["coverage_note"] is None,
      "an empty week does not manufacture a coverage warning")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 7. censor-variant duplicates inside one top-N ==")
reset_db()
c = conn_()
add(c, "th:d1", platform="threads", handle=TH_FLAG, published="2026-07-20T12:00:00Z",
    impressions=900, caption="You've got so much fucking time. I worked at a liquor store.")
add(c, "th:d2", platform="threads", handle=TH_FLAG, published="2026-07-22T12:00:00Z",
    impressions=800, caption="You've got so much f*cking time. I worked at a liquor store.")
add(c, "th:d3", platform="threads", handle=TH_FLAG, published="2026-07-23T12:00:00Z",
    impressions=700, caption="Patience is what gets you to where you want to go")
top = tx.top_posts(c, api, deck, "threads", S, E)
ids = [i["post_id"] for i in top["items"]]
check(ids == ["th:d1", "th:d2", "th:d3"],
      "BOTH copies are shown — the duplicate is disclosed, never dropped")
check(top["items"][0]["variant_of_rank"] is None,
      "the higher-impressions copy keeps its rank, unmarked")
check(top["items"][1]["variant_of_rank"] == 1,
      "the lower-impressions copy is marked as a variant OF the higher one")
check(top["items"][2]["variant_of_rank"] is None,
      "an unrelated line is not marked")
check(top["variants"]["fired"] and top["variants"]["pairs"][0]["rule"] == "censor_variant",
      "the censoring difference is recognised as the same line")
check(top["items"][1]["impressions"] == 800 and top["items"][0]["impressions"] == 900,
      "both figures remain visible")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 8. the guard cannot over-fire (pinned on measured data) ==")
# The highest-scoring pair in the whole measured corpus that is genuinely a DIFFERENT line
# (docs/deck-threads-x-2026-07-27/recon.md §6): hosted top-10, 10 weeks, both platforms.
A = "If you're 40, you're a baby."
B = "If you're 30, you got your whole life ahead of you."
r = tx.similarity(A, B)
check(abs(r - tx._HIGHEST_MEASURED_NON_DUPLICATE) < 0.01,
      f"the pinned worst-case pair still scores {r:.3f} (recorded {tx._HIGHEST_MEASURED_NON_DUPLICATE})")
check(r < tx.FUZZY_THRESHOLD,
      "the highest-scoring genuinely-different pair does NOT fire the guard")
check(tx.FUZZY_THRESHOLD - tx._HIGHEST_MEASURED_NON_DUPLICATE > 0.25,
      "the threshold clears the measured worst case with >0.25 of margin")
check(not tx.censor_equal(A, B), "censor equality does not merge two different lines")
# Near misses a naive matcher would collapse.
for a, b in [("At 30, you're not finished.", "At 30, you're not supposed to be finished yet."),
             ("Time is your asset.", "Time is your enemy."),
             ("Starting at zero is the most fun part.", "Starting at zero is the hardest part.")]:
    check(not tx.censor_equal(a, b) and tx.similarity(a, b) < tx.FUZZY_THRESHOLD,
          f"distinct lines stay distinct: {a[:34]!r} vs {b[:34]!r}")
# …and the ones it must catch.
check(tx.censor_equal("Stop f**king around", "Stop fucking around"),
      "masked characters are wildcards, not deletions ('f*ck' != 'fck')")
check(tx.censor_equal("f*ck it", "fuck it"), "single-mask censoring is caught")
check(tx.similarity("Nothing good in life pays off immediately.",
                    "Nothing good in life pays off immediately") >= tx.FUZZY_THRESHOLD,
      "a trailing-punctuation-only difference is caught as near-identical")

# --------------------------------------------------------------------------- #
print("\n== 9. link-only captions are never compared ==")
check(not tx.comparable("https://t.co/QGlkcxla5r"),
      "a bare link caption is not comparable")
check(not tx.comparable("   "), "a whitespace caption is not comparable")
check(tx.comparable("real words"), "a real caption is comparable")
items = [{"caption": "https://t.co/AAAA", "impressions": 10, "variant_of_rank": None},
         {"caption": "https://t.co/BBBB", "impressions": 9, "variant_of_rank": None}]
res = tx.variant_scan(items)
check(not res["fired"] and items[1]["variant_of_rank"] is None,
      "two unrelated bare links are NOT reported as duplicates of each other")
# …and a link-only caption cannot be marked a variant of a real one either.
mixed = [{"caption": "a real line", "impressions": 10, "variant_of_rank": None},
         {"caption": "https://t.co/CCCC", "impressions": 9, "variant_of_rank": None}]
check(not tx.variant_scan(mixed)["fired"],
      "a link-only caption is never matched against a real caption")

# --------------------------------------------------------------------------- #
print("\n== 10. scope validation refuses a handle outside the predicate ==")
tx.validate_scope(api)          # the shipped config must pass
print("  ok   the shipped FLAGSHIP_HANDLE config validates")
_orig = dict(tx.FLAGSHIP_HANDLE)
try:
    tx.FLAGSHIP_HANDLE["x"] = "some other account"
    try:
        tx.validate_scope(api)
        check(False, "a handle outside FOUNDER_MAIN_HANDLES is refused")
    except ValueError as exc:
        check("FOUNDER_MAIN_HANDLES" in str(exc),
              "a handle outside FOUNDER_MAIN_HANDLES is refused, by name")
finally:
    tx.FLAGSHIP_HANDLE.clear()
    tx.FLAGSHIP_HANDLE.update(_orig)

# --------------------------------------------------------------------------- #
print("\n== 11. 0 is real for `posts`, absent for sums ==")
reset_db()
c = conn_()
add(c, "th:one", platform="threads", handle=TH_FLAG, published="2026-07-22T12:00:00Z",
    impressions=1234, engagements=5, caption="the only post in the corpus")
add(c, "x:t:one", platform="x", handle=X_FLAG, published="2026-07-22T12:00:00Z",
    impressions=99, engagements=1, caption="x needs a row so assemble() has both platforms")
tr = tx.post_level_trend(c, api, deck, "threads", WEEK)
empty_rows = [r for r in tr["rows"] if not r["is_current"]]
check(all(r["posts"] == 0 for r in empty_rows), "a week with no posts reports posts = 0")
check(all(r["impressions"] is None for r in empty_rows),
      "a week with no posts reports impressions ABSENT, never 0")
check(tr["current"]["impressions"] == 1234, "the selected week carries its real sum")
check(tr["gaps"]["impressions"] == len(empty_rows),
      "absent weeks are counted as gaps, not averaged as zeros")
check(tr["average"]["impressions"] is None,
      "an average over no data is absent, not 0")
check("Post-level sums" in tr["basis_note"], "the trend names its grain")

# --------------------------------------------------------------------------- #
print("\n== 12. every spec token is filled, and nothing renders 'None' ==")
res = tx.assemble(c, api, deck, WEEK)
t = res["tokens"]
spec_tokens = {r["token"] for r in tx.token_spec()}
missing = sorted(spec_tokens - set(t))
check(not missing, f"every SLIDE_SPEC token is produced by assemble() (missing: {missing[:6]})")
extra = sorted(set(t) - spec_tokens)
check(not extra, f"assemble() produces no token the spec does not declare (extra: {extra[:6]})")
check(all(isinstance(v, str) for v in t.values()), "every token value is a string")
check(not [k for k, v in t.items() if v.strip() in ("None", "null")],
      "no token renders the literal 'None'")
check("{" not in "".join(t.values()), "no unexpanded template placeholder leaks into a token")
for req in ("tx_coverage", "tx_views_caveat", "x_rank_basis", "th_rank_basis",
            "x_exclusion", "th_exclusion", "x_scope", "th_scope",
            "x_trend_basis", "th_trend_basis"):
    check(bool(t[req].strip()), f"REQUIRED token {req} is never empty")
check("Substack is not included" in t["tx_coverage"],
      "the coverage statement names what the deck does NOT cover")
check("impressions" in t["tx_views_caveat"].lower() and "views" in t["tx_views_caveat"].lower(),
      "the views caveat explains the rename rather than silently relabelling")
check(t["th_trend_w11_posts"] == "1", "the selected week is the last trend row")
check(t["th_trend_w1_impressions"] == tx.EM,
      "an absent weekly sum renders an em dash, not 0")
check(t["th_trend_w1_posts"] == "0", "an absent weekly POST COUNT renders 0, which is real")
check(res["week"] == WEEK and res["week_start"] == S, "the assembled week is the one asked for")
c.close()

# --------------------------------------------------------------------------- #
print(f"\n{'=' * 60}")
if _fails:
    print(f"FAILED {len(_fails)} check(s):")
    for f in _fails:
        print(f"  - {f}")
    raise SystemExit(1)
print("all checks passed")
