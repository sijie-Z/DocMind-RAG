/**
 * 组织设置 · 出站 Webhook 投递历史与手动重发（批次四十二）。
 *
 * 契约：
 * - 展开端点后加载最近投递并渲染时间/事件/状态/尝试次数/响应码/错误；
 * - 空态/加载态/错误态（含重试）；
 * - 仅 failed/terminal 的「重新发送」可用，pending/succeeded 禁用；
 * - 重发成功后 toast 并刷新投递列表与端点列表；
 * - 渲染字段固定，响应中混入 payload/secret/URL 也不显示。
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import naive from 'naive-ui'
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
  listOutboundWebhooks: vi.fn(),
  createOutboundWebhook: vi.fn(),
  updateOutboundWebhook: vi.fn(),
  deleteOutboundWebhook: vi.fn(),
  rotateOutboundWebhookSecret: vi.fn(),
  testOutboundWebhook: vi.fn(),
  listOutboundWebhookDeliveries: vi.fn(),
  redeliverOutboundWebhookDelivery: vi.fn(),
}))
vi.mock('@/api/outboundWebhook', () => apiMock)

import OutboundWebhookSection from '../OutboundWebhookSection.vue'

const i18n = createI18n({ legacy: false, locale: 'zh', fallbackLocale: 'zh', messages: { zh } })

function endpoint(overrides: Record<string, unknown> = {}) {
  return {
    id: 1,
    organization_id: 7,
    name: '生产告警',
    url: 'https://hooks.example.com/docmind',
    events: ['connector.sync_failed'],
    enabled: true,
    created_by: 10,
    created_at: '2026-12-03T00:00:00',
    updated_at: null,
    last_delivery_status: null,
    last_delivery_at: null,
    ...overrides,
  }
}

function delivery(overrides: Record<string, unknown> = {}) {
  return {
    id: 101,
    event_type: 'connector.sync_failed',
    status: 'terminal',
    attempts: 3,
    last_response_code: 500,
    last_error: 'http_500',
    created_at: '2026-12-03T10:00:00',
    next_attempt_at: null,
    completed_at: '2026-12-03T10:05:00',
    ...overrides,
  }
}

function mountSection() {
  return mount(OutboundWebhookSection, { global: { plugins: [naive, i18n] } })
}

async function expand(wrapper: ReturnType<typeof mountSection>) {
  await wrapper.find('[data-testid="outbound-deliveries-toggle"]').trigger('click')
  await flushPromises()
}

beforeEach(() => {
  vi.clearAllMocks()
  apiMock.listOutboundWebhooks.mockResolvedValue({ data: { items: [endpoint()] } })
  apiMock.listOutboundWebhookDeliveries.mockResolvedValue({ data: { items: [] } })
})

describe('OutboundWebhookSection 投递历史', () => {
  it('展开后加载并渲染投递摘要与错误 tooltip 触发文本', async () => {
    apiMock.listOutboundWebhookDeliveries.mockResolvedValue({
      data: {
        items: [
          delivery({ id: 101, status: 'terminal', attempts: 3 }),
          delivery({ id: 102, status: 'pending', attempts: 0, last_error: null, last_response_code: null }),
        ],
      },
    })
    const wrapper = mountSection()
    await flushPromises()
    expect(wrapper.find('[data-testid="outbound-deliveries-panel"]').exists()).toBe(false)

    await expand(wrapper)

    expect(apiMock.listOutboundWebhookDeliveries).toHaveBeenCalledWith(7, 1, { limit: 20 })
    expect(wrapper.find('[data-testid="outbound-deliveries-panel"]').exists()).toBe(true)
    const rows = wrapper.findAll('[data-testid="outbound-delivery-row"]')
    expect(rows).toHaveLength(2)
    const text = rows[0].text()
    expect(text).toContain('连接器同步失败')
    expect(text).toContain('已终止')
    expect(text).toContain('3')
    expect(text).toContain('500')
    expect(text).toContain('http_500')

    // 再次点击收起。
    await wrapper.find('[data-testid="outbound-deliveries-toggle"]').trigger('click')
    expect(wrapper.find('[data-testid="outbound-deliveries-panel"]').exists()).toBe(false)
  })

  it('空列表显示空态', async () => {
    const wrapper = mountSection()
    await flushPromises()
    await expand(wrapper)
    expect(wrapper.find('[data-testid="outbound-deliveries-empty"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="outbound-deliveries-table"]').exists()).toBe(false)
  })

  it('加载失败显示错误态，可重试', async () => {
    apiMock.listOutboundWebhookDeliveries
      .mockRejectedValueOnce(new Error('boom'))
      .mockResolvedValueOnce({ data: { items: [delivery()] } })
    const wrapper = mountSection()
    await flushPromises()
    await expand(wrapper)

    expect(wrapper.find('[data-testid="outbound-deliveries-error"]').exists()).toBe(true)
    await wrapper.find('[data-testid="outbound-deliveries-retry"]').trigger('click')
    await flushPromises()

    expect(apiMock.listOutboundWebhookDeliveries).toHaveBeenCalledTimes(2)
    expect(wrapper.find('[data-testid="outbound-deliveries-error"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="outbound-delivery-row"]')).toHaveLength(1)
  })

  it('只有 failed/terminal 的重新发送按钮可用', async () => {
    apiMock.listOutboundWebhookDeliveries.mockResolvedValue({
      data: {
        items: [
          delivery({ id: 1, status: 'terminal' }),
          delivery({ id: 2, status: 'failed' }),
          delivery({ id: 3, status: 'pending' }),
          delivery({ id: 4, status: 'succeeded' }),
        ],
      },
    })
    const wrapper = mountSection()
    await flushPromises()
    await expand(wrapper)

    const buttons = wrapper.findAll('[data-testid="outbound-redeliver"]')
    expect(buttons).toHaveLength(4)
    expect(buttons[0].attributes('disabled')).toBeUndefined()
    expect(buttons[1].attributes('disabled')).toBeUndefined()
    expect(buttons[2].attributes('disabled')).toBeDefined()
    expect(buttons[3].attributes('disabled')).toBeDefined()
  })

  it('重发成功 toast 并刷新投递与端点列表', async () => {
    apiMock.listOutboundWebhookDeliveries.mockResolvedValue({
      data: { items: [delivery({ id: 101, status: 'terminal' })] },
    })
    apiMock.redeliverOutboundWebhookDelivery.mockResolvedValue({
      data: { id: 202, status: 'pending' },
    })
    const wrapper = mountSection()
    await flushPromises()
    await expand(wrapper)
    const endpointLoads = apiMock.listOutboundWebhooks.mock.calls.length

    await wrapper.find('[data-testid="outbound-redeliver"]').trigger('click')
    await flushPromises()

    expect(apiMock.redeliverOutboundWebhookDelivery).toHaveBeenCalledWith(7, 1, 101)
    expect(messageMock.success).toHaveBeenCalled()
    expect(apiMock.listOutboundWebhookDeliveries.mock.calls.length).toBeGreaterThanOrEqual(2)
    expect(apiMock.listOutboundWebhooks.mock.calls.length).toBeGreaterThan(endpointLoads)
  })

  it('投递历史显示文档处理失败事件名（非原始值）', async () => {
    apiMock.listOutboundWebhookDeliveries.mockResolvedValue({
      data: {
        items: [
          delivery({
            id: 201,
            event_type: 'document.processing_failed',
            status: 'succeeded',
            attempts: 1,
            last_response_code: 200,
            last_error: null,
          }),
        ],
      },
    })
    const wrapper = mountSection()
    await flushPromises()
    await expand(wrapper)

    const text = wrapper.find('[data-testid="outbound-delivery-row"]').text()
    expect(text).toContain('文档处理失败')
    expect(text).not.toContain('document.processing_failed')
  })

  it('只渲染已知字段，响应混入 payload/secret/URL 也不显示', async () => {
    apiMock.listOutboundWebhookDeliveries.mockResolvedValue({
      data: {
        items: [
          delivery({
            payload: 'LEAK-PAYLOAD-XYZ',
            secret: 'LEAK-SECRET-XYZ',
            url: 'https://leak-url.example.com/hook',
          }),
        ],
      },
    })
    const wrapper = mountSection()
    await flushPromises()
    await expand(wrapper)
    const text = wrapper.text()
    expect(text).toContain('http_500')
    expect(text).not.toContain('LEAK-PAYLOAD-XYZ')
    expect(text).not.toContain('LEAK-SECRET-XYZ')
    expect(text).not.toContain('leak-url.example.com')
  })
})
