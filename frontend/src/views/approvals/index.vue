<template>
  <div class="approvals-page" data-testid="approvals-page">
    <header class="page-head">
      <div class="page-head-text">
        <h1>{{ t('menu.approvals') }}</h1>
        <p class="page-subtitle">{{ t('approvals.subtitle') }}</p>
      </div>
      <button type="button" class="btn" data-testid="approvals-refresh" :disabled="loading" @click="reload(true)">
        {{ t('approvals.refresh') }}
      </button>
    </header>

    <div class="tabs" role="tablist" :aria-label="t('approvals.tabsLabel')">
      <button
        v-for="tab in TABS"
        :key="tab"
        type="button"
        role="tab"
        class="tab"
        :data-testid="`approvals-tab-${tab}`"
        :class="{ 'tab-active': filters.status === tab }"
        :aria-selected="filters.status === tab"
        @click="switchTab(tab)"
      >
        {{ t(`approvals.tabs.${tab}`) }}
        <span v-if="tab === 'pending' && pendingCount > 0" class="tab-badge">{{ pendingCount }}</span>
      </button>
    </div>

    <form class="filters" @submit.prevent="applyFilters">
      <label class="filter-field">
        <span>{{ t('approvals.filters.tool') }}</span>
        <input
          v-model.trim="filters.tool"
          type="text"
          maxlength="128"
          :placeholder="t('approvals.filters.toolPlaceholder')"
        />
      </label>
      <label v-if="scope === 'organization'" class="filter-field">
        <span>{{ t('approvals.filters.requester') }}</span>
        <input
          v-model.trim="filters.requester"
          type="number"
          min="1"
          :placeholder="t('approvals.filters.requesterPlaceholder')"
        />
      </label>
      <label class="filter-field">
        <span>{{ t('approvals.filters.task') }}</span>
        <input
          v-model.trim="filters.task"
          type="text"
          maxlength="64"
          :placeholder="t('approvals.filters.taskPlaceholder')"
        />
      </label>
      <label class="filter-field">
        <span>{{ t('approvals.filters.from') }}</span>
        <input v-model="filters.from" type="date" />
      </label>
      <label class="filter-field">
        <span>{{ t('approvals.filters.to') }}</span>
        <input v-model="filters.to" type="date" />
      </label>
      <div class="filter-actions">
        <button type="submit" class="btn btn-primary" :disabled="loading">
          {{ t('approvals.filters.apply') }}
        </button>
        <button type="button" class="btn" :disabled="loading" @click="resetFilters">
          {{ t('approvals.filters.reset') }}
        </button>
      </div>
    </form>

    <p v-if="scope === 'self'" class="scope-hint">{{ t('approvals.scopeSelfHint') }}</p>

    <div v-if="error === 'no_org'" class="state state-empty" role="alert">
      <p class="state-title">{{ t('approvals.error.noOrgTitle') }}</p>
      <p class="state-hint">{{ t('approvals.error.noOrgHint') }}</p>
    </div>
    <div v-else-if="error" class="state state-error" role="alert" data-testid="approvals-error">
      <p class="state-title">{{ t(errorTitleKey) }}</p>
      <p class="state-hint">{{ t(errorHintKey) }}</p>
      <button type="button" class="btn" @click="reload(true)">{{ t('approvals.error.retry') }}</button>
    </div>
    <div v-else-if="loading" class="state state-loading" aria-live="polite" data-testid="approvals-loading">
      {{ t('approvals.loading') }}
    </div>
    <div v-else-if="items.length === 0" class="state state-empty" data-testid="approvals-empty">
      <p class="state-title">{{ t(`approvals.empty.${filters.status}Title`) }}</p>
      <p class="state-hint">{{ t(`approvals.empty.${filters.status}Hint`) }}</p>
    </div>
    <template v-else>
      <div class="table-scroll">
        <table class="approvals-table">
          <thead>
            <tr>
              <th scope="col">{{ t('approvals.table.created') }}</th>
              <th scope="col">{{ t('approvals.table.tool') }}</th>
              <th scope="col">{{ t('approvals.table.requester') }}</th>
              <th scope="col">{{ t('approvals.table.task') }}</th>
              <th scope="col">{{ t('approvals.table.status') }}</th>
              <th scope="col"><span class="sr-only">{{ t('approvals.table.actions') }}</span></th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="item in items"
              :key="item.approval_id"
              class="approval-row"
              data-testid="approval-row"
              :data-approval-id="item.approval_id"
              :data-task-id="item.task_id"
              :data-status="item.status"
              tabindex="0"
              :aria-label="t('approvals.table.open', { tool: item.tool_name })"
              @click="openDetail(item)"
              @keydown="onRowKeydown($event, item)"
            >
              <td class="time-cell">{{ formatTime(item.created_at) }}</td>
              <td>
                <div class="tool-cell">
                  <span>{{ item.tool_name }}</span>
                  <span v-if="item.risk_level" class="risk-badge" :class="`risk-${item.risk_level}`">
                    {{ t(`approvals.risk.${item.risk_level}`) }}
                  </span>
                </div>
              </td>
              <td>{{ item.requester.username || `#${item.requester.user_id}` }}</td>
              <td><code class="task-id">{{ item.task_id }}</code></td>
              <td>
                <span class="status-badge" :class="`status-${item.status}`">
                  {{ t(`approvals.status.${item.status}`) }}
                </span>
              </td>
              <td class="action-cell">
                <button type="button" class="btn btn-small" @click.stop="openDetail(item)">
                  {{ t('approvals.table.open') }}
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="approval-cards">
        <article
          v-for="item in items"
          :key="`card-${item.approval_id}`"
          class="approval-card"
          tabindex="0"
          @click="openDetail(item)"
          @keydown="onRowKeydown($event, item)"
        >
          <div class="card-head">
            <span class="status-badge" :class="`status-${item.status}`">
              {{ t(`approvals.status.${item.status}`) }}
            </span>
            <span class="time-cell">{{ formatTime(item.created_at) }}</span>
          </div>
          <p class="card-tool">{{ item.tool_name }}</p>
          <p class="card-meta">
            {{ item.requester.username || `#${item.requester.user_id}` }} ·
            <code class="task-id">{{ item.task_id }}</code>
          </p>
        </article>
      </div>

      <div v-if="total > 0" class="pager">
        <button type="button" class="btn" :disabled="!hasPrev || loading" @click="goPrev">
          {{ t('approvals.pagination.prev') }}
        </button>
        <span class="pager-info">{{ t('approvals.pagination.summary', { page, pages, total }) }}</span>
        <button type="button" class="btn" :disabled="!hasNext || loading" @click="goNext">
          {{ t('approvals.pagination.next') }}
        </button>
        <label class="page-size">
          <span>{{ t('approvals.pagination.pageSize') }}</span>
          <select :value="pageSize" :disabled="loading" @change="changePageSize">
            <option :value="20">20</option>
            <option :value="50">50</option>
          </select>
        </label>
      </div>
    </template>

    <div v-if="drawerOpen" class="drawer-backdrop" @click.self="closeDrawer">
      <aside
        ref="drawerEl"
        class="drawer"
        role="dialog"
        aria-modal="true"
        tabindex="-1"
        data-testid="approval-drawer"
        :aria-label="t('approvals.drawer.title')"
        @keydown="onDrawerKeydown"
      >
        <header class="drawer-head">
          <div>
            <h2 class="drawer-title">{{ t('approvals.drawer.title') }}</h2>
            <code class="task-id">{{ selected?.approval_id }}</code>
          </div>
          <button type="button" class="btn btn-small" @click="closeDrawer">
            {{ t('approvals.drawer.close') }}
          </button>
        </header>

        <p v-if="decisionNotice" class="decision-notice" role="alert" data-testid="approval-decision-notice">{{ decisionNotice }}</p>

        <div v-if="detailLoading" class="state state-loading" aria-live="polite">
          {{ t('approvals.drawer.loading') }}
        </div>
        <div v-else-if="detailError" class="state state-error" role="alert">
          <p class="state-title">{{ t(detailErrorTitleKey) }}</p>
          <button type="button" class="btn" @click="retryDetail">{{ t('approvals.error.retry') }}</button>
        </div>
        <div v-else-if="selected" class="drawer-body">
          <section class="summary-grid">
            <div class="summary-item">
              <span class="summary-label">{{ t('approvals.drawer.status') }}</span>
              <span class="status-badge" :class="`status-${selected.status}`">
                {{ t(`approvals.status.${selected.status}`) }}
              </span>
            </div>
            <div class="summary-item">
              <span class="summary-label">{{ t('approvals.drawer.runStatus') }}</span>
              <span>{{ t(`approvals.runStatus.${selected.run_status}`) }}</span>
            </div>
            <div class="summary-item">
              <span class="summary-label">{{ t('approvals.drawer.requester') }}</span>
              <span>{{ selected.requester.username || `#${selected.requester.user_id}` }}</span>
            </div>
            <div class="summary-item">
              <span class="summary-label">{{ t('approvals.drawer.created') }}</span>
              <span>{{ formatTime(selected.created_at) }}</span>
            </div>
            <div class="summary-item">
              <span class="summary-label">{{ t('approvals.drawer.expires') }}</span>
              <span>{{ selected.expires_at ? formatTime(selected.expires_at) : t('approvals.drawer.noExpiry') }}</span>
            </div>
            <div class="summary-item">
              <span class="summary-label">{{ t('approvals.drawer.tool') }}</span>
              <span>{{ selected.tool_name }}</span>
            </div>
            <div v-if="selected.decision_by" class="summary-item">
              <span class="summary-label">{{ t('approvals.drawer.decidedBy') }}</span>
              <span>
                {{ selected.decision_by.username || `#${selected.decision_by.user_id}` }}
                · {{ formatTime(selected.decided_at) }}
              </span>
            </div>
          </section>

          <section class="args-section">
            <h3 class="section-title">{{ t('approvals.drawer.args') }}</h3>
            <p v-if="selected.args_redacted" class="args-hint">{{ t('approvals.drawer.argsRedacted') }}</p>
            <ul v-if="selected.args_summary.length > 0" class="args-list">
              <li v-for="(line, idx) in selected.args_summary" :key="idx"><code>{{ line }}</code></li>
            </ul>
            <p v-else class="args-hint">{{ t('approvals.drawer.argsUnavailable') }}</p>
          </section>

          <section class="run-section">
            <router-link
              class="run-link"
              :to="{ name: 'Agent', query: { id: selected.task_id } }"
              @click="closeDrawer"
            >
              {{ t('approvals.drawer.openRun') }}
            </router-link>
            <span v-if="selected.more_pending > 0" class="more-pending">
              {{ t('approvals.drawer.morePending', { count: selected.more_pending }) }}
            </span>
          </section>

          <section v-if="selected.status === 'pending'" class="decision-section">
            <template v-if="selected.can_decide">
              <h3 class="section-title">{{ t('approvals.drawer.decisionTitle') }}</h3>
              <p class="decision-hint">{{ t('approvals.drawer.decisionHint') }}</p>
              <label class="decision-field">
                <span>{{ t('approvals.drawer.instruction') }}</span>
                <textarea
                  v-model="decisionText"
                  rows="3"
                  :maxlength="decisionTextMax"
                  data-testid="approval-note"
                  :placeholder="t('approvals.drawer.instructionPlaceholder')"
                />
              </label>
              <div v-if="decisionDraft === null" class="decision-actions">
                <button type="button" class="btn btn-primary" data-testid="approval-approve" :disabled="decisionBusy" @click="beginDecision('approve')">
                  {{ t('approvals.drawer.approve') }}
                </button>
                <button type="button" class="btn btn-danger" data-testid="approval-reject" :disabled="decisionBusy" @click="beginDecision('deny')">
                  {{ t('approvals.drawer.reject') }}
                </button>
              </div>
              <div v-else class="confirm-box" role="alertdialog">
                <p class="confirm-text">
                  {{ decisionDraft === 'approve'
                    ? t('approvals.drawer.confirmApprove')
                    : t('approvals.drawer.confirmReject') }}
                </p>
                <div class="decision-actions">
                  <button
                    type="button"
                    class="btn"
                    :class="decisionDraft === 'approve' ? 'btn-primary' : 'btn-danger'"
                    data-testid="approval-confirm"
                    :disabled="decisionBusy"
                    @click="submitDecision"
                  >
                    {{ decisionBusy ? t('approvals.drawer.submitting') : t('approvals.drawer.confirm') }}
                  </button>
                  <button type="button" class="btn" data-testid="approval-cancel" :disabled="decisionBusy" @click="cancelDecision">
                    {{ t('approvals.drawer.cancel') }}
                  </button>
                </div>
              </div>
            </template>
            <p v-else class="readonly-hint">{{ t('approvals.drawer.readonly') }}</p>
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
import { apiUnwrap } from '@/utils/apiUnwrap'
import { extractApiError } from '@/utils/apiError'
import {
  decideApprovalFromInbox,
  getApproval,
  listApprovals,
  type ApprovalDecisionError,
  type ApprovalItem,
  type ApprovalListData,
  type ApprovalStatusFilter,
} from '@/api/approvals'
import { useApprovalsStore } from '@/stores/approvals'
import { useUserStore } from '@/stores/user'

const TABS: Array<'pending' | 'decided' | 'all'> = ['pending', 'decided', 'all']

const { t } = useI18n()
const route = useRoute()
const router = useRouter()
const userStore = useUserStore()
const approvalsStore = useApprovalsStore()

const items = ref<ApprovalItem[]>([])
const total = ref(0)
// 键集游标分页：cursorStack[pageIndex] 是当前页的起始游标（首页为 null）。
// 超过后端 5000 行 offset 上限后仍可继续 next_cursor，避免页码被截断。
const cursorStack = ref<Array<string | null>>([null])
const pageIndex = ref(0)
const nextCursor = ref<string | null>(null)
const cursor = computed(() => cursorStack.value[pageIndex.value] ?? null)
const page = computed(() => pageIndex.value + 1)
const hasPrev = computed(() => pageIndex.value > 0)
const hasNext = computed(() => Boolean(nextCursor.value))
const pageSize = ref(20)
const pendingCount = ref(0)
const scope = ref<'organization' | 'self'>('self')
const loading = ref(false)
const error = ref<'' | 'no_org' | 'forbidden' | 'not_found' | 'invalid' | 'load_failed'>('')
const filters = reactive({
  status: 'pending' as ApprovalStatusFilter,
  tool: '',
  requester: '',
  task: '',
  from: '',
  to: '',
})
const drawerOpen = ref(false)
const selected = ref<ApprovalItem | null>(null)
const detailLoading = ref(false)
const detailError = ref<'' | 'forbidden' | 'not_found' | 'load_failed'>('')
const decisionDraft = ref<'approve' | 'deny' | null>(null)
const decisionText = ref('')
const decisionBusy = ref(false)
const decisionNotice = ref('')
const drawerEl = ref<HTMLElement | null>(null)

const pages = computed(() => Math.max(page.value, Math.ceil(total.value / pageSize.value)))
// 后端 note 账本上限 500；批准指令上限 2000（与 durable 决定记录一致）。
const decisionTextMax = computed(() => (decisionDraft.value === 'deny' ? 500 : 2000))

const errorTitleKey = computed(() => {
  switch (error.value) {
    case 'no_org':
      return 'approvals.error.noOrgTitle'
    case 'forbidden':
      return 'approvals.error.forbiddenTitle'
    case 'not_found':
      return 'approvals.error.notFoundTitle'
    case 'invalid':
      return 'approvals.error.invalidTitle'
    default:
      return 'approvals.error.loadFailed'
  }
})
const errorHintKey = computed(() => {
  switch (error.value) {
    case 'no_org':
      return 'approvals.error.noOrgHint'
    case 'forbidden':
      return 'approvals.error.forbiddenHint'
    case 'not_found':
      return 'approvals.error.notFoundHint'
    case 'invalid':
      return 'approvals.error.invalidHint'
    default:
      return 'approvals.error.loadFailedHint'
  }
})
const detailErrorTitleKey = computed(() =>
  detailError.value === 'not_found'
    ? 'approvals.drawer.notFound'
    : 'approvals.drawer.loadFailed',
)

function formatTime(value: string | null): string {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

function syncFromRoute(): void {
  const q = route.query
  const status = typeof q.status === 'string' ? q.status : ''
  filters.status = (TABS as string[]).includes(status)
    ? (status as ApprovalStatusFilter)
    : status === 'approved' || status === 'rejected' || status === 'expired' || status === 'cancelled'
      ? (status as ApprovalStatusFilter)
      : 'pending'
  filters.tool = typeof q.tool === 'string' ? q.tool : ''
  filters.requester = typeof q.requester === 'string' ? q.requester : ''
  filters.task = typeof q.task === 'string' ? q.task : ''
  filters.from = typeof q.from === 'string' ? q.from : ''
  filters.to = typeof q.to === 'string' ? q.to : ''
  // 游标是唯一的分页位置来源；URL 里没有 cursor 即第一页。内部 next/prev 已
  // 维护的 cursorStack 在 URL 同步时保持（仅当 cursor 不匹配时才重建）。
  const qCursor = typeof q.cursor === 'string' && q.cursor ? q.cursor : null
  if (qCursor !== cursor.value) {
    cursorStack.value = qCursor ? [null, qCursor] : [null]
    pageIndex.value = qCursor ? 1 : 0
    nextCursor.value = null
  }
  const size = Number(q.page_size)
  pageSize.value = size === 50 ? 50 : 20
}

function buildQuery(): Record<string, string> {
  const q: Record<string, string> = {
    status: filters.status,
    page_size: String(pageSize.value),
  }
  if (cursor.value) q.cursor = cursor.value
  if (filters.tool) q.tool = filters.tool
  if (filters.requester) q.requester = filters.requester
  if (filters.task) q.task = filters.task
  if (filters.from) q.from = filters.from
  if (filters.to) q.to = filters.to
  return q
}

function syncRoute(): boolean {
  const current = route.query
  const next = buildQuery()
  const changed =
    Object.keys(next).some((key) => String(current[key] ?? '') !== next[key]) ||
    Object.keys(current).some((key) => !(key in next))
  if (changed) void router.replace({ query: next }).catch(() => {})
  return changed
}

/** 查询变化交给 route watcher 统一 reload；未变化才立即 reload（避免双请求）。 */
function commitRouteAndReload(): void {
  if (!syncRoute()) void reload()
}

function dateBound(value: string, endOfDay: boolean): string | undefined {
  if (!value) return undefined
  const date = new Date(`${value}T${endOfDay ? '23:59:59' : '00:00:00'}`)
  return Number.isNaN(date.getTime()) ? undefined : date.toISOString()
}

async function reload(force = false): Promise<void> {
  const orgId = userStore.currentOrgId
  if (!orgId) {
    error.value = 'no_org'
    items.value = []
    total.value = 0
    return
  }
  loading.value = true
  error.value = ''
  try {
    const res = await listApprovals(orgId, {
      status: filters.status,
      page_size: pageSize.value,
      cursor: cursor.value || undefined,
      tool_name: filters.tool || undefined,
      requester_id: filters.requester ? Number(filters.requester) : undefined,
      task_id: filters.task || undefined,
      created_after: dateBound(filters.from, false),
      created_before: dateBound(filters.to, true),
    })
    const data = apiUnwrap<ApprovalListData>(res)
    items.value = data?.approvals || []
    total.value = Number(data?.total) || 0
    pendingCount.value = Number(data?.pending_count) || 0
    // 列表 meta 与角标同源；页面先刷新时同步 store，避免菜单继续显示旧值。
    approvalsStore.setPendingCount(pendingCount.value)
    scope.value = data?.scope === 'organization' ? 'organization' : 'self'
    nextCursor.value = data?.next_cursor ?? null
    pageSize.value = Number(data?.page_size) || pageSize.value
    if (force) void approvalsStore.refresh(orgId, { force: true })
  } catch (err) {
    const status = (err as { response?: { status?: number } })?.response?.status
    error.value =
      status === 403 ? 'forbidden' : status === 404 ? 'not_found' : status === 400 ? 'invalid' : 'load_failed'
    items.value = []
    total.value = 0
  } finally {
    loading.value = false
  }
}

function resetCursor(): void {
  cursorStack.value = [null]
  pageIndex.value = 0
  nextCursor.value = null
}

function switchTab(tab: 'pending' | 'decided' | 'all'): void {
  filters.status = tab
  resetCursor()
  commitRouteAndReload()
}

function applyFilters(): void {
  resetCursor()
  commitRouteAndReload()
}

function resetFilters(): void {
  filters.tool = ''
  filters.requester = ''
  filters.task = ''
  filters.from = ''
  filters.to = ''
  resetCursor()
  commitRouteAndReload()
}

function goNext(): void {
  if (!nextCursor.value || loading.value) return
  cursorStack.value = [...cursorStack.value.slice(0, pageIndex.value + 1), nextCursor.value]
  pageIndex.value += 1
  commitRouteAndReload()
}

function goPrev(): void {
  if (pageIndex.value <= 0 || loading.value) return
  pageIndex.value -= 1
  commitRouteAndReload()
}

function changePageSize(event: Event): void {
  const value = Number((event.target as HTMLSelectElement).value)
  pageSize.value = value === 50 ? 50 : 20
  resetCursor()
  commitRouteAndReload()
}

function onRowKeydown(event: KeyboardEvent, item: ApprovalItem): void {
  if (event.key === 'Enter' || event.key === ' ') {
    event.preventDefault()
    openDetail(item)
  }
}

async function openDetail(item: ApprovalItem): Promise<void> {
  selected.value = item
  drawerOpen.value = true
  decisionDraft.value = null
  decisionText.value = ''
  decisionNotice.value = ''
  detailError.value = ''
  detailLoading.value = true
  await nextTick()
  drawerEl.value?.focus?.()
  const orgId = userStore.currentOrgId
  if (!orgId) {
    detailLoading.value = false
    return
  }
  try {
    const res = await getApproval(orgId, item.approval_id)
    const data = apiUnwrap<ApprovalItem>(res)
    if (data) selected.value = data
  } catch (err) {
    const status = (err as { response?: { status?: number } })?.response?.status
    if (status === 404) detailError.value = 'not_found'
    else if (status === 403) detailError.value = 'forbidden'
    else detailError.value = 'load_failed'
  } finally {
    detailLoading.value = false
  }
}

function retryDetail(): void {
  if (selected.value) void openDetail(selected.value)
}

function closeDrawer(): void {
  drawerOpen.value = false
  selected.value = null
  decisionDraft.value = null
  decisionBusy.value = false
}

function onDrawerKeydown(event: KeyboardEvent): void {
  if (event.key !== 'Tab' || !drawerEl.value) return
  const focusable = drawerEl.value.querySelectorAll<HTMLElement>(
    'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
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

function beginDecision(decision: 'approve' | 'deny'): void {
  decisionDraft.value = decision
  if (decision === 'deny') decisionText.value = decisionText.value.slice(0, 500)
  decisionNotice.value = ''
}

function cancelDecision(): void {
  decisionDraft.value = null
}

async function submitDecision(): Promise<void> {
  const item = selected.value
  if (!item || decisionDraft.value === null || decisionBusy.value) return
  decisionBusy.value = true
  decisionNotice.value = ''
  try {
    await decideApprovalFromInbox(item.task_id, {
      decision: decisionDraft.value,
      approval_id: item.args_hash,
      modified_instruction:
        decisionDraft.value === 'approve' && decisionText.value.trim()
          ? decisionText.value.trim()
          : undefined,
      note: decisionDraft.value === 'deny' && decisionText.value.trim() ? decisionText.value.trim() : undefined,
    })
    decisionDraft.value = null
    closeDrawer()
    await reload(true)
  } catch (err) {
    const failure = err as ApprovalDecisionError
    if (failure.status === 409) {
      decisionDraft.value = null
      const stale = selected.value
      await reload(true)
      if (stale) await openDetail(stale)
      decisionNotice.value = t('approvals.decision.stale')
    } else if (failure.status === 404) {
      decisionNotice.value = t('approvals.decision.notFound')
    } else if (failure.status === 403) {
      decisionNotice.value = t('approvals.decision.forbidden')
    } else {
      decisionNotice.value = failure.detail || extractApiError(err, t('approvals.decision.failed'))
    }
  } finally {
    decisionBusy.value = false
  }
}

function onDocumentKeydown(event: KeyboardEvent): void {
  if (drawerOpen.value && event.key === 'Escape') {
    event.preventDefault()
    closeDrawer()
  }
}

onMounted(() => {
  syncFromRoute()
  document.addEventListener('keydown', onDocumentKeydown)
  if (userStore.currentOrgId) void approvalsStore.refresh(userStore.currentOrgId)
  void reload()
})

onUnmounted(() => {
  document.removeEventListener('keydown', onDocumentKeydown)
})

watch(
  () => route.query,
  () => {
    syncFromRoute()
    void reload()
  },
)

defineExpose({ reload, switchTab, applyFilters, resetFilters, goNext, goPrev, openDetail, submitDecision, beginDecision })
</script>

<style scoped>
.approvals-page {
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
}

.page-subtitle {
  margin: 4px 0 0;
  color: var(--c-text-3, #64748b);
  font-size: 13px;
}

.tabs {
  display: flex;
  gap: 4px;
  margin-bottom: 14px;
  border-bottom: 1px solid var(--c-border, #e2e8f0);
}

.tab {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 8px 14px;
  border: 0;
  border-bottom: 2px solid transparent;
  background: transparent;
  color: var(--c-text-2, #475569);
  font-size: 14px;
  cursor: pointer;
}

.tab-active {
  border-bottom-color: #2563eb;
  color: #1d4ed8;
  font-weight: 600;
}

.tab-badge {
  min-width: 20px;
  padding: 0 6px;
  border-radius: 10px;
  background: #2563eb;
  color: #fff;
  font-size: 12px;
  line-height: 20px;
  text-align: center;
}

.filters {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 12px;
  padding: 14px 16px;
  margin-bottom: 12px;
  border: 1px solid var(--c-border, #e2e8f0);
  border-radius: 8px;
}

.filter-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  color: var(--c-text-3, #64748b);
}

.filter-field input,
.filter-field select,
.decision-field textarea {
  padding: 6px 8px;
  border: 1px solid var(--c-border, #cbd5e1);
  border-radius: 6px;
  font-size: 13px;
  color: inherit;
  background: #fff;
}

.filter-actions {
  display: flex;
  align-items: flex-end;
  gap: 8px;
}

.scope-hint {
  margin: 0 0 12px;
  color: var(--c-text-3, #64748b);
  font-size: 12px;
}

.btn {
  min-height: 32px;
  padding: 4px 12px;
  border: 1px solid var(--c-border, #cbd5e1);
  border-radius: 6px;
  background: #fff;
  color: var(--c-text-1, #0f172a);
  font-size: 13px;
  cursor: pointer;
}

.btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.btn-primary {
  border-color: #2563eb;
  background: #2563eb;
  color: #fff;
}

.btn-danger {
  border-color: #dc2626;
  background: #dc2626;
  color: #fff;
}

.btn-small {
  min-height: 28px;
  padding: 2px 10px;
  font-size: 12px;
}

.state {
  padding: 32px 16px;
  border: 1px dashed var(--c-border, #cbd5e1);
  border-radius: 8px;
  text-align: center;
}

.state-title {
  margin: 0 0 6px;
  font-weight: 600;
}

.state-hint {
  margin: 0 0 10px;
  color: var(--c-text-3, #64748b);
  font-size: 13px;
}

.state-error {
  border-style: solid;
  border-color: #fecaca;
  background: #fef2f2;
}

.state-loading {
  color: var(--c-text-3, #64748b);
}

.table-scroll {
  overflow-x: auto;
  border: 1px solid var(--c-border, #e2e8f0);
  border-radius: 8px;
}

.approvals-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}

.approvals-table th,
.approvals-table td {
  padding: 10px 12px;
  border-bottom: 1px solid var(--c-border, #f1f5f9);
  text-align: left;
  vertical-align: top;
}

.approvals-table tbody tr:last-child td {
  border-bottom: 0;
}

.approval-row {
  cursor: pointer;
}

.approval-row:hover {
  background: #f8fafc;
}

.tool-cell {
  display: flex;
  align-items: center;
  gap: 6px;
}

.task-id {
  font-size: 12px;
  color: var(--c-text-3, #64748b);
}

.risk-badge,
.status-badge {
  display: inline-block;
  padding: 1px 8px;
  border-radius: 999px;
  font-size: 12px;
  line-height: 20px;
  white-space: nowrap;
}

.risk-high {
  background: #fee2e2;
  color: #991b1b;
}

.risk-medium {
  background: #fef3c7;
  color: #92400e;
}

.risk-low {
  background: #dcfce7;
  color: #166534;
}

.status-pending {
  background: #dbeafe;
  color: #1e40af;
}

.status-approved {
  background: #dcfce7;
  color: #166534;
}

.status-rejected {
  background: #fee2e2;
  color: #991b1b;
}

.status-expired {
  background: #f1f5f9;
  color: #475569;
}

.status-cancelled {
  background: #f1f5f9;
  color: #475569;
}

.approval-cards {
  display: none;
}

.pager {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 14px;
  font-size: 13px;
}

.pager-info {
  color: var(--c-text-3, #64748b);
}

.page-size {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-left: auto;
  color: var(--c-text-3, #64748b);
}

.drawer-backdrop {
  position: fixed;
  inset: 0;
  z-index: 50;
  display: flex;
  justify-content: flex-end;
  background: rgba(15, 23, 42, 0.35);
}

.drawer {
  width: min(560px, 92vw);
  height: 100%;
  overflow-y: auto;
  padding: 20px;
  background: #fff;
  box-shadow: -8px 0 24px rgba(15, 23, 42, 0.18);
}

.drawer-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 16px;
}

.drawer-title {
  margin: 0 0 4px;
  font-size: 18px;
}

.drawer-body {
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.summary-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: 12px;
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

.section-title {
  margin: 0 0 8px;
  font-size: 14px;
  font-weight: 600;
}

.args-list {
  margin: 0;
  padding-left: 18px;
  font-size: 12px;
}

.args-list li {
  margin-bottom: 4px;
  word-break: break-all;
}

.args-hint,
.decision-hint,
.readonly-hint,
.more-pending {
  margin: 0;
  color: var(--c-text-3, #64748b);
  font-size: 12px;
}

.run-section {
  display: flex;
  align-items: center;
  gap: 12px;
}

.run-link {
  color: #2563eb;
  font-size: 13px;
  text-decoration: none;
}

.run-link:hover {
  text-decoration: underline;
}

.decision-section {
  padding-top: 14px;
  border-top: 1px solid var(--c-border, #e2e8f0);
}

.decision-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin-bottom: 10px;
  font-size: 12px;
  color: var(--c-text-3, #64748b);
}

.decision-field textarea {
  resize: vertical;
  font-family: inherit;
  color: var(--c-text-1, #0f172a);
}

.decision-actions {
  display: flex;
  gap: 8px;
  margin-top: 8px;
}

.confirm-box {
  padding: 12px;
  border: 1px solid #fde68a;
  border-radius: 8px;
  background: #fffbeb;
}

.confirm-text {
  margin: 0;
  font-size: 13px;
}

.decision-notice {
  margin: 0;
  padding: 10px 12px;
  border: 1px solid #fecaca;
  border-radius: 8px;
  background: #fef2f2;
  color: #991b1b;
  font-size: 13px;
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

@media (max-width: 767px) {
  .approvals-page {
    padding: 16px 12px 32px;
  }

  .table-scroll {
    display: none;
  }

  .approval-cards {
    display: flex;
    flex-direction: column;
    gap: 10px;
  }

  .approval-card {
    padding: 12px;
    border: 1px solid var(--c-border, #e2e8f0);
    border-radius: 8px;
    cursor: pointer;
  }

  .card-head {
    display: flex;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 6px;
  }

  .card-tool {
    margin: 0 0 4px;
    font-size: 14px;
    font-weight: 600;
  }

  .card-meta {
    margin: 0;
    color: var(--c-text-3, #64748b);
    font-size: 12px;
    word-break: break-all;
  }

  .drawer {
    width: 100%;
  }

  .pager {
    flex-wrap: wrap;
  }

  .page-size {
    margin-left: 0;
  }
}
</style>
