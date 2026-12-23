import {
  consumeSSEStream,
  fetchWithAuthRefresh,
  resolveAuthToken,
} from '@/utils/streamClient'
import { quotaMessageKey } from '@/utils/quotaI18n'
import i18n from '@/locales'

const t = (key: string, params: Record<string, string | number> = {}): string =>
  (i18n.global.t as (k: string, p?: Record<string, string | number>) => string)(key, params)

/** 配额重置时间：ISO → 本地可读；坏值原样保留（不丢排障线索）。 */
const formatQuotaResetAt = (value: unknown): string => {
  if (typeof value !== 'string' || !value) return '-'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

/** 组织配额用尽文案（429 ORG_TOKEN_QUOTA_EXCEEDED / ORG_COST_QUOTA_EXCEEDED，四语 i18n）。 */
const quotaErrorMessage = (detail: Record<string, unknown>, code?: unknown): string =>
  t(quotaMessageKey(code, detail), {
    used: Number(detail.used ?? 0),
    quota: Number(detail.quota ?? 0),
    resetAt: formatQuotaResetAt(detail.reset_at),
  })
import type { SSEMessage } from '@/types/api'

interface RetryOptions {
  maxRetries?: number
  retryDelay?: number
}

// issue #289 G8：SSEEventType 类型别名此前漏了 run_report / execution_context /
// retry_hint（运行时白名单有、TS 类型没有），且 emit()/post() 两处运行时白名单
// 与类型别名三处各自维护、口径漂移。收敛为单一 const 数组 + 派生类型：
// 类型层与两处运行时校验同源，新增事件只改一处。
const SSE_EVENT_TYPES = [
  'chunk',
  'message',
  'error',
  // ISS-3：后端 warning 事件（#301 批 D 落库失败可见 / Agent 侧降级提示，载荷
  // type+content，agent.py 出口经 chat.py 转发）此前不在白名单被静默丢弃 →
  // 聊天页无任何提示。此处放行后 emit()/post() 两处同源校验随之生效。
  'warning',
  'retry',
  'thinking',
  'tool_call',
  'tool_result',
  'tool_error',
  'plan_start',
  'plan_step',
  'plan_complete',
  'reflection',
  'done',
  'run_report',
  'execution_context',
  'retry_hint',
  'debug',
] as const

type SSEEventType = (typeof SSE_EVENT_TYPES)[number]

type SSEEventHandler = (_data: SSEMessage) => void
type SSEStatusHandler = (_status: 'connecting' | 'connected' | 'disconnected' | 'error') => void

class SSEService {
  private eventSource: EventSource | null = null
  private messageHandlers: Map<string, SSEEventHandler> = new Map()
  // issue #480：未知事件透传回调（default 分支），不依赖白名单。
  private eventHandlers: SSEEventHandler[] = []
  private statusHandlers: SSEStatusHandler[] = []
  private connectionStatus: 'connecting' | 'connected' | 'disconnected' | 'error' = 'disconnected'
  private currentAbortController: AbortController | null = null
  private retryOptions: RetryOptions = { maxRetries: 3, retryDelay: 1000 }
  private currentRetryCount = 0
  private maxRetries = 3
  private retryDelay = 1000
  // issue #480 §5.2：最近收到的 SSE id（`{stream_id}:{seq}`），供断线续传。
  private lastEventId: string | null = null

  setRetryOptions(options: RetryOptions) {
    this.retryOptions = { ...this.retryOptions, ...options }
    this.maxRetries = this.retryOptions.maxRetries ?? 3
    this.retryDelay = this.retryOptions.retryDelay ?? 1000
  }

  isConnected(): boolean {
    return this.connectionStatus === 'connected'
  }

  getConnectionStatus(): string {
    return this.connectionStatus
  }

  on(event: SSEEventType | 'connect' | 'disconnect', handler: SSEEventHandler | SSEStatusHandler) {
    if (event === 'connect' || event === 'disconnect') {
      this.statusHandlers.push(handler as SSEStatusHandler)
    } else {
      this.messageHandlers.set(event, handler as SSEEventHandler)
    }
  }

  /**
   * issue #480：订阅**所有**事件（包括不在白名单里的未知类型）。
   * 返回取消订阅函数。已知类型仍按类型分发，未知类型只走这里。
   */
  onEvent(handler: SSEEventHandler): () => void {
    this.eventHandlers.push(handler)
    return () => {
      const idx = this.eventHandlers.indexOf(handler)
      if (idx > -1) this.eventHandlers.splice(idx, 1)
    }
  }

  /** 最近收到的 SSE id（可用于下次 `post` 的 `lastEventId` 续传）。 */
  getLastEventId(): string | null {
    return this.lastEventId
  }

  off(event: SSEEventType | 'connect' | 'disconnect', handler?: SSEEventHandler | SSEStatusHandler) {
    if (event === 'connect' || event === 'disconnect') {
      if (handler) {
        const idx = this.statusHandlers.indexOf(handler as SSEStatusHandler)
        if (idx > -1) this.statusHandlers.splice(idx, 1)
      } else {
        this.statusHandlers = []
      }
    } else {
      if (handler) {
        this.messageHandlers.delete(event)
      } else {
        this.messageHandlers.delete(event)
      }
    }
  }

  private emit(event: string, data?: unknown) {
    if ((SSE_EVENT_TYPES as readonly string[]).includes(event)) {
      const handler = this.messageHandlers.get(event)
      if (handler) handler(data as SSEMessage)
    } else if (event === 'connect' || event === 'disconnect') {
      this.statusHandlers.forEach(h => h(data as 'connecting' | 'connected' | 'disconnected' | 'error'))
    }
  }

  private setStatus(status: 'connecting' | 'connected' | 'disconnected' | 'error') {
    this.connectionStatus = status
    if (status === 'connected') {
      this.emit('connect')
    } else if (status === 'disconnected' || status === 'error') {
      this.emit('disconnect')
    }
  }

  async post(
    endpoint: string,
    data: Record<string, unknown>,
    options: { lastEventId?: string | null } = {},
  ): Promise<boolean> {
    this.currentAbortController?.abort()
    this.currentAbortController = new AbortController()
    const signal = this.currentAbortController.signal
    // issue #480：显式续传点（断线重连）才带 Last-Event-ID；普通新消息重置。
    let attemptResumeId = options.lastEventId ?? null
    this.lastEventId = attemptResumeId
    const isActive = () => !signal.aborted && this.currentAbortController?.signal === signal

    const attemptRequest = async (attempt: number): Promise<boolean> => {
      if (!isActive()) return false
      this.setStatus('connecting')
      this.currentRetryCount = attempt

      try {
        const token = resolveAuthToken()
        if (!token) {
          if (!isActive()) return false
          // No token found
          this.setStatus('error')
          return false
        }

        const response = await fetchWithAuthRefresh(`/api/v1/chat/${endpoint}`, {
          method: 'POST',
          headers: {
            'Accept': 'text/event-stream',
            'Content-Type': 'application/json',
            ...(attemptResumeId ? { 'Last-Event-ID': attemptResumeId } : {}),
            'Authorization': `Bearer ${token}`,
          },
          body: JSON.stringify(data),
          signal,
        })

        if (!isActive()) return false

        if (!response.ok) {
          const retryAfter = response.headers.get('Retry-After')
          // 批次十四：组织配额用尽虽然是 429，但**不是可退避重试**的限流
          // ——重试只会继续得到 429。先读错误体，命中配额码立即终态。
          let errorBody: Record<string, unknown> | null = null
          if (response.status === 429 && typeof response.json === 'function') {
            try {
              errorBody = (await response.json()) as Record<string, unknown>
            } catch {
              errorBody = null
            }
          }
          if (!isActive()) return false
          if (
            response.status === 429 &&
            (errorBody?.error_code === 'ORG_TOKEN_QUOTA_EXCEEDED' ||
              errorBody?.error_code === 'ORG_COST_QUOTA_EXCEEDED')
          ) {
            const rawDetail = errorBody.detail
            const detail =
              rawDetail && typeof rawDetail === 'object'
                ? (rawDetail as Record<string, unknown>)
                : {}
            this.setStatus('error')
            this.emit('error', {
              type: 'error',
              code: errorBody.error_code,
              content: quotaErrorMessage(detail, errorBody.error_code),
              detail,
            } as SSEMessage)
            return false
          }

          const shouldRetry = response.status === 429 || response.status === 503

          if (shouldRetry && attempt < this.maxRetries) {
            const waitTime = retryAfter ? parseInt(retryAfter) * 1000 : this.retryDelay * Math.pow(2, attempt - 1)
            this.emit('retry', { attempt, maxRetries: this.maxRetries, waitTime })
            await new Promise(resolve => setTimeout(resolve, waitTime))
            if (!isActive()) return false
            return attemptRequest(attempt + 1)
          }

          const rateLimitInfo = {
            status: response.status,
            retryAfter: retryAfter ? parseInt(retryAfter) : null,
            message: response.status === 429
              ? t('errors.rateLimited')
              : t('errors.httpStatus', { status: response.status })
          }
          // SSE HTTP error
          this.setStatus('error')
          this.emit('error', {
            type: 'error',
            content: rateLimitInfo.message,
            rateLimit: rateLimitInfo
          } as SSEMessage)
          return false
        }

        if (!response.body) {
          this.setStatus('error')
          return false
        }

        this.setStatus('connected')

        await consumeSSEStream<SSEMessage>(
          response,
          (frame) => {
            if (!isActive()) return
            const parsed = frame.data
            if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
              return
            }
            if (frame.id) {
              this.lastEventId = frame.id
            }
            // event: line (SSE protocol) is authoritative over data.type
            const resolvedType = (frame.event || parsed.type || 'chunk') as SSEMessage['type']
            const msg = { ...parsed, type: resolvedType } as SSEMessage
            // issue #289 G8：与 emit()/类型别名同源（SSE_EVENT_TYPES），
            // message/error 与其余类型统一按类型查 handler。
            if ((SSE_EVENT_TYPES as readonly string[]).includes(msg.type)) {
              const handler = this.messageHandlers.get(msg.type)
              if (handler) handler(msg)
            } else {
              // issue #480：未知事件不再静默丢弃——透传给 onEvent 订阅者。
              for (const handler of this.eventHandlers) handler(msg)
            }
          },
          {
            defaultEvent: '',
            skipDoneSentinel: true,
            signal,
            onId: (id) => {
              if (isActive()) this.lastEventId = id
            },
          },
        )

        if (!isActive()) return false
        this.setStatus('disconnected')
        return true
      } catch {
        if (!isActive()) return false
        // SSE Connection error（issue #480）：已建立过流时用最近事件 id 自动重连，
        // 服务端对 Last-Event-ID 请求只回放缓冲、不重跑 pipeline，因此不会重复。
        if (this.lastEventId && attempt < this.maxRetries) {
          attemptResumeId = this.lastEventId
          this.emit('retry', {
            attempt,
            maxRetries: this.maxRetries,
            waitTime: this.retryDelay * Math.pow(2, attempt - 1),
          })
          await new Promise(resolve => setTimeout(resolve, this.retryDelay * Math.pow(2, attempt - 1)))
          if (!isActive()) return false
          return attemptRequest(attempt + 1)
        }
        this.setStatus('error')
        return false
      }
    }

    return attemptRequest(1)
  }

  abort() {
    this.currentAbortController?.abort()
    this.currentAbortController = null
  }

  disconnect() {
    if (this.eventSource) {
      this.eventSource.close()
      this.eventSource = null
    }
    if (this.currentAbortController) {
      this.currentAbortController.abort()
      this.currentAbortController = null
    }
    this.setStatus('disconnected')
  }
}

export const sseService = new SSEService()
