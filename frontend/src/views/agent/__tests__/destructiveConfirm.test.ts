/**
 * E2 · Agent 页破坏性操作二次确认判别用例（清空当前会话 / 删除当前会话）。
 *
 * 验收口径（E2 五处破坏性操作之二、三）：
 *  - 「清空」：未确认 → 不调 agentStore.clearMessages，消息保持；确认后才清空；
 *  - 「删除会话」：未确认 → 不调 agentApi.deleteSession，会话列表保持；确认后才删除；
 *  - 两处均经 Naive UI dialog.warning 弹出，清空文案写明范围（当前会话）。
 *
 * 变异点：去掉确认（直接清空 / 直接删）→ 对应用例红；
 * handleSend 调 clearMessages / 无会话漏传或未裁剪清洗 history / 持久会话仍传 client history /
 * 删除当前会话未清空消息 / 第二轮未重置 task 状态 → Phase 1B 用例红。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createI18n } from 'vue-i18n'
import { NMessageProvider, NSpin, NButton, NTooltip, NIcon } from 'naive-ui'
import { createPinia, setActivePinia } from 'pinia'

import AgentView from '../index.vue'
import { agentApi } from '@/api/agent'
import { useAgentStore } from '@/stores/agent'
import zh from '@/locales/zh'

interface DialogOptions {
  title?: string
  content?: string
  onPositiveClick?: () => unknown
  onNegativeClick?: () => unknown
  onClose?: () => unknown
}

const { dialogState, dialogWarning } = vi.hoisted(() => {
  const state = {
    decision: 'cancel' as 'cancel' | 'confirm',
    calls: [] as DialogOptions[],
  }
  const warning = vi.fn((opts: DialogOptions) => {
    state.calls.push(opts)
    if (state.decision === 'confirm') opts.onPositiveClick?.()
    else opts.onNegativeClick?.()
  })
  return { dialogState: state, dialogWarning: warning }
})

vi.mock('naive-ui', async (importOriginal) => {
  const actual = await importOriginal<typeof import('naive-ui')>()
  return {
    ...actual,
    useDialog: () => ({ warning: dialogWarning, info: vi.fn() }),
  }
})

vi.mock('@/api/agent', () => ({
  agentApi: {
    listTools: vi.fn().mockResolvedValue({ data: { success: true, data: [], total: 0 } }),
    listSessions: vi.fn().mockResolvedValue({ data: { success: true, data: { sessions: [], total: 0, page: 1, page_size: 20 } } }),
    getConfig: vi.fn().mockResolvedValue({ data: { success: true, data: {} } }),
    chat: vi.fn(),
    getSession: vi.fn().mockResolvedValue({ data: { success: true, data: null } }),
    deleteSession: vi.fn().mockResolvedValue({}),
    createSession: vi.fn().mockResolvedValue({ data: { success: true, data: null } }),
    updateConfig: vi.fn().mockResolvedValue({}),
    submitFeedback: vi.fn().mockResolvedValue({}),
  },
}))

const mockedDeleteSession = vi.mocked(agentApi.deleteSession)

const Host = defineComponent({
  render: () => h(NMessageProvider, null, { default: () => h(AgentView) }),
})

const stubs = {
  PlanTree: true,
  ThinkingStream: true,
  ToolCallCard: true,
  ReflectionBanner: true,
  AgentConfigPanel: true,
  SessionSelector: true,
  AgentInput: true,
  Markdown: true,
  RecentTaskList: true,
  ReplayTimeline: true,
  NSpin: true,
  NButton: true,
  NTooltip: true,
  NIcon: true,
}

const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh } })

const SESSION = {
  id: 's1',
  title: '测试会话',
  message_count: 2,
  created_at: '2026-10-18T10:00:00',
  updated_at: '2026-10-18T10:05:00',
}

function seedPinia() {
  const pinia = createPinia()
  setActivePinia(pinia)
  const store = useAgentStore()
  store.addMessage({
    role: 'assistant',
    content: '旧消息',
    events: [],
    loading: false,
    currentTool: '',
    thinkingText: '',
    planSteps: [],
    planId: '',
    progress: 0,
  } as never)
  return { pinia, store }
}

async function mountView(pinia: ReturnType<typeof createPinia>) {
  const wrapper = mount(Host, {
    global: {
      plugins: [pinia, i18n],
      components: { NSpin, NButton, NTooltip, NIcon },
      stubs,
    },
  })
  await flushPromises()
  return wrapper
}

beforeEach(() => {
  vi.clearAllMocks()
  dialogState.decision = 'cancel'
  dialogState.calls.length = 0
  dialogWarning.mockClear()
  mockedDeleteSession.mockResolvedValue({} as never)
})

describe('Agent 页 · 破坏性操作二次确认（E2）', () => {
  it('负相（取消）：「清空」不调 clearMessages，消息保持', async () => {
    const { pinia, store } = seedPinia()
    const clearSpy = vi.spyOn(store, 'clearMessages')
    const wrapper = await mountView(pinia)

    dialogState.decision = 'cancel'
    const clearBtn = wrapper.findAll('button').find((b) => b.text() === '清空')
    expect(clearBtn, '未找到「清空」按钮').toBeTruthy()
    await clearBtn!.trigger('click')
    await flushPromises()

    expect(dialogWarning).toHaveBeenCalledTimes(1)
    expect(clearSpy).not.toHaveBeenCalled()
    expect(store.messages.length).toBe(1)
  })

  it('正相（确认）：「清空」文案写明当前会话范围，确认后清空消息', async () => {
    const { pinia, store } = seedPinia()
    const wrapper = await mountView(pinia)

    dialogState.decision = 'confirm'
    const clearBtn = wrapper.findAll('button').find((b) => b.text() === '清空')
    await clearBtn!.trigger('click')
    await flushPromises()

    expect(dialogWarning).toHaveBeenCalledTimes(1)
    expect(String(dialogState.calls[0]?.content)).toContain('当前会话')
    expect(store.messages.length).toBe(0)
  })

  it('负相（取消）：删除会话不调接口，会话列表不变', async () => {
    const { pinia, store } = seedPinia()
    const wrapper = await mountView(pinia)
    // 初始化加载会重写 sessions——在挂载完成后再种入待删会话
    store.setSessions([{ ...SESSION }] as never)
    const vm = wrapper.findComponent(AgentView).vm as unknown as {
      handleSessionDelete: (id: string) => Promise<void>
    }

    dialogState.decision = 'cancel'
    await vm.handleSessionDelete('s1')
    await flushPromises()

    expect(dialogWarning).toHaveBeenCalledTimes(1)
    expect(mockedDeleteSession).not.toHaveBeenCalled()
    expect(store.sessions.map((s) => s.id)).toEqual(['s1'])
  })

  it('正相（确认）：删除当前激活会话调用接口、移出列表并清空消息', async () => {
    const { pinia, store } = seedPinia()
    const wrapper = await mountView(pinia)
    // 初始化加载会重写 sessions——在挂载完成后再种入待删会话并设为当前会话
    store.setSessions([{ ...SESSION }] as never)
    store.setCurrentSession('s1')
    expect(store.messages).toHaveLength(1)
    const vm = wrapper.findComponent(AgentView).vm as unknown as {
      handleSessionDelete: (id: string) => Promise<void>
    }

    dialogState.decision = 'confirm'
    await vm.handleSessionDelete('s1')
    await flushPromises()

    expect(dialogWarning).toHaveBeenCalledTimes(1)
    expect(mockedDeleteSession).toHaveBeenCalledWith('s1')
    expect(store.sessions).toHaveLength(0)
    expect(store.currentSessionId).toBeNull()
    expect(store.messages).toHaveLength(0)
  })
})

describe('Agent 页 · 多轮发送不清空上下文（Phase 1B）', () => {
  /** 变异点：handleSend 调 clearMessages / 漏传或未裁剪清洗 history / 持久会话仍传 history / 未重置 task 状态 → 本组断言红。 */
  it('首轮不传 history；第二轮保留气泡、重置 task 状态并随请求上送首轮历史', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const store = useAgentStore()
    const mockedChat = vi.mocked(agentApi.chat)
    mockedChat.mockImplementationOnce(async (_q, onEvent) => {
      onEvent({ type: 'chunk', content: '本轮回答' } as never)
      onEvent({ type: 'done', content: '', task_state: 'completed' } as never)
      return { abort: vi.fn() }
    })

    const wrapper = await mountView(pinia)
    const vm = wrapper.findComponent(AgentView).vm as unknown as {
      handleSend: (query: string) => Promise<void>
    }
    const clearSpy = vi.spyOn(store, 'clearMessages')

    await vm.handleSend('第一轮问题')
    await flushPromises()
    expect(store.messages.map((m) => m.role)).toEqual(['user', 'assistant'])
    expect(store.messages[1].content).toBe('本轮回答')
    const firstCallOpts = mockedChat.mock.calls[0][2] as { history?: unknown }
    expect(firstCallOpts?.history).toBeUndefined()

    // I2：人为写入上轮残留任务状态，第二轮发送时必须重置（但保留消息气泡）
    store.planSteps = [{ id: 'p1', description: '旧步骤', status: 'completed' } as never]
    store.planId = 'plan-old'
    store.overallProgress = 0.8
    store.isThinking = true
    store.currentToolName = 'old_tool'

    let snapshotInTurn2: {
      planStepsLen: number
      planId: string
      overallProgress: number
      isThinking: boolean
      currentToolName: string
    } | null = null
    mockedChat.mockImplementationOnce(async (_q, onEvent) => {
      snapshotInTurn2 = {
        planStepsLen: store.planSteps.length,
        planId: store.planId,
        overallProgress: store.overallProgress,
        isThinking: store.isThinking,
        currentToolName: store.currentToolName,
      }
      onEvent({ type: 'chunk', content: '第二轮补充回答' } as never)
      onEvent({ type: 'done', content: '', task_state: 'completed' } as never)
      return { abort: vi.fn() }
    })

    await vm.handleSend('继续分析第二轮')
    await flushPromises()

    expect(clearSpy).not.toHaveBeenCalled()
    expect(snapshotInTurn2).toEqual({
      planStepsLen: 0,
      planId: '',
      overallProgress: 0,
      isThinking: false,
      currentToolName: '',
    })
    expect(store.messages.map((m) => m.role)).toEqual(['user', 'assistant', 'user', 'assistant'])
    expect(store.messages[0].content).toBe('第一轮问题')
    expect(store.messages[2].content).toBe('继续分析第二轮')
    expect(store.messages[3].content).toBe('第二轮补充回答')

    const secondCallOpts = mockedChat.mock.calls[1][2] as { history?: Array<{ role: string; content: string }> }
    expect(secondCallOpts?.history).toEqual([
      { role: 'user', content: '第一轮问题' },
      { role: 'assistant', content: '本轮回答' },
    ])
  })

  it('M9 & C3：无会话历史清洗掉空白/命令/错误/取消/孤儿消息并截断至最近 20 条；持久会话不传 client history', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const store = useAgentStore()
    const mockedChat = vi.mocked(agentApi.chat)
    mockedChat.mockImplementation(async (_q, onEvent) => {
      onEvent({ type: 'chunk', content: 'ok' } as never)
      onEvent({ type: 'done', content: '', task_state: 'completed' } as never)
      return { abort: vi.fn() }
    })

    const wrapper = await mountView(pinia)
    const vm = wrapper.findComponent(AgentView).vm as unknown as {
      handleSend: (query: string) => Promise<void>
    }

    // 注入 12 轮干净配对（u-0/a-0 .. u-11/a-11）并在中间混入各类脏消息
    for (let i = 0; i < 12; i += 1) {
      store.addMessage({ role: 'user', content: `u-${i}`, events: [] } as never)
      store.addMessage({ role: 'assistant', content: `a-${i}`, events: [], loading: false } as never)
      if (i === 5) {
        store.addMessage({ role: 'user', content: '   ', events: [] } as never)
        store.addMessage({ role: 'assistant', content: 'blank-reply', events: [], loading: false } as never)
        store.addMessage({ role: 'user', content: '/status', events: [] } as never)
        store.addMessage({ role: 'assistant', content: 'cmd-reply', events: [], loading: false } as never)
        store.addMessage({ role: 'user', content: 'err-q', events: [] } as never)
        store.addMessage({ role: 'assistant', content: 'err-a', events: [{ type: 'error', content: 'boom' }], loading: false } as never)
        store.addMessage({ role: 'user', content: 'cancel-q', events: [] } as never)
        store.addMessage({ role: 'assistant', content: 'cancel-a', events: [{ type: 'run_cancelled', content: '' }], loading: false } as never)
        store.addMessage({ role: 'user', content: 'stopped-q', events: [] } as never)
        store.addMessage({ role: 'assistant', content: 'stopped-a', events: [], loading: false, clientTerminal: 'stopped' } as never)
        store.addMessage({ role: 'user', content: 'orphan-q', events: [] } as never)
      }
    }

    await vm.handleSend('最新一轮')
    await flushPromises()

    const sessionlessOpts = mockedChat.mock.calls[0][2] as { history?: Array<{ role: string; content: string }> }
    const expected: Array<{ role: string; content: string }> = []
    for (let i = 2; i < 12; i += 1) {
      expected.push({ role: 'user', content: `u-${i}` }, { role: 'assistant', content: `a-${i}` })
    }
    expect(sessionlessOpts?.history).toHaveLength(20)
    expect(sessionlessOpts?.history).toEqual(expected)

    // 持久会话：由后端 DB 历史为准，前端必须省略 client history
    store.setCurrentSession('s1')
    await vm.handleSend('持久会话提问')
    await flushPromises()
    const persistedOpts = mockedChat.mock.calls[1][2] as { history?: unknown }
    expect(persistedOpts?.history).toBeUndefined()
  })
})
