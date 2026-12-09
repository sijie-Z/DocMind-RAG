/**
 * 批次五十一：工作流 store 的版本指针状态。
 *
 * 版本号来自后端（创建/保存/详情/版本列表响应）；store 只缓存展示值，
 * 不做任何版本号推算。
 */
import { describe, it, expect, beforeEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useWorkflowStore } from '../workflow'

describe('workflow store · version pointers', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
  })

  it('loadWorkflow 读取版本号；缺省/非数字归 null（历史工作流）', () => {
    const store = useWorkflowStore()
    store.loadWorkflow({
      id: 7,
      name: 'wf',
      flow_data: { nodes: [], edges: [] },
      current_version_number: 3,
      published_version_number: 2,
    })
    expect(store.currentVersionNumber).toBe(3)
    expect(store.publishedVersionNumber).toBe(2)

    store.loadWorkflow({ id: 8, name: 'legacy', flow_data: { nodes: [], edges: [] } })
    expect(store.currentVersionNumber).toBeNull()
    expect(store.publishedVersionNumber).toBeNull()

    store.setVersionInfo(undefined, null)
    expect(store.currentVersionNumber).toBeNull()
    expect(store.publishedVersionNumber).toBeNull()
  })

  it('clearWorkflow 重置版本指针', () => {
    const store = useWorkflowStore()
    store.setVersionInfo(5, 4)
    store.clearWorkflow()
    expect(store.currentVersionNumber).toBeNull()
    expect(store.publishedVersionNumber).toBeNull()
  })
})
