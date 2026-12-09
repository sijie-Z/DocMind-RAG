<template>
  <n-modal
    :show="show"
    preset="card"
    :title="t('workflow.versions.title')"
    :style="{ width: '760px' }"
    @update:show="(value: boolean) => emit('update:show', value)"
  >
    <n-spin :show="loading">
      <n-empty v-if="error" :description="t('workflow.versions.loadFailed')">
        <template #extra>
          <n-button size="small" @click="emit('refresh')">{{ t('workflow.versions.retry') }}</n-button>
        </template>
      </n-empty>
      <n-empty v-else-if="versions.length === 0" :description="t('workflow.versions.empty')">
        <template #extra>
          <span class="text-xs text-gray-500">{{ t('workflow.versions.emptyDesc') }}</span>
        </template>
      </n-empty>
      <n-list v-else hoverable>
        <n-list-item v-for="version in versions" :key="version.id">          <div class="flex flex-wrap items-center gap-2">
            <span class="font-medium text-gray-800 dark:text-gray-100">
              {{ t('workflow.versions.versionLabel', { version: version.version_number }) }}
            </span>
            <n-tag v-if="version.is_current" size="small" :bordered="false" type="info">
              {{ t('workflow.versions.current') }}
            </n-tag>
            <n-tag v-if="version.is_published" size="small" :bordered="false" type="success">
              {{ t('workflow.versions.published') }}
            </n-tag>
            <span class="text-xs text-gray-500">
              {{ formatVersionTime(version.created_at) }}
            </span>
          </div>
          <div class="mt-1 text-xs text-gray-500 truncate">{{ version.name }}</div>
          <template #suffix>
            <div class="flex flex-wrap items-center justify-end gap-1">
              <n-button
                size="tiny"
                quaternary
                :data-testid="`workflow-version-diff-${version.version_number}`"
                @click="emit('diff', version.version_number)"
              >
                {{ t('workflow.versions.viewDiff') }}
              </n-button>
              <n-button
                v-if="canManage && !version.is_published"
                size="tiny"
                type="primary"
                quaternary
                :loading="actionLoadingVersion === version.version_number"
                :data-testid="`workflow-version-publish-${version.version_number}`"
                @click="emit('publish', version.version_number)"
              >
                {{ t('workflow.versions.publish') }}
              </n-button>
              <n-button
                v-if="canManage && !version.is_current"
                size="tiny"
                quaternary
                :loading="actionLoadingVersion === version.version_number"
                :data-testid="`workflow-version-rollback-${version.version_number}`"
                @click="emit('rollback', version.version_number)"
              >
                {{ t('workflow.versions.rollback') }}
              </n-button>
            </div>
          </template>
        </n-list-item>
      </n-list>
      <div v-if="versions.length < total" class="mt-3 flex justify-center">
        <n-button
          size="small"
          quaternary
          :loading="loadingMore"
          data-testid="workflow-version-load-more"
          @click="emit('load-more')"
        >
          {{ t('workflow.versions.loadMore') }}
        </n-button>
      </div>
    </n-spin>
    <template #footer>
      <div class="flex items-center justify-between gap-2">
        <span class="text-xs text-gray-500">
          {{ t('workflow.versions.showingCount', { shown: versions.length, total }) }}
        </span>
        <span class="text-xs text-gray-500">
          {{
            publishedVersionNumber
              ? t('workflow.versions.publishedHint', { version: publishedVersionNumber })
              : t('workflow.versions.neverPublished')
          }}
        </span>
        <div class="flex gap-2">
          <n-button size="small" @click="emit('refresh')">{{ t('workflow.versions.retry') }}</n-button>
          <n-button size="small" type="primary" @click="emit('update:show', false)">
            {{ t('common.close') }}
          </n-button>
        </div>
      </div>
    </template>
  </n-modal>
</template>

<script setup lang="ts">
import { NButton, NEmpty, NList, NListItem, NModal, NSpin, NTag } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import { parseApiDate } from '@/utils/format'
import type { WorkflowVersionSummary } from '@/api/workflow'

defineProps<{
  show: boolean
  versions: WorkflowVersionSummary[]
  total: number
  loading: boolean
  loadingMore: boolean
  error: boolean
  currentVersionNumber: number | null
  publishedVersionNumber: number | null
  canManage: boolean
  actionLoadingVersion: number | null
}>()

const emit = defineEmits<{
  (event: 'update:show', value: boolean): void
  (event: 'refresh'): void
  (event: 'load-more'): void
  (event: 'publish', versionNumber: number): void
  (event: 'rollback', versionNumber: number): void
  (event: 'diff', versionNumber: number): void
}>()

const { t } = useI18n()

function formatVersionTime(value?: string | null): string {
  const date = parseApiDate(value)
  return date ? date.toLocaleString() : '-'
}
</script>
