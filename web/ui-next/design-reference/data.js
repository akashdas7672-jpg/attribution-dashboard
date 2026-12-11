/* ============================================================
   Editor Impact Tracker — mock data layer
   Deterministic (seeded) so numbers are stable across reloads.
   Exposes window.TRACKER with raw entities + pure selectors.
   ============================================================ */
(function () {
  // --- seeded PRNG (mulberry32) ---
  function mulberry32(a) {
    return function () {
      a |= 0; a = (a + 0x6D2B79F5) | 0;
      let t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }
  const rng = mulberry32(20260605);
  const rand = (min, max) => min + rng() * (max - min);
  const randInt = (min, max) => Math.floor(rand(min, max + 1));
  const pick = (arr) => arr[Math.floor(rng() * arr.length)];
  const chance = (p) => rng() < p;

  const NOW = new Date("2026-06-05T16:00:00Z").getTime();
  const DAY = 86400000;

  // ---------------- Platforms ----------------
  const PLATFORMS = {
    instagram: { id: "instagram", name: "Instagram", color: "#E1306C" },
    tiktok: { id: "tiktok", name: "TikTok", color: "#10100F" },
    youtube: { id: "youtube", name: "YouTube", color: "#FF0000" },
    twitter: { id: "twitter", name: "X", color: "#10100F" },
    threads: { id: "threads", name: "Threads", color: "#10100F" },
    linkedin: { id: "linkedin", name: "LinkedIn", color: "#0A66C2" },
    facebook: { id: "facebook", name: "Facebook", color: "#1877F2" },
  };

  // ---------------- Formats ----------------
  // isVideo decides ranking metric (video → views, else → impressions)
  const FORMATS = {
    REEL: { id: "REEL", label: "Reel", isVideo: true },
    TIKTOK_VIDEO: { id: "TIKTOK_VIDEO", label: "TikTok", isVideo: true },
    YT_VIDEO: { id: "YT_VIDEO", label: "Video", isVideo: true },
    YT_SHORT: { id: "YT_SHORT", label: "Short", isVideo: true },
    FB_VIDEO: { id: "FB_VIDEO", label: "Video", isVideo: true },
    LI_VIDEO: { id: "LI_VIDEO", label: "Video", isVideo: true },
    CAROUSEL: { id: "CAROUSEL", label: "Carousel", isVideo: false },
    PHOTO: { id: "PHOTO", label: "Photo", isVideo: false },
    THREAD: { id: "THREAD", label: "Thread", isVideo: false },
    TEXT: { id: "TEXT", label: "Text", isVideo: false },
    TWEET: { id: "TWEET", label: "Tweet", isVideo: false },
    TWITTER_REPLY: { id: "TWITTER_REPLY", label: "Reply", isVideo: false, noise: true },
    RETWEET_COMMENT: { id: "RETWEET_COMMENT", label: "Quote RT", isVideo: false, noise: true },
    LI_POST: { id: "LI_POST", label: "Post", isVideo: false },
  };

  // platform → allowed formats with weights
  const PLATFORM_FORMATS = {
    instagram: [["REEL", 5], ["CAROUSEL", 3], ["PHOTO", 1]],
    tiktok: [["TIKTOK_VIDEO", 1]],
    youtube: [["YT_SHORT", 3], ["YT_VIDEO", 2]],
    twitter: [["TWEET", 5], ["TWITTER_REPLY", 2], ["RETWEET_COMMENT", 1]],
    threads: [["TEXT", 4], ["THREAD", 2]],
    linkedin: [["LI_POST", 3], ["LI_VIDEO", 1]],
    facebook: [["TEXT", 2], ["FB_VIDEO", 2]],
  };
  function weightedFormat(platform) {
    const opts = PLATFORM_FORMATS[platform];
    const total = opts.reduce((s, o) => s + o[1], 0);
    let r = rng() * total;
    for (const [f, w] of opts) { if ((r -= w) <= 0) return f; }
    return opts[0][0];
  }

  // ---------------- Handles ----------------
  // main = Founder's owned handles (ClickUp pipeline); alt = clipping network (Kliper)
  const HANDLES = [
    { id: "ig_main", handle: "founderhq", platform: "instagram", tier: "main", followers: 11200000 },
    { id: "tt_main", handle: "founderhq", platform: "tiktok", tier: "main", followers: 16400000 },
    { id: "yt_main", handle: "FounderHQ", platform: "youtube", tier: "main", followers: 4380000 },
    { id: "tw_main", handle: "founderhq", platform: "twitter", tier: "main", followers: 3120000 },
    { id: "th_main", handle: "founderhq", platform: "threads", tier: "main", followers: 1840000 },
    { id: "li_main", handle: "Founder Prime", platform: "linkedin", tier: "main", followers: 6900000 },
    { id: "fb_main", handle: "Founder Prime", platform: "facebook", tier: "main", followers: 4500000 },
    // alt / clipping network
    { id: "ig_clips", handle: "founderhqclips", platform: "instagram", tier: "alt", followers: 420000 },
    { id: "tt_motiv", handle: "founderhq.motivation", platform: "tiktok", tier: "alt", followers: 880000 },
    { id: "tt_shorts", handle: "dailyfounderhq", platform: "tiktok", tier: "alt", followers: 310000 },
    { id: "yt_daily", handle: "DailyVlog Clips", platform: "youtube", tier: "alt", followers: 196000 },
    { id: "ig_team", handle: "teamfounderhq", platform: "instagram", tier: "alt", followers: 540000 },
    { id: "th_quotes", handle: "founderhq.quotes", platform: "threads", tier: "alt", followers: 132000 },
    { id: "tw_clips", handle: "fv.clips", platform: "twitter", tier: "alt", followers: 88000 },
  ];

  // ---------------- Editors ----------------
  // discovered from data; one human = one person (normalized).
  const EDITORS = [
    { id: "e1", name: "Marcus Reyes", email: "marcus.reyes@agency.com" },
    { id: "e2", name: "Priya Nair", email: "priya.nair@agency.com" },
    { id: "e3", name: "DeShawn Carter", email: "deshawn.carter@agency.com" },
    { id: "e4", name: "Sofia Romano", email: "sofia.romano@agency.com" },
    { id: "e5", name: "Tyler Brooks", email: "tyler.brooks@agency.com" },
    { id: "e6", name: "Aisha Khan", email: "aisha.khan@agency.com" },
    { id: "e7", name: "Jordan Lee", email: "jordan.lee@agency.com" },
    { id: "e8", name: "Bianca Flores", email: "bianca.flores@agency.com" },
    { id: "e9", name: "Noah Schmidt", email: "noah.schmidt@agency.com" },
    { id: "e10", name: "Kenji Watanabe", email: "kenji.watanabe@agency.com" },
    { id: "e11", name: "Grace Okafor", email: "grace.okafor@agency.com" },
    { id: "e12", name: "Liam O'Connor", email: "liam.oconnor@agency.com" },
  ];
  // some editors are diligent (high link coverage), some not, some occasional
  const EDITOR_PROFILE = {
    e1: { weight: 14, link: 0.72 }, e2: { weight: 12, link: 0.55 },
    e3: { weight: 11, link: 0.30 }, e4: { weight: 10, link: 0.61 },
    e5: { weight: 9, link: 0.18 }, e6: { weight: 8, link: 0.44 },
    e7: { weight: 7, link: 0.0 }, e8: { weight: 6, link: 0.50 },
    e9: { weight: 5, link: 0.25 }, e10: { weight: 4, link: 0.33 },
    e11: { weight: 3, link: 0.66 }, e12: { weight: 2, link: 0.10 },
  };
  function weightedEditor() {
    const total = EDITORS.reduce((s, e) => s + EDITOR_PROFILE[e.id].weight, 0);
    let r = rng() * total;
    for (const e of EDITORS) { if ((r -= EDITOR_PROFILE[e.id].weight) <= 0) return e.id; }
    return EDITORS[0].id;
  }

  // ---------------- Title fragments ----------------
  const HOOKS = [
    "Stop caring what they think", "The $1.80 strategy, explained", "Patience is the real flex",
    "Why I'd start on TikTok in 2026", "Day in the life at Conference prep", "Document, don't create",
    "The kindest thing is honesty", "Your 20s are for losing", "Attention is the asset",
    "Stop romanticizing the grind", "One reel a day for a year", "Self-awareness > everything",
    "How to find your lane", "Gratitude is a superpower", "The clouds and the dirt",
    "Quit asking for permission", "Speed beats perfection", "Empathy scales",
    "Build the brand before you need it", "Underrate the hustle, overrate the joy",
    "Nobody is coming to save you", "Make the content nobody else will", "Why I love trading cards",
    "The 51/49 rule for relationships", "Hard work without judgment", "Your network is the net worth",
    "Stop checking the scoreboard", "Pick yourself", "Lose the ego, keep the ambition",
    "Garage sale to global brand", "The day I almost quit", "Reels vs Shorts in 2026",
    "What I learned losing $200k", "Tactical patience explained", "Optimism is a strategy",
    "Why founders should post daily", "The micro-content model", "Andy Warhol of our time",
    "Stop waiting to feel ready", "Eat the long-term marshmallow",
  ];

  // ---------------- Generate content ----------------
  const POSTS = [];
  let pid = 1;
  const handleWeight = (h) => (h.tier === "main" ? 4 : 1.6);
  function weightedHandle() {
    const total = HANDLES.reduce((s, h) => s + handleWeight(h), 0);
    let r = rng() * total;
    for (const h of HANDLES) { if ((r -= handleWeight(h)) <= 0) return h; }
    return HANDLES[0];
  }

  const TOTAL_POSTS = 197;
  for (let i = 0; i < TOTAL_POSTS; i++) {
    const handle = weightedHandle();
    const platform = handle.platform;
    const fmtId = weightedFormat(platform);
    const fmt = FORMATS[fmtId];

    // publish date: spread across last 74 days; alt pipeline skews more recent
    const ageDays = handle.tier === "alt" ? rand(0, 40) : rand(0, 74);
    const publishedAt = NOW - ageDays * DAY - rand(0, DAY);

    // base scale by follower count + virality
    const base = Math.sqrt(handle.followers) * rand(0.5, 9);
    const viral = chance(0.08) ? rand(4, 16) : 1;
    let views = 0, impressions = 0, reach = 0, engagement = 0;

    if (fmt.isVideo) {
      views = Math.round(base * rand(8, 40) * viral);
      impressions = Math.round(views * rand(1.05, 1.5));
      reach = Math.round(impressions * rand(0.55, 0.9));
      engagement = Math.round(views * rand(0.01, 0.07));
    } else {
      views = 0; // non-video: views render as "—"
      impressions = Math.round(base * rand(6, 28) * viral);
      reach = Math.round(impressions * rand(0.5, 0.85));
      engagement = Math.round(impressions * rand(0.008, 0.05));
      if (fmt.noise) { impressions = Math.round(impressions * 0.25); engagement = Math.round(engagement * 0.4); }
    }

    // attribution: ~42% of posts have an editor (main pipeline more than alt noise)
    let editorId = null, linked = false, hasDrive = false, hasLiveLink = false;
    const attributable = !fmt.noise && chance(handle.tier === "main" ? 0.52 : 0.34);
    if (attributable) {
      editorId = weightedEditor();
      hasLiveLink = chance(EDITOR_PROFILE[editorId].link);
      linked = hasLiveLink; // metrics "linked" only when a Live Link joins content→metrics
      hasDrive = chance(0.7);
    }

    POSTS.push({
      id: "p" + pid++,
      title: pick(HOOKS),
      handleId: handle.id,
      platform,
      format: fmtId,
      isVideo: fmt.isVideo,
      noise: !!fmt.noise,
      views, impressions, reach, engagement,
      publishedAt,
      editorId,
      linked,           // metrics joined via Live Link
      hasLiveLink,
      hasDrive,
      permalink: "https://" + platform + ".com/" + handle.handle + "/p/" + (1000000 + pid),
      driveUrl: hasDrive ? "https://drive.google.com/file/d/" + (100000 + pid) + "/view" : null,
      clickupUrl: editorId ? "https://app.clickup.com/t/" + (8600000 + pid) : null,
    });
  }

  // ---------------- Selectors (pure, filter-aware) ----------------
  const handleById = (id) => HANDLES.find((h) => h.id === id);
  const editorById = (id) => EDITORS.find((e) => e.id === id);

  function rankMetric(p) { return p.isVideo ? p.views : p.impressions; }

  function filterPosts(posts, f) {
    return posts.filter((p) => {
      if (f.from && p.publishedAt < f.from) return false;
      if (f.to && p.publishedAt > f.to) return false;
      if (f.platform && f.platform !== "all" && p.platform !== f.platform) return false;
      if (f.format === "video" && !p.isVideo) return false;
      if (f.format === "nonvideo" && p.isVideo) return false;
      if (f.tier && f.tier !== "all" && handleById(p.handleId).tier !== f.tier) return false;
      if (!f.includeReplies && p.noise) return false;
      return true;
    });
  }

  function sumMetrics(posts) {
    return posts.reduce((a, p) => ({
      posts: a.posts + 1,
      views: a.views + p.views,
      impressions: a.impressions + p.impressions,
      reach: a.reach + p.reach,
      engagement: a.engagement + p.engagement,
    }), { posts: 0, views: 0, impressions: 0, reach: 0, engagement: 0 });
  }

  // per-editor aggregate over a filtered post set
  function editorStats(editorId, filteredPosts) {
    const mine = filteredPosts.filter((p) => p.editorId === editorId);
    const linked = mine.filter((p) => p.linked);
    const s = sumMetrics(linked); // metrics across LINKED content only
    return {
      contentCount: mine.length,
      linkedCount: linked.length,
      coverage: mine.length ? linked.length / mine.length : 0,
      views: s.views, impressions: s.impressions, reach: s.reach, engagement: s.engagement,
      posts: mine,
      linkedPosts: linked,
    };
  }

  // all-time content count for an editor (always-valid, not filtered)
  function editorTotalCount(editorId) {
    return POSTS.filter((p) => p.editorId === editorId).length;
  }

  window.TRACKER = {
    NOW, DAY,
    PLATFORMS, FORMATS, HANDLES, EDITORS, POSTS,
    handleById, editorById, rankMetric,
    filterPosts, sumMetrics, editorStats, editorTotalCount,
  };
})();
