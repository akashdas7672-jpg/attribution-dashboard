import React from 'react';

// Sprout exposes no per-handle avatar, so we mark each handle with a per-PLATFORM
// badge instead: brand colour + short glyph. Self-contained (no external image
// requests, no icon dependency) to stay within the read-only, no-3rd-party setup.
const PLATFORMS = {
  instagram: {
    bg: 'radial-gradient(circle at 30% 107%, #fdf497 0%, #fd5949 45%, #d6249f 60%, #285AEB 90%)',
    fg: '#fff',
    label: 'Ig',
  },
  tiktok: { bg: '#010101', fg: '#fff', label: 'Tk' },
  youtube: { bg: '#FF0000', fg: '#fff', label: 'Yt' },
  facebook: { bg: '#1877F2', fg: '#fff', label: 'Fb' },
  x: { bg: '#000000', fg: '#fff', label: 'X' },
  twitter: { bg: '#000000', fg: '#fff', label: 'X' },
  threads: { bg: '#000000', fg: '#fff', label: '@' },
  linkedin: { bg: '#0A66C2', fg: '#fff', label: 'in' },
};

const FALLBACK = { bg: 'var(--surface-2)', fg: 'var(--text-muted)', label: '•' };

export default function PlatformIcon({ platform, size = 18 }) {
  const p = PLATFORMS[(platform || '').toLowerCase()] || FALLBACK;
  return (
    <span
      className="pf-icon"
      title={platform || 'unknown platform'}
      aria-label={platform || 'unknown platform'}
      style={{ width: size, height: size, background: p.bg, color: p.fg }}
    >
      {p.label}
    </span>
  );
}
