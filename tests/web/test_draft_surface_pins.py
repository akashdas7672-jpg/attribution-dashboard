"""Static pins for the two draft-surface traps (2026-08-11 slice; house
pattern: parse the JSX — no JS runtime in the suite).

TRAP 1 — forced target picker (standing rule 3): both watched-draft failures
(2026-08-10 20:40Z, 2026-08-11 09:45Z) began as an unswitched origin-prefilled
Platform select. The target platform is now a forced explicit choice: the SC
card's draft flow opens a six-target picker with nothing preselected, and the
submit form's Platform select seeds ONLY from that choice — the origin
platform prefills nothing, anywhere.

TRAP 2 — tile-vs-lane: the Draft button silently drafted the playback lane's
latest leg, ignoring the selected chance tile. The origin is now the cut on
screen (selected tile, else the player's cut), and the flow SAYS which cut it
is drafting from (position · platform · date) on the button, in the picker,
and on the submit banner.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

SC = (ROOT / "web" / "ui-next" / "screens-second-chances.jsx").read_text(encoding="utf-8")
SUB = (ROOT / "web" / "ui-next" / "screens-submit.jsx").read_text(encoding="utf-8")


def test_origin_is_the_on_screen_cut_never_the_lane_leg():
    # The button receives the on-screen cut and resolves the origin from it…
    assert re.search(r"DraftTicketButton\(\{ m, lane, cur, T \}\)", SC), (
        "DraftTicketButton must receive cur — the selected tile / player's cut")
    assert re.search(r"tilesOf\(m\)\.find\(\(t\) => t\.post_id === cur\.postId\)", SC), (
        "the origin leg must resolve from cur.postId")
    # …the drafted field value comes from that origin…
    assert re.search(r"second_chance_of: origin\.post_id", SC), (
        "the field must carry the ON-SCREEN cut's post id")
    assert re.search(r"second_chance_channel: origin\.channel", SC)
    # …and the lane's last leg no longer feeds the draft object at all.
    assert not re.search(r"second_chance_of: leg\.post_id", SC), (
        "trap 2 regression: the lane leg is back in the draft")
    # The card passes cur into the button (the same object the player renders).
    assert re.search(r"<DraftTicketButton m=\{m\} lane=\{lane\} cur=\{cur\} T=\{T\} />", SC)


def test_drafting_from_is_displayed_not_inferred():
    # position · platform · date, composed once…
    assert re.search(r"ordinal\(origin\.chance\).*originName", SC.replace("\n", " ")), (
        "the from-line must state position · platform · date")
    # …shown on the button…
    assert re.search(r"sc-band-draft-from", SC)
    # …in the picker head…
    assert re.search(r"Re-run <b>\{fromLine\}</b> on:", SC)
    # …and carried to the submit banner.
    assert re.search(r"origin_from: fromLine", SC)
    assert re.search(r"Drafting from <b>\{scDraft\.origin_from\}</b>", SUB)


def test_target_picker_is_forced_with_nothing_preselected():
    # Six targets, mirroring the server's supported set.
    for label in ("YouTube", "YT Shorts", "Instagram", "Facebook", "LinkedIn", "TikTok"):
        assert re.search(r'\{ label: "%s", channel: "\w+" \}' % re.escape(label), SC), label
    # The first click only OPENS the picker (no draft, no nav)…
    assert re.search(r"onClick=\{\(\) => setPicking\(true\)\}", SC)
    # …and navigation happens only inside a per-target choice.
    nav_sites = re.findall(r"window\.__scDraft = ", SC)
    assert len(nav_sites) == 1, "exactly one handoff site — inside the target option click"
    assert re.search(
        r"onClick=\{\(\) => \{\s*window\.__scDraft = draftFor\(tg\);", SC), (
        "the handoff must be constructed from the picked target, nothing else")
    # The draft object carries the explicit choice and NO origin-derived
    # platform label for the select to seed from.
    assert re.search(r"target_platform_label: target\.label", SC)
    assert not re.search(r"(?<!target_)platform_label:", SC.split("const SC_DRAFT_TARGETS")[1]), (
        "trap 1 regression: an origin-derived platform_label is back in the draft")


def test_submit_select_seeds_only_from_the_explicit_target():
    # The prefill effect reads target_platform_label…
    assert re.search(r"scDraft\.target_platform_label \|\| \"\"", SUB.replace("(", "").replace(")", "")) or \
        re.search(r"scDraft\.target_platform_label", SUB), (
        "the Platform seed must read the picker's explicit choice")
    # …and the origin-derived platform_label is gone from the submit screen
    # entirely (banner fallback included).
    assert "scDraft.platform_label" not in SUB, (
        "trap 1 regression: the submit screen reads the origin platform_label again")
    # A target-less draft seeds nothing (the server's Pick-a-Platform blocks).
    assert re.search(r"if \(!want\) return;", SUB)


def main() -> int:
    tests = [test_origin_is_the_on_screen_cut_never_the_lane_leg,
             test_drafting_from_is_displayed_not_inferred,
             test_target_picker_is_forced_with_nothing_preselected,
             test_submit_select_seeds_only_from_the_explicit_target]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  PASS: {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {fn.__name__}: {exc}")
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
