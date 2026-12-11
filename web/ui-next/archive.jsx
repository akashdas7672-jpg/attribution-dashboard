/* ============================================================
   archive.jsx — Insights "More from the archive — same topic"
   (secondary to reformat). RETRIEVAL ONLY.

   Replaced the old Title Ideas panel on 2026-07-16. Its "AI-suggested (in his
   style)" lane was DELETED, not flagged off: this surface must never produce
   words Founder didn't say, however labeled. Everything rendered here is either a
   verbatim auto-caption excerpt from the frozen channel index (the timestamped
   "▸ Watch the moment" link is the receipt — the product) or a real past
   caption of ours (with ticket/Drive lineage where it exists).

   TWO EVIDENCE CLASSES, ALWAYS VISUALLY DISTINCT (mirrors the plays design):
     SAME VIDEO — from the same video as the winning post, established by exact
       YouTube lineage only (never inferred from a topical match). NOTE the
       lineage proves the VIDEO, not the SECOND: the timestamps inside it are
       still topical hits, so the copy must not promise "this is where the clip
       was cut".
     ELSEWHERE — other videos on the channel that touch the same topic.

   Honesty, carried over verbatim from the matcher:
     * the index has NO speaker attribution, and the channel is full of guest
       interviews and audience Q&A -> every claim stops at "on Founder's channel".
       Never "Founder said", never "he's covered this" — we cannot know who spoke;
     * uploads older than the rolling archival window (365 days before the
       index's coverage line) are labelled archival, never hidden (the
       boundary is derived from the server's coverage line, never a literal);
     * the frozen-index note rides on the lane;
     * ABSTAIN IS FIRST-CLASS and expected — roughly half of winners match
       nothing (recon-measured), and the lane says so with every anchor it
       tried. It is never padded to look full.
   ============================================================ */
const { useState, useEffect, useRef, useMemo } = React;

const TI_PLAT = (T, p) => (T.PLATFORMS[p] || {}).name || p || "—";

/* Winners = the top leaderboard posts in the active window (already loaded as
   T.POSTS, server-ranked format-aware: video by views, static by impressions).
   Shape-adapted to what AnalyzeBlock/archiveMoments expect (post_id, caption,
   platform, post_format, permalink, published_at). Also consumed by
   ReformatHeadline (screens-insights.jsx) — keep it on window. */
function topWinners(T, plat, n = 10) {
  return T.POSTS
    .filter((p) => !p.noise && (!plat || p.platform === plat))
    .slice(0, n)
    .map((p, i) => ({
      post_id: p.id,
      platform: p.platform,
      format: p.format,
      post_format: p.format,
      caption: p.title || (T.postTitle || {})[p.id] || null,
      permalink: p.permalink,
      published_at: p.publishedAt ? new Date(p.publishedAt).toISOString() : null,
      rank: i + 1,
      // ONE metric, archived as one metric. This wrote `impressions` for static
      // posts, which A.I.R. mirrors only on LI/X and leaves 0 elsewhere — so the
      // archive recorded a permanent 0 as the winning value for those rows.
      value: p.views,
      metric_name: "views",
    }));
}
window.topWinners = topWinners;

/* Highlight exactly what scored: server-computed char spans from the SAME
   tokenizer that matched, so a highlight can never claim more than the match.
   No spans (anchor not regex-locatable in the raw text) -> plain text, no guess. */
function Hl({ text, spans }) {
  const t = text || "";
  if (!spans || !spans.length) return <>{t}</>;
  const out = [];
  let at = 0;
  spans.forEach(([s, e], i) => {
    if (s < at || s > t.length) return;          // defensive: never reorder/overlap
    if (s > at) out.push(<span key={"p" + i}>{t.slice(at, s)}</span>);
    out.push(<mark key={"m" + i} className="am-hl">{t.slice(s, e)}</mark>);
    at = e;
  });
  if (at < t.length) out.push(<span key="tail">{t.slice(at)}</span>);
  return <>{out}</>;
}

const DROP_WHY = {
  not_found: "doesn’t appear on the channel",
  too_common: "too common to be a topic",
  no_distinctive_term: "no distinctive word",
};

/* One transcript moment. The watch link dominates; the excerpt is visibly
   secondary/approximate so nobody reads an auto-caption as a verbatim quote. */
function Moment({ m, kind, coverageThrough }) {
  return (
    <div className={"am-moment" + (kind === "source" ? " am-moment-source" : "")}>
      <a className="ti-watch" href={window.safeHref(m.watch_url) || undefined}
         target="_blank" rel="noopener noreferrer">▸ Watch the moment</a>
      <div className="ti-attr">
        {m.title} · {m.year}
        {/* Boundary derived off the server's coverage line with the SAME rolling-
            window rule the server flagged with (lib.jsx archivalCutoffIso) — a year
            slice would contradict the flag for inside-window prior-year material. */}
        {m.archival && <span className="am-archival">archival — pre-{window.archivalCutoffIso(coverageThrough)}</span>}
      </div>
      <blockquote className="ti-excerpt">
        “<Hl text={m.excerpt} spans={m.spans} />”
        <span className="ti-excerpt-tag">auto-caption excerpt — watch for exact wording</span>
      </blockquote>
      <div className="am-anchor-line">
        matched on “{m.anchor}”
        {typeof m.anchor_videos === "number" &&
          <span className="am-anchor-df" title="How many videos in the archive contain this phrase. Fewer = more specific to this topic.">
            {" "}· {m.anchor_videos === 1 ? "1 video uses" : `${m.anchor_videos} videos use`} this phrase
          </span>}
        {m.anchor_source === "spoken" &&
          <span className="am-spoken" title="This winner has a cached Track B analysis; the anchor came from its own spoken words rather than its written caption.">
            from this post’s spoken words
          </span>}
      </div>
      {m.guardrail && m.guardrail.verdict === "CAUTION" &&
        <div className="ti-caution">⚠ sensitive topic: {m.guardrail.flags.join(", ")}</div>}
    </div>
  );
}

function ArchiveMomentsPanel() {
  const T = window.TRACKER;
  const { filters } = window.useApp();
  const [selId, setSelId] = useState(null);
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const live = useRef(true);
  const poll = useRef(null);

  useEffect(() => { live.current = true; return () => { live.current = false; clearTimeout(poll.current); }; }, []);

  const plat = filters.platform && filters.platform !== "all" ? filters.platform : null;
  const winners = useMemo(() => topWinners(T, plat), [T.POSTS, plat]); // eslint-disable-line react-hooks/exhaustive-deps
  // Re-seat the selection whenever the winner list changes under it (platform
  // pill OR a date-window reload) — a selId no longer in the list would strand
  // the panel on a blank selection.
  useEffect(() => {
    if (!winners.some((w) => w.post_id === selId)) {
      setData(null);
      setSelId(winners[0] ? winners[0].post_id : null);
    }
  }, [winners]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    clearTimeout(poll.current);
    if (!selId) { setData(null); return; }
    setData(null); setLoading(true);
    let tries = 0;
    const load = () => T.archiveMoments(selId).then((d) => {
      if (!live.current) return;
      setData(d); setLoading(false);
      // Keep polling through "error" too, not just "building": the index build is
      // shared with the sync job and a collision makes one side raise, which the
      // server retries — without this the panel would sit on that transient error
      // until the user happened to click a different winner.
      if (d.index_state === "building" || (d.index_state === "error" && tries < 4)) {
        tries += 1;
        poll.current = setTimeout(load, 3000);
      }
    }).catch((e) => { if (live.current) { setData({ error: e.message }); setLoading(false); } });
    load();
  }, [selId]);

  const sel = (winners || []).find((w) => w.post_id === selId) || null;
  const same = (data && data.same_video) || [];
  const other = (data && data.other_videos) || [];
  const pkg = (data && data.packaging) || [];
  const tried = (data && data.anchors) || [];
  const kept = tried.filter((a) => a.kept);
  const src = data && data.source_video;
  const abstained = !!(data && data.abstain);

  return (
    <>
      <div className="section-head" style={{ marginTop: 30 }}>
        <div className="section-title">
          More from the archive — same topic <span className="st-count">retrieval · content-gated</span>
        </div>
      </div>
      <p className="frame-line">
        For the winner you pick, this searches <b>Founder’s existing channel archive</b> for moments on the
        same topic — each one a real auto-caption excerpt, linked to the point in the video where the
        phrase comes up. Nothing here is written or suggested by a model; it’s retrieval, and the link is
        the receipt. When nothing solid matches, the lane says so rather than filling up.
      </p>

      {winners.length === 0 && (
        <div className="rf-empty">No top posts {plat ? `on ${TI_PLAT(T, plat)} ` : ""}in this window to search the archive for.</div>
      )}

      {winners.length > 0 && (
        <>
          <div className="ti-chips" role="tablist" aria-label="Pick a winner">
            {winners.map((w) => (
              <button key={w.post_id} role="tab" aria-selected={selId === w.post_id}
                className={"ti-chip" + (selId === w.post_id ? " active" : "")}
                onClick={() => setSelId(w.post_id)}>
                <span className="ti-chip-x">#{w.rank}</span>
                {TI_PLAT(T, w.platform)} · {(w.caption || "(no caption)").replace(/\s+/g, " ").slice(0, 46)}
              </button>
            ))}
          </div>

          {sel && (
            <div className="am-lane">
              {loading && <div className="ti-loading">Searching the archive…</div>}
              {data && data.index_state === "building" &&
                <div className="ti-loading">Building the archive index (first run, ~10s)…</div>}
              {data && data.index_state === "error" &&
                <div className="ti-empty">Archive index unavailable{data.index_error ? `: ${data.index_error}` : ""}.</div>}
              {data && data.error && <div className="ti-empty">Couldn’t load: {data.error}</div>}

              {/* ---- What we searched with: the anchors, always shown ---- */}
              {data && data.index_state === "ready" && !!tried.length && (
                <details className="am-anchors" open={abstained}>
                  <summary>Topic anchors tried: {tried.length} · kept {kept.length}</summary>
                  <div className="am-anchor-chips">
                    {tried.map((a, i) => (
                      <span key={i} className={"am-anchor" + (a.kept ? " kept" : "")}>
                        “{a.phrase}”
                        {a.kept
                          ? <em>{a.n_videos} video{a.n_videos === 1 ? "" : "s"}</em>
                          : <em>{DROP_WHY[a.drop_reason] || a.drop_reason}</em>}
                        {a.source === "spoken" && <b className="am-spoken-dot" title="from this post’s spoken words">🎙</b>}
                      </span>
                    ))}
                  </div>
                  <div className="am-anchor-note">
                    Anchors are deliberately conservative — a wrong “this is the same topic” costs more
                    than a miss, so common phrasing is dropped even when it technically appears.
                  </div>
                </details>
              )}

              {/* ============ CLASS 1 — SAME VIDEO (exact lineage, never inferred) ============
                  The lineage proves the VIDEO. The timestamps below are still topic
                  hits inside it, so the copy stops short of "this is where the clip
                  was cut" — a claim the data cannot make. */}
              {!!same.length && (
                <section className="am-class am-class-source" aria-label="Moments from the same video as this post">
                  <div className="ti-lane-head">
                    <span className="ti-badge am-badge-source">From the same video</span>
                    <span className="ti-lane-sub">
                      {src && src.how ? `${src.how} · ` : ""}topic hits inside it — not necessarily where this clip was cut
                    </span>
                  </div>
                  {same.map((m, i) => <Moment key={i} m={m} kind="source" coverageThrough={data.coverage_through} />)}
                </section>
              )}

              {/* ============ CLASS 2 — ELSEWHERE (other videos, same topic) ============
                  Channel-scoped wording only: the index carries no speaker labels and
                  the channel is full of guests and audience Q&A, so "he's covered this"
                  would assert something we cannot know. */}
              {!!other.length && (
                <section className="am-class am-class-other" aria-label="Moments from other videos on the topic">
                  <div className="ti-lane-head">
                    <span className="ti-badge am-badge-other">Same topic elsewhere on the channel</span>
                    <span className="ti-lane-sub">other videos on Founder’s channel · most specific match first</span>
                  </div>
                  {other.map((m, i) => <Moment key={i} m={m} kind="other" coverageThrough={data.coverage_through} />)}
                </section>
              )}

              {/* ===================== CAPTION CORPUS — our own past packaging ===================== */}
              {!!pkg.length && (
                <section className="am-class am-class-pkg" aria-label="Our past packaging on the topic">
                  <div className="ti-lane-head">
                    <span className="ti-badge am-badge-pkg">We’ve packaged this before</span>
                    <span className="ti-lane-sub">our own past captions — not channel material</span>
                  </div>
                  {pkg.map((h, i) => (
                    <div key={i} className="am-pkg">
                      <div className="ti-attr">“<Hl text={h.hook} spans={h.spans} />”</div>
                      <div className="am-pkg-foot">
                        <span className="am-pkg-meta">
                          {h.platform ? TI_PLAT(T, h.platform) : "—"}
                          {h.date ? ` · ${String(h.date).slice(0, 10)}` : ""} · matched on “{h.anchor}”
                        </span>
                        <span className="play-asset-links">
                          {window.safeHref(h.clickup_url) &&
                            <a className="open-link" href={window.safeHref(h.clickup_url)} target="_blank" rel="noopener noreferrer">ticket ↗</a>}
                          {window.safeHref(h.source_drive_url) &&
                            <a className="open-link" href={window.safeHref(h.source_drive_url)} target="_blank" rel="noopener noreferrer">Drive ↗</a>}
                          {!window.safeHref(h.clickup_url) && !window.safeHref(h.source_drive_url) &&
                            <span className="am-no-asset">no ticket linked</span>}
                        </span>
                      </div>
                      {h.guardrail && h.guardrail.verdict === "CAUTION" &&
                        <div className="ti-caution">⚠ sensitive topic: {h.guardrail.flags.join(", ")}</div>}
                    </div>
                  ))}
                </section>
              )}

              {/* ===================== ABSTAIN — first-class, never padded ===================== */}
              {data && data.index_state === "ready" && abstained && (
                <div className="am-abstain">
                  <div className="am-abstain-head">No archive moments matched this topic.</div>
                  <p className="am-abstain-body">
                    {data.abstain.reason === "no_caption"
                      ? "This post has no caption text to pull a topic from, so there was nothing to search with."
                      : data.abstain.reason === "boilerplate_caption"
                        ? "This post’s caption is the channel’s standard description — the bio and follow links that ride on every upload. There’s no post-specific topic in it to search on, and mining the bio would surface moments this post was never about."
                      : data.abstain.reason === "no_anchor"
                        ? (tried.length
                            ? "Nothing in this caption was specific enough to search on — every phrase above was either common filler or absent from the archive."
                            : "Nothing in this caption was specific enough to search on — no phrase in it was distinctive enough to be worth probing.")
                        : "The topic anchors above are real, but no moment cleared the bar for this post."}
                    {" "}That’s a normal outcome, not a failure: about half of winners abstain, and this
                    lane would rather show nothing than pad itself with loose matches.
                  </p>
                </div>
              )}

              {/* ---- Honest limits of the index, on the lane itself ---- */}
              {data && data.index_state === "ready" && (
                <div className="play-coverage am-coverage">
                  Transcript coverage through <b>{data.coverage_through}</b> — newer channel material is
                  invisible here until the index refreshes. Excerpts carry no speaker labels, so a match
                  means the words appear <b>on Founder’s channel</b> — not that Founder himself said them.
                  {src && !src.in_corpus &&
                    " This winner’s own video isn’t in the index — it may be newer than the freeze, or have no usable captions — so its own moments aren’t searchable here."}
                </div>
              )}
            </div>
          )}
        </>
      )}
    </>
  );
}

Object.assign(window, { ArchiveMomentsPanel });
