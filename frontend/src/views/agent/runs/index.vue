<template>
  <div class="agent-runs-page" data-testid="agent-runs-page">
    <header class="page-head">
      <div class="page-head-text">
        <h1>{{ t('menu.agentRuns') }}</h1>
        <p class="page-subtitle">{{ t('agentRuns.subtitle') }}</p>
      </div>
      <button
        type="button"
        class="btn btn-primary"
        data-testid="agent-runs-export"
        :disabled="loading || exporting"
        @click="exportRuns"
      >
        {{ exporting ? t('agentRuns.export.exporting') : t('agentRuns.export.runList') }}
      </button>
    </header>

    <form class="filters" @submit.prevent="applyFilters">
      <label class="filter-field">
        <span>{{ t('agentRuns.filters.from') }}</span>
        <input v-model="filters.created_after" type="date" />
      </label>
      <label class="filter-field">
        <span>{{ t('agentRuns.filters.to') }}</span>
        <input v-model="filters.created_before" type="date" />
      </label>
      <label class="filter-field">
        <span>{{ t('agentRuns.filters.status') }}</span>
        <select v-model="filters.status">
          <option value="">{{ t('agentRuns.filters.all') }}</option>
          <option v-for="status in STATUS_OPTIONS" :key="status" :value="status">
            {{ statusLabel(status) }}
          </option>
        </select>
      </label>
      <label class="filter-field">
        <span>{{ t('agentRuns.filters.model') }}</span>
        <input
          v-model.trim="filters.primary_model"
          type="text"
          maxlength="100"
          :placeholder="t('agentRuns.filters.modelPlaceholder')"
        />
      </label>
      <label class="filter-field">
        <span>{{ t('agentRuns.filters.errorType') }}</span>
        <input
          v-model.trim="filters.error_type"
          type="text"
          maxlength="50"
          :placeholder="t('agentRuns.filters.errorPlaceholder')"
        />
      </label>
      <label class="filter-field">
        <span>{{ t('agentRuns.filters.taskId') }}</span>
        <input
          v-model.trim="filters.task_id"
          type="text"
          maxlength="64"
          :placeholder="t('agentRuns.filters.taskPlaceholder')"
        />
      </label>
      <label class="filter-field">
        <span>{{ t('agentRuns.filters.conversation') }}</span>
        <input
          v-model.trim="filters.session_id"
          type="text"
          maxlength="36"
          :placeholder="t('agentRuns.filters.conversationPlaceholder')"
        />
      </label>
      <div class="filter-actions">
        <button type="submit" class="btn btn-primary" :disabled="loading">
          {{ t('agentRuns.filters.apply') }}
        </button>
        <button type="button" class="btn" :disabled="loading" @click="resetFilters">
          {{ t('agentRuns.filters.reset') }}
        </button>
      </div>
    </form>

    <p v-if="exportError" class="inline-error" role="alert">{{ t('agentRuns.export.exportFailed') }}</p>

    <div v-if="error === 'no_org'" class="state state-empty" role="alert">
      <p class="state-title">{{ t('agentRuns.error.noOrgTitle') }}</p>
      <p class="state-hint">{{ t('agentRuns.error.noOrgHint') }}</p>
    </div>
    <div v-else-if="error" class="state state-error" role="alert" data-testid="agent-runs-error">
      <p class="state-title">{{ t(errorTitleKey) }}</p>
      <p class="state-hint">{{ t(errorHintKey) }}</p>
      <button type="button" class="btn" @click="loadRuns">{{ t('agentRuns.error.retry') }}</button>
    </div>
    <div v-else-if="loading" class="state state-loading" aria-live="polite" data-testid="agent-runs-loading">
      {{ t('agentRuns.loading') }}
    </div>
    <div v-else-if="runs.length === 0" class="state state-empty" data-testid="agent-runs-empty">
      <p class="state-title">{{ t('agentRuns.empty.title') }}</p>
      <p class="state-hint">{{ t('agentRuns.empty.hint') }}</p>
    </div>
    <div v-else class="table-scroll">
      <table class="runs-table">
        <thead>
          <tr>
            <th scope="col">{{ t('agentRuns.table.time') }}</th>
            <th scope="col">{{ t('agentRuns.table.status') }}</th>
            <th scope="col" class="num">{{ t('agentRuns.table.steps') }}</th>
            <th scope="col" class="num">{{ t('agentRuns.table.tokens') }}</th>
            <th scope="col" class="num">{{ t('agentRuns.table.cost') }}</th>
            <th scope="col">{{ t('agentRuns.table.model') }}</th>
            <th scope="col" class="num">{{ t('agentRuns.table.duration') }}</th>
            <th scope="col">{{ t('agentRuns.table.task') }}</th>
            <th scope="col"><span class="sr-only">{{ t('agentRuns.table.actions') }}</span></th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="run in runs"
            :key="run.id"
            tabindex="0"
            class="run-row"
            data-testid="agent-run-row"
            :data-run-id="run.id"
            :data-run-status="run.status"
            :aria-label="`${t('agentRuns.table.open')} ${run.id}`"
            @click="openRun(run)"
            @keydown="onRowKeydown($event, run)"
          >
            <td class="time-cell">{{ formatTime(run.created_at) }}</td>
            <td>
              <span class="status-badge" :class="`status-${run.status}`">{{ statusLabel(run.status) }}</span>
            </td>
            <td class="num">{{ run.completed_steps }}/{{ run.total_steps ?? '—' }}</td>
            <td class="num">{{ formatInt(run.total_tokens) }}</td>
            <td class="num">{{ formatCost(run.cost_usd) }}</td>
            <td class="model-cell">{{ run.primary_model || '—' }}</td>
            <td class="num">{{ formatRunDuration(run.duration_ms) }}</td>
            <td><code class="task-id">{{ run.id }}</code></td>
            <td class="action-cell">
              <button type="button" class="btn btn-small" data-testid="agent-run-open" @click.stop="openRun(run)">
                {{ t('agentRuns.table.open') }}
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <div v-if="!error && total > 0" class="pager">
      <button type="button" class="btn" :disabled="page <= 1 || loading" @click="goPage(page - 1)">
        {{ t('agentRuns.pagination.prev') }}
      </button>
      <span class="pager-info">{{ t('agentRuns.pagination.summary', { page, pages, total }) }}</span>
      <button type="button" class="btn" :disabled="page >= pages || loading" @click="goPage(page + 1)">
        {{ t('agentRuns.pagination.next') }}
      </button>
      <label class="page-size">
        <span>{{ t('agentRuns.pagination.pageSize') }}</span>
        <select :value="pageSize" :disabled="loading" @change="changePageSize">
          <option :value="20">20</option>
          <option :value="50">50</option>
        </select>
      </label>
    </div>

    <section class="templates-panel" data-testid="agent-team-templates">
      <header class="templates-head">
        <div>
          <h2>{{ t('agentRuns.templates.title') }}</h2>
          <p class="templates-hint">{{ t('agentRuns.templates.hint') }}</p>
        </div>
        <button type="button" class="btn" data-testid="agent-team-templates-toggle" @click="toggleTemplates">
          {{ templatesOpen ? t('agentRuns.templates.collapse') : t('agentRuns.templates.expand') }}
        </button>
      </header>
      <div v-if="templatesOpen" class="templates-body">
        <p v-if="templatesLoading" class="section-empty" aria-live="polite">
          {{ t('agentRuns.templates.loading') }}
        </p>
        <p v-else-if="templatesError" class="inline-error" role="alert">
          {{ t('agentRuns.templates.loadFailed') }}
        </p>
        <p v-else-if="templates.length === 0" class="section-empty" data-testid="agent-team-templates-empty">
          {{ t('agentRuns.templates.empty') }}
        </p>
        <ul v-else class="template-list">
          <li v-for="template in templates" :key="template.id" class="template-item">
            <div class="template-item-main">
              <strong>{{ template.name }}</strong>
              <span v-if="template.description" class="template-desc">{{ template.description }}</span>
              <span class="template-roles">
                {{ t('agentRuns.templates.roleCount', { count: template.roles.length }) }}
              </span>
            </div>
            <div class="template-item-actions">
              <button type="button" class="btn btn-small" @click="editTemplate(template)">
                {{ t('agentRuns.templates.edit') }}
              </button>
              <button type="button" class="btn btn-small btn-danger" @click="removeTemplate(template)">
                {{ t('agentRuns.templates.delete') }}
              </button>
            </div>
          </li>
        </ul>

        <form class="template-form" data-testid="agent-team-template-form" @submit.prevent="saveTemplate">
          <h3>
            {{ templateForm.id === null ? t('agentRuns.templates.createTitle') : t('agentRuns.templates.editTitle') }}
          </h3>
          <p v-if="templateFormError" class="inline-error" role="alert" data-testid="agent-team-template-form-error">
            {{ t(`agentRuns.templates.errors.${templateFormError}`) }}
          </p>
          <div class="template-form-grid">
            <label class="filter-field">
              <span>{{ t('agentRuns.templates.name') }}</span>
              <input v-model="templateForm.name" data-testid="agent-team-template-name" type="text" maxlength="100" required />
            </label>
            <label class="filter-field">
              <span>{{ t('agentRuns.templates.description') }}</span>
              <input v-model="templateForm.description" data-testid="agent-team-template-description" type="text" maxlength="500" />
            </label>
          </div>
          <div class="role-list">
            <div v-for="(role, index) in templateForm.roles" :key="`role-${index}`" class="role-card">
              <div class="role-card-head">
                <span>{{ t('agentRuns.templates.role', { index: index + 1 }) }}</span>
                <button
                  v-if="templateForm.roles.length > 1"
                  type="button"
                  class="btn btn-small"
                  @click="removeRole(index)"
                >
                  {{ t('agentRuns.templates.removeRole') }}
                </button>
              </div>
              <div class="template-form-grid">
                <label class="filter-field">
                  <span>{{ t('agentRuns.templates.roleName') }}</span>
                  <input v-model="role.name" :data-testid="`agent-role-name-${index}`" type="text" maxlength="64" required />
                </label>
                <label class="filter-field">
                  <span>{{ t('agentRuns.templates.roleModel') }}</span>
                  <input v-model="role.model" type="text" maxlength="100" :placeholder="t('agentRuns.templates.modelPlaceholder')" />
                </label>
                <label class="filter-field">
                  <span>{{ t('agentRuns.templates.allowedTools') }}</span>
                  <input
                    :value="roleToolsText(role)"
                    type="text"
                    :placeholder="t('agentRuns.templates.allowedToolsPlaceholder')"
                    @input="setRoleTools(role, $event)"
                  />
                </label>
                <label class="filter-field">
                  <span>{{ t('agentRuns.templates.contextMode') }}</span>
                  <select v-model="role.context_mode">
                    <option v-for="mode in CONTEXT_MODE_OPTIONS" :key="mode" :value="mode">
                      {{ t(`agentRuns.templates.contextModes.${mode}`) }}
                    </option>
                  </select>
                </label>
              </div>
              <label class="filter-field">
                <span>{{ t('agentRuns.templates.instructions') }}</span>
                <textarea v-model="role.instructions" rows="2" maxlength="8000" />
              </label>
            </div>
          </div>
          <div class="template-form-actions">
            <button type="button" class="btn" @click="addRole">{{ t('agentRuns.templates.addRole') }}</button>
            <button type="submit" class="btn btn-primary" data-testid="agent-team-template-save" :disabled="templateSaving">
              {{ templateSaving ? t('agentRuns.templates.saving') : t('agentRuns.templates.save') }}
            </button>
            <button type="button" class="btn" :disabled="templateSaving" @click="resetTemplateForm">
              {{ t('agentRuns.templates.reset') }}
            </button>
          </div>
        </form>
      </div>
    </section>

    <div v-if="drawerOpen" class="drawer-backdrop" @click.self="closeDrawer">
      <aside
        ref="drawerEl"
        class="drawer"
        role="dialog"
        aria-modal="true"
        tabindex="-1"
        data-testid="agent-run-drawer"
        :aria-label="t('agentRuns.drawer.title')"
        @keydown="onDrawerKeydown"
      >
        <header class="drawer-head">
          <div>
            <h2 class="drawer-title">{{ t('agentRuns.drawer.title') }}</h2>
            <code class="task-id">{{ selectedRun?.id }}</code>
          </div>
          <div class="drawer-head-actions">
            <button
              type="button"
              class="btn btn-small"
              :disabled="traceLoading || !trace || exporting"
              @click="exportTrace"
            >
              {{ exporting ? t('agentRuns.export.exporting') : t('agentRuns.export.trace') }}
            </button>
            <button type="button" class="btn btn-small" data-testid="agent-run-close" @click="closeDrawer">
              {{ t('agentRuns.drawer.close') }}
            </button>
          </div>
        </header>

        <div v-if="traceLoading" class="state state-loading" aria-live="polite" data-testid="agent-run-trace-loading">
          {{ t('agentRuns.drawer.loading') }}
        </div>
        <div v-else-if="traceError" class="state state-error" role="alert" data-testid="agent-run-trace-error">
          <p class="state-title">
            {{ traceError === 'not_found' ? t('agentRuns.drawer.traceNotFound') : t('agentRuns.drawer.traceFailed') }}
          </p>
          <button type="button" class="btn" @click="retryTrace">
            {{ t('agentRuns.error.retry') }}
          </button>
        </div>
        <div v-else-if="trace" class="drawer-body">
          <p v-if="traceExportError" class="inline-error" role="alert">
            {{ t('agentRuns.export.exportFailed') }}
          </p>
          <section class="summary-grid" data-testid="agent-run-summary">
            <div class="summary-item">
              <span class="summary-label">{{ t('agentRuns.detail.status') }}</span>
              <span class="status-badge" :class="`status-${trace.run.status}`">{{ statusLabel(trace.run.status) }}</span>
            </div>
            <div class="summary-item">
              <span class="summary-label">{{ t('agentRuns.detail.created') }}</span>
              <span>{{ formatTime(trace.run.created_at) }}</span>
            </div>
            <div class="summary-item">
              <span class="summary-label">{{ t('agentRuns.detail.finished') }}</span>
              <span>{{ formatTime(trace.run.finished_at) }}</span>
            </div>
            <div class="summary-item">
              <span class="summary-label">{{ t('agentRuns.detail.duration') }}</span>
              <span>{{ formatRunDuration(trace.run.duration_ms) }}</span>
            </div>
            <div class="summary-item">
              <span class="summary-label">{{ t('agentRuns.detail.tokens') }}</span>
              <span>{{ formatInt(trace.usage.total_tokens) }}</span>
            </div>
            <div class="summary-item">
              <span class="summary-label">{{ t('agentRuns.detail.cost') }}</span>
              <span data-testid="agent-run-cost" :data-cost="String(trace.usage.cost_usd ?? '')">{{ formatCost(trace.usage.cost_usd) }}</span>
            </div>
            <div class="summary-item">
              <span class="summary-label">{{ t('agentRuns.detail.model') }}</span>
              <span>{{ trace.usage.primary_model || '—' }}</span>
            </div>
            <div class="summary-item">
              <span class="summary-label">{{ t('agentRuns.detail.steps') }}</span>
              <span>{{ trace.run.completed_steps }}/{{ trace.run.total_steps ?? '—' }}</span>
            </div>
          </section>

          <section v-if="trace.error_summary" class="detail-section error-section">
            <h3>{{ t('agentRuns.drawer.errorTitle') }}</h3>
            <p class="error-type">{{ trace.error_summary.error_type || '—' }}</p>
            <p v-if="trace.error_summary.message" class="error-message">{{ trace.error_summary.message }}</p>
          </section>

          <section class="detail-section" data-testid="agent-subagents-section">
            <h3>
              {{ t('agentRuns.drawer.subagentsTitle') }}
              <span v-if="trace.subagent_usage" class="truncated-note">
                {{ t('agentRuns.drawer.subagentSummary', {
                  runs: trace.subagent_usage.runs,
                  tokens: formatInt(trace.subagent_usage.total_tokens),
                  cost: formatCost(trace.subagent_usage.cost_usd)
                }) }}
              </span>
            </h3>
            <p v-if="subagentRows.length === 0" class="section-empty">
              {{ t('agentRuns.drawer.subagentsEmpty') }}
            </p>
            <div v-else class="detail-scroll">
              <table class="detail-table subagent-table">
                <thead>
                  <tr>
                    <th scope="col">{{ t('agentRuns.drawer.subagentTask') }}</th>
                    <th scope="col">{{ t('agentRuns.drawer.subagentRole') }}</th>
                    <th scope="col">{{ t('agentRuns.drawer.subagentContext') }}</th>
                    <th scope="col">{{ t('agentRuns.drawer.status') }}</th>
                    <th scope="col" class="num">{{ t('agentRuns.drawer.totalTokens') }}</th>
                    <th scope="col" class="num">{{ t('agentRuns.drawer.cost') }}</th>
                    <th scope="col" class="num">{{ t('agentRuns.drawer.latency') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr
                    v-for="item in subagentRows"
                    :key="item.child_run_id"
                    data-testid="agent-subagent-row"
                    :data-subagent-status="item.status"
                  >
                    <td>
                      <span :style="{ paddingLeft: `${item.indent * 14}px` }">
                        <code class="task-id">{{ item.child_task_id }}</code>
                        <span v-if="item.error_message" class="subagent-error">{{ item.error_message }}</span>
                      </span>
                    </td>
                    <td>{{ item.role || t('agentRuns.drawer.subagentDefaultRole') }}</td>
                    <td>{{ t(`agentRuns.templates.contextModes.${item.context_mode}`) }}</td>
                    <td>
                      <span class="status-badge" :class="`status-${item.status}`">
                        {{ statusLabel(item.status) }}
                      </span>
                    </td>
                    <td class="num">{{ formatInt(item.total_tokens) }}</td>
                    <td class="num">{{ formatCost(item.cost_usd) }}</td>
                    <td class="num">{{ formatLatency(item.latency_ms) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>

          <section class="detail-section">
            <h3>{{ t('agentRuns.drawer.usageTitle') }}</h3>
            <div v-if="trace.usage.by_model.length === 0" class="section-empty">
              {{ t('agentRuns.drawer.usageEmpty') }}
            </div>
            <div v-else class="detail-scroll">
              <table class="detail-table">
                <thead>
                  <tr>
                    <th scope="col">{{ t('agentRuns.drawer.model') }}</th>
                    <th scope="col" class="num">{{ t('agentRuns.drawer.inputTokens') }}</th>
                    <th scope="col" class="num">{{ t('agentRuns.drawer.outputTokens') }}</th>
                    <th scope="col" class="num">{{ t('agentRuns.drawer.totalTokens') }}</th>
                    <th scope="col" class="num">{{ t('agentRuns.drawer.cost') }}</th>
                    <th scope="col" class="num">{{ t('agentRuns.drawer.requests') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="item in trace.usage.by_model" :key="item.model">
                    <td>{{ item.model }}</td>
                    <td class="num">{{ formatInt(item.input_tokens) }}</td>
                    <td class="num">{{ formatInt(item.output_tokens) }}</td>
                    <td class="num">{{ formatInt(item.total_tokens) }}</td>
                    <td class="num">{{ formatCost(item.cost_usd) }}</td>
                    <td class="num">{{ item.requests }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>

          <section class="detail-section" data-testid="agent-run-timeline-section">
            <h3>{{ t('agentRuns.drawer.timelineTitle') }}</h3>
            <ReplayTimeline
              v-if="replayTimeline"
              :task-id="trace.run.id"
              :timeline="replayTimeline"
              :loading="false"
              error=""
              @close="closeDrawer"
            />
            <p v-else class="section-empty">{{ t('agentRuns.drawer.timelineEmpty') }}</p>
          </section>

          <section class="detail-section">
            <h3>
              {{ t('agentRuns.drawer.callsTitle') }}
              <span v-if="trace.llm_calls_truncated" class="truncated-note">{{ t('agentRuns.drawer.truncated') }}</span>
            </h3>
            <p v-if="trace.llm_calls_source === 'none'" class="section-empty">
              {{ t('agentRuns.drawer.callsEmpty') }}
            </p>
            <div v-else class="detail-scroll">
              <table class="detail-table">
                <thead>
                  <tr>
                    <th scope="col">{{ t('agentRuns.drawer.time') }}</th>
                    <th scope="col">{{ t('agentRuns.drawer.model') }}</th>
                    <th scope="col" class="num">{{ t('agentRuns.drawer.totalTokens') }}</th>
                    <th scope="col" class="num">{{ t('agentRuns.drawer.cost') }}</th>
                    <th scope="col" class="num">{{ t('agentRuns.drawer.latency') }}</th>
                    <th scope="col">{{ t('agentRuns.drawer.requestId') }}</th>
                    <th scope="col" class="num">{{ t('agentRuns.drawer.toolCalls') }}</th>
                    <th scope="col">{{ t('agentRuns.drawer.error') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(call, index) in trace.llm_calls" :key="`${call.ts}-${index}`">
                    <td>{{ formatTime(call.ts) }}</td>
                    <td>{{ call.model }}</td>
                    <td class="num">{{ formatInt(call.total_tokens) }}</td>
                    <td class="num">{{ formatCost(call.cost_usd) }}</td>
                    <td class="num">{{ formatLatency(call.latency_ms) }}</td>
                    <td><code class="task-id">{{ call.request_id || '—' }}</code></td>
                    <td class="num">{{ call.tool_calls }}</td>
                    <td class="error-cell">{{ call.error || '—' }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>
        </div>
      </aside>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import ReplayTimeline from '@/components/agent/ReplayTimeline.vue'
import {
  createAgentTeamTemplate,
  deleteAgentTeamTemplate,
  exportAgentRunsCsv,
  exportAgentTraceCsv,
  filenameFromDisposition,
  getAgentRunTrace,
  listAgentRuns,
  listAgentTeamTemplates,
  saveBlobAsFile,
  updateAgentTeamTemplate
} from '@/api/agentRuns'
import type {
  AgentRunFilterParams,
  AgentRunItem,
  AgentRunTraceData,
  AgentRunUsage,
  AgentSubagentItem,
  AgentSubagentUsage,
  AgentTeamContextMode,
  AgentTeamRole,
  AgentTeamTemplate
} from '@/api/agentRuns'
import { useUserStore } from '@/stores/user'
import { apiUnwrap } from '@/utils/apiUnwrap'
import { formatCostUsd, formatDuration } from '@/utils/cost'
import type { ReplayTimeline as ReplayTimelineData } from '@/types/agent'

const STATUS_OPTIONS = [
  'pending',
  'running',
  'waiting_tool',
  'waiting_approval',
  'waiting_plan_approval',
  'waiting_human',
  'completed',
  'failed',
  'cancelled',
  'rejected',
  'abandoned',
  'paused'
] as const

const { t } = useI18n()
const route = useRoute()
const router = useRouter()
const userStore = useUserStore()

const filters = reactive({
  created_after: '',
  created_before: '',
  status: '',
  primary_model: '',
  error_type: '',
  task_id: '',
  session_id: ''
})

type LoadError = '' | 'failed' | 'no_org' | 'forbidden' | 'not_found' | 'invalid'

const runs = ref<AgentRunItem[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)
const loading = ref(false)
const error = ref<LoadError>('')
const exporting = ref(false)
const exportError = ref(false)
let listRequestSeq = 0

const selectedRun = ref<AgentRunItem | null>(null)
const trace = ref<AgentRunTraceData | null>(null)
const traceLoading = ref(false)
const traceError = ref<'' | 'not_found' | 'failed'>('')
const traceExportError = ref(false)
let traceRequestSeq = 0
const drawerEl = ref<HTMLElement | null>(null)
let lastFocused: HTMLElement | null = null
const drawerOpen = computed(() => selectedRun.value !== null)
const pages = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)))

// ── 批次七十四：团队模板（角色定义 CRUD）────────────────────────────────
const templatesOpen = ref(false)
const templates = ref<AgentTeamTemplate[]>([])
const templatesLoading = ref(false)
const templatesError = ref(false)
const templateSaving = ref(false)
const templateFormError = ref('')
const templateForm = reactive({
  id: null as number | null,
  name: '',
  description: '',
  roles: [] as AgentTeamRole[]
})

const CONTEXT_MODE_OPTIONS: AgentTeamContextMode[] = ['isolated', 'summary', 'shared']

function emptyRole(): AgentTeamRole {
  return {
    name: '',
    instructions: '',
    allowed_tools: [],
    model: null,
    context_mode: 'isolated'
  }
}

function roleToolsText(role: AgentTeamRole): string {
  return (role.allowed_tools || []).join(', ')
}

function setRoleTools(role: AgentTeamRole, event: Event): void {
  const value = (event.target as HTMLInputElement).value
  role.allowed_tools = value
    .split(',')
    .map((item) => item.trim())
    .filter(Boolean)
}

function addRole(): void {
  templateForm.roles.push(emptyRole())
}

function removeRole(index: number): void {
  templateForm.roles.splice(index, 1)
}

function resetTemplateForm(): void {
  templateForm.id = null
  templateForm.name = ''
  templateForm.description = ''
  templateForm.roles = [emptyRole()]
  templateFormError.value = ''
}

function editTemplate(template: AgentTeamTemplate): void {
  templateForm.id = template.id
  templateForm.name = template.name
  templateForm.description = template.description || ''
  templateForm.roles = (template.roles || []).map((role) => ({
    ...role,
    allowed_tools: [...(role.allowed_tools || [])]
  }))
  if (templateForm.roles.length === 0) templateForm.roles = [emptyRole()]
  templateFormError.value = ''
}

function templatePayload() {
  const roles = templateForm.roles
    .map((role) => ({
      name: role.name.trim(),
      instructions: role.instructions.trim(),
      allowed_tools: role.allowed_tools.map((tool) => tool.trim()).filter(Boolean),
      model: role.model?.trim() || null,
      context_mode: role.context_mode
    }))
    .filter((role) => role.name)
  return {
    name: templateForm.name.trim(),
    description: templateForm.description.trim() || null,
    roles
  }
}

async function loadTemplates(): Promise<void> {
  const orgId = userStore.currentOrgId
  if (!orgId) {
    templates.value = []
    return
  }
  templatesLoading.value = true
  templatesError.value = false
  try {
    const response = await listAgentTeamTemplates(orgId)
    templates.value = apiUnwrap<{ templates: AgentTeamTemplate[] }>(response)?.templates ?? []
  } catch {
    templatesError.value = true
    templates.value = []
  } finally {
    templatesLoading.value = false
  }
}

async function toggleTemplates(): Promise<void> {
  templatesOpen.value = !templatesOpen.value
  if (templatesOpen.value && templates.value.length === 0) {
    resetTemplateForm()
    await loadTemplates()
  }
}

async function saveTemplate(): Promise<void> {
  const orgId = userStore.currentOrgId
  if (!orgId || templateSaving.value) return
  const payload = templatePayload()
  if (!payload.name || payload.roles.length === 0) {
    templateFormError.value = 'invalid'
    return
  }
  templateSaving.value = true
  templateFormError.value = ''
  try {
    if (templateForm.id !== null) {
      await updateAgentTeamTemplate(orgId, templateForm.id, payload)
    } else {
      await createAgentTeamTemplate(orgId, payload)
    }
    await loadTemplates()
    resetTemplateForm()
  } catch (err) {
    const status = (err as { response?: { status?: number } })?.response?.status
    templateFormError.value = status === 409 ? 'conflict' : status === 403 ? 'forbidden' : 'failed'
  } finally {
    templateSaving.value = false
  }
}

async function removeTemplate(template: AgentTeamTemplate): Promise<void> {
  const orgId = userStore.currentOrgId
  if (!orgId) return
  if (typeof window !== 'undefined' && typeof window.confirm === 'function') {
    if (!window.confirm(t('agentRuns.templates.deleteConfirm', { name: template.name }))) {
      return
    }
  }
  try {
    await deleteAgentTeamTemplate(orgId, template.id)
    if (templateForm.id === template.id) resetTemplateForm()
    await loadTemplates()
  } catch {
    templatesError.value = true
  }
}

function statusLabel(status: unknown): string {
  if (typeof status !== 'string' || !status) return '—'
  const key = `agentRuns.statuses.${status}`
  const label = t(key)
  return label === key ? status : label
}

function isFiniteNumber(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value)
}

function formatInt(value: number | null | undefined): string {
  if (!isFiniteNumber(value)) return '—'
  return new Intl.NumberFormat('en-US').format(value)
}

function formatCost(value: number | null | undefined): string {
  if (!isFiniteNumber(value)) return '—'
  return formatCostUsd(value)
}

function formatRunDuration(ms: number | null | undefined): string {
  if (!isFiniteNumber(ms)) return '—'
  return formatDuration(ms)
}

function formatLatency(ms: number | null | undefined): string {
  if (!isFiniteNumber(ms)) return '—'
  return `${Math.round(ms)} ms`
}

function formatTime(value: string | null | undefined): string {
  if (typeof value !== 'string' || !value) return '—'
  return value.replace('T', ' ').replace(/(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$/, '').slice(0, 19)
}

function normalizeTrace(
  payload: AgentRunTraceData | null | undefined,
  fallbackRun: AgentRunItem
): AgentRunTraceData | null {
  if (!payload || typeof payload !== 'object') return null
  const usage = (payload.usage ?? {}) as Partial<AgentRunUsage>
  return {
    run: { ...fallbackRun, ...(payload.run ?? {}) },
    timeline: payload.timeline ?? null,
    has_replay: Boolean(payload.has_replay),
    usage: {
      total_tokens: isFiniteNumber(usage.total_tokens) ? usage.total_tokens : null,
      cost_usd: isFiniteNumber(usage.cost_usd) ? usage.cost_usd : null,
      primary_model: usage.primary_model ?? null,
      by_model: Array.isArray(usage.by_model) ? usage.by_model : []
    },
    llm_calls: Array.isArray(payload.llm_calls) ? payload.llm_calls : [],
    llm_calls_source: payload.llm_calls_source === 'llm_call_log' ? 'llm_call_log' : 'none',
    llm_calls_truncated: Boolean(payload.llm_calls_truncated),
    spans: Array.isArray(payload.spans) ? payload.spans : null,
    error_summary: payload.error_summary ?? null,
    subagents: Array.isArray(payload.subagents) ? payload.subagents : [],
    subagent_flat: Array.isArray(payload.subagent_flat) ? payload.subagent_flat : [],
    subagent_usage: normalizeSubagentUsage(payload.subagent_usage)
  }
}

function normalizeSubagentUsage(payload: unknown): AgentSubagentUsage | null {
  if (!payload || typeof payload !== 'object') return null
  const raw = payload as Partial<AgentSubagentUsage>
  return {
    total_tokens: isFiniteNumber(raw.total_tokens) ? raw.total_tokens : 0,
    cost_usd: isFiniteNumber(raw.cost_usd) ? raw.cost_usd : 0,
    runs: isFiniteNumber(raw.runs) ? raw.runs : 0,
    statuses: raw.statuses && typeof raw.statuses === 'object' ? raw.statuses : {},
    by_role: Array.isArray(raw.by_role) ? raw.by_role : [],
    by_model: Array.isArray(raw.by_model) ? raw.by_model : []
  }
}

/** 子代理树展开成带缩进的平铺行（依赖深度）。 */
const subagentRows = computed<Array<AgentSubagentItem & { indent: number }>>(() => {
  const flat = trace.value?.subagent_flat ?? []
  return flat.map((item) => ({
    ...item,
    indent: Math.max(0, Math.min(Number(item.depth || 1) - 1, 4))
  }))
})

const replayTimeline = computed<ReplayTimelineData | null>(() => {
  const timeline = trace.value?.timeline
  if (!timeline) return null
  const steps = Array.isArray(timeline.steps) ? timeline.steps : []
  return {
    task_id: timeline.task_id || trace.value?.run.id || '',
    query: '',
    goal: '',
    plan_summary: '',
    steps_completed: timeline.steps_completed ?? steps.length,
    steps: steps.map((step, index) => ({
      step_id: step.step_id || `step-${index + 1}`,
      description: step.description || '',
      tool_used: step.tool_used,
      status: step.status || 'unknown',
      result_summary: null,
      error: step.error,
      duration_ms: step.duration_ms ?? 0,
      tokens_used: step.tokens_used ?? 0
    })),
    findings: [],
    decisions: [],
    failures: [],
    duration_ms: timeline.duration_ms ?? 0,
    total_tokens: timeline.total_tokens ?? 0,
    progress: 0,
    start_time: 0
  }
})

function filterParams(): AgentRunFilterParams {
  const params: AgentRunFilterParams = {}
  if (filters.created_after) params.created_after = filters.created_after
  if (filters.created_before) params.created_before = filters.created_before
  if (filters.status) params.status = filters.status
  if (filters.primary_model) params.primary_model = filters.primary_model
  if (filters.error_type) params.error_type = filters.error_type
  if (filters.task_id) params.task_id = filters.task_id
  if (filters.session_id) params.session_id = filters.session_id
  return params
}

/** 日期选择器只给到日：API 上界补到当天 23:59:59.999999；URL 保持 date-only。 */
function withEndOfDay(params: AgentRunFilterParams): AgentRunFilterParams {
  const next = { ...params }
  if (next.created_before && /^\d{4}-\d{2}-\d{2}$/.test(next.created_before)) {
    next.created_before = `${next.created_before}T23:59:59.999999`
  }
  return next
}

function apiFilterParams(): AgentRunFilterParams {
  return withEndOfDay(filterParams())
}

/** 导出必须与表格/URL 的已应用筛选一致（而不是输入框里的未应用编辑）。 */
function appliedFilterParams(): AgentRunFilterParams {
  const q = route.query
  const params: AgentRunFilterParams = {}
  for (const key of [
    'created_after',
    'created_before',
    'status',
    'primary_model',
    'error_type',
    'task_id',
    'session_id'
  ] as const) {
    const value = q[key]
    if (typeof value === 'string' && value) params[key] = value
  }
  return withEndOfDay(params)
}

function syncFromRoute(): void {
  const q = route.query
  const dateOnly = (value: unknown): string =>
    typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value) ? value : ''
  filters.created_after = dateOnly(q.created_after)
  filters.created_before = dateOnly(q.created_before)
  const rawStatus = typeof q.status === 'string' ? q.status : ''
  filters.status = (STATUS_OPTIONS as readonly string[]).includes(rawStatus) ? rawStatus : ''
  const limited = (value: unknown, max: number): string =>
    typeof value === 'string' ? value.slice(0, max) : ''
  filters.primary_model = limited(q.primary_model, 100)
  filters.error_type = limited(q.error_type, 50)
  filters.task_id = limited(q.task_id, 64)
  filters.session_id = limited(q.session_id, 36)
  const nextPage = Number(q.page)
  page.value = Number.isFinite(nextPage) && nextPage >= 1 ? Math.floor(nextPage) : 1
  const nextSize = Number(q.page_size)
  pageSize.value = nextSize === 50 ? 50 : 20
}

function buildQuery(targetPage: number, targetSize: number): Record<string, string> {
  return {
    ...filterParams(),
    page: String(targetPage),
    page_size: String(targetSize)
  }
}

async function navigate(targetPage: number, targetSize: number): Promise<void> {
  const next = buildQuery(targetPage, targetSize)
  if (JSON.stringify(route.query) === JSON.stringify(next)) {
    await loadRuns()
    return
  }
  await router.replace({ query: next })
}

async function loadRuns(): Promise<void> {
  const orgId = userStore.currentOrgId
  if (!orgId) {
    error.value = 'no_org'
    runs.value = []
    total.value = 0
    return
  }
  const seq = ++listRequestSeq
  loading.value = true
  error.value = ''
  try {
    const response = await listAgentRuns(orgId, {
      page: page.value,
      page_size: pageSize.value,
      ...apiFilterParams()
    })
    if (seq !== listRequestSeq) return
    const data = apiUnwrap<{ runs: AgentRunItem[]; total: number }>(response)
    runs.value = data?.runs ?? []
    total.value = data?.total ?? 0
    if (runs.value.length === 0 && total.value > 0 && page.value > pages.value) {
      // 分享/刷新带来的越界页码：收敛到最后一页，避免死 Prev 按钮。
      await navigate(pages.value, pageSize.value)
      return
    }
  } catch (err) {
    if (seq !== listRequestSeq) return
    const status = (err as { response?: { status?: number } })?.response?.status
    error.value =
      status === 403 ? 'forbidden' : status === 404 ? 'not_found' : status === 400 || status === 422 ? 'invalid' : 'failed'
    runs.value = []
    total.value = 0
  } finally {
    if (seq === listRequestSeq) loading.value = false
  }
}

async function applyFilters(): Promise<void> {
  if (
    filters.created_after &&
    filters.created_before &&
    filters.created_after > filters.created_before
  ) {
    error.value = 'invalid'
    return
  }
  await navigate(1, pageSize.value)
}

async function resetFilters(): Promise<void> {
  for (const key of Object.keys(filters) as Array<keyof typeof filters>) {
    filters[key] = ''
  }
  await navigate(1, pageSize.value)
}

async function goPage(target: number): Promise<void> {
  if (target < 1 || target > pages.value) return
  await navigate(target, pageSize.value)
}

async function changePageSize(event: Event): Promise<void> {
  const value = Number((event.target as HTMLSelectElement).value)
  await navigate(1, value === 50 ? 50 : 20)
}

async function exportRuns(): Promise<void> {
  const orgId = userStore.currentOrgId
  if (!orgId || exporting.value) return
  exporting.value = true
  exportError.value = false
  try {
    const response = await exportAgentRunsCsv(orgId, appliedFilterParams())
    const filename = filenameFromDisposition(
      response.headers?.['content-disposition'],
      `agent-runs-${orgId}.csv`
    )
    saveBlobAsFile(response.data, filename)
  } catch {
    exportError.value = true
  } finally {
    exporting.value = false
  }
}

async function openRun(run: AgentRunItem): Promise<void> {
  lastFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null
  selectedRun.value = run
  trace.value = null
  traceError.value = ''
  traceExportError.value = false
  await nextTick()
  drawerEl.value?.focus()
  await loadTrace(run)
}

async function loadTrace(run: AgentRunItem): Promise<void> {
  const orgId = userStore.currentOrgId
  if (!orgId) return
  const seq = ++traceRequestSeq
  traceLoading.value = true
  traceError.value = ''
  try {
    const response = await getAgentRunTrace(orgId, run.id)
    if (seq !== traceRequestSeq || selectedRun.value?.id !== run.id) return
    const normalized = normalizeTrace(apiUnwrap<AgentRunTraceData>(response), run)
    if (!normalized) {
      traceError.value = 'failed'
      trace.value = null
      return
    }
    trace.value = normalized
  } catch (err) {
    if (seq !== traceRequestSeq || selectedRun.value?.id !== run.id) return
    const status = (err as { response?: { status?: number } })?.response?.status
    traceError.value = status === 404 ? 'not_found' : 'failed'
    trace.value = null
  } finally {
    if (seq === traceRequestSeq) traceLoading.value = false
  }
}

async function exportTrace(): Promise<void> {
  const orgId = userStore.currentOrgId
  const runId = selectedRun.value?.id
  if (!orgId || !runId || exporting.value) return
  exporting.value = true
  exportError.value = false
  traceExportError.value = false
  try {
    const response = await exportAgentTraceCsv(orgId, runId)
    const filename = filenameFromDisposition(
      response.headers?.['content-disposition'],
      `agent-trace-${runId}.csv`
    )
    saveBlobAsFile(response.data, filename)
  } catch {
    traceExportError.value = true
  } finally {
    exporting.value = false
  }
}

function retryTrace(): void {
  if (selectedRun.value) void loadTrace(selectedRun.value)
}

function closeDrawer(): void {
  traceRequestSeq += 1
  selectedRun.value = null
  trace.value = null
  traceError.value = ''
  traceExportError.value = false
  const restore = lastFocused
  lastFocused = null
  void nextTick(() => restore?.focus?.())
}

function onRowKeydown(event: KeyboardEvent, run: AgentRunItem): void {
  if (event.target !== event.currentTarget) return
  if (event.key === 'Enter' || event.key === ' ') {
    event.preventDefault()
    void openRun(run)
  }
}

function onDrawerKeydown(event: KeyboardEvent): void {
  // Escape 由 document 级监听统一处理（焦点可能被脚本移到 drawer 外）；
  // 这里只负责把 Tab 焦点约束在抽屉内。
  if (event.key !== 'Tab' || !drawerEl.value) return
  const focusable = drawerEl.value.querySelectorAll<HTMLElement>(
    'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
  )
  if (focusable.length === 0) return
  const first = focusable[0]
  const last = focusable[focusable.length - 1]
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault()
    last.focus()
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault()
    first.focus()
  }
}

const errorTitleKey = computed(() => {
  switch (error.value) {
    case 'no_org':
      return 'agentRuns.error.noOrgTitle'
    case 'forbidden':
      return 'agentRuns.error.forbiddenTitle'
    case 'not_found':
      return 'agentRuns.error.notFoundTitle'
    case 'invalid':
      return 'agentRuns.error.invalidTitle'
    default:
      return 'agentRuns.error.loadFailed'
  }
})
const errorHintKey = computed(() => {
  switch (error.value) {
    case 'no_org':
      return 'agentRuns.error.noOrgHint'
    case 'forbidden':
      return 'agentRuns.error.forbiddenHint'
    case 'not_found':
      return 'agentRuns.error.notFoundHint'
    case 'invalid':
      return 'agentRuns.error.invalidHint'
    default:
      return 'agentRuns.error.loadFailedHint'
  }
})

function onDocumentKeydown(event: KeyboardEvent): void {
  if (drawerOpen.value && event.key === 'Escape') {
    event.preventDefault()
    closeDrawer()
  }
}

onMounted(() => {
  syncFromRoute()
  document.addEventListener('keydown', onDocumentKeydown)
  void loadRuns()
})

onUnmounted(() => {
  document.removeEventListener('keydown', onDocumentKeydown)
})

watch(
  () => route.query,
  () => {
    syncFromRoute()
    void loadRuns()
  }
)

defineExpose({ loadRuns, openRun, applyFilters, resetFilters, goPage, exportRuns, exportTrace })
</script>

<style scoped>
.agent-runs-page {
  padding: 20px 24px 40px;
  color: var(--c-text-1, #0f172a);
}

.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 16px;
}

.page-head h1 {
  margin: 0;
  font-size: 22px;
  font-weight: 600;
  line-height: 1.3;
}

.page-subtitle {
  margin: 4px 0 0;
  color: var(--c-text-3, #64748b);
  font-size: 13px;
}

.filters {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: 12px;
  padding: 14px 16px;
  margin-bottom: 16px;
  border: 1px solid var(--c-border, #e2e8f0);
  border-radius: 8px;
  background: var(--c-surface, #ffffff);
}

.filter-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  color: var(--c-text-2, #475569);
}

.filter-field input,
.filter-field select,
.page-size select {
  height: 32px;
  padding: 0 8px;
  border: 1px solid var(--c-border, #e2e8f0);
  border-radius: 6px;
  background: var(--c-bg, #ffffff);
  color: var(--c-text-1, #0f172a);
  font-size: 13px;
}

.filter-field input:focus-visible,
.filter-field select:focus-visible,
.page-size select:focus-visible,
.btn:focus-visible,
.run-row:focus-visible {
  outline: 2px solid #0071e3;
  outline-offset: 2px;
}

.filter-actions {
  display: flex;
  align-items: flex-end;
  gap: 8px;
  grid-column: span 2;
}

.btn {
  height: 32px;
  padding: 0 12px;
  border: 1px solid var(--c-border, #e2e8f0);
  border-radius: 6px;
  background: var(--c-surface, #ffffff);
  color: var(--c-text-1, #0f172a);
  font-size: 13px;
  cursor: pointer;
}

.btn:hover:not(:disabled) {
  border-color: #94a3b8;
}

.btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.btn-primary {
  border-color: #0071e3;
  background: #0071e3;
  color: #ffffff;
}

.btn-primary:hover:not(:disabled) {
  border-color: #0066cc;
  background: #0066cc;
}

.btn-small {
  height: 28px;
  padding: 0 10px;
  font-size: 12px;
}

.inline-error {
  margin: 0 0 12px;
  color: var(--c-danger, #b91c1c);
  font-size: 13px;
}

.state {
  padding: 48px 24px;
  text-align: center;
  border: 1px solid var(--c-border, #e2e8f0);
  border-radius: 8px;
  background: var(--c-surface, #ffffff);
  color: var(--c-text-3, #64748b);
}

.state-title {
  margin: 0 0 6px;
  color: var(--c-text-1, #0f172a);
  font-size: 15px;
  font-weight: 600;
}

.state-hint {
  margin: 0 0 12px;
  font-size: 13px;
}

.state-error .state-title {
  color: var(--c-danger, #b91c1c);
}

.table-scroll {
  overflow-x: auto;
  border: 1px solid var(--c-border, #e2e8f0);
  border-radius: 8px;
  background: var(--c-surface, #ffffff);
}

.runs-table,
.detail-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}

.runs-table th,
.runs-table td,
.detail-table th,
.detail-table td {
  padding: 8px 10px;
  border-bottom: 1px solid var(--c-border, #e2e8f0);
  text-align: left;
  white-space: nowrap;
}

.runs-table th,
.detail-table th {
  background: var(--c-bg, #f8fafc);
  color: var(--c-text-2, #475569);
  font-weight: 500;
  font-size: 12px;
}

.runs-table tbody tr:last-child td,
.detail-table tbody tr:last-child td {
  border-bottom: none;
}

.run-row {
  cursor: pointer;
}

.run-row:hover {
  background: var(--c-bg, #f8fafc);
}

.num {
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.time-cell {
  color: var(--c-text-2, #475569);
}

.model-cell {
  max-width: 180px;
  overflow: hidden;
  text-overflow: ellipsis;
}

.task-id {
  font-size: 12px;
  color: var(--c-text-2, #475569);
}

.status-badge {
  display: inline-block;
  padding: 1px 8px;
  border-radius: 999px;
  font-size: 12px;
  line-height: 18px;
  border: 1px solid transparent;
}

.status-completed {
  color: var(--c-success, #047857);
  background: var(--c-success-bg, #ecfdf5);
}

.status-failed,
.status-rejected {
  color: var(--c-danger, #b91c1c);
  background: var(--c-danger-bg, #fef2f2);
}

.status-running {
  color: var(--c-primary, #0071e3);
  background: var(--c-primary-soft, #eef6ff);
}

.status-waiting_approval,
.status-waiting_plan_approval,
.status-waiting_human,
.status-waiting_tool,
.status-skipped {
  color: var(--c-warning, #b45309);
  background: var(--c-warning-bg, #fffbeb);
}

.status-pending,
.status-paused,
.status-cancelled,
.status-abandoned {
  color: var(--c-text-2, #475569);
  background: var(--c-bg, #f8fafc);
}

.pager {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-top: 14px;
  flex-wrap: wrap;
}

.pager-info {
  color: var(--c-text-3, #64748b);
  font-size: 13px;
}

.page-size {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-left: auto;
  font-size: 12px;
  color: var(--c-text-2, #475569);
}

.drawer-backdrop {
  position: fixed;
  inset: 0;
  z-index: 40;
  display: flex;
  justify-content: flex-end;
  background: rgba(15, 23, 42, 0.35);
}

.drawer {
  display: flex;
  flex-direction: column;
  width: min(960px, 100vw);
  height: 100%;
  background: var(--c-surface, #ffffff);
  border-left: 1px solid var(--c-border, #e2e8f0);
  overflow-y: auto;
}

.drawer-head {
  position: sticky;
  top: 0;
  z-index: 1;
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding: 16px 20px;
  border-bottom: 1px solid var(--c-border, #e2e8f0);
  background: var(--c-surface, #ffffff);
}

.drawer-title {
  margin: 0 0 4px;
  font-size: 16px;
  font-weight: 600;
}

.drawer-head-actions {
  display: flex;
  gap: 8px;
}

.drawer-body {
  padding: 16px 20px 40px;
}

.summary-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 10px 16px;
  padding: 14px 16px;
  border: 1px solid var(--c-border, #e2e8f0);
  border-radius: 8px;
  background: var(--c-bg, #f8fafc);
}

.summary-item {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 13px;
}

.summary-label {
  color: var(--c-text-3, #64748b);
  font-size: 12px;
}

.detail-scroll {
  overflow-x: auto;
  border: 1px solid var(--c-border, #e2e8f0);
  border-radius: 8px;
  background: var(--c-surface, #ffffff);
}

.detail-section {
  margin-top: 20px;
}

.detail-section h3 {
  margin: 0 0 8px;
  font-size: 14px;
  font-weight: 600;
}

.section-empty {
  margin: 0;
  padding: 14px 16px;
  border: 1px dashed var(--c-border, #e2e8f0);
  border-radius: 8px;
  color: var(--c-text-3, #64748b);
  font-size: 13px;
}

.error-section {
  padding: 12px 16px;
  border: 1px solid var(--c-danger, #b91c1c);
  border-radius: 8px;
  background: var(--c-danger-bg, #fef2f2);
}

.error-type {
  margin: 0;
  color: var(--c-danger, #b91c1c);
  font-weight: 600;
  font-size: 13px;
}

.error-message {
  margin: 4px 0 0;
  color: var(--c-danger, #b91c1c);
  font-size: 13px;
  white-space: pre-wrap;
  word-break: break-word;
}

.error-cell {
  max-width: 240px;
  overflow: hidden;
  text-overflow: ellipsis;
  color: var(--c-danger, #b91c1c);
}

.truncated-note {
  margin-left: 8px;
  color: var(--c-warning, #b45309);
  font-size: 12px;
  font-weight: 400;
}

.btn-danger {
  color: var(--c-danger, #b91c1c);
  border-color: var(--c-danger, #b91c1c);
  background: var(--c-surface, #ffffff);
}

.btn-danger:hover:not(:disabled) {
  color: #ffffff;
  background: var(--c-danger, #b91c1c);
}

.templates-panel {
  margin-top: 20px;
  border: 1px solid var(--c-border, #e2e8f0);
  border-radius: 8px;
  background: var(--c-surface, #ffffff);
}

.templates-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  padding: 14px 16px;
}

.templates-head h2 {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
}

.templates-hint {
  margin: 4px 0 0;
  color: var(--c-text-3, #64748b);
  font-size: 12px;
}

.templates-body {
  padding: 0 16px 16px;
  border-top: 1px solid var(--c-border, #e2e8f0);
}

.template-list {
  margin: 12px 0;
  padding: 0;
  list-style: none;
}

.template-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 0;
  border-bottom: 1px solid var(--c-border, #e2e8f0);
}

.template-item-main {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 8px;
}

.template-desc,
.template-roles {
  color: var(--c-text-3, #64748b);
  font-size: 12px;
}

.template-item-actions {
  display: flex;
  gap: 8px;
}

.template-form {
  padding-top: 12px;
  border-top: 1px solid var(--c-border, #e2e8f0);
}

.template-form h3 {
  margin: 0 0 8px;
  font-size: 14px;
}

.template-form-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 10px;
  margin-bottom: 10px;
}

.template-form textarea {
  min-height: 56px;
  padding: 6px 8px;
  border: 1px solid var(--c-border, #e2e8f0);
  border-radius: 6px;
  background: var(--c-bg, #ffffff);
  color: var(--c-text-1, #0f172a);
  font-size: 13px;
  font-family: inherit;
  resize: vertical;
}

.role-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.role-card {
  padding: 10px 12px;
  border: 1px solid var(--c-border, #e2e8f0);
  border-radius: 6px;
  background: var(--c-bg, #f8fafc);
}

.role-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
  font-size: 13px;
  font-weight: 600;
}

.template-form-actions {
  display: flex;
  gap: 8px;
  margin-top: 12px;
}

.subagent-table .task-id {
  font-size: 12px;
}

.subagent-error {
  margin-left: 8px;
  color: var(--c-danger, #b91c1c);
  font-size: 12px;
}

.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

:deep(.replay-dock) {
  margin: 0;
}

@media (max-width: 720px) {
  .agent-runs-page {
    padding: 14px 12px 32px;
  }

  .page-head {
    flex-direction: column;
  }

  .filters {
    grid-template-columns: 1fr;
  }

  .filter-actions {
    grid-column: span 1;
  }

  .drawer {
    width: 100vw;
  }
}
</style>
