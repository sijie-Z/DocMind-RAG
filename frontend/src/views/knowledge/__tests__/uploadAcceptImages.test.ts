/**
 * 上传组件 accept 放行图片判别用例（图片 OCR 支线配套，协调者追加）。
 *
 * 变更：accept 在原有文档格式基础上补位图扩展名
 *   .png,.jpg,.jpeg,.webp,.bmp（后端解析支持由 OCR 支线提供，前端只管放行）；
 *   dragHint 四语同步提到"图片"。
 *
 * 变异点：从 accept 里去掉任一图片扩展名（或还原提示文案）→ 对应用例精确红。
 */
import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { defineComponent, h } from 'vue'
import { NUpload } from 'naive-ui'

import UploadPanel from '../components/KnowledgeUploadPanel.vue'
import zh from '@/locales/zh'

const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh } })

// 批次 52：naive-ui 改为 SFC 本地导入后，真实 NDrawer 会把内容 teleport 到 body，
// wrapper 作用域查询不到；用直通 stub 让弹层内容保持内联（只影响本用例的 DOM 查询）。
const InlineStub = (name: string) =>
  defineComponent({ name, setup(_, { slots }) { return () => h('div', slots.default?.()) } })

function mountPanel() {
  return mount(UploadPanel, {
    props: {
      showUploadModal: true,
      showTaskList: false,
      uploading: false,
      fileList: [],
      uploadForm: { title: '', tags: [], description: '' },
      tagOptions: [],
      canUpload: false,
      activeTasks: [],
    },
    global: {
      plugins: [i18n],
      // n-upload 生产由 app.use(naive) 全局注册；注册真组件以渲染 accept 输入框
      components: { NUpload },
      stubs: {
        Modal: InlineStub('Modal'),
        Drawer: InlineStub('Drawer'),
        DrawerContent: InlineStub('DrawerContent'),
      },
    },
  })
}

describe('KnowledgeUploadPanel · accept 放行图片（OCR 支线配套）', () => {
  it('原有文档格式保持 + 补位图扩展名（png/jpg/jpeg/webp/bmp）', () => {
    const wrapper = mountPanel()
    const input = wrapper.find('input[type="file"]')
    expect(input.exists()).toBe(true)

    const accept = input.attributes('accept') || ''
    // 精确 token（子串匹配会把 .xlsx 误当 .xls）
    const tokens = accept.split(',').map((s) => s.trim())
    for (const ext of ['.pdf', '.docx', '.xlsx', '.pptx', '.txt', '.md', '.csv']) {
      expect(tokens).toContain(ext)
    }
    // 旧版二进制 Office 不再提供（解析链不支持）
    expect(tokens).not.toContain('.xls')
    expect(tokens).not.toContain('.doc')
    // 位图 6 项（含后端已支持的 GIF）
    for (const ext of ['.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp']) {
      expect(tokens).toContain(ext)
    }
  })

  it('拖拽提示文案同步提到"图片"', () => {
    const wrapper = mountPanel()
    expect(wrapper.text()).toContain('图片')
  })
})
