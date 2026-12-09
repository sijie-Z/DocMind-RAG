/**
 * 批次五十一：版本 UI 复用既有编辑器路由（未新增页面）。
 * 保证 `WorkflowEditor?id=N` 仍可解析，且归属「工作流」菜单/面包屑。
 */
import { describe, it, expect } from 'vitest'
import { createRouter, createMemoryHistory } from 'vue-router'
import { routes } from '../index'

describe('workflow editor route（版本历史入口）', () => {
  it('WorkflowEditor 可解析 ?id= 并归属 Workflow 菜单', () => {
    const router = createRouter({ history: createMemoryHistory(), routes })
    const resolved = router.resolve({ name: 'WorkflowEditor', query: { id: '7' } })

    expect(resolved.fullPath).toBe('/workflow/editor?id=7')
    expect(resolved.meta.activeMenu).toBe('Workflow')
    expect(resolved.meta.title).toBe('router.workflowEditor')
  })
})
