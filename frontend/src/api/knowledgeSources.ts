import request from '@/utils/request'
import type { AxiosResponse } from 'axios'
import { apiUnwrap } from '@/utils/apiUnwrap'

/**
 * URL/网站连接器 API 客户端（批次二十）。
 *
 * 组织/权限由服务端从当前用户推导，客户端不得传 organization_id。
 * 后端 CONNECTOR_ENABLED=false（默认）时相关端点一律 404。
 */
export type KnowledgeSourceStatus = 'running' | 'success' | 'partial' | 'failed'
export type KnowledgeSourceItemStatus = 'active' | 'not_found' | 'error'
/** 批次二十三：url（手工 URL 列表）/ sitemap（发现全站页面）；批次二十八：github（仓库文档）；批次二十九：notion（页面树）；批次三十：s3（对象存储）。创建后不可变。 */
export type KnowledgeSourceType = 'url' | 'sitemap' | 'github' | 'notion' | 's3'
/** 批次二十四：同步运行历史（只读；含跳过/中断终态）。 */
export type KnowledgeSourceRunStatus = 'running' | 'success' | 'partial' | 'failed' | 'skipped'
export type KnowledgeSourceRunTrigger = 'scheduled' | 'manual'

export interface KnowledgeSourceItem {
  id: number
  normalized_url: string
  status: KnowledgeSourceItemStatus
  error: string | null
  retry_count: number
  document_id: string | null
  last_fetched_at: string | null
}

export interface KnowledgeSource {
  id: string
  organization_id: number
  knowledge_base_id: string
  name: string
  source_type: KnowledgeSourceType
  sitemap_url: string | null
  /** 批次二十八：github 源（token 只写，响应仅暴露 has_github_token）。 */
  github_repo?: string | null
  github_branch?: string | null
  github_paths?: string[]
  has_github_token?: boolean
  /** 批次二十九：notion 源（token 只写，响应仅暴露 has_notion_token）。 */
  notion_page_ids?: string[]
  has_notion_token?: boolean
  /** 批次三十：s3 源（凭据只写，响应仅暴露 has_s3_credentials）。 */
  s3_endpoint?: string | null
  s3_bucket?: string | null
  s3_prefix?: string | null
  s3_region?: string | null
  has_s3_credentials?: boolean
  urls: string[]
  interval_minutes: number
  enabled: boolean
  /** 批次二十七：同步终态为失败时是否通知组织管理员（默认开）。 */
  alert_on_failure: boolean
  created_by: number
  next_sync_at: string | null
  last_synced_at: string | null
  last_status: KnowledgeSourceStatus | null
  last_error: string | null
  created_at: string
  updated_at: string | null
  item_count: number
  error_count: number
  items: KnowledgeSourceItem[]
}

export interface KnowledgeSourceList {
  data: KnowledgeSource[]
  total: number
  page: number
  page_size: number
}

export interface KnowledgeSourceCreatePayload {
  name: string
  knowledge_base_id: string
  source_type?: KnowledgeSourceType
  sitemap_url?: string | null
  github_repo?: string | null
  github_branch?: string | null
  github_paths?: string[] | null
  /** 只写：创建/更新时非空才提交；留空=保留现有令牌。 */
  github_token?: string | null
  /** 显式清除已保存令牌（仅更新）。 */
  clear_github_token?: boolean
  /** 批次二十九：Notion 根页面 ID 列表（仅 notion 源）。 */
  notion_page_ids?: string[] | null
  /** 只写：Notion integration token；留空=保留现有令牌。 */
  notion_token?: string | null
  /** 显式清除已保存的 Notion token（仅更新）。 */
  clear_notion_token?: boolean
  /** 批次三十：S3 endpoint/bucket/prefix/region（仅 s3 源）。 */
  s3_endpoint?: string | null
  s3_bucket?: string | null
  s3_prefix?: string | null
  s3_region?: string | null
  /** 只写：S3 access key/secret key；留空=保留现有凭据。 */
  s3_access_key?: string | null
  s3_secret_key?: string | null
  /** 显式清除已保存的 S3 凭据（仅更新）。 */
  clear_s3_credentials?: boolean
  urls: string[]
  interval_minutes: number
  enabled: boolean
  alert_on_failure?: boolean
}

export type KnowledgeSourceUpdatePayload = Partial<KnowledgeSourceCreatePayload>

export interface KnowledgeSourceRunNowResult {
  accepted: boolean
  source_id: string
  status: string
}

/** 批次三十八：失败项重试结果；reset_count=实际重置数，queued=是否已排队手动同步。 */
export interface KnowledgeSourceRetryFailedResult {
  reset_count: number
  queued: boolean
}

export interface KnowledgeSourceRun {
  id: number
  trigger: KnowledgeSourceRunTrigger
  status: KnowledgeSourceRunStatus
  started_at: string
  finished_at: string | null
  ok: number
  unchanged: number
  failed: number
  pruned: number
  error_code: string | null
  error_summary: string | null
}

export interface KnowledgeSourceRunList {
  data: KnowledgeSourceRun[]
  total: number
  page: number
  page_size: number
}

export const listKnowledgeSources = async (params: {
  page?: number
  pageSize?: number
  search?: string
} = {}): Promise<KnowledgeSourceList> => {
  const query: Record<string, string | number> = {
    page: params.page ?? 1,
    page_size: params.pageSize ?? 100
  }
  if (params.search?.trim()) query.search = params.search.trim()
  const response: AxiosResponse<unknown> = await request.get('/knowledge-sources/', {
    params: query
  })
  const payload = apiUnwrap<KnowledgeSourceList>(response)
  return {
    data: payload?.data ?? [],
    total: payload?.total ?? 0,
    page: payload?.page ?? 1,
    page_size: payload?.page_size ?? 100
  }
}

export const createKnowledgeSource = async (
  payload: KnowledgeSourceCreatePayload
): Promise<KnowledgeSource> => {
  const response: AxiosResponse<unknown> = await request.post('/knowledge-sources/', payload)
  return apiUnwrap<KnowledgeSource>(response)
}

export const updateKnowledgeSource = async (
  sourceId: string,
  payload: KnowledgeSourceUpdatePayload
): Promise<KnowledgeSource> => {
  const response: AxiosResponse<unknown> = await request.put(
    `/knowledge-sources/${encodeURIComponent(sourceId)}`,
    payload
  )
  return apiUnwrap<KnowledgeSource>(response)
}

export const deleteKnowledgeSource = async (sourceId: string): Promise<void> => {
  await request.delete(`/knowledge-sources/${encodeURIComponent(sourceId)}`)
}

export const runKnowledgeSourceNow = async (
  sourceId: string
): Promise<KnowledgeSourceRunNowResult> => {
  const response: AxiosResponse<unknown> = await request.post(
    `/knowledge-sources/${encodeURIComponent(sourceId)}/run-now`
  )
  return apiUnwrap<KnowledgeSourceRunNowResult>(response)
}

/**
 * 批次三十八：重置该源全部 status=error 条目并尝试排队手动同步。
 * 服务端单次最多重置 500 项；queued=false 表示重置已生效但未排队
 * （数据源暂停/创建者停用/已有同步进行中）。
 */
export const retryKnowledgeSourceFailedItems = async (
  sourceId: string
): Promise<KnowledgeSourceRetryFailedResult> => {
  const response: AxiosResponse<unknown> = await request.post(
    `/knowledge-sources/${encodeURIComponent(sourceId)}/retry-failed`
  )
  return apiUnwrap<KnowledgeSourceRetryFailedResult>(response)
}

/** 同步运行历史（批次二十四）：服务端分页，started_at DESC, id DESC。 */
export const listKnowledgeSourceRuns = async (
  sourceId: string,
  params: { page?: number; pageSize?: number } = {}
): Promise<KnowledgeSourceRunList> => {
  const response: AxiosResponse<unknown> = await request.get(
    `/knowledge-sources/${encodeURIComponent(sourceId)}/runs`,
    {
      params: {
        page: params.page ?? 1,
        page_size: params.pageSize ?? 20
      }
    }
  )
  const payload = apiUnwrap<KnowledgeSourceRunList>(response)
  return {
    data: payload?.data ?? [],
    total: payload?.total ?? 0,
    page: payload?.page ?? 1,
    page_size: payload?.page_size ?? 20
  }
}

/**
 * 批次三十九：组织连接器健康概览（只读聚合）。
 * 路径挂在 /organizations/{org_id}/operations/connectors/overview；与数据源
 * 家族同门控（CONNECTOR_ENABLED=false → 404），API Key 需 knowledge:read，
 * 权限为 per-org organization:read（组织管理员/平台管理员），跨组织非成员 404。
 * sources 最多 100 条（失败优先），totals 始终覆盖全组织；last_error 已由服务端
 * 截断到 200 字符，响应不含 URL/token/secret。
 */
export interface ConnectorHealthTotals {
  sources: number
  enabled: number
  failing: number
  error_items: number
  running: number
  due_soon: number
}

export interface ConnectorHealthOverviewSource {
  id: string
  name: string
  source_type: string
  enabled: boolean
  last_status: string | null
  last_error: string | null
  last_synced_at: string | null
  next_sync_at: string | null
  item_count: number
  error_count: number
  running: boolean
}

export interface ConnectorHealthOverview {
  totals: ConnectorHealthTotals
  sources: ConnectorHealthOverviewSource[]
  truncated: boolean
}

export const getConnectorHealthOverview = async (
  orgId: number
): Promise<ConnectorHealthOverview> => {
  // 卡片自带内联错误态，X-Silent-Error 关闭响应拦截器的全局 toast。
  const response: AxiosResponse<unknown> = await request.get(
    `/organizations/${encodeURIComponent(orgId)}/operations/connectors/overview`,
    { headers: { 'X-Silent-Error': '1' } }
  )
  return apiUnwrap<ConnectorHealthOverview>(response)
}
