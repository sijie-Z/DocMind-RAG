/**
 * issue #289：sseService 传输层回归 + G4/G8 钉桩。
 *
 * - 此前 #253 把 run_report/execution_context/retry_hint 放进了运行时白名单，
 *   但（直到本次）聊天页没有任何 handler；本文件用**真实 sseService**（仅
 *   mock fetch 的 ReadableStream）验证命名事件帧确实能抵达注册的 handler，
 *   作为「传输放行」的回归锚点。
 * - G8：SSEEventType 别名与运行时白名单收敛为单一 SSE_EVENT_TYPES 后，
 *   `on('run_report', ...)` 这类此前 TS 不允许的注册现在合法（vue-tsc 把关）。
 * - G4 生产者侧：429 退避时 emit('retry')，payload 含 attempt/maxRetries/waitTime。
 * - ISS-3：后端 warning 帧（落库失败可见 / Agent 侧降级提示，载荷 type+content）
 *   此前不在白名单被静默丢弃；新增用例钉住「warning 白名单放行 → handler 抵达」。
 *
 * 变异点：post() 的 includes 判断改坏 → 命名事件用例红；retry emit 删除 →
 * G4 用例红；从 SSE_EVENT_TYPES 删 'warning' → ISS-3 用例红；
 * 无 event: 行帧被强制覆写为 message → M4 用例红；删除 flush() 或未防 data: null →
 * 尾帧/空 JSON 用例红；401 后空 token 仍重试或 abort/旧请求覆盖新请求报错 → M7a/C1 用例红。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { sseService } from '../sseService'
import { silentRefreshAccessToken } from '@/utils/request'
import i18n from '@/locales'
import en from '@/locales/en'
import type { SSEMessage } from '@/types/api'

vi.mock('@/utils/request', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/utils/request')>()
  return {
    ...actual,
    silentRefreshAccessToken: vi.fn(),
  }
})

const mockedSilentRefresh = vi.mocked(silentRefreshAccessToken)

function makeStreamResponse(chunks: string[]) {
  const encoder = new TextEncoder()
  let i = 0
  return {
    ok: true,
    status: 200,
    headers: { get: () => null },
    body: {
      getReader: () => ({
        read: async () =>
          i < chunks.length
            ? { done: false, value: encoder.encode(chunks[i++]) }
            : { done: true, value: undefined },
        cancel: vi.fn(),
      }),
    },
  }
}

const REGISTERED = [
  'chunk', 'message', 'error', 'warning', 'thinking', 'tool_call', 'tool_result',
  'tool_error', 'plan_start', 'plan_step', 'plan_complete', 'reflection', 'done',
  'run_report', 'execution_context', 'retry_hint', 'retry', 'debug',
] as const

describe('sseService · 命名事件派发（issue #289，白名单条目回归锚点）', () => {
  beforeEach(() => {
    localStorage.setItem('docmind_token', 'tok')
    sseService.setRetryOptions({ maxRetries: 3, retryDelay: 5 })
    for (const t of REGISTERED) sseService.off(t)
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    localStorage.clear()
    for (const t of REGISTERED) sseService.off(t)
  })

  it('此前白名单放行却零消费者的事件，注册 handler 后逐帧抵达', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(makeStreamResponse([
      'event: run_report\ndata: {"type":"run_report","content":"报告正文"}\n\n',
      'event: execution_context\ndata: {"type":"execution_context","content":{"total_tokens":9}}\n\n',
      'event: retry_hint\ndata: {"type":"retry_hint","content":"retry_action=reset_transport"}\n\n',
      'event: plan_step\ndata: {"type":"plan_step","planStepId":"s1","content":"步骤一"}\n\n',
      'event: reflection\ndata: {"type":"reflection","content":"ok","result":"pass"}\n\n',
      'event: message\ndata: {"type":"message","content":"收尾"}\n\n',
      'event: error\ndata: {"type":"error","content":"炸了"}\n\n',
    ])))

    const got = new Map<string, SSEMessage>()
    for (const t of ['run_report', 'execution_context', 'retry_hint', 'plan_step', 'reflection', 'message', 'error'] as const) {
      sseService.on(t, (data: SSEMessage) => got.set(t, data))
    }

    const ok = await sseService.post('stream', { content: 'x' })
    expect(ok).toBe(true)

    expect(got.get('run_report')?.content).toBe('报告正文')
    expect((got.get('execution_context')?.content as unknown as Record<string, unknown>).total_tokens).toBe(9)
    expect(got.get('retry_hint')?.content).toBe('retry_action=reset_transport')
    expect(got.get('plan_step')?.planStepId).toBe('s1')
    expect(got.get('reflection')?.result).toBe('pass')
    expect(got.get('message')?.content).toBe('收尾')
    expect(got.get('error')?.content).toBe('炸了')
  })

  it('ISS-3：warning 帧抵达 warning handler（#301 批 D 落库失败可见的传输锚点）', async () => {
    // 线上帧形如 chat.py 对 Agent 侧 warning 的转发：event: warning + data 仅含
    // content（无 data.type），类型由 event: 行解析。
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(makeStreamResponse([
      'event: warning\ndata: {"content":"回答已生成，但会话记录保存失败，刷新后本轮对话可能不可见"}\n\n',
    ])))

    const warningHandler = vi.fn()
    sseService.on('warning', warningHandler)

    const ok = await sseService.post('stream', {})
    expect(ok).toBe(true)

    expect(warningHandler).toHaveBeenCalledTimes(1)
    expect(warningHandler.mock.calls[0][0].type).toBe('warning')
    expect(warningHandler.mock.calls[0][0].content).toBe('回答已生成，但会话记录保存失败，刷新后本轮对话可能不可见')
  })

  it('event: 行权威于 data.type（thinking 帧内 type=chunk 仍派发 thinking）', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(makeStreamResponse([
      'event: thinking\ndata: {"type":"chunk","content":"想","thinkingType":"reasoning"}\n\n',
    ])))
    const chunkHandler = vi.fn()
    const thinkingHandler = vi.fn()
    sseService.on('chunk', chunkHandler)
    sseService.on('thinking', thinkingHandler)

    await sseService.post('stream', {})

    expect(thinkingHandler).toHaveBeenCalledTimes(1)
    expect(thinkingHandler.mock.calls[0][0].type).toBe('thinking')
    expect(chunkHandler).not.toHaveBeenCalled()
  })

  it("G4 生产者侧：429 退避 emit('retry')（attempt/maxRetries/waitTime），随后继续成功流", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce({ ok: false, status: 429, headers: { get: () => null } })
      .mockResolvedValueOnce(makeStreamResponse([
        'event: chunk\ndata: {"type":"chunk","content":"补上"}\n\n',
      ]))
    vi.stubGlobal('fetch', fetchMock)

    const retries: SSEMessage[] = []
    const chunks: SSEMessage[] = []
    sseService.on('retry', (d: SSEMessage) => retries.push(d))
    sseService.on('chunk', (d: SSEMessage) => chunks.push(d))

    const ok = await sseService.post('stream', {})
    expect(ok).toBe(true)
    expect(retries).toHaveLength(1)
    expect(retries[0].attempt).toBe(1)
    expect(retries[0].maxRetries).toBe(3)
    expect(typeof retries[0].waitTime).toBe('number')
    expect(chunks).toHaveLength(1)
    expect(chunks[0].content).toBe('补上')
  })
})

// ── HTTP 错误文案跟随语言（共享 utils i18n 批次）──────────────────────────
describe('sseService · HTTP 错误文案跟随语言（en）', () => {
  beforeEach(() => {
    localStorage.setItem('docmind_token', 'tok')
    // 不重试：直接落到 error 分支
    sseService.setRetryOptions({ maxRetries: 0, retryDelay: 5 })
    i18n.global.setLocaleMessage('en', en as never)
    ;(i18n.global.locale as unknown as { value: string }).value = 'en'
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    localStorage.clear()
    i18n.global.locale.value = 'zh'
    sseService.off('error')
  })

  it('429 → 英文限流文案', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: false, status: 429, headers: { get: () => null },
    }))
    const errors: SSEMessage[] = []
    sseService.on('error', (d: SSEMessage) => errors.push(d))

    const ok = await sseService.post('stream', {})

    expect(ok).toBe(false)
    expect(errors).toHaveLength(1)
    expect(errors[0].content).toBe('Too many requests. Please try again later.')
  })

  it('500 → 英文 HTTP 状态文案', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: false, status: 500, headers: { get: () => null },
    }))
    const errors: SSEMessage[] = []
    sseService.on('error', (d: SSEMessage) => errors.push(d))

    const ok = await sseService.post('stream', {})

    expect(ok).toBe(false)
    expect(errors[0].content).toBe('HTTP error: 500')
  })
})

// ── 批次十四：组织配额 429（不是可退避重试的限流）─────────────────────────
describe('sseService · ORG_TOKEN_QUOTA_EXCEEDED', () => {
  beforeEach(() => {
    localStorage.setItem('docmind_token', 'tok')
    sseService.setRetryOptions({ maxRetries: 3, retryDelay: 5 })
    ;(i18n.global.locale as unknown as { value: string }).value = 'zh'
    sseService.off('error')
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    localStorage.clear()
    sseService.off('error')
  })

  it('配额 429：不重试，error 事件带 code/detail 与四语文案', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 429,
      headers: { get: () => null },
      json: async () => ({
        success: false,
        error_code: 'ORG_TOKEN_QUOTA_EXCEEDED',
        detail: { used: 150, quota: 100, reset_at: '2026-12-01T00:00:00+00:00' },
      }),
    })
    vi.stubGlobal('fetch', fetchMock)
    const errors: SSEMessage[] = []
    sseService.on('error', (d: SSEMessage) => errors.push(d))

    const ok = await sseService.post('stream', {})

    expect(ok).toBe(false)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(errors).toHaveLength(1)
    expect(errors[0].code).toBe('ORG_TOKEN_QUOTA_EXCEEDED')
    expect(errors[0].content).toContain('token 配额')
    expect(errors[0].content).toContain('150')
    expect(errors[0].content).toContain('100')
    expect(errors[0].content).not.toContain('请求过于频繁')
    expect(errors[0].detail).toMatchObject({ used: 150, quota: 100 })
  })

  it('成本配额 429：不重试，error 事件保留 ORG_COST_QUOTA_EXCEEDED 与四语文案', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 429,
      headers: { get: () => null },
      json: async () => ({
        success: false,
        error_code: 'ORG_COST_QUOTA_EXCEEDED',
        detail: { used: 5, quota: 1, reset_at: '2026-12-01T00:00:00+00:00' },
      }),
    })
    vi.stubGlobal('fetch', fetchMock)
    const errors: SSEMessage[] = []
    sseService.on('error', (d: SSEMessage) => errors.push(d))

    const ok = await sseService.post('stream', {})

    expect(ok).toBe(false)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(errors).toHaveLength(1)
    expect(errors[0].code).toBe('ORG_COST_QUOTA_EXCEEDED')
    expect(errors[0].content).toContain('成本配额')
    expect(errors[0].content).toContain('USD')
    expect(errors[0].content).toContain('5')
    expect(errors[0].content).toContain('1')
    expect(errors[0].content).not.toContain('请求过于频繁')
    expect(errors[0].detail).toMatchObject({ used: 5, quota: 1 })
  })

  it('匿名公开入口掩码 detail（仅 reset_at）→ 通用文案，不展示用量', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 429,
      headers: { get: () => null },
      json: async () => ({
        success: false,
        error_code: 'ORG_TOKEN_QUOTA_EXCEEDED',
        detail: { reset_at: '2026-12-01T00:00:00+00:00' },
      }),
    })
    vi.stubGlobal('fetch', fetchMock)
    const errors: SSEMessage[] = []
    sseService.on('error', (d: SSEMessage) => errors.push(d))

    const ok = await sseService.post('stream', {})

    expect(ok).toBe(false)
    expect(errors).toHaveLength(1)
    expect(errors[0].content).toContain('token 配额')
    expect(errors[0].content).not.toMatch(/150|100|USD/)
    expect(errors[0].detail).toEqual({ reset_at: '2026-12-01T00:00:00+00:00' })
  })

  it('普通 429（非配额）仍按限流退避重试，不被配额分支吞掉', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce({
        ok: false,
        status: 429,
        headers: { get: () => null },
        json: async () => ({ success: false, error_code: 'RATE_LIMIT_EXCEEDED' }),
      })
      .mockResolvedValueOnce(makeStreamResponse([
        'event: chunk\ndata: {"type":"chunk","content":"补上"}\n\n',
      ]))
    vi.stubGlobal('fetch', fetchMock)
    sseService.off('retry')

    const ok = await sseService.post('stream', {})
    expect(ok).toBe(true)
    expect(fetchMock).toHaveBeenCalledTimes(2)
    sseService.off('retry')
  })
})

describe('sseService · HTTP 401 静默刷新重放（Phase 1B streamClient）', () => {
  beforeEach(() => {
    localStorage.setItem('docmind_token', 'tok-expired')
    sseService.setRetryOptions({ maxRetries: 2, retryDelay: 5 })
    ;(i18n.global.locale as unknown as { value: string }).value = 'zh'
    for (const t of REGISTERED) sseService.off(t)
    mockedSilentRefresh.mockReset()
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    localStorage.clear()
    for (const t of REGISTERED) sseService.off(t)
  })

  it('401 后静默刷新成功：只刷新一次并用新 Bearer 重放（带 Last-Event-ID 断线重连场景亦保留）', async () => {
    mockedSilentRefresh.mockResolvedValueOnce('tok-fresh')
    const encoder = new TextEncoder()
    let dropRead = 0
    const droppedStreamResp = {
      ok: true,
      status: 200,
      headers: { get: () => null },
      body: {
        getReader: () => ({
          read: async () => {
            dropRead += 1
            if (dropRead === 1) {
              return {
                done: false,
                value: encoder.encode('id: evt-41\nevent: chunk\ndata: {"type":"chunk","content":"前段"}\n\n'),
              }
            }
            throw new Error('stream drop')
          },
          cancel: vi.fn(),
        }),
      },
    }
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(droppedStreamResp)
      .mockResolvedValueOnce({ ok: false, status: 401, headers: { get: () => null } })
      .mockResolvedValueOnce(makeStreamResponse([
        'event: chunk\ndata: {"type":"chunk","content":"续传段"}\n\n',
      ]))
    vi.stubGlobal('fetch', fetchMock)

    const chunks: SSEMessage[] = []
    sseService.on('chunk', (d: SSEMessage) => chunks.push(d))

    const ok = await sseService.post('stream', { content: 'hi' })

    expect(ok).toBe(true)
    expect(mockedSilentRefresh).toHaveBeenCalledTimes(1)
    expect(fetchMock).toHaveBeenCalledTimes(3)
    const retryHeaders = fetchMock.mock.calls[2][1].headers as Record<string, string>
    expect(retryHeaders.Authorization).toBe('Bearer tok-fresh')
    expect(retryHeaders['Last-Event-ID']).toBe('evt-41')
    expect(chunks.map((c) => c.content)).toEqual(['前段', '续传段'])
  })

  it('401 后静默刷新失败：不死循环重试，派发 error 并返回 false', async () => {
    mockedSilentRefresh.mockRejectedValueOnce(new Error('refresh rejected'))
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 401,
      headers: { get: () => null },
    })
    vi.stubGlobal('fetch', fetchMock)

    const errors: SSEMessage[] = []
    sseService.on('error', (d: SSEMessage) => errors.push(d))

    const ok = await sseService.post('stream', { content: 'hi' })

    expect(ok).toBe(false)
    expect(mockedSilentRefresh).toHaveBeenCalledTimes(1)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(errors).toHaveLength(1)
  })

  it('M4：无 event: 行的 data 帧按 data.type=chunk 派发，不被强制改写为 message', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(makeStreamResponse([
      'data: {"type":"chunk","content":"纯data帧"}\n\n',
    ])))
    const chunks: SSEMessage[] = []
    const messages: SSEMessage[] = []
    sseService.on('chunk', (d: SSEMessage) => chunks.push(d))
    sseService.on('message', (d: SSEMessage) => messages.push(d))

    const ok = await sseService.post('stream', { content: 'hi' })

    expect(ok).toBe(true)
    expect(chunks.map((c) => c.content)).toEqual(['纯data帧'])
    expect(messages).toHaveLength(0)
  })

  it('M7b & I3：无尾部空行的尾帧通过 flush 送达，且 data: null 不崩溃、不阻断后续帧', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(makeStreamResponse([
      'data: null\n\n',
      'event: chunk\ndata: {"type":"chunk","content":"尾帧"}',
    ])))
    const chunks: SSEMessage[] = []
    const errors: SSEMessage[] = []
    sseService.on('chunk', (d: SSEMessage) => chunks.push(d))
    sseService.on('error', (d: SSEMessage) => errors.push(d))

    const ok = await sseService.post('stream', { content: 'hi' })

    expect(ok).toBe(true)
    expect(chunks.map((c) => c.content)).toEqual(['尾帧'])
    expect(errors).toHaveLength(0)
  })

  it('M7a：401 刷新返回空字符串 token → 只请求一次、返回 false 并派发 error', async () => {
    mockedSilentRefresh.mockResolvedValueOnce('')
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 401,
      headers: { get: () => null },
    })
    vi.stubGlobal('fetch', fetchMock)

    const errors: SSEMessage[] = []
    sseService.on('error', (d: SSEMessage) => errors.push(d))

    const ok = await sseService.post('stream', { content: 'hi' })

    expect(ok).toBe(false)
    expect(mockedSilentRefresh).toHaveBeenCalledTimes(1)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(errors).toHaveLength(1)
  })

  it('C1：401 在途刷新期间 abort() → 不重放、不派发 error', async () => {
    let rejectRefresh!: (err: Error) => void
    mockedSilentRefresh.mockReturnValueOnce(new Promise<string>((_, reject) => {
      rejectRefresh = reject
    }))
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 401,
      headers: { get: () => null },
    })
    vi.stubGlobal('fetch', fetchMock)

    const errors: SSEMessage[] = []
    sseService.on('error', (d: SSEMessage) => errors.push(d))

    const pending = sseService.post('stream', { content: 'hi' })
    await vi.waitFor(() => expect(mockedSilentRefresh).toHaveBeenCalledTimes(1))
    sseService.abort()
    rejectRefresh(new Error('refresh failed after abort'))
    const ok = await pending

    expect(ok).toBe(false)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(errors).toHaveLength(0)
  })

  it('C1：旧请求 #1 被新请求 #2 取代后刷新失败 → 不污染新请求状态或派发 error', async () => {
    let rejectReq1Refresh!: (err: Error) => void
    mockedSilentRefresh.mockReturnValueOnce(new Promise<string>((_, reject) => {
      rejectReq1Refresh = reject
    }))
    const fetchMock = vi.fn()
      .mockResolvedValueOnce({ ok: false, status: 401, headers: { get: () => null } })
      .mockResolvedValueOnce(makeStreamResponse([
        'event: chunk\ndata: {"type":"chunk","content":"新请求内容"}\n\n',
      ]))
    vi.stubGlobal('fetch', fetchMock)

    const errors: SSEMessage[] = []
    const chunks: SSEMessage[] = []
    sseService.on('error', (d: SSEMessage) => errors.push(d))
    sseService.on('chunk', (d: SSEMessage) => chunks.push(d))

    const req1 = sseService.post('stream', { content: 'old' })
    await vi.waitFor(() => expect(mockedSilentRefresh).toHaveBeenCalledTimes(1))
    const req2 = sseService.post('stream', { content: 'new' })
    const ok2 = await req2
    rejectReq1Refresh(new Error('stale refresh failed'))
    const ok1 = await req1

    expect(ok2).toBe(true)
    expect(ok1).toBe(false)
    expect(chunks.map((c) => c.content)).toEqual(['新请求内容'])
    expect(errors).toHaveLength(0)
  })
})

