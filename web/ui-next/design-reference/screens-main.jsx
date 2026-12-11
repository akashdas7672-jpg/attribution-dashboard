/* ============================================================
   screens-main.jsx — Overview (hero), Editor Impact Tracker, Channels
   ============================================================ */
const { useState, useEffect, useRef, useMemo } = React;

/* ---- shared filter bar (platform / format / tier / replies) ---- */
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
      {show.tier && (
        <div className="pillgroup">
          {[["all", "All handles"], ["main", "Main"], ["alt", "Alt / clips"]].map(([v, l]) => (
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

/* ---- compute previous-period delta helper ---- */
function rangeDelta(curSum, key, filters) {
  const T = window.TRACKER;
  const len = filters.to - filters.from;
  const prev = T.filterPosts(T.POSTS, { ...filters, from: filters.from - len, to: filters.from });
  const prevSum = T.sumMetrics(prev);
  if (prev.length < 5 || !prevSum[key]) return null; // too thin to compare honestly
  const d = Math.round(((curSum[key] - prevSum[key]) / prevSum[key]) * 100);
  if (Math.abs(d) > 200) return null; // prior period too sparse to be a real comparison
  return d;
}

/* ===================== OVERVIEW ===================== */
function OverviewScreen() {
  const { filters, navigate } = window.useApp();
  const T = window.TRACKER;
  const posts = T.filterPosts(T.POSTS, filters);

  const mainPosts = posts.filter((p) => T.handleById(p.handleId).tier === "main");
  const altPosts = posts.filter((p) => T.handleById(p.handleId).tier === "alt");
  const mainSum = T.sumMetrics(mainPosts);
  const altSum = T.sumMetrics(altPosts);

  // what-changed (deterministic, last-7-days lens within range)
  const changes = useMemo(() => buildWhatChanged(T, filters), [filters.from, filters.to, filters.platform]);

  // hunt surprise: a non-video out-reaching most video by impressions
  const surprise = useMemo(() => {
    const nv = posts.filter((p) => !p.isVideo && !p.noise).sort((a, b) => b.impressions - a.impressions)[0];
    return nv;
  }, [posts]);

  // top performers preview
  const top = [...posts].sort((a, b) => T.rankMetric(b) - T.rankMetric(a)).slice(0, 5);

  return (
    <div className="page">
      <div className="page-head">
        <div className="eyebrow">What's working right now</div>
        <h1 className="page-title">Overview</h1>
        <p className="page-sub">The pulse across every FounderHQ handle and format. Everything below reflects your active date range and filters — paste this view's link to a teammate and they land exactly here.</p>
      </div>

      <FilterBar show={{ platform: true }} />

      {/* what changed */}
      <div className="section-head" style={{ margin: "6px 0 12px" }}>
        <div className="section-title">Since you last looked
          <span className="st-count">live</span>
        </div>
      </div>
      <div className="changed-strip">
        {changes.map((c, i) => (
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

      {/* summary cards */}
      <div className="summary-grid" style={{ marginTop: 22 }}>
        <SummaryCard tier="main" label="Founder's main handles" sum={mainSum} filters={filters} />
        <SummaryCard tier="alt" label="Alt / clipping network" sum={altSum} filters={filters} />
      </div>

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
            <div style={{ fontWeight: 700, fontSize: 16, marginTop: 5 }}>A {T.FORMATS[surprise.format].label.toLowerCase()} post is out-reaching video — "{surprise.title}"</div>
            <div style={{ fontSize: 13, color: "var(--ink-2)", marginTop: 4 }}>
              {fmtNum(surprise.impressions)} impressions on @{T.handleById(surprise.handleId).handle} · {T.PLATFORMS[surprise.platform].name} · over half the library is non-video — rank it by impressions, not views.
            </div>
          </div>
          <span className="open-link">Open →</span>
        </div>
      )}

      <div className="section-head">
        <div className="section-title">Top performers <span className="st-count">{posts.length} posts in range</span></div>
        <button className="btn btn-ghost" onClick={() => navigate({ screen: "tracker" })}>Open full tracker →</button>
      </div>
      <div className="card">
        <table className="tracker-table">
          <tbody>
            {top.map((p, i) => (
              <TrackerRow key={p.id} p={p} rank={i + 1} />
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function SummaryCard({ tier, label, sum, filters }) {
  const dV = rangeDelta(sum, tier === "main" ? "views" : "impressions", { ...filters, tier });
  return (
    <div className={"summary-card sc-" + tier}>
      <div className="sc-glow" />
      <div className="sc-tier">{tier === "main" ? "◆ MAIN PIPELINE" : "◇ ALT PIPELINE"}</div>
      <div className="sc-head">{label}</div>
      <div className="sc-metrics">
        <div>
          <div className="scm-label">Posts</div>
          <div className="scm-value">{fmtFull(sum.posts)}</div>
        </div>
        <div>
          <div className="scm-label">Views</div>
          <div className="scm-value">{fmtNum(sum.views)}</div>
        </div>
        <div>
          <div className="scm-label">Impressions</div>
          <div className="scm-value">{fmtNum(sum.impressions)}</div>
        </div>
      </div>
      <div className="sc-deltarow">
        {dV != null
          ? <><span className="sc-delta">{dV >= 0 ? "▲" : "▼"} {Math.abs(dV)}%</span><span>vs previous {Math.round((filters.to - filters.from) / 86400000)} days</span></>
          : <span style={{ opacity: .85 }}>{tier === "alt" ? "Mostly new — alt pipeline is still ramping" : "Building comparison history"}</span>}
      </div>
    </div>
  );
}

/* shared ranked row used by overview + tracker */
function TrackerRow({ p, rank, showRank = true }) {
  const { navigate } = window.useApp();
  const T = window.TRACKER;
  const h = T.handleById(p.handleId);
  const ed = p.editorId ? T.editorById(p.editorId) : null;
  return (
    <tr onClick={() => navigate({ screen: "detail", postId: p.id })}>
      {showRank && <td className="l rank-cell"><span className={rank <= 3 ? "rank-cell top" : ""}>{rank}</span></td>}
      <td className="l" style={{ minWidth: 260 }}>
        <div className="handle-cell">
          <PlatformIcon platform={p.platform} />
          <div>
            <div className="handle-name">{p.title}</div>
            <div className="handle-meta">@{h.handle} · {relTime(p.publishedAt)}</div>
          </div>
        </div>
      </td>
      <td className="l"><FormatTag format={p.format} /></td>
      <td className="metric-strong">{p.isVideo ? fmtNum(p.views) : <span className="metric-dim">—</span>}</td>
      <td>{fmtNum(p.impressions)}</td>
      <td className="metric-dim">{fmtNum(p.reach)}</td>
      <td className="l">
        {ed ? (
          <a className="editor-link" onClick={(e) => { e.stopPropagation(); navigate({ screen: "profile", editorId: ed.id }); }}>{ed.name}</a>
        ) : <span className="metric-dim">unattributed</span>}
      </td>
    </tr>
  );
}

/* ===================== TRACKER ===================== */
function TrackerScreen() {
  const { filters } = window.useApp();
  const T = window.TRACKER;
  const [sort, setSort] = useState("rank");
  const [dir, setDir] = useState("desc");

  let posts = T.filterPosts(T.POSTS, filters);
  const sorters = {
    rank: (a, b) => T.rankMetric(b) - T.rankMetric(a),
    views: (a, b) => b.views - a.views,
    impressions: (a, b) => b.impressions - a.impressions,
    reach: (a, b) => b.reach - a.reach,
    recent: (a, b) => b.publishedAt - a.publishedAt,
  };
  posts = [...posts].sort(sorters[sort] || sorters.rank);
  if (dir === "asc") posts.reverse();

  const setS = (k) => { if (sort === k) setDir(dir === "desc" ? "asc" : "desc"); else { setSort(k); setDir("desc"); } };
  const Arrow = ({ k }) => sort === k ? <span className="sort-ar"> {dir === "desc" ? "▾" : "▴"}</span> : null;

  return (
    <div className="page">
      <div className="page-head">
        <div className="eyebrow">The centerpiece</div>
        <h1 className="page-title">Editor Impact Tracker</h1>
        <p className="page-sub">Format-aware ranking: <b>video ranks by views, everything else by impressions</b> — both columns always shown. Replies & quote-RTs are excluded by default. Sort, filter and date all update together.</p>
      </div>

      <FilterBar show={{ platform: true, format: true, tier: true, replies: true }} />

      <div className="card">
        <table className="tracker-table">
          <thead>
            <tr>
              <th className="l">#</th>
              <th className="l">Content</th>
              <th className="l">Format</th>
              <th className="sortable" onClick={() => setS("views")}>Views<Arrow k="views" /></th>
              <th className="sortable" onClick={() => setS("impressions")}>Impressions<Arrow k="impressions" /></th>
              <th className="sortable" onClick={() => setS("reach")}>Reach<Arrow k="reach" /></th>
              <th className="l">Editor</th>
            </tr>
          </thead>
          <tbody>
            {posts.map((p, i) => <TrackerRow key={p.id} p={p} rank={i + 1} />)}
          </tbody>
        </table>
        {!posts.length && <div className="empty-state"><div className="es-title">No posts in this range</div><div className="es-sub">Widen the date range or clear a filter.</div></div>}
      </div>
    </div>
  );
}

/* ===================== CHANNELS ===================== */
function ChannelsScreen() {
  const { filters, navigate } = window.useApp();
  const T = window.TRACKER;
  const posts = T.filterPosts(T.POSTS, filters);

  const rows = T.HANDLES.map((h) => {
    const hp = posts.filter((p) => p.handleId === h.id);
    const s = T.sumMetrics(hp);
    return { h, ...s };
  }).filter((r) => r.posts > 0).sort((a, b) => (b.views + b.impressions) - (a.views + a.impressions));

  return (
    <div className="page">
      <div className="page-head">
        <div className="eyebrow">Where it's posted</div>
        <h1 className="page-title">Channels</h1>
        <p className="page-sub">Every handle ranked by total views and impressions over the active range. Main handles and the alt / clipping network, side by side.</p>
      </div>
      <FilterBar show={{ platform: true, tier: true }} />
      <div className="card">
        <table className="tracker-table">
          <thead>
            <tr>
              <th className="l">#</th>
              <th className="l">Handle</th>
              <th>Posts</th>
              <th>Views</th>
              <th>Impressions</th>
              <th>Reach</th>
              <th>Followers</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r, i) => (
              <tr key={r.h.id} onClick={() => navigate({ screen: "tracker", handleFocus: r.h.id })}>
                <td className="l rank-cell"><span className={i < 3 ? "rank-cell top" : ""}>{i + 1}</span></td>
                <td className="l">
                  <div className="handle-cell">
                    <PlatformIcon platform={r.h.platform} size={26} />
                    <div>
                      <div className="handle-name">@{r.h.handle} <TierBadge tier={r.h.tier} /></div>
                      <div className="handle-meta">{T.PLATFORMS[r.h.platform].name}</div>
                    </div>
                  </div>
                </td>
                <td>{fmtFull(r.posts)}</td>
                <td className="metric-strong">{r.views ? fmtNum(r.views) : <span className="metric-dim">—</span>}</td>
                <td>{fmtNum(r.impressions)}</td>
                <td className="metric-dim">{fmtNum(r.reach)}</td>
                <td className="metric-dim">{fmtNum(r.h.followers)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

/* ---- what-changed builder ---- */
function buildWhatChanged(T, filters) {
  const recent = T.filterPosts(T.POSTS, { ...filters, from: T.NOW - 7 * T.DAY, to: T.NOW });
  const out = [];
  const topNew = [...recent].sort((a, b) => T.rankMetric(b) - T.rankMetric(a))[0];
  if (topNew) {
    const h = T.handleById(topNew.handleId);
    out.push({
      kicker: "New top performer", icon: "★", color: "var(--cobalt)", soft: "var(--cobalt-soft)",
      title: `"${topNew.title}"`,
      detail: `${fmtNum(T.rankMetric(topNew))} ${topNew.isVideo ? "views" : "impressions"} · @${h.handle} · ${relTime(topNew.publishedAt)}`,
      onClick: () => window.__nav({ screen: "detail", postId: topNew.id }),
    });
  }
  const crossed = recent.filter((p) => p.isVideo && p.views >= 1e6).sort((a, b) => b.views - a.views)[0];
  if (crossed) {
    out.push({
      kicker: "Crossed 1M views", icon: "↗", color: "var(--green)", soft: "var(--green-soft)",
      title: `"${crossed.title}" passed ${fmtNum(crossed.views)}`,
      detail: `@${T.handleById(crossed.handleId).handle} · ${T.PLATFORMS[crossed.platform].name}`,
      onClick: () => window.__nav({ screen: "detail", postId: crossed.id }),
    });
  }
  const newlyLinked = recent.filter((p) => p.linked && p.editorId).sort((a, b) => T.rankMetric(b) - T.rankMetric(a))[0];
  if (newlyLinked) {
    const ed = T.editorById(newlyLinked.editorId);
    out.push({
      kicker: "Newly attributed", icon: "◷", color: "var(--magenta)", soft: "var(--magenta-soft)",
      title: `${ed.name}'s edit just linked`,
      detail: `Metrics now flowing for "${newlyLinked.title}" — see their profile`,
      onClick: () => window.__nav({ screen: "profile", editorId: ed.id }),
    });
  }
  const mover = [...recent].filter((p) => !p.isVideo && !p.noise).sort((a, b) => b.impressions - a.impressions)[0];
  if (mover) {
    out.push({
      kicker: "Sleeper climbing", icon: "▲", color: "var(--amber)", soft: "var(--amber-soft)",
      title: `Non-video mover on @${T.handleById(mover.handleId).handle}`,
      detail: `"${mover.title}" — ${fmtNum(mover.impressions)} impressions and rising`,
      onClick: () => window.__nav({ screen: "detail", postId: mover.id }),
    });
  }
  return out;
}

Object.assign(window, { FilterBar, OverviewScreen, TrackerScreen, ChannelsScreen, TrackerRow });
