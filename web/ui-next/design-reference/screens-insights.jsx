/* ============================================================
   screens-insights.jsx — Phase 4 descriptive patterns +
   Phase 5 econometric scaffold (honestly gated "warming up")
   ============================================================ */
const { useState, useEffect, useRef, useMemo } = React;
function InsightsScreen() {
  const { filters } = window.useApp();
  const T = window.TRACKER;
  const all = T.filterPosts(T.POSTS, { ...filters, from: 0, to: T.NOW, includeReplies: false });

  // --- descriptive patterns (correlational, sample-gated) ---
  const patterns = useMemo(() => buildPatterns(T, all), [all.length]);

  // --- readiness for econometric layer ---
  const published = all.length;
  const linked = all.filter((p) => p.linked).length;
  const linkCov = published ? linked / published : 0;
  const daysSpan = 74;
  const readiness = [
    { name: "Published volume", desc: "Posts with real metrics, per platform", met: false, val: `~${published} total`, target: "few thousand / platform" },
    { name: "History length", desc: "Continuous published Sprout history", met: false, val: `${daysSpan} days`, target: "≥ 90 days" },
    { name: "Attribution coverage", desc: "Live-Link join closing content → metrics", met: linkCov > 0.6, val: pct(linkCov), target: "well above today" },
    { name: "Join integrity", desc: "Permalink merge (Kliper/ClickUp → Sprout)", met: false, val: "partial", target: "most content joined" },
  ];
  const metCount = readiness.filter((r) => r.met).length;

  return (
    <div className="page">
      <div className="page-head">
        <div className="eyebrow">Patterns, honestly</div>
        <h1 className="page-title">Insights</h1>
        <p className="page-sub">Descriptive pattern-surfacing is live. The predictive / econometric layer is built but <b>switched off until the data can support it honestly</b> — anticipation done without misleading anyone.</p>
      </div>

      {/* Phase 4 descriptive */}
      <div className="section-head" style={{ marginTop: 6 }}>
        <div className="section-title">Descriptive patterns <span className="st-count">Phase 4 · live</span></div>
        <span style={{ fontSize: 12, color: "var(--ink-3)", fontWeight: 600 }}>Correlational hypotheses — a human interprets</span>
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
      <div style={{ fontSize: 12, color: "var(--ink-3)", marginTop: 12, lineHeight: 1.5, maxWidth: 720 }}>
        These are <b>correlations, not causes</b>. Segments below a minimum sample size are hidden rather than shown as noisy "patterns." No causal claims, no prescriptions — the tool surfaces, a person decides.
      </div>

      {/* Phase 5 gated */}
      <div className="section-head" style={{ marginTop: 36 }}>
        <div className="section-title">Driver modelling <span className="st-count">Phase 5 · scaffolded</span></div>
      </div>
      <div className="card">
        <div className="warming">
          <div className="warming-badge">◷ Warming up — {metCount} of {readiness.length} thresholds met</div>
          <div className="warming-title">Not enough data to model "what drives views" — honestly.</div>
          <div className="warming-sub">A causal model on ~30–75 days of sparse-attribution data would surface confounders (timing, algorithm, handle size, luck) as if they were causes, and produce confident, wrong prescriptions. The UI is built; it switches on by config when the data is ready — not by vibe.</div>
        </div>
        <div style={{ borderTop: "1px solid var(--line)" }}>
          {readiness.map((r, i) => (
            <div key={i} className="readiness-row">
              <div className={"rr-ico " + (r.met ? "rr-met" : "rr-wait")}>{r.met ? "✓" : "◷"}</div>
              <div style={{ flex: 1 }}>
                <div className="rr-name">{r.name}</div>
                <div className="rr-desc">{r.desc}</div>
              </div>
              <div className="rr-val">
                <div style={{ color: r.met ? "var(--green)" : "var(--ink)" }}>{r.val}</div>
                <div style={{ fontSize: 11, color: "var(--ink-3)", fontWeight: 500 }}>target: {r.target}</div>
              </div>
            </div>
          ))}
        </div>
        <div style={{ padding: "16px 18px", borderTop: "1px solid var(--line)", display: "flex", alignItems: "center", gap: 12, background: "var(--surface-2)" }}>
          <div style={{ fontSize: 12.5, color: "var(--ink-2)", lineHeight: 1.5 }}>
            <b>Descriptive first, predictive last.</b> When live, every read will carry sample sizes, confidence intervals, and a standing "directional, not deterministic" frame — with a person kept in the loop.
          </div>
        </div>
      </div>
    </div>
  );
}

function buildPatterns(T, posts) {
  const out = [];
  const seg = (fn) => posts.filter(fn);
  const avgImpr = (arr) => arr.length ? arr.reduce((s, p) => s + p.impressions, 0) / arr.length : 0;
  const avgEng = (arr) => arr.length ? arr.reduce((s, p) => s + p.engagement, 0) / arr.length : 0;

  // carousels vs reels on instagram (reach proxy)
  const igCar = seg((p) => p.platform === "instagram" && p.format === "CAROUSEL");
  const igReel = seg((p) => p.platform === "instagram" && p.format === "REEL");
  if (igCar.length >= 6 && igReel.length >= 6) {
    const r = avgEng(igCar) / Math.max(avgEng(igReel), 1);
    out.push({ stat: (r >= 1 ? "+" : "") + Math.round((r - 1) * 100) + "%", claim: "Instagram carousels tend to draw higher engagement-per-post than reels on the same handle.", conf: 2, n: igCar.length + igReel.length });
  }
  // threads text vs reels reach
  const thText = seg((p) => p.platform === "threads");
  if (thText.length >= 6) {
    out.push({ stat: fmtNum(avgImpr(thText)), claim: "Threads text posts average meaningful impressions — non-video over-indexes here, so rank it by impressions not views.", conf: 2, n: thText.length });
  }
  // shorts vs long video youtube
  const ytShort = seg((p) => p.format === "YT_SHORT");
  const ytLong = seg((p) => p.format === "YT_VIDEO");
  if (ytShort.length >= 5 && ytLong.length >= 4) {
    const r = (ytShort.reduce((s, p) => s + p.views, 0) / ytShort.length) / Math.max(ytLong.reduce((s, p) => s + p.views, 0) / ytLong.length, 1);
    out.push({ stat: r.toFixed(1) + "×", claim: "YouTube Shorts average more views per post than long-form — but watch-time isn't captured here, so this is reach, not value.", conf: 2, n: ytShort.length + ytLong.length });
  }
  // alt pipeline recency
  const alt = seg((p) => T.handleById(p.handleId).tier === "alt");
  if (alt.length >= 6) {
    out.push({ stat: fmtNum(avgImpr(alt)), claim: "The alt / clipping network's published posts average solid impressions, but much of its volume is still future-scheduled — read these as early signal.", conf: 1, n: alt.length });
  }
  return out;
}

Object.assign(window, { InsightsScreen });
