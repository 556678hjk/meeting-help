import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// 開發時：前端 5173，API / WebSocket 轉給後端 8770
const backend = process.env.BACKEND_URL || 'http://127.0.0.1:8770';

export default defineConfig({
  plugins: [react()],
  server: {
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      '/api': backend,
      '/ws': { target: backend.replace(/^http/, 'ws'), ws: true },
    },
  },
});
