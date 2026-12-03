/**
 * 批次二十七：连接器表单「同步失败时通知组织管理员」开关。
 *
 * 固定三条契约：
 * - 新建表单默认开启（与后端默认 true 一致）；
 * - 编辑关闭告警的数据源时开关为关；
 * - 创建/更新请求体透传 alert_on_failure（切换后为 false）。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, nextTick } from 'vue'
import { createI18n } from 'vue-i18n'
import { NMessageProvider } from 'naive-ui'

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

const NAIVE_UTC = '2026-12-01T08:00:00'
const SOURCE = {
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
  next_sync_at: NAIVE_UTC,
  last_synced_at: NAIVE_UTC,
  last_status: 'success',
  last_error: null,
  created_at: NAIVE_UTC,
  updated_at: null,
  item_count: 1,
  error_count: 0,
  items: []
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

function alertSwitch(): HTMLElement {
  const element = document.body.querySelector(
    '[data-test="connector-alert-on-failure"]'
  ) as HTMLElement | null
  expect(element).toBeTruthy()
  return element!
}

beforeEach(() => {
  document.body.innerHTML = ''
  mockedList.mockReset()
  mockedCreate.mockReset()
  mockedUpdate.mockReset()
  mockedKbList.mockReset()
  mockedList.mockResolvedValue({
    data: [SOURCE],
    total: 1,
    page: 1,
    page_size: 100
  } as never)
  mockedCreate.mockResolvedValue(SOURCE as never)
  mockedUpdate.mockResolvedValue(SOURCE as never)
  mockedKbList.mockResolvedValue({
    data: [{ id: 'kb-1', name: 'KB1' }],
    total: 1,
    page: 1,
    page_size: 100
  } as never)
})

describe('ConnectorView · 失败告警开关', () => {
  it('新建表单默认开启，并在创建请求中透传 true', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('新建数据源')!.click()
    await flushPromises()
    await nextTick()

    expect(alertSwitch().classList.contains('n-switch--active')).toBe(true)

    await wrapper.find('input[placeholder="例如：产品文档"]').setValue('Docs')
    await wrapper.find('textarea').setValue('https://example.com/docs')
    findButton('保存')!.click()
    await flushPromises()

    expect(mockedCreate).toHaveBeenCalledTimes(1)
    expect(mockedCreate.mock.calls[0][0]).toMatchObject({ alert_on_failure: true })
    wrapper.unmount()
  })

  it('编辑关闭告警的数据源时开关为关，更新请求透传 false', async () => {
    mockedList.mockResolvedValue({
      data: [{ ...SOURCE, alert_on_failure: false }],
      total: 1,
      page: 1,
      page_size: 100
    } as never)
    const wrapper = mountView()
    await flushPromises()

    findButton('编辑')!.click()
    await flushPromises()
    await nextTick()

    expect(alertSwitch().classList.contains('n-switch--active')).toBe(false)

    findButton('保存')!.click()
    await flushPromises()

    expect(mockedUpdate).toHaveBeenCalledTimes(1)
    expect(mockedUpdate.mock.calls[0][1]).toMatchObject({ alert_on_failure: false })
    wrapper.unmount()
  })

  it('切换开关后创建请求带 alert_on_failure=false', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('新建数据源')!.click()
    await flushPromises()
    await nextTick()

    alertSwitch().click()
    await flushPromises()
    await nextTick()
    expect(alertSwitch().classList.contains('n-switch--active')).toBe(false)

    await wrapper.find('input[placeholder="例如：产品文档"]').setValue('Docs')
    await wrapper.find('textarea').setValue('https://example.com/docs')
    findButton('保存')!.click()
    await flushPromises()

    expect(mockedCreate).toHaveBeenCalledTimes(1)
    expect(mockedCreate.mock.calls[0][0]).toMatchObject({ alert_on_failure: false })
    wrapper.unmount()
  })
})
