/**
 * B4：管理端「组织设置」页。
 *
 * 契约：
 * - 六个设定项都以「生效值 / 来源 / 是否需重启」三列展示；
 * - 保存只发送真正变化的字段（读一次默认值不应写出组织覆盖）；
 * - 保存后刷新审计列表。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createI18n } from 'vue-i18n'
import naive, { NMessageProvider, NInputNumber, NButton, NSelect } from 'naive-ui'

vi.mock('@/api/organization', () => ({
  getOrganizationSettings: vi.fn(),
  getOrganizationSettingsAudit: vi.fn(),
  updateOrganizationSettings: vi.fn(),
}))

// 批次十九：设置页新增 SSO 面板；该用例只关心既有设置卡，SSO 面板返回空配置。
vi.mock('@/api/sso', () => ({
  getOrganizationSso: vi.fn().mockResolvedValue({
    data: {
      organization_id: 7,
      available: true,
      configured: false,
      issuer: '',
      client_id: '',
      client_secret_set: false,
      enabled: false,
      domains: [],
      updated_at: null,
    },
  }),
  updateOrganizationSso: vi.fn(),
  deleteOrganizationSso: vi.fn(),
}))

// 页面通过 useDedupedMessage 呈现唯一提示；替身直接记录调用，断言「提示数量/文案」。
const messageMock = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
  warning: vi.fn(),
  info: vi.fn(),
  loading: vi.fn(),
}))
vi.mock('@/utils/message', () => ({
  useDedupedMessage: () => messageMock,
  default: () => messageMock,
}))

import {
  getOrganizationSettings,
  getOrganizationSettingsAudit,
  updateOrganizationSettings,
} from '@/api/organization'
import SettingsPage from '../settings.vue'
import { useUserStore } from '@/stores/user'
import zh from '@/locales/zh'

const mockedGet = vi.mocked(getOrganizationSettings)
const mockedAudit = vi.mocked(getOrganizationSettingsAudit)
const mockedUpdate = vi.mocked(updateOrganizationSettings)

const baseSettings = {
  organization_id: 7,
  settings: {
    default_provider: { value: 'deepseek', source: 'default', requires_restart: true },
    default_model: { value: 'deepseek-v4-flash', source: 'default', requires_restart: false },
    retrieval_top_k: { value: 10, source: 'default', requires_restart: false },
    allow_privacy_mode: { value: true, source: 'default', requires_restart: false },
    monthly_token_quota: { value: null, source: 'default', requires_restart: false },
    tool_whitelist: { value: null, source: 'default', requires_restart: false },
  },
  usage: { month_tokens: 0, monthly_token_quota: null },
}

const i18n = createI18n({
  legacy: false,
  locale: 'zh',
  missingWarn: false,
  fallbackWarn: false,
  messages: { zh },
})

const Host = defineComponent({
  setup() {
    return () => h(NMessageProvider, null, { default: () => h(SettingsPage) })
  },
})

async function mountPage() {
  const pinia = createPinia()
  setActivePinia(pinia)
  const user = useUserStore()
  user.setCurrentOrganization(7)
  const wrapper = mount(Host, { global: { plugins: [pinia, naive, i18n] } })
  await flushPromises()
  return wrapper
}

/** 改检索 top_k 触发一次真实变更，再点击保存。 */
async function saveWithTopKChange(wrapper: Awaited<ReturnType<typeof mountPage>>) {
  const numbers = wrapper.findAllComponents(NInputNumber)
  numbers[0].vm.$emit('update:value', 3)
  await nextTick()
  const saveButton = wrapper
    .findAllComponents(NButton)
    .find((button) => button.text().includes(zh.orgSettings.save))
  expect(saveButton).toBeTruthy()
  await saveButton!.trigger('click')
  await flushPromises()
}

/** 手动控制 resolve 时机的 Promise，用于构造审计请求乱序返回。 */
function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((r) => {
    resolve = r
  })
  return { promise, resolve }
}

describe('organization settings page', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockedGet.mockResolvedValue({ data: baseSettings } as never)
    mockedAudit.mockResolvedValue({ data: { items: [] } } as never)
    mockedUpdate.mockResolvedValue({ data: baseSettings } as never)
  })

  it('展示生效值 / 来源 / 是否需重启', async () => {
    const wrapper = await mountPage()
    expect(mockedGet).toHaveBeenCalledWith(7, { silent: true })

    const topK = wrapper.find('[data-testid="effective-retrieval_top_k"]')
    expect(topK.exists()).toBe(true)
    expect(topK.text()).toContain('10')
    expect(topK.text()).toContain('平台默认')
    expect(topK.text()).toContain('即时生效')

    const provider = wrapper.find('[data-testid="effective-default_provider"]')
    expect(provider.text()).toContain('需重启')
    // 生效值显示四语名称而不是裸 id（providerDeepseek = 'DeepSeek'）
    expect(provider.text()).toContain(zh.profile.providerDeepseek)
  })

  it('下拉选项使用四语标签；存储值不在选项集时回退标签与生效值表一致', async () => {
    const wrapper = await mountPage()
    const select = wrapper.findComponent(NSelect)
    const options = select.props('options') as Array<{ label: string; value: string }>
    const labels = options.map((o) => o.label)
    expect(labels).toContain(zh.profile.providerZhipu)
    expect(labels).toContain(zh.profile.providerLocal)
    expect(labels).not.toContain('Zhipu')

    const fallback = select.props('fallbackOption') as (value: string) => { label: string }
    expect(fallback('ollama').label).toBe(zh.profile.providerOllama)
    wrapper.unmount()
  })

  it('组织 provider 使用四语名称：qwen 显示 Qwen 而不是裸 id', async () => {
    const localized = structuredClone(baseSettings)
    localized.settings.default_provider.value = 'qwen'
    mockedGet.mockResolvedValue({ data: localized } as never)

    const wrapper = await mountPage()
    const provider = wrapper.find('[data-testid="effective-default_provider"]')
    expect(provider.text()).toContain(zh.profile.providerQwen)
    wrapper.unmount()
  })

  it('切换组织后按新组织重新加载', async () => {
    const wrapper = await mountPage()
    expect(mockedGet).toHaveBeenCalledWith(7, { silent: true })

    useUserStore().setCurrentOrganization(8)
    await flushPromises()
    expect(mockedGet).toHaveBeenCalledWith(8, { silent: true })
    wrapper.unmount()
  })

  it('保存只发送真正变化的字段', async () => {
    const wrapper = await mountPage()

    // 第一个 NInputNumber 是检索 top_k
    const numbers = wrapper.findAllComponents(NInputNumber)
    numbers[0].vm.$emit('update:value', 3)
    await nextTick()

    const saveButton = wrapper
      .findAllComponents(NButton)
      .find((button) => button.text().includes(zh.orgSettings.save))
    expect(saveButton).toBeTruthy()
    await saveButton!.trigger('click')
    await flushPromises()

    expect(mockedUpdate).toHaveBeenCalledWith(7, { retrieval_top_k: 3 })
    expect(mockedAudit).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('保存成功但审计刷新失败：仍提示保存成功，审计区降级且无失败提示', async () => {
    mockedAudit.mockResolvedValue({
      data: { items: [{ id: 1, user_id: 7, action: 'settings.update', detail: 'top_k' }] },
    } as never)
    const wrapper = await mountPage()
    // 首次 audit 是页面加载；保存后的第二次刷新失败。
    mockedAudit.mockRejectedValueOnce(
      Object.assign(new Error('Request failed with status code 500'), {
        isAxiosError: true,
        response: { status: 500, data: {} },
      }),
    )

    await saveWithTopKChange(wrapper)

    expect(messageMock.success).toHaveBeenCalledWith(zh.orgSettings.saveSuccess)
    expect(messageMock.error).not.toHaveBeenCalled()
    // 审计区降级：内联提示 + 旧列表保留
    const auditAlert = wrapper.find('[data-testid="audit-error"]')
    expect(auditAlert.exists()).toBe(true)
    expect(auditAlert.text()).toContain(zh.orgSettings.auditLoadFailed)
    expect(wrapper.text()).toContain('top_k')
    // 原始 axios 文案不得上屏（既不在提示里，也不在页面里）
    const allMessageText = messageMock.error.mock.calls.flat().join(' ')
    expect(allMessageText).not.toContain('Request failed')
    expect(wrapper.text()).not.toContain('Request failed')
    wrapper.unmount()
  })

  it('保存失败：显示本地化文案且仅一条提示，不透出原始 axios 文案', async () => {
    const wrapper = await mountPage()
    mockedUpdate.mockRejectedValueOnce(
      Object.assign(new Error('Request failed with status code 502'), {
        isAxiosError: true,
        response: { status: 502, data: {} },
      }),
    )

    await saveWithTopKChange(wrapper)

    expect(messageMock.error).toHaveBeenCalledTimes(1)
    expect(messageMock.error).toHaveBeenCalledWith(zh.orgSettings.saveFailed)
    expect(messageMock.success).not.toHaveBeenCalled()
    const allMessageText = messageMock.error.mock.calls.flat().join(' ')
    expect(allMessageText).not.toContain('Request failed')
    wrapper.unmount()
  })

  it('加载时审计失败：设置照常展示，仅审计区内联降级，不谎称「暂无变更记录」', async () => {
    mockedAudit.mockRejectedValueOnce(
      Object.assign(new Error('Request failed with status code 500'), {
        isAxiosError: true,
        response: { status: 500, data: {} },
      }),
    )
    const wrapper = await mountPage()

    // 设置区照常可用
    expect(wrapper.find('[data-testid="effective-retrieval_top_k"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('10')
    // 审计区唯一降级呈现
    const auditAlert = wrapper.find('[data-testid="audit-error"]')
    expect(auditAlert.exists()).toBe(true)
    expect(auditAlert.text()).toContain(zh.orgSettings.auditLoadFailed)
    expect(wrapper.text()).not.toContain(zh.orgSettings.auditEmpty)
    expect(messageMock.error).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('审计加载中：不提前显示「暂无变更记录」', async () => {
    let resolveAudit!: (value: unknown) => void
    mockedAudit.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveAudit = resolve
      }) as never,
    )
    const wrapper = await mountPage()

    expect(wrapper.find('[data-testid="audit-loading"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain(zh.orgSettings.auditEmpty)

    resolveAudit({ data: { items: [] } })
    await flushPromises()
    expect(wrapper.find('[data-testid="audit-loading"]').exists()).toBe(false)
    expect(wrapper.text()).toContain(zh.orgSettings.auditEmpty)
    wrapper.unmount()
  })

  it('切换组织清空旧审计：旧组织晚到的响应不得覆盖新组织', async () => {
    let resolveOrg7Audit!: (value: unknown) => void
    mockedAudit.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveOrg7Audit = resolve
      }) as never,
    )
    const wrapper = await mountPage() // 组织 7 的审计保持挂起

    mockedAudit.mockResolvedValueOnce({
      data: { items: [{ id: 2, user_id: 8, action: 'settings.update', detail: 'org-8-audit' }] },
    } as never)
    useUserStore().setCurrentOrganization(8)
    await flushPromises()
    expect(wrapper.text()).toContain('org-8-audit')
    expect(wrapper.text()).not.toContain('org-7-audit')

    resolveOrg7Audit({
      data: { items: [{ id: 1, user_id: 7, action: 'settings.update', detail: 'org-7-audit' }] },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('org-8-audit')
    expect(wrapper.text()).not.toContain('org-7-audit')
    wrapper.unmount()
  })

  it('配额旁显示本月用量；达到配额时显示超限提示（批次十四）', async () => {
    const exceeded = structuredClone(baseSettings) as any
    exceeded.settings.monthly_token_quota = {
      value: 100,
      source: 'organization',
      requires_restart: false,
    }
    exceeded.usage = { month_tokens: 150, monthly_token_quota: 100 }
    mockedGet.mockResolvedValue({ data: exceeded } as never)

    const wrapper = await mountPage()
    const usageText = wrapper.find('[data-testid="quota-usage"]').text()
    expect(usageText).toContain('150')
    expect(usageText).toContain('100')
    const hint = wrapper.find('[data-testid="quota-exceeded-hint"]')
    expect(hint.exists()).toBe(true)
    expect(hint.text()).toBe(zh.orgSettings.quotaExceededHint)
    wrapper.unmount()
  })

  it('未超限/不限额时不显示超限提示（批次十四）', async () => {
    const under = structuredClone(baseSettings) as any
    under.settings.monthly_token_quota = {
      value: 100,
      source: 'organization',
      requires_restart: false,
    }
    under.usage = { month_tokens: 99, monthly_token_quota: 100 }
    mockedGet.mockResolvedValue({ data: under } as never)

    const wrapper = await mountPage()
    expect(wrapper.find('[data-testid="quota-usage"]').text()).toContain('99')
    expect(wrapper.find('[data-testid="quota-exceeded-hint"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('同一组织乱序刷新：旧请求晚到不覆盖新结果，加载态只跟随最新请求', async () => {    const loadAudit = deferred<unknown>()
    const saveAudit = deferred<unknown>()
    mockedAudit.mockReturnValueOnce(loadAudit.promise as never)
    const wrapper = await mountPage() // 加载触发的审计 A 挂起
    expect(wrapper.find('[data-testid="audit-loading"]').exists()).toBe(true)

    mockedAudit.mockReturnValueOnce(saveAudit.promise as never)
    await saveWithTopKChange(wrapper) // 保存触发的审计 B 挂起
    expect(wrapper.find('[data-testid="audit-loading"]').exists()).toBe(true)

    // 旧请求 A 先返回：结果必须丢弃，且不得提前熄灭最新请求 B 的加载态
    loadAudit.resolve({
      data: { items: [{ id: 1, user_id: 7, action: 'settings.update', detail: 'older-audit' }] },
    })
    await flushPromises()
    expect(wrapper.text()).not.toContain('older-audit')
    expect(wrapper.find('[data-testid="audit-loading"]').exists()).toBe(true)

    // 最新请求 B 返回：结果生效，加载态熄灭
    saveAudit.resolve({
      data: { items: [{ id: 2, user_id: 7, action: 'settings.update', detail: 'newer-audit' }] },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('newer-audit')
    expect(wrapper.text()).not.toContain('older-audit')
    expect(wrapper.find('[data-testid="audit-loading"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('展示会话工作区组织级用量（批次五十八）', async () => {
    const withWorkspace = {
      ...baseSettings,
      usage: {
        month_tokens: 0,
        monthly_token_quota: null,
        workspace: { bytes: 2048, files: 3, max_bytes: 4096, max_files: 100 },
      },
    }
    mockedGet.mockResolvedValue({ data: withWorkspace } as never)

    const wrapper = await mountPage()
    const usage = wrapper.find('[data-testid="workspace-usage"]')
    expect(usage.exists()).toBe(true)
    expect(usage.text()).toContain('2.0 KB')
    expect(usage.text()).toContain('3 / 100')
    wrapper.unmount()
  })
})
