import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// 后端 API 地址：开发期默认指向本地 FastAPI
const API_TARGET = process.env.VITE_API_TARGET ?? 'http://127.0.0.1:8000'

const PROXY = {
  '/api': {
    target: API_TARGET,
    changeOrigin: true,
  },
}

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: PROXY,
  },
  preview: {
    port: 4173,
    proxy: PROXY,
  },
  build: {
    outDir: 'dist',
    sourcemap: true,
  },
})
