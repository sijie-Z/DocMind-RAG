/**
 * 批次二十三：数据源页 sitemap 模式接线（列表徽标 / 类型切换 / 校验 / 编辑只读）。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, nextTick } from 'vue'
import { createI18n } from 'vue-i18n'
import { NMessageProvider, NSelect } from 'naive-ui'

import ConnectorView from '../connector.vue'
import zh from '@/locales/zh'
import {
  createKnowledgeSource,
  listKnowledgeSources,
  updateKnowledgeSource
} from '@/api/knowledgeSources'
import { listKnowledgeBases } from '@/api/knowledgeBases'

vi.mock('@/api/knowledgeSources', () => ({
  listKnowledgeSources: vi.fn(),
  getConnectorHealthOverview: vi.fn(),
  createKnowledgeSource: vi.fn(),
  updateKnowledgeSource: vi.fn(),
  deleteKnowledgeSource: vi.fn(),
  runKnowledgeSourceNow: vi.fn(),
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
const mockedCreate = vi.mocked(createKnowledgeSource)
const mockedUpdate = vi.mocked(updateKnowledgeSource)
const mockedKbList = vi.mocked(listKnowledgeBases)

const NAIVE_UTC = '2026-11-08T19:15:33'
const SITEMAP_URL = 'https://example.com/sitemap.xml'

const SITEMAP_SOURCE = {
  id: 'src-sitemap',
  organization_id: 1,
  knowledge_base_id: 'kb-1',
  name: 'Site docs',
  source_type: 'sitemap' as const,
  sitemap_url: SITEMAP_URL,
  urls: [],
  interval_minutes: 60,
  enabled: true,
  created_by: 1,
  next_sync_at: NAIVE_UTC,
  last_synced_at: NAIVE_UTC,
  last_status: 'success' as const,
  last_error: null,
  created_at: NAIVE_UTC,
  updated_at: null,
  item_count: 3,
  error_count: 0,
  items: []
}

const URL_SOURCE = {
  ...SITEMAP_SOURCE,
  id: 'src-url',
  name: 'URL docs',
  source_type: 'url' as const,
  sitemap_url: null,
  urls: ['https://example.com/docs'],
  item_count: 1
}

const PRUNED_ITEM_SOURCE = {
  ...SITEMAP_SOURCE,
  id: 'src-pruned',
  name: 'Pruned site',
  item_count: 1,
  error_count: 0,
  items: [
    {
      id: 9,
      normalized_url: 'https://example.com/gone',
      status: 'not_found' as const,
      error: 'not_in_sitemap',
      retry_count: 0,
      document_id: null,
      last_fetched_at: null
    }
  ]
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

function findButton(text: string) {
  return Array.from(document.body.querySelectorAll('button')).find((button) =>
    button.textContent?.includes(text)
  ) as HTMLButtonElement | undefined
}

function typeSelect(wrapper: ReturnType<typeof mountView>) {
  return wrapper.findAllComponents(NSelect).find((component) =>
    (component.props('options') as Array<{ value: string }> | undefined)?.some(
      (option) => option.value === 'sitemap'
    )
  )
}

beforeEach(() => {
  document.body.innerHTML = ''
  mockedList.mockReset()
  mockedCreate.mockReset()
  mockedUpdate.mockReset()
  mockedKbList.mockReset()
  mockedList.mockResolvedValue({
    data: [SITEMAP_SOURCE, URL_SOURCE],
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
  mockedCreate.mockResolvedValue(SITEMAP_SOURCE as never)
  mockedUpdate.mockResolvedValue(SITEMAP_SOURCE as never)
})

describe('ConnectorView · sitemap 列表展示', () => {
  it('展示类型徽标、sitemap 地址与已发现页面数', async () => {
    const wrapper = mountView()
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('Sitemap')
    expect(text).toContain(SITEMAP_URL)
    expect(text).toContain('已发现 3 个页面')
    // URL 源仍显示 URL 数量，不显示 sitemap 地址。
    expect(text).toContain('1 个 URL')
    wrapper.unmount()
  })

  it('not_found/not_in_sitemap 的错误文案用中性色，不用红色', async () => {
    mockedList.mockResolvedValue({
      data: [PRUNED_ITEM_SOURCE],
      total: 1,
      page: 1,
      page_size: 100
    } as never)
    const wrapper = mountView()
    await flushPromises()
    const expandTrigger = document.body.querySelector(
      '.n-data-table-expand-trigger'
    ) as HTMLElement | null
    expect(expandTrigger).toBeTruthy()
    expandTrigger!.click()
    await flushPromises()
    await nextTick()
    const node = Array.from(document.body.querySelectorAll('p')).find(
      (element) => element.textContent === 'not_in_sitemap'
    )
    expect(node).toBeTruthy()
    expect(node!.className).toContain('text-slate-500')
    expect(node!.className).not.toContain('text-red-600')
    wrapper.unmount()
  })
})

describe('ConnectorView · 创建 sitemap 数据源', () => {
  it('类型切换到 sitemap 后只显示单个地址输入', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('新建数据源')!.click()
    await flushPromises()
    await nextTick()
    expect(wrapper.find('textarea').exists()).toBe(true)
    expect(wrapper.find('input[placeholder="https://example.com/sitemap.xml"]').exists()).toBe(false)

    typeSelect(wrapper)!.vm.$emit('update:value', 'sitemap')
    await nextTick()
    expect(wrapper.find('textarea').exists()).toBe(false)
    expect(wrapper.find('input[placeholder="https://example.com/sitemap.xml"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('单次最多 200 个页面')
    expect(wrapper.text()).toContain('支持 .xml.gz')
    expect(wrapper.text()).toContain('解压后上限 20 MB')
    wrapper.unmount()
  })

  it('sitemap 地址为空时前端早停，不调用创建 API', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('新建数据源')!.click()
    await flushPromises()
    await nextTick()
    typeSelect(wrapper)!.vm.$emit('update:value', 'sitemap')
    await nextTick()
    await wrapper.find('input[placeholder="例如：产品文档"]').setValue('Site')
    findButton('保存')!.click()
    await flushPromises()
    expect(mockedCreate).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('合法 sitemap 提交 source_type/sitemap_url，且 urls 为空数组', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('新建数据源')!.click()
    await flushPromises()
    await nextTick()
    typeSelect(wrapper)!.vm.$emit('update:value', 'sitemap')
    await nextTick()
    await wrapper.find('input[placeholder="例如：产品文档"]').setValue('Site')
    await wrapper.find('input[placeholder="https://example.com/sitemap.xml"]').setValue(SITEMAP_URL)
    findButton('保存')!.click()
    await flushPromises()
    expect(mockedCreate).toHaveBeenCalledTimes(1)
    expect(mockedCreate).toHaveBeenCalledWith(
      expect.objectContaining({
        source_type: 'sitemap',
        sitemap_url: SITEMAP_URL,
        urls: [],
        knowledge_base_id: 'kb-1'
      })
    )
    wrapper.unmount()
  })
})

describe('ConnectorView · 编辑 sitemap 数据源', () => {
  it('类型选择只读，sitemap 地址回填并可保存', async () => {
    const wrapper = mountView()
    await flushPromises()
    const editButtons = Array.from(document.body.querySelectorAll('button')).filter((button) =>
      button.textContent?.includes('编辑')
    )
    editButtons[0].click()
    await flushPromises()
    await nextTick()

    const select = typeSelect(wrapper)!
    expect(select.props('disabled')).toBe(true)
    expect(select.props('value')).toBe('sitemap')
    const input = wrapper.find('input[placeholder="https://example.com/sitemap.xml"]')
    expect(input.exists()).toBe(true)
    expect((input.element as HTMLInputElement).value).toBe(SITEMAP_URL)

    findButton('保存')!.click()
    await flushPromises()
    expect(mockedUpdate).toHaveBeenCalledWith(
      SITEMAP_SOURCE.id,
      expect.objectContaining({ source_type: 'sitemap', sitemap_url: SITEMAP_URL, urls: [] })
    )
    wrapper.unmount()
  })
})
