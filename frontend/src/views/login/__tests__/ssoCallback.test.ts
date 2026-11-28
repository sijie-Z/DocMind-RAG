/**
 * 企业 SSO 回调页（批次十九）。
 *
 * 契约：
 * - token 只经 POST exchange 获取，URL 只出现一次性 code；
 * - 成功按 return_to（站内净化后）跳转，默认 /dashboard；
 * - 错误码映射为四语文案，且不调用 exchange；
 * - exchange 失败保留错误态并给出返回登录入口。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { NButton, NSpin } from 'naive-ui'
import zh from '@/locales/zh'

const routeState = vi.hoisted(() => ({ query: {} as Record<string, unknown> }))
const routerMock = vi.hoisted(() => ({ replace: vi.fn(), push: vi.fn() }))
vi.mock('vue-router', () => ({
  useRoute: () => routeState,
  useRouter: () => routerMock,
}))

const storeMock = vi.hoisted(() => ({ completeSsoLogin: vi.fn() }))
vi.mock('@/stores/user', () => ({ useUserStore: () => storeMock }))

import SsoCallback from '../SsoCallback.vue'

const i18n = createI18n({ legacy: false, locale: 'zh', fallbackLocale: 'zh', messages: { zh } })

function mountPage() {
  return mount(SsoCallback, {
    global: { plugins: [i18n], components: { NButton, NSpin } },
  })
}

describe('SSO callback page', () => {
  beforeEach(() => {
    routeState.query = {}
    routerMock.replace.mockReset()
    storeMock.completeSsoLogin.mockReset()
  })

  it('成功：POST exchange 后跳转 return_to', async () => {
    routeState.query = { code: 'one-time', return_to: '/chat?session=1' }
    storeMock.completeSsoLogin.mockResolvedValueOnce({ success: true })
    mountPage()
    await flushPromises()

    expect(storeMock.completeSsoLogin).toHaveBeenCalledWith('one-time')
    expect(routerMock.replace).toHaveBeenCalledWith('/chat?session=1')
  })

  it('成功但无 return_to：默认 /dashboard', async () => {
    routeState.query = { code: 'one-time' }
    storeMock.completeSsoLogin.mockResolvedValueOnce({ success: true })
    mountPage()
    await flushPromises()
    expect(routerMock.replace).toHaveBeenCalledWith('/dashboard')
  })

  it('成功但 return_to 为外站：回落 /dashboard', async () => {
    routeState.query = { code: 'one-time', return_to: 'https://evil.example.com/x' }
    storeMock.completeSsoLogin.mockResolvedValueOnce({ success: true })
    mountPage()
    await flushPromises()
    expect(routerMock.replace).toHaveBeenCalledWith('/dashboard')
  })

  it('错误 query：不调用 exchange，显示状态错误文案', async () => {
    routeState.query = { error: 'sso_state_invalid' }
    const wrapper = mountPage()
    await flushPromises()

    expect(storeMock.completeSsoLogin).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="sso-callback-error"]').text()).toContain('登录请求已失效')
  })

  it('exchange 失败：显示本地化错误并可返回登录页', async () => {
    routeState.query = { code: 'used' }
    storeMock.completeSsoLogin.mockResolvedValueOnce({ success: false, message: 'code expired' })
    const wrapper = mountPage()
    await flushPromises()

    const text = wrapper.get('[data-testid="sso-callback-error"]').text()
    expect(text).toContain('登录未能完成')
    expect(text).not.toContain('code expired')
    await wrapper.get('[data-testid="sso-back-to-login"]').trigger('click')
    expect(routerMock.replace).toHaveBeenCalledWith({ name: 'Login' })
  })
})
