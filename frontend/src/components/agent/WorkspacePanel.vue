<template>
  <div class="workspace-panel" data-testid="workspace-panel">
    <div class="ws-header">
      <span class="ws-title">{{ t('workspace.title') }}</span>
      <button class="ws-icon-btn" :title="t('common.refresh')" data-testid="workspace-refresh" @click="load">
        ⟳
      </button>
      <button class="ws-icon-btn" :title="t('common.close')" data-testid="workspace-close" @click="$emit('close')">
        ×
      </button>
    </div>

    <div v-if="!sessionId" class="ws-state" data-testid="workspace-no-session">
      {{ t('workspace.noSession') }}
    </div>
    <template v-else>
      <div class="ws-toolbar">
        <label class="ws-upload" :class="{ disabled: uploadBusy }">
          <input
            ref="fileInput"
            type="file"
            data-testid="workspace-upload-input"
            :disabled="uploadBusy"
            @change="handleUpload"
          />
          <span>{{ uploadBusy ? t('workspace.uploading') : t('workspace.upload') }}</span>
        </label>
        <span class="ws-usage" data-testid="workspace-usage">
          {{ usageLabel }}
        </span>
      </div>

      <div v-if="actionError" class="ws-state ws-error" data-testid="workspace-action-error">
        {{ actionError }}
      </div>
      <div v-if="loading" class="ws-state" data-testid="workspace-loading">{{ t('common.loading') }}</div>
      <div v-else-if="error" class="ws-state ws-error" data-testid="workspace-error">
        {{ t('workspace.loadFailed') }}
      </div>
      <div v-else-if="items.length === 0" class="ws-state" data-testid="workspace-empty">
        {{ t('workspace.empty') }}
      </div>

      <div v-else class="ws-list" data-testid="workspace-list">
        <template v-for="row in rows" :key="row.path">
          <div
            v-if="row.type === 'dir'"
            class="ws-row ws-dir"
            :style="{ paddingLeft: `${8 + row.depth * 12}px` }"
            :data-testid="`workspace-dir-${row.path}`"
            @click="toggleDir(row.path)"
          >
            <span class="ws-caret">{{ collapsed.has(row.path) ? '▸' : '▾' }}</span>
            <span class="ws-dir-name">{{ row.name }}</span>
          </div>
          <div
            v-else
            class="ws-row ws-file"
            :class="{ active: selected?.path === row.path }"
            :style="{ paddingLeft: `${8 + row.depth * 12}px` }"
            :data-testid="`workspace-file-${row.path}`"
            @click="select(row.item)"
          >
            <span class="ws-file-name" :title="row.path">{{ row.name }}</span>
            <span class="ws-file-meta">{{ formatSize(row.item?.size ?? 0) }}</span>
            <span class="ws-file-actions">
              <button
                class="ws-icon-btn"
                :title="t('workspace.download')"
                :data-testid="`workspace-download-${row.path}`"
                @click.stop="download(row.item)"
              >
                ⇩
              </button>
              <button
                class="ws-icon-btn"
                :title="t('workspace.rename')"
                :data-testid="`workspace-rename-${row.path}`"
                @click.stop="startRename(row.item)"
              >
                ✎
              </button>
              <button
                class="ws-icon-btn danger"
                :title="t('workspace.delete')"
                :data-testid="`workspace-delete-${row.path}`"
                @click.stop="remove(row.item)"
              >
                ×
              </button>
            </span>
          </div>
          <div
            v-if="renamingPath === row.path"
            class="ws-rename-line"
            :style="{ paddingLeft: `${8 + row.depth * 12}px` }"
          >
            <input
              v-model="renameValue"
              class="ws-rename-input"
              data-testid="workspace-rename-input"
              @keyup.enter="commitRename(row.item)"
              @keyup.esc="cancelRename"
            />
            <button class="ws-text-btn" data-testid="workspace-rename-confirm" @click="commitRename(row.item)">
              {{ t('common.confirm') }}
            </button>
            <button class="ws-text-btn" data-testid="workspace-rename-cancel" @click="cancelRename">
              {{ t('common.cancel') }}
            </button>
          </div>
        </template>
      </div>

      <div v-if="selected" class="ws-preview" data-testid="workspace-preview">
        <div class="ws-preview-head">
          <span class="ws-preview-title" :title="selected.path">{{ selected.path }}</span>
          <span class="ws-file-meta">{{ formatSize(selected.size) }}</span>
        </div>
        <div v-if="previewLoading" class="ws-state">{{ t('common.loading') }}</div>
        <div v-else-if="previewError" class="ws-state ws-error" data-testid="workspace-preview-error">
          {{ t('workspace.previewFailed') }}
        </div>
        <template v-else>
          <img
            v-if="previewKind === 'image'"
            class="ws-preview-image"
            :src="previewUrl"
            :alt="selected.path"
            data-testid="workspace-preview-image"
          />
          <iframe
            v-else-if="previewKind === 'sandbox'"
            class="ws-preview-frame"
            sandbox="allow-scripts"
            referrerpolicy="no-referrer"
            data-testid="workspace-preview-frame"
            :title="selected.path"
            :srcdoc="previewText"
          />
          <Markdown
            v-else-if="previewKind === 'markdown'"
            :content="previewText"
          />
          <pre v-else-if="previewKind === 'text'" class="ws-preview-text" data-testid="workspace-preview-text">{{
            previewText
          }}</pre>
          <div v-else class="ws-state" data-testid="workspace-preview-unsupported">
            {{ t('workspace.previewUnsupported') }}
          </div>
        </template>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import Markdown from '@/components/common/Markdown.vue'
import { workspacesApi } from '@/api/workspaces'
import { apiUnwrap } from '@/utils/apiUnwrap'
import type { WorkspaceFileItem, WorkspaceUsageSnapshot } from '@/types/workspace'

const props = defineProps<{
  sessionId?: string | null
  refreshKey?: number
}>()

defineEmits<{ close: [] }>()

const { t } = useI18n()

const items = ref<WorkspaceFileItem[]>([])
const usage = ref<WorkspaceUsageSnapshot | null>(null)
const loading = ref(false)
const error = ref(false)
const actionError = ref('')
const uploadBusy = ref(false)
const collapsed = ref<Set<string>>(new Set())

const selected = ref<WorkspaceFileItem | null>(null)
const previewText = ref('')
const previewUrl = ref('')
const previewKind = ref<'text' | 'markdown' | 'image' | 'sandbox' | 'unsupported'>('text')
const previewLoading = ref(false)
const previewError = ref(false)

const renamingPath = ref<string | null>(null)
const renameValue = ref('')

const fileInput = ref<HTMLInputElement | null>(null)

interface Row {
  type: 'dir' | 'file'
  path: string
  name: string
  depth: number
  item?: WorkspaceFileItem
}

interface DirNode {
  name: string
  path: string
  dirs: Map<string, DirNode>
  files: WorkspaceFileItem[]
}

function buildRows(files: WorkspaceFileItem[], collapsedDirs: Set<string>): Row[] {
  const root: DirNode = { name: '', path: '', dirs: new Map(), files: [] }
  for (const item of files) {
    const segments = item.path.split('/')
    let node = root
    for (let i = 0; i < segments.length - 1; i += 1) {
      const name = segments[i]
      const path = segments.slice(0, i + 1).join('/')
      let child = node.dirs.get(name)
      if (!child) {
        child = { name, path, dirs: new Map(), files: [] }
        node.dirs.set(name, child)
      }
      node = child
    }
    node.files.push(item)
  }
  const rows: Row[] = []
  const walk = (node: DirNode, depth: number) => {
    for (const dir of [...node.dirs.values()].sort((a, b) => a.name.localeCompare(b.name))) {
      rows.push({ type: 'dir', path: dir.path, name: dir.name, depth })
      if (!collapsedDirs.has(dir.path)) walk(dir, depth + 1)
    }
    for (const file of [...node.files].sort((a, b) => a.path.localeCompare(b.path))) {
      rows.push({
        type: 'file',
        path: file.path,
        name: file.path.split('/').pop() || file.path,
        depth,
        item: file,
      })
    }
  }
  walk(root, 0)
  return rows
}

const rows = computed(() => buildRows(items.value, collapsed.value))

const usageLabel = computed(() => {
  const session = usage.value?.session
  if (!session) return ''
  const max =
    session.max_bytes === null ? t('workspace.unlimited') : formatSize(session.max_bytes)
  return t('workspace.usageLabel', {
    used: formatSize(session.bytes),
    max,
    files: session.files,
    maxFiles: session.max_files ?? '∞',
  })
})

function formatSize(bytes: number): string {
  if (!bytes || bytes < 1024) return `${bytes || 0} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

function mimeIsImage(mime: string): boolean {
  return mime.split(';')[0].trim().startsWith('image/')
}

function mimeIsMarkdown(mime: string): boolean {
  return mime.split(';')[0].trim() === 'text/markdown'
}

function mimeIsSandbox(mime: string): boolean {
  const base = mime.split(';')[0].trim()
  return base === 'text/html' || base === 'image/svg+xml'
}

function mimeIsText(mime: string): boolean {
  const base = mime.split(';')[0].trim()
  return (
    base.startsWith('text/') ||
    base === 'application/json' ||
    base === 'application/xml' ||
    base === 'application/yaml'
  )
}

function revokePreviewUrl() {
  if (previewUrl.value) {
    URL.revokeObjectURL(previewUrl.value)
    previewUrl.value = ''
  }
}

async function load() {
  if (!props.sessionId) {
    items.value = []
    usage.value = null
    return
  }
  loading.value = true
  error.value = false
  actionError.value = ''
  try {
    const res = await workspacesApi.list(props.sessionId, { limit: 500 })
    const data = apiUnwrap<{ items: WorkspaceFileItem[]; usage: WorkspaceUsageSnapshot }>(res)
    items.value = data?.items || []
    usage.value = data?.usage || null
    if (selected.value) {
      const still = items.value.find((item) => item.path === selected.value?.path)
      if (still) selected.value = still
      else clearPreview()
    }
  } catch {
    error.value = true
    items.value = []
    usage.value = null
  } finally {
    loading.value = false
  }
}

function clearPreview() {
  selected.value = null
  previewText.value = ''
  previewError.value = false
  previewKind.value = 'text'
  revokePreviewUrl()
}

async function select(item: WorkspaceFileItem | undefined) {
  if (!item) return
  selected.value = item
  previewText.value = ''
  previewError.value = false
  revokePreviewUrl()
  previewLoading.value = true
  try {
    const response = await workspacesApi.fetchContent(props.sessionId!, item.path)
    if (!response.ok) {
      previewError.value = true
      return
    }
    if (mimeIsImage(item.mime_type)) {
      const blob = await response.blob()
      previewUrl.value = URL.createObjectURL(blob)
      previewKind.value = 'image'
    } else if (mimeIsText(item.mime_type)) {
      previewText.value = await response.text()
      previewKind.value = mimeIsSandbox(item.mime_type)
        ? 'sandbox'
        : mimeIsMarkdown(item.mime_type)
          ? 'markdown'
          : 'text'
    } else {
      previewKind.value = 'unsupported'
    }
  } catch {
    previewError.value = true
  } finally {
    previewLoading.value = false
  }
}

async function download(item: WorkspaceFileItem | undefined) {
  if (!item) return
  try {
    const response = await workspacesApi.fetchContent(props.sessionId!, item.path)
    if (!response.ok) return
    const blob = await response.blob()
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = item.path.split('/').pop() || 'file'
    document.body.appendChild(anchor)
    anchor.click()
    anchor.remove()
    URL.revokeObjectURL(url)
  } catch {
    actionError.value = t('workspace.actionFailed')
  }
}

function applyError(err: unknown) {
  const code = (err as { response?: { data?: { error_code?: string } } })?.response?.data
    ?.error_code
  if (code === 'WORKSPACE_QUOTA_EXCEEDED' || code === 'PAYLOAD_TOO_LARGE') {
    actionError.value = code === 'PAYLOAD_TOO_LARGE' ? t('workspace.fileTooLarge') : t('workspace.quotaExceeded')
  } else {
    actionError.value = t('workspace.actionFailed')
  }
}

function uploadDir(): string {
  if (!selected.value) return ''
  const parts = selected.value.path.split('/')
  return parts.length > 1 ? parts.slice(0, -1).join('/') + '/' : ''
}

async function handleUpload(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file || !props.sessionId) return
  uploadBusy.value = true
  actionError.value = ''
  try {
    await workspacesApi.upload(props.sessionId, file, `${uploadDir()}${file.name}`)
    await load()
  } catch (err) {
    applyError(err)
  } finally {
    uploadBusy.value = false
    input.value = ''
  }
}

function toggleDir(path: string) {
  const next = new Set(collapsed.value)
  if (next.has(path)) next.delete(path)
  else next.add(path)
  collapsed.value = next
}

function startRename(item: WorkspaceFileItem | undefined) {
  if (!item) return
  renamingPath.value = item.path
  renameValue.value = item.path.split('/').pop() || item.path
}

function cancelRename() {
  renamingPath.value = null
  renameValue.value = ''
}

async function commitRename(item: WorkspaceFileItem | undefined) {
  if (!item) return
  const name = renameValue.value.trim()
  if (!name || !props.sessionId) return
  const segments = item.path.split('/')
  segments[segments.length - 1] = name
  const newPath = segments.join('/')
  if (newPath === item.path) {
    cancelRename()
    return
  }
  try {
    await workspacesApi.rename(props.sessionId, item.path, newPath)
    cancelRename()
    await load()
  } catch (err) {
    applyError(err)
  }
}

async function remove(item: WorkspaceFileItem | undefined) {
  if (!item) return
  if (!props.sessionId) return
  const confirmed =
    typeof window === 'undefined' || typeof window.confirm !== 'function'
      ? true
      : window.confirm(t('workspace.deleteConfirm', { path: item.path }))
  if (!confirmed) return
  try {
    await workspacesApi.remove(props.sessionId, item.path)
    if (selected.value?.path === item.path) clearPreview()
    await load()
  } catch (err) {
    applyError(err)
  }
}

watch(
  () => props.refreshKey,
  (next, prev) => {
    if (next !== prev) load()
  },
)

watch(
  () => props.sessionId,
  () => {
    clearPreview()
    load()
  },
  { immediate: true },
)

onBeforeUnmount(revokePreviewUrl)

// 测试/宿主需要直接驱动上传守卫（DOM 在 sessionId 清空后已卸载）。
defineExpose({ handleUpload })
</script>

<style scoped>
.workspace-panel {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  background: var(--bg-primary, #ffffff);
  border-left: 1px solid var(--border-color, #e5e7eb);
  color: var(--text-primary, #111827);
}

.dark .workspace-panel {
  background: var(--bg-primary-dark, #111827);
  border-color: var(--border-color-dark, #1e293b);
  color: var(--text-primary-dark, #f9fafb);
}

.ws-header {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 12px;
  border-bottom: 1px solid var(--border-color, #e5e7eb);
}

.dark .ws-header {
  border-color: var(--border-color-dark, #1e293b);
}

.ws-title {
  flex: 1;
  font-weight: 600;
  font-size: 14px;
}

.ws-icon-btn {
  border: none;
  background: transparent;
  color: var(--text-secondary, #6b7280);
  cursor: pointer;
  border-radius: 6px;
  padding: 2px 6px;
  font-size: 14px;
  line-height: 1.2;
}

.ws-icon-btn:hover {
  background: var(--bg-tertiary, #f3f4f6);
  color: var(--text-primary, #111827);
}

.dark .ws-icon-btn:hover {
  background: var(--bg-tertiary-dark, #1f2937);
  color: var(--text-primary-dark, #f9fafb);
}

.ws-icon-btn.danger:hover {
  color: #dc2626;
}

.ws-toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--border-color, #e5e7eb);
}

.dark .ws-toolbar {
  border-color: var(--border-color-dark, #1e293b);
}

.ws-upload {
  position: relative;
  overflow: hidden;
  display: inline-flex;
  align-items: center;
  border: 1px solid var(--border-color, #d1d5db);
  border-radius: 6px;
  padding: 4px 10px;
  font-size: 12px;
  cursor: pointer;
}

.ws-upload.disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.ws-upload input {
  position: absolute;
  inset: 0;
  opacity: 0;
  cursor: pointer;
}

.ws-usage {
  margin-left: auto;
  font-size: 11px;
  color: var(--text-tertiary, #9ca3af);
  white-space: nowrap;
}

.ws-state {
  padding: 16px 12px;
  font-size: 13px;
  color: var(--text-secondary, #6b7280);
}

.ws-error {
  color: #dc2626;
}

.ws-list {
  flex: 1;
  min-height: 120px;
  overflow-y: auto;
  padding: 4px 0;
}

.ws-row {
  display: flex;
  align-items: center;
  gap: 6px;
  padding-top: 5px;
  padding-bottom: 5px;
  padding-right: 8px;
  font-size: 13px;
  cursor: pointer;
}

.ws-row:hover {
  background: var(--bg-tertiary, #f9fafb);
}

.dark .ws-row:hover {
  background: var(--bg-tertiary-dark, #1f2937);
}

.ws-file.active {
  background: var(--bg-accent, #eff6ff);
  color: #1d4ed8;
}

.dark .ws-file.active {
  background: #172554;
  color: #bfdbfe;
}

.ws-caret {
  width: 12px;
  color: var(--text-tertiary, #9ca3af);
}

.ws-dir-name {
  font-weight: 500;
}

.ws-file-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  flex: 1;
}

.ws-file-meta {
  font-size: 11px;
  color: var(--text-tertiary, #9ca3af);
  white-space: nowrap;
}

.ws-file-actions {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  opacity: 0.35;
}

.ws-row:hover .ws-file-actions,
.ws-file.active .ws-file-actions {
  opacity: 1;
}

.ws-rename-line {
  display: flex;
  align-items: center;
  gap: 6px;
  padding-top: 4px;
  padding-bottom: 4px;
  padding-right: 8px;
}

.ws-rename-input {
  flex: 1;
  min-width: 0;
  border: 1px solid var(--border-color, #d1d5db);
  border-radius: 4px;
  padding: 3px 6px;
  font-size: 12px;
  background: transparent;
  color: inherit;
}

.ws-text-btn {
  border: none;
  background: transparent;
  color: #2563eb;
  font-size: 12px;
  cursor: pointer;
}

.ws-preview {
  border-top: 1px solid var(--border-color, #e5e7eb);
  max-height: 45%;
  overflow-y: auto;
  padding: 8px 12px 12px;
}

.dark .ws-preview {
  border-color: var(--border-color-dark, #1e293b);
}

.ws-preview-head {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 6px;
}

.ws-preview-title {
  font-size: 12px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ws-preview-text {
  margin: 0;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-word;
}

.ws-preview-image {
  max-width: 100%;
  max-height: 240px;
  object-fit: contain;
}

.ws-preview-frame {
  width: 100%;
  height: 240px;
  border: 1px solid var(--border-color, #e5e7eb);
  border-radius: 6px;
  background: #ffffff;
}

@media (max-width: 1024px) {
  .workspace-panel {
    width: 100%;
    max-height: 360px;
    border-left: none;
    border-top: 1px solid var(--border-color, #e5e7eb);
  }

  .dark .workspace-panel {
    border-top-color: var(--border-color-dark, #1e293b);
  }
}
</style>
