"""Tests for web/deck_full.py — the seam that makes two sections one deck.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_deck_full.py

This file tests the GUARANTEES, not the sections (each section has its own test file):

  1. ONE WEEK — both sections describe the same week, and the assembler refuses to return
     a deck where they disagree
  2. ONE NAMESPACE — the merged token set equals the generated spec's token set EXACTLY,
     both directions; a token filled-but-undeclared or declared-but-unfilled is a build
     failure, not a render-time surprise
  3. no token name collides between the two sections
  4. the superseded LinkedIn title tokens are dropped deliberately and verifiably
  5. slide numbering is contiguous 1..N across sections, and the LinkedIn title slide is
     skipped exactly once
  6. COVERAGE IS STATED — the title slide names the platform the deck does not cover, and
     the spec explains that TOP ARTICLES is LinkedIn, not the omitted Substack
  7. the generated spec cannot drift from the assembler (the spec text is derived from the
     same structures)
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="deck_full_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import api  # noqa: E402
from web import deck  # noqa: E402
from web import deck_back_catalog as bc  # noqa: E402
from web import deck_full as full  # noqa: E402
from web import deck_linkedin as li  # noqa: E402
from web import deck_threads_x as tx  # noqa: E402

WEEK = "2026-W30"
S, E = deck._week_bounds(WEEK)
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


def add(conn, pid, *, platform, handle, published, impressions=None, reach=None,
        engagements=None, caption=None, post_format=None, category=None, native=None):
    cid = f"sprout:{pid}"
    conn.execute(
        "INSERT INTO content(content_id, title, pipeline, origin) VALUES(?,?, 'alt', 'sprout')",
        (cid, caption))
    conn.execute(
        "INSERT INTO posts(post_id, content_id, platform, handle, handle_type, post_format, "
        "content_category, permalink, native_post_id, source, published_at) "
        "VALUES(?,?,?,?, 'alt', ?,?,?,?, 'sprout', ?)",
        (pid, cid, platform, handle, post_format, category,
         f"https://example.test/{pid}", native or pid, published))
    conn.execute(
        "INSERT INTO post_metrics(post_id, captured_at, source_system, impressions, reach, "
        "engagements) VALUES(?, '2026-07-26T00:00:00+00:00', 'sprout', ?, ?, ?)",
        (pid, impressions, reach, engagements))
    conn.commit()


reset_db()
c = db.get_connection()
db.register_week_day(c)
# A minimal but REAL three-platform week, so assemble() exercises both sections.
add(c, "li:1", platform="linkedin", handle="Founder Prime", published="2026-07-22T12:00:00Z",
    impressions=1000, reach=800, engagements=50, caption="a linkedin single image",
    post_format="LINKEDIN_PERSONAL_POST", category="PHOTO", native="urn:li:share:1")
add(c, "li:2", platform="linkedin", handle="Founder Prime", published="2026-07-23T12:00:00Z",
    impressions=900, reach=700, engagements=40, caption="a linkedin article",
    post_format="LINKEDIN_PERSONAL_POST", category="TEXT", native="urn:li:ugcPost:2")
add(c, "th:1", platform="threads", handle="founderhq", published="2026-07-22T12:00:00Z",
    impressions=500, engagements=20, caption="a threads post", post_format="THREADS_POST")
add(c, "x:1", platform="x", handle="Founder Prime", published="2026-07-22T12:00:00Z",
    impressions=400, engagements=30, caption="a tweet", post_format="TWEET")

print("\n== 1. one week across both sections ==")
res = full.assemble(c, api, deck, WEEK)
check(res["week"] == WEEK, "the deck resolves to the requested week")
check(res["sections"]["linkedin"]["week"] == res["sections"]["threads_x"]["week"] == WEEK,
      "both sections describe the SAME week")
check(res["week_start"] == S and res["week_end"] == E, "the week bounds are the ET Sun–Sat ones")
default = full.assemble(c, api, deck)
check(default["week"] == default["default_week"],
      "with no week given, the deck uses the latest COMPLETE week")
check(default["sections"]["linkedin"]["week"] == default["sections"]["threads_x"]["week"],
      "the default week is resolved once, not twice")

print("\n== 1b. the assembler REFUSES a deck whose sections disagree ==")
_orig = tx.assemble
try:
    tx.assemble = lambda *a, **k: {**_orig(*a, **k), "week": "1999-W01"}
    try:
        full.assemble(c, api, deck, WEEK)
        check(False, "a week disagreement between sections is refused")
    except AssertionError as exc:
        check("disagree about the week" in str(exc),
              "a week disagreement between sections raises, naming both weeks")
finally:
    tx.assemble = _orig

print("\n== 2. one namespace: spec tokens == assembled tokens, both directions ==")
declared = {r["token"] for r in full.token_spec()}
filled = set(res["tokens"])
check(not (declared - filled),
      f"every declared token is filled (unfilled: {sorted(declared - filled)[:6]})")
check(not (filled - declared),
      f"every filled token is declared (undeclared: {sorted(filled - declared)[:6]})")
check(len(declared) == len(full.token_spec()),
      "no token name is declared twice across the whole deck")
check(all(isinstance(v, str) for v in res["tokens"].values()),
      "every token value is a string")
check("{" not in "".join(res["tokens"].values()),
      "no unexpanded placeholder leaks into any token in the whole deck")
check(not [k for k, v in res["tokens"].items() if v.strip() in ("None", "null")],
      "no token in the whole deck renders the literal 'None'")

print("\n== 2b. drift is a BUILD failure, not a render surprise ==")
_orig_ts = full.token_spec
try:
    full.token_spec = lambda: list(_orig_ts()) + [
        {"slide": 1, "section": "Deck", "module": "x", "slide_id": "title",
         "slide_title": "Title", "token": "deck_invented", "source": "-", "absent_form": "-"}]
    try:
        full.assemble(c, api, deck, WEEK)
        check(False, "a declared-but-unfilled token is refused")
    except AssertionError as exc:
        check("declared-but-unfilled" in str(exc) and "deck_invented" in str(exc),
              "a declared-but-unfilled token raises, naming the token")
finally:
    full.token_spec = _orig_ts

print("\n== 3. no cross-section token collision ==")
li_tokens = set(li.assemble(c, api, deck, WEEK)["tokens"]) - full.SUPERSEDED_TOKENS
tx_tokens = set(tx.assemble(c, api, deck, WEEK)["tokens"])
bc_tokens = set(bc.assemble(c, api, deck, WEEK)["tokens"])
check(not (li_tokens & tx_tokens),
      f"LinkedIn and Threads/X share no token name (shared: {sorted(li_tokens & tx_tokens)[:6]})")
check(not (bc_tokens & (li_tokens | tx_tokens)),
      f"back catalogue collides with neither (shared: "
      f"{sorted(bc_tokens & (li_tokens | tx_tokens))[:6]})")

print("\n== 3b. the collision check is PAIRWISE, not just the first two sections ==")
# With three sections, a check that compared only LinkedIn to Threads/X would let a
# back-catalogue token silently overwrite either of them. Forge a collision on the pair the
# original two-section check could not see.
_orig_bc_assemble = bc.assemble
try:
    def _colliding(conn_, api_, deck_, week=None):
        out = dict(_orig_bc_assemble(conn_, api_, deck_, week))
        out["tokens"] = {**out["tokens"], next(iter(tx_tokens)): "collide"}
        return out
    bc.assemble = _colliding
    try:
        full.assemble(c, api, deck, WEEK)
        check(False, "a back-catalogue/Threads-X collision is refused")
    except AssertionError as exc:
        check("collision" in str(exc) and "Back catalogue" in str(exc),
              f"a third-section collision raises, naming both sections")
finally:
    bc.assemble = _orig_bc_assemble

print("\n== 4. the superseded LinkedIn title tokens are dropped deliberately ==")
check(full.SUPERSEDED_TOKENS == {"li_deck_title", "li_week_range"},
      "the superseded set is exactly the LinkedIn title slide's two tokens")
check(not (full.SUPERSEDED_TOKENS & filled),
      "no superseded token survives into the merged deck")
check(all(t in li.assemble(c, api, deck, WEEK)["tokens"] for t in full.SUPERSEDED_TOKENS),
      "…and each one really is produced by the LinkedIn section (so the drop is real)")
check("deck_title" in filled and res["tokens"]["deck_title"] == full.DECK_TITLE,
      "the deck's own title token supersedes it")
check("LinkedIn Weekly" not in res["tokens"]["deck_title"],
      "the full deck is not titled as a LinkedIn-only deck")

print("\n== 5. slide numbering ==")
plan = full.slide_plan()
check([p["n"] for p in plan] == list(range(1, len(plan) + 1)),
      f"slide numbers are contiguous 1..{len(plan)}")
check(plan[0]["id"] == "title" and plan[0]["module"] == "web/deck_full.py",
      "slide 1 is the deck's own title slide")
check(sum(1 for p in plan if p["id"] == "title") == 1,
      "exactly one title slide survives (LinkedIn's is skipped)")
li_ids = {sl["id"] for sl in li.SLIDE_SPEC} - {"title"}
tx_ids = {sl["id"] for sl in tx.SLIDE_SPEC}
bc_ids = {sl["id"] for sl in bc.SLIDE_SPEC}
check({p["id"] for p in plan} == li_ids | tx_ids | bc_ids | {"title"},
      "every section slide appears exactly once, none invented")
check([p["section"] for p in plan][1] == "Threads & X",
      "the Threads/X block leads, as in the source deck")
# The back-catalogue slide closes the deck deliberately: it is the deck's one DERIVED
# quantity, and a derived floor belongs after the measured numbers it is derived from.
check(plan[-1]["section"] == "Back catalogue", "the back-catalogue slide closes the deck")
check(plan[-2]["section"] == "LinkedIn", "the LinkedIn block still runs to the last-but-one")

print("\n== 5b. the section specs are read LIVE, not snapshotted at import ==")
# Regression: SECTIONS once held a COPY of each module's SLIDE_SPEC taken at import time, so
# a slide added to a section could be missing from the generated spec while the assembler
# still filled its tokens — the exact drift guarantee 2 exists to prevent.
_orig_spec = tx.SLIDE_SPEC
try:
    tx.SLIDE_SPEC = list(_orig_spec) + [
        {"n": 99, "id": "invented", "title": "Invented",
         "tokens": [("tx_invented", "nowhere", "-")]}]
    plan2 = full.slide_plan()
    check(any(p["id"] == "invented" for p in plan2),
          "a slide added to a section module appears in the plan without editing deck_full")
    check("Invented" in full.spec_markdown(), "…and in the generated spec")
    try:
        full.assemble(c, api, deck, WEEK)
        check(False, "…and its unfilled token is caught at assemble time")
    except AssertionError as exc:
        check("tx_invented" in str(exc),
              "…and its unfilled token is caught at assemble time, by name")
finally:
    tx.SLIDE_SPEC = _orig_spec
check(len(full.slide_plan()) == len(plan), "the plan returns to its real length afterwards")

print("\n== 6. coverage is stated, not inferred ==")
check("Substack is not included" in res["tokens"]["deck_coverage"],
      "the title slide names the platform the deck does NOT cover")
check(res["coverage_statement"] == tx.COVERAGE_STATEMENT,
      "the deck-level coverage statement has ONE source")
spec = full.spec_markdown()
check("TOP ARTICLES" in spec and "LinkedIn newsletter articles" in spec,
      "the spec records that TOP ARTICLES is LinkedIn, not the omitted Substack")
check("SUBSTACK GROWTH" in spec and "no source to abstain from" in spec,
      "the spec states why the Substack slide has no counterpart")
check("page views" in spec, "the spec keeps the article page-view absence visible")

print("\n== 7. the spec is generated, and covers every slide and token ==")
check(f"{len(plan)} slides, {len(full.token_spec())} tokens" in spec,
      "the spec's own header counts match the structures it was generated from")
for p in plan:
    check(f"### Slide {p['n']} — {p['title']}" in spec, f"slide {p['n']} appears in the spec")
missing_tok = [r["token"] for r in full.token_spec()
               if f"`{{{{{r['token']}}}}}`" not in spec]
check(not missing_tok, f"every token appears in the spec (missing: {missing_tok[:6]})")
check("never hand-edit" in spec, "the spec says it is generated")

c.close()
print(f"\n{'=' * 60}")
if _fails:
    print(f"FAILED {len(_fails)} check(s):")
    for f in _fails:
        print(f"  - {f}")
    raise SystemExit(1)
print("all checks passed")
