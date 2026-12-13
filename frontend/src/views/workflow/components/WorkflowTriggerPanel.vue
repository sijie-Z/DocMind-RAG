<template>
  <div class="space-y-4" data-testid="workflow-trigger-panel">
    <div class="flex flex-wrap items-start justify-between gap-2">
      <div class="min-w-0">
        <p class="text-sm text-gray-500 dark:text-gray-400">{{ t('workflow.triggers.subtitle') }}</p>
        <p v-if="workflowName" class="mt-1 truncate text-xs text-gray-400">{{ workflowName }}</p>
      </div>
      <div class="flex flex-wrap gap-2">
        <n-button
          size="small"
          :loading="creatingWebhook"
          data-testid="trigger-create-webhook"
          @click="createWebhook"
        >
          <template #icon><n-icon><LinkOutline /></n-icon></template>
          {{ t('workflow.triggers.createWebhook') }}
        </n-button>
        <n-button
          size="small"
          type="primary"
          data-testid="trigger-create-schedule"
          @click="openScheduleCreate"
        >
          <template #icon><n-icon><AddOutline /></n-icon></template>
          {{ t('workflow.triggers.createSchedule') }}
        </n-button>
        <n-button
          size="small"
          quaternary
          :loading="loading"
          :disabled="loading"
          :aria-label="t('workflow.triggers.refresh')"
          :title="t('workflow.triggers.refresh')"
          data-testid="trigger-refresh"
          @click="load"
        >
          <template #icon><n-icon><RefreshOutline /></n-icon></template>
        </n-button>
      </div>
    </div>

    <n-alert
      v-if="oneTime"
      type="warning"
      closable
      data-testid="trigger-one-time"
      @close="oneTime = null"
    >
      <template #header>{{ t('workflow.triggers.oneTime.title') }}</template>
      <p class="text-xs">{{ t('workflow.triggers.oneTime.warning') }}</p>
      <div class="mt-2 space-y-1 break-all font-mono text-xs">
        <div>
          <span class="text-gray-500">{{ t('workflow.triggers.oneTime.url') }}: </span>
          <span data-testid="trigger-one-time-url">{{ oneTime.url }}</span>
        </div>
        <div>
          <span class="text-gray-500">{{ t('workflow.triggers.oneTime.token') }}: </span>
          <span data-testid="trigger-one-time-token">{{ oneTime.token }}</span>
        </div>
        <div>
          <span class="text-gray-500">{{ t('workflow.triggers.oneTime.secret') }}: </span>
          <span data-testid="trigger-one-time-secret">{{ oneTime.secret }}</span>
        </div>
      </div>
      <n-button size="tiny" class="mt-2" data-testid="trigger-one-time-copy" @click="copyCredentials">
        <template #icon><n-icon><CopyOutline /></n-icon></template>
        {{ t('workflow.triggers.oneTime.copyAll') }}
      </n-button>
    </n-alert>

    <n-spin :show="loading">
      <n-result
        v-if="loadError"
        status="error"
        :title="t('workflow.triggers.loadFailed')"
        :description="loadErrorMsg"
        data-testid="trigger-load-error"
      >
        <template #footer>
          <n-button type="primary" data-testid="trigger-retry" @click="load">
            {{ t('workflow.triggers.retry') }}
          </n-button>
        </template>
      </n-result>

      <n-empty
        v-else-if="!loading && triggers.length === 0"
        :description="t('workflow.triggers.empty')"
        data-testid="trigger-empty"
      >
        <template #extra>
          <span class="text-xs text-gray-500">{{ t('workflow.triggers.emptyDesc') }}</span>
        </template>
      </n-empty>

      <div v-else-if="triggers.length" class="space-y-3" data-testid="trigger-list">
        <div
          v-for="item in triggers"
          :key="item.id"
          class="rounded-xl border border-gray-200 dark:border-gray-700 p-4"
          data-testid="trigger-card"
          :data-trigger-id="item.id"
        >
          <div class="flex items-start justify-between gap-3">
            <div class="min-w-0 flex-1">
              <div class="flex flex-wrap items-center gap-2">
                <n-tag size="small" :type="item.type === 'schedule' ? 'info' : 'warning'">
                  {{
                    item.type === 'schedule'
                      ? t('workflow.triggers.types.schedule')
                      : t('workflow.triggers.types.webhook')
                  }}
                </n-tag>
                <span class="text-xs text-gray-400">#{{ item.id }}</span>
                <n-tag
                  v-if="lastStatusFor(item)"
                  size="small"
                  :type="statusTagType(lastStatusFor(item) || '')"
                  data-testid="trigger-last-status"
                >
                  {{ t(`workflow.triggers.status.${lastStatusFor(item)}`) }}
                </n-tag>
              </div>

              <div class="mt-2 space-y-1 text-sm text-gray-700 dark:text-gray-300">
                <div v-if="item.type === 'schedule'" class="flex flex-wrap gap-x-4 gap-y-1">
                  <span>
                    {{ t('workflow.triggers.cronLabel') }}:
                    <code class="font-mono">{{ item.cron }}</code>
                  </span>
                  <span>{{ t('workflow.triggers.timezoneLabel') }}: {{ item.timezone }}</span>
                </div>
                <div v-else class="flex flex-wrap gap-x-4 gap-y-1">
                  <span>
                    {{ t('workflow.triggers.tokenHintLabel') }}:
                    <code class="font-mono">{{ item.webhook_token_hint || '-' }}</code>
                  </span>
                  <span v-if="item.has_webhook_secret">{{ t('workflow.triggers.secretConfigured') }}</span>
                </div>

                <div class="flex flex-wrap gap-x-4 gap-y-1 text-xs text-gray-500">
                  <span>
                    {{ t('workflow.triggers.versionLabel') }}:
                    {{
                      item.version_number != null
                        ? t('workflow.triggers.versionBound', { version: item.version_number })
                        : t('workflow.triggers.versionLatest')
                    }}
                  </span>
                  <span>
                    {{ t('workflow.triggers.nextRunLabel') }}:
                    {{
                      item.next_run_at
                        ? formatDateTime(item.next_run_at, locale)
                        : t('workflow.triggers.noNextRun')
                    }}
                  </span>
                  <span>
                    {{ t('workflow.triggers.lastRunLabel') }}:
                    {{
                      item.last_run_at
                        ? formatDateTime(item.last_run_at, locale)
                        : t('workflow.triggers.neverRun')
                    }}
                  </span>
                </div>
              </div>
            </div>

            <n-switch
              :value="item.enabled"
              :disabled="pendingIds.has(item.id)"
              :aria-label="t('workflow.triggers.form.enabled')"
              :data-testid="`trigger-toggle-${item.id}`"
              @update:value="(value: boolean) => setEnabled(item, value)"
            />
          </div>

          <div class="mt-3 flex flex-wrap gap-2">
            <n-button
              v-if="item.type === 'schedule'"
              size="tiny"
              :data-testid="`trigger-edit-${item.id}`"
              @click="openScheduleEdit(item)"
            >
              {{ t('workflow.triggers.actions.edit') }}
            </n-button>
            <n-button
              v-if="item.type === 'webhook'"
              size="tiny"
              :data-testid="`trigger-edit-${item.id}`"
              @click="openWebhookEdit(item)"
            >
              {{ t('workflow.triggers.actions.editWebhook') }}
            </n-button>
            <n-button
              v-if="item.type === 'webhook'"
              size="tiny"
              :data-testid="`trigger-rotate-${item.id}`"
              @click="confirmRotate(item)"
            >
              {{ t('workflow.triggers.actions.rotate') }}
            </n-button>
            <n-button
              size="tiny"
              :data-testid="`trigger-test-${item.id}`"
              @click="openTestModal(item)"
            >
              {{ t('workflow.triggers.actions.test') }}
            </n-button>
            <n-button
              size="tiny"
              :data-testid="`trigger-history-${item.id}`"
              @click="openHistory(item)"
            >
              {{ t('workflow.triggers.actions.history') }}
            </n-button>
            <n-button
              size="tiny"
              type="error"
              quaternary
              :data-testid="`trigger-delete-${item.id}`"
              @click="confirmDelete(item)"
            >
              {{ t('workflow.triggers.actions.delete') }}
            </n-button>
          </div>
        </div>
      </div>
    </n-spin>

    <n-modal
      v-model:show="showScheduleModal"
      preset="card"
      :title="scheduleModalTitle"
      :style="{ width: '520px' }"
      data-testid="trigger-schedule-modal"
    >
      <div class="space-y-3">
        <div>
          <label class="mb-1 block text-sm">{{ t('workflow.triggers.form.cron') }}</label>
          <n-input
            v-model:value="scheduleForm.cron"
            :placeholder="t('workflow.triggers.form.cronPlaceholder')"
            :input-props="{ 'aria-label': t('workflow.triggers.form.cron') }"
            data-testid="trigger-schedule-cron"
          />
          <p v-if="scheduleErrors.cron" class="mt-1 text-xs text-red-500">
            {{ scheduleErrors.cron }}
          </p>
        </div>
        <div>
          <label class="mb-1 block text-sm">{{ t('workflow.triggers.form.timezone') }}</label>
          <n-input
            v-model:value="scheduleForm.timezone"
            :placeholder="t('workflow.triggers.form.timezonePlaceholder')"
            :input-props="{ 'aria-label': t('workflow.triggers.form.timezone') }"
            data-testid="trigger-schedule-timezone"
          />
          <p v-if="scheduleErrors.timezone" class="mt-1 text-xs text-red-500">
            {{ scheduleErrors.timezone }}
          </p>
        </div>
        <div>
          <label class="mb-1 block text-sm">{{ t('workflow.triggers.form.scheduleInput') }}</label>
          <n-input
            v-model:value="scheduleForm.mappingText"
            type="textarea"
            :placeholder="t('workflow.triggers.form.scheduleInputPlaceholder')"
            :input-props="{ 'aria-label': t('workflow.triggers.form.scheduleInput') }"
            :autosize="{ minRows: 3, maxRows: 8 }"
            data-testid="trigger-schedule-mapping"
          />
          <p class="mt-1 text-xs text-gray-500">
            {{ t('workflow.triggers.form.scheduleInputHint') }}
          </p>
          <p v-if="scheduleErrors.mapping" class="mt-1 text-xs text-red-500">
            {{ scheduleErrors.mapping }}
          </p>
        </div>
      </div>
      <template #footer>
        <div class="flex justify-end gap-2">
          <n-button @click="showScheduleModal = false">
            {{ t('workflow.triggers.form.cancel') }}
          </n-button>
          <n-button
            type="primary"
            :loading="savingSchedule"
            data-testid="trigger-schedule-save"
            @click="submitSchedule"
          >
            {{
              scheduleEditingId != null
                ? t('workflow.triggers.form.save')
                : t('workflow.triggers.form.create')
            }}
          </n-button>
        </div>
      </template>
    </n-modal>

    <n-modal
      v-model:show="showWebhookModal"
      preset="card"
      :title="t('workflow.triggers.form.editWebhookTitle')"
      :style="{ width: '520px' }"
      data-testid="trigger-webhook-modal"
    >
      <div class="space-y-3">
        <div>
          <label class="mb-1 block text-sm">{{ t('workflow.triggers.form.webhookInputMapping') }}</label>
          <n-input
            v-model:value="webhookForm.mappingText"
            type="textarea"
            :placeholder="t('workflow.triggers.form.webhookInputMappingPlaceholder')"
            :input-props="{ 'aria-label': t('workflow.triggers.form.webhookInputMapping') }"
            :autosize="{ minRows: 3, maxRows: 8 }"
            data-testid="trigger-webhook-mapping"
          />
          <p class="mt-1 text-xs text-gray-500">
            {{ t('workflow.triggers.form.webhookInputMappingHint') }}
          </p>
          <p v-if="webhookErrors.mapping" class="mt-1 text-xs text-red-500">
            {{ webhookErrors.mapping }}
          </p>
        </div>
        <div>
          <label class="mb-1 block text-sm">{{ t('workflow.triggers.form.versionId') }}</label>
          <n-input
            v-model:value="webhookForm.versionId"
            :placeholder="t('workflow.triggers.form.versionIdPlaceholder')"
            :input-props="{ 'aria-label': t('workflow.triggers.form.versionId') }"
            data-testid="trigger-webhook-version"
          />
          <p v-if="webhookErrors.version" class="mt-1 text-xs text-red-500">
            {{ webhookErrors.version }}
          </p>
        </div>
      </div>
      <template #footer>
        <div class="flex justify-end gap-2">
          <n-button @click="showWebhookModal = false">
            {{ t('workflow.triggers.form.cancel') }}
          </n-button>
          <n-button
            type="primary"
            :loading="savingWebhook"
            data-testid="trigger-webhook-save"
            @click="submitWebhook"
          >
            {{ t('workflow.triggers.form.save') }}
          </n-button>
        </div>
      </template>
    </n-modal>

    <n-modal
      v-model:show="showTestModal"
      preset="card"
      :title="t('workflow.triggers.test.title')"
      :style="{ width: '560px' }"
      data-testid="trigger-test-modal"
    >
      <div class="space-y-3">
        <div>
          <label class="mb-1 block text-sm">{{ t('workflow.triggers.test.inputLabel') }}</label>
          <n-input
            v-model:value="testInputText"
            type="textarea"
            :placeholder="t('workflow.triggers.test.inputPlaceholder')"
            :input-props="{ 'aria-label': t('workflow.triggers.test.inputLabel') }"
            :autosize="{ minRows: 4, maxRows: 10 }"
            data-testid="trigger-test-input"
          />
          <p
            v-if="testInputError"
            class="mt-1 text-xs text-red-500"
            data-testid="trigger-test-input-error"
          >
            {{ testInputError }}
          </p>
        </div>

        <div
          v-if="testResult"
          class="space-y-1 rounded-lg border border-gray-200 p-3 text-sm dark:border-gray-700"
          data-testid="trigger-test-result"
        >
          <div class="font-medium">{{ t('workflow.triggers.test.resultTitle') }}</div>
          <div class="flex items-center gap-2">
            <span class="text-gray-500">{{ t('workflow.triggers.test.status') }}:</span>
            <n-tag size="small" :type="statusTagType(testResult.status)">
              {{ t(`workflow.triggers.status.${testResult.status}`) }}
            </n-tag>
          </div>
          <div>
            <span class="text-gray-500">{{ t('workflow.triggers.test.executionId') }}:</span>
            {{ testResult.execution_id ?? '-' }}
          </div>
          <div v-if="testResult.error" class="break-all text-red-500">
            <span class="text-gray-500">{{ t('workflow.triggers.test.error') }}:</span>
            {{ testResult.error }}
          </div>
        </div>
      </div>
      <template #footer>
        <div class="flex justify-end gap-2">
          <n-button @click="showTestModal = false">
            {{ t('workflow.triggers.test.close') }}
          </n-button>
          <n-button
            type="primary"
            :loading="testing"
            data-testid="trigger-test-run"
            @click="submitTestFire"
          >
            {{ testing ? t('workflow.triggers.test.running') : t('workflow.triggers.test.run') }}
          </n-button>
        </div>
      </template>
    </n-modal>

    <n-modal
      v-model:show="showHistoryModal"
      preset="card"
      :title="t('workflow.triggers.history.title')"
      :style="{ width: '860px' }"
      data-testid="trigger-history-modal"
    >
      <n-spin :show="historyLoading">
        <n-result
          v-if="historyError"
          status="error"
          :title="t('workflow.triggers.history.loadFailed')"
          :description="historyErrorMsg"
        >
          <template #footer>
            <n-button size="small" type="primary" data-testid="trigger-history-retry" @click="loadHistory">
              {{ t('workflow.triggers.history.retry') }}
            </n-button>
          </template>
        </n-result>
        <n-empty
          v-else-if="!historyLoading && historyRuns.length === 0"
          :description="t('workflow.triggers.history.empty')"
          data-testid="trigger-history-empty"
        />
        <n-data-table
          v-else
          :columns="historyColumns"
          :data="historyRuns"
          :row-key="(row: WorkflowTriggerRun) => row.id"
          size="small"
          data-testid="trigger-history-table"
        />
      </n-spin>
    </n-modal>
  </div>
</template>

<script setup lang="ts">
import { computed, reactive, ref, watch, h } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  NAlert,
  NButton,
  NDataTable,
  NEmpty,
  NIcon,
  NInput,
  NModal,
  NResult,
  NSpin,
  NSwitch,
  NTag,
  useDialog,
} from 'naive-ui'
import { AddOutline, CopyOutline, LinkOutline, RefreshOutline } from '@vicons/ionicons5'
import { copyToClipboard, formatDateTime } from '@/utils/format'
import { getErrorMessage } from '@/utils/apiError'
import { apiUnwrap } from '@/utils/apiUnwrap'
import { useDedupedMessage } from '@/utils/message'
import {
  createWorkflowTrigger,
  deleteWorkflowTrigger,
  getWorkflowTriggerRuns,
  getWorkflowTriggers,
  rotateWorkflowTrigger,
  testFireWorkflowTrigger,
  updateWorkflowTrigger,
  type TriggerCreateResult,
  type WorkflowTrigger,
  type WorkflowTriggerRun,
  type WorkflowTriggerTestFireResult,
  type WorkflowTriggerWebhookCredentials,
} from '@/api/workflowTrigger'

const props = defineProps<{
  workflowId: number
  workflowName?: string
}>()

const emit = defineEmits<{
  (event: 'changed'): void
}>()

const { t, locale } = useI18n()
const dialog = useDialog()
const message = useDedupedMessage()

const triggers = ref<WorkflowTrigger[]>([])
const loading = ref(false)
const loadError = ref(false)
const loadErrorMsg = ref('')
const pendingIds = ref<Set<number>>(new Set())

const oneTime = ref<WorkflowTriggerWebhookCredentials | null>(null)
const creatingWebhook = ref(false)

const showScheduleModal = ref(false)
const savingSchedule = ref(false)
const scheduleEditingId = ref<number | null>(null)
const scheduleForm = reactive({ cron: '', timezone: 'UTC', mappingText: '' })
const scheduleErrors = reactive({ cron: '', timezone: '', mapping: '' })

const showWebhookModal = ref(false)
const savingWebhook = ref(false)
const webhookTarget = ref<WorkflowTrigger | null>(null)
const webhookForm = reactive({ mappingText: '', versionId: '' })
const webhookErrors = reactive({ mapping: '', version: '' })

const showTestModal = ref(false)
const testing = ref(false)
const testTarget = ref<WorkflowTrigger | null>(null)
const testInputText = ref('{}')
const testInputError = ref('')
const testResult = ref<WorkflowTriggerTestFireResult | null>(null)

const showHistoryModal = ref(false)
const historyLoading = ref(false)
const historyError = ref(false)
const historyErrorMsg = ref('')
const historyTarget = ref<WorkflowTrigger | null>(null)
const historyRuns = ref<WorkflowTriggerRun[]>([])

const scheduleModalTitle = computed(() =>
  scheduleEditingId.value != null
    ? t('workflow.triggers.form.editTitle')
    : t('workflow.triggers.form.createTitle'),
)

const statusTagType = (
  status: string,
): 'default' | 'success' | 'error' | 'warning' | 'info' => {
  if (status === 'success' || status === 'enabled') return 'success'
  if (status === 'failed' || status === 'quota_exceeded' || status === 'auto_disabled') return 'error'
  if (status === 'running') return 'info'
  if (status === 'paused' || status === 'skipped') return 'warning'
  return 'default'
}

/**
 * Backend clears auto_disabled when the trigger is enabled again; while the
 * switch is on, a stale auto_disabled value must not be shown as the state.
 */
const lastStatusFor = (trigger: WorkflowTrigger): string | null => {
  if (trigger.enabled && trigger.last_status === 'auto_disabled') return 'enabled'
  return trigger.last_status
}

const historyColumns = [
  {
    title: () => t('workflow.triggers.history.status'),
    key: 'status',
    render: (row: WorkflowTriggerRun) =>
      h(
        NTag,
        { size: 'small', type: statusTagType(row.status) },
        { default: () => t(`workflow.triggers.status.${row.status}`) },
      ),
  },
  {
    title: () => t('workflow.triggers.history.scheduledFor'),
    key: 'scheduled_for',
    render: (row: WorkflowTriggerRun) => formatDateTime(row.scheduled_for, locale.value),
  },
  { title: () => t('workflow.triggers.history.attempts'), key: 'attempts' },
  {
    title: () => t('workflow.triggers.history.isTest'),
    key: 'is_test',
    render: (row: WorkflowTriggerRun) =>
      row.is_test ? t('workflow.triggers.history.yes') : t('workflow.triggers.history.no'),
  },
  {
    title: () => t('workflow.triggers.history.executionId'),
    key: 'execution_id',
    render: (row: WorkflowTriggerRun) => row.execution_id ?? '-',
  },
  {
    title: () => t('workflow.triggers.history.startedAt'),
    key: 'started_at',
    render: (row: WorkflowTriggerRun) => formatDateTime(row.started_at, locale.value),
  },
  {
    title: () => t('workflow.triggers.history.finishedAt'),
    key: 'finished_at',
    render: (row: WorkflowTriggerRun) => formatDateTime(row.finished_at, locale.value),
  },
  {
    title: () => t('workflow.triggers.history.error'),
    key: 'error',
    render: (row: WorkflowTriggerRun) => row.error || '-',
  },
]

const extractCredentials = (
  data: TriggerCreateResult | null,
): WorkflowTriggerWebhookCredentials | null => {
  if (!data) return null
  if (data.webhook?.url && data.webhook.token && data.webhook.secret) {
    return { url: data.webhook.url, token: data.webhook.token, secret: data.webhook.secret }
  }
  if (data.webhook_url && data.token && data.secret) {
    return { url: data.webhook_url, token: data.token, secret: data.secret }
  }
  return null
}

let loadSeq = 0

const load = async () => {
  const seq = ++loadSeq
  loading.value = true
  try {
    const res = await getWorkflowTriggers(props.workflowId, { silent: true })
    if (seq !== loadSeq) return
    const data = apiUnwrap<{ items?: WorkflowTrigger[] } | null>(res)
    triggers.value = data?.items ?? []
    loadError.value = false
    loadErrorMsg.value = ''
  } catch (error) {
    if (seq !== loadSeq) return
    loadError.value = true
    loadErrorMsg.value = getErrorMessage(error, t('workflow.triggers.loadFailedDesc'))
    triggers.value = []
  } finally {
    if (seq === loadSeq) loading.value = false
  }
}

const setEnabled = async (trigger: WorkflowTrigger, enabled: boolean) => {
  if (pendingIds.value.has(trigger.id)) return
  pendingIds.value.add(trigger.id)
  try {
    await updateWorkflowTrigger(props.workflowId, trigger.id, { enabled }, { silent: true })
    message.success(t('workflow.triggers.updatedToast'))
    await load()
    emit('changed')
  } catch (error) {
    message.error(
      t('workflow.triggers.updateFailedWithReason', {
        reason: getErrorMessage(error, t('common.tryAgain')),
      }),
    )
  } finally {
    pendingIds.value.delete(trigger.id)
  }
}

const copyText = async (text: string) => {
  const ok = await copyToClipboard(text)
  if (ok) {
    message.success(t('workflow.triggers.copySuccess'))
  } else {
    message.error(t('workflow.triggers.copyFailed'))
  }
}

const copyCredentials = async () => {
  if (!oneTime.value) return
  const lines = [
    `${t('workflow.triggers.oneTime.url')}: ${oneTime.value.url}`,
    `${t('workflow.triggers.oneTime.token')}: ${oneTime.value.token}`,
    `${t('workflow.triggers.oneTime.secret')}: ${oneTime.value.secret}`,
  ]
  await copyText(lines.join('\n'))
}

const createWebhook = async () => {
  if (creatingWebhook.value) return
  creatingWebhook.value = true
  try {
    const res = await createWorkflowTrigger(
      props.workflowId,
      { type: 'webhook' },
      { silent: true },
    )
    const data = apiUnwrap<TriggerCreateResult | null>(res)
    const credentials = extractCredentials(data)
    if (!credentials) {
      oneTime.value = null
      message.error(t('workflow.triggers.credentialsMissing'))
    } else {
      oneTime.value = credentials
      message.success(t('workflow.triggers.webhookCreatedToast'))
    }
    await load()
    emit('changed')
  } catch (error) {
    message.error(
      t('workflow.triggers.createFailedWithReason', {
        reason: getErrorMessage(error, t('common.tryAgain')),
      }),
    )
  } finally {
    creatingWebhook.value = false
  }
}

const openScheduleCreate = () => {
  scheduleEditingId.value = null
  scheduleForm.cron = ''
  scheduleForm.timezone = 'UTC'
  scheduleForm.mappingText = ''
  scheduleErrors.cron = ''
  scheduleErrors.timezone = ''
  scheduleErrors.mapping = ''
  showScheduleModal.value = true
}

const openScheduleEdit = (trigger: WorkflowTrigger) => {
  scheduleEditingId.value = trigger.id
  scheduleForm.cron = trigger.cron ?? ''
  scheduleForm.timezone = trigger.timezone || 'UTC'
  scheduleForm.mappingText = trigger.input_mapping
    ? JSON.stringify(trigger.input_mapping, null, 2)
    : ''
  scheduleErrors.cron = ''
  scheduleErrors.timezone = ''
  scheduleErrors.mapping = ''
  showScheduleModal.value = true
}

type MappingParseResult = {
  value: Record<string, string> | null
  errorKey: string | null
}

const parseMapping = (text: string): MappingParseResult => {
  const trimmed = text.trim()
  if (!trimmed) return { value: null, errorKey: null }
  let parsed: unknown
  try {
    parsed = JSON.parse(trimmed)
  } catch {
    return { value: null, errorKey: 'workflow.triggers.validation.mappingInvalidJson' }
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return { value: null, errorKey: 'workflow.triggers.validation.mappingObject' }
  }
  const value: Record<string, string> = {}
  for (const [rawKey, rawValue] of Object.entries(parsed as Record<string, unknown>)) {
    if (typeof rawValue !== 'string' || !rawValue.trim() || !rawKey.trim()) {
      return { value: null, errorKey: 'workflow.triggers.validation.mappingStringValues' }
    }
    value[rawKey.trim()] = rawValue.trim()
  }
  return { value, errorKey: null }
}

const submitSchedule = async () => {
  const cron = scheduleForm.cron.trim()
  const timezone = scheduleForm.timezone.trim()
  scheduleErrors.cron = cron ? '' : t('workflow.triggers.validation.cronRequired')
  scheduleErrors.timezone = timezone ? '' : t('workflow.triggers.validation.timezoneRequired')
  const mapping = parseMapping(scheduleForm.mappingText)
  scheduleErrors.mapping = mapping.errorKey ? t(mapping.errorKey) : ''
  if (scheduleErrors.cron || scheduleErrors.timezone || scheduleErrors.mapping) return

  savingSchedule.value = true
  try {
    if (scheduleEditingId.value != null) {
      await updateWorkflowTrigger(
        props.workflowId,
        scheduleEditingId.value,
        { cron, timezone, input_mapping: mapping.value },
        { silent: true },
      )
      message.success(t('workflow.triggers.updatedToast'))
    } else {
      await createWorkflowTrigger(
        props.workflowId,
        { type: 'schedule', cron, timezone, input_mapping: mapping.value, enabled: true },
        { silent: true },
      )
      message.success(t('workflow.triggers.createdToast'))
    }
    showScheduleModal.value = false
    await load()
    emit('changed')
  } catch (error) {
    message.error(
      t('workflow.triggers.saveFailedWithReason', {
        reason: getErrorMessage(error, t('common.tryAgain')),
      }),
    )
  } finally {
    savingSchedule.value = false
  }
}

const openWebhookEdit = (trigger: WorkflowTrigger) => {
  webhookTarget.value = trigger
  webhookForm.mappingText = trigger.input_mapping
    ? JSON.stringify(trigger.input_mapping, null, 2)
    : ''
  webhookForm.versionId =
    trigger.workflow_version_id != null ? String(trigger.workflow_version_id) : ''
  webhookErrors.mapping = ''
  webhookErrors.version = ''
  showWebhookModal.value = true
}

const submitWebhook = async () => {
  const target = webhookTarget.value
  if (!target) return
  const mapping = parseMapping(webhookForm.mappingText)
  webhookErrors.mapping = mapping.errorKey ? t(mapping.errorKey) : ''
  webhookErrors.version = ''
  const versionText = webhookForm.versionId.trim()
  let versionId: number | null = null
  if (versionText) {
    const parsedVersion = Number(versionText)
    if (!Number.isInteger(parsedVersion) || parsedVersion <= 0) {
      webhookErrors.version = t('workflow.triggers.validation.versionInvalid')
    } else {
      versionId = parsedVersion
    }
  }
  if (webhookErrors.mapping || webhookErrors.version) return

  savingWebhook.value = true
  try {
    await updateWorkflowTrigger(
      props.workflowId,
      target.id,
      { input_mapping: mapping.value, workflow_version_id: versionId },
      { silent: true },
    )
    message.success(t('workflow.triggers.updatedToast'))
    showWebhookModal.value = false
    await load()
    emit('changed')
  } catch (error) {
    message.error(
      t('workflow.triggers.updateFailedWithReason', {
        reason: getErrorMessage(error, t('common.tryAgain')),
      }),
    )
  } finally {
    savingWebhook.value = false
  }
}

const confirmDelete = (trigger: WorkflowTrigger) => {
  dialog.warning({
    title: t('workflow.triggers.confirm.deleteTitle'),
    content: t('workflow.triggers.confirm.deleteContent'),
    positiveText: t('workflow.triggers.confirm.deletePositive'),
    negativeText: t('workflow.triggers.form.cancel'),
    onPositiveClick: async () => {
      try {
        await deleteWorkflowTrigger(props.workflowId, trigger.id, { silent: true })
        message.success(t('workflow.triggers.deletedToast'))
        await load()
        emit('changed')
      } catch (error) {
        message.error(
          t('workflow.triggers.deleteFailedWithReason', {
            reason: getErrorMessage(error, t('common.tryAgain')),
          }),
        )
      }
    },
  })
}

const confirmRotate = (trigger: WorkflowTrigger) => {
  dialog.warning({
    title: t('workflow.triggers.confirm.rotateTitle'),
    content: t('workflow.triggers.confirm.rotateContent'),
    positiveText: t('workflow.triggers.confirm.rotatePositive'),
    negativeText: t('workflow.triggers.form.cancel'),
    onPositiveClick: async () => {
      try {
        const res = await rotateWorkflowTrigger(props.workflowId, trigger.id, { silent: true })
        const data = apiUnwrap<TriggerCreateResult | null>(res)
        const credentials = extractCredentials(data)
        if (!credentials) {
          oneTime.value = null
          message.error(t('workflow.triggers.credentialsMissing'))
        } else {
          oneTime.value = credentials
          message.success(t('workflow.triggers.rotatedToast'))
        }
        await load()
        emit('changed')
      } catch (error) {
        message.error(
          t('workflow.triggers.rotateFailedWithReason', {
            reason: getErrorMessage(error, t('common.tryAgain')),
          }),
        )
      }
    },
  })
}

let testSeq = 0

const openTestModal = (trigger: WorkflowTrigger) => {
  // Invalidate any in-flight test-fire response for a previously opened trigger.
  testSeq += 1
  testing.value = false
  testTarget.value = trigger
  testInputText.value = '{}'
  testInputError.value = ''
  testResult.value = null
  showTestModal.value = true
}

type TestInputParseResult = {
  value: Record<string, unknown>
  errorKey: string | null
}

const parseTestInput = (text: string): TestInputParseResult => {
  const trimmed = text.trim()
  if (!trimmed) return { value: {}, errorKey: null }
  let parsed: unknown
  try {
    parsed = JSON.parse(trimmed)
  } catch {
    return { value: {}, errorKey: 'workflow.triggers.validation.inputInvalidJson' }
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return { value: {}, errorKey: 'workflow.triggers.validation.inputObject' }
  }
  return { value: parsed as Record<string, unknown>, errorKey: null }
}

const submitTestFire = async () => {
  const target = testTarget.value
  if (!target) return
  const parsed = parseTestInput(testInputText.value)
  if (parsed.errorKey) {
    testInputError.value = t(parsed.errorKey)
    return
  }
  testInputError.value = ''
  const seq = ++testSeq
  testing.value = true
  testResult.value = null
  try {
    const res = await testFireWorkflowTrigger(
      props.workflowId,
      target.id,
      parsed.value,
      { silent: true },
    )
    if (seq !== testSeq || testTarget.value?.id !== target.id) return
    const data = apiUnwrap<WorkflowTriggerTestFireResult | null>(res)
    testResult.value = data
    if (data?.error) {
      message.error(
        t('workflow.triggers.testFailedWithReason', { reason: data.error }),
      )
    }
    await load()
    emit('changed')
  } catch (error) {
    if (seq !== testSeq || testTarget.value?.id !== target.id) return
    message.error(
      t('workflow.triggers.testFailedWithReason', {
        reason: getErrorMessage(error, t('common.tryAgain')),
      }),
    )
  } finally {
    if (seq === testSeq && testTarget.value?.id === target.id) testing.value = false
  }
}

let historySeq = 0

const loadHistory = async () => {
  const target = historyTarget.value
  if (!target) return
  const seq = ++historySeq
  historyLoading.value = true
  historyError.value = false
  try {
    const res = await getWorkflowTriggerRuns(
      props.workflowId,
      target.id,
      { limit: 50 },
      { silent: true },
    )
    if (seq !== historySeq || historyTarget.value?.id !== target.id) return
    const data = apiUnwrap<{ items?: WorkflowTriggerRun[] } | null>(res)
    historyRuns.value = data?.items ?? []
  } catch (error) {
    if (seq !== historySeq || historyTarget.value?.id !== target.id) return
    historyError.value = true
    historyErrorMsg.value = getErrorMessage(error, t('workflow.triggers.history.loadFailed'))
    historyRuns.value = []
  } finally {
    if (seq === historySeq && historyTarget.value?.id === target.id) {
      historyLoading.value = false
    }
  }
}

const openHistory = (trigger: WorkflowTrigger) => {
  historyTarget.value = trigger
  historyRuns.value = []
  historyError.value = false
  historyErrorMsg.value = ''
  showHistoryModal.value = true
  void loadHistory()
}

watch(
  () => props.workflowId,
  () => {
    oneTime.value = null
    void load()
  },
  { immediate: true },
)

defineExpose({ refresh: load })
</script>
