/**
 * 批次三十九：监控页连接器健康卡片的可见性契约。
 *
 * 口径：与监控页既有 admin 判定同源（userStore.isAdmin = is_superuser ∪
 * is_org_admin）——非管理员不渲染卡片、也不发起概览请求；管理员（组织或平台）
 * 渲染卡片，并以当前组织 id 调用概览 API。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises, enableAutoUnmount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createI18n } from 'vue-i18n'
import naive, { NMessageProvider } from 'naive-ui'

import MonitoringView from '../index.vue'
import {
  getMonitoringDashboard,
  getMonitoringAlerts,
  getMetrics,
  getNotificationStatus,
  getConnectorHealthOverview,
} from '@/api/monitoring'
import { getAuditLogs } from '@/api/user'
import zh from '@/locales/zh'

const { storeState, chartInstances } = vi.hoisted(() => ({
  storeState: { isAdmin: false, currentOrgId: 7 },
  chartInstances: [] as Array<Record<string, ReturnType<typeof vi.fn>>>,
}))

vi.mock('@/stores/user', () => ({ useUserStore: () => storeState }))
vi.mock('@/utils/echarts', () => ({
  default: {
    init: vi.fn(() => {
      const chart = { setOption: vi.fn(), dispose: vi.fn(), resize: vi.fn() }
      chartInstances.push(chart)
      return chart
    }),
  },
}))
vi.mock('@/api/monitoring', () => ({
  getMonitoringDashboard: vi.fn(),
  getMonitoringAlerts: vi.fn(),
  getMetrics: vi.fn(),
  getNotificationStatus: vi.fn(),
  getConnectorHealthOverview: vi.fn(),
}))
vi.mock('@/api/user', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/user')>()
  return { ...actual, getAuditLogs: vi.fn() }
})
vi.mock('@/utils/request', () => ({
  default: { get: vi.fn().mockResolvedValue({ data: { status: 'active', enabled_channels: [] } }) },
}))
vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }))

const mockedOverview = vi.mocked(getConnectorHealthOverview)

const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh } })

const dashboardFixture = () => ({
  data: {
    current: {
      system: { cpu_percent: 20, memory_percent: 50, disk_usage: {}, process_count: 100, load_average: [] },
      application: { active_connections: 1, request_count: 10, error_count: 0, response_time: 12, elasticsearch_health: 'green' },
      knowledge_base: { total_documents: 1, total_chunks: 5, index_size_mb: 0.1, search_requests: 10 },
    },
    trends: { system: [], application: [], knowledge_base: [] },
    alerts: [],
    timestamp: Math.floor(Date.now() / 1000),
  },
})

function mountView() {
  const Host = defineComponent({
    render: () => h(NMessageProvider, null, { default: () => h(MonitoringView) }),
  })
  return mount(Host, {
    global: {
      plugins: [i18n, naive],
    },
  })
}

enableAutoUnmount(afterEach)

beforeEach(() => {
  vi.clearAllMocks()
  storeState.isAdmin = false
  storeState.currentOrgId = 7
  chartInstances.length = 0
  vi.mocked(getMonitoringDashboard).mockResolvedValue(dashboardFixture() as never)
  vi.mocked(getMonitoringAlerts).mockResolvedValue({ data: { alerts: [], total: 0 } } as never)
  vi.mocked(getMetrics).mockResolvedValue({ data: { data: [] } } as never)
  vi.mocked(getNotificationStatus).mockResolvedValue({
    data: { status: 'active', enabled_channels: ['system'] },
  } as never)
  vi.mocked(getAuditLogs).mockResolvedValue({
    data: { success: true, data: { items: [], total: 0 } },
  } as never)
  mockedOverview.mockResolvedValue({
    data: {
      totals: { sources: 1, enabled: 1, failing: 1, error_items: 2, running: 0, due_soon: 0 },
      sources: [
        {
          id: 'src-1',
          name: 'Failing Docs',
          source_type: 'url',
          enabled: true,
          last_status: 'failed',
          last_error: 'boom',
          last_synced_at: '2026-12-03T01:02:03',
          next_sync_at: null,
          item_count: 2,
          error_count: 2,
          running: false,
        },
      ],
      truncated: false,
    },
  } as never)
})

describe('MonitoringView · 连接器健康卡片可见性', () => {
  it('非管理员：不渲染卡片，也不请求概览', async () => {
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('[data-test="connector-health-card"]').exists()).toBe(false)
    expect(mockedOverview).not.toHaveBeenCalled()
    expect(wrapper.text()).not.toContain('连接器健康')
  })

  it('组织管理员：渲染卡片并按当前组织请求概览', async () => {
    storeState.isAdmin = true
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('[data-test="connector-health-card"]').exists()).toBe(true)
    expect(mockedOverview).toHaveBeenCalledTimes(1)
    expect(mockedOverview).toHaveBeenCalledWith(7)
    expect(wrapper.text()).toContain('连接器健康')
  })

  it('平台管理员（isAdmin 同源）同样可见', async () => {
    storeState.isAdmin = true
    storeState.currentOrgId = 3
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('[data-test="connector-health-card"]').exists()).toBe(true)
    expect(mockedOverview).toHaveBeenCalledWith(3)
  })
})
