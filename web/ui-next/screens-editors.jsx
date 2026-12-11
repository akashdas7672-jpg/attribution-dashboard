/* ============================================================
   screens-editors.jsx — Editors list, Editor Profile, Content Detail
   ============================================================ */
const { useState, useEffect, useRef, useMemo } = React;

function affiliation(email) {
  const dom = (email || "").split("@")[1] || "";
  if (dom.includes("agency")) return "Agency · editorial";
  if (dom.includes("agency")) return "Agency · creative";
  return dom || "Editor";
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
    views: (a, b) => b.views - a.views,
  };
  rows.sort(sorters[sort]);
  // starred float to top
  rows.sort((a, b) => (starred.has(b.e.id) ? 1 : 0) - (starred.has(a.e.id) ? 1 : 0));

  // ONE grain per stat (server-computed, cross-editor DISTINCT — client row sums
  // double-count multi-credited content and silently break past the row limit).
  // BOTH pairs are windowed by the active range; they differ only in grain:
  //   ticket grain:  completed_linked / completed_distinct  (content-date axis)
  //   post grain:    matched_posts / metric_posts           (post published_at axis)
  const tot = T.editorTotals || {};
  const teamCompleted = tot.completed_distinct || 0;
  const teamCompletedLinked = tot.completed_linked || 0;
  const teamUndated = tot.undated || 0;
  const teamUnstatused = rows.reduce((s, r) => s + r.unstatusedCount, 0);
  const needsAsset = tot.needs_asset || 0;

  return (
    <div className="page">
      <div className="page-head">
        <div className="eyebrow">The differentiator</div>
        <h1 className="page-title">Editors</h1>
        <p className="page-sub">Find out what works best for you.</p>
      </div>

      {/* team coverage banner — ticket grain, all-time (one grain per stat) */}
      <div className="invest-banner" style={{ marginBottom: 18 }}>
        <div className="monogram monogram-cobalt" style={{ width: 42, height: 42, fontSize: 18 }}>◷</div>
        <div className="ib-text">
          <div className="ib-title">ClickUp coverage — {teamCompletedLinked} of {teamCompleted} completed tickets in range have metrics linked</div>
          <div className="ib-sub" title={[
            teamUnstatused ? `${teamUnstatused} credited item(s) carry no ClickUp status yet and are excluded from the completed denominator.` : null,
            teamUndated ? `${teamUndated} credited item(s) carry no resolvable date and therefore sit outside every range.` : null,
          ].filter(Boolean).join(" ") || undefined}>
            Ticket grain, windowed: a completed ticket counts once its Live Link matches a
            metric-bearing post. Each link added upstream lights up that editor's performance
            next sync — shown per-person and in aggregate for planning, never ranked
            editor-vs-editor.{(teamUnstatused || teamUndated) ? " ⓘ" : ""}
            {(tot.metric_posts > 0) && (
              <span title="Post grain, windowed: how many of the metric-bearing posts published in the selected range are matched to credited work. A different question than the ticket-grain headline — automated account-level credits (Larry, Perplexity) live here.">
                {" "}In the selected range, <b>{tot.matched_posts}</b> of <b>{tot.metric_posts}</b> metric-bearing posts match credited work ⓘ
              </span>
            )}</div>
        </div>
        {/* the actionable hygiene number, promoted out of the prose */}
        {needsAsset > 0 && (
          <div className="ec-stat" style={{ minWidth: 120, textAlign: "center" }}
            title="Asset link — can the matcher see its creative? Tickets at 'ready to post' or 'complete' with no Drive link can't be visually matched or credited. Each editor's profile lists theirs under 'Needs asset link'.">
            <div className="ecs-v" style={{ color: "var(--amber, #b8860b)", fontSize: 22 }}>{needsAsset}</div>
            <div className="ecs-l">tickets need an asset link</div>
          </div>
        )}
        <div style={{ width: 200 }}><CoverageBar linked={Math.min(teamCompletedLinked, teamCompleted)} total={teamCompleted} showLabel={false} height={10} /></div>
      </div>

      <div className="filterbar">
        <FilterBar show={{ platform: true }} />
      </div>
      <div className="filterbar" style={{ marginTop: -8 }}>
        <span style={{ fontSize: 12.5, fontWeight: 600, color: "var(--ink-3)" }}>Sort</span>
        <div className="pillgroup">
          {[
            ["content", "Total content", "All content attributed to each editor in the selected range — ClickUp tickets AND automated credits. Total volume of work."],
            ["coverage", "ClickUp coverage", "Completed tickets carrying a matched Live Link ÷ completed tickets, both within the selected range — the share of finished ticketed work whose metrics we can see."],
            ["views", "Linked views", "Total views of each editor's linked posts in the selected range — reach of linked work, on A.I.R.'s one reach metric. Distinct from Total content: a high-volume editor can rank low here, and a low-volume one high."],
          ].map(([v, l, t]) => (
            <button key={v} title={t} className={"pill" + (sort === v ? " active" : "")} onClick={() => setSort(v)}>{l}</button>
          ))}
        </div>
      </div>

      <div className="editor-grid">
        {rows.map((r) => {
          return (
            <div key={r.e.id} className="card editor-card" onClick={() => navigate({ screen: "profile", editorId: r.e.id })}>
              <div className="ec-head">
                <Monogram name={r.e.name} size={46} tone="ink" />
                <div style={{ flex: 1 }}>
                  <div className="ec-name">{r.e.name}{r.e.isAutomated && <AutomatedBadge />}{r.e.provenanceUnverified && <UnverifiedBadge />}</div>
                  <div className="ec-email">{r.e.email}</div>
                </div>
                <button className={"ec-star" + (starred.has(r.e.id) ? " on" : "")}
                  onClick={(ev) => { ev.stopPropagation(); toggleStar(r.e.id); }} title="Star editor">★</button>
              </div>
              {/* ClickUp coverage, ticket grain, windowed — both halves on ONE date axis,
                  so the numerator is a subset and the bar cannot exceed 100%. An editor
                  with no completed tickets IN RANGE (common for automated agents, who
                  hold almost no tickets) gets a stated empty case: an empty bar reads as
                  0% failure when the honest answer is "nothing to measure here". */}
              <div title={[
                "ClickUp coverage = completed tickets carrying a matched Live Link / completed tickets, both within the selected range (ticket grain, one axis).",
                r.unstatusedCount ? `${r.unstatusedCount} item(s) have no ClickUp status — excluded from the denominator.` : null,
              ].filter(Boolean).join(" ")}>
                {r.completedCount > 0
                  ? <CoverageBar linked={Math.min(r.completedLinked, r.completedCount)} total={r.completedCount} height={7} compact />
                  : <div className="ecs-scope" style={{ padding: "3px 0" }}>No completed tickets in this range</div>}
              </div>
              {/* THREE STATS, THREE POPULATIONS, each labelled for its own universe and
                  ALL windowed by the date filter (2026-07-22). These used to sit in one
                  visual row under an overloaded word "linked" — ticket grain next to
                  content grain, one windowed number next to two frozen all-time ones.
                  Nothing was miscomputed; the comparison was the lie. Server-side
                  definitions live in /api/editors (see web/api.py:888). */}
              <div className="ec-stats">
                <div className="ec-stat" title="Every piece of content attributed to this editor in the selected range — ClickUp tickets AND automated credits. The broad number: the universe the other two stats draw from.">
                  <div className="ecs-v">{r.total}</div>
                  <div className="ecs-l">Total content</div>
                  <div className="ecs-scope">in range</div>
                </div>
                <div className="ec-stat" title="ClickUp coverage — of the completed TICKETS in this range, how many carry a Live Link matched to a metric-bearing post. Ticket grain only: a ticket must be complete before it can carry a Live Link, which is what keeps this denominator honest.">
                  <div className="ecs-v">{r.completedCount ? `${r.completedLinked}/${r.completedCount}` : "—"}</div>
                  <div className="ecs-l">ClickUp coverage</div>
                  <div className="ecs-scope">in range</div>
                </div>
                <div className="ec-stat" title="Views on this editor's linked content in the selected range — the reach of work whose metrics we can actually see. A.I.R.'s views is the one reach metric; counts views, not items.">
                  <div className="ecs-v" style={{ color: "var(--cobalt)" }}>{fmtNum(r.views)}</div>
                  <div className="ecs-l">Linked views</div>
                  <div className="ecs-scope" style={{ color: "var(--cobalt)" }}>in range</div>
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
  const { route, filters, navigate } = window.useApp();
  const T = window.TRACKER;
  const eMeta = T.editorById(editorId);
  const [data, setData] = useState(null);
  const [err, setErr] = useState(null);
  // A shared link carrying a worklist status filter (#…&ws=…) lands on the worklist tab.
  const [tab, setTab] = useState(route && route.workStatus ? "worklist" : "work");
  const [sort, setSort] = useState("perf");
  // "View their content" — this editor's filtered content list IS the work table below,
  // so the action selects that tab and takes you to it rather than routing elsewhere.
  const contentRef = useRef(null);
  const viewContent = () => {
    setTab("work");
    if (contentRef.current) contentRef.current.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  // Per-editor work-table + worklist, from /api/editor/{id}/posts (the un-degraded
  // surface). Honors the active platform/date window, exactly like the panels.
  useEffect(() => {
    if (!editorId) return;
    let alive = true;
    setData(null); setErr(null);
    T.fetchEditorPosts(editorId, filters)
      .then((d) => { if (alive) setData(d); })
      .catch((ex) => { if (alive) setErr(ex.message); });
    return () => { alive = false; };
  }, [editorId, filters.platform, filters.from, filters.to, filters.includeReplies]);

  const name = (data && data.display_name) || (eMeta && eMeta.name) || editorId;
  const email = (data && data.email) || (eMeta && eMeta.email) || null;
  const first = (name || "this editor").split(" ")[0];

  const header = (
    <div className="card">
      <div className="profile-header">
        <Monogram name={name} size={72} tone="cobalt" />
        <div className="ph-id">
          <div className="ph-name">{name}{eMeta && eMeta.isAutomated && <AutomatedBadge />}{eMeta && eMeta.provenanceUnverified && <UnverifiedBadge />}</div>
          {/* D3 tri-state: only assert "discovered from ClickUp assignments" (a human
              provenance claim) when the flag actually resolved. Unverified says so. */}
          <div className="ph-affil">{eMeta && eMeta.isAutomated
            ? "Automated credit entity"
            : (eMeta && eMeta.provenanceUnverified
              ? `${affiliation(email)} · provenance unverified on this deployment`
              : `${affiliation(email)} · discovered from ClickUp assignments`)}</div>
          {/* One action, and it goes where the answer is. "Reach out" (a mailto) and
              "Star" (a local-only bookmark) both sat here looking like primary actions
              while neither told you anything about the work. The email itself stays —
              with its copy affordance — for anyone who does want to make contact. */}
          <div className="ph-contact">
            {email && <CopyChip email={email} />}
            <button className="btn btn-primary" onClick={viewContent}>▤ View their content</button>
          </div>
        </div>
        <div className="ph-count" title="Every piece of content attributed to this editor in the selected range — ClickUp tickets AND automated credits. The same number, and the same definition, as the Editors card's Total content.">
          <div className="phc-v">{data ? data.totals.content : (eMeta ? T.editorTotalCount(editorId) : "—")}</div>
          <div className="phc-l">Total content</div>
          <div className="ecs-scope">in range</div>
        </div>
      </div>
      {data && <CoverageStrip totals={data.totals} first={first} />}
    </div>
  );

  const back = <a className="backlink" onClick={() => navigate({ screen: "editors" })}>← All editors</a>;
  if (err) return <div className="page">{back}{header}<div className="empty-state"><div className="es-title">Couldn't load {first}'s posts</div><div className="es-sub">{err}</div></div></div>;
  if (!data) return <div className="page">{back}{header}<div className="empty-state"><div className="es-title">Loading {first}'s content…</div></div></div>;

  // Each tab renders the universe its own count names — the discipline this screen's stats
  // now follow. "Their content" is range-scoped (content-date axis, same as the header
  // stat and the Editors card); the two QUEUES stay all-time, because work that still
  // needs doing must not disappear when someone narrows the date filter.
  const rows = data.rows;
  const inRange = rows.filter((r) => r.in_range !== false);
  const needs = rows.filter((r) => r.status === "needs_link");
  // Hygiene: tickets at asset-expected statuses with no Drive link — the
  // matcher can't see (or credit) those creatives until one is added.
  const needsAsset = rows.filter((r) => r.needs_asset);
  // status is ALL-TIME; metrics/tiles/trajectory are scoped to the active window via in_window.
  const inWinLinked = rows.filter((r) => r.status === "linked" && r.in_window);
  const sums = inWinLinked.reduce((a, r) => ({
    views: a.views + (r.views || 0),
    reach: a.reach + (r.reach || 0), engagement: a.engagement + (r.engagement || 0),
  }), { views: 0, reach: 0, engagement: 0 });

  // Trajectory wants per-post {publishedAt(ms), impressions, views} — in-window posts only.
  const trajPosts = inWinLinked.filter((r) => r.published_at).map((r) => ({
    publishedAt: Date.parse(r.published_at), views: r.views || 0,
  }));

  // RANK ON VIEWS, EVERY FORMAT. This read `is_video ? views : impressions`, and
  // A.I.R.'s `impressions` is a mirror of views on LI/X and 0 elsewhere — so every
  // static post ranked at 0 and sorted to the bottom of an editor's work regardless
  // of how it actually performed. One metric: A.I.R.'s views.
  const rankVal = (r) => (r.status !== "linked" ? -1 : (r.views || 0));
  const sorters = {
    perf: (a, b) => rankVal(b) - rankVal(a),
    recent: (a, b) => (Date.parse(b.published_at) || 0) - (Date.parse(a.published_at) || 0),
    linked: (a, b) => (a.status === "linked" ? 0 : 1) - (b.status === "linked" ? 0 : 1),
  };
  const workRows = [...inRange].sort(sorters[sort] || sorters.perf);

  return (
    <div className="page">
      {back}
      {header}

      <div className="section-head"><div className="section-title">Performance <span className="st-count">linked content · active range</span></div></div>
      <div className="detail-metric-grid" style={{ gridTemplateColumns: "repeat(4,1fr)" }}>
        {/* ONE metric. These two tiles used to SWAP places based on
            `sums.impressions >= sums.views` — so the headline number changed
            identity between editors, and on any editor whose posts were mostly
            static it led with `impressions`, a column A.I.R. mirrors only on
            LI/X and leaves 0 elsewhere. The second tile is gone with it rather
            than left showing a structural zero beside the real figure. */}
        <MetricTile label="Views" info="views" value={fmtNum(sums.views)} sub={`from ${inWinLinked.length} linked in range`} accent="var(--cobalt)" big />
        <MetricTile label="Reach" info="reach" value={sums.reach ? fmtNum(sums.reach) : "—"} sub={`from ${inWinLinked.length} linked in range`} big />
        <MetricTile label="Engagement" info="engagement" value={sums.engagement ? fmtNum(sums.engagement) : "—"} sub={`from ${inWinLinked.length} linked in range`} big />
      </div>

      <Trajectory linkedPosts={trajPosts} />

      <div className="section-head" ref={contentRef}>
        <div className="pillgroup">
          <button className={"pill" + (tab === "work" ? " active" : "")} onClick={() => setTab("work")}
            title="Everything attributed to this editor in the selected date range.">Their content · {data.totals.content}</button>
          <button className={"pill" + (tab === "worklist" ? " active" : "")} onClick={() => setTab("worklist")}
            title="Live Link — has this work been matched to a published post? All-time on purpose: a ticket that still needs a link shouldn't vanish because the date range moved.">Needs a link · {data.totals.needs_link} <span className="ecs-scope">all-time</span></button>
          <button className={"pill" + (tab === "needsasset" ? " active" : "")} onClick={() => setTab("needsasset")}
            title="Asset link — can the matcher see its creative? Without a Drive asset the ticket can't be visually matched or credited. All-time, like the link worklist.">Needs asset link · {data.totals.needs_asset} <span className="ecs-scope">all-time</span></button>
        </div>
        {tab === "work" && (
          <div className="pillgroup">
            {[["perf", "Performance"], ["recent", "Recent"], ["linked", "Linked first"]].map(([v, l]) => (
              <button key={v} className={"pill" + (sort === v ? " active" : "")} onClick={() => setSort(v)}>{l}</button>
            ))}
          </div>
        )}
      </div>

      {tab === "work"
        ? <WorkTable rows={workRows} navigate={navigate} />
        : tab === "needsasset"
        ? <NeedsAssetList rows={needsAsset} name={first} />
        : <Worklist rows={needs} name={first} workStatus={(route && route.workStatus) || "all"}
            onWorkStatus={(v) => navigate({ ...route, workStatus: v === "all" ? null : v }, { keepScroll: true })} />}
    </div>
  );
}

/* The asset-link hygiene list: tickets at statuses where the asset should exist
   (ready to post / complete) but no Drive link points the matcher at it. Each
   row opens its ClickUp ticket — paste the Final Asset Link there and the next
   sync picks it up. The assignee requirement guarantees every one of these has
   an editor to nudge. */
function NeedsAssetList({ rows, name }) {
  return (
    <div className="card">
      <div style={{ padding: "16px 18px", borderBottom: "1px solid var(--line)" }}>
        <div style={{ fontWeight: 700, fontSize: 14 }}>
          Needs an asset link — {rows.length} item{rows.length === 1 ? "" : "s"}
        </div>
        <div style={{ fontSize: 12.5, color: "var(--ink-2)", marginTop: 3 }}>
          These tickets are far enough along that the asset exists — but no Drive link points the
          matcher at it, so the creative can't be visually matched or credited. Paste the Final
          Asset Link in ClickUp; the next sync picks it up.
        </div>
      </div>
      {rows.length ? rows.map((r) => (
        <div key={r.content_id} className="worklist-item">
          <div className="monogram monogram-soft" style={{ width: 34, height: 34, fontSize: 13, flex: "0 0 auto" }}>▦</div>
          <div style={{ flex: 1, minWidth: 0 }}>
            <div style={{ fontWeight: 600, fontSize: 13.5, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>{r.title || r.post_display_title || r.content_id}</div>
            <div className="handle-meta">no Drive asset linked{r.status === "linked" ? " · already live-linked to a post" : ""}</div>
          </div>
          {r.clickup_status && <span className={"statuschip statuschip-" + r.clickup_status.replace(/\s+/g, "-")} title="ClickUp pipeline status">{r.clickup_status}</span>}
          {safeHref(r.clickup_url)
            ? <a className="btn btn-primary" style={{ padding: "7px 13px", fontSize: 12.5 }} href={safeHref(r.clickup_url)} target="_blank" rel="noreferrer">Open ticket ↗</a>
            : <span className="metric-dim" style={{ fontSize: 12 }}>no ticket link</span>}
        </div>
      )) : (
        <div className="empty-state"><div className="es-title" style={{ color: "var(--green)" }}>All assets linked ✓</div><div className="es-sub">Every far-enough-along ticket {name} is credited on has a Drive asset the matcher can see.</div></div>
      )}
    </div>
  );
}

function CoverageStrip({ totals, first }) {
  // ONE grain, ONE date axis: completed tickets carrying a matched Live Link / completed
  // tickets, both scoped to the selected range on the content-date axis — the SAME
  // definition the Editors card's bar uses, so the two screens read identically for the
  // same editor at every range. completed_linked is a strict subset of completed
  // server-side; the ?? fallback keeps the strip sane against an older API payload.
  const completed = totals.completed != null ? totals.completed : totals.content;
  const linkedCompleted = totals.completed_linked != null ? totals.completed_linked : Math.min(totals.linked, completed);
  const full = completed > 0 && linkedCompleted >= completed;
  const missing = Math.max(0, completed - linkedCompleted);
  // No completed tickets in range: an empty bar reads as 0% failure when the honest
  // answer is that there is nothing to measure. Mirrors the card's empty case.
  if (!completed) {
    return (
      <div style={{ padding: "0 28px 24px" }}>
        <div className="invest-banner">
          <div className="ib-text">
            <div className="ib-title">No completed tickets in this range</div>
            <div className="ib-sub">
              ClickUp coverage needs completed tickets to measure — only a completed ticket can
              carry a Live Link. {first} has none dated inside the selected range
              {totals.content ? `, though ${totals.content} piece(s) of their content fall in it.` : "."}
            </div>
          </div>
        </div>
      </div>
    );
  }
  const notes = [
    totals.unstatused ? `${totals.unstatused} item(s) carry no ClickUp status yet — excluded from the completed count.` : null,
    totals.linked_not_complete ? `${totals.linked_not_complete} linked item(s) aren't marked complete in ClickUp — counted when their ticket completes.` : null,
  ].filter(Boolean).join(" ");
  return (
    <div style={{ padding: "0 28px 24px" }}>
      <div className={"invest-banner" + (full ? " success" : "")}>
        <div className="ib-text">
          {full ? (
            <>
              <div className="ib-title" style={{ color: "var(--green)" }}>Every completed item is linked ✓</div>
              <div className="ib-sub" title={notes || undefined}>All {completed} of {first}'s completed items in this range have metrics flowing.{notes ? " ⓘ" : ""}</div>
            </>
          ) : (
            <>
              <div className="ib-title">ClickUp coverage: {linkedCompleted} of {completed} completed items in range</div>
              <div className="ib-sub" title={notes || undefined}>{missing} of {first}'s completed items in this range still need a Live Link (only completed tickets can carry one).{totals.fallback ? ` ${totals.fallback} credit(s) recovered via the asset-drop fallback.` : ""}{notes ? " ⓘ" : ""}</div>
            </>
          )}
          <div style={{ marginTop: 12, maxWidth: 460 }}>
            <CoverageBar linked={Math.min(linkedCompleted, completed)} total={completed} showLabel={false} height={9} />
          </div>
        </div>
      </div>
    </div>
  );
}

// The work-table: every credited item, linked AND unlinked, shown honestly.
function WorkTable({ rows, navigate }) {
  const T = window.TRACKER;
  if (!rows.length) return <div className="card"><div className="empty-state"><div className="es-title">No credited content in this range</div><div className="es-sub">Widen the date range or clear a filter.</div></div></div>;
  return (
    // SCROLLS, never clips. `.card` sets no overflow, and this table's min-content
    // is ~950px (7 columns, and the Status cell stacks up to 4 nowrap chips). On a
    // narrow window the rows spilled OUTSIDE the card's rounded border and were cut
    // at the page edge with no way to reach them. The Weekly Posting card does this
    // correctly; this one was missed.
    <div className="card" style={{ overflowX: "auto" }}>
      <table className="tracker-table">
        <thead>
          <tr>
            <th className="l">Content</th><th className="l">Format</th>
            {/* ONE metric. Impressions and Reach are gone: A.I.R. does not populate
                either on Facebook, Instagram, TikTok or YouTube, so they rendered an
                em-dash on nearly every row — the same removal TrackerRow already made
                on the Overview table. `views` is A.I.R.'s one reach metric. */}
            <th>Views<MetricInfo metric="views" label="Views" /></th>
            <th className="l">Status</th><th className="l">Source</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => {
            const linked = r.status === "linked";
            // status is all-time; metrics show only when the matched post is in the active window.
            const showM = linked && r.in_window;
            const outOfRange = linked && !r.in_window;
            return (
              <tr key={r.content_id + ":" + (r.post_id || "x")}
                  onClick={() => linked && navigate({ screen: "detail", postId: r.post_id })}
                  style={{ cursor: linked ? "pointer" : "default" }}>
                <td className="l" style={{ minWidth: 240, maxWidth: 340 }}>
                  <div className="handle-cell">
                    {linked ? <PlatformIcon platform={r.platform} />
                            : <div className="monogram monogram-soft" style={{ width: 30, height: 30, fontSize: 12, flex: "0 0 auto" }}>◷</div>}
                    <div style={{ minWidth: 0 }}>
                      {/* ticket title first (the human name); a title-less row falls
                          back to the matched post's cleaned caption, then the id */}
                      <div className="handle-name tt-title" title={r.title || undefined}>{r.title || r.post_display_title || r.content_id}</div>
                      <div className="handle-meta">{linked ? `${(T.PLATFORMS[r.platform] || {}).name || r.platform} · @${r.handle} · ${fmtET(r.published_at)}${outOfRange ? " · outside range" : ""}` : "ClickUp ticket — no matched post"}</div>
                    </div>
                  </div>
                </td>
                <td className="l">{linked ? <FormatTag format={r.post_format} /> : <span className="metric-dim">—</span>}</td>
                <td className={showM ? "metric-strong" : "metric-dim"}>{showM ? <ViewsCell views={r.views} /> : "·"}</td>
                <td className="l">
                  <span className={"linkchip " + (linked ? "linked" : "unlinked")} title={outOfRange ? "Published outside the active date range — metrics hidden" : undefined}>{linked ? "● linked" : "○ needs link"}</span>
                  {!linked && r.clickup_status && <span className={"statuschip statuschip-" + r.clickup_status.replace(/\s+/g, "-")} title="ClickUp pipeline status — keep it current in ClickUp">{r.clickup_status}</span>}
                  {r.via_comment && <span className="conf-low" style={{ marginLeft: 6 }} title="Live Link scraped from a ClickUp comment — lower confidence than the structured field">via comment</span>}
                  {r.needs_asset && <span className="conf-low" style={{ marginLeft: 6 }} title="Asset link — can the matcher see its creative? This ticket is far enough along that the asset exists, but no Drive link points at it.">no asset</span>}
                </td>
                <td className="l">
                  {linked
                    ? (safeHref(r.permalink) ? <a className="open-link" href={safeHref(r.permalink)} target="_blank" rel="noreferrer" onClick={(e) => e.stopPropagation()}>open post ↗</a> : <span className="metric-dim">—</span>)
                    : (safeHref(r.clickup_url) ? <a className="editor-link" style={{ fontSize: 12.5 }} href={safeHref(r.clickup_url)} target="_blank" rel="noreferrer" onClick={(e) => e.stopPropagation()}>open ticket ↗</a> : <span className="metric-dim">—</span>)}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

/* Trajectory — self-relative and celebratory, never editor-vs-editor. ONE visual
   language on every profile: the Milestones card row always renders; the smoothed
   trend line joins BENEATH it once there are ~5 weekly points (a bonus for dense
   profiles, not a different mode — rich profiles looked like an older design when
   the cards only appeared on sparse ones). */
const fmtDayShort = (ms) => new Date(ms).toLocaleDateString("en-US", { month: "short", day: "numeric" });

function Milestones({ linkedPosts, metricName, hasLine }) {
  const sorted = [...linkedPosts].sort((a, b) => a.publishedAt - b.publishedAt);
  const first = sorted[0] || null;
  const latest = sorted[sorted.length - 1] || null;
  const best = sorted.reduce((m, p) => {
    const v = p.views;
    return !m || v > m.v ? { v, p } : m;
  }, null);
  const total = sorted.reduce((s, p) => s + (p.views || 0), 0);
  const cards = [
    first && { glyph: "🏁", v: fmtDayShort(first.publishedAt), l: "First linked post" },
    best && best.v > 0 && { glyph: "⭐", v: fmtNum(best.v) + " " + metricName, l: "Personal best — one post" },
    sorted.length > 1 && { glyph: "🧱", v: String(sorted.length), l: "Posts linked so far" },
    total > 0 && sorted.length > 1 && { glyph: "📣", v: fmtNum(total) + " " + metricName, l: "Across all linked work" },
    latest && sorted.length > 1 && { glyph: "🕑", v: fmtDayShort(latest.publishedAt), l: "Most recent linked post" },
  ].filter(Boolean).slice(0, 4);
  return (
    <div className="card" style={{ padding: "22px 24px", marginTop: 18 }}>
      <div className="section-title" style={{ fontSize: 16, marginBottom: 4 }}>Milestones</div>
      <div style={{ fontSize: 12.5, color: "var(--ink-3)" }}>
        {sorted.length === 0
          ? "Milestones appear the moment the first post is linked — they're all ahead."
          : hasLine
            ? "The wins so far — with the week-by-week trend below."
            : "The trend line joins once there's about five weeks of linked work — until then, the wins speak for themselves."}
      </div>
      {cards.length > 0 && (
        <div className="ms-grid">
          {cards.map((c, i) => (
            <div key={i} className="ms-card">
              <span className="ms-glyph" aria-hidden="true">{c.glyph}</span>
              <div className="ms-v">{c.v}</div>
              <div className="ms-l">{c.l}</div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function Trajectory({ linkedPosts }) {
  const T = window.TRACKER;
  const metricName = "views";
  // Bucket weeks FIRST — the line only earns its place with ~5 weekly points.
  const weeks = {};
  linkedPosts.forEach((p) => {
    const wk = Math.floor((T.NOW - p.publishedAt) / (7 * T.DAY));
    weeks[wk] = (weeks[wk] || 0) + (p.views || 0);
  });
  const keys = Object.keys(weeks).map(Number).sort((a, b) => b - a).slice(0, 8).reverse();
  const hasLine = keys.length >= 5;
  // Milestones render on EVERY profile; the line is a bonus beneath, never a mode.
  const milestones = <Milestones linkedPosts={linkedPosts}
    metricName={metricName} hasLine={hasLine} />;
  if (!hasLine) return milestones;

  const vals = keys.map((k) => weeks[k]);
  const max = Math.max(...vals, 1);
  const bestIdx = vals.indexOf(Math.max(...vals));
  const W = 760, H = 120, pad = 8;
  const pts = vals.map((v, i) => {
    const x = pad + (i / Math.max(vals.length - 1, 1)) * (W - pad * 2);
    const y = H - pad - (v / max) * (H - pad * 2);
    return [x, y];
  });
  // gentle smoothing: quadratic curves through segment midpoints
  let path = `M${pts[0][0].toFixed(1)} ${pts[0][1].toFixed(1)}`;
  for (let i = 1; i < pts.length; i++) {
    const mx = ((pts[i - 1][0] + pts[i][0]) / 2).toFixed(1);
    const my = ((pts[i - 1][1] + pts[i][1]) / 2).toFixed(1);
    path += ` Q${pts[i - 1][0].toFixed(1)} ${pts[i - 1][1].toFixed(1)} ${mx} ${my}`;
  }
  path += ` L${pts[pts.length - 1][0].toFixed(1)} ${pts[pts.length - 1][1].toFixed(1)}`;
  const area = path + ` L${pts[pts.length - 1][0].toFixed(1)} ${H} L${pts[0][0].toFixed(1)} ${H} Z`;
  return (
    <>
    {milestones}
    <div className="card" style={{ padding: "22px 24px", marginTop: 18 }}>
      <div className="section-title" style={{ fontSize: 16, marginBottom: 4 }}>
        Trajectory <span className="pb-pill" title={`Best week so far: ${fmtNum(vals[bestIdx])} ${metricName}`}>best week: {fmtNum(vals[bestIdx])}</span>
      </div>
      <div style={{ fontSize: 12.5, color: "var(--ink-3)", marginBottom: 12 }}>
        Views on your linked work, week by week.
      </div>
      <svg viewBox={`0 0 ${W} ${H}`} width="100%" height={H} preserveAspectRatio="none">
        <defs>
          <linearGradient id="trajg" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stopColor="var(--cobalt)" stopOpacity="0.18" />
            <stop offset="1" stopColor="var(--cobalt)" stopOpacity="0" />
          </linearGradient>
        </defs>
        <path d={area} fill="url(#trajg)" />
        <path d={path} fill="none" stroke="var(--cobalt)" strokeWidth="2.5" strokeLinejoin="round" strokeLinecap="round" />
        {pts.map((p, i) => (
          <circle key={i} cx={p[0]} cy={p[1]} r={i === bestIdx ? 4.5 : 3.5} fill={i === bestIdx ? "var(--amber)" : "#fff"}
            stroke="var(--cobalt)" strokeWidth="2">
            <title>{i === bestIdx ? "Best week yet" : ""}</title>
          </circle>
        ))}
      </svg>
    </div>
    </>
  );
}

// The worklist: credited items that need a Live Link, each deep-linking to its
// ClickUp ticket. "no Live Link" vs "Live Link present, not matched" is shown honestly.
// Filterable by ClickUp pipeline status; the selection is shareable via the URL
// hash (&ws=…). Complete-with-no-link = published work missing attribution.
const WL_STATUSES = ["standby", "in progress", "ready to post", "complete"];

function Worklist({ rows, name, workStatus = "all", onWorkStatus }) {
  const [opened, setOpened] = useState(new Set());
  const unopened = rows.filter((r) => !opened.has(r.content_id));
  const counts = unopened.reduce((a, r) => {
    if (r.clickup_status) a[r.clickup_status] = (a[r.clickup_status] || 0) + 1;
    return a;
  }, {});
  const list = workStatus === "all" ? unopened : unopened.filter((r) => r.clickup_status === workStatus);
  return (
    <div className="card">
      <div style={{ padding: "16px 18px", borderBottom: "1px solid var(--line)", display: "flex", alignItems: "center", gap: 12 }}>
        <div style={{ flex: 1 }}>
          <div style={{ fontWeight: 700, fontSize: 14 }}>
            Needs a link — {workStatus === "all"
              ? `${list.length} item${list.length === 1 ? "" : "s"}`
              : `${list.length} of ${unopened.length} (${workStatus})`}
          </div>
          <div style={{ fontSize: 12.5, color: "var(--ink-2)", marginTop: 3 }}>Each opens its ClickUp ticket — paste the Live Link there and metrics light up next sync.</div>
        </div>
        {opened.size > 0 && <span className="wl-suggest">{opened.size} opened</span>}
      </div>
      {onWorkStatus && (
        <div className="ws-chips">
          <button className={"ws-chip" + (workStatus === "all" ? " active" : "")}
            onClick={() => onWorkStatus("all")}>all · {unopened.length}</button>
          {WL_STATUSES.map((s) => (
            <button key={s}
              className={"ws-chip ws-chip-" + s.replace(/\s+/g, "-") + (workStatus === s ? " active" : "")}
              onClick={() => onWorkStatus(s)}
              title={s === "complete"
                ? "Complete tickets with no Live Link are published work missing attribution — the highest-value links to add."
                : "Filter by ClickUp pipeline status"}>
              {s} · {counts[s] || 0}
              {s === "complete" && <span className="ws-hint">start here</span>}
            </button>
          ))}
        </div>
      )}
      {list.length ? list.map((r) => (
        <div key={r.content_id} className="worklist-item">
          <div className="monogram monogram-soft" style={{ width: 34, height: 34, fontSize: 13, flex: "0 0 auto" }}>◷</div>
          <div style={{ flex: 1, minWidth: 0 }}>
            <div style={{ fontWeight: 600, fontSize: 13.5, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>{r.title || r.content_id}</div>
            <div className="handle-meta">
              {r.attribution_method === "asset_provider_fallback" && <span className="conf-low" style={{ marginRight: 6 }}>via asset drop</span>}
              {r.has_live_link ? "Live Link present — not matched to a post" : "no Live Link yet"}
            </div>
          </div>
          <span className="linkchip unlinked">{r.has_live_link ? "not matched" : "no Live Link"}</span>
          {r.clickup_status && <span className={"statuschip statuschip-" + r.clickup_status.replace(/\s+/g, "-")} title="ClickUp pipeline status">{r.clickup_status}</span>}
          {safeHref(r.clickup_url)
            ? <a className="btn btn-primary" style={{ padding: "7px 13px", fontSize: 12.5 }} href={safeHref(r.clickup_url)} target="_blank" rel="noreferrer" onClick={() => setOpened(new Set([...opened, r.content_id]))}>Open ticket ↗</a>
            : <span className="metric-dim" style={{ fontSize: 12 }}>no ticket link</span>}
        </div>
      )) : workStatus !== "all" && unopened.length ? (
        <div className="empty-state"><div className="es-title">No "{workStatus}" items need a link</div><div className="es-sub">Pick another status — or all — to see the rest of {name}'s queue.</div></div>
      ) : (
        <div className="empty-state"><div className="es-title" style={{ color: "var(--green)" }}>All caught up ✓</div><div className="es-sub">Every item {name} is credited on is linked to a post. Nice.</div></div>
      )}
    </div>
  );
}

/* ===================== CONTENT DETAIL ===================== */
function DetailScreen({ postId }) {
  const { navigate } = window.useApp();
  const T = window.TRACKER;
  const [data, setData] = useState(null);
  const [err, setErr] = useState(null);

  // The list endpoints carry no per-post attribution; the FULL picture (current +
  // historical metrics, content, drive link, editor credits) is only on /api/post/{id}.
  useEffect(() => {
    let alive = true;
    setData(null); setErr(null);
    T.fetchPost(postId).then((d) => { if (alive) setData(d); }).catch((e) => { if (alive) setErr(e.message); });
    return () => { alive = false; };
  }, [postId]);

  const Back = () => <a className="backlink" onClick={() => navigate({ screen: "tracker" })}>← Back to tracker</a>;
  if (err) return <div className="page"><Back /><div className="empty-state"><div className="es-title">Couldn't load this post</div><div className="es-sub">{err}</div></div></div>;
  if (!data) return <div className="page"><Back /><div className="empty-state"><div className="es-title">Loading…</div></div></div>;

  const post = data.post;
  const cm = data.current_metrics || {};
  const content = data.content;
  // Editor: the shared assignee -> Ideator -> asset-drop -> Drive-owner resolution
  // (same as the Review Queue). `primary` drives the Contact row + reach-out CTA.
  const ec = data.editor_credit || null;
  const primary = (ec && ec.people[0]) || null;
  const F = T.FORMATS[post.post_format] || { label: post.post_format || "—", isVideo: !!post.is_video };
  const platName = (T.PLATFORMS[post.platform] || {}).name || post.platform;
  const handleLabel = post.handle ? "@" + post.handle : "—";
  const title = (content && content.title) || (post.handle ? "@" + post.handle : "Untitled post");
  const isVideo = !!post.is_video;
  const { views, impressions, reach } = cm;
  const engagement = cm.engagements;
  const pubMs = post.published_at ? Date.parse(post.published_at) : null;
  // ENGAGEMENT RATE DENOMINATES ON VIEWS, FOR EVERY FORMAT. This read
  // `isVideo ? views : impressions`, and A.I.R.'s `impressions` is a MIRROR of
  // views on LI/X and 0 everywhere else (web/effective.py) -- so on a static
  // Facebook or Instagram post the denominator was 0, the `rateDen ?` guard
  // below went falsy, and the rate silently vanished from the tile.
  const rateDen = views;

  return (
    <div className="page">
      <Back />
      <div className="card" style={{ padding: "24px 28px", marginBottom: 18 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 14, flexWrap: "wrap" }}>
          <PlatformIcon platform={post.platform} size={40} />
          <div style={{ flex: 1 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 9, marginBottom: 5 }}>
              <FormatTag format={post.post_format} /><TierBadge tier={post.handle_type} />
              <span className={"linkchip " + (content ? "linked" : "unlinked")}>{content ? "● content linked" : "○ no linked content"}</span>
            </div>
            <div className="ph-name" style={{ fontSize: 24 }}>{title}</div>
            <div className="ph-affil">{handleLabel} · {platName}{pubMs ? " · published " + fmtDate(pubMs) : ""}</div>
          </div>
          {safeHref(post.permalink) && <a className="btn btn-primary" href={safeHref(post.permalink)} target="_blank">Open post ↗</a>}
        </div>
      </div>

      <div className="detail-grid">
        <div>
          <div className="section-title" style={{ fontSize: 16, marginBottom: 12 }}>Full metrics</div>
          <div className="detail-metric-grid">
            {/* ONE METRIC: A.I.R.'s `views`, shown for every format. This tile used
                to render "—" whenever `isVideo` was false, and sub-label the row
                "non-video → ranked by impressions" — a Pulse-era taxonomy A.I.R.
                retired. A.I.R. has one reach metric and it is `views`
                (web/effective.py; DATA-STANDARDS rule 2), so a static post's real
                figure was being hidden behind an em-dash and an explanation for a
                split that no longer exists. */}
            <MetricTile label="Views" info="views" value={fmtFull(views)} sub="ranking metric" accent="var(--cobalt)" />
            <MetricTile label="Reach" info="reach" value={fmtFull(reach)} />
            <MetricTile label="Engagement" info="engagement" value={fmtFull(engagement)} sub={rateDen ? pct((engagement || 0) / rateDen) + " rate" : ""} />
          </div>
          {data.history && data.history.length > 1 && (
            <div className="card" style={{ padding: "16px 18px", marginTop: 14 }}>
              <div className="section-title" style={{ fontSize: 14, marginBottom: 8 }}>History <span className="st-count">{data.history.length} snapshots</span></div>
              <table className="tracker-table">
                <thead><tr><th className="l">Captured</th><th>Views</th><th>Impressions</th><th>Reach</th></tr></thead>
                <tbody>
                  {data.history.map((hh, i) => (
                    <tr key={i}>{/* EXACT. This is a table of metric SNAPSHOTS — "Aug 14" rendered three
    captures on one day as three identical rows with different numbers and no
    way to order them. */}
              <td className="l tt-when">{fmtET(hh.captured_at)}</td><td>{fmtNum(hh.views)}</td><td>{fmtNum(hh.impressions)}</td><td>{fmtNum(hh.reach)}</td></tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
        <div className="card" style={{ padding: "18px 20px" }}>
          <div className="section-title" style={{ fontSize: 15, marginBottom: 6 }}>Attribution & source</div>
          <div className="kv-row"><span className="kv-k">Editor</span><span className="kv-v">
            {ec
              ? <>
                  {ec.people.map((p, i) => (
                    <React.Fragment key={i}>
                      {i > 0 && ", "}
                      {p.person_id
                        ? <a className="editor-link" onClick={() => navigate({ screen: "profile", editorId: p.person_id })}>{p.display_name}</a>
                        : <span>{p.display_name}</span>}
                    </React.Fragment>
                  ))}
                  <span className="kv-provenance" title={ec.tooltip}>{" · "}{ec.label}</span>
                </>
              : "Unattributed"}
          </span></div>
          {primary && primary.drive_email && <div className="kv-row"><span className="kv-k">Contact</span><span className="kv-v"><a className="editor-link" href={safeHref("mailto:" + primary.drive_email)}>{primary.drive_email}</a></span></div>}
          <div className="kv-row"><span className="kv-k">Handle</span><span className="kv-v">{handleLabel} <TierBadge tier={post.handle_type} /></span></div>
          <div className="kv-row"><span className="kv-k">Format</span><span className="kv-v">{F.label} {F.isVideo ? "(video)" : "(non-video)"}</span></div>
          {pubMs && <div className="kv-row"><span className="kv-k">Published</span><span className="kv-v">{new Date(pubMs).toLocaleDateString("en-US", { month: "long", day: "numeric", year: "numeric" })}</span></div>}
          {post.status && <div className="kv-row"><span className="kv-k">Status</span><span className="kv-v">{post.status}</span></div>}
          <div className="kv-row"><span className="kv-k">Permalink</span><span className="kv-v">{safeHref(post.permalink) ? <a className="editor-link" href={safeHref(post.permalink)} target="_blank">open ↗</a> : "—"}</span></div>
          <div className="kv-row"><span className="kv-k">Content</span><span className="kv-v">{content ? (content.title || content.content_id) : <span className="metric-dim">no linked content</span>}</span></div>
          <div className="kv-row"><span className="kv-k">Drive asset</span><span className="kv-v">{content && safeHref(content.drive_link) ? <a className="editor-link" href={safeHref(content.drive_link)} target="_blank" rel="noopener noreferrer">open in Drive ↗</a> : <span className="metric-dim">not linked</span>}</span></div>
          <div className="kv-row"><span className="kv-k">ClickUp ticket</span><span className="kv-v">{content && safeHref(content.clickup_task_url || content.clickup_url) ? <a className="editor-link" href={safeHref(content.clickup_task_url || content.clickup_url)} target="_blank" rel="noopener noreferrer">{content.clickup_task_id || "ticket"} ↗</a> : <span className="metric-dim">not linked</span>}</span></div>
          {primary && primary.drive_email && <a className="btn btn-primary" style={{ width: "100%", justifyContent: "center", marginTop: 14 }} href={safeHref("mailto:" + primary.drive_email + "?subject=Your edit — what worked?")}>✉ Reach out to {(primary.display_name || "editor").split(" ")[0]}</a>}
        </div>
      </div>
    </div>
  );
}

Object.assign(window, { EditorsScreen, ProfileScreen, DetailScreen });
