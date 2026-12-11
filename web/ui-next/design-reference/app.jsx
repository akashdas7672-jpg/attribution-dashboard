/* ============================================================
   app.jsx — shell: sidebar, top bar, routing, filter state,
   shareable URL (hash) sync, global search
   ============================================================ */
const { useState, useEffect, useRef, useMemo } = React;
const T = window.TRACKER;
const DAY = T.DAY, NOW = T.NOW;
const RANGES = { "7d": 7, "30d": 30, "90d": 90, all: 99999 };

function defaultFilters() {
  return { rangeKey: "30d", from: NOW - 30 * DAY, to: NOW, platform: "all", format: "all", tier: "all", includeReplies: false };
}

/* ---- hash serialize / parse for shareable views ---- */
function writeHash(route, filters) {
  const p = new URLSearchParams();
  p.set("s", route.screen);
  if (route.editorId) p.set("e", route.editorId);
  if (route.postId) p.set("p", route.postId);
  if (filters.rangeKey !== "30d") p.set("r", filters.rangeKey);
  if (filters.platform !== "all") p.set("pl", filters.platform);
  if (filters.format !== "all") p.set("f", filters.format);
  if (filters.tier !== "all") p.set("t", filters.tier);
  if (filters.includeReplies) p.set("rep", "1");
  const h = "#" + p.toString();
  if (("#" + window.location.hash.slice(1)) !== h) history.replaceState(null, "", h);
}
function parseHash() {
  const p = new URLSearchParams(window.location.hash.slice(1));
  if (![...p.keys()].length) return null;
  const f = defaultFilters();
  const rk = p.get("r"); if (rk && RANGES[rk]) { f.rangeKey = rk; f.from = rk === "all" ? 0 : NOW - RANGES[rk] * DAY; }
  if (p.get("pl")) f.platform = p.get("pl");
  if (p.get("f")) f.format = p.get("f");
  if (p.get("t")) f.tier = p.get("t");
  if (p.get("rep")) f.includeReplies = true;
  return { route: { screen: p.get("s") || "overview", editorId: p.get("e") || null, postId: p.get("p") || null }, filters: f };
}

function App() {
  const init = parseHash();
  const [route, setRoute] = useState(init ? init.route : { screen: "overview" });
  const [filters, setFiltersState] = useState(init ? init.filters : defaultFilters());
  const [starred, setStarred] = useState(() => {
    try { return new Set(JSON.parse(localStorage.getItem("vet_starred") || "[]")); } catch (e) { return new Set(); }
  });

  const navigate = (r) => { setRoute(r); document.querySelector(".main").scrollTop = 0; };
  const setFilters = (patch) => setFiltersState((f) => ({ ...f, ...patch }));
  const setRange = (rk) => setFilters({ rangeKey: rk, from: rk === "all" ? 0 : NOW - RANGES[rk] * DAY, to: NOW });
  const toggleStar = (id) => setStarred((s) => {
    const n = new Set(s); n.has(id) ? n.delete(id) : n.add(id);
    localStorage.setItem("vet_starred", JSON.stringify([...n])); return n;
  });

  useEffect(() => { window.__nav = navigate; }, []);
  useEffect(() => { writeHash(route, filters); }, [route, filters]);

  const ctx = { route, navigate, filters, setFilters, setRange, starred, toggleStar };

  const screens = {
    overview: <OverviewScreen />,
    tracker: <TrackerScreen />,
    channels: <ChannelsScreen />,
    editors: <EditorsScreen />,
    profile: <ProfileScreen editorId={route.editorId} />,
    detail: <DetailScreen postId={route.postId} />,
    insights: <InsightsScreen />,
  };

  return (
    <AppCtx.Provider value={ctx}>
      <div className="app">
        <Sidebar route={route} navigate={navigate} starred={starred} />
        <div className="main">
          <TopBar filters={filters} setRange={setRange} navigate={navigate} />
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
  tracker: <><path d="M4 19V10" /><path d="M10 19V5" /><path d="M16 19v-6" /><path d="M3 21h18" /></>,
  channels: <><circle cx="6" cy="6" r="2.5" /><circle cx="6" cy="18" r="2.5" /><circle cx="18" cy="12" r="2.5" /><path d="M8.5 6.5 15.5 11M8.5 17.5 15.5 13" /></>,
  editors: <><circle cx="9" cy="8" r="3.2" /><path d="M3.5 20a5.5 5.5 0 0 1 11 0" /><path d="M16 6.5a3 3 0 0 1 0 5.8M18 20a5 5 0 0 0-3-4.6" /></>,
  insights: <><path d="M3 3v18h18" /><path d="M7 14l3-4 3 2 4-6" /></>,
};

function Sidebar({ route, navigate, starred }) {
  const items = [
    ["overview", "Overview"], ["tracker", "Editor Impact Tracker"], ["channels", "Channels"],
    ["editors", "Editors"], ["insights", "Insights"],
  ];
  const active = (s) => route.screen === s || (s === "tracker" && route.screen === "detail") || (s === "editors" && route.screen === "profile");
  const counts = {
    tracker: T.POSTS.filter((p) => !p.noise).length,
    channels: T.HANDLES.length,
    editors: T.EDITORS.filter((e) => T.editorTotalCount(e.id) > 0).length,
  };
  return (
    <aside className="sidebar">
      <div className="brand">
        <div className="brand-mark">V</div>
        <div className="brand-name">Editor Impact<br />Tracker<small>FounderHQ · content intel</small></div>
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
        <div className="sf-row"><span className="sf-dot" /> Sprout synced · {relTime(NOW - 2 * 3600000)}</div>
        <div className="sf-row" style={{ marginTop: 6, opacity: .7 }}>Entities discovered from data — never hardcoded</div>
      </div>
    </aside>
  );
}

function TopBar({ filters, setRange, navigate }) {
  return (
    <div className="topbar">
      <GlobalSearch navigate={navigate} />
      <div className="spacer" />
      <div className="daterange">
        {["7d", "30d", "90d", "all"].map((r) => (
          <button key={r} className={filters.rangeKey === r ? "active" : ""} onClick={() => setRange(r)}>
            {r === "all" ? "All time" : "Last " + r.replace("d", "d")}
          </button>
        ))}
      </div>
    </div>
  );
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
    const eds = T.EDITORS.filter((e) => e.name.toLowerCase().includes(ql) || e.email.toLowerCase().includes(ql)).slice(0, 4);
    const hs = T.HANDLES.filter((h) => h.handle.toLowerCase().includes(ql)).slice(0, 4);
    const ps = T.POSTS.filter((p) => p.title.toLowerCase().includes(ql)).slice(0, 5);
    return { eds, hs, ps };
  }, [ql]);

  const go = (r) => { navigate(r); setQ(""); setOpen(false); };

  return (
    <div className="search" ref={ref}>
      <svg className="s-ico" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round"><circle cx="11" cy="11" r="7" /><path d="m20 20-3.2-3.2" /></svg>
      <input placeholder="Search an editor, handle, or content…" value={q}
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
                <div><div className="sr-title">@{h.handle}</div><div className="sr-sub">{T.PLATFORMS[h.platform].name} · {h.tier}</div></div>
              </div>
            ))}</>}
          {results.ps.length > 0 && <><div className="sr-group-label">Content</div>
            {results.ps.map((p) => (
              <div key={p.id} className="sr-item" onClick={() => go({ screen: "detail", postId: p.id })}>
                <PlatformIcon platform={p.platform} size={28} />
                <div><div className="sr-title">{p.title}</div><div className="sr-sub">@{T.handleById(p.handleId).handle} · {T.FORMATS[p.format].label}</div></div>
              </div>
            ))}</>}
          {!results.eds.length && !results.hs.length && !results.ps.length && <div className="sr-empty">No matches for "{q}"</div>}
        </div>
      )}
    </div>
  );
}

ReactDOM.createRoot(document.getElementById("root")).render(<App />);
