<template>
  <div class="min-h-screen bg-[#fafafa] dark:bg-gray-950 flex items-center justify-center p-6">
    <n-card class="w-full max-w-md rounded-2xl" data-testid="forgot-password-page">
      <template #header>
        <h1 class="text-xl font-bold text-gray-900 dark:text-white">{{ t('passwordReset.forgotTitle') }}</h1>
      </template>
      <p class="mb-6 text-sm text-gray-500 dark:text-gray-400">{{ t('passwordReset.forgotHint') }}</p>

      <n-form label-placement="top" @submit.prevent="submit">
        <n-form-item :label="t('passwordReset.email')">
          <n-input
            v-model:value="email"
            type="text"
            placeholder="you@example.com"
            data-testid="forgot-email"
            @keyup.enter="submit"
          />
        </n-form-item>
        <n-button
          type="primary"
          block
          :loading="loading"
          data-testid="forgot-submit"
          @click="submit"
        >
          {{ t('passwordReset.sendLink') }}
        </n-button>
      </n-form>

      <n-alert v-if="error" type="error" class="mt-4" :show-icon="true" data-testid="forgot-error">
        {{ error }}
      </n-alert>
      <n-alert v-if="sent" type="success" class="mt-4" :show-icon="true" data-testid="forgot-sent">
        {{ t('passwordReset.genericSent') }}
      </n-alert>

      <div class="mt-6 text-center text-sm">
        <router-link to="/login" class="text-blue-600 hover:underline dark:text-blue-400">
          {{ t('passwordReset.backToLogin') }}
        </router-link>
      </div>
    </n-card>
  </div>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { NAlert, NButton, NCard, NForm, NFormItem, NInput } from 'naive-ui'
import { forgotPassword } from '@/api/auth'

const { t } = useI18n()
const email = ref('')
const loading = ref(false)
const sent = ref(false)
const error = ref('')

function errorText(err: unknown, fallback: string): string {
  const data = (err as { response?: { data?: { message?: string; error_code?: string } } })?.response?.data
  if (data?.error_code === 'SMTP_NOT_CONFIGURED') return t('passwordReset.smtpDisabled')
  return data?.message || fallback
}

async function submit() {
  if (!email.value.trim() || !email.value.includes('@')) {
    error.value = t('passwordReset.emailInvalid')
    return
  }
  loading.value = true
  error.value = ''
  try {
    await forgotPassword(email.value.trim())
    sent.value = true
  } catch (err) {
    sent.value = false
    error.value = errorText(err, t('passwordReset.sendFailed'))
  } finally {
    loading.value = false
  }
}
</script>
