"""Tests for the Moment Pairing Queue (/api/moment-pairs/*) and its grouping.

Pins:
  1. ONLY CONFIRMED PAIRS GROUP. Pending, rejected and unsure rows never group
     anything on Second Chances — a false grouping is a fabricated statistic.
  2. SEEDED TRUTH IS PROTECTED. Rows with decided_by='seed' (ticket lineage /
     transcript adjudication) cannot be re-decided through the API: 409.
  3. REJECTIONS ARE STORED, and the stats endpoint surfaces accept-rate by score
     band — the queue IS the matcher's calibration loop.
  4. MANUAL PAIRING is first-class: both permalinks must resolve to cohort
     posts; refusals NAME the failing side; duplicates 409 with the existing
     decision; created rows carry provenance='manual', decision='confirmed'.
  5. NO-PAIRS = NO CHANGE. With no confirmed pairs touching the payload, Second
     Chances rows are byte-identical to the pre-moment shape (no moment_* keys),
     and a DB without the table at all degrades honestly, never crashes.
  6. THE STRING "not posted" NEVER APPEARS in any payload of either surface.
  7. The backfill script is idempotent and respects its cap.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_moment_pairs.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="moment_pairs_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web import api  # noqa: E402
from web import second_chances as sc  # noqa: E402
from web.api import app  # noqa: E402

client = TestClient(app)
AS_OF = date(2026, 7, 28)
IN_WINDOW = "2026-06-01T12:00:00Z"


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


def add_post(c, post_id, *, platform="youtube", handle="FounderHQ",
             post_format="YOUTUBE_SHORT", published_at=IN_WINDOW, views=1,
             caption="a perfectly distinctive caption for testing purposes",
             permalink=None, native=None, category=None):
    c.execute("INSERT INTO content(content_id, origin, title) VALUES(?, 'sprout', ?)",
              ("sprout:" + post_id, caption))
    c.execute(
        "INSERT INTO posts(post_id, content_id, platform, handle, post_format, "
        "content_category, permalink, native_post_id, source, published_at) "
        "VALUES(?,?,?,?,?,?,?,?, 'sprout', ?)",
        (post_id, "sprout:" + post_id, platform, handle, post_format, category,
         permalink or f"https://www.youtube.com/watch?v={post_id[-11:]:>11}".replace(" ", "a"),
         native or post_id, published_at))
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views) "
              "VALUES(?, '2026-07-28T00:00:00Z', 'sprout', ?)", (post_id, views))


def insert_pair(c, a, b, *, decision=None, provenance="machine", score=1.0,
                decided_by=None):
    a, b = sorted((a, b))
    c.execute(
        "INSERT INTO moment_pairs (post_a, post_b, score, signals, provenance, "
        "decision, decided_by, decided_at, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (a, b, score, json.dumps(["caption_trigram"]), provenance, decision,
         decided_by, "2026-07-28T00:00:00Z", "2026-07-28T00:00:00Z"))
    return c.execute("SELECT pair_id FROM moment_pairs WHERE post_a=? AND post_b=?",
                     (a, b)).fetchone()[0]


def compute():
    conn = db.get_connection()
    conn.create_function("post_key", 1, api.post_key, deterministic=True)
    return sc.compute(conn, AS_OF)


# ------------------------------------------------------------ 1. grouping gate

def test_only_confirmed_pairs_group():
    reset_db()
    c = db.get_connection()
    add_post(c, "youtube:ytvid:aaaaaaaaaaa", permalink="https://www.youtube.com/watch?v=aaaaaaaaaaa",
             published_at="2026-05-01T00:00:00Z")
    add_post(c, "instagram:igmed:111", platform="instagram", post_format="INSTAGRAM_REEL",
             permalink="https://www.instagram.com/reel/AAAAAAAAAAA/",
             published_at="2026-05-03T00:00:00Z")
    pid = insert_pair(c, "youtube:ytvid:aaaaaaaaaaa", "instagram:igmed:111")
    c.commit()

    d = compute()
    assert d["moments"] == {}, "a PENDING pair grouped — only confirmed may group"
    assert all("moment_id" not in r for r in d["rows"])

    r = client.post("/api/moment-pairs/decide",
                    json={"pair_id": pid, "decision": "confirmed"})
    assert r.status_code == 200, r.text
    d = compute()
    assert len(d["moments"]) == 1, "a confirmed pair must group its two posts"
    grouped = [r for r in d["rows"] if r.get("moment_id")]
    assert len(grouped) == 2
    assert [g["chance"] for g in sorted(grouped, key=lambda g: g["published_at"])] == [1, 2], (
        "chance numbers must follow publish order within the moment")
    assert grouped[0]["moment_provenance"] == ["machine"]

    # re-deciding is still allowed, but must now name the verdict it replaces
    # (compare-and-set, 2026-08-19) so a stale view cannot reverse a colleague
    r = client.post("/api/moment-pairs/decide",
                    json={"pair_id": pid, "decision": "rejected",
                          "expect": "confirmed"})
    assert r.status_code == 200
    d = compute()
    assert d["moments"] == {}, "a REJECTED pair still grouped"
    row = db.get_connection().execute(
        "SELECT decision, decided_by FROM moment_pairs WHERE pair_id=?", (pid,)).fetchone()
    assert row[0] == "rejected" and row[1], (
        "the rejection must be STORED with its decider — it is the calibration data")

    r = client.post("/api/moment-pairs/decide",
                    json={"pair_id": pid, "decision": "unsure",
                          "expect": "rejected"})
    assert r.status_code == 200
    assert compute()["moments"] == {}, "an UNSURE pair must not group"
    print("  ok: pending/rejected/unsure never group; confirmed groups with chance order")


def test_transitive_closure_and_outside_members():
    """A confirmed chain A-B, B-C groups all three; a member outside the payload
    (over target) is counted and stated, never silently implied absent."""
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_1", published_at="2026-05-01T00:00:00Z", views=1)
    add_post(c, "yt_2", published_at="2026-05-05T00:00:00Z", views=2)
    add_post(c, "yt_3", published_at="2026-05-09T00:00:00Z",
             views=sc.VIEWS_TARGETS["youtube"] * 2)   # over target -> not in payload
    insert_pair(c, "yt_1", "yt_2", decision="confirmed", decided_by="t")
    insert_pair(c, "yt_2", "yt_3", decision="confirmed", decided_by="t")
    c.commit()
    d = compute()
    grouped = [r for r in d["rows"] if r.get("moment_id")]
    assert len(grouped) == 2, "the two under-target members must group"
    assert all(g["moment_total"] == 3 for g in grouped)
    assert all(g["moment_outside"] == 1 for g in grouped), (
        "the over-target third member must be counted as outside, not vanish")
    print("  ok: transitive closure groups chains; outside members are counted")


def test_no_pairs_means_byte_identical_rows():
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_1", views=1)
    c.commit()
    d = compute()
    assert d["moments"] == {}
    assert all("moment_id" not in r and "moment_total" not in r for r in d["rows"]), (
        "with no confirmed pairs, rows must carry no moment_* keys at all — "
        "the flat payload stays byte-identical to the pre-moment shape")
    # table absent entirely (deploy gap): degrade honestly, never crash
    c.execute("DROP TABLE moment_pairs")
    c.commit()
    d = compute()
    assert d["moments"] == {} and d["rows"], "absent table must be a no-op"
    q = client.get("/api/moment-pairs/queue")
    assert q.status_code == 200 and q.json()["ready"] is False, (
        "the queue must say the table is absent, not 500")
    print("  ok: no pairs / no table = flat list unchanged, honest degrade")


# ------------------------------------------------------------- 2. seed guard

def test_seeded_pairs_cannot_be_redecided():
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_1")
    add_post(c, "ig_1", platform="instagram", post_format="INSTAGRAM_REEL")
    pid = insert_pair(c, "yt_1", "ig_1", decision="confirmed",
                      provenance="seed_ticket_lineage", decided_by="seed", score=None)
    c.commit()
    r = client.post("/api/moment-pairs/decide",
                    json={"pair_id": pid, "decision": "rejected"})
    assert r.status_code == 409, (
        f"a seeded pair was re-decided (HTTP {r.status_code}) — measured truth "
        "(ticket lineage / transcript) is not re-adjudicated by hand")
    row = db.get_connection().execute(
        "SELECT decision FROM moment_pairs WHERE pair_id=?", (pid,)).fetchone()
    assert row[0] == "confirmed", "the seed's decision must be untouched"
    print("  ok: seeded truth is protected (409), decision untouched")


def test_decide_validation():
    reset_db()
    r = client.post("/api/moment-pairs/decide", json={"pair_id": 999, "decision": "confirmed"})
    assert r.status_code == 404
    c = db.get_connection()
    add_post(c, "yt_1")
    add_post(c, "yt_2")
    pid = insert_pair(c, "yt_1", "yt_2")
    c.commit()
    r = client.post("/api/moment-pairs/decide", json={"pair_id": pid, "decision": "maybe"})
    assert r.status_code == 422
    print("  ok: unknown pair 404; unknown decision 422")


# ------------------------------------------------------------- 3. manual pairs

def test_manual_pair_first_class():
    reset_db()
    c = db.get_connection()
    add_post(c, "youtube:ytvid:aaaaaaaaaaa",
             permalink="https://www.youtube.com/watch?v=aaaaaaaaaaa")
    add_post(c, "instagram:igmed:222", platform="instagram", post_format="INSTAGRAM_REEL",
             permalink="https://www.instagram.com/reel/BBBBBBBBBBB/")
    add_post(c, "x_post", platform="x", post_format="TWEET",
             permalink="https://x.com/founderhq/status/12345")  # not in cohort (platform)
    c.commit()

    # side A unkeyable
    r = client.post("/api/moment-pairs/manual", json={
        "permalink_a": "https://example.com/nonsense",
        "permalink_b": "https://www.instagram.com/reel/BBBBBBBBBBB/"})
    assert r.status_code == 422 and "side A" in r.json()["detail"], (
        "an unkeyable permalink must be refused NAMING the failing side")
    # side B not in cohort
    r = client.post("/api/moment-pairs/manual", json={
        "permalink_a": "https://www.youtube.com/watch?v=aaaaaaaaaaa",
        "permalink_b": "https://www.youtube.com/watch?v=zzzzzzzzzzz"})
    assert r.status_code == 422 and "side B" in r.json()["detail"]
    # same post both sides
    r = client.post("/api/moment-pairs/manual", json={
        "permalink_a": "https://www.youtube.com/watch?v=aaaaaaaaaaa",
        "permalink_b": "https://youtu.be/aaaaaaaaaaa"})
    assert r.status_code == 422 and "same post" in r.json()["detail"]
    # success
    r = client.post("/api/moment-pairs/manual", json={
        "permalink_a": "https://www.youtube.com/watch?v=aaaaaaaaaaa",
        "permalink_b": "https://www.instagram.com/reel/BBBBBBBBBBB/"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["provenance"] == "manual" and body["decision"] == "confirmed"
    # groups immediately
    d = compute()
    assert len(d["moments"]) == 1 and any(
        r.get("moment_provenance") == ["manual"] for r in d["rows"] if r.get("moment_id"))
    # duplicate
    r = client.post("/api/moment-pairs/manual", json={
        "permalink_a": "https://youtu.be/aaaaaaaaaaa",
        "permalink_b": "https://www.instagram.com/reel/BBBBBBBBBBB/"})
    assert r.status_code == 409 and "already exists" in r.json()["detail"]
    print("  ok: manual pairing validates per side, records provenance, groups, dedupes")


# ------------------------------------------------------- 4. telemetry + queue

def test_unresolvable_pair_is_labelled_and_rejectable():
    """A pair whose leg left the cohort must be SHOWN as unresolvable (never
    silently dropped) and must be clearable via reject so it cannot sit in the
    pending count forever (review finding: the UI previously offered no way out)."""
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_1")
    pid = insert_pair(c, "yt_1", "youtube:ytvid:GONE_FROM_DB")
    c.commit()
    q = client.get("/api/moment-pairs/queue").json()
    row = [r for r in q["rows"] if r["pair_id"] == pid][0]
    assert row.get("unresolvable") is True
    assert row["missing_side"] == "youtube:ytvid:GONE_FROM_DB"
    r = client.post("/api/moment-pairs/decide",
                    json={"pair_id": pid, "decision": "rejected"})
    assert r.status_code == 200
    assert client.get("/api/moment-pairs/queue").json()["pending"] == 0
    print("  ok: unresolvable pairs are labelled, never dropped, and rejectable")


def test_stats_expose_accept_rate_by_band():
    reset_db()
    c = db.get_connection()
    for i in range(4):
        add_post(c, f"yt_{i}")
        add_post(c, f"ig_{i}", platform="instagram", post_format="INSTAGRAM_REEL")
    p1 = insert_pair(c, "yt_0", "ig_0", score=1.0)
    p2 = insert_pair(c, "yt_1", "ig_1", score=1.0)
    p3 = insert_pair(c, "yt_2", "ig_2", score=0.93)
    insert_pair(c, "yt_3", "ig_3", score=0.97)
    c.commit()
    client.post("/api/moment-pairs/decide", json={"pair_id": p1, "decision": "confirmed"})
    client.post("/api/moment-pairs/decide", json={"pair_id": p2, "decision": "rejected"})
    client.post("/api/moment-pairs/decide", json={"pair_id": p3, "decision": "unsure"})
    s = client.get("/api/moment-pairs/stats").json()
    assert s["ready"] and s["totals"]["confirmed"] == 1 and s["totals"]["rejected"] == 1
    assert s["by_band"]["exact"]["accept_rate"] == 0.5, (
        f"exact band saw 1 confirm + 1 reject -> accept rate 0.5, got {s['by_band']['exact']}")
    assert s["by_band"]["0.90-0.95"]["unsure"] == 1
    assert s["by_band"]["0.95-1.00"]["pending"] == 1
    print("  ok: stats surface accept-rate per score band (the calibration loop)")


def test_queue_paged_and_strongest_first():
    reset_db()
    c = db.get_connection()
    for i in range(5):
        add_post(c, f"yt_{i}")
        add_post(c, f"ig_{i}", platform="instagram", post_format="INSTAGRAM_REEL")
        insert_pair(c, f"yt_{i}", f"ig_{i}", score=0.90 + i * 0.02)
    c.commit()
    q = client.get("/api/moment-pairs/queue?limit=2").json()
    assert q["pending"] == 5 and len(q["rows"]) == 2
    scores = [r["score"] for r in q["rows"]]
    assert scores == sorted(scores, reverse=True), "queue must be strongest-first"
    q2 = client.get("/api/moment-pairs/queue?limit=2&offset=2").json()
    assert len(q2["rows"]) == 2 and q2["rows"][0]["score"] <= scores[-1]
    # CURSOR paging must be disjoint AND skip-proof: decide a page-1 row (the
    # pending set shrinks), then page with after_id — the row that slid up must
    # still be served. Offset paging provably skips here (caught in review).
    ids1 = [r["pair_id"] for r in q["rows"]]
    client.post("/api/moment-pairs/decide",
                json={"pair_id": ids1[0], "decision": "rejected"})
    q3 = client.get(f"/api/moment-pairs/queue?limit=2&after_id={ids1[-1]}").json()
    ids3 = [r["pair_id"] for r in q3["rows"]]
    assert not (set(ids1) & set(ids3)), "cursor page overlapped page 1"
    all_pending = [r["pair_id"] for r in
                   client.get("/api/moment-pairs/queue?limit=200").json()["rows"]]
    expect_next = [i for i in all_pending if i not in ids1][:2]
    assert ids3 == expect_next, (
        f"cursor page skipped or reordered: got {ids3}, the stable order says "
        f"{expect_next} — a decide between pages must never hide a pending row")
    side = q["rows"][0]["a"]
    assert set(side) == {"post_id", "channel", "published_at", "caption",
                         "permalink", "views", "thumbnail", "duration_s",
                         "embed_url"}
    print("  ok: queue paged, strongest-first, sides carry the evidence fields")


# ----------------------------------------------------------- 5. honesty sweep

def test_not_posted_never_appears_and_no_editor_terms():
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_1")
    add_post(c, "ig_1", platform="instagram", post_format="INSTAGRAM_REEL")
    insert_pair(c, "yt_1", "ig_1", decision="confirmed", decided_by="t")
    c.commit()
    blobs = [
        repr(compute()).lower(),
        client.get("/api/moment-pairs/queue").text.lower(),
        client.get("/api/moment-pairs/stats").text.lower(),
    ]
    for blob in blobs:
        assert "not posted" not in blob and "not_posted" not in blob, (
            "the forbidden absence claim appeared — recall is measured at 0/13; "
            "'not posted' tells an editor to duplicate existing work")
        assert "editor" not in blob, "editor attribution term in a pairing payload"
    print("  ok: no 'not posted', no editor terms, on either surface")


# ----------------------------------------------- 6. inline playback (Part 2)

def test_embed_urls_per_channel():
    """The recon matrix, pinned: YT/TikTok/FB are iframe-embeddable with no
    credentials (verified live 2026-07-30: HTTP 200, no frame-blocking headers);
    Instagram's anonymous /embed route is DEAD (404 + X-Frame-Options: deny) so
    its embed_url must be null (playback goes via the media endpoint); LinkedIn
    frame-blocks and has no route at all."""
    reset_db()
    c = db.get_connection()
    add_post(c, "youtube:ytvid:emb00000001", native="dFakeFak051",
             permalink="https://www.youtube.com/watch?v=dFakeFak051")
    add_post(c, "tiktok:vid:700001", platform="tiktok", post_format="TIKTOK_VIDEO",
             native="7000000000000000001",
             permalink="https://www.tiktok.com/@founderhq/video/7000000000000000001")
    add_post(c, "facebook:vid:900001", platform="facebook", post_format="FACEBOOK_VIDEO",
             native="900001",
             permalink="https://www.facebook.com/founderhq/videos/900001/")
    add_post(c, "instagram:igmed:800001", platform="instagram",
             post_format="INSTAGRAM_REEL", native="800001",
             permalink="https://www.instagram.com/reel/CabcdEFGhij/")
    add_post(c, "linkedin:ugc:600001", platform="linkedin",
             post_format="LINKEDIN_PERSONAL_POST", native="600001", category="VIDEO",
             permalink="https://www.linkedin.com/feed/update/urn:li:ugcPost:600001/")
    insert_pair(c, "youtube:ytvid:emb00000001", "tiktok:vid:700001")
    insert_pair(c, "facebook:vid:900001", "instagram:igmed:800001")
    insert_pair(c, "youtube:ytvid:emb00000001", "linkedin:ugc:600001", score=0.9)
    c.commit()
    rows = client.get("/api/moment-pairs/queue?limit=10").json()["rows"]
    assert not any(r.get("unresolvable") for r in rows), (
        "fixture broke: a side fell out of the cohort")
    by_ch = {}
    for r in rows:
        for side in (r["a"], r["b"]):
            by_ch[side["channel"]] = side
    assert by_ch["youtube"]["embed_url"] == \
        "https://www.youtube-nocookie.com/embed/dFakeFak051"
    assert by_ch["tiktok"]["embed_url"] == \
        "https://www.tiktok.com/player/v1/7000000000000000001?controls=1", (
        "TikTok must use the BARE player (player/v1), not the embed/v2 widget "
        "that bleeds Watch-now/handle/caption chrome into the card")
    fb = by_ch["facebook"]["embed_url"]
    assert fb.startswith("https://www.facebook.com/plugins/video.php?show_text=false&href=")
    assert "https%3A%2F%2Fwww.facebook.com%2Ffounderhq%2Fvideos%2F900001%2F" in fb, (
        "the FB permalink must ride the plugin URL percent-encoded, or the "
        "plugin resolves the wrong target")
    assert by_ch["instagram"]["embed_url"] is None, (
        "IG anonymous embeds are dead (404 + XFO deny) — a non-null embed_url "
        "would render a guaranteed-broken iframe")
    assert by_ch["linkedin"]["embed_url"] is None
    print("  ok: embed URLs per channel match the live recon matrix")


def test_media_endpoint_honest_degrade():
    """/api/moment-pairs/media/<id> is THE per-channel media resolution (queue
    previews and card thumbnails both read it — no second path). Typed results
    per channel; without META_SYSTEM_USER_TOKEN (every non-production
    environment) the Instagram route must SAY it cannot play, never pretend or
    500; LinkedIn is a labelled no-route, never an error; unknown posts 404."""
    reset_db()
    c = db.get_connection()
    add_post(c, "instagram:igmed:800002", platform="instagram",
             post_format="INSTAGRAM_REEL", native="800002",
             permalink="https://www.instagram.com/reel/CmediaTESTa/")
    add_post(c, "youtube:ytvid:emb00000002", native="emb00000002")
    add_post(c, "facebook:vid:900002", platform="facebook",
             post_format="FACEBOOK_VIDEO", native="900002",
             permalink="https://www.facebook.com/founderhq/videos/900002/")
    add_post(c, "tiktok:vid:700009", platform="tiktok", post_format="TIKTOK_VIDEO",
             native="7000000000000000009",
             permalink="https://www.tiktok.com/@founderhq/video/7000000000000000009")
    add_post(c, "linkedin:ugc:600002", platform="linkedin",
             post_format="LINKEDIN_PERSONAL_POST", native="600002", category="VIDEO",
             permalink="https://www.linkedin.com/feed/update/urn:li:ugcPost:600002/")
    c.commit()
    assert "META_SYSTEM_USER_TOKEN" not in os.environ, (
        "test env must not carry the production token")
    real_probe = sc._probe_liveness
    sc._probe_liveness = lambda *a, **k: "live"      # no network in tests
    try:
        r = client.get("/api/moment-pairs/media/instagram:igmed:800002")
    finally:
        sc._probe_liveness = real_probe
    assert r.status_code == 200 and r.json()["available"] is False
    assert r.json()["reason"] == "no_token"
    sc._probe_liveness = lambda *a, **k: "live"      # restored in finally below
    yt = client.get("/api/moment-pairs/media/youtube:ytvid:emb00000002").json()
    assert yt == {"available": True, "kind": "embed",
                  "url": "https://www.youtube-nocookie.com/embed/emb00000002",
                  "thumbnail": "https://i.ytimg.com/vi/emb00000002/hqdefault.jpg"}, (
        "YouTube must resolve to the PLAYABLE embed (cards play in-platform) "
        f"with the still riding along — got {yt}")
    fb = client.get("/api/moment-pairs/media/facebook:vid:900002").json()
    assert fb["available"] and fb["kind"] == "embed"
    assert fb["url"].startswith(
        "https://www.facebook.com/plugins/video.php?show_text=false&href="), fb
    tt = client.get("/api/moment-pairs/media/tiktok:vid:700009").json()
    assert tt == {"available": True, "kind": "embed",
                  "url": "https://www.tiktok.com/player/v1/7000000000000000009?controls=1"}, tt
    try:
        li = client.get("/api/moment-pairs/media/linkedin:ugc:600002").json()
        assert li["available"] is False and li["reason"] == "no_route"
        assert "open the post" in li["note"], (
            "the LinkedIn no-route state must point somewhere, not dead-end")
        r3 = client.get("/api/moment-pairs/media/instagram:igmed:nope")
        assert r3.status_code == 404
    finally:
        sc._probe_liveness = real_probe
    print("  ok: media endpoint resolves per channel and degrades honestly")


def test_media_player_slot_liveness_gate():
    """Item 4 (2026-07-31): posts with REAL views get deleted too — the player
    slot must not mount a dead embed. Definitive removed/unavailable suppress
    the player with an explicit state; 'unknown' (probe trouble) MOUNTS the
    embed — probe trouble must never blank a live player. The card's numbers
    and rank are untouched either way (the gate lives only in media())."""
    reset_db()
    c = db.get_connection()
    add_post(c, "youtube:ytvid:dpwkcibz2614", views=1192, native="dpwkcibz2614",
             permalink="https://www.youtube.com/watch?v=dpwkcibz2614")
    add_post(c, "youtube:ytvid:lebqwhdf4023", views=102, native="lebqwhdf4023",
             permalink="https://www.youtube.com/watch?v=lebqwhdf4023")
    c.commit()
    real_probe = sc._probe_liveness
    try:
        sc._probe_liveness = lambda *a, **k: "removed"
        dead = client.get("/api/moment-pairs/media/youtube:ytvid:dpwkcibz2614").json()
        assert dead["available"] is False and dead["reason"] == "removed", dead
        assert "views were real" in dead["note"], (
            "the state must not disown the measured views")
        # cached now; a later 'live' probe result must not resurrect it within TTL
        sc._probe_liveness = lambda *a, **k: "live"
        again = client.get("/api/moment-pairs/media/youtube:ytvid:dpwkcibz2614").json()
        assert again["available"] is False and again["reason"] == "removed"
        # failure-safety: unknown mounts the embed
        sc._probe_liveness = lambda *a, **k: "unknown"
        live = client.get("/api/moment-pairs/media/youtube:ytvid:lebqwhdf4023").json()
        assert live["available"] is True and live["kind"] == "embed", (
            "probe trouble blanked a live player — the gate must fail open")
        # the card row itself is untouched: still ranked with its real views
        d = compute()
        row = next(r for r in d["rows"] if r["post_id"] == "youtube:ytvid:dpwkcibz2614")
        assert row["views"] == 1192 and row["pct_of_target"] > 0
    finally:
        sc._probe_liveness = real_probe
    print("  ok: dead embeds suppressed; unknown fails open; rank untouched")


def test_tiktok_media_carries_fallback_thumbnail():
    """Akamai-denial slice (2026-07-31): the TikTok media result carries the
    keyless oEmbed thumbnail so the UI can swap a denied player for a real
    still. Cached in media_thumbs; oEmbed failure is FAIL-SAFE — the embed
    still returns, just without a still. Stubbed requests; no network."""
    reset_db()
    c = db.get_connection()
    add_post(c, "tiktok:vid:700333", platform="tiktok", post_format="TIKTOK_VIDEO",
             native="7000000000000000333",
             permalink="https://www.tiktok.com/@founderhq/video/7000000000000000333")
    add_post(c, "tiktok:vid:724935", platform="tiktok", post_format="TIKTOK_VIDEO",
             native="7000000000000000334",
             permalink="https://www.tiktok.com/@founderhq/video/7000000000000000334")
    c.commit()

    class _Resp:
        def __init__(self, code, data): self.status_code, self._d = code, data
        def json(self): return self._d

    class _Stub:
        RequestException = Exception
        def __init__(self, resp): self._r = resp
        def get(self, *a, **k):
            if isinstance(self._r, Exception):
                raise self._r
            return self._r

    real_req = sys.modules.get("requests")
    real_probe = sc._probe_liveness
    sc._probe_liveness = lambda *a, **k: "live"
    try:
        sys.modules["requests"] = _Stub(_Resp(200, {"thumbnail_url": "https://p16.tiktokcdn.com/t.jpg"}))
        r = client.get("/api/moment-pairs/media/tiktok:vid:700333").json()
        assert r["available"] and r["kind"] == "embed"
        assert r["thumbnail"] == "https://p16.tiktokcdn.com/t.jpg", r
        # cached: a later failing oEmbed must not lose the stored still
        sys.modules["requests"] = _Stub(RuntimeError("network down"))
        r2 = client.get("/api/moment-pairs/media/tiktok:vid:700333").json()
        assert r2.get("thumbnail") == "https://p16.tiktokcdn.com/t.jpg", (
            "the cached thumbnail must survive an oEmbed outage")
        # fail-safe: oEmbed down on a NEVER-cached post -> embed still returns
        r3 = client.get("/api/moment-pairs/media/tiktok:vid:724935").json()
        assert r3["available"] and r3["kind"] == "embed", (
            "an oEmbed failure must never suppress the player")
        assert "thumbnail" not in r3
    finally:
        sc._probe_liveness = real_probe
        if real_req is not None:
            sys.modules["requests"] = real_req
    print("  ok: TikTok media carries a cached fallback still, fail-safe")


def test_ig_graph_code_100_is_removed_content():
    """Item 6's production half: Graph error code 100 means the OBJECT is gone
    — deleted content, not request trouble. Must classify as 'removed' (its
    well-formed permalink lands on instagram.com), while other errors stay
    'graph_error' (request trouble, no content claim)."""
    reset_db()
    c = db.get_connection()
    add_post(c, "instagram:igmed:800077", platform="instagram",
             post_format="INSTAGRAM_REEL", native="800077",
             permalink="https://www.instagram.com/reel/Cgone000001/")
    c.commit()

    class _Resp:
        def __init__(self, ok, data): self.ok, self._d = ok, data
        def json(self): return self._d

    class _Stub:
        RequestException = Exception
        def __init__(self, resp): self._r = resp
        def get(self, *a, **k): return self._r

    real = sys.modules.get("requests")
    os.environ["META_SYSTEM_USER_TOKEN"] = "test-token-never-real"
    try:
        sys.modules["requests"] = _Stub(_Resp(False, {"error": {
            "code": 100, "message": "Object with ID does not exist"}}))
        r = client.get("/api/moment-pairs/media/instagram:igmed:800077").json()
        assert r["available"] is False and r["reason"] == "unavailable", r
        assert "deleted" in r["note"] and "permission" in r["note"], (
            "error 100 covers deleted AND permission-missing — the note must "
            "state both, never declare death on a permissions regression")
        assert "instagram.com" in r["note"], (
            "the state must explain the homepage landing")
        sys.modules["requests"] = _Stub(_Resp(False, {"error": {
            "code": 190, "message": "Error validating access token"}}))
        r2 = client.get("/api/moment-pairs/media/instagram:igmed:800077").json()
        assert r2["reason"] == "graph_error", (
            "token trouble must never be reported as removed content")
    finally:
        del os.environ["META_SYSTEM_USER_TOKEN"]
        if real is not None:
            sys.modules["requests"] = real
    print("  ok: Graph code 100 = removed content; other errors stay request-level")


def test_media_endpoint_discriminates_graph_errors_from_withheld():
    """A refused REQUEST (expired token, permissions) must never be reported as
    a property of the CONTENT. Review caught the first cut folding every non-2xx
    Graph response into 'withheld — typical for copyrighted audio': a dead token
    would have claimed every IG video was copyright-withheld. Pins the split:
    non-ok / error body -> graph_error; 200 without media_url -> withheld."""
    reset_db()
    c = db.get_connection()
    add_post(c, "instagram:igmed:800003", platform="instagram",
             post_format="INSTAGRAM_REEL", native="800003",
             permalink="https://www.instagram.com/reel/CmediaTESTb/")
    c.commit()

    class _Resp:
        def __init__(self, ok, data):
            self.ok = ok
            self._data = data
        def json(self):
            return self._data

    class _StubRequests:
        RequestException = Exception
        def __init__(self, resp):
            self._resp = resp
        def get(self, *a, **k):
            return self._resp

    import web.moment_pairs  # noqa: F401 — ensure module import path is live
    real = sys.modules.get("requests")
    os.environ["META_SYSTEM_USER_TOKEN"] = "test-token-never-real"
    try:
        # expired-token shape: 401 with an error body
        sys.modules["requests"] = _StubRequests(_Resp(False, {
            "error": {"message": "Error validating access token: expired"}}))
        r = client.get("/api/moment-pairs/media/instagram:igmed:800003")
        assert r.json()["available"] is False and r.json()["reason"] == "graph_error", r.text
        assert "withheld" not in r.text.lower(), (
            "a refused request must never be described as withheld content")
        assert "test-token-never-real" not in r.text, "token leaked into the payload"
        # 200 with an error body (Graph does this for some batch shapes)
        sys.modules["requests"] = _StubRequests(_Resp(True, {
            "error": {"message": "Unsupported get request"}}))
        assert client.get("/api/moment-pairs/media/instagram:igmed:800003"
                          ).json()["reason"] == "graph_error"
        # genuine content case: ok response, no media_url -> withheld
        sys.modules["requests"] = _StubRequests(_Resp(True, {
            "media_type": "VIDEO", "thumbnail_url": "https://x.example/t.jpg"}))
        assert client.get("/api/moment-pairs/media/instagram:igmed:800003"
                          ).json()["reason"] == "withheld"
        # success case: media_url AND thumbnail must both ride through — the
        # card previews render the STILL (thumbnail); dropping it would leave
        # every production IG card blank while claiming available:true.
        sys.modules["requests"] = _StubRequests(_Resp(True, {
            "media_type": "VIDEO", "media_url": "https://cdn.example/v.mp4",
            "thumbnail_url": "https://cdn.example/t.jpg"}))
        good = client.get("/api/moment-pairs/media/instagram:igmed:800003").json()
        assert good["available"] is True and good["kind"] == "video"
        assert good["video_url"] == "https://cdn.example/v.mp4"
        assert good["thumbnail"] == "https://cdn.example/t.jpg", (
            "thumbnail_url must pass through for the card still")
    finally:
        del os.environ["META_SYSTEM_USER_TOKEN"]
        if real is not None:
            sys.modules["requests"] = real
        else:
            sys.modules.pop("requests", None)
    print("  ok: graph refusals are graph_error, never 'withheld'")


# ------------------------------------------------- 7. the moment band (Part 3)

def band():
    return compute()["moment_band"]


def test_band_is_full_spine_and_non_decaying():
    """A confirmed moment whose legs are OUTSIDE the 90-day window (or over
    target) must still be in the band with every leg present — window and
    recency are per-leg context flags here, never exclusions. This is the fix
    for the measured failure mode: seed moments age out of the flat list within
    weeks (Part 1 diagnosis)."""
    reset_db()
    c = db.get_connection()
    # one leg out the back of the window, one leg over target: NO flat-list row
    add_post(c, "youtube:ytvid:band0000001", published_at="2026-01-05T00:00:00Z",
             views=10, permalink="https://www.youtube.com/watch?v=band0000001")
    add_post(c, "instagram:igmed:810001", platform="instagram",
             post_format="INSTAGRAM_REEL", views=2_000_000,
             permalink="https://www.instagram.com/reel/Cband000001/")
    insert_pair(c, "youtube:ytvid:band0000001", "instagram:igmed:810001",
                decision="confirmed", decided_by="t")
    c.commit()
    d = compute()
    assert not any(r.get("moment_id") for r in d["rows"]), (
        "neither leg qualifies for the flat list — precondition broken")
    assert len(d["moment_band"]) == 1, (
        "the moment vanished from the band: the band exists precisely so "
        "confirmed moments outlive the flat list's window")
    m = d["moment_band"][0]
    legs = [leg for chrow in m["channels"] for leg in chrow["legs"]]
    assert len(legs) == 2 and m["members_total"] == 2
    yt = next(leg for chrow in m["channels"] if chrow["channel"] == "youtube"
              for leg in chrow["legs"])
    ig = next(leg for chrow in m["channels"] if chrow["channel"] == "instagram"
              for leg in chrow["legs"])
    assert yt["out_of_window"] is True and yt["status"] == "under"
    assert ig["status"] == "cleared" and ig["out_of_window"] is False
    assert yt["chance"] == 1 and ig["chance"] == 2, "publish order defines chance"
    print("  ok: band keeps whole moments the flat list can no longer show")


def test_band_absent_channel_labels_and_off_list():
    """Absent channels: 'not_confirmed' where the matcher could have found a
    pair no human confirmed; LinkedIn is 'cant_check' (unkeyable, 0/256) —
    absence there is not evidence. TikTok SHIPPED 2026-07-30: a TikTok-only
    confirmed moment is now a first-class band moment (previously counted in
    moment_band_off_list while the channel was held out), and off_list is 0
    when every confirmed moment has an enabled lane."""
    reset_db()
    c = db.get_connection()
    add_post(c, "youtube:ytvid:band0000002", views=10,
             permalink="https://www.youtube.com/watch?v=band0000002")
    add_post(c, "instagram:igmed:826116", platform="instagram",
             post_format="INSTAGRAM_REEL", views=20,
             permalink="https://www.instagram.com/reel/Cband000002/")
    insert_pair(c, "youtube:ytvid:band0000002", "instagram:igmed:826116",
                decision="confirmed", decided_by="t")
    add_post(c, "tiktok:vid:700002", platform="tiktok", post_format="TIKTOK_VIDEO",
             views=10, permalink="https://www.tiktok.com/@founderhq/video/7002")
    add_post(c, "tiktok:vid:700003", platform="tiktok", post_format="TIKTOK_VIDEO",
             views=20, permalink="https://www.tiktok.com/@founderhq/video/7003")
    insert_pair(c, "tiktok:vid:700002", "tiktok:vid:700003",
                decision="confirmed", decided_by="t", provenance="seed_transcript_confirmed")
    c.commit()
    d = compute()
    assert len(d["moment_band"]) == 2, (
        "the TikTok-only transcript-seed moment must now be a band moment — "
        "shipping TikTok is what makes the 59 visible")
    assert d["moment_band_off_list"] == 0
    yt_ig = next(m for m in d["moment_band"]
                 if {c["channel"] for c in m["channels"]} == {"youtube", "instagram"})
    absent = {a["channel"]: a["reason"] for a in yt_ig["absent_channels"]}
    assert absent == {"facebook": "not_confirmed", "linkedin": "cant_check",
                      "tiktok": "not_confirmed"}, absent
    tt = next(m for m in d["moment_band"]
              if {c["channel"] for c in m["channels"]} == {"tiktok"})
    legs = tt["channels"][0]["legs"]
    assert [x["off_list"] for x in legs] == [False, False], (
        "TikTok legs must no longer carry the off_list flag")
    assert tt["channels"][0]["target"] == 250_000
    assert tt["channels_under_target"] == ["tiktok"], (
        "an under-target TikTok lane must count like any other channel's")
    print("  ok: TikTok-only moments are band moments; absent labels honest")


def test_band_ratio_to_prior_same_channel_only():
    """ratio_to_prior compares a leg to the PRIOR LEG ON THE SAME CHANNEL only.
    A cross-channel raw-views ratio is dominated by platform base rates (a 1M-
    target IG post vs a 90k-target YT post) — pct_of_target is the cross-channel
    comparison. Also: a leg with views=None gets status no_views, and it neither
    receives a ratio nor becomes the 'prior' for the next leg."""
    reset_db()
    c = db.get_connection()
    add_post(c, "youtube:ytvid:band0000003", views=1000,
             published_at="2026-05-01T00:00:00Z",
             permalink="https://www.youtube.com/watch?v=band0000003")
    add_post(c, "instagram:igmed:895722", platform="instagram",
             post_format="INSTAGRAM_REEL", views=50_000,
             published_at="2026-05-10T00:00:00Z",
             permalink="https://www.instagram.com/reel/Cband000003/")
    add_post(c, "youtube:ytvid:band0000004", views=250,
             published_at="2026-06-01T00:00:00Z",
             permalink="https://www.youtube.com/watch?v=band0000004")
    add_post(c, "youtube:ytvid:band0000005", views=None,
             published_at="2026-06-10T00:00:00Z",
             permalink="https://www.youtube.com/watch?v=band0000005")
    insert_pair(c, "youtube:ytvid:band0000003", "instagram:igmed:895722",
                decision="confirmed", decided_by="t")
    insert_pair(c, "instagram:igmed:895722", "youtube:ytvid:band0000004",
                decision="confirmed", decided_by="t")
    insert_pair(c, "youtube:ytvid:band0000004", "youtube:ytvid:band0000005",
                decision="confirmed", decided_by="t")
    add_post(c, "youtube:ytvid:band0000010", views=500,
             published_at="2026-06-20T00:00:00Z",
             permalink="https://www.youtube.com/watch?v=band0000010")
    insert_pair(c, "youtube:ytvid:band0000005", "youtube:ytvid:band0000010",
                decision="confirmed", decided_by="t")
    c.commit()
    m = band()[0]
    ytrow = next(chrow for chrow in m["channels"] if chrow["channel"] == "youtube")
    l1, l2, l3, l4 = ytrow["legs"]
    assert l1["ratio_to_prior"] is None, "first leg on a channel has no prior"
    assert l2["ratio_to_prior"] == 0.25, (
        "second YT leg must compare to the FIRST YT leg (250/1000), not to the "
        "cross-channel IG leg published between them")
    assert l3["status"] == "no_views" and l3["views"] is None
    assert l3["ratio_to_prior"] is None, "no views figure -> no ratio, never 0"
    assert l4["ratio_to_prior"] == 2.0, (
        "the leg after a no-views leg must compare to the last REAL figure "
        "(500/250) — a None prior must neither poison nor zero the ratio")
    igrow = next(chrow for chrow in m["channels"] if chrow["channel"] == "instagram")
    assert igrow["legs"][0]["ratio_to_prior"] is None
    assert m["repeat_on_a_channel"] is True
    assert m["chances_used"] == 5 and [x["chance"] for x in ytrow["legs"]] == [1, 3, 4, 5]
    print("  ok: ratio-to-prior is same-channel; NULL views stay NULL-honest")


def test_band_channel_filter_and_worst_pct():
    """channel= filters the band to moments WITH a leg on that channel but keeps
    ALL their legs (the moment is the unit — hiding legs would misstate the
    story). worst_pct_of_target is the min latest-leg pct across enabled
    channels — the 'furthest from target' sort key."""
    reset_db()
    c = db.get_connection()
    add_post(c, "youtube:ytvid:band0000006", views=9_000,   # 10% of 90k
             permalink="https://www.youtube.com/watch?v=band0000006")
    add_post(c, "instagram:igmed:800826", platform="instagram",
             post_format="INSTAGRAM_REEL", views=10_000,    # 1% of 1M
             permalink="https://www.instagram.com/reel/Cband000006/")
    insert_pair(c, "youtube:ytvid:band0000006", "instagram:igmed:800826",
                decision="confirmed", decided_by="t")
    add_post(c, "facebook:vid:900006", platform="facebook",
             post_format="FACEBOOK_VIDEO", views=10,
             permalink="https://www.facebook.com/founderhq/videos/900006/")
    add_post(c, "linkedin:ugc:600006", platform="linkedin",
             post_format="LINKEDIN_PERSONAL_POST", views=20, category="VIDEO",
             permalink="https://www.linkedin.com/feed/update/urn:li:ugcPost:600006/")
    insert_pair(c, "facebook:vid:900006", "linkedin:ugc:600006",
                decision="confirmed", decided_by="t")
    c.commit()
    conn = db.get_connection()
    conn.create_function("post_key", 1, api.post_key, deterministic=True)
    full = sc.compute(conn, AS_OF)
    assert len(full["moment_band"]) == 2
    yt_only = sc.compute(conn, AS_OF, "youtube")
    assert len(yt_only["moment_band"]) == 1
    m = yt_only["moment_band"][0]
    assert {chrow["channel"] for chrow in m["channels"]} == {"youtube", "instagram"}, (
        "the filter must keep the whole moment, not amputate the IG leg")
    assert m["worst_pct_of_target"] == 1.0, (
        "worst pct is the MIN across channels: IG at 1%, not YT at 10%")
    assert m["channels_under_target"] == ["youtube", "instagram"]
    print("  ok: channel filter keeps whole moments; worst-pct is the min")


def test_band_null_published_at_member_is_unresolved_not_a_500():
    """posts.published_at is nullable and the pair cohort doesn't filter it: a
    confirmed member with no publish date cannot sit in a chance chain, so it
    must count as unresolved (stated on the card) — found in review as a latent
    endpoint-wide TypeError."""
    reset_db()
    c = db.get_connection()
    add_post(c, "youtube:ytvid:band0000007", views=10,
             permalink="https://www.youtube.com/watch?v=band0000007")
    add_post(c, "instagram:igmed:819958", platform="instagram",
             post_format="INSTAGRAM_REEL", views=20,
             permalink="https://www.instagram.com/reel/Cband000007/")
    c.execute("UPDATE posts SET published_at = NULL WHERE post_id = ?",
              ("instagram:igmed:819958",))
    insert_pair(c, "youtube:ytvid:band0000007", "instagram:igmed:819958",
                decision="confirmed", decided_by="t")
    c.commit()
    d = compute()   # must not raise
    assert len(d["moment_band"]) == 1
    m = d["moment_band"][0]
    assert m["members_unresolved"] == 1 and m["members_total"] == 2
    assert [chrow["channel"] for chrow in m["channels"]] == ["youtube"]
    print("  ok: NULL-published members are unresolved, never a crash")


def test_band_leg_with_recorded_zero_is_excluded_state():
    """Fault-1's exclusion must hold INSIDE moments too (review-caught hole):
    a confirmed member with a recorded 0 must not rank as 'under 0%', must not
    count in channels_under_target, must not set worst_pct_of_target (which
    also keeps it from being the card's playback lane), and must not become
    the ratio prior for the next chance."""
    reset_db()
    c = db.get_connection()
    # The live 500-view leg comes FIRST; the recorded-0 tombstone is the
    # lane's LATEST leg — the dangerous ordering: it must not define the
    # lane's standing, be the ratio target, or count the lane as under.
    add_post(c, "youtube:ytvid:zero0000002", views=500,
             published_at="2026-05-02T00:00:00Z",
             permalink="https://www.youtube.com/watch?v=zero0000002")
    add_post(c, "youtube:ytvid:zero0000001", views=0,
             published_at="2026-06-02T00:00:00Z",
             permalink="https://www.youtube.com/watch?v=zero0000001")
    add_post(c, "instagram:igmed:zed001", platform="instagram",
             post_format="INSTAGRAM_REEL", views=4000,
             published_at="2026-05-20T00:00:00Z",
             permalink="https://www.instagram.com/reel/Czed0000001/")
    insert_pair(c, "youtube:ytvid:zero0000001", "instagram:igmed:zed001",
                decision="confirmed", decided_by="t")
    insert_pair(c, "instagram:igmed:zed001", "youtube:ytvid:zero0000002",
                decision="confirmed", decided_by="t")
    c.commit()
    real_probe = sc._probe_liveness
    sc._probe_liveness = lambda *a, **k: "removed"
    try:
        d = compute()
    finally:
        sc._probe_liveness = real_probe
    m = d["moment_band"][0]
    yt = next(ch for ch in m["channels"] if ch["channel"] == "youtube")
    live_leg, zero_leg = yt["legs"]
    assert live_leg["status"] == "under" and zero_leg["status"] == "zero_excluded", (
        "a recorded-0 band leg ranked as a performance — the tombstone would "
        "lead the card sort and mount as the player")
    assert zero_leg["pct_of_target"] is None, "0% of target implies a performance"
    assert zero_leg["ratio_to_prior"] is None, (
        "a 0-vs-prior ratio is not a comparison — the retry has no figure")
    assert m["channels_under_target"] == ["instagram"], (
        "a tombstone LATEST leg must not define the lane's standing as under")
    assert m["worst_pct_of_target"] == 0.4, (
        "worst pct must come from the real IG figure (4,000/1M = 0.4%) — the "
        "yt lane's latest leg has no pct and must be skipped, not treated as 0")
    print("  ok: recorded-0 band legs are the excluded state, never ranked")


def test_band_recent_confirmation_cue_excludes_seeds():
    """Item 12a (2026-07-31): last_confirmed_at is the latest HUMAN queue
    confirmation. Seed loads are excluded — their decided_at is the backfill
    run time, and bulk seeding would otherwise flood every card with a
    'grouped yesterday' cue for a week."""
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_cue1", views=1, published_at="2026-05-01T00:00:00Z")
    add_post(c, "ig_cue1", platform="instagram", post_format="INSTAGRAM_REEL",
             views=2, published_at="2026-05-03T00:00:00Z",
             permalink="https://www.instagram.com/reel/Ccue0000001/")
    insert_pair(c, "yt_cue1", "ig_cue1", decision="confirmed", decided_by="ops@x.com")
    add_post(c, "yt_cue2", views=1, published_at="2026-05-05T00:00:00Z")
    add_post(c, "ig_cue2", platform="instagram", post_format="INSTAGRAM_REEL",
             views=2, published_at="2026-05-07T00:00:00Z",
             permalink="https://www.instagram.com/reel/Ccue0000002/")
    insert_pair(c, "yt_cue2", "ig_cue2", decision="confirmed", decided_by="seed",
                provenance="seed_ticket_lineage")
    c.commit()
    band = compute()["moment_band"]
    human = next(m for m in band if any(
        c2["channel"] == "youtube" and c2["legs"][0]["post_id"] == "yt_cue1"
        for c2 in m["channels"]))
    seeded = next(m for m in band if any(
        c2["channel"] == "youtube" and c2["legs"][0]["post_id"] == "yt_cue2"
        for c2 in m["channels"]))
    assert human["last_confirmed_at"] == "2026-07-28T00:00:00Z", (
        "a human queue confirmation must stamp the moment's recency cue")
    assert seeded["last_confirmed_at"] is None, (
        "a seed load must NOT stamp the cue — bulk seeding would flood it")
    print("  ok: recency cue = human confirmations only; seeds stay quiet")


def test_rows_carry_the_sprout_title():
    """Item 11 (2026-07-31): rows carry the post's own Sprout caption so the
    text search has something to match on singles. Additive — counts and
    views untouched (the allowlist pin in test_second_chances covers shape)."""
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_titled", views=5, caption="a very searchable caption indeed")
    c.commit()
    row = next(r for r in compute()["rows"] if r["post_id"] == "yt_titled")
    assert row["title"] == "a very searchable caption indeed", (
        "the Sprout caption must ride the row for the search")
    print("  ok: rows carry the Sprout caption for search")


def test_instagram_trials_judged_on_the_trial_bar():
    """Operator decision 2026-07-31 (option i): IG posts the deck's
    cadence-surplus definition classifies as trials are judged against the
    100K trial bar, chipped ('trial': True), and a trial clearing 100K leaves
    the under-target list as cleared. Synthetic burst day: 3 reels on one ET
    day, no tickets -> top-views is the curated slot, the other two are
    trials. Verifies the deck machinery is actually consulted (not a
    reimplementation)."""
    reset_db()
    c = db.get_connection()
    day = "2026-06-10T15:00:00Z"
    add_post(c, "instagram:igmed:trial_top", platform="instagram",
             post_format="INSTAGRAM_REEL", views=900_000, published_at=day,
             permalink="https://www.instagram.com/reel/Ckgpttapu51/")
    # The 40K reel is TICKETED (a ClickUp row shares its post_key): it is the
    # day's CURATED slot even though it is nowhere near top-views — the
    # Supergirl-incident rule. A naive "top-views is curated" reimplementation
    # crowns the 900K reel instead and fails below (review-caught: the
    # original fixture couldn't tell the deck machinery from a naive copy).
    c.execute("INSERT INTO content(content_id, origin) VALUES('cu:trial_t', 'clickup')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, source, permalink) "
              "VALUES('clickup:trial_t', 'cu:trial_t', 'instagram', 'clickup', "
              "'https://www.instagram.com/reel/Czxllchd373/')")
    add_post(c, "instagram:igmed:trial_hi", platform="instagram",
             post_format="INSTAGRAM_REEL", views=400_000,
             published_at="2026-06-10T16:00:00Z",
             permalink="https://www.instagram.com/reel/Caazipig957/")
    add_post(c, "instagram:igmed:trial_lo", platform="instagram",
             post_format="INSTAGRAM_REEL", views=40_000,
             published_at="2026-06-10T17:00:00Z",
             permalink="https://www.instagram.com/reel/Czxllchd373/")
    c.commit()
    sc._TRIAL_CACHE.clear()   # fixtures change per test; never reuse a window
    d = compute()
    by = {r["post_id"]: r for r in d["rows"]}
    # THE TICKETED 40K reel is the curated slot: NOT a trial, 1M main bar —
    # only the deck's ticket-bridged rule gets this right.
    lo = by["instagram:igmed:trial_lo"]
    assert lo["trial"] is False and lo["target"] == 1_000_000, (
        "the ticketed reel is definitionally curated, never a trial — a "
        "top-views-only reimplementation crowns the wrong reel")
    # the 900K top-views reel IS a trial — and clears the 100K trial bar
    assert "instagram:igmed:trial_top" not in by, (
        "the 900K TRIAL must clear the 100K bar and leave the list")
    # the 400K trial also clears
    assert "instagram:igmed:trial_hi" not in by
    cov = d["coverage"]["instagram"]
    assert cov["trials_classified"] == 2 and cov["trials_cleared"] == 2
    assert cov["at_or_over"] == 2 and cov["under_target"] == 1
    sc._TRIAL_CACHE.clear()
    print("  ok: IG trials judged on the trial bar; ticketed slots exempt")


def test_self_pair_never_renders_twice():
    """A schema-legal self-pair (post_a == post_b) must group NOTHING: without
    the guard it forms a single-member component that _apply_moments skips but
    the band would render — the same post twice on the one list (review-caught,
    2026-07-30). The backfill also refuses to insert one from a seed file."""
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_selfpair", views=1)
    c.execute(
        "INSERT INTO moment_pairs (post_a, post_b, score, signals, provenance, "
        "decision, decided_by, decided_at, created_at) "
        "VALUES ('yt_selfpair','yt_selfpair',1.0,'[]','machine','confirmed','t',"
        "'2026-07-28T00:00:00Z','2026-07-28T00:00:00Z')")
    c.commit()
    d = compute()
    assert d["moment_band"] == [], (
        "a self-pair fabricated a band moment — the post would render twice")
    assert not any(r.get("moment_id") for r in d["rows"])
    assert len([r for r in d["rows"] if r["post_id"] == "yt_selfpair"]) == 1
    print("  ok: self-pairs group nothing and render once")


# ------------------------------------------------------------ 8. backfill

def test_backfill_idempotent_and_capped():
    reset_db()
    c = db.get_connection()
    # two cross-channel exact-caption pairs + one below-floor pair
    cap = "an identical caption used across two channels for this cut!!"
    cap2 = "a second identical caption family for the cap to have to cut!!"
    add_post(c, "yt_a", caption=cap)
    add_post(c, "ig_a", platform="instagram", post_format="INSTAGRAM_REEL", caption=cap)
    add_post(c, "yt_c", caption=cap2)
    add_post(c, "ig_c", platform="instagram", post_format="INSTAGRAM_REEL", caption=cap2)
    add_post(c, "yt_b", caption="completely different words that share nothing at all")
    add_post(c, "ig_b", platform="instagram", post_format="INSTAGRAM_REEL",
             caption="unrelated caption text with its own distinct content here")
    c.commit()
    env = dict(os.environ)
    out1 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "moment_pairs_backfill.py"),
         "--db", os.environ["ATTRIBUTION_DB_PATH"], "--cap", "1"],
        capture_output=True, text=True, env=env).stdout
    assert "machine proposals inserted: 1" in out1, out1
    out2 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "moment_pairs_backfill.py"),
         "--db", os.environ["ATTRIBUTION_DB_PATH"], "--cap", "1"],
        capture_output=True, text=True, env=env).stdout
    assert "machine proposals inserted: 0" in out2, (
        "the backfill must be idempotent — a re-run inserts nothing")
    n = db.get_connection().execute(
        "SELECT COUNT(*) FROM moment_pairs WHERE provenance='machine'").fetchone()[0]
    assert n == 1, (
        "the cap must hold: TWO proposal-capable families existed and --cap 1 "
        "was given, so exactly one machine proposal may exist")
    print("  ok: backfill idempotent, cap respected, seeds skipped safely on foreign DBs")


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    print(f"running {len(tests)} moment-pairs tests\n")
    for t in tests:
        try:
            t()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {t.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {t.__name__}: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 50)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
