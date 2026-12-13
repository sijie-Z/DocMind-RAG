/**
 * 批次五十：/agent/runs Trace 与成本控制台组件测试。
 *
 * 覆盖：加载/空态/错误态、筛选与分页（URL query 驱动）、CSV 导出调用、
 * 详情抽屉（成本分解/时间线/调用明细/错误摘要）、404 如实空态、成本格式化。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { createMemoryHistory, createRouter } from 'vue-router'
import { defineComponent, h } from 'vue'
import zh from '@/locales/zh'

const apiMocks = vi.hoisted(() => ({
  listAgentRuns: vi.fn(),
  getAgentRunTrace: vi.fn(),
  exportAgentRunsCsv: vi.fn(),
  exportAgentTraceCsv: vi.fn(),
  listAgentSubagents: vi.fn(),
  listAgentTeamTemplates: vi.fn(),
  createAgentTeamTemplate: vi.fn(),
  updateAgentTeamTemplate: vi.fn(),
  deleteAgentTeamTemplate: vi.fn(),
  saveBlobAsFile: vi.fn(),
  filenameFromDisposition: vi.fn((_header: unknown, fallback: string) => fallback)
}))

const userState = vi.hoisted(() => ({ currentOrgId: 1 as number | null }))

vi.mock('@/api/agentRuns', () => apiMocks)
vi.mock('@/stores/user', () => ({
  useUserStore: () => userState
}))
vi.mock('@/components/agent/ReplayTimeline.vue', () => ({
  default: defineComponent({
    name: 'ReplayTimeline',
    props: { taskId: String, timeline: Object, loading: Boolean, error: String },
    setup(props) {
      return () =>
        h(
          'div',
          { class: 'replay-stub', 'data-task': props.taskId },
          `${(props.timeline as { steps?: unknown[] } | undefined)?.steps?.length ?? 0} steps`
        )
    }
  })
}))

import AgentRunsView from '@/views/agent/runs/index.vue'

const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh } })

function run(overrides: Record<string, unknown> = {}) {
  return {
    id: 'run-a1',
    status: 'completed',
    total_tokens: 1500,
    cost_usd: 0.0123,
    primary_model: 'deepseek-chat',
    completed_steps: 2,
    total_steps: 3,
    progress: 0.6,
    created_at: '2026-12-01T10:00:00+00:00',
    finished_at: '2026-12-01T10:00:02+00:00',
    duration_ms: 2000,
    last_error_type: null,
    session_id: 'sess-1',
    ...overrides
  }
}

function listResponse(runs: unknown[], total = runs.length) {
  return {
    data: {
      success: true,
      data: { runs, total, page: 1, page_size: 20, has_more: total > runs.length }
    }
  }
}

function traceResponse(overrides: Record<string, unknown> = {}) {
  return {
    data: {
      success: true,
      data: {
        run: run(),
        timeline: {
          task_id: 'run-a1',
          steps: [
            {
              step_id: 's1',
              description: '检索资料',
              tool_used: 'search',
              status: 'completed',
              duration_ms: 120,
              tokens_used: 30,
              started_at: 1,
              finished_at: 2,
              error: null
            }
          ],
          steps_completed: 1,
          duration_ms: 2000,
          total_tokens: 1500
        },
        has_replay: true,
        usage: {
          total_tokens: 1500,
          cost_usd: 0.0123,
          primary_model: 'deepseek-chat',
          by_model: [
            {
              model: 'deepseek-chat',
              input_tokens: 1000,
              output_tokens: 500,
              total_tokens: 1500,
              cost_usd: 0.0123,
              requests: 1,
              first_at: '2026-12-01T10:00:00+00:00',
              last_at: '2026-12-01T10:00:01+00:00'
            }
          ]
        },
        llm_calls: [
          {
            ts: '2026-12-01T10:00:00+00:00',
            model: 'deepseek-chat',
            input_tokens: 1000,
            output_tokens: 500,
            total_tokens: 1500,
            cost_usd: 0.0123,
            latency_ms: 42,
            request_id: 'req-1',
            tool_calls: 1,
            prompt_hash: 'h',
            error: null
          }
        ],
        llm_calls_source: 'llm_call_log',
        llm_calls_truncated: false,
        spans: [],
        error_summary: null,
        ...overrides
      }
    }
  }
}

function makeRouter() {
  return createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/agent/runs', name: 'AgentRuns', component: AgentRunsView }]
  })
}

async function mountView(router = makeRouter()) {
  await router.push('/agent/runs')
  await router.isReady()
  const wrapper = mount(AgentRunsView, {
    global: { plugins: [i18n, router] },
    attachTo: document.body
  })
  await flushPromises()
  return { wrapper, router }
}

beforeEach(() => {
  apiMocks.listAgentRuns.mockReset()
  apiMocks.getAgentRunTrace.mockReset()
  apiMocks.exportAgentRunsCsv.mockReset()
  apiMocks.exportAgentTraceCsv.mockReset()
  apiMocks.listAgentSubagents.mockReset()
  apiMocks.listAgentTeamTemplates.mockReset()
  apiMocks.createAgentTeamTemplate.mockReset()
  apiMocks.updateAgentTeamTemplate.mockReset()
  apiMocks.deleteAgentTeamTemplate.mockReset()
  apiMocks.saveBlobAsFile.mockReset()
  apiMocks.filenameFromDisposition.mockReset()
  apiMocks.filenameFromDisposition.mockImplementation((_header, fallback) => fallback)
  userState.currentOrgId = 1
  document.body.innerHTML = ''
})

describe('agent runs console', () => {
  it('loads organization runs and renders tokens/cost/model/duration', async () => {
    apiMocks.listAgentRuns.mockResolvedValue(listResponse([run()]))
    const { wrapper } = await mountView()

    expect(apiMocks.listAgentRuns).toHaveBeenCalledWith(1, { page: 1, page_size: 20 })
    expect(wrapper.findAll('.run-row')).toHaveLength(1)
    const text = wrapper.text()
    expect(text).toContain('deepseek-chat')
    expect(text).toContain('1,500')
    expect(text).toContain('$0.0123')
    expect(text).toContain('00:02')
    expect(text).toContain('2026-12-01 10:00:00')
    wrapper.unmount()
  })

  it('shows honest empty state', async () => {
    apiMocks.listAgentRuns.mockResolvedValue(listResponse([], 0))
    const { wrapper } = await mountView()
    expect(wrapper.find('.state-empty').exists()).toBe(true)
    expect(wrapper.text()).toContain('暂无运行记录')
    wrapper.unmount()
  })

  it('shows error state and retries', async () => {
    apiMocks.listAgentRuns.mockRejectedValueOnce(new Error('boom'))
    const { wrapper } = await mountView()
    expect(wrapper.find('.state-error').exists()).toBe(true)

    apiMocks.listAgentRuns.mockResolvedValueOnce(listResponse([run()]))
    await wrapper.find('.state-error .btn').trigger('click')
    await flushPromises()
    expect(apiMocks.listAgentRuns).toHaveBeenCalledTimes(2)
    expect(wrapper.findAll('.run-row')).toHaveLength(1)
    wrapper.unmount()
  })

  it('applies filters through URL query and resets page', async () => {
    apiMocks.listAgentRuns.mockResolvedValue(listResponse([run()]))
    const { wrapper, router } = await mountView()

    const selects = wrapper.findAll('select')
    await selects[0].setValue('failed')
    const inputs = wrapper.findAll('.filters input')
    await inputs[2].setValue('deepseek-chat')
    await inputs[3].setValue('llm_failure')
    await wrapper.find('form.filters').trigger('submit')
    await flushPromises()

    expect(router.currentRoute.value.query).toMatchObject({
      page: '1',
      page_size: '20',
      status: 'failed',
      primary_model: 'deepseek-chat',
      error_type: 'llm_failure'
    })
    expect(apiMocks.listAgentRuns).toHaveBeenLastCalledWith(1, {
      page: 1,
      page_size: 20,
      status: 'failed',
      primary_model: 'deepseek-chat',
      error_type: 'llm_failure'
    })
    wrapper.unmount()
  })

  it('paginates with URL-driven page query', async () => {
    apiMocks.listAgentRuns.mockResolvedValue(listResponse([run()], 25))
    const { wrapper, router } = await mountView()

    const next = wrapper.findAll('.pager .btn')[1]
    await next.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.page).toBe('2')
    expect(apiMocks.listAgentRuns).toHaveBeenLastCalledWith(
      1,
      expect.objectContaining({ page: 2 })
    )
    wrapper.unmount()
  })

  it('exports CSV with current filters and saves blob', async () => {
    apiMocks.listAgentRuns.mockResolvedValue(listResponse([run()]))
    apiMocks.exportAgentRunsCsv.mockResolvedValue({
      data: new Blob(['task_id\n']),
      headers: { 'content-disposition': 'attachment; filename="runs.csv"' }
    })
    apiMocks.filenameFromDisposition.mockReturnValue('runs.csv')
    const { wrapper } = await mountView()

    await wrapper.find('.page-head .btn-primary').trigger('click')
    await flushPromises()
    expect(apiMocks.exportAgentRunsCsv).toHaveBeenCalledWith(1, {})
    expect(apiMocks.saveBlobAsFile).toHaveBeenCalledTimes(1)
    expect(apiMocks.saveBlobAsFile.mock.calls[0][1]).toBe('runs.csv')
    wrapper.unmount()
  })

  it('opens detail drawer with cost breakdown, timeline and calls', async () => {
    apiMocks.listAgentRuns.mockResolvedValue(listResponse([run()]))
    apiMocks.getAgentRunTrace.mockResolvedValue(traceResponse())
    const { wrapper } = await mountView()

    await wrapper.find('.run-row').trigger('click')
    await flushPromises()

    expect(apiMocks.getAgentRunTrace).toHaveBeenCalledWith(1, 'run-a1')
    expect(wrapper.find('.drawer').exists()).toBe(true)
    const text = wrapper.text()
    expect(text).toContain('模型成本分解')
    expect(text).toContain('$0.0123')
    expect(text).toContain('LLM 调用明细')
    expect(text).toContain('req-1')
    expect(text).toContain('42 ms')
    expect(wrapper.find('.replay-stub').exists()).toBe(true)
    expect(wrapper.find('.replay-stub').text()).toContain('1 steps')

    apiMocks.exportAgentTraceCsv.mockResolvedValue({
      data: new Blob(['time\n']),
      headers: { 'content-disposition': 'attachment; filename="agent-trace-run-a1.csv"' }
    })
    await wrapper.find('.drawer-head-actions .btn').trigger('click')
    await flushPromises()
    expect(apiMocks.exportAgentTraceCsv).toHaveBeenCalledWith(1, 'run-a1')
    expect(apiMocks.saveBlobAsFile).toHaveBeenCalledTimes(1)
    expect(apiMocks.saveBlobAsFile.mock.calls[0][1]).toBe('agent-trace-run-a1.csv')
    wrapper.unmount()
  })

  it('renders error summary and honest 404 trace state', async () => {
    apiMocks.listAgentRuns.mockResolvedValue(listResponse([run({ status: 'failed' })]))
    apiMocks.getAgentRunTrace.mockResolvedValueOnce(
      traceResponse({
        timeline: null,
        has_replay: false,
        error_summary: { error_type: 'llm_failure', message: 'provider timeout' }
      })
    )
    const first = await mountView()
    await first.wrapper.find('.run-row').trigger('click')
    await flushPromises()
    expect(first.wrapper.text()).toContain('llm_failure')
    expect(first.wrapper.text()).toContain('provider timeout')
    expect(first.wrapper.text()).toContain('本次运行没有可回放的时间线')
    first.wrapper.unmount()

    apiMocks.getAgentRunTrace.mockRejectedValueOnce({ response: { status: 404 } })
    const second = await mountView()
    await second.wrapper.find('.run-row').trigger('click')
    await flushPromises()
    expect(second.wrapper.text()).toContain('运行不存在或无权查看')
    second.wrapper.unmount()
  })

  it('keeps date-only filters in the URL and expands the To bound for the API', async () => {
    apiMocks.listAgentRuns.mockResolvedValue(listResponse([run()]))
    const { wrapper, router } = await mountView()

    const dates = wrapper.findAll('.filters input[type="date"]')
    await dates[0].setValue('2026-12-01')
    await dates[1].setValue('2026-12-02')
    await wrapper.find('form.filters').trigger('submit')
    await flushPromises()

    expect(router.currentRoute.value.query.created_before).toBe('2026-12-02')
    expect(apiMocks.listAgentRuns).toHaveBeenLastCalledWith(
      1,
      expect.objectContaining({
        created_after: '2026-12-01',
        created_before: '2026-12-02T23:59:59.999999'
      })
    )
    wrapper.unmount()
  })

  it('exports applied URL filters, not unapplied form edits', async () => {
    apiMocks.listAgentRuns.mockResolvedValue(listResponse([run()]))
    apiMocks.exportAgentRunsCsv.mockResolvedValue({ data: new Blob(['x']), headers: {} })
    const { wrapper } = await mountView()

    const status = wrapper.findAll('select')[0]
    await status.setValue('failed')
    await wrapper.find('form.filters').trigger('submit')
    await flushPromises()
    // 未点击 Apply：模型输入不进入导出参数。
    await wrapper.findAll('.filters input')[2].setValue('deepseek-chat')
    await wrapper.find('.page-head .btn-primary').trigger('click')
    await flushPromises()
    expect(apiMocks.exportAgentRunsCsv).toHaveBeenCalledWith(1, { status: 'failed' })
    wrapper.unmount()
  })

  it('tolerates partial trace payloads without crashing the drawer', async () => {
    apiMocks.listAgentRuns.mockResolvedValue(listResponse([run()]))
    apiMocks.getAgentRunTrace.mockResolvedValue({
      data: {
        success: true,
        data: {
          run: null,
          timeline: { task_id: 'run-a1', steps: null, steps_completed: 0 },
          usage: null,
          llm_calls: null,
          llm_calls_source: 'none',
          spans: null,
          error_summary: null
        }
      }
    })
    const { wrapper } = await mountView()
    await wrapper.find('.run-row').trigger('click')
    await flushPromises()
    expect(wrapper.find('.drawer').exists()).toBe(true)
    expect(wrapper.text()).toContain('本次运行没有按模型的用量明细')
    expect(wrapper.find('.replay-stub').exists()).toBe(true)
    wrapper.unmount()
  })

  it('shows no-organization state without calling the API', async () => {
    userState.currentOrgId = null
    const { wrapper } = await mountView()
    expect(apiMocks.listAgentRuns).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('当前账号没有组织上下文')
    wrapper.unmount()
  })

  it('renders the subagent tree with role/status/context/cost', async () => {
    apiMocks.listAgentRuns.mockResolvedValue(listResponse([run()]))
    apiMocks.getAgentRunTrace.mockResolvedValue(
      traceResponse({
        subagent_flat: [
          {
            id: 1,
            parent_run_id: 'run-a1',
            child_task_id: 'research',
            child_run_id: 'child-1',
            role: 'researcher',
            status: 'completed',
            context_mode: 'summary',
            depth: 1,
            depends_on: [],
            model: 'fake-a',
            tokens_in: 800,
            tokens_out: 430,
            total_tokens: 1230,
            cost_usd: 0.002,
            latency_ms: 120,
            error_type: null,
            error_message: null,
            started_at: null,
            finished_at: null,
            created_at: null
          },
          {
            id: 2,
            parent_run_id: 'run-a1',
            child_task_id: 'review',
            child_run_id: 'child-2',
            role: 'reviewer',
            status: 'failed',
            context_mode: 'isolated',
            depth: 2,
            depends_on: ['research'],
            model: null,
            tokens_in: 0,
            tokens_out: 0,
            total_tokens: 0,
            cost_usd: null,
            latency_ms: null,
            error_type: 'child_error',
            error_message: 'boom',
            started_at: null,
            finished_at: null,
            created_at: null
          }
        ],
        subagent_usage: {
          total_tokens: 1230,
          cost_usd: 0.002,
          runs: 2,
          statuses: { completed: 1, failed: 1 },
          by_role: [],
          by_model: []
        }
      })
    )
    const { wrapper } = await mountView()
    await wrapper.find('.run-row').trigger('click')
    await flushPromises()

    const rows = wrapper.findAll('[data-testid="agent-subagent-row"]')
    expect(rows).toHaveLength(2)
    expect(wrapper.text()).toContain('researcher')
    expect(wrapper.text()).toContain('reviewer')
    expect(wrapper.text()).toContain('摘要')
    expect(wrapper.text()).toContain('1,230')
    expect(rows[1].attributes('data-subagent-status')).toBe('failed')
    expect(wrapper.text()).toContain('boom')
    wrapper.unmount()
  })

  it('lists and creates team templates from the runs console', async () => {
    apiMocks.listAgentRuns.mockResolvedValue(listResponse([run()]))
    apiMocks.listAgentTeamTemplates.mockResolvedValue({
      data: {
        success: true,
        data: {
          templates: [
            {
              id: 7,
              organization_id: 1,
              name: 'tpl-a',
              description: 'd',
              roles: [
                {
                  name: 'r1',
                  instructions: '',
                  allowed_tools: ['web_search'],
                  model: null,
                  context_mode: 'isolated'
                }
              ],
              created_by: 10,
              created_at: null,
              updated_at: null
            }
          ]
        }
      }
    })
    apiMocks.createAgentTeamTemplate.mockResolvedValue({
      data: { success: true, data: { template: { id: 8 } } }
    })
    const { wrapper } = await mountView()
    await wrapper.find('[data-testid="agent-team-templates-toggle"]').trigger('click')
    await flushPromises()
    expect(apiMocks.listAgentTeamTemplates).toHaveBeenCalledWith(1)
    expect(wrapper.text()).toContain('tpl-a')

    await wrapper.find('[data-testid="agent-team-template-name"]').setValue('new-tpl')
    await wrapper.find('[data-testid="agent-role-name-0"]').setValue('writer')
    await wrapper.find('[data-testid="agent-team-template-form"]').trigger('submit')
    await flushPromises()
    expect(apiMocks.createAgentTeamTemplate).toHaveBeenCalledWith(1, {
      name: 'new-tpl',
      description: null,
      roles: [
        {
          name: 'writer',
          instructions: '',
          allowed_tools: [],
          model: null,
          context_mode: 'isolated'
        }
      ]
    })
    wrapper.unmount()
  })
})
