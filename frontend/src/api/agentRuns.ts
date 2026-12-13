/**
 * 组织级 Agent Run Trace 与成本控制台 API（批次五十）。
 *
 * 后端契约：GET /organizations/{org_id}/agent-runs[/{task_id}/trace][/export]
 * - 仅组织管理员 + VIEW_ORGANIZATION；跨组织统一 404；
 * - 只返回 run 元数据、token/成本聚合与脱敏时间线，不返回 query/回答正文；
 * - CSV 导出有界（≤10000 行），表头固定。
 */
import request from '@/utils/request'
import type { AxiosResponse } from 'axios'
import type { ApiResponse } from '@/types/common'

export interface AgentRunItem {
  id: string
  status: string
  total_tokens: number | null
  cost_usd: number | null
  primary_model: string | null
  completed_steps: number
  total_steps: number | null
  progress: number
  created_at: string | null
  finished_at: string | null
  duration_ms: number | null
  last_error_type: string | null
  session_id: string | null
}

export interface AgentRunListData {
  runs: AgentRunItem[]
  total: number
  page: number
  page_size: number
  has_more: boolean
}

export interface AgentRunFilterParams {
  created_after?: string
  created_before?: string
  status?: string
  primary_model?: string
  error_type?: string
  task_id?: string
  session_id?: string
}

export interface AgentRunsQuery extends AgentRunFilterParams {
  page?: number
  page_size?: number
}

export interface AgentRunUsageByModel {
  model: string
  input_tokens: number
  output_tokens: number
  total_tokens: number
  cost_usd: number
  requests: number
  first_at: string | null
  last_at: string | null
}

export interface AgentRunUsage {
  total_tokens: number | null
  cost_usd: number | null
  primary_model: string | null
  by_model: AgentRunUsageByModel[]
}

export interface AgentRunStep {
  step_id: string | null
  description: string | null
  tool_used: string | null
  status: string | null
  duration_ms: number | null
  tokens_used: number | null
  started_at: number | null
  finished_at: number | null
  error: string | null
}

export interface AgentRunTimeline {
  task_id: string | null
  steps: AgentRunStep[]
  steps_completed: number
  duration_ms: number | null
  total_tokens: number | null
}

export interface AgentRunLlmCall {
  ts: string | null
  model: string
  input_tokens: number
  output_tokens: number
  total_tokens: number
  cost_usd: number
  latency_ms: number | null
  request_id: string | null
  tool_calls: number
  prompt_hash: string | null
  error: string | null
  span_id?: string | null
  parent_span_id?: string | null
  span_type?: string | null
}

export interface AgentRunSpan {
  span_id: string | null
  parent_span_id: string | null
  span_type: string | null
  ts: string | null
  model: string | null
  tokens_in: number | null
  tokens_out: number | null
  latency_ms: number | null
  tool_calls: number | null
  request_id: string | null
  prompt_hash: string | null
  error: string | null
  children: AgentRunSpan[]
}

export interface AgentRunErrorSummary {
  error_type: string | null
  message: string | null
}

/** 批次七十四：子代理执行行（trace 不返回 task 原文/结果摘要）。 */
export interface AgentSubagentItem {
  id: number
  parent_run_id: string
  child_task_id: string
  child_run_id: string
  role: string | null
  status: string
  context_mode: string
  depth: number
  depends_on: string[]
  model: string | null
  tokens_in: number | null
  tokens_out: number | null
  total_tokens: number | null
  cost_usd: number | null
  latency_ms: number | null
  error_type: string | null
  error_message: string | null
  started_at: string | null
  finished_at: string | null
  created_at: string | null
  children?: AgentSubagentItem[]
}

export interface AgentSubagentUsageBucket {
  role?: string
  model?: string
  runs: number
  tokens: number
  cost_usd: number
}

export interface AgentSubagentUsage {
  total_tokens: number
  cost_usd: number
  runs: number
  statuses: Record<string, number>
  by_role: AgentSubagentUsageBucket[]
  by_model: AgentSubagentUsageBucket[]
}

export type AgentTeamContextMode = 'isolated' | 'summary' | 'shared'

export interface AgentTeamRole {
  name: string
  instructions: string
  allowed_tools: string[]
  model: string | null
  context_mode: AgentTeamContextMode
}

export interface AgentTeamTemplate {
  id: number
  organization_id: number
  name: string
  description: string | null
  roles: AgentTeamRole[]
  created_by: number | null
  created_at: string | null
  updated_at: string | null
}

export interface AgentRunTraceData {
  run: AgentRunItem
  timeline: AgentRunTimeline | null
  has_replay: boolean
  usage: AgentRunUsage
  llm_calls: AgentRunLlmCall[]
  llm_calls_source: 'llm_call_log' | 'none'
  llm_calls_truncated: boolean
  spans: AgentRunSpan[] | null
  error_summary: AgentRunErrorSummary | null
  subagents?: AgentSubagentItem[]
  subagent_flat?: AgentSubagentItem[]
  subagent_usage?: AgentSubagentUsage | null
}

const silentError = { 'X-Silent-Error': '1' } as const

export const listAgentRuns = async (
  orgId: number,
  params: AgentRunsQuery
): Promise<AxiosResponse<ApiResponse<AgentRunListData>>> => {
  return request.get(`/organizations/${orgId}/agent-runs`, {
    params,
    headers: silentError
  })
}

export const getAgentRunTrace = async (
  orgId: number,
  taskId: string
): Promise<AxiosResponse<ApiResponse<AgentRunTraceData>>> => {
  return request.get(`/organizations/${orgId}/agent-runs/${encodeURIComponent(taskId)}/trace`, {
    headers: silentError
  })
}

/** 批次七十四：父 run 的子代理树（角色/状态/上下文模式/成本）。 */
export const listAgentSubagents = async (
  orgId: number,
  taskId: string
): Promise<AxiosResponse<ApiResponse<{
  subagents: AgentSubagentItem[]
  flat: AgentSubagentItem[]
  usage: AgentSubagentUsage
}>>> => {
  return request.get(
    `/organizations/${orgId}/agent-runs/${encodeURIComponent(taskId)}/subagents`,
    { headers: silentError }
  )
}

export const listAgentTeamTemplates = async (
  orgId: number
): Promise<AxiosResponse<ApiResponse<{ templates: AgentTeamTemplate[] }>>> => {
  return request.get(`/organizations/${orgId}/agent-team-templates`, {
    headers: silentError
  })
}

export interface AgentTeamTemplatePayload {
  name: string
  description?: string | null
  roles: AgentTeamRole[]
}

export const createAgentTeamTemplate = async (
  orgId: number,
  payload: AgentTeamTemplatePayload
): Promise<AxiosResponse<ApiResponse<{ template: AgentTeamTemplate }>>> => {
  return request.post(`/organizations/${orgId}/agent-team-templates`, payload, {
    headers: silentError
  })
}

export const updateAgentTeamTemplate = async (
  orgId: number,
  templateId: number,
  payload: Partial<AgentTeamTemplatePayload>
): Promise<AxiosResponse<ApiResponse<{ template: AgentTeamTemplate }>>> => {
  return request.put(
    `/organizations/${orgId}/agent-team-templates/${templateId}`,
    payload,
    { headers: silentError }
  )
}

export const deleteAgentTeamTemplate = async (
  orgId: number,
  templateId: number
): Promise<AxiosResponse<ApiResponse<{ deleted: boolean }>>> => {
  return request.delete(
    `/organizations/${orgId}/agent-team-templates/${templateId}`,
    { headers: silentError }
  )
}

export const exportAgentRunsCsv = async (
  orgId: number,
  params: AgentRunFilterParams
): Promise<AxiosResponse<Blob>> => {
  return request.get(`/organizations/${orgId}/agent-runs/export`, {
    params,
    responseType: 'blob',
    timeout: 60000,
    headers: silentError
  })
}

export const exportAgentTraceCsv = async (
  orgId: number,
  taskId: string
): Promise<AxiosResponse<Blob>> => {
  return request.get(
    `/organizations/${orgId}/agent-runs/${encodeURIComponent(taskId)}/trace/export`,
    { responseType: 'blob', timeout: 60000, headers: silentError }
  )
}

/** 从 Content-Disposition 解析文件名（缺失/畸形时回退固定名；剥路径分隔符）。 */
export function filenameFromDisposition(header: unknown, fallback: string): string {
  if (typeof header !== 'string') return fallback
  let name = ''
  const encoded = header.match(/filename\*=UTF-8''([^;]+)/i)
  if (encoded?.[1]) {
    try {
      name = decodeURIComponent(encoded[1])
    } catch {
      return fallback
    }
  } else {
    const plain = header.match(/filename="?([^";]+)"?/i)
    name = plain?.[1] || ''
  }
  const safe = name.replace(/[\\/\r\n"]/g, '_').slice(0, 120)
  return safe || fallback
}

/** 触发浏览器下载（Blob 由后端生成，前端不做任何 CSV 拼接）。 */
export function saveBlobAsFile(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}
