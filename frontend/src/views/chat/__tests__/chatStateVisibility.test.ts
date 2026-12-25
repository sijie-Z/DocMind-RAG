/**
 * E7（体验批）：聊天三态可见性判别测试（先红后绿）。
 *
 * 背景（修前）：
 * 1) loadConversation 直接复用生成态 isLoading —— 切换会话加载历史时，界面误现
 *    「停止生成」按钮、生成中的打字 loading 与流式光标，历史加载/生成中互不区分；
 * 2) SSE thinking 事件（reasoning/planning/correction）已落账到 message.thinking，
 *    但 ChatMessages 零渲染——推理过程对用户不可见；
 * 3) 停止生成后无任何标记，用户无法分辨「回答到此为止」是完成还是被中断。
 *
 * 修复后：
 * - 新增 isLoadingHistory（与 isLoading 分离），历史加载仅显示独立的历史加载指示，
 *   不出现停止按钮/生成 loading/流式光标；
 * - thinking 渲染为默认收起的折叠区，点击展开；
 * - 停止生成给最后一条 assistant 消息打 stopped 标记，渲染「已停止」+ 继续提示。
 *
 * 变异点（回退判别）：
 * - loadConversation 改回复用 isLoading → 「加载历史不出现停止生成」红；
 * - 去掉 thinking 折叠块 → thinking 渲染/展开用例红；
 * - 去掉 stopped 渲染，或停止时不打标 → 已停止用例红；
 * - 停止改回 useChatConnection 版本（不 abort SSE / 不落标记）→ 停止用例红；
 * - ChatPage 未透传 knowledgeBaseId 或切组织未清选择/未丢弃过期响应 → Phase 1B 用例红。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises, type VueWrapper } from '@vue/test-utils'
import { defineComponent, h, ref, nextTick, type Ref } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import { createI18n } from 'vue-i18n'
import naive, { NDialogProvider } from 'naive-ui'

const { messageSpies, sseHandlers } = vi.hoisted(() => ({
  messageSpies: { error: vi.fn(), info: vi.fn(), success: vi.fn(), warning: vi.fn(), loading: vi.fn() },
  sseHandlers: {} as Record<string, (data: unknown) => void>,
}))

vi.mock('@/utils/message', () => ({ useDedupedMessage: () => messageSpies }))

vi.mock('@/utils/sseService', () => ({
  sseService: {
    on: vi.fn((ev: string, fn: (data: unknown) => void) => { sseHandlers[ev] = fn }),
    off: vi.fn(),
    post: vi.fn().mockResolvedValue(true),
    abort: vi.fn(),
  },
}))

// E5 起虚拟滚动为 ChatMessages 局部引入（不再经 main.ts 全局注册），测试侧
// 与既有 chat 用例统一：把模块替换为共享直通 stub（按 items 逐项渲染 default slot）。
vi.mock('vue-virtual-scroller', async () => {
  const stubs = await import('@/test-utils/virtualScroller')
  return { DynamicScroller: stubs.DynamicScrollerStub, DynamicScrollerItem: stubs.DynamicScrollerItemStub }
})

vi.mock('@/api/chat', () => ({
  getConversationMessages: vi.fn(),
  clearConversationMessages: vi.fn().mockResolvedValue({ data: { success: true } }),
  updateMessageFeedback: vi.fn().mockResolvedValue({ data: {} }),
  unbindConversationDocs: vi.fn().mockResolvedValue({ data: { success: true } }),
  parseUpload: vi.fn().mockResolvedValue({ content: 'x', filename: 'f', chunk_count: 1, file_size: 1 }),
}))

vi.mock('@/api/conversation', () => ({
  getConversations: vi.fn().mockResolvedValue({ data: { data: { data: [], total: 0 } } }),
  deleteConversation: vi.fn().mockResolvedValue(undefined),
  createConversation: vi.fn().mockResolvedValue({ data: { data: {} } }),
  updateConversation: vi.fn().mockResolvedValue({ data: { data: {} } }),
  getConversation: vi.fn(),
  getConversationMessages: vi.fn(),
  clearConversationMessages: vi.fn(),
  unbindConversationDocs: vi.fn(),
  updateMessageFeedback: vi.fn(),
}))

vi.mock('@/api/knowledge', () => ({
  uploadKnowledgeBase: vi.fn().mockResolvedValue({ data: { success: true, data: { id: 1 } } }),
  getKnowledgeBase: vi.fn().mockResolvedValue({ data: { data: { status: 'indexed' } } }),
  getDocumentDetail: vi.fn().mockResolvedValue({ data: { data: {} } }),
  getDocumentContent: vi.fn().mockResolvedValue({ data: { data: {} } }),
  getDocumentChunk: vi.fn(),
}))

vi.mock('@/api/knowledgeBases', () => ({
  listKnowledgeBases: vi.fn().mockResolvedValue({ data: [] }),
}))

import ChatMessages from '../components/ChatMessages.vue'
import ChatInput from '../components/ChatInput.vue'
import ChatPage from '../index.vue'
import { useChatSend } from '../composables/useChatSend'
import { sseService } from '@/utils/sseService'
import { getConversationMessages } from '@/api/chat'
import { listKnowledgeBases } from '@/api/knowledgeBases'
import { useUserStore } from '@/stores/user'
import type { ChatMessage } from '@/types/chat'

// DynamicScroller 为全局注册（main.ts app.use(VueVirtualScroller)），测试侧用
// 直通 stub 复现「按 items 逐项渲染 default slot」的行为。
const DynamicScroller = defineComponent({
  props: { items: { type: Array, default: () => [] } },
  setup(props, { slots }) {
    return () =>
      h('div', (props.items as unknown[]).map((item, index) => slots.default?.({ item, index, active: true })))
  },
})
const DynamicScrollerItem = defineComponent({
  setup(_, { slots }) {
    return () => h('div', slots.default?.())
  },
})

// Markdown stub：把 content 原样渲染为文本（本文件不校验 Markdown 解析）
const MarkdownStub = defineComponent({
  name: 'Markdown',
  props: { content: { type: String, default: '' }, streaming: { type: Boolean, default: false } },
  setup(props) {
    return () => h('div', { class: 'markdown-stub' }, props.content)
  },
})

const i18n = createI18n({
  legacy: false,
  locale: 'zh',
  missingWarn: false,
  fallbackWarn: false,
  messages: {
    zh: {
      chat: {
        stopGenerating: '停止生成',
        loadingHistory: '正在加载历史消息...',
        thinkingLabel: '思考过程',
        generationStopped: '已停止',
        stoppedHint: '可继续提问或重新生成',
        generationInterrupted: '回答中断',
        interruptedHint: '已生成的部分未保存，可重新生成回答',
        degradedNotice: '检索能力部分降级，回答可能不完整',
        sourcesLabel: '来源',
        sourceDoc: '文档',
        unknownDoc: '未知文档',
        noPreview: '无预览',
        relevanceScore: '相关度 {score}',
        useful: '有用',
        notUseful: '没用',
        regenerate: '重新生成',
        backToBottom: '回到底部',
        welcome: '欢迎',
        welcomeDesc: '描述',
        analyzeFiles: '分析文件',
        sendFailed: '发送失败',
        networkError: '网络错误',
        waitForUpload: '等待上传',
        waitForParsing: '等待解析',
        removeFailedAttachments: '移除失败附件',
        attachmentsNotReady: '附件未就绪',
        connecting: '连接中',
        retrying: '重试中',
        inputPlaceholder: '输入',
        send: '发送',
        disclaimer: '免责声明',
        uploadFile: '上传文件',
        streamResponse: '流式响应',
        privacyMode: '隐私模式',
        sseMode: 'SSE模式',
        fileUploading: '上传中',
        fileParsing: '解析中',
        fileIndexing: '索引中',
        fileCompleted: '已完成',
        fileFailed: '解析失败',
        attachmentModeOnly: '仅附件模式',
        strictModeTitle: '强约束模式',
        strictModeDesc: '描述',
      },
    },
  },
})

const assistantMsg = (patch: Partial<ChatMessage> = {}): ChatMessage => ({
  id: 1, content: '答案', messageType: 'assistant', conversationId: 1, ...patch,
})

const userMsg = (patch: Partial<ChatMessage> = {}): ChatMessage => ({
  id: 2, content: '问题', messageType: 'user', conversationId: 1, ...patch,
})

function mountMessages(messages: ChatMessage[], extra: Record<string, unknown> = {}) {
  return mount(ChatMessages, {
    props: { messages, isLoading: false, showBackToBottom: false, userAvatar: '', suggestions: [], ...extra },
    global: {
      plugins: [i18n],
      components: { DynamicScroller, DynamicScrollerItem },
      stubs: {
        Markdown: MarkdownStub,
        PlanTree: true, ReflectionBanner: true, RetryHintLine: true, RunReportBlock: true,
        Icon: true, Avatar: true, Button: true, Tooltip: true,
        Tag: true, Popover: true,
      },
    },
  })
}

describe('E7 · ChatMessages 三态可见性（历史加载 / 生成中 / 已停止）', () => {
  it('历史加载态：独立指示可见，不出现生成 loading 与流式光标', () => {
    const wrapper = mountMessages([], { isLoadingHistory: true, isLoading: false })
    expect(wrapper.find('[data-testid="history-loading"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('正在加载历史消息')
    // 历史加载 ≠ 生成中：生成 loading 与光标不得出现
    expect(wrapper.find('[data-testid="generation-loading"]').exists()).toBe(false)
    expect(wrapper.find('.animate-blink').exists()).toBe(false)
    const scroller = wrapper.find('[class*="pt-20"]').element as HTMLElement
    expect(scroller.style.paddingBottom).toBe('')
    wrapper.unmount()
  })

  it('生成态：有 assistant 占位气泡时只用气泡光标，不重复全局 loading；消息区为停止按钮预留空间', () => {
    const wrapper = mountMessages([assistantMsg()], { isLoading: true, isLoadingHistory: false })
    // 停止按钮浮在消息区上方 48px：生成期间增加底部留白，避免压住最后一条消息。
    const scroller = wrapper.find('[class*="pt-20"]').element as HTMLElement
    expect(scroller.style.paddingBottom).toBe('216px')
    expect(wrapper.find('[data-testid="generation-loading"]').exists()).toBe(false)
    expect(wrapper.find('.animate-blink').exists()).toBe(true)
    expect(wrapper.find('[data-testid="streaming-cursor"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="history-loading"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('流式光标稳定 testid：仅生成中的最后一条 assistant 渲染 streaming-cursor，终态不渲染', () => {
    const streaming = mountMessages([assistantMsg({ id: 1 })], {
      isLoading: true,
      isLoadingHistory: false,
    })
    expect(streaming.find('[data-testid="streaming-cursor"]').exists()).toBe(true)
    streaming.unmount()

    const terminal = mountMessages([assistantMsg({ id: 1 })], {
      isLoading: false,
      isLoadingHistory: false,
    })
    expect(terminal.find('[data-testid="streaming-cursor"]').exists()).toBe(false)
    terminal.unmount()

    // 只有最后一条 assistant 流式消息有光标（更早的历史消息不显示）
    const multi = mountMessages(
      [assistantMsg({ id: 1 }), assistantMsg({ id: 2 })],
      { isLoading: true, isLoadingHistory: false },
    )
    expect(multi.findAll('[data-testid="streaming-cursor"]')).toHaveLength(1)
    multi.unmount()
  })

  it('生成态：还没有 assistant 占位消息时显示全局生成 loading', () => {
    const wrapper = mountMessages([userMsg()], { isLoading: true, isLoadingHistory: false })
    expect(wrapper.find('[data-testid="generation-loading"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="history-loading"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('thinking 折叠区：默认收起，点击展开可见推理内容', async () => {
    const wrapper = mountMessages([
      assistantMsg({ thinking: '先分析问题THINK-ALPHA，再组织答案' }),
    ])
    const block = wrapper.find('[data-testid="thinking-block"]')
    expect(block.exists()).toBe(true)
    // 默认收起：内容不渲染（v-if）
    expect(wrapper.find('[data-testid="thinking-content"]').exists()).toBe(false)

    await wrapper.find('[data-testid="thinking-toggle"]').trigger('click')
    expect(wrapper.find('[data-testid="thinking-content"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="thinking-content"]').text()).toContain('THINK-ALPHA')

    // 再次点击收起
    await wrapper.find('[data-testid="thinking-toggle"]').trigger('click')
    expect(wrapper.find('[data-testid="thinking-content"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('无 thinking 字段的消息不渲染折叠区', () => {
    const wrapper = mountMessages([assistantMsg()])
    expect(wrapper.find('[data-testid="thinking-block"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('已停止态：显示「已停止」标记与继续提示；未停止消息不显示', () => {
    const stopped = mountMessages([assistantMsg({ stopped: true })])
    expect(stopped.find('[data-testid="stopped-notice"]').exists()).toBe(true)
    expect(stopped.text()).toContain('已停止')
    expect(stopped.text()).toContain('继续')
    stopped.unmount()

    const normal = mountMessages([assistantMsg()])
    expect(normal.find('[data-testid="stopped-notice"]').exists()).toBe(false)
    normal.unmount()
  })

  it('回答中断态：显示「回答中断」标记与部分内容提示；未中断消息不显示', () => {
    const interrupted = mountMessages([assistantMsg({ content: '部分回答', interrupted: true })])
    expect(interrupted.find('[data-testid="interrupted-notice"]').exists()).toBe(true)
    expect(interrupted.text()).toContain('回答中断')
    expect(interrupted.text()).toContain('部分回答')
    expect(interrupted.text()).toContain('未保存')
    interrupted.unmount()

    const normal = mountMessages([assistantMsg()])
    expect(normal.find('[data-testid="interrupted-notice"]').exists()).toBe(false)
    normal.unmount()
  })

  it('检索降级态：显示「部分能力降级」标记；正常消息不显示', () => {
    const degraded = mountMessages([assistantMsg({ degraded: true })])
    expect(degraded.find('[data-testid="degraded-notice"]').exists()).toBe(true)
    expect(degraded.text()).toContain('部分降级')
    degraded.unmount()

    const normal = mountMessages([assistantMsg()])
    expect(normal.find('[data-testid="degraded-notice"]').exists()).toBe(false)
    normal.unmount()
  })
})

describe('E7 · 聊天页历史加载：不出现「停止生成」', () => {
  const DETAIL_RESPONSE = {
    success: true,
    message: '获取成功',
    data: {
      id: 'conv-1',
      title: '测试会话',
      messages: [
        { id: 'm1', content: '历史提问', messageType: 'user', createdAt: '2026-10-10T00:00:00', sources: [] },
        { id: 'm2', content: '历史回答', messageType: 'assistant', createdAt: '2026-10-10T00:01:00', sources: [] },
      ],
      created_at: '2026-10-10T00:00:00',
      updated_at: '',
    },
  }

  const Host = defineComponent({
    setup() {
      return () => h(NDialogProvider, null, { default: () => h(ChatPage) })
    },
  })

  async function mountChat(deferred: Promise<unknown>): Promise<VueWrapper> {
    vi.mocked(getConversationMessages).mockReturnValue(deferred as never)
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/chat', name: 'Chat', component: { template: '<div />' } },
        { path: '/login', name: 'Login', component: { template: '<div />' } },
      ],
    })
    await router.push('/chat?conversation_id=conv-1')
    await router.isReady()
    const pinia = createPinia()
    setActivePinia(pinia)
    const userStore = useUserStore()
    userStore.userInfo = { id: 1, username: 'u' } as never
    const wrapper = mount(Host, {
      global: {
        plugins: [naive, pinia, router, i18n],
        components: { DynamicScroller, DynamicScrollerItem },
        stubs: {
          ChatSidebar: true,
          ChatHeader: true,
          DocumentPreviewModal: true,
          DebugPanel: true,
          Markdown: MarkdownStub,
          PlanTree: true, ReflectionBanner: true, RetryHintLine: true, RunReportBlock: true,
        },
      },
    })
    await flushPromises()
    return wrapper
  }

  beforeEach(() => {
    vi.clearAllMocks()
    for (const k of Object.keys(sseHandlers)) delete sseHandlers[k]
    localStorage.setItem('docmind_token', 'tok')
  })

  it('历史请求挂起期间：不显示停止生成按钮，只显示历史加载指示；完成后正常落消息', async () => {
    let resolveHistory!: (value: unknown) => void
    const deferred = new Promise((resolve) => { resolveHistory = resolve })
    const wrapper = await mountChat(deferred)

    // 修前：loadConversation 置 isLoading=true → ChatInput 渲染「停止生成」→ 红
    expect(wrapper.findComponent(ChatInput).exists()).toBe(true)
    expect(wrapper.text()).not.toContain('停止生成')
    expect(wrapper.find('[data-testid="history-loading"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="generation-loading"]').exists()).toBe(false)

    resolveHistory({ data: DETAIL_RESPONSE })
    await flushPromises()
    await flushPromises()

    expect(wrapper.find('[data-testid="history-loading"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('历史回答')
    expect(wrapper.text()).not.toContain('停止生成')
    wrapper.unmount()
  })

  it('停止生成：中止传输并给最后一条 assistant 消息打「已停止」标记（走 useChatSend 停止链路）', async () => {
    const wrapper = await mountChat(Promise.resolve({ data: DETAIL_RESPONSE }))
    await flushPromises()
    const vm = wrapper.findComponent(ChatPage).vm as unknown as {
      inputMessage: string
      handleSend: () => Promise<void>
      messages: ChatMessage[]
    }

    vm.inputMessage = '再问一句'
    await vm.handleSend()
    await flushPromises()
    expect(vm.messages[vm.messages.length - 1].messageType).toBe('assistant')

    vi.mocked(sseService.abort).mockClear()
    wrapper.findComponent(ChatInput).vm.$emit('stopGeneration')
    await nextTick()

    expect(sseService.abort).toHaveBeenCalled()
    expect(vm.messages[vm.messages.length - 1].stopped).toBe(true)
    wrapper.unmount()
  })

  it('ChatPage 将 stopButtonVisible 接线透传到 ChatInput（短流终态后窗口内仍渲染 chat-stop）', async () => {
    const wrapper = await mountChat(Promise.resolve({ data: DETAIL_RESPONSE }))
    await flushPromises()
    const vm = wrapper.findComponent(ChatPage).vm as unknown as {
      inputMessage: string
      handleSend: () => Promise<void>
    }

    vm.inputMessage = '短流问题'
    await vm.handleSend()
    await flushPromises()
    const input = wrapper.findComponent(ChatInput)
    expect(input.props('isLoading')).toBe(true)
    expect(input.props('showStopButton')).toBe(true)

    sseHandlers['message']!({
      type: 'message',
      content: '完整回答',
      conversationId: 'conv-1',
      messageId: 'm-short',
    })
    await nextTick()

    // 终态后 isLoading 回落，但最短可见窗口内 ChatInput 仍须收到 showStopButton=true
    expect(input.props('isLoading')).toBe(false)
    expect(input.props('showStopButton')).toBe(true)
    expect(wrapper.find('[data-testid="chat-stop"]').exists()).toBe(true)
    wrapper.unmount()
  })
})

describe('E7 · useChatSend 停止生成落标记', () => {
  let messages!: Ref<ChatMessage[]>
  let attachedFiles!: Ref<Array<{ name: string; status: string; id?: string }>>
  let isLoading!: Ref<boolean>
  let sseStatus!: Ref<string>
  let chatError!: Ref<string>
  let stop!: () => void
  let send!: (text: string) => Promise<void>
  let wrapper!: VueWrapper

  const Host = defineComponent({
    setup() {
      messages = ref<ChatMessage[]>([])
      isLoading = ref(false)
      attachedFiles = ref<Array<{ name: string; status: string; id?: string }>>([])
      const attachedFileIds = ref<string[]>([])
      const isRetrieving = ref(false)
      sseStatus = ref('disconnected')
      const useSSE = ref(true)
      const useStream = ref(true)
      const api = useChatSend(
        messages, attachedFiles as never, attachedFileIds,
        () => {}, async () => {},
        isLoading, isRetrieving, sseStatus, useSSE, useStream,
      )
      chatError = api.chatError
      send = (text: string) => api.handleSSESend(text)
      stop = api.stopGeneration
      return () => h('div')
    },
  })

  beforeEach(() => {
    setActivePinia(createPinia())
    vi.mocked(sseService.post).mockReset()
    vi.mocked(sseService.post).mockResolvedValue(true)
    messageSpies.error.mockClear()
    for (const k of Object.keys(sseHandlers)) delete sseHandlers[k]
    wrapper = mount(Host, { global: { plugins: [i18n] } })
  })

  afterEach(() => {
    wrapper.unmount()
    vi.mocked(sseService.abort).mockClear()
  })

  it('生成中停止：最后一条 assistant 消息 stopped=true，SSE 被中止', async () => {
    await send('测试问题')
    await nextTick()
    expect(isLoading.value).toBe(true)

    stop()

    expect(isLoading.value).toBe(false)
    expect(sseService.abort).toHaveBeenCalled()
    const last = messages.value[messages.value.length - 1]
    expect(last.messageType).toBe('assistant')
    expect(last.stopped).toBe(true)
  })

  it('R1 回归：stopGeneration 中止普通 SSE 流后 sseService.post 返回 false，不误报 SEND_FAILED 或恢复附件', async () => {
    let resolvePost!: (ok: boolean) => void
    vi.mocked(sseService.post).mockReturnValueOnce(new Promise<boolean>((resolve) => {
      resolvePost = resolve
    }))
    attachedFiles.value = [{ name: 'a.pdf', status: 'done', id: 'f1' }]

    const sendPromise = send('带附件提问')
    await nextTick()
    expect(isLoading.value).toBe(true)
    expect(attachedFiles.value).toEqual([])

    stop()
    resolvePost(false)
    await sendPromise
    await flushPromises()

    expect(chatError.value).toBe('')
    expect(sseStatus.value).toBe('idle')
    expect(attachedFiles.value).toEqual([])
    expect(messageSpies.error).not.toHaveBeenCalled()
    const last = messages.value[messages.value.length - 1]
    expect(last.messageType).toBe('assistant')
    expect(last.stopped).toBe(true)
  })

  it('R1 回归：被新请求 #2 取代的旧请求 #1 返回 false，不污染请求 #2 状态', async () => {
    let resolvePost1!: (ok: boolean) => void
    let resolvePost2!: (ok: boolean) => void
    vi.mocked(sseService.post)
      .mockReturnValueOnce(new Promise<boolean>((resolve) => { resolvePost1 = resolve }))
      .mockReturnValueOnce(new Promise<boolean>((resolve) => { resolvePost2 = resolve }))

    const req1 = send('旧问题')
    await nextTick()
    const req2 = send('新问题')
    await nextTick()

    resolvePost1(false)
    await req1
    await flushPromises()

    expect(isLoading.value).toBe(true)
    expect(sseStatus.value).not.toBe('error')
    expect(chatError.value).toBe('')
    expect(messageSpies.error).not.toHaveBeenCalled()

    resolvePost2(true)
    await req2
  })

  it('未处于生成态时停止：不给历史消息打标（避免误标）', async () => {
    messages.value = [
      { id: 'h1', content: '历史', messageType: 'assistant', conversationId: 1 },
    ]
    stop()
    expect(messages.value[0].stopped).toBeUndefined()
  })

  it('流中断（有部分正文）：保留气泡、interrupted=true，并带上服务端 chars', async () => {
    await send('测试问题')
    await nextTick()
    sseHandlers['chunk']!({ content: '部分回答正文' })
    sseHandlers['error']!({
      code: 'LLM_STREAM_INTERRUPTED',
      content: '回答生成中断，已生成的部分内容未保存；请重试',
      partial_chars: 6,
    })
    await nextTick()

    const last = messages.value[messages.value.length - 1]
    expect(last.messageType).toBe('assistant')
    expect(last.content).toBe('部分回答正文')
    expect(last.interrupted).toBe(true)
    expect(last.interruptedChars).toBe(6)
    expect(messageSpies.error).toHaveBeenCalled()
  })

  it('流中断（无任何正文）：移除空 assistant 占位，不留下空回答', async () => {
    await send('测试问题')
    await nextTick()
    sseHandlers['error']!({
      code: 'LLM_STREAM_INTERRUPTED',
      content: '回答生成中断，已生成的部分内容未保存；请重试',
      partial_chars: 0,
    })
    await nextTick()

    expect(messages.value.some(m => m.messageType === 'assistant')).toBe(false)
  })

  it('降级 warning：给当前 assistant 消息打 degraded 标记', async () => {
    await send('测试问题')
    await nextTick()
    sseHandlers['warning']!({
      content: '检索能力部分降级（重排或部分召回路径未生效），回答可能不完整',
      degradation: { rerank: { status: 'degraded', path: 'noop', reason: 'all_rerank_paths_failed' } },
    })
    await nextTick()

    const last = messages.value[messages.value.length - 1]
    expect(last.messageType).toBe('assistant')
    expect(last.degraded).toBe(true)
  })
})

describe('Phase 1B · ChatPage 知识库选择透传与切组织竞态丢弃（M8a & C2）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    for (const k of Object.keys(sseHandlers)) delete sseHandlers[k]
    localStorage.setItem('docmind_token', 'tok')
  })

  it('页面选定知识库后透传给 sseService.post；快速切组织清选择并丢弃乱序旧组织响应', async () => {
    const mockedListKBs = vi.mocked(listKnowledgeBases)
    let resolveOrg1!: (value: unknown) => void
    let resolveOrg2!: (value: unknown) => void
    let callIdx = 0
    mockedListKBs.mockImplementation(() => {
      callIdx += 1
      if (callIdx === 1) {
        return new Promise((resolve) => { resolveOrg1 = resolve }) as never
      }
      if (callIdx === 2) {
        return new Promise((resolve) => { resolveOrg2 = resolve }) as never
      }
      return Promise.resolve({ data: [] }) as never
    })

    vi.mocked(getConversationMessages).mockResolvedValue({
      data: {
        success: true,
        data: { id: 'conv-1', title: '测试', messages: [], created_at: '', updated_at: '' },
      },
    } as never)

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/chat', name: 'Chat', component: { template: '<div />' } },
        { path: '/login', name: 'Login', component: { template: '<div />' } },
      ],
    })
    await router.push('/chat')
    await router.isReady()

    const pinia = createPinia()
    setActivePinia(pinia)
    const userStore = useUserStore()
    userStore.token = 'tok'
    userStore.userInfo = { id: 1, username: 'u', organization_id: 1 } as never

    const ChatHeaderStub = defineComponent({
      name: 'ChatHeader',
      props: {
        knowledgeBases: { type: Array, default: () => [] },
        selectedKnowledgeBaseId: { type: String, default: null },
      },
      emits: ['update:selectedKnowledgeBaseId'],
      setup(props) {
        return () =>
          h('div', {
            'data-testid': 'header-kb-count',
            'data-selected': props.selectedKnowledgeBaseId ?? '',
            'data-ids': (props.knowledgeBases as Array<{ id: string }>).map((k) => k.id).join(','),
          })
      },
    })

    const Host = defineComponent({
      render: () => h(NDialogProvider, null, { default: () => h(ChatPage) }),
    })
    const wrapper = mount(Host, {
      global: {
        plugins: [naive, pinia, router, i18n],
        components: { DynamicScroller, DynamicScrollerItem },
        stubs: {
          ChatSidebar: true,
          ChatHeader: ChatHeaderStub,
          DocumentPreviewModal: true,
          DebugPanel: true,
          Markdown: MarkdownStub,
          PlanTree: true,
          ReflectionBanner: true,
          RetryHintLine: true,
          RunReportBlock: true,
        },
      },
    })
    await flushPromises()
    expect(mockedListKBs).toHaveBeenCalledTimes(1)

    // 快速切到组织 2（此时组织 1 请求仍在飞）
    userStore.userInfo = { id: 1, username: 'u', organization_id: 2 } as never
    await nextTick()
    expect(mockedListKBs).toHaveBeenCalledTimes(2)

    // 组织 2 先返回
    resolveOrg2({ data: [{ id: 'kb-org2', organization_id: 2, name: '二号库', created_at: '' }] })
    await flushPromises()
    expect(wrapper.find('[data-testid="header-kb-count"]').attributes('data-ids')).toBe('kb-org2')

    // 组织 1 乱序晚到：必须被丢弃，不得覆盖组织 2 列表
    resolveOrg1({ data: [{ id: 'kb-org1-stale', organization_id: 1, name: '旧库', created_at: '' }] })
    await flushPromises()
    expect(wrapper.find('[data-testid="header-kb-count"]').attributes('data-ids')).toBe('kb-org2')

    // 选中组织 2 的知识库并发送，断言透传给 sseService.post
    wrapper.findComponent(ChatHeaderStub).vm.$emit('update:selectedKnowledgeBaseId', 'kb-org2')
    await nextTick()
    const vm = wrapper.findComponent(ChatPage).vm as unknown as {
      inputMessage: string
      handleSend: () => Promise<void>
    }
    vm.inputMessage = '查组织二库'
    await vm.handleSend()
    await flushPromises()

    expect(sseService.post).toHaveBeenCalledTimes(1)
    expect((vi.mocked(sseService.post).mock.calls[0][1] as Record<string, unknown>).knowledgeBaseId).toBe('kb-org2')

    // 再次切回组织 3：选中项必须同步清空
    userStore.userInfo = { id: 1, username: 'u', organization_id: 3 } as never
    await nextTick()
    expect(wrapper.find('[data-testid="header-kb-count"]').attributes('data-selected')).toBe('')
    expect(wrapper.find('[data-testid="header-kb-count"]').attributes('data-ids')).toBe('')
    wrapper.unmount()
  })
})
