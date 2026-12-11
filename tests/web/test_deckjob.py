"""Tests for async deck generation — web/deckjob.py + the POST /api/deck/generate refactor.

No network, no pytest. Run:
    ./.venv/bin/python tests/web/test_deckjob.py

Covers:
  A. deckjob registry: start() returns a 'running' snapshot (always, even if the build outraces
     us) with NO private '_' keys; the build runs on a thread and the job lands done{result}; a
     raising build lands failed{error}; status(unknown) -> None; prune drops finished jobs past
     the TTL + over the cap, but NEVER a running job.
  B. endpoint orchestration: POST validates fast (bad platform 400, no template 503, drive down
     503) BEFORE any job; a good POST returns {job_id, state:'running'} and the heavy build runs
     off-thread (stubbed) so status polls to done{result}; a build failure polls to failed{error};
     GET status with an unknown id -> 404.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="deckjob_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web import api, deck, deck_sentinels, deckjob  # noqa: E402
from web import deck_generate as gen  # noqa: E402
from ingest import drive  # noqa: E402

client = TestClient(api.app)


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


def _await(job_id: str, timeout: float = 5.0) -> dict:
    """Block until the job leaves 'running' (or timeout). Returns the final status dict."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = deckjob.status(job_id)
        if st is None or st.get("state") != "running":
            return st or {"state": "missing"}
        time.sleep(0.01)
    return deckjob.status(job_id) or {"state": "missing"}


# ============================== A. deckjob registry ============================== #
def test_start_returns_running_snapshot_then_done():
    deckjob._reset_for_tests()
    snap = deckjob.start(lambda: {"url": "U", "ok": True}, platform="instagram", week="2026-W25",
                         started_by="tester@x.com")
    # The returned snapshot is ALWAYS 'running' (captured under lock before the thread starts).
    assert snap["state"] == "running" and snap["job_id"], snap
    assert snap["platform"] == "instagram" and snap["week"] == "2026-W25", snap
    assert snap["started_by"] == "tester@x.com", snap
    assert not any(k.startswith("_") for k in snap), f"private keys leaked: {snap}"
    final = _await(snap["job_id"])
    assert final["state"] == "done", final
    assert final["result"] == {"url": "U", "ok": True}, final
    assert "elapsed_s" in final and not any(k.startswith("_") for k in final), final
    print("  ok: start -> running snapshot (no private keys); build lands done{result}")


def test_failing_build_lands_failed():
    deckjob._reset_for_tests()

    def boom():
        raise ValueError("drive exploded")

    snap = deckjob.start(boom, platform="facebook", week="2026-W25")
    final = _await(snap["job_id"])
    assert final["state"] == "failed", final
    assert "drive exploded" in final["error"] and "ValueError" in final["error"], final
    assert "result" not in final, final
    print("  ok: a raising build lands failed{error} (typed), never crashes the thread")


def test_status_unknown_is_none():
    deckjob._reset_for_tests()
    assert deckjob.status("nope") is None
    print("  ok: status(unknown id) -> None")


def test_prune_drops_finished_past_ttl_keeps_running():
    deckjob._reset_for_tests()
    # A finished job + a still-running one.
    done = deckjob.start(lambda: {"ok": 1}, platform="instagram", week="W")
    _await(done["job_id"])
    slow = {"go": False}
    running = deckjob.start(lambda: (_wait_until(slow), {"ok": 2})[1],
                            platform="instagram", week="W")
    try:
        old_ttl = deckjob.DONE_TTL_S
        deckjob.DONE_TTL_S = 0   # any finished job is now immediately prune-eligible
        # Trigger a prune by starting another job; the finished one must go, the running one stays.
        trigger = deckjob.start(lambda: {"ok": 3}, platform="instagram", week="W")
        assert deckjob.status(done["job_id"]) is None, "finished job past TTL must be pruned"
        assert deckjob.status(running["job_id"]) is not None, "a RUNNING job must never be pruned"
        _await(trigger["job_id"])
    finally:
        deckjob.DONE_TTL_S = old_ttl
        slow["go"] = True   # release the running job's thread
        _await(running["job_id"])
    print("  ok: prune drops finished-past-TTL jobs but never a running job")


def test_cap_bounds_the_registry():
    deckjob._reset_for_tests()
    old_cap = deckjob.MAX_JOBS
    try:
        deckjob.MAX_JOBS = 3
        ids = []
        for i in range(6):
            s = deckjob.start(lambda: {"i": 1}, platform="instagram", week="W")
            _await(s["job_id"])
            ids.append(s["job_id"])
        with deckjob._lock:
            n = len(deckjob._jobs)
        assert n <= deckjob.MAX_JOBS, f"registry must stay within the cap: {n} > {deckjob.MAX_JOBS}"
        # The most recent job survived; the oldest was evicted.
        assert deckjob.status(ids[-1]) is not None, "newest job must survive"
        assert deckjob.status(ids[0]) is None, "oldest job must be evicted over the cap"
    finally:
        deckjob.MAX_JOBS = old_cap
    print("  ok: the registry stays within MAX_JOBS (oldest finished evicted)")


def _wait_until(flag: dict, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while not flag.get("go") and time.time() < deadline:
        time.sleep(0.01)


# ============================== B. endpoint orchestration ============================== #
_FAKE_DECK = {"platform": "instagram", "platform_label": "Instagram", "week": "2026-W25",
              "week_start": "2026-06-15", "week_end": "2026-06-21", "week_is_partial": False}


def apply_happy():
    """Reset the endpoint's fast-path surface to a working state: configured template, Drive up,
    and the local assembly stubbed (its real correctness is covered by the other deck tests).
    The heavy build is stubbed per-test."""
    reset_db()
    deckjob._reset_for_tests()
    os.environ["DECK_TEMPLATE_ID"] = "tmpl_test_123"
    os.environ["DECK_PARENT_FOLDER_ID"] = "shared_folder_test_123"
    # Deck generation needs WRITE capability, which only OAuth can grant — a
    # service account can read Drive but cannot carry the Slides scopes. Stub the
    # write probe, not the read one (ingest/drive.drive_write_available).
    drive.drive_write_available = lambda: True                       # type: ignore[assignment]
    deck._assemble = lambda conn, a, p, w, f: dict(_FAKE_DECK)  # type: ignore[assignment]
    deck.compute_trends = lambda conn, a, p, w: {}             # type: ignore[assignment]
    gen.build_token_values = lambda d, m: {}                   # type: ignore[assignment]
    gen.fmt_range = lambda s, e: "Jun 15–21"                   # type: ignore[assignment]
    # The sentinel guard is stubbed like every other collaborator here (the _FAKE_DECK is a
    # minimal double the real guard would rightly refuse); its endpoint integration has its
    # own test below, and its arithmetic has tests/web/test_deck_sentinels.py.
    deck_sentinels.verify = lambda conn, d, t=None: 5          # type: ignore[assignment]


def test_sentinel_mismatch_refuses_503_no_job():
    """The accuracy guard: a sentinel mismatch REFUSES generation — 503 naming the number,
    and no job (so no Slides write) is ever spawned."""
    apply_happy()

    def _refuse(conn, d, t=None):
        raise deck_sentinels.DeckSentinelMismatch(
            "Deck generation refused — 1 sentinel number(s) do not match an independent "
            "recount for instagram 2026-W25: total posts this week (slide 2): the deck says "
            "14 but independent SQL says 15. The deck was NOT generated.")
    deck_sentinels.verify = _refuse   # type: ignore[assignment]
    r = client.post("/api/deck/generate", params={"platform": "instagram"})
    assert r.status_code == 503, r.text
    assert "total posts this week" in r.text and "14" in r.text and "15" in r.text, (
        "the refusal must NAME the mismatched number with both values: " + r.text)
    with deckjob._lock:
        assert not deckjob._jobs, "no job may be spawned after a sentinel refusal"
    print("  ok: sentinel mismatch -> 503 naming the number; no job, no Slides write")




def test_shoutouts_persist_and_win_on_regenerate():
    """Shoutouts as USER input: params persist per (platform, week) and land in the build;
    a REGENERATE without params still receives the saved text (that is the whole promise);
    an explicit '' (clear) survives the same way; GET /api/deck/shoutouts serves the saved
    lines for the UI prefill."""
    apply_happy()
    seen = {}
    def _capture(*a, **k):
        seen.update(k.get("user_shoutouts") or {})
        return {"url": "https://slides/deck"}
    deck._run_slides_build = _capture   # type: ignore[assignment]

    # 1. Generate WITH shoutout text (+ one explicit clear).
    r = client.post("/api/deck/generate", params={
        "platform": "instagram",
        "shoutout_static1": "Huge week Corey 🫶",
        "shoutout_video2": ""})
    assert r.status_code == 200, r.text
    _await(r.json()["job_id"])
    assert seen == {"static_top1": "Huge week Corey 🫶", "video_top2": ""}, seen

    # 2. The GET endpoint serves the persisted lines (the UI prefill path).
    got = client.get("/api/deck/shoutouts",
                     params={"platform": "instagram", "week": "2026-W25"}).json()
    assert got["shoutouts"] == {"static_top1": "Huge week Corey 🫶", "video_top2": ""}, got

    # 3. REGENERATE with NO shoutout params: the saved text still reaches the build.
    seen.clear()
    r2 = client.post("/api/deck/generate", params={"platform": "instagram"})
    assert r2.status_code == 200, r2.text
    _await(r2.json()["job_id"])
    assert seen == {"static_top1": "Huge week Corey 🫶", "video_top2": ""}, (
        "regenerating must not lose the saved shoutouts: " + repr(seen))

    # 4. A later edit wins over the earlier save.
    seen.clear()
    r3 = client.post("/api/deck/generate", params={
        "platform": "instagram", "shoutout_static1": "Actually — shoutout NELL 🫶"})
    assert r3.status_code == 200, r3.text
    _await(r3.json()["job_id"])
    assert seen["static_top1"] == "Actually — shoutout NELL 🫶", seen
    assert seen["video_top2"] == "", "the untouched saved clear rides along"
    print("  ok: shoutouts persist per week, survive regenerate, edits win, GET prefills")


def test_post_bad_platform_400_before_any_job():
    apply_happy()
    r = client.post("/api/deck/generate", params={"platform": "tiktok"})
    assert r.status_code == 400, r.text
    with deckjob._lock:
        assert not deckjob._jobs, "no job may be created on a validation failure"
    print("  ok: bad platform -> 400, no job spawned")


def test_post_no_template_503():
    apply_happy()
    os.environ.pop("DECK_TEMPLATE_ID", None)
    r = client.post("/api/deck/generate", params={"platform": "instagram"})
    assert r.status_code == 503 and "DECK_TEMPLATE_ID" in r.text, r.text
    print("  ok: no DECK_TEMPLATE_ID -> 503")


def test_post_drive_down_503():
    apply_happy()
    drive.drive_write_available = lambda: False   # type: ignore[assignment]
    r = client.post("/api/deck/generate", params={"platform": "instagram"})
    assert r.status_code == 503, r.text
    print("  ok: Drive auth unavailable -> 503")


def test_post_spawns_job_and_status_polls_done():
    apply_happy()
    result = {"url": "https://slides/deck", "week": "2026-W25", "presentation_id": "PID",
              "images": {"post_images": 3, "cards": 6, "deleted": 1}}
    deck._run_slides_build = lambda *a, **k: dict(result)   # type: ignore[assignment]
    r = client.post("/api/deck/generate", params={"platform": "instagram"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["state"] == "running" and body["job_id"], body
    assert body["platform"] == "instagram" and body["week"] == "2026-W25", body
    assert "url" not in body, "the POST must NOT block for the build URL"
    # Poll the status endpoint to completion.
    job_id = body["job_id"]
    deadline = time.time() + 5
    st = None
    while time.time() < deadline:
        st = client.get("/api/deck/generate/status", params={"job_id": job_id}).json()
        if st["state"] != "running":
            break
        time.sleep(0.02)
    assert st and st["state"] == "done", st
    assert st["result"] == result, st
    print("  ok: POST -> running{job_id} (no url); status polls to done{result}")


def test_status_build_failure_polls_failed():
    apply_happy()

    def boom(*a, **k):
        raise RuntimeError("Slides generation failed: 502")

    deck._run_slides_build = boom   # type: ignore[assignment]
    body = client.post("/api/deck/generate", params={"platform": "instagram"}).json()
    job_id = body["job_id"]
    deadline = time.time() + 5
    st = None
    while time.time() < deadline:
        st = client.get("/api/deck/generate/status", params={"job_id": job_id}).json()
        if st["state"] != "running":
            break
        time.sleep(0.02)
    assert st and st["state"] == "failed", st
    assert "Slides generation failed" in st["error"], st
    print("  ok: a build failure surfaces via the poll as failed{error}")


def test_status_unknown_job_404():
    apply_happy()
    r = client.get("/api/deck/generate/status", params={"job_id": "does-not-exist"})
    assert r.status_code == 404, r.text
    print("  ok: status for an unknown job_id -> 404")


def test_injector_block_omits_fabricated_zeros_on_error():
    # A HARD injector failure -> ONLY {error}, counts OMITTED (a fabricated 0 reads as "nothing to
    # inject", masking the failure). A clean run with genuinely-empty results -> real 0 counts kept.
    err = deck._injector_block({"error": "boom"}, post_images="post_images", cards="cards",
                               deleted="deleted")
    assert err == {"error": "boom"}, err
    assert "post_images" not in err and "cards" not in err, "counts must be omitted on error"
    ok_empty = deck._injector_block({"filled": [], "deleted": []}, panels="filled", deleted="deleted")
    assert ok_empty == {"panels": 0, "deleted": 0}, ok_empty   # a TRUE zero is kept (quiet week)
    ok_full = deck._injector_block({"filled": ["a", "b"], "deleted": ["c"]}, panels="filled",
                                   deleted="deleted")
    assert ok_full == {"panels": 2, "deleted": 1}, ok_full
    # a literal (non-str) spec passes through (e.g. week_range_set bool), still dropped on error
    assert deck._injector_block({"filled": ["x"]}, panels="filled", week_range_set=True) == {
        "panels": 1, "week_range_set": True}
    assert deck._injector_block({"error": "e"}, panels="filled", week_range_set=True) == {"error": "e"}
    print("  ok: _injector_block omits fabricated 0s on error, keeps true zeros on success")


def main() -> int:
    tests = [
        test_start_returns_running_snapshot_then_done,
        test_failing_build_lands_failed,
        test_status_unknown_is_none,
        test_prune_drops_finished_past_ttl_keeps_running,
        test_cap_bounds_the_registry,
        test_post_bad_platform_400_before_any_job,
        test_post_no_template_503,
        test_post_drive_down_503,
        test_sentinel_mismatch_refuses_503_no_job,
        test_shoutouts_persist_and_win_on_regenerate,
        test_post_spawns_job_and_status_polls_done,
        test_status_build_failure_polls_failed,
        test_status_unknown_job_404,
        test_injector_block_omits_fabricated_zeros_on_error,
    ]
    failed = 0
    for t in tests:
        print(f"\n{t.__name__}:")
        try:
            t()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 52)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
