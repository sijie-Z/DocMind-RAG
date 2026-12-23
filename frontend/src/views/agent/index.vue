<template>
  <div class="agent-page" data-testid="agent-page">
    <!-- Header -->
    <div class="agent-header">
      <div class="header-left">
        <!-- T9：首页/通知深链进入工作台后的清晰返回路径（会话列表在对话页侧栏） -->
        <button
          type="button"
          class="header-btn"
          data-testid="agent-back-to-chat"
          @click="backToChat"
        >
          <n-icon size="16" class="mr-1" aria-hidden="true"><ArrowBackOutline /></n-icon>{{ t('agent.backToChat') }}
        </button>
        <h1 class="header-title hidden lg:block">{{ t('menu.agent') }}</h1>
        <span class="header-badge hidden lg:inline-flex">{{ t('agent.headerBadge') }}</span>
      </div>
      <div class="header-center">
        <SessionSelector
          :sessions="agentStore.sessions"
          :modelValue="agentStore.currentSessionId"
          @update:modelValue="handleSessionChange"
          @delete="handleSessionDelete"
        />
        <!-- issue #476：子会话谱系徽标（hover/focus 展示父会话/根会话/边界消息） -->
        <span
          v-if="currentSessionIsFork"
          class="lineage-badge"
          data-testid="lineage-badge"
          tabindex="0"
          role="note"
          :title="lineageBadgeTitle"
          :aria-label="lineageBadgeTitle"
        >
          <n-icon size="14" class="mr-1" aria-hidden="true"><GitBranchOutline /></n-icon>{{ t('agentFork.badge') }}
          <span v-if="currentParentTitle" class="lineage-parent">← {{ currentParentTitle }}</span>
        </span>
        <!-- issue #476：「查看分叉」= 列表 parent_session_id 过滤入口 -->
        <n-popover v-model:show="showChildren" trigger="click" placement="bottom">
          <template #trigger>
            <!-- v-show 而非 v-if：naive-ui 的 trigger slot 必须恰有一个元素
                 （无会话时隐藏按钮，但不能渲染成注释节点）。 -->
            <button
              v-show="agentStore.currentSessionId"
              class="header-btn"
              data-testid="fork-children-btn"
              @click="loadChildren"
            >
              <n-icon size="14" class="mr-1" aria-hidden="true"><GitBranchOutline /></n-icon>{{ t('agentFork.children') }}
            </button>
          </template>
          <div class="fork-children-panel" data-testid="fork-children-panel">
            <div class="fork-children-title">{{ t('agentFork.childrenTitle') }}</div>
            <div v-if="childrenLoading" class="fork-children-state">
              {{ t('common.loading') }}
            </div>
            <div
              v-else-if="childrenError"
              class="fork-children-state fork-children-error"
              data-testid="fork-children-error"
            >
              {{ t('agentFork.childrenError') }}
            </div>
            <div
              v-else-if="children.length === 0"
              class="fork-children-state"
              data-testid="fork-children-empty"
            >
              {{ t('agentFork.childrenEmpty') }}
            </div>
            <button
              v-for="child in children"
              :key="child.id"
              class="fork-child-item"
              data-testid="fork-child-item"
              @click="openChildSession(child.id)"
            >
              <span class="fork-child-title">
                {{ child.title || t('agent.untitledSession') }}
              </span>
              <span class="fork-child-meta">
                {{ child.message_count }}
                <template v-if="child.is_seeded"> · {{ t('agentFork.seedApplied') }}</template>
              </span>
            </button>
          </div>
        </n-popover>
      </div>
      <div class="header-right">
        <n-popover v-model:show="showTasks" trigger="click" placement="bottom-end">
          <template #trigger>
            <button class="header-btn" :class="{ active: showTasks }">
              <n-icon size="14" class="mr-1" aria-hidden="true"><TimeOutline /></n-icon>{{ t('agentTasks.title') }}
            </button>
          </template>
          <RecentTaskList
            :tasks="recentTasks"
            :loading="tasksLoading"
            @view-replay="handleTaskReplayClick"
            @save-skill="handleTaskSaveSkill"
          />
        </n-popover>
        <button class="header-btn" @click="toggleConfig" :class="{ active: showConfig }">
          <n-icon size="14" class="mr-1" aria-hidden="true"><SettingsOutline /></n-icon>{{ t('agent.config') }}
        </button>
        <!-- 批次七：工件右栏开关（与配置栏互斥；收到 artifact 事件可手动/自动打开） -->
        <button
          class="header-btn"
          data-testid="agent-artifacts-toggle"
          :class="{ active: showArtifacts }"
          @click="toggleArtifacts"
        >
          <n-icon size="14" class="mr-1" aria-hidden="true"><DocumentTextOutline /></n-icon>{{ t('artifacts.panel.open') }}
        </button>
        <!-- 批次五十八：会话工作区开关（与配置/工件共用同一右栏位）。 -->
        <button
          class="header-btn"
          data-testid="agent-workspace-toggle"
          :class="{ active: showWorkspace }"
          @click="toggleWorkspace"
        >
          <n-icon size="14" class="mr-1" aria-hidden="true"><FolderOpenOutline /></n-icon>{{ t('workspace.open') }}
        </button>
        <button
          v-if="agentStore.terminalEnabled"
          class="header-btn"
          :class="{ active: showTerminal }"
          data-testid="agent-terminal-toggle"
          @click="showTerminal = !showTerminal"
        >
          <n-icon size="14" class="mr-1" aria-hidden="true"><TerminalOutline /></n-icon>{{ t('agent.terminal.open') }}
        </button>
        <button class="header-btn" @click="handleNewSession"><n-icon size="14" class="mr-1" aria-hidden="true"><AddOutline /></n-icon>{{ t('agent.newSession') }}</button>
        <button class="header-btn" @click="handleClearMessages"><n-icon size="14" class="mr-1" aria-hidden="true"><TrashOutline /></n-icon>{{ t('agent.clearMessages') }}</button>
      </div>
    </div>

    <!-- Body: Three-column layout -->
    <div class="agent-body">
      <!-- Loading state -->
      <div v-if="initLoading" class="loading-overlay">
        <n-spin size="large" />
        <p class="loading-text">{{ t('agent.loadingInit') }}</p>
      </div>
      <!-- Error state -->
      <div v-else-if="initError" class="error-overlay">
        <n-icon class="error-icon" size="30" aria-hidden="true"><AlertCircleOutline /></n-icon>
        <p class="error-text">{{ t('agent.loadFailed') }}</p>
        <n-button type="primary" size="small" @click="reloadInit">{{ t('common.retry') }}</n-button>
      </div>
      <template v-else>
      <!-- Left: Plan Tree -->
      <div class="left-panel" :class="{ collapsed: !showPlan, empty: currentPlanSteps.length === 0 }">
        <div class="panel-toggle" @click="showPlan = !showPlan">
          {{ showPlan ? '◀' : '▶' }}
        </div>
        <PlanTree
          v-if="showPlan && currentPlanSteps.length > 0"
          :steps="currentPlanSteps"
          :progress="agentStore.overallProgress"
        />
        <div v-else-if="showPlan" class="empty-panel">
          <p class="empty-text">{{ t('agent.run.planEmpty') }}</p>
        </div>
      </div>

      <!-- Center: Chat / Execution -->
      <div class="center-panel" ref="centerPanel">
        <!-- Empty state -->
        <div v-if="agentStore.messages.length === 0" class="empty-state">
          <h2>{{ t('agent.emptyTitle') }}</h2>
          <p class="empty-subtitle">{{ t('agent.emptySubtitle') }}</p>
          <div class="suggestion-grid">
            <button
              v-for="s in suggestions"
              :key="s"
              class="suggestion-btn"
              @click="handleSend(s)"
            >
              {{ s }}
            </button>
          </div>
        </div>

        <!-- issue #476：分叉失败原因（409 边界非法/checkpoint 要求等，如实展示） -->
        <div v-if="forkErrorText" class="fork-error" data-testid="fork-error">
          {{ forkErrorText }}
        </div>
        <!-- issue #476：新建分叉后的 seed 说明（跳转子会话后仍保留） -->
        <div v-if="lastForkInfo" class="fork-seed-note" data-testid="fork-seed-note">
          {{
            t('agentFork.seedNote', {
              parent: lastForkInfo.parentTitle,
              count: lastForkInfo.copied,
              seed: lastForkInfo.isSeeded
                ? t('agentFork.seedApplied')
                : t('agentFork.seedSkipped'),
            })
          }}
        </div>

        <!-- Messages -->
        <div
          v-for="(msg, idx) in agentStore.messages"
          :key="idx"
          class="message-group"
        >
          <!-- User message -->
          <div v-if="msg.role === 'user'" class="user-msg">
            <div class="user-bubble">
              {{ msg.content }}
              <!-- 体验第四波 @引用：用户消息携带的引用文档（回溯用） -->
              <div v-if="msg.references?.length" class="user-refs" data-testid="user-refs">
                <span
                  v-for="r in msg.references"
                  :key="r.id"
                  class="user-ref-chip"
                ><n-icon size="12" class="mr-1" aria-hidden="true"><DocumentTextOutline /></n-icon>{{ r.title }}</span>
              </div>
              <!-- issue #476：消息级分叉入口（USER 边界 = 在该消息之前分叉） -->
              <div v-if="showForkAction(msg)" class="fork-here-line">
                <button
                  class="fork-here-btn fork-here-inline"
                  data-testid="fork-here"
                  :disabled="forkDisabled(msg)"
                  :title="forkDisabledTitle(msg)"
                  @click="handleForkMessage(msg)"
                >
                  {{ forkBusy ? t('agentFork.forking') : forkButtonLabel(msg) }}
                </button>
              </div>
            </div>
          </div>

          <!-- Agent message -->
          <div v-else class="agent-msg">
            <!-- Thinking Stream -->
            <ThinkingStream
              :text="msg.thinkingText"
              :thinkingType="getLastThinkingType(msg)"
              :active="msg.loading && msg.content.length === 0"
              :stopped="agentStore.taskState === 'cancelled'"
            />

            <!-- Tool calls -->
            <div v-if="msg.events.length > 0" class="tool-events">
              <template v-for="(evt, eIdx) in msg.events" :key="eIdx">
                <!-- Tool call + result paired -->
                <template v-if="evt.type === 'tool_call'">
                  <ToolCallCard
                    :tool-name="evt.tool_name || 'unknown'"
                    :tool-args="evt.tool_args"
                    :result-text="getToolResult(msg.events, eIdx)"
                    :duration="getToolDuration(msg.events, eIdx)"
                    :status="getToolStatus(msg.events, eIdx)"
                    :retry-attempt="getToolRetryAttempt(msg.events, eIdx)"
                  />
                </template>
                <!-- Standalone error -->
                <div
                  v-else-if="evt.type === 'tool_error'"
                  class="tool-error-standalone"
                >
                  <n-icon size="13" class="mr-1" aria-hidden="true"><CloseCircleOutline /></n-icon>{{ evt.content }}
                </div>
                <!-- 阶段 1：局部综合是诊断时间线条目，不是 Final answer。 -->
                <div
                  v-else-if="evt.type === 'execution_step_result'"
                  class="plan-standalone execution-step-result"
                  data-testid="execution-step-result"
                >
                  <span class="plan-standalone-badge">{{ t('agent.stepResult') }}</span>
                  <span class="plan-standalone-text">{{ executionStepResultText(evt) }}</span>
                </div>
                <!-- Retry hint（issue #250 第 6 条收尾：事件此前只落 store 的
                     msg.events，视图没有渲染分支 —— UI 仍看不到；#253 run_report
                     同款处置的"展示"一半；issue #289 抽为共享组件，与聊天页
                     Agent 模式共用） -->
                <RetryHintLine v-else-if="evt.type === 'retry_hint'" :content="evt.content" />
                <!-- 整次运行失败（issue #288：error 事件此前只到 store 的
                     msg.events（170-176 已停 loading），视图没有渲染分支 ——
                     失败时用户只见空气泡、看不到失败原因；与 tool_error 的
                     单工具失败行以「运行失败」徽标 + 红边框做视觉区分） -->
                <div v-else-if="evt.type === 'error'" class="run-error-standalone">
                  <span class="run-error-badge">{{ t('agent.run.runFailed') }}</span>
                  <span class="run-error-text">{{
                    evt.code === 'USER_LLM_REQUEST_FAILED'
                      ? t('chat.userLlmRequestFailed')
                      : evt.content
                  }}</span>
                </div>
                <!-- HITL 取消（浏览器验收 F4）：run_cancelled 此前只落 store，
                     页面无"已取消"字样——用户无法分辨"停住了"。中立灰徽标：
                     取消是正常收敛，不是错误（诚实：停得住 ≠ 出错）。 -->
                <div v-else-if="evt.type === 'run_cancelled'" class="run-cancelled-standalone">
                  <span class="run-cancelled-badge">{{ t('hitl.cancelled') }}</span>
                  <span class="run-cancelled-text">{{ evt.content }}</span>
                </div>
                <!-- A：运行中转向——发送成功（本地落账）与步边界生效（后端 SSE）
                     两条留痕，蓝色系与取消的灰、失败的红区分。 -->
                <div v-else-if="evt.type === 'steer_sent'" class="steer-standalone">
                  <span class="steer-badge">{{ t('hitl.steerSent') }}</span>
                  <span class="steer-text">{{ evt.content }}</span>
                </div>
                <div
                  v-else-if="evt.type === 'steer_applied'"
                  class="steer-standalone steer-applied"
                >
                  <span class="steer-badge steer-badge-applied">{{ t('hitl.steerApplied') }}</span>
                  <span class="steer-text">{{ evt.content }}</span>
                </div>
                <!-- B：计划审批留痕（与取消/转向同款徽标族；紫=计划域） -->
                <div
                  v-else-if="evt.type === 'plan_approval_required'"
                  class="plan-standalone"
                >
                  <span class="plan-standalone-badge">{{ t('hitl.planTimeline') }}</span>
                  <span class="plan-standalone-text">{{ evt.content }}</span>
                </div>
                <!-- warning 事件渲染（B29 / 体验第四波：@引用失效、#301 落库失败等
                     此前只落 store、无视图分支——唯一可见信号不可见，用户刷新后
                     问答消失仍无提示）。两支同型实现（本支 timeline 条目 /
                     develop B29 落库失败提示）合一：取 develop 类名，补本支
                     data-testid 锚点；徽标文案走 i18n，琥珀色与失败红/取消灰区分。 -->
                <div
                  v-else-if="evt.type === 'warning'"
                  class="run-warning-standalone"
                  data-testid="warning-line"
                >
                  <span class="run-warning-badge">{{ t('common.warning') }}</span>
                  <span class="run-warning-text">{{ evt.content }}</span>
                </div>
                <!-- 工件（批次七）：工具产出已固化为版本化工件——时间线留痕 +
                     一键打开右栏定位（诚实复用 kind/version，不猜内容）。 -->
                <div
                  v-else-if="evt.type === 'artifact'"
                  class="artifact-standalone"
                  data-testid="artifact-line"
                >
                  <span class="artifact-badge">{{ t('artifacts.panel.badge') }}</span>
                  <span class="artifact-line-title">{{ evt.title || evt.content }}</span>
                  <span v-if="evt.kind" class="artifact-line-kind">{{ evt.kind }}</span>
                  <span v-if="evt.version" class="artifact-line-version">v{{ evt.version }}</span>
                  <button
                    class="artifact-line-open"
                    data-testid="artifact-line-open"
                    @click="toggleArtifacts"
                  >
                    {{ t('artifacts.panel.view') }}
                  </button>
                </div>
                <!-- User Commands（#475）：命令三元组进入消息流；start 与
                     result/error 配对成结果卡片（结构化载荷 command_data）。 -->
                <template v-else-if="evt.type === 'command_start'">
                  <CommandResultCard :start="evt" :terminal="getCommandTerminal(msg.events, eIdx)" />
                </template>
                <!-- 早退路径只有 command_error（如会话归属拒绝），单独成行 -->
                <div
                  v-else-if="evt.type === 'command_error' && !hasCommandStart(msg.events, eIdx)"
                  class="command-error-standalone"
                  data-testid="command-error-standalone"
                >
                  <n-icon size="13" class="mr-1" aria-hidden="true"><CloseCircleOutline /></n-icon>{{ evt.content }}
                </div>
              </template>
            </div>

            <!-- Reflection -->
            <ReflectionBanner
              v-for="evt in msg.events.filter((e) => e.type === 'reflection')"
              :key="'refl-' + evt.timestamp"
              :result="evt.reflection_result || 'pass'"
              :text="evt.content"
            />

            <!-- Final answer -->
            <div v-if="msg.content" class="final-answer">
              <Markdown :content="msg.content" />
            </div>

            <!-- issue #476：消息级分叉入口（ASSISTANT 边界 = 复制到该消息为止） -->
            <div v-if="showForkAction(msg)" class="fork-here-line">
              <button
                class="fork-here-btn"
                data-testid="fork-here"
                :disabled="forkDisabled(msg)"
                :title="forkDisabledTitle(msg)"
                @click="handleForkMessage(msg)"
              >
                {{ forkBusy ? t('agentFork.forking') : forkButtonLabel(msg) }}
              </button>
            </div>

            <!-- 运行报告（issue #242 收尾：此前该事件在前端白名单被丢弃，UI 永远看不到；
                 issue #289 抽为共享组件，与聊天页 Agent 模式共用） -->
            <RunReportBlock :report="msg.runReport" :total-tokens="msg.executionContext?.total_tokens" />

            <!-- 计时 + 成本（体验第四波）：运行中秒级计时；终态显示总用时 /
                 tokens / 估算成本（execution_context 数据 + 可配置价目表） -->
            <RunStats
              v-if="msg.startedAt"
              :loading="msg.loading"
              :started-at="msg.startedAt"
              :ended-at="msg.endedAt"
              :tokens="msg.executionContext?.total_tokens"
              :model="agentStore.config.model"
            />

            <!-- Feedback buttons (only after completion, only for messages with a messageId) -->
            <div v-if="!msg.loading && msg.messageId && msg.content" class="feedback-bar">
              <n-tooltip trigger="hover">
                <template #trigger>
                  <n-button size="tiny" quaternary circle
                    :class="msg.feedback === 1 ? 'feedback-active-up' : 'feedback-inactive'"
                    @click="handleFeedback(msg, 1)"
                  >
                    <template #icon><n-icon><ThumbsUpOutline /></n-icon></template>
                  </n-button>
                </template>
                {{ t('agent.run.feedbackHelpful') }}
              </n-tooltip>
              <n-tooltip trigger="hover">
                <template #trigger>
                  <n-button size="tiny" quaternary circle
                    :class="msg.feedback === -1 ? 'feedback-active-down' : 'feedback-inactive'"
                    @click="handleFeedback(msg, -1)"
                  >
                    <template #icon><n-icon><ThumbsDownOutline /></n-icon></template>
                  </n-button>
                </template>
                {{ t('agent.run.feedbackUnhelpful') }}
              </n-tooltip>
            </div>

            <!-- 回放入口：本次运行完整结束且确有回放数据（GET task 的 has_replay
                 如实标记；无数据不亮入口，深链/任务列表可达诚实空态） -->
            <div v-if="showReplayEntry(idx, msg) || canSaveCurrentRun(idx, msg)" class="replay-entry-line">
              <button v-if="showReplayEntry(idx, msg)" class="replay-entry-btn" @click="openReplay(agentStore.taskId!)">
                <n-icon size="14" class="mr-1" aria-hidden="true"><TimeOutline /></n-icon>{{ t('agentReplay.entry') }}
              </button>
              <!-- 批次十：completed run → 提议为组织技能（pending，需人工审核） -->
              <button
                v-if="canSaveCurrentRun(idx, msg)"
                class="save-skill-entry-btn"
                data-testid="agent-save-skill"
                @click="openSaveSkill(agentStore.taskId!)"
              >
                {{ t('orgSkills.saveFromRun') }}
              </button>
            </div>

            <!-- Loading -->
            <div v-if="msg.loading && msg.content.length === 0 && msg.thinkingText.length === 0" class="loading-indicator">
              <span class="loading-dot"></span>
              <span class="loading-dot" style="animation-delay: 150ms"></span>
              <span class="loading-dot" style="animation-delay: 300ms"></span>
            </div>
          </div>
        </div>
      </div>

      <!-- Right: Config Panel -->
      <div class="right-panel" v-if="showConfig">
        <AgentConfigPanel
          :config="agentStore.config"
          :enforced-tools="agentStore.enforcedDisabledTools"
          @apply="handleConfigApply"
        />
      </div>

      <!-- Right: Artifact rail（批次七）——真实 API 数据；与配置栏互斥占位，
           窄屏走抽屉（见下方 n-drawer）。 -->
      <div class="right-panel artifact-panel" v-if="showArtifacts && !showConfig">
        <ArtifactRail
          :conversation-id="agentStore.currentSessionId"
          :refresh-key="agentStore.artifactRefreshKey"
          @close="showArtifacts = false"
        />
      </div>

      <!-- 批次五十八：会话工作区右栏（ArtifactRail 旁；与配置/工件互斥）。 -->
      <div class="right-panel workspace-panel-host" v-if="showWorkspace && !showConfig">
        <WorkspacePanel
          :session-id="agentStore.currentSessionId"
          :refresh-key="agentStore.artifactRefreshKey"
          @close="showWorkspace = false"
        />
      </div>
      </template>
    </div>

    <!-- Status bar -->
    <div class="status-bar">
      <span>{{ t('agent.run.toolsCount', { enabled: agentStore.enabledToolCount, total: agentStore.toolCount }) }}</span>
      <span v-if="agentStore.currentSessionId">
        {{ t('agent.run.sessionLabel', { title: agentStore.currentSession?.title || agentStore.currentSessionId?.slice(0, 8) }) }}
      </span>
      <span v-if="agentStore.overallProgress > 0">
        {{ t('agent.run.progressLabel', { percent: Math.round(agentStore.overallProgress * 100) }) }}
      </span>
    </div>

    <!-- HITL 审批卡（dock 在输入区上方：暂停点在哪，卡片就在哪等人） -->
    <div v-if="agentStore.pendingApproval" class="approval-dock">
      <ApprovalCard
        :tool-name="agentStore.pendingApproval.tool_name"
        :tool-args="agentStore.pendingApproval.tool_args"
        :risk-level="agentStore.pendingApproval.risk_level"
        :reason="agentStore.pendingApproval.reason"
        :reason-code="agentStore.pendingApproval.reason_code"
        :reason-params="agentStore.pendingApproval.reason_params"
        :busy="approvalBusy"
        @decide="handleApprovalDecide"
      />
    </div>

    <!-- B：计划审批卡（同一 dock 家族；计划与工具的审批互斥，不会同屏两张） -->
    <div v-if="agentStore.pendingPlanApproval" class="approval-dock">
      <PlanApprovalCard
        :goal="agentStore.pendingPlanApproval.goal"
        :steps="agentStore.pendingPlanApproval.steps"
        :busy="planApprovalBusy"
        @decide="handlePlanApprovalDecide"
      />
    </div>

    <!-- 回放时间线（与审批卡同款 dock；URL ?id= 深链直达） -->
    <ReplayTimeline
      v-if="replayOpen"
      :task-id="replayTaskId"
      :timeline="replayData"
      :loading="replayLoading"
      :error="replayError"
      @close="closeReplay"
    />

    <!-- 批次十：从 completed run 提议组织技能（只写 pending 版本，需人工审核） -->
    <SaveRunAsSkillModal
      v-if="saveSkillVisible"
      v-model:show="saveSkillVisible"
      :task-id="saveSkillTaskId"
      :default-name="saveSkillName"
      @saved="handleSkillSaved"
    />

    <!-- 持久终端抽屉（issue #477）：xterm 面板挂在现有 /agent 页右侧，不新增路由 -->
    <n-drawer v-model:show="showTerminal" placement="right" :width="760">
      <n-drawer-content :title="t('agent.terminal.title')" closable>
        <!-- v-if：面板只在抽屉打开时挂载。Naive UI 的 drawer 本身按显示状态惰性
             渲染，但单测里 n-drawer 可能未被注册为组件，显式 v-if 保证不挂载
             xterm（其隐藏 textarea 会干扰按 textarea 定位输入框的用例）。 -->
        <TerminalPanel v-if="showTerminal" :session-id="agentStore.currentSessionId" />
      </n-drawer-content>
    </n-drawer>

    <!-- Input -->
    <AgentInput
      :placeholder="t('agent.inputPlaceholder')"
      :disabled="planApprovalPending"
      :loading="agentStore.isLoading"
      :stopping="stopping"
      :steering="steerEnabled"
      :hint-override="planApprovalPending ? t('hitl.planPendingHint') : ''"
      :session-id="agentStore.currentSessionId"
      :initial-text="initialPrompt"
      @send="handleSend"
      @stop="handleStop"
      @steer="handleSteer"
      @command="handleCommand"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, onMounted, onUnmounted, nextTick } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { useAgentStore } from '@/stores/agent'
import { agentApi } from '@/api/agent'
import { commandsApi, type CommandExecutionData } from '@/api/commands'
import { sessionsApi, type SessionForkData, type SessionLineageData } from '@/api/sessions'
import { apiUnwrap } from '@/utils/apiUnwrap'
import { executionStepResultText } from '@/utils/agentPlan'
import { useDedupedMessage } from '@/utils/message'
import SaveRunAsSkillModal from '@/components/agent/SaveRunAsSkillModal.vue'
import { useConfirmDangerousAction } from '@/utils/confirm'
import type {
  AgentEvent,
  AgentChatMessage,
  AgentTaskListItem,
  AgentTaskView,
  AgentSession,
  AgentSessionDetail,
  AgentConfig,
  AgentConfigCapabilities,
  ToolInfo,
  PlanStep,
  PlanStepEdit,
  ThinkingType,
  ReferencedDoc,
  ReplayTimeline as ReplayTimelineData,
} from '@/types/agent'
import {
  ThumbsUpOutline, ThumbsDownOutline, ArrowBackOutline, TimeOutline,
  SettingsOutline, AddOutline, AlertCircleOutline, DocumentTextOutline,
  CloseCircleOutline, GitBranchOutline, TerminalOutline, TrashOutline,
  FolderOpenOutline,
} from '@vicons/ionicons5'

import PlanTree from '@/components/agent/PlanTree.vue'
import ThinkingStream from '@/components/agent/ThinkingStream.vue'
import ToolCallCard from '@/components/agent/ToolCallCard.vue'
import ReflectionBanner from '@/components/agent/ReflectionBanner.vue'
import RetryHintLine from '@/components/agent/RetryHintLine.vue'
import RunReportBlock from '@/components/agent/RunReportBlock.vue'
import RunStats from '@/components/agent/RunStats.vue'
import AgentConfigPanel from '@/components/agent/AgentConfigPanel.vue'
import SessionSelector from '@/components/agent/SessionSelector.vue'
import AgentInput from '@/components/agent/AgentInput.vue'
import ApprovalCard from '@/components/agent/ApprovalCard.vue'
import PlanApprovalCard from '@/components/agent/PlanApprovalCard.vue'
import ReplayTimeline from '@/components/agent/ReplayTimeline.vue'
import RecentTaskList from '@/components/agent/RecentTaskList.vue'
import TerminalPanel from '@/components/agent/TerminalPanel.vue'
import CommandResultCard from '@/components/agent/CommandResultCard.vue'
import ArtifactRail from '@/components/agent/ArtifactRail.vue'
import WorkspacePanel from '@/components/agent/WorkspacePanel.vue'
import Markdown from '@/components/common/Markdown.vue'
import {
  NButton,
  NDrawer,
  NDrawerContent,
  NIcon,
  NPopover,
  NSpin,
  NTooltip
} from 'naive-ui'

const agentStore = useAgentStore()
const { t } = useI18n()
const message = useDedupedMessage()
const confirmDangerousAction = useConfirmDangerousAction()

// ── issue #476：会话分叉 / 谱系现场 ──
const forkBusy = ref(false)
const forkErrorText = ref('')
const lastForkInfo = ref<{ parentTitle: string; copied: number; isSeeded: boolean } | null>(null)
const showChildren = ref(false)
const children = ref<AgentSession[]>([])
const childrenLoading = ref(false)
const childrenError = ref(false)
// GET /sessions/{id}/lineage 的现场（祖先链/父缺失/截断标记——徽标详情的数据源）
const currentLineage = ref<SessionLineageData | null>(null)
// 会话切换的请求代次：只应用最新一次切换的响应（防后发先至）。
let sessionLoadSeq = 0
// 子会话列表的请求代次（快速切换会话时丢弃旧响应）。
let childrenRequestSeq = 0
// 深链（?id=<task_id>，通知点击/刷新直达回放）：测试环境可能无 router——全部访问带守卫
const route = useRoute()
const router = useRouter()

/** T9：工作台的清晰返回出口——回到对话页（会话列表在 ChatSidebar）。 */
function backToChat() {
  if (!router) return
  void router.push('/chat')
}

// 当前进行中的 Agent chat 请求控制器（用于停止/卸载时中止）
let currentChatController: AbortController | null = null
// HITL：停止中的收敛窗口定时器（服务端取消受理后，给 run 检查点收敛的时间；
// 超时兜底才硬断流——协作式取消不会被网络层"假装成功"）。
let stopFallbackTimer: ReturnType<typeof setTimeout> | null = null
const stopping = ref(false)
const approvalBusy = ref(false)
// A：转向提交在途标志（防连点重复提交）
const steerBusy = ref(false)
// B：计划审批提交在途标志
const planApprovalBusy = ref(false)

/** A：转向模式——任务 running（流打开）或 waiting_approval（暂停等应答）时可发指导。
 *  有 taskId 才接通服务端转向通道（无任务的裸跑没有队列可写）。 */
const steerEnabled = computed(
  () =>
    !!agentStore.taskId &&
    (agentStore.isLoading || agentStore.taskState === 'waiting_approval'),
)

/** B（评审 MINOR-B）：等待计划审批时输入区闸门——此时发送新消息会清掉任务指针、
 *  把暂停中的任务丢成孤儿（后端对该状态 steer 也诚实 409）。这里禁用输入并
 *  提示先处理计划卡（保持后端 409 语义不变，闸门只在前端体验层）。 */
const planApprovalPending = computed(
  () => agentStore.taskState === 'waiting_plan_approval' && !!agentStore.taskId,
)

// ── issue #476：当前会话谱系展示（列表字段与详情同口径） ──
const currentSessionIsFork = computed(() => !!agentStore.currentSession?.is_fork)
const currentParentTitle = computed(() => {
  const current = agentStore.currentSession
  if (!current?.parent_session_id) return ''
  const parent = agentStore.sessions.find((s) => s.id === current.parent_session_id)
  return parent?.title || current.parent_session_id
})
const lineageBadgeTitle = computed(() => {
  const current = agentStore.currentSession
  if (!current) return ''
  const base = t('agentFork.badgeTitle', {
    parent: currentParentTitle.value || current.parent_session_id || '-',
    root: current.root_session_id || '-',
    boundary: current.fork_point_message_id || '-',
  })
  const chain = (currentLineage.value?.ancestors || [])
    .map((node) => node.title || node.id)
    .join(' ← ')
  const parts = [base]
  if (chain) parts.push(chain)
  if (currentLineage.value?.parent_missing) parts.push(t('agentFork.parentMissing'))
  return parts.join(' · ')
})

// 宽屏默认展开右侧配置（≥1280 时中央区仍有 ≥740px）；窄屏与测试环境保持收起。
const showConfig = ref(typeof window !== 'undefined' && window.innerWidth >= 1280)
const showTerminal = ref(false)
// 批次七：工件右栏（与配置栏互斥——同一右栏位，避免三栏挤压中央对话区）。
const showArtifacts = ref(false)
// 批次五十八：会话工作区右栏（与配置/工件共用同一右栏位）。
const showWorkspace = ref(false)
// 收到 artifact 事件时自动展开右栏（用户首次看到产出物不需要再找入口）；
// 仅宽屏自动打开——窄屏靠页头按钮/抽屉，不抢屏。
watch(
  () => agentStore.artifactRefreshKey,
  (next, prev) => {
    if (next > prev && typeof window !== 'undefined' && window.innerWidth >= 1024) {
      showArtifacts.value = true
      showConfig.value = false
      // 批次五十八：工件自动展开时收起工作区，保持右栏单一面板。
      showWorkspace.value = false
    }
  },
)
// 窄屏时收起右侧配置栏（用户手动打开的宽屏状态不跨断点保留）。
const handleViewportResize = () => {
  if (window.innerWidth < 1024) showConfig.value = false
}
// 空计划时不占左栏宽度；计划到来时自动展开（见下方 watch）。
const showPlan = ref(false)
const centerPanel = ref<HTMLElement>()
const initLoading = ref(true)
const initError = ref(false)

// ── 回放消费面（跑完之后）：入口 / 时间线 dock / 任务记录 / 深链 ──────────────
const replayOpen = ref(false)
const replayTaskId = ref('')
const replayData = ref<ReplayTimelineData | null>(null)
const replayLoading = ref(false)
const replayError = ref<'' | 'not_found' | 'failed'>('')
// 最近一次运行是否有回放可看（由 GET task 的 has_replay 如实判定；null=未知/不亮入口）
const lastRunHasReplay = ref<boolean | null>(null)
const showTasks = ref(false)
const recentTasks = ref<AgentTaskListItem[]>([])
const tasksLoading = ref(false)

// 批次十：从 completed run 提议组织技能（只写 pending 版本）
const saveSkillVisible = ref(false)
const saveSkillTaskId = ref('')
const saveSkillName = ref('')

const suggestions = computed(() => [
  t('agent.emptySuggestion1'),
  t('agent.emptySuggestion2'),
  t('agent.emptySuggestion3'),
  t('agent.emptySuggestion4'),
])

// 工具数以初始化信封（store）为准；未加载/为 0 时不宣称具体数量。

const currentPlanSteps = computed<PlanStep[]>(() => {
  // Get plan steps from the last assistant message
  const last = [...agentStore.messages].reverse().find((m) => m.role === 'assistant')
  return last?.planSteps || agentStore.planSteps
})

watch(
  () => currentPlanSteps.value.length,
  (length, previous) => {
    // 清空/切换无计划会话时收起，避免残留空面板；计划首次出现时自动展开。
    if (length === 0) showPlan.value = false
    else if (previous === 0) showPlan.value = true
  },
  { immediate: true },
)

function getLastThinkingType(msg: AgentChatMessage): ThinkingType {
  const thinkEvents = msg.events.filter((e) => e.type === 'thinking')
  if (thinkEvents.length === 0) return 'reasoning'
  return thinkEvents[thinkEvents.length - 1].thinking_type || 'reasoning'
}

function getToolResult(events: AgentEvent[], callIdx: number): string | undefined {
  // Look ahead for matching tool_result
  const callId = events[callIdx]?.tool_call_id
  if (!callId) return undefined
  for (let i = callIdx + 1; i < events.length; i++) {
    if (events[i].type === 'tool_result' && events[i].tool_call_id === callId) {
      return events[i].content
    }
    if (events[i].type === 'tool_error' && events[i].tool_call_id === callId) {
      return events[i].content
    }
  }
  return undefined
}

function getToolDuration(events: AgentEvent[], callIdx: number): number | undefined {
  const callId = events[callIdx]?.tool_call_id
  if (!callId) return undefined
  for (let i = callIdx + 1; i < events.length; i++) {
    if (events[i].tool_call_id === callId && events[i].tool_duration_ms) {
      return events[i].tool_duration_ms
    }
  }
  return undefined
}

async function handleFeedback(msg: AgentChatMessage, value: number) {
  if (!msg.messageId) return
  // Toggle: if already selected, deselect
  const fb = msg.feedback === value ? 0 : value
  msg.feedback = fb
  try {
    await agentApi.submitFeedback(msg.messageId, fb)
  } catch {
    msg.feedback = 0
    message.error(t('agent.run.feedbackFailed'))
  }
}

function getToolStatus(
  events: AgentEvent[],
  callIdx: number,
): 'loading' | 'success' | 'error' {
  const callId = events[callIdx]?.tool_call_id
  if (!callId) return 'loading'
  for (let i = callIdx + 1; i < events.length; i++) {
    if (events[i].tool_call_id === callId) {
      if (events[i].type === 'tool_result') return 'success'
      if (events[i].type === 'tool_error') return 'error'
    }
  }
  return 'loading'
}

// issue #289 G2：ToolCallCard 的「重试 N」徽标此前绑定 tool_call 的
// evt.retry_attempt —— 后端 tool_call 事件从不携带该字段（恒 undefined，
// 徽标永不显示）。后端真实发射点是 tool_error（executor.py：值为该步骤
// 已重试次数），故与 getToolResult 同款前瞻配对，从配对的 tool_error 取数。
function getToolRetryAttempt(events: AgentEvent[], callIdx: number): number | undefined {
  const callId = events[callIdx]?.tool_call_id
  if (!callId) return undefined
  for (let i = callIdx + 1; i < events.length; i++) {
    if (events[i].tool_call_id !== callId) continue
    if (events[i].type === 'tool_result') return undefined
    if (events[i].type === 'tool_error') return events[i].retry_attempt || undefined
  }
  return undefined
}

// ── User Commands（#475）：命令事件配对 / 执行 ─────────────────────────────

/** 命令事件的终态配对：start 之后、下一个 start 之前的 result/error。 */
function getCommandTerminal(events: AgentEvent[], startIdx: number): AgentEvent | undefined {
  for (let i = startIdx + 1; i < events.length; i++) {
    if (events[i].type === 'command_start') return undefined
    if (events[i].type === 'command_result' || events[i].type === 'command_error') {
      return events[i]
    }
  }
  return undefined
}

/** 该 command_error 之前是否有未配对的 command_start（早退路径只有 error）。 */
function hasCommandStart(events: AgentEvent[], terminalIdx: number): boolean {
  for (let i = terminalIdx - 1; i >= 0; i--) {
    if (events[i].type === 'command_start') return true
    if (events[i].type === 'command_result' || events[i].type === 'command_error') return false
  }
  return false
}

/** 命令失败原因：按后端稳定 error_code 本地化，后端扁平 message 作为明细保留。 */
function commandErrorMessage(err: unknown): { message: string; code: string } {
  const body = (err as { response?: { data?: Record<string, any> } })?.response?.data
  const code = typeof body?.error_code === 'string' ? body.error_code : 'COMMAND_FAILED'
  const backendMessage = typeof body?.message === 'string' ? body.message : ''
  const mapped: Record<string, string> = {
    // issue #498 契约码 + 旧码并存（滚动兼容）
    NOT_FOUND: t('agentCommand.errUnknown'),
    COMMAND_NOT_FOUND: t('agentCommand.errUnknown'),
    COMMAND_PERMISSION_DENIED: t('agentCommand.errPermission'),
    COMMAND_INVALID_ARGUMENT: t('agentCommand.errInvalid'),
    COMMAND_INVALID_SYNTAX: t('agentCommand.errInvalid'),
    VALIDATION_ERROR: t('agentCommand.errInvalid'),
    COMMAND_BUSY: t('agentCommand.errBusy'),
    COMMAND_TIMEOUT: t('agentCommand.errTimeout'),
    COMMAND_SESSION_REQUIRED: t('agentCommand.errSession'),
    SESSION_NOT_FOUND: t('agentCommand.errSessionNotFound'),
    SERVICE_UNAVAILABLE: t('agentCommand.errDisabled'),
    COMMANDS_DISABLED: t('agentCommand.errDisabled'),
  }
  if (mapped[code]) {
    // 本地化稳定文案 + 后端原文（字段级原因不丢，例如错误的参数名）。
    const detail =
      backendMessage && !backendMessage.includes(mapped[code]) ? `（${backendMessage}）` : ''
    return { message: `${mapped[code]}${detail}`, code }
  }
  return {
    message: backendMessage || t('agentCommand.failedFallback'),
    code,
  }
}

/**
 * 执行服务端命令（#475）：POST /commands/execute，结果以 command_* 事件进入
 * 消息流（复用既有事件渲染）。命令不进入 PER、不调用 agentApi.chat。
 */
async function handleCommand(line: string) {
  const text = line.trim()
  if (!text || agentStore.isLoading) return
  const commandEpoch = agentStore.identityEpoch
  agentStore.clearMessages()
  agentStore.resetTask()
  stopping.value = false
  lastRunHasReplay.value = null
  forkErrorText.value = ''
  lastForkInfo.value = null

  agentStore.addMessage({
    role: 'user',
    content: text,
    events: [],
    loading: false,
    currentTool: '',
    thinkingText: '',
    planSteps: [],
    planId: '',
    progress: 0,
  })
  agentStore.addMessage({
    role: 'assistant',
    content: '',
    events: [],
    loading: true,
    currentTool: '',
    thinkingText: '',
    planSteps: [],
    planId: '',
    progress: 0,
    startedAt: Date.now(),
  })
  agentStore.setLoading(true)
  scrollToBottom()

  const parsedName = text.replace(/^\//, '').split(/\s+/)[0]?.toLowerCase() || ''
  agentStore.processEvent({
    type: 'command_start',
    content: t('agentCommand.starting', { line: text }),
    command_name: parsedName,
  }, commandEpoch)

  try {
    const res = await commandsApi.execute(text, agentStore.currentSessionId || undefined)
    if (!agentStore.isIdentityEpochCurrent(commandEpoch)) return
    const data = apiUnwrap<CommandExecutionData>(res)
    if (!data) throw new Error('empty command response')
    if (data.success === false || data.status === 'failed') {
      // 端点契约下失败会走非 2xx；这里防御性兜底，绝不把失败伪装成成功。
      agentStore.processEvent({
        type: 'command_error',
        content: data.error_message || t('agentCommand.failedFallback'),
        command_name: data.command || parsedName,
        error_type: data.error_code || 'command_failed',
      }, commandEpoch)
    } else {
      agentStore.processEvent({
        type: 'command_result',
        // issue #498 执行信封：result 是权威结构化结果；旧字段保留一版兼容。
        content: data.result?.content ?? data.content,
        command_name: data.command || parsedName,
        command_data: data.result?.data ?? data.data ?? {},
      }, commandEpoch)
    }
  } catch (err) {
    if (!agentStore.isIdentityEpochCurrent(commandEpoch)) return
    const failure = commandErrorMessage(err)
    agentStore.processEvent({
      type: 'command_error',
      content: failure.message,
      command_name: parsedName,
      error_type: failure.code,
    }, commandEpoch)
  } finally {
    if (agentStore.isIdentityEpochCurrent(commandEpoch)) {
      agentStore.setLoading(false)
      // 命令不是 PER 轮次：收敛后回到 idle，不把任务态留在 running。
      agentStore.setTaskState('idle')
    }
    scrollToBottom()
  }
}

// ── Session Fork（#476）：消息级分叉 / 谱系 / 子会话入口 ───────────────────

/**
 * 边界可用性必须与后端 `session_fork_service._resolve_prefix` 同口径：
 * - USER 边界 = 在该消息之前分叉：前缀须为空或以 ASSISTANT 结尾；
 *   因此「上一条非 SYSTEM 消息仍是 USER」的前缀非法（未答复的连续提问）。
 * - ASSISTANT 边界 = 复制到该消息为止：同一轮内其后、下一个 USER 之前
 *   不得再出现 ASSISTANT（中间消息非法）。
 * 说明：后端 meta_data 不接受也未写入 tool_status/status 标记，不能据此判定。
 * 计算一次（O(n) 倒序扫描）并按消息 id 缓存，避免长历史在模板里 O(n²)。
 */
const invalidBoundaryIds = computed<Set<string>>(() => {
  const invalid = new Set<string>()
  const list = agentStore.messages
  // ASSISTANT：倒序维护"下一个 USER 之前是否已见过 assistant"
  let seenAssistant = false
  for (let i = list.length - 1; i >= 0; i--) {
    const msg = list[i]
    if (msg.role === 'user') {
      seenAssistant = false
      continue
    }
    if (seenAssistant && msg.serverMessageId) invalid.add(msg.serverMessageId)
    seenAssistant = true
  }
  // USER：前缀以 USER 结尾（上一条仍是 USER）则非法
  for (let i = 1; i < list.length; i++) {
    if (list[i].role === 'user' && list[i - 1].role === 'user' && list[i].serverMessageId) {
      invalid.add(list[i].serverMessageId!)
    }
  }
  return invalid
})

function isInvalidBoundary(msg: AgentChatMessage): boolean {
  return !!msg.serverMessageId && invalidBoundaryIds.value.has(msg.serverMessageId)
}

function showForkAction(msg: AgentChatMessage): boolean {
  return !!agentStore.currentSessionId && !!msg.serverMessageId
}

function forkDisabled(msg: AgentChatMessage): boolean {
  return forkBusy.value || agentStore.isLoading || isInvalidBoundary(msg)
}

function forkDisabledTitle(msg: AgentChatMessage): string {
  if (isInvalidBoundary(msg)) return t('agentFork.invalidBoundary')
  if (agentStore.isLoading) return t('agentFork.runningHint')
  if (forkBusy.value) return t('agentFork.forking')
  return forkButtonLabel(msg)
}

/** 边界语义如实标注：USER 边界 = 在该消息之前分叉（消息本身不复制）。 */
function forkButtonLabel(msg: AgentChatMessage): string {
  return msg.role === 'user' ? t('agentFork.forkBefore') : t('agentFork.forkHere')
}

/** 分叉失败原因：按后端稳定 error_code 映射；未知错误保留后端文案/兜底。 */
function forkErrorMessage(err: unknown): string {
  const response = (err as { response?: { status?: number; data?: Record<string, any> } })
    ?.response
  const body = response?.data || {}
  const code = typeof body.error_code === 'string' ? body.error_code : ''
  const mapped: Record<string, string> = {
    FORK_BOUNDARY_INVALID: t('agentFork.errBoundary'),
    FORK_CHECKPOINT_REQUIRED: t('agentFork.errCheckpointRequired'),
    FORK_CHECKPOINT_UNAVAILABLE: t('agentFork.errCheckpointUnavailable'),
    FORK_QUOTA_EXCEEDED: t('agentFork.errQuota'),
    SESSION_NOT_FOUND: t('agentFork.errNotFound'),
    NOT_FOUND: t('agentFork.errNotFound'),
  }
  if (mapped[code]) {
    const detail = typeof body.message === 'string' ? body.message : ''
    return detail ? `${mapped[code]}（${detail}）` : mapped[code]
  }
  if (response?.status === 404) return t('agentFork.errNotFound')
  if (typeof body.message === 'string' && body.message) return body.message
  return t('agentFork.errFailed')
}

/** 从边界消息分叉：成功后刷新列表、跳转子会话并保留 seed 说明。 */
async function handleForkMessage(msg: AgentChatMessage) {
  const sourceId = agentStore.currentSessionId
  if (!sourceId || !msg.serverMessageId || forkBusy.value) return
  if (agentStore.isLoading) {
    message.warning(t('agentFork.runningHint'))
    return
  }
  if (isInvalidBoundary(msg)) return

  const forkEpoch = agentStore.identityEpoch
  forkBusy.value = true
  forkErrorText.value = ''
  const parentTitle = agentStore.currentSession?.title || sourceId
  try {
    const res = await sessionsApi.fork(sourceId, { message_id: msg.serverMessageId })
    if (!agentStore.isIdentityEpochCurrent(forkEpoch)) return
    const data = apiUnwrap<SessionForkData>(res)
    if (!data?.id) throw new Error('fork response missing session id')

    lastForkInfo.value = {
      parentTitle,
      copied: data.copied_message_count,
      isSeeded: data.is_seeded,
    }
    await refreshSessions()
    if (!agentStore.isIdentityEpochCurrent(forkEpoch)) return
    // 取消任何在途的会话切换加载，避免旧响应覆盖子会话现场。
    const forkSeq = ++sessionLoadSeq
    agentStore.setCurrentSession(data.id)
    const isCurrentFork = () =>
      forkSeq === sessionLoadSeq && agentStore.currentSessionId === data.id
    try {
      await loadSessionMessages(data.id, isCurrentFork)
      await loadLineage(data.id, isCurrentFork)
    } catch {
      // 分叉本身已成功：内容加载失败单独如实提示，绝不回滚成"分叉失败"。
      if (isCurrentFork()) forkErrorText.value = t('agentFork.childLoadFailed')
    }
    if (showChildren.value) void loadChildren()
  } catch (err) {
    forkErrorText.value = forkErrorMessage(err)
  } finally {
    forkBusy.value = false
    scrollToBottom()
  }
}

/** 谱系详情：祖先链 + 父缺失/截断标记（父会话删除后仍可查）。 */
async function loadLineage(sessionId: string, isCurrent?: () => boolean) {
  try {
    const res = await sessionsApi.lineage(sessionId)
    // 会话已切换：丢弃旧响应，避免谱系徽标展示上一个会话的祖先链。
    if (isCurrent && !isCurrent()) return
    currentLineage.value = apiUnwrap<SessionLineageData>(res) || null
  } catch {
    // 谱系查询失败不阻塞会话切换：徽标退回列表字段（父 id 仍可见）。
    if (!isCurrent || isCurrent()) currentLineage.value = null
  }
}

/** 列表按 parent_session_id 过滤（「查看分叉」入口）。 */
async function loadChildren() {
  const sessionId = agentStore.currentSessionId
  const requestSeq = ++childrenRequestSeq
  if (!sessionId) {
    children.value = []
    return
  }
  childrenLoading.value = true
  childrenError.value = false
  try {
    const res = await agentApi.listSessions({
      parent_session_id: sessionId,
      page: 1,
      page_size: 50,
    })
    if (requestSeq !== childrenRequestSeq || agentStore.currentSessionId !== sessionId) return
    const data = apiUnwrap<{ sessions: AgentSession[] }>(res)
    children.value = Array.isArray(data?.sessions) ? data.sessions : []
  } catch {
    if (requestSeq !== childrenRequestSeq || agentStore.currentSessionId !== sessionId) return
    // 加载失败与"没有分叉"是两回事：如实区分，避免误导用户以为没有子会话。
    children.value = []
    childrenError.value = true
  } finally {
    if (requestSeq === childrenRequestSeq) childrenLoading.value = false
  }
}

async function openChildSession(sessionId: string) {
  showChildren.value = false
  await handleSessionChange(sessionId)
}

/** 刷新会话列表（分叉后让子会话出现在下拉/谱系查询中）。 */
async function refreshSessions() {
  const requestEpoch = agentStore.identityEpoch
  try {
    const res = await agentApi.listSessions({ page: 1, page_size: 50 })
    if (!agentStore.isIdentityEpochCurrent(requestEpoch)) return
    const data = apiUnwrap<{ sessions: AgentSession[] }>(res)
    if (Array.isArray(data?.sessions)) agentStore.setSessions(data.sessions)
  } catch {
    // 列表刷新失败不阻塞分叉跳转（子会话仍可通过详情载入）
  }
}

/** 载入会话历史消息：保留服务端消息 id（分叉边界标识）。 */
async function loadSessionMessages(
  sessionId: string,
  isCurrent?: () => boolean,
): Promise<AgentSessionDetail | null> {
  const requestEpoch = agentStore.identityEpoch
  const res = await agentApi.getSession(sessionId)
  // 会话或身份已切换：丢弃旧响应，避免覆盖新上下文的消息流。
  if (!agentStore.isIdentityEpochCurrent(requestEpoch) || (isCurrent && !isCurrent())) {
    return null
  }
  const detail = apiUnwrap<AgentSessionDetail>(res)
  if (detail?.config) agentStore.updateConfig(detail.config)
  const raw = Array.isArray(detail?.messages) ? detail.messages : []
  const mapped: AgentChatMessage[] = []
  for (const item of raw) {
    // SYSTEM 消息不是合法分叉边界，也不作为对话气泡展示。
    if (item.message_type === 'system') continue
    mapped.push({
      role: item.message_type === 'user' ? 'user' : 'assistant',
      content: item.content || '',
      events: [],
      loading: false,
      currentTool: '',
      thinkingText: '',
      planSteps: [],
      planId: '',
      progress: 0,
      serverMessageId: item.id,
    })
  }
  agentStore.setMessages(mapped)
  return detail || null
}

function scrollToBottom() {
  nextTick(() => {
    if (centerPanel.value) {
      centerPanel.value.scrollTop = centerPanel.value.scrollHeight
    }
  })
}

function buildSessionlessHistory(
  msgs: typeof agentStore.messages,
): Array<{ role: 'user' | 'assistant'; content: string }> {
  const pairs: Array<{ role: 'user' | 'assistant'; content: string }> = []
  let pendingUser: { role: 'user'; content: string } | null = null
  for (const m of msgs) {
    if (m.role === 'user') {
      const trimmed = typeof m.content === 'string' ? m.content.trim() : ''
      pendingUser =
        trimmed.length > 0 && !trimmed.startsWith('/') && !m.isCommand
          ? { role: 'user', content: m.content }
          : null
      continue
    }
    if (m.role === 'assistant' && pendingUser) {
      const trimmed = typeof m.content === 'string' ? m.content.trim() : ''
      const hasFailedEvent = Array.isArray(m.events)
        ? m.events.some((e) => e.type === 'error' || e.type === 'run_cancelled')
        : false
      if (
        !m.loading &&
        !m.isCommand &&
        !m.clientTerminal &&
        trimmed.length > 0 &&
        !hasFailedEvent
      ) {
        pairs.push(pendingUser, { role: 'assistant', content: m.content })
      }
      pendingUser = null
    }
  }
  return pairs.slice(-20)
}

async function handleSend(query: string, refs?: ReferencedDoc[]) {
  if (agentStore.isLoading || !query.trim()) return
  const runEpoch = agentStore.identityEpoch

  const priorHistory = agentStore.currentSessionId
    ? []
    : buildSessionlessHistory(agentStore.messages)

  agentStore.resetTask()
  stopping.value = false
  lastRunHasReplay.value = null

  // Add user message（@引用随消息落账，供回溯）
  agentStore.addMessage({
    role: 'user',
    content: query,
    events: [],
    loading: false,
    currentTool: '',
    thinkingText: '',
    planSteps: [],
    planId: '',
    progress: 0,
    references: refs,
  })

  // Add assistant placeholder（startedAt：计时器起点）
  agentStore.addMessage({
    role: 'assistant',
    content: '',
    events: [],
    loading: true,
    currentTool: '',
    thinkingText: '',
    planSteps: [],
    planId: '',
    progress: 0,
    startedAt: Date.now(),
  })

  agentStore.setLoading(true)
  scrollToBottom()

  const chatController = new AbortController()
  currentChatController = chatController

  try {
    await agentApi.chat(
      query,
      (event: AgentEvent) => {
        agentStore.processEvent(event, runEpoch)
        scrollToBottom()
      },
      {
        signal: chatController.signal,
        sessionId: agentStore.currentSessionId || undefined,
        ...(priorHistory.length > 0 ? { history: priorHistory } : {}),
        enableTools: agentStore.config.enable_tools,
        enablePlanning: agentStore.config.enable_planning,
        enableReflection: agentStore.config.enable_reflection,
        enableMemory: agentStore.config.enable_memory,
        enableThinking: agentStore.config.enable_thinking,
        model: agentStore.config.model,
        temperature: agentStore.config.temperature,
        disabledTools: agentStore.config.disabled_tools,
        systemPromptOverride: agentStore.config.system_prompt_override,
        // HITL：面板选择的审批模式随运行上送（与保存配置同源）
        approvalMode: agentStore.config.approval_mode,
        // @引用（体验第四波）：引用文档 id 上送，后端注入 planner 上下文
        referencedDocumentIds: refs?.map((r) => r.id),
      },
    )
  } catch (e: unknown) {
    if (!agentStore.isIdentityEpochCurrent(runEpoch)) return
    // AbortError is expected when user clicks stop
    if (e instanceof DOMException && e.name === 'AbortError') {
      agentStore.updateLastAssistant((msg) => {
        if (!msg.content) msg.content = t('agent.run.stoppedContent')
        msg.clientTerminal = 'stopped'
        msg.loading = false
        msg.endedAt = Date.now()  // 计时：客户端断流也是终态
      })
    } else {
      const errMsg = e instanceof Error ? e.message : String(e)
      agentStore.updateLastAssistant((msg) => {
        msg.content = t('agent.run.errorMessage', { message: errMsg || t('agent.run.connectFailed') })
        msg.clientTerminal = 'error'
        msg.loading = false
        msg.endedAt = Date.now()  // 计时：连接失败也是终态
      })
    }
  } finally {
    if (currentChatController === chatController) currentChatController = null
    if (agentStore.isIdentityEpochCurrent(runEpoch)) {
      agentStore.setLoading(false)
      stopping.value = false
      if (stopFallbackTimer) {
        clearTimeout(stopFallbackTimer)
        stopFallbackTimer = null
      }
      // 跑完之后：回读 has_replay 决定是否亮「查看回放」入口（旁路，不阻塞收尾）
      void refreshReplayFlag()
    }
    scrollToBottom()
  }
}

/**
 * HITL 停止：先请求**服务端**协作式取消（POST /tasks/{id}/cancel），流内等
 * run_cancelled/done 收敛；取消通道不可用才退回客户端断流（如实的能力边界，
 * 不假装服务端已受理）。无任务上下文（checkpoint 未接）时直接客户端断流。
 */
function handleStop() {
  const taskId = agentStore.taskId
  if (!taskId) {
    fallbackAbort()
    return
  }
  stopping.value = true
  const stopEpoch = agentStore.identityEpoch
  agentApi.cancelTask(taskId).catch(() => {
    // 503（取消通道不可用）等：如实退回断流
    fallbackAbort(stopEpoch)
  })
  // 兜底：run 卡在长调用里（工具/LLM 不中断，等它返回检查点）——给收敛窗口，
  // 超时仍未收敛才硬断流（UI 不无限等下去）。
  if (stopFallbackTimer) clearTimeout(stopFallbackTimer)
  stopFallbackTimer = setTimeout(() => {
    stopFallbackTimer = null
    if (agentStore.isIdentityEpochCurrent(stopEpoch) && agentStore.isLoading) {
      fallbackAbort(stopEpoch)
    }
  }, 15000)
}

function fallbackAbort(expectedEpoch = agentStore.identityEpoch) {
  if (!agentStore.isIdentityEpochCurrent(expectedEpoch)) return
  currentChatController?.abort()
  currentChatController = null
  agentStore.setLoading(false)
  stopping.value = false
  agentStore.updateLastAssistant((msg) => {
    msg.loading = false
    msg.endedAt = Date.now()  // 计时：硬断流也是终态
    msg.clientTerminal = 'stopped'
  })
}

/**
 * HITL 审批应答：approve/deny/改指令 → 消费续跑 SSE（事件与 chat 同契约）。
 * 409/404 = 现场已变（已被应答/取消/超时）→ 刷新权威状态回到现场。
 */
async function handleApprovalDecide(payload: {
  decision: 'approve' | 'deny'
  modifiedInstruction?: string
  note?: string
}) {
  const taskId = agentStore.taskId
  if (!taskId || approvalBusy.value) return
  const runEpoch = agentStore.identityEpoch
  // 批次 53 动作绑定：待审批参数指纹必须在乐观清卡前捕获（应答随 approval_id 回传）。
  const approvalId = agentStore.pendingApproval?.args_hash
  approvalBusy.value = true
  const controller = new AbortController()
  currentChatController = controller
  // 队列模式：审批受理即由 worker 接管执行——乐观切 running（仅限等待态）。
  if (
    agentStore.taskState === 'waiting_approval' ||
    agentStore.taskState === 'waiting_plan_approval'
  ) {
    agentStore.setTaskState('running')
  }
  agentStore.setLoading(true)
  // 乐观清除卡片：续跑若再次暂停，approval_required 事件会重建；失败则由刷新恢复。
  agentStore.setPendingApproval(null)
  try {
    await agentApi.decideApproval(
      taskId,
      {
        decision: payload.decision,
        approval_id: approvalId || undefined,
        modified_instruction: payload.modifiedInstruction,
        note: payload.note,
      },
      (event: AgentEvent) => {
        agentStore.processEvent(event, runEpoch)
        scrollToBottom()
      },
      { signal: controller.signal },
    )
  } catch {
    if (!agentStore.isIdentityEpochCurrent(runEpoch)) return
    message.error(t('agent.run.approvalFailed'))
    await refreshTaskState(taskId)
  } finally {
    approvalBusy.value = false
    if (currentChatController === controller) currentChatController = null
    if (agentStore.isIdentityEpochCurrent(runEpoch)) {
      agentStore.setLoading(false)
      // 审批续跑收敛后同款回读（续跑是新的 run 收敛点）
      void refreshReplayFlag()
    }
    scrollToBottom()
  }
}

/**
 * A：运行中转向——把一句指导提交给 running / waiting_approval 的任务。
 * 不打断当前步骤；后端在下一个步边界消费并注入后续步骤提示词。
 * 成功：本地乐观落账（"已发送指导"时间线条目），生效留痕由后端
 * steer_applied 事件（当前流或审批恢复流）承担。失败按诚实文案提示：
 * 429=缓冲满 / 409=状态不符 / 503=通道不可用 / 网络失败。
 */
async function handleSteer(text: string) {
  const taskId = agentStore.taskId
  if (!taskId || !text.trim() || steerBusy.value) return
  const requestEpoch = agentStore.identityEpoch
  steerBusy.value = true
  try {
    const res = await agentApi.steerTask(taskId, text)
    if (!agentStore.isIdentityEpochCurrent(requestEpoch)) return
    const data = apiUnwrap<{ message?: string }>(res)
    agentStore.addSteerSent(text)
    if (data?.message) message.success(data.message)
  } catch (err: unknown) {
    if (!agentStore.isIdentityEpochCurrent(requestEpoch)) return
    const resp = (err as {
      response?: { status?: number; data?: { message?: unknown; detail?: unknown } }
    })?.response
    const status = resp?.status
    const detail = resp?.data?.message ?? resp?.data?.detail
    if (status === 429) {
      message.warning(t('hitl.steerFull'))
    } else if (status && detail) {
      // 409/503 等：后端 AppError 的诚实文案原样呈现（请求带 X-Silent-Error）
      message.error(String(detail))
    } else {
      message.error(t('hitl.steerFailed'))
    }
  } finally {
    steerBusy.value = false
  }
}

/**
 * B：计划审批应答（approve / edit / reject）→ 消费续跑 SSE（事件同 chat 契约）。
 * - reject#2（重规划机会用尽）：后端回 JSON 终态 rejected（无流可续）——如实收敛现场；
 * - 422（非法编辑）/409（现场已变）：按详情提示 + 刷新权威状态。
 */
async function handlePlanApprovalDecide(payload: {
  decision: 'approve' | 'edit' | 'reject'
  edited_steps?: PlanStepEdit[]
  note?: string
}) {
  const taskId = agentStore.taskId
  if (!taskId || planApprovalBusy.value) return
  const runEpoch = agentStore.identityEpoch
  // 批次 53 动作绑定：待审批计划 id 必须在乐观清卡前捕获（应答随 plan_id 回传）。
  const planId = agentStore.pendingPlanApproval?.plan_id
  planApprovalBusy.value = true
  const controller = new AbortController()
  currentChatController = controller
  // 队列模式：审批受理即由 worker 接管执行——乐观切 running（仅限等待态）。
  if (
    agentStore.taskState === 'waiting_approval' ||
    agentStore.taskState === 'waiting_plan_approval'
  ) {
    agentStore.setTaskState('running')
  }
  agentStore.setLoading(true)
  // 乐观清卡：续跑若再次暂停（reject#1 重规划后 / 下一版计划），
  // plan_approval_required 事件会重建；失败则由刷新恢复。
  agentStore.setPendingPlanApproval(null)
  try {
    const outcome = await agentApi.decidePlanApproval(
      taskId,
      {
        decision: payload.decision,
        plan_id: planId || undefined,
        edited_steps: payload.edited_steps,
        note: payload.note,
      },
      (event: AgentEvent) => {
        agentStore.processEvent(event, runEpoch)
        scrollToBottom()
      },
      { signal: controller.signal },
    )
    if (!agentStore.isIdentityEpochCurrent(runEpoch)) return
    if (!outcome.streamed) {
      // 终态拒绝：决定已被受理并导致终态——如实告知，不用流装完成。
      agentStore.setTaskState('rejected')
      message.info(outcome.message || t('hitl.planRejectedMessage'))
      await refreshTaskState(taskId)
    }
  } catch (err: unknown) {
    if (!agentStore.isIdentityEpochCurrent(runEpoch)) return
    const e = err as { status?: number; detail?: string }
    if (e?.status === 422) {
      message.error(e.detail || t('hitl.planEditInvalid'))
    } else {
      message.error(t('hitl.planFailed'))
    }
    await refreshTaskState(taskId)
  } finally {
    planApprovalBusy.value = false
    if (currentChatController === controller) currentChatController = null
    if (agentStore.isIdentityEpochCurrent(runEpoch)) agentStore.setLoading(false)
    scrollToBottom()
  }
}

/** 从权威接口刷新任务现场（审批冲突/提交失败后的恢复路径）。 */
async function refreshTaskState(taskId: string) {
  const requestEpoch = agentStore.identityEpoch
  try {
    const res = await agentApi.getTask(taskId)
    if (!agentStore.isIdentityEpochCurrent(requestEpoch)) return
    // F2：request 拦截器返回完整 AxiosResponse，信封在 res.data = {success, data}
    const data = apiUnwrap<AgentTaskView>(res)
    if (!data) return
    agentStore.setTaskState(data.state)
    if (data.state === 'waiting_approval' && data.approval) {
      agentStore.setTaskId(taskId)
      agentStore.setPendingApproval(data.approval)
    } else if (data.state === 'waiting_plan_approval' && data.plan_approval) {
      // B：回到计划审批现场
      agentStore.setTaskId(taskId)
      agentStore.setPendingPlanApproval(data.plan_approval)
      agentStore.setPendingApproval(null)
    } else {
      agentStore.setPendingApproval(null)
      agentStore.setPendingPlanApproval(null)
    }
  } catch {
    // 刷新失败不覆盖已有现场（保持现状，下一次操作再试）
  }
}

/** 刷新/重连后回到审批现场（消费既有 GET task + 持久化的 last task id）。
 *  HITL 工具审批与 B 计划审批两种现场都恢复。 */
async function restorePendingApproval() {
  const requestEpoch = agentStore.identityEpoch
  const last = agentStore.loadPersistedTaskId()
  if (!last) return
  try {
    const res = await agentApi.getTask(last)
    if (!agentStore.isIdentityEpochCurrent(requestEpoch)) return
    // F2：读信封内层（res.data = {success, data}；此前读 res.data 导致
    // data.state 恒 undefined，刷新后审批卡永不恢复——浏览器验收实锤）
    const data = apiUnwrap<AgentTaskView>(res)
    if (data?.state === 'waiting_approval' && data.approval) {
      agentStore.setTaskId(last)
      agentStore.setTaskState('waiting_approval')
      agentStore.setPendingApproval(data.approval)
    } else if (data?.state === 'waiting_plan_approval' && data.plan_approval) {
      // B：计划审批现场恢复
      agentStore.setTaskId(last)
      agentStore.setTaskState('waiting_plan_approval')
      agentStore.setPendingPlanApproval(data.plan_approval)
    } else if (
      data &&
      ['completed', 'cancelled', 'failed', 'abandoned', 'rejected'].includes(data.state)
    ) {
      agentStore.setTaskId(null) // 陈旧指针：清掉
    }
  } catch {
    if (!agentStore.isIdentityEpochCurrent(requestEpoch)) return
    // 任务不存在/无权（过期清理等）→ 清掉陈旧指针
    agentStore.setTaskId(null)
  }
}

// reset 时断流并清掉页面私有任务现场；共享 store 的旧回写由 epoch 拒绝。
watch(
  () => agentStore.identityEpoch,
  () => {
    currentChatController?.abort()
    currentChatController = null
    replayOpen.value = false
    replayTaskId.value = ''
    replayData.value = null
    replayLoading.value = false
    replayError.value = ''
    lastRunHasReplay.value = null
    showTasks.value = false
    recentTasks.value = []
    // ?id= 也是任务作用域现场，不能随组织重挂载带进下一身份。
    if (route?.query?.id) syncRouteTaskId(null)
  },
  { flush: 'sync' },
)

// 组件卸载时中止进行中的 Agent SSE 流，防止请求悬挂
onUnmounted(() => {
  window.removeEventListener('resize', handleViewportResize)
  currentChatController?.abort()
  currentChatController = null
  if (stopFallbackTimer) {
    clearTimeout(stopFallbackTimer)
    stopFallbackTimer = null
  }
})

// ── 回放消费面：入口 / 时间线 / 任务记录 / 深链 ────────────────────────────────

/** 运行收敛后回读权威 has_replay：只有"真有回放"才亮入口（不虚标、不空跳）。 */
async function refreshReplayFlag() {
  const requestEpoch = agentStore.identityEpoch
  const taskId = agentStore.taskId
  if (!taskId) {
    lastRunHasReplay.value = null
    return
  }
  try {
    const res = await agentApi.getTask(taskId)
    if (!agentStore.isIdentityEpochCurrent(requestEpoch)) return
    // SEAM-3：拦截器返回完整 AxiosResponse，信封在 res.data = {success, data} → apiUnwrap 解一层
    lastRunHasReplay.value = !!apiUnwrap<AgentTaskView>(res)?.has_replay
  } catch {
    if (agentStore.isIdentityEpochCurrent(requestEpoch)) lastRunHasReplay.value = null
  }
}

/** 回放入口显示条件：最新一条助手消息 + 非加载中 + 该运行确有回放数据。 */
function showReplayEntry(idx: number, msg: AgentChatMessage): boolean {
  return (
    lastRunHasReplay.value === true &&
    idx === agentStore.messages.length - 1 &&
    msg.role === 'assistant' &&
    !msg.loading &&
    !!agentStore.taskId
  )
}

/** 批次十：completed run 可提议为组织技能（与回放标记解耦）。 */
function canSaveCurrentRun(idx: number, msg: AgentChatMessage): boolean {
  return (
    agentStore.taskState === 'completed' &&
    idx === agentStore.messages.length - 1 &&
    msg.role === 'assistant' &&
    !msg.loading &&
    !!agentStore.taskId
  )
}

/** 默认技能名：本次任务查询（任务列表传入）或最后一条用户消息，压成单行 ≤100。 */
function defaultSkillName(taskQuery?: string): string {
  const lastUser = [...agentStore.messages].reverse().find((m) => m.role === 'user')?.content || ''
  const normalized = (taskQuery || lastUser).replace(/\s+/g, ' ').trim()
  return normalized.slice(0, 100)
}

function openSaveSkill(taskId: string, taskQuery?: string) {
  if (!taskId) return
  saveSkillTaskId.value = taskId
  saveSkillName.value = defaultSkillName(taskQuery)
  saveSkillVisible.value = true
}

function handleTaskSaveSkill(task: AgentTaskListItem) {
  showTasks.value = false
  openSaveSkill(task.task_id, task.query)
}

async function handleSkillSaved() {
  saveSkillVisible.value = false
  if (router) {
    await router.push('/organization-skills?pending=1')
  }
}

/** URL 深链同步：?id=<task_id> 可刷新/分享直达；关闭面板时清掉。 */
function syncRouteTaskId(taskId: string | null) {
  if (!router || !route) return
  const q: Record<string, any> = { ...(route.query || {}) }
  if (taskId) q.id = taskId
  else delete q.id
  router.replace({ query: q }).catch(() => {})
}

/** 打开回放时间线（入口按钮 / 任务记录 / 深链三处共用）。 */
async function openReplay(taskId: string) {
  const requestEpoch = agentStore.identityEpoch
  replayOpen.value = true
  replayTaskId.value = taskId
  replayData.value = null
  replayError.value = ''
  replayLoading.value = true
  syncRouteTaskId(taskId)
  try {
    const res = await agentApi.getReplay(taskId)
    if (!agentStore.isIdentityEpochCurrent(requestEpoch)) return
    replayData.value = apiUnwrap<ReplayTimelineData>(res) || null
    if (!replayData.value) replayError.value = 'not_found'
  } catch (e: any) {
    if (!agentStore.isIdentityEpochCurrent(requestEpoch)) return
    // 404（REPLAY_NOT_FOUND / TASK_NOT_FOUND）→ 诚实空态；其余 → 加载失败
    replayError.value = e?.response?.status === 404 ? 'not_found' : 'failed'
  } finally {
    if (agentStore.isIdentityEpochCurrent(requestEpoch)) replayLoading.value = false
  }
}

function closeReplay() {
  replayOpen.value = false
  replayData.value = null
  replayError.value = ''
  syncRouteTaskId(null)
}

/** 任务记录（列表带 has_replay：完成态标出「有回放可看」）。 */
async function loadRecentTasks() {
  const requestEpoch = agentStore.identityEpoch
  tasksLoading.value = true
  try {
    const res = await agentApi.listTasks({ page: 1, page_size: 10 })
    if (!agentStore.isIdentityEpochCurrent(requestEpoch)) return
    recentTasks.value = apiUnwrap<{ tasks: AgentTaskListItem[] }>(res)?.tasks || []
  } catch {
    if (!agentStore.isIdentityEpochCurrent(requestEpoch)) return
    recentTasks.value = []
    message.error(t('agentTasks.loadFailed'))
  } finally {
    if (agentStore.isIdentityEpochCurrent(requestEpoch)) tasksLoading.value = false
  }
}

watch(showTasks, (visible) => {
  if (visible) loadRecentTasks()
})

function handleTaskReplayClick(taskId: string) {
  showTasks.value = false
  openReplay(taskId)
}

// 回放深链：URL ?id=<task_id>（通知点击/分享/刷新）→ 打开时间线（诚实空态兜底）。
// F2：watch 而非一次性 onMounted——页面**已挂载**时再点别的通知只变 query
// （同路由、组件不重挂），必须照样切到新任务。
watch(
  () => route?.query?.id,
  (newId) => {
    if (typeof newId === 'string' && newId) {
      // 面板已展示同一任务则不重复请求（openReplay 回写 URL 不算切换）
      if (!(replayOpen.value && replayTaskId.value === newId)) {
        void openReplay(newId)
      }
    } else if (replayOpen.value) {
      // 深链被移除（浏览器后退等）→ 同步收起面板
      closeReplay()
    }
  },
  { immediate: true },
)

// 聊天页接力：?prompt= 填入 Agent 输入框（不自动发送）。消费后清掉参数，
// 避免刷新/后退重复填充；其余 query（如回放 id）原样保留。
const initialPrompt = ref('')
watch(
  () => route?.query?.prompt,
  (prompt) => {
    // 只在 Agent 路由上消费（离场过渡期间仍挂载的实例不得响应下一路由的参数）
    if (route?.name !== 'Agent' || typeof prompt !== 'string') return
    if (prompt.trim()) initialPrompt.value = prompt
    if (!router || !route) return
    const q: Record<string, any> = { ...(route.query || {}) }
    delete q.prompt
    router.replace({ query: q }).catch(() => {})
  },
  { immediate: true },
)

async function handleSessionChange(sessionId: string | null) {
  const requestSeq = ++sessionLoadSeq
  agentStore.setCurrentSession(sessionId)
  forkErrorText.value = ''
  lastForkInfo.value = null
  currentLineage.value = null
  if (!sessionId) {
    agentStore.clearMessages()
    children.value = []
    return
  }
  // issue #476：载入历史消息（服务端 id 是消息级分叉入口与边界判定的依据）。
  // 运行中不覆盖当前消息流（流结束后再切换会话即可）。
  if (agentStore.isLoading) return
  const isCurrent = () =>
    requestSeq === sessionLoadSeq && agentStore.currentSessionId === sessionId
  try {
    const detail = await loadSessionMessages(sessionId, isCurrent)
    if (!detail || !isCurrent()) return
    if (detail.is_fork) await loadLineage(sessionId, isCurrent)
  } catch (e) {
    if (isCurrent()) message.error(t('agent.run.loadSessionsFailed'))
  }
}

/** E2：「清空」仅清空当前会话在界面的消息显示，须二次确认（不删服务端历史） */
async function handleClearMessages() {
  const requestEpoch = agentStore.identityEpoch
  const confirmed = await confirmDangerousAction(
    t('agent.clearConfirmTitle'),
    t('agent.clearConfirm'),
  )
  if (!confirmed || !agentStore.isIdentityEpochCurrent(requestEpoch)) return
  agentStore.clearMessages()
}

async function handleSessionDelete(sessionId: string) {
  const requestEpoch = agentStore.identityEpoch
  const session = agentStore.sessions.find((s) => s.id === sessionId)
  const confirmed = await confirmDangerousAction(
    t('agent.deleteSessionConfirmTitle'),
    t('agent.deleteSessionConfirm', { title: session?.title || sessionId }),
  )
  if (!confirmed || !agentStore.isIdentityEpochCurrent(requestEpoch)) return
  try {
    await agentApi.deleteSession(sessionId)
    if (!agentStore.isIdentityEpochCurrent(requestEpoch)) return
    agentStore.setSessions(agentStore.sessions.filter((s) => s.id !== sessionId))
    if (agentStore.currentSessionId === sessionId) {
      agentStore.setCurrentSession(null)
      agentStore.clearMessages()
    }
    message.success(t('agent.run.sessionDeleted'))
  } catch (e) {
    if (agentStore.isIdentityEpochCurrent(requestEpoch)) message.error(t('agent.run.deleteSessionFailed'))
  }
}

async function handleNewSession() {
  const requestEpoch = agentStore.identityEpoch
  try {
    const res = await agentApi.createSession('New Agent Session')
    if (!agentStore.isIdentityEpochCurrent(requestEpoch)) return
    // 创建端点只回 {success, data:{id, title}}（agent.py:585-591），真载荷用
    // apiUnwrap 解一层；旧实现把整个信封当会话对象 → 幻影「Untitled ()」项（选中即
    // 404）、currentSessionId 失效（B26）
    const session = apiUnwrap<{ id: string; title: string }>(res)
    if (session?.id) {
      agentStore.setSessions([
        { ...session, message_count: 0, created_at: '', updated_at: '' } as AgentSession,
        ...agentStore.sessions,
      ])
      agentStore.setCurrentSession(session.id)
      agentStore.clearMessages()
      lastForkInfo.value = null
      forkErrorText.value = ''
      message.success(t('agent.run.sessionCreated'))
    }
  } catch (e) {
    if (agentStore.isIdentityEpochCurrent(requestEpoch)) message.error(t('agent.run.createSessionFailed'))
  }
}

let configSaveSeq = 0
async function handleConfigApply(config: typeof agentStore.config) {
  const seq = ++configSaveSeq
  const previous = JSON.parse(JSON.stringify(agentStore.config))
  agentStore.updateConfig(config)
  try {
    const res = await agentApi.updateConfig(config)
    // 迟到响应不得覆盖更新的保存：只让最后一次落地
    if (seq !== configSaveSeq) return
    // 以服务端合并后的配置为准（高危工具的强制禁单会回加）
    const saved = apiUnwrap<typeof agentStore.config>(res)
    if (saved && typeof saved === 'object') agentStore.updateConfig(saved)
  } catch {
    if (seq !== configSaveSeq) return
    // 保存失败不得伪装成功：回滚本地状态并如实提示（请求已静默，不重复弹）
    agentStore.updateConfig(previous)
    message.error(t('agent.configSaveFailed'))
  }
}

// 批次七：工件右栏与配置栏共用同一右栏位——打开一个必须收起另一个。
function toggleArtifacts() {
  const next = !showArtifacts.value
  showArtifacts.value = next
  if (next) {
    showConfig.value = false
    showWorkspace.value = false
  }
}
// 批次五十八：工作区右栏与配置/工件互斥。
function toggleWorkspace() {
  const next = !showWorkspace.value
  showWorkspace.value = next
  if (next) {
    showConfig.value = false
    showArtifacts.value = false
  }
}
// 配置栏同样占用右栏位：打开时收起工件/工作区。
function toggleConfig() {
  const next = !showConfig.value
  showConfig.value = next
  if (next) {
    showArtifacts.value = false
    showWorkspace.value = false
  }
}
// Load initial data — wrap in try/catch to prevent errors from
// propagating through Suspense and triggering the ErrorBoundary.
onMounted(async () => {
  window.addEventListener('resize', handleViewportResize)
  try {
    await loadInit()
    // HITL：刷新/重连后回到审批现场（last task id 持久化 + 权威状态）
    await restorePendingApproval()
    // 回放深链由 setup 里的 route watch（immediate）统一处理——含已挂载后切换（F2）
  } catch (e) {
    console.error('[Agent] onMounted error:', e)
    initError.value = true
    initLoading.value = false
  }
})

async function reloadInit() {
  initError.value = false
  await loadInit()
}

async function loadInit() {
  const requestEpoch = agentStore.identityEpoch
  initLoading.value = true
  initError.value = false
  try {
    const [toolsRes, sessionsRes, configRes] = await Promise.all([
      agentApi.listTools(),
      agentApi.listSessions(),
      agentApi.getConfig(),
    ])
    if (!agentStore.isIdentityEpochCurrent(requestEpoch)) return
    // 三个端点均为 {success, data} 信封（agent.py:450-472 工具数组在 data、
    // :500-556 会话在 data.sessions、:696-710 配置在 data）——统一经
    // apiUnwrap 解一层。旧实现把信封当载荷 →
    // 工具列表永不下发（「工具: 0/0」）、会话下拉恒空、整信封写入
    // store.config（B22/B23/B24，同族嵌套漂移）
    const toolsData = apiUnwrap<ToolInfo[]>(toolsRes)
    const sessionsData = apiUnwrap<{ sessions: AgentSession[] }>(sessionsRes)
    const configData = apiUnwrap<AgentConfig>(configRes)
    if (Array.isArray(toolsData)) agentStore.tools = toolsData
    if (Array.isArray(sessionsData?.sessions)) agentStore.setSessions(sessionsData.sessions)
    if (configData && typeof configData === 'object') agentStore.updateConfig(configData)
    // 服务端能力：终端默认关闭时不展示入口（此前点了才报 TERMINAL_ENABLED=false）
    const caps = (configRes?.data as { capabilities?: AgentConfigCapabilities } | undefined)
      ?.capabilities
    agentStore.terminalEnabled = caps?.terminal_enabled === true
    agentStore.enforcedDisabledTools = Array.isArray(caps?.enforced_disabled_tools)
      ? caps.enforced_disabled_tools
      : []
  } catch (e) {
    if (!agentStore.isIdentityEpochCurrent(requestEpoch)) return
    initError.value = true
    try { message.error(t('agent.run.initFailed')) } catch { /* provider not ready */ }
  } finally {
    if (agentStore.isIdentityEpochCurrent(requestEpoch)) initLoading.value = false
  }
}
</script>

<style scoped>
/* 注：retry-hint 行与 run-report 折叠块已抽为共享组件
   （components/agent/RetryHintLine.vue / RunReportBlock.vue，issue #289），
   样式随组件走，本页与聊天页 Agent 模式共用同一实现。 */
.agent-page {
  display: flex;
  flex-direction: column;
  height: 100%;
  background: var(--bg-primary, #fff);
}

.dark .agent-page {
  background: var(--bg-primary-dark, #0f172a);
}

/* Header */
.agent-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 16px;
  border-bottom: 1px solid var(--border-color, #e5e7eb);
  gap: 12px;
  flex-shrink: 0;
}

.dark .agent-header {
  border-color: var(--border-color-dark, #1e293b);
}

.header-left {
  display: flex;
  align-items: center;
  gap: 8px;
}

.header-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary, #111827);
  margin: 0;
}

.dark .header-title { color: var(--text-primary-dark, #f9fafb); }

.loading-overlay {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  width: 100%;
  gap: 16px;
}

.loading-text {
  font-size: 13px;
  color: #94a3b8;
}

.error-overlay {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  width: 100%;
  gap: 12px;
}

.error-icon {
  font-size: 32px;
}

.error-text {
  font-size: 13px;
  color: #94a3b8;
}

.header-badge {
  font-size: 10px;
  background: linear-gradient(135deg, #3b82f6, #2563eb);
  color: white;
  padding: 2px 8px;
  border-radius: 6px;
  font-weight: 500;
}

.header-center { flex: 1; display: flex; justify-content: center; align-items: center; gap: 8px; }

/* issue #476：谱系徽标（hover 原生 tooltip 展示父/根/边界详情） */
.lineage-badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 6px;
  font-size: 10px;
  color: #1d4ed8;
  background: rgba(37, 99, 235, 0.1);
  border: 1px solid rgba(37, 99, 235, 0.3);
  cursor: help;
  white-space: nowrap;
}

.dark .lineage-badge {
  color: #93c5fd;
  background: rgba(37, 99, 235, 0.2);
  border-color: rgba(37, 99, 235, 0.45);
}

.lineage-parent {
  max-width: 140px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  opacity: 0.85;
}

/* issue #476：「查看分叉」列表（parent_session_id 过滤） */
.fork-children-panel {
  min-width: 200px;
  max-width: 320px;
}

.fork-children-title {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-tertiary, #9ca3af);
  margin-bottom: 6px;
}

.fork-children-state {
  font-size: 12px;
  color: var(--text-tertiary, #9ca3af);
  padding: 6px 4px;
}

.fork-child-item {
  display: flex;
  flex-direction: column;
  gap: 2px;
  width: 100%;
  text-align: left;
  border: none;
  border-radius: 6px;
  background: none;
  padding: 6px 8px;
  cursor: pointer;
  color: var(--text-primary, #111827);
}

.dark .fork-child-item { color: var(--text-primary-dark, #f9fafb); }

.fork-child-item:hover { background: rgba(59, 130, 246, 0.1); }

.fork-child-title {
  font-size: 12px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.fork-child-meta {
  font-size: 10px;
  color: var(--text-tertiary, #9ca3af);
}

/* issue #476：分叉失败原因 / seed 说明（消息流顶部常驻，不是一闪而过的 toast） */
.fork-error {
  margin: 0 0 12px;
  padding: 8px 12px;
  border: 1px solid rgba(220, 38, 38, 0.35);
  border-left: 3px solid #dc2626;
  border-radius: 8px;
  background: rgba(220, 38, 38, 0.08);
  color: #b91c1c;
  font-size: 12px;
}

.dark .fork-error { color: #fca5a5; }

.fork-seed-note {
  margin: 0 0 12px;
  padding: 8px 12px;
  border: 1px solid rgba(37, 99, 235, 0.3);
  border-left: 3px solid #1d4ed8;
  border-radius: 8px;
  background: rgba(37, 99, 235, 0.07);
  color: #1e40af;
  font-size: 12px;
}

.dark .fork-seed-note { color: #93c5fd; }

/* issue #476：消息级「从此处分叉」入口 */
.fork-here-line {
  display: flex;
  justify-content: flex-start;
  margin-top: 6px;
}

.user-bubble .fork-here-line { justify-content: flex-end; }

.fork-here-btn {
  border: 1px dashed rgba(37, 99, 235, 0.45);
  color: #1d4ed8;
  background: rgba(37, 99, 235, 0.06);
  border-radius: 6px;
  font-size: 11px;
  padding: 2px 8px;
  cursor: pointer;
}

.dark .fork-here-btn { color: #93c5fd; border-color: rgba(37, 99, 235, 0.5); }

.fork-here-btn:disabled { opacity: 0.5; cursor: not-allowed; }

.fork-here-btn.fork-here-inline {
  border-color: rgba(255, 255, 255, 0.5);
  color: #fff;
  background: rgba(255, 255, 255, 0.15);
}

/* User Commands（#475）：早退路径的独立错误行（无 command_start 配对） */
.command-error-standalone {
  margin: 4px 0;
  padding: 8px 12px;
  background: rgba(239, 68, 68, 0.08);
  border-radius: 8px;
  font-size: 12px;
  color: #dc2626;
}

.header-right { display: flex; gap: 6px; }

.header-btn {
  padding: 5px 10px;
  border-radius: 8px;
  border: 1px solid var(--border-color, #d1d5db);
  background: var(--bg-primary, #fff);
  color: var(--text-secondary, #4b5563);
  font-size: 12px;
  cursor: pointer;
  transition: all 0.15s;
}

.dark .header-btn {
  background: var(--bg-secondary-dark, #1f2937);
  border-color: var(--border-color-dark, #374151);
  color: var(--text-secondary-dark, #9ca3af);
}

.header-btn:hover {
  background: var(--bg-secondary, #f3f4f6);
}

.header-btn.active {
  background: rgba(59, 130, 246, 0.1);
  border-color: #3b82f6;
  color: #3b82f6;
}

/* Body */
.agent-body {
  display: flex;
  flex: 1;
  overflow: hidden;
}

/* Left panel */
.left-panel {
  width: 260px;
  border-right: 1px solid var(--border-color, #e5e7eb);
  overflow-y: auto;
  flex-shrink: 0;
  padding: 12px;
  position: relative;
  transition: width 0.3s;
}

.dark .left-panel {
  border-color: var(--border-color-dark, #1e293b);
}

.left-panel.collapsed {
  width: 28px;
  padding: 12px 4px;
}

/* 空计划且未展开：整块隐藏（桌面与移动端一致；计划到来时 watch 自动展开） */
.left-panel.empty.collapsed {
  display: none;
}

.panel-toggle {
  position: absolute;
  top: 8px;
  right: -14px;
  z-index: 10;
  width: 24px;
  height: 24px;
  border-radius: 50%;
  background: var(--bg-secondary, #f3f4f6);
  border: 1px solid var(--border-color, #d1d5db);
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  font-size: 10px;
  color: var(--text-tertiary, #9ca3af);
}

.dark .panel-toggle {
  background: var(--bg-secondary-dark, #1f2937);
  border-color: var(--border-color-dark, #374151);
}

/* Center panel */
.center-panel {
  flex: 1;
  overflow-y: auto;
  padding: 16px 20px;
}

/* Right panel */
.right-panel {
  width: 280px;
  border-left: 1px solid var(--border-color, #e5e7eb);
  overflow-y: auto;
  flex-shrink: 0;
  padding: 12px;
}

.dark .right-panel {
  border-color: var(--border-color-dark, #1e293b);
}

/* 批次七：工件右栏（ArtifactRail 自带 padding/边框，外层只负责占位宽度）。 */
.right-panel.artifact-panel {
  width: 360px;
  padding: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

/* 批次五十八：会话工作区右栏（WorkspacePanel 自带边框/内边距）。 */
.right-panel.workspace-panel-host {
  width: 380px;
  padding: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

@media (max-width: 1024px) {
  .right-panel.workspace-panel-host {
    width: 100%;
    max-height: 360px;
    border-left: none;
    border-top: 1px solid var(--border-color, #e5e7eb);
  }

  .dark .right-panel.workspace-panel-host {
    border-top-color: var(--border-color-dark, #1e293b);
  }
}

@media (max-width: 1024px) {
  .right-panel.artifact-panel {
    width: 100%;
    max-height: 320px;
    border-left: none;
    border-top: 1px solid var(--border-color, #e5e7eb);
  }

  .dark .right-panel.artifact-panel {
    border-top-color: var(--border-color-dark, #1e293b);
  }
}

/* 批次七：工件时间线条目（蓝=已持久化的产出物，与失败红/取消灰区分）。 */
.artifact-standalone {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 4px 8px;
  border: 1px solid rgba(59, 130, 246, 0.35);
  border-radius: 6px;
  background: rgba(59, 130, 246, 0.06);
  font-size: 11px;
  flex-wrap: wrap;
}

.artifact-badge {
  font-size: 9px;
  font-weight: 600;
  color: #3b82f6;
  background: rgba(59, 130, 246, 0.12);
  border-radius: 4px;
  padding: 1px 5px;
}

.artifact-line-title {
  font-weight: 600;
  color: var(--text-primary, #111827);
}

.dark .artifact-line-title {
  color: var(--text-primary-dark, #f9fafb);
}

.artifact-line-kind,
.artifact-line-version {
  color: var(--text-tertiary, #9ca3af);
}

.artifact-line-open {
  margin-left: auto;
  font-size: 10px;
  color: #3b82f6;
  background: none;
  border: none;
  cursor: pointer;
  padding: 1px 4px;
  border-radius: 4px;
}

.artifact-line-open:hover {
  background: rgba(59, 130, 246, 0.1);
}

/* Empty state */
.empty-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  height: 100%;
  text-align: center;
}

.empty-state h2 {
  font-size: 20px;
  font-weight: 600;
  color: var(--text-primary, #111827);
  margin-bottom: 4px;
}

.dark .empty-state h2 { color: var(--text-primary-dark, #f9fafb); }

.empty-subtitle {
  font-size: 13px;
  color: var(--text-tertiary, #9ca3af);
  margin-bottom: 24px;
  font-family: monospace;
}

.suggestion-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 8px;
  max-width: 520px;
  margin-bottom: 24px;
}

.suggestion-btn {
  text-align: left;
  padding: 10px 14px;
  border-radius: 10px;
  border: 1px solid var(--border-color, #e5e7eb);
  background: var(--bg-secondary, #f9fafb);
  color: var(--text-secondary, #4b5563);
  font-size: 12px;
  cursor: pointer;
  transition: all 0.15s;
}

.dark .suggestion-btn {
  border-color: var(--border-color-dark, #374151);
  background: var(--bg-secondary-dark, #1f2937);
  color: var(--text-secondary-dark, #9ca3af);
}

.suggestion-btn:hover {
  border-color: #3b82f6;
  background: rgba(59, 130, 246, 0.05);
  color: #3b82f6;
}

.feature-list {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  justify-content: center;
  max-width: 520px;
}

.feature-item {
  font-size: 11px;
  padding: 4px 10px;
  border-radius: 6px;
  background: var(--bg-tertiary, #f3f4f6);
  color: var(--text-secondary, #6b7280);
}

.dark .feature-item {
  background: var(--bg-tertiary-dark, #374151);
  color: var(--text-secondary-dark, #9ca3af);
}

.empty-panel {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 100%;
}

.empty-text {
  font-size: 11px;
  color: var(--text-tertiary, #9ca3af);
  text-align: center;
  line-height: 1.6;
}

/* Messages */
.message-group {
  margin-bottom: 16px;
}

.user-msg {
  display: flex;
  justify-content: flex-end;
  margin-bottom: 12px;
}

.user-bubble {
  max-width: 75%;
  padding: 10px 16px;
  border-radius: 16px 16px 4px 16px;
  background: #3b82f6;
  color: white;
  font-size: 13px;
  line-height: 1.5;
  word-break: break-word;
}

/* 体验第四波 @引用：用户气泡内的引用 chips（半透明白，衬在蓝底上） */
.user-refs {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 6px;
}

.user-ref-chip {
  font-size: 10px;
  padding: 1px 8px;
  border-radius: 6px;
  background: rgba(255, 255, 255, 0.2);
  border: 1px solid rgba(255, 255, 255, 0.35);
  max-width: 200px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.agent-msg {
  margin-bottom: 16px;
}

.final-answer {
  padding: 12px 16px;
  background: var(--bg-secondary, #f9fafb);
  border-radius: 12px;
  border: 1px solid var(--border-color, #e5e7eb);
}

.dark .final-answer {
  background: var(--bg-secondary-dark, #1f2937);
  border-color: var(--border-color-dark, #374151);
}

/* Feedback bar */
.feedback-bar {
  display: flex;
  gap: 4px;
  padding: 6px 0 2px 4px;
}

.feedback-inactive {
  color: var(--text-tertiary, #9ca3af) !important;
  transition: color 0.15s;
}

.feedback-inactive:hover {
  color: var(--text-secondary, #6b7280) !important;
}

.feedback-active-up {
  color: #16a34a !important;
}

.feedback-active-down {
  color: #dc2626 !important;
}

.tool-error-standalone {
  padding: 8px 12px;
  background: rgba(239, 68, 68, 0.08);
  border-radius: 8px;
  font-size: 12px;
  color: #dc2626;
  margin: 4px 0;
}

/* 整次运行失败（issue #288：error 事件的渲染分支）。与 tool_error 的
   单工具失败行（上方 .tool-error-standalone，浅底无边框）区分：加「运行
   失败」实心徽标 + 左边框强调，表明是整次运行中止而非某个工具出错。 */
.run-error-standalone {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  margin: 4px 0;
  padding: 8px 12px;
  background: rgba(220, 38, 38, 0.1);
  border: 1px solid rgba(220, 38, 38, 0.35);
  border-left: 3px solid #dc2626;
  border-radius: 8px;
  font-size: 12px;
  color: #b91c1c;
}

.run-error-badge {
  flex-shrink: 0;
  padding: 0 6px;
  border-radius: 4px;
  background: #dc2626;
  color: #fff;
  font-size: 10px;
  font-weight: 600;
  line-height: 18px;
}

/* 暗色：浅红字 + 稍深红底保证可读（#b91c1c 在深底约 2.6:1，不达 AA） */
.dark .run-error-standalone {
  color: #fca5a5;
  background: rgba(239, 68, 68, 0.14);
  border-color: rgba(239, 68, 68, 0.4);
}

.run-error-text {
  word-break: break-word;
  line-height: 18px;
}

/* HITL 取消标识（F4）：中立灰——取消是正常收敛而非运行失败，视觉上不与
   "运行失败"红徽标混淆。 */
.run-cancelled-standalone {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  margin: 4px 0;
  padding: 8px 12px;
  background: rgba(100, 116, 139, 0.08);
  border: 1px solid rgba(100, 116, 139, 0.3);
  border-left: 3px solid #64748b;
  border-radius: 8px;
  font-size: 12px;
  color: #475569;
}

.dark .run-cancelled-standalone { color: #94a3b8; }

.run-cancelled-badge {
  flex-shrink: 0;
  padding: 0 6px;
  border-radius: 4px;
  background: #64748b;
  color: #fff;
  font-size: 10px;
  font-weight: 600;
  line-height: 18px;
}

.run-cancelled-text {
  word-break: break-word;
  line-height: 18px;
}

/* A：运行中转向（steering）——蓝色系（"方向"的语言）；已发送=浅蓝描边，
   已生效=实底徽标加重（生效是方向盘真的转了）。深色下同为低饱和蓝底。 */
.steer-standalone {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  margin: 4px 0;
  padding: 8px 12px;
  background: rgba(59, 130, 246, 0.08);
  border: 1px solid rgba(59, 130, 246, 0.3);
  border-left: 3px solid #3b82f6;
  border-radius: 8px;
  font-size: 12px;
  color: #1d4ed8;
}

.dark .steer-standalone {
  background: rgba(59, 130, 246, 0.14);
  color: #93c5fd;
}

.steer-badge {
  flex-shrink: 0;
  padding: 0 6px;
  border-radius: 4px;
  background: #3b82f6;
  color: #fff;
  font-size: 10px;
  font-weight: 600;
  line-height: 18px;
}

.steer-standalone.steer-applied {
  background: rgba(37, 99, 235, 0.12);
  border-color: rgba(37, 99, 235, 0.4);
  border-left-color: #2563eb;
  color: #1d4ed8;
}

.dark .steer-standalone.steer-applied {
  background: rgba(37, 99, 235, 0.18);
  color: #bfdbfe;
}

.steer-badge-applied { background: #2563eb; }

.steer-text {
  word-break: break-word;
  line-height: 18px;
}

/* B：计划审批时间线条目（青紫=计划域；与转向蓝、取消灰、失败红区分）。 */
.plan-standalone {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  margin: 4px 0;
  padding: 8px 12px;
  background: rgba(37, 99, 235, 0.08);
  border: 1px solid rgba(37, 99, 235, 0.3);
  border-left: 3px solid #2563eb;
  border-radius: 8px;
  font-size: 12px;
  color: #1d4ed8;
}

.dark .plan-standalone {
  background: rgba(37, 99, 235, 0.14);
  color: #bfdbfe;
}

.plan-standalone-badge {
  flex-shrink: 0;
  padding: 0 6px;
  border-radius: 4px;
  background: #2563eb;
  color: #fff;
  font-size: 10px;
  font-weight: 600;
  line-height: 18px;
}

.plan-standalone-text {
  word-break: break-word;
  line-height: 18px;
}

/* warning 时间线条目（琥珀=提醒：@引用失效 / 落库失败等；与失败红、取消灰、
   计划紫区分）。双实现合一后取 develop 类名。 */
.run-warning-standalone {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  margin: 4px 0;
  padding: 8px 12px;
  background: rgba(245, 158, 11, 0.1);
  border: 1px solid rgba(245, 158, 11, 0.35);
  border-left: 3px solid #f59e0b;
  border-radius: 8px;
  font-size: 12px;
  color: #92400e;
}

.dark .run-warning-standalone {
  background: rgba(245, 158, 11, 0.14);
  color: #fcd34d;
}

.run-warning-badge {
  flex-shrink: 0;
  padding: 0 6px;
  border-radius: 4px;
  background: #f59e0b;
  color: #fff;
  font-size: 10px;
  font-weight: 600;
  line-height: 18px;
}

.run-warning-text {
  word-break: break-word;
  line-height: 18px;
}

.loading-indicator {
  display: flex;
  gap: 4px;
  padding: 12px 0;
}

.loading-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #3b82f6;
  animation: bounce 1s ease-in-out infinite;
}

@keyframes bounce {
  0%, 100% { opacity: 0.3; transform: translateY(0); }
  50% { opacity: 1; transform: translateY(-4px); }
}

/* HITL 审批卡 dock：悬在输入区上方（暂停点在哪，卡片就在哪等人） */
.approval-dock {
  padding: 0 16px;
  flex-shrink: 0;
}

/* 回放入口（完成后入口行；时间线 dock 样式随 ReplayTimeline 组件走） */
.replay-entry-line {
  margin-top: 8px;
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.replay-entry-btn {
  border: 1px solid rgba(37, 99, 235, 0.4);
  color: #2563eb;
  background: rgba(37, 99, 235, 0.06);
  border-radius: 6px;
  font-size: 12px;
  padding: 3px 12px;
  cursor: pointer;
}

.replay-entry-btn:hover {
  background: rgba(37, 99, 235, 0.14);
}

.dark .replay-entry-btn {
  color: #93c5fd;
  border-color: rgba(59, 130, 246, 0.5);
  background: rgba(59, 130, 246, 0.12);
}

.save-skill-entry-btn {
  border: 1px solid rgba(5, 150, 105, 0.4);
  color: #047857;
  background: rgba(5, 150, 105, 0.06);
  border-radius: 6px;
  font-size: 12px;
  padding: 3px 12px;
  cursor: pointer;
}

.save-skill-entry-btn:hover {
  background: rgba(5, 150, 105, 0.14);
}

.dark .save-skill-entry-btn {
  color: #6ee7b7;
  border-color: rgba(16, 185, 129, 0.5);
  background: rgba(16, 185, 129, 0.12);
}

/* Status bar */
.status-bar {
  display: flex;
  gap: 16px;
  padding: 4px 16px;
  border-top: 1px solid var(--border-color, #e5e7eb);
  font-size: 11px;
  color: var(--text-tertiary, #6b7280);
  background: var(--bg-secondary, #f9fafb);
  flex-shrink: 0;
}

.dark .status-bar {
  color: #9ca3af;
  background: var(--bg-secondary-dark, #111827);
  border-color: var(--border-color-dark, #1e293b);
}

/* === Responsive: collapse 3-column to single column === */
@media (max-width: 1023.98px) {
  .agent-body {
    flex-direction: column;
  }

  .left-panel {
    width: 100% !important;
    max-height: 0;
    overflow: hidden;
    padding: 0 12px;
    border-right: none;
    border-bottom: 1px solid var(--border-color, #e5e7eb);
    transition: max-height 0.3s ease, padding 0.3s ease;
  }
  /* 空计划且未手动展开：整块隐藏（移动端没有可见的展开按钮，空面板没有信息量）。 */
  .left-panel.empty.collapsed {
    display: none;
  }
  .dark .left-panel {
    border-bottom-color: var(--border-color-dark, #1e293b);
  }
  .left-panel.collapsed {
    max-height: 0;
    padding: 0 12px;
    width: 100% !important;
  }
  .left-panel:not(.collapsed) {
    max-height: 200px;
    padding: 12px;
    overflow-y: auto;
  }

  .left-panel .panel-toggle {
    display: none;
  }

  .right-panel {
    width: 100% !important;
    max-height: 0;
    overflow: hidden;
    padding: 0 12px;
    border-left: none;
    border-top: 1px solid var(--border-color, #e5e7eb);
    transition: max-height 0.3s ease, padding 0.3s ease;
  }
  .dark .right-panel {
    border-top-color: var(--border-color-dark, #1e293b);
  }
  .right-panel:not([style*="display: none"]) {
    max-height: 300px;
    padding: 12px;
    overflow-y: auto;
  }

  .center-panel {
    flex: 1;
    min-height: 0;
    padding: 12px;
  }

  .agent-header {
    flex-wrap: wrap;
    padding: 8px 12px;
    gap: 8px;
  }

  .header-center {
    order: 3;
    flex: 0 0 100%;
    justify-content: flex-start;
  }

  .header-right {
    gap: 4px;
  }

  .header-btn {
    min-height: 44px;
    padding: 6px 10px;
    font-size: 11px;
  }

  .suggestion-grid {
    grid-template-columns: 1fr;
    max-width: 100%;
  }

  .feature-list {
    max-width: 100%;
  }

  .status-bar {
    flex-wrap: wrap;
    gap: 8px;
    font-size: 9px;
  }

  .empty-state h2 {
    font-size: 16px;
  }
}

/* Tablet: some adjustments */
@media (min-width: 768px) and (max-width: 1023px) {
  .left-panel {
    width: 200px;
  }
  .right-panel {
    width: 240px;
  }
  .center-panel {
    padding: 12px 16px;
  }
}
</style>
