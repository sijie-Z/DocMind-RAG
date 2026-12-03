/**
 * 批次三十九：连接器健康卡片在 /knowledge/sources 数据源页的可达性契约。
 *
 * 修复背景（M1）：卡片原先挂在 requiresPlatformAdmin 的监控页，组织管理员被
 * 路由守卫弹回 Dashboard，目标用户根本到不了卡片。现改为挂在无 admin 路由门禁的
 * 数据源页顶部，仅对 userStore.isAdmin（is_org_admin ∪ is_superuser）渲染。
 *
 * 判别点：
 * - 路由记录 KnowledgeSources 没有 requiresAdmin/requiresPlatformAdmin；
 * - 组织管理员挂载真实数据源页时卡片实际渲染并按 currentOrgId 请求概览；
 * - 非管理员挂载同一页面：页面正常渲染、卡片不存在且不发概览请求。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises, enableAutoUnmount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createI18n } from 'vue-i18n'
import naive, { NMessageProvider } from 'naive-ui'

import ConnectorView from '@/views/knowledge/connector.vue'
import { getConnectorHealthOverview, listKnowledgeSources } from '@/api/knowledgeSources'
import { listKnowledgeBases } from '@/api/knowledgeBases'
import zh from '@/locales/zh'

const { storeState } = vi.hoisted(() => ({
  storeState: { isAdmin: false, currentOrgId: 7 },
}))

vi.mock('@/stores/user', () => ({ useUserStore: () => storeState }))
vi.mock('@/api/knowledgeSources', () => ({
  listKnowledgeSources: vi.fn(),
  createKnowledgeSource: vi.fn(),
  updateKnowledgeSource: vi.fn(),
  deleteKnowledgeSource: vi.fn(),
  runKnowledgeSourceNow: vi.fn(),
  listKnowledgeSourceRuns: vi.fn(),
  retryKnowledgeSourceFailedItems: vi.fn(),
  getConnectorHealthOverview: vi.fn(),
}))
vi.mock('@/api/knowledgeBases', () => ({ listKnowledgeBases: vi.fn() }))

const mockedOverview = vi.mocked(getConnectorHealthOverview)
const mockedList = vi.mocked(listKnowledgeSources)
const mockedKbList = vi.mocked(listKnowledgeBases)

const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh } })

const TS = '2026-12-03T01:02:03'

const SOURCE = {
  id: 'src-1',
  organization_id: 7,
  knowledge_base_id: 'kb-1',
  name: 'Docs',
  source_type: 'url',
  sitemap_url: null,
  urls: ['https://example.com/docs'],
  interval_minutes: 60,
  enabled: true,
  alert_on_failure: true,
  created_by: 1,
  next_sync_at: TS,
  last_synced_at: TS,
  last_status: 'failed',
  last_error: 'boom',
  created_at: TS,
  updated_at: null,
  item_count: 1,
  error_count: 1,
  items: [],
}

const OVERVIEW = {
  totals: { sources: 1, enabled: 1, failing: 1, error_items: 1, running: 0, due_soon: 0 },
  sources: [
    {
      id: 'src-1',
      name: 'Docs',
      source_type: 'url',
      enabled: true,
      last_status: 'failed',
      last_error: 'boom',
      last_synced_at: TS,
      next_sync_at: TS,
      item_count: 1,
      error_count: 1,
      running: false,
    },
  ],
  truncated: false,
}

function mountPage() {
  const Host = defineComponent({
    render: () => h(NMessageProvider, null, { default: () => h(ConnectorView) }),
  })
  return mount(Host, {
    global: { plugins: [i18n, naive] },
  })
}

enableAutoUnmount(afterEach)

beforeEach(() => {
  document.body.innerHTML = ''
  vi.clearAllMocks()
  storeState.isAdmin = false
  storeState.currentOrgId = 7
  mockedList.mockResolvedValue({
    data: [SOURCE],
    total: 1,
    page: 1,
    page_size: 100,
  } as never)
  mockedKbList.mockResolvedValue({ data: [], total: 0, page: 1, page_size: 100 } as never)
  mockedOverview.mockResolvedValue(OVERVIEW as never)
})

describe('KnowledgeSources 页 · 连接器健康卡片可达性', () => {
  it('路由记录 KnowledgeSources 无 admin 门禁（组织管理员可达）', async () => {
    const { default: router } = await import('@/router/index')
    const route = router.getRoutes().find((record) => record.name === 'KnowledgeSources')
    expect(route, 'KnowledgeSources 路由应存在').toBeTruthy()
    expect(route!.path).toContain('/knowledge/sources')
    const meta = route!.meta as Record<string, unknown>
    expect(meta.requiresAdmin).not.toBe(true)
    expect(meta.requiresPlatformAdmin).not.toBe(true)
  })

  it('组织管理员挂载真实数据源页 → 卡片实际渲染并按当前组织请求概览', async () => {
    storeState.isAdmin = true // is_org_admin 在 store 中归并进 isAdmin
    const wrapper = mountPage()
    await flushPromises()

    // 页面本体正常渲染（未因 admin 守卫被挡），且卡片真实挂载。
    expect(wrapper.text()).toContain('数据源')
    expect(wrapper.find('[data-test="connector-health-card"]').exists()).toBe(true)
    expect(mockedOverview).toHaveBeenCalledTimes(1)
    expect(mockedOverview).toHaveBeenCalledWith(7)
    expect(wrapper.text()).toContain('连接器健康')
  })

  it('非管理员挂载同一页面 → 页面正常、卡片不渲染、不发概览请求', async () => {
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.text()).toContain('数据源')
    expect(wrapper.find('[data-test="connector-health-card"]').exists()).toBe(false)
    expect(mockedOverview).not.toHaveBeenCalled()
  })
})
