/* ============================================================
   screens-suggestions.jsx — the "Suggested" tab of the Review Queue.

   A.I.R.'s served matcher scores `complete` tickets with no Live Link against
   the live posts (matcher/suggest_links -> link_suggestions). This panel is the
   first surface that lets a human ACT on those proposals: affirm one (the same
   confirm-before-write contract and the same ClickUp write path as the review
   accept), or reject it (local triage, never ClickUp).

   Rendered by ReviewScreen when the queue filter is "suggested". Global-wired
   like every other screen module (see main.jsx).
   ============================================================ */
const { useState: useSugState, useEffect: useSugEffect } = React;

const sugWho = (email) => (email || "").split("@")[0] || "someone";
const sugDate = (iso) => (iso ? new Date(iso).toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" }) : "");
const sugPct = (p) => (p == null ? "—" : `${Math.round(p * 100)}%`);

/* WHAT THE CARD IS ALLOWED TO CLAIM.

   It used to print A.I.R.'s raw p_approve as a percentage — `SUGGESTED 99%` —
   which any reader takes as "99% likely right". The 877-pair backtest measured
   that bucket at 26.1% (n=115), and the curve is INVERTED at the top: 0.9-1.0 is
   less accurate than 0.3-0.4. Showing the raw score was a promise the model does
   not keep.

   So the headline number is now the MEASURED hit-rate for that score's bucket.
   p_approve is unchanged as the ranking key and the band is still A.I.R.'s own
   cut — only the claim changes. `measured_rate` is null when the bucket has too
   few samples to say (web/calibration MIN_N), and that renders as "accuracy not
   yet measured", never as a fallback to the raw score. */
/* 🔴 ONE CONFIDENCE SURFACE, AND IT IS THIS ONE.
   The measured hit-rate for the score's bucket (web/calibration), refit from
   every link a human confirms. Everything else that used to CLAIM confidence on
   this screen has been removed, because A.I.R.'s band is NOT monotonic in
   accuracy and so a second signal could only contradict this one:

     0.8-0.9  ->  measured 76%   n=219      <- carried a SUGGESTED badge
     0.9-1.0  ->  measured 53%   n= 75      <- carried THE SAME badge

   214 of 644 above-tau tickets sat in that bottom row. A badge that says the
   same thing about a 76% card and a 53% card does not differentiate anything a
   reviewer can act on, so it is gone (operator, 2026-10-05). The band still
   scopes the queue and drives exclusivity; it no longer makes a claim on screen. */
const sugMeasured = (c) => (c && c.measured_rate != null
  ? `${Math.round(c.measured_rate * 100)}% confidence`
  : "confidence not yet measured");
const sugPctOnly = (c) => (c && c.measured_rate != null
  ? `${Math.round(c.measured_rate * 100)}%` : "—");

const sugMeasuredTitle = (c) => {
  if (!c) return "";
  const raw = `Ranks by A.I.R.'s internal score (${sugPct(c.score)}), which is NOT a `
            + `probability — it is uncalibrated and is never shown as one.`;
  if (c.measured_rate == null) {
    return `${raw}\nNo measured accuracy for this score range yet — too few confirmed pairs to say.`;
  }
  // The number is conditioned on TWO things when the evidence allows it: the
  // score's bucket AND how far this candidate stood clear of the ticket's
  // runner-up. Inside one score bucket those differ by nearly 2x (88.6% at a
  // wide margin vs 41.7% at a tight one), so saying only "cases scoring X" would
  // describe a population the card is not in.
  const where = c.measured_margin
    ? `${c.measured_bucket} with a ${c.measured_margin} margin over this ticket's runner-up`
    : c.measured_bucket;
  return `${raw}\nMeasured: of ${c.measured_n} past cases at ${where}, `
       + `${Math.round(c.measured_rate * 100)}% had this exact post as the human's choice.\n`
       + `A cross-posted sibling counts as a miss, so this is a floor on "right creative".`;
};
const sugTrim = (t, n) => { const s = (t || "").replace(/\s+/g, " ").trim(); return s.length > n ? s.slice(0, n - 1) + "…" : s; };

/* LIKE FOR LIKE, OR THE COMPARISON IS NOT A COMPARISON.
   The two panes are answering one question — "are these the same thing?" — so
   every element that EXISTS on both sides must be shown on both sides, in the
   same order, at the same size. Three ways this pane broke that rule
   (operator, 2026-10-04: "comparable elements are fully visible and shown like
   for like across each as clearly have not been properly for tickets vs posts"):

     1. The ticket showed its FORMAT and the post did not — `post_format` was
        carried all the way to the browser and then never rendered.
     2. The copy on BOTH sides went through .rev-prop-cap: 11px, white-space
        nowrap, ellipsis. One truncated line of the single most decisive
        evidence on the card.
     3. .rev-compare was align-items:center against a 340px image and a 200px
        empty box, so the rows did not line up — a creative beside a caption.

   sugMeta is the one builder for both sides. A field added to one side here is
   added to both by construction; `handle` is the only legitimate asymmetry (a
   ticket has no account) and it sorts last so the shared fields stay aligned. */
const sugMeta = (parts) => parts.filter(Boolean).join(" · ");
const sugTicketMeta = (cur) => sugMeta([sugDate(cur && cur.date_done),
                                        cur && cur.platform,
                                        cur && cur.title_format]);
// The LIST row's variant: same fields, same order, month instead of a full date
// because the row is one line. Two named builders over one sugMeta rather than
// three hand-rolled arrays — the ticket header used to compose its own with
// `month` while the compare pane directly below it rendered `date_done`, so one
// screen showed the same ticket's date two ways.
const sugTicketMetaShort = (cur) => sugMeta([cur && cur.month,
                                             cur && cur.platform,
                                             cur && cur.title_format]);
const sugPostMeta = (shown) => sugMeta([sugDate(shown && shown.published_at),
                                        shown && shown.platform,
                                        shown && shown.post_format,
                                        shown && shown.handle]);

function sugEvidence(c) {
  const b = c.breakdown || {};
  const av = b.signals_available || {};
  const line = (label, v, ok) => `${label}: ${v == null ? "—" : (typeof v === "number" ? v.toFixed(2) : v)}${ok === false ? " (no evidence on one side)" : ""}`;
  return [
    `A.I.R. p_approve ${sugPct(c.score)} · band ${c.band}${b.tau != null ? ` · bar ${sugPct(b.tau)}` : ""}`,
    line("caption overlap", b.base_containment, av.caption),
    line("handle-specific overlap", b.jaccard_specific),
    line("duration corroboration", b.duration_bonus, av.duration),
    line("tag overlap", b.hashtag_bonus),
    line("unified score", b.unified),
    b.air_model_version ? `model ${b.air_model_version} · build ${b.air_build || "?"}` : "",
  ].filter(Boolean).join("\n");
}

/* THE SIDE-BY-SIDE. The Suggested tab listed candidates as text and asked a
   human to judge a creative match from two captions — the Matches tab has shown
   the ticket's Drive asset against the post's own image since it shipped, and
   A.I.R.'s CPI review queue does the same. This is that affordance, not a second
   implementation of it: assetMode / DriveThumb / TicketAssetFoot / OpenInDrive are
   imported off window from screens-review.jsx.

   The post image is A.I.R.'s `thumbnail_url`, carried verbatim through the
   suggestion's breakdown. It is absent for rows scored before the pass began
   persisting it (they refresh on the next re-score) and for platforms A.I.R. has
   no thumbnail for — LinkedIn 0%, Threads 2%, X 19%, measured 2026-09-29 — so
   every branch here degrades to words rather than a broken frame. */
function SugCompare({ cur, shown, asset, assetErr }) {
  const mode = (window.assetMode || (() => "linkonly"))(asset, assetErr);
  const Thumb = window.DriveThumb;
  const Bundle = window.TicketBundle;
  const heroOf = window.folderHero || (() => null);
  /* No `matched` flag any more. It was `band === "suggested"`, and it drove an
     "=" glyph, a dimmed post figure and a "below A.I.R.'s bar" warning — three
     renderings of a cut that measures 53% at the top and 76% just below it. The
     middle column carries the MEASURED number instead, which is the one thing
     that belongs between two things being compared. */
  const plat = shown && shown.platform;
  const url = (asset && asset.url) || null;

  /* THE FOLDER CASE IS THE COMMON CASE, NOT AN EDGE CASE. Tickets point at a
     Drive FOLDER far more often than at a single file, and this pane used to
     answer that with the words "The ticket points at a folder" and nothing
     else — no frame, no name, no link (TicketAssetFoot returns null on folder,
     on the premise that a bundle grid below owns the link; this tab never
     rendered one). A reviewer was asked "do these show the same creative?"
     with one side blank. So the folder's first thumbnailed child IS the hero
     here. */
  const fh = heroOf(asset);
  const heroSrc = mode === "file" ? (asset && asset.thumb_url) : (fh && fh.thumb_url);
  const heroName = mode === "file" ? (asset && asset.name) : (fh && fh.name);
  const emptyMsg =
    mode === "loading" ? "Reading the ticket\u2019s files\u2026"
    : mode === "none" ? "No asset on this ticket"
    : mode === "drive_error" || mode === "endpoint_error" ? "Couldn\u2019t load preview — open in Drive"
    : mode === "folder" ? "This folder has no previewable file — open in Drive"
    : "No preview available";

  const ticketFig = heroSrc && Thumb
    ? <Thumb src={heroSrc} alt={heroName || "ticket asset"}
        fallback={<div className="rev-fig-empty">Couldn&rsquo;t load preview — open in Drive</div>} />
    : <div className={"rev-fig-empty" + (mode === "none" ? " rev-asset-none" : "")}>{emptyMsg}</div>;

  // The ticket's own words and links, mirroring the published side beneath it.
  // Without these the left pane carried no caption, date, format or link at all,
  // so there was nothing to compare the post against but a picture.
  const ticketMeta = sugTicketMeta(cur);

  const showBundle = Bundle && asset && asset.kind === "folder" && asset.bundle
    && (asset.bundle.length > 1 || !fh);

  /* A TICKET WITH NO CREATIVE IS NOT AN EMPTY CARD — IT IS A TEXT CARD.
     54 of 859 tickets (6%) have no Drive asset, and for those the card asked
     "Do these show the same creative?" beside an empty dashed box, while the
     actual evidence — the ticket's copy against the post's caption — sat in 11px
     grey text under each figure. The operator landed on one at the top of the
     queue: the ticket read "Don't worry about being something that you wish you
     were. Focus on who you actually are..." and the post read "Don't try to be
     something that you wish you were. Focus on who you actually are..." —
     near-identical copy, and the card gave them no way to see that.
     So when there is no creative, the TEXT becomes the comparison. */
  const textOnly = mode === "none" && !heroSrc;
  if (textOnly) {
    return (
      <>
        <div className="rev-question">Do these say the same thing?</div>
        <div className="rev-compare rev-compare-text">
          <figure className="rev-fig">
            <figcaption>The ticket&rsquo;s copy</figcaption>
            <blockquote className="rev-textcmp">{cur.title_hook || cur.title || "—"}</blockquote>
            <div className="rev-case-note">
              {sugTicketMeta(cur)}
              {cur && cur.clickup_url && <> · <a className="sub-link" href={cur.clickup_url}
                target="_blank" rel="noopener noreferrer">open ticket ↗</a></>}
              <div className="rev-asset-note">no creative on this ticket — judge the copy</div>
            </div>
          </figure>
          <div className="rev-vs" title={sugMeasuredTitle(shown)}>{sugPctOnly(shown)}</div>
          <figure className="rev-fig">
            <figcaption>{plat ? `Published on ${plat}` : "Published post"}</figcaption>
            <blockquote className="rev-textcmp">{(shown && shown.caption) || "—"}</blockquote>
            {shown && (
              <div className="rev-case-note">
                {sugPostMeta(shown)}
                {shown.permalink && <> · <a className="sub-link" href={shown.permalink}
                  target="_blank" rel="noopener noreferrer">open post ↗</a></>}
              </div>
            )}
          </figure>
        </div>
        {shown && shown.thumbnail && (
          <figure className="rev-fig rev-fig-aside">
            <figcaption>What was published</figcaption>
            <img src={shown.thumbnail} alt={"candidate " + shown.post_id} loading="lazy" />
          </figure>
        )}
      </>
    );
  }

  return (
    <>
      <div className="rev-question">Do these show the same creative?</div>
      <div className="rev-compare">
        <figure className="rev-fig">
          <figcaption>From the ticket</figcaption>
          <div className="rev-media">{ticketFig}</div>
          <div className="rev-case-note">
            {ticketMeta}
            {cur && cur.clickup_url && <> · <a className="sub-link" href={cur.clickup_url}
              target="_blank" rel="noopener noreferrer">open ticket ↗</a></>}
            {url && <> · <a className="sub-link" href={url}
              target="_blank" rel="noopener noreferrer">open in Drive ↗</a></>}
            {heroName && <div className="rev-asset-note">{heroName}</div>}
          </div>
          <div className="rev-copy-label">The ticket&rsquo;s copy</div>
          <blockquote className="rev-copy">{(cur && (cur.title_hook || cur.title)) || "—"}</blockquote>
        </figure>
        <div className="rev-vs" title={sugMeasuredTitle(shown)}>{sugPctOnly(shown)}</div>
        <figure className="rev-fig">
          <figcaption>{plat ? `Published on ${plat}` : "Published post"}</figcaption>
          <div className="rev-media">
            {shown && shown.thumbnail
              ? <img src={shown.thumbnail} alt={"candidate " + shown.post_id} loading="lazy" />
              : <div className="rev-fig-empty">{shown ? "no image for this post" : "no candidate"}</div>}
          </div>
          {shown && (
            <div className="rev-case-note">
              {sugPostMeta(shown)}
              {shown.permalink && <> · <a className="sub-link" href={shown.permalink}
                target="_blank" rel="noopener noreferrer">open post ↗</a></>}
            </div>
          )}
          <div className="rev-copy-label">The post&rsquo;s caption</div>
          <blockquote className="rev-copy">{(shown && shown.caption) || "—"}</blockquote>
        </figure>
      </div>
      {showBundle ? <Bundle asset={asset} /> : null}
    </>
  );
}

function SuggestionsPanel({ writesEnabled, onChanged }) {
  const T = window.TRACKER;
  const [view, setView] = useSugState("pending");
  const [data, setData] = useSugState(null);
  const [err, setErr] = useSugState(null);
  const [sel, setSel] = useSugState(null);
  const [bump, setBump] = useSugState(0);
  const [busy, setBusy] = useSugState(false);
  const [affirming, setAffirming] = useSugState(null);
  // The ticket's Drive asset — the same fetch the Matches tab makes, so the
  // reviewer sees the ACTUAL file rather than two captions to compare by eye.
  const [asset, setAsset] = useSugState(null);
  const [assetErr, setAssetErr] = useSugState(null);
  /* THE QUEUE SHIPS ONE CANDIDATE PER TICKET. The rest, and every breakdown,
     arrive here when a ticket is selected — the same per-ticket shape the Drive
     asset fetch above already uses. Measured 2026-10-04: the all-in-one queue
     was 3,113 KB for 859 tickets (80.7% candidates, 22.9% breakdown) to render
     ONE card; a detail fetch is 10.7 KB.
     The list's candidate is the ticket's BEST, which is exactly the card shown
     first, so the compare pane renders immediately and this fetch only ever ADDS
     runner-ups and evidence. A failure leaves the best card fully usable. */
  const [detail, setDetail] = useSugState(null);
  const [detailErr, setDetailErr] = useSugState(null);
  // A failed DECISION is not a failed QUEUE LOAD. `err` blanks the whole panel
  // with "Suggestions unavailable"; a rejection that did not save must say so
  // on the card, leaving everything else usable.
  const [actionErr, setActionErr] = useSugState(null);
  const [saved, setSaved] = useSugState(null);
  // Which candidate the side-by-side is showing. null = this ticket's #1.
  const [focus, setFocus] = useSugState(null);
  // ONE CARD AT A TIME. The queue used to render every candidate for a ticket
  // at once, which reads as a checklist: a reviewer cannot tell whether they
  // must work through all of them even after spotting the right one. Deciding
  // one pairing at a time — best p_approve first, reject advances to the next —
  // matches what the reviewer is actually doing. `stepped` is per ticket and
  // resets when the selection moves.
  const [oneAtATime, setOneAtATime] = useSugState(true);
  const [stepped, setStepped] = useSugState(0);

  useSugEffect(() => {
    let live = true;
    setData(null); setErr(null);
    T.suggestionsQueue(view).then((d) => live && setData(d)).catch((e) => live && setErr(e.message));
    return () => { live = false; };
  }, [view, bump]);

  // THE CHIP'S COUNT IS THE ROW COUNT. The parent chip already said how many
  // tickets this is ("Ready to confirm · 60"); showing all 403 pending tickets
  // underneath it is the dissonance this whole screen was built to remove. A
  // ticket's band is its BEST candidate's band, which is how the funnel counts
  // it too — same rule, same number.
  /* "Below the bar" — the tickets the claims queue CANNOT show.
     A.I.R. scored and ranked candidates for them but vouched for none, so they
     have no suggested/review row. Measured on a dry run over 100 tickets: 57 of
     68 scored tickets are in this state. The tail is retained for exactly these
     (the 46.4% -> 72.7% recall fix), so without a way in it would be retained
     and unreachable — the tickets that most need it, excluded from it.
     The tab only appears when there are any. */
  const consideredOnly = (data && data.counts && data.counts.considered_only) || 0;
  const allGroups = data ? data.groups : [];

  /* PLATFORM FOCUS, in the order the operator works them (2026-10-05): the
     corpus is 82% Facebook and Facebook is where the known data gaps are, so
     being able to clear Instagram first — then TikTok, YouTube, Threads/X,
     LinkedIn — is the difference between a usable session and scrolling past a
     thousand FB cards. No band filter any more: the queue is ONE list ordered by
     the calibrated number, so a chip that split it by A.I.R.'s raw-score cut
     would re-introduce exactly the contradiction that cut caused. */
  const PLAT_ORDER = ["instagram", "tiktok", "youtube", "threads", "x",
                      "linkedin", "podcast", "facebook"];
  const [plat, setPlat] = useSugState(null);
  const platCounts = {};
  allGroups.forEach((g) => {
    const k = (g.platform || "other").toLowerCase();
    platCounts[k] = (platCounts[k] || 0) + 1;
  });
  const platsPresent = Object.keys(platCounts).sort((a, b) => {
    const ia = PLAT_ORDER.indexOf(a), ib = PLAT_ORDER.indexOf(b);
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
  });
  const groups = plat
    ? allGroups.filter((g) => (g.platform || "other").toLowerCase() === plat)
    : allGroups;
  const cur = groups.find((g) => g.content_id === sel) || groups[0] || null;

  // One asset fetch per ticket, cleared when the selection moves so a stale
  // ticket's file can never render beside a new ticket's post.
  useSugEffect(() => {
    if (!cur) return undefined;
    let live = true;
    setAsset(null); setAssetErr(null); setFocus(null); setStepped(0);
    setActionErr(null); setSaved(null);
    T.reviewAsset(cur.content_id)
      .then((a) => live && setAsset(a))
      .catch((e) => live && setAssetErr(e.message));
    return () => { live = false; };
  }, [cur && cur.content_id]);

  // The ticket's candidates, fetched separately from its Drive asset. Keyed on
  // `bump` too, because a decision changes which candidates are still pending —
  // but NOT bundled with the asset fetch above, which does not change when a
  // decision lands and would otherwise add a Drive round-trip to every click.
  useSugEffect(() => {
    if (!cur) return undefined;
    let live = true;
    setDetail(null); setDetailErr(null);
    T.suggestionTicket(cur.content_id, view)
      .then((d) => live && setDetail(d && d.group))
      .catch((e) => live && setDetailErr(e.message));
    return () => { live = false; };
  }, [cur && cur.content_id, view, bump]);

  // Candidates still awaiting a decision, best p_approve first. Already-decided
  // ones stay visible in the full list as an audit trail, but they are not part
  // of the step sequence — a reviewer should never be walked back through a
  // call they already made.
  // The full ticket once its detail lands, the list's single-candidate group
  // until then. Ticket fields are identical in both, so only candidate reads
  // need this.
  const curFull = (detail && cur && detail.content_id === cur.content_id) ? detail : cur;
  const decidable = (curFull ? curFull.candidates.filter((p) => p.status === "pending") : []);
  // How many there REALLY are, from the list's own count, so the stepper does
  // not read "1 of 1" for the moment before the detail arrives.
  const nDecidable = (curFull === detail)
    ? decidable.length
    : ((cur && cur.n_decidable) || decidable.length);
  // In one-card mode the step pointer picks the card; when the reviewer steps
  // past the end, the ticket has no unrejected candidate left and we show that
  // plainly rather than an empty frame.
  const stepCard = decidable[Math.min(stepped, Math.max(decidable.length - 1, 0))] || null;
  const visible = (curFull
    ? (oneAtATime ? (stepCard ? [stepCard] : []) : curFull.candidates)
    : []);
  // The candidate under comparison: an explicit click wins, else the card being
  // decided, else this ticket's best.
  const shown = (curFull && ((focus && curFull.candidates.find((c) => c.suggestion_id === focus))
                             || (oneAtATime ? stepCard : null)
                             || curFull.candidates[0])) || null;

  /* THE DECISION MUST LAND BEFORE THE CARD MOVES. This used to fire the write
     without awaiting it and advance in the same click, so a reviewer saw the
     next pairing whether or not their rejection saved — and a failure set `err`,
     which replaced the entire queue with "Suggestions unavailable" after they
     had already moved on. Silent success and misattributed failure are both
     ways of not telling someone what happened to their decision. */
  const reject = async (suggestionId, advance) => {
    setBusy(true); setActionErr(null); setSaved(null);
    try {
      await T.suggestionReject({ suggestion_id: suggestionId });
      setBump((b) => b + 1);
      if (onChanged) onChanged();   // tell the parent: its header counts just moved
      setSaved("Not a match — recorded.");
      if (advance) setStepped((n) => n + 1);
    } catch (e) {
      setActionErr(e.message);   // stay on the card: the decision did not save
    } finally { setBusy(false); }
  };

  if (err) return <div className="sub-banner sub-banner-err"><b>Suggestions unavailable.</b> {err}</div>;
  if (!data) return <div className="rev-loading">Loading suggestions…</div>;

  const k = data.counts || {};
  const tk = k.tickets || {};
  return (
    <>
      <div className="sub-status">
        <span className="sub-pip muted" title={`scored by ${data.scorer}${data.air_model_version ? ` · model ${data.air_model_version}` : ""}${data.tau != null ? ` · suggested at p ≥ ${sugPct(data.tau)}` : ""}${data.generated_at ? ` · generated ${data.generated_at}` : ""}`}>
          <span className="sub-pip-dot" />{tk.pending || 0} tickets with a proposal
        </span>
        {data.calibration && data.calibration.available && (
          <span className="sub-pip muted"
            title={`Each card shows the measured hit-rate for its score AND its margin over that ticket's runner-up — ${data.calibration.basis}. Buckets under n=${data.calibration.min_n} say "not yet measured" rather than guess.`}>
            <span className="sub-pip-dot" />confidence measured on {data.calibration.n_scored} pairs
            {data.calibration.generated_at ? ` · ${data.calibration.generated_at}` : ""}
          </span>
        )}
      </div>

      <div className="ws-chips" role="tablist" aria-label="Suggestion state">
        {([["pending", `To confirm · ${tk.pending || 0}`],
             ["affirmed", `Confirmed · ${tk.affirmed || 0}`],
             ["rejected", `Not a match · ${tk.rejected || 0}`],
             ...(consideredOnly ? [["considered", `Below the bar · ${consideredOnly}`]] : [])]
          ).map(([v, label]) => (
          <button key={v} role="tab" aria-selected={view === v} className={"ws-chip" + (view === v ? " active" : "")}
            onClick={() => { setView(v); setSel(null); setPlat(null); }}>{label}</button>
        ))}
      </div>

      {/* PLATFORM FOCUS. Only shown when there is more than one platform to
          choose between — a single chip that cannot change anything is noise. */}
      {platsPresent.length > 1 && (
        <div className="ws-chips sug-plats" role="tablist" aria-label="Platform">
          <button role="tab" aria-selected={!plat}
            className={"ws-chip" + (!plat ? " active" : "")}
            onClick={() => { setPlat(null); setSel(null); }}>
            All · {allGroups.length}
          </button>
          {platsPresent.map((pk) => (
            <button key={pk} role="tab" aria-selected={plat === pk}
              className={"ws-chip" + (plat === pk ? " active" : "")}
              onClick={() => { setPlat(pk); setSel(null); }}>
              {pk} · {platCounts[pk]}
            </button>
          ))}
        </div>
      )}

      {!data.available && view === "pending" && (
        <div className="sub-banner sub-banner-abstain">
          <b>No proposals yet.</b> The suggestion pass runs with the daily sync once <code>SUGGEST_LINKS_ENABLED</code> is on and A.I.R.'s scorer is reachable.
        </div>
      )}

      {groups.length > 0 && (
        <div className="rev-layout">
          <div className="rev-list card-surface">
            {groups.map((g) => (
              <button key={g.content_id} className={"rev-row" + (cur && cur.content_id === g.content_id ? " active" : "")}
                onClick={() => setSel(g.content_id)}>
                {(g.candidates[0] && g.candidates[0].thumbnail)
                  ? <img className="rev-row-thumb" src={g.candidates[0].thumbnail} alt="" loading="lazy" />
                  : <span className="rev-row-thumb rev-row-thumb-empty" />}
                <span className="rev-row-main">
                  <span className="rev-row-id">{sugTrim(g.title_hook || g.title, 90)}</span>
                  <span className="rev-row-sub">
                    {sugTicketMetaShort(g)}
                    {g.ambiguous && <span className="rev-audit"> · ≈ ambiguous</span>}
                    {g.decided_by && <span className="rev-audit ok"> · {view} by {sugWho(g.decided_by)}</span>}
                  </span>
                </span>
                {/* The SAME number the card shows. This read SUGGESTED / REVIEW —
                    A.I.R.'s raw-score cut — so the list and the card could
                    disagree about the same ticket. */}
                <span className="rev-tier rev-tier-pct"
                  title={sugMeasuredTitle(g.candidates && g.candidates[0])}>
                  {sugPctOnly(g.candidates && g.candidates[0])}
                </span>
              </button>
            ))}
          </div>

          {cur && (
            <div className="rev-detail card-surface">
              <div className="rev-case-head">
                <div>
                  <div className="eyebrow">Ticket</div>
                  <div className="rev-case-id">{sugTrim(cur.title_hook || cur.title, 140)}</div>
                  <div className="rev-case-note">
                    {sugTicketMeta(cur)}
                    {cur.clickup_url && <> · <a href={cur.clickup_url} target="_blank" rel="noopener noreferrer">open in ClickUp</a></>}
                  </div>
                </div>
              </div>
              {cur.ambiguous && (
                <div className="rev-banner rev-banner-abstain">
                  <b>Ambiguous.</b> The matcher could not separate the winner from the runner-up. Compare the captions yourself.
                </div>
              )}

              {detailErr && (
                <div className="rev-banner rev-banner-abstain">
                  <b>Showing this ticket&rsquo;s top candidate only.</b> Its other
                  candidates could not be loaded ({detailErr}) — the card below is
                  safe to judge, but do not read it as the only option.
                </div>
              )}

              <SugCompare cur={curFull} shown={shown} asset={asset} assetErr={assetErr} />

              <div className="rev-question">Is this ticket about one of these posts?</div>
              {oneAtATime && nDecidable > 1 && (
                <div className="rev-case-note sug-stepper">
                  Deciding <b>{Math.min(stepped + 1, nDecidable)}</b> of{" "}
                  <b>{nDecidable}</b> candidates, best first.
                  {stepped > 0 && (
                    <button className="sub-link sug-step-back" onClick={() => setStepped(stepped - 1)}>
                      ← back
                    </button>
                  )}
                  <button className="sub-link sug-step-all" onClick={() => setOneAtATime(false)}>
                    show all {nDecidable}
                  </button>
                </div>
              )}
              {!oneAtATime && nDecidable > 1 && (
                <div className="rev-case-note sug-stepper">
                  Showing all {nDecidable}.
                  <button className="sub-link sug-step-all" onClick={() => { setOneAtATime(true); setStepped(0); }}>
                    one at a time
                  </button>
                </div>
              )}
              {oneAtATime && curFull === detail && decidable.length > 0
                && stepped >= decidable.length && (
                <div className="sub-banner sub-banner-abstain">
                  <b>No candidates left on this ticket.</b> Every proposal here has been
                  marked not-a-match. Pick another ticket, or
                  <button className="sub-link sug-step-all" onClick={() => setStepped(0)}>
                    start over
                  </button>.
                </div>
              )}
              <div className="rev-props">
                {visible.map((p, i) => (
                  <div key={p.suggestion_id}
                    /* `is-match` (a green row) was painted from p.band ===
                       "suggested" — the same non-monotonic cut as the badge, in
                       colour. screens-review.jsx still uses the class for its own
                       p.is_match, which is a different signal, so the style stays
                       and only this use goes. */
                    className={"rev-prop"
                      + (p.status !== "pending" ? " dismissed" : "")
                      + (shown && shown.suggestion_id === p.suggestion_id ? " active" : "")}
                    onClick={() => setFocus(p.suggestion_id)}
                    title="Show this post in the comparison above">
                    <span className="rev-prop-rank">#{(curFull.candidates.indexOf(p) + 1) || (i + 1)}</span>
                    {p.thumbnail
                      ? <img className="rev-prop-thumb" src={p.thumbnail} alt="" loading="lazy" />
                      : <span className="rev-prop-thumb rev-row-thumb-empty" />}
                    <span className="rev-prop-id">
                      <span className="rev-prop-date">{sugDate(p.published_at)}{p.platform ? ` · ${p.platform}` : ""}</span>
                      {p.caption && <span className="rev-prop-cap" title={p.caption}>{p.caption}</span>}
                    </span>
                    <span className="rev-prop-ev">
                      <span className="rev-chip" title={`${sugMeasuredTitle(p)}\n\n${sugEvidence(p)}`}>
                        ⓘ {sugMeasured(p)}
                      </span>
                      {p.permalink && <a className="rev-prop-link" href={p.permalink} target="_blank" rel="noopener noreferrer">open post</a>}
                    </span>
                    {p.status === "pending" ? (
                      <>
                        <button className="rev-dismiss" disabled={busy}
                          title="Mark this candidate wrong — local review state only, never writes to ClickUp"
                          onClick={() => reject(p.suggestion_id, oneAtATime)}>
                          {busy ? "Saving\u2026"
                            : (oneAtATime && stepped + 1 < decidable.length ? "Not a match — next" : "Not a match")}
                        </button>
                        <button className="rev-accept" disabled={!writesEnabled || busy}
                          title={writesEnabled ? (cur.affirmed_posts ? "Record this as an ADDITIONAL live post of the ticket (ClickUp keeps its first Live Link)" : "Link this ticket to this post (confirm first)") : "Writes are disabled on this deployment"}
                          onClick={() => setAffirming(p)}>{cur.affirmed_posts ? "Also live here" : "This is the match"}</button>
                      </>
                    ) : (
                      <span className="rev-audit">{p.status}{p.decided_by ? ` by ${sugWho(p.decided_by)}` : ""}{p.decided_note ? ` — ${p.decided_note}` : ""}</span>
                    )}
                  </div>
                ))}
              </div>
              {saved && <div className="sub-banner sub-banner-ok" role="status">{saved}</div>}
              {actionErr && (
                <div className="sub-banner sub-banner-err" role="alert">
                  <b>Not saved.</b> {actionErr} — this pairing is still undecided; try again.
                </div>
              )}
              <div className="rev-clear-note">The first affirm writes the post's link onto the ClickUp ticket through the same path as the Review Queue's accept; a cross-posted creative has a live post per platform, and each further affirm records an additional live post in Pulse. Not-a-match is local and never touches ClickUp.</div>
            </div>
          )}
        </div>
      )}

      {affirming && (
        <SuggestionAffirmModal suggestion={affirming} ticket={sugTrim(cur.title_hook || cur.title, 140)}
          writesEnabled={writesEnabled}
          onClose={(changed) => {
            setAffirming(null);
            // Tell the PARENT too: the subheader counts moved.
            if (changed) { setBump((b) => b + 1); if (onChanged) onChanged(); }
          }} />
      )}
    </>
  );
}

/* Confirm-before-write, the review AcceptModal's contract: preview resolves the FULL
   plan (no write); the write button stays disabled unless the server says ready. */
function SuggestionAffirmModal({ suggestion, ticket, writesEnabled, onClose }) {
  const T = window.TRACKER;
  const [plan, setPlan] = useSugState(null);
  const [err, setErr] = useSugState(null);
  const [result, setResult] = useSugState(null);
  const [phase, setPhase] = useSugState("resolving");
  const close = () => onClose(!!(result && result.affirmed));

  useSugEffect(() => {
    let live = true;
    T.suggestionAffirmPreview({ suggestion_id: suggestion.suggestion_id })
      .then((p) => { if (live) { setPlan(p); setPhase("ready"); } })
      .catch((e) => { if (live) { setErr(e.message); setPhase("ready"); } });
    return () => { live = false; };
  }, [suggestion.suggestion_id]);

  const doAffirm = async () => {
    setErr(null); setPhase("writing");
    try { setResult(await T.suggestionAffirm({ suggestion_id: suggestion.suggestion_id })); setPhase("done"); }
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
              <div className="sub-prev-k">Ticket</div><div className="sub-prev-v">{plan.orphan_title || plan.clickup_task_id || "—"}</div>
              <div className="sub-prev-k">Post it becomes</div><div className="sub-prev-v">{plan.live_link || "—"}</div>
              {/* The LAST thing seen before a write to ClickUp, so it is the last
                  place that may overstate. Measured rate, not the raw score. */}
              <div className="sub-prev-k">Confidence</div>
              <div className="sub-prev-v" title={sugMeasuredTitle(suggestion)}>
                {sugMeasured(suggestion)}
              </div>
            </div>
            {plan.warnings && plan.warnings.length > 0 && (
              <ul className="sub-list">{plan.warnings.map((w, i) => <li key={i}>{w}</li>)}</ul>
            )}
            {plan.errors && plan.errors.length > 0 && (
              <ul className="sub-list sub-list-err">{plan.errors.map((e, i) => <li key={i}>{e}</li>)}</ul>
            )}
            <div className="sub-confirm">
              {plan.ready
                ? <span className="sub-confirm-note">{plan.clickup_write
                    ? "This writes the post's link onto the ClickUp ticket. The matcher's proposal becomes a human decision."
                    : "This records an additional live post for the ticket in Pulse. ClickUp's Live Link keeps the first."}</span>
                : <span className="sub-confirm-note err">Not linkable yet — see the items above.</span>}
              <button className="sub-btn sub-btn-create" disabled={!plan.ready || !writesEnabled || phase === "writing"} onClick={doAffirm}>
                {phase === "writing" ? "Linking…" : "Link ticket to post"}
              </button>
            </div>
          </>
        )}
        {err && <div className="sub-banner sub-banner-err">{err}</div>}
        {result && (
          <div className="rev-banner rev-banner-ok">
            <b>Linked.</b> {result.clickup_written
              ? <>Live Link written to the ticket{v && v.verified === false ? " — but the read-back did not match; check the ticket" : " and read back"}.</>
              : <>Recorded as an additional live post of this ticket in Pulse.</>}
          </div>
        )}
        <div className="sub-actions"><button className="sub-btn sub-btn-ghost" onClick={close}>{result ? "Done" : "Cancel"}</button></div>
      </div>
    </div>
  );
}

window.SuggestionsPanel = SuggestionsPanel;
