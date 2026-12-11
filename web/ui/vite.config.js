import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// The dev server proxies /api -> the FastAPI backend on :8000, so the frontend
// fetches same-origin relative URLs and there's no CORS to think about in dev.
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: process.env.VITE_API_TARGET || 'http://localhost:8000',
        changeOrigin: true,
      },
    },
  },
});
