"""matcher/ticket_adapter.py — a ticket is not a post, and A.I.R. does the maths.

The adapter is where every assumption about "what a ticket can supply" lives,
so the tests are mostly about what it REFUSES to supply and what it refuses to
DECIDE:

  * the ticket side carries NO timestamp — `went_live_at` is when an editor
    closed the ticket (median 21.6h before publish, measured), not a publish time;
  * usability is A.I.R.'s answer to a probe, never a local token count;
  * a live post A.I.R. already holds goes over as a REFERENCE, so A.I.R. scores
    its own row (pHash, boilerplate, transcript) rather than our copy of it;
  * a missing duration is no-evidence, and A.I.R.'s 0/-1 sentinels never travel;
  * which text was compared (hook vs full title) rides on the result;
  * no scoring function exists in this repo to call.

No DB, no network (the wire is stubbed), no pytest.

    python3 tests/matcher/test_ticket_adapter.py
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from matcher import air_client as AC  # noqa: E402
from matcher import ticket_adapter as A  # noqa: E402
from matcher.text_match import TextCandidate  # noqa: E402
from tests.matcher import fake_air  # noqa: E402

fake_air.install()
FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


HOOK = "the one thing nobody tells you about patience in business"
CAPTION = HOOK + " — full thread below #founderhq #entrepreneur"


def ticket(**kw):
    base = {"title_hook": HOOK, "title": "[IG][REEL] 05-20 " + HOOK + " JM",
            "title_format": "reel", "asset_type": None,
            "drive_duration_secs": 42.1, "date_done": "2026-05-20",
            "went_live_at": "2026-05-20T14:00:00+00:00",
            "clickup_tags": json.dumps(["mindset"])}
    base.update(kw)
    return base


def cand(**kw):
    base = dict(post_id="pA", permalink="https://www.instagram.com/p/pAxxxxxxx/",
                native_post_id=None, published_at="2026-05-20T14:00:00Z",
                post_format="INSTAGRAM_REEL", caption=CAPTION, source="sprout",
                duration_secs=42.5, hashtags=json.dumps(["founderhq"]), mentions=None,
                tags=None, caption_description=None, platform="instagram")
    base.update(kw)
    return TextCandidate(**base)


# ══════════════════════════════════════════════════════════════════════════
print("JUDGEMENT 1 — the ticket side carries no timestamp, and no platform:")
side = A.from_ticket(ticket())["side"]
check("the ticket goes over as FIELDS (A.I.R. has no row for a ticket)",
      "fields" in side, True)
check("`published_at` is NOT sent, even though went_live_at is a full timestamp —\n"
      "        it is an editor's close time (median 21.6h before publish over 738\n"
      "        linked pairs), and claiming it as a publish time would reward one\n"
      "        editor's closing habits, not correct matches",
      "published_at" in side["fields"], False)
check("nor a platform — a ticket is not on one", "platform" in side["fields"], False)
check("what IS sent: the text as caption, ClickUp tags as A.I.R.'s curated `tags`,\n"
      "        the Drive duration, and the format as a post_type label",
      sorted(side["fields"]), ["caption", "duration_seconds", "post_type", "tags"])
check("...with values intact",
      (side["fields"]["caption"], side["fields"]["duration_seconds"],
       side["fields"]["post_type"], side["fields"]["tags"]),
      (HOOK, 42.1, "reel", json.dumps(["mindset"])))

print()
print("JUDGEMENT 2 — hook first, title as fallback, and the fallback is marked:")
check("the hook is preferred", A.from_ticket(ticket())["text_source"], "title_hook")
check("a missing hook falls back to the title",
      A.from_ticket(ticket(title_hook=None))["text_source"], "title")
check("a blank hook counts as missing",
      A.from_ticket(ticket(title_hook="   "))["text_source"], "title")
check("neither -> no side at all; there is nothing to send",
      A.from_ticket(ticket(title_hook=None, title=None)),
      {"side": None, "text": None, "text_source": None})
check("the fallback text is what travels, so a reviewer reads what was compared",
      A.from_ticket(ticket(title_hook=None))["side"]["fields"]["caption"],
      "[IG][REEL] 05-20 " + HOOK + " JM")

print()
print("JUDGEMENT 3 — usability is A.I.R.'s line, read off the probe:")
probe, results, meta = A.score_ticket(ticket(), [cand()])
check("ONE request carries the probe AND every candidate pair",
      len(fake_air.CALLS[-1]), 2)
check("the probe is the ticket with b=null", fake_air.CALLS[-1][0]["b"], None)
check("A.I.R. answers whether the ticket is rankable", A.usability(probe, meta["min_caption_tokens"]),
      (True, None))
check("the line itself is served, not pinned here", meta["min_caption_tokens"], fake_air.MIN_CAPTION_TOKENS)
thin_probe, _, thin_meta = A.score_ticket(ticket(title_hook="go do it", title=None), [])
check("a thin ticket is UNUSABLE with A.I.R.'s count in the reason, so the abstain\n"
      "        is auditable and no local token counter exists to disagree with it",
      A.usability(thin_probe, thin_meta["min_caption_tokens"]),
      (False, f"no_signal:0<{fake_air.MIN_CAPTION_TOKENS}"))
raised = None
try:
    A.score_ticket(ticket(title_hook=None, title=None), [cand()])
except AC.AirScorerError as exc:
    raised = str(exc)
check("a ticket with nothing to send is never sent — callers check from_ticket first",
      "nothing to send" in (raised or ""), True)

print()
print("JUDGEMENT 4 — any post with a native id is a REFERENCE, with fields as the fallback:")
ref = A.from_post(cand(source="sprout", native_post_id="1789", platform="instagram"))
check("a SPROUT row with a native id -> ref in A.I.R.'s platform code (75% of recent IG\n"
      "        Sprout ids resolve to A.I.R. rows, measured 2026-09-24)...",
      ref["ref"], {"platform": "IG", "post_id": "1789"})
check("...AND its fields beside it, so a post A.I.R. never ingested is still scored",
      "fields" in ref and ref["fields"]["caption"] == CAPTION, True)
check("no native id -> fields only", "ref" in A.from_post(cand(native_post_id=None)), False)
check("a platform A.I.R. does not spell -> fields only, never a guessed code",
      "ref" in A.from_post(cand(native_post_id="1", platform="snapchat")), False)
f = A.from_post(cand(native_post_id=None))["fields"]
check("a Sprout candidate sends every column A.I.R. reads",
      sorted(f), ["caption", "duration_seconds", "hashtags", "platform", "post_type", "published_at"])
check("...platform as A.I.R.'s code", f["platform"], "IG")
check("...the publish timestamp (the live side DOES have one)",
      f["published_at"], "2026-05-20T14:00:00Z")
check("...and the format as a label A.I.R. derives VIDEO/STATIC/TEXT from",
      f["post_type"], "reel")
check("absent columns are absent keys, not nulls — absent evidence is absent",
      "caption_description" in f, False)
fake_air.POSTS[("IG", "1789")] = {"caption": CAPTION, "platform": "IG", "duration_seconds": 42.5}
_, [r_ref], _ = A.score_ticket(ticket(), [cand(native_post_id="1789")])
check("a ref A.I.R. holds is scored from A.I.R.'s OWN row and says so",
      (r_ref["p_approve"] > 0.8, r_ref["resolved"]), (True, True))
_, [r_fb], _ = A.score_ticket(ticket(), [cand(native_post_id="404")])
check("a ref A.I.R. does not hold falls back to OUR fields — scored, marked unresolved,\n"
      "        never dropped",
      (r_fb["p_approve"] > 0.8, r_fb["resolved"]), (True, False))
_, [r_gone], _ = A.score_ticket(ticket(), [{"source": "air", "native_post_id": "404", "platform": "instagram"}])
check("a ref A.I.R. does not hold whose row carries no text either scores as NO EVIDENCE —\n"
      "        not admitted, not an error, not dropped",
      (r_gone["is_candidate"], r_gone["resolved"], r_gone["signals_available"]["caption"]), (False, False, False))

print()
print("JUDGEMENT 5 — the ticket's poster frame travels as an image; A.I.R. hashes it:")
img = "aGVsbG8gd29ybGQ="   # any bytes: the stub hashes identity, A.I.R. hashes pixels
side_i = A.from_ticket(ticket(title_hook="go", title=None), image_b64=img)["side"]
check("a ticket with a near-empty hook but an image still has a side to send",
      side_i["fields"].get("image_b64"), img)
probe_i, [r_i], _ = A.score_ticket(ticket(title_hook="go", title=None),
                                  [cand(caption="totally different caption words here", image_b64=img)
                                   if False else cand(caption="totally different caption words here")],
                                  image_b64=img)
check("...and A.I.R. reports the ticket as rankable on the fingerprint alone",
      probe_i["a"]["has_phash"] and probe_i["a"]["has_signal"], True)
check("the image travels ONCE per request (one-to-many), not once per pair",
      "image_b64" in fake_air.CALLS[-1][0]["a"]["fields"] and all(p["a"] is fake_air.CALLS[-1][0]["a"] for p in fake_air.CALLS[-1]), True)
check("this repo never computes a hash — no hash function exists in the adapter",
      any(k in (ROOT / "matcher" / "ticket_adapter.py").read_text() for k in ("dhash", "phash(", "hashlib")), False)

print()
print("A WIDE WINDOW — more candidates than A.I.R. takes per request (907 on the first\n"
      "production ticket) are chunked, the probe rides first, every result comes back in order:")
fake_air.CALLS.clear()
many = [cand(post_id=f"p{i}", caption=(CAPTION if i == 777 else f"unrelated caption number {i} about nothing"))
        for i in range(1100)]
probe_m, res_m, meta_m = A.score_ticket(ticket(), many)
check("three one-to-many requests: the ticket + up to 499 candidates each (1100 -> 499/499/102)",
      [len(c) for c in fake_air.CALLS], [500, 500, 103])
check("the probe rides first in EVERY request (A.I.R. expands one-to-many that way)",
      [c[0]["b"] is None for c in fake_air.CALLS], [True, True, True])
check("one result per candidate, in candidate order", len(res_m), 1100)
check("...so the matching candidate is found at its own index",
      (res_m[777]["p_approve"] > 0.8, res_m[776]["is_candidate"]), (True, False))
check("the meta is the (single, consistent) model", meta_m["model_version"], fake_air.MODEL_VERSION)

print()
print("DURATION — no sentinel survives, and evidence is reported per signal:")
check("a ticket with no Drive duration sends no duration",
      "duration_seconds" in A.from_ticket(ticket(drive_duration_secs=None))["side"]["fields"], False)
check("A.I.R.'s 'never populated' sentinel (0) does not travel",
      "duration_seconds" in A.from_post(cand(duration_secs=0))["fields"], False)
check("nor its 'probe failed' sentinel (-1)",
      "duration_seconds" in A.from_post(cand(duration_secs=-1))["fields"], False)
_, [r_full], _ = A.score_ticket(ticket(), [cand()])
check("both sides had a duration -> the signal is AVAILABLE",
      r_full["signals_available"]["duration"], True)
check("...and the pair earned the corroborator", r_full["breakdown"]["duration_bonus"] > 0, True)
_, [r_half], _ = A.score_ticket(ticket(drive_duration_secs=None), [cand()])
check("one side missing -> unavailable AND unpaid: 'the signal disagreed' and 'there\n"
      "        was no signal' stay different facts",
      (r_half["signals_available"]["duration"], r_half["breakdown"]["duration_bonus"]),
      (False, 0.0))
check("time is never available on a ticket pair — the ticket has no timestamp",
      r_full["signals_available"]["time"], False)

print()
print("FORMAT VOCABULARY — ticket labels and Sprout formats meet in A.I.R.'s labels:")
check("a reel ticket", A.ticket_post_type("reel", None), "reel")
check("...case-insensitively", A.ticket_post_type("REEL", None), "reel")
check("asset_type is the fallback", A.ticket_post_type(None, "Carousel"), "carousel")
check("a BSU is an image", A.ticket_post_type("bsu", None), "image")
check("an unknown label is None, never guessed", A.ticket_post_type("hologram", None), None)
check("INSTAGRAM_REEL -> reel", A.post_type_of_format("INSTAGRAM_REEL"), "reel")
check("YOUTUBE_SHORT -> short", A.post_type_of_format("YOUTUBE_SHORT"), "short")
check("INSTAGRAM_MEDIA -> image", A.post_type_of_format("INSTAGRAM_MEDIA"), "image")
check("an unmapped format is None", A.post_type_of_format("SNAPCHAT_LENS"), None)

print()
print("SHAPE — rows of every kind translate:")
_conn = sqlite3.connect(":memory:")
_conn.row_factory = sqlite3.Row
_row = _conn.execute(
    "SELECT ? AS title_hook, ? AS title, ? AS title_format, ? AS asset_type, "
    "? AS drive_duration_secs", (HOOK, "t", "reel", None, 42.1)).fetchone()
check("a sqlite3.Row has no .get(), and the adapter copes",
      A.from_ticket(_row)["text_source"], "title_hook")
check("a Row missing an OPTIONAL column degrades to absent rather than raising",
      "duration_seconds" in A.from_ticket(
          _conn.execute("SELECT ? AS title_hook", (HOOK,)).fetchone())["side"]["fields"], False)
check("a TextCandidate translates (attribute access)", "fields" in A.from_post(cand()), True)
check("...and so does a plain dict", A.from_post({"caption": "x", "platform": "youtube"}),
      {"fields": {"caption": "x", "platform": "YT"}})

print()
print("NO SCORER HERE — the module cannot compute a score even if asked:")
src = (ROOT / "matcher" / "ticket_adapter.py").read_text(encoding="utf-8")
check("no containment, no bonus, no composite in the adapter",
      any(k in src for k in ("def caption_containment", "def composite_similarity",
                             "_bonus(", "def normalize_caption")), False)
check("the only way out is the wire", "AC.score_one_to_many(" in src, True)

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)
