/* ============================================================
   main.jsx — Vite entry.

   The screen modules were written as Babel-standalone globals: each does
   `const { useState, ... } = React;` at module top and wires components onto
   `window`. So we (1) expose React/ReactDOM as globals, then (2) import the
   modules sequentially in the SAME order the original HTML loaded them, so the
   global wiring (AppCtx, useApp, PlatformIcon, the screen components, and finally
   app.jsx's ReactDOM.createRoot mount) resolves in dependency order.
   ============================================================ */
import React from 'react';
import * as ReactDOMClient from 'react-dom/client';
import { createPortal } from 'react-dom';
import './styles.css';

window.React = React;
window.ReactDOM = ReactDOMClient; // app.jsx calls ReactDOM.createRoot(...)
window.createPortal = createPortal; // lib.jsx MetricInfo renders its bubble to <body>


// Sequential so each module's top-level `React`/`window.*` reads see a populated
// global. data.js first (defines window.TRACKER store), then atoms, screens, shell.
await import('./tablesort.js'); // window.VD_SORT — the ONE table-sort comparator (lib.jsx SortTh uses it)
await import('./data.js');
await import('./lib.jsx');
await import('./analyze.jsx'); // AnalyzeBlock — used by the insights screen
await import('./archive.jsx'); // ArchiveMomentsPanel — Insights secondary (retrieval only) + topWinners
await import('./screens-main.jsx');
await import('./screens-posts.jsx'); // Posts — the full corpus, searchable/filterable
await import('./screens-registry.jsx'); // Channel Owners + Weekly Posting (ownership lens)
await import('./screens-events.jsx'); // Events — per-event clip tracking (#s=events)
await import('./screens-editors.jsx');
await import('./screens-insights.jsx');
await import('./screens-second-chances.jsx'); // Second chances — top-level section (#s=secondChances), extracted from Insights 2026-08-05
await import('./screens-trends.jsx'); // Trends — the Drive-fed daily report (#s=trends, browse; Ideas = act)
await import('./screens-deck.jsx'); // Weekly Platform Call Decks (deck preview)
await import('./screens-submit.jsx');
await import('./screens-suggestions.jsx'); // SuggestionsPanel — the Review Queue's "Suggested" tab (A.I.R.-scored proposals)
await import('./screens-review.jsx');
await import('./screens-sync.jsx'); // Data Sync — the weekly X CSV drop (#s=sync)
await import('./screens-moment-pairs.jsx'); // Moment Pairing — human-confirmed cut identity
await import('./app.jsx'); // mounts <App /> on import
