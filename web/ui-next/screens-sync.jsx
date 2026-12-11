/* ============================================================
   screens-sync.jsx — Data Sync (#s=sync): feeds & fallback

   TOP: per-feed receipts for the three automated drops (X classification
   Drive sweep, Daily Trend Report Drive pull, weekly transcript drops) —
   last file, dates, counts, and a SERVER-computed fresh/stale/refused/
   unconfigured verdict (the screen never does its own clock math; same
   policy as the Trends staleness banner).

   BELOW, folded behind a collapsed "Manual override" disclosure: the
   original uploaders, fully functional and unchanged — the fallback when
   an automated drop fails or isn't configured. Same validation gate,
   same store, nothing bypassed. Credits still re-land on the NEXT sync —
   auto_credit runs in the pipeline, so the TopBar "Sync now" button covers
   that; this screen only states it honestly rather than duplicating it.
   ============================================================ */
const { useState, useEffect, useRef } = React;

/* agoWall (wall-clock recency for ingest stamps) now lives in lib.jsx —
   shared with the Trends screen. */

/* One finished upload -> a compact honest receipt (or the server's refusal). */
function TrendResult({ r }) {
  if (!r.ok) {
    const errs = r.detail && Array.isArray(r.detail.errors) ? r.detail.errors : null;
    return (
      <div className="xcsv-result err">
        <b>{r.name}</b> — {r.err}
        {errs && errs.slice(0, 5).map((e, i) => <div key={i}>· {e}</div>)}
        {errs && errs.length > 5 ? <div>· …and {errs.length - 5} more</div> : null}
      </div>
    );
  }
  const rep = r.res.report || {};
  return (
    <div className="xcsv-result">
      <b>{r.res.report_date}</b>{r.res.replaced ? " (superseded the earlier upload of that day)" : ""} —{" "}
      {fmtNum(rep.trends)} trend{rep.trends === 1 ? "" : "s"}
      {rep.continuing > 0 ? ` (${fmtNum(rep.continuing)} continuing from earlier days)` : ""}
      {rep.briefs > 0 ? `, ${fmtNum(rep.briefs)} brief${rep.briefs === 1 ? "" : "s"}` : ""}
      {r.res.quiet_day ? ", flagged a quiet day" : ""}.
      {" "}Store now spans {fmtNum(r.res.store.reports)} report day{r.res.store.reports === 1 ? "" : "s"}.
    </div>
  );
}

function TrendDrop({ onDone }) {
  const T = window.TRACKER;
  const [drag, setDrag] = useState(false);
  const [busy, setBusy] = useState(null);       // filename mid-flight, else null
  const [results, setResults] = useState([]);   // newest first
  const inputRef = useRef(null);

  const handleFiles = async (fileList) => {
    const files = [...(fileList || [])];
    if (!files.length || busy) return;
    for (const f of files) {  // sequential: each receipt reflects the store it left behind
      setBusy(f.name);
      try {
        const res = await T.trendUpload(f);
        setResults((r) => [{ name: f.name, ok: true, res }, ...r]);
      } catch (e) {
        setResults((r) => [{ name: f.name, ok: false, err: e.message, detail: e.detail }, ...r]);
      }
    }
    setBusy(null);
    onDone && onDone();
  };

  return (
    <div className="card xcsv-card">
      <div
        className={"xcsv-drop" + (drag ? " drag" : "") + (busy ? " busy" : "")}
        onDragOver={(e) => { e.preventDefault(); setDrag(true); }}
        onDragLeave={() => setDrag(false)}
        onDrop={(e) => { e.preventDefault(); setDrag(false); handleFiles(e.dataTransfer.files); }}
        onClick={() => !busy && inputRef.current && inputRef.current.click()}
        role="button" tabIndex={0} aria-label="Upload a Daily Trend Report JSON"
        onKeyDown={(e) => { if ((e.key === "Enter" || e.key === " ") && !busy) inputRef.current.click(); }}
      >
        <input
          ref={inputRef} type="file" accept=".json,application/json" multiple
          style={{ display: "none" }}
          onChange={(e) => { handleFiles(e.target.files); e.target.value = ""; }}
        />
        {busy ? (
          <><span className="sync-spin" aria-hidden="true" /> Uploading {busy}…</>
        ) : (
          <>
            <div className="xcsv-drop-title">Drop a Daily Trend Report here</div>
            <div className="xcsv-drop-sub">or click to choose the file(s) — .json, one report per day</div>
          </>
        )}
      </div>
      {results.map((r, i) => <TrendResult key={results.length - i} r={r} />)}
    </div>
  );
}

/* ---- Feed receipts (the top section) --------------------------------- */

/* The verdict vocabulary is SERVER-computed (sweep.state / t.state /
   mirror.stale) — the badge only maps it to a label, never re-derives it. */
const FEED_BADGE = {
  fresh: ["ok", "fresh"],
  stale: ["stale", "stale"],
  refused: ["refused", "refused"],
  unconfigured: ["off", "manual only"],
  empty: ["off", "no data yet"],
};

function FeedBadge({ state }) {
  const [cls, label] = FEED_BADGE[state] || ["off", state || "unknown"];
  return <span className={"feed-badge " + cls}>{label}</span>;
}

/* X classification: the weekly Drive sweep receipt + the classification
   store it feeds. state comes from sweep.state (server verdict). */
function XFeedReceipt({ s }) {
  const sw = s.sweep || {};
  const state = sw.state || "unconfigured";
  const last = sw.last, ref = sw.last_refusal;
  return (
    <div className="card feed-card">
      <div className="feed-head">
        <span className="feed-title">X classification — weekly CSV (Drive sweep)</span>
        <FeedBadge state={state} />
      </div>
      {state === "unconfigured" ? (
        <div className="feed-line">
          The automated Drive sweep isn't configured yet (needs XCSV_DRIVE_FOLDER_ID and
          the GOOGLE_OAUTH_* pipeline identity) — the uploader under Manual override below
          is the path meanwhile.
        </div>
      ) : (
        <div className="feed-line">
          {sw.coverage_through
            ? <>Drops covered through <b>{sw.coverage_through}</b></>
            : <>No Drive drop accepted yet</>}
          {" "}· latest expected drop {sw.expected_drop_date} (Mondays).
        </div>
      )}
      {last && (
        <div className="feed-line">
          Last drop: <b>{last.file}</b> — {fmtNum(last.rows)} row{last.rows === 1 ? "" : "s"} →{" "}
          {fmtNum(last.classified)} classified ({fmtNum(last.text)} text / {fmtNum(last.video)} video)
          {last.at ? <>, accepted {agoWall(Date.parse(last.at))}</> : null}.
        </div>
      )}
      {ref && (
        <div className="feed-line feed-refusal">
          Last drop refused ({ref.date}
          {ref.at ? <>, {agoWall(Date.parse(ref.at))}</> : null}):{" "}
          {(ref.errors || []).slice(0, 3).join("; ")}
          {(ref.errors || []).length > 3 ? ` …and ${ref.errors.length - 3} more` : ""}
          {" "}— nothing was ingested. Fix + re-upload the pair in Drive to clear this.
          (Manual override below can land the corrected CSV now — credits follow on the
          next sync — but this badge stays "refused" until the Drive pair is fixed.)
        </div>
      )}
      <div className="xcsv-store-line">
        <b>{fmtNum(s.total)}</b> tweets classified
        ({fmtNum(s.text)} text / {fmtNum(s.video)} video)
        {s.last_ingested_at ? <> · last ingest {agoWall(Date.parse(s.last_ingested_at))}</> : null}
      </div>
      <div className="xcsv-store-files">
        {s.files.length
          ? <>In the drop dir: {s.files.join(", ")}</>
          : <>The drop dir is empty — classifications above came from earlier drops.</>}
      </div>
    </div>
  );
}

/* Daily Trend Report: the Drive-pull mirror verdict (server-computed stale)
   + the report-items store the manual uploader feeds. */
function TrendFeedReceipt({ mirror, store }) {
  const state = !mirror.latest ? "empty" : (mirror.stale ? "stale" : "fresh");
  return (
    <div className="card feed-card">
      <div className="feed-head">
        <span className="feed-title">Daily Trend Report (Drive pull)</span>
        <FeedBadge state={state} />
      </div>
      <div className="feed-line">
        {mirror.latest ? (
          <>Last report: <b>{mirror.latest}</b>
            {mirror.days_old != null
              ? <> ({mirror.days_old === 0 ? "today" : `${mirror.days_old}d old`})</> : null}
            {" "}· daily pull at {mirror.pull_utc} UTC.</>
        ) : (
          <>No reports stored yet — the daily pull lands at {mirror.pull_utc} UTC;
            the last good report stays available once one lands.</>
        )}
      </div>
      {store && (
        <React.Fragment>
          <div className="xcsv-store-line">
            <b>{fmtNum(store.reports)}</b> report day{store.reports === 1 ? "" : "s"}
            {" "}· {fmtNum(store.distinct_trends)} distinct trend{store.distinct_trends === 1 ? "" : "s"}
            {" "}({fmtNum(store.trend_rows)} day-rows)
            {store.latest_report_date ? <>
              {" "}· latest {store.latest_report_date}
              {store.latest ? <> ({fmtNum(store.latest.trends)} trends
                {store.latest.quiet_day ? ", quiet day" : ""})</> : null}
            </> : null}
            {store.last_ingested_at ? <> · last ingest {agoWall(Date.parse(store.last_ingested_at))}</> : null}
          </div>
          <div className="xcsv-store-files">
            {store.files.length
              ? <>In the drop dir: {store.files.join(", ")}</>
              : <>The drop dir is empty — no reports have landed yet.</>}
          </div>
        </React.Fragment>
      )}
    </div>
  );
}

/* Transcript drops: the weekly corpus sweep receipt (coverage watermark is
   THE staleness signal — same stamp every archive receipt carries). */
function TranscriptFeedReceipt({ t }) {
  const state = t.state || "unconfigured";
  const pending = t.pending_git_shards || [];
  return (
    <div className="card feed-card">
      <div className="feed-head">
        <span className="feed-title">Transcript drops (weekly corpus)</span>
        <FeedBadge state={state} />
      </div>
      {state === "unconfigured" ? (
        <div className="feed-line">
          The Drive pipeline identity isn't configured — the laptop fetcher runbook
          (docs/INDEX-REFRESH.md) is the fallback.
        </div>
      ) : (
        <div className="feed-line">
          Corpus covered through <b>{t.coverage_through || "—"}</b>
          {" "}· latest expected drop {t.expected_drop_date} (Mondays).
        </div>
      )}
      {pending.length > 0 && (
        <div className="feed-line feed-warn">
          {pending.length} swept shard{pending.length === 1 ? "" : "s"} awaiting git catch-up:{" "}
          {pending.join(", ")} — re-run the importer locally against the same drop
          and commit.
        </div>
      )}
    </div>
  );
}

function SyncScreen() {
  const T = window.TRACKER;
  const [store, setStore] = useState(null);
  const [err, setErr] = useState(null);
  const [trends, setTrends] = useState(null);
  const [trendErr, setTrendErr] = useState(null);
  const [mirror, setMirror] = useState(null);
  const [mirrorErr, setMirrorErr] = useState(null);
  const [transcripts, setTranscripts] = useState(null);
  const [transcriptErr, setTranscriptErr] = useState(null);
  const refresh = () => T.xcsvStatus().then((s) => { setStore(s); setErr(null); })
    .catch((e) => setErr(e.message));
  const refreshTrends = () => {
    T.trendStatus().then((s) => { setTrends(s); setTrendErr(null); })
      .catch((e) => setTrendErr(e.message));
    T.trendsReports().then((s) => { setMirror(s); setMirrorErr(null); })
      .catch((e) => setMirrorErr(e.message));
  };
  const refreshTranscripts = () => T.transcriptStatus()
    .then((s) => { setTranscripts(s); setTranscriptErr(null); })
    .catch((e) => setTranscriptErr(e.message));
  useEffect(() => { refresh(); refreshTrends(); refreshTranscripts(); }, []);

  return (
    <div className="page">
      <div className="page-head">
        <h1 className="page-title">Data Sync</h1>
        <p className="page-sub">
          Feeds & fallback: the three automated drops land on their own — the receipts
          below say what arrived, when, and whether the feed is fresh. Credits and
          matches re-land on the next sync (the ⟳ Sync now button, top right). If an
          automated drop fails, the manual uploaders under Manual override are the
          fallback — same validation gate, same store.
        </p>
      </div>

      {err && <div className="xcsv-result err">Classification store unavailable: {err}</div>}
      {store && <XFeedReceipt s={store} />}

      {(trendErr || mirrorErr) && (
        <div className="xcsv-result err">
          Trend feed receipt unavailable: {trendErr || mirrorErr}
        </div>
      )}
      {mirror && <TrendFeedReceipt mirror={mirror} store={trends} />}

      {transcriptErr && (
        <div className="xcsv-result err">
          Transcript feed receipt unavailable: {transcriptErr}
        </div>
      )}
      {transcripts && <TranscriptFeedReceipt t={transcripts} />}

      <details className="sync-manual">
        <summary>Manual override — upload a drop by hand</summary>
        <p className="sync-manual-copy">
          These uploaders are the fallback when an automated drop fails or isn't
          configured — same validation gate, same store, nothing bypassed.
        </p>

        <div className="page-head" style={{ marginTop: 12 }}>
          <h2 className="page-title" style={{ fontSize: 17 }}>Weekly X classification CSV</h2>
          <p className="page-sub">
            The weekly X text-vs-video classification CSV — scrape-derived (not in any
            Sprout export); it's what credits @founderhq text originals to Larry. Uploads
            are validated and stored immediately.
          </p>
        </div>

        <div className="page-head" style={{ marginTop: 20 }}>
          <h2 className="page-title" style={{ fontSize: 17 }}>Daily Trend Report</h2>
          <p className="page-sub">
            The external TT/X trend-watch task's daily JSON — trends only, by design
            (it has no access to Founder's material; matching against his words happens
            on our side). One report per day; re-uploading a day supersedes it, and a
            trend id that recurs across days is the same trend continuing.
          </p>
        </div>
        <TrendDrop onDone={refreshTrends} />
      </details>
    </div>
  );
}

Object.assign(window, { SyncScreen });
