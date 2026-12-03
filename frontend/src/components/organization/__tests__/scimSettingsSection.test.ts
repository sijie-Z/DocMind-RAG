/**
 * 组织设置 · SCIM 组→角色映射编辑器（批次三十七）。
 *
 * 契约：
 * - 已保存映射按行渲染（组名 + 角色），未配置时展示回退 SSO 的提示；
 * - 保存发送全部非空行且保留角色（不得静默丢字段）；空行过滤；
 * - 清空发送 null 并清空行；
 * - 仅 SCIM 启用时显示；404 门控显示未启用提示；加载失败可重试且不冒用空映射；
 * - 保存失败提示错误、保留行、不误报成功。
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises, type DOMWrapper, type VueWrapper } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import naive from 'naive-ui'
import zh from '@/locales/zh'

vi.mock('@/stores/user', () => ({
  useUserStore: () => ({ currentOrgId: 7 }),
}))

const messageMock = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
  warning: vi.fn(),
  info: vi.fn(),
}))
vi.mock('@/utils/message', () => ({
  useDedupedMessage: () => messageMock,
  default: () => messageMock,
}))

const ssoApiMock = vi.hoisted(() => ({
  getOrganizationSso: vi.fn(),
  updateOrganizationSso: vi.fn(),
  deleteOrganizationSso: vi.fn(),
}))
vi.mock('@/api/sso', () => ssoApiMock)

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

const ssoAvailable = {
  data: {
    organization_id: 7,
    available: true,
    configured: false,
    issuer: '',
    client_id: '',
    client_secret_set: false,
    enabled: false,
    domains: [],
    role_claim: 'groups',
    group_role_mapping: {},
    logout_enabled: false,
    updated_at: null,
  },
}

const settingsWithMapping = {
  data: {
    organization_id: 7,
    group_role_mapping: { Admins: 'org_admin', Staff: 'user' },
    updated_at: '2026-12-03T00:00:00',
    updated_by: 10,
  },
}

function mountPanel() {
  return mount(SsoSettingsPanel, { global: { plugins: [naive, i18n] } })
}

function groupValues(wrapper: VueWrapper): string[] {
  return wrapper
    .findAll('[data-testid="scim-mapping-group"] input')
    .map((node: DOMWrapper<Element>) => (node.element as HTMLInputElement).value)
}

describe('SsoSettingsPanel · SCIM 组→角色映射', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    ssoApiMock.getOrganizationSso.mockResolvedValue(ssoAvailable)
    scimApiMock.listScimTokens.mockResolvedValue({ data: { items: [] } })
    scimApiMock.getScimSettings.mockResolvedValue(settingsWithMapping)
    scimApiMock.updateScimSettings.mockImplementation((orgId, mapping) =>
      Promise.resolve({
        data: {
          organization_id: orgId,
          group_role_mapping: mapping,
          updated_at: '2026-12-03T00:01:00',
          updated_by: 10,
        },
      })
    )
  })

  it('已配置映射：按行渲染组名/角色，并展示回退 SSO 提示', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    expect(wrapper.find('[data-testid="scim-settings-section"]').exists()).toBe(true)
    expect(wrapper.findAll('[data-testid="scim-mapping-row"]')).toHaveLength(2)
    expect(groupValues(wrapper)).toEqual(['Admins', 'Staff'])
    expect(wrapper.get('[data-testid="scim-mapping-fallback-hint"]').text()).toContain(
      '回退到 SSO'
    )
  })

  it('保存发送全部非空行且保留角色，不丢字段', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    await wrapper.findAll('[data-testid="scim-mapping-group"] input')[0].setValue(' Admins-2 ')
    await wrapper.get('[data-testid="scim-mapping-add"]').trigger('click')
    await wrapper.get('[data-testid="scim-mapping-save"]').trigger('click')
    await flushPromises()

    expect(scimApiMock.updateScimSettings).toHaveBeenCalledTimes(1)
    expect(scimApiMock.updateScimSettings).toHaveBeenCalledWith(7, {
      'Admins-2': 'org_admin',
      Staff: 'user',
    })
    expect(messageMock.success).toHaveBeenCalled()
    // 空行被过滤，未挤掉已有映射。
    expect(wrapper.findAll('[data-testid="scim-mapping-row"]')).toHaveLength(2)
  })

  it('删除行后保存只发送剩余映射', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    await wrapper.findAll('[data-testid="scim-mapping-remove"]')[0].trigger('click')
    await wrapper.get('[data-testid="scim-mapping-save"]').trigger('click')
    await flushPromises()

    expect(scimApiMock.updateScimSettings).toHaveBeenCalledWith(7, { Staff: 'user' })
  })

  it('清空映射发送 null 并清空行', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    await wrapper.get('[data-testid="scim-mapping-clear"]').trigger('click')
    await flushPromises()

    expect(scimApiMock.updateScimSettings).toHaveBeenCalledWith(7, null)
    expect(wrapper.findAll('[data-testid="scim-mapping-row"]')).toHaveLength(0)
    expect(messageMock.success).toHaveBeenCalledWith('SCIM 组映射已清空')
  })

  it('SCIM 门控关闭（404）：不渲染映射编辑器', async () => {
    scimApiMock.getScimSettings.mockRejectedValue({ response: { status: 404 } })
    const wrapper = mountPanel()
    await flushPromises()

    expect(wrapper.find('[data-testid="scim-disabled-alert"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="scim-settings-section"]').exists()).toBe(false)
  })

  it('加载失败：显示错误与重试，不用空映射冒充成功', async () => {
    scimApiMock.getScimSettings.mockRejectedValueOnce(new Error('network'))
    const wrapper = mountPanel()
    await flushPromises()

    expect(wrapper.find('[data-testid="scim-settings-load-error"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="scim-mapping-save"]').exists()).toBe(false)

    scimApiMock.getScimSettings.mockResolvedValueOnce(settingsWithMapping)
    await wrapper.get('[data-testid="scim-settings-retry"]').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('[data-testid="scim-mapping-row"]')).toHaveLength(2)
  })

  it('保存失败：提示错误、保留行、不误报成功', async () => {
    scimApiMock.updateScimSettings.mockRejectedValueOnce(new Error('boom'))
    const wrapper = mountPanel()
    await flushPromises()

    await wrapper.get('[data-testid="scim-mapping-save"]').trigger('click')
    await flushPromises()

    expect(messageMock.error).toHaveBeenCalledWith('保存 SCIM 组映射失败')
    expect(messageMock.success).not.toHaveBeenCalled()
    expect(wrapper.findAll('[data-testid="scim-mapping-row"]')).toHaveLength(2)
  })
})
