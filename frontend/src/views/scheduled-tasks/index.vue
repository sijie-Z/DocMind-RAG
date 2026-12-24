<template>
  <div class="min-h-screen bg-transparent p-5 md:p-8" data-testid="scheduled-tasks-page">
    <div class="max-w-6xl mx-auto">
      <!-- 页面头部 -->
      <div class="mb-6 flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <h1 class="text-[28px] leading-tight font-semibold tracking-[-0.02em] text-[#1d1d1f] dark:text-white">
            {{ t('menu.scheduledTasks') }}
          </h1>
          <p class="text-[#6e6e73] dark:text-gray-400 mt-1.5 text-[15px]">
            {{ t('scheduler.subtitle') }}
          </p>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <n-select
            v-model:value="enabledFilter"
            :options="filterOptions"
            class="w-32"
            :aria-label="t('scheduler.columns.status')"
            @update:value="reloadFromFirstPage"
          />
          <n-button
            secondary
            circle
            :aria-label="t('common.refresh')"
            :title="t('common.refresh')"
            data-testid="scheduler-refresh"
            @click="loadTasks"
          >
            <template #icon>
              <n-icon><refresh-outline /></n-icon>
            </template>
          </n-button>
          <n-button type="primary" data-testid="scheduler-create" @click="openCreateModal">
            <template #icon>
              <n-icon><add-outline /></n-icon>
            </template>
            {{ t('scheduler.create') }}
          </n-button>
        </div>
      </div>

      <!-- 列表卡片 -->
      <div class="bg-white dark:bg-gray-800 rounded-2xl border border-black/[0.07] dark:border-gray-700 shadow-[0_1px_2px_rgba(0,0,0,0.03)] overflow-hidden">
        <div v-if="loading" data-testid="scheduler-loading-skeleton" aria-hidden="true" class="p-5 space-y-3 animate-pulse">
          <div class="h-9 rounded-lg bg-[#f5f5f7] dark:bg-gray-700" />
          <div v-for="i in 4" :key="i" class="h-14 rounded-lg bg-[#f8f8fa] dark:bg-gray-700/60" />
        </div>

        <div v-else-if="loadError" class="py-12">
          <n-result status="error" :title="t('scheduler.loadFailed')" :description="loadErrorMsg">
            <template #footer>
              <n-button type="primary" @click="loadTasks">{{ t('common.refresh') }}</n-button>
            </template>
          </n-result>
        </div>

        <div v-else-if="!loading && tasks.length === 0" class="px-6 py-16 text-center" data-testid="scheduler-empty">
          <div class="mx-auto mb-4 flex h-12 w-12 items-center justify-center rounded-[15px] bg-[#eef6ff] dark:bg-blue-900/30">
            <n-icon size="23" class="text-[#0071e3]"><calendar-outline /></n-icon>
          </div>
          <h3 class="text-[17px] font-semibold text-[#1d1d1f] dark:text-white">{{ t('scheduler.noData') }}</h3>
          <p class="mx-auto mt-1.5 max-w-md text-[13px] leading-relaxed text-[#6e6e73] dark:text-gray-400">
            {{ t('scheduler.noDataHint') }}
          </p>
          <n-button class="mt-5" type="primary" @click="openCreateModal">
            <template #icon>
              <n-icon><add-outline /></n-icon>
            </template>
            {{ t('scheduler.create') }}
          </n-button>
        </div>

        <div v-else class="p-1 sm:p-2">
          <n-data-table
            :columns="columns"
            :data="tasks"
            :pagination="pagination"
            :row-key="(row: ScheduledTask) => row.id"
            :bordered="false"
            :single-line="false"
            class="scheduler-table"
          />
        </div>
      </div>
    </div>

    <!-- 新建定时任务弹窗 -->
    <n-modal
      v-model:show="createModal.show"
      :title="t('scheduler.modal.title')"
      preset="card"
      class="max-w-2xl"
      @after-leave="resetCreateForm"
    >
      <n-spin :show="saving">
        <n-form ref="formRef" :model="form" :rules="formRules" label-placement="top" class="mt-2">
          <n-form-item :label="t('scheduler.modal.name')" path="name">
            <n-input v-model:value="form.name" :placeholder="t('scheduler.modal.namePlaceholder')" />
          </n-form-item>

          <n-form-item :label="t('scheduler.modal.scheduleType')" path="schedule_type">
            <n-radio-group v-model:value="form.schedule_type" name="schedule-type-group">
              <n-space>
                <n-radio-button value="cron">{{ t('scheduler.modal.type.cron') }}</n-radio-button>
                <n-radio-button value="interval">{{ t('scheduler.modal.type.interval') }}</n-radio-button>
                <n-radio-button value="once">{{ t('scheduler.modal.type.once') }}</n-radio-button>
              </n-space>
            </n-radio-group>
          </n-form-item>

          <template v-if="form.schedule_type === 'cron'">
            <n-form-item :label="t('scheduler.modal.cronExpr')" path="cron_expr">
              <n-input v-model:value="form.cron_expr" :placeholder="t('scheduler.modal.cronPlaceholder')" />
            </n-form-item>
            <div class="-mt-2 mb-4 text-xs text-[#86868b] dark:text-gray-400">
              {{ t('scheduler.modal.cronPreview') }}:
              <span class="font-medium text-[#0071e3] dark:text-blue-400">{{ cronPreview }}</span>
            </div>
            <n-form-item :label="t('scheduler.modal.timezone')" path="timezone">
              <n-select v-model:value="form.timezone" :options="timezoneOptions" />
            </n-form-item>
          </template>

          <template v-else-if="form.schedule_type === 'interval'">
            <n-form-item :label="t('scheduler.modal.intervalSeconds')" path="interval_seconds">
              <n-input-number
                v-model:value="form.interval_seconds"
                :min="MIN_INTERVAL_SECONDS"
                :step="60"
                class="w-full"
                :placeholder="t('scheduler.modal.intervalHint', { n: MIN_INTERVAL_SECONDS })"
              />
            </n-form-item>
            <div class="-mt-2 mb-4 text-xs text-[#86868b] dark:text-gray-400">
              {{ t('scheduler.modal.intervalHint', { n: MIN_INTERVAL_SECONDS }) }}
            </div>
          </template>

          <template v-else>
            <n-form-item :label="t('scheduler.modal.onceAt')" path="once_at">
              <n-date-picker
                v-model:value="form.once_at"
                type="datetime"
                clearable
                class="w-full"
                :placeholder="t('scheduler.modal.onceAtHint')"
              />
            </n-form-item>
          </template>

          <n-form-item :label="t('scheduler.modal.prompt')" path="prompt">
            <n-input
              v-model:value="form.prompt"
              type="textarea"
              :autosize="{ minRows: 4, maxRows: 10 }"
              :placeholder="t('scheduler.modal.promptPlaceholder')"
            />
          </n-form-item>

          <n-form-item :label="t('scheduler.modal.enabled')" path="enabled">
            <n-switch v-model:value="form.enabled" />
          </n-form-item>
        </n-form>
      </n-spin>
      <template #footer>
        <div class="flex justify-end gap-2">
          <n-button @click="createModal.show = false">{{ t('common.cancel') }}</n-button>
          <n-button
            type="primary"
            :loading="saving"
            @click="submitCreate"
          >
            {{ t('common.save') }}
          </n-button>
        </div>
      </template>
    </n-modal>

    <!-- 运行结果（Agent 任务）弹窗 -->
    <n-modal
      :show="resultModal.show"
      :title="t('scheduler.result.title')"
      preset="card"
      class="max-w-xl"
      @update:show="onResultShowChange"
    >
      <n-spin :show="resultModal.loading">
        <div v-if="resultModal.error" class="py-4">
          <n-result status="warning" :title="t('scheduler.result.unavailable')" :description="resultModal.error" size="small" />
        </div>
        <n-descriptions v-else-if="resultModal.view" label-placement="left" bordered :column="1" class="mt-2">
          <n-descriptions-item :label="t('scheduler.result.taskId')">
            <div class="flex items-center gap-2">
              <span class="font-mono text-xs">{{ resultModal.taskId }}</span>
              <n-button text type="primary" size="tiny" @click="copyTaskId">{{ t('common.copy') }}</n-button>
            </div>
          </n-descriptions-item>
          <n-descriptions-item :label="t('scheduler.result.state')">
            <n-tag :type="taskStateTagType(resultModal.view.state)" size="small" round :bordered="false">
              {{ taskStateText(resultModal.view.state) }}
            </n-tag>
          </n-descriptions-item>
          <n-descriptions-item :label="t('scheduler.result.progress')">
            {{ resultModal.view.completed_steps }} / {{ resultModal.view.total_steps ?? '-' }}
          </n-descriptions-item>
          <n-descriptions-item :label="t('scheduler.result.query')">
            <span class="text-sm break-all">{{ resultModal.view.query }}</span>
          </n-descriptions-item>
          <n-descriptions-item v-if="resultModal.view.last_error" :label="t('scheduler.result.error')">
            <span class="text-sm break-all text-red-500">{{ resultModal.view.last_error }}</span>
          </n-descriptions-item>
        </n-descriptions>
      </n-spin>
      <template #footer>
        <div class="flex justify-end">
          <n-button
            round
            secondary
            class="result-refresh-btn"
            :loading="resultModal.refreshing"
            @click="refreshResult"
          >
            <template #icon>
              <n-icon><refresh-outline /></n-icon>
            </template>
            {{ t('scheduler.result.refresh') }}
          </n-button>
        </div>
      </template>
    </n-modal>
  </div>
</template>

<script setup lang="ts">
import { computed, h, onBeforeUnmount, onMounted, reactive, ref, type VNode } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  NButton,
  NIcon,
  NSpace,
  NTag,
  NTooltip,
  useDialog,
  NDataTable,
  NDatePicker,
  NDescriptions,
  NDescriptionsItem,
  NForm,
  NFormItem,
  NInput,
  NInputNumber,
  NModal,
  NRadioButton,
  NRadioGroup,
  NResult,
  NSelect,
  NSpin,
  NSwitch,
  type DataTableColumns,
  type FormInst,
  type FormRules
} from 'naive-ui'
import {
  AddOutline,
  CalendarOutline,
  FlashOutline,
  PauseOutline,
  PlayOutline,
  RefreshOutline,
  TrashOutline,
} from '@vicons/ionicons5'
import { agentApi } from '@/api/agent'
import { apiUnwrap } from '@/utils/apiUnwrap'
import {
  createScheduledTask,
  deleteScheduledTask,
  listScheduledTasks,
  MAX_CRON_LENGTH,
  MAX_NAME_LENGTH,
  MAX_PROMPT_LENGTH,
  MIN_INTERVAL_SECONDS,
  pauseScheduledTask,
  resumeScheduledTask,
  runNowScheduledTask,
  type ScheduledTask,
  type ScheduleType,
} from '@/api/scheduledTask'
import type { AgentTaskState, AgentTaskView } from '@/types/agent'
import { extractApiError } from '@/utils/apiError'
import { cronToHuman } from '@/utils/cronHuman'
import { copyToClipboard, formatDate } from '@/utils/format'
import { useDedupedMessage } from '@/utils/message'

const { t, te } = useI18n()
const message = useDedupedMessage()
const dialog = useDialog()

// ── 列表 ──────────────────────────────────────────────────────────────

const loading = ref(false)
const loadError = ref(false)
const loadErrorMsg = ref('')
const tasks = ref<ScheduledTask[]>([])
const enabledFilter = ref<'all' | 'enabled' | 'paused'>('all')

const filterOptions = computed(() => [
  { label: t('scheduler.filterAll'), value: 'all' },
  { label: t('scheduler.filterEnabled'), value: 'enabled' },
  { label: t('scheduler.filterPaused'), value: 'paused' },
])

const pagination = reactive({
  page: 1,
  pageSize: 10,
  itemCount: 0,
  showSizePicker: true,
  pageSizes: [10, 20, 50],
  onChange: (page: number) => {
    pagination.page = page
    loadTasks()
  },
  onUpdatePageSize: (pageSize: number) => {
    pagination.pageSize = pageSize
    pagination.page = 1
    loadTasks()
  },
})

async function loadTasks() {
  loading.value = true
  loadError.value = false
  try {
    const params: { skip: number; limit: number; enabled?: boolean } = {
      skip: (pagination.page - 1) * pagination.pageSize,
      limit: pagination.pageSize,
    }
    if (enabledFilter.value !== 'all') params.enabled = enabledFilter.value === 'enabled'
    const res = await listScheduledTasks(params)
    tasks.value = res.data.items
    pagination.itemCount = res.data.total
  } catch (error: unknown) {
    loadError.value = true
    loadErrorMsg.value = extractApiError(error, t('common.failed'))
  } finally {
    loading.value = false
  }
}

function reloadFromFirstPage() {
  pagination.page = 1
  loadTasks()
}

// ── 计划/状态展示 ─────────────────────────────────────────────────────

/** 间隔秒数 → 人话（分钟/小时整倍数收敛，否则秒）。 */
function intervalText(seconds: number): string {
  if (seconds % 3600 === 0) return t('scheduler.plan.intervalHours', { n: seconds / 3600 })
  if (seconds % 60 === 0) return t('scheduler.plan.intervalMinutes', { n: seconds / 60 })
  return t('scheduler.plan.intervalSeconds', { n: seconds })
}

/** 计划主文案：cron → 人话（子集外回落原始表达式）；interval/once → 人话。 */
function planText(task: ScheduledTask): string {
  if (task.schedule_type === 'cron' && task.cron_expr) {
    return cronToHuman(task.cron_expr, t) ?? task.cron_expr
  }
  if (task.schedule_type === 'interval' && task.interval_seconds != null) {
    return intervalText(task.interval_seconds)
  }
  if (task.schedule_type === 'once') {
    return t('scheduler.plan.onceAt', { time: formatDate(task.once_at) })
  }
  return '-'
}

/** 计划副文案：原始表达式/秒数 + 时区（仅 cron 的时区影响解释）。 */
function planSubText(task: ScheduledTask): string {
  if (task.schedule_type === 'cron' && task.cron_expr) {
    return `${task.cron_expr} · ${task.timezone}`
  }
  if (task.schedule_type === 'interval' && task.interval_seconds != null) {
    return `${task.interval_seconds}s`
  }
  if (task.schedule_type === 'once') {
    return formatDate(task.once_at)
  }
  return ''
}

/** 已完成的单次任务：enabled=false 且无下次运行且跑过。 */
function isCompletedOnce(task: ScheduledTask): boolean {
  return task.schedule_type === 'once' && task.last_run_at != null && task.next_run_at == null
}

const runStatusTagType = (status: string): 'success' | 'error' | 'info' =>
  status === 'success' ? 'success' : status === 'failed' ? 'error' : 'info'

function statusCell(task: ScheduledTask): VNode {
  const tags: VNode[] = []
  if (isCompletedOnce(task)) {
    tags.push(
      h(NTag, { type: 'info', size: 'small', round: true, bordered: false }, {
        default: () => t('scheduler.statusFinished'),
      }),
    )
  } else {
    tags.push(
      h(NTag, { type: task.enabled ? 'success' : 'default', size: 'small', round: true, bordered: false }, {
        default: () => (task.enabled ? t('scheduler.statusEnabled') : t('scheduler.statusPaused')),
      }),
    )
  }
  if (task.last_status) {
    const label = te(`scheduler.lastStatus.${task.last_status}`)
      ? t(`scheduler.lastStatus.${task.last_status}`)
      : task.last_status
    const tag = h(
      NTag,
      { type: runStatusTagType(task.last_status), size: 'small', round: true, bordered: false },
      { default: () => label },
    )
    tags.push(task.last_status === 'failed' && task.last_error ? h(NTooltip, null, {
      trigger: () => tag,
      default: () => h('div', { class: 'max-w-xs break-all' }, task.last_error as string),
    }) : tag)
  }
  if (task.skipped_overlap_count > 0) {
    tags.push(
      h(NTag, { type: 'warning', size: 'small', round: true, bordered: false }, {
        default: () => t('scheduler.skippedOverlap', { n: task.skipped_overlap_count }),
      }),
    )
  }
  return h('div', { class: 'flex flex-wrap gap-1' }, tags)
}

// ── 行操作 ────────────────────────────────────────────────────────────

const actionPending = ref<string | null>(null)

function reasonText(reason: string): string {
  const key = `scheduler.runNowReason.${reason}`
  return te(key) ? t(key) : t('scheduler.runNowReason.unknown', { reason })
}

async function handleRunNow(task: ScheduledTask) {
  actionPending.value = task.id
  try {
    const res = await runNowScheduledTask(task.id)
    if (res.data.triggered) {
      message.success(t('scheduler.runNowTriggered'))
    } else {
      // 后端语义如实呈现：overlap = 上一轮未完，跳过不排队
      message.warning(reasonText(res.data.reason))
    }
    loadTasks()
  } catch (error: unknown) {
    message.error(extractApiError(error, t('common.failed')))
  } finally {
    actionPending.value = null
  }
}

async function handleToggle(task: ScheduledTask) {
  actionPending.value = task.id
  try {
    if (task.enabled) {
      await pauseScheduledTask(task.id)
      message.success(t('common.success'))
    } else {
      // 409（单次已跑完）/ 400 等由后端原文呈现
      await resumeScheduledTask(task.id)
      message.success(t('common.success'))
    }
    loadTasks()
  } catch (error: unknown) {
    message.error(extractApiError(error, t('common.failed')))
  } finally {
    actionPending.value = null
  }
}

function handleDelete(task: ScheduledTask) {
  dialog.warning({
    title: t('scheduler.deleteTitle'),
    content: t('scheduler.deleteConfirm', { name: task.name }),
    positiveText: t('common.confirm'),
    negativeText: t('common.cancel'),
    onPositiveClick: async () => {
      try {
        await deleteScheduledTask(task.id)
        message.success(t('common.success'))
        loadTasks()
      } catch (error: unknown) {
        message.error(extractApiError(error, t('common.failed')))
      }
    },
  })
}

// ── 运行结果（Agent 任务）弹窗 ────────────────────────────────────────

/** 运行中任务的结果自动轮询间隔（关闭弹窗即停、后台标签页跳过）。 */
const RESULT_POLL_INTERVAL_MS = 3000

const resultModal = reactive({
  show: false,
  loading: false,
  refreshing: false,
  error: '',
  taskId: '',
  view: null as AgentTaskView | null,
})

/** 非终止态才值得轮询；完成/失败/取消等都已是终局，不再变化。 */
function isRunningTaskState(state: AgentTaskState): boolean {
  return !['completed', 'failed', 'cancelled', 'rejected', 'abandoned'].includes(state)
}

let resultPollTimer: ReturnType<typeof setInterval> | null = null
// 请求代际：关闭弹窗 / 新一轮拉取会让在途轮询响应作废，防止旧数据回写
let resultFetchSeq = 0

function stopResultPolling() {
  if (resultPollTimer !== null) {
    clearInterval(resultPollTimer)
    resultPollTimer = null
  }
}

function startResultPolling() {
  stopResultPolling()
  resultPollTimer = setInterval(() => {
    // 后台标签页暂停：不烧请求；回到前台后下一拍自然续上
    if (document.visibilityState === 'hidden') return
    void loadResultTask('poll')
  }, RESULT_POLL_INTERVAL_MS)
}

type ResultFetchMode = 'initial' | 'manual' | 'poll'

async function loadResultTask(mode: ResultFetchMode): Promise<AgentTaskView | null> {
  const seq = ++resultFetchSeq
  if (mode === 'initial') {
    resultModal.loading = true
    resultModal.error = ''
  } else if (mode === 'manual') {
    resultModal.refreshing = true
  }
  try {
    const res = await agentApi.getTask(resultModal.taskId)
    if (seq !== resultFetchSeq) return null // 过期响应（弹窗已关或已被更新的一轮取代）
    // GET /agent/tasks/{id} → {success, data: <AgentTaskView>} → apiUnwrap 解一层
    const view = apiUnwrap<AgentTaskView>(res)
    resultModal.view = view
    resultModal.error = '' // 手动刷新可把"不可用"恢复为正常结果
    if (!isRunningTaskState(view.state)) stopResultPolling()
    if (mode === 'manual') message.success(t('scheduler.result.refreshed'))
    return view
  } catch (error: unknown) {
    if (seq !== resultFetchSeq) return null
    if (mode === 'initial') {
      // agent 任务端点有独立的 org/归属闸门：读不到就如实说"不可用"
      resultModal.error = extractApiError(error, t('scheduler.result.unavailable'))
    } else if (mode === 'manual') {
      // 手动刷新失败保留旧内容，toast 如实提示
      message.error(extractApiError(error, t('scheduler.result.unavailable')))
    }
    // poll 失败静默：不打断展示，下一拍重试
    return null
  } finally {
    if (seq === resultFetchSeq) {
      if (mode === 'initial') resultModal.loading = false
      if (mode === 'manual') resultModal.refreshing = false
    }
  }
}

async function openResult(taskId: string) {
  stopResultPolling()
  resultModal.show = true
  resultModal.error = ''
  resultModal.taskId = taskId
  resultModal.view = null
  const view = await loadResultTask('initial')
  if (resultModal.show && view && isRunningTaskState(view.state)) {
    startResultPolling()
  }
}

/** 手动刷新：一次点击只发一轮拉取；loading 期间按钮自身给进行中反馈。 */
function refreshResult() {
  void loadResultTask('manual')
}

/** 弹窗关闭（关闭按钮 / 遮罩 / 程序化）→ 立即停轮询并作废在途响应。 */
function onResultShowChange(show: boolean) {
  resultModal.show = show
  if (!show) {
    stopResultPolling()
    resultFetchSeq++
  }
}

onBeforeUnmount(() => {
  stopResultPolling()
})

function taskStateText(state: AgentTaskState): string {
  const key = `scheduler.result.taskState.${state}`
  return te(key) ? t(key) : state
}

function taskStateTagType(state: AgentTaskState): 'success' | 'error' | 'info' | 'warning' | 'default' {
  if (state === 'completed') return 'success'
  if (state === 'failed' || state === 'cancelled' || state === 'rejected' || state === 'abandoned') return 'error'
  if (state === 'pending' || state === 'waiting_tool' || state === 'waiting_human') return 'default'
  if (state === 'running') return 'info'
  return 'warning'
}

async function copyTaskId() {
  const ok = await copyToClipboard(resultModal.taskId)
  message[ok ? 'success' : 'error'](t(ok ? 'common.copySuccess' : 'common.copyFailed'))
}

// ── 列定义 ────────────────────────────────────────────────────────────

const columns = computed<DataTableColumns<ScheduledTask>>(() => [
  {
    title: t('scheduler.columns.name'),
    key: 'name',
    minWidth: 200,
    ellipsis: { tooltip: true },
    render: (row) =>
      h('div', { class: 'py-1' }, [
        h('div', { class: 'font-medium text-[#1d1d1f] dark:text-gray-100' }, row.name),
        h('div', { class: 'text-xs text-[#86868b] dark:text-gray-500 truncate mt-0.5' }, row.prompt),
      ]),
  },
  {
    title: t('scheduler.columns.schedule'),
    key: 'schedule',
    minWidth: 220,
    render: (row) =>
      h('div', { class: 'py-1' }, [
        h('div', { class: 'text-sm text-[#1d1d1f] dark:text-gray-200' }, planText(row)),
        h('div', { class: 'text-xs text-[#86868b] dark:text-gray-500 mt-0.5 font-mono' }, planSubText(row)),
      ]),
  },
  {
    title: t('scheduler.columns.status'),
    key: 'status',
    minWidth: 150,
    render: (row) => h('div', { class: 'py-1' }, [statusCell(row)]),
  },
  {
    title: t('scheduler.columns.lastRun'),
    key: 'last_run_at',
    minWidth: 170,
    render: (row) => {
      const children: VNode[] = [
        h(
          'div',
          { class: 'text-sm text-[#1d1d1f] dark:text-gray-200' },
          row.last_run_at ? formatDate(row.last_run_at) : t('scheduler.neverRun'),
        ),
      ]
      if (row.last_task_id) {
        children.push(
          h(
            NButton,
            {
              text: true,
              type: 'primary',
              size: 'tiny',
              class: 'view-result-btn',
              onClick: () => openResult(row.last_task_id as string),
            },
            { default: () => t('scheduler.viewResult') },
          ),
        )
      }
      return h('div', { class: 'py-1' }, children)
    },
  },
  {
    title: t('scheduler.columns.nextRun'),
    key: 'next_run_at',
    minWidth: 150,
    render: (row) =>
      h('div', { class: 'text-sm text-[#424245] dark:text-gray-300 py-1' }, row.next_run_at ? formatDate(row.next_run_at) : t('scheduler.noNextRun')),
  },
  {
    title: t('scheduler.columns.actions'),
    key: 'actions',
    width: 240,
    render: (row) =>
      h(NSpace, { size: 4 }, {
        default: () => [
          h(
            NButton,
            {
              size: 'small',
              quaternary: true,
              type: 'primary',
              class: 'row-run-btn',
              loading: actionPending.value === row.id,
              onClick: () => handleRunNow(row),
            },
            { icon: () => h(NIcon, null, { default: () => h(FlashOutline) }), default: () => t('scheduler.runNow') },
          ),
          h(
            NButton,
            {
              size: 'small',
              quaternary: true,
              class: 'row-toggle-btn',
              loading: actionPending.value === row.id,
              onClick: () => handleToggle(row),
            },
            {
              icon: () =>
                h(NIcon, null, { default: () => h(row.enabled ? PauseOutline : PlayOutline) }),
              default: () => (row.enabled ? t('scheduler.pause') : t('scheduler.resume')),
            },
          ),
          h(
            NButton,
            {
              size: 'small',
              quaternary: true,
              type: 'error',
              class: 'row-delete-btn',
              onClick: () => handleDelete(row),
            },
            { icon: () => h(NIcon, null, { default: () => h(TrashOutline) }), default: () => t('scheduler.delete') },
          ),
        ],
      }),
  },
])

// ── 创建表单 ──────────────────────────────────────────────────────────

const createModal = reactive({ show: false })
const formRef = ref<FormInst | null>(null)
const saving = ref(false)

function defaultForm() {
  return {
    name: '',
    prompt: '',
    schedule_type: 'cron' as ScheduleType,
    cron_expr: '',
    interval_seconds: 3600 as number | null,
    once_at: null as number | null,
    timezone: '',
    enabled: true,
  }
}
const form = reactive(defaultForm())

const timezoneOptions = computed(() => [
  { label: t('scheduler.modal.timezoneDefault'), value: '' },
  { label: 'UTC', value: 'UTC' },
  { label: 'Asia/Shanghai', value: 'Asia/Shanghai' },
  { label: 'Asia/Tokyo', value: 'Asia/Tokyo' },
  { label: 'Europe/Paris', value: 'Europe/Paris' },
  { label: 'America/New_York', value: 'America/New_York' },
])

const cronPreview = computed(() => {
  const expr = form.cron_expr.trim()
  if (!expr) return '-'
  return cronToHuman(expr, t) ?? t('scheduler.modal.cronPreviewUnknown')
})

const formRules = computed<FormRules>(() => ({
  name: [
    { required: true, message: t('validation.required'), trigger: ['input', 'blur'] },
    {
      validator: (_rule, value) =>
        String(value ?? '').trim().length > MAX_NAME_LENGTH
          ? new Error(t('scheduler.validation.nameMax', { n: MAX_NAME_LENGTH }))
          : true,
      trigger: ['input', 'blur'],
    },
  ],
  prompt: [
    { required: true, message: t('validation.required'), trigger: ['input', 'blur'] },
    {
      validator: (_rule, value) =>
        String(value ?? '').length > MAX_PROMPT_LENGTH
          ? new Error(t('scheduler.validation.promptMax', { n: MAX_PROMPT_LENGTH }))
          : true,
      trigger: ['input', 'blur'],
    },
  ],
  cron_expr: [
    {
      validator: (_rule, value) => {
        if (form.schedule_type !== 'cron') return true
        const v = String(value ?? '').trim()
        if (!v) return new Error(t('scheduler.validation.cronRequired'))
        if (v.length > MAX_CRON_LENGTH) return new Error(t('scheduler.validation.cronMax', { n: MAX_CRON_LENGTH }))
        return true
      },
      trigger: ['input', 'blur', 'change'],
    },
  ],
  interval_seconds: [
    {
      validator: (_rule, value) => {
        if (form.schedule_type !== 'interval') return true
        if (value == null) return new Error(t('scheduler.validation.intervalRequired'))
        if (Number(value) < MIN_INTERVAL_SECONDS) {
          return new Error(t('scheduler.validation.intervalMin', { n: MIN_INTERVAL_SECONDS }))
        }
        return true
      },
      trigger: ['input', 'blur', 'change'],
    },
  ],
  once_at: [
    {
      validator: (_rule, value) => {
        if (form.schedule_type !== 'once') return true
        if (value == null) return new Error(t('scheduler.validation.onceRequired'))
        if (Number(value) <= Date.now()) return new Error(t('scheduler.validation.onceFuture'))
        return true
      },
      trigger: ['input', 'blur', 'change'],
    },
  ],
}))

function openCreateModal() {
  createModal.show = true
}

function resetCreateForm() {
  Object.assign(form, defaultForm())
  formRef.value?.restoreValidation()
}

async function submitCreate() {
  try {
    await formRef.value?.validate()
  } catch {
    return
  }
  saving.value = true
  try {
    const payload = {
      name: form.name.trim(),
      prompt: form.prompt.trim(),
      schedule_type: form.schedule_type,
      enabled: form.enabled,
    } as Parameters<typeof createScheduledTask>[0]
    if (form.schedule_type === 'cron') {
      payload.cron_expr = form.cron_expr.trim()
      if (form.timezone) payload.timezone = form.timezone
    } else if (form.schedule_type === 'interval') {
      payload.interval_seconds = form.interval_seconds
    } else {
      // datetime 选择器给时间戳；转 ISO（带 Z）——后端按 UTC 存储
      payload.once_at = new Date(form.once_at as number).toISOString()
    }
    await createScheduledTask(payload)
    message.success(t('scheduler.createSuccess'))
    createModal.show = false
    reloadFromFirstPage()
  } catch (error: unknown) {
    // org fail-closed 403 / cron 语义 400 / 422 —— 后端原文如实呈现
    message.error(extractApiError(error, t('common.failed')))
  } finally {
    saving.value = false
  }
}

onMounted(() => {
  loadTasks()
})
</script>

<style scoped>
.scheduler-table :deep(.n-data-table-th) {
  background: #fbfbfd;
  color: #6e6e73;
  font-size: 12px;
  font-weight: 500;
  letter-spacing: 0.01em;
  border-bottom: 1px solid rgba(0, 0, 0, 0.06);
  padding-top: 11px;
  padding-bottom: 11px;
}
.dark .scheduler-table :deep(.n-data-table-th) {
  background: #1f2937;
  color: #9ca3af;
  border-bottom-color: rgba(255, 255, 255, 0.08);
}
.scheduler-table :deep(.n-data-table-td) {
  border-bottom: 1px solid rgba(0, 0, 0, 0.05);
  padding-top: 11px;
  padding-bottom: 11px;
  vertical-align: middle;
}
.dark .scheduler-table :deep(.n-data-table-td) {
  border-bottom-color: rgba(255, 255, 255, 0.06);
}
.scheduler-table :deep(.n-data-table-tr:hover .n-data-table-td) {
  background: #f8f9fb;
}
.dark .scheduler-table :deep(.n-data-table-tr:hover .n-data-table-td) {
  background: rgba(255, 255, 255, 0.03);
}
.scheduler-table :deep(.n-data-table-tr:last-child .n-data-table-td) {
  border-bottom: 0;
}
.scheduler-table :deep(.n-data-table__pagination) {
  padding: 12px 16px;
}
.scheduler-table :deep(.n-data-table-base-table) {
  border-radius: 14px;
}
</style>
