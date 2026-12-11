<template>
  <div class="space-y-4" data-testid="invitation-manager">
    <div class="flex flex-col gap-3 sm:flex-row sm:items-end">
      <n-form-item :label="t('invitations.email')" class="flex-1">
        <n-input
          v-model:value="newEmail"
          placeholder="teammate@example.com"
          data-testid="invitation-email"
          @keyup.enter="sendInvite"
        />
      </n-form-item>
      <n-form-item :label="t('invitations.role')">
        <n-select
          v-model:value="newRole"
          :options="roleOptions"
          style="width: 140px"
          data-testid="invitation-role"
        />
      </n-form-item>
      <n-button type="primary" :loading="sending" data-testid="invitation-send" @click="sendInvite">
        {{ t('invitations.send') }}
      </n-button>
    </div>

    <n-alert v-if="error" type="error" :show-icon="true">
      <div class="flex items-center justify-between gap-4">
        <span>{{ error }}</span>
        <n-button size="small" @click="load">{{ t('common.retry') }}</n-button>
      </div>
    </n-alert>

    <n-spin :show="loading">
      <n-data-table
        size="small"
        :bordered="false"
        :columns="columns"
        :data="invitations"
        :row-key="(row: OrgInvitation) => row.id"
        :pagination="false"
        data-testid="invitation-table"
      />
    </n-spin>
  </div>
</template>

<script setup lang="ts">
import { computed, h, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { useMessage } from 'naive-ui'
import {
  NAlert,
  NButton,
  NDataTable,
  NFormItem,
  NInput,
  NSelect,
  NSpin,
  NTag,
  type DataTableColumns,
} from 'naive-ui'
import {
  createOrganizationInvitation,
  getOrganizationInvitations,
  revokeOrganizationInvitation,
  type OrgInvitation,
} from '@/api/organization'

const props = defineProps<{ orgId: number }>()
const { t } = useI18n()
const message = useMessage()

const loading = ref(false)
const sending = ref(false)
const error = ref('')
const invitations = ref<OrgInvitation[]>([])
const newEmail = ref('')
const newRole = ref<'member' | 'admin'>('member')

const roleOptions = computed(() => [
  { label: t('invitations.roleMember'), value: 'member' },
  { label: t('invitations.roleAdmin'), value: 'admin' },
])

function errorText(err: unknown, fallback: string): string {
  const data = (err as { response?: { data?: { message?: string } } })?.response?.data
  return data?.message || fallback
}

const statusType = (status: OrgInvitation['status']) =>
  status === 'accepted'
    ? 'success'
    : status === 'pending'
      ? 'info'
      : status === 'expired'
        ? 'warning'
        : 'default'

const columns = computed<DataTableColumns<OrgInvitation>>(() => [
  { title: t('invitations.email'), key: 'email', ellipsis: { tooltip: true } },
  { title: t('invitations.role'), key: 'role' },
  {
    title: t('invitations.status'),
    key: 'status',
    render: (row) =>
      h(NTag, { size: 'small', type: statusType(row.status) }, { default: () => t(`invitations.statuses.${row.status}`) }),
  },
  {
    title: t('invitations.actions'),
    key: 'actions',
    render: (row) =>
      h('div', { class: 'flex gap-1' }, [
        row.status !== 'accepted'
          ? h(
              NButton,
              {
                size: 'tiny',
                quaternary: true,
                onClick: () => resend(row),
              },
              { default: () => t('invitations.resend') }
            )
          : null,
        row.status === 'pending'
          ? h(
              NButton,
              {
                size: 'tiny',
                quaternary: true,
                type: 'error',
                onClick: () => revoke(row),
              },
              { default: () => t('invitations.revoke') }
            )
          : null,
      ]),
  },
])

async function load() {
  loading.value = true
  error.value = ''
  try {
    const response = await getOrganizationInvitations(props.orgId)
    invitations.value = response.data.data.items
  } catch (err) {
    error.value = errorText(err, t('invitations.loadFailed'))
  } finally {
    loading.value = false
  }
}

async function sendInvite() {
  const email = newEmail.value.trim()
  if (!email || !email.includes('@')) {
    message.warning(t('invitations.emailInvalid'))
    return
  }
  sending.value = true
  try {
    const response = await createOrganizationInvitation(props.orgId, {
      email,
      role: newRole.value,
    })
    message.success(
      response.data.data.email_queued === false
        ? t('invitations.savedNoEmail')
        : t('invitations.sent')
    )
    newEmail.value = ''
    await load()
  } catch (err) {
    message.error(errorText(err, t('invitations.sendFailed')))
  } finally {
    sending.value = false
  }
}

async function resend(row: OrgInvitation) {
  try {
    await createOrganizationInvitation(props.orgId, { email: row.email, role: row.role })
    message.success(t('invitations.resent'))
    await load()
  } catch (err) {
    message.error(errorText(err, t('invitations.sendFailed')))
  }
}

async function revoke(row: OrgInvitation) {
  try {
    await revokeOrganizationInvitation(props.orgId, row.id)
    message.success(t('invitations.revoked'))
    await load()
  } catch (err) {
    message.error(errorText(err, t('invitations.revokeFailed')))
  }
}

onMounted(load)
</script>
