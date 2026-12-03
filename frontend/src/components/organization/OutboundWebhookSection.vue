<template>
  <n-card
    :title="t('outboundWebhooks.title')"
    class="mb-6"
    :bordered="false"
    data-testid="outbound-webhook-card"
  >
    <p class="mb-3 text-xs text-slate-400">{{ t('outboundWebhooks.subtitle') }}</p>

    <n-alert
      v-if="disabled"
      type="info"
      :show-icon="true"
      data-testid="outbound-disabled-alert"
    >
      {{ t('outboundWebhooks.disabledHint') }}
    </n-alert>

    <template v-else>
      <n-alert v-if="loadError" type="error" :show-icon="true" data-testid="outbound-load-error">
        <div class="flex items-center justify-between gap-4">
          <span>{{ loadError }}</span>
          <n-button size="small" data-testid="outbound-retry" @click="load">
            {{ t('common.retry') }}
          </n-button>
        </div>
      </n-alert>

      <n-alert
        v-if="newSecret"
        type="warning"
        :show-icon="true"
        class="mb-3"
        data-testid="outbound-secret-alert"
      >
        <p class="mb-2 text-xs">{{ t('outboundWebhooks.secretWarning') }}</p>
        <div class="flex flex-wrap items-center gap-2">
          <code
            class="break-all rounded bg-slate-100 px-2 py-1 text-xs dark:bg-slate-800"
            data-testid="outbound-secret-value"
          >
            {{ newSecret }}
          </code>
          <n-button size="small" data-testid="outbound-secret-copy" @click="copySecret">
            {{ t('outboundWebhooks.copy') }}
          </n-button>
          <n-button size="small" data-testid="outbound-secret-dismiss" @click="dismissSecret">
            {{ t('outboundWebhooks.dismissSecret') }}
          </n-button>
        </div>
      </n-alert>

      <n-spin :show="loading">
        <div v-if="loaded && !loadError" class="min-h-16">
          <n-empty
            v-if="endpoints.length === 0"
            :description="t('outboundWebhooks.empty')"
            data-testid="outbound-empty"
          />
          <n-table
            v-else
            :bordered="false"
            :single-line="false"
            data-testid="outbound-list"
          >
            <thead>
              <tr>
                <th>{{ t('outboundWebhooks.columns.name') }}</th>
                <th>{{ t('outboundWebhooks.columns.url') }}</th>
                <th>{{ t('outboundWebhooks.columns.events') }}</th>
                <th>{{ t('outboundWebhooks.columns.status') }}</th>
                <th>{{ t('outboundWebhooks.columns.lastDelivery') }}</th>
                <th>{{ t('outboundWebhooks.columns.actions') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="endpoint in endpoints" :key="endpoint.id" data-testid="outbound-row">
                <td class="whitespace-nowrap">{{ endpoint.name }}</td>
                <td class="max-w-72 break-all text-xs">{{ endpoint.url }}</td>
                <td>
                  <n-tag
                    v-for="event in endpoint.events"
                    :key="event"
                    size="small"
                    :bordered="false"
                    class="mr-1"
                  >
                    {{ eventLabel(event) }}
                  </n-tag>
                </td>
                <td>
                  <n-tag
                    size="small"
                    :bordered="false"
                    :type="endpoint.enabled ? 'success' : 'default'"
                    data-testid="outbound-enabled-tag"
                  >
                    {{
                      endpoint.enabled
                        ? t('outboundWebhooks.enabled')
                        : t('outboundWebhooks.disabled')
                    }}
                  </n-tag>
                </td>
                <td class="whitespace-nowrap text-xs">
                  <n-tag
                    v-if="endpoint.last_delivery_status"
                    size="small"
                    :bordered="false"
                    :type="deliveryTagType(endpoint.last_delivery_status)"
                    data-testid="outbound-last-delivery"
                  >
                    {{ statusLabel(endpoint.last_delivery_status) }}
                  </n-tag>
                  <span v-else class="text-slate-400">
                    {{ t('outboundWebhooks.neverDelivered') }}
                  </span>
                </td>
                <td>
                  <div class="flex flex-wrap items-center gap-1">
                    <n-button
                      size="small"
                      :loading="testingId === endpoint.id"
                      data-testid="outbound-test"
                      @click="testEndpoint(endpoint)"
                    >
                      {{ t('outboundWebhooks.test') }}
                    </n-button>
                    <n-button
                      size="small"
                      :data-testid="`outbound-toggle-${endpoint.id}`"
                      @click="toggleEndpoint(endpoint)"
                    >
                      {{
                        endpoint.enabled
                          ? t('outboundWebhooks.disable')
                          : t('outboundWebhooks.enable')
                      }}
                    </n-button>
                    <n-button
                      size="small"
                      data-testid="outbound-rotate"
                      @click="rotateSecret(endpoint)"
                    >
                      {{ t('outboundWebhooks.rotate') }}
                    </n-button>
                    <n-button
                      v-if="confirmingId !== endpoint.id"
                      size="small"
                      type="error"
                      quaternary
                      data-testid="outbound-delete"
                      @click="confirmingId = endpoint.id"
                    >
                      {{ t('outboundWebhooks.delete') }}
                    </n-button>
                    <template v-else>
                      <n-button
                        size="small"
                        type="error"
                        data-testid="outbound-delete-confirm"
                        @click="deleteEndpoint(endpoint)"
                      >
                        {{ t('common.confirm') }}
                      </n-button>
                      <n-button
                        size="small"
                        quaternary
                        data-testid="outbound-delete-cancel"
                        @click="confirmingId = null"
                      >
                        {{ t('common.cancel') }}
                      </n-button>
                    </template>
                  </div>
                  <div
                    v-if="testResults[endpoint.id]"
                    class="mt-1 text-xs"
                    :class="
                      testResults[endpoint.id].success
                        ? 'text-emerald-600 dark:text-emerald-400'
                        : 'text-red-500 dark:text-red-400'
                    "
                    data-testid="outbound-test-result"
                  >
                    {{
                      testResults[endpoint.id].success
                        ? t('outboundWebhooks.testSuccess', {
                            status: testResults[endpoint.id].status_code,
                            latency: testResults[endpoint.id].latency_ms,
                          })
                        : t('outboundWebhooks.testFailed', {
                            status: testResults[endpoint.id].status_code ?? '-',
                            latency: testResults[endpoint.id].latency_ms,
                            error: testResults[endpoint.id].error ?? '',
                          })
                    }}
                  </div>
                </td>
              </tr>
            </tbody>
          </n-table>

          <n-divider />

          <section data-testid="outbound-create-section">
            <h4 class="mb-2 text-sm font-medium">{{ t('outboundWebhooks.createTitle') }}</h4>
            <n-form label-placement="left" label-width="120" :show-feedback="false">
              <n-form-item :label="t('outboundWebhooks.fields.name')">
                <n-input
                  v-model:value="form.name"
                  :placeholder="t('outboundWebhooks.namePlaceholder')"
                  clearable
                  maxlength="100"
                  data-testid="outbound-create-name"
                />
              </n-form-item>
              <n-form-item :label="t('outboundWebhooks.fields.url')">
                <div class="w-full">
                  <n-input
                    v-model:value="form.url"
                    :placeholder="t('outboundWebhooks.urlPlaceholder')"
                    clearable
                    maxlength="2048"
                    data-testid="outbound-create-url"
                  />
                  <p class="mt-1 text-xs text-amber-500 dark:text-amber-400" data-testid="outbound-url-hint">
                    {{ t('outboundWebhooks.urlHint') }}
                  </p>
                </div>
              </n-form-item>
              <n-form-item :label="t('outboundWebhooks.fields.events')">
                <div class="w-full">
                  <n-select
                    v-model:value="form.events"
                    multiple
                    :options="eventOptions"
                    data-testid="outbound-create-events"
                  />
                  <p class="mt-1 text-xs text-slate-400">
                    {{ t('outboundWebhooks.eventsHint') }}
                  </p>
                </div>
              </n-form-item>
              <n-form-item :label="t('outboundWebhooks.fields.enabled')">
                <n-switch v-model:value="form.enabled" data-testid="outbound-create-enabled" />
                <span class="ml-3 text-xs text-slate-400">
                  {{ t('outboundWebhooks.enabledHint') }}
                </span>
              </n-form-item>
            </n-form>
            <div class="flex justify-end">
              <n-button
                type="primary"
                :loading="creating"
                :disabled="!form.name.trim() || !form.url.trim() || form.events.length === 0"
                data-testid="outbound-create"
                @click="createEndpoint"
              >
                {{ t('outboundWebhooks.create') }}
              </n-button>
            </div>
          </section>
        </div>
      </n-spin>
    </template>
  </n-card>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { NAlert, NButton, NCard, NDivider, NEmpty, NForm, NFormItem, NInput, NSelect, NSpin, NSwitch, NTable, NTag } from 'naive-ui'
import { copyToClipboard } from '@/utils/format'
import { getErrorMessage } from '@/utils/apiError'
import { useDedupedMessage } from '@/utils/message'
import { useUserStore } from '@/stores/user'
import {
  createOutboundWebhook,
  deleteOutboundWebhook,
  listOutboundWebhooks,
  rotateOutboundWebhookSecret,
  testOutboundWebhook,
  updateOutboundWebhook,
  type OutboundWebhookEndpoint,
  type OutboundWebhookTestResult,
} from '@/api/outboundWebhook'

const { t } = useI18n()
const message = useDedupedMessage()
const userStore = useUserStore()
const orgId = userStore.currentOrgId

const disabled = ref(false)
const loading = ref(false)
const loaded = ref(false)
const loadError = ref('')
const endpoints = ref<OutboundWebhookEndpoint[]>([])
const creating = ref(false)
const testingId = ref<number | null>(null)
const confirmingId = ref<number | null>(null)
const newSecret = ref('')
const testResults = reactive<Record<number, OutboundWebhookTestResult>>({})

const form = reactive({
  name: '',
  url: '',
  events: ['connector.sync_failed'],
  enabled: true,
})

const eventOptions = [
  { label: t('outboundWebhooks.events.syncFailed'), value: 'connector.sync_failed' },
]

function eventLabel(event: string): string {
  return event === 'connector.sync_failed'
    ? t('outboundWebhooks.events.syncFailed')
    : event
}

function statusLabel(status: string): string {
  const key = `outboundWebhooks.status.${status}`
  return t(key) === key ? status : t(key)
}

function deliveryTagType(status: string): 'success' | 'error' | 'warning' | 'default' {
  if (status === 'succeeded') return 'success'
  if (status === 'terminal') return 'error'
  if (status === 'failed') return 'warning'
  return 'default'
}

async function load() {
  if (!orgId) {
    disabled.value = true
    loaded.value = true
    return
  }
  loading.value = true
  loadError.value = ''
  try {
    const response = await listOutboundWebhooks(orgId)
    endpoints.value = response.data.items
    disabled.value = false
    loaded.value = true
  } catch (error) {
    if ((error as { response?: { status?: number } })?.response?.status === 404) {
      disabled.value = true
      loaded.value = true
      endpoints.value = []
    } else {
      loadError.value = getErrorMessage(error, t('outboundWebhooks.loadFailed'))
      loaded.value = false
    }
  } finally {
    loading.value = false
  }
}

async function createEndpoint() {
  if (!orgId || creating.value) return
  creating.value = true
  try {
    const response = await createOutboundWebhook(orgId, {
      name: form.name.trim(),
      url: form.url.trim(),
      events: [...form.events],
      enabled: form.enabled,
    })
    // secret 只在创建响应出现一次；清空表单并立即刷新列表（列表不含 secret）。
    newSecret.value = response.data.secret
    form.name = ''
    form.url = ''
    form.events = ['connector.sync_failed']
    form.enabled = true
    message.success(t('outboundWebhooks.created'))
    await load()
  } catch (error) {
    message.error(getErrorMessage(error, t('outboundWebhooks.saveFailed')))
  } finally {
    creating.value = false
  }
}

async function rotateSecret(endpoint: OutboundWebhookEndpoint) {
  if (!orgId) return
  try {
    const response = await rotateOutboundWebhookSecret(orgId, endpoint.id)
    newSecret.value = response.data.secret
    message.success(t('outboundWebhooks.rotated'))
    await load()
  } catch (error) {
    message.error(getErrorMessage(error, t('outboundWebhooks.saveFailed')))
  }
}

async function toggleEndpoint(endpoint: OutboundWebhookEndpoint) {
  if (!orgId) return
  try {
    await updateOutboundWebhook(orgId, endpoint.id, { enabled: !endpoint.enabled })
    await load()
  } catch (error) {
    message.error(getErrorMessage(error, t('outboundWebhooks.saveFailed')))
  }
}

async function deleteEndpoint(endpoint: OutboundWebhookEndpoint) {
  if (!orgId) return
  try {
    await deleteOutboundWebhook(orgId, endpoint.id)
    confirmingId.value = null
    message.success(t('outboundWebhooks.deleted'))
    await load()
  } catch (error) {
    message.error(getErrorMessage(error, t('outboundWebhooks.saveFailed')))
  }
}

async function testEndpoint(endpoint: OutboundWebhookEndpoint) {
  if (!orgId || testingId.value !== null) return
  testingId.value = endpoint.id
  try {
    const response = await testOutboundWebhook(orgId, endpoint.id)
    testResults[endpoint.id] = response.data
    if (response.data.success) {
      message.success(
        t('outboundWebhooks.testSuccess', {
          status: response.data.status_code,
          latency: response.data.latency_ms,
        })
      )
    } else {
      message.warning(t('outboundWebhooks.testFailedGeneric'))
    }
  } catch (error) {
    message.error(getErrorMessage(error, t('outboundWebhooks.testFailedGeneric')))
  } finally {
    testingId.value = null
  }
}

async function copySecret() {
  if (!newSecret.value) return
  const copied = await copyToClipboard(newSecret.value)
  if (copied) message.success(t('outboundWebhooks.secretCopied'))
}

function dismissSecret() {
  newSecret.value = ''
}

onMounted(load)
</script>
