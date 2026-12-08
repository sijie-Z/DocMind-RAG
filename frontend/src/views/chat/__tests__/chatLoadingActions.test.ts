/**
 * 生成态 UI 回归：
 * 1) 流式 assistant 气泡已显示光标时，不再同时渲染全局 sparkles 三点等待块
 *    （旧行为会出现两套等待指示）；
 * 2) 流式中的最后一条 assistant 消息不显示操作排（空内容上的反馈/复制无意义）；
 *    完成后操作排恢复且按钮可用。
 */
import { describe, it, expect, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createI18n } from 'vue-i18n'
import ChatMessages from '../components/ChatMessages.vue'
import type { ChatMessage } from '@/types/chat'

vi.mock('vue-virtual-scroller', async () => {
  const stubs = await import('@/test-utils/virtualScroller')
  return { DynamicScroller: stubs.DynamicScrollerStub, DynamicScrollerItem: stubs.DynamicScrollerItemStub }
})

const MarkdownStub = defineComponent({
  name: 'Markdown',
  props: { content: { type: String, default: '' } },
  setup(props) {
    return () => h('div', { class: 'markdown-stub' }, props.content)
  },
})

const i18n = createI18n({
  legacy: false,
  locale: 'zh',
  messages: {
    zh: {
      chat: {
        sourcesLabel: '来源', sourceDoc: '文档', unknownDoc: '未知文档', noPreview: '无预览',
        relevanceScore: '相关度 {score}', useful: '有用', notUseful: '没用',
        regenerate: '重新生成', backToBottom: '回到底部', welcome: '欢迎', welcomeDesc: '描述',
      },
    },
  },
})

const ButtonStub = defineComponent({
  name: 'NButton',
  setup(_, { slots }) {
    return () => h('button', slots.default?.())
  },
})

const SlotStub = defineComponent({
  name: 'SlotStub',
  setup(_, { slots }) {
    return () => h('div', [slots.trigger?.(), slots.default?.()])
  },
})

function mountChat(messages: ChatMessage[], isLoading = false) {
  return mount(ChatMessages, {
    props: { messages, isLoading, showBackToBottom: false, userAvatar: '', suggestions: [] },
    global: {
      plugins: [i18n],
      stubs: {
        Markdown: MarkdownStub,
        'n-icon': true, 'n-avatar': true,
        'n-button': ButtonStub,
        'n-tooltip': SlotStub, 'n-tag': true, 'n-popover': SlotStub,
      },
    },
  })
}

const userMsg = (content: string): ChatMessage => ({ id: 1, content, messageType: 'user', conversationId: 1 })
const assistantMsg = (content: string): ChatMessage => ({ id: 2, content, messageType: 'assistant', conversationId: 1 })

describe('ChatMessages · 生成态单一等待指示与操作排', () => {
  it('尚无 assistant 占位消息时显示全局生成等待块', () => {
    const wrapper = mountChat([userMsg('问题')], true)
    expect(wrapper.find('[data-testid="generation-loading"]').exists()).toBe(true)
    expect(wrapper.find('.animate-blink').exists()).toBe(false)
  })

  it('流式 assistant 占位消息存在时只保留气泡内光标，不再显示全局等待块', () => {
    const wrapper = mountChat([userMsg('问题'), assistantMsg('')], true)
    expect(wrapper.find('.animate-blink').exists()).toBe(true)
    expect(wrapper.find('[data-testid="generation-loading"]').exists()).toBe(false)
  })

  it('流式中的最后一条 assistant 不显示操作排', () => {
    const wrapper = mountChat([userMsg('问题'), assistantMsg('')], true)
    expect(wrapper.find('[data-testid="message-actions"]').exists()).toBe(false)
  })

  it('完成后操作排恢复，按钮未被 disabled', () => {
    const wrapper = mountChat([userMsg('问题'), assistantMsg('答案')], false)
    const actions = wrapper.find('[data-testid="message-actions"]')
    expect(actions.exists()).toBe(true)
    const buttons = actions.findAll('button')
    expect(buttons.length).toBeGreaterThanOrEqual(4)
    expect(buttons.every((b) => !b.attributes('disabled'))).toBe(true)
  })
})
