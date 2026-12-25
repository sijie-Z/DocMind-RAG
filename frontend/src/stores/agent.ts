import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import type {
  AgentConfig,
  AgentChatMessage,
  AgentEvent,
  AgentSession,
  AgentTaskState,
  PendingApproval,
  PendingPlanApproval,
  PlanStep,
  ToolInfo,
} from '@/types/agent'
import { applyExecutionStepResult, applyPlanStepUpdate, buildPlanStep } from '@/utils/agentPlan'

/** 持久化"最近一次运行的 task_id"：刷新/重连后回到审批现场的钥匙。 */
const LAST_TASK_KEY = 'docmind.agent.lastTaskId'

function createDefaultConfig(): AgentConfig {
  return {
    model: 'deepseek-v4-flash',
    temperature: 0.1,
    max_tokens: 4096,
    enable_planning: true,
    enable_reflection: true,
    enable_tools: true,
    enable_memory: true,
    enable_thinking: true,
    personality: 'balanced',
    disabled_tools: ['execute_python', 'execute_sql'],
    max_plan_steps: 10,
    max_retries_per_step: 3,
    // HITL：与后端 AgentConfig 默认一致（backend/app/agent/config.py:204）
    approval_mode: 'risky',
  }
}

export const useAgentStore = defineStore('agent', () => {
  // ── Config ──
  const config = ref<AgentConfig>(createDefaultConfig())
  // 身份/组织上下文代次：异步消费者捕获代次，reset 后的旧回写一律丢弃。
  const identityEpoch = ref(0)

  // ── Sessions ──
  const sessions = ref<AgentSession[]>([])
  const currentSessionId = ref<string | null>(null)

  // ── Runtime state ──
  const messages = ref<AgentChatMessage[]>([])
  const isLoading = ref(false)
  const isThinking = ref(false)
  const currentToolName = ref('')
  const planSteps = ref<PlanStep[]>([])
  const planId = ref('')
  const overallProgress = ref(0)
  const tools = ref<ToolInfo[]>([])
  const expandedEvents = ref<Set<string>>(new Set())

  // ── HITL（人在环）：当前任务 / 任务态 / 待审批请求 ──
  const taskId = ref<string | null>(null)
  // 服务端能力（GET /agent/config capabilities）：终端关闭时不展示入口
  const terminalEnabled = ref(false)
  const enforcedDisabledTools = ref<string[]>([])
  // 'idle' 仅是前端占位；其余与后端 TaskStatus 对齐（'failed' 由错误分支落）
  const taskState = ref<'idle' | AgentTaskState>('idle')
  const pendingApproval = ref<PendingApproval | null>(null)
  // B：待审批计划（plan_approval_mode=always 的暂停现场）
  const pendingPlanApproval = ref<PendingPlanApproval | null>(null)
  // 批次七：工件刷新键——每次收到 artifact 事件递增，右栏 watcher 据此重拉
  // /artifacts 列表（SSE 事件对象与组件解耦；切换会话时页面对比作用域即可）。
  const artifactRefreshKey = ref(0)

  // ── Computed ──
  const toolCount = computed(() => tools.value.length)
  // 诚实计数：只把「当前确实可用」的工具算作启用——
  // 服务端强制禁用（config_disabled / capabilities.enforced_disabled_tools）、
  // 按条件生效（gated_by_predicate）、默认关闭（disabled_by_default）都不算。
  const enabledToolCount = computed(() =>
    tools.value.filter(
      (t) =>
        !config.value.disabled_tools.includes(t.name) &&
        t.config_disabled !== true &&
        !enforcedDisabledTools.value.includes(t.name) &&
        t.gated_by_predicate !== true &&
        t.disabled_by_default !== true,
    ).length,
  )
  const hasSessions = computed(() => sessions.value.length > 0)
  const currentSession = computed(() =>
    sessions.value.find((s) => s.id === currentSessionId.value),
  )

  // ── Actions ──

  function addMessage(msg: AgentChatMessage) {
    messages.value.push(msg)
  }

  function updateLastAssistant(updater: (msg: AgentChatMessage) => void) {
    const last = [...messages.value].reverse().find((m) => m.role === 'assistant')
    if (last) updater(last)
  }

  function isIdentityEpochCurrent(epoch: number) {
    return epoch === identityEpoch.value
  }

  function processEvent(event: AgentEvent, epoch = identityEpoch.value) {
    // SSE 回调必须携带启动时的代次；reset 后晚到的旧事件不能复活旧身份数据。
    if (!isIdentityEpochCurrent(epoch)) return
    // HITL：任何携带 task_id 的事件都是取消/审批/恢复的钥匙，实时落账
    if (event.task_id) {
      setTaskId(event.task_id)
    }
    switch (event.type) {
      case 'thinking':
        isThinking.value = true
        updateLastAssistant((msg) => {
          if (event.thinking_type === 'correction') {
            msg.thinkingText += '\n' + event.content
          } else {
            msg.thinkingText += event.content
          }
          // issue #289 G1：此前 thinking 从不进 msg.events，视图
          // getLastThinkingType() 过滤恒空 → ThinkingStream 的思考类型标签
          // 恒为 reasoning。落进事件列表后「规划中/评估中/纠正中」标签才可区分；
          // 该事件同时携带 plan_step_status（G6）与 retry_attempt（G3）。
          msg.events.push(event)
        })
        applyPlanStepUpdate(planSteps.value, event)
        break

      case 'plan_start':
        planId.value = event.plan_id || ''
        planSteps.value = []
        updateLastAssistant((msg) => {
          msg.planId = event.plan_id || ''
          msg.planSteps = []
        })
        break

      case 'plan_step': {
        // issue #289 G7：plan_step 事件实际携带 parallel_group/risk_level/
        // retry_strategy/fallback_tool（planner 发射、to_sse_dict 按非默认值带出），
        // 统一经 buildPlanStep 落账，PlanTree 才能展示这些语义徽标。
        const step = buildPlanStep(event)
        if (step) {
          planSteps.value.push(step)
          updateLastAssistant((msg) => {
            msg.planSteps = [...planSteps.value]
          })
        }
        break
      }

      case 'plan_complete':
        isThinking.value = false
        break

      case 'tool_call':
        currentToolName.value = event.tool_name || ''
        updateLastAssistant((msg) => {
          msg.currentTool = event.tool_name || ''
          msg.events.push(event)
        })
        // Update plan step status
        applyPlanStepUpdate(planSteps.value, event)
        break

      case 'tool_result':
        currentToolName.value = ''
        updateLastAssistant((msg) => {
          msg.currentTool = ''
          msg.events.push(event)
        })
        applyPlanStepUpdate(planSteps.value, event)
        if (event.plan_progress !== undefined) {
          overallProgress.value = event.plan_progress
        }
        break

      case 'tool_error':
        currentToolName.value = ''
        updateLastAssistant((msg) => {
          msg.currentTool = ''
          msg.events.push(event)
        })
        applyPlanStepUpdate(planSteps.value, event)
        break

      case 'execution_step_result':
        // 局部综合只进入诊断时间线与 PlanStep；绝不拼进 assistant 正文或思考。
        updateLastAssistant((msg) => {
          msg.events.push(event)
        })
        applyExecutionStepResult(planSteps.value, event)
        updateLastAssistant((msg) => {
          msg.planSteps = [...planSteps.value]
        })
        break

      case 'reflection':
        updateLastAssistant((msg) => {
          msg.events.push(event)
        })
        overallProgress.value = 1.0
        break

      case 'retry_hint':
        // issue #250 第 6 条：后端（executor）在 reset_transport / refresh_auth
        // 重试意图时发射该事件，此前 store 无 case —— "发而无收"，重试原因在
        // UI 里不可见（与 #242 的 run_report 同款处置）。落进事件列表。
        updateLastAssistant((msg) => {
          msg.events.push(event)
        })
        // issue #289 G3：retry_hint 携带 plan_step_id + retry_attempt，
        // 把重试次数归约进对应 PlanStep（PlanTree「重试 N 次」徽标的数据源）。
        applyPlanStepUpdate(planSteps.value, event)
        break

      case 'warning':
        // issue #301 批 D（#22）：后端在「回答已生成、但会话落库失败」时发射该
        // 事件（此前落库失败完全静默，用户刷新后本轮问答凭空消失）。store 若
        // 无 case 会再次把唯一可见的失败信号丢掉 —— 落进事件列表。
        updateLastAssistant((msg) => {
          msg.events.push(event)
        })
        break

      case 'chunk':
        updateLastAssistant((msg) => {
          // issue #475：命令消息不吸收 chunk——后端为兼容旧 UI 会在
          // command_result 后再发一条同内容 chunk（agent.py 兼容层），
          // 若照常拼接，命令结果会在卡片与正文里重复出现。
          if (msg.isCommand) return
          msg.content += event.content
        })
        break

      // ── User Commands（issue #475）────────────────────────────────────
      // 命令事件由后端在进入 PER 之前发出（/agent、/chat 同源）；结构化载荷
      // 复用既有事件信封（content / command_name / command_data），不另造协议。
      case 'command_start':
        updateLastAssistant((msg) => {
          msg.isCommand = true
          msg.events.push(event)
        })
        break

      case 'command_result':
        updateLastAssistant((msg) => {
          msg.isCommand = true
          msg.events.push(event)
          msg.loading = false
          msg.endedAt = Date.now()
        })
        isThinking.value = false
        break

      case 'command_error':
        updateLastAssistant((msg) => {
          msg.isCommand = true
          msg.events.push(event)
          msg.loading = false
          msg.endedAt = Date.now()
        })
        isThinking.value = false
        break

      case 'error':
        updateLastAssistant((msg) => {
          msg.events.push(event)
          msg.loading = false
          // 体验第四波 计时：整次运行失败也是终态（冻结总用时）
          msg.endedAt = Date.now()
        })
        isLoading.value = false
        break

      case 'run_report':
        // issue #242 收尾：该事件此前在前端白名单被静默丢弃（后端产、前端扔），
        // Run Report / Tokens 在 UI 里永远看不见。现在落账到最后一条回答上。
        updateLastAssistant((m) => { m.runReport = event.content })
        break
      case 'execution_context':
        updateLastAssistant((m) => {
          m.executionContext = event.content as unknown as Record<string, any>
        })
        break

      // ── HITL（人在环）──
      case 'approval_required':
        // 执行器停在审批点（工具未执行）：任务态 waiting_approval + 弹出审批卡。
        taskState.value = 'waiting_approval'
        pendingApproval.value = {
          tool_name: event.tool_name || 'unknown',
          tool_args: event.tool_args || {},
          tool_call_id: event.tool_call_id,
          // 批次 53 动作绑定：参数指纹随审批卡保存，应答时作为 approval_id
          // 回传（后端据此拒绝过期/错配的决策）。
          args_hash: event.args_hash,
          // F3：缺字段 = low（后端对 low 曾省略该字段；徽标兜底成 'high' 与卡片
          // 理由"风险 low"自相矛盾）。后端现已对审批事件恒显式携带，此兜底
          // 与线上契约一致。
          risk_level: event.risk_level || 'low',
          reason: event.content,
          reason_code: event.reason_code,
          reason_params: event.reason_params,
          step_id: event.plan_step_id,
          plan_id: event.plan_id,
        }
        isThinking.value = false
        updateLastAssistant((msg) => {
          msg.events.push(event)
        })
        break

      case 'run_cancelled':
        // 协作式取消收敛：诚实落账（不是完成，也不是错误）。
        taskState.value = 'cancelled'
        pendingApproval.value = null
        updateLastAssistant((msg) => {
          msg.events.push(event)
          msg.loading = false
          // 体验第四波 计时：取消即终态（冻结总用时）
          msg.endedAt = Date.now()
        })
        isLoading.value = false
        isThinking.value = false
        break

      // ── A：运行中转向 ──
      case 'steer_applied':
        // 指导在步边界被消费（注入后续步骤提示词）：时间线留痕，不改任务态。
        updateLastAssistant((msg) => {
          msg.events.push(event)
        })
        break

      case 'steer_sent':
        // 前端本地事件（乐观落账）：发送成功即进时间线，不至于"发出去没影"。
        updateLastAssistant((msg) => {
          msg.events.push(event)
        })
        break

      // ── B：计划审批 ──
      case 'plan_approval_required': {
        // planner 出计划后暂停：任务态 waiting_plan_approval + 弹计划审批卡。
        taskState.value = 'waiting_plan_approval'
        pendingPlanApproval.value = {
          plan_id: event.plan_id || '',
          goal: event.plan_goal || '',
          steps: event.plan_steps || [],
        }
        isThinking.value = false
        // 恢复流不回放 plan_step 事件——用事件自足载荷回填 PlanTree，
        // 让左侧计划树在 resume 场景也能显示待审批计划（无 assistant 消息
        // 在场时同样生效，故不放进 updateLastAssistant 回调）。
        if (event.plan_steps && event.plan_steps.length > 0) {
          const steps: PlanStep[] = event.plan_steps.map((s) => ({
            id: s.id,
            description: s.description,
            dependencies: s.dependencies || [],
            tool_hint: s.tool_hint ?? null,
            status: 'pending',
            retry_count: 0,
          }))
          planSteps.value = steps
          updateLastAssistant((msg) => {
            msg.planSteps = steps
          })
        }
        updateLastAssistant((msg) => {
          msg.events.push(event)
        })
        break
      }

      // ── Agent 工件（批次七）────────────────────────────────────────────
      case 'artifact': {
        // 两个 SSE 出口的载荷形状不同：/chat 投影成 camelCase，/agent 直接转发
        // 后端 AgentEvent（snake_case）。这里统一归一化，避免消费点各写一套。
        const raw = event as Record<string, any>
        const normalized = {
          ...event,
          artifactId: raw.artifactId ?? raw.artifact_id,
          title: raw.title ?? raw.artifact_title,
          kind: raw.kind ?? raw.artifact_kind,
          version: raw.version ?? raw.artifact_version,
          sourceTool: raw.sourceTool ?? raw.artifact_source_tool,
          origin: raw.origin ?? raw.artifact_origin,
          created: raw.created ?? raw.artifact_created,
        } as typeof event
        // 工具显式产出的工件已持久化：时间线留痕 + 递增刷新键（右栏 listener
        // 据此重拉列表，不把 SSE 事件对象直接耦合进组件）。
        updateLastAssistant((msg) => {
          // 重放/续跑可能重复投递同一工件事件；按 artifactId 去重，避免时间线重复。
          if (normalized.artifactId && msg.events.some(
            (e) => e.type === 'artifact' &&
              ((e as Record<string, any>).artifactId ?? (e as Record<string, any>).artifact_id) === normalized.artifactId,
          )) {
            return
          }
          msg.events.push(normalized)
        })
        artifactRefreshKey.value += 1
        break
      }

      case 'done':
        updateLastAssistant((msg) => {
          msg.loading = false
          // 体验第四波 计时：done 落终态时间（审批暂停也会写上——恢复续跑时
          // loading 再起、最终 done 覆盖为真实总用时）
          msg.endedAt = Date.now()
          if (
            event.final_answer !== undefined &&
            event.task_state !== 'failed' &&
            event.task_state !== 'cancelled'
          ) {
            // 权威终帧幂等覆盖，不与流中 chunk/局部诊断重复拼接。
            msg.content = event.final_answer
          }
          if (event.message_id) {
            msg.messageId = event.message_id
            // issue #476：落库回执即边界 id——实时运行完的 assistant 消息也能
            // 「从此处分叉」（历史加载的消息走 serverMessageId 同字段）。
            msg.serverMessageId = event.message_id
          }
        })
        // HITL：done 如实盖章任务态（waiting_approval / cancelled 时出现）——
        // 暂停不是完成，卡片保持；取消不是完成，状态收敛到 cancelled。
        // B：waiting_plan_approval 同款——计划卡保持。
        if (event.task_state === 'waiting_approval') {
          taskState.value = 'waiting_approval'
        } else if (event.task_state === 'waiting_plan_approval') {
          taskState.value = 'waiting_plan_approval'
        } else if (event.task_state === 'cancelled') {
          taskState.value = 'cancelled'
          pendingApproval.value = null
          pendingPlanApproval.value = null
        } else if (event.task_state === 'rejected') {
          // 批次 53：计划被拒绝且重规划机会用尽 = 诚实终态 rejected——
          // 不是 completed，也不是 failed；暂停卡片全部收敛。
          taskState.value = 'rejected'
          pendingApproval.value = null
          pendingPlanApproval.value = null
        } else if (event.task_state === 'failed') {
          taskState.value = 'failed'
          pendingApproval.value = null
          pendingPlanApproval.value = null
        } else {
          taskState.value = 'completed'
          pendingApproval.value = null
          pendingPlanApproval.value = null
        }
        isLoading.value = false
        isThinking.value = false
        overallProgress.value = 1.0
        break
    }
  }

  function clearMessages() {
    messages.value = []
    planSteps.value = []
    planId.value = ''
    overallProgress.value = 0
    isThinking.value = false
    currentToolName.value = ''
    expandedEvents.value = new Set()
  }

  /** 登出、换账号或组织切换成功后的完整用户作用域清理。 */
  function resetForIdentityChange() {
    terminalEnabled.value = false
    enforcedDisabledTools.value = []
    // 先换代次，再清态：abort 与清理过程中同步抵达的旧事件也会被拒绝。
    identityEpoch.value += 1
    clearMessages()
    sessions.value = []
    currentSessionId.value = null
    isLoading.value = false
    tools.value = []
    config.value = createDefaultConfig()
    setTaskId(null)
    taskState.value = 'idle'
    pendingApproval.value = null
    pendingPlanApproval.value = null
    // 工件刷新键同样换代：旧账号的 artifact 事件不得触发新账号右栏重拉。
    artifactRefreshKey.value += 1
  }

  /** issue #476：历史会话消息载入（含 serverMessageId，供分叉边界判定）。 */
  function setMessages(list: AgentChatMessage[]) {
    messages.value = list
  }

  function setLoading(val: boolean) {
    isLoading.value = val
  }

  function setSessions(list: AgentSession[]) {
    sessions.value = list
  }

  function setCurrentSession(id: string | null) {
    currentSessionId.value = id
  }

  function updateConfig(partial: Partial<AgentConfig>) {
    Object.assign(config.value, partial)
  }

  function toggleEventExpanded(eventKey: string) {
    const next = new Set(expandedEvents.value)
    if (next.has(eventKey)) {
      next.delete(eventKey)
    } else {
      next.add(eventKey)
    }
    expandedEvents.value = next
  }

  // ── HITL actions ──

  function persistTaskId(id: string | null) {
    try {
      if (id) localStorage.setItem(LAST_TASK_KEY, id)
      else localStorage.removeItem(LAST_TASK_KEY)
    } catch {
      // localStorage 不可用（隐私模式等）：持久化是增强不是前提
    }
  }

  function setTaskId(id: string | null) {
    taskId.value = id
    persistTaskId(id)
  }

  function setTaskState(state: 'idle' | AgentTaskState) {
    taskState.value = state
  }

  function setPendingApproval(p: PendingApproval | null) {
    pendingApproval.value = p
  }

  /** B：计划审批现场（刷新/重连恢复 + 事件驱动的权威重建）。 */
  function setPendingPlanApproval(p: PendingPlanApproval | null) {
    pendingPlanApproval.value = p
  }

  /** A：转向发送成功后的本地乐观落账（时间线"已发送指导"条目；后端无此事件）。 */
  function addSteerSent(text: string) {
    updateLastAssistant((msg) => {
      msg.events.push({ type: 'steer_sent', content: text } as AgentEvent)
    })
  }

  /** 新一轮发送前复位任务现场（保留 pendingApproval 由 approval_required 重建，保留多轮 messages）。 */
  function resetTask() {
    setTaskId(null)
    taskState.value = 'running'
    pendingApproval.value = null
    pendingPlanApproval.value = null
    planSteps.value = []
    planId.value = ''
    overallProgress.value = 0
    isThinking.value = false
    currentToolName.value = ''
  }

  function loadPersistedTaskId(): string | null {
    try {
      return localStorage.getItem(LAST_TASK_KEY)
    } catch {
      return null
    }
  }

  return {
    // State
    config,
    terminalEnabled,
    enforcedDisabledTools,
    identityEpoch,
    sessions,
    currentSessionId,
    messages,
    isLoading,
    isThinking,
    currentToolName,
    planSteps,
    planId,
    overallProgress,
    tools,
    expandedEvents,
    taskId,
    taskState,
    pendingApproval,
    pendingPlanApproval,
    artifactRefreshKey,
    // Computed
    toolCount,
    enabledToolCount,
    hasSessions,
    currentSession,
    // Actions
    addMessage,
    updateLastAssistant,
    isIdentityEpochCurrent,
    processEvent,
    clearMessages,
    resetForIdentityChange,
    setMessages,
    setLoading,
    setSessions,
    setCurrentSession,
    updateConfig,
    toggleEventExpanded,
    setTaskId,
    setTaskState,
    setPendingApproval,
    setPendingPlanApproval,
    addSteerSent,
    resetTask,
    loadPersistedTaskId,
  }
})
