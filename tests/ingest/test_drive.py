"""Tests for ingest/drive.py — the Drive owner/createdTime resolver.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_drive.py

Covers URL parsing (file/folder/non-Drive), graceful degradation when Drive isn't
configured, and — via a fake AuthorizedSession — the CONFIGURED path's parsing of a
real files.get response (owners[0].emailAddress, createdTime, folder mimeType) and
its 404/403 share-error handling. Never hits Google.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

# Force a deterministic "no creds" baseline (oauth mode, no token) so drive_available()
# is False regardless of the real .env or any token.json sitting in the repo.
os.environ["DRIVE_AUTH_MODE"] = "oauth"
os.environ["GOOGLE_OAUTH_CLIENT_PATH"] = "/nonexistent/oauth-client-under-test.json"
os.environ["GOOGLE_OAUTH_TOKEN_PATH"] = "/nonexistent/token-under-test.json"
os.environ["GOOGLE_DRIVE_CREDENTIALS_PATH"] = "/nonexistent/drive-creds-under-test.json"
os.environ.pop("DRIVE_ALLOWED_ROOTS", None)  # default unrestricted; the allowlist tests set it

from ingest import drive  # noqa: E402

FILE_URL = "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456/view"
FOLDER_URL = "https://drive.google.com/drive/folders/1ZfWyHcSjQpKxOjTcDqnfyk27"
OPEN_URL = "https://drive.google.com/open?id=1BxWjUsVoJwMvLaOlFtDpBg42"
DOCS_URL = "https://docs.google.com/document/d/1SuGlDrWcSbTgPvRnYko97543/edit"

_ORIG_AVAIL = drive.drive_available
_ORIG_SESS = drive._authorized_session


class FakeResp:
    def __init__(self, status, payload):
        self.status_code = status
        self._p = payload

    def json(self):
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"http {self.status_code}")


class FakeSession:
    def __init__(self, payload, status=200):
        self.payload, self.status, self.calls = payload, status, []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        return FakeResp(self.status, self.payload)


def _use_fake(payload, status=200):
    sess = FakeSession(payload, status)
    drive.drive_available = lambda: True
    drive._authorized_session = lambda: sess
    return sess


def _restore():
    drive.drive_available = _ORIG_AVAIL
    drive._authorized_session = _ORIG_SESS
    drive._session_cache.clear()


class _RoutingSession:
    """files.get routed by file id (parsed from the URL): `nodes` maps id -> payload, so a
    test can model a parent chain (file -> subfolder -> root). Missing id -> 404. Records
    every fetched id so we can assert the walk happened (or didn't)."""

    def __init__(self, nodes):
        self.nodes = nodes
        self.calls = []

    def get(self, url, params=None, timeout=None):
        fid = url.rstrip("/").rsplit("/", 1)[-1]
        self.calls.append(fid)
        node = self.nodes.get(fid)
        return FakeResp(200, node) if node is not None else FakeResp(404, {})


def _use_routing(nodes):
    sess = _RoutingSession(nodes)
    drive.drive_available = lambda: True
    drive._authorized_session = lambda: sess
    return sess


# Allowlist test ids — extract_file_id needs 10+ chars; ROOT_OK is the real GV2 SQUAD id.
_FILE_IN = "FILEin0000001"
_SUB = "SUBfolder00001"
_ROOT_OK = "1cTx1gEp4ZZ2V_ZXh1_5TYiFKTIoE4qpg"
_FILE_OUT = "FILEout000002"
_ROOT_BAD = "OTHERroot00009"


# --------------------------------------------------------------------------- #
def test_extract_file_id_shapes():
    assert drive.extract_file_id(FILE_URL) == "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456"
    assert drive.extract_file_id(FOLDER_URL) == "1ZfWyHcSjQpKxOjTcDqnfyk27"
    assert drive.extract_file_id(OPEN_URL) == "1BxWjUsVoJwMvLaOlFtDpBg42"
    assert drive.extract_file_id(DOCS_URL) == "1SuGlDrWcSbTgPvRnYko97543"
    assert drive.extract_file_id(None) is None
    assert drive.extract_file_id("https://example.com/no-id") is None
    print("  ok: extract_file_id handles /file/d, /folders, ?id=, docs, and misses")


def test_classify_url():
    assert drive.classify_url(FILE_URL) == "file"
    assert drive.classify_url(DOCS_URL) == "file"
    assert drive.classify_url(FOLDER_URL) == "folder"
    assert drive.classify_url("https://example.com/x") is None
    assert drive.classify_url(None) is None
    print("  ok: classify_url -> file / folder / None")


def test_unconfigured_degrades():
    assert drive.drive_available() is False
    meta = drive.resolve_file_meta(FILE_URL)
    assert meta["configured"] is False, meta
    assert meta["owner_email"] is None and meta["error"] is None
    assert meta["file_id"] == "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456"  # still parsed for the UI
    assert meta["kind"] == "file"
    print("  ok: no creds -> configured False, owner None, no error (graceful)")


def test_configured_resolves_owner():
    _use_fake({
        "id": "x", "name": "Final.mp4", "mimeType": "video/mp4",
        "createdTime": "2026-05-01T10:00:00.000Z",
        "owners": [{"displayName": "Alice Ito", "emailAddress": "alice@example.com"}],
        "lastModifyingUser": {"displayName": "Bob", "emailAddress": "bob@example.com"},
    })
    try:
        meta = drive.resolve_file_meta(FILE_URL)
        assert meta["configured"] is True and meta["error"] is None, meta
        assert meta["owner_email"] == "alice@example.com"
        assert meta["owner_name"] == "Alice Ito"
        assert meta["last_modifier_email"] == "bob@example.com"
        assert meta["created_time"] == "2026-05-01T10:00:00.000Z"
        assert meta["kind"] == "file" and meta["name"] == "Final.mp4"
    finally:
        _restore()
    print("  ok: configured -> owner/createdTime/name parsed from files.get")


def test_configured_folder_mimetype():
    _use_fake({
        "id": "f", "name": "Campaign", "mimeType": "application/vnd.google-apps.folder",
        "createdTime": "2026-04-01T00:00:00Z",
        "owners": [{"emailAddress": "carol@example.com"}],
    })
    try:
        meta = drive.resolve_file_meta(FOLDER_URL)
        assert meta["kind"] == "folder", meta
        assert meta["owner_email"] == "carol@example.com"
    finally:
        _restore()
    print("  ok: folder mimeType -> kind 'folder'")


def test_configured_404_share_error():
    _use_fake({}, status=404)
    try:
        meta = drive.resolve_file_meta(FILE_URL)
        assert meta["owner_email"] is None
        assert meta["error"] and "not found" in meta["error"].lower()
    finally:
        _restore()
    print("  ok: 404 -> share-error message, no owner, never raises")


def test_configured_bad_url_no_id():
    drive.drive_available = lambda: True
    try:
        meta = drive.resolve_file_meta("https://drive.google.com/not-a-real-link")
        assert meta["configured"] is True and meta["owner_email"] is None
        assert meta["error"] and "file id" in meta["error"].lower()
    finally:
        _restore()
    print("  ok: configured but unparseable URL -> clean error, no network")


# --------------------------------------------------------------------------- #
# Auth mode switch (oauth | service_account)
# --------------------------------------------------------------------------- #
def test_auth_mode_default_and_switch():
    os.environ.pop("DRIVE_AUTH_MODE", None)
    assert drive.auth_mode() == "oauth", "default mode is oauth"
    os.environ["DRIVE_AUTH_MODE"] = "service_account"
    assert drive.auth_mode() == "service_account"
    os.environ["DRIVE_AUTH_MODE"] = "OAuth"  # case-insensitive
    assert drive.auth_mode() == "oauth"
    os.environ["DRIVE_AUTH_MODE"] = "bogus"
    assert drive.auth_mode() == "oauth", "invalid -> default"
    os.environ["DRIVE_AUTH_MODE"] = "oauth"  # restore module baseline
    print("  ok: DRIVE_AUTH_MODE default oauth, switchable, invalid -> default")


def test_oauth_available_requires_token():
    import tempfile
    os.environ["DRIVE_AUTH_MODE"] = "oauth"
    orig = drive._libs_importable
    drive._libs_importable = lambda mode: True  # pretend google-auth is installed
    try:
        os.environ["GOOGLE_OAUTH_TOKEN_PATH"] = "/nonexistent/token-x.json"
        assert drive.drive_available() is False, "no token.json -> unavailable"
        tok = Path(tempfile.mkdtemp()) / "token.json"
        tok.write_text("{}", encoding="utf-8")
        os.environ["GOOGLE_OAUTH_TOKEN_PATH"] = str(tok)
        assert drive.drive_available() is True, "token.json present -> available"
    finally:
        drive._libs_importable = orig
        os.environ["GOOGLE_OAUTH_TOKEN_PATH"] = "/nonexistent/token-under-test.json"
    print("  ok: oauth availability hinges on an existing token.json (consent is a CLI step)")


def test_service_account_mode_intact():
    import tempfile
    os.environ["DRIVE_AUTH_MODE"] = "service_account"
    orig = drive._libs_importable
    drive._libs_importable = lambda mode: True
    try:
        os.environ["GOOGLE_DRIVE_CREDENTIALS_PATH"] = "/nonexistent/sa.json"
        assert drive.drive_available() is False, "no SA json -> unavailable"
        sa = Path(tempfile.mkdtemp()) / "sa.json"
        sa.write_text("{}", encoding="utf-8")
        os.environ["GOOGLE_DRIVE_CREDENTIALS_PATH"] = str(sa)
        assert drive.drive_available() is True, "SA json present -> available (path kept intact)"
    finally:
        drive._libs_importable = orig
        os.environ["DRIVE_AUTH_MODE"] = "oauth"
        os.environ["GOOGLE_DRIVE_CREDENTIALS_PATH"] = "/nonexistent/drive-creds-under-test.json"
    print("  ok: service_account path kept intact behind the switch")


# --------------------------------------------------------------------------- #
# App-level folder allowlist (DRIVE_ALLOWED_ROOTS)
# --------------------------------------------------------------------------- #
def test_allowlist_in_root_resolves():
    os.environ["DRIVE_ALLOWED_ROOTS"] = _ROOT_OK
    sess = _use_routing({
        _FILE_IN: {"name": "clip.mp4", "mimeType": "video/mp4", "createdTime": "2026-05-01T10:00:00Z",
                   "owners": [{"emailAddress": "a@example.com", "displayName": "A"}], "parents": [_SUB]},
        _SUB: {"parents": [_ROOT_OK]},
    })
    try:
        meta = drive.resolve_file_meta(f"https://drive.google.com/file/d/{_FILE_IN}/view")
        assert meta["owner_email"] == "a@example.com" and meta["error"] is None, meta
        assert sess.calls == [_FILE_IN, _SUB], sess.calls  # walked file -> subfolder -> matched root
    finally:
        _restore()
        os.environ.pop("DRIVE_ALLOWED_ROOTS", None)
    print("  ok: file inside an allowed root resolves (walks file -> subfolder -> root)")


def test_allowlist_out_of_root_declines_to_manual():
    os.environ["DRIVE_ALLOWED_ROOTS"] = _ROOT_OK
    _use_routing({
        _FILE_OUT: {"name": "x", "owners": [{"emailAddress": "b@example.com"}], "parents": [_ROOT_BAD]},
        _ROOT_BAD: {"parents": []},  # a real root, but NOT in the allowlist
    })
    try:
        meta = drive.resolve_file_meta(f"https://drive.google.com/file/d/{_FILE_OUT}/view")
        assert meta["owner_email"] is None, "must NOT return owner data for an out-of-root file"
        assert meta["configured"] is True and "allowed roots" in (meta["error"] or "").lower(), meta
    finally:
        _restore()
        os.environ.pop("DRIVE_ALLOWED_ROOTS", None)
    print("  ok: file outside the allowed roots declines to manual (no owner leaked)")


def test_allowlist_unset_is_unrestricted():
    os.environ.pop("DRIVE_ALLOWED_ROOTS", None)
    sess = _use_routing({
        _FILE_OUT: {"name": "x", "owners": [{"emailAddress": "c@example.com"}], "parents": ["WHEREVER0001"]},
    })
    try:
        meta = drive.resolve_file_meta(f"https://drive.google.com/file/d/{_FILE_OUT}/view")
        assert meta["owner_email"] == "c@example.com" and meta["error"] is None, meta
        assert sess.calls == [_FILE_OUT], "unrestricted -> only the file is fetched, NO parent walk"
    finally:
        _restore()
    print("  ok: DRIVE_ALLOWED_ROOTS unset -> unrestricted, no parent walk")


# --------------------------------------------------------------------------- #
# Ticket-asset resolver (resolve_asset) + thumbnail proxy (fetch_thumbnail)
# --------------------------------------------------------------------------- #
class _ThumbResp:
    """A thumbnailLink GET: raw bytes + a content-type header (no .json())."""

    def __init__(self, content, ctype="image/jpeg", status=200):
        self.status_code, self.content = status, content
        self.headers = {"content-type": ctype}


class _AssetSession:
    """Routes the three call shapes resolve_asset / fetch_thumbnail make:
      • files.get(<id>)   -> nodes[id]        (meta; a missing id -> 404)
      • the list endpoint -> {"files": children}
      • a thumbnailLink    -> raw image bytes
    Records every URL so a test can assert a fetch did (or did NOT) happen."""

    def __init__(self, nodes, children=None, thumb=b"JPGBYTES", ctype="image/jpeg"):
        self.nodes, self.children, self.thumb, self.ctype = nodes, children or [], thumb, ctype
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append(url)
        if url == drive.DRIVE_LIST_URL:
            return FakeResp(200, {"files": self.children})
        if url.startswith("https://thumb/"):
            return _ThumbResp(self.thumb, self.ctype)
        fid = url.rstrip("/").rsplit("/", 1)[-1]
        node = self.nodes.get(fid)
        return FakeResp(200, node) if node is not None else FakeResp(404, {})


def _use_asset(sess):
    drive.drive_available = lambda: True
    drive._authorized_session = lambda: sess
    return sess


_AFILE = "ASSETfile0001"
_AFOLDER = "ASSETfolder01"
_AROOT = "ASSETroot0001"


def test_resolve_asset_unconfigured_link_only():
    a = drive.resolve_asset(FILE_URL)  # baseline: oauth mode, no token -> not configured
    assert a["configured"] is False and a["error"] is None, a
    assert a["kind"] == "file" and a["in_allowed_roots"] is False
    assert a["children"] is None and a["has_thumbnail"] is False
    print("  ok: unconfigured -> link-only shape (kind from URL, no error, no fetch)")


def test_resolve_asset_file_in_root():
    os.environ["DRIVE_ALLOWED_ROOTS"] = _AROOT
    _use_asset(_AssetSession({
        _AFILE: {"name": "clip.mp4", "mimeType": "video/mp4", "hasThumbnail": True,
                 "thumbnailLink": "https://thumb/" + _AFILE, "parents": [_AROOT]},
    }))
    try:
        a = drive.resolve_asset(f"https://drive.google.com/file/d/{_AFILE}/view")
        assert a["kind"] == "file" and a["in_allowed_roots"] is True and a["error"] is None, a
        assert a["has_thumbnail"] is True and a["name"] == "clip.mp4" and a["children"] is None
    finally:
        _restore(); os.environ.pop("DRIVE_ALLOWED_ROOTS", None)
    print("  ok: in-root file -> kind file, has_thumbnail, in_allowed_roots")


def test_resolve_asset_folder_lists_children():
    os.environ["DRIVE_ALLOWED_ROOTS"] = _AROOT
    kids = [{"id": f"k{i}", "name": f"Tile{i}.png", "mimeType": "image/png",
             "size": "100", "hasThumbnail": i % 2 == 0} for i in range(3)]
    _use_asset(_AssetSession(
        {_AFOLDER: {"name": "Carousel", "mimeType": drive._FOLDER_MIME, "parents": [_AROOT]}},
        children=kids))
    try:
        a = drive.resolve_asset(f"https://drive.google.com/drive/folders/{_AFOLDER}")
        assert a["kind"] == "folder" and a["in_allowed_roots"] is True, a
        assert a["children"] is not None and len(a["children"]) == 3
        assert a["children"][0]["has_thumbnail"] is True
        assert a["children"][1]["has_thumbnail"] is False  # odd index -> no thumb
        assert a["truncated"] is False and a["name"] == "Carousel"
    finally:
        _restore(); os.environ.pop("DRIVE_ALLOWED_ROOTS", None)
    print("  ok: in-root folder -> children (names + per-child has_thumbnail)")


def test_resolve_asset_folder_truncates_over_cap():
    os.environ["DRIVE_ALLOWED_ROOTS"] = _AROOT
    kids = [{"id": f"k{i}", "name": f"f{i}", "mimeType": "image/png", "hasThumbnail": True}
            for i in range(drive._ASSET_MAX_CHILDREN + 5)]
    _use_asset(_AssetSession(
        {_AFOLDER: {"name": "Big", "mimeType": drive._FOLDER_MIME, "parents": [_AROOT]}},
        children=kids))
    try:
        a = drive.resolve_asset(f"https://drive.google.com/drive/folders/{_AFOLDER}")
        assert len(a["children"]) == drive._ASSET_MAX_CHILDREN, len(a["children"])
        assert a["truncated"] is True
    finally:
        _restore(); os.environ.pop("DRIVE_ALLOWED_ROOTS", None)
    print("  ok: folder over the cap -> children capped, truncated True")


def test_resolve_asset_out_of_root_link_only():
    os.environ["DRIVE_ALLOWED_ROOTS"] = _AROOT
    sess = _use_asset(_AssetSession({
        _AFILE: {"name": "x.mp4", "mimeType": "video/mp4", "hasThumbnail": True,
                 "thumbnailLink": "https://thumb/" + _AFILE, "parents": ["OTHERparent01"]},
        "OTHERparent01": {"parents": []},  # a real parent, NOT under the allowed root
    }))
    try:
        a = drive.resolve_asset(f"https://drive.google.com/file/d/{_AFILE}/view")
        assert a["in_allowed_roots"] is False and a["error"] is None, a  # link-only, NOT an error
        assert a["children"] is None and a["has_thumbnail"] is False    # no listing / thumb fetch
        assert drive.DRIVE_LIST_URL not in sess.calls, "must not list an out-of-root item"
    finally:
        _restore(); os.environ.pop("DRIVE_ALLOWED_ROOTS", None)
    print("  ok: out-of-root -> link-only (no error, no listing/thumb fetch)")


def test_resolve_asset_404_is_honest_error():
    _use_asset(_AssetSession({}))  # every id -> 404
    try:
        a = drive.resolve_asset(f"https://drive.google.com/file/d/{_AFILE}/view")
        assert a["error"] and "not found" in a["error"].lower(), a
        assert a["children"] is None and a["has_thumbnail"] is False
    finally:
        _restore()
    print("  ok: 404 -> honest error (not a silent blank)")


def test_fetch_thumbnail_in_root_returns_bytes():
    os.environ["DRIVE_ALLOWED_ROOTS"] = _AROOT
    _use_asset(_AssetSession(
        {_AFILE: {"thumbnailLink": "https://thumb/" + _AFILE, "parents": [_AROOT]}},
        thumb=b"PNGDATA", ctype="image/png"))
    try:
        got = drive.fetch_thumbnail(_AFILE)
        assert got is not None and got[0] == b"PNGDATA" and got[1] == "image/png", got
    finally:
        _restore(); os.environ.pop("DRIVE_ALLOWED_ROOTS", None)
    print("  ok: fetch_thumbnail in-root -> (bytes, content-type)")


def test_fetch_thumbnail_out_of_root_declines():
    os.environ["DRIVE_ALLOWED_ROOTS"] = _AROOT
    _use_asset(_AssetSession({
        _AFILE: {"thumbnailLink": "https://thumb/" + _AFILE, "parents": ["OTHER"]},
        "OTHER": {"parents": []},
    }))
    try:
        assert drive.fetch_thumbnail(_AFILE) is None, "out-of-root file must not proxy a thumbnail"
    finally:
        _restore(); os.environ.pop("DRIVE_ALLOWED_ROOTS", None)
    print("  ok: fetch_thumbnail out-of-root -> None (allowlist gate holds)")


def test_fetch_thumbnail_none_when_no_link_or_unconfigured():
    os.environ.pop("DRIVE_ALLOWED_ROOTS", None)
    _use_asset(_AssetSession({_AFILE: {"parents": []}}))  # no thumbnailLink
    try:
        assert drive.fetch_thumbnail(_AFILE) is None
    finally:
        _restore()
    assert drive.fetch_thumbnail(_AFILE) is None  # unconfigured baseline
    print("  ok: fetch_thumbnail -> None when no thumbnailLink / not configured")


def test_fetch_thumbnail_size_rewrites_suffix():
    os.environ.pop("DRIVE_ALLOWED_ROOTS", None)
    sess = _use_asset(_AssetSession(
        {_AFILE: {"thumbnailLink": "https://thumb/" + _AFILE + "=s220", "parents": []}}))
    try:
        drive.fetch_thumbnail(_AFILE, size=640)
        assert any("=s640" in c for c in sess.calls), sess.calls
    finally:
        _restore()
    print("  ok: size rewrites Drive's =sNNN suffix for a larger preview")


def main() -> int:
    tests = [
        test_extract_file_id_shapes, test_classify_url, test_unconfigured_degrades,
        test_configured_resolves_owner, test_configured_folder_mimetype,
        test_configured_404_share_error, test_configured_bad_url_no_id,
        test_auth_mode_default_and_switch, test_oauth_available_requires_token,
        test_service_account_mode_intact,
        test_allowlist_in_root_resolves, test_allowlist_out_of_root_declines_to_manual,
        test_allowlist_unset_is_unrestricted,
        test_resolve_asset_unconfigured_link_only, test_resolve_asset_file_in_root,
        test_resolve_asset_folder_lists_children, test_resolve_asset_folder_truncates_over_cap,
        test_resolve_asset_out_of_root_link_only, test_resolve_asset_404_is_honest_error,
        test_fetch_thumbnail_in_root_returns_bytes, test_fetch_thumbnail_out_of_root_declines,
        test_fetch_thumbnail_none_when_no_link_or_unconfigured, test_fetch_thumbnail_size_rewrites_suffix,
    ]
    failed = 0
    for fn in tests:
        print(f"\n{fn.__name__}:")
        try:
            fn()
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
