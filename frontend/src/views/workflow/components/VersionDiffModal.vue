<template>
  <n-modal
    :show="show"
    preset="card"
    :title="title"
    :style="{ width: '720px' }"
    @update:show="(value: boolean) => emit('update:show', value)"
  >
    <n-spin :show="loading">
      <n-empty v-if="error" :description="t('workflow.versions.diffLoadFailed')" />
      <n-empty v-else-if="!diff" :description="t('workflow.versions.diffEmpty')" />
      <div v-else data-testid="workflow-version-diff">
        <n-empty v-if="isEmpty" :description="t('workflow.versions.diffEmpty')" />
        <template v-else>
          <div class="flex flex-wrap gap-2 text-xs">
            <n-tag size="small" :bordered="false" type="info">
              {{ t('workflow.versions.diffNodesAdded') }}: {{ diff.summary.nodes_added }}
            </n-tag>
            <n-tag size="small" :bordered="false" type="error">
              {{ t('workflow.versions.diffNodesRemoved') }}: {{ diff.summary.nodes_removed }}
            </n-tag>
            <n-tag size="small" :bordered="false" type="warning">
              {{ t('workflow.versions.diffNodesModified') }}: {{ diff.summary.nodes_modified }}
            </n-tag>
            <n-tag size="small" :bordered="false" type="info">
              {{ t('workflow.versions.diffEdgesAdded') }}: {{ diff.summary.edges_added }}
            </n-tag>
            <n-tag size="small" :bordered="false" type="error">
              {{ t('workflow.versions.diffEdgesRemoved') }}: {{ diff.summary.edges_removed }}
            </n-tag>
            <n-tag size="small" :bordered="false" type="warning">
              {{ t('workflow.versions.diffEdgesModified') }}: {{ diff.summary.edges_modified }}
            </n-tag>
          </div>

          <p v-if="diff.name_changed" class="mt-2 text-xs text-gray-500">
            {{ t('workflow.versions.nameChanged') }}
          </p>
          <p v-if="diff.description_changed" class="mt-1 text-xs text-gray-500">
            {{ t('workflow.versions.descriptionChanged') }}
          </p>

          <section v-if="diff.config.changed.length" class="mt-3" data-testid="workflow-diff-config">
            <h4 class="mb-1 text-sm font-medium">{{ t('workflow.versions.diffConfig') }}</h4>
            <ul class="text-xs text-gray-600 dark:text-gray-300">
              <li
                v-for="change in diff.config.changed"
                :key="change.field"
                class="font-mono break-all"
              >
                {{ change.field }}: {{ formatConfigValue(change.before) }} →
                {{ formatConfigValue(change.after) }}
              </li>
            </ul>
          </section>

          <div class="mt-4 grid gap-4 sm:grid-cols-2">
            <section>
              <h4 class="mb-1 text-sm font-medium">{{ t('workflow.versions.diffNodes') }}</h4>
              <template v-if="diff.nodes.added.length">
                <div class="text-xs font-medium text-blue-600">{{ t('workflow.versions.diffAdded') }}</div>
                <p class="font-mono text-xs text-gray-600 dark:text-gray-300 break-all">
                  {{ diff.nodes.added.map(item => item.id).join(', ') }}
                </p>
              </template>
              <template v-if="diff.nodes.removed.length">
                <div class="mt-2 text-xs font-medium text-red-600">{{ t('workflow.versions.diffRemoved') }}</div>
                <p class="font-mono text-xs text-gray-600 dark:text-gray-300 break-all">
                  {{ diff.nodes.removed.map(item => item.id).join(', ') }}
                </p>
              </template>
              <template v-if="diff.nodes.modified.length">
                <div class="mt-2 text-xs font-medium text-amber-600">{{ t('workflow.versions.diffModified') }}</div>
                <ul class="text-xs text-gray-600 dark:text-gray-300">
                  <li v-for="item in diff.nodes.modified" :key="item.id" class="font-mono break-all">
                    {{ item.id }}
                    <span v-if="item.fields?.length" class="text-gray-400">
                      ({{ t('workflow.versions.diffFields') }}: {{ item.fields.join(', ') }})
                    </span>
                    <span v-if="item.data_keys?.length" class="text-gray-400">
                      · {{ item.data_keys.join(', ') }}
                    </span>
                  </li>
                </ul>
              </template>
            </section>

            <section>
              <h4 class="mb-1 text-sm font-medium">{{ t('workflow.versions.diffEdges') }}</h4>
              <template v-if="diff.edges.added.length">
                <div class="text-xs font-medium text-blue-600">{{ t('workflow.versions.diffAdded') }}</div>
                <p class="font-mono text-xs text-gray-600 dark:text-gray-300 break-all">
                  {{ diff.edges.added.map(item => item.id).join(', ') }}
                </p>
              </template>
              <template v-if="diff.edges.removed.length">
                <div class="mt-2 text-xs font-medium text-red-600">{{ t('workflow.versions.diffRemoved') }}</div>
                <p class="font-mono text-xs text-gray-600 dark:text-gray-300 break-all">
                  {{ diff.edges.removed.map(item => item.id).join(', ') }}
                </p>
              </template>
              <template v-if="diff.edges.modified.length">
                <div class="mt-2 text-xs font-medium text-amber-600">{{ t('workflow.versions.diffModified') }}</div>
                <ul class="text-xs text-gray-600 dark:text-gray-300">
                  <li v-for="item in diff.edges.modified" :key="item.id" class="font-mono break-all">
                    {{ item.id }}
                    <span v-if="item.fields?.length" class="text-gray-400">
                      ({{ t('workflow.versions.diffFields') }}: {{ item.fields.join(', ') }})
                    </span>
                  </li>
                </ul>
              </template>
            </section>
          </div>

          <p v-if="diff.truncated" class="mt-3 text-xs text-amber-600">
            {{ t('workflow.versions.diffTruncated', { limit: diffLimit }) }}
          </p>
        </template>
      </div>
    </n-spin>
    <template #footer>
      <div class="flex justify-end">
        <n-button size="small" type="primary" @click="emit('update:show', false)">
          {{ t('common.close') }}
        </n-button>
      </div>
    </template>
  </n-modal>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { NButton, NEmpty, NModal, NSpin, NTag } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import type { WorkflowVersionDiff } from '@/api/workflow'

const props = defineProps<{
  show: boolean
  diff: WorkflowVersionDiff | null
  loading: boolean
  error: boolean
}>()

const emit = defineEmits<{
  (event: 'update:show', value: boolean): void
}>()

const { t } = useI18n()

// 后端单类列表上限（workflow_version_service.MAX_DIFF_ITEMS）。
const diffLimit = 100

const title = computed(() =>
  props.diff
    ? t('workflow.versions.diffTitle', {
        from: props.diff.from.version_number,
        to: props.diff.to.version_number,
      })
    : t('workflow.versions.diffTitleShort'),
)

const isEmpty = computed(() => {
  if (!props.diff) return true
  const summary = props.diff.summary
  return (
    summary.nodes_added === 0 &&
    summary.nodes_removed === 0 &&
    summary.nodes_modified === 0 &&
    summary.edges_added === 0 &&
    summary.edges_removed === 0 &&
    summary.edges_modified === 0 &&
    summary.config_changed === 0 &&
    !props.diff.name_changed &&
    !props.diff.description_changed
  )
})

function formatConfigValue(value: unknown): string {
  if (value === null || value === undefined) return '—'
  if (Array.isArray(value)) return value.length ? value.join(', ') : '[]'
  return String(value)
}
</script>
