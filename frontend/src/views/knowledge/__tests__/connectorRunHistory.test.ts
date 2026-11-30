/**
 * 批次二十四：数据源同步历史抽屉（打开/分页/空态/四语文案/UTC→本地）。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, nextTick } from 'vue'
import { createI18n } from 'vue-i18n'
import { NMessageProvider } from 'naive-ui'

import ConnectorView from '../connector.vue'
import zh from '@/locales/zh'
import { listKnowledgeSourceRuns, listKnowledgeSources } from '@/api/knowledgeSources'
import { listKnowledgeBases } from '@/api/knowledgeBases'

vi.mock('@/api/knowledgeSources', () => ({
  listKnowledgeSources: vi.fn(),
  createKnowledgeSource: vi.fn(),
  updateKnowledgeSource: vi.fn(),
  deleteKnowledgeSource: vi.fn(),
  runKnowledgeSourceNow: vi.fn(),
  listKnowledgeSourceRuns: vi.fn()
}))
vi.mock('@/api/knowledgeBases', () => ({
  listKnowledgeBases: vi.fn()
}))

const mockedList = vi.mocked(listKnowledgeSources)
const mockedRuns = vi.mocked(listKnowledgeSourceRuns)
const mockedKbList = vi.mocked(listKnowledgeBases)

const NAIVE_UTC = '2026-11-08T19:15:33'
const LOCAL_DISPLAY = new Date(`${NAIVE_UTC}Z`).toLocaleString()

const SOURCE_A = {
  id: 'src-a',
  organization_id: 1,
  knowledge_base_id: 'kb-1',
  name: 'Docs A',
  source_type: 'url' as const,
  sitemap_url: null,
  urls: ['https://example.com/docs'],
  interval_minutes: 60,
  enabled: true,
  created_by: 1,
  next_sync_at: NAIVE_UTC,
  last_synced_at: NAIVE_UTC,
  last_status: 'success' as const,
  last_error: null,
  created_at: NAIVE_UTC,
  updated_at: null,
  item_count: 1,
  error_count: 0,
  items: []
}

const SOURCE_B = { ...SOURCE_A, id: 'src-b', name: 'Docs B' }

const RUN = {
  id: 9,
  trigger: 'manual' as const,
  status: 'partial' as const,
  started_at: NAIVE_UTC,
  finished_at: NAIVE_UTC,
  ok: 2,
  unchanged: 1,
  failed: 1,
  pruned: 3,
  error_code: 'http_404',
  error_summary: 'http_404'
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

function historyButtons() {
  return Array.from(document.body.querySelectorAll('button')).filter((button) =>
    button.textContent?.includes('同步历史')
  ) as HTMLButtonElement[]
}

beforeEach(() => {
  document.body.innerHTML = ''
  mockedList.mockReset()
  mockedRuns.mockReset()
  mockedKbList.mockReset()
  mockedList.mockResolvedValue({
    data: [SOURCE_A, SOURCE_B],
    total: 2,
    page: 1,
    page_size: 100
  } as never)
  mockedKbList.mockResolvedValue({
    data: [{ id: 'kb-1', name: 'KB1' }],
    total: 1,
    page: 1,
    page_size: 100
  } as never)
  mockedRuns.mockResolvedValue({
    data: [RUN],
    total: 1,
    page: 1,
    page_size: 20
  } as never)
})

describe('ConnectorView · 同步历史', () => {
  it('行操作打开历史抽屉：UTC→本地、触发/状态文案、计数与错误码', async () => {
    const wrapper = mountView()
    await flushPromises()
    historyButtons()[0].click()
    await flushPromises()
    await nextTick()

    expect(mockedRuns).toHaveBeenCalledWith('src-a', { page: 1, pageSize: 20 })
    const text = document.body.textContent ?? ''
    expect(text).toContain('同步历史：Docs A')
    expect(text).toContain('手动')
    expect(text).toContain('部分失败')
    expect(text).toContain('2 / 1 / 1 / 3')
    expect(text).toContain('http_404')
    expect(text).toContain(LOCAL_DISPLAY)
    wrapper.unmount()
  })

  it('空态：没有运行记录时展示空态文案而不是空表', async () => {
    mockedRuns.mockResolvedValue({ data: [], total: 0, page: 1, page_size: 20 } as never)
    const wrapper = mountView()
    await flushPromises()
    historyButtons()[0].click()
    await flushPromises()
    await nextTick()
    expect(document.body.textContent).toContain('暂无同步记录')
    expect(document.body.querySelector('[data-test="knowledge-source-run-history"]')).toBeNull()
    wrapper.unmount()
  })

  it('服务端分页：翻页用 page=2 重新请求', async () => {
    mockedRuns.mockResolvedValue({
      data: [RUN],
      total: 45,
      page: 1,
      page_size: 20
    } as never)
    const wrapper = mountView()
    await flushPromises()
    historyButtons()[0].click()
    await flushPromises()
    await nextTick()

    const pageTwo = Array.from(document.body.querySelectorAll('.n-pagination-item')).find(
      (element) => element.textContent?.trim() === '2'
    ) as HTMLElement | undefined
    expect(pageTwo).toBeTruthy()
    pageTwo!.click()
    await flushPromises()
    expect(mockedRuns).toHaveBeenLastCalledWith('src-a', { page: 2, pageSize: 20 })
    wrapper.unmount()
  })

  it('切换数据源：状态重置并按新 source_id 请求，旧行不残留', async () => {
    mockedRuns.mockImplementation((async (sourceId: string) => {
      if (sourceId === 'src-b') {
        return {
          data: [{ ...RUN, id: 42, trigger: 'scheduled', status: 'success', error_code: null }],
          total: 1,
          page: 1,
          page_size: 20
        }
      }
      return { data: [RUN], total: 1, page: 1, page_size: 20 }
    }) as never)

    const wrapper = mountView()
    await flushPromises()
    historyButtons()[0].click()
    await flushPromises()
    await nextTick()
    expect(document.body.textContent).toContain('部分失败')

    // 抽屉仍打开时直接切到第二个数据源（模拟行操作切换）。
    historyButtons()[1].click()
    await flushPromises()
    await nextTick()
    expect(mockedRuns).toHaveBeenLastCalledWith('src-b', { page: 1, pageSize: 20 })
    const text = document.body.textContent ?? ''
    expect(text).toContain('同步历史：Docs B')
    expect(text).toContain('定时')
    expect(text).toContain('成功')
    expect(text).not.toContain('部分失败')
    wrapper.unmount()
  })
})
