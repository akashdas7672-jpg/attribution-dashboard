/* ============================================================
   screens-posts.jsx — Posts: the full post corpus, browsable.

   WHY THIS SCREEN EXISTS. Until now the only post table was the Overview's
   "Top performers" panel, which renders the top slice of a 200-row leaderboard
   the client holds in memory — and "Open full tracker →" went to Weekly Posting,
   a per-editor per-week view that answers a different question. There was no way
   to look at a post that is not a top performer, to find one by what it says, or
   to see which posts a ticket has and has not claimed.

   SERVER-BACKED, DELIBERATELY. Search, the ticket filter, sort and paging all go
   to /api/leaderboard — the SAME query the Overview panel uses, narrowed by its
   new params. Filtering the 200 rows the client happens to hold would answer
   "which of the top 200 match" while looking like it answered "which posts
   match", and the two differ by four orders of magnitude.
   ============================================================ */
const { useState, useEffect, useMemo, useCallback } = React;

const PAGE_SIZE = 50;

const TICKET_FILTERS = [
  ["", "All posts"],
  ["linked", "Ticket assigned"],
  ["unlinked", "No ticket"],
];

function PostsScreen() {
  const { filters, navigate } = window.useApp();
  const T = window.TRACKER;

  const [q, setQ] = useState("");
  const [typed, setTyped] = useState("");
  const [ticket, setTicket] = useState("");
  const [editor, setEditor] = useState("");
  const [brand, setBrand] = useState("");
  const [sort, setSort] = useState({ key: "views", dir: "desc" });
  const [page, setPage] = useState(0);
  const [rows, setRows] = useState([]);
  const [busy, setBusy] = useState(true);
  const [err, setErr] = useState(null);
  const [open, setOpen] = useState(null);   // post_id whose ticket card is expanded

  // Debounced search: one request per pause, not per keystroke.
  useEffect(() => {
    const id = setTimeout(() => { setQ(typed); setPage(0); }, 300);
    return () => clearTimeout(id);
  }, [typed]);

  // Every control resets to page 0 except the pager itself.
  useEffect(() => { setPage(0); }, [ticket, editor, brand, sort.key, sort.dir,
                                    filters.platform, filters.from, filters.to, filters.portfolios]);

  useEffect(() => {
    let live = true;
    setBusy(true); setErr(null);
    // serverParams (via T.fetchPosts) supplies platform/date/portfolio from the
    // shared filter; only this screen's own controls are added here.
    const extra = { limit: PAGE_SIZE, offset: page * PAGE_SIZE, sort: sort.key, order: sort.dir };
    if (q) extra.q = q;
    if (ticket) extra.ticket = ticket;
    if (editor) extra.editor = editor;
    if (brand) extra.brand = brand;
    T.fetchPosts(filters, extra)
      .then((r) => { if (live) { setRows(r.rows || []); setBusy(false); } })
      .catch((e) => { if (live) { setErr(String(e && e.message || e)); setBusy(false); } });
    return () => { live = false; };
  }, [q, ticket, editor, brand, sort.key, sort.dir, page,
      filters.from, filters.to, filters.platform, filters.portfolios]);

  const onSort = useCallback((k) => {
    setSort((s) => (s.key === k ? { key: k, dir: s.dir === "desc" ? "asc" : "desc" }
                                : { key: k, dir: "desc" }));
  }, []);

  // Brands and editors come from what the store already loaded — no extra request
  // for a picker, and the lists are short enough to read.
  const brands = useMemo(() => {
    const seen = new Set();
    (T.HANDLES || []).forEach((h) => h.brand && seen.add(h.brand));
    return [...seen].sort();
  }, [T.HANDLES]);
  const editors = useMemo(
    () => (T.EDITORS || []).filter((e) => T.editorTotalCount(e.id) > 0),
    [T.EDITORS]);

  const atStart = page === 0;
  const atEnd = rows.length < PAGE_SIZE;

  return (
    <div className="page">
      <div className="page-head">
        <div className="eyebrow">Every post, not just the winners</div>
        <h1 className="page-title">Posts</h1>
        <p className="page-sub">
          Search, filter and sort the whole corpus. Ranked on A.I.R.'s <b>views</b> —
          the one reach metric — and showing which ticket, if any, claims each post.
        </p>
      </div>

      <FilterBar show={{ platform: true, portfolio: true }} />

      <div className="filterbar" style={{ gap: 10, flexWrap: "wrap" }}>
        <input
          className="sub-input"
          style={{ minWidth: 260, flex: "1 1 260px" }}
          placeholder="Search caption, handle, or ticket name…"
          value={typed}
          onChange={(e) => setTyped(e.target.value)}
          aria-label="Search posts" />

        <div className="pillgroup">
          {TICKET_FILTERS.map(([v, l]) => (
            <button key={v || "all"} className={"pill" + (ticket === v ? " active" : "")}
              onClick={() => setTicket(v)}
              title={v === "linked" ? "Posts a ClickUp ticket's Live Link points at"
                : v === "unlinked" ? "Posts no ticket has claimed — the assignment backlog"
                : "Every post in range"}>{l}</button>
          ))}
        </div>

        <select className="sub-select" value={editor} onChange={(e) => setEditor(e.target.value)}
          aria-label="Filter by editor"
          title="The editor credited on the ticket that claims the post">
          <option value="">Any editor</option>
          {editors.map((e) => <option key={e.id} value={e.id}>{e.name}</option>)}
        </select>

        {brands.length > 1 && (
          <select className="sub-select" value={brand} onChange={(e) => setBrand(e.target.value)}
            aria-label="Filter by brand">
            <option value="">Any brand</option>
            {brands.map((b) => <option key={b} value={b}>{b}</option>)}
          </select>
        )}
      </div>

      <div className="card" style={{ overflowX: "auto" }}>
        <table className="tracker-table">
          <thead>
            <tr>
              <th className="l" style={{ width: 28 }} aria-label="Expand" />
              <SortTh k="handle" className="l" sort={sort} onSort={onSort}>Post</SortTh>
              <SortTh k="format" className="l" sort={sort} onSort={onSort}>Format</SortTh>
              <SortTh k="views" sort={sort} onSort={onSort}
                title="A.I.R.'s views — the one reach metric, every format.">Views</SortTh>
              <SortTh k="published" className="l" sort={sort} onSort={onSort}>Published</SortTh>
              <th className="l">Ticket</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <PostRow key={r.post_id} r={r}
                expanded={open === r.post_id}
                onToggle={() => setOpen(open === r.post_id ? null : r.post_id)}
                onAssigned={(t) => setRows((rs) => rs.map((x) => (x.post_id === r.post_id
                  ? { ...x, ticket_task_id: t.clickup_task_id, ticket_title: t.ticket_title }
                  : x)))}
                navigate={navigate} />
            ))}
          </tbody>
        </table>

        {busy && <div className="empty-state"><div className="es-title">Loading…</div></div>}
        {err && !busy && (
          <div className="empty-state">
            <div className="es-title">Could not load posts</div>
            <div className="es-sub">{err}</div>
          </div>
        )}
        {!busy && !err && !rows.length && (
          <div className="empty-state">
            <div className="es-title">No posts match</div>
            <div className="es-sub">Clear the search or widen the filters.</div>
          </div>
        )}
      </div>

      <div className="filterbar" style={{ justifyContent: "space-between", marginTop: 10 }}>
        <span className="metric-dim" style={{ fontSize: 12.5 }}>
          {rows.length ? `Showing ${page * PAGE_SIZE + 1}–${page * PAGE_SIZE + rows.length}` : "—"}
        </span>
        <span style={{ display: "flex", gap: 8 }}>
          <button className="btn btn-ghost" disabled={atStart || busy}
            onClick={() => setPage((n) => Math.max(0, n - 1))}>← Previous</button>
          <button className="btn btn-ghost" disabled={atEnd || busy}
            onClick={() => setPage((n) => n + 1)}>Next →</button>
        </span>
      </div>
    </div>
  );
}

/* One post. The ticket cell states assignment in words rather than a dash, because
   "no ticket" is an ACTIONABLE state here (it is the assignment backlog), not a
   missing value. Expanding shows the ticket itself. */
function PostRow({ r, expanded, onToggle, onAssigned, navigate }) {
  const T = window.TRACKER;
  const h = T.handleById(`${r.platform}:${r.handle}`);
  const assigned = !!r.ticket_task_id;
  return (
    <>
      <tr>
        <td className="l">
          <button className="btn btn-ghost" aria-expanded={expanded}
            style={{ padding: "2px 7px", lineHeight: 1.1, opacity: assigned ? 1 : .3 }}
            title={assigned ? "Show ticket details" : "No ticket to show"}
            disabled={!assigned}
            onClick={onToggle}>{expanded ? "\u25be" : "\u25b8"}</button>
        </td>
        <td className="l tt-identity">
          <div className="handle-cell">
            <PlatformIcon platform={r.platform} />
            <div style={{ minWidth: 0 }}>
              <div className="handle-name tt-title" title={r.display_title || undefined}
                onClick={() => navigate({ screen: "detail", postId: r.post_id })}
                style={{ cursor: "pointer" }}>
                {r.display_title || `@${h.handle}`}
              </div>
              <div className="handle-meta">@{h.handle}</div>
            </div>
          </div>
        </td>
        <td className="l"><FormatTag format={r.post_format} /></td>
        <td className="metric-strong"><ViewsCell views={r.views} /></td>
        <td className="l metric-dim tt-when">{fmtET(r.published_at)}</td>
        <td className="l">
          {assigned ? (
            <span className="linkchip linked" title={r.ticket_title || undefined}>● {r.ticket_title || "Ticket"}</span>
          ) : (
            <AssignCell post={r} onAssigned={onAssigned} />
          )}
        </td>
      </tr>
      {expanded && assigned && (
        <tr>
          <td />
          <td colSpan={5}>
            <div className="card" style={{ padding: "12px 16px", margin: "2px 0 8px" }}>
              <div className="kv-row"><span className="kv-k">Ticket</span>
                <span className="kv-v">{r.ticket_title || "—"}</span></div>
              <div className="kv-row"><span className="kv-k">Status</span>
                <span className="kv-v">{r.ticket_status || "—"}</span></div>
              <div className="kv-row"><span className="kv-k">Editor</span>
                <span className="kv-v">
                  {r.editor_name
                    ? <a className="editor-link" onClick={() => navigate({ screen: "profile", editorId: r.editor_id })}>{r.editor_name}</a>
                    : "no editor credited"}
                </span></div>
              {r.ticket_url && (
                <div className="kv-row"><span className="kv-k">ClickUp</span>
                  <span className="kv-v">
                    <a href={r.ticket_url} target="_blank" rel="noreferrer" className="editor-link">Open ticket ↗</a>
                  </span></div>
              )}
            </div>
          </td>
        </tr>
      )}
    </>
  );
}

/* Assign an unticketed post to a ticket. Opens a name-search over tickets whose
   Live Link is still EMPTY, writes through /api/posts/assign, and reports what
   came back — including a refusal, which is a real answer here: if another ticket
   already claims the post the server names it rather than re-pointing it, because
   silently moving a post steals the attribution the other ticket earned. */
function AssignCell({ post, onAssigned }) {
  const T = window.TRACKER;
  const [open, setOpen] = useState(false);
  const [q, setQ] = useState("");
  const [list, setList] = useState([]);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState(null);

  useEffect(() => {
    if (!open) return;
    let live = true;
    const id = setTimeout(() => {
      T.assignTargets(q).then((r) => live && setList(r.rows || [])).catch(() => live && setList([]));
    }, 250);
    return () => { live = false; clearTimeout(id); };
  }, [open, q]);

  const pick = (t) => {
    setBusy(true); setErr(null);
    T.assignPost(post.post_id, t.clickup_task_id)
      .then((res) => {
        setBusy(false); setOpen(false);
        onAssigned && onAssigned({ clickup_task_id: res.clickup_task_id, ticket_title: res.ticket_title });
      })
      .catch((e) => { setBusy(false); setErr(String((e && e.message) || e)); });
  };

  if (!open) {
    return (
      <span style={{ display: "inline-flex", gap: 8, alignItems: "center" }}>
        <span className="linkchip unlinked" title="No ClickUp ticket's Live Link points at this post">\u25cb No ticket</span>
        <button className="btn btn-ghost" style={{ padding: "2px 8px" }}
          onClick={(e) => { e.stopPropagation(); setOpen(true); }}>Assign\u2026</button>
      </span>
    );
  }
  return (
    <div style={{ minWidth: 260 }} onClick={(e) => e.stopPropagation()}>
      <input className="sub-input" autoFocus placeholder="Find a ticket by name\u2026"
        value={q} onChange={(e) => setQ(e.target.value)} style={{ width: "100%" }} />
      {err && <div className="metric-dim" style={{ color: "var(--rose, #b3261e)", fontSize: 12, marginTop: 4 }}>{err}</div>}
      <div style={{ maxHeight: 190, overflowY: "auto", marginTop: 4 }}>
        {list.map((t) => (
          <button key={t.clickup_task_id} className="btn btn-ghost" disabled={busy}
            style={{ display: "block", width: "100%", textAlign: "left", padding: "4px 8px" }}
            title={t.clickup_status || undefined}
            onClick={() => pick(t)}>{t.title || t.clickup_task_id}</button>
        ))}
        {!list.length && <div className="metric-dim" style={{ fontSize: 12, padding: "4px 8px" }}>
          {q ? "No unlinked ticket matches." : "Type to search unlinked tickets."}</div>}
      </div>
      <button className="btn btn-ghost" style={{ padding: "2px 8px", marginTop: 4 }}
        onClick={() => { setOpen(false); setErr(null); }}>Cancel</button>
    </div>
  );
}

window.PostsScreen = PostsScreen;
