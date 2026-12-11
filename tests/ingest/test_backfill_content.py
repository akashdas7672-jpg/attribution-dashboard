"""Pure-function tests for ingest/backfill_content.classify_asset (+ _children_for routing).

No DB, no network. Run: ./.venv/bin/python tests/ingest/test_backfill_content.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from ingest import backfill_content as bf  # noqa: E402
from ingest import drive  # noqa: E402


def V(fid, size=0):
    return {"id": fid, "mimeType": "video/mp4", "size": str(size), "name": f"{fid}.mp4"}


def I(fid, size=0):
    return {"id": fid, "mimeType": "image/png", "size": str(size), "name": f"{fid}.png"}


def eq(a, b, msg=""):
    assert a == b, f"{msg}: {a!r} != {b!r}"


def test_reel_video_with_cover():
    # a reel folder: one mp4 + a cover image -> video, primary = the mp4
    eq(bf.classify_asset("[IG REEL] Everybody calls me a loser", [V("vid1", 100), I("cov", 10)]),
       ("video", "vid1"), "reel + cover")


def test_reel_sole_mp4():
    eq(bf.classify_asset("IG REEL - The Ultimate Advice", [V("only", 50)]), ("video", "only"), "sole mp4")


def test_largest_mp4_wins():
    eq(bf.classify_asset("clip", [V("small", 10), V("big", 9999), V("mid", 500)]),
       ("video", "big"), "largest mp4")


def test_static_single_png():
    eq(bf.classify_asset("[IG BSU] Don't f*ck up today", [I("png", 100)]), ("static", "png"), "single image")


def test_carousel_by_count():
    # no title hint, two image tiles -> carousel, primary = largest image
    eq(bf.classify_asset("[IG] some post", [I("t1", 10), I("t2", 99)]), ("carousel", "t2"), "2 images")


def test_carousel_title_overrides_video_tile():
    # a carousel that includes a video tile: title wins -> carousel; primary = largest video
    eq(bf.classify_asset("[IG Carousel] We have lost the art", [I("tile1", 50), V("tile2", 80)]),
       ("carousel", "tile2"), "carousel w/ video tile")


def test_carousel_title_single_image():
    eq(bf.classify_asset("IG Carousel - one tile", [I("a", 30)]), ("carousel", "a"), "carousel title, 1 img")


def test_empty_folder():
    eq(bf.classify_asset("[IG] empty", []), (None, None), "empty")


def test_non_media_ignored():
    eq(bf.classify_asset("doc only", [{"id": "d", "mimeType": "application/pdf", "size": "1"}]),
       (None, None), "non-media ignored")


def test_missing_size_is_safe():
    # children without a 'size' key must not crash _size; both default to 0, first max() wins.
    out = bf.classify_asset("clip", [V("a"), V("b")])
    assert out[0] == "video" and out[1] in ("a", "b"), out


def test_normalize_platform_value():
    nv = bf.normalize_platform_value
    eq(nv("instagram"), "instagram", "canonical passthrough")
    eq(nv("YouTube"), "youtube", "case-stable")
    eq(nv("yt shorts"), "youtube", "shorts -> youtube")
    eq(nv("x - twitter"), "x", "x-twitter -> x")
    eq(nv("Twitter"), "x", "twitter -> x")
    eq(nv("podcast"), "podcast", "kept distinct")
    eq(nv("international fv"), "international fv", "kept grouping")
    eq(nv("mastodon"), "mastodon", "unknown clean label passes through lowercased")
    eq(nv("https://www.instagram.com/p/abc/?x=1"), None, "URL junk -> None")
    eq(nv("a/b"), None, "slash -> None")
    eq(nv(""), None, "empty -> None")
    eq(nv(None), None, "None -> None")
    eq(nv(nv("yt shorts")), "youtube", "idempotent")


def test_platform_for_task_guard():
    task_ok = {"custom_fields": [{"id": bf.FIELD_PLATFORM, "value": "opt1",
               "type_config": {"options": [{"id": "opt1", "name": "YT Shorts"}]}}]}
    eq(bf.platform_for_task(task_ok), "youtube", "selected option -> canonical")
    # free-text / URL pasted into the field matches no option -> None (the guard)
    task_junk = {"custom_fields": [{"id": bf.FIELD_PLATFORM,
                 "value": "https://www.instagram.com/p/abc/",
                 "type_config": {"options": [{"id": "opt1", "name": "Instagram"}]}}]}
    eq(bf.platform_for_task(task_junk), None, "free-text value -> None (guard)")
    eq(bf.platform_for_task({"custom_fields": []}), None, "no field -> None")
    print("  ok: platform_for_task accepts only real options, canonicalized")


def test_children_for_routes_folder_and_file():
    orig = (drive.classify_url, drive.list_folder_children, drive.get_file_meta)
    try:
        drive.classify_url = lambda u: "folder" if "/folders/" in (u or "") else "file"
        drive.list_folder_children = lambda fid, timeout=20: [V("kid", 1)]
        drive.get_file_meta = lambda fid, timeout=20: I(fid, 2)
        folder_kids = bf._children_for("https://drive.google.com/drive/folders/FRBKVQQR7180", None)
        assert folder_kids and folder_kids[0]["id"] == "kid", folder_kids
        file_kids = bf._children_for("https://drive.google.com/file/d/FILEID000001/view", "FILEID000001")
        assert len(file_kids) == 1 and file_kids[0]["mimeType"] == "image/png", file_kids
    finally:
        drive.classify_url, drive.list_folder_children, drive.get_file_meta = orig
    print("  ok: _children_for routes folder->children, file->[meta]")


def main() -> int:
    tests = [
        test_reel_video_with_cover, test_reel_sole_mp4, test_largest_mp4_wins,
        test_static_single_png, test_carousel_by_count, test_carousel_title_overrides_video_tile,
        test_carousel_title_single_image, test_empty_folder, test_non_media_ignored,
        test_missing_size_is_safe, test_normalize_platform_value, test_platform_for_task_guard,
        test_children_for_routes_folder_and_file,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  ok: {fn.__name__}")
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
