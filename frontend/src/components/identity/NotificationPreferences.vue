<template>
  <div
    class="p-4 bg-gray-50 dark:bg-gray-800 rounded-xl space-y-4"
    data-testid="notification-preferences"
  >
    <div>
      <div class="font-medium text-gray-800 dark:text-white">
        {{ t('profile.emailNotificationsTitle') }}
      </div>
      <p class="text-xs text-gray-400 mt-1">{{ t('profile.emailNotificationsDesc') }}</p>
    </div>

    <n-spin :show="loading">
      <div class="space-y-3">
        <div class="flex items-center justify-between p-3 bg-white dark:bg-gray-900/40 rounded-lg">
          <div>
            <div class="text-sm font-medium text-gray-700 dark:text-gray-200">
              {{ t('profile.emailNotifyApproval') }}
            </div>
            <div class="text-xs text-gray-400 mt-0.5">
              {{ t('profile.emailNotifyApprovalDesc') }}
            </div>
          </div>
          <n-switch v-model:value="approvalEnabled" data-testid="notify-approval-switch" />
        </div>

        <div class="flex items-center justify-between p-3 bg-white dark:bg-gray-900/40 rounded-lg">
          <div>
            <div class="text-sm font-medium text-gray-700 dark:text-gray-200">
              {{ t('profile.emailNotifyBudget') }}
            </div>
            <div class="text-xs text-gray-400 mt-0.5">
              {{ t('profile.emailNotifyBudgetDesc') }}
            </div>
          </div>
          <n-switch v-model:value="budgetEnabled" data-testid="notify-budget-switch" />
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-3 pt-2">
        <n-button
          type="primary"
          size="small"
          :loading="saving"
          data-testid="notify-save"
          @click="save"
        >
          {{ t('common.save') }}
        </n-button>
        <n-text v-if="saveMessage" :type="saveOk ? 'success' : 'error'" class="text-sm">
          {{ saveMessage }}
        </n-text>
      </div>
    </n-spin>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { useMessage, NButton, NSpin, NSwitch, NText } from 'naive-ui'
import { getUserSettings } from '@/api/user'
import { useUserStore } from '@/stores/user'

const { t } = useI18n()
const userStore = useUserStore()
const message = useMessage()

const loading = ref(false)
const saving = ref(false)
const approvalEnabled = ref(true)
const budgetEnabled = ref(true)
const saveMessage = ref('')
const saveOk = ref(false)

function applyFlags(data: Record<string, unknown>) {
  // NULL/缺失 = 默认接收；只有显式 false 才是关闭。
  approvalEnabled.value = data.email_notify_approval !== false
  budgetEnabled.value = data.email_notify_budget !== false
}

onMounted(async () => {
  loading.value = true
  try {
    const response = await getUserSettings()
    const raw = response.data as unknown as Record<string, unknown>
    const data = (raw?.data as Record<string, unknown>) ?? raw
    applyFlags(data ?? {})
  } catch {
    // 读取失败时保持默认开启（不误伤既有行为）；保存仍可生效。
  } finally {
    loading.value = false
  }
})

async function save() {
  saving.value = true
  saveMessage.value = ''
  try {
    const result = await userStore.updateSettings({
      email_notify_approval: approvalEnabled.value,
      email_notify_budget: budgetEnabled.value
    })
    saveOk.value = result.success
    saveMessage.value = result.success ? t('common.saveSuccess') : t('common.error')
    if (result.success) {
      message.success(t('common.saveSuccess'))
    }
  } finally {
    saving.value = false
    setTimeout(() => {
      saveMessage.value = ''
    }, 3000)
  }
}
</script>
