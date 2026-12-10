/**
 * 会话工作区面板（批次五十八）：真实 API 数据驱动的文件树/预览/上传/重命名/
 * 删除/配额错误；HTML/SVG 只进 sandbox iframe。
 *
 * 变异点：
 * - 列表不渲染 API 返回的文件 → 「渲染文件树」红；
 * - 预览不走向量路径 → 「预览正文」红；
 * - 上传不走 multipart 接口 → 「上传」红；
 * - 配额错误不展示 → 「配额错误」红；
 * - HTML 用 v-html 直接插入 → sandbox iframe 断言红。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import i18n from '@/locales'

const { listMock, fetchContentMock, uploadMock, renameMock, removeMock } = vi.hoisted(() => ({
  listMock: vi.fn(),
  fetchContentMock: vi.fn(),
  uploadMock: vi.fn(),
  renameMock: vi.fn(),
  removeMock: vi.fn(),
}))

vi.mock('@/api/workspaces', () => ({
  workspacesApi: {
    list: listMock,
    usage: vi.fn(),
    write: vi.fn(),
    upload: uploadMock,
    rename: renameMock,
    remove: removeMock,
    fetchContent: fetchContentMock,
  },
}))

import WorkspacePanel from '../WorkspacePanel.vue'
import type { WorkspaceFileItem } from '@/types/workspace'

function file(overrides: Partial<WorkspaceFileItem> = {}): WorkspaceFileItem {
  return {
    id: 'f1',
    path: 'notes/a.md',
    size: 5,
    sha256: 'a'.repeat(64),
    mime_type: 'text/markdown; charset=utf-8',
    status: 'active',
    created_at: '2026-12-10T00:00:00',
    updated_at: '2026-12-10T00:00:00',
    ...overrides,
  }
}

function listResponse(items: WorkspaceFileItem[]) {
  return {
    data: {
      success: true,
      data: {
        items,
        total: items.length,
        usage: {
          organization: { bytes: 5, files: 1, max_bytes: 2048, max_files: 100 },
          session: { bytes: 5, files: 1, max_bytes: 1024, max_files: 50 },
          max_file_bytes: 512,
        },
      },
    },
  }
}

function textResponse(text: string, ok = true): Response {
  return {
    ok,
    text: async () => text,
    blob: async () => new Blob([text]),
  } as unknown as Response
}

function mountPanel() {
  return mount(WorkspacePanel, {
    props: { sessionId: 'sess-1' },
    global: { plugins: [i18n] },
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  URL.createObjectURL = vi.fn(() => 'blob:mock')
  URL.revokeObjectURL = vi.fn()
  listMock.mockResolvedValue(listResponse([file()]))
  fetchContentMock.mockResolvedValue(textResponse('# hello'))
})

describe('WorkspacePanel', () => {
  it('渲染文件树与用量（真实 API 数据）', async () => {
    const wrapper = mountPanel()
    await flushPromises()
    expect(listMock).toHaveBeenCalledWith('sess-1', { limit: 500 })
    expect(wrapper.find('[data-testid="workspace-dir-notes"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="workspace-file-notes/a.md"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="workspace-usage"]').text()).toContain('5 B')
  })

  it('点击文件通过认证代理拉正文并预览', async () => {
    listMock.mockResolvedValue(listResponse([file({ mime_type: 'text/plain' })]))
    const wrapper = mountPanel()
    await flushPromises()
    await wrapper.find('[data-testid="workspace-file-notes/a.md"]').trigger('click')
    await flushPromises()
    expect(fetchContentMock).toHaveBeenCalledWith('sess-1', 'notes/a.md')
    expect(wrapper.find('[data-testid="workspace-preview-text"]').text()).toBe('# hello')
  })

  it('HTML/SVG 使用 sandbox iframe 渲染', async () => {
    listMock.mockResolvedValue(listResponse([file({ path: 'page.html', mime_type: 'text/html' })]))
    fetchContentMock.mockResolvedValue(textResponse('<script>alert(1)</script>'))
    const wrapper = mountPanel()
    await flushPromises()
    await wrapper.find('[data-testid="workspace-file-page.html"]').trigger('click')
    await flushPromises()
    const frame = wrapper.find('[data-testid="workspace-preview-frame"]')
    expect(frame.exists()).toBe(true)
    expect(frame.attributes('sandbox')).toBe('allow-scripts')
    expect(wrapper.element.querySelector('script')).toBeNull()
  })

  it('上传文件走 multipart 接口并刷新', async () => {
    const wrapper = mountPanel()
    await flushPromises()
    uploadMock.mockResolvedValue({ data: { success: true, data: file({ path: 'new.txt' }) } })
    const input = wrapper.find('[data-testid="workspace-upload-input"]')
    const upload = new File(['hello'], 'new.txt', { type: 'text/plain' })
    Object.defineProperty(input.element, 'files', { value: [upload], configurable: true })
    await input.trigger('change')
    await flushPromises()
    expect(uploadMock).toHaveBeenCalledWith('sess-1', upload, 'new.txt')
    expect(listMock).toHaveBeenCalledTimes(2)
  })

  it('重命名与删除调用对应接口', async () => {
    const wrapper = mountPanel()
    await flushPromises()
    renameMock.mockResolvedValue({ data: { success: true, data: file({ path: 'notes/b.md' }) } })
    await wrapper.find('[data-testid="workspace-rename-notes/a.md"]').trigger('click')
    const input = wrapper.find('[data-testid="workspace-rename-input"]')
    await input.setValue('b.md')
    await wrapper.find('[data-testid="workspace-rename-confirm"]').trigger('click')
    await flushPromises()
    expect(renameMock).toHaveBeenCalledWith('sess-1', 'notes/a.md', 'notes/b.md')

    removeMock.mockResolvedValue({ data: { success: true } })
    const confirmSpy = vi.fn(() => true)
    window.confirm = confirmSpy
    await wrapper.find('[data-testid="workspace-delete-notes/a.md"]').trigger('click')
    await flushPromises()
    expect(confirmSpy).toHaveBeenCalled()
    expect(removeMock).toHaveBeenCalledWith('sess-1', 'notes/a.md')
  })

  it('配额错误显示明确提示（不伪装成功）', async () => {
    const wrapper = mountPanel()
    await flushPromises()
    uploadMock.mockRejectedValue({
      response: { data: { error_code: 'WORKSPACE_QUOTA_EXCEEDED' } },
    })
    const input = wrapper.find('[data-testid="workspace-upload-input"]')
    const upload = new File(['x'], 'big.txt', { type: 'text/plain' })
    Object.defineProperty(input.element, 'files', { value: [upload], configurable: true })
    await input.trigger('change')
    await flushPromises()
    const error = wrapper.find('[data-testid="workspace-action-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('配额')
  })

  it('无会话时上传守卫生效（不调用上传 API 并渲染 no-session 空态）', async () => {
    const noSession = mount(WorkspacePanel, {
      props: { sessionId: null },
      global: { plugins: [i18n] },
    })
    await flushPromises()
    expect(noSession.find('[data-testid="workspace-no-session"]').exists()).toBe(true)
    expect(noSession.find('[data-testid="workspace-upload-input"]').exists()).toBe(false)
    noSession.unmount()

    // 会话在挂载后被清空：仍持有旧 input 的引用，直接同步触发 change。
    const wrapper = mountPanel()
    await flushPromises()
    const input = wrapper.find('[data-testid="workspace-upload-input"]')
    expect(input.exists()).toBe(true)
    const upload = new File(['hello'], 'late.txt', { type: 'text/plain' })
    await wrapper.setProps({ sessionId: null })
    // DOM 已切到 no-session 分支；直接以「change 事件」形状驱动守卫。
    await (wrapper.vm as unknown as { handleUpload: (event: unknown) => Promise<void> }).handleUpload({
      target: { files: [upload], value: '' },
    })
    await flushPromises()
    expect(uploadMock).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="workspace-no-session"]').exists()).toBe(true)
    wrapper.unmount()
  })
})
