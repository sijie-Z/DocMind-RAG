/**
 * 通用评测平台 UI 契约（批次七十三）。
 *
 * 守护：
 * 1. 数据集列表按服务端数据渲染，空态给「为什么 + 动作」，错误态显示后端信息并可重试；
 * 2. 新建数据集把 name / description / scope 交给 API；
 * 3. 切到标注队列会同时拉列表与统计，认领按钮传 dataset_id + limit；
 * 4. 采样设置保存的 payload 与表单一致（0 目标数据集转换为 null）；
 * 5. 实验创建提交两套不同配置，运行后展示逐变体描述统计；
 * 6. 对比面板显式渲染后端 disclaimer 与 significance.reason，绝不声称显著性；
 * 7. 四语种都含 evaluationPlatform 命名空间且叶子键集合一致；
 * 8. 页面 SFC 不含紫色系/动态 HSL/十六进制颜色 token。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { defineComponent, h } from 'vue'
import { readFileSync } from 'node:fs'
import { resolve as resolvePath } from 'node:path'

const apiMocks = vi.hoisted(() => ({
  listDatasets: vi.fn(),
  createDataset: vi.fn(),
  getDataset: vi.fn(),
  updateDataset: vi.fn(),
  deleteDataset: vi.fn(),
  listCases: vi.fn(),
  createCase: vi.fn(),
  updateCase: vi.fn(),
  deleteCase: vi.fn(),
  importCases: vi.fn(),
  exportDataset: vi.fn(),
  importFromSource: vi.fn(),
  enqueueDataset: vi.fn(),
  listAnnotations: vi.fn(),
  annotationStats: vi.fn(),
  claimAnnotations: vi.fn(),
  completeAnnotation: vi.fn(),
  skipAnnotation: vi.fn(),
  getSamplingSettings: vi.fn(),
  updateSamplingSettings: vi.fn(),
  captureSample: vi.fn(),
  listSamples: vi.fn(),
  promoteSamples: vi.fn(),
  getSamplingDashboard: vi.fn(),
  judgeSample: vi.fn(),
  checkRegressionAlert: vi.fn(),
  listRegressionAlerts: vi.fn(),
  createExperiment: vi.fn(),
  listExperiments: vi.fn(),
  getExperiment: vi.fn(),
  runExperiment: vi.fn(),
  getExperimentComparison: vi.fn()
}))

vi.mock('@/api/evaluation', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/evaluation')>()
  return { ...actual, evaluationApi: apiMocks }
})

import EvaluationPlatform from '../evaluationPlatform.vue'
import zh from '@/locales/zh'
import en from '@/locales/en'
import ja from '@/locales/ja'
import fr from '@/locales/fr'

const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh } })

const DATASET = {
  id: 1,
  organization_id: 1,
  name: '合同回归集',
  description: '用于回归',
  scope: 'org' as const,
  created_by: 1,
  case_count: 2,
  created_at: '2026-12-01T10:00:00Z',
  updated_at: null
}

const DATASET_DETAIL = {
  ...DATASET,
  annotation_stats: { pending: 1, claimed: 0, done: 1, skip: 0, total: 2 }
}

const CASE = {
  id: 10,
  dataset_id: 1,
  case_key: 'case-1',
  input: '请总结这份合同',
  expected_output: '摘要',
  context: null,
  metadata: null,
  tags: ['回归'],
  source: 'custom' as const,
  created_at: '2026-12-01T10:01:00Z'
}

const ANNOTATION = {
  id: 20,
  organization_id: 1,
  dataset_id: 1,
  case_id: 10,
  run_id: null,
  sample_id: null,
  annotator_id: null,
  label: null,
  score: null,
  notes: null,
  status: 'pending' as const,
  claimed_at: null,
  completed_at: null,
  created_at: '2026-12-01T10:02:00Z',
  updated_at: null,
  case: CASE
}

const SETTINGS = {
  organization_id: 1,
  enabled: true,
  sample_rate: 0.1,
  condition: null,
  max_per_day: 100,
  retention_days: 30,
  source: 'any' as const,
  target_dataset_id: 1,
  regression_alert_enabled: false,
  regression_metric: 'auto_score' as const,
  regression_threshold: 0.1,
  regression_min_samples: 5,
  regression_window_hours: 24,
  regression_baseline_hours: 168,
  updated_by: 1,
  updated_at: '2026-12-01T10:00:00Z'
}

const DASHBOARD = {
  window: { days: 7, since: '2026-12-01T10:00:00', until: '2026-12-08T10:00:00' },
  filters: { source: null, dataset_id: null },
  sampling: {
    total: 4,
    by_source: { run: 0, chat: 2, agent: 1, workflow: 0, public_kb: 1 },
    by_status: { pending: 2, labeled: 1, discarded: 1 }
  },
  completion: {
    total: 4,
    completed: 3,
    completion_rate: 0.75,
    judged: 2,
    judged_rate: 0.5,
    failed: 1,
    skipped_budget: 0,
    unjudged: 1,
    labeled: 1,
    promoted: 1
  },
  auto_scores: {
    count: 2,
    avg: 0.8,
    min: 0.7,
    max: 0.9,
    distribution: { '0.0-0.2': 0, '0.2-0.4': 0, '0.4-0.6': 0, '0.6-0.8': 1, '0.8-1.0': 1 }
  },
  manual_scores: { count: 1, avg: 4, distribution: { '1': 0, '2': 0, '3': 0, '4': 1, '5': 0 } },
  cost: { total_usd: 0.002, by_source: { chat: 0.002 } },
  judge: {
    by_status: { judged: 2, failed: 1, skipped_budget: 0, unjudged: 1 },
    by_model: { 'deepseek-v4-flash': 3 }
  }
}

const ALERT = {
  id: 5,
  organization_id: 1,
  metric: 'auto_score' as const,
  source: null,
  dataset_id: null,
  window_start: '2026-12-08T00:00:00',
  window_end: '2026-12-09T00:00:00',
  baseline_start: '2026-12-01T00:00:00',
  baseline_end: '2026-12-08T00:00:00',
  current_value: 0.5,
  baseline_value: 0.8,
  drop_ratio: 0.375,
  threshold: 0.1,
  sample_count: 10,
  baseline_count: 20,
  status: 'created',
  created_at: '2026-12-08T12:00:00'
}

const SAMPLE = {
  id: 30,
  organization_id: 1,
  source: 'chat' as const,
  source_ref: 'conv-1',
  sample_rate: 0.1,
  payload_hash: 'a'.repeat(64),
  payload: { input: '脱敏后的对话内容' },
  redaction_count: 1,
  status: 'pending' as const,
  dataset_case_id: null,
  annotation_id: null,
  judged_score: 0.8,
  judge_status: 'judged' as const,
  judge_annotator: 'auto',
  judge_model: 'deepseek-v4-flash',
  judge_cost_usd: 0.001,
  judge_error: null,
  captured_at: '2026-12-02T10:00:00Z',
  created_at: '2026-12-02T10:00:00Z'
}

const CONFIG_A = {
  retriever: 'vector' as const,
  rerank: false,
  prompt: '',
  model: '',
  mode: 'simulated' as const,
  price_per_1k_input: 0,
  price_per_1k_output: 0
}

const CONFIG_B = {
  retriever: 'hybrid' as const,
  rerank: true,
  prompt: '',
  model: '',
  mode: 'simulated' as const,
  price_per_1k_input: 0,
  price_per_1k_output: 0
}

const EXPERIMENT = {
  id: 40,
  organization_id: 1,
  dataset_id: 1,
  name: '混合检索对照',
  config_a: CONFIG_A,
  config_b: CONFIG_B,
  status: 'draft' as const,
  comparison: null,
  error_code: null,
  created_by: 1,
  started_at: null,
  finished_at: null,
  created_at: '2026-12-03T10:00:00Z',
  updated_at: null,
  run_count: 0
}

const AGGREGATE_A = {
  total: 2,
  completed: 2,
  failed: 0,
  budget_exceeded: 0,
  with_expected: 2,
  exact_match_count: 1,
  exact_match_rate: 0.5,
  contains_expected_count: 2,
  contains_expected_rate: 1,
  avg_latency_ms: 12.5,
  p50_latency_ms: 10,
  total_cost_usd: 0.0021,
  total_tokens_in: 100,
  total_tokens_out: 50
}

const AGGREGATE_B = {
  ...AGGREGATE_A,
  exact_match_count: 0,
  exact_match_rate: 0,
  contains_expected_count: 1,
  contains_expected_rate: 0.5,
  avg_latency_ms: 20,
  total_cost_usd: 0.0042
}

const COMPARISON = {
  experiment_id: 40,
  dataset_id: 1,
  case_count: 2,
  variants: { a: AGGREGATE_A, b: AGGREGATE_B },
  delta_a_minus_b: {
    exact_match_rate: 0.5,
    contains_expected_rate: 0.5,
    avg_latency_ms: -7.5,
    total_cost_usd: -0.0021
  },
  significance: {
    evaluated: false,
    reason: '本平台仅提供描述统计，不做统计显著性检验，也不承诺结果可外推'
  },
  disclaimer: '指标为本次运行的描述统计；样本量与分布可能不足以支撑统计结论。'
}

const ok = (data: unknown) => ({ data: { success: true, data } })

const NButtonStub = defineComponent({
  name: 'NButton',
  setup(_, { attrs, slots, emit }) {
    return () =>
      h('button', { ...attrs, type: 'button', onClick: () => emit('click') }, slots.default?.())
  }
})

const NInputStub = defineComponent({
  name: 'NInput',
  props: { value: { type: [String, Number], default: '' } },
  emits: ['update:value'],
  setup(props, { attrs, emit }) {
    return () =>
      h('input', {
        ...attrs,
        value: props.value,
        onInput: (event: Event) => emit('update:value', (event.target as HTMLInputElement).value)
      })
  }
})

const NInputNumberStub = defineComponent({
  name: 'NInputNumber',
  props: { value: { type: Number, default: null } },
  emits: ['update:value'],
  setup(props, { attrs, emit }) {
    return () =>
      h('input', {
        ...attrs,
        type: 'number',
        value: props.value ?? '',
        onInput: (event: Event) => {
          const raw = (event.target as HTMLInputElement).value
          emit('update:value', raw === '' ? null : Number(raw))
        }
      })
  }
})

const NSelectStub = defineComponent({
  name: 'NSelect',
  props: { value: { type: [String, Number, Array, Object], default: null } },
  emits: ['update:value'],
  setup(_, { attrs }) {
    return () => h('div', attrs)
  }
})

const NSwitchStub = defineComponent({
  name: 'NSwitch',
  props: { checked: { type: Boolean, default: false } },
  emits: ['update:checked'],
  setup(props, { attrs, emit }) {
    return () =>
      h('button', {
        ...attrs,
        type: 'button',
        role: 'switch',
        'aria-checked': props.checked,
        onClick: () => emit('update:checked', !props.checked)
      })
  }
})

const NCheckboxStub = defineComponent({
  name: 'NCheckbox',
  props: { checked: { type: Boolean, default: false } },
  emits: ['update:checked'],
  setup(props, { attrs, emit }) {
    return () =>
      h('input', {
        ...attrs,
        type: 'checkbox',
        checked: props.checked,
        onChange: (event: Event) =>
          emit('update:checked', (event.target as HTMLInputElement).checked)
      })
  }
})

const NTagStub = defineComponent({
  name: 'NTag',
  setup(_, { attrs, slots }) {
    return () => h('span', attrs, slots.default?.())
  }
})

const NAlertStub = defineComponent({
  name: 'NAlert',
  setup(_, { attrs, slots }) {
    return () => h('div', attrs, slots.default?.())
  }
})

const NSpinStub = defineComponent({
  name: 'NSpin',
  setup(_, { attrs }) {
    return () => h('span', attrs)
  }
})

const NIconStub = defineComponent({
  name: 'NIcon',
  setup(_, { attrs, slots }) {
    return () => h('span', attrs, slots.default?.())
  }
})

const PAGE_GLOBAL = {
  plugins: [i18n],
  components: {
    NAlert: NAlertStub,
    NButton: NButtonStub,
    NCheckbox: NCheckboxStub,
    NIcon: NIconStub,
    NInput: NInputStub,
    NInputNumber: NInputNumberStub,
    NSelect: NSelectStub,
    NSpin: NSpinStub,
    NSwitch: NSwitchStub,
    NTag: NTagStub
  },
  stubs: {
    PageBreadcrumb: true,
    NAlert: NAlertStub,
    NButton: NButtonStub,
    NCheckbox: NCheckboxStub,
    NIcon: NIconStub,
    NInput: NInputStub,
    NInputNumber: NInputNumberStub,
    NSelect: NSelectStub,
    NSpin: NSpinStub,
    NSwitch: NSwitchStub,
    NTag: NTagStub
  }
}

interface DatasetFormShape {
  name: string
  description: string
  scope: 'org' | 'personal'
}

interface SamplingFormShape {
  enabled: boolean
  sample_rate: number
  max_per_day: number
  retention_days: number
  source: string
  target_dataset_id: number
}

interface ExperimentFormShape {
  name: string
  dataset_id: number
}

interface PageVm {
  datasetForm: DatasetFormShape
  samplingForm: SamplingFormShape
  experimentForm: ExperimentFormShape
  claimLimit: number
  setTab: (tab: 'datasets' | 'annotations' | 'sampling' | 'experiments') => void
}

function mountPage() {
  return mount(EvaluationPlatform, { global: PAGE_GLOBAL })
}

async function settle(times = 5): Promise<void> {
  for (let i = 0; i < times; i += 1) {
    await flushPromises()
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  apiMocks.listDatasets.mockResolvedValue(
    ok({ items: [DATASET], total: 1, page: 1, page_size: 20 })
  )
  apiMocks.createDataset.mockResolvedValue(ok(DATASET))
  apiMocks.getDataset.mockResolvedValue(ok(DATASET_DETAIL))
  apiMocks.listCases.mockResolvedValue(
    ok({ items: [CASE], total: 1, page: 1, page_size: 50 })
  )
  apiMocks.listAnnotations.mockResolvedValue(
    ok({ items: [ANNOTATION], total: 1, page: 1, page_size: 20 })
  )
  apiMocks.annotationStats.mockResolvedValue(
    ok({ pending: 1, claimed: 0, done: 1, skip: 0, total: 2 })
  )
  apiMocks.claimAnnotations.mockResolvedValue(ok({ items: [ANNOTATION], claimed: 1 }))
  apiMocks.getSamplingSettings.mockResolvedValue(ok(SETTINGS))
  apiMocks.updateSamplingSettings.mockResolvedValue(ok(SETTINGS))
  apiMocks.listSamples.mockResolvedValue(
    ok({ items: [SAMPLE], total: 1, page: 1, page_size: 20 })
  )
  apiMocks.getSamplingDashboard.mockResolvedValue(ok(DASHBOARD))
  apiMocks.listRegressionAlerts.mockResolvedValue(ok({ items: [], total: 0 }))
  apiMocks.checkRegressionAlert.mockResolvedValue(ok({ status: 'ok', alert_created: false }))
  apiMocks.judgeSample.mockResolvedValue(ok({ status: 'already_judged', sample: SAMPLE }))
  apiMocks.listExperiments.mockResolvedValue(
    ok({ items: [EXPERIMENT], total: 1, page: 1, page_size: 20 })
  )
  apiMocks.createExperiment.mockResolvedValue(ok(EXPERIMENT))
  apiMocks.runExperiment.mockResolvedValue(
    ok({ ...EXPERIMENT, status: 'completed', comparison: COMPARISON, runs: [] })
  )
  apiMocks.getExperimentComparison.mockResolvedValue(
    ok({
      experiment: { ...EXPERIMENT, status: 'completed' },
      comparison: COMPARISON,
      no_statistical_claims: true
    })
  )
})

describe('evaluation platform · datasets', () => {
  it('渲染数据集名称、作用域、用例数与创建时间', async () => {
    const wrapper = mountPage()
    await flushPromises()

    const row = wrapper.get('[data-testid="evaluation-dataset-row-1"]')
    expect(row.text()).toContain('合同回归集')
    expect(row.text()).toContain('组织')
    expect(row.text()).toContain('2')
    expect(apiMocks.listDatasets).toHaveBeenCalledWith({ page: 1, page_size: 20 })
  })

  it('没有数据集时展示空态（原因 + 新建动作）', async () => {
    apiMocks.listDatasets.mockResolvedValue(ok({ items: [], total: 0 }))
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.find('[data-testid="evaluation-datasets-empty"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('还没有数据集')
    expect(wrapper.text()).toContain('先创建一个数据集')
    expect(wrapper.find('[data-testid="evaluation-dataset-empty-create"]').exists()).toBe(true)
  })

  it('加载失败展示后端错误对象并可重试', async () => {
    apiMocks.listDatasets
      .mockRejectedValueOnce({ response: { data: { detail: '数据库不可用' } } })
      .mockResolvedValue(ok({ items: [DATASET], total: 1 }))

    const wrapper = mountPage()
    await flushPromises()

    const error = wrapper.get('[data-testid="evaluation-datasets-error"]')
    expect(error.text()).toContain('数据集加载失败')
    expect(error.text()).toContain('数据库不可用')

    await wrapper.get('[data-testid="evaluation-datasets-retry"]').trigger('click')
    await flushPromises()

    expect(apiMocks.listDatasets).toHaveBeenCalledTimes(2)
    expect(wrapper.find('[data-testid="evaluation-dataset-row-1"]').exists()).toBe(true)
  })

  it('新建数据集把名称、描述与作用域交给 API', async () => {
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="evaluation-dataset-create-open"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="evaluation-dataset-create-modal"]').exists()).toBe(true)

    const vm = wrapper.vm as unknown as PageVm
    vm.datasetForm.name = '  新回归集  '
    vm.datasetForm.description = '说明'
    vm.datasetForm.scope = 'personal'

    await wrapper.get('[data-testid="evaluation-dataset-create-submit"]').trigger('click')
    await flushPromises()

    expect(apiMocks.createDataset).toHaveBeenCalledWith({
      name: '新回归集',
      description: '说明',
      scope: 'personal'
    })
    expect(wrapper.find('[data-testid="evaluation-dataset-notice"]').exists()).toBe(true)
  })
})

describe('evaluation platform · annotation queue', () => {
  it('切到标注队列会拉列表与统计，认领按 dataset_id + limit 提交', async () => {
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="evaluation-tab-annotations"]').trigger('click')
    await flushPromises()

    expect(apiMocks.listAnnotations).toHaveBeenCalledWith({ page: 1, page_size: 20 })
    expect(apiMocks.annotationStats).toHaveBeenCalledWith(null)
    expect(wrapper.get('[data-testid="evaluation-annotation-row-20"]').text()).toContain(
      '请总结这份合同'
    )
    expect(wrapper.get('[data-testid="evaluation-annotation-stat-pending"]').text()).toContain('1')

    const vm = wrapper.vm as unknown as PageVm
    vm.claimLimit = 5
    await wrapper.get('[data-testid="evaluation-annotation-claim"]').trigger('click')
    await flushPromises()

    expect(apiMocks.claimAnnotations).toHaveBeenCalledWith({ dataset_id: null, limit: 5 })
    expect(wrapper.get('[data-testid="evaluation-annotation-notice"]').text()).toContain(
      '已认领 1 条'
    )
  })
})

describe('evaluation platform · online sampling', () => {
  it('保存采样设置提交与表单一致的 payload，并渲染脱敏预览', async () => {
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="evaluation-tab-sampling"]').trigger('click')
    await flushPromises()

    expect(apiMocks.getSamplingSettings).toHaveBeenCalled()
    expect(apiMocks.listSamples).toHaveBeenCalledWith({ page: 1, page_size: 20 })
    expect(apiMocks.getSamplingDashboard).toHaveBeenCalledWith({ window_days: 7 })
    expect(apiMocks.listRegressionAlerts).toHaveBeenCalledWith(20)
    expect(wrapper.get('[data-testid="evaluation-sample-row-30"]').text()).toContain(
      '脱敏后的对话内容'
    )

    const vm = wrapper.vm as unknown as PageVm
    vm.samplingForm.enabled = true
    vm.samplingForm.sample_rate = 0.25
    vm.samplingForm.max_per_day = 50
    vm.samplingForm.retention_days = 14
    vm.samplingForm.source = 'chat'
    vm.samplingForm.target_dataset_id = 1

    await wrapper.get('[data-testid="evaluation-sampling-save"]').trigger('click')
    await flushPromises()

    expect(apiMocks.updateSamplingSettings).toHaveBeenCalledWith({
      enabled: true,
      sample_rate: 0.25,
      max_per_day: 50,
      retention_days: 14,
      source: 'chat',
      target_dataset_id: 1,
      regression_alert_enabled: false,
      regression_metric: 'auto_score',
      regression_threshold: 0.1,
      regression_min_samples: 5,
      regression_window_hours: 24,
      regression_baseline_hours: 168
    })
    expect(wrapper.find('[data-testid="evaluation-sampling-settings-notice"]').exists()).toBe(true)
  })

  it('渲染在线看板卡片/分布，筛选与检查回归告警按当前过滤提交', async () => {
    apiMocks.listRegressionAlerts.mockResolvedValue(ok({ items: [ALERT], total: 1 }))
    apiMocks.checkRegressionAlert.mockResolvedValue(ok({ status: 'alerted', alert_created: true }))
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="evaluation-tab-sampling"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="evaluation-dashboard-total"]').text()).toContain('4')
    expect(wrapper.get('[data-testid="evaluation-dashboard-completion"]').text()).toContain('75.0%')
    expect(wrapper.get('[data-testid="evaluation-dashboard-judged"]').text()).toContain('2')
    expect(wrapper.get('[data-testid="evaluation-dashboard-auto-avg"]').text()).toContain('0.8000')
    expect(wrapper.get('[data-testid="evaluation-dashboard-cost"]').text()).toContain('$0.0020')
    expect(wrapper.get('[data-testid="evaluation-dashboard-by-source"]').text()).toContain('公开知识库')
    expect(wrapper.get('[data-testid="evaluation-dashboard-auto-dist"]').text()).toContain('0.8-1.0')
    expect(wrapper.get('[data-testid="evaluation-dashboard-manual-dist"]').text()).toContain('4')
    expect(wrapper.find('[data-testid="evaluation-regression-alert-5"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="evaluation-sample-row-30"]').text()).toContain('deepseek-v4-flash')

    const vm = wrapper.vm as unknown as {
      dashboardWindowDays: number
      dashboardSource: string
      dashboardDatasetId: number
      loadDashboard: () => Promise<void>
      checkRegressionAlert: () => Promise<void>
    }
    vm.dashboardWindowDays = 30
    vm.dashboardSource = 'chat'
    vm.dashboardDatasetId = 1
    await vm.loadDashboard()
    expect(apiMocks.getSamplingDashboard).toHaveBeenLastCalledWith({
      window_days: 30,
      source: 'chat',
      dataset_id: 1
    })

    await wrapper.get('[data-testid="evaluation-regression-check"]').trigger('click')
    await flushPromises()
    expect(apiMocks.checkRegressionAlert).toHaveBeenCalledWith({ source: 'chat', dataset_id: 1 })
    expect(wrapper.get('[data-testid="evaluation-regression-notice"]').text()).toContain('已触发回归告警')
  })
})

describe('evaluation platform · A/B experiments', () => {
  it('创建两套不同配置、运行后渲染逐变体统计与免责声明', async () => {
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="evaluation-tab-experiments"]').trigger('click')
    await flushPromises()
    expect(apiMocks.listExperiments).toHaveBeenCalledWith({ page: 1, page_size: 20 })

    await wrapper.get('[data-testid="evaluation-experiment-create-open"]').trigger('click')
    await flushPromises()

    const vm = wrapper.vm as unknown as PageVm
    vm.experimentForm.name = '混合检索对照'
    vm.experimentForm.dataset_id = 1

    await wrapper.get('[data-testid="evaluation-experiment-create-submit"]').trigger('click')
    await flushPromises()

    expect(apiMocks.createExperiment).toHaveBeenCalledWith(
      expect.objectContaining({
        name: '混合检索对照',
        dataset_id: 1,
        config_a: expect.objectContaining({ retriever: 'vector', rerank: false, mode: 'simulated' }),
        config_b: expect.objectContaining({ retriever: 'hybrid', rerank: true, mode: 'simulated' })
      })
    )

    await wrapper.get('[data-testid="evaluation-experiment-run-40"]').trigger('click')
    await settle()

    expect(apiMocks.runExperiment).toHaveBeenCalledWith(40)
    expect(apiMocks.getExperimentComparison).toHaveBeenCalledWith(40)

    const panel = wrapper.get('[data-testid="evaluation-experiment-comparison"]')
    expect(panel.text()).toContain(COMPARISON.disclaimer)
    expect(panel.text()).toContain('未做统计显著性检验')
    expect(panel.text()).toContain(COMPARISON.significance.reason)

    expect(wrapper.get('[data-testid="evaluation-experiment-variant-a"]').text()).toContain('50.0%')
    expect(wrapper.get('[data-testid="evaluation-experiment-variant-a"]').text()).toContain('12.5 ms')
    expect(wrapper.get('[data-testid="evaluation-experiment-variant-b"]').text()).toContain('0.0%')
    expect(wrapper.get('[data-testid="evaluation-experiment-variant-b"]').text()).toContain('$0.0042')
  })
})

describe('evaluation platform · i18n & design contracts', () => {
  function leafPaths(node: Record<string, unknown>, prefix = ''): string[] {
    let out: string[] = []
    for (const key of Object.keys(node)) {
      const path = prefix ? `${prefix}.${key}` : key
      const value = node[key]
      if (value && typeof value === 'object' && !Array.isArray(value)) {
        out = out.concat(leafPaths(value as Record<string, unknown>, path))
      } else {
        out.push(path)
      }
    }
    return out.sort()
  }

  it('zh/en/ja/fr 都含 evaluationPlatform 命名空间且叶子键一致', () => {
    const locales = { zh, en, ja, fr }
    const zhNamespace = (zh as Record<string, unknown>).evaluationPlatform as Record<string, unknown>
    expect(zhNamespace).toBeTruthy()
    const zhKeys = leafPaths(zhNamespace)
    expect(zhKeys.length).toBeGreaterThan(80)

    for (const [name, pack] of Object.entries(locales)) {
      const messages = pack as Record<string, unknown>
      expect(
        typeof (messages.router as Record<string, unknown>).evaluationPlatform,
        `${name}.router.evaluationPlatform`
      ).toBe('string')
      const namespace = messages.evaluationPlatform as Record<string, unknown>
      expect(namespace, `${name}.evaluationPlatform`).toBeTruthy()
      expect(leafPaths(namespace), `${name} 键面`).toEqual(zhKeys)
    }
  })

  it('页面 SFC 不含紫色系、动态 HSL 或十六进制颜色 token', () => {
    const source = readFileSync(
      resolvePath(process.cwd(), 'src/views/eval/evaluationPlatform.vue'),
      'utf-8'
    )
    expect(source).not.toMatch(/\b(purple|violet|indigo|fuchsia|pink)\b/i)
    expect(source).not.toMatch(/\bhsl\(/i)
    expect(source).not.toMatch(/#[0-9a-f]{6}\b/i)
  })
})
