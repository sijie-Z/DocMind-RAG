<template>
  <div class="conversations-page min-h-full bg-transparent p-5 lg:p-8" data-testid="conversations-page">
    <div class="max-w-4xl mx-auto">
      <!-- 页面头部 -->
      <div class="flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
        <div class="shrink-0">
          <h1 class="text-[28px] leading-tight font-semibold tracking-[-0.02em] text-[#1d1d1f] dark:text-white">
            {{ t('menu.conversations') }}
          </h1>
          <p class="mt-1.5 text-[15px] text-[#6e6e73] dark:text-gray-400">{{ t('conversations.subtitle') }}</p>
        </div>
        <n-button type="primary" data-testid="conversations-new-chat" class="w-full sm:w-auto" @click="startNewChat">
          <template #icon><n-icon><AddOutline /></n-icon></template>
          {{ t('conversations.newChat') }}
        </n-button>
      </div>

      <!-- 搜索与刷新工具条 -->
      <div class="mt-6 flex items-center gap-2">
        <n-input
          v-model:value="searchText"
          :placeholder="t('conversations.searchPlaceholder')"
          clearable
          size="large"
          class="conv-search"
          @clear="loadConversations"
          @keydown.enter="loadConversations"
        >
          <template #prefix><n-icon :size="16" class="text-[#86868b]"><SearchOutline /></n-icon></template>
        </n-input>
        <n-button size="large" secondary :loading="loading" :aria-label="t('common.refresh')" @click="loadConversations" class="conv-refresh">
          <template #icon><n-icon><RefreshOutline /></n-icon></template>
        </n-button>
      </div>

      <!-- 列表主体 -->
      <div class="mt-4">
        <!-- Skeleton loading state -->
        <div
          v-if="loading"
          class="overflow-hidden rounded-2xl border border-black/[0.06] bg-white shadow-[0_1px_2px_rgba(0,0,0,0.03)] dark:border-gray-700 dark:bg-gray-800"
        >
          <div
            v-for="n in 5"
            :key="n"
            class="flex items-center gap-3.5 px-5 py-4"
            :class="n > 1 ? 'border-t border-black/[0.05] dark:border-gray-700/60' : ''"
          >
            <n-skeleton width="38px" height="38px" :sharp="false" />
            <div class="flex-1 space-y-2">
              <n-skeleton text style="width: 42%" />
              <n-skeleton text style="width: 28%" size="small" />
            </div>
            <n-skeleton width="64px" height="28px" />
          </div>
        </div>

        <!-- Error state -->
        <div
          v-else-if="loadError"
          class="flex flex-col items-center justify-center rounded-2xl border border-black/[0.06] bg-white px-6 py-16 text-center shadow-[0_1px_2px_rgba(0,0,0,0.03)] dark:border-gray-700 dark:bg-gray-800"
        >
          <span class="mb-4 flex h-14 w-14 items-center justify-center rounded-2xl bg-red-50 text-red-500 dark:bg-red-900/20 dark:text-red-400">
            <n-icon size="28"><AlertCircleOutline /></n-icon>
          </span>
          <h2 class="text-[17px] font-semibold text-[#1d1d1f] dark:text-white">{{ t('conversations.loadFailedShort') }}</h2>
          <p class="mt-1.5 max-w-md text-sm leading-relaxed text-[#6e6e73] dark:text-gray-400">{{ t('conversations.loadFailed') }}</p>
          <n-button type="primary" class="mt-5" @click="loadConversations">
            <template #icon><n-icon><RefreshOutline /></n-icon></template>
            {{ t('conversations.retry') }}
          </n-button>
        </div>

        <!-- Empty state -->
        <div
          v-else-if="conversations.length === 0"
          class="flex flex-col items-center justify-center rounded-2xl border border-black/[0.06] bg-white px-6 py-16 text-center shadow-[0_1px_2px_rgba(0,0,0,0.03)] dark:border-gray-700 dark:bg-gray-800"
        >
          <span class="mb-4 flex h-14 w-14 items-center justify-center rounded-2xl bg-[#f5f5f7] text-[#6e6e73] dark:bg-gray-700/60 dark:text-gray-300">
            <n-icon size="28"><ChatbubblesOutline /></n-icon>
          </span>
          <h2 class="text-[17px] font-semibold text-[#1d1d1f] dark:text-white">{{ t('conversations.noData') }}</h2>
          <p class="mt-1.5 max-w-md text-sm leading-relaxed text-[#6e6e73] dark:text-gray-400">{{ t('conversations.startNew') }}</p>
          <n-button type="primary" class="mt-5" @click="startNewChat">
            <template #icon><n-icon><AddOutline /></n-icon></template>
            {{ t('conversations.startNewBtn') }}
          </n-button>
        </div>

        <div
          v-else
          class="overflow-hidden rounded-2xl border border-black/[0.06] bg-white shadow-[0_1px_2px_rgba(0,0,0,0.03)] dark:border-gray-700 dark:bg-gray-800"
          data-testid="conversations-list"
        >
          <div
            v-for="(item, index) in conversations"
            :key="item.id"
            class="group conv-row flex items-center justify-between gap-4 px-5 py-4 cursor-pointer transition-colors duration-150 hover:bg-[#fafafc] dark:hover:bg-gray-700/30 focus-visible:bg-[#fafafc] focus-visible:outline-none"
            :class="index > 0 ? 'border-t border-black/[0.05] dark:border-gray-700/60' : ''"
            tabindex="0"
            role="button"
            :aria-label="item.title || t('conversations.untitled')"
            @click="viewConversation(item)"
            @keydown.enter.self="viewConversation(item)"
            @keydown.space.self.prevent="viewConversation(item)"
          >
            <div class="flex items-center gap-3.5 flex-1 min-w-0">
              <div class="w-[38px] h-[38px] rounded-[11px] bg-[#eef6ff] dark:bg-blue-900/30 flex items-center justify-center flex-shrink-0 text-[#0071e3] dark:text-blue-400">
                <n-icon size="19"><ChatbubblesOutline /></n-icon>
              </div>
              <div class="flex-1 min-w-0">
                <h3 class="text-[15px] font-medium text-[#1d1d1f] dark:text-gray-100 truncate">{{ item.title || t('conversations.untitled') }}</h3>
                <p v-if="previewText(item.last_message)" class="mt-0.5 text-[13px] text-[#6e6e73] dark:text-gray-400 truncate">
                  {{ previewText(item.last_message) }}
                </p>
                <div class="mt-1 flex items-center gap-2.5 text-xs text-[#86868b] dark:text-gray-500">
                  <!-- updated_at 可为空串（chat.py:191 `isoformat() if s.updated_at else ""`），
                       dayjs('') → "Invalid Date"——空串/非法值不渲染时间（B31） -->
                  <span v-if="formatDate(item.updated_at)">{{ formatDate(item.updated_at) }}</span>
                  <span v-if="formatDate(item.updated_at)" class="h-1 w-1 rounded-full bg-black/15 dark:bg-gray-600"></span>
                  <span>{{ t('conversations.messages', { count: item.message_count || 0 }, item.message_count || 0) }}</span>
                </div>
              </div>
            </div>

            <div class="flex items-center gap-1.5 conv-actions shrink-0">
              <n-button size="small" secondary @click.stop="viewConversation(item)">{{ t('conversations.continueBtn') }}</n-button>
              <n-button size="small" quaternary circle type="error" @click.stop="deleteItem(item)" :aria-label="t('common.delete')" class="hover:bg-red-50 dark:hover:bg-red-900/20">
                <template #icon><n-icon :size="16"><TrashOutline /></n-icon></template>
              </n-button>
            </div>
          </div>
        </div>
      </div>

      <!-- 分页 -->
      <div v-if="conversations.length > 0" class="mt-6 flex justify-center">
        <n-pagination
          v-model:page="pagination.page"
          v-model:page-size="pagination.pageSize"
          :item-count="pagination.itemCount"
          :page-sizes="[10, 20, 50]"
          show-size-picker
          @update:page="handlePageChange"
          @update:page-size="handlePageSizeChange"
        />
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, reactive } from 'vue'
import { useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import {
  SearchOutline,
  RefreshOutline,
  ChatbubblesOutline,
  TrashOutline,
  AddOutline,
  AlertCircleOutline
} from '@vicons/ionicons5'
import { getConversations, deleteConversation, type ConversationListResponse } from '@/api/conversation'
import { apiUnwrap } from '@/utils/apiUnwrap'
import { parseApiDate } from '@/utils/format'
import {
  useDialog,
  NButton,
  NIcon,
  NInput,
  NPagination,
  NSkeleton
} from 'naive-ui'
import { useDedupedMessage } from '@/utils/message'
import dayjs from 'dayjs'

interface Conversation {
  id: string
  title: string
  created_at: string
  updated_at: string
  message_count: number
  last_message?: string
}

const { t } = useI18n()
const message = useDedupedMessage()
const dialog = useDialog()
const router = useRouter()
const loading = ref(false)
const loadError = ref(false)
const searchText = ref('')
const conversations = ref<Conversation[]>([])

const pagination = reactive({
  page: 1,
  pageSize: 10,
  itemCount: 0
})

const loadConversations = async () => {
  loading.value = true
  try {
    const params = { page: pagination.page, page_size: pagination.pageSize, search: searchText.value }
    const response = await getConversations(params)
    // 宽容解包：真实响应为 {success, data: {data: [...], total, page, page_size}}。
    const page = apiUnwrap<ConversationListResponse | null>(response)
    if (page) {
      // 隐藏只有单条 user 消息的失败/空会话，避免用户点进去看到空白对话
      conversations.value = Array.isArray(page.data)
        ? page.data.filter((c) => (c.message_count ?? 0) >= 2)
        : []
      pagination.itemCount = page.total || 0
    }
    loadError.value = false
  } catch {
    message.error(t('conversations.loadFailedShort'))
    loadError.value = true
  } finally {
    loading.value = false
  }
}

const handlePageChange = (page: number) => {
  pagination.page = page
  loadConversations()
}

const handlePageSizeChange = (pageSize: number) => {
  pagination.pageSize = pageSize
  pagination.page = 1
  loadConversations()
}

const viewConversation = (item: Conversation) => {
  router.push(`/chat?conversation_id=${item.id}`)
}

const startNewChat = () => {
  router.push('/chat')
}

const deleteItem = (item: Conversation) => {
  dialog.warning({
    title: t('common.confirm'),
    content: t('chat.confirmDelete'),
    positiveText: t('common.confirm'),
    negativeText: t('common.cancel'),
    onPositiveClick: async () => {
      try {
        await deleteConversation(item.id)
        message.success(t('conversations.deleteSuccess'))
        loadConversations()
      } catch {
        message.error(t('conversations.deleteFailed'))
      }
    }
  })
}

// updated_at 后端可为空串（chat.py:191）；空串/非法值返回 ''，由模板 v-if 决定不渲染
const formatDate = (date: string) => {
  const parsed = parseApiDate(date)
  return parsed ? dayjs(parsed).format('MM-DD HH:mm') : ''
}

// 列表预览是纯文本摘要：剥掉 Markdown 记号，避免行首出现 ## / ** 等原始标记
const previewText = (text?: string) => {
  if (!text) return ''
  return text
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/[#*`~_]/g, '')
    .replace(/\s+/g, ' ')
    .trim()
}

onMounted(() => {
  loadConversations()
})
</script>

<style scoped>
/* I1 操作排显隐（键盘 / 触屏可达，鼠标行为不回退，同 ChatMessages T11 模式）：
   - 默认隐藏；键盘 :has(:focus-visible) 常显（媒体查询之外，任何设备生效）；
     不用 :focus-within——鼠标点击按钮也会聚焦，移开后操作排会滞留；
   - hover 显隐只在支持 hover 的设备上生效；
   - 无 hover 能力的设备（触屏）常显。 */
.conv-actions {
  opacity: 0;
  transition: opacity 0.2s ease;
}
.conv-actions:has(:focus-visible) {
  opacity: 1;
}
@media (hover: hover) {
  .group:hover .conv-actions {
    opacity: 1;
  }
}
@media (hover: none) {
  .conv-actions {
    opacity: 1;
  }
}

.conv-search :deep(.n-input__border),
.conv-search :deep(.n-input__state-border) {
  border-radius: 12px;
}
.conv-search :deep(.n-input-wrapper) {
  background: #fff;
  border-radius: 12px;
}
.conv-refresh.n-button {
  border-radius: 12px;
}
</style>
