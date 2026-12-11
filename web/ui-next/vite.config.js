import { defineConfig } from 'vite';

// The ui-next screens were authored as Babel-standalone globals (no per-file
// imports; they reference `React`/`ReactDOM` globally and wire cross-file pieces
// onto `window`). To build them under Vite WITHOUT rewriting every file to ESM,
// we compile JSX with the classic runtime (React.createElement) and provide
// React/ReactDOM as globals from main.jsx before the screen modules evaluate.
//
// Dev server proxies /api -> the FastAPI backend on :8000, so the browser fetches
// same-origin relative URLs (no CORS to configure). Port 5174 keeps the existing
// web/ui app on 5173 free to run side-by-side as the fallback.
export default defineConfig({
  esbuild: {
    jsx: 'transform',
    jsxFactory: 'React.createElement',
    jsxFragment: 'React.Fragment',
  },
  build: { target: 'esnext' }, // main.jsx uses top-level await to order the global modules
  server: {
    port: 5174,
    proxy: {
      '/api': {
        target: process.env.VITE_API_TARGET || 'http://localhost:8000',
        changeOrigin: true,
      },
    },
  },
});
