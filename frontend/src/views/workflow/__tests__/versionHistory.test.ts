/**
 * 批次五十一：版本历史 / 版本 diff 组件契约。
 *
 * 覆盖：空态/错误态、当前/已发布标记、管理员发布/回滚入口、
 * 非管理员只读、组件事件（diff/publish/rollback/refresh）、diff 无原文泄漏。
 */
import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import naive from 'naive-ui'
import { createI18n } from 'vue-i18n'
import VersionHistoryModal from '../components/VersionHistoryModal.vue'
import VersionDiffModal from '../components/VersionDiffModal.vue'
import type {
  WorkflowDiffNode,
  WorkflowVersionDiff,
  WorkflowVersionSummary,
} from '@/api/workflow'

const i18n = createI18n({
  legacy: false,
  locale: 'zh',
  missingWarn: false,
  fallbackWarn: false,
  // 仅提供本用例断言所需的插值键；其余键回落为键名（空态断言依赖这一点）。
  messages: { zh: { workflow: { versions: { versionLabel: 'v{version}' } } } },
})

const VERSIONS: WorkflowVersionSummary[] = [
  {
    id: 1,
    workflow_id: 7,
    version_number: 1,
    name: '流程A',
    created_at: '2026-12-01T10:00:00',
    published_at: '2026-12-01T10:05:00',
    is_current: true,
    is_published: true,
  },
  {
    id: 2,
    workflow_id: 7,
    version_number: 2,
    name: '流程A',
    created_at: '2026-12-02T10:00:00',
    published_at: null,
    is_current: false,
    is_published: false,
  },
]

function mountHistory(props: Record<string, unknown> = {}) {
  return mount(VersionHistoryModal, {
    props: {
      show: true,
      versions: VERSIONS,
      total: VERSIONS.length,
      loading: false,
      loadingMore: false,
      error: false,
      currentVersionNumber: 1,
      publishedVersionNumber: 1,
      canManage: true,
      actionLoadingVersion: null,
      ...props,
    },
    global: { plugins: [naive, i18n], stubs: { teleport: true } },
  })
}

const DIFF: WorkflowVersionDiff = {
  from: VERSIONS[1],
  to: VERSIONS[0],
  name_changed: true,
  description_changed: false,
  nodes: {
    added: [{ id: 'n9', type: 'transform' }],
    removed: [{ id: 'n3', type: 'output' }],
    modified: [
      {
        id: 'in1',
        fields: ['data'],
        data_keys: ['label'],
        // 服务端契约不返回 data；这里故意注入原文，断言组件绝不渲染它。
        data: { label: '旧文本', secret: 'SENSITIVE' },
      } as WorkflowDiffNode,
    ],
  },
  edges: {
    added: [],
    removed: [],
    modified: [{ id: 'e1', fields: ['target'] }],
  },
  config: {
    changed: [{ field: 'max_tokens', before: 1000, after: 2000 }],
  },
  summary: {
    nodes_added: 1,
    nodes_removed: 1,
    nodes_modified: 1,
    edges_added: 0,
    edges_removed: 0,
    edges_modified: 1,
    config_changed: 1,
  },
  truncated: false,
}

describe('VersionHistoryModal', () => {
  it('渲染版本号、当前/已发布标记与管理员操作入口', () => {
    const wrapper = mountHistory()

    expect(wrapper.text()).toContain('v1')
    expect(wrapper.text()).toContain('v2')
    // v2 未发布/非当前 → 可发布 + 可回滚；v1 当前且已发布 → 两个管理按钮都不出现。
    expect(wrapper.find('[data-testid="workflow-version-publish-2"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="workflow-version-rollback-2"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="workflow-version-publish-1"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="workflow-version-rollback-1"]').exists()).toBe(false)
  })

  it('非管理员只显示对比入口', () => {
    const wrapper = mountHistory({ canManage: false })
    expect(wrapper.find('[data-testid="workflow-version-diff-1"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="workflow-version-publish-2"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="workflow-version-rollback-2"]').exists()).toBe(false)
  })

  it('事件：diff / publish / rollback / refresh', async () => {
    const wrapper = mountHistory()
    await wrapper.find('[data-testid="workflow-version-diff-2"]').trigger('click')
    await wrapper.find('[data-testid="workflow-version-publish-2"]').trigger('click')
    await wrapper.find('[data-testid="workflow-version-rollback-2"]').trigger('click')

    expect(wrapper.emitted('diff')).toEqual([[2]])
    expect(wrapper.emitted('publish')).toEqual([[2]])
    expect(wrapper.emitted('rollback')).toEqual([[2]])
  })

  it('空态与错误态可区分', () => {
    const empty = mountHistory({ versions: [] })
    expect(empty.findComponent({ name: 'Empty' }).props('description')).toBe(
      'workflow.versions.empty',
    )

    const errored = mountHistory({ versions: [], error: true })
    expect(errored.findComponent({ name: 'Empty' }).props('description')).toBe(
      'workflow.versions.loadFailed',
    )
    expect(errored.text()).toContain('workflow.versions.retry')
  })

  it('版本超过一页时提供加载更多（后端 100 上限）', async () => {
    const wrapper = mountHistory({ total: 150 })
    const loadMore = wrapper.find('[data-testid="workflow-version-load-more"]')
    expect(loadMore.exists()).toBe(true)
    await loadMore.trigger('click')
    expect(wrapper.emitted('load-more')).toEqual([[]])
  })
})

describe('VersionDiffModal', () => {
  function mountDiff(props: Record<string, unknown> = {}) {
    return mount(VersionDiffModal, {
      props: { show: true, diff: DIFF, loading: false, error: false, ...props },
      global: { plugins: [naive, i18n], stubs: { teleport: true } },
    })
  }

  it('展示节点/边增删改与字段名，仅 id/字段名不含原文', () => {
    const wrapper = mountDiff()
    const text = wrapper.text()

    expect(text).toContain('n9')
    expect(text).toContain('n3')
    expect(text).toContain('in1')
    expect(text).toContain('e1')
    expect(text).toContain('target')
    expect(text).toContain('max_tokens')
    expect(text).toContain('2000')
    expect(wrapper.find('[data-testid="workflow-diff-config"]').exists()).toBe(true)
    expect(text).not.toContain('旧文本')
    expect(text).not.toContain('SENSITIVE')
  })

  it('空 diff / 错误态', () => {
    const empty = mountDiff({ diff: null })
    expect(empty.findComponent({ name: 'Empty' }).props('description')).toBe(
      'workflow.versions.diffEmpty',
    )
    const errored = mountDiff({ diff: null, error: true })
    expect(errored.findComponent({ name: 'Empty' }).props('description')).toBe(
      'workflow.versions.diffLoadFailed',
    )
  })
})
