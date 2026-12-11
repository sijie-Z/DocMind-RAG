/**
 * 批次五十一：执行历史的版本列。
 *
 * 新执行显示 `v{version_number}`；迁移前历史执行（version_number null）
 * 显示「未知版本」，绝不按当前草稿猜测。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, type VNodeChild } from 'vue'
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
  render: (row: { version_number?: number | null }) => VNodeChild
}

function renderVersionCell(column: HistoryColumn, row: { version_number?: number | null }) {
  const cell = mount(
    defineComponent({
      render: () => column.render(row),
    }),
  )
  const el = cell.find('[data-testid="workflow-execution-version"]')
  expect(el.exists(), '版本列渲染必须保留 data-testid="workflow-execution-version"').toBe(true)
  return el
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

    // render 返回 VNode（不是字符串）：挂载后按可见文本与 data-version 断言。
    const current = renderVersionCell(column!, { version_number: 4 })
    expect(current.text()).toBe('v4')
    expect(current.attributes('data-version')).toBe('4')

    const legacy = renderVersionCell(column!, { version_number: null })
    expect(legacy.text()).toBe('workflow.history.unknownVersion')
    expect(legacy.attributes('data-version')).toBe('')

    const missing = renderVersionCell(column!, {})
    expect(missing.text()).toBe('workflow.history.unknownVersion')
    expect(missing.attributes('data-version')).toBe('')
  })
})
