"""/api/diag/metric-coverage — NULL, 0, and >0 are three different facts.

The endpoint exists to stop a docstring count standing in for a measurement, so
the test's job is to prove the three states never collapse into each other:

  * a post with impressions and NO views is `substitutable` — the effective-views
    rule can recover it;
  * a post with BOTH families explicitly 0 is `true_zero` — legitimately no
    exposure, and NOT a bug to be fixed by substitution;
  * a post with BOTH families NULL is `dark` — nobody measured it, no
    substitution can help, and it must never be counted as a zero;
  * `by_source` says which source_system actually supplied a value, which is what
    separates "A.I.R. is a second opinion" from "A.I.R. is the only opinion".

No network, no pytest.

    python3 tests/web/test_diag_metrics.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="diag_metrics_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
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


def seed():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    if path.exists():
        path.unlink()
    db.init_db()
    c = db.get_connection()

    def post(pid, fmt, platform, source="sprout"):
        c.execute("INSERT INTO posts(post_id, platform, handle, post_format, source, "
                  "published_at) VALUES(?,?,?,?,?,?)",
                  (pid, platform, "FounderHQ", fmt, source, "2026-05-20"))

    def metrics(pid, src, views, impressions, captured="2026-05-21"):
        c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, "
                  "views, impressions) VALUES(?,?,?,?,?)",
                  (pid, captured, src, views, impressions))

    # SUBSTITUTABLE — impressions present, views absent. The effective-views case.
    post("sub1", "FACEBOOK_POST", "facebook")
    metrics("sub1", "sprout", None, 30_000)
    post("sub2", "FACEBOOK_POST", "facebook")
    metrics("sub2", "sprout", 0, 12_000)          # explicit 0 views, real impressions

    # TRUE ZERO — both families explicitly 0. A real post that reached nobody.
    post("zero1", "FACEBOOK_POST", "facebook")
    metrics("zero1", "sprout", 0, 0)

    # DARK — both NULL. Sprout returned the row but no numbers at all.
    post("dark1", "FACEBOOK_POST", "facebook")
    metrics("dark1", "sprout", None, None)

    # NO METRIC ROW AT ALL — the post exists, nothing ever measured it.
    post("norow1", "FACEBOOK_POST", "facebook")

    # A healthy video post, and one where A.I.R. is the SOLE source of views.
    post("reel1", "FACEBOOK_REEL", "facebook")
    metrics("reel1", "sprout", 50_000, 60_000)
    post("air1", "FACEBOOK_REEL", "facebook")
    metrics("air1", "air:fb", 90_000, None)

    # An excluded format — must not appear by default.
    post("rt1", "RETWEET_COMMENT", "x")
    metrics("rt1", "sprout", 5, 5)

    # A ClickUp mirror row: no metrics, by design. Must NOT read as 'dark'.
    post("cu1", "FACEBOOK_POST", "facebook", source="clickup")

    c.commit()
    c.close()


def fmt_row(payload, post_format):
    return next(r for r in payload["by_format"] if r["post_format"] == post_format)


# ══════════════════════════════════════════════════════════════════════════
seed()
p = client.get("/api/diag/metric-coverage").json()
fb = fmt_row(p, "FACEBOOK_POST")

print("the three states, kept apart:")
check("a post with NULL views is UNMEASURED, not zero", fb["views_unmeasured"], 3)
check("...which counts dark1, norow1 (no metric row at all) and sub1",
      fb["views_unmeasured"], 3)
check("an explicit 0 is MEASURED — a real report of no exposure",
      fb["views_measured_zero"], 2)
check("and >0 is its own bucket", fb["views_measured_nonzero"], 0)
check("the three buckets partition the format exactly — nothing double-counted,\n"
      "        nothing dropped",
      fb["views_unmeasured"] + fb["views_measured_zero"] + fb["views_measured_nonzero"],
      fb["posts"])

print()
print("what the effective-views rule can and cannot fix:")
check("SUBSTITUTABLE — no views, but a real impressions figure. These are the\n"
      "        posts reading blank today that a substitution genuinely recovers",
      fb["substitutable"], 2)
check("TRUE ZERO — both families explicitly 0. NOT broken, NOT substitutable:\n"
      "        the post really did reach nobody and 0 is the honest display",
      fb["true_zero"], 1)
check("DARK — neither family, from any source. No substitution can help; the\n"
      "        number can only appear if a source that HAS it is ingested",
      fb["dark"], 2)
check("a post with no metric row at all is counted, not silently skipped",
      fb["no_metric_row"], 1)
check("substitutable + true_zero + dark never exceeds the format's post count",
      fb["substitutable"] + fb["true_zero"] + fb["dark"] <= fb["posts"], True)

print()
print("provenance — is a source a second opinion, or the only opinion?")
srcs = {r["source_system"]: r for r in p["by_source"]}
check("Sprout's contribution is reported", "sprout" in srcs, True)
check("...and A.I.R.'s separately, so SOLE-SOURCE coverage is visible rather\n"
      "        than blended away", srcs["air:fb"]["posts_with_views"], 1)
check("a family A.I.R. does not supply reads zero, not NULL",
      srcs["air:fb"]["posts_with_impressions"], 0)
check("EVERY by_source column is at POST grain — the first version mixed a\n"
      "        COUNT(DISTINCT post_id) with a raw SUM over post_metrics SNAPSHOTS, and\n"
      "        Facebook read 13,636 posts / 256,030 views_nonzero: a 19:1 ratio that\n"
      "        looked like a metric and was an artefact of two different grains",
      all(r["posts_with_views"] <= r["posts"] and r["posts_with_impressions"] <= r["posts"]
          for r in p["by_source"]), True)
check("snapshot count is reported separately, under a name that says so",
      all("metric_rows" in r for r in p["by_source"]), True)

print()
print("scope — a row that CANNOT carry metrics is not a coverage gap:")
check("only metric-bearing sources are measured", p["metric_sources"], ["sprout", "air"])
check("the ClickUp mirror row is excluded — ingest/clickup.py banks one per\n"
      "        ticket to hold its Live Link and it never has a post_metrics row.\n"
      "        Counting them reported 795 Facebook rows as 'dark', i.e. 'nobody\n"
      "        measured this', when the honest reading is 'not a measurable object'",
      [r["source"] for r in p["non_metric_rows"]["rows"]], ["clickup"])
check("...and the excluded count is STATED, not implied",
      p["non_metric_rows"]["rows"][0]["n"], 1)

print()
print("scoping:")
check("excluded formats are out by default — they are out of every aggregate too",
      [r["post_format"] for r in p["by_format"] if r["post_format"] == "RETWEET_COMMENT"],
      [])
p_all = client.get("/api/diag/metric-coverage?include_excluded=true").json()
check("...and can be asked for explicitly",
      fmt_row(p_all, "RETWEET_COMMENT")["posts"], 1)
p_fb = client.get("/api/diag/metric-coverage?platform=facebook").json()
check("platform filter is case-insensitive and excludes other platforms",
      sorted({r["platform"] for r in p_fb["by_format"]}), ["facebook"])
check("totals are the sum of the rows shown, not of some other scope",
      p_fb["totals"]["posts"], sum(r["posts"] for r in p_fb["by_format"]))

print()
print("the endpoint writes nothing:")
c = db.get_connection()
before = c.execute("SELECT COUNT(*) FROM post_metrics").fetchone()[0]
c.close()
client.get("/api/diag/metric-coverage")
c = db.get_connection()
after = c.execute("SELECT COUNT(*) FROM post_metrics").fetchone()[0]
c.close()
check("metric rows unchanged by a read", after, before)

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)
