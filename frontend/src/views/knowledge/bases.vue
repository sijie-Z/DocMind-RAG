<template>
  <div
    class="knowledge-bases-page h-full min-h-0 overflow-y-auto bg-slate-50 p-4 lg:p-6 dark:bg-slate-950"
    data-testid="knowledge-bases-page"
  >
    <div class="mx-auto max-w-7xl space-y-4">
      <header class="flex flex-col gap-3 md:flex-row md:items-end md:justify-between">
        <div>
          <h1 class="text-2xl font-semibold text-slate-900 dark:text-slate-100">
            {{ t('knowledgeBases.title') }}
          </h1>
          <p class="mt-1 text-sm text-slate-600 dark:text-slate-400">
            {{ t('knowledgeBases.subtitle') }}
          </p>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <n-button secondary data-testid="kb-refresh" @click="loadAll">
            {{ t('knowledgeBases.refresh') }}
          </n-button>
          <n-button type="primary" data-testid="kb-create-open" @click="openCreate">
            {{ t('knowledgeBases.create') }}
          </n-button>
        </div>
      </header>

      <div
        v-if="loadError"
        class="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300"
        role="alert"
        data-testid="kb-load-error"
      >
        <p class="font-medium">{{ t('knowledgeBases.loadFailed') }}</p>
        <n-button size="small" secondary class="mt-3" @click="loadAll">
          {{ t('knowledgeBases.retry') }}
        </n-button>
      </div>

      <n-spin v-else :show="loading">
        <section
          class="rounded-lg border border-slate-200 bg-white dark:border-slate-700 dark:bg-slate-900"
          data-testid="kb-list"
        >
          <div v-if="!loading && items.length === 0" class="p-10 text-center" data-testid="kb-empty">
            <p class="text-sm font-medium text-slate-700 dark:text-slate-200">
              {{ t('knowledgeBases.emptyTitle') }}
            </p>
            <p class="mt-1 text-xs text-slate-500 dark:text-slate-400">
              {{ t('knowledgeBases.emptyDesc') }}
            </p>
          </div>

          <ul v-else class="divide-y divide-slate-200 dark:divide-slate-700">
            <li
              v-for="kb in items"
              :key="kb.id"
              class="flex flex-col gap-3 p-4 md:flex-row md:items-center md:justify-between"
              data-testid="kb-row"
              :data-kb-id="kb.id"
            >
              <div class="min-w-0 flex-1">
                <div class="flex flex-wrap items-center gap-2">
                  <h2 class="truncate text-base font-medium text-slate-900 dark:text-slate-100">
                    {{ kb.name }}
                  </h2>
                  <n-tag size="small" :bordered="false" type="info" data-testid="kb-strategy">
                    {{ strategyLabel(kb.chunk_strategy) }}
                  </n-tag>
                </div>
                <p v-if="kb.description" class="mt-1 text-sm text-slate-600 dark:text-slate-400">
                  {{ kb.description }}
                </p>
                <p
                  class="mt-1 text-xs text-slate-500 dark:text-slate-400"
                  data-testid="kb-chunk-summary"
                >
                  {{ chunkSummary(kb) }}
                </p>
              </div>
              <div class="flex shrink-0 items-center gap-2">
                <n-button size="small" secondary data-testid="kb-edit" @click="openEdit(kb)">
                  {{ t('knowledgeBases.edit') }}
                </n-button>
                <n-popconfirm @positive-click="handleDelete(kb)">
                  <template #trigger>
                    <n-button size="small" secondary type="error" data-testid="kb-delete">
                      {{ t('knowledgeBases.delete') }}
                    </n-button>
                  </template>
                  {{ t('knowledgeBases.deleteConfirm', { name: kb.name }) }}
                </n-popconfirm>
              </div>
            </li>
          </ul>
        </section>
      </n-spin>

      <n-modal
        v-model:show="showModal"
        preset="card"
        class="max-w-xl"
        :title="editingId ? t('knowledgeBases.editTitle') : t('knowledgeBases.createTitle')"
        :mask-closable="!saving"
      >
        <n-form label-placement="top" data-testid="kb-form">
          <n-form-item :label="t('knowledgeBases.fields.name')" required>
            <n-input
              v-model:value="form.name"
              :maxlength="200"
              :placeholder="t('knowledgeBases.fields.namePlaceholder')"
              data-testid="kb-name-input"
            />
          </n-form-item>
          <n-form-item :label="t('knowledgeBases.fields.description')">
            <n-input
              v-model:value="form.description"
              type="textarea"
              :autosize="{ minRows: 2, maxRows: 4 }"
              :placeholder="t('knowledgeBases.fields.descriptionPlaceholder')"
              data-testid="kb-description-input"
            />
          </n-form-item>
          <n-form-item :label="t('knowledgeBases.fields.strategy')">
            <n-select
              v-model:value="form.chunk_strategy"
              :options="strategyOptions"
              data-testid="kb-strategy-select"
            />
          </n-form-item>
          <p class="mb-3 text-xs text-slate-500 dark:text-slate-400">
            {{ t(`knowledgeBases.strategyHints.${form.chunk_strategy}`) }}
          </p>
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <n-form-item :label="t('knowledgeBases.fields.chunkSize')">
              <n-input-number
                v-model:value="form.chunk_size"
                :min="100"
                :max="4000"
                :step="50"
                class="w-full"
                data-testid="kb-chunk-size"
              />
            </n-form-item>
            <n-form-item :label="t('knowledgeBases.fields.chunkOverlap')">
              <n-input-number
                v-model:value="form.chunk_overlap"
                :min="0"
                :max="3999"
                :step="10"
                class="w-full"
                data-testid="kb-chunk-overlap"
              />
            </n-form-item>
          </div>
          <n-form-item :label="t('knowledgeBases.fields.parentChunkSize')">
            <n-input-number
              v-model:value="form.parent_chunk_size"
              :min="200"
              :max="8000"
              :step="100"
              class="w-full"
              data-testid="kb-parent-size"
            />
          </n-form-item>
          <p class="text-xs text-slate-500 dark:text-slate-400">
            {{ t('knowledgeBases.fields.overlapHint') }}
          </p>
          <p class="mt-1 text-xs text-slate-500 dark:text-slate-400">
            {{ t('knowledgeBases.fields.parentHint') }}
          </p>
          <p
            v-if="formError"
            class="mt-3 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700 dark:bg-red-950/40 dark:text-red-300"
            role="alert"
            data-testid="kb-form-error"
          >
            {{ formError }}
          </p>
        </n-form>
        <template #footer>
          <div class="flex justify-end gap-2">
            <n-button :disabled="saving" @click="showModal = false">
              {{ t('knowledgeBases.cancel') }}
            </n-button>
            <n-button type="primary" :loading="saving" data-testid="kb-save" @click="handleSave">
              {{ t('knowledgeBases.save') }}
            </n-button>
          </div>
        </template>
      </n-modal>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  NButton,
  NForm,
  NFormItem,
  NInput,
  NInputNumber,
  NModal,
  NPopconfirm,
  NSelect,
  NSpin,
  NTag,
  useMessage,
} from 'naive-ui'
import {
  createKnowledgeBase,
  deleteKnowledgeBase,
  listKnowledgeBases,
  updateKnowledgeBase,
  type ChunkStrategy,
  type KnowledgeBaseEntity,
} from '@/api/knowledgeBases'

const { t } = useI18n()
const message = useMessage()

const STRATEGIES: ChunkStrategy[] = ['lexical_hash', 'fixed', 'clause', 'qa', 'parent_child']
const DEFAULT_CHUNK_SIZE = 1200
const DEFAULT_CHUNK_OVERLAP = 0
const DEFAULT_PARENT_CHUNK_SIZE = 2400

const items = ref<KnowledgeBaseEntity[]>([])
const loading = ref(false)
const loadError = ref(false)
const showModal = ref(false)
const editingId = ref<string | null>(null)
const saving = ref(false)
const formError = ref('')

const form = reactive<{
  name: string
  description: string
  chunk_strategy: ChunkStrategy
  chunk_size: number | null
  chunk_overlap: number | null
  parent_chunk_size: number | null
}>({
  name: '',
  description: '',
  chunk_strategy: 'lexical_hash',
  chunk_size: DEFAULT_CHUNK_SIZE,
  chunk_overlap: DEFAULT_CHUNK_OVERLAP,
  parent_chunk_size: DEFAULT_PARENT_CHUNK_SIZE,
})

const strategyOptions = computed(() =>
  STRATEGIES.map((value) => ({
    label: t(`knowledgeBases.strategies.${value}`),
    value,
  })),
)

function strategyLabel(strategy?: string): string {
  if (strategy && (STRATEGIES as string[]).includes(strategy)) {
    return t(`knowledgeBases.strategies.${strategy}`)
  }
  return t('knowledgeBases.strategies.lexical_hash')
}

function chunkSummary(kb: KnowledgeBaseEntity): string {
  const size = kb.chunk_size ?? DEFAULT_CHUNK_SIZE
  const overlap = kb.chunk_overlap ?? DEFAULT_CHUNK_OVERLAP
  const parent = kb.parent_chunk_size ?? DEFAULT_PARENT_CHUNK_SIZE
  return t('knowledgeBases.chunkSummary', { size, overlap, parent })
}

async function loadAll() {
  loading.value = true
  loadError.value = false
  try {
    const result = await listKnowledgeBases({ pageSize: 100, silent: true })
    items.value = result.data
  } catch {
    items.value = []
    loadError.value = true
  } finally {
    loading.value = false
  }
}

function resetForm() {
  form.name = ''
  form.description = ''
  form.chunk_strategy = 'lexical_hash'
  form.chunk_size = DEFAULT_CHUNK_SIZE
  form.chunk_overlap = DEFAULT_CHUNK_OVERLAP
  form.parent_chunk_size = DEFAULT_PARENT_CHUNK_SIZE
  formError.value = ''
}

function openCreate() {
  editingId.value = null
  resetForm()
  showModal.value = true
}

function openEdit(kb: KnowledgeBaseEntity) {
  editingId.value = kb.id
  resetForm()
  form.name = kb.name
  form.description = kb.description ?? ''
  form.chunk_strategy = kb.chunk_strategy ?? 'lexical_hash'
  form.chunk_size = kb.chunk_size ?? DEFAULT_CHUNK_SIZE
  form.chunk_overlap = kb.chunk_overlap ?? DEFAULT_CHUNK_OVERLAP
  form.parent_chunk_size = kb.parent_chunk_size ?? DEFAULT_PARENT_CHUNK_SIZE
  showModal.value = true
}

function validate(): string | null {
  if (!form.name.trim()) return t('knowledgeBases.errors.nameRequired')
  const size = form.chunk_size ?? DEFAULT_CHUNK_SIZE
  const overlap = form.chunk_overlap ?? DEFAULT_CHUNK_OVERLAP
  const parentSize = form.parent_chunk_size ?? DEFAULT_PARENT_CHUNK_SIZE
  if (size < 100 || size > 4000) return t('knowledgeBases.errors.chunkSizeRange')
  if (overlap < 0) return t('knowledgeBases.errors.overlapNegative')
  if (overlap >= size) return t('knowledgeBases.errors.overlapTooLarge')
  if (parentSize < 200 || parentSize > 8000) return t('knowledgeBases.errors.parentSizeRange')
  if (form.chunk_strategy === 'parent_child' && parentSize <= size) {
    return t('knowledgeBases.errors.parentTooSmall')
  }
  return null
}

async function handleSave() {
  const validationError = validate()
  if (validationError) {
    formError.value = validationError
    return
  }
  formError.value = ''
  saving.value = true
  const payload = {
    name: form.name.trim(),
    description: form.description.trim() || null,
    chunk_strategy: form.chunk_strategy,
    chunk_size: form.chunk_size ?? DEFAULT_CHUNK_SIZE,
    chunk_overlap: form.chunk_overlap ?? DEFAULT_CHUNK_OVERLAP,
    parent_chunk_size: form.parent_chunk_size ?? DEFAULT_PARENT_CHUNK_SIZE,
  }
  try {
    if (editingId.value) {
      await updateKnowledgeBase(editingId.value, payload)
    } else {
      await createKnowledgeBase(payload)
    }
    showModal.value = false
    message.success(t('knowledgeBases.saved'))
    await loadAll()
  } catch {
    formError.value = t('knowledgeBases.operationFailed')
  } finally {
    saving.value = false
  }
}

async function handleDelete(kb: KnowledgeBaseEntity) {
  try {
    await deleteKnowledgeBase(kb.id)
    message.success(t('knowledgeBases.deleted'))
    await loadAll()
  } catch {
    message.error(t('knowledgeBases.operationFailed'))
  }
}

onMounted(() => {
  void loadAll()
})
</script>
