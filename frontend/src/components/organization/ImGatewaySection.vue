<template>
  <n-card
    :title="t('imGateway.title')"
    class="mb-6"
    :bordered="false"
    data-testid="im-gateway-card"
  >
    <p class="mb-3 text-xs text-slate-400">{{ t('imGateway.subtitle') }}</p>

    <n-alert v-if="disabled" type="info" :show-icon="true" data-testid="im-disabled-alert">
      {{ t('imGateway.disabledHint') }}
    </n-alert>

    <template v-else>
      <n-alert v-if="loadError" type="error" :show-icon="true" data-testid="im-load-error">
        <div class="flex items-center justify-between gap-4">
          <span>{{ loadError }}</span>
          <n-button size="small" data-testid="im-retry" @click="load">{{ t('common.retry') }}</n-button>
        </div>
      </n-alert>

      <n-spin :show="loading">
        <div v-if="loaded && !loadError" class="min-h-16">
          <n-empty v-if="channels.length === 0" :description="t('imGateway.empty')" data-testid="im-empty" />
          <n-table v-else :bordered="false" :single-line="false" data-testid="im-list">
            <thead>
              <tr>
                <th>{{ t('imGateway.columns.provider') }}</th>
                <th>{{ t('imGateway.columns.name') }}</th>
                <th>{{ t('imGateway.columns.appId') }}</th>
                <th>{{ t('imGateway.columns.secrets') }}</th>
                <th>{{ t('imGateway.columns.status') }}</th>
                <th>{{ t('imGateway.columns.actions') }}</th>
              </tr>
            </thead>
            <tbody>
              <template v-for="channel in channels" :key="channel.id">
                <tr data-testid="im-row">
                  <td>
                    <n-tag size="small" :bordered="false">{{ providerLabel(channel.provider) }}</n-tag>
                  </td>
                  <td class="whitespace-nowrap">{{ channel.name }}</td>
                  <td class="max-w-48 break-all text-xs">{{ channel.app_id || '—' }}</td>
                  <td class="text-xs">
                    <n-tag size="small" :bordered="false" :type="channel.has_app_secret ? 'success' : 'error'">
                      {{ t('imGateway.appSecret') }}
                    </n-tag>
                    <n-tag size="small" :bordered="false" :type="channel.has_signing_secret ? 'success' : 'default'">
                      {{ t('imGateway.signingSecret') }}
                    </n-tag>
                    <n-tag
                      size="small"
                      :bordered="false"
                      :type="channel.has_verification_token ? 'success' : 'default'"
                    >
                      {{ t('imGateway.verificationToken') }}
                    </n-tag>
                  </td>
                  <td>
                    <n-tag
                      size="small"
                      :bordered="false"
                      :type="channel.enabled ? 'success' : 'default'"
                      data-testid="im-enabled-tag"
                    >
                      {{ channel.enabled ? t('imGateway.enabled') : t('imGateway.disabled') }}
                    </n-tag>
                  </td>
                  <td class="whitespace-nowrap">
                    <n-space :size="4">
                      <n-button size="tiny" data-testid="im-edit" @click="openEdit(channel)">
                        {{ t('imGateway.edit') }}
                      </n-button>
                      <n-button size="tiny" data-testid="im-toggle" @click="toggleChannel(channel)">
                        {{ channel.enabled ? t('imGateway.disable') : t('imGateway.enable') }}
                      </n-button>
                      <n-button size="tiny" data-testid="im-rotate" @click="openRotate(channel)">
                        {{ t('imGateway.rotate') }}
                      </n-button>
                      <n-button size="tiny" data-testid="im-test" @click="openTest(channel)">
                        {{ t('imGateway.test') }}
                      </n-button>
                      <n-button size="tiny" data-testid="im-bindings" @click="openPanel(channel, 'bindings')">
                        {{ t('imGateway.bindings') }}
                      </n-button>
                      <n-button size="tiny" data-testid="im-events" @click="openPanel(channel, 'events')">
                        {{ t('imGateway.events') }}
                      </n-button>
                      <n-button size="tiny" type="error" ghost data-testid="im-delete" @click="confirmDelete(channel)">
                        {{ t('imGateway.delete') }}
                      </n-button>
                    </n-space>
                  </td>
                </tr>
                <tr v-if="activeChannelId === channel.id" data-testid="im-panel-row">
                  <td colspan="6" class="bg-slate-50 dark:bg-slate-900/40">
                    <div class="p-2">
                      <div class="mb-2 flex items-center justify-between">
                        <span class="text-xs font-medium">
                          {{ t('imGateway.webhookUrl') }}:
                          <code class="break-all">{{ channel.webhook_url }}</code>
                          <span v-if="channel.interactions_url" class="ml-2">
                            {{ t('imGateway.interactionsUrl') }}:
                            <code class="break-all">{{ channel.interactions_url }}</code>
                          </span>
                        </span>
                        <n-button size="small" text data-testid="im-panel-close" @click="closePanel">
                          {{ t('imGateway.close') }}
                        </n-button>
                      </div>

                      <div v-if="activePanel === 'bindings'" data-testid="im-bindings-panel">
                        <n-table :bordered="false" :single-line="false">
                          <thead>
                            <tr>
                              <th>{{ t('imGateway.columns.tenant') }}</th>
                              <th>{{ t('imGateway.columns.chat') }}</th>
                              <th>{{ t('imGateway.columns.externalUser') }}</th>
                              <th>{{ t('imGateway.columns.docmindUser') }}</th>
                              <th>{{ t('imGateway.columns.sessionMode') }}</th>
                              <th>{{ t('imGateway.columns.actions') }}</th>
                            </tr>
                          </thead>
                          <tbody>
                            <tr v-for="binding in bindings" :key="binding.id" data-testid="im-binding-row">
                              <td class="text-xs">{{ binding.external_tenant_id || '—' }}</td>
                              <td class="text-xs">{{ binding.external_chat_id }}</td>
                              <td class="text-xs">{{ binding.external_user_id }}</td>
                              <td class="text-xs" data-testid="im-binding-user">
                                {{ binding.docmind_user_id ?? t('imGateway.unmapped') }}
                              </td>
                              <td class="text-xs">{{ binding.session_mode }}</td>
                              <td>
                                <n-button size="tiny" data-testid="im-binding-unmap" @click="unmapBinding(binding)">
                                  {{ t('imGateway.unmap') }}
                                </n-button>
                                <n-button
                                  size="tiny"
                                  type="error"
                                  ghost
                                  data-testid="im-binding-delete"
                                  @click="removeBinding(binding)"
                                >
                                  {{ t('imGateway.delete') }}
                                </n-button>
                              </td>
                            </tr>
                          </tbody>
                        </n-table>
                        <n-empty
                          v-if="bindings.length === 0"
                          :description="t('imGateway.bindingsEmpty')"
                          data-testid="im-bindings-empty"
                        />
                        <n-divider />
                        <n-form label-placement="left" label-width="120" :show-feedback="false">
                          <n-form-item :label="t('imGateway.fields.tenant')">
                            <n-input v-model:value="bindingForm.external_tenant_id" data-testid="im-binding-tenant" />
                          </n-form-item>
                          <n-form-item :label="t('imGateway.fields.chat')">
                            <n-input v-model:value="bindingForm.external_chat_id" data-testid="im-binding-chat" />
                          </n-form-item>
                          <n-form-item :label="t('imGateway.fields.externalUser')">
                            <n-input v-model:value="bindingForm.external_user_id" data-testid="im-binding-external-user" />
                          </n-form-item>
                          <n-form-item :label="t('imGateway.fields.docmindUser')">
                            <n-input-number
                              v-model:value="bindingForm.docmind_user_id"
                              :min="1"
                              clearable
                              data-testid="im-binding-docmind-user"
                            />
                          </n-form-item>
                          <n-form-item :label="t('imGateway.fields.sessionMode')">
                            <n-select
                              v-model:value="bindingForm.session_mode"
                              :options="sessionModeOptions"
                              data-testid="im-binding-session-mode"
                            />
                          </n-form-item>
                        </n-form>
                        <div class="flex justify-end">
                          <n-button
                            size="small"
                            type="primary"
                            data-testid="im-binding-create"
                            :loading="bindingSaving"
                            @click="createBinding"
                          >
                            {{ t('imGateway.createBinding') }}
                          </n-button>
                        </div>
                      </div>

                      <div v-else data-testid="im-events-panel">
                        <div class="mb-2 flex items-center gap-2">
                          <n-select
                            v-model:value="eventStatus"
                            :options="eventStatusOptions"
                            clearable
                            class="w-48"
                            data-testid="im-events-status"
                            @update:value="loadEvents"
                          />
                          <n-button size="small" data-testid="im-events-refresh" @click="loadEvents">
                            {{ t('imGateway.refresh') }}
                          </n-button>
                        </div>
                        <n-alert v-if="eventsError" type="error" :show-icon="true" data-testid="im-events-error">
                          {{ eventsError }}
                        </n-alert>
                        <n-empty
                          v-else-if="events.length === 0"
                          :description="t('imGateway.eventsEmpty')"
                          data-testid="im-events-empty"
                        />
                        <n-table v-else :bordered="false" :single-line="false">
                          <thead>
                            <tr>
                              <th>{{ t('imGateway.columns.time') }}</th>
                              <th>{{ t('imGateway.columns.eventType') }}</th>
                              <th>{{ t('imGateway.columns.status') }}</th>
                              <th>{{ t('imGateway.columns.binding') }}</th>
                              <th>{{ t('imGateway.columns.reply') }}</th>
                              <th>{{ t('imGateway.columns.error') }}</th>
                            </tr>
                          </thead>
                          <tbody>
                            <tr v-for="item in events" :key="item.id" data-testid="im-event-row">
                              <td class="whitespace-nowrap text-xs">{{ formatDateTime(item.received_at, locale) }}</td>
                              <td class="text-xs">{{ item.event_type }}</td>
                              <td>
                                <n-tag size="small" :bordered="false" :type="eventTagType(item.status)">
                                  {{ item.status }}
                                </n-tag>
                              </td>
                              <td class="text-xs">{{ item.binding_status || '—' }}</td>
                              <td class="text-xs">
                                {{ item.reply_kind || '—' }}
                                <span v-if="item.reply_attempts">({{ item.reply_attempts }})</span>
                              </td>
                              <td class="max-w-56 break-all text-xs">
                                {{ item.last_error_code || item.reply_error || '—' }}
                              </td>
                            </tr>
                          </tbody>
                        </n-table>
                      </div>
                    </div>
                  </td>
                </tr>
              </template>
            </tbody>
          </n-table>

          <n-divider />

          <section data-testid="im-create-section">
            <h4 class="mb-2 text-sm font-medium">{{ t('imGateway.createTitle') }}</h4>
            <n-form label-placement="left" label-width="140" :show-feedback="false">
              <n-form-item :label="t('imGateway.fields.provider')">
                <n-select v-model:value="createForm.provider" :options="providerOptions" data-testid="im-create-provider" />
              </n-form-item>
              <n-form-item :label="t('imGateway.fields.name')">
                <n-input v-model:value="createForm.name" maxlength="100" data-testid="im-create-name" />
              </n-form-item>
              <n-form-item :label="t('imGateway.fields.appId')">
                <n-input v-model:value="createForm.app_id" maxlength="255" data-testid="im-create-app-id" />
              </n-form-item>
              <n-form-item :label="t('imGateway.fields.appSecret')">
                <n-input
                  v-model:value="createForm.app_secret"
                  type="password"
                  show-password-on="click"
                  maxlength="4096"
                  data-testid="im-create-app-secret"
                />
              </n-form-item>
              <n-form-item :label="t('imGateway.fields.signingSecret')">
                <n-input
                  v-model:value="createForm.signing_secret"
                  type="password"
                  show-password-on="click"
                  maxlength="4096"
                  data-testid="im-create-signing-secret"
                />
              </n-form-item>
              <n-form-item :label="t('imGateway.fields.verificationToken')">
                <n-input
                  v-model:value="createForm.verification_token"
                  type="password"
                  show-password-on="click"
                  maxlength="4096"
                  data-testid="im-create-verification-token"
                />
              </n-form-item>
              <n-form-item :label="t('imGateway.fields.enabled')">
                <n-switch v-model:value="createForm.enabled" data-testid="im-create-enabled" />
              </n-form-item>
            </n-form>
            <div class="flex justify-end">
              <n-button
                type="primary"
                data-testid="im-create"
                :loading="creating"
                :disabled="!createForm.name.trim() || !createForm.app_secret.trim()"
                @click="createChannel"
              >
                {{ t('imGateway.create') }}
              </n-button>
            </div>
          </section>
        </div>
      </n-spin>
    </template>

    <n-modal v-model:show="editVisible" preset="card" :title="t('imGateway.editTitle')" data-testid="im-edit-modal">
      <n-form label-placement="left" label-width="140" :show-feedback="false">
        <n-form-item :label="t('imGateway.fields.name')">
          <n-input v-model:value="editForm.name" maxlength="100" data-testid="im-edit-name" />
        </n-form-item>
        <n-form-item :label="t('imGateway.fields.appId')">
          <n-input v-model:value="editForm.app_id" maxlength="255" data-testid="im-edit-app-id" />
        </n-form-item>
        <n-form-item :label="t('imGateway.fields.appSecret')">
          <n-input
            v-model:value="editForm.app_secret"
            type="password"
            show-password-on="click"
            :placeholder="t('imGateway.keepSecretHint')"
            data-testid="im-edit-app-secret"
          />
        </n-form-item>
        <n-form-item :label="t('imGateway.fields.signingSecret')">
          <n-input
            v-model:value="editForm.signing_secret"
            type="password"
            show-password-on="click"
            :placeholder="t('imGateway.keepSecretHint')"
            data-testid="im-edit-signing-secret"
          />
        </n-form-item>
        <n-form-item :label="t('imGateway.fields.verificationToken')">
          <n-input
            v-model:value="editForm.verification_token"
            type="password"
            show-password-on="click"
            :placeholder="t('imGateway.keepSecretHint')"
            data-testid="im-edit-verification-token"
          />
        </n-form-item>
        <n-form-item :label="t('imGateway.fields.enabled')">
          <n-switch v-model:value="editForm.enabled" data-testid="im-edit-enabled" />
        </n-form-item>
      </n-form>
      <template #footer>
        <div class="flex justify-end gap-2">
          <n-button @click="editVisible = false">{{ t('imGateway.cancel') }}</n-button>
          <n-button type="primary" :loading="editing" data-testid="im-edit-save" @click="saveEdit">
            {{ t('imGateway.save') }}
          </n-button>
        </div>
      </template>
    </n-modal>

    <n-modal v-model:show="rotateVisible" preset="card" :title="t('imGateway.rotateTitle')" data-testid="im-rotate-modal">
      <p class="mb-2 text-xs text-slate-400">{{ t('imGateway.rotateHint') }}</p>
      <n-form label-placement="left" label-width="140" :show-feedback="false">
        <n-form-item :label="t('imGateway.fields.appSecret')">
          <n-input v-model:value="rotateForm.app_secret" type="password" show-password-on="click" data-testid="im-rotate-app-secret" />
        </n-form-item>
        <n-form-item :label="t('imGateway.fields.signingSecret')">
          <n-input
            v-model:value="rotateForm.signing_secret"
            type="password"
            show-password-on="click"
            data-testid="im-rotate-signing-secret"
          />
        </n-form-item>
        <n-form-item :label="t('imGateway.fields.verificationToken')">
          <n-input
            v-model:value="rotateForm.verification_token"
            type="password"
            show-password-on="click"
            data-testid="im-rotate-verification-token"
          />
        </n-form-item>
      </n-form>
      <template #footer>
        <div class="flex justify-end gap-2">
          <n-button @click="rotateVisible = false">{{ t('imGateway.cancel') }}</n-button>
          <n-button type="primary" :loading="rotating" data-testid="im-rotate-save" @click="saveRotate">
            {{ t('imGateway.rotate') }}
          </n-button>
        </div>
      </template>
    </n-modal>

    <n-modal v-model:show="testVisible" preset="card" :title="t('imGateway.testTitle')" data-testid="im-test-modal">
      <n-form label-placement="left" label-width="140" :show-feedback="false">
        <n-form-item v-if="testingChannel?.provider !== 'dingtalk'" :label="t('imGateway.fields.targetChat')">
          <n-input v-model:value="testForm.external_chat_id" data-testid="im-test-chat" />
        </n-form-item>
        <n-form-item v-else :label="t('imGateway.fields.sessionWebhook')">
          <n-input v-model:value="testForm.session_webhook" data-testid="im-test-webhook" />
        </n-form-item>
        <n-form-item :label="t('imGateway.fields.testText')">
          <n-input v-model:value="testForm.text" data-testid="im-test-text" />
        </n-form-item>
      </n-form>
      <n-alert v-if="testResult" :type="testResult.success ? 'success' : 'error'" :show-icon="true" data-testid="im-test-result">
        {{
          testResult.success
            ? t('imGateway.testSuccess', { latency: testResult.latency_ms })
            : t('imGateway.testFailed', { error: testResult.error_code ?? '-' })
        }}
      </n-alert>
      <template #footer>
        <div class="flex justify-end gap-2">
          <n-button @click="testVisible = false">{{ t('imGateway.cancel') }}</n-button>
          <n-button type="primary" :loading="testing" data-testid="im-test-send" @click="sendTest">
            {{ t('imGateway.test') }}
          </n-button>
        </div>
      </template>
    </n-modal>
  </n-card>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  NAlert,
  NButton,
  NCard,
  NDivider,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NInputNumber,
  NModal,
  NSelect,
  NSpace,
  NSpin,
  NSwitch,
  NTable,
  NTag,
} from 'naive-ui'
import { formatDateTime } from '@/utils/format'
import { getErrorMessage } from '@/utils/apiError'
import { apiUnwrap } from '@/utils/apiUnwrap'
import { useDedupedMessage } from '@/utils/message'
import { useUserStore } from '@/stores/user'
import {
  listImChannels,
  createImChannel,
  updateImChannel,
  deleteImChannel,
  rotateImChannelSecrets,
  testImChannelSend,
  listImBindings,
  createImBinding,
  updateImBinding,
  deleteImBinding,
  listImChannelEvents,
  type ImChannel,
  type ImBinding,
  type ImInboundEvent,
  type ImTestSendResult,
} from '@/api/imGateway'

const { t, locale } = useI18n()
const message = useDedupedMessage()
const userStore = useUserStore()
const orgId = userStore.currentOrgId

const disabled = ref(false)
const loading = ref(false)
const loaded = ref(false)
const loadError = ref('')
const channels = ref<ImChannel[]>([])

const createForm = reactive({
  provider: 'feishu' as 'feishu' | 'dingtalk' | 'slack',
  name: '',
  app_id: '',
  app_secret: '',
  signing_secret: '',
  verification_token: '',
  enabled: true,
})
const creating = ref(false)

const editVisible = ref(false)
const editing = ref(false)
const editTarget = ref<ImChannel | null>(null)
const editForm = reactive({
  name: '',
  app_id: '',
  app_secret: '',
  signing_secret: '',
  verification_token: '',
  enabled: true,
})

const rotateVisible = ref(false)
const rotating = ref(false)
const rotateTarget = ref<ImChannel | null>(null)
const rotateForm = reactive({
  app_secret: '',
  signing_secret: '',
  verification_token: '',
})

const testVisible = ref(false)
const testing = ref(false)
const testingChannel = ref<ImChannel | null>(null)
const testForm = reactive({ external_chat_id: '', session_webhook: '', text: '' })
const testResult = ref<ImTestSendResult | null>(null)

const activeChannelId = ref<string | null>(null)
const activePanel = ref<'bindings' | 'events'>('bindings')
const bindings = ref<ImBinding[]>([])
const bindingsLoading = ref(false)
const bindingSaving = ref(false)
const bindingForm = reactive({
  external_tenant_id: '',
  external_chat_id: '',
  external_user_id: '',
  docmind_user_id: null as number | null,
  session_mode: 'per_user' as 'per_user' | 'per_chat',
})

const events = ref<ImInboundEvent[]>([])
const eventsLoading = ref(false)
const eventsError = ref('')
const eventStatus = ref<string | null>(null)

const providerOptions = computed(() => [
  { label: t('imGateway.providers.feishu'), value: 'feishu' },
  { label: t('imGateway.providers.dingtalk'), value: 'dingtalk' },
  { label: t('imGateway.providers.slack'), value: 'slack' },
])
const sessionModeOptions = computed(() => [
  { label: t('imGateway.sessionModes.per_user'), value: 'per_user' },
  { label: t('imGateway.sessionModes.per_chat'), value: 'per_chat' },
])
const eventStatusOptions = [
  { label: 'received', value: 'received' },
  { label: 'processing', value: 'processing' },
  { label: 'replying', value: 'replying' },
  { label: 'succeeded', value: 'succeeded' },
  { label: 'failed', value: 'failed' },
  { label: 'ignored', value: 'ignored' },
]

function providerLabel(provider: string): string {
  if (provider === 'feishu') return t('imGateway.providers.feishu')
  if (provider === 'dingtalk') return t('imGateway.providers.dingtalk')
  if (provider === 'slack') return t('imGateway.providers.slack')
  return provider
}

function eventTagType(status: string): 'default' | 'info' | 'success' | 'warning' | 'error' {
  if (status === 'succeeded') return 'success'
  if (status === 'failed') return 'error'
  if (status === 'ignored') return 'default'
  if (status === 'received') return 'info'
  return 'warning'
}

async function load() {
  loading.value = true
  loadError.value = ''
  try {
    const response = await listImChannels(orgId as number)
    const payload = apiUnwrap<{ items: ImChannel[] }>(response)
    channels.value = payload?.items ?? []
    disabled.value = false
    loaded.value = true
  } catch (error) {
    const err = error as {
      response?: {
        status?: number
        data?: { error_code?: string; detail?: string; data?: { error_code?: string } }
      }
    }
    const status = err?.response?.status
    // 门控关闭时后端返回 404（中间件）或 503 + IM_DISABLED（端点依赖）：均按「未启用」处理，不误报加载失败。
    const errorCode = err?.response?.data?.error_code ?? err?.response?.data?.data?.error_code
    if (status === 404 || (status === 503 && errorCode === 'IM_DISABLED')) {
      disabled.value = true
      loaded.value = true
      channels.value = []
    } else {
      loadError.value = getErrorMessage(error, t('imGateway.loadFailed'))
      loaded.value = false
    }
  } finally {
    loading.value = false
  }
}

async function createChannel() {
  creating.value = true
  try {
    const response = await createImChannel({
      organization_id: orgId as number,
      provider: createForm.provider,
      name: createForm.name.trim(),
      app_id: createForm.app_id.trim(),
      app_secret: createForm.app_secret,
      signing_secret: createForm.signing_secret || null,
      verification_token: createForm.verification_token || null,
      enabled: createForm.enabled,
    })
    const created = apiUnwrap<ImChannel>(response)
    message.success(t('imGateway.createSuccess', { name: created?.name ?? '' }))
    createForm.name = ''
    createForm.app_id = ''
    createForm.app_secret = ''
    createForm.signing_secret = ''
    createForm.verification_token = ''
    await load()
  } catch (error) {
    message.error(getErrorMessage(error, t('imGateway.createFailed')))
  } finally {
    creating.value = false
  }
}

function openEdit(channel: ImChannel) {
  editTarget.value = channel
  editForm.name = channel.name
  editForm.app_id = channel.app_id
  editForm.app_secret = ''
  editForm.signing_secret = ''
  editForm.verification_token = ''
  editForm.enabled = channel.enabled
  editVisible.value = true
}

async function saveEdit() {
  if (!editTarget.value) return
  editing.value = true
  try {
    const payload: Record<string, unknown> = {
      name: editForm.name.trim(),
      app_id: editForm.app_id.trim(),
      enabled: editForm.enabled,
    }
    // 空串 = 不修改（写-only）；可选密钥显式清空需走轮换面板。
    if (editForm.app_secret) payload.app_secret = editForm.app_secret
    if (editForm.signing_secret) payload.signing_secret = editForm.signing_secret
    if (editForm.verification_token) payload.verification_token = editForm.verification_token
    await updateImChannel(editTarget.value.id, payload)
    message.success(t('imGateway.updateSuccess'))
    editVisible.value = false
    await load()
  } catch (error) {
    message.error(getErrorMessage(error, t('imGateway.updateFailed')))
  } finally {
    editing.value = false
  }
}

function openRotate(channel: ImChannel) {
  rotateTarget.value = channel
  rotateForm.app_secret = ''
  rotateForm.signing_secret = ''
  rotateForm.verification_token = ''
  rotateVisible.value = true
}

async function saveRotate() {
  if (!rotateTarget.value) return
  const payload: Record<string, string> = {}
  if (rotateForm.app_secret) payload.app_secret = rotateForm.app_secret
  if (rotateForm.signing_secret) payload.signing_secret = rotateForm.signing_secret
  if (rotateForm.verification_token) payload.verification_token = rotateForm.verification_token
  if (Object.keys(payload).length === 0) {
    message.warning(t('imGateway.rotateEmpty'))
    return
  }
  rotating.value = true
  try {
    await rotateImChannelSecrets(rotateTarget.value.id, payload)
    message.success(t('imGateway.rotateSuccess'))
    rotateVisible.value = false
    await load()
  } catch (error) {
    message.error(getErrorMessage(error, t('imGateway.rotateFailed')))
  } finally {
    rotating.value = false
  }
}

async function toggleChannel(channel: ImChannel) {
  try {
    await updateImChannel(channel.id, { enabled: !channel.enabled })
    await load()
  } catch (error) {
    message.error(getErrorMessage(error, t('imGateway.updateFailed')))
  }
}

async function confirmDelete(channel: ImChannel) {
  const ok = window.confirm(t('imGateway.deleteConfirm', { name: channel.name }))
  if (!ok) return
  try {
    await deleteImChannel(channel.id)
    message.success(t('imGateway.deleteSuccess'))
    if (activeChannelId.value === channel.id) closePanel()
    await load()
  } catch (error) {
    message.error(getErrorMessage(error, t('imGateway.deleteFailed')))
  }
}

function openTest(channel: ImChannel) {
  testingChannel.value = channel
  testForm.external_chat_id = ''
  testForm.session_webhook = ''
  testForm.text = ''
  testResult.value = null
  testVisible.value = true
}

async function sendTest() {
  if (!testingChannel.value) return
  testing.value = true
  testResult.value = null
  try {
    const response = await testImChannelSend(testingChannel.value.id, {
      external_chat_id: testForm.external_chat_id || undefined,
      session_webhook: testForm.session_webhook || undefined,
      text: testForm.text || undefined,
    })
    testResult.value = apiUnwrap<ImTestSendResult>(response)
  } catch (error) {
    message.error(getErrorMessage(error, t('imGateway.testFailedShort')))
  } finally {
    testing.value = false
  }
}

async function openPanel(channel: ImChannel, panel: 'bindings' | 'events') {
  if (activeChannelId.value === channel.id && activePanel.value === panel) {
    closePanel()
    return
  }
  activeChannelId.value = channel.id
  activePanel.value = panel
  if (panel === 'bindings') {
    bindingForm.external_tenant_id = ''
    bindingForm.external_chat_id = ''
    bindingForm.external_user_id = ''
    bindingForm.docmind_user_id = null
    bindingForm.session_mode = 'per_user'
    await loadBindings()
  } else {
    await loadEvents()
  }
}

function closePanel() {
  activeChannelId.value = null
  bindings.value = []
  events.value = []
}

async function loadBindings() {
  if (!activeChannelId.value) return
  bindingsLoading.value = true
  try {
    const response = await listImBindings(activeChannelId.value)
    const payload = apiUnwrap<{ items: ImBinding[] }>(response)
    bindings.value = payload?.items ?? []
  } catch (error) {
    message.error(getErrorMessage(error, t('imGateway.bindingsLoadFailed')))
  } finally {
    bindingsLoading.value = false
  }
}

async function createBinding() {
  if (!activeChannelId.value) return
  bindingSaving.value = true
  try {
    await createImBinding(activeChannelId.value, {
      external_tenant_id: bindingForm.external_tenant_id.trim(),
      external_chat_id: bindingForm.external_chat_id.trim(),
      external_user_id: bindingForm.external_user_id.trim(),
      docmind_user_id: bindingForm.docmind_user_id ?? null,
      session_mode: bindingForm.session_mode,
    })
    message.success(t('imGateway.bindingCreated'))
    bindingForm.external_chat_id = ''
    bindingForm.external_user_id = ''
    bindingForm.docmind_user_id = null
    await loadBindings()
  } catch (error) {
    message.error(getErrorMessage(error, t('imGateway.bindingCreateFailed')))
  } finally {
    bindingSaving.value = false
  }
}

async function unmapBinding(binding: ImBinding) {
  try {
    await updateImBinding(binding.id, { docmind_user_id: null })
    message.success(t('imGateway.bindingUnmapped'))
    await loadBindings()
  } catch (error) {
    message.error(getErrorMessage(error, t('imGateway.bindingUpdateFailed')))
  }
}

async function removeBinding(binding: ImBinding) {
  try {
    await deleteImBinding(binding.id)
    message.success(t('imGateway.bindingDeleted'))
    await loadBindings()
  } catch (error) {
    message.error(getErrorMessage(error, t('imGateway.bindingUpdateFailed')))
  }
}

async function loadEvents() {
  if (!activeChannelId.value) return
  eventsLoading.value = true
  eventsError.value = ''
  try {
    const response = await listImChannelEvents(activeChannelId.value, {
      status: eventStatus.value ?? undefined,
      limit: 50,
    })
    const payload = apiUnwrap<{ items: ImInboundEvent[] }>(response)
    events.value = payload?.items ?? []
  } catch (error) {
    eventsError.value = getErrorMessage(error, t('imGateway.eventsLoadFailed'))
    events.value = []
  } finally {
    eventsLoading.value = false
  }
}

onMounted(load)
</script>
