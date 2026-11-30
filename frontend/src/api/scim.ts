import request from '@/utils/request'
import type { AxiosResponse } from 'axios'

/** 组织 SCIM 令牌（列表/创建响应，永不包含明文或哈希）。 */
export interface ScimToken {
  id: number
  name: string
  token_prefix: string
  created_at: string
  last_used_at: string | null
  revoked_at: string | null
  created_by: number
}

/** 创建响应：`token` 明文只返回这一次。 */
export interface ScimTokenCreated extends ScimToken {
  token: string
}

export interface ScimTokenList {
  items: ScimToken[]
}

const SILENT = { headers: { 'X-Silent-Error': '1' } }

export function listScimTokens(
  organizationId: number
): Promise<AxiosResponse<ScimTokenList>> {
  return request.get(`/organizations/${organizationId}/scim/tokens`, SILENT)
}

export function createScimToken(
  organizationId: number,
  name: string
): Promise<AxiosResponse<ScimTokenCreated>> {
  return request.post(`/organizations/${organizationId}/scim/tokens`, { name }, SILENT)
}

export function revokeScimToken(
  organizationId: number,
  tokenId: number
): Promise<AxiosResponse<{ success: boolean; message: string }>> {
  return request.delete(`/organizations/${organizationId}/scim/tokens/${tokenId}`, SILENT)
}
