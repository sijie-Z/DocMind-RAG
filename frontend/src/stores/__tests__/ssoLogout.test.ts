/**
 * SSO 会话登出接线（批次二十一）：RP-initiated logout。
 *
 * 契约：
 * - 只有 SSO 建立的会话（localStorage 标记）才调用 /auth/sso/logout；
 * - 返回 logout_url 时跳转 IdP；返回 null 时只完成本地登出，不再调用 /auth/logout；
 * - SSO 端点失败时回退到既有 /auth/logout，本地登出永不抛错；
 * - 密码会话完全不触碰 SSO 端点。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

const routerMocks = vi.hoisted(() => ({
  push: vi.fn(),
  currentRoute: { value: { name: 'Dashboard' } as { name: string } },
}))

vi.mock('@/router', () => ({
  default: { currentRoute: routerMocks.currentRoute, push: routerMocks.push },
}))

vi.mock('@/api/auth', () => ({
  exchangeSsoCode: vi.fn(),
  loginWithJson: vi.fn(),
  register: vi.fn(),
  getUserProfile: vi.fn(),
  logout: vi.fn(),
}))

vi.mock('@/api/sso', () => ({
  logoutSso: vi.fn(),
  getOrganizationSso: vi.fn(),
  updateOrganizationSso: vi.fn(),
  deleteOrganizationSso: vi.fn(),
}))

vi.mock('@/api/user', () => ({
  getUserSettings: vi.fn(),
  updateUserSettings: vi.fn(),
  getMyOrganizations: vi.fn(),
  switchOrganization: vi.fn(),
}))

vi.mock('@/utils/auth', () => ({
  getToken: vi.fn(() => 'access-token-abc'),
  getRefreshToken: vi.fn(() => 'refresh-token-abc'),
  setToken: vi.fn(),
  setRefreshToken: vi.fn(),
  removeToken: vi.fn(),
}))

vi.mock('@/utils/request', () => ({
  clearDefaultAuth: vi.fn(),
}))

import { useUserStore } from '@/stores/user'
import { logout as apiLogout } from '@/api/auth'
import { logoutSso } from '@/api/sso'

const SSE_KEY = 'docmind_sso_session'
const mockedApiLogout = vi.mocked(apiLogout)
const mockedLogoutSso = vi.mocked(logoutSso)

let warnSpy: ReturnType<typeof vi.spyOn>
let assignMock: ReturnType<typeof vi.fn>

beforeEach(() => {
  localStorage.clear()
  setActivePinia(createPinia())
  vi.clearAllMocks()
  mockedApiLogout.mockResolvedValue({ data: { message: '登出成功' } } as never)
  mockedLogoutSso.mockResolvedValue({ data: { message: '登出成功', logout_url: null } } as never)
  routerMocks.currentRoute.value.name = 'Dashboard'
  warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
  // jsdom 的 Location.assign 不可 spy；用 stubGlobal 替换整个 location 对象。
  assignMock = vi.fn()
  vi.stubGlobal('location', { assign: assignMock })
})

afterEach(() => {
  warnSpy.mockRestore()
  vi.unstubAllGlobals()
})

const seedSsoSession = (sso = true) => {
  localStorage.setItem(
    'user_info',
    JSON.stringify({ id: 1, username: 'u1', organization_id: 7 })
  )
  if (sso) localStorage.setItem(SSE_KEY, '1')
  return useUserStore()
}

describe('userStore.logout · RP-initiated logout', () => {
  it('SSO 会话：调用 /auth/sso/logout，返回 null 时不再调用 /auth/logout', async () => {
    const store = seedSsoSession()

    await store.logout()

    expect(mockedLogoutSso).toHaveBeenCalledWith('refresh-token-abc', 'access-token-abc', 7)
    expect(mockedApiLogout).not.toHaveBeenCalled()
    expect(assignMock).not.toHaveBeenCalled()
    expect(localStorage.getItem(SSE_KEY)).toBeNull()
    expect(store.userInfo).toBeNull()
    expect(routerMocks.push).toHaveBeenCalledWith({ name: 'Login' })
  })

  it('SSO 会话：返回 logout_url 时跳转 IdP', async () => {
    const store = seedSsoSession()
    mockedLogoutSso.mockResolvedValueOnce({
      data: { message: '登出成功', logout_url: 'https://idp.example.com/logout?client_id=c' },
    } as never)

    await store.logout()

    expect(assignMock).toHaveBeenCalledWith('https://idp.example.com/logout?client_id=c')
    expect(mockedApiLogout).not.toHaveBeenCalled()
    expect(store.userInfo).toBeNull()
  })

  it('SSO 端点失败：回退 /auth/logout，且不抛未处理异常', async () => {
    const store = seedSsoSession()
    mockedLogoutSso.mockRejectedValueOnce(new Error('sso endpoint unavailable'))

    await expect(store.logout()).resolves.toBeUndefined()

    expect(mockedApiLogout).toHaveBeenCalledWith('refresh-token-abc', 'access-token-abc')
    expect(warnSpy).toHaveBeenCalled()
    expect(store.userInfo).toBeNull()
  })

  it('密码会话：绝不调用 /auth/sso/logout', async () => {
    const store = seedSsoSession(false)

    await store.logout()

    expect(mockedLogoutSso).not.toHaveBeenCalled()
    expect(mockedApiLogout).toHaveBeenCalledTimes(1)
  })
})
