/* ============================================================
   screens-deck.jsx — Weekly Platform Call Decks (slice 1: data preview)

   Picks a platform (IG/FB/YouTube/LinkedIn) + a week (Sun–Sat, the team convention), then "Generate Deck"
   calls GET /api/deck and renders the assembled 8-slide manifest ON-SCREEN as a
   preview — NOT a Google Slides deck yet (that's slice 2, after the OAuth scopes
   land). The point of this slice is to verify the numbers are right before they're
   ever wired into a real deck. Week + platform live in the URL hash (shareable).
   Reuses the existing platform-pill + week-nav mechanism.
   ============================================================ */
const { useState, useEffect, useRef } = React;

/* Truncated, never rounded up — matches the generated deck (deck_generate.fmt_k) and the
   platform surfaces the team checks against (IG shows 11,765,497 as "11.7M"). */
const dFmtK = (n) => (n == null ? "—" : n >= 1e6 ? (Math.floor(n / 1e5) / 10).toFixed(1) + "M"
  : n >= 1e3 ? Math.floor(n / 1e3) + "K" : String(n));
const dFmtFull = (n) => (n == null ? "—" : Number(n).toLocaleString());
const dFmtDay = (iso) => (iso ? new Date(iso + "T12:00:00").toLocaleDateString("en-US", { month: "short", day: "numeric" }) : "—");
const DECK_PLAT_LABEL = { instagram: "Instagram", facebook: "Facebook", youtube: "YouTube", linkedin: "LinkedIn" };
const METRIC_LABEL = { views: "Views", impressions: "Impressions", reach: "Reach", interactions: "Interactions" };

/* a signed +/- delta with a tone, omitting a useless 0/—. */
function DeltaPill({ delta, pct }) {
  if (delta == null) return null;
  const up = delta > 0, flat = delta === 0;
  const tone = flat ? "var(--ink-3)" : up ? "#1a7f37" : "#b3261e";
  const sign = up ? "+" : "";
  return <span style={{ color: tone, fontWeight: 700, fontSize: 12 }}>
    {sign}{dFmtFull(delta)}{pct != null ? ` (${sign}${pct}%)` : ""}
  </span>;
}

/* one performer row — value, the cleaned caption, and the SHOUTOUT (credited editor). */
function DeckPerformer({ x }) {
  const eff = x.views_are_impressions && x.metric === "views";
  return (
    <div style={{ padding: "9px 0", borderBottom: "1px solid var(--line)" }}>
      <div style={{ display: "flex", justifyContent: "space-between", gap: 10, alignItems: "center" }}>
        <span style={{ fontWeight: 800, fontVariantNumeric: "tabular-nums" }}>{dFmtK(x.value)}</span>
        <span style={{ fontSize: 10.5, textTransform: "uppercase", letterSpacing: ".06em", color: "var(--ink-3)" }}>
          {x.metric}{eff ? " · eff." : ""}
        </span>
      </div>
      <div style={{ fontSize: 12.5, color: "var(--ink-2)", margin: "3px 0 5px", lineHeight: 1.35 }}>
        {x.display_title || <span style={{ color: "var(--ink-3)" }}>(no caption)</span>}
      </div>
      {/* Classification receipt — the day-bucket math (ET) that filed this reel as curated/
          trial/normal; rides the payload from the SAME buckets the Trial slide reads, so the
          preview lets the team spot-check the reasoning before generating. */}
      {x.receipt && <div style={{ fontSize: 11, color: "var(--ink-3)", marginBottom: 5 }}
        title="Why this reel classified the way it did (classification receipt, ET day buckets)">
        {x.receipt}</div>}
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
        {x.editor
          ? <span style={{ fontSize: 12, fontWeight: 600, color: "var(--cobalt)" }} title="Credited editor (post_key bridge)">✎ {x.editor.display_name}</span>
          : <span style={{ fontSize: 11.5, color: "var(--ink-3)" }}>no editor linked</span>}
        {x.permalink && <a className="sub-link" href={x.permalink} target="_blank" rel="noopener noreferrer">View ↗</a>}
      </div>
    </div>
  );
}

function PerformerColumn({ title, group }) {
  if (!group) return null;
  return (
    <div className="card" style={{ padding: "14px 16px", flex: 1, minWidth: 250 }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", marginBottom: 4 }}>
        <div style={{ fontWeight: 800 }}>{title}</div>
        <div style={{ fontSize: 11.5, color: "var(--ink-3)" }}>{group.n} with metrics</div>
      </div>
      {group.top.length === 0 && <div style={{ fontSize: 12.5, color: "var(--ink-3)", padding: "8px 0" }}>No posts this week.</div>}
      {group.top.map((x) => <DeckPerformer key={"t" + x.post_id} x={x} />)}
      {group.bottom.length > 0 && <>
        <div style={{ fontSize: 10.5, textTransform: "uppercase", letterSpacing: ".07em", color: "var(--ink-3)", margin: "12px 0 2px" }}>Weakest this week</div>
        {group.bottom.map((x) => <DeckPerformer key={"b" + x.post_id} x={x} />)}
      </>}
    </div>
  );
}

/* Facebook panel — the FB module's own payload, VERBATIM. The generated deck is a copy of
   the owner's 16-slide template: most of its slides are her screenshot pastes and her own
   words, so there is nothing to preview for them and NO generic slide label applies (a
   wrong preview above a correct deck is worse than no preview). What CAN be shown honestly
   is exactly what the generator computes: the cohort, the four token values as they will
   land, and the crossing measurements behind the Top Posts slides. */
function FbDeckPanel({ d }) {
  const t = d.tokens || {};
  const cross = (d.crossings && d.crossings.cards) || [];
  const blind = (d.crossings && d.crossings.blind) || 0;
  return (
    <div>
      <div className="sub-banner" style={{ marginTop: 14 }}>
        <b>Facebook generates the owner's own deck</b> — a copy of her 16-slide weekly
        template. The generator fills the four values below; her boxes (Meta panels, post
        screenshots, S/O lines, notes) ship empty and laid out for her to fill. An absent
        value renders as an empty box — never a zero.
      </div>
      <div className="card" style={{ padding: "16px 18px", marginTop: 12 }}>
        <div className="metric-label">Cohort — posts published {dFmtDay(d.week_start)} – {dFmtDay(d.week_end)} (ET) · {d.week}</div>
        <div style={{ display: "flex", gap: 24, flexWrap: "wrap", marginTop: 8 }}>
          <Stat label="Total posts" value={d.counts.total} />
          <Stat label="Reels" value={d.counts.REELS} />
          <Stat label="BSU (photo)" value={d.counts.BSU} />
          <Stat label="Text-shaped" value={d.counts.TEXT} />
        </div>
        <div className="metric-sub" style={{ marginTop: 8 }}>stats as of {d.asof} · lifetime-to-date</div>
      </div>
      <div className="card" style={{ padding: "16px 18px", marginTop: 12 }}>
        <div className="metric-label">What lands on the slides — verbatim token values</div>
        {[["Cover week", "fb_week_range"], ["Formats slide", "fb_vs_week"],
          ["Top post A date", "fb_post_a_line"], ["Top post B date", "fb_post_b_line"]].map(([label, k]) => (
          <div key={k} style={{ display: "flex", gap: 12, padding: "6px 0", borderBottom: "1px solid var(--line)", fontSize: 13, alignItems: "baseline" }}>
            <span style={{ color: "var(--ink-3)", minWidth: 130 }}>{label}</span>
            {t[k] != null
              ? <span style={{ fontWeight: 600 }}>{t[k]}</span>
              : <span style={{ color: "var(--ink-3)" }}>absent — renders as an empty box</span>}
          </div>
        ))}
      </div>
      {cross.length > 0 && (
        <div className="card" style={{ padding: "16px 18px", marginTop: 12 }}>
          <div className="metric-label">
            North-Star crossings measured this week ({cross.length}) — assembly data; not
            printed on the deck (the owner's Top Posts often feature these)
          </div>
          <ul style={{ margin: "8px 0 0 18px", padding: 0, fontSize: 12.5, lineHeight: 1.55 }}>
            {cross.map((c, i) => <li key={i}>{c.line}</li>)}
          </ul>
          {blind > 0 && <div className="metric-sub" style={{ marginTop: 6 }}>
            {blind} older post{blind === 1 ? "" : "s"} had no pre-week baseline and could not be scored.
          </div>}
        </div>
      )}
    </div>
  );
}

function DeckScreen() {
  const T = window.TRACKER;
  const { route, navigate } = window.useApp();
  const [data, setData] = useState(null);
  // The FULL deck (LinkedIn + Threads + X) is a second deck TYPE, not another platform:
  // its own template, its own 361-token contract, three platforms at once. Its payload is
  // therefore its own state, never folded into `data` (which is platform-shaped).
  const [fullData, setFullData] = useState(null);
  // The FB deck's own payload (build_fb_week as data) — loaded alongside `data` on the
  // facebook pill: `data` still supplies the pills + weeks nav, fbData feeds the FB panel
  // and gates its Generate. Its preview is its own shape, never folded into `data`.
  const [fbData, setFbData] = useState(null);
  const [err, setErr] = useState(null);
  const [followers, setFollowers] = useState("");
  const [gen, setGen] = useState(null);      // { url, week, ... } once a deck is created
  const [genBusy, setGenBusy] = useState(false);
  const [genErr, setGenErr] = useState(null);
  const [genWarn, setGenWarn] = useState(null);     // amber, NOT a failure (e.g. client poll gave up)
  const [genElapsed, setGenElapsed] = useState(0);  // seconds, from the job poll (reassurance)
  // Shoutout lines (slides 3+5): null until prefilled for this platform+week; then
  // { static_top1, static_top2, video_top1, video_top2 } — always the user's text, verbatim.
  const [shoutouts, setShoutouts] = useState(null);
  const pollRef = useRef(null);
  const runRef = useRef(0);   // a monotonic token: only the LATEST generate run may touch state

  const stopPoll = () => { if (pollRef.current) { clearInterval(pollRef.current); pollRef.current = null; } };

  // Per-platform only (All-Platforms dropped). Default to Instagram; pills never deselect to null.
  const platform = route.deckPlatform || "instagram";
  const week = route.week || null;
  const isFull = route.deckType === "full";
  // Facebook generates the OWNER'S OWN deck — a copy of her 16-slide template, built by its
  // own module at /api/deck/facebook (docs/fb-deck-template-rebuild-2026-08-03) — NOT the
  // generic builder. Every other platform stays on the generic path, byte-unchanged.
  const isFb = !isFull && platform === "facebook";

  // The preview auto-loads on deck-type/platform/week change (verify-the-data step). The full
  // deck has no platform parameter — it covers three by construction and states its own coverage.
  const loadPreview = () => {
    setErr(null);
    if (isFull) {
      T.deckFull(week).then(setFullData).catch((e) => setErr(e.message));
      return;
    }
    // Facebook: ALSO load the FB module's own payload. The generic GET still runs — it
    // supplies the platform pills and the weeks nav — but its preview blocks are
    // suppressed below; the FB panel renders fbData verbatim instead.
    if (isFb) {
      T.deckFb(week).then(setFbData).catch((e) => setErr(e.message));
    }
    T.deck(platform, week, followers.trim() || null)
      .then(setData).catch((e) => setErr(e.message));
  };
  // Reset (and INVALIDATE any in-flight build poll) when the deck type/platform/week changes.
  // Bumping runRef makes any still-pending status promise from the prior context a no-op (it
  // can't setState) — including a build of the OTHER deck type, whose result must never land
  // on this one's screen.
  useEffect(() => { runRef.current++; stopPoll(); setData(null); setFullData(null); setFbData(null); setGen(null); setGenErr(null); setGenWarn(null); setGenBusy(false); setShoutouts(null); loadPreview(); }, [isFull, platform, week]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => () => { runRef.current++; stopPoll(); }, []);  // on unmount: invalidate + stop

  // Prefill the Shoutouts fields once the preview payload lands: the PERSISTED per-week text
  // wins (so regenerating keeps what was written); a slot with no saved text prefills with the
  // auto editor credit ("Shoutout <name> 🫶") — or "" where no editor bridged. Gated on runRef
  // so a stale response from a superseded platform/week can never fill the wrong fields.
  useEffect(() => {
    // Facebook: no prefill and no fields — the FB route accepts no shoutout params, and a
    // control that accepts text it silently discards would be a lie (the FB template's
    // owner boxes render EMPTY for her to fill; docs/fb-deck-ui-routing-2026-08-03).
    if (!data || shoutouts !== null || isFb) return;
    const myRun = runRef.current;
    const autoLine = (kind, idx) => {
      const ed = data.performers && data.performers[kind] && data.performers[kind].top[idx]
        && data.performers[kind].top[idx].editor;
      // FIRST NAME, the team's own shoutout voice ("corey", "Bram") — and the length
      // the template's Shoutout boxes fit. Matches the generated deck's auto credit.
      const first = ed && ed.display_name ? ed.display_name.trim().split(/\s+/)[0] : "";
      return first ? `Shoutout ${first} \u{1FAF6}` : "";
    };
    T.deckShoutouts(platform, data.week)
      .then((r) => (r && r.shoutouts) || {})
      .catch(() => ({}))   // degrade: prefill from the auto credits alone
      .then((saved) => {
        if (runRef.current !== myRun) return;
        setShoutouts({
          static_top1: saved.static_top1 != null ? saved.static_top1 : autoLine("static", 0),
          static_top2: saved.static_top2 != null ? saved.static_top2 : autoLine("static", 1),
          video_top1: saved.video_top1 != null ? saved.video_top1 : autoLine("video", 0),
          video_top2: saved.video_top2 != null ? saved.video_top2 : autoLine("video", 1),
        });
      });
  }, [data]); // eslint-disable-line react-hooks/exhaustive-deps

  // The button GENERATES the real Slides deck. The build is async on the server (it exceeds
  // Cloudflare's edge timeout): POST returns a job_id, then we poll until done|failed. Every state
  // write is gated on `runRef === myRun` so a stale promise from a superseded run (rapid re-click,
  // platform/week change, unmount) can never overwrite the active build's state or leak an interval.
  // ONE build driver for BOTH deck types. The server keeps a single deckjob registry and a
  // single status endpoint, so the poll contract is identical — which means the staleness
  // guards, the 6-minute safety stop and the busy/error states live in one place and cannot
  // drift apart between the two decks. `post()` is the only difference.
  const runBuild = (post) => {
    const myRun = ++runRef.current;
    stopPoll();
    setGenErr(null); setGenWarn(null); setGenBusy(true); setGen(null); setGenElapsed(0);
    const live = () => runRef.current === myRun;
    post()
      .then((job) => {
        if (!live()) return;   // superseded before the POST resolved -> do nothing (no interval)
        // A configured async server returns a job_id; tolerate a legacy synchronous {url} too.
        if (job && job.url) { setGen(job); setGenBusy(false); return; }
        if (!job || !job.job_id) throw new Error("the server did not start a build job");
        const startedAt = Date.now();
        const tick = () => {
          if (!live()) { stopPoll(); return; }            // superseded -> stop my own interval
          if (Date.now() - startedAt > 6 * 60 * 1000) {   // safety stop — never poll forever
            stopPoll();
            setGenWarn("Still building after 6 minutes — the server may still finish it. Check "
              + "Google Slides directly, or generate again to re-check.");
            setGenBusy(false);
            return;
          }
          T.deckGenStatus(job.job_id)
            .then((st) => {
              if (!live()) return;   // superseded between the request and its response
              if (st.elapsed_s != null) setGenElapsed(st.elapsed_s);
              if (st.state === "done") { stopPoll(); setGen(st.result || st); setGenBusy(false); }
              else if (st.state === "failed") { stopPoll(); setGenErr(st.error || "deck build failed"); setGenBusy(false); }
              // else still running -> keep polling
            })
            .catch((e) => { if (!live()) return; stopPoll(); setGenErr(e.message || String(e)); setGenBusy(false); });
        };
        pollRef.current = setInterval(tick, 2500);
        tick();   // poll immediately so a fast build resolves without the first 2.5s wait
      })
      .catch((e) => { if (!live()) return; setGenErr(e.message || String(e)); setGenBusy(false); });
  };

  const generateDeck = () => {
    // Facebook -> the FB module's own route. It takes ONLY the week (no followers, no
    // shoutouts — not in its token contract); same job_id + poll contract, so runBuild
    // and the success/error surfaces below are shared unchanged.
    if (isFb) {
      runBuild(() => T.deckFbGenerate((fbData && fbData.week) || week));
      return;
    }
    // Send the Shoutouts fields verbatim (including "" = clear that line). Until the prefill
    // has loaded, send nothing — the server then uses persisted text, else the auto credits.
    const extra = shoutouts ? {
      shoutout_static1: shoutouts.static_top1, shoutout_static2: shoutouts.static_top2,
      shoutout_video1: shoutouts.video_top1, shoutout_video2: shoutouts.video_top2,
    } : null;
    runBuild(() => T.deckGenerate(platform, week, followers.trim() || null, extra));
  };

  // The full deck takes no platform, no followers and no shoutouts — none are in its token
  // contract. Just the week.
  const generateFullDeck = () => runBuild(() => T.deckFullGenerate(week, null));

  // Per-slide injectors degrade independently on the server; surface any that failed so a deck with
  // missing dynamic content is never shown as an unqualified success (honesty).
  const SLIDE_LABELS = { images: "performer panels", trends: "10-week average",
                         summary: "weekly summary", trials: "trial reels",
                         text_overrides: "headline & shoutout text" };
  const genSlideErrors = gen
    ? Object.keys(SLIDE_LABELS).filter((k) => gen[k] && gen[k].error).map((k) => SLIDE_LABELS[k])
    : [];

  const goPlat = (p) => navigate({ ...route, screen: "deck", deckPlatform: p }, { keepScroll: true });
  const goWeek = (w) => navigate({ ...route, screen: "deck", week: w }, { keepScroll: true });
  // Switching deck type CLEARS the week: the two decks offer their own selectable-week lists
  // (each resolved by its own assembler), so carrying a week across could land on one the
  // other doesn't offer. Each type then opens on its own latest complete week.
  const goType = (t) => navigate({ ...route, screen: "deck", deckType: t, week: null }, { keepScroll: true });

  // The week nav reads whichever deck type is showing — both payloads carry `week` + `weeks`.
  const nav = isFull ? fullData : data;
  const weeks = (nav && nav.weeks) || [];
  const wkIdx = nav ? weeks.indexOf(nav.week) : -1;
  const platforms = (data && data.platforms) || [];

  return (
    <div className="page">
      <div className="page-head">
        <div className="eyebrow">Reporting · the weekly platform call, assembled from Pulse</div>
        <h1 className="page-title">Weekly Platform Call Decks</h1>
        <p className="page-sub">
          {isFull ? <>
            One deck covering LinkedIn, Threads and X together — a different template and a
            different set of slides from the per-platform decks. “Generate Full Deck” builds
            the real Google Slides deck, then reads every one of its token boxes back off the
            slides and fails the build if any of them didn’t land.
          </> : <>
            Pick a platform and a week: the assembled numbers render below as a preview, and
            “Generate Deck” builds the real Google Slides deck from exactly those numbers —
            after a sentinel self-check recounts the key figures against independent SQL and
            refuses to generate on any mismatch.
          </>}
        </p>
      </div>

      {/* Deck TYPE — not a platform filter. The two decks use different templates and
          different token contracts, so they are separate choices rather than one more pill. */}
      <div className="ws-chips" role="tablist" aria-label="Deck type" style={{ marginBottom: 10 }}>
        <button role="tab" aria-selected={!isFull} className={"ws-chip" + (!isFull ? " active" : "")}
          onClick={() => goType(null)}>Per-platform deck</button>
        <button role="tab" aria-selected={isFull} className={"ws-chip" + (isFull ? " active" : "")}
          onClick={() => goType("full")}>Full deck — LinkedIn + Threads + X</button>
      </div>

      {/* controls — platform pills + week nav + manual followers + generate */}
      <div className="cr-controls" style={{ flexWrap: "wrap", gap: 12 }}>
        {!isFull && (
        <div className="ws-chips" role="tablist" aria-label="Platform filter">
          {platforms.map((p) => (
            <button key={p} role="tab" aria-selected={platform === p}
              className={"ws-chip" + (platform === p ? " active" : "")}
              onClick={() => goPlat(p)}>{DECK_PLAT_LABEL[p] || p}</button>
          ))}
        </div>
        )}
        <div className="cr-week">
          <button disabled={wkIdx < 0 || wkIdx >= weeks.length - 1} onClick={() => goWeek(weeks[wkIdx + 1])} aria-label="Earlier week">‹</button>
          <span className="cr-week-label">{nav ? `${nav.week} · ${dFmtDay(nav.week_start)}–${dFmtDay(nav.week_end)}` : "Loading…"}</span>
          <button disabled={wkIdx <= 0} onClick={() => goWeek(weeks[wkIdx - 1])} aria-label="Later week">›</button>
        </div>
        <div style={{ display: "flex", gap: 8, alignItems: "center", marginLeft: "auto" }}>
          {/* Followers is a slide-1 token of the generic PER-PLATFORM deck only — it is not
              in the full deck's token contract, nor the FB deck's (the owner's template has
              no followers token), so it isn't offered on either. */}
          {!isFull && !isFb && (
            <input type="number" inputMode="numeric" placeholder="Total followers (manual)" value={followers}
              onChange={(e) => setFollowers(e.target.value)}
              style={{ width: 180, padding: "8px 10px", border: "1px solid var(--line)", borderRadius: 8, fontSize: 13 }} />
          )}
          {isFull ? (
            <button className="pill active" onClick={generateFullDeck} disabled={genBusy || !fullData} style={{ cursor: "pointer" }}>
              {genBusy ? `Building deck…${genElapsed ? ` ${Math.round(genElapsed)}s` : ""}` : "Generate Full Deck"}
            </button>
          ) : (
            <button className="pill active" onClick={generateDeck} disabled={genBusy || !data || (isFb && !fbData)} style={{ cursor: "pointer" }}>
              {genBusy ? `Building deck…${genElapsed ? ` ${Math.round(genElapsed)}s` : ""}` : "Generate Deck"}
            </button>
          )}
        </div>
      </div>

      {/* Shoutouts — the user's verbatim lines for slides 3 & 5, persisted per platform+week.
          Prefilled from saved text (regenerating keeps it) or the auto editor credit; never
          AI-generated. Clearing a field blanks that line on the deck. */}
      {data && shoutouts && (
        <div className="card" style={{ padding: "14px 16px", marginTop: 12 }}>
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", flexWrap: "wrap", gap: 8 }}>
            <div className="metric-label">Shoutouts (slides 3 &amp; 5) — lands on the deck exactly as written</div>
            <div style={{ fontSize: 11.5, color: "var(--ink-3)" }}>
              Saved for {data.week} when you generate — regenerating keeps your text. Clear a field to blank that line.
            </div>
          </div>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(230px, 1fr))", gap: 10, marginTop: 10 }}>
            {[["static_top1", "In-feed #1"], ["static_top2", "In-feed #2"],
              ["video_top1", "Reel #1"], ["video_top2", "Reel #2"]].map(([slot, label]) => (
              <label key={slot} style={{ display: "block", fontSize: 11.5, color: "var(--ink-3)" }}>
                {label}
                <input type="text" value={shoutouts[slot]}
                  onChange={(e) => setShoutouts({ ...shoutouts, [slot]: e.target.value })}
                  placeholder="(no shoutout)"
                  style={{ display: "block", width: "100%", marginTop: 4, padding: "8px 10px",
                           border: "1px solid var(--line)", borderRadius: 8, fontSize: 13, boxSizing: "border-box" }} />
              </label>
            ))}
          </div>
        </div>
      )}

      {/* generation result — the real Slides deck link */}
      {genErr && (
        <div className="sub-banner sub-banner-err" style={{ marginTop: 12 }}>
          <b>Couldn't generate the deck.</b> {genErr} <span style={{ opacity: 0.8 }}>You can generate again.</span>
        </div>
      )}
      {genWarn && (
        <div className="sub-banner" style={{ marginTop: 12, background: "#fff7e6", border: "1px solid #f0c36d" }}>
          <b>Still working.</b> {genWarn}
        </div>
      )}
      {gen && gen.url && (
        <div style={{ marginTop: 12 }}>
          <div className="sub-banner" style={{ display: "flex", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
            <span>✓ <b>Deck created</b> for {gen.week}{gen.images && gen.images.post_images ? ` — ${gen.images.post_images} performer post image${gen.images.post_images === 1 ? "" : "s"}` : ""}
              {/* The full deck reports the READ-BACK, not just the build: every token box was
                  re-read off the finished slides at its own address and matched. A deck that
                  didn't verify never reaches here — the job fails instead. */}
              {gen.tokens_checked ? <> — <b>{gen.tokens_verified}/{gen.tokens_checked} tokens verified</b> on the finished slides</> : null}.</span>
            <a className="pill active" href={gen.url} target="_blank" rel="noopener noreferrer"
              style={{ textDecoration: "none" }}>Open in Google Slides ↗</a>
          </div>
          {/* Truncation is reported separately and never folded into the verified count: a deck
              can be 361/361 correct and still have shortened a caption to fit its box, and a
              shortened quotation the reader can't tell is shortened is one the deck never
              verified. The marks themselves come from the generator, unedited. */}
          {gen.truncated && gen.truncated.length > 0 && (
            <div className="sub-banner" style={{ marginTop: 8, background: "#fff7e6", border: "1px solid #f0c36d" }}>
              <b>{gen.truncated.length} value{gen.truncated.length === 1 ? " was" : "s were"} shortened to fit its box</b>{" "}
              and {gen.truncated.length === 1 ? "is" : "are"} marked as shortened on the slide itself:{" "}
              {gen.truncated.join(", ")}.
            </div>
          )}
          {genSlideErrors.length > 0 && (
            <div className="sub-banner" style={{ marginTop: 8, background: "#fff7e6", border: "1px solid #f0c36d" }}>
              <b>Some slides didn't fully build:</b> {genSlideErrors.join(", ")}. The deck opened above
              still has every text slide — only the noted reconstructed panel(s) are missing. Generate
              again to retry them.
            </div>
          )}
        </div>
      )}

      {err && <div className="sub-banner sub-banner-err" style={{ marginTop: 14 }}><b>Couldn't build the deck.</b> {err}</div>}
      {!nav && !err && <div className="rev-loading">Assembling the week…</div>}

      {/* FULL DECK — the pre-generate check. Everything here is the assembler's own text,
          rendered verbatim: the coverage statement, the notes and the warnings are the same
          strings the slides carry, so the screen and the deck cannot say different things. */}
      {isFull && fullData && <>
        <div className="sub-banner" style={{ marginTop: 14 }}>
          <b>Before you generate.</b> This is what the deck will say about its own scope and
          limits — the same wording it carries on the slides. The numbers themselves are checked
          by the 361-token read-back after the deck is built.
        </div>
        <div className="card" style={{ padding: "16px 18px", marginTop: 12 }}>
          <div style={{ fontFamily: "var(--display)", fontWeight: 800, fontSize: 22 }}>{fullData.title}</div>
          <div style={{ fontSize: 13, color: "var(--ink-2)", marginTop: 2 }}>
            {fullData.week} · {fullData.week_range}
          </div>
          <div style={{ display: "flex", gap: 22, flexWrap: "wrap", marginTop: 14 }}>
            <div><div className="metric-label">Slides</div>
              <div style={{ fontWeight: 800, fontSize: 20 }}>{fullData.slide_count}</div></div>
            <div><div className="metric-label">Token boxes</div>
              <div style={{ fontWeight: 800, fontSize: 20 }}>{fullData.token_count}</div></div>
            <div><div className="metric-label">Platforms covered</div>
              <div style={{ fontWeight: 800, fontSize: 20 }}>{(fullData.platforms || []).length}</div></div>
          </div>
          {/* VERBATIM — the assembler's coverage statement, byte for byte. Pinned by test. */}
          <div style={{ marginTop: 14 }}>
            <div className="metric-label">Coverage — as stated on the deck's title slide</div>
            <div style={{ fontSize: 13, lineHeight: 1.5, marginTop: 4, whiteSpace: "pre-wrap" }}
              data-testid="deck-full-coverage">{fullData.coverage_statement}</div>
          </div>
        </div>

        {fullData.warnings && fullData.warnings.length > 0 && (
          <div className="sub-banner" style={{ marginTop: 12, background: "#fff7e6", border: "1px solid #f0c36d" }}>
            <b>Warnings from the assembler ({fullData.warnings.length}):</b>
            <ul style={{ margin: "6px 0 0 18px", padding: 0, fontSize: 13, lineHeight: 1.5 }}>
              {fullData.warnings.map((w, i) => <li key={i} style={{ whiteSpace: "pre-wrap" }}>{w}</li>)}
            </ul>
          </div>
        )}
        {fullData.notes && fullData.notes.length > 0 && (
          <div className="card" style={{ padding: "14px 16px", marginTop: 12 }}>
            <div className="metric-label">Notes from the assembler ({fullData.notes.length})</div>
            <ul style={{ margin: "6px 0 0 18px", padding: 0, fontSize: 12.5, lineHeight: 1.55, color: "var(--ink-2)" }}>
              {fullData.notes.map((n, i) => <li key={i} style={{ whiteSpace: "pre-wrap" }}>{n}</li>)}
            </ul>
          </div>
        )}

        <div className="card" style={{ padding: "14px 16px", marginTop: 12 }}>
          <div className="metric-label">Slides ({fullData.slide_count})</div>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(230px, 1fr))", gap: 8, marginTop: 8 }}>
            {(fullData.slides || []).map((s) => (
              <div key={s.n} style={{ fontSize: 12.5, color: "var(--ink-2)" }}>
                <b style={{ color: "var(--ink-1)" }}>{s.n}.</b> {s.title}
                <span style={{ color: "var(--ink-3)" }}> · {s.section}</span>
              </div>
            ))}
          </div>
        </div>
      </>}

      {/* FACEBOOK — the FB module's own panel replaces the generic preview entirely: the
          generic slide labels below describe the generic deck's layout, not the owner's
          template, so none of them may render on this tab. */}
      {isFb && fbData && <FbDeckPanel d={fbData} />}

      {data && !isFb && <>
        <div className="sub-banner" style={{ marginTop: 14 }}>
          <b>Preview.</b> These are the exact numbers that will populate the generated deck —
          verify anything here first; the sentinel self-check recounts the key figures again at
          generate time.
        </div>
        {/* Methodology stamp (week convention v2): the same line the generated deck carries
            under the slide-9 week range — Sun–Sat weeks on America/New_York calendar days,
            single-sourced in db.db so no surface can disagree. */}
        {data.week_convention && (
          <div style={{ fontSize: 11.5, color: "var(--ink-3)", marginTop: 6 }}>
            {data.week_convention} — Sun–Sat weeks on America/New_York calendar days; the
            generated deck carries this stamp under the slide-9 week range.
          </div>
        )}

        {data.week_is_partial && (
          <div className="sub-banner sub-banner-err" style={{ marginTop: 10 }}>
            <b>In-progress week.</b> This week isn't finished (or its data isn't fully synced yet), so
            counts and week-over-week deltas are partial — don't read the declines as real. The deck
            defaults to the last <i>complete</i> week; use ‹ to step back to it.
          </div>
        )}

        {/* Slide 1 — Title */}
        <div className="card" style={{ padding: "18px 20px", marginTop: 16 }}>
          <div className="metric-label">Slide 1 · Title</div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 24, alignItems: "baseline", marginTop: 8 }}>
            <div style={{ fontFamily: "var(--display)", fontWeight: 800, fontSize: 26 }}>{data.platform_label}</div>
            <div style={{ color: "var(--ink-2)" }}>{dFmtDay(data.week_start)} – {dFmtDay(data.week_end)} · {data.week}</div>
            <div style={{ marginLeft: "auto", textAlign: "right" }}>
              <div className="metric-label">Total followers</div>
              <div style={{ fontWeight: 800, fontSize: 20, fontVariantNumeric: "tabular-nums" }}>
                {data.title.followers != null ? dFmtFull(data.title.followers)
                  : <span style={{ fontSize: 13, fontWeight: 500, color: "var(--ink-3)" }}>enter above (manual for v1)</span>}
              </div>
            </div>
          </div>
        </div>

        {/* Slides 2-3 — Post counts + cadence */}
        <div className="card" style={{ padding: "18px 20px", marginTop: 14 }}>
          <div className="metric-label">Slides 2–3 · Volume &amp; cadence</div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 28, marginTop: 10, alignItems: "flex-end" }}>
            <div>
              <div style={{ fontWeight: 800, fontSize: 32, fontVariantNumeric: "tabular-nums" }}>{data.post_counts.this_week.posts}</div>
              <div className="metric-sub">posts this week · <DeltaPill delta={data.post_counts.delta_posts} /> vs prior ({data.post_counts.prior_week.posts})</div>
            </div>
            {/* per-day cadence bars */}
            <div style={{ display: "flex", gap: 6, alignItems: "flex-end", height: 64 }}>
              {(() => { const mx = Math.max(1, ...data.post_counts.per_day.map((x) => x.posts));
                return data.post_counts.per_day.map((x) => (
                  <div key={x.date} style={{ textAlign: "center", width: 30 }} title={`${x.posts} posts · ${dFmtK(x.views)} views`}>
                    <div style={{ height: 44, display: "flex", alignItems: "flex-end", justifyContent: "center" }}>
                      <div style={{ width: 16, height: Math.round((x.posts / mx) * 44), minHeight: x.posts ? 3 : 0, background: "var(--cobalt)", borderRadius: 3 }} />
                    </div>
                    <div style={{ fontSize: 10, color: "var(--ink-3)", marginTop: 3 }}>{x.weekday}</div>
                    <div style={{ fontSize: 10.5, fontWeight: 700 }}>{x.posts}</div>
                  </div>
                )); })()}
            </div>
          </div>
        </div>

        {/* Slide 4 — Format split */}
        {(() => { const fs = data.post_counts.format_split; const ps = fs.production_split;
          return (
            <div className="card" style={{ padding: "18px 20px", marginTop: 14 }}>
              <div className="metric-label">Slide 4 · Format split</div>
              <div style={{ display: "flex", flexWrap: "wrap", gap: 28, marginTop: 10 }}>
                <Stat label="Reels (published)" value={fs.reels} sub="post-side · complete" />
                <Stat label="BSU (tickets)" value={ps.bsu} sub="ticket-side · sub_type" />
                <Stat label="Carousel (tickets)" value={ps.carousel} sub="ticket-side · sub_type" />
              </div>
              <div className="metric-sub" style={{ marginTop: 10 }}>
                Ticket-side coverage: {fs.coverage.typed_tickets}/{fs.coverage.tickets_done_in_window} tickets typed
                {fs.coverage.coverage_pct != null ? ` (${fs.coverage.coverage_pct}%)` : ""}
                {fs.coverage.stale && <span style={{ color: "#b06f00" }}> · date_done stale (max {fs.coverage.date_done_max}) — fills in after the next ClickUp sync</span>}
              </div>
            </div>
          ); })()}

        {/* Slides 5-7 — Performers + the editor shoutout */}
        <div className="cr-sec" style={{ marginTop: 18 }}>Slides 5–7 · Top performers &amp; the editors behind them</div>
        <div style={{ display: "flex", gap: 14, flexWrap: "wrap" }}>
          <PerformerColumn title="Reels (video)" group={data.performers.video} />
          <PerformerColumn title="In-feed (static)" group={data.performers.static} />
        </div>
        {data.low_reach_reels && data.low_reach_reels.count > 0 && (
          <div className="metric-sub" style={{ marginTop: 8 }}>
            ~{data.low_reach_reels.count} low-reach reels this week (under {data.low_reach_reels.threshold_reach.toLocaleString()} reach)
            — an approximate trial-reel proxy, shown for context. Reels aren't filtered: a genuine
            low performer stays in Bottom Reels.
          </div>
        )}

        {/* Slide 8 — WoW deltas (omit metrics this platform doesn't report) */}
        <div className="cr-sec" style={{ marginTop: 18 }}>Slide 8 · Week-over-week</div>
        <div style={{ display: "flex", gap: 12, flexWrap: "wrap" }}>
          {["views", "impressions", "reach", "interactions"].filter((m) => data.available_metrics[m]).map((m) => {
            const w = data.wow[m];
            return (
              <div key={m} className="card metric-tile" style={{ flex: 1, minWidth: 160 }}>
                <div className="metric-label">{METRIC_LABEL[m]}</div>
                <div className="metric-value">{dFmtK(w.current)}</div>
                <div className="metric-sub"><DeltaPill delta={w.delta} pct={w.pct} /> vs {dFmtK(w.prior)} prior</div>
              </div>
            );
          })}
        </div>
        {["views", "impressions", "reach", "interactions"].some((m) => !data.available_metrics[m]) && (
          <div className="metric-sub" style={{ marginTop: 8 }}>
            Omitted on {data.platform_label}: {["views", "impressions", "reach", "interactions"].filter((m) => !data.available_metrics[m]).map((m) => METRIC_LABEL[m]).join(", ")} — not reported for this platform (shown as omitted, never as zero).
          </div>
        )}

        {/* honesty notes */}
        {data.notes && data.notes.length > 0 && (
          <div className="card" style={{ padding: "14px 16px", marginTop: 16, background: "var(--surface-2)" }}>
            <div className="metric-label">Notes</div>
            <ul style={{ margin: "8px 0 0", paddingLeft: 18, fontSize: 12.5, color: "var(--ink-2)", lineHeight: 1.5 }}>
              {data.notes.map((n, i) => <li key={i}>{n}</li>)}
            </ul>
          </div>
        )}
      </>}
    </div>
  );
}

function Stat({ label, value, sub }) {
  return (
    <div>
      <div style={{ fontWeight: 800, fontSize: 26, fontVariantNumeric: "tabular-nums" }}>{value}</div>
      <div className="metric-label" style={{ marginTop: 2 }}>{label}</div>
      {sub && <div className="metric-sub">{sub}</div>}
    </div>
  );
}

Object.assign(window, { DeckScreen });
