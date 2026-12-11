"""The back-catalogue slide — impressions earned during the week by posts published EARLIER.

This is the figure the hand-built source deck (Slides `1rGF1w3Q…4boE`) carries on its
"Weekly numbers" slides as **IMPRESSIONS MADE FROM PREVIOUS POSTS** (slides 569/577/586/595,
values 409,548 · 965,662 · 1,055,515 · 2,238,043 — all in its LinkedIn block, captioned under
two native-analytics screenshots joined by "VS").

WHY THIS IS NOT `account-level MINUS post-attributed`
-----------------------------------------------------
That derivation is the obvious one and it is wrong here. Measured on hosted 2026-07-28
(`docs/deck-back-catalog-2026-07-28/`):

1. `post_metrics.impressions` is a LIFETIME-TO-DATE cumulative snapshot — 82.8% of X flagship
   posts with 2+ captures grow between them (one ran 12,503 -> 113,097). So summing it over
   posts published in week W yields a STOCK (everything those posts ever earned, including
   after W closed), while `profile_metrics.impressions` summed over W is a FLOW. Subtracting a
   stock from a flow is a category error, and it behaves like one: negative in 2 of 11 weeks
   (W26 -688,267; W29 -201,412).
2. The deck's post scope excludes replies/quote-RTs; the account series counts them. On W30
   those replies are 1,456,443 impressions against a derived figure of 154,592 — 942% of it.
   Correcting only that leaves a residual negative in 6 of 11 weeks, swinging +/-1.3M.
3. Only X has an account-level impressions series at all (Threads: 0 rows of 1,066; LinkedIn:
   0 of 120) — and the source deck reports this figure on LINKEDIN, so that route could never
   reproduce the actual quantity even in principle.

WHAT THIS MODULE COMPUTES INSTEAD
---------------------------------
A flow minus a flow, on the same posts, from one table::

    back_catalogue(W) = SUM over posts published BEFORE W of
                        ( impressions@close_snapshot - impressions@open_snapshot )

It needs no account-level series, so it reaches all three platforms including LinkedIn, and
it cannot go negative for the stock/flow reason above (only a genuine downward revision by the
platform can subtract, which is measured and reported rather than clamped).

THE HONESTY CONSTRAINTS, all enforced in code below
---------------------------------------------------
* **It is a FLOOR, not a total.** A prior post with no usable opening snapshot is EXCLUDED,
  never opened at 0 — opening it at 0 would book its entire lifetime as this week's earnings.
  So the figure covers only the posts that paired, and the pairing share is rendered beside
  every number, never left in a doc.
* **The span is the SNAPSHOT span, not the calendar week.** Captures are irregular, so the
  measured window is (open_day, close_day] — which can run from 3 to 9 days for a 7-day week
  — and its LENGTH IN DAYS is rendered first, ahead of the dates. A figure labelled with the
  calendar week while measured over a different span would be a quiet lie, and two such
  figures side by side would be a false comparison the reader cannot see. Below
  `MIN_SPAN_DAYS` the figure is withheld rather than disclosed: nothing about a number
  labelled with a week warns that it measures half of one.
* **A week that cannot be computed renders the absence and names the cause** — never 0, never
  a blank, never an estimate. The causes are reported apart: no captures at all, none near
  the opening boundary, none near the closing boundary, too short a measurable span, or
  pairing coverage below `MIN_PAIRING_COVERAGE`.
"""
from __future__ import annotations

from web.deck import deck_today

from datetime import date
from typing import Any, Optional

from web import deck_threads_x as tx

EM = tx.EM

# The slide covers every platform this deck covers. Order follows the deck's own section
# order (LinkedIn is the source deck's home for this figure, so it leads).
PLATFORMS: tuple[str, ...] = ("linkedin", "threads", "x")
PLATFORM_LABELS = {"linkedin": "LinkedIn", "threads": "Threads", "x": "X"}

# How far a boundary snapshot may sit from the week edge. MEASURED, not guessed: across the
# 11 weeks the trend table spans, every week that has captures at all has them within 3 days
# of both edges (gaps run 0,0,0,2,3,3,4,0 — see the recon's boundary table). Widening this
# would let a snapshot from the middle of the PREVIOUS week stand in for the opening stock,
# which silently books that week's earnings into this one.
BOUNDARY_TOLERANCE_DAYS = 3

# Below this share of prior posts paired, the figure is withheld. A JUDGEMENT, not a derived
# constant, and stated as one: at 70% nearly a third of the back catalogue is unmeasured and
# "floor" stops carrying information — the gap between the number and the truth is no longer
# bounded by anything the reader can see.
#
# Measured across all 15 computable platform-weeks on 2026-07-28: coverage runs 73.9%
# (LinkedIn W30) to 98.1% (Threads W24), so the floor does not bind today — but it is NOT
# decorative. Coverage falls steadily as the back catalogue grows past the capture window:
# LinkedIn ran 94.9% (W24) -> 90.5% -> 80.4% -> 77.1% -> 73.9% (W30), a ~4-point-per-week
# decline that reaches this floor within roughly a month. When it does, the slide must say so
# rather than quietly report a sum over an ever-thinner slice.
MIN_PAIRING_COVERAGE = 0.70

# The measured span must cover at least this many days of the 7-day week. With a 3-day
# tolerance at each edge the span can legitimately land anywhere from 3 to 9 days, and the
# figure scales almost linearly with it — so a 3-day week sitting in a column beside a 6-day
# one is a false comparison the reader cannot see. Withheld rather than disclosed because,
# unlike thin coverage, nothing about a number labelled with a week warns that it measures
# half of one. On 2026-07-28 this excludes W25 (span 2026-06-14..06-17, 3 days) on every
# platform, and nothing else.
MIN_SPAN_DAYS = 4


# --------------------------------------------------------------------------- #
# Scope
# --------------------------------------------------------------------------- #
def _population(api, platform: str) -> tuple[str, list]:
    """The post population for one platform, matching that platform's own deck section.

    Deliberately NOT built from `deck._scope`: that helper scopes to posts published INSIDE a
    window, and this module's whole subject is posts published OUTSIDE (before) it. Only the
    parts whose meaning is unchanged are reused — the handle clause and the reply/quote-RT
    exclusion — so the population here is the same one the rest of the deck reports on, and a
    change to `EXCLUDED_FORMATS` or the handle sets reaches this slide too.

    Threads/X narrow to the single flagship handle exactly as `deck_threads_x._scope` does;
    LinkedIn keeps the full main-handle set exactly as `deck_linkedin` does.
    """
    where: list[str] = ["p.platform = ?"]
    params: list[Any] = [platform]
    if platform in tx.FLAGSHIP_HANDLE:
        clause, cp = api._flagship_handle_clause()
        where.append(clause)
        params.extend(cp)
        where.append("LOWER(p.handle) = ?")
        params.append(tx.FLAGSHIP_HANDLE[platform])
    else:
        clause, cp = api._main_handle_clause()
        where.append(clause)
        params.extend(cp)
    if api.EXCLUDED_FORMATS:
        ph = ",".join("?" for _ in api.EXCLUDED_FORMATS)
        where.append(f"COALESCE(p.post_format,'') NOT IN ({ph})")
        params.extend(api.EXCLUDED_FORMATS)
    return " AND ".join(where), params


def capture_days(conn, platform: str) -> list[str]:
    """Every day this platform has an impressions capture on, ascending.

    One query per platform, then all boundary reasoning happens in Python — cheaper and far
    easier to test than 22 correlated SQL probes, and it makes the capture history itself
    (which is what actually limits this figure) a value the slide can talk about.
    """
    rows = conn.execute(
        """
        SELECT DISTINCT date(m.captured_at) AS d
        FROM post_metrics m JOIN posts p ON p.post_id = m.post_id
        WHERE p.platform = ? AND m.impressions IS NOT NULL
        ORDER BY d
        """,
        (platform,),
    ).fetchall()
    return [r[0] for r in rows]


def _boundary_day(days: list[str], edge: str) -> Optional[str]:
    """The latest capture day at/before `edge`, if within tolerance — else None.

    'At/before' matters: a snapshot taken AFTER the edge already contains earnings from the
    far side of it, so using one would leak the next week's impressions into this week's.
    """
    usable = [d for d in days if d <= edge]
    if not usable:
        return None
    best = usable[-1]
    if (date.fromisoformat(edge) - date.fromisoformat(best)).days > BOUNDARY_TOLERANCE_DAYS:
        return None
    return best


# --------------------------------------------------------------------------- #
# The figure
# --------------------------------------------------------------------------- #
def _to_named(sql: str, params: list, prefix: str) -> tuple[str, dict]:
    """Rewrite a qmark clause to named parameters, so it can be embedded in a statement that
    repeats its own values many times.

    The week bounds and the two snapshot days each appear several times below. With qmark
    that means a positional list whose correctness depends on counting `?` across a 30-line
    statement — the kind of thing that is right today and wrong after the next edit. Named
    parameters remove the ordering hazard entirely; this converts the handle/format clauses
    (which come from `web/api.py` in qmark form) so everything can be named.
    """
    out: list[str] = []
    vals: dict[str, Any] = {}
    i = 0
    for ch in sql:
        if ch == "?":
            k = f"{prefix}{i}"
            out.append(f":{k}")
            vals[k] = params[i]
            i += 1
        else:
            out.append(ch)
    # A naive scan would also rewrite a '?' inside a string literal. No clause this is used on
    # contains one today, and this assertion is what keeps that true: if the counts ever
    # disagree the rewrite has mangled the SQL, and failing here beats binding the wrong value.
    if i != len(params):
        raise AssertionError(
            f"parameter rewrite mismatch: {i} placeholder(s) in {sql!r} but {len(params)} "
            f"param(s) supplied — the clause is not a plain qmark clause.")
    return "".join(out), vals


# ONE pass. The first version of this asked eight scalar subqueries, each of which re-ran the
# snapshot aggregate over all 1.5M post_metrics rows — measured at 286 SECONDS for LinkedIn
# alone on hosted. Everything is computed here in a single scan with conditional aggregation,
# and `snap` is PIVOTED to one row per post (rather than one per post per day) so it is
# referenced once and cannot be re-evaluated per join.
_DELTA_SQL = """
WITH pop AS (
  SELECT p.post_id, p.published_at FROM posts p WHERE {pop}
),
-- `week_day()` is a PYTHON UDF, so it must never be asked to judge the whole post history:
-- `prior` spans all time, and a naive `week_day(published_at) < :ws` would call into Python
-- once per historical post on every render. An ET membership day differs from the UTC date
-- prefix by at most one calendar day, so anything more than a day before the boundary is
-- unambiguously prior on the cheap string compare, and the UDF is asked only about the
-- 3-day window where the answer is genuinely in doubt.
cls AS (
  SELECT post_id,
         CASE
           WHEN substr(published_at,1,10) < date(:ws, '-1 day') THEN 'prior'
           WHEN substr(published_at,1,10) BETWEEN date(:ws,'-1 day') AND date(:ws,'+1 day')
                AND week_day(published_at) < :ws THEN 'prior'
           WHEN substr(published_at,1,10) BETWEEN date(:ws,'-1 day') AND date(:we,'+1 day')
                AND week_day(published_at) BETWEEN :ws AND :we THEN 'week'
         END AS bucket
  FROM pop WHERE published_at IS NOT NULL
),
snap AS (
  SELECT post_id,
         MAX(CASE WHEN date(captured_at) = :od THEN impressions END) AS o_imp,
         MAX(CASE WHEN date(captured_at) = :cd THEN impressions END) AS c_imp
  FROM post_metrics
  WHERE impressions IS NOT NULL AND date(captured_at) IN (:od, :cd)
  GROUP BY post_id
)
SELECT
  SUM(cls.bucket = 'prior')                                              AS prior_posts,
  SUM(cls.bucket = 'prior' AND s.o_imp IS NOT NULL AND s.c_imp IS NOT NULL)
                                                                         AS paired,
  SUM(CASE WHEN cls.bucket = 'prior' AND s.o_imp IS NOT NULL AND s.c_imp IS NOT NULL
           THEN s.c_imp - s.o_imp ELSE 0 END)                            AS earned,
  SUM(cls.bucket = 'prior' AND s.o_imp IS NOT NULL AND s.c_imp IS NOT NULL
      AND s.c_imp < s.o_imp)                                             AS revised_down,
  SUM(CASE WHEN cls.bucket = 'prior' AND s.o_imp IS NOT NULL AND s.c_imp IS NOT NULL
                AND s.c_imp < s.o_imp
           THEN s.o_imp - s.c_imp ELSE 0 END)                            AS revised_amt,
  SUM(cls.bucket = 'week')                                               AS week_posts,
  SUM(cls.bucket = 'week' AND s.c_imp IS NOT NULL)                       AS week_paired,
  SUM(CASE WHEN cls.bucket = 'week' AND s.c_imp IS NOT NULL
           THEN s.c_imp ELSE 0 END)                                      AS week_earned
FROM cls LEFT JOIN snap s ON s.post_id = cls.post_id
WHERE cls.bucket IS NOT NULL
"""


def back_catalogue(conn, api, deck, platform: str, week_start: str,
                   week_end: str, days: Optional[list[str]] = None) -> dict[str, Any]:
    """One platform's back-catalogue flow for one week, or a named absence.

    `week_earned` is the SAME grain deliberately: posts published during the week began the
    week at zero, so their closing snapshot IS their earnings for the week. That makes the
    two numbers on the slide a flow against a flow — the comparison the source deck draws
    with its "VS" — instead of a flow against the lifetime stock, which is the very mistake
    this module exists to avoid.
    """
    days = capture_days(conn, platform) if days is None else days
    base = {
        "platform": platform, "label": PLATFORM_LABELS[platform],
        "week_start": week_start, "week_end": week_end,
        "earned": None, "week_earned": None,
        "prior_posts": None, "paired": None, "coverage": None,
        "week_posts": 0, "week_paired": 0, "week_coverage": None,
        "week_absent_reason": None,
        "open_day": None, "close_day": None, "span_days": None,
        "revised_down": 0, "revised_amt": 0,
        "computable": False, "absent_reason": None,
    }
    if not days:
        base["absent_reason"] = (
            f"No post-metric captures exist for {PLATFORM_LABELS[platform]} at all, so no "
            f"opening or closing snapshot can be read.")
        return base

    open_day = _boundary_day(days, week_start)
    close_day = _boundary_day(days, week_end)
    if open_day is None or close_day is None:
        which = ("opening" if open_day is None else "closing")
        edge = week_start if open_day is None else week_end
        base["absent_reason"] = (
            f"No post-metric capture within {BOUNDARY_TOLERANCE_DAYS} days before the "
            f"{which} boundary ({edge}); the earliest capture on record is {days[0]}. "
            f"Without both snapshots the week's earnings cannot be separated from the "
            f"post's lifetime total.")
        return base
    span = (date.fromisoformat(close_day) - date.fromisoformat(open_day)).days
    base["span_days"] = span
    if span < MIN_SPAN_DAYS:
        base["absent_reason"] = (
            f"The nearest captures to the week's boundaries are {open_day} and {close_day} — "
            f"a {span}-day span for a 7-day week, below the {MIN_SPAN_DAYS}-day minimum. A "
            f"sum over that span would sit beside full-week figures while measuring a "
            f"fraction of one.")
        return base

    pop, pop_params = _population(api, platform)
    pop_sql, pop_named = _to_named(pop, pop_params, "pop")
    row = conn.execute(
        _DELTA_SQL.format(pop=pop_sql),
        {**pop_named, "ws": week_start, "we": week_end, "od": open_day, "cd": close_day},
    ).fetchone()

    prior_posts = row["prior_posts"] or 0
    paired = row["paired"] or 0
    cov = (paired / prior_posts) if prior_posts else 0.0
    base.update({
        "prior_posts": prior_posts, "paired": paired, "coverage": cov,
        "open_day": open_day, "close_day": close_day,
        "revised_down": row["revised_down"] or 0,
        "revised_amt": row["revised_amt"] or 0,
        "week_posts": row["week_posts"] or 0,
        "week_paired": row["week_paired"] or 0,
    })
    if paired == 0 or cov < MIN_PAIRING_COVERAGE:
        base["absent_reason"] = (
            f"Only {paired:,} of {prior_posts:,} previously-published posts "
            f"({cov * 100:.1f}%) have a usable snapshot at BOTH boundaries — below the "
            f"{MIN_PAIRING_COVERAGE * 100:.0f}% floor this figure requires. A sum over that "
            f"few would understate by an unknown and unbounded amount.")
        return base

    base["earned"] = row["earned"] or 0
    base["computable"] = True

    # The comparison column gets the SAME treatment, and needs it: the SQL sums only posts
    # that HAVE a closing snapshot, so a week whose posts are all still unsnapshotted comes
    # back as a clean 0 — a fabricated zero in the one column a reader will compare against.
    # It is absent unless its own pairing clears the same floor.
    week_posts = base["week_posts"]
    week_paired = base["week_paired"]
    week_cov = (week_paired / week_posts) if week_posts else None
    base["week_coverage"] = week_cov
    if week_paired and week_cov >= MIN_PAIRING_COVERAGE:
        base["week_earned"] = row["week_earned"] or 0
    else:
        base["week_earned"] = None
        base["week_absent_reason"] = (
            f"no posts published this week" if not week_posts else
            f"only {week_paired:,} of {week_posts:,} of this week's own posts "
            f"({(week_cov or 0) * 100:.1f}%) have a closing snapshot")
    return base


def computable_weeks(conn, deck, platform: str, week: str,
                     weeks: int = tx.TREND_WEEKS,
                     days: Optional[list[str]] = None) -> dict[str, Any]:
    """How many of the trend table's weeks this figure can be computed for, and why not.

    Boundary availability ONLY — it does not run the sum. That is exactly the right test for
    a coverage STATEMENT: it answers "is the capture history there", which is the constraint
    that actually decides, without 11 more aggregate queries per platform.

    `days` is accepted so the caller can pass the capture-day list it already read; scanning
    post_metrics once per platform instead of twice halves the slide's query cost.
    """
    days = capture_days(conn, platform) if days is None else days
    trailing = deck._recent_weeks(
        date.fromisoformat(deck._week_bounds(week)[0]), weeks + 1)[1:]
    ordered = list(reversed(trailing)) + [week]
    ok: list[str] = []
    for w in ordered:
        s, e = deck._week_bounds(w)
        od, cd = _boundary_day(days, s), _boundary_day(days, e)
        if not (od and cd):
            continue
        # The SAME span rule `back_catalogue` enforces. If this test were only about boundary
        # existence, the slide would claim a week is computable and then render its absence.
        if (date.fromisoformat(cd) - date.fromisoformat(od)).days < MIN_SPAN_DAYS:
            continue
        ok.append(w)
    return {"platform": platform, "total": len(ordered), "computable": ok,
            "n": len(ok), "first_capture": days[0] if days else None}


# --------------------------------------------------------------------------- #
# The words
# --------------------------------------------------------------------------- #
def derivation_note() -> str:
    """The REQUIRED sentence naming this as a derived floor. Rendered on the slide, every
    time, in the assembler's own string — a reader who sees only this box must still know
    the number is derived, is a floor, and is not a platform-reported metric."""
    return (
        "DERIVED, not a reported metric: for every post published BEFORE this week, the "
        "impressions it gained between a snapshot at the start of the week and one at the "
        "end. It is a FLOOR — posts without a usable snapshot at both boundaries are left "
        "out entirely rather than counted from zero, so the true figure is higher by however "
        "much those posts earned.")


def comparison_note() -> str:
    """Why the two numbers on this slide can sit side by side."""
    return (
        "Both figures are earnings DURING the week, measured to the same closing snapshot: "
        "posts published this week started it at zero, so their snapshot is their week. "
        "Neither is a lifetime total.")


def _span_words(r: dict) -> str:
    """The measured span, in days AND dates.

    The day count leads deliberately. Captures are irregular, so two weeks in the same deck
    can be measured over spans of different length; a reader comparing them needs that fact
    before the dates, not inferable from them.
    """
    if not (r["open_day"] and r["close_day"]):
        return "no measurable span"
    return (f"measured over {r['span_days']} days of the 7 "
            f"({r['open_day']} to {r['close_day']})")


def detail_words(r: dict) -> str:
    """The per-platform sub-label: what was covered and over what span, or why nothing."""
    if not r["computable"]:
        return r["absent_reason"] or "Not computable."
    s = (f"{r['paired']:,} of {r['prior_posts']:,} previously-published posts paired "
         f"({r['coverage'] * 100:.1f}%), {_span_words(r)}.")
    if r["revised_down"]:
        s += (f" {r['revised_down']} post(s) were revised DOWN by the platform between "
              f"snapshots, subtracting {r['revised_amt']:,} — kept in, not clamped.")
    if r["week_earned"] is None and r.get("week_absent_reason"):
        s += (f" The this-week figure is {EM}: {r['week_absent_reason']}.")
    return s


def weeks_words(cw: dict) -> str:
    """The REQUIRED limit statement: how much of the trend window this figure exists for."""
    if cw["n"] == 0:
        return (f"Not computable for any of the last {cw['total']} weeks: post-metric capture "
                f"history begins {cw['first_capture'] or 'never'}.")
    return (f"Computable for {cw['n']} of the last {cw['total']} weeks — post-metric capture "
            f"history begins {cw['first_capture']}, and a later week is skipped when it has "
            f"no capture within {BOUNDARY_TOLERANCE_DAYS} days of a boundary, or when the "
            f"two nearest captures leave under {MIN_SPAN_DAYS} days of the week measurable. "
            f"Skipped weeks are shown as {EM}, never as zero.")


# --------------------------------------------------------------------------- #
# Slide + token spec — the SINGLE source for the generated spec and the assembler
# --------------------------------------------------------------------------- #
SLIDE_SPEC: list[dict[str, Any]] = [
    {"n": 1, "id": "back_catalogue", "title": "Impressions from previous posts",
     "repeat_platforms": True,
     # No token for the slide title: it is a constant, and every other slide in this deck
     # carries its title as static template furniture. A title token would also need a slot,
     # and `deck_full_template.slots()` only registers ELEMENTS — so it would be declared,
     # unfillable, and would fail the contract it exists to satisfy.
     "tokens": [
         ("bc_derivation", "deck_back_catalog.derivation_note() — REQUIRED; names the figure "
                           "as DERIVED and as a FLOOR over paired posts",
          "never absent; without it a derived floor reads as a reported total"),
         ("bc_comparison", "deck_back_catalog.comparison_note() — REQUIRED; states that both "
                           "numbers are week EARNINGS, not lifetime totals",
          "never absent; it is what stops the two columns being read as different grains"),
         ("bc_weeks", "deck_back_catalog.weeks_words() — REQUIRED; how many of the trend "
                      "window's weeks the figure exists for, and why not the rest",
          "never absent"),
         ("bc_{p}_name", "PLATFORM_LABELS[{p}] — constant", "n/a (constant)"),
         ("bc_{p}_value", "back_catalogue({p})['earned'] — impressions earned this week by "
                          "posts published before it",
          f"`{EM}` when the week is not computable for this platform — never 0"),
         ("bc_{p}_thisweek", "back_catalogue({p})['week_earned'] — impressions earned this "
                             "week by posts published DURING it (same closing snapshot)",
          f"`{EM}` when the week is not computable for this platform — never 0"),
         ("bc_{p}_detail", "deck_back_catalog.detail_words({p}) — REQUIRED; pairing coverage "
                           "and the measured snapshot span, or the named reason for absence",
          "never absent; carries the absence reason when the figure is absent"),
     ]},
]


def token_spec() -> list[dict[str, Any]]:
    """One row per CONCRETE token — every `{p}` expanded over PLATFORMS, in slide order."""
    out: list[dict[str, Any]] = []
    for sl in SLIDE_SPEC:
        for name, source, absent in sl["tokens"]:
            if "{p}" in name and sl.get("repeat_platforms"):
                pairs = [(name.format(p=p), p) for p in PLATFORMS]
            else:
                pairs = [(name, None)]
            for nm, p in pairs:
                out.append({
                    "slide": sl["n"], "slide_id": sl["id"], "slide_title": sl["title"],
                    "token": nm,
                    "source": source.replace("{p}", p) if p else source,
                    "absent_form": absent,
                })
    return out


def assemble(conn, api, deck, week: Optional[str] = None) -> dict[str, Any]:
    """The back-catalogue slide as data. Week resolution matches every other section exactly."""
    from web.deck_generate import fmt_range  # noqa: PLC0415 — one number voice, single source

    today = deck_today()
    maxd = conn.execute(
        "SELECT MAX(substr(published_at,1,10)) FROM posts WHERE published_at IS NOT NULL"
    ).fetchone()[0]
    data_through = min(date.fromisoformat(maxd), today) if maxd else today
    cur_start = deck._week_start(today)
    selectable = deck._recent_weeks(today, deck.WEEKS_BACK)

    # ONE definition (web/deck.resolve_default_week). Six copies of this existed,
    # every one falling back to selectable[0] — the IN-PROGRESS week each of them
    # documents it must never default to.
    default_week = deck.resolve_default_week(selectable, cur_start, data_through)
    wk = week if (week in selectable) else default_week
    S, E = deck._week_bounds(wk)

    # Read each platform's capture history ONCE and hand it to both consumers.
    days = {p: capture_days(conn, p) for p in PLATFORMS}
    figures = {p: back_catalogue(conn, api, deck, p, S, E, days=days[p]) for p in PLATFORMS}
    cw = {p: computable_weeks(conn, deck, p, wk, days=days[p]) for p in PLATFORMS}

    # The limit statement is per-platform underneath, but the slide carries ONE line. Report
    # the WORST case, named — a single "5 of 11" that quietly came from the best platform
    # would overstate the other two.
    worst = min(PLATFORMS, key=lambda p: cw[p]["n"])
    weeks_line = weeks_words(cw[worst])
    if len({cw[p]["n"] for p in PLATFORMS}) > 1:
        spread = ", ".join(f"{PLATFORM_LABELS[p]} {cw[p]['n']}" for p in PLATFORMS)
        weeks_line += f" By platform: {spread} of {cw[worst]['total']}."

    t: dict[str, str] = {
        "bc_derivation": derivation_note(),
        "bc_comparison": comparison_note(),
        "bc_weeks": weeks_line,
    }
    for p in PLATFORMS:
        r = figures[p]
        t[f"bc_{p}_name"] = PLATFORM_LABELS[p]
        t[f"bc_{p}_value"] = tx._fmt(r["earned"])
        t[f"bc_{p}_thisweek"] = tx._fmt(r["week_earned"])
        t[f"bc_{p}_detail"] = detail_words(r)

    notes = [f"{PLATFORM_LABELS[p]}: {figures[p]['absent_reason']}"
             for p in PLATFORMS if not figures[p]["computable"]]

    return {
        "section": "back_catalogue",
        "platforms": list(PLATFORMS),
        "week": wk, "week_start": S, "week_end": E,
        "week_range": fmt_range(S, E),
        "default_week": default_week,
        "weeks": selectable,
        "figures": figures,
        "computable_weeks": cw,
        "notes": notes,
        "warnings": [],
        "tokens": t,
    }


def _spec_markdown() -> str:
    rows = token_spec()
    out = ["# Back-catalogue slide — Slides template spec", "",
           f"{len(SLIDE_SPEC)} slide, {len(rows)} tokens. Generated from "
           "`web/deck_back_catalog.py:SLIDE_SPEC` — regenerate with "
           "`python -m web.deck_back_catalog spec`, never hand-edit.", ""]
    for s in SLIDE_SPEC:
        out += [f"## Slide {s['n']} — {s['title']}", "",
                "| token | source | absent form |", "|---|---|---|"]
        for r in rows:
            if r["slide"] == s["n"]:
                out.append(f"| `{{{{{r['token']}}}}}` | {r['source']} | {r['absent_form']} |")
        out.append("")
    return "\n".join(out)


if __name__ == "__main__":
    import sys as _sys
    if len(_sys.argv) > 1 and _sys.argv[1] == "spec":
        print(_spec_markdown())
    else:
        print("usage: python -m web.deck_back_catalog spec")
