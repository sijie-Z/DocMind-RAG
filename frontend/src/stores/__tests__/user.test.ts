/**
 * T3 判别测试 · admin 判定契约（W0-1 / ADR-001 D3）
 *
 * 契约（本测试钉死）：
 *  - 平台管理员只认显式 is_superuser === true（严格布尔）；
 *  - 组织管理员认当前组织的 is_org_admin === true（per-org 角色，后端下发）；
 *  - isAdmin = is_superuser || is_org_admin；
 *  - users.role 只是展示标签，role === 'admin' 单独不再成立。
 *  - 登录 payload 与 /users/me 里的标志进入 store 后立即生效；
 *  - 菜单过滤与路由守卫消费同一个 isAdmin / isSuperuser。
 *
 * 变异（预计红）：isAdmin 退回 `role === 'admin'`，或漏掉 is_org_admin。
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('@/api/auth', () => ({
  exchangeSsoCode: vi.fn(),
  loginWithJson: vi.fn(),
  register: vi.fn(),
  getUserProfile: vi.fn(),
  logout: vi.fn().mockResolvedValue({}),
}))
vi.mock('@/api/user', () => ({
  getUserSettings: vi.fn(() => Promise.resolve({ data: {} })),
  updateUserSettings: vi.fn(() => Promise.resolve({ data: {} })),
  updateUserProfile: vi.fn(() => Promise.resolve({ data: {} })),
  switchOrganization: vi.fn(),
}))
vi.mock('@/utils/request', () => ({
  clearDefaultAuth: vi.fn(),
}))
vi.mock('@/utils/request', () => ({
  clearDefaultAuth: vi.fn(),
}))

vi.mock('@/utils/auth', () => ({
  getToken: vi.fn(() => ''),
  getRefreshToken: vi.fn(() => ''),
  setToken: vi.fn(),
  setRefreshToken: vi.fn(),
  removeToken: vi.fn(),
}))

import { useUserStore } from '@/stores/user'
import { exchangeSsoCode, loginWithJson, getUserProfile } from '@/api/auth'
import { getUserSettings, switchOrganization as switchOrganizationApi } from '@/api/user'
import { useNotificationStore } from '@/stores/notification'
import { getToken, setRefreshToken, setToken } from '@/utils/auth'
import type { UserInfo } from '@/types/user'

function makeInfo(overrides: Partial<UserInfo> = {}): UserInfo {
  return {
    id: 7,
    username: 'claim_probe',
    email: 'claim_probe@example.com',
    isAdmin: false,
    createdAt: '',
    organizations: [],
    ...overrides,
  }
}

describe('useUserStore · isAdmin 组合判定', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    vi.clearAllMocks()
  })

  it('role=admin 单独不成立（展示标签不再参与授权）', () => {
    const store = useUserStore()
    store.userInfo = makeInfo({ role: 'admin' })
    expect(store.isAdmin).toBe(false)
  })

  it('role=user + is_superuser=true → isAdmin / isSuperuser 成立', () => {
    const store = useUserStore()
    store.userInfo = makeInfo({ role: 'user', is_superuser: true })
    expect(store.isAdmin).toBe(true)
    expect(store.isSuperuser).toBe(true)
  })

  it('role=user + is_org_admin=true → isAdmin 成立（组织管理菜单可见）', () => {
    const store = useUserStore()
    store.userInfo = makeInfo({ role: 'user', is_org_admin: true })
    expect(store.isAdmin).toBe(true)
    expect(store.isOrgAdmin).toBe(true)
    expect(store.isSuperuser).toBe(false)
  })

  it('role=user + is_superuser=false → isAdmin 不成立', () => {
    const store = useUserStore()
    store.userInfo = makeInfo({ role: 'user', is_superuser: false })
    expect(store.isAdmin).toBe(false)
  })

  it('role 缺失 + is_superuser=true → isAdmin 仍成立', () => {
    const store = useUserStore()
    store.userInfo = makeInfo({ is_superuser: true })
    expect(store.isAdmin).toBe(true)
  })

  it('is_superuser 为字符串 "true" 不算管理员（严格布尔判定）', () => {
    const store = useUserStore()
    store.userInfo = makeInfo({ role: 'user', is_superuser: 'true' as unknown as boolean })
    expect(store.isAdmin).toBe(false)
  })

  it('登录 payload 下发的 is_superuser 进入 store 后 isAdmin 成立', async () => {
    vi.mocked(loginWithJson).mockResolvedValue({
      data: {
        data: {
          access_token: 'access-token',
          token_type: 'bearer',
          expires_in: 60,
          refresh_token: 'refresh-token',
          user_info: makeInfo({ role: 'user', is_superuser: true }),
        },
      },
    } as never)

    const store = useUserStore()
    const result = await store.login({ username: 'claim_probe', password: 'ValidPass123!' })

    expect(result.success).toBe(true)
    expect(store.userInfo?.is_superuser).toBe(true)
    expect(store.isAdmin).toBe(true)
  })

  it('getUserInfo（路由守卫刷新路径）拿到 role=user + is_superuser=true → isAdmin 成立', async () => {
    vi.mocked(getToken).mockReturnValue('valid-token')
    vi.mocked(getUserProfile).mockResolvedValue({
      data: makeInfo({ role: 'user', is_superuser: true }),
    } as never)

    const store = useUserStore()
    await store.getUserInfo()

    expect(store.userInfo?.is_superuser).toBe(true)
    expect(store.isAdmin).toBe(true)
  })

  it('切换组织不清空通知；登出才清空（通知是用户级数据）', async () => {
    const notif = useNotificationStore()
    notif.headerItems = [
      { id: 1, title: '标题', content: '内容', type: 'system', is_read: false, created_at: '' },
    ] as never
    notif.unreadCount = 3
    notif.loadedOnce = true

    const store = useUserStore()
    store.userInfo = makeInfo({ id: 7 })
    store.token = 'tok'

    vi.mocked(switchOrganizationApi).mockResolvedValueOnce({
      data: { data: { organization_id: 2, is_org_admin: false } },
    } as never)
    await store.switchOrganization(2)
    expect(notif.unreadCount).toBe(3)
    expect(notif.headerItems).toHaveLength(1)

    await store.logout({ navigate: false })
    expect(notif.unreadCount).toBe(0)
    expect(notif.headerItems).toEqual([])
  })
})

describe('useUserStore · fetchSettings 并发单飞', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    vi.clearAllMocks()
  })

  it('同时调用只发一次请求；settle 后再调用会重新拉取（不缓存结果）', async () => {
    let resolveRequest!: (value: unknown) => void
    const deferred = new Promise((resolve) => {
      resolveRequest = resolve
    })
    vi.mocked(getUserSettings).mockReturnValueOnce(deferred as never)

    const store = useUserStore()
    const first = store.fetchSettings()
    const second = store.fetchSettings()
    expect(getUserSettings).toHaveBeenCalledTimes(1)

    resolveRequest({ data: { data: { theme: 'dark' } } })
    await Promise.all([first, second])
    expect(store.settings.theme).toBe('dark')

    vi.mocked(getUserSettings).mockResolvedValueOnce({ data: { data: {} } } as never)
    await store.fetchSettings()
    expect(getUserSettings).toHaveBeenCalledTimes(2)
  })

  it('身份切换后在途的旧设置响应被丢弃（不得写进新会话）', async () => {
    let resolveRequest!: (value: unknown) => void
    const deferred = new Promise((resolve) => {
      resolveRequest = resolve
    })
    vi.mocked(getUserSettings).mockReturnValueOnce(deferred as never)

    const store = useUserStore()
    store.userInfo = makeInfo({ id: 7 })
    const pending = store.fetchSettings()

    vi.mocked(loginWithJson).mockResolvedValueOnce({
      data: { data: { access_token: 'token-2', user_info: makeInfo({ id: 99 }) } },
    } as never)
    await store.login({ username: 'other', password: 'x' })

    resolveRequest({ data: { data: { theme: 'dark' } } })
    await pending
    expect(store.settings.theme).not.toBe('dark')
  })

  it('登出后在途设置请求失效：新会话重新拉取，旧账号响应被丢弃', async () => {
    let resolveRequest!: (value: unknown) => void
    const deferred = new Promise((resolve) => {
      resolveRequest = resolve
    })
    vi.mocked(getUserSettings).mockReturnValueOnce(deferred as never)

    const store = useUserStore()
    store.userInfo = makeInfo({ id: 7 })
    store.token = 'tok'
    const pending = store.fetchSettings()

    await store.logout({ navigate: false })

    vi.mocked(getUserSettings).mockResolvedValueOnce({
      data: { data: { theme: 'dark' } },
    } as never)
    expect(await store.fetchSettings()).toBe(true)
    expect(getUserSettings).toHaveBeenCalledTimes(2)
    expect(store.settings.theme).toBe('dark')

    resolveRequest({ data: { data: { theme: 'light' } } })
    await pending
    expect(store.settings.theme).toBe('dark')
  })

  it('completeSsoLogin：一次性 code 换 token 并应用身份', async () => {
    vi.mocked(exchangeSsoCode).mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          access_token: 'sso-token',
          refresh_token: 'sso-refresh',
          expires_in: 3600,
          user_info: makeInfo({ id: 8, email: 'sso@example.com' }),
        },
      },
    } as never)

    const store = useUserStore()
    const result = await store.completeSsoLogin('one-time-code')

    expect(result).toEqual({ success: true, mfaEnrollmentRequired: false })
    expect(exchangeSsoCode).toHaveBeenCalledWith('one-time-code')
    expect(setToken).toHaveBeenCalledWith('sso-token', 3600)
    expect(setRefreshToken).toHaveBeenCalledWith('sso-refresh')
    expect(store.userInfo?.id).toBe(8)
    // 批次二十一：标记 SSO 会话，登出时才走 RP-initiated logout。
    expect(localStorage.getItem('docmind_sso_session')).toBe('1')
  })

  it('密码登录清除遗留的 SSO 会话标记，登出仍走 /auth/logout', async () => {
    localStorage.setItem('docmind_sso_session', '1')
    vi.mocked(loginWithJson).mockResolvedValueOnce({
      data: { data: { access_token: 'pwd-token', user_info: makeInfo({ id: 9 }) } },
    } as never)

    const store = useUserStore()
    await store.login({ username: 'pwd', password: 'x' })

    expect(localStorage.getItem('docmind_sso_session')).toBeNull()
  })

  it('completeSsoLogin：exchange 失败不写入身份', async () => {
    vi.mocked(exchangeSsoCode).mockRejectedValueOnce(new Error('code expired'))
    const store = useUserStore()
    const result = await store.completeSsoLogin('used-code')
    expect(result.success).toBe(false)
    expect(result.message).toContain('code expired')
    expect(setToken).not.toHaveBeenCalled()
  })

  it('completeSsoLogin：响应缺 user_info 时不落 token', async () => {
    vi.mocked(exchangeSsoCode).mockResolvedValueOnce({
      data: { success: true, data: { access_token: 'partial' } },
    } as never)
    const store = useUserStore()
    const result = await store.completeSsoLogin('partial-code')
    expect(result.success).toBe(false)
    expect(setToken).not.toHaveBeenCalled()
  })
})
