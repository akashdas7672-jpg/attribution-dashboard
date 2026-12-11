import React, { useState } from 'react';
import { api, fmt, filterParams } from '../api.js';
import { useFetch } from '../useFetch.js';

// Panel 1: the Editor Impact Tracker. One row per editor — discovered purely from
// ClickUp assignees, so newly-assigned people appear automatically with no code change.
//
// content_count is the SOLID body of work (every credited item, all-time). The metric
// sums + the "metrics linked" coverage are date-range-reactive and count ONLY content
// whose ClickUp Live Link matches a Sprout post that has metrics. Coverage is honestly
// sparse (often 0 of N) until Live Links are added upstream — then it fills in on the
// next sync with no rebuild. The coverage cell makes that subset explicit so the sums
// are never mistaken for an editor's whole output.
export default function EditorImpactTracker({ filters, onSelectPost }) {
  const { data, loading, error } = useFetch(
    () => api.editors({ ...filterParams(filters), limit: 200 }),
    [filters.platform, filters.format, filters.start, filters.end, filters.includeReplies],
  );
  const [openId, setOpenId] = useState(null);

  return (
    <section className="surface panel">
      <div className="panel-head">
        <h2>Editor Impact Tracker</h2>
        <span className="muted">
          {data
            ? `${data.totals.editors} editors · metrics linked on ${fmt.n(data.totals.linked_items)} of ${fmt.n(data.totals.content_count)} credited items`
              + (data.totals.fallback_items ? ` · ${fmt.n(data.totals.fallback_items)} via asset-drop fallback` : '')
            : 'per-editor performance across credited content'}
        </span>
      </div>

      {loading && <p className="muted">Loading…</p>}
      {error && <p className="error">Failed: {error}</p>}
      {data && (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>#</th>
                <th>Editor</th>
                <th className="num">Content</th>
                <th>Metrics linked</th>
                <th className="num">Views</th>
                <th className="num">Impressions</th>
                <th className="num">Reach</th>
                <th className="num">Engagement</th>
              </tr>
            </thead>
            <tbody>
              {data.rows.map((r, i) => (
                <EditorRow
                  key={r.person_id}
                  rank={i + 1}
                  r={r}
                  expanded={openId === r.person_id}
                  onToggle={() => setOpenId(openId === r.person_id ? null : r.person_id)}
                  onSelectPost={onSelectPost}
                />
              ))}
            </tbody>
          </table>
          {data.rows.length === 0 && <p className="muted pad">No editors credited yet.</p>}
        </div>
      )}
    </section>
  );
}

function EditorRow({ rank, r, expanded, onToggle, onSelectPost }) {
  const linked = r.linked_items;
  const total = r.content_count;
  const pct = total ? Math.round((linked / total) * 100) : 0;
  const hasLinks = r.linked_post_ids.length > 0;

  return (
    <>
      <tr className="row-click" onClick={onToggle} aria-expanded={expanded}>
        <td className="muted">{rank}</td>
        <td>
          <span className="editor-cell">
            <Avatar name={r.display_name} />
            <span className="editor-id">
              <span className="editor-name">
                {r.display_name}
                {r.fallback_items > 0 && (
                  <span
                    className="conf conf-low"
                    title={`${r.fallback_items} of this editor's credits were recovered from the asset-delivery comment (lower confidence than a ClickUp assignee)`}
                  >
                    {r.fallback_items} via asset drop
                  </span>
                )}
              </span>
              <span className="editor-email muted">{r.email || '—'}</span>
            </span>
          </span>
        </td>
        <td className="num"><strong>{fmt.n(total)}</strong></td>
        <td>
          <div className="coverage" title={`${linked} of ${total} credited items have linked metrics`}>
            <div className="coverage-bar"><span style={{ width: `${pct}%` }} /></div>
            <span className={`coverage-label ${linked === 0 ? 'muted' : ''}`}>
              {fmt.n(linked)} of {fmt.n(total)}{linked === 0 ? ' · awaiting Live Links' : ''}
            </span>
          </div>
        </td>
        <td className="num">{fmt.n(r.views)}</td>
        <td className="num">{fmt.n(r.impressions)}</td>
        <td className="num">{fmt.n(r.reach)}</td>
        <td className="num">{fmt.n(r.engagement)}</td>
      </tr>
      {expanded && (
        <tr className="expand-row">
          <td aria-hidden="true" />
          <td colSpan={7}>
            {hasLinks ? (
              <div className="linked-posts">
                <span className="muted">Linked posts (metrics matched via Live Link):</span>
                {r.linked_post_ids.map((pid) => (
                  <button
                    key={pid}
                    type="button"
                    className="chip"
                    onClick={(e) => { e.stopPropagation(); onSelectPost && onSelectPost(pid); }}
                  >
                    {pid} ↗
                  </button>
                ))}
              </div>
            ) : (
              <p className="muted pad-sm">
                None of {r.display_name}&rsquo;s {fmt.n(total)} credited items has a Live Link
                that matches a Sprout post yet. Metrics appear here automatically as Live
                Links are added in ClickUp — no rebuild needed.
              </p>
            )}
          </td>
        </tr>
      )}
    </>
  );
}

// Editors have no platform/avatar in the data, so derive a stable initials badge.
function Avatar({ name }) {
  const initials = (name || '?')
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((s) => s[0].toUpperCase())
    .join('');
  return <span className="avatar" aria-hidden="true">{initials || '?'}</span>;
}
