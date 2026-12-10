/**
 * MCP 服务器管理页测试（批次五十五）。
 *
 * 覆盖：管理员列表（状态/工具/掩码字段/最近错误）/ 普通成员只读（无创建与
 * 管理按钮）/ 测试连接结果 / 编辑时密钥写后掩码（提交新 headers）/ 删除确认 /
 * 出站审计抽屉 / 启停开关。
 *
 * 变异点：管理按钮不看 can_manage → 成员用例红；掩码字段不渲染 → 管理员
 * 用例红；测试结果不接 API → 测试连接用例红；删除不调用 API → 删除用例红；
 * 审计抽屉不请求 → 审计用例红；开关不调用 update → 启停用例红。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, nextTick } from 'vue'
import {
  NMessageProvider,
  NAlert,
  NButton,
  NCheckbox,
  NCollapse,
  NCollapseItem,
  NDrawer,
  NDrawerContent,
  NEmpty,
  NForm,
  NFormItem,
  NIcon,
  NInput,
  NInputNumber,
  NModal,
  NPopconfirm,
  NResult,
  NSelect,
  NSpin,
  NSwitch,
  NTag,
} from 'naive-ui'
import { createI18n } from 'vue-i18n'
import zh from '@/locales/zh'

import McpServersView from '../index.vue'

const apiMocks = vi.hoisted(() => ({
  getMcpServers: vi.fn(),
  createMcpServer: vi.fn(),
  updateMcpServer: vi.fn(),
  deleteMcpServer: vi.fn(),
  testMcpServer: vi.fn(),
  reloadMcpServer: vi.fn(),
  updateMcpEnablement: vi.fn(),
  getMcpAudit: vi.fn(),
}))

vi.mock('@/api/mcp', () => apiMocks)

const i18n = createI18n({ legacy: false, locale: 'zh', fallbackLocale: 'zh', messages: { zh } })

const Host = defineComponent({
  render: () => h(NMessageProvider, null, { default: () => h(McpServersView) }),
})

const naiveComponents = {
  NAlert,
  NButton,
  NCheckbox,
  NCollapse,
  NCollapseItem,
  NDrawer,
  NDrawerContent,
  NEmpty,
  NForm,
  NFormItem,
  NIcon,
  NInput,
  NInputNumber,
  NModal,
  NPopconfirm,
  NResult,
  NSelect,
  NSpin,
  NSwitch,
  NTag,
}

const mountedWrappers: ReturnType<typeof mount>[] = []

async function until(cond: () => boolean, timeout = 1200): Promise<void> {
  const deadline = Date.now() + timeout
  while (Date.now() < deadline) {
    if (cond()) return
    await new Promise((resolve) => setTimeout(resolve, 10))
    await flushPromises()
  }
}

async function mountView() {
  const wrapper = mount(Host, { global: { plugins: [i18n], components: naiveComponents } })
  mountedWrappers.push(wrapper)
  await flushPromises()
  await nextTick()
  await new Promise((resolve) => setTimeout(resolve, 0))
  await flushPromises()
  return wrapper
}

function makeServer(overrides: Record<string, unknown> = {}) {
  return {
    id: 11,
    name: 'filesystem',
    organization_id: null,
    scope: 'global',
    transport: 'http',
    description: '本地文件系统读写',
    enabled: true,
    platform_enabled: true,
    org_enabled: null,
    org_tool_allowlist: null,
    state: 'connected',
    tools: 2,
    tool_names: ['read_file', 'write_file'],
    can_manage: true,
    last_error: null,
    url: 'https://example.com/mcp',
    command: null,
    args: [],
    cwd: null,
    timeout: 30,
    rate_limit: 10,
    verify_tls: true,
    allow_private_network: false,
    headers_masked: { Authorization: '••••' },
    env_masked: {},
    ...overrides,
  }
}

function makeData(overrides: Record<string, unknown> = {}) {
  return {
    started: true,
    registered_tools: 2,
    scope: 'platform',
    organization_id: null,
    can_create: true,
    servers: [makeServer()],
    ...overrides,
  }
}

function bodyText(): string {
  return document.body.textContent ?? ''
}

describe('MCP 服务器管理页', () => {
  afterEach(() => {
    while (mountedWrappers.length > 0) mountedWrappers.pop()!.unmount()
    document.body.innerHTML = ''
  })

  beforeEach(() => {
    vi.clearAllMocks()
    apiMocks.getMcpServers.mockResolvedValue({ data: { success: true, data: makeData() } })
    apiMocks.updateMcpServer.mockResolvedValue({ data: { success: true, data: makeServer() } })
    apiMocks.deleteMcpServer.mockResolvedValue({ data: { success: true } })
    apiMocks.testMcpServer.mockResolvedValue({
      data: {
        success: true,
        data: {
          ok: true,
          tools: [{ name: 'read_file', description: '', input_schema: {}, read_only: true }],
          tool_count: 1,
          latency_ms: 12,
          error_code: null,
          error: null,
        },
      },
    })
    apiMocks.getMcpAudit.mockResolvedValue({
      data: {
        success: true,
        data: {
          total: 1,
          items: [
            {
              id: 1,
              organization_id: 1,
              server_id: 11,
              server_name: 'filesystem',
              tool_name: 'read_file',
              status: 'success',
              latency_ms: 8,
              error_code: null,
              created_at: '2026-12-10T00:00:00',
            },
          ],
        },
      },
    })
  })

  it('管理员列表：状态/工具/掩码字段/最近错误与创建按钮', async () => {
    apiMocks.getMcpServers.mockResolvedValue({
      data: {
        success: true,
        data: makeData({
          servers: [makeServer({ last_error: 'MCPConnectError: 初始化失败' })],
        }),
      },
    })
    const wrapper = await mountView()
    await until(() => wrapper.text().includes('filesystem'))
    const text = wrapper.text()
    expect(text).toContain('filesystem')
    expect(text).toContain('已连接')
    expect(text).toContain('工具 2 个')
    expect(text).toContain('read_file')
    expect(text).toContain('Authorization: ••••')
    expect(text).toContain('最近错误')
    expect(text).toContain('新增服务器')
    expect(text).toContain('测试连接')
  })

  it('停用的管理员行仍渲染，并保留重新启用/删除入口', async () => {
    apiMocks.getMcpServers.mockResolvedValue({
      data: {
        success: true,
        data: makeData({
          servers: [
            makeServer({
              enabled: false,
              platform_enabled: false,
              state: 'disabled',
              can_manage: true,
            }),
          ],
        }),
      },
    })
    const wrapper = await mountView()
    await until(() => wrapper.text().includes('filesystem'))
    const text = wrapper.text()
    expect(text).toContain('未启用')
    expect(text).toContain('编辑')
    expect(text).toContain('删除')
    expect(wrapper.findComponent(NSwitch).exists()).toBe(true)
  })

  it('普通成员只读：无创建与行内管理按钮', async () => {
    apiMocks.getMcpServers.mockResolvedValue({
      data: { success: true, data: makeData({ can_create: false, servers: [makeServer({ can_manage: false })] }) },
    })
    const wrapper = await mountView()
    await until(() => wrapper.text().includes('filesystem'))
    const text = wrapper.text()
    expect(text).not.toContain('新增服务器')
    expect(text).not.toContain('测试连接')
    expect(text).not.toContain('删除')
    expect(text).not.toContain('最近错误')
  })

  it('测试连接：展示成功与工具清单', async () => {
    const wrapper = await mountView()
    await until(() => wrapper.text().includes('filesystem'))
    const button = wrapper.findAll('button').find((b) => b.text().includes('测试连接'))
    expect(button).toBeTruthy()
    await button!.trigger('click')
    await flushPromises()
    await nextTick()
    await until(() => bodyText().includes('连接成功'))
    expect(apiMocks.testMcpServer).toHaveBeenCalledWith(11)
    expect(bodyText()).toContain('发现工具 1 个')
    expect(bodyText()).toContain('read_file')
  })

  it('编辑：密钥字段写后掩码（提交新 headers；列表不出现明文）', async () => {
    const wrapper = await mountView()
    await until(() => wrapper.text().includes('filesystem'))
    const edit = wrapper.findAll('button').find((b) => b.text().includes('编辑'))
    expect(edit).toBeTruthy()
    await edit!.trigger('click')
    await flushPromises()
    await nextTick()
    await until(() => bodyText().includes('已保存字段（掩码）'))
    expect(bodyText()).toContain('Authorization: ••••')
    expect(bodyText()).not.toContain('super-secret-token')

    const textareas = Array.from(document.body.querySelectorAll('textarea'))
    const headersArea = textareas[0] as HTMLTextAreaElement
    headersArea.value = 'Authorization=Bearer new-token'
    headersArea.dispatchEvent(new Event('input'))
    await nextTick()

    const save = Array.from(document.body.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('保存'),
    )
    expect(save).toBeTruthy()
    ;(save as HTMLButtonElement).click()
    await flushPromises()
    await until(() => apiMocks.updateMcpServer.mock.calls.length > 0)
    const payload = apiMocks.updateMcpServer.mock.calls[0][1]
    expect(payload.headers).toEqual({ Authorization: 'Bearer new-token' })
  })

  it('删除需确认并调用 API', async () => {
    const wrapper = await mountView()
    await until(() => wrapper.text().includes('filesystem'))
    const popconfirm = wrapper.findAllComponents(NPopconfirm)[0]
    expect(popconfirm).toBeTruthy()
    popconfirm.vm.$emit('positive-click')
    await flushPromises()
    await until(() => apiMocks.deleteMcpServer.mock.calls.length > 0)
    expect(apiMocks.deleteMcpServer).toHaveBeenCalledWith(11)
  })

  it('出站审计抽屉：请求并展示记录', async () => {
    const wrapper = await mountView()
    await until(() => wrapper.text().includes('filesystem'))
    const audit = wrapper.findAll('button').find((b) => b.text().includes('出站审计'))
    expect(audit).toBeTruthy()
    await audit!.trigger('click')
    await flushPromises()
    await until(() => apiMocks.getMcpAudit.mock.calls.length > 0)
    expect(apiMocks.getMcpAudit).toHaveBeenCalledWith(11, { limit: 50 })
    await until(() => bodyText().includes('read_file'))
    expect(bodyText()).toContain('success')
    expect(bodyText()).toContain('8ms')
  })

  it('启停开关调用 update 接口', async () => {
    const wrapper = await mountView()
    await until(() => wrapper.text().includes('filesystem'))
    const toggle = wrapper.findComponent(NSwitch)
    expect(toggle.exists()).toBe(true)
    toggle.vm.$emit('update:value', false)
    await flushPromises()
    await until(() => apiMocks.updateMcpServer.mock.calls.length > 0)
    expect(apiMocks.updateMcpServer).toHaveBeenCalledWith(11, { enabled: false })
  })
})
