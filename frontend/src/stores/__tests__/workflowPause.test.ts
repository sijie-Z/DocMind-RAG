/**
 * 批次七十一：HITL 暂停状态与执行边类型持久化（Pinia store）。
 *
 * 变异点：
 * - markExecutionPaused 不落 pausedExecution → 暂停原因/继续按钮不显示，用例红；
 * - getFlowData 丢弃 edgeType → 并行/error 边保存后退化，用例红。
 */
import { describe, it, expect, beforeEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import { useWorkflowStore } from '../workflow'

describe('workflow pause state (batch 71)', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
  })

  it('markExecutionPaused stores reason/token and stops executing state', () => {
    const store = useWorkflowStore()
    store.startExecution()
    expect(store.isExecuting).toBe(true)
    store.markExecutionPaused({
      executionId: 42,
      reason: '需要主管审批',
      resumeToken: 'tok',
      nodeId: 'ap1',
    })
    expect(store.isExecuting).toBe(false)
    expect(store.pausedExecution).toEqual({
      executionId: 42,
      reason: '需要主管审批',
      resumeToken: 'tok',
      nodeId: 'ap1',
      expiresAt: null,
    })
    store.clearExecutionPause()
    expect(store.pausedExecution).toBeNull()
  })

  it('markExecutionFailed clears pause state', () => {
    const store = useWorkflowStore()
    store.markExecutionPaused({ executionId: 1, reason: 'r', resumeToken: 't' })
    store.markExecutionFailed('boom')
    expect(store.pausedExecution).toBeNull()
  })

  it('getFlowData preserves explicit edgeType', () => {
    const store = useWorkflowStore()
    store.setNodes([
      { id: 'a', type: 'transform', position: { x: 0, y: 0 }, data: { label: 'a', type: 'transform' } },
      { id: 'b', type: 'output', position: { x: 1, y: 0 }, data: { label: 'b', type: 'output' } },
    ] as never)
    store.setEdges([
      { id: 'e1', source: 'a', target: 'b', edgeType: 'parallel' },
    ] as never)
    const flow = store.getFlowData()
    expect(flow.edges[0].edgeType).toBe('parallel')
  })
})
