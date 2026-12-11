"""Second chances — main-handle video posts that came in UNDER a fixed views target.

The inverse of the Insights "what's working" scoreboard: instead of top performers,
this surfaces work that under-reached, so a person can decide whether it is worth
re-editing. Read-only — it writes nothing, anywhere.

WHAT THIS SURFACE IS NOT
  - It does NOT group automatically. Four measurement sessions established no
    automatic mechanism supports cut identity (lineage verification; cut-identity
    partial; caption-join validation: 47% precision, 0/13 recall), so the ONLY
    grouping shown is human-confirmed pairs from the Moment Pairing queue
    (web/moment_pairs.py, `_apply_moments`). Unconfirmed candidates never group
    anywhere. Stated on the surface itself — see `grouping_note`.
  - It carries NO editor attribution, and must never carry any. This is an
    underperformance list; editor names on it would constitute editor-vs-editor
    ranking. It reads `people` for ONE purpose only — the staff-name guard,
    which suppresses an event named after a team member (see `_staff_names`).
    It never reads credits or post_attribution, and no person's name is ever
    emitted in the payload; the guard only ever removes text.
  - It makes NO claim that re-editing improves performance. The verification found no
    evidence either way. "Worth a second look" is a prompt, not a promise.

THE METRIC
  Sprout VIEWS, never reach and never impressions. Read through the shared
  `api.LATEST_METRICS_CTE` — the same row-resolution every other Pulse surface uses,
  so a post's number here can never disagree with Insights or the deck — but taking
  `lm.views` RAW rather than `api.EFFECTIVE_VIEWS_SQL`, because that expression
  substitutes impressions for static formats (INSTAGRAM_MEDIA) and impressions are
  out of scope. On the video cohort the two are identical today (no cohort post is a
  static format); taking the raw column is what keeps that true if the cohort widens.

  Step 0 verified this reads the spine correctly: 2,103/2,103 posts agree with the
  production path, and 20/20 hand-checked posts agree with the live /api/post endpoint
  and a third independent join. See docs/second-chances-step0-recon-2026-07-28.

NULL-HONEST
  A post with no views figure is EXCLUDED and counted in `coverage.no_views` — it is
  never shown as zero. A post with a RECORDED 0 is also excluded and counted
  (`coverage.zero_view_excluded`), as a distinct state rather than a performance:
  the 2026-07-30 diagnosis probed every zero-view cohort post and found each was
  either removed/unavailable on its platform (Sprout keeps the shell and reports
  flat 0) or live with an implausible flat-0 figure (a measurement gap). Operator
  decision: neither ranks, neither counts as under target; both are listed in the
  payload (`zero_view_excluded`) with a cached keyless liveness classification.

WINDOW
  Trailing 90 days, and posts published within the last 14 days are excluded
  ENTIRELY — too new to judge. They are absent, not shown as pending; they are
  counted in `coverage.too_new` so the denominator stays visible.
"""
from __future__ import annotations

import re
import sqlite3
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from fastapi import FastAPI, HTTPException, Query

# ---------------------------------------------------------------------------- #
# The team-owned numbers. ONE named constant — these WILL change, and they must
# change in exactly one place. Never inline a target literal anywhere else.
# ---------------------------------------------------------------------------- #
VIEWS_TARGETS: dict[str, int] = {
    "youtube": 90_000,
    "instagram": 1_000_000,
    "facebook": 1_000_000,
    "linkedin": 200_000,
    "tiktok": 250_000,
}

# TRIAL REELS (operator decision 2026-07-31, option i): Instagram posts the
# team's cadence-surplus definition classifies as trials are judged against
# THIS bar, not the 1M main-feed bar — measured, 368 of 450 IG cards were
# trials mis-ranked against 1M. The definition is web/deck.py's audited
# machinery (_trial_day_buckets — burst-day reels beyond the day's curated
# ticketed slots; W27 reproduced within one, the delta being a since-bridged
# ticket), consumed here so the two surfaces can never disagree.
TRIAL_VIEWS_TARGET_INSTAGRAM = 100_000

# The single configurable channel list. TikTok SHIPPED 2026-07-30 by operator
# decision, exactly the way this tuple was designed to be flipped — one line,
# no scattered conditions anywhere else in this module or the UI. The caveat
# that held it out of v1 REMAINS TRUE and stays stated on the surface (info
# affordance): a possible 26% divergence between our TikTok view figures and
# TikTok's public page (5.07M vs 6.4M, unresolved by a Sprout digit-match).
ENABLED_CHANNELS: tuple[str, ...] = ("youtube", "instagram", "facebook", "linkedin", "tiktok")

WINDOW_DAYS = 90
TOO_NEW_DAYS = 14

SORTS: tuple[str, ...] = ("recent", "views", "shortfall")

# Founder's English flagship only — excludes the Video Experience tier, international
# and alt. Compared lowercased, matching api.FOUNDER_MAIN_HANDLES.
_MAIN_HANDLES: tuple[str, ...] = (
    "founder prime", "founder pr-i-me", "founderhq", "founderprime",
)

# Formats that are never original video work.
_EXCLUDED_FORMATS: tuple[str, ...] = (
    "INSTAGRAM_STORY", "TWITTER_REPLY", "RETWEET_COMMENT",
)

# The video test needs content_category, not just post_format. Every LinkedIn row
# is LINKEDIN_PERSONAL_POST — zero format information (db/schema.sql:110-112 says
# so explicitly) — so testing post_format alone yields ZERO LinkedIn video and
# would produce a false "LinkedIn has no video" result. Verified: the category
# fallback is what makes LinkedIn's 158 in-window videos visible at all.
_VIDEO_SQL = (
    "(p.post_format LIKE '%REEL%' OR p.post_format LIKE '%SHORT%' "
    "OR p.post_format LIKE '%VIDEO%' "
    "OR UPPER(COALESCE(p.content_category,'')) = 'VIDEO')"
)

# EVENT IDENTITY COMES FROM THE REGISTRY, NEVER FROM FREE TEXT.
#
# `parent_events` is the id-keyed registry of real event tickets, detected by the
# `YYYY-MM-DD | Name` convention (db/schema.sql:225-249). The documented join is
# content.top_level_parent = parent_events.task_id (db/schema.sql:41-44, :233) —
# "the parent_events join key". This module used to read content.parent_event
# instead: the IMMEDIATE parent's NAME as free text.
#
# Switching gains no coverage — measured, the registry returns the SAME 32 cards
# (docs/second-chances-parent-event-diagnosis-2026-07-29). It is worth doing for
# two reasons:
#   1. The registry carries event_date, clickup_url and a Drive footage_link at
#      100% coverage on the 38 reachable events. That is the path from "this post
#      underperformed" to "here is the raw footage".
#   2. The free-text field is not trustworthy as an event name. 8 ticket rows in
#      the DB carry an event-SHAPED parent_event with no registry row, and several
#      are the clip's own title leaked into the field, e.g.
#      '[IG Carousel] "I need to be a millionaire by 30" Emoji Meme + March | 2026]'.
#      Rendering that as an "event" would be a fabrication. So: no registry row
#      means no event, whatever the free text looks like.
#
# parent_event is still read, for ONE purpose only — telling "filed under a month
# bucket" apart from "no ticket at all", so the card can say which.
_MONTHS = ("january|february|march|april|may|june|july|august|september|"
           "october|november|december")
_MONTH_BUCKET = re.compile(
    rf"^\s*(?:{_MONTHS})\s*[-|/]?\s*\d{{4}}\s*$"
    rf"|^\s*\d{{4}}\s*[-|/]\s*(?:{_MONTHS})\s*$",
    re.IGNORECASE,
)

# `api.LATEST_METRICS_CTE` resolves the latest row PER source_system and then
# takes, per column, the value from the BEST-RANKED source that has one
# (api.METRIC_SOURCE_RANK — A.I.R. before Sprout, because the two do not count
# the same thing). Semantically that is exactly what this surface wants — it is
# what every other Pulse surface reads, so a post's number here can never
# disagree with Insights or the deck. But it materialises all ~50k posts and
# costs ~6.0s on the production DB, which is not a UI latency.
#
# This is that CTE restated with the metrics scan SCOPED to the cohort (the same
# trick web/deck_sentinels.py:169-197 uses), which lets idx_metrics_post do the
# work: ~6.0s -> well under a second. It is a performance restatement ONLY, and
# the risk of a restatement is silent drift, so tests/web/test_second_chances.py
# pins it: `test_scoped_cte_matches_the_shared_helper` asserts this returns the
# identical views figure to api.LATEST_METRICS_CTE for every cohort post, and
# fails the suite if the two ever diverge.
#
# ⚠️ The source RANK is imported, never restated. That is the half of this CTE
# that encodes a POLICY rather than a shape, and it is the half that would do
# real damage if the two copies disagreed: this surface would quietly report
# Sprout's number where the rest of the dashboard reports A.I.R.'s.
def _scoped_latest_views_cte() -> str:
    from web.api import METRIC_SOURCE_RANK, SOURCE_RANK_SQL  # noqa: PLC0415 — api attaches this module

    # Same shape as api.latest_metrics_cte: per-rank MAX + COALESCE rather than a
    # FIRST_VALUE window, because the window needs a sort this does not.
    picks = ", ".join(f"MAX(CASE WHEN pri = {i} THEN views END)"
                      for i in range(len(METRIC_SOURCE_RANK)))
    return f"""
    sc_ps AS (
      SELECT m.post_id, m.views, {SOURCE_RANK_SQL} AS pri
      FROM post_metrics m
      JOIN (SELECT post_id, source_system, MAX(captured_at) AS mc
            FROM post_metrics
            WHERE post_id IN (SELECT post_id FROM pop)
            GROUP BY post_id, source_system) l
        ON l.post_id = m.post_id AND l.source_system = m.source_system
       AND l.mc = m.captured_at
    ),
    lm AS (
      SELECT post_id,
             COALESCE({picks}, MAX(views)) AS views
      FROM sc_ps GROUP BY post_id
    )
"""

GROUPING_NOTE = (
    "Automatic cross-channel grouping is not available. Cards are grouped only "
    "where a human confirmed the pair in the Moment Pairing queue; otherwise "
    "the same cut posted to two channels appears here as two separate cards, and "
    "this section does not know they are related."
)

NUDGE_NOTE = (
    "Under its target is not a verdict on the work. Whether a re-edit performs "
    "better has not been measured either way."
)


_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _safe_url(url: Optional[str]) -> Optional[str]:
    """http(s) only. parent_events.clickup_url and footage_link are uncontrolled
    ClickUp input; the client already refuses other schemes, but the API is its
    own contract and should not promise to hand back a `javascript:` URL."""
    if not url:
        return None
    u = url.strip()
    return u if u.lower().startswith(("http://", "https://")) else None


def _safe_date(value: Optional[str]) -> Optional[str]:
    """YYYY-MM-DD or nothing — parent_events.event_date is parsed from a
    hand-typed ticket name, so it is not guaranteed well-formed."""
    if not value:
        return None
    v = value.strip()
    return v if _ISO_DATE.match(v) else None


def _classify_parent(registry_name: Optional[str], free_text: Optional[str]) -> str:
    """'event' | 'month_bucket' | 'none' — exhaustive, never a silent blank.

    Only a REGISTRY row makes something an event (see the note above: free text
    contains leaked ticket titles). Free text decides only whether a non-event
    parent is a named month bucket or nothing worth naming.
    """
    if registry_name and registry_name.strip():
        return "event"
    if free_text and _MONTH_BUCKET.match(free_text.strip()):
        return "month_bucket"
    return "none"


def _tokens(text: Optional[str]) -> list[str]:
    """Normalised word tokens: accent-folded, case-folded, punctuation dropped.

    Matching on tokens rather than substrings is what makes the guard robust to
    the things hand-typed ClickUp names actually do — "Grant, Mateo",
    a double space, or "Thomas" for "Thomás" all normalise to the same tokens.
    """
    if not text:
        return []
    flat = unicodedata.normalize("NFKD", text)
    flat = "".join(ch for ch in flat if not unicodedata.combining(ch))
    return [t for t in re.split(r"[^0-9a-z]+", flat.casefold()) if t]


def _staff_names(conn: sqlite3.Connection) -> dict:
    """{normalised token tuple -> display name} of people the guard can match.

    Two filters, both load-bearing, both measured against the real table rather
    than assumed:

    * `is_automated = 0`. `people` carries documented non-human credit entities
      (db/schema.sql:30 names "Larry, Perplexity Computers"). "Larry" as a match
      key censors "Founder x Larry Ellison", which is a legitimate external event.

    * At least TWO tokens. 5 of the 23 real rows are single tokens — Larry,
      Nell, Sam, Siddhant, Thomás. A single token cannot identify a person
      inside a free-text event name without catching unrelated people who happen
      to share it. Those rows are therefore UNMATCHABLE, and that is logged once
      per request rather than left as a silent hole: the guard's blind spot is
      stated, not hidden.

    Note `people` is a CREDIT registry — "anyone who can be credited (editors,
    repurposers, posters)", db/schema.sql:23 — not an HR roster. It includes
    external freelancers (kept: a freelance editor's name on an underperformance
    list is the same problem) and misses any employee who has never been
    credited. The guard is therefore best-effort over the population the DB
    actually knows about, not a complete staff list. Stated so nobody mistakes it
    for one.
    """
    try:
        rows = conn.execute(
            "SELECT display_name, drive_email FROM people "
            "WHERE display_name IS NOT NULL AND COALESCE(is_automated, 0) = 0"
        ).fetchall()
    except sqlite3.Error as exc:  # noqa: BLE001 — table absent on a partial DB
        # Loud, not silent: with no name list the guard cannot fire, and a
        # surface that silently stops guarding is worse than one that never did.
        print(f"[second_chances] WARNING: cannot read `people`, staff-name guard "
              f"is INACTIVE this request ({exc})", file=sys.stderr)
        return {"full": {}, "first": {}}
    out: dict[tuple[str, ...], str] = {}
    firsts: dict[str, str] = {}
    unmatchable: list[str] = []
    for r in rows:
        name = (r["display_name"] or "").strip()
        toks = tuple(_tokens(name))
        # First-name tokens come from the display name AND the work email's
        # local part, because 4 real rows carry only a first name as their
        # display_name but a firstname.lastname email.
        for src in (toks, tuple(_tokens((r["drive_email"] or "").split("@")[0]))):
            if src:
                firsts.setdefault(src[0], name)
        if len(toks) < 2:
            if name:
                unmatchable.append(name)
            continue
        out[toks] = name
    if unmatchable:
        print(f"[second_chances] staff-name guard: {len(unmatchable)} name(s) are "
              f"a single token and cannot be matched on their own "
              f"({', '.join(sorted(unmatchable))}); they are still covered by the "
              f"two-first-names rule", file=sys.stderr)
    return {"full": out, "first": firsts}


def _match_staff(event_name: Optional[str], staff: dict) -> Optional[str]:
    """The display name of a matching team member, else None. Two rules:

    1. FULL NAME — every token of a person's name appears as a whole token in
       the event name. Order-independent, so "Grant, Mateo" matches;
       token-based, so "Hilarry" does not match "Larry" and "JJ Brown" does not
       match "JJ B".

    2. TWO FIRST NAMES — two or more distinct staff first names co-occurring.
       One first name is not evidence (measured: "Founder x Larry Ellison",
       "Larry King Tribute Panel", "[Train] TGV Writing Time" are all external
       or incidental). Two together is: on the 263 production event names this
       rule fires exactly once, on "Sam+Mateo Q&A" — two internal people
       whose display names are single tokens and which rule 1 therefore cannot
       see. Zero false positives measured.
    """
    ev = set(_tokens(event_name))
    if not ev:
        return None
    for toks, display in staff["full"].items():
        if ev.issuperset(toks):
            return display
    hits = sorted(t for t in ev if t in staff["first"])
    if len(hits) >= 2:
        return " + ".join(staff["first"][h] for h in hits)
    return None



def _confirmed_components(conn: sqlite3.Connection) -> tuple[dict, dict, dict]:
    """Connected components over HUMAN-CONFIRMED pairs only — the single
    grouping mechanism on this surface. Returns ({root: [post_ids]},
    {root: {provenances}}, {root: latest HUMAN decided_at — seeds excluded});
    all empty when the table is absent (deploy gap) or holds no confirmed
    rows."""
    try:
        pairs = conn.execute(
            "SELECT post_a, post_b, provenance, decided_by, decided_at "
            "FROM moment_pairs WHERE decision = 'confirmed'").fetchall()
    except sqlite3.Error:
        return {}, {}, {}
    if not pairs:
        return {}, {}, {}
    # A self-pair (post_a == post_b — schema-legal, review-caught) would form a
    # single-member component: _apply_moments skips those, the band would not,
    # and the post would render TWICE (a 1-chance "moment" plus a single card).
    pairs = [r for r in pairs if r["post_a"] != r["post_b"]]
    if not pairs:
        return {}, {}, {}
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        parent.setdefault(a, a)
        parent.setdefault(b, b)
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    for r in pairs:
        union(r["post_a"], r["post_b"])
    prov: dict[str, set] = {}
    confirmed_at: dict[str, str] = {}
    for r in pairs:
        root = find(r["post_a"])
        prov.setdefault(root, set()).add(r["provenance"])
        if r["decided_by"] != "seed" and r["decided_at"]:
            if r["decided_at"] > confirmed_at.get(root, ""):
                confirmed_at[root] = r["decided_at"]
    members: dict[str, list[str]] = {}
    for pid in list(parent):
        members.setdefault(find(pid), []).append(pid)
    return members, prov, confirmed_at


def _apply_moments(conn: sqlite3.Connection, out: list[dict]) -> dict:
    """Group payload rows into moments via HUMAN-CONFIRMED pairs only.

    Connected components over moment_pairs WHERE decision='confirmed' — pending,
    rejected and unsure rows never group anything (tested). Additive by design:
    grouped rows gain moment_* fields; ungrouped rows are left byte-identical to
    the pre-moment payload, and when the table is absent (deploy gap) or empty
    this is a no-op — the flat list ships exactly as before.

    chance = 1-based publish-order index among the component members present in
    THIS payload. Confirmed members outside the payload are counted in
    moment_outside and stated on the card — never silently implied absent. The
    COMPLETE set of reasons a confirmed member can be outside: over its target,
    too new (<14d), outside the 90-day window, no views figure, a recorded-zero
    figure (excluded as removed/unavailable/suspect — fault 1), or on a channel
    not in ENABLED_CHANNELS (none today — all five ship; the gate remains). Card
    copy must stay a complete list — review caught it asserting a closed list
    of three and being wrong for the TikTok case.
    """
    members, prov, _confirmed_at = _confirmed_components(conn)
    if not members:
        return {}

    in_payload = {r["post_id"]: r for r in out}
    moments: dict[str, dict] = {}
    for root, mem in members.items():
        shown = [in_payload[m] for m in mem if m in in_payload]
        if len(shown) < 1:
            continue
        # A component with ONE payload row still gets its moment fields when the
        # component has other (outside) members — the card must say "1 more
        # attempt exists, outside this list" rather than render as unrelated.
        if len(shown) == 1 and len(mem) == 1:
            continue
        shown.sort(key=lambda r: r["published_at"])
        for i, r in enumerate(shown):
            r["moment_id"] = root
            r["chance"] = i + 1
            r["moment_size_shown"] = len(shown)
            r["moment_total"] = len(mem)
            r["moment_outside"] = len(mem) - len(shown)
            r["moment_provenance"] = sorted(prov.get(root, set()))
        moments[root] = {
            "members_shown": len(shown), "members_total": len(mem),
            "provenance": sorted(prov.get(root, set())),
        }
    return moments



ZERO_VIEW_NOTE = (
    "A flat zero is not a performance. Measured 2026-07-30: of the zero-view "
    "cohort posts, most were removed or unavailable on the platform (Sprout "
    "keeps the shell and reports 0), and the rest are live videos whose flat-0 "
    "figure is implausible — a measurement gap, not an audience. Both are "
    "excluded from the list and the under-target totals, and counted here."
)


def _probe_liveness(platform: str, permalink: Optional[str],
                    native_id: Optional[str]) -> str:
    """Is the post still up on its platform? Keyless oEmbed for YouTube and
    TikTok (verified 2026-07-30: 200 live / 403 restricted / 404-400 gone);
    no anonymous route exists for IG/FB/LinkedIn -> 'unknown'. READ-ONLY
    against the platform; failures degrade to 'unknown', never an exception."""
    try:
        import requests  # noqa: PLC0415
        if platform == "youtube" and native_id:
            r = requests.get(
                "https://www.youtube.com/oembed",
                params={"url": f"https://www.youtube.com/watch?v={native_id}",
                        "format": "json"}, timeout=2.5)
            # Only DEFINITIVE codes classify; a 429/5xx/redirect is the
            # platform having a moment, not a statement about the video
            # (review caught 429 -> "removed" persisting 24h).
            return {200: "live", 403: "unavailable", 404: "removed"}.get(
                r.status_code, "unknown")
        if platform == "tiktok" and permalink:
            r = requests.get("https://www.tiktok.com/oembed",
                             params={"url": permalink}, timeout=2.5)
            return {200: "live", 400: "removed", 404: "removed"}.get(
                r.status_code, "unknown")
    except Exception:  # noqa: BLE001 — network trouble must never break the list
        return "unknown"
    return "unknown"


def _zero_liveness(zero_rows: list[dict]) -> dict:
    """Classify zero-view posts, cached 24h in OUR SQLite (media_liveness) so
    the request path probes each post at most once a day (<=handful of keyless
    GETs). The EXCLUSION never depends on the probe — views=0 is out either
    way (operator decision 2026-07-30); the probe only labels the split
    (removed / unavailable / live-but-suspect)."""
    if not zero_rows:
        return {}
    import time  # noqa: PLC0415
    from db import db as dbmod  # noqa: PLC0415
    now = datetime.now(timezone.utc)
    out: dict = {}
    # Hard wall budget for the whole probe pass: this runs in the request
    # thread. Past the deadline, remaining posts report 'unknown' (uncached,
    # so a later request finishes the job). 'unknown' probe results are also
    # never cached — transient trouble must not stick for 24h.
    deadline = time.monotonic() + 8.0
    wconn = None
    try:
        wconn = dbmod.get_connection()
        wconn.execute("""CREATE TABLE IF NOT EXISTS media_liveness (
            post_id TEXT PRIMARY KEY, status TEXT NOT NULL,
            checked_at TEXT NOT NULL)""")
        for r in zero_rows:
            row = wconn.execute(
                "SELECT status, checked_at FROM media_liveness WHERE post_id = ?",
                (r["post_id"],)).fetchone()
            fresh = False
            if row:
                try:
                    ts = datetime.fromisoformat(row["checked_at"])
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    fresh = (now - ts).total_seconds() < 86400
                except (ValueError, TypeError):
                    fresh = False   # foreign/garbled cache row -> re-probe
            if fresh:
                out[r["post_id"]] = row["status"]
                continue
            if time.monotonic() > deadline:
                out[r["post_id"]] = "unknown"
                continue
            status = _probe_liveness(r["channel"], r.get("permalink"),
                                     r.get("native_post_id"))
            out[r["post_id"]] = status
            if status != "unknown":
                wconn.execute(
                    "INSERT INTO media_liveness (post_id, status, checked_at) "
                    "VALUES (?,?,?) ON CONFLICT(post_id) DO UPDATE SET "
                    "status=excluded.status, checked_at=excluded.checked_at",
                    (r["post_id"], status, now.isoformat()))
        wconn.commit()
    except sqlite3.Error:
        for r in zero_rows:
            out.setdefault(r["post_id"], "unknown")
    finally:
        if wconn is not None:
            try:
                wconn.close()
            except sqlite3.Error:
                pass
    return out


def _moment_band(conn: sqlite3.Connection, as_of, channels: list[str],
                 trial_ids: Optional[set] = None) -> tuple[list, int]:
    """The persistent moment band: every human-confirmed moment, assembled over
    the FULL spine — not the 90-day window. Moments must not compete on recency:
    the seed moments are May-dated and were measured ageing out of the flat list
    within weeks (Part 1 diagnosis, docs/moment-cards-not-rendering-2026-07-30);
    this band is where they live permanently. Window/recency appear here only as
    per-leg CONTEXT flags (too_new, out_of_window), never as exclusions.

    Included: moments with >=1 leg on a channel in `channels`. Returns
    (band, off_list_count) where off_list_count is the number of confirmed
    moments living ENTIRELY on channels outside ENABLED_CHANNELS (none today —
    all five channels ship) — counted and stated, never silently dropped.

    Honesty rules enforced here:
      - A channel with no confirmed leg is 'not_confirmed' (the matcher could
        have proposed and no human confirmed) — NEVER "not posted". LinkedIn is
        'cant_check': its URL forms cannot be keyed (measured 0/256), so absence
        of a confirmed LinkedIn leg carries no information at all.
      - views=None is status 'no_views', never rendered as 0.
      - ratio_to_prior only against a SAME-CHANNEL prior leg (cross-channel raw
        ratios are dominated by platform base rates; cross-channel comparison is
        what pct_of_target is for).
      - The staff-name guard applies to event names here exactly as on the flat
        list; no editor attribution of any kind.
    """
    members, prov, confirmed_at = _confirmed_components(conn)
    if not members:
        return [], 0

    all_ids = sorted({pid for mem in members.values() for pid in mem})
    qs = ",".join("?" for _ in all_ids)
    # Latest views via the scoped restatement of api.LATEST_METRICS_CTE (the
    # equivalence is pinned by test_scoped_cte_matches_the_shared_helper); pop
    # here is just the member list.
    rows = conn.execute(f"""
        WITH pop AS (SELECT post_id FROM posts WHERE post_id IN ({qs})),
        {_scoped_latest_views_cte()}
        SELECT p.post_id, p.platform, p.published_at, p.permalink,
               p.native_post_id, p.post_format, ct.title AS title,
               lm.views AS views,
               post_key(p.permalink) AS k
        FROM posts p
        LEFT JOIN content ct ON ct.content_id = p.content_id AND ct.origin = 'sprout'
        LEFT JOIN lm ON lm.post_id = p.post_id
        WHERE p.post_id IN ({qs})
    """, [*all_ids, *all_ids]).fetchall()
    info = {r["post_id"]: r for r in rows}

    # Registry events for the member permalink keys — same bridge shape and same
    # one-event guarantee as the flat list (single event_task per key; >1 event
    # behind a key names nothing).
    keys = sorted({r["k"] for r in rows if r["k"]})
    events: dict[str, sqlite3.Row] = {}
    if keys:
        kqs = ",".join("?" for _ in keys)
        events = {b["k"]: b for b in conn.execute(f"""
            SELECT post_key(cp.permalink) AS k,
                   MIN(CASE WHEN pe0.task_id IS NOT NULL THEN ct.top_level_parent END)
                       AS event_task,
                   COUNT(DISTINCT pe0.task_id) AS n_events
            FROM posts cp
            JOIN content ct ON ct.content_id = cp.content_id
            LEFT JOIN parent_events pe0 ON pe0.task_id = ct.top_level_parent
            WHERE cp.source = 'clickup' AND cp.permalink IS NOT NULL
              AND post_key(cp.permalink) IN ({kqs})
            GROUP BY post_key(cp.permalink)
        """, keys).fetchall()}
    staff = _staff_names(conn)

    win_start = (as_of - timedelta(days=WINDOW_DAYS)).isoformat()
    cutoff = (as_of - timedelta(days=TOO_NEW_DAYS)).isoformat()
    channel_order = {ch: i for i, ch in enumerate(VIEWS_TARGETS)}

    band: list[dict] = []
    off_list = 0
    for root, mem in members.items():
        # A NULL published_at is schema-legal (db/schema.sql:139) and the pair
        # cohort doesn't filter it; such a member cannot be placed in a chance
        # chain, so it counts as unresolved (stated on the card) instead of
        # TypeError-ing the whole endpoint.
        legs = sorted((info[m] for m in mem
                       if m in info and info[m]["published_at"] is not None),
                      key=lambda r: r["published_at"])
        if not legs:
            continue  # no member resolvable in this copy of the DB
        leg_channels = {r["platform"] for r in legs}
        if not leg_channels & set(ENABLED_CHANNELS):
            off_list += 1          # a moment entirely off the enabled channels
            continue
        if not leg_channels & set(channels):
            continue               # channel filter active; no leg on it

        # Event: first leg (publish order) with an unambiguous registry event
        # whose name survives the staff guard. Guarded exactly like the flat list.
        event = None
        for r in legs:
            b = events.get(r["k"]) if r["k"] else None
            if b is None or b["event_task"] is None or (b["n_events"] or 0) > 1:
                continue
            pe = conn.execute(
                "SELECT COALESCE(NULLIF(TRIM(event_name),''), name) AS event_name, "
                "event_date, clickup_url, footage_link, task_id "
                "FROM parent_events WHERE task_id = ?",
                (b["event_task"],)).fetchone()
            if pe is None or _match_staff(pe["event_name"], staff):
                continue
            event = {"name": pe["event_name"],
                     "date": _safe_date(pe["event_date"]),
                     "url": _safe_url(pe["clickup_url"]),
                     # For the draft-ticket prefill: the Drive footage route +
                     # the registry task id (the parent_choice pointer).
                     "footage": _safe_url(pe["footage_link"]),
                     "task_id": pe["task_id"]}
            break

        chance_of = {r["post_id"]: i + 1 for i, r in enumerate(legs)}
        by_channel: dict[str, list] = {}
        for r in legs:
            by_channel.setdefault(r["platform"], []).append(r)

        ch_rows = []
        for ch in sorted(by_channel, key=lambda c: channel_order.get(c, 99)):
            target = VIEWS_TARGETS.get(ch)
            out_legs, prior_views = [], None
            for r in by_channel[ch]:
                views = r["views"]
                is_trial = bool(trial_ids) and r["post_id"] in trial_ids
                if is_trial:
                    target_for_leg = TRIAL_VIEWS_TARGET_INSTAGRAM
                else:
                    target_for_leg = target
                if views is None:
                    status = "no_views"
                elif views == 0:
                    # Same distinct state as the flat list (fault 1): a flat 0
                    # is removed/unavailable or a measurement gap, never a
                    # performance. Review caught the band path bypassing the
                    # exclusion — one queue confirm away from a tombstone
                    # leading the card sort and mounting as the player.
                    status = "zero_excluded"
                elif target_for_leg is None:
                    status = "no_target"
                else:
                    status = "cleared" if views >= target_for_leg else "under"
                ratio = (round(views / prior_views, 2)
                         if views not in (None, 0) and prior_views else None)
                out_legs.append({
                    "post_id": r["post_id"],
                    "chance": chance_of[r["post_id"]],
                    "post_format": r["post_format"],
                    "published_at": r["published_at"],
                    "views": views,
                    # Trial legs are judged (and displayed) against the trial
                    # bar; the pill says which bar it used.
                    "trial": is_trial,
                    "trial_bar": TRIAL_VIEWS_TARGET_INSTAGRAM if is_trial else None,
                    # Served sentence for EVERY leg — originals and hits
                    # included (operator 2026-08-09: position-1 tiles render
                    # their stat). Same formatter as the weekly rows; lazy
                    # import (sc_weekly imports this module — cycle guard).
                    "stat_sentence": __import__("web.sc_weekly", fromlist=["x"]).stat_sentence(
                        ("unreported" if views in (None, 0)
                         else "hit" if status == "cleared"
                         else "no_target" if status == "no_target" else "miss"),
                        views, target_for_leg, is_trial,
                        prior_views if status == "no_target" else None),
                    "pct_of_target": (round(views / target_for_leg * 100, 2)
                                      if views not in (None, 0) and target_for_leg else None),
                    "status": status,
                    "too_new": r["published_at"] >= cutoff,
                    "out_of_window": r["published_at"] < win_start,
                    "off_list": ch not in ENABLED_CHANNELS,
                    "ratio_to_prior": ratio,
                    "permalink": r["permalink"] or None,
                })
                if views:      # None and 0 both stay out of the ratio chain
                    prior_views = views
            ch_rows.append({"channel": ch, "target": target, "legs": out_legs})

        # Channels this list covers where the moment has NO confirmed leg.
        # 'not_confirmed' — the matcher could have proposed one and no human
        # confirmed it — except LinkedIn, whose links cannot be keyed at all
        # (measured 0/256): absence there is 'cant_check', not evidence.
        absent = [{"channel": ch,
                   "reason": "cant_check" if ch == "linkedin" else "not_confirmed"}
                  for ch in ENABLED_CHANNELS if ch not in by_channel]

        latest_under = [c["channel"] for c in ch_rows
                        if c["channel"] in ENABLED_CHANNELS and c["legs"]
                        and c["legs"][-1]["status"] == "under"]
        worst = [c["legs"][-1]["pct_of_target"] for c in ch_rows
                 if c["channel"] in ENABLED_CHANNELS
                 and c["legs"][-1]["pct_of_target"] is not None]
        title = next((r["title"] for r in legs if r["title"]), None)
        yt = next((r for r in legs
                   if r["platform"] == "youtube" and r["native_post_id"]), None)

        band.append({
            "moment_id": root,
            "title": title,
            "event": event,
            "thumbnail": (f"https://i.ytimg.com/vi/{yt['native_post_id']}/hqdefault.jpg"
                          if yt else None),
            "provenance": sorted(prov.get(root, set())),
            # Latest HUMAN queue confirmation (seed loads excluded) — the
            # "grouped recently" cue; null for purely seeded moments.
            "last_confirmed_at": confirmed_at.get(root),
            "members_total": len(mem),
            "members_unresolved": len(mem) - len(legs),
            "chances_used": len(legs),
            "repeat_on_a_channel": any(len(v) > 1 for v in by_channel.values()),
            "first_published": legs[0]["published_at"],
            "last_published": legs[-1]["published_at"],
            "channels": ch_rows,
            "absent_channels": absent,
            "channels_under_target": latest_under,
            "worst_pct_of_target": min(worst) if worst else None,
        })

    band.sort(key=lambda m: m["last_published"], reverse=True)
    return band, off_list


# The classification is EXPENSIVE (deck's buckets run the unscoped
# LATEST_METRICS_CTE — the ~6-7s full scan this module's scoped CTE exists to
# avoid; review-measured 17x on compute()). It also changes at most when the
# window rolls or a ticket bridges, so it is cached in-process by its window
# key. First request after boot/expiry pays the scan; everything else is a
# dict hit. Single uvicorn worker in production, so module state suffices.
_TRIAL_CACHE: dict = {}
_TRIAL_CACHE_TTL_S = 900


def _instagram_trial_ids(conn: sqlite3.Connection, start: str, end: str) -> set:
    """Post-ids of Instagram trial reels — the deck's cadence-surplus
    definition, called at request time (deferred imports keep the module graph
    acyclic). The window is widened ONE ET DAY on each edge before bucketing:
    the deck classifies by America/New_York calendar day while this surface's
    population is UTC-prefixed, so a post published 00:00-03:59 UTC on the
    window's first day belongs to the PRIOR ET day (review caught two live
    cards mis-barred by exactly this), and a cutoff-edge burst day needs its
    post-cutoff reels to get its curated-slot math right. Over-classification
    beyond the shown population is harmless — ids are only ever intersected
    with shown rows. Degrades to 'no trials' on any failure: a classification
    hiccup must never take the surface down or silently re-bar a post."""
    import time  # noqa: PLC0415
    key = (start, end)
    hit = _TRIAL_CACHE.get(key)
    if hit and time.monotonic() - hit[1] < _TRIAL_CACHE_TTL_S:
        return hit[0]
    try:
        from datetime import date as _date  # noqa: PLC0415
        from web import api  # noqa: PLC0415
        from web import deck  # noqa: PLC0415
        wide_start = (_date.fromisoformat(start[:10]) - timedelta(days=1)).isoformat()
        wide_end = (_date.fromisoformat(end[:10]) + timedelta(days=1)).isoformat()
        buckets = deck._trial_day_buckets(conn, api, "instagram", wide_start, wide_end)
        ids = {r["post_id"]
               for reels, flagship, _m in buckets.values()
               for r in reels if r["post_id"] not in flagship}
        _TRIAL_CACHE.clear()          # one window at a time; no unbounded growth
        _TRIAL_CACHE[key] = (ids, time.monotonic())
        return ids
    except Exception:  # noqa: BLE001 — classification is additive, never fatal
        print("[second_chances] trial classification failed — no rows "
              "re-barred this request", file=sys.stderr)
        return set()


def compute(conn: sqlite3.Connection, as_of, channel: Optional[str] = None,
            sort: str = "recent") -> dict:
    """The whole payload: qualifying rows + the denominators behind them.

    `as_of` is injected (a date) rather than read from the clock in here, so the
    result is reproducible and the tests can pin a window.
    """
    from web import api  # noqa: PLC0415 — request-time, avoids an import cycle

    channels = [channel] if channel else list(ENABLED_CHANNELS)
    for ch in channels:
        if ch not in ENABLED_CHANNELS:
            raise HTTPException(
                status_code=422,
                detail=f"channel must be one of {', '.join(ENABLED_CHANNELS)}",
            )
    if sort not in SORTS:
        raise HTTPException(status_code=422,
                            detail=f"sort must be one of {', '.join(SORTS)}")

    win_start = (as_of - timedelta(days=WINDOW_DAYS)).isoformat()
    cutoff = (as_of - timedelta(days=TOO_NEW_DAYS)).isoformat()

    handles = ",".join("?" for _ in _MAIN_HANDLES)
    excl = ",".join("?" for _ in _EXCLUDED_FORMATS)
    plats = ",".join("?" for _ in channels)

    # published_at is a uniform 'YYYY-MM-DDTHH:MM:SSZ' string across this cohort,
    # so comparing against a bare date literal is prefix-ordered and correct:
    # '2026-07-14T00:00:00Z' >= '2026-07-14' and '2026-07-13T23:59:59Z' < it.
    sql = f"""
    WITH pop AS (
      SELECT p.post_id, p.platform, p.published_at, p.post_format, p.permalink,
             p.native_post_id, ct0.title AS title
      FROM posts p
      LEFT JOIN content ct0 ON ct0.content_id = p.content_id AND ct0.origin = 'sprout'
      WHERE p.source = 'sprout'
        AND LOWER(p.handle) IN ({handles})
        AND COALESCE(p.post_format,'') NOT IN ({excl})
        AND {_VIDEO_SQL}
        AND p.published_at >= ?
        AND p.platform IN ({plats})
    ),
    {_scoped_latest_views_cte()},
    bridge AS (
      -- The ONLY ticket linkage for Sprout posts is the permalink key: their
      -- content_id points at origin='sprout' shell rows that carry no ticket
      -- (verified: 0 of 2,103 resolve a parent that way).
      --
      -- The event comes from parent_events via content.top_level_parent, which
      -- db/schema.sql:41 calls "the parent_events join key".
      --
      -- This picks ONE task_id and the outer query joins the registry once on
      -- it, so every registry column is guaranteed to come from the SAME event
      -- row. An earlier shape took an independent MAX() per column, which lets
      -- name/date/ticket come from one event and the FOOTAGE LINK from another
      -- whenever a permalink key resolves two events — i.e. it would send
      -- someone to the wrong shoot's raw footage, silently. That is impossible
      -- by construction here. n_events is kept and USED: >1 means the key is
      -- genuinely ambiguous and the card declines to name an event at all.
      --
      -- MIN(parent_event) is deterministic and, on the values that actually
      -- occur, prefers the clean "YYYY-MM-DD | Name" over a bracket-prefixed
      -- leaked ticket title ('[' sorts after digits). The field is only used to
      -- detect a month bucket, never to name an event.
      SELECT post_key(cp.permalink) AS k,
             MIN(ct.parent_event)   AS parent_event,
             MIN(CASE WHEN pe0.task_id IS NOT NULL THEN ct.top_level_parent END)
                                    AS event_task,
             COUNT(DISTINCT pe0.task_id) AS n_events
      FROM posts cp
      JOIN content ct ON ct.content_id = cp.content_id
      LEFT JOIN parent_events pe0 ON pe0.task_id = ct.top_level_parent
      WHERE cp.source = 'clickup' AND cp.permalink IS NOT NULL
        AND post_key(cp.permalink) IS NOT NULL
      GROUP BY post_key(cp.permalink)
    )
    SELECT p.post_id, p.platform, p.published_at, p.post_format, p.permalink,
           p.native_post_id, p.title AS title,
           lm.views AS views,
           b.parent_event AS parent_event,
           b.n_events     AS n_events,
           -- event_name is nullable; parent_events.name is NOT NULL, so the
           -- fallback means a registry row can never present as "no event".
           COALESCE(NULLIF(TRIM(pe.event_name), ''), pe.name) AS event_name,
           pe.event_date   AS event_date,
           pe.clickup_url  AS event_url,
           pe.footage_link AS footage_link
    FROM pop p
    LEFT JOIN lm ON lm.post_id = p.post_id
    LEFT JOIN bridge b ON b.k = post_key(p.permalink)
    LEFT JOIN parent_events pe ON pe.task_id = b.event_task
    """
    params = [*_MAIN_HANDLES, *_EXCLUDED_FORMATS, win_start, *channels]
    rows = conn.execute(sql, params).fetchall()

    coverage = {ch: dict(in_window=0, too_new=0, considered=0, no_views=0,
                         zero_view_excluded=0, trials_classified=0,
                         trials_cleared=0,
                         under_target=0, at_or_over=0, events_withheld=0,
                         events_ambiguous=0)
                for ch in channels}
    out: list[dict] = []
    zero_excluded: list[dict] = []
    # Unconditional (review-caught: the band renders IG lanes under ANY
    # channel filter, so gating this on the filter flipped a band leg's trial
    # verdict with an unrelated ?channel= param). Cached, so always-on is cheap.
    trial_ids = _instagram_trial_ids(conn, win_start, cutoff)
    staff = _staff_names(conn)
    withheld_names: list[str] = []

    for r in rows:
        ch = r["platform"]
        cov = coverage[ch]
        cov["in_window"] += 1
        # Excluded ENTIRELY, not shown as pending — but counted, so the
        # denominator the reader is shown stays honest.
        if r["published_at"] >= cutoff:
            cov["too_new"] += 1
            continue
        cov["considered"] += 1
        views = r["views"]
        if views is None:
            cov["no_views"] += 1   # NULL-honest: excluded, never rendered as 0
            continue
        if views == 0:
            # A DISTINCT STATE, not a performance (operator decision after the
            # 2026-07-30 diagnosis): every zero-view post probed was either
            # removed/unavailable on its platform or live with an implausible
            # flat-0 figure. Excluded from the list, the ranking and the
            # under-target totals; counted and stated, never silently dropped.
            cov["zero_view_excluded"] += 1
            zero_excluded.append({
                "post_id": r["post_id"], "channel": ch,
                "published_at": r["published_at"],
                "permalink": r["permalink"] or None,
                "native_post_id": r["native_post_id"],
            })
            continue
        is_trial = r["post_id"] in trial_ids
        if is_trial:
            # Counts trials REACHING target judgement (too-new/zero-excluded
            # trials are absorbed by their own exclusion classes first).
            cov["trials_classified"] += 1
        # The bar a post is judged against: trials get the trial bar
        # (operator decision 2026-07-31); everything else the channel target.
        target = TRIAL_VIEWS_TARGET_INSTAGRAM if is_trial else VIEWS_TARGETS[ch]
        if views >= target:        # exactly AT target is NOT under
            cov["at_or_over"] += 1
            if is_trial:
                cov["trials_cleared"] += 1   # cleared the TRIAL bar, not 1M
            continue
        cov["under_target"] += 1

        kind = _classify_parent(r["event_name"], r["parent_event"])
        # More than one registered event behind this permalink: we cannot say
        # WHICH one it came from, so we decline to name any. Naming a coin-flip
        # event would send someone to the wrong shoot's footage.
        ambiguous = kind == "event" and (r["n_events"] or 0) > 1
        matched = None if ambiguous else (
            _match_staff(r["event_name"], staff) if kind == "event" else None)
        withheld = matched is not None
        if withheld:
            cov["events_withheld"] += 1
            withheld_names.append(matched)
        if ambiguous:
            cov["events_ambiguous"] += 1
        if kind == "event":
            # Registry event: the name is the clean event_name, never the raw
            # free text (which carries the "YYYY-MM-DD | " prefix, and sometimes
            # a leaked ticket title).
            label = None if (withheld or ambiguous) else r["event_name"]
        elif kind == "month_bucket":
            label = (r["parent_event"] or "").strip()
        else:
            label = None
        show_registry = kind == "event" and not withheld and not ambiguous

        out.append({
            "post_id": r["post_id"],
            "channel": ch,
            "published_at": r["published_at"],
            "post_format": r["post_format"],
            # The Sprout caption/title — added 2026-07-31 for the text search
            # (additive; counts and views untouched).
            "title": r["title"] or None,
            "views": views,
            "target": target,
            # Cadence-surplus trial (IG only): judged against the 100K trial
            # bar above, and chipped on the card. Always present, so the row
            # shape stays fixed.
            "trial": is_trial,
            # 2dp, not 1dp: against a 1,000,000 target a real 393-view post
            # rounds to 0.0 at one decimal and becomes indistinguishable from a
            # genuine zero. The UI renders anything under 0.1% as "<0.1%".
            "pct_of_target": round(views / target * 100, 2),
            # The tile's served sentence (operator decision 2026-08-09:
            # single-chance moments render their vs-target sentence — same
            # formatter, same diet as chains). Every flat row is under its
            # (trial-adjusted) target by construction, so the miss branch is
            # exact; zero-view and no-figure rows never reach this list, and
            # vs-prior does not apply to singles. Lazy import: sc_weekly
            # imports this module at module level (cycle guard).
            "stat_sentence": __import__("web.sc_weekly", fromlist=["sc_weekly"])
                .stat_sentence("miss", views, target, is_trial, None),
            # Every existing post is on its first chance: nothing in the database
            # records a re-edit, so this is 1 by construction, not by measurement.
            "chance": 1,
            "parent_event": label,
            "parent_event_kind": kind,
            # Registry extras — present only on an unambiguous, non-withheld
            # event. Withholding takes the links too: the footage folder is
            # named after the event, so leaking it would defeat the suppression.
            "event_date": _safe_date(r["event_date"]) if show_registry else None,
            "event_url": _safe_url(r["event_url"]) if show_registry else None,
            "footage_link": _safe_url(r["footage_link"]) if show_registry else None,
            "event_withheld": withheld,
            "event_ambiguous": ambiguous,
            "permalink": r["permalink"] or None,
        })

    reverse = sort in ("recent", "views")
    key = {
        "recent": lambda x: x["published_at"],
        "views": lambda x: x["views"],
        "shortfall": lambda x: x["pct_of_target"],
    }[sort]
    out.sort(key=key, reverse=reverse)

    # Audit line, aggregated and WITHOUT post ids on purpose. A per-row log
    # naming a person beside a specific underperforming post would recreate, in
    # the service logs, exactly the person-to-underperformance association this
    # surface exists to avoid. The count and the names are enough to audit that
    # the guard fired.
    if withheld_names:
        uniq = sorted(set(withheld_names))
        print(f"[second_chances] withheld {len(withheld_names)} event name(s) "
              f"matching team member(s): {', '.join(uniq)}", file=sys.stderr)

    totals = {k: sum(c[k] for c in coverage.values()) for k in
              ("in_window", "too_new", "considered", "no_views",
               "zero_view_excluded", "trials_classified", "trials_cleared",
               "under_target",
               "at_or_over", "events_withheld", "events_ambiguous")}

    zero_excluded.sort(key=lambda z: (z["channel"], z["published_at"], z["post_id"]))
    liveness = _zero_liveness(zero_excluded)
    for z in zero_excluded:
        z["liveness"] = liveness.get(z["post_id"], "unknown")
        z.pop("native_post_id", None)

    moments = _apply_moments(conn, out)
    moment_band, band_off_list = _moment_band(conn, as_of, channels, trial_ids)

    return {
        "as_of": as_of.isoformat(),
        "window_days": WINDOW_DAYS,
        "too_new_days": TOO_NEW_DAYS,
        "window_start": win_start,
        "too_new_cutoff": cutoff,
        "channels": channels,
        "targets": {ch: VIEWS_TARGETS[ch] for ch in channels},
        # The one place the trial bar's value leaves the module — the UI
        # derives every "trial bar" label from data, never a hardcoded copy.
        "trial_target": TRIAL_VIEWS_TARGET_INSTAGRAM,
        "sort": sort,
        "coverage": coverage,
        "totals": totals,
        "grouping_note": GROUPING_NOTE,
        "nudge_note": NUDGE_NOTE,
        # Zero-view posts, excluded from the list and totals as a DISTINCT
        # state (removed / unavailable / live-but-suspect) — counted, listed,
        # never ranked. See ZERO_VIEW_NOTE and the 2026-07-30 diagnosis.
        "zero_view_note": ZERO_VIEW_NOTE,
        "zero_view_excluded": zero_excluded,
        "rows": out,
        # Human-confirmed moment groups present in this payload. Empty when no
        # confirmed pairs touch it — and rows then carry no moment_* fields at
        # all, keeping the flat payload byte-identical to the pre-moment shape.
        "moments": moments,
        # The persistent band: every confirmed moment with a leg on a shown
        # channel, full-spine and non-decaying (see _moment_band). Empty list
        # when nothing is confirmed — rows above are untouched either way.
        "moment_band": moment_band,
        # Confirmed moments living entirely OFF this list's channels (today:
        # TikTok-only transcript seeds) — counted, never silently dropped.
        "moment_band_off_list": band_off_list,
    }


def attach(app: FastAPI, db_conn: Callable, post_key: Callable) -> None:
    """Wire GET /api/second-chances. Injection mirrors web/events.py and
    web/drivers.py — db_conn and post_key are passed in rather than imported, so
    there is no import cycle."""

    @app.get("/api/second-chances")
    def second_chances(channel: Optional[str] = Query(None),
                       sort: str = Query("recent")) -> dict:
        """Main-handle video posts that came in under their channel's views target.

        Read-only, and deliberately carries no editor attribution of any kind.
        The window anchor is server-side (today, UTC) rather than a parameter:
        "trailing 90 days, excluding the last 14" is the definition of the
        surface, not a control the caller gets to move.
        """
        as_of = datetime.now(timezone.utc).date()
        with db_conn() as conn:
            conn.create_function("post_key", 1, post_key, deterministic=True)
            return compute(conn, as_of, channel or None, sort)
