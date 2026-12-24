<template>
  <div
    class="knowledge-bases-page h-full min-h-0 overflow-y-auto bg-transparent p-5 lg:p-8 dark:bg-slate-950"
    data-testid="knowledge-bases-page"
  >
    <div class="mx-auto max-w-7xl space-y-6">
      <header class="flex flex-col gap-4 md:flex-row md:items-end md:justify-between">
        <div class="shrink-0">
          <h1 class="text-[28px] leading-tight font-semibold tracking-[-0.02em] text-[#1d1d1f] dark:text-slate-100">
            {{ t('knowledgeBases.title') }}
          </h1>
          <p class="mt-1.5 text-[15px] text-[#6e6e73] dark:text-slate-400">
            {{ t('knowledgeBases.subtitle') }}
          </p>
        </div>
        <div class="flex flex-wrap items-center gap-2.5">
          <n-button secondary size="medium" data-testid="kb-refresh" @click="loadAll">
            <template #icon><n-icon><RefreshOutline /></n-icon></template>
            {{ t('knowledgeBases.refresh') }}
          </n-button>
          <n-button type="primary" size="medium" data-testid="kb-create-open" @click="openCreate">
            <template #icon><n-icon><AddOutline /></n-icon></template>
            {{ t('knowledgeBases.create') }}
          </n-button>
        </div>
      </header>

      <div
        v-if="loadError"
        class="flex flex-col items-start gap-3 rounded-2xl border border-red-200 bg-red-50/80 p-5 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300"
        role="alert"
        data-testid="kb-load-error"
      >
        <div class="flex items-center gap-2">
          <n-icon size="18"><AlertCircleOutline /></n-icon>
          <p class="font-medium">{{ t('knowledgeBases.loadFailed') }}</p>
        </div>
        <n-button size="small" secondary @click="loadAll">
          {{ t('knowledgeBases.retry') }}
        </n-button>
      </div>

      <n-spin v-else :show="loading">
        <section data-testid="kb-list">
          <div
            v-if="!loading && items.length === 0"
            class="flex flex-col items-center justify-center rounded-2xl border border-black/[0.06] bg-white px-6 py-20 text-center shadow-[0_1px_2px_rgba(0,0,0,0.03)] dark:border-gray-700 dark:bg-gray-800/60"
            data-testid="kb-empty"
          >
            <div class="mb-4 flex h-14 w-14 items-center justify-center rounded-2xl bg-[#eef6ff] dark:bg-blue-900/30">
              <n-icon size="26" class="text-[#0071e3] dark:text-blue-400"><LayersOutline /></n-icon>
            </div>
            <p class="text-[17px] font-semibold text-[#1d1d1f] dark:text-slate-100">
              {{ t('knowledgeBases.emptyTitle') }}
            </p>
            <p class="mt-1.5 max-w-sm text-sm leading-relaxed text-[#6e6e73] dark:text-slate-400">
              {{ t('knowledgeBases.emptyDesc') }}
            </p>
            <n-button type="primary" class="mt-6" data-testid="kb-empty-create" @click="openCreate">
              <template #icon><n-icon><AddOutline /></n-icon></template>
              {{ t('knowledgeBases.create') }}
            </n-button>
          </div>

          <ul v-else class="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
            <li
              v-for="kb in items"
              :key="kb.id"
              class="group flex flex-col rounded-2xl border border-black/[0.06] bg-white p-5 shadow-[0_1px_2px_rgba(0,0,0,0.03)] transition-all duration-200 hover:-translate-y-0.5 hover:border-[#0071e3]/25 hover:shadow-[0_10px_28px_-14px_rgba(0,0,0,0.16)] dark:border-gray-700 dark:bg-gray-800"
              data-testid="kb-row"
              :data-kb-id="kb.id"
            >
              <div class="flex items-start gap-3">
                <span
                  class="flex h-11 w-11 shrink-0 items-center justify-center rounded-xl"
                  :style="{ backgroundColor: strategyMeta(kb.chunk_strategy).bg }"
                >
                  <n-icon size="21" :style="{ color: strategyMeta(kb.chunk_strategy).color }">
                    <component :is="strategyMeta(kb.chunk_strategy).icon" />
                  </n-icon>
                </span>
                <div class="min-w-0 flex-1">
                  <h2 class="truncate text-[15px] font-semibold text-[#1d1d1f] dark:text-slate-100">
                    {{ kb.name }}
                  </h2>
                  <n-tag class="mt-1.5" size="small" :bordered="false" type="info" round data-testid="kb-strategy">
                    {{ strategyLabel(kb.chunk_strategy) }}
                  </n-tag>
                </div>
              </div>

              <p v-if="kb.description" class="mt-3 line-clamp-2 min-h-[40px] text-sm leading-5 text-[#424245] dark:text-slate-300">
                {{ kb.description }}
              </p>
              <p v-else class="mt-3 line-clamp-2 min-h-[40px] text-sm leading-5 text-[#86868b] dark:text-slate-500">
                {{ t('common.noDescription') }}
              </p>

              <div class="mt-4 flex flex-wrap gap-1.5" data-testid="kb-chunk-summary" :aria-label="chunkSummary(kb)">
                <span
                  v-for="part in chunkSummaryParts(kb)"
                  :key="part"
                  class="rounded-lg bg-[#f5f5f7] px-2.5 py-1.5 text-xs font-medium tabular-nums text-[#424245] dark:bg-gray-900/60 dark:text-slate-300"
                >
                  {{ part }}
                </span>
              </div>

              <div class="mt-5 flex items-center justify-end gap-2 border-t border-black/[0.05] pt-3.5 dark:border-gray-700/60">
                <n-button size="small" secondary data-testid="kb-edit" @click="openEdit(kb)">
                  <template #icon><n-icon><CreateOutline /></n-icon></template>
                  {{ t('knowledgeBases.edit') }}
                </n-button>
                <n-popconfirm @positive-click="handleDelete(kb)">
                  <template #trigger>
                    <n-button size="small" secondary type="error" data-testid="kb-delete">
                      <template #icon><n-icon><TrashOutline /></n-icon></template>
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
        class="kb-modal max-w-xl rounded-2xl"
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
          <p class="mb-3 rounded-lg bg-[#f5f5f7] px-3 py-2 text-xs leading-5 text-[#6e6e73] dark:bg-gray-800 dark:text-slate-400">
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
          <p class="text-xs leading-5 text-[#86868b] dark:text-slate-400">
            {{ t('knowledgeBases.fields.overlapHint') }}
          </p>
          <p class="mt-1 text-xs leading-5 text-[#86868b] dark:text-slate-400">
            {{ t('knowledgeBases.fields.parentHint') }}
          </p>
          <p
            v-if="formError"
            class="mt-3 rounded-lg bg-red-50 px-3 py-2 text-sm text-red-700 dark:bg-red-950/40 dark:text-red-300"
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
import { computed, onMounted, reactive, ref, type Component } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  NButton,
  NForm,
  NFormItem,
  NIcon,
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
  AddOutline,
  AlertCircleOutline,
  ChatbubblesOutline,
  CreateOutline,
  GitBranchOutline,
  GridOutline,
  LayersOutline,
  ListOutline,
  RefreshOutline,
  TrashOutline,
} from '@vicons/ionicons5'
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

/** 四语 chunkSummary 统一以 " · " 分隔三段（块大小 / 重叠 / 父块），拆成芯片展示 */
function chunkSummaryParts(kb: KnowledgeBaseEntity): string[] {
  return chunkSummary(kb).split(' · ')
}

const STRATEGY_META: Record<ChunkStrategy, { bg: string; color: string; icon: Component }> = {
  lexical_hash: { bg: '#eef6ff', color: '#0071e3', icon: LayersOutline },
  fixed: { bg: '#f0f7f5', color: '#0f766e', icon: GridOutline },
  clause: { bg: '#fff7ea', color: '#b45309', icon: ListOutline },
  qa: { bg: '#effaf2', color: '#047857', icon: ChatbubblesOutline },
  parent_child: { bg: '#eef6ff', color: '#0066cc', icon: GitBranchOutline },
}

function strategyMeta(strategy?: string) {
  const key = strategy && (STRATEGIES as string[]).includes(strategy)
    ? (strategy as ChunkStrategy)
    : 'lexical_hash'
  return STRATEGY_META[key]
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
