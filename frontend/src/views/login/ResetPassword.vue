<template>
  <div class="min-h-screen bg-[#fafafa] dark:bg-gray-950 flex items-center justify-center p-6">
    <n-card class="w-full max-w-md rounded-2xl" data-testid="reset-password-page">
      <template #header>
        <h1 class="text-xl font-bold text-gray-900 dark:text-white">{{ t('passwordReset.resetTitle') }}</h1>
      </template>

      <n-alert v-if="!token" type="error" :show-icon="true" data-testid="reset-invalid-token">
        {{ t('passwordReset.invalidToken') }}
      </n-alert>

      <template v-else>
        <p class="mb-6 text-sm text-gray-500 dark:text-gray-400">{{ t('passwordReset.resetHint') }}</p>
        <n-form label-placement="top" @submit.prevent="submit">
          <n-form-item :label="t('passwordReset.newPassword')">
            <n-input
              v-model:value="password"
              type="password"
              show-password-on="click"
              data-testid="reset-password"
            />
          </n-form-item>
          <n-form-item :label="t('passwordReset.confirmPassword')">
            <n-input
              v-model:value="confirm"
              type="password"
              show-password-on="click"
              data-testid="reset-password-confirm"
              @keyup.enter="submit"
            />
          </n-form-item>
          <n-button type="primary" block :loading="loading" data-testid="reset-submit" @click="submit">
            {{ t('passwordReset.submit') }}
          </n-button>
        </n-form>
        <n-alert v-if="error" type="error" class="mt-4" :show-icon="true" data-testid="reset-error">
          {{ error }}
        </n-alert>
        <n-alert v-if="done" type="success" class="mt-4" :show-icon="true" data-testid="reset-done">
          {{ t('passwordReset.resetSuccess') }}
          <router-link to="/login" class="ml-2 font-semibold underline">{{ t('passwordReset.backToLogin') }}</router-link>
        </n-alert>
      </template>
    </n-card>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { NAlert, NButton, NCard, NForm, NFormItem, NInput } from 'naive-ui'
import { resetPassword } from '@/api/auth'

const { t } = useI18n()
const route = useRoute()
const token = computed(() => (typeof route.query.token === 'string' ? route.query.token : ''))
const password = ref('')
const confirm = ref('')
const loading = ref(false)
const error = ref('')
const done = ref(false)

function errorText(err: unknown, fallback: string): string {
  const data = (err as { response?: { data?: { message?: string } } })?.response?.data
  return data?.message || fallback
}

async function submit() {
  if (password.value.length < 8) {
    error.value = t('passwordReset.passwordTooShort')
    return
  }
  if (password.value !== confirm.value) {
    error.value = t('passwordReset.passwordMismatch')
    return
  }
  loading.value = true
  error.value = ''
  try {
    await resetPassword(token.value, password.value)
    done.value = true
  } catch (err) {
    error.value = errorText(err, t('passwordReset.resetFailed'))
  } finally {
    loading.value = false
  }
}
</script>
