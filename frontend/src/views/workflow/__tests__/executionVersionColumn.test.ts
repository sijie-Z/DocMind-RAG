/**
 * 批次五十一：执行历史的版本列。
 *
 * 新执行显示 `v{version_number}`；迁移前历史执行（version_number null）
 * 显示「未知版本」，绝不按当前草稿猜测。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import naive, { NMessageProvider, NDialogProvider } from 'naive-ui'
import { createI18n } from 'vue-i18n'

vi.mock('@/api/workflow', () => ({
  getWorkflows: vi.fn(),
  getWorkflow: vi.fn(),
  createWorkflow: vi.fn(),
  updateWorkflow: vi.fn(),
  deleteWorkflow: vi.fn(),
  getExecutions: vi.fn(),
  getExecution: vi.fn(),
}))

import WorkflowList from '../index.vue'
import { getWorkflows } from '@/api/workflow'

const i18n = createI18n({
  legacy: false,
  locale: 'zh',
  missingWarn: false,
  fallbackWarn: false,
  messages: { zh: {} },
})

const LIST_ITEM = {
  id: 3,
  name: '流程A',
  description: '描述',
  is_active: true,
  created_at: '2026-10-01T00:00:00',
  updated_at: '2026-10-02T00:00:00',
}

const Host = defineComponent({
  setup() {
    return () =>
      h(NMessageProvider, null, {
        default: () => h(NDialogProvider, null, { default: () => h(WorkflowList) }),
      })
  },
})

async function mountList() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/', component: { template: '<div />' } }],
  })
  await router.push('/')
  await router.isReady()
  const pinia = createPinia()
  setActivePinia(pinia)
  const wrapper = mount(Host, { global: { plugins: [naive, pinia, router, i18n] } })
  await flushPromises()
  return wrapper
}

interface HistoryColumn {
  key: string
  title: () => string
  render: (row: { version_number?: number | null }) => string
}

describe('workflow 执行历史 · 版本列（批次五十一）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(getWorkflows).mockResolvedValue({
      data: { data: { items: [LIST_ITEM], total: 1 } },
    } as never)
  })

  it('版本列存在，新执行显示 vN，旧执行显示未知版本', async () => {
    const wrapper = await mountList()
    const vm = wrapper.findComponent(WorkflowList).vm as unknown as {
      historyColumns: HistoryColumn[]
    }
    const column = vm.historyColumns.find(item => item.key === 'version_number')
    expect(column, '执行历史必须提供版本列').toBeDefined()
    expect(column!.title()).toBe('workflow.history.version')
    expect(column!.render({ version_number: 4 })).toBe('v4')
    expect(column!.render({ version_number: null })).toBe('workflow.history.unknownVersion')
    expect(column!.render({})).toBe('workflow.history.unknownVersion')
  })
})
