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

    <n-divider />

    <section data-testid="scim-token-section">
      <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
        <h3 class="text-base font-medium">{{ t('scim.title') }}</h3>
        <span class="text-xs text-slate-400">{{ t('scim.subtitle') }}</span>
      </div>
      <p class="mb-3 text-xs text-slate-400" data-testid="scim-groups-hint">
        {{ t('scim.groupsMappingHint') }}
      </p>

      <n-alert v-if="scimDisabled" type="info" :show-icon="true" data-testid="scim-disabled-alert">
        {{ t('scim.disabledHint') }}
      </n-alert>
      <template v-else>
        <n-alert v-if="scimLoadError" type="error" :show-icon="true" data-testid="scim-load-error">
          <div class="flex items-center justify-between gap-4">
            <span>{{ scimLoadError }}</span>
            <n-button size="small" data-testid="scim-retry" @click="loadScimTokens">
              {{ t('common.retry') }}
            </n-button>
          </div>
        </n-alert>
        <n-spin :show="scimLoading">
          <div v-if="scimLoaded && !scimLoadError" class="min-h-16">
            <div class="mb-3 flex flex-wrap items-center gap-2">
              <n-input
                v-model:value="scimName"
                :placeholder="t('scim.namePlaceholder')"
                clearable
                class="max-w-72"
                data-testid="scim-token-name"
              />
              <n-button
                type="primary"
                :loading="scimCreating"
                :disabled="!scimName.trim()"
                data-testid="scim-token-create"
                @click="generateScimToken"
              >
                {{ t('scim.generate') }}
              </n-button>
            </div>
            <n-alert
              v-if="scimPlaintext"
              type="warning"
              :show-icon="true"
              class="mb-3"
              data-testid="scim-token-plaintext"
            >
              <p class="mb-2 text-xs">{{ t('scim.plaintextWarning') }}</p>
              <div class="flex flex-wrap items-center gap-2">
                <code
                  class="break-all rounded bg-slate-100 px-2 py-1 text-xs dark:bg-slate-800"
                  data-testid="scim-token-value"
                >
                  {{ scimPlaintext }}
                </code>
                <n-button size="small" data-testid="scim-token-copy" @click="copyScimPlaintext">
                  {{ t('scim.copy') }}
                </n-button>
              </div>
            </n-alert>
            <n-empty
              v-if="scimTokens.length === 0"
              :description="t('scim.empty')"
              data-testid="scim-token-empty"
            />
            <n-table v-else :bordered="false" :single-line="false" data-testid="scim-token-table">
              <thead>
                <tr>
                  <th>{{ t('scim.columns.name') }}</th>
                  <th>{{ t('scim.columns.prefix') }}</th>
                  <th>{{ t('scim.columns.createdAt') }}</th>
                  <th>{{ t('scim.columns.lastUsedAt') }}</th>
                  <th>{{ t('scim.columns.status') }}</th>
                  <th>{{ t('scim.columns.actions') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="token in scimTokens" :key="token.id" data-testid="scim-token-row">
                  <td>{{ token.name }}</td>
                  <td>
                    <code class="text-xs">{{ token.token_prefix }}…</code>
                  </td>
                  <td class="whitespace-nowrap">
                    {{ formatDateTime(token.created_at, locale) }}
                  </td>
                  <td class="whitespace-nowrap">
                    {{
                      token.last_used_at
                        ? formatDateTime(token.last_used_at, locale)
                        : t('scim.neverUsed')
                    }}
                  </td>
                  <td>
                    <n-tag
                      size="small"
                      :bordered="false"
                      :type="token.revoked_at ? 'default' : 'success'"
                      data-testid="scim-token-status"
                    >
                      {{ token.revoked_at ? t('scim.statusRevoked') : t('scim.statusActive') }}
                    </n-tag>
                  </td>
                  <td>
                    <n-popconfirm
                      v-if="!token.revoked_at"
                      @positive-click="revokeScimTokenRow(token)"
                    >
                      <template #trigger>
                        <n-button
                          quaternary
                          type="error"
                          size="small"
                          data-testid="scim-token-revoke"
                        >
                          {{ t('scim.revoke') }}
                        </n-button>
                      </template>
                      {{ t('scim.revokeConfirm') }}
                    </n-popconfirm>
                    <span v-else class="text-xs text-slate-400">-</span>
                  </td>
                </tr>
              </tbody>
            </n-table>
          </div>
        </n-spin>

        <n-divider />
        <section data-testid="scim-settings-section">
          <h4 class="mb-2 text-sm font-medium">{{ t('scim.mappingTitle') }}</h4>
          <n-alert
            v-if="scimSettingsLoadError"
            type="error"
            :show-icon="true"
            data-testid="scim-settings-load-error"
          >
            <div class="flex items-center justify-between gap-4">
              <span>{{ scimSettingsLoadError }}</span>
              <n-button size="small" data-testid="scim-settings-retry" @click="loadScimSettings">
                {{ t('common.retry') }}
              </n-button>
            </div>
          </n-alert>
          <n-spin :show="scimSettingsLoading">
            <div v-if="scimSettingsLoaded && !scimSettingsLoadError" class="min-h-8">
              <div
                v-for="(row, index) in scimMappingRows"
                :key="index"
                class="mb-2 flex items-center gap-2"
                data-testid="scim-mapping-row"
              >
                <n-input
                  v-model:value="row.group"
                  :placeholder="t('scim.mappingGroupPlaceholder')"
                  data-testid="scim-mapping-group"
                />
                <n-select
                  v-model:value="row.role"
                  :options="roleOptions"
                  class="w-36 shrink-0"
                  data-testid="scim-mapping-role"
                />
                <n-button
                  quaternary
                  type="error"
                  size="small"
                  data-testid="scim-mapping-remove"
                  @click="removeScimMappingRow(index)"
                >
                  {{ t('common.delete') }}
                </n-button>
              </div>
              <n-button
                size="small"
                dashed
                data-testid="scim-mapping-add"
                @click="addScimMappingRow"
              >
                {{ t('scim.addMapping') }}
              </n-button>
              <p class="mt-1 text-xs text-slate-400" data-testid="scim-mapping-fallback-hint">
                {{ t('scim.mappingFallbackHint') }}
              </p>
              <div class="mt-3 flex flex-wrap gap-2">
                <n-button
                  type="primary"
                  size="small"
                  :loading="scimMappingSaving"
                  data-testid="scim-mapping-save"
                  @click="saveScimMapping"
                >
                  {{ t('common.save') }}
                </n-button>
                <n-button
                  size="small"
                  :disabled="scimMappingSaving"
                  data-testid="scim-mapping-clear"
                  @click="clearScimMapping"
                >
                  {{ t('scim.clearMapping') }}
                </n-button>
              </div>
            </div>
          </n-spin>
        </section>
      </template>
    </section>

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
import {
  createScimToken as createScimTokenApi,
  getScimSettings,
  listScimTokens,
  revokeScimToken as revokeScimTokenApi,
  updateScimSettings,
  type ScimSettings,
  type ScimToken,
} from '@/api/scim'
import { copyToClipboard, formatDateTime } from '@/utils/format'
import { useDedupedMessage } from '@/utils/message'
import { useUserStore } from '@/stores/user'
import {
  NAlert,
  NButton,
  NCard,
  NDivider,
  NDynamicTags,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NPopconfirm,
  NSelect,
  NSpin,
  NSwitch,
  NTable,
  NTag
} from 'naive-ui'

const { t, locale } = useI18n()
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

// ── SCIM 2.0 组织令牌（批次二十五）────────────────────────────────────
// 明文只来自创建响应，页面只保留到离开本组件；列表永远只有前缀。
const scimLoading = ref(false)
const scimLoaded = ref(false)
const scimDisabled = ref(false)
const scimLoadError = ref('')
const scimCreating = ref(false)
const scimName = ref('')
const scimTokens = ref<ScimToken[]>([])
const scimPlaintext = ref('')

// 批次三十七：SCIM 组→角色映射（独立于 SSO；未配置时回退 SSO 映射）。
const scimSettingsLoading = ref(false)
const scimSettingsLoaded = ref(false)
const scimSettingsLoadError = ref('')
const scimMappingSaving = ref(false)
const scimMappingRows = ref<MappingRow[]>([])

let scimLoadSeq = 0

const scimErrorStatus = (error: unknown): number | undefined =>
  (error as { response?: { status?: number } })?.response?.status

/** 只保留协议字段：即便响应意外夹带 token/hash，也不进入组件状态。 */
const pickScimToken = (data: ScimToken): ScimToken => ({
  id: data.id,
  name: data.name,
  token_prefix: data.token_prefix,
  created_at: data.created_at,
  last_used_at: data.last_used_at,
  revoked_at: data.revoked_at,
  created_by: data.created_by,
})

const loadScimTokens = async () => {
  if (!organizationId.value) return
  const id = organizationId.value
  const seq = ++scimLoadSeq
  scimLoading.value = true
  scimLoaded.value = false
  scimDisabled.value = false
  scimLoadError.value = ''
  scimTokens.value = []
  scimPlaintext.value = ''
  try {
    const response = await listScimTokens(id)
    if (seq !== scimLoadSeq) return
    scimTokens.value = response.data.items.map(pickScimToken)
    scimLoaded.value = true
  } catch (error: unknown) {
    if (seq !== scimLoadSeq) return
    // 后端门控关闭时令牌 API 一律 404；展示未启用提示而不是红色错误。
    if (scimErrorStatus(error) === 404) {
      scimDisabled.value = true
      return
    }
    scimLoadError.value = t('scim.loadFailed')
  } finally {
    if (seq === scimLoadSeq) scimLoading.value = false
  }
}

const generateScimToken = async () => {
  if (!organizationId.value || !scimLoaded.value || scimLoadError.value) return
  const name = scimName.value.trim()
  if (!name) return
  scimCreating.value = true
  try {
    const response = await createScimTokenApi(organizationId.value, name)
    const { token } = response.data
    scimPlaintext.value = token
    scimTokens.value = [pickScimToken(response.data), ...scimTokens.value]
    scimName.value = ''
    message.success(t('scim.createSuccess'))
  } catch (error: unknown) {
    if (scimErrorStatus(error) === 404) {
      scimDisabled.value = true
      return
    }
    message.error(t('scim.createFailed'))
  } finally {
    scimCreating.value = false
  }
}

const copyScimPlaintext = async () => {
  if (!scimPlaintext.value) return
  const copied = await copyToClipboard(scimPlaintext.value)
  if (copied) message.success(t('scim.copied'))
  else message.error(t('scim.copyFailed'))
}

const revokeScimTokenRow = async (token: ScimToken) => {
  if (!organizationId.value) return
  try {
    await revokeScimTokenApi(organizationId.value, token.id)
    token.revoked_at = new Date().toISOString()
    message.success(t('scim.revokeSuccess'))
  } catch (error: unknown) {
    if (scimErrorStatus(error) === 404) {
      scimDisabled.value = true
      return
    }
    message.error(t('scim.revokeFailed'))
  }
}

// ── SCIM 组→角色映射设置（批次三十七）────────────────────────────────
// 保存时发送全部非空行（组名 trim、角色原样），空列表发送 {}（不启用映射）；
// 清空发送 null。未配置时后端回退到 SSO 映射。
const applyScimSettings = (next: ScimSettings) => {
  scimMappingRows.value = Object.entries(next.group_role_mapping || {}).map(
    ([group, role]) => ({
      group,
      role: role === 'org_admin' ? 'org_admin' : 'user',
    })
  )
  scimSettingsLoaded.value = true
}

const addScimMappingRow = () => {
  scimMappingRows.value.push({ group: '', role: 'user' })
}

const removeScimMappingRow = (index: number) => {
  scimMappingRows.value.splice(index, 1)
}

let scimSettingsLoadSeq = 0

const loadScimSettings = async () => {
  if (!organizationId.value) return
  const id = organizationId.value
  const seq = ++scimSettingsLoadSeq
  scimSettingsLoading.value = true
  scimSettingsLoaded.value = false
  scimSettingsLoadError.value = ''
  scimMappingRows.value = []
  try {
    const response = await getScimSettings(id)
    if (seq !== scimSettingsLoadSeq) return
    applyScimSettings(response.data)
  } catch (error: unknown) {
    if (seq !== scimSettingsLoadSeq) return
    if (scimErrorStatus(error) === 404) {
      scimDisabled.value = true
      return
    }
    scimSettingsLoadError.value = t('scim.mappingLoadFailed')
  } finally {
    if (seq === scimSettingsLoadSeq) scimSettingsLoading.value = false
  }
}

const saveScimMapping = async () => {
  if (!organizationId.value || !scimSettingsLoaded.value || scimSettingsLoadError.value) return
  scimMappingSaving.value = true
  try {
    const mapping = Object.fromEntries(
      scimMappingRows.value
        .map((row) => [row.group.trim(), row.role] as const)
        .filter(([group]) => Boolean(group))
    )
    const response = await updateScimSettings(organizationId.value, mapping)
    applyScimSettings(response.data)
    message.success(t('scim.mappingSaved'))
  } catch (error: unknown) {
    if (scimErrorStatus(error) === 404) {
      scimDisabled.value = true
      return
    }
    message.error(t('scim.mappingSaveFailed'))
  } finally {
    scimMappingSaving.value = false
  }
}

const clearScimMapping = async () => {
  if (!organizationId.value || !scimSettingsLoaded.value || scimSettingsLoadError.value) return
  scimMappingSaving.value = true
  try {
    const response = await updateScimSettings(organizationId.value, null)
    applyScimSettings(response.data)
    message.success(t('scim.mappingCleared'))
  } catch (error: unknown) {
    if (scimErrorStatus(error) === 404) {
      scimDisabled.value = true
      return
    }
    message.error(t('scim.mappingClearFailed'))
  } finally {
    scimMappingSaving.value = false
  }
}

watch(organizationId, load, { immediate: true })
watch(organizationId, loadScimTokens, { immediate: true })
watch(organizationId, loadScimSettings, { immediate: true })
</script>
