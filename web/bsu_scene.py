"""BSU Cue pilot — scene-background generation (Vertex, text-free by construction).

WHAT THIS DOES AND, MORE IMPORTANTLY, WHAT IT DOES NOT
-----------------------------------------------------
This module asks a generative model for a PHOTOGRAPHIC SURFACE and nothing else. The quote is
never sent to the model, never mentioned in the prompt, and is never expected in the output. The
quote is set afterwards, deterministically, by `web/bsu_compose.py`.

That split is the whole point. `docs/bsu-cue-recon-2026-07-27/probes-a-b-2026-07-27.md` A5 measured
the alternative — asking the model to render the quote — and found the text came out character-exact
on n=1 but the MARGINS WERE IGNORED (the last line ran ~10px from the edge). A model that renders
text can only be *checked* for fidelity per card, after the fact, by a human reading glyphs at full
resolution. Generating the surface only makes the quote verbatim BY CONSTRUCTION instead: the bytes
on the card are the bytes from the corpus, because the only thing that ever draws the quote is PIL.
It also hands margin control back to us, which is the exact thing A5 says the generative path cannot
give.

So there is no per-card spelling check here and no regeneration loop for text, because there is no
text. A card can still be rejected for its SURFACE (too busy, too low contrast) — that is a
legibility judgement, not a fidelity one.

WHY THE `global` ENDPOINT
-------------------------
Probe A3 measured regional entitlement and it is not uniform. In `us-central1` — the region every
other Vertex call in this repo uses (`web/analyze.py:64`, `matcher/vision.py`) — the ONLY image
model available is `gemini-2.5-flash-image`. `gemini-3-pro-image` answers 404 there and is reachable
only on `global`. Same project, same service account, different host and location segment.

CREDENTIALS
-----------
No new credential. The service-account file that already authenticates Drive and the Gemini
`analyze` path mints the `cloud-platform` token (probe A1), read via GOOGLE_DRIVE_CREDENTIALS_PATH.
Nothing is hardcoded and no key is ever logged.

Read-only against every external system: this POSTs a prompt to Vertex and receives an image. It
writes only local files it is given paths for.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Optional

PROJECT = "founderhq-attribution"
LOCATION = "global"                    # probe A3: gemini-3-pro-image is 404 in us-central1
MODEL = "gemini-3-pro-image"
ENDPOINT = (
    f"https://aiplatform.googleapis.com/v1/projects/{PROJECT}"
    f"/locations/{LOCATION}/publishers/google/models/{MODEL}:generateContent"
)

ASPECT_RATIO = "4:5"                   # the house canvas is 1080x1350 (top-bsu, street-quotes)
IMAGE_SIZE = "2K"                      # generate above target and downsample; never upscale

# Vertex published rate for Gemini 3 Pro Image OUTPUT tokens, USD per 1M tokens. Cost is computed
# from the tokens Vertex actually bills (usageMetadata), not estimated — but this rate is an
# assumption stated on the record, because probe A4 established that quota/billing rows are NOT
# readable with this credential (403 on all three of serviceusage, cloudresourcemanager,
# cloudquotas). Verify against the invoice; the token counts in the manifest are exact regardless.
USD_PER_1M_IMAGE_OUTPUT_TOKENS = 120.0
USD_PER_1M_TEXT_INPUT_TOKENS = 2.0


class SceneGenerationError(RuntimeError):
    """Vertex did not return a usable image."""


@dataclass(frozen=True)
class Scene:
    """One generated background plus exactly what it cost."""
    png: bytes
    prompt_tokens: int
    image_tokens: int
    total_tokens: int
    width: int
    height: int

    @property
    def usd(self) -> float:
        return (
            self.image_tokens * USD_PER_1M_IMAGE_OUTPUT_TOKENS / 1_000_000
            + self.prompt_tokens * USD_PER_1M_TEXT_INPUT_TOKENS / 1_000_000
        )


# ---------------------------------------------------------------------------- #
# The surface pool
# ---------------------------------------------------------------------------- #
# Ten HEAD-ON, FULL-FRAME writing surfaces.
#
# Why full-frame and head-on, on the record: `top-bsu/references/concept-playbook.md` defines its
# largest concept family (6 of 12) as "found-object / handwritten" — the quote written or carved
# INTO a real surface — while its hard AVOID list opens with "Generic quote cards / plain text over
# a photo". Deterministic type cannot carve wood or engrave brass. It CAN sit on a real photographed
# surface that fills the frame: the type then reads as being ON the wall/board/paper rather than
# floating over a scene, which keeps the found-object intent and stays off the AVOID list.
# Head-on framing is what makes that true — a surface shot at an angle would need perspective
# correction that flat PIL type does not do, and the result would read as pasted.
#
# Carved and engraved treatments are OUT of this pilot rather than faked. That exclusion is a real
# narrowing of the family and is recorded in the pilot README.
#
# The pool deliberately mixes bright and dark surfaces so both lockup variants get exercised and
# the variant choice is made by measurement (see bsu_compose.pick_variant), not by assumption.
SURFACES: tuple[str, ...] = (
    "a weathered white-painted brick wall, old paint slightly chalky and uneven with faint patches "
    "where it has worn thin, late-afternoon raking sunlight grazing across the brick texture",

    "a large matte black chalkboard in an old school corridor, faint ghost-marks of chalk long "
    "wiped away, worn wooden frame just visible at the very edges, soft overhead light",

    "a scuffed white dry-erase whiteboard in a locker room, faint ghosting from old marker, a "
    "shallow aluminium tray along the bottom edge with two worn markers resting in it, cool "
    "fluorescent light",

    "a sheet of heavy cream cotton paper filling the whole frame edge to edge, shot straight down "
    "onto it, fibre texture and faint undulation catching soft window light from the left",

    "a clean grey corrugated metal roll-down shop shutter pulled fully closed at night, faint "
    "scuffs near the bottom, warm sodium street-light falling across the ridges from one side",

    "a raw board-formed concrete wall, the horizontal timber grain pressed into the surface, small "
    "tie-holes in a regular grid, flat even overcast daylight",

    "the blank paper face of a weathered billboard filling the whole frame edge to edge, slightly "
    "rippled and seamed where the sheets were pasted, flat even daylight",

    # Kraft cardboard sat here until it was MEASURED as unusable: three independent generations
    # came back at mean luma 133.3 / 154.3 / 151.2, all inside the ambiguous band, and the surface
    # gate rejected every one. Warm mid-brown is mid-tone by nature, so no reroll fixes it — the
    # surface had to change. Replaced with a decisively dark one.
    "a matte charcoal-painted steel plate wall, fine brushed texture under the paint and a few "
    "shallow dents, soft directional light from one side, deep near-black grey",

    "honed dark slate filling the whole frame edge to edge, fine natural veining under a soft "
    "raking light, deep matte black-grey",

    # Aged birch plywood was dropped for the same measured reason as kraft above — warm mid-tone
    # wood grain lands in the ambiguous band. Whitewashed timber keeps the material without it.
    "a whitewashed weathered timber plank wall, thin limewash letting the grain show through, "
    "narrow dark gaps between the boards, bright flat daylight",
)


def build_prompt(surface: str) -> str:
    """A prompt for a SURFACE. The quote never appears here — see the module docstring.

    Prompt shape follows `top-bsu/references/concept-playbook.md` §Prompt recipe, minus its steps 3
    and 4 (writing medium, exact quote), which exist only to bake text into the render and are the
    two steps this design removes. Negative guidance is folded into the body because the recipe
    records that the image models take no separate negative-prompt field.
    """
    return (
        "Photorealistic straight-on documentary photograph, vertical 4:5 aspect ratio. "
        f"The frame is filled edge to edge by {surface}. "
        "Shot perfectly square-on and flat to the surface, no perspective skew, no tilt, no angle. "
        "The surface fills the entire frame with generous clean uninterrupted space across the "
        "middle and upper area. Authentic wear and real material texture, natural imperfection, "
        "slightly off-centre and imperfect the way a real photograph is. "
        "ABSOLUTELY NO TEXT of any kind anywhere in the image: no letters, no words, no numbers, "
        "no writing, no handwriting, no graffiti, no signage, no labels, no logos, no watermarks, "
        "no signatures, no posters, no stickers. The surface must be completely blank and unmarked. "
        "Real photograph look, NOT a 3D render, NOT an illustration, NOT a cartoon, no gradient "
        "wash, no vignette, no people, no hands, no faces."
    )


# ---------------------------------------------------------------------------- #
# Vertex
# ---------------------------------------------------------------------------- #


def _access_token() -> str:
    """Mint a cloud-platform token from the repo's existing service account (probe A1).

    Same file that already authenticates Drive and the analyze path — deliberately reusing
    `web.analyze`'s resolution order rather than restating it, so this cannot drift.
    """
    from google.oauth2 import service_account  # noqa: PLC0415
    import google.auth.transport.requests  # noqa: PLC0415

    # Reuse the app's own resolver rather than restating it. It already handles the three-way
    # fallback (GOOGLE_APPLICATION_CREDENTIALS -> GOOGLE_DRIVE_CREDENTIALS_PATH -> repo-root
    # filename) AND resolves relative values against the repo root instead of the process CWD —
    # which is exactly what a worktree or a cron CWD gets wrong. Same reasoning as bsu_select
    # importing FOUNDER_MAIN_HANDLES: one definition, so this cannot drift from the app's.
    from web.analyze import _sa_credentials_path  # noqa: PLC0415

    p = _sa_credentials_path()
    if p is None:
        raise SceneGenerationError(
            "no service-account JSON found — set GOOGLE_APPLICATION_CREDENTIALS or "
            "GOOGLE_DRIVE_CREDENTIALS_PATH, or place drive-credentials.json at the repo root."
        )

    creds = service_account.Credentials.from_service_account_file(
        str(p), scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    creds.refresh(google.auth.transport.requests.Request())
    return creds.token


# Transient statuses worth waiting out rather than failing on. 429 is the one that actually bites:
# a 10-card batch at ~30s/image reliably exhausts the per-minute image quota partway through, which
# is exactly how the first full run died on card 8. Retries here are FREE — Vertex bills on
# successful generation, and a 429 produced no image.
_RETRY_STATUS = frozenset({429, 500, 503, 504})
_RETRY_BACKOFF_S = (20, 45, 90, 150)


def generate_scene(surface: str, timeout: int = 300, max_retries: int = 4) -> Scene:
    """Generate ONE text-free background. Raises SceneGenerationError with the reason on failure.

    Retries transient quota/server errors with escalating backoff. A rejected SURFACE is NOT
    retried here — that is the caller's decision, because it means regenerating a different image
    rather than re-sending the same request.
    """
    import time  # noqa: PLC0415

    import requests  # noqa: PLC0415

    body = {
        "contents": [{"role": "user", "parts": [{"text": build_prompt(surface)}]}],
        "generationConfig": {
            "responseModalities": ["TEXT", "IMAGE"],
            "imageConfig": {"aspectRatio": ASPECT_RATIO, "imageSize": IMAGE_SIZE},
        },
    }

    last = ""
    for attempt in range(max_retries + 1):
        r = requests.post(
            ENDPOINT,
            headers={
                "Authorization": f"Bearer {_access_token()}",
                "Content-Type": "application/json",
            },
            data=json.dumps(body),
            timeout=timeout,
        )
        if r.status_code == 200:
            break
        last = f"Vertex HTTP {r.status_code}: {r.text[:300]}"
        if r.status_code not in _RETRY_STATUS or attempt == max_retries:
            raise SceneGenerationError(last)
        wait = _RETRY_BACKOFF_S[min(attempt, len(_RETRY_BACKOFF_S) - 1)]
        print(f"     {r.status_code} — backing off {wait}s (attempt {attempt + 1}/{max_retries})")
        time.sleep(wait)
    else:  # pragma: no cover — loop always breaks or raises
        raise SceneGenerationError(last or "exhausted retries")

    payload = r.json()
    candidates = payload.get("candidates") or []
    if not candidates:
        raise SceneGenerationError(f"no candidates returned: {json.dumps(payload)[:400]}")

    png: Optional[bytes] = None
    for part in candidates[0].get("content", {}).get("parts", []):
        inline = part.get("inlineData") or part.get("inline_data")
        if inline and inline.get("data"):
            png = base64.b64decode(inline["data"])
            break
    if png is None:
        finish = candidates[0].get("finishReason", "?")
        raise SceneGenerationError(f"no image part in response (finishReason={finish})")

    usage = payload.get("usageMetadata", {})
    # Vertex reports image output under candidatesTokenCount; the modality breakdown, when present,
    # is authoritative. Prefer it, fall back to the flat count.
    image_tokens = 0
    for row in usage.get("candidatesTokensDetails", []) or []:
        if row.get("modality") == "IMAGE":
            image_tokens = int(row.get("tokenCount", 0))
    if not image_tokens:
        image_tokens = int(usage.get("candidatesTokenCount", 0))

    from PIL import Image  # noqa: PLC0415
    import io  # noqa: PLC0415

    w, h = Image.open(io.BytesIO(png)).size

    return Scene(
        png=png,
        prompt_tokens=int(usage.get("promptTokenCount", 0)),
        image_tokens=image_tokens,
        total_tokens=int(usage.get("totalTokenCount", 0)),
        width=w,
        height=h,
    )
