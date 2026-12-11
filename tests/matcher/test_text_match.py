"""Tests for matcher/text_match.py + ingest/title_candidates.py (the free tier).

Pins the decision thresholds (TAU_EXACT/TAU_STRONG + margins) on concrete
hook/caption pairs, the hashtag-only caption_blocked abstain, the cross-orphan
conflict demotion, and the candidate SQL's bucketing (platform/format/month,
main properties only, already-linked exclusion, no-window orphans).

No network. Run: ./.venv/bin/python tests/matcher/test_text_match.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp()
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "text_match_test.db")

from db import db  # noqa: E402
from matcher.text_match import (  # noqa: E402
    TextCandidate, match_orphan_text, normalize, resolve_conflicts, similarity,
)
import datetime as _dt  # noqa: E402
from ingest import title_candidates as tc  # noqa: E402
from ingest.title_candidates import (  # noqa: E402
    candidate_window, candidates_for, format_bucket, matchable_orphans,
)

FAILURES = []


def check(name, got, want):
    if got != want:
        FAILURES.append(f"{name}: got {got!r}, want {want!r}")


def check_true(name, cond, note=""):
    if not cond:
        FAILURES.append(f"{name}: {note}")


C = lambda pid, cap, **kw: TextCandidate(post_id=pid, permalink=f"pl/{pid}",
                                         native_post_id=None, published_at=None,
                                         post_format=None, caption=cap, **kw)

# --------------------------------------------------------------------------- #
# 1. normalize / similarity primitives
# --------------------------------------------------------------------------- #
check("normalize strips tags/urls/emoji",
      normalize("Fuck fear 💪 #founderhq #motivation https://t.co/x @founder"),
      "fuck fear")
check("apostrophes collapse contractions", normalize("don’t swipe"), "dont swipe")
check("straight apostrophe same", normalize("don't swipe"), "dont swipe")
check("empty", normalize(None), "")

check("verbatim equality saturates", similarity("fuck fear and doubt", "fuck fear and doubt"), 1.0)
check("containment tier", similarity("people lose because they want it fast",
                                     "people lose because they want it fast the truth is patience wins"), 0.95)
check_true("short-hook containment does NOT saturate",
           similarity("fuck fear", "fuck fear " + "extra words " * 10) < 0.95,
           "sub-MIN_HOOK_LEN hooks must not hit the containment tier")
check_true("2-token hook containment does NOT saturate",
           similarity("words matter", "these 3 words matter so much to me people") < 0.95,
           "containment needs >= 3 tokens of specificity (precision-audit finding)")
check("3-token containment still saturates",
      similarity("never bet hunger", "i said never bet hunger and meant it"), 0.95)
check("zero on empty caption", similarity("a real hook here", ""), 0.0)

# --------------------------------------------------------------------------- #
# 2. decision tiers — pinned
# --------------------------------------------------------------------------- #
HOOK = "people lose because they want it fast"

# title_exact: verbatim caption, weak runner-up
r = match_orphan_text("o1", HOOK, [
    C("win", "People lose because they want it fast… #founderhq"),
    C("noise", "totally unrelated caption about valleypals cards"),
])
check("exact tier decision", (r.decision, r.accepted_by, r.confidence),
      ("match", "title_exact", "high"))
check("exact tier picks the right post", r.matched.post_id, "win")
check_true("rationale is one informative line",
           r.rationale and "hook~caption" in r.rationale, r.rationale)

# title_strong: solid overlap, not verbatim (probed 0.80 — pins 0.72 <= s < 0.93)
r = match_orphan_text("o2", "when you're an outsider you can break things", [
    C("s1", "Being an outsider means you can break things #founderhq"),
    C("s2", "the market crashed today"),
])
check("strong tier", (r.decision, r.accepted_by, r.confidence),
      ("match", "title_strong", "medium"))

# ambiguous_top2: near-identical repost pair in one bucket -> abstain
r = match_orphan_text("o3", HOOK, [
    C("a", "people lose because they want it fast #reels"),
    C("b", "People lose because they want it fast."),
])
check("ambiguous abstains", (r.decision, r.abstain_reason), ("abstain", "ambiguous_top2"))
check_true("ambiguous keeps a shortlist", len(r.shortlist) == 2, r.shortlist)

# below_threshold
r = match_orphan_text("o4", "completely unrelated hook text", [
    C("x", "patience beats speed every time"),
])
check("below threshold abstains", (r.decision, r.abstain_reason), ("abstain", "below_threshold"))

# caption_blocked: hashtag-only bucket
r = match_orphan_text("o5", HOOK, [
    C("h1", "#founderhq #motivation #hustle"),
    C("h2", "🔥🔥🔥 #reels"),
])
check("hashtag-only bucket blocks", (r.decision, r.abstain_reason), ("abstain", "caption_blocked"))

# no_hook / no_candidates
r = match_orphan_text("o6", "  ", [C("x", "whatever")])
check("no hook", r.abstain_reason, "no_hook")
r = match_orphan_text("o7", HOOK, [])
check("no candidates", r.abstain_reason, "no_candidates")

# low-signal candidates score 0 even when the hook is hashtag-ish too
r = match_orphan_text("o8", HOOK, [
    C("h1", "#founderhq"), C("real", "people lose because they want it fast, patience people"),
])
check("low-signal loses to real caption", r.matched.post_id if r.matched else None, "real")

# --------------------------------------------------------------------------- #
# 3. cross-orphan conflict demotion
# --------------------------------------------------------------------------- #
r1 = match_orphan_text("oA", HOOK, [C("same", "People lose because they want it fast…"),
                                    C("z", "noise noise noise")])
r2 = match_orphan_text("oB", HOOK, [C("same", "People lose because they want it fast…"),
                                    C("z", "noise noise noise")])
r3 = match_orphan_text("oC", "a different unique hook entirely",
                       [C("other", "a different unique hook entirely — yes")])
n = resolve_conflicts([r1, r2, r3])
check("both contested matches demoted", n, 2)
check("contested reason", (r1.decision, r1.abstain_reason), ("abstain", "candidate_contested"))
check("uncontested match survives", r3.decision, "match")

# --------------------------------------------------------------------------- #
# 4. candidate SQL — bucketing on a temp DB
# --------------------------------------------------------------------------- #
db.init_db()
conn = db.get_connection()
MAIN = "Founder Pr-I-Me"


def _content(cid, **kw):
    cols = {"content_id": cid, "pipeline": "main", "origin": "clickup",
            "clickup_status": "complete", **kw}
    keys = ",".join(cols)
    conn.execute(f"INSERT INTO content ({keys}) VALUES ({','.join(':'+k for k in cols)})", cols)


def _post(pid, **kw):
    cols = {"post_id": pid, "source": "sprout", "handle_type": "alt", **kw}
    keys = ",".join(cols)
    conn.execute(f"INSERT INTO posts ({keys}) VALUES ({','.join(':'+k for k in cols)})", cols)


# IG orphan: reel, date_done 2026-06-10
_content("ig_orphan", title="[IG] Reel - hook | June - 2026", title_hook="hook",
         platform="instagram", title_platform="instagram", title_format="reel",
         date_done="2026-06-10", title_month="2026-06")
# platform via TITLE TAG only (dropdown null) — must still be matchable
_content("tag_orphan", title="[FB Reel] tag hook | June - 2026", title_hook="tag hook",
         title_platform="facebook", title_format="reel", title_month="2026-06")
# out: standby status
_content("standby", title="[IG] Reel - x", title_platform="instagram",
         clickup_status="standby")
# out: no window at all (no date_done, no title_month)
_content("nowin", title="[IG] Reel - no window", title_hook="no window hook",
         platform="instagram", title_format="reel")

# candidate posts around the ig_orphan window
def _sc(cid, caption):  # sprout companion content row (caption home)
    conn.execute("INSERT INTO content (content_id, title, pipeline, origin) "
                 "VALUES (?, ?, 'alt', 'sprout')", (cid, caption))

_sc("sprout:in", "in-window reel caption")
_post("p_in", platform="instagram", handle=MAIN, post_format="INSTAGRAM_REEL",
      published_at="2026-06-12T10:00:00Z", permalink="ig/reel/IN", content_id="sprout:in")
_post("p_media", platform="instagram", handle=MAIN, post_format="INSTAGRAM_MEDIA",
      published_at="2026-06-12T10:00:00Z", permalink="ig/p/MEDIA")          # wrong format bucket
_post("p_story", platform="instagram", handle=MAIN, post_format="INSTAGRAM_STORY",
      published_at="2026-06-12T10:00:00Z", permalink="ig/story/S")          # story never bucketed
_post("p_alt", platform="instagram", handle="DailyVlog", post_format="INSTAGRAM_REEL",
      published_at="2026-06-12T10:00:00Z", permalink="ig/reel/ALT")         # alt handle
# Outside the forward window — DERIVED from the constant, not hardcoded. The
# previous fixture pinned 2026-07-01 because the window was +14; when the window
# widened to the measured +21 that date fell INSIDE and the test failed for a
# reason that had nothing to do with what it was testing. Deriving it means the
# fixture tracks the default instead of rotting against it.
_OUT_AT = (_dt.date(2026, 6, 10)
           + _dt.timedelta(days=tc.WINDOW_FWD_DAYS + 5)).isoformat()
_post("p_out", platform="instagram", handle=MAIN, post_format="INSTAGRAM_REEL",
      published_at=_OUT_AT + "T10:00:00Z", permalink="ig/reel/OUT")
# already-linked exclusion must survive URL-FORM drift: the ClickUp Live Link
# carries a ?hl=en suffix the Sprout permalink lacks — post_key bridges them
# (review finding: raw equality missed ~52% of linked IG posts).
_post("p_linked", platform="instagram", handle=MAIN, post_format="INSTAGRAM_REEL",
      published_at="2026-06-13T10:00:00Z",
      permalink="https://www.instagram.com/reel/LIOQRZP8/")
_content("someticket", title="[IG] already linked ticket")
_post("ck_mirror", source="clickup", platform="instagram", handle=MAIN,
      published_at="2026-06-13T10:00:00Z",
      permalink="https://www.instagram.com/reel/LIOQRZP8/?hl=en",
      content_id="someticket")                                              # claims p_linked
# FB candidate for the tag_orphan (page-id anchored)
_post("p_fb", platform="facebook", handle="Founder Prime", post_format="FACEBOOK_REEL",
      published_at="2026-06-12T10:00:00Z", permalink="fb/reel/F",
      native_post_id="55999999003_123")
_post("p_fb_altpage", platform="facebook", handle="Founder Prime", post_format="FACEBOOK_REEL",
      published_at="2026-06-12T10:00:00Z", permalink="fb/reel/ALTPAGE",
      native_post_id="99999_123")                                           # alt page id
_post("p_fb_collide", platform="facebook", handle="Founder Prime", post_format="FACEBOOK_REEL",
      published_at="2026-06-12T10:00:00Z", permalink="fb/reel/COLLIDE",
      native_post_id="561078852611491_888")   # page id PREFIX-collides with main (review finding)
conn.commit()

orphans = {o["content_id"]: o for o in matchable_orphans(conn)}
check("matchable set", sorted(orphans), ["ig_orphan", "nowin", "tag_orphan"])

cands = candidates_for(conn, orphans["ig_orphan"])
check("IG bucket = in-window main reel only", sorted(c.post_id for c in cands), ["p_in"])
check("caption joined from sprout content", cands[0].caption, "in-window reel caption")

cands = candidates_for(conn, orphans["tag_orphan"])
check("FB bucket anchored on page id", sorted(c.post_id for c in cands), ["p_fb"])

check("no-window orphan yields no candidates", candidates_for(conn, orphans["nowin"]), [])

# widened bucket when format unknown
conn.execute("UPDATE content SET title_format = NULL WHERE content_id = 'ig_orphan'")
conn.commit()
orphans = {o["content_id"]: o for o in matchable_orphans(conn)}
cands = candidates_for(conn, orphans["ig_orphan"])
check("unknown format widens to reel+media (never story)",
      sorted(c.post_id for c in cands), ["p_in", "p_media"])

# helpers
check("format_bucket ig reel", format_bucket("instagram", "reel", None), ("INSTAGRAM_REEL",))
check("format_bucket fb fallback via asset_type", format_bucket("facebook", None, "static"),
      ("FACEBOOK_POST",))
check("format_bucket ig text widens", format_bucket("instagram", "text", None),
      ("INSTAGRAM_REEL", "INSTAGRAM_MEDIA"))
# The window was -1/+14 until 2026-08-24, when /api/diag/ticket-post-lag measured
# the real ticket-close -> publish distribution over 738 linked pairs: median 21.6
# HOURS, p90 6.6 days, and 95.7% of posts publishing AFTER the ticket closed.
# `complete` marks an editor's APPROVAL, not publication, so the forward side
# carries the mass and the backward side is nearly vestigial (4.3%).
check("window from date_done, at the measured default (-3/+21)",
      candidate_window("2026-06-10", None), ("2026-06-07", "2026-07-01"))
check("window from title_month", candidate_window(None, "2026-06"),
      ("2026-05-29", "2026-07-21"))
check("window absent", candidate_window(None, None), None)
check("the width is a PARAMETER, not a constant — the same scorer runs at two\n"
      "        widths so the winner-change count can decide the default on evidence",
      candidate_window("2026-06-10", None, 1, 14), ("2026-06-09", "2026-06-24"))
check("...including the wider candidate under consideration",
      candidate_window("2026-06-10", None, 3, 30), ("2026-06-07", "2026-07-10"))
check("the default is what the module states, not a literal repeated here",
      candidate_window("2026-06-10", None),
      candidate_window("2026-06-10", None, tc.WINDOW_BACK_DAYS, tc.WINDOW_FWD_DAYS))

conn.close()

if FAILURES:
    print(f"FAIL ({len(FAILURES)}):")
    for f in FAILURES:
        print("  -", f)
    sys.exit(1)
print("OK — similarity tiers, abstain reasons, conflict demotion, SQL bucketing")
