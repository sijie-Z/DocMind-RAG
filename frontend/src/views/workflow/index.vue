<template>
  <div class="min-h-screen bg-transparent p-5 md:p-8" data-testid="workflow-page">
    <div class="max-w-6xl mx-auto">
      <!-- 头部 -->
      <div class="mb-6 flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <h1 class="text-[28px] leading-tight font-semibold tracking-[-0.02em] text-[#1d1d1f] dark:text-white">{{ t('menu.workflow') }}</h1>
          <p class="text-[#6e6e73] dark:text-gray-400 mt-1.5 text-[15px]">{{ t('workflow.description') }}</p>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <n-button secondary @click="goToMemory">
            <template #icon><n-icon><ServerOutline /></n-icon></template>
            {{ t('workflow.memory') }}
          </n-button>
          <n-button type="primary" data-testid="workflow-new" @click="createNewWorkflow">
            <template #icon><n-icon><AddOutline /></n-icon></template>
            {{ t('workflow.newWorkflow') }}
          </n-button>
        </div>
      </div>

      <!-- 搜索栏 -->
      <div class="mb-5 flex items-center gap-3">
        <n-input
          v-model:value="searchKeyword"
          :placeholder="t('workflow.searchPlaceholder')"
          clearable
          style="max-width: 320px"
          data-testid="workflow-search"
        >
          <template #prefix>
            <n-icon class="text-[#86868b]"><SearchOutline /></n-icon>
          </template>
        </n-input>
      </div>

      <!-- 工作流列表 -->
      <div>
        <!-- Skeleton loading state -->
        <div v-if="loading" data-testid="workflow-loading" class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
          <div v-for="n in 6" :key="n" class="rounded-2xl border border-black/[0.07] dark:border-gray-700 bg-white dark:bg-gray-800 p-5 animate-pulse">
            <div class="flex items-start gap-3">
              <div class="w-11 h-11 rounded-[12px] bg-[#f0f0f2] dark:bg-gray-700" />
              <div class="flex-1 space-y-2 pt-1">
                <div class="h-4 w-1/2 rounded bg-[#f0f0f2] dark:bg-gray-700" />
                <div class="h-3 w-4/5 rounded bg-[#f0f0f2] dark:bg-gray-700" />
              </div>
            </div>
            <div class="mt-5 flex items-center justify-between">
              <div class="h-3 w-24 rounded bg-[#f0f0f2] dark:bg-gray-700" />
              <div class="h-5 w-14 rounded-full bg-[#f0f0f2] dark:bg-gray-700" />
            </div>
            <div class="mt-4 pt-4 border-t border-black/[0.05] dark:border-gray-700 flex gap-2">
              <div class="h-8 flex-1 rounded-lg bg-[#f0f0f2] dark:bg-gray-700" />
              <div class="w-8 h-8 rounded-full bg-[#f0f0f2] dark:bg-gray-700" />
              <div class="w-8 h-8 rounded-full bg-[#f0f0f2] dark:bg-gray-700" />
              <div class="w-8 h-8 rounded-full bg-[#f0f0f2] dark:bg-gray-700" />
            </div>
          </div>
        </div>

        <!-- Error state -->
        <div v-if="!loading && loadError" class="rounded-2xl border border-black/[0.07] dark:border-gray-700 bg-white dark:bg-gray-800 py-14" data-testid="workflow-load-error">
          <n-result status="error" :title="t('workflow.loadFailed')" :description="loadErrorMsg">
            <template #footer>
              <n-button type="primary" @click="loadWorkflows">{{ t('common.retry') }}</n-button>
            </template>
          </n-result>
        </div>

        <!-- Empty state：搜索无命中（≠ 空库，不劝创建） -->
        <div v-else-if="!loadError && !loading && filteredWorkflows.length === 0 && hasActiveSearch" class="rounded-2xl border border-black/[0.07] dark:border-gray-700 bg-white dark:bg-gray-800 px-6 py-16 text-center" data-testid="workflow-search-empty">
          <div class="mx-auto mb-4 flex h-12 w-12 items-center justify-center rounded-[14px] bg-[#f5f5f7] dark:bg-gray-700">
            <n-icon size="22" class="text-[#86868b]"><SearchOutline /></n-icon>
          </div>
          <h3 class="text-[17px] font-semibold text-[#1d1d1f] dark:text-white">{{ t('workflow.searchEmpty') }}</h3>
          <p class="mx-auto mt-1.5 max-w-md text-[13px] leading-relaxed text-[#6e6e73] dark:text-gray-400">
            {{ t('workflow.searchEmptyDesc', { query: searchKeyword.trim() }) }}
          </p>
          <n-button class="mt-5" secondary @click="clearSearch">{{ t('workflow.clearSearch') }}</n-button>
        </div>

        <!-- Empty state：空库 → 创建引导 -->
        <div v-else-if="!loadError && filteredWorkflows.length === 0 && !loading" class="rounded-2xl border border-black/[0.07] dark:border-gray-700 bg-white dark:bg-gray-800 px-6 py-16 text-center" data-testid="workflow-empty">
          <div class="mx-auto mb-4 flex h-12 w-12 items-center justify-center rounded-[14px] bg-[#eef6ff] dark:bg-blue-900/30">
            <n-icon size="22" class="text-[#0071e3]"><GitBranchOutline /></n-icon>
          </div>
          <h3 class="text-[17px] font-semibold text-[#1d1d1f] dark:text-white">{{ t('workflow.empty') }}</h3>
          <p class="mx-auto mt-1.5 max-w-md text-[13px] leading-relaxed text-[#6e6e73] dark:text-gray-400">
            {{ t('workflow.emptyDesc') }}
          </p>
          <n-button class="mt-5" type="primary" @click="createNewWorkflow">{{ t('workflow.createFirst') }}</n-button>
        </div>

        <div v-else class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
          <div
            v-for="item in filteredWorkflows"
            :key="item.id"
            data-testid="workflow-card"
            :data-workflow-id="item.id"
            class="group flex flex-col bg-white dark:bg-gray-800 rounded-2xl border border-black/[0.07] dark:border-gray-700 shadow-[0_1px_2px_rgba(0,0,0,0.03)] hover:border-black/[0.12] dark:hover:border-gray-600 hover:shadow-[0_12px_30px_-16px_rgba(0,0,0,0.28)] transition-all duration-200"
          >
            <!-- 内容 -->
            <div class="p-5 flex-1 flex flex-col">
              <div class="flex items-start gap-3">
                <!-- 列表响应不含 flow_data，无节点预览时只显示中性工作流图标，不谎报节点构成 -->
                <div class="w-11 h-11 shrink-0 rounded-[12px] bg-[#eef6ff] dark:bg-blue-900/30 flex items-center justify-center">
                  <n-icon v-if="item.flow_data?.nodes?.length" size="20" class="text-[#0071e3]">
                    <component :is="getNodeIcon(item.flow_data.nodes[0].type)" />
                  </n-icon>
                  <n-icon v-else size="20" class="text-[#0071e3]"><GitBranchOutline /></n-icon>
                </div>

                <div class="flex-1 min-w-0">
                  <h3 class="font-semibold text-[16px] leading-snug tracking-[-0.01em] text-[#1d1d1f] dark:text-white truncate">{{ item.name }}</h3>
                  <p class="text-[13px] leading-relaxed text-[#6e6e73] dark:text-gray-400 mt-1 line-clamp-2 min-h-[38px]">{{ item.description || t('common.noDescription') }}</p>
                </div>

                <n-dropdown :options="getActionOptions(item.id)" trigger="click">
                  <n-button quaternary circle size="small" class="-mr-1 -mt-1" :aria-label="t('workflow.moreActions')" :title="t('workflow.moreActions')">
                    <template #icon><n-icon><EllipsisVertical /></n-icon></template>
                  </n-button>
                </n-dropdown>
              </div>

              <!-- 元信息 -->
              <div class="mt-4 flex items-center justify-between gap-2">
                <div class="flex items-center gap-3 text-[12px] text-[#86868b] dark:text-gray-500 min-w-0">
                  <span class="flex items-center gap-1 whitespace-nowrap">
                    <n-icon size="13"><TimeOutline /></n-icon>
                    {{ formatDate(item.updated_at) }}
                  </span>
                  <span v-if="item.flow_data?.nodes?.length" class="flex items-center gap-1 whitespace-nowrap">
                    <n-icon size="13"><GitNetworkOutline /></n-icon>
                    {{ t('workflow.nodeCount', { n: item.flow_data.nodes.length }) }}
                  </span>
                </div>
                <span
                  class="inline-flex shrink-0 items-center gap-1 rounded-full px-2.5 py-[3px] text-[11px] font-medium leading-4"
                  :class="item.is_active
                    ? 'bg-[#eaf7ee] text-[#1a7f42] dark:bg-emerald-900/30 dark:text-emerald-300'
                    : 'bg-[#f5f5f7] text-[#6e6e73] dark:bg-gray-700 dark:text-gray-300'"
                >
                  <n-icon size="12">
                    <CheckmarkCircleOutline v-if="item.is_active" />
                    <PauseCircleOutline v-else />
                  </n-icon>
                  {{ item.is_active ? t('workflow.enabled') : t('workflow.disabled') }}
                </span>
              </div>
            </div>

            <!-- 操作按钮 -->
            <div class="flex items-center gap-2 border-t border-black/[0.05] dark:border-gray-700/70 px-5 py-3.5">
              <n-button size="small" type="primary" class="flex-1" data-testid="workflow-edit" :data-workflow-id="item.id" @click="openEditor(item.id)">
                <template #icon><n-icon><CreateOutline /></n-icon></template>
                {{ t('common.edit') }}
              </n-button>
              <n-button size="small" secondary circle :aria-label="t('workflow.history.button')" :title="t('workflow.history.button')" data-testid="workflow-history" :data-workflow-id="item.id" @click="openHistory(item.id)">
                <template #icon><n-icon><TimeOutline /></n-icon></template>
              </n-button>
              <n-button size="small" secondary circle :aria-label="t('workflow.triggers.button')" :title="t('workflow.triggers.button')" data-testid="workflow-triggers" :data-workflow-id="item.id" @click="openTriggers(item)">
                <template #icon><n-icon><FlashOutline /></n-icon></template>
              </n-button>
              <n-button size="small" secondary circle :aria-label="t('workflow.duplicate')" :title="t('workflow.duplicate')" data-testid="workflow-duplicate" :data-workflow-id="item.id" @click="duplicateWorkflow(item)">
                <template #icon><n-icon><CopyOutline /></n-icon></template>
              </n-button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <n-drawer v-model:show="showHistory" :width="560" placement="right">
      <n-drawer-content :title="t('workflow.history.title')" closable>
        <div data-testid="workflow-history-drawer">
        <n-card
          size="small"
          class="mb-3"
          :title="t('workflow.history.pausedTitle')"
          data-testid="workflow-paused-section"
        >
          <n-spin :show="pausedLoading">
            <div v-if="pausedExecutions.length" class="space-y-2">
              <div
                v-for="item in pausedExecutions"
                :key="item.id"
                class="rounded-md border border-gray-200 dark:border-gray-700 p-3"
                data-testid="workflow-paused-row"
                :data-execution-id="item.id"
              >
                <div class="flex items-center justify-between gap-2">
                  <div class="text-sm font-medium" data-testid="workflow-paused-reason">
                    {{ item.pause_reason || t('workflow.history.unknownPauseReason') }}
                  </div>
                  <n-tag size="small" type="warning">{{ t('workflow.history.status.paused') }}</n-tag>
                </div>
                <div class="mt-1 text-xs text-gray-500">
                  {{ item.approval_node_id || '-' }}
                  <span v-if="item.created_at"> · {{ formatDateTime(item.created_at, locale) }}</span>
                </div>
                <div class="mt-2 flex gap-2">
                  <n-button
                    size="tiny"
                    type="primary"
                    :loading="pauseActionLoading === item.id"
                    data-testid="workflow-paused-approve"
                    @click="approvePausedExecution(item)"
                  >
                    {{ t('workflow.history.resume') }}
                  </n-button>
                  <n-button
                    size="tiny"
                    tertiary
                    type="error"
                    :disabled="pauseActionLoading === item.id"
                    data-testid="workflow-paused-reject"
                    @click="openRejectModal(item)"
                  >
                    {{ t('workflow.history.reject') }}
                  </n-button>
                </div>
              </div>
            </div>
            <n-empty
              v-else
              size="small"
              :description="pausedError ? t('workflow.history.pausedLoadFailed') : t('workflow.history.pausedEmpty')"
            />
          </n-spin>
        </n-card>
        <n-spin :show="historyLoading">
          <n-data-table
            v-if="historyRows.length"
            :columns="historyColumns"
            :data="historyRows"
            :row-key="(row: ExecutionSummary) => row.id"
            :row-props="(row: ExecutionSummary) => ({ 'data-testid': 'workflow-execution-row', 'data-execution-id': row.id, 'data-version': String(row.version_number ?? '') }) as any"
            size="small"
          />
          <n-empty
            v-else
            :description="historyError ? t('workflow.history.loadFailed') : t('workflow.history.empty')"
          />
        </n-spin>
        <p v-if="historyTotal > historyRows.length" class="mt-2 text-xs text-gray-400">
          {{ t('workflow.history.truncated', { count: historyTotal }) }}
        </p>
        <n-descriptions v-if="selectedExecution" bordered :column="1" class="mt-4">
          <n-descriptions-item :label="t('workflow.history.version')">
            <span data-testid="workflow-execution-detail-version" :data-version="String(selectedExecution.version_number ?? '')">
              {{
                selectedExecution.version_number != null
                  ? `v${selectedExecution.version_number}`
                  : t('workflow.history.unknownVersion')
              }}
            </span>
          </n-descriptions-item>
          <n-descriptions-item :label="t('workflow.history.detailTitle')">
            <n-timeline>
              <n-timeline-item
                v-for="(node, idx) in (selectedExecution.node_results || [])"
                :key="idx"
                :type="nodeStatusType(node.status)"
                :title="node.node_name || node.node_type"
              >
                <div class="text-xs text-gray-500" v-if="node.duration != null">
                  {{ t('workflow.history.duration') }}: {{ node.duration }}ms
                </div>
                <div class="text-xs text-red-500" v-if="node.error">{{ node.error }}</div>
              </n-timeline-item>
            </n-timeline>
          </n-descriptions-item>
        </n-descriptions>
        </div>
      </n-drawer-content>
    </n-drawer>

    <n-drawer v-model:show="showTriggers" :width="640" placement="right">
      <n-drawer-content :title="t('workflow.triggers.title')" closable>
        <WorkflowTriggerPanel
          v-if="showTriggers && triggerTarget"
          :workflow-id="triggerTarget?.id"
          :workflow-name="triggerTarget.name"
          @changed="loadWorkflows"
        />
      </n-drawer-content>
    </n-drawer>

    <!-- 批次七十一：拒绝审批（原因进入执行记录与审计） -->
    <n-modal
      v-model:show="showRejectModal"
      preset="card"
      :title="t('workflow.history.rejectTitle')"
      :style="{ width: '440px' }"
      data-testid="workflow-reject-modal"
    >
      <n-input
        v-model:value="rejectReason"
        type="textarea"
        :placeholder="t('workflow.history.rejectReasonPlaceholder')"
        :autosize="{ minRows: 3, maxRows: 6 }"
        data-testid="workflow-reject-reason"
      />
      <template #footer>
        <div class="flex justify-end gap-2">
          <n-button @click="showRejectModal = false">{{ t('common.cancel') }}</n-button>
          <n-button
            type="error"
            :loading="pauseActionLoading != null"
            data-testid="workflow-reject-confirm"
            @click="confirmRejectExecution"
          >
            {{ t('workflow.history.reject') }}
          </n-button>
        </div>
      </template>
    </n-modal>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, h } from 'vue'
import { useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import {
  NIcon,
  NButton,
  NSpin,
  NTag,
  NInput,
  NDropdown,
  NDrawer,
  NDrawerContent,
  NTimeline,
  NTimelineItem,
  NDataTable,
  NDescriptions,
  NDescriptionsItem,
  useDialog,
  NEmpty,
  NResult,
  NModal,
  NCard
} from 'naive-ui'
import { useDedupedMessage } from '@/utils/message'
import { getErrorMessage } from '@/utils/apiError'
import { formatDateTime, parseApiDate } from '@/utils/format'
import {
  AddOutline, CreateOutline, TrashOutline, GitBranchOutline, SearchOutline,
  TimeOutline, GitNetworkOutline, CheckmarkCircleOutline, EllipsisVertical, CopyOutline, ServerOutline,
  HardwareChipOutline, ChatbubbleEllipsesOutline, VolumeHighOutline, EnterOutline, ExitOutline,
  CompassOutline, AppsOutline, FlashOutline, PauseCircleOutline
} from '@vicons/ionicons5'
import { getWorkflows, getWorkflow, deleteWorkflow as deleteWorkflowApi, createWorkflow, getExecutions, getExecution, getPausedExecutions, resumeWorkflowExecution, rejectWorkflowExecution, type WorkflowConfig, type ExecutionSummary, type NodeResultItem, type PausedExecution } from '@/api/workflow'
import { apiUnwrap } from '@/utils/apiUnwrap'
import WorkflowTriggerPanel from './components/WorkflowTriggerPanel.vue'
import dayjs from 'dayjs'

interface WorkflowItem {
  id: number
  name: string
  description?: string
  flow_data?: WorkflowConfig
  is_active: boolean
  updated_at: string
}

const router = useRouter()
const { t, locale } = useI18n()
const dialog = useDialog()
const message = useDedupedMessage()

const loading = ref(false)
const loadError = ref(false)
const loadErrorMsg = ref('')
const searchKeyword = ref('')
const workflows = ref<WorkflowItem[]>([])

// 执行历史（卡片「执行历史」按钮 → drawer）
const showHistory = ref(false)
const historyLoading = ref(false)
const historyError = ref(false)
const historyRows = ref<ExecutionSummary[]>([])
const selectedExecution = ref<{
  version_number?: number | null
  node_results?: NodeResultItem[]
} | null>(null)

const historyTotal = ref(0)

// 批次七十二：工作流原生触发器（计划 / Webhook）
const showTriggers = ref(false)
const triggerTarget = ref<WorkflowItem | null>(null)

const openTriggers = (item: WorkflowItem) => {
  triggerTarget.value = item
  showTriggers.value = true
}

// ── 批次七十一：待审批执行（HITL）────────────────────────────────────
const pausedExecutions = ref<PausedExecution[]>([])
const pausedLoading = ref(false)
const pausedError = ref(false)
const pauseActionLoading = ref<number | null>(null)
const showRejectModal = ref(false)
const rejectTarget = ref<PausedExecution | null>(null)
const rejectReason = ref('')

const loadPausedExecutions = async (workflowId: number) => {
  pausedLoading.value = true
  pausedError.value = false
  try {
    const res = await getPausedExecutions({ workflow_id: workflowId, limit: 50 }, { silent: true })
    const data = apiUnwrap<{ items?: PausedExecution[] } | null>(res)
    pausedExecutions.value = data?.items || []
  } catch {
    pausedError.value = true
    pausedExecutions.value = []
  } finally {
    pausedLoading.value = false
  }
}

const approvePausedExecution = async (item: PausedExecution) => {
  if (!item.resume_token) return
  pauseActionLoading.value = item.id
  try {
    await resumeWorkflowExecution(item.id, {
      decision: 'approve',
      resume_token: item.resume_token,
    })
    message.success(t('workflow.history.resumeSuccess'))
    await Promise.all([loadPausedExecutions(item.workflow_id), refreshHistory(item.workflow_id)])
  } catch (error: unknown) {
    message.error(t('workflow.history.resumeFailed') + '：' + getErrorMessage(error, t('common.tryAgain')))
  } finally {
    pauseActionLoading.value = null
  }
}

const openRejectModal = (item: PausedExecution) => {
  rejectTarget.value = item
  rejectReason.value = ''
  showRejectModal.value = true
}

const confirmRejectExecution = async () => {
  const item = rejectTarget.value
  if (!item?.resume_token) return
  pauseActionLoading.value = item.id
  try {
    await rejectWorkflowExecution(item.id, {
      reason: rejectReason.value.trim() || undefined,
      resume_token: item.resume_token,
    })
    showRejectModal.value = false
    message.success(t('workflow.history.rejectSuccess'))
    await Promise.all([loadPausedExecutions(item.workflow_id), refreshHistory(item.workflow_id)])
  } catch (error: unknown) {
    message.error(t('workflow.history.rejectFailed') + '：' + getErrorMessage(error, t('common.tryAgain')))
  } finally {
    pauseActionLoading.value = null
  }
}

const nodeStatusType = (status: string) =>
  status === 'failed' ? 'error' : status === 'completed' ? 'success' : 'default'

const historyColumns = [
  { title: () => t('workflow.history.startedAt'), key: 'started_at',
    render: (row: ExecutionSummary) => row.started_at ? formatDateTime(row.started_at, locale.value) : '-' },
  { title: () => t('workflow.history.version'), key: 'version_number',
    render: (row: ExecutionSummary) => h('span', {
      'data-testid': 'workflow-execution-version',
      'data-version': String(row.version_number ?? ''),
    }, row.version_number != null
      ? `v${row.version_number}` : t('workflow.history.unknownVersion')) },
  { title: () => t('workflow.history.nodeStatus'), key: 'status',
    render: (row: ExecutionSummary) => t(`workflow.history.status.${row.status}`) },
  { title: () => t('workflow.history.duration'), key: 'duration',
    render: (row: ExecutionSummary) => row.started_at && row.completed_at
      ? `${Math.round((new Date(row.completed_at).getTime() - new Date(row.started_at).getTime()) / 1000)}s` : '-' },
  { title: () => t('workflow.history.errorLabel'), key: 'error_message',
    render: (row: ExecutionSummary) => row.error_message || '-' },
  { title: () => t('common.actions'), key: 'actions',
    render: (row: ExecutionSummary) => h(NButton, { size: 'tiny', quaternary: true,
      onClick: () => openExecutionDetail(row.id) }, { default: () => t('workflow.history.detailTitle') }) },
]

const filteredWorkflows = computed(() => {
  if (!searchKeyword.value) return workflows.value
  const keyword = searchKeyword.value.toLowerCase()
  return workflows.value.filter(w =>
    w.name.toLowerCase().includes(keyword) ||
    (w.description?.toLowerCase().includes(keyword))
  )
})

/** E14/C1 空态分流：有关键词时的空列表 = 搜索无命中，而非空库。 */
const hasActiveSearch = computed(() => searchKeyword.value.trim().length > 0)

const clearSearch = () => {
  searchKeyword.value = ''
}

const loadWorkflows = async () => {
  loading.value = true
  try {
    // E14/D1：页面自呈现错误（错误态 + 重试），请求静默，避免拦截器重复 toast
    const res = await getWorkflows(undefined, { silent: true })
    // GET /workflows/ → {success, data: {items: [...], total}} → apiUnwrap 归一
    const page = apiUnwrap<{ items?: WorkflowItem[] } | null>(res)
    workflows.value = page?.items || []
    loadError.value = false
    loadErrorMsg.value = ''
  } catch (error) {
    // E14/D2：失败清空旧结果，不让陈旧列表冒充当前数据
    loadError.value = true
    loadErrorMsg.value = getErrorMessage(error, t('workflow.loadFailedDesc'))
    workflows.value = []
  } finally {
    loading.value = false
  }
}

const createNewWorkflow = () => {
  router.push({ name: 'WorkflowEditor' })
}

const goToMemory = () => {
  router.push({ name: 'AgentMemory' })
}

const openEditor = (id: number) => {
  router.push({ name: 'WorkflowEditor', query: { id } })
}

const deleteWorkflow = async (id: number) => {
  dialog.warning({
    title: t('workflow.confirmDeleteTitle'),
    content: t('workflow.confirmDeleteContent'),
    positiveText: t('workflow.confirmDeletePositive'),
    negativeText: t('common.cancel'),
    onPositiveClick: async () => {
      try {
        await deleteWorkflowApi(id, { silent: true })
        message.success(t('workflow.deleteSuccess'))
        loadWorkflows()
      } catch (error: unknown) {
        message.error(t('workflow.deleteFailed') + '：' + getErrorMessage(error, t('common.tryAgain')))
      }
    }
  })
}

const duplicateWorkflow = async (item: WorkflowItem) => {
  try {
    // 列表响应只有 6 键、不含 flow_data（workflow.py:57-72，B7）——复制必须走
    // 详情接口取真配置，否则副本恒为空壳（旧实现直接传 item.flow_data === undefined，
    // 静默丢数据）
    const res = await getWorkflow(item.id, { silent: true })
    const detail = apiUnwrap<WorkflowItem | undefined>(res)
    if (!detail) {
      message.error(t('workflow.duplicateFailed'))
      return
    }
    await createWorkflow({
      name: `${item.name} (副本)`,
      description: item.description,
      flow_data: detail.flow_data
    }, { silent: true })
    message.success(t('workflow.duplicateSuccess'))
    loadWorkflows()
  } catch (error: unknown) {
    message.error(t('workflow.duplicateFailed') + '：' + getErrorMessage(error, t('common.tryAgain')))
  }
}

const openHistory = async (workflowId: number) => {
  showHistory.value = true
  selectedExecution.value = null
  historyLoading.value = true
  historyError.value = false
  void loadPausedExecutions(workflowId)
  try {
    const res = await getExecutions({ workflow_id: workflowId, limit: 50 })
    const data = apiUnwrap<{ items: ExecutionSummary[]; total: number } | null>(res)
    historyRows.value = data?.items || []
    historyTotal.value = data?.total || 0
  } catch (error) {
    historyError.value = true
    message.error(t('workflow.history.loadFailed') + '：' + getErrorMessage(error, t('common.tryAgain')))
    historyRows.value = []
    historyTotal.value = 0
  } finally {
    historyLoading.value = false
  }
}

/** 审批动作后刷新执行历史（不重复拉暂停列表）。 */
const refreshHistory = async (workflowId: number) => {
  try {
    const res = await getExecutions({ workflow_id: workflowId, limit: 50 })
    const data = apiUnwrap<{ items: ExecutionSummary[]; total: number } | null>(res)
    historyRows.value = data?.items || []
    historyTotal.value = data?.total || 0
  } catch {
    // 历史刷新失败不清空已显示数据。
  }
}

const openExecutionDetail = async (executionId: number) => {
  try {
    const res = await getExecution(executionId)
    const data = apiUnwrap<{ version_number?: number | null; node_results?: NodeResultItem[] } | null>(res)
    selectedExecution.value = data || null
  } catch (error) {
    message.error(t('workflow.history.detailFailed') + '：' + getErrorMessage(error, t('common.tryAgain')))
  }
}

const getActionOptions = (id: number) => [
  {
    label: t('common.edit'),
    key: 'edit',
    icon: () => h(NIcon, null, { default: () => h(CreateOutline) }),
    props: {
      onClick: () => openEditor(id)
    }
  },
  {
    label: t('common.copy'),
    key: 'duplicate',
    icon: () => h(NIcon, null, { default: () => h(CopyOutline) }),
    props: {
      onClick: () => {
        const workflow = workflows.value.find(w => w.id === id)
        if (workflow) duplicateWorkflow(workflow)
      }
    }
  },
  {
    type: 'divider',
    key: 'd1'
  },
  {
    label: t('common.delete'),
    key: 'delete',
    icon: () => h(NIcon, null, { default: () => h(TrashOutline) }),
    props: {
      style: 'color: #dc2626',
      onClick: () => deleteWorkflow(id)
    }
  }
]

const getNodeIcon = (type: string) => {
  const iconMap: Record<string, unknown> = {
    input: EnterOutline, output: ExitOutline,
    llm_openai: HardwareChipOutline, llm_deepseek: HardwareChipOutline, llm_qwen: ChatbubbleEllipsesOutline,
    tool_search: SearchOutline, tool_tts: VolumeHighOutline,
    condition: GitBranchOutline, router: CompassOutline,
    memory: ServerOutline
  }
  return iconMap[type] || AppsOutline
}

const formatDate = (date: string) => {
  const parsed = parseApiDate(date)
  return parsed ? dayjs(parsed).format('MM-DD HH:mm') : '-'
}

onMounted(() => {
  loadWorkflows()
})
</script>