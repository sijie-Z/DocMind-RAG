import request from '@/utils/request'
import type { AxiosResponse } from 'axios'

/** IdP group 到组织角色的映射值；后端只接受这两个值。 */
export type SsoMappedRole = 'org_admin' | 'user'

/** 组织 SSO 配置（secret 写-only：响应只有 client_secret_set 布尔）。 */
export interface OrganizationSsoConfig {
  organization_id: number
  available: boolean
  configured: boolean
  issuer: string
  client_id: string
  client_secret_set: boolean
  enabled: boolean
  domains: string[]
  /** ID token 中承载 group/role 的 claim 名（默认 groups）。 */
  role_claim: string
  /** IdP group -> org_admin/user；空对象 = 不启用映射。 */
  group_role_mapping: Record<string, SsoMappedRole>
  /** 本地登出后是否跳转 IdP end_session。 */
  logout_enabled: boolean
  updated_at: string | null
}

export interface OrganizationSsoUpdate {
  issuer: string
  client_id: string
  client_secret?: string
  enabled: boolean
  /** Omit to keep domains unchanged; send the full list to replace. */
  domains?: string[]
  role_claim?: string
  group_role_mapping?: Record<string, SsoMappedRole>
  logout_enabled?: boolean
}

export interface SsoLogoutResult {
  message: string
  logout_url: string | null
}

const SILENT = { headers: { 'X-Silent-Error': '1' } }

export function getOrganizationSso(
  organizationId: number
): Promise<AxiosResponse<OrganizationSsoConfig>> {
  return request.get(`/organizations/${organizationId}/sso`, SILENT)
}

export function updateOrganizationSso(
  organizationId: number,
  data: OrganizationSsoUpdate
): Promise<AxiosResponse<OrganizationSsoConfig>> {
  return request.put(`/organizations/${organizationId}/sso`, data, SILENT)
}

export function deleteOrganizationSso(
  organizationId: number
): Promise<AxiosResponse<{ success: boolean; message: string }>> {
  return request.delete(`/organizations/${organizationId}/sso`, SILENT)
}

/**
 * RP-initiated logout：服务端先撤销本地 token，再尽力返回 IdP end_session URL。
 *
 * 与 `/auth/logout` 一样显式携带 access token（调用方通常已清空本地凭证），
 * 且 401 不得进入刷新/自动登出链。`logout_url=null` 表示只完成了本地登出。
 */
export function logoutSso(
  refreshToken?: string | null,
  accessToken?: string,
  organizationId?: number | null
): Promise<AxiosResponse<SsoLogoutResult>> {
  const headers: Record<string, string> = { 'X-Silent-Error': '1' }
  if (accessToken) {
    headers.Authorization = `Bearer ${accessToken}`
  }
  const config = {
    headers,
    _skipAuthRefresh: true,
  }
  return request.post<SsoLogoutResult>(
    '/auth/sso/logout',
    {
      refresh_token: refreshToken || null,
      organization_id: organizationId ?? null,
    },
    config
  )
}
