"""Facebook weekly deck — Drive/Slides side: the SOURCE-DECK WRITE GUARD, the template
COPIED FROM the real deck, and the per-week render. One module per platform deck.

THE GUARD COMES FIRST, AND WHY IT IS CODE, NOT PERMISSIONS
----------------------------------------------------------
The deck path authenticates as the OAuth identity that OWNS the team's live working deck
(recon §10: owners=[akash.das@agency.com], canEdit:true, canCopy:true). Nothing at the
API level would stop a build from writing into the file the team presents from. So the rule
"never WRITE to the source deck" is enforced HERE, at the only primitives in this module
that can mutate a Drive file — batchUpdate, delete, and copy-as-target — each of which
refuses the source id by raising, never by silently skipping. Raising is the point: a
skipped write would produce a half-rendered deck that LOOKS generated; a raise stops the
run at the guard.

REVERSAL (2026-08-03): the guard stops WRITES, not READS. The original build generated the
template from scratch and refused even to COPY the source; the result did not resemble the
real deck and was DISCARDED (docs/fb-deck-template-rebuild-2026-08-03). The template is now
a Drive COPY of the source deck's newest weekly section — `drive_copy_from_source` is the
ONE sanctioned primitive that reads the source as a copy ORIGIN (files.copy never mutates
the copied file). `drive_copy` still refuses the source in every other path, and every
subsequent batchUpdate/delete targets only the copy, through the guard.

Two spellings of the source id are guarded. The recon and spec record the id with a hyphen
before the final segment; the build brief records it without (the hyphenless spelling is
the live file). Both are refused as WRITE targets — a false refusal costs nothing, a false
pass costs the team's live deck.

Transport is the repo idiom: raw REST over `ingest/drive.py:_authorized_session()`
(AuthorizedSession -> requests.Session). No googleapiclient anywhere in the deck paths.
"""
from __future__ import annotations

import re
from typing import Any, Optional
from urllib.parse import unquote

DRIVE_FILES = "https://www.googleapis.com/drive/v3/files"
SLIDES = "https://slides.googleapis.com/v1/presentations"

# A legitimate Drive file id is exactly this — anything else (percent-escapes, slashes,
# pasted URLs, whitespace) is refused outright rather than compared, because `requests`
# re-quotes URLs before the wire (unquoting unreserved characters), so a string that fails
# this shape can reach Drive as a DIFFERENT string than the one a comparison would see.
_DRIVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")

# The team's live working deck (read-only reference, forever).
# TRUE id (verified live 2026-08-03): the hyphenless spelling. The hyphenated variant is a
# transcription artefact that 404s — both are refused as write targets regardless.
TRUE_SOURCE_DECK_ID = "1F-QJc4u0XzPWR0MNXoCX7fhdIH0DkXWIWb4urvNVZ8i"
SOURCE_DECK_IDS: frozenset[str] = frozenset({
    "1F-QJc4u0XzPWR0MNXoCX7fhdIH0DkXWIWb4-urvNVZ8i",
    TRUE_SOURCE_DECK_ID,
})


class SourceDeckWriteError(RuntimeError):
    """A write was about to target the team's live source deck. Refused loudly."""


def assert_not_source(file_id: Optional[str], op: str) -> str:
    """The choke point. Every mutating primitive below routes its target through here BEFORE
    any network object is touched, and puts the RETURNED (normalized) id on the wire.

    Review 2026-08-02 hardening: the original exact-string membership was bypassable with
    `%31L-PLs…` — `requests` percent-decodes unreserved characters before sending, so the
    guard compared one string while Drive received another (proven empirically in review).
    Now: unquote to a fixed point, then refuse anything that is not a bare Drive id
    (`[A-Za-z0-9_-]+`) — which kills escapes, trailing slashes, pasted URLs and whitespace
    in one move — and only then check membership. Empty/None ids are refused too: an empty
    id in a Drive URL changes the endpoint's meaning."""
    fid = (file_id or "").strip()
    if not fid:
        raise SourceDeckWriteError(f"{op}: empty file id — refusing")
    prev = None
    while prev != fid:                       # unquote to fixed point (%2531 -> %31 -> 1)
        prev, fid = fid, unquote(fid)
    fid = fid.strip()
    if not _DRIVE_ID_RE.match(fid):
        raise SourceDeckWriteError(
            f"{op}: {file_id!r} is not a bare Drive file id after normalization — refusing "
            f"(escapes, URLs and path fragments are never legitimate here).")
    if fid in SOURCE_DECK_IDS:
        raise SourceDeckWriteError(
            f"{op}: target {fid!r} is the team's live source deck — writes to it are "
            f"refused in code because permissions cannot refuse them (owner identity).")
    return fid


def drive_copy(session: Any, file_id: str, name: str, parent: Optional[str] = None) -> str:
    """files.copy -> new file id, for OUR OWN files (the template, throwaways). The source
    deck is refused even as a copy origin on THIS general-purpose path: the one sanctioned
    source copy is `drive_copy_from_source`, which cannot be pointed anywhere else — a
    caller reaching for the source through here is a bug, not a workflow. `parent`, when
    given, is the folder the copy is created in — held to the same bare-id shape rule as
    every id this module puts on the wire."""
    fid = assert_not_source(file_id, "drive_copy(source)")
    body: dict = {"name": name}
    if parent:
        if not _DRIVE_ID_RE.match(parent):
            raise SourceDeckWriteError(
                f"drive_copy(parent): {parent!r} is not a bare Drive folder id — refusing.")
        body["parents"] = [parent]
    r = session.post(f"{DRIVE_FILES}/{fid}/copy",
                     params={"fields": "id", "supportsAllDrives": "true"},
                     json=body)
    r.raise_for_status()
    return r.json()["id"]


def drive_copy_from_source(session: Any, name: str) -> str:
    """The ONE sanctioned read of the source as a copy ORIGIN (template creation only).
    files.copy does not mutate the copied file; the new file is the write target from then
    on. Hardened: the origin is the module constant (no caller-supplied id), and the
    returned id is asserted non-source before anyone can write to it."""
    r = session.post(f"{DRIVE_FILES}/{TRUE_SOURCE_DECK_ID}/copy",
                     params={"fields": "id", "supportsAllDrives": "true"},
                     json={"name": name})
    r.raise_for_status()
    new_id = r.json()["id"]
    return assert_not_source(new_id, "drive_copy_from_source(result)")


def slides_batch_update(session: Any, presentation_id: str, requests: list[dict],
                        chunk: int = 300) -> list[dict]:
    """presentations.batchUpdate, chunked (web/deck_full_template.py:772 precedent). Guarded."""
    pid = assert_not_source(presentation_id, "slides_batch_update")
    replies: list[dict] = []
    for i in range(0, len(requests), chunk):
        r = session.post(f"{SLIDES}/{pid}:batchUpdate",
                         json={"requests": requests[i:i + chunk]})
        r.raise_for_status()
        replies.extend(r.json().get("replies") or [])
    return replies


def drive_delete(session: Any, file_id: str) -> bool:
    """files.delete. Guarded. Used only for our own throwaway uploads and failed builds.
    Returns whether the file is actually gone (200/204, or 404 = already gone) — review
    2026-08-02: a silent cleanup failure leaves a WORLD-READABLE re-hosted PNG behind
    (_upload_public grants role:reader/type:anyone), so callers record failures."""
    fid = assert_not_source(file_id, "drive_delete")
    try:
        r = session.delete(f"{DRIVE_FILES}/{fid}")
    except Exception:  # noqa: BLE001 — cleanup must never abort a build; caller records
        return False
    return getattr(r, "status_code", 0) in (200, 204, 404)


def source_metadata(session: Any) -> dict:
    """Read-only Drive metadata of the source deck — the before/after modifiedTime check
    every source-touching operation runs. Never routed through the guard (cannot mutate)."""
    r = session.get(f"{DRIVE_FILES}/{TRUE_SOURCE_DECK_ID}",
                    params={"fields": "id,name,modifiedTime"})
    r.raise_for_status()
    return r.json()


# ====================== TEMPLATE (a COPY of the source deck) ======================
# The unit replicated is the source deck's NEWEST weekly section (slides 1-16, the W30
# shape — docs/fb-deck-template-rebuild-2026-08-03/inventory.md). A Drive copy preserves
# every object id, so the template model below addresses the SOURCE'S OWN element ids,
# taken from the committed read-only digest (probes/src_digest.json). Layout, fonts,
# colours, chrome and the cover's FACEBOOK profile screenshot are untouched by
# construction — only DATA is replaced: 4 owner-typed value boxes become tokens, 7
# owner-annotation boxes are emptied (HUMAN paste targets), 2 summary headers keep their
# label but lose their numbers, and 38 data-bearing screenshots become neutral grey
# placeholders at identical geometry. Nothing is deleted from any kept slide.

_SRC_EL = "g3f5e9052cd7_1_"


def _sel(n: int) -> str:
    return f"{_SRC_EL}{n}"


TEMPLATE_NAME = "Pulse Facebook Weekly Deck — MASTER TEMPLATE v2 (from source)"
DECK_NAME = "FounderHQ Facebook — Weekly Deck {week}"

# The 16 slides of the newest section, in source order — the template's slide set.
_SECTION_SLIDE_SUFFIXES = (0, 9, 16, 25, 35, 47, 59, 68, 79, 91, 102, 114, 125, 135,
                           145, 154)
SLIDE_IDS: tuple[str, ...] = tuple(_sel(n) for n in _SECTION_SLIDE_SUFFIXES)
# Sections 2 and 3 (W29 slides 17-31, W28 slides 32-42) — deleted from the copy.
_OTHER_SECTION_SUFFIXES = (162, 171, 178, 188, 202, 211, 223, 234, 245, 255, 266, 277,
                           287, 297, 306, 314, 323, 330, 345, 358, 370, 381, 394, 406,
                           414, 425)

# Token registry v2 — the deck's GENERATED text. The real deck's generated footprint is
# small on purpose: everything else on its slides is the owner's paste or her words.
FB_TOKENS: tuple[tuple[str, int], ...] = (
    ("fb_week_range", 1),      # cover: "July 19-25" (source's own format — no year)
    ("fb_vs_week", 1),         # formats slide: "Vs. JULY 12-18"
    ("fb_post_a_line", 1),     # first TOP POSTS slide: "Posted Jul 24 (ET)"
    ("fb_post_b_line", 1),     # second TOP POSTS slide: "Posted Jul 17 (ET)"
)
TOKEN_NAMES: tuple[str, ...] = tuple(n for n, _c in FB_TOKENS)


def _lit(token: str) -> str:
    return "{{" + token + "}}"


# (font, size pt, bold, hex) — the source box's own run style, re-applied after retext so
# the token (and later its value) renders exactly as the owner's text did.
_STYLES = {
    "cover_week": ("Bebas Neue", 12.0, False, "#000000"),
    "s4_label": ("Arial", 10.7, True, "#222222"),
    "annot": ("Arial", 11.5, False, "#050505"),
}
# token -> (box oid, slide id, style key)
_TOKEN_BOXES: dict[str, tuple[str, str, str]] = {
    "fb_week_range": (_sel(4), _sel(0), "cover_week"),
    "fb_vs_week": (_sel(31), _sel(25), "s4_label"),
    "fb_post_a_line": (_sel(44), _sel(35), "annot"),
    "fb_post_b_line": (_sel(56), _sel(47), "annot"),
}
# Owner-annotation boxes (S/O lines, overperformer narratives) — emptied, never deleted:
# the box stays laid out as her paste/typing target. {oid: slide id}
_EMPTIED_BOXES: dict[str, str] = {
    _sel(42): _sel(35), _sel(54): _sel(47),                    # S/O lines (TOP POSTS)
    _sel(85): _sel(79), _sel(96): _sel(91),                    # overperformer notes
    _sel(107): _sel(102), _sel(108): _sel(102), _sel(119): _sel(114),
}
# S04 ranked-summary boxes: the header word is structure, the numbers are the owner's —
# header kept, numbers gone. {oid: (slide id, kept text, style key)}
_HEADER_BOXES: dict[str, tuple[str, str, str]] = {
    _sel(29): (_sel(25), "VIEWS", "s4_label"),
    _sel(30): (_sel(25), "INTERACTIONS", "s4_label"),
}

_BADGE = "TEAM FOUNDERHQ"
# Untouched STATIC text, exactly as the source carries it (read-back compares rstrip'd
# text). "UNDERPERFOMING" and "WEEKLY NUMBERs" are the owner's own spellings — preserved,
# never "fixed": this template IS her deck.
_STATIC_TEXTS: dict[str, tuple[str, str]] = {
    _sel(3): (_sel(0), "FounderHQ\nfacebook"),
    # TEAM FOUNDERHQ badges (one per slide 2-16)
    **{_sel(n): (_sel(s), _BADGE) for n, s in (
        (11, 9), (18, 16), (27, 25), (37, 35), (49, 47), (61, 59), (70, 68), (83, 79),
        (94, 91), (105, 102), (117, 114), (128, 125), (138, 135), (147, 145), (156, 154))},
    # section titles
    **{_sel(n): (_sel(s), t) for n, s, t in (
        (43, 35, "TOP POSTS"), (55, 47, "TOP POSTS"), (63, 59, "TOP POSTS"),
        (72, 68, "TOP POSTS"),
        (81, 79, "OVERPERFORMERS"), (92, 91, "OVERPERFORMERS"),
        (103, 102, "OVERPERFORMERS"), (115, 114, "OVERPERFORMERS"),
        (126, 125, "UNDERPERFOMING"), (136, 135, "UNDERPERFOMING"),
        (149, 145, "WEEKLY NUMBERs"), (158, 154, "THANK YOU"))},
}

# Data-bearing screenshots -> grey placeholder at identical geometry. {img oid: slide id}
_DATA_IMAGES: dict[str, str] = {
    _sel(n): _sel(s) for n, s in (
        (13, 9),                                              # S02 Meta panel (current wk)
        (20, 16), (21, 16), (22, 16),                         # S03 prior-week panels
        (32, 25),                                             # S04 top-content-formats
        (39, 35), (40, 35), (41, 35),                         # S05 insight collage
        (51, 47), (52, 47), (53, 47),                         # S06
        (64, 59), (65, 59),                                   # S07
        (73, 68), (74, 68), (75, 68), (76, 68),               # S08
        (80, 79), (86, 79), (87, 79), (88, 79),               # S09
        (97, 91), (98, 91), (99, 91),                         # S10
        (109, 102), (110, 102), (111, 102),                   # S11
        (120, 114), (121, 114), (122, 114),                   # S12
        (130, 125), (131, 125), (132, 125),                   # S13
        (140, 135), (141, 135), (142, 135),                   # S14
        (150, 145), (151, 145))                               # S15 spreadsheet shots
}
DATA_IMAGE_SLOTS: tuple[str, ...] = tuple(_DATA_IMAGES)
# Images KEPT as-is: cover logo/profile-screenshot/phone-frame (C3: the FACEBOOK profile,
# never substituted), the THANK YOU meme, and the 15 chrome logos. {img oid: slide id}
_KEPT_IMAGES: dict[str, str] = {
    _sel(n): _sel(s) for n, s in (
        (2, 0), (5, 0), (6, 0), (159, 154),
        (12, 9), (19, 16), (28, 25), (38, 35), (50, 47), (62, 59), (71, 68), (84, 79),
        (95, 91), (106, 102), (118, 114), (129, 125), (139, 135), (148, 145), (157, 154))
}


def template_text_inventory() -> dict[str, tuple[str, str]]:
    """{text-box object id: (slide id, exact expected text)} — the template's ENTIRE text
    content (41 boxes), what the read-back verifier compares against, address by address."""
    inv: dict[str, tuple[str, str]] = dict(_STATIC_TEXTS)
    for oid, (sid, text, _st) in _HEADER_BOXES.items():
        inv[oid] = (sid, text)
    for tok, (oid, sid, _st) in _TOKEN_BOXES.items():
        inv[oid] = (sid, _lit(tok))
    for oid, sid in _EMPTIED_BOXES.items():
        inv[oid] = (sid, "")
    return inv


def template_image_slots() -> dict[str, str]:
    """{image object id: slide id} — every image the template carries (38 placeholders +
    19 kept), all at the source's own geometry."""
    return {**_DATA_IMAGES, **_KEPT_IMAGES}


def _rgb(hexcolor: str) -> dict:
    return {"rgbColor": {"red": int(hexcolor[1:3], 16) / 255.0,
                         "green": int(hexcolor[3:5], 16) / 255.0,
                         "blue": int(hexcolor[5:7], 16) / 255.0}}


def _retext(oid: str, text: str, style_key: str) -> list[dict]:
    """deleteText ALL, then insert `text` re-styled to the source box's own run style
    (insertText alone inherits unpredictable style after a full delete)."""
    reqs: list[dict] = [{"deleteText": {"objectId": oid, "textRange": {"type": "ALL"}}}]
    if text:
        font, size, bold, hexcolor = _STYLES[style_key]
        reqs.append({"insertText": {"objectId": oid, "insertionIndex": 0, "text": text}})
        reqs.append({"updateTextStyle": {
            "objectId": oid, "textRange": {"type": "ALL"},
            "style": {"fontFamily": font,
                      "fontSize": {"magnitude": size, "unit": "PT"},
                      "bold": bold,
                      "foregroundColor": {"opaqueColor": _rgb(hexcolor)}},
            "fields": "fontFamily,fontSize,bold,foregroundColor"}})
    return reqs


def _placeholder_png() -> bytes:
    from io import BytesIO  # noqa: PLC0415
    from PIL import Image, ImageDraw  # noqa: PLC0415
    img = Image.new("RGB", (760, 480), (229, 229, 229))
    d = ImageDraw.Draw(img)
    d.rectangle([4, 4, 755, 475], outline=(196, 196, 196), width=3)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class TemplateVerifyError(RuntimeError):
    """The created template failed its read-back (or the source changed under it). The
    file is KEPT (id in the message) for inspection — and never returned as installable."""


def create_fb_template_from_source(session: Any, name: str = TEMPLATE_NAME) -> dict:
    """COPY the source deck, keep the newest weekly section, tokenize only data.

    Steps, all write-guarded and all on the COPY: delete sections 2+3 (26 slides), retext
    the 4 token boxes, empty the 7 owner-annotation boxes, trim the 2 summary headers,
    replace the 38 data screenshots with a grey placeholder. Source modifiedTime is read
    BEFORE the copy and AFTER the verify and must be identical. A mid-build exception
    deletes the half-built copy; a verify failure KEEPS it (evidence) and raises."""
    src_before = source_metadata(session)
    pid = drive_copy_from_source(session, name)

    from web import deck_images as di  # noqa: PLC0415
    ph_id: Optional[str] = None
    try:
        reqs: list[dict] = [{"deleteObject": {"objectId": _sel(n)}}
                            for n in _OTHER_SECTION_SUFFIXES]
        for tok, (oid, _sid, st) in _TOKEN_BOXES.items():
            reqs += _retext(oid, _lit(tok), st)
        for oid, (_sid, text, st) in _HEADER_BOXES.items():
            reqs += _retext(oid, text, st)
        for oid in _EMPTIED_BOXES:
            reqs.append({"deleteText": {"objectId": oid, "textRange": {"type": "ALL"}}})
        ph_id, ph_url = di._upload_public(session, _placeholder_png(), "image/png")
        reqs += [{"replaceImage": {"imageObjectId": oid, "url": ph_url,
                                   "imageReplaceMethod": "CENTER_INSIDE"}}
                 for oid in DATA_IMAGE_SLOTS]
        slides_batch_update(session, pid, reqs)
    except Exception:
        drive_delete(session, pid)          # best-effort, swallows its own errors
        raise
    finally:
        if ph_id is not None:
            drive_delete(session, ph_id)    # best-effort; never masks the real error

    report = verify_template(session, pid)
    src_after = source_metadata(session)
    report["source_modified_unchanged"] = (
        src_before.get("modifiedTime") == src_after.get("modifiedTime"))
    if not report["ok"] or not report["source_modified_unchanged"]:
        raise TemplateVerifyError(
            f"template {pid} failed read-back: {report.get('problems')} "
            f"(source_modified_unchanged={report['source_modified_unchanged']}) — file "
            f"kept for inspection at https://docs.google.com/presentation/d/{pid}/edit; "
            f"do NOT install this id.")
    return {"id": pid,
            "url": f"https://docs.google.com/presentation/d/{pid}/edit",
            "slides": len(SLIDE_IDS), "tokens": len(TOKEN_NAMES), "verify": report,
            "source_modified_time": src_before.get("modifiedTime")}


def read_back_text(session: Any, pid: str) -> dict:
    """{'texts': {oid: (slide_id, text)}, 'images': {oid: slide_id},
    'slide_order': [slide ids], 'n_slides': int}. Read-only GET — never routed through the
    write guard because it cannot mutate."""
    r = session.get(f"{SLIDES}/{pid}",
                    params={"fields": "slides(objectId,pageElements(objectId,shape(text"
                                      "(textElements(textRun(content)))),image(imageProperties)))"})
    r.raise_for_status()
    body = r.json()
    texts: dict[str, tuple[str, str]] = {}
    images: dict[str, str] = {}
    order: list[str] = []
    for sl in body.get("slides") or []:
        sid = sl.get("objectId") or ""
        order.append(sid)
        for el in sl.get("pageElements") or []:
            oid = el.get("objectId") or ""
            if "image" in el:
                images[oid] = sid
            elif "shape" in el:
                runs = ((el.get("shape") or {}).get("text") or {}).get("textElements") or []
                txt = "".join((tr.get("textRun") or {}).get("content") or "" for tr in runs)
                texts[oid] = (sid, txt.rstrip("\n"))
    return {"texts": texts, "images": images, "slide_order": order,
            "n_slides": len(order)}


def verify_template(session: Any, pid: str) -> dict:
    """Address-level read-back of the created template: 16 slides in source order; every
    box carries exactly its expected text; each token literal occurs exactly once; all 57
    image slots present on their slides; and NO digit-bearing text anywhere — the section's
    static chrome carries no digits, so any digit is residual real data."""
    back = read_back_text(session, pid)
    expected = template_text_inventory()
    problems: list[str] = []
    if back["slide_order"] != list(SLIDE_IDS):
        problems.append(f"slide order {back['slide_order']} != template model")
    for oid, (sid, text) in expected.items():
        got = back["texts"].get(oid)
        if got is None:
            problems.append(f"missing box {oid}")
        elif got != (sid, text):
            problems.append(f"text mismatch at {oid}: got {got!r} want {(sid, text)!r}")
    for oid in back["texts"]:
        if oid not in expected:
            problems.append(f"unexpected text box {oid}")
    all_text = "\n".join(t for _s, t in back["texts"].values())
    for tok, want in FB_TOKENS:
        n = all_text.count(_lit(tok))
        if n != want:
            problems.append(f"token {tok}: {n} occurrences, declared {want}")
    for img_oid, sid in template_image_slots().items():
        if back["images"].get(img_oid) != sid:
            problems.append(f"image {img_oid} missing or on wrong slide")
    for oid, sid in back["images"].items():
        if oid not in template_image_slots():
            problems.append(f"unexpected image {oid} on {sid}")
    for oid, (_sid, text) in back["texts"].items():
        if any(ch.isdigit() for ch in text):
            problems.append(f"digit-bearing text (residual data?) at {oid}: {text!r}")
    return {"ok": not problems, "problems": problems,
            "boxes": len(back["texts"]), "images": len(back["images"])}


# ============================== RENDER (per week) ==============================
import os  # noqa: E402


class RenderVerifyError(RuntimeError):
    """The rendered deck failed read-back verification. The file is KEPT (its id is in the
    message) so the failure can be inspected — but the job fails; a deck that flunks its own
    read-back is never handed to the caller as done."""


def configured_fb_template_id() -> Optional[str]:
    return (os.environ.get("DECK_FB_TEMPLATE_ID") or "").strip() or None


def _token_requests(tokens: dict) -> list[dict]:
    """One replaceAllText per DECLARED token (render module's registry, not the payload's
    keys) with value-or-"" — a {{literal}} can never survive, and an undeclared payload key
    can never inject text into the deck.

    A non-None, non-str value RAISES (review 2026-08-02): silently rendering it as absence
    is the wrong-type-read-hiding-behind-an-expected-gap defect class PR #52's review caught
    in the card layer. A type bug must fail loud, never ship as a blank."""
    reqs = []
    for tok in TOKEN_NAMES:
        val = tokens.get(tok)
        if val is not None and not isinstance(val, str):
            raise TypeError(f"token {tok} carries {type(val).__name__} {val!r} — token "
                            f"values are str or None (None = absent); a wrong type must "
                            f"fail loud, not render as absence")
        reqs.append({"replaceAllText": {
            "containsText": {"text": _lit(tok), "matchCase": True},
            "replaceText": val or ""}})
    return reqs


def run_fb_render(payload: dict, template_id: str, name: Optional[str] = None,
                  session: Any = None) -> dict:
    """Copy the template -> fill the 4 tokens (value-or-"") -> READ BACK before done.

    The real-deck template carries no generated images and no deletable slides: HUMAN
    slides ship laid out and empty (the owner pastes her screenshots), an absent token
    value renders as an empty box (invisible), never as a zero. Every generated deck is a
    NEW file; the template is only ever a copy SOURCE; the live source deck is refused at
    every write primitive (guard)."""
    if session is None:
        from ingest.drive import _authorized_session  # noqa: PLC0415
        session = _authorized_session(write=True)

    from web.deck_parent import require_deck_parent  # noqa: PLC0415 — request-time, mirrors siblings

    deck_name = name or DECK_NAME.format(week=payload["week"])
    parent = require_deck_parent(session)
    new_id = drive_copy(session, template_id, deck_name, parent=parent)
    tier_report: Optional[dict] = None
    try:
        slides_batch_update(session, new_id, _token_requests(payload["tokens"]))
        if payload.get("tier1a"):
            # Tier-1a slot cards (docs/fb-tier1a-build-2026-08-04): composed and placed
            # on the COPY only; an absent slot keeps its grey placeholder. Import is
            # function-local (the module imports deck_facebook, which api imports late).
            from web import deck_fb_tier1a as t1a  # noqa: PLC0415
            tier_report = t1a.apply_tier1a(session, new_id, payload)
    except Exception:
        # Infrastructure failure mid-render: remove the half-built copy rather than leave a
        # deck-shaped orphan that LOOKS generated. (Verification failures below do the
        # opposite on purpose — the file is the evidence.)
        drive_delete(session, new_id)
        raise

    try:
        report = verify_render(session, new_id, payload)
    except Exception as exc:
        raise RenderVerifyError(
            f"verification could not complete for {new_id}: {exc} — deck kept at "
            f"https://docs.google.com/presentation/d/{new_id}/edit") from exc
    if not report["ok"]:
        raise RenderVerifyError(
            f"rendered deck {new_id} failed read-back: {report['problems']} — file kept "
            f"for inspection at https://docs.google.com/presentation/d/{new_id}/edit")
    return {"presentation_id": new_id,
            "url": f"https://docs.google.com/presentation/d/{new_id}/edit",
            "name": deck_name, "week": payload["week"], "verify": report,
            "tier1a": tier_report}


def _expected_render_inventory(payload: dict) -> dict[str, tuple[str, str]]:
    """The rendered deck's expected text, address by address: the template inventory with
    every token literal substituted value-or-""."""
    exp: dict[str, tuple[str, str]] = {}
    for oid, (sid, text) in template_text_inventory().items():
        for tok, _c in FB_TOKENS:
            lit = _lit(tok)
            if lit in text:
                val = payload["tokens"].get(tok)
                text = text.replace(lit, val if isinstance(val, str) else "")
        exp[oid] = (sid, text)
    if payload.get("tier1a"):
        # The one source-declaration line the Tier-1a apply adds on S02 — expected by
        # address and exact text, like every other box.
        from web import deck_fb_tier1a as t1a  # noqa: PLC0415
        exp[t1a.SRC_NOTE_OID] = (t1a.SRC_NOTE_SLIDE, t1a.src_note_text(payload.get("asof")))
    return exp


def verify_render(session: Any, pid: str, payload: dict) -> dict:
    """Read-back gate (STOP CONDITIONS live here) — BY ADDRESS, not by substring (review
    2026-08-02; web/deck_full_api.py:168 documents the rule): every box carries EXACTLY its
    expected text (tokens substituted); no residual {{; no unexpected boxes; every template
    image slot still present on its slide; 16 slides in template order."""
    back = read_back_text(session, pid)
    expected = _expected_render_inventory(payload)
    problems: list[str] = []
    for oid, (sid, text) in expected.items():
        got = back["texts"].get(oid)
        if got is None:
            problems.append(f"missing box {oid}")
        elif got != (sid, text):
            problems.append(f"text mismatch at {oid}: got {got[1]!r} want {text!r}")
    for oid, (sid, _t) in back["texts"].items():
        if oid not in expected:
            problems.append(f"unexpected text box {oid} on {sid}")
    all_text = "\n".join(t for _s, t in back["texts"].values())
    if "{{" in all_text:
        problems.append("residual token literal in rendered deck")
    for img_oid, sid in template_image_slots().items():
        if back["images"].get(img_oid) != sid:
            problems.append(f"image {img_oid} missing or on wrong slide")
    if back["slide_order"] != list(SLIDE_IDS):
        problems.append(f"slides={back['slide_order']} expected template order")
    return {"ok": not problems, "problems": problems, "slides": back["n_slides"]}
