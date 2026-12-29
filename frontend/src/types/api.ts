// API 响应类型定义

import type { ClaimGroundingSummary } from '@/types/chat'

// ── 通用 ──────────────────────────────────────────────

export interface ApiError {
  message: string
  code?: number
  detail?: string | ApiErrorDetail[]
  request_id?: string
}

export interface ApiErrorDetail {
  loc: (string | number)[]
  msg: string
  type: string
}

// ── 监控 ──────────────────────────────────────────────

export interface MetricItem {
  name: string
  value: number | string
  unit?: string
  status?: 'healthy' | 'warning' | 'critical'
}

export interface AlertItem {
  id: string
  severity: 'info' | 'warning' | 'critical'
  message: string
  timestamp: string
  resolved?: boolean
}

export interface MonitoringMetrics {
  system: MetricItem[]
  application: MetricItem[]
  knowledge_base: MetricItem[]
}

export interface HealthStatus {
  status: string
  service: string
  version: string
  timestamp?: string
  services?: Record<string, { status: string; latency_ms?: number }>
}

// ── 组织 ──────────────────────────────────────────────

export interface OrganizationMember {
  id: number
  username: string
  email: string
  nickname?: string
  full_name?: string
  role: string
  joined_at?: string
  is_active?: boolean
}

export interface OrganizationDocument {
  id: string
  filename: string
  file_size: number
  file_type?: string
  title?: string
  status: string
  created_at: string
  description?: string
  keywords?: string[]
}

// ── 工作流 ─────────────────────────────────────────────

export interface WorkflowNodeData {
  label: string
  type: string
  config?: Record<string, unknown>
}

export interface WorkflowNodeResult {
  node_id: string
  status: 'pending' | 'running' | 'success' | 'failed'
  output?: unknown
  error?: string
  duration_ms?: number
}

export interface WorkflowExecution {
  id: number
  workflow_id: number
  status: 'pending' | 'running' | 'success' | 'failed'
  input?: Record<string, unknown>
  output?: Record<string, unknown>
  node_results?: WorkflowNodeResult[]
  started_at?: string
  finished_at?: string
}

export interface WorkflowDefinition {
  id: number
  name: string
  description?: string
  flow_data?: {
    nodes: unknown[]
    edges: unknown[]
  }
  created_at?: string
  updated_at?: string
}

// ── 提示词 ─────────────────────────────────────────────

export interface PromptTemplate {
  id: number
  name: string
  content: string
  description?: string
  category?: string
  is_system?: boolean
  created_at?: string
}

// ── 文件上传 ───────────────────────────────────────────

export interface UploadProgressEvent {
  loaded: number
  total?: number
  progress?: number
}

// ── SSE ────────────────────────────────────────────────

export interface SSEMessage {
  type: string
  content?: string
  /** 后端错误码（如 USER_LLM_REQUEST_FAILED）；前端按码映射四语文案。 */
  code?: string
  /** 批次五十九：流中断时服务端已产出的正文字符数（error 帧诊断字段）。 */
  partial_chars?: number
  /** 批次五十九：检索/重排部分降级（warning 帧结构化字段，SSE camelCase）。 */
  degradation?: RetrievalDegradation
  /** 批次五十九：strict 引用校验结果（ok / missing / invalid）。 */
  citationValidation?: string
  /** 批次五十九：strict 无有效引用时明确标记的尽力回答。 */
  bestEffort?: boolean
  /** 后端结构化错误明细（如配额 429 的 used/quota/reset_at）。 */
  detail?: Record<string, unknown>
  conversationId?: string | number
  messageId?: string
  sources?: KnowledgeSourceRef[]
  claimGrounding?: ClaimGroundingSummary
  title?: string
  fileIds?: string[]
  knowledgeBaseId?: string | null
  rateLimit?: RateLimitInfo
  request_id?: string
  thinkingType?: string
  toolName?: string
  toolDurationMs?: number
  // ── SSE 载荷的其余字段（issue #289：与 sseService 内部口径收敛为单一
  //    类型；chat /stream Agent 模式投影为 camelCase）──────────────────
  is_cached?: boolean
  toolArgs?: Record<string, unknown>
  toolCallId?: string
  planId?: string
  planStepId?: string
  planProgress?: number | null
  toolHint?: string
  dependencies?: string[]
  result?: string
  // 'retry' 为纯客户端事件（sseService 429/503 退避时 emit），非后端事件
  attempt?: number
  maxRetries?: number
  waitTime?: number
}

export interface KnowledgeSourceRef {
  fileId?: number
  filename?: string
  relevanceScore?: number
  snippet?: string
  content?: string
  /** 批次 66：统一引用 DTO（与 KnowledgeSource 同形）。 */
  documentId?: string | number | null
  documentVersion?: number | null
  chunkId?: string | null
  pageNumber?: number | null
  clauseNo?: number[]
  startPos?: number | null
  endPos?: number | null
  quote?: string
  quoteSha256?: string | null
  chunkSha256?: string | null
  documentProcessFingerprint?: string | null
  stale?: boolean
  liveSourceStale?: boolean
  verified?: boolean
  textProvenance?: 'parser_original' | 'legacy_unverified'
}

export interface RateLimitInfo {
  limit?: number
  remaining?: number
  reset?: number
}

/** 批次五十九：检索/重排部分降级的结构化机器码（后端 degradation_sink）。 */
export interface RetrievalDegradation {
  rerank?: {
    /** 降级阶段标识（rerank）/机器码（rerank_degraded），批次五十九。 */
    phase?: string
    code?: string
    status?: string
    path?: string
    reason?: string
  }
  retrieval?: {
    /** 降级阶段标识（retrieval）/机器码（retrieval_degraded），批次五十九。 */
    phase?: string
    code?: string
    status?: string
    degraded_arms?: string[]
    failed_sub_queries?: string[]
  }
}

// ── 通知 ────────────────────────────────────────────────

export interface Notification {
  id: number
  user_id: number
  title: string
  content: string
  is_read: boolean
  created_at?: string
}
