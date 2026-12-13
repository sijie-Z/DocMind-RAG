import { defineStore } from 'pinia'
import { ref, computed, watch } from 'vue'
import { loginWithJson, register as apiRegister, getUserProfile, logout as apiLogout, exchangeSsoCode } from '@/api/auth'
import { setToken, setRefreshToken, removeToken, getToken, getRefreshToken } from '@/utils/auth'
import type { UserInfo, LoginForm, RegisterForm } from '@/types/user'
import type { AxiosError } from 'axios'
import { useAppStore } from './app'
import { useAgentStore } from './agent'
import { useChatStore } from './chat'
import { useNotificationStore } from './notification'
import { getUserSettings, updateUserSettings, getMyOrganizations, switchOrganization as switchOrganizationApi, type UserSettings } from '@/api/user'

function _extractErrorMessage(error: unknown, fallback: string): string {
  const axiosErr = error as AxiosError<{ message?: string; detail?: string }>
  return (
    axiosErr.response?.data?.message ??
    axiosErr.response?.data?.detail ??
    (error instanceof Error ? error.message : null) ??
    fallback
  )
}

function _createAuthScopeChangedError() {
  return Object.assign(new Error('Authentication context changed during user validation'), {
    authScopeChanged: true,
  })
}

// 标记「本次会话由企业 SSO 建立」：只有这类会话在登出时才请求
// /auth/sso/logout 并可能跳转 IdP；密码登录会话保持既有 /auth/logout 路径。
const SSO_SESSION_STORAGE_KEY = 'docmind_sso_session'

export const useUserStore = defineStore('user', () => {
  // 状态
  function _loadUserInfo(): UserInfo | null {
    try {
      const raw = localStorage.getItem('user_info')
      return raw ? JSON.parse(raw) : null
    } catch { return null }
  }
  const userInfo = ref<UserInfo | null>(_loadUserInfo())
  const token = ref<string>(getToken() || '')
  const currentOrganizationId = ref<number | null>(null)
  // 组织上下文版本号：每次成功切换组织递增。布局层把它并入页面 key，
  // 使当前页面重挂载，文档/会话等 onMounted 拉取按新组织重新发起。
  const organizationVersion = ref(0)
  // 服务可用性标记：/users/me 遇 5xx/网络错误时为 true（保留会话，供全局横幅/不可用页消费）
  const authServiceUnavailable = ref(false)
  const myOrganizations = ref<Array<{ id: number; name: string }>>([])
  let organizationsRequest: Promise<Array<{ id: number; name: string }>> | null = null
  let organizationsRequestSeq = 0
  let settingsRequest: Promise<boolean> | null = null
  let settingsRequestSeq = 0
  let authScopeVersion = 0

  const resetAgentAndChat = () => {
    useAgentStore().resetForIdentityChange()
    useChatStore().resetForIdentityChange()
  }

  // 通知是用户级数据（后端按 user_id 过滤，无组织维度）：只有真正的账号切换/
  // 登出才清；切换组织不得清空铃铛。
  const resetNotifications = () => {
    useNotificationStore().resetForIdentityChange()
  }

  const invalidateOrganizationsRequest = () => {
    organizationsRequest = null
    organizationsRequestSeq += 1
  }

  const invalidateSettingsRequest = () => {
    settingsRequest = null
    settingsRequestSeq += 1
  }
  const clearIdentityScopedStorage = () => {
    localStorage.removeItem('user_info')
    localStorage.removeItem('activeSystemPrompt')
    localStorage.removeItem('activeSystemPromptName')
    localStorage.removeItem(SSO_SESSION_STORAGE_KEY)
  }

  // User settings state
  const settings = ref<UserSettings>({
    language: localStorage.getItem('language') || 'zh',
    theme: localStorage.getItem('theme') || 'light',
  })

  // 仅在 getUserInfo 验证成功后由 _applyValidatedAuth 统一设置
  const _applyValidatedAuth = (accessToken: string | undefined, info: UserInfo | undefined) => {
    if (accessToken) {
      token.value = accessToken
    }
    if (info) {
      if (userInfo.value && userInfo.value.id !== info.id) {
        // 支持不经过空用户态的直接换账号：旧账号的异步组织请求一并失效。
        authScopeVersion += 1
        invalidateOrganizationsRequest()
        invalidateSettingsRequest()
        myOrganizations.value = []
        resetAgentAndChat()
        resetNotifications()
        clearIdentityScopedStorage()
      }
      userInfo.value = info
      currentOrganizationId.value = info.organization_id || null
      if (info.preferences) {
        try {
          const prefs = typeof info.preferences === 'string'
            ? JSON.parse(info.preferences)
            : info.preferences
          if (prefs?.theme) {
            // 服务端水合：只应用主题，不回写 /users/me（避免登录首屏无谓 PUT）。
            useAppStore().setTheme(prefs.theme, { persist: false })
          }
        } catch { /* non-critical */ }
      }
    }
  }
  
  // 监听 userInfo 变化并持久化
  watch(userInfo, (newVal) => {
    if (newVal) {
      localStorage.setItem('user_info', JSON.stringify(newVal))
    } else {
      localStorage.removeItem('user_info')
    }
  }, { deep: true })
  
  // 计算属性
  const isLoggedIn = computed(() => !!token.value && !!userInfo.value)
  // W0-1（ADR-001 D3）：admin 判定与后端同口径——
  //   平台管理员只认显式 is_superuser；
  //   组织管理员认当前组织的 is_org_admin（per-org 角色，由后端下发）；
  //   users.role 只是展示标签，不再作为授权信号。
  // 菜单过滤（layouts）与路由守卫（router）都消费这同一个计算属性。
  const isSuperuser = computed(() => userInfo.value?.is_superuser === true)
  // RBAC 显隐（登录态即知的权限集）：后端 /users/me 与登录 user_info 下发
  // permissions: string[]。字段缺失（旧后端）→ 未知，调用方应保持可见（诚实降级）。
  const permissions = computed<string[] | null>(() => {
    const p = userInfo.value?.permissions
    return Array.isArray(p) ? p : null
  })
  /** 是否拥有某权限；permissions 未下发时返回 null（未知，勿据此隐藏入口） */
  const can = (perm: string): boolean | null => {
    if (permissions.value === null) return null
    if (isSuperuser.value) return true
    return permissions.value.includes(perm)
  }
  const isOrgAdmin = computed(() => userInfo.value?.is_org_admin === true)
  const isAdmin = computed(() => isSuperuser.value || isOrgAdmin.value)
  const currentOrgId = computed(() => currentOrganizationId.value || userInfo.value?.organization_id || null)

  const setCurrentOrganization = (orgId: number) => {
    currentOrganizationId.value = orgId
  }

  /**
   * 切换当前组织（B1）：先由服务端校验成员关系并落库，成功后才更新本地上下文。
   * 服务端失败时本地状态与版本号保持不变——不制造“前端已切换、服务端未切换”的假成功。
   * 切到当前组织是幂等空操作，不产生请求。
   */
  const switchOrganization = async (orgId: number) => {
    if (orgId === currentOrgId.value) {
      return { success: true as const, organizationId: orgId }
    }
    const response = await switchOrganizationApi(orgId)
    const resData = response.data as unknown as Record<string, unknown>
    const payload = (
      resData.data && typeof resData.data === 'object' ? resData.data : resData
    ) as Record<string, unknown>
    const appliedOrgId = Number(payload.organization_id ?? orgId)
    // 服务端已确认切换：废弃旧组织请求，再清态并加载新组织页面。
    invalidateOrganizationsRequest()
    resetAgentAndChat()
    currentOrganizationId.value = appliedOrgId
    if (userInfo.value) {
      // W0-1：服务端随切换结果回传目标组织的 per-org 管理身份；
      // 立即更新，避免组织管理菜单最长滞后到下次 /users/me（5 分钟）。
      const targetIsOrgAdmin = payload.is_org_admin
      userInfo.value = {
        ...userInfo.value,
        organization_id: appliedOrgId,
        ...(typeof targetIsOrgAdmin === 'boolean'
          ? { is_org_admin: targetIsOrgAdmin }
          : {}),
        // 权限是 per-org 的：随切换即时更新（否则显隐按旧组织判断，双向错）
        ...(Array.isArray(payload.permissions) ? { permissions: payload.permissions } : {}),
      }
    }
    organizationVersion.value += 1
    return { success: true as const, organizationId: appliedOrgId }
  }

  /**
   * 当前用户可切换的组织列表（成员关系 + 主组织兜底）。
   * 同时对齐服务端返回的 `current_organization_id`：多设备/多标签页下
   * 当前组织以服务端为准，避免本地标签短暂漂移。
   * 拉取失败时返回空数组，由切换器据当前组织状态决定可见性。
   *
   * T7：列表提升为共享状态 `myOrganizations`——顶栏组织切换器与移动端
   * 用户菜单同源消费；布局层与切换器同 tick 挂载时，并发请求共享同一次
   * GET（去重），不重复打接口。
   */
  const fetchMyOrganizations = async () => {
    if (organizationsRequest) return organizationsRequest
    const requestScope = authScopeVersion
    const requestSeq = ++organizationsRequestSeq
    const isCurrentRequest = () =>
      requestScope === authScopeVersion && requestSeq === organizationsRequestSeq
    const request = (async () => {
      try {
        const response = await getMyOrganizations()
        if (!isCurrentRequest()) return [] as Array<{ id: number; name: string }>
        const resData = response.data as unknown as Record<string, unknown>
        const payload = (
          resData.data && typeof resData.data === 'object' ? resData.data : resData
        ) as Record<string, unknown>
        const organizations = Array.isArray(payload.organizations) ? payload.organizations : []
        const serverOrgId = payload.current_organization_id
        if (typeof serverOrgId === 'number' && serverOrgId !== currentOrgId.value) {
          // 多设备导致的服务端组织漂移也按一次成功切换处理，先隔离旧组织数据。
          resetAgentAndChat()
          currentOrganizationId.value = serverOrgId
          if (userInfo.value) {
            userInfo.value = { ...userInfo.value, organization_id: serverOrgId }
          }
          organizationVersion.value += 1
        }
        myOrganizations.value = organizations as Array<{ id: number; name: string }>
        return organizations as Array<{ id: number; name: string }>
      } catch {
        if (isCurrentRequest()) myOrganizations.value = []
        return [] as Array<{ id: number; name: string }>
      } finally {
        if (requestSeq === organizationsRequestSeq) organizationsRequest = null
      }
    })()
    organizationsRequest = request
    return request
  }
  
  // 密码登录与 SSO exchange 共用：写入 token/refresh/用户身份。
  // 登录响应双兼容（data 包装或平铺）由调用方解包后传入 payload。
  // `sso` 只由 SSO exchange 传 true：决定登出时是否走 RP-initiated logout。
  const _applyTokenPayload = async (
    payload: Record<string, unknown>,
    options?: { sso?: boolean }
  ) => {
    const access_token = payload.access_token as string
    const refresh_token = payload.refresh_token as string | undefined
    const expires_in = payload.expires_in as number | undefined
    const loginUserInfo = payload.user_info as UserInfo | undefined

    setToken(access_token, expires_in ?? 86400)
    if (refresh_token) setRefreshToken(refresh_token)
    if (options?.sso) {
      localStorage.setItem(SSO_SESSION_STORAGE_KEY, '1')
    } else {
      localStorage.removeItem(SSO_SESSION_STORAGE_KEY)
    }

    if (loginUserInfo) {
      _applyValidatedAuth(access_token, loginUserInfo)
    } else {
      token.value = access_token
      await getUserInfo()
    }
  }

  // 方法
  const login = async (form: LoginForm) => {
    try {
      const response = await loginWithJson(form)
      const raw = response.data as unknown as Record<string, unknown>
      const payload = (raw?.data as Record<string, unknown>) ?? raw
      if (!payload || !payload.access_token) {
        throw new Error((raw?.message as string) || '后端返回数据格式错误')
      }

      await _applyTokenPayload(payload)

      // 用户设置由登录后的布局挂载统一拉取（fetchSettings 单飞）——登录页
      // 不重复发 GET /user/settings，避免首屏两个同源请求。

      return {
        success: true,
        mfaRequired: false,
        // 批次七十八：组织强制 MFA 时跳转强制绑定引导页。
        mfaEnrollmentRequired: userInfo.value?.mfa_enrollment_required === true
      }
    } catch (error: unknown) {
      // 批次六十八：MFA 挑战不是「登录失败」——客户端据此展示验证码输入框
      // 并重新提交（密码 + TOTP/恢复码），不提示用户名/密码错误。
      const errorCode = (error as AxiosError<{ error_code?: string }>)?.response?.data?.error_code
      if (errorCode === 'MFA_REQUIRED') {
        return {
          success: false,
          mfaRequired: true,
          message: _extractErrorMessage(error, '')
        }
      }
      return {
        success: false,
        mfaRequired: false,
        message: _extractErrorMessage(error, '登录失败')
      }
    }
  }

  // 企业 SSO 回调：一次性 code 换 token；失败由回调页展示，不在此弹全局 toast。
  // 批次七十五 H-01：启用 MFA 的账号返回 MFA_REQUIRED（code 未消费），
  // 回调页据此展示验证码输入框并用同一 code 重试。
  const completeSsoLogin = async (
    code: string,
    mfa?: { totp_code?: string; recovery_code?: string }
  ) => {
    try {
      const response = mfa ? await exchangeSsoCode(code, mfa) : await exchangeSsoCode(code)
      const raw = response.data as unknown as Record<string, unknown>
      const payload = (raw?.data as Record<string, unknown>) ?? raw
      // SSO exchange 必须一次返回完整身份；缺失时不得先落 token（避免半登录态）。
      if (!payload || !payload.access_token || !payload.user_info) {
        throw new Error((raw?.message as string) || 'SSO response missing access_token')
      }
      await _applyTokenPayload(payload, { sso: true })
      return {
        success: true as const,
        mfaEnrollmentRequired: userInfo.value?.mfa_enrollment_required === true
      }
    } catch (error: unknown) {
      const errorCode = (error as AxiosError<{ error_code?: string }>)?.response?.data?.error_code
      if (errorCode === 'MFA_REQUIRED') {
        return {
          success: false as const,
          mfaRequired: true as const,
          message: _extractErrorMessage(error, '')
        }
      }
      return {
        success: false as const,
        mfaRequired: false as const,
        message: _extractErrorMessage(error, 'SSO login failed')
      }
    }
  }

  const register = async (
    form: RegisterForm
  ): Promise<{ success: true; tokenIssued: boolean } | { success: false; message: string }> => {
    try {
      const response = await apiRegister(form)
      const raw = response.data as unknown as Record<string, unknown>
      // 后端返回形态双兼容：token 可能在 data 包装里，也可能平铺在根上
      const asRecord = (v: unknown): Record<string, unknown> | null =>
        v && typeof v === 'object' ? (v as Record<string, unknown>) : null
      const root = asRecord(raw)
      const wrapped = asRecord(root?.data)
      const accessToken = (wrapped?.access_token ?? root?.access_token ?? wrapped?.token ?? root?.token) as
        | string
        | undefined

      if (accessToken) {
        const expiresIn = (wrapped?.expires_in ?? root?.expires_in ?? 86400) as number
        setToken(accessToken, expiresIn)
        const refreshToken = (wrapped?.refresh_token ?? root?.refresh_token) as string | undefined
        if (refreshToken) setRefreshToken(refreshToken)
        // 注册后的会话是密码会话：清掉可能残留的 SSO 登出标记。
        localStorage.removeItem(SSO_SESSION_STORAGE_KEY)
        _applyValidatedAuth(accessToken, (wrapped?.user_info ?? root?.user_info) as UserInfo | undefined)
      }
      // tokenIssued 供调用方分流：拿到 token → 按认证后落点跳转；
      // 未拿到（后端未直接发放）→ 回登录页预填用户名并提示
      return { success: true, tokenIssued: !!accessToken }
    } catch (error: unknown) {
      return {
        success: false,
        message: _extractErrorMessage(error, '注册失败，请检查输入信息')
      }
    }
  }

  const getUserInfo = async () => {
    // 从 localStorage 直接读 token，不依赖 token.value（避免初始化时为空导致死锁）
    const storedToken = getToken()
    if (!storedToken) {
      return Promise.reject(new Error('No token found'))
    }
    const requestScope = authScopeVersion
    const requestOrganizationVersion = organizationVersion.value
    const isCurrentContext = () =>
      requestScope === authScopeVersion &&
      requestOrganizationVersion === organizationVersion.value
    const hasRequestToken = () => token.value === storedToken && getToken() === storedToken

    try {
      const response = await getUserProfile()
      const resData = response.data as unknown as Record<string, unknown>
      const info = (resData.data && typeof resData.data === 'object' && !resData.username)
        ? resData.data as UserInfo
        : resData as unknown as UserInfo
      const isRefreshRetry = (response.config as { _retry?: boolean } | undefined)?._retry === true
      const isCurrentUserRefresh = isRefreshRetry &&
        info.id != null && info.id === userInfo.value?.id
      if (!isCurrentContext() || (!hasRequestToken() && !isCurrentUserRefresh)) {
        throw _createAuthScopeChangedError()
      }
      // 401 续期重试必须使用新 token；旧请求起始 token 不得回写。
      _applyValidatedAuth(getToken() || token.value || storedToken, info)
      authServiceUnavailable.value = false
      return response.data
    } catch (error) {
      if ((error as { authScopeChanged?: boolean })?.authScopeChanged) throw error
      // 旧请求的失败（尤其 401）不能触发新身份的登出或服务状态。
      if (!isCurrentContext() || !hasRequestToken()) throw _createAuthScopeChangedError()
      // 仅 401（或拦截器已判定续期失败的标记错误）视为会话失效；
      // 5xx / 网络错误保留 token 与本地缓存的 userInfo，交由 UI 提示“服务不可用”。
      const status = (error as AxiosError)?.response?.status
      const sessionExpired =
        status === 401 || (error as { authSessionExpired?: boolean })?.authSessionExpired === true
      if (sessionExpired) {
        authServiceUnavailable.value = false
        // 不在此处导航：调用方（路由守卫/聊天页）自行决定落点；同步清本地即可
        logout({ navigate: false })
      } else {
        authServiceUnavailable.value = true
      }
      throw error
    }
  }

  /** 同步清空本地登录态（不请求服务端、不导航）：供登出与路由守卫的导航链路复用 */
  const clearAuthState = () => {
    authScopeVersion += 1
    invalidateOrganizationsRequest()
    invalidateSettingsRequest()
    resetAgentAndChat()
    resetNotifications()
    userInfo.value = null
    token.value = ''
    currentOrganizationId.value = null
    myOrganizations.value = []
    authServiceUnavailable.value = false
    removeToken()
    // 身份作用域数据必须清除；主题/语言是跨账号 UI 偏好，保留。
    clearIdentityScopedStorage()
  }

  /**
   * 登出：同步清本地 → （默认）跳登录页 → 服务端吊销令牌。
   * 服务端失败不阻断本地登出（console.warn 告警，吊销幂等可稍后重试）。
   * `navigate: false`：路由守卫等自行调用 next() 的导航链路使用，
   * 避免本方法内的异步跳转覆盖其 redirect 语义。
   */
  const logout = async (options?: { navigate?: boolean }) => {
    const accessToken = getToken()
    const refreshToken = getRefreshToken()
    // SSO 会话标记与组织 id 必须在 clearAuthState 之前读取。
    const isSsoSession = localStorage.getItem(SSO_SESSION_STORAGE_KEY) === '1'
    const ssoOrganizationId = userInfo.value?.organization_id ?? currentOrganizationId.value ?? null
    // 先同步收口本地登录态：导航链路（如守卫）在 await 之前即可观察到已登出
    clearAuthState()
    // 安全加固：清除 axios 默认 Authorization 头，防止登出后旧 token 残留
    // （动态导入避免与 request.ts 的静态循环依赖）
    try {
      const { clearDefaultAuth } = await import('@/utils/request')
      clearDefaultAuth()
    } catch { /* request 模块未就绪时忽略 */ }
    // 跳转登录页；已在登录页时跳过（调用方自行跳转时传 navigate: false）
    // 动态导入避免与 router/index.ts（其静态依赖本 store）形成初始化循环。
    if (options?.navigate !== false) {
      try {
        const { default: router } = await import('@/router')
        if (router.currentRoute.value.name !== 'Login') {
          await router.push({ name: 'Login' })
        }
      } catch { /* router 未就绪时忽略 */ }
    }
    // 服务端吊销：本地已清空，显式携带此前捕获的 access token。
    // SSO 会话优先走 /auth/sso/logout：该端点先完成同样的本地吊销，再返回
    // IdP end_session URL；失败/未配置时回退到既有 /auth/logout。
    if (accessToken && isSsoSession) {
      try {
        const { logoutSso } = await import('@/api/sso')
        const response = await logoutSso(refreshToken, accessToken, ssoOrganizationId)
        const idpLogoutUrl = response?.data?.logout_url
        if (idpLogoutUrl) {
          try {
            window.location.assign(idpLogoutUrl)
            return
          } catch (error) {
            console.warn('[logout] IdP redirect unavailable; local logout complete', error)
          }
        }
        return
      } catch (error) {
        console.warn('[logout] SSO RP-initiated logout failed; falling back', error)
      }
    }
    if (accessToken) {
      try {
        await apiLogout(refreshToken, accessToken)
      } catch (error) {
        console.warn('[logout] server-side revoke failed; local credentials cleared', error)
      }
    }
  }
  
  // --- 找到 stores/user.ts 中的 updateUserInfo 函数，替换为 ---
  const updateUserInfo = (info: Partial<UserInfo>) => {
    if (userInfo.value) {
      // ⚡ 核心修复：使用解构赋值确保引用变化，从而触发 watch
      userInfo.value = { ...userInfo.value, ...info }
    }
  }

  // 批次七十八：完成组织强制 MFA 绑定后解除本地受限标记（后端同时按 DB
  // 实时状态放行，下一次请求不再需要该标记）。
  const clearMfaEnrollmentRequired = () => {
    if (userInfo.value?.mfa_enrollment_required) {
      updateUserInfo({ mfa_enrollment_required: false })
    }
  }

  // --- User Settings Actions ---

  // 单飞：布局挂载与其它调用方并发时只发一次 GET /user/settings；
  // 不缓存结果（settle 后置空），后续显式调用仍会重新拉取。
  // 返回是否成功应用（false = 失败或身份已变被丢弃），调用方据此决定
  // 是否把 settings 快照应用到 UI（失败时沿用本地/登录 payload 的值）。
  const fetchSettings = (): Promise<boolean> => {
    if (settingsRequest) return settingsRequest
    const seq = settingsRequestSeq
    const request = (async (): Promise<boolean> => {
      try {
        const response = await getUserSettings()
        // 身份已切换/登出：旧账号的响应不得写进新会话。
        if (seq !== settingsRequestSeq) return false
        const resData = response.data as unknown as Record<string, unknown>
        const data = (resData.data && typeof resData.data === 'object')
          ? resData.data as UserSettings
          : resData as unknown as UserSettings
        if (data.language) {
          settings.value.language = data.language
          localStorage.setItem('language', data.language)
        }
        if (data.theme) {
          settings.value.theme = data.theme
          localStorage.setItem('theme', data.theme)
        }
        if (data.preferences) {
          settings.value.preferences = data.preferences
        }
        return true
      } catch {
        // Non-critical — use local settings
        return false
      }
    })()
    settingsRequest = request
    void request.finally(() => {
      if (settingsRequest === request) settingsRequest = null
    })
    return request
  }

  const updateSettings = async (data: {
    language?: string
    theme?: string
    preferences?: Record<string, unknown>
    email_notify_approval?: boolean
    email_notify_budget?: boolean
  }) => {
    try {
      const response = await updateUserSettings(data)
      const resData = response.data as unknown as Record<string, unknown>
      const result = (resData.data && typeof resData.data === 'object')
        ? resData.data as UserSettings
        : resData as unknown as UserSettings
      if (result.language) {
        settings.value.language = result.language
        localStorage.setItem('language', result.language)
      }
      if (result.theme) {
        settings.value.theme = result.theme
        localStorage.setItem('theme', result.theme)
      }
      if (result.email_notify_approval !== undefined) {
        settings.value.email_notify_approval = result.email_notify_approval
      }
      if (result.email_notify_budget !== undefined) {
        settings.value.email_notify_budget = result.email_notify_budget
      }
      return { success: true as const }
    } catch {
      return { success: false as const }
    }
  }
  
  return {
    // 状态
    userInfo,
    token,
    currentOrganizationId,
    organizationVersion,
    myOrganizations,
    settings,
    authServiceUnavailable,

    // 计算属性
    isLoggedIn,
    isAdmin,
    isSuperuser,
    permissions,
    can,
    isOrgAdmin,
    currentOrgId,

    // 方法
    login,
    completeSsoLogin,
    register,
    getUserInfo,
    logout,
    updateUserInfo,
    clearMfaEnrollmentRequired,
    setCurrentOrganization,
    switchOrganization,
    fetchMyOrganizations,
    fetchSettings,
    updateSettings,
  }
})
