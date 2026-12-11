"""Weekly Deck — performer two-panel injection (real post image + reconstructed stats card).

This REPLACES refinement-3's generic platform badge. The original deck's performer slides are two
panels per performer: the REAL winning-post image (left) + a Sprout analytics panel (right). We
reconstruct both — the post image here (B), the stats card in web/deck_cards.py (C) — and inject
them into the master's own per-performer slots (geometry confirmed via presentations.get), so the
layout is faithful with no position-guessing.

Per-platform post-image retrievability (B):
  * YouTube   -> https://i.ytimg.com/vi/<id>/hqdefault.jpg  — STABLE public URL, no token, no
                 re-host. Handed straight to Slides.
  * Instagram -> matcher/thumbs.py Graph media (signed/expiring) — cache-first on a PERSISTENT
                 dir keyed on native_post_id (/data hosted, var/ local); the cached jpg is
                 re-hosted to Drive (anyone:reader), replaceImage'd, then deleted in `finally`.
  * Facebook / LinkedIn -> opaque / no public image API -> no post image (stats-card-only). Accepted.

Robustness vs the old screenshot path: per-SLOT degrade (each performer resolved independently in
its own batchUpdate; a miss deletes just that slot so the sample never shows, and the stats card
still stands — the deck never fails or hangs); a persistent cache so a once-fetched image is stable
across redeploys; and airtight `finally` cleanup of every re-hosted temp Drive file.
"""
from __future__ import annotations

import concurrent.futures as _futures
from pathlib import Path
from typing import Any, Callable, Optional

from db import db

ROOT = Path(__file__).resolve().parent.parent

# Drive uploads/deletes + Graph fetches are independent I/O — run them on a bounded thread pool so a
# deck build is ~N parallel waves instead of ~N serial round-trips (the Cloudflare-524 root cause).
# google-auth's AuthorizedSession (a requests.Session) is safe for concurrent distinct requests.
_PARALLEL_WORKERS = 8

# (kind, bucket, idx, post_slot, engagement_slot, overview_slot) per performer — the post image
# goes in the tall left slot; the two stacked right slots hold the reconstructed stats card (C).
PERFORMER_PANELS: tuple[tuple[str, str, int, str, str, str], ...] = (
    ("static", "top", 0, "g4098ae9ce22_0_150", "g4098ae9ce22_0_151", "g4098ae9ce22_0_152"),
    ("static", "top", 1, "g4098ae9ce22_0_153", "g4098ae9ce22_0_154", "g4098ae9ce22_0_155"),
    ("static", "bottom", 0, "g4098ae9ce22_0_166", "g4098ae9ce22_0_167", "g4098ae9ce22_0_168"),
    ("video", "top", 0, "g4098ae9ce22_0_178", "g4098ae9ce22_0_180", "g4098ae9ce22_0_181"),
    ("video", "top", 1, "g4098ae9ce22_0_179", "g4098ae9ce22_0_182", "g4098ae9ce22_0_183"),
    ("video", "bottom", 0, "g4098ae9ce22_0_194", "g4098ae9ce22_0_195", "g4098ae9ce22_0_196"),
)
POST_SLOTS = tuple(p[3] for p in PERFORMER_PANELS)
ENGAGEMENT_SLOTS = tuple(p[4] for p in PERFORMER_PANELS)
OVERVIEW_SLOTS = tuple(p[5] for p in PERFORMER_PANELS)

UPLOAD = "https://www.googleapis.com/upload/drive/v3/files?uploadType=media&fields=id"
FILES = "https://www.googleapis.com/drive/v3/files/{fid}"
PERMS = "https://www.googleapis.com/drive/v3/files/{fid}/permissions"
SLIDES_BATCH = "https://slides.googleapis.com/v1/presentations/{pid}:batchUpdate"


# --------------------------------------------------------------------------- #
# Image sources
# --------------------------------------------------------------------------- #
def youtube_thumb_url(native: str) -> str:
    """YouTube's stable public thumbnail — hqdefault always exists (unlike maxres). No auth."""
    return f"https://i.ytimg.com/vi/{native}/hqdefault.jpg"


def _graph_cache_dir(sub: str) -> Path:
    """Persistent thumbnail cache dir: /data hosted (survives redeploys), var/ local. Keyed inside
    by native_post_id by the matcher source. Override with DECK_THUMB_CACHE_DIR."""
    base = db.volume_path("DECK_THUMB_CACHE_DIR", "", ROOT / "var")
    return base / sub


def make_image_fetcher(token: Optional[str] = None,
                       ig_dir: Optional[Path] = None,
                       fb_dir: Optional[Path] = None) -> Callable[[Optional[str], Optional[str]], Optional[Path]]:
    """`(platform, native_post_id) -> Path | None` over the matcher's production-proven, cache-first
    Graph sources (IG matcher/thumbs.py, FB matcher/fb_thumbs.py). token defaults to
    META_SYSTEM_USER_TOKEN — absent locally (cache-only), present on hosted (misses fetch live).
    Fully graceful: any failure -> None (that performer falls to stats-card-only)."""
    from matcher.thumbs import GraphThumbnailSource  # noqa: PLC0415 — heavy, generate-time only
    from matcher.fb_thumbs import FBGraphThumbnailSource  # noqa: PLC0415

    ig = GraphThumbnailSource(ig_dir or _graph_cache_dir("thumbs"), token=token)
    fb = FBGraphThumbnailSource(fb_dir or _graph_cache_dir("fb_thumbs"), token=token)

    def fetch(platform: Optional[str], native: Optional[str]) -> Optional[Path]:
        if not native:
            return None
        src = fb if platform == "facebook" else (ig if platform == "instagram" else None)
        if src is None:
            return None
        try:
            paths = src.thumbnails_for(str(native))
            return paths[0] if paths else None
        except Exception:  # noqa: BLE001
            return None

    return fetch


def resolve_post_images(deck: dict,
                        fetcher: Optional[Callable[[Optional[str], Optional[str]], Optional[Path]]] = None
                        ) -> dict[str, tuple[str, Any]]:
    """{post_slot: ('url', str) | ('path', Path)} for performers whose post image resolves.
    YouTube -> direct URL (no fetcher needed). IG/FB -> fetcher (cache-first). LinkedIn / miss ->
    absent (the slot is then deleted -> stats-card-only). Pure aside from the injected fetcher."""
    out: dict[str, tuple[str, Any]] = {}
    fetch_tasks: list[tuple[str, str, str]] = []   # (post_slot, platform, native) for IG/FB fetches
    for kind, bucket, idx, post, _eng, _over in PERFORMER_PANELS:
        try:
            perf = deck["performers"][kind][bucket][idx]
        except (KeyError, IndexError, TypeError):
            continue
        platform, native = perf.get("platform"), perf.get("native_post_id")
        if not native:
            continue
        if platform == "youtube":
            out[post] = ("url", youtube_thumb_url(str(native)))
        elif platform in ("instagram", "facebook") and fetcher:
            fetch_tasks.append((post, platform, native))
        # linkedin / unresolved -> absent
    # The IG/FB Graph fetches are independent (distinct media ids, distinct cache dirs) — run them
    # CONCURRENTLY (cache-first, so warm = instant; cold = parallel instead of serial).
    if fetch_tasks:
        def _fetch(task: tuple[str, str, str]) -> tuple[str, Optional[Path]]:
            slot, plat, nat = task
            try:
                p = fetcher(plat, nat)
            except Exception:  # noqa: BLE001 — a fetch glitch -> stats-card-only for that slot
                return slot, None
            return slot, (Path(p) if p and Path(p).is_file() else None)
        with _futures.ThreadPoolExecutor(max_workers=min(_PARALLEL_WORKERS, len(fetch_tasks))) as ex:
            for slot, path in ex.map(_fetch, fetch_tasks):
                if path is not None:
                    out[slot] = ("path", path)
    return out


# --------------------------------------------------------------------------- #
# Drive re-host helpers (only IG post images + the C cards are re-hosted; YT is a direct URL)
# --------------------------------------------------------------------------- #
def drive_public_url(file_id: str) -> str:
    return f"https://drive.google.com/uc?export=view&id={file_id}"


def _upload_public(session, data: bytes, mime: str = "image/jpeg") -> tuple[str, str]:
    up = session.post(UPLOAD, data=data, headers={"Content-Type": mime})
    if up.status_code not in (200, 201):
        raise RuntimeError(f"drive upload failed ({up.status_code}): {(up.text or '')[:200]}")
    fid = up.json()["id"]
    # The file now exists (private). The permission grant must clean it up on ANY failure — a non-2xx
    # response OR a raise (network drop / timeout) — because the caller only registers fid for the
    # finally-cleanup AFTER this returns; an orphan here would otherwise have no cleanup path.
    try:
        pr = session.post(PERMS.format(fid=fid), json={"role": "reader", "type": "anyone"})
        ok, detail = pr.status_code in (200, 201), f"({pr.status_code}): {(pr.text or '')[:200]}"
    except Exception as exc:  # noqa: BLE001
        ok, detail = False, f"(raised): {exc}"
    if not ok:
        _safe_delete(session, fid)
        raise RuntimeError(f"drive share failed {detail}")
    return fid, drive_public_url(fid)


def _safe_delete(session, file_id: str) -> bool:
    try:
        d = session.delete(FILES.format(fid=file_id))
        return d.status_code in (200, 204, 404)
    except Exception:  # noqa: BLE001
        return False


def _batch_update(session, pid: str, requests: list[dict]) -> dict:
    resp = session.post(SLIDES_BATCH.format(pid=pid), json={"requests": requests})
    if resp.status_code != 200:
        raise RuntimeError(f"slides batchUpdate failed ({resp.status_code}): {(resp.text or '')[:200]}")
    return resp.json()


def _replace_image(session, pid: str, slot: str, url: str, method: str = "CENTER_CROP") -> None:
    """ONE replaceImage in its own batchUpdate — so one bad image can't fail the others (per-slot)."""
    _batch_update(session, pid, [{"replaceImage": {
        "imageObjectId": slot, "url": url, "imageReplaceMethod": method}}])


# --------------------------------------------------------------------------- #
# Parallel + batched primitives (the deck-build speedup — shared by all injectors)
# --------------------------------------------------------------------------- #
def _upload_many(session, items: list[tuple[str, bytes, str]]
                 ) -> tuple[dict[str, str], list[str], list[str]]:
    """Re-host many images to Drive CONCURRENTLY (the dominant cost in a deck build was the SERIAL
    upload+permission round-trips). items = [(slot, data, mime)]. Returns (slot_url, temp_ids,
    failed): slot_url maps each slot whose upload SUCCEEDED to its public URL; temp_ids is every
    Drive file created (for the finally-cleanup); failed lists slots whose upload raised. Per-item
    isolation — one bad upload never sinks the others; _upload_public cleans its own partial on a
    share failure, so temp_ids only ever holds fully-public files."""
    slot_url: dict[str, str] = {}
    temp_ids: list[str] = []
    failed: list[str] = []
    if not items:
        return slot_url, temp_ids, failed
    with _futures.ThreadPoolExecutor(max_workers=min(_PARALLEL_WORKERS, len(items))) as ex:
        futs = {ex.submit(_upload_public, session, data, mime): slot for slot, data, mime in items}
        for fut in _futures.as_completed(futs):
            slot = futs[fut]
            try:
                fid, url = fut.result()
                temp_ids.append(fid)
                slot_url[slot] = url
            except Exception:  # noqa: BLE001 — this slot falls to delete/leave-on-miss downstream
                failed.append(slot)
    return slot_url, temp_ids, failed


def _delete_many(session, file_ids: list[str]) -> int:
    """Delete many temp Drive files CONCURRENTLY (the finally-cleanup). Returns the count deleted."""
    if not file_ids:
        return 0
    with _futures.ThreadPoolExecutor(max_workers=min(_PARALLEL_WORKERS, len(file_ids))) as ex:
        return sum(ex.map(lambda fid: _safe_delete(session, fid), file_ids))


def _apply_image_writes(session, pid: str, replacements: dict[str, tuple[str, str]],
                        delete_slots: list[str]) -> tuple[list[str], list[str]]:
    """Apply ALL slide writes for a DELETE-ON-MISS injector in ONE batchUpdate where possible: a
    replaceImage per filled slot (each carrying its own replace method) + a deleteObject per
    unfilled slot. Returns (filled, deleted).

    FAST PATH: the single combined batch (1 round-trip, vs the old ~N one-request batches).
    FALLBACK: if the combined batch is rejected — a Slides batchUpdate is atomic, so one bad
    objectId/url rejects the WHOLE batch — retry per-slot, so a single bad slot can't lose the
    rest, and a replaceImage that then fails is DELETED (delete-on-miss) so the master sample never
    shows. Same end-state as the old per-slot path; far fewer round-trips on the happy path.

    replacements: {slot: (url, method)}; delete_slots: [slot]."""
    requests = [{"replaceImage": {"imageObjectId": s, "url": u, "imageReplaceMethod": m}}
                for s, (u, m) in replacements.items()]
    requests += [{"deleteObject": {"objectId": s}} for s in delete_slots]
    if not requests:
        return [], []
    try:
        _batch_update(session, pid, requests)
        return list(replacements), list(delete_slots)
    except Exception:  # noqa: BLE001 — one bad slot rejected the batch; fall back to per-slot
        pass
    filled: list[str] = []
    misses: list[str] = list(delete_slots)
    for s, (u, m) in replacements.items():
        try:
            _replace_image(session, pid, s, u, m)
            filled.append(s)
        except Exception:  # noqa: BLE001 — a failed replace falls to delete-on-miss
            misses.append(s)
    deleted: list[str] = []
    for s in misses:
        try:
            _batch_update(session, pid, [{"deleteObject": {"objectId": s}}])
            deleted.append(s)
        except Exception:  # noqa: BLE001 — a slot that won't delete is non-fatal
            continue
    return filled, deleted


# --------------------------------------------------------------------------- #
# Inject
# --------------------------------------------------------------------------- #
def inject_performer_panels(session, presentation_id: str, slot_images: dict[str, tuple[str, Any]],
                            stat_cards: Optional[dict[str, bytes]] = None) -> dict:
    """Rebuild each performer's two panels on the COPY: the real POST image (left) + the two
    reconstructed stat cards (right). The IG post images + ALL stat cards are re-hosted to Drive
    CONCURRENTLY, then every replaceImage + every delete-on-miss is applied in ONE batchUpdate
    (with a per-slot fallback) — collapsing the old ~3-round-trips-per-image into a few waves. A
    bad/unreachable image still degrades just that slot (deleted, so the master sample never
    shows); any slot left unfilled is deleted; re-hosted temp Drive files are ALWAYS cleaned up in
    `finally`. The master is never referenced.

    slot_images: {post_slot: ('url', str) | ('path', Path)} from resolve_post_images().
    stat_cards:  {engagement_slot|overview_slot: png_bytes} from deck_cards.resolve_stat_cards()."""
    stat_cards = stat_cards or {}
    all_slots = list(POST_SLOTS) + list(ENGAGEMENT_SLOTS) + list(OVERVIEW_SLOTS)
    # YouTube post images are a direct URL (no re-host); IG post images + every stat card re-host.
    replacements: dict[str, tuple[str, str]] = {}            # slot -> (url, method), pre-hosted (YT)
    upload_items: list[tuple[str, bytes, str]] = []          # (slot, data, mime) to re-host
    method_by_slot: dict[str, str] = {}
    for slot in POST_SLOTS:
        img = slot_images.get(slot)
        if not img:
            continue
        kind, value = img
        if kind == "url":
            replacements[slot] = (str(value), "CENTER_CROP")
        else:
            try:
                data = Path(value).read_bytes()
            except Exception:  # noqa: BLE001 — unreadable cached file -> delete-on-miss
                continue
            upload_items.append((slot, data, "image/jpeg"))
            method_by_slot[slot] = "CENTER_CROP"
    for slot in ENGAGEMENT_SLOTS + OVERVIEW_SLOTS:
        png = stat_cards.get(slot)
        if png:
            upload_items.append((slot, png, "image/png"))
            method_by_slot[slot] = "CENTER_INSIDE"   # whole card shows, not cropped

    temp_ids: list[str] = []
    try:
        slot_url, temp_ids, _failed = _upload_many(session, upload_items)
        for slot, url in slot_url.items():
            replacements[slot] = (url, method_by_slot[slot])
        deletes = [s for s in all_slots if s not in replacements]   # unresolved / failed -> deleted
        filled, deleted = _apply_image_writes(session, presentation_id, replacements, deletes)
        return {"filled": filled, "deleted": deleted,
                "post_images": [s for s in filled if s in POST_SLOTS],
                "cards": [s for s in filled if s not in POST_SLOTS]}
    finally:
        cleaned = _delete_many(session, temp_ids)
        if cleaned != len(temp_ids):
            import sys  # noqa: PLC0415
            print(f"[deck_images] WARNING: cleaned {cleaned}/{len(temp_ids)} temp Drive files",
                  file=sys.stderr)
