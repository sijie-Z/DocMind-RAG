/**
 * Prompt Playground API 客户端（批次六十三）。
 *
 * 口径（与后端 docstring 一致，必须保持）：
 * - 一个实验 = 数据集**快照** + 2–5 个不可变变体；变体没有更新/删除接口；
 * - 运行是后台任务：`POST /run` 预算预检通过后返回 202，前端轮询实验详情看进度；
 * - 失败运行只带固定 `error_code`，没有分数；人工分只在 completed 行上存在；
 * - 对比/导出只含结构化指标，CSV 不含 prompt/答案/密钥；
 * - 提升必须显式 `{confirm: true}`（字面量 true），后端拒绝 false（422）。
 */
import request from '@/utils/request'

export type PromptPlaygroundExperimentStatus =
  | 'draft'
  | 'running'
  | 'completed'
  | 'archived'

export type PromptPlaygroundDatasetKind = 'golden' | 'retrieval_eval' | 'custom'

export type PromptPlaygroundRunStatus = 'running' | 'completed' | 'failed'
export type PromptPlaygroundStatusFilter = PromptPlaygroundExperimentStatus | 'all'
export type PromptPlaygroundRunStatusFilter = PromptPlaygroundRunStatus | 'all'

export interface PromptPlaygroundProgress {
  id: string
  status: PromptPlaygroundExperimentStatus
  variant_count: number
  run_counts: PromptPlaygroundRunCounts
  updated_at: string | null
}

export interface PromptPlaygroundRunCounts {
  total: number
  running: number
  completed: number
  failed: number
}

export interface PromptPlaygroundGoldenDataset {
  dataset_id: string
  version: number
  description: string
  case_count: number
}

/** 已保存的检索评测用例（创建实验时可作为数据集来源）。 */
export interface PromptPlaygroundRetrievalCase {
  id: string
  name: string
  query: string
  tags: string[]
}

export interface PromptPlaygroundDatasetCatalog {
  golden: PromptPlaygroundGoldenDataset
  retrieval_eval_cases: PromptPlaygroundRetrievalCase[]
}

export interface PromptPlaygroundAutoMetrics {
  faithfulness: number | null
  relevancy: number | null
  context_precision: number | null
}

export interface PromptPlaygroundExperimentSummary {
  id: string
  organization_id: number
  name: string
  description: string | null
  status: PromptPlaygroundExperimentStatus
  dataset_kind: PromptPlaygroundDatasetKind
  dataset_case_count: number
  dataset_hash: string
  variant_count: number
  run_counts: PromptPlaygroundRunCounts
  created_by: number
  created_at: string | null
  updated_at: string | null
  started_at: string | null
  completed_at: string | null
  archived_at: string | null
}

export interface PromptPlaygroundVariantParams {
  temperature?: number
  top_p?: number
  max_tokens?: number
}

export interface PromptPlaygroundVariantMetrics {
  id: string
  name: string
  model: string
  params: PromptPlaygroundVariantParams
  prompt_text: string | null
  prompt_template_id: number | null
  prompt_template_version: number | null
  /** 来源层级：system/organization/personal/inline；个人模板正文对他人脱敏为 null。 */
  prompt_template_scope?: string | null
  run_counts: PromptPlaygroundRunCounts
  latency_ms_avg: number | null
  tokens_in_total: number
  tokens_out_total: number
  cost_usd_total: number
  cost_usd_avg: number | null
  manual_score_avg: number | null
  manual_scored: number
  clause_hit_rate: number | null
  clause_evaluated: number
  metrics: PromptPlaygroundAutoMetrics
  error_codes: Record<string, number>
}

export interface PromptPlaygroundDatasetSnapshot {
  kind: PromptPlaygroundDatasetKind
  case_count: number
  dataset_hash: string
  case_ids: string[]
}

export interface PromptPlaygroundExperimentDetail
  extends PromptPlaygroundExperimentSummary {
  dataset: PromptPlaygroundDatasetSnapshot
  variants: PromptPlaygroundVariantMetrics[]
}

export interface PromptPlaygroundRun {
  id: string
  variant_id: string
  variant_name: string | null
  case_id: string
  case_index: number
  case_question: string | null
  status: PromptPlaygroundRunStatus
  answer: string | null
  citations: Array<Record<string, unknown>>
  latency_ms: number | null
  tokens_in: number | null
  tokens_out: number | null
  cost_usd: number | null
  score_json: Record<string, unknown> | null
  manual_score: number | null
  clause_hit: boolean | null
  auto_metrics: PromptPlaygroundAutoMetrics
  error_code: string | null
  created_at: string | null
  completed_at: string | null
}

export interface PromptPlaygroundList<T> {
  items: T[]
  total: number
  page: number
  page_size: number
}

export interface PromptPlaygroundCompare {
  experiment: {
    id: string
    name: string
    status: PromptPlaygroundExperimentStatus
    dataset_kind: PromptPlaygroundDatasetKind
    dataset_case_count: number
    run_counts: PromptPlaygroundRunCounts
  }
  variants: PromptPlaygroundVariantMetrics[]
}

// ── 创建实验请求体（与后端 schema 对齐） ─────────────────────────────────

export interface PromptPlaygroundCustomCaseInput {
  case_id?: string
  question: string
  context?: Array<Record<string, unknown>>
  gold_clauses?: string[]
  expected_document_ids?: string[]
}

export interface PromptPlaygroundDatasetInput {
  kind: PromptPlaygroundDatasetKind
  case_ids?: string[]
  cases?: PromptPlaygroundCustomCaseInput[]
  limit?: number
}

export interface PromptPlaygroundVariantInput {
  name: string
  prompt?: string
  prompt_template_id?: number
  prompt_template_version?: number
  model: string
  params?: PromptPlaygroundVariantParams
}

export interface PromptPlaygroundExperimentCreatePayload {
  name: string
  description?: string | null
  dataset: PromptPlaygroundDatasetInput
  /** 后端强制 2..5 个变体。 */
  variants: PromptPlaygroundVariantInput[]
}

export interface PromptPlaygroundRunListParams {
  variant_id?: string
  status?: PromptPlaygroundRunStatusFilter
  page?: number
  page_size?: number
}

export interface PromptPlaygroundRunRequestResult {
  experiment_id: string
  status: PromptPlaygroundExperimentStatus
  scheduled_runs: number
}

export interface PromptPlaygroundStatusResult {
  id: string
  status: PromptPlaygroundExperimentStatus
}

export interface PromptPlaygroundAutoScoreResult {
  scored: number
  skipped_no_context: number
  failed: number
  error_codes: Record<string, number>
}

export interface PromptPlaygroundPromoteResult {
  template_id: number
  template_name: string | null
  version: number
  created_new_template: boolean
  idempotent: boolean
}

const SILENT_HEADERS = { headers: { 'X-Silent-Error': '1' } }

/** auto-score 是同步评委循环（最多 20 条 × 三次评委调用），默认 30s 不够。 */
export const PROMPT_PLAYGROUND_AUTO_SCORE_TIMEOUT_MS = 300_000

const experimentPath = (experimentId: string): string =>
  `/prompt-playground/experiments/${encodeURIComponent(experimentId)}`

export const promptPlaygroundApi = {
  /** 创建实验的数据集目录：内置 golden + 本组织已保存检索评测用例。 */
  datasets() {
    return request.get('/prompt-playground/datasets')
  },
  listExperiments(
    params: {
      status?: PromptPlaygroundStatusFilter
      page?: number
      page_size?: number
    } = {},
  ) {
    return request.get('/prompt-playground/experiments', { params })
  },
  createExperiment(payload: PromptPlaygroundExperimentCreatePayload) {
    return request.post('/prompt-playground/experiments', payload, SILENT_HEADERS)
  },
  getExperiment(experimentId: string) {
    return request.get(experimentPath(experimentId))
  },
  /** 轻量进度（批次七十七）：轮询 status + run_counts，不拉完整 detail。 */
  getExperimentProgress(experimentId: string) {
    return request.get(`${experimentPath(experimentId)}/progress`, SILENT_HEADERS)
  },
  listRuns(experimentId: string, params: PromptPlaygroundRunListParams = {}) {
    return request.get(`${experimentPath(experimentId)}/runs`, { params })
  },
  compare(experimentId: string) {
    return request.get(`${experimentPath(experimentId)}/compare`)
  },
  /** CSV 导出（只含结构化指标；调用方负责触发下载）。 */
  exportCsv(experimentId: string) {
    return request.get(`${experimentPath(experimentId)}/export.csv`, {
      responseType: 'blob',
      ...SILENT_HEADERS,
    })
  },
  run(experimentId: string) {
    return request.post(`${experimentPath(experimentId)}/run`, undefined, SILENT_HEADERS)
  },
  reset(experimentId: string) {
    return request.post(`${experimentPath(experimentId)}/reset`, undefined, SILENT_HEADERS)
  },
  archive(experimentId: string) {
    return request.post(`${experimentPath(experimentId)}/archive`, undefined, SILENT_HEADERS)
  },
  scoreRun(experimentId: string, runId: string, payload: { score: number; note?: string }) {
    return request.patch(
      `${experimentPath(experimentId)}/runs/${encodeURIComponent(runId)}`,
      payload,
      SILENT_HEADERS,
    )
  },
  autoScore(experimentId: string, payload: { run_ids?: string[]; limit?: number } = {}) {
    return request.post(
      `${experimentPath(experimentId)}/auto-score`,
      payload,
      { ...SILENT_HEADERS, timeout: PROMPT_PLAYGROUND_AUTO_SCORE_TIMEOUT_MS },
    )
  },
  /**
   * 提升变体为组织 PromptTemplate 新版本。
   * `confirm` 必须是字面量 `true`（后端 422 拒绝 false）。
   */
  promote(
    experimentId: string,
    variantId: string,
    payload: { confirm: true },
  ) {
    return request.post(
      `${experimentPath(experimentId)}/variants/${encodeURIComponent(variantId)}/promote`,
      payload,
      SILENT_HEADERS,
    )
  },
}
