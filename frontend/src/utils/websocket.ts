import type { ClaimGroundingSummary } from '@/types/chat'

interface WebSocketSource {
  fileId?: number
  filename?: string
  relevanceScore?: number
  snippet?: string
}

interface WebSocketMessage {
  // issue #289 G5：union 此前含 'notification'，但 chat WS（chat.py drain）
  // 只发 chunk/message/error，通知走独立的 notificationSocket——幽灵联合成员。
  // R2（#289 评审残余）：union 此前还漏了运行时实发的 'chunk'（dispatch 走
  // string key、不受类型面约束）；本次补全，与 drain 实况对齐。
  // B41：移除 title —— chat.py:520-545 三类载荷（chunk/message/error）均无该键，
  // 旧声明与旧读点（useChatConnection）同为幽灵字段。
  type: 'chunk' | 'message' | 'error' | 'warning' | 'connect' | 'disconnect'
  content?: string
  // 与 SSE 同口径：后端 error 帧可带机器码（如 USER_LLM_REQUEST_FAILED），
  // 前端据此本地化，不把中文诊断当成用户语言的提示。
  code?: string
  /** 批次五十九：流中断时服务端已产出的正文字符数（error 帧诊断字段）。 */
  partial_chars?: number
  /** 批次五十九：检索/重排部分降级（warning 帧结构化字段，与 SSE 同形）。 */
  degradation?: RetrievalDegradation
  /** 批次五十九：strict 引用校验结果（ok / missing / invalid）。 */
  citationValidation?: string
  /** 批次五十九：strict 无有效引用时明确标记的尽力回答。 */
  bestEffort?: boolean
  /** 后端结构化错误明细（如配额 429 的 used/quota/reset_at）。 */
  detail?: Record<string, unknown>
  conversationId?: number | string
  messageId?: string
  sources?: WebSocketSource[]
  claimGrounding?: ClaimGroundingSummary
  fileIds?: string[]
  knowledgeBaseId?: string | null
  payload?: Record<string, unknown>
  is_cached?: boolean
}

import { getToken } from '@/utils/auth'
import i18n from '@/locales'
import type { RetrievalDegradation } from '@/types/api'

class WebSocketService {
  private ws: WebSocket | null = null
  private url: string
  private reconnectAttempts = 0
  private maxReconnectAttempts = 5
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null
  private messageHandlers: Map<string, (_data: WebSocketMessage) => void> = new Map()
  private connectionStatus: 'connecting' | 'connected' | 'disconnected' | 'error' = 'disconnected'
  private currentUserId: number = 0
  private manualDisconnect = false
  private connectionSeq = 0

  private getWsBaseUrl(): string {
    // 开发/生产同口径：跟随当前页面的 host（协议 + 主机 + 端口）。
    // 开发态 Vite 的 '/ws' 代理（ws: true）负责转发到后端；旧实现把端口写死为
    // 5173，切到 5174/5177 等开发端口（或多 worktree 并行）时 WS 永远连不上。
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    return `${protocol}//${window.location.host}`
  }

  private getWsPath(): string {
    // In dev, use /ws which Vite rewrites to /api/v1/chat/ws
    // In prod, use the full path
    return import.meta.env.DEV ? '/ws' : '/api/v1/chat/ws'
  }

  constructor() {
    this.url = `${this.getWsBaseUrl()}${this.getWsPath()}`
  }

  connect(userId: number, conversationId?: number | string) {
    // 0. 安全检查
    if (!userId || userId === 0 || String(userId) === '0') {
      // Connect aborted: Invalid userId
      return
    }

    // ISS-3：原「手动断开守卫」在函数顶部会误伤聊天页重新挂载时的显式
    // connect()——复位行（下方 manualDisconnect = false）位于守卫之后、永不
    // 可达 → 同一 SPA 会话内 WS 永久连不上。守卫改驻重连定时器回调内
    // （见 attemptReconnect），只拦「遗留定时器悄悄重连」这条自动路径。
    if (this.ws && (this.connectionStatus === 'connected' || this.connectionStatus === 'connecting')) {
      return
    }

    this.currentUserId = userId
    this.connectionStatus = 'connecting'
    
    // 🛑 核心修复：1. 统一获取 Token 并清洗引号
    const rawToken = localStorage.getItem('docmind_token') || localStorage.getItem('paicongming_token') || getToken()
    
    if (!rawToken) {
        // Connection failed: No token found in any storage
        this.connectionStatus = 'error'
        this.emit('error', { type: 'error', content: (i18n.global.t as (k: string) => string)('errors.wsNoCredentials') })
        return
    }

    const cleanToken = rawToken.replace(/"/g, '')

    // 安全加固：token 仅走 subprotocol（不落 URL/代理日志/浏览器历史）。
    // conversation_id 非敏感，保留在查询串中。
    const wsUrl = `${this.getWsBaseUrl()}${this.getWsPath()}${conversationId ? `?conversation_id=${conversationId}` : ''}`

    try {
      this.manualDisconnect = false
      const owner = ++this.connectionSeq
      const socket = new WebSocket(wsUrl, [`auth.${cleanToken}`])
      this.ws = socket
      this.setupEventListeners(socket, owner)
    } catch {
      // Exception during connection setup
      this.handleConnectionError()
    }
  }

  private setupEventListeners(socket: WebSocket, owner: number) {
    const ownsSocket = () => this.ws === socket && this.connectionSeq === owner

    socket.onopen = () => {
      if (!ownsSocket()) return
      this.connectionStatus = 'connected'
      this.reconnectAttempts = 0
      this.emit('connect', { type: 'connect' })
    }

    socket.onmessage = (event) => {
      if (!ownsSocket()) return
      try {
        const data = JSON.parse(event.data) as WebSocketMessage
        this.handleMessage(data)
      } catch {
        // Failed to parse message
      }
    }

    socket.onclose = (_event) => {
      if (!ownsSocket()) return
      this.ws = null
      this.connectionStatus = 'disconnected'
      this.emit('disconnect', { type: 'disconnect' })
      if (!this.manualDisconnect) {
        this.attemptReconnect(owner)
      }
    }

    socket.onerror = () => {
      if (!ownsSocket()) return
      this.connectionStatus = 'error'
      this.emit('error', { type: 'error', content: (i18n.global.t as (k: string) => string)('errors.wsConnectFailed') })
    }
  }

  private handleMessage(data: WebSocketMessage) {
    this.emit(data.type, data)
  }

  private handleConnectionError() {
    // 连接失败回调，先空着
  }

  private emit(event: string, data: WebSocketMessage) {
    const handler = this.messageHandlers.get(event)
    if (handler) {
      handler(data)
    }
  }

  on(event: string, handler: (_data: WebSocketMessage) => void) {
    this.messageHandlers.set(event, handler)
  }

  off(event: string) {
    this.messageHandlers.delete(event)
  }

  // 传递 fileIds, strictMode, privacyMode 和可选 knowledgeBaseId 参数给后端
  send(
    message: string,
    conversationId?: number | string,
    fileIds?: string[],
    strictMode: boolean = false,
    privacyMode: boolean = true,
    knowledgeBaseId?: string | null,
  ) {
    if (this.connectionStatus !== 'connected' || !this.ws) {
      // WebSocket not connected
      return false
    }

    try {
      const messageData: WebSocketMessage = {
        type: 'message',
        content: message,
        conversationId,
        fileIds: fileIds || [],
        payload: { strictMode, privacyMode },
        ...(knowledgeBaseId ? { knowledgeBaseId } : {}),
      }
      this.ws.send(JSON.stringify(messageData))
      return true
    } catch {
      // Failed to send WebSocket message
      return false
    }
  }

  sendStop() {
    if (this.connectionStatus !== 'connected' || !this.ws) {
      // WebSocket not connected
      return false
    }
    this.ws.send(JSON.stringify({ type: 'stop' }))
    return true
  }

  private attemptReconnect(owner: number) {
    if (this.reconnectAttempts >= this.maxReconnectAttempts) {
      return
    }

    // Exponential backoff: 1s, 2s, 4s, 8s, 16s + jitter
    const baseDelay = Math.min(1000 * Math.pow(2, this.reconnectAttempts), 16000)
    const jitter = Math.random() * 1000
    const delay = baseDelay + jitter

    this.reconnectAttempts++

    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null
      // ISS-3：守卫自 connect() 顶部迁入此处——「手动断开后禁止被遗留的
      // 重连定时器悄悄重连」只约束自动重连路径；显式 connect() 不再被拦。
      if (this.manualDisconnect || this.connectionSeq !== owner) return
      if (this.currentUserId > 0) {
        this.connect(this.currentUserId)
      }
    }, delay)
  }

  disconnect() {
    // 安全修复：清除遗留的重连定时器，防止手动断开后被悄悄重连
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer)
      this.reconnectTimer = null
    }
    this.connectionSeq += 1
    const socket = this.ws
    this.ws = null
    if (socket) {
      this.manualDisconnect = true
      socket.close()
    }
    this.connectionStatus = 'disconnected'
    this.reconnectAttempts = 0
  }

  getConnectionStatus() {
    return this.connectionStatus
  }

  isConnected() {
    return this.connectionStatus === 'connected'
  }
}

// 创建单例实例
export const wsService = new WebSocketService()

// 导出类型
export type { WebSocketMessage }
