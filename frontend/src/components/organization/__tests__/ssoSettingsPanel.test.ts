/**
 * 组织设置 · 企业 SSO 面板（批次十九）。
 *
 * 契约：
 * - 已保存的 secret 不回显（只有 client_secret_set 布尔）；
 * - 未输入新 secret 时保存不发送 client_secret（写-only，保留旧值）；
 * - 输入新 secret 才随 PUT 发送；
 * - 全局未启用时显示禁用提示，不渲染表单。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import naive, { NPopconfirm } from 'naive-ui'
import zh from '@/locales/zh'

vi.mock('@/stores/user', () => ({
  useUserStore: () => ({ currentOrgId: 7 }),
}))

const messageMock = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }))
vi.mock('@/utils/message', () => ({
  useDedupedMessage: () => messageMock,
  default: () => messageMock,
}))

const apiMock = vi.hoisted(() => ({
  getOrganizationSso: vi.fn(),
  updateOrganizationSso: vi.fn(),
  deleteOrganizationSso: vi.fn(),
}))
vi.mock('@/api/sso', () => apiMock)

// 批次二十五：面板同时加载 SCIM 令牌列表；本文件只关心 SSO 语义。
const scimApiMock = vi.hoisted(() => ({
  listScimTokens: vi.fn(),
  createScimToken: vi.fn(),
  revokeScimToken: vi.fn(),
  getScimSettings: vi.fn(),
  updateScimSettings: vi.fn(),
}))
vi.mock('@/api/scim', () => scimApiMock)

import SsoSettingsPanel from '../SsoSettingsPanel.vue'

const i18n = createI18n({ legacy: false, locale: 'zh', fallbackLocale: 'zh', messages: { zh } })

const configured = {
  data: {
    organization_id: 7,
    available: true,
    configured: true,
    issuer: 'https://idp.example.com',
    client_id: 'docmind-client',
    client_secret_set: true,
    // 即便后端意外多返回密文，组件也不得渲染它。
    secret_ciphertext: 'ciphertext-should-never-render',
    enabled: true,
    domains: ['example.com'],
    role_claim: 'groups',
    group_role_mapping: { admins: 'org_admin' },
    logout_enabled: true,
    updated_at: '2026-11-28T00:00:00',
  },
}

function mountPanel() {
  return mount(SsoSettingsPanel, { global: { plugins: [naive, i18n] } })
}

describe('SsoSettingsPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    apiMock.getOrganizationSso.mockResolvedValue(configured)
    apiMock.updateOrganizationSso.mockResolvedValue(configured)
    scimApiMock.listScimTokens.mockResolvedValue({ data: { items: [] } })
    scimApiMock.getScimSettings.mockResolvedValue({
      data: {
        organization_id: 7,
        group_role_mapping: null,
        updated_at: null,
        updated_by: null,
      },
    })
  })

  it('secret 只写不读：页面不回显密文，占位提示保留现有 secret', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    const secretInput = wrapper.get('[data-testid="sso-client-secret"] input')
    expect((secretInput.element as HTMLInputElement).value).toBe('')
    expect(wrapper.html()).not.toContain('ciphertext-should-never-render')
    expect(wrapper.text()).toContain('留空则保留现有 Secret')
    expect(wrapper.text()).toContain('Client Secret 已保存')
  })

  it('未输入新 secret：PUT 不携带 client_secret', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    await wrapper.get('[data-testid="sso-save"]').trigger('click')
    await flushPromises()

    const payload = apiMock.updateOrganizationSso.mock.calls[0][1]
    expect(apiMock.updateOrganizationSso.mock.calls[0][0]).toBe(7)
    expect(payload).toEqual({
      issuer: 'https://idp.example.com',
      client_id: 'docmind-client',
      enabled: true,
      domains: ['example.com'],
      role_claim: 'groups',
      group_role_mapping: { admins: 'org_admin' },
      logout_enabled: true,
    })
    expect('client_secret' in payload).toBe(false)
    expect(messageMock.success).toHaveBeenCalled()
  })

  it('角色映射与联合登出开关：编辑后随 PUT 发送，移除行即清空映射', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    expect((wrapper.get('[data-testid="sso-role-claim"] input').element as HTMLInputElement).value)
      .toBe('groups')
    expect(
      (wrapper.get('[data-testid="sso-mapping-group"] input').element as HTMLInputElement).value
    ).toBe('admins')

    await wrapper.get('[data-testid="sso-role-claim"] input').setValue('roles')
    await wrapper.get('[data-testid="sso-mapping-remove"]').trigger('click')
    await wrapper.get('[data-testid="sso-save"]').trigger('click')
    await flushPromises()

    const payload = apiMock.updateOrganizationSso.mock.calls[0][1]
    expect(payload.role_claim).toBe('roles')
    expect(payload.group_role_mapping).toEqual({})
    expect(payload.logout_enabled).toBe(true)
  })

  it('未知角色映射（422）展示可读错误，不误报为成功', async () => {
    apiMock.updateOrganizationSso.mockRejectedValueOnce({
      response: { status: 422, data: { detail: [{ loc: ['body', 'group_role_mapping'] }] } },
    })
    const wrapper = mountPanel()
    await flushPromises()

    await wrapper.get('[data-testid="sso-save"]').trigger('click')
    await flushPromises()

    expect(messageMock.error).toHaveBeenCalled()
    expect(messageMock.error.mock.calls[0][0]).toContain('角色映射无效')
    expect(messageMock.success).not.toHaveBeenCalled()
  })

  it('输入新 secret 时随 PUT 发送', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    await wrapper.get('[data-testid="sso-client-secret"] input').setValue('new-secret')
    await wrapper.get('[data-testid="sso-save"]').trigger('click')
    await flushPromises()

    expect(apiMock.updateOrganizationSso.mock.calls[0][1].client_secret).toBe('new-secret')
  })

  it('全局未启用：显示禁用提示，不渲染表单', async () => {
    apiMock.getOrganizationSso.mockResolvedValueOnce({
      data: {
        organization_id: 7,
        available: false,
        configured: false,
        issuer: '',
        client_id: '',
        client_secret_set: false,
        enabled: false,
        domains: [],
        updated_at: null,
      },
    })
    const wrapper = mountPanel()
    await flushPromises()

    expect(wrapper.find('[data-testid="sso-disabled-alert"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="sso-issuer"]').exists()).toBe(false)
  })

  it('加载失败：隐藏表单/保存，避免用默认值覆盖既有配置', async () => {
    apiMock.getOrganizationSso.mockRejectedValueOnce(new Error('network'))
    const wrapper = mountPanel()
    await flushPromises()

    expect(wrapper.find('[data-testid="sso-load-error"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="sso-issuer"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="sso-save"]').exists()).toBe(false)
    expect(apiMock.updateOrganizationSso).not.toHaveBeenCalled()
  })

  it('删除需二次确认，确认后按组织 ID 删除', async () => {
    apiMock.deleteOrganizationSso.mockResolvedValueOnce({ data: { success: true, message: 'ok' } })
    const wrapper = mountPanel()
    await flushPromises()

    const popconfirm = wrapper.findComponent(NPopconfirm)
    expect(popconfirm.exists()).toBe(true)
    await popconfirm.vm.$emit('positive-click')
    await flushPromises()

    expect(apiMock.deleteOrganizationSso).toHaveBeenCalledWith(7)
  })
})
