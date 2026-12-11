"""Regression suite for the Title Ideas content guardrail gate (web/guardrails.py).

The gate is the mandatory first step on every suggestion (both lanes). These
pin the contract — PASS shows, CAUTION shows-with-flags, BLOCK drops — plus the
BLOCK>CAUTION precedence and false-positive guards on FounderHQ staples that must
never be over-blocked.

Run: ./.venv/bin/python tests/web/test_guardrails.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from web import guardrails as G  # noqa: E402


def test_pass_on_engage_lanes():
    for txt in [
        "The number one thing is flipping — you can't do much with $1,000.",
        "Patience is the most underrated skill in business.",
        "Invest in yourself. Bet on your work ethic, not a get-rich scheme.",
        "Stop scrolling — your attention is the whole game on social.",
        "Self-awareness is the dirty little secret to happiness over money.",
        "Family first. Always. Then go kill it at work.",
    ]:
        g = G.check(txt)
        assert g["verdict"] == G.PASS, (txt, g)
    print("  ok: engage-lane FounderHQ content PASSes")


def test_caution_religion_and_celebrity():
    relig = G.check("Go to church and pray about it, trust god's plan.")
    assert relig["verdict"] == G.CAUTION and "religion" in relig["flags"], relig
    celeb = G.check("The whole Kardashian divorce drama is a marketing masterclass.")
    assert celeb["verdict"] == G.CAUTION and "celebrity drama / gossip" in celeb["flags"], celeb
    print("  ok: religion + celebrity gossip -> CAUTION with flags")


def test_block_avoid_lanes():
    cases = {
        "Honestly the Democrats lost that election because of attention.": "partisan politics",
        "After the mass shooting everyone had a hot take.": "tragedy hot-take",
        "This supplement is basically a cure for cancer.": "medical advice",
        "Buy Bitcoin now, this coin is going to the moon.": "specific investment pick",
    }
    for txt, label in cases.items():
        g = G.check(txt)
        assert g["verdict"] == G.BLOCK, (txt, g)
        assert label in g["flags"], (txt, g)
    print("  ok: politics / tragedy / medical / investment -> BLOCK")


def test_block_beats_caution():
    # Trips religion (CAUTION) AND tragedy (BLOCK) -> verdict must be BLOCK.
    g = G.check("They prayed at church after the terrorist bombing.")
    assert g["verdict"] == G.BLOCK, g
    assert {"religion", "tragedy hot-take"} <= set(g["flags"]), g
    print("  ok: BLOCK wins when both a BLOCK and a CAUTION lane match")


def test_no_false_positives_on_staples():
    # FounderHQ says these constantly — they must NOT trip avoid lanes.
    for txt in [
        "Invest in yourself before you invest in anything else.",
        "You're killing it — keep going.",
        "Oh my god, the patience this takes.",
        "Bet on your strengths, garage-sale your weaknesses.",
        "Day trading your attention is the only stock that matters.",
        # ASR truncation "ye-olds" (year-olds) must NOT trip the Kanye 'ye' alias;
        # naming creators as economic examples isn't gossip.
        "These 15 to 25 ye- olds make 100K flipping on eBay — not Charli or Logan Paul, the millions of others.",
    ]:
        g = G.check(txt)
        assert g["verdict"] == G.PASS, (txt, g)
    print("  ok: staples + 'ye-olds' ASR artifact stay PASS (no loose celebrity match)")


def test_screen_drops_block_keeps_rest():
    items = [
        {"text": "Patience beats talent over a long enough timeline."},   # PASS
        {"text": "Pray about it and trust the gospel."},                   # CAUTION
        {"text": "Buy this stock, guaranteed returns to the moon."},       # BLOCK -> dropped
    ]
    kept = G.screen(items, lambda it: it["text"])
    assert len(kept) == 2, kept
    verdicts = [k["guardrail"]["verdict"] for k in kept]
    assert G.BLOCK not in verdicts, verdicts
    assert any(v == G.CAUTION for v in verdicts) and any(v == G.PASS for v in verdicts)
    assert all("guardrail" in k for k in kept)
    print("  ok: screen() drops BLOCK silently, attaches guardrail to survivors")


def main() -> int:
    tests = [test_pass_on_engage_lanes, test_caution_religion_and_celebrity,
             test_block_avoid_lanes, test_block_beats_caution,
             test_no_false_positives_on_staples, test_screen_drops_block_keeps_rest]
    failed = 0
    print("Title Ideas guardrail tests")
    print("=" * 50)
    for fn in tests:
        try:
            fn()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {fn.__name__}: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 50)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
