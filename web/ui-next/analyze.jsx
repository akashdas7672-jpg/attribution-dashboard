/* ============================================================
   analyze.jsx — Track B "Analyze this winner" (shared block).

   Collapsed: one button. Click → POST /api/analyze (a cached result returns
   instantly; otherwise the job starts) → poll GET /api/analysis until
   done/failed. The result panel is READ-ONLY insight; the only action out is
   "Draft reformat ticket", which prefills the existing Create Ticket
   confirm-before-write flow — a human reviews the plan and clicks create,
   always. Used on the Insights winner panels.
   ============================================================ */
const { useState, useEffect, useRef } = React;

const ANZ_MONTHS = ["January", "February", "March", "April", "May", "June",
  "July", "August", "September", "October", "November", "December"];
const ANZ_TAGS = [["youtube", "YT"], ["linkedin", "LinkedIn"], ["facebook", "FB"],
  ["tiktok", "TikTok"], ["instagram", "IG"], ["snapchat", "Snap"], ["thread", "Threads"]];

function anzTag(platform) {
  const p = (platform || "").toLowerCase();
  const hit = ANZ_TAGS.find(([k]) => p.includes(k));
  return hit ? hit[1] : (platform || "Asset");
}

/* Caption → short title for the ticket-name convention (hashtags out, one line). */
function anzShortTitle(caption) {
  let s = String(caption || "").split("\n")[0]
    .replace(/#[\wÀ-￿]+/g, "").replace(/\s{2,}/g, " ").trim();
  if (!s) return "Winner";
  if (s.length > 60) {
    const cut = s.slice(0, 60);
    const sp = cut.lastIndexOf(" ");
    s = (sp > 30 ? cut.slice(0, sp) : cut).trim() + "…";
  }
  return s;
}

/* The prefill for the EXISTING Create Ticket flow — convention-true name
   ("[YT] Reformat — <title> | June - 2026") + the proposal as description. */
function anzDraftPrefill(post, result, ref) {
  const d = new Date();
  const month = `${ANZ_MONTHS[d.getMonth()]} - ${d.getFullYear()}`;
  const title = anzShortTitle(post.caption || post.display_title);
  const lines = [
    'Reformat proposal — drafted from Pulse "Analyze this winner" (model-suggested, human-approved).',
    "",
    `Source post: ${post.permalink || post.post_id} (${post.platform || "?"}${post.post_format ? " " + post.post_format : ""})`,
  ];
  if (result.context_line) lines.push(`Source performance: ${result.context_line}`);
  if (result.retrieval && result.retrieval.via) {
    lines.push(`(analysis ran on the ${result.retrieval.via} version of this creative)`);
  }
  lines.push("", `Target platform: ${ref.platform}`, "");
  // A withheld rationale must not become an empty "Approach:" heading in a real
  // ticket — say why there is none, so the editor works from the cut, not from
  // prose that was withheld for quoting nothing.
  lines.push("Approach:", ref.rationale_withheld
    ? "(none — the model's rationale quoted nothing in the post and was withheld. "
      + "Only the cut below remains; the angle is yours to decide.)"
    : ref.rationale);
  // A rejected cut used to leave nothing behind — the ticket simply had no EDL
  // block, exactly like a repost/static post that legitimately never had one.
  // That silence read as "no cut here" when the truth is "the model proposed a
  // cut and it didn't check out". Say which.
  if (ref.edl_withheld) {
    lines.push("", `EDL: withheld — the model proposed a cut, but it gave ${ref.edl_withheld}. `
      + "Nothing here is a verified timestamp, so no cut is listed.");
  }
  if (ref.edl && ref.edl.length) {
    // Carry the cut's receipt into the ticket verbatim. Without it the ticket
    // asserted the cut was "from the actual media" unconditionally — false for
    // YouTube, where the media is never downloaded and nothing can be checked.
    lines.push("", ref.edl_checked
      ? `EDL (timestamps from the source video; ${ref.edl_checked}):`
      : "EDL (timestamps from the source video):");
    // A note the gate withheld is blank on the payload, so writing it straight
    // would leave "0:31 → 0:33 — " in a real ticket: an editor reads that as a
    // cut nobody bothered to describe, not as one whose description quoted
    // words the post never said. Say which it is.
    ref.edl.forEach((seg) => lines.push(seg.note_withheld
      ? `- ${seg.in} → ${seg.out} — (note withheld — it quoted words this post never says)`
      : `- ${seg.in} → ${seg.out} — ${seg.note}`));
  }
  const why = (result.analysis && result.analysis.why_it_works) || [];
  const whyWithheld = (result.evidence_gate || {}).why_withheld || 0;
  if (why.length || whyWithheld) {
    lines.push("", "Why the original works:");
    why.forEach((w) => lines.push(`- ${w}`));
    if (whyWithheld) {
      lines.push(`- (${whyWithheld} more item${whyWithheld > 1 ? "s" : ""} withheld — `
        + `it quoted this post but didn't match the transcript closely enough to `
        + `verify. Could be a real paraphrase or an invented quote — the check `
        + `can't tell the two apart, so it's left out rather than shown either way.)`);
    }
  }
  return {
    task_name: `[${anzTag(ref.platform)}] Reformat — ${title} | ${month}`,
    description: lines.join("\n"),
  };
}

const ANZ_FAIL_HINTS = {
  no_token: "Instagram media access isn't configured on this deployment.",
  no_vertex: "Vertex AI credentials aren't configured on this deployment.",
  no_path: null, // the server message is already the full honest story
};

/* A rejected cut normally states itself on its own card (`ref.edl_withheld`).
   When the card is ALSO dropped — its rationale quoted nothing either — that
   marker has no card to sit on, and the panel used to render byte-for-byte
   like a post that never proposed a cut. This says it instead. Deliberately
   does not name the defect: the reasons are per-cut and these cards are gone,
   so the honest aggregate claim is "a cut was proposed and it did not hold up",
   not a specific one borrowed from whichever card happened to be last. */
function AnzUnshownCuts({ n }) {
  if (!n) return null;
  return (
    <div className="anz-abstain-sub">
      {n === 1
        ? "A cut was proposed here too, and it didn't check out against this media"
        : `${n} cuts were proposed here too, and none of them checked out against this media`}
      {" "}— the timestamps went with the rest, so nothing above came from a cut list.
    </div>
  );
}

const ANZ_CTA_DEFAULT = "Analyze this winner ✨";
const ANZ_HINT_DEFAULT = "One Gemini pass over the actual published media — why it works, plus 2 reformat proposals. ~30–60s, about a cent. Cached after the first run.";

/* Used by the Insights panels (reformat-first framing). Props beyond post/context:
     • cta / hint — the collapsed button's label + tooltip (reframe per surface).
     • unavailable {reason, note} — when this deployment honestly can't retrieve
       this winner's media (e.g. IG without the Meta token), show the reason in
       place of the button instead of inviting a click that will only fail.
     • autoload — surface an already-cached result on mount (one cheap GET, no
       Gemini call). For the single selected winner; never for N winner
       cards, which stay click-to-load. */
function AnalyzeBlock({ post, context, cta, hint, unavailable, autoload }) {
  const T = window.TRACKER;
  const [st, setSt] = useState(null);   // null = collapsed (never asked)
  const timer = useRef(null);
  const live = useRef(true);
  const label = cta || ANZ_CTA_DEFAULT;
  const tip = hint || ANZ_HINT_DEFAULT;

  useEffect(() => {
    live.current = true;
    return () => { live.current = false; clearTimeout(timer.current); };
  }, []);
  // A different post in the same slot (Insights selection) resets the block. With
  // autoload, also show an already-cached result up front so a previously-analyzed
  // winner isn't a blank button; uncached/failed/unavailable stays collapsed.
  useEffect(() => {
    setSt(null);
    clearTimeout(timer.current);
    if (!autoload || unavailable) return;
    T.analysis(post.post_id).then((d) => {
      if (!live.current || !d) return;
      if (d.state === "done" || d.state === "running") {
        setSt(d);
        if (d.state === "running") timer.current = setTimeout(poll, 2500);
      }
    }).catch(() => { /* leave collapsed — the button still works */ });
  }, [post.post_id]);

  const poll = () => {
    T.analysis(post.post_id).then((d) => {
      if (!live.current) return;
      setSt(d);
      if (d.state === "running") timer.current = setTimeout(poll, 2500);
    }).catch((e) => live.current && setSt({ state: "failed", error: e.message }));
  };

  const start = (force) => {
    setSt({ state: "running", started: true });
    T.analyze(post.post_id, context, force).then((d) => {
      if (!live.current) return;
      setSt(d);
      if (d.state === "running") timer.current = setTimeout(poll, 2500);
    }).catch((e) => live.current && setSt({ state: "failed", error: e.message }));
  };

  const draft = (ref) => {
    window.__SUBMIT_PREFILL = anzDraftPrefill(post, st, ref);
    (window.__nav || (() => {}))({ screen: "submit" });
  };

  // Honest up front: this deployment can't retrieve this winner's media (e.g. an
  // IG winner with no Meta token here). Show the reason; don't invite a dead click.
  if (unavailable) {
    const hintCopy = ANZ_FAIL_HINTS[unavailable.reason];
    return (
      <div className="anz-wrap anz-panel">
        <div className="anz-note">
          <b>{unavailable.note || "Reformat isn't available on this deployment."}</b>
          {hintCopy ? <div className="anz-note-sub">{hintCopy}</div> : null}
        </div>
      </div>
    );
  }

  if (!st) {
    return (
      <div className="anz-wrap">
        <button className="anz-btn" onClick={() => start(false)} title={tip}>
          {label}
        </button>
      </div>
    );
  }

  if (st.state === "running") {
    return (
      <div className="anz-wrap anz-panel">
        <div className="anz-running">
          <span className="anz-spin" aria-hidden="true" />
          Watching the actual media… {st.elapsed_s ? `${st.elapsed_s}s` : ""}
          <span className="anz-running-sub">retrieval + one Gemini pass; ~30–60s for video</span>
        </div>
      </div>
    );
  }

  if (st.state === "failed") {
    const hint = ANZ_FAIL_HINTS[st.reason];
    return (
      <div className="anz-wrap anz-panel">
        <div className="anz-err">
          <b>Couldn't analyze this one.</b> {st.error}
          {hint ? <div className="anz-err-hint">{hint}</div> : null}
        </div>
        <button className="anz-btn anz-btn-ghost" onClick={() => start(false)}>Try again</button>
      </div>
    );
  }

  if (st.state !== "done") { // "none" after a server restart mid-run — honest reset
    return (
      <div className="anz-wrap">
        <button className="anz-btn" onClick={() => start(false)} title={tip}>{label}</button>
      </div>
    );
  }

  const a = st.analysis || {};
  const retrieval = st.retrieval || {};
  // Only the reformats that survived the server-side evidence gate reach here;
  // `withheld` is how many cited nothing in the creative and were dropped.
  const reformats = a.reformats || [];
  const withheld = (st.evidence_gate || {}).withheld || 0;
  const whyWithheld = (st.evidence_gate || {}).why_withheld || 0;
  // Cuts the gate rejected on a card that was then dropped for quoting nothing.
  // Those rejections have no card left to carry `edl_withheld`, so without this
  // the panel renders exactly like a post that never proposed a cut at all.
  const edlUnshown = (st.evidence_gate || {}).edl_withheld_unshown || 0;
  const transcript = a.transcript || [];
  const viaName = retrieval.via ? retrieval.via.charAt(0).toUpperCase() + retrieval.via.slice(1) : null;

  return (
    <div className="anz-wrap anz-panel" onClick={(e) => e.stopPropagation()}>
      {viaName && (
        <div className="anz-via">
          Analyzed via the {viaName} version of this creative — {post.platform} media isn't directly retrievable.
        </div>
      )}
      {(retrieval.notes || []).map((n, i) => <div key={i} className="anz-via">{n}</div>)}

      {/* The hook is NOT rendered here. It came back as a bare pull-quote in
          curly quotes with no speaker, and on real Facebook payloads it is
          verbatim the INTERVIEWER's words — which on a FounderHQ surface reads as
          Founder. The field still ships in the payload because archive_moments
          matches on it (so hook-derived n-grams can still surface there, as
          search anchors labelled "from this post's spoken words"); it just no
          longer stands alone as an unattributed quotation. */}
      {((a.why_it_works || []).length > 0 || whyWithheld > 0) && (
        <>
          {/* Honest sub-label: most of this block is NOT evidence-checked —
              much of what belongs here is visual ("shot at night on a wet
              road"), which no text matcher can confirm, so full grounding like
              the reformat rationales below would delete legitimate items. The
              one thing that IS checked in code: a claim that quotes this post
              gets checked against the actual transcript/hook. A quote that
              doesn't match closely enough is withheld — that can mean it was
              invented, or just that it paraphrases the transcript (an
              on-screen caption vs. the spoken audio, say) closely enough to
              look like a citation without matching one word-for-word. The
              check can't tell those apart, so it withholds rather than
              guessing which one it is. */}
          <div className="anz-sec">Why it works <span className="anz-sec-sub">the model's own read — not evidence-checked</span></div>
          <ul className="anz-why">
            {a.why_it_works.map((w, i) => <li key={i}>{w}</li>)}
          </ul>
          {whyWithheld > 0 && (
            <div className="anz-abstain-sub">
              {whyWithheld} more item{whyWithheld > 1 ? "s" : ""} withheld — quoted this post but didn't match the transcript closely enough to verify.
            </div>
          )}
        </>
      )}

      {reformats.length > 0 && (
        <>
          <div className="anz-sec">Reformat proposals <span className="anz-sec-sub">suggestions — a human drafts the ticket</span></div>
          {reformats.map((ref, i) => (
            <div key={i} className="anz-ref">
              <div className="anz-ref-head">
                <span className="anz-ref-plat">→ {ref.platform}</span>
                <button className="anz-draft" onClick={() => draft(ref)}
                  title="Prefills the Create Ticket form with this proposal — you review the plan and click create. Nothing is written until then.">
                  Draft reformat ticket →
                </button>
              </div>
              {/* The withheld-prose line says only that the prose is gone. It
                  used to add "the cut below points into the actual media" —
                  which contradicts the receipt underneath whenever the media's
                  length is unknown (every YouTube analysis), where nothing about
                  the cut could be checked. The receipt states what was verified;
                  this line does not pre-empt it. */}
              {ref.rationale_withheld ? (
                <div className="anz-ref-nore">
                  No grounded rationale — the model's reasoning for this one quoted
                  nothing in the post, so it was withheld. Only the cut below remains.
                </div>
              ) : (
                <>
                  <div className="anz-ref-rat">{ref.rationale}</div>
                  {ref.grounded_by && <div className="anz-ref-anchor">{ref.grounded_by}</div>}
                </>
              )}
              {/* A withheld cut is stated, not silently absent: without this a
                  rejected cut list rendered identically to a repost/static post
                  that never had one, and the card quietly asserted "no cut here"
                  about a cut the gate had just caught. */}
              {ref.edl_withheld && (
                <div className="anz-ref-nore">
                  Cut withheld — the model proposed a cut, but it gave {ref.edl_withheld},
                  so none of it is a verified timestamp.
                </div>
              )}
              {/* The cut's receipt is bound to the cut: nested, so it can never
                  render alone describing a table that isn't there. */}
              {(ref.edl || []).length > 0 && (
                <>
                  <table className="anz-edl">
                    <thead><tr><th>in</th><th>out</th><th>note</th></tr></thead>
                    <tbody>
                      {ref.edl.map((seg, j) => (
                        <tr key={j}><td>{seg.in}</td><td>{seg.out}</td><td>
                          {seg.note_withheld
                            ? <span className="anz-edl-nore">withheld — quoted words this post never says</span>
                            : seg.note}</td></tr>
                      ))}
                    </tbody>
                  </table>
                  {ref.edl_checked && <div className="anz-ref-anchor">{ref.edl_checked}</div>}
                </>
              )}
            </div>
          ))}
          {withheld > 0 && (
            <div className="anz-abstain">
              <b>{withheld} more proposal{withheld > 1 ? "s" : ""} withheld.</b>
              <div className="anz-abstain-sub">
                {withheld === 1 ? "It quoted" : "They quoted"} nothing from this post —
                no spoken line, no on-screen text — so
                {withheld === 1 ? " it was" : " they were"} dropped rather than shown
                as if grounded.
              </div>
              <AnzUnshownCuts n={edlUnshown} />
            </div>
          )}
        </>
      )}

      {/* Nothing to show. No section header here on purpose: a "Reformat
          proposals — suggestions" heading above an empty box promises something
          we do not have, which is the failure this gate exists to end. Covers
          withheld === 0 too — a model that returned no reformats at all used to
          leave this area silently absent, which reads as a rendering bug rather
          than the honest empty result it is. */}
      {reformats.length === 0 && (
        <div className="anz-abstain">
          <b>No grounded suggestion for this post.</b>
          <div className="anz-abstain-sub">
            {withheld > 0
              ? <>The model returned {withheld} reformat{withheld > 1 ? "s" : ""}, but
                  {withheld === 1
                    ? " it quoted nothing from this post"
                    : " none of them quoted anything from this post"} —
                  no spoken line, no on-screen text. Withheld rather than shown as
                  generic playbook advice.</>
              : <>The model returned no reformat proposals for this one.</>}
          </div>
          <AnzUnshownCuts n={edlUnshown} />
        </div>
      )}

      {transcript.length > 0 && (
        <details className="anz-tr">
          <summary>Transcript ({transcript.length} lines)</summary>
          <table className="anz-edl anz-tr-table">
            <tbody>
              {transcript.map((t, i) => (
                <tr key={i}><td className="anz-tr-t">{t.t}</td><td className="anz-tr-sp">{t.speaker}</td><td>{t.line}</td></tr>
              ))}
            </tbody>
          </table>
        </details>
      )}

      <div className="anz-foot">
        <span>
          {st.model} · ${(st.cost_usd || 0).toFixed(3)} · {st.analyzed_at ? new Date(st.analyzed_at).toLocaleDateString("en-US", { month: "short", day: "numeric" }) : ""}
          {st.analyzed_by && st.analyzed_by !== "anonymous" ? ` · by ${String(st.analyzed_by).split("@")[0]}` : ""}
        </span>
        <button className="anz-btn anz-btn-ghost" onClick={() => start(true)}
          title="Run the analysis again from scratch (the cached result is replaced).">Re-analyze</button>
      </div>
    </div>
  );
}

Object.assign(window, { AnalyzeBlock });
