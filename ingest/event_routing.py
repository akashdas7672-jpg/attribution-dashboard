"""Event-aware parent routing for Create Ticket — PURE matching, no I/O.

When a new ticket's name references a recent live event ("[IG Reel] … | The Ed
Mylett Show"), the ticket belongs under that event's dated parent
("2026-05-26 | The Ed Mylett Show"), not the monthly catch-all. This module is
the matcher only: it takes the ticket name and the already-fetched live event
registry rows (parent_events, era='live') and returns ranked candidates with
HUMAN-READABLE EVIDENCE. It never decides alone — the Create Ticket confirmation
step shows the proposal pre-selected, visible and changeable, with the monthly
parent as the explicit alternative. Auto-routing without that confirmation is
out of contract.

Matching rule (recon 2026-07-16, measured on 386 human tickets vs the 222-event
live registry — 2.1% fire rate, 6/8 clean, 2/8 same-venue ambiguity):
  * salient runs = contiguous non-scaffolding token runs of the event name
    (bracket groups stripped; the trend-corpus tokenizer, so possessives and
    casing behave identically to the audited matcher);
  * PHRASE evidence: any >=2-token contiguous sub-phrase of a salient run found
    in the ticket name ("ed mylett" inside "The Ed Mylett Show" — the recon FN
    "[IG] Ed Mylett Clips" is why sub-phrases, not whole runs);
  * SQUASHED evidence: a 2-token sub-phrase matching as one concatenated ticket
    token ("ask founderhq" ~ "#AskFounderHQ" -> askfounderhq);
  * RARE-TOKEN evidence: a single salient token only when it names <=RARE_DF
    events in the registry AND is >=5 chars ("1collectibles", "tapestry") — the
    df cap is the trend-corpus lesson: generic tokens are blocked by measurement,
    not by hand-curated lists;
  * RECENCY WINDOW: the ticket only matches events dated within
    [today - WINDOW_DAYS, today + LEAD_DAYS] — clips reference recent footage.

The Cannes lesson (two same-week events both named the venue) is NOT solved
here — it is unsolvable from the name alone. It is solved by the UI listing
EVERY candidate so the human picks the sibling they actually mean.
"""
from __future__ import annotations

import re
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from matcher.trend_corpus.tokens import tokenize, contains_phrase  # noqa: E402

# normalize() drops "#AskFounderHQ" WHOLE, so hashtags are unhashed (# removed,
# body kept) before tokenize. Deliberately NOT camel-split (anchors.py's other
# bridge): splitting "FounderHQ" -> "founder hq" would dissolve the distinctive
# token into scaffolding; the SQUASHED evidence pass bridges concat-vs-spaced.
_HASHTAG_RE = re.compile(r"#(\w+)")


def _unhash(text: str) -> str:
    return _HASHTAG_RE.sub(r"\1", text)

# Events older than this many days (vs today) are not routing candidates; a few
# days of lead lets a pre-created parent for tomorrow's shoot match.
WINDOW_DAYS = 45
LEAD_DAYS = 3

# A single token may carry a match alone only when it (a) names at most RARE_DF
# events in the registry, (b) is >= RARE_MIN_LEN chars, AND (c) appears in at
# most RARE_TITLE_DF historical ticket titles (the caller-supplied title_df
# map). (c) is the load-bearing gate — registry-rarity is NOT world-rarity:
# measured 2026-07-16 on 47,503 titles, true hooks sit at df<=8 (mylett 2,
# 1collectibles 3, bose 3, ronnen 6, barbell 8) while topical-coincidence FPs
# start at 22 (lemonade 22, cards 64, future 115, topps 590, social 1028).
# "cannes" at 9 is the deliberate boundary case: it stays in, and the candidate
# LIST names every same-venue sibling so the human picks. Do not raise the cap
# to fill the lane — re-measure before touching it.
RARE_DF = 2
RARE_MIN_LEN = 5
RARE_TITLE_DF = 10

MAX_CANDIDATES = 5

# Scaffolding tokens that never carry a match by themselves — lane labels,
# Founder-universe boilerplate, and venue filler measured in the 2026-07-16 recon.
# Kept deliberately small: the df cap does the systematic work.
STOP_TOKENS = frozenset({
    "fv", "founder", "prime", "founder", "x", "the", "a", "an", "of", "with", "w",
    "and", "at", "on", "in", "for", "to",
    "live", "interview", "onsite", "recording", "keynote", "speaker", "virtual",
    "stream", "day", "hold", "event", "session", "meeting", "recap", "video",
    "content", "shoot", "misc", "new", "york", "ny", "nyc", "la",
})

_BRACKET_RE = re.compile(r"\[[^\]]*\]")


def salient_runs(event_name: Optional[str]) -> list[list[str]]:
    """Contiguous non-scaffolding token runs of an event name, bracket groups
    ("[FV Onsite]", "[INTERVIEW]") stripped first. Pure."""
    if not event_name:
        return []
    toks = tokenize(_unhash(_BRACKET_RE.sub(" ", event_name)))
    runs: list[list[str]] = []
    cur: list[str] = []
    for t in toks:
        if t in STOP_TOKENS:
            if cur:
                runs.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        runs.append(cur)
    return runs


def _subphrases(run: list[str]) -> list[list[str]]:
    """All contiguous >=2-token sub-phrases of a run, LONGEST FIRST — the first
    hit is the strongest evidence."""
    out: list[list[str]] = []
    n = len(run)
    for length in range(n, 1, -1):
        for i in range(n - length + 1):
            out.append(run[i:i + length])
    return out


def token_df(texts) -> dict[str, int]:
    """Document frequency of every token across an iterable of texts (deduped
    per text). THE df-counting convention for both rarity gates — the registry
    side (below) and the title-corpus side (web/api.py) must count identically
    or RARE_DF and RARE_TITLE_DF are measured against different rulers."""
    df: dict[str, int] = {}
    for text in texts:
        for t in set(tokenize(_unhash(text or ""))):
            df[t] = df.get(t, 0) + 1
    return df


def registry_token_df(events: list[dict[str, Any]]) -> dict[str, int]:
    """How many events each salient token names — the rare-token gate's
    denominator. Computed over the SAME rows passed in; match_events passes the
    IN-WINDOW subset, so a venue with many out-of-window past events isn't
    permanently disqualified from single-token routing."""
    df: dict[str, int] = {}
    for ev in events:
        seen: set[str] = set()
        for run in salient_runs(ev.get("event_name")):
            seen.update(run)
        for t in seen:
            df[t] = df.get(t, 0) + 1
    return df


def _in_window(event_date: Optional[str], today: date,
               window_days: int, lead_days: int) -> bool:
    try:
        ev = date.fromisoformat((event_date or "")[:10])
    except (ValueError, TypeError):  # malformed OR non-string (defensive)
        return False
    return today - timedelta(days=window_days) <= ev <= today + timedelta(days=lead_days)


def _best_evidence(title_tokens: list[str], title_token_set: set[str],
                   runs: list[list[str]], df: dict[str, int],
                   title_df: Optional[dict[str, int]]) -> Optional[dict[str, Any]]:
    """Strongest single piece of evidence that the title references this event,
    or None. Kinds, strongest first: phrase (contiguous >=2-token run),
    squashed (2 tokens matching one concatenated title token), rare-token."""
    for run in runs:
        for sub in _subphrases(run):
            if contains_phrase(title_tokens, sub):
                return {"kind": "phrase", "text": " ".join(sub), "tokens": len(sub)}
    for run in runs:
        for i in range(len(run) - 1):
            squashed = run[i] + run[i + 1]
            if squashed in title_token_set:
                return {"kind": "squashed", "text": " ".join(run[i:i + 2]), "tokens": 2}
    # Single tokens carry a match only behind BOTH rarity gates. No title_df map
    # from the caller -> no rare-token evidence at all (conservative): a lone
    # token with unmeasured commonness is exactly the "social"/"future" FP class.
    if title_df is None:
        return None
    # Rare tokens are checked ANYWHERE in the salient runs, not only 1-token
    # runs — "cannes" inside "…Champagne Bar Cannes Kickoff" gates identically
    # to "(Cannes)", so same-venue siblings all surface for the human to pick.
    for run in runs:
        for t in run:
            if (len(t) >= RARE_MIN_LEN and df.get(t, 0) <= RARE_DF
                    and title_df.get(t, 0) <= RARE_TITLE_DF and t in title_token_set):
                return {"kind": "rare-token", "text": t, "tokens": 1}
    return None


def match_events(task_name: Optional[str], events: list[dict[str, Any]], *,
                 today: date, window_days: int = WINDOW_DAYS,
                 lead_days: int = LEAD_DAYS,
                 title_df: Optional[dict[str, int]] = None) -> list[dict[str, Any]]:
    """Ranked routing candidates for a ticket name against live registry rows.

    `events` rows need task_id / name / event_name / event_date (the
    parent_events columns). `title_df` is the token document-frequency map over
    HISTORICAL TICKET TITLES (see RARE_TITLE_DF) — omit it and single-token
    evidence is disabled entirely. Returns up to MAX_CANDIDATES of
    {task_id, name, event_name, event_date, evidence, extra_hits}, strongest
    first. Empty list = no proposal (monthly default stands)."""
    title_tokens = tokenize(_unhash(task_name or ""))
    if not title_tokens:
        return []
    title_token_set = set(title_tokens)
    windowed = [ev for ev in events
                if ev.get("task_id")
                and _in_window(ev.get("event_date"), today, window_days, lead_days)]
    # Rarity is measured among the events a ticket could actually route to —
    # counting the whole registry would let a venue's PAST events disqualify
    # its one current event from single-token routing forever.
    df = registry_token_df(windowed)

    out: list[dict[str, Any]] = []
    for ev in windowed:
        runs = salient_runs(ev.get("event_name"))
        evidence = _best_evidence(title_tokens, title_token_set, runs, df, title_df)
        if not evidence:
            continue
        # Tiebreak between same-evidence siblings (the two "Ask FounderHQ Ep NNN"
        # parents both squash-match): every OTHER salient token of the event
        # found anywhere in the title is one extra hit — "250" separates Ep 250
        # from Ep 251.
        salient = {t for run in runs for t in run}
        matched_evidence = set(evidence["text"].split())
        extra = len((salient - matched_evidence) & title_token_set)
        out.append({
            "task_id": str(ev["task_id"]),
            "name": ev.get("name"),
            "event_name": ev.get("event_name"),
            "event_date": ev.get("event_date"),
            "evidence": evidence,
            "extra_hits": extra,
        })

    # Rank: evidence kind, longer phrase, more corroborating tokens, then the
    # event CLOSEST to today (survivors of _in_window always parse).
    kind_rank = {"phrase": 0, "squashed": 1, "rare-token": 2}
    out.sort(key=lambda c: (
        kind_rank.get(c["evidence"]["kind"], 9),
        -c["evidence"]["tokens"],
        -c["extra_hits"],
        abs((date.fromisoformat(c["event_date"][:10]) - today).days),
    ))
    return out[:MAX_CANDIDATES]


def describe_evidence(candidate: dict[str, Any]) -> str:
    """One human sentence for the confirmation step: WHY this parent is proposed."""
    ev = candidate.get("evidence") or {}
    kinds = {"phrase": "name contains", "squashed": "name contains",
             "rare-token": "name mentions"}
    return f"{kinds.get(ev.get('kind'), 'matched')} “{ev.get('text', '')}”"
