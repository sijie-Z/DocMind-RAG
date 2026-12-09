<template>
  <div class="min-h-screen bg-gray-50 dark:bg-gray-900 p-6">
    <div class="max-w-4xl mx-auto">
      <!-- 头部 -->
      <div class="mb-6">
        <div class="flex items-center justify-between">
          <div>
            <h1 class="text-2xl font-bold text-gray-800 dark:text-white">{{ t('menu.conversations') }}</h1>
            <p class="text-gray-500 dark:text-gray-400 text-sm mt-1">{{ t('conversations.subtitle') }}</p>
          </div>
          <n-button type="primary" @click="startNewChat">
            <template #icon><n-icon><AddOutline /></n-icon></template>
            {{ t('conversations.newChat') }}
          </n-button>
        </div>

        <!-- 搜索 -->
        <div class="mt-4 flex gap-3">
          <n-input v-model:value="searchText" :placeholder="t('conversations.searchPlaceholder')" clearable @clear="loadConversations" @keydown.enter="loadConversations">
            <template #prefix><n-icon><SearchOutline /></n-icon></template>
          </n-input>
          <n-button @click="loadConversations" :loading="loading" :aria-label="t('common.refresh')">
            <template #icon><n-icon><RefreshOutline /></n-icon></template>
          </n-button>
        </div>
      </div>

      <!-- 列表 -->
      <n-spin :show="loading">
        <template #description>
          <span>{{ t('conversations.loading') }}</span>
        </template>

        <!-- Skeleton loading state -->
        <div v-if="loading" class="space-y-2">
          <div v-for="n in 5" :key="n" class="flex items-center justify-between p-4 bg-white dark:bg-gray-800 rounded-lg border border-gray-200 dark:border-gray-700">
            <div class="flex items-center gap-4 flex-1 min-w-0">
              <n-skeleton width="40px" height="40px" circle />
              <div class="flex-1 space-y-2">
                <n-skeleton text width="50%" />
                <n-skeleton text width="30%" />
              </div>
            </div>
            <div class="flex items-center gap-2">
              <n-skeleton width="60px" height="28px" />
              <n-skeleton width="28px" height="28px" />
            </div>
          </div>
        </div>

        <!-- Error state -->
        <div v-if="!loading && loadError" class="py-16 text-center">
          <n-result status="error" :title="t('conversations.loadFailedShort')" :description="t('conversations.loadFailedShort')">
            <template #footer>
              <n-button type="primary" @click="loadConversations">{{ t('conversations.retry') }}</n-button>
            </template>
          </n-result>
        </div>

        <!-- Empty state -->
        <div v-else-if="!loadError && conversations.length === 0 && !loading" class="py-16 text-center">
          <n-empty :description="t('conversations.noData')">
            <template #extra>
              <n-button type="primary" @click="startNewChat">{{ t('conversations.startNewBtn') }}</n-button>
            </template>
          </n-empty>
        </div>

        <div v-else class="space-y-2">
          <div
            v-for="item in conversations"
            :key="item.id"
            class="group flex items-center justify-between p-4 bg-white dark:bg-gray-800 rounded-lg border border-gray-200 dark:border-gray-700 hover:border-blue-300 dark:hover:border-blue-600 cursor-pointer transition-colors"
            @click="viewConversation(item)"
          >
            <div class="flex items-center gap-4 flex-1 min-w-0">
              <div class="w-10 h-10 rounded-lg bg-blue-100 dark:bg-blue-900/30 flex items-center justify-center flex-shrink-0">
                <n-icon size="20" class="text-blue-600 dark:text-blue-400"><ChatbubblesOutline /></n-icon>
              </div>
              <div class="flex-1 min-w-0">
                <h3 class="font-medium text-gray-800 dark:text-gray-100 truncate">{{ item.title || t('conversations.untitled') }}</h3>
                <div class="flex items-center gap-3 text-xs text-gray-400 mt-1">
                  <!-- updated_at 可为空串（chat.py:191 `isoformat() if s.updated_at else ""`），
                       dayjs('') → "Invalid Date"——空串/非法值不渲染时间（B31） -->
                  <span v-if="formatDate(item.updated_at)">{{ formatDate(item.updated_at) }}</span>
                  <span>{{ t('conversations.messages', { count: item.message_count || 0 }, item.message_count || 0) }}</span>
                </div>
              </div>
            </div>

            <div class="flex items-center gap-2 conv-actions">
              <n-button size="small" quaternary @click.stop="viewConversation(item)">{{ t('conversations.continueBtn') }}</n-button>
              <n-button size="small" quaternary type="error" @click.stop="deleteItem(item)" :aria-label="t('common.delete')">
                <template #icon><n-icon><TrashOutline /></n-icon></template>
              </n-button>
            </div>
          </div>
        </div>
      </n-spin>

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
import { SearchOutline, RefreshOutline, ChatbubblesOutline, TrashOutline, AddOutline } from '@vicons/ionicons5'
import { getConversations, deleteConversation, type ConversationListResponse } from '@/api/conversation'
import { apiUnwrap } from '@/utils/apiUnwrap'
import { parseApiDate } from '@/utils/format'
import {
  useDialog,
  NButton,
  NEmpty,
  NIcon,
  NInput,
  NPagination,
  NResult,
  NSkeleton,
  NSpin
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
      conversations.value = Array.isArray(page.data) ? page.data : []
      pagination.itemCount = page.total || 0
    }
    loadError.value = false
  } catch (error) {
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
      } catch (error) {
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
</style>
