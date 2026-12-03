/**
 * 登录页企业 SSO 入口（批次十九）。
 *
 * 契约：
 * - 登录模式显示组织 ID 输入与 SSO 按钮；注册模式不显示；
 * - `?sso=<org>` 深链预填组织 ID；
 * - 组织 ID 为空时按钮禁用（不发起无意义的 start 跳转）。
 */
import { describe, it, expect, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import { createI18n } from 'vue-i18n'
import { NForm, NFormItem, NInput, NButton, NIcon } from 'naive-ui'
import zh from '@/locales/zh'

import LoginView from '../index.vue'

vi.mock('@/utils/message', () => ({
  useDedupedMessage: () => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }),
}))
vi.mock('@/stores/user', () => ({ useUserStore: () => ({ login: vi.fn(), register: vi.fn() }) }))

const i18n = createI18n({ legacy: false, locale: 'zh', fallbackLocale: 'zh', messages: { zh } })

function makeRouter(): Router {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/login', name: 'Login', component: { template: '<div />' } },
      { path: '/register', name: 'Register', component: { template: '<div />' } },
    ],
  })
}

async function mountAt(path: string) {
  const router = makeRouter()
  await router.push(path)
  await router.isReady()
  return mount(LoginView, {
    global: {
      plugins: [i18n, router],
      components: { NForm, NFormItem, NInput, NButton, NIcon },
    },
  })
}

describe('登录页企业 SSO 入口', () => {
  it('登录模式显示 SSO 入口，注册模式隐藏', async () => {
    const login = await mountAt('/login')
    await flushPromises()
    expect(login.find('[data-testid="sso-org-input"]').exists()).toBe(true)
    expect(login.find('[data-testid="sso-start"]').exists()).toBe(true)

    const register = await mountAt('/register')
    await flushPromises()
    expect(register.find('[data-testid="sso-org-input"]').exists()).toBe(false)
  })

  it('?sso=<org> 深链预填组织 ID，空值按钮禁用', async () => {
    const wrapper = await mountAt('/login?sso=42')
    await flushPromises()
    const input = wrapper.get('[data-testid="sso-org-input"] input')
    expect((input.element as HTMLInputElement).value).toBe('42')
    expect(wrapper.get('[data-testid="sso-start"]').attributes('disabled')).toBeUndefined()

    await input.setValue('')
    expect(wrapper.get('[data-testid="sso-start"]').attributes('disabled')).toBeDefined()
  })

  it('?sso_error=<code> 显示本地化错误，而不是 JSON 页面', async () => {
    const wrapper = await mountAt('/login?sso_error=sso_disabled')
    await flushPromises()
    expect(wrapper.get('[data-testid="sso-login-error"]').text()).toContain('企业 SSO 当前未启用')
  })
})
