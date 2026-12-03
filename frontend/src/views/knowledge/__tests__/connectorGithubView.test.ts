/**
 * 批次二十八：数据源页 GitHub 模式（类型切换 / 字段 / 校验 / 令牌语义 / 徽标）。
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
const REPO = 'acme/docs'

const GITHUB_SOURCE = {
  id: 'src-github',
  organization_id: 1,
  knowledge_base_id: 'kb-1',
  name: 'GitHub docs',
  source_type: 'github' as const,
  sitemap_url: null,
  github_repo: REPO,
  github_branch: 'main',
  github_paths: ['docs'],
  has_github_token: true,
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
  item_count: 2,
  error_count: 0,
  items: []
}

const URL_SOURCE = {
  ...GITHUB_SOURCE,
  id: 'src-url',
  name: 'URL docs',
  source_type: 'url' as const,
  github_repo: null,
  github_branch: null,
  github_paths: [],
  has_github_token: false,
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
      (option) => option.value === 'github'
    )
  )
}

function repoInput(wrapper: ReturnType<typeof mountView>) {
  return wrapper.find('input[placeholder="owner/name，例如 docmind/docs"]')
}

function branchInput(wrapper: ReturnType<typeof mountView>) {
  return wrapper.find('input[placeholder="main"]')
}

function tokenInput(wrapper: ReturnType<typeof mountView>) {
  return wrapper.find('input[placeholder="ghp_... / github_pat_..."]')
}

beforeEach(() => {
  document.body.innerHTML = ''
  mockedList.mockReset()
  mockedCreate.mockReset()
  mockedUpdate.mockReset()
  mockedKbList.mockReset()
  mockedList.mockResolvedValue({
    data: [GITHUB_SOURCE, URL_SOURCE],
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
  mockedCreate.mockResolvedValue(GITHUB_SOURCE as never)
  mockedUpdate.mockResolvedValue(GITHUB_SOURCE as never)
})

describe('ConnectorView · GitHub 列表展示', () => {
  it('展示 GitHub 徽标、repo@branch 与已发现数量', async () => {
    const wrapper = mountView()
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('GitHub')
    expect(text).toContain('acme/docs@main')
    expect(text).toContain('已发现 2 个页面')
    expect(text).toContain('1 个 URL')
    wrapper.unmount()
  })
})

describe('ConnectorView · 创建 GitHub 数据源', () => {
  it('类型选择包含 GitHub，切换后显示 repo/branch/paths/token 字段', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('新建数据源')!.click()
    await flushPromises()
    await nextTick()

    typeSelect(wrapper)!.vm.$emit('update:value', 'github')
    await nextTick()

    expect(repoInput(wrapper).exists()).toBe(true)
    expect(branchInput(wrapper).exists()).toBe(true)
    expect(tokenInput(wrapper).exists()).toBe(true)
    expect(wrapper.find('textarea').exists()).toBe(true)
    expect(wrapper.text()).toContain('留空表示全仓库')
    wrapper.unmount()
  })

  it('仓库格式不合法时前端早停，不调用创建 API', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('新建数据源')!.click()
    await flushPromises()
    await nextTick()
    typeSelect(wrapper)!.vm.$emit('update:value', 'github')
    await nextTick()

    await wrapper.find('input[placeholder="例如：产品文档"]').setValue('GH docs')
    await repoInput(wrapper).setValue('acme')
    findButton('保存')!.click()
    await flushPromises()
    expect(mockedCreate).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('合法输入提交 github 字段、空 urls 与一次性令牌', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('新建数据源')!.click()
    await flushPromises()
    await nextTick()
    typeSelect(wrapper)!.vm.$emit('update:value', 'github')
    await nextTick()

    await wrapper.find('input[placeholder="例如：产品文档"]').setValue('GH docs')
    await repoInput(wrapper).setValue(REPO)
    await wrapper.find('textarea').setValue('docs\nREADME.md')
    await tokenInput(wrapper).setValue('ghp_TEST_TOKEN')
    findButton('保存')!.click()
    await flushPromises()

    expect(mockedCreate).toHaveBeenCalledTimes(1)
    expect(mockedCreate).toHaveBeenCalledWith(
      expect.objectContaining({
        source_type: 'github',
        github_repo: REPO,
        github_branch: 'main',
        github_paths: ['docs', 'README.md'],
        github_token: 'ghp_TEST_TOKEN',
        urls: [],
        knowledge_base_id: 'kb-1'
      })
    )
    wrapper.unmount()
  })
})

describe('ConnectorView · 编辑 GitHub 数据源', () => {
  it('类型只读、字段回填、令牌留空且不提交 github_token', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('编辑')!.click()
    await flushPromises()
    await nextTick()

    const select = typeSelect(wrapper)!
    expect(select.props('disabled')).toBe(true)
    expect(select.props('value')).toBe('github')
    expect((repoInput(wrapper).element as HTMLInputElement).value).toBe(REPO)
    expect((branchInput(wrapper).element as HTMLInputElement).value).toBe('main')
    expect((tokenInput(wrapper).element as HTMLInputElement).value).toBe('')
    expect(wrapper.text()).toContain('已保存令牌')

    findButton('保存')!.click()
    await flushPromises()

    expect(mockedUpdate).toHaveBeenCalledTimes(1)
    const payload = mockedUpdate.mock.calls[0][1] as Record<string, unknown>
    expect(payload).toMatchObject({ source_type: 'github', github_repo: REPO, urls: [] })
    expect('github_token' in payload).toBe(false)
    expect('clear_github_token' in payload).toBe(false)
    wrapper.unmount()
  })

  it('清除令牌开关提交 clear_github_token=true', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('编辑')!.click()
    await flushPromises()
    await nextTick()

    const clearSwitch = document.body.querySelector(
      '[data-test="connector-github-clear-token"]'
    ) as HTMLElement | null
    expect(clearSwitch).toBeTruthy()
    clearSwitch!.click()
    await flushPromises()
    await nextTick()

    findButton('保存')!.click()
    await flushPromises()

    expect(mockedUpdate).toHaveBeenCalledTimes(1)
    const payload = mockedUpdate.mock.calls[0][1] as Record<string, unknown>
    expect(payload.clear_github_token).toBe(true)
    expect('github_token' in payload).toBe(false)
    wrapper.unmount()
  })
})
