/* ============================================================
   screens-editors.jsx — Editors list, Editor Profile, Content Detail
   ============================================================ */
const { useState, useEffect, useRef, useMemo } = React;

function affiliation(email) {
  const dom = email.split("@")[1] || "";
  if (dom.includes("agency")) return "Agency · editorial";
  if (dom.includes("agency")) return "Agency · creative";
  return dom;
}

function CopyChip({ email }) {
  const [copied, setCopied] = useState(false);
  return (
    <span className="email-chip">
      {email}
      <button className="copy-btn" title="Copy email" onClick={() => {
        navigator.clipboard && navigator.clipboard.writeText(email);
        setCopied(true); setTimeout(() => setCopied(false), 1400);
      }}>{copied ? "✓ copied" : "⧉"}</button>
    </span>
  );
}

/* ===================== EDITORS LIST ===================== */
function EditorsScreen() {
  const { filters, navigate, starred, toggleStar } = window.useApp();
  const T = window.TRACKER;
  const posts = T.filterPosts(T.POSTS, filters);
  const [sort, setSort] = useState("content");

  let rows = T.EDITORS.map((e) => ({ e, ...T.editorStats(e.id, posts), total: T.editorTotalCount(e.id) }))
    .filter((r) => r.total > 0);
  const sorters = {
    content: (a, b) => b.contentCount - a.contentCount,
    coverage: (a, b) => b.coverage - a.coverage,
    impressions: (a, b) => b.impressions - a.impressions,
  };
  rows.sort(sorters[sort]);
  // starred float to top
  rows.sort((a, b) => (starred.has(b.e.id) ? 1 : 0) - (starred.has(a.e.id) ? 1 : 0));

  const teamLinked = rows.reduce((s, r) => s + r.linkedCount, 0);
  const teamTotal = rows.reduce((s, r) => s + r.contentCount, 0);

  return (
    <div className="page">
      <div className="page-head">
        <div className="eyebrow">The differentiator</div>
        <h1 className="page-title">Editors</h1>
        <p className="page-sub">Every person crediting work in the main pipeline — contactable, with their body of work and how much of it has metrics linked. Recognition and insight, never a leaderboard.</p>
      </div>

      {/* team coverage banner */}
      <div className="invest-banner" style={{ marginBottom: 18 }}>
        <div className="monogram monogram-cobalt" style={{ width: 42, height: 42, fontSize: 18 }}>◷</div>
        <div className="ib-text">
          <div className="ib-title">Team coverage — {teamLinked} of {teamTotal} attributed items have metrics linked</div>
          <div className="ib-sub">Each Live Link added upstream in ClickUp lights up that editor's performance next sync. Coverage is shown per-person and in aggregate for planning — never ranked editor-vs-editor.</div>
        </div>
        <div style={{ width: 200 }}><CoverageBar linked={teamLinked} total={teamTotal} showLabel={false} height={10} /></div>
      </div>

      <div className="filterbar">
        <FilterBar show={{ platform: true }} />
      </div>
      <div className="filterbar" style={{ marginTop: -8 }}>
        <span style={{ fontSize: 12.5, fontWeight: 600, color: "var(--ink-3)" }}>Sort</span>
        <div className="pillgroup">
          {[["content", "Content count"], ["coverage", "Link coverage"], ["impressions", "Linked impressions"]].map(([v, l]) => (
            <button key={v} className={"pill" + (sort === v ? " active" : "")} onClick={() => setSort(v)}>{l}</button>
          ))}
        </div>
      </div>

      <div className="editor-grid">
        {rows.map((r) => {
          const lead = r.posts.some((p) => !p.isVideo) && !r.posts.every((p) => p.isVideo);
          return (
            <div key={r.e.id} className="card editor-card" onClick={() => navigate({ screen: "profile", editorId: r.e.id })}>
              <div className="ec-head">
                <Monogram name={r.e.name} size={46} tone="ink" />
                <div style={{ flex: 1 }}>
                  <div className="ec-name">{r.e.name}</div>
                  <div className="ec-email">{r.e.email}</div>
                </div>
                <button className={"ec-star" + (starred.has(r.e.id) ? " on" : "")}
                  onClick={(ev) => { ev.stopPropagation(); toggleStar(r.e.id); }} title="Star editor">★</button>
              </div>
              <CoverageBar linked={r.linkedCount} total={r.contentCount} height={7} compact />
              <div className="ec-stats">
                <div className="ec-stat">
                  <div className="ecs-v">{r.total}</div>
                  <div className="ecs-l">Content</div>
                </div>
                <div className="ec-stat">
                  <div className="ecs-v" style={{ color: "var(--cobalt)" }}>{fmtNum(r.impressions)}</div>
                  <div className="ecs-l">Impr · linked</div>
                </div>
                <div className="ec-stat">
                  <div className="ecs-v">{r.views ? fmtNum(r.views) : "—"}</div>
                  <div className="ecs-l">Views · linked</div>
                </div>
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}

/* ===================== EDITOR PROFILE ===================== */
function ProfileScreen({ editorId }) {
  const { filters, navigate, starred, toggleStar } = window.useApp();
  const T = window.TRACKER;
  const e = T.editorById(editorId);
  const [tab, setTab] = useState("work"); // work | worklist
  const [sort, setSort] = useState("perf");

  if (!e) return <div className="page"><div className="empty-state"><div className="es-title">Editor not found</div></div></div>;

  const posts = T.filterPosts(T.POSTS, filters);
  const st = T.editorStats(editorId, posts);
  const total = T.editorTotalCount(editorId);
  const leadImpr = st.posts.filter((p) => !p.isVideo).length >= st.posts.filter((p) => p.isVideo).length;

  // content list (format-aware)
  let work = [...st.posts];
  const sorters = {
    perf: (a, b) => T.rankMetric(b) - T.rankMetric(a),
    recent: (a, b) => b.publishedAt - a.publishedAt,
    linked: (a, b) => (b.linked ? 1 : 0) - (a.linked ? 1 : 0),
  };
  work.sort(sorters[sort]);

  // needs-link worklist (all-time, missing live link or drive)
  const needs = T.POSTS.filter((p) => p.editorId === editorId && (!p.hasLiveLink || !p.hasDrive));

  const coverageFull = st.contentCount > 0 && st.linkedCount === st.contentCount;
  const missing = st.contentCount - st.linkedCount;

  return (
    <div className="page">
      <a className="backlink" onClick={() => navigate({ screen: "editors" })}>← All editors</a>

      {/* A1 identity */}
      <div className="card">
        <div className="profile-header">
          <Monogram name={e.name} size={72} tone="cobalt" />
          <div className="ph-id">
            <div className="ph-name">{e.name}</div>
            <div className="ph-affil">{affiliation(e.email)} · discovered from ClickUp assignments</div>
            <div className="ph-contact">
              <CopyChip email={e.email} />
              <a className="btn btn-primary" href={safeHref("mailto:" + e.email + "?subject=Your edit performed — quick question")}>✉ Reach out</a>
              <button className={"btn btn-ghost" + (starred.has(e.id) ? "" : "")} onClick={() => toggleStar(e.id)}>
                <span style={{ color: starred.has(e.id) ? "var(--amber)" : "var(--ink-3)" }}>★</span> {starred.has(e.id) ? "Starred" : "Star"}
              </button>
            </div>
          </div>
          <div className="ph-count">
            <div className="phc-v">{total}</div>
            <div className="phc-l">Total content</div>
          </div>
        </div>

        {/* A2 coverage strip */}
        <div style={{ padding: "0 28px 24px" }}>
          <div className={"invest-banner" + (coverageFull ? " success" : "")}>
            <div className="ib-text">
              {coverageFull ? (
                <>
                  <div className="ib-title" style={{ color: "var(--green)" }}>All published items linked ✓</div>
                  <div className="ib-sub">Every piece {e.name.split(" ")[0]} is credited on has metrics flowing. This is the complete picture.</div>
                </>
              ) : (
                <>
                  <div className="ib-title">Metrics linked: {st.linkedCount} of {st.contentCount} items in range</div>
                  <div className="ib-sub">Add Live Links upstream to see performance for {missing} more of {e.name.split(" ")[0]}'s items → filling the link is how an editor unlocks their own performance data.</div>
                </>
              )}
              <div style={{ marginTop: 12, maxWidth: 460 }}>
                <CoverageBar linked={st.linkedCount} total={st.contentCount} showLabel={false} height={9} />
              </div>
            </div>
            {!coverageFull && (
              <button className="btn btn-primary" onClick={() => setTab("worklist")}>See {needs.length} needing a link →</button>
            )}
          </div>
        </div>
      </div>

      {/* A3 summed performance */}
      <div className="section-head"><div className="section-title">Performance <span className="st-count">linked content · active range</span></div></div>
      <div className="detail-metric-grid" style={{ gridTemplateColumns: "repeat(4,1fr)" }}>
        <MetricTile label={leadImpr ? "Impressions" : "Views"} value={leadImpr ? fmtNum(st.impressions) : (st.views ? fmtNum(st.views) : "—")} sub={`from ${st.linkedCount} linked items`} accent="var(--cobalt)" big />
        <MetricTile label={leadImpr ? "Views" : "Impressions"} value={leadImpr ? (st.views ? fmtNum(st.views) : "—") : fmtNum(st.impressions)} sub={`from ${st.linkedCount} linked items`} big />
        <MetricTile label="Reach" value={st.reach ? fmtNum(st.reach) : "—"} sub={`from ${st.linkedCount} linked items`} big />
        <MetricTile label="Engagement" value={st.engagement ? fmtNum(st.engagement) : "—"} sub={`from ${st.linkedCount} linked items`} big />
      </div>

      {/* A5 trajectory */}
      <Trajectory linkedPosts={st.linkedPosts} leadImpr={leadImpr} />

      {/* tabs: work / worklist */}
      <div className="section-head">
        <div className="pillgroup">
          <button className={"pill" + (tab === "work" ? " active" : "")} onClick={() => setTab("work")}>Their content · {st.contentCount}</button>
          <button className={"pill" + (tab === "worklist" ? " active" : "")} onClick={() => setTab("worklist")}>Needs your link · {needs.length}</button>
        </div>
        {tab === "work" && (
          <div className="pillgroup">
            {[["perf", "Performance"], ["recent", "Recent"], ["linked", "Linked first"]].map(([v, l]) => (
              <button key={v} className={"pill" + (sort === v ? " active" : "")} onClick={() => setSort(v)}>{l}</button>
            ))}
          </div>
        )}
      </div>

      {tab === "work" ? (
        <div className="card">
          {work.length ? (
            <table className="tracker-table">
              <thead>
                <tr>
                  <th className="l">Content</th><th className="l">Format</th>
                  <th>Views</th><th>Impressions</th><th>Reach</th>
                  <th className="l">Status</th><th className="l">Source</th>
                </tr>
              </thead>
              <tbody>
                {work.map((p) => (
                  <tr key={p.id} onClick={() => navigate({ screen: "detail", postId: p.id })}>
                    <td className="l" style={{ minWidth: 230 }}>
                      <div className="handle-cell">
                        <PlatformIcon platform={p.platform} />
                        <div>
                          <div className="handle-name">{p.title}</div>
                          <div className="handle-meta">@{T.handleById(p.handleId).handle} · {relTime(p.publishedAt)}</div>
                        </div>
                      </div>
                    </td>
                    <td className="l"><FormatTag format={p.format} /></td>
                    <td className={p.linked ? "metric-strong" : "metric-dim"}>{p.isVideo ? (p.linked ? fmtNum(p.views) : "·") : "—"}</td>
                    <td className={p.linked ? "" : "metric-dim"}>{p.linked ? fmtNum(p.impressions) : "·"}</td>
                    <td className="metric-dim">{p.linked ? fmtNum(p.reach) : "·"}</td>
                    <td className="l">
                      <span className={"linkchip " + (p.linked ? "linked" : "unlinked")}>{p.linked ? "● linked" : "○ not linked"}</span>
                    </td>
                    <td className="l">
                      {p.hasDrive ? <a className="open-link" href={safeHref(p.driveUrl)} target="_blank" onClick={(e) => e.stopPropagation()}>raw file ↗</a>
                        : <a className="editor-link" style={{ fontSize: 12.5 }} onClick={(e) => { e.stopPropagation(); setTab("worklist"); }}>add Live Link</a>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : (
            <div className="empty-state"><div className="es-title">No linked activity in this range</div><div className="es-sub">Widen the date range to see more of {e.name.split(" ")[0]}'s work.</div></div>
          )}
        </div>
      ) : (
        <Worklist needs={needs} editor={e} />
      )}
    </div>
  );
}

function Trajectory({ linkedPosts, leadImpr }) {
  const T = window.TRACKER;
  // group by week
  const enough = linkedPosts.length >= 4;
  if (!enough) {
    return (
      <div className="card" style={{ padding: "26px 24px", marginTop: 18 }}>
        <div className="section-title" style={{ fontSize: 16, marginBottom: 10 }}>Trajectory</div>
        <div style={{ display: "flex", gap: 16, alignItems: "center", color: "var(--ink-2)" }}>
          <div className="monogram monogram-soft" style={{ width: 40, height: 40, fontSize: 18 }}>◷</div>
          <div style={{ fontSize: 13.5, lineHeight: 1.5 }}>Trend builds as more items are linked and more time passes. We won't draw a line from {linkedPosts.length} point{linkedPosts.length === 1 ? "" : "s"} — that would imply signal it doesn't have yet.</div>
        </div>
      </div>
    );
  }
  const weeks = {};
  linkedPosts.forEach((p) => {
    const wk = Math.floor((T.NOW - p.publishedAt) / (7 * T.DAY));
    weeks[wk] = (weeks[wk] || 0) + (leadImpr ? p.impressions : p.views);
  });
  const keys = Object.keys(weeks).map(Number).sort((a, b) => b - a).slice(0, 8).reverse();
  const vals = keys.map((k) => weeks[k]);
  const max = Math.max(...vals, 1);
  const W = 760, H = 120, pad = 6;
  const pts = vals.map((v, i) => {
    const x = pad + (i / Math.max(vals.length - 1, 1)) * (W - pad * 2);
    const y = H - pad - (v / max) * (H - pad * 2);
    return [x, y];
  });
  const path = pts.map((p, i) => (i ? "L" : "M") + p[0].toFixed(1) + " " + p[1].toFixed(1)).join(" ");
  const area = path + ` L${pts[pts.length-1][0].toFixed(1)} ${H} L${pts[0][0].toFixed(1)} ${H} Z`;
  return (
    <div className="card" style={{ padding: "22px 24px", marginTop: 18 }}>
      <div className="section-title" style={{ fontSize: 16, marginBottom: 4 }}>Trajectory</div>
      <div style={{ fontSize: 12.5, color: "var(--ink-3)", marginBottom: 12 }}>{leadImpr ? "Impressions" : "Views"} on linked work, per week — your body of work accumulating.</div>
      <svg viewBox={`0 0 ${W} ${H}`} width="100%" height={H} preserveAspectRatio="none">
        <defs>
          <linearGradient id="trajg" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stopColor="var(--cobalt)" stopOpacity="0.18" />
            <stop offset="1" stopColor="var(--cobalt)" stopOpacity="0" />
          </linearGradient>
        </defs>
        <path d={area} fill="url(#trajg)" />
        <path d={path} fill="none" stroke="var(--cobalt)" strokeWidth="2.5" strokeLinejoin="round" strokeLinecap="round" />
        {pts.map((p, i) => <circle key={i} cx={p[0]} cy={p[1]} r="3.5" fill="#fff" stroke="var(--cobalt)" strokeWidth="2" />)}
      </svg>
    </div>
  );
}

function Worklist({ needs, editor }) {
  const T = window.TRACKER;
  const [cleared, setCleared] = useState(new Set());
  const list = needs.filter((p) => !cleared.has(p.id));
  return (
    <div className="card">
      <div style={{ padding: "16px 18px", borderBottom: "1px solid var(--line)", display: "flex", alignItems: "center", gap: 12 }}>
        <div style={{ flex: 1 }}>
          <div style={{ fontWeight: 700, fontSize: 14 }}>Needs your link — {list.length} item{list.length === 1 ? "" : "s"}</div>
          <div style={{ fontSize: 12.5, color: "var(--ink-2)", marginTop: 3 }}>Each deep-links to the exact ClickUp field. One paste, done — then the metrics light up next sync.</div>
        </div>
        {cleared.size > 0 && <span className="wl-suggest">{cleared.size} linked today</span>}
      </div>
      {list.length ? list.map((p) => (
        <div key={p.id} className="worklist-item">
          <PlatformIcon platform={p.platform} />
          <div style={{ flex: 1 }}>
            <div style={{ fontWeight: 600, fontSize: 13.5 }}>{p.title}</div>
            <div className="handle-meta">@{T.handleById(p.handleId).handle} · {T.FORMATS[p.format].label} · {relTime(p.publishedAt)}</div>
          </div>
          {!p.hasLiveLink && <span className="linkchip unlinked">no Live Link</span>}
          {!p.hasDrive && <span className="linkchip unlinked">no Drive asset</span>}
          {p.hasLiveLink && <span className="wl-suggest">Suggested link — confirm?</span>}
          <button className="btn btn-primary" style={{ padding: "7px 13px", fontSize: 12.5 }} onClick={() => setCleared(new Set([...cleared, p.id]))}>
            {p.hasLiveLink ? "Confirm ✓" : "Add link ↗"}
          </button>
        </div>
      )) : (
        <div className="empty-state"><div className="es-title" style={{ color: "var(--green)" }}>All caught up ✓</div><div className="es-sub">Every item {editor.name.split(" ")[0]} is credited on has its links. Nice.</div></div>
      )}
    </div>
  );
}

/* ===================== CONTENT DETAIL ===================== */
function DetailScreen({ postId }) {
  const { navigate } = window.useApp();
  const T = window.TRACKER;
  const p = T.POSTS.find((x) => x.id === postId);
  if (!p) return <div className="page"><div className="empty-state"><div className="es-title">Content not found</div></div></div>;
  const h = T.handleById(p.handleId);
  const ed = p.editorId ? T.editorById(p.editorId) : null;
  const F = T.FORMATS[p.format];

  return (
    <div className="page">
      <a className="backlink" onClick={() => navigate({ screen: "tracker" })}>← Back to tracker</a>
      <div className="card" style={{ padding: "24px 28px", marginBottom: 18 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 14, flexWrap: "wrap" }}>
          <PlatformIcon platform={p.platform} size={40} />
          <div style={{ flex: 1 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 9, marginBottom: 5 }}>
              <FormatTag format={p.format} /><TierBadge tier={h.tier} />
              <span className={"linkchip " + (p.linked ? "linked" : "unlinked")}>{p.linked ? "● metrics linked" : "○ not linked"}</span>
            </div>
            <div className="ph-name" style={{ fontSize: 26 }}>{p.title}</div>
            <div className="ph-affil">@{h.handle} · {T.PLATFORMS[p.platform].name} · published {fmtDate(p.publishedAt)}</div>
          </div>
          <a className="btn btn-primary" href={safeHref(p.permalink)} target="_blank">Open post ↗</a>
        </div>
      </div>

      <div className="detail-grid">
        <div>
          <div className="section-title" style={{ fontSize: 16, marginBottom: 12 }}>Full metrics</div>
          <div className="detail-metric-grid">
            <MetricTile label="Views" value={p.isVideo ? fmtFull(p.views) : "—"} sub={p.isVideo ? "ranking metric" : "non-video → ranked by impressions"} accent={p.isVideo ? "var(--cobalt)" : null} />
            <MetricTile label="Impressions" value={fmtFull(p.impressions)} sub={!p.isVideo ? "ranking metric" : ""} accent={!p.isVideo ? "var(--cobalt)" : null} />
            <MetricTile label="Reach" value={fmtFull(p.reach)} />
            <MetricTile label="Engagement" value={fmtFull(p.engagement)} sub={p.impressions ? pct(p.engagement / (p.isVideo ? p.views : p.impressions)) + " rate" : ""} />
          </div>
        </div>
        <div className="card" style={{ padding: "18px 20px" }}>
          <div className="section-title" style={{ fontSize: 15, marginBottom: 6 }}>Attribution & source</div>
          <div className="kv-row"><span className="kv-k">Editor</span><span className="kv-v">{ed ? <a className="editor-link" onClick={() => navigate({ screen: "profile", editorId: ed.id })}>{ed.name}</a> : "Unattributed"}</span></div>
          {ed && <div className="kv-row"><span className="kv-k">Contact</span><span className="kv-v"><a className="editor-link" href={safeHref("mailto:" + ed.email)}>{ed.email}</a></span></div>}
          <div className="kv-row"><span className="kv-k">Handle</span><span className="kv-v">@{h.handle} <TierBadge tier={h.tier} /></span></div>
          <div className="kv-row"><span className="kv-k">Format</span><span className="kv-v">{F.label} {F.isVideo ? "(video)" : "(non-video)"}</span></div>
          <div className="kv-row"><span className="kv-k">Published</span><span className="kv-v">{new Date(p.publishedAt).toLocaleDateString("en-US", { month: "long", day: "numeric", year: "numeric" })}</span></div>
          <div className="kv-row"><span className="kv-k">Permalink</span><span className="kv-v"><a className="editor-link" href={safeHref(p.permalink)} target="_blank">open ↗</a></span></div>
          <div className="kv-row"><span className="kv-k">Source asset</span><span className="kv-v">{p.hasDrive ? <a className="editor-link" href={safeHref(p.driveUrl)} target="_blank">raw file (Drive) ↗</a> : <span className="metric-dim">not linked</span>}</span></div>
          {ed && <a className="btn btn-primary" style={{ width: "100%", justifyContent: "center", marginTop: 14 }} href={safeHref("mailto:" + ed.email + "?subject=Your edit '" + p.title + "' — what worked?")}>✉ Reach out to {ed.name.split(" ")[0]}</a>}
        </div>
      </div>
    </div>
  );
}

Object.assign(window, { EditorsScreen, ProfileScreen, DetailScreen });
