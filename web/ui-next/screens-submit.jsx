/* ============================================================
   screens-submit.jsx — Create Ticket (Drive -> ClickUp)

   The dashboard's only WRITE surface. Flow is confirm-before-create:
     1. fill the form  ->  2. Preview ticket (server resolves every field, NO write)
     ->  3. review the resolved card  ->  4. Create ticket (the write).
   Any edit after a preview clears it, so you always confirm the EXACT plan that
   gets written. The result card reports the read-back Ideator verification loudly —
   a non-persisting Ideator is shown in red, never swallowed.
   ============================================================ */
const { useState, useEffect, useMemo } = React;

const SUBMIT_EMPTY = {
  drive_url: "", parent_event_url: "", task_name: "", platform_id: "", submission_type: "standard",
  assignee_user_id: "", ideator_user_id: "", start_due: "", status: "", description: "",
  // Optional Parent-event override. "" = untouched, i.e. EXACTLY the pre-existing
  // behaviour (matched event when the name matches one, else the monthly parent).
  parent_event_id: "",
};

/* Dropdown label. The fetch uses include_closed, so a finished parent is in the
   list — show its status, or a completed event looks like an active one. */
function parentOptLabel(o) {
  const st = (o.status || "").trim();
  return st && st.toLowerCase() !== "standby" ? `${o.name}  ·  ${st}` : o.name;
}

/* form state -> API body (drop blanks; ids as numbers) */
function cleanSubmit(f, scDraft) {
  const b = { drive_url: f.drive_url.trim(), submission_type: f.submission_type };
  if (scDraft && scDraft.second_chance_of) {
    b.second_chance_of = scDraft.second_chance_of;
    b.second_chance_channel = scDraft.second_chance_channel || "";
    b.second_chance_format = scDraft.second_chance_format || "";
  }
  if (f.parent_event_url.trim()) b.parent_event_url = f.parent_event_url.trim();
  if (f.task_name.trim()) b.task_name = f.task_name.trim();
  if (f.platform_id) b.platform_id = f.platform_id;
  if (f.assignee_user_id) b.assignee_user_id = Number(f.assignee_user_id);
  if (f.ideator_user_id) b.ideator_user_id = Number(f.ideator_user_id);
  if (f.start_due) b.start_due = f.start_due;
  if (f.status) b.status = f.status;
  if (f.description.trim()) b.description = f.description.trim();
  // The dropdown override is AUTHORITATIVE when set — it is the operator naming
  // the parent explicitly, so it outranks the matcher's proposal. Unset emits
  // nothing at all, leaving the request byte-for-byte what it was before.
  if (f.parent_event_id) b.parent_choice = { type: "event_manual", task_id: f.parent_event_id };
  return b;
}

function SubmitScreen() {
  const T = window.TRACKER;
  const [ctx, setCtx] = useState(null);
  const [ctxErr, setCtxErr] = useState(null);
  const [form, setForm] = useState(SUBMIT_EMPTY);
  // A Second Chances draft handed off via the card button (2026-07-31):
  // consumed ONCE on mount; the flow beyond prefill is IDENTICAL — preview,
  // human confirmation, create with read-back. The draft only fills fields.
  const [scDraft, setScDraft] = useState(null);
  useEffect(() => {
    const d = window.__scDraft;
    if (!d) return;
    window.__scDraft = null;
    setScDraft(d);
    setForm((f) => ({
      ...f,
      task_name: d.task_name || f.task_name,
      description: d.description || f.description,
      parent_event_url: d.parent_event_url || f.parent_event_url,
      parent_event_id: d.parent_event_task_id || f.parent_event_id,
    }));
  }, []);
  const [preview, setPreview] = useState(null);
  const [result, setResult] = useState(null);
  const [phase, setPhase] = useState("idle"); // idle | previewing | previewed | creating | done
  const [err, setErr] = useState(null);
  // Event-aware parent routing: the operator's pick among the previewed
  // candidates ("event:<task_id>" | "monthly"). null = the server's proposal
  // (pre-selected). ALWAYS sent explicitly at create when candidates exist, so
  // the write can never route to a parent the card didn't show.
  const [parentPick, setParentPick] = useState(null);
  // The last task name WE auto-filled (from the Drive item). A prefill is only
  // ever offered while the field is empty or still holding our own value —
  // anything the user typed is never overwritten.
  const autoName = React.useRef(null);
  const descRef = React.useRef(null);  // textarea handle for the Insert-link helper
  // Description editing aids (Option A — NOT a full rich-text editor):
  //   descView "write" shows the raw Markdown textarea; "preview" renders it read-only.
  //   linkUI is null when closed, else the inline insert-link prompt's captured
  //   selection range + the label/url being entered.
  // The Platform select seeds ONLY from the picker's EXPLICIT target choice
  // (standing rule 3, 2026-08-11): the origin platform never prefills — both
  // watched-draft failures began as an unswitched origin prefill. A draft
  // without a target (stale handoff shape) seeds nothing and the server's
  // "Pick a Platform." blocks the plan loudly.
  useEffect(() => {
    if (!scDraft || !ctx || !ctx.platform_options) return;
    const want = (scDraft.target_platform_label || "").trim().toLowerCase();
    if (!want) return;
    const opt = ctx.platform_options.find(
      (o) => (o.label || o.name || "").trim().toLowerCase() === want);
    if (opt) setForm((f) => (f.platform_id ? f : { ...f, platform_id: opt.id }));
  }, [scDraft, ctx]);
  // The banner names the LIVE target (the Platform select's current value,
  // which is also where the ticket files) — not the drafted prefill, which
  // goes stale the moment the operator retargets the platform.
  const scChanName = scDraft ? ({ youtube: "YouTube", instagram: "Instagram",
    facebook: "Facebook", linkedin: "LinkedIn", tiktok: "TikTok"
  }[scDraft.second_chance_channel] || scDraft.second_chance_channel) : null;
  const scLiveLabel = scDraft ? ((((ctx && ctx.platform_options) || [])
    .find((o) => o.id === form.platform_id) || {}).label
    || scDraft.target_platform_label || "— pick the Platform") : null;
  const scBanner = scDraft ? (
    <div className="submit-sc-banner">
      Drafted from Second Chances — a STANDALONE re-run ticket for
      {" "}<b>{scLiveLabel}</b>, carrying the original {scChanName} post as
      {" "}“Second Chance Of”.
      {scDraft.origin_from && (<>
        {" "}Drafting from <b>{scDraft.origin_from}</b> — the cut you had on
        screen when you clicked Draft.
      </>)}
      {" "}It files in the Platform shown — switching the select re-targets
      the re-run there. Pick the assignee and confirm; nothing is created
      until you do.
    </div>
  ) : null;
  const [descView, setDescView] = useState("write");
  const [linkUI, setLinkUI] = useState(null);

  useEffect(() => {
    let live = true;
    T.submitContext().then((c) => {
      if (!live) return;
      setCtx(c);
    }).catch((e) => live && setCtxErr(e.message));
    return () => { live = false; };
  }, []);
  // Seed the Status select with the pipeline ENTRY, fetched live — from the
  // PLATFORM folder's set for an SC draft (it files in a platform list, not
  // Parent Events). Its own effect, keyed on ctx AND scDraft: the fetch
  // callback above runs after the scDraft handoff lands, and a seed read from
  // a stale closure would pick the wrong pipeline. Never overwrites a pick.
  useEffect(() => {
    if (!ctx) return;
    setForm((f) => (f.status ? f : {
      ...f,
      status: (scDraft ? ctx.sc_default_status : ctx.default_status) || "standby",
    }));
  }, [ctx, scDraft]);

  // One-shot prefill from the Analyze panel ("Draft reformat ticket"): name +
  // description land in the form; everything else follows the normal flow —
  // the human still previews and confirms before anything is written.
  useEffect(() => {
    const pre = window.__SUBMIT_PREFILL;
    if (pre && (pre.task_name || pre.description)) {
      setForm((f) => ({ ...f, task_name: pre.task_name || f.task_name,
                        description: pre.description || f.description }));
    }
    window.__SUBMIT_PREFILL = null;
  }, []);

  // Any edit invalidates a prior preview/result — you confirm the exact plan written.
  const patch = (p) => {
    setForm((f) => ({ ...f, ...p }));
    setPreview(null); setResult(null); setErr(null); setParentPick(null);
    setPhase("idle");
  };

  // Open the inline insert-link prompt (no browser window.prompt). Capture the
  // textarea selection NOW so it survives focus moving into the prompt inputs:
  //   • text selected   -> wrap that selection; ask for the URL only
  //   • nothing selected -> ask for both the link text and the URL
  // In preview mode there's no live selection, so we append at the end.
  const openLinkPrompt = () => {
    const el = descRef.current;
    if (descView !== "write" || !el) {
      const len = (form.description || "").length;
      setDescView("write");
      setLinkUI({ start: len, end: len, hasSel: false, label: "", url: "" });
      return;
    }
    const val = form.description || "";
    const start = el.selectionStart, end = el.selectionEnd;
    const sel = val.slice(start, end);
    setLinkUI({ start, end, hasSel: !!sel, label: sel, url: "" });
  };

  // Splice "[label](url)" into the description at the captured range, then drop the
  // caret just after it. Label defaults to the URL when none was typed. The text is
  // sent to ClickUp as markdown_content, so the link renders clickable.
  const confirmLink = () => {
    if (!linkUI) return;
    const url = (linkUI.url || "").trim();
    if (!url) return;  // a link needs a URL
    const label = (linkUI.label || "").trim() || url;
    const val = form.description || "";
    const md = `[${label}](${url})`;
    const caret = linkUI.start + md.length;
    setLinkUI(null);
    patch({ description: val.slice(0, linkUI.start) + md + val.slice(linkUI.end) });
    requestAnimationFrame(() => {
      const el = descRef.current;
      if (el) { el.focus(); el.setSelectionRange(caret, caret); }
    });
  };
  const cancelLink = () => setLinkUI(null);

  const doPreview = async () => {
    setErr(null); setResult(null); setParentPick(null); setPhase("previewing");
    try {
      const p = await T.submitPreview(cleanSubmit(form, scDraft));
      const pristine = !form.task_name.trim() || form.task_name === autoName.current;
      if (p.suggested_task_name && pristine && p.suggested_task_name !== form.task_name) {
        // Apply the convention-true name and re-resolve ONCE so the previewed
        // plan matches what the field now shows.
        autoName.current = p.suggested_task_name;
        const filled = { ...form, task_name: p.suggested_task_name };
        setForm(filled);
        setPreview(await T.submitPreview(cleanSubmit(filled, scDraft)));
      } else {
        setPreview(p);
      }
      setPhase("previewed");
    } catch (e) {
      const extra = e.detail && Array.isArray(e.detail.errors) && e.detail.errors.length
        ? " — " + e.detail.errors.join(" · ") : "";
      setErr(e.message + extra); setPhase("idle");
    }
  };
  // ONE derivation of the parent selection, shared by the card AND the create
  // body so they can never drift: the operator's pick, else the server's
  // pre-selected proposal (matched event when one exists, monthly otherwise).
  const parentPlan = (preview && preview.parent_plan) || null;
  const parentSelected = parentPick
    || (parentPlan && parentPlan.mode === "event" ? `event:${parentPlan.event.task_id}` : "monthly");

  const doCreate = async () => {
    setErr(null); setPhase("creating");
    try {
      const body = cleanSubmit(form, scDraft);
      setErr(null);
      // Send the EXACT parent shown on the card — explicit whenever candidates
      // exist, so a registry change between preview and create can never
      // re-route silently (the server routes to an event ONLY on an explicit,
      // still-matching choice; anything else falls to the monthly parent).
      // cleanSubmit already set parent_choice when the dropdown override is in
      // play; never clobber it with the matcher's pick.
      if (!body.parent_choice
          && parentPlan && parentPlan.candidates && parentPlan.candidates.length > 0) {
        body.parent_choice = parentSelected === "monthly"
          ? { type: "monthly" }
          : { type: "event", task_id: parentSelected.slice("event:".length) };
      }
      setResult(await T.submitCreate(body)); setPhase("done");
    }
    catch (e) {
      const extra = e.detail && Array.isArray(e.detail.errors) && e.detail.errors.length
        ? " — " + e.detail.errors.join(" · ") : "";
      setErr(e.message + extra); setPhase("previewed");
    }
  };
  const reset = () => { setForm(SUBMIT_EMPTY); setPreview(null); setResult(null); setErr(null); setParentPick(null); setPhase("idle"); };

  const members = (ctx && ctx.members) || [];
  const platforms = (ctx && ctx.platform_options) || [];
  // SC drafts file in a PLATFORM list, whose workflow is narrower than Parent
  // Events' — offering the full pipeline set put "ready to post" one click
  // away from a whole-create 400 ("Status not found", live 2026-08-11). The
  // sc_statuses fallback (null = fetch unavailable) keeps the form usable;
  // the server's per-target validation still blocks a bad pick at preview.
  const statuses = (scDraft && ctx && ctx.sc_statuses && ctx.sc_statuses.length
    ? ctx.sc_statuses : (ctx && ctx.statuses)) || [];
  // Parent-event dropdown source (live ClickUp, newest-first, page-capped).
  const parentOpts = (ctx && ctx.parent_options) || {};
  const parentEvents = parentOpts.events || [];
  const parentMonths = parentOpts.months || [];
  const monthLabel = (ctx && ctx.monthly_parent && ctx.monthly_parent.label) || "the monthly parent";
  // The window IS a cap — state it, so a truncated list never reads as "every
  // event there is". Deliberately NOT phrased as "back to <date>": the page
  // budget is taken in ClickUp's own list order, which is not guaranteed to be
  // event-date order, so claiming contiguous coverage down to a date would
  // assert something the fetch never bought.
  const parentOptHint = parentOpts.error
    ? `Couldn't load the event list (${parentOpts.error}) — leave this on Automatic to file under ${monthLabel}.`
    : (!ctx ? "Optional — loading the event list…"
      : (parentEvents.length === 0 && parentMonths.length === 0)
        ? "No parent events came back from ClickUp — Automatic files under " + monthLabel + "."
        : `Optional override — leave on Automatic unless you know the parent. `
          + `Showing ${parentEvents.length} recent event${parentEvents.length === 1 ? "" : "s"}`
          + (parentOpts.capped
            ? "; this is a recent-window slice, not the whole list — if yours isn't here, "
              + "leave it on Automatic and re-parent in ClickUp."
            : " (the whole list)."));
  const repurposed = form.submission_type === "repurposed";
  // Preview is clickable once the form loads — clicking without the required
  // Parent Event Link shows the inline error instead of silently no-opping.
  const canPreview = !!ctx;

  return (
    <div className="page sub-page">
      <div className="page-head">
        <div className="eyebrow">Production pipeline · writes to ClickUp</div>
        <h1 className="page-title">Create Ticket</h1>
        <p className="page-sub">
          Turn a Google Drive asset into a ClickUp subtask under this month's parent. Nothing is
          written until you preview the resolved ticket and confirm — the dashboard's only write path.
        </p>
      </div>

      {scBanner}

      {ctxErr && (
        <div className="sub-banner sub-banner-err">
          <b>ClickUp write isn't available.</b> {ctxErr}
        </div>
      )}

      {ctx ? <ContextStrip ctx={ctx} />
           : (!ctxErr && <div className="sub-status"><span className="reach-skeleton">Loading this month's ClickUp options… you can start filling in the form now.</span></div>)}

      <div className="sub-form card-surface">
          <Field label="Final Asset Link" hint="The EDITED asset (optional — add it later if it doesn't exist yet; it's how the matcher sees and credits the creative).">
            <input className="sub-input" type="url" inputMode="url" placeholder="https://drive.google.com/file/d/…"
              value={form.drive_url} onChange={(e) => patch({ drive_url: e.target.value })} />
          </Field>

          <Field label="Parent Event Link" hint="The RAW SOURCE event folder/file (optional) — goes into Parent Event Link.">
            <input className="sub-input" type="url" inputMode="url" placeholder="https://drive.google.com/drive/folders/…"
              value={form.parent_event_url} onChange={(e) => patch({ parent_event_url: e.target.value })} />
          </Field>

          <Field label="Parent event" hint={parentOptHint}>
            <select className="sub-select" value={form.parent_event_id}
              onChange={(e) => patch({ parent_event_id: e.target.value })}>
              <option value="">
                Automatic — matched event if the name matches one, else {monthLabel}
              </option>
              {parentEvents.length > 0 && (
                <optgroup label="Events — newest first">
                  {parentEvents.map((o) => (
                    <option key={o.task_id} value={o.task_id}>{parentOptLabel(o)}</option>
                  ))}
                </optgroup>
              )}
              {parentMonths.length > 0 && (
                <optgroup label="Month parents">
                  {parentMonths.map((o) => (
                    <option key={o.task_id} value={o.task_id}>{parentOptLabel(o)}</option>
                  ))}
                </optgroup>
              )}
            </select>
          </Field>

          <Field label="Task name" required
            hint={scDraft
              ? "Name the re-edit after ITS new hook — the title is fully free (the chance marker travels in the Second Chance Of field and the description, not the name)."
              : form.task_name && form.task_name === autoName.current
              ? "Auto-filled from the Drive item in the team's title convention — edit freely."
              : "Required at create — a Drive link prefills it at preview; with no link, type it."}>
            {scDraft && scDraft.original_title && (
              <div className="sub-sc-ref" title="Reference only — deliberately not inserted into the name field.">
                Original ({scDraft.chance_ordinal ? `retrying toward its ${scDraft.chance_ordinal} chance` : "being retried"}):
                {" "}<b>{scDraft.original_title}</b>
              </div>
            )}
            <input className="sub-input" type="text"
              placeholder={scDraft ? "Name the new cut — its own hook, not the original's" : "[IG] What the video is about | June - 2026"}
              value={form.task_name} onChange={(e) => patch({ task_name: e.target.value })} />
          </Field>

          <Field label="Description" hint="Optional — supports Markdown, so links like [1:13:17](https://…) render as clickable on the ClickUp ticket.">
            <div className="sub-md-toolbar">
              <div className="sub-md-left">
                <button type="button" className="sub-md-btn" onClick={openLinkPrompt}
                  title="Select a timestamp like 1:13:17, then add the URL — or click with nothing selected to enter both.">
                  ↗ Insert link
                </button>
                <span className="sub-md-note">Markdown</span>
              </div>
              <div className="sub-seg sub-md-seg" role="group" aria-label="Description view">
                <button type="button" className={"sub-seg-btn" + (descView === "write" ? " active" : "")}
                  aria-pressed={descView === "write"} onClick={() => setDescView("write")}>Write</button>
                <button type="button" className={"sub-seg-btn" + (descView === "preview" ? " active" : "")}
                  aria-pressed={descView === "preview"} onClick={() => setDescView("preview")}>Preview</button>
              </div>
            </div>

            {linkUI && (
              <div className="sub-link-pop">
                {!linkUI.hasSel && (
                  <input className="sub-input sub-link-in" type="text" placeholder="Link text (e.g. 1:13:17)"
                    autoFocus value={linkUI.label}
                    onChange={(e) => setLinkUI((s) => ({ ...s, label: e.target.value }))}
                    onKeyDown={(e) => { if (e.key === "Escape") cancelLink(); }} />
                )}
                <input className="sub-input sub-link-in" type="url" inputMode="url" placeholder="https://…"
                  autoFocus={linkUI.hasSel} value={linkUI.url}
                  onChange={(e) => setLinkUI((s) => ({ ...s, url: e.target.value }))}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") { e.preventDefault(); confirmLink(); }
                    if (e.key === "Escape") cancelLink();
                  }} />
                <button type="button" className="sub-link-btn sub-link-go" disabled={!linkUI.url.trim()}
                  onClick={confirmLink}>Insert</button>
                <button type="button" className="sub-link-btn sub-link-cancel" onClick={cancelLink}>Cancel</button>
                {linkUI.hasSel && <span className="sub-link-ctx">wraps “{linkUI.label}”</span>}
              </div>
            )}

            {descView === "write" ? (
              <textarea ref={descRef} className="sub-input sub-textarea" rows={form.description ? 7 : 2}
                placeholder="Notes for whoever picks this up… Markdown supported — e.g. [1:13:17](https://youtu.be/…)"
                value={form.description} onChange={(e) => patch({ description: e.target.value })} />
            ) : (
              <div className="sub-mdp-wrap"><MarkdownPreview text={form.description} /></div>
            )}
          </Field>

          <div className="sub-row3">
            <Field label="Platform" required>
              <select className="sub-select" value={form.platform_id}
                onChange={(e) => patch({ platform_id: e.target.value })}>
                <option value="">Select platform…</option>
                {platforms.map((o) => <option key={o.id} value={o.id}>{o.label}</option>)}
              </select>
            </Field>
            <Field label="Status"
              hint={scDraft
                ? "The target platform list's own workflow — narrower than the events pipeline."
                : "New tickets enter at standby."}>
              <select className="sub-select" value={form.status}
                onChange={(e) => patch({ status: e.target.value })}>
                {statuses.map((s) => <option key={s.status} value={s.status}>{s.status}</option>)}
              </select>
            </Field>
            <Field label="Start / Due" hint={(ctx && ctx.drive_configured) ? "Drive createdTime." : "Defaults to today."}>
              <input className="sub-input" type="date" value={form.start_due}
                onChange={(e) => patch({ start_due: e.target.value })} />
            </Field>
          </div>

          <Field label="Submission type">
            <div className="sub-seg">
              {[["standard", "Standard"], ["repurposed", "Repurposed"]].map(([v, l]) => (
                <button key={v} type="button" className={"sub-seg-btn" + (form.submission_type === v ? " active" : "")}
                  onClick={() => patch({ submission_type: v })}>{l}</button>
              ))}
            </div>
            <div className="sub-microcopy">
              {repurposed
                ? "Repurposed → pick the original owner as Ideator (assignee stays the Drive owner)."
                : "Standard → you (the signed-in creator) are the Ideator; the Drive owner is the Assignee."}
            </div>
          </Field>

          <div className="sub-row2">
            <Field label="Assignee" required
              hint={(ctx && ctx.drive_configured)
                ? "Auto: the Drive owner when a link resolves, else you — override here. Every ticket needs one."
                : "Defaults to you (signed in) — pick someone else if you're filing for them."}>
              <select className="sub-select" value={form.assignee_user_id}
                onChange={(e) => patch({ assignee_user_id: e.target.value })}>
                <option value="">{(ctx && ctx.drive_configured) ? "Auto (Drive owner, else you)" : "Auto (you — signed in)"}</option>
                {members.map((m) => <option key={m.id} value={m.id}>{m.username}</option>)}
              </select>
            </Field>
            <Field label={repurposed ? "Ideator — OG owner" : "Ideator"} required={repurposed}
              hint={repurposed ? "Required for repurposed." : "Defaults to you (the signed-in creator)."}>
              <select className="sub-select" value={form.ideator_user_id}
                onChange={(e) => patch({ ideator_user_id: e.target.value })}>
                <option value="">{repurposed ? "Select OG owner…" : "Auto (signed-in creator)"}</option>
                {members.map((m) => <option key={m.id} value={m.id}>{m.username}</option>)}
              </select>
            </Field>
          </div>

          <div className="sub-actions">
            <button className="sub-btn sub-btn-primary" disabled={!canPreview || phase === "previewing"}
              onClick={doPreview}>
              {phase === "previewing" ? "Resolving…" : preview ? "Re-preview" : "Preview ticket"}
            </button>
            {(preview || result) && (
              <button className="sub-btn sub-btn-ghost" onClick={reset}>Reset</button>
            )}
          </div>
        </div>

      {err && <div className="sub-banner sub-banner-err">{err}</div>}

      {preview && !result && (
        <PreviewCard preview={preview} phase={phase} onCreate={doCreate}
          parentSelected={parentSelected} onParentPick={setParentPick} />
      )}

      {result && <ResultCard result={result} onAgain={reset} />}
    </div>
  );
}

/* ---- context strip: Drive auto-resolve state + this month's parent ---- */
function ContextStrip({ ctx }) {
  const mp = ctx.monthly_parent || {};
  return (
    <div className="sub-status">
      <span className={"sub-pip " + (ctx.drive_configured ? "ok" : "off")}>
        <span className="sub-pip-dot" />
        Drive auto-resolve {ctx.drive_configured ? "on" : "off"}
      </span>
      <span className="sub-pip muted">
        <span className="sub-pip-dot" />
        Parent “{mp.label}” {mp.exists ? "ready" : "will be created"}
      </span>
      <span className="sub-pip muted">
        <span className="sub-pip-dot" />
        New tickets → “{ctx.default_status}”
      </span>
    </div>
  );
}

/* ---- field wrapper ---- */
function Field({ label, hint, required, error, children }) {
  return (
    <label className="sub-field">
      <div className="sub-label">{label}{required && <span className="sub-req">required</span>}</div>
      {children}
      {error
        ? <div className="sub-hint" style={{ color: "#b3261e", fontWeight: 600 }}>{error}</div>
        : hint && <div className="sub-hint">{hint}</div>}
    </label>
  );
}

/* ---- resolved-plan card (the confirm gate) ---- */
function PreviewCard({ preview: p, phase, onCreate, parentSelected: selected, onParentPick }) {
  // Second-chance drafts are STANDALONE — the parent-plan row would describe
  // a write that will not happen (review-caught: the operator confirmed a
  // card claiming a monthly parent). State the actual placement instead —
  // the SERVER-resolved target list (the operator's Platform choice; the
  // origin channel no longer decides placement), so the confirm card can
  // never claim a list the write won't use.
  const scPlan = p && p.second_chance ? (
    <Row k="Placement" v={`STANDALONE task in the ${
      p.second_chance.list_name || "chosen platform's"
    } list — no parent task; the event rides the Parent Event Link field`} full />
  ) : null;
  const scPointer = p && p.second_chance ? (
    <Row k="Second Chance Of" v={p.second_chance.post_id} full />
  ) : null;
  const sd = p.start_due || {};
  const mp = p.monthly_parent || {};
  const pp = p.parent_plan || null;
  const candidates = (pp && pp.candidates) || [];
  const monthlyLabel = `${mp.label} ${mp.exists ? "(exists)" : "(will be created)"}`;
  // An operator override from the Parent-event dropdown. Its name is the one the
  // server just read back off the live ClickUp task, so the confirm step always
  // names the parent the write will actually use.
  const override = (pp && pp.source === "manual_override" && pp.event) ? pp.event : null;
  const selectedLabel = override ? override.name
    : selected === "monthly" ? monthlyLabel
    : (candidates.find((c) => `event:${c.task_id}` === selected) || {}).name || "—";
  const person = (x) => x ? `${x.username}${x.source ? ` · ${SRC[x.source] || x.source}` : ""}` : "—";
  return (
    <div className="sub-preview card-surface">
      <div className="sub-prev-head">
        <div>
          <div className="eyebrow">Resolved ticket — review before writing</div>
          <div className="sub-prev-title">{p.task_name || <em className="sub-miss">— unnamed —</em>}{p.task_name_is_suggested && <span className="sub-tag">from the Drive asset</span>}</div>
        </div>
        <span className={"sub-ready " + (p.ready ? "ok" : "no")}>{p.ready ? "Ready" : "Not ready"}</span>
      </div>

      <div className="sub-prev-grid">
        <Row k="Platform" v={p.platform ? p.platform.label : <em className="sub-miss">— none —</em>} />
        <Row k="Status" v={p.status} />
        <Row k="Assignee" v={person(p.assignee)} />
        <Row k="Ideator" v={person(p.ideator)} />
        <Row k="Start / Due" v={sd.iso ? `${sd.iso} · ${SRC[sd.source] || sd.source}` : <em className="sub-miss">—</em>} />
        {scPlan || <Row k="Parent" v={(override || candidates.length > 0)
          ? <><b>{selectedLabel}</b>{override && <span className="sub-tag">you chose this</span>}</>
          : monthlyLabel} />}
        {scPointer}
        <Row k="Final Asset Link" v={p.final_asset_link
          ? <Link url={p.final_asset_link} />
          : <span className="sub-muted">— none yet (optional; add it in ClickUp when the edit lands)</span>} full />
        <Row k="Parent Event Link" v={p.parent_event_link
          ? <Link url={p.parent_event_link} />
          : <span className="sub-muted">— none (optional raw source)</span>} full />
        <Row k="Live Link" v={<span className="sub-muted">— left empty (set at publish)</span>} full />
        {p.description && (
          <Row k="Description" v={
            <span className="sub-desc-prev">{p.description.length > 220
              ? p.description.slice(0, 220) + `… (${p.description.length} chars — full text lands on the ticket)`
              : p.description}</span>} full />
        )}
      </div>

      {override && (
        <div className="sub-parent-pick">
          <div className="sub-label">
            Parent chosen on the form — this ticket will be created under:
          </div>
          <div className="sub-parent-opt">
            <span><b>{override.name}</b> <span className="sub-muted">
              — {override.kind === "month" ? "month parent" : "event"}, picked from the Parent
              event dropdown{candidates.length > 0 ? "; it overrides the name match below" : ""}.
              Clear the dropdown to go back to automatic.</span></span>
          </div>
          {candidates.length > 0 && (
            <div className="sub-muted">
              Name match{candidates.length === 1 ? "" : "es"} not used:{" "}
              {candidates.map((c) => c.name).join(", ")}
            </div>
          )}
        </div>
      )}

      {!override && candidates.length > 0 && (
        <div className="sub-parent-pick">
          <div className="sub-label">
            This ticket's name matches {candidates.length === 1 ? "a recent event" : "recent events"} —
            pick where it lives:
          </div>
          {candidates.map((c) => (
            <label key={c.task_id} className="sub-parent-opt">
              <input type="radio" name="parent-pick" value={`event:${c.task_id}`}
                checked={selected === `event:${c.task_id}`}
                onChange={() => onParentPick(`event:${c.task_id}`)} />
              <span><b>{c.name}</b> <span className="sub-muted">— matched event: {c.why}</span></span>
            </label>
          ))}
          <label className="sub-parent-opt">
            <input type="radio" name="parent-pick" value="monthly"
              checked={selected === "monthly"}
              onChange={() => onParentPick("monthly")} />
            <span>Monthly parent — <b>{mp.label}</b> <span className="sub-muted">
              {mp.exists ? "(exists)" : "(will be created)"} · the default when it's not event footage</span></span>
          </label>
        </div>
      )}

      {p.warnings && p.warnings.length > 0 && (
        <ul className="sub-list sub-list-warn">{p.warnings.map((w, i) => <li key={i}>{w}</li>)}</ul>
      )}
      {p.errors && p.errors.length > 0 && (
        <ul className="sub-list sub-list-err">{p.errors.map((e, i) => <li key={i}>{e}</li>)}</ul>
      )}

      <div className="sub-confirm">
        {p.ready
          ? <span className="sub-confirm-note">Reviewed the ticket above? This writes it to ClickUp.</span>
          : <span className="sub-confirm-note err">Fix the items above, then re-preview.</span>}
        <button className="sub-btn sub-btn-create" disabled={!p.ready || phase === "creating"} onClick={onCreate}>
          {phase === "creating" ? "Creating…" : "Create ticket in ClickUp"}
        </button>
      </div>
    </div>
  );
}

/* ---- success card with read-back Ideator verification ---- */
function ResultCard({ result: r, onAgain }) {
  // Second-chance drafts carry their own verification block (draft/status/
  // ideator + verified). A failed read-back must read as a FAILURE — the
  // review caught this card showing a clean ✓ over dropped fields.
  if (r.second_chance) {
    const v = r.verification || {};
    const dv = v.draft || {};
    const ok = !!v.verified;
    const problems = (dv.problems || []).concat(
      v.status && v.status.verified === false ? ["status did not persist"] : [],
      v.ideator && v.ideator.verified === false ? ["Ideator did not persist"] : []);
    return (
      <div className="sub-result card-surface">
        <div className="sub-result-head">
          <span className={"sub-check" + (ok ? "" : " sub-check-bad")}>{ok ? "✓" : "✗"}</span>
          <div>
            <div className="sub-prev-title">
              {ok ? "Draft ticket created and verified"
                  : "Ticket created — VERIFICATION FAILED"}
            </div>
            <div className="sub-muted">{r.task_name}</div>
          </div>
        </div>
        {!ok && (
          <div className="sub-banner sub-banner-err">
            <b>The ticket exists but the read-back found problems — check it in
            ClickUp before retrying (a retry would create a second ticket):</b>
            <ul>{problems.map((x, i) => <li key={i}>{x}</li>)}</ul>
          </div>
        )}
        <div className="sub-prev-grid">
          <Row k="Placement" v={`standalone in the ${(r.second_chance.list || {}).name || "platform"} list${ok ? "  ✓ verified" : ""}`} />
          <Row k="Second Chance Of" v={`${r.second_chance.post_id}${dv.second_chance_value === r.second_chance.post_id ? "  ✓ persisted" : ""}`} />
          <Row k="Status" v={`${r.status || "—"}${v.status && v.status.verified ? "  ✓ verified" : ""}`} />
          <Row k="Assignee" v={r.assignee ? r.assignee.username : "—"} />
          <Row k="Platform" v={r.platform ? r.platform.label : "—"} />
          <Row k="ClickUp" v={<Link url={r.task_url} label="Open ticket ↗" />} full />
        </div>
        <button className="sub-btn" onClick={onAgain}>Create another</button>
      </div>
    );
  }
  const iv = r.ideator_verification;
  const sv = r.status_verification;
  const pv = r.parent_verification;
  const mp = r.monthly_parent || {};
  const parent = r.parent || null;
  // `kind` — not `mode` — decides the wording: a hand-picked MONTH parent also
  // arrives as mode "event" (a specific chosen task), and calling "July - 2026"
  // an event parent would be simply false.
  const parentKind = parent ? (parent.kind || (parent.mode === "event" ? "event" : "month")) : null;
  const parentNoun = parentKind === "month" ? "month parent" : "event parent";
  const parentLabel = parent
    ? `${parent.label}${parent.mode === "event" ? ` · ${parentNoun}` : ""}${parent.created ? " · created now" : ""}`
    : `${mp.label}${mp.created ? " · created now" : ""}`;
  return (
    <div className="sub-result card-surface">
      <div className="sub-result-head">
        <span className="sub-check">✓</span>
        <div>
          <div className="sub-prev-title">Ticket created</div>
          <div className="sub-muted">{r.task_name}</div>
        </div>
      </div>

      <div className="sub-prev-grid">
        <Row k="Status" v={`${r.status}${sv && sv.verified ? (sv.corrected ? "  ✓ verified (corrected)" : "  ✓ verified") : ""}`} />
        <Row k="Assignee" v={r.assignee ? r.assignee.username : "—"} />
        <Row k="Platform" v={r.platform ? r.platform.label : "—"} />
        <Row k="Parent" v={`${parentLabel}${pv && pv.verified ? "  ✓ verified" : ""}`} />
        <Row k="ClickUp" v={<Link url={r.task_url} label="Open ticket ↗" />} full />
      </div>

      {parent && parent.mode === "event" && (
        <div className={"sub-verify " + (pv && pv.verified ? "ok" : "no")}>
          {pv && pv.verified
            ? <>Filed under the {parentNoun} <b>{parent.label}</b> ({parent.why || "confirmed match"}) — read back from ClickUp after write.</>
            : <><b>Parent could not be verified.</b> Asked for “{parent.label}”, ClickUp shows a different parent. Open the ticket and move it by hand.</>}
        </div>
      )}
      {parent && parent.mode === "monthly" && pv && !pv.verified && (
        <div className="sub-verify no">
          <b>Parent could not be verified.</b> The ticket may not sit under “{parent.label}” — check it in ClickUp.
        </div>
      )}

      {r.ideator && (
        <div className={"sub-verify " + (iv && iv.verified ? "ok" : "no")}>
          {iv && iv.verified
            ? <>Ideator <b>{r.ideator.username}</b> verified — read back from ClickUp after write.</>
            : <><b>Ideator could not be verified.</b> ClickUp didn't persist {r.ideator.username}{iv && iv.error ? ` (${iv.error})` : ""}. Open the ticket and set the Ideator by hand.</>}
        </div>
      )}

      {sv && sv.verified && sv.corrected && (
        <div className="sub-verify ok">
          A ClickUp automation moved this ticket to “{sv.initial_persisted}” right after
          create — it was moved back to <b>{sv.expected}</b> and re-verified.
        </div>
      )}
      {sv && !sv.verified && (
        <div className="sub-verify no">
          <b>Status did not persist.</b> Asked for “{sv.expected}”, ClickUp shows “{sv.persisted || "—"}”
          {sv.corrected ? " even after a corrective update" : ""}. Open the ticket and set it by hand.
        </div>
      )}

      {r.warnings && r.warnings.length > 0 && (
        <ul className="sub-list sub-list-warn">{r.warnings.map((w, i) => <li key={i}>{w}</li>)}</ul>
      )}

      <div className="sub-actions">
        <button className="sub-btn sub-btn-primary" onClick={onAgain}>Create another</button>
      </div>
    </div>
  );
}

const SRC = {
  drive_owner: "from Drive owner", manual: "manual", session: "you (signed in)",
  drive_created: "from Drive createdTime", default_today: "defaulted to today",
};

function Row({ k, v, full }) {
  return (
    <div className={"sub-prev-row" + (full ? " full" : "")}>
      <span className="sub-prev-k">{k}</span>
      <span className="sub-prev-v">{v}</span>
    </div>
  );
}

function Link({ url, label }) {
  const safe = safeHref(url);
  if (!safe) return <span className="sub-muted">—</span>;
  return <a className="sub-link" href={safe} target="_blank" rel="noopener noreferrer">{label || url}</a>;
}

/* ---- read-only Markdown preview (links + bold + bullets) ----
   A deliberately small renderer — the goal is to show links as they'll appear in
   ClickUp, not to be a full Markdown engine (that's the deferred Option B). It
   builds React nodes (never dangerouslySetInnerHTML) and routes every link through
   safeHref, so it can't inject markup or unsafe URLs. A URL that safeHref rejects
   (e.g. no protocol) stays raw — a visible cue to the author that it won't link. */
function mdInline(text) {
  const out = [];
  const re = /\[([^\]]+)\]\(([^)\s]+)\)|\*\*([^*]+)\*\*/g;
  let last = 0, m, k = 0;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) out.push(text.slice(last, m.index));
    if (m[1] !== undefined) {
      const href = safeHref(m[2]);
      out.push(href
        ? <a key={k++} className="sub-mdp-link" href={href} target="_blank" rel="noopener noreferrer">{m[1]}</a>
        : `[${m[1]}](${m[2]})`);
    } else {
      out.push(<strong key={k++}>{m[3]}</strong>);
    }
    last = re.lastIndex;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

function MarkdownPreview({ text }) {
  const src = (text || "").replace(/\r\n/g, "\n");
  if (!src.trim()) return <div className="sub-mdp empty">Nothing to preview yet — write some notes on the left.</div>;
  const lines = src.split("\n");
  const blocks = [];
  let i = 0, key = 0;
  const bullet = (s) => /^\s*[-*]\s+(.*)$/.exec(s);
  while (i < lines.length) {
    if (bullet(lines[i])) {
      const items = [];
      while (i < lines.length && bullet(lines[i])) {
        items.push(<li key={items.length}>{mdInline(bullet(lines[i])[1])}</li>);
        i++;
      }
      blocks.push(<ul key={key++} className="sub-mdp-ul">{items}</ul>);
    } else if (lines[i].trim() === "") {
      blocks.push(<div key={key++} className="sub-mdp-sp" />);
      i++;
    } else {
      blocks.push(<p key={key++} className="sub-mdp-p">{mdInline(lines[i])}</p>);
      i++;
    }
  }
  return <div className="sub-mdp">{blocks}</div>;
}

Object.assign(window, { SubmitScreen });
