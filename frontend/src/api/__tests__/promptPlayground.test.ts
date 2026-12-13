/**
 * 批次六十三：Prompt Playground API client 契约测试。
 * 锁路径 / 方法 / query / silent header / auto-score 超时 / promote 字面量 confirm。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn()
}))

vi.mock('@/utils/request', () => ({
  default: { get: mocks.get, post: mocks.post, patch: mocks.patch }
}))

import {
  PROMPT_PLAYGROUND_AUTO_SCORE_TIMEOUT_MS,
  promptPlaygroundApi
} from '@/api/promptPlayground'

beforeEach(() => {
  vi.clearAllMocks()
  for (const fn of [mocks.get, mocks.post, mocks.patch]) {
    fn.mockResolvedValue({ data: { success: true, data: {} } })
  }
})

describe('promptPlayground api client', () => {
  it('list/detail/runs/compare use org-scoped paths and query params', async () => {
    await promptPlaygroundApi.listExperiments({ status: 'running', page: 2, page_size: 10 })
    expect(mocks.get).toHaveBeenCalledWith('/prompt-playground/experiments', {
      params: { status: 'running', page: 2, page_size: 10 }
    })

    await promptPlaygroundApi.getExperiment('exp a/b')
    expect(mocks.get).toHaveBeenCalledWith('/prompt-playground/experiments/exp%20a%2Fb')

    await promptPlaygroundApi.listRuns('exp-1', {
      variant_id: 'var-1',
      status: 'failed',
      page: 1,
      page_size: 20
    })
    expect(mocks.get).toHaveBeenCalledWith('/prompt-playground/experiments/exp-1/runs', {
      params: { variant_id: 'var-1', status: 'failed', page: 1, page_size: 20 }
    })

    await promptPlaygroundApi.compare('exp-1')
    expect(mocks.get).toHaveBeenCalledWith('/prompt-playground/experiments/exp-1/compare')

    await promptPlaygroundApi.getExperimentProgress('exp-1')
    expect(mocks.get).toHaveBeenCalledWith('/prompt-playground/experiments/exp-1/progress', {
      headers: { 'X-Silent-Error': '1' }
    })
  })

  it('create/run/reset/archive/score/autoScore/promote use the exact backend contract', async () => {
    const payload = {
      name: '实验',
      dataset: { kind: 'golden' as const, limit: 80 },
      variants: [
        { name: 'v1', prompt: 'p', model: 'deepseek-chat' },
        { name: 'v2', prompt: 'q', model: 'deepseek-chat' }
      ]
    }
    await promptPlaygroundApi.createExperiment(payload)
    expect(mocks.post).toHaveBeenCalledWith('/prompt-playground/experiments', payload, {
      headers: { 'X-Silent-Error': '1' }
    })

    await promptPlaygroundApi.run('exp-1')
    expect(mocks.post).toHaveBeenCalledWith(
      '/prompt-playground/experiments/exp-1/run',
      undefined,
      { headers: { 'X-Silent-Error': '1' } }
    )

    await promptPlaygroundApi.reset('exp-1')
    await promptPlaygroundApi.archive('exp-1')
    expect(mocks.post).toHaveBeenCalledWith(
      '/prompt-playground/experiments/exp-1/reset',
      undefined,
      { headers: { 'X-Silent-Error': '1' } }
    )
    expect(mocks.post).toHaveBeenCalledWith(
      '/prompt-playground/experiments/exp-1/archive',
      undefined,
      { headers: { 'X-Silent-Error': '1' } }
    )

    await promptPlaygroundApi.scoreRun('exp-1', 'run a/b', { score: 4 })
    expect(mocks.patch).toHaveBeenCalledWith(
      '/prompt-playground/experiments/exp-1/runs/run%20a%2Fb',
      { score: 4 },
      { headers: { 'X-Silent-Error': '1' } }
    )

    await promptPlaygroundApi.autoScore('exp-1', { limit: 10 })
    expect(mocks.post).toHaveBeenCalledWith(
      '/prompt-playground/experiments/exp-1/auto-score',
      { limit: 10 },
      {
        headers: { 'X-Silent-Error': '1' },
        timeout: PROMPT_PLAYGROUND_AUTO_SCORE_TIMEOUT_MS
      }
    )
    expect(PROMPT_PLAYGROUND_AUTO_SCORE_TIMEOUT_MS).toBeGreaterThanOrEqual(120_000)

    await promptPlaygroundApi.promote('exp-1', 'var-1', { confirm: true })
    expect(mocks.post).toHaveBeenCalledWith(
      '/prompt-playground/experiments/exp-1/variants/var-1/promote',
      { confirm: true },
      { headers: { 'X-Silent-Error': '1' } }
    )
  })

  it('CSV export requests a blob with silent errors', async () => {
    await promptPlaygroundApi.exportCsv('exp-1')
    expect(mocks.get).toHaveBeenCalledWith(
      '/prompt-playground/experiments/exp-1/export.csv',
      { responseType: 'blob', headers: { 'X-Silent-Error': '1' } }
    )
  })
})
