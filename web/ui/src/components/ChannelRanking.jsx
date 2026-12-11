import React from 'react';
import { api, fmt, filterParams } from '../api.js';
import { useFetch } from '../useFetch.js';
import PlatformIcon from './PlatformIcon.jsx';

// Panel 2: handles ranked by total views + impressions. Honors the shared filters
// (date range / platform / format) passed from App, recomputing with every change.
export default function ChannelRanking({ filters }) {
  const { data, loading, error } = useFetch(
    () => api.channels({ ...filterParams(filters), limit: 25 }),
    [filters.platform, filters.format, filters.start, filters.end, filters.includeReplies],
  );

  return (
    <section className="surface panel">
      <div className="panel-head">
        <h2>Channels</h2>
        <span className="muted">handles by total views</span>
      </div>

      {loading && <p className="muted">Loading…</p>}
      {error && <p className="error">Failed: {error}</p>}
      {data && (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>#</th><th>Handle</th>
                <th className="num">Views</th><th className="num">Impressions</th><th className="num">Posts</th>
              </tr>
            </thead>
            <tbody>
              {data.rows.map((r, i) => (
                <tr key={r.handle}>
                  <td className="muted">{i + 1}</td>
                  <td>
                    <span className="handle-cell">
                      <PlatformIcon platform={r.platform} />
                      <span>{r.handle}</span>
                      <span className={`tag tag-${r.handle_type}`}>{r.handle_type}</span>
                    </span>
                  </td>
                  <td className="num strong">{fmt.n(r.total_views)}</td>
                  <td className="num">{fmt.n(r.total_impressions)}</td>
                  <td className="num muted">{fmt.n(r.posts)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {data.rows.length === 0 && <p className="muted pad">No handles match these filters.</p>}
        </div>
      )}
    </section>
  );
}
