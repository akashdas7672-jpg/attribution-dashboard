"""Tests for web/deck_parent.py — the shared creation parent every GENERATED deck must
land in (docs/deck-folder-parent-2026-08-03/).

No network, no pytest. Run:
    ./.venv/bin/python tests/web/test_deck_parent.py

The contract under test, in order of what it would cost the team if it broke:
  1. NO SILENT FALLBACK — unset/malformed/missing/trashed/read-only folder REFUSES
     generation (DeckParentError) before any deck file exists; nothing ever quietly
     lands in My Drive root again.
  2. The parent actually reaches the wire — generate_deck / _copy / drive_copy put
     `parents: [folder]` in the files.copy BODY.
  3. Template/tokenize copies are untouched — tokenize_master's copy body carries NO
     `parents` key (byte-identical request to before the change).
  4. The FB render path refuses BEFORE its first network write when the folder is unset.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from web import deck_parent as dp  # noqa: E402
from web import deck_generate as g  # noqa: E402
from web import deck_full_generate as fg  # noqa: E402
from web import deck_facebook_render as fbr  # noqa: E402

FOLDER = "1fZPMdcelNLCzoqQVBbu2CXky81BYq62a"
FOLDER_META = {"id": FOLDER, "name": "Pulse Generated Decks",
               "mimeType": "application/vnd.google-apps.folder", "trashed": False,
               "capabilities": {"canAddChildren": True}}


class _Resp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeSession:
    """GET answers with `folder_meta` (or `get_status`); POST records url+body and
    answers like a successful copy/batchUpdate."""

    def __init__(self, folder_meta=None, get_status=200):
        self.folder_meta = folder_meta if folder_meta is not None else dict(FOLDER_META)
        self.get_status = get_status
        self.gets: list[str] = []
        self.posts: list[tuple[str, dict]] = []

    def get(self, url, **kw):
        self.gets.append(url)
        return _Resp(self.get_status, self.folder_meta if self.get_status == 200 else {})

    def post(self, url, **kw):
        self.posts.append((url, kw.get("json") or {}))
        return _Resp(200, {"id": "NEW-FILE-ID", "replies": []})


class BombSession:
    """Any use = the code touched the network before validation. That is the bug."""

    def __getattr__(self, name):
        raise AssertionError(f"network call ({name}) before local validation")


def _with_env(value, fn):
    """Run fn with DECK_PARENT_FOLDER_ID set to `value` (None = unset), restore after."""
    old = os.environ.pop("DECK_PARENT_FOLDER_ID", None)
    if value is not None:
        os.environ["DECK_PARENT_FOLDER_ID"] = value
    try:
        return fn()
    finally:
        os.environ.pop("DECK_PARENT_FOLDER_ID", None)
        if old is not None:
            os.environ["DECK_PARENT_FOLDER_ID"] = old


def _expect_parent_error(fn, needle: str) -> None:
    try:
        fn()
    except dp.DeckParentError as exc:
        assert needle in str(exc), f"error must name {needle!r}, got: {exc}"
        return
    raise AssertionError("expected DeckParentError, none raised")


def test_configured_id_parsing():
    assert _with_env(None, dp.configured_deck_parent_id) is None
    assert _with_env("", dp.configured_deck_parent_id) is None
    assert _with_env("  ", dp.configured_deck_parent_id) is None
    assert _with_env(f" {FOLDER} ", dp.configured_deck_parent_id) == FOLDER
    print("  ok: unset/blank -> None; value stripped")


def test_unset_refuses_before_network():
    _expect_parent_error(
        lambda: _with_env(None, lambda: dp.require_deck_parent(BombSession())),
        "DECK_PARENT_FOLDER_ID")
    print("  ok: unset refuses (DeckParentError) with zero network calls")


def test_malformed_refuses_before_network():
    for bad in ("https://drive.google.com/drive/folders/" + FOLDER, "abc/def",
                "abc%2Fdef", "a b"):
        _expect_parent_error(
            lambda b=bad: _with_env(b, lambda: dp.require_deck_parent(BombSession())),
            "bare Drive folder id")
    print("  ok: URLs/escapes/whitespace refused before any network call")


def test_unreachable_folder_refuses():
    s = FakeSession(get_status=404)
    _expect_parent_error(
        lambda: _with_env(FOLDER, lambda: dp.require_deck_parent(s)), "unreachable")
    print("  ok: missing/no-access folder (404) refuses, id named in the error")


def test_wrong_kind_trashed_readonly_refuse():
    not_folder = dict(FOLDER_META, mimeType="application/vnd.google-apps.presentation")
    _expect_parent_error(
        lambda: _with_env(FOLDER, lambda: dp.require_deck_parent(FakeSession(not_folder))),
        "not a folder")
    trashed = dict(FOLDER_META, trashed=True)
    _expect_parent_error(
        lambda: _with_env(FOLDER, lambda: dp.require_deck_parent(FakeSession(trashed))),
        "trash")
    readonly = dict(FOLDER_META, capabilities={"canAddChildren": False})
    _expect_parent_error(
        lambda: _with_env(FOLDER, lambda: dp.require_deck_parent(FakeSession(readonly))),
        "cannot create files")
    print("  ok: non-folder / trashed / no-canAddChildren all refuse")


def test_happy_path_returns_id():
    s = FakeSession()
    got = _with_env(FOLDER, lambda: dp.require_deck_parent(s))
    assert got == FOLDER, f"returned {got!r}"
    assert len(s.gets) == 1 and FOLDER in s.gets[0], "must verify exactly the folder"
    print("  ok: reachable writable folder -> id returned after one metadata read")


def test_generate_deck_parents_on_the_wire():
    s = FakeSession()
    out = _with_env(FOLDER, lambda: g.generate_deck(s, "TEMPLATE-ID", {}, "deck name"))
    assert out["id"] == "NEW-FILE-ID"
    copy_posts = [(u, b) for u, b in s.posts if u.endswith("/copy")]
    assert len(copy_posts) == 1, f"expected exactly one copy, got {len(copy_posts)}"
    url, body = copy_posts[0]
    assert "TEMPLATE-ID" in url, "copy must target the template"
    assert body.get("parents") == [FOLDER], f"copy body parents wrong: {body}"
    print("  ok: generate_deck sends parents=[shared folder] in the copy body")


def test_generate_deck_refuses_when_unset():
    s = FakeSession()
    try:
        _with_env(None, lambda: g.generate_deck(s, "TEMPLATE-ID", {}, "deck name"))
    except dp.DeckParentError:
        assert not s.posts, "refusal must happen BEFORE any file is created"
        print("  ok: generate_deck with unset folder refuses before any Drive write")
        return
    raise AssertionError("generate_deck must refuse when DECK_PARENT_FOLDER_ID is unset")


def test_tokenize_master_copy_untouched():
    s = FakeSession()
    _with_env(FOLDER, lambda: g.tokenize_master(s, "MASTER-ID", "tokenized name"))
    copy_posts = [(u, b) for u, b in s.posts if u.endswith("/copy")]
    assert len(copy_posts) == 1
    _, body = copy_posts[0]
    assert "parents" not in body, (
        "template/tokenize copies are out of scope and must stay byte-identical "
        f"(got body {body})")
    print("  ok: tokenize_master's copy body carries NO parents key (unchanged)")


def test_full_copy_and_fb_copy_parents():
    s = FakeSession()
    fg._copy(s, "FULL-TEMPLATE-ID", "full deck", parent=FOLDER)
    _, body = s.posts[-1]
    assert body.get("parents") == [FOLDER], f"deck_full_generate._copy body: {body}"
    s2 = FakeSession()
    fbr.drive_copy(s2, "FB-TEMPLATE-ID", "fb deck", parent=FOLDER)
    _, body2 = s2.posts[-1]
    assert body2.get("parents") == [FOLDER], f"fbr.drive_copy body: {body2}"
    s3 = FakeSession()
    fbr.drive_copy(s3, "FB-TEMPLATE-ID", "fb deck")
    _, body3 = s3.posts[-1]
    assert "parents" not in body3, f"no-parent drive_copy must omit the key: {body3}"
    try:
        fbr.drive_copy(BombSession(), "FB-TEMPLATE-ID", "x", parent="abc/def")
    except fbr.SourceDeckWriteError:
        pass
    else:
        raise AssertionError("malformed parent must be refused before network")
    print("  ok: full/FB copy primitives put parents in the body; malformed parent refused")


def test_run_fb_render_refuses_before_first_write():
    s = FakeSession()
    payload = {"week": "2026-W31", "tokens": {}}
    try:
        _with_env(None, lambda: fbr.run_fb_render(payload, "FB-TEMPLATE-ID", session=s))
    except dp.DeckParentError:
        assert not s.posts, "FB render must refuse BEFORE its first Drive write"
        print("  ok: run_fb_render with unset folder refuses before any Drive write")
        return
    raise AssertionError("run_fb_render must refuse when DECK_PARENT_FOLDER_ID is unset")


def main() -> int:
    tests = [
        test_configured_id_parsing,
        test_unset_refuses_before_network,
        test_malformed_refuses_before_network,
        test_unreachable_folder_refuses,
        test_wrong_kind_trashed_readonly_refuse,
        test_happy_path_returns_id,
        test_generate_deck_parents_on_the_wire,
        test_generate_deck_refuses_when_unset,
        test_tokenize_master_copy_untouched,
        test_full_copy_and_fb_copy_parents,
        test_run_fb_render_refuses_before_first_write,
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
