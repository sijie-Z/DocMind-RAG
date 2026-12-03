/**
 * 批次二十四：数据源同步历史抽屉（打开/分页/空态/四语文案/UTC→本地）。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, nextTick } from 'vue'
import { createI18n } from 'vue-i18n'
import { NDataTable, NMessageProvider } from 'naive-ui'

import ConnectorView from '../connector.vue'
import zh from '@/locales/zh'
import { listKnowledgeSourceRuns, listKnowledgeSources } from '@/api/knowledgeSources'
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

interface Deferred<T> {
  promise: Promise<T>
  resolve: (value: T) => void
  reject: (reason?: unknown) => void
}

function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

async function clickPaginationPage(label: string) {
  const element = Array.from(document.body.querySelectorAll('.n-pagination-item')).find(
    (node) => node.textContent?.trim() === label
  ) as HTMLElement | undefined
  expect(element).toBeTruthy()
  element!.click()
  await flushPromises()
  await nextTick()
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

  it('快速翻页 2→3 乱序返回：只应用 page=3，loading 正确结束', async () => {
    const page2 = deferred<unknown>()
    const page3 = deferred<unknown>()
    mockedRuns
      .mockResolvedValueOnce({ data: [], total: 45, page: 1, page_size: 20 } as never)
      .mockReturnValueOnce(page2.promise as never)
      .mockReturnValueOnce(page3.promise as never)

    const wrapper = mountView()
    await flushPromises()
    historyButtons()[0].click()
    await flushPromises()
    await nextTick()

    await clickPaginationPage('2')
    await clickPaginationPage('3')
    expect(mockedRuns).toHaveBeenLastCalledWith('src-a', { page: 3, pageSize: 20 })

    // page 3 先返回、page 2 后返回：page 2 的迟到响应必须被序号守卫丢弃。
    page3.resolve({
      data: [{ ...RUN, id: 303, error_code: 'page3' }],
      total: 45,
      page: 3,
      page_size: 20
    })
    await flushPromises()
    page2.resolve({
      data: [{ ...RUN, id: 202, error_code: 'page2' }],
      total: 45,
      page: 2,
      page_size: 20
    })
    await flushPromises()
    await nextTick()

    const text = document.body.textContent ?? ''
    expect(text).toContain('page3')
    expect(text).not.toContain('page2')
    // 迟到响应不得把 loading 留成 true（最终清理由最新请求负责）。
    expect(wrapper.findComponent(NDataTable).props('loading')).toBe(false)
    wrapper.unmount()
  })

  it('切换数据源：从 page=2 切走时重置为 page=1，旧行不残留', async () => {
    mockedRuns.mockImplementation((async (sourceId: string, params: { page?: number }) => {
      if (sourceId === 'src-b') {
        return {
          data: [{ ...RUN, id: 42, trigger: 'scheduled', status: 'success', error_code: null }],
          total: 1,
          page: 1,
          page_size: 20
        }
      }
      return {
        data: [
          {
            ...RUN,
            id: params.page === 2 ? 202 : 101,
            error_code: params.page === 2 ? 'page2' : 'http_404'
          }
        ],
        total: 45,
        page: params.page ?? 1,
        page_size: 20
      }
    }) as never)

    const wrapper = mountView()
    await flushPromises()
    historyButtons()[0].click()
    await flushPromises()
    await nextTick()
    expect(document.body.textContent).toContain('部分失败')

    // 先翻到第 2 页，再在抽屉打开时切到第二个数据源。
    await clickPaginationPage('2')
    expect(mockedRuns).toHaveBeenLastCalledWith('src-a', { page: 2, pageSize: 20 })
    historyButtons()[1].click()
    await flushPromises()
    await nextTick()
    // resetHistory 必须把 page 重置为 1（删除 resetHistory 的变异在此变红）。
    expect(mockedRuns).toHaveBeenLastCalledWith('src-b', { page: 1, pageSize: 20 })
    const text = document.body.textContent ?? ''
    expect(text).toContain('同步历史：Docs B')
    expect(text).toContain('定时')
    expect(text).toContain('成功')
    expect(text).not.toContain('部分失败')
    expect(text).not.toContain('page2')
    wrapper.unmount()
  })

  it('加载失败后切换数据源：旧错误清空并按新源加载成功', async () => {
    mockedRuns.mockImplementation((async (sourceId: string) => {
      if (sourceId === 'src-a') throw new Error('boom')
      return {
        data: [{ ...RUN, id: 7, trigger: 'scheduled', status: 'success', error_code: null }],
        total: 1,
        page: 1,
        page_size: 20
      }
    }) as never)

    const wrapper = mountView()
    await flushPromises()
    historyButtons()[0].click()
    await flushPromises()
    await nextTick()
    expect(document.body.textContent).toContain('加载同步历史失败')
    expect(document.body.textContent).toContain('boom')

    historyButtons()[1].click()
    await flushPromises()
    await nextTick()
    const text = document.body.textContent ?? ''
    expect(text).not.toContain('boom')
    expect(text).not.toContain('加载同步历史失败')
    expect(text).toContain('同步历史：Docs B')
    expect(text).toContain('成功')
    wrapper.unmount()
  })
})
