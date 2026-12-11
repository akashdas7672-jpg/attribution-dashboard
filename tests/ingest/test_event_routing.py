"""Tests for ingest/event_routing.py — the pure event-aware routing matcher.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_event_routing.py

Pins the recon-measured behavior (2026-07-16): sub-phrase evidence (the
"[IG] Ed Mylett Clips" FN class), the df-capped rare-token gate, the
squashed-token bridge ("#AskFounderHQ" ~ "Ask FounderHQ"), the recency window,
sibling ranking via extra_hits, and that scaffolding tokens alone never match.
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from ingest import event_routing as er  # noqa: E402

TODAY = date(2026, 7, 16)


def ev(task_id, event_date, event_name):
    return {"task_id": task_id, "name": f"{event_date} | {event_name}",
            "event_name": event_name, "event_date": event_date}


REGISTRY = [
    ev("t-mylett", "2026-06-25", "The Ed Mylett Show"),
    ev("t-dadgang", "2026-07-03", "Founder Prime x Dad Gang"),
    ev("t-cannes-imp", "2026-06-24", "Founder Impromptu Interview (Cannes)"),
    ev("t-cannes-bar", "2026-06-22", "Chez Agency Champagne Bar Cannes Kickoff"),
    ev("t-1coll", "2026-07-10", "1Collectibles x Founder Virtual Q&A"),
    ev("t-agc-250", "2026-07-14", "Ask FounderHQ Ep 250"),
    ev("t-agc-251", "2026-07-15", "Ask FounderHQ Ep 251"),
    ev("t-old", "2026-01-05", "The Ed Mylett Show"),  # outside the window
    ev("t-tapestry", "2026-07-08", "[Train IRL] FV x Tapestry - New York, NY"),
]


def test_full_phrase_match():
    got = er.match_events("[IG Reel] Best question ever | The Ed Mylett Show",
                          REGISTRY, today=TODAY)
    assert got and got[0]["task_id"] == "t-mylett", got
    assert got[0]["evidence"]["kind"] == "phrase"
    assert "ed mylett" in got[0]["evidence"]["text"]


def test_subphrase_match_the_recon_fn():
    # The recon false negative: "[IG] Ed Mylett Clips" carries "ed mylett" but
    # not the full salient run "ed mylett show" — sub-phrases must catch it.
    got = er.match_events("[IG] Ed Mylett Clips", REGISTRY, today=TODAY)
    assert got and got[0]["task_id"] == "t-mylett", got
    assert got[0]["evidence"]["text"] == "ed mylett"


def test_window_excludes_stale_event():
    # Only the January Mylett event exists -> no candidate (45-day window).
    registry = [ev("t-old", "2026-01-05", "The Ed Mylett Show")]
    assert er.match_events("[IG] Ed Mylett Clips", registry, today=TODAY) == []


def test_registry_df_windowed_past_events_dont_disqualify():
    # A venue with many PAST events must not lose rare-token routing for its
    # one current event: df is measured over the IN-WINDOW subset only.
    registry = [ev("t-tap-1", "2025-09-01", "FV x Tapestry"),
                ev("t-tap-2", "2026-01-10", "FV x Tapestry Again"),
                ev("t-tap-3", "2026-07-08", "[Train IRL] FV x Tapestry - New York, NY")]
    got = er.match_events("[IG Reel] Behind the scenes at Tapestry", registry,
                          today=TODAY, title_df=TITLE_DF)
    assert got and got[0]["task_id"] == "t-tap-3", got


def test_no_match_returns_empty():
    assert er.match_events("[IG Reel] How to price your first NFT project",
                           REGISTRY, today=TODAY) == []


def test_scaffolding_tokens_never_match_alone():
    # "Founder", "interview", "recording" are scaffolding — a title made of them
    # must not match anything.
    assert er.match_events("[YT] Founder interview recording", REGISTRY, today=TODAY) == []


# Measured-shape title-df fixture: distinctive hooks rare, topical words common.
TITLE_DF = {"1collectibles": 3, "cannes": 9, "tapestry": 0, "mylett": 2,
            "future": 115, "social": 1028, "dreams": 183}


def test_rare_token_matches_distinctive_name():
    got = er.match_events("[IG Reel] You don't realize when you're 16 | 1Collectibles",
                          REGISTRY, today=TODAY, title_df=TITLE_DF)
    assert got and got[0]["task_id"] == "t-1coll", got
    assert got[0]["evidence"]["kind"] == "rare-token"


def test_rare_token_disabled_without_title_df():
    # No title_df map -> single-token evidence off entirely (conservative);
    # phrase evidence is unaffected.
    assert er.match_events("[IG Reel] You don't realize | 1Collectibles",
                           REGISTRY, today=TODAY) == []
    got = er.match_events("[IG] Ed Mylett Clips", REGISTRY, today=TODAY)
    assert got and got[0]["evidence"]["kind"] == "phrase"


def test_title_common_token_blocked_by_corpus_cap():
    # "future" is registry-rare (only Future CMO Evening) but appears in 115
    # ticket titles — the corpus cap must block it (the "social"/"future" FP
    # class from the 2026-07-16 replay).
    registry = REGISTRY + [ev("t-cmo", "2026-06-24", "Future CMO Evening")]
    got = er.match_events("[IG] Reel - The real world is the future | June - 2026",
                          registry, today=TODAY, title_df=TITLE_DF)
    assert got == [], got


def test_common_registry_token_lists_all_siblings():
    # "cannes" names two registry events (df=2 <= RARE_DF) so it may match, but
    # BOTH Cannes siblings must be offered — the human picks (the Cannes lesson).
    got = er.match_events("[IG REELS] Founder Built Agency - Cannes 3", REGISTRY,
                          today=TODAY, title_df=TITLE_DF)
    ids = {c["task_id"] for c in got}
    assert ids == {"t-cannes-imp", "t-cannes-bar"}, got


def test_hashtag_unhash_bridges_agc():
    # "#AskFounderHQ 250": normalize would drop the #tag whole; unhashing keeps
    # [askfounderhq, 250], the squashed bridge meets the spaced parent name, and
    # the extra-hit tiebreak ("250") must pick Ep 250 over Ep 251.
    got = er.match_events("[Larry Clip] Reply To Every Comment | #AskFounderHQ 250",
                          REGISTRY, today=TODAY)
    assert got and got[0]["task_id"] == "t-agc-250", got
    assert got[0]["evidence"]["kind"] == "squashed"
    assert {c["task_id"] for c in got} >= {"t-agc-250", "t-agc-251"}


def test_bare_camel_concat_squash_bridge():
    # A title writing "AskFounderHQ 251" bare (no #) keeps one concatenated token —
    # the squashed 2-token bridge must still meet "Ask FounderHQ Ep 251".
    got = er.match_events("[POD] AskFounderHQ 251 highlight", REGISTRY, today=TODAY)
    assert got and got[0]["task_id"] == "t-agc-251", got
    assert got[0]["evidence"]["kind"] == "squashed"


def test_spaced_agc_prefers_right_episode():
    got = er.match_events("[POD] Ask FounderHQ 251 clip batch", REGISTRY, today=TODAY)
    assert got and got[0]["task_id"] == "t-agc-251", got


def test_bracket_groups_stripped_from_event_side():
    # "[Train IRL]" must not contribute tokens; "tapestry" is the salient hook
    # (rare-token evidence, so the title-df map is required).
    got = er.match_events("[IG Reel] Behind the scenes at Tapestry", REGISTRY,
                          today=TODAY, title_df=TITLE_DF)
    assert got and got[0]["task_id"] == "t-tapestry", got


def test_empty_and_none_inputs():
    assert er.match_events("", REGISTRY, today=TODAY) == []
    assert er.match_events(None, REGISTRY, today=TODAY) == []
    assert er.match_events("[IG] Ed Mylett Clips", [], today=TODAY) == []


def test_describe_evidence_is_human():
    got = er.match_events("[IG] Ed Mylett Clips", REGISTRY, today=TODAY)
    line = er.describe_evidence(got[0])
    assert "ed mylett" in line and "contains" in line, line


def main() -> int:
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"  PASS {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL {fn.__name__}: {exc}")
    print(f"{len(fns) - failed}/{len(fns)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
