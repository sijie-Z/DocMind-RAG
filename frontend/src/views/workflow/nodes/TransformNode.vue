<template>
  <div
    class="vue-flow__node-transform bg-white dark:bg-gray-800 rounded-lg border-2 border-teal-400 dark:border-teal-500 p-3 min-w-[150px] transition-all"
    data-testid="workflow-node"
    :class="{ 'ring-2 ring-teal-400 ring-opacity-50 animate-pulse': executing, 'ring-2 ring-teal-300': selected }"
  >
    <div class="flex items-center gap-2 mb-2">
      <div class="w-8 h-8 rounded-lg bg-teal-100 dark:bg-teal-900/30 flex items-center justify-center">
        <n-icon size="16" class="text-teal-500"><SwapHorizontalOutline /></n-icon>
      </div>
      <span class="font-medium text-gray-800 dark:text-gray-100">
        {{ (data?.label as string) || t('workflow.editor.transformNodeTitle') }}
      </span>
      <n-spin v-if="executing" size="small" class="ml-auto" />
    </div>
    <div class="text-xs text-gray-500 dark:text-gray-400 truncate">
      {{ transformLabel }}
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { NIcon, NSpin } from 'naive-ui'
import { SwapHorizontalOutline } from '@vicons/ionicons5'

const props = defineProps<{ data?: Record<string, unknown>; selected?: boolean; executing?: boolean }>()
const { t } = useI18n()

const KNOWN_LABELS: Record<string, string> = {
  json_extract: 'workflow.editor.transformTypes.json_extract',
  text_slice: 'workflow.editor.transformTypes.text_slice',
  regex_extract: 'workflow.editor.transformTypes.regex_extract',
  template: 'workflow.editor.transformTypes.template',
  expression: 'workflow.editor.transformTypes.expression',
}

const transformLabel = computed(() => {
  const mode = (props.data?.transformType as string) || 'json_extract'
  const key = KNOWN_LABELS[mode]
  return key ? t(key) : mode
})
</script>