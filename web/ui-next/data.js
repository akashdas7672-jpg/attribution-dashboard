/* ============================================================
   data.js — REAL data layer (replaces the seeded mock).

   Exposes window.TRACKER with the SAME surface the screens consume
   (PLATFORMS, FORMATS, POSTS, HANDLES, EDITORS, CHANNELS, selectors), but
   backed by the live FastAPI instead of a local POSTS array.

   The API does all ranking/filtering/aggregation server-side, so this layer:
     • boot()  — GET /api/filters once → platform/format enums + data-backed
                 date bounds + which handles are "main".
     • load(f) — on every filter change, fetches /api/split (current + previous
                 window, for the delta), /api/leaderboard, /api/channels,
                 /api/editors in parallel and normalizes them into the mock shape.

   Sync selectors that the mock computed over a local array (filterPosts,
   sumMetrics, editorStats…) are re-pointed at the server-filtered result set.
   Where the API exposes nothing (per-post editor on the list, per-editor post
   breakdown, post titles, channel followers/reach, engagement on list rows),
   the field is null/empty and the screens degrade gracefully.
   ============================================================ */
(function () {
  // ---------------- tiny fetch layer (mirrors web/ui/src/api.js) ----------------
  const BASE = ''; // Vite proxies /api -> FastAPI on :8000, so relative + same-origin.

  // A 200 whose body is NOT JSON is never our API — it's an auth interstitial
  // (Cloudflare Access / OAuth re-login) or a proxy page standing in for it.
  // postJSON returning null there made the Create click a SILENT no-op
  // (watched-draft report 2026-08-10: result card renders nothing, no error,
  // button re-arms) — and a retry can mint a DUPLICATE ticket when the
  // swallowed response was a real create. Throw loudly instead.
  async function getJSON(path) {
    const res = await fetch(`${BASE}${path}`);
    if (!res.ok) {
      let detail = res.statusText;
      try { detail = (await res.json()).detail || detail; } catch (_) { /* non-json */ }
      throw new Error(`${res.status}: ${detail}`);
    }
    return res.json();
  }
  async function postJSON(path, body) {
    const res = await fetch(`${BASE}${path}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
    let data = null;
    let parsed = true;
    try { data = await res.json(); } catch (_) { parsed = false; /* non-json body */ }
    if (!res.ok) {
      // FastAPI detail may be a string OR an object ({message, errors, resolution}).
      // statusText is EMPTY on HTTP/2 (no reason phrase) — without the numeric
      // fallback an unparseable error body (Cloudflare's branded 502 page,
      // live 2026-08-10 20:40Z) built Error("") and the falsy message rendered
      // NO banner at all: a silent dead click on a real failure.
      const d = data && data.detail;
      const unreadable = `the server failed (HTTP ${res.status}) and the answer ` +
        'was not readable — if this was the Create step, check ClickUp for the ' +
        'ticket before retrying (a blind retry can create a duplicate)';
      const msg = (d && (d.message || (typeof d === 'string' ? d : null)))
        || (!parsed ? unreadable : (res.statusText || `the server failed (HTTP ${res.status})`));
      const e = new Error(`${msg}`);
      e.status = res.status; e.detail = d;
      throw e;
    }
    if (!parsed || data === null) {
      const e = new Error(
        `The server answered ${res.status} but not with data — most likely a ` +
        'sign-in redirect (session expired). Refresh the page and sign in again. ' +
        'If this was the Create step, CHECK CLICKUP FIRST: the ticket may have ' +
        'been created even though this screen could not read the answer — ' +
        'retrying blind can create a duplicate.');
      e.status = res.status; e.nonJson = true;
      throw e;
    }
    return data;
  }
  function qs(params) {
    const sp = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== '') sp.set(k, v);
    });
    const s = sp.toString();
    return s ? `?${s}` : '';
  }
  const api = {
    filters: () => getJSON('/api/filters'),
    split: (p = {}) => getJSON(`/api/split${qs(p)}`),
    pipeline: () => getJSON(`/api/pipeline`),   // View B — global pipeline hygiene (no filters)
    movers: (p = {}) => getJSON(`/api/movers${qs(p)}`),  // Overview cards — real snapshot-to-snapshot velocity
    reach: (p = {}) => getJSON(`/api/reach${qs(p)}`),    // Insights Layer 1 — within-cohort reach ranking
    readiness: () => getJSON('/api/insights/readiness'), // Phase-5 join-integrity gate (server-computed)
    drivers: (p = {}) => getJSON(`/api/drivers${qs(p)}`), // Phase-5 driver modelling — correlational, DRIVER_MODEL_ENABLED-gated
    leaderboard: (p = {}) => getJSON(`/api/leaderboard${qs(p)}`),
    channels: (p = {}) => getJSON(`/api/channels${qs(p)}`),
    editors: (p = {}) => getJSON(`/api/editors${qs(p)}`),
    post: (id) => getJSON(`/api/post/${encodeURIComponent(id)}`),
    secondChances: (p = {}) => getJSON(`/api/second-chances${qs(p)}`), // Insights — under-target video, flat per post
    scWeekly: (p = {}) => getJSON(`/api/second-chances/weekly${qs(p)}`), // chance rows over confirmed chains, week x position
    momentQueue: (p = {}) => getJSON(`/api/moment-pairs/queue${qs(p)}`),  // Moment Pairing — pending proposals
    momentStats: () => getJSON('/api/moment-pairs/stats'),                 // Moment Pairing — accept-rate telemetry
    momentDecide: (b) => postJSON('/api/moment-pairs/decide', b),
    momentManual: (b) => postJSON('/api/moment-pairs/manual', b),
  };

  // ---------------- enum styling (the design's palette, keyed by REAL values) ----------------
  // NB: real platform vocabulary is `x` (not `twitter`); formats are network-specific
  // strings (INSTAGRAM_REEL, YOUTUBE_VIDEO…), not the mock's short ids.
  const PLATFORM_STYLE = {
    instagram: { name: 'Instagram', color: '#E1306C' },
    tiktok: { name: 'TikTok', color: '#10100F' },
    youtube: { name: 'YouTube', color: '#FF0000' },
    x: { name: 'X', color: '#10100F' },
    twitter: { name: 'X', color: '#10100F' }, // alias, just in case
    threads: { name: 'Threads', color: '#10100F' },
    linkedin: { name: 'LinkedIn', color: '#0A66C2' },
    facebook: { name: 'Facebook', color: '#1877F2' },
  };
  const FORMAT_LABEL = {
    INSTAGRAM_REEL: 'Reel', INSTAGRAM_MEDIA: 'Post', INSTAGRAM_STORY: 'Story',
    YOUTUBE_VIDEO: 'Video', YOUTUBE_SHORT: 'Short',
    TIKTOK_VIDEO: 'TikTok',
    FACEBOOK_POST: 'Post', FACEBOOK_REEL: 'Reel',
    LINKEDIN_PERSONAL_POST: 'Post',
    THREADS_POST: 'Thread',
    TWEET: 'Tweet', TWITTER_REPLY: 'Reply', RETWEET_COMMENT: 'Quote RT',
  };
  // Mirror the server's VIDEO_FORMAT_TOKENS so client video/non-video matches ranking.
  const VIDEO_TOKENS = ['REEL', 'SHORT', 'VIDEO'];
  const isVideoFormat = (fmt) => VIDEO_TOKENS.some((t) => (fmt || '').toUpperCase().includes(t));
  const prettyFormat = (fmt) =>
    FORMAT_LABEL[fmt] ||
    String(fmt || '').replace(/^[A-Z]+_/, '').replace(/_/g, ' ').toLowerCase()
      .replace(/\b\w/g, (c) => c.toUpperCase()) || '—';
  const prettyPlatform = (p) =>
    (PLATFORM_STYLE[p] && PLATFORM_STYLE[p].name) ||
    String(p || '').replace(/\b\w/g, (c) => c.toUpperCase());

  function buildPlatforms(list) {
    const out = {};
    (list || []).forEach((p) => {
      const s = PLATFORM_STYLE[p] || { name: prettyPlatform(p), color: '#71717a' };
      out[p] = { id: p, name: s.name, color: s.color };
    });
    return out;
  }
  function buildFormats(list) {
    const out = {};
    (list || []).forEach((f) => {
      out[f] = { id: f, label: prettyFormat(f), isVideo: isVideoFormat(f), noise: EXCLUDED.has(f) };
    });
    return out;
  }

  // ---------------- normalizers (API row -> mock-shaped object) ----------------
  // A timestamp with no zone marker is UTC, NOT local. A.I.R. stores published_at
  // as a timezone-NAIVE UTC datetime (its DB runs Etc/UTC), so it serialises as
  // "2026-04-28T13:02:32" — and Date.parse reads a bare datetime like that as
  // LOCAL time. On an ET laptop that silently shifts every post by 4-5 hours,
  // which is invisible in a "2d ago" label and very visible in a clock time.
  const toMs = (iso) => {
    if (!iso) return null;
    const s = String(iso);
    const zoned = /(?:Z|[+-]\d{2}:?\d{2})$/.test(s);
    const t = Date.parse(zoned || !s.includes("T") ? s : s + "Z");
    return Number.isNaN(t) ? null : t;
  };

  function normPost(r) {
    return {
      id: r.post_id,
      // caption-as-identity: the cleaned caption (display_title), or null —
      // the tracker falls back to the ticket name map, then the handle.
      title: r.display_title || null,
      // A handle's identity is (platform, handle) — the same grain /api/channels
      // groups by, so a post and its channel resolve to the SAME row. The bare
      // name is not an identity: "founderhq" on Instagram and "founderhq" on Threads
      // are different accounts (and A.I.R. can brand them differently).
      handleId: `${r.platform}:${r.handle}`,
      handle: r.handle,
      platform: r.platform,
      format: r.post_format,
      isVideo: !!r.is_video,
      noise: EXCLUDED.has(r.post_format),
      views: r.views || 0,
      // static formats (IG Carousel/BSU): views ARE impressions, marked honestly
      viewsAreImpressions: !!r.views_are_impressions,
      impressions: r.impressions || 0,
      reach: r.reach || 0,
      engagement: 0,                     // not on list rows (degraded)
      publishedAt: toMs(r.published_at),
      editorId: null,                    // not on list rows (detail endpoint has it)
      linked: null, hasLiveLink: null, hasDrive: null,
      permalink: r.permalink,
      tier: r.tier || r.handle_type,
      handleType: r.handle_type,
      rankMetric: r.rank_metric,
    };
  }
  function normChannel(r) {
    return {
      // A channel is a (platform, handle) PAIR — that is the grain /api/channels
      // groups by, and the id has to carry both or React reuses one row's DOM for
      // another platform's account of the same name.
      id: `${r.platform}:${r.handle}`,
      handle: r.handle,
      platform: r.platform,
      platformName: (PLATFORM_STYLE[r.platform] && PLATFORM_STYLE[r.platform].name) || r.platform,
      tier: r.tier || r.handle_type,
      brand: r.brand || null,            // A.I.R.'s brand for this handle; null = no A.I.R. entry yet
      tierFromAir: !!r.tier_from_air,
      followers: null,                   // not exposed by /api/channels (degraded)
      posts: r.posts || 0,
      views: r.total_views || 0,
      lastPostAt: toMs(r.last_post_at),
    };
  }
  function normEditor(r) {
    return {
      id: r.person_id,
      name: r.display_name || r.person_id,
      email: r.email,
      // TRI-STATE (D3). is_automated may be null = "could not resolve"; `!!null` would
      // silently re-create the fail-open this replaced, so unverified is kept SEPARATE and
      // isAutomated stays strictly true-means-automated.
      isAutomated: r.is_automated === true,
      provenanceUnverified: !!r.provenance_unverified || r.is_automated === null,
      _stats: {
        contentCount: r.content_count || 0,
        completedCount: r.completed_count || 0,
        // ticket grain, all-time: completed tickets with >= 1 matched post — a strict
        // subset of completedCount (the bar/coverage pair shares ONE grain).
        completedLinked: r.completed_linked || 0,
        unstatusedCount: r.unstatused_count || 0,
        linkedCount: r.linked_items || 0,
        fallbackItems: r.fallback_items || 0,
        // Honest coverage at ONE grain: completed-with-link / completed (both
        // all-time, ticket grain — numerator is a subset, so no clamp needed).
        coverage: r.completed_count ? Math.min(1, (r.completed_linked || 0) / r.completed_count) : 0,
        views: r.views || 0,
        impressions: r.impressions || 0,
        reach: r.reach || 0,
        engagement: r.engagement || 0,
        linkedPostIds: r.linked_post_ids || [],
        // {post_id, title} per linked post — backfills ids-only if the API predates it.
        linkedPosts: r.linked_posts || (r.linked_post_ids || []).map((id) => ({ post_id: id, title: null })),
      },
    };
  }

  // ---------------- store state ----------------
  let EXCLUDED = new Set();
  let NOW = Date.now();
  const DAY = 86400000;

  const T = {
    DAY,
    get NOW() { return NOW; },
    status: 'booting',
    error: null,
    loading: true,
    meta: null,
    analyzeCaps: {},       // {vertex, youtube, instagram, facebook} from /api/filters (reformat capability)
    bounds: { min: null, max: null },
    mainHandles: new Set(),
    PLATFORMS: {},
    PORTFOLIOS: [],        // A.I.R.'s Portfolio -> Brand hierarchy (/api/filters)
    portfolioDefault: [],  // which of them the dashboard opens on
    FORMATS: {},
    POSTS: [],
    HANDLES: [],
    CHANNELS: [],
    EDITORS: [],
    editorsReady: false,   // /api/editors lands AFTER first paint — see loadEditors
    editorTotals: null,
    postEditor: {},        // post_id -> { id, name }, inverted from editors' linked posts
    postTitle: {},         // post_id -> ClickUp ticket title, for the Tracker Content column
    split: null,
    splitPrev: null,
    pipeline: null,        // View B — /api/pipeline (ClickUp production-hygiene snapshot)
    movers: null,          // Overview "Since you last looked" — /api/movers (real velocity)
  };

  // ---- subscription (for useSyncExternalStore in App) ----
  const listeners = new Set();
  let snapshot = { status: 'booting', version: 0, loading: true, error: null };
  function emit(patch) {
    Object.assign(T, patch); // keep T fields live for synchronous reads in render
    snapshot = {
      status: patch.status !== undefined ? patch.status : snapshot.status,
      version: patch.version !== undefined ? patch.version : snapshot.version,
      loading: patch.loading !== undefined ? patch.loading : snapshot.loading,
      error: patch.error !== undefined ? patch.error : snapshot.error,
    };
    listeners.forEach((l) => l());
  }
  T.subscribe = (l) => { listeners.add(l); return () => listeners.delete(l); };
  T.getSnapshot = () => snapshot;

  // ---------------- boot: enums + date bounds ----------------
  let booted = false;
  T.boot = async () => {
    if (booted) return;
    booted = true;
    try {
      const f = await api.filters();
      EXCLUDED = new Set(f.excluded_formats || []);
      NOW = f.date_max ? Date.parse(`${f.date_max}T23:59:59Z`) : Date.now();
      T.meta = f;
      // Per-deployment reformat (Track B) capability — booleans only ({vertex,
      // youtube, instagram}). The Insights reformat panel reads these to set
      // honest expectations: YouTube works wherever Vertex is configured;
      // Instagram needs the Meta media token promoted to this deployment.
      T.analyzeCaps = f.analyze || {};
      T.bounds = { min: f.date_min, max: f.date_max, publishedMin: f.published_min || f.date_min };
      T.mainHandles = new Set(f.main_handles || []);
      T.PLATFORMS = buildPlatforms(f.platforms);
      T.PORTFOLIOS = f.portfolios || [];
      T.portfolioDefault = f.portfolio_default || [];
      T.FORMATS = buildFormats(f.formats);
      emit({ status: 'booted', error: null });
    } catch (e) {
      emit({ status: 'error', error: e.message, loading: false });
    }
  };

  // ---------------- param mapping: design filters -> API query ----------------
  // Design filter state: { from, to (epoch ms), platform, format(all|video|nonvideo),
  // tier(all|main|alt), includeReplies }. The API takes platform (exact), start/end
  // (YYYY-MM-DD), include_replies. format(video/nonvideo) and tier have NO server
  // param — they're applied client-side in filterPosts() against handle_type/is_video.
  const toISODate = (ms) => new Date(ms).toISOString().slice(0, 10);
  // A.I.R. portfolio selection -> the `portfolios` query param. An EMPTY list
  // means every portfolio (the server reads "" that way); the UI never sends a
  // selection of none, because a dashboard showing nothing is not a filter state
  // anyone chose.
  function portfolioParam(f) {
    const sel = f.portfolios;
    if (!Array.isArray(sel) || !sel.length) return undefined;
    const all = (T.PORTFOLIOS || []).map((x) => x.name);
    if (all.length && sel.length === all.length) return undefined;   // all = unset
    return sel.join(',');
  }
  function serverParams(f) {
    return {
      platform: f.platform && f.platform !== 'all' ? f.platform : undefined,
      start: f.from && f.from > 0 ? toISODate(f.from) : undefined,
      end: f.to ? toISODate(f.to) : undefined,
      include_replies: f.includeReplies ? 'true' : undefined,
      portfolios: portfolioParam(f),
    };
  }
  function prevWindowParams(f) {
    const len = f.to - f.from;
    if (!(len > 0) || !f.from || f.from <= 0) return null; // all-time has no prior window
    return {
      platform: f.platform && f.platform !== 'all' ? f.platform : undefined,
      portfolios: portfolioParam(f),
      start: toISODate(f.from - len),
      end: toISODate(f.from),
      include_replies: f.includeReplies ? 'true' : undefined,
    };
  }

  function buildHandles() {
    // Union of channel rows + any handle seen in POSTS (so handleById never misses).
    const byId = new Map();
    T.CHANNELS.forEach((c) => byId.set(c.id, { ...c }));
    T.POSTS.forEach((p) => {
      if (!byId.has(p.handleId)) {
        byId.set(p.handleId, {
          id: p.handleId, handle: p.handle, platform: p.platform,
          platformName: (PLATFORM_STYLE[p.platform] && PLATFORM_STYLE[p.platform].name) || p.platform,
          tier: p.tier, brand: null, tierFromAir: false, followers: null,
          posts: 0, views: 0, lastPostAt: null,
        });
      }
    });
    T.HANDLES = [...byId.values()];
  }

  // ---------------- editors: loaded AFTER the first paint ----------------
  // Its own sequence guard, because a filter change can supersede it exactly like
  // the main load. Failure here is a non-event: the dashboard keeps working, the
  // editor badges simply stay blank.
  async function loadEditors(p, seq) {
    try {
      const ed = await api.editors({ ...p, limit: 200 });
      if (seq !== loadSeq) return;
      T.EDITORS = (ed.rows || []).map(normEditor);
      T.editorTotals = ed.totals || null;
      // Per-post editor badge + ticket name: invert each editor's matched posts
      // into post_id -> editor and post_id -> ticket title. Same matcher output.
      const pe = {}, pt = {};
      T.EDITORS.forEach((e) => (e._stats.linkedPosts || []).forEach(({ post_id, title }) => {
        if (post_id && !pe[post_id]) pe[post_id] = { id: e.id, name: e.name, isAutomated: e.isAutomated };
        if (post_id && title && !pt[post_id]) pt[post_id] = title;
      }));
      T.postEditor = pe;
      T.postTitle = pt;
      T.editorsReady = true;
      emit({ version: T.getSnapshot().version + 1 });   // re-render with the badges
    } catch (e) {
      if (seq === loadSeq) T.editorsReady = false;
    }
  }

  // ---------------- load: the per-filter data fetch ----------------
  let loadSeq = 0;
  T.load = async (f) => {
    const seq = ++loadSeq;
    T.editorsReady = false;
    emit({ loading: true });
    try {
      const p = serverParams(f);
      const prevP = prevWindowParams(f);
      // REAL progress, not a timer. Each request reports as it lands, so the
      // splash bar reflects what has actually arrived — measured on production,
      // /api/editors alone is ~15.8s and 4.3MB, which is most of the wait.
      const steps = [
        ["Reach by brand", () => api.split(p)],
        ["Previous window", () => (prevP ? api.split(prevP) : Promise.resolve(null))],
        ["Ticket pipeline", () => api.pipeline()],
        ["Top posts", () => api.leaderboard({ ...p, limit: 200 })],
        ["Channels", () => api.channels({ ...p, limit: 200 })],
        // Movers honor the active PLATFORM pill (+ reply toggle) but NOT the date range —
        // velocity is "what moved in the latest snapshot interval", not a windowed sum.
        ["Movement", () => api.movers({ platform: p.platform, include_replies: p.include_replies })],
      ];
      let landed = 0;
      emit({ loading: true, progress: { done: 0, total: steps.length, label: steps[0][0] } });
      const settled = await Promise.all(steps.map(([label, run]) =>
        run().then((r) => {
          landed += 1;
          if (seq === loadSeq) {
            emit({ loading: true, progress: { done: landed, total: steps.length, label } });
          }
          return r;
        })));
      const [split, splitPrev, pipeline, lb, ch, movers] = settled;
      if (seq !== loadSeq) return; // a newer load superseded this one
      T.split = split;
      T.splitPrev = splitPrev;
      T.pipeline = pipeline;
      T.movers = movers;
      T.POSTS = (lb.rows || []).map(normPost);
      T.CHANNELS = (ch.rows || []).map(normChannel);
      buildHandles();
      // The dashboard is USABLE now. /api/editors is deliberately NOT part of the
      // wait: measured on production it is ~15.8s and 4.3MB on its own — the bulk
      // of a 15-60s boot — and nothing on the first screen NEEDS it. It carries
      // the per-post editor badge and ticket name, which are decoration on rows
      // that render fine without them. So it loads in the background and the
      // badges fill in a beat later, instead of holding the whole app hostage.
      emit({ status: 'ready', loading: false, error: null, progress: null,
             version: snapshot.version + 1 });
      loadEditors(p, seq);
    } catch (e) {
      if (seq !== loadSeq) return;
      // Keep showing prior data on a refetch error; only hard-fail the first load.
      emit({ status: snapshot.status === 'ready' ? 'ready' : 'error', error: e.message, loading: false });
    }
  };

  T.fetchPost = (id) => api.post(id);

  // Insights Layer 1 — fetched on demand (window is Insights-local state, not a global
  // filter). Honors the active platform pill + reply toggle, mapped like the panels.
  T.fetchReach = (window, f = {}) => api.reach({
    window,
    platform: f.platform && f.platform !== 'all' ? f.platform : undefined,
    include_replies: f.includeReplies ? 'true' : undefined,
  });

  // Phase-5 readiness: the join-integrity gate is measured server-side (it used to be
  // a hardcoded constant in the screen). Fetched on demand by the Insights screen.
  T.fetchReadiness = () => api.readiness();

  // Second chances — main-handle video that came in under its channel's views
  // target. Deliberately takes neither the global platform pill nor the date
  // range: the window ("trailing 90 days, excluding the last 14") is the
  // definition of the surface, not a control, and the channel filter is
  // section-local so it cannot be confused with the page-wide pill.
  T.fetchSecondChances = (p = {}) => api.secondChances(p);
  T.fetchSCWeekly = (p = {}) => api.scWeekly(p);

  // Moment Pairing Queue — human-confirmed cut identity. The queue is paged and
  // strongest-first server-side; decisions and manual pairs write our OWN db.
  T.momentQueue = (p = {}) => api.momentQueue(p);
  T.momentStats = () => api.momentStats();
  T.momentDecide = (pairId, decision) => api.momentDecide({ pair_id: pairId, decision });
  T.momentManual = (a, b) => api.momentManual({ permalink_a: a, permalink_b: b });

  // Driver modelling (Phase 5). Honors the Insights platform filter only — the
  // analysis window is fixed server-side (last 12 completed Sun–Sat weeks) so a
  // date-range control can't be used to fish for a finding that isn't stable.
  T.fetchDrivers = (f = {}) =>
    api.drivers(f.platform && f.platform !== 'all' ? { platform: f.platform } : {});

  // Plays — the weekly brief composed from audited trend→corpus matches
  // (Ideas tab + the Overview act-now chip). Deliberately unfiltered: a play is
  // a dated intelligence unit, not a windowed metric.
  T.fetchPlays = (scope) => getJSON('/api/plays' + (scope ? `?scope=${scope}` : ''));
  T.setPlayStatus = (trendId, reportDate, status) =>
    postJSON('/api/plays/status', { trend_id: trendId, report_date: reportDate, status });

  // One editor's individual credited posts (work-table + worklist). Honors the same
  // filter window as the panels (platform/date), mapped via serverParams.
  T.fetchEditorPosts = (personId, f) =>
    getJSON(`/api/editor/${encodeURIComponent(personId)}/posts${qs(serverParams(f || {}))}`);

  // The Posts browser: the SAME leaderboard query the Overview panel uses, plus its
  // own search / ticket / sort / paging params. Routed through serverParams so the
  // shared window (epoch ms -> ISO dates, the portfolio list -> one param) is
  // converted in ONE place — a screen doing that conversion itself is how a view
  // ends up filtering a different range than the panels beside it.
  T.fetchPosts = (f, extra) => getJSON(`/api/leaderboard${qs({ ...serverParams(f || {}), ...(extra || {}) })}`);

  // Assign a post to a ticket — the Posts browser's write. `targets` lists tickets
  // whose Live Link is still empty (searched by name); `assign` performs the write.
  T.assignTargets = (q) => getJSON(`/api/posts/assign/targets${qs({ q: q || undefined, limit: 20 })}`);
  T.assignPost = (post_id, clickup_task_id) =>
    postJSON('/api/posts/assign', { post_id, clickup_task_id });

  // ---- Create Ticket (Drive -> ClickUp) — the dashboard's only WRITE surface ----
  // context = form scaffolding (read); preview = resolve plan, no write; create = the write.
  T.submitContext = () => getJSON('/api/submit/context');
  T.submitPreview = (body) => postJSON('/api/submit/preview', body);
  T.submitCreate = (body) => postJSON('/api/submit/create', body);

  // ---- Session identity (hosted Google login; 401 when signed out / local dev) ----
  T.authMe = () => getJSON('/auth/me');

  // ---- Review Queue (matcher proposals; fixture-backed until live thumbnails) ----
  // accept = the dashboard's second write surface, same confirm-before-write contract.
  T.reviewQueue = () => getJSON('/api/review/queue');
  T.reviewCase = (id) => getJSON(`/api/review/case/${encodeURIComponent(id)}`);
  T.reviewAsset = (id) => getJSON(`/api/review/asset/${encodeURIComponent(id)}`);  // ticket-side Drive asset
  T.reviewAcceptPreview = (body) => postJSON('/api/review/accept/preview', body);
  T.reviewAccept = (body) => postJSON('/api/review/accept', body);
  T.reviewDismiss = (body) => postJSON('/api/review/dismiss', body);  // local triage state, never ClickUp

  // ---- Live-link suggestions (A.I.R.-scored ticket->post proposals; the Review Queue's
  //      "Suggested" tab). affirm = the same write surface + confirm-before-write contract
  //      as reviewAccept; reject = local triage, never ClickUp. ----
  T.reviewFunnel = (stage) => getJSON('/api/review/funnel' + (stage ? `?stage=${encodeURIComponent(stage)}` : ''));  // canonical funnel; with ?stage= also returns that stage's ticket ids
  T.suggestionsQueue = (view) => getJSON('/api/suggestions/queue' + (view ? `?view=${encodeURIComponent(view)}` : ''));
  // The queue ships each ticket's BEST candidate only; the rest of a ticket's
  // candidates and every breakdown come from here when a ticket is selected.
  // Measured 2026-10-04: the old all-in-one response was 3,113 KB for 859
  // tickets to render one card, and a per-ticket detail is 10.7 KB.
  T.suggestionTicket = (id, view) => getJSON(`/api/suggestions/ticket/${encodeURIComponent(id)}`
    + (view ? `?view=${encodeURIComponent(view)}` : ''));
  // Counts with NO groups. screens-review.jsx used suggestionsQueue purely for
  // counts.suggested, which downloaded the entire queue for one integer.
  T.suggestionCounts = (view) => getJSON('/api/suggestions/counts' + (view ? `?view=${encodeURIComponent(view)}` : ''));
  T.suggestionAffirmPreview = (body) => postJSON('/api/suggestions/affirm/preview', body);
  T.suggestionAffirm = (body) => postJSON('/api/suggestions/affirm', body);
  T.suggestionReject = (body) => postJSON('/api/suggestions/reject', body);

  // ---- On-demand sync (member-tier; ingest of the app's OWN DB) ----
  T.syncNow = (sources) => postJSON('/api/sync', sources ? { sources } : {});
  T.syncStatus = () => getJSON('/api/sync/status');

  // ---- Weekly X CSV drop (member-tier; stages the classification CSV into the
  //      drop dir + upserts x_text_tweets). Raw body, not multipart — the file
  //      IS the payload; the name travels as a query param. ----

  // ---- Daily Trend Report drop (member-tier; validates + stores the external
  //      TT/X trend-watch JSON — trends only by design, corpus anchoring is
  //      ours). One report per day; a same-day re-upload supersedes. Raw JSON
  //      body — the landed filename derives from the payload's report_date. ----
  T.trendStatus = () => getJSON('/api/trend-reports/status');

  // ---- /trends (report-mirror stream): the Drive-fed daily report the
  //      Trends screen browses. Reads only — ingest is the mirror pipeline. ----
  T.trendsReports = () => getJSON('/api/trends/reports');

  // ---- Weekly transcript-drop feed receipt (Data Sync): coverage watermark,
  //      expected drop, pending git catch-up, server-computed verdict. ----
  T.transcriptStatus = () => getJSON('/api/transcripts/status');
  T.trendsReport = (d) => getJSON(`/api/trends/report/${encodeURIComponent(d)}`);

  T.trendUpload = async (file) => {
    const res = await fetch(`${BASE}/api/trend-reports/upload`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: file,
    });
    let data = null;
    try { data = await res.json(); } catch (_) { /* non-json error body */ }
    if (!res.ok) {
      const d = data && data.detail;
      const msg = (d && (d.message || (typeof d === 'string' ? d : null))) || res.statusText;
      const e = new Error(`${msg}`);
      e.status = res.status; e.detail = d;
      throw e;
    }
    return data;
  };

  // ---- Usage visibility (who's using the app — logins + audit trails) ----
  T.usage = () => getJSON('/api/usage');

  // ---- Channels registry + effective-dated ownership (member-tier; writes only
  //      our OWN SQLite — assign closes the open range and opens the next, so
  //      history is never rewritten; update/delete are explicit corrections) ----
  T.registry = () => getJSON('/api/registry');
  T.registryChannel = (id) => getJSON('/api/registry/channel/' + encodeURIComponent(id));
  T.registryAddChannel = (b) => postJSON('/api/registry/channel', b);
  T.registryUpdateChannel = (b) => postJSON('/api/registry/channel/update', b);
  T.registryAssign = (b) => postJSON('/api/registry/assign', b);
  T.registryEnd = (b) => postJSON('/api/registry/end', b);
  T.registryOwnershipUpdate = (b) => postJSON('/api/registry/ownership/update', b);
  T.registryOwnershipDelete = (b) => postJSON('/api/registry/ownership/delete', b);
  // ---- Events — per-event clip tracking over the parent_events registry
  //      (read-only; metrics are "published & linked only", every number
  //      travels with its coverage denominator) ----
  T.events = (era, sort, dir) => getJSON('/api/events' + qs({
    era: era || undefined,
    sort: sort && sort !== 'date' ? sort : undefined,
    dir: dir && dir !== 'desc' ? dir : undefined,
  }));
  T.eventDetail = (id) => getJSON('/api/events/' + encodeURIComponent(id));
  // Create Parent Event — confirm-before-create (mirrors the /api/submit flow):
  // context 403s when WRITE_ENABLED is off, preview never writes, create is the
  // one write and returns read-back verification + the registry mirror state.
  T.eventCreateContext = () => getJSON('/api/events/create/context');
  T.eventCreatePreview = (b) => postJSON('/api/events/create/preview', b);
  T.eventCreate = (b) => postJSON('/api/events/create', b);
  // Event status change — ONE event per call (there is no bulk endpoint). The
  // response's `persisted` is ClickUp's own read-back; render THAT, never the
  // requested value. `from_status` is required so a change made BEFORE this
  // request is caught (409) instead of being silently overwritten — it is a
  // read-then-write guard, NOT compare-and-swap: two operators confirming
  // simultaneously both pass the check and the last PUT wins. ClickUp offers no
  // conditional write, so that residual race is accepted, not solved.
  T.eventStatusOptions = () => getJSON('/api/events/status/options');
  T.eventStatusChange = (id, b) =>
    postJSON('/api/events/' + encodeURIComponent(id) + '/status', b);

  // Weekly Posting — the ownership lens (per owner per Sun–Sat week): content
  // count + those posts' impressions, plus the per-handle drill-down.
  // Pass BOTH start and end (YYYY-MM-DD) for a custom range — the API snaps it
  // to whole Sun–Sat weeks and echoes the resolved window; `weeks` then goes
  // unused server-side, so callers omit it in range mode.
  T.postingBoard = (weeks, platform, start, end) =>
    getJSON('/api/postingboard' + qs({ weeks, platform: platform || undefined,
                                       start: start || undefined, end: end || undefined }));
  T.postingPerson = (personId, weeks, platform, start, end) =>
    getJSON('/api/postingboard/' + encodeURIComponent(personId) +
            qs({ weeks, platform: platform || undefined,
                 start: start || undefined, end: end || undefined }));

  // ---- Track B: Analyze this winner (cached Gemini call; read-only insight) ----
  T.analyze = (post_id, context, force) =>
    postJSON('/api/analyze', { post_id, context: context || null, force: !!force });
  T.analysis = (post_id) => getJSON('/api/analysis?post_id=' + encodeURIComponent(post_id));

  // ---- Archive moments (Insights secondary): verbatim transcript moments +
  //      our own past packaging for a winner's topic. Retrieval only, gated. ----
  T.archiveMoments = (post_id) => getJSON('/api/archive-moments?post_id=' + encodeURIComponent(post_id));

  // ---- Weekly Platform Call Decks (the deck-payload spine; derived at request) ----
  T.deck = (platform, week, followers) => {
    const q = new URLSearchParams();
    if (platform) q.set('platform', platform);
    if (week) q.set('week', week);
    if (followers != null && followers !== '') q.set('followers', followers);
    const qs = q.toString();
    return getJSON('/api/deck' + (qs ? `?${qs}` : ''));
  };

  // Kick off the real Google Slides deck build — ASYNC: returns { job_id, state:'running' }.
  // The heavy build (~100 Drive/Slides round-trips) runs on the server's daemon thread so it
  // can't trip Cloudflare's ~100s edge timeout; poll deckGenStatus until done|failed.
  T.deckGenerate = (platform, week, followers, extra) => {
    const q = new URLSearchParams();
    if (platform) q.set('platform', platform);
    if (week) q.set('week', week);
    if (followers != null && followers !== '') q.set('followers', followers);
    // null/undefined = "not provided" (the server falls back to persisted/auto); an EMPTY
    // STRING is meaningful for the shoutout fields (explicit "clear this line") — send it.
    if (extra) Object.entries(extra).forEach(([k, v]) => { if (v != null) q.set(k, v); });
    const qs = q.toString();
    return postJSON('/api/deck/generate' + (qs ? `?${qs}` : ''), {});
  };
  // The persisted per-(platform, week) shoutout lines (verbatim user text; '' = cleared) —
  // {} until a generate saved text. Prefills the Shoutouts fields so regenerating keeps them.
  T.deckShoutouts = (platform, week) => {
    const q = new URLSearchParams({ platform });
    if (week) q.set('week', week);
    return getJSON('/api/deck/shoutouts?' + q.toString());
  };
  // Poll a deck-generation job -> { state:'running'|'done'|'failed', result?, error?, ... }.
  // Rejects with a 404 message when the job is unknown (expired / a server restart mid-build).
  // ONE registry serves both deck types, so this polls full-deck jobs too.
  T.deckGenStatus = (jobId) =>
    getJSON('/api/deck/generate/status?job_id=' + encodeURIComponent(jobId));

  // ---- The FACEBOOK deck — the owner's own 16-slide template, its OWN module + route
  //      (docs/fb-deck-template-rebuild-2026-08-03). GET = the deck as data. POST takes
  //      ONLY the week: no followers, no shoutouts — the template's owner-filled boxes are
  //      not in its token contract and render EMPTY for her to fill. Same async job_id +
  //      deckGenStatus poll contract (one deckjob registry serves all three deck types). ----
  T.deckFb = (week) => {
    const q = new URLSearchParams();
    if (week) q.set('week', week);
    const qs = q.toString();
    return getJSON('/api/deck/facebook' + (qs ? `?${qs}` : ''));
  };
  T.deckFbGenerate = (week) => {
    const q = new URLSearchParams();
    if (week) q.set('week', week);
    const qs = q.toString();
    return postJSON('/api/deck/facebook/generate' + (qs ? `?${qs}` : ''), {});
  };

  // ---- The FULL deck (LinkedIn + Threads + X) — a second deck TYPE, not another platform.
  //      No platform param: it covers three platforms by construction and states its own
  //      coverage. Different template + token contract from the per-platform deck. ----
  T.deckFull = (week) => {
    const q = new URLSearchParams();
    if (week) q.set('week', week);
    const qs = q.toString();
    return getJSON('/api/deck/full' + (qs ? `?${qs}` : ''));
  };
  // Kick off the real full-deck build — ASYNC, same job_id + poll contract as deckGenerate
  // (poll deckGenStatus). `label` prefixes the generated deck's own title.
  T.deckFullGenerate = (week, label) => {
    const q = new URLSearchParams();
    if (week) q.set('week', week);
    if (label) q.set('label', label);
    const qs = q.toString();
    return postJSON('/api/deck/full/generate' + (qs ? `?${qs}` : ''), {});
  };

  // ---------------- selectors (mock-compatible, over server-filtered data) ----------------
  T.handleById = (id) => T.HANDLES.find((h) => h.id === id) || (() => {
    // ids are `<platform>:<handle>`; a miss still has to render a readable name.
    const i = String(id || '').indexOf(':');
    const plat = i > 0 ? String(id).slice(0, i) : null;
    const handle = i > 0 ? String(id).slice(i + 1) : String(id || '');
    return { id, handle, platform: plat, platformName: plat, tier: 'alt', followers: null };
  })();
  T.editorById = (id) => T.EDITORS.find((e) => e.id === id);
  // ONE ranking number for every format — `views` is A.I.R.'s unified reach
  // metric and already carries impressions wherever impressions is what the
  // platform reports. Ranking video by views and everything else by impressions
  // merged two incomparable orderings into one list.
  T.rankMetric = (p) => p.views || 0;

  // POSTS already reflect the server-side platform/date/replies filter. Here we apply
  // ONLY the toggles the API has no param for: tier (main/alt) and format (video/non),
  // plus a defensive reply guard.
  T.filterPosts = (posts, f) =>
    (posts || []).filter((p) => {
      if (f.tier && f.tier !== 'all' && p.tier !== f.tier) return false;
      if (f.format === 'video' && !p.isVideo) return false;
      if (f.format === 'nonvideo' && p.isVideo) return false;
      if (!f.includeReplies && p.noise) return false;
      return true;
    });

  T.sumMetrics = (posts) =>
    (posts || []).reduce(
      (a, p) => ({
        posts: a.posts + 1,
        views: a.views + (p.views || 0),
        impressions: a.impressions + (p.impressions || 0),
        reach: a.reach + (p.reach || 0),
        engagement: a.engagement + (p.engagement || 0),
      }),
      { posts: 0, views: 0, impressions: 0, reach: 0, engagement: 0 },
    );

  // Per-editor stats come PRE-AGGREGATED from /api/editors (date-range reactive). The
  // mock computed these from a local post array + an editorId on each post; the API
  // exposes no per-post editor link on list rows, so `posts`/`linkedPosts` are empty
  // (the profile screen degrades to aggregates + linked-post-id chips).
  T.editorStats = (editorId) => {
    const e = T.editorById(editorId);
    const s = e ? e._stats : null;
    return {
      contentCount: s ? s.contentCount : 0,
      completedCount: s ? s.completedCount : 0,
      completedLinked: s ? s.completedLinked : 0,
      unstatusedCount: s ? s.unstatusedCount : 0,
      linkedCount: s ? s.linkedCount : 0,
      fallbackItems: s ? s.fallbackItems : 0,
      coverage: s ? s.coverage : 0,
      views: s ? s.views : 0,
      impressions: s ? s.impressions : 0,
      reach: s ? s.reach : 0,
      engagement: s ? s.engagement : 0,
      linkedPostIds: s ? s.linkedPostIds : [],
      posts: [],        // per-post breakdown not available from the API
      linkedPosts: [],
    };
  };
  T.editorTotalCount = (editorId) => {
    const e = T.editorById(editorId);
    return e ? e._stats.contentCount : 0;
  };

  window.TRACKER = T;
})();
