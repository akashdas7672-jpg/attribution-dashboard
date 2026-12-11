import React from 'react';
import { api, fmt, filterParams } from '../api.js';
import { useFetch } from '../useFetch.js';

// Panel 3: side-by-side main vs alt totals. Honors the shared filters from App, so
// the summary cards reflect the SAME date range as the editor tracker + channels.
export default function AltVsMain({ filters }) {
  const { data, loading, error } = useFetch(
    () => api.split(filterParams(filters)),
    [filters.platform, filters.format, filters.start, filters.end, filters.includeReplies],
  );

  if (loading) return <Card><p className="muted">Loading split…</p></Card>;
  if (error) return <Card><p className="error">Failed: {error}</p></Card>;

  const segments = [
    { key: 'main', label: 'Main handles', accent: 'var(--accent)' },
    { key: 'alt', label: 'Alt handles', accent: 'var(--accent-2)' },
  ];

  return (
    <div className="split-grid">
      {segments.map(({ key, label, accent }) => {
        const s = data[key];
        return (
          <div className="surface split-card" key={key} style={{ '--seg-accent': accent }}>
            <div className="split-head">
              <span className="seg-dot" />
              <h3>{label}</h3>
              <span className="muted">{fmt.n(s.handles)} handles</span>
            </div>
            <div className="stat-row">
              <Stat label="Posts" value={fmt.n(s.posts)} />
              <Stat label="Views" value={fmt.n(s.total_views)} />
              <Stat label="Impressions" value={fmt.n(s.total_impressions)} />
            </div>
          </div>
        );
      })}
    </div>
  );
}

function Stat({ label, value }) {
  return (
    <div className="stat">
      <div className="stat-value">{value}</div>
      <div className="stat-label">{label}</div>
    </div>
  );
}

function Card({ children }) {
  return <div className="surface" style={{ gridColumn: '1 / -1' }}>{children}</div>;
}
