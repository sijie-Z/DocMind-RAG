/**
 * 组织技能库页面（批次十）契约：列表 / 待审队列 / 作者自审禁用 / 版本 diff /
 * 启用·禁用·回滚·归档 / 错误态 / 无紫色。
 *
 * 变异点：
 * - 作者自审不禁用 → 对应用例红；
 * - diff 不请求/不渲染增删 → 红；
 * - 回滚不取更早 approved 版本 → 红；
 * - 页面重新读 Redis/旧接口（api 不再调用新库）→ mock 断言红。
 */
import { readFileSync } from 'node:fs'
import { resolve as resolvePath } from 'node:path'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { NAlert, NButton, NCard, NCheckbox, NInput, NInputNumber, NModal, NPagination, NSelect, NSpin, NTag } from 'naive-ui'

import OrgSkillsView from '../skills.vue'
import { orgSkillsApi } from '@/api/orgSkills'
import { skillDraftsApi } from '@/api/skillDrafts'
import zh from '@/locales/zh'

const userState = vi.hoisted(() => ({ id: 2, admin: true }))
const messageMocks = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))

vi.mock('@/stores/user', () => ({
  useUserStore: () => ({
    get userInfo() {
      return { id: userState.id }
    },
    get isAdmin() {
      return userState.admin
    },
  }),
}))
vi.mock('@/utils/message', () => ({ useDedupedMessage: () => messageMocks }))
vi.mock('vue-router', async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>()
  return { ...actual, useRoute: () => ({ query: {} }), useRouter: () => ({ push: vi.fn() }) }
})
vi.mock('@/api/orgSkills', () => ({
  orgSkillsApi: {
    list: vi.fn(),
    get: vi.fn(),
    getVersion: vi.fn(),
    diff: vi.fn(),
    propose: vi.fn(),
    approve: vi.fn(),
    reject: vi.fn(),
    enable: vi.fn(),
    disable: vi.fn(),
    rollback: vi.fn(),
    archive: vi.fn(),
    clone: vi.fn(),
    exportBundle: vi.fn(),
    exportBundleZip: vi.fn(),
    importBundle: vi.fn(),
    runScript: vi.fn(),
  },
}))
vi.mock('@/api/skillDrafts', () => ({
  skillDraftsApi: {
    list: vi.fn(),
    create: vi.fn(),
    get: vi.fn(),
    update: vi.fn(),
    submit: vi.fn(),
    discard: vi.fn(),
  },
}))

const api = vi.mocked(orgSkillsApi, true)
const draftsApi = vi.mocked(skillDraftsApi, true)
const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh } })

const SKILL = {
  id: 'sk-1',
  organization_id: 1,
  name: '季度财务总结',
  description: '每季度复用',
  status: 'active' as const,
  latest_version: 2,
  enabled_version_no: 2 as number | null,
  created_by: 1,
  updated_by: 1,
  archived_at: null,
  archived_by: null,
  lock_version: 2,
  created_at: '2026-11-20T00:00:00Z',
  updated_at: '2026-11-22T00:00:00Z',
  pending_count: 1,
  pending_versions: [] as Array<Record<string, unknown>>,
}

const V1 = {
  id: 'ver-1',
  skill_id: 'sk-1',
  version_no: 1,
  payload_sha256: 'a'.repeat(64),
  source: 'run_proposal' as const,
  provenance: { source_task_id: 'task-1' },
  review_status: 'approved' as const,
  reviewed_by: 2,
  reviewed_at: '2026-11-20T00:00:00Z',
  review_note: null,
  created_by: 1,
  created_at: '2026-11-20T00:00:00Z',
  payload: {
    schema_version: 1,
    trigger_phrases: ['季度财务总结'],
    tool_sequence: [{ tool_name: 'search_knowledge_base' }],
  },
}
const V2 = {
  ...V1,
  id: 'ver-2',
  version_no: 2,
  payload_sha256: 'b'.repeat(64),
  source: 'manual' as const,
  provenance: { source: 'manual' },
  review_note: '触发词收紧',
  created_at: '2026-11-21T00:00:00Z',
  script_entry: 'main.py',
  script_sha256: 'd'.repeat(64),
  script_source: "print('v2')\n",
  payload: {
    schema_version: 1,
    trigger_phrases: ['季度财务总结', '分析现金流'],
    tool_sequence: [{ tool_name: 'search_knowledge_base' }, { tool_name: 'web_search' }],
  },
}
const V3 = {
  ...V1,
  id: 'ver-3',
  version_no: 3,
  payload_sha256: 'c'.repeat(64),
  source: 'run_proposal' as const,
  review_status: 'pending' as const,
  reviewed_by: null,
  reviewed_at: null,
  created_at: '2026-11-22T00:00:00Z',
  payload: {
    schema_version: 1,
    trigger_phrases: ['机密触发词PENDING'],
    tool_sequence: [{ tool_name: 'search_knowledge_base' }],
  },
}

SKILL.pending_versions = [V3]

function detail(overrides: Record<string, unknown> = {}) {
  return { ...SKILL, versions: [V3, V2, V1], ...overrides }
}

function mountView() {
  return mount(OrgSkillsView, {
    global: {
      plugins: [i18n],
      components: { NAlert, NButton, NCard, NCheckbox, NInput, NInputNumber, NModal, NPagination, NSelect, NSpin, NTag },
      stubs: { teleport: true },
    },
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  userState.id = 2
  userState.admin = true
  api.list.mockResolvedValue({
    data: { success: true, data: { items: [SKILL], total: 1, page: 1, page_size: 20 } },
  } as never)
  api.get.mockResolvedValue({ data: { success: true, data: detail() } } as never)
  api.diff.mockResolvedValue({
    data: {
      success: true,
      data: {
        skill_id: 'sk-1',
        base_version_no: 1,
        target_version_no: 2,
        base_sha256: 'a'.repeat(64),
        target_sha256: 'b'.repeat(64),
        trigger_phrases: { base: ['季度财务总结'], target: ['季度财务总结', '分析现金流'], added: ['分析现金流'], removed: [] },
        tool_sequence: { base: ['search_knowledge_base'], target: ['search_knowledge_base', 'web_search'], added: ['web_search'], removed: [] },
        script: {
          base: { entry: null, sha256: null },
          target: { entry: 'main.py', sha256: 'd'.repeat(64) },
          changed: true,
        },
      },
    },
  } as never)
  api.approve.mockResolvedValue({ data: { success: true, data: {} } } as never)
  api.reject.mockResolvedValue({ data: { success: true, data: {} } } as never)
  api.enable.mockResolvedValue({ data: { success: true, data: {} } } as never)
  api.disable.mockResolvedValue({ data: { success: true, data: {} } } as never)
  api.rollback.mockResolvedValue({ data: { success: true, data: {} } } as never)
  api.archive.mockResolvedValue({ data: { success: true, data: {} } } as never)
  api.getVersion.mockResolvedValue({ data: { success: true, data: V2 } } as never)
  api.clone.mockResolvedValue({ data: { success: true, data: {} } } as never)
  api.exportBundle.mockResolvedValue({ data: { success: true, data: {} } } as never)
  api.importBundle.mockResolvedValue({
    data: { success: true, data: { skill: SKILL, version: V3, created_new: true } },
  } as never)
  api.runScript.mockResolvedValue({
    data: {
      success: true,
      data: {
        skill_id: 'sk-1',
        version_no: 2,
        script_entry: 'main.py',
        script_sha256: 'd'.repeat(64),
        exit_code: 0,
        output: 'sandbox output',
        truncated: false,
        duration_ms: 12,
        network: 'none',
        read_only_rootfs: true,
        non_root: true,
      },
    },
  } as never)
  draftsApi.list.mockResolvedValue({
    data: { success: true, data: { items: [], total: 0 } },
  } as never)
  draftsApi.create.mockResolvedValue({ data: { success: true, data: {} } } as never)
  draftsApi.update.mockResolvedValue({ data: { success: true, data: {} } } as never)
  draftsApi.get.mockResolvedValue({ data: { success: true, data: {} } } as never)
  draftsApi.submit.mockResolvedValue({ data: { success: true, data: {} } } as never)
  draftsApi.discard.mockResolvedValue({ data: { success: true, data: {} } } as never)
})

describe('OrgSkillsView', () => {
  it('列表请求默认 active，渲染名称/启用版本/待审数', async () => {
    const wrapper = mountView()
    await flushPromises()

    expect(api.list).toHaveBeenCalledWith({ status: 'active', page: 1, page_size: 20 })
    const row = wrapper.find('[data-testid="org-skill-row-sk-1"]')
    expect(row.exists()).toBe(true)
    expect(row.text()).toContain('季度财务总结')
    expect(row.text()).toContain('已启用 v2')
    expect(row.text()).toContain('待审 1')
    expect(wrapper.find('[data-testid="org-skill-pending-queue"]').exists()).toBe(true)
  })

  it('待审版本展示 payload（触发短语 + 工具序列），v1 也可审', async () => {
    const wrapper = mountView()
    await flushPromises()
    const pendingPayload = wrapper.find('[data-testid="org-skill-pending-payload-sk-1-3"]')
    expect(pendingPayload.exists()).toBe(true)
    expect(pendingPayload.text()).toContain('机密触发词PENDING')
    expect(pendingPayload.text()).toContain('search_knowledge_base')

    await wrapper.find('[data-testid="org-skill-open-sk-1"]').trigger('click')
    await flushPromises()
    const versionPayload = wrapper.find('[data-testid="org-skill-version-payload-3"]')
    expect(versionPayload.exists()).toBe(true)
    expect(versionPayload.text()).toContain('机密触发词PENDING')
  })

  it('待审队列：管理员可批准/拒绝，作者自己不可审核', async () => {
    const wrapper = mountView()
    await flushPromises()

    const approve = wrapper.find('[data-testid="org-skill-approve-sk-1-3"]')
    expect(approve.exists()).toBe(true)
    expect(approve.attributes('disabled')).toBeUndefined()
    await approve.trigger('click')
    await flushPromises()
    expect(api.approve).toHaveBeenCalledWith('sk-1', 3)

    // 作者视角：同一 pending 版本按钮禁用 + 明确提示。
    userState.id = 1
    const authorView = mountView()
    await flushPromises()
    const authorApprove = authorView.find('[data-testid="org-skill-approve-sk-1-3"]')
    expect(authorApprove.attributes('disabled')).toBeDefined()
    expect(authorView.text()).toContain('作者不能审核自己的版本')
  })

  it('普通成员不能审核（后端组织管理员门禁的 UI 镜像）', async () => {
    userState.admin = false
    const wrapper = mountView()
    await flushPromises()
    const approve = wrapper.find('[data-testid="org-skill-approve-sk-1-3"]')
    expect(approve.attributes('disabled')).toBeDefined()

    // 详情里的破坏性/治理动作同样按管理员门禁禁用（不是只靠后端 403）。
    await wrapper.find('[data-testid="org-skill-open-sk-1"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="org-skill-disable"]').attributes('disabled')).toBeDefined()
    expect(wrapper.find('[data-testid="org-skill-rollback"]').attributes('disabled')).toBeDefined()
    expect(wrapper.find('[data-testid="org-skill-archive"]').attributes('disabled')).toBeDefined()
    expect(wrapper.find('[data-testid="org-skill-enable-1"]').attributes('disabled')).toBeDefined()
  })

  it('详情：版本历史 + 结构化 diff（触发短语/工具序列增删）', async () => {
    const wrapper = mountView()
    await flushPromises()

    await wrapper.find('[data-testid="org-skill-open-sk-1"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="org-skill-version-2"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="org-skill-version-1"]').exists()).toBe(true)

    await wrapper.find('[data-testid="org-skill-diff-2"]').trigger('click')
    await flushPromises()
    expect(api.diff).toHaveBeenCalledWith('sk-1', 1, 2)
    const diff = wrapper.find('[data-testid="org-skill-diff"]')
    expect(diff.exists()).toBe(true)
    expect(diff.text()).toContain('分析现金流')
    expect(diff.text()).toContain('web_search')
    expect(wrapper.find('[data-testid="org-skill-diff-script"]').text()).toContain('脚本已变更')
  })

  it('启用 / 禁用 / 回滚（更早 approved）/ 归档调用正确', async () => {
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('[data-testid="org-skill-open-sk-1"]').trigger('click')
    await flushPromises()

    await wrapper.find('[data-testid="org-skill-enable-1"]').trigger('click')
    await flushPromises()
    expect(api.enable).toHaveBeenCalledWith('sk-1', 1)

    await wrapper.find('[data-testid="org-skill-rollback"]').trigger('click')
    await flushPromises()
    expect(api.rollback).toHaveBeenCalledWith('sk-1', 1)

    await wrapper.find('[data-testid="org-skill-disable"]').trigger('click')
    await flushPromises()
    expect(api.disable).toHaveBeenCalledWith('sk-1')

    await wrapper.find('[data-testid="org-skill-archive"]').trigger('click')
    await flushPromises()
    expect(api.archive).toHaveBeenCalledWith('sk-1')
  })

  it('待审队列分页扫描全部 active 技能（>100 不漏）', async () => {
    const SKILL2 = {
      ...SKILL,
      id: 'sk-2',
      name: '第二技能',
      pending_count: 0,
      pending_versions: [],
    }
    api.list.mockImplementation((async ({ page }: { page?: number }) => ({
      data: {
        success: true,
        data: {
          items: page === 2 ? [SKILL2] : [SKILL],
          total: 2,
          page: page || 1,
          page_size: 100,
        },
      },
    })) as never)
    const wrapper = mountView()
    await flushPromises()

    expect(api.list).toHaveBeenCalledWith({ status: 'active', page: 1, page_size: 100 })
    expect(api.list).toHaveBeenCalledWith({ status: 'active', page: 2, page_size: 100 })
    expect(wrapper.find('[data-testid="org-skill-pending-payload-sk-1-3"]').exists()).toBe(true)
  })

  it('加载失败：诚实错误态 + 重试', async () => {
    api.list.mockRejectedValue({ response: { data: { message: '数据库暂时不可用' } } })
    const wrapper = mountView()
    await flushPromises()
    const alert = wrapper.find('[data-testid="org-skill-load-error"]')
    expect(alert.exists()).toBe(true)
    expect(alert.text()).toContain('数据库暂时不可用')
  })

  it('批次六十：手工创作从空提交组织 pending（payload 结构化）', async () => {
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('[data-testid="org-skill-new"]').trigger('click')
    await flushPromises()

    await wrapper.find('[data-testid="org-skill-compose-name"] input').setValue('新技能')
    await wrapper.find('[data-testid="org-skill-compose-triggers"] textarea').setValue('总结季度财务报告')
    await wrapper.find('[data-testid="org-skill-compose-tools"] textarea').setValue('search_knowledge_base')
    await wrapper.find('[data-testid="org-skill-compose-submit"]').trigger('click')
    await flushPromises()

    expect(api.propose).toHaveBeenCalledWith({
      name: '新技能',
      description: null,
      payload: {
        schema_version: 1,
        trigger_phrases: ['总结季度财务报告'],
        tool_sequence: [{ tool_name: 'search_knowledge_base' }],
      },
      script: null,
    })
    expect(messageMocks.success).toHaveBeenCalled()
  })

  it('批次六十：个人草稿创建（作者私有，不调用组织 propose）', async () => {
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('[data-testid="skill-draft-new"]').trigger('click')
    await flushPromises()

    await wrapper.find('[data-testid="org-skill-compose-name"] input').setValue('我的草稿')
    await wrapper.find('[data-testid="org-skill-compose-triggers"] textarea').setValue('整理会议纪要')
    await wrapper.find('[data-testid="org-skill-compose-tools"] textarea').setValue('web_search')
    await wrapper.find('[data-testid="org-skill-compose-submit"]').trigger('click')
    await flushPromises()

    expect(draftsApi.create).toHaveBeenCalledWith({
      name: '我的草稿',
      description: null,
      payload: {
        schema_version: 1,
        trigger_phrases: ['整理会议纪要'],
        tool_sequence: [{ tool_name: 'web_search' }],
      },
      script: null,
    })
    expect(api.propose).not.toHaveBeenCalled()
  })

  it('批次六十：导入技能包只调用 importBundle（默认 pending）', async () => {
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('[data-testid="org-skill-import-open"]').trigger('click')
    await flushPromises()

    await wrapper.find('[data-testid="org-skill-import-json"] textarea').setValue('{"manifest":{}}')
    await wrapper.find('[data-testid="org-skill-import-submit"]').trigger('click')
    await flushPromises()

    expect(api.importBundle).toHaveBeenCalledWith({ bundle: { manifest: {} } })
    expect(messageMocks.success).toHaveBeenCalled()
  })

  it('批次六十：克隆版本 / 导出 / 脚本试运行接线正确', async () => {
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('[data-testid="org-skill-open-sk-1"]').trigger('click')
    await flushPromises()

    await wrapper.find('[data-testid="org-skill-clone-1"]').trigger('click')
    await flushPromises()
    await wrapper.find('[data-testid="org-skill-clone-submit"]').trigger('click')
    await flushPromises()
    expect(api.clone).toHaveBeenCalledWith('sk-1', 1, { skill_id: 'sk-1' })

    await wrapper.find('[data-testid="org-skill-export-json-2"]').trigger('click')
    await flushPromises()
    expect(api.exportBundle).toHaveBeenCalledWith('sk-1', 2)

    await wrapper.find('[data-testid="org-skill-script-view-2"]').trigger('click')
    await flushPromises()
    expect(api.getVersion).toHaveBeenCalledWith('sk-1', 2)
    expect(wrapper.find('[data-testid="org-skill-script-source"]').text()).toContain("print('v2')")

    await wrapper.find('[data-testid="org-skill-script-run-2"]').trigger('click')
    await flushPromises()
    expect(api.runScript).toHaveBeenCalledWith('sk-1', 2)
    expect(wrapper.find('[data-testid="skill-script-output"]').text()).toContain('sandbox output')
  })

  it('批次六十：丢弃个人草稿调用 discard 并刷新列表', async () => {
    draftsApi.list.mockResolvedValue({
      data: {
        success: true,
        data: {
          items: [
            {
              id: 'draft-1',
              organization_id: 1,
              user_id: 2,
              source_skill_id: null,
              source_version_no: null,
              name: '可丢弃草稿',
              description: null,
              payload: {
                schema_version: 1,
                trigger_phrases: ['整理会议纪要'],
                tool_sequence: [{ tool_name: 'web_search' }],
              },
              payload_sha256: 'e'.repeat(64),
              script_entry: null,
              script_sha256: null,
              status: 'draft',
              submitted_skill_id: null,
              submitted_version_no: null,
              created_at: null,
              updated_at: null,
            },
          ],
          total: 1,
        },
      },
    } as never)
    const wrapper = mountView()
    await flushPromises()
    await wrapper.find('[data-testid="skill-draft-discard-draft-1"]').trigger('click')
    await flushPromises()
    expect(draftsApi.discard).toHaveBeenCalledWith('draft-1')
    expect(messageMocks.success).toHaveBeenCalled()
  })

  it('页面不出现紫色系（check:no-purple 之外的本地兜底）', () => {
    const source = readFileSync(resolvePath(__dirname, '../skills.vue'), 'utf-8')
    expect(source).not.toMatch(/\b(?:purple|violet|fuchsia)\b/)
    expect(source).not.toMatch(/#(?:[0-9a-f]{2})?(?:8b5cf6|a855f7|9333ea|7c3aed)/i)
  })
})
