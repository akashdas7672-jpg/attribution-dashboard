"""Static pins for the Second Chances UI (house pattern: parse the JSX —
no JS runtime in the suite; see tests/web/test_nav_routes.py).

Pins (operator session 2026-08-09):
  1. STALE-WHILE-REVALIDATE — the vanishing-cards fix. The weekly fetch
     effect must never null the previous payload while refetching: doing so
     flipped chainActive false for the refetch duration (seconds on
     production), flashed the full unfiltered card list, then collapsed it
     when the payload landed. Diagnosed on replayed production payloads.
  2. ONE LAYOUT — no per-count layout split, no chance scroller: a single
     wrapping grid at every chance count.
  3. NO AUTOPLAY anywhere; every embed sits behind the click-to-load
     facade; a single-active-player store coordinates so starting one
     stops the other (unmount — the only pause every platform honors).
  4. CARD GRID (session 2026-08-09, round 3) — the moment list is a 3-up
     grid (2-up under 1100px, 1-up under 700px), cards are vertical
     (player above tiles), tiles wrap 2-per-row inside the card.
  5. HONEST FACADE — a facade without a thumbnail must render the
     no-preview state (platform icon + open-post link), never a blank
     rectangle; the permalink is threaded from the playback lane pick.
  6. HIT COUNTS FILTER — the hero-bar hit counts click-to-filter, and the
     filtered-empty state keeps a visible clear button.
  7. TRUE ASPECT (round 4; prod FB-reel evidence) — vertical assets render
     in a real 9:16 box (height-capped, width derived, centered), never
     stretched to card width; landscape (YouTube, or a detected landscape
     asset) fills the card width at 16:9. The no-preview label keeps the
     readable full-width band.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

JSX = (ROOT / "web" / "ui-next" / "screens-second-chances.jsx").read_text(encoding="utf-8")
CSS = (ROOT / "web" / "ui-next" / "styles.css").read_text(encoding="utf-8")


def test_weekly_refetch_keeps_the_previous_payload():
    m = re.search(r"useEffect\(\(\) => \{.*?fetchSCWeekly.*?\}, \[platform\]\);", JSX, re.S)
    assert m, "the weekly fetch effect moved — re-pin it"
    assert "setWk(null)" not in m.group(0), (
        "the weekly refetch nulls the previous payload again — with a chain "
        "filter active this flashes the FULL card list for the refetch "
        "duration and then collapses it (the vanishing-cards bug)"
    )


def test_one_grid_layout_no_scroll_split():
    assert "sc-mrow-scroll" not in JSX and "sc-mrow-scroll" not in CSS, (
        "the per-count layout split is back — one layout at every chance count"
    )
    assert "sc-rail-count" not in JSX, "the scroll affordance is back — the grid shows all chances"
    m = re.search(r"\.sc-tile-rail \{[^}]*\}", CSS, re.S)
    assert m and "grid" in m.group(0), "the tile rail is no longer a grid"


def test_no_autoplay_and_single_active_facade():
    for banned in ("autoplay=1", "autoplay=true", "autoPlay"):
        assert banned not in JSX, f"{banned!r} is back — players must load paused"
    assert "ACTIVE_PLAYER" in JSX and "useActivePlayer" in JSX, (
        "the single-active-player store is gone — two players could play at once"
    )
    assert "sc-play-facade" in JSX, (
        "the click-to-load facade is gone — embeds would load live again"
    )


def test_card_grid_three_up_with_breakpoints():
    m = re.search(r"\.sc-grid \{[^}]*\}", CSS, re.S)
    assert m and "repeat(3, minmax(0, 1fr))" in m.group(0), (
        "the moment list is no longer a 3-up grid"
    )
    assert re.search(r"@media \(max-width: 1100px\) \{ \.sc-grid \{ "
                     r"grid-template-columns: repeat\(2, minmax\(0, 1fr\)\);", CSS), (
        "the 2-up breakpoint (~1100px) is gone"
    )
    assert re.search(r"@media \(max-width: 700px\)\s+\{ \.sc-grid \{ "
                     r"grid-template-columns: 1fr;", CSS), (
        "the 1-up mobile breakpoint is gone"
    )
    m = re.search(r"\.sc-mrow \{[^}]*\}", CSS, re.S)
    assert m and "flex-direction: column" in m.group(0), (
        "cards are no longer vertical (player above tiles) — the dead "
        "player-left/tiles-right layout is back"
    )
    # The pre-redesign 6px progress-bar rule shared .sc-bar's name with the
    # hero bars and CLIPPED them (height:6px + overflow:hidden) once the flex
    # wrapped — the hit-count buttons vanished at 2-up/1-up widths.
    assert not re.search(r"\.sc-bar \{ height: 6px", CSS), (
        "the stale 6px .sc-bar rule is back — it clips the hero bars (and "
        "the hit-count buttons) at wrapped widths"
    )
    assert "sc-bar-fill" not in CSS, (
        "the dead .sc-bar-fill progress rule is back — its .sc-bar companion "
        "is the one that clipped the hero bars"
    )
    m = re.search(r"\.sc-tile-rail \{[^}]*\}", CSS, re.S)
    assert m and "repeat(2, minmax(0, 1fr))" in m.group(0), (
        "tiles no longer wrap 2-per-row inside the card"
    )


def test_facade_never_blank_and_permalink_threaded():
    # Both facades (embed + video) must carry the no-preview else-branch:
    # thumb ? <img…> : <… sc-play-noprev …>  — where `thumb` is the vetted
    # value (nulled by onError AND by i.ytimg's 120x90 deleted-video
    # placeholder), so every dead-thumbnail path lands in the honest state.
    assert JSX.count("sc-play-noprev") >= 2, (
        "the no-preview facade state is gone — a post without a thumbnail "
        "renders a blank rectangle again"
    )
    # ONE shared facade helper carries the fallback; BOTH player kinds (embed
    # and video) must route through it — a branch with its own facade could
    # drop the fallback and this pin would still pass on substring counts.
    assert re.search(
        r'if \(thumb\) \{', JSX) and re.search(
        r'<span className="sc-play-frame sc-play-noprev">', JSX), (
        "the facade no longer falls back to the no-preview state when the "
        "thumbnail is missing or dead"
    )
    assert len(re.findall(r"if \(!isActive\) return facade\(\);", JSX)) >= 2, (
        "a player kind stopped routing through the shared facade() — its "
        "no-thumbnail path can render a blank rectangle again"
    )
    # The open-post link and the load button must be SIBLINGS in the
    # no-preview state — an <a> nested in a <button> is invalid HTML and
    # unreliable for keyboard/AT users.
    noprev = re.search(r'<span className="sc-play-frame sc-play-noprev">.*?</span>,', JSX, re.S)
    assert noprev and "<button" in noprev.group(0) and "sc-play-facade" not in noprev.group(0), (
        "the no-preview state lost its sibling load button (or crawled back "
        "inside the facade button)"
    )
    assert "thumbDead" in JSX and "naturalWidth === 120" in JSX, (
        "dead-thumbnail vetting is gone — a 404ing URL or i.ytimg's 120x90 "
        "deleted-video placeholder would render as a fake preview again"
    )
    assert "permalink: leg.permalink || null" in JSX, (
        "the playback-lane pick no longer carries the permalink — the "
        "no-preview state loses its open-post link"
    )
    assert re.search(r"function CardPlayer\(\{[^}]*permalink", JSX), (
        "CardPlayer no longer receives the permalink"
    )


def test_hit_counts_click_to_filter_with_visible_clear():
    assert JSX.count('setOutcomeF("hit")') >= 2, (
        "the hero-bar hit counts no longer click-to-filter (all-time + "
        "this-week must both wire outcome=hit)"
    )
    assert "sc-bar-clickable" in JSX and "sc-bar-clickable" in CSS, (
        "the hit counts lost their clickable affordance"
    )
    m = re.search(r'className="sc-clear-link"\s*onClick=\{\(\) => \{([^}]*)\}', JSX)
    assert m and all(x in m.group(1) for x in
                     ("setPosF(null)", "setWeekF(null)", "setOutcomeF(null)")), (
        "the filtered-empty state lost its visible clear button, or the "
        "button no longer clears ALL chance filters — a hero-bar hit click "
        "with zero hits would strand the user (the chip row that clears "
        "filters lives inside the collapsed History section)"
    )
    # The outcome filter standing alone is the all-time bar's claim — it must
    # read rows_all (unwindowed), or a hit older than the 8-week window is
    # unfindable from the very button that counted it.
    assert re.search(r"outcomeF != null && posF == null && weekF == null\)\s*"
                     r"\? \(\(wk && wk\.rows_all\) \|\| \[\]\)", JSX), (
        "the lone outcome filter no longer reads rows_all — the all-time hit "
        "button filters against the 8-week window and can come up empty for "
        "a real, counted hit"
    )


def test_vertical_box_keeps_true_aspect():
    m = re.search(r"\.sc-play-frame \{.*?object-fit: contain; \}", CSS, re.S)
    assert m, "the player frame rule moved — re-pin it"
    frame = m.group(0)
    assert "aspect-ratio: 9/16" in frame and "min(100%, calc(340px * 9 / 16))" in frame \
        and "margin: 0 auto" in frame, (
        "vertical assets no longer get a true 9:16 box (height-capped, width-"
        "derived, centered) — a width-stretched box at the height cap crops "
        "the video to a horizontal band (prod FB-reel evidence, 2026-08-10)"
    )
    assert re.search(r"\.sc-play-yt \.sc-play-frame, \.sc-play-land \.sc-play-frame \{\s*"
                     r"aspect-ratio: 16/9; width: 100%", CSS), (
        "landscape assets (YouTube / detected-landscape) no longer fill the "
        "card width at 16:9"
    )
    assert re.search(r"\.sc-play-frame\.sc-play-noprev \{ aspect-ratio: auto; width: 100%", CSS), (
        "the no-preview label lost its full-width band — it is a label, not "
        "media, and must stay readable"
    )
    # The derived width must live on the FACADE itself (fit-content against
    # the img's cyclic percentage resolves to the full column — the play-tint
    # band then overhangs the still; measured in review).
    assert re.search(r"\.sc-play-facade \{[^}]*width: min\(100%, calc\(340px \* 9 / 16\)\)",
                     CSS, re.S) \
        and re.search(r"\.sc-play-facade \.sc-play-frame \{ object-fit: cover; width: 100%; \}",
                      CSS) \
        and re.search(r"\.sc-play-yt \.sc-play-facade, \.sc-play-land \.sc-play-facade "
                      r"\{ width: 100%; \}", CSS), (
        "the facade no longer carries the derived vertical width (or landscape "
        "lost full width) — the play overlay band would overhang the still"
    )
    assert "naturalWidth > e.target.naturalHeight" in JSX and "sc-play-land" in JSX \
        and "setLandscape(ev.target.videoWidth > ev.target.videoHeight)" in JSX, (
        "asset-over-platform landscape detection is gone — a landscape asset "
        "on a reels channel would render in a 9:16 box"
    )


def main() -> int:
    tests = [test_weekly_refetch_keeps_the_previous_payload,
             test_one_grid_layout_no_scroll_split,
             test_no_autoplay_and_single_active_facade,
             test_card_grid_three_up_with_breakpoints,
             test_facade_never_blank_and_permalink_threaded,
             test_hit_counts_click_to_filter_with_visible_clear,
             test_vertical_box_keeps_true_aspect]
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
