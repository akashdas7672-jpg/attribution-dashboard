"""Candidate selection across BOTH corpora — the gate that made A.I.R. a no-op.

PR #91 wired ingest/air_posts into SOURCES, so 17,711 A.I.R. rows can land in
`posts`. The matcher could not see a single one of them:

  * `candidates_for` filtered `WHERE sp.source = 'sprout'`;
  * the Instagram gate compared the handle against MAIN_HANDLES — the one string
    `founder pr-i-me`, which is Sprout's spelling. A.I.R.'s IG flagship handle
    is `founderhq` (4,578 posts in the 2025-01-01 preview);
  * the Facebook gate required a `{page}_{post}` native id, and ~55% of A.I.R.'s
    FB ids are bare reel/video ids with no underscore at all.

So the fix is not "widen the source filter". Widening the handle LIST instead
would have loosened the Facebook gate for Sprout as well, admitting the
same-name pages FB_MAIN_PAGE_ID exists to keep out.

A.I.R. rows are gated on `handle_type = 'main'` — resolved from A.I.R.'s BRAND
ID (8170 FounderHQ™, 8167 FV Experience) after the portfolio filter, which is
stricter evidence than any handle string. Sprout rows keep their original gate,
byte for byte, and these tests pin that they do.

No network, no pytest.

    python3 tests/ingest/test_candidate_sources.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="cand_src_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from ingest import title_candidates as tc  # noqa: E402
from ingest.candidates import MAIN_HANDLES  # noqa: E402
from ingest.fb_candidates import FB_MAIN_PAGE_ID  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


HOOK = "the one thing nobody tells you about patience in business"
CAPTION = HOOK + " — full thread below"

db.init_db()
c = db.get_connection()


def post(pid, *, platform, handle, fmt, source, handle_type="alt",
         native=None, duration=None, when="2026-05-20T12:00:00Z"):
    cid = "cx:" + pid
    c.execute("INSERT INTO content(content_id, origin, title, pipeline) "
              "VALUES(?,?,?,'alt')", (cid, source, CAPTION))
    c.execute(
        "INSERT INTO posts(post_id, content_id, platform, handle, handle_type, "
        "post_format, permalink, native_post_id, source, published_at, duration_secs) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (pid, cid, platform, handle, handle_type, fmt,
         f"https://example.com/{pid}", native, source, when, duration))


# ── Instagram ────────────────────────────────────────────────────────────
post("sp_ig", platform="instagram", handle="Founder Pr-I-Me",
     fmt="INSTAGRAM_REEL", source="sprout")
post("air_ig_main", platform="instagram", handle="founderhq",
     fmt="INSTAGRAM_REEL", source="air", handle_type="main", duration=42.1)
post("air_ig_alt", platform="instagram", handle="founderhqhindi",
     fmt="INSTAGRAM_REEL", source="air", handle_type="alt")
post("sp_ig_other", platform="instagram", handle="someoneelse",
     fmt="INSTAGRAM_REEL", source="sprout")
# The trap: an A.I.R.-tiered 'main' row is admitted, but a SPROUT row with the
# same handle string is NOT — handle_type is meaningless for Sprout.
post("sp_ig_fake_main", platform="instagram", handle="founderhq",
     fmt="INSTAGRAM_REEL", source="sprout", handle_type="main")

# ── Facebook ─────────────────────────────────────────────────────────────
post("sp_fb", platform="facebook", handle="Founder Prime", fmt="FACEBOOK_REEL",
     source="sprout", native=f"{FB_MAIN_PAGE_ID}_999")
post("sp_fb_otherpage", platform="facebook", handle="Founder Prime",
     fmt="FACEBOOK_REEL", source="sprout", native="777777777_999")
post("air_fb_bareid", platform="facebook", handle="Founder Prime",
     fmt="FACEBOOK_REEL", source="air", handle_type="main", native="123456789")
post("air_fb_alt", platform="facebook", handle="founderhqbrazil",
     fmt="FACEBOOK_REEL", source="air", handle_type="alt", native="55555")
c.commit()

ORPHAN = {"eff_platform": None, "title_format": "reel", "asset_type": None,
          "date_done": "2026-05-20", "title_month": None,
          "title_hook": HOOK, "title": HOOK, "content_id": "t1"}
got = {x.post_id for x in tc.candidates_for(c, ORPHAN)}

print("BOTH corpora are searched now:")
check("Sprout's flagship IG post is a candidate (unchanged)", "sp_ig" in got, True)
check("A.I.R.'s flagship IG post is a candidate — 4,578 real posts that were\n"
      "        previously invisible to the matcher", "air_ig_main" in got, True)
check("Sprout's main FB page post is a candidate (unchanged)", "sp_fb" in got, True)
check("A.I.R.'s BARE-ID FB post is a candidate — ~55% of A.I.R.'s FB ids have no\n"
      "        underscore, so the page-id gate rejected the majority outright",
      "air_fb_bareid" in got, True)

print()
print("and the gates did NOT get looser:")
check("an unrelated Sprout IG handle is still excluded", "sp_ig_other" in got, False)
check("a DIFFERENT FB page sharing the 'Founder Prime' handle is still\n"
      "        excluded — this is exactly what FB_MAIN_PAGE_ID exists to prevent, and\n"
      "        widening the handle list would have admitted it",
      "sp_fb_otherpage" in got, False)
check("a SPROUT row claiming handle_type='main' is NOT admitted by that claim —\n"
      "        ingest/sprout.py:439 writes 'alt' for every row, so the field carries no\n"
      "        information there and the gate does not consult it",
      "sp_ig_fake_main" in got, False)
check("an A.I.R. ALT-tier IG handle is excluded — in the portfolio, not the\n"
      "        flagship tier", "air_ig_alt" in got, False)
check("...and an A.I.R. alt FB handle likewise", "air_fb_alt" in got, False)
check("exactly the four intended candidates, nothing else",
      got, {"sp_ig", "air_ig_main", "sp_fb", "air_fb_bareid"})

print()
print("provenance and duration ride along, because the scorer needs both:")
by_id = {x.post_id: x for x in tc.candidates_for(c, ORPHAN)}
check("each candidate says which corpus it came from",
      {by_id["sp_ig"].source, by_id["air_ig_main"].source}, {"sprout", "air"})
check("the live-post duration is carried — without it the ticket-side Drive\n"
      "        probe has nothing to compare against and the signal never fires",
      by_id["air_ig_main"].duration_secs, 42.1)
check("a post with no duration reports None, not 0.0",
      by_id["sp_ig"].duration_secs, None)

print()
print("the gate is source-aware by construction:")
ig_pred, ig_args = tc._platform_gate("instagram")
fb_pred, fb_args = tc._platform_gate("facebook")
check("Instagram still passes the Sprout handle list as bound args",
      ig_args, [h.lower() for h in MAIN_HANDLES])
check("Facebook still passes the page id", fb_args, [str(FB_MAIN_PAGE_ID)]
      if isinstance(fb_args[0], str) else [FB_MAIN_PAGE_ID])
check("both predicates name the A.I.R. tier branch",
      all("sp.source = 'air' AND sp.handle_type = 'main'" in p
          for p in (ig_pred, fb_pred)), True)
check("both scope their Sprout branch to source='sprout', so a future source\n"
      "        cannot fall through into it by accident",
      all("sp.source = 'sprout'" in p for p in (ig_pred, fb_pred)), True)
check("the candidate sources are stated once", tc.CANDIDATE_SOURCES, ("sprout", "air"))

c.close()
print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)
