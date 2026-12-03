/**
 * 批次二十二：数据源页（connector.vue）视图契约。
 *
 * 固定三条仅靠纯函数测试无法覆盖的接线：
 * - 后端 naive UTC 时间必须经 formatConnectorTime 按 UTC 解析后本地展示；
 * - 表单 URL 超长时前端早停，不发创建请求；输入框上下限来自共享常量；
 * - item 的 retry_count / error 在展开行可见。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, nextTick } from 'vue'
import { createI18n } from 'vue-i18n'
import { NInputNumber, NMessageProvider } from 'naive-ui'

import ConnectorView from '../connector.vue'
import zh from '@/locales/zh'
import { createKnowledgeSource, listKnowledgeSources } from '@/api/knowledgeSources'
import { listKnowledgeBases } from '@/api/knowledgeBases'
import {
  CONNECTOR_MAX_INTERVAL_MINUTES,
  CONNECTOR_MAX_URL_LENGTH,
  CONNECTOR_MIN_INTERVAL_MINUTES
} from '@/utils/connectorForm'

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
const mockedCreate = vi.mocked(createKnowledgeSource)
const mockedKbList = vi.mocked(listKnowledgeBases)

const NAIVE_UTC = '2026-11-08T19:15:33'
const LOCAL_DISPLAY = new Date(`${NAIVE_UTC}Z`).toLocaleString()

const SOURCE = {
  id: 'src-1',
  organization_id: 1,
  knowledge_base_id: 'kb-1',
  name: 'Docs',
  urls: ['https://example.com/docs'],
  interval_minutes: 60,
  enabled: true,
  created_by: 1,
  next_sync_at: NAIVE_UTC,
  last_synced_at: NAIVE_UTC,
  last_status: 'failed',
  last_error: '1 个 URL 同步失败',
  created_at: NAIVE_UTC,
  updated_at: null,
  item_count: 1,
  error_count: 1,
  items: [
    {
      id: 1,
      normalized_url: 'https://example.com/docs',
      status: 'error',
      error: 'fetch_error: timeout',
      retry_count: 2,
      document_id: null,
      last_fetched_at: NAIVE_UTC
    }
  ]
}

const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh } })

const Host = defineComponent({
  render: () =>
    h(NMessageProvider, null, { default: () => h(ConnectorView) })
})

function mountView() {
  return mount(Host, {
    attachTo: document.body,
    global: {
      plugins: [i18n],
      // NModal 默认 teleport 到 body；stub 掉 teleport 让表单位于 wrapper 内。
      stubs: { teleport: true }
    }
  })
}

function findButton(text: string) {
  return Array.from(document.body.querySelectorAll('button')).find((button) =>
    button.textContent?.includes(text)
  ) as HTMLButtonElement | undefined
}

beforeEach(() => {
  document.body.innerHTML = ''
  mockedList.mockReset()
  mockedCreate.mockReset()
  mockedKbList.mockReset()
  mockedList.mockResolvedValue({ data: [SOURCE], total: 1, page: 1, page_size: 100 } as never)
  mockedKbList.mockResolvedValue({
    data: [{ id: 'kb-1', name: 'KB1' }],
    total: 1,
    page: 1,
    page_size: 100
  } as never)
})

describe('ConnectorView · 时间显示', () => {
  it('naive UTC 按 UTC 解析后本地展示（不是把它当本地时间）', async () => {
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.text()).toContain(LOCAL_DISPLAY)
    wrapper.unmount()
  })

  it('展开行显示 item 错误与 retry_count', async () => {
    const wrapper = mountView()
    await flushPromises()
    const expandTrigger = document.body.querySelector(
      '.n-data-table-expand-trigger'
    ) as HTMLElement | null
    expect(expandTrigger).toBeTruthy()
    expandTrigger!.click()
    await flushPromises()
    await nextTick()
    expect(wrapper.text()).toContain('fetch_error: timeout')
    expect(wrapper.text()).toContain('已重试 2 次')
    wrapper.unmount()
  })
})

describe('ConnectorView · 表单上限', () => {
  it('间隔输入框绑定共享 min/max 常量', async () => {
    const wrapper = mountView()
    await flushPromises()
    const createButton = findButton('新建数据源')
    expect(createButton).toBeTruthy()
    createButton!.click()
    await flushPromises()
    await nextTick()
    const numberInputs = wrapper.findAllComponents(NInputNumber)
    expect(numberInputs.length).toBeGreaterThan(0)
    expect(numberInputs[0].props('min')).toBe(CONNECTOR_MIN_INTERVAL_MINUTES)
    expect(numberInputs[0].props('max')).toBe(CONNECTOR_MAX_INTERVAL_MINUTES)
    wrapper.unmount()
  })

  it('URL 超过上限时前端早停，不调用创建 API', async () => {
    const wrapper = mountView()
    await flushPromises()
    const createButton = findButton('新建数据源')
    createButton!.click()
    await flushPromises()
    await nextTick()

    const nameInput = wrapper.find('input[placeholder="例如：产品文档"]')
    expect(nameInput.exists()).toBe(true)
    await nameInput.setValue('Overlong')
    const overlong = `https://example.com/${'a'.repeat(CONNECTOR_MAX_URL_LENGTH)}`
    await wrapper.find('textarea').setValue(overlong)
    const saveButton = findButton('保存')
    expect(saveButton).toBeTruthy()
    saveButton!.click()
    await flushPromises()
    expect(mockedCreate).not.toHaveBeenCalled()
    wrapper.unmount()
  })
})
