"""matcher/air_client — transient transport failures get a bounded retry.

On 2026-09-30 a 100-ticket suggest_links pass died on its first call with

    A.I.R. answered 525: {"title":"Error 525: SSL handshake failed", ...}

while A.I.R. itself was healthy — three probes seconds later all returned 200.
525 is a Cloudflare ORIGIN-error code: the edge could not complete a handshake
with the origin. Nothing was wrong with the request, the credentials, or A.I.R.

There was no retry, so one blip ended the run. suggest_links makes roughly a
thousand of these calls over an hour, which makes "one blip ends it" close to
"it does not finish", and the nightly sync marks the source failed.

What is pinned here:
  * connection errors, 429 and every 5xx (including Cloudflare's 520-527) are
    retried, bounded;
  * 4xx is NOT retried — deterministic answers do not improve on repetition,
    and retrying auth failures just delays an honest error;
  * an off-contract 200 is NOT retried — that is a real disagreement with A.I.R.
    and must surface immediately;
  * the error raised after exhausting attempts still names the last status.

Retrying is only safe because the endpoint is READ-ONLY: A.I.R.'s matcher scores
and returns, writing nothing, so a duplicate request cannot double-apply.

No network, no pytest.

    ./.venv/bin/python tests/matcher/test_air_client_retry.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("AIR_BASE_URL", "https://air.example.test")
os.environ.setdefault("AIR_INTERNAL_TOKEN", "t")
os.environ.setdefault("AIR_CF_ACCESS_CLIENT_ID", "cid")
os.environ.setdefault("AIR_CF_ACCESS_CLIENT_SECRET", "csec")

from matcher import air_client as AC  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


class _Resp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body if body is not None else {
            "ok": True, "results": [], "tau": 0.8, "min_caption_tokens": 3}
        self.text = str(self._body)

    def json(self):
        return self._body


def _install(sequence):
    """Replace requests.post with a scripted sequence; count the calls."""
    calls = {"n": 0}

    def fake_post(url, json=None, headers=None, timeout=None):
        i = calls["n"]
        calls["n"] += 1
        item = sequence[min(i, len(sequence) - 1)]
        if isinstance(item, Exception):
            raise item
        return item

    AC.requests.post = fake_post          # type: ignore[assignment]
    AC.time.sleep = lambda *_: None       # type: ignore[assignment]
    return calls


_orig_post, _orig_sleep = AC.requests.post, AC.time.sleep

print("transient statuses are retried")
for status in (525, 502, 503, 504, 500, 429):
    calls = _install([_Resp(status), _Resp(200)])
    try:
        AC._post_body({"a": 1}, expected=None)
        ok = True
    except AC.AirScorerError:
        ok = False
    check(f"{status} retried then succeeded", (ok, calls["n"]), (True, 2))

print("connection errors are retried")
import requests as _rq  # noqa: E402
calls = _install([_rq.ConnectionError("boom"), _Resp(200)])
try:
    AC._post_body({"a": 1}, expected=None)
    ok = True
except AC.AirScorerError:
    ok = False
check("ConnectionError retried then succeeded", (ok, calls["n"]), (True, 2))

print("deterministic failures are NOT retried")
for status in (400, 401, 403, 404, 422):
    calls = _install([_Resp(status)])
    try:
        AC._post_body({"a": 1}, expected=None)
        raised = False
    except AC.AirScorerError:
        raised = True
    check(f"{status} raised on the first call", (raised, calls["n"]), (True, 1))

print("off-contract 200 is not retried")
calls = _install([_Resp(200, {"ok": False, "results": None})])
try:
    AC._post_body({"a": 1}, expected=None)
    raised = False
except AC.AirScorerError:
    raised = True
check("off-contract surfaces immediately", (raised, calls["n"]), (True, 1))

print("retries are bounded")
calls = _install([_Resp(525)])
try:
    AC._post_body({"a": 1}, expected=None)
    msg = ""
except AC.AirScorerError as e:
    msg = str(e)
check("gives up after _RETRY_ATTEMPTS", calls["n"], AC._RETRY_ATTEMPTS)
check("final error still names the status", "525" in msg, True)

AC.requests.post, AC.time.sleep = _orig_post, _orig_sleep
print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)
