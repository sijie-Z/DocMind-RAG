/// <reference types="vite/client" />
import axios, { type AxiosInstance, type AxiosResponse, type AxiosError, type InternalAxiosRequestConfig, type AxiosRequestHeaders } from 'axios'
import type { Router } from 'vue-router'
import { useUserStore } from '@/stores/user'
import { useAppStore } from '@/stores/app'
import { createDiscreteApi } from 'naive-ui'
import { getToken, getRefreshToken, setToken, setRefreshToken } from '@/utils/auth'
import i18n from '@/locales'

const t = (key: string, params: Record<string, string | number> = {}): string =>
  (i18n.global.t as (k: string, p?: Record<string, string | number>) => string)(key, params)

/** 配额重置时间：ISO 字符串 → 本地可读时间；坏值原样显示（不吞排障线索）。 */
const formatQuotaResetAt = (value: unknown): string => {
  if (typeof value !== 'string' || !value) return '-'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

declare module 'axios' {
  interface AxiosRequestConfig {
    /**
     * 每请求重试预算覆盖（默认 MAX_RETRIES=3 → 最多 4 次尝试）。
     * 首屏聚合请求（仪表盘）传 1：单接口慢/抖动时最多 2 次尝试即报错，
     * 由所在区块错误态兜底，不把整屏拖进分钟级等待。
     */
    __maxRetries?: number
  }
}

// 创建独立的 UI API，用于在非组件环境下显示消息
const { message } = createDiscreteApi(['message'])

interface ApiMetricPayload {
  kind: 'success' | 'error'
  category?: string
  method: string
  url: string
  status?: number
  requestId?: string
  durationMs?: number
}

interface ExtendedAxiosConfig extends InternalAxiosRequestConfig {
  ['X-Request-ID']?: string
  ['__request_start_time']?: number
  _retry?: boolean
  /** 401 时跳过刷新/自动登出链（登出接口专用，避免互相递归） */
  _skipAuthRefresh?: boolean
}

// 全局 toast 去重：同一内容 1.5s 内不重复弹出
const _activeToasts = new Map<string, { timer: ReturnType<typeof setTimeout> }>()
const DEDUP_MS = 1500
// 去重表上限：极端情况下大量唯一错误也不会无限增长，超出时淘汰最早条目
const MAX_ACTIVE_TOASTS = 100

function dedupMessage(type: 'success' | 'error' | 'warning' | 'info', content: string, duration = 5000) {
  const key = `${type}:${content}`
  if (_activeToasts.has(key)) return
  if (_activeToasts.size >= MAX_ACTIVE_TOASTS) {
    // Map 迭代顺序即插入顺序，keys().next().value 为最早条目
    const oldestKey = _activeToasts.keys().next().value
    if (oldestKey !== undefined) {
      const oldestEntry = _activeToasts.get(oldestKey)
      if (oldestEntry) clearTimeout(oldestEntry.timer)
      _activeToasts.delete(oldestKey)
    }
  }
  const msgInst = message[type](content, { duration })
  _activeToasts.set(key, { timer: setTimeout(() => _activeToasts.delete(key), DEDUP_MS) })
  return msgInst
}

let router: Router | null = null
let activeRequestCount = 0

const REQUEST_ID_HEADER = 'X-Request-ID'
const SILENT_ERROR_HEADER = 'X-Silent-Error'
const REQUEST_START_TIME_KEY = '__request_start_time'

function emitApiMetricEvent(payload: ApiMetricPayload) {
  try {
    window.dispatchEvent(new CustomEvent('app:api-metric', { detail: payload }))
  } catch {
    // 非浏览器或事件系统不可用时静默
  }
}

function showLoading() {
  if (activeRequestCount === 0) {
    const appStore = useAppStore()
    appStore.setLoading(true)
  }
  activeRequestCount++
}

function hideLoading() {
  if (activeRequestCount <= 0) return
  activeRequestCount--
  if (activeRequestCount === 0) {
    const appStore = useAppStore()
    appStore.setLoading(false)
  }
}

function generateRequestId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return `req_${Date.now()}_${Math.random().toString(16).slice(2, 10)}`
}

function readHeaderValue(headers: AxiosRequestHeaders | Record<string, string>, key: string): string | undefined {
  if (!headers) return undefined
  if (typeof (headers as AxiosRequestHeaders).get === 'function') {
    const v = (headers as AxiosRequestHeaders).get(key) ?? (headers as AxiosRequestHeaders).get(key.toLowerCase())
    return v == null ? undefined : String(v)
  }
  const lower = key.toLowerCase()
  const direct = (headers as Record<string, string>)[key] ?? (headers as Record<string, string>)[lower]
  if (direct == null) return undefined
  return String(direct)
}

function setHeaderValue(headers: AxiosRequestHeaders | Record<string, string>, key: string, value: string) {
  if (typeof (headers as AxiosRequestHeaders)?.set === 'function') {
    (headers as AxiosRequestHeaders).set(key, value)
    return
  }
  (headers as Record<string, string>)[key] = value
}

function shouldSilentError(headers: AxiosRequestHeaders | Record<string, string>): boolean {
  const value = readHeaderValue(headers, SILENT_ERROR_HEADER)
  if (value == null) return false
  const normalized = value.trim().toLowerCase()
  return normalized !== '' && normalized !== '0' && normalized !== 'false' && normalized !== 'no'
}

function getErrorRequestId(error: AxiosError): string | undefined {
  const respHeaders = error?.response?.headers as AxiosRequestHeaders | undefined
  const reqHeaders = error?.config?.headers as AxiosRequestHeaders | undefined
  const data = error?.response?.data as Record<string, unknown> | undefined
  return (
    (respHeaders ? readHeaderValue(respHeaders, REQUEST_ID_HEADER) : undefined) ||
    (data?.request_id ? String(data.request_id) : undefined) ||
    (reqHeaders ? readHeaderValue(reqHeaders, REQUEST_ID_HEADER) : undefined)
  )
}

export function setRouter(routerInstance: Router) {
  router = routerInstance
}

/** 登出时清除 axios 实例默认的 Authorization 头（防旧 token 残留随请求发出） */
export function clearDefaultAuth() {
  delete request.defaults.headers.common['Authorization']
}

// 创建axios实例
const request: AxiosInstance = axios.create({
  // 统一基础路径为 /api/v1，避免后续手动拼接
  baseURL: import.meta.env.VITE_API_BASE_URL || '/api/v1',
  timeout: 30000,
  headers: {
    'Content-Type': 'application/json'
  }
})

// 请求拦截器
request.interceptors.request.use(
  (config) => {
    const headers: AxiosRequestHeaders = config.headers ?? {} as AxiosRequestHeaders
    config.headers = headers
    ;(config as ExtendedAxiosConfig)[REQUEST_START_TIME_KEY] = Date.now()
    const isAuthRequest = /\/auth\/(login|register|refresh)/.test(config.url ?? '')
    if (!isAuthRequest) showLoading()
    const rawToken = localStorage.getItem('docmind_token') || getToken()
    if (rawToken) {
      // setToken 出口已统一清洗，此处保留剥引号逻辑以兼容历史脏数据
      const cleanToken = rawToken.trim().replace(/^["'](.*)["']$/, '$1')
      setHeaderValue(headers, 'Authorization', `Bearer ${cleanToken}`)
    }
    const requestId = readHeaderValue(headers, REQUEST_ID_HEADER) || generateRequestId()
    setHeaderValue(headers, REQUEST_ID_HEADER, requestId)
    // The instance default is application/json. For FormData the browser must
    // own the Content-Type so it can append the multipart boundary; forcing
    // JSON here made workspace/document multipart uploads arrive without a
    // `file` part (backend -> 422 "Field required").
    if (typeof FormData !== 'undefined' && config.data instanceof FormData) {
      const headersWithDelete = headers as AxiosRequestHeaders & {
        delete?: (name: string) => void
      }
      if (typeof headersWithDelete.delete === 'function') {
        headersWithDelete.delete('Content-Type')
      } else {
        delete (headers as Record<string, unknown>)['Content-Type']
        delete (headers as Record<string, unknown>)['content-type']
      }
    }
    return config
  },
  (error) => {
    hideLoading()
    return Promise.reject(error)
  }
)

let isRefreshing = false
type PendingRequest = {
  resolve: (_value: Promise<AxiosResponse>) => void
  reject: (_reason?: unknown) => void
  originalRequest: InternalAxiosRequestConfig
}
let requestsQueue: PendingRequest[] = []

function processQueueWithToken(newAccessToken: string) {
  const queue = [...requestsQueue]
  requestsQueue = []
  queue.forEach(({ resolve, reject, originalRequest }) => {
    try {
      if (!originalRequest.headers) originalRequest.headers = {} as AxiosRequestHeaders
      setHeaderValue(originalRequest.headers, 'Authorization', `Bearer ${newAccessToken}`)
      resolve(request(originalRequest))
    } catch (err) {
      reject(err)
    }
  })
}

function rejectQueue(error: unknown) {
  const queue = [...requestsQueue]
  requestsQueue = []
  queue.forEach(({ reject }) => reject(error))
}

async function doRefreshAccessToken(): Promise<string> {
  const refreshToken = getRefreshToken()
  if (!refreshToken) {
    throw new Error('refresh_token_missing')
  }
  const refreshResp = await axios.post(
    `${request.defaults.baseURL}/auth/refresh`,
    { refresh_token: refreshToken },
    {
      headers: {
        [SILENT_ERROR_HEADER]: '1',
        [REQUEST_ID_HEADER]: generateRequestId()
      },
      timeout: 10000
    }
  )
  const refreshData = refreshResp.data as Record<string, unknown>
  const payload = (refreshData?.data as Record<string, unknown>) ?? refreshData
  const accessToken = payload?.access_token as string | undefined
  if (!accessToken) {
    throw new Error('refresh_access_token_missing')
  }
  setToken(accessToken, (payload?.expires_in as number) ?? 86400)
  if (payload?.refresh_token) {
    setRefreshToken(payload.refresh_token as string)
  }
  return accessToken
}

// 共享的单飞续期：路由守卫与 401 拦截器复用同一个进行中的刷新，
// 并发触发（含刷新期间到达的多个守卫/请求）只发一次 /auth/refresh。
let refreshPromise: Promise<string> | null = null

/**
 * 静默续期入口（供路由守卫等非请求链路复用）。
 * 并发调用共享同一个 Promise；失败时向所有等待方抛出同一错误，结束后复位以便下次重试。
 */
export function silentRefreshAccessToken(): Promise<string> {
  if (!refreshPromise) {
    refreshPromise = doRefreshAccessToken().finally(() => {
      refreshPromise = null
    })
  }
  return refreshPromise
}

// 响应拦截器
request.interceptors.response.use(
  (response: AxiosResponse) => {
    const isAuthRequest = /\/auth\/(login|register|refresh)/.test(response.config?.url ?? '')
    if (!isAuthRequest) hideLoading()
    const startedAt = (response.config as ExtendedAxiosConfig)?.[REQUEST_START_TIME_KEY]
    if (typeof startedAt === 'number') {
      emitApiMetricEvent({
        kind: 'success',
        method: response.config?.method ?? 'get',
        url: response.config?.url ?? '',
        status: response.status,
        durationMs: Date.now() - startedAt
      })
    }
    return response
  },
  async (error) => {
    const isAuthRequest = error.config?.url && /\/auth\/(login|register|refresh)/.test(error.config.url)
    if (!isAuthRequest) hideLoading()
    const silentError = shouldSilentError(error.config?.headers)
    const requestId = getErrorRequestId(error)

    if (!silentError) {
      console.warn('[request] HTTP error', {
        status: error.response?.status,
        url: error.config?.url,
        method: error.config?.method,
        responseData: error.response?.data,
      })
    }
    if (error.response) {
      const { status, data } = error.response
      const originalRequest = error.config as ExtendedAxiosConfig | undefined
      if (!originalRequest) return Promise.reject(error)
      const startedAt = originalRequest[REQUEST_START_TIME_KEY]
      
      let errorMsg = t('errors.requestFailed')
      let backendProvidedMessage = false
      if (data && (data.detail !== undefined || data.message !== undefined)) {
        backendProvidedMessage = true
        const raw = data.detail ?? data.message
        if (Array.isArray(raw)) {
          errorMsg = raw.map((e: unknown) => (e && typeof e === 'object' && 'msg' in e) ? String((e as Record<string, unknown>).msg) : String(e)).join('; ')
        } else {
          errorMsg = String(raw)
        }
      }

      // 403 分支会先弹一条更可操作的附加提示；此时通用文案不再重复弹
      // （同一次失败只保留一条全局 toast —— E14/D1 双弹收敛）。
      let suppressGenericToast = false

      switch (status) {
        case 401: {
          const isLoginRequest = originalRequest?.url?.includes?.('auth/login')
          const isRefreshRequest = originalRequest?.url?.includes?.('auth/refresh')

          // 登出等显式标记的请求：401 不得进入刷新/自动登出链，
          // 否则「登出 → 401 → 刷新失败 → 自动登出 → 登出」无限递归。
          if (originalRequest?._skipAuthRefresh) {
            break
          }

          if (!isLoginRequest && !isRefreshRequest && !originalRequest?._retry) {
            if (!isRefreshing) {
              isRefreshing = true
              originalRequest._retry = true
              try {
                // 与路由守卫共用同一续期（单飞）：守卫与 401 同时触发也只发一次刷新
                const newToken = await silentRefreshAccessToken()
                request.defaults.headers.common['Authorization'] = `Bearer ${newToken}`
                const userStore = useUserStore()
                userStore.token = newToken
                if (!originalRequest.headers) originalRequest.headers = {} as AxiosRequestHeaders
                setHeaderValue(originalRequest.headers, 'Authorization', `Bearer ${newToken}`)
                processQueueWithToken(newToken)
                return request(originalRequest)
              } catch (refreshErr) {
                rejectQueue(refreshErr)
                // 标记「会话已被本拦截器判定过期」：续期失败错误可能没有
                // response.status（如 refresh_token 缺失/续期网络异常），
                // store 与路由守卫据此仍走清号逻辑，不误判为服务端 5xx。
                if (refreshErr && typeof refreshErr === 'object') {
                  ;(refreshErr as { authSessionExpired?: boolean }).authSessionExpired = true
                }
                const userStore = useUserStore()
                // 跳转由本拦截器统一执行；store 只清态与吊销，避免异步跳转竞态
                userStore.logout({ navigate: false })
                if (router) router.push({ name: 'Login' })
                return Promise.reject(refreshErr)
              } finally {
                isRefreshing = false
              }
            } else {
              // 正在刷新时，将后续请求挂起并加入队列
              return new Promise((resolve, reject) => {
                requestsQueue.push({ resolve, reject, originalRequest })
              })
            }
          }
          
          if (!isLoginRequest && !backendProvidedMessage) {
            errorMsg = t('errors.sessionExpired')
            try {
              const userStore = useUserStore()
              userStore.logout({ navigate: false })
              if (router) router.push({ name: 'Login' })
            } catch (_) { /* store/router 可能未就绪 */ }
          } else if (isLoginRequest && !backendProvidedMessage) {
            errorMsg = t('errors.authFailed')
          }
          break
        }
        case 403:
          errorMsg = t('errors.forbidden')
          // E14/D1：X-Silent-Error 的约定是「错误由调用方自行呈现」——
          // 该分支的附加提示同样必须闭嘴，否则页面级单条提示仍会双弹。
          if (!silentError) {
            try {
              const userStore = useUserStore()
              if (userStore.isLoggedIn) {
                // 收敛为一条提示，但保留 Request ID（排障线索不因去重丢失）；
                // ID 后缀用 ASCII 以免新增一行硬编码中文（CJK 棘轮只缩不涨）
                const permissionBase = t('errors.insufficientPermission')
                dedupMessage('error', requestId ? `${permissionBase} [Request ID: ${requestId}]` : permissionBase, 5000)
                suppressGenericToast = true
              }
            } catch (_) { /* store 未就绪 */ }
          }
          break
        case 429: {
          // 批次十四/六十一：组织配额用尽（token 或成本）= 本周期不再放行，
          // 必须有别于「稍后重试」的普通限流文案（并按后端 detail 给出真实
          // 用量 / 重置时间）。
          const quotaCode = data?.error_code
          if (
            quotaCode === 'ORG_TOKEN_QUOTA_EXCEEDED' ||
            quotaCode === 'ORG_COST_QUOTA_EXCEEDED'
          ) {
            const rawDetail = data?.detail
            const detail = rawDetail && typeof rawDetail === 'object' ? rawDetail : {}
            errorMsg = t(
              quotaCode === 'ORG_COST_QUOTA_EXCEEDED'
                ? 'errors.orgCostQuotaExceeded'
                : 'errors.orgTokenQuotaExceeded',
              {
                used: Number(detail.used ?? 0),
                quota: Number(detail.quota ?? 0),
                resetAt: formatQuotaResetAt(detail.reset_at),
              },
            )
          } else {
            errorMsg = t('errors.rateLimited')
          }
          break
        }
        case 500:
          // 安全加固：5xx 不向用户展示内部异常细节（可能含堆栈/内部路径），详情仅进日志
          errorMsg = t('errors.serverError')
          break
      }
      
      if (requestId) {
        errorMsg = t('errors.withRequestId', { message: errorMsg, requestId })
      }

      // 登录/注册/刷新由页面自行呈现错误：全局拦截器再弹一次会变成双 toast，
      // 且会把内部 Request ID 暴露给用户（登录页只应看到一条可读提示）。
      if (!silentError && !isAuthRequest && !suppressGenericToast) {
        dedupMessage('error', errorMsg, 5000)
      }
      emitApiMetricEvent({
        kind: 'error',
        category: 'http',
        method: originalRequest?.method ?? 'get',
        url: originalRequest?.url ?? '',
        status,
        requestId,
        durationMs: typeof startedAt === 'number' ? Date.now() - startedAt : undefined
      })
    } else {
      // 与响应分支同口径：auth 请求的网络错误也由页面自行呈现（登录页会兜底
      // “网络连接失败”类可读提示），拦截器再弹一次即双 toast。
      if (!silentError && !isAuthRequest) {
        dedupMessage('error', t('errors.networkFailed'), 5000)
      }
      emitApiMetricEvent({
        kind: 'error',
        category: 'network',
        method: error.config?.method ?? 'get',
        url: error.config?.url ?? '',
        requestId
      })
    }
    
    return Promise.reject(error)
  }
)

// ---------------------------------------------------------------------------
// Retry interceptor for transient failures (network errors, 5xx)
// ---------------------------------------------------------------------------
const MAX_RETRIES = 3
const RETRY_BASE_DELAY_MS = 1000
const RETRYABLE_STATUS = new Set([502, 503, 504])

/**
 * 首屏聚合请求配置：重试预算降为 1 次（默认 3 次）。
 * 用于仪表盘等一屏多请求场景 —— 单接口失败最多 2 次尝试即落到区块错误态，
 * 避免「30s 超时 × 4 次尝试」把首屏拖到分钟级。
 */
export const FIRST_SCREEN_REQUEST_CONFIG = { __maxRetries: 1 } as const

request.interceptors.response.use(
  (response) => response,
  async (error: AxiosError) => {
    const config = error.config as ExtendedAxiosConfig | undefined
    if (!config) return Promise.reject(error)

    // Don't retry if already retried by token-refresh logic
    if (config._retry) return Promise.reject(error)

    // Only retry idempotent methods by default
    const method = (config.method ?? 'get').toLowerCase()
    const isIdempotent = method === 'get' || method === 'head'
    if (!isIdempotent) return Promise.reject(error)

    // Check if the error is retryable
    const isNetworkError = !error.response
    const isRetryableStatus = error.response ? RETRYABLE_STATUS.has(error.response.status) : false
    if (!isNetworkError && !isRetryableStatus) return Promise.reject(error)

    // Track retry count（每请求可通过 __maxRetries 覆盖预算，首屏请求传 1）
    const retryCount = (config as ExtendedAxiosConfig & { __retryCount?: number }).__retryCount ?? 0
    const configuredMaxRetries = config.__maxRetries
    const maxRetries =
      typeof configuredMaxRetries === 'number' && Number.isInteger(configuredMaxRetries) && configuredMaxRetries >= 0
        ? configuredMaxRetries
        : MAX_RETRIES
    if (retryCount >= maxRetries) return Promise.reject(error)

    // Exponential backoff with jitter
    const delay = RETRY_BASE_DELAY_MS * Math.pow(2, retryCount) + Math.random() * 500
    await new Promise((resolve) => setTimeout(resolve, delay))

    ;(config as ExtendedAxiosConfig & { __retryCount: number }).__retryCount = retryCount + 1
    return request(config)
  }
)

export default request
