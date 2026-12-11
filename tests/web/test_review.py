"""Tests for /api/review/* (web/review.py) — the matcher review queue.

Runs the real matcher over the committed pilot fixtures and asserts the queue
reproduces the ground-truth outcomes; checks the image allowlist and the accept
gating chain (WRITE_ENABLED off -> 403; on -> plan not ready for fixtures -> 422).
Auth runs in the suite's unconfigured-open mode; the admin gate on accept is
covered in test_auth.py. No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_review.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="review_test_")) / "t.db")
os.environ["CLICKUP_API_TOKEN"] = ""
os.environ["CLICKUP_WORKSPACE_ID"] = ""
os.environ.pop("WRITE_ENABLED", None)
os.environ["USAGE_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="usage_iso_")) / "usage.db")  # keep test logins/actions out of var/usage.db

for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT", "REVIEW_FIXTURE_DIR"):
    os.environ.pop(var, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web.api import app  # noqa: E402

db.init_db()  # accept-plan queries content + v_orphan_candidates; empty schema is fine
client = TestClient(app)
GT = json.loads((ROOT / "tests" / "fixtures" / "pilot" / "ground_truth.json").read_text())
# GT["tau"] (12) is the RECORDED pilot's threshold and stays untouched in the
# fixture; the live cascade runs PHASH_TAU (10 since the 2026-06-10 live pilot).
# No fixture distance falls in (10, 12], so every recorded outcome reproduces.
from matcher import PHASH_TAU  # noqa: E402

TAU = PHASH_TAU


def test_queue_reproduces_pilot_outcomes():
    q = client.get("/api/review/queue").json()
    assert q["available"] is True and q["writes_enabled"] is False and q["tau"] == PHASH_TAU, q
    by_id = {c["orphan_id"]: c for c in q["cases"]}
    assert len(by_id) == len(GT["queries"]) == 9
    for g in GT["queries"]:
        c = by_id[g["query"]]
        if g["phash_true"] <= TAU:
            assert c["decision"] == "match" and c["accepted_by"] == "phash", c
            assert c["matched_candidate_id"] == g["true"], c
        else:
            assert c["decision"] == "abstain" and c["abstain_reason"] == "no_confident_layer", c
        assert c["n_proposals"] == len(GT["candidate_field"]), c
    print("  ok: queue = 5 pHash matches + 4 explicit abstains, all tied to ground truth")


def test_case_detail_carries_layer_evidence():
    d = client.get("/api/review/case/S1_igre").json()
    g = next(q for q in GT["queries"] if q["query"] == "S1_igre")
    assert d["decision"] == "match" and d["matched_candidate_id"] == "S1_cover"
    top = d["proposals"][0]
    assert top["candidate_id"] == "S1_cover" and top["is_match"] is True
    ev = top["evidence"]
    assert ev["phash_distance"] == g["phash_true"] == 0, ev
    assert ev["cosine"] is not None and abs(ev["cosine"] - g["emb_true_cos"]) < 1e-3, ev
    assert ev["hook_hit"] is True, ev
    assert top["phash_pass"] is True
    # Agreement renders as corroboration on the card — never a decision tier here.
    assert d["agreement"] == {"emb_top1": "S1_cover", "hook_pick": "S1_cover", "agrees": True}
    assert top["corroborated"] is True
    print("  ok: per-layer evidence (pHash 0, cosine, hook ✓) + corroboration flag on the card")


def test_abstain_case_is_explicit_with_ranked_proposals():
    d = client.get("/api/review/case/R1_vidframe").json()
    assert d["decision"] == "abstain" and d["abstain_reason"] == "no_confident_layer"
    assert d["matched_candidate_id"] is None and d["accepted_by"] is None
    assert len(d["proposals"]) > 0
    assert all(p["evidence"]["phash_distance"] > TAU for p in d["proposals"]), "nothing under tau may exist"
    assert all(p["is_match"] is False for p in d["proposals"])
    assert d["agreement"]["agrees"] is False  # gemini said -1 on the reel frames
    print("  ok: abstain case renders explicitly; proposals ranked, none claimed as a match")


def test_unknown_case_404s():
    assert client.get("/api/review/case/not_a_case").status_code == 404
    print("  ok: unknown case -> 404")


def test_image_endpoint_allowlists():
    assert client.get("/api/review/image/S1_igre.jpg").status_code == 200
    assert client.get("/api/review/image/R1.f0.jpg").status_code == 200  # frames dir too
    assert client.get("/api/review/image/nope.jpg").status_code == 404
    assert client.get("/api/review/image/..%2F..%2Fground_truth.json").status_code == 404
    assert client.get("/api/review/image/ground_truth.json").status_code == 404  # not a .jpg
    print("  ok: image endpoint serves only allowlisted fixture jpgs")


def test_accept_chain_flag_off_then_not_ready():
    body = {"orphan_id": "S1_igre", "candidate_id": "S1_cover"}
    for path in ("/api/review/accept/preview", "/api/review/accept"):
        r = client.post(path, json=body)
        assert r.status_code == 403 and "WRITE_ENABLED" in r.json()["detail"], (path, r.text)
    os.environ["WRITE_ENABLED"] = "true"
    try:
        r = client.post("/api/review/accept/preview", json=body)
        assert r.status_code == 200, r.text
        plan = r.json()
        assert plan["ready"] is False and len(plan["errors"]) >= 2, plan  # no task, no permalink
        r = client.post("/api/review/accept", json=body)
        assert r.status_code == 422, (r.status_code, r.text)  # refuses to write a not-ready plan
        assert "errors" in r.json()["detail"]
    finally:
        os.environ.pop("WRITE_ENABLED", None)
    print("  ok: accept = 403 while writes off; preview not-ready + write refused (422) for fixtures")


def _seed_live(tmp_media):
    """Insert a 2-orphan match_proposals table + media pack into the test DB."""
    from scripts.run_orphans import SCHEMA

    (tmp_media / "o_clickup_o1.jpg").write_bytes(b"ORPHAN1")
    (tmp_media / "c_111.jpg").write_bytes(b"CAND111")
    os.environ["REVIEW_MEDIA_DIR"] = str(tmp_media)
    conn = db.get_connection()
    base = dict(orphan_title="[IG REEL] test orphan", orphan_asset_type="video",
                tau=10, generated_at="2026-06-10T20:00:00+00:00")
    rows = [
        # orphan o1: pHash match on candidate 111 (rank 0) + a runner-up
        dict(base, orphan_content_id="clickup:o1", candidate_media_id="111",
             candidate_post_id="instagram:igmed:111", rank=0, phash_distance=0,
             cosine=0.99, hook_hit=None, emb_top1=1, corroborated=0, decision="match",
             accepted_by="phash", confidence="high", abstain_reason=None,
             matched_candidate_id="111", orphan_image="o_clickup_o1.jpg",
             candidate_image="c_111.jpg",
             candidate_permalink="https://www.instagram.com/reel/LIVE111/",
             candidate_published_at="2026-05-01T10:00:00Z", candidate_format="INSTAGRAM_REEL"),
        dict(base, orphan_content_id="clickup:o1", candidate_media_id="222",
             candidate_post_id="instagram:igmed:222", rank=1, phash_distance=24,
             cosine=0.61, hook_hit=None, emb_top1=0, corroborated=0, decision="match",
             accepted_by="phash", confidence="high", abstain_reason=None,
             matched_candidate_id="111", orphan_image="o_clickup_o1.jpg",
             candidate_image=None, candidate_permalink=None,
             candidate_published_at="2026-05-02T10:00:00Z", candidate_format="INSTAGRAM_REEL"),
        # orphan o2: abstain with a vision-corroborated top proposal
        dict(base, orphan_content_id="clickup:o2", candidate_media_id="333",
             candidate_post_id="instagram:igmed:333", rank=0, phash_distance=20,
             cosine=0.84, hook_hit=1, emb_top1=1, corroborated=1, decision="abstain",
             accepted_by=None, confidence=None, abstain_reason="no_confident_layer",
             matched_candidate_id=None, orphan_image=None, candidate_image=None,
             candidate_permalink="https://www.instagram.com/p/LIVE333/",
             candidate_published_at="2026-05-03T10:00:00Z", candidate_format="INSTAGRAM_MEDIA"),
    ]
    conn.execute(SCHEMA)
    cols = list(rows[0].keys())
    for r in rows:
        conn.execute(f"INSERT INTO match_proposals ({','.join(cols)}) "
                     f"VALUES ({','.join('?' * len(cols))})", [r[c] for c in cols])
    # o1 carries the cascade-time Drive asset URL; o2 has no content row at all
    # (its orphan_drive_url must come back None — the "render nothing" branch).
    conn.execute("INSERT INTO content (content_id, title, clickup_task_id, clickup_url, "
                 "source_drive_url) VALUES ('clickup:o1', '[IG REEL] test orphan', 'o1task', "
                 "'https://app.clickup.com/t/o1task', "
                 "'https://drive.google.com/file/d/OVHNCG4ZDYEWUV/view')")
    conn.commit()
    conn.close()


def test_fb_accept_mirrors_facebook_platform():
    """An accepted FACEBOOK candidate must mirror a facebook post row — the
    old hardcoded platform='instagram' default mislabeled every FB accept
    (24 mislabeled rows found on hosted, 2026-07-09). Runs AFTER
    test_live_queue_overrides (which owns the one-shot _seed_live): it only
    ADDS an fb case to the already-seeded live table."""
    import sqlite3 as _sq

    from scripts.run_orphans import SCHEMA

    conn = db.get_connection()
    try:
        try:  # standalone safety — the live seed normally created this already
            conn.execute(SCHEMA)
        except _sq.OperationalError:
            pass
        base = dict(orphan_title="[FB Reel] fb orphan", orphan_asset_type="video",
                    tau=10, generated_at="2026-06-10T20:00:00+00:00")
        row = dict(base, orphan_content_id="clickup:fb1", candidate_media_id="900",
                   candidate_post_id="facebook:fbpp:109999999999016_900", rank=0,
                   phash_distance=0, cosine=0.99, hook_hit=None, emb_top1=1,
                   corroborated=0, decision="match", accepted_by="phash",
                   confidence="high", abstain_reason=None, matched_candidate_id="900",
                   orphan_image=None, candidate_image=None,
                   candidate_permalink="https://www.facebook.com/reel/900900900/",
                   candidate_published_at="2026-06-05T10:00:00Z",
                   candidate_format="FACEBOOK_REEL")
        cols = list(row.keys())
        conn.execute(f"INSERT INTO match_proposals ({','.join(cols)}) "
                     f"VALUES ({','.join('?' * len(cols))})", [row[c] for c in cols])
        conn.execute("INSERT INTO content (content_id, title, clickup_task_id, clickup_url) "
                     "VALUES ('clickup:fb1', '[FB Reel] fb orphan', 'fb1task', "
                     "'https://app.clickup.com/t/fb1task')")
        conn.commit()
    finally:
        conn.close()

    os.environ["WRITE_ENABLED"] = "true"
    from ingest import clickup_write as cw
    orig = (cw.load_write_config, cw.WriteClient, cw.set_live_link, cw.verify_live_link)
    cw.load_write_config = lambda: {"token": "t", "workspace_id": "w"}
    cw.WriteClient = lambda token: object()
    cw.set_live_link = lambda client, task_id, url: None
    cw.verify_live_link = lambda client, task_id, url: {"verified": True, "persisted": url}
    try:
        plan = client.post("/api/review/accept/preview",
                           json={"orphan_id": "clickup:fb1", "candidate_id": "900"}).json()
        assert plan["ready"] is True and plan["platform"] == "facebook", plan
        r = client.post("/api/review/accept",
                        json={"orphan_id": "clickup:fb1", "candidate_id": "900"})
        assert r.status_code == 200, r.text
        assert r.json()["platform"] == "facebook", r.json()
        from ingest.clickup import make_post_id
        pid = make_post_id("facebook", "https://www.facebook.com/reel/900900900/", "fb1task")
        conn = db.get_connection()
        try:
            prow = conn.execute("SELECT platform, source, post_state FROM posts "
                                "WHERE post_id = ?", (pid,)).fetchone()
            assert prow is not None, "mirror row must land on the facebook digest"
            assert prow["platform"] == "facebook", dict(prow)
            assert pid.startswith("facebook:"), pid
            conn.execute("DELETE FROM posts WHERE post_id = ?", (pid,))
            conn.commit()
        finally:
            conn.close()
    finally:
        (cw.load_write_config, cw.WriteClient, cw.set_live_link, cw.verify_live_link) = orig
        os.environ.pop("WRITE_ENABLED", None)
    print("  ok: FB accept mirrors platform='facebook' (no more instagram default)")


def test_live_queue_overrides_fixtures_and_accept_resolves():
    import tempfile

    tmp_media = Path(tempfile.mkdtemp(prefix="review_media_"))
    _seed_live(tmp_media)
    try:
        q = client.get("/api/review/queue").json()
        assert q["source"] == "live-cascade" and q["tau"] == 10, q
        by_id = {c["orphan_id"]: c for c in q["cases"]}
        assert by_id["clickup:o1"]["decision"] == "match"
        assert by_id["clickup:o1"]["matched_candidate_id"] == "111"
        assert by_id["clickup:o2"]["abstain_reason"] == "no_confident_layer"

        d = client.get("/api/review/case/clickup:o1").json()
        assert d["proposals"][0]["candidate_id"] == "111"
        assert d["proposals"][0]["is_match"] is True and d["proposals"][0]["phash_pass"] is True
        assert d["proposals"][0]["permalink"] == "https://www.instagram.com/reel/LIVE111/"
        # "View on Drive" affordance: the cascade-time source_drive_url surfaces on
        # the case (a local read, no Drive fetch) so the orphan figure can link out.
        assert d["orphan_drive_url"] == "https://drive.google.com/file/d/OVHNCG4ZDYEWUV/view"
        d2 = client.get("/api/review/case/clickup:o2").json()
        assert d2["agreement"]["agrees"] is True  # emb_top1 == vision pick (corroboration chip)
        assert d2["proposals"][0]["corroborated"] is True and d2["proposals"][0]["is_match"] is False
        # o2 has no content row -> no Drive asset -> None (the UI renders no dead link)
        assert d2["orphan_drive_url"] is None, d2.get("orphan_drive_url")

        # live media pack serves; fixture images STILL serve (shared endpoint)
        assert client.get("/api/review/image/o_clickup_o1.jpg").status_code == 200
        assert client.get("/api/review/image/S1_igre.jpg").status_code == 200

        # accept-plan resolves task + permalink from the live rows (media-id key)
        os.environ["WRITE_ENABLED"] = "true"
        try:
            plan = client.post("/api/review/accept/preview",
                               json={"orphan_id": "clickup:o1", "candidate_id": "111"}).json()
            assert plan["ready"] is True, plan
            assert plan["live_link"] == "https://www.instagram.com/reel/LIVE111/"
            assert plan["clickup_task_id"] == "o1task"

            # Full accept with the ClickUp write stack stubbed: the WRITE-THROUGH
            # mirror must land the published post row + flip the link state
            # instantly, on the ingest's own post_id digest.
            from ingest import clickup_write as cw
            orig = (cw.load_write_config, cw.WriteClient, cw.set_live_link, cw.verify_live_link)
            cw.load_write_config = lambda: {"token": "t", "workspace_id": "w"}
            cw.WriteClient = lambda token: object()
            cw.set_live_link = lambda client, task_id, url: None
            cw.verify_live_link = lambda client, task_id, url: {"verified": True, "persisted": url}
            try:
                r = client.post("/api/review/accept",
                                json={"orphan_id": "clickup:o1", "candidate_id": "111"})
                assert r.status_code == 200, r.text
                body = r.json()
                assert body["accepted"] is True and body["mirrored"] is True, body
            finally:
                (cw.load_write_config, cw.WriteClient, cw.set_live_link, cw.verify_live_link) = orig
            from ingest.clickup import make_post_id
            pid = make_post_id("instagram", "https://www.instagram.com/reel/LIVE111/", "o1task")
            conn = db.get_connection()
            try:
                prow = conn.execute("SELECT * FROM posts WHERE post_id = ?", (pid,)).fetchone()
                assert prow is not None and prow["content_id"] == "clickup:o1", "instant post mirror"
                assert prow["post_state"] == "published" and prow["source"] == "clickup"
                pm, = conn.execute("SELECT permalink_missing FROM content WHERE content_id='clickup:o1'").fetchone()
                assert pm == 0, "link state must flip instantly"

                # AUDIT (the flatten's accountability): accepted_by_user/accepted_at
                # stamped on the case; the matcher's LAYER field stays untouched.
                arow = conn.execute(
                    "SELECT accepted_by, accepted_by_user, accepted_at FROM match_proposals "
                    "WHERE orphan_content_id='clickup:o1' AND rank=0").fetchone()
                assert arow["accepted_by_user"] == "anonymous", dict(arow)  # no session in suite
                assert arow["accepted_at"], dict(arow)
                assert arow["accepted_by"] == "phash", "the layer attribution must survive the stamp"

                # The audit must survive a re-ingest/sync: run the REAL ingest
                # writers over the same content + a no-op sync; the stamp stays.
                from ingest.clickup import _upsert_content, _upsert_post
                _upsert_content(conn, {
                    "content_id": "clickup:o1", "title": "[IG REEL] test orphan",
                    "sub_type": None, "permalink_missing": 0, "drive_link_source": None,
                    "parent_event": None, "clickup_status": "complete", "pipeline": "main",
                    "origin": "clickup", "source_drive_file_id": None, "source_drive_url": None,
                    "clickup_task_id": "o1task", "clickup_url": "https://app.clickup.com/t/o1task",
                    "went_live_at": None, "created_at": "2026-06-11T00:00:00Z"})
                _upsert_post(conn, {
                    "post_id": pid, "content_id": "clickup:o1", "platform": "instagram",
                    "handle_type": "main", "status": "complete", "post_state": "published",
                    "permalink": "https://www.instagram.com/reel/LIVE111/", "source": "clickup",
                    "published_at": "2026-06-01", "ingested_at": "2026-06-11T00:00:00Z"})
                conn.commit()
                arow2 = conn.execute(
                    "SELECT accepted_by_user, accepted_at FROM match_proposals "
                    "WHERE orphan_content_id='clickup:o1' AND rank=0").fetchone()
                assert (arow2["accepted_by_user"], arow2["accepted_at"]) == \
                    (arow["accepted_by_user"], arow["accepted_at"]), "ingest must not touch the audit"

                # the case payload now carries the stamp (the UI's banner data)
                dacc = client.get("/api/review/case/clickup:o1").json()
                assert dacc["accepted_by_user"] == "anonymous" and dacc["accepted_at"], dacc

                # the accepted case DRAINS out of Matches into the new Matched bucket —
                # decision-agnostic (defined by accepted_at), mirroring the dismissed split.
                qm = client.get("/api/review/queue").json()
                assert qm["counts"]["matched"] == 1 and qm["counts"]["matches"] == 0, qm["counts"]
                assert {c["orphan_id"] for c in qm["cases"] if c["accepted_at"]} == {"clickup:o1"}, qm

                conn.execute("DELETE FROM posts WHERE post_id = ?", (pid,))
                conn.commit()
            finally:
                conn.close()
        finally:
            os.environ.pop("WRITE_ENABLED", None)

        # ---- humanization layer ----
        # counts pill data + per-case month/editor (none seeded -> honest empties)
        assert q["counts"] == {"total": 2, "matches": 1, "abstains": 1, "matched": 0, "dismissed": 0}, q["counts"]
        assert by_id["clickup:o1"]["editor_credit"] is None and by_id["clickup:o1"]["month"] is None
        # proposals carry the creative's context keys (caption/views/impressions)
        assert {"caption", "views", "impressions", "dismissed"} <= set(d["proposals"][0].keys())
        # dismissal: per-proposal, case-level, undo — local state only, never ClickUp
        r = client.post("/api/review/dismiss",
                        json={"orphan_id": "clickup:o2", "all": True})
        assert r.status_code == 200 and r.json()["dismissed"] is True
        assert r.json()["dismissed_by"] == "anonymous"  # the audit stamp (no session in suite)
        q2 = client.get("/api/review/queue").json()
        # o1 was accepted earlier (now in Matched), o2 just dismissed — so Matches drains to 0.
        assert q2["counts"] == {"total": 2, "matches": 0, "abstains": 0, "matched": 1, "dismissed": 1}, q2["counts"]
        d3 = client.get("/api/review/case/clickup:o2").json()
        assert d3["dismissed"] is True and d3["proposals"][0]["dismissed"] is True
        assert d3["dismissed_by"] == "anonymous" and d3["dismissed_at"], d3  # who + when render-ready
        # the dismissal row carries its proposal-evidence snapshot (calibration
        # loop's reject context — must survive matcher re-runs, so it lives HERE)
        from web import review as review_mod
        with review_mod._state_conn() as sc:
            ctx = dict(sc.execute(
                "SELECT * FROM dismissals WHERE orphan_content_id='clickup:o2' "
                "AND candidate_media_id='333'").fetchone())
        assert ctx["ctx_decision"] == "abstain" and ctx["ctx_abstain_reason"] == "no_confident_layer"
        assert ctx["ctx_cosine"] == 0.84 and ctx["ctx_phash_distance"] == 20
        assert ctx["ctx_matched"] == 0 and ctx["ctx_orphan_title"] == "[IG REEL] test orphan"
        r = client.post("/api/review/dismiss",
                        json={"orphan_id": "clickup:o2", "all": True, "undo": True})
        assert client.get("/api/review/queue").json()["counts"]["dismissed"] == 0
        # match case clears when its MATCHED candidate is dismissed
        client.post("/api/review/dismiss", json={"orphan_id": "clickup:o1", "candidate_id": "111"})
        q3 = client.get("/api/review/queue").json()
        assert q3["counts"]["matches"] == 0 and q3["counts"]["dismissed"] == 1, q3["counts"]
        with review_mod._state_conn() as sc:
            ctx1 = dict(sc.execute(
                "SELECT * FROM dismissals WHERE orphan_content_id='clickup:o1' "
                "AND candidate_media_id='111'").fetchone())
        assert ctx1["ctx_tier"] == "phash" and ctx1["ctx_matched"] == 1
        assert ctx1["ctx_decision"] == "match" and ctx1["ctx_cosine"] == 0.99
        client.post("/api/review/dismiss",
                    json={"orphan_id": "clickup:o1", "candidate_id": "111", "undo": True})
        # bad input: neither candidate_id nor all
        assert client.post("/api/review/dismiss",
                           json={"orphan_id": "clickup:o1"}).status_code == 422
    finally:
        conn = db.get_connection()
        conn.execute("DROP TABLE IF EXISTS match_proposals")
        conn.execute("DELETE FROM content WHERE content_id = 'clickup:o1'")
        conn.commit()
        conn.close()
        os.environ.pop("REVIEW_MEDIA_DIR", None)
    print("  ok: live table drives the queue/case/accept; fixtures remain the fallback")


def test_asset_endpoint_shapes_file_folder_none():
    """/api/review/asset: resolves content.source_drive_url via drive.resolve_asset
    (mocked — no network) and shapes it for the UI: file -> thumb_url, folder ->
    bundle w/ per-tile thumb_url, no url / missing row -> has_asset False."""
    from ingest import drive

    conn = db.get_connection()
    try:
        for cid, url in (("asset:file", "https://drive.google.com/file/d/FILEID123456/view"),
                         ("asset:folder", "https://drive.google.com/drive/folders/FHGIBYDQ7801"),
                         ("asset:none", None)):
            conn.execute("INSERT OR REPLACE INTO content (content_id, title, source_drive_url) "
                         "VALUES (?,?,?)", (cid, cid, url))
        conn.commit()
    finally:
        conn.close()

    def fake_resolve(url, timeout=20):
        if "folders" in url:
            return {"configured": True, "url": url, "file_id": "FHGIBYDQ7801", "kind": "folder",
                    "in_allowed_roots": True, "name": "Carousel", "has_thumbnail": False,
                    "children": [{"id": "kid1", "name": "Tile1.png", "mimeType": "image/png",
                                  "size": "1", "has_thumbnail": True},
                                 {"id": "kid2", "name": "clip.mp4", "mimeType": "video/mp4",
                                  "size": "2", "has_thumbnail": False}],
                    "truncated": False, "error": None}
        return {"configured": True, "url": url, "file_id": "FILEID123456", "kind": "file",
                "in_allowed_roots": True, "name": "clip.mp4", "has_thumbnail": True,
                "children": None, "truncated": False, "error": None}

    orig = drive.resolve_asset
    drive.resolve_asset = fake_resolve
    try:
        f = client.get("/api/review/asset/asset:file").json()
        assert f["has_asset"] is True and f["kind"] == "file" and f["bundle"] is None, f
        assert f["thumb_url"] == "/api/review/drive-thumb/FILEID123456?size=320", f
        d = client.get("/api/review/asset/asset:folder").json()
        assert d["kind"] == "folder" and d["thumb_url"] is None and len(d["bundle"]) == 2, d
        assert d["bundle"][0]["thumb_url"] == "/api/review/drive-thumb/kid1"  # has a thumb
        assert d["bundle"][1]["thumb_url"] is None                            # no thumb -> None
        n = client.get("/api/review/asset/asset:none").json()
        assert n["has_asset"] is False and n["kind"] is None and n["bundle"] is None, n
        u = client.get("/api/review/asset/asset:missing").json()  # no content row at all
        assert u["has_asset"] is False, u
    finally:
        drive.resolve_asset = orig
        conn = db.get_connection()
        conn.execute("DELETE FROM content WHERE content_id IN ('asset:file','asset:folder','asset:none')")
        conn.commit()
        conn.close()
    print("  ok: asset endpoint shapes file thumb / folder bundle / explicit no-asset")


def test_asset_endpoint_out_of_root_is_link_only():
    from ingest import drive

    conn = db.get_connection()
    conn.execute("INSERT OR REPLACE INTO content (content_id, title, source_drive_url) "
                 "VALUES ('asset:oor', 'x', 'https://drive.google.com/file/d/OOR123456789/view')")
    conn.commit()
    conn.close()
    orig = drive.resolve_asset
    drive.resolve_asset = lambda url, timeout=20: {
        "configured": True, "url": url, "file_id": "OOR123456789", "kind": "file",
        "in_allowed_roots": False, "name": None, "has_thumbnail": False,
        "children": None, "truncated": False, "error": None}
    try:
        a = client.get("/api/review/asset/asset:oor").json()
        assert a["has_asset"] is True and a["in_allowlist"] is False, a
        assert a["thumb_url"] is None and a["bundle"] is None and a["error"] is None  # link-only
    finally:
        drive.resolve_asset = orig
        conn = db.get_connection()
        conn.execute("DELETE FROM content WHERE content_id='asset:oor'")
        conn.commit()
        conn.close()
    print("  ok: out-of-root asset -> link-only pass-through (no thumb/bundle, no error)")


def test_drive_thumb_endpoint_gates_and_proxies():
    from ingest import drive

    # bad id shapes -> 404, never touch Drive
    assert client.get("/api/review/drive-thumb/short").status_code == 404
    assert client.get("/api/review/drive-thumb/..%2F..%2Fetc").status_code == 404
    orig = drive.fetch_thumbnail
    drive.fetch_thumbnail = lambda fid, size=None, timeout=20: (b"IMGDATA", "image/png")
    try:
        r = client.get("/api/review/drive-thumb/GOODFILEID123?size=200")
        assert r.status_code == 200 and r.content == b"IMGDATA", r.status_code
        assert r.headers["content-type"] == "image/png"
    finally:
        drive.fetch_thumbnail = orig
    drive.fetch_thumbnail = lambda fid, size=None, timeout=20: None  # unavailable
    try:
        assert client.get("/api/review/drive-thumb/GOODFILEID123").status_code == 404
    finally:
        drive.fetch_thumbnail = orig
    print("  ok: drive-thumb gates bad ids (404), proxies bytes, 404s on no-thumb")


def main() -> int:
    tests = [
        test_queue_reproduces_pilot_outcomes, test_case_detail_carries_layer_evidence,
        test_abstain_case_is_explicit_with_ranked_proposals, test_unknown_case_404s,
        test_image_endpoint_allowlists, test_accept_chain_flag_off_then_not_ready,
        test_asset_endpoint_shapes_file_folder_none, test_asset_endpoint_out_of_root_is_link_only,
        test_drive_thumb_endpoint_gates_and_proxies,
        test_live_queue_overrides_fixtures_and_accept_resolves,
        test_fb_accept_mirrors_facebook_platform,
    ]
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
