/**
 * 批次八十八：E2E 停止按钮稳定性（chat-stop）。
 *
 * 产品语义：
 * - 生成中停止按钮可见、可用（不得 disabled），点击后中止传输并给最后一条
 *   assistant 消息打 stopped 标记；
 * - 极短流（缓存回答/慢主机攒帧后瞬时收尾）下按钮至少在 1000ms 内保持可见，
 *   但流结束后点击只收起按钮（no-op），绝不把已完成的回答误标为 stopped；
 * - 窗口结束后（或长流终态到达时）立即隐藏，空闲/已完成状态再调用停止不得
 *   误标历史/已完成消息；错误终态立即隐藏（不保留窗口）；
 * - 组件卸载清理窗口定时器，不泄漏；WS 发送路径同样武装该窗口。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, h, ref, nextTick, type ComputedRef, type Ref } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createI18n } from 'vue-i18n'

const { messageSpies, sseHandlers, ssePost, sseAbort, wsSend, wsSendStop } = vi.hoisted(() => ({
  messageSpies: { error: vi.fn(), info: vi.fn(), success: vi.fn(), warning: vi.fn() },
  sseHandlers: {} as Record<string, (data: never) => void>,
  ssePost: vi.fn().mockResolvedValue(true),
  sseAbort: vi.fn(),
  wsSend: vi.fn(() => true),
  wsSendStop: vi.fn(),
}))

vi.mock('@/utils/message', () => ({ useDedupedMessage: () => messageSpies }))
vi.mock('@/utils/sseService', () => ({
  sseService: {
    on: vi.fn((ev: string, fn: (data: never) => void) => {
      sseHandlers[ev] = fn
    }),
    off: vi.fn(),
    post: ssePost,
    abort: sseAbort,
  },
}))
vi.mock('@/utils/websocket', () => ({
  wsService: {
    isConnected: vi.fn(() => true),
    send: wsSend,
    sendStop: wsSendStop,
  },
}))

import ChatInput from '../components/ChatInput.vue'
import {
  MIN_STOP_BUTTON_VISIBLE_MS,
  useChatSend,
} from '../composables/useChatSend'
import zh from '@/locales/zh'
import type { ChatMessage } from '@/types/chat'

const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh } })

const NButtonStub = defineComponent({
  name: 'NButton',
  emits: ['click'],
  setup(_, { slots, emit }) {
    return () =>
      h('button', { type: 'button', onClick: () => emit('click') }, [
        slots.icon?.(),
        slots.default?.(),
      ])
  },
})

const PassthroughStub = defineComponent({
  name: 'Passthrough',
  setup(_, { slots }) {
    return () => h('span', [slots.trigger?.(), slots.default?.()])
  },
})

function mountInput(extra: Record<string, unknown> = {}) {
  return mount(ChatInput, {
    props: {
      isLoading: false,
      attachedFiles: [],
      attachedFileIds: [],
      connectionStatus: 'connected',
      connectionStatusText: '已连接',
      inputMessage: '',
      strictMode: false,
      privacyMode: true,
      useSSE: true,
      useStream: true,
      ...extra,
    },
    global: {
      plugins: [i18n],
      stubs: {
        Button: NButtonStub,
        Input: PassthroughStub,
        Tooltip: PassthroughStub,
        Popover: PassthroughStub,
        Switch: PassthroughStub,
        Icon: true,
      },
    },
  })
}

describe('ChatInput · chat-stop 可点性与可见性', () => {
  it('生成中渲染 chat-stop 且不禁用，点击发出 stopGeneration', async () => {
    const wrapper = mountInput({ isLoading: true })
    const stop = wrapper.find('[data-testid="chat-stop"]')
    expect(stop.exists()).toBe(true)
    expect(stop.attributes('disabled')).toBeUndefined()
    expect(stop.text()).toContain('停止生成')
    await stop.trigger('click')
    expect(wrapper.emitted('stopGeneration')).toHaveLength(1)
    wrapper.unmount()
  })

  it('showStopButton 为 true 时即使 isLoading=false 也保持可见可点（最短可见窗口）', async () => {
    const wrapper = mountInput({ isLoading: false, showStopButton: true })
    const stop = wrapper.find('[data-testid="chat-stop"]')
    expect(stop.exists()).toBe(true)
    expect(stop.attributes('disabled')).toBeUndefined()
    await stop.trigger('click')
    expect(wrapper.emitted('stopGeneration')).toHaveLength(1)
    wrapper.unmount()
  })

  it('isLoading=false 且 showStopButton=false 时隐藏按钮', () => {
    const wrapper = mountInput({ isLoading: false, showStopButton: false })
    expect(wrapper.find('[data-testid="chat-stop"]').exists()).toBe(false)
    wrapper.unmount()
  })
})

describe('useChatSend · 停止按钮最短可见窗口', () => {
  let messages!: Ref<ChatMessage[]>
  let isLoading!: Ref<boolean>
  let isRetrieving!: Ref<boolean>
  let stopButtonVisible!: ComputedRef<boolean>
  let inputMessage!: Ref<string>
  let useSSE!: Ref<boolean>
  let send!: (text: string) => Promise<void>
  let handleSend!: () => Promise<void>
  let stop!: () => void
  let reset!: () => void
  let wrapper: VueWrapper | null = null

  const Host = defineComponent({
    setup() {
      messages = ref<ChatMessage[]>([])
      isLoading = ref(false)
      isRetrieving = ref(false)
      useSSE = ref(true)
      const attachedFiles = ref([])
      const attachedFileIds = ref<string[]>([])
      const sseStatus = ref('disconnected')
      const useStream = ref(true)
      const api = useChatSend(
        messages,
        attachedFiles,
        attachedFileIds,
        () => {},
        async () => {},
        isLoading,
        isRetrieving,
        sseStatus,
        useSSE,
        useStream,
      )
      inputMessage = api.inputMessage
      send = (text: string) => api.handleSSESend(text)
      handleSend = api.handleSend
      stop = api.stopGeneration
      reset = api.resetSendState
      stopButtonVisible = api.stopButtonVisible
      return () => h('div')
    },
  })

  const lastAssistant = (): ChatMessage =>
    messages.value[messages.value.length - 1]

  beforeEach(() => {
    vi.useFakeTimers()
    for (const k of Object.keys(sseHandlers)) delete sseHandlers[k]
    messageSpies.error.mockClear()
    ssePost.mockReset().mockResolvedValue(true)
    sseAbort.mockClear()
    wsSend.mockReset().mockReturnValue(true)
    wsSendStop.mockClear()
    setActivePinia(createPinia())
    wrapper = mount(Host, { global: { plugins: [i18n] } })
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
    vi.useRealTimers()
  })

  it('活跃流中点击停止：中止传输、隐藏按钮并给 assistant 打 stopped 标记', async () => {
    await send('测试问题')
    expect(isLoading.value).toBe(true)
    sseHandlers.chunk({ content: '部分回答', conversationId: 1, messageId: 'm1' } as never)
    await nextTick()

    stop()

    expect(isLoading.value).toBe(false)
    expect(stopButtonVisible.value).toBe(false)
    expect(sseAbort).toHaveBeenCalledTimes(1)
    expect(wsSendStop).toHaveBeenCalledTimes(1)
    expect(lastAssistant().stopped).toBe(true)
  })

  it('极短流终态后按钮仍在最短窗口内可见；窗口内点击只收起按钮，不误标已完成回答', async () => {
    await send('测试问题')
    expect(isLoading.value).toBe(true)
    expect(stopButtonVisible.value).toBe(true)

    // 流瞬时结束（终态立刻到达）
    sseHandlers.message({ content: '完整回答', conversationId: 1, messageId: 'm1' } as never)
    await nextTick()
    expect(isLoading.value).toBe(false)
    expect(stopButtonVisible.value).toBe(true)
    expect(lastAssistant().content).toBe('完整回答')

    sseAbort.mockClear()
    wsSendStop.mockClear()
    // 窗口内点击：流已完成，只隐藏按钮，不中止传输、不打 stopped 标记
    stop()
    expect(stopButtonVisible.value).toBe(false)
    expect(isLoading.value).toBe(false)
    expect(lastAssistant().stopped).toBeUndefined()
    expect(sseAbort).not.toHaveBeenCalled()
    expect(wsSendStop).not.toHaveBeenCalled()

    // 已清理的定时器不得重新显示按钮
    await vi.advanceTimersByTimeAsync(MIN_STOP_BUTTON_VISIBLE_MS * 2)
    expect(stopButtonVisible.value).toBe(false)
  })

  it('最短可见窗口固定为 1000ms：999ms 仍可见，1000ms 隐藏', async () => {
    await send('测试问题')
    sseHandlers.message({ content: '完整回答', conversationId: 1, messageId: 'm1' } as never)
    await nextTick()
    expect(isLoading.value).toBe(false)
    expect(stopButtonVisible.value).toBe(true)

    await vi.advanceTimersByTimeAsync(999)
    expect(stopButtonVisible.value).toBe(true)

    await vi.advanceTimersByTimeAsync(1)
    expect(stopButtonVisible.value).toBe(false)
  })

  it('窗口到期后按钮隐藏；之后再调用停止不得误标已完成回答', async () => {
    await send('测试问题')
    sseHandlers.message({ content: '完整回答', conversationId: 1, messageId: 'm1' } as never)
    await nextTick()
    expect(stopButtonVisible.value).toBe(true)

    await vi.advanceTimersByTimeAsync(MIN_STOP_BUTTON_VISIBLE_MS)
    expect(stopButtonVisible.value).toBe(false)

    stop()
    expect(lastAssistant().stopped).toBeUndefined()
    expect(stopButtonVisible.value).toBe(false)
  })

  it('正常长流超过窗口后在终态到达时立即隐藏按钮（不拖延）', async () => {
    await send('测试问题')
    await vi.advanceTimersByTimeAsync(MIN_STOP_BUTTON_VISIBLE_MS)
    expect(isLoading.value).toBe(true)
    // 流仍在进行：即使最短窗口到期，按钮仍因 isLoading 可见
    expect(stopButtonVisible.value).toBe(true)

    sseHandlers.message({ content: '回答', conversationId: 1, messageId: 'm1' } as never)
    await nextTick()
    expect(isLoading.value).toBe(false)
    expect(stopButtonVisible.value).toBe(false)
  })

  it('错误终态立即隐藏按钮，不保留最短可见窗口', async () => {
    await send('测试问题')
    sseHandlers.error({ content: 'boom' } as never)
    await nextTick()
    expect(isLoading.value).toBe(false)
    expect(stopButtonVisible.value).toBe(false)
  })

  it('resetSendState 清理最短可见窗口定时器', async () => {
    await send('测试问题')
    reset()
    expect(stopButtonVisible.value).toBe(false)
    await vi.advanceTimersByTimeAsync(MIN_STOP_BUTTON_VISIBLE_MS * 2)
    expect(stopButtonVisible.value).toBe(false)
  })

  it('组件卸载时清理最短可见窗口定时器（stopButtonVisible=false，无泄漏定时器）', async () => {
    await send('测试问题')
    // 极短流终态：isLoading 已回落，按钮仅靠最短可见窗口定时器保持可见
    sseHandlers.message({ content: '完整回答', conversationId: 1, messageId: 'm1' } as never)
    await nextTick()
    expect(isLoading.value).toBe(false)
    expect(stopButtonVisible.value).toBe(true)
    expect(vi.getTimerCount()).toBeGreaterThan(0)

    wrapper!.unmount()
    wrapper = null

    expect(vi.getTimerCount()).toBe(0)
    expect(stopButtonVisible.value).toBe(false)
  })

  it('WS 发送路径同样武装最短可见窗口（终态后仍可见至 1000ms）', async () => {
    useSSE.value = false
    inputMessage.value = 'WS 问题'
    await handleSend()
    expect(wsSend).toHaveBeenCalled()
    expect(isLoading.value).toBe(true)
    expect(stopButtonVisible.value).toBe(true)

    // 模拟 WS 终态帧：useChatConnection 收到 message 后把 isLoading 置 false；
    // WS 路径同样应有最短可见窗口。
    isLoading.value = false
    await nextTick()
    expect(stopButtonVisible.value).toBe(true)

    await vi.advanceTimersByTimeAsync(999)
    expect(stopButtonVisible.value).toBe(true)
    await vi.advanceTimersByTimeAsync(1)
    expect(stopButtonVisible.value).toBe(false)
  })

  it('WS 活跃流中点击停止：调用 wsService.sendStop 并隐藏按钮', async () => {
    useSSE.value = false
    inputMessage.value = 'WS 问题'
    await handleSend()
    expect(isLoading.value).toBe(true)

    stop()

    expect(wsSendStop).toHaveBeenCalledTimes(1)
    expect(isLoading.value).toBe(false)
    expect(stopButtonVisible.value).toBe(false)
  })
})
