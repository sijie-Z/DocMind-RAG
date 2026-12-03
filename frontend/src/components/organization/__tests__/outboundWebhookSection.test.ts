/**
 * 组织设置 · 出站 Webhook 区块（批次四十）。
 *
 * 契约：
 * - 功能未启用（404）显示禁用提示，不误报加载失败；
 * - 列表只渲染已知字段，sever 响应里若混入 secret 也不得显示；
 * - 创建/轮换后 secret 只显示一次；关闭提示后 DOM 不再包含该值；
 * - 测试发送展示状态码/耗时；
 * - 删除需二次确认，确认后调用 API 并刷新列表。
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'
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
  listOutboundWebhooks: vi.fn(),
  createOutboundWebhook: vi.fn(),
  updateOutboundWebhook: vi.fn(),
  deleteOutboundWebhook: vi.fn(),
  rotateOutboundWebhookSecret: vi.fn(),
  testOutboundWebhook: vi.fn(),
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

function mountSection() {
  return mount(OutboundWebhookSection, { global: { plugins: [naive, i18n] } })
}

beforeEach(() => {
  vi.clearAllMocks()
  apiMock.listOutboundWebhooks.mockResolvedValue({ data: { items: [] } })
})

describe('OutboundWebhookSection', () => {
  it('功能未启用（404）显示禁用提示而不是加载失败', async () => {
    apiMock.listOutboundWebhooks.mockRejectedValue({ response: { status: 404 } })
    const wrapper = mountSection()
    await flushPromises()
    expect(wrapper.find('[data-testid="outbound-disabled-alert"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="outbound-load-error"]').exists()).toBe(false)
  })

  it('列表只渲染已知字段，绝不显示混入的 secret', async () => {
    apiMock.listOutboundWebhooks.mockResolvedValue({
      data: { items: [endpoint({ secret: 'LEAK-SENTINEL-123' })] },
    })
    const wrapper = mountSection()
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('生产告警')
    expect(text).toContain('连接器同步失败')
    expect(text).toContain('暂无投递')
    expect(text).not.toContain('LEAK-SENTINEL-123')
  })

  it('创建后 secret 只显示一次，关闭即从 DOM 消失且列表刷新', async () => {
    apiMock.createOutboundWebhook.mockResolvedValue({
      data: { ...endpoint({ id: 2, name: '新端点' }), secret: 'SECRET-ONE-TIME' },
    })
    const wrapper = mountSection()
    await flushPromises()

    await wrapper.find('[data-testid="outbound-create-name"] input').setValue('新端点')
    await wrapper
      .find('[data-testid="outbound-create-url"] input')
      .setValue('https://hooks.example.com/new')
    await wrapper.find('[data-testid="outbound-create"]').trigger('click')
    await flushPromises()

    expect(apiMock.createOutboundWebhook).toHaveBeenCalledWith(7, {
      name: '新端点',
      url: 'https://hooks.example.com/new',
      events: ['connector.sync_failed'],
      enabled: true,
    })
    expect(wrapper.text()).toContain('SECRET-ONE-TIME')
    // 列表刷新过；刷新响应不含 secret，页面也不会从列表数据回填。
    expect(apiMock.listOutboundWebhooks.mock.calls.length).toBeGreaterThanOrEqual(2)

    await wrapper.find('[data-testid="outbound-secret-dismiss"]').trigger('click')
    expect(wrapper.text()).not.toContain('SECRET-ONE-TIME')
  })

  it('轮换 secret 只展示新值一次', async () => {
    apiMock.listOutboundWebhooks.mockResolvedValue({ data: { items: [endpoint()] } })
    apiMock.rotateOutboundWebhookSecret.mockResolvedValue({
      data: { id: 1, organization_id: 7, name: '生产告警', secret: 'ROTATED-ONCE' },
    })
    const wrapper = mountSection()
    await flushPromises()
    await wrapper.find('[data-testid="outbound-rotate"]').trigger('click')
    await flushPromises()

    expect(apiMock.rotateOutboundWebhookSecret).toHaveBeenCalledWith(7, 1)
    expect(wrapper.text()).toContain('ROTATED-ONCE')
    await wrapper.find('[data-testid="outbound-secret-dismiss"]').trigger('click')
    expect(wrapper.text()).not.toContain('ROTATED-ONCE')
  })

  it('测试发送展示状态码与耗时', async () => {
    apiMock.listOutboundWebhooks.mockResolvedValue({ data: { items: [endpoint()] } })
    apiMock.testOutboundWebhook.mockResolvedValue({
      data: { success: true, status_code: 204, latency_ms: 12, error: null },
    })
    const wrapper = mountSection()
    await flushPromises()
    await wrapper.find('[data-testid="outbound-test"]').trigger('click')
    await flushPromises()

    expect(apiMock.testOutboundWebhook).toHaveBeenCalledWith(7, 1)
    const result = wrapper.find('[data-testid="outbound-test-result"]')
    expect(result.exists()).toBe(true)
    expect(result.text()).toContain('204')
    expect(result.text()).toContain('12')
  })

  it('删除需二次确认，确认后调用 API 并刷新列表', async () => {
    apiMock.listOutboundWebhooks.mockResolvedValue({ data: { items: [endpoint()] } })
    apiMock.deleteOutboundWebhook.mockResolvedValue({
      data: { success: true, message: 'deleted' },
    })
    const wrapper = mountSection()
    await flushPromises()

    expect(wrapper.find('[data-testid="outbound-delete-confirm"]').exists()).toBe(false)
    await wrapper.find('[data-testid="outbound-delete"]').trigger('click')
    expect(wrapper.find('[data-testid="outbound-delete-confirm"]').exists()).toBe(true)

    await wrapper.find('[data-testid="outbound-delete-confirm"]').trigger('click')
    await flushPromises()
    expect(apiMock.deleteOutboundWebhook).toHaveBeenCalledWith(7, 1)
    expect(apiMock.listOutboundWebhooks.mock.calls.length).toBeGreaterThanOrEqual(2)
  })

  it('列表显示文档处理失败事件标签，未知事件回退原值', async () => {
    apiMock.listOutboundWebhooks.mockResolvedValue({
      data: {
        items: [
          endpoint({
            id: 1,
            events: ['connector.sync_failed', 'document.processing_failed'],
          }),
          endpoint({ id: 2, name: '旧端点', events: ['some.unknown_event'] }),
        ],
      },
    })
    const wrapper = mountSection()
    await flushPromises()
    const first = wrapper.findAll('[data-testid="outbound-row"]')[0]
    expect(first.text()).toContain('连接器同步失败')
    expect(first.text()).toContain('文档处理失败')
    expect(first.text()).not.toContain('document.processing_failed')
    // 未知遗留值不被前端静默丢弃，也不误标成已知事件。
    expect(wrapper.findAll('[data-testid="outbound-row"]')[1].text()).toContain(
      'some.unknown_event'
    )
  })

  it('事件多选同时提供两个事件，并按所选值提交创建', async () => {
    const wrapper = mountSection()
    await flushPromises()

    const select = wrapper.findComponent(NSelect)
    expect(select.exists()).toBe(true)
    expect(select.props('multiple')).toBe(true)
    expect(select.props('options')).toEqual([
      { label: '连接器同步失败', value: 'connector.sync_failed' },
      { label: '文档处理失败', value: 'document.processing_failed' },
    ])

    // 模拟多选控件把两事件写回 v-model（点击下拉在 jsdom teleport 下不稳定）。
    select.vm.$emit('update:value', [
      'connector.sync_failed',
      'document.processing_failed',
    ])
    await nextTick()

    await wrapper.find('[data-testid="outbound-create-name"] input').setValue('多事件端点')
    await wrapper
      .find('[data-testid="outbound-create-url"] input')
      .setValue('https://hooks.example.com/both')
    await wrapper.find('[data-testid="outbound-create"]').trigger('click')
    await flushPromises()

    expect(apiMock.createOutboundWebhook).toHaveBeenCalledWith(7, {
      name: '多事件端点',
      url: 'https://hooks.example.com/both',
      events: ['connector.sync_failed', 'document.processing_failed'],
      enabled: true,
    })
  })
})
