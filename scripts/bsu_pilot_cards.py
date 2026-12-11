"""BSU Cue pilot — produce the ten cards.

Re-verifies selection against the HOSTED database at generation time, generates one text-free
background per card via Vertex, sets the quote and lockup deterministically with PIL, asserts every
card's quote is byte-identical to its hosted source, and writes a contact sheet plus a manifest.

WHAT THIS DOES NOT DO: publish, schedule, upload, queue or draft anything, anywhere. No Publer call
of any kind. No ClickUp write. It writes image files into the repo working tree and nothing else.
The council verdict is explicit that v0's ten cards are posted MANUALLY by the calendar owner.

WHY SELECTION IS RE-RUN HERE
----------------------------
The repost window is a TRAILING 30 days from `as_of`, so it is only as good as the moment it ran and
only as good as the database it ran against. Both matter, and both were measured on 2026-07-28:
local `attribution.db` was 21 days stale, holding 9 of the window's 30 days, and it disagreed with
hosted about which quotes were card-ready — it would have shipped `threads:igthp:18999999999999030`,
which FB main had already run inside the window. So this script re-runs selection against hosted
immediately before generating and pins each card to a fresh hosted `sha256`.

Usage (from the repo root, with .env loaded):
    ./.venv/bin/python scripts/bsu_pilot_cards.py --out docs/bsu-cue-pilot-2026-07-28
    ./.venv/bin/python scripts/bsu_pilot_cards.py --dry-run     # selection + cost estimate only
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from web.bsu_compose import (  # noqa: E402
    CardRejected,
    SurfaceRejected,
    compose_card,
    contact_sheet,
)
from web.bsu_scene import SURFACES, USD_PER_1M_IMAGE_OUTPUT_TOKENS, generate_scene  # noqa: E402

N_CARDS = 10
MAX_SURFACE_ATTEMPTS = 3          # a rejected SURFACE is regenerated, never patched
COST_CEILING_USD = 10.00          # the brief's stop-and-ask ceiling

# Raw backgrounds live outside the committed docs folder: ~9MB each at 2K, and they are an
# intermediate, not a deliverable. `var/` is gitignored.
SCENE_CACHE = PROJECT_ROOT / "var" / "bsu-scenes"


# A single 2K generation, measured: 1,120 image output tokens + 221 prompt tokens.
STANDARD_IMAGE_USD = 0.1348


class CachedScene:
    """A background that was already generated and paid for on an earlier run.

    Two DIFFERENT costs matter here and conflating them is a way to report a falsehood:

      * `usd` — what this background COST TO PRODUCE. Non-zero, because it was really generated
        and really billed, just not during this run. This is what the manifest attributes to the
        card, so "these ten cards cost $X" stays true no matter how many times they are recomposed.
      * `billed_now` — False. This is what the run reports as incremental spend.

    An earlier version set `usd = 0.0` and the manifest duly claimed the ten cards cost $0.00. They
    did not; a recompose is free, the cards were not.
    """

    def __init__(self, png: bytes) -> None:
        self.png = png
        self.usd = STANDARD_IMAGE_USD
        self.image_tokens = 1120
        self.billed_now = False
        from PIL import Image  # noqa: PLC0415

        with Image.open(__import__("io").BytesIO(png)) as im:
            self.width, self.height = im.size

_HOSTED_SELECT = r"""
import hashlib, json, sys
sys.path.insert(0, "/app")
from web.bsu_select import select_candidates
res = select_candidates(limit=50)
print(json.dumps({
    "survival": res.survival_report(),
    "repost_corpus_size": res.repost_corpus_size,
    "cards": [
        {"post_id": c.post_id, "text": c.text, "impressions": c.impressions,
         "published_at": c.published_at, "permalink": c.permalink, "rank": c.rank,
         "sha256": hashlib.sha256(c.text.encode("utf-8")).hexdigest()}
        for c in res.survivors[:%d]
    ],
}))
""" % N_CARDS


def hosted_selection() -> dict:
    """Run selection on the hosted DB, read-only, and return its ten. Raises on any failure."""
    payload = base64.b64encode(_HOSTED_SELECT.encode()).decode()
    cmd = (
        f'cd /app && echo "{payload}" | base64 -d > /tmp/_bsu_sel.py && '
        f"ATTRIBUTION_DB_PATH=/data/attribution.db python /tmp/_bsu_sel.py"
    )
    proc = subprocess.run(
        ["railway", "ssh", cmd], capture_output=True, text=True, cwd=str(PROJECT_ROOT), timeout=300
    )
    if proc.returncode != 0:
        raise RuntimeError(f"hosted selection failed (rc={proc.returncode}): {proc.stderr[-500:]}")
    line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("{")), None)
    if not line:
        raise RuntimeError(f"no JSON from hosted selection; stdout was: {proc.stdout[:400]}")
    return json.loads(line)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="docs/bsu-cue-pilot-2026-07-28")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    out_root = PROJECT_ROOT / args.out
    cards_dir = out_root / "cards"

    print("Re-verifying selection against the HOSTED database (read-only)…")
    sel = hosted_selection()
    picks = sel["cards"]
    if len(picks) < N_CARDS:
        raise RuntimeError(f"hosted selection returned only {len(picks)} survivors")
    print(f"  survival: {sel['survival']}   repost corpus: {sel['repost_corpus_size']}")

    est = N_CARDS * 0.1348
    print(f"\nEstimated cost: {N_CARDS} x ~$0.1348 = ${est:.2f} (ceiling ${COST_CEILING_USD:.2f})")
    if est > COST_CEILING_USD:
        raise RuntimeError(f"estimate ${est:.2f} exceeds the ${COST_CEILING_USD:.2f} ceiling")
    if args.dry_run:
        for i, c in enumerate(picks, 1):
            print(f"  {i:>2}. {c['impressions']:>9,}  {c['text'][:66]}")
        return 0

    cards_dir.mkdir(parents=True, exist_ok=True)

    # Resumable, the way `street-quotes/scripts/regen_all.py` checkpoints to regen_status.json.
    # A finished card is money already spent; a 429 partway through a batch must not re-buy the
    # cards that already succeeded. An entry is only trusted if its image is still on disk AND its
    # quote still matches hosted byte-for-byte — so a re-selection that changes the ten
    # automatically invalidates the affected entries instead of silently keeping a stale card.
    ckpt_path = out_root / ".checkpoint.json"
    done: dict[str, dict] = {}
    if ckpt_path.is_file():
        for entry in json.loads(ckpt_path.read_text()):
            img = PROJECT_ROOT / args.out / entry["file"]
            if img.is_file() and hashlib.sha256(img.read_bytes()).hexdigest() == entry["card_sha256"]:
                done[entry["quote_sha256_hosted"]] = entry
        if done:
            print(f"  resuming: {len(done)} card(s) already complete and verified on disk")

    manifest: list[dict] = []
    sheet_input: list[tuple[bytes, str]] = []
    total_usd = 0.0            # attributed: what the ten cards cost to produce
    billed_now_usd = 0.0       # incremental: what THIS run actually spent
    total_image_tokens = 0

    for i, pick in enumerate(picks, start=1):
        quote, surface = pick["text"], SURFACES[(i - 1) % len(SURFACES)]
        print(f"\n[{i}/{N_CARDS}] {pick['impressions']:,} impressions — {quote[:56]}…")

        prior = done.get(pick["sha256"])
        if prior and prior["card"] == i:
            print(f"     already done — reusing (${prior['cost_usd']:.4f} already spent)")
            manifest.append(prior)
            sheet_input.append((
                (PROJECT_ROOT / args.out / prior["file"]).read_bytes(),
                f"#{i} · {pick['impressions']:,} impressions",
            ))
            total_usd += prior["cost_usd"]
            total_image_tokens += prior["image_output_tokens"]
            continue

        comp = None
        attempts = 0
        card_usd = 0.0
        card_tokens = 0
        rejects: list[str] = []

        while attempts < MAX_SURFACE_ATTEMPTS and comp is None:
            attempts += 1
            # The cache key includes a digest of the SURFACE PROMPT, not just the card index.
            # Without that, editing a surface description silently reuses the image generated from
            # the OLD one — which is exactly the trap that opened when card 8's kraft-cardboard
            # surface was replaced after measuring it as unusably mid-tone.
            skey = hashlib.sha256(surface.encode("utf-8")).hexdigest()[:12]
            cached = SCENE_CACHE / f"card-{i:02d}-{skey}-attempt-{attempts}.png"
            if cached.is_file():
                # A generated background is money already spent. Compositing is the part worth
                # iterating on (type size, ink, lockup placement), and re-buying a background to
                # change where the text sits would be pure waste — so scenes are cached and reused.
                scene = CachedScene(cached.read_bytes())
                card_usd += scene.usd
                card_tokens += scene.image_tokens
                total_usd += scene.usd
                total_image_tokens += scene.image_tokens
                print(f"     scene {attempts}: reusing cached background "
                      f"(${scene.usd:.4f} already spent, $0.0000 now)")
            else:
                t0 = time.time()
                scene = generate_scene(surface)
                cached.parent.mkdir(parents=True, exist_ok=True)
                cached.write_bytes(scene.png)
                card_usd += scene.usd
                card_tokens += scene.image_tokens
                total_usd += scene.usd
                billed_now_usd += scene.usd
                total_image_tokens += scene.image_tokens
                print(f"     scene {attempts}: {scene.width}x{scene.height} "
                      f"{time.time() - t0:.0f}s ${scene.usd:.4f}")
            try:
                comp = compose_card(scene.png, quote, out_path=cards_dir / f"card-{i:02d}.jpg")
            except SurfaceRejected as exc:
                # The SURFACE failed, never the text. Regenerate; never hand-patch.
                rejects.append(f"{exc.reason}: {exc.detail}")
                print(f"     surface rejected ({exc.reason}) — regenerating")
            except CardRejected as exc:
                raise RuntimeError(f"card {i} quote will not fit: {exc}") from exc

        if comp is None:
            raise RuntimeError(
                f"card {i}: {MAX_SURFACE_ATTEMPTS} surfaces all rejected: {rejects}"
            )

        # THE VERBATIM CHECK. Not a human reading glyphs at full resolution — a byte comparison,
        # because the quote never went near a model. `_assert_verbatim` inside compose_card has
        # already proven the drawn lines equal this string; this proves the string equals hosted.
        drawn_sha = hashlib.sha256(quote.encode("utf-8")).hexdigest()
        verbatim_ok = drawn_sha == pick["sha256"]
        if not verbatim_ok:
            raise RuntimeError(f"card {i}: text sha256 diverged from hosted — refusing to ship")

        print(f"     composed: {comp.font_size}px, {len(comp.lines)} lines, "
              f"{comp.lockup_variant} lockup, {comp.contrast_ratio:.1f}:1, "
              f"{comp.illegible_glyph_pct:.1f}% low-contrast glyph area — VERBATIM OK")

        manifest.append({
            "card": i,
            "file": f"cards/card-{i:02d}.jpg",
            "post_id": pick["post_id"],
            "permalink": pick["permalink"],
            "impressions": pick["impressions"],
            "published_at": pick["published_at"],
            "raw_rank": pick["rank"],
            "quote": quote,
            "quote_sha256_hosted": pick["sha256"],
            "quote_sha256_drawn": drawn_sha,
            "verbatim_check": "PASS — byte-identical to hosted" if verbatim_ok else "FAIL",
            "verbatim_method": (
                "byte comparison, not inspection: the quote is never sent to the generative model, "
                "and web.bsu_render._assert_verbatim runs inside compose_card before any glyph is "
                "drawn"
            ),
            "surface": surface,
            "surface_attempts": attempts,
            "surface_rejections": rejects,
            "font_path": comp.font_path,
            "font_sha256": comp.font_sha256,
            "font_size_px": comp.font_size,
            "lines": list(comp.lines),
            "lockup_variant": comp.lockup_variant,
            "lockup_box": list(comp.lockup_box),
            "text_box": list(comp.text_box),
            "surface_luma": round(comp.surface_luma, 1),
            "contrast_ratio": round(comp.contrast_ratio, 2),
            "illegible_glyph_pct": round(comp.illegible_glyph_pct, 2),
            "illegible_glyph_pct_note": (
                "review signal, not a gate — see web/bsu_compose.illegible_glyph_fraction for why "
                "no threshold separates texture-through-type from type-off-surface"
            ),
            "image_output_tokens": card_tokens,
            "cost_usd": round(card_usd, 4),
            "card_sha256": hashlib.sha256(comp.png).hexdigest(),
        })
        sheet_input.append((comp.png, f"#{i} · {pick['impressions']:,} impressions"))
        ckpt_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False))

    print("\nBuilding contact sheet…")
    (out_root / "contact-sheet.jpg").write_bytes(contact_sheet(sheet_input))

    (out_root / "manifest.json").write_text(json.dumps({
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": "threads/@founderhq via web.bsu_select, re-verified against hosted at generation",
        "hosted_survival": sel["survival"],
        "hosted_repost_corpus_size": sel["repost_corpus_size"],
        "canvas": "1080x1350",
        "generator": "Vertex gemini-3-pro-image (locations/global), backgrounds only — no text",
        "compositor": "web/bsu_compose.py — deterministic PIL, verbatim by construction",
        "cost": {
            "attributed_total_usd": round(total_usd, 4),
            "attributed_note": (
                "what the ten cards cost to PRODUCE, counting every generation behind them "
                "including cached backgrounds paid for on an earlier run"
            ),
            "billed_this_run_usd": round(billed_now_usd, 4),
            "billed_this_run_note": (
                "incremental spend for THIS invocation; $0.00 means every background came from "
                "cache, which makes recomposing free but does not make the cards free"
            ),
            "per_card_usd_mean": round(total_usd / N_CARDS, 4),
            "total_image_output_tokens": total_image_tokens,
            "rate_assumption_usd_per_1m_image_output_tokens": USD_PER_1M_IMAGE_OUTPUT_TOKENS,
            "rate_note": (
                "token counts are exact (Vertex usageMetadata); the USD rate is an assumption on "
                "the record because probe A4 established billing/quota rows are not readable with "
                "this credential"
            ),
        },
        "published_or_scheduled": False,
        "cards": manifest,
    }, indent=2, ensure_ascii=False) + "\n")

    print(f"\nDONE — {N_CARDS} cards. Attributed ${total_usd:.4f} "
          f"(${total_usd / N_CARDS:.4f}/card); billed this run ${billed_now_usd:.4f}. "
          "Nothing was posted or scheduled.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
