/**
 * 原文预览提示：legacy/mixed 与截断必须在弹窗可见。
 *
 * 背景：预览接口曾直接拼接增强后的 chunk_text 并静默截断；用户会把系统生成
 * 的背景摘要当成合同/制度原文。现在服务端返回 text_provenance/truncated，
 * 弹窗必须如实展示，不能只在 API 层「有字段」而界面沉默。
 */
import { afterEach, describe, expect, it } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import naive from 'naive-ui'
import { createI18n } from 'vue-i18n'
import zh from '@/locales/zh'
import DocumentPreviewModal from '../components/DocumentPreviewModal.vue'

enableAutoUnmount(afterEach)
const i18n = createI18n({
  legacy: false,
  locale: 'zh',
  missingWarn: false,
  fallbackWarn: false,
  messages: { zh },
})

async function mountModal(extra: Record<string, unknown> = {}) {
  const wrapper = mount(DocumentPreviewModal, {
    props: {
      show: true,
      loading: false,
      content: '正文内容',
      ...extra,
    },
    global: {
      plugins: [naive, i18n],
      stubs: { teleport: true },
    },
  })
  await flushPromises()
  await nextTick()
  return wrapper
}

describe('DocumentPreviewModal 原文口径提示', () => {
  it.each(['legacy_unverified', 'mixed'])('%s 显示原文缺失警告', async (prov) => {
    const wrapper = await mountModal({ textProvenance: prov })

    const alert = wrapper.find('[data-testid="chat-preview-provenance"]')
    expect(alert.exists()).toBe(true)
    expect(alert.text()).toContain('不能直接作为原文证据')
  })

  it('parser_original 不显示原文缺失警告', async () => {
    const wrapper = await mountModal({ textProvenance: 'parser_original' })

    expect(wrapper.find('[data-testid="chat-preview-provenance"]').exists()).toBe(false)
  })

  it('旧后端/回滚缺失 provenance：有内容即按不可信提示（fail-closed）', async () => {
    const wrapper = await mountModal({})

    const alert = wrapper.find('[data-testid="chat-preview-provenance"]')
    expect(alert.exists()).toBe(true)
    expect(alert.text()).toContain('不能直接作为原文证据')
  })

  it('无内容时不显示原文缺失警告', async () => {
    const wrapper = await mountModal({ content: '' })

    expect(wrapper.find('[data-testid="chat-preview-provenance"]').exists()).toBe(false)
  })

  it('truncated=true 显示截断提示，false 不显示', async () => {
    const truncated = await mountModal({ textProvenance: 'parser_original', truncated: true })
    expect(truncated.find('[data-testid="chat-preview-truncated"]').text()).toContain('已截断')

    const full = await mountModal({ textProvenance: 'parser_original', truncated: false })
    expect(full.find('[data-testid="chat-preview-truncated"]').exists()).toBe(false)
  })
})

describe('DocumentPreviewModal 引用分块定位', () => {
  it('focusText 命中时高亮该片段，正文其余部分保持可见', async () => {
    const wrapper = await mountModal({
      textProvenance: 'parser_original',
      content: '前文。命中片段。后文。',
      focusText: '命中片段。'
    })

    const mark = wrapper.find('[data-testid="chat-preview-focus"]')
    expect(mark.exists()).toBe(true)
    expect(mark.text()).toBe('命中片段。')
    // 高亮不改变正文内容（不丢前文/后文）。
    expect(wrapper.text()).toContain('前文。命中片段。后文。')
  })

  it('focusText 不在正文（截断或旧数据）：安静降级，不高亮不报错', async () => {
    const wrapper = await mountModal({ content: '正文内容', focusText: '找不到的片段' })

    expect(wrapper.find('[data-testid="chat-preview-focus"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('正文内容')
  })

  it('块文本带首尾空白时退回 trim 形态仍能定位', async () => {
    const wrapper = await mountModal({ content: '甲 命中 乙', focusText: '\n命中\n' })

    expect(wrapper.find('[data-testid="chat-preview-focus"]').text()).toBe('命中')
  })

  it('内容按纯文本渲染，不执行 HTML（锁定不得改用 v-html）', async () => {
    const payload = '<img src=x onerror="window.__xss=1">命中片段'
    const wrapper = await mountModal({ content: `前置 ${payload} 后置`, focusText: payload })

    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.text()).toContain(payload)
    expect(wrapper.find('[data-testid="chat-preview-focus"]').text()).toBe(payload)
  })
})

describe('DocumentPreviewModal 在新页打开', () => {
  it('点击按钮发出 openInPage 事件（路由由 chat 页负责）', async () => {
    const wrapper = await mountModal({ doc: { id: 'doc-1', filename: 'a.pdf' } })

    await wrapper.find('[data-testid="open-in-document-page"]').trigger('click')

    expect(wrapper.emitted('openInPage')).toHaveLength(1)
  })
})

/**
 * 变异点（Phase 3A PDF bbox 分屏高亮抽屉）：
 * - 未按当前 pageNumber 过滤 anchorBboxes → 误绘制跨页高亮框；
 * - 未 clamp [0, 1] 百分比定位 → 叠框溢出 PDF 画布；
 * - 未校验 PNG base64 内容 → 恶意字符串注入 <img src=...>；
 * - 视图切换 / 缩放 / 翻页未生效或未 emit changePage → 抽屉交互失效；
 * - anchorBboxes 为空时伪造高亮框或缺失诚实提示 → 误导用户。
 */
describe('DocumentPreviewModal Phase 3A PDF bbox 分屏高亮抽屉', () => {
  const samplePdfImage = {
    document_id: 'doc-pdf',
    page_number: 2,
    page_count: 5,
    width: 1000,
    height: 1400,
    content_type: 'image/png' as const,
    image_base64: 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==',
  }

  it('仅渲染匹配当前页码的归一化 bbox 高亮框并展示章节路径面包屑', async () => {
    const wrapper = await mountModal({
      doc: { id: 'doc-pdf', filename: 'contract.pdf', file_type: 'pdf' },
      content: '违约金为 5%',
      textProvenance: 'parser_original',
      pageNumber: 2,
      sectionPath: '第三章 > 第五条',
      pdfPageImage: samplePdfImage,
      anchorBboxes: [
        { page: 2, x0: 0.1, y0: 0.2, x1: 0.6, y1: 0.25 },
        { page: 3, x0: 0.1, y0: 0.4, x1: 0.8, y1: 0.45 }, // other page -> hidden
        { page: 2, x0: -0.2, y0: 0.8, x1: 1.5, y1: 0.9 }, // clamped
      ],
    })

    expect(wrapper.find('[data-testid="preview-section-path"]').text()).toContain('第三章 > 第五条')
    expect(wrapper.find('[data-testid="pdf-bbox-stage"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pdf-no-bbox-hint"]').exists()).toBe(false)
    expect(wrapper.find('img').attributes('src')).toBe(`data:image/png;base64,${samplePdfImage.image_base64}`)
    const boxes = wrapper.findAll('[data-testid="pdf-bbox-highlight"]')
    expect(boxes).toHaveLength(2)
    expect(boxes[0].attributes('style')).toContain('left: 10%')
    expect(boxes[0].attributes('style')).toContain('top: 20%')
    expect(boxes[0].attributes('style')).toContain('width: 50%')
    expect(boxes[0].attributes('style')).toContain('height: 5%')
    expect(boxes[1].attributes('style')).toContain('left: 0%')
    expect(boxes[1].attributes('style')).toContain('width: 100%')
  })

  it('过滤 NaN/Inf/零面积/反转坐标并钳位 y 轴', async () => {
    const wrapper = await mountModal({
      doc: { id: 'doc-pdf', filename: 'contract.pdf', file_type: 'pdf' },
      content: '正文',
      textProvenance: 'parser_original',
      pageNumber: 2,
      pdfPageImage: samplePdfImage,
      anchorBboxes: [
        { page: 2, x0: 0.7, y0: -0.1, x1: 0.2, y1: 1.2 }, // reversed x + y clamp
        { page: 2, x0: 0.2, y0: 0.2, x1: 0.2, y1: 0.5 }, // zero width
        { page: 2, x0: -0.5, y0: 0.2, x1: -0.1, y1: 0.5 }, // post-clamp zero area
        { page: 2, x0: Number.NaN, y0: 0.2, x1: 0.5, y1: 0.5 },
        { page: 2, x0: 0.1, y0: Number.POSITIVE_INFINITY, x1: 0.5, y1: 0.5 },
      ],
    })
    const boxes = wrapper.findAll('[data-testid="pdf-bbox-highlight"]')
    expect(boxes).toHaveLength(1)
    expect(boxes[0].attributes('style')).toContain('left: 20%')
    expect(boxes[0].attributes('style')).toContain('top: 0%')
    expect(boxes[0].attributes('style')).toContain('width: 50%')
    expect(boxes[0].attributes('style')).toContain('height: 100%')
  })

  it('支持视图切换（split/pdf/text）、缩放上下限、翻页边界与重置', async () => {
    const wrapper = await mountModal({
      doc: { id: 'doc-pdf', filename: 'contract.pdf', file_type: 'pdf' },
      content: '合同正文',
      textProvenance: 'parser_original',
      pageNumber: 2,
      pdfPageImage: samplePdfImage,
      anchorBboxes: [{ page: 4, x0: 0.1, y0: 0.2, x1: 0.5, y1: 0.3 }], // other page only
    })

    expect(wrapper.find('[data-testid="preview-view-mode"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pdf-no-bbox-hint"]').exists()).toBe(true)

    await wrapper.find('[data-testid="pdf-page-next"]').trigger('click')
    expect(wrapper.emitted('changePage')?.[0]).toEqual([3])
    await wrapper.find('[data-testid="pdf-page-prev"]').trigger('click')
    expect(wrapper.emitted('changePage')?.[1]).toEqual([1])

    await wrapper.find('[data-testid="pdf-zoom-in"]').trigger('click')
    expect(wrapper.find('[data-testid="pdf-zoom-value"]').text()).toContain('125%')
    expect(wrapper.find('[data-testid="pdf-bbox-stage"]').attributes('style')).toContain('width: 125%')
    await wrapper.find('[data-testid="pdf-zoom-in"]').trigger('click')
    expect(wrapper.find('[data-testid="pdf-zoom-in"]').attributes('disabled')).toBeDefined()
    await wrapper.find('[data-testid="pdf-zoom-out"]').trigger('click')
    await wrapper.find('[data-testid="pdf-zoom-out"]').trigger('click')
    await wrapper.find('[data-testid="pdf-zoom-out"]').trigger('click')
    expect(wrapper.find('[data-testid="pdf-zoom-value"]').text()).toContain('75%')
    expect(wrapper.find('[data-testid="pdf-zoom-out"]').attributes('disabled')).toBeDefined()

    await wrapper.find('[data-testid="preview-mode-text"]').trigger('click')
    expect(wrapper.find('[data-testid="pdf-bbox-stage"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('合同正文')
    await wrapper.find('[data-testid="preview-mode-pdf"]').trigger('click')
    expect(wrapper.find('[data-testid="pdf-bbox-stage"]').exists()).toBe(true)
    expect(wrapper.find('.markdown-body').exists()).toBe(false)
    await wrapper.find('[data-testid="preview-mode-split"]').trigger('click')
    expect(wrapper.find('[data-testid="pdf-bbox-stage"]').exists()).toBe(true)
    expect(wrapper.find('.markdown-body').exists()).toBe(true)

    // doc change resets zoom and view mode
    await wrapper.find('[data-testid="preview-mode-pdf"]').trigger('click')
    await wrapper.find('[data-testid="pdf-zoom-in"]').trigger('click')
    await wrapper.setProps({ doc: { id: 'doc-pdf-2', filename: 'other.pdf', file_type: 'pdf' } })
    await nextTick()
    expect(wrapper.find('[data-testid="pdf-zoom-value"]').text()).toContain('100%')
    expect(wrapper.find('.markdown-body').exists()).toBe(true)

    // Page boundary disable checks
    await wrapper.setProps({ pageNumber: 1 })
    expect(wrapper.find('[data-testid="pdf-page-prev"]').attributes('disabled')).toBeDefined()
    await wrapper.setProps({ pageNumber: 5 })
    expect(wrapper.find('[data-testid="pdf-page-next"]').attributes('disabled')).toBeDefined()
  })

  it('非 PDF 文档隐藏视图切换与页码徽标，pdfError 时隐藏无坐标提示与空态', async () => {
    const txtWrapper = await mountModal({
      doc: { id: 'doc-txt', filename: 'notes.txt', file_type: 'txt' },
      content: '纯文本',
      textProvenance: 'parser_original',
    })
    expect(txtWrapper.find('[data-testid="preview-view-mode"]').exists()).toBe(false)
    expect(txtWrapper.text()).not.toContain('第 1 页')

    const errWrapper = await mountModal({
      doc: { id: 'doc-pdf', filename: 'contract.pdf', file_type: 'pdf' },
      content: '正文',
      textProvenance: 'parser_original',
      pageNumber: 1,
      pdfError: '加载失败',
      pdfPageImage: null,
    })
    expect(errWrapper.find('[data-testid="pdf-render-error"]').text()).toContain('加载失败')
    expect(errWrapper.find('[data-testid="pdf-no-bbox-hint"]').exists()).toBe(false)
    expect(errWrapper.find('[data-testid="pdf-bbox-stage"]').exists()).toBe(false)
  })

  it('拒绝非法非 base64、空白字符与非 PNG content_type 图片载荷（XSS 守门）', async () => {
    for (const badPayload of [
      { ...samplePdfImage, image_base64: '" onerror="alert(1)' },
      { ...samplePdfImage, content_type: 'image/svg+xml' as never },
      { ...samplePdfImage, image_base64: '' },
      { ...samplePdfImage, image_base64: 'YWJj\nZGVm' },
      { ...samplePdfImage, image_base64: 'data:image/svg+xml;base64,PHN2Zz4=' },
    ]) {
      const wrapper = await mountModal({
        doc: { id: 'doc-pdf', filename: 'contract.pdf', file_type: 'pdf' },
        content: '合同正文',
        textProvenance: 'parser_original',
        pageNumber: 2,
        pdfPageImage: badPayload,
      })
      expect(wrapper.find('img').exists()).toBe(false)
    }
  })
})

