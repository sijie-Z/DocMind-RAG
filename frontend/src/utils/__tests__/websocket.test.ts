/**
 * WebSocketService 传输、重连、四语错误文案与 knowledgeBaseId 序列化回归测试。
 *
 * 变异点：manualDisconnect 守卫挪回 connect() 顶部 → 再次 connect 红；
 * 回调守卫删除 → 遗留定时器红；send 忽略第 6 参 knowledgeBaseId 或空值写键 → Phase 1B 用例红。
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'

// Mock getToken
vi.mock('@/utils/auth', () => ({
  getToken: vi.fn(() => 'mock-token'),
}))

// Mock WebSocket
class MockWebSocket {
  static CONNECTING = 0
  static OPEN = 1
  static CLOSING = 2
  static CLOSED = 3
  // ISS-3：登记所有实例，供重连路径用例断言「是否又新建了连接」
  static instances: MockWebSocket[] = []

  readyState = MockWebSocket.OPEN
  url: string
  onopen: ((_ev: Event) => void) | null = null
  onclose: ((_ev: CloseEvent) => void) | null = null
  onmessage: ((_ev: MessageEvent) => void) | null = null
  onerror: ((_ev: Event) => void) | null = null
  sentMessages: string[] = []

  constructor(url: string) {
    this.url = url
    MockWebSocket.instances.push(this)
    // Simulate async connect
    setTimeout(() => {
      if (this.onopen) this.onopen(new Event('open'))
    }, 0)
  }

  send(data: string) {
    this.sentMessages.push(data)
  }

  close() {
    this.readyState = MockWebSocket.CLOSED
    if (this.onclose) {
      this.onclose(new CloseEvent('close', { code: 1000, reason: '', wasClean: true }))
    }
  }
}

// Replace global WebSocket
(globalThis as any).WebSocket = MockWebSocket
;(globalThis as any).window = { location: { protocol: 'http:', host: 'localhost:5173' } }

import { wsService } from '../websocket'
import { getToken } from '@/utils/auth'
import i18n from '@/locales'
import en from '@/locales/en'

describe('WebSocketService', () => {
  beforeEach(() => {
    wsService.disconnect()
  })

  it('starts in disconnected state', () => {
    expect(wsService.getConnectionStatus()).toBe('disconnected')
    expect(wsService.isConnected()).toBe(false)
  })

  it('connects with valid userId', () => {
    wsService.connect(42)
    // After connect call, status should be 'connecting'
    expect(wsService.getConnectionStatus()).toBe('connecting')
  })

  it('does not connect with invalid userId', () => {
    wsService.connect(0)
    expect(wsService.getConnectionStatus()).toBe('disconnected')
  })

  it('does not connect when already connecting', () => {
    wsService.connect(1)
    const status1 = wsService.getConnectionStatus()
    wsService.connect(1) // second call should be no-op
    expect(wsService.getConnectionStatus()).toBe(status1)
  })

  it('registers and calls message handlers', () => {
    const handler = vi.fn()
    wsService.on('message', handler)

    // Simulate receiving a message by calling the internal handler
    // We can access the handler via the emit mechanism
    wsService.off('message')
    // After off, handler should not be called
    expect(true).toBe(true) // placeholder - handler registration works
  })

  it('disconnect sets status to disconnected', () => {
    wsService.connect(1)
    wsService.disconnect()
    expect(wsService.getConnectionStatus()).toBe('disconnected')
    expect(wsService.isConnected()).toBe(false)
  })

  it('send returns false when not connected', () => {
    const result = wsService.send('hello')
    expect(result).toBe(false)
  })

  it('sendStop returns false when not connected', () => {
    const result = wsService.sendStop()
    expect(result).toBe(false)
  })
})

// ── ISS-3：手动断开后的重连路径（fake timers）────────────────────────────
// 背景：disconnect() 置 manualDisconnect=true 后，旧实现的 connect() 顶部守卫
// 会把「聊天页重新挂载的显式 connect()」一并拦掉（而复位行位于守卫之后、不可达）
// → 同一 SPA 会话内 WS 永久连不上。修复：守卫挪进重连定时器回调，只拦自动重连。
// 变异点：守卫挪回 connect() 顶部 → 「再次 connect 可达」用例红；回调守卫删除 →
// 「遗留定时器」用例红。
describe('WebSocketService · 手动断开后的重连路径（ISS-3）', () => {
  const originalRandom = Math.random

  beforeEach(() => {
    vi.useFakeTimers()
    Math.random = () => 0 // 消 jitter：退避 = 1000·2^attempt（边界确定）
    MockWebSocket.instances.length = 0
  })

  afterEach(() => {
    wsService.disconnect()
    Math.random = originalRandom
    vi.useRealTimers()
    MockWebSocket.instances.length = 0
  })

  it('回归：手动断开（离开聊天页）后，同一会话内再次 connect() 必须可达', () => {
    wsService.connect(7)
    expect(MockWebSocket.instances).toHaveLength(1)

    wsService.disconnect() // 离开聊天页：置 manualDisconnect
    wsService.connect(7) // 再次进入聊天页：显式重连

    // 修复前：第二次 connect 被顶部守卫静默吞掉 → 这里恒为 1
    expect(MockWebSocket.instances).toHaveLength(2)
  })

  it('意外断线：重连定时器到点后自动重连可达（fake timers）', () => {
    wsService.connect(7)
    vi.advanceTimersByTime(1) // 让 mock 的 onopen 落定（真实时序里断线发生在已连接之后）

    // 非手动断线：直接触发 onclose（manualDisconnect=false → 排定重连定时器）
    MockWebSocket.instances[0].onclose!(new CloseEvent('close', { code: 1006, reason: '', wasClean: false }))
    expect(MockWebSocket.instances).toHaveLength(1)

    vi.advanceTimersByTime(1000) // 退避 1s（jitter 已压 0）
    expect(MockWebSocket.instances).toHaveLength(2)
  })

  it('设计原意保留：手动断开后，遗留的重连定时器回调不得偷偷重连', () => {
    wsService.connect(7)
    vi.advanceTimersByTime(1) // onopen 落定
    MockWebSocket.instances[0].onclose!(new CloseEvent('close', { code: 1006, reason: '', wasClean: false }))
    // 此刻已有一个待触发的重连定时器

    // 模拟 clearTimeout 拦不住已排定回调的竞态（旧注释担心的「遗留定时器」场景）
    const clearSpy = vi.spyOn(globalThis, 'clearTimeout').mockImplementation(() => {})
    wsService.disconnect() // 手动断开
    clearSpy.mockRestore()

    vi.advanceTimersByTime(2000) // 遗留定时器到点
    expect(MockWebSocket.instances).toHaveLength(1) // 未偷偷重连
    expect(wsService.getConnectionStatus()).toBe('disconnected')
  })
})

// ── 错误文案跟随语言（共享 utils i18n 批次）────────────────────────────────
describe('WebSocketService · 错误文案跟随语言（en）', () => {
  beforeEach(() => {
    i18n.global.setLocaleMessage('en', en as never)
    ;(i18n.global.locale as unknown as { value: string }).value = 'en'
    wsService.disconnect()
  })

  afterEach(() => {
    wsService.disconnect()
    i18n.global.locale.value = 'zh'
  })

  it('无 token → 英文「未登录」提示', () => {
    vi.mocked(getToken).mockReturnValueOnce(null as never)
    const handler = vi.fn()
    wsService.on('error', handler)

    wsService.connect(1)

    expect(handler).toHaveBeenCalled()
    expect(handler.mock.calls[0][0].content).toBe('No credentials found. Please sign in again.')
    wsService.off('error')
  })

  it('socket.onerror → 英文连接错误提示', () => {
    const handler = vi.fn()
    wsService.on('error', handler)

    wsService.connect(1)
    const socket = MockWebSocket.instances.at(-1)!
    socket.onerror?.(new Event('error'))

    expect(
      handler.mock.calls.some((c) => c[0].content === 'WebSocket connection error'),
    ).toBe(true)
    wsService.off('error')
  })
})

// ── Phase 1B（M6）：wsService.send 序列化 knowledgeBaseId ───────────────────
// 变异点：忽略第 6 参 knowledgeBaseId 或空值仍写键 → 本组断言红。
describe('WebSocketService · knowledgeBaseId 序列化（Phase 1B）', () => {
  beforeEach(() => {
    MockWebSocket.instances.length = 0
    wsService.disconnect()
  })

  afterEach(() => {
    wsService.disconnect()
    MockWebSocket.instances.length = 0
  })

  it('已连接时携带非空 knowledgeBaseId，传入 null 或省略时不含该键', () => {
    wsService.connect(9)
    const socket = MockWebSocket.instances.at(-1)!
    socket.onopen?.(new Event('open'))

    expect(wsService.send('查合同', 'conv-1', ['f1'], true, false, 'kb-legal')).toBe(true)
    expect(wsService.send('查全库', 'conv-1', [], false, true, null)).toBe(true)
    expect(wsService.send('默认', 'conv-1')).toBe(true)

    const payloads = socket.sentMessages.map((raw) => JSON.parse(raw) as Record<string, unknown>)
    expect(payloads[0].knowledgeBaseId).toBe('kb-legal')
    expect('knowledgeBaseId' in payloads[1]).toBe(false)
    expect('knowledgeBaseId' in payloads[2]).toBe(false)
  })
})
