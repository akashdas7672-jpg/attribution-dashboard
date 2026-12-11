/* ============================================================
   screens-moment-pairs.jsx — the Moment Pairing Queue.

   Human-confirmed cut identity for the Second Chances moment card. Four
   measurement sessions established no automatic mechanism is trustworthy
   (exact captions: 47% precision, 0/13 recall on known truth), so every
   grouping is a human decision made here. Three things are structural,
   not styling:
     1. MANUAL PAIRING IS FIRST-CLASS and sits at the top — ten of the
        thirteen ground-truth pairs are caption-dissimilar, so pasting two
        permalinks is the feature's ONLY recall mechanism.
     2. THE TELEMETRY STRIP IS THE CALIBRATION LOOP. With an unvalidated
        matcher, accept-rate per score band IS the precision measurement.
        It renders in the UI, not in logs.
     3. Degraded states are labelled: missing thumbnail, missing views,
        durations (not recorded in the spine) — never a silent blank,
        never a broken image, and the string "not posted" exists nowhere.
   ============================================================ */
const { useState, useEffect } = React;

/* SINGLE-ACTIVE PLAYBACK (#66 contract, ported 2026-08-19).
   Before: every side auto-mounted on scroll WITH an autoplay parameter, so a scroll
   the queue left a trail of running players. Now exactly ONE pair is active at
   a time — only that pair's sides mount a player, and nothing autoplays, so
   scrolling can no longer start playback at all. Unmount is the pause: it is
   the only pause a cross-origin iframe honours (same reasoning as the cards).
   The store is module-level so the invariant is a property of the module, not
   of any component's state. */
const ACTIVE_PAIR = { id: null, subs: new Set() };
function setActivePair(id) {
  if (ACTIVE_PAIR.id === id) return;
  ACTIVE_PAIR.id = id;
  ACTIVE_PAIR.subs.forEach((fn) => fn(id));
}
function useActivePair(pairId) {
  const [active, setActive] = useState(ACTIVE_PAIR.id === pairId);
  useEffect(() => {
    const fn = (id) => setActive(id === pairId);
    ACTIVE_PAIR.subs.add(fn);
    setActive(ACTIVE_PAIR.id === pairId);
    return () => { ACTIVE_PAIR.subs.delete(fn); };
  }, [pairId]);
  return active;
}

function MomentPairsScreen() {
  const T = window.TRACKER;
  const [queue, setQueue] = useState(null);
  const [extra, setExtra] = useState([]);       // rows loaded past the first page
  const [stats, setStats] = useState(null);
  const [err, setErr] = useState(null);
  const [busy, setBusy] = useState(null);        // pair_id being decided
  const [manualA, setManualA] = useState("");
  const [manualB, setManualB] = useState("");
  const [manualMsg, setManualMsg] = useState(null);   // {ok, text}
  const [manualBusy, setManualBusy] = useState(false);
  const [focusId, setFocusId] = useState(null);   // pair_id under the keyboard
  const [ready, setReady] = useState({});         // pair_id -> evidence rendered
  const [kbNote, setKbNote] = useState(null);     // transient keyboard feedback
  const rowRefs = React.useRef({});
  const onEvidenceReady = React.useCallback(
    (pid, ok) => setReady((r) => (r[pid] === ok ? r : { ...r, [pid]: ok })), []);

  const pull = () => {
    T.momentQueue({ limit: 50 })
      .then((d) => { setQueue(d); setExtra([]); setErr(null); })
      .catch((e) => setErr(e.message));
    T.momentStats().then(setStats).catch(() => {});
  };

  const loadMore = () => {
    const all = [...queue.rows, ...extra].filter((r) => !r.unresolvable);
    const last = all[all.length - 1];
    // Cursor, not offset: offset paging skips rows when a decide shrinks the
    // pending set between pages (caught in review).
    T.momentQueue({ limit: 50, after_id: last ? last.pair_id : undefined })
      .then((d) => setExtra((x) => {
        const seen = new Set([...queue.rows, ...x].map((r) => r.pair_id));
        return [...x, ...d.rows.filter((r) => !seen.has(r.pair_id))];
      }))
      .catch((e) => setErr(e.message));
  };
  useEffect(() => { pull(); }, []); // eslint-disable-line react-hooks/exhaustive-deps
  // ACTIVE_PAIR is module-level, so leaving and re-entering the screen would
  // otherwise resurrect a stale "active" row — which, with the guard, is an
  // enabled verdict on a pair nobody selected. Clear it on unmount.
  useEffect(() => () => setActivePair(null), []);

  const decide = (pairId, decision) => {
    setBusy(pairId);
    // Where focus goes next is decided HERE, before the refetch. Leaving it on
    // the decided (now absent) row made findIndex return -1, and the next `j`
    // silently jumped to the TOP of the queue — a different, unexamined pair
    // sitting under a reviewer's rhythm. Review-caught; three keystrokes.
    const rows = [...((queue && queue.rows) || []), ...extra];
    const at = rows.findIndex((r) => r.pair_id === pairId);
    const next = at >= 0 ? rows.slice(at + 1).find((r) => !r.unresolvable) : null;
    T.momentDecide(pairId, decision)
      .then(() => { setBusy(null); setFocusId(next ? next.pair_id : null); pull(); })
      .catch((e) => { setBusy(null); setErr(e.message); });
  };

  const createManual = () => {
    if (manualBusy) return;                 // double-click raced the dup check in review
    setManualBusy(true);
    setManualMsg(null);
    T.momentManual(manualA.trim(), manualB.trim())
      .then((d) => {
        setManualMsg({ ok: true, text: `Pair confirmed (id ${d.pair_id}) — it now groups on Second Chances.` });
        setManualA(""); setManualB(""); pull();
      })
      .catch((e) => setManualMsg({ ok: false, text: e.message }))
      .finally(() => setManualBusy(false));
  };

  // ---- keyboard: decide and advance without the mouse ----
  const visibleRows = queue ? [...queue.rows, ...extra] : [];
  useEffect(() => {
    if (!visibleRows.length) return undefined;
    if (focusId === null || !visibleRows.some((r) => r.pair_id === focusId)) {
      // never leave focus dangling on a row that left the list
      setFocusId(visibleRows[0].pair_id);
      return undefined;
    }
    const onKey = (e) => {
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      const tag = (e.target.tagName || "").toLowerCase();
      if (tag === "input" || tag === "textarea" || e.target.isContentEditable) return;
      const idx = visibleRows.findIndex((r) => r.pair_id === focusId);
      const move = (d) => {
        const next = visibleRows[Math.min(visibleRows.length - 1, Math.max(0, idx + d))];
        if (next) {
          setFocusId(next.pair_id);
          const el = rowRefs.current[next.pair_id];
          if (el && el.scrollIntoView) el.scrollIntoView({ block: "nearest" });
        }
      };
      const verdict = { c: "confirmed", r: "rejected", d: "undecidable" }[e.key];
      if (e.key === "j" || e.key === "ArrowDown") { e.preventDefault(); move(1); setKbNote(null); }
      else if (e.key === "k" || e.key === "ArrowUp") { e.preventDefault(); move(-1); setKbNote(null); }
      else if (verdict) {
        const row = visibleRows[idx];
        if (!row || row.unresolvable) return;
        // The evidence guard applies to the keyboard exactly as it does to the
        // buttons — a shortcut must not become a way to decide blind.
        if (!ready[row.pair_id]) {
          setKbNote(`pair ${row.pair_id}: evidence is still loading — verdict not cast`);
          return;
        }
        // key auto-repeat fired N decides for one pair (the buttons were
        // guarded by `busy`, the keyboard was not) — review-caught
        if (busy !== null) return;
        e.preventDefault();
        setKbNote(null);
        decide(row.pair_id, verdict);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [visibleRows.map((r) => r.pair_id).join(","), focusId, ready, busy]); // eslint-disable-line react-hooks/exhaustive-deps

  if (err && !queue) return <div className="page"><div className="mpq-note err">Couldn't load the pairing queue: {err}</div></div>;
  if (!queue) return <div className="page"><div className="mpq-note">Loading the pairing queue…</div></div>;

  return (
    <div className="page">
      <div className="page-head">
        <div className="eyebrow">Human-confirmed grouping · no automatic matcher is trusted</div>
        <h1 className="page-title">Moment Pairing</h1>
        <p className="page-sub">
          Decide whether two posts are <b>the same cut</b>. Confirmed pairs group into one
          moment on Second Chances; nothing groups without a person confirming it here.
          Measured context: identical captions are the same cut only ~half the time, and
          most true cross-channel pairs have <i>different</i> captions — so the machine
          proposals below are candidates, not verdicts, and the manual form is how pairs
          the matcher can't see get captured.
        </p>
      </div>

      {/* -------- manual pairing — first-class, top of page -------- */}
      <div className="mpq-manual">
        <div className="mpq-manual-title">Create a pair manually</div>
        <div className="mpq-manual-sub">
          Paste the two published-post links. Both must be main-handle video posts the
          Second Chances cohort knows about. This records a <b>confirmed</b> pair.
          {" "}<span className="mpq-limitation">LinkedIn links can't be pasted yet — their
          URL form can't be keyed — so LinkedIn pairs arrive via machine proposals only.</span>
        </div>
        <div className="mpq-manual-row">
          <input className="mpq-in" placeholder="permalink A (e.g. https://www.instagram.com/reel/…)"
            value={manualA} onChange={(e) => setManualA(e.target.value)} />
          <input className="mpq-in" placeholder="permalink B (e.g. https://www.tiktok.com/@founderhq/video/…)"
            value={manualB} onChange={(e) => setManualB(e.target.value)} />
          <button className="mpq-btn confirm" disabled={manualBusy || !manualA.trim() || !manualB.trim()}
            onClick={createManual}>{manualBusy ? "Creating…" : "Create confirmed pair"}</button>
        </div>
        {manualMsg && (
          <div className={"mpq-manual-msg" + (manualMsg.ok ? " ok" : " err")}>{manualMsg.text}</div>
        )}
      </div>

      {/* -------- telemetry — the calibration loop, always visible -------- */}
      {stats && stats.ready && (
        <div className="mpq-stats">
          <span><b>{stats.totals.pending || 0}</b> pending</span>
          <span className="ok"><b>{stats.totals.confirmed || 0}</b> confirmed</span>
          <span className="bad"><b>{stats.totals.rejected || 0}</b> rejected</span>
          <span><b>{stats.totals.unsure || 0}</b> unsure</span>
          <span className="dim">{stats.seeded} seeded from measured evidence · {stats.manual} manual</span>
          {Object.entries(stats.by_band || {}).map(([band, b]) => (
            <span key={band} className="mpq-band" title={`confirmed ${b.confirmed} / rejected ${b.rejected} / unsure ${b.unsure} / pending ${b.pending}`}>
              {band}: {b.accept_rate == null ? "no decisions yet" : `${Math.round(b.accept_rate * 100)}% accepted`}
            </span>
          ))}
        </div>
      )}

      {queue.ready === false ? (
        <div className="cov-banner">The moment_pairs table isn't on this database yet —
          it appears after the next deploy/boot plus the backfill run. Nothing is broken.</div>
      ) : queue.rows.length === 0 ? (
        <div className="mpq-empty">
          The queue is empty — every current proposal has been decided.
          {" "}{queue.pending === 0 ? "New proposals arrive when the backfill runs with a higher cap (phase 2)." : ""}
        </div>
      ) : (
        <>
          <div className="mpq-count">{queue.pending} proposal{queue.pending === 1 ? "" : "s"} pending · grouped by cluster, strongest cluster first · showing {queue.rows.length + extra.length}</div>
          <div className="mpq-keys">
            <b>Keyboard</b> — <kbd>j</kbd>/<kbd>k</kbd> (or ↓/↑) move · <kbd>c</kbd> confirm ·
            {" "}<kbd>r</kbd> reject · <kbd>d</kbd> can't decide. The selected pair is the only one
            {" "}whose players load, and verdicts stay locked until both sides have rendered.
            {kbNote && <span className="mpq-kbnote"> {kbNote}</span>}
          </div>
          {[...queue.rows, ...extra].map((p) => (
            <PairRow key={p.pair_id} p={p} busy={busy} decide={decide} T={T}
              focused={focusId === p.pair_id}
              onFocus={setFocusId}
              onEvidenceReady={onEvidenceReady}
              rowRef={(el) => { rowRefs.current[p.pair_id] = el; }} />
          ))}
          {queue.rows.length + extra.length < queue.pending && (
            <button className="mpq-btn" onClick={loadMore}>
              Show more — {queue.pending - queue.rows.length - extra.length} still pending
            </button>
          )}
        </>
      )}
    </div>
  );
}

function ClusterStrip({ p }) {
  const c = p.cluster;
  if (!c) return null;
  const sibs = p.siblings || [];
  const decided = sibs.filter((x) => x.decision);
  const pending = sibs.length - decided.length;
  if (!sibs.length) {
    return <div className="mpq-cluster solo">only pending pair for both posts — no sibling verdicts to reconcile</div>;
  }
  return (
    <div className="mpq-cluster">
      <span className="mpq-cluster-head">
        Shares a post with <b>{sibs.length}</b> other pair{sibs.length === 1 ? "" : "s"}
        {" "}· this cluster: {c.posts} posts, {c.pending_pairs} pending pair
        {c.pending_pairs === 1 ? "" : "s"} (including this one)
      </span>
      {/* The consistency guard: a DECIDED sibling's verdict, not just a count.
          The failure this prevents is confirming leg 2 of a cross-product
          without knowing leg 1 was rejected (retro-tiering XP pattern). */}
      <span className="mpq-sibs">
        {decided.map((x) => (
          <span key={x.pair_id} className={"mpq-sib " + x.decision}>
            #{x.pair_id} {x.decision}
          </span>
        ))}
        {pending > 0 && <span className="mpq-sib pending">{pending} still pending</span>}
      </span>
    </div>
  );
}

function PairRow({ p, busy, decide, T, focused, onFocus, onEvidenceReady, rowRef }) {
  const isActive = useActivePair(p.pair_id);
  const [seen, setSeen] = useState({ a: false, b: false });
  const ready = seen.a && seen.b;
  useEffect(() => { if (focused) setActivePair(p.pair_id); }, [focused, p.pair_id]);
  useEffect(() => { if (onEvidenceReady) onEvidenceReady(p.pair_id, ready); }, [ready, p.pair_id, onEvidenceReady]);
  const seeA = React.useCallback((v) => setSeen((x) => (x.a === v ? x : { ...x, a: v })), []);
  const seeB = React.useCallback((v) => setSeen((x) => (x.b === v ? x : { ...x, b: v })), []);
  if (p.unresolvable) {
    return (
      <div className="mpq-pair unres">
        <div className="mpq-unres">One side of this pair ({p.missing_side}) is no longer in the
          cohort on this database — it can't be shown, so "same cut" can't be judged.
          Rejecting clears it from the pending count; it can be re-created manually if the
          post returns.</div>
        <div className="mpq-actions">
          <button className="mpq-btn reject" disabled={busy === p.pair_id}
            onClick={() => decide(p.pair_id, "rejected")}>Reject (unresolvable)</button>
        </div>
      </div>
    );
  }
  return (
    <div className={"mpq-pair" + (focused ? " focused" : "")} ref={rowRef}
         onClick={() => onFocus && onFocus(p.pair_id)}>
      <div className="mpq-score" title={`signals: ${(p.signals || []).join(", ")}`}>
        <span className="mpq-score-n">{p.score === null ? "—" : p.score.toFixed(3)}</span>
        <span className="mpq-score-band">{p.band}</span>
        <span className="mpq-signals">{(p.signals || []).join(" · ")}</span>
      </div>
      <ClusterStrip p={p} />
      <div className="mpq-sides">
        <PairSide s={p.a} T={T} active={isActive} onEvidence={seeA} />
        <PairSide s={p.b} T={T} active={isActive} onEvidence={seeB} />
      </div>
      {/* THE EVIDENCE GUARD: no verdict is reachable — by mouse or keyboard —
          until BOTH sides have rendered something the reviewer can look at.
          A decision here feeds attribution; it must never be castable on a
          pair whose evidence never appeared. */}
      {!ready && (
        <div className="mpq-guard">
          {isActive ? "loading both sides — verdicts unlock when each side's player (or its labelled reason) has rendered"
                    : "select this pair (click, or j/k) to load its evidence"}
        </div>
      )}
      <div className="mpq-actions">
        <button className="mpq-btn confirm" disabled={busy === p.pair_id || !ready}
          onClick={() => decide(p.pair_id, "confirmed")}>Same cut — confirm <kbd>c</kbd></button>
        <button className="mpq-btn reject" disabled={busy === p.pair_id || !ready}
          onClick={() => decide(p.pair_id, "rejected")}>Different — reject <kbd>r</kbd></button>
        {/* 'unsure' is retired here (see DECISIONS in web/moment_pairs.py): it
            left the queue exactly like a terminal state but said nothing about
            why. This says the true thing for the T4 population. */}
        <button className="mpq-btn undecidable" disabled={busy === p.pair_id || !ready}
          onClick={() => decide(p.pair_id, "undecidable")}>Can't decide from records <kbd>d</kbd></button>
      </div>
    </div>
  );
}

/* Inline preview, loading progressively: the iframe/video mounts only when the
   side scrolls into view (IntersectionObserver), so the operator can start
   deciding immediately and the first 50 rows don't spawn 100 players at once.
   Channel matrix from the live recon (embed_url is server-built):
     YT / TikTok / FB — iframe, no credentials, permalink-derived (no expiry).
     Instagram — lazy fetch of a short-lived Graph media_url via the media
       endpoint; plays in a <video> tag in production, degrades to a labelled
       state + open-in-Instagram link where the Meta token is absent.
     LinkedIn — no route (frame-blocked, no media path): labelled state.
   Playback IS the point — a still frame cannot separate two cuts from the same
   shoot, which is the ~47% false-pair population this queue exists to catch. */
/* TikTok mount discipline + denial detection, mirrored from the card list
   (Akamai-denial diagnosis 2026-07-31 — storm mounts trip edge bot-blocking;
   healthy players post x-tiktok-player messages, denial pages post nothing).
   This ALSO closes PR #51's flagged follow-up: queue embeds predated the
   liveness treatment — YouTube sides now carry the same enablejsapi onError
   detection as cards, and TikTok sides the same ready-or-timeout fallback. */
const TT_SLOTS = { inflight: 0 };
const TT_MAX_LOADING = 3;

function usePreviewVisible() {
  const ref = React.useRef(null);
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    const el = ref.current;
    if (!el || visible) return undefined;
    const near = () => {
      const r = el.getBoundingClientRect();
      return r.top < window.innerHeight + 200 && r.bottom > -200;
    };
    if (near()) { setVisible(true); return undefined; }
    // IntersectionObserver is the cheap path, but Chrome DEFERS its callbacks
    // while a page is hidden (verified in the preview browser: a manual
    // observer never fired with visibilityState 'hidden'), so a passive
    // scroll/resize re-check backs it up — scrolling still fires there.
    let io = null;
    if (typeof IntersectionObserver === "function") {
      io = new IntersectionObserver((es) => {
        if (es.some((e) => e.isIntersecting)) setVisible(true);
      }, { rootMargin: "200px" });
      io.observe(el);
    }
    const scroller = el.closest(".main") || window;
    const cleanup = () => {
      if (io) io.disconnect();
      scroller.removeEventListener("scroll", onCheck);
      window.removeEventListener("resize", onCheck);
    };
    function onCheck() { if (near()) { cleanup(); setVisible(true); } }
    scroller.addEventListener("scroll", onCheck, { passive: true });
    window.addEventListener("resize", onCheck, { passive: true });
    return cleanup;
  }, [visible]);
  return [ref, visible];
}

function SidePreview({ s, name, active, onEvidence }) {
  const [ref] = usePreviewVisible();
  const visible = active;                      // the ACTIVE pair is the only one that mounts media
  const [ig, setIg] = useState(null);          // media endpoint response
  const [framed, setFramed] = useState(false); // the iframe fired load
  useEffect(() => { if (!active) setFramed(false); }, [active]);
  // "Evidence rendered" means this side reached a state the reviewer can
  // actually LOOK AT:
  //   embed side  -> the iframe fired its load event (selection alone is NOT
  //                  evidence; review-caught, the first cut unlocked the
  //                  verdict the instant the pair was selected)
  //   instagram   -> the media endpoint answered (player or labelled reason)
  //   no route    -> the labelled state, which only renders once selected
  // Still-loading never counts. That is the whole value of the guard.
  const terminal = s.embed_url ? (active && framed)
    : s.channel === "instagram" ? (active && ig !== null)
      : active;
  useEffect(() => { if (onEvidence) onEvidence(!!terminal); }, [terminal, onEvidence]);
  useEffect(() => {
    if (!visible || s.channel !== "instagram" || ig) return;
    fetch(`/api/moment-pairs/media/${encodeURIComponent(s.post_id)}`)
      .then((r) => r.json()).then(setIg)
      .catch(() => setIg({ available: false, reason: "fetch_failed" }));
  }, [visible, s.channel, s.post_id, ig]);

  if (s.embed_url) {
    if (!active) {
      return <div className="mpq-preview" ref={ref}>
        <div className="mpq-thumb ph">player loads when this pair is selected — press <b>j</b>/<b>k</b> or click the pair</div>
      </div>;
    }
    return <QueueEmbed s={s} name={name} visible={visible} hostRef={ref}
             onFramed={() => setFramed(true)} />;
  }
  if (s.channel === "instagram") {
    return (
      <div className="mpq-preview" ref={ref}>
        {!visible || ig === null
          ? <div className="mpq-thumb ph">{visible ? "resolving Instagram media…" : "player loads when this pair is selected — press j/k or click the pair"}</div>
          : ig.available
            ? <video className="mpq-frame" src={ig.video_url} controls preload="metadata" />
            : <div className="mpq-thumb ph">
                {ig.reason === "no_token"
                  ? "Instagram playback needs the production Meta token — open the post instead"
                  : ig.reason === "withheld"
                    ? "Instagram withheld the video file (typical for copyrighted audio) — open the post instead"
                    : ig.reason === "graph_error"
                      ? "Instagram's API refused the media request — open the post instead"
                      : "Instagram media couldn't be resolved — open the post instead"}
              </div>}
      </div>
    );
  }
  return <div className="mpq-thumb ph" ref={ref}>no inline preview route for {name} — use the link below</div>;
}

/* Players load PAUSED (#66 contract). The allow="autoplay" permission stays
   on the iframe because the user's own press inside a cross-origin player
   needs it; we never pass an autoplay parameter ourselves. */
function QueueEmbed({ s, name, visible, hostRef, onFramed }) {
  const frameRef = React.useRef(null);
  const [ttSlot, setTtSlot] = useState(s.channel !== "tiktok");
  const [dead, setDead] = useState(null);   // 'tiktok' | YT error code | null
  const slotOwned = React.useRef(false);
  // A labelled dead/denied state IS evidence — the reviewer can read it — so
  // it satisfies the guard exactly as a loaded frame does. Reported from an
  // effect, never during render (setState-during-render would warn and can
  // reorder commits).
  useEffect(() => { if (dead != null && onFramed) onFramed(); }, [dead, onFramed]);
  const releaseSlot = () => {
    if (slotOwned.current) {
      slotOwned.current = false;
      TT_SLOTS.inflight = Math.max(0, TT_SLOTS.inflight - 1);
    }
  };
  useEffect(() => () => releaseSlot(), []);
  useEffect(() => {
    if (!visible || s.channel !== "tiktok" || ttSlot) return undefined;
    const tryGrab = () => {
      if (!slotOwned.current && TT_SLOTS.inflight < TT_MAX_LOADING) {
        TT_SLOTS.inflight++;
        slotOwned.current = true;
        setTtSlot(true);
        return true;
      }
      return false;
    };
    if (tryGrab()) return undefined;
    const iv = setInterval(() => { if (tryGrab()) clearInterval(iv); }, 300);
    return () => clearInterval(iv);
  }, [visible, s.channel, ttSlot]);
  useEffect(() => {
    if (!visible || dead != null) return undefined;
    if (s.channel === "tiktok" && !ttSlot) return undefined;
    if (s.channel !== "tiktok" && s.channel !== "youtube") return undefined;
    const onMsg = (e) => {
      const f = frameRef.current;
      if (!f || e.source !== f.contentWindow) return;
      let d = e.data;
      try { d = typeof d === "string" ? JSON.parse(d) : d; } catch (_) { return; }
      if (s.channel === "tiktok" &&
          d && (d["x-tiktok-player"] || d.type === "onPlayerReady")) {
        releaseSlot();
        window.removeEventListener("message", onMsg);
      }
      if (s.channel === "youtube" && d && d.event === "onError") {
        setDead(Number(d.info));
      }
    };
    window.addEventListener("message", onMsg);
    const t = s.channel === "tiktok"
      ? setTimeout(() => {
          if (slotOwned.current) { releaseSlot(); setDead("tiktok"); }
        }, 7000)
      : null;
    return () => {
      window.removeEventListener("message", onMsg);
      if (t) clearTimeout(t);
      releaseSlot();
    };
  }, [visible, s.channel, ttSlot, dead]);

  if (!visible) {
    return (
      <div className="mpq-preview" ref={hostRef}>
        <div className="mpq-thumb ph">preview loads as it scrolls into view…</div>
      </div>
    );
  }
  if (s.channel === "tiktok" && !ttSlot) {
    return (
      <div className="mpq-preview" ref={hostRef}>
        <div className="mpq-thumb ph">waiting for a player slot — TikTok limits how many load at once…</div>
      </div>
    );
  }
  if (dead != null) {
    const why = dead === "tiktok"
      ? "TikTok declined the embed — open the post instead"
      : dead === 100
        ? "removed from YouTube — open the post instead"
        : (dead === 101 || dead === 150)
          ? "YouTube blocks this video from embedding — open the post instead"
          : "the player can't play this video in an embed — open the post instead";
    return (
      <div className="mpq-preview" ref={hostRef}>
        {s.thumbnail
          ? <img className="mpq-thumb" src={s.thumbnail} alt={`${name} post preview`}
              onError={(e) => { e.target.outerHTML = '<div class="mpq-thumb ph">no preview available</div>'; }} />
          : <div className="mpq-thumb ph">{why}</div>}
        {s.thumbnail && <div className="mpq-frame-hint">{why}</div>}
      </div>
    );
  }
  const join = s.embed_url.includes("?") ? "&" : "?";
  // NO AUTOPLAY (#66 contract). enablejsapi stays: it is what carries
  // YouTube's onError codes, which is how a removed video gets labelled
  // instead of showing a dead frame.
  const src = s.channel === "youtube"
    ? s.embed_url + join + "playsinline=1&enablejsapi=1"
    : s.embed_url;
  const hint = s.channel === "tiktok"
    ? "paused — press play in the player (a fresh browser may first show TikTok's cookie notice)"
    : "paused — press play in the player";
  const arm = (el) => {
    frameRef.current = el;
    if (!el || el.__armed || s.channel !== "youtube") return;
    el.__armed = true;
    el.addEventListener("load", () => {
      try {
        el.contentWindow.postMessage(JSON.stringify({
          event: "listening", id: s.post_id, channel: "widget" }), "*");
      } catch (_) { /* detection stays off */ }
    });
  };
  return (
    <div className="mpq-preview" ref={hostRef}>
      <iframe className="mpq-frame" src={src} title={`${name} video preview`}
        ref={arm} onLoad={onFramed}
        allow="autoplay; encrypted-media; picture-in-picture; fullscreen"
        allowFullScreen
        sandbox="allow-scripts allow-same-origin allow-presentation" />
      <div className="mpq-frame-hint">{hint}</div>
    </div>
  );
}

function PairSide({ s, T, active, onEvidence }) {
  const name = (T.PLATFORMS[s.channel] || {}).name || s.channel;
  const href = safeHref(s.permalink);
  return (
    <div className="mpq-side">
      <SidePreview s={s} name={name} active={active} onEvidence={onEvidence} />
      <div className="mpq-side-meta">
        <span className="mpq-ch" title={name} aria-label={name} role="img">
          <PlatformIcon platform={s.channel} size={16} />
          <span className="mpq-ch-name">{name}</span>
        </span>
        {/* This queue decides whether two posts are the SAME CUT. "Aug 14" against
    "Aug 14" is the least useful possible rendering, and two posts a year apart
    looked identical. */}
        <span className="mpq-date">{fmtET(s.published_at, { withYear: true })}</span>
        <span className="mpq-views">{s.views === null ? "no views figure" : `${fmtFull(s.views)} views`}</span>
        <span className="mpq-dur dim">duration not recorded</span>
      </div>
      <div className="mpq-caption" title={s.caption || undefined}>{s.caption || <i>no caption stored</i>}</div>
      {href
        ? <a className="open-link" href={href} target="_blank" rel="noopener noreferrer">open post ↗</a>
        : <span className="mpq-nolink">no working link stored</span>}
    </div>
  );
}

Object.assign(window, { MomentPairsScreen });
