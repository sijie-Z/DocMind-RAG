/**
 * 批次十四：Agent 聊天入口的配额 429 文案。
 *
 * 契约：`ORG_TOKEN_QUOTA_EXCEEDED` 必须给出明确四语文案：认证请求带
 * used/quota 时展示真实用量；匿名掩码 detail 只显示通用文案，不泄露用量；
 * 不能被当成网络错误或普通限流；非配额 429 保留既有状态码错误。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'

import { agentApi } from '@/api/agent'
import i18n from '@/locales'

describe('agentApi.chat · 组织配额 429', () => {
  beforeEach(() => {
    localStorage.setItem('docmind_token', 'tok')
    ;(i18n.global.locale as unknown as { value: string }).value = 'zh'
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    localStorage.clear()
  })

  it('配额用尽：认证请求抛出含 used/quota 的本地化文案，不触发事件回调', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 429,
      json: async () => ({
        success: false,
        error_code: 'ORG_TOKEN_QUOTA_EXCEEDED',
        detail: { used: 150, quota: 100, reset_at: '2026-12-01T00:00:00+00:00' },
      }),
    })
    vi.stubGlobal('fetch', fetchMock)
    const onEvent = vi.fn()

    let error: unknown
    try {
      await agentApi.chat('你好', onEvent)
    } catch (caught) {
      error = caught
    }
    const message = String(error)
    expect(message).toContain('token 配额')
    expect(message).toContain('150')
    expect(message).toContain('100')
    expect(fetchMock).toHaveBeenCalled()
    expect(onEvent).not.toHaveBeenCalled()
  })

  it('匿名掩码 detail：只返回通用文案，不泄露用量', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: false,
        status: 429,
        json: async () => ({
          success: false,
          error_code: 'ORG_TOKEN_QUOTA_EXCEEDED',
          detail: { reset_at: '2026-12-01T00:00:00+00:00' },
        }),
      }),
    )
    const onEvent = vi.fn()
    let error: unknown
    try {
      await agentApi.chat('你好', onEvent)
    } catch (caught) {
      error = caught
    }
    const message = String(error)
    expect(message).toContain('token 配额')
    expect(message).not.toMatch(/150|100|USD/)
    expect(onEvent).not.toHaveBeenCalled()
  })

  it('成本配额用尽：抛出本地化成本文案（ORG_COST_QUOTA_EXCEEDED）', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: false,
        status: 429,
        json: async () => ({
          success: false,
          error_code: 'ORG_COST_QUOTA_EXCEEDED',
          detail: { used: 5, quota: 1, reset_at: '2026-12-01T00:00:00+00:00' },
        }),
      }),
    )
    const onEvent = vi.fn()
    await expect(agentApi.chat('你好', onEvent)).rejects.toThrow(/成本配额/)
    expect(onEvent).not.toHaveBeenCalled()
  })

  it('非配额 429 仍按状态码报错（不误标为配额）', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: false,
        status: 429,
        json: async () => ({ success: false, error_code: 'RATE_LIMIT_EXCEEDED' }),
      }),
    )
    await expect(agentApi.chat('你好', vi.fn())).rejects.toThrow(/429/)
  })
})
