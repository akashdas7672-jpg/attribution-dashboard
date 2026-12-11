import React, { useEffect, useState } from 'react';
import { api } from './api.js';
import FilterBar from './components/FilterBar.jsx';
import AltVsMain from './components/AltVsMain.jsx';
import EditorImpactTracker from './components/EditorImpactTracker.jsx';
import ChannelRanking from './components/ChannelRanking.jsx';
import PostDetail from './components/PostDetail.jsx';

const DEFAULT_WINDOW_DAYS = 90;

function minusDays(isoDate, days) {
  const d = new Date(`${isoDate}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() - days);
  return d.toISOString().slice(0, 10);
}

// The shell owns the SHARED filter state + which post is open. Filters are fetched
// once (for dropdown options + data-backed date bounds), then the default range is
// applied and passed to every panel, so all panels render the SAME window on load
// and refetch together when filters change.
export default function App() {
  const [selectedPost, setSelectedPost] = useState(null);
  const [options, setOptions] = useState(null);
  const [defaults, setDefaults] = useState(null);
  const [filters, setFilters] = useState(null);
  const [error, setError] = useState(null);

  useEffect(() => {
    api
      .filters()
      .then((opts) => {
        setOptions(opts);
        const end = opts.date_max || '';
        let start = opts.date_min || '';
        if (end) {
          const windowStart = minusDays(end, DEFAULT_WINDOW_DAYS);
          start = !start || windowStart > start ? windowStart : start; // max(date_min, end-90d)
        }
        // The default range is the single source of truth for both the initial
        // load AND the Reset button, so they always agree.
        const def = { platform: '', format: '', start, end, includeReplies: false };
        setDefaults(def);
        setFilters(def);
      })
      .catch((e) => setError(e.message));
  }, []);

  if (error) {
    return (
      <div className="app">
        <p className="error">Failed to load dashboard: {error}</p>
      </div>
    );
  }
  if (!filters || !options) {
    return (
      <div className="app">
        <p className="muted">Loading…</p>
      </div>
    );
  }

  return (
    <div className="app">
      <header className="app-header">
        <div>
          <h1>Content Attribution</h1>
          <p className="muted">Performance across platforms · main vs alt · who made it</p>
        </div>
        <span className="range-pill">
          {filters.start || '…'} → {filters.end || '…'}
        </span>
      </header>

      <FilterBar options={options} filters={filters} defaults={defaults} onChange={setFilters} />

      <main className="app-main">
        <AltVsMain filters={filters} />
        <div className="two-col">
          <EditorImpactTracker filters={filters} onSelectPost={setSelectedPost} />
          <ChannelRanking filters={filters} />
        </div>
      </main>

      {selectedPost && (
        <PostDetail postId={selectedPost} onClose={() => setSelectedPost(null)} />
      )}

      <footer className="app-footer muted">Read-only view over attribution.db · v1</footer>
    </div>
  );
}
