import { ref, nextTick } from 'vue'
import { useDedupedMessage } from '@/utils/message'
import { useI18n } from 'vue-i18n'
import type { ChatMessage } from '@/types/chat'
import { updateMessageFeedback } from '@/api/chat'

export function useChatMessages() {
  const message = useDedupedMessage()
  const { t } = useI18n()
  const messages = ref<ChatMessage[]>([])
  const chatContainer = ref<HTMLElement>()
  const isUserScrolling = ref(false)
  const showBackToBottom = ref(false)
  const autoFollowResponse = ref(true)

  const handleScroll = () => {
    if (!chatContainer.value) return
    const { scrollTop, scrollHeight, clientHeight } = chatContainer.value
    const distanceToBottom = scrollHeight - scrollTop - clientHeight
    
    isUserScrolling.value = distanceToBottom > 50
    showBackToBottom.value = distanceToBottom > 300
  }

  const scrollToBottom = (behavior: ScrollBehavior = 'smooth', force = false) => {
    if (!force) {
      if (!autoFollowResponse.value) return
      if (isUserScrolling.value) return
    }

    nextTick(() => {
      const el = chatContainer.value
      if (!el) return
      // jsdom（测试）与部分旧环境没有 Element.scrollTo：退化为直接设 scrollTop
      if (typeof el.scrollTo === 'function') {
        el.scrollTo({ top: el.scrollHeight, behavior })
      } else {
        el.scrollTop = el.scrollHeight
      }
    })
  }

  const handleFeedback = async (msg: ChatMessage, feedback: number) => {
    if (!msg.id) {
      message.warning(t('chat.feedbackRetryLater'))
      return
    }
    const newFeedback = msg.feedback === feedback ? 0 : feedback

    try {
      const res = await updateMessageFeedback(String(msg.id), newFeedback)
      if (res.data?.success) {
        msg.feedback = newFeedback
        if (newFeedback === 1) {
          message.success(t('chat.feedbackLiked'))
        } else if (newFeedback === -1) {
          message.success(t('chat.feedbackDisliked'))
        }
      } else {
        message.error(t('chat.feedbackRetryLater'))
      }
    } catch (err) {
      message.error(t('chat.feedbackRetryLater'))
    }
  }

  const copyText = async (text: string) => {
    // 优先 Clipboard API；非安全上下文/权限被拒/无焦点时回退到 textarea + execCommand，
    // 避免在 http 内网地址或受限浏览器里点「复制」直接提示失败。
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(text)
        message.success(t('common.copySuccess'))
        return
      } catch {
        // 继续走下方回退路径
      }
    }
    let textarea: HTMLTextAreaElement | null = null
    try {
      textarea = document.createElement('textarea')
      textarea.value = text
      textarea.setAttribute('readonly', '')
      textarea.style.position = 'fixed'
      textarea.style.top = '-9999px'
      textarea.style.opacity = '0'
      document.body.appendChild(textarea)
      textarea.focus()
      textarea.select()
      const copied = typeof document.execCommand === 'function' && document.execCommand('copy')
      if (!copied) throw new Error('copy command failed')
      message.success(t('common.copySuccess'))
    } catch (err) {
      message.error(t('common.copyFailed'))
    } finally {
      if (textarea && textarea.parentNode) textarea.parentNode.removeChild(textarea)
    }
  }

  return {
    messages,
    chatContainer,
    isUserScrolling,
    showBackToBottom,
    autoFollowResponse,
    handleScroll,
    scrollToBottom,
    handleFeedback,
    copyText
  }
}
