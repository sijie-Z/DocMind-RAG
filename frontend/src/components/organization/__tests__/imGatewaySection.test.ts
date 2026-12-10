/**
 * 组织设置 · IM 网关区块（批次五十七）。
 *
 * 契约：
 * - 功能未启用（404）显示禁用提示，不误报加载失败；
 * - 列表只渲染已知字段，响应里混入 secret/密文也不得显示；
 * - 创建走写-only 密钥字段，成功后刷新列表（不回显密钥）；
 * - 绑定面板可创建/取消映射；入站事件面板展示失败/投递状态且无正文；
 * - 轮换密钥只提交已填写的字段。
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import naive, { NSelect } from 'naive-ui'
import zh from '@/locales/zh'

vi.mock('@/stores/user', () => ({
  useUserStore: () => ({ currentOrgId: 7 }),
}))

const messageMock = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
  warning: vi.fn(),
  info: vi.fn(),
}))
vi.mock('@/utils/message', () => ({
  useDedupedMessage: () => messageMock,
  default: () => messageMock,
}))

const apiMock = vi.hoisted(() => ({
  listImChannels: vi.fn(),
  createImChannel: vi.fn(),
  updateImChannel: vi.fn(),
  deleteImChannel: vi.fn(),
  rotateImChannelSecrets: vi.fn(),
  testImChannelSend: vi.fn(),
  listImBindings: vi.fn(),
  createImBinding: vi.fn(),
  updateImBinding: vi.fn(),
  deleteImBinding: vi.fn(),
  listImChannelEvents: vi.fn(),
}))
vi.mock('@/api/imGateway', () => apiMock)

import ImGatewaySection from '../ImGatewaySection.vue'

const i18n = createI18n({ legacy: false, locale: 'zh', fallbackLocale: 'zh', messages: { zh } })

function channel(overrides: Record<string, unknown> = {}) {
  return {
    id: 'chan-1',
    organization_id: 7,
    provider: 'feishu',
    name: '飞书主渠道',
    app_id: 'cli_1',
    enabled: true,
    has_app_secret: true,
    has_signing_secret: true,
    has_verification_token: false,
    webhook_url: 'https://docmind.example.com/api/v1/im/feishu/chan-1/events',
    created_by: 1,
    created_at: '2026-12-10T00:00:00',
    updated_at: null,
    ...overrides,
  }
}

function envelope(data: unknown) {
  return { data: { success: true, data } }
}

function mountSection() {
  return mount(ImGatewaySection, {
    global: { plugins: [naive, i18n], stubs: { teleport: true } },
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  apiMock.listImChannels.mockResolvedValue(envelope({ items: [] }))
  apiMock.listImBindings.mockResolvedValue(envelope({ items: [] }))
  apiMock.listImChannelEvents.mockResolvedValue(envelope({ items: [] }))
})

describe('ImGatewaySection', () => {
  it('provider 选项使用 i18n 词条而不是硬编码中文', async () => {
    const wrapper = mountSection()
    await flushPromises()
    const providerSelect = wrapper.findAllComponents(NSelect)[0]
    expect(providerSelect).toBeTruthy()
    const labels = (providerSelect.props('options') as { label: string }[]).map(
      (option) => option.label
    )
    expect(labels).toEqual(['飞书', '钉钉', 'Slack'])
  })

  it('功能未启用（404）显示禁用提示而不是加载失败', async () => {
    apiMock.listImChannels.mockRejectedValue({ response: { status: 404 } })
    const wrapper = mountSection()
    await flushPromises()
    expect(wrapper.find('[data-testid="im-disabled-alert"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="im-load-error"]').exists()).toBe(false)
  })

  it('列表只渲染已知字段，绝不显示混入的 secret', async () => {
    apiMock.listImChannels.mockResolvedValue(
      envelope({ items: [channel({ app_secret: 'LEAK-SENTINEL', signing_secret: 'LEAK-2' })] })
    )
    const wrapper = mountSection()
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('飞书主渠道')
    expect(text).toContain('cli_1')
    expect(text).toContain('已启用')
    expect(text).not.toContain('LEAK-SENTINEL')
    expect(text).not.toContain('LEAK-2')
  })

  it('创建只提交写-only 密钥字段并刷新列表', async () => {
    apiMock.createImChannel.mockResolvedValue(envelope(channel({ id: 'chan-2', name: '新渠道' })))
    const wrapper = mountSection()
    await flushPromises()

    await wrapper.find('[data-testid="im-create-name"] input').setValue('新渠道')
    await wrapper.find('[data-testid="im-create-app-secret"] input').setValue('app-secret-value')
    await wrapper.find('[data-testid="im-create"]').trigger('click')
    await flushPromises()

    expect(apiMock.createImChannel).toHaveBeenCalledWith({
      organization_id: 7,
      provider: 'feishu',
      name: '新渠道',
      app_id: '',
      app_secret: 'app-secret-value',
      signing_secret: null,
      verification_token: null,
      enabled: true,
    })
    expect(apiMock.listImChannels.mock.calls.length).toBeGreaterThanOrEqual(2)
  })

  it('绑定面板可创建映射并支持取消映射', async () => {
    apiMock.listImChannels.mockResolvedValue(envelope({ items: [channel()] }))
    apiMock.listImBindings.mockResolvedValue(
      envelope({
        items: [
          {
            id: 'bind-1',
            organization_id: 7,
            channel_id: 'chan-1',
            external_tenant_id: 't1',
            external_chat_id: 'chat-1',
            external_user_id: 'ou-1',
            docmind_user_id: 42,
            default_agent_id: null,
            session_mode: 'per_user',
            created_at: '2026-12-10T00:00:00',
          },
        ],
      })
    )
    apiMock.createImBinding.mockResolvedValue(envelope({ id: 'bind-2' }))
    apiMock.updateImBinding.mockResolvedValue(envelope({ id: 'bind-1', docmind_user_id: null }))
    const wrapper = mountSection()
    await flushPromises()

    await wrapper.find('[data-testid="im-bindings"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('ou-1')
    expect(wrapper.find('[data-testid="im-binding-user"]').text()).toContain('42')

    const sessionSelect = wrapper
      .findAllComponents(NSelect)
      .find((select) =>
        (select.props('options') as { value: string }[] | undefined)?.some(
          (option) => option.value === 'per_chat'
        )
      )
    expect(sessionSelect).toBeTruthy()
    expect(
      (sessionSelect!.props('options') as { label: string }[]).map((option) => option.label)
    ).toEqual(['每用户会话', '每会话共享'])

    await wrapper.find('[data-testid="im-binding-chat"] input').setValue('chat-2')
    await wrapper.find('[data-testid="im-binding-external-user"] input').setValue('ou-2')
    await wrapper.find('[data-testid="im-binding-create"]').trigger('click')
    await flushPromises()
    expect(apiMock.createImBinding).toHaveBeenCalledWith('chan-1', {
      external_tenant_id: '',
      external_chat_id: 'chat-2',
      external_user_id: 'ou-2',
      docmind_user_id: null,
      session_mode: 'per_user',
    })

    await wrapper.find('[data-testid="im-binding-unmap"]').trigger('click')
    await flushPromises()
    expect(apiMock.updateImBinding).toHaveBeenCalledWith('bind-1', { docmind_user_id: null })
  })

  it('入站事件面板展示失败/投递状态且不含正文', async () => {
    apiMock.listImChannels.mockResolvedValue(envelope({ items: [channel()] }))
    apiMock.listImChannelEvents.mockResolvedValue(
      envelope({
        items: [
          {
            id: 'evt-1',
            channel_id: 'chan-1',
            organization_id: 7,
            provider: 'feishu',
            event_id: 'E1',
            event_type: 'im.message.receive_v1',
            status: 'failed',
            payload_hash: 'h',
            binding_status: 'mapped',
            reply_kind: 'error',
            reply_attempts: 3,
            reply_error: 'http_500',
            last_error_code: 'http_500',
            attempts: 1,
            external_chat_id: 'chat-1',
            external_user_id: 'ou-1',
            received_at: '2026-12-10T10:00:00',
            processed_at: null,
            reply_sent_at: null,
            text: 'SHOULD-NOT-LEAK',
          },
        ],
      })
    )
    const wrapper = mountSection()
    await flushPromises()

    await wrapper.find('[data-testid="im-events"]').trigger('click')
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('im.message.receive_v1')
    expect(text).toContain('http_500')
    expect(text).not.toContain('SHOULD-NOT-LEAK')
  })

  it('轮换密钥只提交已填写字段', async () => {
    apiMock.listImChannels.mockResolvedValue(envelope({ items: [channel()] }))
    apiMock.rotateImChannelSecrets.mockResolvedValue(envelope(channel()))
    const wrapper = mountSection()
    await flushPromises()

    await wrapper.find('[data-testid="im-rotate"]').trigger('click')
    await flushPromises()
    await wrapper.find('[data-testid="im-rotate-signing-secret"] input').setValue('new-signing')
    await wrapper.find('[data-testid="im-rotate-save"]').trigger('click')
    await flushPromises()
    expect(apiMock.rotateImChannelSecrets).toHaveBeenCalledWith('chan-1', {
      signing_secret: 'new-signing',
    })
    expect(apiMock.rotateImChannelSecrets.mock.calls[0][1]).not.toHaveProperty('app_secret')
  })
})
