<template>
  <div class="graph-page flex h-full min-h-0 flex-col bg-transparent dark:bg-gray-950">
    <!-- T9 定位三件套：面包屑（DocMind / 知识库 / 知识图谱）+ 返回出口（→ 知识库） -->
    <div class="border-b border-black/[0.05] px-5 py-2 dark:border-gray-800">
      <PageBreadcrumb :show-back="true" />
    </div>

    <!-- Header -->
    <div class="px-5 pt-5 lg:px-8 lg:pt-7">
      <div class="mx-auto flex w-full max-w-[1600px] flex-col gap-4 md:flex-row md:items-end md:justify-between">
        <div class="flex items-center gap-3.5">
          <div class="flex h-11 w-11 items-center justify-center rounded-[14px] bg-[#eef6ff] dark:bg-blue-900/30">
            <n-icon size="22" class="text-[#0071e3] dark:text-blue-400"><GitNetworkOutline /></n-icon>
          </div>
          <div>
            <h1 class="text-[24px] leading-tight font-semibold tracking-[-0.02em] text-[#1d1d1f] dark:text-white">{{ t('router.knowledgeGraph') }}</h1>
            <p class="mt-1 text-sm text-[#6e6e73] dark:text-gray-400">{{ t('knowledge.graph.subtitle') }}</p>
          </div>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <div class="w-52 sm:w-64">
            <n-input
              v-model:value="searchQuery"
              placeholder="搜索实体..."
              clearable
              round
              size="medium"
              class="w-full"
              @keyup.enter="fetchGraph"
            >
              <template #prefix><n-icon class="text-[#86868b]"><SearchOutline /></n-icon></template>
            </n-input>
          </div>
          <n-button secondary size="medium" @click="fetchGraph" :loading="loading">
            <template #icon><n-icon><RefreshOutline /></n-icon></template>
            刷新
          </n-button>
        </div>
      </div>
    </div>

    <!-- Content -->
    <div class="mx-auto flex min-h-0 w-full max-w-[1600px] flex-1 flex-col gap-4 p-5 lg:flex-row lg:px-8 lg:pb-8">
      <!-- Graph Canvas -->
      <div
        class="relative min-h-[420px] flex-1 overflow-hidden rounded-2xl border border-black/[0.06] bg-white shadow-[0_1px_2px_rgba(0,0,0,0.03)] dark:border-gray-700 dark:bg-gray-900"
        ref="canvasContainer"
      >
        <canvas
          ref="canvas"
          class="h-full w-full cursor-grab active:cursor-grabbing"
          @mousedown="onMouseDown"
          @mousemove="onMouseMove"
          @mouseup="onMouseUp"
          @wheel.prevent="onWheel"
        />
        <!-- 缩放控件：放大 / 缩小 / 复位（fitView 自动适配） -->
        <div class="absolute top-4 left-4 z-10 flex flex-col gap-0.5 rounded-xl border border-black/[0.06] bg-white/95 p-1 shadow-[0_4px_16px_-8px_rgba(0,0,0,0.22)] backdrop-blur dark:border-gray-700 dark:bg-gray-800/95">
          <n-button
            size="tiny"
            quaternary
            circle
            :title="t('knowledge.graph.zoomIn')"
            :aria-label="t('knowledge.graph.zoomIn')"
            data-testid="graph-zoom-in"
            @click="zoomIn"
          >
            <template #icon><n-icon><AddOutline /></n-icon></template>
          </n-button>
          <n-button
            size="tiny"
            quaternary
            circle
            :title="t('knowledge.graph.zoomOut')"
            :aria-label="t('knowledge.graph.zoomOut')"
            data-testid="graph-zoom-out"
            @click="zoomOut"
          >
            <template #icon><n-icon><RemoveOutline /></n-icon></template>
          </n-button>
          <n-button
            size="tiny"
            quaternary
            circle
            :title="t('knowledge.graph.fitView')"
            :aria-label="t('knowledge.graph.fitView')"
            data-testid="graph-fit-view"
            @click="fitView"
          >
            <template #icon><n-icon><ExpandOutline /></n-icon></template>
          </n-button>
        </div>
        <!-- Legend -->
        <div class="absolute bottom-4 left-4 z-10 max-w-[calc(100%-2rem)] rounded-xl border border-black/[0.06] bg-white/95 p-3 text-xs shadow-[0_4px_16px_-8px_rgba(0,0,0,0.22)] backdrop-blur dark:border-gray-700 dark:bg-gray-800/95">
          <div class="mb-2 font-medium text-[#6e6e73] dark:text-gray-300">实体类型</div>
          <div class="flex max-w-[420px] flex-wrap gap-x-3 gap-y-1.5">
            <div v-for="(color, type) in typeColors" :key="type" class="flex items-center gap-1.5">
              <span class="h-2 w-2 rounded-full" :style="{ backgroundColor: color }"></span>
              <span class="text-[#424245] dark:text-gray-400">{{ typeLabels[type] || type }}</span>
            </div>
          </div>
        </div>
        <!-- Stats -->
        <div class="absolute top-4 right-4 z-10 flex items-center gap-3 rounded-xl border border-black/[0.06] bg-white/95 px-3.5 py-2 text-xs shadow-[0_4px_16px_-8px_rgba(0,0,0,0.22)] backdrop-blur dark:border-gray-700 dark:bg-gray-800/95">
          <div class="flex items-center gap-1.5">
            <span class="text-[#6e6e73] dark:text-gray-400">节点</span>
            <span class="font-semibold tabular-nums text-[#1d1d1f] dark:text-white">{{ graphNodes.length }}</span>
          </div>
          <span class="h-3 w-px bg-black/10 dark:bg-gray-700"></span>
          <div class="flex items-center gap-1.5">
            <span class="text-[#6e6e73] dark:text-gray-400">关系</span>
            <span class="font-semibold tabular-nums text-[#1d1d1f] dark:text-white">{{ graphEdges.length }}</span>
          </div>
        </div>
        <!-- 诚实空态 / 错误态：不再以"白画布"代替数据状态 -->
        <div
          v-if="!loading && !loadFailed && graphNodes.length === 0"
          class="pointer-events-none absolute inset-0 flex flex-col items-center justify-center bg-white/80 px-6 text-center backdrop-blur-[2px] dark:bg-gray-900/80"
        >
          <div class="mb-4 flex h-16 w-16 items-center justify-center rounded-2xl bg-[#f5f5f7] dark:bg-gray-800">
            <n-icon size="30" class="text-[#86868b] dark:text-gray-500"><GitNetworkOutline /></n-icon>
          </div>
          <p class="text-[17px] font-semibold text-[#1d1d1f] dark:text-gray-100">{{ t('knowledge.graph.emptyTitle') }}</p>
          <p class="mt-1.5 max-w-sm text-sm leading-relaxed text-[#6e6e73] dark:text-gray-400">{{ t('knowledge.graph.emptyDesc') }}</p>
        </div>
        <div
          v-else-if="loadFailed"
          class="absolute inset-0 flex flex-col items-center justify-center bg-white/85 px-6 text-center backdrop-blur-[2px] dark:bg-gray-900/85"
        >
          <div class="mb-4 flex h-16 w-16 items-center justify-center rounded-2xl bg-[#fff1f0] dark:bg-red-900/20">
            <n-icon size="28" class="text-red-500"><WarningOutline /></n-icon>
          </div>
          <p class="text-[15px] font-medium text-[#1d1d1f] dark:text-gray-100">{{ t('knowledge.graph.loadFailed') }}</p>
          <n-button size="small" secondary class="mt-4" @click="fetchGraph">
            <template #icon><n-icon><RefreshOutline /></n-icon></template>
            {{ t('common.refresh') }}
          </n-button>
        </div>
      </div>

      <!-- Side Panel -->
      <div
        v-if="selectedNode"
        class="w-full shrink-0 overflow-y-auto rounded-2xl border border-black/[0.06] bg-white p-4 shadow-[0_1px_2px_rgba(0,0,0,0.03)] dark:border-gray-700 dark:bg-gray-900 lg:w-72"
      >
        <div class="mb-4 flex items-center justify-between">
          <h3 class="text-[15px] font-semibold text-[#1d1d1f] dark:text-white">实体详情</h3>
          <n-button size="tiny" quaternary circle :aria-label="t('common.close')" @click="selectedNode = null">
            <template #icon><n-icon><CloseOutline /></n-icon></template>
          </n-button>
        </div>
        <div class="space-y-4">
          <div>
            <div class="mb-1 text-xs text-[#86868b] dark:text-gray-400">名称</div>
            <div class="break-words text-sm font-medium text-[#1d1d1f] dark:text-white">{{ selectedNode.id }}</div>
          </div>
          <div>
            <div class="mb-1 text-xs text-[#86868b] dark:text-gray-400">类型</div>
            <n-tag size="small" :bordered="false" round :style="{ backgroundColor: typeColors[selectedNode.type] + '20', color: typeColors[selectedNode.type] }">
              {{ typeLabels[selectedNode.type] || selectedNode.type }}
            </n-tag>
          </div>
          <div v-if="selectedNode.description">
            <div class="mb-1 text-xs text-[#86868b] dark:text-gray-400">描述</div>
            <div class="text-sm leading-6 text-[#424245] dark:text-gray-300">{{ selectedNode.description }}</div>
          </div>
          <div>
            <div class="mb-1 text-xs text-[#86868b] dark:text-gray-400">出现次数</div>
            <div class="text-sm font-medium tabular-nums text-[#1d1d1f] dark:text-white">{{ selectedNode.occurrences }}</div>
          </div>
          <div>
            <div class="mb-2 text-xs text-[#86868b] dark:text-gray-400">关联实体</div>
            <div class="space-y-1.5">
              <div
                v-for="edge in connectedEdges"
                :key="edge.source + edge.target"
                class="flex items-center gap-2 rounded-lg bg-[#f5f5f7] px-2.5 py-2 text-xs dark:bg-gray-800"
              >
                <span class="text-[#6e6e73] dark:text-gray-400">{{ edge.relation }}</span>
                <span class="font-medium text-[#1d1d1f] dark:text-gray-300">
                  {{ edge.source === selectedNode.id ? edge.target : edge.source }}
                </span>
              </div>
              <div v-if="connectedEdges.length === 0" class="text-xs text-[#86868b] dark:text-gray-500">无关联实体</div>
            </div>
          </div>
        </div>
      </div>

      <!-- 检索路径/证据面板（批次五十四）：只读；ACL 已在后端取 chunk 前过滤 -->
      <div
        v-if="retrievalPath"
        class="w-full shrink-0 overflow-y-auto rounded-2xl border border-black/[0.06] bg-white p-4 shadow-[0_1px_2px_rgba(0,0,0,0.03)] dark:border-gray-700 dark:bg-gray-900 lg:w-80"
        data-testid="graph-retrieval-path"
      >
        <div class="mb-2 flex items-center justify-between gap-2">
          <h3 class="text-[15px] font-semibold text-[#1d1d1f] dark:text-white">{{ t('knowledge.graph.path.title') }}</h3>
          <n-tag size="small" :bordered="false" round :type="retrievalPath.enabled ? 'success' : 'default'">
            {{ retrievalPath.enabled ? t('knowledge.graph.path.enabled') : t('knowledge.graph.path.disabled') }}
          </n-tag>
        </div>
        <p class="mb-3 text-xs leading-5 text-[#6e6e73] dark:text-gray-400">{{ t('knowledge.graph.path.subtitle') }}</p>
        <div class="mb-3">
          <div class="mb-1.5 text-xs text-[#86868b] dark:text-gray-400">{{ t('knowledge.graph.path.queryEntities') }}</div>
          <div class="flex flex-wrap gap-1">
            <n-tag v-for="name in retrievalPath.query_entities" :key="name" size="small" :bordered="false" round>{{ name }}</n-tag>
            <span v-if="retrievalPath.query_entities.length === 0" class="text-xs text-[#86868b] dark:text-gray-500">
              {{ t('knowledge.graph.path.noEntities') }}
            </span>
          </div>
        </div>
        <div class="mb-3 grid grid-cols-2 gap-2">
          <div class="rounded-xl bg-[#f5f5f7] px-3 py-2 text-xs dark:bg-gray-800">
            <div class="text-[#86868b] dark:text-gray-400">{{ t('knowledge.graph.path.hops') }}</div>
            <div class="mt-0.5 text-sm font-semibold tabular-nums text-[#1d1d1f] dark:text-gray-200">{{ retrievalPath.max_hops }}</div>
          </div>
          <div class="rounded-xl bg-[#f5f5f7] px-3 py-2 text-xs dark:bg-gray-800">
            <div class="text-[#86868b] dark:text-gray-400">{{ t('knowledge.graph.path.visited') }}</div>
            <div class="mt-0.5 text-sm font-semibold tabular-nums text-[#1d1d1f] dark:text-gray-200">{{ retrievalPath.visited_entities }}</div>
          </div>
        </div>
        <div class="mb-2 text-xs text-[#86868b] dark:text-gray-400">{{ t('knowledge.graph.path.evidence') }}</div>
        <div class="space-y-2">
          <div
            v-for="item in retrievalPath.evidence"
            :key="item.chunk_id + item.entity"
            class="rounded-xl border border-black/[0.06] p-2.5 dark:border-gray-700"
          >
            <div class="flex items-center justify-between gap-2">
              <span class="truncate text-xs font-medium text-[#1d1d1f] dark:text-gray-200">{{ item.filename }}</span>
              <span class="shrink-0 text-[11px] tabular-nums text-[#86868b] dark:text-gray-400">
                #{{ item.chunk_index }} · {{ Math.round(item.confidence * 100) }}%
              </span>
            </div>
            <div class="mt-1 text-[11px] text-[#6e6e73] dark:text-gray-400">
              {{ item.path.join(' → ') }}
              <span v-if="item.relations.length">({{ item.relations.join(' / ') }})</span>
            </div>
            <div class="mt-1.5 text-xs leading-5 text-[#424245] dark:text-gray-300">{{ item.quote }}</div>
          </div>
          <div v-if="retrievalPath.evidence.length === 0" class="text-xs text-[#86868b] dark:text-gray-500">
            {{ t('knowledge.graph.path.noEvidence') }}
          </div>
        </div>
        <div v-if="retrievalPath.truncated" class="mt-2 text-[11px] text-[#86868b] dark:text-gray-500">
          {{ t('knowledge.graph.path.truncated') }}
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, onUnmounted, computed, watch, nextTick } from 'vue'
import { NInput, NButton, NIcon, NTag, useThemeVars } from 'naive-ui'
import { AddOutline, RemoveOutline, ExpandOutline, GitNetworkOutline, SearchOutline, RefreshOutline, CloseOutline, WarningOutline } from '@vicons/ionicons5'
import { useI18n } from 'vue-i18n'
import { getKnowledgeGraph, type GraphNode, type GraphEdge, type GraphData, type GraphRetrievalPath } from '@/api/knowledge'
import { apiUnwrap } from '@/utils/apiUnwrap'
import PageBreadcrumb from '@/components/common/PageBreadcrumb.vue'

const { t } = useI18n()
// 画布颜色随 naive 主题（NConfigProvider darkTheme / 主题覆盖）自动切换，不写死色值
const themeVars = useThemeVars()

const canvas = ref<HTMLCanvasElement>()
const canvasContainer = ref<HTMLDivElement>()
const searchQuery = ref('')
const loading = ref(false)
const loadFailed = ref(false)
const graphNodes = ref<(GraphNode & { x: number; y: number; vx: number; vy: number })[]>([])
const graphEdges = ref<GraphEdge[]>([])
const selectedNode = ref<(GraphNode & { x: number; y: number }) | null>(null)
const retrievalPath = ref<GraphRetrievalPath | null>(null)

const typeColors: Record<string, string> = {
  PERSON: '#F59E0B',
  ORGANIZATION: '#0071e3',
  LOCATION: '#10B981',
  EVENT: '#EF4444',
  CONCEPT: '#0EA5E9',
  PRODUCT: '#0F766E',
  TECHNOLOGY: '#06B6D4',
  UNKNOWN: '#6B7280',
}

const typeLabels: Record<string, string> = {
  PERSON: '人物',
  ORGANIZATION: '组织',
  LOCATION: '地点',
  EVENT: '事件',
  CONCEPT: '概念',
  PRODUCT: '产品',
  TECHNOLOGY: '技术',
  UNKNOWN: '未知',
}

const connectedEdges = computed(() => {
  if (!selectedNode.value) return []
  return graphEdges.value.filter(
    e => e.source === selectedNode.value?.id || e.target === selectedNode.value?.id
  )
})

// Canvas state
let ctx: CanvasRenderingContext2D | null = null
let animationId = 0
let width = 0
let height = 0
let offsetX = 0
let offsetY = 0
let scale = 1
let isDragging = false
let dragNode: (typeof graphNodes.value)[0] | null = null
let mouseX = 0
let mouseY = 0

// 视图缩放与 fitView 参数
const MIN_SCALE = 0.3
const MAX_SCALE = 3
const FIT_PADDING = 48 // fitView 时节点包围盒四周留白（px）
// 标签防叠：缩放低于该阈值时隐藏节点/关系标签（密集时不叠字，缩小看全貌）
const LABEL_MIN_SCALE = 0.65

const nodeRadius = (node: { occurrences: number }) =>
  Math.max(8, Math.min(20, 8 + node.occurrences * 2))

/** 自动适配：把全部节点（含半径）框进可视区并居中 */
const fitView = () => {
  const nodes = graphNodes.value
  if (!nodes.length || width <= 0 || height <= 0) {
    offsetX = 0
    offsetY = 0
    scale = 1
    return
  }
  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity
  for (const node of nodes) {
    const r = nodeRadius(node)
    minX = Math.min(minX, node.x - r)
    minY = Math.min(minY, node.y - r)
    maxX = Math.max(maxX, node.x + r)
    maxY = Math.max(maxY, node.y + r)
  }
  const graphWidth = Math.max(maxX - minX, 1)
  const graphHeight = Math.max(maxY - minY, 1)
  const fitScale = Math.min(
    (width - FIT_PADDING * 2) / graphWidth,
    (height - FIT_PADDING * 2) / graphHeight
  )
  scale = Math.max(MIN_SCALE, Math.min(MAX_SCALE, fitScale))
  offsetX = width / 2 - ((minX + maxX) / 2) * scale
  offsetY = height / 2 - ((minY + maxY) / 2) * scale
}

/** 以画布内某点为锚点缩放（滚轮与缩放控件共用） */
const applyZoom = (factor: number, cx = width / 2, cy = height / 2) => {
  const newScale = Math.max(MIN_SCALE, Math.min(MAX_SCALE, scale * factor))
  offsetX = cx - (cx - offsetX) * (newScale / scale)
  offsetY = cy - (cy - offsetY) * (newScale / scale)
  scale = newScale
}

const zoomIn = () => applyZoom(1.2)
const zoomOut = () => applyZoom(1 / 1.2)

const initCanvas = () => {
  if (!canvas.value || !canvasContainer.value) return
  const rect = canvasContainer.value.getBoundingClientRect()
  width = rect.width
  height = rect.height
  canvas.value.width = width * window.devicePixelRatio
  canvas.value.height = height * window.devicePixelRatio
  canvas.value.style.width = width + 'px'
  canvas.value.style.height = height + 'px'
  ctx = canvas.value.getContext('2d')
  if (ctx) ctx.scale(window.devicePixelRatio, window.devicePixelRatio)
}

const fetchGraph = async () => {
  loading.value = true
  loadFailed.value = false
  try {
    const res = await getKnowledgeGraph(searchQuery.value || undefined, 80)
    // 该端点为裸结构（{nodes, edges, analytics, retrieval_path?}）：apiUnwrap 原样透传
    const data = apiUnwrap<GraphData>(res)
    if (data) {
      graphNodes.value = (data.nodes || []).map((n: GraphNode) => ({
        ...n,
        x: width / 2 + (Math.random() - 0.5) * width * 0.6,
        y: height / 2 + (Math.random() - 0.5) * height * 0.6,
        vx: 0,
        vy: 0,
      }))
      graphEdges.value = data.edges || []
      retrievalPath.value = data.retrieval_path || null
    } else {
      graphNodes.value = []
      graphEdges.value = []
      retrievalPath.value = null
    }
    // 数据加载后自动适配视图，首屏完整框住节点
    fitView()
  } catch {
    loadFailed.value = true
  } finally {
    loading.value = false
  }
}

const simulate = () => {
  const nodes = graphNodes.value
  const alpha = 0.3
  const repulsion = 2000
  const attraction = 0.01
  const damping = 0.85
  const centerForce = 0.005

  // Repulsion between all nodes
  for (let i = 0; i < nodes.length; i++) {
    for (let j = i + 1; j < nodes.length; j++) {
      const dx = nodes[j].x - nodes[i].x
      const dy = nodes[j].y - nodes[i].y
      const dist = Math.max(Math.sqrt(dx * dx + dy * dy), 1)
      const force = repulsion / (dist * dist)
      const fx = (dx / dist) * force * alpha
      const fy = (dy / dist) * force * alpha
      nodes[i].vx -= fx
      nodes[i].vy -= fy
      nodes[j].vx += fx
      nodes[j].vy += fy
    }
  }

  // Attraction along edges
  const nodeMap = new Map(nodes.map(n => [n.id, n]))
  for (const edge of graphEdges.value) {
    const source = nodeMap.get(edge.source)
    const target = nodeMap.get(edge.target)
    if (!source || !target) continue
    const dx = target.x - source.x
    const dy = target.y - source.y
    const dist = Math.sqrt(dx * dx + dy * dy)
    const force = dist * attraction * alpha
    const fx = (dx / dist) * force
    const fy = (dy / dist) * force
    source.vx += fx
    source.vy += fy
    target.vx -= fx
    target.vy -= fy
  }

  // Center gravity
  for (const node of nodes) {
    node.vx += (width / 2 - node.x) * centerForce
    node.vy += (height / 2 - node.y) * centerForce
  }

  // Apply velocities
  for (const node of nodes) {
    if (node === dragNode) continue
    node.vx *= damping
    node.vy *= damping
    node.x += node.vx
    node.y += node.vy
    // Bounds
    node.x = Math.max(40, Math.min(width - 40, node.x))
    node.y = Math.max(40, Math.min(height - 40, node.y))
  }
}

const draw = () => {
  if (!ctx) return
  // 画布取色全部走主题令牌（naive common vars），亮/暗主题自动切换
  const vars = themeVars.value
  // 标签防叠：缩小到阈值下只画图形，不画文字标签
  const showLabels = scale >= LABEL_MIN_SCALE
  ctx.clearRect(0, 0, width, height)
  ctx.save()
  ctx.translate(offsetX, offsetY)
  ctx.scale(scale, scale)

  const nodeMap = new Map(graphNodes.value.map(n => [n.id, n]))

  // Draw edges
  for (const edge of graphEdges.value) {
    const source = nodeMap.get(edge.source)
    const target = nodeMap.get(edge.target)
    if (!source || !target) continue

    ctx.beginPath()
    ctx.moveTo(source.x, source.y)
    ctx.lineTo(target.x, target.y)
    ctx.strokeStyle = vars.borderColor
    ctx.lineWidth = 1
    ctx.stroke()

    // Edge label
    if (showLabels) {
      const midX = (source.x + target.x) / 2
      const midY = (source.y + target.y) / 2
      ctx.font = '10px system-ui'
      ctx.fillStyle = vars.textColor3
      ctx.textAlign = 'center'
      ctx.fillText(edge.relation, midX, midY - 6)
    }
  }

  // Draw nodes
  for (const node of graphNodes.value) {
    const color = typeColors[node.type] || typeColors.UNKNOWN
    const radius = nodeRadius(node)
    const isSelected = selectedNode.value?.id === node.id

    // Glow for selected
    if (isSelected) {
      ctx.beginPath()
      ctx.arc(node.x, node.y, radius + 6, 0, Math.PI * 2)
      ctx.fillStyle = color + '30'
      ctx.fill()
    }

    // Node circle
    ctx.beginPath()
    ctx.arc(node.x, node.y, radius, 0, Math.PI * 2)
    ctx.fillStyle = color
    ctx.fill()
    ctx.strokeStyle = isSelected ? vars.textColor1 : color + '80'
    ctx.lineWidth = isSelected ? 2 : 1
    ctx.stroke()

    // Node label
    if (showLabels) {
      ctx.font = '11px system-ui'
      ctx.fillStyle = vars.textColor2
      ctx.textAlign = 'center'
      ctx.fillText(node.id.slice(0, 12), node.x, node.y + radius + 14)
    }
  }

  ctx.restore()
}

const animate = () => {
  simulate()
  draw()
  animationId = requestAnimationFrame(animate)
}

const getNodeAt = (x: number, y: number) => {
  const sx = (x - offsetX) / scale
  const sy = (y - offsetY) / scale
  for (const node of graphNodes.value) {
    const dx = node.x - sx
    const dy = node.y - sy
    const radius = nodeRadius(node)
    if (dx * dx + dy * dy < radius * radius) return node
  }
  return null
}

const onMouseDown = (e: MouseEvent) => {
  const rect = canvas.value?.getBoundingClientRect()
  if (!rect) return
  const x = e.clientX - rect.left
  const y = e.clientY - rect.top
  const node = getNodeAt(x, y)
  if (node) {
    dragNode = node
    selectedNode.value = node
  } else {
    isDragging = true
    mouseX = x
    mouseY = y
  }
}

const onMouseMove = (e: MouseEvent) => {
  const rect = canvas.value?.getBoundingClientRect()
  if (!rect) return
  const x = e.clientX - rect.left
  const y = e.clientY - rect.top
  if (dragNode) {
    dragNode.x = (x - offsetX) / scale
    dragNode.y = (y - offsetY) / scale
    dragNode.vx = 0
    dragNode.vy = 0
  } else if (isDragging) {
    offsetX += x - mouseX
    offsetY += y - mouseY
    mouseX = x
    mouseY = y
  }
}

const onMouseUp = () => {
  dragNode = null
  isDragging = false
}

const onWheel = (e: WheelEvent) => {
  const rect = canvas.value?.getBoundingClientRect()
  if (!rect) return
  const x = e.clientX - rect.left
  const y = e.clientY - rect.top
  applyZoom(e.deltaY > 0 ? 0.9 : 1.1, x, y)
}

onMounted(async () => {
  await nextTick()
  initCanvas()
  await fetchGraph()
  animate()
})

onUnmounted(() => {
  cancelAnimationFrame(animationId)
})

watch(canvasContainer, () => {
  nextTick(initCanvas)
})
</script>
