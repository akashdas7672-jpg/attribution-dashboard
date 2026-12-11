/* ============================================================
   screens-registry.jsx — Channel Owners: the editable channels
   registry + effective-dated ownership.

   Semantics mirror the API exactly: ASSIGN closes the open range at
   (handover - 1 day) and opens a new one — history is never rewritten,
   so past attribution stays correct. Row-level edit/delete in the
   History drawer are CORRECTIONS (wrong seed / typo'd date), a separate
   deliberate act. Not date-scoped: the registry is current state +
   full timeline, not a windowed metric.
   ============================================================ */
const { useState, useEffect, useMemo } = React;

const todayISO = () => new Date().toISOString().slice(0, 10);

function OwnerChips({ owners }) {
  if (!owners || !owners.length) return <span className="reg-unowned">unowned</span>;
  return (
    <span className="reg-owners">
      {owners.map((o) => (
        <span key={o.ownership_id} className="reg-owner-chip" title={`since ${o.effective_from}${o.note ? " — " + o.note : ""}`}>
          <Monogram name={o.name} size={18} tone="ink" />
          <span>{o.name}</span>
          {!!o.is_automated && <AutomatedBadge />}
          <small>since {o.effective_from}</small>
        </span>
      ))}
      {owners.length > 1 && <span className="reg-shared" title="Several people own this channel at once — each gets full credit on the posting board.">shared ×{owners.length}</span>}
    </span>
  );
}

/* ---- Assign / reassign modal ---- */
function AssignModal({ ch, people, onClose, onDone }) {
  const [personId, setPersonId] = useState("");
  const [from, setFrom] = useState(todayISO());
  const [note, setNote] = useState("");
  const [additional, setAdditional] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState(null);
  const T = window.TRACKER;

  const submit = async () => {
    if (!personId) { setErr("Pick a person."); return; }
    setBusy(true); setErr(null);
    try {
      await T.registryAssign({ channel_id: ch.channel_id, person_id: personId, effective_from: from, note: note || null, additional });
      onDone();
    } catch (e) { setErr(e.message); setBusy(false); }
  };

  const hasOwner = (ch.owners || []).length > 0;
  return (
    <div className="reg-modal-back" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="reg-modal card">
        <div className="section-title" style={{ marginBottom: 4 }}>{hasOwner ? "Reassign" : "Assign"} · {ch.display_name}</div>
        <div className="reg-modal-sub">
          {hasOwner && !additional
            ? <>Current owner{ch.owners.length > 1 ? "s" : ""} keep{ch.owners.length > 1 ? "" : "s"} everything <b>before</b> the handover date; the new owner takes it from that day on. History is never rewritten.</>
            : <>Ownership starts on the effective date — posts before it stay unattributed (or with prior owners).</>}
        </div>
        <label className="reg-field"><span>Owner</span>
          <select value={personId} onChange={(e) => setPersonId(e.target.value)}>
            <option value="">— pick a person —</option>
            {people.filter((p) => p.active !== 0).map((p) => (
              <option key={p.person_id} value={p.person_id}>{p.name || p.person_id}{p.is_automated ? " (automated)" : ""}</option>
            ))}
          </select>
        </label>
        <label className="reg-field"><span>Effective from (handover date)</span>
          <input type="date" value={from} onChange={(e) => setFrom(e.target.value)} />
        </label>
        <label className="reg-field"><span>Note (optional)</span>
          <input type="text" value={note} placeholder="e.g. per priority list" onChange={(e) => setNote(e.target.value)} />
        </label>
        {hasOwner && (
          <label className="reg-check">
            <input type="checkbox" checked={additional} onChange={(e) => setAdditional(e.target.checked)} />
            Add as co-owner (keep current owner{ch.owners.length > 1 ? "s" : ""} open — shared channel)
          </label>
        )}
        {err && <div className="reg-err">{err}</div>}
        <div className="reg-modal-actions">
          <button className="btn btn-ghost" onClick={onClose}>Cancel</button>
          <button className="btn btn-primary" disabled={busy} onClick={submit}>{busy ? "Saving…" : hasOwner && !additional ? "Reassign" : "Assign"}</button>
        </div>
      </div>
    </div>
  );
}

/* ---- Add-channel form (inline card) ---- */
function AddChannelForm({ platforms, onDone }) {
  const [open, setOpen] = useState(false);
  const [f, setF] = useState({ display_name: "", platform: "instagram", handle: "", brand: "", kind: "handle" });
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState(null);
  const T = window.TRACKER;
  const set = (k) => (e) => setF({ ...f, [k]: e.target.value });

  const submit = async () => {
    setBusy(true); setErr(null);
    try {
      await T.registryAddChannel({ ...f, handle: f.kind === "platform" ? null : f.handle, brand: f.brand || null });
      setF({ display_name: "", platform: f.platform, handle: "", brand: "", kind: "handle" });
      setOpen(false); onDone();
    } catch (e) { setErr(e.message); }
    setBusy(false);
  };

  if (!open) return <button className="btn btn-primary" onClick={() => setOpen(true)}>+ Add channel</button>;
  return (
    <div className="card reg-add">
      <div className="reg-add-row">
        <label className="reg-field"><span>Display name</span>
          <input type="text" value={f.display_name} placeholder="e.g. MoAlt Moments" onChange={set("display_name")} /></label>
        <label className="reg-field"><span>Platform</span>
          <select value={f.platform} onChange={set("platform")}>{platforms.map((p) => <option key={p} value={p}>{p}</option>)}</select></label>
        <label className="reg-field"><span>Scope</span>
          <select value={f.kind} onChange={set("kind")}>
            <option value="handle">one handle</option>
            <option value="platform">whole platform (fallback owner)</option>
          </select></label>
        {f.kind === "handle" && (
          <label className="reg-field"><span>Handle <small>(exactly as posts report it)</small></span>
            <input type="text" value={f.handle} placeholder="e.g. MoAlt Moments" onChange={set("handle")} /></label>
        )}
        <label className="reg-field"><span>Brand (optional)</span>
          <input type="text" value={f.brand} placeholder="grouping label" onChange={set("brand")} /></label>
      </div>
      {err && <div className="reg-err">{err}</div>}
      <div className="reg-modal-actions">
        <button className="btn btn-ghost" onClick={() => { setOpen(false); setErr(null); }}>Cancel</button>
        <button className="btn btn-primary" disabled={busy} onClick={submit}>{busy ? "Saving…" : "Add channel"}</button>
      </div>
    </div>
  );
}

/* ---- Ownership history drawer (expanded row): timeline + corrections ---- */
function HistoryDrawer({ ch, onChanged }) {
  const T = window.TRACKER;
  const [data, setData] = useState(null);
  const [err, setErr] = useState(null);
  const [editing, setEditing] = useState(null);   // ownership_id being edited
  const [ef, setEf] = useState(""); const [et, setEt] = useState("");

  const pull = () => T.registryChannel(ch.channel_id).then(setData).catch((e) => setErr(e.message));
  useEffect(() => { pull(); }, [ch.channel_id]); // eslint-disable-line react-hooks/exhaustive-deps

  const save = async (oid) => {
    try {
      await T.registryOwnershipUpdate({ ownership_id: oid, effective_from: ef || null, effective_to: et });
      setEditing(null); pull(); onChanged();
    } catch (e) { setErr(e.message); }
  };
  const del = async (oid) => {
    if (!window.confirm("Delete this ownership range? This is a correction — the range disappears from every posting view.")) return;
    try { await T.registryOwnershipDelete({ ownership_id: oid }); pull(); onChanged(); }
    catch (e) { setErr(e.message); }
  };
  const end = async () => {
    const d = window.prompt("Last owned day (YYYY-MM-DD) — the channel goes unowned after this date:", todayISO());
    if (!d) return;
    try { await T.registryEnd({ channel_id: ch.channel_id, effective_to: d }); pull(); onChanged(); }
    catch (e) { setErr(e.message); }
  };

  if (err) return <div className="reg-err" style={{ margin: 10 }}>{err}</div>;
  if (!data) return <div className="reg-drawer-empty">Loading history…</div>;
  const rows = data.history || [];
  return (
    <div className="reg-drawer">
      <div className="reg-drawer-head">
        <b>Ownership timeline</b>
        <span className="reg-drawer-meta">{ch.source ? `registered via ${ch.source}` : ""}</span>
        {rows.some((r) => !r.effective_to) && <button className="btn btn-ghost reg-mini-btn" onClick={end}>End current ownership</button>}
      </div>
      {!rows.length && <div className="reg-drawer-empty">No ownership recorded yet — every post on this channel is unattributed on the posting board.</div>}
      {rows.map((r) => (
        <div key={r.ownership_id} className="reg-hist-row">
          <Monogram name={r.person_name || r.person_id} size={22} tone="ink" />
          <span className="reg-hist-name">{r.person_name || r.person_id}{!!r.is_automated && <AutomatedBadge />}</span>
          {editing === r.ownership_id ? (
            <span className="reg-hist-edit">
              <input type="date" value={ef} onChange={(e) => setEf(e.target.value)} />
              <span>→</span>
              <input type="date" value={et} onChange={(e) => setEt(e.target.value)} title="leave empty for current" />
              <button className="btn btn-primary reg-mini-btn" onClick={() => save(r.ownership_id)}>Save</button>
              <button className="btn btn-ghost reg-mini-btn" onClick={() => setEditing(null)}>Cancel</button>
            </span>
          ) : (
            <span className="reg-hist-range">{r.effective_from} → {r.effective_to || "current"}</span>
          )}
          <span className="reg-hist-src" title={r.note || ""}>{r.source || ""}{r.created_by ? ` · by ${r.created_by}` : ""}</span>
          {editing !== r.ownership_id && (
            <span className="reg-hist-actions">
              <button className="btn btn-ghost reg-mini-btn" title="Correct dates (does not reassign)"
                onClick={() => { setEditing(r.ownership_id); setEf(r.effective_from); setEt(r.effective_to || ""); }}>Edit</button>
              <button className="btn btn-ghost reg-mini-btn" onClick={() => del(r.ownership_id)}>Delete</button>
            </span>
          )}
        </div>
      ))}
    </div>
  );
}

/* ===================== CHANNEL OWNERS (registry) ===================== */
function RegistryScreen() {
  const T = window.TRACKER;
  const [data, setData] = useState(null);
  const [err, setErr] = useState(null);
  const [q, setQ] = useState("");
  const [plat, setPlat] = useState("all");
  const [showInactive, setShowInactive] = useState(false);
  const [onlyUnowned, setOnlyUnowned] = useState(false);
  const [assigning, setAssigning] = useState(null);  // channel object
  const [openHist, setOpenHist] = useState(null);    // channel_id

  const pull = () => T.registry().then((d) => { setData(d); setErr(null); }).catch((e) => setErr(e.message));
  useEffect(() => { pull(); }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const channels = (data && data.channels) || [];
  const platforms = useMemo(() => {
    const inUse = [...new Set(channels.map((c) => c.platform).filter(Boolean))].sort();
    return inUse;
  }, [channels]);

  const ql = q.trim().toLowerCase();
  const rows = channels.filter((c) => {
    if (!showInactive && !c.is_active) return false;
    if (plat !== "all" && c.platform !== plat) return false;
    if (onlyUnowned && (c.owners || []).length) return false;
    if (!ql) return true;
    const hay = [c.display_name, c.handle, c.brand, ...(c.owners || []).map((o) => o.name)].join(" ").toLowerCase();
    return hay.includes(ql);
  });

  if (err) return <div className="page"><div className="reg-err">Couldn't load the registry: {err}</div></div>;
  if (!data) return <div className="page"><div className="reg-drawer-empty">Loading channel registry…</div></div>;
  if (data.ready === false) {
    return (
      <div className="page">
        <div className="page-head"><h1 className="page-title">Channel Owners</h1></div>
        <div className="cov-banner">The channels registry hasn't been migrated on this database yet — it appears after the next deploy/boot (<code>python -m db.db</code>). Nothing is broken; there's just nothing to show.</div>
      </div>
    );
  }

  return (
    <div className="page">
      <div className="page-head">
        <div className="eyebrow">Who runs what, when</div>
        <h1 className="page-title">Channel Owners</h1>
        <p className="page-sub">The editable registry of every account Pulse tracks, with <b>time-bounded ownership</b>: posts attribute to whoever owned the channel on the post's date, so a handover changes the future and never history. The seed is a starting point — correct anything here.</p>
      </div>

      <div className="reg-controls">
        <input className="reg-search" placeholder="Search channels, handles, brands, owners…" value={q} onChange={(e) => setQ(e.target.value)} />
        <div className="pillgroup">
          <button className={"pill" + (plat === "all" ? " active" : "")} onClick={() => setPlat("all")}>All platforms</button>
          {platforms.map((p) => (
            <button key={p} className={"pill" + (plat === p ? " active" : "")} onClick={() => setPlat(p)}>{p}</button>
          ))}
        </div>
        <label className="reg-check"><input type="checkbox" checked={onlyUnowned} onChange={(e) => setOnlyUnowned(e.target.checked)} /> unowned only</label>
        <label className="reg-check"><input type="checkbox" checked={showInactive} onChange={(e) => setShowInactive(e.target.checked)} /> show inactive</label>
        <div style={{ flex: 1 }} />
        <AddChannelForm platforms={(data.platforms || []).length ? data.platforms : platforms} onDone={pull} />
      </div>

      {/* SCROLLS, never clips — 7 columns with an untruncated channel name and a
          nowrap action pair easily exceed the card on a narrow window. */}
      <div className="card" style={{ overflowX: "auto" }}>
        <table className="tracker-table">
          <thead>
            <tr>
              <th className="l">Channel</th>
              <th className="l">Platform</th>
              <th className="l">Brand</th>
              <th className="l">Owner (since)</th>
              <th>Posts</th>
              <th className="l">Last posted</th>
              <th className="l"></th>
            </tr>
          </thead>
          <tbody>
            {rows.map((c) => (
              <React.Fragment key={c.channel_id}>
                <tr className={c.is_active ? "" : "reg-inactive"}>
                  <td className="l">
                    <div className="reg-chname">{c.display_name}{c.kind === "platform" && <span className="reg-kind" title="Owns every post on this platform that no handle-level owner covers on that date.">platform fallback</span>}</div>
                    {c.kind === "handle" && c.handle !== c.display_name && <div className="reg-chhandle">{c.handle}</div>}
                  </td>
                  <td className="l"><span className="reg-plat" title={(window.TRACKER.PLATFORMS[c.platform] || {}).name || c.platform}><PlatformIcon platform={c.platform} size={16} /></span></td>
                  <td className="l reg-brand">{c.brand || ""}</td>
                  <td className="l"><OwnerChips owners={c.owners} /></td>
                  <td>{c.posts_total ? fmtNum(c.posts_total) : "—"}</td>
                  <td className="l reg-last">{c.last_posted || "—"}</td>
                  <td className="l reg-actions">
                    <button className="btn btn-ghost reg-mini-btn" onClick={() => setAssigning(c)}>{(c.owners || []).length ? "Reassign" : "Assign"}</button>
                    <button className="btn btn-ghost reg-mini-btn" onClick={() => setOpenHist(openHist === c.channel_id ? null : c.channel_id)}>{openHist === c.channel_id ? "Hide" : "History"}</button>
                  </td>
                </tr>
                {openHist === c.channel_id && (
                  <tr><td colSpan={7} style={{ padding: 0 }}><HistoryDrawer ch={c} onChanged={pull} /></td></tr>
                )}
              </React.Fragment>
            ))}
          </tbody>
        </table>
        {!rows.length && <div className="empty-state"><div className="es-title">No channels match</div><div className="es-sub">Clear a filter, or add the channel.</div></div>}
      </div>

      {assigning && (
        <AssignModal ch={assigning} people={data.people || []}
          onClose={() => setAssigning(null)}
          onDone={() => { setAssigning(null); pull(); }} />
      )}
    </div>
  );
}

/* ===================== WEEKLY POSTING ===================== */
/* The Editor Impact Tracker, transformed: a weekly posting TRACKER — who posted
   how much this week. Per editor, per Sun–Sat week: content count + those
   posts' impressions, over channels they OWNED on each post's date. This is the
   OWNERSHIP lens (who ran the account), parallel to the Editors screen's credit
   lens (who made the content). Aggregate-for-planning, never ranked
   editor-vs-editor — sortable, not competitive. Impressions degrade honestly:
   "—" where a platform reports none, "≥" where only some posts reported. */

/* One tracker cell: count + impressions together, never fabricated. */
function PostCell({ c, extraClass }) {
  if (!c) return <td className={"pb-cell pb-empty " + (extraClass || "")}>·</td>;
  let impr, title;
  if (c.impressions == null) {
    impr = "— impr";
    title = "No impressions reported on these posts — this platform doesn't report the metric.";
  } else if (c.reported < c.posts) {
    impr = `≥ ${fmtNum(c.impressions)} impr`;
    title = `Impressions reported on ${c.reported} of ${c.posts} posts — the true total is at least this.`;
  } else {
    impr = `${fmtNum(c.impressions)} impr`;
  }
  return (
    <td className={"pb-cell " + (extraClass || "")}>
      <b>{c.posts}</b>
      <small title={title} style={title ? { cursor: "help" } : undefined}>{impr}</small>
    </td>
  );
}

/* Impressions-only total cell (the count lives in its own column). */
function ImprTotal({ posts, impressions, reported }) {
  if (impressions == null) {
    return <td className="pb-cell pb-total-col"><b title="No impressions reported on these posts — the platform(s) don't report the metric." style={{ cursor: "help", color: "var(--ink-3)" }}>—</b></td>;
  }
  const partial = reported < posts;
  return (
    <td className="pb-cell pb-total-col">
      <b title={partial ? `Impressions reported on ${reported} of ${posts} posts — the true total is at least this.` : undefined}
        style={partial ? { cursor: "help" } : undefined}>{partial ? "≥ " : ""}{fmtNum(impressions)}</b>
    </td>
  );
}

/* Per-handle drill-down: the same attribution, broken out by the handle
   actually posted to (fallback-attributed posts show their real handle,
   marked "via platform"). `range` ({start,end} or null) follows the board's
   own control, so the drawer always covers exactly the columns above it. */
function PersonHandlesDrawer({ personId, weeksN, plat, weekMeta, range }) {
  const T = window.TRACKER;
  const [data, setData] = useState(null);
  const [err, setErr] = useState(null);
  useEffect(() => {
    let live = true;
    setData(null);
    T.postingPerson(personId, range ? undefined : weeksN, plat || null,
                    range && range.start, range && range.end)
      .then((d) => live && setData(d)).catch((e) => live && setErr(e.message));
    return () => { live = false; };
  }, [personId, weeksN, plat, range]); // eslint-disable-line react-hooks/exhaustive-deps

  if (err) return <div className="reg-err" style={{ margin: 10 }}>{err}</div>;
  if (!data) return <div className="reg-drawer-empty">Loading handle breakdown…</div>;
  const handles = data.handles || [];
  if (!handles.length) return <div className="reg-drawer-empty">No posts on owned channels in this window.</div>;
  return (
    <div className="reg-drawer">
      <table className="tracker-table pb-table pb-subtable">
        <tbody>
          {handles.map((h) => (
            <tr key={`${h.platform}|${h.handle}|${h.via}`}>
              <td className="l" style={{ width: 24 }}></td>
              <td className="l">
                <span className="pb-editor" style={{ fontWeight: 600 }}>
                  <PlatformIcon platform={h.platform} size={16} /> {h.handle || "(no handle)"}
                  {h.via === "platform" && <span className="reg-kind" title="Attributed through this editor's whole-platform ownership — the handle itself has no owner of its own.">via platform</span>}
                  {h.via === "post" && <span className="reg-kind" title="Attributed PER POST (the shared-channel splitter: Publer scheduling seat / Perplexity signature) — overrides channel ownership for these posts, so co-owners aren't double-credited.">scheduled it</span>}
                </span>
              </td>
              {weekMeta.map((w) => <PostCell key={w.label} c={h.weeks[w.label]} />)}
              <PostCell c={{ posts: h.total_posts, impressions: h.total_impressions, reported: h.total_reported }} extraClass="pb-total-col" />
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/* The resolved window readout — ALWAYS the API's own snapped bounds, never a
   client-side recomputation (one Sun–Sat definition, and it lives server-side). */
function ResolvedWindow({ w }) {
  if (!w) return null;
  const sameYear = w.start.slice(0, 4) === w.end.slice(0, 4);
  const opts = sameYear ? { month: "short", day: "numeric" }
                        : { month: "short", day: "numeric", year: "numeric" };
  const f = (iso) => new Date(iso + "T12:00:00").toLocaleDateString("en-US", opts);
  return (
    <span className="pb-resolved" title="The exact window shown — a mid-week pick snaps outward to whole Sun–Sat weeks.">
      <b>{f(w.start)} – {f(w.end)}</b> · {w.weeks} whole week{w.weeks === 1 ? "" : "s"} · Sun–Sat
      {w.truncated && (
        <span className="pb-truncated" title={`Ranges cap at the 26 most recent weeks — you asked for ${w.requested_start} → ${w.requested_end}, so the older weeks were dropped.`}>
          capped at 26 weeks
        </span>
      )}
    </span>
  );
}

function WeeklyPostingScreen() {
  const T = window.TRACKER;
  const [data, setData] = useState(null);
  const [err, setErr] = useState(null);
  const [weeks, setWeeks] = useState(8);
  const [custom, setCustom] = useState(null);  // {start,end} applied — range mode
  const [draft, setDraft] = useState(null);    // {start,end} being edited ("Custom…" open)
  const [plat, setPlat] = useState("");
  // {key, dir} through the shared control — not a bare metric name. See the
  // comparator note below for what the string version could not do.
  const [sort, setSort] = useTableSort("posts");
  const [open, setOpen] = useState(null);      // person_id with the drawer open

  useEffect(() => {
    let live = true;
    setData(null);
    T.postingBoard(custom ? undefined : weeks, plat || null,
                   custom && custom.start, custom && custom.end)
      .then((d) => live && setData(d)).catch((e) => live && setErr(e.message));
    return () => { live = false; };
  }, [weeks, plat, custom]); // eslint-disable-line react-hooks/exhaustive-deps

  const pickWeeks = (n) => { setCustom(null); setDraft(null); setWeeks(n); };
  const toggleCustom = () => setDraft((d) => (d ? null : {
    // Prefill with the window currently on screen so "Custom…" starts from
    // what the user is already looking at.
    start: (custom && custom.start) || (data && data.window && data.window.start) || "",
    end: (custom && custom.end) || (data && data.window && data.window.end) || "",
  }));

  if (err) return <div className="page"><div className="reg-err">Couldn't load Weekly Posting: {err}</div></div>;
  if (!data) return <div className="page"><div className="reg-drawer-empty">Loading Weekly Posting…</div></div>;

  const platforms = Object.keys(T.PLATFORMS || {}).sort();
  const head = (
    <div className="page-head">
      <div className="eyebrow">Who posted how much</div>
      <h1 className="page-title">Weekly Posting</h1>
      <p className="page-sub">Per editor, per <b>Sun–Sat</b> week: <b>content count</b> and those posts' <b>impressions</b>, across every channel <b>they owned that week</b> (a handover changes the future, never history — see <a onClick={() => window.__nav({ screen: "registry" })} style={{ cursor: "pointer", textDecoration: "underline" }}>Channel Owners</a>). Planning context like every per-person view here — never ranked editor-vs-editor. Click an editor for their per-handle breakdown. Replies & quote-RTs excluded.</p>
    </div>
  );
  if (data.ready === false) {
    return <div className="page">{head}
      <div className="cov-banner">The channels registry hasn't been migrated on this database yet — Weekly Posting appears after the next deploy/boot.</div>
    </div>;
  }

  const labels = data.weeks.map((w) => w.label);   // newest first
  // Sortable, not competitive: volume order on the chosen metric; on exact ties
  // automated entities sit after humans (the resolver precedent).
  //
  // ⚠️ REWRITTEN. `sort` used to be a bare string with NO direction state, so
  // clicking the active header did nothing — there was no ascending order and
  // you could not ask "who posted least". The arrow was hardcoded "▾" and
  // always claimed descending. And the comparator coerced missing values with
  // `(b.total_impressions || 0)`, so UNREPORTED rows sorted as zero instead of
  // last — which tablesort.js names as the single most common way a sortable
  // table lies about its data. The shared control fixes all of it, and brings
  // aria-sort and keyboard access with it.
  const sorted = useSortedRows(data.rows || [], sort, {
    get: (r, k) => (k === "impressions" ? r.total_impressions
                    : k === "posts" ? r.total_posts : r[k]),
    tiebreak: "name",
  });
  // Humans before automated entities on an exact tie — preserved from the
  // previous comparator, applied after the shared sort so it cannot reorder
  // anything the user actually asked for.
  const rows = sorted;
  const unownedTotal = labels.reduce((a, l) => a + ((data.unowned[l] || {}).posts || 0), 0);

  return (
    <div className="page">
      {head}
      <div className="reg-controls">
        <div className="pillgroup">
          {[4, 8, 12].map((n) => (
            <button key={n} className={"pill" + (!custom && weeks === n ? " active" : "")} onClick={() => pickWeeks(n)}>{n} weeks</button>
          ))}
          <button className={"pill" + (custom ? " active" : "")} onClick={toggleCustom}>Custom…</button>
        </div>
        {draft && (
          <span className="pb-custom">
            <input type="date" value={draft.start} aria-label="Range start"
              onChange={(e) => setDraft({ ...draft, start: e.target.value })} />
            <span className="pb-custom-sep">→</span>
            <input type="date" value={draft.end} aria-label="Range end"
              onChange={(e) => setDraft({ ...draft, end: e.target.value })} />
            <button className="btn btn-primary pb-custom-apply" disabled={!draft.start || !draft.end}
              onClick={() => setCustom({ start: draft.start, end: draft.end })}>Apply</button>
          </span>
        )}
        <select className="pb-plat" value={plat} onChange={(e) => setPlat(e.target.value)}>
          <option value="">All platforms</option>
          {platforms.map((p) => <option key={p} value={p}>{(T.PLATFORMS[p] || {}).name || p}</option>)}
        </select>
        <ResolvedWindow w={data.window} />
      </div>

      <div className="card" style={{ overflowX: "auto" }}>
        <table className="tracker-table pb-table">
          <thead>
            <tr>
              <th className="l pb-editor-col">Editor</th>
              {data.weeks.map((w) => (
                <th key={w.label} title={`${w.start} → ${w.end}`}>{w.label.replace(/^\d+-/, "")}<br /><small className="pb-range">{w.start.slice(5)}–{w.end.slice(5)}</small></th>
              ))}
              <SortTh k="posts" className="pb-total-col pb-total-first" sort={sort} onSort={setSort}>Content</SortTh>
              <SortTh k="impressions" className="pb-total-col" sort={sort} onSort={setSort}>Impressions</SortTh>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <React.Fragment key={r.person_id}>
                <tr className="pb-row" onClick={() => setOpen(open === r.person_id ? null : r.person_id)}
                  title="Click for the per-handle breakdown">
                  <td className="l pb-editor-col">
                    <span className="pb-editor"><Monogram name={r.name} size={24} tone="ink" /> {r.name}{r.is_automated && <AutomatedBadge />}<span className="pb-chev">{open === r.person_id ? "▾" : "▸"}</span></span>
                  </td>
                  {labels.map((l) => <PostCell key={l} c={r.weeks[l]} />)}
                  <td className="pb-cell pb-total-col pb-total-first"><b>{r.total_posts}</b><small>pieces</small></td>
                  <ImprTotal posts={r.total_posts} impressions={r.total_impressions} reported={r.total_reported} />
                </tr>
                {open === r.person_id && (
                  <tr><td colSpan={labels.length + 3} style={{ padding: 0 }}>
                    <PersonHandlesDrawer personId={r.person_id} weeksN={weeks} plat={plat} weekMeta={data.weeks} range={custom} />
                  </td></tr>
                )}
              </React.Fragment>
            ))}
            {unownedTotal > 0 && (
              <tr className="pb-unowned">
                <td className="l pb-editor-col" title="Posts on channels nobody owned that week — assign owners in Channel Owners to attribute them.">unowned channels</td>
                {labels.map((l) => <PostCell key={l} c={data.unowned[l]} />)}
                <td className="pb-cell pb-total-col pb-total-first"><b>{unownedTotal}</b><small>pieces</small></td>
                <td className="pb-cell pb-total-col"></td>
              </tr>
            )}
          </tbody>
        </table>
        {!rows.length && <div className="empty-state"><div className="es-title">No owned posts in this window</div><div className="es-sub">Assign channel owners in Channel Owners — posts attribute to whoever owned the channel on the post's date.</div></div>}
      </div>
    </div>
  );
}

Object.assign(window, { RegistryScreen, WeeklyPostingScreen });
