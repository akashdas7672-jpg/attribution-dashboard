"""Structured backfill: parse platform / format / month / hook out of content titles.

The team's ticket-title convention ("[<TAG>] <hook> | <Month - Year>", built by
ingest/clickup_write.suggest_task_name) makes titles the densest structured signal
on orphan tickets — but REAL titles drift from the convention ("[ IG Carousel]",
"IG BSU- ...", "| June 2026" without the dash, "- April | 2026" swapped, a "|
Jane 2026" typo, ISO dates, campaign suffixes). This module parses tolerantly and
MEASURES coverage instead of assuming the convention holds.

Writes four derived columns on `content` (origin='clickup', pipeline='main' only —
event clips and alt/sprout rows are out of scope):

  title_platform  canonical platform from the title tag ([IG]/[FB]/bare "IG ...")
                  — SEPARATE from content.platform (the ClickUp dropdown, which
                  stays authoritative); readers COALESCE(platform, title_platform).
  title_format    'reel' | 'carousel' | 'bsu' | 'text' | NULL — from the tag/lead
                  token only, never from hook prose ("Real Knicks fans" != reel).
  title_month     'YYYY-MM' from the title's month/date marker, else NULL.
  title_hook      the human hook text (tag + month/campaign suffix stripped) —
                  the similarity key for caption matching.

Deterministic re-parse: every run recomputes all four columns from the current
title (an upstream title fix self-heals here). Pure DB pass — no network — so it
is safe to run every sync. NOT run for pipeline='event' or non-clickup origins.

Usage:
  python ingest/title_parse.py --dry-run   # parse + coverage report, write nothing
  python ingest/title_parse.py             # apply to attribution.db
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from db import db  # noqa: E402

# Title-tag spelling -> canonical platform (aligned with clickup_write.PLATFORM_TAGS
# and backfill_content._PLATFORM_CANON vocabularies).
_TAG_PLATFORM = {
    "ig": "instagram", "instagram": "instagram",
    "fb": "facebook", "facebook": "facebook",
    "yt": "youtube", "youtube": "youtube",
    "tiktok": "tiktok",
    "linkedin": "linkedin",
    "x": "x", "twitter": "x",
    "threads": "threads",
    "snap": "snapchat", "snapchat": "snapchat",
    "podcast": "podcast", "pod": "podcast",
}

# Format tokens are only trusted in the TAG REGION (inside the leading bracket, or the
# first token run straight after it) — a hook like "Real Knicks Fans Get It" or
# "text your mom" must never classify the ticket.
_FORMAT_TOKENS = {
    "reel": "reel", "reels": "reel",
    "carousel": "carousel",
    "bsu": "bsu",                      # single-image quote graphic (static)
    "text": "text", "textpost": "text",
}

_MONTHS = {m.lower(): i + 1 for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June",
     "July", "August", "September", "October", "November", "December"])}

# "[IG] ...", "[ IG Carousel] ...", "[FB Reel] ..." — tag word(s) inside a leading bracket.
# Braces are the same convention in a different keyboard habit: "{IG Reel} ...", "{BSU} ...",
# "{IG Carousel} ..." (2026-09 finding: these leaked whole into title_hook and left
# title_format NULL). One regex, either bracket pair, never mixed.
_BRACKET_RE = re.compile(r"^\s*(?:\[\s*([^\]|]{0,40}?)\s*\]|\{\s*([^}|]{0,40}?)\s*\})", re.S)
# Whole-title bracket wrap: "[ IG BSU + hook + April | 2026]" — the month (with
# its '|') lives INSIDE the one bracket, so _BRACKET_RE can never reach the ']'.
# 105+15 production titles use this family (review finding).
_WRAPPED_RE = re.compile(r"^\s*\[\s*(.{1,200}?)\s*\]\s*$", re.S)
# Leading tag-token run inside a wrapped title: "IG BSU + ..." / "POD + ...".
_WRAP_TAG_RE = re.compile(r"^\s*([A-Za-z ]{1,20}?)\s*[+\-–—:]\s*")
# Bare-tag fallback: "IG BSU- ..." / "FB Text ..." (no bracket).
_BARE_TAG_RE = re.compile(r"^\s*(IG|FB|YT|TikTok|LinkedIn|Threads|Snap|Podcast|X)\b[\s:\-–]*",
                          re.IGNORECASE)
# Month-name + year, tolerant separator: "June - 2026", "June 2026", "April | 2026".
_MONTH_YEAR_RE = re.compile(
    r"\b(" + "|".join(_MONTHS) + r")\b\s*[|\-–—]?\s*(20\d{2})\b", re.IGNORECASE)
# ISO date/month: "2026-05-11" or "2026-05".
_ISO_RE = re.compile(r"\b(20\d{2})-(\d{2})(?:-\d{2})?\b")

# Separator junk only — sentence punctuation ("...") is hook prose and stays.
_SEP_STRIP = " \t-–—:|+"

# Trailing month/date debris on the HOOK itself: "hook - 2026-04-06", "hook +
# April - 2026", "hook- April" (its year already claimed after a '|'). The date
# sits before the first pipe (or there is no pipe), so the '|'-split can't
# remove it; left in place it depresses hook~caption scores below the match bar
# (review finding: 20 live matchable orphans).
#   * DATED segments (month+year, or an ISO date) are unambiguous — strippable
#     after any separator, even plain whitespace.
#   * A BARE month name needs a non-space separator ("hook- April", "hook +
#     April") so prose like "I love April" survives.
_TRAIL_DATED_RE = re.compile(
    r"[\s+\-–—|:]*(?:(?:" + "|".join(_MONTHS) + r")\b\s*[|\-–—]?\s*20\d{2}"
    r"|20\d{2}-\d{2}(?:-\d{2})?)\s*$", re.IGNORECASE)
_TRAIL_BARE_MONTH_RE = re.compile(
    r"\s*[+\-–—|:]\s*(?:" + "|".join(_MONTHS) + r")\s*$", re.IGNORECASE)


def _strip_trailing_month(hook: str) -> str:
    """Excise trailing month-year / ISO-date / separator-prefixed bare-month
    segments from the hook (repeatedly — '+ April - 2026' collapses in stages)."""
    prev = None
    while hook and hook != prev:
        prev = hook
        m = _TRAIL_DATED_RE.search(hook) or _TRAIL_BARE_MONTH_RE.search(hook)
        if m:
            hook = hook[:m.start()].strip(_SEP_STRIP)
    return hook


def _format_in(text: str) -> Optional[str]:
    for tok in re.findall(r"[A-Za-z]+", text or ""):
        fmt = _FORMAT_TOKENS.get(tok.lower())
        if fmt:
            return fmt
    return None


def _platform_in(text: str) -> Optional[str]:
    for tok in re.findall(r"[A-Za-z]+", text or ""):
        plat = _TAG_PLATFORM.get(tok.lower())
        if plat:
            return plat
    return None


def parse_title(title: Optional[str]) -> dict:
    """title -> {title_platform, title_format, title_month, title_hook} (values or None).

    Pure + deterministic. Unknown/absent markers are None — never guessed (the
    "Jane 2026" typo stays unparsed and is counted by the coverage report instead)."""
    out = {"title_platform": None, "title_format": None,
           "title_month": None, "title_hook": None}
    if not title or not title.strip():
        return out
    t = title.strip()

    # --- tag region: leading bracket (preferred), whole-title bracket wrap, or
    # bare leading tag ------------------------------------------------------------
    rest = t
    tag_text = ""
    m = _BRACKET_RE.match(t)
    if m:
        tag_text = m.group(1) if m.group(1) is not None else m.group(2)
        rest = t[m.end():]
    else:
        mw = _WRAPPED_RE.match(t) if t.lstrip().startswith("[") else None
        if mw and "]" not in mw.group(1):
            # "[ IG BSU + hook + April | 2026]": unwrap, take the leading token
            # run as the tag, and parse the remainder as the hook body.
            inner = mw.group(1)
            mt = _WRAP_TAG_RE.match(inner)
            if mt and (_platform_in(mt.group(1)) or _format_in(mt.group(1))):
                tag_text = mt.group(1)
                rest = inner[mt.end():]
            else:
                rest = inner
        else:
            m2 = _BARE_TAG_RE.match(t)
            if m2:
                tag_text = m2.group(1)
                rest = t[m2.end():]

    out["title_platform"] = _platform_in(tag_text)
    fmt = _format_in(tag_text)

    # Format may sit just OUTSIDE the bracket: "[IG] Reel - hook" / "[IG] BSU - hook".
    # Only the first token run before a separator qualifies — never hook prose.
    if fmt is None and out["title_platform"] is not None:
        lead = re.match(r"\s*([A-Za-z]+)\s*[\-–—:]", rest)
        if lead:
            f2 = _FORMAT_TOKENS.get(lead.group(1).lower())
            if f2:
                fmt = f2
                rest = rest[lead.end():]
    out["title_format"] = fmt

    # --- month: month-name+year wins (the convention), else ISO date -------------
    mm = None
    matches = list(_MONTH_YEAR_RE.finditer(t))
    if matches:
        g = matches[-1]  # suffix convention -> last occurrence
        mm = f"{int(g.group(2)):04d}-{_MONTHS[g.group(1).lower()]:02d}"
    else:
        iso = list(_ISO_RE.finditer(t))
        if iso:
            g = iso[-1]
            month = int(g.group(2))
            if 1 <= month <= 12:
                mm = f"{int(g.group(1)):04d}-{month:02d}"
    out["title_month"] = mm

    # --- hook: after-tag text up to the first '|' suffix -------------------------
    hook = rest.split("|", 1)[0]
    hook = re.sub(r"\s+", " ", hook).strip(_SEP_STRIP)
    hook = _strip_trailing_month(hook)
    # A hook that is ONLY the month marker (e.g. "[Podcast] - 2026-05-15 | ...")
    # carries no matchable text.
    if hook and not _ISO_RE.fullmatch(hook) and not _MONTH_YEAR_RE.fullmatch(hook):
        out["title_hook"] = hook
    return out


# --------------------------------------------------------------------------- #
# Backfill
# --------------------------------------------------------------------------- #
SCOPE_WHERE = "origin = 'clickup' AND pipeline = 'main'"


def backfill(conn, dry_run: bool = False) -> dict:
    """Recompute the four title_* columns for every in-scope content row.
    Returns coverage counters (also the dry-run report)."""
    rows = conn.execute(
        f"SELECT content_id, title, platform FROM content WHERE {SCOPE_WHERE}"
    ).fetchall()
    s = {"rows": len(rows), "platform": 0, "format": 0, "month": 0, "hook": 0,
         "platform_fills_null_dropdown": 0, "platform_disagrees_dropdown": 0}
    for r in rows:
        p = parse_title(r["title"])
        for k in ("platform", "format", "month", "hook"):
            if p[f"title_{k}"]:
                s[k] += 1
        if p["title_platform"]:
            if not r["platform"]:
                s["platform_fills_null_dropdown"] += 1
            elif r["platform"] != p["title_platform"]:
                s["platform_disagrees_dropdown"] += 1
        if not dry_run:
            conn.execute(
                "UPDATE content SET title_platform = :tp, title_format = :tf, "
                "title_month = :tm, title_hook = :th WHERE content_id = :cid",
                {"tp": p["title_platform"], "tf": p["title_format"],
                 "tm": p["title_month"], "th": p["title_hook"], "cid": r["content_id"]},
            )
    return s


def run(dry_run: bool = False) -> int:
    if not dry_run:
        db.init_db()  # additive title_* columns via _MIGRATIONS
    conn = db.get_connection()
    try:
        s = backfill(conn, dry_run=dry_run)
        if not dry_run:
            conn.commit()
        n = max(s["rows"], 1)
        print(f"[title_parse] {'DRY-RUN ' if dry_run else ''}scope rows={s['rows']} | "
              f"platform {s['platform']} ({s['platform']*100//n}%) | "
              f"format {s['format']} ({s['format']*100//n}%) | "
              f"month {s['month']} ({s['month']*100//n}%) | "
              f"hook {s['hook']} ({s['hook']*100//n}%) | "
              f"fills-null-dropdown {s['platform_fills_null_dropdown']} | "
              f"disagrees-dropdown {s['platform_disagrees_dropdown']}")
        return 0
    finally:
        conn.close()


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="Parse platform/format/month/hook from "
                                             "content titles into title_* columns.")
    ap.add_argument("--dry-run", action="store_true", help="Report coverage; write nothing.")
    args = ap.parse_args(argv)
    return run(dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
