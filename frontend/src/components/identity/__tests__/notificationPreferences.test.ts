/**
 * 批次七十八：用户审批/预算邮件偏好组件。
 *
 * 变异点：读取偏好不应用（false 仍显示开启）→ 红；保存不调用更新 API → 红。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createI18n } from 'vue-i18n'
import naive, { NMessageProvider } from 'naive-ui'
import zh from '@/locales/zh'

const { getSettingsMock, updateSettingsMock } = vi.hoisted(() => ({
  getSettingsMock: vi.fn(),
  updateSettingsMock: vi.fn(),
}))

vi.mock('@/api/user', () => ({
  getUserSettings: getSettingsMock,
}))

vi.mock('@/stores/user', () => ({
  useUserStore: () => ({ updateSettings: updateSettingsMock }),
}))

import NotificationPreferences from '../NotificationPreferences.vue'

const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh } })

function mountComponent() {
  const Host = defineComponent({
    render: () => h(NMessageProvider, null, { default: () => h(NotificationPreferences) }),
  })
  return mount(Host, { global: { plugins: [i18n, naive] }, attachTo: document.body })
}

function click(selector: string) {
  const element = document.querySelector(selector) as HTMLElement | null
  expect(element, `元素 ${selector} 应在 DOM 中`).toBeTruthy()
  element!.click()
}

beforeEach(() => {
  vi.clearAllMocks()
  getSettingsMock.mockResolvedValue({
    data: { data: { language: 'zh', theme: 'light', email_notify_approval: false } },
  })
  updateSettingsMock.mockResolvedValue({ success: true })
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('NotificationPreferences', () => {
  it('读取并应用已有偏好（false = 关闭）', async () => {
    const wrapper = mountComponent()
    await flushPromises()
    expect(getSettingsMock).toHaveBeenCalled()
    const approvalSwitch = document.querySelector(
      '[data-testid="notify-approval-switch"]'
    ) as HTMLElement | null
    expect(approvalSwitch).toBeTruthy()
    // 默认接收 + 显式 false → 开关关闭；未设置的预算偏好保持默认开启。
    expect(approvalSwitch!.getAttribute('aria-checked')).toBe('false')
    wrapper.unmount()
  })

  it('保存时提交两项邮件偏好', async () => {
    const wrapper = mountComponent()
    await flushPromises()
    click('[data-testid="notify-save"]')
    await flushPromises()
    expect(updateSettingsMock).toHaveBeenCalledWith({
      email_notify_approval: false,
      email_notify_budget: true,
    })
    wrapper.unmount()
  })
})
