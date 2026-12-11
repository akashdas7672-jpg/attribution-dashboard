"""Source-deck write guard + FB render path (template v2: a COPY of the real deck).

Guard property under test: the raise fires BEFORE the network — every mutating primitive is
called with a session that fails the test the moment ANY attribute is looked up. Passing
proves order. Hardened cases (review 2026-08-02): percent-encoded ids (requests unquotes
unreserved characters before the wire), trailing slash, pasted URLs — all refused as
not-bare-ids rather than compared.

v2 additions: `drive_copy_from_source` is the ONE sanctioned copy-origin read of the source
(fixed origin, result asserted non-source); the template model is the source's own W30
section (16 slides, 41 text boxes, 57 image slots, 4 tokens); render = copy + 4
replaceAllText + by-address read-back — no generated images, no slide deletions.
"""
from __future__ import annotations

import json as _json
import os
import sys
from pathlib import Path

# Generated decks are parented into the shared team folder; run_fb_render verifies the
# folder before its first Drive write (web/deck_parent.py), so the render fakes below
# answer for this id.
os.environ["DECK_PARENT_FOLDER_ID"] = "SHARED-DECK-FOLDER-TEST"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from web import deck_facebook_render as fbr  # noqa: E402

HYPHEN = "1F-QJc4u0XzPWR0MNXoCX7fhdIH0DkXWIWb4-urvNVZ8i"
NO_HYPHEN = "1F-QJc4u0XzPWR0MNXoCX7fhdIH0DkXWIWb4urvNVZ8i"
ENCODED = "%31F-QJc4u0XzPWR0MNXoCX7fhdIH0DkXWIWb4urvNVZ8i"       # %31 -> '1' on the wire
ENCODED_MID = "1F-QJc4u0XzPWR0MNXoCX7fhdIH0DkXWI%57b4urvNVZ8i"    # %57 -> 'W'
DOUBLE_ENCODED = "%2531F-QJc4u0XzPWR0MNXoCX7fhdIH0DkXWIWb4urvNVZ8i"
TRAILING = NO_HYPHEN + "/"
AS_URL = f"https://docs.google.com/presentation/d/{NO_HYPHEN}/edit"


class BombSession:
    """Any attribute access = the guard failed to fire first."""
    def __getattr__(self, name):
        raise AssertionError(f"network object touched (attribute {name!r}) — "
                             f"guard did not fire before the session")


class _Resp:
    status_code = 200
    text = "{}"
    def raise_for_status(self):  # noqa: D102
        return None
    def json(self):  # noqa: D102
        return {"id": "NEW-FILE-ID", "replies": []}


class RecordingSession:
    def __init__(self):
        self.calls: list[tuple[str, str]] = []
    def post(self, url, **kw):
        self.calls.append(("post", url))
        return _Resp()
    def delete(self, url, **kw):
        self.calls.append(("delete", url))
        return _Resp()


def _expect_raise(fn, *args) -> str:
    try:
        fn(*args)
    except fbr.SourceDeckWriteError:
        return "ok"
    except AssertionError as e:
        return f"NETWORK FIRST: {e}"
    return "NO RAISE"


def test_guard(failures: list[str]) -> None:
    bomb = BombSession()
    # Both spellings AND every evasive encoding, at all three primitives, before network.
    for sid in (HYPHEN, NO_HYPHEN, ENCODED, ENCODED_MID, DOUBLE_ENCODED, TRAILING, AS_URL):
        for label, attempt in (
            ("drive_copy", lambda s=sid: fbr.drive_copy(bomb, s, "x")),
            ("slides_batch_update", lambda s=sid: fbr.slides_batch_update(
                bomb, s, [{"replaceAllText": {}}])),
            ("drive_delete", lambda s=sid: fbr.drive_delete(bomb, s)),
        ):
            got = _expect_raise(attempt)
            if got != "ok":
                failures.append(f"{label}({sid[:8]}…{sid[-6:]}): {got}")
    for bad in ("", "  ", None, "abc/def", "abc%2Fdef", "a b"):
        got = _expect_raise(lambda b=bad: fbr.slides_batch_update(bomb, b, []))
        if got != "ok":
            failures.append(f"malformed id {bad!r}: {got}")

    rec = RecordingSession()
    new_id = fbr.drive_copy(rec, "SOME-TEMPLATE-ID", "copy name")
    if new_id != "NEW-FILE-ID":
        failures.append(f"drive_copy passthrough returned {new_id!r}")
    fbr.slides_batch_update(rec, "SOME-PRESENTATION-ID", [{"q": 1}])
    if fbr.drive_delete(rec, "SOME-THROWAWAY-ID") is not True:
        failures.append("drive_delete must report success as True")
    urls = [u for _m, u in rec.calls]
    if not any("SOME-TEMPLATE-ID/copy" in u for u in urls):
        failures.append("copy did not target the template id")
    if any(HYPHEN in u or NO_HYPHEN in u for u in urls):
        failures.append("a source id leaked into a URL")
    try:
        fbr.drive_delete(bomb, HYPHEN)
    except fbr.SourceDeckWriteError as e:
        if "source deck" not in str(e):
            failures.append("raise message does not name the source deck")


def test_copy_from_source_sanctioned(failures: list[str]) -> None:
    """The one sanctioned source read: fixed origin (the TRUE id), result guarded."""
    rec = RecordingSession()
    new_id = fbr.drive_copy_from_source(rec, "template name")
    if new_id != "NEW-FILE-ID":
        failures.append(f"drive_copy_from_source returned {new_id!r}")
    urls = [u for _m, u in rec.calls]
    if not any(f"{fbr.TRUE_SOURCE_DECK_ID}/copy" in u for u in urls):
        failures.append("copy_from_source did not target the true source id")

    class SourceEchoSession(RecordingSession):
        """Drive 'returns' the source id as the copy result — must be refused."""
        def post(self, url, **kw):
            self.calls.append(("post", url))
            r = _Resp()
            r.json = lambda: {"id": NO_HYPHEN}
            return r
    try:
        fbr.drive_copy_from_source(SourceEchoSession(), "x")
    except fbr.SourceDeckWriteError:
        pass
    else:
        failures.append("a source-id copy RESULT must be refused before anyone writes to it")


def test_template_model(failures: list[str]) -> None:
    """Self-consistency of the from-source model (no network)."""
    inv = fbr.template_text_inventory()
    if len(inv) != 41:
        failures.append(f"expected 41 text boxes, got {len(inv)}")
    if len(fbr.SLIDE_IDS) != 16:
        failures.append(f"expected 16 template slides, got {len(fbr.SLIDE_IDS)}")
    if len(set(fbr.SLIDE_IDS) & {fbr._sel(n) for n in fbr._OTHER_SECTION_SUFFIXES}):
        failures.append("kept and deleted slide sets overlap")
    if len(fbr._OTHER_SECTION_SUFFIXES) != 26:
        failures.append("expected 26 deleted slides (42 - 16)")
    all_text = "\n".join(t for _s, t in inv.values())
    for tok, want in fbr.FB_TOKENS:
        if all_text.count(fbr._lit(tok)) != want:
            failures.append(f"token {tok} not exactly {want}x in the inventory")
    if any(ch.isdigit() for _oid, (_s, t) in inv.items() for ch in t):
        failures.append("a template text carries digits — residual data in the model")
    slots = fbr.template_image_slots()
    if len(slots) != len(fbr.DATA_IMAGE_SLOTS) + len(fbr._KEPT_IMAGES):
        failures.append("image slot map lost entries (data/kept overlap?)")
    for oid, sid in {**inv, **{o: (s, "") for o, s in slots.items()}}.items():
        pass  # shape check only
    bad_slides = {s for s in slots.values()} - set(fbr.SLIDE_IDS)
    if bad_slides:
        failures.append(f"image slots reference non-template slides: {bad_slides}")
    # every template box sits on a template slide
    bad = {sid for _oid, (sid, _t) in inv.items()} - set(fbr.SLIDE_IDS)
    if bad:
        failures.append(f"text boxes reference non-template slides: {bad}")


# ============================ render-path tests ============================

def _mk_payload() -> dict:
    tokens = {
        "fb_week_range": "July 19-25",
        "fb_vs_week": "Vs. JULY 12-18",
        "fb_post_a_line": "Posted Jul 24 (ET)",
        "fb_post_b_line": None,                      # absent -> empty box, never zero
    }
    return {"week": "2026-W30", "week_start": "2026-07-19", "week_end": "2026-07-25",
            "platform": "facebook", "tokens": tokens,
            "absent": {"long_tail_slide": True, "editor_credit": "structural"}}


def _fake_presentation_body(payload: dict, leave_residual: bool = False) -> dict:
    """presentations.get body AFTER a faithful render: token literals substituted, every
    image slot present, slides in template order."""
    tokens = payload["tokens"]
    slides: dict = {}
    for oid, (sid, text) in fbr.template_text_inventory().items():
        for tok, _c in fbr.FB_TOKENS:
            lit = fbr._lit(tok)
            if lit in text:
                if leave_residual and tok == "fb_week_range":
                    continue
                val = tokens.get(tok)
                text = text.replace(lit, val if isinstance(val, str) else "")
        slides.setdefault(sid, []).append(
            {"objectId": oid,
             "shape": {"text": {"textElements": [{"textRun": {"content": text}}]}}})
    for img_oid, sid in fbr.template_image_slots().items():
        slides.setdefault(sid, []).append({"objectId": img_oid, "image": {}})
    return {"slides": [{"objectId": sid, "pageElements": slides.get(sid, [])}
                       for sid in fbr.SLIDE_IDS]}


class _R:
    def __init__(self, code, body):
        self.status_code, self._body = code, body
        self.text = _json.dumps(body)
    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")
    def json(self):
        return self._body


class RenderFakeSession:
    def __init__(self, get_body=None, batch_fails=False):
        self.posts, self.gets, self.deletes = [], [], []
        self.get_body = get_body
        self.batch_fails = batch_fails

    def post(self, url, **kw):
        self.posts.append((url, kw))
        if url.endswith(":batchUpdate"):
            if self.batch_fails:
                return _R(500, {})
            return _R(200, {"replies": []})
        if url.endswith("/copy"):
            return _R(200, {"id": "GENERATED-FB-DECK"})
        return _R(200, {})

    def get(self, url, **kw):
        self.gets.append((url, kw))
        if "SHARED-DECK-FOLDER-TEST" in url:
            return _R(200, {"id": "SHARED-DECK-FOLDER-TEST",
                            "mimeType": "application/vnd.google-apps.folder",
                            "trashed": False,
                            "capabilities": {"canAddChildren": True}})
        return _R(200, self.get_body or {"slides": []})

    def delete(self, url, **kw):
        self.deletes.append(url)
        return _R(204, {})


def test_render_happy(fails: list[str]) -> None:
    payload = _mk_payload()
    s = RenderFakeSession(get_body=_fake_presentation_body(payload))
    out = fbr.run_fb_render(payload, "TEMPLATE-ID-X", session=s)
    urls = [u for u, _kw in s.posts]
    copies = [u for u in urls if u.endswith("/copy")]
    if len(copies) != 1 or "TEMPLATE-ID-X/copy" not in copies[0]:
        fails.append(f"template must be copied exactly once, got {copies}")
    if any("TEMPLATE-ID-X" in u for u in urls if not u.endswith("/copy")):
        fails.append("a write touched the template beyond the copy")
    if any(sid in u for u in urls for sid in fbr.SOURCE_DECK_IDS):
        fails.append("source deck id appeared in a request URL")
    batches = [kw["json"]["requests"] for u, kw in s.posts if u.endswith(":batchUpdate")]
    if not all("GENERATED-FB-DECK" in u for u, _kw in s.posts if u.endswith(":batchUpdate")):
        fails.append("batchUpdate must target only the generated copy")
    reqs = [r for b in batches for r in b]
    repl = [r["replaceAllText"] for r in reqs if "replaceAllText" in r]
    if len(repl) != len(fbr.TOKEN_NAMES):
        fails.append(f"expected {len(fbr.TOKEN_NAMES)} replaceAllText, got {len(repl)}")
    if [r for r in reqs if "deleteObject" in r]:
        fails.append("the v2 render must not delete anything — HUMAN slides ship laid out")
    absent = [r for r in repl
              if r["containsText"]["text"] == fbr._lit("fb_post_b_line")]
    if not absent or absent[0]["replaceText"] != "":
        fails.append("an absent token must render as empty string, never a placeholder")
    if out["verify"]["ok"] is not True:
        fails.append(f"verify not ok: {out['verify']}")
    if out["verify"]["slides"] != 16:
        fails.append(f"expected 16 slides, got {out['verify']['slides']}")
    if any("GENERATED-FB-DECK" in d for d in s.deletes):
        fails.append("the generated deck must not be deleted on success")


def test_wrong_type_token_fails_loud(fails: list[str]) -> None:
    payload = _mk_payload()
    payload["tokens"]["fb_week_range"] = 30          # int, not str — PR #52 defect shape
    s = RenderFakeSession()
    try:
        fbr.run_fb_render(payload, "TEMPLATE-ID-X", session=s)
    except TypeError as e:
        if "fb_week_range" not in str(e):
            fails.append("TypeError must name the offending token")
    else:
        fails.append("an int token value must raise TypeError, not render as absence")


def test_render_residual_token_halts(fails: list[str]) -> None:
    payload = _mk_payload()
    s = RenderFakeSession(get_body=_fake_presentation_body(payload, leave_residual=True))
    try:
        fbr.run_fb_render(payload, "TEMPLATE-ID-X", session=s)
    except fbr.RenderVerifyError as e:
        if "GENERATED-FB-DECK" not in str(e):
            fails.append("halt message must name the kept file id")
        if any("GENERATED-FB-DECK" in d for d in s.deletes):
            fails.append("verification failure must KEEP the file for inspection")
    else:
        fails.append("residual token literal must raise RenderVerifyError")


def test_render_wrong_slot_value_caught(fails: list[str]) -> None:
    """By-address check: a value rendered in the WRONG box must fail read-back even though
    the string exists somewhere in the deck."""
    payload = _mk_payload()
    body = _fake_presentation_body(payload)
    boxes = {el["objectId"]: el for sl in body["slides"] for el in sl["pageElements"]
             if "shape" in el}
    a, b = fbr._TOKEN_BOXES["fb_week_range"][0], fbr._TOKEN_BOXES["fb_post_a_line"][0]
    boxes[a]["shape"]["text"]["textElements"][0]["textRun"]["content"], \
        boxes[b]["shape"]["text"]["textElements"][0]["textRun"]["content"] = \
        boxes[b]["shape"]["text"]["textElements"][0]["textRun"]["content"], \
        boxes[a]["shape"]["text"]["textElements"][0]["textRun"]["content"]
    s = RenderFakeSession(get_body=body)
    try:
        fbr.run_fb_render(payload, "TEMPLATE-ID-X", session=s)
    except fbr.RenderVerifyError:
        pass
    else:
        fails.append("swapped box contents must fail the by-address read-back")


def test_render_missing_image_slot_halts(fails: list[str]) -> None:
    """A template image slot that vanished (e.g. a placeholder got deleted) must fail —
    the owner's paste targets are part of the layout contract."""
    payload = _mk_payload()
    body = _fake_presentation_body(payload)
    victim = fbr.DATA_IMAGE_SLOTS[0]
    for sl in body["slides"]:
        sl["pageElements"] = [el for el in sl["pageElements"]
                              if el["objectId"] != victim]
    s = RenderFakeSession(get_body=body)
    try:
        fbr.run_fb_render(payload, "TEMPLATE-ID-X", session=s)
    except fbr.RenderVerifyError:
        pass
    else:
        fails.append("a missing image slot must fail the read-back")


def test_render_infra_failure_cleans_copy(fails: list[str]) -> None:
    payload = _mk_payload()
    s = RenderFakeSession(batch_fails=True)
    try:
        fbr.run_fb_render(payload, "TEMPLATE-ID-X", session=s)
    except RuntimeError:
        if not any("GENERATED-FB-DECK" in d for d in s.deletes):
            fails.append("infra failure must delete the half-built copy")
    else:
        fails.append("batchUpdate failure must propagate")


def main() -> int:
    failures: list[str] = []
    for t in (test_guard, test_copy_from_source_sanctioned, test_template_model,
              test_render_happy, test_wrong_type_token_fails_loud,
              test_render_residual_token_halts, test_render_wrong_slot_value_caught,
              test_render_missing_image_slot_halts, test_render_infra_failure_cleans_copy):
        t(failures)
    if failures:
        print("FAIL test_deck_facebook_render:")
        for f in failures:
            print("  -", f)
        return 1
    print("ok test_deck_facebook_render — guard (7 id shapes × 3 primitives, before "
          "network), sanctioned source copy, template-model consistency, by-address "
          "render verify, absent-token empty, wrong-type halt, residual halt, missing-slot "
          "halt, infra cleanup")
    return 0


if __name__ == "__main__":
    sys.exit(main())
