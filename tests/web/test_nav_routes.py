"""Regression net for the ui-next nav <-> screens wiring (web/ui-next/app.jsx).

app.jsx renders `screens[route.screen] || screens.overview`, so a nav route whose
screens-map entry goes missing doesn't crash — it SILENTLY falls through to
Overview (exactly how a rework can orphan a surface without any test noticing).
And because the screen modules are window-globals (main.jsx wires them in order),
a screen component that loses its file import or its Object.assign(window, ...)
throws a ReferenceError at render instead.

These tests parse the JSX statically (no node/JS runtime in the suite) and prove,
for EVERY sidebar nav route: it has its own screens-map entry, its own icon, a
component nobody else renders, and that component is defined, imported by
main.jsx, and assigned onto window. No pytest. Run directly:
    ./.venv/bin/python tests/web/test_nav_routes.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
UI = ROOT / "web" / "ui-next"
APP = (UI / "app.jsx").read_text(encoding="utf-8")
MAIN = (UI / "main.jsx").read_text(encoding="utf-8")
INSIGHTS = (UI / "screens-insights.jsx").read_text(encoding="utf-8")
ARCHIVE = (UI / "archive.jsx").read_text(encoding="utf-8")
# Code with /* block comments */ stripped: the archive lane's header comment
# NAMES the deleted AI lane (that's the point — it records why it must not come
# back), so the "no generative lane" pin below must read code, not prose.
ARCHIVE_CODE = re.sub(r"/\*.*?\*/", "", ARCHIVE, flags=re.S)
SCREENS_MAIN = (UI / "screens-main.jsx").read_text(encoding="utf-8")
TRENDS = (UI / "screens-trends.jsx").read_text(encoding="utf-8")
SYNC = (UI / "screens-sync.jsx").read_text(encoding="utf-8")
DECKS = (UI / "screens-deck.jsx").read_text(encoding="utf-8")


def _block(text: str, opener: str, closer: str, what: str) -> str:
    """The source between `opener` and the FIRST subsequent line-anchored `closer`.
    Line-anchored so JSX braces inside entries (e.g. editorId={route.editorId})
    can't end the block early."""
    m = re.search(re.escape(opener) + r"(.*?)" + closer, text, re.S)
    assert m, f"could not find the {what} block in app.jsx — did it move or get renamed?"
    return m.group(1)


def nav_items() -> list[str]:
    body = _block(APP, "const items = [", r"\n  \];", "sidebar nav items")
    keys = re.findall(r'\["(\w+)",\s*"[^"]+"\]', body)
    assert keys, "no nav items parsed from app.jsx — the items format changed?"
    return keys


def screens_map() -> dict[str, str]:
    body = _block(APP, "const screens = {", r"\n  \};", "screens map")
    entries = dict(re.findall(r"(\w+):\s*<(\w+)", body))
    assert entries, "no screens parsed from app.jsx — the screens-map format changed?"
    return entries


def icon_keys() -> set[str]:
    body = _block(APP, "const ICONS = {", r"\n\};", "ICONS map")
    return set(re.findall(r"^\s*(\w+):\s*<", body, re.M))


def defining_file(component: str) -> Path | None:
    """The ui-next module that defines `component` (function or const)."""
    pat = re.compile(rf"(?:function\s+{component}\s*\(|const\s+{component}\s*=)")
    for f in sorted(UI.glob("*.jsx")):
        if pat.search(f.read_text(encoding="utf-8")):
            return f
    return None


def window_assigned(component: str, text: str) -> bool:
    return bool(
        re.search(rf"Object\.assign\(window,\s*\{{[^}}]*\b{component}\b", text, re.S)
        or re.search(rf"window\.{component}\s*=", text)
    )


def test_every_nav_route_has_a_screen_entry():
    screens = screens_map()
    for key in nav_items():
        assert key in screens, (
            f"nav route '{key}' has no screens-map entry in app.jsx — "
            f"#s={key} would silently fall through to Overview"
        )


def test_every_nav_route_has_an_icon():
    icons = icon_keys()
    for key in nav_items():
        assert key in icons, f"nav route '{key}' has no ICONS entry — its sidebar item loses its icon"


def test_nav_routes_render_distinct_screens():
    screens = screens_map()
    seen: dict[str, str] = {}
    for key in nav_items():
        comp = screens.get(key)
        if comp is None:
            continue  # test_every_nav_route_has_a_screen_entry already flags this
        assert comp not in seen, (
            f"nav routes '{seen[comp]}' and '{key}' both render <{comp} /> — "
            f"one of them lost its own screen"
        )
        seen[comp] = key


def test_nav_screen_components_are_defined_imported_and_window_wired():
    screens = screens_map()
    for key in nav_items():
        comp = screens.get(key)
        if comp is None:
            continue
        src = defining_file(comp)
        assert src is not None, f"<{comp} /> (nav route '{key}') is not defined in any web/ui-next/*.jsx"
        if src.name == "app.jsx":
            continue  # same module as the screens map — no import/window wiring needed
        assert f"./{src.name}" in MAIN, (
            f"{src.name} defines <{comp} /> (nav route '{key}') but main.jsx never imports it — "
            f"the global would be undefined at render"
        )
        assert window_assigned(comp, src.read_text(encoding="utf-8")), (
            f"{src.name} defines <{comp} /> (nav route '{key}') but never assigns it onto window — "
            f"app.jsx's bare <{comp} /> reference would throw at render"
        )


"""------------------------------------------------------------------
Insights sub-tabs (#s=insights&tab=…) — screens-insights.jsx renders
`tabPanels[slug]` inside hidden-swapped panels, so a registry entry whose
panel goes missing renders an EMPTY tab (no crash, no test noise) — the
sub-tab twin of the screens-map fall-through above. And the restructure
moved every block into a tab component, so each block's honesty elements
(frames, correlational badges, sample floors, confidence dots, methodology
disclosure) are pinned to the component that now owns them.
------------------------------------------------------------------"""


def insights_tabs() -> list[str]:
    body = _block(INSIGHTS, "const INSIGHTS_TABS = [", r"\n\];", "INSIGHTS_TABS registry")
    keys = re.findall(r'\["([\w-]+)",\s*"[^"]+"\]', body)
    assert keys, "no sub-tabs parsed from screens-insights.jsx — the INSIGHTS_TABS format changed?"
    return keys


def insights_tab_panels() -> dict[str, str]:
    body = _block(INSIGHTS, "const tabPanels = {", r"\n  \};", "insights tabPanels map")
    entries = dict(re.findall(r'"([\w-]+)":\s*<(\w+)', body))
    assert entries, "no tab panels parsed from screens-insights.jsx — the tabPanels format changed?"
    return entries


def component_body(text: str, component: str, where: str) -> str:
    """Source of top-level `function component(…)` up to the next top-level def."""
    m = re.search(rf"^function {re.escape(component)}\(", text, re.M)
    assert m, f"component {component} is not defined in {where}"
    rest = text[m.start():]
    nxt = re.search(r"\nfunction \w+\(|\nconst [A-Z]\w* =", rest[1:])
    return rest[: nxt.start() + 1] if nxt else rest


def test_insights_subtabs_cover_the_agreed_sections():
    tabs = insights_tabs()
    assert tabs[0] == "whats-working", (
        f"the FIRST sub-tab is '{tabs[0]}' — bare #s=insights must land on What's working"
    )
    assert ": INSIGHTS_TABS[0][0]" in INSIGHTS, (
        "the unknown-tab fallback to INSIGHTS_TABS[0][0] is gone — a stale/mistyped "
        "tab param would render a blank Insights page"
    )
    assert set(tabs) == {"whats-working", "drivers", "ideas"}, (
        f"sub-tabs changed to {tabs} — update this test AND any #s=insights&tab=… links in Slack"
    )


def test_second_chances_promoted_to_top_level_with_graceful_deep_link():
    """Second chances left the Insights tab strip for its own nav section
    (2026-08-05, extracted to screens-second-chances.jsx). The old
    #s=insights&tab=second-chances links must keep meaning the same surface:
    InsightsScreen redirects them to #s=secondChances."""
    assert "second-chances" not in insights_tabs(), (
        "second-chances is back in INSIGHTS_TABS — it was deliberately promoted "
        "to a top-level section; re-embedding it needs the nav item removed too, "
        "not both"
    )
    assert 'route.tab === "second-chances"' in INSIGHTS, (
        "the legacy tab=second-chances redirect is gone — old Slack links would "
        "land on What's working, silently losing their meaning"
    )
    assert '{ screen: "secondChances" }' in INSIGHTS, (
        "the legacy tab=second-chances handler no longer navigates to the "
        "secondChances screen — the redirect must land on the SAME surface"
    )
    assert "secondChances" in nav_items(), (
        "secondChances is not in the sidebar nav — the surface would only be "
        "reachable through the legacy redirect"
    )
    nav = nav_items()
    assert nav.index("secondChances") == nav.index("insights") + 1, (
        "Second chances must sit directly after Insights in nav order "
        "(operator placement decision, 2026-08-05)"
    )
    assert "InsightsSecondChancesTab" not in INSIGHTS, (
        "screens-insights.jsx still references InsightsSecondChancesTab — the "
        "extraction left a dangling render or the surface exists in two places"
    )


def test_readiness_demoted_to_chip_with_graceful_deep_link():
    """Data readiness left the tab strip for a header chip. The old
    #s=insights&tab=readiness links must keep meaning 'show me the gates':
    the tab falls back to the default AND the gates card starts expanded."""
    assert "readiness" not in insights_tabs(), (
        "readiness is back in INSIGHTS_TABS — it was deliberately demoted to the "
        "header chip; re-promoting it needs the chip removed too, not both"
    )
    assert 'route.tab === "readiness"' in INSIGHTS, (
        "the legacy tab=readiness handler is gone — old Slack links would land on "
        "the default tab with the gates collapsed, silently losing their meaning"
    )
    assert "<GatesChip" in INSIGHTS and "<InsightsGatesCard" in INSIGHTS, (
        "the gates chip/card pair is not rendered — the readiness gates would have "
        "no surface at all while DRIVER_MODEL_ENABLED is on"
    )


def test_every_insights_subtab_has_a_distinct_defined_panel():
    tabs, panels = insights_tabs(), insights_tab_panels()
    seen: dict[str, str] = {}
    for slug in tabs:
        comp = panels.get(slug)
        assert comp, (
            f"sub-tab '{slug}' has no tabPanels entry — "
            f"#s=insights&tab={slug} would render an empty panel"
        )
        assert comp not in seen, (
            f"sub-tabs '{seen[comp]}' and '{slug}' both render <{comp} /> — one lost its own panel"
        )
        seen[comp] = slug
        assert defining_file(comp) is not None, (
            f"<{comp} /> (sub-tab '{slug}') is not defined in any web/ui-next/*.jsx"
        )
    for slug in panels:
        assert slug in tabs, (
            f"tabPanels entry '{slug}' has no INSIGHTS_TABS entry — the panel is unreachable"
        )


def test_insights_tab_param_round_trips_the_hash():
    assert 'p.set("tab"' in APP, (
        "writeHash no longer writes route.tab — sub-tab deep links would not be shareable"
    )
    assert 'p.get("tab")' in APP, (
        'parseHashRoute no longer reads "tab" — #s=insights&tab=… links would land on the default tab'
    )
    # "t" belongs to the tier filter; the sub-tab must never squat on it.
    assert 'p.set("t", filters.tier)' in APP, (
        'the tier filter no longer writes "t" — if the sub-tab took the key over, '
        "existing #…&t=alt links would break"
    )


# Honesty elements pinned to the component that owns them after the restructure —
# a reshuffle that drops a frame line, correlational badge, sample floor, confidence
# dots, or the methodology/confounder disclosure fails here by name.
HONESTY_PINS = {
    "InsightsWhatsWorkingTab": [
        "{FRAME_L1}",              # observed-reach frame: rankings, not predictions
        "reach-banner",            # window-illusion / coverage-depth banner
        "thin-note",               # cohorts too thin to rank, shown for completeness
        "correlational",           # format-patterns badge
        "below a sample floor",    # sample-floor disclosure
        "conf-dot",                # confidence dots on pattern cards
    ],
    "DriverFindings": [
        "dm.disclaimer",                   # server-rendered honesty frame
        "false-discovery-rate",            # multiple-comparisons disclosure
        "never editors, never people",     # no-people-in-the-model pledge
        "not a directive",                 # the "Try …" reframe stays an experiment
        "dm.examples_note",                # exemplar confound-check copy reaches the cards
        "dm-method",                       # methodology disclosure
        "dm-hidden",                       # suppressed-findings honesty
    ],
    "DriverCard": [
        "conf-dot", "Correlational", "What this does not control for",
        "SUGGESTION",                      # the Try-line wears the suggestion badge,
        "you decide",                      # ...conditional voice, operator decides
        "<DriverExamples",                 # every finding anchors to its real posts
    ],
    "DriverExamples": [
        "See the posts",
        "{note}",                          # the server's confound-check disclosure
        "Comparable posts",                # the OTHER side is always shown too
    ],
    "DistributionBlock": [
        "d.insight",                       # the written one-line reading
        "{d.note}",                        # outcome-of-the-algorithm framing
        "d.coverage.pct",                  # coverage honesty survives the de-charting
    ],
    "DriverScaffold": ["DRIVER_MODEL_ENABLED", "<ReadinessRows"],
    "GatesChip": ["gates unmeasured", "measuring"],   # honest chip states, never a fake count
    "InsightsGatesCard": ["<ReadinessRows", "Can I trust this data?"],
    "ReadinessRows": ["target:"],
    "InsightsIdeasTab": ["<ReformatHeadline", "<ArchiveMomentsPanel", "<PlaysBrief", "<ActNowStrip"],
    "ReformatHeadline": ["the model never writes"],
    # ---- plays: the weekly brief (the Relevance Engine slot made real) ----
    "PlaysBrief": [
        "Nothing cleared the evidence bar",   # the abstain state is a feature, never padded
        "trends\n          tracked",           # ...and it names the tracked count
        "fused recommendation",                # juxtaposed intelligence, human composes
        "audited trend→corpus matches",
    ],
    "PlayCard": [
        # Archival labeling travels into evidence rows. The boundary is DERIVED from the
        # play's own coverage_through via the rolling-window rule (lib.jsx
        # archivalCutoffIso, mirroring index_store.archival_cutoff — decided 2026-07-17),
        # never a literal and never a calendar-year slice: the year slice contradicted
        # the server's flags for prior-year-but-inside-window material.
        "archival — pre-${archivalCutoffIso(p.coverage_through)}",
        "auto-caption excerpt",                # excerpt honesty (no speaker attribution)
        "Transcript coverage through",         # the frozen-index disclosure on every card
        "audited match",                       # Founder's material carries its provenance badge
        "provisional",                         # everything Grok-derived is labeled provisional
        "already peaked",                      # a stale verdict demotes with its reason
        "Recorded, not deleted",               # aged-out plays stay on the record
        "SUGGESTION",                          # driver note keeps the suggestion treatment
        "you decide",
        "driver finding as of",                # ...and is a dated snapshot, not a live claim
    ],
    "AccountabilityBlock": [
        "aged out unacted",                    # the blunt outcome line exists
        "No completed play-weeks yet",         # explicit empty state until history exists
    ],
    "ActNowStrip": ["ACT NOW", "<MomentumBadge"],
    "MomentumBadge": ["momentum unknown"],     # verbatim momentum; unknown renders as unknown
}

# Honesty pins living in screens-main.jsx (the Overview act-now chip).
MAIN_HONESTY_PINS = {
    "ActNowOverviewChip": ["ACT NOW", "rising trend", 'tab: "ideas"'],
}

# Honesty pins for the Trends screen (screens-trends.jsx — the report-mirror
# browse surface). The staleness banner, quiet-day chip, thumb-miss receipt,
# empty state, the browse-vs-act pointer, and the renderer's refusal/provenance
# copy must all survive any restyle.
TRENDS_HONESTY_PINS = {
    "TrendsScreen": [
        "Last report:",                    # staleness banner (server-computed days_old)
        "index.pull_utc",                  # ...and it names the SERVER's pull schedule
        "last good report stays available",  # never-blank promise
        "quiet day",                       # quiet-day chip on the receipt line
        "No reports stored",               # honest empty state (with the backfill command)
        "thumbnails cached",               # per-day thumb receipt
        "missed (originals linked",        # ...and the miss side of it
        "Insights → Ideas",                # browse-vs-act: matched plays live there, not here
        "report.validation",               # OUR verdict rides the receipt line (T1)
    ],
    "TrendReportView": [
        "New schema version detected",     # v>1 renders a refusal banner,
        "refusing to guess-map",           # ...never a guessed mapping
        "Sources:",                        # provenance line survives
        "Divergence:",                     # not-landing-on-IG is a first-class signal
        "preview_note",                    # the thumbnail-expiry caveat reaches the page
    ],
    # T1 (2026-07-27): the screen's ONE affirmative trust marker is our own
    # validator's verdict, computed server-side and rendered as a label — never
    # re-derived here (same rule as the staleness banner and the Data Sync feed
    # receipts). All three states must stay named: a blank where a badge used to
    # be reads as "fine". The scope line is what stops "validated" from being
    # read as "we checked the contents".
    "TrdValidation": [
        "v.checked",                       # server verdict, not client math
        "structure validated",             # ...and the label names ITS OWN scope
        "failed validation",               # a failure is stated, with reasons
        "validation state unavailable",    # no verdict is stated too, never blank
    ],
    # The emitter's self-certifying fields (breaking[].verified, cross_platform)
    # rendered as a green VERIFIED badge and a CROSS-PLATFORM ✓ pill until T1.
    # Nothing in this system checks either one, so they render attributed.
    "TrdSourceClaim": [
        "source reports:",                 # whose claim it is, on screen
        'typeof value !== "boolean"',      # a false claim renders too — only absence is silent
    ],
    "TrdThumb": ["▶ open"],                # broken thumb degrades to a labelled link tile
    # Identity-less items collapse into ONE honest line per section (never a
    # grid of anonymous dash-cards); the line names the cause and links the
    # receipt. Items WITH identity keep their dash-degrade.
    "TrdDriftLine": [
        "couldn't be rendered",
        "format drift",
        "see receipt",
    ],
    # v2 (2026-07-23): LinkedIn is a DELIBERATELY isolated box (TGV directive —
    # never cross-linked with TikTok/IG/X) and must read that way, not just be
    # styled that way. An empty trends[] renders the heat strip alone, never a
    # fabricated story.
    "TrdLinkedIn": [
        "isolated box - professional audience",
        "No LinkedIn data today",
    ],
    # Founder Radar is raw mention data ONLY — no generated Founder-voice content, no
    # quote-matching (both unchanged rules from v1). Own-channel posts stay
    # visibly separate so third-party mention counts can't look polluted, and
    # the IG method flag (hashtag search, not keyword search) must stay named.
    "TrdFounderRadar": [
        "raw mentions only",
        "kept out of mention counts",
        "hashtag search (no public keyword search on this platform)",
    ],
}

# Honesty pins for the Data Sync screen (screens-sync.jsx — feeds & fallback,
# 2026-07-20). The feed receipts render SERVER-computed verdicts; the badge maps
# them to labels and never re-derives from the client clock. The refusal receipt,
# the never-blank store lines, and the manual-override framing (fallback, same
# gate) must all survive any restyle.
SYNC_HONESTY_PINS = {
    "FeedBadge": ["FEED_BADGE[state]"],       # label lookup only — no client verdict math
    "XFeedReceipt": [
        "sw.state",                            # verdict comes from the server receipt
        "No Drive drop accepted yet",          # pre-first-drop state is named, not blank
        "Last drop refused",                   # a refusal renders as a receipt...
        "nothing was ingested",                # ...that says the gate held (never partial)
        "XCSV_DRIVE_FOLDER_ID",                # unconfigured names the missing var
        "classifications above came from earlier drops",  # empty drop dir stays honest
    ],
    "TrendFeedReceipt": [
        "mirror.stale",                        # server verdict, same as the Trends banner
        "Last report:",                        # staleness line names the report date
        "No reports stored yet",               # honest empty state
        "pull_utc",                            # names the SERVER's pull schedule
    ],
    "TranscriptFeedReceipt": [
        "t.state",                             # server verdict
        "Corpus covered through",              # the coverage stamp IS the staleness signal
        "awaiting git catch-up",               # swept-but-uncommitted shards stay visible
        "docs/INDEX-REFRESH.md",               # unconfigured names the fallback runbook
    ],
    "SyncScreen": [
        "Manual override",                     # the fallback disclosure survives
        "same validation gate, same store",    # ...and says nothing is bypassed
        "receipt unavailable",                 # a failed status fetch is named, not blank
    ],
}

# Deck preview (screens-deck.jsx): the classification receipts (team ask 2026-07-20, third
# trial-classification round) must keep riding the performer list — reasoning on screen,
# not just outcomes. The string templates themselves are pinned in tests/web/test_deck.py.
DECK_HONESTY_PINS = {
    "DeckPerformer": [
        "x.receipt",                           # the classification receipt renders when present
        "classification receipt",              # ...and stays labelled as exactly that
    ],
    "DeckScreen": [
        "data.week_convention",                # the methodology stamp renders from the payload
        "America/New_York",                    # ...and names the zone, never a clock offset
    ],
}


def test_insights_honesty_elements_survive_the_restructure():
    for comp, pins in HONESTY_PINS.items():
        body = component_body(INSIGHTS, comp, "screens-insights.jsx")
        for pin in pins:
            assert pin in body, (
                f"honesty element {pin!r} is missing from {comp} — dropped in a reshuffle?"
            )
    for comp, pins in MAIN_HONESTY_PINS.items():
        body = component_body(SCREENS_MAIN, comp, "screens-main.jsx")
        for pin in pins:
            assert pin in body, (
                f"honesty element {pin!r} is missing from {comp} — dropped in a reshuffle?"
            )
    for comp, pins in TRENDS_HONESTY_PINS.items():
        body = component_body(TRENDS, comp, "screens-trends.jsx")
        for pin in pins:
            assert pin in body, (
                f"honesty element {pin!r} is missing from {comp} — dropped in a reshuffle?"
            )
    for comp, pins in SYNC_HONESTY_PINS.items():
        body = component_body(SYNC, comp, "screens-sync.jsx")
        for pin in pins:
            assert pin in body, (
                f"honesty element {pin!r} is missing from {comp} — dropped in a reshuffle?"
            )
    for comp, pins in DECK_HONESTY_PINS.items():
        body = component_body(DECKS, comp, "screens-deck.jsx")
        for pin in pins:
            assert pin in body, (
                f"honesty element {pin!r} is missing from {comp} — dropped in a reshuffle?"
            )
    # The frame constants themselves keep their honest copy.
    assert "rankings, not predictions or causes" in INSIGHTS

    # ---- What's working is SCOREBOARD ONLY (2026-07-22) ----
    # It used to carry a second panel of deterministic reformatting SUGGESTIONS,
    # framed "applied by you, not by a model". That panel retired so reformatting
    # has exactly one home: the Ideas tab's evidence-gated model panel. Two
    # surfaces offering reformatting — one static, one model-backed, on adjacent
    # tabs, with only the static one carrying an honesty frame — is the confusion
    # the consolidation removed. These pins stop it drifting back.
    body = component_body(INSIGHTS, "InsightsWhatsWorkingTab", "screens-insights.jsx")

    # (a) The literals, file-wide where they can be. SUGGESTION has to stay
    # body-scoped — DriverCard and PlayCard legitimately render that badge in
    # this same file — and "advisories" too, since InsightsScreen's tombstone
    # comment names the retired memo.
    for banned in ("SUGGESTION", "advisories"):
        assert banned not in body, (
            f"{banned!r} is back in InsightsWhatsWorkingTab — the static "
            "reformatting panel was retired deliberately, not flagged off"
        )
    for gone in ("buildAdvisories", "FRAME_L2", "adv-panel", "Reformatting ideas",
                 "applied by you, not by a model"):
        assert gone not in INSIGHTS, (
            f"{gone!r} is back in screens-insights.jsx — the retired advisory "
            "panel's machinery must not return with it"
        )

    # (b) The literals above only catch a VERBATIM restore. Moving the panel into
    # its own component defeats every one of them with the class names intact —
    # measured, not assumed. So allowlist what this tab may render: a new child
    # component fails here even if it shares no string with the old panel.
    rendered = set(re.findall(r"<([A-Z]\w+)", body))
    allowed = {"ReachRow", "PatternCard"}
    assert rendered <= allowed, (
        f"InsightsWhatsWorkingTab renders unexpected component(s) {rendered - allowed} "
        "— it is a scoreboard. If this is a legitimate new child, add it here "
        "deliberately; if it suggests what to make, it belongs in the Ideas tab's "
        "evidence-gated panel, not next to the reach rankings."
    )
    assert "ReachRow" in rendered, "the reach list stopped rendering ReachRow"
    # The archive lane (archive.jsx) is RETRIEVAL ONLY — it replaced Title Ideas
    # on 2026-07-16 and its honesty rests on four things that must never be
    # reshuffled away: the excerpt reads as an approximate auto-caption (not a
    # quote), attribution stops at the channel (the index has no speaker labels),
    # the frozen-index limit is stated on the lane, and abstaining is presented
    # as the designed outcome it is — with the anchors it tried shown.
    for pin in ("auto-caption excerpt", "on Founder’s channel",
                "Transcript coverage through", "No archive moments matched this topic",
                "Topic anchors tried"):
        assert pin in ARCHIVE, (
            f"archive-lane honesty marker {pin!r} is missing from archive.jsx — "
            "retrieval could read as a quote, or an abstain as a failure"
        )
    # ...and the deleted AI lane must not come back: no generated text, however
    # labeled, belongs on a surface that speaks in Founder's name.
    for banned in ("ai_generated", "AI-suggested", "ti-ai", "lane_b"):
        assert banned not in ARCHIVE_CODE, (
            f"{banned!r} is back in archive.jsx — the generative lane was deleted "
            "deliberately (never invent Founder), not flagged off"
        )
    # SPEAKER ATTRIBUTION is the other way this lane could lie. The transcript
    # index has no speaker labels and the channel carries guest interviews and
    # audience Q&A, so a hit may be someone ELSE's words in Founder's video. Every
    # claim must stop at the channel. (Curly quotes normalized: the JSX uses ’.)
    prose = ARCHIVE_CODE.replace("’", "'").lower()
    for banned in ("founder said", "founder says", "he's covered", "he covered",
                   "his words", "it was said", "he said"):
        assert banned not in prose, (
            f"{banned!r} is in archive.jsx copy — the index cannot tell us WHO spoke, "
            "so the lane must say 'on Founder's channel', never attribute the words"
        )
    # The coverage line must be the SERVER's value, not copy. It is single-sourced from
    # data/title_index/index_meta.json and a refresh moves it (docs/INDEX-REFRESH.md);
    # a hardcoded date would keep claiming 2026-03-31 after the index had moved on.
    assert "data.coverage_through" in ARCHIVE_CODE, (
        "archive.jsx no longer renders the server's data.coverage_through — a literal "
        "date here would go stale the first time the index is refreshed"
    )
    # ...and so must the archival boundary year. The server derives "archival" from the
    # index's coverage YEAR, so a literal "pre-2026" would keep printing 2026 after the
    # first refresh that lands in a new calendar year — the label contradicting the flag.
    assert "pre-2026" not in ARCHIVE_CODE, (
        "archive.jsx hardcodes 'pre-2026' — interpolate the year from coverageThrough, "
        "or the label lies once the index is refreshed past this calendar year"
    )
    assert "coverageThrough" in ARCHIVE_CODE, (
        "archive.jsx no longer threads coverageThrough to the archival label"
    )


def main() -> int:
    tests = [
        test_every_nav_route_has_a_screen_entry,
        test_every_nav_route_has_an_icon,
        test_nav_routes_render_distinct_screens,
        test_nav_screen_components_are_defined_imported_and_window_wired,
        test_insights_subtabs_cover_the_agreed_sections,
        test_second_chances_promoted_to_top_level_with_graceful_deep_link,
        test_readiness_demoted_to_chip_with_graceful_deep_link,
        test_every_insights_subtab_has_a_distinct_defined_panel,
        test_insights_tab_param_round_trips_the_hash,
        test_insights_honesty_elements_survive_the_restructure,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  PASS: {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {fn.__name__}: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 52)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
