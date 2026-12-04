/**
 * 公开知识库分析抽屉（批次四十六）判别用例。
 *
 * 变异点：
 * - 分析按钮不请求 API / 用错组织 → 请求断言红；
 * - 空态判断写反（有数据仍显示空态）→ 空态用例红；
 * - 加载失败不可重试 → 错误/重试用例红；
 * - 撤销后的发布隐藏分析入口 → 禁用态用例红（历史统计仍应可读）；
 * - 柱状图不渲染 → 图表断言红。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { createPinia, setActivePinia } from 'pinia'
import en from '@/locales/en'
import { useUserStore } from '@/stores/user'

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  analytics: vi.fn(),
  listKnowledgeBases: vi.fn(),
}))

vi.mock('@/api/publicKb', () => ({
  publicKbApi: {
    list: mocks.list,
    analytics: mocks.analytics,
  },
  publicKbPublicApi: { get: vi.fn(), search: vi.fn(), chat: vi.fn() },
}))

vi.mock('@/api/knowledgeBases', () => ({
  listKnowledgeBases: mocks.listKnowledgeBases,
}))

import PublicKbPanel from '../PublicKbPanel.vue'

const i18n = createI18n({ legacy: false, locale: 'en', messages: { en } })

const publication = {
  id: 'pub-1',
  knowledge_base_id: 'kb-1',
  knowledge_base_name: 'Contract KB',
  title: 'Public policy KB',
  description: null,
  enabled: true,
  active: true,
  chat_enabled: true,
  daily_token_budget: 1000,
  expires_at: null,
  revoked_at: null,
  created_at: '2026-11-27T10:00:00Z',
  document_count: 1,
}

function analyticsPayload(totals = { views: 12, chat_requests: 3, chat_messages: 6, tokens: 190 }) {
  const series = Array.from({ length: 30 }, (_, index) => ({
    day: `2026-11-${String(index + 1).padStart(2, '0')}`,
    views: index === 29 ? totals.views : 0,
    chat_requests: index === 29 ? totals.chat_requests : 0,
    chat_messages: index === 29 ? totals.chat_messages : 0,
    tokens: index === 29 ? totals.tokens : 0,
  }))
  return { days: 30, totals, series }
}

function mountPanel() {
  const pinia = createPinia()
  setActivePinia(pinia)
  useUserStore().setCurrentOrganization(1)
  return mount(PublicKbPanel, { global: { plugins: [i18n, pinia] } })
}

beforeEach(() => {
  vi.clearAllMocks()
  mocks.list.mockResolvedValue([publication])
  mocks.listKnowledgeBases.mockResolvedValue({ data: [], total: 0, page: 1, page_size: 100 })
  mocks.analytics.mockResolvedValue(analyticsPayload())
})

describe('PublicKbPanel analytics (batch 46)', () => {
  it('打开分析：按当前组织请求最近 30 天，展示 totals 与按日柱状图', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    await wrapper.find('[data-testid="public-kb-analytics-pub-1"]').trigger('click')
    await flushPromises()

    expect(mocks.analytics).toHaveBeenCalledWith(1, 'pub-1', 30)
    expect(wrapper.find('[data-testid="public-kb-analytics-dialog"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="public-kb-analytics-views"]').text()).toBe('12')
    expect(wrapper.find('[data-testid="public-kb-analytics-chat-requests"]').text()).toBe('3')
    expect(wrapper.find('[data-testid="public-kb-analytics-chat-messages"]').text()).toBe('6')
    expect(wrapper.find('[data-testid="public-kb-analytics-tokens"]').text()).toBe('190')
    expect(wrapper.find('[data-testid="public-kb-analytics-chart"]').exists()).toBe(true)
    expect(wrapper.findAll('[data-testid="public-kb-analytics-chart"] rect').length).toBe(60)
    // 钉住已知日期的每个系列值：互换 views / chat_requests 必须红。
    const lastDay = '2026-11-30'
    expect(
      wrapper.find(`[data-series="views"][data-day="${lastDay}"]`).attributes('data-value'),
    ).toBe('12')
    expect(
      wrapper
        .find(`[data-series="chat_requests"][data-day="${lastDay}"]`)
        .attributes('data-value'),
    ).toBe('3')
    expect(wrapper.findAll('[data-series="views"]').length).toBe(30)
    expect(wrapper.findAll('[data-series="chat_requests"]').length).toBe(30)
    expect(wrapper.find('[data-testid="public-kb-analytics-empty"]').exists()).toBe(false)
  })

  it('空态：30 天全零时展示空提示且不渲染柱状图', async () => {
    mocks.analytics.mockResolvedValue(
      analyticsPayload({ views: 0, chat_requests: 0, chat_messages: 0, tokens: 0 }),
    )
    const wrapper = mountPanel()
    await flushPromises()
    await wrapper.find('[data-testid="public-kb-analytics-pub-1"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="public-kb-analytics-empty"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="public-kb-analytics-chart"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="public-kb-analytics-views"]').text()).toBe('0')
  })

  it('加载失败展示错误并可重试成功', async () => {
    mocks.analytics.mockRejectedValueOnce(new Error('boom'))
    const wrapper = mountPanel()
    await flushPromises()
    await wrapper.find('[data-testid="public-kb-analytics-pub-1"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="public-kb-analytics-error"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="public-kb-analytics-totals"]').exists()).toBe(false)

    await wrapper.find('[data-testid="public-kb-analytics-retry"]').trigger('click')
    await flushPromises()

    expect(mocks.analytics).toHaveBeenCalledTimes(2)
    expect(wrapper.find('[data-testid="public-kb-analytics-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="public-kb-analytics-views"]').text()).toBe('12')
  })

  it('已撤销/停用的发布仍可查看历史分析', async () => {
    mocks.list.mockResolvedValue([
      { ...publication, enabled: false, active: false, revoked_at: '2026-12-01T00:00:00Z' },
    ])
    const wrapper = mountPanel()
    await flushPromises()

    const button = wrapper.find('[data-testid="public-kb-analytics-pub-1"]')
    expect(button.exists()).toBe(true)
    await button.trigger('click')
    await flushPromises()

    expect(mocks.analytics).toHaveBeenCalledWith(1, 'pub-1', 30)
    expect(wrapper.find('[data-testid="public-kb-analytics-views"]').text()).toBe('12')
  })
})
