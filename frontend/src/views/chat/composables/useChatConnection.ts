import { ref, computed, onUnmounted } from 'vue'
import { useDedupedMessage } from '@/utils/message'
import { useI18n } from 'vue-i18n'
import { useChatStore } from '@/stores/chat'
import { useUserStore } from '@/stores/user'
import { wsService } from '@/utils/websocket'
import { quotaMessageKey } from '@/utils/quotaI18n'
import type { ChatMessage, KnowledgeSource } from '@/types/chat'
import type { WebSocketMessage } from '@/utils/websocket'

/** 配额重置时间：ISO → 本地可读；坏值原样保留。 */
const formatQuotaResetAt = (value: unknown): string => {
  if (typeof value !== 'string' || !value) return '-'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

export function useChatConnection(
  messages: { value: ChatMessage[] },
  scrollToBottom: (_behavior?: ScrollBehavior, _force?: boolean) => void,
  fetchConversations: () => Promise<void>,
  getGeneration: () => string = () => '',
) {
  const message = useDedupedMessage()
  const { t } = useI18n()
  const chatStore = useChatStore()
  const userStore = useUserStore()

  // idle = 就绪但当前没有在途连接（SSE 空闲态、WS 手动断开）；避免把
  // 「还没开始」渲染成「未连接」告警。error 一旦出现则保持到重新连上为止。
  const connectionStatus = ref<'idle' | 'connected' | 'disconnected' | 'connecting' | 'error'>('idle')
  const sseStatus = ref<'idle' | 'connected' | 'disconnected' | 'connecting' | 'error'>('idle')
  const useSSE = ref(true)
  const useStream = ref(true)
  const isLoading = ref(false)
  const isRetrieving = ref(false)

  // 批次五十九：WS 的 degradation warning 先于首个 chunk 到达（后端在生成前
  // 发 warning，而 WS 助手气泡由首个 chunk 创建）。warning 到达时若还没有助手
  // 气泡，先把标记挂起，等气泡创建时补上——否则「部分能力降级」角标永远丢失。
  let pendingDegraded = false

  const markOrQueueDegraded = () => {
    const lastMsg = messages.value[messages.value.length - 1]
    if (lastMsg && lastMsg.messageType === 'assistant') {
      lastMsg.degraded = true
      pendingDegraded = false
    } else {
      pendingDegraded = true
    }
  }

  const applyPendingDegraded = (msg: ChatMessage | undefined) => {
    if (!pendingDegraded || !msg) return
    msg.degraded = true
    pendingDegraded = false
  }

  const effectiveConnectionStatus = computed(() => {
    if (useSSE.value) return sseStatus.value
    return connectionStatus.value
  })

  const connectWebSocket = async () => {
    pendingDegraded = false
    const generation = getGeneration()
    const ownsGeneration = () => generation === getGeneration()
    if (useSSE.value) return
    if (!userStore.isLoggedIn) return

    let userId = userStore.userInfo?.id
    if (!userId || userId <= 0) {
      try {
        await userStore.getUserInfo()
        if (!ownsGeneration()) return
        userId = userStore.userInfo?.id
        await new Promise(resolve => setTimeout(resolve, 100))
        if (!ownsGeneration()) return
      } catch { return }
    }
    if (!userId || userId <= 0 || !ownsGeneration()) return

    connectionStatus.value = 'connecting'

    wsService.off('connect'); wsService.off('disconnect'); wsService.off('error'); wsService.off('message'); wsService.off('chunk'); wsService.off('warning')

    wsService.on('connect', () => {
      if (ownsGeneration()) connectionStatus.value = 'connected'
    })
    wsService.on('disconnect', () => {
      // 失败后连接器会继续自动重连：状态保持在 error，直到真正重连成功，
      // 不把一次失败「降级」成看似正常的未连接。
      if (!ownsGeneration()) return
      if (connectionStatus.value !== 'error') connectionStatus.value = 'disconnected'
    })
    wsService.on('error', (data: WebSocketMessage) => {
      if (!ownsGeneration()) return
      connectionStatus.value = 'error'
      if (data.code === 'ORG_TOKEN_QUOTA_EXCEEDED' || data.code === 'ORG_COST_QUOTA_EXCEEDED') {
        // 批次十四/六十一：WS 配额错误帧（后端 code + detail）按四语文案呈现，
        // 不回退成后端中文 content，也不当网络错误。
        const detail = data.detail || {}
        message.error(
          t(quotaMessageKey(data.code, data.detail), {
            used: Number(detail.used ?? 0),
            quota: Number(detail.quota ?? 0),
            resetAt: formatQuotaResetAt(detail.reset_at),
          }),
        )
      } else if (data.code === 'USER_LLM_REQUEST_FAILED') {
        message.error(t('chat.userLlmRequestFailed'))
      } else if (data.code === 'LLM_STREAM_INTERRUPTED') {
        // 批次五十九：与 SSE 同构——保留已到达的部分正文并打 interrupted 标记；
        // 空占位（只收到过空 chunk）不留下空回答气泡。
        const lastIdx = messages.value.length - 1
        const lastMsg = messages.value[lastIdx]
        if (lastMsg && lastMsg.messageType === 'assistant') {
          if (lastMsg.content) {
            lastMsg.interrupted = true
            lastMsg.interruptedChars =
              typeof data.partial_chars === 'number'
                ? data.partial_chars
                : lastMsg.content.length
          } else {
            messages.value.splice(lastIdx, 1)
          }
        }
        message.error(t('chat.interruptedHint'))
      } else if (data.content) {
        message.error(data.content)
      }
      isLoading.value = false
    })

    // 批次五十九：与 SSE 的 onWarning 同构——部分降级/引用校验提示此前在 WS
    // 传送带上被完全丢弃；现在结构化 degradation 标记到当前助手消息，并把
    // 固定文案提示给用户。
    wsService.on('warning', (data: WebSocketMessage) => {
      if (!ownsGeneration()) return
      if (data.degradation) markOrQueueDegraded()
      message.warning(data.content || t('chat.sseWarning'))
    })

    wsService.on('chunk', (data: WebSocketMessage) => {
      if (!ownsGeneration()) return
      isRetrieving.value = false
      if (data.conversationId && (!chatStore.currentConversation || chatStore.currentConversation.id !== data.conversationId)) {
        chatStore.setCurrentConversation({
          id: data.conversationId,
          // chat WS 三类载荷（chunk/message/error，chat.py:520-545）均无 title 键——
          // 旧读点 data.title 恒 undefined（B41）；直接用首条用户消息回退命名
          title: messages.value.find(m => m.messageType === 'user')?.content?.slice(0, 20) || t('chat.newConversation'),
          userId: userId!,
          createdAt: new Date().toISOString(),
          updatedAt: new Date().toISOString()
        })
        fetchConversations()
      }
      // W2-T7 项 4：流式开关关闭时 chunk 不逐字上屏，等待 'message' 终态一次性落屏
      // （WS 与 SSE 两条传送带同一开关语义）。
      if (!useStream.value) {
        scrollToBottom()
        return
      }
      const lastMsg = messages.value[messages.value.length - 1]
      if (lastMsg && lastMsg.messageType === 'assistant' && lastMsg.id === data.messageId) {
        lastMsg.content += (data.content || '')
        applyPendingDegraded(lastMsg)
      } else {
        const created: ChatMessage = { id: data.messageId, content: data.content || '', messageType: 'assistant', conversationId: data.conversationId || 0, sources: data.sources as KnowledgeSource[] | undefined }
        applyPendingDegraded(created)
        messages.value.push(created)
      }
      scrollToBottom()
    })

    wsService.on('message', (data: WebSocketMessage) => {
      if (!ownsGeneration()) return
      if (data.content) {
        isRetrieving.value = false
        const lastMsg = messages.value[messages.value.length - 1]
        const isCached = data.is_cached
        if (!lastMsg || lastMsg.id !== data.messageId) {
          const created: ChatMessage = {
            id: data.messageId,
            content: data.content,
            messageType: 'assistant',
            conversationId: data.conversationId || chatStore.currentConversation?.id || 0,
            sources: data.sources as KnowledgeSource[] | undefined,
            claimGrounding: data.claimGrounding,
            isCached
          }
          applyPendingDegraded(created)
          messages.value.push(created)
        } else {
          lastMsg.content = data.content
          if (data.sources) lastMsg.sources = data.sources as KnowledgeSource[]
          if (data.claimGrounding) lastMsg.claimGrounding = data.claimGrounding
          if (isCached) lastMsg.isCached = true
          applyPendingDegraded(lastMsg)
        }
        isLoading.value = false
        scrollToBottom()
        fetchConversations()
      }
    })

    wsService.connect(userId, chatStore.currentConversation?.id)
  }

  const disconnectWebSocket = () => {
    if (wsService && typeof wsService.disconnect === 'function') wsService.disconnect()
    // 主动断开 = 回到就绪，而不是断线。
    connectionStatus.value = 'idle'
  }

  const stopGeneration = () => {
    wsService.sendStop()
    isLoading.value = false
    isRetrieving.value = false
  }

  onUnmounted(() => {
    disconnectWebSocket()
  })

  return {
    connectionStatus,
    sseStatus,
    useSSE,
    useStream,
    isLoading,
    isRetrieving,
    effectiveConnectionStatus,
    connectWebSocket,
    disconnectWebSocket,
    stopGeneration
  }
}
