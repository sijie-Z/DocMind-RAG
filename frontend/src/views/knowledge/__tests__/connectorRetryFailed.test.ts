/**
 * 批次三十八：数据源页「重试失败项」按钮契约。
 *
 * 固定接线：仅 error_count>0 显示；同步进行中禁用；点击调用 retry-failed API；
 * toast 如实区分「已重置并排队 / 已重置但未排队 / 无失败项」；请求在途防重复。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, nextTick } from 'vue'
import { createI18n } from 'vue-i18n'
import { NMessageProvider } from 'naive-ui'

import ConnectorView from '../connector.vue'
import zh from '@/locales/zh'
import { listKnowledgeSources, retryKnowledgeSourceFailedItems } from '@/api/knowledgeSources'
import { listKnowledgeBases } from '@/api/knowledgeBases'

vi.mock('@/api/knowledgeSources', () => ({
  listKnowledgeSources: vi.fn(),
  getConnectorHealthOverview: vi.fn(),
  createKnowledgeSource: vi.fn(),
  updateKnowledgeSource: vi.fn(),
  deleteKnowledgeSource: vi.fn(),
  runKnowledgeSourceNow: vi.fn(),
  listKnowledgeSourceRuns: vi.fn(),
  retryKnowledgeSourceFailedItems: vi.fn()
}))
vi.mock('@/api/knowledgeBases', () => ({
  listKnowledgeBases: vi.fn()
}))

// 批次三十九：数据源页顶部健康卡按管理员可见；本组用例聚焦既有页面契约，
// 以非管理员 store 保持卡片隐藏（不触发额外请求）。
vi.mock('@/stores/user', () => ({
  useUserStore: () => ({ isAdmin: false, currentOrgId: 1 })
}))

const mockedList = vi.mocked(listKnowledgeSources)
const mockedRetry = vi.mocked(retryKnowledgeSourceFailedItems)
const mockedKbList = vi.mocked(listKnowledgeBases)

const NAV = '2026-11-08T19:15:33'

function makeSource(overrides: Record<string, unknown> = {}) {
  return {
    id: 'src-1',
    organization_id: 1,
    knowledge_base_id: 'kb-1',
    name: 'Docs',
    source_type: 'url',
    sitemap_url: null,
    urls: ['https://example.com/docs'],
    interval_minutes: 60,
    enabled: true,
    alert_on_failure: true,
    created_by: 1,
    next_sync_at: NAV,
    last_synced_at: NAV,
    last_status: 'failed',
    last_error: '1 个 URL 同步失败',
    created_at: NAV,
    updated_at: null,
    item_count: 1,
    error_count: 1,
    items: [],
    ...overrides
  }
}

const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh } })

const Host = defineComponent({
  render: () => h(NMessageProvider, null, { default: () => h(ConnectorView) })
})

function mountView() {
  return mount(Host, {
    attachTo: document.body,
    global: {
      plugins: [i18n],
      stubs: { teleport: true }
    }
  })
}

function findRetryButton(): HTMLButtonElement | null {
  return document.body.querySelector(
    '[data-test="connector-retry-failed"]'
  ) as HTMLButtonElement | null
}

beforeEach(() => {
  document.body.innerHTML = ''
  mockedList.mockReset()
  mockedRetry.mockReset()
  mockedKbList.mockReset()
  mockedKbList.mockResolvedValue({
    data: [{ id: 'kb-1', name: 'KB1' }],
    total: 1,
    page: 1,
    page_size: 100
  } as never)
  mockedList.mockResolvedValue({
    data: [makeSource()],
    total: 1,
    page: 1,
    page_size: 100
  } as never)
})

describe('ConnectorView · 重试失败项按钮', () => {
  it('仅 error_count>0 时显示，并带异常数量', async () => {
    const wrapper = mountView()
    await flushPromises()
    const button = findRetryButton()
    expect(button).toBeTruthy()
    expect(button!.textContent).toContain('重试失败项（1）')
    wrapper.unmount()

    mockedList.mockResolvedValue({
      data: [makeSource({ error_count: 0, last_status: 'success', last_error: null })],
      total: 1,
      page: 1,
      page_size: 100
    } as never)
    const clean = mountView()
    await flushPromises()
    expect(findRetryButton()).toBeNull()
    clean.unmount()
  })

  it('同步进行中禁用按钮', async () => {
    mockedList.mockResolvedValue({
      data: [makeSource({ last_status: 'running' })],
      total: 1,
      page: 1,
      page_size: 100
    } as never)
    const wrapper = mountView()
    await flushPromises()
    const button = findRetryButton()
    expect(button).toBeTruthy()
    expect(button!.disabled).toBe(true)
    wrapper.unmount()
  })

  it('点击调用 retry-failed API，并 toast 已重置且已排队', async () => {
    mockedRetry.mockResolvedValue({ reset_count: 1, queued: true })
    const wrapper = mountView()
    await flushPromises()
    findRetryButton()!.click()
    await flushPromises()
    await nextTick()
    expect(mockedRetry).toHaveBeenCalledWith('src-1')
    expect(document.body.textContent).toContain('已重置 1 个失败项并排队同步')
    wrapper.unmount()
  })

  it('queued=false 时如实提示未排队（不谎报已触发同步）', async () => {
    mockedRetry.mockResolvedValue({ reset_count: 2, queued: false })
    mockedList.mockResolvedValue({
      data: [makeSource({ error_count: 2 })],
      total: 1,
      page: 1,
      page_size: 100
    } as never)
    const wrapper = mountView()
    await flushPromises()
    findRetryButton()!.click()
    await flushPromises()
    await nextTick()
    expect(document.body.textContent).toContain('已重置 2 个失败项，但未排队同步')
    expect(document.body.textContent).not.toContain('已重置 2 个失败项并排队同步')
    wrapper.unmount()
  })

  it('请求在途时禁用并忽略重复点击', async () => {
    let resolveRetry: (value: { reset_count: number; queued: boolean }) => void = () => {}
    mockedRetry.mockReturnValue(
      new Promise((resolve) => {
        resolveRetry = resolve
      }) as never
    )
    const wrapper = mountView()
    await flushPromises()
    const button = findRetryButton()!
    button.click()
    await flushPromises()
    expect(button.disabled).toBe(true)
    button.click()
    await flushPromises()
    expect(mockedRetry).toHaveBeenCalledTimes(1)
    resolveRetry({ reset_count: 1, queued: true })
    await flushPromises()
    await nextTick()
    wrapper.unmount()
  })
})
