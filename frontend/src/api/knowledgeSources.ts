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
/** 批次二十三：url（手工 URL 列表）/ sitemap（发现全站页面）。创建后不可变。 */
export type KnowledgeSourceType = 'url' | 'sitemap'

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
  urls: string[]
  interval_minutes: number
  enabled: boolean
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
  urls: string[]
  interval_minutes: number
  enabled: boolean
}

export type KnowledgeSourceUpdatePayload = Partial<KnowledgeSourceCreatePayload>

export interface KnowledgeSourceRunNowResult {
  accepted: boolean
  source_id: string
  status: string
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
