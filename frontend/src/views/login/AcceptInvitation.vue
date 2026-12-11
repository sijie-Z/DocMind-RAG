<template>
  <div class="min-h-screen bg-[#fafafa] dark:bg-gray-950 flex items-center justify-center p-6">
    <n-card class="w-full max-w-md rounded-2xl" data-testid="accept-invitation-page">
      <template #header>
        <h1 class="text-xl font-bold text-gray-900 dark:text-white">{{ t('invitations.acceptTitle') }}</h1>
      </template>

      <n-spin :show="loading">
        <n-alert v-if="error" type="error" :show-icon="true" data-testid="accept-error">{{ error }}</n-alert>
        <n-alert v-else-if="done" type="success" :show-icon="true" data-testid="accept-done">
          {{ t('invitations.accepted', { org: organizationName || '' }) }}
          <router-link to="/organizations" class="ml-2 font-semibold underline">
            {{ t('invitations.goToOrg') }}
          </router-link>
        </n-alert>
      </n-spin>

      <div class="mt-6 text-center text-sm">
        <router-link to="/login" class="text-blue-600 hover:underline dark:text-blue-400">
          {{ t('passwordReset.backToLogin') }}
        </router-link>
      </div>
    </n-card>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { NAlert, NCard, NSpin } from 'naive-ui'
import { acceptInvitation } from '@/api/auth'
import { getToken } from '@/utils/auth'

const { t } = useI18n()
const route = useRoute()
const router = useRouter()
const token = computed(() => (typeof route.query.token === 'string' ? route.query.token : ''))
const loading = ref(true)
const error = ref('')
const done = ref(false)
const organizationName = ref('')

function errorText(err: unknown, fallback: string): string {
  const data = (err as { response?: { data?: { message?: string } } })?.response?.data
  return data?.message || fallback
}

onMounted(async () => {
  if (!getToken()) {
    // 未登录：带 redirect 回登录页，登录后回到本页继续接受邀请。
    await router.replace({
      path: '/login',
      query: { redirect: route.fullPath },
    })
    return
  }
  if (!token.value) {
    error.value = t('invitations.invalid')
    loading.value = false
    return
  }
  try {
    const response = await acceptInvitation(token.value)
    organizationName.value = response.data.data.organization_name || ''
    done.value = true
  } catch (err) {
    error.value = errorText(err, t('invitations.invalid'))
  } finally {
    loading.value = false
  }
})
</script>
