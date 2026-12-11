"""matcher/air_client.py — the wire to A.I.R.'s matcher, and the rule that there
is no other scorer in this repo.

Two things are pinned here:

  1. THE WIRE FAILS LOUD. No config -> an error naming the variables. A non-200,
     a non-JSON body, a result count that does not match the pairs sent, or an
     answer without A.I.R.'s served constants -> an error. Never a partial or
     empty result that a caller could mistake for "nothing matched".

  2. THERE IS NO SCORER HERE. matcher/air_scoring.py was a transcription of
     A.I.R.'s composite and drifted on every pin it carried. It is deleted, and
     this test walks every module in the repo refusing any function that would
     bring the maths back. Pulse sits DOWNSTREAM of A.I.R.'s matcher by
     construction, not by discipline.

No network, no pytest.

    python3 tests/matcher/test_air_client.py
"""
from __future__ import annotations

import ast
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

from matcher import air_client as AC  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


def raises(fn):
    try:
        fn()
    except AC.AirScorerError as exc:
        return str(exc)
    return None


PAIR = [{"a": {"fields": {"caption": "patience compounds slowly over years"}}, "b": None}]

# ---------------------------------------------------------------------------
print("CONFIG — a misconfigured deploy fails on the first call, naming the fix:")
for v in ("AIR_INTERNAL_TOKEN", "AIR_CF_ACCESS_CLIENT_ID", "AIR_CF_ACCESS_CLIENT_SECRET",
          "AIR_BASE_URL"):
    os.environ.pop(v, None)
msg = raises(lambda: AC.score_pairs(PAIR))
check("nothing set -> error", msg is not None, True)
check("...naming every missing variable",
      all(n in (msg or "") for n in ("AIR_INTERNAL_TOKEN", "AIR_CF_ACCESS_CLIENT_ID",
                                     "AIR_CF_ACCESS_CLIENT_SECRET")), True)
os.environ["AIR_INTERNAL_TOKEN"] = "t0k"
os.environ["AIR_CF_ACCESS_CLIENT_ID"] = "cf-id"
os.environ["AIR_CF_ACCESS_CLIENT_SECRET"] = "cf-secret"
check("the base URL defaults to production", AC.config()["url"],
      "https://air.agency.app/api/internal/matcher/score")
os.environ["AIR_BASE_URL"] = "https://air.example.test/"
check("...and can be pointed elsewhere (trailing slash tolerated)", AC.config()["url"],
      "https://air.example.test/api/internal/matcher/score")

# ---------------------------------------------------------------------------
print()
print("THE REQUEST — what A.I.R. receives:")
sent: dict = {}


class _Resp:
    def __init__(self, status, body=None, text=""):
        self.status_code = status
        self._body = body
        self.text = text

    def json(self):
        if self._body is None:
            raise ValueError("not json")
        return self._body


def _post(url, json=None, headers=None, timeout=None):
    sent.update(url=url, json=json, headers=headers, timeout=timeout)
    return _post.reply


_post.reply = _Resp(200, {"ok": True, "results": [{"a": {}}], "tau": 0.8,
                          "min_caption_tokens": 3, "model_version": "cal-logit-v1#160"})
requests.post, _real_post = _post, requests.post
try:
    body = AC.score_pairs(PAIR)
    check("POSTed to the score path", sent["url"], "https://air.example.test/api/internal/matcher/score")
    check("the pairs travel verbatim under `pairs`", sent["json"], {"pairs": PAIR})
    check("A.I.R.'s shared secret rides in X-Internal-Token", sent["headers"]["X-Internal-Token"], "t0k")
    check("...and the Cloudflare Access service token pair, because A.I.R. sits behind Access",
          (sent["headers"]["CF-Access-Client-Id"], sent["headers"]["CF-Access-Client-Secret"]),
          ("cf-id", "cf-secret"))
    check("a bounded timeout — a hung scorer must not hang the nightly run", sent["timeout"], AC.TIMEOUT_SECS)
    check("a good answer comes back verbatim", body["model_version"], "cal-logit-v1#160")

    print()
    print("THE ANSWER — off-contract is an error, never a partial result:")
    _post.reply = _Resp(403, text='{"error":"unauthorized"}')
    check("a non-200 is raised with the status and body", "403" in (raises(lambda: AC.score_pairs(PAIR)) or ""), True)
    _post.reply = _Resp(200, None, "<html>cloudflare login</html>")
    check("a non-JSON body (an Access login page, say) is raised",
          "non-JSON" in (raises(lambda: AC.score_pairs(PAIR)) or ""), True)
    _post.reply = _Resp(200, {"ok": True, "results": [], "tau": 0.8, "min_caption_tokens": 3})
    check("fewer results than pairs is raised — a dropped pair must never read as 'no match'",
          "off-contract" in (raises(lambda: AC.score_pairs(PAIR)) or ""), True)
    _post.reply = _Resp(200, {"ok": False, "results": [{}], "tau": 0.8, "min_caption_tokens": 3})
    check("ok=false is raised", "off-contract" in (raises(lambda: AC.score_pairs(PAIR)) or ""), True)
    _post.reply = _Resp(200, {"ok": True, "results": [{}], "min_caption_tokens": 3})
    check("an answer without A.I.R.'s served `tau` is raised — the band lives THERE",
          "`tau`" in (raises(lambda: AC.score_pairs(PAIR)) or ""), True)
    check("an empty batch is refused before any request", "no pairs" in (raises(lambda: AC.score_pairs([])) or ""), True)
    check("...and so is one over A.I.R.'s limit",
          "exceeds" in (raises(lambda: AC.score_pairs(PAIR * (AC.MAX_PAIRS + 1))) or ""), True)

    def _boom(*a, **k):
        raise requests.ConnectionError("refused")
    requests.post = _boom
    check("a network failure is raised as unreachable, not swallowed",
          "unreachable" in (raises(lambda: AC.score_pairs(PAIR)) or ""), True)
finally:
    requests.post = _real_post

# ---------------------------------------------------------------------------
print()
print("NO SECOND SCORER — every module in the repo, by AST, not by grep:")
FORBIDDEN = {
    # A.I.R.'s scorer surface. Any of these defined here is a transcription.
    "composite_similarity", "unified_confidence", "caption_containment",
    "normalize_caption", "hashtag_bonus", "time_proximity_bonus", "duration_bonus",
    "length_similarity_bonus", "structured_tags", "parse_stored_tag_column",
    "extract_hashtags", "specific_tokens", "is_candidate", "predict_row",
}
offenders = []
for path in sorted(ROOT.rglob("*.py")):
    rel = path.relative_to(ROOT)
    if rel.parts[0] in (".venv", "node_modules", "graphify-out") or rel.parts[0] == "tests":
        continue
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(rel))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in FORBIDDEN:
            offenders.append(f"{rel}:{node.lineno} def {node.name}")
check("no module defines any of A.I.R.'s scoring functions", offenders, [])
check("the transcription is gone", (ROOT / "matcher" / "air_scoring.py").exists(), False)
check("and nothing imports it",
      [str(p.relative_to(ROOT)) for p in ROOT.rglob("*.py")
       if p.relative_to(ROOT).parts[0] not in (".venv", "node_modules", "tests")
       and "import air_scoring" in p.read_text(encoding="utf-8")], [])
check("the fake used by the tests is not importable by the app (it lives under tests/)",
      (ROOT / "matcher" / "fake_air.py").exists(), False)

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)
