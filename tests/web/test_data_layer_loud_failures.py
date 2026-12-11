"""Regression net for the ui-next data layer's failure loudness (web/ui-next/data.js).

THE SILENT-CLICK HOLE (watched-draft report 2026-08-10, IG-origin -> FB-target
create): postJSON parsed a 200 response, swallowed the JSON parse failure, and
returned null. doCreate then setResult(null) — which renders NOTHING: no result
card, no error banner, the Create button re-arms. To the operator the click was
a dead no-op. The trigger is any 200 whose body is not JSON — an auth
interstitial (Cloudflare Access / OAuth re-login) or a proxy page — and the
dangerous variant is a create that DID land server-side whose response got
replaced: a blind retry mints a duplicate ticket.

These pins parse data.js statically (no JS runtime in the suite) and prove:
  1. postJSON cannot return null on an OK response — the parse failure throws.
  2. The thrown message tells the operator the two things they need: re-auth,
     and CHECK CLICKUP BEFORE RETRYING (the duplicate-mint warning).
  3. The error is machine-taggable (e.nonJson) so screens can special-case it.

No pytest. Run directly:
    ./.venv/bin/python tests/web/test_data_layer_loud_failures.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
DATA = (ROOT / "web" / "ui-next" / "data.js").read_text(encoding="utf-8")


def _post_json_body() -> str:
    m = re.search(r"async function postJSON\((.*?)\n  \}", DATA, flags=re.S)
    assert m, "postJSON not found in data.js"
    return m.group(0)


def test_ok_non_json_throws_instead_of_returning_null():
    body = _post_json_body()
    # The old hole: `let data = null; try { data = await res.json() } catch {}`
    # then `return data` with no parsed-check — pin its absence by requiring
    # the parsed guard between the ok-check and the return.
    assert re.search(r"if \(!parsed \|\| data === null\)", body), (
        "postJSON must guard the OK path against an unparseable/empty body — "
        "returning null there is the silent-click hole (2026-08-10): "
        "setResult(null) renders nothing and the operator sees a dead button")
    guard = body.split("if (!parsed || data === null)", 1)[1]
    assert "throw e" in guard.split("return data", 1)[0], (
        "the non-JSON-200 guard must THROW, not return — a null return is "
        "exactly the silent no-op being pinned out")


def test_non_json_message_carries_reauth_and_duplicate_warning():
    body = _post_json_body()
    for needle, why in [
        ("sign-in redirect", "name the likely cause (auth interstitial)"),
        ("CHECK CLICKUP FIRST", "the create may have landed server-side"),
        ("duplicate", "a blind retry can mint a second real ticket"),
    ]:
        assert needle in body, (
            f"non-JSON-200 error message must {why} — missing {needle!r}")


def test_error_is_machine_taggable():
    body = _post_json_body()
    assert "e.nonJson = true" in body, (
        "the non-JSON error must carry e.nonJson so screens can special-case "
        "auth-shaped failures without string-matching the message")


def test_non_ok_message_never_empty():
    """The SECOND silent path (live 502, 2026-08-10 20:40Z): on !res.ok with an
    unparseable body (Cloudflare's branded 502 page) and HTTP/2's empty
    statusText, the old message chain ended at `|| res.statusText` — Error("")
    — and the falsy err rendered NO banner. The chain must bottom out at a
    non-empty status-numbered fallback, and the unreadable-body variant must
    carry the check-ClickUp-before-retrying instruction."""
    body = _post_json_body()
    assert "the server failed (HTTP ${res.status})" in body, (
        "non-ok messages must bottom out at a non-empty HTTP-status fallback — "
        "res.statusText is EMPTY on HTTP/2, and Error('') renders no banner")
    assert re.search(r"!parsed \? unreadable", body), (
        "an unreadable error body must select the instruction-carrying message "
        "even when statusText is present")
    assert "check ClickUp for the" in body and "duplicate" in body, (
        "the unreadable-error message must warn that the create may have "
        "landed — a blind retry can mint a duplicate ticket")


def main() -> int:
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  PASS: {name}")
            except AssertionError as exc:
                failures += 1
                print(f"  FAIL: {name}\n    {exc}")
    print("ALL PASSED" if not failures else f"{failures} FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
