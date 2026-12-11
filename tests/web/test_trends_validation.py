"""T1 — the Trends screen's trust markers must render on OUR evidence, or name
whose claim they are.

The defect this pins shut: `big_one.breaking[].verified` (and its sibling
`big_one.cross_platform`) are fields a third-party emitter writes. Nothing in
this system ever checked them, yet the screen rendered `verified` as a green
uppercase VERIFIED badge and `cross_platform` as a green "CROSS-PLATFORM ✓"
pill — trust markers with no earned evidence behind them (audit T1,
docs/gate-enforcement-audit-2026-07-23/, and docs/t1-verified-badge-2026-07-27/).

The property, stated as a biconditional and tested in both directions:

    an affirmative validation marker renders  <=>  our validator ran and passed

Forward: /api/trends/report carries a server-computed `validation` verdict, and
it comes from re-running ingest/trend_mirror.validate_mirror on the STORED
payload — not from anything the payload says about itself.
Reverse (the mutation proof): a payload that sets every self-certifying field
it can — verified:true on every breaking item, cross_platform:true — while
FAILING our validator produces `ok: False`. A forged claim can never manufacture
our marker.

Also pinned: the verdict is re-derived at READ time (so a day stored under an
older validator gets today's verdict, not an inherited pass), the validator's
own acceptance behaviour is unchanged by this read path, and the payload itself
is still served verbatim (this fix renders differently — it does not sanitise).

No pytest. Run directly:
    ./.venv/bin/python tests/web/test_trends_validation.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="trends_validation_test_"))
DROP = _TMP / "drop"
THUMBS = _TMP / "thumbs"
os.environ["ATTRIBUTION_DB_PATH"] = str(_TMP / "t.db")
os.environ["TREND_REPORTS_DIR"] = str(DROP)
os.environ["TREND_MIRROR_DIR"] = str(_TMP / "mirror")
os.environ["TREND_THUMBS_DIR"] = str(THUMBS)
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT"):
    os.environ.pop(var, None)  # auth unconfigured-open, like the rest of the suite

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from ingest import trend_mirror as tm  # noqa: E402
from web.api import _mirror_validation  # noqa: E402
from web.api import app  # noqa: E402

db.init_db()
client = TestClient(app)

SAMPLE = json.loads((ROOT / "pulse" / "report-2026-07-13.json").read_text(encoding="utf-8"))
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16

UI = ROOT / "web" / "ui-next"
TRENDS_JSX = (UI / "screens-trends.jsx").read_text(encoding="utf-8")
STYLES = (UI / "styles.css").read_text(encoding="utf-8")


def _code_only(src: str) -> str:
    """`src` with comments stripped. The structural assertions below are about
    what the code DOES, and this file's comments (and the retirement notes in
    the JSX/CSS) quote the very constructs being banned — scanning raw text
    would flag the tombstone as the corpse."""
    out, i, n = [], 0, len(src)
    while i < n:
        if src.startswith("/*", i):
            end = src.find("*/", i + 2)
            i = n if end == -1 else end + 2
        elif src.startswith("//", i) and (i == 0 or src[i - 1] != ":"):  # not https://
            end = src.find("\n", i)
            i = n if end == -1 else end
        else:
            out.append(src[i])
            i += 1
    return "".join(out)


TRENDS_CODE = _code_only(TRENDS_JSX)
STYLES_CODE = _code_only(STYLES)


def _store(payload: dict, *, name: str) -> dict:
    """Put a payload in the mirror store the way ingest does. Returns the
    ingest receipt so a test can assert on acceptance too."""
    conn = db.get_connection()
    try:
        return tm.ingest_bytes(json.dumps(payload).encode("utf-8"), name, conn,
                               source_modified_time="2026-07-13T13:09:49Z",
                               thumbs_dir=THUMBS, drop_dir=DROP,
                               fetch=lambda url: (PNG, "image/png"))
    finally:
        conn.close()


def _forged(date: str) -> dict:
    """A payload that self-certifies as hard as the schema lets it: every
    breaking item claims verified, the headline claims cross-platform. This is
    the hostile/corrupted case the audit named — 'any payload can self-certify'."""
    p = json.loads(json.dumps(SAMPLE))  # deep copy
    p["report_date"] = date
    p["big_one"]["cross_platform"] = True
    for b in p["big_one"]["breaking"]:
        b["verified"] = True
    p["big_one"]["breaking"].append({
        "platform": "x", "label": "Entirely invented breaking claim",
        "read": "No corroboration exists for this anywhere.",
        "verified": True, "url": "https://example.invalid/x",
        "source_url": "https://example.invalid/source",
    })
    return p


# ---------------------------------------------------------------------------
# 1. The verdict exists, is OURS, and describes what we actually checked
# ---------------------------------------------------------------------------
def test_report_carries_a_server_computed_validation_verdict():
    r = _store(SAMPLE, name="report-2026-07-13.json")
    assert r["ok"], r
    body = client.get("/api/trends/report/2026-07-13").json()
    v = body["validation"]
    assert v["checked"] is True
    assert v["ok"] is True
    assert v["errors"] == []
    assert v["scope"] == "structure"  # the label's scope claim, machine-side


def test_verdict_is_the_ingest_validator_rerun_not_a_stored_flag():
    # The verdict must AGREE with validate_mirror called directly on the stored
    # payload — i.e. it is that function's output, not a column, not a
    # remembered ingest outcome, not anything the payload asserts.
    body = client.get("/api/trends/report/2026-07-13").json()
    direct = tm.validate_mirror(body["payload"])
    assert body["validation"]["ok"] is (not direct)
    assert body["validation"]["errors"] == direct
    # ...and no such column exists to have read it from.
    conn = db.get_connection()
    try:
        cols = {c[1] for c in conn.execute("PRAGMA table_info(trend_report_mirror)")}
    finally:
        conn.close()
    assert not (cols & {"validation", "validated", "verified", "valid"}), cols


def test_validation_never_inspects_payload_content():
    # The honest limit, pinned: our verdict is about the ENVELOPE. Rewriting
    # every content claim in the payload — the numbers, the notes, the
    # self-certifying booleans — must not move our verdict one way or the other.
    # If this ever fails, the badge started claiming more than we check.
    tampered = json.loads(json.dumps(SAMPLE))
    tampered["big_one"]["cross_platform"] = True
    for b in tampered["big_one"]["breaking"]:
        b["verified"] = True
        b["label"] = "fabricated"
    for s in tampered["tiktok_sounds"]:
        s["views"], s["views_num"] = "999B", 999_000_000_000
    assert _mirror_validation(tampered) == _mirror_validation(SAMPLE)


# ---------------------------------------------------------------------------
# 2. MUTATION PROOF — a forged claim cannot manufacture our marker
# ---------------------------------------------------------------------------
def test_forged_verified_claims_cannot_produce_a_pass():
    # Every self-certifying field set to true, but the ENVELOPE is broken
    # (a required section removed). Our verdict must be a hard fail, and the
    # failure must NAME the real reason rather than the forged claims.
    forged = _forged("2026-07-14")
    forged.pop("x_trends")
    v = _mirror_validation(forged)
    assert v["checked"] is True
    assert v["ok"] is False, "a forged verified:true survived our validator"
    assert any("x_trends" in e for e in v["errors"]), v["errors"]
    # the forged fields are still sitting right there, and still unchecked
    assert forged["big_one"]["cross_platform"] is True
    assert all(b["verified"] is True for b in forged["big_one"]["breaking"])


def test_forged_claims_do_not_pass_any_of_the_validator_gates():
    # One mutation per gate. Each must fail on its own, with every
    # self-certifying field still set to true.
    base = _forged("2026-07-14")

    def broken(mutate):
        p = json.loads(json.dumps(base))
        mutate(p)
        return _mirror_validation(p)

    cases = [
        ("schema", lambda p: p.update(schema="something-else")),
        ("schema_version", lambda p: p.update(schema_version=99)),
        ("report_date", lambda p: p.update(report_date="2026-13-45")),
        ("quiet_day", lambda p: p.update(quiet_day="yes")),
        ("missing section", lambda p: p.pop("instagram")),
    ]
    for name, mutate in cases:
        v = broken(mutate)
        assert v["ok"] is False, f"{name}: forged payload passed"
        assert v["errors"], f"{name}: failed without saying why"


def test_v3_is_accepted_and_its_sections_gate_the_verdict():
    # 2026-07-27, PR #30: KNOWN_MIRROR_VERSIONS became (1, 2, 3) and
    # V3_SECTIONS = (today, news, topic_watch) joined the validator. Because the
    # chip re-runs validate_mirror at READ time, it inherited that new gate for
    # free — which is the point of re-running, but it also means the badge's
    # meaning MOVED when someone else edited the validator. Pinned here so a
    # future version bump is a deliberate, visible change to what we claim.
    from ingest.trend_mirror import KNOWN_MIRROR_VERSIONS, V3_SECTIONS
    assert 3 in KNOWN_MIRROR_VERSIONS, KNOWN_MIRROR_VERSIONS

    p = _forged("2026-07-25")          # every self-certifying field still true
    p["schema_version"] = 3
    p["linkedin"], p["founder_radar"] = {}, {}

    # v3 claimed, v3 sections absent -> our verdict FAILS and names them
    v = _mirror_validation(p)
    assert v["ok"] is False, "a v3 payload passed without its v3 sections"
    assert any(all(s in e for s in V3_SECTIONS) for e in v["errors"]), v["errors"]

    # ...and a complete v3 day PASSES the envelope check
    for s in V3_SECTIONS:
        p[s] = {}
    v = _mirror_validation(p)
    assert v["ok"] is True, v["errors"]
    assert v["checked"] is True and v["scope"] == "structure"
    # The forged claims are STILL just claims on a structurally-valid v3 day —
    # the whole T1 property, restated on the new schema.
    assert p["big_one"]["cross_platform"] is True
    assert all(b["verified"] is True for b in p["big_one"]["breaking"][:2])

    # One past the known set is still refused, forged claims notwithstanding.
    p["schema_version"] = max(KNOWN_MIRROR_VERSIONS) + 1
    v4 = _mirror_validation(p)
    assert v4["ok"] is False and v4["errors"], v4


def test_v3_day_renders_our_verdict_not_the_renderer_refusal():
    # The renderer refuses schema_version > 3 with its own banner; the chip is
    # OUTSIDE that component (it lives on the receipt line, above the tab
    # panels), so the two signals stay independent. Pin the threshold pair so a
    # v4 bump can't leave the banner and the validator disagreeing silently.
    from ingest.trend_mirror import KNOWN_MIRROR_VERSIONS
    assert "data.schema_version > %d" % max(KNOWN_MIRROR_VERSIONS) in TRENDS_CODE, \
        "the renderer's refusal threshold no longer matches KNOWN_MIRROR_VERSIONS"


def test_v2_sections_still_gate_and_a_forged_v2_cannot_skip_them():
    # The v2 handshake is untouched by this fix — pinned so the read-path
    # verdict can't quietly diverge from what ingest enforces.
    p = _forged("2026-07-15")
    p["schema_version"] = 2  # claims v2 without carrying the v2 sections
    v = _mirror_validation(p)
    assert v["ok"] is False
    assert any("linkedin" in e and "founder_radar" in e for e in v["errors"]), v["errors"]
    p["linkedin"], p["founder_radar"] = {}, {}
    assert _mirror_validation(p)["ok"] is True  # present-but-empty is valid


def test_read_path_does_not_change_what_ingest_accepts():
    # The scope line of this fix: rendering honesty only. A payload our
    # validator rejects is STILL rejected at ingest, with the same errors, and
    # is not stored — adding the read-time verdict changed nothing about that.
    bad = _forged("2026-07-16")
    bad.pop("tiktok_sounds")
    receipt = _store(bad, name="report-2026-07-16.json")
    assert receipt["ok"] is False, receipt
    assert any("tiktok_sounds" in e for e in receipt["errors"]), receipt
    assert client.get("/api/trends/report/2026-07-16").status_code == 404


def test_payload_is_still_served_verbatim():
    # This fix renders differently; it does NOT sanitise. The emitter's fields
    # must survive the round trip untouched (a UI that quietly deleted them
    # would hide the claim instead of attributing it).
    body = client.get("/api/trends/report/2026-07-13").json()
    breaking = body["payload"]["big_one"]["breaking"]
    assert breaking[0]["verified"] is SAMPLE["big_one"]["breaking"][0]["verified"]
    assert body["payload"]["big_one"]["cross_platform"] is SAMPLE["big_one"]["cross_platform"]


# ---------------------------------------------------------------------------
# 3. The render contract — badge <=> our evidence, claims are attributed
# ---------------------------------------------------------------------------
def test_the_retired_badges_are_gone_from_the_render_path():
    # The exact constructs the audit found. If either comes back, so does T1.
    assert 'className="trd-verified"' not in TRENDS_CODE
    assert 'className="trd-badge-xp"' not in TRENDS_CODE
    assert "CROSS-PLATFORM ✓" not in TRENDS_CODE
    # ...and their styles are retired too, so a stray class can't resurrect the
    # green uppercase treatment.
    assert ".trd-verified {" not in STYLES_CODE
    assert ".trd-badge-xp {" not in STYLES_CODE


def test_emitter_claims_render_only_through_the_attributed_component():
    # The two self-certifying fields may be READ only where they are handed to
    # TrdSourceClaim — never as a bare truthiness driving a marker. Scanned as
    # property accesses, so on-screen copy that merely names the fields (the
    # tooltip explaining that we don't check them) doesn't count as a read.
    reads = [".verified", '["verified"]', "['verified']",
             ".cross_platform", '["cross_platform"]', "['cross_platform']"]
    for line in TRENDS_CODE.splitlines():
        hit = next((r for r in reads if r in line), None)
        if hit is None:
            continue
        assert "TrdSourceClaim" in line, \
            f"`{hit}` is read outside TrdSourceClaim: {line.strip()}"
    assert "source reports:" in TRENDS_CODE  # the attribution is literal, on screen


def test_our_marker_renders_only_from_the_server_verdict():
    # TrdValidation is driven by the server verdict and nothing else — no
    # client-side verdict math, same rule as the staleness banner. Scanned as
    # property ACCESSES so the tooltip prose (which says "the stored payload")
    # doesn't read as a data dependency.
    start = TRENDS_CODE.index("function TrdValidation(")
    body = TRENDS_CODE[start:TRENDS_CODE.index("\n}", start)]
    assert "v.checked" in body and "v.ok" in body and "v.errors" in body
    for read in (".payload", ".verified", ".cross_platform", "report.", "data."):
        assert read not in body, \
            f"TrdValidation reads `{read}` — it must read only the server verdict"
    assert "<TrdValidation v={report.validation} />" in TRENDS_CODE


def test_absence_is_stated_never_silent():
    # Three states must each produce visible copy: passed, failed (with the
    # reason), and no verdict at all. A blank where a badge used to be would
    # read as "fine".
    assert "✓ structure validated" in TRENDS_CODE
    assert "⚠ failed validation" in TRENDS_CODE
    assert "validation state unavailable" in TRENDS_CODE
    # a false claim from the source is stated too — it used to render nothing
    assert 'no="not verified"' in TRENDS_CODE
    assert 'no="not cross-platform"' in TRENDS_CODE
    start = TRENDS_CODE.index("function TrdSourceClaim(")
    body = TRENDS_CODE[start:TRENDS_CODE.index("\n}", start)]
    assert 'typeof value !== "boolean"' in body, \
        "TrdSourceClaim must render for BOTH booleans and stay silent only when there is no claim"


def test_the_scope_of_our_check_is_named_on_screen():
    # The badge must not be readable as "we checked the contents". The tooltip
    # names both halves — what we checked and what we did not.
    assert "TRD_VALIDATION_SCOPE" in TRENDS_JSX
    scope = TRENDS_JSX[TRENDS_JSX.index("const TRD_VALIDATION_SCOPE"):]
    scope = scope[:scope.index(";")]
    for checked in ("schema", "schema_version", "report_date", "sections"):
        assert checked in scope, f"the scope note doesn't name `{checked}`"
    assert "did NOT check" in scope
    assert "claims" in scope


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    # order matters: the store-seeding test runs first (module-level order)
    order = ["test_report_carries_a_server_computed_validation_verdict"]
    fns.sort(key=lambda f: 0 if f.__name__ in order else 1)
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"PASS  {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"FAIL  {fn.__name__}: {exc}")
    print(f"\n{len(fns) - failed}/{len(fns)} passed")
    raise SystemExit(1 if failed else 0)
