/* ============================================================
   screens-second-chances.jsx — Second chances, a top-level section
   (#s=secondChances).

   Extracted VERBATIM from screens-insights.jsx on 2026-08-05 when the
   surface was promoted from an Insights sub-tab to its own nav section —
   the components below are the ones PR #57 verified, moved, not rewritten.
   Legacy #s=insights&tab=second-chances links redirect here (see
   InsightsScreen). The surface ignores the global filter/date state by
   design: its window is fixed server-side (90d/14d) and the shell's top
   bar hides on this screen (app.jsx TopBar).
   ============================================================ */
const { useState, useEffect, useRef, useLayoutEffect } = React;

/* ================= Second chances — ONE list of moments =================
   An editor, brand director or manager opens this to see what underperformed,
   WATCHES THE VIDEO to decide whether it is worth re-cutting, then drafts a
   ticket. Numbers frame the judgment; the video makes it — both on the same
   card, visible together (operator direction 2026-07-30).

   Structure: ONE list. Every card is a moment. Most moments have one channel
   lane; some have two or three because a human confirmed the pair in the
   Moment Pairing queue — multi-lane is a PROPERTY of a card, not a section.
   Two controls above the list, composing: PLATFORM (a FILTER — deliberately
   reversing the prior slice's reorder behaviour) and SORT. TikTok ships
   (operator decision 2026-07-30; the 26% view-divergence caveat lives in the
   info affordance, verbatim).

   Non-decay without a band: cards for confirmed moments come from the
   full-spine moment_band data, so they exist regardless of the 90-day window.
   Under the default sort (furthest from target) a confirmed moment sits
   exactly where its lane standing puts it — placement tracks the decision
   metric, not age — and "Most chances used" is the dedicated
   confirmed-moments-first view, one click away.

   Honesty (unchanged, enforced here and pinned by tests):
     - "not posted" appears NOWHERE. Absent lanes on grouped cards are
       "not confirmed" (matcher could have proposed; no human confirmed) or
       "can't check" (LinkedIn — unkeyable, 0/256).
     - No implied success rate in card copy; the measured record (0.28×, 13%,
       1 of 63) lives verbatim in the info affordance.
     - No editor attribution. NULL-honest throughout.
     - Single-lane single-chance cards are the overwhelming majority and read
       as normal cards, not as gaps. */

function InsightsSecondChancesTab({ T }) {
  const [data, setData] = useState(null);
  const [err, setErr] = useState(null);
  const [platform, setPlatform] = useState("all");   // FILTER
  const [qRaw, setQRaw] = useState("");              // search box (debounced)
  const [query, setQuery] = useState("");
  // Bumped on every control change; part of the player key, so every mounted
  // iframe/video UNMOUNTS on filter/sort/search change — a playing video (and
  // its audio) must not survive a list re-render (operator item 9).
  const [gen, setGen] = useState(0);
  useEffect(() => {
    const t = setTimeout(() => setQuery(qRaw.trim().toLowerCase()), 250);
    return () => clearTimeout(t);
  }, [qRaw]);
  // Default sort is MOST CHANCES USED, not furthest-from-target — measured on
  // the live snapshot: under furthest-from-target, 0 of the 77 confirmed
  // moments land in the first 60 cards (first at position 70, median 962) —
  // the exact recency-independent burial this one-list design must not
  // recreate. Chances-first leads with every confirmed moment (secondary:
  // furthest from target), and the shortfall sort is one click away.
  const [sortKey, setSortKey] = useState("chances");
  const [limit, setLimit] = useState(60);
  // ---- weekly chance summary + chain filters (docs/sc-views-recon-2026-08-07:
  // week = retry's published_at, ET Sun-Sat; positions from confirmed chains;
  // four outcomes, never collapsed). Platform follows the channel chips
  // (server param); position / week / outcome filter client-side over the
  // SAME rows the strip is summed from — one grain, no second computation.
  const [wk, setWk] = useState(null);
  const [wkErr, setWkErr] = useState(null);
  const [posF, setPosF] = useState(null);      // 2..5 (5 = 5th+), null = all
  const [weekF, setWeekF] = useState(null);    // week_start ISO, null = all
  const [outcomeF, setOutcomeF] = useState(null); // hit|miss|no_target|unreported
  useEffect(() => {
    let alive = true;
    // STALE-WHILE-REVALIDATE — the vanishing-cards root cause (diagnosed on
    // replayed production payloads): nulling wk here made chainActive flip
    // false for the refetch duration (seconds on production), flashing the
    // FULL unfiltered card list and then collapsing it when the payload
    // landed. The previous payload stays live until the new one arrives;
    // filters never blink. Pinned in tests/web/test_sc_ui_pins.py.
    setWkErr(null);
    T.fetchSCWeekly(platform === "all" ? {} : { platform })
      .then((d) => { if (alive) setWk(d); })
      .catch((e) => { if (alive) setWkErr(e.message); });
    return () => { alive = false; };
  }, [platform]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    let alive = true;
    setData(null); setErr(null);
    T.fetchSecondChances({})
      .then((d) => { if (alive) setData(d); })
      .catch((e) => { if (alive) setErr(e.message); });
    return () => { alive = false; };
  }, []);

  useEffect(() => { setLimit(60); setGen((g) => g + 1); }, [platform, sortKey, query, posF, weekF, outcomeF]);

  if (err) return <div className="sc-note err">Couldn't load second chances: {err}</div>;
  if (!data) return <div className="sc-note">Loading second chances…</div>;

  const tot = data.totals || {};
  const rows = data.rows || [];
  const chanName = (c) => (T.PLATFORMS[c] || {}).name || c;

  /* ONE list: confirmed moments (full-spine, non-decaying) + every ungrouped
     row as a single-lane moment. Deploy-gap degrade: with no moment_band from
     the server, every row renders as a single card — grouped rows fall back
     to ungrouped rather than vanishing. */
  const band = data.moment_band || [];
  const bandIds = new Set(band.map((m) => m.moment_id));
  const cards = band.concat(
    rows.filter((r) => !r.moment_id || !bandIds.has(r.moment_id))
        .map(singleAsMoment));

  const withLane = (c) => cards.filter((m) => !!laneOf(m, c));
  const matches = (m) => !query || (m.title || "").toLowerCase().includes(query);
  // Chain filters: a moment matches when >= 1 of its chance rows passes ALL
  // active filters. Singles carry no chance rows, so any active chain filter
  // excludes them — a chain filter is a statement about chances.
  // Filters go inert (not destructive) while the weekly payload is absent —
  // a failed or in-flight fetch must never blank the card list (review #9).
  const chainActive = wk != null
    && (posF != null || weekF != null || outcomeF != null);
  const wkRows = (wk && wk.rows) || [];
  const chainSource = (outcomeF != null && posF == null && weekF == null)
    ? ((wk && wk.rows_all) || [])
    : wkRows;
  const passing = chainSource.filter((r) =>
    (posF == null || r.position === posF)
    && (weekF == null || r.week_start === weekF)
    && (outcomeF == null || r.outcome === outcomeF));
  const chainIds = new Set(passing.map((r) => r.moment_id));
  // post_id -> served row (sentence, origin, outcome) for the tile rail —
  // rows_all is unwindowed and unfiltered, so old chances keep their stat.
  const wkByPost = {};
  ((wk && wk.rows_all) || []).forEach((r) => { wkByPost[r.post_id] = r; });
  const shown = (platform === "all" ? [...cards] : withLane(platform))
    .filter(matches)
    .filter((m) => !chainActive || chainIds.has(m.moment_id))
    .sort((a, b) => cardCompare(a, b, sortKey, platform));

  return (
    <>
      <div className="section-head" style={{ marginTop: 10, marginBottom: 6 }}>
        <div className="section-title">Came in under target</div>
        <div className="sc-headctl">
          <input className="sc-search" type="search" value={qRaw}
            placeholder="Search titles…" aria-label="Search titles and captions"
            onChange={(e) => setQRaw(e.target.value)} />
          <label className="sc-sort">
            Sort
            <select value={sortKey} onChange={(e) => setSortKey(e.target.value)}>
              <option value="chances">Most chances used</option>
              <option value="worst">Furthest from target</option>
              <option value="closest">Closest to target</option>
              <option value="recent">Most recent</option>
            </select>
          </label>
        </div>
      </div>

      <ChannelCountBar cards={cards} channels={data.channels || []}
        withLane={withLane} platform={platform} setPlatform={setPlatform} T={T} />

      <AllTimeBar wk={wk}
        onViewAll={() => { setPosF(null); setWeekF(null); setOutcomeF(null); setPlatform("all"); setQRaw(""); }}
        onHits={() => { setPosF(null); setWeekF(null); setOutcomeF("hit");
          setPlatform("all"); setQRaw(""); }} />
      <ThisWeekBar wk={wk} scopeName={platform === "all" ? null : chanName(platform)}
        onViewWeek={() => { if (wk && wk.weeks && wk.weeks[0]) setWeekF(wk.weeks[0].week_start); }}
        onHits={() => { setPosF(null); setOutcomeF("hit"); setQRaw("");
          if (wk && wk.weeks && wk.weeks[0]) setWeekF(wk.weeks[0].week_start); }} />
      <HistoryBar>
        <WeeklyChanceSummary wk={wk} wkErr={wkErr} T={T}
          posF={posF} setPosF={setPosF} weekF={weekF} setWeekF={setWeekF}
          outcomeF={outcomeF} setOutcomeF={setOutcomeF} />
      </HistoryBar>

      {(data.moment_band_off_list || 0) > 0 && (
        <div className="sc-offlist-note">
          {fmtFull(data.moment_band_off_list)} confirmed
          moment{data.moment_band_off_list === 1 ? " lives" : "s live"} entirely on
          channels this list doesn't cover and can't be shown.
        </div>
      )}

      <SectionInfo data={data} T={T} />

      <div className="sc-cov-plain">
        Showing <b>{fmtFull(tot.under_target || 0)}</b> post{(tot.under_target || 0) === 1 ? "" : "s"} that
        came in under target.
        <span className="sc-cov-plain-hint"> Full cohort math in the ⓘ above.</span>
      </div>

      {shown.length === 0 ? (
        <div className="sc-clear">
          {/* Review-caught P1: with a search active, the emptiness is the
              QUERY's, and "the work cleared its targets" would be a false
              claim (2,012 under-target posts exist behind a miss). Only the
              truly-empty cohort may say that. */}
          {chainActive
            ? <>No moments match the active chance filters.{" "}
                {/* the hero-bar hit counts apply these filters from the top
                   level, where the chip row (inside History) may be collapsed
                   — the way back must be visible right here */}
                <button className="sc-clear-link"
                  onClick={() => { setPosF(null); setWeekF(null); setOutcomeF(null); }}>
                  Clear chance filters</button></>
            : query
            ? `No moments match “${qRaw.trim()}”${platform !== "all" ? ` with a ${chanName(platform)} lane` : ""}. Clear the search to see the list.`
            : platform === "all"
              ? "Nothing came in under target in this window — the work cleared its targets."
              : `No moments with a ${chanName(platform)} lane right now.`}
          {!query && !chainActive && (
            <div className="sc-clear-sub">
              {fmtFull(tot.considered || 0)} posts were considered. This is an
              empty result, not a failed one.
            </div>
          )}
        </div>
      ) : (
        <>
          <div className="sc-grid">
            {shown.slice(0, limit).map((m) => (
              <UnifiedMomentCard key={m.moment_id} m={m} platform={platform}
                gen={gen} enabled={new Set(data.channels || [])} T={T}
                wkByPost={wkByPost} />
            ))}
          </div>
          {shown.length > limit && (
            <button className="sc-more" onClick={() => setLimit((n) => n + 60)}>
              Show more — {fmtFull(shown.length - limit)} still hidden
            </button>
          )}
          <div className="sc-foot">
            Showing {fmtFull(Math.min(limit, shown.length))} of {fmtFull(shown.length)} moment{shown.length === 1 ? "" : "s"}
            {platform !== "all" && ` with a ${chanName(platform)} lane`}
            {query && ` matching “${qRaw.trim()}”`}.
          </div>
        </>
      )}
    </>
  );
}

/* A single ungrouped row, shaped as a one-lane one-chance moment so every card
   renders through the same component. Reads as a NORMAL card by design. */
function singleAsMoment(r) {
  return {
    moment_id: "single:" + r.post_id,
    single: true,
    // The Sprout caption — searchable; NOT rendered as a headline on singles
    // (their card design is unchanged; the title line renders only on moments).
    title: r.title || null,
    search_only_title: true,
    provenance: [],
    // Normally 1. In the deploy-gap fallback (an older API that stamps
    // moment_* on rows but sends no moment_band) a grouped row falls through
    // here — carry its real chance count rather than fabricating "1 chance".
    chances_used: r.moment_size_shown || 1,
    members_unresolved: 0,
    last_published: r.published_at,
    worst_pct_of_target: r.pct_of_target,
    channels_under_target: [r.channel],
    absent_channels: [],
    event: r.parent_event && r.parent_event_kind === "event"
      ? { name: r.parent_event, date: r.event_date, url: r.event_url }
      : null,
    // The old single-card carried an EXHAUSTIVE event-state machine (withheld /
    // ambiguous / month-bucket / none) plus the registry footage link — the
    // route from "this underperformed" to the raw material you would re-cut.
    // Carried whole into the unified card; dropping them would be a silent
    // blank where information existed.
    trial: !!r.trial,
    single_meta: {
      kind: r.parent_event_kind,
      withheld: !!r.event_withheld,
      ambiguous: !!r.event_ambiguous,
      label: r.parent_event,
      footage: r.footage_link,
    },
    channels: [{
      channel: r.channel, target: r.target,
      legs: [{ stat_sentence: r.stat_sentence,
        post_id: r.post_id, chance: r.chance || 1, published_at: r.published_at,
        post_format: r.post_format,
        views: r.views, pct_of_target: r.pct_of_target, status: "under",
        trial: !!r.trial, trial_bar: r.trial ? r.target : null,
        too_new: false, out_of_window: false, off_list: false,
        ratio_to_prior: null, permalink: r.permalink,
      }],
    }],
  };
}

function laneOf(m, c) { return (m.channels || []).find((x) => x.channel === c); }
function lanePct(m, c) {
  const l = laneOf(m, c);
  if (!l || !l.legs.length) return null;
  return l.legs[l.legs.length - 1].pct_of_target;
}
function cmpDesc(a, b) { return a < b ? 1 : a > b ? -1 : 0; }

/* One comparator for the one list. The two controls COMPOSE: with a platform
   filtered, "furthest from target" is judged on THAT platform's lane (its
   latest chance — the lane's current standing); with All, on the card's worst
   enabled lane. null keys (no views figure) sort after real figures —
   NULL-honest, never treated as 0. Fixed id tiebreak keeps every order
   deterministic (equal keys return 0 so it is actually reachable). */
function cardCompare(a, b, key, platform) {
  const pctKey = (m) => (platform === "all"
    ? (m.worst_pct_of_target ?? Infinity)
    : (lanePct(m, platform) ?? Infinity));
  let d = 0;
  if (key === "chances") {
    // Chances desc, then furthest-from-target: confirmed moments lead, and
    // within a tie (all 1-chance singles) the worst shortfall surfaces first.
    d = b.chances_used - a.chances_used;
    if (!d) d = pctKey(a) - pctKey(b);
  } else if (key === "recent") {
    d = cmpDesc(a.last_published, b.last_published);
  } else if (key === "closest") {
    // Nearest its bar first — distance |100 - pct| ascending, so a 99.8% post
    // leads and the two fully-cleared moments (444%, 113% — live-caught: raw
    // descending pct put them FIRST) fall to their true distance. Cards with
    // no pct (null -> Infinity in pctKey) go last, same as every sort.
    const dist = (m) => { const k = pctKey(m); return k === Infinity ? Infinity : Math.abs(100 - k); };
    d = dist(a) - dist(b);
  } else {
    d = pctKey(a) - pctKey(b);
  }
  if (Number.isNaN(d)) d = 0;   // Infinity - Infinity
  return d || cmpDesc(b.moment_id, a.moment_id);
}

/* ---- the section info affordance: every section-level caveat, verbatim ---- */
function SectionInfo({ data, T }) {
  return (
    <details className="sc-info">
      <summary>ⓘ About this list — grouping, the measured record, TikTok views, cohort</summary>
      {(() => {
        const tt = data.totals || {};
        return (
          <div className="sc-info-cohort">
            {/* the ambient cohort line, relocated here whole (polish fix 2) —
                every number the old line carried, none deleted */}
            <b>{fmtFull(tt.under_target || 0)}</b> posts under target
            {" · "}from <b>{fmtFull(tt.considered || 0)}</b> considered
            {" · "}<b>{fmtFull(tt.too_new || 0)}</b> too new
            {" · "}<b>{fmtFull(tt.no_views || 0)}</b> no views figure
            {(tt.zero_view_excluded || 0) > 0 && (
              <> · <b>{fmtFull(tt.zero_view_excluded)}</b> zero-view excluded
                (removed or figure suspect)</>
            )}
          </div>
        );
      })()}
      <div className="sc-info-body">
        <p><b>One card per post, not per video.</b> {data.grouping_note}</p>
        <p><b>The measured record.</b> On the 63 measured confirmed re-posts, the
          median retry did 0.28× the original, 13% improved on it, and 1 of 63
          crossed its target. A second chance is an option, not a promise.
          {" "}{data.nudge_note}</p>
        <p><b>TikTok views carry an unresolved caveat.</b> A possible 26%
          divergence between our TikTok view figures and TikTok's public page
          (5.07M ours vs 6.4M public) has not been resolved by a Sprout
          digit-match. TikTok ships by operator decision with that caveat
          stated here.</p>
        {(data.zero_view_excluded || []).length > 0 && (
          <p><b>Zero-view posts are excluded, not ranked.</b> {data.zero_view_note}
            {" "}Currently: {(data.zero_view_excluded || []).map((z) => {
              const nm = (T.PLATFORMS[z.channel] || {}).name || z.channel;
              const st = { removed: "removed", unavailable: "unavailable",
                live: "live — figure suspect", unknown: "can't check" }[z.liveness] || z.liveness;
              const href = safeHref(z.permalink);
              return (
                <span key={z.post_id} className="sc-zero-item">
                  {href
                    ? <a href={href} target="_blank" rel="noopener noreferrer">
                        {nm} {fmtDate(Date.parse(z.published_at))}
                      </a>
                    : `${nm} ${fmtDate(Date.parse(z.published_at))}`}
                  {" (" + st + ")"}
                </span>
              );
            })}
          </p>
        )}
        <p><b>Trial reels are judged on their own bar.</b> Instagram posts the
          team's cadence-surplus definition classifies as trials — burst-day
          reels beyond that day's curated ticketed slots (the audited Weekly
          Deck definition; W27 reproduced within one, the delta being a
          since-bridged ticket) — carry a "trial" chip and are judged against
          a 100,000-view trial bar instead of the 1M main-feed target
          (operator decision 2026-07-31). Trials that clear 100K leave this
          list and count as cleared.</p>
        <p><b>Cohort.</b> Main-handle video posts from the trailing 90 days,
          excluding the last 14 (too new to judge); views come from Sprout via
          the same read every other Pulse surface uses. A post with no views
          figure is excluded and counted, never shown as zero.</p>
        <div className="sc-cov-rows">
          {(data.channels || []).map((c) => {
            const k = (data.coverage || {})[c] || {};
            const nm = (T.PLATFORMS[c] || {}).name || c;
            return (
              <div key={c} className="sc-cov-row">
                <span className="sc-cov-ch">{nm}</span>
                <span>
                  {/* Two bars, both named, when trials exist (review-caught:
                      the row named one bar while counting two). */}
                  {(k.trials_classified || 0) > 0
                    ? `main bar ${fmtFull((data.targets || {})[c])} · trial bar ${fmtFull(data.trial_target)}`
                    : `target ${fmtFull((data.targets || {})[c])} views`}
                </span>
                <span>
                  {fmtFull(k.under_target)} of {fmtFull(k.considered)} under
                  {(k.trials_classified || 0) > 0 &&
                    ` (${fmtFull(k.trials_classified - (k.trials_cleared || 0))} on the trial bar)`}
                </span>
                <span className="sc-cov-dim">
                  {fmtFull(k.too_new)} too new · {fmtFull(k.no_views)} no figure
                  {(k.zero_view_excluded || 0) > 0 &&
                    ` · ${fmtFull(k.zero_view_excluded)} zero-view excluded`}
                  {" · "}{fmtFull(k.at_or_over)} cleared it
                  {(k.trials_cleared || 0) > 0 &&
                    ` (${fmtFull(k.trials_cleared)} the trial bar)`}
                </span>
              </div>
            );
          })}
        </div>
      </div>
    </details>
  );
}

/* Origin badge copy — single-point-changeable (wording pending a stakeholder
   nod). Rendered ONLY when the payload carries an origin — never a fabricated
   default while the provenance columns are unpopulated. */
const ORIGIN_BADGE_FIELD = "via Pulse";
const ORIGIN_BADGE_DETECTED = "detected";

/* ---- the three bars (locked v3 mockup): all-time context, this week with
   the floor caveat inline, and history as a collapsed demotion of the #61
   weekly table (unchanged inside). All three read the SAME payload the
   weekly endpoint serves — parity is by construction, and asserted in
   tests/web/test_sc_weekly.py. ---- */
function AllTimeBar({ wk, onViewAll, onHits }) {
  if (!wk || !wk.alltime) return null;
  const a = wk.alltime;
  return (
    <div className="sc-bar sc-bar-alltime">
      <span className="sc-bar-main">
        <span className="sc-bar-stat"><b>{fmtFull(a.chances)}</b>
          <span className="sc-bar-lbl">chance{a.chances === 1 ? "" : "s"} taken</span></span>
        <span className="sc-bar-stat"><b>{fmtFull(a.live)}</b>
          <span className="sc-bar-lbl">live</span></span>
        <button className="sc-bar-stat sc-bar-clickable" onClick={onHits}
          title="Show only moments with a North-Star hit">
          <b>{fmtFull(a.hits)}</b>
          <span className="sc-bar-lbl">hit North Star</span></button>
      </span>
      <button className="sc-bar-act" onClick={onViewAll}
        title="Clear every filter and show the whole list">View all</button>
    </div>
  );
}

function ThisWeekBar({ wk, onViewWeek, scopeName, onHits }) {
  if (!wk || !wk.weeks || !wk.weeks.length) return null;
  const w = wk.weeks[0];
  const t = w.totals || {};
  const pend = wk.pending_pairs;
  return (
    <div className="sc-bar sc-bar-week">
      <span className="sc-bar-main">
        {/* the scope is NAMED under a platform chip — an unqualified
            universal claim over a filtered slice would sit one line under
            the (correctly unfiltered) all-time bar (review #8). */}
        <span className="sc-bar-stat"><b>{fmtFull(t.total || 0)}</b>
          <span className="sc-bar-lbl">{scopeName ? `${scopeName} ` : ""}chance{(t.total || 0) === 1 ? "" : "s"} so far this week</span></span>
        <button className="sc-bar-stat sc-bar-clickable" onClick={onHits}
          title="Show only moments with a North-Star hit this week">
          <b>{fmtFull(t.hit || 0)}</b>
          <span className="sc-bar-lbl">hit North Star</span></button>
        {pend != null && pend > 0 && (
          <span className="sc-bar-caveat">rises as the {fmtFull(pend)} pending
            pair{pend === 1 ? "" : "s"} confirm</span>
        )}
      </span>
      <button className="sc-bar-act" onClick={onViewWeek}
        title="Show only moments with a chance this week">View week</button>
    </div>
  );
}

function HistoryBar({ children }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="sc-bar-history">
      <button className="sc-bar sc-bar-toggle" aria-expanded={open}
        onClick={() => setOpen((o) => !o)}>
        <span className="sc-bar-main">History — chances by week</span>
        <span className="sc-bar-chev">{open ? "▾" : "▸"}</span>
      </button>
      {open && children}
    </div>
  );
}

/* ---- weekly chance summary: week x chain position over CONFIRMED chains.
   The strip and the card filters read the SAME rows (one grain — a second
   computation could disagree with its own table). Definitions locked by
   docs/sc-views-recon-2026-08-07; four outcomes never collapsed; the floor
   caveat renders with the LIVE pending count from the payload. ---- */
const POS_LABELS = { 2: "2nd", 3: "3rd", 4: "4th", 5: "5th+" };
const OUTCOME_LABELS = [["hit", "hit"], ["miss", "miss"],
  ["no_target", "no target"], ["unreported", "unreported"]];

function fmtWeek(ws) {
  const opts = { month: "short", day: "numeric" };
  const a = new Date(ws + "T12:00:00");
  const b = new Date(a.getTime() + 6 * 24 * 3600 * 1000);
  return `${a.toLocaleDateString("en-US", opts)}–${b.toLocaleDateString("en-US", opts)}`;
}

function WeeklyChanceSummary({ wk, wkErr, T, posF, setPosF, weekF, setWeekF,
                               outcomeF, setOutcomeF }) {
  if (wkErr && !wk) return <div className="sc-note err">Couldn't load the weekly summary: {wkErr}</div>;
  if (!wk) return <div className="sc-note">Loading weekly summary…</div>;
  {/* a failed REFETCH keeps stale data live (the vanishing-cards fix) — the
      table and the filter controls stay usable, and the staleness is SAID */}
  const weeks = wk.weeks || [];
  const rows = wk.rows || [];
  const hitsShown = weeks.reduce((n, w) => n + ((w.totals || {}).hit || 0), 0);
  const unfiltered = !wk.rows_filtered;
  // facet counts: each control counts rows passing the OTHER active filters
  const countOutcome = (oc) => rows.filter((r) => r.outcome === oc
    && (posF == null || r.position === posF)
    && (weekF == null || r.week_start === weekF)).length;
  const countPos = (p) => rows.filter((r) => r.position === p
    && (weekF == null || r.week_start === weekF)
    && (outcomeF == null || r.outcome === outcomeF)).length;
  return (
    <div className="sc-wk" role="region" aria-label="Chances by week">
      <div className="sc-wk-head">
        <span className="sc-wk-title">Chances by week</span>
        {wkErr && (
          <span className="sc-wk-stale" title={wkErr}>couldn't refresh — showing the last loaded data</span>
        )}
        {hitsShown === 0 && unfiltered
          && (!wk.alltime || wk.alltime.hits === 0) && (
          <span className="sc-wk-nohit"
            title="Across all confirmed chains.">No chance has hit North Star yet.</span>
        )}
      </div>
      <div className="sc-wk-scroll">
        <table className="sc-wk-table">
          <thead>
            <tr>
              <th scope="col">week</th>
              <th scope="col">2nd</th><th scope="col">3rd</th>
              <th scope="col">4th</th><th scope="col">5th+</th>
              <th scope="col">total</th>
              <th scope="col">hit</th><th scope="col">miss</th>
              <th scope="col">no target</th><th scope="col">unreported</th>
            </tr>
          </thead>
          <tbody>
            {weeks.map((w) => {
              const t = w.totals || {};
              const cell = (n) => (t.total === 0 ? "—" : fmtFull(n || 0));
              return (
                <tr key={w.week_start}
                  className={"sc-wk-row" + (weekF === w.week_start ? " active" : "")}
                  aria-selected={weekF === w.week_start}
                  title={weekF === w.week_start
                    ? "Showing only this week — click to clear"
                    : "Show only moments with a chance in this week"}
                  onClick={() => setWeekF(weekF === w.week_start ? null : w.week_start)}>
                  <td className="sc-wk-label">
                    {fmtWeek(w.week_start)}
                    {w.partial && <span className="sc-wk-partial"
                      title="This week is still in progress — its count is not final">partial</span>}
                  </td>
                  {[2, 3, 4, 5].map((pn) => (
                    <td key={pn}>{cell(((w.positions || {})[String(pn)] || {}).total)}</td>
                  ))}
                  <td><b>{cell(t.total)}</b></td>
                  <td>{cell(t.hit)}</td>
                  <td>{cell(t.miss)}</td>
                  <td>{cell(t.no_target)}</td>
                  <td>{cell(t.unreported)}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <div className="sc-wk-note">{wk.floor_note}</div>
      <div className="sc-chips sc-wk-filters" role="group"
        aria-label="Filter by chance (within the shown weeks)">
        <span className="sc-wk-scope">In shown weeks:</span>
        <button className={"sc-chip" + (posF == null ? " active" : "")}
          aria-pressed={posF == null} onClick={() => setPosF(null)}>
          All positions
        </button>
        {[2, 3, 4, 5].map((pn) => (
          <button key={pn} className={"sc-chip" + (posF === pn ? " active" : "")}
            aria-pressed={posF === pn}
            title={`Show only moments with a ${POS_LABELS[pn]} chance in the shown weeks`}
            onClick={() => setPosF(posF === pn ? null : pn)}>
            {POS_LABELS[pn]} chance <b>{fmtFull(countPos(pn))}</b>
          </button>
        ))}
        <label className="sc-sort sc-wk-outcome">
          Outcome
          <select value={outcomeF || "all"}
            onChange={(e) => setOutcomeF(e.target.value === "all" ? null : e.target.value)}>
            <option value="all">All outcomes</option>
            {OUTCOME_LABELS.map(([v, label]) => (
              <option key={v} value={v}>
                {label} ({fmtFull(countOutcome(v))})
              </option>
            ))}
          </select>
        </label>
      </div>
    </div>
  );
}

/* ---- per-channel count bar: chips FILTER (click = show only that lane) ---- */
function ChannelCountBar({ cards, channels, withLane, platform, setPlatform, T }) {
  const chanName = (c) => (T.PLATFORMS[c] || {}).name || c;
  return (
    <div className="sc-chips" role="group" aria-label="Filter by platform">
      <button className={"sc-chip" + (platform === "all" ? " active" : "")}
        aria-pressed={platform === "all"}
        title="Show every moment"
        onClick={() => setPlatform("all")}>
        All channels <b>{fmtFull(cards.length)}</b>
      </button>
      {channels.map((c) => (
        <button key={c} className={"sc-chip" + (platform === c ? " active" : "")}
          aria-pressed={platform === c}
          title={`Show only moments with a ${chanName(c)} lane`}
          onClick={() => setPlatform(c)}>
          <PlatformIcon platform={c} size={13} />
          {chanName(c)}
          <b>{fmtFull(withLane(c).length)}</b>
        </button>
      ))}
    </div>
  );
}

/* ---- lazy media, through the ONE per-channel path (/api/moment-pairs/media).
   Cards and numbers render immediately; media fills in near the viewport.
   PLAYBACK IN-PLATFORM: YouTube / Facebook / TikTok mount their credential-free
   players (muted autoplay requested + permitted — PR #48's fix carried
   forward; Chrome's ceiling is muted, so the affordance says so). Instagram
   plays a Graph media_url in production and SAYS it is production-only in
   local dev. LinkedIn states it has no route. Never a broken image, never a
   silent blank. ---- */
function useNearScreen() {
  const ref = React.useRef(null);
  const [visible, setVisible] = useState(false);
  // RELEASE far off-screen players (operator item 9, "viewport exit if cheap"):
  // once visible, a passive scroll check un-sets visible when the element is
  // >900px outside the viewport — the iframe/video unmounts, audio stops.
  // Hysteresis vs the 300px mount margin prevents thrash; the fetched media
  // result lives in CardPlayer state, so a re-entry remounts without refetch.
  useEffect(() => {
    const el = ref.current;
    if (!el || !visible) return undefined;
    const far = () => {
      const r = el.getBoundingClientRect();
      return r.top > window.innerHeight + 900 || r.bottom < -900;
    };
    const scroller = el.closest(".main") || window;
    const onCheck = () => { if (far()) setVisible(false); };
    scroller.addEventListener("scroll", onCheck, { passive: true });
    return () => scroller.removeEventListener("scroll", onCheck);
  }, [visible]);
  useEffect(() => {
    const el = ref.current;
    if (!el || visible) return undefined;
    const near = () => {
      const r = el.getBoundingClientRect();
      return r.top < window.innerHeight + 300 && r.bottom > -300;
    };
    if (near()) { setVisible(true); return undefined; }
    let io = null;
    if (typeof IntersectionObserver === "function") {
      io = new IntersectionObserver((es) => {
        if (es.some((e) => e.isIntersecting)) setVisible(true);
      }, { rootMargin: "300px" });
      io.observe(el);
    }
    const scroller = el.closest(".main") || window;
    const cleanup = () => {
      if (io) io.disconnect();
      scroller.removeEventListener("scroll", onCheck);
      window.removeEventListener("resize", onCheck);
    };
    function onCheck() { if (near()) { cleanup(); setVisible(true); } }
    scroller.addEventListener("scroll", onCheck, { passive: true });
    window.addEventListener("resize", onCheck, { passive: true });
    return cleanup;
  }, [visible]);
  return [ref, visible];
}

/* TikTok mount discipline (Akamai-denial diagnosis, 2026-07-31): a storm of
   ~24 simultaneous player mounts trips TikTok's edge bot-blocking — the first
   load plays, the NEXT loads render Akamai "Access Denied" inside every
   frame, and the block sticks for minutes (reproduced: storm 24 -> 22 play /
   23 denied / 24 denied across three loads; staged batches of 4 -> 48/48
   clean). At most TT_MAX_LOADING TikTok players LOAD concurrently — the rest
   hold a placeholder until a slot frees (release on the player's ready
   message, or an 8s cap). Combined with near-viewport mounting and
   far-scroll release, page-wide concurrency stays at storm-safe levels. */
/* ONE live player page-wide (playback discipline, operator 2026-08-09):
   every player renders as a click-to-load facade — paused, muted, zero
   autoplay anywhere — and ACTIVATING one deactivates (unmounts) whichever
   was live. Unmount is the one "pause" every embed honors: YouTube also
   exposes jsapi pause, but Facebook's plugin and TikTok's player expose no
   reliable pause control from a plain iframe, so the facade IS the
   guarantee on those. */
const ACTIVE_PLAYER = { id: null, subs: new Set() };
function useActivePlayer(id) {
  const [isActive, setIsActive] = useState(ACTIVE_PLAYER.id === id);
  useEffect(() => {
    const fn = () => setIsActive(ACTIVE_PLAYER.id === id);
    ACTIVE_PLAYER.subs.add(fn);
    fn();
    return () => {
      ACTIVE_PLAYER.subs.delete(fn);
      // an unmounting active card releases the slot — a remount lands on the
      // facade again (review #6: the singleton must not resurrect an embed
      // without a click)
      if (ACTIVE_PLAYER.id === id) ACTIVE_PLAYER.id = null;
    };
  }, [id]);
  const activate = () => {
    ACTIVE_PLAYER.id = id;
    ACTIVE_PLAYER.subs.forEach((f) => f());
  };
  return [isActive, activate];
}

const TT_SLOTS = { inflight: 0 };
const TT_MAX_LOADING = 3;

function CardPlayer({ postId, channel, permalink, laneLabel, T }) {
  const name = (T.PLATFORMS[channel] || {}).name || channel;
  const [ref, visible] = useNearScreen();
  const [media, setMedia] = useState(null);
  /* Runtime embed-death detection (operator item 4, second flavor): a video
     can EXIST (oEmbed 200) yet refuse to play in an embed — owner-disabled
     embedding, age gate, region wall. No anonymous probe distinguishes these
     (the keyless innertube route calls LIVE videos unplayable — measured), so
     the PLAYER ITSELF is the detector: enablejsapi + the IFrame-API listening
     handshake; an onError message (101/150 embed-disabled, 100 gone) swaps
     the dead frame for the thumbnail + an explicit labelled state. The card,
     its numbers and its rank are untouched. */
  const frameRef = React.useRef(null);
  const [embedErr, setEmbedErr] = useState(null);
  const [isActive, activate] = useActivePlayer(postId);
  const [ttSlot, setTtSlot] = useState(channel !== "tiktok");
  const [ttDead, setTtDead] = useState(false);
  // A thumbnail URL that 404s (deleted video, CDN gap) must flip to the
  // no-preview state, not hide into a blank rectangle (round 3).
  const [thumbDead, setThumbDead] = useState(false);
  // Asset-over-platform aspect (round 4): reels channels default to a 9:16
  // box, but when the asset itself reports landscape — a landscape still, or
  // Instagram video metadata — the box follows the ASSET to 16:9 full width.
  // No signal exists for FB/TT loaded embeds (no dimensions in the spine);
  // they keep the platform default.
  const [landscape, setLandscape] = useState(false);
  /* TikTok denial detection: a healthy player/v1 posts x-tiktok-player
     messages (onPlayerReady …) within seconds; an Akamai denial page posts
     NOTHING — and its content is cross-origin-opaque in production browsers,
     so the discriminator is the documented positive signal plus a 7s
     timeout (stated in the slice report). On timeout the frame swaps to the
     oEmbed still + "open on TikTok". */
  /* Single-ownership polling slot (a queued-callback design livelocked under
     scroll-driven effect churn — caught by the storm harness): each waiting
     card polls for a free slot; slotOwned guards exactly-once acquire AND
     exactly-once release, whatever order effects fire in. */
  const slotOwned = React.useRef(false);
  const releaseSlot = () => {
    if (slotOwned.current) {
      slotOwned.current = false;
      TT_SLOTS.inflight = Math.max(0, TT_SLOTS.inflight - 1);
    }
  };
  // Unmount between the acquiring commit and the detector effect leaks the
  // slot (review-caught) — this releases on unmount regardless of order;
  // slotOwned keeps it exactly-once.
  useEffect(() => () => releaseSlot(), []);
  useEffect(() => {
    if (!visible || channel !== "tiktok" || ttSlot) return undefined;
    const tryGrab = () => {
      if (!slotOwned.current && TT_SLOTS.inflight < TT_MAX_LOADING) {
        TT_SLOTS.inflight++;
        slotOwned.current = true;
        setTtSlot(true);
        return true;
      }
      return false;
    };
    if (tryGrab()) return undefined;
    const iv = setInterval(() => { if (tryGrab()) clearInterval(iv); }, 300);
    return () => clearInterval(iv);
  }, [visible, channel, ttSlot]);
  useEffect(() => {
    if (!visible || channel !== "tiktok" || !ttSlot || ttDead) return undefined;
    const onMsg = (e) => {
      const f = frameRef.current;
      if (!f || e.source !== f.contentWindow) return;
      let d = e.data;
      try { d = typeof d === "string" ? JSON.parse(d) : d; } catch (_) { return; }
      if (d && (d["x-tiktok-player"] || d.type === "onPlayerReady")) {
        releaseSlot();
        window.removeEventListener("message", onMsg);
      }
    };
    window.addEventListener("message", onMsg);
    const t = setTimeout(() => {
      if (slotOwned.current) { releaseSlot(); setTtDead(true); }
    }, 7000);
    return () => {
      window.removeEventListener("message", onMsg);
      clearTimeout(t);
      releaseSlot();
    };
  }, [visible, channel, ttSlot, ttDead]);
  useEffect(() => {
    if (!visible || channel !== "youtube" || embedErr != null) return undefined;
    const onMsg = (e) => {
      const f = frameRef.current;
      if (!f || e.source !== f.contentWindow) return;
      try {
        const d = typeof e.data === "string" ? JSON.parse(e.data) : e.data;
        if (d && d.event === "onError") setEmbedErr(Number(d.info));
      } catch (_) { /* non-JSON messages from the player are normal */ }
    };
    window.addEventListener("message", onMsg);
    return () => window.removeEventListener("message", onMsg);
  }, [visible, channel, embedErr]);
  const armFrame = (el) => {
    frameRef.current = el;
    // Ref callbacks re-run every render (review-measured: +24 listeners after
    // six keystrokes) — arm each element exactly once.
    if (!el || el.__armed) return;
    el.__armed = true;
    el.addEventListener("load", () => {
      try {
        el.contentWindow.postMessage(JSON.stringify({
          event: "listening", id: postId, channel: "widget" }), "*");
      } catch (_) { /* cross-origin hiccup — detection just stays off */ }
    });
  };
  useEffect(() => {
    if (!visible || media) return;
    fetch(`/api/moment-pairs/media/${encodeURIComponent(postId)}`)
      .then((r) => (r.ok ? r.json() : { available: false, reason: "fetch_failed" }))
      .then(setMedia)
      .catch(() => setMedia({ available: false, reason: "fetch_failed" }));
  }, [visible, postId, media]);

  const shell = (inner, hint) => (
    <div className={"sc-play" + (channel === "youtube" ? " sc-play-yt" : "")
                    + (landscape ? " sc-play-land" : "")} ref={ref}>
      {inner}
      <div className="sc-play-caption">
        {laneLabel && <span className="sc-cardprev-lane">{laneLabel}</span>}
        {hint && <span className="sc-play-hint">{hint}</span>}
      </div>
    </div>
  );
  const label = (txt) => shell(<div className="sc-play-ph">{txt}</div>, null);
  const thumb = media && media.thumbnail && !thumbDead ? media.thumbnail : null;
  // i.ytimg answers a DELETED video's hqdefault with a decodable 120x90 gray
  // placeholder (HTTP-level success — onError never fires; measured in
  // round 3). Real hqdefault stills are 480x360. Treat the placeholder as
  // no-preview so the facade never dresses a dead video as a playable one.
  const vetThumb = (e) => {
    if (channel === "youtube" && e.target.naturalWidth === 120) setThumbDead("placeholder");
    else if (channel !== "youtube"
             && e.target.naturalWidth > e.target.naturalHeight) setLandscape(true);
  };
  // ONE facade for both player kinds (embed/video). With a still, the whole
  // box is the load button. Without one, the honest no-preview state: the
  // open-post LINK and the load BUTTON are siblings — never nested
  // interactive elements — and the copy distinguishes "the platform offers
  // no preview" (no route / deleted-video placeholder) from "the preview
  // didn't load" (a transient failure is not evidence of absence).
  const facade = () => {
    if (thumb) {
      return shell(
        <button className="sc-play-facade" onClick={activate}
          title="Loads the player paused and muted — starting this one stops any other player on the page.">
          <img className="sc-play-frame" src={thumb}
            alt={`${name} post preview`} loading="lazy"
            onLoad={vetThumb} onError={() => setThumbDead("error")} />
          <span className="sc-play-btn" aria-hidden="true">▶</span>
        </button>,
        "click to load — paused and muted");
    }
    return shell(
      <span className="sc-play-frame sc-play-noprev">
        <PlatformIcon platform={channel} size={26} />
        <span className="sc-play-noprev-txt">
          {thumbDead === "error" ? `the ${name} preview didn't load` : `no preview on ${name}`}
        </span>
        {safeHref(permalink) && (
          <a className="open-link" href={safeHref(permalink)} target="_blank"
            rel="noopener noreferrer">open post ↗</a>
        )}
        <button className="sc-play-noprev-load" onClick={activate}
          title="Loads the player paused and muted — starting this one stops any other player on the page.">
          ▶ load player</button>
      </span>,
      "click to load — paused and muted");
  };

  if (!visible) return label("player loads as it scrolls into view…");
  if (media == null) return label("resolving media…");
  if (!media.available) {
    // The server's note is the authoritative honest text where present (the
    // removed/unavailable states explain the views were real and where the
    // link lands); the map covers the note-less reasons.
    const why = media.note || {
      no_token: "Instagram playback is production-only (Meta token) — this is local dev; use the lane's open link",
      no_route: "LinkedIn has no playback route — use the lane's open link",
      withheld: "Instagram withheld the video file — use the lane's open link",
      graph_error: "Instagram's API refused the request — use the lane's open link",
    }[media.reason] || `no playback available for ${name} — use the lane's open link`;
    return shell(
      <div className="sc-play-ph">{why}
        {safeHref(permalink) && (
          <a className="open-link sc-play-ph-link" href={safeHref(permalink)}
            target="_blank" rel="noopener noreferrer">open post ↗</a>
        )}
      </div>, null);
  }
  if (media.kind === "embed" && channel === "tiktok" && !ttSlot) {
    return label("waiting for a player slot — TikTok limits how many load at once…");
  }
  if (media.kind === "embed" && channel === "tiktok" && ttDead) {
    const why = "TikTok declined the embed — open it on TikTok";
    return shell(
      thumb
        ? <img className="sc-play-frame" src={thumb}
            alt={`${name} post preview`} loading="lazy"
            onLoad={vetThumb} onError={() => setThumbDead("error")} />
        : <div className="sc-play-ph">{why}</div>,
      thumb ? why : null);
  }
  if (media.kind === "embed") {
    /* The player told us it cannot play (embed-disabled / age gate / gone):
       show the still + the exact reason, never a dead frame. The contact
       sheet caught three of these mounted on the first row (102 / 1,192 /
       1,988 real views) — videos oEmbed calls live. */
    if (embedErr != null) {
      const why = embedErr === 100
        ? "removed from YouTube — its recorded views were real when measured"
        : (embedErr === 101 || embedErr === 150)
          ? "YouTube blocks this video from embedding — open it on YouTube"
          : "YouTube can't play this video in an embed — open it on YouTube";
      return shell(
        thumb
          ? <img className="sc-play-frame" src={thumb}
              alt={`${name} post preview`} loading="lazy"
              onLoad={vetThumb} onError={() => setThumbDead("error")} />
          : <div className="sc-play-ph">{why}</div>,
        thumb ? why : null);
    }
    /* NO AUTOPLAY anywhere (operator 2026-08-09, retiring PR #48's
       muted-autoplay): players load paused + muted behind the facade. */
    if (!isActive) return facade();
    const join = media.url.includes("?") ? "&" : "?";
    const src = channel === "youtube"
      ? media.url + join + "autoplay=0&mute=1&playsinline=1&enablejsapi=1"
      : channel === "facebook"
        ? media.url + join + "autoplay=false"
        : channel === "tiktok"
          ? media.url + join + "autoplay=0&muted=1"
          : media.url;
    /* Hints stay player-scoped and per-channel TRUE: the contact sheet
       showed TikTok's bare player still raises its cookie notice on a fresh
       browser — the earlier "consent caveat went with the widget" claim was
       wrong and is corrected here. */
    const hint = channel === "tiktok"
      ? "paused and muted — a fresh browser may first show TikTok's cookie notice"
      : "paused and muted — press play in the player";
    return shell(
      <iframe className="sc-play-frame" src={src} title={`${name} video`}
        ref={channel === "youtube" ? armFrame
          : channel === "tiktok" ? (el) => { frameRef.current = el; } : undefined}
        allow="autoplay; encrypted-media; picture-in-picture; fullscreen"
        allowFullScreen
        sandbox="allow-scripts allow-same-origin allow-presentation" />, hint);
  }
  if (media.kind === "video" && media.video_url) {
    if (!isActive) return facade();
    return shell(
      <video className="sc-play-frame" src={media.video_url} controls muted
        playsInline preload="metadata" poster={thumb || undefined}
        onLoadedMetadata={(ev) => {
          setLandscape(ev.target.videoWidth > ev.target.videoHeight);
        }} />,
      "paused and muted — press play");
  }
  if (media.kind === "thumbnail") {
    if (thumbDead) return label(`the ${name} preview failed to load — use the lane's open link`);
    return shell(<img className="sc-play-frame" src={media.url}
      alt={`${name} post preview`} loading="lazy"
      onError={() => setThumbDead(true)} />, null);
  }
  return label(`no playback available for ${name} — use the lane's open link`);
}

/* Which lane plays on a multi-lane card: the lane the card is FILTERED on —
   stated — otherwise its worst enabled lane vs target. Same population as the
   card's headline figure (adversarial-review fix, PR #48). */
function playbackLane(m, platform, enabled) {
  const pick = (c, why) => {
    const l = laneOf(m, c);
    if (!l || !l.legs.length) return null;
    // Skip recorded-zero legs (review-caught latent): their media state would
    // assert "its recorded views were real" for exactly the figure-suspect
    // class. Fall back to the newest leg with a real figure; if the lane is
    // all zeros, the lane still renders — just not as the player.
    const playable = l.legs.filter((x) => x.status !== "zero_excluded");
    if (!playable.length) return null;
    const leg = playable[playable.length - 1];
    return { postId: leg.post_id, channel: c, why, permalink: leg.permalink || null };
  };
  if (m.single) return pick(m.channels[0].channel, null);
  if (platform !== "all") {
    const p = pick(platform, "the channel you filtered to");
    if (p) return p;
  }
  let worst = null;
  for (const ch of m.channels) {
    if (!ch.legs.length || !enabled.has(ch.channel)) continue;
    const pct = ch.legs[ch.legs.length - 1].pct_of_target;
    if (pct != null && (worst == null || pct < worst.pct)) {
      worst = { pct, channel: ch.channel };
    }
  }
  if (worst) return pick(worst.channel, "furthest from its target");
  const first = m.channels.find((c) => c.legs.length);
  return first ? pick(first.channel, "first channel with a post") : null;
}

/* ---- THE card: numbers and video together, no expand required ---- */
/* Flatten a moment's band legs into ordinal-ordered chance tiles. The band is
   full-spine, so hits and cleared chances ride too — not just under-target. */
function tilesOf(m) {
  const out = [];
  (m.channels || []).forEach((ch) => (ch.legs || []).forEach((l) => {
    out.push({ chance: l.chance, channel: ch.channel, post_id: l.post_id,
               permalink: l.permalink, published_at: l.published_at,
               views: l.views, status: l.status, trial: l.trial,
               too_new: l.too_new, trial_bar: l.trial_bar, target: ch.target,
               single: !!m.single, stat_sentence: l.stat_sentence,
               post_format: l.post_format || "", pct_of_target: l.pct_of_target });
  }));
  return out.sort((x, y) => (x.chance || 0) - (y.chance || 0));
}

/* One chance tile — the number diet is STRICT: line 1 the address, line 2 the
   ONE plain-language stat (SERVED by the weekly endpoint — the UI never
   recomputes it; docs/sc-views-recon number-language rules), line 3 origin
   badge (only when provenance data exists) + the permalink out. Exact
   figures live in the hover title. Hit = success treatment; miss = NEUTRAL —
   never red, no shaming retries. */
function ChanceTile({ tl, T, active, wkRow, onPlay }) {
  const nm = (T.PLATFORMS[tl.channel] || {}).name || tl.channel;
  // Position 1 is the original run — not a chance row, so no served
  // sentence. Too-new legs are NOT judged (the cohort's own 14-day rule —
  // a 2-day-old retry must not wear a condemning percentage). When the
  // weekly payload is absent (in flight, failed, or a server-skipped row),
  // the fallback states the REAL figure plainly — never a false
  // "not reported" over reported views (review #6).
  // Every tile renders its stat — originals included (operator 2026-08-09);
  // "original run" demotes to the muted address line. Precedence: the
  // band-served leg sentence (covers all positions and hits), then the
  // weekly row, then the honest raw-views fallback.
  const sentence = tl.too_new ? "too new to judge (under 14 days)"
    : tl.stat_sentence ? tl.stat_sentence
    : wkRow ? wkRow.stat_sentence
    : tl.views != null ? `${fmtFull(tl.views)} views`
    : "— views not reported yet";
  const outcome = wkRow ? wkRow.outcome
    : (tl.status === "cleared" ? "hit" : tl.status === "under" ? "miss" : tl.status);
  const exact = [
    tl.views != null ? `views ${fmtFull(tl.views)}` : "views not reported",
    wkRow && wkRow.target != null
      ? `target ${fmtFull(wkRow.target)}${wkRow.trial ? " (trial bar)" : ""}`
      : tl.target != null ? `target ${fmtFull(tl.target)}${tl.trial ? ` · trial bar ${fmtFull(tl.trial_bar)}` : ""}`
      : "no target",
  ].join(" · ");
  return (
    <div role="listitem"
      className={"sc-tile" + (outcome === "hit" ? " sc-tile-hit" : "")
        + (active ? " active" : "")}>
      <button className="sc-tile-main" onClick={onPlay} title={exact}
        aria-pressed={active}>
        <span className="sc-tile-addr">
          <span className="sc-tile-addr-ic" title={nm} aria-hidden="true">
            <PlatformIcon platform={tl.channel} size={12} /></span>
          <span className="sr-only">{nm}</span>
          <span>
            {ordinal(tl.chance)} · {tl.published_at ? fmtDate(Date.parse(tl.published_at)) : "—"}
            {tl.chance === 1 ? " · the original run" : ""}
          </span>
        </span>
        <span className="sc-tile-stat">
          {sentence}
        </span>
      </button>
      <span className="sc-tile-foot">
        {wkRow && wkRow.origin === "field" && (
          <span className="sc-tile-badge" title="Drafted from this section — the Second Chance Of field carries the link">{ORIGIN_BADGE_FIELD}</span>
        )}
        {wkRow && wkRow.origin === "detected" && (
          <span className="sc-tile-badge sc-tile-badge-det" title="Flagged by chance-intent detection — not yet linked by the field">{ORIGIN_BADGE_DETECTED}</span>
        )}
        {safeHref(tl.permalink) && (
          <a className="open-link sc-tile-open" href={safeHref(tl.permalink)}
            target="_blank" rel="noopener noreferrer">open ↗</a>
        )}
      </span>
    </div>
  );
}

function UnifiedMomentCard({ m, platform, gen, enabled, T, wkByPost }) {
  // The moment's PLAYING cut. Defaults to the playback-lane pick; clicking a
  // chance tile swaps that cut in (a keyed remount of the same CardPlayer —
  // its media fetch is self-contained, so a swap is a clean replay).
  const [sel, setSel] = useState(null);
  const provLabel = {
    seed_ticket_lineage: "ticket lineage",
    seed_transcript_confirmed: "transcript match",
    machine: "confirmed in the pairing queue",
    manual: "paired manually",
  };
  const prov = (m.provenance || []).map((x) => provLabel[x] || x).join(" + ");
  const title = (m.title && !m.search_only_title)
    ? (m.title.length > 110 ? m.title.slice(0, 107) + "…" : m.title)
    : null;
  const underN = m.channels_under_target.length;
  const lane = playbackLane(m, platform, enabled);
  const laneName = lane ? ((T.PLATFORMS[lane.channel] || {}).name || lane.channel) : null;
  // The cut on screen RIGHT NOW: the clicked tile, else the playback-lane
  // pick. Hoisted (was inline in the media block) because the Draft button
  // must draft exactly this cut (trap 2) — origin follows the eye, never
  // silently the lane's latest leg.
  const cur = sel || (lane && { postId: lane.postId, channel: lane.channel,
                                permalink: lane.permalink || null,
                                label: lane.why ? `${laneName} lane (${lane.why})` : null });
  // chance ordinal -> which lane of THIS card holds it (chances number across
  // all channels in publish order, so a lane's chain can have cross-lane gaps)
  // ordinal -> the full leg (channel, views, pct, status): the gap pills must
  // carry the essentials of the chance they point to, not just its address
  // (operator item 3 — "1st · TikTok lane" with no numbers reads broken).
  const chanceInfo = {};
  m.channels.forEach((ch) => ch.legs.forEach((l) => {
    chanceInfo[l.chance] = { channel: ch.channel, views: l.views,
      pct: l.pct_of_target, status: l.status };
  }));
  // Quiet cue for groupings a human confirmed in the last 7 days (item 12a);
  // seed loads carry no last_confirmed_at, so bulk seeding never floods this.
  const confirmedAgoMs = m.last_confirmed_at
    ? Date.now() - Date.parse(m.last_confirmed_at) : null;
  const recentlyGrouped = confirmedAgoMs != null
    && confirmedAgoMs >= 0 && confirmedAgoMs < 7 * 24 * 3600 * 1000;
  return (
    <div className={"sc-card sc-mcard" + (m.single ? "" : " sc-mcard-multi")}>
      <div className="sc-mcard-top">
        {/* provenance + grouped-when are METADATA (polish fix 3): they live in
            this chip's hover now, whole — never deleted, just not ambient. */}
        <span className="sc-chance"
          title={(m.single
            ? "No re-edit of this post has been recorded."
            : "Confirmed posts of this cut, in publish order — across all channels.")
            + (prov ? `\nGrouped by: ${prov} — every grouping is a human decision or seeded from measured evidence — nothing inferred.` : "")
            + (recentlyGrouped ? `\nConfirmed in the Moment Pairing queue ${relTime(Date.parse(m.last_confirmed_at))}.` : "")}>
          {m.chances_used} chance{m.chances_used === 1 ? "" : "s"} used{prov || recentlyGrouped ? " ⓘ" : ""}
        </span>
        {(m.trial || m.channels.some((c) => c.legs.some((l) => l.trial))) && (
          <span className="sc-trial-chip"
            title="A cadence-surplus trial reel (the team's definition: a burst-day reel beyond that day's curated ticketed slots) — judged against the 100K trial bar, not the 1M main-feed target. Operator decision 2026-07-31.">
            trial
          </span>
        )}

      </div>
      {title && <div className="sc-bandcard-title" title={m.title}>{title}</div>}
      {m.single ? <SingleEventLine meta={m.single_meta} event={m.event} /> : m.event && (
        <div className="sc-bandcard-event">
          {m.event.url
            ? <a href={m.event.url} target="_blank" rel="noopener noreferrer">{m.event.name}</a>
            : m.event.name}
          {m.event.date && <span className="sc-cov-dim"> · {m.event.date}</span>}
        </div>
      )}

      {/* MEDIA FIRST, UNIFORM (operator ruling 2026-07-31, reversing the
          eight-fault slice's numbers-first order): badge + title -> event ->
          PLAYER -> lanes -> footer, the same slot on every card — the prior
          layout also drifted (the quiet line and unresolved note rendered
          between lanes and player on some cards, reading as an inconsistent
          media position). The gen in the key unmounts every player on any
          filter/sort/search change — no orphaned audio (item 9). */}
      {(() => {
        const tiles = tilesOf(m);
        return (
          <div className="sc-mrow">
            <div className="sc-mrow-player">
              {cur && <CardPlayer key={cur.postId + ":" + gen} postId={cur.postId}
                channel={cur.channel} permalink={cur.permalink || null}
                laneLabel={cur.label || null} T={T} />}
            </div>
            {tiles.length > 0 && (
              <div className="sc-tile-rail" role="list"
                aria-label="Chances of this moment, in publish order">
                {tiles.map((tl) => (
                  <ChanceTile key={tl.post_id} tl={tl} T={T}
                    active={cur && cur.postId === tl.post_id}
                    wkRow={(wkByPost || {})[tl.post_id]}
                    onPlay={() => setSel({ postId: tl.post_id, channel: tl.channel,
                                           permalink: tl.permalink || null,
                                           label: `${ordinal(tl.chance)} chance` })} />
                ))}
              </div>
            )}
          </div>
        );
      })()}

      {m.single && <SingleQuietLine meta={m.single_meta} />}

      {m.members_unresolved > 0 && (
        <div className="sc-moment-outside">
          {m.members_unresolved} confirmed member{m.members_unresolved === 1 ? "" : "s"} of
          this moment can't be resolved in this copy of the database
          (missing row or no publish date) and {m.members_unresolved === 1 ? "isn't" : "aren't"} shown.
        </div>
      )}
      <div className="sc-bandcard-foot">
        <span className="sc-bandcard-under">
          {underN === 0
            ? "No channel currently under target"
            : `Under target on ${underN} channel${underN === 1 ? "" : "s"}`}
        </span>
        <AbsenceLine absent={m.absent_channels} T={T} />
        <DraftTicketButton m={m} lane={lane} cur={cur} T={T} />
      </div>
    </div>
  );
}

/* The single-card event line, inverted per operator review (2026-07-30):
   the LEAD slot renders ONLY when there is something valuable to say — a
   clean registry event (with the Drive footage route), or the withheld /
   ambiguous states (which qualify a real event). "No event on this post" was
   the most repeated sentence on the surface — an absence as a headline — so
   the none state renders NOTHING here (the absence reads as absence).
   Month-bucket filing is demoted to a quiet line under the lanes via
   SingleQuietLine, not a lead. */
function SingleEventLine({ meta, event }) {
  if (!meta || meta.kind !== "event") return null;
  if (meta.withheld) {
    return <div className="sc-bandcard-event"><span className="sc-event dim"
      title="Withheld: this event's name matches a team member, and this is an underperformance list">
      event name withheld</span></div>;
  }
  if (meta.ambiguous) {
    return <div className="sc-bandcard-event"><span className="sc-event dim"
      title="This post's ticket maps to more than one registered event, so which one it came from cannot be determined">
      came from an event, but more than one matches — not named</span></div>;
  }
  return (
    <div className="sc-bandcard-event">
      {event && event.url
        ? <a href={event.url} target="_blank" rel="noopener noreferrer">{event.name}</a>
        : event && event.name}
      {event && event.date && <span className="sc-cov-dim"> · {event.date}</span>}
      {" · "}
      {safeHref(meta.footage)
        ? <a className="sc-footage" href={safeHref(meta.footage)}
            target="_blank" rel="noopener noreferrer">event footage ↗</a>
        : <span className="sc-nolink">no footage link on this event</span>}
    </div>
  );
}

function SingleQuietLine({ meta }) {
  if (!meta || meta.kind !== "month_bucket") return null;
  return (
    <div className="sc-quiet-line"
      title="A monthly filing ticket in ClickUp — the default parent for work that did not come from a specific event">
      filed under {meta.label}
    </div>
  );
}

/* The six supported re-run targets (mirror of the server's SC_TARGET_LISTS —
   the Platforms-folder lists a draft can file into). Anything else blocks
   loudly server-side; the picker simply never offers it. */
const SC_DRAFT_TARGETS = [
  { label: "YouTube", channel: "youtube" },
  { label: "YT Shorts", channel: "youtube" },
  { label: "Instagram", channel: "instagram" },
  { label: "Facebook", channel: "facebook" },
  { label: "LinkedIn", channel: "linkedin" },
  { label: "TikTok", channel: "tiktok" },
];

/* THE DRAFT BUTTON (live 2026-07-31; reworked 2026-08-11 — the two watched-
   draft traps): opens the EXISTING Create Ticket flow prefilled — never a
   parallel one. Renders only where drafting is meaningful: the sorted/
   filtered-on lane's latest leg is genuinely UNDER its bar (that gate decides
   WHEN drafting is offered; it no longer decides WHAT is drafted).

   TRAP 2 (tile-vs-lane): the ORIGIN is the cut the user is looking at — the
   selected chance tile, else the current player's cut — and the button SAYS
   so (position · platform · date), so the choice is visible, not inferred.

   TRAP 1 (standing rule 3): the TARGET platform is a forced explicit choice.
   Clicking the button opens the six-target picker; nothing is preselected,
   nothing defaults, and the submit form's Platform select arrives set to
   exactly the picked target. Both watched-draft failures began as an
   unswitched origin-prefilled select — so origin never prefills anything.

   The drafted ticket carries only verifiable facts: the real post link, real
   measured views vs the bar, the registry footage route. The human names the
   ticket, picks the assignee and confirms in the flow — the button drafts;
   the human commits. */
function DraftTicketButton({ m, lane, cur, T }) {
  const [picking, setPicking] = useState(false);
  if (!lane) return null;
  const laneRow = laneOf(m, lane.channel);
  const gateLeg = laneRow && laneRow.legs.length
    ? laneRow.legs[laneRow.legs.length - 1] : null;
  if (!gateLeg || gateLeg.status !== "under" || gateLeg.too_new) return null;
  // The origin: the on-screen cut, resolved to its full leg facts. A cut we
  // cannot resolve to a leg is a cut we cannot honestly describe — no button.
  const origin = cur ? tilesOf(m).find((t) => t.post_id === cur.postId) : null;
  if (!origin) return null;
  // Next ordinal counts EVERY confirmed member (unresolved ones included —
  // review-caught: len(resolved legs) alone undercounts the real chances).
  const nextN = (m.members_total || m.chances_used || 1) + 1;
  const originName = (T.PLATFORMS[origin.channel] || {}).name || origin.channel;
  // "position · platform · date" — the visible statement of what is being
  // drafted from (trap 2's display requirement).
  const fromLine = `${ordinal(origin.chance)} · ${originName} · ${
    origin.published_at ? fmtDate(Date.parse(origin.published_at)) : "date unknown"}`;
  // Title base: registry event name first, else the moment/caption title (the
  // search_only flag gates card HEADLINES, not ticket names — the caption is
  // the honest name we hold), else channel + date. All verifiable facts.
  // Reference context ONLY — shown beside the empty name field on the submit
  // screen, never inserted into it. The editor names the ticket after the NEW
  // hook (operator decision 2026-08-09: titles are fully free; the machine
  // marker lives in the Second Chance Of field + the description line).
  const base = (m.event && m.event.name) || m.title
    || `${originName} ${origin.published_at ? fmtDate(Date.parse(origin.published_at)) : ""}`.trim();
  const bar = origin.trial ? origin.trial_bar : (origin.target != null ? origin.target : null);
  const factLines = [
    `Second chance (${ordinal(nextN)}) of: ${origin.permalink || origin.post_id}`,
    bar != null && origin.views != null
      ? `**Original run:** ${fmtFull(origin.views)} views of ${fmtFull(bar)} ${origin.trial ? "trial bar" : "target"}${origin.pct_of_target != null ? ` (${origin.pct_of_target}%)` : ""}`
      : null,
    (m.event && m.event.footage) || (m.single && m.single_meta && safeHref(m.single_meta.footage))
      ? `**Event footage:** ${(m.event && m.event.footage) || m.single_meta.footage}`
      : null,
    m.event && m.event.name ? `**Event:** ${m.event.name}${m.event.date ? ` (${m.event.date})` : ""}` : null,
  ].filter(Boolean);
  const draftFor = (target) => ({
    task_name: "",                     // fully free — the editor names it
    original_title: base.length > 90 ? base.slice(0, 87) + "…" : base,
    chance_ordinal: ordinal(nextN),
    // The EXPLICIT target choice — the only thing that seeds the submit
    // form's Platform select. The origin deliberately prefills nothing.
    target_platform_label: target.label,
    // The origin cut, stated for display on the submit banner (the same
    // position · platform · date the picker showed).
    origin_from: fromLine,
    description: factLines.join("\n\n"),
    parent_event_url: (m.event && m.event.footage)
      || (m.single && m.single_meta && safeHref(m.single_meta.footage)) || "",
    parent_event_task_id: (m.event && m.event.task_id) || null,
    second_chance_of: origin.post_id,
    second_chance_channel: origin.channel,
    second_chance_format: origin.post_format || "",
  });
  if (!picking) {
    return (
      <button className="sc-band-draft sc-band-draft-live"
        title={`Drafts a ${ordinal(nextN)} chance of the cut on screen (${fromLine}) — you pick the target platform next; nothing is created until you confirm in the Create Ticket flow.`}
        onClick={() => setPicking(true)}>
        Draft re-run ticket
        <span className="sc-band-draft-from">from {fromLine}</span>
      </button>
    );
  }
  return (
    <div className="sc-target-picker" role="group"
      aria-label="Pick the target platform for this re-run — required, nothing is preselected">
      <span className="sc-target-picker-head">
        Re-run <b>{fromLine}</b> on:
      </span>
      <span className="sc-target-picker-row">
        {SC_DRAFT_TARGETS.map((tg) => (
          <button key={tg.label} className="sc-target-opt"
            title={`Draft this re-run targeted at ${tg.label} — the ticket files in the ${tg.label} list`}
            onClick={() => {
              window.__scDraft = draftFor(tg);
              if (window.__nav) window.__nav({ screen: "submit" });
            }}>
            <PlatformIcon platform={tg.channel} size={14} /> {tg.label}
          </button>
        ))}
        <button className="sc-target-cancel" onClick={() => setPicking(false)}
          title="Close without drafting">cancel</button>
      </span>
    </div>
  );
}

/* One channel lane: target, the chance chain, and the lane's OWN outbound
   link (playback is in-platform; click-out is per lane — both, deliberately).

   THE CHAIN READS CONTINUOUSLY (operator fault 4): chances number across ALL
   channels of a moment in publish order, so a lane's own legs can be
   [1st, 3rd] — the 2nd is another lane of this card. Every ordinal from 1st
   to this lane's last is rendered: real legs as pills, the rest as explicit
   GAP pills naming the lane that holds them ("2nd · Instagram lane" — the
   complete reason set for a band card, since every resolved member is on some
   lane here; members that can't be resolved at all are stated separately by
   the members_unresolved line). No hole, no unexplained ordinal. */
function LaneRow({ ch, chanceInfo, T }) {
  const name = (T.PLATFORMS[ch.channel] || {}).name || ch.channel;
  const last = ch.legs[ch.legs.length - 1];
  const href = last ? safeHref(last.permalink) : null;
  const byChance = {};
  ch.legs.forEach((l) => { byChance[l.chance] = l; });
  const seq = [];
  for (let n = 1; n <= (last ? last.chance : 0); n++) {
    if (byChance[n]) seq.push({ leg: byChance[n] });
    else seq.push({ gap: n, info: (chanceInfo || {})[n] });
  }
  /* The arrow means SEQUENCE — this chance led to the next. A horizontal →
     only says that while the pills share one line; the moment they stack, a
     sideways glyph beside a pill column connects nothing (the operator's
     screenshot). So the chain has two layouts and MEASURES which one is
     honest here: sc-chain-inline when the whole chain fits its row with
     nothing wrapped (arrows between pills, pills locked to one line — the
     fit is proven, so nowrap cannot overflow), else sc-chain-rail — pills
     stacked, a downward connector between them.
     The natural (fully unwrapped) width is measured ONCE per content via
     the batched measurer below and cached; ResizeObserver re-decides
     against the cache on any width change, including the 0→W reveal of a
     hidden tab (clientWidth 0 defers the decision rather than caching a
     bogus one). The mode class never changes the chain's outer WIDTH (it
     owns its full row), so the decision cannot oscillate. */
  const chainRef = useRef(null);
  const naturalRef = useRef(0);
  // Multi-pill chains START in rail — the always-legible layout — so the
  // first painted frame can never show the old broken wrap (review P3);
  // where the measurement finds a one-line fit, inline lands a frame later.
  const [mode, setMode] = useState(seq.length >= 2 ? "rail" : "");
  // Views in the key: the natural width depends on pill TEXT, so a refetch
  // that keeps the same posts but moves their numbers must re-measure
  // (review P4 — membership-only caching went stale on text change).
  const seqKey = seq.map((s) =>
    (s.leg ? s.leg.post_id + ":" + (s.leg.views ?? "") : "g" + s.gap)).join("|");
  useLayoutEffect(() => {
    const el = chainRef.current;
    if (!el || seq.length < 2) {
      setMode(""); // a chain that shrank below 2 sheds its stale mode class
      return undefined;
    }
    naturalRef.current = 0;
    const decide = () => {
      const avail = el.clientWidth;
      if (!avail) return; // hidden tab panel — the observer re-fires on reveal
      if (naturalRef.current) {
        setMode(naturalRef.current > avail + 1 ? "rail" : "inline");
        return;
      }
      measureChainNatural(el, (w) => {
        naturalRef.current = w;
        const a = el.clientWidth;
        if (a) setMode(w > a + 1 ? "rail" : "inline");
      });
    };
    decide();
    const ro = new ResizeObserver(decide);
    ro.observe(el);
    // Webfonts land after first paint and re-widen every pill; a natural
    // width cached against the fallback font would leave a chain in inline
    // mode it no longer fits. Re-measure once the fonts settle — but only
    // when they are actually still loading, so the steady state (fonts
    // already resident) keeps the mount at ONE measure wave.
    let live = true;
    if (document.fonts && document.fonts.ready
        && document.fonts.status !== "loaded") {
      document.fonts.ready.then(() => {
        if (!live || !el.isConnected) return;
        naturalRef.current = 0;
        decide();
      });
    }
    return () => { live = false; ro.disconnect(); };
  }, [seqKey]);
  return (
    <div className="sc-bandrow">
      <span className="sc-ch" title={name} aria-label={name} role="img">
        <PlatformIcon platform={ch.channel} size={16} />
        <span className="sc-ch-name">{name}</span>
      </span>
      <span className="sc-bandrow-target">
        {ch.legs.every((l) => l.trial)
          ? `trial bar ${fmtFull(ch.legs[0].trial_bar)}`
          : ch.target ? `target ${fmtFull(ch.target)}` : "no target set"}
      </span>
      {href
        ? <a className="open-link sc-lane-open" href={href} target="_blank"
            rel="noopener noreferrer">open ↗</a>
        : <span className="sc-nolink">no link stored</span>}
      <span ref={chainRef}
        className={"sc-bandrow-chain"
          + (mode === "rail" ? " sc-chain-rail"
            : mode === "inline" ? " sc-chain-inline" : "")}>
        {seq.map((item, i) => item.leg
          ? <ChancePill key={item.leg.post_id} leg={item.leg} first={i === 0} />
          : <GapPill key={"gap" + item.gap} n={item.gap} info={item.info}
              first={i === 0} T={T} />)}
      </span>
    </div>
  );
}

/* Chain-width measurement batcher: every lane that needs a natural-width
   measurement in the same frame enters measure mode together, is read
   together, and exits together — ONE forced reflow for the whole list
   instead of one per lane (60+ cards would otherwise thrash layout on
   mount and on tab reveal). Runs in a microtask, so it still lands before
   the browser paints the frame that scheduled it. */
const _chainMeasureQ = [];
let _chainMeasureScheduled = false;
function measureChainNatural(el, cb) {
  _chainMeasureQ.push([el, cb]);
  if (_chainMeasureScheduled) return;
  _chainMeasureScheduled = true;
  queueMicrotask(() => {
    const q = _chainMeasureQ.splice(0);
    _chainMeasureScheduled = false;
    const hadRail = q.map(([n]) => n.classList.contains("sc-chain-rail"));
    q.forEach(([n]) => {
      n.classList.remove("sc-chain-rail");
      n.classList.add("sc-chain-measure");
    });
    const widths = q.map(([n]) => n.scrollWidth); // the one layout pass
    q.forEach(([n], i) => {
      n.classList.remove("sc-chain-measure");
      if (hadRail[i]) n.classList.add("sc-chain-rail");
    });
    q.forEach(([, done], i) => done(widths[i]));
  });
}

/* Fault 7: the four absence pills repeated on every grouped card. One quiet
   line now, with the per-channel detail — and the not-confirmed vs can't-check
   distinction — in the tooltip. Nothing deleted; only the repetition. */
function AbsenceLine({ absent, T }) {
  if (!absent || !absent.length) return null;
  const nm = (c) => (T.PLATFORMS[c] || {}).name || c;
  const nc = absent.filter((a) => a.reason !== "cant_check");
  const cc = absent.filter((a) => a.reason === "cant_check");

  const detail = [
    nc.length ? `Not confirmed — ${nc.map((a) => nm(a.channel)).join(", ")}: the matcher could have proposed a pair there and no human has confirmed one. That is not a claim the cut was never posted there.` : null,
    cc.length ? `Can't check — ${cc.map((a) => nm(a.channel)).join(", ")}: LinkedIn links can't be keyed (0 of 256 URL forms), so no pairing route exists; absence is not evidence either way.` : null,
  ].filter(Boolean).join("  ");
  const plain = [];
  // neutral: counts CHANNELS and asserts no match exists (review LOW — the
  // hover is careful that absence is not a claim either way)
  if (nc.length) plain.push(`unconfirmed on ${nc.length} more channel${nc.length === 1 ? "" : "s"}`);
  if (cc.length) plain.push(`${cc.length} channel${cc.length === 1 ? "" : "s"} can't be checked`);
  return (
    <span className="sc-absent-line" title={detail}>
      {plain.join(" · ")} ⓘ
    </span>
  );
}

function GapPill({ n, info, first, T }) {
  const nm = info ? ((T.PLATFORMS[info.channel] || {}).name || info.channel) : null;
  // The essentials of the chance this points to — views and % of ITS channel's
  // target — muted, since the full pill lives on its own lane below.
  const figures = info
    ? (info.status === "zero_excluded" ? "0 recorded — excluded"
      : info.status === "no_views" ? "no views figure"
      : `${fmtFull(info.views)} · ${info.pct != null
          ? (info.views > 0 && info.pct < 0.1 ? "<0.1%" : info.pct + "%") : "—"}`)
    : null;
  return (
    <span className="sc-pill-link">
      {!first && <span className="sc-pill-arrow" aria-hidden="true">→</span>}
      <span className="sc-bandpill sc-pill-gap"
        title={nm
          ? `Chances number across all channels of this moment in publish order — the ${ordinal(n)} chance is the ${nm} lane of this card (full pill below).`
          : `Chances number across all channels in publish order — the ${ordinal(n)} chance is a confirmed member that can't be resolved in this copy of the database.`}>
        <span className="sc-pill-chance">{ordinal(n)}</span>
        {nm ? <span className="sc-pill-pct">{nm} · {figures}</span>
            : <span className="sc-pill-pct">unresolved member</span>}
      </span>
    </span>
  );
}

function ChancePill({ leg, first }) {
  const href = safeHref(leg.permalink);
  const pct = leg.pct_of_target;
  const pctTxt = pct == null ? null : (leg.views > 0 && pct < 0.1 ? "<0.1%" : `${pct}%`);
  const cls = "sc-pill-" + (leg.status === "cleared" ? "cleared"
    : leg.status === "under" ? "under" : "na")
    + (leg.status === "zero_excluded" ? " sc-pill-zero" : "")
    // Context legs (outside the 90-day window / too new to judge) render
    // muted so a reader can tell at a glance which numbers the card is
    // being judged on (operator fault 5). Flags, not exclusions — unchanged.
    + ((leg.out_of_window || leg.too_new) ? " sc-pill-ctx" : "");
  const context = [
    leg.status === "zero_excluded" &&
      "a recorded 0 — the video is removed, unavailable, or its figure is a measurement gap; excluded from ranking and totals (see the section ⓘ)",
    leg.too_new && "too new to judge (under 14 days)",
    leg.out_of_window && "outside the 90-day window",
    leg.off_list && "channel not covered by this list",
  ].filter(Boolean);
  const body = (
    <>
      {!first && <span className="sc-pill-arrow" aria-hidden="true">→</span>}
      <span className={"sc-bandpill " + cls}
        title={context.length ? context.join(" · ") : undefined}>
        <span className="sc-pill-chance">{ordinal(leg.chance)}</span>
        <span className="sc-pill-date">{fmtDate(Date.parse(leg.published_at))}</span>
        <span className="sc-pill-views">
          {leg.status === "no_views" ? "no views figure"
            : leg.status === "zero_excluded" ? "0 recorded — excluded"
            : fmtFull(leg.views)}
        </span>
        {pctTxt && (
          <span className="sc-pill-pct">
            {pctTxt} of {leg.trial ? `${fmtNum(leg.trial_bar)} trial bar` : "target"}
          </span>
        )}
        {leg.ratio_to_prior != null && (
          <span className="sc-pill-ratio"
            title="Views vs the previous chance on this same channel">
            {/* A real 4,154-view retry of a 1.8M post is ×0.0023 — the server's
                2dp rounding makes that 0, and "×0" beside non-zero views reads
                as a broken number. views>0 distinguishes it from a true zero. */}
            ×{leg.ratio_to_prior === 0 && leg.views > 0 ? "<0.01" : leg.ratio_to_prior} vs prior
          </span>
        )}
        {context.length > 0 && <span className="sc-pill-flag">{
          leg.too_new ? "too new" : leg.out_of_window ? "outside window" : "not tracked here"
        }</span>}
      </span>
    </>
  );
  return href
    ? <a className="sc-pill-link" href={href} target="_blank" rel="noopener noreferrer">{body}</a>
    : <span className="sc-pill-link">{body}</span>;
}

function ordinal(n) {
  const s = ["th", "st", "nd", "rd"], v = n % 100;
  return n + (s[(v - 20) % 10] || s[v] || s[0]);
}

/* The top-level screen: page chrome around the same body the sub-tab
   rendered — one click from the main nav, same surface. */
function SecondChancesScreen() {
  const T = window.TRACKER;
  return (
    <div className="page">
      <div className="page-head">
        <h1 className="page-title">Second chances</h1>
      </div>
      <InsightsSecondChancesTab T={T} />
    </div>
  );
}

Object.assign(window, { SecondChancesScreen });
