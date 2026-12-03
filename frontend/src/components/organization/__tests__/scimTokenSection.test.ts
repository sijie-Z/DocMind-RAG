/**
 * 组织设置 · SCIM 令牌区块（批次二十五）。
 *
 * 契约：
 * - 列表只渲染名称/前缀/时间/状态，后端即使误返回 token/hash 也不渲染；
 * - 生成后明文只出现一次（一次性提示 + 复制），不进入列表数据；
 * - 撤销需二次确认，成功后状态立即变为已撤销；
 * - 门控关闭（404）显示未启用提示；其它加载失败显示错误并可重试。
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import naive, { NPopconfirm } from 'naive-ui'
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

const ssoDisabled = {
  data: {
    organization_id: 7,
    available: false,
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

const activeToken = {
  id: 3,
  name: 'okta',
  token_prefix: 'dm_scim_abcd',
  created_at: '2026-11-30T10:00:00',
  last_used_at: '2026-11-30T11:00:00',
  revoked_at: null,
  created_by: 10,
  // 即便后端异常多返回秘密，组件也不得渲染它们。
  token: 'dm_scim_must-never-render',
  token_hash: 'hash-must-never-render',
}

const revokedToken = {
  id: 4,
  name: 'entra',
  token_prefix: 'dm_scim_wxyz',
  created_at: '2026-11-29T10:00:00',
  last_used_at: null,
  revoked_at: '2026-11-29T12:00:00',
  created_by: 10,
}

function mountPanel() {
  return mount(SsoSettingsPanel, { global: { plugins: [naive, i18n] } })
}

function defineClipboard() {
  const writeText = vi.fn().mockResolvedValue(undefined)
  Object.defineProperty(navigator, 'clipboard', {
    value: { writeText },
    configurable: true,
  })
  return writeText
}

describe('SsoSettingsPanel · SCIM 令牌区块', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    ssoApiMock.getOrganizationSso.mockResolvedValue(ssoDisabled)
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

  it('列表只显示前缀/时间/状态，不渲染 token 或 hash', async () => {
    scimApiMock.listScimTokens.mockResolvedValue({
      data: { items: [activeToken, revokedToken] },
    })
    const wrapper = mountPanel()
    await flushPromises()

    expect(wrapper.find('[data-testid="scim-token-table"]').exists()).toBe(true)
    expect(wrapper.findAll('[data-testid="scim-token-row"]')).toHaveLength(2)
    const html = wrapper.html()
    expect(html).not.toContain('dm_scim_must-never-render')
    expect(html).not.toContain('hash-must-never-render')
    expect(html).toContain('dm_scim_abcd')
    expect(wrapper.text()).toContain('从未使用')
    // 只有有效令牌提供撤销按钮。
    expect(wrapper.findAll('[data-testid="scim-token-revoke"]')).toHaveLength(1)
    const statuses = wrapper.findAll('[data-testid="scim-token-status"]').map((n) => n.text())
    expect(statuses).toEqual(['有效', '已撤销'])
  })

  it('生成令牌：明文只显示一次、可复制，且不进入列表数据', async () => {
    const writeText = defineClipboard()
    const plaintext = 'dm_scim_abcdefghijklmnopqrstuvwxyz0123456789'
    scimApiMock.createScimToken.mockResolvedValue({
      data: { ...activeToken, id: 9, name: 'new-idp', token: plaintext },
    })
    const wrapper = mountPanel()
    await flushPromises()

    await wrapper.get('[data-testid="scim-token-name"] input').setValue('new-idp')
    await wrapper.get('[data-testid="scim-token-create"]').trigger('click')
    await flushPromises()

    expect(scimApiMock.createScimToken).toHaveBeenCalledWith(7, 'new-idp')
    expect(wrapper.find('[data-testid="scim-token-plaintext"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="scim-token-value"]').text()).toBe(plaintext)
    expect(wrapper.text()).toContain('只显示这一次')
    // 明文只在一次性提示里出现一次，表格只有前缀。
    expect(wrapper.text().split(plaintext)).toHaveLength(2)
    expect(wrapper.findAll('[data-testid="scim-token-row"]')).toHaveLength(1)
    expect(messageMock.success).toHaveBeenCalled()

    await wrapper.get('[data-testid="scim-token-copy"]').trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledWith(plaintext)
    expect(messageMock.success).toHaveBeenCalledWith('已复制到剪贴板')
  })

  it('撤销需二次确认，确认后状态立即变为已撤销', async () => {
    scimApiMock.listScimTokens.mockResolvedValue({ data: { items: [activeToken] } })
    scimApiMock.revokeScimToken.mockResolvedValue({ data: { success: true, message: 'ok' } })
    const wrapper = mountPanel()
    await flushPromises()

    const popconfirm = wrapper.findComponent(NPopconfirm)
    expect(popconfirm.exists()).toBe(true)
    await popconfirm.vm.$emit('positive-click')
    await flushPromises()

    expect(scimApiMock.revokeScimToken).toHaveBeenCalledWith(7, 3)
    expect(wrapper.get('[data-testid="scim-token-status"]').text()).toBe('已撤销')
    expect(wrapper.find('[data-testid="scim-token-revoke"]').exists()).toBe(false)
    expect(messageMock.success).toHaveBeenCalled()
  })

  it('门控关闭（404）：显示未启用提示，不渲染生成/列表', async () => {
    scimApiMock.listScimTokens.mockRejectedValue({ response: { status: 404 } })
    const wrapper = mountPanel()
    await flushPromises()

    expect(wrapper.find('[data-testid="scim-disabled-alert"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="scim-token-create"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="scim-token-table"]').exists()).toBe(false)
  })

  it('加载失败：显示错误与重试，不用空列表冒充成功', async () => {
    scimApiMock.listScimTokens.mockRejectedValueOnce(new Error('network'))
    const wrapper = mountPanel()
    await flushPromises()

    expect(wrapper.find('[data-testid="scim-load-error"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="scim-token-create"]').exists()).toBe(false)

    scimApiMock.listScimTokens.mockResolvedValueOnce({ data: { items: [activeToken] } })
    await wrapper.get('[data-testid="scim-retry"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="scim-token-table"]').exists()).toBe(true)
  })

  it('未输入名称时生成按钮禁用', async () => {
    const wrapper = mountPanel()
    await flushPromises()
    expect(
      wrapper.get('[data-testid="scim-token-create"]').attributes('disabled')
    ).toBeDefined()
  })
})
