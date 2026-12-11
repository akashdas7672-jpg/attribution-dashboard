/* ============================================================
   screens-insights.jsx — Insights, in three deep-linkable sub-tabs
   (#s=insights&tab=<slug>; bare #s=insights = What's working).
     whats-working — SCOREBOARD ONLY. Layer 1 observed reach ("what reached the
               most", /api/reach; FACTS: percentile + raw number + n=, never
               cross-format raw sorting), the momentum/cultural clean slots, and
               format patterns (buildPatterns). It used to carry a Layer-2
               advisory aside of deterministic reformatting SUGGESTIONS; that
               retired on 2026-07-22 so reformatting has exactly one home —
               the Ideas tab's evidence-gated model panel. Do not re-add
               reformatting advice here (pinned in test_nav_routes.py).
     drivers — "Worth testing": the Phase-5 driver-model findings reframed as
               testable suggestions (server-derived "Try …" line per finding, the
               claim/interval/confounders intact beside it), each anchored to its
               exemplar posts ("See the posts"); scaffold when the flag is off.
     ideas — drafting & repurposing intelligence: ReformatHeadline (Track B,
               grounded) + ArchiveMomentsPanel, plus the Relevance Engine's stub slot.
   Data readiness is a STATUS CHIP in the header (click-to-expand gates card),
   not a tab — legacy #s=insights&tab=readiness links land on the default tab
   with the chip pre-expanded, never a blank page.
   Second chances was the fourth sub-tab until 2026-08-05; it is a TOP-LEVEL
   section now (screens-second-chances.jsx, #s=secondChances). Legacy
   #s=insights&tab=second-chances links redirect there (see InsightsScreen).
   All panels stay mounted (hidden= swaps visibility), so fetches, selections
   and in-flight state behave exactly as they did on the single page.
   Sub-tab hash param is "tab" — "t" was taken by the tier filter (app.jsx).
   ============================================================ */
const { useState, useEffect, useRef, useMemo } = React;

const FRAME_L1 = "Observed reach — rankings, not predictions or causes. The tool surfaces; a person decides what to repurpose.";
/* A second frame line lived here, promising that this tab's reformatting ideas
   came from public repurposing playbooks and were applied by a human rather
   than generated. It framed a static advisory panel that retired on 2026-07-22:
   reformatting is now the Ideas tab's model-backed, evidence-gated panel and
   nothing else. The promise was true of the panel it described and would be
   false beside the one that replaced it, so it went with it. */
const WINDOWS = [["7", "7 days"], ["30", "30 days"], ["90", "90 days"], ["all", "All time"]];

/* Sub-tab registry — the order here is the strip order; the FIRST entry is the
   default (#s=insights with no tab). tests/web/test_nav_routes.py parses this
   literally, so keep it a plain array of ["slug", "Label"] pairs. */
const INSIGHTS_TABS = [
  ["whats-working", "What's working"],
  ["drivers", "Drivers"],
  ["ideas", "Ideas"],
];

function InsightsScreen() {
  const { route, filters, navigate } = window.useApp();
  const T = window.TRACKER;

  // ---- Layer 1 state (window is Insights-local; platform follows the global pill) ----
  const [win, setWin] = useState("30");
  const [reach, setReach] = useState(null);
  const [reachErr, setReachErr] = useState(null);

  useEffect(() => {
    let alive = true;
    setReach(null); setReachErr(null);
    T.fetchReach(win, filters)
      .then((d) => { if (alive) setReach(d); })
      .catch((e) => { if (alive) setReachErr(e.message); });
    return () => { alive = false; };
  }, [win, filters.platform, filters.includeReplies]);

  const rows = reach?.rows || [];

  // Reformatting lives in ONE place now — the Ideas tab's model panel. What's
  // working is a scoreboard. Retired with the static advisory panel: the
  // platform->formats map, the advisories memo, row selection, and the
  // per-selection T.fetchPost that resolved a Drive asset for the panel's
  // primary action (a network call on every row click, for a panel that is gone).

  // ---- kept: format patterns + Phase-5 readiness gate ----
  // Join integrity is MEASURED server-side (/api/insights/readiness) — it was a
  // hardcoded met:false constant here, which no data change could ever flip.
  const [readySrv, setReadySrv] = useState(null);
  const [readyErr, setReadyErr] = useState(null);
  useEffect(() => {
    let alive = true;
    T.fetchReadiness()
      .then((d) => { if (alive) { setReadySrv(d); setReadyErr(null); } })
      .catch((e) => { if (alive) { setReadySrv(null); setReadyErr(e.message || "failed"); } });
    return () => { alive = false; };
  }, []);
  const ji = readySrv && readySrv.join_integrity;
  // Attribution coverage is SERVER-computed (readySrv.attribution_coverage), all-time and
  // cross-editor DISTINCT — filter-independent, one grain. It used to be recomputed here
  // as editorTotals.linked_items / content_count, a windowed numerator over an all-time
  // denominator that read 57% at 30d and 86% unfiltered for the same data.
  const cov = readySrv && readySrv.attribution_coverage;
  const all = T.filterPosts(T.POSTS, filters);
  const patterns = useMemo(() => buildPatterns(T, all), [all]);
  const sp = T.split || { main: {}, alt: {} };
  const published = (sp.main.posts || 0) + (sp.alt.posts || 0);
  const b = T.bounds || {};
  const daysSpan = b.min && b.max ? Math.max(1, Math.round((Date.parse(b.max) - Date.parse(b.min)) / T.DAY) + 1) : 0;
  const readiness = [
    { name: "Published volume", desc: "Posts with real metrics, in range", met: published >= 3000, val: `${fmtFull(published)} total`, target: "few thousand / platform" },
    { name: "History length", desc: "Continuous published Sprout history", met: daysSpan >= 90, val: `${daysSpan} days`, target: "≥ 90 days" },
    {
      name: "Attribution coverage", desc: "Live-Link join closing content → metrics",
      met: !!(cov && cov.met),
      val: cov
        ? `${Math.round(cov.rate * 100)}% (${fmtFull(cov.linked)} of ${fmtFull(cov.content)} content items)`
        : readyErr ? "couldn't measure (readiness fetch failed)" : "measuring…",
      target: `≥ ${Math.round((cov ? cov.threshold : 0.6) * 100)}%`,
      detail: cov ? "All-time, cross-editor distinct — filter-independent." : null,
    },
    {
      name: "Join integrity", desc: "Permalink merge (Kliper/ClickUp → Sprout)",
      met: !!(ji && ji.met),
      val: ji
        ? `${Math.round(ji.live_link.rate * 100)}% merged (${ji.live_link.merged} of ${ji.live_link.total} Live-Link posts)`
        : readyErr ? "couldn't measure (readiness fetch failed)" : "measuring…",
      target: `most content joined (≥ ${Math.round((ji ? ji.threshold : 0.8) * 100)}%)`,
      detail: ji
        ? `A.I.R. actuals: ${ji.air_attach.status === "active"
            ? `${ji.air_attach.with_meta} of ${ji.air_attach.platform_posts} FB+IG posts carry Meta metrics`
            : "pending first sync"}. Kliper: ${ji.kliper.with_permalink} of ${ji.kliper.posts} rows carry a permalink (structural — excluded from the merge denominator).`
        : null,
    },
  ];
  const metCount = readiness.filter((r) => r.met).length;

  const wc = reach?.window_counts || {};
  const depthWeeks = reach?.coverage?.depth_days ? Math.round(reach.coverage.depth_days / 7) : null;

  // Sub-tab from the hash (#s=insights&tab=…). Unknown/absent -> the default,
  // never a blank panel. The default tab keeps a clean #s=insights hash.
  const tab = INSIGHTS_TABS.some(([s]) => s === route.tab) ? route.tab : INSIGHTS_TABS[0][0];
  const setTab = (slug) => navigate({ screen: "insights", tab: slug === INSIGHTS_TABS[0][0] ? null : slug });

  // Data readiness is a header chip now, not a tab. Legacy deep links
  // (#s=insights&tab=readiness) land on the default tab with the gates card
  // pre-expanded — the link keeps meaning "show me the gates" forever.
  const [gatesOpen, setGatesOpen] = useState(() => route.tab === "readiness");

  // Second chances is a top-level section now (#s=secondChances, 2026-08-05,
  // extracted to screens-second-chances.jsx). Legacy
  // #s=insights&tab=second-chances deep links (Slack) keep meaning the same
  // surface: redirect to the new screen. writeHash uses replaceState, so the
  // redirect leaves no extra history entry behind.
  useEffect(() => {
    if (route.tab === "second-chances") navigate({ screen: "secondChances" });
  }, [route.tab]); // eslint-disable-line react-hooks/exhaustive-deps

  const tabPanels = {
    "whats-working": <InsightsWhatsWorkingTab {...{ T, win, setWin, wc, reach, reachErr, depthWeeks, rows, patterns }} />,
    "drivers": <InsightsDriversTab readiness={readiness} metCount={metCount} />,
    "ideas": <InsightsIdeasTab />,
  };

  return (
    <div className="page">
      <div className="page-head">
        <div className="eyebrow">Reformat winners · grounded in the actual creative</div>
        <h1 className="page-title">Insights</h1>
        <p className="page-sub">Take a proven winner and turn it into platform-specific reformat plans — read from its real published media, never guessed. Below: what reached the most, and the patterns the data can honestly carry.</p>
      </div>

      <FilterBar show={{ platform: true }} />

      <div className="itab-row">
        <div className="itab-strip" role="tablist" aria-label="Insights sections">
          {INSIGHTS_TABS.map(([slug, label]) => (
            <button key={slug} id={"itab-" + slug} role="tab" aria-selected={tab === slug}
              aria-controls={"itab-panel-" + slug}
              className={"itab" + (tab === slug ? " active" : "")}
              onClick={() => setTab(slug)}>{label}</button>
          ))}
        </div>
        <GatesChip readiness={readiness} metCount={metCount}
          measuring={!readySrv && !readyErr} err={readyErr}
          open={gatesOpen} onToggle={() => setGatesOpen((o) => !o)} />
      </div>

      {/* The full gates card, on demand — screen-level chrome (visible on every
          tab), the same readiness array the driver scaffold consumes. */}
      {gatesOpen && <InsightsGatesCard readiness={readiness} metCount={metCount} />}

      {/* Panels stay mounted; `hidden` swaps visibility so tab switches never
          refetch or drop a selection — behavior-identical to the single page. */}
      {INSIGHTS_TABS.map(([slug]) => (
        <div key={slug} id={"itab-panel-" + slug} role="tabpanel"
          aria-labelledby={"itab-" + slug} hidden={tab !== slug}>
          {tabPanels[slug]}
        </div>
      ))}
    </div>
  );
}

/* ================= What's working — observed reach + format patterns =================
   SCOREBOARD ONLY: reach rankings, the clean slots, and the correlational
   format-pattern cards. It carried a second panel of static reformatting
   suggestions until 2026-07-22; that was deleted, not moved, so reformatting has
   one home — the Ideas tab's evidence-gated model panel. Nothing that suggests
   what to make belongs in this component (pinned in test_nav_routes.py, which
   also allowlists the child components this tab may render). */
function InsightsWhatsWorkingTab({ T, win, setWin, wc, reach, reachErr, depthWeeks, rows, patterns }) {
  return (
    <>
      {/* ===================== OBSERVED REACH (Layer 1 facts) ===================== */}
      <div className="section-head" style={{ marginTop: 10 }}>
        <div className="section-title">What reached the most — worth a second look
          <span className="st-count">observed reach</span>
        </div>
      </div>
      <p className="frame-line">{FRAME_L1}</p>

      {/* date window toggle — counts make the real depth visible */}
      <div className="win-toggle" role="tablist" aria-label="Date window">
        {WINDOWS.map(([v, label]) => (
          <button key={v} role="tab" aria-selected={win === v}
            className={"win-tab" + (win === v ? " active" : "")} onClick={() => setWin(v)}>
            {label}{wc[v] != null && <span className="win-n">{fmtNum(wc[v])}</span>}
          </button>
        ))}
      </div>

      {/* window-illusion / depth banner — DATA-DRIVEN, tells the current truth */}
      {reach && (
        <div className="reach-banner">
          <span className="rb-ico">◷</span>
          <span>
            {reach.illusion_90_all
              ? <><b>90 days and All time are the same data.</b> Your metric coverage reaches ~{depthWeeks} weeks back (to {reach.coverage.earliest_with_metric}) — there's nothing older to show. 7 / 30 / 90 days are genuinely different; “All time” just equals 90d for now.</>
              : <>Metric coverage spans ~{depthWeeks} weeks (from {reach.coverage.earliest_with_metric}). Each window below reflects real, distinct depth.</>}
            {" "}<span className="rb-alt">All handles here are Sprout-measured alt / clipping accounts — main / ClickUp posts carry no metrics, so they don’t appear.</span>
          </span>
        </div>
      )}

      {reachErr && <div className="card" style={{ padding: 16, color: "var(--magenta)" }}>Couldn’t load reach: {reachErr}</div>}
      {!reach && !reachErr && <div className="reach-skeleton">Ranking within cohorts…</div>}

      {reach && (
        <div className="reach-list">
          {rows.map((r) => <ReachRow key={r.post_id} r={r} T={T} />)}
          {!rows.length && <div className="reach-empty">No cohort has enough posts to rank in this slice.</div>}
          {reach.thin_cohorts && reach.thin_cohorts.length > 0 && (
            <div className="thin-note">
              Shown for completeness, too few to rank ({"<"}{reach.cohort_floor} posts):{" "}
              {reach.thin_cohorts.map((t) => `${(T.PLATFORMS[t.platform] || {}).name || t.platform} ${prettyFmt(T, t.post_format)} (${t.n})`).join(" · ")}
            </div>
          )}
        </div>
      )}

      {/* ===================== CLEAN SLOT — attaches later, not built ===================== */}
      <div className="section-head" style={{ marginTop: 30 }}>
        <div className="section-title">Coming as the data deepens <span className="st-count">not built — on purpose</span></div>
      </div>
      <div className="slot-grid">
        <div className="slot-card">
          <div className="slot-ico">↗</div>
          <div className="slot-title">Momentum dimension</div>
          <div className="slot-sub">Per-post velocity (“gaining steam”) attaches to these cards once the daily snapshot series is more than one interval deep. The capture is live; this lights up as history accrues.</div>
        </div>
        <div className="slot-card">
          <div className="slot-ico">◷</div>
          <div className="slot-title">Cultural trends (Layer 3)</div>
          <div className="slot-sub">Blending an external “what’s trending now” signal is parked pending a deliberate source decision — every candidate is narrow, gated, or a confident-but-stale mirage. Not wired until a source is chosen.</div>
        </div>
      </div>

      {/* kept: format patterns (correlational, secondary) */}
      <div className="section-head" style={{ marginTop: 30 }}>
        <div className="section-title">Format patterns <span className="st-count">correlational</span></div>
        <span style={{ fontSize: 12, color: "var(--ink-3)", fontWeight: 600 }}>A human interprets — segments below a sample floor are hidden</span>
      </div>
      <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 14 }}>
        {patterns.map((p, i) => (
          <div key={i} className="card pattern-card">
            <div className="pc-stat">{p.stat}</div>
            <div style={{ flex: 1 }}>
              <div className="pc-claim">{p.claim}</div>
              <div className="pc-conf">
                <span className="conf-dots">{[0, 1, 2].map((d) => <span key={d} className={"conf-dot" + (d < p.conf ? " on" : "")} />)}</span>
                {p.conf === 3 ? "Higher" : p.conf === 2 ? "Moderate" : "Low"} confidence · based on {p.n} posts
              </div>
            </div>
          </div>
        ))}
      </div>

    </>
  );
}

/* ================= Drivers — the Phase-5 driver-model panel =================
   Thin wrapper so the sub-tab map renders a distinct component. `drivers.enabled`
   mirrors DRIVER_MODEL_ENABLED, read per request — off keeps the scaffolded
   readiness card exactly as it has always rendered, and flipping the flag back
   reverts the panel with no rebuild. */
function InsightsDriversTab({ readiness, metCount }) {
  return <DriverModelling readiness={readiness} metCount={metCount} />;
}

/* ================= Data readiness — header chip + on-demand gates card =====
   Demoted from a tab: a one-glance status ("Data: 4/4 gates ✓") earns header
   space; four rows of detail earn a click. The SAME readiness array the driver
   scaffold consumes (one computation in InsightsScreen, one
   /api/insights/readiness fetch) — and the chip never fakes a count it doesn't
   have: fetch pending reads "measuring", fetch failed reads "unmeasured". */
function GatesChip({ readiness, metCount, measuring, err, open, onToggle }) {
  const allMet = !measuring && !err && metCount === readiness.length;
  const label = err ? "Data: gates unmeasured"
    : measuring ? "Data: measuring gates…"
    : `Data: ${metCount}/${readiness.length} gates${allMet ? " ✓" : ""}`;
  return (
    <button className={"gates-chip" + (allMet ? " ok" : "") + (err ? " err" : "") + (open ? " open" : "")}
      aria-expanded={open} onClick={onToggle}
      title={err
        ? `The readiness fetch failed (${err}) — the gates can't be measured right now. Click for the detail.`
        : "The readiness gates behind everything on this screen — click to inspect each measured value against its target."}>
      {label}
      <svg className="gates-chev" width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round"><path d="m6 9 6 6 6-6" /></svg>
    </button>
  );
}

function InsightsGatesCard({ readiness, metCount }) {
  return (
    <div className="card gates-card">
      <div className="gates-card-head">
        <b>Can I trust this data?</b>
        <span className="st-count">{metCount} of {readiness.length} gates met</span>
      </div>
      <p className="frame-line" style={{ margin: "6px 0 4px", padding: "0 16px" }}>
        The readiness gates behind everything on this screen — published volume, history depth, and the
        joins that close content → metrics. Each gate shows the measured value against its target. These
        same gates decide when driver modelling may run at all.
      </p>
      <ReadinessRows readiness={readiness} />
    </div>
  );
}

/* ================= Ideas — drafting & repurposing intelligence =================
   ReformatHeadline + ArchiveMomentsPanel intact, plus the Relevance Engine slot MADE
   REAL: "This week's plays" — the first consumer of the audited trend→corpus
   matcher. Every play is JUXTAPOSED intelligence (trend / Founder material / asset
   path / optional driver note), separately labeled, never a fused
   recommendation — the human composes. */
function InsightsIdeasTab() {
  const T = window.TRACKER;
  const [pb, setPb] = useState(null);      // /api/plays payload
  const [pbErr, setPbErr] = useState(null);
  const load = () => {
    T.fetchPlays()
      .then((d) => { if (d) { setPb(d); setPbErr(null); } else { setPbErr("empty response"); } })
      .catch((e) => setPbErr(e.message || "failed"));
  };
  useEffect(() => { load(); }, []); // eslint-disable-line react-hooks/exhaustive-deps

  return (
    <>
      {/* ===================== ACT NOW — fresh ∧ spiking/building only ===================== */}
      <ActNowStrip pb={pb} />

      {/* ===================== HEADLINE — REFORMAT (Track B, grounded) ===================== */}
      <ReformatHeadline />

      {/* ============ SECONDARY — ARCHIVE MOMENTS (retrieval only, gated) ============ */}
      <ArchiveMomentsPanel />

      {/* ===================== THE WEEKLY BRIEF — plays ===================== */}
      <PlaysBrief pb={pb} err={pbErr} reload={load} />
    </>
  );
}

/* Momentum badge — the feed's verbatim momentum string, never coerced into a
   cleaner-looking enum. Unknown values render as-is in the neutral style. */
const MOMENTUM_TONE = { spiking: "spike", building: "build", sustained: "sustain", fading: "fade" };
function MomentumBadge({ momentum }) {
  const m = (momentum || "").trim().toLowerCase();
  return <span className={"mom-badge " + (MOMENTUM_TONE[m] || "other")}>{momentum || "momentum unknown"}</span>;
}

function PlatformBadges({ platforms }) {
  const T = window.TRACKER;
  return (
    <span className="play-plats">
      {(platforms || []).map((p) => (
        <span key={p} className="play-plat" title={(T.PLATFORMS[p] || {}).name || p}>
          <PlatformIcon platform={p} size={16} />
        </span>
      ))}
    </span>
  );
}

/* ---- Act-now strip: fresh plays whose momentum is LITERALLY spiking/building.
   Platform-badged so owners self-select; in-app only, no pings. ---- */
function ActNowStrip({ pb }) {
  const rows = (pb && pb.act_now) || [];
  if (!rows.length) return null;
  const jump = (p) => {
    const el = document.getElementById(`play-${p.trend_id}-${p.report_date}`);
    if (!el) return;
    // The card may live inside a collapsed archive <details> — open the chain
    // first, or the smooth-scroll lands on a hidden region and reads as broken.
    for (let d = el.closest("details"); d; d = d.parentElement && d.parentElement.closest("details")) d.open = true;
    // Instant, not behavior:"smooth" — smooth silently no-ops in embedded
    // browser contexts, which reads as a dead chip.
    el.scrollIntoView({ block: "start" });
  };
  return (
    <div className="actnow-strip" role="region" aria-label="Plays worth acting on now">
      <span className="actnow-flag">ACT NOW</span>
      {rows.map((p) => (
        <button key={p.trend_id + p.report_date} className="actnow-chip" onClick={() => jump(p)}
          title={p.why_now || undefined}>
          <MomentumBadge momentum={p.momentum} />
          <span className="actnow-name">{p.trend_name || p.trend_id}</span>
          <PlatformBadges platforms={p.platforms} />
        </button>
      ))}
      <span className="actnow-sub">fresh plays on a rising trend — details in the brief below</span>
    </div>
  );
}

/* ---- The weekly brief ---- */
function PlaysBrief({ pb, err, reload }) {
  return (
    <>
      <div className="section-head" style={{ marginTop: 30 }}>
        <div className="section-title">This week's plays
          {pb && pb.week && <span className="st-count">week of {pb.week.label}</span>}
        </div>
        <span style={{ fontSize: 12, color: "var(--ink-3)", fontWeight: 600 }}>
          Composed from audited trend→corpus matches — the human composes, the tool juxtaposes
        </span>
      </div>
      {/* The live-feature framing renders only when the engine can actually run
          here — on a feed-less deployment the honest note IS the headline. */}
      {(!pb || pb.tables_present !== false) && (
        <p className="frame-line">
          Each play sets a moving trend next to Founder material that actually exists (the matcher's
          audited claim + receipts), the asset you'd start from, and — where one applies — a driver
          suggestion. Elements stay separately labeled; nothing here is a fused recommendation.
        </p>
      )}

      {err && <div className="card" style={{ padding: 16, color: "var(--magenta)" }}>Couldn’t load plays: {err}</div>}
      {!pb && !err && <div className="reach-skeleton">Loading the brief…</div>}

      {pb && pb.tables_present === false && (
        <div className="play-abstain">{pb.note}</div>
      )}

      {pb && pb.tables_present !== false && !(pb.plays || []).length && (
        <div className="play-abstain">
          <b>Nothing cleared the evidence bar this week</b> — {fmtFull(pb.tracked || 0)} trends
          tracked, none with strong Founder material. An empty week is a real result, not a gap;
          plays exist only when the audited matcher finds something worth standing behind.
        </div>
      )}

      {(pb && pb.plays || []).map((p) => (
        <PlayCard key={p.trend_id + p.report_date} p={p} reload={reload} />
      ))}

      {/* -------- archive: past weeks stay readable -------- */}
      {pb && (pb.archive || []).length > 0 && (
        <>
          <div className="section-head" style={{ marginTop: 26 }}>
            <div className="section-title">Past weeks <span className="st-count">archive</span></div>
          </div>
          {pb.archive.map((w) => (
            <details key={w.week.start} className="play-archive-week">
              <summary>Week of {w.week.label} · {w.plays.length} play{w.plays.length === 1 ? "" : "s"}</summary>
              {w.plays.map((p) => <PlayCard key={p.trend_id + p.report_date} p={p} reload={reload} />)}
            </details>
          ))}
        </>
      )}

      <AccountabilityBlock pb={pb} />
    </>
  );
}

const AGE_REASON_COPY = {
  born_fading: "the trend was already fading when the match landed",
  trend_fading: "the trend went fading on the feed",
  dropped_off_feed: "the trend dropped off the feed",
};

function PlayCard({ p, reload }) {
  const T = window.TRACKER;
  const [busy, setBusy] = useState(false);
  const [writeErr, setWriteErr] = useState(null);
  const ev = p.evidence || {};
  const cm = ev.channel_material || [];
  const pk = ev.published_packaging || [];
  const fe = p.freshness_evidence || null;
  const demoted = p.freshness === "stale" || p.status === "aged_out" || p.status === "dismissed";

  const setStatus = (status) => {
    setBusy(true); setWriteErr(null);
    T.setPlayStatus(p.trend_id, p.report_date, status)
      .then(() => reload())
      // A silent write failure here corrupts the accountability record —
      // the one thing this brief promises to keep honest. Say it failed.
      .catch((e) => setWriteErr(e.message || "the status write failed"))
      .finally(() => setBusy(false));
  };

  return (
    <div id={`play-${p.trend_id}-${p.report_date}`}
      className={"card play-card" + (demoted ? " demoted" : "")}>
      {/* -------- trend line -------- */}
      <div className="play-head">
        <span className={"play-tier t" + p.tier}
          title={p.tier === "A" ? "Tier A — a dedicated piece exists (anchor in a video title, corroborated in that video)"
                                : "Tier B — talked about across 3+ videos (phrase-anchored passages, sense-guarded)"}>
          Tier {p.tier}
        </span>
        <span className="play-name">{p.trend_name || p.trend_id}</span>
        <MomentumBadge momentum={p.momentum} />
        <PlatformBadges platforms={p.platforms} />
        <span className="play-date">{p.report_date}</span>
      </div>
      {p.why_now && <div className="play-why">{p.why_now}</div>}
      {(p.evidence_links || []).length > 0 && (
        <div className="play-trend-links">
          {p.evidence_links.map((u, i) => safeHref(u) && (
            <a key={i} className="open-link" href={safeHref(u)} target="_blank" rel="noopener noreferrer">
              trend evidence {p.evidence_links.length > 1 ? i + 1 : ""} ↗
            </a>
          ))}
        </div>
      )}

      {/* -------- freshness (Grok gate) — provisional, cited, never load-bearing -------- */}
      {p.freshness === "confirmed" && (
        <div className="play-fresh ok">
          Checked today: still live on X <b>✓</b>
          <span className="play-fresh-tag">Grok Live Search — provisional, discovery not measurement</span>
          {fe && (fe.examples || []).map((u, i) => safeHref(u) && (
            <a key={i} className="open-link" href={safeHref(u)} target="_blank" rel="noopener noreferrer">cited post {i + 1} ↗</a>
          ))}
        </div>
      )}
      {p.freshness === "stale" && (
        <div className="play-fresh stale">
          Checked today: <b>already peaked</b>{fe && fe.reason ? ` — ${fe.reason}` : ""}
          <span className="play-fresh-tag">Grok Live Search — provisional; the play stays, demoted</span>
        </div>
      )}

      {/* -------- aged-out / manual status, recorded not hidden -------- */}
      {p.status === "aged_out" && (
        <div className="play-aged">Aged out — {AGE_REASON_COPY[p.status_reason] || p.status_reason}. Recorded, not deleted.</div>
      )}
      {(p.status === "acted" || p.status === "dismissed") && (
        <div className="play-aged">
          Marked <b>{p.status}</b>{p.status_by ? ` by ${p.status_by}` : ""}{p.status_at ? ` · ${p.status_at.slice(0, 10)}` : ""}
        </div>
      )}

      {/* -------- Founder's material — the audited claim + receipts -------- */}
      <div className="play-material">
        <div className="play-material-head">Founder’s material <span className="st-count">audited match</span></div>
        <div className="play-claim">{p.claim}</div>
        <details className="play-evidence">
          <summary>The receipts ({cm.length} video{cm.length === 1 ? "" : "s"}{pk.length ? ` · ${pk.length} packaging hit${pk.length === 1 ? "" : "s"}` : ""})</summary>
          {cm.map((m, i) => (
            <div key={i} className="play-ev-row">
              <a className="ti-watch" href={safeHref(m.watch_url) || undefined} target="_blank" rel="noopener noreferrer">▸ Watch the moment</a>
              {/* Boundary derived off this play's own coverage line with the SAME
                  rolling-window rule the server flagged with (lib.jsx
                  archivalCutoffIso) — a year slice or a literal would contradict
                  the flags for prior-year-but-inside-window material. */}
              <div className="ti-attr">{m.title} · {m.year}{m.archival ? ` · archival — pre-${archivalCutoffIso(p.coverage_through)}` : ""}</div>
              <blockquote className="ti-excerpt">“{m.excerpt}”<span className="ti-excerpt-tag">auto-caption excerpt — watch for exact wording</span></blockquote>
            </div>
          ))}
          {pk.map((h, i) => (
            <div key={"pk" + i} className="play-ev-row play-ev-pkg">
              <div className="ti-attr">Published packaging: “{h.hook}”</div>
              <div className="play-asset-links">
                {safeHref(h.clickup_url) && <a className="open-link" href={safeHref(h.clickup_url)} target="_blank" rel="noopener noreferrer">ticket ↗</a>}
                {safeHref(h.source_drive_url) && <a className="open-link" href={safeHref(h.source_drive_url)} target="_blank" rel="noopener noreferrer">Drive ↗</a>}
              </div>
            </div>
          ))}
          <div className="play-coverage">Transcript coverage through <b>{p.coverage_through}</b> — newer channel material is invisible to the matcher until the index refreshes.</div>
        </details>
      </div>

      {/* -------- asset path: watch-link PRIMARY (26/26); ticket/Drive are bonus
          rungs when present — absence is normal, never presented as a gap. -------- */}
      <div className="play-assets">
        {safeHref(p.asset_watch_url) && (
          <a className="adv-open adv-open-primary" href={safeHref(p.asset_watch_url)} target="_blank" rel="noopener noreferrer">
            Watch the source moment ↗
          </a>
        )}
        {safeHref(p.asset_clickup_url) && (
          <a className="adv-open" href={safeHref(p.asset_clickup_url)} target="_blank" rel="noopener noreferrer">Ticket ↗</a>
        )}
        {safeHref(p.asset_drive_url) && (
          <a className="adv-open" href={safeHref(p.asset_drive_url)} target="_blank" rel="noopener noreferrer">Drive asset ↗</a>
        )}
      </div>

      {/* -------- optional driver note: a SNAPSHOT, platform-matched, dated -------- */}
      {p.driver_note && (
        <div className="play-driver" title={"Driver finding " + (p.driver_ref || "") + " — snapshotted at composition; the live panel may have moved on."}>
          <span className="adv-badge">SUGGESTION</span>
          <span className="play-driver-text">{p.driver_note} <span className="adv-tail">→ you decide</span></span>
          <span className="play-driver-asof">driver finding as of {p.driver_as_of}</span>
          <button className="adv-open" onClick={() => window.__nav({ screen: "insights", tab: "drivers" })}>Worth testing →</button>
        </div>
      )}

      {/* -------- manual status controls (VDOM-local, session-stamped) --------
          Rendered on ARCHIVED cards too: accountability depends on people
          marking last week's plays, not just this week's. */}
      <div className="play-actions">
        {p.status !== "acted" && <button className="adv-open" disabled={busy} onClick={() => setStatus("acted")}>Mark acted</button>}
        {p.status !== "dismissed" && <button className="adv-open" disabled={busy} onClick={() => setStatus("dismissed")}>Dismiss</button>}
        {(p.status === "acted" || p.status === "dismissed") && (
          <button className="adv-open" disabled={busy} onClick={() => setStatus("fresh")}>Undo</button>
        )}
        {writeErr && <span style={{ color: "var(--magenta)", fontSize: 12 }}>Couldn’t save: {writeErr}</span>}
      </div>
    </div>
  );
}

/* ---- Accountability — the blunt row. Renders from past weeks only; the
   empty state is explicit until the first brief week completes. ---- */
const OUTCOME_COPY = {
  acted: "→ acted on",
  dismissed: "→ dismissed",
  aged_out: "→ aged out unacted",
  fresh: "→ not acted on",
};
function AccountabilityBlock({ pb }) {
  const rows = (pb && pb.accountability) || [];
  return (
    <>
      <div className="section-head" style={{ marginTop: 26 }}>
        <div className="section-title">Accountability <span className="st-count">past weeks · blunt on purpose</span></div>
      </div>
      {!rows.length ? (
        <div className="play-abstain">
          No completed play-weeks yet — this row starts rendering the week after the first
          brief ships, and it will say plainly what happened to each play: acted on, dismissed,
          or aged out unacted.
        </div>
      ) : (
        <div className="card" style={{ padding: "8px 16px" }}>
          {rows.map((a) => (
            <div key={a.trend_id + a.report_date} className="play-acct-row">
              <span className="play-acct-name">PLAY: {a.trend_name || a.trend_id}</span>
              <span className="play-acct-outcome">{OUTCOME_COPY[a.status] || `→ ${a.status}`}
                {a.status === "acted" && a.status_by ? ` (${a.status_by})` : ""}</span>
              <span className="play-date">{a.week_start}</span>
            </div>
          ))}
        </div>
      )}
    </>
  );
}

/* ================= Phase 5 — driver modelling (correlational) =================
   Renders findings ONLY when the server says the flag is on. Everything on this
   panel is an association observed in already-published posts: no causal claim,
   no uplift prediction, no recommendation, and — by construction in
   web/drivers.py — no editor or person anywhere in the model or the output. */
function DriverModelling({ readiness, metCount }) {
  const { filters } = window.useApp();
  const T = window.TRACKER;
  const [dm, setDm] = React.useState(null);
  const [err, setErr] = React.useState(null);

  React.useEffect(() => {
    let live = true;
    setDm(null); setErr(null);
    T.fetchDrivers(filters)
      .then((d) => { if (live) setDm(d); })
      .catch((e) => { if (live) setErr(e.message || "failed"); });
    return () => { live = false; };
  }, [filters.platform]);

  const on = !!(dm && dm.enabled);
  // ONE source of truth for the flag: /api/drivers, the endpoint that actually
  // decides what renders. The readiness endpoint also reports the flag, but
  // trusting that one here let the card print "DRIVER_MODEL_ENABLED on" while
  // showing the scaffold, whenever the two reads disagreed (mid-deploy, or one
  // fetch failing). `dm === null` means we haven't heard yet.
  const flagText = dm ? (on ? "on" : "off") : err ? "unknown (fetch failed)" : "…";

  return (
    <>
      <div className="section-head" style={{ marginTop: 10 }}>
        <div className="section-title">Worth testing{" "}
          <span className="st-count">{on ? "correlational" : "Phase 5 · scaffolded"}</span>
        </div>
        {on && (
          <span style={{ fontSize: 12, color: "var(--ink-3)", fontWeight: 600 }}>
            A human interprets — findings below a sample floor are hidden
          </span>
        )}
      </div>

      {on ? <DriverFindings dm={dm} />
          : <DriverScaffold readiness={readiness} metCount={metCount}
                            flagText={flagText} err={err} />}
    </>
  );
}

/* The card as it shipped in Phase 5 — unchanged. This is what the screen shows
   whenever DRIVER_MODEL_ENABLED is off, including if it is turned back off. */
function DriverScaffold({ readiness, metCount, flagText, err }) {
  return (
    <div className="card">
      <div className="warming">
        <div className="warming-badge">{metCount === readiness.length ? "✓ Ready" : "◷ Warming up"} — {metCount} of {readiness.length} thresholds met</div>
        <div className="warming-title">{metCount === readiness.length ? "The readiness gates are met — modelling awaits its config switch." : "Not enough data to model “what drives views” — honestly."}</div>
        <div className="warming-sub">A causal model on sparse-attribution data would surface confounders (timing, algorithm, handle size, luck) as if they were causes. The UI is built; it switches on by config when the data is ready — not by vibe.{" "}
          <span title="DRIVER_MODEL_ENABLED — the deployment config switch the copy above promises. It only ever matters once every gate above is genuinely met.">
            config: <b>DRIVER_MODEL_ENABLED {flagText}</b>
          </span>
          {/* /api/drivers didn't answer — say so, rather than let the card imply
              the model is simply switched off. */}
          {err && (
            <div style={{ marginTop: 8, color: "var(--magenta)", fontSize: 13 }}>
              Couldn’t load the driver findings ({err}). Showing the readiness card instead.
            </div>
          )}
        </div>
      </div>
      <ReadinessRows readiness={readiness} />
    </div>
  );
}

function ReadinessRows({ readiness }) {
  return (
    <div style={{ borderTop: "1px solid var(--line)" }}>
      {readiness.map((r, i) => (
        <div key={i} className="readiness-row">
          <div className={"rr-ico " + (r.met ? "rr-met" : "rr-wait")}>{r.met ? "✓" : "◷"}</div>
          <div style={{ flex: 1 }}>
            <div className="rr-name">{r.name}</div>
            <div className="rr-desc">{r.desc}</div>
            {r.detail && <div className="rr-desc" style={{ marginTop: 2, opacity: 0.85 }}>{r.detail}</div>}
          </div>
          <div className="rr-val">
            <div style={{ color: r.met ? "var(--green)" : "var(--ink)" }}>{r.val}</div>
            <div style={{ fontSize: 11, color: "var(--ink-3)", fontWeight: 500 }}>target: {r.target}</div>
          </div>
        </div>
      ))}
    </div>
  );
}

const HIDDEN_COPY = {
  not_significant: "the effect was indistinguishable from no effect",
  not_significant_after_multiple_comparisons:
    "the effect would pass on its own, but not once every other contrast tested is accounted for",
  too_few_cohorts: "too few handles had enough posts to compare",
  below_level_floor: "too few posts on one side of the comparison",
  below_sample_floor: "below the sample floor",
  cohorts_disagree: "handles disagreed on the direction",
  insufficient_weekly_history: "not enough weekly data to test for stability",
  sign_flip: "the effect reversed direction in a recent week",
  unstable: "the effect was not stable week over week",
};

function DriverFindings({ dm }) {
  const T = window.TRACKER;
  const platName = (p) => (T.PLATFORMS[p] || {}).name || p;
  const a = dm.analysis || {};
  const mc = dm.multiple_comparisons || {};
  const mth = dm.methodology || {};

  const byPlatform = {};
  (dm.findings || []).forEach((f) => { (byPlatform[f.platform] = byPlatform[f.platform] || []).push(f); });
  const platforms = Object.keys(byPlatform).sort();

  const hidden = dm.hidden || { count: 0, by_reason: {} };
  const hiddenParts = Object.entries(hidden.by_reason || {})
    .map(([k, n]) => `${n} because ${HIDDEN_COPY[k] || k}`);

  return (
    <div className="card" style={{ padding: 20 }}>
      {/* The honesty frame. The disclaimer and the standing confounders are RENDERED
          FROM THE PAYLOAD (web/drivers.py DISCLAIMER / STANDING_CONFOUNDERS) rather
          than restated here — one source of truth, so the copy cannot drift away
          from what the engine actually enforces. */}
      <div className="dm-frame">
        <div className="dm-frame-title">Correlational — not causal, not a recommendation</div>
        <div className="dm-frame-body">
          {dm.disclaimer}
          <ul className="dm-frame-list">
            {(dm.confounders || []).map((c, i) => <li key={i}>{c}</li>)}
            <li>
              A finding appears only if it clears the sample floor, survives a{" "}
              <b>{Math.round((mc.fdr_q || 0.05) * 100)}% false-discovery-rate correction</b> across all{" "}
              {mc.tests_run} contrasts tested ({mc.method}), <i>and</i> holds the same direction in at
              least {a.stability_min_agree} of the last {a.stability_weeks} completed weeks.
            </li>
            <li>The model reads content properties only — <b>never editors, never people</b>.</li>
            <li>
              Each “Try …” line is the same association reframed as an experiment you could run —{" "}
              <b>worth testing, not a directive</b>. Only levers the team actually controls (caption
              shape, posting window) are suggested; the numbers beside each one are what was observed,
              never a prediction of what the test will do.
            </li>
          </ul>
          {/* Methodology — the "why these aren't handle-size artifacts" argument,
              rendered from the payload (web/drivers.py METHODOLOGY) so a teammate
              can follow it without opening the code. */}
          {mth.steps && (
            <details className="dm-method">
              <summary>{mth.headline}</summary>
              <ol>{mth.steps.map((s, i) => <li key={i}>{s}</li>)}</ol>
            </details>
          )}
        </div>
      </div>

      {platforms.length === 0 && (
        <div className="dm-empty">
          <b>No finding cleared the bar.</b><br />
          Over {a.weeks} weeks and {fmtFull(a.posts_considered || 0)} posts, nothing was both statistically
          distinguishable from noise and stable week over week. That is a real result, not a failure —
          the panel would rather show nothing than a finding that flips next week.
        </div>
      )}

      {platforms.map((p) => (
        <div key={p}>
          <div className="dm-plat">{platName(p)}</div>
          <div className="dm-grid">
            {byPlatform[p].map((f) => <DriverCard key={f.id} f={f} exNote={dm.examples_note} />)}
          </div>
        </div>
      ))}

      {hidden.count > 0 && (
        <div className="dm-hidden">
          <b>Not shown: {hidden.count} candidate findings.</b>{" "}
          {hiddenParts.join(", ")}. They are suppressed rather than shown with a caveat — a weak finding
          on screen outranks its own footnote.
        </div>
      )}

      {(dm.distribution || []).map((d) => <DistributionBlock key={d.platform + d.kind} d={d} platName={platName} />)}
      {(dm.distribution_suppressed || []).map((d) => (
        <div className="dm-hidden" key={d.platform + d.kind}>
          <b>{platName(d.platform)} {d.kind} hidden.</b> Only {pct(d.coverage.pct)} of {platName(d.platform)} posts
          carry it ({fmtFull(d.coverage.posts_with_feature)} of {fmtFull(d.coverage.posts_total)}) — a median over
          that slice would read as a fact about the whole platform.
        </div>
      ))}

      {/* Deliberately does NOT restate the readiness-gate count. That figure divides a
          date-windowed numerator (linked_items) by an all-time denominator
          (content_count), so it only reads correctly at "all time" — quoting it here
          would put a number on screen that changes with a filter it doesn't describe. */}
      <div className="dm-gates">
        Analysis window {a.start} → {a.end} ({a.weeks} completed Sun–Sat weeks,{" "}
        {fmtFull(a.posts_considered || 0)} posts). Pooled across handles by{" "}
        <span className="dm-pooling" title={mth.short || undefined}>{dm.pooling}</span>.{" "}
        Metric: {dm.metric_rule}.
      </div>
    </div>
  );
}

function DriverCard({ f, exNote }) {
  const up = f.direction === "higher";
  const deltaPct = Math.round(Math.abs(f.factor - 1) * 100);
  const [lo, hi] = f.ci || [1, 1];
  const confounders = f.confounders || [];
  const ciLo = Math.round((lo - 1) * 100);
  const ciHi = Math.round((hi - 1) * 100);
  const confWord = f.confidence === 3 ? "Higher" : f.confidence === 2 ? "Moderate" : "Low";

  return (
    <div className="card dm-card">
      {/* The testable framing leads (server-derived, one-to-one with the claim);
          the observed fact, interval, and confounders stay intact right below —
          the suggestion never replaces the evidence, it fronts it. */}
      {f.suggestion && (
        <div className="dm-try">
          <span className="adv-badge">SUGGESTION</span>
          <div className="dm-try-text">{f.suggestion} <span className="adv-tail">→ you decide</span></div>
        </div>
      )}
      <div className="dm-top">
        <div className={"dm-stat " + (up ? "up" : "down")}>{up ? "+" : "−"}{deltaPct}%</div>
        <div style={{ flex: 1 }}>
          <div className="dm-claim">{f.claim}</div>
          <div className="dm-meta">
            <span className="conf-dots">
              {[0, 1, 2].map((d) => <span key={d} className={"conf-dot" + (d < f.confidence ? " on" : "")} />)}
            </span>
            {confWord} confidence
            <span>· {fmtFull(f.n_level)} of {fmtFull(f.n_posts)} posts</span>
            <span>· {f.n_cohorts} handles</span>
          </div>
          <div className="dm-meta">
            <span className="dm-ci" title="95% interval on the pooled effect, carrying the spread between handles.">
              range {ciLo > 0 ? "+" : ""}{ciLo}% to {ciHi > 0 ? "+" : ""}{ciHi}%
            </span>
            <span className="dm-stable">· held {f.weeks_agree} of {f.weeks_total} weeks</span>
          </div>
          <div className="dm-conf-tags">
            <span className="dm-tag corr">Correlational</span>
            <span className="dm-tag">{f.metric}</span>
            <span className="dm-tag">{Math.round(f.cohort_agreement * 100)}% of handles agree</span>
          </div>
        </div>
      </div>
      <details className="dm-confound">
        <summary>What this does not control for ({confounders.length})</summary>
        <ul>{confounders.map((c, i) => <li key={i}>{c}</li>)}</ul>
        <ul><li style={{ opacity: 0.85 }}>{f.basis}</li></ul>
      </details>
      {f.examples && <DriverExamples f={f} note={exNote} />}
    </div>
  );
}

/* "See the posts" — the finding anchored to the real posts on each side of its
   comparison (drawn server-side, contributing cohorts only). Honesty through
   usefulness: a human can instantly spot "those are all one campaign", which no
   sample floor can. Thumbnails render only where a cached Review-Queue image
   exists (sparse, FB/IG match candidates); everything else is text-only. */
function DriverExamples({ f, note }) {
  const ex = f.examples || {};
  const count = (ex.level || []).length + (ex.rest || []).length;
  if (!count) return null;

  const post = (p) => {
    const href = safeHref(p.permalink);
    const Row = href ? "a" : "div";
    return (
      <Row key={p.post_id} className="dm-ex-row"
        {...(href ? { href, target: "_blank", rel: "noopener noreferrer" } : {})}>
        {/* No loading="lazy": inside a collapsed <details> the lazy heuristics
            never fire reliably. It's a handful of 36px thumbs — load them. */}
        {p.thumbnail && (
          <img className="dm-ex-thumb" src={p.thumbnail} alt=""
            onError={(e) => { e.currentTarget.style.display = "none"; }} />
        )}
        <span className="dm-ex-main">
          <span className="dm-ex-cap">{p.caption || "(no caption)"}</span>
          <span className="dm-ex-meta">@{p.handle} · {p.published_on} · {fmtNum(p.metric)} {p.metric_name}{href ? " · open ↗" : ""}</span>
        </span>
      </Row>
    );
  };

  const side = (label, posts) => (
    <div className="dm-ex-side">
      <div className="dm-ex-head">{label}</div>
      {(posts || []).map(post)}
      {!(posts || []).length && <div className="dm-ex-empty">No exemplar carried forward for this side.</div>}
    </div>
  );

  return (
    <details className="dm-examples">
      <summary>See the posts ({count})</summary>
      {note && <div className="dm-ex-note">{note}</div>}
      <div className="dm-ex-grid">
        {side(`Posts ${f.level_label}`, ex.level)}
        {side("Comparable posts — same handles, same formats", ex.rest)}
      </div>
    </details>
  );
}

/* A.I.R. delivery mix. Deliberately NOT a finding: it carries no confidence dot,
   no effect size, and no ranking — it is the platform's own distribution of the
   reach we already counted, an outcome rather than a property of the creative.
   Rendered as the server's WRITTEN one-line insight (same medians, stated with
   their meaning) rather than a bar chart — a chart made this non-lever context
   look like a finding to act on. The full per-source medians stay one hover away. */
function DistributionBlock({ d, platName }) {
  const mixTip = (d.shares || [])
    .map((s) => `${s.source} ${pct(s.median_share)}`).join(" · ");
  return (
    <div className="dm-dist">
      <div className="dm-dist-head">{d.label} — {platName(d.platform)}</div>
      {d.insight && (
        <div className="dm-dist-insight" title={mixTip ? `Median per-post shares: ${mixTip}` : undefined}>
          {d.insight}
        </div>
      )}
      <div className="dm-dist-note">
        {d.note} Covers {pct(d.coverage.pct)} of {platName(d.platform)} posts in range
        ({fmtFull(d.coverage.posts_with_feature)} of {fmtFull(d.coverage.posts_total)}).
      </div>
    </div>
  );
}

/* ---- Layer 1 fact row — content identity: the post is recognizable by what
   it SAYS (cleaned caption), not who posted it (it's all Founder's handles).
   Cohort size moved off the visible copy into the badge tooltip, so the
   honesty survives for the curious. ---- */
const plural = (w) => (w.endsWith("y") ? w.slice(0, -1) + "ies" : w + "s");

/* A scoreboard row. It used to be selectable, because selecting it drove the
   static advisory panel beside it; that panel is retired, so the row carries
   its own "open post" link and nothing else. */
function ReachRow({ r, T }) {
  const platName = (T.PLATFORMS[r.platform] || {}).name || r.platform;
  const fmt = prettyFmt(T, r.post_format);
  const cap = r.display_title;
  const badgeTip = r.low_signal
    ? `rank ${r.rank_in_cohort} of ${fmtFull(r.cohort_n)} ${platName} ${plural(fmt)} in this range`
    : `top ${r.top_pct}% of ${fmtFull(r.cohort_n)} ${platName} ${plural(fmt)} in this range`;
  return (
    <div className={"reach-row" + (r.low_signal ? " low" : "")}>
      <div className="reach-rank" title={badgeTip} style={{ cursor: "help" }}>
        {r.low_signal ? "—" : `top ${r.top_pct}%`}
      </div>
      <div className="reach-main">
        <div className="reach-title" title={cap || undefined}
          style={{ display: "block", whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
          {cap || `${fmt} · @${r.handle}`}
        </div>
        <div className="handle-meta">{fmt} · @{r.handle} · {platName}</div>
        <div className="reach-sub">
          reached <b>{fmtNum(r.value)} {r.metric}</b>
          {r.low_signal && <span className="reach-lowtag">low-signal cohort — reach barely separates here</span>}
        </div>
      </div>
      {safeHref(r.permalink) && (
        <a className="open-link" style={{ flex: "0 0 auto", alignSelf: "center" }}
          href={safeHref(r.permalink)} target="_blank" rel="noreferrer">open post ↗</a>
      )}
    </div>
  );
}

function prettyFmt(T, f) {
  return (T.FORMATS[f] || {}).label || String(f || "").replace(/^[A-Z]+_/, "").replace(/_/g, " ").toLowerCase() || "post";
}

function buildPatterns(T, posts) {
  // Correlational format-level descriptive cards from the capped leaderboard.
  const out = [];
  const seg = (fn) => posts.filter(fn);
  const avg = (arr, k) => (arr.length ? arr.reduce((s, p) => s + (p[k] || 0), 0) / arr.length : 0);
  const thText = seg((p) => p.platform === "threads");
  if (thText.length >= 6) {
    out.push({ stat: fmtNum(avg(thText, "impressions")), claim: "Threads posts average meaningful impressions — non-video over-indexes here, so rank it by impressions not views.", conf: 2, n: thText.length });
  }
  const ytShort = seg((p) => p.format === "YOUTUBE_SHORT");
  const ytLong = seg((p) => p.format === "YOUTUBE_VIDEO");
  if (ytShort.length >= 5 && ytLong.length >= 4) {
    const r = avg(ytShort, "views") / Math.max(avg(ytLong, "views"), 1);
    out.push({ stat: r.toFixed(1) + "×", claim: "YouTube Shorts average more views per post than long-form — but watch-time isn't captured here, so this is reach, not value.", conf: 2, n: ytShort.length + ytLong.length });
  }
  const igReel = seg((p) => p.format === "INSTAGRAM_REEL");
  if (igReel.length >= 6) {
    out.push({ stat: fmtNum(avg(igReel, "views")), claim: "Instagram Reels carry the bulk of video views in range — the main pipeline's highest-reach format.", conf: 2, n: igReel.length });
  }
  const alt = seg((p) => p.tier === "alt");
  if (alt.length >= 6) {
    out.push({ stat: fmtNum(avg(alt, "impressions")), claim: "The alt / clipping network's published posts average solid impressions — read these as early reach signal.", conf: 1, n: alt.length });
  }
  return out;
}

/* ============================================================
   ReformatHeadline — the Insights headline capability (Track B, grounded).

   Pick a top leaderboard post; one Gemini pass over its ACTUAL published media
   returns why it worked + reformat proposals for the platforms it hasn't run
   on. The pipeline already enforces the scope (lineage = the already-ran list;
   X/Threads excluded as targets), so this layer is purely the picker + panel.
   Read-only insight: "Draft reformat ticket" routes through the existing Create
   Ticket confirm-before-write flow inside AnalyzeBlock; nothing auto-writes.
   ============================================================ */
const RF_PLAT = (T, p) => (T.PLATFORMS[p] || {}).name || p || "—";
const rfDate = (iso) => (iso ? new Date(iso).toLocaleDateString("en-US", { month: "short", day: "numeric" }) : "");
const rfNum = (n) => (n == null ? "—" : n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : n >= 1e3 ? Math.round(n / 1e3) + "K" : String(n));

/* The performance line the analyze prompt receives as context (display facts). */
function rfContext(r) {
  return `ranked #${r.rank} in the current window — ${rfNum(r.value)} ${r.metric_name}`;
}

/* Ticket linkage as a plain factual line (the analyze pipeline re-derives the
   already-ran lineage server-side; this is just honest display context). */
function rfLineage(T, r) {
  const title = (T.postTitle || {})[r.post_id];
  return title ? `Ticket: ${title}` : "Not linked to a ticket yet";
}

function ReformatHeadline() {
  const { filters } = window.useApp();
  const T = window.TRACKER;
  const caps = T.analyzeCaps || {};
  const [selId, setSelId] = useState(null);

  // Winners = the leaderboard's top posts in the active window (already loaded
  // as T.POSTS, server-ranked format-aware). Honors the global platform pill.
  const plat = filters.platform && filters.platform !== "all" ? filters.platform : null;
  const winners = useMemo(() => window.topWinners(T, plat), [T.POSTS, plat]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { setSelId(winners[0] ? winners[0].post_id : null); }, [plat]); // eslint-disable-line react-hooks/exhaustive-deps

  const sel = winners.find((w) => w.post_id === selId) || winners[0] || null;

  // What THIS deployment can retrieve for the selected winner — proactive, so an
  // IG winner says "needs the Meta token here" instead of failing on click.
  const ownPlat = sel ? (sel.platform || "").toLowerCase() : null;
  let unavailable = null;
  if (sel) {
    if (caps.vertex === false) {
      unavailable = { reason: "no_vertex", note: "Reformat isn't configured on this deployment." };
    } else if (ownPlat === "instagram" && caps.instagram === false) {
      unavailable = { reason: "no_token", note: "This Instagram winner can't be reformatted on this deployment yet." };
    } else if (ownPlat === "facebook" && caps.facebook === false) {
      unavailable = { reason: "no_token", note: "This Facebook winner can't be reformatted on this deployment yet." };
    }
  }

  return (
    <>
      <div className="section-head" style={{ marginTop: 10 }}>
        <div className="section-title">Reformat a winner
          <span className="st-count">grounded · the actual media</span>
        </div>
      </div>
      <p className="frame-line">
        One Gemini pass over the winner’s real published media — why it worked, then reformat
        proposals (with cut-ready timestamps) for the platforms it hasn’t run on. X and Threads
        are out of scope. You review and draft the ticket; the model never writes.
      </p>

      {caps.instagram === false && (
        <div className="rf-deploy-note">
          <span>On this deployment, reformat runs on <b>YouTube</b> winners today. Instagram and
          Facebook winners need the Meta media token promoted here — they’ll say so when opened.</span>
        </div>
      )}

      {winners.length === 0 && (
        <div className="rf-empty">
          No top posts {plat ? `on ${RF_PLAT(T, plat)} ` : ""}in this window. Reformat anchors on
          the leaderboard — the window's best-performing posts surface here to repurpose.
        </div>
      )}

      {winners.length > 0 && (
        <div className="rf-grid">
          <div className="rf-winners">
            {winners.map((w) => {
              const wp = (w.platform || "").toLowerCase();
              const muted = (wp === "instagram" && caps.instagram === false) ||
                            (wp === "facebook" && caps.facebook === false);
              return (
                <button key={w.post_id}
                  className={"rf-win" + (sel && w.post_id === sel.post_id ? " sel" : "") + (muted ? " muted" : "")}
                  onClick={() => setSelId(w.post_id)}
                  title={muted ? `${RF_PLAT(T, w.platform)} media isn’t retrievable on this deployment yet` : undefined}>
                  <span className="rf-win-x">#{w.rank}</span>
                  <span className="rf-win-main">
                    <span className="rf-win-title">{w.caption || "(no caption)"}</span>
                    <span className="rf-win-meta">{RF_PLAT(T, w.platform)} · {prettyFmt(T, w.format)} · {rfDate(w.published_at)}</span>
                  </span>
                </button>
              );
            })}
          </div>

          {sel && (
            <aside className="rf-panel">
              <div className="rf-id">
                <div className="rf-id-title">{sel.caption || "(no caption)"}</div>
                <div className="rf-id-meta">
                  <span className="rf-id-x">#{sel.rank}</span>
                  {RF_PLAT(T, sel.platform)} · {prettyFmt(T, sel.format)} · {rfDate(sel.published_at)}
                </div>
                <div className="rf-id-foot">
                  <span className="rf-id-lineage">{rfLineage(T, sel)}</span>
                  {safeHref(sel.permalink) && (
                    <a className="open-link" href={safeHref(sel.permalink)} target="_blank" rel="noreferrer">view post ↗</a>
                  )}
                </div>
              </div>
              <AnalyzeBlock
                key={sel.post_id}
                post={sel}
                context={rfContext(sel)}
                autoload
                unavailable={unavailable}
                cta="Reformat for another platform →"
                hint="One Gemini pass over the actual published media — why it worked, plus cut-ready reformat proposals for platforms it hasn’t run on. ~30–60s, about a cent. Cached after the first run." />
            </aside>
          )}
        </div>
      )}
    </>
  );
}

Object.assign(window, { InsightsScreen });
