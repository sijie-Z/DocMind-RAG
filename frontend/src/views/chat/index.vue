<template>
  <DocumentPreviewModal
    v-model:show="showPreviewModal"
    :loading="previewLoading"
    :doc="previewDoc"
    :content="previewContent"
    :text-provenance="previewProvenance"
    :truncated="previewTruncated"
    :focus-text="previewFocusText"
    :page-number="previewPageNumber"
    :anchor-bboxes="previewAnchorBboxes"
    :section-path="previewSectionPath"
    :pdf-page-image="previewPdfImage"
    :pdf-loading="previewPdfLoading"
    :pdf-error="previewPdfError"
    :download-loading="downloadLoading"
    :download-error="downloadError"
    @download="handleDownload"
    @open-in-page="handleOpenInPage"
    @change-page="handlePreviewPageChange"
  />

  <SharePanel
    v-model:show="sharePanelOpen"
    :conversation-id="String(currentConversationId || '')"
  />

  <SessionTreePanel
    v-model:show="sessionTreeOpen"
    :session-id="String(currentConversationId || '')"
    @select="handleSelectBranch"
  />

  <div class="flex h-full w-full bg-transparent overflow-hidden transition-colors duration-300" data-testid="chat-page">
    <!-- Mobile overlay for sidebar -->
    <div
      v-if="sidebarOpen && windowWidth < 1024"
      class="fixed inset-0 z-10 bg-black/40 lg:hidden"
      @click="toggleSidebar"
    />

    <input
      type="file"
      id="global-chat-file-input"
      style="display: none;"
      @change="handleFileUpload"
      accept=".pdf,.docx,.txt,.md"
    />

    <ChatSidebar
      ref="sidebarRef"
      :sidebarOpen="sidebarOpen"
      :inert="sidebarInert"
      :conversations="conversations"
      :isListLoading="isListLoading"
      :convLoadError="convLoadError"
      :currentConversationId="currentConversationId"
      :conversationSearch="conversationSearch"
      :hasCurrentConversation="!!currentConversationId"
      @newConversation="newConversation"
      @refresh="onConversationRefresh"
      @selectConversation="handleSelectConversation"
      @deleteConversation="handleDeleteConversation"
      @close="closeSidebar"
      @openSessionTree="sessionTreeOpen = true"
      @searchChange="onConversationSearchChange"
      @searchClear="onConversationSearchClear"
    />

    <main
      class="flex-1 flex flex-col h-full relative min-w-0"
      @dragover.prevent="onDragOver"
      @dragenter.prevent="onDragEnter"
      @dragleave.prevent="onDragLeave"
      @drop.prevent="onDrop"
    >
      <ChatHeader
        :sidebarOpen="sidebarOpen"
        :title="chatStore.currentConversation?.title"
        :hasConversation="!!currentConversationId"
        :isBoundMode="isBoundMode"
        :debugEnabled="debugEnabled"
        :knowledgeBases="knowledgeBases"
        v-model:selectedKnowledgeBaseId="selectedKnowledgeBaseId"
        @toggleSidebar="toggleSidebar"
        @clearChat="clearChat"
        @unbind="handleUnbind"
        @exportChat="handleExportChat"
        @share="sharePanelOpen = true"
        @toggleDebug="toggleDebug"
      />

      <!-- Mobile back-to-conversations button -->
      <div
        v-if="sidebarOpen && windowWidth < 1024"
        class="fixed left-72 top-20 z-20 md:hidden"
      >
        <n-button size="tiny" quaternary @click="toggleSidebar" class="bg-white/90 dark:bg-gray-800/90 shadow-sm rounded-lg">
          <template #icon><n-icon><ArrowBackOutline /></n-icon></template>
          {{ t('chat.backToConversations') }}
        </n-button>
      </div>

      <ChatMessages
        ref="chatMessagesRef"
        :messages="messages"
        :isLoading="isLoading"
        :isLoadingHistory="isLoadingHistory"
        :hasMoreHistory="hasMoreHistory"
        :isLoadingOlder="isLoadingOlder"
        :showBackToBottom="showBackToBottom"
        :userAvatar="userStore.userInfo?.avatar"
        :suggestions="suggestions"
        @scroll="handleScroll"
        @scrollToBottom="scrollToBottom"
        @useSuggestion="useSuggestion"
        @feedback="handleFeedback"
        @copy="copyText"
        @regenerate="handleRegenerate"
        @openSource="handleOpenSource"
        @loadOlder="loadOlderMessages"
      />

      <!-- Retrieval Debug Panel -->
      <DebugPanel
        v-if="debugData"
        :debug-data="debugData"
        @close="debugData = null"
      />

      <!-- Error recovery banner for message loading -->
      <div v-if="msgLoadError" class="flex items-center justify-center gap-3 py-3 px-4 mx-4 bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800/40 rounded-lg">
        <n-icon size="18" class="text-red-500"><AlertCircleOutline /></n-icon>
        <span class="text-sm text-red-600 dark:text-red-400">{{ t('chat.msgLoadFailed') }}</span>
        <n-button size="tiny" type="error" ghost @click="msgLoadError = false; loadConversation(String(currentConversationId!))">{{ t('chat.retry') }}</n-button>
      </div>

      <!-- Drag-and-drop overlay -->
      <transition name="fade">
        <div
          v-if="isDragging"
          class="absolute inset-0 z-50 flex items-center justify-center bg-blue-500/10 dark:bg-blue-400/10 backdrop-blur-sm border-2 border-dashed border-blue-400 dark:border-blue-500 rounded-lg pointer-events-none"
        >
          <div class="flex flex-col items-center gap-3">
            <n-icon size="48" class="text-blue-500 dark:text-blue-400">
              <CloudUploadOutline />
            </n-icon>
            <span class="text-lg font-semibold text-blue-600 dark:text-blue-400">{{ t('chat.dropFiles') }}</span>
          </div>
        </div>
      </transition>

      <!-- Persistent send/stream error (stable E2E hook; not a transient toast) -->
      <div
        v-if="chatError"
        data-testid="chat-error"
        :data-error-code="chatErrorCode"
        role="alert"
        class="mx-4 mb-2 flex items-center justify-between gap-3 rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700 dark:border-red-800/40 dark:bg-red-900/20 dark:text-red-400"
      >
        <span class="min-w-0 break-words">{{ chatError }}</span>
        <n-button size="tiny" quaternary data-testid="chat-error-dismiss" @click="clearChatError">
          {{ t('common.close') }}
        </n-button>
      </div>

      <ChatInput
        v-model:inputMessage="inputMessage"
        v-model:strictMode="strictMode"
        v-model:privacyMode="privacyMode"
        v-model:useSSE="useSSE"
        v-model:useStream="useStream"
        :isLoading="isLoading"
        :showStopButton="stopButtonVisible"
        :attachedFiles="attachedFiles"
        :attachedFileIds="attachedFileIds"
        :connectionStatus="effectiveConnectionStatus"
        :connectionStatusText="getConnectionStatusText(effectiveConnectionStatus)"
        :orgPrivacyAllowed="orgPrivacyAllowed"
        @send="handleSend"
        @stopGeneration="stopGeneration"
        @triggerFileUpload="triggerFileUpload"
        @removeAttachment="removeAttachment"
        @openAgentWorkbench="openAgentWorkbench"
      />

      <!-- Back to bottom button：固定在聊天主区（不随消息滚动；位于输入区上方） -->
      <transition name="fade">
        <div v-if="showBackToBottom" class="absolute bottom-[10.75rem] left-1/2 -translate-x-1/2 z-20">
          <n-button
            round
            size="small"
            class="chat-back-bottom bg-white/95 dark:bg-gray-800/95 backdrop-blur-md border border-black/[0.08] dark:border-gray-700 text-[#1d1d1f] dark:text-gray-100 shadow-[0_4px_16px_rgba(0,0,0,0.10)]"
            @click="scrollToBottom('smooth', true)"
          >
            <template #icon><n-icon size="15"><ArrowDownOutline /></n-icon></template>
            {{ t('chat.backToBottom') }}
          </n-button>
        </div>
      </transition>
    </main>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onBeforeUnmount, watch, nextTick } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { useChatStore } from '@/stores/chat'
import { useUserStore } from '@/stores/user'
import { useAgentStore } from '@/stores/agent'
import { useDedupedMessage } from '@/utils/message'
import { useConfirmDangerousAction } from '@/utils/confirm'
import { CloudUploadOutline, AlertCircleOutline, ArrowBackOutline, ArrowDownOutline } from '@vicons/ionicons5'
import { getConversationMessages, clearConversationMessages } from '@/api/chat'
import { getOrganizationSettings } from '@/api/organization'
import { listKnowledgeBases, type KnowledgeBaseEntity } from '@/api/knowledgeBases'
import type { Conversation } from '@/api/conversation'
import { getDocumentDetail, getDocumentContent, getDocumentChunk, getDocumentDownloadUrl } from '@/api/knowledge'
import type { DocumentContent, DocumentDetail, DocumentDownloadUrl, DocumentChunkPreview } from '@/api/knowledge'
import { getDocumentPageImage, type DocumentPageImage } from '@/api/documentPreview'
import { sessionsApi, type BranchContextData } from '@/api/sessions'
import type { AnchorBBox, ChatMessage, KnowledgeSource } from '@/types/chat'
import { getToken } from '@/utils/auth'
import { apiUnwrap } from '@/utils/apiUnwrap'

import { ChatSidebar, ChatMessages, ChatInput, ChatHeader, DocumentPreviewModal, DebugPanel, SharePanel, SessionTreePanel } from './components'
import { citationRank } from './utils/citations'
import { parseTrustedDownloadUrl } from './utils/downloadUrl'
import { useChatAttachments, useChatMessages, useChatSessions, useChatConnection, useChatSend } from './composables'
import { NButton, NIcon } from 'naive-ui'

const message = useDedupedMessage()
const { t } = useI18n()
const confirmDangerousAction = useConfirmDangerousAction()
const route = useRoute()
const router = useRouter()
const chatStore = useChatStore()
const userStore = useUserStore()
const agentStore = useAgentStore()

// 复合异步 owner：页面 generation + #549 同步 identityEpoch；卸载另使旧页面永久失效。
let conversationGeneration = 0
let conversationViewActive = true
const getConversationOwner = () => `${agentStore.identityEpoch}:${conversationGeneration}`
const routeConversationId = () => {
  const id = route.query.conversation_id
  return typeof id === 'string' ? id : ''
}
const ownsConversationOwner = (owner: string, expectedRouteId?: string) => (
  conversationViewActive
  && owner === getConversationOwner()
  && (expectedRouteId === undefined || routeConversationId() === expectedRouteId)
)
onBeforeUnmount(() => {
  conversationViewActive = false
  conversationGeneration += 1
  resetDownloadState()
  window.removeEventListener('keydown', handleSidebarKeydown, true)
  window.removeEventListener('resize', checkScreenSize)
  window.removeEventListener('resize', handleWindowResize)
})

const chatMessagesRef = ref()
const sharePanelOpen = ref(false)
// 批次八：会话树面板（从侧栏入口打开；点击分支原位切换，不 fork）
const sessionTreeOpen = ref(false)
const msgLoadError = ref(false)
const windowWidth = ref(window.innerWidth)
const handleWindowResize = () => { windowWidth.value = window.innerWidth }

// W2-T7：提示词「应用」内容上限（与 prompts/index.vue 表单 maxlength 对齐；
// 改一处必须同步另一处，chatPromptApply.test.ts 钉住边界）。
// E14/P2：B3 已删除 activeSystemPrompt 发送通道——本页不再有「当前模板」
// 状态与头部徽标（旧常驻标识宣称「已生效」与实际不符，已随死通道一并移除）。
const MAX_PROMPT_LENGTH = 5000

const {
  messages, chatContainer, showBackToBottom,
  handleScroll: baseHandleScroll, scrollToBottom: baseScrollToBottom,
  handleFeedback, copyText
} = useChatMessages()

// ChatMessages 内部持滚动容器：通过 defineExpose 暴露后回填到 composable，
// 否则 handleScroll/scrollToBottom 一直对 null 操作（自动跟随/回到底部失效）。
watch(
  chatMessagesRef,
  (comp) => {
    chatContainer.value = (comp as { scrollEl?: HTMLElement } | null)?.scrollEl ?? undefined
  },
  { immediate: true, flush: 'post' },
)

const {
  attachedFiles, attachedFileIds,
  triggerFileUpload, handleFileUpload: baseHandleFileUpload, removeAttachment
} = useChatAttachments()

const {
  conversations, isListLoading, sidebarOpen, currentConversationId,
  conversationSearch, setConversationSearch,
  fetchConversations, handleDeleteConversation, convLoadError
} = useChatSessions(getConversationOwner)

const onConversationSearchChange = (value: string) => setConversationSearch(value)
const onConversationSearchClear = () => setConversationSearch('', { immediate: true })
// n-button 的 click 事件不能直接透传给 fetchConversations（会被当成 search 字符串）。
const onConversationRefresh = () => fetchConversations()

const sidebarRef = ref<InstanceType<typeof ChatSidebar> | null>(null)
// 收起时无论桌面/移动端都把会话列表移出 tab 序（视觉上已不可见）。
const sidebarInert = computed(() => !sidebarOpen.value)
const chatSidebarToggleSelector = '[data-testid="chat-sidebar-toggle"]'
const sidebarRoot = () => (sidebarRef.value as unknown as { $el?: HTMLElement } | null)?.$el

// 移动端会话抽屉：打开时把焦点送进去，关闭时还给顶栏开关（键盘用户不丢位置）。
const focusSidebarFirstItem = () => {
  sidebarRoot()?.querySelector<HTMLElement>('button:not([disabled])')?.focus()
}
const focusSidebarToggle = () => {
  document.querySelector<HTMLElement>(chatSidebarToggleSelector)?.focus()
}
const closeSidebar = () => {
  if (sidebarOpen.value) sidebarOpen.value = false
}
watch(sidebarOpen, (open) => {
  if (windowWidth.value >= 1024) return
  nextTick(open ? focusSidebarFirstItem : focusSidebarToggle)
})
// capture 阶段接管：抽屉内 Tab 循环、Escape 关闭；桌面端不干预。
const handleSidebarKeydown = (event: KeyboardEvent) => {
  if (!sidebarOpen.value || windowWidth.value >= 1024) return
  if (event.key === 'Escape') {
    event.preventDefault()
    closeSidebar()
    nextTick(focusSidebarToggle)
    return
  }
  if (event.key !== 'Tab') return
  const root = sidebarRoot()
  if (!root) return
  const focusables = Array.from(root.querySelectorAll<HTMLElement>(
    'button:not([disabled]), [href], input:not([disabled]), [tabindex]:not([tabindex="-1"])',
  )).filter((el) => el.getClientRects().length > 0)
  if (focusables.length === 0) return
  const first = focusables[0]
  const last = focusables[focusables.length - 1]
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault()
    last.focus()
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault()
    first.focus()
  }
}

const advanceConversationGeneration = () => {
  conversationGeneration += 1
  // 过期下载结果不得写回，但本视图 loading/error 必须随 generation 一同收敛。
  resetDownloadState()
  // 路由代次变化时，旧列表响应必须丢弃；仅在确有在途请求时补最新请求。
  if (isListLoading.value) void fetchConversations()
  return getConversationOwner()
}

const {
  sseStatus, useSSE, useStream, isLoading, isRetrieving,
  effectiveConnectionStatus, connectWebSocket, disconnectWebSocket
} = useChatConnection(messages, baseScrollToBottom, fetchConversations, getConversationOwner)

// 传输切换的 watcher 放在 useChatSend 之后（需要 stopGeneration 收尾在途生成）。

// E7：历史加载态与生成态分离 —— 切会话拉历史不再复用 isLoading（修前会误现
// 「停止生成」按钮、生成 loading 与流式光标）。停止生成统一走 useChatSend 版本
// （中止 SSE + 冲刷 E3 节流帧 + 落「已停止」标记）；useChatConnection 的旧停止
// 只发 WS stop，SSE 模式下无法中止传输。
const isLoadingHistory = ref(false)
// 批次七十七：历史 keyset 分页（默认最近 200 条）；向上加载更早消息。
const hasMoreHistory = ref(false)
const nextBeforeSeq = ref<number | null>(null)
const isLoadingOlder = ref(false)

const debugEnabled = ref(false)
const debugData = ref<import('@/types/chat').RetrievalDebugData | null>(null)

// B4（D5）：组织隐私策略。默认允许（保持既有 privacyMode 默认 True 的行为）；
// 组织显式禁用时置灰开关并给出「组织策略」说明。后端在检索/生成链路仍会强制
// 关闭（不信任客户端），前端灰化只负责如实呈现策略来源。
const orgPrivacyAllowed = ref(true)

const loadOrgPrivacyPolicy = async () => {
  const orgId = userStore.currentOrgId
  if (!orgId) {
    orgPrivacyAllowed.value = true
    return
  }
  try {
    const res = await getOrganizationSettings(orgId)
    const entry = res.data?.settings?.allow_privacy_mode
    orgPrivacyAllowed.value = entry ? entry.value !== false : true
  } catch {
    // 读取失败不阻塞聊天：保持既有默认；服务端仍按组织策略强制。
    orgPrivacyAllowed.value = true
  }
}

const toggleDebug = () => {
  debugEnabled.value = !debugEnabled.value
  if (!debugEnabled.value) debugData.value = null
}

const knowledgeBases = ref<KnowledgeBaseEntity[]>([])
const selectedKnowledgeBaseId = ref<string | null>(null)
let kbLoadSeq = 0
const loadKnowledgeBaseOptions = async () => {
  const seq = ++kbLoadSeq
  const expectedOrgId = userStore.currentOrgId
  const expectedEpoch = agentStore.identityEpoch
  if (!userStore.isLoggedIn || !expectedOrgId) {
    knowledgeBases.value = []
    selectedKnowledgeBaseId.value = null
    return
  }
  try {
    const res = await listKnowledgeBases({ silent: true, pageSize: 100 })
    if (
      seq !== kbLoadSeq ||
      !conversationViewActive ||
      userStore.currentOrgId !== expectedOrgId ||
      agentStore.identityEpoch !== expectedEpoch
    ) {
      return
    }
    const list = Array.isArray(res?.data) ? res.data : []
    knowledgeBases.value = list
    if (
      selectedKnowledgeBaseId.value &&
      !list.some((kb) => kb.id === selectedKnowledgeBaseId.value)
    ) {
      selectedKnowledgeBaseId.value = null
    }
  } catch {
    if (
      seq !== kbLoadSeq ||
      !conversationViewActive ||
      agentStore.identityEpoch !== expectedEpoch
    ) {
      return
    }
    knowledgeBases.value = []
    selectedKnowledgeBaseId.value = null
  }
}

const {
  inputMessage, strictMode, privacyMode, handleSend: baseHandleSend, regenerateMessage,
  chatError, chatErrorCode, clearChatError, resetSendState, stopGeneration, stopButtonVisible
} = useChatSend(
  messages, attachedFiles, attachedFileIds,
  baseScrollToBottom, fetchConversations,
  isLoading, isRetrieving, sseStatus, useSSE, useStream, debugEnabled, debugData,
  getConversationOwner, selectedKnowledgeBaseId,
)

// 传输方式切换立即生效：切到 WS 立刻建连（修复旧实现切过去后仍无 socket，
// 首条消息才暴露未连接）；切回 SSE 释放 WS 并把状态归位到「就绪」。
// 挂载期的传输选择由 onMounted 末尾统一建连（此时 store/路由已对齐）；
// 该开关只响应用户在页面就绪后的主动切换，避免拿到挂载前的陈旧会话 id。
let transportSwitchReady = false
watch(useSSE, (sse) => {
  if (!transportSwitchReady) return
  // 在途生成先按「停止」收尾：直接关 socket 会让 WS 流永远等不到终态，
  // isLoading 挂起，UI 停不下来。
  if (isLoading.value) stopGeneration()
  if (sse) {
    disconnectWebSocket()
    sseStatus.value = 'idle'
  } else {
    void connectWebSocket()
  }
})

// issue #508（方案 B）：深度分析（Agent/PER）只在 /agent 工作台提供（审批/计划
// 审批/取消/回放 UI 完整）。Chat 的深度分析入口改为导航——不再以
// useAgent=true 发到 /chat/stream（后端对旧客户端显式返回
// DEEP_ANALYSIS_MOVED_TO_AGENT）。当前输入经 ?prompt= 带过去，URL 至少不丢
// 用户已输入的意图；Agent 页消费该参数另开跟进（本 issue 白名单不含 agent 页）。
const openAgentWorkbench = () => {
  const prompt = inputMessage.value.trim()
  message.info(t('chat.deepAnalysisMoved'))
  router.push({ path: '/agent', query: prompt ? { prompt } : undefined })
}

// B4（D5）：组织策略禁用隐私模式时，强制关闭并持续跟随组织切换。
watch(orgPrivacyAllowed, (allowed) => {
  if (!allowed) privacyMode.value = false
})
watch(
  () => userStore.currentOrgId,
  () => {
    knowledgeBases.value = []
    selectedKnowledgeBaseId.value = null
    void loadOrgPrivacyPolicy()
    void loadKnowledgeBaseOptions()
  },
)

const handleScroll = baseHandleScroll
const scrollToBottom = baseScrollToBottom

const handleFileUpload = async (event: Event) => {
  await baseHandleFileUpload(event)
}

// E7：历史加载期间不接受发送——旧实现靠 isLoading 挡住，状态分离后需显式守卫，
// 否则历史回填会覆盖刚发出的消息。
const handleSend = async () => {
  if (isLoadingHistory.value) return
  await baseHandleSend()
}

// Feature 1: Regenerate last assistant response（原地替换契约，见 useChatSend）
const handleRegenerate = (assistantMsg: ChatMessage) => {
  // 与 handleSend 同口径：历史加载期间禁止重生成，避免终止事件把
  // currentConversation 改回旧会话。
  if (isLoadingHistory.value) return
  void regenerateMessage(assistantMsg)
}

// Feature 2: Drag-and-drop file upload
const isDragging = ref(false)
let dragCounter = 0

const onDragOver = (e: DragEvent) => {
  e.preventDefault()
  if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy'
}

const onDragEnter = (e: DragEvent) => {
  e.preventDefault()
  dragCounter++
  if (e.dataTransfer?.types?.includes('Files')) {
    isDragging.value = true
  }
}

const onDragLeave = (e: DragEvent) => {
  e.preventDefault()
  dragCounter--
  if (dragCounter <= 0) {
    dragCounter = 0
    isDragging.value = false
  }
}

const onDrop = async (e: DragEvent) => {
  isDragging.value = false
  dragCounter = 0
  if (!e.dataTransfer?.files?.length) return
  // Create a synthetic input event to reuse existing file upload logic
  const dt = e.dataTransfer
  const input = document.getElementById('global-chat-file-input') as HTMLInputElement | null
  if (input) {
    // Use DataTransfer to set files on the hidden input
    const dataTransfer = new DataTransfer()
    for (let i = 0; i < dt.files.length; i++) {
      dataTransfer.items.add(dt.files[i])
    }
    input.files = dataTransfer.files
    input.dispatchEvent(new Event('change', { bubbles: true }))
    // Reset input so same file can be selected again
    input.value = ''
  }
}

// Feature 4: Export chat as markdown
const handleExportChat = () => {
  if (messages.value.length === 0) return
  let md = `# ${chatStore.currentConversation?.title || t('chat.exportTitle')}\n\n`
  md += `> ${t('chat.exportTitle')} ${new Date().toLocaleString()}\n\n---\n\n`
  for (const msg of messages.value) {
    const role = msg.messageType === 'user' ? t('chat.roleUser') : t('chat.roleAssistant')
    md += `### ${role}\n\n${msg.content}\n\n`
    if (msg.sources && msg.sources.length > 0) {
      md += '**来源：**\n\n'
      msg.sources.forEach((s, i) => {
        const rank = citationRank(s, i)
        // issue #185：导出与来源卡片同一诚实口径——有重排绝对分写「重排分」，
        // 否则只写排序序位；不再输出构造性的「相关度 %」。
        const scoreText = typeof s.relevanceScore === 'number' && s.rank != null
          ? t('chat.rerankScore', { score: s.relevanceScore.toFixed(2) })
          : t('chat.rankPosition', { rank })
        md += `- [${rank}] ${s.filename || t('chat.sourceDoc')} (${scoreText})\n`
      })
      md += '\n'
    }
    md += '---\n\n'
  }
  const blob = new Blob([md], { type: 'text/markdown;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `${chatStore.currentConversation?.title || t('chat.exportTitle')}-${Date.now()}.md`
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  URL.revokeObjectURL(url)
}

const suggestions = computed(() => [
  { title: t('chat.suggestions.summarize'), desc: t('chat.suggestions.summarizeDesc') },
  { title: t('chat.suggestions.contract'), desc: t('chat.suggestions.contractDesc') },
  { title: t('chat.suggestions.compare'), desc: t('chat.suggestions.compareDesc') },
  { title: t('chat.suggestions.policy'), desc: t('chat.suggestions.policyDesc') }
])

const useSuggestion = (s: { title: string; desc: string }) => { inputMessage.value = s.title + '，' + s.desc }

const isBoundMode = computed(() => {
  return (chatStore.currentConversation?.settings?.bound_document_ids?.length ?? 0) > 0
})

const handleUnbind = async () => {
  try {
    await chatStore.unbindDocuments()
    message.success(t('chat.unbindSuccess'))
  } catch {
    message.error(t('chat.unbindFailed'))
  }
}

const checkScreenSize = () => {
  // <1024 收起会话列表，把宽度留给对话主区（768 下全局导航 + 会话列表
  // 会同时展开，主区只剩 ~224px）。
  sidebarOpen.value = window.innerWidth >= 1024
}

const toggleSidebar = () => { sidebarOpen.value = !sidebarOpen.value }

const resetConversationView = (reconnect = false) => {
  advanceConversationGeneration()
  resetSendState()
  messages.value = []
  hasMoreHistory.value = false
  nextBeforeSeq.value = null
  isLoadingOlder.value = false
  isLoadingHistory.value = false
  msgLoadError.value = false
  chatStore.setCurrentConversation(null)
  // WS 后端在 body 无 ID 时会回退到连接 URL 的旧 ID；空白态必须重建连接。
  if (reconnect && !useSSE.value) {
    disconnectWebSocket()
    void connectWebSocket()
  }
}

const resetConversationForIdentity = () => {
  // 不推进页面 generation：身份失效由同一 owner 中的 identityEpoch 独立判别。
  const hadPendingDownload = downloadLoading.value
  kbLoadSeq += 1
  knowledgeBases.value = []
  selectedKnowledgeBaseId.value = null
  resetSendState()
  resetDownloadState()
  messages.value = []
  hasMoreHistory.value = false
  nextBeforeSeq.value = null
  isLoadingOlder.value = false
  conversations.value = []
  attachedFiles.value = []
  isLoadingHistory.value = false
  msgLoadError.value = false
  convLoadError.value = false
  chatStore.setCurrentConversation(null)
  disconnectWebSocket()
  const owner = getConversationOwner()
  // #549 在 login 提交 B userInfo 前先递增 epoch；B 请求等身份提交完成后再发。
  void nextTick(() => {
    if (!ownsConversationOwner(owner)) return
    if (!userStore.isLoggedIn) {
      // 认证失败的 pending 下载由当前身份重置如实收口，旧 Promise 本身不得写回。
      if (hadPendingDownload) downloadError.value = t('chat.downloadFailed')
      return
    }
    if (!useSSE.value) void connectWebSocket()
    void loadKnowledgeBaseOptions()
    void fetchConversations()
  })
}
watch(() => agentStore.identityEpoch, resetConversationForIdentity, { flush: 'sync' })

const newConversation = () => {
  // 有 query 时由 watcher 统一重置；无 query 不会触发 watcher，需在此处理。
  if (!route.query.conversation_id) resetConversationView(true)
  attachedFiles.value = []
  router.push({ query: {} })
  if (window.innerWidth < 1024) sidebarOpen.value = false
}

const handleSelectConversation = async (conv: Conversation) => {
  if (currentConversationId.value === conv.id) return
  // E11-③：加载统一由下方 watch(conversation_id) 驱动（布局 key 收敛为
  // route.name 后同页 query 变化不再整页重挂；此处不再直接调 loadConversation，
  // 避免一次切换双重拉取）
  await router.push({ query: { conversation_id: conv.id } })
  if (window.innerWidth < 1024) sidebarOpen.value = false
}

const mapApiMessage = (
  m: Record<string, unknown>,
  conversationId: string
): ChatMessage => ({
  id: m.id as string,
  content: m.content as string,
  messageType: (m.messageType ?? m.message_type) as 'user' | 'assistant',
  conversationId,
  // 真键 camelCase（chat.py:353-359）：createdAt/feedback/feedbackNote——
  // 旧映射读 m.created_at（时间丢，B36）且丢失 feedback（重载后点赞高亮必丢，B34）
  createdAt: m.createdAt as string,
  feedback: (m.feedback ?? undefined) as number | undefined,
  feedbackNote: (m.feedbackNote ?? undefined) as string | undefined,
  sources: m.sources as ChatMessage['sources'],
  files: m.files as ChatMessage['files'],
  claimGrounding: (m.claimGrounding ?? undefined) as ChatMessage['claimGrounding']
})

/** 向上加载更早一页（keyset before_seq）；保持当前滚动位置不跳动。 */
const loadOlderMessages = async () => {
  const currentId = chatStore.currentConversation?.id
  const id = currentId == null ? null : String(currentId)
  const beforeSeq = nextBeforeSeq.value
  if (!id || !hasMoreHistory.value || beforeSeq === null || isLoadingOlder.value) return
  const container = chatContainer.value
  const previousHeight = container?.scrollHeight ?? 0
  isLoadingOlder.value = true
  try {
    const res = await getConversationMessages(id, { before_seq: beforeSeq, limit: 200 })
    if (String(chatStore.currentConversation?.id) !== id) return
    const rawData = res.data as unknown as Record<string, unknown>
    const data = (rawData?.data as Record<string, unknown>) || rawData
    const older = ((data.messages as Record<string, unknown>[]) || []).map((m) =>
      mapApiMessage(m, id)
    )
    const existing = new Set(messages.value.map((m) => m.id))
    messages.value = [...older.filter((m) => !existing.has(m.id)), ...messages.value]
    hasMoreHistory.value = Boolean(data.has_more)
    nextBeforeSeq.value =
      typeof data.next_before_seq === 'number' ? data.next_before_seq : null
    await nextTick()
    if (container) container.scrollTop += container.scrollHeight - previousHeight
  } catch {
    if (String(chatStore.currentConversation?.id) === id) {
      message.error(t('chat.historyFailed'))
    }
  } finally {
    isLoadingOlder.value = false
  }
}

const loadConversation = async (id: string, ownerGeneration?: string) => {
  const generation = ownerGeneration ?? advanceConversationGeneration()
  const ownsResponse = () => ownsConversationOwner(generation, id)
  if (!ownsResponse()) return
  resetSendState()
  // 显式切换的 WS 也换 owner；初始深链由 onMounted 末尾统一连接，避免重复 socket。
  if (ownerGeneration === undefined && !useSSE.value) disconnectWebSocket()
  // E7：历史加载用独立状态（isLoadingHistory），不再复用生成态 isLoading
  isLoadingHistory.value = true
  msgLoadError.value = false
  try {
    const res = await getConversationMessages(id)
    if (!ownsResponse()) return
    if (res.data) {
      const rawData = res.data as unknown as Record<string, unknown>
      // 无权/会话不存在：HTTP 200 但 { success:false, message:"无权访问" }（chat.py:340）
      // ——旧实现静默落入空聊天态不报错（C7）；现在如实提示并中止
      if (rawData?.success === false) {
        message.error((rawData.message as string) || t('chat.historyFailed'))
        return
      }
      const data = (rawData?.data as Record<string, unknown>) || rawData
      const msgs = (data.messages as Record<string, unknown>[]) || []
      hasMoreHistory.value = Boolean(data.has_more)
      nextBeforeSeq.value =
        typeof data.next_before_seq === 'number' ? data.next_before_seq : null
      chatStore.setCurrentConversation({
        id: data.id as string, title: data.title as string, userId: userStore.userInfo?.id || 0,
        createdAt: data.created_at as string, updatedAt: (data.updated_at as string) || (data.created_at as string),
        settings: data.settings as Record<string, unknown> | undefined
      })
      messages.value = msgs.map((m: Record<string, unknown>) =>
        mapApiMessage(m, data.id as string)
      )
    }
  } catch {
    if (!ownsResponse()) return
    message.error(t('chat.historyFailed'))
    msgLoadError.value = true
  } finally {
    if (ownsResponse()) {
      isLoadingHistory.value = false
      if (ownerGeneration === undefined && !useSSE.value) void connectWebSocket()
      scrollToBottom('auto', true)
    }
  }
}

// 批次八：点击会话树中的分支 → 原位加载该分支（branch-context 只读）。
// 关键点：
// - 不调用 fork、不创建会话；branch-context 只返回消息/摘要/工件；
// - 先写 store 再 push query，route watcher 看到 store 已是该分支会跳过二次
//   历史请求（避免同一分支双拉，也避免 watcher 又走普通 loadConversation）；
// - owner 只绑定页面 generation（不要求 route 已是目标 id——此刻 route 还是旧值）。
const handleSelectBranch = async (branchId: string) => {
  if (!branchId || branchId === chatStore.currentConversation?.id) return
  const owner = advanceConversationGeneration()
  // 切换分支等价于显式切换会话：必须清掉生成/流状态；WS 的 owner 在连接时
  // 捕获，generation 一变旧 socket 的所有回调都会被丢弃，必须重连。
  resetSendState()
  if (!useSSE.value) disconnectWebSocket()
  const ownsResponse = () => conversationViewActive && owner === getConversationOwner()
  isLoadingHistory.value = true
  msgLoadError.value = false
  try {
    const res = await sessionsApi.branchContext(branchId)
    if (!ownsResponse()) return
    const data = apiUnwrap<BranchContextData | null>(res)
    if (!data || !Array.isArray(data.messages)) throw new Error('invalid branch context')
    chatStore.setCurrentConversation({
      id: data.session_id,
      title: data.title || t('chat.defaultTitle'),
      userId: userStore.userInfo?.id || 0,
      createdAt: data.created_at || '',
      updatedAt: data.updated_at || data.created_at || '',
      settings: data.settings as { bound_document_ids?: string[] } | undefined,
    })
    messages.value = data.messages.map((m) => ({
      id: m.id,
      content: m.content,
      messageType: m.messageType === 'user' ? 'user' : 'assistant',
      conversationId: data.session_id,
      createdAt: m.createdAt,
      feedback: m.feedback ?? undefined,
      feedbackNote: m.feedbackNote ?? undefined,
      sources: m.sources as ChatMessage['sources'],
    }))
    await router.push({ query: { conversation_id: data.session_id } })
    scrollToBottom('auto', true)
  } catch {
    if (!ownsResponse()) return
    message.error(t('chat.historyFailed'))
    msgLoadError.value = true
  } finally {
    if (ownsResponse()) {
      isLoadingHistory.value = false
      if (!useSSE.value) void connectWebSocket()
    }
  }
}

// E11-③：布局页面包装 key 由 fullPath 收敛为 route.name 后，同页仅 query
// 变化不再整页重挂载——conversation_id 变化（侧栏切会话、浏览器前进/后退）
// 由本 watch 接管加载；清空 conversation_id（新对话 / 当前会话被删）回到
// 空会话态并清空消息，避免旧会话内容挂在新 URL 下。
watch(() => route.query.conversation_id, (newId) => {
  const id = typeof newId === 'string' ? newId : ''
  if (!id) {
    resetConversationView(true)
    return
  }
  if (id === chatStore.currentConversation?.id) return
  void loadConversation(id)
})

const clearChat = async () => {
  if (!currentConversationId.value) return
  const confirmed = await confirmDangerousAction(t('chat.clearChat'), t('chat.clearConfirm'))
  if (!confirmed) return
  try {
    const res = await clearConversationMessages(String(currentConversationId.value))
    if (res.data?.success) {
      messages.value = []
      hasMoreHistory.value = false
      nextBeforeSeq.value = null
      message.success(t('chat.chatCleared'))
    } else {
      // E2：success:false（如无权限）此前静默无任何反馈——如实提示服务端 message
      const serverMsg = (res.data as { message?: string } | undefined)?.message
      message.error(serverMsg || t('chat.clearFailed'))
    }
  } catch {
    message.error(t('chat.clearFailed'))
  }
}

const showPreviewModal = ref(false)
const previewLoading = ref(false)
const previewDoc = ref<{
  id?: string
  title?: string
  filename?: string
  file_name?: string
  file_type?: string
  file_size?: number
  source?: string
  created_at?: string
  description?: string
  summary?: string
  keywords?: string[]
  suggested_tags?: string[]
} | undefined>(undefined)
const previewContent = ref('')
// 引用块原文：拿到后在全文预览里高亮并滚动到该处；拿不到就保持普通全文预览。
const previewFocusText = ref('')
// 当前预览来源的分块 id：去独立文档页时把它带进 ?chunk=，保持同一定位。
const previewChunkId = ref('')
// 预览原文口径：legacy/mixed 与截断都必须在弹窗可见，不能把可能含生成摘要
// 的旧文本静默当成原文。
const previewProvenance = ref<DocumentContent['text_provenance'] | undefined>(undefined)
const previewTruncated = ref(false)
// Phase 3A: PDF split-pane preview & bbox highlights
const previewPageNumber = ref<number | null>(null)
const previewAnchorBboxes = ref<AnchorBBox[]>([])
const previewSectionPath = ref<string | null>(null)
const previewPdfImage = ref<DocumentPageImage | null>(null)
const previewPdfLoading = ref(false)
const previewPdfError = ref('')
const downloadLoading = ref(false)
const downloadError = ref('')
let downloadRequestSeq = 0
// 来源卡可被连续点击：慢的旧请求不得覆盖新来源的标题/正文（证据必须对应
// 用户最后点击的来源，而不是最后返回的请求）。
let previewRequestSeq = 0
let pdfPageRequestSeq = 0
let manualPageSelectedForSeq = -1
// 打开预览的来源卡：关闭弹窗后把焦点还回去（键盘用户不丢失位置）。
let previewTrigger: HTMLElement | null = null

const resetDownloadState = () => {
  downloadRequestSeq += 1
  downloadLoading.value = false
  downloadError.value = ''
}

const resetPdfPreviewState = () => {
  pdfPageRequestSeq += 1
  manualPageSelectedForSeq = -1
  previewPageNumber.value = null
  previewAnchorBboxes.value = []
  previewSectionPath.value = null
  previewPdfImage.value = null
  previewPdfLoading.value = false
  previewPdfError.value = ''
}

const isPdfSourceMeta = (fileType?: string | null, filename?: string | null) => {
  return (
    (fileType || '').toLowerCase() === 'pdf' ||
    (filename || '').toLowerCase().endsWith('.pdf')
  )
}

const loadPreviewPdfPage = async (docId: string, page: number, previewSeq: number) => {
  const safePage = Number.isInteger(page) && page >= 1 ? page : 1
  const pageSeq = ++pdfPageRequestSeq
  const ownsPageRequest = () =>
    previewSeq === previewRequestSeq && pageSeq === pdfPageRequestSeq
  previewPageNumber.value = safePage
  previewPdfLoading.value = true
  previewPdfError.value = ''
  try {
    const res = await getDocumentPageImage(docId, safePage, { silent: true })
    if (!ownsPageRequest()) return
    const pageData = (res?.data as { data?: DocumentPageImage } | undefined)?.data
    if (pageData) {
      previewPdfImage.value = pageData
    } else {
      previewPdfImage.value = null
      previewPdfError.value = t('chat.pdfPageLoadFailed')
    }
  } catch {
    if (!ownsPageRequest()) return
    previewPdfImage.value = null
    previewPdfError.value = t('chat.pdfPageLoadFailed')
  } finally {
    if (ownsPageRequest()) previewPdfLoading.value = false
  }
}

const handlePreviewPageChange = (page: number) => {
  const docId = previewDoc.value?.id
  if (!docId || !Number.isInteger(page) || page < 1) return
  manualPageSelectedForSeq = previewRequestSeq
  void loadPreviewPdfPage(docId, page, previewRequestSeq)
}

watch(showPreviewModal, (open) => {
  // 关闭弹窗也是视图离开点；旧 Promise 结果不得再打开或回写。
  if (!open) {
    resetDownloadState()
    previewRequestSeq += 1
    previewChunkId.value = ''
    resetPdfPreviewState()
    if (previewTrigger?.isConnected) previewTrigger.focus()
    previewTrigger = null
  }
})

// 弹窗内「在新页打开」：落到文档独立页，携带同一分块定位，URL 可分享。
const handleOpenInPage = () => {
  const id = previewDoc.value?.id
  if (!id) return
  const chunk = previewChunkId.value
  showPreviewModal.value = false
  void router.push({
    name: 'KnowledgeDocument',
    params: { documentId: id },
    query: chunk ? { chunk } : {}
  })
}

const handleDownload = async (fileId?: string) => {
  if (!fileId || downloadLoading.value) return
  const requestSeq = ++downloadRequestSeq
  const owner = getConversationOwner()
  const ownsRequest = () => requestSeq === downloadRequestSeq && ownsConversationOwner(owner)
  downloadLoading.value = true
  downloadError.value = ''
  try {
    const res = await getDocumentDownloadUrl(fileId, { silent: true })
    if (!ownsRequest()) return
    const payload = (res.data as { data?: DocumentDownloadUrl } | undefined)?.data
    if (!payload?.downloadUrl || !Number.isFinite(payload.expiresIn) || payload.expiresIn <= 0) {
      throw new Error('invalid download URL response')
    }
    const trustedUrl = parseTrustedDownloadUrl(payload.downloadUrl)
    if (!trustedUrl) throw new Error('untrusted download URL')
    // 只打开通过校验的原始预签名 URL，不追加 JWT，也不记录完整签名 URL。
    window.open(trustedUrl, '_blank', 'noopener,noreferrer')
  } catch (error) {
    if (!ownsRequest()) return
    const data = (error as { response?: { data?: { detail?: unknown; message?: unknown } } })
      .response?.data
    const serverMessage = [data?.detail, data?.message].find((value) => (
      typeof value === 'string' && value.length > 0
    ))
    downloadError.value = (serverMessage as string | undefined) || t('chat.downloadFailed')
  } finally {
    // loading 只属于当前请求槽；owner 仅决定是否写结果/开窗。
    if (requestSeq === downloadRequestSeq) downloadLoading.value = false
  }
}

const getConnectionStatusText = (status?: string) => {
  const s = status || effectiveConnectionStatus.value
  switch (s) {
    case 'connected': return t('chat.status.connected')
    case 'connecting': return t('chat.status.connecting')
    case 'idle': return t('chat.status.idle')
    case 'disconnected': return t('chat.status.disconnected')
    case 'error': return t('chat.status.error')
    default: return t('chat.status.unknown')
  }
}

// W2-T7 项 5：来源卡 → 原文预览接通（第三轮终检 §2.4：来源 tag 可点样式但零处理，
// DocumentPreviewModal 的四个 ref 全树无写入点 → 弹窗永不打开）。现在点击来源卡
// 拉取文档详情（/documents/{id}）+ 全文（/documents/{id}/content）后打开弹窗；
// 失败明确报错（loading 收敛，不 silent）。
// 取数键 = documentId（chat_service.build_sources_list 真形；旧按 fileId 取值
// 在实机恒 undefined——类型同轮修真，见 types/chat.ts）。
const handleOpenSource = async (source: KnowledgeSource) => {
  const docId = source?.documentId
  if (docId === undefined || docId === null || docId === '') return
  const id = String(docId)
  const chunkId = typeof source?.chunkId === 'string' ? source.chunkId : ''
  const requestSeq = ++previewRequestSeq
  const ownsRequest = () => requestSeq === previewRequestSeq
  previewTrigger =
    typeof document !== 'undefined' && document.activeElement instanceof HTMLElement
      ? document.activeElement
      : null
  resetDownloadState()
  resetPdfPreviewState()
  showPreviewModal.value = true
  previewLoading.value = true
  previewDoc.value = { id, filename: source.filename }
  previewContent.value = ''
  previewFocusText.value = ''
  previewChunkId.value = chunkId
  previewProvenance.value = undefined
  previewTruncated.value = false
  previewPageNumber.value = typeof source.pageNumber === 'number' && source.pageNumber >= 1 ? source.pageNumber : null
  previewAnchorBboxes.value = Array.isArray(source.anchorBboxes) ? source.anchorBboxes : []
  previewSectionPath.value = source.sectionPath || null
  // chunk 定位是增强能力：失败（404/旧消息无 chunk/文档在 ES-only）只降级为
  // 普通全文预览，不能让整个预览打不开；且它排在正文之后，慢请求不阻塞阅读。
  try {
    const [docRes, contentRes] = await Promise.all([
      getDocumentDetail(id),
      getDocumentContent(id),
    ])
    if (!ownsRequest()) return
    const doc = (docRes?.data as { data?: DocumentDetail } | undefined)?.data
    const contentData = (contentRes?.data as { data?: DocumentContent } | undefined)?.data
    const resolvedFilename = doc?.filename || source.filename
    previewDoc.value = {
      id,
      title: doc?.title,
      filename: resolvedFilename,
      file_type: doc?.file_type,
      file_size: doc?.file_size,
      source: doc?.upload_source,
      created_at: doc?.created_at,
      description: doc?.description,
      keywords: doc?.keywords,
      summary: contentData?.summary,
      suggested_tags: contentData?.suggested_tags,
    }
    previewContent.value = contentData?.content || ''
    previewProvenance.value = contentData?.text_provenance
    previewTruncated.value = contentData?.truncated === true
    const isPdf = isPdfSourceMeta(doc?.file_type, resolvedFilename)
    if (ownsRequest() && isPdf && manualPageSelectedForSeq !== requestSeq) {
      previewPdfLoading.value = true
    }
    // 正文已就绪：先让弹窗结束 loading，再单独取分块做高亮定位。
    if (ownsRequest()) previewLoading.value = false
    if (chunkId) {
      const chunkRes = await getDocumentChunk(id, chunkId, { silent: true }).catch(() => null)
      if (!ownsRequest()) return
      const chunkData = (chunkRes?.data as { data?: DocumentChunkPreview } | undefined)?.data
      // 分块原文用于在全文里高亮定位；若正文是 legacy/mixed，弹窗会照常
      // 显示原文缺失警告，不会把生成摘要伪装成原文。
      previewFocusText.value = chunkData?.text || ''
      if (chunkData?.section_path) previewSectionPath.value = chunkData.section_path
      if (Array.isArray(chunkData?.anchor_bboxes) && chunkData.anchor_bboxes.length > 0) {
        previewAnchorBboxes.value = chunkData.anchor_bboxes
      }
      if (
        manualPageSelectedForSeq !== requestSeq &&
        typeof chunkData?.page_number === 'number' &&
        chunkData.page_number >= 1
      ) {
        previewPageNumber.value = chunkData.page_number
      }
    }
    if (ownsRequest() && isPdf && manualPageSelectedForSeq !== requestSeq) {
      void loadPreviewPdfPage(id, previewPageNumber.value || 1, requestSeq)
    }
  } catch {
    if (ownsRequest()) {
      resetPdfPreviewState()
      message.error(t('chat.sourcePreviewFailed'))
    }
  } finally {
    if (ownsRequest()) previewLoading.value = false
  }
}

onMounted(async () => {
  try {
    const token = userStore.token || getToken()
    if (!token) { router.push({ name: 'Login' }); return }
    const conversationId = routeConversationId()
    // 初始 query 仅是候选；每个 await 后都要重新核对当前路由与 generation。
    if (conversationId) advanceConversationGeneration()
    else resetConversationView()
    const generation = getConversationOwner()
    checkScreenSize()
    window.addEventListener('resize', checkScreenSize)
    window.addEventListener('resize', handleWindowResize)
    window.addEventListener('keydown', handleSidebarKeydown, true)
    void loadOrgPrivacyPolicy()
    void loadKnowledgeBaseOptions()
    await fetchConversations()
    if (!ownsConversationOwner(generation, conversationId)) return
    if (conversationId) await loadConversation(conversationId, generation)
    if (!ownsConversationOwner(generation, conversationId)) return

    // URL 消费型参数一次性捕获 + 统一清理：prompt（提示词填入输入框）与
    // q/context（搜索「问问 AI」跨页上下文）用后即清；promptName 为旧链接
    // 兼容清理（E14/P2 起不再有消费方）。分开 replace 会因导航异步互相覆盖
    // （后一次 spread 仍读到旧 query），故合并为一次。
    const promptContent = route.query.prompt as string
    const searchQuestion = route.query.q as string
    const searchContext = route.query.context as string
    if (promptContent || searchQuestion) {
      router.replace({
        query: {
          ...route.query,
          prompt: undefined,
          promptName: undefined,
          q: undefined,
          context: undefined,
        },
      })
    }

    if (promptContent) {
      // W2-T7：上限与提示词表单 maxlength（prompts/index.vue）对齐 5000——
      // 修前这里只接受 <=2000 且无 else 分支：2001~5000 字的提示词点「应用」后
      // 静默丢弃（第三轮终检 §2.4）。超限改为明确报错，不再无声失败。
      // E14/P2：B3 后模板不再随消息发送——不写 activeSystemPrompt 死键、
      // 不声称「已应用」；改为把提示词填入输入框，由用户确认后自行发送。
      if (typeof promptContent === 'string' && promptContent.length <= MAX_PROMPT_LENGTH) {
        inputMessage.value = promptContent
        message.info(t('chat.promptFilled'))
      } else {
        message.error(t('chat.promptTooLong', { max: MAX_PROMPT_LENGTH }))
      }
    }

    // E11-①：搜索页「问问 AI」跨页带参——q 预填输入框，context（所点结果正文
    // 片段）以 Markdown 引用块随行，保留跨页用户意图；参数用后即从 URL 清除，
    // 刷新不重复预填。选择预填而非自动发送：用户可编辑/确认，避免未经确认
    // 触发模型调用与计费。
    if (typeof searchQuestion === 'string' && searchQuestion.trim()) {
      inputMessage.value = typeof searchContext === 'string' && searchContext.trim()
        ? `${searchQuestion}\n\n> ${searchContext}`
        : searchQuestion
    }

    // 确保连接 WebSocket（不依赖 watcher 的时序问题）
    if (!userStore.userInfo?.id) {
      try { await userStore.getUserInfo() } catch { /* 已登录但获取失败，仍尝试连接 */ }
    }
    if (!ownsConversationOwner(generation, conversationId)) return
    if (userStore.token || getToken()) {
      connectWebSocket()
    }
  } finally {
    // 初次加载（含会话历史）落地后才响应用户的传输切换，避免用挂载前的
    // 陈旧会话 id 建连；加载被并发导航打断时同样放行后续切换。
    transportSwitchReady = true
  }
})
</script>

<style scoped>
.scrollbar-thin::-webkit-scrollbar { width: 6px; }
.scrollbar-thin::-webkit-scrollbar-track { background: transparent; }
.scrollbar-thin::-webkit-scrollbar-thumb { background-color: rgba(0, 0, 0, 0.12); border-radius: 20px; }
.dark .scrollbar-thin::-webkit-scrollbar-thumb { background-color: rgba(255, 255, 255, 0.14); }
.scrollbar-thin:hover::-webkit-scrollbar-thumb { background-color: rgba(0, 0, 0, 0.2); }

/* Mobile: sidebar as fixed overlay */
@media (max-width: 1023.98px) {
  /* 平板/移动端：会话列表是浮层抽屉（不挤压主区，不覆盖全局导航的布局） */
  aside[class*="flex-shrink-0"] {
    position: fixed !important;
    inset: 0 !important;
    z-index: 50 !important;
    height: 100vh !important;
    width: 100vw !important;
    max-width: 320px !important;
    border-radius: 0 16px 16px 0;
  }
}

@media (max-width: 767.98px) {
  main {
    padding-bottom: env(safe-area-inset-bottom, 0px);
  }
  /* 手机：输入条固定在视口底部；768–1023 仍有全局导航，保持流内定位 */
  footer[class*="absolute bottom-0"] {
    position: fixed !important;
    padding-bottom: calc(env(safe-area-inset-bottom, 0px) + 12px) !important;
  }
  div[class*="pt-20 pb-40"] {
    padding-bottom: 248px !important;
  }
}
</style>

<style>
.markdown-body { color: inherit; font-size: 0.95rem; line-height: 1.6; }
.markdown-body p { margin-bottom: 0.8em; }
.markdown-body p:last-child { margin-bottom: 0; }
.markdown-body pre { background-color: #f6f8fa; border-radius: 6px; padding: 12px; margin: 10px 0; overflow-x: auto; }
.dark .markdown-body pre { background-color: #1f2937; color: #e5e7eb; }
.markdown-body code { font-family: 'SFMono-Regular', Consolas, 'Liberation Mono', Menlo, monospace; background-color: rgba(175, 184, 193, 0.2); padding: 0.2em 0.4em; border-radius: 4px; font-size: 85%; }
.dark .markdown-body code { background-color: rgba(110, 118, 129, 0.4); color: #e5e7eb; }
.markdown-body pre code { background-color: transparent; padding: 0; color: inherit; }
.markdown-body ul, .markdown-body ol { padding-left: 1.5em; margin-bottom: 0.8em; }
.markdown-body li { margin-bottom: 0.2em; }

@keyframes fade-in { from { opacity: 0; transform: translateY(10px); } to { opacity: 1; transform: translateY(0); } }
.animate-fade-in { animation: fade-in 0.5s ease-out forwards; }
@keyframes slide-in-bottom { from { opacity: 0; transform: translateY(20px); } to { opacity: 1; transform: translateY(0); } }
.animate-slide-in-bottom { animation: slide-in-bottom 0.3s ease-out forwards; }
</style>
