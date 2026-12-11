import React from 'react';
import { api, fmt, safeHref } from '../api.js';
import { useFetch } from '../useFetch.js';

// Panel 4: full detail for one post, shown as a slide-over drawer. Surfaces the
// "find who made it" path — content drive link + editor credit — when present.
export default function PostDetail({ postId, onClose }) {
  const { data, loading, error } = useFetch(() => api.post(postId), [postId]);

  return (
    <div className="drawer-backdrop" onClick={onClose}>
      <aside className="drawer" onClick={(e) => e.stopPropagation()}>
        <div className="drawer-head">
          <h2>Post detail</h2>
          <button className="icon-btn" onClick={onClose} aria-label="Close">✕</button>
        </div>

        {loading && <p className="muted">Loading…</p>}
        {error && <p className="error">Failed: {error}</p>}
        {data && (
          <div className="drawer-body">
            <Block title="Post">
              <KV k="Platform" v={data.post.platform} />
              <KV k="Handle" v={<>{data.post.handle} <span className={`tag tag-${data.post.handle_type}`}>{data.post.handle_type}</span></>} />
              <KV k="Format" v={data.post.post_format} />
              <KV k="Published" v={fmt.date(data.post.published_at)} />
              <KV k="Source" v={data.post.source} />
              <KV k="Permalink" v={safeHref(data.post.permalink)
                ? <a href={safeHref(data.post.permalink)} target="_blank" rel="noreferrer">{data.post.permalink} ↗</a>
                : (data.post.permalink || '—')} />
            </Block>

            <Block title="Current metrics">
              {data.current_metrics ? (
                <div className="metric-grid">
                  <Metric label="Views" value={fmt.n(data.current_metrics.views)} />
                  <Metric label="Impressions" value={fmt.n(data.current_metrics.impressions)} />
                  <Metric label="Reach" value={fmt.n(data.current_metrics.reach)} />
                  <Metric label="Likes" value={fmt.n(data.current_metrics.likes)} />
                  <Metric label="Comments" value={fmt.n(data.current_metrics.comments)} />
                  <Metric label="Shares" value={fmt.n(data.current_metrics.shares)} />
                  <Metric label="Engagements" value={fmt.n(data.current_metrics.engagements)} />
                  <Metric label="As of" value={fmt.date(data.current_metrics.captured_at)} />
                </div>
              ) : <p className="muted">No metrics captured yet.</p>}
            </Block>

            <Block title="Attribution — who made it">
              {data.content ? (
                <>
                  <KV k="Content" v={data.content.title || data.content.content_id} />
                  <KV k="Pipeline" v={data.content.pipeline || '—'} />
                  <KV k="Drive link" v={safeHref(data.content.drive_link)
                    ? <a href={safeHref(data.content.drive_link)} target="_blank" rel="noreferrer">open in Drive ↗</a>
                    : <span className="muted">not linked yet</span>} />
                  {safeHref(data.content.clickup_url) &&
                    <KV k="ClickUp" v={<a href={safeHref(data.content.clickup_url)} target="_blank" rel="noreferrer">ticket ↗</a>} />}
                  <KV k="Editor" v={
                    data.editors.length
                      ? <span className="editor-credits">
                          {data.editors.map((e, i) => {
                            const low = e.attribution_method === 'asset_provider_fallback';
                            return (
                              <span key={i} className="editor-credit">
                                {e.display_name || e.person_id}
                                <span
                                  className={`conf ${low ? 'conf-low' : 'conf-high'}`}
                                  title={low
                                    ? 'Recovered from the asset-delivery comment — lower confidence than a ClickUp assignee'
                                    : 'Confirmed ClickUp assignee'}
                                >
                                  {low ? 'via asset drop' : 'assigned'}
                                </span>
                              </span>
                            );
                          })}
                        </span>
                      : <span className="muted">unattributed</span>} />
                </>
              ) : (
                <p className="muted">
                  No linked content yet — this post will re-link to its creative
                  (and editor) once the attribution step matches on permalink.
                </p>
              )}
            </Block>

            {data.history.length > 1 && (
              <Block title={`History (${data.history.length} snapshots)`}>
                <div className="table-wrap">
                  <table className="mini">
                    <thead><tr><th>Captured</th><th className="num">Views</th><th className="num">Impr.</th></tr></thead>
                    <tbody>
                      {data.history.map((h, i) => (
                        <tr key={i}>
                          <td>{fmt.date(h.captured_at)}</td>
                          <td className="num">{fmt.n(h.views)}</td>
                          <td className="num">{fmt.n(h.impressions)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </Block>
            )}
          </div>
        )}
      </aside>
    </div>
  );
}

function Block({ title, children }) {
  return (
    <div className="detail-block">
      <h3>{title}</h3>
      {children}
    </div>
  );
}

function KV({ k, v }) {
  return (
    <div className="kv">
      <span className="kv-k">{k}</span>
      <span className="kv-v">{v}</span>
    </div>
  );
}

function Metric({ label, value }) {
  return (
    <div className="metric">
      <div className="metric-value">{value}</div>
      <div className="metric-label">{label}</div>
    </div>
  );
}
