import path from 'node:path';
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';

const backend = process.env.ELAINAQQ_WEBUI_BACKEND ?? 'http://127.0.0.1:5201';

export default defineConfig({
  base: '/web/',
  plugins: [tailwindcss(), react()],
  resolve: { alias: { '@': path.resolve(process.cwd(), 'src') } },
  server: {
    port: 5178,
    strictPort: false,
    proxy: {
      '/api': { target: backend, changeOrigin: true },
      '/ws': { target: backend, changeOrigin: true, ws: true },
    },
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    rolldownOptions: {
      output: {
        entryFileNames: 'assets/app.js',
        chunkFileNames: 'assets/[name].js',
        assetFileNames: 'assets/[name][extname]',
      },
    },
  },
});
