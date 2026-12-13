<template>
  <n-card :bordered="false" class="rounded-2xl" data-testid="mfa-settings">
    <template #header>
      <div class="flex items-center gap-2">
        <n-icon :component="ShieldCheckmarkOutline" class="text-blue-600" />
        <span>{{ t('mfa.title') }}</span>
      </div>
    </template>

    <n-spin :show="loading">
      <n-alert v-if="loadError" type="error" class="mb-4" :show-icon="true">
        <div class="flex items-center justify-between gap-4">
          <span>{{ loadError }}</span>
          <n-button size="small" @click="load">{{ t('common.retry') }}</n-button>
        </div>
      </n-alert>

      <template v-if="status">
        <n-alert
          v-if="enforce && !status.enabled"
          type="warning"
          class="mb-4"
          :show-icon="true"
          data-testid="mfa-enforce-banner"
        >
          {{ t('mfa.enforcementBanner') }}
        </n-alert>
        <div class="flex flex-col gap-3">
          <div class="flex flex-wrap items-center gap-3">
            <n-tag :type="status.enabled ? 'success' : 'default'" round>
              {{ status.enabled ? t('mfa.enabled') : t('mfa.disabled') }}
            </n-tag>
            <span v-if="status.enabled" class="text-sm text-gray-500 dark:text-gray-400">
              {{ t('mfa.recoveryRemaining', { count: status.recovery_codes_remaining }) }}
            </span>
          </div>
          <p class="text-sm text-gray-500 dark:text-gray-400">{{ t('mfa.description') }}</p>

          <div v-if="!status.enabled" class="flex gap-2">
            <n-button type="primary" :loading="enrolling" data-testid="mfa-enroll" @click="startEnroll">
              {{ t('mfa.enroll') }}
            </n-button>
          </div>
          <div v-else class="flex flex-wrap gap-2">
            <n-button secondary data-testid="mfa-regenerate" @click="openRegenerate">
              {{ t('mfa.regenerate') }}
            </n-button>
            <n-button
              v-if="!enforce"
              secondary
              type="error"
              data-testid="mfa-disable"
              @click="openDisable"
            >
              {{ t('mfa.disable') }}
            </n-button>
          </div>
        </div>
      </template>
    </n-spin>

    <!-- 绑定流程：secret/URI 只在此弹窗显示一次 -->
    <n-modal
      v-model:show="enrollVisible"
      preset="card"
      :title="t('mfa.enrollTitle')"
      class="max-w-lg"
      :mask-closable="false"
    >
      <div v-if="!recoveryCodes.length" class="space-y-4">
        <p class="text-sm text-gray-600 dark:text-gray-300">{{ t('mfa.scanHint') }}</p>
        <div class="flex justify-center">
          <img v-if="qrDataUrl" :src="qrDataUrl" alt="TOTP QR" class="h-44 w-44 rounded-lg bg-white p-2" />
        </div>
        <n-input :value="enrollSecret" readonly data-testid="mfa-secret">
          <template #prefix>{{ t('mfa.secret') }}</template>
        </n-input>
        <n-input
          v-model:value="verifyCode"
          :placeholder="t('mfa.codePlaceholder')"
          maxlength="6"
          data-testid="mfa-verify-code"
          @keyup.enter="confirmEnroll"
        />
        <n-alert v-if="enrollError" type="error" :show-icon="true">{{ enrollError }}</n-alert>
      </div>
      <div v-else class="space-y-3">
        <n-alert type="warning" :show-icon="true">{{ t('mfa.recoveryOnce') }}</n-alert>
        <div class="grid grid-cols-2 gap-2" data-testid="mfa-recovery-codes">
          <code
            v-for="code in recoveryCodes"
            :key="code"
            class="rounded bg-gray-100 px-2 py-1 text-center text-sm dark:bg-gray-800"
          >{{ code }}</code>
        </div>
      </div>
      <template #footer>
        <div class="flex justify-end gap-2">
          <n-button v-if="recoveryCodes.length" type="primary" @click="finishEnroll">
            {{ t('mfa.savedCodes') }}
          </n-button>
          <template v-else>
            <n-button @click="enrollVisible = false">{{ t('common.cancel') }}</n-button>
            <n-button type="primary" :loading="verifying" data-testid="mfa-verify" @click="confirmEnroll">
              {{ t('mfa.enable') }}
            </n-button>
          </template>
        </div>
      </template>
    </n-modal>

    <!-- 关闭 / 重新生成恢复码：均要求密码 + 当前 TOTP -->
    <n-modal
      v-model:show="secretFormVisible"
      preset="card"
      :title="secretFormMode === 'disable' ? t('mfa.disableTitle') : t('mfa.regenerateTitle')"
      class="max-w-md"
      :mask-closable="false"
    >
      <div class="space-y-4">
        <p class="text-sm text-gray-500 dark:text-gray-400">{{ t('mfa.confirmHint') }}</p>
        <n-input
          v-model:value="confirmPassword"
          type="password"
          show-password-on="click"
          :placeholder="t('mfa.passwordPlaceholder')"
          data-testid="mfa-confirm-password"
        />
        <n-input
          v-model:value="confirmCode"
          :placeholder="t('mfa.codePlaceholder')"
          maxlength="6"
          data-testid="mfa-confirm-code"
        />
        <n-alert v-if="confirmError" type="error" :show-icon="true">{{ confirmError }}</n-alert>
        <div v-if="regeneratedCodes.length" class="grid grid-cols-2 gap-2">
          <code
            v-for="code in regeneratedCodes"
            :key="code"
            class="rounded bg-gray-100 px-2 py-1 text-center text-sm dark:bg-gray-800"
          >{{ code }}</code>
        </div>
      </div>
      <template #footer>
        <div class="flex justify-end gap-2">
          <n-button @click="secretFormVisible = false">{{ t('common.cancel') }}</n-button>
          <n-button
            type="primary"
            :loading="confirming"
            data-testid="mfa-confirm-submit"
            @click="submitSecretForm"
          >
            {{ secretFormMode === 'disable' ? t('mfa.disable') : t('mfa.regenerate') }}
          </n-button>
        </div>
      </template>
    </n-modal>
  </n-card>
</template>

<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { useI18n } from 'vue-i18n'
import { useMessage } from 'naive-ui'
import QRCode from 'qrcode'
import {
  NAlert,
  NButton,
  NCard,
  NIcon,
  NInput,
  NModal,
  NSpin,
  NTag,
} from 'naive-ui'
import { ShieldCheckmarkOutline } from '@vicons/ionicons5'
import {
  getMfaStatus,
  enrollMfa,
  verifyMfa,
  disableMfa,
  regenerateRecoveryCodes,
  type MfaStatus,
} from '@/api/auth'

const { t } = useI18n()
const message = useMessage()
const props = withDefaults(defineProps<{ enforce?: boolean }>(), { enforce: false })
const emit = defineEmits<{ enrolled: [] }>()

const loading = ref(false)
const loadError = ref('')
const status = ref<MfaStatus | null>(null)

const enrolling = ref(false)
const enrollVisible = ref(false)
const enrollSecret = ref('')
const qrDataUrl = ref('')
const verifyCode = ref('')
const verifying = ref(false)
const enrollError = ref('')
const recoveryCodes = ref<string[]>([])

const secretFormVisible = ref(false)
const secretFormMode = ref<'disable' | 'regenerate'>('disable')
const confirmPassword = ref('')
const confirmCode = ref('')
const confirming = ref(false)
const confirmError = ref('')
const regeneratedCodes = ref<string[]>([])

function errorText(error: unknown, fallback: string): string {
  const data = (error as { response?: { data?: { message?: string; detail?: unknown } } })?.response?.data
  if (data?.message) return data.message
  if (typeof data?.detail === 'string') return data.detail
  return fallback
}

async function load() {
  loading.value = true
  loadError.value = ''
  try {
    const response = await getMfaStatus()
    status.value = response.data.data
  } catch (error) {
    loadError.value = errorText(error, t('mfa.loadFailed'))
  } finally {
    loading.value = false
  }
}

async function startEnroll() {
  enrolling.value = true
  enrollError.value = ''
  recoveryCodes.value = []
  try {
    const response = await enrollMfa()
    enrollSecret.value = response.data.data.secret
    qrDataUrl.value = await QRCode.toDataURL(response.data.data.otpauth_uri, { margin: 1, width: 220 })
    verifyCode.value = ''
    enrollVisible.value = true
  } catch (error) {
    message.error(errorText(error, t('mfa.enrollFailed')))
  } finally {
    enrolling.value = false
  }
}

async function confirmEnroll() {
  if (!/^\d{6}$/.test(verifyCode.value.trim())) {
    enrollError.value = t('mfa.codeInvalid')
    return
  }
  verifying.value = true
  enrollError.value = ''
  try {
    const response = await verifyMfa(verifyCode.value.trim())
    recoveryCodes.value = response.data.data.recovery_codes
    message.success(t('mfa.enabledSuccess'))
    await load()
  } catch (error) {
    enrollError.value = errorText(error, t('mfa.verifyFailed'))
  } finally {
    verifying.value = false
  }
}

function finishEnroll() {
  enrollVisible.value = false
  recoveryCodes.value = []
  enrollSecret.value = ''
  qrDataUrl.value = ''
  verifyCode.value = ''
  if (props.enforce) emit('enrolled')
}

function openDisable() {
  secretFormMode.value = 'disable'
  resetSecretForm()
  secretFormVisible.value = true
}

function openRegenerate() {
  secretFormMode.value = 'regenerate'
  resetSecretForm()
  secretFormVisible.value = true
}

function resetSecretForm() {
  confirmPassword.value = ''
  confirmCode.value = ''
  confirmError.value = ''
  regeneratedCodes.value = []
}

async function submitSecretForm() {
  if (!confirmPassword.value || !/^\d{6}$/.test(confirmCode.value.trim())) {
    confirmError.value = t('mfa.codeInvalid')
    return
  }
  confirming.value = true
  confirmError.value = ''
  try {
    if (secretFormMode.value === 'disable') {
      await disableMfa(confirmPassword.value, confirmCode.value.trim())
      message.success(t('mfa.disabledSuccess'))
      secretFormVisible.value = false
    } else {
      const response = await regenerateRecoveryCodes(confirmPassword.value, confirmCode.value.trim())
      regeneratedCodes.value = response.data.data.recovery_codes
      message.success(t('mfa.regeneratedSuccess'))
    }
    await load()
  } catch (error) {
    confirmError.value = errorText(error, t('mfa.confirmFailed'))
  } finally {
    confirming.value = false
  }
}

onMounted(load)
</script>
