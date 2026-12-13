/**
 * 批次七十二 · 工作流触发器面板。
 *
 * 覆盖：列表（计划 + Webhook）、空态、错误态与重试、创建 Webhook 的一次性凭据、
 * 启用开关走 PATCH、测试触发解析 JSON 并调用 API、403 语义透出。
 *
 * 变异点：
 *  - 一次性凭据只放进 warning alert，不进列表卡片（把 token 塞回列表 → 用例红）；
 *  - 启用开关不调 PATCH（只改本地状态 → 用例红）；
 *  - 测试触发不解析 JSON（直接传原始字符串 → 用例红）。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, nextTick } from 'vue'
import naive, { NMessageProvider, NDialogProvider, NSwitch } from 'naive-ui'
import { createI18n } from 'vue-i18n'

vi.mock('@/api/workflowTrigger', () => ({
  getWorkflowTriggers: vi.fn(),
  getWorkflowTrigger: vi.fn(),
  createWorkflowTrigger: vi.fn(),
  updateWorkflowTrigger: vi.fn(),
  deleteWorkflowTrigger: vi.fn(),
  rotateWorkflowTrigger: vi.fn(),
  testFireWorkflowTrigger: vi.fn(),
  getWorkflowTriggerRuns: vi.fn(),
}))

import zh from '@/locales/zh'
import WorkflowTriggerPanel from '../components/WorkflowTriggerPanel.vue'
import {
  createWorkflowTrigger,
  deleteWorkflowTrigger,
  getWorkflowTriggerRuns,
  getWorkflowTriggers,
  rotateWorkflowTrigger,
  updateWorkflowTrigger,
  testFireWorkflowTrigger,
  type WorkflowTrigger,
  type WorkflowTriggerRun,
} from '@/api/workflowTrigger'

const i18n = createI18n({
  legacy: false,
  locale: 'zh',
  missingWarn: false,
  fallbackWarn: false,
  messages: { zh },
})

const SCHEDULE_TRIGGER: WorkflowTrigger = {
  id: 10,
  workflow_id: 1,
  type: 'schedule',
  trigger_type: 'schedule',
  cron: '0 9 * * *',
  timezone: 'Asia/Shanghai',
  enabled: true,
  workflow_version_id: null,
  version_number: null,
  input_mapping: null,
  next_run_at: '2026-12-13T01:00:00',
  last_run_at: '2026-12-12T01:00:00',
  last_status: 'success',
  webhook_token_hint: null,
  has_webhook_secret: false,
  created_by: 1,
  created_at: '2026-12-01T00:00:00',
  updated_at: '2026-12-01T00:00:00',
}

const WEBHOOK_TRIGGER: WorkflowTrigger = {
  ...SCHEDULE_TRIGGER,
  id: 11,
  type: 'webhook',
  trigger_type: 'webhook',
  cron: null,
  timezone: 'UTC',
  next_run_at: null,
  last_run_at: null,
  last_status: null,
  webhook_token_hint: 'wh_tok…1234',
  has_webhook_secret: true,
}

// 低熵假值（gitleaks generic-api-key 不命中；仅用于断言一次展示逻辑）。
const TOKEN = 'test-token-test-token'
const SECRET = 'test-secret-test-secret'

const resp = (payload: unknown) => ({ data: { success: true, data: payload } }) as never

const RUN: WorkflowTriggerRun = {
  id: 3,
  trigger_id: 10,
  execution_id: 88,
  status: 'success',
  scheduled_for: '2026-12-12T01:00:00',
  attempts: 1,
  is_test: true,
  error: null,
  started_at: '2026-12-12T01:00:01',
  finished_at: '2026-12-12T01:00:05',
  created_at: '2026-12-12T01:00:00',
}

/** Click a button by its visible label inside the teleported confirmation dialog. */
async function clickDialogButton(label: string) {
  await flushPromises()
  const buttons = Array.from(
    document.body.querySelectorAll('.n-dialog__action button'),
  ) as HTMLButtonElement[]
  const target = buttons.find((button) => button.textContent?.includes(label))
  expect(target, `dialog button "${label}" should exist`).toBeTruthy()
  target!.click()
  await flushPromises()
}

afterEach(() => {
  // Dialogs/messages/modals teleport into body; clear them between tests.
  document.body.innerHTML = ''
})

const Host = defineComponent({
  setup() {
    return () =>
      h(NMessageProvider, null, {
        default: () =>
          h(NDialogProvider, null, {
            default: () =>
              h(WorkflowTriggerPanel, { workflowId: 1, workflowName: '流程A' }),
          }),
      })
  },
})

async function mountPanel() {
  const wrapper = mount(Host, { global: { plugins: [naive, i18n] } })
  await flushPromises()
  return wrapper
}

describe('工作流触发器面板 · 列表与状态', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(getWorkflowTriggers).mockResolvedValue(
      resp({ items: [SCHEDULE_TRIGGER, WEBHOOK_TRIGGER] }),
    )
  })

  it('渲染计划与 Webhook 触发器卡片、cron/时区与脱敏 token', async () => {
    const wrapper = await mountPanel()

    expect(wrapper.findAll('[data-testid="trigger-card"]')).toHaveLength(2)
    const text = wrapper.text()
    expect(text).toContain('0 9 * * *')
    expect(text).toContain('Asia/Shanghai')
    expect(text).toContain('wh_tok…1234')
    expect(text).toContain('计划')
    expect(text).toContain('Webhook')
    expect(wrapper.find('[data-testid="trigger-toggle-10"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="trigger-toggle-11"]').exists()).toBe(true)
  })

  it('已启用时不再展示过期的 auto_disabled 标签', async () => {
    vi.mocked(getWorkflowTriggers).mockResolvedValue(
      resp({
        items: [{ ...SCHEDULE_TRIGGER, enabled: true, last_status: 'auto_disabled' }],
      }),
    )
    const wrapper = await mountPanel()

    const tag = wrapper.find('[data-testid="trigger-last-status"]')
    expect(tag.exists()).toBe(true)
    expect(tag.text()).toBe('已启用')
    expect(wrapper.text()).not.toContain('已自动停用')
  })

  it('cancelled 状态有本地化标签', async () => {
    vi.mocked(getWorkflowTriggers).mockResolvedValue(
      resp({ items: [{ ...SCHEDULE_TRIGGER, last_status: 'cancelled' }] }),
    )
    const wrapper = await mountPanel()

    expect(wrapper.find('[data-testid="trigger-last-status"]').text()).toBe('已取消')
  })

  it('列表为空时展示「暂无触发器」并说明下一步', async () => {
    vi.mocked(getWorkflowTriggers).mockResolvedValue(resp({ items: [] }))
    const wrapper = await mountPanel()

    expect(wrapper.find('[data-testid="trigger-empty"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('暂无触发器')
    expect(wrapper.text()).toContain('创建一个计划触发器')
  })

  it('加载失败展示错误原因与重试按钮，重试后渲染列表', async () => {
    vi.mocked(getWorkflowTriggers)
      .mockRejectedValueOnce({ response: { status: 500, data: { detail: 'db down' } } })
      .mockResolvedValueOnce(resp({ items: [SCHEDULE_TRIGGER] }))

    const wrapper = await mountPanel()
    expect(wrapper.find('[data-testid="trigger-load-error"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('加载触发器失败')
    expect(wrapper.text()).toContain('请检查网络连接')

    await wrapper.find('[data-testid="trigger-retry"]').trigger('click')
    await flushPromises()

    expect(getWorkflowTriggers).toHaveBeenCalledTimes(2)
    expect(wrapper.find('[data-testid="trigger-load-error"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('0 9 * * *')
  })
})

describe('工作流触发器面板 · 写操作', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(getWorkflowTriggers).mockResolvedValue(resp({ items: [WEBHOOK_TRIGGER] }))
  })

  it('创建 Webhook 后在一次性横幅中展示 url/token/secret（列表不含明文）', async () => {
    vi.mocked(createWorkflowTrigger).mockResolvedValue(
      resp({
        ...WEBHOOK_TRIGGER,
        webhook: { url: `https://docs.example.com/api/v1/workflow-hooks/${TOKEN}`, token: TOKEN, secret: SECRET },
        webhook_url: `https://docs.example.com/api/v1/workflow-hooks/${TOKEN}`,
        token: TOKEN,
        secret: SECRET,
      }),
    )

    const wrapper = await mountPanel()
    await wrapper.find('[data-testid="trigger-create-webhook"]').trigger('click')
    await flushPromises()

    expect(createWorkflowTrigger).toHaveBeenCalledWith(
      1,
      { type: 'webhook' },
      { silent: true },
    )
    expect(wrapper.findAll('[data-testid="trigger-one-time"]')).toHaveLength(1)
    expect(wrapper.findAll('[data-testid="trigger-one-time-token"]')).toHaveLength(1)
    expect(wrapper.find('[data-testid="trigger-one-time-token"]').text()).toBe(TOKEN)
    expect(wrapper.findAll('[data-testid="trigger-one-time-secret"]')).toHaveLength(1)
    expect(wrapper.find('[data-testid="trigger-one-time-secret"]').text()).toBe(SECRET)
    const list = wrapper.find('[data-testid="trigger-list"]')
    expect(list.exists()).toBe(true)
    expect(list.findAll('[data-testid="trigger-card"]')).toHaveLength(1)
    expect(list.text()).toContain('wh_tok…1234')
    expect(list.text()).not.toContain(TOKEN)
  })

  it('启用开关调用 PATCH 更新 enabled 并刷新列表', async () => {
    vi.mocked(getWorkflowTriggers).mockResolvedValue(
      resp({ items: [{ ...SCHEDULE_TRIGGER, enabled: true }] }),
    )
    vi.mocked(updateWorkflowTrigger).mockResolvedValue(
      resp({ ...SCHEDULE_TRIGGER, enabled: false }),
    )

    const wrapper = await mountPanel()
    const switches = wrapper.findAllComponents(NSwitch)
    expect(switches.length).toBe(1)
    switches[0].vm.$emit('update:value', false)
    await flushPromises()

    expect(updateWorkflowTrigger).toHaveBeenCalledWith(
      1,
      10,
      { enabled: false },
      { silent: true },
    )
    expect(getWorkflowTriggers).toHaveBeenCalledTimes(2)
  })

  it('新建计划触发器提交精确的 type/cron/timezone/input_mapping 载荷', async () => {
    vi.mocked(createWorkflowTrigger).mockResolvedValue(
      resp({ ...SCHEDULE_TRIGGER, id: 20 }),
    )
    const wrapper = await mountPanel()
    const panel = wrapper.findComponent(WorkflowTriggerPanel).vm as unknown as {
      openScheduleCreate: () => void
      scheduleForm: { cron: string; timezone: string; mappingText: string }
      submitSchedule: () => Promise<void>
    }

    panel.openScheduleCreate()
    await flushPromises()
    panel.scheduleForm.cron = '0 9 * * *'
    panel.scheduleForm.timezone = 'Asia/Shanghai'
    panel.scheduleForm.mappingText = '{"text":"hello"}'
    await panel.submitSchedule()
    await flushPromises()

    expect(createWorkflowTrigger).toHaveBeenCalledWith(
      1,
      {
        type: 'schedule',
        cron: '0 9 * * *',
        timezone: 'Asia/Shanghai',
        input_mapping: { text: 'hello' },
        enabled: true,
      },
      { silent: true },
    )
  })

  it('编辑 Webhook 映射：PATCH input_mapping 与固定版本 ID', async () => {
    vi.mocked(updateWorkflowTrigger).mockResolvedValue(resp(WEBHOOK_TRIGGER))
    const wrapper = await mountPanel()
    const panel = wrapper.findComponent(WorkflowTriggerPanel).vm as unknown as {
      openWebhookEdit: (trigger: WorkflowTrigger) => void
      webhookForm: { mappingText: string; versionId: string }
      submitWebhook: () => Promise<void>
    }

    panel.openWebhookEdit(WEBHOOK_TRIGGER)
    await flushPromises()
    panel.webhookForm.mappingText = '{"text":"payload.message"}'
    panel.webhookForm.versionId = '7'
    await panel.submitWebhook()
    await flushPromises()

    expect(updateWorkflowTrigger).toHaveBeenCalledWith(
      1,
      11,
      { input_mapping: { text: 'payload.message' }, workflow_version_id: 7 },
      { silent: true },
    )
  })

  it('轮换 Webhook 凭据：确认后调用 API 并展示新的一次性凭据', async () => {
    const newToken = 'tok_rotated_7'
    const newSecret = 'sec_rotated_7'
    const webhookUrl = `https://docs.example.com/api/v1/workflow-hooks/${newToken}`
    vi.mocked(rotateWorkflowTrigger).mockResolvedValue(
      resp({
        ...WEBHOOK_TRIGGER,
        webhook: { url: webhookUrl, token: newToken, secret: newSecret },
        webhook_url: webhookUrl,
        token: newToken,
        secret: newSecret,
      }),
    )

    const wrapper = await mountPanel()
    await wrapper.find('[data-testid="trigger-rotate-11"]').trigger('click')
    await clickDialogButton('轮换')

    expect(rotateWorkflowTrigger).toHaveBeenCalledWith(1, 11, { silent: true })
    expect(wrapper.find('[data-testid="trigger-one-time-token"]').text()).toBe(newToken)
    expect(wrapper.find('[data-testid="trigger-one-time-secret"]').text()).toBe(newSecret)
  })

  it('删除触发器：确认后调用 DELETE 并刷新列表', async () => {
    vi.mocked(getWorkflowTriggers).mockResolvedValue(resp({ items: [SCHEDULE_TRIGGER] }))
    vi.mocked(deleteWorkflowTrigger).mockResolvedValue({
      data: { success: true },
    } as never)

    const wrapper = await mountPanel()
    await wrapper.find('[data-testid="trigger-delete-10"]').trigger('click')
    await clickDialogButton('删除')

    expect(deleteWorkflowTrigger).toHaveBeenCalledWith(1, 10, { silent: true })
    expect(getWorkflowTriggers).toHaveBeenCalledTimes(2)
  })

  it('403 时把后端语义原因展示出来（不吞成通用文案）', async () => {
    vi.mocked(getWorkflowTriggers).mockResolvedValue(
      resp({ items: [SCHEDULE_TRIGGER] }),
    )
    vi.mocked(updateWorkflowTrigger).mockRejectedValue({
      response: { status: 403, data: { detail: '仅组织管理员可以管理触发器' } },
    })

    const wrapper = await mountPanel()
    wrapper.findAllComponents(NSwitch)[0].vm.$emit('update:value', false)
    await flushPromises()

    expect(document.body.textContent).toContain('更新触发器失败')
    expect(document.body.textContent).toContain('仅组织管理员可以管理触发器')
  })
})

describe('工作流触发器面板 · 运行历史', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(getWorkflowTriggers).mockResolvedValue(resp({ items: [SCHEDULE_TRIGGER] }))
  })

  it('打开运行历史按触发器 ID 拉取并渲染行', async () => {
    vi.mocked(getWorkflowTriggerRuns).mockResolvedValue(resp({ items: [RUN] }))
    const wrapper = await mountPanel()

    await wrapper.find('[data-testid="trigger-history-10"]').trigger('click')
    await flushPromises()
    await nextTick()

    expect(getWorkflowTriggerRuns).toHaveBeenCalledWith(
      1,
      10,
      { limit: 50 },
      { silent: true },
    )
    expect(document.body.textContent).toContain('88')
    expect(document.body.textContent).toContain('成功')
  })
})

describe('工作流触发器面板 · 测试触发', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(getWorkflowTriggers).mockResolvedValue(resp({ items: [SCHEDULE_TRIGGER] }))
  })

  it('点击 Run 按钮解析 JSON 文本并调用测试触发 API，结果落到界面', async () => {
    vi.mocked(testFireWorkflowTrigger).mockResolvedValue(
      resp({
        trigger_run_id: 5,
        execution_id: 77,
        status: 'success',
        is_test: true,
        error: null,
      }),
    )

    const wrapper = await mountPanel()
    await wrapper.find('[data-testid="trigger-test-10"]').trigger('click')
    await flushPromises()
    await nextTick()

    const textarea = document.body.querySelector(
      '[data-testid="trigger-test-input"] textarea',
    ) as HTMLTextAreaElement | null
    expect(textarea, 'test input textarea should exist').toBeTruthy()
    textarea!.value = '{"message":"hi"}'
    textarea!.dispatchEvent(new Event('input'))
    await nextTick()

    const runButton = document.body.querySelector(
      '[data-testid="trigger-test-run"]',
    ) as HTMLButtonElement | null
    expect(runButton, 'run button should exist').toBeTruthy()
    runButton!.click()
    await flushPromises()
    await nextTick()

    expect(testFireWorkflowTrigger).toHaveBeenCalledWith(
      1,
      10,
      { message: 'hi' },
      { silent: true },
    )
    expect(document.body.textContent).toContain('测试结果')
    expect(document.body.textContent).toContain('77')
  })

  it('非法 JSON 给出本地化校验错误且不调用 API', async () => {
    const wrapper = await mountPanel()
    const panel = wrapper.findComponent(WorkflowTriggerPanel).vm as unknown as {
      openTestModal: (trigger: WorkflowTrigger) => void
      testInputText: string
      submitTestFire: () => Promise<void>
    }

    panel.openTestModal(SCHEDULE_TRIGGER)
    await flushPromises()
    panel.testInputText = '{bad json'
    await panel.submitTestFire()
    await flushPromises()

    expect(testFireWorkflowTrigger).not.toHaveBeenCalled()
    expect(document.body.textContent).toContain('测试输入不是合法的 JSON')
  })

  it('过期的测试触发响应不会渲染到另一个触发器的弹窗', async () => {
    const otherTrigger: WorkflowTrigger = {
      ...SCHEDULE_TRIGGER,
      id: 12,
      cron: '0 10 * * *',
    }
    vi.mocked(getWorkflowTriggers).mockResolvedValue(
      resp({ items: [SCHEDULE_TRIGGER, otherTrigger] }),
    )
    let resolveFirst: (value: unknown) => void = () => {}
    vi.mocked(testFireWorkflowTrigger).mockImplementationOnce(
      () => new Promise((resolve) => { resolveFirst = resolve }) as never,
    )

    const wrapper = await mountPanel()
    const panel = wrapper.findComponent(WorkflowTriggerPanel).vm as unknown as {
      openTestModal: (trigger: WorkflowTrigger) => void
      submitTestFire: () => Promise<void>
    }

    panel.openTestModal(SCHEDULE_TRIGGER)
    await flushPromises()
    const firstRequest = panel.submitTestFire()
    await flushPromises()

    // Switch the modal to another trigger before the first request resolves.
    panel.openTestModal(otherTrigger)
    await flushPromises()

    resolveFirst(
      resp({
        trigger_run_id: 9,
        execution_id: 111,
        status: 'success',
        is_test: true,
        error: null,
      }),
    )
    await firstRequest
    await flushPromises()

    expect(document.body.textContent).not.toContain('111')
  })
})
