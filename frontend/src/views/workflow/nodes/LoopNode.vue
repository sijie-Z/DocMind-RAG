<template>
  <div
    class="vue-flow__node-loop bg-white dark:bg-gray-800 rounded-lg border-2 border-sky-400 dark:border-sky-500 p-3 min-w-[150px] transition-all"
    data-testid="workflow-node"
    :class="{ 'ring-2 ring-sky-400 ring-opacity-50 animate-pulse': executing, 'ring-2 ring-sky-300': selected }"
  >
    <div class="flex items-center gap-2 mb-2">
      <div class="w-8 h-8 rounded-lg bg-sky-100 dark:bg-sky-900/30 flex items-center justify-center">
        <n-icon size="16" class="text-sky-600"><RepeatOutline /></n-icon>
      </div>
      <span class="font-medium text-gray-800 dark:text-gray-100">
        {{ (data?.label as string) || t('workflow.editor.loopNodeTitle') }}
      </span>
      <n-spin v-if="executing" size="small" class="ml-auto" />
    </div>
    <div class="text-xs text-gray-500 dark:text-gray-400 truncate">
      {{ t('workflow.editor.loopMaxIterationsLabel') }}: {{ data?.maxIterations ?? data?.max_iterations ?? 3 }}
    </div>
  </div>
</template>

<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import { NIcon, NSpin } from 'naive-ui'
import { RepeatOutline } from '@vicons/ionicons5'

defineProps<{ data?: Record<string, unknown>; selected?: boolean; executing?: boolean }>()
const { t } = useI18n()
</script>
