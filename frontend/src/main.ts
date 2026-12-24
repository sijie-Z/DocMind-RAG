import { createApp } from 'vue'
import { createPinia } from 'pinia'
import 'virtual:uno.css'

import App from './App.vue'
import router from './router'
import { setRouter } from './utils/request'
import i18n, { prepareCurrentLocale } from './locales'
import './styles/index.css'

// 将 router 实例注册到 axios 拦截器，以便 401 时正确跳转登录页
setRouter(router)

// 开发模式清理历史 PWA Service Worker：本地若有旧生产构建注册过 127.0.0.1:5180 的
// SW，它会在 dev 模式继续返回缓存的旧 index/JS，导致页面/按钮看起来“改了没生效”。
// 发现旧注册即注销并清空缓存，只自动 reload 一次（sessionStorage 防循环）。
if (import.meta.env.DEV && typeof navigator !== 'undefined' && 'serviceWorker' in navigator) {
  void navigator.serviceWorker
    .getRegistrations()
    .then(async (registrations) => {
      if (!registrations.length) return
      await Promise.all(registrations.map((r) => r.unregister().catch(() => false)))
      if (typeof caches !== 'undefined') {
        const keys = await caches.keys().catch(() => [] as string[])
        await Promise.all(keys.map((k) => caches.delete(k).catch(() => false)))
      }
      const reloadKey = '__docmind_dev_sw_cleanup__'
      if (!sessionStorage.getItem(reloadKey)) {
        sessionStorage.setItem(reloadKey, '1')
        location.reload()
      }
    })
    .catch(() => {
      /* SW API 不可用时忽略，不影响正常 dev 运行 */
    })
}

const pinia = createPinia()

async function bootstrap() {
  // 首屏瘦身（E5）：非默认语言包为动态 chunk——先就绪「当前语言」再挂载，
  // 保证首帧即为用户语言（默认 zh 已内置，此处零等待）。
  await prepareCurrentLocale()

  const app = createApp(App)
  app.use(pinia)
  app.use(router)
  app.use(i18n)
  app.mount('#app')
}

void bootstrap()
