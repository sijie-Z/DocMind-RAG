import request from '@/utils/request'
import { getToken } from '@/utils/auth'
import { quotaMessageKey } from '@/utils/quotaI18n'
import i18n from '@/locales'

const t = (key: string, params: Record<string, string | number> = {}): string =>
  (i18n.global.t as (k: string, p?: Record<string, string | number>) => string)(key, params)

/** 配额重置时间：ISO → 本地可读；坏值原样保留。 */
const formatQuotaResetAt = (value: unknown): string => {
  if (typeof value !== 'string' || !value) return '-'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

// 工作流节点类型
export interface WorkflowNodeData {
  label: string
  type: string
  config?: Record<string, unknown>
  [key: string]: unknown
}

export interface WorkflowNode {
  id: string
  type: string
  position: { x: number; y: number }
  data: WorkflowNodeData
}

export interface WorkflowEdge {
  id: string
  source: string
  target: string
  sourceHandle?: string
  targetHandle?: string
  label?: string
  animated?: boolean
  markerEnd?: string | { type: string; color?: string }
  /** Vue Flow 渲染类型（smoothstep/default…），与执行语义无关。 */
  type?: string
  /** 批次七十一：显式执行边类型 normal/condition/parallel/error；缺省按源节点推导。 */
  edgeType?: 'normal' | 'condition' | 'parallel' | 'error'
}

export interface WorkflowConfig {
  nodes: WorkflowNode[]
  edges: WorkflowEdge[]
}

export interface Workflow {
  id: number
  name: string
  description?: string
  flow_data?: WorkflowConfig
  engine_type?: string
  is_active: boolean
  created_at: string
  updated_at: string
  // 批次五十一：版本指针（创建/保存/详情响应返回）
  current_version_id?: number | null
  current_version_number?: number | null
  published_version_id?: number | null
  published_version_number?: number | null
}

export interface WorkflowVersionSummary {
  id: number
  workflow_id: number
  version_number: number
  name: string
  description?: string | null
  created_by?: number | null
  created_at: string
  published_at?: string | null
  is_current: boolean
  is_published: boolean
}

export interface WorkflowVersionDetail extends WorkflowVersionSummary {
  flow_data?: WorkflowConfig | null
}

export interface WorkflowDiffNode {
  id: string
  type?: string | null
  fields?: string[]
  data_keys?: string[]
}

export interface WorkflowDiffEdge {
  id: string
  source?: string | null
  target?: string | null
  fields?: string[]
}

export interface WorkflowDiffConfigChange {
  field: string
  before: unknown
  after: unknown
}

export interface WorkflowVersionDiff {
  from: WorkflowVersionSummary
  to: WorkflowVersionSummary
  name_changed: boolean
  description_changed: boolean
  nodes: {
    added: WorkflowDiffNode[]
    removed: WorkflowDiffNode[]
    modified: WorkflowDiffNode[]
  }
  edges: {
    added: WorkflowDiffEdge[]
    removed: WorkflowDiffEdge[]
    modified: WorkflowDiffEdge[]
  }
  config: {
    changed: WorkflowDiffConfigChange[]
  }
  summary: {
    nodes_added: number
    nodes_removed: number
    nodes_modified: number
    edges_added: number
    edges_removed: number
    edges_modified: number
    config_changed: number
  }
  truncated: boolean
}

export interface NodeDefinition {
  id: number
  node_type: string
  name: string
  category: string
  description?: string
  default_config?: Record<string, unknown>
  input_schema?: Record<string, unknown>
  output_schema?: Record<string, unknown>
  icon?: string
}

export interface NodeResultItem {
  node_id: string
  node_type: string
  node_name?: string
  // 引擎成功态为 "completed"（ExecutionStatus，workflow_engine.py:37-42）；
  // 旧类型声明 'success' 属词表漂移（B10/C2）
  status: 'pending' | 'running' | 'completed' | 'failed'
  input?: unknown
  output?: unknown
  error?: string
  started_at?: string | null
  completed_at?: string | null
  // 引擎字段名为 duration（毫秒）（schemas/workflow.py:84-86）；旧声明 duration_ms 为死键
  duration?: number | null
  // 批次七十一：循环/恢复场景下的尝试序号（从 1 开始）。
  attempt?: number
}

export interface ExecutionSummary {
  id: number
  workflow_id: number
  // 批次五十一：执行绑定版本；迁移前历史执行为 null（前端显示「未知版本」）。
  workflow_version_id?: number | null
  version_number?: number | null
  status: string
  error_message?: string | null
  started_at?: string | null
  completed_at?: string | null
  created_at: string
  parent_execution_id?: number | null
}

/** 批次七十一：暂停中的执行（HITL 待审批）。 */
export interface PausedExecution {
  id: number
  workflow_id: number
  workflow_name?: string | null
  status: string
  approval_node_id?: string | null
  pause_reason?: string | null
  expires_at?: string | null
  resume_token?: string | null
  started_at?: string | null
  created_at?: string | null
}

/**
 * 执行结果（流式 complete / 非流式响应）。
 * 批次七十一：HITL 暂停时 status="paused" + pause/resume_token；取消时
 * status="cancelled"。success=false 仍表示节点失败。
 */
export interface ExecutionResult {
  execution_id: number
  status: string
  success?: boolean
  paused?: boolean
  pause?: { node_id?: string; reason?: string; expires_at?: string | null } | null
  resume_token?: string | null
  output?: Record<string, unknown>
  node_results?: NodeResultItem[]
  error?: string
}

// API 函数
/** E14/D1：页面自理错误时的静默请求选项（拦截器不再弹全局 toast）。 */
export interface SilentRequestOptions {
  silent?: boolean
}

const SILENT_HEADERS = { headers: { 'X-Silent-Error': '1' } } as const

export const getWorkflows = async (params?: { skip?: number; limit?: number }, options?: SilentRequestOptions) => {
  return request.get('/workflows/', { params, ...(options?.silent ? SILENT_HEADERS : {}) })
}

export const getWorkflow = async (id: number, options?: SilentRequestOptions) => {
  return request.get(`/workflows/${id}`, options?.silent ? SILENT_HEADERS : undefined)
}

export const createWorkflow = async (
  data: { name: string; description?: string; flow_data?: WorkflowConfig },
  options?: SilentRequestOptions,
) => {
  return request.post('/workflows/', data, options?.silent ? SILENT_HEADERS : undefined)
}

export const updateWorkflow = async (id: number, data: Partial<Workflow>) => {
  return request.put(`/workflows/${id}`, data)
}

export const deleteWorkflow = async (id: number, options?: SilentRequestOptions) => {
  return request.delete(`/workflows/${id}`, options?.silent ? SILENT_HEADERS : undefined)
}

export const executeWorkflow = async (id: number, inputData?: Record<string, unknown>) => {
  // 契约对齐（B8/B9，workflow.py:197-220）：
  //  - stream 是 **query** 参数（旧实现塞进 body → 后端不认 → 默认 True 走 SSE 分支，
  //    响应体是事件流 → 走 JSON 解包路径时业务体恒 undefined，面板静默假「执行完成」）；
  //  - 请求体本身就是 input_data（端点 `input_data = body`，引擎读 input["text"]；
  //    旧实现包成 {workflow_id, input_data, stream} → input["text"] 恒空）。
  return request.post(`/workflows/${id}/execute`, inputData ?? {}, { params: { stream: false } })
}

// ── 流式执行（issue #289 修复）────────────────────────────────────────────
// 修复前的实现有三重断点：
//   1. `new EventSource(url)` 发的是 GET，而 `/{id}/execute` 是 POST 路由
//      （backend/app/api/v1/endpoints/workflow.py:197），根本打不通；
//   2. EventSource 无法携带 Authorization 头，而端点依赖 get_current_user
//      （Bearer 认证）——即便路由匹配也会 401；
//   3. `EventSource.onmessage` 只接收**无** `event:` 名的消息，而该端点全部
//      是命名事件（workflow_start/node_start/node_complete/node_error/
//      workflow_complete/complete/error/done/heartbeat）——一个都到不了回调。
// 现改为 fetch + ReadableStream（与 utils/sseService.ts 的既有 fetch-SSE 模式
// 对齐）：POST JSON body（端点直接以 body 为 input_data），Bearer 走请求头，
// 命名事件经纯函数解析器逐帧派发 onEvent(eventName, data)。

export interface WorkflowSSEFrame {
  event: string
  data: unknown
}

/**
 * SSE 文本帧解析器（纯函数工厂，便于单测）：把 fetch ReadableStream 的文本块
 * 切分成 { event, data } 帧。与 sseService 的内联解析同构（buffer 按行处理、
 * `event:` 行命名、`data:` 行解析并派发；后端始终单行 data + `\n\n` 收帧，
 * 故不做 SSE 规范的多行 data 拼接）。坏 JSON 帧跳过（同 sseService 策略）。
 */
export function createWorkflowSSEFrameParser() {
  let buffer = ''
  let currentEvent = 'message'

  return {
    push(chunk: string): WorkflowSSEFrame[] {
      buffer += chunk
      const lines = buffer.split('\n')
      buffer = lines.pop() || ''
      const frames: WorkflowSSEFrame[] = []
      for (const rawLine of lines) {
        const line = rawLine.endsWith('\r') ? rawLine.slice(0, -1) : rawLine
        if (line.startsWith('event:')) {
          currentEvent = line.slice(6).trim()
          continue
        }
        if (line.startsWith('data:')) {
          const jsonStr = line.slice(5).trim()
          if (!jsonStr) continue
          try {
            frames.push({ event: currentEvent, data: JSON.parse(jsonStr) })
          } catch {
            // 坏帧跳过（与 sseService post() 的 catch 同策略）
          }
          currentEvent = 'message'
        }
      }
      return frames
    },
  }
}

export const executeWorkflowStream = (
  id: number,
  inputData: Record<string, unknown>,
  onEvent: (_event: string, _data: ExecutionResult | NodeResultItem | Record<string, unknown>) => void,
  onClose?: () => void,
) => {
  const abortController = new AbortController()
  const parser = createWorkflowSSEFrameParser()

  const run = async () => {
    try {
      // token 解析口径与 sseService.post 一致
      const token = (localStorage.getItem('docmind_token') || localStorage.getItem('paicongming_token') || getToken())?.replace(/"/g, '')
      const response = await fetch(`/api/v1/workflows/${id}/execute?stream=true`, {
        method: 'POST',
        headers: {
          'Accept': 'text/event-stream',
          'Content-Type': 'application/json',
          ...(token ? { 'Authorization': `Bearer ${token}` } : {}),
        },
        body: JSON.stringify(inputData),
        signal: abortController.signal,
      })

      if (!response.ok) {
        // 批次十四：429 配额用尽不是普通 HTTP 错误——解析后端 error_code/detail，
        // 给编辑器调试面板与聊天同源的四语配额文案。
        if (response.status === 429 && typeof response.json === 'function') {
          let body: Record<string, unknown> | null = null
          try {
            body = (await response.json()) as Record<string, unknown>
          } catch {
            body = null
          }
          if (
            body?.error_code === 'ORG_TOKEN_QUOTA_EXCEEDED' ||
            body?.error_code === 'ORG_COST_QUOTA_EXCEEDED'
          ) {
            const rawDetail = body.detail
            const detail =
              rawDetail && typeof rawDetail === 'object'
                ? (rawDetail as Record<string, unknown>)
                : {}
            onEvent('error', {
              error: t(quotaMessageKey(body.error_code, rawDetail), {
                used: Number(detail.used ?? 0),
                quota: Number(detail.quota ?? 0),
                resetAt: formatQuotaResetAt(detail.reset_at),
              }),
              error_code: body.error_code,
              detail,
            })
            return
          }
        }
        onEvent('error', { error: `HTTP ${response.status}` })
        return
      }

      const reader = response.body?.getReader()
      if (!reader) {
        onEvent('error', { error: '响应体不可读（环境不支持流式读取）' })
        return
      }

      const decoder = new TextDecoder()
      for (;;) {
        if (abortController.signal.aborted) { reader.cancel(); break }
        const { done, value } = await reader.read()
        if (done) break
        for (const frame of parser.push(decoder.decode(value, { stream: true }))) {
          onEvent(frame.event, frame.data as ExecutionResult | NodeResultItem)
        }
      }
    } catch {
      // abort 或网络异常：静默结束（未识别帧交 onEvent 语义处理；
      // 业务级失败由后端以 `event: error` 帧下发，经 onEvent 派发）
    } finally {
      // 流关闭统一出口：正常结束、abort、网络异常三条路径都收敛到这里。
      // 消费方（编辑器调试面板）用它收尾执行态，防 executing 悬挂。
      onClose?.()
    }
  }

  void run()

  return () => abortController.abort()
}

export const getNodeDefinitions = async () => {
  return request.get('/workflows/nodes/definitions')
}

export const getExecution = async (executionId: number) => {
  return request.get(`/workflows/executions/${executionId}`)
}

/** 执行历史列表（按工作流过滤；只返回当前用户可见工作流的记录）。 */
export const getExecutions = async (params: {
  workflow_id?: number
  skip?: number
  limit?: number
} = {}) => {
  return request.get('/workflows/executions', { params })
}

// ── HITL / 暂停恢复（批次七十一）──────────────────────────────────────────

/** 暂停中的执行列表（待审批；过期项由后端收口为 timed_out）。 */
export const getPausedExecutions = async (
  params: { workflow_id?: number; limit?: number } = {},
  options?: SilentRequestOptions,
) => {
  return request.get('/workflows/executions/paused', {
    params,
    ...(options?.silent ? SILENT_HEADERS : {}),
  })
}

/** 恢复暂停执行：approve 继续 / reject 拒绝（终态）。 */
export const resumeWorkflowExecution = async (
  executionId: number,
  body: { decision: 'approve' | 'reject'; comment?: string; resume_token: string },
) => {
  return request.post(`/workflows/executions/${executionId}/resume`, body)
}

/** 拒绝暂停执行（便捷入口；reason 进入执行记录 error_message 与审计）。 */
export const rejectWorkflowExecution = async (
  executionId: number,
  body: { reason?: string; resume_token: string },
) => {
  return request.post(`/workflows/executions/${executionId}/reject`, body)
}

/** 取消执行（pending/running/paused → cancelled，清理暂停令牌与检查点）。 */
export const cancelWorkflowExecution = async (executionId: number) => {
  return request.post(`/workflows/executions/${executionId}/cancel`)
}

/** 严格图校验（入口/终点/可达/环/边类型）；不运行工作流。 */
export const validateWorkflow = async (workflowId: number, options?: SilentRequestOptions) => {
  return request.post(
    `/workflows/${workflowId}/validate`,
    {},
    options?.silent ? SILENT_HEADERS : undefined,
  )
}

// ── 版本（批次五十一）──────────────────────────────────────────────────

/** 版本历史（只读；按 version_number 倒序分页，项不含 flow_data）。 */
export const getWorkflowVersions = async (
  workflowId: number,
  params: { skip?: number; limit?: number } = {},
  options?: SilentRequestOptions,
) => {
  return request.get(`/workflows/${workflowId}/versions`, {
    params,
    ...(options?.silent ? SILENT_HEADERS : {}),
  })
}

/** 版本详情（含不可变 flow_data 快照）。 */
export const getWorkflowVersion = async (
  workflowId: number,
  versionNumber: number,
  options?: SilentRequestOptions,
) => {
  return request.get(
    `/workflows/${workflowId}/versions/${versionNumber}`,
    options?.silent ? SILENT_HEADERS : undefined,
  )
}

/** 结构化 diff（节点/边增删改；响应大小由后端有界裁剪）。 */
export const diffWorkflowVersions = async (
  workflowId: number,
  fromVersion: number,
  toVersion: number,
  options?: SilentRequestOptions,
) => {
  return request.get(`/workflows/${workflowId}/versions/diff`, {
    params: { from: fromVersion, to: toVersion },
    ...(options?.silent ? SILENT_HEADERS : {}),
  })
}

/** 显式发布指定版本（组织管理员 / organization:update）。 */
export const publishWorkflowVersion = async (workflowId: number, versionNumber: number) => {
  return request.post(`/workflows/${workflowId}/publish`, { version_number: versionNumber })
}

/** 回滚到指定版本：后端复制旧快照为新版本（历史不改写）。 */
export const rollbackWorkflow = async (workflowId: number, versionNumber: number) => {
  return request.post(`/workflows/${workflowId}/rollback`, { version_number: versionNumber })
}
