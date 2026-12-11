<template>
  <aside
    class="flex-shrink-0 bg-white/80 dark:bg-gray-900/80 backdrop-blur-xl border-r border-gray-200/50 dark:border-gray-800/50 transition-all duration-300 flex flex-col z-20"
    data-testid="chat-sidebar"
    :inert="inert"
    :aria-hidden="inert ? 'true' : undefined"
    :class="[
      sidebarOpen ? 'w-72 translate-x-0' : 'w-0 -translate-x-full overflow-hidden opacity-0 lg:opacity-100 lg:w-0 lg:translate-x-0'
    ]"
  >
    <!-- Header -->
    <div class="p-4 border-b border-gray-100/50 dark:border-gray-800/50 flex items-center justify-between bg-white/40 dark:bg-gray-900/40 backdrop-blur-md sticky top-0 z-10">
      <n-button
        block
        round
        data-testid="chat-new"
        class="flex-1 mr-2 bg-slate-600 hover:bg-slate-700 text-white border-none shadow-lg shadow-slate-500/20 transition-all duration-300"
        @click="$emit('newConversation')"
      >
        <template #icon><n-icon><AddOutline /></n-icon></template>
        {{ t('chat.newChat') }}
      </n-button>
      <n-tooltip trigger="hover">
        <template #trigger>
          <n-button quaternary circle size="small" :aria-label="t('common.refresh')" @click="$emit('refresh')" :loading="isListLoading" class="hover:bg-gray-100 dark:hover:bg-gray-800 transition-colors">
            <template #icon><n-icon><RefreshOutline /></n-icon></template>
          </n-button>
        </template>
        {{ t('common.refresh') }}
      </n-tooltip>
      <n-button
        quaternary
        circle
        size="small"
        class="chat-sidebar-close ml-1 lg:hidden"
        data-testid="chat-sidebar-close"
        :aria-label="t('chat.closeSidebar')"
        @click="$emit('close')"
      >
        <template #icon><n-icon><CloseOutline /></n-icon></template>
      </n-button>
    </div>

    <!-- 会话标题搜索 -->
    <div class="px-3 pt-3 pb-1">
      <n-input
        :value="conversationSearch ?? ''"
        clearable
        round
        size="small"
        :placeholder="t('chat.conversationSearch.placeholder')"
        :input-props="{ 'aria-label': t('chat.conversationSearch.placeholder'), 'data-testid': 'chat-conversation-search' } as InputHTMLAttributes"
        @update:value="onSearchInput"
        @clear="onSearchClear"
      >
        <template #prefix><n-icon><SearchOutline /></n-icon></template>
      </n-input>
    </div>

    <!-- 批次八：会话树 / 分支导航入口（无当前会话时禁用） -->
    <div class="px-3 pt-2">
      <button
        type="button"
        class="flex w-full items-center justify-center gap-1.5 rounded-lg border border-gray-200 px-2 py-1.5 text-xs text-gray-700 transition-colors hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-50 dark:border-gray-700 dark:text-gray-200 dark:hover:bg-gray-800"
        :disabled="!hasCurrentConversation"
        data-testid="chat-open-session-tree"
        @click="$emit('openSessionTree')"
      >
        <n-icon size="14"><GitBranchOutline /></n-icon>
        {{ t('chat.sessionTree.open') }}
      </button>
    </div>

    <!-- Conversation list -->
    <div class="flex-1 overflow-y-auto p-3 space-y-2 scrollbar-thin">
      <!-- Loading skeleton -->
      <div v-if="isListLoading && !convLoadError" class="space-y-3 px-2">
        <div v-for="i in 5" :key="i" class="flex items-center gap-3 p-3 rounded-xl bg-gray-50/50 dark:bg-gray-800/30">
          <n-skeleton circle size="small" />
          <div class="flex-1 space-y-2">
            <n-skeleton text style="width: 80%" />
            <n-skeleton text style="width: 40%" size="small" />
          </div>
        </div>
      </div>

      <!-- Error state -->
      <div v-else-if="convLoadError" class="text-center py-8 flex flex-col items-center gap-4">
        <n-result status="error" :title="t('chat.loadFailed')" :description="t('chat.loadFailedDesc')" size="small">
          <template #footer>
            <n-button size="small" type="primary" @click="$emit('refresh')">{{ t('chat.retry') }}</n-button>
          </template>
        </n-result>
      </div>

      <!-- Empty state：搜索命中为 0 时如实提示，而非误报「无历史会话」 -->
      <div v-else-if="conversations.length === 0" class="text-center text-gray-400 dark:text-gray-500 text-sm py-8 flex flex-col items-center gap-2">
        <n-icon size="48" class="mb-1 opacity-20"><ChatboxOutline /></n-icon>
        <span>{{ hasSearch ? t('chat.conversationSearch.empty') : t('chat.noHistory') }}</span>
        <n-button
          v-if="hasSearch"
          size="tiny"
          quaternary
          data-testid="chat-conversation-search-clear"
          @click="onSearchClear"
        >{{ t('chat.conversationSearch.clear') }}</n-button>
      </div>

      <div
        v-for="conv in conversations"
        :key="conv.id"
        data-testid="chat-conversation-row"
        :data-conv-id="conv.id"
        class="group relative flex items-center p-3 rounded-xl cursor-pointer transition-all duration-300 border border-transparent"
        :class="[
          currentConversationId === conv.id
            ? 'bg-slate-50 dark:bg-slate-900/20 border-slate-100/50 dark:border-slate-800/30 text-slate-900 dark:text-slate-100 shadow-sm'
            : 'hover:bg-gray-50/80 dark:hover:bg-gray-800/40 text-gray-700 dark:text-gray-300 hover:scale-[1.02]'
        ]"
        @click="$emit('selectConversation', conv)"
      >
        <div
          v-if="currentConversationId === conv.id"
          class="absolute left-0 top-1/2 -translate-y-1/2 w-1 h-6 bg-slate-500 rounded-r-full animate-pulse shadow-[0_0_10px_rgba(37,99,235,0.5)]"
        ></div>

        <div class="flex-shrink-0 mr-3 text-lg opacity-80 transition-transform duration-300 group-hover:scale-110">
          <n-icon v-if="currentConversationId === conv.id" class="text-slate-600 dark:text-slate-400"><ChatboxEllipsesOutline /></n-icon>
          <n-icon v-else class="text-gray-400 group-hover:text-slate-500"><ChatboxOutline /></n-icon>
        </div>

        <div class="flex-1 min-w-0">
          <h3 class="text-sm font-medium truncate leading-tight mb-1.5 transition-colors duration-200">
            {{ conv.title || t('chat.defaultTitle') }}
          </h3>
          <p class="text-xs opacity-60 truncate flex justify-between items-center font-light">
            <span>{{ formatDate(conv.updated_at || conv.created_at) }}</span>
          </p>
        </div>

        <div
          class="absolute right-2 sidebar-conv-actions bg-gradient-to-l from-white via-white to-transparent dark:from-gray-800 dark:via-gray-800 pl-4 py-1"
          v-if="currentConversationId !== conv.id"
        >
          <n-popconfirm @positive-click.stop="$emit('deleteConversation', conv.id)">
            <template #trigger>
              <n-button size="tiny" quaternary circle :aria-label="t('chat.confirmDelete')" class="text-gray-400 hover:text-red-500 hover:bg-red-50 dark:hover:bg-red-900/20 transition-colors">
                <template #icon><n-icon><TrashOutline /></n-icon></template>
              </n-button>
            </template>
            {{ t('chat.confirmDelete') }}
          </n-popconfirm>
        </div>
      </div>
    </div>

    <div class="p-4 border-t border-gray-100 dark:border-gray-800 text-xs text-center text-gray-400 dark:text-gray-600">
      {{ appVersion ? `DocMind v${appVersion}` : 'DocMind' }}
    </div>
  </aside>
</template>

<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import { computed, type InputHTMLAttributes } from 'vue'
import type { Conversation } from '@/api/conversation'
import { format } from 'date-fns'
import { parseApiDate } from '@/utils/format'
import { useAppVersion } from '@/composables/useAppVersion'
import {
  AddOutline, RefreshOutline, ChatboxOutline, ChatboxEllipsesOutline, TrashOutline, CloseOutline, SearchOutline, GitBranchOutline
} from '@vicons/ionicons5'
import {
  NButton,
  NIcon,
  NInput,
  NPopconfirm,
  NResult,
  NSkeleton,
  NTooltip
} from 'naive-ui'

const { t } = useI18n()

// ISS-2 数字对账：侧栏版本动态读取（后端 APP_VERSION 唯一真源，经 /health）
const appVersion = useAppVersion()

// 既有测试与调用方可能不传该 prop（旧签名兼容），在模板里统一按空串处理。
const props = defineProps<{
  sidebarOpen: boolean
  conversations: Conversation[]
  isListLoading: boolean
  convLoadError: boolean
  currentConversationId: string | number | undefined
  conversationSearch?: string
  /** 批次八：是否有当前会话（决定「会话树」入口是否可用） */
  hasCurrentConversation?: boolean
  /** 关闭（或移动端抽屉未打开）时整体移出 tab 序与可访问性树 */
  inert?: boolean
}>()
const hasSearch = computed(() => !!props.conversationSearch?.trim())

const emit = defineEmits<{
  newConversation: []
  refresh: []
  selectConversation: [conv: Conversation]
  deleteConversation: [id: string]
  close: []
  searchChange: [value: string]
  searchClear: []
  openSessionTree: []
}>()

const onSearchInput = (value: string) => emit('searchChange', value)
const onSearchClear = () => emit('searchClear')

const formatDate = (dateStr: string) => {
  if (!dateStr) return ''
  const parsed = parseApiDate(dateStr)
  return parsed ? format(parsed, 'MM-dd HH:mm') : dateStr
}
</script>

<style scoped>
/* I1 删除入口显隐（键盘 / 触屏可达，鼠标行为不回退，同 ChatMessages T11 模式）：
   - 默认隐藏；键盘 :has(:focus-visible) 常显（媒体查询之外，任何设备生效）；
     不用 :focus-within——鼠标点击按钮也会聚焦，移开后操作排会滞留；
   - hover 显隐只在支持 hover 的设备上生效；
   - 无 hover 能力的设备（触屏）常显。 */
.sidebar-conv-actions {
  opacity: 0;
  transition: opacity 0.2s ease;
}
.sidebar-conv-actions:has(:focus-visible) {
  opacity: 1;
}
@media (hover: hover) {
  .group:hover .sidebar-conv-actions {
    opacity: 1;
  }
}
@media (hover: none) {
  .sidebar-conv-actions {
    opacity: 1;
  }
}

@media (max-width: 1023.98px) {
  .chat-sidebar-close.n-button {
    height: 44px !important;
    width: 44px !important;
  }
}
</style>
