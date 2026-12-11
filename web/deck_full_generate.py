"""Generate the full weekly deck from the master template, and READ BACK every token.

The template (`web/deck_full_template.py`) holds 361 `{{token}}` boxes; `deck_full.assemble()`
produces exactly 361 values. This module is the join, and it is written so that all three ways
that join can be wrong FAIL LOUDLY rather than shipping a deck that looks finished:

  1. A value with no box.  `replaceAllText` reports `occurrencesChanged`. A token whose count
     is 0 had nowhere to land, so its number silently vanished from the deck. That is the
     failure mode hardest to spot by eye — the slide simply reads as if that figure was never
     part of the design. `_check_occurrences()` raises and names every such token.
  2. A box with no value.  Any `{{...}}` still on a slide after the fill means the template
     carries a token the assembler does not know. It is never left to ship: `_sweep_unfilled()`
     overwrites it with a visible error state AND raises, so the artifact cannot quietly
     contain template syntax and the caller cannot quietly succeed.
  3. A value that landed in the wrong place.  `verify()` reads the presentation back with
     presentations.get and compares EVERY token against the value `assemble()` produced, at
     the exact shape or table cell `slots()` addresses — not by searching the deck for the
     string, which would pass on a value rendered on the wrong slide.

The master template is READ-ONLY here, exactly as `deck_generate` treats its own: generation
only ever copies it.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from web import deck_full, deck_full_template as tpl

DRIVE_COPY = "https://www.googleapis.com/drive/v3/files/{fid}/copy"
TOKEN_RE = re.compile(r"\{\{[a-zA-Z0-9_]{1,64}\}\}")

# What an unfilled box becomes. Deliberately loud and deliberately not blank: a blank box
# would read as "this week had nothing to report", which is a claim about the data. This is a
# claim about the deck.
UNFILLED_MARK = "[TEMPLATE ERROR — unfilled token]"


# --------------------------------------------------------------------------- #
# REST
# --------------------------------------------------------------------------- #
def _copy(session, file_id: str, name: str, parent: Optional[str] = None) -> str:
    body: dict[str, Any] = {"name": name}
    if parent:
        body["parents"] = [parent]
    resp = session.post(DRIVE_COPY.format(fid=file_id),
                        params={"fields": "id", "supportsAllDrives": "true"},
                        json=body)
    if resp.status_code != 200:
        raise RuntimeError(f"drive.files.copy failed ({resp.status_code}): "
                           f"{(resp.text or '')[:300]}")
    return resp.json()["id"]


def _get(session, pid: str) -> dict:
    resp = session.get(tpl.SLIDES_GET.format(pid=pid))
    if resp.status_code != 200:
        raise RuntimeError(f"presentations.get failed ({resp.status_code}): "
                           f"{(resp.text or '')[:300]}")
    return resp.json()


def effective_tokens(tokens: dict[str, str]) -> tuple[dict[str, str], dict[str, dict]]:
    """The text actually sent to the slides, plus the shrink plan that made it fit.

    Returns (text_by_token, plan). For all but a handful of tokens the text is the assembler's
    value byte for byte. Where a value cannot fit its slot even at the readability floor it is
    truncated and MARKED — `plan[token]["truncated"]` is True, and every caller reports it,
    because a shortened caption the reader cannot tell is shortened is a quotation the deck
    never verified.
    """
    plan = tpl.shrink_plan(tokens)
    text = {t: ("" if v is None else str(v)) for t, v in tokens.items()}
    for t, p in plan.items():
        text[t] = p["text"]
    return text, plan


def replace_requests(tokens: dict[str, str]) -> list[dict]:
    """One replaceAllText per token, in the spec's own order.

    EVERY token is replaced, including the ones whose value is the empty string — that is what
    stops an absent value leaving a literal `{{token}}` on the slide. The empty value is the
    honest form for exactly the tokens the spec says render nothing (a variant marker on a
    week with no variant, a coverage note at full coverage); it is not a substitute for the
    em dash, which the assembler supplies as a real value.
    """
    text, _ = effective_tokens(tokens)
    return [{"replaceAllText": {"containsText": {"text": "{{" + t + "}}", "matchCase": True},
                                "replaceText": text.get(t, "")}}
            for t in [r["token"] for r in deck_full.token_spec()]]


def shrink_requests(plan: dict[str, dict]) -> list[dict]:
    """updateTextStyle ops sizing each over-long value to its box, at its own address.

    Applied AFTER the token fill, in the same batch chain, so the value is already in the
    shape. Addressed by objectId (and cellLocation inside the trend grids) rather than by
    searching for the text — the same reason `verify()` reads back by address.
    """
    slots = tpl.slots()
    reqs: list[dict] = []
    for token, p in plan.items():
        slot = slots.get(token)
        if not slot:
            continue
        op: dict[str, Any] = {
            "objectId": slot["object_id"], "textRange": {"type": "ALL"},
            "style": {"fontSize": {"magnitude": p["pt"], "unit": "PT"}},
            "fields": "fontSize"}
        if slot["cell"] is not None:
            op["cellLocation"] = {"rowIndex": slot["cell"][0], "columnIndex": slot["cell"][1]}
        reqs.append({"updateTextStyle": op})
    return reqs


# --------------------------------------------------------------------------- #
# Read-back
# --------------------------------------------------------------------------- #
def _shape_text(shape: dict) -> str:
    return "".join(te.get("textRun", {}).get("content", "")
                   for te in (shape.get("text", {}) or {}).get("textElements", []))


def read_back(session, pid: str) -> dict[str, Any]:
    """Every piece of text in the presentation, addressed the way `slots()` addresses it.

    Returns {"shapes": {object_id: text}, "cells": {(table_id, r, c): text},
             "slide_of": {object_id: 1-based slide number}, "slides": n}.
    """
    p = _get(session, pid)
    shapes: dict[str, str] = {}
    cells: dict[tuple, str] = {}
    slide_of: dict[str, int] = {}
    for n, sl in enumerate(p.get("slides", []), start=1):
        for el in sl.get("pageElements", []):
            oid = el.get("objectId")
            slide_of[oid] = n
            if "shape" in el:
                shapes[oid] = _shape_text(el["shape"]).rstrip("\n")
            elif "table" in el:
                for ri, row in enumerate(el["table"].get("tableRows", [])):
                    for ci, cell in enumerate(row.get("tableCells", [])):
                        cells[(oid, ri, ci)] = "".join(
                            te.get("textRun", {}).get("content", "")
                            for te in (cell.get("text", {}) or {}).get("textElements", [])
                        ).rstrip("\n")
    return {"shapes": shapes, "cells": cells, "slide_of": slide_of,
            "slides": len(p.get("slides", [])), "title": p.get("title")}


def rendered_value(back: dict, token: str, slot: dict) -> Optional[str]:
    """What actually rendered in `token`'s own slot — None when the slot is not in the deck."""
    if slot["cell"] is None:
        return back["shapes"].get(slot["object_id"])
    r, c = slot["cell"]
    return back["cells"].get((slot["object_id"], r, c))


def verify(session, pid: str, tokens: dict[str, str]) -> dict[str, Any]:
    """Compare EVERY token's rendered text to the value assemble() produced, cell by cell.

    The comparison is against the EFFECTIVE text — the assembler's value, or its marked
    truncation where one was unavoidable. `truncated` is returned separately and never folded
    into the pass count: a deck can be 361/361 correct and still have shortened three
    captions, and the report must say so rather than let a clean number hide it.
    """
    back = read_back(session, pid)
    slots = tpl.slots()
    want_by_token, plan = effective_tokens(tokens)
    ok, bad, missing = [], [], []
    for token in tokens:
        slot = slots.get(token)
        if slot is None:
            missing.append({"token": token, "why": "no slot in template"})
            continue
        got = rendered_value(back, token, slot)
        want_s = want_by_token.get(token, "")
        if got is None:
            missing.append({"token": token, "why": f"slot {slot['object_id']} absent"})
        elif got == want_s:
            ok.append(token)
        else:
            bad.append({"token": token, "slide": slot["slide"],
                        "want": want_s[:160], "got": (got or "")[:160]})
    return {"checked": len(tokens), "ok": len(ok), "failed": bad, "missing": missing,
            "residual": residual_tokens(back), "back": back,
            "shrunk": {t: p["pt"] for t, p in plan.items()},
            "truncated": sorted(t for t, p in plan.items() if p["truncated"])}


def residual_tokens(back: dict) -> list[dict]:
    """Any `{{...}}` still on a slide — a box the assembler never filled."""
    out = []
    for oid, text in back["shapes"].items():
        for m in TOKEN_RE.findall(text or ""):
            out.append({"object_id": oid, "slide": back["slide_of"].get(oid), "token": m})
    for (oid, r, c), text in back["cells"].items():
        for m in TOKEN_RE.findall(text or ""):
            out.append({"object_id": oid, "slide": back["slide_of"].get(oid),
                        "cell": [r, c], "token": m})
    return out


# --------------------------------------------------------------------------- #
# Generate
# --------------------------------------------------------------------------- #
def _check_occurrences(tokens: dict[str, str], replies: list[dict],
                       url: Optional[str] = None) -> None:
    order = [r["token"] for r in deck_full.token_spec()]
    zero = [t for t, rep in zip(order, replies)
            if not (rep.get("replaceAllText") or {}).get("occurrencesChanged", 0)]
    if zero:
        # The URL rides along because the copy already EXISTS by the time we can detect this:
        # a failure that orphans a Drive file without naming it leaves someone hunting for it.
        raise RuntimeError(
            f"{len(zero)} token(s) had NO box in the template — their values are absent from "
            f"the generated deck, not blank on it: {zero[:12]}. The template and the spec are "
            f"out of sync; rebuild the template with `python -m web.deck_full_template create`."
            + (f" The incomplete deck this run created is {url} — delete it." if url else ""))


def _sweep_unfilled(session, pid: str) -> list[dict]:
    """Replace any surviving `{{token}}` with a visible error state, and report it.

    The caller raises on a non-empty result. The overwrite happens FIRST so that the deck left
    behind can never contain template syntax, even though the run is about to fail.

    The overwrite is POSITIONAL, and only where the shape's ENTIRE text is the token. That is
    the shape of a template box, and it is deliberately not the shape of data: a caption that
    happens to contain `{{...}}` is Founder's text, and a blanket replaceAllText would rewrite
    his words to say "[TEMPLATE ERROR]". Such a caption is still REPORTED — the run still
    fails and names it — it is simply not falsified on the way out.
    """
    back = read_back(session, pid)
    residual = residual_tokens(back)
    ops: list[dict] = []
    for oid, text in back["shapes"].items():
        if TOKEN_RE.fullmatch((text or "").strip()):
            ops += [{"deleteText": {"objectId": oid, "textRange": {"type": "ALL"}}},
                    {"insertText": {"objectId": oid, "insertionIndex": 0,
                                    "text": UNFILLED_MARK}}]
    for (oid, r, c), text in back["cells"].items():
        if TOKEN_RE.fullmatch((text or "").strip()):
            loc = {"rowIndex": r, "columnIndex": c}
            ops += [{"deleteText": {"objectId": oid, "cellLocation": loc,
                                    "textRange": {"type": "ALL"}}},
                    {"insertText": {"objectId": oid, "cellLocation": loc,
                                    "insertionIndex": 0, "text": UNFILLED_MARK}}]
    if ops:
        tpl._batch(session, pid, ops)
    return residual


def generate_full_deck(session, template_id: str, tokens: dict[str, str],
                       name: str) -> dict[str, Any]:
    """Clone the template and fill all 376 tokens. Raises on any of the three join failures."""
    declared = {r["token"] for r in deck_full.token_spec()}
    if set(tokens) != declared:
        raise AssertionError(
            f"token set is not the spec's — unfilled: {sorted(declared - set(tokens))[:8]}; "
            f"undeclared: {sorted(set(tokens) - declared)[:8]}")

    from web.deck_parent import require_deck_parent  # noqa: PLC0415 — request-time, mirrors siblings

    _, plan = effective_tokens(tokens)
    parent = require_deck_parent(session)
    pid = _copy(session, template_id, name, parent=parent)
    replies = tpl._batch(session, pid, replace_requests(tokens))
    _check_occurrences(tokens, replies, tpl.PRESENTATION_URL.format(pid=pid))
    if plan:
        tpl._batch(session, pid, shrink_requests(plan))

    residual = _sweep_unfilled(session, pid)
    occ = sum((r.get("replaceAllText") or {}).get("occurrencesChanged", 0) for r in replies)
    out = {"id": pid, "url": tpl.PRESENTATION_URL.format(pid=pid), "occurrences": occ,
           "tokens": len(tokens), "name": name, "residual": residual,
           "shrunk": {t: p["pt"] for t, p in plan.items()},
           "truncated": sorted(t for t, p in plan.items() if p["truncated"])}
    if residual:
        raise RuntimeError(
            f"{len(residual)} unfilled `{{{{token}}}}` box(es) survived the fill and have been "
            f"overwritten with {UNFILLED_MARK!r} in {out['url']}: "
            f"{sorted({r['token'] for r in residual})[:8]}. The template declares a token the "
            f"assembler does not fill.")
    return out
