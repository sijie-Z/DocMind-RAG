import request from '@/utils/request'
import type { AxiosResponse } from 'axios'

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
  updated_at: string | null
}

export interface OrganizationSsoUpdate {
  issuer: string
  client_id: string
  client_secret?: string
  enabled: boolean
  /** Omit to keep domains unchanged; send the full list to replace. */
  domains?: string[]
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
