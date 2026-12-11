"""Tests for web/drivers.py — Phase-5 driver modelling (correlational).

Pins the four properties the model is not allowed to lose:

  1. NO PEOPLE. The engine never reads people/credits/post_attribution and emits
     no editor field. Enforced by scanning the module's SQL string literals, so a
     future edit that slices by editor fails the suite rather than the review.
  2. STABILITY. A finding surfaces only if it holds the same direction in >= 3 of
     the last 4 completed weeks, never flips sign significantly, and every one of
     those weeks had enough data to judge.
  3. NO DOUBLE-COUNTING. A two-level feature emits ONE finding, not a fact and
     its own inverse.
  4. RANDOM EFFECTS. Cohorts that disagree widen the interval instead of being
     out-voted by whichever handle posted most.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_drivers.py
"""
from __future__ import annotations

import ast
import math
import os
import random
import re
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="drivers_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ.pop("DRIVER_MODEL_ENABLED", None)

from web import drivers as D  # noqa: E402

# Four consecutive Sun-Sat weeks, oldest first.
W0 = date(2026, 6, 7)
WEEKS = [(W0 + timedelta(days=7 * i), W0 + timedelta(days=7 * i + 6)) for i in range(4)]


# --------------------------------------------------------------- synthetic ---
def _feature(emit=("on",)):
    """A single binary feature keyed off Row.title, so a test controls exactly
    which posts are 'in level' without depending on caption parsing."""
    return D.Feature(
        key="flag", label="Flag", level_of=lambda r: "on" if r.title == "on" else "off",
        levels=(("on", "flag is on"), ("off", "flag is off")),
        confounders=("synthetic",), emit_levels=emit,
    )


def _rows(week_mult: list[float], handles=("h1", "h2"), per_side=40, seed=7,
          fmt="TEST_VIDEO", platform="test"):
    """`per_side` on-posts and `per_side` off-posts per handle per week.
    Off-posts centre on 1000; on-posts on 1000 * week_mult[w]. Log-normal noise
    keeps every cohort's variance strictly positive (the engine drops zero-var
    cohorts as unusable)."""
    rng = random.Random(seed)
    out = []
    for w, (a, _b) in enumerate(WEEKS):
        for h in handles:
            for side in ("on", "off"):
                mult = week_mult[w] if side == "on" else 1.0
                for i in range(per_side):
                    day = a + timedelta(days=i % 7)
                    val = 1000.0 * mult * math.exp(rng.gauss(0, 0.35))
                    out.append(D.Row(
                        post_id=f"{platform}:{h}:{w}:{side}:{i}", platform=platform,
                        post_format=fmt, handle=h,
                        published_at=day.isoformat() + "T12:00:00Z",
                        title=side, metric=val, metric_name="views", day=day))
    return out


def _build(rows, feature):
    """Returns (findings, hidden) — tests_run is asserted separately."""
    real = D.FEATURES
    D.FEATURES = (feature,)
    try:
        f, h, _tests = D.build_findings(rows, WEEKS, stability_weeks=4)
        return f, h
    finally:
        D.FEATURES = real


def _reasons(hidden):
    return {h["reason"] for h in hidden}


# ------------------------------------------------------------ 1. no people ---
def test_engine_never_reads_people():
    """Scan STRING LITERALS only — the module docstring legitimately mentions the
    tables it refuses to read, and a naive substring scan would flag the promise
    along with the violation."""
    src = (ROOT / "web" / "drivers.py").read_text()
    tree = ast.parse(src)
    literals = [n.value for n in ast.walk(tree)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    # A docstring is a Constant too; SQL is what we care about, so look for the
    # shape of a table reference rather than the bare word.
    banned = re.compile(r"\b(from|join|into|update)\s+(people|credits|post_attribution)\b",
                        re.IGNORECASE)
    for lit in literals:
        assert not banned.search(lit), f"driver SQL touches a people table: {lit[:120]!r}"
    print("  ok: no people/credits/post_attribution table in any driver SQL")


def test_findings_carry_no_person_field():
    findings, _ = _build(_rows([2.0] * 4), _feature())
    assert findings, "expected a surfaced finding to inspect"
    banned = ("person", "editor", "people", "credit", "assignee", "author")
    for f in findings:
        for key in f:
            assert not any(b in key.lower() for b in banned), f"person-ish key: {key}"
    print("  ok: surfaced findings expose no person-shaped field")


# ------------------------------------------------------------ 2. stability ---
class _FakePooled:
    """Stands in for a per-week Pooled so the stability rule is pinned exactly,
    without depending on which synthetic numbers happen to reach significance."""
    def __init__(self, delta, significant=True, n_posts=999):
        self.delta = delta
        self.n_posts = n_posts
        self._sig = significant

    @property
    def sign(self):
        return 1 if self.delta > 0 else (-1 if self.delta < 0 else 0)

    @property
    def significant(self):
        return self._sig


def _stability_with(weekly, pooled_sign=1):
    """weekly: list of _FakePooled | None (None => that week can't be judged)."""
    real = D._pool_over
    it = iter(weekly)
    D._pool_over = lambda *a, **k: (next(it), D.PoolDiag())
    try:
        return D._stability([[] for _ in weekly], lambda r: True, pooled_sign)
    finally:
        D._pool_over = real


def test_stability_four_of_four_is_stable():
    s = _stability_with([_FakePooled(0.5) for _ in range(4)])
    assert s.qualified and not s.sign_flip and s.weeks_agree == 4 and s.stable, s
    print("  ok: 4 of 4 weeks agreeing -> stable")


def test_stability_three_of_four_is_stable():
    # one week leans the other way but not significantly -> allowed, not a flip
    s = _stability_with([_FakePooled(0.5), _FakePooled(0.5), _FakePooled(0.5),
                         _FakePooled(-0.1, significant=False)])
    assert s.weeks_agree == 3 and not s.sign_flip and s.stable, s
    print("  ok: exactly 3 of 4 (one weak dissenter) -> stable, at the threshold")


def test_stability_two_of_four_is_unstable():
    s = _stability_with([_FakePooled(0.5), _FakePooled(0.5),
                         _FakePooled(-0.1, significant=False),
                         _FakePooled(-0.1, significant=False)])
    assert s.weeks_agree == 2 and not s.stable, s
    print("  ok: 2 of 4 -> unstable, hidden")


def test_stability_significant_sign_flip_kills_it():
    # 3 of 4 agree, but one week significantly reverses -> hidden regardless.
    s = _stability_with([_FakePooled(0.5), _FakePooled(0.5), _FakePooled(0.5),
                         _FakePooled(-0.5, significant=True)])
    assert s.weeks_agree == 3 and s.sign_flip and not s.stable, s
    print("  ok: a significant sign flip overrides a 3-of-4 majority")


def test_stability_unjudgeable_week_disqualifies():
    # 'Stable' must mean observed-to-hold, never merely never-observed-to-fail.
    s = _stability_with([_FakePooled(0.5), _FakePooled(0.5), _FakePooled(0.5), None])
    assert not s.qualified and not s.stable, s
    print("  ok: a week too thin to judge disqualifies the finding")


def test_stability_thin_week_below_platform_floor_disqualifies():
    s = _stability_with([_FakePooled(0.5), _FakePooled(0.5), _FakePooled(0.5),
                         _FakePooled(0.5, n_posts=D.WEEK_PLATFORM_FLOOR - 1)])
    assert not s.qualified and not s.stable, s
    print("  ok: a week under WEEK_PLATFORM_FLOOR disqualifies the finding")


def test_end_to_end_stable_effect_surfaces():
    findings, _hidden = _build(_rows([2.0] * 4), _feature())
    assert len(findings) == 1, findings
    f = findings[0]
    assert f["direction"] == "higher" and f["factor"] > 1.4, f
    assert f["weeks_agree"] == 4 and f["weeks_total"] == 4, f
    assert f["ci"][0] > 1.0, f            # interval excludes "no effect"
    print(f"  ok: a genuinely stable +100% effect surfaces (x{f['factor']:.2f}, 4/4 weeks)")


def test_end_to_end_sign_flip_is_hidden():
    # Three weeks strongly up, the last strongly down -> whiplash, must not surface.
    findings, hidden = _build(_rows([2.0, 2.0, 2.0, 0.4]), _feature())
    assert not findings, findings
    assert D.HIDDEN_SIGN_FLIP in _reasons(hidden) or D.HIDDEN_UNSTABLE in _reasons(hidden), hidden
    print("  ok: a whiplash effect (3 up, 1 sharply down) never surfaces")


NO_EVIDENCE = {D.HIDDEN_NOT_SIGNIFICANT, D.HIDDEN_COHORTS_DISAGREE, D.HIDDEN_FDR}


def test_end_to_end_no_effect_is_hidden():
    """With two handles and no true effect, their signs are a coin flip, so the
    cohort-agreement gate usually fires before the significance gate. Either way
    the finding must not surface — assert the outcome, not which gate caught it."""
    findings, hidden = _build(_rows([1.0] * 4), _feature())
    assert not findings, findings
    assert _reasons(hidden) & NO_EVIDENCE, _reasons(hidden)
    print("  ok: no real effect -> hidden (no evidence)")


def test_single_handle_never_surfaces():
    findings, hidden = _build(_rows([2.0] * 4, handles=("solo",)), _feature())
    assert not findings, findings
    assert D.HIDDEN_FEW_COHORTS in _reasons(hidden), _reasons(hidden)
    print("  ok: one handle can never make a platform finding")


def test_below_finding_floor_is_hidden():
    # 2 handles, but only ~30 posts/side/handle total across all 4 weeks.
    findings, hidden = _build(_rows([2.0] * 4, per_side=8), _feature())
    assert not findings, findings
    assert _reasons(hidden) & {D.HIDDEN_BELOW_FLOOR, D.HIDDEN_FEW_COHORTS}, _reasons(hidden)
    print("  ok: a thin sample is hidden, never shown with a caveat")


# ---------------- REGRESSION: the weekly cohort floor is not the window floor --
def test_weekly_stability_uses_the_weekly_cohort_floor():
    """Regression. _pool_over used to hardcode COHORT_FLOOR (50 posts), and
    _stability calls it on ONE week's rows — so a cohort needed 50 posts *inside a
    single week* to be judged. Real handles post 10-20/week, so nearly every
    finding died as `insufficient_weekly_history`, and the survivors were just the
    highest-volume handles. The stability gate was a volume filter.

    These rows give each cohort 20 posts/week (>= WEEK_COHORT_FLOOR=15, well under
    COHORT_FLOOR=50) and 80 over the window. They must now surface."""
    assert D.WEEK_COHORT_FLOOR < D.COHORT_FLOOR, "the weekly floor must be the looser one"
    rows = _rows([2.0] * 4, handles=("h1", "h2", "h3"), per_side=10)
    per_cohort_per_week = 20
    assert per_cohort_per_week < D.COHORT_FLOOR, "precondition: under the window floor"

    findings, hidden = _build(rows, _feature())
    assert findings, f"weekly floor still blocking: {_reasons(hidden)}"
    assert findings[0]["weeks_agree"] == 4, findings[0]
    print("  ok: cohorts of 20 posts/week are judged weekly (was: all hidden)")


def test_week_platform_floor_is_reachable():
    """With the old 50-post weekly cohort floor, 2 cohorts x 50 posts = 100 always
    exceeded WEEK_PLATFORM_FLOOR=50, making that constant dead. It must bind now."""
    assert D.WEEK_MIN_COHORTS * D.WEEK_COHORT_FLOOR < D.WEEK_PLATFORM_FLOOR, (
        "WEEK_PLATFORM_FLOOR can never bind and is dead code")
    print("  ok: WEEK_PLATFORM_FLOOR actually constrains a qualifying week")


# ------------------- REGRESSION: multiple comparisons are corrected -----------
def test_bh_rejects_nothing_when_all_null():
    """77 tests at raw alpha=0.05 yield ~4 expected false 'significant' findings.
    BH must not reject a family of uniform p-values."""
    pvals = [(i + 0.5) / 77 for i in range(77)]        # ~uniform under the null
    rejected = D._bh_reject(pvals, D.FDR_Q)
    assert len(rejected) <= 1, f"BH rejected {len(rejected)} of 77 null hypotheses"
    raw = sum(1 for p in pvals if p <= 0.05)
    assert raw >= 3, raw
    print(f"  ok: BH rejects {len(rejected)} of 77 nulls where raw alpha=.05 takes {raw}")


def test_bh_still_finds_a_real_effect():
    pvals = [1e-9, 1e-8, 1e-7] + [(i + 0.5) / 74 for i in range(74)]
    rejected = D._bh_reject(pvals, D.FDR_Q)
    assert {0, 1, 2} <= rejected, rejected
    print("  ok: BH keeps genuinely strong effects")


def test_bh_is_stricter_than_the_raw_interval():
    """Every surfaced finding is BH-rejected, and BH's critical value is always
    <= q. So a shown finding's 95% CI can never contain 'no effect' — the card's
    interval never contradicts the decision to show it."""
    for m in (1, 5, 77):
        pvals = [0.04] * m
        rejected = D._bh_reject(pvals, D.FDR_Q)
        for i in rejected:
            assert pvals[i] <= D.FDR_Q, (m, pvals[i])
    print("  ok: BH rejection implies p <= q <= 0.05, so the CI always excludes zero")


def test_p_value_matches_a_known_z():
    assert abs(D._p_two_sided(1.959963984540054, 1.0) - 0.05) < 1e-6
    assert D._p_two_sided(0.0, 1.0) == 1.0
    assert D._p_two_sided(1.0, 0.0) == 1.0        # degenerate SE -> no evidence
    print("  ok: two-sided p from z is exact at the 1.96 boundary")


def test_build_findings_reports_tests_run():
    real = D.FEATURES
    D.FEATURES = (_feature(),)
    try:
        _f, _h, tests_run = D.build_findings(_rows([2.0] * 4), WEEKS, stability_weeks=4)
    finally:
        D.FEATURES = real
    assert tests_run == 1, tests_run       # one platform x one feature x one level
    print("  ok: the family size is reported, not hidden")


# --------------- REGRESSION: hidden reasons name the real cause ---------------
def test_hidden_reason_distinguishes_level_floor_from_few_cohorts():
    """`_pool_over` returning None used to always be reported as 'too few
    cohorts', so the panel's own 'what we're not showing' could be wrong."""
    # cohorts are big (80/week) but the 'on' side never reaches LEVEL_FLOOR=30.
    rows = [r for r in _rows([2.0] * 4, per_side=40)
            if r.title == "off" or int(r.post_id.rsplit(":", 1)[1]) < 2]
    _f, hidden = _build(rows, _feature())
    assert D.HIDDEN_LEVEL_FLOOR in _reasons(hidden), _reasons(hidden)
    print("  ok: a level-floor miss is not mislabelled as 'too few cohorts'")


# ------------------------------------------------- 3. complement dedupe ------
def test_binary_features_emit_one_level():
    for f in D.FEATURES:
        if len(f.levels) == 2:
            assert len(f.surfaced_levels()) == 1, (
                f"{f.key} would emit a fact and its own inverse")
    print("  ok: every two-level feature surfaces one finding, not two")


def test_binary_dedupe_is_structural_not_configured():
    """A contributor adding a yes/no feature and forgetting emit_levels must not
    silently ship a fact and its own inverse as two findings."""
    forgot = D.Feature(key="f", label="F", level_of=lambda r: "on" if r.title == "on" else "off",
                       levels=(("on", "x"), ("off", "y")), confounders=())
    assert forgot.emit_levels == ()
    assert len(forgot.surfaced_levels()) == 1, forgot.surfaced_levels()
    findings, _ = _build(_rows([2.0] * 4), forgot)
    assert len(findings) == 1, findings
    print("  ok: arity alone dedupes a binary feature — no config line to forget")


def test_multilevel_features_emit_every_level():
    for f in D.FEATURES:
        if len(f.levels) > 2 and not f.emit_levels:
            assert len(f.surfaced_levels()) == len(f.levels), f.key
    print("  ok: 3+ level features keep all their (non-complementary) contrasts")


def test_complement_not_double_reported_end_to_end():
    findings, _ = _build(_rows([2.0] * 4), _feature(emit=("on",)))
    assert len(findings) == 1, "the 'off' level is the inverse of 'on', not a 2nd finding"
    print("  ok: end to end, a binary split yields exactly one finding")


# ------------------------------------------------- 4. outcome-derived bar ----
def test_no_feature_is_derived_from_the_outcome():
    """Distribution mix / trajectory features are outcomes of the algorithm. If
    one ever became a 'driver', 'For You share predicts views' would ship as an
    insight — a tautology, since For You share IS how TikTok delivers views."""
    assert not any(f.derived_from_outcome for f in D.FEATURES)
    print("  ok: no outcome-derived feature is registered as a driver")


def test_outcome_derived_feature_is_skipped_by_the_builder():
    tainted = D.Feature(
        key="tainted", label="Tainted", level_of=lambda r: "on" if r.title == "on" else "off",
        levels=(("on", "x"), ("off", "y")), confounders=(), emit_levels=("on",),
        derived_from_outcome=True)
    findings, hidden = _build(_rows([2.0] * 4), tainted)
    assert not findings and not hidden, "an outcome-derived feature must be skipped entirely"
    print("  ok: the builder skips an outcome-derived feature even when it 'works'")


# ------------------------------------------------------- 5. random effects ---
def _eff(delta, var, n=200):
    return D.CohortEffect(("p", "f", "h"), delta, var, n, n, "views")


def test_random_effects_widens_when_cohorts_disagree():
    """Two precise cohorts pointing opposite ways must NOT yield a confident
    platform number. Under fixed effects the interval would be ~sqrt(var/2)-tight
    around ~0; DerSimonian-Laird inflates it by the between-cohort spread."""
    agree = D._pool([_eff(0.5, 0.001), _eff(0.5, 0.001)])
    disagree = D._pool([_eff(0.5, 0.001), _eff(-0.5, 0.001)])
    assert agree.significant, agree
    assert not disagree.significant, disagree
    assert disagree.se > agree.se * 10, (agree.se, disagree.se)
    assert disagree.i2 > 0.9, disagree.i2
    print(f"  ok: disagreeing cohorts -> not significant (SE {agree.se:.4f} -> {disagree.se:.3f})")


def test_big_cohort_cannot_outvote_disagreeing_cohorts():
    """The exact failure random effects was adopted to prevent: one 2,000-post
    handle pulling the platform's sign away from three handles that disagree.

    Fixed effects weights by 1/var, so the big cohort's precision alone flips the
    pooled sign POSITIVE (+0.39) even though three of four cohorts are negative.
    Random effects adds the between-cohort spread to every weight, the weights
    even out, the three-cohort majority wins (-0.12), and the interval refuses to
    call it significant at all."""
    effects = [_eff(0.4, 0.00005, n=2000)] + [_eff(-0.3, 0.01) for _ in range(3)]

    w = [1.0 / e.var for e in effects]
    fixed_delta = sum(wi * e.delta for wi, e in zip(w, effects)) / sum(w)
    assert fixed_delta > 0, "precondition: fixed effects would follow the big cohort"

    pooled = D._pool(effects)
    assert pooled.sign == -1, (fixed_delta, pooled.delta)   # majority of cohorts wins
    assert not pooled.significant, pooled                   # ...and stays humble about it
    assert pooled.i2 > 0.9, pooled.i2
    print(f"  ok: fixed would say {fixed_delta:+.2f}; random-effects says "
          f"{pooled.delta:+.2f} and calls it insignificant")


def test_cohort_agreement_gate_hides_coin_flips():
    assert 0.0 < D.MIN_COHORT_AGREEMENT <= 1.0
    p = D._pool([_eff(0.5, 0.01), _eff(0.5, 0.01), _eff(-0.4, 0.01), _eff(-0.4, 0.01)])
    assert p.agreement <= 0.5 < D.MIN_COHORT_AGREEMENT, p.agreement
    print("  ok: a 50/50 sign split falls under the cohort-agreement gate")


# ------------------------------------------------------------- 6. plumbing ---
def test_week_start_is_sunday_and_matches_deck():
    from web import deck as web_deck
    for d in (date(2026, 7, 10), date(2026, 7, 5), date(2026, 6, 30)):
        assert D.week_start(d) == web_deck._week_start(d), d
        assert D.week_start(d).weekday() == 6, "Sun-Sat weeks, per the team convention"
    print("  ok: week_start is Sunday and agrees with web/deck.py")


def test_completed_weeks_excludes_the_in_progress_week():
    # 2026-07-10 is a Friday: its own week (Sun 07-05..Sat 07-11) is incomplete.
    weeks = D.completed_weeks(date(2026, 7, 10), 4)
    assert len(weeks) == 4
    assert weeks[-1] == (date(2026, 6, 28), date(2026, 7, 4)), weeks[-1]
    assert all(a.weekday() == 6 and b.weekday() == 5 for a, b in weeks)
    print("  ok: the in-progress week is excluded (no partial-week whiplash)")


def test_disabled_payload_runs_no_compute():
    p = D.disabled_payload()
    assert p["enabled"] is False and p["findings"] == [] and p["distribution"] == []
    assert "Correlational" in p["disclaimer"]
    print("  ok: flag off -> {enabled: false}, no findings, no compute")


def test_methodology_explains_why_not_handle_size():
    """The 'why these can't be handle-size artifacts' argument must live in the
    payload copy, not only in the code/commit — a teammate reads it in the panel."""
    m = D.METHODOLOGY
    assert m["headline"] and m["steps"] and m["short"], m
    blob = " ".join([m["headline"], m["short"], *m["steps"]]).lower()
    # names the ACTUAL method (not the fixed-effects the user's note guessed)
    assert ("random-effect" in blob or "random effect" in blob or "dersimonian" in blob), blob
    # the load-bearing point: fixed-effects was rejected, and the reason is handle size
    assert ("fixed-effect" in blob or "fixed effect" in blob), "must say fixed-effects was rejected"
    assert "handle" in blob and ("dominate" in blob or "size" in blob or "high-volume" in blob), blob
    print("  ok: methodology names random-effects and argues the handle-size point")


def test_payload_carries_methodology():
    weeks = D.completed_weeks(date(2026, 7, 10), D.ANALYSIS_WEEKS)
    p = D._payload(date(2026, 7, 10), weeks, weeks[0][0], weeks[-1][1],
                   [], [], [], 0, [], [])
    assert p["methodology"] is D.METHODOLOGY, "methodology must reach the panel"
    assert p["methodology"]["short"], p["methodology"]
    print("  ok: /api/drivers payload carries the methodology block")


def test_flag_is_read_per_request():
    os.environ.pop("DRIVER_MODEL_ENABLED", None)
    assert D._enabled() is False
    for truthy in ("1", "true", "TRUE", "yes"):
        os.environ["DRIVER_MODEL_ENABLED"] = truthy
        assert D._enabled() is True, truthy
    os.environ["DRIVER_MODEL_ENABLED"] = "off"
    assert D._enabled() is False
    os.environ.pop("DRIVER_MODEL_ENABLED", None)
    print("  ok: DRIVER_MODEL_ENABLED parsed per call, defaults off")


def test_every_finding_is_labelled_correlational():
    findings, _ = _build(_rows([2.0] * 4), _feature())
    for f in findings:
        assert "Associated with, not shown to cause." in f["claim"], f["claim"]
        assert f["confounders"], "a finding must always disclose what it cannot control"
    print("  ok: every claim carries its correlational label and confounders")


def test_every_level_label_is_a_grammatical_predicate():
    """Claims read 'Posts {level_label} typically saw ...'. A noun-phrase label
    produced 'Posts whose caption under 60 characters typically saw 52% more'
    on the rendered panel. Each label must complete the sentence."""
    for f in D.FEATURES:
        for _key, label in f.levels:
            claim = D._claim(f, label, 1.5, "views")
            assert claim.startswith("Posts "), claim
            assert " whose whose " not in claim and "Posts whose published" not in claim, claim
            head = claim.split(" typically saw")[0]
            assert head.split()[1] in ("published", "with", "whose"), (
                f"level label {label!r} does not read as a predicate: {head!r}")
    print("  ok: every level label completes 'Posts ___ typically saw ...'")


def test_binary_features_surface_the_marked_level():
    """Arity dedupe keeps levels[0]; that must be the MARKED level, or the panel
    would report 'posts with no question mark' as the finding."""
    marked = {"posting_day_type": "weekend", "caption_question": "question",
              "caption_number": "has_number", "caption_hashtags": "hashtag_heavy"}
    for f in D.FEATURES:
        if f.key in marked:
            assert f.surfaced_levels()[0][0] == marked[f.key], f.surfaced_levels()
    print("  ok: binary features surface the marked level, not its negation")


def test_claim_says_typically_not_averaged():
    """exp(mean(log1p(x))) is a geometric mean. Saying 'averaged' would misstate
    what was computed — one viral post owns an arithmetic mean, not this."""
    findings, _ = _build(_rows([2.0] * 4), _feature())
    assert "typically saw" in findings[0]["claim"], findings[0]["claim"]
    assert "averaged" not in findings[0]["claim"]
    print("  ok: claims say 'typically' (geometric mean), never 'averaged'")


# ----------------------------------- 5. worth testing / exemplars / insight ---
def test_findings_carry_suggestion_lever_and_examples():
    """The decision-useful layer: every surfaced finding is a lever, framed as a
    testable 'Try …' line (conditional voice, NO effect size — the numbers stay
    on the fact line), and anchored to real posts on each side."""
    findings, _ = _build(_rows([2.0] * 4), _feature())
    f = findings[0]
    assert f["lever"] is True
    assert f["suggestion"].startswith("Try "), f["suggestion"]
    assert f["suggestion"].rstrip().endswith("next week."), f["suggestion"]
    assert "%" not in f["suggestion"], "effect size belongs to the fact line, not the suggestion"
    ex = f["examples"]
    assert set(ex) == {"level", "rest"}, ex.keys()
    assert 1 <= len(ex["level"]) <= D.EXAMPLES_PER_SIDE
    assert 1 <= len(ex["rest"]) <= D.EXAMPLES_PER_SIDE
    # The synthetic feature keys off title ('on'/'off'), so the caption tells us
    # each exemplar really sits on its claimed side of the comparison.
    assert all(p["caption"] == "on" for p in ex["level"]), ex["level"]
    assert all(p["caption"] == "off" for p in ex["rest"]), ex["rest"]
    for side in ex.values():
        ms = [p["metric"] for p in side]
        assert ms == sorted(ms, reverse=True), f"exemplars must be top-by-metric: {ms}"
        for p in side:
            assert set(p) >= {"post_id", "handle", "published_on", "caption",
                              "permalink", "metric", "metric_name"}, p
    print("  ok: findings carry lever=True, a 'Try …' suggestion, and per-side exemplars")


def test_exemplars_only_from_contributing_cohorts():
    """A cohort under the floor never contributed to the pooled number, so its
    posts must never appear as 'the posts behind it' — even when they carry the
    biggest metrics on the platform."""
    rows = _rows([2.0] * 4)
    day = WEEKS[0][0]
    for i in range(6):     # 6 posts: far under COHORT_FLOOR, monster metrics
        rows.append(D.Row(
            post_id=f"test:h3:{i}", platform="test", post_format="TEST_VIDEO",
            handle="h3", published_at=day.isoformat() + "T12:00:00Z",
            title="on", metric=10_000_000.0, metric_name="views", day=day))
    findings, _ = _build(rows, _feature())
    assert findings, "expected the h1/h2 finding to survive"
    handles = {p["handle"] for side in findings[0]["examples"].values() for p in side}
    assert "h3" not in handles, f"under-floor cohort leaked into exemplars: {handles}"
    print("  ok: exemplars come only from cohorts that produced the number")


def test_non_lever_feature_is_skipped_entirely():
    """Non-lever context (nothing the team can turn when making a post) is never
    a candidate finding — skipped like outcome-derived features, not 'hidden':
    'worth testing' must never suggest something nobody can act on."""
    feat = D.Feature(
        key="ctx", label="Ctx", level_of=lambda r: "on" if r.title == "on" else "off",
        levels=(("on", "ctx on"), ("off", "ctx off")), confounders=("synthetic",),
        emit_levels=("on",), lever=False)
    findings, hidden = _build(_rows([2.0] * 4), feat)
    assert not findings and not hidden, (findings, hidden)
    print("  ok: a lever=False feature is skipped entirely, never surfaced or 'hidden'")


def test_every_real_feature_is_a_lever_with_a_suggestion_template():
    """All shipped features are levers, and every (feature, level, direction)
    yields a well-formed conditional-voice suggestion — no KeyError, no blank,
    no effect size smuggled in."""
    for f in D.FEATURES:
        assert f.lever, f"non-lever feature {f.key} in FEATURES — move it to context"
        for level, label in f.surfaced_levels():
            for direction in ("higher", "lower"):
                s = D._suggestion(f.key, level, label, direction, "threads")
                assert s.startswith("Try ") and s.endswith("next week."), (f.key, level, direction, s)
                assert "%" not in s, (f.key, s)
                assert "Threads" in s, s
    print("  ok: every real feature is a lever with a full suggestion template")


def test_dist_insight_is_written_from_the_same_medians():
    """The distribution's one-line insight states the SAME median the block
    reports — TikTok gets the algorithmic-reach reading, others name the top
    source, empty shares yield None (never a fabricated sentence)."""
    tt = D._dist_insight("tiktok", [{"source": "for_you", "median_share": 0.96},
                                    {"source": "follow", "median_share": 0.01}])
    assert tt.startswith("96%"), tt
    assert "For You" in tt and "follower count barely matters" in tt, tt
    yt = D._dist_insight("youtube", [{"source": "SHORTS", "median_share": 0.62}])
    assert "62%" in yt and "Shorts" in yt, yt
    assert "not a property of the creative" in yt, yt
    assert D._dist_insight("tiktok", []) is None
    print("  ok: distribution insights restate the reported medians, nothing more")


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    print(f"running {len(tests)} driver-model tests\n")
    for t in tests:
        try:
            t()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {t.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {t.__name__}: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 50)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
