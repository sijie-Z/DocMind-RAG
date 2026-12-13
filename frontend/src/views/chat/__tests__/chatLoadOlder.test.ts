/**
 * 批次七十七 F3：历史 keyset 分页的「加载更早消息」UI 契约。
 *
 * 变异点：不渲染 hasMoreHistory 按钮 / 不 emit loadOlder → 对应用例红。
 */
import { describe, it, expect, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import ChatMessages from '../components/ChatMessages.vue'

vi.mock('vue-virtual-scroller', async () => {
  const stubs = await import('@/test-utils/virtualScroller')
  return {
    DynamicScroller: stubs.DynamicScrollerStub,
    DynamicScrollerItem: stubs.DynamicScrollerItemStub
  }
})

const i18n = createI18n({
  legacy: false,
  locale: 'zh',
  messages: {
    zh: {
      chat: {
        sourcesLabel: '来源',
        sourceDoc: '文档',
        unknownDoc: '未知文档',
        noPreview: '无预览',
        relevanceScore: '相关度 {score}',
        useful: '有用',
        notUseful: '没用',
        regenerate: '重新生成',
        backToBottom: '回到底部',
        welcome: '欢迎',
        welcomeDesc: '描述',
        loadOlder: '加载更早消息'
      }
    }
  }
})

function mountMessages(props: Record<string, unknown> = {}) {
  return mount(ChatMessages, {
    props: {
      messages: [],
      isLoading: false,
      isLoadingHistory: false,
      hasMoreHistory: false,
      isLoadingOlder: false,
      showBackToBottom: false,
      userAvatar: '',
      suggestions: [],
      ...props
    },
    global: { plugins: [i18n] }
  })
}

describe('chat load older', () => {
  it('shows the load-older control only when hasMoreHistory is true', () => {
    expect(mountMessages().find('[data-testid="chat-load-older"]').exists()).toBe(false)
    const wrapper = mountMessages({ hasMoreHistory: true })
    const button = wrapper.get('[data-testid="chat-load-older"]')
    expect(button.text()).toContain('加载更早消息')
  })

  it('emits loadOlder and reflects loading state', async () => {
    const wrapper = mountMessages({ hasMoreHistory: true })
    await wrapper.get('[data-testid="chat-load-older"]').trigger('click')
    expect(wrapper.emitted('loadOlder')).toHaveLength(1)

    const loading = mountMessages({ hasMoreHistory: true, isLoadingOlder: true })
    expect(loading.get('[data-testid="chat-load-older"]').classes().join(' ')).toContain(
      'loading'
    )
  })
})
