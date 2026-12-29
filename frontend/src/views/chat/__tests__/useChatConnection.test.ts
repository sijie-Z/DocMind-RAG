/**
 * 个人模型错误码在 WebSocket 传送带上的四语化。
 *
 * 背景：后端 WS error 帧与 SSE 同口径携带 `code: "USER_LLM_REQUEST_FAILED"`，
 * 但修前 useChatConnection 只读 content——英文/日文/法文用户切到 WS 后仍看到
 * 中文诊断。修复：按 code 映射 `chat.userLlmRequestFailed`，未知码回退 content。
 *
 * 变异点：去掉 code 分支 → 首用例红；错误地吞掉未知 code 的 content → 次用例红。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { defineComponent, h, ref, type Ref } from 'vue'
import { createI18n } from 'vue-i18n'

const { messageSpies, wsHandlers, wsMocks } = vi.hoisted(() => ({
  messageSpies: { error: vi.fn(), info: vi.fn(), success: vi.fn(), warning: vi.fn() },
  wsHandlers: {} as Record<string, (data: any) => void>,
  wsMocks: { connect: vi.fn(), disconnect: vi.fn(), sendStop: vi.fn() },
}))

vi.mock('@/utils/websocket', () => ({
  wsService: {
    on: vi.fn((ev: string, fn: (data: any) => void) => { wsHandlers[ev] = fn }),
    off: vi.fn(),
    connect: wsMocks.connect,
    disconnect: wsMocks.disconnect,
    sendStop: wsMocks.sendStop,
  },
}))

vi.mock('@/utils/message', () => ({
  useDedupedMessage: () => messageSpies,
}))

vi.mock('@/stores/chat', () => ({
  useChatStore: () => ({
    currentConversation: null,
    setCurrentConversation: vi.fn(),
  }),
}))

vi.mock('@/stores/user', () => ({
  useUserStore: () => ({ isLoggedIn: true, userInfo: { id: 1 } }),
}))

import { useChatConnection } from '../composables/useChatConnection'
import type { ChatMessage } from '@/types/chat'

const i18n = createI18n({
  legacy: false,
  locale: 'zh',
  messages: {
    zh: {
      chat: {
        userLlmRequestFailed: '个人模型配置错误提示',
        newConversation: '新对话',
        interruptedHint: '回答中断提示',
        sseWarning: '服务端提示',
      },
    },
  },
})

let messages!: Ref<ChatMessage[]>
let connect!: () => Promise<void>

const Host = defineComponent({
  setup() {
    messages = ref<ChatMessage[]>([])
    const connection = useChatConnection(
      messages,
      () => {},
      async () => {},
      () => 'gen-test',
    )
    connection.useSSE.value = false
    connect = () => connection.connectWebSocket()
    return () => h('div')
  },
})

beforeEach(() => {
  messageSpies.error.mockClear()
  for (const key of Object.keys(wsHandlers)) delete wsHandlers[key]
  mount(Host, { global: { plugins: [i18n] } })
})

describe('useChatConnection · 个人模型错误码', () => {
  it('code=USER_LLM_REQUEST_FAILED 时使用四语词条而非后端中文', async () => {
    await connect()

    wsHandlers.error({
      type: 'error',
      code: 'USER_LLM_REQUEST_FAILED',
      content: '后端中文文案',
    })

    expect(messageSpies.error).toHaveBeenCalledWith('个人模型配置错误提示')
  })

  it('无 code 的普通 error 仍展示后端 content', async () => {
    await connect()

    wsHandlers.error({ type: 'error', content: '普通错误' })

    expect(messageSpies.error).toHaveBeenCalledWith('普通错误')
  })

  it('未知 code 且无 content 时不弹空 toast', async () => {
    await connect()

    wsHandlers.error({ type: 'error', code: 'SOMETHING_ELSE' })

    expect(messageSpies.error).not.toHaveBeenCalled()
  })
})

describe('useChatConnection · 批次五十九中断/降级（WS 与 SSE 同构）', () => {
  it('warning degradation 标记助手消息 degraded 并提示结构化文案', async () => {
    await connect()
    messages.value = [
      { id: 'm1', content: '答案 [1]', messageType: 'assistant', conversationId: 1 },
    ]

    wsHandlers.warning({
      type: 'warning',
      content: '检索能力部分降级（重排或部分召回路径未生效），回答可能不完整',
      degradation: {
        rerank: { phase: 'rerank', code: 'rerank_degraded', status: 'degraded', reason: 'x' },
      },
    })

    expect(messages.value[0].degraded).toBe(true)
    expect(messageSpies.warning).toHaveBeenCalledWith(
      '检索能力部分降级（重排或部分召回路径未生效），回答可能不完整'
    )
  })

  it('warning 先于首个 chunk：降级标记挂起并落到随后创建的助手气泡', async () => {
    await connect()
    // 真实 WS 顺序：后端在生成前发 degradation warning，助手气泡由首个 chunk
    // 才创建（与 SSE 预置占位不同）。warning 到达时 messages 仍为空。
    wsHandlers.warning({
      type: 'warning',
      content: '检索能力部分降级（重排或部分召回路径未生效），回答可能不完整',
      degradation: {
        retrieval: {
          phase: 'retrieval',
          code: 'retrieval_degraded',
          status: 'degraded',
          degraded_arms: ['vector_arm_error'],
        },
      },
    })
    expect(messages.value).toHaveLength(0)

    wsHandlers.chunk({
      type: 'chunk',
      content: '答案正文',
      messageId: 'm1',
      conversationId: 1,
    })

    expect(messages.value).toHaveLength(1)
    expect(messages.value[0].messageType).toBe('assistant')
    expect(messages.value[0].degraded).toBe(true)
    expect(messageSpies.warning).toHaveBeenCalledWith(
      '检索能力部分降级（重排或部分召回路径未生效），回答可能不完整'
    )
  })

  it('LLM_STREAM_INTERRUPTED：保留部分正文、interrupted=true、本地化提示', async () => {
    await connect()
    messages.value = [
      { id: 'm1', content: '部分回答', messageType: 'assistant', conversationId: 1 },
    ]

    wsHandlers.error({
      type: 'error',
      code: 'LLM_STREAM_INTERRUPTED',
      content: '后端中文中断文案',
      partial_chars: 4,
    })

    expect(messages.value[0].content).toBe('部分回答')
    expect(messages.value[0].interrupted).toBe(true)
    expect(messages.value[0].interruptedChars).toBe(4)
    expect(messageSpies.error).toHaveBeenCalledWith('回答中断提示')
  })

  it('LLM_STREAM_INTERRUPTED 且无正文：移除空助手占位', async () => {
    await connect()
    messages.value = [{ id: 'm1', content: '', messageType: 'assistant', conversationId: 1 }]

    wsHandlers.error({ type: 'error', code: 'LLM_STREAM_INTERRUPTED', partial_chars: 0 })

    expect(messages.value.some(m => m.messageType === 'assistant')).toBe(false)
  })

  it('Phase 3A: WS message 创建与更新 assistant 消息时均透传 claimGrounding', async () => {
    await connect()
    const g1 = {
      status: 'verified' as const,
      mode: 'strict' as const,
      total_claims: 1,
      supported_count: 1,
      partial_count: 0,
      unsupported_count: 0,
      truncated: false,
      claims: [],
    }
    const g2 = { ...g1, status: 'unverified' as const, supported_count: 0, unsupported_count: 1 }
    wsHandlers.message({
      type: 'message',
      content: '首次回答',
      messageId: 'm-g1',
      conversationId: 1,
      claimGrounding: g1,
    })
    expect(messages.value[0].claimGrounding).toEqual(g1)

    wsHandlers.message({
      type: 'message',
      content: '更新回答',
      messageId: 'm-g1',
      conversationId: 1,
      claimGrounding: g2,
    })
    expect(messages.value[0].claimGrounding).toEqual(g2)
  })
})
