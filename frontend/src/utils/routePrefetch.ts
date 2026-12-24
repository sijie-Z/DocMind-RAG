import type { Router } from 'vue-router'

/**
 * 路由 chunk 预取（客户端导航提速）：
 *
 * 路由组件都是 () => import(...) 懒加载。Vite dev 下首次点击某路由才触发
 * 该路由 SFC 及依赖图的按需编译；生产下也要等 chunk 下载。把「加载」提前到
 * 悬停（pointerenter/focusin）与首屏后的空闲时段，点击时模块已在缓存里，
 * 导航不再出现等待/转圈。
 *
 * 幂等：成功加载过的路由不再重复触发；失败的路由从 pending 中移除，
 * 下次悬停/点击可重试。
 */
const prefetched = new Set<string>()
const pending = new Map<string, Promise<unknown>>()

function loaderFor(router: Router, routeName: string): (() => Promise<unknown>) | null {
  const record = router.getRoutes().find((r) => r.name === routeName)
  const loader = record?.components?.default
  if (typeof loader !== 'function') return null
  return loader as () => Promise<unknown>
}

/** 预取单个路由的懒加载组件；返回进行中的 Promise（无懒加载器时返回 null）。 */
export function prefetchRoute(router: Router, routeName: string): Promise<unknown> | null {
  if (prefetched.has(routeName)) return null
  const existing = pending.get(routeName)
  if (existing) return existing
  const loader = loaderFor(router, routeName)
  if (!loader) return null
  const task = Promise.resolve()
    .then(() => loader())
    .then(() => {
      prefetched.add(routeName)
      pending.delete(routeName)
    })
    .catch(() => {
      pending.delete(routeName)
    })
  pending.set(routeName, task)
  return task
}

/**
 * 首屏稳定后在空闲时间逐个预取路由 chunk（顺序执行，避免并发编译抢占主线程）。
 * 返回取消函数：布局卸载时调用，停止后续预取。
 */
export function prefetchRoutesInBackground(
  router: Router,
  routeNames: string[],
  options?: { startDelayMs?: number; gapMs?: number },
): () => void {
  const startDelayMs = options?.startDelayMs ?? 1000
  const gapMs = options?.gapMs ?? 180
  let cancelled = false
  let timer: ReturnType<typeof setTimeout> | null = null
  let index = 0

  const next = () => {
    if (cancelled) return
    const name = routeNames[index++]
    if (!name) return
    void prefetchRoute(router, name)
    timer = setTimeout(next, gapMs)
  }

  timer = setTimeout(() => {
    const w = window as Window & {
      requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number
    }
    if (typeof w.requestIdleCallback === 'function') {
      w.requestIdleCallback(() => next(), { timeout: 2500 })
    } else {
      next()
    }
  }, startDelayMs)

  return () => {
    cancelled = true
    if (timer) {
      clearTimeout(timer)
      timer = null
    }
  }
}
