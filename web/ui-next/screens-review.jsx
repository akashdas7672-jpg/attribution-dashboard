/* ============================================================
   screens-review.jsx — Review Queue, written for CREATIVES.

   The question a human answers here: "Do these show the same creative?"
   Ticket title + month + editor lead every surface; the matcher's verdicts
   render as plain-language tiers ("Visually identical", "Looks similar",
   "No confident match") with the full technical evidence (pHash distance,
   cosine, vision corroboration) demoted to hover tooltips. Accept states its
   consequence in plain words and stays confirm-before-write behind admin +
   WRITE_ENABLED; "Not a match" dismissals are local review state only (never
   a ClickUp write) so the queue is clearable. Filter + selected case live in
   the URL hash — every view is shareable.
   ============================================================ */
const { useState, useEffect, useMemo } = React;

const ABSTAIN_PLAIN = {
  no_orphan_asset: "There's no media on the ticket to compare against.",
  no_candidates: "No posts went out on the main handle in this ticket's window.",
  no_candidate_thumbnails: "The candidate posts have no retrievable thumbnails.",
  no_confident_layer:
    "None of the candidates cleared the bar automatically — compare the top-ranked posts by eye.",
  // text tier (title-hook vs caption) reasons
  below_threshold: "No caption reads like this ticket's title — ranked closest posts only.",
  ambiguous_top2: "Two posts' captions score almost identically — pick by eye.",
  caption_blocked: "Every candidate caption is hashtags-only; there's no text to match.",
  no_hook: "The ticket title has no usable hook text to match against captions.",
  candidate_contested: "Multiple tickets point at this same post — needs a human call.",
};

/* trailing "- April | 2026]"-style suffixes come off the display title; the
   month renders as its own metadata line instead. */
/* matches every observed suffix shape: "- February | 2026", "+ April | 2026]",
   "| April - 2026", "(IG Signal) + April | 2026]" -> the month/year tail goes. */
const MONTH_TAIL = /\s*[-+·|]?\s*\(?(January|February|March|April|May|June|July|August|September|October|November|December)\s*[-|]?\s*\d{4}\)?\]?\s*$/i;
// Audit stamps render as the email's local part: "rafael.hart", not the
// full address ("anonymous" passes through for unconfigured local dev).
const who = (email) => (email || "").split("@")[0] || "someone";

// Display label for a platform from either a platform key ("facebook") or a post
// URL (host substring) — FB/IG/YouTube/LinkedIn/… without a hardcoded ladder of
// literals. Returns null when unrecognizable, so callers fall back gracefully.
function platformLabel(input) {
  if (!input) return null;
  const s = String(input).toLowerCase();
  if (s.includes("facebook") || s.includes("fb.com") || s.includes("fb.watch")) return "Facebook";
  if (s.includes("instagram") || s.includes("instagr.am")) return "Instagram";
  if (s.includes("youtube") || s.includes("youtu.be")) return "YouTube";
  if (s.includes("linkedin") || s.includes("lnkd.in")) return "LinkedIn";
  if (s.includes("tiktok")) return "TikTok";
  if (s.includes("twitter") || s.includes("x.com")) return "X";
  if (s.includes("threads")) return "Threads";
  if (/^[a-z][a-z0-9_]*$/.test(s)) return s.charAt(0).toUpperCase() + s.slice(1);  // bare platform key
  return null;
}

function cleanTitle(t) {
  if (!t) return "(untitled ticket)";
  let s = t.trim().replace(MONTH_TAIL, "");
  return s.replace(/\]\s*$/, "]").trim() || t;
}

function tierOf(c) {
  if (c.decision !== "match") return { label: "No confident match", cls: "abstain" };
  if (c.accepted_by === "phash") return { label: "Visually identical — high confidence", cls: "high" };
  if (c.accepted_by === "title_exact") return { label: "Title matches the caption — high confidence", cls: "high" };
  if (c.accepted_by === "title_strong") return { label: "Title ~ caption — read both before accepting", cls: "mid" };
  return { label: "Looks similar — compare carefully", cls: "mid" };
}

function tierTooltip(c, tau) {
  const bits = [];
  if (c.best_phash_distance != null) {
    bits.push(`pHash distance ${c.best_phash_distance} (visual fingerprint; ≤ ${tau} = identical-level)`);
  }
  if (c.accepted_by === "agreement") bits.push("embedding top-1 and the vision check independently picked this post");
  if (c.method === "text") bits.push("text tier: the ticket's title hook scored against published captions (no imagery involved)");
  if (c.decision !== "match") bits.push("no layer cleared its threshold — ranked suggestions only");
  bits.push(`matcher tier: ${c.accepted_by || "abstain"}`);
  return bits.join(" · ");
}

function evTooltip(p, tau) {
  const ev = p.evidence;
  const bits = [
    `pHash ${ev.phash_distance == null ? "—" : ev.phash_distance} — lower = more visually identical (≤ ${tau} matches)`,
    `similarity ${ev.cosine == null ? "—" : ev.cosine.toFixed(3)} — embedding cosine, 1.0 = same image`,
  ];
  if (ev.text_score != null) bits.push(`title~caption ${ev.text_score.toFixed(2)} — text overlap, 1.0 = verbatim`);
  if (ev.hook_hit != null) bits.push(`vision check: ${ev.hook_hit ? "picked this post" : "did not pick this"}`);
  if (p.corroborated) bits.push("CORROBORATED: two independent signals agree");
  return bits.join("\n");
}

const fmtN = (n) => (n == null ? null : n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : n >= 1e3 ? (n / 1e3).toFixed(n >= 1e4 ? 0 : 1) + "K" : String(n));
const fmtDate = (iso) => (iso ? new Date(iso).toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" }) : "—");

/* ---- text tier (matcher/text_match.py) ----------------------------------
   These cases carry NO imagery: they matched the ticket's title hook against
   the published caption. The comparison a human makes is textual, so the pane
   leads with the two texts and only shows media if some happens to exist. */
const isTextTier = (c) => c && c.method === "text";

// Mirrors matcher/text_match.normalize's word handling closely enough to line
// the highlight up with what actually scored: lowercase, apostrophes dropped
// (so "don't" == "dont"), everything non-alphanumeric stripped.
const normWord = (w) => w.toLowerCase().replace(/[’‘']/g, "").replace(/[^a-z0-9]/g, "");

// Highlighting every shared "the"/"you" would be noise, not signal.
const HL_STOP = new Set(("the a an and or to of is it its in on for you your i me my we our "
  + "that this be are was so with as at but if not no do does did").split(" "));

function sharedTerms(hook, caption) {
  const cap = new Set(String(caption || "").split(/\s+/).map(normWord).filter(Boolean));
  const out = new Set();
  for (const w of String(hook || "").split(/\s+/)) {
    const n = normWord(w);
    if (n && n.length >= 3 && !HL_STOP.has(n) && cap.has(n)) out.add(n);
  }
  return out;
}

function Highlighted({ text, shared }) {
  if (!text) return null;
  return <>{text.split(/(\s+)/).map((piece, i) => {
    const n = normWord(piece);
    return n && shared.has(n)
      ? <mark key={i} className="rev-hl">{piece}</mark>
      : <span key={i}>{piece}</span>;
  })}</>;
}

function TextCompare({ hook, shown, matched, shownPlatform }) {
  const caption = (shown && shown.caption) || "";
  const shared = useMemo(() => sharedTerms(hook, caption), [hook, caption]);
  const score = shown && shown.evidence ? shown.evidence.text_score : null;
  return (
    <div className="rev-textcompare">
      <figure className="rev-tpanel">
        <figcaption>From the ticket (title)</figcaption>
        <p className="rev-ttext">{hook
          ? <Highlighted text={hook} shared={shared} />
          : <span className="rev-tempty">this ticket's title carries no hook text</span>}</p>
      </figure>
      <div className="rev-vs rev-vs-text" aria-hidden="true">{matched ? "=" : "?"}</div>
      <figure className={"rev-tpanel" + (matched ? "" : " rev-tpanel-dim")}>
        <figcaption>
          {matched ? (shownPlatform ? `Caption on ${shownPlatform}` : "Published caption") : "Closest caption"}
          {score != null && (
            <span className="rev-tscore" title="hook~caption overlap, 1.00 = verbatim">
              {score.toFixed(2)}
            </span>
          )}
          {!matched && <span className="rev-fig-flag">best guess only — didn't clear the bar</span>}
        </figcaption>
        <p className="rev-ttext">{caption
          ? <Highlighted text={caption} shared={shared} />
          : <span className="rev-tempty">this post has no caption stored</span>}</p>
      </figure>
    </div>
  );
}

/* Media is incidental on a text case — a thumbnail strip, never the subject. */
function MediaStrip({ c, shown }) {
  return (
    <div className="rev-strip">
      {c.orphan_image && <img className="rev-strip-thumb" src={c.orphan_image}
        alt={"ticket media for " + cleanTitle(c.note)} loading="lazy" />}
      {shown && shown.thumbnail && <img className="rev-strip-thumb" src={shown.thumbnail}
        alt={"candidate " + shown.candidate_id} loading="lazy" />}
      <span className="rev-strip-note">media on file — the match was made on text</span>
    </div>
  );
}

/* ---- ticket-side Drive asset (web/review.py /api/review/asset) ---------------
   The reviewer's window into the RAW files on the ticket — decisive for
   carousels, where one representative frame can't settle a match. One fetch per
   case (T.reviewAsset), shared by the compare's ticket figure and the full-width
   bundle grid. Every failure mode is spoken plainly; the Drive OAuth token stays
   server-side (thumbnails are proxied through /api/review/drive-thumb). */
const GLYPH = { image: "🖼", video: "🎬", audio: "🎵", pdf: "📄", folder: "📁" };
function glyphFor(mime) {
  const m = String(mime || "").toLowerCase();
  if (m.startsWith("image/")) return GLYPH.image;
  if (m.startsWith("video/")) return GLYPH.video;
  if (m.startsWith("audio/")) return GLYPH.audio;
  if (m.includes("pdf")) return GLYPH.pdf;
  if (m.includes("folder")) return GLYPH.folder;
  return "📎";
}

/* asset lifecycle -> one mode the two renderers switch on. `assetErr` is OUR
   endpoint failing; `asset.error` is Drive failing on a resolvable ticket. */
function assetMode(asset, assetErr) {
  if (assetErr) return "endpoint_error";
  if (!asset) return "loading";
  if (!asset.has_asset) return "none";
  if (asset.error) return "drive_error";
  if (asset.kind === "folder" && asset.bundle) return "folder";
  if (asset.kind === "file" && asset.thumb_url) return "file";
  return "linkonly"; // out-of-allowlist, Drive unconfigured, or no thumbnail
}

/* An <img> that speaks up instead of leaving a broken frame: on load error it
   renders `fallback` (an honest message or a placeholder tile). */
function DriveThumb({ src, alt, className, fallback }) {
  const [failed, setFailed] = useState(false);
  if (failed || !src) return fallback;
  return <img className={className} src={src} alt={alt || ""} loading="lazy"
              onError={() => setFailed(true)} />;
}

const OpenInDrive = ({ url, label }) => url ? (
  <a className="sub-link" href={url} target="_blank" rel="noopener noreferrer">{label || "Open in Drive"} ↗</a>
) : null;

/* The line under the ticket figure (and the whole ticket-asset affordance on a
   text case): a state-appropriate note + the always-there Open-in-Drive link.
   `suppressNone` lets the visual hero own the "no asset" message so it isn't said twice. */
function TicketAssetFoot({ mode, asset, url, suppressNone }) {
  if (mode === "folder") return null;  // the bundle header owns the folder's Open-in-Drive
  let note = null;
  if (mode === "none" && !suppressNone) note = "No asset on this ticket.";
  else if (mode === "loading") note = "Reading the ticket's files…";
  else if (mode === "endpoint_error") note = "Couldn't load the ticket asset.";
  else if (mode === "drive_error") note = (asset && asset.error) || "Couldn't load preview — open in Drive.";
  else if (mode === "linkonly")
    note = asset && asset.configured === false
      ? "Drive preview isn't configured on this deployment."
      : "Preview unavailable for links outside the asset library.";
  else if (mode === "file" && asset && asset.name) note = asset.name;
  if (!note && !url) return null;
  return (
    <div className="rev-orphan-link">
      {note && <span className="rev-asset-note">{note}</span>}
      <OpenInDrive url={url} />
    </div>
  );
}

/* The ticket figure inside the visual compare: the Drive file's own thumbnail
   when we have one (authoritative "the actual file"), else the cached matcher
   frame as an instant glance, else an explicit empty/loading state. */
function TicketHeroImg({ c, asset, mode }) {
  if (mode === "none")
    return <div className="rev-fig-empty rev-asset-none">No asset on this ticket</div>;
  if (mode === "file")
    return <DriveThumb src={asset.thumb_url} alt={(asset && asset.name) || "ticket asset"}
      fallback={c.orphan_image
        ? <img src={c.orphan_image} alt="" loading="lazy" />
        : <div className="rev-fig-empty">Couldn't load preview — open in Drive</div>} />;
  // folder / linkonly / drive_error / loading / endpoint_error: the cached frame
  // is still the best instant glance when present.
  if (c.orphan_image)
    return <img src={c.orphan_image} alt={"ticket media for " + cleanTitle(c.note)} loading="lazy" />;
  const empty = mode === "loading" ? "Loading ticket asset…"
    : mode === "drive_error" || mode === "endpoint_error" ? "Couldn't load preview — open in Drive"
    : mode === "folder" ? "See the asset bundle below" : "No preview available";
  return <div className="rev-fig-empty">{empty}</div>;
}

/* The folder case's hero frame. A ticket whose Drive link points at a FOLDER
   still has a renderable creative — the folder's own files — and the bundle
   already carries each child's proxied thumbnail. Returning the first child
   that has one turns "the ticket points at a folder" (a dead end a reviewer
   cannot act on) into the actual asset. Shared so both review surfaces pick the
   same frame; null when no child has a thumbnail. */
function folderHero(asset) {
  if (!asset || asset.kind !== "folder" || !asset.bundle) return null;
  return asset.bundle.find((f) => f && f.thumb_url) || null;
}

/* The full-width bundle grid — the carousel's actual tiles, names and all.
   Renders only for an in-allowlist folder; null for every other shape. */
function TicketBundle({ asset }) {
  if (!asset || asset.kind !== "folder" || !asset.bundle) return null;
  const n = asset.bundle.length;
  return (
    <div className="rev-bundle">
      <div className="rev-bundle-head">
        <span className="rev-bundle-title">The ticket's asset bundle</span>
        <span className="rev-bundle-count">
          {n} file{n === 1 ? "" : "s"}{asset.truncated ? ` (first ${n})` : ""}{asset.name ? ` · ${asset.name}` : ""}
        </span>
        <OpenInDrive url={asset.url} label="Open folder in Drive" />
      </div>
      {n === 0
        ? <div className="rev-bundle-empty">This folder is empty.</div>
        : <div className="rev-bundle-grid">
            {asset.bundle.map((f) => (
              <figure key={f.file_id} className="rev-bundle-tile">
                <DriveThumb src={f.thumb_url} alt={f.name} className="rev-bundle-img"
                  fallback={<div className="rev-bundle-noimg" title={f.mime || ""}>{glyphFor(f.mime)}</div>} />
                <figcaption className="rev-bundle-name" title={f.name || ""}>{f.name || "(unnamed)"}</figcaption>
              </figure>
            ))}
          </div>}
    </div>
  );
}

/* THE ONE FUNNEL BAR. Replaces four rows of numbers that came from two engines
   and four different denominators:

     3235 cases · 57 matches to review
     Matches 57 | Suggested 60 | Matched 545 | No match 2624 | Dismissed 9
     403 tickets with a proposal · 60 suggested · 343 for review
     Pending 403 | Affirmed 0 | Rejected 0

   Everything here comes from /api/review/funnel, which classifies ONE population
   in ONE pass and refuses to answer if the stages do not sum to it. So the
   numbers on this bar reconcile by construction, not by four queries happening
   to agree.

   The open backlog and the decided history are kept visually apart on purpose:
   "Matched · 545" used to sit beside "Matches · 57" as if a lifetime total and a
   pending worklist were the same kind of thing. */
/* BULK LINK — write the Live Link for a whole confidence tier at once.
   Operator, 2026-10-05: "having ability to bulk apply link assignments ... as
   human gets comfortable with auto assigning of certain high thresholds".

   THE PANEL'S JOB IS TO MAKE THE ERROR COUNT UNAVOIDABLE. The measured rate IS
   the error rate: a tier measuring 89% mis-links about 1 in 9, so a 44-row
   apply puts ~5 wrong URLs on live tickets. That number is the headline here,
   not a footnote, because it is the only thing the reviewer is really deciding.

   The confirm token comes from the server's own preview and encodes the count
   AND the threshold, so this cannot fire a run the panel did not just show. */
function BulkLinkPanel({ threshold, onClose, onChanged }) {
  const [plan, setPlan] = useState(null);
  const [err, setErr] = useState(null);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(null);
  const [progress, setProgress] = useState(null);
  /* THE SECOND ACTION. Operator, 2026-10-05: bulk write support should be
     "beholden to a human submission action to initiate with a pop-up confirm box
     to further ensure intentional/safe". Opening the panel is browsing; the
     first button arms; this second, separate confirm is the point of no return,
     and it repeats the EXPECTED ERROR COUNT there rather than only up top where
     it was read a minute ago. Nothing is written until it is clicked. */
  const [armed, setArmed] = useState(false);

  const post = (path, body) =>
    fetch(path, { method: "POST", headers: { "Content-Type": "application/json" },
                  body: JSON.stringify(body) })
      .then((r) => r.json().then((j) => ({ ok: r.ok, j })));

  useEffect(() => {
    let alive = true;
    post("/api/suggestions/bulk/preview", { threshold })
      .then(({ ok, j }) => {
        if (!alive) return;
        if (ok) setPlan(j);
        else setErr(typeof j.detail === "string" ? j.detail : "preview failed");
      })
      .catch((e) => { if (alive) setErr(String(e)); });
    return () => { alive = false; };
  }, [threshold]);

  /* THE CAP IS PER REQUEST, NOT PER JOB. The server refuses more than BULK_MAX
     rows in one call so no single request can run away, and it reports what is
     still eligible afterwards. A tier larger than the cap would otherwise be
     silently truncated — the reviewer would press the button, see a number
     smaller than the one they were shown, and have to guess whether to press it
     again. So this walks the tier: apply, re-preview for a FRESH token, apply
     again, until nothing is eligible. It stops on the first failure rather than
     grinding through a tier against a sick ClickUp. */
  const apply = () => {
    if (!plan || busy) return;
    setBusy(true);
    let total = 0, failedTotal = 0, wrongTotal = 0, batches = 0;
    /* TWO TERMINATION GUARDS BEYOND THE OBVIOUS ONES. The loop already stops on
       a failure, on remaining <= 0, and on an empty re-preview — but none of
       those bounds it on PROGRESS. If a batch reported applied > 0 while
       `remaining` stayed flat, this would recurse forever, issuing real ClickUp
       writes on every pass. A browser loop that writes to an external system
       must be bounded by something it cannot talk itself out of, so: stop the
       moment a batch fails to reduce the remaining count, and never exceed
       MAX_BATCHES passes whatever the server says. */
    const MAX_BATCHES = 40;
    let lastRemaining = Infinity, stalled = false;

    const runBatch = (token) =>
      post("/api/suggestions/bulk/apply", { threshold, confirm: token })
        .then(({ ok, j }) => {
          if (!ok) throw new Error(typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail));
          total += j.applied;
          failedTotal += j.failed;
          wrongTotal += j.expected_wrong_among_applied || 0;
          batches += 1;
          setProgress({ applied: total, remaining: j.remaining });
          if (onChanged) onChanged();
          // NO PROGRESS = STOP. Checked before deciding to continue, so a flat
          // `remaining` ends the run instead of starting another write pass.
          if (j.remaining >= lastRemaining) stalled = true;
          lastRemaining = j.remaining;
          if (j.stopped_early || j.failed > 0 || j.remaining <= 0
              || stalled || batches >= MAX_BATCHES) {
            return { applied: total, failed: failedTotal, batches,
                     remaining: j.remaining, stopped_early: j.stopped_early,
                     stalled, capped: batches >= MAX_BATCHES && j.remaining > 0,
                     expected_wrong_among_applied: Math.round(wrongTotal * 10) / 10 };
          }
          // another batch is owed; mint a fresh token for the new selection
          return post("/api/suggestions/bulk/preview", { threshold })
            .then(({ ok: ok2, j: p2 }) => {
              if (!ok2 || !p2.would_write) {
                return { applied: total, failed: failedTotal, batches,
                         remaining: j.remaining, stopped_early: false,
                         expected_wrong_among_applied: Math.round(wrongTotal * 10) / 10 };
              }
              return runBatch(p2.confirm_token);
            });
        });

    runBatch(plan.confirm_token)
      .then((summary) => { setBusy(false); setDone(summary); })
      .catch((e) => { setBusy(false); setErr(String(e.message || e)); });
  };

  const pct = Math.round(threshold * 100);
  return (
    <div className="rev-modal-overlay" onClick={onClose}>
      <div className="rev-modal bulk-modal" onClick={(e) => e.stopPropagation()}>
        <div className="rev-modal-head">
          <b>Bulk link</b>
          <span className="rev-head-note">matches measuring &ge; {pct}%</span>
          <button className="sub-btn sub-btn-ghost" onClick={onClose}>close</button>
        </div>

        {err && <div className="sub-banner sub-banner-err">{err}</div>}

        {done && (
          <div className="sub-banner">
            <b>{done.applied}</b> linked{done.failed ? `, ${done.failed} failed` : ""}
            {done.batches > 1 ? ` over ${done.batches} batches` : ""}.
            {" "}Roughly <b>{done.expected_wrong_among_applied}</b> of those are
            expected to be wrong — worth spot-checking.
            {done.remaining > 0 && (
              <div className="rev-head-note">
                {done.remaining} still eligible — reopen to continue.
              </div>
            )}
            {done.stalled && (
              <div className="sub-banner sub-banner-err">
                Stopped: a batch wrote but the eligible count did not drop. Nothing
                further was attempted — worth a look before running again.
              </div>
            )}
            {done.stopped_early && (
              <div className="sub-banner sub-banner-err">
                Stopped early: ClickUp kept failing. Nothing after that point was written.
              </div>
            )}
          </div>
        )}
        {busy && progress && (
          <div className="sub-banner">
            writing… <b>{progress.applied}</b> done, {progress.remaining} to go
          </div>
        )}

        {!done && plan && (
          <>
            <div className="bulk-sum">
              <div><span className="bulk-n">{plan.would_write}</span> tickets would get a Live Link</div>
              <div className="bulk-warn">
                <span className="bulk-n">~{plan.expected_wrong}</span> of them
                expected WRONG ({plan.expected_wrong_pct}%)
              </div>
              {plan.truncated && (
                <div className="rev-head-note">
                  {plan.eligible.toLocaleString()} qualify; written in batches of{" "}
                  {plan.limit} until done. The list below is the first batch.
                </div>
              )}
              {plan.blocked.length > 0 && (
                <div className="rev-head-note">
                  {plan.blocked.length} skipped (not writable — see below).
                </div>
              )}
            </div>

            <div className="bulk-list">
              {plan.ready.map((r) => (
                <div className="bulk-row" key={r.suggestion_id}>
                  <span className="bulk-rate">{Math.round(r.measured_rate * 100)}%</span>
                  <span className="bulk-t">{cleanTitle(r.ticket_title) || r.content_id}</span>
                  <span className="ws-chip">{platformLabel(r.ticket_platform)}</span>
                  <a href={r.live_link} target="_blank" rel="noreferrer" className="bulk-link">post</a>
                  {r.clickup_url && (
                    <a href={r.clickup_url} target="_blank" rel="noreferrer" className="bulk-link">ticket</a>
                  )}
                  {r.warnings.length > 0 && <span className="bulk-flag" title={r.warnings.join(" · ")}>!</span>}
                </div>
              ))}
              {plan.blocked.map((r) => (
                <div className="bulk-row blocked" key={r.suggestion_id}>
                  <span className="bulk-rate">{Math.round(r.measured_rate * 100)}%</span>
                  <span className="bulk-t">{cleanTitle(r.ticket_title) || r.content_id}</span>
                  <span className="bulk-why">{(r.errors || []).join(" · ")}</span>
                </div>
              ))}
            </div>

            {!armed ? (
              <div className="bulk-foot">
                <button className="sub-btn sub-btn-create" disabled={busy || !plan.would_write}
                        onClick={() => setArmed(true)}>
                  {`Write ${plan.truncated ? plan.eligible : plan.would_write} Live Links`}
                </button>
                <button className="sub-btn sub-btn-ghost" onClick={onClose}>cancel</button>
              </div>
            ) : (
              <div className="bulk-foot bulk-confirm">
                <div className="bulk-confirm-q">
                  Write <b>{plan.truncated ? plan.eligible : plan.would_write}</b> Live
                  Links to ClickUp? Roughly <b>{plan.expected_wrong}</b> are
                  expected to be <b>wrong</b> ({plan.expected_wrong_pct}%), and each
                  one lands on a live ticket.
                </div>
                <div className="bulk-foot">
                  <button className="sub-btn sub-btn-create" disabled={busy} onClick={apply}>
                    {busy ? "writing…" : "Yes, write them"}
                  </button>
                  <button className="sub-btn sub-btn-ghost" disabled={busy}
                          onClick={() => setArmed(false)}>
                    go back
                  </button>
                </div>
              </div>
            )}
          </>
        )}

        {!done && !plan && !err && <div className="rev-head-note">reading the plan…</div>}
      </div>
    </div>
  );
}

function FunnelBar({ funnel, writesEnabled, queue, onChanged }) {
  const [bulkAt, setBulkAt] = useState(null);
  if (!funnel) {
    return (
      <div className="sub-status">
        <span className="sub-pip muted"><span className="sub-pip-dot" />counting the backlog…</span>
        {/* Only the OFF state. "writes on — accepting is live" described a
            deployment flag, not the reviewer's work. */}
        {!writesEnabled && (
          <span className="sub-pip off">
            <span className="sub-pip-dot" />writes off — accepting disabled
          </span>
        )}
      </div>
    );
  }
  const st = funnel.by_stage || {};
  const dec = funnel.decided || {};
  const scope = (funnel.scope && funnel.scope.statuses) || [];
  const noCandidate = (st.none || 0) + (st.unscorable || 0);
  return (
    <>
      {/* 🔴 ONE HEADER, SIX NUMBERS, ONE SOURCE.
          This was TWO rows of pips counted over slightly different populations:
          `open_total` awaiting a link, `st.ready` "ready to confirm" — which read
          593 while the chip below it read 643 for the SAME label — plus
          `resolved`, `dec.confirmed`, a no-candidate pip and a legacy-cascade
          pip. Six labels, four populations, two of them duplicates of each other
          (operator, 2026-10-05: "I see 643 referenced in 2 places").

          Now three columns, each with its primary count and the one breakdown
          that matters beneath it, every value from
          /api/suggestions/counts.headline — computed in a single server-side
          place so two fields cannot disagree again. */}
      {head && (
        <div className="rev-head">
          <div className="rev-head-col">
            <div className="rev-head-n">{head.pending.toLocaleString()}</div>
            <div className="rev-head-l">completed + unlinked · match pending</div>
            <div className="rev-head-sub">
              <b>{head.pending_high_confidence.toLocaleString()}</b> high confidence
              <span className="rev-head-note"> (shown &ge; {Math.round((head.high_confidence_at || 0.8) * 100)}%)</span>
              {/* The bulk affordance lives ON the number it acts on, and only
                  when there is something to act on and writes are enabled. */}
              {writesEnabled && head.pending_high_confidence > 0 && (
                <div>
                  <button className="bulk-open"
                          onClick={() => setBulkAt(head.high_confidence_at || 0.8)}>
                    bulk link these &rarr;
                  </button>
                </div>
              )}
            </div>
          </div>
          <div className="rev-head-col">
            <div className="rev-head-n">{head.no_match.toLocaleString()}</div>
            <div className="rev-head-l">completed + unlinked · no match found</div>
            <div className="rev-head-sub">
              <b>{head.no_match_facebook.toLocaleString()}</b> on facebook
            </div>
          </div>
          <div className="rev-head-col">
            <div className="rev-head-n">{head.linked.toLocaleString()}</div>
            <div className="rev-head-l">completed + linked</div>
            <div className="rev-head-sub">
              <b>{head.linked_confirmed_here.toLocaleString()}</b> confirmed here
              {" \u00b7 "}
              <b>{head.linked_other_routes.toLocaleString()}</b> other routes
            </div>
          </div>
        </div>
      )}
      {bulkAt !== null && (
        <BulkLinkPanel threshold={bulkAt} onClose={() => setBulkAt(null)}
                       onChanged={onChanged} />
      )}
      {/* The writes flag survives only in its OFF state: then the accept button
          does nothing and the reviewer needs to know why. "writes on — accepting
          is live" told them about a deployment flag, not their work. */}
      {!writesEnabled && (
        <div className="sub-status">
          <span className="sub-pip off">
            <span className="sub-pip-dot" />writes off — accepting disabled
          </span>
        </div>
      )}
    </>
  );
}

function ReviewScreen() {
  const T = window.TRACKER;
  const { route, navigate } = window.useApp();
  const [queue, setQueue] = useState(null);
  const [err, setErr] = useState(null);
  const [bump, setBump] = useState(0); // refetch tick after dismiss/undo
  const [sugCount, setSugCount] = useState(null); // pending tickets with an A.I.R. suggestion
  const [funnel, setFunnel] = useState(null);     // the canonical ticket funnel
  const [head, setHead] = useState(null);         // the subheader's six numbers, one source
  // Which tickets are in the stage on screen. The cascade's own case list is a
  // stale superset (3,235 rows, counted before tickets got linked elsewhere), so
  // rendering it raw would show 57 rows under a chip that says 48. Membership
  // comes from the same pass that produced the count.
  const [stageIds, setStageIds] = useState(null);

  // Land on the work that is actually ready to action. The default used to be
  // the text cascade's list, which is now the legacy fallback — the last place a
  // reviewer should arrive.
  const filter = (route && route.reviewFilter) || "suggested";

  useEffect(() => {
    let live = true;
    T.reviewQueue().then((q) => live && setQueue(q)).catch((e) => live && setErr(e.message));
    // The suggestion count is a separate, genuinely light read; a failure there
    // must not blank the queue. 🔴 This called T.suggestionsQueue — the whole
    // queue, 3,113 KB measured on production — to read ONE integer, under a
    // comment already claiming it was light. It is the counts endpoint now.
    T.suggestionCounts("pending").then((s) => {
      if (!live) return;
      setSugCount((s.counts && s.counts.suggested) || 0);
      setHead(s.headline || null);
    }).catch(() => { if (live) { setSugCount(null); setHead(null); } });
    // The canonical funnel: one population, one stage per ticket, every count
    // from a single pass. The header and the filters read THIS, never the two
    // engines' own tallies — that is what stopped the four rows of numbers from
    // disagreeing with each other.
    T.reviewFunnel().then((f) => live && setFunnel(f)).catch(() => live && setFunnel(null));
    return () => { live = false; };
  }, [bump]);

  const cascadeStage = filter === "matches" ? "text_only" : filter === "nomatch" ? "none" : null;
  useEffect(() => {
    let live = true;
    setStageIds(null);
    if (!cascadeStage) return () => { live = false; };
    // "No candidate" spans two stages (nothing admitted + no title hook to read);
    // both are fetched so the chip's arithmetic and the list agree.
    const wants = cascadeStage === "none" ? ["none", "unscorable"] : [cascadeStage];
    Promise.all(wants.map((w) => T.reviewFunnel(w)))
      .then((rs) => {
        if (!live) return;
        const ids = new Set();
        rs.forEach((r) => (r.stage_ids || []).forEach((i) => ids.add(i)));
        setStageIds(ids);
      })
      .catch(() => live && setStageIds(null));
    return () => { live = false; };
  }, [cascadeStage, bump]);

  const lists = useMemo(() => {
    if (!queue) return null;
    const order = (c) => (c.accepted_by === "phash" ? 0 : c.accepted_by === "agreement" ? 1 : 2);
    // Accepted cases leave the active lists for their own "Matched" bucket — decision-
    // agnostic (the accept button renders on No-match cases too, so an accepted abstain
    // must land in Matched, not leak out of nomatch). Mirrors the dismissed pull-out.
    const active = queue.cases.filter((c) => !c.dismissed && !c.accepted_at);
    // Keep only cases whose ticket is actually in the stage on screen. The case
    // table is a stale superset — a ticket linked from the Posts browser or the
    // Suggested tab keeps its old case row — so without this the list outruns
    // its own chip. When stageIds has not arrived we do not filter, because
    // showing a superset briefly beats showing an empty screen.
    const inStage = (c) => !stageIds || stageIds.has(c.orphan_id);
    return {
      matches: active.filter((c) => c.decision === "match").filter(inStage)
        .sort((a, b) => order(a) - order(b)),
      nomatch: active.filter((c) => c.decision !== "match").filter(inStage),
      matched: queue.cases.filter((c) => c.accepted_at && !c.dismissed),
      dismissed: queue.cases.filter((c) => c.dismissed),
    };
  }, [queue, stageIds]);

  const shown = lists ? lists[filter] || [] : [];
  const sel = (route && route.reviewCase) || (shown[0] && shown[0].orphan_id) || null;

  if (err) return <div className="page"><div className="sub-banner sub-banner-err"><b>Review queue unavailable.</b> {err}</div></div>;
  if (!queue || !lists) return <div className="page"><div className="rev-loading">Loading the queue…</div></div>;

  const counts = queue.counts || { total: queue.cases.length, matches: 0, abstains: 0, matched: 0, dismissed: 0 };
  // THE FILTERS ARE THE FUNNEL'S STAGES. They were five labels from two engines
  // over four denominators — "Suggested · 60" opened a panel whose own filter
  // said "Pending · 403", because the chip counted tickets ABOVE A.I.R.'s bar
  // and the panel counted every ticket with any proposal. Now each chip is one
  // stage of one population, and the count on the chip is the number of rows
  // the click produces.
  const fst = (funnel && funnel.by_stage) || null;
  const chips = [
    // 🔴 ONE CHIP, NOT TWO. "Ready to confirm" / "Needs a look" split the queue on
    // A.I.R.'s band — a cut of its RAW score, which is not monotonic in accuracy.
    // A 0.95 card whose runner-up sat 0.01 behind it measures 41.7% and was
    // filed under "Ready to confirm"; a 0.5 card that separated cleanly measures
    // 92.3% and was filed under "Needs a look". The split told the reviewer the
    // opposite of the truth. One queue, ordered by the CALIBRATED number
    // (web/suggestions._confidence_key reads the margin-aware measured rate), and
    // the card states that number — operator, 2026-10-05: "collapsed to be
    // single most sophisticated/calibrated rank sort info".
    // ONE SOURCE. This read the funnel's own stage tally (fst.ready + fst.look)
    // while the header above it read suggestions.headline — the two disagreed by
    // 50 on the same label, which is the "643 in two places" the operator saw.
    ["suggested", `Confirm links · ${head ? head.pending
                                          : (sugCount == null ? "–" : sugCount)}`],
    ["matches", `Legacy text-only · ${fst ? fst.text_only : counts.matches}`],
    ["matched", `Confirmed · ${(funnel && funnel.decided && funnel.decided.confirmed) || counts.matched || 0}`],
    ["nomatch", `No candidate · ${fst ? (fst.none + fst.unscorable) : counts.abstains}`],
    ["dismissed", `Not a match · ${counts.dismissed}`],
  ];
  // One chip, one panel, no band. `review` is still accepted as an inbound route
  // so an old bookmark or link does not 404 into an empty screen.
  const isSuggested = filter === "suggested" || filter === "review";

  return (
    <div className="page">
      <div className="page-head">
        <div className="eyebrow">Attribution · link tickets to their posts</div>
        <h1 className="page-title">Review Queue</h1>
        <p className="page-sub">
          Each ticket below was matched against what actually went out on the main handle.
          Confirm the ones that show the same creative — every accept links the ticket to its
          post and updates the editor's numbers.
        </p>
      </div>

      <FunnelBar funnel={funnel} writesEnabled={queue.writes_enabled} queue={queue}
        onChanged={() => setBump((b) => b + 1)} />

      <div className="ws-chips" role="tablist" aria-label="Queue filter">
        {chips.map(([v, label]) => (
          <button key={v} role="tab" aria-selected={filter === v}
            className={"ws-chip" + (filter === v ? " active" : "")}
            onClick={() => navigate({ ...route, reviewFilter: v === "suggested" ? null : v, reviewCase: null }, { keepScroll: true })}>
            {label}
          </button>
        ))}
      </div>

      {/* 🔴 onChanged IS THE FIX FOR THE STALE SUBHEADER. CaseDetail (the legacy
          queue) has had this wire since it shipped; SuggestionsPanel never did,
          so an affirm refetched the PANEL's own data and the header above it kept
          the numbers it loaded with. The operator watched them sit at 643/222
          through a run of approvals (2026-10-05). */}
      {isSuggested && <window.SuggestionsPanel writesEnabled={queue.writes_enabled}
        onChanged={() => setBump((b) => b + 1)} />}

      {!isSuggested && !queue.available && <div className="sub-banner sub-banner-err"><b>Nothing to review.</b> {queue.reason}</div>}

      {!isSuggested && queue.available && (
        <div className="rev-layout">
          <div className="rev-list card-surface">
            {shown.length === 0 && <div className="rev-loading">Nothing in this view.</div>}
            {shown.map((c) => {
              const t = tierOf(c);
              return (
                <button key={c.orphan_id} className={"rev-row" + (sel === c.orphan_id ? " active" : "")}
                  onClick={() => navigate({ ...route, reviewCase: c.orphan_id }, { keepScroll: true })}>
                  {c.orphan_image
                    ? <img className="rev-row-thumb" src={c.orphan_image} alt="" loading="lazy" />
                    : <span className="rev-row-thumb rev-row-thumb-empty" />}
                  <span className="rev-row-main">
                    <span className="rev-row-id">{cleanTitle(c.note)}</span>
                    <span className="rev-row-sub">
                      {[c.month, (c.editor_credit && c.editor_credit.names.length) ? c.editor_credit.names.join(", ") : null]
                        .filter(Boolean).join(" · ") || c.case_type}
                      {c.accepted_at && <span className="rev-audit ok"> · ✓ accepted by {who(c.accepted_by_user)}</span>}
                      {!c.accepted_at && c.dismissed && c.dismissed_by && <span className="rev-audit"> · dismissed by {who(c.dismissed_by)}</span>}
                    </span>
                  </span>
                  <span className={"rev-tier rev-tier-" + t.cls} title={tierTooltip(c, queue.tau)}>
                    {/* text-tier evidence is captions, not pixels — say so in the chip */}
                    {c.method === "text"
                      ? (t.cls === "high" ? "TITLE=CAPTION" : t.cls === "mid" ? "TITLE~CAPTION" : "NO MATCH")
                      : (t.cls === "high" ? "IDENTICAL" : t.cls === "mid" ? "SIMILAR" : "NO MATCH")}
                  </span>
                </button>
              );
            })}
          </div>
          {sel && <CaseDetail key={sel + ":" + bump} orphanId={sel} writesEnabled={queue.writes_enabled}
            onChanged={() => setBump((b) => b + 1)} />}
        </div>
      )}
    </div>
  );
}

function CaseDetail({ orphanId, writesEnabled, onChanged }) {
  const T = window.TRACKER;
  const [c, setC] = useState(null);
  const [err, setErr] = useState(null);
  const [accepting, setAccepting] = useState(null);
  const [busy, setBusy] = useState(false);
  const [asset, setAsset] = useState(null);       // ticket-side Drive asset (async)
  const [assetErr, setAssetErr] = useState(null);

  useEffect(() => {
    let live = true;
    T.reviewCase(orphanId).then((d) => live && setC(d)).catch((e) => live && setErr(e.message));
    return () => { live = false; };
  }, [orphanId]);

  // Ticket asset resolves separately (a Drive round-trip) so the case renders
  // immediately and the asset block carries its own loading/error state.
  useEffect(() => {
    let live = true;
    setAsset(null); setAssetErr(null);
    T.reviewAsset(orphanId).then((a) => live && setAsset(a)).catch((e) => live && setAssetErr(e.message));
    return () => { live = false; };
  }, [orphanId]);

  const assetUrl = (asset && asset.url) || (c && c.orphan_drive_url) || null;
  const mode = assetMode(asset, assetErr);

  if (err) return <div className="rev-detail card-surface"><div className="sub-banner sub-banner-err">{err}</div></div>;
  if (!c) return <div className="rev-detail card-surface"><div className="rev-loading">Loading case…</div></div>;

  const matched = c.decision === "match";
  const tier = tierOf(c);
  const top = c.proposals[0] || null;
  const shown = matched ? c.proposals.find((p) => p.is_match) || top : top;
  const shownPlatform = platformLabel(shown && shown.permalink);  // candidate's real platform (FB/IG/…)
  const isText = isTextTier(c);
  const hasMedia = !!(c.orphan_image || (shown && shown.thumbnail));
  const ec = c.editor_credit || null;
  const editorNames = ec ? ec.names : [];
  const editorPhrase = editorNames.length ? `${editorNames.join(" and ")}'s numbers update` : "this ticket's attribution updates";

  const dismiss = async (candidateId, all, undo) => {
    setBusy(true);
    try {
      await T.reviewDismiss({ orphan_id: c.orphan_id, candidate_id: candidateId || undefined, all: !!all, undo: !!undo });
      onChanged();
    } catch (e) { setErr(e.message); }
    setBusy(false);
  };

  return (
    <div className="rev-detail card-surface">
      <div className="rev-case-head">
        <div>
          <div className="rev-case-id">{cleanTitle(c.note)}</div>
          <div className="rev-case-note">
            {[platformLabel(c.platform), c.month, c.case_type === "unknown" ? null : c.case_type].filter(Boolean).join(" · ")}
            <span className="rev-drive-id" title="Drive asset id (technical)"> · {c.orphan_id}</span>
          </div>
          <div className={"rev-credits" + (ec ? "" : " none")}>
            {ec
              ? <>Credits: <b>{ec.names.join(", ")}</b>{" "}
                  <span className="rev-credit-via" title={ec.tooltip}>· {ec.label}</span></>
              : "No editor credited"}
          </div>
        </div>
        <span className={"rev-verdict " + (matched ? (tier.cls === "high" ? "ok" : "warn") : "no")}
          title={tierTooltip(c, c.tau)}>
          {tier.label}
        </span>
      </div>

      {c.accepted_at && (
        <div className="rev-banner rev-banner-ok">
          <b>Accepted by {who(c.accepted_by_user)}</b> · {fmtDate(Date.parse(c.accepted_at))} —
          the ticket's Live Link is set; metrics flow on the next sync.
        </div>
      )}

      {c.dismissed && (
        <div className="rev-banner rev-banner-abstain">
          <b>Dismissed — marked "not a match"</b>
          {c.dismissed_by ? <> by {who(c.dismissed_by)}</> : null}
          {c.dismissed_at ? <> · {fmtDate(Date.parse(c.dismissed_at))}</> : null}.{" "}
          <button className="rev-undo" disabled={busy}
            onClick={() => dismiss(matched ? c.matched_candidate_id : null, !matched, true)}>Undo</button>
        </div>
      )}

      {!matched && !c.dismissed && (
        <div className="rev-banner rev-banner-abstain">
          {ABSTAIN_PLAIN[c.abstain_reason] || "No confident match found."}
        </div>
      )}

      {c.rationale && (
        <div className="rev-sub" title="why the text tier decided this way">
          {c.rationale}
        </div>
      )}

      {isText ? (
        <>
          <div className="rev-question">Is this ticket about this post?</div>
          <TextCompare hook={c.title_hook} shown={shown} matched={matched}
            shownPlatform={shownPlatform} />
          {shown && <CandidateContext p={shown} hideCaption />}
          {hasMedia && <MediaStrip c={c} shown={shown} />}
          <TicketAssetFoot mode={mode} asset={asset} url={assetUrl} />
          <TicketBundle asset={asset} />
        </>
      ) : (
        <>
          <div className="rev-question">Do these show the same creative?</div>

          <div className="rev-compare">
            <figure className="rev-fig">
              <figcaption>From the ticket (Drive asset)</figcaption>
              <TicketHeroImg c={c} asset={asset} mode={mode} />
              <TicketAssetFoot mode={mode} asset={asset} url={assetUrl} suppressNone />
            </figure>
            <div className="rev-vs">{matched ? "=" : "?"}</div>
            <figure className={"rev-fig" + (matched ? "" : " rev-fig-dim")}>
              <figcaption>
                {matched ? (shownPlatform ? `Published on ${shownPlatform}` : "Published post") : "Closest published post"}
                {!matched && <span className="rev-fig-flag">best guess only — didn't clear the bar</span>}
              </figcaption>
              {shown && shown.thumbnail
                ? <img src={shown.thumbnail} alt={"candidate " + shown.candidate_id} />
                : <div className="rev-fig-empty">no candidate media</div>}
              {shown && <CandidateContext p={shown} />}
            </figure>
          </div>
          <TicketBundle asset={asset} />
        </>
      )}

      {c.agreement && c.agreement.agrees && (
        <div className="rev-corroborate"
          title="The image-similarity layer and an independent visual check both picked the same post. Supporting evidence only — a human still confirms.">
          <span className="rev-adv-badge">TWO SIGNALS AGREE</span>
          <span>The similarity ranking and an independent visual check point at the same post.</span>
        </div>
      )}

      <div className="rev-sec">{matched ? "Other candidates considered" : "Top-ranked candidates"}</div>
      <div className="rev-props">
        {c.proposals.map((p, i) => (
          <ProposalRow key={p.candidate_id} p={p} rank={i + 1} tau={c.tau} busy={busy}
            writesEnabled={writesEnabled}
            onAccept={() => setAccepting(p.candidate_id)}
            onDismiss={(undo) => dismiss(p.candidate_id, false, undo)} />
        ))}
      </div>

      {!matched && !c.dismissed && (
        <div className="rev-clear">
          <button className="sub-btn sub-btn-ghost" disabled={busy} onClick={() => dismiss(null, true, false)}>
            Nothing here matches — clear this case
          </button>
          <span className="rev-clear-note">Moves it to Dismissed. Never touches ClickUp; undo any time.</span>
        </div>
      )}

      {accepting && (
        <AcceptModal orphanId={c.orphan_id} candidateId={accepting} ticket={cleanTitle(c.note)}
          editorPhrase={editorPhrase} writesEnabled={writesEnabled}
          onClose={() => setAccepting(null)} onChanged={onChanged} />
      )}
    </div>
  );
}

/* hideCaption: the text-tier pane already renders the caption in full as its
   primary comparison panel — repeating a truncated copy here reads as a bug. */
function CandidateContext({ p, hideCaption }) {
  const stats = [fmtN(p.views) && `${fmtN(p.views)} views`,
                 fmtN(p.impressions) && `${fmtN(p.impressions)} impressions`].filter(Boolean);
  return (
    <div className="rev-cand-ctx">
      <div className="rev-cand-meta">
        Published {fmtDate(p.published_at)}{stats.length ? ` · ${stats.join(" · ")}` : ""}
      </div>
      {!hideCaption && p.caption && (
        <div className="rev-cand-cap" title={p.caption}>“{p.caption}”</div>
      )}
      {p.permalink && (
        <a className="sub-link" href={p.permalink} target="_blank" rel="noopener noreferrer">
          View on {platformLabel(p.permalink) || "post"} ↗
        </a>
      )}
    </div>
  );
}

function ProposalRow({ p, rank, tau, busy, writesEnabled, onAccept, onDismiss }) {
  return (
    <div className={"rev-prop" + (p.is_match ? " is-match" : "") + (p.dismissed ? " dismissed" : "")}>
      <span className="rev-prop-rank">#{rank}</span>
      {p.thumbnail
        ? <img className="rev-prop-thumb" src={p.thumbnail} alt="" loading="lazy" />
        : <span className="rev-prop-thumb rev-row-thumb-empty" />}
      <span className="rev-prop-id">
        <span className="rev-prop-date">{fmtDate(p.published_at)}</span>
        {/* The FULL caption in the tooltip. `.rev-prop-cap` lives in a 170px
            ellipsis box, which at 11px fits ~28 characters — so this slice(0,60)
            never fired and the CSS always won. This is the surface where a
            creator decides WHICH POST a ticket is about, and the caption is the
            evidence; ~28 characters of it with no way to read the rest is not a
            decision anyone can make. */}
        {p.caption && <span className="rev-prop-cap" title={p.caption}>{p.caption}</span>}
      </span>
      <span className="rev-prop-ev">
        <span className="rev-chip" title={evTooltip(p, tau)}>ⓘ evidence</span>
        {p.corroborated && <span className="rev-adv-badge" title="Two independent signals picked this post">AGREES</span>}
        {p.is_match && <span className="rev-badge rev-badge-match" title={`The matcher's pick (${
          p.evidence && p.evidence.text_score != null ? "title~caption text overlap"
          : p.phash_pass ? "visual fingerprint" : "similarity + visual check"})`}>MATCH</span>}
        {p.permalink && <a className="rev-prop-link" href={p.permalink} target="_blank" rel="noopener noreferrer" title={"Open on " + (platformLabel(p.permalink) || "post")}>↗</a>}
      </span>
      {p.dismissed
        ? <button className="rev-dismiss" disabled={busy} onClick={() => onDismiss(true)}>Undo</button>
        : (
          <>
            <button className="rev-dismiss" disabled={busy} title="Mark this candidate wrong — local review state only, never writes to ClickUp"
              onClick={() => onDismiss(false)}>Not a match</button>
            <button className="rev-accept" disabled={!writesEnabled}
              title={writesEnabled ? "Link this ticket to this post (confirm first)" : "Writes are disabled on this deployment"}
              onClick={onAccept}>
              This is the match
            </button>
          </>
        )}
    </div>
  );
}

/* Confirm-before-write: preview resolves the FULL plan (no write); the write
   button stays disabled unless the server says ready. Errors render loudly. */
function AcceptModal({ orphanId, candidateId, ticket, editorPhrase, writesEnabled, onClose, onChanged }) {
  const T = window.TRACKER;
  const [plan, setPlan] = useState(null);
  const [err, setErr] = useState(null);
  const [result, setResult] = useState(null);
  const [phase, setPhase] = useState("resolving");

  // On close AFTER a successful accept, trigger the parent refetch (same bump/onChanged
  // mechanism dismiss() uses) so the accepted case drains out of Matches into Matched.
  // Firing only on close (not on success) keeps the verification visible until dismissed.
  const close = () => {
    if (result && result.accepted && onChanged) onChanged();
    onClose();
  };

  useEffect(() => {
    let live = true;
    T.reviewAcceptPreview({ orphan_id: orphanId, candidate_id: candidateId })
      .then((p) => { if (live) { setPlan(p); setPhase("ready"); } })
      .catch((e) => { if (live) { setErr(e.message); setPhase("ready"); } });
    return () => { live = false; };
  }, [orphanId, candidateId]);

  const doAccept = async () => {
    setErr(null); setPhase("writing");
    try { setResult(await T.reviewAccept({ orphan_id: orphanId, candidate_id: candidateId })); setPhase("done"); }
    catch (e) { setErr(e.message); setPhase("ready"); }
  };

  const v = result && result.verification;
  return (
    <div className="rev-modal-overlay" onClick={close}>
      <div className="rev-modal card-surface" onClick={(e) => e.stopPropagation()}>
        <div className="rev-modal-head">
          <div className="eyebrow">Confirm the link</div>
          <div className="rev-case-id">Link this ticket to the post?</div>
          <div className="rev-case-note">{ticket}</div>
        </div>

        {phase === "resolving" && <div className="rev-loading">Checking what this will write…</div>}

        {plan && !result && (
          <>
            <div className="sub-prev-grid">
              <PlanRow k="Ticket" v={plan.orphan_title || plan.clickup_task_id || "—"} />
              <PlanRow k="Post it becomes" v={plan.live_link || "—"} full />
            </div>
            {plan.errors && plan.errors.length > 0 && (
              <ul className="sub-list sub-list-err">{plan.errors.map((e, i) => <li key={i}>{e}</li>)}</ul>
            )}
            <div className="sub-confirm">
              {plan.ready
                ? <span className="sub-confirm-note">
                    This writes the post's link onto the ClickUp ticket — {editorPhrase} after the next sync.
                  </span>
                : <span className="sub-confirm-note err">Not linkable yet — see the items above.</span>}
              <button className="sub-btn sub-btn-create" disabled={!plan.ready || !writesEnabled || phase === "writing"}
                onClick={doAccept}>
                {phase === "writing" ? "Linking…" : "Link ticket to post"}
              </button>
            </div>
          </>
        )}

        {result && (
          <div className={"sub-verify " + (v && v.verified ? "ok" : "no")}>
            {v && v.verified
              ? <>Linked and <b>verified</b> — filed under <b>Matched</b>. ClickUp confirmed the Live Link on ticket {result.clickup_task_id}; {editorPhrase.replace("update", "will update")} after the next sync.</>
              : <><b>The link may not have saved.</b> ClickUp shows "{(v && v.persisted) || "—"}" — open the ticket and check by hand. The match is still filed under <b>Matched</b>.</>}
          </div>
        )}

        {err && <div className="sub-banner sub-banner-err">{err}</div>}

        <div className="sub-actions">
          <button className="sub-btn sub-btn-ghost" onClick={close}>{result ? "Done" : "Cancel"}</button>
        </div>
      </div>
    </div>
  );
}

function PlanRow({ k, v, full }) {
  return (
    <div className={"sub-prev-row" + (full ? " full" : "")}>
      <span className="sub-prev-k">{k}</span>
      <span className="sub-prev-v">{v}</span>
    </div>
  );
}

// Shared with the Suggested tab (screens-suggestions.jsx). The ticket-side Drive
// affordance is identical on both surfaces — same endpoint, same failure modes,
// same wording — so it is exported rather than reimplemented. ONE RULE, ONE PLACE:
// a second copy of assetMode() is how the two tabs would start disagreeing about
// what "no asset" means.
Object.assign(window, { ReviewScreen, assetMode, DriveThumb, TicketAssetFoot, OpenInDrive,
                        TicketBundle, folderHero });
