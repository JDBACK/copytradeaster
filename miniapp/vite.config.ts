import react from '@vitejs/plugin-react'
import { defineConfig, loadEnv } from 'vite'

// The Mini App is served by the bot process under /miniapp/ (aiohttp static
// mount), so every asset path must be rooted at that subpath.  The dev server
// proxies API calls to the local aiohttp transport.
// https://vite.dev/config/
export default defineConfig(({ command, mode }) => {
  const fileEnv = loadEnv(mode, process.cwd(), 'VITE_')
  const devUserId = (process.env.VITE_DEV_USER_ID ?? fileEnv.VITE_DEV_USER_ID ?? '').trim()
  if (command === 'build' && devUserId) {
    throw new Error(
      'REFUSED: VITE_DEV_USER_ID must not be set during production build (SEC-04).',
    )
  }
  return {
    base: '/miniapp/',
    plugins: [react()],
    server: {
      proxy: {
        '/miniapp/api': {
          target: process.env.VITE_API_TARGET ?? 'http://127.0.0.1:8080',
          changeOrigin: true,
        },
      },
    },
    build: {
      target: 'es2020',
      sourcemap: false,
    },
  }
})
