"""/api/diag/ticket-post-lag — does A.I.R.'s 30-minute window fit OUR data?

The proximity signal uses content.went_live_at, which is when an EDITOR closed
the ticket, not when the platform published. Whether those coincide is an
empirical question with a labelled answer already in the database: every ticket
linked to a post is a known-correct pair.

The tests pin THREE things, and the third is here because the first version of
the endpoint got it wrong in production:

  * the lag is computed correctly in both directions;
  * a date-only went_live_at is excluded rather than read as midnight (which
    would manufacture a 14-hour lag for every afternoon post);
  * a ticket's own ClickUp MIRROR row is never the measured side. That row's
    published_at IS the ticket's went_live_at (ingest/clickup.py:914), so joining
    on content_id compares a value to itself. The first run returned 828 pairs at
    exactly 0.0 minutes, 100% inside every bucket — a flawless number that
    measured nothing.

No network, no pytest.

    python3 tests/web/test_diag_lag.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="lag_")) / "t.db")
for _v in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
           "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT"):
    os.environ.pop(_v, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web.api import app  # noqa: E402

client = TestClient(app)
FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


db.init_db()
c = db.get_connection()


def pair(cid, closed, published, *, source="sprout", status="complete",
         mirror_only=False):
    """A ticket, its ClickUp mirror row, and (unless mirror_only) the real post.

    The two posts rows are bridged by post_key exactly as production does it —
    the ClickUp Live Link and the Sprout permalink are DIFFERENT URL FORMS of one
    post, which is the whole reason post_key exists.
    """
    key = "ig:" + cid
    c.execute("INSERT INTO content(content_id, origin, clickup_status, went_live_at) "
              "VALUES(?,'clickup',?,?)", (cid, status, closed))
    # The mirror: published_at == went_live_at, by construction.
    c.execute("INSERT INTO posts(post_id, content_id, platform, source, post_key, "
              "published_at) VALUES(?,?,'instagram','clickup',?,?)",
              ("cu_" + cid, cid, key, closed))
    if mirror_only:
        return
    c.execute("INSERT INTO posts(post_id, platform, source, post_key, published_at) "
              "VALUES(?,'instagram',?,?,?)", ("p_" + cid, source, key, published))


BASE = "2026-05-20T14:00:00+00:00"
pair("t_same", BASE, "2026-05-20T14:00:00+00:00")            #    0 min
pair("t_12", BASE, "2026-05-20T14:12:00+00:00")              #  +12 min
pair("t_before", BASE, "2026-05-20T13:50:00+00:00")          #  -10 min (post first)
pair("t_5h", BASE, "2026-05-20T19:00:00+00:00", source="air")  # +300 min
# EXCLUDED: a date-only went_live_at would read as midnight and manufacture a
# 14-hour lag for an afternoon post.
pair("t_dateonly", "2026-05-20", "2026-05-20T14:00:00+00:00")
# EXCLUDED: wrong status.
pair("t_rtp", BASE, "2026-05-20T14:05:00+00:00", status="ready to post")
# EXCLUDED, and the reason this file exists: a ticket with ONLY its mirror row.
# Joining on content_id would measure went_live_at against itself and report a
# perfect 0.0.
pair("t_mirror", BASE, None, mirror_only=True)
c.commit()
c.close()

r = client.get("/api/diag/ticket-post-lag").json()

print("scope — only what can honestly be measured:")
check("four measurable pairs; date-only, wrong-status and mirror-only are out",
      r["pairs"], 4)
check("NO measured row comes from the ClickUp mirror — that row's published_at IS\n"
      "        the ticket's went_live_at, so it would report a perfect 0.0 that means\n"
      "        nothing. This is the production bug the endpoint found in itself",
      "clickup" in r["by_source"], False)
check("...and the mirror-only ticket is COUNTED, not silently dropped: 'the\n"
      "        ticket is linked' and 'we can measure its lag' are different facts",
      r["self_paired_excluded"]["n"], 1)
check("the date-only exclusion holds too — midnight would have added a\n"
      "        fabricated 14-hour lag to the median", r["pairs"], 4)

print()
print("the distribution:")
check("three pairs inside A.I.R.'s 30-minute window — 0, +12 and -10 minutes;\n"
      "        the window is absolute, so a post that preceded the close still counts",
      r["within"]["within_30m"]["n"], 3)
check("...reported as a share, which IS the verdict",
      r["within"]["within_30m"]["share"], 0.75)
check("the buckets are cumulative — a wider one can never hold fewer",
      all(r["within"][f"within_{b}m"]["n"] >= r["within"][f"within_{a}m"]["n"]
          for a, b in zip((5, 15, 30, 60, 120), (15, 30, 60, 120, 360))), True)
check("everything lands inside the widest bucket",
      r["within"]["within_4320m"]["n"], r["pairs"])
check("the A.I.R. window is stated, so the comparison is explicit",
      r["air_window_minutes"], 30)

print()
print("direction is kept, not absorbed into an absolute value:")
check("one post went live BEFORE its ticket was closed — the expected order",
      r["post_published_BEFORE_ticket_closed"]["n"], 1)
check("...and the other direction is counted separately, because a schedule-and-\n"
      "        forget close is a different behaviour, not noise",
      r["post_published_AFTER_ticket_closed"]["n"], 3)
check("the two directions partition the sample",
      r["post_published_BEFORE_ticket_closed"]["n"]
      + r["post_published_AFTER_ticket_closed"]["n"], r["pairs"])

print()
print("per-corpus, because Sprout and A.I.R. need not behave alike:")
check("both corpora are broken out", sorted(r["by_source"]), ["air", "sprout"])
check("the A.I.R. pair is the 5-hour one and misses the window",
      r["by_source"]["air"]["share_within_30m"], 0.0)
check("the Sprout pairs are counted separately", r["by_source"]["sprout"]["n"], 3)

print()
print("an unmeasurable population says so instead of returning a fake zero:")
empty = client.get("/api/diag/ticket-post-lag?status=standby").json()
check("no pairs -> pairs 0", empty["pairs"], 0)
check("...with a note explaining WHY, not an empty distribution that reads as\n"
      "        'the signal never fires'", "note" in empty, True)

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)
