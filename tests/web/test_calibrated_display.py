"""The card must not claim a confidence the model has not earned.

THE MEASUREMENT (877 confirmed pairs, 2026-10-01). The card printed A.I.R.'s raw
p_approve as a percentage — `SUGGESTED 99%` — which any reader takes as "99%
likely right". What that bucket is actually worth:

    bucket      n      claims    actually right
    0.5-0.6     32     55.7%     53.1%
    0.7-0.8    110     75.7%     47.3%
    0.8-0.9    232     85.4%     47.0%
    0.9-1.0    115     93.2%     26.1%

Not merely miscalibrated — INVERTED at the top: 0.9-1.0 is less accurate than
0.3-0.4 (47.5%).

WHAT IS PINNED, and the second one is the subtle one:
  * the headline claim is the MEASURED rate, not the raw score;
  * a bucket with too few samples returns None and renders as "not measured",
    NEVER as a fallback to the raw score. A rate from n=4 is noise dressed as a
    measurement, which is the same crime committed at a different scale;
  * p_approve still ranks (this changes the claim, not the order), and the band
    is still A.I.R.'s own cut — no second threshold is introduced.

    ./.venv/bin/python tests/web/test_calibrated_display.py
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="caldisp_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")
os.environ["CLICKUP_API_TOKEN"] = ""
os.environ["CLICKUP_WORKSPACE_ID"] = ""
for _v in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
           "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT", "WRITE_ENABLED"):
    os.environ.pop(_v, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from ingest import crosspost_backfill as CB  # noqa: E402
from web import calibration as CAL  # noqa: E402
from web.api import app  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


print("the shipped curve is real and says what the backtest measured")
real = json.loads((ROOT / "data/calibration_curve.json").read_text())
# The 0.9-1.0 bucket's observation count, READ rather than pinned. It was the
# literal 75 and moved to 61 on an honest re-measure (907 tickets), failing on
# better data. What matters is that the number the UI shows IS the number in the
# file, so this reads the file.
curve_n_09 = next(r["n"] for r in real["curve"] if r["bucket"] == "0.9-1.0")
top = next(r for r in real["curve"] if r["bucket"] == "0.9-1.0")
check("the committed curve is in the repo, not just on the volume", bool(real["curve"]), True)
check("0.9-1.0 claims ~93%", round(top["predicted"], 2), 0.93)
# ⚠️ RE-MEASURED 2026-10-04 (clean single vintage). This file no longer pins the
# run that turned out to have measured nothing (the graded rows lacked
# eff_platform, so platform scoping never applied). The verified run puts the
# same bucket at 52%. The STALE number was being shown to a reviewer all day.
# THE PROPERTY, NOT THE DIGITS. This asserted 0.26 (the 2026-10-01 curve), then
# 0.52 (2026-10-03), and the clean 2026-10-04 run reads 0.5333 — each a correct
# measurement, each breaking a literal. What must stay true is the INVERSION:
# the top bucket claims ~93% and delivers far less, and delivers less than the
# 0.8-0.9 bucket below it.
check("...and is far below what it claims", top["empirical"] < top["predicted"] - 0.2, True)
_mid = next(r for r in real["curve"] if r["bucket"] == "0.8-0.9")
check("...and below the bucket beneath it — the inversion",
      top["empirical"] < _mid["empirical"], True)
check("it still OVERSTATES, by a lot", top["gap"] > 0.35, True)

print("a well-sampled bucket reports its MEASURED rate")
m = CAL.measured(0.99)
check("0.99 maps to the 0.9-1.0 bucket", m["bucket"], "0.9-1.0")
check("and reports the measured rate, not the 99% claim",
      (round(m["rate"], 4) == round(top["empirical"], 4)) and m["rate"] < 0.9, True)
check("with its sample size, so a reviewer can weigh it", m["n"], curve_n_09)

# THE INVERSION SURVIVES, and the reviewer should know: an extremely confident
# card is LESS reliable than a merely confident one.
_curve = {r["bucket"]: r for r in real["curve"] if r["n"] >= 30}
check("0.8-0.9 (75%) beats 0.9-1.0 (52%)",
      _curve["0.8-0.9"]["empirical"] > _curve["0.9-1.0"]["empirical"], True)

print("an UNDER-SAMPLED bucket says nothing rather than guessing")
CAL.reset_cache()
thin = TMP / "thin.json"
thin.write_text(json.dumps({"generated_at": "2026-10-01", "curve": [
    {"bucket": "0.9-1.0", "n": 4, "predicted": 0.93, "empirical": 1.0, "gap": -0.07}]}))
os.environ["CALIBRATION_CURVE_PATH"] = str(thin)
CAL.reset_cache()
check("n=4 is not a measurement", CAL.measured(0.99), None)
check("MIN_N is the guard", CAL.MIN_N >= 30, True)

print("a missing curve degrades to silence, never to the raw score")
os.environ["CALIBRATION_CURVE_PATH"] = str(TMP / "nope.json")
CAL.reset_cache()
check("no file -> None", CAL.measured(0.99), None)
check("status says so plainly", CAL.status()["available"], False)
os.environ.pop("CALIBRATION_CURVE_PATH", None)
CAL.reset_cache()

print("the API carries the measured rate next to the score")
db.init_db()
c = db.get_connection()
c.execute("INSERT INTO content(content_id, origin, pipeline, clickup_status, title, title_hook, "
          "platform, date_done, clickup_task_id) VALUES('t_c','clickup','main','complete',"
          "'T','hook','facebook','2026-06-08','TK')")
c.commit()
CB.emit_suggestions([{
    "content_id": "t_c", "permalink": "https://www.facebook.com/reel/9",
    "platform": "facebook", "lineage_id": 1, "lineage_source": "manual_merge",
    "lineage_confidence": 1.0, "anchor_permalink": "https://www.instagram.com/p/A/",
    "delta_seconds": 5, "native_post_id": "9", "caption": "cap", "handle": "founderhq",
    "post_type": "reel", "thumbnail_url": "https://t/9.jpg",
    "published_at": "2026-06-08T12:00:00+00:00", "p_approve": 0.97, "tau": 0.8,
    "breakdown_air": {"unified": 0.9}}], c)
r = TestClient(app).get("/api/suggestions/queue?view=pending")
cand = r.json()["groups"][0]["candidates"][0]
check("score is unchanged (it still ranks)", cand["score"], 0.97)
check("measured_rate is the 0.9-1.0 reality",
      round(cand["measured_rate"], 4), round(top["empirical"], 4))
check("sample size travels with it", cand["measured_n"], curve_n_09)
check("the response carries provenance", r.json()["calibration"]["available"], True)

print("the UI claims the measured rate, and says what it means")
src = (ROOT / "web/ui-next/screens-suggestions.jsx").read_text()
code = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
code = re.sub(r"^\s*//.*$", "", code, flags=re.M)
check("the chip shows the measured rate", "sugMeasured(p)" in code, True)
check("the badge no longer prints the raw score",
      'SUGGESTED ${sugPct(g.best_score)}' in code, False)
# The modal label became "Confidence" when the card collapsed to ONE number
# (operator, 2026-10-03: "a matched pair is both 26% confidence and 99%
# confidence?"). The raw p_approve is no longer rendered beside it.
check("the affirm modal shows it too (last stop before a ClickUp write)",
      "Confidence" in code, True)
check("...and does NOT also print the raw score",
      "p_approve {sugPct(plan.score)}" in code, False)
check("a missing measurement reads as absence",
      "confidence not yet measured" in code, True)
check("the tooltip states the definition, so the number is not naked",
      "counts as a miss" in code, True)
check("p_approve is still shown as provenance", "p_approve" in code, True)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)
