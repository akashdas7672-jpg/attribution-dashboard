"""Tests for scripts/merge_metrics.py — the hosted-Sprout-snapshot pull-merge.

Builds a "hosted" DB and a "local" DB, extracts the hosted-only sprout snapshots
(with the posts/content they reference) since the local max, applies to local, and
asserts: the newer days land, the referenced post/content FK parents come along,
local rows are untouched, non-sprout / not-newer rows are excluded, and re-apply
is idempotent. No network. Run: ./.venv/bin/python tests/scripts/test_merge_metrics.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from scripts import merge_metrics  # noqa: E402

FAILURES = []


def check(name, got, want):
    if got != want:
        FAILURES.append(f"{name}: got {got!r}, want {want!r}")


def _fresh_db(path):
    os.environ["ATTRIBUTION_DB_PATH"] = str(path)
    import importlib
    from db import db as _db
    importlib.reload(_db)          # rebind get_db_path() to this path
    merge_metrics.db = _db         # the module cached `from db import db`
    _db.init_db()
    return _db.get_connection()


def _post(conn, pid, cid, plat="facebook"):
    conn.execute("INSERT OR IGNORE INTO content(content_id, origin) VALUES(?, 'sprout')", (cid,))
    conn.execute("INSERT OR IGNORE INTO posts(post_id, content_id, platform, source) "
                 "VALUES(?,?,?, 'sprout')", (pid, cid, plat))


def _metric(conn, pid, day, views, src="sprout"):
    conn.execute("INSERT OR REPLACE INTO post_metrics(post_id, captured_at, source_system, views) "
                 "VALUES(?,?,?,?)", (pid, day, src, views))


TMP = Path(tempfile.mkdtemp(prefix="mm_"))

# ---- HOSTED db: two posts, snapshots across several days + a non-sprout row ----
hosted = _fresh_db(TMP / "hosted.db")
_post(hosted, "facebook:a", "sprout:a")
_post(hosted, "facebook:b", "sprout:b")          # b is HOSTED-ONLY (local won't have it)
_metric(hosted, "facebook:a", "2026-07-08T00:00:00+00:00", 100)
_metric(hosted, "facebook:a", "2026-07-09T00:00:00+00:00", 140)  # newer than local max
_metric(hosted, "facebook:a", "2026-07-10T00:00:00+00:00", 175)  # newer
_metric(hosted, "facebook:b", "2026-07-10T00:00:00+00:00", 60)   # newer + hosted-only post
_metric(hosted, "facebook:a", "2026-07-10T00:00:00+00:00", 999, src="meta")  # not sprout
hosted.commit()

# extract everything newer than the local max (2026-07-08)
LOCAL_MAX = "2026-07-08T00:00:00+00:00"
payload = merge_metrics.extract(hosted, LOCAL_MAX)
hosted.close()

metric_days = sorted({r[payload["metrics"]["columns"].index("captured_at")][:10]
                      for r in payload["metrics"]["rows"]})
# '>=' includes the boundary day (07-08) — the fix for the review's data-loss finding;
# apply's INSERT OR IGNORE makes the already-held boundary rows harmless no-ops.
check("extract: sprout rows AT-OR-AFTER since", metric_days,
      ["2026-07-08", "2026-07-09", "2026-07-10"])
srcs = {r[payload["metrics"]["columns"].index("source_system")] for r in payload["metrics"]["rows"]}
check("extract: excludes non-sprout source", srcs, {"sprout"})
check("extract: carries referenced posts", len(payload["posts"]["rows"]), 2)  # a and b
check("extract: carries referenced content", len(payload["content"]["rows"]), 2)

# ---- LOCAL db: has post a and its 07-08 snapshot only; NOT post b -------------
local = _fresh_db(TMP / "local.db")
_post(local, "facebook:a", "sprout:a")
_metric(local, "facebook:a", "2026-07-08T00:00:00+00:00", 100)
# a pre-existing LOCAL-ONLY sprout row that the merge must never touch
_metric(local, "facebook:a", "2026-07-07T00:00:00+00:00", 80)
local.commit()

summary = merge_metrics.apply(local, payload)
check("apply: 3 new metric rows inserted", summary["metrics_inserted"], 3)  # a@09, a@10, b@10
check("apply: hosted-only post b inserted", summary["posts_inserted"], 1)
check("apply: hosted-only content b inserted", summary["content_inserted"], 1)

# local now has a's full history + b, and its own 07-07 row is intact
days_a = [r[0] for r in local.execute(
    "SELECT substr(captured_at,1,10) FROM post_metrics WHERE post_id='facebook:a' "
    "AND source_system='sprout' ORDER BY 1")]
check("local a: own history preserved + merged", days_a,
      ["2026-07-07", "2026-07-08", "2026-07-09", "2026-07-10"])
check("local: hosted-only post b now present",
      local.execute("SELECT views FROM post_metrics WHERE post_id='facebook:b'").fetchone()[0], 60)
check("local a@08 value untouched (local kept)",
      local.execute("SELECT views FROM post_metrics WHERE post_id='facebook:a' "
                    "AND captured_at LIKE '2026-07-08%'").fetchone()[0], 100)

# ---- idempotent re-apply: nothing new lands ----------------------------------
again = merge_metrics.apply(local, payload)
check("re-apply inserts nothing (append-only, PK-keyed)",
      (again["metrics_inserted"], again["posts_inserted"], again["content_inserted"]), (0, 0, 0))
local.close()

# ---- BOUNDARY DAY (adversarial-review finding): a container-only post at EXACTLY
#      the local max captured_at must be pulled, not dropped by a strict '>' -------
hb = _fresh_db(TMP / "hb.db")
_post(hb, "facebook:a", "sprout:a")
_post(hb, "facebook:c", "sprout:c")               # container-only post
_metric(hb, "facebook:a", "2026-07-08T00:00:00+00:00", 100)  # both sides hold this key
_metric(hb, "facebook:c", "2026-07-08T00:00:00+00:00", 55)   # container-ONLY, at the boundary day
hb.commit()
bpayload = merge_metrics.extract(hb, "2026-07-08T00:00:00+00:00")  # since == the boundary day
hb.close()
lb = _fresh_db(TMP / "lb.db")
_post(lb, "facebook:a", "sprout:a")
_metric(lb, "facebook:a", "2026-07-08T00:00:00+00:00", 100)  # Mac already has a@08
lb.commit()
bsum = merge_metrics.apply(lb, bpayload)
check("boundary: container-only row at the since-day IS recovered",
      lb.execute("SELECT views FROM post_metrics WHERE post_id='facebook:c'").fetchone()[0], 55)
check("boundary: shared key at the since-day keeps the LOCAL value (INSERT OR IGNORE)",
      lb.execute("SELECT views FROM post_metrics WHERE post_id='facebook:a'").fetchone()[0], 100)
lb.close()

# ---- empty delta: since strictly AFTER the hosted max -> nothing to pull ------
# (with '>=', a since AT the max still re-pulls that day by design; the genuinely
#  empty case is local ahead of / level-beyond hosted, i.e. since > hosted max.)
h2 = _fresh_db(TMP / "hosted2.db")
_post(h2, "facebook:a", "sprout:a")
_metric(h2, "facebook:a", "2026-07-08T00:00:00+00:00", 100)
h2.commit()
empty = merge_metrics.extract(h2, "2026-07-09T00:00:00+00:00")
h2.close()
check("empty delta (since past max) -> no metric rows", empty["metrics"]["rows"], [])

if FAILURES:
    print(f"FAIL ({len(FAILURES)}):")
    for f in FAILURES:
        print("  -", f)
    sys.exit(1)
print("OK — extract bounds by since+source, carries FK parents; apply is insert-only + idempotent")
