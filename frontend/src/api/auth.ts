import request from '@/utils/request'
import type { LoginForm, RegisterForm, UserInfo } from '@/types/user'
import type { ApiResponse } from '@/types/common'

// 用户登录（默认使用 Form 格式，符合 OAuth2 标准）
export function login(data: LoginForm) {
  const formData = new URLSearchParams()
  formData.append('username', data.username)
  formData.append('password', data.password)

  return request.post<ApiResponse<{
    access_token: string
    token_type: string
    expires_in: number
    refresh_token: string
    user_info: UserInfo
  }>>('/auth/login', formData, {
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' }
  })
}

/**
 * 使用 JSON 体的登录（与后端 /auth/login/json 对应）。
 * 若 Form 登录一直 500，可在 stores/user.ts 中临时改为 loginWithJson 测试：
 * 若 JSON 也 500，说明是数据库/后端逻辑问题；若 JSON 成功，则可能是 Form 解析问题。
 */
export function loginWithJson(data: LoginForm) {
  return request.post<ApiResponse<{
    access_token: string
    token_type: string
    expires_in: number
    refresh_token: string
    user_info: UserInfo
  }>>('/auth/login/json', data)
}

// 用户注册 (注册通常是普通的 JSON，一般不需要改，除非你后端注册也写成了表单)
export function register(data: RegisterForm) {
  return request.post<ApiResponse>(
    '/auth/register',
    data
  )
}

/**
 * 用户登出：请求服务端吊销当前 access token（可选附带 refresh token，
 * 防止登出后仍可用 refresh 续期）。
 *
 * `accessToken`：调用方通常在发请求前已同步清空本地凭证，请求拦截器不再自动
 * 注入 Authorization，这里显式携带以完成吊销。
 *
 * `_skipAuthRefresh`：本请求收到 401 时不得再进入刷新/自动登出链，
 * 否则「登出 → 401 → 刷新失败 → 自动登出 → 登出」会互相递归。
 * `X-Silent-Error`：失败提示由调用方（user store）统一处理，
 * 避免拦截器再弹一条全局错误 toast。
 */
export function logout(refreshToken?: string, accessToken?: string) {
  const headers: Record<string, string> = { 'X-Silent-Error': '1' }
  if (accessToken) {
    headers.Authorization = `Bearer ${accessToken}`
  }
  const config = {
    headers,
    _skipAuthRefresh: true,
  }
  return request.post<ApiResponse>(
    '/auth/logout',
    refreshToken ? { refresh_token: refreshToken } : null,
    config
  )
}

// 获取用户信息
export function getUserProfile() {
  // 使用 /users/me 接口，因为它包含更完整的用户信息处理（如 bio/preferences 解析）
  return request.get<ApiResponse<UserInfo>>(
    '/users/me'
  )
}

/**
 * 企业 SSO：用回调页拿到的一次性 code 换 TokenResponse。
 *
 * token 绝不进 URL；code 只能消费一次。`X-Silent-Error` +
 * `_skipAuthRefresh`：错误由回调页统一呈现，且此时尚未登录，
 * 401 不得触发「刷新→自动登出」链。
 *
 * 批次七十五 H-01：启用 MFA 的账号第一次不带验证码调用会得到
 * MFA_REQUIRED（code 不会被消费），客户端带 totp_code/recovery_code
 * 重试同一 code 完成第二因子。
 */
export function exchangeSsoCode(
  code: string,
  mfa?: { totp_code?: string; recovery_code?: string }
) {
  const config = {
    headers: { 'X-Silent-Error': '1' },
    _skipAuthRefresh: true,
    // 一次性 code 与回调浏览器 cookie 绑定；同源请求需带上 cookie。
    withCredentials: true,
  }
  return request.post<ApiResponse<{
    access_token: string
    token_type: string
    expires_in: number
    refresh_token: string
    user_info: UserInfo
  }>>('/auth/sso/exchange', { code, ...(mfa ?? {}) }, config)
}

// ── 批次六十八：两步验证（TOTP） ──────────────────────────────────────

export interface MfaStatus {
  enabled: boolean
  enrolled: boolean
  recovery_codes_remaining: number
  enabled_at: string | null
}

export interface MfaEnrollResult {
  secret: string
  otpauth_uri: string
}

export function getMfaStatus() {
  return request.get<ApiResponse<MfaStatus>>('/auth/mfa/status')
}

export function enrollMfa() {
  return request.post<ApiResponse<MfaEnrollResult>>('/auth/mfa/enroll')
}

export function verifyMfa(code: string) {
  return request.post<ApiResponse<{ recovery_codes: string[] }>>('/auth/mfa/verify', { code })
}

export function disableMfa(password: string, code: string) {
  return request.post<ApiResponse>('/auth/mfa/disable', { password, code })
}

export function regenerateRecoveryCodes(password: string, code: string) {
  return request.post<ApiResponse<{ recovery_codes: string[] }>>(
    '/auth/mfa/recovery-codes/regenerate',
    { password, code }
  )
}

// ── 批次六十八：自助密码重置 ──────────────────────────────────────────

export function forgotPassword(email: string) {
  const config = {
    headers: { 'X-Silent-Error': '1' },
    _skipAuthRefresh: true,
  }
  return request.post<ApiResponse>('/auth/forgot-password', { email }, config)
}

export function resetPassword(token: string, newPassword: string) {
  const config = {
    headers: { 'X-Silent-Error': '1' },
    _skipAuthRefresh: true,
  }
  return request.post<ApiResponse>('/auth/reset-password', {
    token,
    new_password: newPassword,
  }, config)
}

// ── 批次六十八：接受组织邀请 ──────────────────────────────────────────

export function acceptInvitation(token: string) {
  return request.post<ApiResponse<{
    organization_id: number
    organization_name: string | null
    role: string
  }>>('/auth/invitations/accept', { token })
}
