"""BSU Cue v0 — render the sample cards for human review.

    ./.venv/bin/python scripts/bsu_cue_samples.py [--out DIR] [--n 3]

Runs the real selection against whatever `ATTRIBUTION_DB_PATH` points at (read-only), renders the
top N surviving candidates through the real renderer, and writes the PNGs plus a machine-checkable
manifest.

NOTHING IS POSTED, SCHEDULED, UPLOADED OR QUEUED. No Publer call, no Drive upload, no external
write of any kind. The only output is PNG + JSON files inside the repo working tree.

For every card it asserts, and records, that the string handed to the renderer is byte-identical to
the corpus text — the same check `web/bsu_render.render_card` enforces internally.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from web import bsu_render as br  # noqa: E402
from web import bsu_select as bs  # noqa: E402

DEFAULT_OUT = ROOT / "docs" / "bsu-cue-v0-2026-07-27" / "samples"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--n", type=int, default=3)
    ap.add_argument("--pool", type=int, default=50, help="raw ranked pool the filters run over")
    args = ap.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    res = bs.select_candidates(limit=args.pool)
    print(f"selection: {json.dumps(res.survival_report())}")
    print(f"repost corpus (distinct normalized FB-main texts, {bs.REPOST_WINDOW_DAYS}d): "
          f"{res.repost_corpus_size}")
    for j in res.rejections:
        print(f"  REJECT rank {j.rank:>2}  {j.reason:<13} {j.detail}")

    manifest: list[dict] = []
    for i, cand in enumerate(res.survivors[: args.n], start=1):
        name = f"card-{i}.png"
        path = out_dir / name

        # The byte-equality assertion, made explicit at the call site as well as inside the
        # renderer: the string we hand over IS the corpus string, unmodified.
        source_sha = hashlib.sha256(cand.text.encode("utf-8")).hexdigest()
        png = br.render_card(cand.text, path)
        lay = br.layout_text(cand.text)
        rendered_sha = hashlib.sha256(" ".join(lay.lines).encode("utf-8")).hexdigest()
        # Same comparison render_card enforces internally, restated at the call site so the
        # manifest carries an independently computed result rather than a copied claim.
        byte_equal = br._flatten(" ".join(lay.lines)) == br._flatten(cand.text)

        manifest.append({
            "file": name,
            "rank": cand.rank,
            "post_id": cand.post_id,
            "permalink": cand.permalink,
            "impressions": cand.impressions,
            "published_at": cand.published_at,
            "text": cand.text,
            "text_sha256": source_sha,
            "drawn_lines": list(lay.lines),
            "drawn_join_sha256": rendered_sha,
            "verbatim_assertion": "PASS" if byte_equal else "FAIL",
            "font_size_px": lay.font_size,
            "dimensions": list(br.card_dimensions(png)),
            "ink_pixels": br.ink_coverage(png),
            "png_sha256": br.png_sha256(png),
            "png_bytes": len(png),
        })
        print(f"\nwrote {path}")
        print(f"  rank {cand.rank} | {cand.impressions:,} impressions | {cand.published_at[:10]}")
        print(f"  text: {cand.text!r}")
        print(f"  verbatim: {'PASS' if byte_equal else 'FAIL'} | font {lay.font_size}px | "
              f"{br.card_dimensions(png)} | ink {br.ink_coverage(png)}px")

    (out_dir / "manifest.json").write_text(json.dumps({
        "selection": res.survival_report(),
        "repost_corpus_size": res.repost_corpus_size,
        "rejections": [{"rank": j.rank, "post_id": j.post_id, "reason": j.reason,
                        "detail": j.detail} for j in res.rejections],
        "cards": manifest,
    }, indent=2) + "\n")
    print(f"\nwrote {out_dir / 'manifest.json'}")

    if any(c["verbatim_assertion"] != "PASS" for c in manifest):
        print("\nFAIL: a card failed its verbatim assertion")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
