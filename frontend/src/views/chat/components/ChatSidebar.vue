<template>
  <aside
    class="chat-sidebar flex-shrink-0 bg-[#fbfbfd] dark:bg-gray-900/80 border-r border-black/[0.06] dark:border-gray-800/60 transition-all duration-300 flex flex-col z-20"
    data-testid="chat-sidebar"
    :inert="inert"
    :aria-hidden="inert ? 'true' : undefined"
    :class="[
      sidebarOpen ? 'w-72 translate-x-0' : 'w-0 -translate-x-full overflow-hidden opacity-0 lg:opacity-100 lg:w-0 lg:translate-x-0'
    ]"
  >
    <!-- Header -->
    <div class="px-3.5 pt-3.5 pb-3 flex items-center gap-1.5 border-b border-black/[0.05] dark:border-gray-800/60">
      <n-button
        block
        size="medium"
        data-testid="chat-new"
        class="chat-new-btn flex-1 !h-9 !rounded-[10px] !bg-[#0071e3] hover:!bg-[#0077ed] !text-white !font-medium !border-none !shadow-none transition-colors duration-200"
        @click="$emit('newConversation')"
      >
        <template #icon><n-icon :size="16"><AddOutline /></n-icon></template>
        {{ t('chat.newChat') }}
      </n-button>
      <n-tooltip trigger="hover">
        <template #trigger>
          <n-button quaternary circle size="small" :aria-label="t('common.refresh')" @click="$emit('refresh')" :loading="isListLoading" class="text-[#6e6e73] hover:text-[#1d1d1f] hover:bg-black/[0.04] dark:hover:bg-gray-800 transition-colors">
            <template #icon><n-icon :size="17"><RefreshOutline /></n-icon></template>
          </n-button>
        </template>
        {{ t('common.refresh') }}
      </n-tooltip>
      <n-button
        quaternary
        circle
        size="small"
        class="chat-sidebar-close ml-0.5 lg:hidden text-[#6e6e73]"
        data-testid="chat-sidebar-close"
        :aria-label="t('chat.closeSidebar')"
        @click="$emit('close')"
      >
        <template #icon><n-icon :size="17"><CloseOutline /></n-icon></template>
      </n-button>
    </div>

    <!-- 会话标题搜索 -->
    <div class="px-3.5 pt-3 pb-1">
      <n-input
        :value="conversationSearch ?? ''"
        clearable
        size="small"
        :placeholder="t('chat.conversationSearch.placeholder')"
        :input-props="{ 'aria-label': t('chat.conversationSearch.placeholder'), 'data-testid': 'chat-conversation-search' } as InputHTMLAttributes"
        class="chat-search-input"
        @update:value="onSearchInput"
        @clear="onSearchClear"
      >
        <template #prefix><n-icon :size="15" class="text-[#86868b]"><SearchOutline /></n-icon></template>
      </n-input>
    </div>

    <!-- 批次八：会话树 / 分支导航入口（无当前会话时禁用） -->
    <div class="px-3.5 pt-2">
      <button
        type="button"
        class="flex w-full items-center justify-center gap-1.5 rounded-[10px] border border-black/[0.07] bg-white px-2 py-2 text-xs font-medium text-[#424245] shadow-[0_1px_2px_rgba(0,0,0,0.03)] transition-colors hover:border-black/[0.12] hover:bg-[#f5f5f7] disabled:cursor-not-allowed disabled:opacity-45 disabled:shadow-none dark:border-gray-700 dark:bg-gray-800/60 dark:text-gray-200 dark:hover:bg-gray-800"
        :disabled="!hasCurrentConversation"
        data-testid="chat-open-session-tree"
        @click="$emit('openSessionTree')"
      >
        <n-icon size="14" class="text-[#6e6e73] dark:text-gray-400"><GitBranchOutline /></n-icon>
        {{ t('chat.sessionTree.open') }}
      </button>
    </div>

    <!-- Conversation list -->
    <div class="flex-1 overflow-y-auto px-2.5 py-2.5 space-y-0.5 scrollbar-thin">
      <!-- Loading skeleton -->
      <div v-if="isListLoading && !convLoadError" class="space-y-1 px-1">
        <div v-for="i in 5" :key="i" class="flex items-center gap-3 px-2 py-2.5 rounded-[12px]">
          <n-skeleton circle size="small" />
          <div class="flex-1 space-y-2">
            <n-skeleton text style="width: 78%" />
            <n-skeleton text style="width: 38%" size="small" />
          </div>
        </div>
      </div>

      <!-- Error state -->
      <div v-else-if="convLoadError" class="text-center py-8 flex flex-col items-center gap-3">
        <n-result status="error" :title="t('chat.loadFailed')" :description="t('chat.loadFailedDesc')" size="small">
          <template #footer>
            <n-button size="small" type="primary" @click="$emit('refresh')">{{ t('chat.retry') }}</n-button>
          </template>
        </n-result>
      </div>

      <!-- Empty state：搜索命中为 0 时如实提示，而非误报「无历史会话」 -->
      <div v-else-if="conversations.length === 0" class="text-center text-[#86868b] dark:text-gray-500 text-[13px] py-12 flex flex-col items-center gap-2">
        <span class="flex h-11 w-11 items-center justify-center rounded-[14px] bg-black/[0.035] dark:bg-gray-800">
          <n-icon size="22" class="opacity-60"><ChatboxOutline /></n-icon>
        </span>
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
        class="group relative flex items-center px-3 py-2.5 rounded-[12px] cursor-pointer transition-colors duration-150 border border-transparent"
        :class="[
          currentConversationId === conv.id
            ? 'bg-[#0071e3]/[0.08] dark:bg-blue-900/25 border-[#0071e3]/10 dark:border-blue-800/30 text-[#1d1d1f] dark:text-slate-100'
            : 'hover:bg-black/[0.035] dark:hover:bg-gray-800/50 text-[#424245] dark:text-gray-300'
        ]"
        @click="$emit('selectConversation', conv)"
      >
        <div
          v-if="currentConversationId === conv.id"
          class="absolute left-0 top-1/2 -translate-y-1/2 w-[3px] h-5 bg-[#0071e3] rounded-full"
        ></div>

        <div class="flex-shrink-0 mr-2.5 flex h-7 w-7 items-center justify-center rounded-[8px]"
          :class="currentConversationId === conv.id ? 'bg-[#0071e3]/10 text-[#0071e3] dark:text-blue-300' : 'text-[#86868b]'"
        >
          <n-icon :size="16">
            <ChatboxEllipsesOutline v-if="currentConversationId === conv.id" />
            <ChatboxOutline v-else />
          </n-icon>
        </div>

        <div class="flex-1 min-w-0">
          <h3
            class="text-[13.5px] truncate leading-tight mb-1"
            :class="currentConversationId === conv.id ? 'font-semibold text-[#1d1d1f] dark:text-white' : 'font-medium'"
          >
            {{ conv.title || t('chat.defaultTitle') }}
          </h3>
          <p class="text-[11px] text-[#86868b] dark:text-gray-500 truncate">
            {{ formatDate(conv.updated_at || conv.created_at) }}
          </p>
        </div>

        <div
          class="absolute right-2 top-1/2 -translate-y-1/2 sidebar-conv-actions"
          v-if="currentConversationId !== conv.id"
        >
          <n-popconfirm @positive-click.stop="$emit('deleteConversation', conv.id)">
            <template #trigger>
              <n-button size="tiny" quaternary circle :aria-label="t('chat.confirmDelete')" class="conv-delete-btn !bg-white dark:!bg-gray-800 border border-black/[0.06] dark:border-gray-700 text-[#86868b] hover:!text-[#d70015] hover:!bg-red-50 dark:hover:!bg-red-900/20 shadow-[0_1px_2px_rgba(0,0,0,0.05)] transition-colors">
                <template #icon><n-icon :size="14"><TrashOutline /></n-icon></template>
              </n-button>
            </template>
            {{ t('chat.confirmDelete') }}
          </n-popconfirm>
        </div>
      </div>
    </div>

    <div class="px-4 py-3 border-t border-black/[0.05] dark:border-gray-800 text-[11px] text-center tracking-wide text-[#86868b] dark:text-gray-600">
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

.chat-sidebar .scrollbar-thin::-webkit-scrollbar { width: 5px; }
.chat-sidebar .scrollbar-thin::-webkit-scrollbar-track { background: transparent; }
.chat-sidebar .scrollbar-thin::-webkit-scrollbar-thumb { background-color: rgba(0, 0, 0, 0.1); border-radius: 20px; }
.chat-sidebar .scrollbar-thin:hover::-webkit-scrollbar-thumb { background-color: rgba(0, 0, 0, 0.18); }

/* 搜索框：白底细边，圆角 10px，和侧栏整体轻量纸面对齐 */
.chat-search-input :deep(.n-input__border),
.chat-search-input :deep(.n-input__state-border) {
  border-radius: 10px;
}
.chat-search-input :deep(.n-input-wrapper) {
  background: #fff;
  border-radius: 10px;
}

/* 新对话按钮键盘焦点：用柔和光晕替代白边双框，仍然清晰可见 */
.chat-new-btn:focus-visible {
  outline: none !important;
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.28) !important;
}

@media (max-width: 1023.98px) {
  .chat-sidebar-close.n-button {
    height: 44px !important;
    width: 44px !important;
  }
}
</style>
