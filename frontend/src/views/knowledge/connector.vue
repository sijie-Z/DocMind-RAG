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
        <n-form-item v-else :label="t('knowledgeSources.sitemapUrl')" required>
          <n-input
            v-model:value="form.sitemapUrl"
            :placeholder="t('knowledgeSources.sitemapUrlPlaceholder')"
            data-test="connector-sitemap-url"
          />
          <template #feedback>
            {{
              t('knowledgeSources.sitemapHint', {
                pages: CONNECTOR_SITEMAP_MAX_PAGES,
                files: CONNECTOR_SITEMAP_MAX_FILES
              })
            }}
          </template>
        </n-form-item>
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
  </div>
</template>

<script setup lang="ts">
import { computed, h, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  NButton,
  NDataTable,
  NForm,
  NFormItem,
  NInput,
  NInputNumber,
  NModal,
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
  listKnowledgeSources,
  runKnowledgeSourceNow,
  updateKnowledgeSource,
  type KnowledgeSource,
  type KnowledgeSourceItem,
  type KnowledgeSourceStatus,
  type KnowledgeSourceType
} from '@/api/knowledgeSources'
import { listKnowledgeBases, type KnowledgeBaseEntity } from '@/api/knowledgeBases'
import {
  CONNECTOR_MAX_INTERVAL_MINUTES,
  CONNECTOR_MAX_URL_LENGTH,
  CONNECTOR_MIN_INTERVAL_MINUTES,
  CONNECTOR_SITEMAP_MAX_FILES,
  CONNECTOR_SITEMAP_MAX_PAGES,
  formatConnectorTime,
  parseUrlLines,
  validateConnectorForm,
  type ConnectorFormError
} from '@/utils/connectorForm'

const { t } = useI18n()
const message = useMessage()

const sources = ref<KnowledgeSource[]>([])
const knowledgeBases = ref<KnowledgeBaseEntity[]>([])
const loading = ref(false)
const saving = ref(false)
const error = ref<string | null>(null)
const showForm = ref(false)
const editingId = ref<string | null>(null)

const form = reactive({
  name: '',
  knowledgeBaseId: null as string | null,
  sourceType: 'url' as KnowledgeSourceType,
  urlsText: '',
  sitemapUrl: '',
  intervalMinutes: 60,
  enabled: true
})

const knowledgeBaseOptions = computed(() =>
  knowledgeBases.value.map((kb) => ({ label: kb.name, value: kb.id }))
)

const sourceTypeOptions = computed(() => [
  { label: t('knowledgeSources.typeValues.url'), value: 'url' },
  { label: t('knowledgeSources.typeValues.sitemap'), value: 'sitemap' }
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
  form.name = ''
  form.knowledgeBaseId = knowledgeBases.value[0]?.id ?? null
  form.sourceType = 'url'
  form.urlsText = ''
  form.sitemapUrl = ''
  form.intervalMinutes = 60
  form.enabled = true
  showForm.value = true
}

const openEdit = (source: KnowledgeSource) => {
  editingId.value = source.id
  form.name = source.name
  form.knowledgeBaseId = source.knowledge_base_id
  form.sourceType = source.source_type
  form.urlsText = source.urls.join('\n')
  form.sitemapUrl = source.sitemap_url ?? ''
  form.intervalMinutes = source.interval_minutes
  form.enabled = source.enabled
  showForm.value = true
}

const parsedUrls = () => parseUrlLines(form.urlsText)

const formErrorKey = (error: ConnectorFormError): string => {
  if (error === 'urlTooLong') return 'knowledgeSources.urlTooLong'
  if (error === 'sitemapInvalid') return 'knowledgeSources.sitemapInvalid'
  return 'knowledgeSources.requiredHint'
}

const save = async () => {
  const urls = parsedUrls()
  const validationError = validateConnectorForm({
    name: form.name,
    knowledgeBaseId: form.knowledgeBaseId,
    sourceType: form.sourceType,
    urls,
    sitemapUrl: form.sitemapUrl
  })
  if (validationError) {
    const key = formErrorKey(validationError)
    message.warning(
      validationError === 'urlTooLong' ? t(key, { max: CONNECTOR_MAX_URL_LENGTH }) : t(key)
    )
    return
  }
  saving.value = true
  try {
    const base = {
      name: form.name.trim(),
      knowledge_base_id: form.knowledgeBaseId as string,
      interval_minutes: form.intervalMinutes,
      enabled: form.enabled
    }
    const payload =
      form.sourceType === 'sitemap'
        ? {
            ...base,
            source_type: 'sitemap' as const,
            sitemap_url: form.sitemapUrl.trim(),
            urls: []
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
            { size: 'small', type: source.source_type === 'sitemap' ? 'info' : 'default' },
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
    width: 260,
    render: (source) =>
      h('div', { class: 'flex flex-wrap gap-1' }, [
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
