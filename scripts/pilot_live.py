"""Stage-2 live pilot — the full matcher cascade on the LABELED pairs, scored vs labels.

MEASUREMENT ONLY: read-only DB, no proposals, no writes anywhere. Every stage is
resumable (disk caches under var/); interrupting and re-running is always safe.

The labeled set: content rows with a Drive folder AND a ClickUp-linked IG post
whose permalink shortcode bridges to a MAIN-handle Sprout post carrying a native
igmed id — that igmed id is the label. The candidate window is the production
one (v_orphan_candidates semantics): main-handle non-story Sprout posts
published in [date_done-1d, date_done+14d]. Derived 2026-06-10: 79 pairs (the
bake-off's "86" counted all platforms / any handle / went_live_at anchor / no
Drive requirement — different funnel, same family).

Stages (run in order; `status` shows progress):
  derive    DB -> var/pilot_live/manifest.json (pure derive, instant)
  hydrate   candidate thumbnails via GraphThumbnailSource -> var/thumbs/
            (multi-hour: ~680-790 Graph calls, BUC-paced, cache-resumable)
  orphans   Drive asset download + ffmpeg frame sampling -> var/pilot_live/orphans/
            (mp4s deleted after frame extraction; frames + covers + tiles kept)
  hooks     Gemini caption ranker (ticket title vs window captions) — the
            recon-validated TEXT hook layer, gemini-2.5-flash over raw REST
            :generateContent, temperature=0, thinking off, strict JSON.
            Cache key = sha1(full prompt) so caption-set drift can never serve
            a stale reply. NOTE the deliberate substitution: the fixture pilot's
            agreement gate used a VISUAL adjudicator with the true target placed
            at shortlist index 0 (a pilot artifact a live adjudicator cannot
            reproduce); the live gate pairs the embedding layer with this
            INDEPENDENT text signal instead — independence is what makes
            agreement corroborating.
  run       offline cascade (pHash tau=12 -> REST @001 embeddings -> agreement)
            + scoring -> comparison table + var/pilot_live/results.json

Usage: ./.venv/bin/python scripts/pilot_live.py <derive|hydrate|orphans|hooks|run|status>
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from db import db  # noqa: E402  (loads .env: META_SYSTEM_USER_TOKEN for hydrate)
from matcher import (  # noqa: E402
    DECISION_MATCH, GraphThumbnailSource, VertexRestEmbeddingProvider, match_orphan,
)
from matcher.sources import EmbeddingProvider, HookSignalProvider  # noqa: E402

VAR = ROOT / "var" / "pilot_live"
THUMBS_DIR = ROOT / "var" / "thumbs"
MANIFEST = VAR / "manifest.json"
HOOKS_FILE = VAR / "hooks.json"
RESULTS = VAR / "results.json"
WINDOW_LO, WINDOW_HI = -1, 14
FRAMES_PER_VIDEO = 9          # pilot-identical sampling density
MAX_COVER_IMAGES = 2          # designed covers alongside a video asset
MAX_CAROUSEL_TILES = 4        # largest stills for carousel orphans
VIDEO_MIN_BYTES = 2 << 20     # below this a video is likely a junk preview
VIDEO_STREAM_BYTES = 300 << 20  # above this, stream frames over HTTP instead of downloading

GEMINI_URL = ("https://us-central1-aiplatform.googleapis.com/v1/projects/founderhq-attribution/"
              "locations/us-central1/publishers/google/models/gemini-2.5-flash:generateContent")


def _shortcode(url: Optional[str]) -> Optional[str]:
    m = re.search(r"instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)", url or "")
    return m.group(1) if m else None


def _d(s: str) -> date:
    return date.fromisoformat(s[:10])


def _safe(content_id: str) -> str:
    return content_id.replace(":", "_").replace("/", "_")


# --------------------------------------------------------------------------- #
# derive
# --------------------------------------------------------------------------- #
def cmd_derive() -> int:
    conn = db.get_connection()
    try:
        sprout_by_code: Dict[str, dict] = {}
        candidates = []  # every main-handle non-story post, caption included
        for r in conn.execute(
            "SELECT p.native_post_id media_id, p.post_format format, p.published_at, "
            "p.permalink, ct.title caption FROM posts p "
            "LEFT JOIN content ct ON ct.content_id = p.content_id "
            "WHERE p.source='sprout' AND p.platform='instagram' "
            "AND lower(p.handle)='founder pr-i-me' "
            "AND p.native_post_id IS NOT NULL AND p.post_format != 'INSTAGRAM_STORY'"
        ):
            row = dict(r)
            candidates.append(row)
            code = _shortcode(row["permalink"])
            if code:
                sprout_by_code[code] = row
        candidates.sort(key=lambda x: x["published_at"])

        pairs, seen = [], set()
        unbridged = no_code = 0
        for r in conn.execute(
            "SELECT p.content_id, p.permalink, c2.date_done, c2.title, c2.source_drive_url "
            "FROM posts p JOIN content c2 ON c2.content_id = p.content_id "
            "WHERE p.platform='instagram' AND p.permalink IS NOT NULL "
            "AND c2.source_drive_url LIKE '%drive.google%'"
        ):
            if r["content_id"] in seen:
                continue
            seen.add(r["content_id"])
            code = _shortcode(r["permalink"])
            if not code:
                no_code += 1
                continue
            label = sprout_by_code.get(code)
            if not label or not r["date_done"]:
                unbridged += 1
                continue
            lo = _d(r["date_done"]) + timedelta(days=WINDOW_LO)
            hi = _d(r["date_done"]) + timedelta(days=WINDOW_HI)
            window = [c for c in candidates if lo <= _d(c["published_at"]) <= hi]
            pairs.append({
                "content_id": r["content_id"],
                "title": r["title"],
                "date_done": r["date_done"],
                "drive_url": r["source_drive_url"],
                "label_media_id": label["media_id"],
                "label_format": label["format"],
                "label_published_at": label["published_at"],
                "in_window": any(c["media_id"] == label["media_id"] for c in window),
                "candidates": [{"media_id": c["media_id"], "format": c["format"],
                                "published_at": c["published_at"],
                                "caption": c["caption"] or ""} for c in window],
            })
        pairs.sort(key=lambda p: p["date_done"])
        distinct = {c["media_id"] for p in pairs for c in p["candidates"]}
        funnel = {
            "drive_linked_content": len(seen), "no_shortcode": no_code,
            "unbridged_or_no_date": unbridged, "pairs": len(pairs),
            "label_in_window": sum(p["in_window"] for p in pairs),
            "distinct_candidate_ids": len(distinct),
            "window_sizes": [len(p["candidates"]) for p in pairs],
        }
        VAR.mkdir(parents=True, exist_ok=True)
        MANIFEST.write_text(json.dumps(
            {"generated": date.today().isoformat(), "window_days": [WINDOW_LO, WINDOW_HI],
             "funnel": funnel, "pairs": pairs}, indent=1))
        ws = funnel["window_sizes"]
        print(f"derive: {funnel['pairs']} pairs ({funnel['label_in_window']} in-window) "
              f"from {funnel['drive_linked_content']} drive+linked "
              f"(no-code {no_code}, unbridged {unbridged})")
        print(f"  distinct candidate ids: {len(distinct)} | window min/avg/max "
              f"{min(ws)}/{sum(ws) // len(ws)}/{max(ws)}")
        print(f"  -> {MANIFEST}")
        return 0
    finally:
        conn.close()


def _manifest() -> dict:
    return json.loads(MANIFEST.read_text())


# --------------------------------------------------------------------------- #
# hydrate — BUC-paced bulk thumbnail fetch (the multi-hour stage)
# --------------------------------------------------------------------------- #
def _pace_sleep(usage: float) -> float:
    if usage < 40:
        return 4.0
    if usage < 60:
        return 15.0
    if usage < 75:
        return 45.0
    return 900.0  # emergency drain; GraphThumbnailSource also brakes at >=80


def cmd_hydrate() -> int:
    man = _manifest()
    ids = sorted({c["media_id"] for p in man["pairs"] for c in p["candidates"]})
    src = GraphThumbnailSource(THUMBS_DIR)
    todo = [i for i in ids if not (THUMBS_DIR / i).is_dir()]
    print(f"hydrate: {len(ids)} distinct ids, {len(ids) - len(todo)} cached, {len(todo)} to fetch")
    done = ok = fail = 0
    consec_fail = 0
    t0 = time.time()
    for media_id in todo:
        paths = src.thumbnails_for(media_id)
        done += 1
        if paths:
            ok += 1
            consec_fail = 0
        else:
            fail += 1
            consec_fail += 1
        if consec_fail >= 5:
            print(f"  !! {consec_fail} consecutive failures (usage {src.last_usage_pct:.0f}%) "
                  "— sleeping 900s before continuing", flush=True)
            time.sleep(900)
            consec_fail = 0
        if done % 25 == 0 or done == len(todo):
            rate = done / max(1.0, time.time() - t0) * 3600
            print(f"  {done}/{len(todo)} (ok {ok}, fail {fail}) usage {src.last_usage_pct:.0f}% "
                  f"pace {rate:.0f}/h", flush=True)
        time.sleep(_pace_sleep(src.last_usage_pct))
    print(f"hydrate done: ok {ok}, fail {fail} (failures retry on next run; no negative cache)")
    return 0


# --------------------------------------------------------------------------- #
# orphans — Drive asset download + pilot-style frame sampling
# --------------------------------------------------------------------------- #
def _download(session, file_id: str, dest: Path) -> bool:
    url = f"https://www.googleapis.com/drive/v3/files/{file_id}"
    try:
        resp = session.get(url, params={"alt": "media", "supportsAllDrives": "true"},
                           stream=True, timeout=(10, 300))  # (connect, read) — fast-fail a stall
        if resp.status_code != 200:
            print(f"    download {file_id}: HTTP {resp.status_code}", file=sys.stderr)
            return False
        with dest.open("wb") as fh:
            for chunk in resp.iter_content(1 << 20):
                fh.write(chunk)
        return dest.stat().st_size > 0
    except Exception as exc:  # noqa: BLE001 — one bad asset must not stop the batch
        print(f"    download {file_id}: {exc!r}", file=sys.stderr)
        return False


def _sample_frames(video: Path, out_dir: Path) -> int:
    try:
        dur = float(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(video)],
            capture_output=True, text=True, timeout=60).stdout.strip())
    except (ValueError, subprocess.SubprocessError):
        return 0
    n = 0
    for i in range(FRAMES_PER_VIDEO):
        ts = (i + 0.5) * dur / FRAMES_PER_VIDEO
        out = out_dir / f"frame{i:02d}.jpg"
        r = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", f"{ts:.2f}", "-i", str(video),
             "-frames:v", "1", "-q:v", "3", str(out)],
            capture_output=True, timeout=120)
        if r.returncode == 0 and out.is_file() and out.stat().st_size > 0:
            n += 1
    return n


def fetch_orphan_media(session, content_id: str, title: str, drive_url: str,
                       out_root: Path) -> Tuple[Optional[str], int]:
    """Resolve one content row's Drive folder/file to local jpgs (stills + sampled
    video frames) under out_root/<safe id>/. Returns (asset_type, image_count);
    (None, 0) when nothing renderable. Cached: an existing dir with jpgs is a hit.
    Shared by the labeled pilot and the orphan production runner."""
    from ingest import drive  # noqa: PLC0415 — needs OAuth config from .env
    from ingest.backfill_content import _children_for, classify_asset  # noqa: PLC0415

    odir = out_root / _safe(content_id)
    if odir.is_dir() and any(odir.glob("*.jpg")):
        return "cached", len(list(odir.glob("*.jpg")))
    children = _children_for(drive_url, drive.extract_file_id(drive_url))
    # Version-folder layout (V1/V2/...): no renderable children at the top level,
    # only subfolders. Descend into the newest (last-sorted) version, max twice.
    for _ in range(2):
        if any((c.get("mimeType") or "").split("/")[0] in ("video", "image")
               for c in children):
            break
        subs = [c for c in children
                if (c.get("mimeType") or "") == "application/vnd.google-apps.folder"]
        if not subs:
            break
        newest = sorted(subs, key=lambda c: c.get("name") or "")[-1]
        children = drive.list_folder_children(newest["id"]) or children
    asset_type, _primary = classify_asset(title, children)
    if not children or asset_type is None:
        return None, 0
    videos = sorted((c for c in children if (c.get("mimeType") or "").startswith("video/")),
                    key=lambda c: int(c.get("size") or 0))  # ASCENDING — see pick below
    images = sorted((c for c in children if (c.get("mimeType") or "").startswith("image/")),
                    key=lambda c: int(c.get("size") or 0), reverse=True)
    odir.mkdir(parents=True, exist_ok=True)
    got = 0
    # stills first: covers next to a video, or the carousel/static tiles
    keep = images[:MAX_COVER_IMAGES] if videos else images[:MAX_CAROUSEL_TILES]
    for i, img in enumerate(keep):
        got += _download(session, img["id"], odir / f"still{i:02d}.jpg")
    if videos:
        # Orphan folders often hold BOTH the multi-GB master export and the
        # delivered cut. For frame sampling any rendition works — pick the
        # SMALLEST video above a junk floor (the 434 run found 1-4 GB masters;
        # downloading those would take days). Monsters with no small sibling
        # get frames streamed over HTTP (ffmpeg range requests) instead of a
        # full download.
        adequate = [v for v in videos if int(v.get("size") or 0) >= VIDEO_MIN_BYTES]
        chosen = adequate[0] if adequate else videos[-1]
        size = int(chosen.get("size") or 0)
        if size > VIDEO_STREAM_BYTES:
            got += _sample_frames_http(session, chosen["id"], odir)
        else:
            tmp = odir / "asset.mp4"
            if _download(session, chosen["id"], tmp):
                got += _sample_frames(tmp, odir)
                tmp.unlink(missing_ok=True)  # frames kept, source bytes dropped
    if not got:
        shutil.rmtree(odir, ignore_errors=True)  # never leave a fake cache hit
    return asset_type, got


def _sample_frames_http(session, file_id: str, out_dir: Path) -> int:
    """Sample frames straight off the Drive media URL via ffmpeg HTTP range
    requests — for multi-GB masters where a full download is unaffordable.
    Transfers tens of MB (moov + seeked GOPs) instead of the whole file."""
    creds = getattr(session, "credentials", None)
    token = getattr(creds, "token", None)
    if not token:
        return 0
    url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&supportsAllDrives=true"
    try:
        dur = float(subprocess.run(
            ["ffprobe", "-v", "error", "-headers", f"Authorization: Bearer {token}\r\n",
             "-show_entries", "format=duration", "-of", "csv=p=0", url],
            capture_output=True, text=True, timeout=120).stdout.strip())
    except (ValueError, subprocess.SubprocessError):
        return 0
    n = 0
    for i in range(FRAMES_PER_VIDEO):
        ts = (i + 0.5) * dur / FRAMES_PER_VIDEO
        out = out_dir / f"frame{i:02d}.jpg"
        r = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-headers", f"Authorization: Bearer {token}\r\n",
             "-ss", f"{ts:.2f}", "-i", url, "-frames:v", "1", "-q:v", "3", str(out)],
            capture_output=True, timeout=300)
        if r.returncode == 0 and out.is_file() and out.stat().st_size > 0:
            n += 1
    return n


def cmd_orphans() -> int:
    from ingest import drive  # noqa: PLC0415 — needs OAuth config from .env

    man = _manifest()
    session = drive._authorized_session()  # noqa: SLF001 — same-repo measurement harness
    out_root = VAR / "orphans"
    out_root.mkdir(parents=True, exist_ok=True)
    stats = Counter()
    for p in man["pairs"]:
        asset_type, got = fetch_orphan_media(session, p["content_id"], p["title"],
                                             p["drive_url"], out_root)
        if asset_type == "cached":
            stats["cached"] += 1
            continue
        if asset_type is None:
            stats["unresolvable"] += 1
        elif got:
            stats["resolved"] += 1
            stats["video" if asset_type == "video" else "still_only"] += 1
        else:
            stats["empty"] += 1
        print(f"  {p['content_id']}: {asset_type} -> {got} image(s)", flush=True)
    print(f"orphans done: {dict(stats)}")
    return 0


# --------------------------------------------------------------------------- #
# hooks — Gemini caption ranker (recon text track), REST, prompt-keyed cache
# --------------------------------------------------------------------------- #
def _hook_prompt(title: str, captions: Sequence[str]) -> str:
    lines = ["%d. %s" % (i, " ".join((c or "").split())[:200])
             for i, c in enumerate(captions, 1)]
    return (
        "You match a content-production ticket to the social post it became.\n\n"
        "TICKET TITLE (describes the VIDEO topic/hook):\n\"%s\"\n\n"
        "CANDIDATE POST CAPTIONS (pick which post this ticket became):\n%s\n\n"
        "Notes: the ticket title describes the VIDEO; the caption is often a generic CTA "
        "(e.g. \"share this\") that does NOT restate the topic. Many captions are similar "
        "Founder Prime motivational themes. Only pick if you have a real, defensible reason.\n\n"
        "Return STRICT JSON only:\n"
        "{\"ranked\":[up to 5 candidate numbers, best first], \"confidence\":\"high|med|low\", "
        "\"rationale\":\"one short line\", \"no_match\":true|false}\n"
        "If no caption is a defensible match, set no_match=true and ranked=[]."
        % (title, "\n".join(lines))
    )


def _gemini_json(prompt: str, embedder: VertexRestEmbeddingProvider) -> Optional[dict]:
    import requests  # noqa: PLC0415

    token = embedder._token()  # noqa: SLF001 — same SA auth path as the embedding layer
    if token is None:
        return None
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0, "maxOutputTokens": 1024,
                             "responseMimeType": "application/json",
                             "thinkingConfig": {"thinkingBudget": 0}},
    }
    for attempt in range(3):
        try:
            resp = requests.post(GEMINI_URL, json=payload, timeout=120,
                                 headers={"Authorization": f"Bearer {token}"})
            if resp.status_code == 200:
                parts = (resp.json().get("candidates") or [{}])[0] \
                    .get("content", {}).get("parts", [])
                text = "".join(p.get("text", "") for p in parts)
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    m = re.search(r"\{.*\}", text, re.S)
                    return json.loads(m.group(0)) if m else None
            if resp.status_code in (400, 403, 404):
                print(f"    gemini HTTP {resp.status_code}: {resp.text[:120]}", file=sys.stderr)
                return None
        except Exception as exc:  # noqa: BLE001
            print(f"    gemini: {exc!r}", file=sys.stderr)
        time.sleep(5 * (attempt + 1))
    return None


def cmd_hooks() -> int:
    man = _manifest()
    cache = json.loads(HOOKS_FILE.read_text()) if HOOKS_FILE.is_file() else {}
    embedder = VertexRestEmbeddingProvider()
    fresh = 0
    for p in man["pairs"]:
        prompt = _hook_prompt(p["title"] or "", [c["caption"] for c in p["candidates"]])
        key = hashlib.sha1(prompt.encode()).hexdigest()
        entry = cache.get(p["content_id"])
        if entry and entry.get("prompt_sha") == key and entry.get("parsed") is not None:
            continue
        parsed = _gemini_json(prompt, embedder)
        cache[p["content_id"]] = {"prompt_sha": key, "parsed": parsed}
        HOOKS_FILE.write_text(json.dumps(cache, indent=1))  # checkpoint each call
        fresh += 1
        ok = parsed is not None
        print(f"  {p['content_id']}: {'ok' if ok else 'FAILED'} "
              f"(ranked={len((parsed or {}).get('ranked') or [])}, "
              f"no_match={(parsed or {}).get('no_match')})", flush=True)
        time.sleep(1)
    print(f"hooks done: {fresh} fresh calls, {len(man['pairs']) - fresh} cached")
    return 0


class LiveHookSignals(HookSignalProvider):
    """Caption-ranker output -> per-candidate hits. The #1 ranked candidate is the
    unique pick (True); other ranked candidates are explicit False; no_match or
    parse failure yields no signal at all (agreement gate simply cannot fire)."""

    def __init__(self, manifest: dict, hooks_cache: dict):
        self._by_orphan: Dict[str, Dict[str, bool]] = {}
        for p in manifest["pairs"]:
            entry = (hooks_cache.get(p["content_id"]) or {}).get("parsed") or {}
            ranked = [n for n in (entry.get("ranked") or [])
                      if isinstance(n, int) and 1 <= n <= len(p["candidates"])]
            if entry.get("no_match") or not ranked:
                continue
            ids = []
            for n in ranked:
                mid = p["candidates"][n - 1]["media_id"]
                if mid not in ids:
                    ids.append(mid)
            self._by_orphan[p["content_id"]] = {m: (i == 0) for i, m in enumerate(ids)}

    def hits(self, orphan_id: str, candidate_ids: Sequence[str]) -> Dict[str, bool]:
        rec = self._by_orphan.get(orphan_id, {})
        return {c: rec[c] for c in candidate_ids if c in rec}


# --------------------------------------------------------------------------- #
# run — offline cascade + scoring
# --------------------------------------------------------------------------- #
class DiskCachedEmbeddings(EmbeddingProvider):
    """VertexRestEmbeddingProvider with an on-disk vector cache so re-runs are free."""

    def __init__(self, cache_dir: Path):
        self._live = VertexRestEmbeddingProvider()
        self._dir = cache_dir
        self._dir.mkdir(parents=True, exist_ok=True)

    def embed(self, path: Path) -> Optional[np.ndarray]:
        key = hashlib.sha1(str(path).encode()).hexdigest()
        npy = self._dir / f"{key}.npy"
        if npy.is_file():
            return np.load(npy)
        vec = self._live.embed(path)
        if vec is not None:
            np.save(npy, vec)
        return vec


def cmd_run() -> int:
    man = _manifest()
    hooks_cache = json.loads(HOOKS_FILE.read_text()) if HOOKS_FILE.is_file() else {}
    thumbs = GraphThumbnailSource(THUMBS_DIR, token="")  # offline: cache only, no HTTP
    embeddings = DiskCachedEmbeddings(VAR / "emb")
    hooks = LiveHookSignals(man, hooks_cache)
    out_root = VAR / "orphans"

    rows = []
    t0 = time.time()
    for i, p in enumerate(man["pairs"]):
        odir = out_root / _safe(p["content_id"])
        orphan_images = sorted(odir.glob("*.jpg")) if odir.is_dir() else []
        cand_ids = [c["media_id"] for c in p["candidates"]]
        res = match_orphan(p["content_id"], orphan_images, cand_ids,
                           thumbnails=thumbs, embeddings=embeddings, hooks=hooks)
        ranked = [pr.candidate_id for pr in res.proposals]
        ev = {pr.candidate_id: pr.evidence for pr in res.proposals}
        label = p["label_media_id"]
        scored = [pr for pr in res.proposals if pr.evidence.cosine is not None]
        emb_top1 = max(scored, key=lambda pr: pr.evidence.cosine).candidate_id if scored else None
        hook_pick = next((c for c, h in hooks.hits(p["content_id"], cand_ids).items() if h), None)
        label_ev = ev.get(label)
        rows.append({
            "content_id": p["content_id"], "label": label,
            "label_format": p["label_format"], "in_window": p["in_window"],
            "n_candidates": len(cand_ids), "n_orphan_images": len(orphan_images),
            "n_scoreable": len(res.proposals),
            "decision": res.decision, "accepted_by": res.accepted_by,
            "matched": res.matched_candidate_id,
            "match_correct": res.decision == DECISION_MATCH and res.matched_candidate_id == label,
            "abstain_reason": res.abstain_reason,
            "rank_of_label": ranked.index(label) if label in ranked else None,
            "emb_top1": emb_top1, "emb_top1_correct": emb_top1 == label,
            "hook_pick": hook_pick, "hook_pick_correct": hook_pick == label,
            "label_phash": label_ev.phash_distance if label_ev else None,
            "label_cosine": label_ev.cosine if label_ev else None,
            "best_phash": ev[ranked[0]].phash_distance if ranked else None,
        })
        print(f"  [{i + 1}/{len(man['pairs'])}] {p['content_id']}: {res.decision}"
              f"{' (' + str(res.accepted_by) + ')' if res.accepted_by else ''}"
              f" label_rank={rows[-1]['rank_of_label']}", flush=True)
    RESULTS.write_text(json.dumps(
        {"generated": date.today().isoformat(), "rows": rows}, indent=1))
    print(f"\ncascade over {len(rows)} pairs in {time.time() - t0:.0f}s -> {RESULTS}")
    _report(rows)
    return 0


def _pct(a: int, b: int) -> str:
    return f"{a}/{b} ({100.0 * a / b:.0f}%)" if b else "0/0 (-)"


def _report(rows: list) -> None:
    inw = [r for r in rows if r["in_window"]]
    outw = [r for r in rows if not r["in_window"]]
    havem = [r for r in inw if r["n_orphan_images"] and r["n_scoreable"]]
    print("\n" + "=" * 72)
    print("LIVE PILOT — cascade vs labels  (fixture baseline in brackets)")
    print("=" * 72)
    print(f"pairs {len(rows)} | in-window {len(inw)} | out-of-window {len(outw)} "
          f"| scoreable (asset+thumbs) {len(havem)}")

    ph = [r for r in havem if r["decision"] == DECISION_MATCH and r["accepted_by"] == "phash"]
    ph_ok = [r for r in ph if r["match_correct"]]
    print(f"\nL1 pHash accepts : {_pct(len(ph_ok), len(ph))} correct"
          "   [fixture: statics 0-6 vs floors >=18, precision 1.0]")
    if ph_ok:
        d = sorted(r["label_phash"] for r in ph_ok if r["label_phash"] is not None)
        print(f"   true distances: {d}")

    emb = [r for r in havem if r["emb_top1"] is not None]
    print(f"L2 emb top-1     : {_pct(sum(r['emb_top1_correct'] for r in emb), len(emb))}"
          "   [fixture: 7/9]")
    t5 = sum(1 for r in havem if r["rank_of_label"] is not None and r["rank_of_label"] < 5)
    print(f"   label in top-5 ranked: {_pct(t5, len(havem))}")

    hk = [r for r in havem if r["hook_pick"] is not None]
    print(f"L3 hook picks    : {_pct(sum(r['hook_pick_correct'] for r in hk), len(hk))}"
          f" correct, pick rate {_pct(len(hk), len(havem))}   [text track; fixture was visual]")

    ag = [r for r in havem if r["accepted_by"] == "agreement"]
    ag_ok = [r for r in ag if r["match_correct"]]
    print(f"agreement gate   : fires {_pct(len(ag), len(havem))}, "
          f"precision {_pct(len(ag_ok), len(ag))}   [fixture: precision 1.0, coverage 0.556]")

    m = [r for r in havem if r["decision"] == DECISION_MATCH]
    m_ok = [r for r in m if r["match_correct"]]
    ab = [r for r in havem if r["decision"] != DECISION_MATCH]
    print(f"\ncascade matches  : {_pct(len(m), len(havem))}, precision {_pct(len(m_ok), len(m))}")
    print(f"cascade abstains : {_pct(len(ab), len(havem))} — "
          + ", ".join(f"{k}:{v}" for k, v in
                      Counter(r["abstain_reason"] for r in ab).most_common()))

    fa = [r for r in outw if r["decision"] == DECISION_MATCH]
    print(f"\nout-of-window {len(outw)} (label NOT in candidates; any match = false accept):"
          f" false accepts {len(fa)}   [fixture: cover floors 22-24 never accept]")
    for r in fa:
        print(f"   FALSE ACCEPT {r['content_id']} -> {r['matched']} via {r['accepted_by']}")


def cmd_vision() -> int:
    """Measure the Gemini-VISION adjudicator on the labeled ABSTAIN residue.

    Pass 1 (pHash + embeddings, no hooks) re-derives the residue; for each
    abstained pair the embedding top-5 becomes the shortlist, the adjudicator
    picks (or refuses), and the pick is scored against the label. This is the
    measurement that must exist BEFORE the signal renders as evidence anywhere.
    """
    from matcher.vision import GeminiVisionAdjudicator  # noqa: PLC0415

    man = _manifest()
    by_id = {p["content_id"]: p for p in man["pairs"]}
    thumbs = GraphThumbnailSource(THUMBS_DIR, token="")  # offline: cache only
    embeddings = DiskCachedEmbeddings(VAR / "emb")
    out_root = VAR / "orphans"

    # Re-derive the residue from a hook-less pass over the in-window pairs.
    residue = []
    for p in man["pairs"]:
        if not p["in_window"]:
            continue
        odir = out_root / _safe(p["content_id"])
        imgs = sorted(odir.glob("*.jpg")) if odir.is_dir() else []
        res = match_orphan(p["content_id"], imgs, [c["media_id"] for c in p["candidates"]],
                           thumbnails=thumbs, embeddings=embeddings)
        if res.decision != DECISION_MATCH:
            scored = sorted((pr for pr in res.proposals if pr.evidence.cosine is not None),
                            key=lambda pr: -pr.evidence.cosine)
            residue.append((p, [pr.candidate_id for pr in scored[:5]]))
    print(f"vision: {len(residue)} abstain-residue pairs (pass 1, no hooks)")

    orphan_imgs = {}
    for p, _topk in residue:
        odir = out_root / _safe(p["content_id"])
        stills = sorted(odir.glob("still*.jpg")) or sorted(odir.glob("*.jpg"))
        if stills:
            orphan_imgs[p["content_id"]] = stills[0]
    adj = GeminiVisionAdjudicator(orphan_imgs, thumbs, VAR / "vision_cache.json")

    rows = []
    for p, topk in residue:
        cid = p["content_id"]
        hits = adj.hits(cid, topk)
        pick = next((c for c, h in hits.items() if h), None)
        reply = adj.last_reply.get(cid, {})
        emb1 = topk[0] if topk else None
        rows.append({
            "content_id": cid, "label": p["label_media_id"], "shortlist": topk,
            "label_in_shortlist": p["label_media_id"] in topk,
            "pick": pick, "pick_correct": pick == p["label_media_id"],
            "explicit_none": bool(hits) and pick is None,
            "confidence": reply.get("confidence"), "reason": reply.get("reason"),
            "gate_fires": pick is not None and pick == emb1,
            "gate_correct": pick is not None and pick == emb1 and pick == p["label_media_id"],
        })
        print(f"  {cid}: pick={'NONE' if pick is None else pick}"
              f"{' ✓' if rows[-1]['pick_correct'] else ''}"
              f" conf={reply.get('confidence')} | {reply.get('reason', '')[:60]}", flush=True)
    (VAR / "vision_residue.json").write_text(json.dumps(rows, indent=1))

    picks = [r for r in rows if r["pick"]]
    fires = [r for r in rows if r["gate_fires"]]
    inlist = [r for r in rows if r["label_in_shortlist"]]
    print("\nVISION ADJUDICATOR — labeled residue measurement")
    print(f"  residue pairs            : {len(rows)}")
    print(f"  label inside top-5 list  : {_pct(len(inlist), len(rows))}")
    print(f"  picks made               : {_pct(len(picks), len(rows))} "
          f"(explicit none: {sum(r['explicit_none'] for r in rows)})")
    print(f"  pick precision           : {_pct(sum(r['pick_correct'] for r in picks), len(picks))}")
    print(f"  agreement gate (emb1==pick): fires {_pct(len(fires), len(rows))}, "
          f"precision {_pct(sum(r['gate_correct'] for r in fires), len(fires))}")
    print(f"  residue conversions (gate fires & correct): {sum(r['gate_correct'] for r in fires)}")
    return 0


def cmd_status() -> int:
    if not MANIFEST.is_file():
        print("status: no manifest — run `derive` first")
        return 0
    man = _manifest()
    ids = {c["media_id"] for p in man["pairs"] for c in p["candidates"]}
    hydrated = sum(1 for i in ids if (THUMBS_DIR / i).is_dir())
    odirs = [VAR / "orphans" / _safe(p["content_id"]) for p in man["pairs"]]
    orphans = sum(1 for d in odirs if d.is_dir() and any(d.glob("*.jpg")))
    hooks_cache = json.loads(HOOKS_FILE.read_text()) if HOOKS_FILE.is_file() else {}
    hooked = sum(1 for p in man["pairs"]
                 if (hooks_cache.get(p["content_id"]) or {}).get("parsed") is not None)
    emb = len(list((VAR / "emb").glob("*.npy"))) if (VAR / "emb").is_dir() else 0
    print(f"pairs {len(man['pairs'])} | thumbs {hydrated}/{len(ids)} "
          f"| orphan assets {orphans}/{len(man['pairs'])} "
          f"| hooks {hooked}/{len(man['pairs'])} | cached vectors {emb}")
    return 0


def main(argv: Optional[list] = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    cmds = {"derive": cmd_derive, "hydrate": cmd_hydrate, "orphans": cmd_orphans,
            "hooks": cmd_hooks, "run": cmd_run, "vision": cmd_vision, "status": cmd_status}
    if len(argv) != 1 or argv[0] not in cmds:
        print(__doc__)
        return 2
    return cmds[argv[0]]()


if __name__ == "__main__":
    raise SystemExit(main())
