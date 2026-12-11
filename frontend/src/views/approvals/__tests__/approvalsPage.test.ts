import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import zh from '@/locales/zh'

const apiMocks = vi.hoisted(() => ({
  listApprovals: vi.fn(),
  getApprovalCounts: vi.fn(),
  getApproval: vi.fn(),
  decideApprovalFromInbox: vi.fn(),
}))

vi.mock('@/api/approvals', () => apiMocks)
vi.mock('@/stores/user', () => ({
  useUserStore: () => ({ currentOrgId: 1 }),
}))

import ApprovalsPage from '@/views/approvals/index.vue'

const pendingItem = {
  approval_id: 'taskA:aaaaaaaaaaaaaaaa',
  args_hash: 'aaaaaaaaaaaaaaaa',
  task_id: 'taskA',
  session_id: 'sess-1',
  tool_name: 'execute_python',
  risk_level: 'high',
  reason_code: 'high_risk_tool',
  args_summary: ['api_key=[REDACTED]', 'code=print(1)'],
  args_summary_available: true,
  args_redacted: true,
  requester: { user_id: 7, username: 'alice' },
  status: 'pending',
  decision: null,
  decision_by: null,
  created_at: '2026-12-10T03:00:00Z',
  expires_at: null,
  decided_at: null,
  run_status: 'waiting_approval',
  more_pending: 0,
  can_decide: true,
}

const rejectedItem = {
  ...pendingItem,
  approval_id: 'taskB:bbbbbbbbbbbbbbbb',
  args_hash: 'bbbbbbbbbbbbbbbb',
  task_id: 'taskB',
  tool_name: 'execute_sql',
  status: 'rejected',
  decision: 'deny',
  decision_by: { user_id: 10, username: 'admin' },
  decided_at: '2026-12-10T04:00:00Z',
  run_status: 'completed',
  can_decide: false,
}

function listPayload(items: unknown[], overrides: Record<string, unknown> = {}) {
  return {
    data: {
      approvals: items,
      total: items.length,
      page: 1,
      page_size: 20,
      has_more: false,
      pending_count: items.filter((i) => (i as { status?: string }).status === 'pending').length,
      pending_total: items.length,
      scope: 'self',
      ...overrides,
    },
  }
}

async function mountPage() {
  apiMocks.listApprovals.mockResolvedValue(listPayload([pendingItem]))
  apiMocks.getApprovalCounts.mockResolvedValue({ data: { pending_count: 1 } })
  apiMocks.getApproval.mockResolvedValue({ data: pendingItem })
  apiMocks.decideApprovalFromInbox.mockResolvedValue({ status: 200 })
  const i18n = createI18n({ legacy: false, locale: 'zh', fallbackLocale: 'zh', messages: { zh } })
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/approvals', name: 'Approvals', component: { template: '<div />' } },
      { path: '/agent', name: 'Agent', component: { template: '<div />' } },
    ],
  })
  await router.push('/approvals')
  await router.isReady()
  const wrapper = mount(ApprovalsPage, {
    global: { plugins: [i18n, createPinia(), router] },
  })
  await flushPromises()
  return { wrapper, router }
}

beforeEach(() => {
  vi.clearAllMocks()
})

describe('approvals inbox page', () => {
  it('renders pending rows, redacted summary and pending count', async () => {
    const { wrapper } = await mountPage()
    expect(apiMocks.listApprovals).toHaveBeenCalledWith(
      1,
      expect.objectContaining({ status: 'pending', page_size: 20 }),
    )
    expect(wrapper.text()).toContain('execute_python')
    expect(wrapper.text()).toContain('alice')
    const tabBadge = wrapper.find('.tab-badge')
    expect(tabBadge.exists()).toBe(true)
    expect(tabBadge.text()).toBe('1')
    expect(wrapper.text()).toContain('高风险')
  })

  it('switches tabs and keeps status in the URL query', async () => {
    const { wrapper, router } = await mountPage()
    apiMocks.listApprovals.mockResolvedValueOnce(listPayload([rejectedItem]))
    const decidedTab = wrapper
      .findAll('.tab')
      .find((tab) => tab.text().includes('已处理'))
    expect(decidedTab).toBeTruthy()
    await decidedTab!.trigger('click')
    await flushPromises()
    expect(apiMocks.listApprovals).toHaveBeenLastCalledWith(
      1,
      expect.objectContaining({ status: 'decided' }),
    )
    expect(router.currentRoute.value.query.status).toBe('decided')
    // 路由 query 变化由 watcher 统一刷新：初始 1 次 + tab 1 次，不得双请求。
    expect(apiMocks.listApprovals).toHaveBeenCalledTimes(2)
  })

  it('opens the detail drawer, shows redacted args and run link', async () => {
    const { wrapper } = await mountPage()
    await wrapper.find('.approval-row').trigger('click')
    await flushPromises()
    expect(apiMocks.getApproval).toHaveBeenCalledWith(1, pendingItem.approval_id)
    expect(wrapper.find('[role="dialog"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('api_key=[REDACTED]')
    const link = wrapper.find('.run-link')
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toContain('/agent')
    expect(link.attributes('href')).toContain('taskA')
    // 已脱敏摘要不得包含完整参数对象
    expect(wrapper.html()).not.toContain('tool_args')
  })

  it('requires confirmation, then submits the decision and refreshes list/count', async () => {
    const { wrapper } = await mountPage()
    await wrapper.find('.approval-row').trigger('click')
    await flushPromises()
    const approve = wrapper.findAll('button').find((b) => b.text() === '批准')
    expect(approve).toBeTruthy()
    await approve!.trigger('click')
    // 确认前不得调用决策端点
    expect(apiMocks.decideApprovalFromInbox).not.toHaveBeenCalled()
    expect(wrapper.find('.confirm-box').exists()).toBe(true)
    const confirm = wrapper.findAll('button').find((b) => b.text() === '确认')
    await confirm!.trigger('click')
    await flushPromises()
    expect(apiMocks.decideApprovalFromInbox).toHaveBeenCalledWith(
      'taskA',
      expect.objectContaining({ decision: 'approve', approval_id: 'aaaaaaaaaaaaaaaa' }),
    )
    expect(apiMocks.listApprovals).toHaveBeenCalledTimes(2)
    expect(apiMocks.getApprovalCounts).toHaveBeenCalled()
  })

  it('surfaces a 409 as a stale notice and refreshes the inbox', async () => {
    const { wrapper } = await mountPage()
    apiMocks.decideApprovalFromInbox.mockRejectedValueOnce(
      Object.assign(new Error('stale'), { status: 409 }),
    )
    await wrapper.find('.approval-row').trigger('click')
    await flushPromises()
    await wrapper.findAll('button').find((b) => b.text() === '拒绝')!.trigger('click')
    // 拒绝 note 账本上限 500，前端 textarea 必须同步收敛。
    const textarea = wrapper.find('textarea')
    expect((textarea.element as HTMLTextAreaElement).maxLength).toBe(500)
    await wrapper.findAll('button').find((b) => b.text() === '确认')!.trigger('click')
    await flushPromises()
    expect(wrapper.find('.decision-notice').text()).toContain('该审批已被处理或已变化')
    expect(apiMocks.listApprovals).toHaveBeenCalledTimes(2)
  })

  it('renders empty and forbidden states honestly', async () => {
    apiMocks.listApprovals.mockResolvedValueOnce(listPayload([]))
    const { wrapper } = await mountPage()
    expect(wrapper.text()).toContain('没有待处理审批')

    apiMocks.listApprovals.mockRejectedValueOnce({ response: { status: 403 } })
    await (wrapper.vm as unknown as { reload: (force?: boolean) => Promise<void> }).reload(true)
    await flushPromises()
    expect(wrapper.text()).toContain('无权查看')
  })

  it('hides admin-only requester filter for self scope and shows it for org scope', async () => {
    const { wrapper } = await mountPage()
    expect(wrapper.text()).toContain('当前仅显示你本人发起的审批')
    expect(wrapper.find('input[type="number"]').exists()).toBe(false)

    const vm = wrapper.vm as unknown as { reload: (force?: boolean) => Promise<void> }
    apiMocks.listApprovals.mockResolvedValueOnce(
      listPayload([pendingItem], { scope: 'organization', pending_count: 2 }),
    )
    await vm.reload(true)
    await flushPromises()
    expect(wrapper.find('input[type="number"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('当前仅显示你本人发起的审批')
  })

  it('paginates with next_cursor (beyond the 5000-row page cap) and back', async () => {
    apiMocks.listApprovals.mockResolvedValueOnce(
      listPayload([pendingItem], { next_cursor: 'cursor-1', has_more: true, total: 6000 }),
    )
    const { wrapper } = await mountPage()
    const firstParams = apiMocks.listApprovals.mock.calls.at(-1)![1] as Record<string, unknown>
    expect(firstParams).toEqual(expect.objectContaining({ status: 'pending', page_size: 20 }))
    expect(firstParams.page).toBeUndefined()

    apiMocks.listApprovals.mockResolvedValueOnce(
      listPayload([{ ...pendingItem, approval_id: 'taskC:cccccccccccccccc' }], {
        next_cursor: 'cursor-2',
        has_more: true,
        total: 6000,
      }),
    )
    const next = wrapper.findAll('button').find((b) => b.text() === '下一页')
    expect(next).toBeTruthy()
    await next!.trigger('click')
    await flushPromises()
    expect(apiMocks.listApprovals).toHaveBeenLastCalledWith(
      1,
      expect.objectContaining({ status: 'pending', page_size: 20, cursor: 'cursor-1' }),
    )

    apiMocks.listApprovals.mockResolvedValueOnce(
      listPayload([pendingItem], { next_cursor: 'cursor-1', has_more: true, total: 6000 }),
    )
    const prev = wrapper.findAll('button').find((b) => b.text() === '上一页')
    expect(prev).toBeTruthy()
    await prev!.trigger('click')
    await flushPromises()
    const backParams = apiMocks.listApprovals.mock.calls.at(-1)![1] as Record<string, unknown>
    expect(backParams.cursor).toBeUndefined()
    expect(backParams.page).toBeUndefined()
  })
})
