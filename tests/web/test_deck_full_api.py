"""Tests for web/deck_full_api.py — the wire from the app to the full deck.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_deck_full_api.py

Everything this file guards is about the difference between a deck that was MADE and a deck
that was CHECKED, and about failing before anything exists rather than half-way through:

  1. PREVIEW — GET /api/deck/full assembles without a platform, and the honesty text it shows
     is the assembler's own string BYTE FOR BYTE. The screen and the slide must not be able
     to word the deck's coverage differently; one source or it drifts.
  2. PREFLIGHT — a missing DECK_FULL_TEMPLATE_ID or missing Drive auth is a 503 that NAMES the
     missing thing, raised BEFORE any job is registered. No job, no copy, no orphaned Drive
     file, no half-generated deck.
  3. READ-BACK IS LOAD-BEARING — `generate_full_deck()` does not verify; this module does. A
     deck whose read-back disagrees with the assembler on even one token FAILS the job, and
     its URL rides in the error so the orphan can be deleted rather than hunted.
  4. THE MASTER IS NEVER WRITTEN — the template id may appear in exactly one request, the
     `drive.files.copy` that clones it. Any batchUpdate against it would be a write to the
     team's template-of-record.
  5. JOB WIRING — POST returns a job_id on the SAME registry the per-platform deck uses, and
     GET /api/deck/generate/status resolves it to the verified result.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="deck_full_api_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
# Never inherit the developer's real template id into a test run.
os.environ.pop("DECK_FULL_TEMPLATE_ID", None)
# Generated decks are parented into the shared team folder (web/deck_parent.py); the
# endpoint's presence preflight needs a value, and the build itself is stubbed below.
os.environ["DECK_PARENT_FOLDER_ID"] = "shared_folder_test_123"

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from ingest import drive  # noqa: E402
from web import api  # noqa: E402 — importing registers the routes via attach()
from web import deck_full as full  # noqa: E402
from web import deck_full_api as dfa  # noqa: E402
from web import deck_full_generate as gen  # noqa: E402
from web import deck_full_template as tpl  # noqa: E402
from web import deck_threads_x as tx  # noqa: E402
from web import deckjob  # noqa: E402

client = TestClient(api.app)

TEMPLATE_ID = "TEMPLATE-OF-RECORD-DO-NOT-WRITE"

_fails: list[str] = []


def check(cond, msg):
    if cond:
        print(f"  ok   {msg}")
    else:
        print(f"  FAIL {msg}")
        _fails.append(msg)


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


# --------------------------------------------------------------------------- #
# A Slides stub that can be told to render the deck correctly — or to get one box wrong.
# --------------------------------------------------------------------------- #
def verified_payload(tokens: dict[str, str], corrupt: dict[str, str] | None = None) -> dict:
    """A presentations.get body in which every token renders at ITS OWN slot address.

    Built from `tpl.slots()` and the EFFECTIVE text (the assembler's value, or its marked
    truncation), which is exactly what `verify()` compares against. `corrupt` overrides
    individual tokens' rendered text, which is how a wrong-value deck is simulated.
    """
    want, _ = gen.effective_tokens(tokens)
    want = dict(want)
    want.update(corrupt or {})
    slots = tpl.slots()
    shapes: dict[str, str] = {}
    tables: dict[str, dict[tuple, str]] = {}
    for token, slot in slots.items():
        text = want.get(token, "")
        if slot["cell"] is None:
            shapes[slot["object_id"]] = text
        else:
            tables.setdefault(slot["object_id"], {})[tuple(slot["cell"])] = text

    els = [{"objectId": oid, "shape": {"text": {"textElements": [{"textRun": {"content": t}}]}}}
           for oid, t in shapes.items()]
    for tid, cells in tables.items():
        rows = max(r for r, _ in cells) + 1
        cols = max(c for _, c in cells) + 1
        els.append({"objectId": tid, "table": {"tableRows": [
            {"tableCells": [{"text": {"textElements": [
                {"textRun": {"content": cells.get((r, c), "")}}]}} for c in range(cols)]}
            for r in range(rows)]}})
    return {"title": "generated", "slides": [{"objectId": "p1", "pageElements": els}]}


class FakeSession:
    """Records every request so the test can prove what was and was not written."""

    def __init__(self, payload: dict):
        self.payload = payload
        self.posts: list[tuple[str, dict]] = []
        self.gets: list[str] = []

    class _R:
        def __init__(self, code, body):
            self.status_code, self._b, self.text = code, body, json.dumps(body)

        def json(self):
            return self._b

    def post(self, url, **kw):
        body = kw.get("json", {}) or {}
        self.posts.append((url, body))
        if "/copy" in url:
            return self._R(200, {"id": "GENERATED-COPY-ID"})
        reqs = body.get("requests", [])
        return self._R(200, {"replies": [
            {"replaceAllText": {"occurrencesChanged": 1}} if "replaceAllText" in r else {}
            for r in reqs]})

    def get(self, url, **kw):
        self.gets.append(url)
        if "shared_folder_test_123" in url:
            return self._R(200, {"id": "shared_folder_test_123",
                                 "mimeType": "application/vnd.google-apps.folder",
                                 "trashed": False,
                                 "capabilities": {"canAddChildren": True}})
        return self._R(200, self.payload)


def assembled_tokens() -> dict[str, str]:
    with api.db_conn() as conn:
        return dfa._assemble_full(conn, api, None)["tokens"]


def assembled() -> dict:
    with api.db_conn() as conn:
        return dfa._assemble_full(conn, api, None)


# --------------------------------------------------------------------------- #
# 1. Preview — no platform, and the honesty text is the assembler's, verbatim
# --------------------------------------------------------------------------- #
def test_preview():
    print("\n[1] GET /api/deck/full — the pre-generate check")
    r = client.get("/api/deck/full")
    check(r.status_code == 200, f"200 on an empty-but-migrated DB (got {r.status_code})")
    p = r.json()

    check(p["deck"] == "full", "identifies itself as the full deck")
    check(p["platforms"] == ["linkedin", "threads", "x"],
          "covers three platforms by construction — no platform parameter exists")
    check(p["slide_count"] == len(full.slide_plan()),
          f"slide_count is the plan's own length ({p['slide_count']})")
    check(p["token_count"] == len(full.token_spec()),
          f"token_count is the spec's own length ({p['token_count']})")

    # THE RIDER: one source for honesty text. The panel renders the assembler's string, and
    # a re-worded or re-formatted copy anywhere would be a second source that can drift.
    check(p["coverage_statement"] == tx.COVERAGE_STATEMENT,
          "coverage_statement is BYTE-IDENTICAL to deck_threads_x.COVERAGE_STATEMENT")
    check(p["coverage_statement"] == assembled()["coverage_statement"],
          "...and identical to what the assembler hands the generator for the title slide")

    # The payload is the preview's, not a dump: `sections` is the two section modules' entire
    # internal state and has no business crossing the wire.
    check("sections" not in p, "the heavyweight `sections` payload is not shipped to the UI")
    check(isinstance(p["notes"], list) and isinstance(p["warnings"], list),
          "notes and warnings ride as the assembler's own lists")
    check(p["week"] in p["weeks"], "the resolved week is one of the selectable weeks")
    check(p["week_range"] and p["week_start"] and p["week_end"], "the week range is stated")

    # A week the assembler does not offer falls back to its default rather than 500ing, and
    # the payload REPORTS which week it actually used.
    r2 = client.get("/api/deck/full", params={"week": "1999-W01"})
    check(r2.status_code == 200 and r2.json()["week"] == p["default_week"],
          "an unofferable week resolves to the default and says so in `week`")


# --------------------------------------------------------------------------- #
# 2. Preflight — fail BEFORE a job exists, and name the missing thing
# --------------------------------------------------------------------------- #
def test_preflight():
    print("\n[2] preflight — no job, no copy, no orphan")
    deckjob._reset_for_tests()
    # Deck generation needs WRITE capability, which only OAuth can grant — a
    # service account can read Drive but cannot carry the Slides scopes. Stub the
    # write probe, not the read one (ingest/drive.drive_write_available).
    real_available = drive.drive_write_available

    # (a) No template id. Drive is available, so the ONLY thing wrong is the variable.
    os.environ.pop("DECK_FULL_TEMPLATE_ID", None)
    drive.drive_write_available = lambda: True
    try:
        r = client.post("/api/deck/full/generate")
        check(r.status_code == 503, f"unset DECK_FULL_TEMPLATE_ID -> 503 (got {r.status_code})")
        check("DECK_FULL_TEMPLATE_ID" in r.json()["detail"],
              "...and the 503 NAMES the missing variable")
        check(len(deckjob._jobs) == 0, "...and NO job was registered")

        # (b) A blank/whitespace value is not a configured template.
        os.environ["DECK_FULL_TEMPLATE_ID"] = "   "
        r = client.post("/api/deck/full/generate")
        check(r.status_code == 503 and "DECK_FULL_TEMPLATE_ID" in r.json()["detail"],
              "a whitespace-only value is treated as unset, not as an id")
        check(len(deckjob._jobs) == 0, "...still no job")

        # (c) Template configured, but no write-capable Drive auth.
        os.environ["DECK_FULL_TEMPLATE_ID"] = TEMPLATE_ID
        drive.drive_write_available = lambda: False
        r = client.post("/api/deck/full/generate")
        check(r.status_code == 503, f"no Drive auth -> 503 (got {r.status_code})")
        d = r.json()["detail"]
        check("auth" in d.lower() and "slides" in d.lower(),
              "...and the 503 names Slides auth as the missing thing")
        check(len(deckjob._jobs) == 0, "...and NO job was registered")

        # (d) The template check runs FIRST: with both missing, the message names the variable
        #     (the one a human can fix by setting it) rather than only the auth.
        os.environ.pop("DECK_FULL_TEMPLATE_ID", None)
        r = client.post("/api/deck/full/generate")
        check("DECK_FULL_TEMPLATE_ID" in r.json()["detail"],
              "with BOTH missing, the message still names the variable")
    finally:
        drive.drive_write_available = real_available
        os.environ.pop("DECK_FULL_TEMPLATE_ID", None)


# --------------------------------------------------------------------------- #
# 3. The read-back is load-bearing
# --------------------------------------------------------------------------- #
def test_read_back():
    print("\n[3] read-back — a deck that doesn't verify is not a deck")
    tokens = assembled_tokens()
    d = assembled()

    # (a) A clean build reports the verified count, not merely a link.
    s = FakeSession(verified_payload(tokens))
    out = dfa.run_full_build(TEMPLATE_ID, tokens, "n", d, session=s)
    check(out["tokens_checked"] == len(tokens),
          f"every token is checked, not sampled ({out['tokens_checked']})")
    check(out["tokens_verified"] == out["tokens_checked"],
          f"a clean build reports {out['tokens_verified']}/{out['tokens_checked']} verified")
    check(out["url"].endswith("/edit") and "GENERATED-COPY-ID" in out["url"],
          "the returned link is the COPY's, never the template's")
    check(out["coverage_statement"] == tx.COVERAGE_STATEMENT,
          "the result carries the coverage statement verbatim for the result surface")

    # (b) ONE token rendered wrong -> the job fails, and says which.
    victim = "deck_title"
    bad = FakeSession(verified_payload(tokens, corrupt={victim: "SOMETHING ELSE ENTIRELY"}))
    try:
        dfa.run_full_build(TEMPLATE_ID, tokens, "n", d, session=bad)
        check(False, "a wrong-value deck must RAISE, not return")
    except RuntimeError as exc:
        msg = str(exc)
        check("did NOT verify" in msg, "the failure says the deck did not verify")
        check(victim in msg, f"...and names the offending token ({victim})")
        check("GENERATED-COPY-ID" in msg and "delete it" in msg,
              "...and names the orphaned Drive file so it can be deleted, not hunted")
        check(f"{len(tokens) - 1}/{len(tokens)}" in msg,
              "...and reports the honest count (one short of the total)")

    # (c) A residual {{token}} left on a slide is also a failed verification, not a warning.
    #     (generate_full_deck sweeps + raises first; this pins that the read-back agrees.)
    resid = verified_payload(tokens, corrupt={victim: "{{deck_title}}"})
    v = gen.verify(FakeSession(resid), "P", tokens)
    check(v["residual"], "a surviving {{token}} is reported by the read-back")

    # (d) A value rendered on the WRONG slide does not pass. verify() reads by ADDRESS, so
    #     swapping two tokens' rendered text fails both — string-presence would pass both.
    a, b = "deck_title", "deck_platforms"
    swapped = verified_payload(tokens, corrupt={a: tokens[b], b: tokens[a]})
    v2 = gen.verify(FakeSession(swapped), "P", tokens)
    check(len(v2["failed"]) == 2 and {f["token"] for f in v2["failed"]} == {a, b},
          "two values swapped between their own boxes are BOTH caught")


# --------------------------------------------------------------------------- #
# 4. The master template is never written to
# --------------------------------------------------------------------------- #
def test_master_untouched():
    print("\n[4] the master template is a copy SOURCE and nothing else")
    tokens = assembled_tokens()
    d = assembled()
    s = FakeSession(verified_payload(tokens))
    dfa.run_full_build(TEMPLATE_ID, tokens, "n", d, session=s)

    touching = [url for url, _ in s.posts if TEMPLATE_ID in url]
    check(len(touching) == 1 and "/copy" in touching[0],
          f"the template id appears in exactly one request, the copy (got {touching})")
    writes = [url for url, _ in s.posts if TEMPLATE_ID in url and "batchUpdate" in url]
    check(not writes, "no batchUpdate is ever addressed to the template")
    check(all(TEMPLATE_ID not in u for u in s.gets),
          "the read-back reads the COPY, never the template")
    batched = [url for url, _ in s.posts if "batchUpdate" in url]
    check(batched and all("GENERATED-COPY-ID" in u for u in batched),
          "every write goes to the generated copy")


# --------------------------------------------------------------------------- #
# 5. Naming + job wiring
# --------------------------------------------------------------------------- #
def test_naming():
    print("\n[5] generated decks are named clearly")
    n = dfa._deck_name("2026-W30", None)
    check("2026-W30" in n, "the deck's own title carries its week")
    check("Full" in n and "LinkedIn" in n,
          "...and says it is the full deck, so it can't be mistaken for a platform deck")
    lab = dfa._deck_name("2026-W30", "THROWAWAY VERIFY")
    check(lab.startswith("THROWAWAY VERIFY"),
          "a label rides at the FRONT of the title — a throwaway deck says so first")
    check("2026-W30" in lab, "...without losing the week")
    check(dfa._deck_name("2026-W30", "   ") == n,
          "a blank label is no label, not an empty prefix")


def test_job_wiring():
    print("\n[6] job wiring — one registry, one poll endpoint, both deck types")
    deckjob._reset_for_tests()
    tokens = assembled_tokens()
    real_available, real_session = drive.drive_write_available, drive._authorized_session
    os.environ["DECK_FULL_TEMPLATE_ID"] = TEMPLATE_ID
    drive.drive_write_available = lambda: True
    drive._authorized_session = lambda *a, **k: FakeSession(verified_payload(tokens))
    try:
        r = client.post("/api/deck/full/generate", params={"label": "THROWAWAY VERIFY"})
        check(r.status_code == 200, f"POST starts a job (got {r.status_code})")
        job = r.json()
        check(job.get("job_id") and job.get("state") == "running",
              "...and returns a job_id immediately — no long synchronous request")
        check(job.get("platform") == "full",
              "the job is labelled as the full deck, not as a platform")

        # Poll the EXISTING status endpoint — one registry serves both deck types.
        st = None
        for _ in range(100):
            st = client.get("/api/deck/generate/status",
                            params={"job_id": job["job_id"]}).json()
            if st.get("state") in ("done", "failed"):
                break
            time.sleep(0.05)
        check(st and st["state"] == "done",
              f"the full-deck job resolves on /api/deck/generate/status ({st and st.get('state')})"
              + (f" — {st.get('error')}" if st and st.get("error") else ""))
        res = (st or {}).get("result") or {}
        check(res.get("tokens_verified") == len(tokens)
              and res.get("tokens_checked") == len(tokens),
              f"the result surfaces the read-back count ({res.get('tokens_verified')}/"
              f"{res.get('tokens_checked')})")
        check("THROWAWAY VERIFY" in (res.get("name") or ""),
              "the label reached the generated deck's title")

        # A build whose read-back disagrees must reach the poller as a FAILED job carrying the
        # reason — never as a done job with a link.
        drive._authorized_session = lambda *a, **k: FakeSession(
            verified_payload(tokens, corrupt={"deck_title": "WRONG"}))
        r2 = client.post("/api/deck/full/generate")
        jid = r2.json()["job_id"]
        st2 = None
        for _ in range(100):
            st2 = client.get("/api/deck/generate/status", params={"job_id": jid}).json()
            if st2.get("state") in ("done", "failed"):
                break
            time.sleep(0.05)
        check(st2 and st2["state"] == "failed",
              f"an unverified deck FAILS the job (got {st2 and st2.get('state')})")
        check("did NOT verify" in (st2 or {}).get("error", ""),
              "...and the poller is told why, in the job's own error")
        check("result" not in (st2 or {}),
              "...and no result — an unverified deck is never presented as a finished deck")
    finally:
        drive.drive_write_available, drive._authorized_session = real_available, real_session
        os.environ.pop("DECK_FULL_TEMPLATE_ID", None)


if __name__ == "__main__":
    reset_db()
    test_preview()
    test_preflight()
    test_read_back()
    test_master_untouched()
    test_naming()
    test_job_wiring()
    print(f"\n{'PASS' if not _fails else 'FAIL'} — {len(_fails)} failure(s)")
    for f in _fails:
        print("   -", f)
    raise SystemExit(1 if _fails else 0)
