// Tiny fetch layer. In dev, Vite proxies /api -> the FastAPI backend, so these
// are same-origin relative URLs. Override with VITE_API_BASE for other setups.
const BASE = import.meta.env.VITE_API_BASE || '';

async function getJSON(path) {
  const res = await fetch(`${BASE}${path}`);
  if (!res.ok) {
    let detail = res.statusText;
    try {
      detail = (await res.json()).detail || detail;
    } catch (_) {
      /* non-json error body */
    }
    throw new Error(`${res.status}: ${detail}`);
  }
  return res.json();
}

export const api = {
  filters: () => getJSON('/api/filters'),
  editors: (params = {}) => getJSON(`/api/editors?${qs(params)}`),
  leaderboard: (params = {}) => getJSON(`/api/leaderboard?${qs(params)}`),
  channels: (params = {}) => getJSON(`/api/channels?${qs(params)}`),
  split: (params = {}) => getJSON(`/api/split?${qs(params)}`),
  post: (postId) => getJSON(`/api/post/${encodeURIComponent(postId)}`),
};

function qs(params) {
  const sp = new URLSearchParams();
  Object.entries(params).forEach(([k, v]) => {
    if (v !== undefined && v !== null && v !== '') sp.set(k, v);
  });
  return sp.toString();
}

// Map the shared dashboard filter state -> the query params every panel sends,
// so split / channels / leaderboard all filter on the SAME window.
export function filterParams(f) {
  return {
    platform: f.platform || undefined,
    format: f.format || undefined,
    start: f.start || undefined,
    end: f.end || undefined,
    include_replies: f.includeReplies ? 'true' : undefined,
  };
}

// Allowlist URL schemes before putting an API-sourced value in an href. The
// permalink/drive/clickup URLs come from external systems (Sprout, ClickUp's
// user-fillable Live Link field) — untrusted per our security baseline — so a
// `javascript:`/`data:` URL must never reach an anchor. Returns the url only when
// it is http(s); otherwise null and the caller omits the link.
export function safeHref(url) {
  if (!url) return null;
  try {
    const u = new URL(url);
    return u.protocol === 'https:' || u.protocol === 'http:' ? url : null;
  } catch {
    return null;
  }
}

// Shared formatting helpers.
export const fmt = {
  n: (v) => (v === null || v === undefined ? '—' : Number(v).toLocaleString()),
  date: (v) => (v ? String(v).slice(0, 10) : '—'),
};
