/* ============================================================
   screens-trends.jsx — Trends (#s=trends)

   The Drive-fed daily trend report (report-mirror stream, schema
   "trend-report-dashboard" v1/v2), rendered for BROWSING: raw trends +
   numbers, one report per day, date-switchable. The ACT surface is
   Insights → Ideas (plays composed from the audited trend→corpus
   matches) — this screen deliberately links there instead of fusing.

   Port notes: this is TrendDashboard.jsx from the Pulse package
   (pulse/TrendDashboard.jsx), restyled from Tailwind utilities onto
   the house tokens (.trd-* classes in styles.css) — structure, sorting,
   defensive rendering and the schema_version>3 refusal kept intact.
   Cards stay per-row/per-card components so a future action button can
   grow on one without restructuring (Slice C design-ahead ask).

   v2 (2026-07-23) adds two cards, rendered only when their objects exist
   so mixed v1/v2 history keeps rendering: TrdLinkedIn (native discovery,
   deliberately isolated — never cross-linked with TikTok/IG/X) and
   TrdFounderRadar (brand-mention monitor — raw mention data only, no
   generated Founder-voice content, no quote-matching). Neither carries
   thumbnails.

   v3 slice 2 (2026-07-27) splits the screen into four deep-linkable
   sub-tabs (#s=trends&tab=<slug>), copying the Insights strip pattern
   (INSIGHTS_TABS / .itab-strip / panels kept mounted and toggled with
   `hidden`, so a tab flip never refetches the day):
     Trends  — TrendReportView, unchanged EXCEPT Founder Radar moved out.
     Topic Watch — TrdTopicWatch, the `topic_watch` object (watchlist chips,
               per-topic per-platform top posts). Phase 3a: the search box
               matches the watchlist and makes NO network call; live scanning
               is 3b.
     Founder Radar — the SAME TrdFounderRadar component, just mounted here
                  instead of inside the report body. Not rewritten.
     Today   — TrdToday, the `today` object (hero day, volume tiles, the
               single precog callout, the lookahead runway).
   New v3 copy uses hyphens, never em/en dashes (handshake directive); the
   pre-v3 copy above and in the v1/v2 cards is left exactly as it was.
   Preview class names are carried over onto trd-* house classes, the same
   way v1/v2 were ported — bare .tt/.la/.big from the preview would collide
   in this shared stylesheet.
   ============================================================ */
const { useState, useEffect, useMemo } = React;
const T = window.TRACKER; // data.js loads first (main.jsx import order)

const trdNum = (v) => (typeof v === "number" && !Number.isNaN(v) ? v : null);
const trdArr = (v) => (Array.isArray(v) ? v : []);
const trdStr = (v) => (typeof v === "string" ? v : "");

/* Real platform marks, lifted from the v3 preview's LOGO/plogo helper.
   Deliberately NOT lib.jsx's PlatformIcon: that one is documented as a
   "geometric badge, not a logo" (a ♪ / 𝕏 / in glyph on a house-colour
   chip) and is used app-wide, so recolouring it to real brand marks
   would restyle every other screen. This one is Trends-local.
   Unknown platform -> null, so a tile with a new platform name renders
   its label without a mark instead of throwing. */
function TrdLogo({ platform, size = 14 }) {
  const p = trdStr(platform).toLowerCase();
  const box = { width: size, height: size, verticalAlign: "-2px", flex: "0 0 auto" };
  if (p === "tiktok") {
    return (
      <svg viewBox="0 0 24 24" style={box} aria-hidden="true">
        <path fill="#010101" d="M16.9 5.6a4.9 4.9 0 0 1-1.2-3.2h-3.3v13.1a2.4 2.4 0 1 1-1.7-2.3v-3.4a5.8 5.8 0 1 0 5 5.7V9.2a8 8 0 0 0 4.3 1.3V7.2a4.8 4.8 0 0 1-3.1-1.6Z" />
      </svg>
    );
  }
  if (p === "x" || p === "twitter") {
    return (
      <svg viewBox="0 0 24 24" style={box} aria-hidden="true">
        <path fill="#010101" d="M18.9 2H22l-7.6 8.7L23 22h-6.9l-5.4-7-6.2 7H1.4l8.1-9.3L1 2h7.1l4.9 6.4L18.9 2Zm-2.4 18h1.9L7.6 4H5.6l10.9 16Z" />
      </svg>
    );
  }
  if (p === "instagram") {
    return (
      <svg viewBox="0 0 24 24" style={box} aria-hidden="true">
        <defs>
          <radialGradient id="trd-igg" cx="30%" cy="107%" r="140%">
            <stop offset="0" stopColor="#fed576" /><stop offset=".26" stopColor="#f47133" />
            <stop offset=".61" stopColor="#bc3081" /><stop offset="1" stopColor="#4c63d2" />
          </radialGradient>
        </defs>
        <rect x="2" y="2" width="20" height="20" rx="6" fill="url(#trd-igg)" />
        <rect x="6" y="6" width="12" height="12" rx="4" fill="none" stroke="#fff" strokeWidth="1.7" />
        <circle cx="12" cy="12" r="3.1" fill="none" stroke="#fff" strokeWidth="1.7" />
        <circle cx="17" cy="7" r="1.2" fill="#fff" />
      </svg>
    );
  }
  if (p === "linkedin") {
    return (
      <svg viewBox="0 0 24 24" style={box} aria-hidden="true">
        <rect width="24" height="24" rx="4" fill="#0A66C2" />
        <path fill="#fff" d="M7.1 9.4H4.5V19h2.6V9.4Zm-1.3-1.2a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3ZM19.5 19v-5.3c0-2.7-1.4-3.9-3.4-3.9-1.5 0-2.2.8-2.6 1.4V9.4H11V19h2.6v-5c0-1.3.3-2.1 1.5-2.1s1.4.9 1.4 2.1V19h3Z" />
      </svg>
    );
  }
  if (p === "reddit") {
    return (
      <svg viewBox="0 0 24 24" style={box} aria-hidden="true">
        <circle cx="12" cy="12" r="11" fill="#FF4500" />
        <path fill="#fff" d="M19 12a1.6 1.6 0 0 0-2.7-1.1 7.9 7.9 0 0 0-4.1-1.3l.7-3.3 2.3.5a1.15 1.15 0 1 0 .1-.9l-2.8-.6-.9 3.9a8 8 0 0 0-4.2 1.3A1.6 1.6 0 1 0 5 14.4v.4c0 2.2 2.6 4 5.8 4s5.8-1.8 5.8-4v-.4A1.6 1.6 0 0 0 19 12ZM8.9 13a1 1 0 1 1 2 0 1 1 0 0 1-2 0Zm5.7 2.8c-.7.7-2.1.8-2.6.8s-1.9 0-2.6-.8a.28.28 0 0 1 .4-.4c.4.4 1.4.6 2.2.6s1.7-.2 2.2-.6a.28.28 0 1 1 .4.4Zm-.2-1.8a1 1 0 1 1 0-2 1 1 0 0 1 0 2Z" />
      </svg>
    );
  }
  return null;
}

/* engagement objects vary by platform (likes/comments/shares on LinkedIn,
   score/comments on Reddit, likes/reposts/replies on X, likes/comments on
   Instagram) — render whatever numeric keys are actually there instead of
   guessing a fixed shape. */
function trdEngagement(e) {
  if (!e || typeof e !== "object" || Array.isArray(e)) return "—";
  const parts = Object.entries(e)
    .filter(([, v]) => typeof v === "number" && !Number.isNaN(v))
    .map(([k, v]) => `${v} ${k}`);
  return parts.length > 0 ? parts.join(" · ") : "—";
}

/* Thumbnail with the honest degrade: a broken/missing image becomes a
   labelled "▶ open" tile that still links out. Cached thumbs are served
   from /api/trends/thumb/... (rewritten at ingest); a fetch-miss at
   ingest keeps the original CDN URL, which may be expired — exactly the
   case this fallback exists for. broken resets when src changes: date
   switches and column re-sorts hand this tree position a DIFFERENT image,
   which deserves its own attempt. */
function TrdThumb({ src, href, alt, size }) {
  const [broken, setBroken] = useState(false);
  useEffect(() => { setBroken(false); }, [src]);
  const cls = size === "lg" ? "trd-thumb trd-thumb-lg" : "trd-thumb";
  const body = broken || !src ? (
    <div className={`${cls} trd-thumb-fallback`}>▶ open</div>
  ) : (
    <img src={src} alt={alt || "preview"} onError={() => setBroken(true)} className={cls} loading="lazy" />
  );
  return href ? (
    <a href={href} target="_blank" rel="noopener noreferrer" className="trd-thumb-link">{body}</a>
  ) : body;
}

function TrdExt({ href, children, className }) {
  if (!href) return <span className={className}>{children}</span>;
  return (
    <a href={href} target="_blank" rel="noopener noreferrer" className={`trd-link ${className || ""}`}>
      {children}
    </a>
  );
}

function TrdDir({ d }) {
  if (d === "up") return <span className="trd-dir-up">▲ up</span>;
  if (d === "down") return <span className="trd-dir-down">▼ down</span>;
  if (d === "stable") return <span className="trd-dir-flat">→ stable</span>;
  // absent/unknown direction asserts NOTHING — never invent "stable"
  return <span className="trd-dim">{trdStr(d) || "—"}</span>;
}

/* ---------- trust markers: OURS vs THE SOURCE'S (T1) ----------
   Two different things used to render the same way, and only one of them was
   ever earned:

   • OUR validation state — produced by code in this repo (web/api.py
     _mirror_validation re-runs ingest/trend_mirror.validate_mirror on the
     stored payload at read time). This is the ONLY thing allowed to render as
     an affirmative check, and it renders at the grain we actually checked:
     the DAY's report, on the receipt line.
   • THE EMITTER'S claims — `big_one.breaking[].verified`,
     `big_one.cross_platform`. Nothing in this system checks these. They used
     to render as a green uppercase VERIFIED badge and a green CROSS-PLATFORM ✓
     pill, which read as "someone checked this". They now render as attributed,
     visually-quiet text that names whose claim it is.

   The rule: a trust marker renders on evidence our code produced, or it names
   the source of the claim. Never a bare checkmark on a field we passed through.
   Full reproduction + production field survey: docs/t1-verified-badge-2026-07-27/. */
const TRD_VALIDATION_SCOPE =
  "What Pulse checked on this report: the schema string, a known schema_version, " +
  "a real report_date, quiet_day typing, and that the required sections are present. " +
  "What it did NOT check: anything inside them — view counts, notes, and the report's own " +
  "\"verified\"/\"cross-platform\" flags are the source's claims and are labelled as such.";

const TRD_SOURCE_CLAIM =
  "The report's own field, passed through unchanged. Pulse does not corroborate " +
  "breaking-news or cross-platform claims — see the day's validation chip for what we do check.";

/* OUR verdict, computed server-side and rendered as a label. The client never
   derives it — same rule as the staleness banner above and the Data Sync feed
   receipts. A missing verdict says so rather than rendering a reassuring blank. */
function TrdValidation({ v }) {
  if (!v || !v.checked) {
    return (
      <span className="trd-valid trd-valid-unknown"
            title="This screen asks the server to validate the stored payload before rendering it. This response carried no verdict, so we can't claim it was validated — likely an older API build.">
        validation state unavailable
      </span>
    );
  }
  if (v.ok) {
    return <span className="trd-valid trd-valid-ok" title={TRD_VALIDATION_SCOPE}>✓ structure validated</span>;
  }
  const errs = trdArr(v.errors).filter((e) => trdStr(e));
  return (
    <span className="trd-valid trd-valid-bad" title={TRD_VALIDATION_SCOPE}>
      ⚠ failed validation — {errs.length > 0 ? errs.join("; ") : "reason not reported"}
    </span>
  );
}

/* An emitter boolean, attributed. Renders for BOTH values: a `false` used to
   render nothing at all, which silently swallowed the source's own negative
   claim. Absent (not a boolean) = the source made no claim, so there is
   nothing to attribute and nothing renders. */
function TrdSourceClaim({ value, yes, no }) {
  if (typeof value !== "boolean") return null;
  return (
    <span className={"trd-src-claim" + (value ? "" : " trd-src-claim-no")} title={TRD_SOURCE_CLAIM}>
      source reports: {value ? yes : no}
    </span>
  );
}

/* Tone is a descriptive label on a REAL post, never an editorial judgment we
   compute — absent tone renders nothing rather than guessing neutral. */
function TrdTone({ tone }) {
  const t = trdStr(tone);
  if (!t) return null;
  return <span className={`trd-tone trd-tone-${t}`}>{t}</span>;
}

function TrdSection({ title, children, right }) {
  return (
    <section className="trd-card">
      <div className="trd-card-head">
        <h2 className="trd-card-title">{title}</h2>
        {right}
      </div>
      {children}
    </section>
  );
}

function TrdSortHeader({ label, field, sort, setSort, numeric }) {
  const active = sort.field === field;
  return (
    <th
      className={"trd-th trd-th-sort" + (active ? " active" : "")}
      onClick={() => setSort({ field, dir: active && sort.dir === "desc" ? "asc" : "desc", numeric })}
      title="Click to sort"
    >
      {label} {active ? (sort.dir === "desc" ? "↓" : "↑") : ""}
    </th>
  );
}

/* Sorts through the ONE comparator (tablesort.js), same as every other table.
   This screen keeps its own themed <th> (the Trends typeface/palette is scoped)
   but no longer keeps its own ORDERING rules — that copy had drifted: it sorted
   missing values last in desc and last in asc by luck rather than by rule, and
   had no tie-break, so re-clicking a column could reshuffle tied rows. */
function useTrdSorted(rows, sort, defaultField) {
  return useMemo(() => {
    const list = trdArr(rows);
    const f = (sort && sort.field) || defaultField;
    if (!f) return [...list];
    const get = (r, k) => (sort && sort.numeric ? trdNum(r?.[k]) : r?.[k]);
    return window.VD_SORT.sortRows(list, { key: f, dir: (sort && sort.dir) || "desc" }, get);
  }, [rows, sort, defaultField]);
}

/* Identity partition: an item whose IDENTITY field (name/title) is missing
   cannot render as anything but an anonymous dash-card, so it collapses into
   the section's single honest drift line instead. Items WITH identity but
   missing metrics keep rendering with dashes — that degrade stays. Pure
   presentation: nothing here changes what was ingested or derived. */
function trdPartition(items, identity) {
  const shown = [], hidden = [];
  for (const it of trdArr(items)) (identity(it) ? shown : hidden).push(it);
  return { shown, hidden: hidden.length };
}

/* One honest line per section for items that couldn't render — links to the
   ingest receipt (which names the drift). scrollIntoView, NEVER an <a href="#…">:
   a raw hash anchor would rewrite the app's hash route. */
function TrdDriftLine({ n }) {
  if (!n) return null;
  const toReceipt = () => {
    const el = document.getElementById("trd-receipt");
    if (!el) return;
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    el.classList.add("trd-flash");
    setTimeout(() => el.classList.remove("trd-flash"), 1400);
  };
  return (
    <div className="trd-drift-line">
      {n} item{n === 1 ? "" : "s"} in this section couldn't be rendered (report
      format drift — <button className="trd-drift-link" onClick={toReceipt}>see receipt</button>)
    </div>
  );
}

/* LinkedIn — native discovery (v2, schema_version 2+). TGV directive:
   deliberately ISOLATED from the TikTok/IG/X boxes — different audience,
   different stories, never cross-linked (out of scope by design, not an
   oversight). A quiet day still shows the full domain board; an empty
   trends[] means no story cleared the bar, never a fabricated one. */
function TrdLinkedIn({ data }) {
  const domainsPart = trdPartition(data?.domains, (d) => trdStr(d?.domain));
  const storiesPart = trdPartition(data?.trends, (s) => trdStr(s?.story_label));

  return (
    <section className="trd-card trd-li-card">
      <div className="trd-card-head">
        <h2 className="trd-card-title">💼 LinkedIn — native discovery</h2>
        <span className="trd-li-badge">isolated box - professional audience</span>
      </div>
      {trdStr(data?.note) ? <p className="trd-li-note">{data.note}</p> : null}

      {domainsPart.shown.length > 0 ? (
        <div className="trd-stat-grid">
          {domainsPart.shown.map((d, i) => (
            <div key={i} className="trd-li-domain">
              <span className={`trd-heat trd-heat-${trdStr(d.heat) || "low"}`}>{trdStr(d.heat) || "—"}</span>
              <div className="trd-li-domain-name"><TrdExt href={d.search_url}>{trdStr(d.domain) || "—"}</TrdExt></div>
              <p className="trd-li-domain-eng">
                max {trdNum(d.max_eng) != null ? d.max_eng : "—"} · median {trdNum(d.median_eng) != null ? d.median_eng : "—"} eng
              </p>
            </div>
          ))}
        </div>
      ) : null}
      <TrdDriftLine n={domainsPart.hidden} />

      {storiesPart.shown.map((s, i) => {
        const postsPart = trdPartition(s.posts, (p) => trdStr(p?.author));
        return (
          <div key={i} className="trd-li-story">
            <p className="trd-li-story-label"><TrdExt href={s.search_url}>{trdStr(s.story_label) || "—"}</TrdExt></p>
            {trdStr(s.read) ? <p className="trd-read">{s.read}</p> : null}
            {postsPart.shown.map((p, j) => (
              <div key={j} className="trd-post-row">
                <div className="trd-post-body">
                  <span className="trd-strong"><TrdExt href={p.url}>{trdStr(p.author) || "—"}</TrdExt></span>
                  {trdStr(p.author_info) ? <span className="trd-dim"> · {p.author_info}</span> : null}
                  <p className="trd-post-snip">{trdStr(p.snippet)}</p>
                </div>
                <div className="trd-post-stats">
                  {trdNum(p.likes) != null ? p.likes : 0} likes · {trdNum(p.comments) != null ? p.comments : 0} com
                  <br /><span className="trd-dim">{trdStr(p.posted_ago) || "—"}</span>
                </div>
              </div>
            ))}
            <TrdDriftLine n={postsPart.hidden} />
          </div>
        );
      })}
      <TrdDriftLine n={storiesPart.hidden} />
      {domainsPart.shown.length === 0 && storiesPart.shown.length === 0
       && !domainsPart.hidden && !storiesPart.hidden ? (
        <p className="trd-empty">No LinkedIn data today.</p>
      ) : null}
    </section>
  );
}

/* Founder Radar — brand-mention monitor (v2). RAW MENTION DATA ONLY: no
   generated Founder-voice content, no quote-matching, ever — tone is a
   descriptive chip on a real post, nothing more. Own-channel posts stay in
   their own strip so third-party mention counts aren't polluted. */
function TrdFounderRadar({ data }) {
  const platformsPart = trdPartition(data?.platforms, (p) => trdStr(p?.platform));
  const ownPart = trdPartition(data?.own_channel_top, (o) => trdStr(o?.url));
  const spikes = trdArr(data?.spikes);
  // Partitioned once so the shown rows AND their hidden count come from the
  // same computation — a mention dropped for missing identity must still
  // surface in the drift line, never just vanish.
  const mentionPartitions = platformsPart.shown.map((p) => ({
    platform: p, part: trdPartition(p.top_mentions, (m) => trdStr(m?.author)),
  }));
  const hiddenMentions = mentionPartitions.reduce((sum, mp) => sum + mp.part.hidden, 0);
  const anyMentions = mentionPartitions.some((mp) => mp.part.shown.length > 0) || hiddenMentions > 0;

  return (
    <section className="trd-card trd-gr-card">
      <div className="trd-card-head">
        <h2 className="trd-card-title">🎯 Founder Radar — brand-mention monitor</h2>
        <span className="trd-gr-badge">raw mentions only</span>
      </div>
      {trdStr(data?.note) ? <p className="trd-li-note">{data.note}</p> : null}

      {platformsPart.shown.length > 0 ? (
        <div className="trd-stat-grid">
          {platformsPart.shown.map((p, i) => {
            const spiking = spikes.some((s) => trdStr(s?.platform) === trdStr(p.platform) && trdStr(p.platform));
            const delta = trdNum(p.delta_pct);
            return (
              <div key={i} className="trd-gr-plat">
                <div className="trd-gr-plat-head">
                  <span className="trd-gr-plat-name">{trdStr(p.platform) || "—"}</span>
                  {spiking ? <span className="trd-gr-spike">⚡ spike</span> : null}
                </div>
                <p className="trd-gr-stat">
                  {trdNum(p.mentions_24h) != null ? p.mentions_24h : "—"} mentions / 24h
                  {delta != null ? (
                    <span className={delta >= 0 ? "trd-dir-up" : "trd-dir-down"}>
                      {" "}{delta >= 0 ? "▲" : "▼"} {Math.abs(delta)}%
                    </span>
                  ) : null}
                </p>
                {trdStr(p.method) === "hashtag" ? (
                  <p className="trd-gr-method">hashtag search (no public keyword search on this platform)</p>
                ) : null}
                {trdStr(p.read) ? <p className="trd-note">{p.read}</p> : null}
              </div>
            );
          })}
        </div>
      ) : null}
      <TrdDriftLine n={platformsPart.hidden} />

      {anyMentions ? (
        <>
          <p className="trd-gr-subhead">Top third-party mentions</p>
          {mentionPartitions.flatMap(({ platform: p, part: mentionsPart }, i) =>
            mentionsPart.shown.map((m, j) => (
              <div key={`${i}-${j}`} className="trd-post-row">
                <div className="trd-post-body">
                  <span className="trd-strong"><TrdExt href={m.url}>{trdStr(m.author) || "—"}</TrdExt></span>
                  <span className="trd-dim"> · {trdStr(p.platform)}</span>
                  <TrdTone tone={m.tone} />
                  <p className="trd-post-snip">{trdStr(m.snippet)}</p>
                </div>
                <div className="trd-post-stats">
                  {trdEngagement(m.engagement)}
                  <br /><span className="trd-dim">{trdStr(m.posted_ago) || "—"}</span>
                </div>
              </div>
            ))
          )}
          <TrdDriftLine n={hiddenMentions} />
        </>
      ) : null}

      {ownPart.shown.length > 0 ? (
        <>
          <p className="trd-gr-subhead">Own-channel top posts <span className="trd-dim">(kept out of mention counts)</span></p>
          {ownPart.shown.map((o, i) => (
            <div key={i} className="trd-gr-own-row">
              <span className="trd-kicker">{trdStr(o.platform)}</span>
              <TrdExt href={o.url} className="trd-gr-own-snip">{trdStr(o.snippet) || "—"}</TrdExt>
              <span className="trd-gr-own-stats">{trdEngagement(o.engagement)} · {trdStr(o.posted_ago) || "—"}</span>
            </div>
          ))}
        </>
      ) : null}
      <TrdDriftLine n={ownPart.hidden} />
    </section>
  );
}

/* The report renderer (ported TrendDashboard). Renders DEFENSIVELY:
   missing/extra fields degrade a card, never crash it. Display strings
   (views, posts) render as-is; *_num fields sort — never parse display
   strings. */
function TrendReportView({ data }) {
  const [platform, setPlatform] = useState("all");
  const [soundSort, setSoundSort] = useState({ field: "views_num", dir: "desc", numeric: true });
  const [tagSort, setTagSort] = useState({ field: "views_num", dir: "desc", numeric: true });

  // Identity rules per section (a table row / card with no name or title is
  // unrenderable and folds into the drift line — see trdPartition).
  const soundsPart = trdPartition(data?.tiktok_sounds, (s) => trdStr(s?.sound_name));
  const tagsPart = trdPartition(data?.tiktok_hashtags, (h) => trdStr(h?.hashtag));
  const xPart = trdPartition(data?.x_trends, (t) => trdStr(t?.name));
  const reelsPart = trdPartition((data?.instagram || {}).reels, (r) => trdStr(r?.theme_label));
  const divPart = trdPartition((data?.instagram || {}).divergences,
                               (d) => trdStr(d?.seed_hashtag) || trdStr(d?.finding));
  const pillarsPart = trdPartition((data?.big_one || {}).pillars, (p) => trdStr(p?.label));
  const breakingPart = trdPartition((data?.big_one || {}).breaking, (b) => trdStr(b?.label));

  const sounds = useTrdSorted(soundsPart.shown, soundSort, "views_num");
  const hashtags = useTrdSorted(tagsPart.shown, tagSort, "views_num");

  if (!data || typeof data !== "object") {
    return <div className="trd-empty">No report data.</div>;
  }
  if (trdNum(data.schema_version) != null && data.schema_version > 3) {
    return (
      <div className="trd-version-banner">
        <p className="trd-version-title">New schema version detected ({String(data.schema_version)}).</p>
        <p>This screen renders schema v1/v2/v3 only — refusing to guess-map fields. Update the renderer before showing this report.</p>
      </div>
    );
  }

  const bigOne = data.big_one || {};
  const ig = data.instagram || {};
  const show = (p) => platform === "all" || platform === p;
  // The board card, pipeline notes and the provenance line belong to no single
  // chip — data-plat="" in the preview, which its applyFilter shows only under
  // "All". Everything else answers to exactly one chip.
  const showUnfiltered = platform === "all";
  // "news" and "linkedin" join the SAME chip row as pseudo-platforms, each only
  // when the day carries that object. Deduped in case meta.platforms already
  // names one of them.
  const platforms = ["all", ...trdArr(data?.meta?.platforms),
    ...(data.linkedin ? ["linkedin"] : []), ...(data.news ? ["news"] : [])]
    .filter((p, i, a) => a.indexOf(p) === i);
  // Does the selected chip have anything to show today? Each entry mirrors that
  // section's OWN render condition, so this can never disagree with what
  // actually rendered. A chip with no entry (a meta.platforms name this build
  // has no section for) falls through to false and gets the empty state rather
  // than a blank panel.
  const chipHasData = {
    tiktok: soundsPart.shown.length > 0 || soundsPart.hidden > 0
         || tagsPart.shown.length > 0 || tagsPart.hidden > 0,
    x: xPart.shown.length > 0 || xPart.hidden > 0,
    instagram: reelsPart.shown.length > 0 || divPart.shown.length > 0
            || reelsPart.hidden + divPart.hidden > 0,
    linkedin: !!data.linkedin,
    news: !!data.news,
  };
  const chipLabel = (p) => (p === "news" ? "News" : p);
  const filteredEmpty = platform !== "all" && !chipHasData[platform];

  return (
    <div className="trd-report">
      {/* Header: headline + platform filter */}
      <header className="trd-header">
        {trdStr(data?.meta?.headline) ? <p className="trd-headline">{data.meta.headline}</p> : null}
        {trdStr(data?.meta?.deltas_note) ? (
          <p className="trd-deltas">Deltas vs {trdStr(data?.meta?.deltas_vs_date)} — {data.meta.deltas_note}</p>
        ) : null}
        {platforms.length > 1 && (
          <div className="trd-filter-row">
            {platforms.map((p) => (
              <button key={p} onClick={() => setPlatform(p)}
                className={"trd-chip" + (platform === p ? " active" : "")}>
                {p === "all" ? "All platforms" : p === "news" ? "News" : p}
              </button>
            ))}
          </div>
        )}
      </header>

      {/* Strict filtering means a chip can select a section this day does not
          carry. Say so quietly instead of leaving the panel blank. */}
      {filteredEmpty ? (
        <div className="trd-empty">No {chipLabel(platform)} in today's report.</div>
      ) : null}

      {/* Big One — belongs to no chip, so it shows under "All" only. */}
      {showUnfiltered && bigOne && (bigOne.title || bigOne.summary) ? (
        <TrdSection
          title={`⚡ ${trdStr(bigOne.title) || "The Big One Today"}`}
          right={<TrdSourceClaim value={bigOne.cross_platform}
                                 yes="cross-platform" no="not cross-platform" />}
        >
          <div className="trd-bigone">
            {bigOne.lead_preview ? (
              <div className="trd-bigone-lead">
                <TrdThumb src={bigOne.lead_preview.image_url} href={bigOne.lead_preview.video_url}
                          alt={trdStr(bigOne.lead_preview.caption)} size="lg" />
                {trdStr(bigOne.lead_preview.caption) ? <p className="trd-caption">{bigOne.lead_preview.caption}</p> : null}
              </div>
            ) : null}
            <div className="trd-bigone-body">
              {trdStr(bigOne.summary) ? <p className="trd-summary">{bigOne.summary}</p> : null}
              {pillarsPart.shown.map((p, i) => (
                <div key={i} className="trd-pillar">
                  <p className="trd-pillar-label">
                    <span className="trd-kicker">{trdStr(p.platform)}</span>
                    {trdStr(p.label)}
                  </p>
                  {trdStr(p.read) ? <p className="trd-read">{p.read}</p> : null}
                  <div className="trd-evidence-row">
                    {trdArr(p.evidence).map((e, j) => (
                      <TrdExt key={j} href={e.url} className="trd-evidence-pill">
                        <b>{trdStr(e.name)}</b> {trdStr(e.value)}
                      </TrdExt>
                    ))}
                  </div>
                </div>
              ))}
              {breakingPart.shown.map((b, i) => (
                <div key={i} className="trd-breaking">
                  <p className="trd-pillar-label">
                    <span className="trd-kicker trd-kicker-breaking">breaking · {trdStr(b.platform)}</span>
                    <TrdExt href={b.url}>{trdStr(b.label)}</TrdExt>
                    <TrdSourceClaim value={b.verified} yes="verified" no="not verified" />
                  </p>
                  {trdStr(b.read) ? <p className="trd-read">{b.read}</p> : null}
                  {trdStr(b.source_url) ? <TrdExt href={b.source_url} className="trd-source-link">source</TrdExt> : null}
                </div>
              ))}
              <TrdDriftLine n={pillarsPart.hidden + breakingPart.hidden} />
            </div>
          </div>
        </TrdSection>
      ) : null}

      {/* TikTok Sounds */}
      {show("tiktok") && (soundsPart.shown.length > 0 || soundsPart.hidden > 0) ? (
        <TrdSection title="🎵 TikTok Sounds">
          {soundsPart.shown.length > 0 ? (
          <div className="trd-scroll">
            <table className="trd-table">
              <thead>
                <tr>
                  <th className="trd-th">Preview</th>
                  <th className="trd-th">Sound</th>
                  <TrdSortHeader label="Views" field="views_num" sort={soundSort} setSort={setSoundSort} numeric />
                  <TrdSortHeader label="Engagement" field="engagement_rate" sort={soundSort} setSort={setSoundSort} numeric />
                  <th className="trd-th">Age</th>
                  <th className="trd-th">Note</th>
                </tr>
              </thead>
              <tbody>
                {sounds.map((s, i) => {
                  const er = trdNum(s.engagement_rate);
                  return (
                    <tr key={i} className="trd-row">
                      <td className="trd-td"><TrdThumb src={s.thumbnail_url} href={s.video_url} alt={trdStr(s.sound_name)} /></td>
                      <td className="trd-td trd-td-name"><TrdExt href={s.sound_url} className="trd-strong">{trdStr(s.sound_name) || "—"}</TrdExt></td>
                      <td className="trd-td trd-nowrap"><TrdExt href={s.video_url}>{trdStr(s.views) || "—"}</TrdExt></td>
                      <td className={"trd-td trd-nowrap " + (er != null && er >= 0.1 ? "trd-er-hot" : "trd-er")}>
                        {er != null ? `${(er * 100).toFixed(1)}%` : "—"}
                      </td>
                      <td className="trd-td trd-nowrap trd-dim">{trdStr(s.age) || "—"}</td>
                      <td className="trd-td trd-note">{trdStr(s.note)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          ) : null}
          <TrdDriftLine n={soundsPart.hidden} />
          {soundsPart.shown.length > 0 ? (
            <p className="trd-footnote">Engagement ≥ 10% on 1M+ views = format worth stealing (normal is 2–5%).</p>
          ) : null}
        </TrdSection>
      ) : null}

      {/* TikTok Hashtags */}
      {show("tiktok") && (tagsPart.shown.length > 0 || tagsPart.hidden > 0) ? (
        <TrdSection title="#️⃣ TikTok Hashtags (Creative Center, US, 7-day)">
          {tagsPart.shown.length > 0 ? (
          <div className="trd-scroll">
            <table className="trd-table">
              <thead>
                <tr>
                  <TrdSortHeader label="Rank" field="rank" sort={tagSort} setSort={setTagSort} numeric />
                  <th className="trd-th">Hashtag</th>
                  <TrdSortHeader label="Posts" field="posts_num" sort={tagSort} setSort={setTagSort} numeric />
                  <TrdSortHeader label="Views" field="views_num" sort={tagSort} setSort={setTagSort} numeric />
                  <th className="trd-th">Direction</th>
                  <TrdSortHeader label="Momentum" field="momentum" sort={tagSort} setSort={setTagSort} numeric />
                  <th className="trd-th">Note</th>
                </tr>
              </thead>
              <tbody>
                {hashtags.map((h, i) => (
                  <tr key={i} className="trd-row">
                    <td className="trd-td trd-dim">{trdNum(h.rank) != null ? `#${h.rank}` : "—"}</td>
                    <td className="trd-td"><TrdExt href={h.url} className="trd-strong">{trdStr(h.hashtag) || "—"}</TrdExt></td>
                    <td className="trd-td trd-nowrap">{trdStr(h.posts) || "—"}</td>
                    <td className="trd-td trd-nowrap trd-strong">{trdStr(h.views) || "—"}</td>
                    <td className="trd-td trd-nowrap"><TrdDir d={h.direction} /></td>
                    <td className="trd-td trd-nowrap">{trdNum(h.momentum) != null ? h.momentum : "—"}</td>
                    <td className="trd-td trd-note">{trdStr(h.note)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          ) : null}
          <TrdDriftLine n={tagsPart.hidden} />
        </TrdSection>
      ) : null}

      {/* X Trends */}
      {show("x") && (xPart.shown.length > 0 || xPart.hidden > 0) ? (
        <TrdSection title="🐦 X Trending (US)">
          {xPart.shown.length > 0 ? (
          <div className="trd-grid-2">
            {xPart.shown.map((t, i) => (
              <div key={i} className="trd-xcard">
                <div className="trd-xcard-head">
                  <TrdExt href={t.url} className="trd-strong">{trdStr(t.name) || "—"}</TrdExt>
                  {trdStr(t.category) ? <span className="trd-cat">{t.category}</span> : null}
                </div>
                <p className="trd-recurrence">{trdStr(t.recurrence)}</p>
                {trdStr(t.note) ? <p className="trd-read">{t.note}</p> : null}
                <div className="trd-xcard-links">
                  {trdStr(t.secondary_url) ? <TrdExt href={t.secondary_url} className="trd-source-link">volume history</TrdExt> : null}
                  {trdStr(t.source_url) ? <TrdExt href={t.source_url} className="trd-source-link">source</TrdExt> : null}
                </div>
              </div>
            ))}
          </div>
          ) : null}
          <TrdDriftLine n={xPart.hidden} />
        </TrdSection>
      ) : null}

      {/* Instagram */}
      {show("instagram") && (reelsPart.shown.length > 0 || divPart.shown.length > 0
                             || reelsPart.hidden + divPart.hidden > 0) ? (
        <TrdSection title="📸 Instagram — cross-platform confirmation">
          {trdStr(ig.note) ? <p className="trd-ig-note">{ig.note}</p> : null}
          {reelsPart.shown.length > 0 ? (
          <div className="trd-grid-3">
            {reelsPart.shown.map((r, i) => (
              <div key={i} className="trd-reel">
                <TrdThumb src={r.thumbnail_url} href={r.reel_url} alt={trdStr(r.theme_label)} />
                <div className="trd-reel-body">
                  <p className="trd-reel-title">{trdStr(r.theme_label) || "—"}</p>
                  <p className="trd-reel-stats">
                    <TrdExt href={r.reel_url}>{trdStr(r.views) || "—"} views</TrdExt>
                    {trdStr(r.likes) && r.likes !== "hidden" ? <span className="trd-dim"> · {r.likes} likes</span> : null}
                    {trdStr(r.comments) ? <span className="trd-dim"> · {r.comments} com.</span> : null}
                  </p>
                  <p className="trd-reel-meta">
                    <TrdExt href={r.creator_url}>@{trdStr(r.creator)}</TrdExt>
                    {r.audio ? (
                      <> · <TrdExt href={r.audio.audio_url}>{trdStr(r.audio.song)}{trdStr(r.audio.artist) ? ` — ${r.audio.artist}` : ""}</TrdExt>{r.audio.is_original ? " (orig.)" : ""}</>
                    ) : null}
                  </p>
                  {trdStr(r.note) ? <p className="trd-reel-note">{r.note}</p> : null}
                </div>
              </div>
            ))}
          </div>
          ) : null}
          {divPart.shown.length > 0 ? (
            <div className="trd-divergences">
              {divPart.shown.map((d, i) => (
                <div key={i} className="trd-divergence">
                  <p className="trd-divergence-title">
                    Divergence: <TrdExt href={d.hashtag_url}>#{trdStr(d.seed_hashtag)}</TrdExt> — {trdStr(d.finding).replaceAll("_", " ")}
                  </p>
                  {trdStr(d.detail) ? <p className="trd-divergence-detail">{d.detail}</p> : null}
                  {trdStr(d.example_url) ? <TrdExt href={d.example_url} className="trd-source-link">example</TrdExt> : null}
                </div>
              ))}
            </div>
          ) : null}
          <TrdDriftLine n={reelsPart.hidden + divPart.hidden} />
        </TrdSection>
      ) : null}

      {/* News (v3) sits just above the LinkedIn box, gated by its own chip. */}
      {data.news && show("news") ? <TrdNews data={data.news} /> : null}

      {/* LinkedIn (v2) — rendered only when its object exists, so a mixed
          v1/v2 dropdown keeps v1 days byte-identical to today, and now gated
          to its own chip like every other section.
          Founder Radar used to render here too. As of v3 it is its own tab
          (TrendsScreen mounts the SAME TrdFounderRadar component), so the
          report body no longer carries it. */}
      {data.linkedin && show("linkedin") ? <TrdLinkedIn data={data.linkedin} /> : null}

      {/* Pipeline notes + provenance — chipless, same as the board card. */}
      {showUnfiltered && trdArr(data.pipeline_notes).length > 0 ? (
        <TrdSection title="📊 Pipeline Notes">
          <ul className="trd-notes">
            {trdArr(data.pipeline_notes).map((n, i) => <li key={i}>{trdStr(n)}</li>)}
          </ul>
          {trdArr(data.sources).length > 0 ? (
            <p className="trd-sources">
              Sources: {trdArr(data.sources).map((s) => `${trdStr(s.label)} (${trdStr(s.actor)})`).join(" · ")}
            </p>
          ) : null}
        </TrdSection>
      ) : null}

      {showUnfiltered && trdStr(data.preview_note) ? <p className="trd-preview-note">{data.preview_note}</p> : null}
    </div>
  );
}

/* v3 OBJECT 1 — `today`: the observance calendar. One hero day, per-platform
   volume tiles, ONE prep-ahead callout, and the runway. Field names are the
   handshake's JSON names (value/label, last_year, date/name/on_brand), not the
   preview's compact JS keys (big/sub, lastyr, d/n/on).

   `why` and `precog.note` are Relevance-Engine editor context, never a Founder
   quote - this card renders them verbatim and generates no copy of its own.
   Every field degrades on its own: a missing precog drops the callout, an
   empty lookahead drops the runway, and a today object with nothing usable
   says so rather than rendering an empty shell. */
function TrdMomentumChip({ momentum }) {
  const m = trdStr(momentum).toLowerCase();
  const known = { hot: "🔥 popping", warm: "warm", quiet: "quiet" };
  if (!m) return null;
  // Unknown momentum renders its raw value on the neutral chip rather than
  // being silently dropped or mis-coloured as one of the three known states.
  return <span className={"trd-mom " + (known[m] ? m : "quiet")}>{known[m] || m}</span>;
}

function TrdToday({ data }) {
  const t = data && typeof data === "object" ? data : {};
  const tiles = trdArr(t.tiles);
  const look = trdArr(t.lookahead);
  const precog = t.precog && typeof t.precog === "object" ? t.precog : null;
  const hasHero = trdStr(t.name) || trdStr(t.emoji) || trdStr(t.date);
  const precogHas = precog && (trdStr(precog.day) || trdStr(precog.note));

  if (!hasHero && !tiles.length && !look.length && !precogHas) {
    return (
      <div className="trd-empty">
        Today's observance card is present but empty - the daily run landed no
        calendar data for this day.
      </div>
    );
  }

  return (
    <TrdSection title="📅 Today">
      <div className="trd-today-hero">
        {trdStr(t.emoji) ? <span className="trd-today-em">{t.emoji}</span> : null}
        {trdStr(t.name) ? <h3 className="trd-today-name">{t.name}</h3> : null}
        {trdStr(t.date) ? <span className="trd-today-dt">{t.date}</span> : null}
        <TrdMomentumChip momentum={t.momentum} />
        {typeof t.on_brand === "boolean" ? (
          <span className={"trd-brand-tag" + (t.on_brand ? " on" : "")}>
            {t.on_brand ? "on-brand ✓" : "low brand fit"}
          </span>
        ) : null}
      </div>

      {trdStr(t.why) ? <p className="trd-today-why">{t.why}</p> : null}

      {tiles.length > 0 ? (
        <div className="trd-today-tiles">
          {tiles.map((tile, i) => {
            const plat = trdStr(tile.platform);
            const body = (
              <>
                {tile.live === true ? <span className="trd-today-live">LIVE</span> : null}
                <div className="trd-today-plat"><TrdLogo platform={plat} size={13} />{plat ? " " + plat : ""}</div>
                {/* hyphen, not the house em-dash placeholder the v1/v2 cards use:
                    the v3 handshake bans em/en dashes in this surface's copy. */}
                <div className="trd-today-big">{trdStr(tile.value) || (trdNum(tile.value) != null ? String(tile.value) : "-")}</div>
                <div className="trd-today-sub">{trdStr(tile.label)}</div>
              </>
            );
            return trdStr(tile.url)
              ? <TrdExt key={i} href={tile.url} className="trd-today-tile">{body}</TrdExt>
              : <div key={i} className="trd-today-tile">{body}</div>;
          })}
        </div>
      ) : null}

      {precogHas ? (
        <div className="trd-precog">
          <span className="trd-precog-star">⭐</span>
          <div className="trd-precog-body">
            <div>
              <span className="trd-precog-t">Prep now: {trdStr(precog.day)}</span>
              {trdStr(precog.when) || trdStr(precog.last_year) ? (
                <span className="trd-precog-w">
                  {[trdStr(precog.when), trdStr(precog.last_year)].filter(Boolean).join(" · ")}
                </span>
              ) : null}
            </div>
            {trdStr(precog.note) ? <div className="trd-precog-n">{precog.note}</div> : null}
          </div>
        </div>
      ) : null}

      {look.length > 0 ? (
        <>
          <div className="trd-la-label">📅 The runway - what's coming (⬤ on-brand · orange = big opportunity)</div>
          <div className="trd-lookahead">
            {look.map((l, i) => (
              <div key={i} className={"trd-la" + (trdStr(l.size) === "big" ? " big" : "")}>
                {trdStr(l.date) ? <div className="trd-la-d">{l.date}</div> : null}
                <div className="trd-la-n">
                  <span className={"trd-la-bd " + (l.on_brand === true ? "on" : "off")} />
                  {trdStr(l.name) || "(unnamed day)"}
                </div>
                {trdStr(l.size) === "big" ? <div className="trd-la-heat">🔥 big last yr</div> : null}
              </div>
            ))}
          </div>
        </>
      ) : null}

      <p className="trd-today-foot">
        Two reads in one place: today's volume (the tiles, live where the pull
        reached the platform) and the precognition - which upcoming days popped
        last year, so the big ones get prepped early. Orange = tentpole worth
        building for; grey = light filler. Green dot = on-brand for Founder.
      </p>
    </TrdSection>
  );
}

/* v3 OBJECT 3 — `topic_watch`: standing topics, pre-scraped daily by the
   Relevance Engine so they open instantly from the payload. Raw topic data
   only, no Founder voice; every post keeps its checkable url (evidence rule).

   PHASE 3a ONLY. The search box matches the WATCHLIST and nothing else - it
   makes no network call. Live on-demand scanning (the "scanning" state, the
   ⭐ promote-to-watchlist action, an Apify credential on Pulse) is phase 3b
   and deliberately absent, so a miss says what will actually happen rather
   than spinning against an endpoint that does not exist yet.

   Thumbnails reuse TrdThumb, so a signed IG/TikTok URL that has expired
   degrades to the "▶ open" tile. The handshake asks for ingest-side caching
   of these the way v1 trend thumbs are cached; that is an ingest change and
   is deliberately NOT in this slice. */
function TrdTwUpdated({ updated }) {
  const iso = trdStr(updated);
  if (!iso) return null;
  const ts = Date.parse(iso);
  // An unparseable stamp shows the producer's raw string rather than a wrong
  // relative label or a silent drop.
  if (Number.isNaN(ts)) return <span className="trd-tw-updated">updated {iso}</span>;
  // Computed HERE, at render, not by the producer: a cached payload served
  // hours later must not still claim "8 min ago".
  return <span className="trd-tw-updated">updated {agoWall(ts)}</span>;
}

function TrdTwPost({ post, platform }) {
  const p = post && typeof post === "object" ? post : {};
  return (
    <TrdExt href={p.url} className="trd-tw-post">
      <TrdThumb src={trdStr(p.thumb)} alt={trdStr(p.who) || "preview"} />
      <div className="trd-tw-post-body">
        <span className="trd-tw-who">{trdStr(p.who) || "(no author)"}</span>
        {trdStr(p.snippet) ? <p className="trd-tw-snip">{p.snippet}</p> : null}
        <div className="trd-tw-eng">
          {trdStr(p.engagement)}
          {trdStr(p.age) ? <span className="trd-dim">{trdStr(p.engagement) ? " · " : ""}{p.age}</span> : null}
        </div>
      </div>
    </TrdExt>
  );
}

function TrdTwPlatform({ section }) {
  const s = section && typeof section === "object" ? section : {};
  const plat = trdStr(s.platform);
  const tops = trdArr(s.tops);
  const refreshing = trdStr(s.state) === "refreshing";
  const searchUrl = trdStr(s.search_url);

  return (
    <div className="trd-tw-section">
      <div className="trd-tw-shead">
        <TrdLogo platform={plat} size={18} />
        {searchUrl
          ? <TrdExt href={searchUrl} className="trd-tw-plat-name">{plat || "(unknown)"}</TrdExt>
          : <span className="trd-tw-plat-name">{plat || "(unknown)"}</span>}
        <span className="trd-tw-count">{trdStr(s.count)}</span>
      </div>

      {refreshing ? (
        // Never a dead end: the daily scrape missed this platform, so hand the
        // editor the live search instead of an empty section.
        <div className="trd-tw-refreshing">
          Pulling {plat || "platform"} results -{" "}
          {searchUrl
            ? <TrdExt href={searchUrl}>open live search</TrdExt>
            : <span className="trd-dim">no live-search link in this report</span>}
        </div>
      ) : tops.length > 0 ? (
        tops.map((t, i) => <TrdTwPost key={i} post={t} platform={plat} />)
      ) : (
        <p className="trd-tw-none">No posts landed for this platform in today's sweep.</p>
      )}
    </div>
  );
}

function TrdTopicWatch({ data }) {
  const tw = data && typeof data === "object" ? data : {};
  const watchlist = trdArr(tw.watchlist).map(trdStr).filter(Boolean);
  const topics = tw.topics && typeof tw.topics === "object" ? tw.topics : {};

  const [picked, setPicked] = useState(null);
  const [query, setQuery] = useState("");
  const [miss, setMiss] = useState("");
  const [platform, setPlatform] = useState("all");

  // Derived, not stored: switching the report day can drop the selected topic
  // (or its platforms) entirely, and a stale selection must fall back instead
  // of rendering a blank panel.
  const active = watchlist.includes(picked) ? picked : (watchlist[0] || null);
  const topic = active && topics[active] && typeof topics[active] === "object" ? topics[active] : null;
  const sections = trdArr(topic?.platforms);
  const platNames = sections.map((s) => trdStr(s.platform)).filter(Boolean);
  const activePlatform = platform !== "all" && !platNames.includes(platform) ? "all" : platform;
  const show = (p) => activePlatform === "all" || activePlatform === p;

  const pick = (t) => { setPicked(t); setPlatform("all"); setMiss(""); };

  // Watchlist-only lookup. No fetch, by design (phase 3a).
  const submit = (e) => {
    e.preventDefault();
    const q = query.trim();
    if (!q) return;
    const hit = watchlist.find((w) => w.toLowerCase() === q.toLowerCase())
      || watchlist.find((w) => w.toLowerCase().includes(q.toLowerCase()));
    if (hit) { pick(hit); setQuery(""); }
    else setMiss(q);
  };

  if (!watchlist.length && !Object.keys(topics).length) {
    return (
      <div className="trd-empty">
        Topic Watch is present but empty - the daily run landed no watchlist
        topics for this day.
      </div>
    );
  }

  return (
    <TrdSection title="🔍 Topic Watch">
      {trdStr(tw.note) ? <p className="trd-tw-note">{tw.note}</p> : null}

      <form className="trd-tw-search" onSubmit={submit}>
        <input type="text" value={query} aria-label="Search the watchlist"
          placeholder="Search a watchlist topic - e.g. wine, sports cards…"
          onChange={(e) => { setQuery(e.target.value); setMiss(""); }} />
        <button type="submit" className="trd-tw-search-btn">Search</button>
      </form>

      {miss ? (
        <p className="trd-tw-miss">
          "{miss}" is not in the watchlist yet - it'll be tracked from tomorrow's
          report. Watchlist topics are pre-scraped daily, so they open instantly;
          searching new topics live is coming in a later update.
        </p>
      ) : null}

      {watchlist.length > 0 ? (
        <div className="trd-tw-chips">
          {watchlist.map((w) => (
            <button key={w} onClick={() => pick(w)}
              aria-pressed={w === active}
              className={"trd-chip" + (w === active ? " active" : "")}>{w}</button>
          ))}
        </div>
      ) : null}

      {!topic ? (
        <p className="trd-tw-none">
          {active
            ? `"${active}" is on the watchlist but carries no data in this day's report.`
            : "No watchlist topic selected."}
        </p>
      ) : (
        <>
          <div className="trd-tw-fresh">
            <b>{active}</b>
            <TrdTwUpdated updated={topic.updated} />
          </div>
          {trdStr(topic.summary) ? <p className="trd-tw-summary">{topic.summary}</p> : null}

          {platNames.length > 0 ? (
            <div className="trd-filter-row trd-tw-filters">
              {["all", ...platNames].map((p) => (
                <button key={p} onClick={() => setPlatform(p)}
                  className={"trd-chip" + (activePlatform === p ? " active" : "")}>
                  {p === "all" ? "All platforms" : p}
                </button>
              ))}
            </div>
          ) : null}

          {(() => {
            if (!sections.length) {
              return <p className="trd-tw-none">No platform sections in this topic.</p>;
            }
            const visible = sections.filter((s) => show(trdStr(s.platform)));
            if (visible.length) {
              return visible.map((s, i) => <TrdTwPlatform key={i} section={s} />);
            }
            // Safety net: the chips are built from THIS topic's sections and
            // activePlatform falls back to "all" when a selection goes stale,
            // so today this is unreachable. It exists so a future change to
            // either of those cannot silently produce a blank area.
            return <p className="trd-tw-none">No {activePlatform} posts in this report.</p>;
          })()}
        </>
      )}

      <p className="trd-tw-how">
        Watchlist topics are pre-scraped by the daily run, so they open straight
        from this report with no live call. A platform still refreshing links
        out to its live search instead of showing an empty section.
      </p>
    </TrdSection>
  );
}

/* v3 OBJECT 2 — `news`: breaking stories in Founder's world, caught early and
   paired with the social ripple they are causing. Lives INSIDE the Trends tab
   (near the LinkedIn box), reachable by the "News" filter chip.

   Evidence rule: `url` (the source headline) and `impact_url` (the social
   proof) are BOTH mandatory checkable links. When one is missing this renders
   the text unlinked and says so, rather than inventing a destination or
   dropping the item. Raw news only - no Founder matching, no generated angle
   beyond the producer's descriptive `why`. */
function TrdNewsItem({ item, first }) {
  const it = item && typeof item === "object" ? item : {};
  const headline = trdStr(it.headline);
  const url = trdStr(it.url);
  const impact = trdStr(it.impact);
  const impactUrl = trdStr(it.impact_url);
  return (
    <div className={"trd-news-item" + (first ? " first" : "")}>
      <div className="trd-news-top">
        {trdStr(it.category) ? <span className="trd-news-cat">{it.category}</span> : null}
        {trdStr(it.when) ? <span className="trd-news-when">{it.when}</span> : null}
      </div>
      {headline ? (
        url
          ? <TrdExt href={url} className="trd-news-h">{headline} ↗</TrdExt>
          : <span className="trd-news-h trd-news-h-nolink">{headline}<span className="trd-dim"> (no source link in this report)</span></span>
      ) : null}
      {trdStr(it.source) ? <div className="trd-news-src">{it.source}</div> : null}
      {trdStr(it.why) ? <p className="trd-news-why">{it.why}</p> : null}
      {impact ? (
        <div className="trd-news-impact">
          <span className="trd-news-impact-label">📈 Social impact</span>
          {impact}{" "}
          {impactUrl
            ? <TrdExt href={impactUrl}>see it ↗</TrdExt>
            : <span className="trd-dim">(no social-proof link in this report)</span>}
        </div>
      ) : null}
    </div>
  );
}

function TrdNews({ data }) {
  const n = data && typeof data === "object" ? data : {};
  const items = trdArr(n.items);
  return (
    <section className="trd-card trd-news-card">
      <div className="trd-card-head">
        <h2 className="trd-card-title">📰 News - breaking, caught early</h2>
        <span className="trd-news-badge">EARLY SIGNAL</span>
      </div>
      {trdStr(n.note) ? <p className="trd-news-note">{n.note}</p> : null}
      {items.length > 0
        ? items.map((it, i) => <TrdNewsItem key={i} item={it} first={i === 0} />)
        // A quiet news day is a short items[]; say so, never pad.
        : <p className="trd-news-none">No news items in today's report - a quiet day, not a failed pull.</p>}
      {trdStr(n.how) ? (
        <div className="trd-news-how"><b>How it's caught early:</b> {n.how}</div>
      ) : null}
    </section>
  );
}

/* v3 OBJECT 4 — the notifications bell. CLIENT-DERIVED from the day's payload;
   there is no `alerts[]` in the schema and this must not invent one. Rules are
   the handshake's, deterministic, and each source is independently optional -
   a payload missing `news` or `today` simply contributes nothing.

   "Hot" drives the red badge: news items reading as record/breaking, topics
   whose summary carries a spike cue, every founder_radar spike, and today when it
   is momentum:hot or on_brand. Everything else is warm. Hot sorts first and
   the panel caps at 6; the badge counts ALL hot signals, so it never
   under-reports because of the cap. */
const TRD_HOT_NEWS_RE = /\b(record|breaking|all[- ]time|first[- ]ever)\b/i;
const TRD_HOT_TOPIC_RE = /\b(spik\w*|surg\w*|record|popping|breaking|blowing up)\b/i;
const TRD_NOTIF_CAP = 6;

function trdDeriveNotifications(payload) {
  const p = payload && typeof payload === "object" ? payload : {};
  const hot = [];
  const warm = [];

  trdArr(p.news?.items).forEach((it) => {
    const headline = trdStr(it?.headline);
    if (!headline) return;
    const isHot = TRD_HOT_NEWS_RE.test(headline + " " + trdStr(it?.why));
    (isHot ? hot : warm).push({
      icon: "📰", tag: "News", text: headline, tab: "trends",
    });
  });

  const topics = p.topic_watch?.topics;
  if (topics && typeof topics === "object") {
    Object.keys(topics).forEach((name) => {
      const t = topics[name];
      const summary = trdStr(t?.summary);
      if (!summary) return;
      const isHot = TRD_HOT_TOPIC_RE.test(summary);
      (isHot ? hot : warm).push({
        icon: "🔍", tag: "Topic · " + name, text: summary, tab: "topic-watch",
      });
    });
  }

  trdArr(p.founder_radar?.spikes).forEach((s) => {
    const plat = trdStr(s?.platform);
    const reason = trdStr(s?.reason);
    hot.push({
      icon: "🎯", tag: "Founder Radar",
      text: `Mention velocity spiking on ${plat || "a platform"}${reason ? " - " + reason : ""}.`,
      tab: "founder-radar",
    });
  });

  const today = p.today;
  if (today && typeof today === "object" && trdStr(today.name)) {
    const isHot = trdStr(today.momentum).toLowerCase() === "hot" || today.on_brand === true;
    (isHot ? hot : warm).push({
      icon: "📅", tag: "Today",
      text: `Today is ${trdStr(today.name)}${trdStr(today.momentum) ? " - " + trdStr(today.momentum) + " signal" : ""}${today.on_brand === true ? ", on-brand for Founder" : ""}.`,
      tab: "today",
    });
    const precog = today.precog;
    if (precog && typeof precog === "object" && trdStr(precog.day)) {
      warm.push({
        icon: "⭐", tag: "Prep ahead",
        text: `${trdStr(precog.day)}${trdStr(precog.when) ? " " + trdStr(precog.when) : ""}${trdStr(precog.last_year) ? " - " + trdStr(precog.last_year) : ""}.`,
        tab: "today",
      });
    }
  }

  return { hotCount: hot.length, items: [...hot, ...warm].slice(0, TRD_NOTIF_CAP) };
}

function TrdBell({ notifications, onGo }) {
  const { hotCount, items } = notifications;
  const [open, setOpen] = useState(false);
  const wrap = React.useRef(null);

  // A floating panel that can only be closed by its own button is a trap -
  // close on outside click and on Escape too.
  useEffect(() => {
    if (!open) return;
    const onDoc = (e) => { if (wrap.current && !wrap.current.contains(e.target)) setOpen(false); };
    const onKey = (e) => { if (e.key === "Escape") setOpen(false); };
    document.addEventListener("mousedown", onDoc);
    document.addEventListener("keydown", onKey);
    return () => { document.removeEventListener("mousedown", onDoc); document.removeEventListener("keydown", onKey); };
  }, [open]);

  return (
    <div className="trd-bell-wrap" ref={wrap}>
      <button className="trd-bell" onClick={() => setOpen((o) => !o)}
        aria-expanded={open} aria-haspopup="true"
        title="What's popping right now">
        🔔
        {hotCount > 0 ? <span className="trd-bell-badge">{hotCount}</span> : null}
      </button>
      {open ? (
        <div className="trd-notifs" role="dialog" aria-label="What's popping right now">
          <h4>
            <span>What's popping right now</span>
            <span className="trd-notifs-hot">{hotCount} hot</span>
          </h4>
          {items.length > 0 ? items.map((n, i) => (
            <button key={i} className="trd-notif" onClick={() => { setOpen(false); onGo(n.tab); }}>
              <span className="trd-notif-ic">{n.icon}</span>
              <span className="trd-notif-body">
                <span className="trd-notif-tag">{n.tag}</span>
                <span className="trd-notif-tx">{n.text}</span>
              </span>
              {i < hotCount ? <span className="trd-notif-dot" /> : null}
            </button>
          )) : (
            <p className="trd-notifs-empty">
              Nothing hot right now - this day's report carries no breaking news,
              spiking topic, or mention spike.
            </p>
          )}
        </div>
      ) : null}
    </div>
  );
}

/* Sub-tab registry — the order here is the strip order; the FIRST entry is the
   default (#s=trends with no tab). Same shape as INSIGHTS_TABS: a plain array
   of ["slug", "Label"] pairs, so it stays parseable. */
const TRENDS_TABS = [
  ["trends", "📡 Trends"],
  ["topic-watch", "🔍 Topic Watch"],
  ["founder-radar", "🎯 Founder Radar"],
  ["today", "📅 Today"],
];

/* The screen shell: date dropdown over every stored report day, the
   staleness banner (server-computed days_old, same freshness idiom as
   the Data Sync card), the per-day ingest receipt, and the browse-vs-act
   pointer to Insights → Ideas. */
function TrendsScreen() {
  const { route, navigate } = window.useApp();
  const [index, setIndex] = useState(null);      // /api/trends/reports
  const [indexErr, setIndexErr] = useState(null);
  const [date, setDate] = useState(null);
  const [report, setReport] = useState(null);    // /api/trends/report/<date>
  const [reportErr, setReportErr] = useState(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let live = true;
    T.trendsReports()
      .then((ix) => {
        if (!live) return;
        setIndex(ix); setIndexErr(null);
        if (ix.latest) setDate(ix.latest); else setLoading(false);
      })
      .catch((e) => { if (live) { setIndexErr(String(e.message || e)); setLoading(false); } });
    return () => { live = false; };
  }, []);

  useEffect(() => {
    if (!date) return;
    let live = true; // quick dropdown flips race their fetches — only the current date's response lands
    setLoading(true); setReportErr(null);
    T.trendsReport(date)
      .then((r) => { if (live) { setReport(r); setLoading(false); } })
      .catch((e) => { if (live) { setReportErr(String(e.message || e)); setReport(null); setLoading(false); } });
    return () => { live = false; };
  }, [date]);

  // Staleness is the SERVER's verdict (days_old vs the pull schedule) — the
  // client renders it, never re-derives it (a local clock would cry wolf
  // every morning before today's report is even due).
  const stale = !!(index && index.stale);

  // Sub-tab from the hash (#s=trends&tab=…). Unknown/absent -> the default,
  // never a blank panel. The default tab keeps a clean #s=trends hash.
  const tab = TRENDS_TABS.some(([s]) => s === route.tab) ? route.tab : TRENDS_TABS[0][0];
  const setTab = (slug) => navigate({ screen: "trends", tab: slug === TRENDS_TABS[0][0] ? null : slug });

  // The bell is derived from THIS day's payload, so switching report day
  // re-derives it rather than carrying yesterday's signals forward.
  const notifications = useMemo(
    () => trdDeriveNotifications(report && report.payload), [report]);

  return (
    // .page = the house content frame (padding + max-width) every screen
    // renders inside — without it the title/banner sit flush against the
    // content edge and the emoji clips.
    <div className="page trd-screen">
      <div className="trd-screen-head">
        <div>
          <h1 className="page-title">📡 Daily Trend Report</h1>
          <p className="page-sub">
            TikTok / X / Instagram — the raw daily report, for browsing.
            Matched plays live in <a href="#s=insights&tab=ideas">Insights → Ideas</a> (act).
          </p>
        </div>
        {/* Bell + date picker share the head's right side. The bell lives HERE,
            inside .trd-screen, not in the global app chrome: it reports on the
            loaded trend day and means nothing on the other screens. */}
        <div className="trd-head-right">
          {report && report.payload
            ? <TrdBell notifications={notifications} onGo={setTab} />
            : null}
          {index && (index.reports || []).length > 0 ? (
            <label className="trd-datepick">
              <span>Report day</span>
              <select value={date || ""} onChange={(e) => setDate(e.target.value)}>
                {(index.reports || []).map((r) => (
                  <option key={r.report_date} value={r.report_date}>
                    {r.report_date}{r.quiet_day ? " (quiet day)" : ""}
                  </option>
                ))}
              </select>
            </label>
          ) : null}
        </div>
      </div>

      <div className="itab-strip trd-tab-strip" role="tablist" aria-label="Trends sections">
        {TRENDS_TABS.map(([slug, label]) => (
          <button key={slug} id={"trdtab-" + slug} role="tab" aria-selected={tab === slug}
            aria-controls={"trdtab-panel-" + slug}
            className={"itab" + (tab === slug ? " active" : "")}
            onClick={() => setTab(slug)}>{label}</button>
        ))}
      </div>

      {stale ? (
        <div className="trd-stale-banner">
          Last report: {index.latest} ({index.days_old} {index.days_old === 1 ? "day" : "days"} old).
          The daily pull lands new reports ~{index.pull_utc || "13:45"} UTC — an older date here
          means the pipeline hasn't delivered since then; the last good report stays available.
        </div>
      ) : null}

      {indexErr ? <div className="trd-error">Trend store unavailable: {indexErr}</div> : null}
      {!indexErr && index && (index.reports || []).length === 0 ? (
        <div className="trd-empty-state">
          No reports stored yet. The backfill lands them:
          <code> python -m ingest.trend_mirror --sweep</code> (or --backfill &lt;file&gt;)
          — until then there is honestly nothing to show.
        </div>
      ) : null}

      {reportErr ? <div className="trd-error">Report failed to load: {reportErr}</div> : null}
      {loading && !report ? <div className="trd-empty">Loading…</div> : null}

      {report && report.payload ? (
        <>
          <div className="trd-receipt" id="trd-receipt">
            <span className="trd-receipt-day">{trdStr(report.payload.day_label) || report.report_date}</span>
            {report.payload.quiet_day ? <span className="trd-quiet-chip">quiet day</span> : null}
            {/* OUR check on this day's payload — the one affirmative marker on
                this screen that is backed by code we ran. It sits on the
                receipt line, at the grain we actually validated (the report),
                never on an individual claim inside it. */}
            <TrdValidation v={report.validation} />
            <span className="trd-receipt-meta">
              ingested {report.ingested_at ? agoWall(Date.parse(report.ingested_at)) : "—"}
              {" · "}{trdNum(report.thumbs_cached) != null ? report.thumbs_cached : 0} thumbnails cached at ingest
              {trdNum(report.thumbs_missed) > 0 ? `, ${report.thumbs_missed} missed (originals linked, may have expired)` : ""}
              {report.source_file ? ` · from ${report.source_file}` : ""}
            </span>
          </div>
          {/* Panels stay mounted; `hidden` swaps visibility so a tab switch
              never refetches the day or drops a sort/filter — same pattern as
              the Insights strip. Founder Radar and Today render only when their
              objects exist, so v1/v2 days keep working: their tabs show an
              honest "not in this day's report" line instead of a blank panel. */}
          {TRENDS_TABS.map(([slug]) => (
            <div key={slug} id={"trdtab-panel-" + slug} role="tabpanel"
              aria-labelledby={"trdtab-" + slug} hidden={tab !== slug}>
              {slug === "trends" ? <TrendReportView data={report.payload} /> : null}
              {slug === "topic-watch" ? (
                report.payload.topic_watch
                  ? <TrdTopicWatch data={report.payload.topic_watch} />
                  : <div className="trd-empty">No Topic Watch in this day's report (added in schema v3).</div>
              ) : null}
              {slug === "founder-radar" ? (
                report.payload.founder_radar
                  ? <TrdFounderRadar data={report.payload.founder_radar} />
                  : <div className="trd-empty">No Founder Radar in this day's report (added in schema v2).</div>
              ) : null}
              {slug === "today" ? (
                report.payload.today
                  ? <TrdToday data={report.payload.today} />
                  : <div className="trd-empty">No Today card in this day's report (added in schema v3).</div>
              ) : null}
            </div>
          ))}
        </>
      ) : null}
    </div>
  );
}

Object.assign(window, { TrendsScreen, TrendReportView });
