/* ============================================================
   app.jsx — shell: sidebar, top bar, routing, filter state,
   shareable URL (hash) sync, global search
   ============================================================ */
const { useState, useEffect, useRef, useMemo, useSyncExternalStore } = React;
const T = window.TRACKER;
const DAY = T.DAY;
const RANGES = { "7d": 7, "30d": 30, "90d": 90, all: 99999 };

// Logo served from the content-hashed /assets bundle (the reliable StaticFiles
// mount the JS/CSS already load from) rather than a root path handled by the SPA
// catch-all — immune to stale caches and root-path serving quirks. Vite rewrites
// this to the emitted /assets/pulse-mark-<hash>.png URL at build time.
const LOGO_URL = new URL("./pulse-mark.png", import.meta.url).href;

// NOW is data-derived (the latest published date), so read it live from the store
// AFTER boot rather than capturing it at module load (when it's still provisional).
function now() { return T.NOW; }

// --- date helpers (UTC-stable; display anchored at local noon to avoid TZ rollover) ---
const toISO = (ms) => new Date(ms).toISOString().slice(0, 10);   // epoch ms -> YYYY-MM-DD
const dayStart = (iso) => Date.parse(iso + "T00:00:00Z");        // YYYY-MM-DD -> epoch (start of day)
const dayEnd = (iso) => Date.parse(iso + "T23:59:59Z");          // YYYY-MM-DD -> epoch (end of day)
const fmtDay = (iso) => new Date(iso + "T12:00:00").toLocaleDateString("en-US", { month: "short", day: "numeric" });
const coverageMin = () => (T.bounds && T.bounds.min) || null;    // earliest date WITH metrics
const coverageMax = () => (T.bounds && T.bounds.max) || null;    // latest date
const pickerFloor = () => (T.bounds && (T.bounds.publishedMin || T.bounds.min)) || null; // earliest content

function defaultFilters() {
  // `portfolios` defaults to A.I.R.'s FounderHQ portfolio only (the server says
  // which via /api/filters.portfolio_default). Every portfolio is ingested, so
  // widening the selection is a filter change and never a wait.
  return { rangeKey: "30d", from: now() - 30 * DAY, to: now(), platform: "all",
           format: "all", tier: "all", includeReplies: false,
           portfolios: (window.TRACKER && window.TRACKER.portfolioDefault) || ["FounderHQ"] };
}

/* Centered on both axes at any viewport (a fixed full-screen flex box, not
   `margin:auto` inside the app shell, which only centred horizontally and drifted
   on short mobile viewports).

   The bar reflects REAL progress: `progress` is emitted by T.load as each of the
   seven boot requests lands, so it is a count of work actually completed, never a
   timer pretending to be one. It names the step that just arrived, because on a
   15-60s load "which part is slow" is the only useful thing to show. */
function Splash({ label, progress }) {
  const done = progress ? progress.done : 0;
  const total = progress ? progress.total : 0;
  const pctDone = total ? Math.round((done / total) * 100) : 0;
  return (
    <div className="splash" role="status" aria-live="polite">
      <div className="splash-inner">
        <div className="monogram splash-mark">
          <img src={LOGO_URL} alt="Pulse" onError={(e) => { e.currentTarget.style.display = "none"; }} />
        </div>
        <div className="splash-label">{label}</div>
        {total > 0 && (
          <>
            <div className="splash-track" role="progressbar" aria-valuenow={pctDone}
              aria-valuemin={0} aria-valuemax={100}>
              <div className="splash-fill" style={{ width: `${pctDone}%` }} />
            </div>
            <div className="splash-step">
              {done} of {total} · {progress.label}
            </div>
          </>
        )}
      </div>
    </div>
  );
}

/* ---- hash serialize / parse for shareable views ---- */
function writeHash(route, filters) {
  const p = new URLSearchParams();
  p.set("s", route.screen);
  if (route.editorId) p.set("e", route.editorId);
  if (route.postId) p.set("p", route.postId);
  if (route.workStatus) p.set("ws", route.workStatus);
  if (route.reviewFilter) p.set("rv", route.reviewFilter);
  if (route.reviewCase) p.set("rvc", route.reviewCase);
  if (route.week) p.set("wk", route.week);
  if (route.deckPlatform) p.set("dpl", route.deckPlatform);
  // Which deck TYPE the Weekly Decks screen is on: "full" = the LinkedIn+Threads+X deck,
  // absent = the per-platform deck. A type, not a platform — they use different templates.
  if (route.deckType) p.set("dt", route.deckType);
  // Sub-tab within a screen (Insights sections). NOT "t" — that key is the tier filter.
  if (route.tab) p.set("tab", route.tab);
  if (filters.rangeKey === "custom") { p.set("from", toISO(filters.from)); p.set("to", toISO(filters.to)); }
  else if (filters.rangeKey !== "30d") p.set("r", filters.rangeKey);
  if (filters.platform !== "all") p.set("pl", filters.platform);
  if (filters.format !== "all") p.set("f", filters.format);
  if (filters.tier !== "all") p.set("t", filters.tier);
  if (filters.includeReplies) p.set("rep", "1");
  const h = "#" + p.toString();
  if (("#" + window.location.hash.slice(1)) !== h) history.replaceState(null, "", h);
}
function parseHashRoute() {
  const p = new URLSearchParams(window.location.hash.slice(1));
  if (![...p.keys()].length) return { screen: "overview" };
  const route = { screen: p.get("s") || "overview", editorId: p.get("e") || null, postId: p.get("p") || null,
           workStatus: p.get("ws") || null, reviewFilter: p.get("rv") || null,
           reviewCase: p.get("rvc") || null, week: p.get("wk") || null,
           deckPlatform: p.get("dpl") || null, deckType: p.get("dt") || null,
           tab: p.get("tab") || null };
  // Second chances left Insights for its own section (2026-08-05). Legacy
  // #s=insights&tab=second-chances boot URLs normalize HERE, at parse time,
  // so the first commit already renders the new screen — measured live: the
  // InsightsScreen-effect redirect alone lost the effect-ordering race at
  // boot, a stale pre-redirect writeHash closure re-writing the old hash
  // back AFTER the redirect's write. (The in-screen effect stays for
  // in-session arrivals, where ordering is sequential and it works.)
  if (route.screen === "insights" && route.tab === "second-chances") {
    return { screen: "secondChances" };
  }
  return route;
}
function parseHashFilters() {
  const p = new URLSearchParams(window.location.hash.slice(1));
  const f = defaultFilters();
  const cf = p.get("from"), ct = p.get("to");
  if (cf && ct) { f.rangeKey = "custom"; f.from = dayStart(cf); f.to = dayEnd(ct); }
  else { const rk = p.get("r"); if (rk && RANGES[rk]) { f.rangeKey = rk; f.from = rk === "all" ? (coverageMin() ? dayStart(coverageMin()) : 0) : now() - RANGES[rk] * DAY; } }
  if (p.get("pl")) f.platform = p.get("pl");
  if (p.get("f")) f.format = p.get("f");
  if (p.get("t")) f.tier = p.get("t");
  if (p.get("rep")) f.includeReplies = true;
  return f;
}

function App() {
  const snap = useSyncExternalStore(T.subscribe, T.getSnapshot);
  const [route, setRoute] = useState(() => parseHashRoute());
  const [filters, setFiltersState] = useState(null);
  const [starred, setStarred] = useState(() => {
    try { return new Set(JSON.parse(localStorage.getItem("vet_starred") || "[]")); } catch (e) { return new Set(); }
  });

  // 1) boot enums + data-backed date bounds once.
  useEffect(() => { T.boot(); }, []);

  // 2) once enums are ready, seed the shared filter window (from hash or defaults).
  useEffect(() => {
    if (snap.status !== "booting" && snap.status !== "error" && !filters) {
      setFiltersState(parseHashFilters());
    }
  }, [snap.status]); // eslint-disable-line react-hooks/exhaustive-deps

  // 3) refetch every panel's data whenever a SERVER-relevant filter field changes
  //    (platform / date window / replies). tier + video toggles are client-only.
  useEffect(() => {
    if (!filters || snap.status === "booting" || snap.status === "error") return;
    T.load(filters);
  }, [filters && filters.platform, filters && filters.from, filters && filters.to, filters && filters.includeReplies]); // eslint-disable-line react-hooks/exhaustive-deps

  // opts.keepScroll: in-place route tweaks (e.g. the worklist status filter)
  // update the shareable hash without yanking the page back to the top.
  const navigate = (r, opts) => {
    setRoute(r);
    if (!(opts && opts.keepScroll)) { const m = document.querySelector(".main"); if (m) m.scrollTop = 0; }
  };
  const setFilters = (patch) => setFiltersState((f) => ({ ...f, ...patch }));
  const setRange = (rk) => setFilters({
    rangeKey: rk,
    from: rk === "all" ? (coverageMin() ? dayStart(coverageMin()) : 0) : now() - RANGES[rk] * DAY,
    to: now(),
  });
  // Custom range from the date picker — keep from <= to so an inverted pick self-corrects.
  const setRangeCustom = (a, b) => setFilters({ rangeKey: "custom", from: Math.min(a, b), to: Math.max(a, b) });
  const toggleStar = (id) => setStarred((s) => {
    const n = new Set(s); n.has(id) ? n.delete(id) : n.add(id);
    localStorage.setItem("vet_starred", JSON.stringify([...n])); return n;
  });

  useEffect(() => { window.__nav = navigate; }, []);
  useEffect(() => { if (filters) writeHash(route, filters); }, [route, filters]);

  if (snap.status === "error") {
    return (
      <div className="app">
        <div style={{ margin: "auto", maxWidth: 460, textAlign: "center" }}>
          <div style={{ fontWeight: 800, fontSize: 18, marginBottom: 8 }}>Couldn't reach the dashboard API</div>
          <div style={{ color: "var(--ink-2)", fontSize: 14, marginBottom: 14 }}>{snap.error}</div>
          <div style={{ fontSize: 12.5, color: "var(--ink-3)", lineHeight: 1.6 }}>
            Start it with <code>uvicorn web.api:app --port 8000</code> from the repo root, then reload.
          </div>
        </div>
      </div>
    );
  }
  if (snap.status !== "ready" || !filters) {
    return <Splash progress={snap.progress}
      label={snap.status === "booting" ? "Loading dashboard…" : "Fetching the active window…"} />;
  }

  const ctx = { route, navigate, filters, setFilters, setRange, setRangeCustom, starred, toggleStar, loading: snap.loading };

  const screens = {
    overview: <OverviewScreen />,
    posts: <PostsScreen />,
    tracker: <WeeklyPostingScreen />,
    channels: <ChannelsScreen />,
    events: <EventsScreen />,
    registry: <RegistryScreen />,
    editors: <EditorsScreen />,
    profile: <ProfileScreen editorId={route.editorId} />,
    detail: <DetailScreen postId={route.postId} />,
    insights: <InsightsScreen />,
    secondChances: <SecondChancesScreen />,
    trends: <TrendsScreen />,
    deck: <DeckScreen />,
    review: <ReviewScreen />,
    momentPairs: <MomentPairsScreen />,
    submit: <SubmitScreen />,
    sync: <SyncScreen />,
  };

  return (
    <AppCtx.Provider value={ctx}>
      <div className="app">
        <Sidebar route={route} navigate={navigate} starred={starred} />
        <div className="main">
          {snap.loading && <div style={{ position: "sticky", top: 0, height: 2, background: "var(--cobalt)", opacity: .6, zIndex: 50 }} />}
          <TopBar filters={filters} setRange={setRange} setRangeCustom={setRangeCustom} navigate={navigate} route={route} />
          {DATE_SCOPED.has(route.screen) && <CoverageBanner filters={filters} />}
          {screens[route.screen] || screens.overview}
        </div>
      </div>
    </AppCtx.Provider>
  );
}

function NavIco({ d }) {
  return <svg className="nav-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">{d}</svg>;
}
const ICONS = {
  overview: <><rect x="3" y="3" width="7" height="9" rx="1.5" /><rect x="14" y="3" width="7" height="5" rx="1.5" /><rect x="14" y="12" width="7" height="9" rx="1.5" /><rect x="3" y="16" width="7" height="5" rx="1.5" /></>,
  posts: <><rect x="3" y="4" width="18" height="16" rx="2" /><path d="M7 9h10" /><path d="M7 13h10" /><path d="M7 17h6" /></>,
  tracker: <><path d="M4 19V10" /><path d="M10 19V5" /><path d="M16 19v-6" /><path d="M3 21h18" /></>,
  channels: <><circle cx="6" cy="6" r="2.5" /><circle cx="6" cy="18" r="2.5" /><circle cx="18" cy="12" r="2.5" /><path d="M8.5 6.5 15.5 11M8.5 17.5 15.5 13" /></>,
  events: <><rect x="3" y="5" width="18" height="16" rx="2" /><path d="M3 10h18" /><path d="M8 3v4M16 3v4" /><path d="M10.5 13.2l4 2.3-4 2.3z" /></>,
  registry: <><rect x="3" y="5" width="18" height="14" rx="2" /><circle cx="8.5" cy="11" r="2" /><path d="M5.5 16.5a3.2 3.2 0 0 1 6 0" /><path d="M14 9.5h4.5M14 12.5h4.5M14 15.5h3" /></>,
  editors: <><circle cx="9" cy="8" r="3.2" /><path d="M3.5 20a5.5 5.5 0 0 1 11 0" /><path d="M16 6.5a3 3 0 0 1 0 5.8M18 20a5 5 0 0 0-3-4.6" /></>,
  insights: <><path d="M3 3v18h18" /><path d="M7 14l3-4 3 2 4-6" /></>,
  secondChances: <><path d="M21 12a9 9 0 1 1-2.64-6.36" /><path d="M21 3v5h-5" /></>,
  trends: <><circle cx="12" cy="12" r="2" /><path d="M12 2.5v3M12 18.5v3M2.5 12h3M18.5 12h3" /><path d="M6.3 6.3l2.1 2.1M15.6 15.6l2.1 2.1M6.3 17.7l2.1-2.1M15.6 8.4l2.1-2.1" /></>,
  review: <><rect x="3" y="4" width="8.5" height="8.5" rx="1.5" /><rect x="12.5" y="11.5" width="8.5" height="8.5" rx="1.5" /><path d="M5.5 8.2l1.6 1.6 3-3.4" /><path d="M15 15.7l1.6 1.6 3-3.4" /></>,
  deck: <><rect x="3" y="4" width="18" height="12" rx="1.5" /><path d="M12 16v4M8.5 20h7" /><path d="M7 11.5l2.5-2.5 2 2 3.5-4" /></>,
  submit: <><rect x="3.5" y="3.5" width="17" height="17" rx="4" /><path d="M12 8.5v7M8.5 12h7" /></>,
  sync: <><path d="M12 16V5" /><path d="M8 8.5 12 4.5l4 4" /><path d="M4 15v3.5A1.5 1.5 0 0 0 5.5 20h13a1.5 1.5 0 0 0 1.5-1.5V15" /></>,
  momentPairs: <><rect x="3" y="6" width="7" height="12" rx="1.5" /><rect x="14" y="6" width="7" height="12" rx="1.5" /><path d="M10 12h4" /></>,
};

function Sidebar({ route, navigate, starred }) {
  // Signed-in identity (hosted Google login). 401 = no session (incl. local
  // dev's auth-unconfigured mode) -> the control simply doesn't render.
  const [user, setUser] = useState(null);
  useEffect(() => {
    let live = true;
    T.authMe().then((u) => live && setUser(u)).catch(() => {});
    return () => { live = false; };
  }, []);
  const items = [
    ["overview", "Overview"], ["posts", "Posts"], ["tracker", "Weekly Posting"], ["channels", "Channels"],
    ["events", "Events"],
    ["registry", "Channel Owners"],
    ["editors", "Editors"], ["insights", "Insights"],
    ["secondChances", "Second chances"],
    ["trends", "Trends"],
    ["deck", "Weekly Decks"], ["review", "Review Queue"],
    ["momentPairs", "Moment Pairing"], ["submit", "Create Ticket"],
    ["sync", "Data Sync"],
  ];
  const active = (s) => route.screen === s || (s === "overview" && route.screen === "detail") || (s === "editors" && route.screen === "profile");
  const counts = {
    channels: T.HANDLES.length,
    editors: T.EDITORS.filter((e) => T.editorTotalCount(e.id) > 0).length,
  };
  return (
    <aside className="sidebar">
      <div className="brand">
        <a className="brand-mark" href="#" onClick={(e) => { e.preventDefault(); navigate({ screen: "overview" }); }} aria-label="Pulse — home" title="Pulse — home">
          <span aria-hidden="true">V</span>
          <img src={LOGO_URL} alt="Pulse" onError={(e) => { e.currentTarget.style.display = "none"; }} />
        </a>
        <div className="brand-name">Pulse<small>FounderHQ · Content Intel</small></div>
      </div>
      <nav className="nav">
        <div className="nav-section">Dashboard</div>
        {items.map(([s, label]) => (
          <button key={s} className={"nav-item" + (active(s) ? " active" : "")} onClick={() => navigate({ screen: s })}>
            <NavIco d={ICONS[s]} />
            <span style={{ flex: 1 }}>{label}</span>
            {counts[s] != null && <span className="nav-count">{counts[s]}</span>}
          </button>
        ))}
      </nav>
      <div className="sidebar-foot">
        {user && (
          <div className="sf-auth" title={user.email}>
            <span className="sf-auth-dot" aria-hidden="true" />
            <span className="sf-auth-email">{user.email}</span>
            <a className="sf-auth-out" href="/auth/logout">Sign out</a>
          </div>
        )}
        {starred.size > 0 && (
          <div style={{ marginBottom: 12 }}>
            <div className="nav-section" style={{ padding: "0 4px 6px" }}>Starred</div>
            {[...starred].slice(0, 3).map((id) => {
              const e = T.editorById(id); if (!e) return null;
              return <button key={id} className="nav-item" style={{ padding: "6px 8px", fontSize: 12.5 }} onClick={() => navigate({ screen: "profile", editorId: id })}>
                <span style={{ color: "var(--amber)" }}>★</span> {e.name}
              </button>;
            })}
          </div>
        )}
        <FreshnessStamps />
        <div className="sf-row" style={{ marginTop: 6, opacity: .7 }}>Entities discovered from data — never hardcoded</div>
      </div>
    </aside>
  );
}

/* Real per-source freshness, driven by actual last-ingest timestamps
   (/api/sync/status.freshness) — never a hardcoded "synced today". */
function FreshnessStamps() {
  const [f, setF] = useState(null);
  useEffect(() => {
    let live = true;
    const pull = () => T.syncStatus().then((s) => live && setF(s.freshness)).catch(() => {});
    pull();
    const id = setInterval(pull, 60000);
    return () => { live = false; clearInterval(id); };
  }, []);
  const stamp = (ts) => (ts ? relTime(Date.parse(ts)) : "never");
  if (!f) return <div className="sf-row"><span className="sf-dot" /> checking data freshness…</div>;
  return (
    <>
      <div className="sf-row"><span className="sf-dot" /> ClickUp · {stamp(f.clickup)}</div>
      {/* A.I.R. IS THE SPINE, so it is the stamp that gets shown. This row read
          "Sprout" and rendered f.sprout — the source Pulse is sunsetting —
          while syncjob.freshness() has published an `air` stamp all along and
          calls it "the A.I.R. spine now". Showing the superseded feed and hiding
          the live one is how a stale number keeps looking authoritative. */}
      <div className="sf-row" style={{ marginTop: 4 }}
        title="A.I.R. is the source of every post stat here; it refreshes daily, so syncing more often won't change the numbers sooner.">
        <span className="sf-dot" /> A.I.R. · {stamp(f.air)}
      </div>
    </>
  );
}

const DATE_SCOPED = new Set(["overview", "channels", "editors", "profile"]);
const PRESETS = [["7d", "Last 7 days"], ["30d", "Last 30 days"], ["90d", "Last 90 days"], ["all", "All time"]];

function rangeLabel(filters) {
  if (filters.rangeKey === "custom") return `${fmtDay(toISO(filters.from))} – ${fmtDay(toISO(filters.to))}`;
  const p = PRESETS.find(([k]) => k === filters.rangeKey);
  return p ? p[1] : "Custom range";
}

function TopBar({ filters, setRange, setRangeCustom, navigate, route }) {
  // Weekly Posting owns its own Sun–Sat range control (weeks pills + custom
  // range, snapped server-side) — the global day-granular picker doesn't apply
  // there, so it hides on that ONE screen; every other screen keeps it as-is.
  const hideRange = route && route.screen === "tracker";
  // Second Chances (operator item 10, 2026-07-31): the whole bar hides on that
  // ONE screen (its own top-level section since 2026-08-05). What it controls
  // elsewhere — GlobalSearch: editor/handle lookup navigating to profiles
  // (every screen); DateRangeControl: the global `filters` range driving
  // Overview / Channels / Editors / What's-working. Second Chances consumes
  // NEITHER: its window is fixed server-side (90d/14d) and it fetches once
  // with no filter dependencies — nothing load-bearing.
  const hideAll = route && route.screen === "secondChances";
  if (hideAll) return null;
  return (
    <div className="topbar">
      <GlobalSearch navigate={navigate} />
      <div className="spacer" />
      {!hideRange && <DateRangeControl filters={filters} setRange={setRange} setRangeCustom={setRangeCustom} />}
    </div>
  );
}

/* Date range: preset shortcuts + an arbitrary from/to picker, clamped to the data
   envelope [earliest content … latest]. Coverage honesty lives here AND in
   CoverageBanner: the metric floor is coverageMin(); picking before it surfaces an
   explicit note, never a silent empty result. */
function DateRangeControl({ filters, setRange, setRangeCustom }) {
  const [open, setOpen] = useState(false);
  const ref = useRef();
  useEffect(() => {
    const onDoc = (e) => { if (ref.current && !ref.current.contains(e.target)) setOpen(false); };
    document.addEventListener("mousedown", onDoc); return () => document.removeEventListener("mousedown", onDoc);
  }, []);
  const floor = pickerFloor(), ceil = coverageMax(), covMin = coverageMin();
  const covMinMs = covMin ? dayStart(covMin) : null;
  const predates = covMinMs != null && filters.to && filters.to < covMinMs;
  const straddles = covMinMs != null && filters.from > 0 && filters.from < covMinMs && !predates;
  const fromVal = toISO(filters.from > 0 ? filters.from : dayStart(floor || covMin));
  const onFrom = (v) => v && setRangeCustom(dayStart(v), Math.max(dayEnd(v), filters.to));
  const onTo = (v) => v && setRangeCustom(Math.min(filters.from, dayStart(v)), dayEnd(v));

  return (
    <div className="drange" ref={ref}>
      <button className={"drange-trigger" + (open ? " open" : "")} onClick={() => setOpen((o) => !o)}
        aria-haspopup="dialog" aria-expanded={open}>
        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"><rect x="3" y="4.5" width="18" height="16" rx="2" /><path d="M3 9.5h18M8 2.5v4M16 2.5v4" /></svg>
        <span>{rangeLabel(filters)}</span>
        <svg className="drange-chev" width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round"><path d="m6 9 6 6 6-6" /></svg>
      </button>
      {open && (
        <div className="drange-pop" role="dialog" aria-label="Choose date range">
          <div className="drange-sec">Quick ranges</div>
          <div className="drange-presets">
            {PRESETS.map(([k, label]) => (
              <button key={k} className={"drange-preset" + (filters.rangeKey === k ? " active" : "")}
                onClick={() => setRange(k)}>{label}</button>
            ))}
          </div>
          <div className="drange-sec">Custom range</div>
          <div className="drange-fields">
            <label className="drange-field"><span>From</span>
              <input type="date" value={fromVal} min={floor || undefined} max={ceil || undefined}
                onChange={(e) => onFrom(e.target.value)} />
            </label>
            <label className="drange-field"><span>To</span>
              <input type="date" value={toISO(filters.to)} min={floor || undefined} max={ceil || undefined}
                onChange={(e) => onTo(e.target.value)} />
            </label>
          </div>
          {(predates || straddles) && (
            <div className={"drange-note" + (predates ? " err" : "")}>
              {predates
                ? <>No metric data that far back — coverage starts <b>{fmtDay(covMin)}</b>.</>
                : <>Coverage starts <b>{fmtDay(covMin)}</b>; earlier dates have no data.</>}
            </div>
          )}
          {covMin && ceil && <div className="drange-foot">Metric coverage {fmtDay(covMin)} → {fmtDay(ceil)}</div>}
        </div>
      )}
    </div>
  );
}

/* Honest empty/partial coverage — shown above date-scoped screens so a range that
   predates our metric data reads as "no data that far back", never a silent blank. */
function CoverageBanner({ filters }) {
  const covMin = coverageMin();
  if (!covMin) return null;
  const covMinMs = dayStart(covMin);
  if (filters.to && filters.to < covMinMs) {
    return (
      <div className="cov-banner cov-banner-err">
        <b>No data that far back.</b> Your range ends before our metric coverage begins ({fmtDay(covMin)}). Move the range forward or pick a preset.
      </div>
    );
  }
  if (filters.from > 0 && filters.from < covMinMs) {
    return (
      <div className="cov-banner">
        Metric coverage starts <b>{fmtDay(covMin)}</b> — earlier dates in your range have no data. Everything below reflects {fmtDay(covMin)} onward.
      </div>
    );
  }
  return null;
}

function GlobalSearch({ navigate }) {
  const [q, setQ] = useState("");
  const [open, setOpen] = useState(false);
  const ref = useRef();
  useEffect(() => {
    const onDoc = (e) => { if (ref.current && !ref.current.contains(e.target)) setOpen(false); };
    document.addEventListener("mousedown", onDoc); return () => document.removeEventListener("mousedown", onDoc);
  }, []);

  const ql = q.trim().toLowerCase();
  const results = useMemo(() => {
    if (!ql) return null;
    // Posts carry no server-side title, so content-by-title search is unavailable —
    // search is scoped to editors (name/email) and handles, both of which the API exposes.
    const eds = T.EDITORS.filter((e) => (e.name || "").toLowerCase().includes(ql) || (e.email || "").toLowerCase().includes(ql)).slice(0, 5);
    const hs = T.HANDLES.filter((h) => (h.handle || "").toLowerCase().includes(ql)).slice(0, 5);
    return { eds, hs, ps: [] };
  }, [ql]);

  const go = (r) => { navigate(r); setQ(""); setOpen(false); };

  return (
    <div className="search" ref={ref}>
      <svg className="s-ico" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round"><circle cx="11" cy="11" r="7" /><path d="m20 20-3.2-3.2" /></svg>
      <input placeholder="Search an editor or handle…" value={q}
        onChange={(e) => { setQ(e.target.value); setOpen(true); }} onFocus={() => setOpen(true)} />
      {open && results && (
        <div className="search-results">
          {results.eds.length > 0 && <><div className="sr-group-label">Editors</div>
            {results.eds.map((e) => (
              <div key={e.id} className="sr-item" onClick={() => go({ screen: "profile", editorId: e.id })}>
                <Monogram name={e.name} size={30} tone="ink" />
                <div><div className="sr-title">{e.name}</div><div className="sr-sub">{e.email}</div></div>
              </div>
            ))}</>}
          {results.hs.length > 0 && <><div className="sr-group-label">Handles</div>
            {results.hs.map((h) => (
              <div key={h.id} className="sr-item" onClick={() => go({ screen: "channels" })}>
                <PlatformIcon platform={h.platform} size={28} />
                {/* The icon names the platform; repeating it in words said the
                    same thing twice (the standard set on Channels). */}
                <div><div className="sr-title">@{h.handle}</div><div className="sr-sub">{tierLabel(h.tier)}</div></div>
              </div>
            ))}</>}
          {!results.eds.length && !results.hs.length && <div className="sr-empty">No matches for "{q}"</div>}
        </div>
      )}
    </div>
  );
}

ReactDOM.createRoot(document.getElementById("root")).render(<App />);
