"""Tests for web/deck_images.py — performer post-image injection (refinement B).

No network, no pytest — a FakeSession records every Drive/Slides call. Run:
    ./.venv/bin/python tests/web/test_deck_images.py

The two-panel rebuild: the real post image goes in each performer's left slot (per-slot), the two
right stat slots are deleted (refinement C fills them). Load-bearing assertions:
  1. resolve_post_images: YouTube -> direct i.ytimg URL; IG/FB -> fetcher path; LinkedIn/no-native -> absent.
  2. inject: a URL image (YouTube) is replaceImage'd WITHOUT a Drive upload; a path image (IG) is
     uploaded -> replaceImage'd -> the temp Drive file deleted in finally.
  3. PER-SLOT degrade: a failing image deletes just that slot (no master sample left) and never
     blocks the others; every unfilled post slot + all stat slots are deleted.
  4. temp Drive files are ALWAYS cleaned up (success AND failure).
  5. the MASTER is never referenced.
"""
from __future__ import annotations

import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from web import deck_generate as dg  # noqa: E402
from web import deck_images as di  # noqa: E402

PID = "DECK_COPY_123"
P = {(k, b, i): post for k, b, i, post, _e, _o in di.PERFORMER_PANELS}  # (kind,bucket,idx) -> post slot


class FakeResp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._p = payload if payload is not None else {}
        self.text = text

    def json(self):
        return self._p


class FakeSession:
    """Records calls; uploads return incrementing ids; a batchUpdate whose replaceImage targets a
    fail-slot 500s; upload of b'FAILME' 500s."""

    def __init__(self, fail_slots=(), perm_status=200, perm_raises=False):
        self.calls: list = []
        self.deleted_files: list = []
        self.fail_slots = set(fail_slots)
        self.perm_status = perm_status        # non-2xx -> share-fail (self-clean) branch
        self.perm_raises = perm_raises        # session.post(PERMS) itself raises (network drop)
        self._n = 0
        self._lock = threading.Lock()         # uploads now run concurrently -> unique ids safely

    def post(self, url, **kw):
        self.calls.append(("POST", url, kw))
        if "upload/drive" in url:
            if kw.get("data") == b"FAILME":
                return FakeResp(500, text="upload boom")
            with self._lock:
                self._n += 1
                n = self._n
            return FakeResp(200, {"id": f"tmp{n}"})
        if "/permissions" in url:
            if self.perm_raises:
                raise RuntimeError("permission POST network drop")
            return FakeResp(self.perm_status, {"id": "perm"})
        if ":batchUpdate" in url:
            for r in kw["json"]["requests"]:
                if "replaceImage" in r and r["replaceImage"]["imageObjectId"] in self.fail_slots:
                    return FakeResp(500, text="replace boom")
            return FakeResp(200, {"replies": [{} for _ in kw["json"]["requests"]]})
        return FakeResp(200, {})

    def delete(self, url, **kw):
        self.calls.append(("DELETE", url, kw))
        self.deleted_files.append(url.rstrip("/").split("/")[-1])
        return FakeResp(204)

    def uploads(self):
        return [c for c in self.calls if c[0] == "POST" and "upload/drive" in c[1]]

    def replaced_urls(self):
        out = {}
        for m, u, kw in self.calls:
            if m == "POST" and ":batchUpdate" in u:
                for r in kw["json"]["requests"]:
                    if "replaceImage" in r:
                        out[r["replaceImage"]["imageObjectId"]] = r["replaceImage"]["url"]
        return out

    def deleted_objs(self):
        out = []
        for m, u, kw in self.calls:
            if m == "POST" and ":batchUpdate" in u:
                for r in kw["json"]["requests"]:
                    if "deleteObject" in r:
                        out.append(r["deleteObject"]["objectId"])
        return out


def _tmpjpg(content=b"\xff\xd8jpgbytes"):
    f = tempfile.NamedTemporaryFile(suffix=".jpg", delete=False)
    f.write(content)
    f.close()
    return Path(f.name)


def _perf(platform, native):
    return {"platform": platform, "native_post_id": native}


# --------------------------------------------------------------------------- #
def test_resolve_post_images():
    deck = {"performers": {
        "static": {"top": [_perf("youtube", "YTID"), _perf("instagram", "IGID")],
                   "bottom": [_perf("facebook", "FBID")]},
        "video": {"top": [_perf("linkedin", "urn:li:1"), _perf("instagram", None)],
                  "bottom": [_perf("instagram", "IG2")]}}}

    def fetcher(platform, native):
        return _tmpjpg() if platform == "instagram" else None   # FB returns nothing

    out = di.resolve_post_images(deck, fetcher)
    assert out[P[("static", "top", 0)]] == ("url", "https://i.ytimg.com/vi/YTID/hqdefault.jpg"), out
    assert out[P[("static", "top", 1)]][0] == "path", out   # IG -> cached path
    assert out[P[("video", "bottom", 0)]][0] == "path", out
    assert P[("static", "bottom", 0)] not in out, "FB fetcher miss -> absent (stats-card-only)"
    assert P[("video", "top", 0)] not in out, "LinkedIn -> absent"
    assert P[("video", "top", 1)] not in out, "no native_post_id -> absent"
    print("  ok: resolve — YouTube direct URL; IG/FB via fetcher; LinkedIn/no-native absent")


def test_inject_url_vs_path_and_cleanup():
    yt = P[("static", "top", 0)]
    ig = P[("static", "top", 1)]
    s = FakeSession()
    res = di.inject_performer_panels(s, PID, {yt: ("url", "http://yt/x.jpg"), ig: ("path", _tmpjpg())})
    rep = s.replaced_urls()
    assert rep.get(yt) == "http://yt/x.jpg" and rep.get(ig, "").startswith("https://drive.google.com/"), rep
    assert len(s.uploads()) == 1, "only the IG path image is uploaded; YouTube is a direct URL"
    assert sorted(res["filled"]) == sorted([yt, ig]), res
    # every other post slot + all stat slots deleted
    expect_del = set(di.POST_SLOTS) - {yt, ig} | set(di.ENGAGEMENT_SLOTS) | set(di.OVERVIEW_SLOTS)
    assert set(s.deleted_objs()) == expect_del, set(s.deleted_objs()) ^ expect_del
    assert s.deleted_files == ["tmp1"], f"the re-hosted temp must be cleaned up: {s.deleted_files}"
    print("  ok: YouTube=direct URL (no upload), IG=upload+replace+finally-delete; rest deleted")


def test_per_slot_degrade_on_image_failure():
    yt_bad = P[("static", "top", 0)]
    yt_ok = P[("static", "top", 1)]
    s = FakeSession(fail_slots=[yt_bad])
    res = di.inject_performer_panels(s, PID, {yt_bad: ("url", "http://bad"), yt_ok: ("url", "http://ok")})
    assert yt_ok in res["filled"] and yt_bad not in res["filled"], res
    assert yt_bad in res["deleted"], "a failed image slot is deleted (master sample never shows)"
    print("  ok: per-slot degrade — one bad image deletes only its slot; others fill")


def test_temp_cleaned_on_replace_failure():
    ig = P[("static", "top", 0)]
    s = FakeSession(fail_slots=[ig])   # upload succeeds, replaceImage 500s
    di.inject_performer_panels(s, PID, {ig: ("path", _tmpjpg())})
    assert s.deleted_files == ["tmp1"], f"temp must be cleaned even when replaceImage fails: {s.deleted_files}"
    print("  ok: re-hosted temp cleaned up even when the replaceImage fails")


def test_upload_public_cleans_orphan_on_share_failure():
    # the file is created, then the permission grant fails -> the file MUST be deleted immediately
    # (the caller hasn't registered it for the finally cleanup yet). Both non-2xx AND a raise.
    s1 = FakeSession(perm_status=403)
    try:
        di._upload_public(s1, b"x")
        raised1 = False
    except RuntimeError:
        raised1 = True
    assert raised1 and s1.deleted_files == ["tmp1"], f"share non-2xx must delete the orphan: {s1.deleted_files}"
    s2 = FakeSession(perm_raises=True)
    try:
        di._upload_public(s2, b"x")
        raised2 = False
    except RuntimeError:
        raised2 = True
    assert raised2 and s2.deleted_files == ["tmp1"], f"share RAISE must delete the orphan: {s2.deleted_files}"
    print("  ok: a share-grant failure (non-2xx OR raise) deletes the just-uploaded file — no orphan")


def test_upload_failure_degrades_no_temp():
    ig = P[("static", "top", 0)]
    s = FakeSession()
    res = di.inject_performer_panels(s, PID, {ig: ("path", _tmpjpg(b"FAILME"))})   # upload 500s
    assert ig not in res["filled"] and ig in res["deleted"], res
    assert s.deleted_files == [], "upload failed before the file existed -> nothing to clean, no orphan"
    print("  ok: a failed upload degrades the slot to delete-on-miss with no orphaned temp")


def test_per_slot_degrade_path_with_surviving_sibling():
    ig_bad = P[("static", "top", 0)]   # uploaded image whose replaceImage fails
    sib_ok = P[("static", "top", 1)]   # a sibling URL image that must still fill
    s = FakeSession(fail_slots=[ig_bad])
    res = di.inject_performer_panels(s, PID, {ig_bad: ("path", _tmpjpg()), sib_ok: ("url", "http://ok")})
    assert sib_ok in res["filled"] and ig_bad not in res["filled"] and ig_bad in res["deleted"], res
    assert s.deleted_files == ["tmp1"], f"the failed upload's temp is still cleaned, sibling survives: {s.deleted_files}"
    print("  ok: a failing uploaded slot cleans its temp AND leaves siblings untouched")


def test_resolve_skips_nonexistent_fetched_path():
    deck = {"performers": {"static": {"top": [_perf("instagram", "IGID")], "bottom": []},
                           "video": {"top": [], "bottom": []}}}
    out = di.resolve_post_images(deck, lambda plat, native: Path("/tmp/ghost-does-not-exist-xyz.jpg"))
    assert P[("static", "top", 0)] not in out, "a fetched path that isn't on disk -> skipped (stats-card-only)"
    print("  ok: resolve skips a truthy-but-nonexistent fetched path (is_file guard)")


def test_master_never_referenced():
    s = FakeSession()
    di.inject_performer_panels(s, PID, {P[("video", "top", 0)]: ("url", "http://x")})
    for _m, url, _kw in s.calls:
        assert dg.MASTER_TEMPLATE_ID not in url, f"master referenced: {url}"
    print("  ok: injection only touches the copy; master never referenced")


def test_inject_with_stat_cards():
    yt = P[("static", "top", 0)]
    eng = next(p[4] for p in di.PERFORMER_PANELS if p[:3] == ("static", "top", 0))
    over = next(p[5] for p in di.PERFORMER_PANELS if p[:3] == ("static", "top", 0))
    s = FakeSession()
    res = di.inject_performer_panels(s, PID, {yt: ("url", "http://yt")},
                                     {eng: b"\x89PNGcard1", over: b"\x89PNGcard2"})
    rep = s.replaced_urls()
    assert rep.get(yt) == "http://yt", "post image via direct URL"
    assert rep.get(eng, "").startswith("https://drive.google.com/"), "engagement card re-hosted + replaced"
    assert rep.get(over, "").startswith("https://drive.google.com/"), "overview card re-hosted + replaced"
    assert yt in res["post_images"] and eng in res["cards"] and over in res["cards"], res
    assert len(s.uploads()) == 2, "only the two cards upload (YouTube post image is a direct URL)"
    assert sorted(s.deleted_files) == ["tmp1", "tmp2"], f"both card temps cleaned: {s.deleted_files}"
    print("  ok: stat cards re-hosted + replaceImage'd into the right slots; temps cleaned; YT direct")


def test_no_images_deletes_all_slots():
    s = FakeSession()
    res = di.inject_performer_panels(s, PID, {})
    all_slots = set(di.POST_SLOTS) | set(di.ENGAGEMENT_SLOTS) | set(di.OVERVIEW_SLOTS)
    assert set(res["deleted"]) == all_slots and res["filled"] == [], res
    assert len(all_slots) == 18, len(all_slots)
    print("  ok: no resolved images -> every performer slot deleted (clean), nothing filled")


# ---- the shared parallel + batched primitives (the speedup) -------------------------------- #
def test_upload_many_parallel_isolation():
    s = FakeSession()
    items = [("s1", b"a", "image/png"), ("s2", b"FAILME", "image/png"), ("s3", b"c", "image/jpeg")]
    slot_url, temp_ids, failed = di._upload_many(s, items)
    assert set(slot_url) == {"s1", "s3"}, slot_url       # only the good uploads return a URL
    assert failed == ["s2"], failed                      # the bad upload is isolated, not fatal
    assert len(temp_ids) == 2, temp_ids                  # only successes are registered for cleanup
    assert all(u.startswith("https://drive.google.com/") for u in slot_url.values()), slot_url
    print("  ok: _upload_many uploads concurrently, isolates a failure, registers only successes")


def _bcount(s):
    return sum(1 for m, u, _kw in s.calls if m == "POST" and ":batchUpdate" in u)


def test_apply_image_writes_fast_path_is_one_batch():
    s = FakeSession()
    a, b, c = di.POST_SLOTS[0], di.POST_SLOTS[1], di.POST_SLOTS[2]
    filled, deleted = di._apply_image_writes(
        s, PID, {a: ("u1", "CENTER_CROP"), b: ("u2", "CENTER_INSIDE")}, [c])
    assert sorted(filled) == sorted([a, b]) and deleted == [c], (filled, deleted)
    assert _bcount(s) == 1, f"the fast path must be ONE batchUpdate, got {_bcount(s)}"
    assert s.replaced_urls() == {a: "u1", b: "u2"} and s.deleted_objs() == [c]
    print("  ok: _apply_image_writes fast path = ONE batchUpdate for all replaceImages + deletes")


def test_apply_image_writes_fallback_deletes_failed_replace():
    a, b, c = di.POST_SLOTS[0], di.POST_SLOTS[1], di.POST_SLOTS[2]
    s = FakeSession(fail_slots=[a])   # a's replaceImage 500s -> the combined batch is rejected
    filled, deleted = di._apply_image_writes(
        s, PID, {a: ("u1", "CENTER_CROP"), b: ("u2", "CENTER_CROP")}, [c])
    assert filled == [b], f"the good slot still fills on the fallback: {filled}"
    assert sorted(deleted) == sorted([a, c]), f"a failed replace is DELETED (no stale sample): {deleted}"
    print("  ok: _apply_image_writes fallback fills the good slot + DELETES the failed replace")


def main() -> int:
    tests = [
        test_resolve_post_images,
        test_inject_url_vs_path_and_cleanup,
        test_per_slot_degrade_on_image_failure,
        test_temp_cleaned_on_replace_failure,
        test_upload_public_cleans_orphan_on_share_failure,
        test_upload_failure_degrades_no_temp,
        test_per_slot_degrade_path_with_surviving_sibling,
        test_resolve_skips_nonexistent_fetched_path,
        test_master_never_referenced,
        test_inject_with_stat_cards,
        test_no_images_deletes_all_slots,
        test_upload_many_parallel_isolation,
        test_apply_image_writes_fast_path_is_one_batch,
        test_apply_image_writes_fallback_deletes_failed_replace,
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
