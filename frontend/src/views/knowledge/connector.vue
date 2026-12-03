<template>
  <div class="knowledge-sources-page h-full min-h-0 overflow-y-auto bg-slate-50 p-4 lg:p-6 dark:bg-slate-950">
    <div class="mx-auto max-w-7xl space-y-4">
      <header class="flex flex-col gap-3 md:flex-row md:items-end md:justify-between">
        <div>
          <h1 class="text-2xl font-semibold text-slate-900 dark:text-slate-100">
            {{ t('knowledgeSources.title') }}
          </h1>
          <p class="mt-1 text-sm text-slate-600 dark:text-slate-400">
            {{ t('knowledgeSources.subtitle') }}
          </p>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <n-button secondary :aria-label="t('knowledgeSources.refresh')" @click="loadAll">
            <template #icon><span aria-hidden="true">↻</span></template>
            {{ t('knowledgeSources.refresh') }}
          </n-button>
          <n-button type="primary" @click="openCreate">
            <template #icon><span aria-hidden="true">+</span></template>
            {{ t('knowledgeSources.create') }}
          </n-button>
        </div>
      </header>

      <!-- 批次三十九：连接器健康概览（仅组织/平台管理员可见；本页无 admin 路由门禁，
           组织管理员可实际到达并查看；普通成员不渲染卡片、不发概览请求） -->
      <ConnectorHealthCard
        v-if="showConnectorHealth"
        :org-id="userStore.currentOrgId"
      />

      <div
        v-if="error"
        class="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300"
        role="alert"
      >
        <p class="font-medium">{{ t('knowledgeSources.loadFailed') }}</p>
        <p class="mt-1">{{ error }}</p>
        <n-button size="small" secondary class="mt-3" @click="loadAll">
          {{ t('knowledgeSources.retry') }}
        </n-button>
      </div>

      <section
        v-else
        class="rounded-lg border border-slate-200 bg-white dark:border-slate-700 dark:bg-slate-900"
      >
        <div v-if="sources.length === 0" class="p-10 text-center">
          <p class="text-sm font-medium text-slate-700 dark:text-slate-200">
            {{ t('knowledgeSources.emptyTitle') }}
          </p>
          <p class="mt-1 text-xs text-slate-500 dark:text-slate-400">
            {{ t('knowledgeSources.emptyDesc') }}
          </p>
        </div>
        <n-data-table
          v-else
          :columns="columns"
          :data="sources"
          :loading="loading"
          :row-key="(row: KnowledgeSource) => row.id"
          :bordered="false"
          size="small"
          data-test="knowledge-source-list"
        />
      </section>
    </div>

    <n-modal
      v-model:show="showForm"
      preset="card"
      class="w-full max-w-2xl"
      :title="editingId ? t('knowledgeSources.editTitle') : t('knowledgeSources.createTitle')"
      :bordered="false"
    >
      <n-form label-placement="top" @submit.prevent="save">
        <n-form-item :label="t('knowledgeSources.name')" required>
          <n-input
            v-model:value="form.name"
            :placeholder="t('knowledgeSources.namePlaceholder')"
            maxlength="200"
          />
        </n-form-item>
        <n-form-item :label="t('knowledgeSources.knowledgeBase')" required>
          <n-select
            v-model:value="form.knowledgeBaseId"
            :options="knowledgeBaseOptions"
            :placeholder="t('knowledgeSources.knowledgeBasePlaceholder')"
            filterable
          />
        </n-form-item>
        <n-form-item :label="t('knowledgeSources.type')" required>
          <n-select
            v-model:value="form.sourceType"
            :options="sourceTypeOptions"
            :disabled="!!editingId"
            data-test="connector-source-type"
          />
          <template #feedback>
            {{ editingId ? t('knowledgeSources.typeImmutableHint') : t('knowledgeSources.typeHint') }}
          </template>
        </n-form-item>
        <n-form-item v-if="form.sourceType === 'url'" :label="t('knowledgeSources.urls')" required>
          <n-input
            v-model:value="form.urlsText"
            type="textarea"
            :autosize="{ minRows: 4, maxRows: 10 }"
            :placeholder="t('knowledgeSources.urlsPlaceholder')"
          />
          <template #feedback>{{ t('knowledgeSources.urlsHint', { max: CONNECTOR_MAX_URL_LENGTH }) }}</template>
        </n-form-item>
        <n-form-item v-else-if="form.sourceType === 'sitemap'" :label="t('knowledgeSources.sitemapUrl')" required>
          <n-input
            v-model:value="form.sitemapUrl"
            :placeholder="t('knowledgeSources.sitemapUrlPlaceholder')"
            data-test="connector-sitemap-url"
          />
          <template #feedback>
            {{
              t('knowledgeSources.sitemapHint', {
                pages: CONNECTOR_SITEMAP_MAX_PAGES,
                files: CONNECTOR_SITEMAP_MAX_FILES,
                mb: CONNECTOR_SITEMAP_MAX_DECOMPRESSED_MB
              })
            }}
          </template>
        </n-form-item>
        <template v-else-if="form.sourceType === 'notion'">
          <n-form-item :label="t('knowledgeSources.notionPageIds')" required>
            <n-input
              v-model:value="form.notionPageIdsText"
              type="textarea"
              :autosize="{ minRows: 3, maxRows: 8 }"
              :placeholder="t('knowledgeSources.notionPageIdsPlaceholder')"
              data-test="connector-notion-page-ids"
            />
            <template #feedback>
              {{
                t('knowledgeSources.notionPageIdsHint', {
                  max: CONNECTOR_NOTION_MAX_PAGE_IDS
                })
              }}
            </template>
          </n-form-item>
          <n-form-item
            :label="t('knowledgeSources.notionToken')"
            :required="!editingId || !editingHasNotionToken"
          >
            <n-input
              v-model:value="form.notionToken"
              type="password"
              show-password-on="click"
              :placeholder="t('knowledgeSources.notionTokenPlaceholder')"
              data-test="connector-notion-token"
            />
          </n-form-item>
          <p class="-mt-2 mb-3 text-xs text-slate-500 dark:text-slate-400">
            {{
              editingId && editingHasNotionToken
                ? t('knowledgeSources.notionTokenKeepHint')
                : t('knowledgeSources.notionTokenHint')
            }}
          </p>
          <n-form-item
            v-if="editingId && editingHasNotionToken"
            :label="t('knowledgeSources.notionTokenClear')"
          >
            <n-switch
              v-model:value="form.clearNotionToken"
              :disabled="!!form.notionToken.trim()"
              data-test="connector-notion-clear-token"
            />
            <template #feedback>{{ t('knowledgeSources.notionTokenClearHint') }}</template>
          </n-form-item>
        </template>
        <template v-else-if="form.sourceType === 'github'">
          <n-form-item :label="t('knowledgeSources.githubRepo')" required>
            <n-input
              v-model:value="form.githubRepo"
              :placeholder="t('knowledgeSources.githubRepoPlaceholder')"
              :maxlength="CONNECTOR_GITHUB_REPO_MAX_LENGTH"
              data-test="connector-github-repo"
            />
            <template #feedback>{{ t('knowledgeSources.githubRepoHint') }}</template>
          </n-form-item>
          <div class="grid gap-4 md:grid-cols-2">
            <n-form-item :label="t('knowledgeSources.githubBranch')">
              <n-input
                v-model:value="form.githubBranch"
                :placeholder="t('knowledgeSources.githubBranchPlaceholder')"
                :maxlength="CONNECTOR_GITHUB_BRANCH_MAX_LENGTH"
                data-test="connector-github-branch"
              />
            </n-form-item>
            <n-form-item :label="t('knowledgeSources.githubToken')">
              <n-input
                v-model:value="form.githubToken"
                type="password"
                show-password-on="click"
                :placeholder="t('knowledgeSources.githubTokenPlaceholder')"
                data-test="connector-github-token"
              />
            </n-form-item>
          </div>
          <p class="-mt-2 mb-3 text-xs text-slate-500 dark:text-slate-400">
            {{
              editingId && editingHasToken
                ? t('knowledgeSources.githubTokenKeepHint')
                : t('knowledgeSources.githubTokenHint')
            }}
          </p>
          <n-form-item
            v-if="editingId && editingHasToken"
            :label="t('knowledgeSources.githubTokenClear')"
          >
            <n-switch
              v-model:value="form.clearGithubToken"
              :disabled="!!form.githubToken.trim()"
              data-test="connector-github-clear-token"
            />
            <template #feedback>{{ t('knowledgeSources.githubTokenClearHint') }}</template>
          </n-form-item>
          <n-form-item :label="t('knowledgeSources.githubPaths')">
            <n-input
              v-model:value="form.githubPathsText"
              type="textarea"
              :autosize="{ minRows: 2, maxRows: 8 }"
              :placeholder="t('knowledgeSources.githubPathsPlaceholder')"
              data-test="connector-github-paths"
            />
            <template #feedback>
              {{
                t('knowledgeSources.githubPathsHint', {
                  max: CONNECTOR_GITHUB_MAX_PATHS,
                  length: CONNECTOR_GITHUB_PATH_MAX_LENGTH
                })
              }}
            </template>
          </n-form-item>
        </template>
        <template v-else-if="form.sourceType === 's3'">
          <n-form-item :label="t('knowledgeSources.s3Endpoint')" required>
            <n-input
              v-model:value="form.s3Endpoint"
              :placeholder="t('knowledgeSources.s3EndpointPlaceholder')"
              :maxlength="CONNECTOR_S3_ENDPOINT_MAX_LENGTH"
              data-test="connector-s3-endpoint"
            />
            <template #feedback>{{ t('knowledgeSources.s3EndpointHint') }}</template>
          </n-form-item>
          <div class="grid gap-4 md:grid-cols-2">
            <n-form-item :label="t('knowledgeSources.s3Bucket')" required>
              <n-input
                v-model:value="form.s3Bucket"
                :placeholder="t('knowledgeSources.s3BucketPlaceholder')"
                :maxlength="CONNECTOR_S3_BUCKET_MAX_LENGTH"
                data-test="connector-s3-bucket"
              />
              <template #feedback>{{ t('knowledgeSources.s3BucketHint') }}</template>
            </n-form-item>
            <n-form-item :label="t('knowledgeSources.s3Region')">
              <n-input
                v-model:value="form.s3Region"
                :placeholder="t('knowledgeSources.s3RegionPlaceholder')"
                :maxlength="CONNECTOR_S3_REGION_MAX_LENGTH"
                data-test="connector-s3-region"
              />
            </n-form-item>
          </div>
          <n-form-item :label="t('knowledgeSources.s3Prefix')">
            <n-input
              v-model:value="form.s3Prefix"
              :placeholder="t('knowledgeSources.s3PrefixPlaceholder')"
              :maxlength="CONNECTOR_S3_PREFIX_MAX_LENGTH"
              data-test="connector-s3-prefix"
            />
            <template #feedback>{{
              t('knowledgeSources.s3PrefixHint', {
                binaryMaxMb: CONNECTOR_S3_MAX_BINARY_MB
              })
            }}</template>
          </n-form-item>
          <div class="grid gap-4 md:grid-cols-2">
            <n-form-item
              :label="t('knowledgeSources.s3AccessKey')"
              :required="!editingId || !editingHasS3Credentials"
            >
              <n-input
                v-model:value="form.s3AccessKey"
                :placeholder="t('knowledgeSources.s3AccessKeyPlaceholder')"
                data-test="connector-s3-access-key"
              />
            </n-form-item>
            <n-form-item
              :label="t('knowledgeSources.s3SecretKey')"
              :required="!editingId || !editingHasS3Credentials"
            >
              <n-input
                v-model:value="form.s3SecretKey"
                type="password"
                show-password-on="click"
                :placeholder="t('knowledgeSources.s3SecretKeyPlaceholder')"
                data-test="connector-s3-secret-key"
              />
            </n-form-item>
          </div>
          <p class="-mt-2 mb-3 text-xs text-slate-500 dark:text-slate-400">
            {{
              editingId && editingHasS3Credentials
                ? t('knowledgeSources.s3CredentialsKeepHint')
                : t('knowledgeSources.s3CredentialsHint')
            }}
          </p>
          <n-form-item
            v-if="editingId && editingHasS3Credentials"
            :label="t('knowledgeSources.s3CredentialsClear')"
          >
            <n-switch
              v-model:value="form.clearS3Credentials"
              :disabled="!!form.s3AccessKey.trim() || !!form.s3SecretKey.trim()"
              data-test="connector-s3-clear-credentials"
            />
            <template #feedback>{{ t('knowledgeSources.s3CredentialsClearHint') }}</template>
          </n-form-item>
        </template>
        <div class="grid gap-4 md:grid-cols-2">
          <n-form-item :label="t('knowledgeSources.intervalMinutes')">
            <n-input-number
              v-model:value="form.intervalMinutes"
              :min="CONNECTOR_MIN_INTERVAL_MINUTES"
              :max="CONNECTOR_MAX_INTERVAL_MINUTES"
              class="w-full"
            />
            <template #feedback>
              {{
                t('knowledgeSources.intervalHint', {
                  min: CONNECTOR_MIN_INTERVAL_MINUTES,
                  max: CONNECTOR_MAX_INTERVAL_MINUTES
                })
              }}
            </template>
          </n-form-item>
          <n-form-item :label="t('knowledgeSources.enabled')">
            <n-switch v-model:value="form.enabled" />
          </n-form-item>
        </div>
        <n-form-item :label="t('knowledgeSources.alertOnFailure')">
          <n-switch
            v-model:value="form.alertOnFailure"
            data-test="connector-alert-on-failure"
          />
          <template #feedback>{{ t('knowledgeSources.alertOnFailureHint') }}</template>
        </n-form-item>
      </n-form>
      <template #footer>
        <div class="flex justify-end gap-2">
          <n-button secondary @click="showForm = false">
            {{ t('knowledgeSources.cancel') }}
          </n-button>
          <n-button type="primary" :loading="saving" @click="save">
            {{ t('knowledgeSources.save') }}
          </n-button>
        </div>
      </template>
    </n-modal>
    <n-drawer
      v-model:show="historyVisible"
      :width="760"
      placement="right"
      @update:show="onHistoryShowChange"
    >
      <n-drawer-content :title="historyTitle" closable>
        <div
          v-if="historyError"
          class="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300"
          role="alert"
        >
          <p class="font-medium">{{ t('knowledgeSources.historyLoadFailed') }}</p>
          <p class="mt-1">{{ historyError }}</p>
          <n-button size="small" secondary class="mt-3" @click="loadHistory">
            {{ t('knowledgeSources.historyRetry') }}
          </n-button>
        </div>
        <template v-else>
          <div v-if="!historyLoading && historyRuns.length === 0" class="py-10 text-center">
            <p class="text-sm font-medium text-slate-700 dark:text-slate-200">
              {{ t('knowledgeSources.historyEmpty') }}
            </p>
            <p class="mt-1 text-xs text-slate-500 dark:text-slate-400">
              {{ t('knowledgeSources.historyEmptyDesc') }}
            </p>
          </div>
          <n-data-table
            v-else
            :columns="historyColumns"
            :data="historyRuns"
            :loading="historyLoading"
            :row-key="(row: KnowledgeSourceRun) => row.id"
            :bordered="false"
            size="small"
            data-test="knowledge-source-run-history"
          />
          <div
            v-if="historyTotal > historyPageSize"
            class="mt-3 flex items-center justify-between"
          >
            <span class="text-xs text-slate-500 dark:text-slate-400">
              {{ t('knowledgeSources.historyTotal', { total: historyTotal }) }}
            </span>
            <n-pagination
              v-model:page="historyPage"
              :page-count="historyPageCount"
              :page-size="historyPageSize"
              data-test="run-history-pagination"
              @update:page="onHistoryPageChange"
            />
          </div>
        </template>
      </n-drawer-content>
    </n-drawer>
  </div>
</template>

<script setup lang="ts">
import { computed, h, onMounted, reactive, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  NButton,
  NDataTable,
  NDrawer,
  NDrawerContent,
  NForm,
  NFormItem,
  NInput,
  NInputNumber,
  NModal,
  NPagination,
  NPopconfirm,
  NSelect,
  NSwitch,
  NTag,
  useMessage,
  type DataTableColumns
} from 'naive-ui'
import {
  createKnowledgeSource,
  deleteKnowledgeSource,
  listKnowledgeSourceRuns,
  listKnowledgeSources,
  retryKnowledgeSourceFailedItems,
  runKnowledgeSourceNow,
  updateKnowledgeSource,
  type KnowledgeSource,
  type KnowledgeSourceItem,
  type KnowledgeSourceRun,
  type KnowledgeSourceRunStatus,
  type KnowledgeSourceStatus,
  type KnowledgeSourceType
} from '@/api/knowledgeSources'
import { listKnowledgeBases, type KnowledgeBaseEntity } from '@/api/knowledgeBases'
import { useUserStore } from '@/stores/user'
import ConnectorHealthCard from '@/views/monitoring/ConnectorHealthCard.vue'
import {
  CONNECTOR_GITHUB_BRANCH_MAX_LENGTH,
  CONNECTOR_GITHUB_MAX_PATHS,
  CONNECTOR_GITHUB_PATH_MAX_LENGTH,
  CONNECTOR_GITHUB_REPO_MAX_LENGTH,
  CONNECTOR_MAX_INTERVAL_MINUTES,
  CONNECTOR_MAX_URL_LENGTH,
  CONNECTOR_MIN_INTERVAL_MINUTES,
  CONNECTOR_NOTION_MAX_PAGE_IDS,
  CONNECTOR_S3_BUCKET_MAX_LENGTH,
  CONNECTOR_S3_CREDENTIAL_MAX_LENGTH,
  CONNECTOR_S3_ENDPOINT_MAX_LENGTH,
  CONNECTOR_S3_MAX_BINARY_MB,
  CONNECTOR_S3_PREFIX_MAX_LENGTH,
  CONNECTOR_S3_REGION_MAX_LENGTH,
  CONNECTOR_SITEMAP_MAX_DECOMPRESSED_MB,
  CONNECTOR_SITEMAP_MAX_FILES,
  CONNECTOR_SITEMAP_MAX_PAGES,
  formatConnectorTime,
  parseUrlLines,
  validateConnectorForm,
  type ConnectorFormError
} from '@/utils/connectorForm'

const { t } = useI18n()
const message = useMessage()
const userStore = useUserStore()
// 与监控页/组织页既有 admin 判定同源（is_superuser ∪ is_org_admin）：健康卡只对
// 管理员渲染；本页本身无需 admin 路由权限，组织管理员可正常进入。
const showConnectorHealth = computed(() => userStore.isAdmin)

const sources = ref<KnowledgeSource[]>([])
const knowledgeBases = ref<KnowledgeBaseEntity[]>([])
const loading = ref(false)
const saving = ref(false)
const error = ref<string | null>(null)
const showForm = ref(false)
const editingId = ref<string | null>(null)
const editingHasToken = ref(false)
const editingHasNotionToken = ref(false)
const editingHasS3Credentials = ref(false)
// 批次三十八：正在调用「重试失败项」的数据源 id（防重复点击；按钮同步禁用）。
const retryingIds = ref<Set<string>>(new Set())

const form = reactive({
  name: '',
  knowledgeBaseId: null as string | null,
  sourceType: 'url' as KnowledgeSourceType,
  urlsText: '',
  sitemapUrl: '',
  githubRepo: '',
  githubBranch: 'main',
  githubPathsText: '',
  githubToken: '',
  clearGithubToken: false,
  notionPageIdsText: '',
  notionToken: '',
  clearNotionToken: false,
  s3Endpoint: '',
  s3Bucket: '',
  s3Prefix: '',
  s3Region: '',
  s3AccessKey: '',
  s3SecretKey: '',
  clearS3Credentials: false,
  intervalMinutes: 60,
  enabled: true,
  alertOnFailure: true
})

const knowledgeBaseOptions = computed(() =>
  knowledgeBases.value.map((kb) => ({ label: kb.name, value: kb.id }))
)

// 新令牌与「清除已保存令牌」互斥：输入新令牌即取消清除，开启清除即清空输入，
// 避免前端可提交「notion_token + clear_notion_token」这种服务端必然 422 的组合。
watch(
  () => form.clearGithubToken,
  (value) => {
    if (value) form.githubToken = ''
  }
)
watch(
  () => form.githubToken,
  (value) => {
    if (value.trim()) form.clearGithubToken = false
  }
)
watch(
  () => form.clearNotionToken,
  (value) => {
    if (value) form.notionToken = ''
  }
)
watch(
  () => form.notionToken,
  (value) => {
    if (value.trim()) form.clearNotionToken = false
  }
)
watch(
  () => form.clearS3Credentials,
  (value) => {
    if (value) {
      form.s3AccessKey = ''
      form.s3SecretKey = ''
    }
  }
)
watch(
  () => form.s3AccessKey,
  (value) => {
    if (value.trim()) form.clearS3Credentials = false
  }
)
watch(
  () => form.s3SecretKey,
  (value) => {
    if (value.trim()) form.clearS3Credentials = false
  }
)

const sourceTypeOptions = computed(() => [
  { label: t('knowledgeSources.typeValues.url'), value: 'url' },
  { label: t('knowledgeSources.typeValues.sitemap'), value: 'sitemap' },
  { label: t('knowledgeSources.typeValues.github'), value: 'github' },
  { label: t('knowledgeSources.typeValues.notion'), value: 'notion' },
  { label: t('knowledgeSources.typeValues.s3'), value: 's3' }
])

const statusType = (status: KnowledgeSourceStatus | null) => {
  if (status === 'success') return 'success'
  if (status === 'partial') return 'warning'
  if (status === 'failed') return 'error'
  if (status === 'running') return 'info'
  return 'default'
}

const statusLabel = (status: KnowledgeSourceStatus | null) =>
  status ? t(`knowledgeSources.statusValues.${status}`) : t('knowledgeSources.statusNever')

const itemStatusType = (status: KnowledgeSourceItem['status']) => {
  if (status === 'active') return 'success'
  if (status === 'not_found') return 'warning'
  return 'error'
}

const formatTime = (value: string | null) => formatConnectorTime(value)

// ── 同步历史（批次二十四）──────────────────────────────────────────
const historyVisible = ref(false)
const historySource = ref<KnowledgeSource | null>(null)
const historyRuns = ref<KnowledgeSourceRun[]>([])
const historyTotal = ref(0)
const historyPage = ref(1)
const historyPageSize = 20
const historyLoading = ref(false)
const historyError = ref<string | null>(null)

const historyTitle = computed(() =>
  historySource.value
    ? t('knowledgeSources.historyTitle', { name: historySource.value.name })
    : t('knowledgeSources.history')
)

const historyPageCount = computed(() =>
  Math.max(1, Math.ceil(historyTotal.value / historyPageSize))
)

const historyStatusType = (
  status: KnowledgeSourceRunStatus
): 'success' | 'warning' | 'error' | 'info' | 'default' => {
  if (status === 'success') return 'success'
  if (status === 'partial') return 'warning'
  if (status === 'failed') return 'error'
  if (status === 'running') return 'info'
  return 'default'
}

const historyStatusLabel = (status: KnowledgeSourceRunStatus) =>
  t(`knowledgeSources.runStatusValues.${status}`)

const historyTriggerLabel = (trigger: KnowledgeSourceRun['trigger']) =>
  t(`knowledgeSources.triggerValues.${trigger}`)

// 单调递增请求序号：翻页、切换数据源、关闭抽屉都会推进；只有最新请求能写状态。
let historyRequestSeq = 0

const resetHistory = () => {
  historyRequestSeq += 1
  historySource.value = null
  historyRuns.value = []
  historyTotal.value = 0
  historyPage.value = 1
  historyError.value = null
  historyLoading.value = false
}

const loadHistory = async () => {
  const source = historySource.value
  if (!source) return
  const seq = ++historyRequestSeq
  const requestedPage = historyPage.value
  historyLoading.value = true
  historyError.value = null
  try {
    const list = await listKnowledgeSourceRuns(source.id, {
      page: requestedPage,
      pageSize: historyPageSize
    })
    // 仅最新请求可落状态：快速翻页 2→3 时，page 2 的迟到响应不得覆盖 page 3；
    // 关闭/切换数据源后，旧响应同样作废。
    if (seq !== historyRequestSeq) return
    historyRuns.value = list.data
    historyTotal.value = list.total
  } catch (e) {
    if (seq !== historyRequestSeq) return
    historyError.value = e instanceof Error ? e.message : String(e)
  } finally {
    if (seq === historyRequestSeq) historyLoading.value = false
  }
}

const openHistory = async (source: KnowledgeSource) => {
  resetHistory()
  historySource.value = source
  historyVisible.value = true
  await loadHistory()
}

const onHistoryPageChange = (page: number) => {
  historyPage.value = page
  void loadHistory()
}

const onHistoryShowChange = (show: boolean) => {
  if (!show) resetHistory()
}

const historyColumns = computed<DataTableColumns<KnowledgeSourceRun>>(() => [
  {
    title: t('knowledgeSources.historyStartedAt'),
    key: 'started_at',
    width: 190,
    render: (run) =>
      h('div', { class: 'space-y-0.5 text-xs tabular-nums' }, [
        h('div', formatTime(run.started_at)),
        run.finished_at
          ? h(
              'div',
              { class: 'text-slate-500 dark:text-slate-400' },
              `${t('knowledgeSources.historyFinishedAt')}: ${formatTime(run.finished_at)}`
            )
          : null
      ])
  },
  {
    title: t('knowledgeSources.historyTrigger'),
    key: 'trigger',
    width: 100,
    render: (run) => h('span', { class: 'text-xs' }, historyTriggerLabel(run.trigger))
  },
  {
    title: t('knowledgeSources.historyStatus'),
    key: 'status',
    width: 120,
    render: (run) =>
      h(
        NTag,
        { size: 'small', type: historyStatusType(run.status) },
        { default: () => historyStatusLabel(run.status) }
      )
  },
  {
    title: t('knowledgeSources.historyCounts'),
    key: 'counts',
    width: 180,
    render: (run) =>
      h(
        'span',
        { class: 'text-xs tabular-nums' },
        `${run.ok} / ${run.unchanged} / ${run.failed} / ${run.pruned}`
      )
  },
  {
    title: t('knowledgeSources.historyErrorCode'),
    key: 'error_code',
    minWidth: 140,
    render: (run) =>
      run.error_code
        ? h(
            'span',
            {
              // 只有 failed/partial 的错误码用红色；skipped（如 disabled）是中性原因。
              class:
                run.status === 'failed' || run.status === 'partial'
                  ? 'break-all font-mono text-xs text-red-600 dark:text-red-400'
                  : 'break-all font-mono text-xs text-slate-600 dark:text-slate-300',
              title: run.error_summary ?? run.error_code
            },
            run.error_code
          )
        : h('span', { class: 'text-xs text-slate-400' }, '—')
  }
])

const loadAll = async () => {
  loading.value = true
  error.value = null
  try {
    const [list, kbList] = await Promise.all([
      listKnowledgeSources({ pageSize: 100 }),
      listKnowledgeBases({ pageSize: 100, silent: true })
    ])
    sources.value = list.data
    knowledgeBases.value = kbList.data
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    loading.value = false
  }
}

const openCreate = () => {
  editingId.value = null
  editingHasToken.value = false
  editingHasNotionToken.value = false
  editingHasS3Credentials.value = false
  form.name = ''
  form.knowledgeBaseId = knowledgeBases.value[0]?.id ?? null
  form.sourceType = 'url'
  form.urlsText = ''
  form.sitemapUrl = ''
  form.githubRepo = ''
  form.githubBranch = 'main'
  form.githubPathsText = ''
  form.githubToken = ''
  form.clearGithubToken = false
  form.notionPageIdsText = ''
  form.notionToken = ''
  form.clearNotionToken = false
  form.s3Endpoint = ''
  form.s3Bucket = ''
  form.s3Prefix = ''
  form.s3Region = ''
  form.s3AccessKey = ''
  form.s3SecretKey = ''
  form.clearS3Credentials = false
  form.intervalMinutes = 60
  form.enabled = true
  form.alertOnFailure = true
  showForm.value = true
}

const openEdit = (source: KnowledgeSource) => {
  editingId.value = source.id
  editingHasToken.value = source.has_github_token === true
  editingHasNotionToken.value = source.has_notion_token === true
  editingHasS3Credentials.value = source.has_s3_credentials === true
  form.name = source.name
  form.knowledgeBaseId = source.knowledge_base_id
  form.sourceType = source.source_type
  form.urlsText = source.urls.join('\n')
  form.sitemapUrl = source.sitemap_url ?? ''
  form.githubRepo = source.github_repo ?? ''
  form.githubBranch = source.github_branch || 'main'
  form.githubPathsText = (source.github_paths || []).join('\n')
  // 令牌只写：编辑不回填，留空表示保留现有令牌；清除需显式开关。
  form.githubToken = ''
  form.clearGithubToken = false
  form.notionPageIdsText = (source.notion_page_ids || []).join('\n')
  form.notionToken = ''
  form.clearNotionToken = false
  form.s3Endpoint = source.s3_endpoint ?? ''
  form.s3Bucket = source.s3_bucket ?? ''
  form.s3Prefix = source.s3_prefix ?? ''
  form.s3Region = source.s3_region ?? ''
  // 凭据只写：编辑不回填，留空表示保留现有凭据；清除需显式开关。
  form.s3AccessKey = ''
  form.s3SecretKey = ''
  form.clearS3Credentials = false
  form.intervalMinutes = source.interval_minutes
  form.enabled = source.enabled
  form.alertOnFailure = source.alert_on_failure !== false
  showForm.value = true
}

const parsedUrls = () => parseUrlLines(form.urlsText)
const parsedGithubPaths = () => parseUrlLines(form.githubPathsText)
const parsedNotionPageIds = () => parseUrlLines(form.notionPageIdsText)

const formErrorKey = (error: ConnectorFormError): string => {
  if (error === 'urlTooLong') return 'knowledgeSources.urlTooLong'
  if (error === 'sitemapInvalid') return 'knowledgeSources.sitemapInvalid'
  if (error === 'githubRepoInvalid') return 'knowledgeSources.githubRepoInvalid'
  if (error === 'githubBranchInvalid') return 'knowledgeSources.githubBranchInvalid'
  if (error === 'githubPathsInvalid') return 'knowledgeSources.githubPathsInvalid'
  if (error === 'githubTokenTooLong') return 'knowledgeSources.githubTokenTooLong'
  if (error === 'notionPageIdsInvalid') return 'knowledgeSources.notionPageIdsInvalid'
  if (error === 'notionTokenRequired') return 'knowledgeSources.notionTokenRequired'
  if (error === 'notionTokenTooLong') return 'knowledgeSources.notionTokenTooLong'
  if (error === 's3EndpointInvalid') return 'knowledgeSources.s3EndpointInvalid'
  if (error === 's3BucketInvalid') return 'knowledgeSources.s3BucketInvalid'
  if (error === 's3PrefixInvalid') return 'knowledgeSources.s3PrefixInvalid'
  if (error === 's3RegionInvalid') return 'knowledgeSources.s3RegionInvalid'
  if (error === 's3CredentialsRequired') return 'knowledgeSources.s3CredentialsRequired'
  if (error === 's3CredentialTooLong') return 'knowledgeSources.s3CredentialTooLong'
  return 'knowledgeSources.requiredHint'
}

const save = async () => {
  const urls = parsedUrls()
  const validationError = validateConnectorForm({
    name: form.name,
    knowledgeBaseId: form.knowledgeBaseId,
    sourceType: form.sourceType,
    urls,
    sitemapUrl: form.sitemapUrl,
    githubRepo: form.githubRepo,
    githubBranch: form.githubBranch,
    githubPaths: parsedGithubPaths(),
    githubToken: form.githubToken,
    notionPageIds: parsedNotionPageIds(),
    notionToken: form.notionToken,
    notionTokenRequired: !editingId.value || !editingHasNotionToken.value,
    s3Endpoint: form.s3Endpoint,
    s3Bucket: form.s3Bucket,
    s3Prefix: form.s3Prefix,
    s3Region: form.s3Region,
    s3AccessKey: form.s3AccessKey,
    s3SecretKey: form.s3SecretKey,
    s3CredentialsRequired: !editingId.value || !editingHasS3Credentials.value
  })
  if (validationError) {
    const key = formErrorKey(validationError)
    message.warning(
      validationError === 'urlTooLong'
        ? t(key, { max: CONNECTOR_MAX_URL_LENGTH })
        : validationError === 'githubTokenTooLong' ||
            validationError === 'notionTokenTooLong' ||
            validationError === 's3CredentialTooLong'
          ? t(key, {
              max:
                validationError === 's3CredentialTooLong'
                  ? CONNECTOR_S3_CREDENTIAL_MAX_LENGTH
                  : 500
            })
          : t(key)
    )
    return
  }
  saving.value = true
  try {
    const base = {
      name: form.name.trim(),
      knowledge_base_id: form.knowledgeBaseId as string,
      interval_minutes: form.intervalMinutes,
      enabled: form.enabled,
      alert_on_failure: form.alertOnFailure
    }
    const token = form.githubToken.trim()
    const notionToken = form.notionToken.trim()
    const s3AccessKey = form.s3AccessKey.trim()
    // secret key 逐字符保留：不以 trim 后的值提交（服务端同样不 strip）。
    const s3SecretKey = form.s3SecretKey
    const payload =
      form.sourceType === 'sitemap'
        ? {
            ...base,
            source_type: 'sitemap' as const,
            sitemap_url: form.sitemapUrl.trim(),
            urls: []
          }
        : form.sourceType === 'github'
          ? {
              ...base,
              source_type: 'github' as const,
              github_repo: form.githubRepo.trim(),
              github_branch: form.githubBranch.trim() || 'main',
              github_paths: parsedGithubPaths(),
              urls: [],
              // 只写字段：留空不提交（编辑时保留现有令牌）。
              ...(token ? { github_token: token } : {}),
              ...(editingId.value && form.clearGithubToken
                ? { clear_github_token: true }
                : {})
            }
          : form.sourceType === 'notion'
            ? {
                ...base,
                source_type: 'notion' as const,
                notion_page_ids: parsedNotionPageIds(),
                urls: [],
                // 只写字段：留空不提交（编辑时保留现有令牌）。
                ...(notionToken ? { notion_token: notionToken } : {}),
                ...(editingId.value && form.clearNotionToken
                  ? { clear_notion_token: true }
                  : {})
              }
            : form.sourceType === 's3'
              ? {
                  ...base,
                  source_type: 's3' as const,
                  s3_endpoint: form.s3Endpoint.trim(),
                  s3_bucket: form.s3Bucket.trim(),
                  // 编辑时空值表示清除 prefix/region；创建时空值省略。
                  ...(editingId.value
                    ? {
                        s3_prefix: form.s3Prefix.trim() || null,
                        s3_region: form.s3Region.trim() || null
                      }
                    : {
                        ...(form.s3Prefix.trim() ? { s3_prefix: form.s3Prefix.trim() } : {}),
                        ...(form.s3Region.trim() ? { s3_region: form.s3Region.trim() } : {})
                      }),
                  urls: [],
                  // 只写字段：成对留空不提交（编辑时保留现有凭据）。
                  ...(s3AccessKey && s3SecretKey.trim()
                    ? { s3_access_key: s3AccessKey, s3_secret_key: s3SecretKey }
                    : {}),
                  ...(editingId.value && form.clearS3Credentials
                    ? { clear_s3_credentials: true }
                    : {})
                }
              : { ...base, source_type: 'url' as const, urls }
    if (editingId.value) {
      await updateKnowledgeSource(editingId.value, payload)
      message.success(t('knowledgeSources.updateSuccess'))
    } else {
      await createKnowledgeSource(payload)
      message.success(t('knowledgeSources.createSuccess'))
    }
    showForm.value = false
    await loadAll()
  } catch (e) {
    message.error(`${t('knowledgeSources.saveFailed')}: ${e instanceof Error ? e.message : e}`)
  } finally {
    saving.value = false
  }
}

const runNow = async (source: KnowledgeSource) => {
  try {
    await runKnowledgeSourceNow(source.id)
    message.success(t('knowledgeSources.runAccepted'))
    await loadAll()
  } catch (e) {
    message.error(`${t('knowledgeSources.runFailed')}: ${e instanceof Error ? e.message : e}`)
  }
}

/**
 * 批次三十八：一键重试失败项。服务端先重置 error→active，再尝试排队手动同步；
 * toast 必须区分「已重置并排队」「已重置但未排队」「没有失败项」三种真实状态，
 * 不能把 queued=false 说成已触发同步。
 */
const retryFailed = async (source: KnowledgeSource) => {
  const sourceId = source.id
  if (retryingIds.value.has(sourceId)) return
  retryingIds.value = new Set(retryingIds.value).add(sourceId)
  try {
    const result = await retryKnowledgeSourceFailedItems(sourceId)
    if (result.reset_count === 0) {
      message.info(t('knowledgeSources.retryFailedNone'))
    } else if (result.queued) {
      message.success(
        t('knowledgeSources.retryFailedQueued', { count: result.reset_count })
      )
    } else {
      message.warning(
        t('knowledgeSources.retryFailedNotQueued', { count: result.reset_count })
      )
    }
    await loadAll()
  } catch (e) {
    message.error(
      `${t('knowledgeSources.retryFailedError')}: ${e instanceof Error ? e.message : e}`
    )
  } finally {
    const next = new Set(retryingIds.value)
    next.delete(sourceId)
    retryingIds.value = next
  }
}

const toggleEnabled = async (source: KnowledgeSource) => {
  try {
    await updateKnowledgeSource(source.id, { enabled: !source.enabled })
    message.success(
      source.enabled ? t('knowledgeSources.paused') : t('knowledgeSources.resumed')
    )
    await loadAll()
  } catch (e) {
    message.error(`${t('knowledgeSources.saveFailed')}: ${e instanceof Error ? e.message : e}`)
  }
}

const remove = async (source: KnowledgeSource) => {
  try {
    await deleteKnowledgeSource(source.id)
    message.success(t('knowledgeSources.deleteSuccess'))
    await loadAll()
  } catch (e) {
    message.error(`${t('knowledgeSources.saveFailed')}: ${e instanceof Error ? e.message : e}`)
  }
}

const renderItems = (source: KnowledgeSource) => {
  if (!source.items.length) {
    return h('p', { class: 'text-xs text-slate-500 dark:text-slate-400' }, t('knowledgeSources.noItems'))
  }
  return h(
    'div',
    { class: 'space-y-2 py-1' },
    source.items.map((item) =>
      h('div', { class: 'rounded border border-slate-200 p-2 text-xs dark:border-slate-700' }, [
        h('div', { class: 'flex flex-wrap items-center gap-2' }, [
          h(
            NTag,
            { size: 'small', type: itemStatusType(item.status) },
            { default: () => t(`knowledgeSources.itemStatus.${item.status}`) }
          ),
          h('span', { class: 'break-all font-mono text-slate-700 dark:text-slate-200' }, item.normalized_url),
          h('span', { class: 'text-slate-500 dark:text-slate-400' }, formatTime(item.last_fetched_at)),
          item.retry_count > 0
            ? h(
                'span',
                { class: 'text-amber-600 dark:text-amber-400' },
                t('knowledgeSources.retryCount', { count: item.retry_count })
              )
            : null
        ]),
        item.error
          ? h(
              'p',
              {
                // 只有真正的 error 才用红色；not_found（含 not_in_sitemap 下线）
                // 是中性状态，避免把裁剪展示成故障。
                class:
                  item.status === 'error'
                    ? 'mt-1 text-red-600 dark:text-red-400'
                    : 'mt-1 text-xs text-slate-500 dark:text-slate-400'
              },
              item.error
            )
          : null
      ])
    )
  )
}

const columns = computed<DataTableColumns<KnowledgeSource>>(() => [
  {
    type: 'expand',
    renderExpand: (source) => renderItems(source)
  },
  {
    title: t('knowledgeSources.name'),
    key: 'name',
    minWidth: 200,
    render: (source) =>
      h('div', [
        h('div', { class: 'flex flex-wrap items-center gap-2' }, [
          h(
            NTag,
            {
              size: 'small',
              type:
                source.source_type === 'sitemap'
                  ? 'info'
                  : source.source_type === 'github'
                    ? 'success'
                    : source.source_type === 'notion'
                      ? 'warning'
                      : source.source_type === 's3'
                        ? 'info'
                        : 'default'
            },
            { default: () => t(`knowledgeSources.typeValues.${source.source_type}`) }
          ),
          h('p', { class: 'font-medium text-slate-900 dark:text-slate-100' }, source.name)
        ]),
        source.source_type === 'sitemap'
          ? h(
              'p',
              {
                class: 'max-w-64 truncate text-xs text-slate-500 dark:text-slate-400',
                title: source.sitemap_url ?? ''
              },
              `${source.sitemap_url ?? ''} · ${t('knowledgeSources.discoveredCount', {
                count: source.item_count
              })}`
            )
          : source.source_type === 'github'
            ? h(
                'p',
                {
                  class: 'max-w-64 truncate text-xs text-slate-500 dark:text-slate-400',
                  title: `${source.github_repo ?? ''}@${source.github_branch ?? 'main'}`
                },
                `${source.github_repo ?? ''}@${source.github_branch ?? 'main'} · ${t(
                  'knowledgeSources.discoveredCount',
                  { count: source.item_count }
                )}`
              )
            : source.source_type === 'notion'
              ? h(
                  'p',
                  { class: 'text-xs text-slate-500 dark:text-slate-400' },
                  `${t('knowledgeSources.notionRootCount', {
                    count: (source.notion_page_ids || []).length
                  })} · ${t('knowledgeSources.discoveredCount', {
                    count: source.item_count
                  })}`
                )
              : source.source_type === 's3'
                ? h(
                    'p',
                    {
                      class: 'max-w-64 truncate text-xs text-slate-500 dark:text-slate-400',
                      title: `s3://${source.s3_bucket ?? ''}${
                        source.s3_prefix ? `/${source.s3_prefix}` : ''
                      }`
                    },
                    `s3://${source.s3_bucket ?? ''}${
                      source.s3_prefix ? `/${source.s3_prefix}` : ''
                    } · ${t('knowledgeSources.discoveredObjects', {
                      count: source.item_count
                    })}`
                  )
                : h(
                  'p',
                  { class: 'text-xs text-slate-500 dark:text-slate-400' },
                  t('knowledgeSources.urlCount', { count: source.urls.length })
                )
      ])
  },
  {
    title: t('knowledgeSources.status'),
    key: 'last_status',
    width: 150,
    render: (source) =>
      h('div', { class: 'space-y-1' }, [
        h(
          NTag,
          { size: 'small', type: statusType(source.last_status) },
          { default: () => statusLabel(source.last_status) }
        ),
        source.error_count > 0
          ? h(
              'p',
              { class: 'text-xs text-red-600 dark:text-red-400' },
              t('knowledgeSources.errorCount', { count: source.error_count })
            )
          : null,
        source.last_error
          ? h(
              'p',
              { class: 'max-w-52 truncate text-xs text-red-600 dark:text-red-400', title: source.last_error },
              source.last_error
            )
          : null
      ])
  },
  {
    title: t('knowledgeSources.lastSynced'),
    key: 'last_synced_at',
    width: 170,
    render: (source) => h('span', { class: 'text-xs tabular-nums' }, formatTime(source.last_synced_at))
  },
  {
    title: t('knowledgeSources.nextSync'),
    key: 'next_sync_at',
    width: 170,
    render: (source) =>
      h('span', { class: 'text-xs tabular-nums' }, source.enabled ? formatTime(source.next_sync_at) : '—')
  },
  {
    title: t('knowledgeSources.actions'),
    key: 'actions',
    width: 330,
    render: (source) =>
      h('div', { class: 'flex flex-wrap gap-1' }, [
        h(
          NButton,
          { size: 'tiny', secondary: true, onClick: () => openHistory(source) },
          { default: () => t('knowledgeSources.history') }
        ),
        h(
          NButton,
          {
            size: 'tiny',
            type: 'primary',
            secondary: true,
            disabled: !source.enabled || source.last_status === 'running',
            onClick: () => runNow(source)
          },
          { default: () => t('knowledgeSources.runNow') }
        ),
        // 批次三十八：仅当存在异常条目时出现；同步进行中禁用（避免重置被
        // 正在运行的同步收尾覆盖），请求在途时也禁用防重复点击。
        source.error_count > 0
          ? h(
              NButton,
              {
                size: 'tiny',
                type: 'warning',
                secondary: true,
                disabled:
                  source.last_status === 'running' || retryingIds.value.has(source.id),
                'data-test': 'connector-retry-failed',
                onClick: () => retryFailed(source)
              },
              {
                default: () =>
                  t('knowledgeSources.retryFailedItems', { count: source.error_count })
              }
            )
          : null,
        h(
          NButton,
          { size: 'tiny', secondary: true, onClick: () => openEdit(source) },
          { default: () => t('knowledgeSources.edit') }
        ),
        h(
          NButton,
          { size: 'tiny', secondary: true, onClick: () => toggleEnabled(source) },
          {
            default: () =>
              source.enabled ? t('knowledgeSources.pause') : t('knowledgeSources.resume')
          }
        ),
        h(
          NPopconfirm,
          { onPositiveClick: () => remove(source) },
          {
            trigger: () =>
              h(NButton, { size: 'tiny', type: 'error', secondary: true }, {
                default: () => t('knowledgeSources.delete')
              }),
            default: () => t('knowledgeSources.deleteConfirm')
          }
        )
      ])
  }
])

onMounted(loadAll)
</script>
