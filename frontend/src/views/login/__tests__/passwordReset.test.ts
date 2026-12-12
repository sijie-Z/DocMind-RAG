/**
 * 批次六十八：忘记密码 / 重置密码页面（恒定响应与错误态）。
 *
 * 变异点：SMTP 未配置时假装成功 → 红；重置成功提示/API 参数错误 → 红。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createI18n } from 'vue-i18n'
import naive, { NMessageProvider } from 'naive-ui'
import zh from '@/locales/zh'

const { forgotMock, resetMock } = vi.hoisted(() => ({
  forgotMock: vi.fn(),
  resetMock: vi.fn(),
}))

vi.mock('@/api/auth', () => ({
  forgotPassword: forgotMock,
  resetPassword: resetMock,
}))

vi.mock('vue-router', () => ({
  useRoute: () => ({ query: { token: 'reset-token-1' }, fullPath: '/reset-password?token=reset-token-1' }),
  useRouter: () => ({ replace: vi.fn() }),
}))

import ForgotPassword from '../ForgotPassword.vue'
import ResetPassword from '../ResetPassword.vue'

const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh } })

function mountPage(component: unknown) {
  const Host = defineComponent({
    render: () => h(NMessageProvider, null, { default: () => h(component as never) }),
  })
  return mount(Host, {
    global: {
      plugins: [i18n, naive],
      stubs: { RouterLink: { template: '<a><slot /></a>' } },
    },
    attachTo: document.body,
  })
}

function setInput(selector: string, value: string) {
  const input = document.querySelector(selector) as HTMLInputElement | null
  expect(input, `input ${selector} 应在 DOM 中`).toBeTruthy()
  input!.value = value
  input!.dispatchEvent(new Event('input'))
}

beforeEach(() => {
  vi.clearAllMocks()
  document.body.innerHTML = ''
  forgotMock.mockResolvedValue({ data: { success: true } })
  resetMock.mockResolvedValue({ data: { success: true } })
})

describe('ForgotPassword', () => {
  it('提交邮箱后展示恒定成功提示', async () => {
    const wrapper = mountPage(ForgotPassword)
    setInput('[data-testid="forgot-email"] input', 'alice@example.com')
    ;(document.querySelector('[data-testid="forgot-submit"]') as HTMLElement).click()
    await flushPromises()
    expect(forgotMock).toHaveBeenCalledWith('alice@example.com')
    expect(document.querySelector('[data-testid="forgot-sent"]')).toBeTruthy()
    wrapper.unmount()
  })

  it('SMTP 未配置时明确报错，不假装成功', async () => {
    forgotMock.mockRejectedValueOnce({
      response: { data: { error_code: 'SMTP_NOT_CONFIGURED', message: 'unconfigured' } },
    })
    const wrapper = mountPage(ForgotPassword)
    setInput('[data-testid="forgot-email"] input', 'alice@example.com')
    ;(document.querySelector('[data-testid="forgot-submit"]') as HTMLElement).click()
    await flushPromises()
    expect(document.querySelector('[data-testid="forgot-sent"]')).toBeFalsy()
    expect(document.querySelector('[data-testid="forgot-error"]')?.textContent).toContain(
      zh.passwordReset.smtpDisabled
    )
    wrapper.unmount()
  })
})

describe('ResetPassword', () => {
  it('两次密码一致时提交 token 与新密码', async () => {
    const wrapper = mountPage(ResetPassword)
    setInput('[data-testid="reset-password"] input', 'NewPassword123')
    setInput('[data-testid="reset-password-confirm"] input', 'NewPassword123')
    ;(document.querySelector('[data-testid="reset-submit"]') as HTMLElement).click()
    await flushPromises()
    expect(resetMock).toHaveBeenCalledWith('reset-token-1', 'NewPassword123')
    expect(document.querySelector('[data-testid="reset-done"]')).toBeTruthy()
    wrapper.unmount()
  })
})
