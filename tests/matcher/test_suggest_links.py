"""The pilot pass — proposals only, human decisions sacred, one post one affirm.

Everything here is about what the pass REFUSES to do, because a table carrying
human judgement is only safe to re-run if the refusals hold:

  * it never writes to ClickUp — at any score;
  * it never overwrites a human decision, so the nightly re-run is safe;
  * `pending` is invisible to aggregates by construction (nothing else reads it);
  * a post proposed for two tickets is FLAGGED, and the database — not a banner —
    prevents both being affirmed;
  * `ready to post` tickets are out of scope, per the pilot decision.

No network, no pytest.

    .venv/bin/python tests/matcher/test_suggest_links.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="sugg_")) / "t.db")
os.environ["SUGGEST_LINKS_ENABLED"] = "1"

from db import db  # noqa: E402
from ingest.candidates import MAIN_HANDLES  # noqa: E402
from matcher import suggest_links as SL  # noqa: E402
from matcher import air_client as AC  # noqa: E402
from tests.matcher import fake_air  # noqa: E402
from web import vocab  # noqa: E402

fake_air.install()
FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


HOOK_A = "the one thing nobody tells you about patience in business"
HOOK_B = "sourdough hydration and the autolyse method explained slowly"
IG_HANDLE = MAIN_HANDLES[0]

db.init_db()
c = db.get_connection()


def ticket(cid, hook, *, status="complete", done="2026-05-20"):
    c.execute(
        "INSERT INTO content(content_id, origin, pipeline, clickup_status, title, "
        "title_hook, platform, title_format, date_done, went_live_at, "
        "drive_duration_secs) VALUES(?,'clickup','main',?,?,?,'instagram','reel',?,?,?)",
        (cid, status, hook, hook, done, done + "T14:00:00+00:00", 42.1))


def live(pid, caption, *, when="2026-05-20T14:05:00+00:00", duration=42.3):
    """A post in A.I.R.'s corpus (the stub's). NOT a local posts row: candidates are
    A.I.R.'s, and this repo reads no posts table to find them (operator, 2026-09-24)."""
    fake_air.register_post("instagram", pid, post_url=f"https://www.instagram.com/p/{pid}xxxxxxx/",
                           caption=caption, published_at=when, duration_seconds=duration)


ticket("t_a", HOOK_A)
ticket("t_b", HOOK_B)
ticket("t_rtp", HOOK_A, status="ready to post")   # out of pilot scope
ticket("t_thin", "go do work")                     # too few tokens -> unusable
# A [POD] SLATE: podcast platform, no parsed hook — the title that reaches the scorer is the
# show name. A scope question, named by its own reason rather than hidden under the token floor.
c.execute(
    "INSERT INTO content(content_id, origin, pipeline, clickup_status, title, title_hook, "
    "platform, date_done) VALUES('t_pod','clickup','main','complete',?,NULL,'podcast','2026-05-20')",
    ("[Podcast] - 2026-05-20 | My First Million Podcast",))
live("pA", HOOK_A + " — full thread below")
live("pB", HOOK_B + " — the long version")
c.commit()
c.close()

print("SCOPE — the pilot is `complete` only:")
dry = SL.run(dry_run=True)
check("the ready-to-post ticket is not scored — affirming one flips its STATUS\n"
      "        and moves an editor's throughput numbers", dry["scope"], ["complete"])
check("four complete tickets are in scope (t_a, t_b, t_thin, t_pod)", dry["tickets"], 4)
# ⚠️ THE [POD] SLATE REFUSAL WAS REMOVED 2026-10-05 (operator): "INCLUDE podcast
# post type/category tickets as part of the core matcher engine ... do not want
# us inadvertently self-restricting off of an assumed definition". A podcast
# ticket with only a show name is now SCORED; the sub-bar tail is retained, so a
# weak show-name match lands in `considered` rather than becoming a false claim.
# Only A.I.R.'s OWN usability floor still abstains — ours is gone.
check("...and the unusable ones are counted as ABSTAINED, not as 'no candidate' —\n"
      "        different facts, different fixes", dry["tickets_abstained"], 1)
check("the thin ticket still abstains on A.I.R.'s token line",
      any(k.startswith("no_signal:") for k in dry["unusable_reasons"]), True)
check("🔴 ...and the slate no longer abstains at all — we stopped refusing it",
      dry["unusable_reasons"].get("pod_slate"), None)
check("three tickets produced a scored candidate", dry["tickets_scored"], 3)

print()
print("ONE score, two bands — not two thresholds:")
check("both real pairs clear A.I.R.'s bar", dry["suggested"], 2)
# ⚠️ CHANGED 2026-10-03. This asserted "EVERY platform (a cross-posted creative's
# other live posts are on other platforms)". That premise died when a ticket
# started linking ONE post and leaving the pool: 123 of 498 backtest cases were
# picking the right creative on the WRONG platform, the whole gap between 51.0%
# exact and 66.3% right-creative. The scope now names the ticket's OWN platform,
# using A.I.R.'s documented scope.platforms key — still A.I.R.'s job to select,
# just told which platform to select from.
check("every scope named the portfolio, the ticket's OWN platform, and a window around\n"
      "        its date — candidate selection is still A.I.R.'s job",
      {(s["portfolio"], tuple(s.get("platforms") or ()),
        s["published_from"] <= "2026-05-20" <= s["published_to"])
       for _, s, _ in fake_air.MATCHES},
      # The podcast ticket joins the set with NO platform restriction, and that
      # is correct rather than a gap: AC.PLATFORM_CODE has no code for 'podcast'
      # because A.I.R.'s corpus has no podcast platform — a podcast ticket's
      # related social post lives on IG/FB. So it scans every platform, which is
      # exactly what "a podcast ticket can still pertain to a social post" needs.
      {("FounderHQ", ("IG",), True), ("FounderHQ", (), True)})
check("...and no candidate came from a local posts table (none exists in this fixture)",
      db.get_connection().execute("SELECT COUNT(*) FROM posts").fetchone()[0], 0)
check("the bar is A.I.R.'s, served with the run — not a number in this repo",
      (dry["tau"], dry["air_model_version"]), (fake_air.TAU, fake_air.MODEL_VERSION))
check("p_approve at tau is 'suggested'",
      SL.band_for({"p_approve": 0.80, "is_candidate": True}, 0.80), "suggested")
check("just below is 'review' when A.I.R.'s net admitted the pair, not discarded",
      SL.band_for({"p_approve": 0.79, "is_candidate": True}, 0.80), "review")
check("a pair the net did not admit is not written at all, whatever its number",
      SL.band_for({"p_approve": 0.79, "is_candidate": False}, 0.80), None)

print()
print("a dry run writes nothing:")
c = db.get_connection()
check("no rows", c.execute("SELECT COUNT(*) FROM link_suggestions").fetchone()[0], 0)
c.close()

print()
print("the real pass:")
stats = SL.run()
c = db.get_connection()
# ⚠️ CHANGED 2026-10-04 — A TICKET NOW KEEPS ITS WHOLE RANKED POOL. scan_ticket
# used to DISCARD every candidate A.I.R. placed below its own evidence bar
# (band_for -> None). Measured over 832 confirmed pairs, that discard was the
# matcher's largest single source of error: the human's post was reachable at
# all for 46.4% of tickets, and 72.7% once it was lifted — while rank-1 accuracy
# ROSE, 40.9% -> 43.4%. So this fixture, with 2 tickets and 2 posts, now writes
# FOUR rows: each ticket's claim plus its long tail, tiered `considered`.
#
# This dict used to be keyed by content_id alone, which silently kept whichever
# row happened to sort last per ticket — that is why it began reporting t_a's
# match as pB. Keyed by the ticket's RANK-0 row, which is the claim.
all_rows = [dict(r) for r in
            c.execute("SELECT * FROM link_suggestions ORDER BY content_id, rank")]
rows = {r["content_id"]: r for r in all_rows if r["rank"] == 0}
check("every ticket has a rank-0 claim", sorted(rows), ["t_a", "t_b", "t_pod"])
check("each is PENDING — a proposal, not a decision",
      {r["status"] for r in rows.values()}, {"pending"})
check("the ticket's own best candidate is rank 0", rows["t_a"]["rank"], 0)

print()
print("THE LONG TAIL IS KEPT, NOT DELETED (the 46.4% -> 72.7% recall fix):")
tail = [r for r in all_rows if r["rank"] > 0]
check("each ticket also carries its runner-up", sorted(r["content_id"] for r in tail),
      ["t_a", "t_b", "t_pod"])
check("...tiered `considered`, not suggested/review",
      {r["band"] for r in tail}, {"considered"})
check("...and PENDING, so a reject can still reach it",
      {r["status"] for r in tail}, {"pending"})
check("the claim outranks its own tail on A.I.R.'s score",
      all(rows[r["content_id"]]["score"] >= r["score"] for r in tail), True)
# A `considered` row is NOT a claim on the post, so one-post-one-ticket must not
# hold it — that would move the recall straight into `held` and show the operator
# no improvement at all (web/exclusivity.CLAIMING_BANDS).
check("🔴 a considered row is never HELD by exclusivity",
      any(r["status"] == "held" for r in tail), False)
print()
check("the permalink that WOULD be written is stored, so a reviewer sees the\n"
      "        exact value before anyone writes it",
      rows["t_a"]["permalink"].startswith("https://www.instagram.com/p/pA"), True)
check("t_a matched pA, not pB — the captions decide, not the identical duration\n"
      "        and identical format both candidates share",
      rows["t_a"]["post_id"], "air:IG:pA")
check("...and t_b matched pB", rows["t_b"]["post_id"], "air:IG:pB")
check("the stored permalink is A.I.R.'s post_url, and the post's identity rides the breakdown",
      (rows["t_a"]["permalink"].startswith("https://www.instagram.com/p/pA"),
       json.loads(rows["t_a"]["breakdown"])["post"]["native_post_id"]), (True, "pA"))

bd = json.loads(rows["t_a"]["breakdown"])
check("the per-signal breakdown rides on the row, so a human sees WHY",
      all(k in bd for k in ("base_containment", "duration_bonus", "time_bonus",
                            "final", "signals_available", "p_approve",
                            "air_model_version", "air_build")), True)
check("...including which signals had evidence at all",
      bd["signals_available"]["duration"], True)
check("the stored SCORE is A.I.R.'s calibrated p_approve, nothing else",
      rows["t_a"]["score"], bd["p_approve"])
check("the duration corroborator fired on the real pair", bd["duration_bonus"] > 0, True)
check("the run is attributable to a batch", rows["t_a"]["generated_by"].startswith("suggest:"), True)
c.close()

print()
print("NOT EVERY TICKET EVERY NIGHT — a ticket with fresh proposals and a closed window is skipped:")
n_before = db.get_connection().execute("SELECT COUNT(*) FROM link_suggestions WHERE status='pending'").fetchone()[0]
st_again = SL.run()
check("t_a, t_b and t_pod (dated 2026-05-20, proposed seconds ago) were skipped as fresh",
      st_again["tickets_skipped_fresh"], 3)
check("...their pending rows were NOT superseded — a skipped ticket keeps what it has",
      (st_again["superseded"], db.get_connection().execute(
          "SELECT COUNT(*) FROM link_suggestions WHERE status='pending'").fetchone()[0]), (0, n_before))
check("the unusable ticket costs nothing to re-check and is re-checked",
      st_again["tickets_abstained"], 1)
check("a DRY run (the diagnostic) skips nobody — measuring is never throttled",
      SL.run(dry_run=True)["tickets_skipped_fresh"], 0)

print()
print("THE FOLDER-ONLY TICKET — its primary asset is resolved from the folder, once, and kept:")
from ingest import drive as _drive  # noqa: E402
_drive.list_folder_children = lambda fid: [{"id": "COVER1", "mimeType": "image/jpeg", "size": "10"},
                                           {"id": "VID1", "mimeType": "video/mp4", "size": "999"}]
_drive.fetch_thumbnail = lambda fid, size=None, timeout=20: (b"poster-" + fid.encode(), "image/jpeg")
_c = db.get_connection()
_c.execute("UPDATE content SET source_drive_url='https://drive.google.com/drive/folders/1AOU6pgKnE09bq0esCtkLxxxx' WHERE content_id='t_a'")
_c.commit()
_orphan = dict(_c.execute("SELECT content_id, title, source_drive_url, primary_asset_file_id, source_drive_file_id FROM content WHERE content_id='t_a'").fetchone())
_img, _why = SL.asset_image_b64(_orphan, _c)
import base64 as _b64  # noqa: E402
check("the largest VIDEO in the folder is the primary asset, and its poster frame travels",
      (_why, _b64.b64decode(_img)), (None, b"poster-VID1"))
check("...and the id is persisted on the content row, so the folder is listed once, not nightly",
      _c.execute("SELECT primary_asset_file_id, asset_type FROM content WHERE content_id='t_a'").fetchone()[:], ("VID1", "video"))
_c.close()

print()
print("NOTHING TOUCHED CLICKUP:")
src = (ROOT / "matcher" / "suggest_links.py").read_text(encoding="utf-8")
check("the module does not import the ClickUp writer at all",
      "clickup_write" in src or "set_live_link" in src.replace(
          "# ", "").split("IT NEVER TOUCHES CLICKUP")[0], False)
check("...and never calls it", "set_live_link(" in src, False)

print()
print("HUMAN DECISIONS ARE SACRED — this is what makes a nightly re-run safe:")
c = db.get_connection()
c.execute("UPDATE link_suggestions SET status='affirmed', decided_by='joe', "
          "score=0.5 WHERE content_id='t_a'")
c.commit()
c.close()
SL.run()
c = db.get_connection()
after = dict(c.execute("SELECT * FROM link_suggestions WHERE content_id='t_a'").fetchone())
check("an affirmed row keeps its status", after["status"], "affirmed")
check("...its decider", after["decided_by"], "joe")
check("...and even its stale score is NOT refreshed — the UPDATE is gated on\n"
      "        status='pending', so a decided row is untouchable", after["score"], 0.5)
c.close()

print()
print("CONTESTED — flagged for a human, and the DATABASE stops the bad outcome:")
c = db.get_connection()
c.execute("DELETE FROM link_suggestions")
# Two tickets whose best answer is the same live post.
c.execute("UPDATE content SET title_hook=?, title=? WHERE content_id='t_b'",
          (HOOK_A, HOOK_A))
# age the proposals so the freshness rule re-scores t_b (its window is long closed)
c.execute("UPDATE link_suggestions SET proposed_at='2026-01-01T00:00:00+00:00'")
c.commit()
c.close()
st = SL.run()
c = db.get_connection()
flagged = c.execute("SELECT content_id, post_id, contested FROM link_suggestions "
                    "WHERE contested = 1 ORDER BY content_id").fetchall()
check("both tickets proposing the same post are flagged",
      [r[0] for r in flagged], ["t_a", "t_b"])
check("...and the collision is counted", st["contested_posts"] >= 1, True)
check("the scorer does NOT arbitrate — both rows survive for a human to choose",
      len(flagged), 2)

c.execute("UPDATE link_suggestions SET status='affirmed' WHERE content_id='t_a'")
c.commit()
raised = None
try:
    c.execute("UPDATE link_suggestions SET status='affirmed' WHERE content_id='t_b'")
    c.commit()
except sqlite3.IntegrityError as exc:
    raised = str(exc)
    c.rollback()
check("affirming the SECOND ticket onto the same post is refused by the DATABASE —\n"
      "        one live URL on two tickets is the only irreversible outcome here, and a\n"
      "        warning banner cannot prevent it",
      raised is not None, True)
c.close()

print()
print("THE TICKET SIDE CARRIES NO TIMESTAMP — measured, not assumed:")
_drafts = [a for a, _, _ in fake_air.MATCHES]
check("every draft A.I.R. was ever sent had NO published_at, even though every\n"
      "        fixture ticket carries went_live_at at the same minute as its post.\n"
      "        /api/diag/ticket-post-lag over 738 linked pairs: only 28 (3.8%) fall inside\n"
      "        A.I.R.'s 30-minute window, median lag 21.6 HOURS, 95.7% publish AFTER the\n"
      "        close. A close time claimed as a publish time rewards one editor's habits",
      any("published_at" in a["fields"] for a in _drafts), False)
check("so no pair earned a time bonus", any(
    (r["time_bonus"] or 0) > 0 for r in (json.loads(x[0]) for x in
    db.get_connection().execute("SELECT breakdown FROM link_suggestions"))), False)
# `all` was true when only the two video tickets reached the wire. The podcast
# slate reaches it now and carries no duration, so the claim is that the
# corroborator travels WHEN THE TICKET HAS ONE — not that every draft has one.
check("the DURATION corroborator travels on the draft — it is the one that fires",
      any("duration_seconds" in a["fields"] for a in _drafts), True)

print()
print("gating:")
os.environ.pop("SUGGEST_LINKS_ENABLED", None)
check("unset -> the writing path is a no-op with a stated reason",
      SL.run()["skipped"], "SUGGEST_LINKS_ENABLED is not set")
check("but a DRY run is never blocked — measuring is how you decide",
      SL.run(dry_run=True)["skipped"], None)
os.environ["SUGGEST_LINKS_ENABLED"] = "1"

check("the scope constant is the shared one, not a local copy",
      SL.run(dry_run=True)["scope"], list(vocab.SCOPE_PILOT))

print()
print("ONE PASS: a reader gets every scan out of the scoring run, not a re-run.")
print("        /api/diag/suggest-preview used to score the whole corpus three")
print("        times to render what one pass already knew — 31-39s per request:")
seen = []
st = SL.run(dry_run=True, on_scan=lambda o, scan: seen.append((o["content_id"], scan)))
check("on_scan fires exactly once per ticket in scope", len(seen), st["tickets"])
check("...for EVERY ticket, including the ones that proposed nothing",
      len({cid for cid, _ in seen}), st["tickets"])
check("each scan carries the banded winners",
      sorted(cid for cid, s in seen if s["scored"]), ["t_a", "t_b", "t_pod"])
check("...and the evidence for a non-proposal: usable, reason, candidates, best",
      all(set(("usable", "reason", "candidates", "scored", "best",
               "ticket_tokens", "text_source")) <= set(s) for _, s in seen), True)
check("the callback cannot influence the run — same counts with and without it",
      (st["tickets"], st["suggested"]),
      (SL.run(dry_run=True)["tickets"], SL.run(dry_run=True)["suggested"]))

print()
print("THE TICKET'S ASSET FILE — the id that actually has a poster frame:")
check("primary_asset_file_id wins, even when the url is a folder link",
      SL.asset_file_id({"primary_asset_file_id": "FILE1", "source_drive_url": "https://drive.google.com/drive/folders/F"}),
      ("FILE1", None))
check("then the ingest's source_drive_file_id",
      SL.asset_file_id({"source_drive_file_id": "FILE2", "source_drive_url": "https://drive.google.com/drive/folders/F"}),
      ("FILE2", None))
check("then a /file/d/ url",
      SL.asset_file_id({"source_drive_url": "https://drive.google.com/file/d/1FakeFakeFakeFakeFakeFakeFakeF058/view"}),
      ("1FakeFakeFakeFakeFakeFakeFakeF058", None))
check("a folder link on its own is named as such — a folder has no poster frame",
      SL.asset_file_id({"source_drive_url": "https://drive.google.com/drive/folders/F"}), (None, "folder_only"))
check("no asset at all", SL.asset_file_id({}), (None, "no_asset"))

print()
print("A RUN THAT CANNOT SCORE STOPS — 'nothing matched' and 'nothing was scored'")
print("are different facts, and the second is never written as the first:")


def _down(pairs):
    raise AC.AirScorerError("A.I.R. unreachable: ConnectionError: refused")


_real = AC.match_corpus
AC.match_corpus = lambda a, scope, top_k=25: _down(None)
try:
    SL.run(dry_run=True)
    outcome = "returned"
except AC.AirScorerError as exc:
    outcome = str(exc)
finally:
    AC.match_corpus = _real
check("the error propagates out of run() with A.I.R.'s reason", "unreachable" in outcome, True)
c = db.get_connection()
# The intent is "a run that scored nothing RETIRES nothing". It used to be
# expressed as pending > 0, which stopped meaning that on 2026-10-02 when
# one-post-one-ticket landed: a row waiting behind a better claim is now `held`,
# so it is awaiting a human WITHOUT being pending. Counting both states says what
# the check always meant.
check("...and the table is untouched — no row was retired by a run that scored nothing",
      c.execute("SELECT COUNT(*) FROM link_suggestions "
                "WHERE status IN ('pending','held')").fetchone()[0] > 0, True)
c.close()

print()
print("the three failures stay separate in the stats, because they need three")
print("different fixes — merging the last two is what made the first real batch")
print("unreadable:")
# ⚠️ THE ACCOUNTING CHANGED SHAPE 2026-10-04/05 AND THE OLD IDENTITY IS NOW FALSE.
# `tickets_none_admitted` used to be a SUBSET of `tickets_no_candidate`: A.I.R.
# scored posts, its net admitted none, and the ticket therefore produced no rows.
# Since the sub-bar tail is RETAINED, a ticket A.I.R. scored always produces rows
# — so "none admitted" is now a property of a SCORED ticket (it has no claim),
# on a different axis from "no candidate at all". Two invariants replace the one:
check("no-candidate now has a single cause — an empty window",
      st["tickets_no_candidates_in_window"], st["tickets_no_candidate"])
check("none-admitted is a subset of the SCORED tickets, not of the empty ones",
      st["tickets_none_admitted"] <= st["tickets_scored"], True)
check("every ticket is accounted for exactly once",
      st["tickets_scored"] + st["tickets_abstained"] + st["tickets_no_candidate"],
      st["tickets"])

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)
