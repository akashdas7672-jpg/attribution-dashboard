"""Tests for Track B v1 — "Analyze this winner" (web/analyze.py + /api/analyze*).

No network, no Vertex, no Graph API — every external seam is monkeypatched.
Proves: schema validation on a RECORDED response envelope, every retrieval
path (IG video / cover-only fallback / carousel / YouTube fileUri / FB
reel+photo+album+text via a minted page token / lineage bridge / honest
no-path / missing token), the mp4 duration parser + the under-20s duration
router, the endpoint loop (async start → cached done → force re-run; cache
survives, single Vertex call per analysis), the synchronous 400 an unresolvable
post_id owes the caller, and the bounded one-shot 429 retry.

Run: ./.venv/bin/python tests/web/test_analyze.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="analyze_test_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(_TMP / "t.db")
os.environ["ANALYSIS_CACHE_DIR"] = str(_TMP / "analysis")
os.environ["USAGE_DB_PATH"] = str(_TMP / "usage.db")
os.environ["META_SYSTEM_USER_TOKEN"] = "test-token-not-real"
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT", "WRITE_ENABLED"):
    os.environ.pop(var, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web import analyze  # noqa: E402
from web.api import app, db_conn, post_key  # noqa: E402

db.init_db()
client = TestClient(app)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def seed_post(pid, platform, fmt=None, permalink=None, native=None,
              caption=None, source="sprout", content_id=None):
    conn = db.get_connection()
    try:
        if caption is not None and content_id is None:
            content_id = f"cap:{pid}"
        if content_id and not conn.execute(
                "SELECT 1 FROM content WHERE content_id=?", (content_id,)).fetchone():
            conn.execute("INSERT INTO content (content_id, title) VALUES (?,?)",
                         (content_id, caption))
        conn.execute(
            "INSERT OR REPLACE INTO posts (post_id, content_id, platform, handle, "
            "post_format, permalink, native_post_id, source, published_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (pid, content_id, platform, "founderhq", fmt, permalink, native,
             source, "2026-06-01T12:00:00Z"))
        conn.commit()
    finally:
        conn.close()


def seed_event(parent_event, rows):
    """rows: (content_id, platform, clickup_permalink) — the ClickUp bridge
    shape lineage reads (clickup posts row mirroring the ticket's Live Link)."""
    conn = db.get_connection()
    try:
        for content_id, platform, permalink in rows:
            conn.execute(
                "INSERT OR REPLACE INTO content (content_id, parent_event, platform) "
                "VALUES (?,?,?)", (content_id, parent_event, platform))
            conn.execute(
                "INSERT OR REPLACE INTO posts (post_id, content_id, platform, source, permalink) "
                "VALUES (?,?,?,?,?)",
                (f"clickup:{content_id}", content_id, platform, "clickup", permalink))
        conn.commit()
    finally:
        conn.close()


def synth_mp4(duration_s, timescale=1000, version=0):
    """A minimal-but-valid ftyp+moov/mvhd container for the duration parser."""
    def box(btype, payload):
        return (8 + len(payload)).to_bytes(4, "big") + btype + payload

    if version == 0:
        body = (bytes([0]) + b"\x00" * 3 + (0).to_bytes(4, "big") * 2
                + timescale.to_bytes(4, "big")
                + int(duration_s * timescale).to_bytes(4, "big") + b"\x00" * 76)
    else:
        body = (bytes([1]) + b"\x00" * 3 + (0).to_bytes(8, "big") * 2
                + timescale.to_bytes(4, "big")
                + int(duration_s * timescale).to_bytes(8, "big") + b"\x00" * 76)
    return (box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2")
            + box(b"moov", box(b"mvhd", body)))


# A RECORDED response envelope — the exact Vertex :generateContent shape the
# 2026-06-12 pilot returned (usageMetadata + candidates/content/parts), with
# the analysis reshaped to the v1 responseSchema.
RECORDED_ANALYSIS = {
    "hook": "$699?",
    "why_it_works": [
        'The cold open burns "$699?" in giant green text at 0:00 while Founder\'s '
        "jaw drops — the price IS the hook.",
        'Founder\'s line "You need to quit your f*cking job" (0:03) lands as the '
        "thesis inside the first five seconds.",
    ],
    "transcript": [
        {"speaker": "Founder", "line": "$699?", "t": "0:00"},
        {"speaker": "Caller", "line": "Yes, sir.", "t": "0:01"},
        {"speaker": "Founder", "line": "You need to quit your f*cking job.", "t": "0:03"},
    ],
    "reformats": [
        {"platform": "YouTube Shorts", "rationale": "45s supercut of the reactions.",
         "edl": [{"in": "0:00", "out": "0:06", "note": "cold open + reaction"},
                 {"in": "2:49", "out": "2:55", "note": "the prediction close"}]},
        {"platform": "LinkedIn", "rationale": "60–90s cut on overcoming fear.",
         "edl": [{"in": "0:00", "out": "0:15", "note": "setup"}]},
    ],
}
RECORDED_ENVELOPE = {
    "candidates": [{"content": {"parts": [
        {"text": json.dumps(RECORDED_ANALYSIS)}]}}],
    "usageMetadata": {"promptTokenCount": 51476, "candidatesTokenCount": 2030,
                      "totalTokenCount": 53506},
}


def _reset_module():
    analyze._jobs.clear()
    analyze._failures.clear()
    cache = Path(os.environ["ANALYSIS_CACHE_DIR"])
    if cache.is_dir():
        for f in cache.glob("*.json"):
            f.unlink()


def _wait_settled(post_id, timeout=3.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        s = analyze.job_status(post_id)
        if s["state"] in ("done", "failed"):
            return s
        time.sleep(0.02)
    raise AssertionError(f"analysis never settled: {analyze.job_status(post_id)}")


# --------------------------------------------------------------------------- #
# mp4 duration + the duration router
# --------------------------------------------------------------------------- #
def test_mp4_duration_parser():
    assert abs(analyze.mp4_duration_s(synth_mp4(15.0)) - 15.0) < 0.01
    assert abs(analyze.mp4_duration_s(synth_mp4(9.5)) - 9.5) < 0.01
    assert abs(analyze.mp4_duration_s(synth_mp4(182.4, version=1)) - 182.4) < 0.01
    assert analyze.mp4_duration_s(b"not an mp4") is None
    assert analyze.mp4_duration_s(b"") is None
    print("  ok: mvhd v0+v1 durations parse; garbage yields None")


def test_duration_router_modes_and_prompt_rules():
    assert analyze.mode_for({"mode": "video", "duration_s": 9.6}) == "repost"
    assert analyze.mode_for({"mode": "video", "duration_s": 95}) == "edl"
    assert analyze.mode_for({"mode": "carousel", "duration_s": 10.6}) == "repost"
    assert analyze.mode_for({"mode": "image"}) == "static"
    assert analyze.mode_for({"mode": "cover_only"}) == "static"
    assert analyze.mode_for({"mode": "youtube", "duration_s": None}) == "edl"

    post = {"platform": "instagram", "post_format": "INSTAGRAM_REEL",
            "published_at": "2026-06-04T03:21:52Z", "caption": "cap"}
    short = analyze.build_prompt(post, {"mode": "video", "duration_s": 9.6,
                                        "already_on": []}, None)
    assert "too short to recut" in short and "Do NOT invent an edit" in short
    longp = analyze.build_prompt(post, {"mode": "video", "duration_s": 95,
                                        "already_on": ["facebook"]}, "2.4× baseline")
    assert "MUST include an edl" in longp and "facebook" in longp
    assert "2.4× baseline" in longp
    static = analyze.build_prompt(post, {"mode": "image", "already_on": []}, None)
    assert "static creative" in static
    # The evidence gate rides every prompt — the horoscope killer.
    for p in (short, longp, static):
        assert "EVIDENCE OR SILENCE" in p
    print("  ok: <20s routes to repost, video to EDL, images to static; prompts carry the rules")


# --------------------------------------------------------------------------- #
# Schema validation on the recorded response
# --------------------------------------------------------------------------- #
def test_validate_recorded_response_and_rejects():
    parsed, usage = analyze._parse_vertex(RECORDED_ENVELOPE)
    assert parsed["hook"] == "$699?"
    assert usage["prompt_tokens"] == 51476 and usage["output_tokens"] == 2030
    assert 0.020 < usage["cost_usd"] < 0.022, usage  # 51,476×$0.30/M + 2,030×$2.50/M

    def rejects(mutate, why):
        bad = json.loads(json.dumps(RECORDED_ANALYSIS))
        mutate(bad)
        try:
            analyze.validate_analysis(bad)
        except analyze.AnalyzeError as exc:
            assert exc.reason == "bad_schema", exc.reason
            return
        raise AssertionError(f"accepted a malformed analysis: {why}")

    rejects(lambda b: b.pop("reformats"), "missing reformats")
    rejects(lambda b: b.pop("hook"), "missing hook")
    rejects(lambda b: b["transcript"][0].pop("t"), "transcript item without t")
    rejects(lambda b: b["transcript"][0].update(speaker=3), "non-string speaker")
    rejects(lambda b: b["reformats"][0].pop("edl"), "reformat without edl")
    rejects(lambda b: b["reformats"][0]["edl"][0].pop("note"), "edl segment without note")
    rejects(lambda b: b["why_it_works"].append(42), "non-string why item")
    print("  ok: recorded envelope parses with exact cost; 7 malformed shapes all rejected")


# --------------------------------------------------------------------------- #
# Retrieval paths (all seams monkeypatched)
# --------------------------------------------------------------------------- #
def _with_conn(fn):
    with db_conn() as conn:
        return fn(conn)


def test_retrieval_ig_video_and_fallback_and_carousel(monkey_restore=None):
    seed_post("ig:vid", "instagram", "INSTAGRAM_REEL",
              "https://www.instagram.com/reel/AAA/", native="111", caption="reel cap")
    orig_graph, orig_dl = analyze._graph_media, analyze._download
    try:
        analyze._graph_media = lambda nid, tok: {
            "media_type": "VIDEO", "media_url": "u://v", "thumbnail_url": "u://t"}
        analyze._download = lambda url: synth_mp4(30)
        parts, ret = _with_conn(lambda c: analyze.retrieve(
            analyze._post_row(c, "ig:vid"), c, post_key))
        assert ret["mode"] == "video" and abs(ret["duration_s"] - 30) < 0.01
        assert parts[0]["inlineData"]["mimeType"] == "video/mp4"
        assert analyze.mode_for(ret) == "edl"

        # media_url withheld (copyrighted audio) -> cover_only fallback, honest note
        analyze._graph_media = lambda nid, tok: {
            "media_type": "VIDEO", "thumbnail_url": "u://t"}
        analyze._download = lambda url: b"jpegbytes"
        parts, ret = _with_conn(lambda c: analyze.retrieve(
            analyze._post_row(c, "ig:vid"), c, post_key))
        assert ret["mode"] == "cover_only"
        assert any("withheld the video" in n for n in ret["notes"])
        assert parts[0]["text"].startswith("COVER FRAME")
        assert parts[1]["inlineData"]["mimeType"] == "image/jpeg"
        assert analyze.mode_for(ret) == "static"

        # neither media nor cover -> named no_media failure
        analyze._graph_media = lambda nid, tok: {"media_type": "VIDEO"}
        try:
            _with_conn(lambda c: analyze.retrieve(
                analyze._post_row(c, "ig:vid"), c, post_key))
            raise AssertionError("no-media video should raise")
        except analyze.AnalyzeError as exc:
            assert exc.reason == "no_media"

        # carousel: image child + 10.6s video child -> ordered slides, repost route
        analyze._graph_media = lambda nid, tok: {
            "media_type": "CAROUSEL_ALBUM",
            "children": {"data": [
                {"media_type": "IMAGE", "media_url": "u://i1"},
                {"media_type": "VIDEO", "media_url": "u://v2"}]}}
        analyze._download = lambda url: (synth_mp4(10.6) if url == "u://v2" else b"img")
        parts, ret = _with_conn(lambda c: analyze.retrieve(
            analyze._post_row(c, "ig:vid"), c, post_key))
        assert ret["mode"] == "carousel" and abs(ret["duration_s"] - 10.6) < 0.01
        assert parts[0]["text"] == "SLIDE 1:" and parts[2]["text"] == "SLIDE 2:"
        assert parts[1]["inlineData"]["mimeType"] == "image/jpeg"
        assert parts[3]["inlineData"]["mimeType"] == "video/mp4"
        assert analyze.mode_for(ret) == "repost"
    finally:
        analyze._graph_media, analyze._download = orig_graph, orig_dl
    print("  ok: IG video / cover-only fallback / mixed carousel all retrieve correctly")


def test_retrieval_youtube_no_download():
    seed_post("yt:1", "youtube", "YOUTUBE_SHORT",
              "https://www.youtube.com/watch?v=abc123", caption="yt cap")
    orig_dl = analyze._download
    calls = []
    try:
        analyze._download = lambda url: calls.append(url) or b""
        parts, ret = _with_conn(lambda c: analyze.retrieve(
            analyze._post_row(c, "yt:1"), c, post_key))
        assert ret["mode"] == "youtube" and ret["duration_s"] is None
        # Vertex rejects fileData with an empty mimeType — the YouTube URL must
        # carry one (regression guard: the live call 400s without it).
        assert parts == [{"fileData": {"mimeType": "video/*",
                                       "fileUri": "https://www.youtube.com/watch?v=abc123"}}]
        assert parts[0]["fileData"]["mimeType"], "YouTube fileData needs a non-empty mimeType"
        assert calls == [], "YouTube must not download anything"
        assert analyze.mode_for(ret) == "edl"
    finally:
        analyze._download = orig_dl
    print("  ok: YouTube passes the watch URL straight through, zero downloads")


def test_bridge_tiktok_via_instagram_sibling():
    """The bridge that CAN fire today: post_key handles tiktok.com/video/<id>,
    so a TikTok crusher whose ticket carries its Live Link key-bridges to the
    event, and the event's Instagram sibling supplies the media."""
    tt_url = "https://www.tiktok.com/@founderhq/video/7642000000000000001"
    ig_url = "https://www.instagram.com/reel/BRIDGED/"
    seed_post("tt:br", "tiktok", "TIKTOK_VIDEO", tt_url, caption="tt cap")
    seed_post("ig:sib", "instagram", "INSTAGRAM_REEL", ig_url, native="222",
              caption="sibling cap")
    seed_event("EV-BRIDGE", [("c-tt", "tiktok", tt_url),
                             ("c-ig", "instagram", ig_url),
                             ("c-pod", "podcast", None)])
    orig_graph, orig_dl = analyze._graph_media, analyze._download
    try:
        analyze._graph_media = lambda nid, tok: {
            "media_type": "VIDEO", "media_url": "u://v", "thumbnail_url": "u://t"}
        analyze._download = lambda url: synth_mp4(60)
        parts, ret = _with_conn(lambda c: analyze.retrieve(
            analyze._post_row(c, "tt:br"), c, post_key))
        assert ret["via"] == "instagram", ret
        assert ret["analyzed_post_id"] == "ig:sib"
        assert "podcast" in ret["already_on"] and "instagram" in ret["already_on"]
        assert "tiktok" not in ret["already_on"]  # own platform excluded
        # The prompt names the bridge so the panel's label is honest end to end.
        post = _with_conn(lambda c: analyze._post_row(c, "tt:br"))
        prompt = analyze.build_prompt(post, ret, None)
        assert "watching its instagram version" in prompt
    finally:
        analyze._graph_media, analyze._download = orig_graph, orig_dl
    print("  ok: TikTok bridges to the IG sibling, labeled, own platform excluded from already_on")


def test_linkedin_never_bridges_today():
    """post_key ABSTAINS on LinkedIn URLs by design (opaque ids — a known miss
    beats a false credit), so even a fully-seeded event can't bridge a LinkedIn
    crusher. The failure must be the honest no-path story, not a crash."""
    li_url = "https://www.linkedin.com/posts/fauczicth_c-idoakrni-9"
    seed_post("li:1", "linkedin", "LINKEDIN_PERSONAL_POST", li_url, caption="li cap")
    seed_event("EV-LI", [("c-li", "linkedin", li_url),
                         ("c-ig2", "instagram", "https://www.instagram.com/reel/NOPE/")])
    try:
        _with_conn(lambda c: analyze.retrieve(
            analyze._post_row(c, "li:1"), c, post_key))
        raise AssertionError("linkedin should not bridge")
    except analyze.AnalyzeError as exc:
        assert exc.reason == "no_path"
        assert "linkedin" in str(exc)
    print("  ok: LinkedIn honestly never bridges (post_key abstains on its URLs)")


def test_bridge_missing_is_honest_no_path():
    seed_post("tt:1", "tiktok", "TIKTOK_VIDEO",
              "https://www.tiktok.com/@founderhq/video/1", caption="tt cap")
    try:
        _with_conn(lambda c: analyze.retrieve(
            analyze._post_row(c, "tt:1"), c, post_key))
        raise AssertionError("unbridged tiktok should raise")
    except analyze.AnalyzeError as exc:
        assert exc.reason == "no_path"
        assert "tiktok" in str(exc)
    print("  ok: unbridged TikTok fails with the honest no-path story")


def test_missing_token_is_named():
    seed_post("ig:tok", "instagram", "INSTAGRAM_REEL",
              "https://www.instagram.com/reel/TOK/", native="333")
    saved = os.environ.pop("META_SYSTEM_USER_TOKEN")
    try:
        _with_conn(lambda c: analyze.retrieve(
            analyze._post_row(c, "ig:tok"), c, post_key))
        raise AssertionError("missing token should raise")
    except analyze.AnalyzeError as exc:
        assert exc.reason == "no_token"
    finally:
        os.environ["META_SYSTEM_USER_TOKEN"] = saved
    print("  ok: missing META_SYSTEM_USER_TOKEN is a named, honest failure")


def test_retrieval_fb_video_photo_multiphoto_text():
    """FB-direct retrieval (page token + _graph_fb_media monkeypatched): reel/video
    → MP4, withheld video → cover-only, photo → image, album → per-tile, text/link
    → honest no_media. native_post_id is {page_id}_{post_id}."""
    seed_post("fb:1", "facebook", "FACEBOOK_REEL",
              "https://www.facebook.com/reel/100", native="100_200", caption="fb cap")
    orig_pt, orig_fb, orig_dl = (analyze._page_token, analyze._graph_fb_media,
                                 analyze._download)
    try:
        analyze._page_token = lambda pid, tok: f"PAGE-{pid}"

        # video with an MP4 source -> inline mp4 + duration, EDL route
        analyze._graph_fb_media = lambda nid, pt: {"attachments": {"data": [
            {"media_type": "video", "media": {"source": "u://mp4",
                                              "image": {"src": "u://cover"}}}]}}
        analyze._download = lambda url: synth_mp4(28)
        parts, ret = _with_conn(lambda c: analyze.retrieve(
            analyze._post_row(c, "fb:1"), c, post_key))
        assert ret["mode"] == "video" and abs(ret["duration_s"] - 28) < 0.01
        assert parts[0]["inlineData"]["mimeType"] == "video/mp4"
        assert ret["via"] is None and analyze.mode_for(ret) == "edl"

        # withheld video (no source, cover present) -> cover_only + honest note
        analyze._graph_fb_media = lambda nid, pt: {"attachments": {"data": [
            {"media_type": "video", "media": {"image": {"src": "u://cover"}}}]}}
        analyze._download = lambda url: b"jpegbytes"
        parts, ret = _with_conn(lambda c: analyze.retrieve(
            analyze._post_row(c, "fb:1"), c, post_key))
        assert ret["mode"] == "cover_only"
        assert any("withheld the video" in n for n in ret["notes"])
        assert parts[0]["text"].startswith("COVER FRAME")
        assert analyze.mode_for(ret) == "static"

        # single photo -> inline jpeg, static
        analyze._graph_fb_media = lambda nid, pt: {"attachments": {"data": [
            {"media_type": "photo", "media": {"image": {"src": "u://img"}}}]}}
        analyze._download = lambda url: b"jpegbytes"
        parts, ret = _with_conn(lambda c: analyze.retrieve(
            analyze._post_row(c, "fb:1"), c, post_key))
        assert ret["mode"] == "image"
        assert parts[0]["inlineData"]["mimeType"] == "image/jpeg"
        assert analyze.mode_for(ret) == "static"

        # multi-photo album -> ordered per-tile slides
        analyze._graph_fb_media = lambda nid, pt: {"attachments": {"data": [
            {"media_type": "album", "subattachments": {"data": [
                {"media": {"image": {"src": "u://s1"}}},
                {"media": {"image": {"src": "u://s2"}}}]}}]}}
        analyze._download = lambda url: b"img"
        parts, ret = _with_conn(lambda c: analyze.retrieve(
            analyze._post_row(c, "fb:1"), c, post_key))
        assert ret["mode"] == "carousel"
        assert parts[0]["text"] == "SLIDE 1:" and parts[2]["text"] == "SLIDE 2:"
        assert parts[1]["inlineData"]["mimeType"] == "image/jpeg"

        # text / link-only (no attachments) -> named no_media, never a crash
        analyze._graph_fb_media = lambda nid, pt: {"attachments": {"data": []}}
        try:
            _with_conn(lambda c: analyze.retrieve(
                analyze._post_row(c, "fb:1"), c, post_key))
            raise AssertionError("text-only FB post should raise no_media")
        except analyze.AnalyzeError as exc:
            assert exc.reason == "no_media", exc.reason
    finally:
        (analyze._page_token, analyze._graph_fb_media,
         analyze._download) = orig_pt, orig_fb, orig_dl
    print("  ok: FB video / cover-only / photo / multi-photo / text-no-media all handled")


def test_fb_page_token_mint_caches_and_degrades():
    """The REAL _page_token via a patched requests.get: mints GET /{page_id}
    ?fields=access_token once, caches per page_id, and a page with no token
    degrades to a NAMED page_token_unavailable error (hosted graceful, not 500)."""
    import requests
    orig_get = requests.get
    analyze._page_tokens.clear()
    calls = []
    try:
        class _R:
            def __init__(self, body): self._b = body
            def json(self): return self._b

        # success: mints + caches; a second call for the same page hits the cache
        requests.get = lambda url, params=None, timeout=None: (
            calls.append(url) or _R({"access_token": "PAGE-TOK"}))
        assert analyze._page_token("777", "su") == "PAGE-TOK"
        assert analyze._page_token("777", "su") == "PAGE-TOK"
        assert calls == [f"{analyze.GRAPH}/777"], calls   # cached -> single mint
        assert analyze._page_tokens.get("777") == "PAGE-TOK"

        # a page the token can't administer -> named error, not a raw crash
        analyze._page_tokens.clear()
        requests.get = lambda url, params=None, timeout=None: _R(
            {"error": {"message": "(#190) no role on this Page"}})
        try:
            analyze._page_token("888", "su")
            raise AssertionError("a page with no token should raise")
        except analyze.AnalyzeError as exc:
            assert exc.reason == "page_token_unavailable", exc.reason
    finally:
        requests.get = orig_get
        analyze._page_tokens.clear()
    print("  ok: page-token mints once per page_id (cached); no-access page -> named error")


# --------------------------------------------------------------------------- #
# Capabilities — the honest per-deployment booleans the reformat panel reads
# --------------------------------------------------------------------------- #
def test_capabilities_reflect_token_and_vertex():
    caps = analyze.capabilities()
    assert set(caps) == {"vertex", "youtube", "instagram", "facebook"}, caps
    assert all(isinstance(v, bool) for v in caps.values()), caps
    assert caps["youtube"] == caps["vertex"], caps          # YT only needs Vertex
    # The token is set at import (line 28), so the token-gated platforms track Vertex.
    assert caps["instagram"] == caps["vertex"], caps
    assert caps["facebook"] == caps["vertex"], caps
    # Drop the token: IG+FB go False no matter what Vertex says; YT/Vertex unchanged.
    saved = os.environ.pop("META_SYSTEM_USER_TOKEN")
    try:
        capped = analyze.capabilities()
        assert capped["instagram"] is False and capped["facebook"] is False, capped
        assert capped["youtube"] == caps["youtube"] and capped["vertex"] == caps["vertex"]
    finally:
        os.environ["META_SYSTEM_USER_TOKEN"] = saved
    print("  ok: capabilities() — IG+FB track token∧vertex, YT tracks vertex, booleans only")


# --------------------------------------------------------------------------- #
# Endpoints — async start, cache, force
# --------------------------------------------------------------------------- #
def test_endpoint_loop_cache_and_force():
    _reset_module()
    seed_post("ig:end", "instagram", "INSTAGRAM_REEL",
              "https://www.instagram.com/reel/END/", native="444", caption="endpoint cap")
    orig = (analyze._graph_media, analyze._download, analyze._call_vertex)
    vertex_calls = []
    try:
        analyze._graph_media = lambda nid, tok: {
            "media_type": "VIDEO", "media_url": "u://v", "thumbnail_url": "u://t"}
        analyze._download = lambda url: synth_mp4(95)
        analyze._call_vertex = (lambda parts: vertex_calls.append(1) or RECORDED_ENVELOPE)

        r = client.post("/api/analyze",
                        json={"post_id": "ig:end", "context": "2.4× its cohort"})
        assert r.status_code == 200 and r.json()["state"] == "running", r.text
        s = _wait_settled("ig:end")
        assert s["state"] == "done", s
        assert s["analysis"]["hook"] == "$699?"
        assert s["mode"] == "edl" and s["context_line"] == "2.4× its cohort"
        assert s["cost_usd"] > 0 and s["model"] == analyze.MODEL
        assert len(vertex_calls) == 1

        # GET serves the cache; a second POST without force NEVER re-calls Vertex.
        g = client.get("/api/analysis", params={"post_id": "ig:end"})
        assert g.json()["state"] == "done"
        r2 = client.post("/api/analyze", json={"post_id": "ig:end"})
        assert r2.json()["state"] == "done" and len(vertex_calls) == 1

        # force=true re-runs (re-analyze only on demand).
        r3 = client.post("/api/analyze", json={"post_id": "ig:end", "force": True})
        assert r3.json()["state"] == "running"
        _wait_settled("ig:end")
        assert len(vertex_calls) == 2

    finally:
        analyze._graph_media, analyze._download, analyze._call_vertex = orig
    print("  ok: async start → cached done; repeat POST hits cache; force re-runs")


def test_unknown_post_rejects_synchronously_400():
    """The documented contract: an unresolvable post_id is a SYNCHRONOUS 400, not
    an async job that starts and then fails. Regression guard — the lookup used to
    live inside the worker thread, so a typo'd id became state:"failed",
    reason:"not_found" that the caller had to poll for."""
    _reset_module()
    orig = analyze._call_vertex
    vertex_calls = []
    try:
        analyze._call_vertex = (lambda parts: vertex_calls.append(1) or RECORDED_ENVELOPE)
        r = client.post("/api/analyze", json={"post_id": "nope:1"})
        assert r.status_code == 400, f"{r.status_code}: {r.text}"
        assert "not found" in r.json()["detail"].lower(), r.text
        # Nothing was spawned: no job, no recorded failure, no Vertex call.
        assert "nope:1" not in analyze._jobs, analyze._jobs
        assert "nope:1" not in analyze._failures, analyze._failures
        assert vertex_calls == []
        # ...and the status endpoint still reads "none", not a stale failure.
        assert client.get("/api/analysis",
                          params={"post_id": "nope:1"}).json()["state"] == "none"
        # force=true takes the same synchronous rejection (it skips the cache,
        # not the existence check).
        assert client.post("/api/analyze",
                           json={"post_id": "nope:1", "force": True}).status_code == 400
        assert "nope:1" not in analyze._jobs
    finally:
        analyze._call_vertex = orig
    print("  ok: unknown post_id → synchronous 400, no job, no Vertex call, status stays none")


def test_valid_post_still_starts_a_job():
    """The other half of the contract: adding the pre-flight check must NOT turn
    a resolvable post into a rejection. Same request shape as the bad id above."""
    _reset_module()
    seed_post("ig:sync", "instagram", "INSTAGRAM_REEL",
              "https://www.instagram.com/reel/SYNC/", native="555", caption="sync cap")
    orig = (analyze._graph_media, analyze._download, analyze._call_vertex)
    try:
        analyze._graph_media = lambda nid, tok: {
            "media_type": "VIDEO", "media_url": "u://v", "thumbnail_url": "u://t"}
        analyze._download = lambda url: synth_mp4(95)
        analyze._call_vertex = lambda parts: RECORDED_ENVELOPE
        r = client.post("/api/analyze", json={"post_id": "ig:sync"})
        assert r.status_code == 200 and r.json()["state"] == "running", r.text
        assert _wait_settled("ig:sync")["state"] == "done"
    finally:
        analyze._graph_media, analyze._download, analyze._call_vertex = orig
    print("  ok: a resolvable post_id still starts a job and completes (no regression)")


# --------------------------------------------------------------------------- #
# Vertex 429 — exactly one retry, only on 429
# --------------------------------------------------------------------------- #
class _Resp:
    def __init__(self, status, body=None, text=""):
        self.status_code, self._body, self.text = status, body, text

    def json(self):
        return self._body


def _vertex_retry_harness(statuses):
    """Drive _call_vertex against a scripted list of HTTP statuses.
    Returns (result | AnalyzeError, posts attempted, backoff sleeps).

    An attempt past the end of the script is an ASSERTION, not a repeat of the
    last status. Padding would make the boundedness test un-failable: against an
    unbounded retry (`while` instead of `if`) a padded script feeds 429 forever
    and the test spins instead of failing — and run_all.py runs each file with no
    timeout, so the whole suite would hang with no FAIL and no exit code."""
    posts, sleeps = [], []
    orig = (analyze._sa_token, analyze._vertex_post, analyze._sleep)
    try:
        analyze._sa_token = lambda: "fake-token"
        analyze._sleep = lambda s: sleeps.append(s)

        def fake_post(payload, token):
            i = len(posts)
            posts.append(payload)
            assert i < len(statuses), (
                f"unbounded retry: attempt {i + 1} past the "
                f"{len(statuses)}-status script {statuses}")
            status = statuses[i]
            return _Resp(status, RECORDED_ENVELOPE if status == 200 else None,
                         text=f"quota exceeded ({status})")

        analyze._vertex_post = fake_post
        try:
            return analyze._call_vertex([{"text": "p"}]), posts, sleeps
        except analyze.AnalyzeError as exc:
            return exc, posts, sleeps
    finally:
        analyze._sa_token, analyze._vertex_post, analyze._sleep = orig


def test_vertex_429_retries_once_then_succeeds():
    out, posts, sleeps = _vertex_retry_harness([429, 200])
    assert not isinstance(out, analyze.AnalyzeError), out
    assert out == RECORDED_ENVELOPE
    assert len(posts) == 2, f"expected one retry, got {len(posts)} attempts"
    assert sleeps == [analyze.VERTEX_RETRY_BACKOFF_S], sleeps
    assert posts[0] == posts[1], "the retry must resend the same payload"
    print("  ok: a single 429 retries once after the backoff and succeeds")


def test_vertex_429_twice_fails_honestly_and_is_bounded():
    out, posts, sleeps = _vertex_retry_harness([429, 429])
    assert isinstance(out, analyze.AnalyzeError), out
    assert out.reason == "vertex_error", out.reason
    assert "429" in str(out) and "after one retry" in str(out), str(out)
    assert len(posts) == 2, f"ONE retry only — got {len(posts)} attempts"
    assert len(sleeps) == 1, sleeps
    print("  ok: 429-then-429 fails named, bounded at one retry (never a loop)")


def test_vertex_non_429_never_retries():
    for status in (400, 403, 500, 503):
        out, posts, sleeps = _vertex_retry_harness([status, 200])
        assert isinstance(out, analyze.AnalyzeError), (status, out)
        assert out.reason == "vertex_error", out.reason
        assert "after one retry" not in str(out), str(out)
        assert len(posts) == 1, f"HTTP {status} must not retry (got {len(posts)})"
        assert sleeps == [], (status, sleeps)
    print("  ok: 400/403/500/503 fail on the first call — only 429 is retried")


# --------------------------------------------------------------------------- #
# The evidence gate — RULE 1 enforced in code, on reformats[].rationale
# --------------------------------------------------------------------------- #
GATE_ANALYSIS = {
    "hook": 'On-screen text: "FOLDING AFTER A BAD DAY IS WHY MOST PEOPLE LOSE."',
    "why_it_works": ["The text is styled like graffiti."],
    "transcript": [
        {"speaker": "Founder", "line": "You need to quit your f*cking job.", "t": "0:03"},
        {"speaker": "Caller", "line": "Yes, sir.", "t": "0:11"},
    ],
    "reformats": [],
}


def _gated(rationale, *, duration=None, analysis=None):
    """Run one rationale through the real serve-side gate, and report survival."""
    a = json.loads(json.dumps(analysis or GATE_ANALYSIS))
    a["reformats"] = [{"platform": "TikTok", "rationale": rationale, "edl": []}]
    payload = {"state": "done", "post_id": "p", "analysis": a,
               "retrieval": {"duration_s": duration}}
    out = analyze.gate_payload(payload)
    return out["analysis"]["reformats"], out["evidence_gate"]


def test_gate_grounds_only_on_real_evidence():
    """RULE 1's own three anchors pass; everything else abstains."""
    grounds = [
        # a quoted spoken line, verbatim from the transcript
        'Cut on "You need to quit your f*cking job." — it is the thesis.',
        # on-screen text, which in static mode lives in the hook
        'The line "FOLDING AFTER A BAD DAY IS WHY MOST PEOPLE LOSE." carries it.',
        # curly quotes and case/whitespace drift still match
        'Lead with “you need to QUIT   your f*cking job.”',
    ]

    for text in grounds:
        kept, gate = _gated(text)
        assert len(kept) == 1, f"should have grounded: {text!r} -> {gate}"
        assert kept[0]["grounded_by"], "a kept reformat must say what anchored it"

    abstains = [
        # the real measured failure mode: generic strategist prose
        "This content is perfect for TikTok due to its fast-paced nature, and "
        "adding trending audio would enhance its performance.",
        "The message is highly relevant for a professional audience on LinkedIn.",
        # a quoted span that is NOT in the creative — invented copy, not a citation
        'Add a title: "Flight Canceled, Lost A Fortune, Still Don\'t Care!"',
        # quoting a generic phrase does not launder it
        'This has a "strong hook" and is "relatable content".',
        # too short to be a citation — it would match the corpus by accident
        'It addresses "you" directly.',
        # a timestamp is never evidence for a rationale (see the dedicated test)
        "Open on the 0:03 line and cut at 0:11.",
        "",
    ]
    for text in abstains:
        kept, gate = _gated(text)
        assert kept == [] and gate["withheld"] == 1, \
            f"should have abstained: {text!r} -> {kept}"
    print("  ok: verbatim quotes ground; generic prose, invented quotes, stray "
          "words and timestamps abstain")


def test_gate_never_grounds_on_a_timestamp():
    """ADVERSARIAL: timestamps are NOT accepted as evidence for a rationale, and
    that is the whole point of two rounds of attack.

    'Inside the media duration' lets any plausible timecode stapled onto
    playbook prose pass. 'Matches a transcribed moment' is barely better: the
    same model call writes both the transcript and the rationale, so the model
    marks its own homework — and ordinary reformat prose is full of incidental
    timecodes ('9:16 aspect ratio', 'a 0:15 cut') that collide with it by
    accident. Only a quotation is checkable."""
    attacks = [
        "This content is perfect for TikTok. Add trending audio and cut at 0:44.",
        "Open on the 0:03 line and cut at 0:11.",         # real transcript t's
        "Crop to a 9:16 aspect ratio for vertical.",      # not a time at all
        "Trim to a 0:15 cut for paid.",                   # a conventional length
        "The segment from 0:14 to 0:29 is the insight.",  # the live FB withhold
    ]
    for text in attacks:
        for duration in (None, 51.086, 600):
            kept, gate = _gated(text, duration=duration)
            assert kept == [] and gate["withheld"] == 1, \
                f"a timestamp grounded a rationale: {text!r} (duration={duration})"
    # ...and a quotation still grounds, timestamp or not.
    kept, _ = _gated('Open on "You need to quit your f*cking job." at 0:03.')
    assert len(kept) == 1, "a real quotation must still ground"
    print("  ok: no timestamp ever grounds a rationale; only a quotation does")


def test_gate_does_not_mistake_apostrophes_for_quotation():
    """ADVERSARIAL: an apostrophe inside a word is not a quote mark. Treating it
    as one turns ordinary prose into a 'citation' — "Founder's directness and
    TikTok's algorithm" would offer up `s directness and TikTok` as a quoted
    span, and generic prose could ground on it."""
    assert analyze._quoted_spans("This leans on Founder's directness and TikTok's reach.") == []
    assert analyze._quoted_spans("It's punchy, it's short, and it's his voice.") == []
    # A contrived corpus that would have matched the spurious span must not now.
    fake = {"hook": "s directness and TikTok", "transcript": []}
    grounded, _ = analyze.is_grounded(
        "This leans on Founder's directness and TikTok's reach.", fake)
    assert not grounded, "apostrophe-prose grounded as if it were a quotation"
    # Real single-quoted citations still count, and a double-quoted span may
    # legitimately contain an apostrophe.
    real = {"hook": "And I don't give a...",
            "transcript": [{"speaker": "Founder", "line": "make money", "t": "0:13"}]}
    for cite in ['He lands on \'make money\' at the close.',
                 'The line "And I don\'t give a..." is the whole post.']:
        ok, _ = analyze.is_grounded(cite, real)
        assert ok, f"a real citation stopped grounding: {cite!r}"
    print("  ok: apostrophes are not quote marks; real citations still ground")


def test_gate_requires_a_word_aligned_quotation():
    """ADVERSARIAL: a bare substring test also accepts a mid-word fragment, which
    is not a quotation of anything. A quote must land on word boundaries."""
    a = {"hook": "You need to quit your f*cking job.", "transcript": []}
    bad, _ = analyze.is_grounded('Lead with "ou need to qui" as the opener.', a)
    assert not bad, "a mid-word fragment was accepted as a verbatim quotation"
    good, _ = analyze.is_grounded('Lead with "You need to quit" as the opener.', a)
    assert good, "a word-aligned partial quote must still ground"
    # Punctuation at a span edge is a boundary, not a mismatch.
    ok, _ = analyze.is_grounded('It closes on "quit your f*cking job."', a)
    assert ok, "a span ending in punctuation must still ground"
    print("  ok: quotations must be word-aligned; mid-word fragments abstain")


def test_gate_never_shears_a_contraction():
    """ADVERSARIAL: an apostrophe is part of the word, not a boundary. Treating
    it as one splits a contraction into two 'words', so a fragment certifies as
    a verbatim quote — and the worst form shears off the negation, making the
    'quote' assert the OPPOSITE of the line it came from."""
    a = {"hook": "h", "transcript": [
        {"speaker": "Founder", "line": "You work for your employees, they don't work for you.", "t": "0:21"},
        {"speaker": "Founder", "line": "I don't give a fuck what you think.", "t": "0:30"}]}
    for shear in ("t work for you", "t give a fuck", "t work for"):
        ok, _ = analyze.is_grounded(f'Lead on "{shear}" as the thesis.', a)
        assert not ok, f"a sheared contraction certified as a quote: {shear!r}"
    ok, _ = analyze.is_grounded('Built on "they don\'t work for you."', a)
    assert ok, "the intact line must still ground"
    print("  ok: contractions are not shear points — no quote inverts its source")


def test_gate_requires_the_quote_to_carry_content():
    """ADVERSARIAL: every real corpus contains function-word runs long enough to
    clear MIN_QUOTE_CHARS, so length alone cannot tell a citation from a shrug.
    A quote of pure connective tissue lets 100% playbook prose ride in."""
    a = {"hook": "And I don't give a...",
         "transcript": [{"speaker": "Founder", "line": "it is not the same as what they were", "t": "0:03"}]}
    generic = 'This is perfect for TikTok due to its pace. "%s" sets it up.'
    for filler in ("and i don't", "it is not the", "the same as what they were"):
        ok, _ = analyze.is_grounded(generic % filler, a)
        assert not ok, f"a pure function-word run grounded a rationale: {filler!r}"
    # The boundary is honest about what it can do: it kills pure connective
    # tissue, not weak citation. "you need to be able to" carries "need" and
    # "able" — real words, a real if thin quote — and still grounds. No rule
    # this cheap separates "weak but real" from "strong"; see the review record.
    # Every grounding on record carries a content word and must survive.
    for real, corpus in (
            ("make money", "don't raise money, motherfucker, make money"),
            ("And I don't give a...", "And I don't give a..."),
            ("FOLDING AFTER A BAD DAY IS WHY MOST PEOPLE LOSE.",
             "FOLDING AFTER A BAD DAY IS WHY MOST PEOPLE LOSE.")):
        ok, _ = analyze.is_grounded(f'Built on "{real}".',
                                    {"hook": corpus, "transcript": []})
        assert ok, f"a real, measured grounding regressed: {real!r}"
    print("  ok: a citation must carry a content word; pure filler abstains")


def test_edl_and_rationale_are_gated_independently():
    """The two carriers are checked separately: ungrounded prose is withheld,
    but a cut that points into the actual media survives without it. Only a
    reformat with neither anchor is dropped."""
    a = json.loads(json.dumps(GATE_ANALYSIS))
    good_edl = [{"in": "0:02", "out": "0:09", "note": "the answer"}]
    a["reformats"] = [
        # prose grounded + cut valid -> both render
        {"platform": "A", "edl": good_edl,
         "rationale": 'Built on "You need to quit your f*cking job."'},
        # prose ungrounded + cut valid -> THE CASE THIS CHANGE EXISTS FOR
        {"platform": "B", "edl": good_edl,
         "rationale": "Perfect for TikTok, add trending audio."},
        # prose grounded + no cut (static/repost) -> prose renders alone
        {"platform": "C", "edl": [],
         "rationale": 'Leads on "You need to quit your f*cking job."'},
        # neither -> dropped entirely
        {"platform": "D", "edl": [], "rationale": "Ideal for a professional audience."},
        # prose ungrounded + cut runs past the media -> dropped entirely
        {"platform": "E", "rationale": "Great for Shorts.",
         "edl": [{"in": "0:02", "out": "9:99", "note": "invented"}]},
    ]
    out = analyze.gate_payload({"analysis": a, "retrieval": {"duration_s": 30}})
    by = {r["platform"]: r for r in out["analysis"]["reformats"]}
    assert sorted(by) == ["A", "B", "C"], f"kept the wrong set: {sorted(by)}"
    assert out["evidence_gate"] == {"kept": 3, "withheld": 2,
                                    "rationale_withheld": 1, "note_withheld": 0,
                                    "edl_withheld": 1,   # platform E's invented cut
                                    "edl_no_timeline": 0,
                                    # E's card is dropped, so its rejected cut has
                                    # no marker to sit on — the panel says it in
                                    # the abstain block instead of vanishing.
                                    "edl_withheld_unshown": 1,
                                    "why_withheld": 0}

    assert by["A"]["rationale"] and by["A"]["grounded_by"] and by["A"]["edl"]
    # B: the prose is BLANKED, not merely hidden — nothing downstream can
    # render or ticket it — and the cut survives with its own receipt.
    assert by["B"]["rationale"] == "" and by["B"]["rationale_withheld"] is True
    assert "grounded_by" not in by["B"]
    assert by["B"]["edl"] == good_edl
    assert "30s media" in by["B"]["edl_checked"]
    assert by["C"]["rationale"] and by["C"]["edl"] == []
    print("  ok: prose and cut gate independently; a grounded cut outlives its "
          "rationale; a reformat with neither is dropped")


def _noted(note, *, duration=30):
    """One EDL note through the real serve-side gate; returns the served segment."""
    a = json.loads(json.dumps(GATE_ANALYSIS))
    a["reformats"] = [{"platform": "TikTok", "edl": [{"in": "0:02", "out": "0:09",
                                                     "note": note}],
                       "rationale": 'Built on "You need to quit your f*cking job."'}]
    out = analyze.gate_payload({"analysis": a, "retrieval": {"duration_s": duration}})
    return out["analysis"]["reformats"][0]["edl"][0], out["evidence_gate"]


def test_edl_note_withholds_a_fabricated_quotation_but_keeps_a_description():
    """A note is gated on the danger a note can actually pose. Unlike a rationale
    — free-floating prose whose lack of a quotation IS the tell — a note labels a
    window whose in/out already passed edl_grounding. So it is withheld when it
    quotes something the creative never said, not merely when it fails to quote.

    Measured on the 31 notes in the real cached corpus: quote-or-silence would
    withhold 26 (84%), of which 24 are accurate labels on verified cuts; this
    rule withholds the 2 that are genuine fabrications."""
    # Descriptions of the window survive — they assert no verbatim content.
    for honest in ("Start with Founder asking age and the response.",
                   "Include the humorous exchange about keeping the buckets.",
                   "Transition to the core message.",
                   ""):
        seg, gate = _noted(honest)
        assert seg["note"] == honest and "note_withheld" not in seg, \
            f"an unquoted description was withheld: {honest!r}"
        assert gate["note_withheld"] == 0

    # A note that quotes the creative correctly survives.
    seg, gate = _noted('Cut on "You need to quit your f*cking job."')
    assert "note_withheld" not in seg and gate["note_withheld"] == 0

    # A note quoting words the creative never says is BLANKED — the JSX ticket
    # builder reads seg.note straight into a real ClickUp description.
    for invented in (
            # the two real fabrications from the cached corpus, in shape
            "Show the CTA 'Start hunting for garage sales, thrift stores'.",
            # a paraphrase dressed as verbatim: the line is "...quit your job"
            'The takeaway: "you need to quit that f*cking job."',
            # one true quote does NOT launder a second invented one
            'Open on "You need to quit your f*cking job." then "I made a million".'):
        seg, gate = _noted(invented)
        assert seg["note"] == "" and seg["note_withheld"] is True, \
            f"a fabricated quotation reached the client: {invented!r}"
        assert gate["note_withheld"] == 1
        # The cut itself is untouched — a bad label is not a bad cut.
        assert seg["in"] == "0:02" and seg["out"] == "0:09"
    print("  ok: EDL notes keep honest descriptions and blank fabricated quotations")


def test_edl_note_gate_holds_under_attack():
    """ADVERSARIAL: every route by which invented note text could reach a ticket.
    The marker strings appear nowhere in the creative, so any of them surviving
    anywhere in the served payload is a leak — the JSX draft path reads the
    served payload, not the panel."""
    markers = ("BUY MY COURSE", "founderhq dot com", "secret nobody tells",
               "ten million dollars")
    attacks = [
        ('Overlay "BUY MY COURSE TODAY" here.', True),
        ("Show 'founderhq dot com signup' at the end.", True),
        ('Add “the secret nobody tells you” card.', True),
        # one true citation does not launder a second invented one
        ('Open "You need to quit your f*cking job." then "ten million dollars".', True),
        # why_it_works is the model's own prose, not evidence — quoting it is
        # not a citation of the creative (the corpus is hook + transcript).
        ('Lean on "the graffiti styling throughout".', True),
        # honest descriptions and real citations are untouched
        ("Start on the answer.", False),
        ('Cut on "You need to quit your f*cking job."', False),
    ]
    for note, should_withhold in attacks:
        seg, gate = _noted(note)
        if should_withhold:
            assert seg["note"] == "" and seg["note_withheld"] is True, \
                f"attack survived: {note!r}"
        else:
            assert seg["note"] == note and "note_withheld" not in seg, \
                f"honest note withheld: {note!r}"

    # A model-supplied verdict cannot forge its way past ours, in either
    # direction — mirrors the grounded_by forgery guard above.
    a = json.loads(json.dumps(GATE_ANALYSIS))
    a["reformats"] = [{"platform": "T", "rationale": 'Built on "You need to quit your f*cking job."',
                       "edl": [{"in": "0:02", "out": "0:09", "note_withheld": False,
                                "note": 'Overlay "BUY MY COURSE TODAY".'},
                               {"in": "0:10", "out": "0:12", "note_withheld": True,
                                "note": "Start on the answer."}]}]
    out = analyze.gate_payload({"analysis": a, "retrieval": {"duration_s": 30}})
    forged, honest = out["analysis"]["reformats"][0]["edl"]
    assert forged["note"] == "" and forged["note_withheld"] is True, \
        "a forged note_withheld=False slipped an invented quotation through"
    assert honest["note"] == "Start on the answer." and "note_withheld" not in honest, \
        "a forged note_withheld=True made an honest note read as withheld"

    # A malformed note fails CLOSED rather than riding through untouched.
    a["reformats"] = [{"platform": "T", "rationale": 'Built on "You need to quit your f*cking job."',
                       "edl": [{"in": "0:02", "out": "0:09",
                                "note": {"evil": "BUY MY COURSE"}}]}]
    out = analyze.gate_payload({"analysis": a, "retrieval": {"duration_s": 30}})
    assert not any(m in json.dumps(out) for m in markers), "a non-string note leaked"
    print("  ok: fabricated, forged, and malformed notes all fail closed")


def test_edl_note_gate_cannot_leak_through_a_rejected_cut():
    """ADVERSARIAL: the note gate rides on the surviving cut, so a rejected cut
    must not carry notes out some other way. A cut that fails edl_grounding is
    emptied, and its notes — honest or invented — go with it."""
    a = json.loads(json.dumps(GATE_ANALYSIS))
    a["reformats"] = [{"platform": "T",
                       "rationale": 'Built on "You need to quit your f*cking job."',
                       "edl": [{"in": "0:02", "out": "9:99",
                                "note": "Show the CTA 'buy my course now today'."}]}]
    out = analyze.gate_payload({"analysis": a, "retrieval": {"duration_s": 30}})
    served = out["analysis"]["reformats"][0]
    assert served["edl"] == [], "a rejected cut still served its segments"
    assert "buy my course" not in json.dumps(out), \
        "a note escaped through a cut the gate had already rejected"
    print("  ok: a rejected cut carries no notes out")


# --------------------------------------------------------------------------- #
# The why_it_works gate — W1 fix: same false-quote-only rule as edl[].note,
# NOT is_grounded's quote-or-silence (see web/analyze.py:121-127 for why).
# --------------------------------------------------------------------------- #
def _why(item, *, other_items=()):
    """One why_it_works item through the real serve-side gate; returns
    (served list, evidence_gate)."""
    a = json.loads(json.dumps(GATE_ANALYSIS))
    a["why_it_works"] = list(other_items) + [item]
    out = analyze.gate_payload({"analysis": a, "retrieval": {"duration_s": 30}})
    return out["analysis"]["why_it_works"], out["evidence_gate"]


def test_why_it_works_withholds_a_fabricated_quotation_but_keeps_a_description():
    """Mirrors test_edl_note_withholds_a_fabricated_quotation_but_keeps_a_description
    exactly — why_it_works and edl[].note are the same shape (a list of
    independent model claims about one creative) and the same danger applies:
    the field's legitimate evidence is often visual and carries no quotable
    span (the module's own measurement: is_grounded would delete 18 of 56 real
    items), so only a claim that quotes something FALSE is withheld."""
    for honest in ("The text is styled like graffiti.",
                   "Shot at night on a wet road, which stands out in the feed.",
                   "The cold open moves fast — no preamble before the hook.",
                   ""):
        served, gate = _why(honest)
        assert served == [honest], f"an unquoted observation was withheld: {honest!r}"
        assert gate["why_withheld"] == 0

    # A claim that quotes the creative correctly survives.
    served, gate = _why('Opens on "You need to quit your f*cking job." cold.')
    assert served == ['Opens on "You need to quit your f*cking job." cold.']
    assert gate["why_withheld"] == 0

    # A claim quoting words the creative never said is DROPPED — anzDraftPrefill
    # reads why_it_works straight into a real ClickUp ticket description.
    for invented in (
            'Founder shouts "BUY MY COURSE" at 0:12.',
            "The on-screen text reads \"viewed by 40 million people\".",
            # one true quote does NOT launder a second invented one
            'Opens on "You need to quit your f*cking job." then claims "ten million views".'):
        served, gate = _why(invented)
        assert served == [], f"a fabricated quotation reached the client: {invented!r}"
        assert gate["why_withheld"] == 1
    print("  ok: why_it_works keeps honest observations and drops fabricated quotations")


def test_why_it_works_gate_holds_under_attack():
    """ADVERSARIAL: same attack set as test_edl_note_gate_holds_under_attack,
    replayed against why_it_works — the marker strings appear nowhere in the
    creative, so any surviving anywhere in the served payload is a leak."""
    markers = ("BUY MY COURSE", "founderhq dot com", "secret nobody tells",
               "ten million dollars")
    attacks = [
        ('Overlay "BUY MY COURSE TODAY" here.', True),
        ("Names 'founderhq dot com signup' in the caption.", True),
        ('Ends on “the secret nobody tells you” card.', True),
        # one true citation does not launder a second invented one
        ('Opens on "You need to quit your f*cking job." then claims "ten million dollars".', True),
        # honest descriptions and real citations are untouched
        ("The color grading is warm and high-contrast.", False),
        ('Leads on "You need to quit your f*cking job."', False),
    ]
    for item, should_withhold in attacks:
        served, gate = _why(item)
        if should_withhold:
            assert served == [] and gate["why_withheld"] == 1, f"attack survived: {item!r}"
        else:
            assert served == [item] and gate["why_withheld"] == 0, \
                f"honest item withheld: {item!r}"

    # A malformed item (non-string) fails CLOSED — dropped, not counted, same
    # treatment _gate_notes gives a non-dict segment.
    a = json.loads(json.dumps(GATE_ANALYSIS))
    a["why_it_works"] = [{"evil": "BUY MY COURSE"}, 12345, None]
    out = analyze.gate_payload({"analysis": a, "retrieval": {"duration_s": 30}})
    assert out["analysis"]["why_it_works"] == []
    assert out["evidence_gate"]["why_withheld"] == 0
    assert not any(m in json.dumps(out) for m in markers), "a non-string item leaked"

    # A non-list why_it_works fails CLOSED via the same path.
    a["why_it_works"] = "BUY MY COURSE TODAY"
    out = analyze.gate_payload({"analysis": a, "retrieval": {"duration_s": 30}})
    assert out["analysis"]["why_it_works"] == []
    print("  ok: fabricated, malformed, and non-list why_it_works all fail closed")


def test_why_it_works_loose_matching_tolerates_punctuation_and_currency_noise():
    """ADVERSARIAL REVIEW FINDING (2026-07-23): the strict rule (the same one
    edl[].note uses) was measured against the real cache corpus on the volume
    (var/analysis/*.json, 5 posts, 32 real items) and found to withhold 7
    (22%) — and every one of the 7 was a real quote of the creative, not an
    invention. Three were pure punctuation/currency-notation noise: a
    trailing "," in why_it_works where the transcript has a "." (the SAME
    quote, restyled mid-sentence in one field vs. sentence-final in the
    other), and "$15" in why_it_works where the transcript spells out plain
    "15". why_item_is_honest's loose matching (_cites(loose=True)) exists to
    stop withholding exactly those two differences — measured post-fix on the
    same real corpus: 4 of 32 (12%) remain withheld, all either a
    self-censored word or an on-screen caption differing from the spoken
    transcript in more than punctuation, i.e. genuinely unverifiable, not
    cosmetic."""
    a = json.loads(json.dumps(GATE_ANALYSIS))
    a["transcript"] = [
        {"speaker": "Founder", "line": "The one mistake is we expect our employees to work hard.", "t": "0:09"},
        {"speaker": "Seller", "line": "Can you do 15?", "t": "0:14"},
        {"speaker": "Founder", "line": "Yeah, I can do 15.", "t": "0:15"},
    ]

    def why(item):
        aa = json.loads(json.dumps(a))
        aa["why_it_works"] = [item]
        out = analyze.gate_payload({"analysis": aa, "retrieval": {"duration_s": 30}})
        return out["analysis"]["why_it_works"], out["evidence_gate"]

    # Real near-misses measured on the volume — restyled, not invented —
    # now survive.
    for restyled in (
            'Founder names the mistake up front: "The one mistake is we expect '
            'our employees to work hard," which sets up the whole video.',
            'The negotiation lands on "Yeah I can do $15." as the agreed price.'):
        served, gate = why(restyled)
        assert served == [restyled] and gate["why_withheld"] == 0, \
            f"a real quote restyled by punctuation/currency was still withheld: {restyled!r}"

    # Loosening must not manufacture a match for words that are not there —
    # dressing a fabrication in the same punctuation/currency noise must not
    # help it ground.
    for invented in (
            'Founder reveals the secret: "the real trick is we underpay our '
            'employees," which is the hook.',
            'The final offer lands on "Yeah I can do $9000." as the price.'):
        served, gate = why(invented)
        assert served == [] and gate["why_withheld"] == 1, \
            f"a fabricated quote grounded through loose matching: {invented!r}"
    print("  ok: loose matching tolerates punctuation/currency restyling but "
          "still catches fabrication")


def test_why_it_works_loose_matching_never_merges_a_decimal():
    """ADVERSARIAL REVIEW FINDING, round 2 (2026-07-23): the first version of
    _loosen stripped EVERY '.'/',' unconditionally, which merges a decimal
    point or thousands separator across two digits — "12.5%" loosens to
    "125%", a DIFFERENT number the creative never said. A reviewer
    constructed a fabricated why_it_works quote claiming a 10x-inflated
    statistic and confirmed it grounded falsely under the first version.
    _strip_non_decimal_punct fixes this: punctuation sandwiched between two
    digits is the number, not styling around it, and is left alone."""
    a = json.loads(json.dumps(GATE_ANALYSIS))
    a["transcript"] = [
        {"speaker": "Founder", "line": "The ad converted at 12.5% versus a 3.9% baseline.", "t": "0:05"},
        {"speaker": "Founder", "line": "We spent 1.5 hours setting this up.", "t": "0:10"},
    ]

    def why(item):
        aa = json.loads(json.dumps(a))
        aa["why_it_works"] = [item]
        out = analyze.gate_payload({"analysis": aa, "retrieval": {"duration_s": 30}})
        return out["analysis"]["why_it_works"], out["evidence_gate"]

    # A fabricated statistic dressed as a "restyled" number must not ground —
    # this is the exact hole the review caught.
    for invented in (
            'Founder claims it "converted at 125%" versus the old approach.',
            'Founder says they "spent 15 hours setting" it up.'):
        served, gate = why(invented)
        assert served == [] and gate["why_withheld"] == 1, \
            f"a fabricated number grounded by merging a decimal point: {invented!r}"

    # A TRUE citation of the exact same decimal must still ground — the fix
    # must not overcorrect into withholding real number citations.
    served, gate = why('Founder notes it "converted at 12.5%" right away.')
    assert served == ['Founder notes it "converted at 12.5%" right away.'] and gate["why_withheld"] == 0
    print("  ok: loose matching cannot merge a decimal into a different "
          "number; a true decimal citation still grounds")


def _cut(edl, *, duration=30, rationale='Built on "You need to quit your f*cking job."'):
    """One cut list through the real gate; returns (served reformat|None, gate)."""
    a = json.loads(json.dumps(GATE_ANALYSIS))
    ref = {"platform": "T", "rationale": rationale}
    if edl is not None:
        ref["edl"] = edl
    a["reformats"] = [ref]
    out = analyze.gate_payload({"analysis": a, "retrieval": {"duration_s": duration}})
    served = out["analysis"]["reformats"]
    return (served[0] if served else None), out["evidence_gate"]


def test_a_withheld_cut_is_distinguishable_from_a_cut_that_never_existed():
    """Both used to serve `edl: []` and render identically, so the panel and the
    ticket said "no cut here" about a cut the gate had just rejected. A rejected
    cut now carries a marker naming the defect; a repost/static post that
    honestly never had one carries nothing, because nothing was withheld."""
    # Never had a cut — the model doing as _REFORMAT_RULES instructed.
    for absent in ([], None):
        ref, gate = _cut(absent)
        assert "edl_withheld" not in ref, "an absent cut was reported as withheld"
        assert gate["edl_withheld"] == 0

    # Every way a cut can be rejected names itself.
    for edl, expected in (
            ([{"in": "0:02", "out": "9:99", "note": "n"}], "past the end of the 30s media"),
            ([{"in": "0:09", "out": "0:02", "note": "n"}], "run forwards"),
            ([{"in": "x", "out": "y", "note": "n"}], "don't parse"),
            ([{"in": "0:02", "out": "0:09", "note": "n"},
              {"in": "0:10", "out": "5:00", "note": "n"}], "past the end of the 30s media")):
        ref, gate = _cut(edl)
        assert ref["edl"] == [], "a rejected cut was still served"
        assert expected in ref["edl_withheld"], \
            f"the withheld cut didn't say why: {ref['edl_withheld']!r}"
        assert gate["edl_withheld"] == 1

    # A rejected cut on a reformat that gets DROPPED (no grounded prose either)
    # still counts — the fabrication happened whether or not a card survived to
    # carry the marker.
    ref, gate = _cut([{"in": "0:02", "out": "9:99", "note": "n"}],
                     rationale="Great for TikTok, add trending audio.")
    assert ref is None and gate["withheld"] == 1 and gate["edl_withheld"] == 1

    # A model-supplied marker cannot forge a rejection that never happened.
    a = json.loads(json.dumps(GATE_ANALYSIS))
    a["reformats"] = [{"platform": "T", "edl_withheld": "FORGED",
                       "rationale": 'Built on "You need to quit your f*cking job."',
                       "edl": [{"in": "0:02", "out": "0:09", "note": "n"}]}]
    out = analyze.gate_payload({"analysis": a, "retrieval": {"duration_s": 30}})
    served = out["analysis"]["reformats"][0]
    assert "edl_withheld" not in served and served["edl"], \
        "a forged edl_withheld survived onto a perfectly good cut"
    print("  ok: a withheld cut names its defect; an absent one is not a withholding")


def test_a_kept_card_never_withholds_both_carriers_at_once():
    """The withheld-prose copy promises "Only the cut below remains", so a kept
    card must never have BOTH withheld — that copy would be a lie. The drop rule
    guarantees it: a card survives only if prose or cut grounded, so whichever
    one was withheld, the other is present."""
    for rationale in ('Built on "You need to quit your f*cking job."',
                      "Perfect for TikTok, add trending audio."):
        for edl in ([], [{"in": "0:02", "out": "0:09", "note": "n"}],
                    [{"in": "0:02", "out": "9:99", "note": "n"}]):
            ref, _ = _cut(edl, rationale=rationale)
            if ref is None:
                continue
            assert not (ref.get("rationale_withheld") and ref.get("edl_withheld")), \
                f"a kept card withheld both carriers: {rationale!r} {edl!r}"
    print("  ok: no kept card ever withholds prose and cut together")


def test_edl_grounding_checks_the_cut_against_the_media():
    for bad, why in (([], "empty"),
                     ([{"in": "0:05", "out": "0:05", "note": "n"}], "zero-length"),
                     ([{"in": "0:09", "out": "0:02", "note": "n"}], "runs backwards"),
                     ([{"in": "0:02", "out": "1:40", "note": "n"}], "past the media"),
                     ([{"in": "x", "out": "0:09", "note": "n"}], "unparseable"),
                     ([{"in": "0:02", "out": "0:09", "note": "n"},
                       {"in": "0:10", "out": "5:00", "note": "n"}], "one bad row")):
        ok, _ = analyze.edl_grounding(bad, 30)
        assert not ok, f"an EDL that is {why} was accepted"
    ok, why = analyze.edl_grounding([{"in": "0:02", "out": "0:29", "note": "n"}], 30)
    assert ok and "30s media" in why
    # h:mm:ss and bare seconds both parse.
    assert analyze.edl_grounding([{"in": "0:00:02", "out": "0:01:10", "note": "n"}], 120)[0]
    assert analyze.edl_grounding([{"in": "2", "out": "9s", "note": "n"}], 30)[0]
    # YouTube is never downloaded, so there is no duration to check against.
    # The cut still renders — it is the deliverable — but says it is unverified
    # rather than implying a check that never happened.
    ok, why = analyze.edl_grounding([{"in": "0:02", "out": "9:40", "note": "n"}], None)
    assert ok and "not verified" in why, why
    print("  ok: cuts must parse, run forwards and land inside the media; "
          "unknown duration renders but says it is unverified")


def test_gate_is_field_scoped_and_leaves_the_rest_alone():
    """archive_moments reads hook + transcript out of this same cache as its
    retrieval corpus — the gate must never touch them, or a different screen
    silently changes behaviour. why_it_works IS gated (false-quote-only, see
    the why_it_works tests below), but GATE_ANALYSIS's item quotes nothing, so
    it survives this pass untouched — this test only proves hook/transcript
    are truly hands-off, not that why_it_works escapes the gate entirely."""
    a = json.loads(json.dumps(GATE_ANALYSIS))
    a["reformats"] = [{"platform": "TikTok", "rationale": "generic prose", "edl": []}]
    out = analyze.gate_payload({"state": "done", "analysis": a, "retrieval": {}})
    assert out["analysis"]["hook"] == GATE_ANALYSIS["hook"], "hook must survive"
    assert out["analysis"]["transcript"] == GATE_ANALYSIS["transcript"]
    assert out["analysis"]["why_it_works"] == GATE_ANALYSIS["why_it_works"], \
        "an unquoted why_it_works item makes no checkable claim and must survive"
    assert out["evidence_gate"]["why_withheld"] == 0
    print("  ok: gate touches reformats only; hook/transcript intact; an "
          "unquoted why_it_works item is untouched")


def test_gate_survives_malformed_and_never_mutates_its_input():
    for bad in (None, {}, {"analysis": None}, {"analysis": {}},
                {"analysis": {"reformats": "not-a-list"}}):
        analyze.gate_payload(bad)  # must not raise

    # The early-return branch (a malformed "reformats" field) still has to
    # gate why_it_works — it builds its own analysis/evidence_gate dict
    # separately from the normal-return branch, so a future refactor that
    # consolidates the two could silently drop the why_it_works override and
    # leak a fabricated item on any post whose reformats field is malformed.
    a = json.loads(json.dumps(GATE_ANALYSIS))
    a["why_it_works"] = ["The text is styled like graffiti.",
                          'Founder shouts "BUY MY COURSE" at 0:12.']
    a["reformats"] = "not-a-list"
    out = analyze.gate_payload({"analysis": a, "retrieval": {}})
    assert out["analysis"]["reformats"] == []
    assert out["analysis"]["why_it_works"] == ["The text is styled like graffiti."], \
        "the early-return branch served a fabricated why_it_works item"
    assert out["evidence_gate"]["why_withheld"] == 1

    # A reformat of an unusable shape is not grounded, and it still COUNTS —
    # "N withheld" is a number shown to a user, so it may not quietly under-report.
    out = analyze.gate_payload({"analysis": {"reformats": [None, "x"]}})
    assert out["analysis"]["reformats"] == []
    assert out["evidence_gate"] == {"kept": 0, "withheld": 2,
                                    "rationale_withheld": 0, "note_withheld": 0,
                                    "edl_withheld": 0, "edl_no_timeline": 0,
                                    "edl_withheld_unshown": 0,
                                    "why_withheld": 0}, out["evidence_gate"]

    # The gate runs on whatever JSON is on the volume, which may predate the
    # current schema or have been truncated. validate_analysis never sees those.
    # A malformed one must not 500 the endpoint (read_cache only catches OSError
    # and JSONDecodeError) and must not slip an unverified rationale through:
    # the gate fails CLOSED.
    ref = {"platform": "T", "rationale": "generic playbook prose", "edl": []}
    for broken in ({"hook": 5, "transcript": []},
                   {"hook": "h", "transcript": "not-a-list"},
                   {"hook": "h", "transcript": ["x", 1]},
                   {"hook": None, "transcript": [{"line": None, "t": None}]}):
        out = analyze.gate_payload(
            {"analysis": {**broken, "reformats": [ref]}, "retrieval": {}})
        assert out["analysis"]["reformats"] == [], broken
        assert out["evidence_gate"]["kept"] == 0, broken
        assert out["evidence_gate"]["withheld"] == 1, broken
    for bad_rationale in (12345, {"x": "y"}, ["a"], None):
        out = analyze.gate_payload({"analysis": {
            "hook": "h", "transcript": [],
            "reformats": [{"platform": "T", "rationale": bad_rationale}]}})
        assert out["evidence_gate"]["kept"] == 0, bad_rationale
        assert out["evidence_gate"]["withheld"] == 1, bad_rationale

    # A model-supplied "grounded_by" cannot forge an anchor — ours always wins.
    a = json.loads(json.dumps(GATE_ANALYSIS))
    a["reformats"] = [{"platform": "T", "edl": [], "grounded_by": "FAKE ANCHOR",
                       "rationale": 'Built on "You need to quit your f*cking job."'}]
    out = analyze.gate_payload({"analysis": a, "retrieval": {}})
    assert out["analysis"]["reformats"][0]["grounded_by"].startswith("quotes this")

    # The gate returns a new payload. read_cache re-parses from disk today, so
    # mutation would be invisible — until someone memoizes that read (tempting:
    # the panel polls every 2.5s), and a mutating gate would eat the cached copy.
    a = json.loads(json.dumps(GATE_ANALYSIS))
    a["reformats"] = [{"platform": "TikTok", "rationale": "generic", "edl": []}]
    payload = {"state": "done", "analysis": a, "retrieval": {}}
    analyze.gate_payload(payload)
    assert len(payload["analysis"]["reformats"]) == 1, \
        "gate_payload mutated the payload it was handed"
    assert "evidence_gate" not in payload
    print("  ok: malformed shapes count as withheld; the input payload is untouched")


def test_gate_applies_to_already_cached_analyses_on_read():
    """The gate rides read_cache, so the analyses already on the volume are
    covered with no migration and no re-analysis — and the file on disk keeps
    the raw model output, so what the model said stays auditable. Also proves
    this holds for why_it_works, on a cache file written BEFORE this gate
    existed — the exact "stale cache" scenario the rationale gate already
    covers, now covered for why_it_works too, with no backfill required."""
    _reset_module()
    raw = {"state": "done", "post_id": "ig:old", "retrieval": {"duration_s": 30},
           "analysis": {**json.loads(json.dumps(GATE_ANALYSIS)),
               "why_it_works": [
                   "The text is styled like graffiti.",  # unquoted — survives
                   'Founder shouts "BUY MY COURSE" at 0:12.'],  # fabricated — withheld
               "reformats": [
                   {"platform": "TikTok", "rationale": "Perfect for TikTok.", "edl": []},
                   {"platform": "LinkedIn", "edl": [],
                    "rationale": 'Built on "You need to quit your f*cking job."'}]}}
    analyze._write_cache("ig:old", raw)

    served = analyze.job_status("ig:old")
    assert [r["platform"] for r in served["analysis"]["reformats"]] == ["LinkedIn"]
    assert served["analysis"]["why_it_works"] == ["The text is styled like graffiti."], \
        "the fabricated quote must not survive a pre-existing cache file"
    assert "BUY MY COURSE" not in json.dumps(served), \
        "a fabricated why_it_works quote leaked through a stale cache read"
    assert served["evidence_gate"] == {"kept": 1, "withheld": 1,
                                       "rationale_withheld": 0,
                                       "note_withheld": 0, "edl_withheld": 0,
                                       "edl_no_timeline": 0,
                                       "edl_withheld_unshown": 0,
                                       "why_withheld": 1}

    on_disk = json.loads(analyze._cache_path("ig:old").read_text())
    assert len(on_disk["analysis"]["reformats"]) == 2, \
        "the raw model output must stay on disk as the audit trail"
    assert len(on_disk["analysis"]["why_it_works"]) == 2, \
        "the raw model output must stay on disk as the audit trail"
    print("  ok: pre-existing caches are gated on read for why_it_works too; "
          "disk keeps the raw output")


def test_gate_covers_both_client_paths():
    """Proof by exhaustion that no served payload escapes: GET /api/analysis and
    the POST cache-hit are the only two routes a done analysis can take."""
    _reset_module()
    seed_post("ig:gate", "instagram", "INSTAGRAM_REEL",
              "https://www.instagram.com/reel/GATE/", native="777", caption="c")
    ungrounded = json.loads(json.dumps(RECORDED_ANALYSIS))
    ungrounded["reformats"] = [
        # ungrounded prose, no cut to fall back on -> must not leave the server
        {"platform": "LinkedIn", "rationale": "Ideal for a professional audience.",
         "edl": []},
        # ungrounded prose, but a real cut of the media -> the cut survives,
        # the prose does not
        {"platform": "TikTok", "rationale": "Perfect for TikTok, add trending audio.",
         "edl": [{"in": "0:00", "out": "0:06", "note": "cold open"}]}]
    # RECORDED_ANALYSIS's two why_it_works items both quote real lines and
    # must survive; this third item fabricates a quote and must not leave
    # the server on either client route.
    ungrounded["why_it_works"] = RECORDED_ANALYSIS["why_it_works"] + [
        'Founder shouts "viewed by 40 million people" right after the cold open.']
    envelope = {"candidates": [{"content": {"parts": [
        {"text": json.dumps(ungrounded)}]}}], "usageMetadata": {}}
    orig = (analyze._graph_media, analyze._download, analyze._call_vertex)
    try:
        analyze._graph_media = lambda nid, tok: {
            "media_type": "VIDEO", "media_url": "u://v", "thumbnail_url": "u://t"}
        analyze._download = lambda url: synth_mp4(95)
        analyze._call_vertex = lambda parts: envelope

        client.post("/api/analyze", json={"post_id": "ig:gate"})
        _wait_settled("ig:gate")

        def check(payload, route):
            served = payload["analysis"]["reformats"]
            assert [r["platform"] for r in served] == ["TikTok"], \
                f"{route} served the wrong set: {[r['platform'] for r in served]}"
            # The ungrounded prose is gone from BOTH survivors' text...
            assert served[0]["rationale"] == "", f"{route} served withheld prose"
            assert served[0]["rationale_withheld"] is True
            # ...but the cut of the real media stayed.
            assert served[0]["edl"] == [{"in": "0:00", "out": "0:06",
                                         "note": "cold open"}], route
            # The two real why_it_works citations survive; the fabricated
            # third item does not.
            assert payload["analysis"]["why_it_works"] == RECORDED_ANALYSIS["why_it_works"], \
                f"{route} dropped a grounded why_it_works item or kept the fake one"
            assert payload["evidence_gate"] == {"kept": 1, "withheld": 1,
                                                "rationale_withheld": 1,
                                                "note_withheld": 0,
                                                "edl_withheld": 0,
                                                "edl_no_timeline": 0,
                                                "edl_withheld_unshown": 0,
                                                "why_withheld": 1}, route
            assert "professional audience" not in json.dumps(payload), \
                f"{route} leaked the withheld rationale somewhere in the payload"
            assert "40 million" not in json.dumps(payload), \
                f"{route} leaked the fabricated why_it_works quote somewhere in the payload"

        check(client.get("/api/analysis", params={"post_id": "ig:gate"}).json(), "GET")
        check(client.post("/api/analyze", json={"post_id": "ig:gate"}).json(), "POST")
        # The hook still ships — the panel stopped rendering it, the data stayed.
        got = client.get("/api/analysis", params={"post_id": "ig:gate"}).json()
        assert got["analysis"]["hook"] == "$699?"
    finally:
        analyze._graph_media, analyze._download, analyze._call_vertex = orig
    print("  ok: both client paths gated; ungrounded reformat never leaves the server")


def test_prompt_binds_rule_1_to_rationale_in_every_mode():
    """The gate drops ungrounded rationales; the prompt has to stop producing
    them, or every reformat abstains forever. Both halves, or neither works."""
    post = {"platform": "instagram", "post_format": "INSTAGRAM_REEL",
            "published_at": "2026-06-04T03:21:52Z", "caption": "cap"}
    prompts = {
        "edl": analyze.build_prompt(post, {"mode": "video", "duration_s": 95,
                                           "already_on": []}, None),
        "repost": analyze.build_prompt(post, {"mode": "video", "duration_s": 9.6,
                                              "already_on": []}, None),
        "static": analyze.build_prompt(post, {"mode": "image",
                                              "already_on": []}, None),
    }
    for mode, prompt in prompts.items():
        assert "EVIDENCE OR SILENCE" in prompt, mode
        assert "rationale must cite something observable" in prompt, \
            f"RULE 1 does not reach rationale in {mode} mode"
        assert "DISCARDED before anyone sees it" in prompt, \
            f"{mode} prompt does not tell the model the gate exists"
    # The two modes that route ALL guidance into rationale must say so locally.
    for mode in ("repost", "static"):
        assert "Rule 1 still binds" in prompts[mode], mode
    print("  ok: RULE 1 binds rationale in all three modes; repost/static restate it")


A_CUT = [{"in": "0:04", "out": "1:12", "note": "Open on the haggle."},
         {"in": "1:20", "out": "2:05", "note": "Land on the handshake."}]
_DEFAULT_CUT = object()   # `None` is a value under test here, not "unset"


def _cut_in_mode(mode, duration, *, edl=_DEFAULT_CUT, has_video=_DEFAULT_CUT,
                 rationale='Built on "You need to quit your f*cking job."'):
    """One cut list through the real gate for a given retrieval mode.
    Returns (served reformat|None, evidence_gate)."""
    a = json.loads(json.dumps(GATE_ANALYSIS))
    a["reformats"] = [{"platform": "T", "rationale": rationale,
                       "edl": json.loads(json.dumps(
                           A_CUT if edl is _DEFAULT_CUT else edl))}]
    retrieval = {"mode": mode, "duration_s": duration}
    if has_video is not _DEFAULT_CUT:      # omitted entirely = a pre-field cache
        retrieval["carousel_has_video"] = has_video
    out = analyze.gate_payload(
        {"state": "done", "post_id": "p", "analysis": a, "retrieval": retrieval})
    served = out["analysis"]["reformats"]
    return (served[0] if served else None), out["evidence_gate"]


def test_a_timeline_less_medium_withholds_the_whole_cut():
    """W2. A still image has no time axis, so no row of a cut list can point
    into one — the list is rejected WHOLE, without any per-row test, because
    there is no good row to keep. Before this, `0:04 → 1:12` on a photograph
    parsed, ran forwards, and was served as "timestamps from the source video"
    into a real ClickUp ticket."""
    for mode, duration, has_video, expect in (
            ("image", None, _DEFAULT_CUT, "still image"),
            ("cover_only", None, _DEFAULT_CUT, "cover frame"),
            ("carousel", None, False, "carousel of photos")):
        ref, gate = _cut_in_mode(mode, duration, has_video=has_video)
        assert ref is not None, f"{mode}: the card should survive on its rationale"
        assert ref["edl"] == [], f"{mode}: a cut was served for media with no timeline"
        assert expect in ref.get("edl_withheld", ""), \
            f"{mode}: marker did not name the defect: {ref.get('edl_withheld')!r}"
        assert "edl_checked" not in ref, \
            f"{mode}: a withheld cut must not also carry a verification receipt"
        assert gate["edl_withheld"] == 1 and gate["edl_no_timeline"] == 1, \
            f"{mode}: {gate}"
    # The helper itself reads only server-built retrieval fields.
    assert analyze.media_has_no_timeline({"mode": "image"}) is not None
    assert analyze.media_has_no_timeline({"mode": "carousel",
                                         "carousel_has_video": False})
    print("  ok: image / cover_only / photo-only carousel cannot carry a cut")


def test_the_no_timeline_gate_spares_media_the_model_actually_watched():
    """The W1 precedent, applied: withhold only where evidence CANNOT exist, not
    wherever we failed to check. YouTube is handed to Gemini as a fileUri and
    never downloaded, and an ordinary mp4 can defeat the mvhd parse — in both
    cases a timeline exists and the model watched real motion, so the cut
    survives with the honest "not verified" receipt it already carried.

    This is the whole reason the gate keys on the medium and not on
    `duration_s is None`: all 25 no-duration cut rows on the hosted corpus are
    this case (docs/w2-edl-no-duration-gate-2026-07-27/recon.md), and a rule
    that withheld every unverified cut would have deleted every one of them."""
    for mode, duration, has_video in (
            ("youtube", None, _DEFAULT_CUT),   # never downloaded, by design
            ("video", None, _DEFAULT_CUT),     # mvhd parse failed
            ("carousel", 200.0, True),         # carousel WITH a video child
            # The case two adversarial reviewers caught: an IG carousel whose
            # video child is a fragmented mp4. The bytes ARE inlined to Gemini,
            # but mp4_duration_s returns None, so duration_s stays None. Keying
            # on duration would delete this cut while the SAME parse failure on
            # a single-video post keeps its own — identical evidence, opposite
            # verdict. carousel_has_video is why it doesn't.
            ("carousel", None, True)):
        ref, gate = _cut_in_mode(mode, duration, has_video=has_video)
        assert ref is not None and len(ref["edl"]) == 2, \
            f"{mode}/{duration}/{has_video}: cut was deleted"
        assert "edl_withheld" not in ref, f"{mode}: {ref.get('edl_withheld')!r}"
        assert gate["edl_no_timeline"] == 0, f"{mode}: {gate}"
    # An unrecognised mode, no retrieval at all, or a carousel cached BEFORE
    # carousel_has_video existed: none of these establish that a timeline is
    # impossible, so none of them claim it.
    for retrieval in ({"mode": "tiktok_native"}, {}, None, "not-a-dict",
                      {"mode": "carousel", "duration_s": None},
                      {"mode": "carousel", "carousel_has_video": None}):
        assert analyze.media_has_no_timeline(retrieval) is None, retrieval
    # Duration-known media is untouched: the existing range check still rules.
    ref, gate = _cut_in_mode("video", 51.0)
    assert ref["edl"] == [] and "past the end" in ref["edl_withheld"]
    assert gate["edl_withheld"] == 1 and gate["edl_no_timeline"] == 0, gate
    print("  ok: youtube / unparsed mp4 / video-bearing carousel keep their cuts")


def test_no_timeline_gate_is_structural_and_no_prose_can_ground_a_cut():
    """The W1 decimal-merging trap, checked for this gate: a fabricated statistic
    must never be able to ground a claim. This gate does no text matching at all
    — it reads `retrieval.mode` and `retrieval.duration_s`, both built by
    `retrieve` from the media fetch and never from the model — so the proof is
    that the verdict is IDENTICAL no matter what the prose says, including the
    "12.5%" -> "125%" shape that broke the why_it_works matcher."""
    verdicts = set()
    for note in ("Open on the haggle.",                             # neutral
                 'Founder says "You need to quit your f*cking job."',   # true quote
                 'Founder says "Start hunting for garage sales."',      # fabricated quote
                 "Retention held at 12.5% through this window.",     # fabricated stat
                 "Retention held at 125% through this window.",      # the merged form
                 "0:04 is 12.5 seconds in on a 41.0s cut"):          # numbers everywhere
        ref, gate = _cut_in_mode("image", None,
                                 edl=[{"in": "0:04", "out": "1:12", "note": note}])
        verdicts.add((ref["edl"] == [], bool(ref.get("edl_withheld")),
                      gate["edl_no_timeline"]))
        assert ref["edl"] == [], f"prose changed a structural verdict: {note!r}"
    assert verdicts == {(True, True, 1)}, f"verdict varied with prose: {verdicts}"
    # And the reverse direction: a perfectly grounded rationale does not buy a
    # timeline either. The card survives on its prose; the cut still goes.
    ref, _ = _cut_in_mode("image", None,
                          rationale='On-screen: "FOLDING AFTER A BAD DAY IS WHY '
                                    'MOST PEOPLE LOSE."')
    assert ref["grounded_by"] and ref["edl"] == [], ref
    # The note gate is untouched on media that DOES have a timeline: a
    # fabricated quotation is still blanked there, so this gate did not
    # accidentally shadow it.
    ref, gate = _cut_in_mode(
        "youtube", None,
        edl=[{"in": "0:04", "out": "1:12",
              "note": 'Founder says "Start hunting for garage sales."'}])
    assert ref["edl"][0]["note_withheld"] and ref["edl"][0]["note"] == ""
    assert gate["note_withheld"] == 1, gate
    print("  ok: the gate is structural — no quote, stat or merged decimal moves it")


def test_no_timeline_withholding_is_marked_never_silent():
    """No silent vanish. Every path a withheld cut can take is either marked on
    the reformat (which both the panel and the ticket prefill branch on) or
    counted in evidence_gate — and an honest absence still produces neither."""
    # 1. Card survives on grounded prose -> per-reformat marker, both counters.
    ref, gate = _cut_in_mode("image", None)
    assert ref["edl_withheld"] and gate["edl_withheld"] == gate["edl_no_timeline"] == 1
    # The marker reads as a noun phrase in BOTH consumers' sentences:
    #   panel  : "...but it gave {edl_withheld}, so none of it is verified"
    #   ticket : "...but it gave {edl_withheld}. Nothing here is a verified..."
    assert not ref["edl_withheld"].endswith("."), ref["edl_withheld"]
    assert ref["edl_withheld"][0].islower(), ref["edl_withheld"]
    assert gate["edl_withheld_unshown"] == 0, "a card is here to carry the marker"
    # 2. Prose ungrounded too -> the whole card is dropped, so `edl_withheld`
    #    has no card left to sit on. An adversarial review proved the panel then
    #    rendered byte-for-byte like a post that never proposed a cut: the two
    #    counters recording the fabrication were read by nobody. The panel now
    #    reads edl_withheld_unshown (AnzUnshownCuts), so it must be set here.
    ref, gate = _cut_in_mode("image", None, rationale="Great for TikTok, add audio.")
    assert ref is None and gate["withheld"] == 1, gate
    assert gate["edl_withheld"] == 1 and gate["edl_no_timeline"] == 1, gate
    assert gate["edl_withheld_unshown"] == 1, \
        f"a dropped card's rejected cut has no surface to state itself: {gate}"
    #    ...and a card dropped WITHOUT having proposed a cut must not inflate it,
    #    or the panel claims a fabrication that never happened.
    ref, gate = _cut_in_mode("image", None, edl=[],
                             rationale="Great for TikTok, add audio.")
    assert ref is None and gate["withheld"] == 1, gate
    assert gate["edl_withheld_unshown"] == 0, gate
    # 3. A static post that correctly returns no cut is NOT a withholding — it
    #    must acquire no marker just because its media has no timeline.
    for absent in ([], None):
        ref, gate = _cut_in_mode("image", None, edl=absent)
        assert "edl_withheld" not in ref, "an absent cut was reported as withheld"
        assert gate["edl_withheld"] == 0 and gate["edl_no_timeline"] == 0, gate
    # 3b. A malformed `edl` is rejected by the SHAPE guard, before the
    #     no-timeline rule is consulted. The marker says so; the counter must
    #     agree, or a reader of evidence_gate concludes "the model invented a
    #     cut for a photo" about what was really an unusable cache row.
    for junk in ("0:04-1:12", 3, True, {"in": "0:04"}):
        ref, gate = _cut_in_mode("image", None, edl=junk)
        assert "check out against this media" in ref["edl_withheld"], junk
        assert gate["edl_withheld"] == 1, (junk, gate)
        assert gate["edl_no_timeline"] == 0, \
            f"a shape rejection was booked as a no-timeline one: {junk!r} {gate}"
    # 4. Model-supplied verdict fields cannot forge their way past the gate.
    a = json.loads(json.dumps(GATE_ANALYSIS))
    a["reformats"] = [{"platform": "T", "rationale": 'Built on "Yes, sir."',
                       "edl": json.loads(json.dumps(A_CUT)),
                       "edl_checked": "cut points land inside the 90s media"}]
    out = analyze.gate_payload({"state": "done", "analysis": a,
                                "retrieval": {"mode": "image", "duration_s": None}})
    served = out["analysis"]["reformats"][0]
    assert "edl_checked" not in served, "a forged receipt survived the gate"
    assert served["edl_withheld"] and served["edl"] == []
    print("  ok: withheld cuts are marked and counted; honest absences are not")


def main() -> int:
    print("Track B analyze tests")
    print("=" * 52)
    tests = [test_mp4_duration_parser,
             test_duration_router_modes_and_prompt_rules,
             test_validate_recorded_response_and_rejects,
             test_retrieval_ig_video_and_fallback_and_carousel,
             test_retrieval_youtube_no_download,
             test_bridge_tiktok_via_instagram_sibling,
             test_linkedin_never_bridges_today,
             test_bridge_missing_is_honest_no_path,
             test_missing_token_is_named,
             test_retrieval_fb_video_photo_multiphoto_text,
             test_fb_page_token_mint_caches_and_degrades,
             test_capabilities_reflect_token_and_vertex,
             test_endpoint_loop_cache_and_force,
             test_unknown_post_rejects_synchronously_400,
             test_valid_post_still_starts_a_job,
             test_vertex_429_retries_once_then_succeeds,
             test_vertex_429_twice_fails_honestly_and_is_bounded,
             test_vertex_non_429_never_retries,
             test_gate_grounds_only_on_real_evidence,
             test_gate_never_grounds_on_a_timestamp,
             test_gate_does_not_mistake_apostrophes_for_quotation,
             test_gate_requires_a_word_aligned_quotation,
             test_gate_never_shears_a_contraction,
             test_gate_requires_the_quote_to_carry_content,
             test_edl_and_rationale_are_gated_independently,
             test_edl_grounding_checks_the_cut_against_the_media,
             test_a_timeline_less_medium_withholds_the_whole_cut,
             test_the_no_timeline_gate_spares_media_the_model_actually_watched,
             test_no_timeline_gate_is_structural_and_no_prose_can_ground_a_cut,
             test_no_timeline_withholding_is_marked_never_silent,
             test_why_it_works_withholds_a_fabricated_quotation_but_keeps_a_description,
             test_why_it_works_gate_holds_under_attack,
             test_why_it_works_loose_matching_tolerates_punctuation_and_currency_noise,
             test_why_it_works_loose_matching_never_merges_a_decimal,
             test_gate_is_field_scoped_and_leaves_the_rest_alone,
             test_gate_survives_malformed_and_never_mutates_its_input,
             test_gate_applies_to_already_cached_analyses_on_read,
             test_gate_covers_both_client_paths,
             test_prompt_binds_rule_1_to_rationale_in_every_mode]
    failed = 0
    for fn in tests:
        try:
            fn()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {fn.__name__}: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 52)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
