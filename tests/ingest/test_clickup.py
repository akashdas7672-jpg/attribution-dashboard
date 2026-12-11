"""Synthetic-fixture verification for ingest/clickup.py comment Drive-link resolution.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_clickup.py

These are pure-function tests (no DB writes) for the comment tier of the drive-link
resolver. They pin the fix for the dominant real-world shape: live ClickUp delivers a
Drive link as a `link_mention` fragment (full https url) plus a SCHEME-STRIPPED copy in
`comment_text` ("drive.google.com/..."). The old href-only flattener read neither, so
`find_drive_link_in_comments()` returned None for "Final asset: <drive link>" drops.
Covers:
  1. link_mention comment -> resolves (THE regression guard)
  2. doc_mention / bookmark fragment urls -> resolve
  3. scheme-stripped comment_text WITHOUT a fragment -> resolves
  4. file link preferred over folder, regardless of recency
  5. most-recent comment wins within the preferred kind
  6. text-only / non-Drive link_mention -> None (abstain)
  7. resolve_drive_link end-to-end: empty field+description -> ('...', 'comment')
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

# Set env BEFORE importing clickup/db (load_dotenv won't override pre-set vars) so the
# test stays hermetic and never touches the real attribution.db or real credentials.
_TMP = tempfile.mkdtemp(prefix="clickup_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test_attribution.db")
os.environ.setdefault("CLICKUP_API_TOKEN", "test-token")
os.environ.setdefault("CLICKUP_WORKSPACE_ID", "9999")
os.environ.setdefault("CLICKUP_PLATFORMS_FOLDER_ID", "8888")

from ingest import clickup  # noqa: E402

# Realistic Drive URLs (ids long enough for parse_drive_file_id's 10+ char rule).
FILE_URL = "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456/view"
FILE_URL_2 = "https://drive.google.com/file/d/1ZyXwVuTsRqPoNmLkJiHgFeDcBa9876543/view"
FOLDER_URL = "https://drive.google.com/drive/folders/1NbVcYrSzKkWlTpSzOcCipwvc"
DOCS_URL = "https://docs.google.com/document/d/1XhMmPcFoMrIeNrIwNlVmHeCfe/edit"


# --------------------------------------------------------------------------- #
# Fixtures — ClickUp-shaped comment (matches tests/ingest/test_attribute.comment())
# --------------------------------------------------------------------------- #
def comment(*, drive_url=None, mention_key="link_mention", attachment=False,
            text="", date="1000", scheme_stripped_only=False):
    """Build a ClickUp-shaped comment as the live API delivers it (confirmed via recon):
    a Drive link arrives as a `link_mention` fragment whose url is the FULL https link,
    while `comment_text` carries the SAME url SCHEME-STRIPPED.

    - mention_key exercises doc_mention / bookmark in place of link_mention.
    - scheme_stripped_only drops the fragment to simulate a comment that ONLY has the
      scheme-stripped url in comment_text (no mention fragment at all)."""
    frags = []
    if text:
        frags.append({"text": text, "attributes": {}})
    if drive_url and not scheme_stripped_only:
        frags.append({"type": mention_key, mention_key: {"url": drive_url}, "text": ""})
    if attachment:
        frags.append({"type": "image", "text": ""})
    ctext = text + ((" " + drive_url.replace("https://", "")) if drive_url else "")
    return {"id": f"c{date}", "comment": frags, "comment_text": ctext, "date": date}


class FakeClient:
    """Offline stand-in for resolve_drive_link's description+comment tiers: a task has
    no rich markdown description, and comments come from a fixed map."""

    def __init__(self, comments=None):
        self._comments = comments or []

    def get_task(self, task_id):
        return {}

    def get_task_comments(self, task_id):
        return self._comments


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #
def test_link_mention_comment_resolves():
    # THE regression guard: an editor drops "Final asset: <drive link>" as a
    # link_mention (no attributes.link href). The old flattener missed it entirely.
    c = comment(text="Final asset: ", drive_url=FILE_URL)
    assert clickup.find_drive_link_in_comments([c]) == FILE_URL
    print("  ok: link_mention 'Final asset:' comment resolves (was None before fix)")


def test_doc_mention_and_bookmark_resolve():
    doc = comment(drive_url=DOCS_URL, mention_key="doc_mention")
    bm = comment(drive_url=FOLDER_URL, mention_key="bookmark")
    assert clickup.find_drive_link_in_comments([doc]) == DOCS_URL
    assert clickup.find_drive_link_in_comments([bm]) == FOLDER_URL
    print("  ok: doc_mention and bookmark fragment urls resolve")


def test_scheme_stripped_comment_text_only_resolves():
    # No mention fragment at all — only the scheme-stripped url survives in comment_text.
    c = comment(drive_url=FILE_URL, scheme_stripped_only=True)
    assert not c["comment"], "fixture sanity: this comment carries no fragment"
    assert clickup.find_drive_link_in_comments([c]) == FILE_URL.replace("https://", "")
    print("  ok: scheme-stripped comment_text (no fragment) resolves")


def test_file_preferred_over_folder_regardless_of_recency():
    folder_new = comment(drive_url=FOLDER_URL, date="2000")   # newer, but a folder
    file_old = comment(drive_url=FILE_URL, date="1000")       # older, but a file
    assert clickup.find_drive_link_in_comments([folder_new, file_old]) == FILE_URL
    print("  ok: a file link beats a newer folder link")


def test_most_recent_wins_within_kind():
    a = comment(drive_url=FILE_URL, date="1000")
    b = comment(drive_url=FILE_URL_2, date="2000")
    assert clickup.find_drive_link_in_comments([a, b]) == FILE_URL_2
    print("  ok: among file links, the most recent comment wins")


def test_text_only_and_non_drive_abstain():
    text_only = comment(text="looks great, ship it")
    youtube = comment(text="ref: ", drive_url="https://www.youtube.com/watch?v=abcdEFGH")
    assert clickup.find_drive_link_in_comments([text_only]) is None
    assert clickup.find_drive_link_in_comments([youtube]) is None
    assert clickup.find_drive_link_in_comments([]) is None
    print("  ok: text-only / non-Drive link_mention / empty -> None")


def test_resolve_drive_link_comment_tier_end_to_end():
    # Field (custom_fields=[]) and description (FakeClient.get_task -> {}) both empty,
    # so resolution must fall through to the comment tier and tag the source 'comment'.
    task = {"id": "T1", "custom_fields": []}
    client = FakeClient([comment(text="Final asset: ", drive_url=FILE_URL)])
    assert clickup.resolve_drive_link(task, client) == (FILE_URL, "comment")
    # No drive anywhere -> (None, None).
    assert clickup.resolve_drive_link({"id": "T2", "custom_fields": []},
                                      FakeClient([comment(text="no asset here")])) == (None, None)
    print("  ok: resolve_drive_link falls through field+description -> ('...', 'comment')")


# --------------------------------------------------------------------------- #
# Hang-fix: (connect, read) timeout + _get network-retry + per-ticket skip contract
# --------------------------------------------------------------------------- #
def test_client_default_timeout_is_connect_read_tuple():
    c = clickup.ClickUpClient("tok")
    assert c._timeout == (10, 30), c._timeout  # (connect, read) — no single call hangs forever
    print("  ok: ClickUpClient defaults to a (connect, read) timeout tuple")


class _FakeResp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload if payload is not None else {"ok": True}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


class _FlakySession:
    """A fake requests.Session whose .get raises a network stall `fail_times`, then 200s."""

    def __init__(self, fail_times):
        self.fail_times = fail_times
        self.calls = 0

    def get(self, url, params=None, timeout=None):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise requests.exceptions.ReadTimeout("simulated stalled read")
        return _FakeResp()


def _no_sleep():
    """Patch clickup.time.sleep so retry backoff doesn't actually wait; returns a restore fn."""
    orig = clickup.time.sleep
    clickup.time.sleep = lambda *_a, **_k: None
    return lambda: setattr(clickup.time, "sleep", orig)


def test_get_retries_network_stall_then_succeeds():
    c = clickup.ClickUpClient("tok")
    c._session = _FlakySession(fail_times=2)  # 2 stalls, then success
    restore = _no_sleep()
    try:
        out = c._get("/task/1")
    finally:
        restore()
    assert out == {"ok": True} and c._session.calls == 3, c._session.calls
    print("  ok: _get retries a stalled call (2x) then succeeds")


def test_get_gives_up_after_repeated_stalls():
    c = clickup.ClickUpClient("tok")
    c._session = _FlakySession(fail_times=99)  # never recovers
    restore = _no_sleep()
    raised = False
    try:
        c._get("/task/1")
    except requests.exceptions.RequestException:
        raised = True
    finally:
        restore()
    assert raised, "a persistent stall must RAISE (so the run can skip the ticket), never hang"
    assert c._session.calls == 3, c._session.calls  # 1 try + 2 retries, then give up
    print("  ok: _get gives up after 2 retries (raises, never hangs)")


def test_resolve_drive_link_surfaces_stalled_get_task():
    # run() catches RequestException around resolve_drive_link and skips the ticket; confirm a
    # stalled get_task surfaces as a RequestException (the caught type), not a silent hang.
    class StallClient:
        def get_task(self, task_id):
            raise requests.exceptions.ReadTimeout("simulated stall in get_task")

        def get_task_comments(self, task_id):
            return []

    task = {"id": "T1", "name": "x", "custom_fields": [],
            "markdown_description": "", "text_content": "", "description": ""}
    raised = False
    try:
        clickup.resolve_drive_link(task, StallClient())
    except requests.exceptions.RequestException:
        raised = True
    assert raised, "a stalled get_task must raise RequestException so run() can skip the ticket"
    print("  ok: resolve_drive_link surfaces a stalled get_task as RequestException (skippable)")


def main() -> int:
    tests = [
        test_link_mention_comment_resolves,
        test_doc_mention_and_bookmark_resolve,
        test_scheme_stripped_comment_text_only_resolves,
        test_file_preferred_over_folder_regardless_of_recency,
        test_most_recent_wins_within_kind,
        test_text_only_and_non_drive_abstain,
        test_resolve_drive_link_comment_tier_end_to_end,
        test_client_default_timeout_is_connect_read_tuple,
        test_get_retries_network_stall_then_succeeds,
        test_get_gives_up_after_repeated_stalls,
        test_resolve_drive_link_surfaces_stalled_get_task,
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
    print("\n" + "=" * 50)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
