import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import UnoCSS from 'unocss/vite'
import { VitePWA } from 'vite-plugin-pwa'
import { resolve, dirname } from 'path'
import { readFileSync, existsSync } from 'fs'
import { fileURLToPath } from 'url'
import type { Plugin } from 'vite'
import { PUBLIC_KB_NAVIGATE_DENYLIST } from './src/config/pwa'

const __dirname = dirname(fileURLToPath(import.meta.url))

const BACKEND_PORT_FILE = resolve(__dirname, '..', 'backend', '.backend-port')
const DEFAULT_BACKEND_PORT = 8010

function getBackendPort(): number {
  try {
    if (existsSync(BACKEND_PORT_FILE)) {
      return parseInt(readFileSync(BACKEND_PORT_FILE, 'utf-8').trim(), 10)
    }
  } catch {}
  return DEFAULT_BACKEND_PORT
}

/** Small plugin that exposes the backend port at runtime for tooling */
function backendPortPlugin(): Plugin {
  return {
    name: 'backend-port',
    configureServer(server) {
      // Make the backend port available via a virtual endpoint
      server.middlewares.use('/__backend_port', (_req, res) => {
        res.setHeader('Content-Type', 'text/plain')
        res.end(String(getBackendPort()))
      })
    },
  }
}

export default defineConfig({
  plugins: [
    vue(),
    UnoCSS(),
    backendPortPlugin(),
    VitePWA({
      registerType: 'autoUpdate',
      includeAssets: ['favicon.svg', 'apple-touch-icon.png'],
      manifest: {
        name: 'DocMind 文档问答与合同核验',
        short_name: 'DocMind',
        description: '上传制度、模板与合同版本，答案带出处，差异逐条给证据',
        theme_color: '#1d4ed8',
        background_color: '#ffffff',
        display: 'standalone',
        scope: '/',
        start_url: '/',
        icons: [
          {
            src: 'pwa-192x192.svg',
            sizes: '192x192',
            type: 'image/svg+xml',
            purpose: 'any'
          },
          {
            src: 'pwa-512x512.svg',
            sizes: '512x512',
            type: 'image/svg+xml',
            purpose: 'any'
          },
          {
            src: 'pwa-maskable-512x512.svg',
            sizes: '512x512',
            type: 'image/svg+xml',
            purpose: 'maskable'
          }
        ]
      },
      workbox: {
        // 批次 52：只预缓存应用外壳（index.html、入口 JS/CSS、图标、manifest），
        // 不再把全部路由 chunk 与重资产（图表/编辑器/katex 字体等）塞进 precache。
        // 白名单是主闸门；globIgnores 再显式排除已知的路由/重库 chunk（纵深防御）。
        globPatterns: [
          'index.html',
          'manifest.webmanifest',
          'registerSW.js',
          'favicon.svg',
          'apple-touch-icon.png',
          'pwa-*.svg',
          // 入口及首屏静态闭包中的壳层 chunk（名称前缀来自 Vite/Rolldown 默认命名）
          'assets/js/index-*.js',
          'assets/js/rolldown-runtime-*.js',
          'assets/js/vue-*.js',
          'assets/js/vue-i18n-*.js',
          'assets/js/axios-*.js',
          'assets/js/lodash-*.js',
          'assets/js/app-*.js',
          'assets/js/locales-*.js',
          'assets/js/Button-*.js',
          'assets/js/light-*.js',
          'assets/js/flatten-*.js',
          'assets/js/startOfWeek-*.js',
          'assets/css/index-*.css',
        ],
        globIgnores: [
          'assets/js/{chat,knowledge,workflow,editor,dashboard,login,agent,reviews,prompts,search,notifications,organizations,settings,scheduled-tasks,systemHelp,systemAbout,users,conversations,mcp-servers,monitoring,firsthome,artifacts,legal,public}-*.js',
          // vue-*.js 通配会覆盖以下两个路由级 chunk，显式排除；
          // charts/katex/... 为重资产，一律不进 precache。
          'assets/js/{vue-flow,vueuse,virtual-scroller,charts,katex,highlight,markdown,qrcode}-*.js',
          'assets/css/{chat,knowledge,workflow,editor,dashboard,login,agent,reviews,prompts,search,notifications,organizations,settings,scheduled-tasks,systemHelp,systemAbout,users,conversations,mcp-servers,monitoring,firsthome,artifacts,legal,public}-*.css',
          'assets/css/{vue-flow,virtual-scroller,charts,katex,highlight,markdown,qrcode}-*.css',
        ],
        maximumFileSizeToCacheInBytes: 512 * 1024,
        // 公开知识库必须走网络（nginx 单独下发 embed 头）；预缓存 index.html
        // 的 SAMEORIGIN 响应会让 iframe 被浏览器拒绝。
        navigateFallbackDenylist: PUBLIC_KB_NAVIGATE_DENYLIST,
        runtimeCaching: [
          {
            urlPattern: /^https:\/\/fonts\.googleapis\.com\/.*/i,
            handler: 'CacheFirst',
            options: {
              cacheName: 'google-fonts-cache',
              expiration: {
                maxEntries: 10,
                maxAgeSeconds: 60 * 60 * 24 * 365
              },
              cacheableResponse: {
                statuses: [0, 200]
              }
            }
          },
          {
            urlPattern: /^https:\/\/fonts\.gstatic\.com\/.*/i,
            handler: 'CacheFirst',
            options: {
              cacheName: 'gstatic-fonts-cache',
              expiration: {
                maxEntries: 10,
                maxAgeSeconds: 60 * 60 * 24 * 365
              },
              cacheableResponse: {
                statuses: [0, 200]
              }
            }
          },
        ]
      }
    })
  ],
  // 预打包显式声明：避免 dev 会话中途发现新依赖触发「new dependencies
  // optimized / page reload」，造成点击某路由时整页重载与长时间转圈。
  optimizeDeps: {
    include: [
      'vue',
      'vue-router',
      'pinia',
      'vue-i18n',
      'naive-ui',
      '@vicons/ionicons5',
      'axios',
      'dayjs',
      'lodash-es',
      'markdown-it',
      'highlight.js/lib/common',
      '@vscode/markdown-it-katex',
      'dompurify',
      'echarts/core',
      'echarts/charts',
      'echarts/components',
      'echarts/renderers',
      'vue-virtual-scroller',
      '@vue-flow/core',
      '@vue-flow/background',
      '@vue-flow/controls',
      '@vue-flow/minimap',
      '@xterm/xterm',
      '@xterm/addon-fit',
      '@vueuse/core',
      'qrcode',
      'js-cookie',
    ],
  },
  resolve: {
    alias: {
      '@': resolve(__dirname, 'src'),
    },
  },
  server: {
    // 启动后在后台预热入口与常用路由模块（dev 首次点击不再现场编译等待）
    warmup: {
      clientFiles: [
        './src/main.ts',
        './src/layouts/index.vue',
        './src/views/firsthome/index.vue',
        './src/views/login/index.vue',
        './src/views/dashboard/index.vue',
        './src/views/dashboard/user.vue',
        './src/views/dashboard/admin.vue',
        './src/views/chat/index.vue',
        './src/views/knowledge/index.vue',
        './src/views/knowledge/bases.vue',
        './src/views/search.vue',
        './src/views/reviews/index.vue',
        './src/views/workflow/index.vue',
        './src/views/agent/index.vue',
        './src/views/agent/runs/index.vue',
        './src/views/scheduled-tasks/index.vue',
        './src/views/prompts/index.vue',
        './src/views/promptPlayground/index.vue',
        './src/views/approvals/index.vue',
      ],
    },
    proxy: {
      '/api/v1/notifications/ws': {
        target: `ws://127.0.0.1:${getBackendPort()}`,
        ws: true,
      },
      // issue #477：持久终端 WebSocket（显式 ws:true，且必须排在 '/api' 之前）
      '/api/v1/terminal/ws': {
        target: `ws://127.0.0.1:${getBackendPort()}`,
        ws: true,
      },
      '/ws': {
        target: `ws://127.0.0.1:${getBackendPort()}`,
        ws: true,
        rewrite: (path) => path.replace(/^\/ws/, '/api/v1/chat/ws'),
      },
      '/api': `http://127.0.0.1:${getBackendPort()}`,
      '/static': `http://127.0.0.1:${getBackendPort()}`,
      // 版本号动态读取（ISS-2 数字对账）：关于页/聊天侧栏经 GET /health 读
      // 后端 APP_VERSION。根级路由不走 /api 前缀，不代理会落进 SPA 回退
      // 拿到 index.html。
      '/health': `http://127.0.0.1:${getBackendPort()}`,
    },
  },
  build: {
    outDir: 'dist',
    assetsDir: 'assets',
    sourcemap: false,
    // 批次 52：生成构建清单，供 scripts/bundle-report.mjs 计算首屏静态闭包与预算。
    manifest: true,
    // naive-ui 不再强制单 chunk：按组件使用情况由路由/入口自然切分，
    // 未用到的组件不进入首屏（等价按需 tree-shake）。
    chunkSizeWarningLimit: 800,
    minify: 'terser',
    terserOptions: {
      compress: {
        drop_console: true,
        drop_debugger: true
      }
    },
    rollupOptions: {
      output: {
        chunkFileNames: 'assets/js/[name]-[hash].js',
        entryFileNames: 'assets/js/[name]-[hash].js',
        assetFileNames: 'assets/[ext]/[name]-[hash].[ext]',
        manualChunks(id) {
            if (!id.includes('node_modules')) return
            // 批次 52：id 可能是 Windows 反斜杠路径，且 scoped 包必须取
            // scope/name 完整包名（@vue/runtime-dom），否则 @vue/* 会漏配、
            // 被并进其它 manual chunk（首屏误载工作流图库）。
            const normalized = id.replace(/\\/g, '/')
            const marker = 'node_modules/'
            const markerIndex = normalized.lastIndexOf(marker)
            if (markerIndex === -1) return
            const rest = normalized.slice(markerIndex + marker.length)
            const segments = rest.split('/')
            const scope = segments[0] ?? ''
            const pkg = scope.startsWith('@') ? `${scope}/${segments[1] ?? ''}` : scope
            if (pkg.startsWith('@vue-flow/')) {
                return 'vue-flow'
            }
            if (pkg === 'vue' || pkg === 'vue-router' || pkg === 'pinia' || pkg.startsWith('@vue/')) {
                return 'vue'
            }
            if (pkg.startsWith('@vueuse/')) {
                return 'vueuse'
            }
            if (pkg === 'echarts' || pkg === 'zrender') {
                return 'charts'
            }
            if (pkg === 'markdown-it' || pkg === 'markdown-it-katex' || pkg === 'dompurify') {
                return 'markdown'
            }
            if (pkg === 'highlight.js') {
                return 'highlight'
            }
            if (pkg === 'katex') {
                return 'katex'
            }
            if (pkg === 'dayjs') {
                return 'dayjs'
            }
            if (pkg === 'lodash' || pkg === 'lodash-es') {
                return 'lodash'
            }
            // 批次 52：vue-virtual-scroller 不再手工分组——在本 Rolldown 版本下，
            // 给它建 manual chunk 会把共享的 Vue runtime 一并并进该 chunk，导致
            // 工作流/聊天专用代码进入首屏闭包。交给默认 code splitting 后，
            // scroller 只在 Chat 路由 chunk 内按需加载。
            if (pkg === 'axios') {
                return 'axios'
            }
            if (pkg === 'qrcode') {
                return 'qrcode'
            }
            return undefined
        }
      }
    }
  }
})
