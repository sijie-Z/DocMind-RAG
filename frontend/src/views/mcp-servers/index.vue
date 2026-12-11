<template>
  <div class="mcp-servers-container h-full p-4 lg:p-6 overflow-y-auto" data-testid="mcp-page">
    <div class="bg-white/70 dark:bg-gray-900/70 backdrop-blur-xl rounded-3xl border border-white/20 dark:border-gray-800/30 shadow-2xl shadow-blue-500/10 h-full flex flex-col overflow-hidden">
      <div class="p-6 border-b border-gray-200/50 dark:border-gray-800/50 flex flex-col md:flex-row justify-between items-start md:items-center gap-4 bg-gradient-to-r from-slate-50/30 to-slate-50/30 dark:from-slate-950/10 dark:to-slate-950/10">
        <div>
          <h1 class="text-2xl font-bold bg-clip-text text-transparent bg-gradient-to-r from-blue-600 to-blue-600 dark:from-blue-400 dark:to-blue-400">
            {{ t('menu.mcpServers') }}
          </h1>
          <p class="text-sm text-gray-500 dark:text-gray-400 mt-1">{{ t('mcp.subtitle') }}</p>
        </div>
        <div class="flex flex-wrap items-center gap-3">
          <n-tag v-if="!loadError && data" size="small" round :bordered="false" type="info">
            {{ t('mcp.registeredTools', { n: data.registered_tools }) }}
          </n-tag>
          <n-button
            v-if="canCreate"
            type="primary"
            round
            data-testid="mcp-create"
            class="shadow-lg shadow-blue-500/30 hover:shadow-blue-500/50 transition-all duration-300"
            @click="openCreate"
          >
            <template #icon><n-icon><add-outline /></n-icon></template>
            {{ t('mcp.create') }}
          </n-button>
          <n-button secondary circle class="hover:rotate-180 transition-all duration-500" @click="loadServers">
            <template #icon><n-icon><refresh-outline /></n-icon></template>
          </n-button>
        </div>
      </div>

      <div class="flex-1 p-6 overflow-y-auto">
        <n-spin :show="loading" class="h-full">
          <template #description><span>{{ t('common.loading') }}</span></template>

          <div v-if="loadError" class="flex items-center justify-center h-64" data-testid="mcp-load-error">
            <n-result status="error" :title="t('mcp.loadFailed')" :description="loadErrorMsg">
              <template #footer>
                <n-button type="primary" round @click="loadServers">{{ t('common.refresh') }}</n-button>
              </template>
            </n-result>
          </div>

          <template v-else-if="data">
            <n-alert class="mb-4" type="info" :show-icon="true" :bordered="false">
              {{ t('mcp.manageNotice') }}
            </n-alert>
            <n-alert v-if="!data.started" class="mb-4" type="warning" :show-icon="true" :bordered="false">
              {{ t('mcp.notStarted') }}
            </n-alert>

            <n-empty v-if="data.servers.length === 0" class="py-12" :description="t('mcp.noServers')" data-testid="mcp-empty">
              <template #extra>
                <span class="text-xs text-gray-400">{{ t('mcp.noServersHint') }}</span>
              </template>
            </n-empty>

            <div v-else class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4" data-testid="mcp-list">
              <div
                v-for="srv in data.servers"
                :key="srv.id"
                class="rounded-2xl border border-gray-200/60 dark:border-gray-800/60 bg-white/60 dark:bg-gray-900/40 p-4 flex flex-col gap-3 shadow-sm"
                data-testid="mcp-card"
                :data-server-id="srv.id"
              >
                <div class="flex items-start justify-between gap-2">
                  <div class="min-w-0">
                    <div class="font-semibold truncate flex items-center gap-2">
                      <span class="truncate">{{ srv.name }}</span>
                      <n-tag size="tiny" round :bordered="false" :type="srv.scope === 'global' ? 'info' : 'success'">
                        {{ srv.scope === 'global' ? t('mcp.scopeGlobal') : t('mcp.scopeOrg') }}
                      </n-tag>
                    </div>
                    <n-tag size="tiny" round :bordered="false" class="mt-1">
                      {{ t('mcp.transportLabel') }}: {{ srv.transport }}
                    </n-tag>
                  </div>
                  <n-tag size="small" round :bordered="false" :type="stateTagType(srv.state)">
                    {{ stateText(srv.state) }}
                  </n-tag>
                </div>

                <div class="text-xs text-gray-500 dark:text-gray-400 min-h-[2rem]">
                  {{ srv.description || '—' }}
                </div>

                <div class="flex flex-wrap items-center gap-2 text-xs">
                  <n-tag size="tiny" round :bordered="false" :type="srv.enabled ? 'success' : 'default'">
                    {{ srv.enabled ? t('mcp.enabled') : t('mcp.disabled') }}
                  </n-tag>
                  <span class="text-gray-500 dark:text-gray-400">
                    {{ t('mcp.toolCount', { n: srv.tools }) }}
                  </span>
                  <n-switch
                    v-if="srv.can_manage"
                    size="small"
                    :value="srv.enabled"
                    :loading="busyId === srv.id"
                    @update:value="(value: boolean) => toggleEnabled(srv, value)"
                  />
                </div>

                <div v-if="srv.tool_names.length > 0" class="flex flex-wrap gap-1">
                  <n-tag
                    v-for="tool in srv.tool_names.slice(0, 12)"
                    :key="tool"
                    size="tiny"
                    round
                    :bordered="false"
                    type="info"
                  >
                    {{ tool }}
                  </n-tag>
                  <n-tag v-if="srv.tool_names.length > 12" size="tiny" round :bordered="false">
                    +{{ srv.tool_names.length - 12 }}
                  </n-tag>
                </div>
                <div v-else class="text-xs text-gray-400">{{ t('mcp.noTools') }}</div>

                <div v-if="srv.headers_masked && Object.keys(srv.headers_masked).length" class="flex flex-wrap gap-1">
                  <n-tag v-for="(_, key) in srv.headers_masked" :key="`h-${key}`" size="tiny" round :bordered="false" type="warning">
                    {{ key }}: ••••
                  </n-tag>
                </div>
                <div v-if="srv.secret_state === 'unreadable'" class="text-xs text-amber-600 dark:text-amber-400">
                  {{ t('mcp.secretUnreadable') }}
                </div>

                <n-collapse v-if="srv.can_manage && srv.last_error" :default-expanded-names="[]">
                  <n-collapse-item :title="t('mcp.lastError')" :name="`err-${srv.id}`">
                    <pre class="text-xs whitespace-pre-wrap break-all text-red-500 m-0">{{ srv.last_error }}</pre>
                  </n-collapse-item>
                </n-collapse>

                <div v-if="srv.can_manage || canOrgPolicy(srv)" class="flex flex-wrap items-center gap-2 pt-1">
                  <n-button v-if="srv.can_manage" size="tiny" secondary round :loading="busyId === srv.id" @click="runTest(srv)">
                    {{ t('mcp.test') }}
                  </n-button>
                  <n-button v-if="srv.can_manage" size="tiny" secondary round :loading="busyId === srv.id" @click="runReload(srv)">
                    {{ t('mcp.reload') }}
                  </n-button>
                  <n-button v-if="srv.can_manage" size="tiny" secondary round @click="openEdit(srv)">
                    {{ t('mcp.edit') }}
                  </n-button>
                  <n-button v-if="canOrgPolicy(srv)" size="tiny" secondary round type="info" @click="openOrgPolicy(srv)">
                    {{ t('mcp.orgPolicy') }}
                  </n-button>
                  <n-button size="tiny" secondary round type="info" @click="openAudit(srv)">
                    {{ t('mcp.audit') }}
                  </n-button>
                  <n-popconfirm v-if="srv.can_manage" @positive-click="removeServer(srv)">
                    <template #trigger>
                      <n-button size="tiny" secondary round type="error">{{ t('mcp.delete') }}</n-button>
                    </template>
                    {{ t('mcp.deleteConfirm') }}
                  </n-popconfirm>
                </div>
              </div>
            </div>
          </template>
        </n-spin>
      </div>
    </div>

    <!-- 创建 / 编辑 -->
    <n-modal v-model:show="showForm" preset="card" class="w-[92vw] max-w-3xl" :title="editing ? t('mcp.editTitle') : t('mcp.createTitle')">
      <n-form label-placement="top" :show-require-mark="false">
        <div class="grid grid-cols-1 md:grid-cols-2 gap-x-4">
          <n-form-item :label="t('mcp.name')" required>
            <n-input v-model:value="form.name" placeholder="github" />
          </n-form-item>
          <n-form-item :label="t('mcp.transportLabel')">
            <n-select v-model:value="form.transport" :options="transportOptions" />
          </n-form-item>
        </div>

        <template v-if="form.transport !== 'stdio'">
          <n-form-item :label="t('mcp.url')" required>
            <n-input v-model:value="form.url" placeholder="https://mcp.example.com/mcp" />
          </n-form-item>
        </template>
        <template v-else>
          <n-form-item :label="t('mcp.command')" required>
            <n-input v-model:value="form.command" placeholder="npx" />
          </n-form-item>
          <div class="grid grid-cols-1 md:grid-cols-2 gap-x-4">
            <n-form-item :label="t('mcp.args')">
              <n-input v-model:value="form.argsText" type="textarea" :rows="3" placeholder="-y&#10;pkg" />
            </n-form-item>
            <n-form-item :label="t('mcp.cwd')">
              <n-input v-model:value="form.cwd" :placeholder="t('mcp.optional')" />
            </n-form-item>
          </div>
        </template>

        <div class="grid grid-cols-1 md:grid-cols-2 gap-x-4">
          <n-form-item :label="t('mcp.headers')">
            <n-input
              v-model:value="form.headersText"
              type="textarea"
              :rows="3"
              :placeholder="editing ? t('mcp.keepSecretHint') : 'Authorization=Bearer ...'"
            />
          </n-form-item>
          <n-form-item :label="t('mcp.env')">
            <n-input
              v-model:value="form.envText"
              type="textarea"
              :rows="3"
              :placeholder="editing ? t('mcp.keepSecretHint') : 'GITHUB_TOKEN=...'"
            />
          </n-form-item>
        </div>
        <div v-if="editing" class="flex flex-wrap items-center gap-3 mb-3 text-xs text-gray-500 dark:text-gray-400">
          <span>{{ t('mcp.maskedHint') }}</span>
          <n-tag v-for="(_, key) in editing.headers_masked" :key="`fh-${key}`" size="tiny" round :bordered="false" type="warning">
            {{ key }}: ••••
          </n-tag>
          <n-tag v-for="(_, key) in editing.env_masked" :key="`fe-${key}`" size="tiny" round :bordered="false" type="warning">
            {{ key }}: ••••
          </n-tag>
          <n-checkbox v-model:checked="form.clearSecrets">{{ t('mcp.clearSecrets') }}</n-checkbox>
        </div>

        <n-form-item :label="t('mcp.description')">
          <n-input v-model:value="form.description" type="textarea" :rows="2" />
        </n-form-item>

        <div class="grid grid-cols-1 md:grid-cols-3 gap-x-4">
          <n-form-item :label="t('mcp.timeout')">
            <n-input-number v-model:value="form.timeout" :min="1" :max="600" class="w-full" />
          </n-form-item>
          <n-form-item :label="t('mcp.rateLimit')">
            <n-input-number v-model:value="form.rateLimit" :min="1" :max="1000" class="w-full" />
          </n-form-item>
          <n-form-item v-if="isPlatform" :label="t('mcp.orgId')">
            <n-input-number v-model:value="form.organizationId" :min="1" :placeholder="t('mcp.orgScope')" clearable class="w-full" />
          </n-form-item>
        </div>

        <div v-if="isPlatform || form.transport === 'http' || form.transport === 'sse'" class="flex flex-wrap items-center gap-6 mb-3">
          <n-checkbox v-model:checked="form.verifyTls">{{ t('mcp.verifyTls') }}</n-checkbox>
          <n-checkbox v-if="isPlatform" v-model:checked="form.allowPrivate">{{ t('mcp.allowPrivate') }}</n-checkbox>
          <n-checkbox v-model:checked="form.enabled">{{ t('mcp.enabled') }}</n-checkbox>
        </div>

        <template v-if="form.transport !== 'stdio' && form.organizationId !== null">
          <n-checkbox v-model:checked="form.restrictTools">{{ t('mcp.restrictTools') }}</n-checkbox>
          <n-form-item v-if="form.restrictTools" :label="t('mcp.toolAllowlist')">
            <n-input v-model:value="form.allowlistText" type="textarea" :rows="3" placeholder="echo&#10;search" />
          </n-form-item>
        </template>

        <div class="flex justify-end gap-3 pt-2">
          <n-button @click="showForm = false">{{ t('mcp.cancel') }}</n-button>
          <n-button type="primary" :loading="saving" @click="saveForm">{{ t('mcp.save') }}</n-button>
        </div>
      </n-form>
    </n-modal>

    <!-- 测试连接结果 -->
    <n-modal v-model:show="showTest" preset="card" class="w-[92vw] max-w-2xl" :title="t('mcp.testTools')">
      <template v-if="testResult">
        <n-alert :type="testResult.ok ? 'success' : 'error'" :bordered="false" class="mb-3">
          {{ testResult.ok ? t('mcp.testOk') : t('mcp.testFailed') }}
          <span v-if="testResult.ok" class="ml-2">{{ t('mcp.testLatency', { ms: testResult.latency_ms }) }}</span>
        </n-alert>
        <pre v-if="!testResult.ok && testResult.error" class="text-xs whitespace-pre-wrap break-all text-red-500 mb-3">{{ testResult.error }}</pre>
        <div v-if="testResult.ok" class="text-sm mb-2">{{ t('mcp.discoveredTools', { n: testResult.tool_count }) }}</div>
        <div class="flex flex-wrap gap-1">
          <n-tag v-for="tool in testResult.tools" :key="tool.name" size="small" round :bordered="false" type="info">
            {{ tool.name }}
          </n-tag>
        </div>
      </template>
    </n-modal>

    <!-- 组织策略（全局 server） -->
    <n-modal v-model:show="showOrgPolicy" preset="card" class="w-[92vw] max-w-xl" :title="t('mcp.orgPolicyTitle')">
      <n-form label-placement="top">
        <n-form-item v-if="isPlatform" :label="t('mcp.orgId')" required>
          <n-input-number v-model:value="orgPolicyForm.organizationId" :min="1" class="w-full" />
        </n-form-item>
        <n-form-item :label="t('mcp.orgPolicyEnabled')">
          <n-switch v-model:value="orgPolicyForm.enabled" :disabled="!orgPolicyPlatformEnabled" />
        </n-form-item>
        <n-form-item :label="t('mcp.orgPolicyAllowlist')">
          <n-input v-model:value="orgPolicyForm.allowlistText" type="textarea" :rows="4" placeholder="echo&#10;search" />
        </n-form-item>
        <div class="flex justify-end gap-3">
          <n-button @click="showOrgPolicy = false">{{ t('mcp.cancel') }}</n-button>
          <n-button type="primary" :loading="saving" @click="saveOrgPolicy">{{ t('mcp.save') }}</n-button>
        </div>
      </n-form>
    </n-modal>

    <!-- 出站审计 -->
    <n-drawer v-model:show="showAudit" :width="560" placement="right">
      <n-drawer-content :title="t('mcp.audit')" closable>
        <n-spin :show="auditLoading">
          <n-empty v-if="!auditLoading && auditItems.length === 0" :description="t('mcp.auditEmpty')" />
          <div v-else class="space-y-2">
            <div
              v-for="item in auditItems"
              :key="item.id"
              class="rounded-xl border border-gray-200/60 dark:border-gray-800/60 p-3 text-xs flex flex-col gap-1"
            >
              <div class="flex items-center justify-between gap-2">
                <span class="font-medium truncate">{{ item.tool_name }}</span>
                <n-tag size="tiny" :bordered="false" :type="item.status === 'success' ? 'success' : item.status === 'timeout' ? 'warning' : 'error'">
                  {{ item.status }}
                </n-tag>
              </div>
              <div class="text-gray-500 dark:text-gray-400 flex flex-wrap gap-3">
                <span>{{ item.created_at }}</span>
                <span>{{ t('mcp.auditLatency') }}: {{ item.latency_ms }}ms</span>
                <span v-if="item.error_code">{{ t('mcp.auditErrorCode') }}: {{ item.error_code }}</span>
              </div>
            </div>
          </div>
        </n-spin>
      </n-drawer-content>
    </n-drawer>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { useMessage } from 'naive-ui'
import { AddOutline, RefreshOutline } from '@vicons/ionicons5'
import {
  createMcpServer,
  deleteMcpServer,
  getMcpAudit,
  getMcpServers,
  reloadMcpServer,
  testMcpServer,
  updateMcpEnablement,
  updateMcpServer,
  type McpAuditItem,
  type McpServerItem,
  type McpServerPayload,
  type McpServersData,
  type McpServerState,
  type McpTestResult,
} from '@/api/mcp'
import { extractApiError } from '@/utils/apiError'
import { apiUnwrap } from '@/utils/apiUnwrap'
import {
  NAlert,
  NButton,
  NCheckbox,
  NCollapse,
  NCollapseItem,
  NDrawer,
  NDrawerContent,
  NEmpty,
  NForm,
  NFormItem,
  NIcon,
  NInput,
  NInputNumber,
  NModal,
  NPopconfirm,
  NResult,
  NSelect,
  NSpin,
  NSwitch,
  NTag,
} from 'naive-ui'

const { t, te } = useI18n()
const message = useMessage()

const loading = ref(false)
const saving = ref(false)
const loadError = ref(false)
const loadErrorMsg = ref('')
const data = ref<McpServersData | null>(null)
const busyId = ref<number | null>(null)

const isPlatform = computed(() => data.value?.scope === 'platform')
const canCreate = computed(() => Boolean(data.value?.can_create))

const transportOptions = [
  { label: 'HTTP (streamable)', value: 'http' },
  { label: 'SSE', value: 'sse' },
  { label: 'stdio', value: 'stdio' },
]

// ── 表单 ─────────────────────────────────────────────────────────────

interface FormState {
  name: string
  transport: string
  url: string
  command: string
  argsText: string
  cwd: string
  headersText: string
  envText: string
  description: string
  timeout: number
  rateLimit: number
  verifyTls: boolean
  allowPrivate: boolean
  enabled: boolean
  organizationId: number | null
  restrictTools: boolean
  allowlistText: string
  clearSecrets: boolean
}

const showForm = ref(false)
const editing = ref<McpServerItem | null>(null)
const form = reactive<FormState>(emptyForm())

function emptyForm(): FormState {
  return {
    name: '',
    transport: 'http',
    url: '',
    command: '',
    argsText: '',
    cwd: '',
    headersText: '',
    envText: '',
    description: '',
    timeout: 30,
    rateLimit: 10,
    verifyTls: true,
    allowPrivate: false,
    enabled: false,
    organizationId: null,
    restrictTools: false,
    allowlistText: '',
    clearSecrets: false,
  }
}

function resetForm(next: Partial<FormState> = {}) {
  Object.assign(form, emptyForm(), next)
}

function openCreate() {
  editing.value = null
  resetForm({ organizationId: isPlatform.value ? null : data.value?.organization_id ?? null })
  showForm.value = true
}

function openEdit(srv: McpServerItem) {
  editing.value = srv
  resetForm({
    name: srv.name,
    transport: srv.transport,
    url: srv.url ?? '',
    command: srv.command ?? '',
    argsText: (srv.args ?? []).join('\n'),
    cwd: srv.cwd ?? '',
    description: srv.description ?? '',
    timeout: srv.timeout ?? 30,
    rateLimit: srv.rate_limit ?? 10,
    verifyTls: srv.verify_tls ?? true,
    allowPrivate: srv.allow_private_network ?? false,
    enabled: srv.platform_enabled ?? srv.enabled,
    organizationId: srv.organization_id,
    restrictTools: srv.org_tool_allowlist !== null && srv.org_tool_allowlist !== undefined,
    allowlistText: (srv.org_tool_allowlist ?? []).join('\n'),
    clearSecrets: false,
  })
  showForm.value = true
}

function parseSecretLines(text: string): Record<string, string> | undefined {
  const lines = text
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean)
  if (lines.length === 0) return undefined
  const out: Record<string, string> = {}
  for (const line of lines) {
    const idx = line.indexOf('=')
    if (idx <= 0) throw new Error(line)
    out[line.slice(0, idx).trim()] = line.slice(idx + 1)
  }
  return out
}

function parseList(text: string): string[] {
  return text
    .split(/[\r\n,]+/)
    .map((item) => item.trim())
    .filter(Boolean)
}

async function saveForm() {
  try {
    const payload: McpServerPayload = {
      name: form.name.trim(),
      transport: form.transport,
      description: form.description,
      enabled: form.enabled,
      timeout: form.timeout,
      rate_limit: form.rateLimit,
      verify_tls: form.verifyTls,
    }
    if (form.transport === 'stdio') {
      payload.command = form.command.trim()
      payload.args = form.argsText.split(/\r?\n/).map((arg) => arg.trim()).filter(Boolean)
      payload.cwd = form.cwd.trim() || null
    } else {
      payload.url = form.url.trim()
    }
    if (isPlatform.value) {
      payload.organization_id = form.organizationId
      payload.allow_private_network = form.allowPrivate
    }
    const headers = parseSecretLines(form.headersText)
    const env = parseSecretLines(form.envText)
    if (form.clearSecrets) {
      payload.headers = {}
      payload.env = {}
    } else {
      if (headers) payload.headers = headers
      if (env) payload.env = env
    }
    if (form.organizationId !== null && form.organizationId !== undefined && form.transport !== 'stdio') {
      payload.tool_allowlist = form.restrictTools ? parseList(form.allowlistText) : null
    }

    saving.value = true
    if (editing.value) {
      await updateMcpServer(editing.value.id, payload)
    } else {
      await createMcpServer(payload)
    }
    message.success(t('mcp.saved'))
    showForm.value = false
    await loadServers()
  } catch (error: unknown) {
    message.error(extractApiError(error, t('common.failed')))
  } finally {
    saving.value = false
  }
}

// ── 行操作 ───────────────────────────────────────────────────────────

async function toggleEnabled(srv: McpServerItem, value: boolean) {
  busyId.value = srv.id
  try {
    await updateMcpServer(srv.id, { enabled: value })
    message.success(value ? t('mcp.enabledOk') : t('mcp.disabledOk'))
    await loadServers()
  } catch (error: unknown) {
    message.error(extractApiError(error, t('common.failed')))
  } finally {
    busyId.value = null
  }
}

async function runTest(srv: McpServerItem) {
  busyId.value = srv.id
  try {
    const res = await testMcpServer(srv.id)
    testResult.value = apiUnwrap<McpTestResult>(res)
    showTest.value = true
  } catch (error: unknown) {
    message.error(extractApiError(error, t('mcp.testFailed')))
  } finally {
    busyId.value = null
  }
}

async function runReload(srv: McpServerItem) {
  busyId.value = srv.id
  try {
    const res = await reloadMcpServer(srv.id)
    const result = apiUnwrap<{ ok?: boolean; last_error?: string | null }>(res)
    if (result?.ok === false) {
      message.error(result.last_error || t('mcp.reloadFailed'))
    } else {
      message.success(t('mcp.reloadOk'))
    }
    await loadServers()
  } catch (error: unknown) {
    message.error(extractApiError(error, t('mcp.reloadFailed')))
  } finally {
    busyId.value = null
  }
}

async function removeServer(srv: McpServerItem) {
  try {
    await deleteMcpServer(srv.id)
    message.success(t('mcp.deletedOk'))
    await loadServers()
  } catch (error: unknown) {
    message.error(extractApiError(error, t('common.failed')))
  }
}

// ── 测试结果 ─────────────────────────────────────────────────────────

const showTest = ref(false)
const testResult = ref<McpTestResult | null>(null)

// ── 组织策略 ─────────────────────────────────────────────────────────

const showOrgPolicy = ref(false)
const policyServer = ref<McpServerItem | null>(null)
const orgPolicyForm = reactive({
  organizationId: null as number | null,
  enabled: true,
  allowlistText: '',
})
const orgPolicyPlatformEnabled = ref(true)

function canOrgPolicy(srv: McpServerItem): boolean {
  if (srv.scope !== 'global') return false
  if (isPlatform.value) return true
  return Boolean(data.value?.can_create)
}

function openOrgPolicy(srv: McpServerItem) {
  policyServer.value = srv
  orgPolicyForm.organizationId = isPlatform.value
    ? srv.organization_id
    : (data.value?.organization_id ?? null)
  orgPolicyForm.enabled = srv.org_enabled ?? true
  orgPolicyForm.allowlistText = (srv.org_tool_allowlist ?? []).join('\n')
  orgPolicyPlatformEnabled.value = srv.platform_enabled ?? true
  showOrgPolicy.value = true
}

async function saveOrgPolicy() {
  if (!policyServer.value) return
  try {
    saving.value = true
    await updateMcpEnablement(policyServer.value.id, {
      organization_id: isPlatform.value ? orgPolicyForm.organizationId : null,
      enabled: orgPolicyForm.enabled,
      tool_allowlist: parseList(orgPolicyForm.allowlistText).length
        ? parseList(orgPolicyForm.allowlistText)
        : null,
    })
    message.success(t('mcp.orgPolicySaved'))
    showOrgPolicy.value = false
    await loadServers()
  } catch (error: unknown) {
    message.error(extractApiError(error, t('common.failed')))
  } finally {
    saving.value = false
  }
}

// ── 审计 ─────────────────────────────────────────────────────────────

const showAudit = ref(false)
const auditLoading = ref(false)
const auditItems = ref<McpAuditItem[]>([])

async function openAudit(srv: McpServerItem) {
  showAudit.value = true
  auditLoading.value = true
  auditItems.value = []
  try {
    const res = await getMcpAudit(srv.id, { limit: 50 })
    const page = apiUnwrap<{ items: McpAuditItem[] }>(res)
    auditItems.value = page?.items ?? []
  } catch (error: unknown) {
    message.error(extractApiError(error, t('common.failed')))
  } finally {
    auditLoading.value = false
  }
}

// ── 加载 ─────────────────────────────────────────────────────────────

async function loadServers() {
  loading.value = true
  loadError.value = false
  try {
    const res = await getMcpServers()
    data.value = apiUnwrap<McpServersData>(res)
  } catch (error: unknown) {
    loadError.value = true
    loadErrorMsg.value = extractApiError(error, t('common.failed'))
  } finally {
    loading.value = false
  }
}

function stateText(state: McpServerState): string {
  const key = `mcp.state.${state}`
  return te(key) ? t(key) : state
}

function stateTagType(state: McpServerState): 'success' | 'error' | 'info' | 'warning' | 'default' {
  if (state === 'connected') return 'success'
  if (state === 'dead') return 'error'
  if (state === 'not_connected') return 'warning'
  if (state === 'connecting') return 'info'
  return 'default'
}

onMounted(() => {
  loadServers()
})
</script>
