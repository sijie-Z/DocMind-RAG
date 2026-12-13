/**
 * 批次六十八：身份设置组件（MFA / 邀请管理）交互与错误态。
 *
 * 变异点：MFA 绑定不调用 verify API → 红；邀请发送未接线 → 红；
 * 列表状态不渲染 → 红。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createI18n } from 'vue-i18n'
import naive, { NMessageProvider } from 'naive-ui'
import zh from '@/locales/zh'

const { statusMock, enrollMock, verifyMock, disableMock, regenerateMock } = vi.hoisted(() => ({
  statusMock: vi.fn(),
  enrollMock: vi.fn(),
  verifyMock: vi.fn(),
  disableMock: vi.fn(),
  regenerateMock: vi.fn(),
}))

vi.mock('@/api/auth', () => ({
  getMfaStatus: statusMock,
  enrollMfa: enrollMock,
  verifyMfa: verifyMock,
  disableMfa: disableMock,
  regenerateRecoveryCodes: regenerateMock,
}))

vi.mock('qrcode', () => ({
  default: { toDataURL: vi.fn().mockResolvedValue('data:image/png;base64,AAA') },
}))

const {
  invitationsMock,
  createInvitationMock,
  revokeInvitationMock,
} = vi.hoisted(() => ({
  invitationsMock: vi.fn(),
  createInvitationMock: vi.fn(),
  revokeInvitationMock: vi.fn(),
}))

vi.mock('@/api/organization', () => ({
  getOrganizationInvitations: invitationsMock,
  createOrganizationInvitation: createInvitationMock,
  revokeOrganizationInvitation: revokeInvitationMock,
}))

import MfaSettings from '../MfaSettings.vue'
import InvitationManager from '../InvitationManager.vue'

const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh } })

function mountWithMessage(component: unknown, props: Record<string, unknown> = {}) {
  const Host = defineComponent({
    render: () => h(NMessageProvider, null, { default: () => h(component as never, props) }),
  })
  return mount(Host, { global: { plugins: [i18n, naive] }, attachTo: document.body })
}

function setInput(selector: string, value: string) {
  const input = document.querySelector(selector) as HTMLInputElement | null
  expect(input, `input ${selector} 应在 DOM 中`).toBeTruthy()
  input!.value = value
  input!.dispatchEvent(new Event('input'))
}

function click(selector: string) {
  const element = document.querySelector(selector) as HTMLElement | null
  expect(element, `元素 ${selector} 应在 DOM 中`).toBeTruthy()
  element!.click()
}

beforeEach(() => {
  vi.clearAllMocks()
  statusMock.mockResolvedValue({
    data: {
      data: { enabled: false, enrolled: false, recovery_codes_remaining: 0, enabled_at: null },
    },
  })
  enrollMock.mockResolvedValue({
    data: { data: { secret: 'JBSWY3DPEHPK3PXP', otpauth_uri: 'otpauth://totp/x' } },
  })
  verifyMock.mockResolvedValue({
    data: { data: { recovery_codes: ['AAAAA-BBBBB', 'CCCCC-DDDDD'] } },
  })
  invitationsMock.mockResolvedValue({
    data: {
      data: {
        items: [
          {
            id: 1,
            email: 'invitee@example.com',
            role: 'member',
            status: 'pending',
            expires_at: null,
            accepted_at: null,
            revoked_at: null,
            created_at: null,
          },
        ],
      },
    },
  })
  createInvitationMock.mockResolvedValue({
    data: {
      data: {
        id: 2,
        email: 'new@example.com',
        role: 'member',
        status: 'pending',
        email_queued: true,
      },
    },
  })
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('MfaSettings', () => {
  it('未启用时绑定并验证，随后展示一次性恢复码', async () => {
    const wrapper = mountWithMessage(MfaSettings)
    await flushPromises()
    expect(statusMock).toHaveBeenCalled()

    click('[data-testid="mfa-enroll"]')
    await flushPromises()
    expect(enrollMock).toHaveBeenCalled()
    const secretInput = document.querySelector(
      '[data-testid="mfa-secret"] input'
    ) as HTMLInputElement | null
    expect(secretInput?.value).toBe('JBSWY3DPEHPK3PXP')

    setInput('[data-testid="mfa-verify-code"] input', '123456')
    click('[data-testid="mfa-verify"]')
    await flushPromises()
    expect(verifyMock).toHaveBeenCalledWith('123456')
    expect(document.body.textContent).toContain('AAAAA-BBBBB')
    wrapper.unmount()
  })

  it('批次七十八：强制模式下展示组织策略横幅', async () => {
    const wrapper = mountWithMessage(MfaSettings, { enforce: true })
    await flushPromises()
    expect(document.querySelector('[data-testid="mfa-enforce-banner"]')).toBeTruthy()
    wrapper.unmount()
  })

  it('批次七十八：强制模式下启用后隐藏关闭入口', async () => {
    statusMock.mockResolvedValue({
      data: {
        data: {
          enabled: true,
          enrolled: true,
          recovery_codes_remaining: 8,
          enabled_at: null,
        },
      },
    })
    const wrapper = mountWithMessage(MfaSettings, { enforce: true })
    await flushPromises()
    expect(document.querySelector('[data-testid="mfa-disable"]')).toBeNull()
    expect(document.querySelector('[data-testid="mfa-regenerate"]')).toBeTruthy()
    wrapper.unmount()
  })
})

describe('InvitationManager', () => {
  it('渲染邀请列表并发送新邀请', async () => {
    const wrapper = mountWithMessage(InvitationManager, { orgId: 1 })
    await flushPromises()
    expect(wrapper.text()).toContain('invitee@example.com')

    setInput('[data-testid="invitation-email"] input', 'new@example.com')
    click('[data-testid="invitation-send"]')
    await flushPromises()
    expect(createInvitationMock).toHaveBeenCalledWith(1, {
      email: 'new@example.com',
      role: 'member',
    })
    wrapper.unmount()
  })
})
