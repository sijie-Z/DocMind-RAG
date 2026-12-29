import request from '@/utils/request'
import type { AxiosResponse } from 'axios'
import type { ApiResponse } from '@/types/common'
import type { AnchorBBox } from '@/types/chat'

/**
 * 结构化索引阶段/错误（闭集，后端 app/services/index_progress.py）。
 * 与 status / parse_error 的既有语义并行；不替换任何旧字段。
 */
export type IndexStage = 'parse' | 'chunk' | 'embed' | 'index'
export type IndexErrorCode =
  | 'PARSE_PROFILE_INVALID'
  | 'PARSE_UNSUPPORTED_FORMAT'
  | 'PARSE_FAILED'
  | 'CHUNK_EMPTY'
  | 'CHUNK_FAILED'
  | 'EMBED_COUNT_MISMATCH'
  | 'EMBED_FAILED'
  | 'INDEX_WRITE_FAILED'
  | 'INDEX_VERIFICATION_FAILED'
  | 'INDEX_FAILED'
  | 'DOCUMENT_NOT_FOUND'
  | 'JOB_SCHEDULE_FAILED'
  | 'UNEXPECTED'

export interface IndexPipeline {
  stage: IndexStage | null
  /** 阶段边界粗粒度进度 0-100；完成与否仍以 status 为准 */
  progress: number
  error_code: IndexErrorCode | null
  /** 脱敏运维提示；不含异常原文/正文/查询 */
  error_detail: string | null
}

export interface KnowledgeBase {
  id: string
  title: string
  file_name: string
  filename?: string
  file_type: string
  file_size: number
  tags: string[]
  description?: string
  keywords?: string[]
  upload_source?: string
  upload_source_code?: 'chat' | 'knowledge'
  summary?: string
  suggested_tags?: string[]
  preview_content?: string
  // 预览内容的原文可信度与截断状态（/documents/{id}/content 的 data 透传）：
  // legacy/mixed 表示部分分块没有 parser 原文，预览文本不能直接当原文证据。
  preview_provenance?: DocumentContent['text_provenance']
  preview_truncated?: boolean
  parse_error?: string
  /** 结构化索引阶段/错误；旧文档可能为 null */
  index_pipeline?: IndexPipeline
  raw_status?: string
  created_at: string
  updated_at: string
  // 列表端点词表已收敛为 DB 枚举原词（fix/status-vocab，INDEXED → 'indexed'，
  // 与详情端点 documents.py:296-303 一致）；'completed' 为收敛前列表旧词
  // （在途分支/旧缓存仍可能到达）—— 两词表均受支持（docDisplay 兼容层统一映射）
  status: 'pending' | 'uploaded' | 'parsing' | 'parsed' | 'completed' | 'indexed' | 'failed'
  // 文档级可见性：private 仅上传者与授权用户可见
  visibility?: 'organization' | 'private'
  // 文档级启停：false 时该文档不参与检索召回（内容与索引保留）
  is_enabled?: boolean
}

export interface KnowledgeBaseListResponse {
  data: KnowledgeBase[]
  total: number
  page: number
  page_size: number
}

export interface KnowledgeJob {
  id: number
  document_id: string
  organization_id: number
  trigger_type: 'upload' | 'reprocess'
  status: 'queued' | 'processing' | 'success' | 'failed'
  retry_count: number
  error_message?: string
  index_pipeline?: IndexPipeline
  started_at?: string
  finished_at?: string
  created_at?: string
}

export interface DocumentDetail {
  id: string
  title: string
  filename: string
  file_size: number
  file_type: string
  status: string
  parse_error?: string
  index_pipeline?: IndexPipeline
  created_at?: string
  description?: string
  keywords?: string[]
  upload_source?: string
  /** 稳定来源代码（chat / knowledge）；新客户端据此映射 i18n，避免比较中文文案。 */
  upload_source_code?: 'chat' | 'knowledge'
  chunk_count?: number
}

export interface DocumentContent {
  id: string
  filename: string
  content: string
  summary?: string
  suggested_tags?: string[]
  /**
   * 实际返回内容的原文可信度：
   * - parser_original：全部来自解析器原文；
   * - mixed：部分分块只有检索增强文本；
   * - legacy_unverified：全部是旧版分块，可能含生成的背景摘要，不能当原文证据；
   * - none：没有可预览内容。
   */
  text_provenance?: 'parser_original' | 'mixed' | 'legacy_unverified' | 'none'
  original_chunk_count?: number
  legacy_chunk_count?: number
  total_chunks?: number
  returned_chunks?: number
  /** 服务端读取有界：为 true 时 content 不是全文，界面必须提示。 */
  truncated?: boolean
}

export interface DocumentDownloadUrl {
  downloadUrl: string
  filename: string
  expiresIn: number
}

/**
 * 页面自理错误的静默请求选项（E14/D1）：
 * 带 `X-Silent-Error: 1` 时响应拦截器不再弹全局 toast，错误文案由调用方
 * （页面 catch / 页内错误态）唯一呈现，避免同一失败被提示两次。
 */
export interface SilentRequestOptions {
  silent?: boolean
}

const SILENT_HEADERS = { headers: { 'X-Silent-Error': '1' } } as const

export const getKnowledgeBases = async (params?: {
  page?: number
  page_size?: number
  search?: string
  tags?: string[]
}, options?: SilentRequestOptions): Promise<AxiosResponse<ApiResponse<KnowledgeBaseListResponse>>> => {
  // 添加末尾斜杠以避免 307 重定向导致 Header 丢失
  return request.get('/knowledge/', { params, ...(options?.silent ? SILENT_HEADERS : {}) })
}

export const getKnowledgeBase = async (id: string): Promise<AxiosResponse<{ data: KnowledgeBase }>> => {
  return request.get(`/documents/${encodeURIComponent(id)}`)
}

export const getDocumentDetail = async (
  id: string,
  options?: SilentRequestOptions
): Promise<AxiosResponse<{ data: DocumentDetail }>> => {
  return request.get(`/documents/${encodeURIComponent(id)}`, options?.silent ? SILENT_HEADERS : undefined)
}

export const getDocumentContent = async (
  id: string,
  options?: SilentRequestOptions
): Promise<AxiosResponse<{ data: DocumentContent }>> => {
  return request.get(`/documents/${encodeURIComponent(id)}/content`, options?.silent ? SILENT_HEADERS : undefined)
}

export interface DocumentChunkPreview {
  chunk_id: string
  chunk_index: number
  page_number?: number | null
  text: string
  text_provenance: 'parser_original' | 'legacy_unverified'
  start_pos?: number | null
  end_pos?: number | null
  section_title?: string | null
  section_path?: string | null
  anchor_bboxes?: AnchorBBox[]
}

export interface DocumentChunkBrowserItem {
  chunk_id: string
  chunk_index: number
  document_id: string
  document_title: string
  indexed_text: string
  parser_original_available: boolean
  parser_original_text: string | null
  text_provenance: 'parser_original' | 'legacy_unverified'
  page_number: number | null
  start_pos: number | null
  end_pos: number | null
  section_title: string | null
  clause_no: number[]
  section_no: string[]
  is_enabled: boolean
  override_state: 'none' | 'active' | 'draft' | 'disabled'
  /** 实际用于检索的 provenance：manual_override 与 parser_original 严格区分。 */
  effective_text_provenance: 'parser_original' | 'legacy_unverified' | 'manual_override'
  override_text: string | null
  override_id: string | null
  override_updated_at: string | null
}

export interface DocumentChunkBrowserResponse {
  items: DocumentChunkBrowserItem[]
  total: number
  page: number
  page_size: number
  pages: number
  document: { id: string; title: string; organization_id: number }
}

/** 分页浏览单篇文档的 chunk；viewer/org 由后端派生，前端不传组织上下文。 */
export const getDocumentChunks = async (
  documentId: string,
  params: { page?: number; page_size?: number; enabled?: boolean; override_state?: 'active' | 'draft' | 'disabled'; q?: string } = {},
  options?: SilentRequestOptions
): Promise<AxiosResponse<{ data: DocumentChunkBrowserResponse }>> => {
  return request.get(`/documents/${encodeURIComponent(documentId)}/chunks`, {
    params,
    ...(options?.silent ? SILENT_HEADERS : {})
  })
}

export const setDocumentChunkOverride = async (
  documentId: string,
  body: { chunk_id: string; text: string | null; apply_to_retrieval: boolean }
): Promise<AxiosResponse<{ data: DocumentChunkBrowserItem }>> => {
  return request.put(`/documents/${encodeURIComponent(documentId)}/chunks/override`, body)
}

export const setDocumentChunkEnabled = async (
  documentId: string,
  body: { chunk_id: string; enabled: boolean }
): Promise<AxiosResponse<{ data: DocumentChunkBrowserItem }>> => {
  return request.patch(`/documents/${encodeURIComponent(documentId)}/chunks/enabled`, body)
}

export const resetDocumentChunkOverride = async (
  documentId: string,
  chunkId: string
): Promise<AxiosResponse<{ data: DocumentChunkBrowserItem }>> => {
  return request.delete(`/documents/${encodeURIComponent(documentId)}/chunks/override`, {
    params: { chunk_id: chunkId }
  })
}

/** 按引用分块取回原文（与全文预览同口径；仅用于已校验归属的文档）。 */
export interface ChunkRequestOptions extends SilentRequestOptions {
  /** 覆盖请求层自动重试预算（主动重试时用 1，避免一次点击等 4 轮退避）。 */
  maxRetries?: number
}

export const getDocumentChunk = async (
  documentId: string,
  chunkId: string,
  options?: ChunkRequestOptions
): Promise<AxiosResponse<{ data: DocumentChunkPreview }>> => {
  const config: Record<string, unknown> = {
    params: { chunk_id: chunkId },
    ...(options?.silent ? SILENT_HEADERS : {})
  }
  if (options?.maxRetries !== undefined) config.__maxRetries = options.maxRetries
  return request.get(`/documents/${encodeURIComponent(documentId)}/chunk`, config as never)
}

export const getDocumentDownloadUrl = async (
  id: string,
  options?: SilentRequestOptions
): Promise<AxiosResponse<{ data: DocumentDownloadUrl }>> => {
  return request.get(`/documents/${encodeURIComponent(id)}/download-url`, options?.silent ? SILENT_HEADERS : undefined)
}

export const uploadKnowledgeBase = async (
  data: FormData,
  onProgress?: (_progressEvent: { loaded: number; total?: number }) => void,
  signal?: AbortSignal
): Promise<AxiosResponse<{ data: KnowledgeBase }>> => {
  return request.post('/documents/upload', data, {
    headers: {
      'Content-Type': undefined, // axios sets multipart boundary when Content-Type is undefined
      // 用户主动取消上传时 axios 以「无 response 的 reject」收场，响应拦截器会误报
      // 「网络连接失败」。上传错误统一由调用方呈现（知识库上传页 / 聊天附件），
      // 故标记静默，避免取消与真实失败都被全局 toast 抢先误读。
      'X-Silent-Error': '1'
    },
    onUploadProgress: onProgress,
    // E9：上传列表「×」真取消的传输层入口（AbortController 中止请求）
    signal
  })
}

export const deleteKnowledgeBase = async (id: string, options?: SilentRequestOptions): Promise<void> => {
  return request.delete(`/knowledge/document/${id}`, options?.silent ? SILENT_HEADERS : undefined)
}

/**
 * 批量删除请求体构造（A2 判别先例：照 search P1-2 buildSearchPayload 模式）。
 *
 * 后端校验（knowledge.py:642-646）：`require_organization` 解析有效组织后，
 * 非超管必须满足 `request.organization_id == effective_org_id`，否则 403 ——
 * 原前端只发 {document_ids}（organization_id 缺省 None）对非超管**每次必 403**。
 * 超管无组织时后端自行解析组织上下文（校验短路），此时省略该字段即可。
 */
export const buildBatchDeletePayload = (
  documentIds: string[],
  organizationId: number | null | undefined
): { document_ids: string[]; organization_id?: number } => {
  if (organizationId == null) {
    return { document_ids: documentIds }
  }
  return { document_ids: documentIds, organization_id: organizationId }
}

export const batchDeleteKnowledgeBases = async (
  ids: string[],
  organizationId?: number | null,
  options?: SilentRequestOptions
): Promise<void> => {
  return request.post(
    '/knowledge/batch-delete',
    buildBatchDeletePayload(ids, organizationId),
    options?.silent ? SILENT_HEADERS : undefined
  )
}

export const rebuildKnowledgeBase = async (
  id: string,
  options?: SilentRequestOptions
): Promise<AxiosResponse<ApiResponse<unknown>>> => {
  return request.post(`/knowledge/rebuild/${id}`, undefined, options?.silent ? SILENT_HEADERS : undefined)
}


/** 启用 / 停用文档（停用后不参与检索召回，内容与索引保留）。 */
export const setKnowledgeEnabled = async (
  id: string,
  enabled: boolean,
  options?: SilentRequestOptions
): Promise<AxiosResponse<ApiResponse<unknown>>> => {
  return request.patch(
    `/documents/${id}/enabled`,
    { enabled },
    options?.silent ? SILENT_HEADERS : undefined
  )
}

/** 私有文档授权名单（全量替换语义：user_ids 即最终名单）。 */
export const getDocumentAuthorizedUsers = async (
  documentId: string
): Promise<AxiosResponse<ApiResponse<{ document_id: string; users: Array<{ id: number; username: string }> }>>> => {
  return request.get(`/documents/${documentId}/authorized-users`)
}

export const setDocumentAuthorizedUsers = async (
  documentId: string,
  userIds: number[]
): Promise<AxiosResponse<ApiResponse<{ document_id: string; users: Array<{ id: number; username: string }> }>>> => {
  return request.put(`/documents/${documentId}/authorized-users`, { user_ids: userIds })
}

export interface GraphNode {
  id: string
  type: string
  description: string
  occurrences: number
}

export interface GraphEdge {
  source: string
  target: string
  relation: string
}

export interface GraphRetrievalEvidence {
  entity: string
  chunk_id: string
  document_id: string
  filename: string
  chunk_index: number
  quote: string
  retrieval_text?: string | null
  retrieval_text_provenance?: string | null
  confidence: number
  hops: number
  path: string[]
  relations: string[]
}

export interface GraphRetrievalSeed {
  entity_id: number
  name: string
  type: string
  mentions: number
}

export interface GraphRetrievalPath {
  enabled: boolean
  query_entities: string[]
  seeds: GraphRetrievalSeed[]
  max_hops: number
  visited_entities: number
  evidence: GraphRetrievalEvidence[]
  truncated: boolean
}

export interface GraphData {
  nodes: GraphNode[]
  edges: GraphEdge[]
  analytics: Record<string, unknown>
  retrieval_path?: GraphRetrievalPath
}

export const getKnowledgeGraph = async (query?: string, maxNodes?: number): Promise<AxiosResponse<{ data: GraphData }>> => {
  return request.get('/knowledge/graph', { params: { query, max_nodes: maxNodes } })
}
