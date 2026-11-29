<template>
  <n-card :title="t('sso.settingsTitle')" class="mb-6" :bordered="false" data-testid="sso-settings-card">
    <n-alert v-if="disabled" type="info" :show-icon="true" data-testid="sso-disabled-alert">
      {{ t('sso.disabledHint') }}
    </n-alert>

    <template v-else>
      <n-alert v-if="loadError" type="error" :show-icon="true" data-testid="sso-load-error">
        <div class="flex items-center justify-between gap-4">
          <span>{{ loadError }}</span>
          <n-button size="small" data-testid="sso-retry" @click="load">{{ t('common.retry') }}</n-button>
        </div>
      </n-alert>

      <n-spin :show="loading">
        <div v-if="loaded && !loadError" class="min-h-16">
          <div class="mb-4 flex flex-wrap items-center gap-2 text-xs">
            <n-tag :type="config.configured ? 'success' : 'default'" size="small" :bordered="false">
              {{ config.configured ? t('sso.configured') : t('sso.notConfigured') }}
            </n-tag>
            <n-tag v-if="config.client_secret_set" size="small" :bordered="false">
              {{ t('sso.secretStored') }}
            </n-tag>
            <span class="text-slate-400">{{ t('sso.secretReadOnlyHint') }}</span>
          </div>

          <n-form label-placement="left" label-width="180" :show-feedback="false">
            <n-form-item :label="t('sso.fields.issuer')">
              <n-input
                v-model:value="form.issuer"
                :placeholder="t('sso.issuerPlaceholder')"
                clearable
                data-testid="sso-issuer"
              />
            </n-form-item>
            <n-form-item :label="t('sso.fields.clientId')">
              <n-input
                v-model:value="form.clientId"
                :placeholder="t('sso.clientIdPlaceholder')"
                clearable
                data-testid="sso-client-id"
              />
            </n-form-item>
            <n-form-item :label="t('sso.fields.clientSecret')">
              <n-input
                v-model:value="form.clientSecret"
                type="password"
                show-password-on="click"
                :placeholder="config.client_secret_set ? t('sso.secretKeepHint') : t('sso.secretRequiredHint')"
                clearable
                data-testid="sso-client-secret"
              />
            </n-form-item>
            <n-form-item :label="t('sso.fields.enabled')">
              <n-switch v-model:value="form.enabled" data-testid="sso-enabled" />
              <span class="ml-3 text-xs text-slate-400">{{ t('sso.enabledHint') }}</span>
            </n-form-item>
            <n-form-item :label="t('sso.fields.domains')">
              <div class="w-full">
                <n-dynamic-tags v-model:value="form.domains" data-testid="sso-domains" />
                <p class="mt-1 text-xs text-slate-400">{{ t('sso.domainsHint') }}</p>
              </div>
            </n-form-item>
            <n-form-item :label="t('sso.fields.roleClaim')">
              <div class="w-full">
                <n-input
                  v-model:value="form.roleClaim"
                  placeholder="groups"
                  clearable
                  data-testid="sso-role-claim"
                />
                <p class="mt-1 text-xs text-slate-400">{{ t('sso.roleClaimHint') }}</p>
              </div>
            </n-form-item>
            <n-form-item :label="t('sso.fields.groupRoleMapping')">
              <div class="w-full">
                <div
                  v-for="(row, index) in form.mappingRows"
                  :key="index"
                  class="mb-2 flex items-center gap-2"
                  data-testid="sso-mapping-row"
                >
                  <n-input
                    v-model:value="row.group"
                    :placeholder="t('sso.mappingGroupPlaceholder')"
                    data-testid="sso-mapping-group"
                  />
                  <n-select
                    v-model:value="row.role"
                    :options="roleOptions"
                    class="w-36 shrink-0"
                    data-testid="sso-mapping-role"
                  />
                  <n-button
                    quaternary
                    type="error"
                    size="small"
                    data-testid="sso-mapping-remove"
                    @click="removeMappingRow(index)"
                  >
                    {{ t('common.delete') }}
                  </n-button>
                </div>
                <n-button size="small" dashed data-testid="sso-mapping-add" @click="addMappingRow">
                  {{ t('sso.addMapping') }}
                </n-button>
                <p class="mt-1 text-xs text-slate-400">{{ t('sso.mappingHint') }}</p>
              </div>
            </n-form-item>
            <n-form-item :label="t('sso.fields.logoutEnabled')">
              <n-switch v-model:value="form.logoutEnabled" data-testid="sso-logout-enabled" />
              <span class="ml-3 text-xs text-slate-400">{{ t('sso.logoutEnabledHint') }}</span>
            </n-form-item>
          </n-form>
        </div>
      </n-spin>
    </template>

    <template v-if="!disabled && loaded && !loadError" #action>
      <div class="flex flex-wrap justify-end gap-2">
        <n-popconfirm v-if="config.configured" @positive-click="remove">
          <template #trigger>
            <n-button quaternary type="error" :disabled="saving" data-testid="sso-delete">
              {{ t('sso.delete') }}
            </n-button>
          </template>
          {{ t('sso.deleteConfirmContent') }}
        </n-popconfirm>
        <n-button quaternary :disabled="saving" @click="load">{{ t('common.refresh') }}</n-button>
        <n-button type="primary" :loading="saving" data-testid="sso-save" @click="save">
          {{ t('common.save') }}
        </n-button>
      </div>
    </template>
  </n-card>
</template>

<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  deleteOrganizationSso,
  getOrganizationSso,
  updateOrganizationSso,
  type OrganizationSsoConfig,
  type OrganizationSsoUpdate,
  type SsoMappedRole,
} from '@/api/sso'
import { useDedupedMessage } from '@/utils/message'
import { useUserStore } from '@/stores/user'

const { t } = useI18n()
const message = useDedupedMessage()
const userStore = useUserStore()

const organizationId = computed(() => userStore.currentOrgId)
const loading = ref(false)
const saving = ref(false)
const loaded = ref(false)
const disabled = ref(false)
const loadError = ref('')
const config = ref<OrganizationSsoConfig>({
  organization_id: 0,
  available: true,
  configured: false,
  issuer: '',
  client_id: '',
  client_secret_set: false,
  enabled: false,
  domains: [],
  role_claim: 'groups',
  group_role_mapping: {},
  logout_enabled: false,
  updated_at: null,
})

interface MappingRow {
  group: string
  role: SsoMappedRole
}

const form = reactive({
  issuer: '',
  clientId: '',
  clientSecret: '',
  enabled: false,
  domains: [] as string[],
  roleClaim: 'groups',
  mappingRows: [] as MappingRow[],
  logoutEnabled: false,
})

const roleOptions = computed(() => [
  { label: t('sso.roles.orgAdmin'), value: 'org_admin' },
  { label: t('sso.roles.user'), value: 'user' },
])

const addMappingRow = () => {
  form.mappingRows.push({ group: '', role: 'user' })
}

const removeMappingRow = (index: number) => {
  form.mappingRows.splice(index, 1)
}

const applyConfig = (next: OrganizationSsoConfig) => {
  config.value = next
  form.issuer = next.issuer
  form.clientId = next.client_id
  form.clientSecret = ''
  form.enabled = next.enabled
  form.domains = [...next.domains]
  form.roleClaim = next.role_claim || 'groups'
  form.mappingRows = Object.entries(next.group_role_mapping || {}).map(([group, role]) => ({
    group,
    role: role === 'org_admin' ? 'org_admin' : 'user',
  }))
  form.logoutEnabled = next.logout_enabled === true
  loaded.value = true
}

/**
 * 后端 detail 是稳定错误码；把它们映射为四语文案，避免管理员看到裸 code。
 * 未识别错误回退调用方给定的本地化文案。
 */
const errorText = (error: unknown, fallback: string): string => {
  const response = (
    error as { response?: { status?: number; data?: { error_code?: string; detail?: string } } }
  )?.response
  const data = response?.data
  if (data?.error_code === 'SSO_DISABLED') return t('sso.disabledHint')
  const detail = data?.detail
  if (detail === 'role_mapping_invalid' || response?.status === 422) {
    return t('sso.errors.mappingInvalid')
  }
  if (
    detail === 'issuer_invalid' ||
    detail === 'issuer_not_allowed' ||
    detail === 'issuer_private_address' ||
    detail === 'issuer_unresolvable'
  ) {
    return t('sso.errors.config')
  }
  if (detail === 'domain_conflict' || detail === 'domain_invalid') {
    return t('sso.errors.domainConflict')
  }
  if (detail === 'client_secret_required') return t('sso.errors.secretRequired')
  return fallback
}

let loadSeq = 0

const load = async () => {
  if (!organizationId.value) return
  const id = organizationId.value
  const seq = ++loadSeq
  loading.value = true
  loaded.value = false
  loadError.value = ''
  disabled.value = false
  try {
    const response = await getOrganizationSso(id)
    if (seq !== loadSeq) return
    if (response.data.available === false) {
      disabled.value = true
      return
    }
    applyConfig(response.data)
  } catch (error: unknown) {
    if (seq !== loadSeq) return
    const data = (error as { response?: { data?: { error_code?: string } } })?.response?.data
    if (data?.error_code === 'SSO_DISABLED') {
      disabled.value = true
      return
    }
    loadError.value = errorText(error, t('sso.loadFailed'))
  } finally {
    if (seq === loadSeq) loading.value = false
  }
}

const save = async () => {
  // 未成功加载前绝不 PUT：默认空表单会把已有 issuer/域名覆盖掉。
  if (!organizationId.value || !loaded.value || loadError.value) return
  saving.value = true
  try {
    const payload: OrganizationSsoUpdate = {
      issuer: form.issuer.trim(),
      client_id: form.clientId.trim(),
      enabled: form.enabled,
      domains: form.domains.map((domain) => domain.trim()).filter(Boolean),
      role_claim: form.roleClaim.trim() || 'groups',
      group_role_mapping: Object.fromEntries(
        form.mappingRows
          .map((row) => [row.group.trim(), row.role] as const)
          .filter(([group]) => Boolean(group))
      ),
      logout_enabled: form.logoutEnabled,
    }
    // Write-only secret: only send when the admin typed a new value.
    if (form.clientSecret.trim()) {
      payload.client_secret = form.clientSecret.trim()
    }
    const response = await updateOrganizationSso(organizationId.value, payload)
    applyConfig(response.data)
    loadError.value = ''
    message.success(t('sso.saveSuccess'))
  } catch (error: unknown) {
    message.error(errorText(error, t('sso.saveFailed')))
  } finally {
    saving.value = false
  }
}

const remove = async () => {
  if (!organizationId.value || !loaded.value || loadError.value) return
  saving.value = true
  try {
    await deleteOrganizationSso(organizationId.value)
    applyConfig({
      organization_id: organizationId.value,
      available: true,
      configured: false,
      issuer: '',
      client_id: '',
      client_secret_set: false,
      enabled: false,
      domains: [],
      role_claim: 'groups',
      group_role_mapping: {},
      logout_enabled: false,
      updated_at: null,
    })
    loadError.value = ''
    message.success(t('sso.deleteSuccess'))
  } catch (error: unknown) {
    message.error(errorText(error, t('sso.deleteFailed')))
  } finally {
    saving.value = false
  }
}

watch(organizationId, load, { immediate: true })
</script>
