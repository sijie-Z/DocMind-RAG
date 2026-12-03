/**
 * 批次三十：数据源页 S3/MinIO 模式（类型切换 / 字段 / 校验 / 凭据语义 / 徽标）。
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
const ENDPOINT = 'https://minio.example.com:9000'
const BUCKET = 'docs-bucket'

const S3_SOURCE = {
  id: 'src-s3',
  organization_id: 1,
  knowledge_base_id: 'kb-1',
  name: 'S3 docs',
  source_type: 's3' as const,
  sitemap_url: null,
  s3_endpoint: ENDPOINT,
  s3_bucket: BUCKET,
  s3_prefix: 'docs/',
  s3_region: 'us-east-1',
  has_s3_credentials: true,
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
      (option) => option.value === 's3'
    )
  )
}

function inputByPlaceholder(wrapper: ReturnType<typeof mountView>, placeholder: string) {
  return wrapper.find(`input[placeholder="${placeholder}"]`)
}

beforeEach(() => {
  document.body.innerHTML = ''
  mockedList.mockReset()
  mockedCreate.mockReset()
  mockedUpdate.mockReset()
  mockedKbList.mockReset()
  mockedList.mockResolvedValue({
    data: [S3_SOURCE],
    total: 1,
    page: 1,
    page_size: 100
  } as never)
  mockedKbList.mockResolvedValue({
    data: [{ id: 'kb-1', name: 'KB1' }],
    total: 1,
    page: 1,
    page_size: 100
  } as never)
  mockedCreate.mockResolvedValue(S3_SOURCE as never)
  mockedUpdate.mockResolvedValue(S3_SOURCE as never)
})

describe('ConnectorView · S3 列表展示', () => {
  it('展示 S3 徽标、bucket 与已发现对象数', async () => {
    const wrapper = mountView()
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('S3/MinIO')
    expect(text).toContain('s3://docs-bucket/docs/')
    expect(text).toContain('已发现 3 个对象')
    wrapper.unmount()
  })
})

describe('ConnectorView · 创建 S3 数据源', () => {
  it('类型选择包含 S3/MinIO，切换后显示 endpoint/bucket/凭据字段', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('新建数据源')!.click()
    await flushPromises()
    await nextTick()

    typeSelect(wrapper)!.vm.$emit('update:value', 's3')
    await nextTick()

    expect(inputByPlaceholder(wrapper, 'https://minio.example.com:9000').exists()).toBe(true)
    expect(inputByPlaceholder(wrapper, 'docs-bucket').exists()).toBe(true)
    expect(inputByPlaceholder(wrapper, 'AKIA... / minioadmin').exists()).toBe(true)
    expect(inputByPlaceholder(wrapper, '••••••••').exists()).toBe(true)
    expect(wrapper.text()).toContain('凭据使用 Fernet 加密保存')
    wrapper.unmount()
  })

  it('前缀提示说明 PDF/DOCX/XLSX/PPTX 支持与二进制大小上限', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('新建数据源')!.click()
    await flushPromises()
    await nextTick()
    typeSelect(wrapper)!.vm.$emit('update:value', 's3')
    await nextTick()

    const text = wrapper.text()
    expect(text).toContain('PDF/DOCX/XLSX/PPTX')
    expect(text).toContain('.pdf/.docx/.xlsx/.pptx')
    expect(text).toContain('20 MB')
    wrapper.unmount()
  })

  it('bucket 不合法时前端早停，不调用创建 API', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('新建数据源')!.click()
    await flushPromises()
    await nextTick()
    typeSelect(wrapper)!.vm.$emit('update:value', 's3')
    await nextTick()

    await wrapper.find('input[placeholder="例如：产品文档"]').setValue('S3 docs')
    await inputByPlaceholder(wrapper, 'https://minio.example.com:9000').setValue(ENDPOINT)
    await inputByPlaceholder(wrapper, 'docs-bucket').setValue('Bad_Bucket')
    await inputByPlaceholder(wrapper, 'AKIA... / minioadmin').setValue('AK')
    await inputByPlaceholder(wrapper, '••••••••').setValue('SK')
    findButton('保存')!.click()
    await flushPromises()
    expect(mockedCreate).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('缺少凭据时前端早停，不调用创建 API', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('新建数据源')!.click()
    await flushPromises()
    await nextTick()
    typeSelect(wrapper)!.vm.$emit('update:value', 's3')
    await nextTick()

    await wrapper.find('input[placeholder="例如：产品文档"]').setValue('S3 docs')
    await inputByPlaceholder(wrapper, 'https://minio.example.com:9000').setValue(ENDPOINT)
    await inputByPlaceholder(wrapper, 'docs-bucket').setValue(BUCKET)
    findButton('保存')!.click()
    await flushPromises()
    expect(mockedCreate).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('合法输入提交 endpoint/bucket/前缀/凭据与空 urls', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('新建数据源')!.click()
    await flushPromises()
    await nextTick()
    typeSelect(wrapper)!.vm.$emit('update:value', 's3')
    await nextTick()

    await wrapper.find('input[placeholder="例如：产品文档"]').setValue('S3 docs')
    await inputByPlaceholder(wrapper, 'https://minio.example.com:9000').setValue(ENDPOINT)
    await inputByPlaceholder(wrapper, 'docs-bucket').setValue(BUCKET)
    await inputByPlaceholder(wrapper, 'docs/').setValue('docs/')
    await inputByPlaceholder(wrapper, 'us-east-1').setValue('us-east-1')
    await inputByPlaceholder(wrapper, 'AKIA... / minioadmin').setValue('  ACCESS_KEY  ')
    await inputByPlaceholder(wrapper, '••••••••').setValue('  SECRET_KEY  ')
    findButton('保存')!.click()
    await flushPromises()

    expect(mockedCreate).toHaveBeenCalledTimes(1)
    expect(mockedCreate).toHaveBeenCalledWith(
      expect.objectContaining({
        source_type: 's3',
        s3_endpoint: ENDPOINT,
        s3_bucket: BUCKET,
        s3_prefix: 'docs/',
        s3_region: 'us-east-1',
        // access key 允许 trim；secret key 必须逐字符保留（含前后空格）。
        s3_access_key: 'ACCESS_KEY',
        s3_secret_key: '  SECRET_KEY  ',
        urls: [],
        knowledge_base_id: 'kb-1'
      })
    )
    const payload = mockedCreate.mock.calls[0][0] as unknown as Record<string, unknown>
    expect('clear_s3_credentials' in payload).toBe(false)
    wrapper.unmount()
  })
})

describe('ConnectorView · 编辑 S3 数据源', () => {
  it('类型只读、字段回填、凭据留空且不提交', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('编辑')!.click()
    await flushPromises()
    await nextTick()

    const select = typeSelect(wrapper)!
    expect(select.props('disabled')).toBe(true)
    expect(select.props('value')).toBe('s3')
    expect(
      (inputByPlaceholder(wrapper, 'https://minio.example.com:9000')
        .element as HTMLInputElement).value
    ).toBe(ENDPOINT)
    expect((inputByPlaceholder(wrapper, 'docs-bucket').element as HTMLInputElement).value).toBe(
      BUCKET
    )
    expect((inputByPlaceholder(wrapper, 'docs/').element as HTMLInputElement).value).toBe('docs/')
    expect((inputByPlaceholder(wrapper, 'us-east-1').element as HTMLInputElement).value).toBe(
      'us-east-1'
    )
    expect(
      (inputByPlaceholder(wrapper, 'AKIA... / minioadmin').element as HTMLInputElement).value
    ).toBe('')
    expect((inputByPlaceholder(wrapper, '••••••••').element as HTMLInputElement).value).toBe('')
    expect(wrapper.text()).toContain('已保存凭据')

    findButton('保存')!.click()
    await flushPromises()

    expect(mockedUpdate).toHaveBeenCalledTimes(1)
    const payload = mockedUpdate.mock.calls[0][1] as Record<string, unknown>
    expect(payload).toMatchObject({
      source_type: 's3',
      s3_endpoint: ENDPOINT,
      s3_bucket: BUCKET,
      s3_prefix: 'docs/',
      s3_region: 'us-east-1',
      urls: []
    })
    expect('s3_access_key' in payload).toBe(false)
    expect('s3_secret_key' in payload).toBe(false)
    expect('clear_s3_credentials' in payload).toBe(false)
    wrapper.unmount()
  })

  it('清除凭据开关提交 clear_s3_credentials=true', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('编辑')!.click()
    await flushPromises()
    await nextTick()

    const clearSwitch = document.body.querySelector(
      '[data-test="connector-s3-clear-credentials"]'
    ) as HTMLElement | null
    expect(clearSwitch).toBeTruthy()
    clearSwitch!.click()
    await flushPromises()
    await nextTick()

    findButton('保存')!.click()
    await flushPromises()

    expect(mockedUpdate).toHaveBeenCalledTimes(1)
    const payload = mockedUpdate.mock.calls[0][1] as Record<string, unknown>
    expect(payload.clear_s3_credentials).toBe(true)
    expect('s3_access_key' in payload).toBe(false)
    expect('s3_secret_key' in payload).toBe(false)
    wrapper.unmount()
  })

  it('输入新凭据后清除开关禁用，不会同时提交两者', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('编辑')!.click()
    await flushPromises()
    await nextTick()

    const clearSwitch = document.body.querySelector(
      '[data-test="connector-s3-clear-credentials"]'
    ) as HTMLElement | null
    expect(clearSwitch).toBeTruthy()
    await inputByPlaceholder(wrapper, 'AKIA... / minioadmin').setValue('NEW_ACCESS')
    await inputByPlaceholder(wrapper, '••••••••').setValue('NEW_SECRET')
    await nextTick()
    expect(clearSwitch!.classList.contains('n-switch--disabled')).toBe(true)

    findButton('保存')!.click()
    await flushPromises()

    expect(mockedUpdate).toHaveBeenCalledTimes(1)
    const payload = mockedUpdate.mock.calls[0][1] as Record<string, unknown>
    expect(payload.s3_access_key).toBe('NEW_ACCESS')
    expect(payload.s3_secret_key).toBe('NEW_SECRET')
    expect('clear_s3_credentials' in payload).toBe(false)
    wrapper.unmount()
  })

  it('先开启清除再输入新凭据会关闭清除，避免 422 组合', async () => {
    const wrapper = mountView()
    await flushPromises()
    findButton('编辑')!.click()
    await flushPromises()
    await nextTick()

    const clearSwitch = document.body.querySelector(
      '[data-test="connector-s3-clear-credentials"]'
    ) as HTMLElement | null
    expect(clearSwitch).toBeTruthy()
    clearSwitch!.click()
    await flushPromises()
    await nextTick()
    await inputByPlaceholder(wrapper, 'AKIA... / minioadmin').setValue('AFTER_CLEAR_ACCESS')
    await inputByPlaceholder(wrapper, '••••••••').setValue('AFTER_CLEAR_SECRET')
    await nextTick()
    expect(clearSwitch!.classList.contains('n-switch--active')).toBe(false)

    findButton('保存')!.click()
    await flushPromises()

    expect(mockedUpdate).toHaveBeenCalledTimes(1)
    const payload = mockedUpdate.mock.calls[0][1] as Record<string, unknown>
    expect(payload.s3_access_key).toBe('AFTER_CLEAR_ACCESS')
    expect(payload.s3_secret_key).toBe('AFTER_CLEAR_SECRET')
    expect('clear_s3_credentials' in payload).toBe(false)
    wrapper.unmount()
  })
})
