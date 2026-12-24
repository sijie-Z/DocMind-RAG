<template>
  <div class="min-h-screen bg-transparent p-5 md:p-8" data-testid="prompts-page">
    <div class="max-w-6xl mx-auto">
      <!-- 头部区域 -->
      <div class="flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
        <div class="min-w-0">
          <h1 class="text-[28px] leading-tight font-semibold tracking-[-0.02em] text-[#1d1d1f] dark:text-white">{{ t('menu.prompts') }}</h1>
          <p class="mt-1.5 text-[15px] text-[#6e6e73] dark:text-gray-400">{{ t('prompts.pageSubtitle') }}</p>
        </div>
        <div class="flex shrink-0 items-center gap-2">
          <n-button v-if="userStore.isSuperuser" secondary round @click="handleSeed" :loading="seeding">
            <template #icon><n-icon><SparklesOutline /></n-icon></template>
            {{ t('prompts.init') }}
          </n-button>
          <n-button type="primary" round @click="handleAdd">
            <template #icon><n-icon><AddOutline /></n-icon></template>
            {{ t('prompts.addTemplate') }}
          </n-button>
        </div>
      </div>

      <!-- 工具栏：搜索 + 分类筛选 -->
      <div class="mt-6 rounded-[18px] border border-black/[0.06] bg-white p-3 shadow-[0_1px_2px_rgba(0,0,0,0.03)] dark:border-slate-700/70 dark:bg-slate-900/70">
        <div class="flex flex-col gap-2.5 sm:flex-row sm:items-center">
          <n-input v-model:value="searchQuery" :placeholder="t('prompts.searchPlaceholder')" clearable size="large" class="prompts-search flex-1">
            <template #prefix><n-icon class="text-[#86868b]"><SearchOutline /></n-icon></template>
          </n-input>
          <n-select
            v-model:value="activeCategory"
            :options="categories as SelectOption[]"
            :placeholder="t('prompts.categoryPlaceholder')"
            size="large"
            class="w-full sm:w-44"
            clearable
          />
        </div>

        <!-- 分类标签 -->
        <div class="mt-3 flex flex-wrap gap-1.5" role="tablist" :aria-label="t('prompts.categoryPlaceholder')">
          <button
            v-for="cat in categoryTabs"
            :key="cat.value ?? 'all'"
            type="button"
            role="tab"
            :aria-selected="activeCategory === cat.value"
            class="prompt-chip inline-flex items-center gap-1.5 rounded-full px-3 py-1.5 text-[13px] font-medium transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#0071e3]/40"
            :class="activeCategory === cat.value
              ? 'bg-[#0071e3] text-white shadow-[0_1px_2px_rgba(0,113,227,0.25)]'
              : 'bg-black/[0.04] text-[#424245] hover:bg-black/[0.07] dark:bg-slate-800 dark:text-slate-300 dark:hover:bg-slate-700'"
            @click="activeCategory = cat.value"
          >
            <span>{{ cat.label }}</span>
            <span
              v-if="cat.count > 0"
              class="rounded-full px-1.5 text-[11px] leading-4 tabular-nums"
              :class="activeCategory === cat.value ? 'bg-white/20 text-white' : 'bg-black/[0.06] text-[#6e6e73] dark:bg-slate-700 dark:text-slate-300'"
            >{{ cat.count }}</span>
          </button>
        </div>
      </div>

      <!-- 内容区域 -->
      <div class="mt-5">
        <!-- Skeleton loading state -->
        <div v-if="loading" class="space-y-3">
          <div v-for="n in 3" :key="n" class="rounded-[18px] border border-black/[0.06] bg-white p-5 dark:border-slate-700/70 dark:bg-slate-900/70 md:p-6">
            <div class="flex items-start justify-between gap-4">
              <div class="flex-1 space-y-3">
                <div class="flex gap-2">
                  <n-skeleton width="48px" height="20px" round />
                  <n-skeleton width="76px" height="20px" round />
                  <n-skeleton width="32px" height="20px" round />
                </div>
                <n-skeleton text width="45%" />
                <n-skeleton text :repeat="2" />
                <n-skeleton text width="30%" />
              </div>
              <n-skeleton width="72px" height="24px" round />
            </div>
          </div>
        </div>

        <!-- Error state -->
        <div v-else-if="loadError" class="rounded-[18px] border border-black/[0.06] bg-white py-14 dark:border-slate-700/70 dark:bg-slate-900/70">
          <n-result status="error" :title="t('prompts.toast.loadFailed')" :description="loadErrorMsg">
            <template #footer>
              <n-button type="primary" round @click="loadPrompts">{{ t('common.retry') }}</n-button>
            </template>
          </n-result>
        </div>

        <!-- Empty state：筛选无命中（≠ 空库，不劝创建） -->
        <div
          v-else-if="filteredPrompts.length === 0 && hasActiveFilters"
          class="flex flex-col items-center justify-center rounded-[18px] border border-black/[0.06] bg-white px-6 py-16 text-center dark:border-slate-700/70 dark:bg-slate-900/70"
          data-testid="prompts-empty-filtered"
        >
          <div class="mb-5 flex h-14 w-14 items-center justify-center rounded-2xl bg-[#eef6ff] text-[#0071e3] dark:bg-blue-900/40 dark:text-blue-400">
            <n-icon size="26"><SearchOutline /></n-icon>
          </div>
          <h2 class="text-[17px] font-semibold tracking-[-0.01em] text-[#1d1d1f] dark:text-white">{{ t('prompts.searchEmpty') }}</h2>
          <p class="mt-2 max-w-md text-sm leading-relaxed text-[#6e6e73] dark:text-gray-400">{{ t('prompts.searchEmptyDesc') }}</p>
          <n-button class="mt-6" type="primary" secondary round @click="clearFilters">
            {{ t('prompts.clearFilters') }}
          </n-button>
        </div>

        <!-- Empty state：空库 → 创建引导 -->
        <div
          v-else-if="filteredPrompts.length === 0"
          class="flex flex-col items-center justify-center rounded-[18px] border border-black/[0.06] bg-white px-6 py-16 text-center dark:border-slate-700/70 dark:bg-slate-900/70"
          data-testid="prompts-empty"
        >
          <div class="mb-5 flex h-14 w-14 items-center justify-center rounded-2xl bg-[#eef6ff] text-[#0071e3] dark:bg-blue-900/40 dark:text-blue-400">
            <n-icon size="26"><DocumentTextOutline /></n-icon>
          </div>
          <h2 class="text-[17px] font-semibold tracking-[-0.01em] text-[#1d1d1f] dark:text-white">{{ t('prompts.empty') }}</h2>
          <p class="mt-2 max-w-md text-sm leading-relaxed text-[#6e6e73] dark:text-gray-400">{{ t('prompts.emptyHint') }}</p>
          <n-button class="mt-6" type="primary" round @click="handleAdd">
            <template #icon><n-icon><AddOutline /></n-icon></template>
            {{ t('prompts.create') }}
          </n-button>
        </div>

        <!-- 列表 -->
        <div v-else class="space-y-3">
          <article
            v-for="item in filteredPrompts"
            :key="item.id"
            class="group rounded-[18px] border border-black/[0.06] bg-white p-5 shadow-[0_1px_2px_rgba(0,0,0,0.03)] transition-all duration-200 hover:border-[#0071e3]/25 hover:shadow-[0_8px_24px_-12px_rgba(0,0,0,0.14)] dark:border-slate-700/70 dark:bg-slate-900/70 md:p-6"
            :data-testid="`prompt-card-${item.id}`"
          >
            <div class="flex items-start justify-between gap-4">
              <div class="min-w-0 flex-1">
                <div class="flex flex-wrap items-center gap-1.5">
                  <n-tag :type="scopeTagType(item)" size="small" round :bordered="false">
                    {{ scopeLabel(item) }}
                  </n-tag>
                  <n-tag
                    v-if="item.category"
                    size="small"
                    round
                    :bordered="false"
                    class="!bg-[#f5f5f7] !text-[#6e6e73] dark:!bg-slate-800 dark:!text-slate-300"
                  >
                    {{ getCategoryLabel(item.category) }}
                  </n-tag>
                  <n-tag
                    v-if="item.version"
                    size="small"
                    round
                    :bordered="false"
                    class="!bg-[#f5f5f7] !text-[#86868b] dark:!bg-slate-800 dark:!text-slate-400"
                  >
                    v{{ item.version }}
                  </n-tag>
                </div>
                <h3 class="mt-2.5 text-[17px] font-semibold leading-snug tracking-[-0.01em] text-[#1d1d1f] dark:text-white">
                  {{ item.name }}
                </h3>
                <p class="prompt-preview mt-1.5 text-[14px] leading-6 text-[#424245] dark:text-slate-300">{{ item.content }}</p>
              </div>

              <div class="flex shrink-0 items-center gap-2">
                <n-tooltip trigger="hover">
                  <template #trigger>
                    <div class="flex items-center gap-2">
                      <span
                        class="hidden items-center gap-1.5 text-[12px] font-medium sm:inline-flex"
                        :class="item.is_active ? 'text-[#0066cc] dark:text-blue-400' : 'text-[#86868b] dark:text-slate-500'"
                      >
                        <span
                          class="h-1.5 w-1.5 rounded-full"
                          :class="item.is_active ? 'bg-[#0071e3]' : 'bg-[#c7c7cc] dark:bg-slate-600'"
                        ></span>
                        {{ item.is_active ? t('prompts.activeLabel') : t('prompts.inactiveLabel') }}
                      </span>
                      <n-switch
                        :value="item.is_active"
                        size="small"
                        :disabled="activationDisabled(item)"
                        :aria-label="t('prompts.activationToggle')"
                        @update:value="(value: boolean) => toggleActive(item, value)"
                      />
                    </div>
                  </template>
                  <span class="text-xs">{{ activationHint(item) }}</span>
                </n-tooltip>
              </div>
            </div>

            <div class="mt-4 flex flex-wrap items-center justify-between gap-3 border-t border-black/[0.05] pt-3.5 dark:border-slate-700/60">
              <div class="flex min-w-0 items-center gap-2 text-[12px] text-[#86868b] dark:text-slate-500">
                <n-icon size="13" class="shrink-0"><TimeOutline /></n-icon>
                <span class="shrink-0 tabular-nums">{{ formatDate(item.updated_at || item.created_at) }}</span>
                <template v-if="item.description">
                  <span class="text-[#c7c7cc] dark:text-slate-600" aria-hidden="true">·</span>
                  <span class="truncate italic">{{ item.description }}</span>
                </template>
              </div>

              <div class="flex flex-wrap items-center gap-1">
                <n-button size="small" type="primary" secondary round @click="handleUse(item)">
                  <template #icon><n-icon><PlayOutline /></n-icon></template>
                  {{ t('prompts.fillToChat') }}
                </n-button>
                <span class="mx-1 h-4 w-px bg-black/[0.07] dark:bg-slate-700" aria-hidden="true"></span>
                <n-button
                  size="small"
                  quaternary
                  circle
                  :title="t('prompts.versionHistory')"
                  :aria-label="t('prompts.versionHistory')"
                  @click="openVersionHistory(item.id)"
                >
                  <template #icon><n-icon><TimeOutline /></n-icon></template>
                </n-button>
                <n-button
                  size="small"
                  quaternary
                  circle
                  :title="t('common.edit')"
                  :aria-label="t('common.edit')"
                  @click="handleEdit(item)"
                >
                  <template #icon><n-icon><CreateOutline /></n-icon></template>
                </n-button>
                <n-button
                  size="small"
                  quaternary
                  circle
                  :title="t('common.copy')"
                  :aria-label="t('common.copy')"
                  @click="handleCopy(item)"
                >
                  <template #icon><n-icon><CopyOutline /></n-icon></template>
                </n-button>
                <n-button
                  v-if="!item.is_system"
                  size="small"
                  quaternary
                  circle
                  type="error"
                  :title="t('common.delete')"
                  :aria-label="t('common.delete')"
                  @click="handleDelete(item.id)"
                >
                  <template #icon><n-icon><TrashOutline /></n-icon></template>
                </n-button>
              </div>
            </div>
          </article>
        </div>
      </div>
    </div>

    <!-- 编辑抽屉 -->
    <n-drawer v-model:show="showDrawer" :width="620" placement="right">
      <n-drawer-content :title="editingId ? t('prompts.editTemplate') : t('prompts.addTemplate')" closable>
        <n-form :model="formModel" ref="formRef" :rules="rules" label-placement="top">
          <n-form-item :label="t('prompts.form.name')" path="name">
            <n-input v-model:value="formModel.name" :placeholder="t('prompts.namePlaceholder')" maxlength="50" show-count />
          </n-form-item>
          <n-form-item v-if="!editingId" :label="t('prompts.scopeLabel')">
            <div class="flex flex-col gap-1">
              <n-radio-group v-model:value="formModel.scope">
                <n-space>
                  <n-radio value="organization">{{ t('prompts.scope.organization') }}</n-radio>
                  <n-radio value="personal">{{ t('prompts.scope.personal') }}</n-radio>
                </n-space>
              </n-radio-group>
              <span class="text-xs text-gray-400">{{ t('prompts.scopeHint') }}</span>
            </div>
          </n-form-item>
          <n-form-item :label="t('prompts.form.category')" path="category">
            <n-radio-group v-model:value="formModel.category" name="categoryGroup">
              <n-space>
                <n-radio v-for="cat in categoryOptions" :key="cat.value" :value="cat.value">{{ cat.label }}</n-radio>
              </n-space>
            </n-radio-group>
          </n-form-item>
          <n-form-item :label="t('prompts.form.content')" path="content">
            <n-input
              v-model:value="formModel.content"
              type="textarea"
              :placeholder="t('prompts.contentPlaceholderLong')"
              :autosize="{ minRows: 8, maxRows: 16 }"
              maxlength="5000"
              show-count
            />
          </n-form-item>
          <n-form-item :label="t('prompts.changeNote')" path="change_note" v-if="editingId">
            <n-input v-model:value="formModel.change_note" :placeholder="t('prompts.changeNotePlaceholder')" maxlength="200" show-count />
          </n-form-item>
          <n-form-item :label="t('prompts.form.description')" path="description">
            <n-input v-model:value="formModel.description" :placeholder="t('prompts.form.descriptionPlaceholder')" maxlength="200" show-count />
          </n-form-item>
        </n-form>
        <template #footer>
          <div class="flex gap-3">
            <n-button class="flex-1" @click="showDrawer = false">{{ t('common.cancel') }}</n-button>
            <n-button class="flex-1" type="primary" :loading="submitting" @click="handleSubmit">
              {{ editingId ? t('prompts.save') : t('prompts.createShort') }}
            </n-button>
          </div>
        </template>
      </n-drawer-content>
    </n-drawer>

    <!-- Version History Drawer -->
    <n-drawer v-model:show="showVersionDrawer" :width="520" placement="right">
      <n-drawer-content :title="t('prompts.versionHistory')" closable>
        <n-spin :show="versionsLoading">
          <div v-if="versions.length === 0 && !versionsLoading" class="py-10">
            <n-empty :description="t('prompts.versionEmpty')" />
          </div>
          <div v-else class="space-y-3">
            <div
              v-for="ver in versions"
              :key="ver.id"
              class="rounded-xl border border-black/[0.06] p-4 transition-colors dark:border-slate-700 hover:border-[#0071e3]/30"
              :class="{ 'bg-[#f5f9ff] dark:bg-blue-900/20 border-[#0071e3]/30': ver.version === currentVersion }"
            >
              <div class="flex items-center justify-between mb-2">
                <div class="flex items-center gap-2">
                  <n-tag :type="ver.version === currentVersion ? 'success' : 'default'" size="small" round>
                    v{{ ver.version }}
                  </n-tag>
                  <span v-if="ver.version === currentVersion" class="text-xs text-green-500">{{ t('prompts.currentVersion') }}</span>
                </div>
                <div class="flex gap-1">
                  <n-button
                    v-if="ver.version !== currentVersion"
                    size="tiny"
                    type="primary"
                    ghost
                    @click="restoreVersion(ver)"
                  >
                    {{ t('prompts.rollback') }}
                  </n-button>
                </div>
              </div>
              <p class="text-xs text-gray-500 mb-1">{{ formatDate(ver.created_at) }}</p>
              <p v-if="ver.change_note" class="text-sm text-gray-700 dark:text-gray-300 italic">
                "{{ ver.change_note }}"
              </p>
              <p class="text-xs text-gray-400 mt-1 line-clamp-2">{{ ver.content }}</p>
            </div>
          </div>
        </n-spin>
      </n-drawer-content>
    </n-drawer>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, computed } from 'vue'
import { useRouter } from 'vue-router'
import {
  useDialog,
  NButton,
  NDrawer,
  NDrawerContent,
  NEmpty,
  NForm,
  NFormItem,
  NIcon,
  NInput,
  NRadio,
  NRadioGroup,
  NResult,
  NSelect,
  NSkeleton,
  NSpace,
  NSpin,
  NSwitch,
  NTag,
  NTooltip,
  type SelectOption
} from 'naive-ui'
import { useDedupedMessage } from '@/utils/message'
import { getErrorMessage } from '@/utils/apiError'
import { formatDateTime } from '@/utils/format'
import { useI18n } from 'vue-i18n'
import { AddOutline, TrashOutline, CreateOutline, CopyOutline, SparklesOutline, SearchOutline, DocumentTextOutline, PlayOutline, TimeOutline } from '@vicons/ionicons5'
import { getPrompts, createPrompt, updatePrompt, deletePrompt, seedDefaultPrompts, getPromptVersions, restorePromptVersion, type PromptTemplate, type PromptTemplateVersion } from '@/api/prompt'
import { useUserStore } from '@/stores/user'

const router = useRouter()
const message = useDedupedMessage()
const dialog = useDialog()
const { t, locale } = useI18n()
const userStore = useUserStore()

const loading = ref(false)
const loadError = ref(false)
const loadErrorMsg = ref('')
const submitting = ref(false)
const seeding = ref(false)
const prompts = ref<PromptTemplate[]>([])
const showDrawer = ref(false)
const editingId = ref<number | null>(null)
const activeCategory = ref<string | null>(null)
const searchQuery = ref('')

// Version history state
const showVersionDrawer = ref(false)
const versionsLoading = ref(false)
const versions = ref<PromptTemplateVersion[]>([])
const currentVersion = ref(1)

type EditablePromptScope = 'organization' | 'personal'

const formModel = ref<{
  name: string
  content: string
  description: string
  category: string
  is_active: boolean
  scope: EditablePromptScope
  change_note: string
}>({
  name: '',
  content: '',
  description: '',
  category: 'general',
  is_active: true,
  scope: 'organization',
  change_note: '',
})

// B4（D6）：三层模板的展示/激活权限镜像后端语义（后端仍为最终裁决）。
const scopeLabel = (item: PromptTemplate) => {
  if (item.is_system || item.scope === 'system') return t('prompts.scope.system')
  if (item.scope === 'personal') return t('prompts.scope.personal')
  return t('prompts.scope.organization')
}

const scopeTagType = (item: PromptTemplate) =>
  item.is_system || item.scope === 'system' ? 'info' : item.scope === 'personal' ? 'warning' : 'success'

const activationDisabled = (item: PromptTemplate) => {
  if (item.is_system || item.scope === 'system') return true
  if (item.scope === 'personal') return false
  return !userStore.isAdmin
}

const activationHint = (item: PromptTemplate) => {
  if (item.is_system || item.scope === 'system') return t('prompts.activationSystemReadonly')
  if (item.scope === 'personal') return t('prompts.scopeHint')
  if (!userStore.isAdmin) return t('prompts.activationAdminOnly')
  return t('prompts.scopeHint')
}

const toggleActive = async (item: PromptTemplate, value: boolean) => {
  try {
    await updatePrompt(item.id, { is_active: value })
    item.is_active = value
    message.success(t('prompts.activationSuccess'))
  } catch (error: unknown) {
    message.error(getErrorMessage(error, t('prompts.activationFailed')))
  }
}

// computed：setup 期求值会让切语言后校验消息停留旧语言
//（login/index.vue:266 同范式）；这里用四语齐备的 validation.* 专用键
const rules = computed(() => ({
  name: { required: true, message: t('prompts.validation.name'), trigger: 'blur' },
  content: { required: true, message: t('prompts.validation.content'), trigger: 'blur' },
}))

const categories = computed(() => [
  { label: t('prompts.allCategories'), value: null },
  { label: t('prompts.category.general'), value: 'general' },
  { label: t('prompts.category.rag'), value: 'rag' },
  { label: t('prompts.category.translate'), value: 'translate' },
  { label: t('prompts.category.summary'), value: 'summary' },
  { label: t('prompts.category.code'), value: 'code' },
])

const categoryTabs = computed(() => {
  const base = [
    { label: t('prompts.allCategories'), value: null, count: prompts.value.length },
    { label: t('prompts.category.general'), value: 'general', count: prompts.value.filter(p => p.category === 'general').length },
    { label: 'RAG', value: 'rag', count: prompts.value.filter(p => p.category === 'rag').length },
    { label: t('prompts.category.translate'), value: 'translate', count: prompts.value.filter(p => p.category === 'translate').length },
    { label: t('prompts.category.summary'), value: 'summary', count: prompts.value.filter(p => p.category === 'summary').length },
    { label: t('prompts.category.code'), value: 'code', count: prompts.value.filter(p => p.category === 'code').length },
  ]
  return base.filter(c => c.value === null || c.count > 0 || activeCategory.value === c.value)
})

const categoryOptions = computed(() => categories.value.filter(c => c.value !== null))

const filteredPrompts = computed(() => {
  let result = prompts.value
  if (searchQuery.value.trim()) {
    const query = searchQuery.value.toLowerCase()
    result = result.filter(p => p.name.toLowerCase().includes(query) || p.content.toLowerCase().includes(query))
  }
  if (activeCategory.value) {
    result = result.filter(p => p.category === activeCategory.value)
  }
  return result
})

/** E14/C1 空态分流：有搜索/分类条件时的空列表 = 筛选无命中，而非空库。 */
const hasActiveFilters = computed(
  () => searchQuery.value.trim().length > 0 || activeCategory.value !== null
)

const clearFilters = () => {
  searchQuery.value = ''
  activeCategory.value = null
}

const getCategoryLabel = (category: string) => {
  const map: Record<string, string> = {
    general: t('prompts.category.general'),
    rag: t('prompts.category.rag'),
    translate: t('prompts.category.translate'),
    summary: t('prompts.category.summary'),
    code: t('prompts.category.code'),
  }
  return map[category] || category
}

const formatDate = (dateStr: string) => formatDateTime(dateStr, locale.value)

const loadPrompts = async () => {
  loading.value = true
  try {
    const res = await getPrompts()
    prompts.value = res.data || []
    loadError.value = false
    loadErrorMsg.value = ''
  } catch (error) {
    // E14/D1+D2：加载失败清空旧列表，仅由页内错误态呈现（不再叠加 toast）
    loadError.value = true
    loadErrorMsg.value = getErrorMessage(error, t('prompts.toast.loadFailed'))
    prompts.value = []
  } finally {
    loading.value = false
  }
}

const handleAdd = () => {
  editingId.value = null
  formModel.value = { name: '', content: '', description: '', category: 'general', is_active: true, scope: 'organization', change_note: '' }
  showDrawer.value = true
}

const handleEdit = (item: PromptTemplate) => {
  editingId.value = item.id
  formModel.value = { name: item.name, content: item.content, description: item.description || '', category: item.category, is_active: item.is_active, scope: item.scope === 'personal' ? 'personal' : 'organization', change_note: '' }
  currentVersion.value = item.version || 1
  showDrawer.value = true
}

const handleCopy = (item: PromptTemplate) => {
  formModel.value = { name: item.name + t('prompts.copySuffix'), content: item.content, description: item.description || '', category: item.category, is_active: true, scope: item.scope === 'personal' ? 'personal' : 'organization', change_note: '' }
  editingId.value = null
  showDrawer.value = true
}

// 填入对话输入框 - 跳转到聊天页面并带上提示词
// W2-T7：上限与聊天页（chat/index.vue MAX_PROMPT_LENGTH）对齐 5000——
// 超限在源头即明确报错，不再把词交给聊天页后被静默丢弃（第三轮终检 §2.4）。
// E14/P2：聊天页把提示词填入输入框（B3 后无 systemPrompt 通道），按钮文案
// 如实说明动作，不承诺「应用/生效」；不再携带已无消费方的 promptName 参数。
const MAX_PROMPT_LENGTH = 5000
const handleUse = (item: PromptTemplate) => {
  if (item.content && item.content.length > MAX_PROMPT_LENGTH) {
    message.error(t('chat.promptTooLong', { max: MAX_PROMPT_LENGTH }))
    return
  }
  router.push({ name: 'Chat', query: { prompt: item.content } })
}

const handleSubmit = async () => {
  submitting.value = true
  try {
    if (editingId.value) {
      const payload: Record<string, unknown> = { ...formModel.value }
      await updatePrompt(editingId.value, payload)
      message.success(t('prompts.toast.updateSuccess'))
    } else {
      const { change_note: _change_note, ...createData } = formModel.value
      await createPrompt(createData)
      message.success(t('prompts.toast.createSuccess'))
    }
    showDrawer.value = false
    loadPrompts()
  } catch (error: unknown) {
    // E14/D1：后端 detail 原文优先；axios 英文传输层文案不上屏
    message.error(getErrorMessage(error, t('prompts.toast.saveFailed')))
  } finally {
    submitting.value = false
  }
}

// Version history
const openVersionHistory = async (promptId: number) => {
  versionsLoading.value = true
  showVersionDrawer.value = true
  try {
    const res = await getPromptVersions(promptId)
    versions.value = res.data || []
    // Refresh current version from prompts list
    const current = prompts.value.find(p => p.id === promptId)
    if (current) currentVersion.value = current.version || 1
  } catch (error) {
    message.error(getErrorMessage(error, t('prompts.toast.loadVersionsFailed')))
  } finally {
    versionsLoading.value = false
  }
}

const restoreVersion = async (ver: PromptTemplateVersion) => {
  dialog.warning({
    title: t('prompts.rollbackTitle'),
    content: t('prompts.rollbackConfirm', { version: ver.version }),
    positiveText: t('prompts.rollbackTitle'),
    negativeText: t('common.cancel'),
    onPositiveClick: async () => {
      try {
        await restorePromptVersion(ver.prompt_id, ver.version)
        message.success(t('prompts.rollbackSuccess', { version: ver.version }))
        showVersionDrawer.value = false
        loadPrompts()
      } catch (error) {
        message.error(getErrorMessage(error, t('prompts.toast.restoreFailed')))
      }
    },
  })
}

const handleDelete = (id: number) => {
  dialog.warning({
    title: t('common.confirm'),
    content: t('prompts.confirmDelete'),
    positiveText: t('common.confirm'),
    negativeText: t('common.cancel'),
    onPositiveClick: async () => {
      try {
        await deletePrompt(id)
        message.success(t('prompts.toast.deleteSuccess'))
        loadPrompts()
      } catch (error) {
        message.error(getErrorMessage(error, t('prompts.toast.deleteFailed')))
      }
    },
  })
}

const handleSeed = async () => {
  seeding.value = true
  try {
    await seedDefaultPrompts()
    message.success(t('prompts.toast.seedSuccess'))
    loadPrompts()
  } catch (error) {
    message.error(getErrorMessage(error, t('prompts.toast.seedFailed')))
  } finally {
    seeding.value = false
  }
}

onMounted(() => loadPrompts())
</script>

<style scoped>
.prompt-chip {
  border: 0;
  font: inherit;
  cursor: pointer;
}
.prompt-preview {
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
  white-space: pre-line;
  overflow-wrap: anywhere;
}
.prompts-search :deep(.n-input__input-el) {
  font-size: 14px;
}
@media (max-width: 640px) {
  .prompts-search.n-input,
  .prompts-search :deep(.n-input__input-el) {
    font-size: 16px;
  }
}
</style>
