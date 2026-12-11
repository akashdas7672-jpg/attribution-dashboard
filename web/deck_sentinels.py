"""Weekly Deck — the pre-generation accuracy guard (sentinel self-check).

Before ANY Slides write, deck_generate recomputes a handful of sentinel numbers from the
INDEPENDENT literal SQL below and refuses to generate — naming the mismatched number —
if the deck pipeline disagrees. Drift gets caught at generate time, never in front of
the team.

INDEPENDENCE IS THE POINT: nothing here imports web.api's shared SQL fragments or
web.deck's helpers. Every convention the sentinels encode — the Sun–Sat window, the
main-handle scope, the per-source-latest MAX-merge, the account-level basis, the
video-format test — is spelled out AGAIN as literal SQL, from the documented team
conventions (the 2026-07-13 W28 audit froze them: 177/177 checks digit-exact). If a
shared fragment in web.api drifts, the deck and these sentinels stop agreeing and the
generate is refused; if a CONVENTION deliberately changes, update it here consciously,
in the same commit that changes the pipeline.

The five sentinels (per platform + week, each skipped honestly when BOTH sides say
"no data" — a degrade is not drift):
  posts_this_week        — slide 2's headline count (post-level, main handles)
  top_reel_views         — slide 5's #1 Reel views (flagship, feed, video, NON-TRIAL,
                           at/above the team's Top-Reels benchmark — both membership
                           rules restated here; change web/deck_config.py or the trial
                           slot rules and this twin must move in the same commit)
  account_views_week     — slide 8's Views current (account-level Sprout daily sum),
                           PLUS a coverage twin on both WoW weeks: a positive figure must
                           sum 7 usable daily rows (the W29 incident — a 5.5/7-day sum
                           shipped as "17.4M" and the value recount agreed with itself)
  trend_prior_week_views — one 10-week-table cell: the newest prior week's Views
  followers_now          — slide 1's total followers (latest snapshot <= week end)
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

# --- The conventions, restated as literals (NOT imported — see module docstring). --- #
# web.api.MAIN_HANDLES twin (exact-case set membership, like the pipeline's clause).
_MAIN_HANDLES = ("Founder Pr-I-Me", "FounderHQ", "Founder Prime",
                 "FounderHQ Video Experience", "founderhq", "founderprime")
# web.api.FOUNDER_MAIN_HANDLES twin (flagship tier, compared lowercase).
_FLAGSHIP_LOWER = ("founder pr-i-me", "founder prime", "founderprime", "founderhq")
# web.api.EXCLUDED_FORMATS twin.
_EXCLUDED_FORMATS = ("TWITTER_REPLY", "RETWEET_COMMENT")
# web.deck.MAIN_PROFILE_BY_PLATFORM twin (the Sprout main-profile ids).
_MAIN_PROFILE = {"instagram": "7540728", "facebook": "7539114",
                 "youtube": "7540946", "linkedin": "7540940"}
# web.deck_config.PERFORMER_BENCHMARKS twin (team-stated Top-Reels benchmark) + the trial
# constants twin (web.deck TRIAL_BURST_MIN_REELS / floor 1): the displayed top Reel is the
# max-views NON-TRIAL reel at/above the benchmark, so this sentinel restates BOTH rules.
_VIDEO_TOP_MIN_REACH = {"instagram": 800_000}
_TRIAL_BURST_MIN_REELS = 3
# db.db.week_day twin (week convention v2, 2026-07-21 — council decision): the membership
# AND classification day is an America/New_York calendar day, DST-aware via zoneinfo; v1
# (UTC prefix) reproducible via WEEK_CONVENTION=1. Restated here, never imported — if the
# pipeline's function drifts from this twin, the windows disagree and generation refuses.
_WEEK_TZ = ZoneInfo("America/New_York")


def _sentinel_week_version() -> str:
    import os  # noqa: PLC0415
    return "1" if (os.environ.get("WEEK_CONVENTION") or "").strip() == "1" else "2"


def _sentinel_class_day(published_at: Optional[str]) -> Optional[str]:
    """Restated day twin (db.db.week_day): the convention's calendar day of an ISO stamp,
    UTC assumed when naive; unparseable stamps keep their date prefix."""
    if not published_at:
        return None
    if _sentinel_week_version() == "1":
        return published_at[:10] or None
    try:
        dt = datetime.fromisoformat(published_at.strip().replace("Z", "+00:00"))
    except ValueError:
        return published_at[:10] or None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_WEEK_TZ).date().isoformat()


def _pad_window(start: str, end: str) -> tuple[str, str]:
    """The UTC-prefix span that provably contains every post whose convention day falls in
    [start, end]: one calendar day of slack each side (an offset-derived day can differ from
    the UTC prefix by at most one calendar day, whatever the DST offset). The twins fetch
    this padded span in SQL, then filter by _sentinel_class_day in Python — restating the
    window without sharing the pipeline's registered SQL function."""
    return ((date.fromisoformat(start) - timedelta(days=1)).isoformat(),
            (date.fromisoformat(end) + timedelta(days=1)).isoformat())


def _sentinel_post_key(url: Optional[str]) -> Optional[str]:
    """Restated permalink->key twin (web.api.post_key), for the ticketed-reel test — only
    the deck platforms that bridge (IG / FB numeric / YT)."""
    if not url:
        return None
    try:
        u = urlparse(url.strip())
    except (ValueError, TypeError):
        return None
    host = u.netloc.lower().split("@")[-1].split(":")[0]
    for pre in ("www.", "m.", "mobile."):
        if host.startswith(pre):
            host = host[len(pre):]
            break
    path, query = u.path or "", u.query or ""
    if host == "instagram.com":
        m = re.search(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", path)
        return f"ig:{m.group(1)}" if m and m.group(1) != "audio" else None
    if host in ("youtube.com", "youtu.be"):
        m = (re.search(r"(?:^|&)v=([A-Za-z0-9_-]{6,})", query)
             or re.search(r"/(?:shorts|embed|live)/([A-Za-z0-9_-]{6,})", path))
        if m:
            return f"yt:{m.group(1)}"
        seg = path.strip("/").split("/")[0] if host == "youtu.be" and path else ""
        return f"yt:{seg}" if seg else None
    if host == "facebook.com":
        m = re.search(r"/posts/(\d+)", path) or re.search(r"(?:^|&)story_fbid=(\d+)(?:&|$)", query)
        if m:
            return f"fb:p:{m.group(1)}"
        m = re.search(r"/reel/(\d+)", path) or re.search(r"/videos/(?:[^/]+/)?(\d+)", path)
        if m:
            return f"fb:v:{m.group(1)}"
        return None
    return None

_MAIN_MARKS = ",".join("?" for _ in _MAIN_HANDLES)
_FLAG_MARKS = ",".join("?" for _ in _FLAGSHIP_LOWER)
_EXCL_MARKS = ",".join("?" for _ in _EXCLUDED_FORMATS)


class DeckSentinelMismatch(RuntimeError):
    """The deck pipeline and the independent sentinel SQL disagree — generation refused."""


def _posts_this_week(conn, platform: str, start: str, end: str) -> int:
    """Slide-2 headline: metric-bearing main-handle posts whose CONVENTION day (restated
    twin of db.db.week_day) falls in the Sun–Sat window. SQL fetches the padded UTC span;
    membership is decided in Python so the twin never leans on the pipeline's registered
    week_day function."""
    pad_s, pad_e = _pad_window(start, end)
    rows = conn.execute(
        f"""
        SELECT DISTINCT p.post_id, p.published_at FROM posts p
        WHERE p.published_at IS NOT NULL
          AND substr(p.published_at, 1, 10) BETWEEN ? AND ?
          AND p.platform = ?
          AND p.handle IN ({_MAIN_MARKS})
          AND COALESCE(p.post_format, '') NOT IN ({_EXCL_MARKS})
          AND EXISTS (SELECT 1 FROM post_metrics m WHERE m.post_id = p.post_id)
        """,
        [pad_s, pad_e, platform, *_MAIN_HANDLES, *_EXCLUDED_FORMATS],
    ).fetchall()
    return sum(1 for r in rows
               if start <= (_sentinel_class_day(r["published_at"]) or "") <= end)


def _top_reel_views(conn, platform: str, start: str, end: str) -> Optional[int]:
    """Slide-5 #1 Reel: the max merged-latest views over the flagship, feed-only, video
    population AFTER the two membership rules the slide applies — restated here:
      * NOT a trial (per burst day of >= _TRIAL_BURST_MIN_REELS reels, the curated slots are
        the TICKETED reels — a ClickUp post shares the reel's key — with a 1-reel top-views
        floor on ticketless days; everything else that day is a trial), and
      * at/above the team's Top-Reels benchmark where one is stated
        (_VIDEO_TOP_MIN_REACH — reels rank by views but must have REACHED the benchmark).
    None when no reel qualifies (an honest under-benchmark/no-burst week, not drift)."""
    rows = conn.execute(
        f"""
        WITH pop AS (
          SELECT p.post_id, p.permalink, p.published_at,
                 substr(p.published_at, 1, 10) AS day
          FROM posts p
          WHERE p.published_at IS NOT NULL
            AND substr(p.published_at, 1, 10) BETWEEN ? AND ?  -- padded span; Python filters
            AND p.platform = ?
            AND LOWER(p.handle) IN ({_FLAG_MARKS})
            AND COALESCE(p.post_format, '') NOT IN ({_EXCL_MARKS})
            AND UPPER(COALESCE(p.post_format, '')) NOT LIKE '%STORY%'
            AND (p.post_format LIKE '%REEL%' OR p.post_format LIKE '%SHORT%'
                 OR p.post_format LIKE '%VIDEO%')
        ),
        latest AS (
          SELECT m.post_id, MAX(m.views) AS views, MAX(m.reach) AS reach
          FROM post_metrics m
          JOIN (SELECT post_id, source_system, MAX(captured_at) AS mc
                FROM post_metrics
                WHERE post_id IN (SELECT post_id FROM pop)
                GROUP BY post_id, source_system) l
            ON l.post_id = m.post_id AND l.source_system = m.source_system
           AND l.mc = m.captured_at
          GROUP BY m.post_id
        )
        SELECT pop.post_id, pop.permalink, pop.published_at, pop.day,
               latest.views, latest.reach
        FROM pop JOIN latest ON latest.post_id = pop.post_id
        """,
        [*_pad_window(start, end), platform, *_FLAGSHIP_LOWER, *_EXCLUDED_FORMATS],
    ).fetchall()
    # Window membership AND day buckets both derive from the restated convention day —
    # the twin of the pipeline's shared week_day, moved in the same commit (v2).
    rows = [r for r in rows
            if start <= (_sentinel_class_day(r["published_at"]) or "") <= end]
    if not rows:
        return None
    ticketed_keys = {
        k for (pl,) in conn.execute(
            "SELECT permalink FROM posts WHERE source = 'clickup' AND permalink IS NOT NULL")
        for k in (_sentinel_post_key(pl),) if k
    }
    by_day: dict[str, list] = {}
    for r in rows:
        by_day.setdefault(_sentinel_class_day(r["published_at"]) or r["day"], []).append(r)
    non_trial: list = []
    for reels in by_day.values():
        if len(reels) < _TRIAL_BURST_MIN_REELS:
            non_trial.extend(reels)
            continue
        reels = sorted(reels, key=lambda r: r["views"] or 0, reverse=True)
        ticketed = [r for r in reels if _sentinel_post_key(r["permalink"] or "") in ticketed_keys]
        non_trial.extend(ticketed if ticketed else reels[:1])
    min_reach = _VIDEO_TOP_MIN_REACH.get(platform)
    candidates = [r["views"] for r in non_trial
                  if (r["views"] or 0) > 0
                  and (min_reach is None or (r["reach"] or 0) >= min_reach)]
    return max(candidates) if candidates else None


def _account_views_week(conn, platform: str, start: str, end: str) -> Optional[int]:
    """Slide-8 Views current: the account's Sprout daily sum (profile_metrics.impressions
    over the Sun–Sat window — the basis that reproduced the team's manual Views)."""
    pid = _MAIN_PROFILE.get(platform)
    if not pid or not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='profile_metrics'").fetchone():
        return None
    row = conn.execute(
        "SELECT SUM(impressions) FROM profile_metrics WHERE profile_id = ? "
        "AND source_system = 'sprout' AND captured_at BETWEEN ? AND ?",
        (pid, start, end)).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def _account_views_gap_days(conn, platform: str, start: str, end: str) -> list[str]:
    """The Sun–Sat days WITHOUT a usable daily impressions row (row missing, impressions
    NULL, or 0) — the silent-partial-SUM guard. SUM() cannot tell a short week from a quiet
    one: the W29 deck summed 5.5/7 days to 17,461,964 ("17.4M") where the settled week was
    26,424,076, and sentinel 3's same-table recount agreed with the drifted number. A day
    Sprout hasn't settled yet lands as NULL/near-zero (IG 2026-07-17: impressions 0,
    engagements 4), so NULL and 0 both count as gaps — on the accounts this deck covers, a
    real zero-impressions day does not occur at this follower scale."""
    pid = _MAIN_PROFILE.get(platform)
    if not pid or not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='profile_metrics'").fetchone():
        return []
    present = {str(r[0])[:10]: r[1] for r in conn.execute(
        "SELECT captured_at, impressions FROM profile_metrics WHERE profile_id = ? "
        "AND source_system = 'sprout' AND captured_at BETWEEN ? AND ?",
        (pid, start, end))}
    gaps = []
    d0 = date.fromisoformat(start)
    for i in range((date.fromisoformat(end) - d0).days + 1):
        day = (d0 + timedelta(days=i)).isoformat()
        if not present.get(day):          # missing row, NULL, or 0 — all unusable
            gaps.append(day)
    return gaps


def _followers_now(conn, platform: str, end: str) -> Optional[int]:
    """Slide-1 total followers: the latest snapshot on/before the week's Saturday."""
    pid = _MAIN_PROFILE.get(platform)
    if not pid or not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='profile_metrics'").fetchone():
        return None
    row = conn.execute(
        "SELECT followers_count FROM profile_metrics WHERE profile_id = ? "
        "AND source_system = 'sprout' AND followers_count IS NOT NULL "
        "AND captured_at <= ? ORDER BY captured_at DESC LIMIT 1",
        (pid, end)).fetchone()
    return row[0] if row else None


def verify(conn, deck: dict[str, Any], trends: Optional[dict[str, Any]] = None) -> int:
    """Run every applicable sentinel for the assembled deck (+ trends) payload. Returns the
    number of sentinels actually CHECKED (skips don't count). Raises DeckSentinelMismatch —
    naming each number, both values, and the scope — on ANY disagreement."""
    platform = deck["platform"]
    start, end = deck["week_start"], deck["week_end"]
    week = deck["week"]
    mismatches: list[str] = []
    checked = 0

    def compare(name: str, deck_v, ind_v, detail: str = "") -> None:
        nonlocal checked
        if deck_v is None and ind_v is None:
            return                       # both sides say "no data" — a degrade, not drift
        checked += 1
        if deck_v != ind_v:
            mismatches.append(
                f"{name}: the deck says {deck_v!r} but independent SQL says {ind_v!r}"
                + (f" ({detail})" if detail else ""))

    # 1. Slide-2 posts count.
    compare("total posts this week (slide 2)",
            (deck.get("post_counts") or {}).get("this_week", {}).get("posts"),
            _posts_this_week(conn, platform, start, end))

    # 2. Slide-5 #1 Reel views (the performer sentinel).
    video_top = ((deck.get("performers") or {}).get("video") or {}).get("top") or []
    compare("top Reel views (slide 5, #1)",
            video_top[0].get("views") if video_top else None,
            _top_reel_views(conn, platform, start, end))

    # 3. Slide-8 account Views, current week.
    compare("account Views this week (slide 8)",
            ((deck.get("wow") or {}).get("views") or {}).get("current"),
            _account_views_week(conn, platform, start, end))

    # 3b. Slide-8 Views COVERAGE (both WoW weeks): a positive account-Views figure must sum
    #     a COMPLETE week — 7 usable daily rows — or generation refuses naming the gap days.
    #     Value-equality (check 3) is blind to this: a partial SUM matches its own recount.
    #     Skipped when the deck shows no positive figure (honest blanks / zero-basis
    #     platforms degrade as before — a degrade is not drift).
    wow_views = (deck.get("wow") or {}).get("views") or {}
    for which, week_of, a, b in (
            ("this week", week, start, end),
            ("prior week", deck.get("prev_week"),
             deck.get("prev_week_start"), deck.get("prev_week_end"))):
        if not wow_views.get("current" if which == "this week" else "prior") or not (a and b):
            continue
        checked += 1
        gaps = _account_views_gap_days(conn, platform, a, b)
        if gaps:
            mismatches.append(
                f"account Views coverage, {which} (slide 8, {week_of}): the figure sums an "
                f"INCOMPLETE week — day(s) missing or unsettled in profile_metrics: "
                f"{', '.join(gaps)}. Run the data sync (sprout_profiles) and regenerate")

    # 4. One 10-week-table cell: the newest PRIOR week's Views. The window is re-derived
    #    here (start - 7d), so a drifted week helper would also trip this sentinel.
    if trends and (trends.get("rows") or []):
        newest = trends["rows"][-1]
        p_start = (date.fromisoformat(start) - timedelta(days=7)).isoformat()
        p_end = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
        if newest.get("week_start") != p_start:
            mismatches.append(
                "10-week table window (slide 9): the newest prior-week row starts "
                f"{newest.get('week_start')!r} but the week convention says {p_start!r}")
            checked += 1
        else:
            ind = _account_views_week(conn, platform, p_start, p_end)
            compare("prior-week Views cell (slide 9, 10-week table)",
                    newest.get("views"), ind if ind else None,
                    f"week starting {p_start}")

    # 5. Slide-1 followers — only when the deck sourced them automatically (a manual
    #    ?followers= override is the user's number, not the pipeline's).
    if (deck.get("title") or {}).get("followers_source") == "sprout_profiles":
        compare("total followers (slide 1)",
                deck["title"].get("followers"), _followers_now(conn, platform, end))

    if mismatches:
        raise DeckSentinelMismatch(
            f"Deck generation refused — {len(mismatches)} sentinel number(s) do not match "
            f"an independent recount for {platform} {week}: " + "; ".join(mismatches)
            + ". The deck was NOT generated. This usually means a data sync landed mid-"
            "assembly (regenerate to retry) or a code change altered a number definition "
            "(fix web/deck_sentinels.py in the same commit, consciously).")
    return checked
