/* ============================================================
   lib.jsx — shared UI atoms + helpers for the Tracker
   ============================================================ */
const { useState, useEffect, useRef, useMemo, createContext, useContext } = React;

/* shared app context (navigation, filters, starred) — created once */
const AppCtx = createContext(null);
const useApp = () => useContext(AppCtx);
window.AppCtx = AppCtx;
window.useApp = useApp;

/* ---------- formatters ---------- */
function fmtNum(n) {
  if (n === 0 || n == null) return "—";
  if (n >= 1e9) return (n / 1e9).toFixed(n >= 1e10 ? 0 : 1).replace(/\.0$/, "") + "B";
  if (n >= 1e6) return (n / 1e6).toFixed(n >= 1e7 ? 0 : 1).replace(/\.0$/, "") + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(n >= 1e4 ? 0 : 1).replace(/\.0$/, "") + "K";
  return String(Math.round(n));
}
function fmtFull(n) { return (n || 0).toLocaleString("en-US"); }
function fmtDate(ts) {
  return new Date(ts).toLocaleDateString("en-US", { month: "short", day: "numeric" });
}
function relTime(ts) {
  const d = Math.round((window.TRACKER.NOW - ts) / window.TRACKER.DAY);
  if (d <= 0) return "today";
  if (d === 1) return "yesterday";
  if (d < 7) return d + "d ago";
  if (d < 30) return Math.round(d / 7) + "w ago";
  return Math.round(d / 30) + "mo ago";
}
function pct(x) { return Math.round(x * 100) + "%"; }
function initials(name) {
  return name.split(/\s+/).slice(0, 2).map((w) => w[0]).join("").toUpperCase();
}

/* ---------- platform icon (geometric badge, not a logo) ---------- */
function PlatformIcon({ platform, size = 22 }) {
  const P = window.TRACKER.PLATFORMS[platform];
  const s = size;
  const glyphs = {
    instagram: (
      <g fill="none" stroke="#fff" strokeWidth={s * 0.09}>
        <rect x={s*0.24} y={s*0.24} width={s*0.52} height={s*0.52} rx={s*0.16} />
        <circle cx={s*0.5} cy={s*0.5} r={s*0.13} />
        <circle cx={s*0.66} cy={s*0.34} r={s*0.035} fill="#fff" stroke="none" />
      </g>
    ),
    tiktok: <text x="50%" y="52%" dy=".35em" textAnchor="middle" fontSize={s*0.5} fontWeight="900" fill="#fff" fontFamily="Archivo">♪</text>,
    youtube: <path d={`M${s*0.4} ${s*0.36} L${s*0.68} ${s*0.5} L${s*0.4} ${s*0.64} Z`} fill="#fff" />,
    twitter: <text x="50%" y="50%" dy=".34em" textAnchor="middle" fontSize={s*0.48} fontWeight="900" fill="#fff" fontFamily="Archivo">𝕏</text>,
    threads: <text x="50%" y="52%" dy=".34em" textAnchor="middle" fontSize={s*0.56} fontWeight="800" fill="#fff" fontFamily="Archivo">@</text>,
    linkedin: <text x="50%" y="50%" dy=".34em" textAnchor="middle" fontSize={s*0.42} fontWeight="900" fill="#fff" fontFamily="Archivo">in</text>,
    facebook: <text x="50%" y="50%" dy=".32em" textAnchor="middle" fontSize={s*0.6} fontWeight="900" fill="#fff" fontFamily="Archivo">f</text>,
  };
  return (
    <svg width={s} height={s} viewBox={`0 0 ${s} ${s}`} style={{ flex: "0 0 auto", display: "block" }}>
      <rect x="0" y="0" width={s} height={s} rx={s * 0.28} fill={P.color} />
      {glyphs[platform]}
    </svg>
  );
}

/* ---------- tier badge (main / alt) ---------- */
function TierBadge({ tier }) {
  const main = tier === "main";
  return (
    <span className={"tier-badge " + (main ? "tier-main" : "tier-alt")}>
      {main ? "MAIN" : "ALT"}
    </span>
  );
}

/* ---------- format tag ---------- */
function FormatTag({ format }) {
  const F = window.TRACKER.FORMATS[format];
  return (
    <span className={"fmt-tag" + (F.isVideo ? " fmt-video" : "")}>
      {F.isVideo && <span className="fmt-dot" />}
      {F.label}
    </span>
  );
}

/* ---------- coverage bar ---------- */
function CoverageBar({ linked, total, height = 8, showLabel = true, compact = false }) {
  const cov = total ? linked / total : 0;
  const full = total > 0 && linked === total;
  return (
    <div className="cov-wrap">
      {showLabel && (
        <div className={"cov-label" + (compact ? " cov-label-sm" : "")}>
          {full ? (
            <span className="cov-done">All published items linked ✓</span>
          ) : (
            <span><b>{linked}</b> of <b>{total}</b> items linked</span>
          )}
          {!compact && <span className="cov-pct">{pct(cov)}</span>}
        </div>
      )}
      <div className="cov-track" style={{ height }}>
        <div className={"cov-fill" + (full ? " cov-fill-done" : "")} style={{ width: Math.max(cov * 100, total ? 3 : 0) + "%" }} />
      </div>
    </div>
  );
}

/* ---------- metric tile ---------- */
function MetricTile({ label, value, sub, accent, big }) {
  return (
    <div className={"metric-tile" + (big ? " metric-tile-big" : "")}>
      <div className="metric-label">{label}</div>
      <div className="metric-value" style={accent ? { color: accent } : null}>{value}</div>
      {sub && <div className="metric-sub">{sub}</div>}
    </div>
  );
}

/* ---------- monogram ---------- */
function Monogram({ name, size = 44, tone = "ink" }) {
  return (
    <div className={"monogram monogram-" + tone} style={{ width: size, height: size, fontSize: size * 0.36 }}>
      {initials(name)}
    </div>
  );
}

/* ---------- delta chip ---------- */
function Delta({ value }) {
  if (value == null) return null;
  const up = value >= 0;
  return <span className={"delta " + (up ? "delta-up" : "delta-down")}>{up ? "▲" : "▼"} {Math.abs(value)}%</span>;
}

/* ---------- safe href (allowlist) ---------- */
function safeHref(url) {
  if (!url) return null;
  try {
    const u = new URL(url);
    if (!["http:", "https:", "mailto:"].includes(u.protocol)) return null;
    return url;
  } catch (e) { return null; }
}

Object.assign(window, {
  fmtNum, fmtFull, fmtDate, relTime, pct, initials, safeHref,
  PlatformIcon, TierBadge, FormatTag, CoverageBar, MetricTile, Monogram, Delta,
});
