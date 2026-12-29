import { ref, computed, onUnmounted } from 'vue'
import { useDedupedMessage } from '@/utils/message'
import { useI18n } from 'vue-i18n'
import { useChatStore } from '@/stores/chat'
import { useUserStore } from '@/stores/user'
import { wsService } from '@/utils/websocket'
import { sseService } from '@/utils/sseService'
import { quotaMessageKey } from '@/utils/quotaI18n'
import type { ChatMessage, AttachedFile, ClaimGroundingSummary, KnowledgeSource, RetrievalDebugData } from '@/types/chat'
import type { SSEMessage } from '@/types/api'

/**
 * 停止按钮自发送起至少保持可见/可点的最短窗口（毫秒）。
 *
 * 正常流式回答通常持续 >1s；但极短回答（缓存命中、或慢主机把全部 SSE 帧攒到
 * 一次读取后瞬时收尾）会让「停止生成」按钮只在 DOM 中存在极短时间，自动化
 * （Playwright）或手快的用户都来不及看见/点击。窗口内即使 isLoading 已因终态
 * 回落，按钮仍保持可见；但此时流已结束，点击只收起按钮（no-op），不会把已
 * 完成回答误标为「已停止」（仅活跃生成态点击才打 stopped 标记）。
 * 流本身持续超过该窗口时行为与原先完全一致：终态到达即隐藏按钮。
 */
export const MIN_STOP_BUTTON_VISIBLE_MS = 1000

/** 配额重置时间：ISO → 本地可读；坏值原样保留。 */
const formatQuotaResetAt = (value: unknown): string => {
  if (typeof value !== 'string' || !value) return '-'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

export function useChatSend(
  messages: { value: ChatMessage[] },
  attachedFiles: { value: AttachedFile[] },
  attachedFileIds: { value: string[] },
  scrollToBottom: (_behavior?: ScrollBehavior, _force?: boolean) => void,
  fetchConversations: () => Promise<void>,
  isLoading: { value: boolean },
  isRetrieving: { value: boolean },
  sseStatus: { value: string },
  useSSE: { value: boolean },
  useStream: { value: boolean },
  debugEnabled?: { value: boolean },
  debugData?: { value: RetrievalDebugData | null },
  getGeneration: () => string = () => '',
  selectedKnowledgeBaseId?: { value: string | null },
) {
  const message = useDedupedMessage()
  const { t } = useI18n()
  const chatStore = useChatStore()
  const userStore = useUserStore()

  const inputMessage = ref('')
  const strictMode = ref(false)
  const privacyMode = ref(true)
  // Persistent inline error surface (E2E stable hook; toasts are transient).
  const chatError = ref('')
  const chatErrorCode = ref('')
  const clearChatError = () => {
    chatError.value = ''
    chatErrorCode.value = ''
  }
  const setChatError = (text: string, code = '') => {
    chatError.value = text
    chatErrorCode.value = code
  }

  // E3：当前活动流的落屏节流器（同一时刻至多一个流）。stopGeneration 时冲刷
  // 挂起的一帧，组件卸载时取消，避免尾部内容丢失或在卸载后写入状态。
  let activeStream: { flush: () => void; cancel: () => void } | null = null
  let activeSendSeq = 0

  // 停止按钮最短可见窗口（见 MIN_STOP_BUTTON_VISIBLE_MS）：仅影响按钮是否渲染，
  // 不拖延 isLoading / 终态内容落屏，产品语义（生成态判定）保持不变。
  const stopButtonGrace = ref(false)
  let stopButtonTimer: ReturnType<typeof setTimeout> | null = null
  const stopButtonVisible = computed(() => isLoading.value || stopButtonGrace.value)
  const clearStopButtonTimer = () => {
    if (stopButtonTimer !== null) {
      clearTimeout(stopButtonTimer)
      stopButtonTimer = null
    }
  }
  const armStopButtonWindow = () => {
    clearStopButtonTimer()
    stopButtonGrace.value = true
    stopButtonTimer = setTimeout(() => {
      stopButtonTimer = null
      stopButtonGrace.value = false
    }, MIN_STOP_BUTTON_VISIBLE_MS)
  }
  const hideStopButton = () => {
    clearStopButtonTimer()
    stopButtonGrace.value = false
  }

  // 重新生成的可恢复状态：旧气泡被临时隐藏，停止/失败/流异常结束时必须恢复。
  // 放在 composable 作用域（而不是 handleSSESend 闭包）才能被 stopGeneration /
  // resetSendState 触达——否则点“停止生成”后旧答案永久空白。
  type RegenerateBackup = {
    content: string
    sources?: KnowledgeSource[]
    isCached?: boolean
    claimGrounding?: ClaimGroundingSummary
  }
  let activeRegenerate: {
    placeholderId: string
    target: ChatMessage
    backup: RegenerateBackup
  } | null = null

  const cleanupActiveRegenerate = (placeholderId?: string) => {
    const state = activeRegenerate
    if (!state) return
    // 带 key 的调用只允许清理本流；停止/重置才允许无条件清理。
    if (placeholderId !== undefined && state.placeholderId !== placeholderId) return
    activeRegenerate = null
    const placeholderIdx = messages.value.findIndex(m => m.id === state.placeholderId)
    if (placeholderIdx >= 0) messages.value.splice(placeholderIdx, 1)
    state.target.content = state.backup.content
    state.target.sources = state.backup.sources
    state.target.isCached = state.backup.isCached
    state.target.claimGrounding = state.backup.claimGrounding
  }

  const settleActiveRegenerateSuccess = (placeholderId: string) => {
    const state = activeRegenerate
    if (!state || state.placeholderId !== placeholderId) return
    activeRegenerate = null
    const targetIdx = messages.value.indexOf(state.target)
    if (targetIdx >= 0) messages.value.splice(targetIdx, 1)
  }

  const buildFileContext = (files: AttachedFile[]): string | null => {
    const withContent = files.filter(f => f.parsedContent)
    if (!withContent.length) return null
    const parts = withContent.map(f =>
      `以下是从文件「${f.name}」中提取的内容：\n${f.parsedContent}`
    )
    return parts.join('\n\n---\n\n')
  }

  const resolveAttachmentId = (file: AttachedFile): string | undefined => {
    const id = file.id || (file as { fileId?: string }).fileId
    return typeof id === 'string' && id.trim() ? id : undefined
  }

  const collectReadyFileIds = (files: AttachedFile[]): string[] => {
    const seen = new Set<string>()
    for (const f of files) {
      if (f.status !== 'done') continue
      const id = resolveAttachmentId(f)
      if (id) seen.add(id)
    }
    for (const id of attachedFileIds.value) {
      if (typeof id === 'string' && id.trim()) seen.add(id)
    }
    return Array.from(seen)
  }

  const handleSSESend = async (
    preprocessedMessage?: string,
    options?: { regenerateTarget?: ChatMessage }
  ) => {
    clearChatError()
    const regenerateTarget = options?.regenerateTarget
    const isRegenerate = !!regenerateTarget
    const generation = getGeneration()
    const ownsGeneration = () => generation === getGeneration()
    let userMessage = preprocessedMessage ?? inputMessage.value.trim()
    const currentFiles = [...attachedFiles.value]
    const readyFileIds = collectReadyFileIds(currentFiles)
    const hasParsedContent = currentFiles.some(f => f.parsedContent)

    // 如果有即时解析的文件但用户没打字，自动生成提示
    if (!userMessage && (readyFileIds.length > 0 || hasParsedContent)) {
      userMessage = t('chat.analyzeFiles', { n: Math.max(currentFiles.length, readyFileIds.length) })
    }
    if (!userMessage) return
    const sendSeq = ++activeSendSeq

    // 只有没经过 handleSend 预处理的消息才在这里注入文件内容
    if (!preprocessedMessage) {
      const fileContext = buildFileContext(currentFiles)
      if (fileContext) {
        userMessage = `${fileContext}\n\n---\n\n基于以上文件内容，${userMessage}`
      }
    }

    // 重新生成复用已有 user 消息：不清输入框/附件，也不追加 user 气泡。
    if (!isRegenerate) {
      inputMessage.value = ''
      attachedFiles.value = []
    }

    const userMsgId = Date.now()
    if (!isRegenerate) {
      messages.value.push({
        id: userMsgId,
        content: userMessage,
        messageType: 'user',
        conversationId: chatStore.currentConversation?.id || 0,
        files: currentFiles.map(f => ({ ...f }))
      })
    }
    scrollToBottom()
    isLoading.value = true
    isRetrieving.value = true
    // 停止按钮自发送起至少可点 MIN_STOP_BUTTON_VISIBLE_MS（避免瞬时流一闪而过）。
    armStopButtonWindow()
    // SSE 是按请求建立的连接：发送即建连，终态后回到就绪（见 onMessage）。
    sseStatus.value = 'connecting'

    const aiMsgId = 'sse-' + Date.now()
    let fullContent = ''
    messages.value.push({
      id: aiMsgId,
      content: '',
      messageType: 'assistant',
      conversationId: chatStore.currentConversation?.id || 0
    })

    // 重新生成：旧回答先隐藏，失败/停止时由 activeRegenerate 原样恢复；
    // 成功后才移除旧气泡。
    if (regenerateTarget) {
      activeRegenerate = {
        placeholderId: aiMsgId,
        target: regenerateTarget,
        backup: {
          content: regenerateTarget.content,
          sources: regenerateTarget.sources,
          isCached: regenerateTarget.isCached,
          claimGrounding: regenerateTarget.claimGrounding,
        },
      }
      regenerateTarget.content = ''
      regenerateTarget.sources = undefined
      regenerateTarget.claimGrounding = undefined
    }
    let terminalReceived = false
    // 同一 generation 内也可能存在被 Stop 中止、因重试退避或 abort 返回 false 而迟到的旧流；
    // 只有仍持有当前 sendSeq 与 regenerate 占位的流可以改 UI。
    const ownsActiveStream = () =>
      sendSeq === activeSendSeq && (!isRegenerate || activeRegenerate?.placeholderId === aiMsgId)

    sseService.off('chunk')
    sseService.off('message')
    sseService.off('error')
    sseService.off('warning')
    sseService.off('retry')
    sseService.off('debug')

    // E3 流式渲染性能：chunk 内容只累积进 fullContent，落屏按帧（rAF；无 rAF
    // 环境回退 33ms）节流合并——每个 chunk 不再触发一次全量 Markdown+DOMPurify
    // 渲染（原实现累计 O(n²)）。message 终态直达写入最终内容，保证最终一致性。
    let cancelScheduledFlush: (() => void) | null = null

    const writeStreamContent = () => {
      cancelScheduledFlush = null
      if (!ownsGeneration()) return
      const lastMsg = messages.value[messages.value.length - 1]
      if (lastMsg && lastMsg.messageType === 'assistant' && lastMsg.id === aiMsgId) {
        lastMsg.content = fullContent
      }
    }

    const scheduleStreamContent = () => {
      if (cancelScheduledFlush) return
      if (typeof requestAnimationFrame === 'function') {
        const frameId = requestAnimationFrame(writeStreamContent)
        cancelScheduledFlush = () => {
          cancelAnimationFrame(frameId)
          cancelScheduledFlush = null
        }
      } else {
        const timerId = setTimeout(writeStreamContent, 33)
        cancelScheduledFlush = () => {
          clearTimeout(timerId)
          cancelScheduledFlush = null
        }
      }
    }

    const flushStreamContent = () => {
      cancelScheduledFlush?.()
      writeStreamContent()
    }

    activeStream = {
      flush: flushStreamContent,
      cancel: () => cancelScheduledFlush?.(),
    }

    // W2-T7 项 4：「流式响应」开关真接线——关闭时只累积 fullContent 不逐字落屏，
    // 等 message 终态一次性落屏（非流式展示）；开启时按帧节流落屏（默认行为不回归）。
    const onChunk = (data: SSEMessage) => {
      if (!ownsGeneration()) return
      if (!ownsActiveStream()) return
      sseStatus.value = 'connected'
      if (data.conversationId && (!chatStore.currentConversation || chatStore.currentConversation.id !== data.conversationId)) {
        chatStore.setCurrentConversation({
          id: data.conversationId,
          title: userMessage.slice(0, 20),
          userId: userStore.userInfo?.id || 0,
          createdAt: new Date().toISOString(),
          updatedAt: new Date().toISOString()
        })
        // E3：侧栏列表刷新移出 chunk（流式）路径——本地已 setCurrentConversation，
        // 列表改在流完成（onMessage）或切页时刷新，避免流式期间拉列表干扰渲染。
      }
      isRetrieving.value = false
      const lastMsg = messages.value[messages.value.length - 1]
      if (lastMsg && lastMsg.messageType === 'assistant' && lastMsg.id === aiMsgId) {
        fullContent += data.content || ''
        if (useStream.value) scheduleStreamContent()
        if (data.sources) lastMsg.sources = data.sources as KnowledgeSource[]
      }
      scrollToBottom()
    }

    const onMessage = (data: SSEMessage) => {
      if (!ownsGeneration()) return
      if (!ownsActiveStream()) return
      terminalReceived = true
      isLoading.value = false
      isRetrieving.value = false
      sseStatus.value = 'connected'
      // B2（D3）：没有 chunk 的冷场回答（空正文/仅终态）也要接管后端生成的
      // conversationId——否则下一轮会新建会话，上一轮落库的问答成为孤儿。
      if (data.conversationId && (!chatStore.currentConversation || chatStore.currentConversation.id !== data.conversationId)) {
        chatStore.setCurrentConversation({
          id: data.conversationId,
          title: userMessage.slice(0, 20),
          userId: userStore.userInfo?.id || 0,
          createdAt: new Date().toISOString(),
          updatedAt: new Date().toISOString()
        })
      }
      // E3：终态直达——取消挂起的节流落屏，一次性写入最终内容（不丢尾帧、不重复渲染）
      activeStream?.cancel()
      activeStream = null
      const lastMsg = messages.value[messages.value.length - 1]
      if (lastMsg && lastMsg.id === aiMsgId) {
        lastMsg.content = data.content || fullContent
        if (data.sources) lastMsg.sources = data.sources as KnowledgeSource[]
        if (data.claimGrounding) lastMsg.claimGrounding = data.claimGrounding
        if (data.is_cached) lastMsg.isCached = true
        // 采用服务端真实消息 id：否则新回答的点赞/点踩会以本地 sse-* id 404。
        if (data.messageId) lastMsg.id = data.messageId
      }
      // 重新生成成功：旧回答气泡移除，新回答保留在原来的位置之后。
      settleActiveRegenerateSuccess(aiMsgId)
      // 侧栏列表在流完成时刷新（chunk 路径不再触发，见 onChunk）
      fetchConversations()
      scrollToBottom()
      // 请求结束即无连接；「已连接」只应出现在传输进行中。
      sseStatus.value = 'idle'
    }

    const onError = (data: SSEMessage) => {
      if (!ownsGeneration()) return
      if (!ownsActiveStream()) return
      terminalReceived = true
      isLoading.value = false
      isRetrieving.value = false
      sseStatus.value = 'error'
      hideStopButton()
      // 重新生成失败：删除新占位气泡，原回答恢复可见（服务端未改旧行）。
      const wasRegenerate = activeRegenerate !== null
      cleanupActiveRegenerate(aiMsgId)
      // E3：出错终止时冲刷挂起的一帧，已到达的部分内容不丢（与旧逐 chunk 落屏观感一致）
      activeStream?.flush()
      activeStream = null
      // 普通发送在收到任何正文前失败（如个人模型 401）：移除空占位气泡，
      // 否则界面留下一个空回答，而服务端并未落库该轮回答，刷新即消失。
      if (!wasRegenerate && !fullContent) {
        const placeholderIdx = messages.value.findIndex(m => m.id === aiMsgId)
        if (placeholderIdx >= 0) messages.value.splice(placeholderIdx, 1)
      }
      // 批次五十九：上游流中断但已收到部分正文——保留气泡并打 interrupted 标记，
      // 与「完成」明确区分（服务端不落库这段半截回答）。
      if (!wasRegenerate && fullContent) {
        const lastMsg = messages.value[messages.value.length - 1]
        if (lastMsg && lastMsg.messageType === 'assistant' && lastMsg.id === aiMsgId) {
          lastMsg.interrupted = true
          lastMsg.interruptedChars =
            typeof data.partial_chars === 'number' ? data.partial_chars : fullContent.length
        }
      }
      // 批次十四/六十一：组织配额用尽（WS 错误帧）按四语文案呈现，不当网络错误。
      if (data.code === 'ORG_TOKEN_QUOTA_EXCEEDED' || data.code === 'ORG_COST_QUOTA_EXCEEDED') {
        const detail = data.detail || {}
        const quotaText = t(quotaMessageKey(data.code, data.detail), {
          used: Number(detail.used ?? 0),
          quota: Number(detail.quota ?? 0),
          resetAt: formatQuotaResetAt(detail.reset_at),
        })
        setChatError(quotaText, data.code)
        message.error(quotaText)
        return
      }
      const errorText =
        data.code === 'USER_LLM_REQUEST_FAILED'
          ? t('chat.userLlmRequestFailed')
          : data.code === 'LLM_STREAM_INTERRUPTED'
            ? t('chat.interruptedHint')
            : data.content || t('chat.sseError')
      setChatError(errorText, data.code || 'SSE_ERROR')
      message.error(errorText)
    }

    // ISS-3：后端 warning 事件（落库失败可见 / Agent 侧降级提示）此前被传输层
    // 白名单静默丢弃，聊天页无任何提示；补订阅，content 原样提示并带 i18n 兜底。
    const onWarning = (data: SSEMessage) => {
      if (!ownsGeneration()) return
      // 批次五十九：检索/重排部分降级——结构化字段标记到当前助手消息，
      // 前端展示「部分能力降级」角标（content 仍按既有 warning 提示）。
      if (data.degradation) {
        const lastMsg = messages.value[messages.value.length - 1]
        if (lastMsg && lastMsg.messageType === 'assistant') {
          lastMsg.degraded = true
        }
      }
      message.warning(data.content || t('chat.sseWarning'))
    }

    const onDebug = (data: SSEMessage) => {
      if (!ownsGeneration()) return
      if (debugData && debugEnabled?.value) {
        debugData.value = (data as unknown as Record<string, unknown>).data as RetrievalDebugData
      }
    }

    // issue #508（方案 B）：Chat 不再承载深度分析（Agent/PER）。此前的 agent
    // 事件消费者（thinking / tool_* / plan_* / reflection / run_report /
    // execution_context / retry_hint）与「半套状态」一并移除——审批/计划审批/
    // 取消/命令等事件在 Chat 既无卡片也无恢复入口，只会造成同一 run 在两个
    // 入口 UI 不同构。全部 Agent 事件消费收敛到 /agent 工作台；普通 RAG 聊天
    // 只消费 chunk/message/error/warning/debug（+ 客户端 retry）。
    // 覆盖度静态契约见 __tests__/chatEventCoverage.test.ts。

    // issue #289 G4：'retry' 是 sseService 的纯客户端事件（429/503 退避时
    // emit，sseService.ts），此前 Chat 页只 off 未 on —— 自动退避等待期用户
    // 毫无提示；现在退避时给出进度提示。
    const onRetry = (data: SSEMessage) => {
      if (!ownsGeneration()) return
      message.info(t('chat.retrying', {
        attempt: data.attempt ?? 1,
        maxRetries: data.maxRetries ?? 3,
      }))
    }

    sseService.on('chunk', onChunk)
    sseService.on('message', onMessage)
    sseService.on('error', onError)
    sseService.on('warning', onWarning)
    sseService.on('debug', onDebug)
    sseService.on('retry', onRetry)

    try {
      const sent = await sseService.post('stream', {
        content: userMessage,
        conversationId: chatStore.currentConversation?.id,
        fileIds: readyFileIds,
        // issue #508：Chat 不再发送 useAgent（深度分析已迁至 /agent 工作台）。
        // 旧客户端若仍发 useAgent=true，后端显式返回 DEEP_ANALYSIS_MOVED_TO_AGENT。
        debug: debugEnabled?.value ?? false,
        ...(selectedKnowledgeBaseId?.value ? { knowledgeBaseId: selectedKnowledgeBaseId.value } : {}),
        payload: {
          strictMode: strictMode.value,
          privacyMode: privacyMode.value,
          // 后端据此原地替换最新 assistant 行、不插入重复 user 消息。
          ...(isRegenerate ? { regenerate: true } : {})
        }
      })

      if (!ownsGeneration()) return
      if (!ownsActiveStream()) return
      if (!sent) {
        // Keep a more specific terminal error (e.g. ORG_TOKEN_QUOTA_EXCEEDED)
        // emitted by sseService; `post` returns false for those as well.
        if (!chatError.value) setChatError(t('chat.sendFailed'), 'SEND_FAILED')
        message.error(t('chat.sendFailed'))
        isLoading.value = false
        sseStatus.value = 'error'
        hideStopButton()
        cleanupActiveRegenerate(aiMsgId)
        if (!isRegenerate) attachedFiles.value = currentFiles
      } else if (isRegenerate && !terminalReceived) {
        // 流干净结束但没有终态帧（代理/keepalive 截断）：不能留下隐藏的旧答案
        // 和半截占位气泡；恢复旧答案并结束加载态。
        cleanupActiveRegenerate(aiMsgId)
        isLoading.value = false
        isRetrieving.value = false
        sseStatus.value = 'idle'
        hideStopButton()
      }
    } catch {
      if (!ownsGeneration()) return
      if (!ownsActiveStream()) return
      if (!chatError.value) setChatError(t('chat.networkError'), 'NETWORK_ERROR')
      message.error(t('chat.networkError'))
      isLoading.value = false
      sseStatus.value = 'error'
      hideStopButton()
      cleanupActiveRegenerate(aiMsgId)
      if (!isRegenerate) attachedFiles.value = currentFiles
    }
  }

  const handleSend = async () => {
    clearChatError()
    if (attachedFiles.value.some(f => f.status === 'uploading')) {
      message.warning(t('chat.waitForUpload'))
      return
    }

    const pendingFiles = attachedFiles.value.filter(f => ['parsing', 'indexing'].includes(f.status))
    if (pendingFiles.length > 0) {
      message.warning(t('chat.waitForParsing'))
      return
    }

    if (attachedFiles.value.some(f => f.status === 'error')) {
      message.warning(t('chat.removeFailedAttachments'))
      return
    }

    const currentFiles = [...attachedFiles.value]
    const readyFileIds = collectReadyFileIds(currentFiles)
    const hasParsedContent = currentFiles.some(f => f.parsedContent)
    const hasFileIds = readyFileIds.length > 0

    let userMessage = inputMessage.value.trim()
    if (!userMessage && (hasFileIds || hasParsedContent)) {
      userMessage = t('chat.analyzeFiles', { n: Math.max(currentFiles.length, readyFileIds.length) })
    } else if (!userMessage && currentFiles.length > 0 && !hasFileIds && !hasParsedContent) {
      message.warning(t('chat.attachmentsNotReady'))
      return
    }
    if (!userMessage) return
    if (isLoading.value) return

    // 注入即时解析的文件内容
    const fileContext = buildFileContext(currentFiles)
    if (fileContext) {
      userMessage = `${fileContext}\n\n---\n\n基于以上文件内容，${userMessage}`
    }

    // issue #508：Chat 只保留普通 RAG 通道；深度分析（Agent/PER）已迁至
    // /agent 工作台（审批/回放 UI 完整）。不再存在「即使 WS 也强制 SSE 的
    // Agent 分支」——WS 传输开关恢复为纯用户选择。
    if (useSSE.value) {
      await handleSSESend(userMessage)
      return
    }

    if (!wsService.isConnected()) {
      message.warning(t('chat.connecting'))
      return
    }

    inputMessage.value = ''
    attachedFiles.value = []

    messages.value.push({
      id: Date.now(),
      content: userMessage,
      messageType: 'user',
      conversationId: chatStore.currentConversation?.id || 0,
      files: currentFiles.map(f => ({ ...f }))
    })
    scrollToBottom()
    isLoading.value = true
    isRetrieving.value = true
    armStopButtonWindow()

    try {
      const sent = selectedKnowledgeBaseId?.value
        ? wsService.send(
            userMessage,
            chatStore.currentConversation?.id,
            readyFileIds,
            strictMode.value,
            privacyMode.value,
            selectedKnowledgeBaseId.value,
          )
        : wsService.send(
            userMessage,
            chatStore.currentConversation?.id,
            readyFileIds,
            strictMode.value,
            privacyMode.value,
          )
      if (!sent) {
        // Keep a more specific terminal error (e.g. ORG_TOKEN_QUOTA_EXCEEDED)
        // emitted by sseService; `post` returns false for those as well.
        if (!chatError.value) setChatError(t('chat.sendFailed'), 'SEND_FAILED')
        message.error(t('chat.sendFailed'))
        isLoading.value = false
        hideStopButton()
        attachedFiles.value = currentFiles
      }
    } catch {
      setChatError(t('chat.networkError'), 'NETWORK_ERROR')
      message.error(t('chat.networkError'))
      isLoading.value = false
      hideStopButton()
      attachedFiles.value = currentFiles
    }
  }

  const handleKeydown = (e: KeyboardEvent) => {
    if (e.key === 'Enter' && !e.shiftKey) handleSend()
  }

  const regenerateMessage = async (assistantMessage: ChatMessage) => {
    if (!assistantMessage || isLoading.value) return
    // 未落库的本地占位（发送失败/停止且未收到终态）没有服务端 id；直接重生成会
    // 让后端重写更早的一轮。要求先刷新会话拿到真实消息。
    if (typeof assistantMessage.id === 'string' && assistantMessage.id.startsWith('sse-')) {
      message.warning(t('chat.regenerateNeedsReload'))
      return
    }
    const assistantIdx = messages.value.indexOf(assistantMessage)
    if (assistantIdx < 1) return
    let previousUserMessage = ''
    for (let i = assistantIdx - 1; i >= 0; i--) {
      if (messages.value[i].messageType === 'user') {
        previousUserMessage = messages.value[i].content
        break
      }
    }
    if (!previousUserMessage) return
    // 重新生成固定走 SSE：需要确定性的终态与原地替换；WS 传输不支持本契约。
    await handleSSESend(previousUserMessage, { regenerateTarget: assistantMessage })
  }

  const resetSendState = () => {
    // 取消当前页面的落屏帧和网络流；事件回调另有 generation 与 sendSeq 门，abort 不是唯一防线。
    activeStream?.cancel()
    activeStream = null
    activeSendSeq += 1
    sseService.abort()
    hideStopButton()
    isLoading.value = false
    isRetrieving.value = false
    // 中止/换会话后不能把「连接中」留在徽标上，直到下一次发送才恢复。
    sseStatus.value = 'idle'
    cleanupActiveRegenerate()
  }

  const stopGeneration = () => {
    // 已完成/空闲态（包括极短流结束后按钮仍在最短可见窗口内的情形）：停止按钮
    // 只收起自身，不中止传输、不发送停止帧，也绝不把已完成的回答误标为 stopped。
    if (!isLoading.value && !isRetrieving.value) {
      hideStopButton()
      return
    }
    // E3：手动停止时冲刷挂起的一帧（节流窗口内累积的内容不丢），再中止传输
    activeStream?.flush()
    activeStream = null
    activeSendSeq += 1
    sseService.abort()
    wsService.sendStop()
    // E7：仅在实际生成中停止时给最后一条 assistant 消息打「已停止」标记
    // （guard 防止空闲/历史加载/完成态误标历史消息）
    const lastMsg = messages.value[messages.value.length - 1]
    if (lastMsg && lastMsg.messageType === 'assistant') {
      lastMsg.stopped = true
    }
    hideStopButton()
    isLoading.value = false
    isRetrieving.value = false
    if (useSSE.value) sseStatus.value = 'idle'
    // abort 会让 sseService.post 返回 false（由 activeSendSeq 围栏拦截）；必须在这里
    // 恢复被隐藏的旧答案，否则停止生成后旧气泡永久空白。
    cleanupActiveRegenerate()
  }

  // 组件卸载时中止进行中的 SSE 流并清理事件处理器，防止请求悬挂与内存泄漏
  onUnmounted(() => {
    // E3：取消挂起的节流落屏，避免卸载后写状态
    activeStream?.cancel()
    activeStream = null
    activeSendSeq += 1
    hideStopButton()
    sseService.abort()
    sseService.off('chunk')
    sseService.off('message')
    sseService.off('error')
    sseService.off('warning')
    sseService.off('retry')
    sseService.off('debug')
  })

  return {
    inputMessage,
    strictMode,
    privacyMode,
    chatError,
    chatErrorCode,
    clearChatError,
    handleSend,
    handleSSESend,
    handleKeydown,
    regenerateMessage,
    resetSendState,
    stopGeneration,
    stopButtonVisible,
  }
}
