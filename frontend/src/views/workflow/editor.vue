<template>
  <div class="h-full flex flex-col" data-testid="workflow-editor-page">
    <!-- T9 定位三件套：面包屑（DocMind / Agent 工作流 / 工作流编辑器）+ 返回出口（→ Agent 工作流） -->
    <div class="flex items-center border-b border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-800 px-3 py-1.5">
      <PageBreadcrumb :show-back="true" />
    </div>

    <div class="flex-1 flex min-h-0 min-w-0">
    <!-- 左侧节点面板 -->
    <div data-testid="workflow-node-library" class="w-72 shrink-0 bg-white dark:bg-gray-800 border-r border-gray-200 dark:border-gray-700 flex flex-col">
      <div class="p-4 border-b border-gray-200 dark:border-gray-700">
        <h3 class="font-semibold text-gray-800 dark:text-white flex items-center gap-2">
          <n-icon><AppsOutline /></n-icon>
          节点库
        </h3>
        <div class="text-xs text-gray-400 mt-1">{{ t('workflow.editor.clickToAddHint') }}</div>
      </div>
      <div class="flex-1 overflow-y-auto p-3">
        <!-- 动态加载节点定义 -->
        <template v-if="hasDynamicDefs">
          <n-collapse :default-expanded-names="['llm', 'tool', 'io', 'logic', 'data']">
            <n-collapse-item v-for="cat in Object.keys(nodeDefsByCategory)" :key="cat" :name="cat">
              <template #header>
                <n-icon class="mr-1"><component :is="CATEGORY_ICONS[cat] || AppsOutline" /></n-icon>
                {{ CATEGORY_LABELS[cat] || cat }}
              </template>
              <div class="space-y-2">
                <div
                  v-for="node in nodeDefsByCategory[cat]"
                  :key="node.node_type"
                  :data-testid="`node-card-${node.node_type}`"
                  class="p-3 bg-gray-50 dark:bg-gray-700/50 rounded-lg cursor-pointer hover:bg-blue-50 dark:hover:bg-blue-900/20 border border-gray-200 dark:border-gray-600 hover:border-blue-300 dark:hover:border-blue-500 transition-all"
                  draggable="true"
                  role="button"
                  tabindex="0"
                  :title="t('workflow.editor.clickToAddHint')"
                  @dragstart="onDragStart($event, node)"
                  @click="addNodeFromLibrary(node)"
                  @keydown.enter.prevent="addNodeFromLibrary(node)"
                >
                  <div class="flex items-center gap-2">
                    <n-icon size="20"><component :is="getNodeIconComponent(node.node_type)" /></n-icon>
                    <div>
                      <div class="font-medium text-gray-700 dark:text-gray-200">{{ node.name }}</div>
                      <div class="text-xs text-gray-500">{{ node.description }}</div>
                    </div>
                  </div>
                </div>
              </div>
            </n-collapse-item>
          </n-collapse>
        </template>

        <!-- 回退：API 加载失败时使用硬编码节点列表 -->
        <template v-else>
          <n-collapse :default-expanded-names="['llm', 'tool', 'io', 'logic', 'data']">
          <n-collapse-item name="llm">
            <template #header><n-icon class="mr-1"><HardwareChipOutline /></n-icon> 大模型节点</template>
            <div class="space-y-2">
              <div
                v-for="node in llmNodes"
                :key="node.node_type"
                :data-testid="`node-card-${node.node_type}`"
                class="p-3 bg-gray-50 dark:bg-gray-700/50 rounded-lg cursor-pointer hover:bg-blue-50 dark:hover:bg-blue-900/20 border border-gray-200 dark:border-gray-600 hover:border-blue-300 dark:hover:border-blue-500 transition-all"
                draggable="true"
                role="button"
                tabindex="0"
                :title="t('workflow.editor.clickToAddHint')"
                @dragstart="onDragStart($event, node)"
                @click="addNodeFromLibrary(node)"
                @keydown.enter.prevent="addNodeFromLibrary(node)"
              >
                <div class="flex items-center gap-2">
                  <n-icon size="20"><component :is="getNodeIconComponent(node.node_type)" /></n-icon>
                  <div>
                    <div class="font-medium text-gray-700 dark:text-gray-200">{{ node.name }}</div>
                    <div class="text-xs text-gray-500">{{ node.description }}</div>
                  </div>
                </div>
              </div>
            </div>
          </n-collapse-item>
          <n-collapse-item name="tool">
            <template #header><n-icon class="mr-1"><SettingsOutline /></n-icon> 工具节点</template>
            <div class="space-y-2">
              <div
                v-for="node in toolNodes"
                :key="node.node_type"
                :data-testid="`node-card-${node.node_type}`"
                class="p-3 bg-gray-50 dark:bg-gray-700/50 rounded-lg cursor-pointer hover:bg-amber-50 dark:hover:bg-amber-900/20 border border-gray-200 dark:border-gray-600 hover:border-amber-300 dark:hover:border-amber-500 transition-all"
                draggable="true"
                role="button"
                tabindex="0"
                :title="t('workflow.editor.clickToAddHint')"
                @dragstart="onDragStart($event, node)"
                @click="addNodeFromLibrary(node)"
                @keydown.enter.prevent="addNodeFromLibrary(node)"
              >
                <div class="flex items-center gap-2">
                  <n-icon size="20"><component :is="getNodeIconComponent(node.node_type)" /></n-icon>
                  <div>
                    <div class="font-medium text-gray-700 dark:text-gray-200">{{ node.name }}</div>
                    <div class="text-xs text-gray-500">{{ node.description }}</div>
                  </div>
                </div>
              </div>
            </div>
          </n-collapse-item>
          <n-collapse-item name="io">
            <template #header><n-icon class="mr-1"><EnterOutline /></n-icon> 输入输出</template>
            <div class="space-y-2">
              <div
                v-for="node in ioNodes"
                :key="node.node_type"
                :data-testid="`node-card-${node.node_type}`"
                class="p-3 bg-gray-50 dark:bg-gray-700/50 rounded-lg cursor-pointer hover:bg-emerald-50 dark:hover:bg-emerald-900/20 border border-gray-200 dark:border-gray-600 hover:border-emerald-300 dark:hover:border-emerald-500 transition-all"
                draggable="true"
                role="button"
                tabindex="0"
                :title="t('workflow.editor.clickToAddHint')"
                @dragstart="onDragStart($event, node)"
                @click="addNodeFromLibrary(node)"
                @keydown.enter.prevent="addNodeFromLibrary(node)"
              >
                <div class="flex items-center gap-2">
                  <n-icon size="20"><component :is="getNodeIconComponent(node.node_type)" /></n-icon>
                  <div>
                    <div class="font-medium text-gray-700 dark:text-gray-200">{{ node.name }}</div>
                    <div class="text-xs text-gray-500">{{ node.description }}</div>
                  </div>
                </div>
              </div>
            </div>
          </n-collapse-item>
          <n-collapse-item name="logic">
            <template #header><n-icon class="mr-1"><GitBranchOutline /></n-icon> 逻辑控制</template>
            <div class="space-y-2">
              <div
                v-for="node in logicNodes"
                :key="node.node_type"
                :data-testid="`node-card-${node.node_type}`"
                class="p-3 bg-gray-50 dark:bg-gray-700/50 rounded-lg cursor-pointer hover:bg-cyan-50 dark:hover:bg-cyan-900/20 border border-gray-200 dark:border-gray-600 hover:border-cyan-300 dark:hover:border-cyan-500 transition-all"
                draggable="true"
                role="button"
                tabindex="0"
                :title="t('workflow.editor.clickToAddHint')"
                @dragstart="onDragStart($event, node)"
                @click="addNodeFromLibrary(node)"
                @keydown.enter.prevent="addNodeFromLibrary(node)"
              >
                <div class="flex items-center gap-2">
                  <n-icon size="20"><component :is="getNodeIconComponent(node.node_type)" /></n-icon>
                  <div>
                    <div class="font-medium text-gray-700 dark:text-gray-200">{{ node.name }}</div>
                    <div class="text-xs text-gray-500">{{ node.description }}</div>
                  </div>
                </div>
              </div>
            </div>
          </n-collapse-item>
          <n-collapse-item name="data">
            <template #header><n-icon class="mr-1"><ServerOutline /></n-icon> 数据处理</template>
            <div class="space-y-2">
              <div
                v-for="node in dataNodes"
                :key="node.node_type"
                :data-testid="`node-card-${node.node_type}`"
                class="p-3 bg-gray-50 dark:bg-gray-700/50 rounded-lg cursor-pointer hover:bg-teal-50 dark:hover:bg-teal-900/20 border border-gray-200 dark:border-gray-600 hover:border-teal-300 dark:hover:border-teal-500 transition-all"
                draggable="true"
                role="button"
                tabindex="0"
                :title="t('workflow.editor.clickToAddHint')"
                @dragstart="onDragStart($event, node)"
                @click="addNodeFromLibrary(node)"
                @keydown.enter.prevent="addNodeFromLibrary(node)"
              >
                <div class="flex items-center gap-2">
                  <n-icon size="20"><component :is="getNodeIconComponent(node.node_type)" /></n-icon>
                  <div>
                    <div class="font-medium text-gray-700 dark:text-gray-200">{{ node.name }}</div>
                    <div class="text-xs text-gray-500">{{ node.description }}</div>
                  </div>
                </div>
              </div>
            </div>
          </n-collapse-item>
        </n-collapse>
        </template>
      </div>

      <!-- 快速模板 -->
      <div class="p-3 border-t border-gray-200 dark:border-gray-700">
        <div class="text-xs text-gray-500 mb-2">快速模板</div>
        <div class="space-y-2">
          <n-button size="small" block quaternary data-testid="workflow-template-rag" @click="loadTemplate('rag')">
            <template #icon><n-icon><SearchOutline /></n-icon></template>
            RAG 问答流程
          </n-button>
          <n-button size="small" block quaternary data-testid="workflow-template-chat" @click="loadTemplate('chat')">
            <template #icon><n-icon><ChatbubbleEllipsesOutline /></n-icon></template>
            多轮对话流程
          </n-button>
          <n-button size="small" block quaternary data-testid="workflow-template-agent" @click="loadTemplate('agent')">
            <template #icon><n-icon><HardwareChipOutline /></n-icon></template>
            Agent 记忆流程
          </n-button>
          <n-button size="small" block quaternary data-testid="workflow-template-report" @click="loadTemplate('report')">
            <template #icon><n-icon><FlashOutline /></n-icon></template>
            报告生成流程
          </n-button>
        </div>
      </div>
    </div>

    <!-- 中间画布区域 -->
    <div data-testid="workflow-canvas-column" class="flex-1 flex flex-col min-w-0">
      <!-- 工具栏：允许换行收纳 —— 1440×900 下三栏固定宽度占去 608px，
           单行不换行的工具栏内容会超出画布列宽造成横向溢出 -->
      <div
        data-testid="workflow-toolbar"
        class="min-h-14 bg-white dark:bg-gray-800 border-b border-gray-200 dark:border-gray-700 flex flex-wrap items-center justify-between gap-x-3 gap-y-2 px-4 py-2"
      >
        <div class="flex flex-wrap items-center gap-3 min-w-0">
          <n-input v-model:value="workflowStore.workflowName" placeholder="工作流名称" style="width: 200px" data-testid="workflow-name" />
          <!-- 引擎选择器暂未接入：后端无 engine_type 字段（B11），禁用并明示，
               不再做出「可保存」的暗示 -->
          <n-tooltip trigger="hover">
            <template #trigger>
              <span class="inline-block">
                <n-select v-model:value="engineType" :options="engineTypeOptions" style="width: 140px" size="small" disabled />
              </span>
            </template>
            引擎选择暂未接入后端（无对应字段），当前统一走默认引擎
          </n-tooltip>
          <!-- B8 保存状态点：常驻、如实反映最近一次保存结果；失败时点击可重试 -->
          <n-tooltip trigger="hover">
            <template #trigger>
              <button
                type="button"
                data-testid="workflow-save-status"
                :data-status="saveStatus"
                :aria-disabled="saveStatus !== 'error'"
                class="flex items-center gap-1.5 text-xs px-2 py-1 rounded-md border transition-colors"
                :class="saveStatus === 'error'
                  ? 'border-red-300 text-red-500 cursor-pointer hover:bg-red-50 dark:hover:bg-red-900/20'
                  : saveStatus === 'saved'
                    ? 'border-green-200 text-green-600 dark:border-green-800 dark:text-green-400'
                    : 'border-gray-200 text-gray-500 dark:border-gray-600 dark:text-gray-400'"
                @click="retrySave"
              >
                <span
                  class="inline-block w-2 h-2 rounded-full"
                  :class="saveStatus === 'error'
                    ? 'bg-red-500'
                    : saveStatus === 'saved'
                      ? 'bg-green-500'
                      : saveStatus === 'saving'
                        ? 'bg-blue-400'
                        : 'bg-gray-400'"
                ></span>
                <span>{{ saveStatusText }}</span>
                <span v-if="saveStatus === 'error'" class="font-medium">· {{ saveRetryText }}</span>
              </button>
            </template>
            {{ saveStatusHint }}
          </n-tooltip>
          <n-button type="primary" data-testid="workflow-save" @click="saveWorkflow" :loading="saving">
            <template #icon><n-icon><SaveOutline /></n-icon></template>
            保存
          </n-button>
          <n-tooltip v-if="workflowStore.currentVersionNumber" trigger="hover">
            <template #trigger>
              <div class="flex items-center gap-1">
                <n-tag
                  size="small"
                  :bordered="false"
                  data-testid="workflow-current-version"
                >
                  {{ t('workflow.editor.version', { version: workflowStore.currentVersionNumber }) }}
                </n-tag>
                <n-tag
                  v-if="workflowStore.publishedVersionNumber"
                  size="small"
                  :bordered="false"
                  type="success"
                  data-testid="workflow-published-version"
                >
                  {{
                    t('workflow.editor.publishedVersion', {
                      version: workflowStore.publishedVersionNumber,
                    })
                  }}
                </n-tag>
                <n-tag
                  v-else
                  size="small"
                  :bordered="false"
                  data-testid="workflow-unpublished"
                >
                  {{ t('workflow.versions.neverPublished') }}
                </n-tag>
              </div>
            </template>
            {{ t('workflow.editor.versionHint') }}
          </n-tooltip>
          <n-button
            quaternary
            data-testid="workflow-version-history"
            :disabled="!workflowStore.currentWorkflowId"
            @click="openVersionHistory"
          >
            <template #icon><n-icon><TimeOutline /></n-icon></template>
            {{ t('workflow.editor.versionHistory') }}
          </n-button>
          <n-button
            v-if="canManageVersions"
            type="primary"
            secondary
            data-testid="workflow-publish-current"
            :disabled="publishCurrentDisabled"
            @click="confirmPublishCurrent"
          >
            <template #icon><n-icon><RocketOutline /></n-icon></template>
            {{ t('workflow.editor.publishCurrent') }}
          </n-button>
          <n-button quaternary data-testid="workflow-new" @click="handleCreateNew">
            <template #icon><n-icon><AddOutline /></n-icon></template>
            新建
          </n-button>
          <n-button quaternary data-testid="workflow-load" @click="openLoadModal">
            <template #icon><n-icon><FolderOpenOutline /></n-icon></template>
            加载
          </n-button>
          <n-button type="info" data-testid="workflow-debug-run" @click="openDebugPanel" :disabled="workflowStore.nodes.length === 0">
            <template #icon><n-icon><PlayOutline /></n-icon></template>
            调试运行
          </n-button>
        </div>
        <div class="flex items-center gap-4 shrink-0">
          <div class="flex items-center gap-2 text-xs text-gray-500">
            <span>节点: {{ workflowStore.nodes.length }}</span>
            <span>连线: {{ workflowStore.edges.length }}</span>
          </div>
          <n-button quaternary size="small" data-testid="workflow-panel-toggle" :title="t('workflow.editor.togglePanel')" @click="togglePropertyPanel">
            <template #icon><n-icon><OptionsOutline /></n-icon></template>
          </n-button>
          <n-button quaternary size="small" @click="fitView">
            <template #icon><n-icon><ExpandOutline /></n-icon></template>
          </n-button>
          <n-button quaternary size="small" data-testid="workflow-clear-canvas" @click="clearCanvas">
            <template #icon><n-icon><TrashOutline /></n-icon></template>
          </n-button>
        </div>
      </div>

      <!-- Vue Flow 画布 -->
      <div class="flex-1 relative" @drop="onDrop" @dragover.prevent>
        <VueFlow
          v-model:nodes="nodes"
          v-model:edges="edges"
          :default-viewport="{ zoom: 1, x: 0, y: 0 }"
          :min-zoom="0.2"
          :max-zoom="4"
          :snap-to-grid="true"
          :snap-grid="[20, 20]"
          :connection-line-style="{ strokeWidth: 2, stroke: '#0071e3' }"
          :default-edge-options="defaultEdgeOptions"
          @node-click="onNodeClick"
          @edge-click="onEdgeClick"
          @connect="onConnect"
          class="bg-gray-100 dark:bg-gray-900"
          ref="vueFlowRef"
        >
          <!-- 输入输出节点 -->
          <template #node-input="nodeProps">
            <InputNode :data="nodeProps.data" :selected="selectedNodeId === nodeProps.id" :executing="executingNodeId === nodeProps.id" />
          </template>
          <template #node-output="nodeProps">
            <OutputNode :data="nodeProps.data" :selected="selectedNodeId === nodeProps.id" :executing="executingNodeId === nodeProps.id" />
          </template>

          <!-- LLM 节点 -->
          <template #node-llm="nodeProps">
            <LLMNode :data="nodeProps.data" :selected="selectedNodeId === nodeProps.id" :executing="executingNodeId === nodeProps.id" :model="(nodeProps.data?.provider as string) || 'LLM'" color="sky" />
          </template>
          <template #node-llm_openai="nodeProps">
            <LLMNode :data="nodeProps.data" :selected="selectedNodeId === nodeProps.id" :executing="executingNodeId === nodeProps.id" model="OpenAI GPT" color="green" />
          </template>
          <template #node-llm_deepseek="nodeProps">
            <LLMNode :data="nodeProps.data" :selected="selectedNodeId === nodeProps.id" :executing="executingNodeId === nodeProps.id" model="DeepSeek" color="blue" />
          </template>
          <template #node-llm_qwen="nodeProps">
            <LLMNode :data="nodeProps.data" :selected="selectedNodeId === nodeProps.id" :executing="executingNodeId === nodeProps.id" model="通义千问" color="orange" />
          </template>

          <!-- 工具节点 -->
          <template #node-tool_search="nodeProps">
            <ToolNode :data="nodeProps.data" :selected="selectedNodeId === nodeProps.id" :executing="executingNodeId === nodeProps.id" name="知识库检索" icon="SearchOutline" />
          </template>
          <template #node-tool_tts="nodeProps">
            <ToolNode :data="nodeProps.data" :selected="selectedNodeId === nodeProps.id" :executing="executingNodeId === nodeProps.id" name="语音合成" icon="MusicalNotesOutline" />
          </template>

          <!-- 逻辑节点 -->
          <template #node-condition="nodeProps">
            <ConditionNode :data="nodeProps.data" :selected="selectedNodeId === nodeProps.id" :executing="executingNodeId === nodeProps.id" />
          </template>
          <template #node-router="nodeProps">
            <ConditionNode :data="nodeProps.data" :selected="selectedNodeId === nodeProps.id" :executing="executingNodeId === nodeProps.id" />
          </template>

          <!-- 数据节点 -->
          <template #node-memory="nodeProps">
            <MemoryNode :data="nodeProps.data" :selected="selectedNodeId === nodeProps.id" :executing="executingNodeId === nodeProps.id" />
          </template>
          <template #node-code="nodeProps">
            <CodeNode :data="nodeProps.data" :selected="selectedNodeId === nodeProps.id" :executing="executingNodeId === nodeProps.id" />
          </template>
          <template #node-api_call="nodeProps">
            <ApiNode :data="nodeProps.data" :selected="selectedNodeId === nodeProps.id" :executing="executingNodeId === nodeProps.id" />
          </template>
          <template #node-transform="nodeProps">
            <TransformNode :data="nodeProps.data" :selected="selectedNodeId === nodeProps.id" :executing="executingNodeId === nodeProps.id" />
          </template>
          <template #node-approval="nodeProps">
            <ApprovalNode :data="nodeProps.data" :selected="selectedNodeId === nodeProps.id" :executing="executingNodeId === nodeProps.id" />
          </template>
          <template #node-loop="nodeProps">
            <LoopNode :data="nodeProps.data" :selected="selectedNodeId === nodeProps.id" :executing="executingNodeId === nodeProps.id" />
          </template>
          <template #node-subworkflow="nodeProps">
            <SubworkflowNode :data="nodeProps.data" :selected="selectedNodeId === nodeProps.id" :executing="executingNodeId === nodeProps.id" />
          </template>

          <Background :gap="20" :size="1" pattern-color="#aaa" />
          <Controls />
          <MiniMap :node-color="nodeColor" />

          <!-- 执行状态指示 -->
          <div v-if="executingNodeId" class="absolute top-2 left-2 bg-blue-500 text-white px-3 py-1.5 rounded-lg text-sm z-10 flex items-center gap-2 shadow-lg">
            <n-spin size="small" />
            <span>正在执行节点...</span>
          </div>
        </VueFlow>
      </div>
    </div>

    <!-- 窄屏属性面板背景遮罩：点击即收起覆盖层 -->
    <div
      v-if="isNarrow && propertyPanelOpen"
      data-testid="workflow-panel-backdrop"
      class="fixed inset-0 z-30 bg-black/30"
      @click="closePropertyPanel"
    ></div>

    <!-- 右侧属性面板：≥1280 为第三栏；<1280 默认收起，经工具栏开关以覆盖层展开 -->
    <div
      v-show="propertyPanelOpen"
      data-testid="workflow-property-panel"
      class="bg-white dark:bg-gray-800 flex flex-col"
      :class="isNarrow
        ? 'fixed inset-y-0 right-0 z-40 w-80 max-w-[85vw] border-l border-gray-200 dark:border-gray-700 shadow-2xl'
        : 'w-80 shrink-0 border-l border-gray-200 dark:border-gray-700'"
    >
      <div class="p-4 border-b border-gray-200 dark:border-gray-700 flex items-center justify-between">
        <h3 class="font-semibold text-gray-800 dark:text-white flex items-center gap-2">
          <n-icon><SettingsOutline /></n-icon>
          {{ selectedEdge ? t('workflow.editor.edgeProperties') : t('workflow.editor.nodeProperties') }}
        </h3>
        <n-button v-if="isNarrow" quaternary size="small" data-testid="workflow-panel-close" @click="closePropertyPanel">
          <template #icon><n-icon><CloseOutline /></n-icon></template>
        </n-button>
      </div>
      <div class="flex-1 overflow-y-auto p-4">
        <div v-if="selectedEdge" class="space-y-3" data-testid="workflow-edge-properties">
          <div class="text-xs text-gray-500 dark:text-gray-400">
            ID: {{ selectedEdge.id }}
          </div>
          <div>
            <label class="text-sm font-medium text-gray-700 dark:text-gray-300">
              {{ t('workflow.editor.edgeLabel') }}
            </label>
            <n-input
              :value="selectedEdge.label || ''"
              :placeholder="t('workflow.editor.edgeLabel')"
              size="small"
              data-testid="workflow-edge-label"
              @update:value="updateEdgeLabel"
            />
            <p class="mt-1 text-xs text-gray-400">{{ t('workflow.editor.edgeLabelHint') }}</p>
          </div>
          <div>
            <label class="text-sm font-medium text-gray-700 dark:text-gray-300">
              {{ t('workflow.editor.edgeType') }}
            </label>
            <n-select
              :value="selectedEdge.edgeType || 'auto'"
              size="small"
              data-testid="workflow-edge-type"
              :options="[
                { label: t('workflow.editor.edgeTypes.auto'), value: 'auto' },
                { label: t('workflow.editor.edgeTypes.normal'), value: 'normal' },
                { label: t('workflow.editor.edgeTypes.condition'), value: 'condition' },
                { label: t('workflow.editor.edgeTypes.parallel'), value: 'parallel' },
                { label: t('workflow.editor.edgeTypes.error'), value: 'error' },
              ]"
              @update:value="updateEdgeType"
            />
            <p class="mt-1 text-xs text-gray-400">{{ t('workflow.editor.edgeTypeHint') }}</p>
          </div>
        </div>
        <div v-else-if="!selectedNode" class="text-center text-gray-400 py-8">
          <n-icon size="48" class="mb-2 opacity-30"><LocateOutline /></n-icon>
          <p>{{ t('workflow.editor.emptySelectionHint') }}</p>
        </div>
        <div v-else :key="selectedNode.id" class="space-y-4">
          <!-- 节点基本信息 -->
          <div class="flex items-center gap-2 pb-3 border-b border-gray-200 dark:border-gray-700">
            <n-icon size="24"><component :is="getNodeIconComponent(selectedNode.type)" /></n-icon>
            <div>
              <div class="font-medium text-gray-800 dark:text-white">{{ getNodeLabel(selectedNode.type) }}</div>
              <div class="text-xs text-gray-500">ID: {{ selectedNode.id }}</div>
            </div>
          </div>

          <!-- LLM 节点配置（引擎只读取 systemPrompt / temperature / maxTokens） -->
          <template v-if="selectedNode.type?.startsWith('llm_')">
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">系统提示词</label>
              <n-input
                v-model:value="nodeData.systemPrompt"
                type="textarea"
                placeholder="定义AI的角色和行为..."
                :autosize="{ minRows: 4, maxRows: 10 }"
                class="mt-1"
                data-testid="workflow-node-system-prompt"
              />
            </div>
            <div class="grid grid-cols-2 gap-3">
              <div>
                <label class="text-sm font-medium text-gray-600 dark:text-gray-300">温度</label>
                <n-input-number v-model:value="nodeData.temperature" :min="0" :max="2" :step="0.1" class="mt-1 w-full" />
              </div>
              <div>
                <label class="text-sm font-medium text-gray-600 dark:text-gray-300">最大Token</label>
                <n-input-number v-model:value="nodeData.maxTokens" :min="100" :max="8000" :step="100" class="mt-1 w-full" />
              </div>
            </div>
            <div class="text-xs text-gray-400 mt-2">
              批次六十九：工作流引擎只读取系统提示词/温度/最大Token；Skill 注入、参数绑定与供应商下拉不会被引擎消费，已从编辑器移除。
            </div>
          </template>
          <!-- 旧版通用 llm 节点：后端没有 executor，运行会报 Unknown node type -->
          <template v-else-if="selectedNode.type === 'llm'">
            <n-alert type="warning" title="通用 LLM 节点不可用">
              后端没有通用 <code>llm</code> executor（运行会失败）。请改用
              <code>llm_openai</code> / <code>llm_deepseek</code> / <code>llm_qwen</code> 节点。
            </n-alert>
          </template>

          <!-- 输入节点配置 -->
          <template v-if="selectedNode.type === 'input'">
            <!-- 参数定义列表 -->
            <div class="mb-3">
              <div class="flex items-center justify-between mb-2">
                <label class="text-sm font-medium text-gray-700 dark:text-gray-300">参数定义</label>
                <n-button size="tiny" quaternary @click="addInputParam">
                  <template #icon><n-icon><AddOutline /></n-icon></template>
                </n-button>
              </div>
              <div v-if="!nodeData.inputParams || nodeData.inputParams.length === 0" class="text-gray-400 text-xs text-center py-2 border border-dashed rounded">
                默认为 {'{{'} input {'}}'}，点击 + 添加自定义参数
              </div>
              <div v-for="(param, idx) in (nodeData.inputParams || [])" :key="idx" class="flex items-center gap-2 mb-2">
                <n-input v-model:value="param.name" placeholder="参数名" size="small" style="width:100px" />
                <n-input v-model:value="param.value" placeholder="默认值" size="small" style="flex:1" />
                <n-select v-model:value="param.type" size="small" style="width:80px" :options="[{label:'String',value:'string'},{label:'Number',value:'number'}]" />
                <n-button size="tiny" text type="error" @click="removeInputParam(idx)"><template #icon><n-icon><CloseOutline /></n-icon></template></n-button>
              </div>
            </div>
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">提示词模板</label>
              <n-input
                v-model:value="nodeData.prompt"
                type="textarea"
                placeholder="输入提示词模板..."
                :autosize="{ minRows: 4, maxRows: 8 }"
                class="mt-1"
              />
              <div class="text-xs text-gray-400 mt-1" v-text="'支持变量: {{paramName}}'"></div>
            </div>
          </template>

          <!-- 输出节点配置 -->
          <template v-if="selectedNode.type === 'output'">
            <div class="mb-3">
              <div class="flex items-center justify-between mb-2">
                <label class="text-sm font-medium text-gray-700 dark:text-gray-300">输出参数</label>
                <n-button size="tiny" quaternary @click="addOutputParam">
                  <template #icon><n-icon><AddOutline /></n-icon></template>
                </n-button>
              </div>
              <div v-if="!nodeData.outputParams || nodeData.outputParams.length === 0" class="text-gray-400 text-xs text-center py-2 border border-dashed rounded">
                点击 + 添加输出参数
              </div>
              <div v-for="(param, idx) in (nodeData.outputParams || [])" :key="idx" class="flex items-center gap-2 mb-2">
                <n-input v-model:value="param.name" placeholder="参数名" size="small" style="width:80px" />
                <n-select v-model:value="param.type" size="small" style="width:70px" :options="[{label:'输入',value:'input'},{label:'引用',value:'reference'}]" />
                <n-input v-if="param.type === 'input'" v-model:value="param.value" placeholder="值" size="small" style="flex:1" />
                <n-select v-else v-model:value="param.referenceNode" size="small" style="flex:1" :options="getReferenceableParams().map(p => ({label:p.label, value:p.value}))" placeholder="选择引用" />
                <n-button size="tiny" text type="error" @click="removeOutputParam(idx)"><template #icon><n-icon><CloseOutline /></n-icon></template></n-button>
              </div>
            </div>
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">回答模板</label>
              <n-input
                v-model:value="nodeData.responseContent"
                type="textarea"
                placeholder="使用 {{paramName}} 引用参数..."
                :autosize="{ minRows: 4, maxRows: 8 }"
                class="mt-1"
              />
              <div class="text-xs text-gray-400 mt-1" v-text="'支持变量: {{paramName}}'"></div>
            </div>
          </template>

          <!-- TTS 节点配置（后端 executor 尚未接入，固定返回 not_supported） -->
          <template v-if="selectedNode.type === 'tool_tts'">
            <n-alert type="warning" title="TTS 节点尚未接入后端">
              当前后端 TTS executor 固定返回 <code>not_supported</code>，节点面板已隐藏；
              已有节点仅供查看历史配置。
            </n-alert>
            <div class="mb-3">
              <div class="flex items-center justify-between mb-2">
                <label class="text-sm font-medium text-gray-700 dark:text-gray-300">输入参数</label>
                <n-button size="tiny" quaternary @click="addTtsInputParam">
                  <template #icon><n-icon><AddOutline /></n-icon></template>
                </n-button>
              </div>
              <div v-if="!nodeData.inputParams || nodeData.inputParams.length === 0" class="text-gray-400 text-xs text-center py-2 border border-dashed rounded">
                点击 + 添加，如 text（需要合成的文本）
              </div>
              <div v-for="(param, idx) in (nodeData.inputParams || [])" :key="idx" class="flex items-center gap-2 mb-2">
                <n-input v-model:value="param.name" placeholder="参数名" size="small" style="width:80px" />
                <n-select v-model:value="param.type" size="small" style="width:70px" :options="[{label:'输入',value:'input'},{label:'引用',value:'reference'}]" />
                <n-input v-if="param.type === 'input'" v-model:value="param.value" placeholder="值" size="small" style="flex:1" />
                <n-select v-else v-model:value="param.referenceNode" size="small" style="flex:1" :options="getReferenceableParams().map(p => ({label:p.label, value:p.value}))" placeholder="选择引用" />
                <n-button size="tiny" text type="error" @click="removeTtsInputParam(idx)"><template #icon><n-icon><CloseOutline /></n-icon></template></n-button>
              </div>
            </div>
            <div class="mb-3">
              <div class="flex items-center justify-between mb-2">
                <label class="text-sm font-medium text-gray-700 dark:text-gray-300">输出参数</label>
                <n-button size="tiny" quaternary @click="addTtsOutputParam">
                  <template #icon><n-icon><AddOutline /></n-icon></template>
                </n-button>
              </div>
              <div v-if="!nodeData.outputParams || nodeData.outputParams.length === 0" class="text-gray-400 text-xs text-center py-2 border border-dashed rounded">
                默认: audioUrl, fileName, output
              </div>
              <div v-for="(param, idx) in (nodeData.outputParams || [])" :key="idx" class="flex items-center gap-2 mb-2">
                <n-input v-model:value="param.name" placeholder="参数名" size="small" style="width:100px" />
                <n-input v-model:value="param.value" placeholder="引用字段" size="small" style="flex:1" />
                <n-button size="tiny" text type="error" @click="removeTtsOutputParam(idx)"><template #icon><n-icon><CloseOutline /></n-icon></template></n-button>
              </div>
            </div>
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">音色</label>
              <n-select v-model:value="nodeData.voice" :options="ttsVoiceOptions" class="mt-1" placeholder="选择音色" />
            </div>
            <div class="mt-3">
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">语言</label>
              <n-select v-model:value="nodeData.languageType" :options="[{ label: 'Auto', value: 'Auto' }]" class="mt-1" />
            </div>
            <div class="mt-3">
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">API Key</label>
              <n-input v-model:value="nodeData.ttsApiKey" type="password" placeholder="阿里百炼 API Key" show-password-on="click" class="mt-1" />
            </div>
            <div class="mt-3">
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">模型</label>
              <n-input v-model:value="nodeData.ttsModel" placeholder="如 qwen3-tts-flash" class="mt-1" />
            </div>
          </template>

          <!-- 知识库检索配置 -->
          <template v-if="selectedNode.type === 'tool_search'">
            <div class="grid grid-cols-2 gap-3">
              <div>
                <label class="text-sm font-medium text-gray-600 dark:text-gray-300">返回数量</label>
                <n-input-number v-model:value="nodeData.topK" :min="1" :max="20" class="mt-1 w-full" />
              </div>
              <div>
                <label class="text-sm font-medium text-gray-600 dark:text-gray-300">相似度阈值</label>
                <n-input-number v-model:value="nodeData.scoreThreshold" :min="0" :max="1" :step="0.1" class="mt-1 w-full" />
              </div>
            </div>
          </template>

          <!-- 记忆节点配置 -->
          <template v-if="selectedNode.type === 'memory'">
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">记忆类型</label>
              <n-select v-model:value="nodeData.memoryType" :options="memoryTypeOptions" class="mt-1" />
            </div>
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">操作类型</label>
              <n-select v-model:value="nodeData.action" :options="memoryActionOptions" class="mt-1" />
            </div>
          </template>

          <!-- 条件分支配置：支持安全表达式、branches 与兼容关键词路由 -->
          <template v-if="selectedNode.type === 'condition'">
            <n-alert type="info" :title="t('workflow.editor.conditionExpressionTitle')">
              {{ t('workflow.editor.conditionExpressionHint') }}
            </n-alert>
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">
                {{ t('workflow.editor.conditionExpressionLabel') }}
              </label>
              <n-input
                :value="nodeData.condition ?? ''"
                type="textarea"
                data-testid="condition-expression-input"
                :placeholder="t('workflow.editor.conditionExpressionPlaceholder')"
                :autosize="{ minRows: 2, maxRows: 5 }"
                class="mt-1 font-mono"
                @update:value="(val: string) => { nodeData.condition = val }"
              />
            </div>
            <div class="p-2 bg-cyan-50 dark:bg-cyan-900/20 rounded text-xs mt-3">
              {{ t('workflow.editor.conditionBranchesHint') }}
            </div>
          </template>
          <!-- 路由节点：引擎读 routes 配置，但编辑器不提供 routes 编辑（隐藏于节点面板） -->
          <template v-else-if="selectedNode.type === 'router'">
            <n-alert type="warning" title="路由节点暂不支持可视化编辑">
              引擎按节点配置中的 <code>routes</code>（keywords + target）路由；当前编辑器不提供
              routes 编辑，建议改用条件节点。已有路由节点仍按保存的 routes 运行。
            </n-alert>
          </template>

          <!-- 批次七十一：HITL 人工审批节点 -->
          <template v-if="selectedNode.type === 'approval'">
            <n-alert type="info" :title="t('workflow.editor.approvalNodeTitle')">
              {{ t('workflow.editor.approvalNodeHint') }}
            </n-alert>
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">
                {{ t('workflow.editor.approvalReasonLabel') }}
              </label>
              <n-input
                v-model:value="nodeData.reason"
                :placeholder="t('workflow.editor.approvalReasonPlaceholder')"
                class="mt-1"
              />
            </div>
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">
                {{ t('workflow.editor.approvalTimeoutLabel') }}
              </label>
              <n-input-number v-model:value="nodeData.timeoutSeconds" :min="1" :max="604800" class="mt-1 w-full" />
            </div>
          </template>

          <!-- 批次七十一：有界循环节点 -->
          <template v-else-if="selectedNode.type === 'loop'">
            <n-alert type="info" :title="t('workflow.editor.loopNodeTitle')">
              {{ t('workflow.editor.loopNodeHint') }}
            </n-alert>
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">
                {{ t('workflow.editor.loopMaxIterationsLabel') }}
              </label>
              <n-input-number v-model:value="nodeData.maxIterations" :min="1" :max="100" class="mt-1 w-full" />
            </div>
          </template>

          <!-- 批次七十一：子流程节点 -->
          <template v-else-if="selectedNode.type === 'subworkflow'">
            <n-alert type="info" :title="t('workflow.editor.subworkflowNodeTitle')">
              {{ t('workflow.editor.subworkflowNodeHint') }}
            </n-alert>
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">
                {{ t('workflow.editor.subworkflowIdLabel') }}
              </label>
              <n-input
                v-model:value="nodeData.workflowId"
                :placeholder="t('workflow.editor.subworkflowIdPlaceholder')"
                class="mt-1"
              />
            </div>
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">
                {{ t('workflow.editor.subworkflowVersionLabel') }}
              </label>
              <n-input
                v-model:value="nodeData.version"
                :placeholder="t('workflow.editor.subworkflowVersionPlaceholder')"
                class="mt-1"
              />
            </div>
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">
                {{ t('workflow.editor.subworkflowInputMappingLabel') }}
              </label>
              <n-input
                v-model:value="subworkflowInputMappingText"
                type="textarea"
                placeholder='{"text": "{{input.text}}"}'
                :autosize="{ minRows: 3, maxRows: 8 }"
                class="mt-1 font-mono"
              />
            </div>
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">
                {{ t('workflow.editor.subworkflowOutputMappingLabel') }}
              </label>
              <n-input
                v-model:value="subworkflowOutputMappingText"
                type="textarea"
                placeholder='{"child_answer": "output"}'
                :autosize="{ minRows: 3, maxRows: 8 }"
                class="mt-1 font-mono"
              />
            </div>
          </template>

          <!-- API调用节点配置 -->
          <template v-if="selectedNode.type === 'api_call'">
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">请求方法</label>
              <n-select v-model:value="nodeData.method" :options="httpMethods" class="mt-1" />
            </div>
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">URL</label>
              <n-input v-model:value="nodeData.url" placeholder="https://api.example.com" class="mt-1" />
            </div>
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">超时时间(秒)</label>
              <n-input-number v-model:value="nodeData.timeout" :min="1" :max="60" class="mt-1 w-full" />
            </div>
          </template>

          <!-- 代码执行节点配置 -->
          <template v-if="selectedNode?.type === 'code'">
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">语言</label>
              <n-select v-model:value="nodeData.language" :options="codeLanguages" disabled class="mt-1" />
              <div class="text-xs text-gray-400 mt-1">引擎仅支持 Python；其他语言选项已移除。</div>
            </div>
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">代码</label>
              <n-input
                v-model:value="nodeData.code"
                type="textarea"
                placeholder="# Python 代码&#10;result = input.get('text', '')"
                :autosize="{ minRows: 6, maxRows: 15 }"
                class="mt-1 font-mono"
              />
            </div>
          </template>

          <!-- 数据转换节点配置 -->
          <template v-if="selectedNode?.type === 'transform'">
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">
                {{ t('workflow.editor.transformInputSourceLabel') }}
              </label>
              <n-input
                :value="nodeData.inputSource ?? 'last'"
                data-testid="transform-input-source"
                :placeholder="t('workflow.editor.transformInputSourcePlaceholder')"
                class="mt-1"
                @update:value="(val: string) => { nodeData.inputSource = val }"
              />
            </div>
            <div>
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">转换类型</label>
              <n-select
                :value="nodeData.transformType || 'json_extract'"
                :options="transformTypes"
                class="mt-1"
                @update:value="(val: string) => { nodeData.transformType = val }"
              />
            </div>
            <div v-if="(nodeData?.transformType || 'json_extract') === 'json_extract'">
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">JSON路径</label>
              <n-input
                :value="nodeData.jsonPath ?? '$'"
                placeholder="$.data.result"
                class="mt-1"
                @update:value="(val: string) => { nodeData.jsonPath = val }"
              />
            </div>
            <template v-if="nodeData?.transformType === 'text_slice'">
              <div>
                <label class="text-sm font-medium text-gray-600 dark:text-gray-300">
                  {{ t('workflow.editor.transformStartIndexLabel') }}
                </label>
                <n-input-number
                  :value="nodeData.startIndex ?? 0"
                  :precision="0"
                  data-testid="transform-start-index"
                  class="mt-1 w-full"
                  @update:value="(val: number | null) => { nodeData.startIndex = val ?? 0 }"
                />
              </div>
              <div>
                <label class="text-sm font-medium text-gray-600 dark:text-gray-300">
                  {{ t('workflow.editor.transformEndIndexLabel') }}
                </label>
                <n-input-number
                  :value="nodeData.endIndex ?? null"
                  :precision="0"
                  data-testid="transform-end-index"
                  :clearable="true"
                  class="mt-1 w-full"
                  @update:value="(val: number | null) => { nodeData.endIndex = val }"
                />
              </div>
            </template>
            <div v-if="nodeData?.transformType === 'regex_extract'">
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">正则表达式</label>
              <n-input
                :value="nodeData.pattern ?? ''"
                placeholder="[0-9]+"
                class="mt-1"
                @update:value="(val: string) => { nodeData.pattern = val }"
              />
            </div>
            <div v-if="nodeData?.transformType === 'template'">
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">
                {{ t('workflow.editor.transformTemplateLabel') }}
              </label>
              <n-input
                :value="nodeData.template ?? ''"
                type="textarea"
                data-testid="transform-template-input"
                :placeholder="t('workflow.editor.transformTemplatePlaceholder')"
                :autosize="{ minRows: 2, maxRows: 5 }"
                class="mt-1 font-mono"
                @update:value="(val: string) => { nodeData.template = val }"
              />
            </div>
            <div v-if="nodeData?.transformType === 'expression'">
              <label class="text-sm font-medium text-gray-600 dark:text-gray-300">
                {{ t('workflow.editor.transformExpressionLabel') }}
              </label>
              <n-input
                :value="nodeData.expression ?? ''"
                type="textarea"
                data-testid="transform-expression-input"
                :placeholder="t('workflow.editor.transformExpressionPlaceholder')"
                :autosize="{ minRows: 2, maxRows: 5 }"
                class="mt-1 font-mono"
                @update:value="(val: string) => { nodeData.expression = val }"
              />
            </div>
          </template>

          <n-divider />

          <n-button type="error" block @click="deleteSelectedNode">
            <template #icon><n-icon><TrashOutline /></n-icon></template>
            删除节点
          </n-button>
        </div>
      </div>
    </div>
    </div>

    <!-- 调试面板抽屉 -->
    <n-drawer v-model:show="showDebugPanel" :width="520" placement="right">
      <n-drawer-content closable>
        <template #header>
          <div class="flex items-center gap-2">
            <n-icon><RocketOutline /></n-icon>
            <span>调试面板</span>
          </div>
        </template>
        <div class="space-y-4">
          <!-- 输入测试 -->
          <n-card title="测试输入" size="small" class="shadow-sm">
            <n-input
              v-model:value="testInput"
              type="textarea"
              placeholder="请输入测试文本..."
              :autosize="{ minRows: 3, maxRows: 6 }"
              :disabled="executing"
            />
            <div class="flex gap-2 mt-3">
              <n-button
                type="primary"
                class="flex-1"
                @click="executeWorkflow"
                :loading="executing"
              >
                <template #icon><n-icon><PlayOutline /></n-icon></template>
                {{ executing ? '执行中...' : '开始执行' }}
              </n-button>
              <n-button @click="workflowStore.resetExecution()" :disabled="executing">
                重置
              </n-button>
            </div>
          </n-card>

          <!-- 批次七十一：HITL 暂停（审批原因 + 继续/拒绝） -->
          <n-card
            v-if="pausedExecution"
            :title="t('workflow.editor.approvalRequired')"
            size="small"
            class="shadow-sm"
            data-testid="workflow-approval-card"
          >
            <div class="space-y-3">
              <div class="text-sm">
                <span class="text-gray-500">{{ t('workflow.editor.approvalReason') }}: </span>
                <span data-testid="workflow-approval-reason">{{ pausedExecution.reason || '-' }}</span>
              </div>
              <div v-if="pausedExecution.expiresAt" class="text-xs text-gray-500">
                {{ t('workflow.editor.approvalExpires') }}: {{ pausedExecution.expiresAt }}
              </div>
              <div class="flex gap-2">
                <n-button
                  type="primary"
                  data-testid="workflow-approval-approve"
                  @click="resumePausedExecution('approve')"
                >
                  {{ t('workflow.editor.continueRun') }}
                </n-button>
                <n-button
                  type="error"
                  tertiary
                  data-testid="workflow-approval-reject"
                  @click="resumePausedExecution('reject', t('workflow.editor.defaultRejectReason'))"
                >
                  {{ t('workflow.editor.rejectRun') }}
                </n-button>
              </div>
            </div>
          </n-card>

          <!-- 执行状态 -->
          <n-card v-if="executing || executionResults.length > 0 || pausedExecution" title="执行状态" size="small" class="shadow-sm">
            <div class="space-y-3">
              <div class="flex items-center justify-between">
                <span class="text-sm">进度</span>
                <n-progress
                  type="line"
                  :percentage="executionProgress"
                  :status="executionStatus === 'failed' ? 'error' : executionStatus === 'success' ? 'success' : executionStatus === 'paused' ? 'warning' : 'default'"
                  :show-indicator="false"
                  class="w-32"
                />
              </div>
              <div class="flex items-center justify-between text-sm text-gray-500">
                <span>已完成: {{ completedNodes }} / {{ executionResults.length }} 节点</span>
                <n-tag :type="executionStatus === 'success' ? 'success' : executionStatus === 'failed' ? 'error' : executionStatus === 'paused' ? 'warning' : 'info'" size="small">
                  {{ statusText }}
                </n-tag>
              </div>
            </div>
          </n-card>

          <!-- 节点执行结果 -->
          <n-card v-if="executionResults.length > 0" title="节点执行结果" size="small" class="shadow-sm">
            <n-collapse>
              <n-collapse-item
                v-for="result in executionResults"
                :key="result.nodeId"
                :name="result.nodeId"
              >
                <template #header>
                  <div class="flex items-center justify-between w-full pr-4">
                    <span class="flex items-center gap-2">
                      <n-spin v-if="result.status === 'running'" size="small" />
                      <n-icon v-else-if="result.status === 'completed'" class="text-green-500"><CheckmarkCircleOutline /></n-icon>
                      <n-icon v-else-if="result.status === 'failed'" class="text-red-500"><CloseCircleOutline /></n-icon>
                      <span class="text-sm">{{ getNodeLabel(result.nodeType) }}</span>
                    </span>
                    <n-tag v-if="result.duration" size="small" :type="result.status === 'completed' ? 'success' : result.status === 'failed' ? 'error' : 'info'">
                      {{ result.duration }}ms
                    </n-tag>
                  </div>
                </template>
                <div class="space-y-2 text-xs">
                  <div v-if="result.output">
                    <div class="text-gray-500 mb-1">输出:</div>
                    <pre class="bg-gray-50 dark:bg-gray-800 p-2 rounded overflow-auto max-h-40 text-xs">{{ formatOutput(result.output) }}</pre>
                  </div>
                  <div v-if="result.error" class="text-red-500">
                    错误: {{ result.error }}
                  </div>
                </div>
              </n-collapse-item>
            </n-collapse>
          </n-card>

          <!-- 最终输出 -->
          <n-card v-if="finalOutput" title="最终输出" size="small" class="shadow-sm">
            <n-input
              :value="typeof finalOutput === 'string' ? finalOutput : JSON.stringify(finalOutput, null, 2)"
              type="textarea"
              readonly
              :autosize="{ minRows: 3, maxRows: 10 }"
              class="font-mono"
            />
          </n-card>

          <!-- 执行日志 -->
          <n-card title="执行日志" size="small" class="shadow-sm">
            <div class="max-h-48 overflow-auto">
              <n-timeline>
                <n-timeline-item
                  v-for="(log, index) in executionLogs"
                  :key="index"
                  :type="log.includes('❌') ? 'error' : log.includes('✅') ? 'success' : 'info'"
                >
                  <span class="text-xs font-mono">{{ log }}</span>
                </n-timeline-item>
              </n-timeline>
              <div v-if="executionLogs.length === 0" class="text-gray-400 text-center py-4 text-sm">
                点击"开始执行"运行工作流
              </div>
            </div>
          </n-card>
        </div>
      </n-drawer-content>
    </n-drawer>

    <!-- 加载工作流弹窗 -->
    <n-modal v-model:show="showLoadModal" preset="card" title="加载工作流" :style="{ width: '600px' }">
      <n-list v-if="!loadingWorkflows && workflowList.length > 0" hoverable clickable>
        <n-list-item v-for="wf in workflowList" :key="wf.id" @click="loadWorkflowById(wf.id)">
          <template #prefix>
            <n-tag size="small" :bordered="false" type="info">工作流</n-tag>
          </template>
          <div class="font-medium">{{ wf.name }}</div>
          <template #suffix>
            <span class="text-xs text-gray-500">{{ formatCreatedAt(wf.created_at) }}</span>
          </template>
        </n-list-item>
      </n-list>
      <n-spin v-else-if="loadingWorkflows" class="flex justify-center py-8" />
      <n-empty v-else description="暂无工作流" />
      <template #footer>
        <div class="flex justify-end gap-2">
          <n-button @click="showLoadModal = false">取消</n-button>
          <n-button type="primary" @click="handleCreateNew">新建工作流</n-button>
        </div>
      </template>
    </n-modal>

    <!-- 版本历史 / 发布 / 回滚（批次五十一） -->
    <VersionHistoryModal
      v-model:show="showVersionHistory"
      :versions="versions"
      :total="versionsTotal"
      :loading="versionHistoryLoading"
      :loading-more="versionsLoadingMore"
      :error="versionHistoryError"
      :current-version-number="workflowStore.currentVersionNumber"
      :published-version-number="workflowStore.publishedVersionNumber"
      :can-manage="canManageVersions"
      :action-loading-version="versionActionLoading"
      @refresh="loadVersions"
      @load-more="loadMoreVersions"
      @publish="confirmPublish"
      @rollback="confirmRollback"
      @diff="openVersionDiff"
    />
    <VersionDiffModal
      v-model:show="showVersionDiff"
      :diff="versionDiff"
      :loading="versionDiffLoading"
      :error="versionDiffError"
    />
  </div>
</template>

<script setup lang="ts">
import { useWorkflowEditor } from './composables/useWorkflowEditor'
import PageBreadcrumb from '@/components/common/PageBreadcrumb.vue'
import VersionHistoryModal from './components/VersionHistoryModal.vue'
import VersionDiffModal from './components/VersionDiffModal.vue'
// 画布根组件（4 个）——必须在本文件 import 注册：
// 此前 VueFlow/Background/Controls/MiniMap 只存在于 useWorkflowEditor.ts 的
// 死引用里（未 return、editor.vue 解构不到），模板解析失败 → 整块画布渲染为
// 未解析的原生壳元素（<vueflow>/<background>/…），`.vue-flow__node` 恒 0
// （浏览器复验 W1 实锤；同「九节点」一族，被此前整页崩溃掩盖）。
// 模板 <VueFlow> 的 v-model/事件/插槽全部依赖此处绑定，勿再移走。
import { VueFlow } from '@vue-flow/core'
import { Background } from '@vue-flow/background'
import { Controls } from '@vue-flow/controls'
import { MiniMap } from '@vue-flow/minimap'
import {
  SaveOutline, PlayOutline, TrashOutline, ExpandOutline, SettingsOutline,
  AppsOutline, LocateOutline, CheckmarkCircleOutline, CloseCircleOutline,
  HardwareChipOutline, ChatbubbleEllipsesOutline, SearchOutline, VolumeHighOutline,
  EnterOutline, ExitOutline, GitBranchOutline, CompassOutline, ServerOutline,
  CodeSlashOutline, GlobeOutline, SyncOutline, RocketOutline, FlashOutline,
  FolderOpenOutline, AddOutline, CloseOutline, OptionsOutline, TimeOutline
} from '@vicons/ionicons5'
// VueFlow 自定义节点组件（9 个）——必须在本文件 import 注册：
// 此前这 9 个组件只以「未使用 import」的形态躺在 useWorkflowEditor.ts 里，
// 无人注册 → Vue 警告 Failed to resolve component: InputNode/OutputNode/...、
// 画布节点渲染为空壳（C_polish §2.1「九节点 import 断裂」；A_sweep 同警告实锤）。
// 模板 <template #node-xxx> 的作用域组件解析依赖本文件的 script 绑定，勿再移走。
import InputNode from './nodes/InputNode.vue'
import OutputNode from './nodes/OutputNode.vue'
import LLMNode from './nodes/LLMNode.vue'
import ToolNode from './nodes/ToolNode.vue'
import ConditionNode from './nodes/ConditionNode.vue'
import MemoryNode from './nodes/MemoryNode.vue'
import CodeNode from './nodes/CodeNode.vue'
import ApiNode from './nodes/ApiNode.vue'
import TransformNode from './nodes/TransformNode.vue'
import ApprovalNode from './nodes/ApprovalNode.vue'
import LoopNode from './nodes/LoopNode.vue'
import SubworkflowNode from './nodes/SubworkflowNode.vue'
import { parseApiDate } from '@/utils/format'
import {
  NAlert,
  NButton,
  NCard,
  NCollapse,
  NCollapseItem,
  NDivider,
  NDrawer,
  NDrawerContent,
  NEmpty,
  NIcon,
  NInput,
  NInputNumber,
  NList,
  NListItem,
  NModal,
  NProgress,
  NSelect,
  NSpin,
  NTag,
  NTimeline,
  NTimelineItem,
  NTooltip
} from 'naive-ui'

function formatCreatedAt(value?: string | null): string {
  const d = parseApiDate(value)
  return d ? d.toLocaleString() : ''
}

const {
  NODE_ICON_MAP,
  getNodeIconComponent,
  route,
  router,
  message,
  t,
  workflowStore,
  doFitView,
  defaultEdgeOptions,
  nodeDefinitions,
  nodeDefsLoaded,
  nodeDefsByCategory,
  CATEGORY_LABELS,
  CATEGORY_ICONS,
  FALLBACK_NODES,
  llmNodes,
  toolNodes,
  ioNodes,
  logicNodes,
  dataNodes,
  hasDynamicDefs,
  openaiModels,
  deepseekModels,
  qwenModels,
  memoryTypeOptions,
  memoryActionOptions,
  httpMethods,
  codeLanguages,
  transformTypes,
  saving,
  saveStatus,
  saveStatusText,
  saveRetryText,
  saveStatusHint,
  showVersionHistory,
  versionHistoryLoading,
  versionHistoryError,
  versions,
  versionsTotal,
  versionsLoadingMore,
  versionActionLoading,
  showVersionDiff,
  versionDiffLoading,
  versionDiffError,
  versionDiff,
  canManageVersions,
  publishCurrentDisabled,
  loadVersions,
  loadMoreVersions,
  openVersionHistory,
  publishVersion,
  confirmPublish,
  confirmPublishCurrent,
  confirmRollback,
  openVersionDiff,
  isNarrow,
  propertyPanelOpen,
  togglePropertyPanel,
  closePropertyPanel,
  executing,
  executingNodeId,
  showDebugPanel,
  showLoadModal,
  workflowList,
  loadingWorkflows,
  testInput,
  vueFlowRef,
  engineType,
  engineTypeOptions,
  autoSaveTimer,
  nodes,
  edges,
  selectedNodeId,
  selectedNode,
  nodeData,
  subworkflowInputMappingText,
  subworkflowOutputMappingText,
  executionResults,
  executionLogs,
  finalOutput,
  pausedExecution,
  executionStatus,
  executionProgress,
  completedNodes,
  statusText,
  nodeColor,
  loadTemplate,
  getNodeLabel,
  formatOutput,
  getReferenceableParams,
  getNodeOutputFields,
  validateTemplateParams,
  onDragStart,
  onDrop,
  addNodeFromLibrary,
  onNodeClick,
  onEdgeClick,
  onConnect,
  updateEdgeLabel,
  updateEdgeType,
  selectedEdge,
  addInputParam,
  removeInputParam,
  addOutputParam,
  removeOutputParam,
  addTtsInputParam,
  removeTtsInputParam,
  addTtsOutputParam,
  removeTtsOutputParam,
  ttsVoiceOptions,
  deleteSelectedNode,
  clearCanvas,
  fitView,
  saveWorkflow,
  retrySave,
  autoSave,
  openDebugPanel,
  executeWorkflow,
  resumePausedExecution,
  openLoadModal,
  loadWorkflowById,
  handleCreateNew,
  loadNodeDefinitions,
} = useWorkflowEditor()
</script>

<style scoped>
:deep(.vue-flow__node) {
  border-radius: 12px;
}
:deep(.vue-flow__edge-path) {
  stroke-width: 2;
}
:deep(.vue-flow__edge.animated path) {
  stroke-dasharray: 5;
  animation: dashdraw 0.5s linear infinite;
}
@keyframes dashdraw {
  from { stroke-dashoffset: 10; }
}
:deep(.vue-flow__minimap) {
  background-color: #f3f4f6;
  border-radius: 8px;
}
</style>
