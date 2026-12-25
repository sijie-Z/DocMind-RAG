/**
 * issue #508（方案 B）· Chat 深度分析入口强制跳 /agent 的判别测试。
 *
 * 原文件（B2/D3）钉的是「快速问答 / 深度分析」二选一开关 + 即使 WS 也强制
 * SSE 走 useAgent。方案 B 后契约反转：
 *  1) Chat 不再有深度分析模式开关；入口文案为「前往 Agent 工作台（支持审批/回放）」，
 *     点击只发出 openAgentWorkbench（由页面 router.push('/agent')）；
 *  2) 发送链路不再携带 useAgent，普通 RAG 的传输开关（SSE/WS）恢复为用户选择；
 *  3) Agent 模式相关的旧控件（agent-mode-control / mode-switch）不复存在。
 *
 * 变异点：恢复 hover trigger / 仅看文本启用发送 / 混合 uploading 仍允许发送 /
 * isLoading 时不禁用 / 漏传 knowledgeBaseId / ChatHeader 空列表仍渲染或清空未 emit null → 对应用例红。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { defineComponent, h, ref, type Ref } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createI18n } from 'vue-i18n'
import ChatInput from '../components/ChatInput.vue'
import { useChatSend } from '../composables/useChatSend'
import zh from '@/locales/zh'
import type { ChatMessage } from '@/types/chat'

const { messageSpies, ssePost, wsSend } = vi.hoisted(() => ({
  messageSpies: { error: vi.fn(), info: vi.fn(), success: vi.fn(), warning: vi.fn() },
  ssePost: vi.fn().mockResolvedValue(true),
  wsSend: vi.fn(() => true),
}))

vi.mock('@/utils/message', () => ({
  useDedupedMessage: () => messageSpies,
}))

vi.mock('@/utils/sseService', () => ({
  sseService: {
    on: vi.fn(),
    off: vi.fn(),
    post: ssePost,
    abort: vi.fn(),
  },
}))

vi.mock('@/utils/websocket', () => ({
  wsService: {
    isConnected: vi.fn(() => true),
    send: wsSend,
    sendStop: vi.fn(),
  },
}))

const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh } })

const NButtonStub = defineComponent({
  name: 'NButton',
  props: {
    disabled: { type: Boolean, default: false },
    loading: { type: Boolean, default: false },
  },
  emits: ['click'],
  setup(props, { slots, emit, attrs }) {
    return () =>
      h(
        'button',
        {
          ...attrs,
          type: 'button',
          disabled: props.disabled,
          onClick: () => emit('click'),
        },
        [slots.icon?.(), slots.default?.()],
      )
  },
})

const PopoverStub = defineComponent({
  name: 'NPopover',
  props: {
    trigger: { type: String, default: undefined },
  },
  setup(props, { slots }) {
    return () =>
      h(
        'span',
        props.trigger ? { 'data-popover-trigger': props.trigger } : {},
        [slots.trigger?.(), slots.default?.()],
      )
  },
})

const PassthroughStub = defineComponent({
  name: 'Passthrough',
  setup(_props, { slots }) {
    return () => h('span', [slots.trigger?.(), slots.default?.()])
  },
})

function mountInput(
  status = 'connected',
  statusText = '已连接',
  overrides: Record<string, unknown> = {},
) {
  const wrapper = mount(ChatInput, {
    props: {
      isLoading: false,
      attachedFiles: [],
      attachedFileIds: [],
      connectionStatus: status,
      connectionStatusText: statusText,
      inputMessage: '请分析这份财报',
      strictMode: false,
      privacyMode: true,
      useSSE: true,
      useStream: true,
      ...overrides,
    },
    global: {
      plugins: [i18n],
      stubs: {
        Button: NButtonStub,
        Input: PassthroughStub,
        Tooltip: PassthroughStub,
        Popover: PopoverStub,
        Switch: PassthroughStub,
        Icon: true,
      },
    },
  })
  return wrapper
}

describe('issue #508 · Chat 深度分析入口（前往 Agent 工作台）', () => {
  it('入口文案为「前往 Agent 工作台（支持审批/回放）」', () => {
    const wrapper = mountInput()
    const entry = wrapper.find('[data-testid="agent-workbench-entry"]')
    expect(entry.exists()).toBe(true)
    expect(entry.text()).toContain('前往 Agent 工作台（支持审批/回放）')
    expect(entry.attributes('data-agent')).toBeUndefined()
  })

  it('点击入口只发出 openAgentWorkbench（导航由页面负责，UI 不再切 Agent 模式）', async () => {
    const wrapper = mountInput()
    await wrapper.find('[data-testid="agent-workbench-entry"]').trigger('click')
    expect(wrapper.emitted('openAgentWorkbench')).toHaveLength(1)
    expect(wrapper.find('[data-testid="agent-mode-control"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="agent-mode-switch"]').exists()).toBe(false)
    expect(wrapper.find('.chat-mode-switch').exists()).toBe(false)
  })
})

describe('issue #508 · Chat 发送链路不再有 Agent 分支', () => {
  beforeEach(() => {
    messageSpies.error.mockClear()
    ssePost.mockClear()
    wsSend.mockClear()
  })

  const mountHost = (
    useSSERef: Ref<boolean>,
    selectedKnowledgeBaseId?: Ref<string | null>,
  ) => {
    setActivePinia(createPinia())
    const Host = defineComponent({
      setup() {
        const messages = ref<ChatMessage[]>([])
        const attachedFiles = ref([])
        const attachedFileIds = ref<string[]>([])
        const isLoading = ref(false)
        const isRetrieving = ref(false)
        const sseStatus = ref('disconnected')
        const { handleSend, inputMessage } = useChatSend(
          messages,
          attachedFiles,
          attachedFileIds,
          () => {},
          async () => {},
          isLoading,
          isRetrieving,
          sseStatus,
          useSSERef,
          ref(true),
          undefined,
          undefined,
          () => '',
          selectedKnowledgeBaseId,
        )
        inputMessage.value = '分析这个问题'
        return { handleSend }
      },
      render() {
        return h('div')
      },
    })
    return mount(Host, { global: { plugins: [i18n] } })
  }

  it('SSE 传输：请求体不含 useAgent（不再以 useAgent=true 发到 /chat/stream）', async () => {
    const wrapper = mountHost(ref(true))
    await (wrapper.vm as unknown as { handleSend: () => Promise<void> }).handleSend()
    await new Promise((resolve) => setTimeout(resolve, 0))

    expect(ssePost).toHaveBeenCalledTimes(1)
    const [path, payload] = ssePost.mock.calls[0]
    expect(path).toBe('stream')
    expect('useAgent' in (payload as Record<string, unknown>)).toBe(false)
    expect('knowledgeBaseId' in (payload as Record<string, unknown>)).toBe(false)
  })

  it('WS 传输：尊重用户选择走 WebSocket（不再被旧 Agent 分支强制拉回 SSE）', async () => {
    const wrapper = mountHost(ref(false))
    await (wrapper.vm as unknown as { handleSend: () => Promise<void> }).handleSend()
    await new Promise((resolve) => setTimeout(resolve, 0))

    expect(wsSend).toHaveBeenCalledTimes(1)
    expect(ssePost).not.toHaveBeenCalled()
  })

  it('Phase 1B: 选定知识库后 SSE 与 WS 发送均透传 knowledgeBaseId', async () => {
    const sseWrapper = mountHost(ref(true), ref('kb-legal'))
    await (sseWrapper.vm as unknown as { handleSend: () => Promise<void> }).handleSend()
    await new Promise((resolve) => setTimeout(resolve, 0))
    expect(ssePost).toHaveBeenCalledTimes(1)
    expect((ssePost.mock.calls[0][1] as Record<string, unknown>).knowledgeBaseId).toBe('kb-legal')

    const wsWrapper = mountHost(ref(false), ref('kb-legal'))
    await (wsWrapper.vm as unknown as { handleSend: () => Promise<void> }).handleSend()
    await new Promise((resolve) => setTimeout(resolve, 0))
    expect(wsSend).toHaveBeenCalledTimes(1)
    expect((wsSend.mock.calls[0] as unknown[])[5]).toBe('kb-legal')
  })
})

describe('连接状态徽标语义', () => {
  it('未连接用中性灰，不把初始闲置态渲染成红色告警', () => {
    const chip = mountInput('disconnected', '未连接').find('[data-testid="connection-status"]')
    expect(chip.exists()).toBe(true)
    expect(chip.classes().join(' ')).toContain('text-gray-600')
    expect(chip.classes().join(' ')).not.toContain('text-red-700')
    expect(chip.attributes('role')).toBe('status')
    expect(chip.attributes('aria-live')).toBe('polite')
  })

  it('真正的错误态才用红色告警', () => {
    const chip = mountInput('error', '连接失败').find('[data-testid="connection-status"]')
    expect(chip.classes().join(' ')).toContain('text-red-700')
  })

  it('已连接/连接中分别用绿色与琥珀色', () => {
    const connected = mountInput('connected', '已连接').find('[data-testid="connection-status"]')
    expect(connected.classes().join(' ')).toContain('text-emerald-700')
    expect(connected.text()).toContain('SSE 已连接')
    const connecting = mountInput('connecting', '连接中').find('[data-testid="connection-status"]')
    expect(connecting.classes().join(' ')).toContain('text-amber-700')
  })
})

describe('Phase 1B · ChatInput 可点击性与纯附件发送 + ChatHeader 知识库选择', () => {
  /**
   * 变异点：
   * - 模式开关恢复 trigger="hover" → 第一断言红；
   * - 发送按钮仍仅看 inputMessage.trim() → 纯附件就绪用例红；
   * - ChatHeader 不渲染 chat-kb-select 或不 emit update:selectedKnowledgeBaseId → 顶栏用例红。
   */
  it('三个模式弹窗开关（流式 / 隐私 / SSE）全部改为 trigger="click"', () => {
    const wrapper = mountInput()
    const triggers = wrapper.findAll('[data-popover-trigger]')
    expect(triggers).toHaveLength(3)
    for (const el of triggers) {
      expect(el.attributes('data-popover-trigger')).toBe('click')
    }
  })

  it('无输入文字但附件已就绪（fileId 或 parsedContent）时允许点击发送；上传中/空则仍禁用', () => {
    const withId = mountInput('connected', '已连接', {
      inputMessage: '',
      attachedFileIds: ['doc-1'],
    })
    expect((withId.find('[data-testid="chat-send"]').element as HTMLButtonElement).disabled).toBe(false)

    const withParsed = mountInput('connected', '已连接', {
      inputMessage: '   ',
      attachedFileIds: [],
      attachedFiles: [{ name: 'a.pdf', status: 'done', parsedContent: '合同全文' }],
    })
    expect((withParsed.find('[data-testid="chat-send"]').element as HTMLButtonElement).disabled).toBe(false)

    const uploading = mountInput('connected', '已连接', {
      inputMessage: '',
      attachedFileIds: [],
      attachedFiles: [{ name: 'a.pdf', status: 'uploading' }],
    })
    expect((uploading.find('[data-testid="chat-send"]').element as HTMLButtonElement).disabled).toBe(true)

    const empty = mountInput('connected', '已连接', {
      inputMessage: '',
      attachedFileIds: [],
      attachedFiles: [],
    })
    expect((empty.find('[data-testid="chat-send"]').element as HTMLButtonElement).disabled).toBe(true)

    // NIT #2：isLoading=true 时即使有就绪附件也必须禁用发送
    const loadingWithId = mountInput('connected', '已连接', {
      isLoading: true,
      inputMessage: '',
      attachedFileIds: ['doc-1'],
    })
    expect((loadingWithId.find('[data-testid="chat-send"]').element as HTMLButtonElement).disabled).toBe(true)

    // I4：混合 done + uploading 时必须禁用发送
    const mixedUploading = mountInput('connected', '已连接', {
      inputMessage: '',
      attachedFileIds: ['doc-1'],
      attachedFiles: [
        { name: 'a.pdf', status: 'done', id: 'doc-1' },
        { name: 'b.pdf', status: 'uploading' },
      ],
    })
    expect((mixedUploading.find('[data-testid="chat-send"]').element as HTMLButtonElement).disabled).toBe(true)
  })

  it('I4：useChatSend 纯附件发送（attachedFileIds / fileId）不被空文本拦截并透传 fileIds', async () => {
    ssePost.mockClear()
    setActivePinia(createPinia())
    const Host = defineComponent({
      setup() {
        const messages = ref<ChatMessage[]>([])
        const attachedFiles = ref([
          { name: 'legacy.pdf', status: 'done' as const, fileId: 'doc-legacy' },
        ])
        const attachedFileIds = ref<string[]>(['doc-extra'])
        const { handleSend, inputMessage } = useChatSend(
          messages,
          attachedFiles as never,
          attachedFileIds,
          () => {},
          async () => {},
          ref(false),
          ref(false),
          ref('connected'),
          ref(true),
          ref(true),
        )
        inputMessage.value = '   '
        return { handleSend }
      },
      render() {
        return h('div')
      },
    })
    const wrapper = mount(Host, { global: { plugins: [i18n] } })
    await (wrapper.vm as unknown as { handleSend: () => Promise<void> }).handleSend()
    await new Promise((resolve) => setTimeout(resolve, 0))

    expect(ssePost).toHaveBeenCalledTimes(1)
    const [, payload] = ssePost.mock.calls[0]
    expect((payload as { fileIds?: string[] }).fileIds).toEqual(['doc-legacy', 'doc-extra'])
  })

  it('ChatHeader 传入知识库列表时渲染 chat-kb-select，清空 emit null；空列表隐藏选择器', async () => {
    const ChatHeader = (await import('../components/ChatHeader.vue')).default
    const SelectStub = defineComponent({
      name: 'NSelect',
      props: {
        value: { type: String, default: null },
        options: { type: Array, default: () => [] },
      },
      emits: ['update:value'],
      setup(props, { emit, attrs }) {
        return () =>
          h(
            'select',
            {
              ...attrs,
              value: props.value ?? '',
              onChange: (e: Event) => emit('update:value', (e.target as HTMLSelectElement).value || null),
            },
            [
              h('option', { value: '' }, ''),
              ...(props.options as Array<{ label?: string; value?: string }>).map((opt) =>
                h('option', { value: opt.value ?? '' }, opt.label ?? ''),
              ),
            ],
          )
      },
    })
    const wrapper = mount(ChatHeader, {
      props: {
        sidebarOpen: false,
        title: 'DocMind',
        hasConversation: false,
        isBoundMode: false,
        debugEnabled: false,
        knowledgeBases: [
          {
            id: 'kb-1',
            organization_id: 1,
            name: '合同库',
            created_at: '2026-01-01T00:00:00Z',
          },
        ],
        selectedKnowledgeBaseId: null,
      },
      global: {
        plugins: [i18n],
        stubs: {
          Select: SelectStub,
          Button: NButtonStub,
          Tag: PassthroughStub,
          Tooltip: PassthroughStub,
          Icon: true,
          DocMindMark: true,
        },
      },
    })

    const select = wrapper.find('[data-testid="chat-kb-select"]')
    expect(select.exists()).toBe(true)
    await select.setValue('kb-1')
    await select.setValue('')
    expect(wrapper.emitted('update:selectedKnowledgeBaseId')).toEqual([['kb-1'], [null]])

    // NIT #3：空列表隐藏选择器
    const emptyHeader = mount(ChatHeader, {
      props: {
        sidebarOpen: false,
        title: 'DocMind',
        hasConversation: false,
        isBoundMode: false,
        debugEnabled: false,
        knowledgeBases: [],
        selectedKnowledgeBaseId: null,
      },
      global: {
        plugins: [i18n],
        stubs: {
          Select: SelectStub,
          Button: NButtonStub,
          Tag: PassthroughStub,
          Tooltip: PassthroughStub,
          Icon: true,
          DocMindMark: true,
        },
      },
    })
    expect(emptyHeader.find('[data-testid="chat-kb-select"]').exists()).toBe(false)
  })
})
