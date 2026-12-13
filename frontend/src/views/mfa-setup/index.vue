<template>
  <div
    class="flex min-h-screen items-start justify-center bg-gradient-to-br from-slate-50 via-white to-blue-50 p-6 dark:from-gray-950 dark:via-gray-900 dark:to-slate-950"
    data-testid="mfa-setup-page"
  >
    <div class="w-full max-w-2xl">
      <n-card :bordered="false" class="rounded-2xl">
        <template #header>
          <div class="flex items-center gap-2">
            <n-icon :component="ShieldCheckmarkOutline" class="text-amber-500" />
            <span>{{ t('mfa.enforcementTitle') }}</span>
          </div>
        </template>
        <p class="mb-4 text-sm text-gray-600 dark:text-gray-300">
          {{ t('mfa.enforcementDescription') }}
        </p>
        <MfaSettings enforce @enrolled="onEnrolled" />
        <div class="mt-4 flex justify-end">
          <n-button quaternary data-testid="mfa-setup-logout" @click="onLogout">
            {{ t('mfa.switchAccount') }}
          </n-button>
        </div>
      </n-card>
    </div>
  </div>
</template>

<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import { useRouter } from 'vue-router'
import { useMessage, NCard, NButton, NIcon } from 'naive-ui'
import { ShieldCheckmarkOutline } from '@vicons/ionicons5'
import MfaSettings from '@/components/identity/MfaSettings.vue'
import { useUserStore } from '@/stores/user'

const { t } = useI18n()
const router = useRouter()
const message = useMessage()
const userStore = useUserStore()

// MfaSettings 在用户保存恢复码后触发（此时绑定已启用）；后端按 DB 实时
// 状态解除受限会话，本地标记同步清除后进入业务页。
const onEnrolled = async () => {
  userStore.clearMfaEnrollmentRequired()
  message.success(t('mfa.enrollmentComplete'))
  await router.replace({ name: 'Dashboard' })
}

const onLogout = async () => {
  await userStore.logout({ navigate: false })
  await router.replace({ name: 'Login' })
}
</script>
