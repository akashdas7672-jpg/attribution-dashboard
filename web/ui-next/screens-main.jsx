/* ============================================================
   screens-main.jsx — Overview (hero), Editor Impact Tracker, Channels
   ============================================================ */
const { useState, useEffect, useRef, useMemo } = React;

/* ---- shared filter bar (platform / format / tier / replies) ---- */
/* Act-now plays chip — Overview's one-line pointer to the Ideas brief. Fresh
   plays on a LITERALLY spiking/building trend only (the server decides);
   platform-badged so owners self-select. Renders nothing when there are none —
   an empty urgency strip trains people to ignore a full one. In-app only. */
function ActNowOverviewChip() {
  const T = window.TRACKER;
  const { navigate } = window.useApp();
  const [rows, setRows] = useState(null);
  useEffect(() => {
    let live = true;
    // scope=act_now: the chip's slice only — never the full brief payload.
    T.fetchPlays("act_now").then((d) => { if (live) setRows((d && d.act_now) || []); })
      .catch(() => { if (live) setRows([]); });
    return () => { live = false; };
  }, []); // eslint-disable-line react-hooks/exhaustive-deps
  if (!rows || !rows.length) return null;
  return (
    <button className="actnow-overview" onClick={() => navigate({ screen: "insights", tab: "ideas" })}
      title="Fresh plays on a rising trend — the full brief lives on Insights → Ideas">
      <span className="actnow-flag">ACT NOW</span>
      <span className="actnow-ov-text">
        {rows.length} play{rows.length === 1 ? "" : "s"} on a rising trend
      </span>
      {rows.slice(0, 4).map((p) => (
        <span key={p.trend_id} className="actnow-ov-item">
          {(p.platforms || []).map((pl) => <PlatformIcon key={pl} platform={pl} size={14} />)}
          <span className="actnow-ov-name">{p.trend_name || p.trend_id}</span>
        </span>
      ))}
      <span className="actnow-ov-go">Ideas →</span>
    </button>
  );
}

function FilterBar({ show = {} }) {
  const { filters, setFilters } = window.useApp();
  const T = window.TRACKER;
  const platforms = ["all", ...Object.keys(T.PLATFORMS)];
  return (
    <div className="filterbar">
      {show.platform !== false && (
        <div className="pillgroup">
          {platforms.map((p) => (
            <button key={p} className={"pill" + (filters.platform === p ? " active" : "")}
              onClick={() => setFilters({ platform: p })}>
              {p !== "all" && <PlatformIcon platform={p} size={15} />}
              {p === "all" ? "All platforms" : T.PLATFORMS[p].name}
            </button>
          ))}
        </div>
      )}
      {show.format && (
        <div className="pillgroup">
          {[["all", "All formats"], ["video", "Video"], ["nonvideo", "Non-video"]].map(([v, l]) => (
            <button key={v} className={"pill" + (filters.format === v ? " active" : "")}
              onClick={() => setFilters({ format: v })}>{l}</button>
          ))}
        </div>
      )}
      {show.portfolio && <PortfolioPicker />}
      {show.tier && (
        <div className="pillgroup">
          {/* Labels come from lib.jsx TIER_META (A.I.R.'s own brand names), never
              restated here — that is how "Int'l" survived next to A.I.R.'s
              "FV International" for as long as it did. */}
          {[["all", "All brands"], ["founder_main", tierLabel("founder_main")], ["video_experience", tierLabel("video_experience")], ["international", tierLabel("international")], ["alt", tierLabel("alt")]].map(([v, l]) => (
            <button key={v} className={"pill" + (filters.tier === v ? " active" : "")}
              onClick={() => setFilters({ tier: v })}>{l}</button>
          ))}
        </div>
      )}
      {show.replies && (
        <button className={"toggle-chip" + (filters.includeReplies ? " on" : "")}
          onClick={() => setFilters({ includeReplies: !filters.includeReplies })}>
          <span className="tg" /> Include replies & quote-RTs
        </button>
      )}
    </div>
  );
}

/* ---- previous-period delta from /api/split (current window vs the one before it) ---- */
// The mock recomputed deltas from a local post array; the real totals come from
// /api/split, fetched twice (current + previous window) by the data layer.
function splitDelta(tierKey, key) {
  const T = window.TRACKER;
  const cur = T.split && T.split.tiers && T.split.tiers[tierKey];
  const prev = T.splitPrev && T.splitPrev.tiers && T.splitPrev.tiers[tierKey];
  if (!cur || !prev || !prev[key]) return null; // no prior window (e.g. all-time) or empty
  const d = Math.round(((cur[key] - prev[key]) / prev[key]) * 100);
  if (Math.abs(d) > 500) return null;
  return d;
}

/* ===================== OVERVIEW ===================== */
function OverviewScreen() {
  const { filters, navigate, loading } = window.useApp();
  const T = window.TRACKER;
  const posts = T.filterPosts(T.POSTS, filters);

  // Summary cards use the TRUE main/alt totals from /api/split — the leaderboard
  // (T.POSTS) is capped at 200 rows, so summing it client-side would undercount.
  const sp = T.split || { main: {}, alt: {} };
  const totalPosts = (sp.main.posts || 0) + (sp.alt.posts || 0);

  // what-changed (deterministic, last-7-days lens within range). The leaderboard
  // (T.POSTS) is server-scoped to the active platform, but it lands AFTER the filter
  // change — so the memo must also key on the store's data version, or it would serve
  // the pre-refetch (stale, effectively global) value when you switch platforms.
  const dataVersion = T.getSnapshot().version;
  const changes = useMemo(() => buildWhatChanged(T, filters), [filters.from, filters.to, filters.platform, dataVersion]);

  // Hunt surprise: the best-performing NON-VIDEO post, ranked on the one metric.
  // This sorted by `impressions`, which A.I.R. mirrors only on LI/X and leaves 0
  // elsewhere — so on Facebook/Instagram/TikTok/YouTube every candidate tied at 0
  // and the "surprise" was whichever row happened to sort first. Ranking on views
  // makes it an actual finding. It is only worth surfacing if it would hold its
  // own against video, so it must clear the median video post in range.
  const surprise = useMemo(() => {
    const vids = posts.filter((p) => p.isVideo && !p.noise).map((p) => p.views || 0).sort((a, b) => a - b);
    if (!vids.length) return null;
    const medVid = vids[Math.floor(vids.length / 2)];
    const nv = posts.filter((p) => !p.isVideo && !p.noise)
      .sort((a, b) => (b.views || 0) - (a.views || 0))[0];
    return nv && (nv.views || 0) > medVid ? nv : null;
  }, [posts]);

  // top performers preview
  const ranked = posts;   // TopPerformers sorts and paginates

  return (
    <div className="page">
      <div className="page-head" style={{ position: "relative" }}>
        <div className="eyebrow">What's working right now</div>
        <h1 className="page-title">Overview</h1>
        <SyncControl />
      </div>

      <FilterBar show={{ platform: true, portfolio: true }} />

      {/* what changed */}
      <div className="section-head" style={{ margin: "6px 0 12px" }}>
        <div className="section-title">Live post highlights
          <span className="st-count">live</span>
        </div>
      </div>
      <div className="changed-strip">
        {loading ? (
          <div className="reach-skeleton">Checking what moved since your last look…</div>
        ) : changes.map((c, i) => (
          <div key={i} className="changed-card" onClick={c.onClick}>
            <div className="changed-kicker" style={{ color: c.color }}>
              <span className="changed-ico" style={{ background: c.soft, color: c.color }}>{c.icon}</span>
              {c.kicker}
            </div>
            <div className="changed-title">{c.title}</div>
            <div className="changed-detail">{c.detail}</div>
          </div>
        ))}
      </div>

      {/* Act-now plays — compact, platform-badged, self-selecting (approved
          placement: rides the "what changed" area, renders nothing when empty). */}
      <ActNowOverviewChip />

      {/* A/B Overview split grid — View A: measured handles (A.I.R.) · View B: ClickUp pipeline */}
      <OverviewSplitGrid filters={filters} />

      {/* hunt + top performers */}
      <div className="section-head">
        <div className="section-title">Today's hunt</div>
      </div>
      {surprise && (
        <div className="card" style={{ padding: 20, display: "flex", gap: 18, alignItems: "center", cursor: "pointer" }}
          onClick={() => navigate({ screen: "detail", postId: surprise.id })}>
          <div className="monogram monogram-magenta" style={{ width: 52, height: 52, fontSize: 20 }}>!</div>
          <div style={{ flex: 1 }}>
            <div style={{ fontSize: 12, fontWeight: 700, letterSpacing: ".06em", textTransform: "uppercase", color: "var(--magenta)" }}>Reward of the hunt</div>
            <div style={{ fontWeight: 700, fontSize: 16, marginTop: 5 }}>A {((T.FORMATS[surprise.format] || {}).label || surprise.format || "non-video").toLowerCase()} post is out-reaching video — {postLabel(surprise)}</div>
            <div style={{ fontSize: 13, color: "var(--ink-2)", marginTop: 4 }}>
              {fmtNum(surprise.views)} views on @{T.handleById(surprise.handleId).handle} · {(T.PLATFORMS[surprise.platform] || {}).name || surprise.platform} · beating the median video post in range.
            </div>
          </div>
          <span className="open-link">Open →</span>
        </div>
      )}

      <TopPerformers posts={ranked} totalPosts={totalPosts} />

      <TeamActivity />
    </div>
  );
}

/* ---- Team activity — who's actually using the app. Small, not surveillance:
   logins + a throttled last-seen heartbeat + the four action counters, seeded
   from the audit trails. Hidden entirely while the table is empty. ---- */
function TeamActivity() {
  const T = window.TRACKER;
  const [rows, setRows] = useState(null);
  useEffect(() => {
    let live = true;
    T.usage().then((d) => live && setRows(d.rows || [])).catch(() => live && setRows([]));
    return () => { live = false; };
  }, []);
  if (!rows || !rows.length) return null;
  const counts = (r) => [
    r.tickets_created && `${r.tickets_created} ticket${r.tickets_created === 1 ? "" : "s"}`,
    r.accepts && `${r.accepts} accept${r.accepts === 1 ? "" : "s"}`,
    r.dismissals && `${r.dismissals} dismissal${r.dismissals === 1 ? "" : "s"}`,
    r.syncs && `${r.syncs} sync${r.syncs === 1 ? "" : "s"}`,
  ].filter(Boolean).join(" · ");
  return (
    <>
      <div className="section-head" style={{ marginTop: 26 }}>
        <div className="section-title">Team activity <span className="st-count">from logins & audit trails</span></div>
      </div>
      <div className="card" style={{ padding: "6px 0" }}>
        {rows.map((r) => (
          <div key={r.email} className="ta-row">
            <Monogram name={(r.email || "?").split("@")[0].replace(/[._]/g, " ")} size={32} tone="ink" />
            <div style={{ flex: 1, minWidth: 0 }}>
              <div className="ta-who">{(r.email || "").split("@")[0]}</div>
              <div className="handle-meta">{counts(r) || "signed in — no actions yet"}</div>
            </div>
            <div className="ta-seen" title={`first seen ${r.first_seen || "—"} · ${r.login_count} login${r.login_count === 1 ? "" : "s"}`}>
              active {relTime(Date.parse(r.last_seen))}
            </div>
          </div>
        ))}
      </div>
    </>
  );
}

/* ---- A.I.R. PORTFOLIO PICKER ----
   A.I.R.'s hierarchy is Portfolio -> Brand -> Handle and Pulse adopts it whole.
   Every portfolio A.I.R. tracks is INGESTED (ingest/air_replica), so this is a
   selection and never a wait: ticking "Willow Market" re-queries, it does not
   backfill. Defaults to FounderHQ alone, which is what the server reports in
   /api/filters.portfolio_default.

   It replaces a setup where Willow Market handles had no portfolio at all and
   were counted inside FounderHQ as "alt" — the same posts in the wrong brand, with
   no control to separate them. */
function PortfolioPicker() {
  const { filters, setFilters } = window.useApp();
  const T = window.TRACKER;
  const all = T.PORTFOLIOS || [];
  const [open, setOpen] = useState(false);
  const ref = useRef(null);
  useEffect(() => {
    if (!open) return undefined;
    const away = (e) => { if (ref.current && !ref.current.contains(e.target)) setOpen(false); };
    document.addEventListener("mousedown", away);
    return () => document.removeEventListener("mousedown", away);
  }, [open]);
  if (!all.length) return null;

  const sel = Array.isArray(filters.portfolios) ? filters.portfolios : [];
  const toggle = (name) => {
    const next = sel.includes(name) ? sel.filter((n) => n !== name) : [...sel, name];
    // Never leave the dashboard with nothing selected — an empty board is not a
    // filter state anyone chose. Unticking the last one restores the default.
    setFilters({ portfolios: next.length ? next : (T.portfolioDefault || [name]) });
  };
  const label = sel.length === 0 ? "All portfolios"
    : sel.length === 1 ? sel[0]
    : sel.length === all.length ? "All portfolios"
    : `${sel.length} portfolios`;

  return (
    <div className="pf-pick" ref={ref}>
      <button className={"pill pf-pick-btn" + (open ? " active" : "")}
        aria-haspopup="true" aria-expanded={open} onClick={() => setOpen((o) => !o)}
        title="Which A.I.R. portfolios these views cover. Every portfolio is already loaded — this only changes what is shown.">
        {label}<span className="pf-caret" aria-hidden="true"> ▾</span>
      </button>
      {open && (
        <div className="pf-menu" role="group" aria-label="A.I.R. portfolios">
          {all.map((pf) => {
            const on = sel.includes(pf.name);
            return (
              <label key={pf.name} className={"pf-row" + (pf.in_data ? "" : " pf-empty")}
                title={pf.in_data ? "" : "A.I.R. has this portfolio but no posts for it have been ingested yet."}>
                <input type="checkbox" checked={on} onChange={() => toggle(pf.name)} />
                <span className="pf-name">{pf.name}</span>
                <span className="pf-brands">{(pf.brands || []).length} brand{(pf.brands || []).length === 1 ? "" : "s"}</span>
              </label>
            );
          })}
          <div className="pf-foot">
            From A.I.R.'s portfolio list. All are loaded; this filters the view.
          </div>
        </div>
      )}
    </div>
  );
}

/* ---- A/B Overview ----
   An A/B toggle over two lenses on the operation:
     View A — Brands       : published reach by A.I.R. BRAND (the live /api/split
              segment), a four-column grid x Posts / Views. The four columns ARE
              A.I.R.'s four FounderHQ-portfolio brands; see TIER_COLS below.
     View B — ClickUp pipeline: a production-HYGIENE panel — the funnel by status plus
              the headline "% of completed tickets with a Live Link". Counts + coverage,
              NOT performance metrics (that's View A's / the editor tracker's job). */
function OverviewSplitGrid({ filters }) {
  const [view, setView] = useState("brands");
  const isPipe = view === "pipeline";
  return (
    <div className="ab-block">
      <div className="ab-head">
        <div className="ab-toggle" role="tablist" aria-label="Overview lens">
          {[["brands", "A", "Brands"], ["pipeline", "B", "ClickUp pipeline"]].map(([v, ab, l]) => (
            <button key={v} role="tab" aria-selected={view === v}
              className={"ab-tab" + (view === v ? " active" : "")} onClick={() => setView(v)}>
              <span className="ab-tab-ab">{ab}</span>{l}
            </button>
          ))}
        </div>
        {isPipe && (
          <p className="ab-caption">
            Production-pipeline health from ClickUp — what's in flight and how clean it is. The whole pipeline, not scoped by platform or date.
          </p>
        )}
      </div>
      {isPipe ? <PipelineHygiene /> : <BrandSplitGrid filters={filters} />}
    </div>
  );
}

/* View A — reach by A.I.R. BRAND: four brands x {Posts, Views}.
   The four columns are A.I.R.'s four FounderHQ-portfolio brands, one for one
   (web/handles.AIR_BRAND_IDS): FounderHQ(TM) 8170, FV Video Experience 8167,
   FV International 8168, FV Unofficial 8169. /api/split classifies each channel
   by the brand A.I.R. recorded for its handle, so a column here and A.I.R.'s own
   brand view count the same accounts.

   ONE metric row for reach, not two. `total_views` is EFFECTIVE views
   (web/effective.py): a static post contributes its impressions. On Facebook,
   Instagram, TikTok and YouTube A.I.R. does not populate impressions at all, and
   on X and LinkedIn impressions IS the view number — so the separate Impressions
   row restated this one or restated zero on every platform. */
const TIER_COLS = [
  { key: "founder_main",        cls: "ab-c-main" },
  { key: "video_experience", cls: "ab-c-video" },
  { key: "international",    cls: "ab-c-intl" },
  { key: "alt",              cls: "ab-c-alt" },
].map((c) => ({ ...c, label: tierLabel(c.key) }));   // A.I.R.'s names, one source
/* Columns = the BRANDS actually present in the answer, each labelled with its
   own name and portfolio. Used whenever the selection is not FounderHQ alone,
   because the four-tier axis is FounderHQ's and does not describe anyone else. */
function PortfolioBrandGrid({ split }) {
  const brands = split.brands || {};
  const cols = Object.entries(brands)
    .sort((a, b) => (b[1].total_views || 0) - (a[1].total_views || 0))
    .slice(0, 6);
  if (!cols.length) return <div className="hyg-empty">No posts in this selection.</div>;
  const metrics = [
    { label: "Posts", cell: (b) => ({ val: fmtFull(b.posts || 0), sub: `${fmtFull(b.handles || 0)} channel${(b.handles || 0) === 1 ? "" : "s"}` }) },
    { label: "Views", info: "views", cell: (b) => ({ val: fmtNum(b.total_views || 0) }) },
  ];
  return (
    <div className="ab-grid" style={{ gridTemplateColumns: `minmax(90px,.7fr) repeat(${cols.length}, minmax(0,1fr))` }}>
      <div className="ab-corner" aria-hidden="true" />
      {cols.map(([name, b]) => (
        <div key={name} className="ab-colhead ab-c-other" title={b.portfolio || ""}>
          <span className="ab-dot" />{name}
        </div>
      ))}
      {metrics.map((m) => (
        <React.Fragment key={m.label}>
          <div className="ab-rowlabel">{m.label}{m.info && <MetricInfo metric={m.info} label={m.label} />}</div>
          {cols.map(([name, b]) => {
            const c = m.cell(b);
            return (
              <div key={name} className="ab-cell ab-c-other">
                <div className="ab-val">{c.val}</div>
                {c.sub && <div className="ab-sub">{c.sub}</div>}
              </div>
            );
          })}
        </React.Fragment>
      ))}
    </div>
  );
}

function BrandSplitGrid({ filters }) {
  const T = window.TRACKER;
  const split = T.split || {};
  const sel = Array.isArray(filters.portfolios) ? filters.portfolios : [];
  // FounderHQ alone -> its four brands, the historic columns. Any other selection
  // -> that selection's OWN brands, read from /api/split.brands. Rendering
  // another portfolio under FounderHQ's four labels is the contamination this
  // avoids; "Other portfolio" is a bucket, not a report.
  const gvOnly = sel.length === 1 && sel[0] === "FounderHQ";
  if (!gvOnly) return <PortfolioBrandGrid split={split} />;
  const tiers = split.tiers || {};
  const chip = (d) => d == null ? null
    : <span className={"ab-delta " + (d >= 0 ? "up" : "down")}>{d >= 0 ? "▲" : "▼"} {Math.abs(d)}%</span>;
  const metrics = [
    { label: "Posts", cell: (b) => ({ val: fmtFull(b.posts || 0), sub: `${fmtFull(b.handles || 0)} channel${(b.handles || 0) === 1 ? "" : "s"}` }) },
    { label: "Views", info: "views", cell: (b, k) => ({ val: fmtNum(b.total_views || 0), chip: chip(splitDelta(k, "total_views")) }) },
  ];
  return (
    <div className="ab-grid ab-grid-4">
      <div className="ab-corner" aria-hidden="true" />
      {TIER_COLS.map((t) => (
        <div key={t.key} className={"ab-colhead " + t.cls}><span className="ab-dot" />{t.label}</div>
      ))}
      {metrics.map((m) => (
        <React.Fragment key={m.label}>
          <div className="ab-rowlabel">{m.label}{m.info && <MetricInfo metric={m.info} label={m.label} />}</div>
          {TIER_COLS.map((t) => {
            const c = m.cell(tiers[t.key] || {}, t.key);
            return (
              <div key={t.key} className={"ab-cell " + t.cls}>
                <div className="ab-val">{c.val}{c.chip}</div>
                {c.sub && <div className="ab-sub">{c.sub}</div>}
              </div>
            );
          })}
        </React.Fragment>
      ))}
    </div>
  );
}

/* View B — production-pipeline HYGIENE: the headline Live-Link coverage gap + the
   Standby -> In Progress -> Ready to Post -> Complete funnel. Counts only (no metrics). */
function PipelineHygiene() {
  const T = window.TRACKER;
  const p = T.pipeline;
  if (!p || !p.funnel) return <div className="hyg-empty">Loading pipeline…</div>;
  const h = p.hygiene || {};
  const maxT = Math.max(1, ...p.funnel.map((s) => s.tickets || 0));
  return (
    <div className="hyg">
      {/* the most actionable number on the dashboard: the Live-Link coverage gap */}
      <div className="hyg-headline">
        <div className="hyg-pct">{h.pct_with_link != null ? h.pct_with_link : 0}<span className="hyg-pct-sign">%</span></div>
        <div className="hyg-head-text">
          <div className="hyg-pct-label">of completed tickets have a Live Link</div>
          <div className="hyg-gap"><b>{fmtFull(h.missing_link || 0)}</b> completed tickets are missing a Live Link</div>
          <div className="hyg-gap-sub">{fmtFull(h.with_link || 0)} of {fmtFull(h.complete_tickets || 0)} complete · this is the Live-Link worklist</div>
        </div>
      </div>

      {/* the funnel: what's in the pipeline and where */}
      <div className="hyg-funnel">
        <div className="hyg-funnel-head">
          <span className="hyg-funnel-title">Production pipeline</span>
          <span className="st-count">{fmtFull(p.total_tickets || 0)} tickets</span>
        </div>
        {p.funnel.map((s) => {
          const done = s.status === "complete";
          return (
            <div key={s.status} className={"hyg-stage" + (done ? " is-complete" : "")}>
              <div className="hyg-stage-label">{s.label}</div>
              <div className="hyg-bar-track">
                <div className="hyg-bar" style={{ width: `${Math.round((s.tickets / maxT) * 100)}%` }} />
                {done && s.with_link > 0 && (
                  <div className="hyg-bar-linked" style={{ width: `${Math.round((s.with_link / maxT) * 100)}%` }}
                    title={`${fmtFull(s.with_link)} with a Live Link`} />
                )}
              </div>
              <div className="hyg-stage-count">
                {fmtFull(s.tickets)}
                {done && <span className="hyg-stage-linked"> · {fmtFull(s.with_link)} linked</span>}
              </div>
            </div>
          );
        })}
        <div className="hyg-legend">Ready to Post = scheduled · Complete = published — a Live Link confirms the post actually went out.</div>
      </div>
    </div>
  );
}

/* ---- TOP PERFORMERS ----
   Was a five-row table with NO header row at all and three trailing columns
   (Impressions, Reach, Editor) that rendered an em-dash on nearly every row —
   the last of which overflowed the card on a narrow window. Now: real sortable
   headers, a row-count selector, and only columns that carry a number.

   Sorting runs through the ONE comparator (tablesort.js), so "—" rows sort last
   in both directions here exactly as they do on Channels and Events. */
const TP_ROW_CHOICES = [5, 10, 25, 50, 100];

function TopPerformers({ posts, totalPosts }) {
  const { navigate } = window.useApp();
  const T = window.TRACKER;
  const [limit, setLimit] = useState(5);
  const [sort, onSort] = useTableSort("rank");

  // `rank` is the product's own format-aware ranking (video -> views, static ->
  // impressions; T.rankMetric). It is the default so the first render is the
  // list this panel has always shown.
  const get = (r, k) => {
    if (k === "rank") return T.rankMetric(r);
    if (k === "title") return (T.postTitle && T.postTitle[r.id]) || r.title || r.handleId;
    if (k === "editor") { const e = T.postEditor && T.postEditor[r.id]; return e ? e.name : null; }
    if (k === "publishedAt") return r.publishedAt;
    if (k === "format") return (T.FORMATS[r.format] || {}).label || r.format;
    return r[k];
  };
  const sorted = useSortedRows(posts, sort, { get, tiebreak: "id" });
  const rows = sorted.slice(0, limit);

  return (
    <>
      <div className="section-head">
        <div className="section-title">
          Top performers <span className="st-count">{fmtFull(totalPosts)} posts in range</span>
        </div>
        <div className="tp-actions">
          <label className="tp-rows">
            Show
            <select value={limit} onChange={(e) => setLimit(Number(e.target.value))}
              aria-label="Rows to show">
              {TP_ROW_CHOICES.map((n) => <option key={n} value={n}>{n}</option>)}
            </select>
            rows
          </label>
          <button className="btn btn-ghost" onClick={() => navigate({ screen: "tracker" })}>Open full tracker →</button>
        </div>
      </div>
      <div className="card tp-card">
        <table className="tracker-table tt-top">
          <thead>
            <tr>
              <SortTh k="rank" className="l" sort={sort} onSort={onSort}
                title="The product's format-aware ranking: video by views, static by impressions.">#</SortTh>
              <SortTh k="title" className="l" sort={sort} onSort={onSort}>Post</SortTh>
              <SortTh k="format" className="l" sort={sort} onSort={onSort}>Format</SortTh>
              <SortTh k="views" sort={sort} onSort={onSort}
                title="Effective views — a static post contributes its impressions.">
                Views<MetricInfo metric="views" label="Views" />
              </SortTh>
              <SortTh k="publishedAt" className="l" sort={sort} onSort={onSort}>Published</SortTh>
              <SortTh k="editor" className="l" sort={sort} onSort={onSort}
                title="The editor credited via this post's Live Link. Blank until a ticket matches.">Editor</SortTh>
            </tr>
          </thead>
          <tbody>
            {rows.map((p, i) => (
              <TrackerRow key={p.id} p={p} rank={i + 1} />
            ))}
          </tbody>
        </table>
        {!rows.length && (
          <div className="empty-state">
            <div className="es-title">No posts in range</div>
            <div className="es-sub">Widen the date range or clear a filter.</div>
          </div>
        )}
      </div>
    </>
  );
}

/* shared ranked row used by overview + tracker */
function TrackerRow({ p, rank, showRank = true }) {
  const { navigate } = window.useApp();
  const T = window.TRACKER;
  const h = T.handleById(p.handleId);
  // Per-row editor + ticket name: both inverted from /api/editors' matched posts (already
  // loaded) — so only posts whose Live Link matched a credited ClickUp ticket carry them.
  const ed = (T.postEditor && T.postEditor[p.id]) || null;
  const ticket = (T.postTitle && T.postTitle[p.id]) || null;
  return (
    <tr onClick={() => navigate({ screen: "detail", postId: p.id })}>
      {showRank && <td className="l rank-cell"><span className={rank <= 3 ? "rank-cell top" : ""}>{rank}</span></td>}
      <td className="l tt-identity">
        <div className="handle-cell">
          <PlatformIcon platform={p.platform} />
          <div style={{ minWidth: 0 }}>
            {/* Content identity: a ticket-linked post shows its TICKET name (already
                the human name for the work); an unlinked post shows its cleaned
                CAPTION (display_title) — what it says, not who posted it (it's all
                Founder's handles). Caption-less posts fall back to the handle. */}
            {/* The platform is the ICON. Spelling it out beside the icon said the
                same thing twice on every row; removed as the standard everywhere.
                Truncation is CSS (.tt-title), not a fixed pixel width, so a
                narrow window shortens the text instead of pushing the numeric
                columns out of the card. */}
            {ticket ? (
              <>
                <div className="handle-name tt-title" title={ticket}>{ticket}</div>
                <div className="handle-meta">@{h.handle}</div>
              </>
            ) : p.title ? (
              <>
                <div className="handle-name tt-title" title={p.title}>{p.title}</div>
                <div className="handle-meta">@{h.handle}</div>
              </>
            ) : (
              <div className="handle-name tt-title">@{h.handle}</div>
            )}
          </div>
        </div>
      </td>
      <td className="l"><FormatTag format={p.format} /></td>
      <td className="metric-strong"><ViewsCell views={p.views} isVideo={p.isVideo} viewsAreImpressions={p.viewsAreImpressions} /></td>
      {/* Impressions and Reach are gone. A.I.R. does not populate either on
          Facebook, Instagram, TikTok or YouTube, so they rendered as an em-dash
          on nearly every row — three header-less columns of nothing, one of
          which overflowed the card on a narrow window. `views` is already
          EFFECTIVE views (a static post contributes its impressions), so the
          number they were meant to add is in the column beside them. */}
      <td className="l metric-dim tt-when">{fmtET(p.publishedAt)}</td>
      <td className="l">
        {ed ? (
          <><a className="editor-link" onClick={(e) => { e.stopPropagation(); navigate({ screen: "profile", editorId: ed.id }); }}>{ed.name}</a>{ed.isAutomated && <AutomatedBadge />}</>
        ) : <span className="metric-dim" title="No editor credit matched this post's Live Link yet">—</span>}
      </td>
    </tr>
  );
}

/* The old per-post "Editor Impact Tracker" screen was transformed into Weekly
   Posting (WeeklyPostingScreen, screens-registry.jsx) — per-editor per-week
   ownership-based attribution. TrackerRow stays: the Overview top-posts panel uses it. */

/* ===================== CHANNELS ===================== */
/* One row per CHANNEL — a (platform, handle) pair, the grain /api/channels now
   groups by. It used to group by handle alone, so an account live on six
   networks was one row wearing whichever platform sorted first; 143 real
   channels rendered as 108.

   The platform is the ICON, not a word: PlatformIcon draws the network's own
   mark, so spelling "TikTok" underneath it said the same thing twice.

   ONE reach column. See the note in web/api.channels — A.I.R. leaves
   impressions unpopulated on FB/IG/TT/YT and sets it equal to views on X and
   LinkedIn, and `views` here is already EFFECTIVE views (a static post
   contributes its impressions), so the second column restated the first.

   Every column sorts, through the one comparator in tablesort.js. */
function ChannelsScreen() {
  const { filters, navigate } = window.useApp();
  const T = window.TRACKER;

  // Only the tier toggle is applied client-side: the API has no tier param, but
  // each row carries the tier A.I.R.'s brand gave it.
  const base = (T.CHANNELS || []).filter((c) => filters.tier === "all" || c.tier === filters.tier);
  const [sort, onSort] = useTableSort("views");
  const rows = useSortedRows(base, sort, { tiebreak: "handle" });
  const unregistered = base.filter((c) => !c.tierFromAir).length;

  return (
    <div className="page">
      <div className="page-head">
        <div className="eyebrow">Where it's posted</div>
        <h1 className="page-title">Channels</h1>
        <p className="page-sub">
          Every channel — one row per handle per platform — ranked over the active range.
          Grouped by the brand A.I.R. records for each handle. Click any column to sort.
        </p>
      </div>
      <FilterBar show={{ platform: true, portfolio: true, tier: true }} />
      <div className="card">
        <table className="tracker-table">
          <thead>
            <tr>
              <th className="l">#</th>
              <SortTh k="handle" className="l" sort={sort} onSort={onSort}>Handle</SortTh>
              <SortTh k="brand" className="l" sort={sort} onSort={onSort}
                title="The A.I.R. brand this handle belongs to.">Brand</SortTh>
              <SortTh k="posts" sort={sort} onSort={onSort}>Posts</SortTh>
              <SortTh k="views" sort={sort} onSort={onSort}
                title="Effective views: a static post contributes its impressions. The one reach number — see the tooltip.">
                Views<MetricInfo metric="views" label="Views" />
              </SortTh>
              <SortTh k="lastPostAt" sort={sort} onSort={onSort}
                title="Most recent post in the active range, in Eastern Time.">Last post</SortTh>
            </tr>
          </thead>
          <tbody>
            {rows.map((c, i) => (
              <tr key={c.id} onClick={() => navigate({ screen: "tracker" })}>
                <td className="l rank-cell"><span className={i < 3 ? "rank-cell top" : ""}>{i + 1}</span></td>
                <td className="l">
                  <div className="handle-cell">
                    <PlatformIcon platform={c.platform} size={26} />
                    <div className="handle-name">@{c.handle}</div>
                  </div>
                </td>
                <td className="l">
                  {c.brand
                    ? <TierBadge tier={c.tier} />
                    : <span className="metric-dim" title="No A.I.R. entry for this handle yet — its tier is a guess from the name. Reconciling these is the open Gate-4 work.">unregistered</span>}
                </td>
                <td>{fmtFull(c.posts)}</td>
                <td className="metric-strong">{c.views ? fmtNum(c.views) : <span className="metric-dim">—</span>}</td>
                <td className="metric-dim" title={c.lastPostAt ? relTime(c.lastPostAt) : ""}>
                  {fmtET(c.lastPostAt)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {!rows.length && <div className="empty-state"><div className="es-title">No channels in range</div><div className="es-sub">Widen the date range or clear a filter.</div></div>}
      </div>
      {unregistered > 0 && (
        <p className="page-sub" style={{ marginTop: 10 }}>
          {fmtFull(unregistered)} of {fmtFull(base.length)} channels have no A.I.R. entry yet, so their brand is inferred from the handle name.
        </p>
      )}
    </div>
  );
}

/* ---- what-changed builder ----
   Derived from the leaderboard (the only list the API exposes), scoped to a 7-day
   lens within the active window. The mock's "Newly attributed" card is dropped:
   per-row editor + linked-status aren't on the list endpoint. */
function postLabel(p) {
  const T = window.TRACKER;
  return p.title || ("@" + T.handleById(p.handleId).handle);
}
function intervalLabel(days) {
  if (!days || days <= 0) return "the latest interval";
  const d = Math.round(days);
  return d <= 1 ? "~1 day" : `~${d} days`;
}
function moverFmtLabel(m, T) {
  return (T.FORMATS[m.post_format] || {}).label || (T.PLATFORMS[m.platform] || {}).name || m.platform || "post";
}

/* "Live post highlights" — REAL movement between the two latest metric snapshots
   (/api/movers, server-computed from v_post_metrics_velocity). Every card that makes a
   movement claim ("climbing", "crossed", "mover") is backed by an actual Δmetric over
   the real elapsed interval — nothing here is a threshold heuristic. Honest about thin
   data: it shows the TRUE interval ("over ~3 days") and never a per-day figure that would
   imply precision a single coarse interval lacks; it degrades to a "warming up" note when
   there are <2 snapshots or no real movement. It gets richer automatically as the series
   deepens (the interval shrinks and more posts qualify) — no code change needed. */
function buildWhatChanged(T, filters) {
  const mv = T.movers;
  const out = [];
  const openPost = (id) => () => window.__nav({ screen: "detail", postId: id });

  // Degrade honestly when the series isn't deep enough to claim movement.
  if (!mv || !mv.snapshots || mv.snapshots < 2) {
    out.push({
      kicker: "Momentum", icon: "◷", color: "var(--ink-2)", soft: "var(--surface-2)",
      title: "Momentum is warming up",
      detail: mv && mv.snapshots === 1
        ? "One snapshot captured so far — movement appears after the next daily capture."
        : "Metric history is still accruing; check back after the next snapshot.",
    });
    return out;
  }

  const ivl = intervalLabel(mv.interval_days);
  const platformName = (p) => (T.PLATFORMS[p] || {}).name || p;
  const daysOldLabel = (d) => (d == null ? "" : d < 1 ? "posted today"
    : `${Math.round(d)} day${Math.round(d) === 1 ? "" : "s"} old`);
  const seen = new Set();
  const pick = (list) => (list || []).find((m) => m && !seen.has(m.post_id));

  // 1) BREAKING OUT — a post still in its first week, by real views gained.
  //    The detail states the post's OWN daily average beside the gain, so the
  //    number is anchored to something instead of floating free.
  const vid = pick(mv.movers_video);
  if (vid) {
    seen.add(vid.post_id);
    const vs = vid.baseline_per_day > 0
      ? ` · ${fmtNum(Math.round(vid.per_day))}/day vs its own ${fmtNum(Math.round(vid.baseline_per_day))}/day`
      : ` · ${fmtNum(Math.round(vid.per_day))}/day`;
    out.push({
      kicker: "Breaking out", icon: "▲", color: "var(--cobalt)", soft: "var(--cobalt-soft)",
      title: `${moverFmtLabel(vid, T)} on @${vid.handle}`,
      detail: `+${fmtNum(vid.delta)} views over ${ivl}${vs} · ${daysOldLabel(vid.age_days)}`,
      onClick: openPost(vid.post_id),
    });
  }

  // 2) Crossed 1M views — posts that ACTUALLY passed 1M views in-interval (not a threshold).
  const crossed = pick(mv.crossed_1m);
  if (crossed) {
    seen.add(crossed.post_id);
    const more = mv.crossed_1m_count > 1 ? ` · ${mv.crossed_1m_count} crossed 1M in ${ivl}` : "";
    out.push({
      kicker: "Crossed 1M views", icon: "↗", color: "var(--green)", soft: "var(--green-soft)",
      title: `${moverFmtLabel(crossed, T)} on @${crossed.handle} passed 1M`,
      detail: `${fmtNum(crossed.prev)} → ${fmtNum(crossed.cur)} views over ${ivl}${more}`,
      onClick: openPost(crossed.post_id),
    });
  }

  // 3) RE-ACCELERATING — an OLD post waking up: its latest interval runs at a
  //    MULTIPLE of its own prior daily average, over an absolute floor. The only
  //    one of these tiles that is an anomaly rather than a ranking, so the
  //    multiple IS the headline.
  const stat = pick(mv.movers_static);
  if (stat) {
    seen.add(stat.post_id);
    out.push({
      kicker: "Re-accelerating", icon: "◆", color: "var(--amber)", soft: "var(--amber-soft)",
      title: `${stat.multiple}× its usual pace — ${moverFmtLabel(stat, T)} on @${stat.handle}`,
      detail: `+${fmtNum(stat.delta)} views over ${ivl} · ${fmtNum(Math.round(stat.per_day))}/day vs its own ${fmtNum(Math.round(stat.baseline_per_day))}/day · ${daysOldLabel(stat.age_days)}`,
      onClick: openPost(stat.post_id),
    });
  }

  // Real series, but nothing moved in this slice (e.g. a platform that was flat).
  if (!out.length) {
    out.push({
      kicker: "Momentum", icon: "◷", color: "var(--ink-2)", soft: "var(--surface-2)",
      title: `No movement to report in ${ivl}`,
      detail: "No post gained views or impressions in this slice over the latest snapshot interval.",
    });
  }
  return out;
}

/* ---- "Sync now" — the on-demand ingest button (POST /api/sync). States:
   idle -> button; running -> who/elapsed; cooldown -> countdown; failed ->
   honest error + instant retry. Single-flight and cooldown are SERVER truths
   (web/syncjob.py); this widget only renders them. ---- */
function SyncControl() {
  const T = window.TRACKER;
  const [st, setSt] = useState(null);
  const [tick, setTick] = useState(0);

  const refresh = () => T.syncStatus().then(setSt).catch(() => {});
  useEffect(() => { refresh(); }, []);
  useEffect(() => {
    const id = setInterval(() => {
      setTick((t) => t + 1);                       // drives the countdown text
      if (!st || st.state === "running") refresh(); // poll fast only while running
      else if (tick % 12 === 0) refresh();          // gentle background refresh
    }, 5000);
    return () => clearInterval(id);
  }, [st && st.state, tick]);

  const start = async () => {
    try { setSt(await T.syncNow()); } catch (e) { setSt({ state: "failed", error: e.message }); }
  };

  if (!st) return null;
  const cooldown = st.state === "cooldown" ||
    (st.state === "done" && st.cooldown_remaining_s > 0);
  const remaining = st.cooldown_remaining_s || 0;
  const who = st.started_by && st.started_by !== "anonymous" ? st.started_by : null;
  // Per-source progress from the job's own summary — the honest signal that a long
  // run is moving, and the count of sources that reported a failure.
  const summary = st.summary || {};
  const doneCount = Object.keys(summary).length || null;
  const failedCount = Object.values(summary).filter((x) => x && x.ok === false).length;

  return (
    <div className="sync-ctl">
      {st.state === "running" ? (
        <button className="sync-btn running" disabled
          title={`Syncing ${(st.sources || []).join(" + ")}${who ? ` · started by ${who}` : ""}`}>
          <span className="sync-spin" aria-hidden="true" />
          {/* COMPACT. The full source list lives in the tooltip: rendered inline it
              wrapped to two lines and covered the heading above it. `done` counts
              the sources that have already reported, so a long run visibly
              progresses instead of looking frozen — which is exactly how a 21-minute
              (real, healthy) sync read to the operator. */}
          <span className="sync-label">
            Syncing{doneCount != null ? ` ${doneCount}/${(st.sources || []).length}` : ""} ·{" "}
            {Math.floor((st.elapsed_s || 0) / 60)}m {(st.elapsed_s || 0) % 60}s
            {failedCount ? ` · ${failedCount} failed` : ""}
          </span>
        </button>
      ) : cooldown ? (
        <button className="sync-btn" disabled
          title="A sync just finished — fresh data is already on screen. The button re-enables shortly.">
          Synced — again in {Math.floor(remaining / 60)}m {remaining % 60}s
        </button>
      ) : (
        <button className="sync-btn" onClick={start}
          title="Refresh from A.I.R. and ClickUp — pulls A.I.R.'s current post data and the latest tickets, then re-derives locally. It never calls a social platform directly; a manual platform pull is done in A.I.R. Runs in the background, a few minutes.">
          ⟳ Sync now
        </button>
      )}
      {st.state === "failed" && (
        <div className="sync-err">Last sync failed: {st.error || "unknown error"} — try again.</div>
      )}
      {st.state === "done" && !cooldown && st.finished_at && (
        <div className="sync-note">Last sync {relTime(Date.parse(st.finished_at))}{who ? ` · by ${who}` : ""}</div>
      )}
    </div>
  );
}

Object.assign(window, { FilterBar, OverviewScreen, ChannelsScreen, TrackerRow, SyncControl });
