// Agent 事件类型真源（单一 const + 派生类型）。
//
// issue #508：本数组与 backend/app/agent/events.py::EventType **逐字对齐**——
// 后端 Literal 新增/删除事件时这里必须同步（backend/tests/api/test_chat_stream.py
// 的静态契约用例会跨语言比对，漂移即红）。Chat 页不再消费 Agent 事件（深度分析
// 已迁至 /agent 工作台），但事件台账仍由 Agent 工作台（stores/agent.ts）消费；
// `frontend/src/views/chat/__tests__/chatEventCoverage.test.ts` 钉住
// 「EventType - Chat handlers」的剩余差异必须逐项有豁免理由。
export const AGENT_EVENT_TYPES = [
  'thinking',
  'plan_start',
  'plan_step',
  'plan_complete',
  'tool_call',
  'tool_result',
  'tool_error',
  'retry_hint',
  'reflection',
  'chunk',
  'done',
  'error',
  'execution_step_result',
  'run_report',
  'warning',
  'execution_context',
  // HITL（人在环）：执行器停在审批点 / 协作式取消收敛（见后端 approval.py）
  'approval_required',
  'run_cancelled',
  // A：运行中转向（见后端 steering.py）
  'steer_applied',
  // B：计划审批（plan_approval_mode=always）：planner 出计划后暂停，等人类决策
  // （plan_steps 携带结构化步骤——resume 流不回放 plan_step，卡片数据自足）。
  'plan_approval_required',
  // User Commands（issue #475）：命令通道事件三元组（见 backend/app/agent/events.py）。
  // 命令在进入 PER 之前执行，不创建模型轮次；command_result 的载荷在
  // command_name / command_data。
  'command_start',
  'command_result',
  'command_error',
  // Hooks（issue #474）：hook 失败不静默——超时/异常/非法决策以本事件外发。
  'hook_error',
  // Agent 工件（批次七）：工具显式产出被固化为版本化工件后外发；载荷在
  // artifactId / title / kind / version / sourceTool / origin / contentUrl。
  // 普通工具结果仍按 500 字符截断，只有显式工件载荷才发本事件。
  'artifact',
] as const

export type AgentEventType =
  | (typeof AGENT_EVENT_TYPES)[number]
  // steer_sent — **前端本地事件**（乐观落账，后端无此类型）：指导已提交成功。
  | 'steer_sent'

// Agent 工件（批次七）：类型真源在 types/artifact.ts；此处仅为其在事件载荷中的
// 引用再导出，避免两个文件各自维护一套字面量。
export type { ArtifactKind } from '@/types/artifact'

export type ThinkingType = 'reasoning' | 'planning' | 'evaluation' | 'correction'
// 六态真源：backend/app/agent/events.py:39-42（unavailable=评估服务不可用；
// unparsed=模型输出不含可用判定——两者都不是 pass（假成功），也不是 run 失败）
export type ReflectionResult = 'pass' | 'retry' | 'replan' | 'escalate' | 'unavailable' | 'unparsed'
export type PlanStepStatus = 'pending' | 'ready' | 'running' | 'completed' | 'failed' | 'skipped'

export interface AgentEvent {
  type: AgentEventType
  content: string
  // Tool
  tool_name?: string
  tool_args?: Record<string, any>
  tool_call_id?: string
  /** HITL：审批动作绑定——approval_required 事件携带的待审批参数指纹
   *  （backend approval.args_fingerprint）；审批应答时作为 approval_id 回传，
   *  防止"批准的是旧参数、执行的是新参数"的错配。 */
  args_hash?: string
  tool_duration_ms?: number
  // issue #206：代码执行类工具实际使用的沙箱（'ast' / 'docker'）
  sandbox?: 'ast' | 'docker'
  // Plan
  plan_id?: string
  plan_goal?: string
  plan_step_id?: string
  plan_progress?: number
  plan_step_status?: PlanStepStatus
  dependencies?: string[]
  tool_hint?: string
  // Plan 语义字段（issue #289 G7：后端 to_sse_dict 已发射，前端此前未声明；
  // 默认值分别为 low / auto_retry / None，非默认时才会出现在载荷里）
  parallel_group?: number | null
  risk_level?: string
  retry_strategy?: string
  fallback_tool?: string | null
  // Thinking
  thinking_type?: ThinkingType
  // Reflection
  reflection_result?: ReflectionResult
  // Error
  retry_attempt?: number
  retry_hint?: string
  /** 失败分类（后端 events.py 的 error_type；command_error 携带命令错误码） */
  error_type?: string
  /** 机器可读错误码（如 USER_LLM_REQUEST_FAILED）：前端据此本地化，非空才下发 */
  code?: string
  /** HITL：approval_required 的机器可读理由（agent.approval.reasons.* 词条），非空才下发 */
  reason_code?: string
  /** reason_code 的词条插值参数（tool/risk），非空才下发 */
  reason_params?: Record<string, string | number>
  // Meta
  iteration?: number
  timestamp?: number
  message_id?: string      // from done event for feedback
  final_answer?: string    // single_final/v1：成功 done 的权威正文（幂等覆盖）
  saved?: boolean          // done 事件：本轮会话落库是否成功（issue #301 批 D）
  task_id?: string         // 任务级 checkpoint 关联 id（HITL：取消/审批/恢复的钥匙）
  // HITL：done 事件如实盖章任务态（waiting_approval / cancelled 时出现）
  task_state?: AgentTaskState
  // B：plan_approval_required 的结构化步骤（[{id, description, dependencies, tool_hint}]）
  plan_steps?: PlanStepEdit[]
  // User Commands（#475）：command_* 事件的命令名与结构化结果（非空才由后端带出）
  command_name?: string
  command_data?: Record<string, any>
  // Agent 工件（批次七）：artifact 事件载荷（camelCase 投影，见后端 chat/agent
  // 两个 SSE 出口）；其余事件类型不带这些键。
  artifactId?: string
  title?: string
  kind?: string
  version?: number
  sourceTool?: string
  origin?: 'tool' | 'manual' | string
  created?: boolean
  contentUrl?: string
}

// ── HITL（人在环）─────────────────────────────────────────────────────────

export type AgentTaskState =
  | 'pending'
  | 'running'
  | 'waiting_tool'
  | 'waiting_approval'
  | 'waiting_plan_approval'
  | 'waiting_human'
  | 'failed'
  | 'completed'
  | 'abandoned'
  | 'cancelled'
  | 'rejected'
  /** 历史会话 fork 克隆任务的存量终态（backend TaskStatus.PAUSED；
   *  "非运行中的可恢复起点"，issue #499 起新克隆直接落 PENDING）。 */
  | 'paused'

/** 待审批请求（GET /tasks/{id} 的 data.approval；approval_required 事件同形）。 */
export interface PendingApproval {
  tool_name: string
  tool_args?: Record<string, any>
  tool_call_id?: string
  args_hash?: string
  risk_level?: string
  reason?: string
  /** 机器可读理由（i18n）：前端按 agent.approval.reasons.* 渲染；未知/缺失回退 reason 原文 */
  reason_code?: string
  reason_params?: Record<string, string | number>
  step_id?: string
  plan_id?: string
  requested_at?: number
  expires_at?: number | null
  more_pending?: number
}

// ── B：计划审批 ──────────────────────────────────────────────────────────

/** 待审批计划的结构化步骤（plan_approval_required 事件 / GET 状态视图同形）。 */
export interface PlanStepEdit {
  id: string
  description: string
  dependencies: string[]
  tool_hint: string | null
}

/** 待审批计划（GET /tasks/{id} 的 data.plan_approval）。 */
export interface PendingPlanApproval {
  plan_id: string
  goal: string
  steps: PlanStepEdit[]
  requested_at?: number
}

/** 计划审批应答（POST /agent/tasks/{id}/plan-approval）。 */
export interface PlanApprovalDecisionInput {
  decision: 'approve' | 'edit' | 'reject'
  /** 动作绑定：待审批计划 id（plan_approval_required 事件的 plan_id）。
   *  后端据此拒绝过期/错配的决策（TASK_APPROVAL_STALE）。 */
  plan_id?: string
  /** edit：整体替换计划的步骤列表（白名单字段；非法输入后端 422）。 */
  edited_steps?: PlanStepEdit[]
  /** reject：拒绝理由（透传为重规划反馈）。 */
  note?: string
}

/** 任务状态视图（GET /agent/tasks/{id}）。 */
export interface AgentTaskView {
  task_id: string
  state: AgentTaskState
  is_recoverable: boolean
  progress: number
  completed_steps: number
  total_steps: number | null
  current_step_id: string | null
  last_error: string | null
  last_error_type: string | null
  query: string
  approval?: PendingApproval
  approval_expired?: boolean
  plan_approval?: PendingPlanApproval
  /** 是否有可回放数据（后端按 Redis → 本地文件如实判定，绝无虚标）。 */
  has_replay?: boolean
}

/** 任务列表项（GET /agent/tasks）：状态视图 + 有回放可看标记。 */
export interface AgentTaskListItem extends AgentTaskView {
  has_replay: boolean
  created_at: string
  updated_at: string
}

// ── 回放（GET /agent/tasks/{id}/replay）──────────────────────────────────
// 字段与执行写侧 ExecutionContext.to_dict() 逐字对齐（后端 format_timeline
// 契约；禁止在这里改名/换口径）。

export interface ReplayStep {
  step_id: string
  description: string
  tool_used: string | null
  status: string // completed / failed / skipped / pending / running
  result_summary: string | null
  error: string | null
  duration_ms: number
  tokens_used: number
}

export interface ReplayFinding {
  source_step: string
  content: string
  source_tool: string | null
  confidence: string
}

export interface ReplayDecision {
  phase: string
  action: string
  reasoning: string
  triggered_by: string | null
}

export interface ReplayTimeline {
  task_id: string
  query: string
  goal: string
  plan_summary: string
  steps_completed: number
  steps: ReplayStep[]
  findings: ReplayFinding[]
  decisions: ReplayDecision[]
  failures: string[]
  duration_ms: number
  total_tokens: number
  progress: number
  start_time: number
}

/** 审批应答（POST /agent/tasks/{id}/approval）。 */
export interface ApprovalDecisionInput {
  decision: 'approve' | 'deny'
  /** 动作绑定：待审批调用的参数指纹（approval_required 事件的 args_hash）。
   *  后端据此拒绝过期/错配的决策（TASK_APPROVAL_STALE）。 */
  approval_id?: string
  /** 改指令续跑（仅 approve）：批准时附加的人工指导，注入后续步骤提示词。 */
  modified_instruction?: string
  /** 备注（拒绝理由等）。 */
  note?: string
}

export interface StoredTextEvidence {
  content: string
  original_length: number
  stored_length: number
  truncated: boolean
}

export interface SourceEvidence {
  /** tool_call_id#原始 sources.index；跨 tool call 不重新赋 rank */
  key: string
  index: number
  content: string
}

export interface ToolCallEvidence {
  schema: 'docmind.tool_evidence/v1' | string
  step_id: string
  attempt: number
  tool_call_id: string
  tool: string
  status: string
  error?: { code: string; message: string } | null
  content: string
  original_length: number
  stored_length: number
  truncated: boolean
  sources: Array<Record<string, any>>
  evidence: SourceEvidence[]
}

export interface ExecutionStepResultPayload {
  schema?: string
  step_id: string
  description?: string
  status?: PlanStepStatus
  result?: string | null
  error?: unknown
  error_context?: unknown
  tool_hint?: string | null
  attempt?: number
  retry_count?: number
  evidence_schema?: string
  local_synthesis?: StoredTextEvidence
  evidence?: ToolCallEvidence[]
  legacy_chunk_normalized?: boolean
}

export interface PlanStep {
  id: string
  description: string
  dependencies: string[]
  tool_hint: string | null
  status: PlanStepStatus
  result?: string
  error_context?: string
  retry_count: number
  evidence?: ToolCallEvidence[]
  local_synthesis?: StoredTextEvidence | null
  evidence_schema?: string
  // 计划语义字段（issue #289 G7：由 plan_step 事件落账，PlanTree 按非默认值出徽标）
  parallel_group?: number | null
  risk_level?: string
  retry_strategy?: string
  fallback_tool?: string | null
}

export interface Plan {
  id: string
  goal: string
  reasoning: string
  steps: PlanStep[]
  completed_steps: number
  failed_steps: number
  total_steps: number
  progress: number
  is_complete: boolean
}

/** HITL 审批模式（与 backend/app/agent/approval.py:46 ApprovalMode 同源）。 */
export type ApprovalMode = 'never' | 'risky' | 'always'

export interface AgentConfig {
  model: string
  temperature: number
  max_tokens: number
  enable_planning: boolean
  enable_reflection: boolean
  enable_tools: boolean
  enable_memory: boolean
  enable_thinking: boolean
  personality: 'precise' | 'creative' | 'balanced'
  disabled_tools: string[]
  system_prompt_override?: string
  max_plan_steps: number
  max_retries_per_step: number
  /** HITL 审批模式：never=不审批 / risky=高危工具需审批（后端默认）/ always=全部审批 */
  approval_mode: ApprovalMode
}

export interface AgentConfigCapabilities {
  terminal_enabled: boolean
  enforced_disabled_tools: string[]
}

export interface ToolInfo {
  name: string
  description: string
  tags: string[]
  parameters: Record<string, any>
  requires_auth: boolean
  disabled_by_default: boolean
  /** 服务端强制禁用（高危工具）：客户端无法解除，UI 必须禁用开关。 */
  config_disabled?: boolean
  /** 运行时按条件启用（如终端需服务端开关）：开启开关也不保证可用。 */
  gated_by_predicate?: boolean
}

export interface SkillInfo {
  id: string
  name: string
  description: string
  success_rate: number
  trigger_patterns: string[]
  tool_sequence: Array<{ tool_name: string; description: string }>
}

export interface AgentSession {
  id: string
  title: string
  message_count: number
  created_at: string
  updated_at: string
  // issue #476：谱系字段（列表/详情同一口径；老后端缺省时按 undefined 处理）
  parent_session_id?: string | null
  root_session_id?: string | null
  fork_point_message_id?: string | null
  fork_reason?: string | null
  is_fork?: boolean
  is_seeded?: boolean
}

export interface AgentMessage {
  id: string
  content: string
  message_type: string
  created_at: string
  meta?: any
}

export interface AgentSessionDetail extends AgentSession {
  messages: AgentMessage[]
  config: AgentConfig | null
}

// Frontend message model for the chat area
export interface AgentChatMessage {
  role: 'user' | 'assistant'
  content: string
  events: AgentEvent[]
  loading: boolean
  currentTool: string
  thinkingText: string
  planSteps: PlanStep[]
  planId: string
  progress: number
  messageId?: string       // for feedback
  runReport?: string       // 运行报告文本（run_report 事件；issue #242 收尾补接）
  executionContext?: Record<string, any>  // 运行上下文（execution_context 事件，含 total_tokens）
  feedback?: number        // 1=thumbs_up, -1=thumbs_down, 0=none
  feedbackNote?: string
  /** 体验第四波 @引用：用户消息携带的引用文档（渲染 chips 供回溯） */
  references?: ReferencedDoc[]
  /** 体验第四波 计时：本轮运行开始/终态时间戳（毫秒）——RunStats 数据源 */
  startedAt?: number
  endedAt?: number
  /** issue #476：服务端消息 id（历史加载/落库回执）——「从此处分叉」的边界标识 */
  serverMessageId?: string
  /** 客户端断流/连接异常占位态（不进入 sessionless 多轮 history） */
  clientTerminal?: 'stopped' | 'error'
  /** User Commands（#475）：本条 assistant 消息承载命令事件（忽略 chunk 兼容回显） */
  isCommand?: boolean
}

/** 用户 @ 引用的知识库文档（id 上送后端 referenced_document_ids）。 */
export interface ReferencedDoc {
  id: string
  title: string
}
