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
/* A MEASURED ZERO IS NOT A MISSING VALUE. This returned the em-dash for `0` as
   well as for null/undefined, so "this post got no views" and "we have no reading
   for this post" rendered identically and neither could be told from the other.
   web/effective.py makes the same distinction on the server ("A recorded zero is a
   measurement ... not an absence") and refuses to substitute for it; the formatter
   now agrees. Only null/undefined is unknown. */
function fmtNum(n) {
  if (n == null) return "—";
  if (n === 0) return "0";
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
/* Wall-clock recency for ingest/upload stamps. relTime measures against
   T.NOW — the DATA clock (coverage max), day-granular — which calls an
   upload from seconds ago "yesterday". Upload surfaces need minutes.
   (Promoted from screens-sync.jsx; Sync and Trends both use it.) */
function agoWall(ts) {
  const m = Math.round((Date.now() - ts) / 60000);
  if (m < 2) return "just now";
  if (m < 60) return `${m}m ago`;
  if (m < 36 * 60) return `${Math.round(m / 60)}h ago`;
  return fmtDate(ts);
}
/* Exact wall-clock in ET — the timezone the team posts on, so "when did this
   channel last post" is answerable rather than approximate. `relTime` gives
   "yesterday", which cannot distinguish 11pm from 1am on a posting schedule
   measured in hours. Both are shown: the exact stamp reads, the relative one
   hovers. `timeZone` is fixed to New York rather than the viewer's, because a
   posting time means the same thing to the whole team or it means nothing. */
const ET_ZONE = "America/New_York";
function fmtET(ts, { withYear = false } = {}) {
  if (ts == null) return "—";
  const d = ts instanceof Date ? ts : new Date(ts);
  if (Number.isNaN(d.getTime())) return "—";
  const date = d.toLocaleDateString("en-US", {
    timeZone: ET_ZONE, month: "short", day: "numeric",
    ...(withYear ? { year: "numeric" } : {}),
  });
  const time = d.toLocaleTimeString("en-US", {
    timeZone: ET_ZONE, hour: "numeric", minute: "2-digit",
  });
  return `${date}, ${time} ET`;
}

function pct(x) { return Math.round(x * 100) + "%"; }
function initials(name) {
  return name.split(/\s+/).slice(0, 2).map((w) => w[0]).join("").toUpperCase();
}

/* ---------- platform icon: the NETWORK'S OWN MARK ---------- */
/* Each path is the platform's official logo, drawn on a 24x24 grid and scaled to
   the requested size, on a rounded chip in that platform's brand colour.
   Replaces a set of stand-in glyphs (TikTok was a "\u266a" music note, Threads an "@",
   X a mathematical-double-struck letter) that read as placeholders because they
   were placeholders. Because every surface already renders through this one
   component, a table showing the mark no longer needs to repeat the platform's
   name beside it. */
const PLATFORM_PATHS = {
  instagram: "M12 0C8.74 0 8.333.015 7.053.072 5.775.132 4.905.333 4.14.63c-.789.306-1.459.717-2.126 1.384S.935 3.35.63 4.14C.333 4.905.131 5.775.072 7.053.012 8.333 0 8.74 0 12s.015 3.667.072 4.947c.06 1.277.261 2.148.558 2.913.306.788.717 1.459 1.384 2.126.667.666 1.336 1.079 2.126 1.384.766.296 1.636.499 2.913.558C8.333 23.988 8.74 24 12 24s3.667-.015 4.947-.072c1.277-.06 2.148-.262 2.913-.558.788-.306 1.459-.718 2.126-1.384.666-.667 1.079-1.335 1.384-2.126.296-.765.499-1.636.558-2.913.06-1.28.072-1.687.072-4.947s-.015-3.667-.072-4.947c-.06-1.277-.262-2.149-.558-2.913-.306-.789-.718-1.459-1.384-2.126C21.319 1.347 20.651.935 19.86.63c-.765-.297-1.636-.499-2.913-.558C15.667.012 15.26 0 12 0zm0 2.16c3.203 0 3.585.016 4.85.071 1.17.055 1.805.249 2.227.415.562.217.96.477 1.382.896.419.42.679.819.896 1.381.164.422.36 1.057.413 2.227.057 1.266.07 1.646.07 4.85s-.015 3.585-.074 4.85c-.061 1.17-.256 1.805-.421 2.227-.224.562-.479.96-.899 1.382-.419.419-.824.679-1.38.896-.42.164-1.065.36-2.235.413-1.274.057-1.649.07-4.859.07-3.211 0-3.586-.015-4.859-.074-1.171-.061-1.816-.256-2.236-.421-.569-.224-.96-.479-1.379-.899-.421-.419-.69-.824-.9-1.38-.165-.42-.359-1.065-.42-2.235-.045-1.26-.061-1.649-.061-4.844 0-3.196.016-3.586.061-4.861.061-1.17.255-1.814.42-2.234.21-.57.479-.96.9-1.381.419-.419.81-.689 1.379-.898.42-.166 1.051-.361 2.221-.421 1.275-.045 1.65-.06 4.859-.06l.045.03zm0 3.678a6.162 6.162 0 1 0 0 12.324 6.162 6.162 0 1 0 0-12.324zM12 16c-2.21 0-4-1.79-4-4s1.79-4 4-4 4 1.79 4 4-1.79 4-4 4zm7.846-10.405a1.441 1.441 0 0 1-2.88 0 1.44 1.44 0 0 1 2.88 0z",
  tiktok: "M12.525.02c1.31-.02 2.61-.01 3.91-.02.08 1.53.63 3.09 1.75 4.17 1.12 1.11 2.7 1.62 4.24 1.79v4.03c-1.44-.05-2.89-.35-4.2-.97-.57-.26-1.1-.59-1.62-.93-.01 2.92.01 5.84-.02 8.75-.08 1.4-.54 2.79-1.35 3.94-1.31 1.92-3.58 3.17-5.91 3.21-1.43.08-2.86-.31-4.08-1.03-2.02-1.19-3.44-3.37-3.65-5.71-.02-.5-.03-1-.01-1.49.18-1.9 1.12-3.72 2.58-4.96 1.66-1.44 3.98-2.13 6.15-1.72.02 1.48-.04 2.96-.04 4.44-.99-.32-2.15-.23-3.02.37-.63.41-1.11 1.04-1.36 1.75-.21.51-.15 1.07-.14 1.61.24 1.64 1.82 3.02 3.5 2.87 1.12-.01 2.19-.66 2.77-1.61.19-.33.4-.67.41-1.06.1-1.79.06-3.57.07-5.36.01-4.03-.01-8.05.02-12.07z",
  youtube: "M23.498 6.186a3.016 3.016 0 0 0-2.122-2.136C19.505 3.545 12 3.545 12 3.545s-7.505 0-9.377.505A3.017 3.017 0 0 0 .502 6.186C0 8.07 0 12 0 12s0 3.93.502 5.814a3.016 3.016 0 0 0 2.122 2.136c1.871.505 9.376.505 9.376.505s7.505 0 9.377-.505a3.015 3.015 0 0 0 2.122-2.136C24 15.93 24 12 24 12s0-3.93-.502-5.814zM9.545 15.568V8.432L15.818 12l-6.273 3.568z",
  x: "M18.901 1.153h3.68l-8.04 9.19L24 22.846h-7.406l-5.8-7.584-6.638 7.584H.474l8.6-9.83L0 1.154h7.594l5.243 6.932ZM17.61 20.644h2.039L6.486 3.24H4.298Z",
  threads: "M12.186 24h-.007c-3.581-.024-6.334-1.205-8.184-3.509C2.35 18.44 1.5 15.586 1.472 12.01v-.017c.03-3.579.879-6.43 2.525-8.482C5.845 1.205 8.6.024 12.18 0h.014c2.746.02 5.043.725 6.826 2.098 1.677 1.29 2.858 3.13 3.509 5.467l-2.04.569c-1.104-3.96-3.898-5.984-8.304-6.015-2.91.022-5.11.936-6.54 2.717C4.307 6.504 3.616 8.914 3.589 12c.027 3.086.718 5.496 2.057 7.164 1.43 1.783 3.631 2.698 6.54 2.717 2.623-.02 4.358-.631 5.8-2.045 1.647-1.613 1.618-3.593 1.09-4.798-.31-.71-.873-1.3-1.634-1.75-.192 1.352-.622 2.446-1.284 3.272-.886 1.102-2.14 1.704-3.73 1.79-1.202.065-2.361-.218-3.259-.801-1.063-.689-1.685-1.74-1.752-2.964-.065-1.19.408-2.285 1.33-3.082.88-.76 2.119-1.207 3.583-1.291a13.853 13.853 0 0 1 3.02.142c-.126-.742-.375-1.332-.75-1.757-.513-.586-1.308-.885-2.359-.892h-.029c-.844 0-1.992.232-2.721 1.32L7.734 7.847c.98-1.454 2.568-2.256 4.478-2.256h.044c3.194.02 5.097 1.975 5.287 5.388.108.046.216.094.321.142 1.49.7 2.58 1.761 3.154 3.07.797 1.82.871 4.79-1.548 7.158-1.85 1.81-4.094 2.628-7.277 2.65Zm1.003-11.69c-.242 0-.487.007-.739.021-1.836.103-2.98.946-2.916 2.143.067 1.256 1.452 1.839 2.784 1.767 1.224-.065 2.818-.543 3.086-3.71a10.5 10.5 0 0 0-2.215-.221Z",
  linkedin: "M20.447 20.452h-3.554v-5.569c0-1.328-.027-3.037-1.852-3.037-1.853 0-2.136 1.445-2.136 2.939v5.667H9.351V9h3.414v1.561h.046c.477-.9 1.637-1.85 3.37-1.85 3.601 0 4.267 2.37 4.267 5.455v6.286zM5.337 7.433a2.062 2.062 0 0 1-2.063-2.065 2.064 2.064 0 1 1 2.063 2.065zm1.782 13.019H3.555V9h3.564v11.452zM22.225 0H1.771C.792 0 0 .774 0 1.729v20.542C0 23.227.792 24 1.771 24h20.451C23.2 24 24 23.227 24 22.271V1.729C24 .774 23.2 0 22.222 0h.003z",
  facebook: "M24 12.073c0-6.627-5.373-12-12-12s-12 5.373-12 12c0 5.99 4.388 10.954 10.125 11.854v-8.385H7.078v-3.47h3.047V9.43c0-3.007 1.792-4.669 4.533-4.669 1.312 0 2.686.235 2.686.235v2.953H15.83c-1.491 0-1.956.925-1.956 1.874v2.25h3.328l-.532 3.47h-2.796v8.385C19.612 23.027 24 18.062 24 12.073z",
};
PLATFORM_PATHS.twitter = PLATFORM_PATHS.x;

function PlatformIcon({ platform, size = 22, title }) {
  const P = window.TRACKER.PLATFORMS[platform] || { color: "#71717a" };
  const s = size;
  const d = PLATFORM_PATHS[platform];
  const label = title || (P.name || platform || "");
  return (
    <svg width={s} height={s} viewBox={`0 0 ${s} ${s}`} role="img" aria-label={label}
      style={{ flex: "0 0 auto", display: "block" }}>
      <title>{label}</title>
      <rect x="0" y="0" width={s} height={s} rx={s * 0.28} fill={P.color} />
      {d && (
        /* 24-grid mark, inset to ~62% of the chip so every platform's mark reads
           at the same optical weight regardless of how much of its own 24-grid
           the logo fills. */
        <g transform={`translate(${s * 0.19} ${s * 0.19}) scale(${(s * 0.62) / 24})`}>
          <path d={d} fill="#fff" />
        </g>
      )}
    </svg>
  );
}

/* ---------- sortable table headers (ONE implementation) ---------- */
/* The comparator is tablesort.js (plain JS, node-testable — see
   tests/web/test_tablesort.py). This is the React skin over it: a <th> that
   shows which column is active and which way, and a hook holding {key,dir}.

   Usage:
     const [sort, onSort] = useTableSort("total_views");
     const rows = useSortedRows(raw, sort, { tiebreak: "handle" });
     <SortTh k="posts" sort={sort} onSort={onSort}>Posts</SortTh>
*/
function useTableSort(defaultKey, defaultDir = "desc") {
  const [sort, setSort] = useState({ key: defaultKey, dir: defaultDir });
  const onSort = (k) => setSort((s) => window.VD_SORT.nextSort(s, k));
  return [sort, onSort];
}

function useSortedRows(rows, sort, opts) {
  const get = opts && opts.get;
  const tiebreak = opts && opts.tiebreak;
  return useMemo(
    () => window.VD_SORT.sortRows(rows, sort, get, { tiebreak }),
    [rows, sort && sort.key, sort && sort.dir, tiebreak],
  );
}

function SortTh({ k, sort, onSort, className, title, children }) {
  const active = sort && sort.key === k;
  const dir = active ? sort.dir : null;
  return (
    <th className={(className ? className + " " : "") + "sortable" + (active ? " sorted" : "")}
      onClick={() => onSort(k)}
      role="columnheader"
      aria-sort={active ? (dir === "desc" ? "descending" : "ascending") : "none"}
      tabIndex={0}
      onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onSort(k); } }}
      title={title || "Click to sort"}>
      {children}<span className="sort-ar" aria-hidden="true">{active ? (dir === "desc" ? " \u25be" : " \u25b4") : ""}</span>
    </th>
  );
}

/* ---------- A.I.R. brands (the four FounderHQ-portfolio brands) ----------
   Classification is server-side (api.py _tier, from A.I.R.'s brand). This map is
   presentation only.

   THE LABELS ARE A.I.R.'S, VERBATIM (operator, 2026-09-24). They used to be
   Pulse inventions — "Founder's Main", "Int'l", "Alt" — which meant the same four
   things had two sets of names across two dashboards and no way to tell whether
   a difference in a number was a difference in scope. A.I.R. calls them
   FounderHQ(TM), FV Video Experience, FV International and FV Unofficial, so that
   is what these say, spelled out and never abbreviated.

   "main"/"alt" are kept as legacy aliases so any stray 2-way value still renders. */
const TIER_META = {
  founder_main:        { label: "FounderHQ\u2122",        badge: "FOUNDERHQ", cls: "tier-main" },
  video_experience: { label: "FV Video Experience", badge: "FV VIDEO EXPERIENCE", cls: "tier-video" },
  international:    { label: "FV International",    badge: "FV INTERNATIONAL", cls: "tier-intl" },
  alt:              { label: "FV Unofficial",       badge: "FV UNOFFICIAL", cls: "tier-alt" },
  main:             { label: "FounderHQ\u2122",        badge: "FOUNDERHQ", cls: "tier-main" },
  // A brand A.I.R. holds that is not on the FounderHQ axis (ValleyPals, Wine
  // Library, World of VF, Cards & Comics, WillowText, JMG). Rendered as its own
  // thing so another portfolio's brands can never wear FounderHQ's labels.
  other:            { label: "Other portfolio",     badge: "OTHER",   cls: "tier-other" },
};
const tierMeta = (t) => TIER_META[t] || TIER_META.alt;
const tierLabel = (t) => tierMeta(t).label;
function TierBadge({ tier }) {
  const m = tierMeta(tier);
  return <span className={"tier-badge " + m.cls}>{m.badge}</span>;
}

/* ---------- automated (non-human entity) tag ----------
   Larry / Perplexity Computers rank inline with human editors but must never be
   mistaken for people; callers render this beside the name when is_automated. */
function AutomatedBadge() {
  return (
    <span className="automated-badge"
      title="Automated, non-human credit entity — ranks inline with editors but is not a person.">
      ⚙ automated
    </span>
  );
}

/* ---------- provenance-unverified tag (D3) ----------
   is_automated could not be resolved for this request (a hosted DB served after a deploy but
   before the next sync applies the column). We assert NEITHER human nor automated: showing
   "human" is the fail-open this replaced, and showing "automated" would label real people as
   machines over a metadata gap. Self-healing — it disappears on the next sync. */
function UnverifiedBadge() {
  return (
    <span className="unverified-badge"
      title="Provenance unverified — this deployment could not confirm whether this credit entity is a person or an automated agent. It resolves on the next sync.">
      ? unverified
    </span>
  );
}

/* ---------- format tag ---------- */
function FormatTag({ format }) {
  const F = window.TRACKER.FORMATS[format] || { label: format || "—", isVideo: false };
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

/* ---------- metric literacy (ⓘ tooltips) ----------
   ONE copy table + ONE component for every metric label in the app — hover
   opens, click/tap pins (mobile has no hover), outside-tap / scroll / Escape
   dismiss, keyboard-focusable. The bubble renders through a portal at fixed
   coordinates so no card/grid overflow:hidden can clip it. */
const METRIC_HELP = {
  impressions: "How many times this was shown — one person scrolling past twice counts as 2.",
  views: "How many times this was watched.",
  // Static formats (IG Carousel / BSU): the views number IS impressions.
  views_derived: "Image posts don't have video views, so we show impressions here — how many times it was seen.",
  reach: "How many unique accounts saw this — each person counts once, no matter how often.",
  engagement: "Likes, comments, shares, saves — interactions.",
};
const BUBBLE_W = 230;

function MetricInfo({ metric, derived, label }) {
  const copy = METRIC_HELP[metric === "views" && derived ? "views_derived" : metric];
  const [pinned, setPinned] = useState(false);
  const [hover, setHover] = useState(false);
  const [pos, setPos] = useState(null);
  const btnRef = useRef(null);
  const idRef = useRef("mi-" + Math.random().toString(36).slice(2, 8));
  const open = !!copy && (pinned || hover);

  useEffect(() => {
    if (!open || !btnRef.current) return;
    const r = btnRef.current.getBoundingClientRect();
    const cx = r.left + r.width / 2;
    const left = Math.max(10, Math.min(cx - BUBBLE_W / 2, window.innerWidth - BUBBLE_W - 10));
    setPos({ left, top: r.bottom + 9, tailX: Math.max(14, Math.min(cx - left, BUBBLE_W - 14)) });
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const close = () => { setPinned(false); setHover(false); };
    const onDoc = (e) => { if (btnRef.current && !btnRef.current.contains(e.target)) close(); };
    document.addEventListener("pointerdown", onDoc, true);
    window.addEventListener("scroll", close, true);
    window.addEventListener("resize", close);
    return () => {
      document.removeEventListener("pointerdown", onDoc, true);
      window.removeEventListener("scroll", close, true);
      window.removeEventListener("resize", close);
    };
  }, [open]);

  if (!copy) return null;
  return (
    <>
      <button
        type="button" ref={btnRef} className="mi-btn"
        aria-label={`What does ${label || metric} mean?`}
        aria-expanded={open} aria-describedby={open ? idRef.current : undefined}
        onMouseEnter={() => setHover(true)} onMouseLeave={() => setHover(false)}
        onFocus={() => setHover(true)} onBlur={() => { setHover(false); setPinned(false); }}
        onClick={(e) => {
          e.stopPropagation(); // metric labels sit inside sortable headers
          if (pinned) { setPinned(false); setHover(false); } else setPinned(true);
        }}
        onKeyDown={(e) => { if (e.key === "Escape") { setPinned(false); setHover(false); } }}
      >ⓘ</button>
      {open && pos && window.createPortal(
        <span className="mi-bubble" role="tooltip" id={idRef.current}
          style={{ left: pos.left, top: pos.top }}>
          <span className="mi-tail" style={{ left: pos.tailX - 5 }} aria-hidden="true" />
          {copy}
        </span>,
        document.body,
      )}
    </>
  );
}

/* ---------- metric tile ---------- */
function MetricTile({ label, value, sub, accent, big, info, infoDerived }) {
  return (
    <div className={"metric-tile" + (big ? " metric-tile-big" : "")}>
      <div className="metric-label">{label}{info && <MetricInfo metric={info} derived={infoDerived} label={typeof label === "string" ? label : info} />}</div>
      <div className="metric-value" style={accent ? { color: accent } : null}>{value}</div>
      {sub && <div className="metric-sub">{sub}</div>}
    </div>
  );
}

/* ---------- views ----------
   ONE METRIC: A.I.R.'s `views`. Render it for every format, always.

   THIS CELL USED TO HIDE THE NUMBER IT WAS GIVEN. It read
   `isVideo ? fmtNum(views) : <span>—</span>`, so a STATIC post rendered an
   em-dash no matter what it held. Live effect on Overview -> Top performers
   (2026-09-29): the #1 row, a Facebook post with 9,590,754 views, displayed as
   "—", and a post with no visible number cannot be read as a top performer at
   all. The row beneath it — a reel, so `isVideo` — showed 9.2M normally.

   The premise was a Pulse-era split between "video views" and "impressions".
   A.I.R. retired it: it has ONE reach metric and it is `views` (see
   web/effective.py, and DATA-STANDARDS rule 2 "ONE metric: A.I.R.'s views ...
   No format list"). The backend collapsed to `COALESCE(views, impressions)` on
   2026-09-25; this cell kept the old taxonomy and masked the result.

   `viewsAreImpressions` is gone with it, not merely unused. A.I.R.'s
   `impressions` column is a MIRROR of views on LI/X and 0 everywhere else, so
   the "≈ static format" footnote annotated a distinction that no longer exists
   and implied the figure was a substitute when it is the metric itself. */
function ViewsCell({ views }) {
  return fmtNum(views);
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

/* ---------- archival boundary (mirror of index_store.archival_cutoff) ---------- */
/* The server labels evidence archival when it is older than a rolling 365-day
   window before the index's coverage_through (decided 2026-07-17). The badge must
   show THAT boundary — the calendar-year slice it replaced contradicted the flags
   for prior-year-but-inside-window material. Derived, never literal, from the same
   coverage line the server derived the flag from. */
function archivalCutoffIso(coverageThrough) {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(coverageThrough || ""));
  if (!m) return "";
  const d = new Date(Date.UTC(+m[1], +m[2] - 1, +m[3]));
  d.setUTCDate(d.getUTCDate() - 365);
  return d.toISOString().slice(0, 10);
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
  fmtNum, fmtFull, fmtDate, relTime, agoWall, pct, initials, safeHref, archivalCutoffIso,
  fmtET, PlatformIcon, PLATFORM_PATHS, SortTh, useTableSort, useSortedRows, TierBadge, AutomatedBadge, UnverifiedBadge, tierLabel, tierMeta, FormatTag, CoverageBar, MetricTile, Monogram, Delta,
  ViewsCell, MetricInfo, METRIC_HELP,
});
