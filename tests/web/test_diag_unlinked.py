"""Unlinked-ticket diagnostics (web/diag_unlinked.py).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_diag_unlinked.py

Proves the four things this endpoint exists to get right:

  1. POPULATION PARITY — the unlinked set is exactly the credited content the
     canonical matcher does not link. A ticket whose Live Link joins a
     metric-bearing Sprout post must NOT appear; one whose link joins nothing
     must.
  2. THE SPLIT — `absent` (no Live Link) and `present_unresolved` (a Live Link
     that did not join) are distinguished, because they are different work.
  3. THE DIAGNOSIS — each `present_unresolved` row carries WHY: post_key
     abstained (opaque FB forms), no Sprout post carries the key, or the post
     exists but has no metrics row. Conflating these is how the pfbid debt hid.
  4. SUMMARY HONESTY — summary counts cover the whole population and do not move
     when `limit`/`offset`/filters narrow the returned rows. A paged diagnostic
     that pages its own totals is worse than no diagnostic.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="diag_unlinked_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ.setdefault("SESSION_SECRET", "test-secret-never-real")
os.environ.setdefault("KLIPER_DISABLE_AUTH", "1")

from db import db  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


# --------------------------------------------------------------------------- #
# Fixture: one editor, six tickets spanning every state we care about.
# --------------------------------------------------------------------------- #
from datetime import date, datetime, timedelta, timezone  # noqa: E402

# UTC, NOT date.today(). The endpoint ages rows against
# `datetime.now(timezone.utc).date()` (web/diag_unlinked.py:157) — as does every
# other date in this codebase. A local-time fixture agrees with it only when the
# machine happens to run on UTC.
#
# Caught 2026-08-24 on a US-Eastern (UTC-4) laptop at 21:05 local = 01:05 UTC:
# the fixture stamped 2026-08-23, the endpoint aged against 2026-08-24, and
# `age_days` came back 1 where the test asserts 0. The bug is live for four hours
# every day (20:00-24:00 Eastern) and is INVISIBLE on a UTC machine, which is why
# CI-less repos hide it and a developer laptop finds it.
_TODAY = datetime.now(timezone.utc).date().isoformat()
db.init_db()
conn = db.get_connection()

conn.execute("INSERT INTO people (person_id, display_name, active) VALUES ('p1','Test Editor',1)")

TICKETS = [
    # (content_id, task, status, platform, date_done, drive_url, asset_type)
    ("clickup:t_linked",   "t_linked",   "complete", "instagram", "2026-06-01", "https://drive.google.com/d/a", "carousel"),
    ("clickup:t_absent",   "t_absent",   "complete", "instagram", "2026-06-02", "https://drive.google.com/d/b", "static"),
    ("clickup:t_abstain",  "t_abstain",  "complete", "facebook",  "2026-06-03", "https://drive.google.com/d/c", "video"),
    ("clickup:t_nopost",   "t_nopost",   "complete", "instagram", "2026-02-04", None,                           None),
    ("clickup:t_nometric", "t_nometric", "ready to post", "instagram", "2026-06-05", "https://drive.google.com/d/e", "video"),
    # A ready-to-post ticket dated TODAY: genuinely awaiting publication, so it is
    # not a target at any staleness threshold. Dated dynamically so the fixture
    # cannot rot into staleness as the calendar moves.
    ("clickup:t_fresh_rtp", "t_fresh_rtp", "ready to post", "instagram", _TODAY, "https://drive.google.com/d/f", "video"),
]
for cid, task, status, plat, dd, drive, atype in TICKETS:
    conn.execute(
        "INSERT INTO content (content_id, title, clickup_task_id, clickup_url, clickup_status,"
        " pipeline, origin, platform, date_done, went_live_at, source_drive_url, asset_type,"
        " title_platform, title_hook)"
        " VALUES (?,?,?,?,?, 'main','clickup', ?,?,?,?,?, ?,?)",
        (cid, f"[IG] {task}", task, f"https://app.clickup.com/t/{task}", status,
         plat, dd, (dd + "T12:00:00Z") if dd else None, drive, atype, plat, task),
    )
    conn.execute("INSERT INTO credits (content_id, person_id, role) VALUES (?, 'p1', 'editor')", (cid,))

# Sprout side. Two real published posts; only the first carries metrics.
# posts.content_id is an FK, so each Sprout post needs its companion content row
# (ingest/sprout.py mints these as `sprout:<guid>`; content.title IS the caption).
for _cid, _cap in (("sprout:111", "caption one"), ("sprout:555", "caption five")):
    conn.execute(
        "INSERT INTO content (content_id, title, pipeline, origin, permalink_missing)"
        " VALUES (?,?, 'main','sprout', 0)",
        (_cid, _cap),
    )
conn.execute(
    "INSERT INTO posts (post_id, content_id, platform, handle, post_format, permalink,"
    " native_post_id, source, published_at)"
    " VALUES ('instagram:igmed:111','sprout:111','instagram','Founder Pr-I-Me','INSTAGRAM_MEDIA',"
    " 'https://www.instagram.com/p/AAAAAAAAAAA/','111','sprout','2026-06-01T12:00:00Z')"
)
conn.execute(
    "INSERT INTO posts (post_id, content_id, platform, handle, post_format, permalink,"
    " native_post_id, source, published_at)"
    " VALUES ('instagram:igmed:555','sprout:555','instagram','Founder Pr-I-Me','INSTAGRAM_MEDIA',"
    " 'https://www.instagram.com/p/EEEEEEEEEEE/','555','sprout','2026-06-05T12:00:00Z')"
)
conn.execute(
    "INSERT INTO post_metrics (post_id, captured_at, source_system, views, impressions)"
    " VALUES ('instagram:igmed:111','2026-06-02','sprout', 10, 10)"
)

# ClickUp-side Live Link rows (created only when a ticket has a link).
LINKS = [
    # t_linked: a well-formed IG link that DOES join a metric-bearing post.
    ("instagram:aaaa", "clickup:t_linked", "instagram", "https://www.instagram.com/p/AAAAAAAAAAA/"),
    # t_abstain: an opaque FB pfbid — post_key() abstains by design.
    ("facebook:cccc", "clickup:t_abstain", "facebook",
     "https://www.facebook.com/permalink/pfbid0vqcxxpizcihxyghx/"),
    # t_nopost: well-formed key, but no Sprout post carries it (pre-ingest-floor).
    ("instagram:dddd", "clickup:t_nopost", "instagram", "https://www.instagram.com/p/DDDDDDDDDDD/"),
    # t_nometric: the Sprout post EXISTS but has no metrics row.
    ("instagram:eeee", "clickup:t_nometric", "instagram", "https://www.instagram.com/p/EEEEEEEEEEE/"),
]
for pid, cid, plat, perma in LINKS:
    conn.execute(
        "INSERT INTO posts (post_id, content_id, platform, handle_type, permalink, source,"
        " post_state, published_at) VALUES (?,?,?, 'main', ?, 'clickup','published','2026-06-01T12:00:00Z')",
        (pid, cid, plat, perma),
    )
conn.commit()
conn.close()

# --------------------------------------------------------------------------- #
from fastapi.testclient import TestClient  # noqa: E402
from web import api  # noqa: E402

client = TestClient(api.app)
res = client.get("/api/diag/unlinked?limit=100")
check("endpoint responds 200", res.status_code, 200)
body = res.json()
rows = {r["content_id"]: r for r in body["rows"]}
summary = body["summary"]

print("population parity:")
check("linked ticket is excluded", "clickup:t_linked" in rows, False)
check("unlinked total", summary["unlinked_total"], 5)
check("all five unlinked returned", len(rows), 5)

print("the absent / present_unresolved split:")
check("no Live Link -> absent", rows["clickup:t_absent"]["link_state"], "absent")
check("pfbid link -> present_unresolved", rows["clickup:t_abstain"]["link_state"], "present_unresolved")
check("absent count", summary["by_link_state"].get("absent"), 2)
check("present_unresolved count", summary["by_link_state"].get("present_unresolved"), 3)

print("per-row diagnosis:")
check("opaque FB form -> key_abstained", rows["clickup:t_abstain"]["link_reason"], "key_abstained")
check("key with no Sprout row -> no_sprout_post", rows["clickup:t_nopost"]["link_reason"], "no_sprout_post")
check("post without metrics -> sprout_post_without_metrics",
      rows["clickup:t_nometric"]["link_reason"], "sprout_post_without_metrics")
check("no link -> no_link", rows["clickup:t_absent"]["link_reason"], "no_link")
check("post_key abstains on pfbid", rows["clickup:t_abstain"]["link_key"], None)
check("post_key resolves a clean IG link", rows["clickup:t_nopost"]["link_key"], "ig:DDDDDDDDDDD")

print("metadata the worklist withholds is present:")
check("platform returned", rows["clickup:t_abstain"]["platform"], "facebook")
check("date_done returned", rows["clickup:t_absent"]["date_done"], "2026-06-02")
check("went_live_at returned", rows["clickup:t_absent"]["went_live_at"], "2026-06-02T12:00:00Z")
check("asset_type returned", rows["clickup:t_absent"]["asset_type"], "static")
check("drive asset flag", rows["clickup:t_nopost"]["has_drive_asset"], False)
check("editor attributed", rows["clickup:t_absent"]["editors"], "Test Editor")

print("three target tiers — recovery, inference, and neither:")
check("published-status total", summary["published_status_total"], 3)
check("complete -> published tier", rows["clickup:t_absent"]["target_tier"], "published")
# t_nometric is ready-to-post and months old: probably published, never marked
# complete. A match there carries TWO claims (which post, and that it published),
# so it gets its own tier and its own bar — never folded in with `complete`.
check("months-old ready-to-post -> stale_rtp tier",
      rows["clickup:t_nometric"]["target_tier"], "stale_rtp")
check("today's ready-to-post -> not_a_target",
      rows["clickup:t_fresh_rtp"]["target_tier"], "not_a_target")
check("fresh RTP is not a match target", rows["clickup:t_fresh_rtp"]["match_target"], False)
check("stale RTP counted", summary["stale_ready_to_post_total"], 1)
check("tier tally", summary["by_target_tier"].get("published"), 3)

print("staleness threshold is a parameter, not a constant:")
never_stale = client.get("/api/diag/unlinked?stale_days=99999&limit=100").json()
check("no RTP is stale at an absurd threshold",
      never_stale["summary"]["stale_ready_to_post_total"], 0)
check("age is measured, not guessed",
      rows["clickup:t_fresh_rtp"]["age_days"], 0)

print("summary is whole-population, not paged:")
narrowed = client.get("/api/diag/unlinked?limit=1&status=complete").json()
check("rows respect the limit", len(narrowed["rows"]), 1)
check("filtered_count reflects the filter", narrowed["filtered_count"], 3)
check("unlinked_total unchanged by paging", narrowed["summary"]["unlinked_total"], 5)
check("by_link_state unchanged by paging",
      narrowed["summary"]["by_link_state"].get("present_unresolved"), 3)

print("filters:")
only_absent = client.get("/api/diag/unlinked?link_state=absent&limit=100").json()
check("link_state filter", sorted(r["content_id"] for r in only_absent["rows"]),
      ["clickup:t_absent", "clickup:t_fresh_rtp"])
fb = client.get("/api/diag/unlinked?platform=facebook&limit=100").json()
check("platform filter", [r["content_id"] for r in fb["rows"]], ["clickup:t_abstain"])

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)
