/**
 * MCP 服务器生命周期 API（/api/v1/mcp/servers）。
 *
 * 批次五十五：从只读状态升级为管理面。headers/env 是 write-only：请求可带
 * 明文，响应只返回字段名 + 固定掩码（`headers_masked` / `env_masked`）。
 * 组织管理员只能管理本组织 server 与全局 server 的本组织 enablement；普通
 * 成员只读可用工具面（后端按权限裁剪响应）。
 */
import request from '@/utils/request'
import type { AxiosResponse } from 'axios'
import type { ApiResponse } from '@/types/common'

/** 连接状态（对齐后端 MCPServerConnection._state 值域 + manager 派生值）。 */
export type McpServerState =
  | 'init'
  | 'connecting'
  | 'connected'
  | 'dead'
  | 'closed'
  | 'disabled'
  | 'not_connected'

export type McpTransport = 'stdio' | 'http' | 'sse'

export interface McpToolInfo {
  name: string
  description: string
  input_schema: Record<string, unknown>
  read_only: boolean
}

export interface McpServerItem {
  id: number
  name: string
  organization_id: number | null
  scope: 'global' | 'org'
  transport: McpTransport | string
  description: string
  enabled: boolean
  platform_enabled?: boolean
  org_enabled?: boolean | null
  org_tool_allowlist?: string[] | null
  state: McpServerState
  tools: number
  tool_names: string[]
  can_manage: boolean
  last_error: string | null
  // 管理字段（普通成员不返回）
  url?: string | null
  command?: string | null
  args?: string[] | null
  cwd?: string | null
  timeout?: number
  rate_limit?: number
  verify_tls?: boolean
  allow_private_network?: boolean
  created_by?: number | null
  created_at?: string | null
  updated_at?: string | null
  headers_masked?: Record<string, string>
  env_masked?: Record<string, string>
  secret_state?: string
}

export interface McpServersData {
  started: boolean
  servers: McpServerItem[]
  registered_tools: number
  scope: 'platform' | 'org'
  organization_id: number | null
  can_create?: boolean
}

export interface McpServerPayload {
  name?: string
  transport?: McpTransport | string
  url?: string | null
  command?: string | null
  args?: string[] | null
  cwd?: string | null
  headers?: Record<string, string>
  env?: Record<string, string>
  description?: string
  enabled?: boolean
  timeout?: number
  rate_limit?: number
  verify_tls?: boolean
  allow_private_network?: boolean
  organization_id?: number | null
  tool_allowlist?: string[] | null
}

export interface McpTestResult {
  ok: boolean
  tools: McpToolInfo[]
  tool_count: number
  latency_ms: number
  error_code: string | null
  error: string | null
}

export interface McpSyncResult {
  key?: string
  state?: string
  tools?: number
  ok?: boolean
  error_code?: string | null
  last_error?: string | null
}

export interface McpEnablementPayload {
  organization_id?: number | null
  enabled: boolean
  tool_allowlist: string[] | null
}

export interface McpAuditItem {
  id: number
  organization_id: number | null
  server_id: number | null
  server_name: string | null
  tool_name: string
  status: string
  latency_ms: number
  error_code: string | null
  created_at: string
}

export interface McpAuditPage {
  total: number
  items: McpAuditItem[]
}

export const getMcpServers = (): Promise<AxiosResponse<ApiResponse<McpServersData>>> =>
  request.get('/mcp/servers')

export const createMcpServer = (payload: McpServerPayload): Promise<AxiosResponse<ApiResponse<McpServerItem>>> =>
  request.post('/mcp/servers', payload)

export const updateMcpServer = (
  id: number,
  payload: McpServerPayload,
): Promise<AxiosResponse<ApiResponse<McpServerItem>>> => request.patch(`/mcp/servers/${id}`, payload)

export const deleteMcpServer = (id: number): Promise<AxiosResponse<ApiResponse<unknown>>> =>
  request.delete(`/mcp/servers/${id}`)

export const testMcpServer = (id: number): Promise<AxiosResponse<ApiResponse<McpTestResult>>> =>
  request.post(`/mcp/servers/${id}/test`)

export const reloadMcpServer = (id: number): Promise<AxiosResponse<ApiResponse<McpSyncResult>>> =>
  request.post(`/mcp/servers/${id}/reload`)

export const updateMcpEnablement = (
  id: number,
  payload: McpEnablementPayload,
): Promise<AxiosResponse<ApiResponse<{ server_id: number; organization_id: number }>>> =>
  request.put(`/mcp/servers/${id}/enablement`, payload)

export const getMcpAudit = (
  id: number,
  params: { limit?: number; offset?: number; organization_id?: number } = {},
): Promise<AxiosResponse<ApiResponse<McpAuditPage>>> =>
  request.get(`/mcp/servers/${id}/audit`, { params })
