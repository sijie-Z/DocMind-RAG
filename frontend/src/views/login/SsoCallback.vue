<template>
  <div class="flex min-h-screen items-center justify-center bg-[#fafafa] p-6 dark:bg-gray-950">
    <div
      class="w-full max-w-md rounded-3xl border border-slate-200/70 bg-white/95 p-8 text-center shadow-xl backdrop-blur dark:border-slate-800 dark:bg-slate-900/90"
    >
      <div class="mx-auto mb-5 flex h-12 w-12 items-center justify-center rounded-2xl bg-blue-700 text-white">
        <DocMindMark :size="28" />
      </div>

      <template v-if="status === 'loading'">
        <n-spin size="medium" data-testid="sso-callback-loading" />
        <p class="mt-4 text-sm text-slate-500 dark:text-slate-400">
          {{ t('sso.callbackProcessing') }}
        </p>
      </template>

      <template v-else-if="status === 'success'">
        <h1 class="text-xl font-bold text-slate-900 dark:text-white">
          {{ t('sso.callbackSuccess') }}
        </h1>
        <p class="mt-2 text-sm text-slate-500 dark:text-slate-400">
          {{ t('sso.callbackRedirecting') }}
        </p>
      </template>

      <template v-else-if="status === 'mfa'">
        <h1 class="text-xl font-bold text-slate-900 dark:text-white">
          {{ useRecovery ? t('login.recoveryCode') : t('login.mfaCode') }}
        </h1>
        <p class="mt-2 text-sm text-slate-500 dark:text-slate-400">
          {{ t('login.mfaRequiredHint') }}
        </p>
        <n-input
          v-model:value="mfaCode"
          class="mt-4"
          :placeholder="
            useRecovery ? t('login.recoveryCodePlaceholder') : t('login.mfaCodePlaceholder')
          "
          data-testid="sso-mfa-code"
          @keyup.enter="submitMfa"
        />
        <p v-if="mfaError" class="mt-2 text-sm text-red-600 dark:text-red-400" data-testid="sso-mfa-error">
          {{ mfaError }}
        </p>
        <n-button
          class="mt-4 w-full"
          type="primary"
          :loading="submitting"
          data-testid="sso-mfa-submit"
          @click="submitMfa"
        >
          {{ t('login.login') }}
        </n-button>
        <n-button text class="mt-3" data-testid="sso-mfa-toggle" @click="toggleRecovery">
          {{ useRecovery ? t('login.useTotp') : t('login.useRecoveryCode') }}
        </n-button>
      </template>

      <template v-else>
        <h1 class="text-xl font-bold text-slate-900 dark:text-white">
          {{ t('sso.callbackFailed') }}
        </h1>
        <p class="mt-2 text-sm text-slate-500 dark:text-slate-400" data-testid="sso-callback-error">
          {{ errorText }}
        </p>
        <n-button class="mt-6" type="primary" data-testid="sso-back-to-login" @click="goLogin">
          {{ t('sso.backToLogin') }}
        </n-button>
      </template>
    </div>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import DocMindMark from '@/components/brand/DocMindMark.vue'
import { useUserStore } from '@/stores/user'
import { resolvePostAuthTarget } from '@/utils/postAuthRedirect'
import { NButton, NInput, NSpin } from 'naive-ui'

const route = useRoute()
const router = useRouter()
const { t } = useI18n()
const userStore = useUserStore()

const status = ref<'loading' | 'success' | 'mfa' | 'error'>('loading')
const errorText = ref('')
const exchangeCode = ref('')
const mfaCode = ref('')
const useRecovery = ref(false)
const mfaError = ref('')
const submitting = ref(false)

const errorMessageKey = (code: string): string => {
  if (code === 'sso_denied') return 'sso.errors.denied'
  if (code === 'sso_state_invalid' || code === 'state_invalid') return 'sso.errors.state'
  if (code === 'email_conflict') return 'sso.errors.conflict'
  if (code === 'email_unverified' || code === 'email_domain_not_allowed') return 'sso.errors.domain'
  if (code === 'sso_invalid_request' || code === 'missing_code') return 'sso.errors.missingCode'
  return 'sso.errors.failed'
}

const applySuccess = async () => {
  status.value = 'success'
  // 批次七十八：组织强制 MFA 且尚未绑定 → 强制绑定引导页（受限会话）。
  if (userStore.userInfo?.mfa_enrollment_required) {
    await router.replace({ name: 'MfaSetup' })
    return
  }
  const target = resolvePostAuthTarget(
    typeof route.query.return_to === 'string' ? route.query.return_to : undefined
  )
  await router.replace(target)
}

const goLogin = () => router.replace({ name: 'Login' })

const toggleRecovery = () => {
  useRecovery.value = !useRecovery.value
  mfaCode.value = ''
  mfaError.value = ''
}

// 批次七十五 H-01：SSO 兑换同样要求 MFA；一次性 code 在第二次请求前保持有效。
const submitMfa = async () => {
  if (submitting.value) return
  if (!mfaCode.value.trim()) {
    mfaError.value = t('login.mfaCodeRequired')
    return
  }
  submitting.value = true
  mfaError.value = ''
  try {
    const result = await userStore.completeSsoLogin(
      exchangeCode.value,
      useRecovery.value
        ? { recovery_code: mfaCode.value.trim() }
        : { totp_code: mfaCode.value.trim() }
    )
    if (result.success) {
      await applySuccess()
      return
    }
    mfaError.value = result.mfaRequired
      ? t('login.mfaRequiredHint')
      : t('sso.errors.failed')
  } finally {
    submitting.value = false
  }
}

onMounted(async () => {
  const error = typeof route.query.error === 'string' ? route.query.error : ''
  const code = typeof route.query.code === 'string' ? route.query.code : ''

  if (error || !code) {
    status.value = 'error'
    errorText.value = t(errorMessageKey(error || 'missing_code'))
    return
  }

  exchangeCode.value = code
  // One-time code exchange happens strictly via POST (token never in URL).
  const result = await userStore.completeSsoLogin(code)
  if (!result.success) {
    if (result.mfaRequired) {
      status.value = 'mfa'
      return
    }
    status.value = 'error'
    // 不直接展示后端/传输层文本（可能是中文或 "Network Error"）；统一四语错误。
    errorText.value = t('sso.errors.failed')
    return
  }

  await applySuccess()
})
</script>
