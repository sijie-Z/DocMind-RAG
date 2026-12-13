/**
 * Prompt Playground UI 契约（批次六十三）。
 *
 * 守护（每条对应一个可变异点）：
 * 1. 列表按服务端数据渲染状态/数据集/变体/运行进度，空态与加载失败可重试；
 * 2. 创建表单强制 2–5 个变体，并按后端契约提交数据集与变体参数；
 * 3. 对比表渲染全部变体指标，最优值有「best」文字标记（不只靠颜色）；
 * 4. 失败运行只显示 error_code，不渲染人工评分控件、不用 0 分伪造；
 * 5. 人工评分调用 PATCH 并更新行；提升必须显式勾选确认后才发送 {confirm:true}；
 * 6. 管理员可运行实验；普通成员看不到运行/评分/提升等写操作；
 * 7. 导出按钮调用 CSV API。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { defineComponent, h } from 'vue'
import {
  NAlert,
  NButton,
  NCheckbox,
  NIcon,
  NInput,
  NInputNumber,
  NModal,
  NPagination,
  NPopconfirm,
  NProgress,
  NRate,
  NSelect,
  NSpin,
  NTag
} from 'naive-ui'

const routerMocks = vi.hoisted(() => ({
  push: vi.fn(),
  paramsId: null as string | null
}))

const userState = vi.hoisted(() => ({ isAdmin: true }))

const apiMocks = vi.hoisted(() => ({
  datasets: vi.fn(),
  listExperiments: vi.fn(),
  createExperiment: vi.fn(),
  getExperiment: vi.fn(),
  getExperimentProgress: vi.fn(),
  listRuns: vi.fn(),
  compare: vi.fn(),
  exportCsv: vi.fn(),
  run: vi.fn(),
  reset: vi.fn(),
  archive: vi.fn(),
  scoreRun: vi.fn(),
  autoScore: vi.fn(),
  promote: vi.fn()
}))

vi.mock('vue-router', async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>()
  return {
    ...actual,
    useRouter: () => ({ push: routerMocks.push }),
    useRoute: () => ({ params: { id: routerMocks.paramsId ?? undefined }, query: {} })
  }
})

vi.mock('@/stores/user', () => ({
  useUserStore: () => ({ isAdmin: userState.isAdmin })
}))

vi.mock('@/api/promptPlayground', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/promptPlayground')>()
  return { ...actual, promptPlaygroundApi: apiMocks }
})

import PromptPlayground from '../index.vue'
import zh from '@/locales/zh'

const HASH = 'a'.repeat(64)

const EXPERIMENT_SUMMARY = {
  id: 'exp-1',
  organization_id: 1,
  name: '合同问答提示词对比',
  description: '对比 v1 / v2',
  status: 'completed' as const,
  dataset_kind: 'golden' as const,
  dataset_case_count: 80,
  dataset_hash: HASH,
  variant_count: 2,
  run_counts: { total: 6, running: 0, completed: 5, failed: 1 },
  created_by: 11,
  created_at: '2026-12-01T10:00:00Z',
  updated_at: '2026-12-01T10:05:00Z',
  started_at: '2026-12-01T10:01:00Z',
  completed_at: '2026-12-01T10:05:00Z',
  archived_at: null
}

const VARIANT_A = {
  id: 'var-a',
  name: 'v1',
  model: 'deepseek-chat',
  params: { temperature: 0.7, top_p: 1, max_tokens: 1024 },
  prompt_text: '你是合同助手。',
  prompt_template_id: null,
  prompt_template_version: null,
  run_counts: { total: 3, running: 0, completed: 3, failed: 0 },
  latency_ms_avg: 1200,
  tokens_in_total: 300,
  tokens_out_total: 600,
  cost_usd_total: 0.012345,
  cost_usd_avg: 0.004115,
  manual_score_avg: 4.5,
  manual_scored: 2,
  clause_hit_rate: 0.8,
  clause_evaluated: 3,
  metrics: { faithfulness: 0.9, relevancy: 0.85, context_precision: 0.7 },
  error_codes: {}
}

const VARIANT_B = {
  id: 'var-b',
  name: 'v2',
  model: 'deepseek-reasoner',
  params: { temperature: 0.2, top_p: 0.9, max_tokens: 2048 },
  prompt_text: '请基于资料回答。',
  prompt_template_id: null,
  prompt_template_version: null,
  run_counts: { total: 3, running: 0, completed: 2, failed: 1 },
  latency_ms_avg: 900,
  tokens_in_total: 200,
  tokens_out_total: 400,
  cost_usd_total: 0.02,
  cost_usd_avg: 0.01,
  manual_score_avg: 3.5,
  manual_scored: 1,
  clause_hit_rate: 0.6,
  clause_evaluated: 3,
  metrics: { faithfulness: 0.7, relevancy: 0.6, context_precision: 0.5 },
  error_codes: { LLM_TIMEOUT: 1 }
}

const EXPERIMENT_DETAIL = {
  ...EXPERIMENT_SUMMARY,
  dataset: {
    kind: 'golden' as const,
    case_count: 80,
    dataset_hash: HASH,
    case_ids: ['case-1', 'case-2']
  },
  variants: [VARIANT_A, VARIANT_B]
}

const COMPARE = {
  experiment: {
    id: 'exp-1',
    name: '合同问答提示词对比',
    status: 'completed' as const,
    dataset_kind: 'golden' as const,
    dataset_case_count: 80,
    run_counts: { total: 6, running: 0, completed: 5, failed: 1 }
  },
  variants: [VARIANT_A, VARIANT_B]
}

const RUN_COMPLETED = {
  id: 'run-1',
  variant_id: 'var-a',
  variant_name: 'v1',
  case_id: 'case-1',
  case_index: 0,
  case_question: '合同违约金上限是多少？',
  status: 'completed' as const,
  answer: '根据合同第 9 条，违约金不超过合同总额的 20%。',
  citations: [{ index: 1, doc_id: 'doc-1', title: '采购合同' }],
  latency_ms: 1200,
  tokens_in: 100,
  tokens_out: 200,
  cost_usd: 0.004,
  score_json: { auto: { faithfulness: 0.9, relevancy: 0.8, context_precision: 0.7 } },
  manual_score: 4,
  clause_hit: true,
  auto_metrics: { faithfulness: 0.9, relevancy: 0.8, context_precision: 0.7 },
  error_code: null,
  created_at: '2026-12-01T10:02:00Z',
  completed_at: '2026-12-01T10:02:02Z'
}

const RUN_FAILED = {
  ...RUN_COMPLETED,
  id: 'run-2',
  variant_id: 'var-b',
  variant_name: 'v2',
  case_id: 'case-2',
  case_index: 0,
  case_question: '付款期限是多久？',
  status: 'failed' as const,
  answer: null,
  citations: [],
  latency_ms: null,
  tokens_in: null,
  tokens_out: null,
  cost_usd: null,
  score_json: null,
  manual_score: null,
  clause_hit: null,
  auto_metrics: { faithfulness: null, relevancy: null, context_precision: null },
  error_code: 'LLM_TIMEOUT',
  completed_at: null
}

const DATASETS = {
  golden: {
    dataset_id: 'golden-contracts',
    version: 1,
    description: '内置合同问答黄金集',
    case_count: 80
  },
  retrieval_eval_cases: [
    { id: 'case-a', name: '采购合同问题', query: '预付款比例是多少？', tags: ['contract'] }
  ]
}

const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh } })

const NButtonStub = defineComponent({
  name: 'NButton',
  inheritAttrs: false,
  setup(_, { attrs, slots, emit }) {
    return () =>
      h(
        'button',
        { ...attrs, type: 'button', onClick: () => emit('click') },
        slots.default?.()
      )
  }
})

const PAGE_GLOBAL = {
  plugins: [i18n],
  components: {
    NAlert,
    NButton,
    NCheckbox,
    NIcon,
    NInput,
    NInputNumber,
    NModal,
    NPagination,
    NPopconfirm,
    NProgress,
    NRate,
    NSelect,
    NSpin,
    NTag
  },
  stubs: { PageBreadcrumb: true, NButton: NButtonStub }
}

function mountView() {
  return mount(PromptPlayground, { global: PAGE_GLOBAL })
}

type ViewVm = {
  experiments: typeof EXPERIMENT_SUMMARY[]
  listError: boolean
  detail: typeof EXPERIMENT_DETAIL | null
  compare: typeof COMPARE | null
  runs: Array<typeof RUN_COMPLETED | typeof RUN_FAILED>
  scoreDrafts: Record<string, number>
  createForm: {
    name: string
    description: string
    datasetKind: 'golden' | 'retrieval_eval' | 'custom'
    caseIds: string[]
    customQuestions: string
    variants: Array<{
      name: string
      prompt: string
      model: string
      temperature: number
      top_p: number
      max_tokens: number
    }>
  }
  createVisible: boolean
  promoteTarget: { id: string; name: string } | null
  promoteAck: boolean
  promoteResult: { template_name: string | null; version: number } | null
  isAdmin: boolean
  canAddVariant: boolean
  canRemoveVariant: boolean
  openCreate: () => void
  addVariant: () => void
  removeVariant: (index: number) => void
  submitCreate: () => Promise<void>
  saveManualScore: (run: unknown) => Promise<void>
  openPromote: (variant: unknown) => void
  confirmPromote: () => Promise<void>
  runExperiment: () => Promise<void>
  exportExperiment: () => Promise<void>
  loadList: () => Promise<void>
}

beforeEach(() => {
  vi.clearAllMocks()
  routerMocks.paramsId = null
  userState.isAdmin = true
  apiMocks.datasets.mockResolvedValue({ data: { success: true, data: DATASETS } })
  apiMocks.listExperiments.mockResolvedValue({
    data: {
      success: true,
      data: { items: [EXPERIMENT_SUMMARY], total: 1, page: 1, page_size: 20 }
    }
  })
  apiMocks.getExperiment.mockResolvedValue({
    data: { success: true, data: EXPERIMENT_DETAIL }
  })
  apiMocks.getExperimentProgress.mockResolvedValue({
    data: {
      success: true,
      data: {
        id: 'exp-1',
        status: 'completed',
        variant_count: 2,
        run_counts: { total: 6, running: 0, completed: 5, failed: 1 },
        updated_at: '2026-12-01T10:05:00Z'
      }
    }
  })
  apiMocks.compare.mockResolvedValue({ data: { success: true, data: COMPARE } })
  apiMocks.listRuns.mockResolvedValue({
    data: {
      success: true,
      data: { items: [RUN_COMPLETED, RUN_FAILED], total: 2, page: 1, page_size: 20 }
    }
  })
  apiMocks.createExperiment.mockResolvedValue({
    data: { success: true, data: { ...EXPERIMENT_DETAIL, id: 'exp-new' } }
  })
  apiMocks.exportCsv.mockResolvedValue({
    data: new Blob(['metric,value\nclause_hit_rate,0.8'], { type: 'text/csv' })
  })
  apiMocks.run.mockResolvedValue({
    data: {
      success: true,
      data: { experiment_id: 'exp-1', status: 'running', scheduled_runs: 6 }
    }
  })
  apiMocks.reset.mockResolvedValue({
    data: { success: true, data: { id: 'exp-1', status: 'draft' } }
  })
  apiMocks.archive.mockResolvedValue({
    data: { success: true, data: { id: 'exp-1', status: 'archived' } }
  })
  apiMocks.scoreRun.mockResolvedValue({
    // PATCH 真实响应是 run_to_dict（不含 variant_name/case_question 等列表字段）。
    data: { success: true, data: { id: 'run-1', status: 'completed', manual_score: 5 } }
  })
  apiMocks.autoScore.mockResolvedValue({
    data: {
      success: true,
      data: { scored: 2, skipped_no_context: 3, failed: 1, error_codes: { JUDGE_UNAVAILABLE: 1 } }
    }
  })
  apiMocks.promote.mockResolvedValue({
    data: {
      success: true,
      data: {
        template_id: 9,
        template_name: '合同问答模板',
        version: 3,
        created_new_template: false,
        idempotent: false
      }
    }
  })
  if (typeof URL.createObjectURL !== 'function') {
    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      value: vi.fn(() => 'blob:test')
    })
  }
  if (typeof URL.revokeObjectURL !== 'function') {
    Object.defineProperty(URL, 'revokeObjectURL', {
      configurable: true,
      value: vi.fn()
    })
  }
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
})

describe('prompt playground list', () => {
  it('渲染实验名称、状态、数据集、变体数与运行进度', async () => {
    const wrapper = mountView()
    await flushPromises()

    const row = wrapper.get('[data-testid="pg-experiment-row-exp-1"]')
    expect(row.text()).toContain('合同问答提示词对比')
    expect(row.text()).toContain('已完成')
    expect(row.text()).toContain('内置黄金集')
    expect(row.text()).toContain('80 条')
    expect(row.text()).toContain('2 个')
    expect(row.text()).toContain('5/6 已完成')
    expect(row.text()).toContain('1 失败')
    expect(wrapper.get('[data-testid="pg-list-count"]').text()).toContain('共 1 个实验')

    expect(apiMocks.listExperiments).toHaveBeenCalledWith({
      status: 'all',
      page: 1,
      page_size: 20
    })
  })

  it('没有实验时展示空态', async () => {
    apiMocks.listExperiments.mockResolvedValue({
      data: { success: true, data: { items: [], total: 0, page: 1, page_size: 20 } }
    })
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('[data-testid="pg-list-empty"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('还没有提示词实验')
  })

  it('加载失败时展示错误与重试；点击重试后重新请求', async () => {
    apiMocks.listExperiments.mockRejectedValueOnce(new Error('boom'))
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('[data-testid="pg-list-error"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pg-list-retry"]').exists()).toBe(true)

    await wrapper.get('[data-testid="pg-list-retry"]').trigger('click')
    await flushPromises()

    expect(apiMocks.listExperiments).toHaveBeenCalledTimes(2)
    expect(wrapper.find('[data-testid="pg-experiment-row-exp-1"]').exists()).toBe(true)
  })
})

describe('prompt playground create form', () => {
  it('变体数量强制 2–5，并按 golden 数据集与参数提交', async () => {
    const wrapper = mountView()
    await flushPromises()
    const vm = wrapper.vm as unknown as ViewVm

    vm.openCreate()
    await flushPromises()
    expect(vm.createVisible).toBe(true)
    expect(apiMocks.datasets).toHaveBeenCalled()
    expect(vm.createForm.variants).toHaveLength(2)

    // 下限：2 个时不能再移除。
    expect(vm.canRemoveVariant).toBe(false)
    vm.removeVariant(0)
    expect(vm.createForm.variants).toHaveLength(2)

    // 上限：最多 5 个。
    vm.addVariant()
    vm.addVariant()
    vm.addVariant()
    vm.addVariant()
    expect(vm.createForm.variants).toHaveLength(5)
    expect(vm.canAddVariant).toBe(false)

    // 回到 2 个变体并填写必填项。
    vm.removeVariant(4)
    vm.removeVariant(3)
    vm.removeVariant(2)
    expect(vm.createForm.variants).toHaveLength(2)

    vm.createForm.name = '黄金集 A/B 对比'
    vm.createForm.datasetKind = 'golden'
    vm.createForm.variants[0].name = 'baseline'
    vm.createForm.variants[0].prompt = '你是合同助手。'
    vm.createForm.variants[0].model = 'deepseek-chat'
    vm.createForm.variants[0].temperature = 0.2
    vm.createForm.variants[0].top_p = 0.9
    vm.createForm.variants[0].max_tokens = 512
    vm.createForm.variants[1].name = 'candidate'
    vm.createForm.variants[1].prompt = '请严格依据资料回答。'
    vm.createForm.variants[1].model = 'deepseek-chat'

    await vm.submitCreate()
    await flushPromises()

    expect(apiMocks.createExperiment).toHaveBeenCalledWith({
      name: '黄金集 A/B 对比',
      description: null,
      dataset: { kind: 'golden', limit: 80 },
      variants: [
        {
          name: 'baseline',
          prompt: '你是合同助手。',
          model: 'deepseek-chat',
          params: { temperature: 0.2, top_p: 0.9, max_tokens: 512 }
        },
        {
          name: 'candidate',
          prompt: '请严格依据资料回答。',
          model: 'deepseek-chat',
          params: { temperature: 0.7, top_p: 1, max_tokens: 1024 }
        }
      ]
    })
    expect(routerMocks.push).toHaveBeenCalledWith('/prompt-playground/exp-new')
  })
})

describe('prompt playground detail', () => {
  beforeEach(() => {
    routerMocks.paramsId = 'exp-1'
  })

  it('对比表渲染全部变体指标，并用文字标记最优值', async () => {
    const wrapper = mountView()
    await flushPromises()

    const table = wrapper.get('[data-testid="pg-compare-table"]')
    expect(table.text()).toContain('v1')
    expect(table.text()).toContain('v2')
    expect(table.text()).toContain('deepseek-chat')
    expect(table.text()).toContain('80.0%')
    expect(table.text()).toContain('85.0%')
    expect(table.text()).toContain('70.0%')
    expect(table.text()).toContain('1200 ms')
    expect(table.text()).toContain('$0.0123')
    expect(table.text()).toContain('LLM_TIMEOUT ×1')

    // 越高越好：v1 的条款命中率/人工均分/三维指标最优。
    expect(wrapper.find('[data-testid="pg-best-clause_hit_rate-var-a"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pg-best-clause_hit_rate-var-b"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pg-best-manual_score_avg-var-a"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pg-best-faithfulness-var-a"]').exists()).toBe(true)
    // 越低越好：v2 的延迟最优，但成本不是。
    expect(wrapper.find('[data-testid="pg-best-latency_ms_avg-var-b"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pg-best-latency_ms_avg-var-a"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pg-best-cost_usd_total-var-a"]').exists()).toBe(true)

    // 最优值旁边有文字标记，不只靠颜色。
    expect(wrapper.get('[data-testid="pg-best-clause_hit_rate-var-a"]').text()).not.toBe('')
    expect(wrapper.find('[data-testid="pg-chart"]').exists()).toBe(true)
  })

  it('未运行变体的 $0 成本不会被标成最佳', async () => {
    const zeroVariant = {
      ...VARIANT_A,
      id: 'var-zero',
      name: 'v0',
      run_counts: { total: 0, running: 0, completed: 0, failed: 0 },
      latency_ms_avg: null,
      tokens_in_total: 0,
      tokens_out_total: 0,
      cost_usd_total: 0,
      cost_usd_avg: null,
      manual_score_avg: null,
      manual_scored: 0,
      clause_hit_rate: null,
      clause_evaluated: 0,
      metrics: { faithfulness: null, relevancy: null, context_precision: null },
      error_codes: {}
    }
    apiMocks.compare.mockResolvedValueOnce({
      data: {
        success: true,
        data: { ...COMPARE, variants: [VARIANT_A, VARIANT_B, zeroVariant] }
      }
    })
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('[data-testid="pg-best-cost_usd_total-var-zero"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pg-best-cost_usd_total-var-a"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pg-best-latency_ms_avg-var-zero"]').exists()).toBe(false)
  })

  it('失败运行显示固定 error_code，不渲染人工评分控件或伪造 0 分', async () => {
    const wrapper = mountView()
    await flushPromises()

    const failedRow = wrapper.get('[data-testid="pg-run-row-run-2"]')
    expect(failedRow.text()).toContain('失败')
    expect(failedRow.text()).toContain('LLM_TIMEOUT')
    expect(failedRow.find('[data-testid="pg-rate-run-2"]').exists()).toBe(false)
    expect(failedRow.find('[data-testid="pg-score-save-run-2"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="pg-run-manual-run-2"]').text()).toContain('—')
    expect(wrapper.get('[data-testid="pg-run-manual-run-2"]').text()).not.toContain('0 分')

    // 成功行保留可评分控件与答案/引用。
    expect(wrapper.find('[data-testid="pg-rate-run-1"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="pg-run-row-run-1"]').text()).toContain('采购合同')
    expect(wrapper.get('[data-testid="pg-run-row-run-1"]').text()).toContain('展开答案')
  })

  it('人工评分调用 PATCH 并更新行内显示', async () => {
    const wrapper = mountView()
    await flushPromises()
    const vm = wrapper.vm as unknown as ViewVm

    vm.scoreDrafts['run-1'] = 5
    const run = vm.runs.find((item) => item.id === 'run-1')
    await vm.saveManualScore(run)
    await flushPromises()

    expect(apiMocks.scoreRun).toHaveBeenCalledWith('exp-1', 'run-1', { score: 5 })
    expect(vm.runs.find((item) => item.id === 'run-1')?.manual_score).toBe(5)
    // 部分响应不得抹掉列表专用字段。
    expect(vm.runs.find((item) => item.id === 'run-1')?.variant_name).toBeTruthy()
    expect(vm.runs.find((item) => item.id === 'run-1')?.case_question).toBeTruthy()
  })

  it('提升必须勾选确认后才调用 API，且发送 {confirm:true}', async () => {
    const wrapper = mountView()
    await flushPromises()
    const vm = wrapper.vm as unknown as ViewVm

    vm.openPromote(vm.compare?.variants[0])
    expect(vm.promoteTarget?.id).toBe('var-a')

    // 未勾选：不调用。
    await vm.confirmPromote()
    expect(apiMocks.promote).not.toHaveBeenCalled()

    vm.promoteAck = true
    await vm.confirmPromote()
    await flushPromises()

    expect(apiMocks.promote).toHaveBeenCalledWith('exp-1', 'var-a', { confirm: true })
    expect(vm.promoteResult?.template_name).toBe('合同问答模板')
    expect(vm.promoteResult?.version).toBe(3)
  })

  it('管理员可运行实验并调用 run API', async () => {
    const wrapper = mountView()
    await flushPromises()
    const vm = wrapper.vm as unknown as ViewVm

    expect(wrapper.find('[data-testid="pg-run-action"]').exists()).toBe(true)
    await vm.runExperiment()
    await flushPromises()

    expect(apiMocks.run).toHaveBeenCalledWith('exp-1')
  })

  it('导出按钮调用 CSV API', async () => {
    const wrapper = mountView()
    await flushPromises()
    const vm = wrapper.vm as unknown as ViewVm

    await vm.exportExperiment()
    await flushPromises()

    expect(apiMocks.exportCsv).toHaveBeenCalledWith('exp-1')
  })

  it('普通成员只读：没有运行/自动评分/提升按钮，且处理函数不发请求', async () => {
    userState.isAdmin = false
    const wrapper = mountView()
    await flushPromises()
    const vm = wrapper.vm as unknown as ViewVm

    expect(wrapper.find('[data-testid="pg-run-action"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pg-auto-score-action"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pg-promote-var-a"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pg-rate-run-1"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pg-archive-action"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pg-readonly-hint"]').exists()).toBe(true)

    await vm.runExperiment()
    await vm.submitCreate()
    await vm.confirmPromote()
    await vm.saveManualScore(vm.runs[0])
    expect(apiMocks.run).not.toHaveBeenCalled()
    expect(apiMocks.createExperiment).not.toHaveBeenCalled()
    expect(apiMocks.promote).not.toHaveBeenCalled()
    expect(apiMocks.scoreRun).not.toHaveBeenCalled()
  })

  it('普通成员在列表页看不到新建按钮', async () => {
    routerMocks.paramsId = null
    userState.isAdmin = false
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('[data-testid="pg-create-open"]').exists()).toBe(false)
  })
})
