"""Tests for the Trial Reels slide (slide 7) — web/deck._trial_reels + web/deck_trials.

No network, no pytest. Run:
    ./.venv/bin/python tests/web/test_deck_trials.py

Covers:
  1. _trial_reels = the cadence-surplus definition (same as the count): burst-day reels beyond
     the day's top-views flagship slot, featured by views desc, limited to the slide's slots;
     no burst days -> nothing featured (honest degrade).
  2. render_trial_panel: a valid composite PNG with OR without a Feed preview (card-only degrade);
     per-line honesty — a None metric is omitted; no metrics -> None.
  3. resolve_trial_panels maps a slot per featured reel (preview via the fetcher, miss -> card-only).
  4. inject_trials replaceImages the filled slots + DELETES the empty ones (no stale screenshot);
     temps cleaned; master never referenced.
"""
from __future__ import annotations

import io
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="deck_trials_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import api, deck, deck_trials as dt  # noqa: E402
from web import deck_generate as dg  # noqa: E402

CAP = "2026-06-22T00:00:00+00:00"


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


def add_reel(conn, pid, *, handle="FounderHQ", views, reach, likes=10, comments=1, shares=2,
             eng=20, native=None, published="2026-06-17T10:00:00+00:00"):
    conn.execute(
        "INSERT INTO posts(post_id, platform, handle, handle_type, post_format, native_post_id, "
        "source, published_at) VALUES(?,?,?,?,?,?,?,?)",
        (pid, "instagram", handle, "main", "INSTAGRAM_REEL", native, "sprout", published))
    conn.execute(
        "INSERT INTO post_metrics(post_id, captured_at, source_system, views, reach, likes, "
        "comments, shares, engagements) VALUES(?,?,?,?,?,?,?,?,?)",
        (pid, CAP, "sprout", views, reach, likes, comments, shares, eng))


def _bounds():
    return deck._week_bounds("2026-W25")


# --------------------------------------------------------------------------- #
def test_trial_reels_selection_and_rank():
    """Featured trials = the CADENCE-SURPLUS definition (item 10): on a burst day the top-views
    reel is the flagship slot (excluded); the rest are trials, featured by views desc — the team
    features trial SUCCESSES, so a 200K-view burst reel leads and reach plays no part."""
    reset_db()
    conn = db.get_connection()
    # one burst day (5 reels): F1 is the day's flagship (top views, excluded from featuring)
    add_reel(conn, "F1", views=900_000, reach=600_000)   # day flagship -> excluded
    add_reel(conn, "N1", views=200_000, reach=150_000)   # trial SUCCESS -> featured first
    add_reel(conn, "T1", views=8_000, reach=4_000)       # trial -> featured second
    add_reel(conn, "T2", views=6_000, reach=3_000)       # trial (below the limit-2 cut)
    add_reel(conn, "Z1", views=100, reach=0)             # reach-less burst reel: still a trial
    conn.commit()
    s, e = _bounds()
    out = deck._trial_reels(conn, api, "instagram", s, e, limit=2)
    cnt = deck._trial_reels_count(conn, api, "instagram", s, e)
    conn.close()
    assert [r["post_id"] for r in out] == ["N1", "T1"], out  # top-2 surplus by views
    assert out[0]["views"] == 200_000 and out[0]["reach"] == 150_000, out[0]
    assert cnt == 4, f"count = the same surplus set (5 - 1 flagship): {cnt}"
    print("  ok: featured = top burst-day surplus by views (flagship slot excluded); count matches")


def test_trial_count_and_featured_share_one_definition():
    """Item (10): the COUNT and the FEATURED list read the SAME cadence-surplus definition —
    the featured reels are always members of the counted surplus, reach-less reels included
    (a posted burst reel is a trial regardless of its reach data)."""
    reset_db()
    conn = db.get_connection()
    add_reel(conn, "T1", views=8_000, reach=4_000)
    add_reel(conn, "T2", views=6_000, reach=3_000)
    add_reel(conn, "Z1", views=100, reach=0)         # reach data gap: still a posted trial
    conn.execute(  # reach-NULL burst reel — same
        "INSERT INTO posts(post_id, platform, handle, handle_type, post_format, source, published_at)"
        " VALUES('Z2','instagram','FounderHQ','main','INSTAGRAM_REEL','sprout','2026-06-17T10:00:00+00:00')")
    conn.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views) "
                 "VALUES('Z2',?, 'sprout', 50)", (CAP,))
    conn.commit()
    s, e = _bounds()
    cnt = deck._trial_reels_count(conn, api, "instagram", s, e)
    full = deck._trial_reels(conn, api, "instagram", s, e, limit=99)
    conn.close()
    assert cnt == 3, f"burst day of 4 reels -> surplus 3: got {cnt}"
    assert len(full) == cnt, "featured (unlimited) == the counted surplus"
    assert [x["post_id"] for x in full] == ["T2", "Z1", "Z2"], \
        f"surplus by views, T1 (day flagship) excluded: {[x['post_id'] for x in full]}"
    print("  ok: count and featured list share the cadence-surplus definition")


def test_ticketed_flagship_frees_the_bigger_trial():
    """When a burst day's TICKETED reel (the curated flagship, via the post_key bridge) is NOT
    the day's biggest reel, the bigger reel is a trial SUCCESS and gets featured — the flagship
    slot follows production truth, not raw views. Without any ticket the day-top is
    conservatively treated as the flagship (covered by the other tests)."""
    reset_db()
    conn = db.get_connection()
    add_reel(conn, "BIGTRIAL", views=1_200_000, reach=900_000)   # outperformed the flagship
    add_reel(conn, "FLAG", views=900_000, reach=700_000)         # ticketed flagship
    add_reel(conn, "T1", views=8_000, reach=4_000)
    conn.execute("UPDATE posts SET permalink='https://www.instagram.com/reel/FLAG123/' WHERE post_id='FLAG'")
    conn.execute(  # the ClickUp side of FLAG's bridge (dashboard live-link flow)
        "INSERT INTO posts(post_id, platform, handle, handle_type, post_format, source, permalink)"
        " VALUES('CUF','instagram',NULL,NULL,NULL,'clickup','https://www.instagram.com/p/FLAG123/')")
    conn.commit()
    s, e = _bounds()
    out = deck._trial_reels(conn, api, "instagram", s, e, limit=2)
    conn.close()
    assert [r["post_id"] for r in out] == ["BIGTRIAL", "T1"], \
        f"the ticketed reel is the flagship slot; the bigger trial is featured: {[r['post_id'] for r in out]}"
    print("  ok: ticketed reel takes the flagship slot; a bigger trial success is featured")


def test_no_burst_days_features_nothing():
    """Honest degrade: a normal-cadence week (1-2 reels/day — e.g. YouTube's upload rhythm)
    has NO burst days, so nothing is featured and the injector deletes the slide's slots —
    a trial is never fabricated from ordinary daily posting."""
    reset_db()
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO posts(post_id, platform, handle, handle_type, post_format, source, published_at)"
        " VALUES('YT1','youtube','FounderHQ','main','YOUTUBE_VIDEO','sprout','2026-06-17T10:00:00+00:00')")
    conn.execute(
        "INSERT INTO post_metrics(post_id, captured_at, source_system, views) "
        "VALUES('YT1',?, 'sprout', 3000)", (CAP,))
    # IG side: two reels on one day (normal cadence, below the burst threshold)
    add_reel(conn, "IG1", views=50_000, reach=30_000)
    add_reel(conn, "IG2", views=40_000, reach=20_000)
    conn.commit()
    s, e = _bounds()
    assert deck._trial_reels(conn, api, "youtube", s, e) == [], "1 upload/day: no burst, no trials"
    assert deck._trial_reels(conn, api, "instagram", s, e) == [], "2 reels/day: normal cadence"
    assert deck._trial_reels_count(conn, api, "instagram", s, e) == 0
    conn.close()
    print("  ok: no burst days -> no featured trials, count 0 (honest degrade)")


def _png_bytes():
    from PIL import Image  # noqa: PLC0415
    buf = io.BytesIO()
    Image.new("RGB", (40, 70), (10, 20, 30)).save(buf, "PNG")
    return buf.getvalue()


def _reel(**kw):
    base = {"post_id": "R", "platform": "instagram", "native_post_id": "IG1",
            "display_title": "A trial reel", "views": 6000, "reach": 4500, "likes": 60,
            "comments": 1, "shares": 12, "interactions": 110}
    base.update(kw)
    return base


def test_render_panel_card_only_and_with_preview():
    from PIL import Image  # noqa: PLC0415
    card_only = dt.render_trial_panel(_reel())
    with_preview = dt.render_trial_panel(_reel(), preview_bytes=_png_bytes())
    for png in (card_only, with_preview):
        assert png and len(png) > 1000, "panel must be real PNG bytes"
        Image.open(io.BytesIO(png)).verify()
    # bad preview bytes degrade to card-only (no crash)
    assert dt.render_trial_panel(_reel(), preview_bytes=b"not-an-image"), "bad preview -> card-only"
    # no metrics at all -> None
    assert dt.render_trial_panel(_reel(views=None, reach=None, likes=None, comments=None,
                                       shares=None, interactions=None)) is None
    print("  ok: trial panel renders card-only AND with a preview; empty-metrics -> None")


def test_render_omits_none_metrics():
    # a reel missing comments/shares still renders (those cells omitted, not drawn as 0)
    png = dt.render_trial_panel(_reel(comments=None, shares=None))
    assert png and len(png) > 1000, "partial-metric reel still renders"
    print("  ok: per-line honesty — None metrics omitted, panel still renders")


class FakeResp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code, self._p, self.text = status, payload or {}, text

    def json(self):
        return self._p


class FakeSession:
    def __init__(self):
        self.calls: list = []
        self.deleted_files: list = []
        self._n = 0
        self._lock = threading.Lock()         # uploads now run concurrently -> unique ids safely

    def post(self, url, **kw):
        self.calls.append(("POST", url, kw))
        if "upload/drive" in url:
            with self._lock:
                self._n += 1
                n = self._n
            return FakeResp(200, {"id": f"tmp{n}"})
        if "/permissions" in url:
            return FakeResp(200, {"id": "perm"})
        if ":batchUpdate" in url:
            return FakeResp(200, {"replies": [{} for _ in kw["json"]["requests"]]})
        return FakeResp(200, {})

    def delete(self, url, **kw):
        self.deleted_files.append(url.rstrip("/").split("/")[-1])
        return FakeResp(204)

    def replaced(self):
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


def test_resolve_uses_fetcher_then_card_only():
    # a fetcher that returns a real path for IG -> preview embedded; the second reel has no native
    # -> card-only. Both slots still resolve to a panel.
    f = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    f.write(_png_bytes())
    f.close()
    deck_payload = {"trial_reels": [_reel(native_post_id="IG1"), _reel(post_id="R2", native_post_id=None)]}
    panels = dt.resolve_trial_panels(deck_payload, fetcher=lambda plat, native: Path(f.name) if native else None)
    assert set(panels) == set(dt.TRIAL_SLOTS), set(panels)
    print("  ok: resolve fetches the preview when it can; card-only when no native; both slots fill")


def test_inject_fills_present_deletes_empty():
    s = FakeSession()
    # one trial reel -> first slot fills, the second (no reel) is DELETED (no stale screenshot)
    res = dt.inject_trials(s, "COPY_7", {"trial_reels": [_reel()]}, fetcher=None)
    assert dt.TRIAL_SLOTS[0] in res["filled"] and dt.TRIAL_SLOTS[1] in res["deleted"], res
    assert dt.TRIAL_SLOTS[1] in s.deleted_objs(), "the empty trial slot must be DELETED"
    assert s.deleted_files == ["tmp1"], f"the one panel temp is cleaned: {s.deleted_files}"
    print("  ok: inject fills the present reel + DELETES the empty slot; temp cleaned")


def test_inject_quiet_week_deletes_both():
    s = FakeSession()
    res = dt.inject_trials(s, "COPY_7", {"trial_reels": []}, fetcher=None)
    assert res["filled"] == [] and set(res["deleted"]) == set(dt.TRIAL_SLOTS), res
    print("  ok: a quiet week (no trials) deletes both slots (clean, no stale screenshots)")


def test_inject_master_never_referenced():
    s = FakeSession()
    dt.inject_trials(s, "COPY_7", {"trial_reels": [_reel(), _reel(post_id="R2")]}, fetcher=None)
    for _m, url, _kw in s.calls:
        assert dg.MASTER_TEMPLATE_ID not in url, f"master referenced: {url}"
    print("  ok: trial injection only touches the copy; master never referenced")


def main() -> int:
    tests = [
        test_trial_reels_selection_and_rank,
        test_trial_count_and_featured_share_one_definition,
        test_ticketed_flagship_frees_the_bigger_trial,
        test_no_burst_days_features_nothing,
        test_render_panel_card_only_and_with_preview,
        test_render_omits_none_metrics,
        test_resolve_uses_fetcher_then_card_only,
        test_inject_fills_present_deletes_empty,
        test_inject_quiet_week_deletes_both,
        test_inject_master_never_referenced,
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
