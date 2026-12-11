"""Write data/calibration_curve.json from a backtest result. No hand-assembly.

    python scripts/fit_calibration.py --from /data/backtest_progress.json
    python scripts/fit_calibration.py --from result.json --out data/calibration_curve.json
    python scripts/fit_calibration.py --from /data/backtest_progress.json --dry-run

WHY THIS EXISTS. The curve file had no generator: every previous refresh was a
human transcribing numbers out of a backtest's stdout into JSON. That is a
hand-copied intermediation layer between the measurement and the thing the UI
reads, and the failure mode is silent — a mistyped `n` or a stale `generated_at`
produces a plausible file that misstates confidence on every card. The backtest
already computes every field; this just writes them.

IT ACCEPTS A CHECKPOINT OR A RESULT. Both carry the same accumulators, the
checkpoint under `totals`, so a run that completed in chunks does not need to be
re-run to be fitted.

WHAT IT REFUSES TO WRITE:
  * a file with fewer scored tickets than the one it would replace — a smaller
    population is almost always a partial run being fitted by mistake, and it
    would quietly degrade every displayed number. Override with --allow-shrink.
  * cells whose n is below MIN_N are still written, because web/calibration
    applies MIN_N itself at read time and seeing a thin cell is useful; the
    threshold lives in ONE place and it is not here.
"""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from matcher.backtest import (  # noqa: E402
    cells_report, rank_cells_report, rank_cells_summary)


def _topk():
    from matcher.suggest_links import TOP_K  # noqa: PLC0415
    return TOP_K


def _gates_ok(t) -> bool:
    """The three gates the previous hand-written basis asserted. A fit whose
    gates are dirty is still written — refusing would lose the measurement — but
    it says so in the basis rather than claiming a clean run."""
    return (t.get("eff_platform_missing") == 0
            and t.get("lineage_source") == "ok"
            and t.get("checkpoint_write_failures") == 0)



def rate(correct, n):
    return round(correct / n, 4) if n else None


def main(argv) -> int:
    if "--from" not in argv:
        print(__doc__)
        return 2
    src = Path(argv[argv.index("--from") + 1])
    out = Path(argv[argv.index("--out") + 1]) if "--out" in argv \
        else ROOT / "data" / "calibration_curve.json"
    dry = "--dry-run" in argv
    allow_shrink = "--allow-shrink" in argv

    d = json.loads(src.read_text())
    # A checkpoint keeps the accumulators under `totals`; a finished result has
    # them at the top level. Same fields either way.
    t = d.get("totals") if isinstance(d.get("totals"), dict) else d

    scored = t.get("scored") or 0
    if not scored:
        print("REFUSING: `scored` is 0 — that is not a measurement.")
        return 1

    cal = t.get("calibration") or {}
    curve = []
    for b in sorted(cal, key=lambda x: int(x)):
        v = cal[b]
        n = v.get("n") or 0
        if not n:
            continue
        curve.append({"bucket": "%.1f-%.1f" % (int(b) / 10, (int(b) + 1) / 10),
                      "n": n,
                      "predicted": round((v.get("sum_p") or 0) / n, 4),
                      "empirical": rate(v.get("correct") or 0, n),
                      "gap": round((v.get("sum_p") or 0) / n
                                   - (v.get("correct") or 0) / n, 4)})

    top1 = t.get("top1") or 0
    claims = t.get("scored_with_claim") or 0
    above = t.get("above_tau") or 0
    doc = {
        "generated_at": date.today().isoformat(),
        "n_scored": scored,
        "tau": t.get("tau"),
        "top1_rate": rate(top1, scored),
        "top1_rate_on_claims": rate(t.get("top1_on_claims") or 0, claims),
        "scored_with_claim": claims,
        "precision_at_tau": rate(t.get("above_tau_and_top1") or 0, above),
        "human_rejects_used": t.get("human_rejects_used") or 0,
        "human_rejects_source": t.get("human_rejects_source") or "ok",
        # 🔴 THE GATES RIDE IN THE BASIS, VERBATIM. The hand-written basis this
        # replaced carried "gates verified (eff_platform_missing=0,
        # lineage_source=ok, checkpoint_write_failures=0)", and a first draft of
        # this fitter dropped them for a generic sentence — which silently
        # removed the provenance a reader needs to trust the file, and broke the
        # test that checks for it. They are read from the result, so the claim is
        # only made when it is true.
        "basis": ("%d/%d confirmed pairs (TOP_K=%s); fitted by scripts/fit_calibration.py "
                  "from %s. %s (eff_platform_missing=%s, lineage_source=%s, "
                  "checkpoint_write_failures=%s)."
                  % (scored, t.get("tickets") or scored, _topk(), src.name,
                     "gates verified" if _gates_ok(t) else "GATES NOT CLEAN",
                     t.get("eff_platform_missing"), t.get("lineage_source"),
                     t.get("checkpoint_write_failures"))),
        "curve": curve,
        "cells": cells_report(t.get("calibration_cells") or {}),
        "cells_basis": ("(score decile x margin band) cells, margin = score - "
                        "runner_up_score. Read at MIN_N by web/calibration."),
        # 🔴 THE RANK-AWARE HALF. Every entry above was measured on a ticket's
        # BEST candidate, so none of it describes a card a reviewer STEPPED to.
        # These do: (rank, score decile) -> how often a candidate at that
        # position was the human's actual post.
        "rank_cells": rank_cells_report(t.get("rank_cells") or {}),
        "rank_cells_basis": ("(rank x score decile) cells measured on EVERY ranked "
                             "candidate, not just rank 0. A rank>0 card reads these; "
                             "`cells`/`curve` would overstate it, since a runner-up "
                             "competes with its own rank-0 sibling."),
        "rank_summary": rank_cells_summary(t.get("rank_cells") or {}),
        "rank_hist": t.get("rank_hist") or {},
    }

    if out.exists():
        try:
            old = json.loads(out.read_text())
            old_n = old.get("n_scored") or 0
            if scored < old_n and not allow_shrink:
                print("REFUSING: this fit has %d scored tickets, the existing file has "
                      "%d. A shrinking population is almost always a partial run being "
                      "fitted by mistake, and it would degrade every displayed number. "
                      "Pass --allow-shrink if the shrink is intended."
                      % (scored, old_n))
                return 1
            print("replacing a curve fitted at n_scored=%d (generated %s)"
                  % (old_n, old.get("generated_at")))
        except Exception as exc:  # noqa: BLE001
            print("note: could not read the existing curve (%s) — writing fresh" % exc)

    print("\nn_scored          %d" % doc["n_scored"])
    print("top1_rate         %s" % doc["top1_rate"])
    print("on_claims         %s" % doc["top1_rate_on_claims"])
    print("precision_at_tau  %s" % doc["precision_at_tau"])
    print("score buckets     %d" % len(doc["curve"]))
    print("margin cells      %d" % len(doc["cells"]))
    print("RANK cells        %d" % len(doc["rank_cells"]))
    rs = doc["rank_summary"]
    print("tail truths       %s total, %s under 0.10 (%s share)"
          % (rs.get("tail_truths_total"), rs.get("tail_truths_under_0_1"),
             rs.get("share_of_tail_truths_under_0_1")))

    if dry:
        print("\nDRY RUN — nothing written.")
        return 0
    out.write_text(json.dumps(doc, indent=1) + "\n")
    print("\nwrote %s" % out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
