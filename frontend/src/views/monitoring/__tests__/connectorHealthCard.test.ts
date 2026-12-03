/**
 * 批次三十九：监控页「连接器健康」卡片契约。
 *
 * 判别点：
 * - totals（失败源/错误项/运行中/即将同步）照实渲染；
 * - 失败列表只列 last_status=failed 或 error_count>0 的源，last_error 在
 *   触发器中可见（tooltip 触发器），健康源不出现在失败列表；
 * - error_count>0 才出「重试失败项」按钮；running / 在途时禁用；
 * - 点击重试复用批次三十八 API，成功后必须回读概览（refresh）；
 * - 空态/错误态/截断提示/跳转连接器页。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises, enableAutoUnmount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import naive from 'naive-ui'

import ConnectorHealthCard from '../ConnectorHealthCard.vue'
import { getConnectorHealthOverview } from '@/api/monitoring'
import { retryKnowledgeSourceFailedItems } from '@/api/knowledgeSources'
import zh from '@/locales/zh'

const { messageSpies, routerPush } = vi.hoisted(() => ({
  messageSpies: {
    success: vi.fn(),
    error: vi.fn(),
    warning: vi.fn(),
    info: vi.fn(),
    loading: vi.fn(),
  },
  routerPush: vi.fn(),
}))

vi.mock('@/api/monitoring', () => ({ getConnectorHealthOverview: vi.fn() }))
vi.mock('@/api/knowledgeSources', () => ({ retryKnowledgeSourceFailedItems: vi.fn() }))
vi.mock('@/utils/message', () => ({ useDedupedMessage: () => messageSpies }))
vi.mock('vue-router', () => ({ useRouter: () => ({ push: routerPush }) }))

const mockedOverview = vi.mocked(getConnectorHealthOverview)
const mockedRetry = vi.mocked(retryKnowledgeSourceFailedItems)

const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh } })

const TS = '2026-12-03T01:02:03'

function makeSource(overrides: Record<string, unknown> = {}) {
  return {
    id: 'src-1',
    name: 'Failing Docs',
    source_type: 'url',
    enabled: true,
    last_status: 'failed',
    last_error: 'boom: upstream timeout',
    last_synced_at: TS,
    next_sync_at: TS,
    item_count: 3,
    error_count: 2,
    running: false,
    ...overrides,
  }
}

function makeOverview(overrides: Record<string, unknown> = {}) {
  return {
    totals: { sources: 3, enabled: 3, failing: 2, error_items: 3, running: 1, due_soon: 1 },
    sources: [
      makeSource(),
      makeSource({
        id: 'src-2',
        name: 'Partial GH',
        source_type: 'github',
        last_status: 'partial',
        last_error: 'timeout',
        last_synced_at: null,
        item_count: 1,
        error_count: 1,
        running: true,
      }),
      makeSource({
        id: 'src-3',
        name: 'Healthy Notion',
        source_type: 'notion',
        last_status: 'success',
        last_error: null,
        item_count: 4,
        error_count: 0,
        running: false,
      }),
    ],
    truncated: false,
    ...overrides,
  }
}

function mountCard(orgId: number | null = 7) {
  return mount(ConnectorHealthCard, {
    props: { orgId },
    global: { plugins: [i18n, naive] },
  })
}

enableAutoUnmount(afterEach)

beforeEach(() => {
  document.body.innerHTML = ''
  vi.clearAllMocks()
  mockedOverview.mockResolvedValue({ data: makeOverview() } as never)
  mockedRetry.mockResolvedValue({ reset_count: 2, queued: true } as never)
})

describe('ConnectorHealthCard · totals 与失败源列表', () => {
  it('渲染四个 totals，失败列表只含 failed / error_count>0 的源', async () => {
    const wrapper = mountCard()
    await flushPromises()

    expect(mockedOverview).toHaveBeenCalledTimes(1)
    expect(mockedOverview).toHaveBeenCalledWith(7)
    expect(wrapper.find('[data-test="connector-health-total-failing"]').text()).toBe('2')
    expect(wrapper.find('[data-test="connector-health-total-error-items"]').text()).toBe('3')
    expect(wrapper.find('[data-test="connector-health-total-running"]').text()).toBe('1')
    expect(wrapper.find('[data-test="connector-health-total-due-soon"]').text()).toBe('1')

    const names = wrapper
      .findAll('[data-test="connector-health-source-link"]')
      .map((node) => node.text())
    expect(names).toEqual(['Failing Docs', 'Partial GH'])
    expect(wrapper.text()).not.toContain('Healthy Notion')

    // last_error 出现在 tooltip 触发器上（内容随触发器可见）。
    const errors = wrapper.findAll('[data-test="connector-health-error-text"]')
    expect(errors.map((node) => node.text())).toEqual(['boom: upstream timeout', 'timeout'])
    const counts = wrapper
      .findAll('[data-test="connector-health-error-count"]')
      .map((node) => node.text())
    expect(counts).toEqual(['2', '1'])
  })

  it('error_count=0 的失败源不显示重试按钮；running 源按钮禁用', async () => {
    mockedOverview.mockResolvedValue({
      data: makeOverview({
        sources: [
          makeSource({ id: 'src-zero', name: 'Failed But No Items', error_count: 0 }),
          makeSource({ id: 'src-running', name: 'Running With Errors', error_count: 5, running: true }),
        ],
        totals: { sources: 2, enabled: 2, failing: 2, error_items: 5, running: 1, due_soon: 0 },
      }),
    } as never)

    const wrapper = mountCard()
    await flushPromises()

    const buttons = wrapper.findAll('[data-test="connector-health-retry"]')
    expect(buttons).toHaveLength(1)
    expect(buttons[0].attributes('disabled')).toBeDefined()
    expect(buttons[0].text()).toContain('5')
  })
})

describe('ConnectorHealthCard · 重试失败项', () => {
  it('点击重试 → 调用批次三十八 API + toast + 回读概览', async () => {
    const wrapper = mountCard()
    await flushPromises()

    // src-1：error_count=2、非 running；src-2 running → 首位可用按钮是 src-1。
    const retryButton = wrapper
      .findAll('[data-test="connector-health-retry"]')
      .find((button) => !button.attributes('disabled'))
    expect(retryButton).toBeTruthy()
    await retryButton!.trigger('click')
    await flushPromises()

    expect(mockedRetry).toHaveBeenCalledTimes(1)
    expect(mockedRetry).toHaveBeenCalledWith('src-1')
    expect(messageSpies.success).toHaveBeenCalledTimes(1)
    // 关键：重试成功后刷新概览（服务端 error_count/列表须回读）。
    expect(mockedOverview).toHaveBeenCalledTimes(2)
  })

  it('queued=false / reset_count=0 如实提示，不谎报已排队', async () => {
    mockedRetry.mockResolvedValueOnce({ reset_count: 2, queued: false } as never)
    const wrapper = mountCard()
    await flushPromises()
    const retryButton = wrapper
      .findAll('[data-test="connector-health-retry"]')
      .find((button) => !button.attributes('disabled'))
    await retryButton!.trigger('click')
    await flushPromises()
    expect(messageSpies.info).toHaveBeenCalledTimes(1)
    expect(messageSpies.success).not.toHaveBeenCalled()

    mockedRetry.mockResolvedValueOnce({ reset_count: 0, queued: false } as never)
    const second = wrapper
      .findAll('[data-test="connector-health-retry"]')
      .find((button) => !button.attributes('disabled'))
    await second!.trigger('click')
    await flushPromises()
    expect(messageSpies.info).toHaveBeenCalledTimes(2)
  })

  it('重试 API 失败 → error toast，且不刷新概览', async () => {
    mockedRetry.mockRejectedValueOnce(new Error('network down'))
    const wrapper = mountCard()
    await flushPromises()
    const retryButton = wrapper
      .findAll('[data-test="connector-health-retry"]')
      .find((button) => !button.attributes('disabled'))
    await retryButton!.trigger('click')
    await flushPromises()
    expect(messageSpies.error).toHaveBeenCalledTimes(1)
    expect(mockedOverview).toHaveBeenCalledTimes(1)
  })
})

describe('ConnectorHealthCard · 空/错误/截断/跳转', () => {
  it('组织没有数据源 → 空态（不显示失败列表/健康提示）', async () => {
    mockedOverview.mockResolvedValue({
      data: {
        totals: { sources: 0, enabled: 0, failing: 0, error_items: 0, running: 0, due_soon: 0 },
        sources: [],
        truncated: false,
      },
    } as never)
    const wrapper = mountCard()
    await flushPromises()
    expect(wrapper.find('[data-test="connector-health-empty"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="connector-health-all-healthy"]').exists()).toBe(false)
  })

  it('有源但无失败 → 健康提示；truncated → 明示只展示前 N 条', async () => {
    mockedOverview.mockResolvedValue({
      data: makeOverview({
        sources: [
          makeSource({
            id: 'src-ok',
            name: 'Healthy',
            last_status: 'success',
            last_error: null,
            error_count: 0,
            running: false,
          }),
        ],
        totals: { sources: 130, enabled: 1, failing: 0, error_items: 0, running: 0, due_soon: 0 },
        truncated: true,
      }),
    } as never)
    const wrapper = mountCard()
    await flushPromises()
    expect(wrapper.find('[data-test="connector-health-all-healthy"]').exists()).toBe(true)
    const truncated = wrapper.find('[data-test="connector-health-truncated"]').text()
    expect(truncated).toContain('130')
  })

  it('加载失败 → 内联错误态；点击重试重新请求', async () => {
    mockedOverview.mockRejectedValueOnce(new Error('network down'))
    const wrapper = mountCard()
    await flushPromises()
    expect(wrapper.find('[data-test="connector-health-error"]').exists()).toBe(true)

    mockedOverview.mockResolvedValueOnce({ data: makeOverview() } as never)
    await wrapper.find('[data-test="connector-health-retry-load"]').trigger('click')
    await flushPromises()
    expect(mockedOverview).toHaveBeenCalledTimes(2)
    expect(wrapper.find('[data-test="connector-health-source"]').exists()).toBe(true)
  })

  it('「查看数据源」跳转知识库连接器页', async () => {
    const wrapper = mountCard()
    await flushPromises()
    await wrapper.find('[data-test="connector-health-view-sources"]').trigger('click')
    expect(routerPush).toHaveBeenCalledWith({ name: 'KnowledgeSources' })
  })

  it('orgId 为空时不发请求', async () => {
    const wrapper = mountCard(null)
    await flushPromises()
    expect(mockedOverview).not.toHaveBeenCalled()
  })
})
