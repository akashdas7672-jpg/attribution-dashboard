/* ============================================================
   screens-events.jsx — Events: per-event clip tracking over the
   parent_events registry (read-only).

   The clip universe is content.top_level_parent (walked parent
   chain), so stub-/bucket-nested clips count under their event.
   Metric columns are "published & linked only" — a clip counts
   views only when its Live Link matched a metric-bearing post —
   and every number renders with its coverage denominator (never
   silently partial: "—" when nothing reported, "≥" on a partial
   floor). Upcoming clip-less events render honestly as
   "upcoming · no clips yet".
   ============================================================ */
const { useState, useEffect, useMemo } = React;

const EV_ORIGINS = [
  ["larry", "Larry", "Larry-generated clips ([Larry Clip] tickets / LarryAlt creator)"],
  ["clickbot", "Bot", "ClickBot-spawned typed packs and automation tickets"],
  ["human", "Human", "Human-created tickets"],
  ["unknown", "?", "Rows ingested before creator capture — heals on the next sync"],
];

function EvStatusChip({ status }) {
  if (!status) return null;
  return (
    <span className={"statuschip statuschip-" + String(status).replace(/\s+/g, "-")}
      title="ClickUp status of the event parent">{status}</span>
  );
}

function EvOriginSplit({ by }) {
  const parts = EV_ORIGINS.filter(([k]) => (by[k] || 0) > 0);
  if (!parts.length) return <span className="metric-dim">—</span>;
  return (
    <span className="ev-origins">
      {parts.map(([k, label, tip]) => (
        <span key={k} className={"ev-origin ev-origin-" + k} title={tip}>
          {label} <b>{by[k]}</b>
        </span>
      ))}
    </span>
  );
}

/* Metric cell with the coverage discipline: NULL -> "—" (nothing reported),
   reported < matched posts -> "≥ n" (an honest floor), flagged -> tooltip. */
function EvMetric({ value, reported, matched, flagged }) {
  if (value == null) {
    return <td title="No matched post reported this metric."><span className="metric-dim">—</span></td>;
  }
  const partial = reported < matched;
  const notes = [];
  if (partial) notes.push(`reported on ${reported} of ${matched} matched posts — the true total is at least this`);
  if (flagged) notes.push(`${flagged} static post(s) report impressions in place of views`);
  return (
    <td title={notes.join("; ") || undefined} style={notes.length ? { cursor: "help" } : undefined}>
      <b>{partial ? "≥ " : ""}{fmtNum(value)}</b>
    </td>
  );
}

function EvFunnel({ clips, upcoming }) {
  if (!clips.total) {
    return <span className="ev-noclips">{upcoming ? "upcoming · no clips yet" : "no clips"}</span>;
  }
  return (
    <span className="ev-funnel"
      title={`${clips.total} clip tickets under this event · ${clips.published} carry a Live Link (published) · ${clips.with_metrics} matched a metric-bearing post`}>
      <b>{clips.total}</b> <small>clips</small>
      <span className="ev-fun-sep">→</span>{clips.published} <small>pub</small>
      <span className="ev-fun-sep">→</span>{clips.with_metrics} <small>met</small>
    </span>
  );
}

/* Efficiency: tracked views per PUBLISHED clip. The numerator counts only the
   views the PUBLISHED clips' posts earned (the API's _basis dict), so the
   denominator describes exactly the population that produced the number.
   NULL-honest — a dash whenever no published clip's post reported views
   (never a fake 0); "≥" marks a partial numerator (some matched posts didn't
   report); the tooltip carries the exact numerator ÷ denominator. */
function EvEfficiency({ e }) {
  const v = e.metrics.views_per_published_clip;
  const b = e.metrics.views_per_published_clip_basis || {};
  if (v == null) {
    return (
      <td title="No views reported on the published clips' posts — a dash rather than a guess. (Views earned by unpublished clips stay in the Views column, never in this ratio.)">
        <span className="metric-dim">—</span>
      </td>
    );
  }
  const pub = e.clips.published;
  const partial = (b.views_reported || 0) < (b.posts_matched || 0);
  const notes = [
    `${fmtNum(b.views)} views on the published clips' posts ÷ ${pub} published clip${pub === 1 ? "" : "s"} (published & linked only)`,
  ];
  if (partial) notes.push(`views reported on ${b.views_reported} of ${b.posts_matched} matched posts — the true ratio is at least this`);
  return (
    <td title={notes.join("; ")} style={{ cursor: "help" }}>
      <b>{partial ? "≥ " : ""}{v === 0 ? "0" : fmtNum(v)}</b>
    </td>
  );
}

/* Funnel-state filters — pure client predicates over the rollup's own numbers
   (by_status comes from the API's clips CTE, so "standby" means the ClickUp
   status, not "unpublished"). Definitions mirror the SQL cross-checks in
   tests/web/test_events.py. */
const FUNNEL_STATES = [
  ["all", "All funnel states", () => true],
  ["standby", "Has standby clips", (e) => ((e.clips.by_status || {}).standby || 0) > 0],
  ["unpublished", "Nothing published yet", (e) => e.clips.total > 0 && e.clips.published === 0],
  ["fully", "Fully published", (e) => e.clips.total > 0 && e.clips.published === e.clips.total],
];

/* Sortable column headers come from lib.jsx (window.SortTh) — ONE implementation
   for every table. This screen's ordering is still SERVER-side; the header only
   reports which column is active and which way. */

/* ===================== CREATE PARENT EVENT ===================== */
/* The Events screen's one write — confirm-before-create, matching the Create
   Ticket flow: preview resolves the EXACT plan (composed name, target list,
   duplicate guard), the operator confirms, create writes + reads back + the
   registry mirror makes the event render below immediately ("upcoming · no
   clips yet"). When WRITE_ENABLED is off the context 403s and the card shows
   a muted note instead of a doomed form. */
function CreateEventCard({ onCreated }) {
  const T = window.TRACKER;
  const [ctx, setCtx] = useState(null);      // {list,...} | {off:true, reason}
  const [form, setForm] = useState({ event_date: "", event_name: "", footage_url: "" });
  const [plan, setPlan] = useState(null);
  const [result, setResult] = useState(null);
  const [err, setErr] = useState(null);
  const [phase, setPhase] = useState("idle"); // idle|previewing|previewed|creating|done
  const [ctxTry, setCtxTry] = useState(0);
  // Monotonic sequence: every edit/new preview bumps it, and a preview response
  // lands only if it is still the newest — a stale in-flight response can never
  // re-arm the confirm step with a plan that no longer matches the form.
  const seq = React.useRef(0);

  useEffect(() => {
    let live = true;
    T.eventCreateContext().then((c) => live && setCtx(c))
      .catch((e) => {
        if (!live) return;
        // Only a 403 means writes are OFF; anything else is "couldn't reach".
        const disabled = /^403\b/.test(e.message || "");
        setCtx(disabled ? { off: true, reason: e.message }
                        : { unreachable: true, reason: e.message });
      });
    return () => { live = false; };
  }, [ctxTry]); // eslint-disable-line react-hooks/exhaustive-deps

  // Any edit invalidates a prior preview — you confirm the exact plan written.
  const patch = (p) => {
    if (phase === "creating") return;         // locked while the write is in flight
    seq.current++;
    setForm((f) => ({ ...f, ...p })); setPlan(null); setErr(null); setPhase("idle");
  };

  const doPreview = async () => {
    const tok = ++seq.current;
    setErr(null); setPhase("previewing");
    try {
      const p = await T.eventCreatePreview(form);
      if (tok !== seq.current) return;        // stale — the form moved on
      setPlan(p); setPhase("previewed");
    } catch (e) {
      if (tok !== seq.current) return;
      setErr(e.message); setPhase("idle");
    }
  };
  const doCreate = async () => {
    if (phase === "creating") return;         // no double-submit
    setErr(null); setPhase("creating");
    try {
      const r = await T.eventCreate(form);
      setResult(r); setPhase("done");
      if (onCreated) onCreated();           // the mirror row renders immediately
    } catch (e) {
      // 422 carries the re-resolved plan (e.g. a duplicate created meanwhile).
      if (e.detail && e.detail.resolution) setPlan(e.detail.resolution);
      setErr(e.message); setPhase("previewed");
    }
  };
  const reset = () => { seq.current++; setForm({ event_date: "", event_name: "", footage_url: "" }); setPlan(null); setResult(null); setErr(null); setPhase("idle"); };

  if (!ctx) return null;
  if (ctx.off || ctx.unreachable) {
    return (
      <div className="card ev-create" style={{ alignSelf: "flex-start" }}>
        <div className="metric-dim" style={{ fontSize: 12.5 }} title={ctx.reason}>
          {ctx.off ? "Event creation is disabled on this deployment."
                   : "Couldn't reach the event-create API."}
        </div>
        {ctx.unreachable && (
          <button className="btn btn-ghost reg-mini-btn" style={{ marginTop: 6 }}
            onClick={() => { setCtx(null); setCtxTry((n) => n + 1); }}>Retry</button>
        )}
      </div>
    );
  }

  const composed = form.event_date && form.event_name.trim()
    ? `${form.event_date} | ${form.event_name.trim()}` : null;

  if (phase === "done" && result) {
    const v = result.verification || {};
    return (
      <div className="card ev-create" style={{ alignSelf: "flex-start" }}>
        <div className="ev-create-title">Event created</div>
        <div style={{ fontSize: 13, margin: "6px 0" }}>
          <a href={safeHref(result.task_url || "#")} target="_blank" rel="noreferrer"><b>{result.name}</b></a>
        </div>
        {v.verified
          ? <div className="ev-create-ok">✓ Read back from ClickUp — name, detector{form.footage_url ? ", footage link" : ""} verified.</div>
          : <div className="ev-create-warn">⚠ ClickUp accepted the create but the read-back
              didn't verify{v.error ? ` (${v.error})` : ""}{v.checks ? ` — checks: ${Object.entries(v.checks).map(([k, ok]) => `${k} ${ok ? "✓" : "✗"}`).join(", ")}` : ""}. Check the ticket in ClickUp.</div>}
        <div style={{ fontSize: 12, color: "var(--ink-2)", marginTop: 4 }}>
          {result.mirrored
            ? <>Mirrored into the local registry — it's in the <b>Live era</b> list below (clear any search/filters if it's hidden).</>
            : <>Local registry mirror failed — the event appears after the next sync.</>}
        </div>
        <button className="btn btn-ghost reg-mini-btn" style={{ marginTop: 8 }} onClick={reset}>Create another</button>
      </div>
    );
  }

  return (
    <div className="card ev-create" style={{ alignSelf: "flex-start" }}>
      <div className="ev-create-title">Create Parent Event</div>
      <div className="ev-create-fields">
        <label className="drange-field"><span>Date</span>
          <input type="date" value={form.event_date} disabled={phase === "creating"}
            onChange={(e) => patch({ event_date: e.target.value })} />
        </label>
        <label className="drange-field"><span>Event name</span>
          <input type="text" placeholder="e.g. Ed Mylett" value={form.event_name} disabled={phase === "creating"}
            onChange={(e) => patch({ event_name: e.target.value })} />
          <small style={{ color: "var(--ink-3)", lineHeight: 1.4 }}>
            Ask FounderHQ episodes are events too — name it “Ask FounderHQ Ep 250” with the date the
            clipping run happens (not the original air date, which the detector would file as archive).
          </small>
        </label>
        <label className="drange-field"><span>Footage link <small style={{ color: "var(--ink-3)" }}>(optional Drive URL)</small></span>
          <input type="text" placeholder="https://drive.google.com/…" value={form.footage_url} disabled={phase === "creating"}
            onChange={(e) => patch({ footage_url: e.target.value })} />
        </label>
      </div>
      {composed && (
        <div className="ev-create-composed" title="The exact ClickUp task name — composed for you, so the event detector always recognizes it.">
          <code>{composed}</code>
        </div>
      )}
      {plan && phase !== "idle" && (
        <div className="ev-create-plan">
          <div style={{ fontWeight: 700, fontSize: 12.5, marginBottom: 4 }}>Will create in ClickUp → {plan.list.name} ({plan.list.id})</div>
          <div style={{ fontSize: 12.5 }}>Task: <code>{plan.name || "—"}</code> · top-level · era <b>{plan.era}</b></div>
          <div style={{ fontSize: 12.5 }}>Footage: {plan.footage_link ? <>sets <b>{plan.footage_field}</b></> : <span className="metric-dim">none</span>}</div>
          {(plan.errors || []).map((e, i) => <div key={i} className="ev-create-err">✗ {e}</div>)}
          {(plan.warnings || []).map((w, i) => <div key={i} className="ev-create-warn">⚠ {w}</div>)}
        </div>
      )}
      {err && <div className="ev-create-err" style={{ marginTop: 6 }}>{err}</div>}
      <div style={{ display: "flex", gap: 8, marginTop: 8 }}>
        {phase !== "previewed" && phase !== "creating"
          ? <button className="btn reg-mini-btn" disabled={!composed || phase === "previewing"} onClick={doPreview}>
              {phase === "previewing" ? "Resolving…" : "Preview…"}</button>
          : <>
              <button className="btn reg-mini-btn" disabled={!plan || !plan.ready || phase === "creating"} onClick={doCreate}
                title={plan && plan.ready ? "Writes the task to ClickUp exactly as shown." : "Resolve the blocking errors first."}>
                {phase === "creating" ? "Creating…" : "Create in ClickUp"}</button>
              <button className="btn btn-ghost reg-mini-btn" disabled={phase === "creating"}
                onClick={() => { seq.current++; setPlan(null); setPhase("idle"); }}>Back</button>
            </>}
      </div>
    </div>
  );
}

/* ---- per-event ClickUp status change — ONE event, explicit confirm ----
   Deliberately NOT optimistic: nothing re-renders from the value we asked for.
   The status shown after a write is `persisted` — what ClickUp handed back on
   the read-back — and a read-back that disagrees renders as a loud failure, not
   a success. There is no bulk form of this control by design: one event, one
   confirmation, one write. */
function EvStatusChange({ taskId, eventName, status, era, onChanged }) {
  const T = window.TRACKER;
  const [opts, setOpts] = useState(null);
  const [target, setTarget] = useState("");
  const [phase, setPhase] = useState("idle");  // idle | confirm | writing | done
  const [res, setRes] = useState(null);
  const [err, setErr] = useState(null);          // {msg, lines, ambiguous}
  // The status this control is reasoning about. Seeded from the registry row,
  // then replaced by whatever ClickUp actually reported after a write.
  const [current, setCurrent] = useState(status || null);

  useEffect(() => { setCurrent(status || null); }, [status]);
  useEffect(() => {
    let live = true;
    // ONLY a 403 means writes are off; anything else (503 missing ClickUp env,
    // 502 upstream, a network blip) is "couldn't reach" and must say so rather
    // than making the control vanish as if the feature didn't exist.
    T.eventStatusOptions()
      .then((o) => live && setOpts(o))
      .catch((e) => live && setOpts(
        String(e.message || "").startsWith("403") ? { off: true } : { unreachable: e.message }));
    return () => { live = false; };
  }, []);

  if (!opts) return null;
  if (opts.off) return null;                       // writes disabled — read-only mode
  if (opts.unreachable) {
    return (
      <div className="ev-statuschange">
        <span className="ev-sc-label">ClickUp status</span>
        <span className="ev-sc-now">{current
          ? <span className={"statuschip statuschip-" + String(current).replace(/\s+/g, "-")}>{current}</span>
          : <span className="metric-dim">unknown</span>}</span>
        <span className="ev-sc-err">Can't load the status list — {opts.unreachable}</span>
      </div>
    );
  }
  // Archive-era parents are refused server-side (they aren't filing targets), so
  // offering a picker that can only ever 422 would be a trap.
  if (era === "archive") return null;

  const statuses = (opts.statuses || []).map((s) => s.status);
  const others = statuses.filter((s) => (s || "").toLowerCase() !== (current || "").toLowerCase());

  const doWrite = async () => {
    if (phase === "writing") return;              // no double-submit
    setPhase("writing"); setErr(null);
    try {
      const r = await T.eventStatusChange(taskId, { to_status: target, from_status: current || "" });
      setRes(r); setPhase("done");
      // Back to the "Change to…" placeholder: the just-applied status drops out
      // of `others`, so leaving it selected would render an empty box.
      setTarget("");
      // Render ClickUp's OWN value, never the one we asked for.
      if (r.persisted) setCurrent(r.persisted);
      // Hand the row ClickUp's OWN value — only when the read-back confirmed it.
      if (r.verified && r.persisted && onChanged) onChanged(r.persisted);
      // A verified ClickUp write whose local mirror failed will REVERT on the
      // next refetch. Say so — silently reverting is the worst outcome.
      if (r.verified && r.changed && r.mirrored === false) {
        setErr({ msg: "Changed in ClickUp, but the local copy didn't update — " +
                      "this row may show the old status again until the next sync.",
                 lines: [], ambiguous: true });
      }
    } catch (e) {
      const d = e.detail || {};
      // THE recovery path: on a 409 the server tells us the real current
      // status. Adopt it, or the operator is stuck re-sending a from_status
      // the server has already refused and nothing but a sync can heal it.
      if (d.current) { setCurrent(d.current); if (onChanged) onChanged(d.current); }
      setErr({
        msg: e.message,
        // The server writes specific, actionable text in `errors` — show it.
        lines: Array.isArray(d.errors) ? d.errors : [],
        // A transport failure may have landed. Never claim "not changed".
        ambiguous: !e.status || e.status >= 500,
      });
      setTarget("");                              // so the same target can be re-picked
      setPhase("idle");
    }
  };

  return (
    <div className="ev-statuschange">
      <span className="ev-sc-label">ClickUp status</span>
      <span className="ev-sc-now">{current
        ? <span className={"statuschip statuschip-" + String(current).replace(/\s+/g, "-")}>{current}</span>
        : <span className="metric-dim">unknown</span>}</span>

      {phase !== "confirm" && phase !== "writing" && (
        <select className="sub-select ev-sc-pick" value={target}
          onChange={(e) => { setTarget(e.target.value); setRes(null); setErr(null);
                             setPhase(e.target.value ? "confirm" : "idle"); }}>
          <option value="">Change to…</option>
          {others.map((s) => <option key={s} value={s}>{s}</option>)}
        </select>
      )}

      {phase === "confirm" && (
        <span className="ev-sc-confirm">
          Change <b>{eventName}</b> from <b>{current || "unknown"}</b> to <b>{target}</b>?
          <button type="button" className="sub-link-btn sub-link-go" onClick={doWrite}>Yes, change it</button>
          <button type="button" className="sub-link-btn sub-link-cancel"
            onClick={() => { setPhase("idle"); setTarget(""); }}>Cancel</button>
        </span>
      )}

      {phase === "writing" && <span className="ev-sc-busy">Writing to ClickUp…</span>}

      {err && (
        <span className="ev-sc-err">
          <b>{err.ambiguous ? "Couldn't confirm." : "Not changed."}</b> {err.msg}
          {err.lines.map((l, i) => <span key={i} className="ev-sc-errline">{l}</span>)}
        </span>
      )}

      {phase === "done" && res && (
        res.verified
          ? <span className="ev-sc-ok">
              {res.changed
                ? <>Changed to <b>{res.persisted}</b> — read back from ClickUp.</>
                : <>Already <b>{res.persisted}</b> — nothing written.</>}
            </span>
          : <span className="ev-sc-err">
              <b>ClickUp did not confirm the change.</b> Asked for “{res.to}”, the
              read-back {res.persisted ? <>shows “{res.persisted}”</> : "did not come back"}
              {res.read_error ? ` (${res.read_error})` : ""}. Open the event in ClickUp and check.
            </span>
      )}
    </div>
  );
}

/* ---- per-event drawer: coverage strip + the clip list ---- */
function EventDrawer({ taskId, eventName, status, era, onChanged }) {
  const T = window.TRACKER;
  const [data, setData] = useState(null);
  const [err, setErr] = useState(null);
  useEffect(() => {
    let live = true;
    setData(null);
    T.eventDetail(taskId).then((d) => live && setData(d)).catch((e) => live && setErr(e.message));
    return () => { live = false; };
  }, [taskId]); // eslint-disable-line react-hooks/exhaustive-deps

  if (err) return <div className="reg-err" style={{ margin: 10 }}>{err}</div>;
  if (!data) return <div className="reg-drawer-empty">Loading clips…</div>;
  const e = data.event, m = e.metrics, cl = e.clips;
  return (
    <div className="reg-drawer">
      <EvStatusChange taskId={taskId} eventName={eventName || e.event_name || e.name}
        status={status || e.status} era={era || e.era} onChanged={onChanged} />
      <div className="ev-coverage">
        <b>{cl.total}</b> clips · <b>{cl.published}</b> published · <b>{cl.with_metrics}</b> with metrics
        <span className="ev-cov-sep">|</span>
        {e.posts.matched} post{e.posts.matched === 1 ? "" : "s"} matched
        {m.views != null && <> · {fmtNum(m.views)} tracked views</>}
        <span className="ev-cov-basis" title="Only clips whose Live Link matched a metric-bearing post contribute views/impressions — unpublished and unmatched clips count in the funnel, never in the metrics.">{m.basis}</span>
      </div>
      {!data.clips.length && <div className="reg-drawer-empty">No clip tickets under this event yet.</div>}
      {data.clips.length > 0 && (
        <table className="tracker-table ev-cliptable">
          <thead>
            <tr>
              <th className="l">Clip</th>
              <th className="l">Type</th>
              <th className="l">Status</th>
              <th className="l">Origin</th>
              <th className="l">Platforms</th>
              <th>Posts</th>
              <th>Views</th>
              <th>Impressions</th>
            </tr>
          </thead>
          <tbody>
            {data.clips.map((c) => (
              <tr key={c.task_id}>
                <td className="l ev-cliptitle" title={c.title || ""}>
                  {c.clickup_url
                    ? <a href={safeHref(c.clickup_url)} target="_blank" rel="noreferrer">{c.title || c.task_id}</a>
                    : (c.title || c.task_id)}
                </td>
                <td className="l">{c.type ? <span className="ev-type">{c.type}</span> : <span className="metric-dim">—</span>}</td>
                <td className="l">{c.status ? <span className={"statuschip statuschip-" + c.status.replace(/\s+/g, "-")}>{c.status}</span> : <span className="metric-dim">—</span>}</td>
                <td className="l"><span className={"ev-origin ev-origin-" + c.origin} title={c.created_by || ""}>{(EV_ORIGINS.find(([k]) => k === c.origin) || [null, c.origin])[1]}</span></td>
                <td className="l">{c.platforms.length ? c.platforms.map((p) => <PlatformIcon key={p} platform={p} size={15} />) : <span className="metric-dim">—</span>}</td>
                <td title={`${c.posts_published} published · ${c.posts_matched} matched a metric-bearing post`}>
                  {c.posts_published || c.posts_matched ? <>{c.posts_published} <small className="ev-dim">pub</small> · {c.posts_matched} <small className="ev-dim">met</small></> : <span className="metric-dim">—</span>}
                </td>
                <EvMetric value={c.views} reported={c.views_reported} matched={c.posts_matched} flagged={0} />
                <EvMetric value={c.impressions} reported={c.impressions_reported} matched={c.posts_matched} flagged={0} />
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

/* ===================== EVENTS ===================== */

// The /api/events rollup takes tens of seconds over the whole registry, and a
// static line for that long reads as a broken screen. The counter is measured
// wall-clock since this mounted — elapsed, never a predicted finish, because
// nothing here knows how long the query has left to run. Its own component so
// the tick re-renders these few nodes instead of the whole screen.
function EventsLoading() {
  const [secs, setSecs] = useState(0);
  useEffect(() => {
    const t0 = Date.now();
    const id = setInterval(() => setSecs(Math.floor((Date.now() - t0) / 1000)), 1000);
    return () => clearInterval(id);
  }, []);
  return (
    <div className="ev-loading">
      <div className="ev-loading-line" role="status">
        <span className="ev-loading-spin" aria-hidden="true" />
        Loading events…
        {secs ? <span className="ev-loading-secs" aria-hidden="true">{secs}s</span> : null}
      </div>
      <div className="ev-loading-sub">rolling every clip up through its parent chain — slow over the full registry</div>
    </div>
  );
}

function EventsScreen() {
  const T = window.TRACKER;
  const [data, setData] = useState(null);
  const [err, setErr] = useState(null);
  const [era, setEra] = useState("live");
  const [q, setQ] = useState("");
  const [withClipsOnly, setWithClipsOnly] = useState(false);
  const [funnelState, setFunnelState] = useState("all");
  // Server-side sort (deterministic tie-breaks live in web/events.py):
  // clicking a column sorts desc, clicking again flips to asc.
  const [sort, setSort] = useState({ key: "date", dir: "desc" });
  const [open, setOpen] = useState(null);       // task_id with the drawer open
  const [refresh, setRefresh] = useState(0);    // bumped after a create — the
                                                // mirror row shows without a sync
  const [statusFix, setStatusFix] = useState({});  // task_id -> ClickUp's read-back
                                                   // status after a confirmed change

  useEffect(() => {
    let live = true;
    // A refetch clears a prior error AND any status overrides — the server data
    // it is about to deliver supersedes them.
    setData(null); setOpen(null); setErr(null); setStatusFix({});
    T.events(era, sort.key, sort.dir).then((d) => live && setData(d)).catch((e) => live && setErr(e.message));
    return () => { live = false; };
  }, [era, sort.key, sort.dir, refresh]); // eslint-disable-line react-hooks/exhaustive-deps

  const clickSort = (k) => setSort((s) => window.VD_SORT.nextSort(s, k));

  const todayISO = new Date().toISOString().slice(0, 10);

  // A confirmed status change updates the row from ClickUp's OWN read-back
  // instead of refetching: a refetch would unmount the drawer mid-confirmation
  // and throw away the read-back result the operator needs to see. Not
  // optimistic — `statusFix` only ever holds a value ClickUp handed back.
  const events = ((data && data.events) || []).map(
    (e) => (statusFix[e.task_id] ? { ...e, status: statusFix[e.task_id] } : e));
  const ql = q.trim().toLowerCase();
  const statePred = (FUNNEL_STATES.find(([k]) => k === funnelState) || FUNNEL_STATES[0])[2];
  const rows = events.filter((e) => {
    if (withClipsOnly && !e.clips.total) return false;
    if (!statePred(e)) return false;
    if (!ql) return true;
    return (e.name || "").toLowerCase().includes(ql);
  });
  const totals = useMemo(() => rows.reduce((a, e) => ({
    withClips: a.withClips + (e.clips.total ? 1 : 0),
    clips: a.clips + e.clips.total,
    views: a.views + (e.metrics.views || 0),
  }), { withClips: 0, clips: 0, views: 0 }), [rows]);
  const archiveN = data && data.counts && data.counts.archive;

  const head = (
    <div className="page-head" style={{ flex: 1, minWidth: 0 }}>
      <div className="eyebrow">Per-event clip tracking</div>
      <h1 className="page-title">Events</h1>
      <p className="page-sub">Every <b>Parent Events</b> ticket named <code>YYYY-MM-DD | Name</code>, with its clip funnel (clips → published → with metrics), the Larry / ClickBot / human split, and tracked reach. Metric columns are <b>published &amp; linked only</b> — clips without a matched Live Link count in the funnel, never in the numbers. Clips roll up through the full parent chain, so pack-nested tickets land under their event.</p>
    </div>
  );

  // The header row (incl. the create card) renders in EVERY branch at the same
  // tree position, so the card — and a just-created event's verification state —
  // survives the refetch its own onCreated triggers.
  const headRow = (
    // WRAPS. The create card is a fixed 340px and does not shrink, so without
    // this the page heading's prose was crushed to one word per line below ~900px
    // instead of the card moving underneath it.
    <div style={{ display: "flex", gap: 18, alignItems: "flex-start", flexWrap: "wrap" }}>
      {head}
      <CreateEventCard onCreated={() => setRefresh((r) => r + 1)} />
    </div>
  );

  if (err) {
    return (
      <div className="page">{headRow}
        <div className="reg-err">Couldn't load events: {err}{" "}
          <button className="btn btn-ghost reg-mini-btn" onClick={() => setRefresh((r) => r + 1)}>Retry</button>
        </div>
      </div>
    );
  }
  if (!data) return <div className="page">{headRow}<EventsLoading /></div>;
  if (data.ready === false) {
    return (
      <div className="page">{headRow}
        <div className="cov-banner">The events registry hasn't been migrated on this database yet — it appears after the next deploy + sync (<code>python -m db.db</code>, then the ClickUp ingest). Nothing is broken; there's just nothing to show.</div>
      </div>
    );
  }

  return (
    <div className="page">
      {headRow}
      <div className="reg-controls">
        <input className="reg-search" placeholder="Search events…" value={q} onChange={(e) => setQ(e.target.value)} />
        <div className="pillgroup">
          <button className={"pill" + (era === "live" ? " active" : "")} onClick={() => setEra("live")}>Live era</button>
          <button className={"pill" + (era === "archive" ? " active" : "")} onClick={() => setEra("archive")}
            title={archiveN ? `${archiveN} archive-era events (pre-2026 bulk import)` : "The pre-2026 archive import hasn't been run on this database (ingest --include-archive)."}>
            Archive{archiveN ? ` (${archiveN})` : ""}
          </button>
          <button className={"pill" + (era === "all" ? " active" : "")} onClick={() => setEra("all")}>All</button>
        </div>
        <label className="reg-check"><input type="checkbox" checked={withClipsOnly} onChange={(e) => setWithClipsOnly(e.target.checked)} /> with clips only</label>
        <select className="pb-plat" value={funnelState} onChange={(e) => setFunnelState(e.target.value)}
          title='Funnel state: "has standby clips" = clip tickets still in the standby status; "nothing published yet" = clips exist, none carries a Live Link; "fully published" = every clip carries one.'>
          {FUNNEL_STATES.map(([k, label]) => <option key={k} value={k}>{label}</option>)}
        </select>
        <div className="ev-totals">
          {rows.length} events · {totals.withClips} with clips · {totals.clips} clips
          {totals.views > 0 && <> · {fmtNum(totals.views)} tracked views <span className="ev-cov-basis">published &amp; linked only</span></>}
        </div>
      </div>

      <div className="card" style={{ overflowX: "auto" }}>
        <table className="tracker-table ev-table">
          <thead>
            <tr>
              <SortTh k="date" className="l" sort={sort} onSort={clickSort}>Date</SortTh>
              <th className="l">Event</th>
              <SortTh k="funnel" className="l" sort={sort} onSort={clickSort}
                title="Sorts by clip count, then published, then with-metrics.">Clip funnel</SortTh>
              <SortTh k="origin" className="l" sort={sort} onSort={clickSort}
                title="Sorts by human-made clips, then Larry, then bot, then unknown.">By origin</SortTh>
              <SortTh k="views" sort={sort} onSort={clickSort}
                title='Effective views over matched posts only ("published & linked only"). Sorting keeps "—" rows last.'>Views</SortTh>
              <SortTh k="impressions" sort={sort} onSort={clickSort}
                title='Impressions over matched posts only ("published & linked only"). Sorting keeps "—" rows last.'>Impr.</SortTh>
              <SortTh k="efficiency" sort={sort} onSort={clickSort}
                title='Tracked views ÷ published clips ("published & linked only"). Sorting keeps "—" rows last.'>Views/clip</SortTh>
              <th className="l">Footage</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((e) => (
              <React.Fragment key={e.task_id}>
                <tr className="pb-row" onClick={() => setOpen(open === e.task_id ? null : e.task_id)}
                  title="Click for the clip list">
                  <td className="l ev-date">{e.event_date}</td>
                  <td className="l">
                    <span className="ev-name">{e.event_name || e.name}<EvStatusChip status={e.status} /><span className="pb-chev">{open === e.task_id ? "▾" : "▸"}</span></span>
                  </td>
                  <td className="l"><EvFunnel clips={e.clips} upcoming={e.event_date >= todayISO} /></td>
                  <td className="l"><EvOriginSplit by={e.clips.by_origin} /></td>
                  <EvMetric value={e.metrics.views} reported={e.metrics.views_reported}
                    matched={e.posts.matched} flagged={e.metrics.views_flagged_as_impressions} />
                  <EvMetric value={e.metrics.impressions} reported={e.metrics.impressions_reported}
                    matched={e.posts.matched} flagged={0} />
                  <EvEfficiency e={e} />
                  <td className="l" onClick={(ev) => ev.stopPropagation()}>
                    {e.footage_link
                      ? <a className="ev-footage" href={safeHref(e.footage_link)} target="_blank" rel="noreferrer"
                          title={`Footage folder (${e.footage_link_source || "link"})`}>folder ↗</a>
                      : <span className="metric-dim" title="No footage link found on the event parent (description or Parent Event Link field).">—</span>}
                  </td>
                </tr>
                {open === e.task_id && (
                  <tr><td colSpan={8} style={{ padding: 0 }}>
                    <EventDrawer taskId={e.task_id} eventName={e.event_name || e.name}
                      status={e.status} era={e.era}
                      onChanged={(persisted) => setStatusFix(
                        (m) => ({ ...m, [e.task_id]: persisted }))} />
                  </td></tr>
                )}
              </React.Fragment>
            ))}
          </tbody>
        </table>
        {!rows.length && <div className="empty-state"><div className="es-title">No events match</div><div className="es-sub">Clear a filter — or the registry is waiting on its first sync.</div></div>}
      </div>
    </div>
  );
}

Object.assign(window, { EventsScreen });
