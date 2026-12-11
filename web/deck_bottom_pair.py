"""Weekly Deck — SECOND bottom-performer card (bottom-threshold platforms only).

The deck consumer's ask (julia.fenn 2026-08-03, owner-confirmed): "2 instead of one
post, when there are more than one bottom performer in-feed and reel". RENDERING only —
selection stays #56's threshold rule (web/deck_config.py BOTTOM_REACH_THRESHOLDS):
card 1 = bottom[0] (the weakest by the cohort's ranking metric), card 2 = bottom[1]
(second-weakest), left-to-right weakest-first — the same #1-then-#2 convention the Top
slides use, and the same order the preview lists. Rendering never re-sorts selection.

HOW, without touching the template (the owner's artifact): at generate time, ON THE
COPY, the bottom slide's own elements are duplicated — duplicateObject preserves style
exactly — and both cards are laid onto the TOP slide's proven two-card geometry. The
raw transforms below are copied verbatim from the tokenized template's top slides
(every element shares the same base size as its top-slide counterpart: images
23550x51200 EMU, text boxes 3000000x3000000 EMU — verified 2026-08-03 against
DECK_TEMPLATE_ID), so every target rect is one that already renders correctly in
production.

DEGRADES, all absent-not-placeholder:
  * fewer than two bottoms, or a platform without BOTTOM_REACH_THRESHOLDS
    (YouTube/LinkedIn/Facebook): NOTHING here runs — the slide is byte-identical to
    the single-card render, and the #56 absence line still owns the zero case.
  * a card-2 image that doesn't resolve: its DUPLICATED slot is DELETED — the
    duplicate starts life holding card 1's already-injected real image, and leaving
    it would silently show the WRONG post.
  * any batch failure: the per-kind batch is atomic, so that slide stays exactly
    today's one-card layout (card 1 untouched, no orphaned second-card furniture).
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

# One batchUpdate per kind builds the whole second card. Element ids below are the
# tokenized template's own (they survive drive.files.copy, like every other slot map in
# this package); `dup` ids are minted per-copy so they can never collide (each
# generation is a fresh copy). Layout targets are RENDERED RECTS in POINTS
# (x, y, w, h), copied from the template's top slides:
#   static card1 <- s3 performer-1 (_150/_151/_152), card2 <- s3 performer-2
#   (_153/_154/_155); lines <- s3 reach lines (_148/_149).
#   video  card1 <- s5 performer-1 (_178/_180/_181), card2 <- s5 performer-2
#   (_179/_182/_183); lines <- s5 reach lines (_175/_177).
# Rects, not transforms, ON PURPOSE: replaceImage (which already ran on card 1's slots)
# RE-NORMALIZES an element's size/transform decomposition around the new image, so a
# transform copied from the template renders garbage on a replaced slot — measured on
# the first W31 two-cards build (stat cards squashed to ~26pt). The injector reads each
# element's CURRENT decomposition off the live copy and computes the scale that lands
# the target rect. Text lines are position-only moves (their scale is never touched, so
# their text keeps rendering at the template's own font size).
SECOND_BOTTOM: dict[str, dict[str, Any]] = {
    "static": {
        "line_src": "g4098ae9ce22_0_164", "line_dup": "vd2_bot2_static_line",
        "line1_pos": (113.9, 96.2), "line2_pos": (428.0, 96.2),
        "panels": (
            ("g4098ae9ce22_0_166", "vd2_bot2_static_post",
             (3.4, 133.0, 185.9, 243.8), (359.3, 133.0, 190.9, 230.3)),
            ("g4098ae9ce22_0_167", "vd2_bot2_static_eng",
             (184.8, 133.0, 177.2, 114.6), (547.1, 133.0, 177.2, 114.6)),
            ("g4098ae9ce22_0_168", "vd2_bot2_static_over",
             (184.8, 257.7, 177.2, 106.6), (547.1, 257.7, 177.2, 103.5)),
        ),
        "second_label": "impressions",
    },
    "video": {
        "line_src": "g4098ae9ce22_0_192", "line_dup": "vd2_bot2_video_line",
        "line1_pos": (58.3, 86.6), "line2_pos": (382.7, 86.6),
        "panels": (
            ("g4098ae9ce22_0_194", "vd2_bot2_video_post",
             (23.0, 118.6, 165.5, 271.7), (367.2, 116.4, 169.4, 276.1)),
            ("g4098ae9ce22_0_195", "vd2_bot2_video_eng",
             (191.6, 121.3, 162.3, 116.7), (538.6, 116.4, 162.3, 117.5)),
            ("g4098ae9ce22_0_196", "vd2_bot2_video_over",
             (191.6, 241.0, 162.3, 133.4), (538.6, 239.9, 162.3, 128.3)),
        ),
        "second_label": "views",
    },
}

_EMU_PER_PT = 12700


def active_kinds(deck: dict) -> list[str]:
    """The formats a second bottom card applies to: bottom-THRESHOLD platforms (the
    bottom_threshold block is the gate — only they carry it, #56) with >= 2 bottoms.
    Everything else returns [] and renders byte-identically to today."""
    out = []
    for kind in ("static", "video"):
        grp = (deck.get("performers") or {}).get(kind) or {}
        if grp.get("bottom_threshold") is not None and len(grp.get("bottom") or []) >= 2:
            out.append(kind)
    return out


def second_line_text(deck: dict, kind: str) -> str:
    """Card 2's compact reach line — bottom[1]'s numbers in the exact voice of the
    compact lines the other five boxes use ('Reached 252K · 631K impressions'), with
    the same per-half honesty (a missing metric drops its half, never renders 0)."""
    from web import deck_generate as gen  # noqa: PLC0415
    reach = gen._reach(deck, kind, "bottom", 1)
    second = gen._views(deck, kind, "bottom", 1)
    label = SECOND_BOTTOM[kind]["second_label"]
    parts = ([f"Reached {reach}"] if reach else []) + ([f"{second} {label}"] if second else [])
    return " · ".join(parts)


def _abs_tf(scale_x: float, scale_y: float, x_pt: float, y_pt: float) -> dict:
    return {"applyMode": "ABSOLUTE",
            "transform": {"scaleX": scale_x, "scaleY": scale_y,
                          "translateX": int(x_pt * _EMU_PER_PT),
                          "translateY": int(y_pt * _EMU_PER_PT), "unit": "EMU"}}


def read_geometry(session, presentation_id: str) -> dict[str, dict]:
    """{objectId: {'w': base_w_emu, 'h': base_h_emu, 'sx': scaleX, 'sy': scaleY}} for
    every element on the COPY — the CURRENT decomposition, which for card 1's image
    slots is post-replaceImage (re-normalized), not the template's. An id absent from
    the result was deleted (delete-on-miss) and must be skipped."""
    r = session.get(
        f"https://slides.googleapis.com/v1/presentations/{presentation_id}",
        params={"fields": "slides(pageElements(objectId,size,transform))"})
    if r.status_code != 200:
        raise RuntimeError(f"presentations.get {r.status_code}: {r.text[:200]}")
    out: dict[str, dict] = {}
    for sl in (r.json().get("slides") or []):
        for el in (sl.get("pageElements") or []):
            size, tf = el.get("size") or {}, el.get("transform") or {}
            out[el["objectId"]] = {
                "w": ((size.get("width") or {}).get("magnitude") or 0),
                "h": ((size.get("height") or {}).get("magnitude") or 0),
                "sx": tf.get("scaleX", 1.0), "sy": tf.get("scaleY", 1.0),
            }
    return out


def _rect_tf(geom: dict, rect: tuple) -> dict:
    """The ABSOLUTE transform that renders an element of CURRENT base size `geom` into
    the target rect (pt). rendered = base_size x scale, so scale = target / base."""
    x, y, w, h = rect
    return _abs_tf(w * _EMU_PER_PT / geom["w"], h * _EMU_PER_PT / geom["h"], x, y)


def geometry_requests(kind: str, geometry: dict[str, dict],
                      dead_sources: Optional[set] = None) -> tuple[list[dict], set]:
    """(requests, live_dups): duplicate card 1's elements + move BOTH cards onto the
    top-slide two-card layout. Image scales are computed against each element's CURRENT
    base size from `geometry` (see SECOND_BOTTOM's rects-not-transforms note); the
    duplicate inherits its source's decomposition, so one read serves both. Text lines
    move position-only (their template scale is preserved). A source that is dead
    (panel injector's delete-on-miss) or absent from the live geometry is skipped
    entirely — not duplicated, not moved — so card 2 mirrors card 1's degraded shape
    instead of erroring the whole batch."""
    dead_sources = dead_sources or set()
    cfg = SECOND_BOTTOM[kind]
    reqs: list[dict] = []
    live_dups: set = set()
    line_geom = geometry.get(cfg["line_src"])
    if line_geom and cfg["line_src"] not in dead_sources:
        reqs.append({"duplicateObject": {"objectId": cfg["line_src"],
                                         "objectIds": {cfg["line_src"]: cfg["line_dup"]}}})
        live_dups.add(cfg["line_dup"])
        for oid, (x, y) in ((cfg["line_src"], cfg["line1_pos"]),
                            (cfg["line_dup"], cfg["line2_pos"])):
            reqs.append({"updatePageElementTransform": {
                "objectId": oid, **_abs_tf(line_geom["sx"], line_geom["sy"], x, y)}})
    for src, dup, rect1, rect2 in cfg["panels"]:
        geom = geometry.get(src)
        if not geom or src in dead_sources or not geom["w"] or not geom["h"]:
            continue
        reqs.append({"duplicateObject": {"objectId": src, "objectIds": {src: dup}}})
        live_dups.add(dup)
        reqs.append({"updatePageElementTransform": {"objectId": src, **_rect_tf(geom, rect1)}})
        reqs.append({"updatePageElementTransform": {"objectId": dup, **_rect_tf(geom, rect2)}})
    return reqs, live_dups


def inject_second_bottom(session, presentation_id: str, deck: dict,
                         fetcher: Optional[Callable] = None,
                         dead_slots: Optional[list] = None) -> dict:
    """Build the second bottom card for every active kind: resolve card 2's images
    FIRST (no slide mutation on failure), then ONE atomic batch per kind — duplicate +
    move + replaceImage + delete-on-miss + card 2's reach line. Re-hosted temp Drive
    files are always cleaned in finally. Returns the injector-result counts."""
    from web import deck_cards  # noqa: PLC0415
    from web import deck_generate as gen  # noqa: PLC0415
    from web import deck_images as di  # noqa: PLC0415

    kinds = active_kinds(deck)
    result: dict[str, Any] = {"active": kinds, "cards": [], "post_images": [],
                              "lines": [], "deleted": []}
    if not kinds:
        return result
    dead = set(dead_slots or [])
    # ONE live read serves both kinds: current size/transform decompositions (card 1's
    # image slots are post-replaceImage) + ground truth on which slots still exist.
    geometry = read_geometry(session, presentation_id)
    for kind in kinds:
        cfg = SECOND_BOTTOM[kind]
        perf = deck["performers"][kind]["bottom"][1]
        post_dup = cfg["panels"][0][1]
        eng_dup, over_dup = cfg["panels"][1][1], cfg["panels"][2][1]
        # --- resolve card-2 content BEFORE any slide mutation ---------------
        eng_png = over_png = None
        try:
            eng_png, over_png = deck_cards.engagement_card(perf), deck_cards.overview_card(perf)
        except Exception:  # noqa: BLE001 — card render glitch -> those dups delete
            pass
        post_img: Optional[tuple[str, Any]] = None
        native = perf.get("native_post_id")
        if native and perf.get("platform") == "youtube":
            post_img = ("url", di.youtube_thumb_url(str(native)))
        elif native and fetcher:
            try:
                p = fetcher(perf.get("platform"), native)
                if p and Path(p).is_file():
                    post_img = ("path", Path(p))
            except Exception:  # noqa: BLE001 — fetch glitch -> stats-card-only card 2
                post_img = None
        upload_items: list[tuple[str, bytes, str]] = []
        if post_img and post_img[0] == "path":
            try:
                upload_items.append((post_dup, Path(post_img[1]).read_bytes(), "image/jpeg"))
            except Exception:  # noqa: BLE001
                post_img = None
        if eng_png:
            upload_items.append((eng_dup, eng_png, "image/png"))
        if over_png:
            upload_items.append((over_dup, over_png, "image/png"))
        temp_ids: list[str] = []
        try:
            slot_url, temp_ids, _failed = di._upload_many(session, upload_items)
            replacements: dict[str, tuple[str, str]] = {}
            if post_img and post_img[0] == "url":
                replacements[post_dup] = (str(post_img[1]), "CENTER_CROP")
            for slot, url in slot_url.items():
                replacements[slot] = (url, "CENTER_CROP" if slot == post_dup else "CENTER_INSIDE")
            reqs, live_dups = geometry_requests(kind, geometry, dead_sources=dead)
            for dup in list(replacements):
                if dup not in live_dups:
                    del replacements[dup]
            reqs += [{"replaceImage": {"imageObjectId": d, "url": u, "imageReplaceMethod": m}}
                     for d, (u, m) in replacements.items()]
            deletes = [d for d in (post_dup, eng_dup, over_dup)
                       if d in live_dups and d not in replacements]
            reqs += [{"deleteObject": {"objectId": d}} for d in deletes]
            if cfg["line_dup"] in live_dups:
                reqs += gen._sized_text_ops(cfg["line_dup"], second_line_text(deck, kind))
            di._batch_update(session, presentation_id, reqs)
            result["cards"] += [d for d in (eng_dup, over_dup) if d in replacements]
            if post_dup in replacements:
                result["post_images"].append(post_dup)
            if cfg["line_dup"] in live_dups:
                result["lines"].append(cfg["line_dup"])
            result["deleted"] += deletes
        except Exception as exc:  # noqa: BLE001 — the batch is atomic: this kind's slide
            # stays today's one-card layout; the other kind still gets its second card.
            result.setdefault("errors", []).append(f"{kind}: {exc}")
        finally:
            di._delete_many(session, temp_ids)
    return result
