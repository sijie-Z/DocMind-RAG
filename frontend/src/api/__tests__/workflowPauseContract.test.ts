/**
 * 批次七十一：暂停执行 API 契约（列表/恢复/拒绝/取消/校验）。
 *
 * 真值：backend endpoints `/workflows/executions/paused`、`/resume`、`/reject`、
 * `/cancel`、`/workflows/{id}/validate`。变异点：URL/请求体漂移 → 本文件红。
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
  getPausedExecutions,
  resumeWorkflowExecution,
  rejectWorkflowExecution,
  cancelWorkflowExecution,
  validateWorkflow,
} from '../workflow'

describe('workflow pause/HITL API contract', () => {
  beforeEach(() => {
    getMock.mockClear()
    postMock.mockClear()
  })

  it('lists paused executions with workflow filter', async () => {
    await getPausedExecutions({ workflow_id: 7, limit: 50 })
    expect(getMock).toHaveBeenCalledWith('/workflows/executions/paused', {
      params: { workflow_id: 7, limit: 50 },
    })
  })

  it('resume posts approve/reject decision with one-time token', async () => {
    await resumeWorkflowExecution(12, {
      decision: 'approve',
      comment: 'ok',
      resume_token: 'tok',
    })
    expect(postMock).toHaveBeenCalledWith('/workflows/executions/12/resume', {
      decision: 'approve',
      comment: 'ok',
      resume_token: 'tok',
    })
  })

  it('reject posts reason + token', async () => {
    await rejectWorkflowExecution(13, { reason: 'no', resume_token: 'tok2' })
    expect(postMock).toHaveBeenCalledWith('/workflows/executions/13/reject', {
      reason: 'no',
      resume_token: 'tok2',
    })
  })

  it('cancel posts to execution cancel endpoint', async () => {
    await cancelWorkflowExecution(14)
    expect(postMock).toHaveBeenCalledWith('/workflows/executions/14/cancel')
  })

  it('validate posts to workflow validate endpoint', async () => {
    await validateWorkflow(7)
    expect(postMock).toHaveBeenCalledWith('/workflows/7/validate', {}, undefined)
  })
})
