/**
 * W2-T7 项 5：答案来源卡 → 原文预览接通（第三轮终检 §2.4）。
 *
 * 现状（修前）：来源 tag 带 cursor-pointer/hover 样式但**零点击处理**；chat 页
 * DocumentPreviewModal 的四个 ref（showPreviewModal/previewLoading/previewDoc/
 * previewContent）只有声明与模板绑定、全树无写入点 → 弹窗永不打开（死接线）。
 * 修复：tag click 冒泡 openSource → 页内拉取文档详情 + 全文（/documents/{id}、
 * /documents/{id}/content）→ 打开弹窗；失败明确报错。
 *
 * 变异点：
 * - 删 ChatMessages 中 tag 的 @click 冒泡 → 「点击来源卡冒泡」用例红；
 * - 删 chat 页 handleOpenSource（或删 refs 写入）→ 「打开弹窗并拉全文」用例红。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import { createI18n } from 'vue-i18n'
import naive, { NDialogProvider } from 'naive-ui'

const { messageSpies } = vi.hoisted(() => ({
  messageSpies: { error: vi.fn(), info: vi.fn(), success: vi.fn(), warning: vi.fn(), loading: vi.fn() },
}))

vi.mock('@/utils/message', () => ({ useDedupedMessage: () => messageSpies }))

vi.mock('@/api/chat', () => ({
  getConversationMessages: vi.fn(),
  clearConversationMessages: vi.fn().mockResolvedValue({ data: { success: true } }),
  updateMessageFeedback: vi.fn().mockResolvedValue({ data: {} }),
  unbindConversationDocs: vi.fn().mockResolvedValue({ data: { success: true } }),
  forkConversation: vi.fn().mockResolvedValue({ data: { success: true, data: {} } }),
  parseUpload: vi.fn().mockResolvedValue({ content: 'x', filename: 'f', chunk_count: 1, file_size: 1 }),
}))

vi.mock('@/api/conversation', () => ({
  getConversations: vi.fn().mockResolvedValue({ data: { data: { data: [], total: 0 } } }),
  deleteConversation: vi.fn().mockResolvedValue(undefined),
  createConversation: vi.fn().mockResolvedValue({ data: { data: {} } }),
  updateConversation: vi.fn().mockResolvedValue({ data: { data: {} } }),
  forkConversation: vi.fn().mockResolvedValue({ data: { success: true, data: {} } }),
  getConversation: vi.fn(),
  getConversationMessages: vi.fn(),
  clearConversationMessages: vi.fn(),
  unbindConversationDocs: vi.fn(),
  updateMessageFeedback: vi.fn(),
}))

vi.mock('@/api/knowledge', () => ({
  uploadKnowledgeBase: vi.fn().mockResolvedValue({ data: { success: true, data: { id: 1 } } }),
  getKnowledgeBase: vi.fn().mockResolvedValue({ data: { data: { status: 'indexed' } } }),
  getDocumentDetail: vi.fn(),
  getDocumentContent: vi.fn(),
  getDocumentChunk: vi.fn(),
}))

vi.mock('@/api/documentPreview', () => ({
  getDocumentPageImage: vi.fn(),
}))

import ChatPage from '../index.vue'
import ChatMessages from '../components/ChatMessages.vue'
import { getDocumentDetail, getDocumentContent, getDocumentChunk } from '@/api/knowledge'
import { getDocumentPageImage } from '@/api/documentPreview'
import { useUserStore } from '@/stores/user'
import type { ChatMessage, KnowledgeSource } from '@/types/chat'

const mockedGetDocument = vi.mocked(getDocumentDetail)
const mockedGetDocumentContent = vi.mocked(getDocumentContent)
const mockedGetDocumentChunk = vi.mocked(getDocumentChunk)
const mockedGetPageImage = vi.mocked(getDocumentPageImage)

// 真实来源形状（chat_service.build_sources_list 逐键对应）：documentId 是文档 id，
// 无 fileId 键——实现按 fileId 取值会在此精确红（实机曾踩：vitest 自造 fileId 掩盖）。
const SOURCE: KnowledgeSource = {
  filename: '架构文档.pdf',
  relevanceScore: 0.82,
  content: '命中的分块内容',
  documentId: 'doc-7',
  hasKeyword: true,
  hasVector: true,
  rewriteHits: 1,
  freshFactor: 1,
}

// ── Part A：ChatMessages 点击来源卡应冒泡 openSource ─────────────────────
const NTagStub = defineComponent({
  name: 'NTag',
  emits: ['click'],
  setup(_, { slots, emit }) {
    return () => h('span', { class: 'n-tag-stub', onClick: () => emit('click') }, slots.default?.())
  },
})
const NPopoverStub = defineComponent({
  name: 'NPopover',
  setup(_, { slots }) {
    return () => h('div', [slots.trigger?.(), slots.default?.()])
  },
})
// E5 起虚拟滚动为 ChatMessages 局部引入（不再经 main.ts 全局注册），测试侧
// 用 vi.mock 把模块替换为直通 stub（按 items 逐项渲染 default slot，语义同旧 stub）。
vi.mock('vue-virtual-scroller', async () => {
  const stubs = await import('@/test-utils/virtualScroller')
  return { DynamicScroller: stubs.DynamicScrollerStub, DynamicScrollerItem: stubs.DynamicScrollerItemStub }
})

const messagesI18n = createI18n({
  legacy: false,
  locale: 'zh',
  messages: {
    zh: {
      chat: {
        sourcesLabel: '来源', sourceDoc: '文档', unknownDoc: '未知文档', noPreview: '无预览',
        relevanceScore: '相关度 {score}', useful: '有用', notUseful: '没用', regenerate: '重新生成',
        backToBottom: '回到底部', welcome: '欢迎', welcomeDesc: '描述', copy: '复制', fork: '分叉',
      },
      onboarding: { welcome: { stepUpload: '传', stepAsk: '问', stepAgent: 'Agent' } },
    },
  },
})

describe('W2-T7 · ChatMessages 来源卡冒泡 openSource', () => {
  it('点击来源 tag：$emit(openSource, source) 携带原始引用对象（修前零点击处理）', async () => {
    const msg: ChatMessage = {
      id: 1, content: '回答', messageType: 'assistant', conversationId: 1,
      sources: [SOURCE],
    }
    const wrapper = mount(ChatMessages, {
      props: { messages: [msg], isLoading: false, showBackToBottom: false, userAvatar: '', suggestions: [] },
      global: {
        plugins: [messagesI18n],
        stubs: {
          Markdown: true, Icon: true, Avatar: true, Button: true,
          Tooltip: true, Tag: NTagStub, Popover: NPopoverStub,
        },
      },
    })

    const tag = wrapper.find('.n-tag-stub')
    expect(tag.exists()).toBe(true)
    await tag.trigger('click')

    const emitted = wrapper.emitted('openSource')
    expect(emitted, '点击来源卡必须冒泡 openSource（修前无任何处理）').toBeTruthy()
    expect(emitted![0][0]).toMatchObject({ documentId: 'doc-7', filename: '架构文档.pdf' })
  })

  it('正文引用 [1] 点击 → openSource 携带 sources[0]（行内引用与来源卡同源）', async () => {
    const msg: ChatMessage = {
      id: 2,
      content: '付款期限为 30 天[1]，另有例外。',
      messageType: 'assistant',
      conversationId: 1,
      sources: [SOURCE],
    }
    const wrapper = mount(ChatMessages, {
      props: { messages: [msg], isLoading: false, showBackToBottom: false, userAvatar: '', suggestions: [] },
      global: {
        plugins: [messagesI18n],
        stubs: {
          Icon: true, Avatar: true, Button: true,
          Tooltip: true, Tag: NTagStub, Popover: NPopoverStub,
        },
      },
    })

    const citation = wrapper.find('.chat-citation')
    expect(citation.exists()).toBe(true)
    await citation.trigger('click')

    expect(wrapper.emitted('openSource')?.[0][0]).toMatchObject({
      documentId: 'doc-7',
      filename: '架构文档.pdf',
    })
  })

  it('引用序号越界：安静忽略，不冒泡 openSource', async () => {
    const msg: ChatMessage = {
      id: 3,
      content: '只有一条来源[9]。',
      messageType: 'assistant',
      conversationId: 1,
      sources: [SOURCE],
    }
    const wrapper = mount(ChatMessages, {
      props: { messages: [msg], isLoading: false, showBackToBottom: false, userAvatar: '', suggestions: [] },
      global: {
        plugins: [messagesI18n],
        stubs: {
          Icon: true, Avatar: true, Button: true,
          Tooltip: true, Tag: NTagStub, Popover: NPopoverStub,
        },
      },
    })

    await wrapper.find('.chat-citation').trigger('click')
    expect(wrapper.emitted('openSource')).toBeUndefined()
  })

  it('终态 sources 只保留被引用项：按原始 rank 映射，而不是数组下标', async () => {
    const msg: ChatMessage = {
      id: 4,
      content: '引用 [2] 与 [4]。',
      messageType: 'assistant',
      conversationId: 1,
      sources: [
        { filename: 'B.pdf', rank: 2, documentId: 'doc-b' },
        { filename: 'D.pdf', rank: 4, documentId: 'doc-d' },
      ],
    }
    const wrapper = mount(ChatMessages, {
      props: { messages: [msg], isLoading: false, showBackToBottom: false, userAvatar: '', suggestions: [] },
      global: {
        plugins: [messagesI18n],
        stubs: {
          Icon: true, Avatar: true, Button: true,
          Tooltip: true, Tag: NTagStub, Popover: NPopoverStub,
        },
      },
    })

    const citations = wrapper.findAll('.chat-citation')
    expect(citations).toHaveLength(2)
    await citations[0].trigger('click')
    await citations[1].trigger('click')

    const emitted = wrapper.emitted('openSource')
    expect(emitted?.[0][0]).toMatchObject({ documentId: 'doc-b', filename: 'B.pdf' })
    expect(emitted?.[1][0]).toMatchObject({ documentId: 'doc-d', filename: 'D.pdf' })
  })
})

// ── Part B：chat 页收到 openSource → 打开预览弹窗并拉取全文 ──────────────
const MsgStub = defineComponent({
  name: 'ChatMessages',
  emits: ['openSource', 'scroll', 'scrollToBottom', 'useSuggestion', 'onboardingStep', 'feedback', 'copy', 'regenerate', 'fork'],
  setup() {
    return () => h('div', { class: 'msg-stub' })
  },
})
const PreviewStub = defineComponent({
  name: 'DocumentPreviewModal',
  props: {
    show: Boolean,
    loading: Boolean,
    doc: Object,
    content: String,
    textProvenance: String,
    truncated: Boolean,
    focusText: String,
    pageNumber: Number,
    anchorBboxes: Array,
    sectionPath: String,
    pdfPageImage: Object,
    pdfLoading: Boolean,
    pdfError: String,
  },
  emits: ['update:show', 'download', 'changePage'],
  setup() {
    return () => h('div', { class: 'preview-stub' })
  },
})

const pageI18n = createI18n({
  legacy: false,
  locale: 'zh',
  missingWarn: false,
  fallbackWarn: false,
  messages: { zh: { chat: { sourcePreviewFailed: '原文加载失败' }, common: {} } },
})

async function mountChat() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/chat', name: 'Chat', component: { template: '<div />' } },
      { path: '/login', name: 'Login', component: { template: '<div />' } },
    ],
  })
  await router.push('/chat')
  await router.isReady()
  const pinia = createPinia()
  setActivePinia(pinia)
  const userStore = useUserStore()
  userStore.userInfo = { id: 1, username: 'u' } as never
  const Host = defineComponent({
    setup() {
      return () => h(NDialogProvider, null, { default: () => h(ChatPage) })
    },
  })
  const wrapper = mount(Host, {
    global: {
      plugins: [naive, pinia, router, pageI18n],
      stubs: {
        ChatSidebar: true,
        ChatMessages: MsgStub,
        ChatInput: true,
        ChatHeader: true,
        DocumentPreviewModal: PreviewStub,
        DebugPanel: true,
      },
    },
  })
  await flushPromises()
  await flushPromises()
  return wrapper
}

describe('W2-T7 · chat 页来源卡 → 原文预览接通', () => {
  beforeEach(() => {
    localStorage.setItem('docmind_token', 'tok') // onMounted token 门（先例 chatLoadConversation）
    messageSpies.error.mockClear()
    mockedGetDocument.mockReset()
    mockedGetDocumentContent.mockReset()
    mockedGetDocumentChunk.mockReset()
  })

  it('openSource → 拉取文档详情+全文，打开弹窗并填充内容（修前四 ref 无写入点）', async () => {
    mockedGetDocument.mockResolvedValue({
      data: {
        success: true,
        data: {
          id: 'doc-7', title: '架构文档', filename: '架构文档.pdf', file_size: 2048,
          file_type: 'pdf', status: 'indexed', created_at: '2026-10-01T00:00:00',
          description: '描述', keywords: ['架构'], upload_source: '知识库上传',
        },
      },
    } as never)
    mockedGetDocumentContent.mockResolvedValue({
      data: {
        success: true,
        data: {
          id: 'doc-7',
          filename: '架构文档.pdf',
          content: '全文内容甲',
          summary: '摘要',
          suggested_tags: ['tag'],
          text_provenance: 'mixed',
          truncated: true,
        },
      },
    } as never)

    const wrapper = await mountChat()
    wrapper.findComponent(MsgStub).vm.$emit('openSource', SOURCE)
    await flushPromises()
    await flushPromises()

    expect(mockedGetDocument).toHaveBeenCalledWith('doc-7')
    expect(mockedGetDocumentContent).toHaveBeenCalledWith('doc-7')

    const modal = wrapper.findComponent(PreviewStub)
    expect(modal.props('show')).toBe(true)
    expect(modal.props('loading')).toBe(false)
    expect(modal.props('content')).toBe('全文内容甲')
    // 原文口径与截断从 API 透传到弹窗，不能被前端丢弃。
    expect(modal.props('textProvenance')).toBe('mixed')
    expect(modal.props('truncated')).toBe(true)
    expect(modal.props('doc')).toMatchObject({ id: 'doc-7', filename: '架构文档.pdf', source: '知识库上传', summary: '摘要' })
    expect(messageSpies.error).not.toHaveBeenCalled()
  })

  it('连续打开两个来源：慢的旧请求不得覆盖新来源的正文与口径', async () => {
    let resolveSlowDoc!: (value: unknown) => void
    let resolveSlowContent!: (value: unknown) => void
    const slowDoc = new Promise((resolve) => { resolveSlowDoc = resolve })
    const slowContent = new Promise((resolve) => { resolveSlowContent = resolve })

    mockedGetDocument
      .mockImplementationOnce(() => slowDoc as never)
      .mockResolvedValueOnce({
        data: { success: true, data: { id: 'doc-8', filename: '新文档.pdf' } },
      } as never)
    mockedGetDocumentContent
      .mockImplementationOnce(() => slowContent as never)
      .mockResolvedValueOnce({
        data: {
          success: true,
          data: {
            id: 'doc-8',
            filename: '新文档.pdf',
            content: '新文档正文',
            text_provenance: 'parser_original',
            truncated: false,
          },
        },
      } as never)

    const wrapper = await mountChat()
    const messages = wrapper.findComponent(MsgStub)
    messages.vm.$emit('openSource', SOURCE)
    await nextTick()
    messages.vm.$emit('openSource', { ...SOURCE, documentId: 'doc-8', filename: '新文档.pdf' })
    await flushPromises()
    await flushPromises()

    // 慢请求最后返回：旧来源内容/标题/口径都不得回写。
    resolveSlowDoc({ data: { success: true, data: { id: 'doc-7', filename: '旧文档.pdf' } } })
    resolveSlowContent({
      data: {
        success: true,
        data: {
          id: 'doc-7',
          filename: '旧文档.pdf',
          content: '旧文档正文',
          text_provenance: 'legacy_unverified',
          truncated: true,
        },
      },
    })
    await flushPromises()

    const modal = wrapper.findComponent(PreviewStub)
    expect(modal.props('content')).toBe('新文档正文')
    expect(modal.props('doc')).toMatchObject({ id: 'doc-8', filename: '新文档.pdf' })
    expect(modal.props('textProvenance')).toBe('parser_original')
    expect(modal.props('truncated')).toBe(false)
    expect(modal.props('loading')).toBe(false)
    expect(messageSpies.error).not.toHaveBeenCalled()
  })

  it('全文接口失败：明确报错、弹窗不 silent（loading 收敛）', async () => {
    mockedGetDocument.mockResolvedValue({
      data: { success: true, data: { id: 'doc-7', filename: '架构文档.pdf' } },
    } as never)
    mockedGetDocumentContent.mockRejectedValue(new Error('boom'))

    const wrapper = await mountChat()
    wrapper.findComponent(MsgStub).vm.$emit('openSource', SOURCE)
    await flushPromises()
    await flushPromises()

    expect(messageSpies.error).toHaveBeenCalled()
    const modal = wrapper.findComponent(PreviewStub)
    expect(modal.props('show')).toBe(true)
    expect(modal.props('loading')).toBe(false)
  })

  it('无 documentId 的引用：不请求、不开弹窗（防御空引用）', async () => {
    const wrapper = await mountChat()
    wrapper.findComponent(MsgStub).vm.$emit('openSource', { filename: 'x', relevanceScore: 0 })
    await flushPromises()

    expect(mockedGetDocument).not.toHaveBeenCalled()
    expect(wrapper.findComponent(PreviewStub).props('show')).toBe(false)
  })

  it('带 chunkId 的来源：并行取回分块原文并传给弹窗高亮定位', async () => {
    mockedGetDocument.mockResolvedValue({
      data: { success: true, data: { id: 'doc-7', filename: '架构文档.pdf' } },
    } as never)
    mockedGetDocumentContent.mockResolvedValue({
      data: {
        success: true,
        data: {
          id: 'doc-7',
          filename: '架构文档.pdf',
          content: '全文内容甲。命中片段乙。全文内容丙。',
          text_provenance: 'parser_original',
          truncated: false,
        },
      },
    } as never)
    mockedGetDocumentChunk.mockResolvedValue({
      data: {
        success: true,
        data: {
          chunk_id: 'chunk-1',
          chunk_index: 2,
          text: '命中片段乙。',
          text_provenance: 'parser_original',
          page_number: 3,
        },
      },
    } as never)

    const wrapper = await mountChat()
    wrapper.findComponent(MsgStub).vm.$emit('openSource', { ...SOURCE, chunkId: 'doc-7_chunk-1' })
    await flushPromises()
    await flushPromises()

    // 复合 id 原样交给后端（后端负责兼容 {documentId}_{chunkId}）。
    expect(mockedGetDocumentChunk).toHaveBeenCalledWith('doc-7', 'doc-7_chunk-1', { silent: true })
    const modal = wrapper.findComponent(PreviewStub)
    expect(modal.props('show')).toBe(true)
    expect(modal.props('content')).toBe('全文内容甲。命中片段乙。全文内容丙。')
    expect(modal.props('focusText')).toBe('命中片段乙。')
    expect(messageSpies.error).not.toHaveBeenCalled()
  })

  it('分块接口失败：降级为普通全文预览，不打断弹窗也不报错', async () => {
    mockedGetDocument.mockResolvedValue({
      data: { success: true, data: { id: 'doc-7', filename: '架构文档.pdf' } },
    } as never)
    mockedGetDocumentContent.mockResolvedValue({
      data: {
        success: true,
        data: {
          id: 'doc-7',
          filename: '架构文档.pdf',
          content: '全文内容甲',
          text_provenance: 'legacy_unverified',
          truncated: false,
        },
      },
    } as never)
    mockedGetDocumentChunk.mockRejectedValue(new Error('404'))

    const wrapper = await mountChat()
    wrapper.findComponent(MsgStub).vm.$emit('openSource', { ...SOURCE, chunkId: 'gone' })
    await flushPromises()
    await flushPromises()

    const modal = wrapper.findComponent(PreviewStub)
    expect(modal.props('show')).toBe(true)
    expect(modal.props('content')).toBe('全文内容甲')
    expect(modal.props('focusText')).toBe('')
    expect(messageSpies.error).not.toHaveBeenCalled()
  })

  it('无 chunkId 的历史来源：不请求分块接口', async () => {
    mockedGetDocument.mockResolvedValue({
      data: { success: true, data: { id: 'doc-7', filename: '架构文档.pdf' } },
    } as never)
    mockedGetDocumentContent.mockResolvedValue({
      data: { success: true, data: { content: '全文', text_provenance: 'parser_original' } },
    } as never)

    const wrapper = await mountChat()
    wrapper.findComponent(MsgStub).vm.$emit('openSource', SOURCE)
    await flushPromises()
    await flushPromises()

    expect(mockedGetDocumentChunk).not.toHaveBeenCalled()
    expect(wrapper.findComponent(PreviewStub).props('focusText')).toBe('')
  })

  it('连续点击：慢的旧分块请求不得覆盖新来源的高亮片段', async () => {
    let resolveSlowChunk!: (value: unknown) => void
    const slowChunk = new Promise((resolve) => { resolveSlowChunk = resolve })
    mockedGetDocument.mockResolvedValue({
      data: { success: true, data: { id: 'doc-8', filename: '新文档.pdf' } },
    } as never)
    mockedGetDocumentContent.mockResolvedValue({
      data: { success: true, data: { content: '新文档正文', text_provenance: 'parser_original' } },
    } as never)
    mockedGetDocumentChunk.mockImplementation((((
      _docId: string,
      chunkId: string
    ) =>
      chunkId === 'old-chunk'
        ? slowChunk
        : Promise.resolve({
            data: { success: true, data: { text: '新片段', text_provenance: 'parser_original' } },
          })) as never))

    const wrapper = await mountChat()
    const messages = wrapper.findComponent(MsgStub)
    messages.vm.$emit('openSource', { ...SOURCE, chunkId: 'old-chunk' })
    await nextTick()
    messages.vm.$emit('openSource', {
      ...SOURCE,
      documentId: 'doc-8',
      filename: '新文档.pdf',
      chunkId: 'new-chunk',
    })
    await flushPromises()
    await flushPromises()

    resolveSlowChunk({
      data: { success: true, data: { text: '旧片段', text_provenance: 'parser_original' } },
    })
    await flushPromises()

    const modal = wrapper.findComponent(PreviewStub)
    expect(modal.props('focusText')).toBe('新片段')
    expect(modal.props('content')).toBe('新文档正文')
    expect(messageSpies.error).not.toHaveBeenCalled()
  })

  it('PDF 来源点击拉取原页图并透传 bbox/sectionPath，快速切页丢弃慢响应', async () => {
    let resolveSlowPage!: (value: unknown) => void
    const slowPage = new Promise((resolve) => { resolveSlowPage = resolve })
    mockedGetDocument.mockResolvedValue({
      data: { success: true, data: { id: 'doc-pdf', filename: 'contract.pdf', file_type: 'pdf' } },
    } as never)
    mockedGetDocumentContent.mockResolvedValue({
      data: { success: true, data: { content: '全文', text_provenance: 'parser_original' } },
    } as never)
    mockedGetDocumentChunk.mockResolvedValue({
      data: {
        success: true,
        data: {
          text: '违约金条款',
          text_provenance: 'parser_original',
          page_number: 2,
          section_path: '第三章 > 第五条',
          anchor_bboxes: [{ page: 2, x0: 0.1, y0: 0.2, x1: 0.7, y1: 0.3 }],
        },
      },
    } as never)
    mockedGetPageImage.mockImplementation(((_docId: string, page: number) =>
      page === 2
        ? slowPage
        : Promise.resolve({
            data: {
              success: true,
              data: {
                document_id: 'doc-pdf',
                page_number: 3,
                page_count: 5,
                width: 800,
                height: 1200,
                content_type: 'image/png',
                image_base64: 'iVBORw0KGgo=',
              },
            },
          })) as never)

    const wrapper = await mountChat()
    wrapper.findComponent(MsgStub).vm.$emit('openSource', {
      ...SOURCE,
      documentId: 'doc-pdf',
      filename: 'contract.pdf',
      chunkId: 'c1',
      pageNumber: 2,
    })
    await flushPromises()
    await flushPromises()

    const modal = wrapper.findComponent(PreviewStub)
    expect(mockedGetPageImage).toHaveBeenCalledWith('doc-pdf', 2, { silent: true })
    expect(modal.props('sectionPath')).toBe('第三章 > 第五条')
    expect(modal.props('anchorBboxes')).toEqual([{ page: 2, x0: 0.1, y0: 0.2, x1: 0.7, y1: 0.3 }])

    modal.vm.$emit('changePage', 3)
    await flushPromises()
    resolveSlowPage({
      data: {
        success: true,
        data: {
          document_id: 'doc-pdf',
          page_number: 2,
          page_count: 5,
          width: 800,
          height: 1200,
          content_type: 'image/png',
          image_base64: 'OLD_PAGE_IMG',
        },
      },
    })
    await flushPromises()
    expect(modal.props('pageNumber')).toBe(3)
    expect((modal.props('pdfPageImage') as { page_number?: number })?.page_number).toBe(3)
  })
})

/**
 * 变异点（Phase 3A ChatMessages 逐断言证据核验徽标与面板）：
 * - 未渲染 claim-grounding-badge 或漏计 supported/partial/unsupported 计数；
 * - 点击徽标未展开 claim-grounding-panel；
 * - 面板内点击 [n] 未 emit openSource 定位对应来源。
 */
describe('Phase 3A · ChatMessages 逐断言核验徽标与面板', () => {
  it('显示核验汇总徽标，展开展示每条断言状态并支持点击 [n] 打开来源', async () => {
    const src1: KnowledgeSource = { ...SOURCE, rank: 1, documentId: 'doc-1', filename: '合同.pdf' }
    const msg: ChatMessage = {
      id: 'm-ground',
      content: '违约金为 5% [1]。',
      messageType: 'assistant',
      conversationId: 1,
      sources: [src1],
      claimGrounding: {
        status: 'partial',
        mode: 'strict',
        total_claims: 2,
        supported_count: 1,
        partial_count: 0,
        unsupported_count: 1,
        truncated: false,
        claims: [
          {
            index: 1,
            text: '违约金为 5%',
            status: 'supported',
            reason: 'grounded',
            cited_ranks: [1],
            matched_ranks: [1],
            overlap: 0.85,
            unmatched_anchors: [],
          },
          {
            index: 2,
            text: '赔付上限为 20%',
            status: 'unsupported',
            reason: 'numeric_mismatch',
            cited_ranks: [1],
            matched_ranks: [],
            overlap: 0.6,
            unmatched_anchors: ['20%'],
          },
        ],
      },
    }
    const wrapper = mount(ChatMessages, {
      props: {
        messages: [msg],
        isLoading: false,
        showBackToBottom: false,
        suggestions: [],
      },
      global: {
        plugins: [naive, messagesI18n],
        stubs: {
          Markdown: true,
          NTag: NTagStub,
          NPopover: NPopoverStub,
          NTooltip: { template: '<div><slot name="trigger" /><slot /></div>' },
        },
      },
    })
    await flushPromises()

    const badge = wrapper.find('[data-testid="claim-grounding-badge"]')
    expect(badge.exists()).toBe(true)
    expect(wrapper.find('[data-testid="claim-grounding-panel"]').exists()).toBe(false)

    await badge.trigger('click')
    await nextTick()
    const panel = wrapper.find('[data-testid="claim-grounding-panel"]')
    expect(panel.exists()).toBe(true)
    expect(panel.text()).toContain('违约金为 5%')
    expect(panel.text()).toContain('赔付上限为 20%')

    await panel.find('[data-testid="claim-citation-link"]').trigger('click')
    expect(wrapper.emitted('openSource')?.[0]).toEqual([src1])
  })
})

