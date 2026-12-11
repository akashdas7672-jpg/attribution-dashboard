import React from 'react';

// One shared, controlled filter bar. App owns the filter state and passes it to
// EVERY panel, so changing the date range (or platform/format/reply toggle) here
// recomputes the split cards, channels, AND editor tracker together — no panel is
// ever left showing all-time numbers while another is filtered.
export default function FilterBar({ options, filters, defaults, onChange }) {
  const set = (patch) => onChange({ ...filters, ...patch });
  // Reset returns to the SAME default window shown on first load (the 90-day
  // default), not the full all-time extent.
  const resetRange = () => onChange({ ...defaults });

  return (
    <section className="surface filterbar">
      <Select label="Platform" value={filters.platform} placeholder="All platforms"
        options={options.platforms} onChange={(v) => set({ platform: v })} />
      <Select label="Format" value={filters.format} placeholder="All formats"
        options={options.formats} onChange={(v) => set({ format: v })} />
      <Field label="From">
        <input type="date" value={filters.start || ''} min={options.date_min} max={options.date_max}
          onChange={(e) => set({ start: e.target.value })} />
      </Field>
      <Field label="To">
        <input type="date" value={filters.end || ''} min={options.date_min} max={options.date_max}
          onChange={(e) => set({ end: e.target.value })} />
      </Field>
      <label className="check">
        <input type="checkbox" checked={filters.includeReplies}
          onChange={(e) => set({ includeReplies: e.target.checked })} />
        include replies/retweets
      </label>
      <div className="filterbar-spacer" />
      <button type="button" className="reset-btn" onClick={resetRange}>Reset</button>
    </section>
  );
}

function Select({ label, value, onChange, options, placeholder }) {
  return (
    <Field label={label}>
      <select value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">{placeholder}</option>
        {(options || []).map((o) => <option key={o} value={o}>{o}</option>)}
      </select>
    </Field>
  );
}

function Field({ label, children }) {
  return (
    <label className="field">
      <span className="field-label">{label}</span>
      {children}
    </label>
  );
}
