/**
 * 通用评测平台 API 客户端（批次七十三）。
 *
 * 后端前缀 /api/v1/evaluation（app/api/v1/endpoints/evaluation.py）：
 * - 数据集 / 用例 / 导入导出 / 从 golden·badcase·在线样本加入；
 * - 人工标注队列（认领 / 完成 / 跳过）与统计；
 * - 在线采样（设置 / 采集 / 样本 / 推进到数据集）；
 * - A/B 实验（创建 / 运行 / 对比）。
 *
 * 口径（与后端 docstring 一致）：
 * - 与检索评测（/knowledge/eval/*）、评分表评测（/eval/rubrics/*）、答案质量
 *   评测（/eval/answer-quality/*）是不同判定对象，记录互不混用；
 * - 实验对比只给描述统计，`significance.evaluated` 恒为 false，不做统计显著性
 *   承诺；`mode=simulated` 只是确定性链路自检，不代表模型质量；
 * - 写操作统一带 X-Silent-Error: 1，由页面自行呈现错误语义，避免和全局 toast
 *   重复；没有 try/catch，失败原样抛给调用方。
 */
import request from '@/utils/request'
import type { AxiosResponse } from 'axios'

export type DatasetScope = 'org' | 'personal'
export type CaseSource = 'golden' | 'custom' | 'online' | 'badcase'
export type ImportFormat = 'json' | 'csv'
export type AnnotationStatus = 'pending' | 'done' | 'skip'
export type SampleSource = 'run' | 'chat' | 'agent' | 'workflow' | 'public_kb'
export type RegressionMetric = 'auto_score' | 'manual_score' | 'completion_rate'
export type JudgeStatus = 'judged' | 'failed' | 'skipped_budget'
export type SampleStatus = 'pending' | 'labeled' | 'discarded'
export type SamplingSource = 'any' | SampleSource
export type ExperimentMode = 'simulated' | 'live'
export type RetrieverKind = 'vector' | 'hybrid' | 'keyword' | 'none'
export type ExperimentStatus = 'draft' | 'running' | 'completed' | 'failed'
export type ExperimentVariant = 'a' | 'b'

export interface EvalDataset {
  id: number
  organization_id: number
  name: string
  description: string | null
  scope: DatasetScope
  created_by: number | null
  case_count: number
  created_at: string | null
  updated_at: string | null
}

export interface EvalAnnotationStats {
  pending: number
  claimed: number
  done: number
  skip: number
  total: number
}

export interface EvalDatasetDetail extends EvalDataset {
  annotation_stats: EvalAnnotationStats
}

export interface EvalDatasetCase {
  id: number
  dataset_id: number
  case_key: string
  input: string
  /** 详情接口返回完整金标；列表接口只返回预览（批次七十七瘦身投影）。 */
  expected_output?: string | null
  expected_output_preview?: string | null
  has_expected_output?: boolean
  has_context?: boolean
  context?: unknown
  metadata: unknown
  tags: string[]
  source: CaseSource
  created_at: string | null
}

export interface EvalDatasetList {
  items: EvalDataset[]
  page: number
  page_size: number
  total: number
}

export interface EvalCaseList {
  items: EvalDatasetCase[]
  page: number
  page_size: number
  total: number | null
  has_more?: boolean
  next_after_id?: number | null
}

export interface EvalImportResult {
  imported: number
  skipped: number
  failed: number
  total: number
  dataset_id: number
}

export interface EvalImportSourceResult extends EvalImportResult {
  source: 'golden' | 'badcase' | 'online'
}

export interface EvalAnnotation {
  id: number
  organization_id: number
  dataset_id: number
  case_id: number
  run_id: number | null
  sample_id: number | null
  annotator_id: number | null
  label: string | null
  score: number | null
  notes: string | null
  status: AnnotationStatus
  claimed_at: string | null
  completed_at: string | null
  created_at: string | null
  updated_at: string | null
  case?: EvalDatasetCase
}

export interface EvalAnnotationList {
  items: EvalAnnotation[]
  page: number
  page_size: number
  total: number
}

export interface EvalAnnotationClaimResult {
  items: EvalAnnotation[]
  claimed: number
}

export interface EvalSamplingCondition {
  sources?: SampleSource[]
  min_chars?: number
  max_chars?: number
}

export interface EvalSamplingSettings {
  organization_id: number | null
  enabled: boolean
  sample_rate: number
  condition: EvalSamplingCondition | null
  max_per_day: number
  retention_days: number
  source: SamplingSource
  target_dataset_id: number | null
  regression_alert_enabled: boolean
  regression_metric: RegressionMetric
  regression_threshold: number
  regression_min_samples: number
  regression_window_hours: number
  regression_baseline_hours: number
  updated_by: number | null
  updated_at: string | null
}

export interface EvalCaptureResult {
  status: 'captured' | 'skipped' | 'duplicate'
  reason: string | null
  sample: EvalOnlineSample | null
  expired?: number
}

export interface EvalOnlineSample {
  id: number
  organization_id: number
  source: SampleSource
  source_ref: string | null
  run_ref?: string | null
  sample_rate: number
  payload_hash: string
  /** 详情/捕获接口返回完整（脱敏）payload；列表接口只返回预览。 */
  payload?: unknown
  payload_preview?: string | null
  has_payload?: boolean
  redaction_count: number
  status: SampleStatus
  dataset_case_id: number | null
  annotation_id: number | null
  judged_score?: number | null
  score_json?: Record<string, unknown> | null
  judge_status?: JudgeStatus | null
  judge_annotator?: string | null
  judge_model?: string | null
  judge_cost_usd?: number | null
  judge_error?: string | null
  judged_at?: string | null
  captured_at: string | null
  created_at: string | null
}

export interface EvalSampleList {
  items: EvalOnlineSample[]
  page: number
  page_size: number
  total: number | null
  has_more?: boolean
  next_cursor?: string | null
}

export interface EvalPromoteResult {
  dataset_id: number
  promoted: number
  annotations_created: number
  skipped: number
}

export interface EvalExperimentConfig {
  retriever: RetrieverKind
  rerank: boolean
  prompt: string
  model: string
  mode: ExperimentMode
  price_per_1k_input: number
  price_per_1k_output: number
}

export interface EvalExperimentRun {
  id: number
  experiment_id: number
  case_id: number
  variant: ExperimentVariant
  status: string
  output: string | null
  metrics: Record<string, unknown> | null
  cost_usd: number | null
  latency_ms: number | null
  tokens_in: number | null
  tokens_out: number | null
  error_code: string | null
  created_at: string | null
}

export interface EvalVariantAggregate {
  total: number
  completed: number
  failed: number
  budget_exceeded: number
  with_expected: number
  exact_match_count: number
  exact_match_rate: number | null
  contains_expected_count: number
  contains_expected_rate: number | null
  avg_latency_ms: number | null
  p50_latency_ms: number | null
  total_cost_usd: number
  total_tokens_in: number
  total_tokens_out: number
}

export interface EvalExperimentComparison {
  experiment_id: number
  dataset_id: number
  case_count: number
  variants: Record<ExperimentVariant, EvalVariantAggregate>
  delta_a_minus_b: Record<string, number | null>
  /** 恒为 evaluated=false：平台只给描述统计，不做显著性检验。 */
  significance: { evaluated: boolean; reason: string }
  disclaimer: string
}

export interface EvalExperiment {
  id: number
  organization_id: number
  dataset_id: number
  name: string
  config_a: EvalExperimentConfig
  config_b: EvalExperimentConfig
  status: ExperimentStatus
  comparison: EvalExperimentComparison | null
  error_code: string | null
  created_by: number | null
  started_at: string | null
  finished_at: string | null
  created_at: string | null
  updated_at: string | null
  run_count: number
}

export interface EvalExperimentDetail extends EvalExperiment {
  runs: EvalExperimentRun[]
}

export interface EvalExperimentList {
  items: EvalExperiment[]
  page: number
  page_size: number
  total: number
}

export interface EvalExperimentComparisonResponse {
  experiment: EvalExperiment
  comparison: EvalExperimentComparison
  no_statistical_claims: boolean
}

export interface EvalDatasetCreatePayload {
  name: string
  description?: string | null
  scope?: DatasetScope
}

export interface EvalDatasetUpdatePayload {
  name?: string
  description?: string | null
}

export interface EvalCaseCreatePayload {
  case_key?: string | null
  input: string
  expected_output?: string | null
  context?: unknown
  metadata?: unknown
  tags?: string[] | null
  source?: CaseSource
}

export type EvalCaseUpdatePayload = Partial<EvalCaseCreatePayload>

export interface EvalDatasetListParams {
  scope?: DatasetScope
  q?: string
  page?: number
  page_size?: number
}

export interface EvalCaseListParams {
  source?: CaseSource
  q?: string
  page?: number
  page_size?: number
}

export interface EvalDatasetImportPayload {
  format: ImportFormat
  content: string
  source?: CaseSource
}

export interface EvalDatasetFromSourcePayload {
  source: 'golden' | 'badcase' | 'online'
  source_ids?: string[]
  limit?: number
}

export interface EvalAnnotationListParams {
  dataset_id?: number | null
  status?: AnnotationStatus
  mine?: boolean
  page?: number
  page_size?: number
}

export interface EvalAnnotationClaimPayload {
  dataset_id?: number | null
  limit?: number
}

export interface EvalAnnotationCompletePayload {
  label: string
  score?: number | null
  notes?: string | null
}

export interface EvalAnnotationSkipPayload {
  notes?: string | null
}

export interface EvalSamplingSettingsPayload {
  enabled?: boolean
  sample_rate?: number
  condition?: EvalSamplingCondition | null
  max_per_day?: number
  retention_days?: number
  source?: SamplingSource
  target_dataset_id?: number | null
  regression_alert_enabled?: boolean
  regression_metric?: RegressionMetric
  regression_threshold?: number
  regression_min_samples?: number
  regression_window_hours?: number
  regression_baseline_hours?: number
}

export interface EvalSamplingDashboardParams {
  window_days?: number
  source?: SampleSource
  dataset_id?: number
}

export interface EvalSamplingDashboard {
  window: { days: number; since: string | null; until: string | null }
  filters: { source: SampleSource | null; dataset_id: number | null }
  sampling: {
    total: number
    discarded?: number
    by_source: Record<string, number>
    by_status: Record<string, number>
  }
  completion: {
    total: number
    completed: number
    completion_rate: number | null
    judged: number
    judged_rate: number | null
    failed: number
    skipped_budget: number
    unjudged: number
    labeled: number
    promoted: number
  }
  auto_scores: {
    count: number
    avg: number | null
    min: number | null
    max: number | null
    distribution: Record<string, number>
  }
  manual_scores: {
    count: number
    avg: number | null
    distribution: Record<string, number>
  }
  cost: { total_usd: number; by_source: Record<string, number> }
  judge: { by_status: Record<string, number>; by_model: Record<string, number> }
}

export interface EvalRegressionAlert {
  id: number
  organization_id: number
  metric: RegressionMetric
  source: SampleSource | null
  dataset_id: number | null
  window_start: string | null
  window_end: string | null
  baseline_start: string | null
  baseline_end: string | null
  current_value: number | null
  baseline_value: number | null
  drop_ratio: number | null
  threshold: number
  sample_count: number
  baseline_count: number
  status: string
  created_at: string | null
}

export interface EvalRegressionAlertList {
  items: EvalRegressionAlert[]
  total: number
}

export interface EvalRegressionCheckResult {
  status:
    | 'disabled'
    | 'insufficient_data'
    | 'no_baseline'
    | 'ok'
    | 'alerted'
    | 'deduped'
  alert_created?: boolean
  alert_id?: number
  metric?: RegressionMetric
  current?: number | null
  baseline?: number | null
  drop_ratio?: number | null
  threshold?: number
}

export interface EvalSampleJudgeResult {
  status: 'judged' | 'failed' | 'skipped_budget' | 'already_judged'
  sample: EvalOnlineSample
}

export interface EvalSampleListParams {
  status?: SampleStatus
  page?: number
  page_size?: number
}

export interface EvalPromoteSamplesPayload {
  dataset_id: number
  sample_ids: number[]
}

export interface EvalExperimentCreatePayload {
  name: string
  dataset_id: number
  config_a: EvalExperimentConfig
  config_b: EvalExperimentConfig
}

export interface EvalExperimentListParams {
  status?: ExperimentStatus
  page?: number
  page_size?: number
}

const SILENT_HEADERS = { headers: { 'X-Silent-Error': '1' } } as const

/**
 * live 实验可能逐条调用 LLM（每例最长 30s、最多 50 例 × 2 配置，并发 2），
 * 默认 30s 必然不够；不自动弹全局错误，由页面呈现运行状态。
 */
export const EVALUATION_EXPERIMENT_RUN_TIMEOUT_MS = 180_000

const pathId = (value: number | string): string => encodeURIComponent(String(value))

export const evaluationApi = {
  // ── 数据集 ──────────────────────────────────────────────────────────────
  listDatasets(params: EvalDatasetListParams = {}) {
    return request.get('/evaluation/datasets', { params })
  },
  createDataset(payload: EvalDatasetCreatePayload) {
    return request.post('/evaluation/datasets', payload, SILENT_HEADERS)
  },
  getDataset(datasetId: number) {
    return request.get(`/evaluation/datasets/${pathId(datasetId)}`)
  },
  updateDataset(datasetId: number, payload: EvalDatasetUpdatePayload) {
    return request.patch(`/evaluation/datasets/${pathId(datasetId)}`, payload, SILENT_HEADERS)
  },
  deleteDataset(datasetId: number) {
    return request.delete(`/evaluation/datasets/${pathId(datasetId)}`, SILENT_HEADERS)
  },

  // ── 数据集用例 ──────────────────────────────────────────────────────────
  listCases(datasetId: number, params: EvalCaseListParams = {}) {
    // 批次七十七：列表显式请求瘦身投影（省略 context/expected 正文）。
    return request.get(`/evaluation/datasets/${pathId(datasetId)}/cases`, {
      params: { ...params, view: 'lean' }
    })
  },
  createCase(datasetId: number, payload: EvalCaseCreatePayload) {
    return request.post(
      `/evaluation/datasets/${pathId(datasetId)}/cases`,
      payload,
      SILENT_HEADERS
    )
  },
  updateCase(datasetId: number, caseId: number, payload: EvalCaseUpdatePayload) {
    return request.patch(
      `/evaluation/datasets/${pathId(datasetId)}/cases/${pathId(caseId)}`,
      payload,
      SILENT_HEADERS
    )
  },
  deleteCase(datasetId: number, caseId: number) {
    return request.delete(
      `/evaluation/datasets/${pathId(datasetId)}/cases/${pathId(caseId)}`,
      SILENT_HEADERS
    )
  },
  importCases(datasetId: number, payload: EvalDatasetImportPayload) {
    return request.post(
      `/evaluation/datasets/${pathId(datasetId)}/import`,
      payload,
      SILENT_HEADERS
    )
  },
  exportDataset(datasetId: number, format: ImportFormat): Promise<AxiosResponse<Blob>> {
    return request.get<Blob>(`/evaluation/datasets/${pathId(datasetId)}/export`, {
      params: { format },
      responseType: 'blob'
    })
  },
  importFromSource(datasetId: number, payload: EvalDatasetFromSourcePayload) {
    return request.post(
      `/evaluation/datasets/${pathId(datasetId)}/import-source`,
      payload,
      SILENT_HEADERS
    )
  },
  enqueueDataset(datasetId: number) {
    return request.post(
      `/evaluation/datasets/${pathId(datasetId)}/queue`,
      null,
      SILENT_HEADERS
    )
  },

  // ── 标注队列 ────────────────────────────────────────────────────────────
  listAnnotations(params: EvalAnnotationListParams = {}) {
    return request.get('/evaluation/annotations', { params: { ...params, view: 'lean' } })
  },
  annotationStats(datasetId?: number | null) {
    return request.get('/evaluation/annotations/stats', {
      params: datasetId == null ? {} : { dataset_id: datasetId }
    })
  },
  claimAnnotations(payload: EvalAnnotationClaimPayload) {
    return request.post('/evaluation/annotations/claim', payload, SILENT_HEADERS)
  },
  completeAnnotation(annotationId: number, payload: EvalAnnotationCompletePayload) {
    return request.post(
      `/evaluation/annotations/${pathId(annotationId)}/complete`,
      payload,
      SILENT_HEADERS
    )
  },
  skipAnnotation(annotationId: number, payload: EvalAnnotationSkipPayload = {}) {
    return request.post(
      `/evaluation/annotations/${pathId(annotationId)}/skip`,
      payload,
      SILENT_HEADERS
    )
  },

  // ── 在线采样 ────────────────────────────────────────────────────────────
  getSamplingSettings() {
    return request.get('/evaluation/sampling/settings')
  },
  updateSamplingSettings(payload: EvalSamplingSettingsPayload) {
    return request.put('/evaluation/sampling/settings', payload, SILENT_HEADERS)
  },
  captureSample(payload: {
    source: SampleSource
    source_ref?: string | null
    payload: unknown
    force?: boolean
  }) {
    return request.post('/evaluation/sampling/capture', payload, SILENT_HEADERS)
  },
  listSamples(params: EvalSampleListParams = {}) {
    return request.get('/evaluation/sampling/samples', {
      params: { ...params, view: 'lean' }
    })
  },
  promoteSamples(payload: EvalPromoteSamplesPayload) {
    return request.post('/evaluation/sampling/promote', payload, SILENT_HEADERS)
  },
  getSamplingDashboard(params: EvalSamplingDashboardParams = {}) {
    return request.get('/evaluation/sampling/dashboard', { params })
  },
  judgeSample(sampleId: number, payload: { force?: boolean } = {}) {
    return request.post(
      `/evaluation/sampling/samples/${pathId(sampleId)}/judge`,
      payload,
      SILENT_HEADERS
    )
  },
  checkRegressionAlert(payload: { source?: SampleSource | null; dataset_id?: number | null } = {}) {
    return request.post('/evaluation/sampling/regression/check', payload, SILENT_HEADERS)
  },
  listRegressionAlerts(limit = 20) {
    return request.get('/evaluation/sampling/regression/alerts', { params: { limit } })
  },

  // ── 实验（A/B）──────────────────────────────────────────────────────────
  createExperiment(payload: EvalExperimentCreatePayload) {
    return request.post('/evaluation/experiments', payload, SILENT_HEADERS)
  },
  listExperiments(params: EvalExperimentListParams = {}) {
    return request.get('/evaluation/experiments', { params })
  },
  getExperiment(experimentId: number) {
    return request.get(`/evaluation/experiments/${pathId(experimentId)}`)
  },
  runExperiment(experimentId: number) {
    return request.post(
      `/evaluation/experiments/${pathId(experimentId)}/run`,
      null,
      { ...SILENT_HEADERS, timeout: EVALUATION_EXPERIMENT_RUN_TIMEOUT_MS }
    )
  },
  getExperimentComparison(experimentId: number) {
    return request.get(`/evaluation/experiments/${pathId(experimentId)}/comparison`)
  }
}
