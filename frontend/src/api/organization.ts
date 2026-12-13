import request from '@/utils/request'
import type { AxiosResponse } from 'axios'
import type { ApiResponse } from '@/types/common'
import type { OrganizationMember, OrganizationDocument } from '@/types/api'

export interface Organization {
  id: number
  name: string
  color: string
  description?: string
  parent_id?: number
  level: number
  sort_order: number
  created_at: string
  updated_at: string
  children?: Organization[]
}

export interface OrganizationListResponse {
  data: Organization[]
  total: number
  page: number
  page_size: number
}

export const getOrganizations = async (params?: {
  page?: number
  page_size?: number
  search?: string
}): Promise<AxiosResponse<ApiResponse<OrganizationListResponse>>> => {
  return request.get('/organizations/', {
    params,
    headers: {
      'X-Silent-Error': '1'
    }
  })
}

export const getOrganization = async (id: number): Promise<AxiosResponse<{ data: Organization }>> => {
  return request.get(`/organizations/${id}`)
}

export const createOrganization = async (data: {
  name: string
  color: string
  description?: string
  parent_id?: number
}): Promise<AxiosResponse<{ data: Organization }>> => {
  // 🛑 关键修复：添加末尾斜杠 /
  return request.post('/organizations/', data)
}

export const updateOrganization = async (id: number, data: {
  name?: string
  color?: string
  description?: string
  parent_id?: number
  sort_order?: number
}): Promise<AxiosResponse<{ data: Organization }>> => {
  return request.put(`/organizations/${id}`, data)
}

export const deleteOrganization = async (id: number): Promise<void> => {
  return request.delete(`/organizations/${id}`)
}

export const batchDeleteOrganizations = async (ids: number[]): Promise<void> => {
  return request.delete('/organizations/batch', { data: { ids } })
}

export const getOrganizationTree = async (): Promise<AxiosResponse<{ data: Organization[] }>> => {
  return request.get('/organizations/tree', {
    headers: {
      'X-Silent-Error': '1'
    }
  })
}

export const getOrganizationMembers = async (id: number): Promise<AxiosResponse<{ data: OrganizationMember[] }>> => {
  return request.get(`/organizations/${id}/members`)
}

// ---- T8 成员管理（后端端点已就绪，openapi 实测；此前前端无 UI）----
export const addOrganizationMember = async (orgId: number, userId: number): Promise<AxiosResponse<{ success: boolean }>> => {
  return request.post(`/organizations/${orgId}/members/${userId}`)
}

/** role 为后端 **query** 参数（FastAPI 单标量默认 in=query；放 body 会 422） */
export const updateOrganizationMemberRole = async (
  orgId: number,
  userId: number,
  role: 'user' | 'admin'
): Promise<AxiosResponse<{ success: boolean }>> => {
  return request.patch(`/organizations/${orgId}/members/${userId}/role`, null, { params: { role } })
}

export const removeOrganizationMember = async (orgId: number, userId: number): Promise<AxiosResponse<{ success: boolean }>> => {
  return request.delete(`/organizations/${orgId}/members/${userId}`)
}

export const getOrganizationDocuments = async (id: number): Promise<AxiosResponse<{ data: OrganizationDocument[] }>> => {
  return request.get(`/organizations/${id}/documents`)
}

// ---- B4：组织设置（D5）----

export type OrganizationSettingSource = 'organization' | 'default'

export interface EffectiveOrganizationSetting {
  value: unknown
  source: OrganizationSettingSource
  requires_restart: boolean
}

export interface OrganizationSettingsWorkspaceUsage {
  bytes: number
  files: number
  max_bytes: number | null
  max_files: number | null
}

export interface OrganizationSettingsUsage {
  month_tokens: number
  monthly_token_quota: number | null
  // 批次六十一：成本口径与阈值状态（只读）。
  month_cost_usd?: number
  monthly_cost_quota_usd?: number | null
  token_usage_percent?: number | null
  cost_usage_percent?: number | null
  budget_warning_thresholds?: number[]
  budget_alert_enabled?: boolean
  workspace?: OrganizationSettingsWorkspaceUsage
}

export interface OrganizationSettingsResponse {
  organization_id: number
  settings: Record<string, EffectiveOrganizationSetting>
  usage: OrganizationSettingsUsage
}

export interface OrganizationSettingsUpdatePayload {
  default_provider?: string | null
  default_model?: string | null
  retrieval_top_k?: number | null
  allow_privacy_mode?: boolean | null
  monthly_token_quota?: number | null
  // 批次六十一：成本配额 / 告警配置。
  monthly_cost_quota_usd?: number | null
  budget_warning_thresholds?: number[] | null
  budget_alert_enabled?: boolean | null
  budget_alert_recipients?: number[] | null
  tool_whitelist?: string[] | null
  skill_scripts_enabled?: boolean | null
  // 批次七十八：组织 MFA 强制与审批/预算邮件开关。
  require_mfa?: boolean | null
  email_notify_approval?: boolean | null
  email_notify_budget?: boolean | null
}

export interface OrganizationBudgetAlertItem {
  id: number
  period: string
  threshold: number
  kind: 'token' | 'cost' | string
  status: string
  used_value?: number | null
  quota_value?: number | null
  created_at?: string | null
}

export interface OrganizationSettingsAuditItem {
  id: number
  user_id: number
  username?: string | null
  action: string
  target_type?: string | null
  target_id?: string | null
  detail?: string | null
  created_at?: string | null
}

export const getOrganizationSettings = async (
  id: number,
  options?: { silent?: boolean },
): Promise<AxiosResponse<OrganizationSettingsResponse>> => {
  return request.get(
    `/organizations/${id}/settings`,
    options?.silent ? { headers: { 'X-Silent-Error': '1' } } : undefined,
  )
}

export const updateOrganizationSettings = async (
  id: number,
  data: OrganizationSettingsUpdatePayload,
): Promise<AxiosResponse<OrganizationSettingsResponse>> => {
  return request.put(`/organizations/${id}/settings`, data, {
    headers: {
      'X-Silent-Error': '1',
    },
  })
}

export const getOrganizationSettingsAudit = async (
  id: number,
): Promise<AxiosResponse<{ items: OrganizationSettingsAuditItem[] }>> => {
  return request.get(`/organizations/${id}/settings/audit`, {
    headers: {
      'X-Silent-Error': '1',
    },
  })
}

/** 批次六十一：预算告警历史（管理员；只含聚合值）。 */
export const getOrganizationBudgetAlerts = async (
  id: number,
  params?: { period?: string; limit?: number },
): Promise<AxiosResponse<{ items: OrganizationBudgetAlertItem[] }>> => {
  return request.get(`/organizations/${id}/settings/budget-alerts`, {
    params,
    headers: {
      'X-Silent-Error': '1',
    },
  })
}

// ── 批次六十八：组织邀请 ──────────────────────────────────────────────

export interface OrgInvitation {
  id: number
  email: string
  role: 'member' | 'admin'
  status: 'pending' | 'accepted' | 'revoked' | 'expired'
  expires_at: string | null
  accepted_at: string | null
  revoked_at: string | null
  created_at: string | null
  email_queued?: boolean
}

export const getOrganizationInvitations = async (
  orgId: number
): Promise<AxiosResponse<ApiResponse<{ items: OrgInvitation[] }>>> => {
  return request.get(`/organizations/${orgId}/invitations`, {
    headers: { 'X-Silent-Error': '1' },
  })
}

export const createOrganizationInvitation = async (
  orgId: number,
  data: { email: string; role: 'member' | 'admin' }
): Promise<AxiosResponse<ApiResponse<OrgInvitation>>> => {
  return request.post(`/organizations/${orgId}/invitations`, data)
}

export const revokeOrganizationInvitation = async (
  orgId: number,
  invitationId: number
): Promise<AxiosResponse<ApiResponse<OrgInvitation>>> => {
  return request.delete(`/organizations/${orgId}/invitations/${invitationId}`)
}

// ── 批次六十八：组织 SMTP / 邮件 outbox ──────────────────────────────

export interface SmtpSettings {
  organization_id: number
  configured: boolean
  source: string | null
  host: string
  port: number
  username: string
  from_email: string
  from_name: string
  use_tls: boolean
  password: string
}

export interface SmtpSettingsUpdate {
  host: string
  port: number
  username?: string | null
  password?: string | null
  from_email: string
  from_name?: string | null
  use_tls: boolean
}

export interface OutboxItem {
  id: number
  recipient: string
  template: string | null
  locale: string | null
  status: 'pending' | 'sent' | 'failed'
  attempts: number
  next_retry_at: string | null
  last_error: string | null
  created_at: string | null
  sent_at: string | null
}

export const getOrganizationSmtp = async (
  orgId: number
): Promise<AxiosResponse<ApiResponse<SmtpSettings>>> => {
  return request.get(`/organizations/${orgId}/smtp`, {
    headers: { 'X-Silent-Error': '1' },
  })
}

export const updateOrganizationSmtp = async (
  orgId: number,
  data: SmtpSettingsUpdate
): Promise<AxiosResponse<ApiResponse<SmtpSettings>>> => {
  return request.put(`/organizations/${orgId}/smtp`, data)
}

export const testOrganizationSmtp = async (
  orgId: number,
  recipient?: string
): Promise<AxiosResponse<ApiResponse>> => {
  return request.post(`/organizations/${orgId}/smtp/test`, recipient ? { recipient } : {})
}

export const getNotificationOutbox = async (
  orgId: number,
  params?: { status?: string; limit?: number }
): Promise<AxiosResponse<ApiResponse<{ items: OutboxItem[] }>>> => {
  return request.get(`/organizations/${orgId}/notification-outbox`, {
    params,
    headers: { 'X-Silent-Error': '1' },
  })
}

export const retryNotificationOutbox = async (
  orgId: number,
  limit = 20
): Promise<AxiosResponse<ApiResponse<{ attempted: number }>>> => {
  return request.post(`/organizations/${orgId}/notification-outbox/retry`, null, {
    params: { limit },
  })
}
