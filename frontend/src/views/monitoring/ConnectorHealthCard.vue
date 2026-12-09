<template>
  <div
    data-test="connector-health-card"
    class="bg-white/90 dark:bg-gray-800/90 backdrop-blur rounded-2xl border border-slate-200/60 dark:border-gray-700/60 p-5 shadow-sm"
  >
    <div class="flex items-center gap-3 mb-4">
      <div class="w-10 h-10 rounded-xl bg-blue-100 dark:bg-blue-900/40 flex items-center justify-center">
        <n-icon size="20" class="text-blue-600 dark:text-blue-400"><LinkOutline /></n-icon>
      </div>
      <div>
        <h3 class="text-sm font-semibold text-slate-700 dark:text-slate-300">
          {{ t('monitoring.connectorHealth') }}
        </h3>
        <p class="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
          {{ t('monitoring.connectorHealthDesc') }}
        </p>
      </div>
    </div>

    <!-- 无组织上下文：显式空态，不留白 -->
    <div
      v-if="orgId == null"
      data-test="connector-health-no-org"
      class="rounded-xl border border-dashed border-slate-300 dark:border-gray-600 p-6 text-center space-y-2"
    >
      <p class="text-sm text-slate-600 dark:text-slate-400">{{ t('monitoring.connectorNoOrganization') }}</p>
    </div>

    <!-- 加载态：首次加载（没有旧数据）才显示整块 spin；刷新时保留旧数据 -->
    <div v-else-if="loading && !overview" data-test="connector-health-loading" class="py-10 text-center">
      <n-spin size="small" />
      <p class="text-xs text-slate-500 dark:text-slate-400 mt-3">{{ t('common.loading') }}</p>
    </div>

    <!-- 错误态：请求带 X-Silent-Error，内联错误替代旧组织数据（不展示 stale 列表） -->
    <div
      v-else-if="loadError"
      data-test="connector-health-error"
      class="py-8 text-center space-y-3"
    >
      <n-icon size="28" class="text-red-500"><AlertCircleOutline /></n-icon>
      <p class="text-sm text-slate-600 dark:text-slate-400">{{ t('monitoring.connectorLoadFailed') }}</p>
      <p class="text-xs text-slate-500 dark:text-slate-400">{{ loadErrorMsg || t('monitoring.connectorLoadErrorDesc') }}</p>
      <n-button
        size="small"
        type="primary"
        data-test="connector-health-retry-load"
        @click="loadOverview"
      >
        {{ t('monitoring.connectorRetryLoad') }}
      </n-button>
    </div>

    <template v-else-if="overview">
      <!-- totals 行 -->
      <div class="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <div class="rounded-xl bg-red-50/70 dark:bg-red-900/20 p-3">
          <p class="text-xl font-bold text-red-600 dark:text-red-400" data-test="connector-health-total-failing">
            {{ overview.totals.failing }}
          </p>
          <p class="text-xs text-slate-500 dark:text-slate-400">{{ t('monitoring.connectorFailing') }}</p>
        </div>
        <div class="rounded-xl bg-amber-50/70 dark:bg-amber-900/20 p-3">
          <p class="text-xl font-bold text-amber-600 dark:text-amber-400" data-test="connector-health-total-error-items">
            {{ overview.totals.error_items }}
          </p>
          <p class="text-xs text-slate-500 dark:text-slate-400">{{ t('monitoring.connectorErrorItems') }}</p>
        </div>
        <div class="rounded-xl bg-blue-50/70 dark:bg-blue-900/20 p-3">
          <p class="text-xl font-bold text-blue-600 dark:text-blue-400" data-test="connector-health-total-running">
            {{ overview.totals.running }}
          </p>
          <p class="text-xs text-slate-500 dark:text-slate-400">{{ t('monitoring.connectorRunning') }}</p>
        </div>
        <div class="rounded-xl bg-emerald-50/70 dark:bg-emerald-900/20 p-3">
          <p class="text-xl font-bold text-emerald-600 dark:text-emerald-400" data-test="connector-health-total-due-soon">
            {{ overview.totals.due_soon }}
          </p>
          <p class="text-xs text-slate-500 dark:text-slate-400">{{ t('monitoring.connectorDueSoon') }}</p>
        </div>
      </div>

      <!-- 空态：组织尚未配置任何数据源 -->
      <div
        v-if="overview.totals.sources === 0"
        data-test="connector-health-empty"
        class="mt-4 rounded-xl border border-dashed border-slate-300 dark:border-gray-600 p-6 text-center space-y-2"
      >
        <p class="text-sm text-slate-600 dark:text-slate-400">{{ t('monitoring.connectorEmpty') }}</p>
        <p class="text-xs text-slate-500 dark:text-slate-400">{{ t('monitoring.connectorEmptyHint') }}</p>
      </div>

      <!-- 失败源列表 -->
      <template v-else>
        <div
          v-if="failingSources.length === 0"
          data-test="connector-health-all-healthy"
          class="mt-4 rounded-xl bg-emerald-50/60 dark:bg-emerald-900/20 p-4 text-sm text-emerald-700 dark:text-emerald-300"
        >
          {{ t('monitoring.connectorAllHealthy') }}
        </div>
        <div v-else class="mt-4 space-y-2">
          <div
            v-for="source in failingSources"
            :key="source.id"
            data-test="connector-health-source"
            class="flex flex-col lg:flex-row lg:items-center gap-2 rounded-xl border border-slate-200/70 dark:border-gray-700/70 p-3"
          >
            <div class="min-w-0 flex-1">
              <div class="flex items-center gap-2 flex-wrap">
                <span
                  data-test="connector-health-source-name"
                  class="text-sm font-medium text-slate-800 dark:text-slate-100 truncate"
                >
                  {{ source.name }}
                </span>
                <n-tag size="small" :bordered="false">{{ source.source_type }}</n-tag>
                <n-tag v-if="source.running" size="small" type="info" :bordered="false">
                  {{ t('monitoring.connectorRunningNow') }}
                </n-tag>
                <n-tag v-if="!source.enabled" size="small" :bordered="false">
                  {{ t('monitoring.connectorDisabled') }}
                </n-tag>
              </div>
              <div class="flex items-center gap-3 mt-1 text-xs text-slate-500 dark:text-slate-400">
                <n-tooltip v-if="source.last_error" trigger="hover">
                  <template #trigger>
                    <span data-test="connector-health-error-text" class="text-red-600 dark:text-red-400 truncate max-w-[22rem] inline-block align-bottom">
                      {{ source.last_error }}
                    </span>
                  </template>
                  {{ source.last_error }}
                </n-tooltip>
                <span data-test="connector-health-last-synced">
                  {{ t('monitoring.connectorLastSynced') }}:
                  {{ source.last_synced_at ? formatDateTime(source.last_synced_at, locale) : t('monitoring.connectorNeverSynced') }}
                </span>
              </div>
            </div>

            <div class="flex items-center gap-3 shrink-0">
              <span class="text-xs text-slate-500 dark:text-slate-400">
                {{ t('monitoring.connectorErrorCount') }}:
                <span data-test="connector-health-error-count" class="font-semibold text-red-600 dark:text-red-400">{{ source.error_count }}</span>
              </span>
              <n-button
                v-if="source.error_count > 0"
                size="small"
                type="warning"
                secondary
                data-test="connector-health-retry"
                :disabled="source.running || retryingIds.includes(source.id)"
                :loading="retryingIds.includes(source.id)"
                @click="retryFailed(source)"
              >
                {{ t('monitoring.connectorRetryFailedItems', { count: source.error_count }) }}
              </n-button>
            </div>
          </div>
        </div>

        <p
          v-if="overview.truncated"
          data-test="connector-health-truncated"
          class="mt-3 text-xs text-slate-500 dark:text-slate-400"
        >
          {{ t('monitoring.connectorTruncated', { count: overview.sources.length, total: overview.totals.sources }) }}
        </p>
      </template>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { AlertCircleOutline, LinkOutline } from '@vicons/ionicons5'
import { useDedupedMessage } from '@/utils/message'
import { getErrorMessage } from '@/utils/apiError'
import { formatDateTime } from '@/utils/format'
import {
  getConnectorHealthOverview,
  retryKnowledgeSourceFailedItems,
  type ConnectorHealthOverview,
  type ConnectorHealthOverviewSource
} from '@/api/knowledgeSources'
import { NButton, NIcon, NSpin, NTag, NTooltip } from 'naive-ui'

const props = defineProps<{
  /** 当前组织；null/undefined 时显示显式空态，不发起请求。 */
  orgId?: number | null
}>()

const { t, locale } = useI18n()
const message = useDedupedMessage()

const overview = ref<ConnectorHealthOverview | null>(null)
// 首次渲染即进入加载态（避免 orgId 非空时先闪一帧空白）。
const loading = ref(props.orgId != null)
const loadError = ref(false)
const loadErrorMsg = ref('')
const retryingIds = ref<string[]>([])
// 当前 overview 属于哪个组织：重试入口只对「已加载组织」生效，组织切换后
// 旧列表（含在途点击）不得触发旧组织的数据源请求。
const loadedOrgId = ref<number | null>(null)

const failingSources = computed<ConnectorHealthOverviewSource[]>(() =>
  (overview.value?.sources ?? []).filter(
    (source) => source.last_status === 'failed' || source.error_count > 0
  )
)

const resetState = () => {
  overview.value = null
  loadedOrgId.value = null
  loadError.value = false
  loadErrorMsg.value = ''
}

// 竞态守卫：组织切换/手动重试可能重叠，旧响应不得覆盖最新结果。
let loadSeq = 0
const loadOverview = async () => {
  const seq = ++loadSeq
  const targetOrgId = props.orgId
  if (targetOrgId == null) {
    resetState()
    loading.value = false
    return
  }
  loading.value = true
  try {
    const data = await getConnectorHealthOverview(targetOrgId)
    if (seq !== loadSeq || targetOrgId !== props.orgId) return
    overview.value = data
    loadedOrgId.value = targetOrgId
    loadError.value = false
    loadErrorMsg.value = ''
  } catch (error: unknown) {
    if (seq !== loadSeq) return
    // 组织切换/刷新失败：清掉旧组织数据并显示错误态，绝不把旧源列表当作
    // 当前组织的真实状态继续展示。
    overview.value = null
    loadedOrgId.value = null
    loadError.value = true
    loadErrorMsg.value = getErrorMessage(error, t('monitoring.connectorLoadErrorDesc'))
  } finally {
    if (seq === loadSeq) loading.value = false
  }
}

const retryFailed = async (source: ConnectorHealthOverviewSource) => {
  const targetOrgId = props.orgId
  // 只允许对当前已加载组织的数据源重试；orgId 变化（watch flush:sync 已清空
  // overview）或未加载时直接拒绝，避免请求落到旧组织的数据源上。
  if (targetOrgId == null || loadedOrgId.value !== targetOrgId) return
  if (source.running || retryingIds.value.includes(source.id)) return
  retryingIds.value = [...retryingIds.value, source.id]
  try {
    const result = await retryKnowledgeSourceFailedItems(source.id)
    if (result.reset_count <= 0) {
      message.info(t('monitoring.connectorRetryNone'))
    } else if (result.queued) {
      message.success(t('monitoring.connectorRetryQueued', { count: result.reset_count }))
    } else {
      message.info(t('monitoring.connectorRetryNotQueued', { count: result.reset_count }))
    }
    // 重试语义成功（含 queued=false）后刷新概览，错误项计数与列表须回读服务端。
    await loadOverview()
  } catch (error: unknown) {
    message.error(
      `${t('monitoring.connectorRetryError')}: ${getErrorMessage(error, t('monitoring.connectorLoadErrorDesc'))}`
    )
  } finally {
    retryingIds.value = retryingIds.value.filter((id) => id !== source.id)
  }
}

onMounted(loadOverview)
// flush:'sync'：orgId 一变化立刻清空旧组织状态，关闭「旧列表仍可点击」的窗口。
watch(
  () => props.orgId,
  () => {
    resetState()
    void loadOverview()
  },
  { flush: 'sync' }
)
</script>
