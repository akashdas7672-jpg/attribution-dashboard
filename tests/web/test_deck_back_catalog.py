"""Tests for web/deck_back_catalog.py — the derived back-catalogue figure.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_deck_back_catalog.py

Synthetic DB via ATTRIBUTION_DB_PATH. These are the ADVERSARIAL cases — the states hosted
data cannot supply on demand, plus the ones it supplies only by luck today and might not
tomorrow:

  1. THE ARITHMETIC: a post published before the week contributes exactly its (close - open)
     delta, and a post published DURING the week contributes its closing snapshot to the
     other column — never to the back catalogue
  2. AN UNPAIRED PRIOR POST IS EXCLUDED, NEVER OPENED AT ZERO. This is the single most
     dangerous failure available: opening a post at 0 books its whole lifetime as this
     week's earnings, which would inflate the figure by orders of magnitude
  3. A PLATFORM WITH NO ACCOUNT-LEVEL SERIES still computes. The whole point of this
     construction is that it needs none — a regression to the account-minus-post derivation
     would break this
  4. NO CAPTURES AT ALL -> absence with a named reason, never 0 and never a blank
  5. A BOUNDARY GAP BEYOND TOLERANCE -> absence naming which boundary
  6. TOO SHORT A SPAN -> absence, even though both boundaries exist within tolerance
  7. COVERAGE BELOW THE FLOOR -> absence naming the coverage, never a thin number
  8. A DOWNWARD REVISION IS NOT CLAMPED: it subtracts, and it is disclosed
  9. REPLIES / QUOTE-RTs ARE EXCLUDED from the X back catalogue, matching the rest of the deck
 10. ET WEEK EDGES decide "before this week", not the UTC date prefix
 11. THE ABSENT FORM IS NEVER "0", "" OR "None" — checked on every absence path
 12. TOKENS: every SLIDE_SPEC token is filled by assemble(), and the contract holds both ways
 13. computable_weeks() AGREES WITH back_catalogue(): it must never claim a week is
     computable that then renders an absence
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="deck_bc_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import api  # noqa: E402
from web import deck  # noqa: E402
from web import deck_back_catalog as bc  # noqa: E402

WEEK = "2026-W30"                 # Sun 2026-07-19 .. Sat 2026-07-25
S, E = deck._week_bounds(WEEK)
X_FLAG = "Founder Prime"
TH_FLAG = "founderhq"
LI_FLAG = "Founder Prime"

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


def add(conn, pid, *, platform, handle, published, post_format=None, snaps=()):
    """One post plus a snapshot per (day, impressions) pair in `snaps`."""
    post_format = post_format or {"threads": "THREADS_POST", "x": "TWEET",
                                  "linkedin": "LINKEDIN_POST"}[platform]
    cid = f"sprout:{pid}"
    conn.execute(
        "INSERT INTO content(content_id, title, pipeline, origin) VALUES(?,?, 'alt', 'sprout')",
        (cid, pid),
    )
    conn.execute(
        "INSERT INTO posts(post_id, content_id, platform, handle, handle_type, post_format, "
        "permalink, native_post_id, source, published_at) VALUES(?,?,?,?, 'alt', ?,?,?, "
        "'sprout', ?)",
        (pid, cid, platform, handle, post_format, f"https://example.test/{pid}", pid, published),
    )
    for day, imp in snaps:
        conn.execute(
            "INSERT INTO post_metrics(post_id, captured_at, source_system, impressions) "
            "VALUES(?, ?, 'sprout', ?)", (pid, f"{day}T12:00:00+00:00", imp))
    conn.commit()


OPEN, CLOSE = "2026-07-19", "2026-07-25"


def run(c, platform):
    return bc.back_catalogue(c, api, deck, platform, S, E)


# --------------------------------------------------------------------------- #
print("\n== 1. the arithmetic: prior delta vs this-week closing snapshot ==")
reset_db()
c = conn_()
add(c, "th:prior", platform="threads", handle=TH_FLAG, published="2026-06-01T12:00:00Z",
    snaps=[(OPEN, 1000), (CLOSE, 1750)])                 # +750 to the back catalogue
add(c, "th:during", platform="threads", handle=TH_FLAG, published="2026-07-21T12:00:00Z",
    snaps=[(CLOSE, 5000)])                               # 5000 to THIS WEEK, not back cat
r = run(c, "threads")
check(r["computable"], "computable when both boundaries and coverage are present")
check(r["earned"] == 750, f"back catalogue is the delta, not the stock (got {r['earned']})")
check(r["week_earned"] == 5000,
      f"this-week posts contribute their closing snapshot (got {r['week_earned']})")
check(r["prior_posts"] == 1 and r["paired"] == 1, "prior population counted once")
check(r["span_days"] == 6, f"span is measured in days (got {r['span_days']})")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 2. an unpaired prior post is EXCLUDED, never opened at zero ==")
reset_db()
c = conn_()
# Nine paired posts (+100 each) so coverage clears the 70% floor and this case tests ONLY
# the exclusion rule — not the floor, which case 7 covers.
for i in range(9):
    add(c, f"th:paired{i}", platform="threads", handle=TH_FLAG,
        published="2026-06-01T12:00:00Z", snaps=[(OPEN, 100), (CLOSE, 200)])
# A huge lifetime total, but NO opening snapshot. Opening it at 0 would book 9,000,000.
add(c, "th:noopen", platform="threads", handle=TH_FLAG, published="2026-06-02T12:00:00Z",
    snaps=[(CLOSE, 9_000_000)])
r = run(c, "threads")
check(r["computable"], "computable at 90% coverage, so the exclusion rule is what is tested")
check(r["earned"] == 900,
      f"a prior post with no OPENING snapshot contributes nothing (got {r['earned']})")
check(r["paired"] == 9 and r["prior_posts"] == 10,
      "the unpaired post is still counted in the denominator, so coverage tells the truth")
check(abs(r["coverage"] - 0.9) < 1e-9, f"coverage is 9/10 (got {r['coverage']})")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 3. a platform with NO account-level series still computes ==")
reset_db()
c = conn_()
# profile_metrics is left completely empty: LinkedIn and Threads genuinely have zero
# account-level impressions rows on hosted, and this figure must not depend on them.
for i in range(10):
    add(c, f"li:p{i}", platform="linkedin", handle=LI_FLAG, published="2026-06-01T12:00:00Z",
        snaps=[(OPEN, 100), (CLOSE, 150)])
r = run(c, "linkedin")
check(c.execute("SELECT COUNT(*) FROM profile_metrics").fetchone()[0] == 0,
      "no account-level rows exist at all in this fixture")
check(r["computable"] and r["earned"] == 500,
      f"LinkedIn computes with zero account-level series (got {r['earned']})")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 3b. profile_metrics is NEVER read — the rejected derivation cannot creep back ==")
reset_db()
c = conn_()
for i in range(10):
    add(c, f"x:p{i}", platform="x", handle=X_FLAG, published="2026-06-01T12:00:00Z",
        snaps=[(OPEN, 100), (CLOSE, 160)])
# X is the ONE platform with a real account-level impressions series on hosted, so it is the
# one where a future "just subtract the account total" change would look plausible and would
# even run. Record every statement and prove the table is never touched: that derivation was
# measured wrong (stock minus flow, negative in 2 of 11 weeks, up to 942% reply
# contamination) and this is the regression guard for it.
seen: list = []
c.set_trace_callback(seen.append)          # sqlite3's own statement trace; execute() is read-only
r = bc.back_catalogue(c, api, deck, "x", S, E)
c.set_trace_callback(None)
check(r["earned"] == 600, f"the figure computes (got {r['earned']})")
check(seen, f"statements were recorded ({len(seen)})")
check(not any("profile_metrics" in s for s in seen),
      "no statement touches profile_metrics")
check(any("post_metrics" in s for s in seen), "…while post_metrics IS read (the real source)")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 4. no captures at all -> named absence, never 0 ==")
reset_db()
c = conn_()
add(c, "th:nometrics", platform="threads", handle=TH_FLAG,
    published="2026-06-01T12:00:00Z", snaps=[])
r = run(c, "threads")
check(not r["computable"], "not computable with no captures")
check(r["earned"] is None, "earned is None, NOT 0")
check(r["absent_reason"] and "captures" in r["absent_reason"].lower(),
      f"absence names the cause: {r['absent_reason']!r}")
check(bc.detail_words(r) == r["absent_reason"], "the slide renders the reason, not a blank")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 5. a boundary gap beyond tolerance -> absence naming the boundary ==")
reset_db()
c = conn_()
# Opening capture 2026-07-10 is 9 days before the week start: far outside the 3-day window.
add(c, "th:gap", platform="threads", handle=TH_FLAG, published="2026-06-01T12:00:00Z",
    snaps=[("2026-07-10", 100), (CLOSE, 900)])
r = run(c, "threads")
check(not r["computable"], "not computable when the opening boundary is too far away")
check(r["earned"] is None, "earned is None, NOT the 800 the raw delta would give")
check("opening" in (r["absent_reason"] or ""), f"names WHICH boundary: {r['absent_reason']!r}")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 6. too short a span -> absence, though both boundaries are in tolerance ==")
reset_db()
c = conn_()
# Both within 3 days of their edges (07-19 exact, 07-22 is 3 before 07-25) but only 3 days
# of the week are measurable — a figure that would sit beside 6-day weeks in the same table.
add(c, "th:short", platform="threads", handle=TH_FLAG, published="2026-06-01T12:00:00Z",
    snaps=[("2026-07-19", 100), ("2026-07-22", 400)])
r = run(c, "threads")
check(not r["computable"], "not computable when the measurable span is under the minimum")
check(r["earned"] is None, "earned is None, NOT 300")
check("span" in (r["absent_reason"] or "").lower(),
      f"absence names the span: {r['absent_reason']!r}")
check(bc.MIN_SPAN_DAYS == 4, "the span floor is the documented 4 days")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 7. coverage below the floor -> absence, never a thin number ==")
reset_db()
c = conn_()
add(c, "th:has", platform="threads", handle=TH_FLAG, published="2026-06-01T12:00:00Z",
    snaps=[(OPEN, 100), (CLOSE, 200)])
for i in range(9):                                        # 1 of 10 paired = 10%
    add(c, f"th:bare{i}", platform="threads", handle=TH_FLAG,
        published="2026-06-02T12:00:00Z", snaps=[(CLOSE, 50)])
r = run(c, "threads")
check(not r["computable"], "not computable at 10% pairing coverage")
check(r["earned"] is None, "earned is None, NOT the 100 the paired post would give")
check("%" in (r["absent_reason"] or ""), f"absence states the coverage: {r['absent_reason']!r}")
check(r["coverage"] is not None and r["coverage"] < bc.MIN_PAIRING_COVERAGE,
      "the measured coverage still travels, so the doc/UI can show how far short it fell")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 8. a downward revision subtracts and is disclosed, never clamped ==")
reset_db()
c = conn_()
add(c, "th:up", platform="threads", handle=TH_FLAG, published="2026-06-01T12:00:00Z",
    snaps=[(OPEN, 1000), (CLOSE, 1500)])                  # +500
add(c, "th:down", platform="threads", handle=TH_FLAG, published="2026-06-02T12:00:00Z",
    snaps=[(OPEN, 900), (CLOSE, 700)])                    # -200, a real platform revision
r = run(c, "threads")
check(r["earned"] == 300, f"the revision subtracts (500-200=300, got {r['earned']})")
check(r["revised_down"] == 1 and r["revised_amt"] == 200, "the revision is counted and sized")
check("revised DOWN" in bc.detail_words(r), "the revision is disclosed on the slide")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 9. replies / quote-RTs are excluded from the X back catalogue ==")
reset_db()
c = conn_()
add(c, "x:real", platform="x", handle=X_FLAG, published="2026-06-01T12:00:00Z",
    snaps=[(OPEN, 1000), (CLOSE, 1400)])                  # +400
add(c, "x:reply", platform="x", handle=X_FLAG, published="2026-06-01T12:00:00Z",
    post_format="TWITTER_REPLY", snaps=[(OPEN, 10), (CLOSE, 5_000_000)])
add(c, "x:qrt", platform="x", handle=X_FLAG, published="2026-06-01T12:00:00Z",
    post_format="RETWEET_COMMENT", snaps=[(OPEN, 10), (CLOSE, 5_000_000)])
r = run(c, "x")
check(r["earned"] == 400, f"replies and quote-RTs contribute nothing (got {r['earned']})")
check(r["prior_posts"] == 1, "they are not in the denominator either — one population")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 10. ET week edges decide 'before this week', not the UTC date ==")
reset_db()
c = conn_()
# 2026-07-19T02:00Z == Sat 2026-07-18 22:00 ET -> PRIOR week, so it IS back catalogue,
# even though its UTC date (07-19) falls inside the week.
add(c, "th:etprior", platform="threads", handle=TH_FLAG, published="2026-07-19T02:00:00Z",
    snaps=[(OPEN, 100), (CLOSE, 400)])
# 2026-07-20T01:00Z == Sun 2026-07-19 21:00 ET -> INSIDE the week, so it is not.
add(c, "th:etinside", platform="threads", handle=TH_FLAG, published="2026-07-20T01:00:00Z",
    snaps=[(OPEN, 100), (CLOSE, 900)])
r = run(c, "threads")
check(r["prior_posts"] == 1, "the 22:00-ET-Saturday post counts as PRIOR despite its UTC date")
check(r["earned"] == 300, f"only the prior post's delta is in the figure (got {r['earned']})")
check(r["week_earned"] == 900, f"the in-week post lands in the other column ({r['week_earned']})")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 10b. the THIS-WEEK column never fabricates a zero ==")
reset_db()
c = conn_()
# The back catalogue is healthy...
for i in range(9):
    add(c, f"th:old{i}", platform="threads", handle=TH_FLAG,
        published="2026-06-01T12:00:00Z", snaps=[(OPEN, 100), (CLOSE, 200)])
# ...but every post published DURING the week is still unsnapshotted. The sum over "posts
# with a closing snapshot" is 0, and rendering that 0 would claim this week's posts earned
# nothing when the truth is that nothing has been measured yet.
for i in range(5):
    add(c, f"th:new{i}", platform="threads", handle=TH_FLAG,
        published="2026-07-21T12:00:00Z", snaps=[])
r = run(c, "threads")
check(r["computable"] and r["earned"] == 900, "the back catalogue itself still computes")
check(r["week_posts"] == 5 and r["week_paired"] == 0, "5 posts this week, none snapshotted")
check(r["week_earned"] is None, "the this-week figure is None, NOT a fabricated 0")
check("this-week figure is" in bc.detail_words(r),
      f"and the slide says why: {bc.detail_words(r)!r}")
sec = bc.assemble(c, api, deck, WEEK)
check(sec["tokens"]["bc_threads_thisweek"] == bc.EM,
      "the token renders the em dash, not '0'")
check(sec["tokens"]["bc_threads_value"] != bc.EM,
      "while the back-catalogue figure beside it still renders")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 11. the absent form is never 0, '' or None ==")
reset_db()
c = conn_()
add(c, "th:x", platform="threads", handle=TH_FLAG, published="2026-06-01T12:00:00Z", snaps=[])
sec = bc.assemble(c, api, deck, WEEK)
for p in bc.PLATFORMS:
    v = sec["tokens"][f"bc_{p}_value"]
    tw = sec["tokens"][f"bc_{p}_thisweek"]
    d = sec["tokens"][f"bc_{p}_detail"]
    check(v == bc.EM, f"{p} value renders the em dash, not a number (got {v!r})")
    check(tw == bc.EM, f"{p} this-week renders the em dash (got {tw!r})")
    check(v not in ("0", "", "None") and d.strip() and "None" not in d,
          f"{p}: no 0, no blank, no 'None' anywhere in the absence rendering")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 12. token contract holds both ways ==")
reset_db()
c = conn_()
add(c, "th:t", platform="threads", handle=TH_FLAG, published="2026-06-01T12:00:00Z",
    snaps=[(OPEN, 10), (CLOSE, 20)])
sec = bc.assemble(c, api, deck, WEEK)
declared = {r["token"] for r in bc.token_spec()}
filled = set(sec["tokens"])
check(declared == filled,
      f"declared == filled (missing {sorted(declared - filled)}, "
      f"extra {sorted(filled - declared)})")
check(len(declared) == 15, f"15 concrete tokens (got {len(declared)})")
check(all(not str(v).strip().startswith("{{") for v in sec["tokens"].values()),
      "no token renders a literal {{token}}")
check(all(str(v).strip() != "" for v in sec["tokens"].values()), "no token renders empty")
check(all("None" not in str(v) for v in sec["tokens"].values()), "no token renders 'None'")
check("DERIVED" in sec["tokens"]["bc_derivation"], "the derivation token says DERIVED")
check("FLOOR" in sec["tokens"]["bc_derivation"], "the derivation token says FLOOR")
check("lifetime total" in sec["tokens"]["bc_comparison"],
      "the comparison token rules out the lifetime-stock reading")
check("of the last" in sec["tokens"]["bc_weeks"],
      "the weeks token states how many weeks the figure exists for")
# The pairing share must reach the SLIDE, not just the record — the user's explicit bar.
check("%" in sec["tokens"]["bc_threads_detail"],
      "pairing coverage is rendered on the slide, not only in the doc")
check("days of the 7" in sec["tokens"]["bc_threads_detail"],
      "the measured span in DAYS is rendered on the slide")
c.close()

# --------------------------------------------------------------------------- #
print("\n== 13. computable_weeks() cannot disagree with back_catalogue() ==")
reset_db()
c = conn_()
# W30 measurable (6-day span); W29 present but only a 3-day span -> both must call it
# uncomputable, or the slide would claim a week it then renders as absent.
add(c, "th:w", platform="threads", handle=TH_FLAG, published="2026-05-01T12:00:00Z",
    snaps=[("2026-07-12", 10), ("2026-07-15", 20), (OPEN, 30), (CLOSE, 90)])
cw = bc.computable_weeks(c, deck, "threads", WEEK)
for w in cw["computable"]:
    ws, we = deck._week_bounds(w)
    check(bc.back_catalogue(c, api, deck, "threads", ws, we)["computable"],
          f"{w} claimed computable and IS computable")
w29s, w29e = deck._week_bounds("2026-W29")
check("2026-W29" not in cw["computable"],
      "a 3-day-span week is not claimed as computable")
check(not bc.back_catalogue(c, api, deck, "threads", w29s, w29e)["computable"],
      "and back_catalogue() agrees about it")
check("2026-W30" in cw["computable"], "the 6-day-span week IS claimed")
c.close()

# --------------------------------------------------------------------------- #
print("\n" + "=" * 70)
if _fails:
    print(f"FAILED {len(_fails)}")
    for f in _fails:
        print(f"  - {f}")
    sys.exit(1)
print("ALL PASS")
