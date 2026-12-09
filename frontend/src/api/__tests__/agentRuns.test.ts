/**
 * 批次五十：agentRuns API client 契约测试。
 * 锁 URL/params/silent-header/blob 下载与 Content-Disposition 解析。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'

const getMock = vi.hoisted(() => vi.fn())

vi.mock('@/utils/request', () => ({ default: { get: getMock } }))

import {
  exportAgentRunsCsv,
  exportAgentTraceCsv,
  filenameFromDisposition,
  getAgentRunTrace,
  listAgentRuns
} from '@/api/agentRuns'

beforeEach(() => {
  getMock.mockReset()
  getMock.mockResolvedValue({ data: {} })
})

describe('agentRuns api client', () => {
  it('lists runs with org scope, filters and silent error header', async () => {
    await listAgentRuns(7, { page: 2, page_size: 50, status: 'failed' })
    expect(getMock).toHaveBeenCalledWith('/organizations/7/agent-runs', {
      params: { page: 2, page_size: 50, status: 'failed' },
      headers: { 'X-Silent-Error': '1' }
    })
  })

  it('fetches a single trace with encoded task id', async () => {
    await getAgentRunTrace(7, 'task a/b')
    expect(getMock).toHaveBeenCalledWith(
      '/organizations/7/agent-runs/task%20a%2Fb/trace',
      { headers: { 'X-Silent-Error': '1' } }
    )
  })

  it('exports runs as blob with bounded filters', async () => {
    await exportAgentRunsCsv(7, { primary_model: 'deepseek-chat' })
    expect(getMock).toHaveBeenCalledWith('/organizations/7/agent-runs/export', {
      params: { primary_model: 'deepseek-chat' },
      responseType: 'blob',
      timeout: 60000,
      headers: { 'X-Silent-Error': '1' }
    })
  })

  it('exports trace call details as blob', async () => {
    await exportAgentTraceCsv(7, 'task-1')
    expect(getMock).toHaveBeenCalledWith(
      '/organizations/7/agent-runs/task-1/trace/export',
      { responseType: 'blob', timeout: 60000, headers: { 'X-Silent-Error': '1' } }
    )
  })

  it('parses Content-Disposition filenames safely', () => {
    expect(
      filenameFromDisposition('attachment; filename="agent-runs-7.csv"', 'fallback')
    ).toBe('agent-runs-7.csv')
    expect(
      filenameFromDisposition("attachment; filename*=UTF-8''agent%20trace.csv", 'fallback')
    ).toBe('agent trace.csv')
    expect(filenameFromDisposition('attachment; filename="../../evil.csv"', 'fallback')).toBe(
      '.._.._evil.csv'
    )
    expect(filenameFromDisposition(undefined, 'fallback')).toBe('fallback')
    expect(filenameFromDisposition(42, 'fallback')).toBe('fallback')
  })
})
