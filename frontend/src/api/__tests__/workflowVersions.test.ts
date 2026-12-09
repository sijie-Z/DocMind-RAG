/**
 * 批次五十一：工作流版本 API 请求契约。
 *
 * 真值（backend/app/api/v1/endpoints/workflow.py）：
 *   GET  /workflows/{id}/versions              列表（分页）
 *   GET  /workflows/{id}/versions/{n}          详情
 *   GET  /workflows/{id}/versions/diff?from&to 结构化 diff
 *   POST /workflows/{id}/publish               {version_number}
 *   POST /workflows/{id}/rollback              {version_number}
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'

const { getMock, postMock } = vi.hoisted(() => ({
  getMock: vi.fn().mockResolvedValue({ data: {} }),
  postMock: vi.fn().mockResolvedValue({ data: {} }),
}))

vi.mock('@/utils/request', () => ({
  default: {
    get: getMock,
    post: postMock,
    put: vi.fn(),
    delete: vi.fn(),
  },
}))

import {
  getWorkflowVersions,
  getWorkflowVersion,
  diffWorkflowVersions,
  publishWorkflowVersion,
  rollbackWorkflow,
} from '../workflow'

describe('workflow versions API 契约', () => {
  beforeEach(() => {
    getMock.mockClear()
    postMock.mockClear()
  })

  it('列表带分页参数；silent 时带 X-Silent-Error 头', async () => {
    await getWorkflowVersions(7, { limit: 100 }, { silent: true })

    const [url, config] = getMock.mock.calls[0]
    expect(url).toBe('/workflows/7/versions')
    expect(config.params).toEqual({ limit: 100 })
    expect(config.headers).toEqual({ 'X-Silent-Error': '1' })
  })

  it('详情走版本号路径', async () => {
    await getWorkflowVersion(7, 3)
    expect(getMock).toHaveBeenCalledWith('/workflows/7/versions/3', undefined)
  })

  it('diff 使用 from/to query（不是 from_version/to_version）', async () => {
    await diffWorkflowVersions(7, 2, 5, { silent: true })

    const [url, config] = getMock.mock.calls[0]
    expect(url).toBe('/workflows/7/versions/diff')
    expect(config.params).toEqual({ from: 2, to: 5 })
    expect(config.headers).toEqual({ 'X-Silent-Error': '1' })
  })

  it('发布/回滚均以 version_number 为 body', async () => {
    await publishWorkflowVersion(7, 4)
    expect(postMock.mock.calls[0]).toEqual(['/workflows/7/publish', { version_number: 4 }])

    await rollbackWorkflow(7, 2)
    expect(postMock.mock.calls[1]).toEqual(['/workflows/7/rollback', { version_number: 2 }])
  })
})
