/**
 * 批次二十九：数据源页 Notion 模式（类型切换 / 字段 / 校验 / 令牌语义 / 徽标）。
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

const NAIVE_UTC = '2026-12-02T08:00:00'
const ROOT = '0123456789abcdef0123456789abcdef'
const CHILD = 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'

const NOTION_SOURCE = {
  id: 'src-notion',
  organization_id: 1,
  knowledge_base_id: 'kb-1',
  name: 'Notion docs',
  source_type: 'notion' as const,
  sitemap_url: null,
  notion_page_ids: [ROOT],
  has_notion_token: true,
  urls: [],
  interval_minutes: 60,
  enabled: true,
  alert_on_failure: true,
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
  ...NOTION_SOURCE,
  id: 'src-url',
  name: 'URL docs',
  source_type: 'url' as const,
  notion_page_ids: [],
  has_notion_token: false,
  urls: ['https://example.com/docs'],
  item_count: 1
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
      (option) => option.value === 'notion'
    )
  )
}

function tokenInput(wrapper: ReturnType<typeof mountView>) {
  return wrapper.find('input[placeholder="ntn_... / secret_..."]')
}

beforeEach(() => {
  document.body.innerHTML = ''
  mockedList.mockReset()
  mockedCreate.mockReset()
  mockedUpdate.mockReset()
  mockedKbList.mockReset()
  mockedList.mockResolvedValue({
    data: [NOTION_SOURCE, URL_SOURCE],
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
  mockedCreate.mockResolvedValue(NOTION_SOURCE as never)
  mockedUpdate.mockResolvedValue(NOTION_SOURCE as never)
})

describe('ConnectorView · Notion 列表展示', () => {
  it('展示 Notion 徽标、根页面数与已发现数量', async () => {
    const wrapper = mountView()
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('Notion')
    expect(text).toContain('1 个根页面')
    expect(text).toContain('已发现 3 个页面')
    expect(text).toContain('1 个 URL')
    wrapper.unmount()
  })
})

describe('ConnectorView · 创建 Notion 数据源', () => {
  it('类型选择包含 Notion，切换后显示页面 ID 与 token 字段', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('新建数据源')!.click()
    await flushPromises()
    await nextTick()

    typeSelect(wrapper)!.vm.$emit('update:value', 'notion')
    await nextTick()

    expect(wrapper.find('textarea').exists()).toBe(true)
    expect(tokenInput(wrapper).exists()).toBe(true)
    expect(wrapper.text()).toContain('递归发现子页面')
    wrapper.unmount()
  })

  it('页面 ID 不合法时前端早停，不调用创建 API', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('新建数据源')!.click()
    await flushPromises()
    await nextTick()
    typeSelect(wrapper)!.vm.$emit('update:value', 'notion')
    await nextTick()

    await wrapper.find('input[placeholder="例如：产品文档"]').setValue('Notion docs')
    await wrapper.find('textarea').setValue('not-a-page-id')
    await tokenInput(wrapper).setValue('ntn_TEST_TOKEN')
    findButton('保存')!.click()
    await flushPromises()
    expect(mockedCreate).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('token 缺失时前端早停，不调用创建 API', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('新建数据源')!.click()
    await flushPromises()
    await nextTick()
    typeSelect(wrapper)!.vm.$emit('update:value', 'notion')
    await nextTick()

    await wrapper.find('input[placeholder="例如：产品文档"]').setValue('Notion docs')
    await wrapper.find('textarea').setValue(ROOT)
    findButton('保存')!.click()
    await flushPromises()
    expect(mockedCreate).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('合法输入提交 notion_page_ids、一次性 token 与空 urls', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('新建数据源')!.click()
    await flushPromises()
    await nextTick()
    typeSelect(wrapper)!.vm.$emit('update:value', 'notion')
    await nextTick()

    await wrapper.find('input[placeholder="例如：产品文档"]').setValue('Notion docs')
    await wrapper.find('textarea').setValue(`${ROOT}\n${CHILD}`)
    await tokenInput(wrapper).setValue('ntn_TEST_TOKEN')
    findButton('保存')!.click()
    await flushPromises()

    expect(mockedCreate).toHaveBeenCalledTimes(1)
    expect(mockedCreate).toHaveBeenCalledWith(
      expect.objectContaining({
        source_type: 'notion',
        notion_page_ids: [ROOT, CHILD],
        notion_token: 'ntn_TEST_TOKEN',
        urls: [],
        knowledge_base_id: 'kb-1'
      })
    )
    wrapper.unmount()
  })
})

describe('ConnectorView · 编辑 Notion 数据源', () => {
  it('类型只读、字段回填、令牌留空且不提交 notion_token', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('编辑')!.click()
    await flushPromises()
    await nextTick()

    const select = typeSelect(wrapper)!
    expect(select.props('disabled')).toBe(true)
    expect(select.props('value')).toBe('notion')
    expect((wrapper.find('textarea').element as HTMLTextAreaElement).value).toBe(ROOT)
    expect((tokenInput(wrapper).element as HTMLInputElement).value).toBe('')
    expect(wrapper.text()).toContain('已保存令牌')

    findButton('保存')!.click()
    await flushPromises()

    expect(mockedUpdate).toHaveBeenCalledTimes(1)
    const payload = mockedUpdate.mock.calls[0][1] as Record<string, unknown>
    expect(payload).toMatchObject({
      source_type: 'notion',
      notion_page_ids: [ROOT],
      urls: []
    })
    expect('notion_token' in payload).toBe(false)
    expect('clear_notion_token' in payload).toBe(false)
    wrapper.unmount()
  })

  it('清除令牌开关提交 clear_notion_token=true', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('编辑')!.click()
    await flushPromises()
    await nextTick()

    const clearSwitch = document.body.querySelector(
      '[data-test="connector-notion-clear-token"]'
    ) as HTMLElement | null
    expect(clearSwitch).toBeTruthy()
    clearSwitch!.click()
    await flushPromises()
    await nextTick()

    findButton('保存')!.click()
    await flushPromises()

    expect(mockedUpdate).toHaveBeenCalledTimes(1)
    const payload = mockedUpdate.mock.calls[0][1] as Record<string, unknown>
    expect(payload.clear_notion_token).toBe(true)
    expect('notion_token' in payload).toBe(false)
    wrapper.unmount()
  })

  it('输入新令牌后清除开关禁用，不会同时提交两者', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('编辑')!.click()
    await flushPromises()
    await nextTick()

    const clearSwitch = document.body.querySelector(
      '[data-test="connector-notion-clear-token"]'
    ) as HTMLElement | null
    expect(clearSwitch).toBeTruthy()
    await tokenInput(wrapper).setValue('ntn_NEW_TOKEN')
    await nextTick()
    expect(clearSwitch!.classList.contains('n-switch--disabled')).toBe(true)

    findButton('保存')!.click()
    await flushPromises()

    expect(mockedUpdate).toHaveBeenCalledTimes(1)
    const payload = mockedUpdate.mock.calls[0][1] as Record<string, unknown>
    expect(payload.notion_token).toBe('ntn_NEW_TOKEN')
    expect('clear_notion_token' in payload).toBe(false)
    wrapper.unmount()
  })

  it('先开启清除再输入新令牌会关闭清除，避免 422 组合', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('编辑')!.click()
    await flushPromises()
    await nextTick()

    const clearSwitch = document.body.querySelector(
      '[data-test="connector-notion-clear-token"]'
    ) as HTMLElement | null
    expect(clearSwitch).toBeTruthy()
    clearSwitch!.click()
    await flushPromises()
    await nextTick()
    await tokenInput(wrapper).setValue('ntn_AFTER_CLEAR')
    await nextTick()
    expect(clearSwitch!.classList.contains('n-switch--active')).toBe(false)

    findButton('保存')!.click()
    await flushPromises()

    expect(mockedUpdate).toHaveBeenCalledTimes(1)
    const payload = mockedUpdate.mock.calls[0][1] as Record<string, unknown>
    expect(payload.notion_token).toBe('ntn_AFTER_CLEAR')
    expect('clear_notion_token' in payload).toBe(false)
    wrapper.unmount()
  })
})
