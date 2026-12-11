/**
 * 批次五十一：编辑器发布 / 回滚入口接线。
 *
 * 覆盖：管理员入口由 user store 决定（普通用户不显示）、发布当前版本走确认框、
 * 回滚必须二次确认（文案说明会生成新版本）且确认后才调用 API。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import naive from 'naive-ui'
import { createI18n } from 'vue-i18n'

interface DialogOptions {
  title?: string
  content?: string
  onPositiveClick?: () => unknown
  onNegativeClick?: () => unknown
}

const { dialogState, dialogWarning } = vi.hoisted(() => {
  const state = { decision: 'cancel' as 'cancel' | 'confirm', calls: [] as DialogOptions[] }
  const warning = vi.fn((opts: DialogOptions) => {
    state.calls.push(opts)
    if (state.decision === 'confirm') opts.onPositiveClick?.()
    else opts.onNegativeClick?.()
  })
  return { dialogState: state, dialogWarning: warning }
})

vi.mock('naive-ui', async (importOriginal) => {
  const actual = await importOriginal<typeof import('naive-ui')>()
  return { ...actual, useDialog: () => ({ warning: dialogWarning, info: vi.fn() }) }
})

vi.mock('@/utils/message', () => {
  const message = {
    success: vi.fn(),
    error: vi.fn(),
    warning: vi.fn(),
    info: vi.fn(),
    loading: vi.fn(),
  }
  return { useDedupedMessage: () => message, default: () => message }
})

const { apiMocks } = vi.hoisted(() => ({
  apiMocks: {
    getWorkflow: vi.fn(),
    createWorkflow: vi.fn(),
    updateWorkflow: vi.fn(),
    executeWorkflowStream: vi.fn(),
    getWorkflows: vi.fn(),
    getNodeDefinitions: vi.fn(),
    getWorkflowVersions: vi.fn(),
    diffWorkflowVersions: vi.fn(),
    publishWorkflowVersion: vi.fn(),
    rollbackWorkflow: vi.fn(),
  },
}))

vi.mock('@/api/workflow', () => apiMocks)
vi.mock('@/api/agent', () => ({
  agentApi: { listSkills: vi.fn().mockResolvedValue({ data: { data: [] } }) },
}))

import WorkflowEditor from '../editor.vue'
import { useUserStore } from '@/stores/user'
import { useWorkflowStore } from '@/stores/workflow'
import zh from '@/locales/zh'

const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh } })
const sharedPinia = createPinia()

async function mountEditor() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/workflow/editor', name: 'WorkflowEditor', component: { template: '<div />' } },
    ],
  })
  await router.push('/workflow/editor?id=7')
  await router.isReady()
  const Host = defineComponent({ render: () => h(WorkflowEditor) })
  const wrapper = mount(Host, {
    global: {
      plugins: [naive, sharedPinia, router, i18n],
      stubs: { VueFlow: true, Background: true, Controls: true, MiniMap: true },
    },
  })
  await flushPromises()
  await nextTick()
  return wrapper
}

type EditorVm = {
  canManageVersions: boolean
  currentWorkflowId: number | null
  confirmRollback: (versionNumber: number) => void
  confirmPublish: (versionNumber: number) => void
  confirmPublishCurrent: () => void
}

describe('workflow editor · 版本发布/回滚入口（批次五十一）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    dialogState.calls = []
    dialogState.decision = 'cancel'
    setActivePinia(sharedPinia)
    apiMocks.getWorkflow.mockResolvedValue({
      data: {
        data: {
          id: 7,
          name: 'wf',
          is_active: true,
          flow_data: { nodes: [], edges: [] },
          current_version_number: 3,
          published_version_number: 2,
        },
      },
    })
    apiMocks.getWorkflows.mockResolvedValue({ data: { data: { items: [], total: 0 } } })
    apiMocks.getNodeDefinitions.mockResolvedValue({ data: { data: [] } })
    apiMocks.publishWorkflowVersion.mockResolvedValue({
      data: { data: { current_version_number: 3, published_version_number: 3 } },
    })
    apiMocks.rollbackWorkflow.mockResolvedValue({
      data: {
        data: {
          version: { version_number: 4 },
          current_version_number: 4,
          published_version_number: 2,
        },
      },
    })
    const user = useUserStore()
    user.userInfo = {
      id: 1,
      username: 'u',
      is_superuser: false,
      is_org_admin: false,
    } as never
  })

  afterEach(() => {
    vi.useRealTimers()
    // 模块级 composable 单例：清理用户态，避免污染其它用例。
    const user = useUserStore()
    user.userInfo = null
  })

  it('发布入口仅组织管理员可见（基于 user store，而非硬编码）', async () => {
    const wrapper = await mountEditor()
    const vm = wrapper.findComponent(WorkflowEditor).vm as unknown as EditorVm
    expect(vm.canManageVersions).toBe(false)

    useUserStore().userInfo = {
      id: 1,
      username: 'u',
      is_superuser: false,
      is_org_admin: true,
    } as never
    await nextTick()
    expect(vm.canManageVersions).toBe(true)

    // 后端同样接受显式 organization:update（无需 OrgAdmin 角色）。
    useUserStore().userInfo = {
      id: 1,
      username: 'u',
      is_superuser: false,
      is_org_admin: false,
      permissions: ['organization:update'],
    } as never
    await nextTick()
    expect(vm.canManageVersions).toBe(true)
  })

  it('工具栏同时显示当前版本与已发布版本（执行绑定已发布版本）', async () => {
    const wrapper = await mountEditor()
    expect(wrapper.find('[data-testid="workflow-current-version"]').text()).toContain('v3')
    const published = wrapper.find('[data-testid="workflow-published-version"]')
    expect(published.exists()).toBe(true)
    expect(published.text()).toContain('v2')
  })

  it('回滚先确认（文案说明生成新版本），确认后才调用 API', async () => {
    const wrapper = await mountEditor()
    const vm = wrapper.findComponent(WorkflowEditor).vm as unknown as EditorVm

    vm.confirmRollback(2)
    expect(dialogWarning).toHaveBeenCalledTimes(1)
    expect(dialogState.calls[0].title).toBe('回滚到 v2')
    expect(dialogState.calls[0].content).toContain('新的当前版本')
    expect(dialogState.calls[0].content).toContain('历史版本不会被改写')
    expect(apiMocks.rollbackWorkflow).not.toHaveBeenCalled()

    dialogState.decision = 'confirm'
    vm.confirmRollback(2)
    await flushPromises()
    expect(apiMocks.rollbackWorkflow).toHaveBeenCalledWith(7, 2)
  })

  it('发布当前版本先确认，确认后按 current_version_number 调用 API', async () => {
    const wrapper = await mountEditor()
    const vm = wrapper.findComponent(WorkflowEditor).vm as unknown as EditorVm

    dialogState.decision = 'confirm'
    vm.confirmPublishCurrent()
    await flushPromises()

    expect(dialogWarning).toHaveBeenCalledTimes(1)
    expect(apiMocks.publishWorkflowVersion).toHaveBeenCalledWith(7, 3)
  })

  it('回滚后的程序化重载不自动保存；真实编辑后才恢复自动保存', async () => {
    const wrapper = await mountEditor()
    const vm = wrapper.findComponent(WorkflowEditor).vm as unknown as EditorVm
    const store = useWorkflowStore()
    apiMocks.updateWorkflow.mockClear()

    apiMocks.rollbackWorkflow.mockResolvedValueOnce({
      data: {
        data: {
          version: { version_number: 3 },
          current_version_number: 3,
          published_version_number: 2,
        },
      },
    })
    // 回滚后的静默重载：服务端返回 v3 快照（单节点）。
    apiMocks.getWorkflow.mockResolvedValueOnce({
      data: {
        data: {
          id: 7,
          name: 'wf',
          is_active: true,
          flow_data: {
            nodes: [
              {
                id: 'input_1',
                type: 'input',
                position: { x: 0, y: 0 },
                data: { label: '输入', type: 'input' },
              },
            ],
            edges: [],
          },
          current_version_number: 3,
          published_version_number: 2,
        },
      },
    })

    vi.useFakeTimers()
    dialogState.decision = 'confirm'
    vm.confirmRollback(1)
    await flushPromises()
    await vi.advanceTimersByTimeAsync(1_000)

    // 回滚触发的画布重载等同于已持久化基线：不得生成 v4。
    expect(apiMocks.updateWorkflow).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="workflow-current-version"]').text()).toContain('v3')

    // 真实用户编辑 → 自动保存恢复。
    store.setNodes([
      ...store.nodes,
      {
        id: 'output_new',
        type: 'output',
        position: { x: 200, y: 0 },
        data: { label: '输出', type: 'output' },
      },
    ])
    await nextTick()
    await vi.advanceTimersByTimeAsync(600)
    await flushPromises()
    expect(apiMocks.updateWorkflow).toHaveBeenCalledTimes(1)
  })

  it('版本历史里发布指定版本也先确认', async () => {
    const wrapper = await mountEditor()
    const vm = wrapper.findComponent(WorkflowEditor).vm as unknown as EditorVm

    vm.confirmPublish(2)
    expect(dialogWarning).toHaveBeenCalledTimes(1)
    expect(dialogState.calls[0].content).toContain('v2')
    expect(apiMocks.publishWorkflowVersion).not.toHaveBeenCalled()

    dialogState.decision = 'confirm'
    vm.confirmPublish(2)
    await flushPromises()
    expect(apiMocks.publishWorkflowVersion).toHaveBeenCalledWith(7, 2)
  })
})
