/**
 * B3 · 工作流「全局 LLM 配置」入口与「使用全局配置」开关清理。
 *
 * 现状（修前）：
 *  - 工具栏「LLM配置」按钮打开全局配置弹窗（CRUD，落 Redis）；
 *  - 属性面板「使用全局配置」开关 + configProvider 下拉；
 *  - 编辑器挂载即 llmConfigStore.fetchAll() → GET /llm-config 与
 *    /llm-config/providers 两个请求。
 *  但工作流执行引擎（backend/app/services/workflow_engine.py）完全未读取
 *  useGlobalConfig/configProvider/llm-config 存储：节点级回退始终是
 *  node.data.{model,temperature,...} → llm_settings → .env Settings 真字段
 *  （issue #273 已由既有回归用例锁住）。整套入口是死设定。
 *
 * 修复：移除入口/开关/前端请求通道；后端端点保留（标 deprecated）。
 *
 * 变异点：
 *  - 恢复「LLM配置」按钮或「使用全局配置」开关 → UI 断言红；
 *  - 恢复挂载时 llmConfigStore.fetchAll() → 请求断言红；
 *  - 移除 transformTypes 中 template/expression、破坏 v-model 双向绑定、删去
 *    buildNode transform 默认值或去掉 :key="selectedNode.id" → Phase 1C 用例红。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import naive, { NMessageProvider, NDialogProvider, NSelect, NInputNumber } from 'naive-ui'
import { createI18n } from 'vue-i18n'

if (!('ResizeObserver' in globalThis)) {
  class RO {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  ;(globalThis as unknown as { ResizeObserver: typeof RO }).ResizeObserver = RO
}

const { requestCalls } = vi.hoisted(() => ({ requestCalls: [] as string[] }))

// 编辑器直接 import 的 workflow/agent API 走桩；其余真实 API 模块（修前含
// @/api/llmConfig）统一落到本 request 桩 —— 记录一切发往后端的 URL。
vi.mock('@/api/workflow', () => ({
  getWorkflows: vi.fn().mockResolvedValue({ data: { data: { items: [], total: 0 } } }),
  getWorkflow: vi.fn().mockResolvedValue({ data: { data: null } }),
  createWorkflow: vi.fn().mockResolvedValue({ data: { data: { id: 1 } } }),
  updateWorkflow: vi.fn().mockResolvedValue({ data: { data: {} } }),
  executeWorkflow: vi.fn().mockResolvedValue({ data: { data: null } }),
  executeWorkflowStream: vi.fn(),
  deleteWorkflow: vi.fn().mockResolvedValue({}),
  getNodeDefinitions: vi.fn().mockResolvedValue({
    data: {
      data: [
        { id: 1, node_type: 'input', name: '输入节点', category: 'io', description: '工作流入口' },
        { id: 2, node_type: 'llm_deepseek', name: 'DeepSeek', category: 'llm', description: '' },
        { id: 3, node_type: 'output', name: '输出节点', category: 'io', description: '工作流出口' },
        { id: 4, node_type: 'llm', name: '通用LLM', category: 'llm', description: '' },
        { id: 5, node_type: 'router', name: '智能路由', category: 'logic', description: '' },
        { id: 6, node_type: 'tool_tts', name: '语音合成', category: 'tool', description: '' },
        { id: 7, node_type: 'condition', name: '条件分支', category: 'logic', description: '' },
        { id: 8, node_type: 'transform', name: '数据转换', category: 'data', description: '' },
      ],
    },
  }),
}))

vi.mock('@/api/agent', () => ({
  agentApi: { listSkills: vi.fn().mockResolvedValue({ data: { data: [] } }) },
}))

vi.mock('@/utils/request', () => {
  const make = (method: string) =>
    vi.fn((url: string, ..._args: unknown[]) => {
      requestCalls.push(`${method} ${url}`)
      return Promise.resolve({ data: { data: [] } })
    })
  return {
    default: {
      get: make('GET'),
      post: make('POST'),
      put: make('PUT'),
      patch: make('PATCH'),
      delete: make('DELETE'),
    },
  }
})

import WorkflowEditor from '../editor.vue'
import { useWorkflowStore } from '@/stores/workflow'

const i18n = createI18n({
  legacy: false,
  locale: 'zh',
  messages: { zh: {} },
})

const sharedPinia = createPinia()

function makeRouter(): Router {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/workflow/editor', name: 'WorkflowEditor', component: { template: '<div />' } },
      { path: '/dashboard', name: 'Dashboard', component: { template: '<div />' } },
    ],
  })
}

async function mountEditor() {
  const router = makeRouter()
  await router.push('/workflow/editor')
  await router.isReady()
  const Host = defineComponent({
    render: () =>
      h(NDialogProvider, null, {
        default: () => h(NMessageProvider, null, { default: () => h(WorkflowEditor) }),
      }),
  })
  const wrapper = mount(Host, {
    global: {
      plugins: [naive, sharedPinia, router, i18n],
      stubs: {
        VueFlow: true,
        Background: true,
        Controls: true,
        MiniMap: true,
      },
    },
  })
  await flushPromises()
  await nextTick()
  return wrapper
}

beforeEach(() => {
  requestCalls.length = 0
  setActivePinia(sharedPinia)
  const store = useWorkflowStore()
  store.clearWorkflow()
  store.resetExecution()
})

describe('B3 · 工作流编辑器不再请求已弃用的 /llm-config', () => {
  it('挂载编辑器不发出任何 /llm-config 请求（修前 fetchAll 会打 list + providers）', async () => {
    await mountEditor()
    const dead = requestCalls.filter(call => call.toLowerCase().includes('/llm-config'))
    expect(dead, `编辑器仍在请求已弃用的全局配置端点：${dead.join(', ')}`).toEqual([])
  })
})

describe('批次六十九 · 工作流编辑器不再展示死控件', () => {
  it('节点面板隐藏无 executor / 不可配置的节点（通用 LLM、router、TTS）', async () => {
    const wrapper = await mountEditor()
    const text = wrapper.text()
    expect(text).toContain('DeepSeek')
    expect(text).not.toContain('通用LLM')
    expect(text).not.toContain('智能路由')
    expect(text).not.toContain('语音合成')
  })

  it('LLM 节点面板不再展示 Skill 注入 / 供应商 / 输入输出参数', async () => {
    const wrapper = await mountEditor()
    const store = useWorkflowStore()
    const node = {
      id: 'llm_x',
      type: 'llm_deepseek',
      position: { x: 0, y: 0 },
      data: { label: 'DeepSeek', systemPrompt: '', temperature: 0.7, maxTokens: 2048 },
    }
    store.setNodes([node] as never)
    store.selectNode(node as never)
    await nextTick()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('系统提示词')
    expect(text).not.toContain('关联 Skill')
    expect(text).not.toContain('选择供应商')
    expect(text).not.toContain('输入参数')
    expect(text).not.toContain('输出参数')
    expect(text).not.toContain('Prompt 中可使用')
  })

  it('Phase 1C：条件/转换面板支持双向绑定、全模式选项、互斥显隐、默认参数及旧节点不串值', async () => {
    const wrapper = await mountEditor()
    const store = useWorkflowStore()

    // 1. 条件节点：初始值渲染 + 双向绑定写回 store
    const condNode = {
      id: 'cond_x',
      type: 'condition',
      position: { x: 0, y: 0 },
      data: { label: '条件分支', condition: 'len(text) > 5' },
    }
    store.setNodes([condNode] as never)
    store.selectNode(condNode as never)
    await nextTick()
    await flushPromises()

    const condInput = wrapper.find('[data-testid="condition-expression-input"] textarea')
    expect(condInput.exists()).toBe(true)
    expect((condInput.element as HTMLTextAreaElement).value).toBe('len(text) > 5')
    await condInput.setValue('context.score > 0.5')
    expect(store.selectedNode?.data?.condition).toBe('context.score > 0.5')

    // 2. transformTypes 选项包含全部 5 种模式
    const tfNodeA = {
      id: 'tf_a',
      type: 'transform',
      position: { x: 100, y: 0 },
      data: {
        label: '数据转换',
        inputSource: 'node_1',
        transformType: 'text_slice',
        startIndex: 2,
        endIndex: 10,
      },
    }
    store.setNodes([tfNodeA] as never)
    store.selectNode(tfNodeA as never)
    await nextTick()
    await flushPromises()

    const typeSelect = wrapper.findAllComponents(NSelect).find(c => {
      const opts = c.props('options') as Array<{ value?: string | number }> | undefined
      return Array.isArray(opts) && opts.some(o => o.value === 'json_extract')
    })
    expect(typeSelect).toBeTruthy()
    expect(
      (typeSelect!.props('options') as Array<{ value: string }>).map(o => o.value)
    ).toEqual(['json_extract', 'text_slice', 'regex_extract', 'template', 'expression'])

    // inputSource 双向绑定 + text_slice 互斥显隐 + 数值绑定
    const sourceInput = wrapper.find('[data-testid="transform-input-source"] input')
    expect((sourceInput.element as HTMLInputElement).value).toBe('node_1')
    await sourceInput.setValue('node_2')
    expect(store.selectedNode?.data?.inputSource).toBe('node_2')

    const startNum = wrapper.find('[data-testid="transform-start-index"]').findComponent(NInputNumber)
    const endNum = wrapper.find('[data-testid="transform-end-index"]').findComponent(NInputNumber)
    expect(startNum.exists()).toBe(true)
    expect(endNum.exists()).toBe(true)
    expect(startNum.props('precision')).toBe(0)
    expect(endNum.props('precision')).toBe(0)
    startNum.vm.$emit('update:value', 4)
    endNum.vm.$emit('update:value', 12)
    await nextTick()
    expect(store.selectedNode?.data?.startIndex).toBe(4)
    expect(store.selectedNode?.data?.endIndex).toBe(12)
    expect(wrapper.find('[data-testid="transform-template-input"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="transform-expression-input"]').exists()).toBe(false)

    // 3. I8 回归：切到缺字段的旧 text_slice 节点时必须重建面板且不得残留上一节点的值
    const startElBefore = wrapper.find('[data-testid="transform-start-index"]').element
    const legacySliceNode = {
      id: 'tf_legacy_slice',
      type: 'transform',
      position: { x: 200, y: 0 },
      data: { label: '旧转换', transformType: 'text_slice' },
    }
    store.setNodes([tfNodeA, legacySliceNode] as never)
    store.selectNode(legacySliceNode as never)
    await nextTick()
    await flushPromises()
    expect(wrapper.find('[data-testid="transform-start-index"]').element).not.toBe(startElBefore)
    expect(
      (wrapper.find('[data-testid="transform-input-source"] input').element as HTMLInputElement).value
    ).toBe('last')
    expect(
      wrapper.find('[data-testid="transform-start-index"]').findComponent(NInputNumber).props('value')
    ).toBe(0)
    expect(
      wrapper.find('[data-testid="transform-end-index"]').findComponent(NInputNumber).props('value')
    ).toBeNull()

    // 3b. 切换 transformType 到 regex_extract 并验证 pattern 双向绑定
    const sliceTypeSelect = wrapper.findAllComponents(NSelect).find(c => {
      const opts = c.props('options') as Array<{ value?: string | number }> | undefined
      return Array.isArray(opts) && opts.some(o => o.value === 'json_extract')
    })
    expect(sliceTypeSelect).toBeTruthy()
    sliceTypeSelect!.vm.$emit('update:value', 'regex_extract')
    await nextTick()
    await flushPromises()
    expect(store.selectedNode?.data?.transformType).toBe('regex_extract')
    const patternInput = wrapper.find('input[placeholder="[0-9]+"]')
    expect(patternInput.exists()).toBe(true)
    await patternInput.setValue('\\d+')
    expect(store.selectedNode?.data?.pattern).toBe('\\d+')

    // 4. template / expression 双向绑定与互斥显隐
    const tplNode = {
      id: 'tf_tpl',
      type: 'transform',
      position: { x: 240, y: 0 },
      data: { label: '模板', inputSource: 'last', transformType: 'template', template: 'hi={{input.text}}' },
    }
    store.setNodes([tplNode] as never)
    store.selectNode(tplNode as never)
    await nextTick()
    await flushPromises()
    const tplInput = wrapper.find('[data-testid="transform-template-input"] textarea')
    expect((tplInput.element as HTMLTextAreaElement).value).toBe('hi={{input.text}}')
    await tplInput.setValue('v={{source}}')
    expect(store.selectedNode?.data?.template).toBe('v={{source}}')
    expect(wrapper.find('[data-testid="transform-start-index"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="transform-end-index"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="transform-expression-input"]').exists()).toBe(false)

    const exprNode = {
      id: 'tf_expr',
      type: 'transform',
      position: { x: 280, y: 0 },
      data: { label: '表达式', inputSource: 'last', transformType: 'expression', expression: 'upper(source)' },
    }
    store.setNodes([exprNode] as never)
    store.selectNode(exprNode as never)
    await nextTick()
    await flushPromises()
    const exprInput = wrapper.find('[data-testid="transform-expression-input"] textarea')
    expect((exprInput.element as HTMLTextAreaElement).value).toBe('upper(source)')
    await exprInput.setValue('strip(source)')
    expect(store.selectedNode?.data?.expression).toBe('strip(source)')
    expect(wrapper.find('[data-testid="transform-template-input"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="transform-start-index"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="transform-end-index"]').exists()).toBe(false)

    // 5. 缺 transformType 与 transformType="" 的旧转换节点均默认 json_extract 且 jsonPath 双向绑定
    const legacyDefaultNode = {
      id: 'tf_legacy_default',
      type: 'transform',
      position: { x: 320, y: 0 },
      data: { label: '旧默认转换' },
    }
    store.setNodes([legacyDefaultNode] as never)
    store.selectNode(legacyDefaultNode as never)
    await nextTick()
    await flushPromises()
    const legacySelect = wrapper.findAllComponents(NSelect).find(c => {
      const opts = c.props('options') as Array<{ value?: string | number }> | undefined
      return Array.isArray(opts) && opts.some(o => o.value === 'json_extract')
    })
    expect(legacySelect?.props('value')).toBe('json_extract')
    const jsonPathInput = wrapper.find('input[placeholder="$.data.result"]')
    expect(jsonPathInput.exists()).toBe(true)
    expect((jsonPathInput.element as HTMLInputElement).value).toBe('$')
    await jsonPathInput.setValue('$.x')
    expect(store.selectedNode?.data?.jsonPath).toBe('$.x')

    const legacyEmptyTypeNode = {
      id: 'tf_legacy_empty_type',
      type: 'transform',
      position: { x: 340, y: 0 },
      data: { label: '空类型', transformType: '' },
    }
    store.setNodes([legacyEmptyTypeNode] as never)
    store.selectNode(legacyEmptyTypeNode as never)
    await nextTick()
    await flushPromises()
    const emptyTypeSelect = wrapper.findAllComponents(NSelect).find(c => {
      const opts = c.props('options') as Array<{ value?: string | number }> | undefined
      return Array.isArray(opts) && opts.some(o => o.value === 'json_extract')
    })
    expect(emptyTypeSelect?.props('value')).toBe('json_extract')
    expect(wrapper.find('input[placeholder="$.data.result"]').exists()).toBe(true)

    // 6. 新建转换节点默认值完整
    await wrapper.get('[data-testid="node-card-transform"]').trigger('click')
    await nextTick()
    const created = store.nodes.find(n => n.id !== 'tf_legacy_empty_type' && n.type === 'transform')
    expect(created).toBeTruthy()
    expect(created?.data).toMatchObject({
      transformType: 'json_extract',
      inputSource: 'last',
      jsonPath: '$',
      startIndex: 0,
      endIndex: null,
      pattern: '',
      template: '',
      expression: '',
    })
  })

  it('新建条件节点默认 condition=auto，避免引擎短路到 default', async () => {
    const wrapper = await mountEditor()
    await wrapper.get('[data-testid="node-card-condition"]').trigger('click')
    await nextTick()

    const store = useWorkflowStore()
    const node = store.nodes.find(n => n.type === 'condition')
    expect(node, '点击条件节点卡片后未创建节点').toBeTruthy()
    expect(node?.data?.condition).toBe('auto')
  })

  it('代码节点不再提供 JavaScript（引擎仅支持 Python）', async () => {
    const wrapper = await mountEditor()
    const store = useWorkflowStore()
    const node = {
      id: 'code_x',
      type: 'code',
      position: { x: 0, y: 0 },
      data: { label: '代码执行', language: 'python', code: '' },
    }
    store.setNodes([node] as never)
    store.selectNode(node as never)
    await nextTick()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('引擎仅支持 Python')
    expect(text).not.toContain('JavaScript')
  })
})
