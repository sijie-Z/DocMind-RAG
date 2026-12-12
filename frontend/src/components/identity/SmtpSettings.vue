<template>
  <n-card :bordered="false" class="rounded-2xl" data-testid="smtp-settings">
    <template #header>
      <div class="flex items-center gap-2">
        <n-icon :component="MailOutline" class="text-blue-600" />
        <span>{{ t('smtp.title') }}</span>
      </div>
    </template>

    <n-spin :show="loading">
      <n-alert v-if="loadError" type="error" class="mb-4" :show-icon="true">
        <div class="flex items-center justify-between gap-4">
          <span>{{ loadError }}</span>
          <n-button size="small" @click="load">{{ t('common.retry') }}</n-button>
        </div>
      </n-alert>

      <n-alert type="info" class="mb-4" :show-icon="true">
        {{ t('smtp.hint') }}
      </n-alert>

      <n-form label-placement="top" :show-feedback="false" class="space-y-4">
        <div class="grid gap-4 sm:grid-cols-2">
          <n-form-item :label="t('smtp.host')">
            <n-input v-model:value="form.host" placeholder="smtp.example.com" data-testid="smtp-host" />
          </n-form-item>
          <n-form-item :label="t('smtp.port')">
            <n-input-number v-model:value="form.port" :min="1" :max="65535" class="w-full" />
          </n-form-item>
          <n-form-item :label="t('smtp.username')">
            <n-input v-model:value="form.username" :placeholder="t('smtp.optional')" />
          </n-form-item>
          <n-form-item :label="t('smtp.password')">
            <n-input
              v-model:value="form.password"
              type="password"
              show-password-on="click"
              :placeholder="hasStoredPassword ? t('smtp.passwordKeep') : t('smtp.optional')"
              data-testid="smtp-password"
            />
          </n-form-item>
          <n-form-item :label="t('smtp.fromEmail')">
            <n-input v-model:value="form.from_email" placeholder="noreply@example.com" data-testid="smtp-from" />
          </n-form-item>
          <n-form-item :label="t('smtp.fromName')">
            <n-input v-model:value="form.from_name" :placeholder="t('smtp.optional')" />
          </n-form-item>
        </div>
        <n-form-item :label="t('smtp.useTls')">
          <n-switch v-model:value="form.use_tls" />
        </n-form-item>
      </n-form>

      <div class="mt-4 flex flex-wrap justify-end gap-2">
        <n-button :loading="testing" data-testid="smtp-test" @click="testSend">
          {{ t('smtp.test') }}
        </n-button>
        <n-button type="primary" :loading="saving" data-testid="smtp-save" @click="save">
          {{ t('common.save') }}
        </n-button>
      </div>

      <n-divider />

      <div class="flex items-center justify-between gap-3">
        <div>
          <p class="text-sm font-semibold text-gray-700 dark:text-gray-200">{{ t('smtp.outboxTitle') }}</p>
          <p class="text-xs text-gray-400">{{ t('smtp.outboxHint') }}</p>
        </div>
        <n-button size="small" secondary :loading="retrying" @click="retry">
          {{ t('smtp.retry') }}
        </n-button>
      </div>
      <n-data-table
        class="mt-3"
        size="small"
        :bordered="false"
        :columns="columns"
        :data="outbox"
        :row-key="(row: OutboxItem) => row.id"
        :pagination="false"
        data-testid="smtp-outbox"
      />
    </n-spin>
  </n-card>
</template>

<script setup lang="ts">
import { computed, h, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { useMessage } from 'naive-ui'
import {
  NAlert,
  NButton,
  NCard,
  NDataTable,
  NDivider,
  NForm,
  NFormItem,
  NIcon,
  NInput,
  NInputNumber,
  NSpin,
  NSwitch,
  NTag,
  type DataTableColumns,
} from 'naive-ui'
import { MailOutline } from '@vicons/ionicons5'
import {
  getNotificationOutbox,
  getOrganizationSmtp,
  retryNotificationOutbox,
  testOrganizationSmtp,
  updateOrganizationSmtp,
  type OutboxItem,
} from '@/api/organization'

const props = defineProps<{ orgId: number }>()
const { t } = useI18n()
const message = useMessage()

const loading = ref(false)
const loadError = ref('')
const saving = ref(false)
const testing = ref(false)
const retrying = ref(false)
const hasStoredPassword = ref(false)
const outbox = ref<OutboxItem[]>([])

const form = reactive({
  host: '',
  port: 587,
  username: '',
  password: '',
  from_email: '',
  from_name: '',
  use_tls: true,
})

function errorText(error: unknown, fallback: string): string {
  const data = (error as { response?: { data?: { message?: string } } })?.response?.data
  return data?.message || fallback
}

const statusType = (status: OutboxItem['status']) =>
  status === 'sent' ? 'success' : status === 'failed' ? 'error' : 'warning'

const columns = computed<DataTableColumns<OutboxItem>>(() => [
  { title: t('smtp.columns.recipient'), key: 'recipient', ellipsis: { tooltip: true } },
  { title: t('smtp.columns.template'), key: 'template' },
  {
    title: t('smtp.columns.status'),
    key: 'status',
    render: (row) => h(NTag, { size: 'small', type: statusType(row.status) }, { default: () => row.status }),
  },
  { title: t('smtp.columns.attempts'), key: 'attempts', width: 80 },
  {
    title: t('smtp.columns.lastError'),
    key: 'last_error',
    render: (row) => row.last_error || '—',
  },
])

async function load() {
  loading.value = true
  loadError.value = ''
  try {
    const [configResponse, outboxResponse] = await Promise.all([
      getOrganizationSmtp(props.orgId),
      getNotificationOutbox(props.orgId, { limit: 10 }).catch(() => null),
    ])
    const config = configResponse.data.data
    form.host = config.host || ''
    form.port = config.port || 587
    form.username = config.username || ''
    form.password = ''
    form.from_email = config.from_email || ''
    form.from_name = config.from_name || ''
    form.use_tls = config.use_tls !== false
    hasStoredPassword.value = Boolean(config.password)
    if (outboxResponse) outbox.value = outboxResponse.data.data.items
  } catch (error) {
    loadError.value = errorText(error, t('smtp.loadFailed'))
  } finally {
    loading.value = false
  }
}

async function save() {
  if (!form.host.trim() || !form.from_email.trim()) {
    message.warning(t('smtp.required'))
    return
  }
  saving.value = true
  try {
    // 密码留空 = 保留原密文（后端 password=null 语义）；显式清空需后端另传空串，
    // UI 以「输入新密码才更新」为最安全默认。
    const response = await updateOrganizationSmtp(props.orgId, {
      host: form.host.trim(),
      port: Number(form.port) || 587,
      username: form.username.trim() || null,
      password: form.password ? form.password : null,
      from_email: form.from_email.trim(),
      from_name: form.from_name.trim() || null,
      use_tls: form.use_tls,
    })
    hasStoredPassword.value = Boolean(response.data.data.password)
    form.password = ''
    message.success(t('smtp.saved'))
    await load()
  } catch (error) {
    message.error(errorText(error, t('smtp.saveFailed')))
  } finally {
    saving.value = false
  }
}

async function testSend() {
  testing.value = true
  try {
    await testOrganizationSmtp(props.orgId)
    message.success(t('smtp.testSent'))
  } catch (error) {
    message.error(errorText(error, t('smtp.testFailed')))
  } finally {
    testing.value = false
  }
}

async function retry() {
  retrying.value = true
  try {
    const response = await retryNotificationOutbox(props.orgId)
    message.success(t('smtp.retryDone', { count: response.data.data.attempted }))
    await load()
  } catch (error) {
    message.error(errorText(error, t('smtp.retryFailed')))
  } finally {
    retrying.value = false
  }
}

onMounted(load)
</script>
