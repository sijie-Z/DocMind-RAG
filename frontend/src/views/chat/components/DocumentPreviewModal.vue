<template>
  <n-drawer
    v-model:show="show"
    placement="right"
    :width="drawerWidth"
    class="docmind-preview-modal"
    :aria-label="doc?.filename || t('chat.documentPreview')"
  >
    <n-drawer-content
      :title="doc?.filename || t('chat.documentPreview')"
      closable
      :body-content-style="{ display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0, overflow: 'hidden', padding: '16px 20px' }"
    >
      <div class="flex h-full min-h-0 flex-col overflow-hidden">
        <div class="mb-3 flex flex-col gap-2.5 rounded-xl border border-gray-100 bg-gray-50 p-3.5 dark:border-gray-800 dark:bg-gray-900/50">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-2">
              <n-tag size="small" :type="doc?.source === '聊天上传' ? 'info' : 'success'" round>
                {{ doc?.source || t('chat.knowledgeUpload') }}
              </n-tag>
              <n-tag v-if="doc?.file_size" size="small" quaternary round>
                {{ ((doc.file_size as number) / 1024).toFixed(2) }} KB
              </n-tag>
              <n-tag v-if="isPdfDoc && activePage" size="small" quaternary round>
                {{ t('chat.pdfPageBadge', { page: activePage }) }}
              </n-tag>
            </div>
            <div class="flex flex-wrap items-center gap-2">
              <div
                v-if="isPdfDoc"
                data-testid="preview-view-mode"
                class="inline-flex rounded-lg border border-gray-200 bg-white p-0.5 dark:border-gray-700 dark:bg-gray-800"
              >
                <button
                  type="button"
                  data-testid="preview-mode-split"
                  class="rounded-md px-2 py-1 text-xs font-medium transition-colors"
                  :class="viewMode === 'split' ? 'bg-blue-600 text-white' : 'text-gray-600 hover:bg-gray-100 dark:text-gray-300 dark:hover:bg-gray-700'"
                  @click="viewMode = 'split'"
                >
                  {{ t('chat.previewModeSplit') }}
                </button>
                <button
                  type="button"
                  data-testid="preview-mode-pdf"
                  class="rounded-md px-2 py-1 text-xs font-medium transition-colors"
                  :class="viewMode === 'pdf' ? 'bg-blue-600 text-white' : 'text-gray-600 hover:bg-gray-100 dark:text-gray-300 dark:hover:bg-gray-700'"
                  @click="viewMode = 'pdf'"
                >
                  {{ t('chat.previewModePdf') }}
                </button>
                <button
                  type="button"
                  data-testid="preview-mode-text"
                  class="rounded-md px-2 py-1 text-xs font-medium transition-colors"
                  :class="viewMode === 'text' ? 'bg-blue-600 text-white' : 'text-gray-600 hover:bg-gray-100 dark:text-gray-300 dark:hover:bg-gray-700'"
                  @click="viewMode = 'text'"
                >
                  {{ t('chat.previewModeText') }}
                </button>
              </div>
              <div class="text-xs text-gray-400">
                {{ t('chat.uploadedAt') }}: {{ doc?.created_at ? (parseApiDate(doc.created_at)?.toLocaleString() ?? '-') : '-' }}
              </div>
            </div>
          </div>

          <div
            v-if="sectionPath"
            data-testid="preview-section-path"
            class="rounded-md border border-black/[0.06] bg-white px-2.5 py-1 text-xs text-gray-700 dark:border-gray-700 dark:bg-gray-800 dark:text-gray-200"
          >
            <span class="font-medium text-gray-500 dark:text-gray-400">{{ t('chat.sectionPathLabel') }}:</span>
            {{ sectionPath }}
          </div>

          <div v-if="doc?.description" class="text-xs italic text-gray-600 dark:text-gray-400">
            <span class="font-bold not-italic text-gray-800 dark:text-gray-200">{{ t('chat.description') }}：</span>
            {{ doc.description }}
          </div>

          <div v-if="doc?.summary" class="text-xs text-gray-600 dark:text-gray-400">
            <span class="font-bold text-gray-800 dark:text-gray-200">{{ t('chat.contentSummary') }}：</span>
            {{ doc.summary }}
          </div>

          <div v-if="doc?.keywords && doc.keywords.length > 0" class="flex flex-wrap gap-1">
            <n-tag v-for="tag in doc.keywords" :key="tag" size="tiny" quaternary round># {{ tag }}</n-tag>
          </div>
          <div v-else-if="doc?.suggested_tags?.length" class="flex flex-wrap gap-1">
            <n-tag v-for="tag in doc.suggested_tags" :key="tag" size="tiny" quaternary round># {{ tag }}</n-tag>
          </div>
        </div>

        <n-alert
          v-if="content && textProvenance !== 'parser_original' && textProvenance !== 'none'"
          type="warning"
          :bordered="false"
          class="mb-3"
          data-testid="chat-preview-provenance"
        >
          {{ t('chat.previewOriginalUnavailable') }}
        </n-alert>
        <n-alert
          v-if="truncated"
          type="info"
          :bordered="false"
          class="mb-3"
          data-testid="chat-preview-truncated"
        >
          {{ t('chat.previewTruncated') }}
        </n-alert>

        <div
          class="grid min-h-0 flex-1 gap-3 overflow-hidden"
          :class="showPdfPane && showTextPane ? 'grid-cols-1 lg:grid-cols-2' : 'grid-cols-1'"
        >
          <div
            v-if="showPdfPane"
            ref="pdfPaneEl"
            class="flex min-h-0 flex-col overflow-hidden rounded-xl border border-gray-200 bg-gray-100/70 dark:border-gray-700 dark:bg-gray-900/60"
          >
            <div class="flex flex-wrap items-center justify-between gap-2 border-b border-gray-200 bg-white px-3 py-1.5 text-xs dark:border-gray-700 dark:bg-gray-800">
              <div class="flex items-center gap-1.5">
                <n-button
                  size="tiny"
                  secondary
                  data-testid="pdf-page-prev"
                  :disabled="!canPrevPage"
                  @click="emitChangePage(activePage - 1)"
                >
                  {{ t('chat.pdfPrevPage') }}
                </n-button>
                <span class="min-w-[3.5rem] text-center font-medium text-gray-700 dark:text-gray-200">
                  {{ pageCount > 0 ? `${activePage} / ${pageCount}` : activePage }}
                </span>
                <n-button
                  size="tiny"
                  secondary
                  data-testid="pdf-page-next"
                  :disabled="!canNextPage"
                  @click="emitChangePage(activePage + 1)"
                >
                  {{ t('chat.pdfNextPage') }}
                </n-button>
              </div>
              <div class="flex items-center gap-1.5">
                <n-button
                  size="tiny"
                  secondary
                  data-testid="pdf-zoom-out"
                  :disabled="zoom <= 75"
                  @click="zoom = Math.max(75, zoom - 25)"
                >
                  -
                </n-button>
                <span data-testid="pdf-zoom-value" class="min-w-[3rem] text-center text-gray-700 dark:text-gray-200">
                  {{ zoom }}%
                </span>
                <n-button
                  size="tiny"
                  secondary
                  data-testid="pdf-zoom-in"
                  :disabled="zoom >= 150"
                  @click="zoom = Math.min(150, zoom + 25)"
                >
                  +
                </n-button>
              </div>
            </div>

            <div class="flex-1 overflow-auto p-3">
              <n-alert
                v-if="pdfError"
                type="warning"
                :bordered="false"
                class="mb-2"
                data-testid="pdf-render-error"
              >
                {{ pdfError }}
              </n-alert>
              <div
                v-if="!pdfLoading && !pdfError && safePdfDataUrl && visibleBboxes.length === 0"
                data-testid="pdf-no-bbox-hint"
                class="mb-2 rounded-md border border-amber-200 bg-amber-50 px-2.5 py-1.5 text-xs text-amber-800 dark:border-amber-800/50 dark:bg-amber-900/20 dark:text-amber-300"
              >
                {{ t('chat.pdfNoBboxHint') }}
              </div>
              <n-skeleton v-if="pdfLoading" :repeat="8" />
              <div
                v-else-if="safePdfDataUrl"
                data-testid="pdf-bbox-stage"
                class="relative mx-auto inline-block origin-top-left shadow-sm"
                :style="{ width: `${zoom}%` }"
              >
                <img
                  :src="safePdfDataUrl"
                  :alt="t('chat.pdfPageBadge', { page: activePage })"
                  class="block h-auto w-full rounded border border-gray-200 bg-white dark:border-gray-700"
                  draggable="false"
                />
                <div
                  v-for="(box, bIdx) in visibleBboxes"
                  :key="`${box.page}-${bIdx}`"
                  data-testid="pdf-bbox-highlight"
                  class="pointer-events-none absolute rounded-sm border-2 border-amber-500 bg-amber-300/25 dark:border-amber-400 dark:bg-amber-400/25"
                  :style="bboxStyle(box)"
                />
              </div>
              <n-empty v-else-if="!pdfError" :description="t('chat.pdfPageUnavailable')" />
            </div>
          </div>

          <div v-if="showTextPane" class="min-h-0 flex-1 overflow-y-auto pr-2 scrollbar-thin">
            <n-skeleton v-if="loading" :repeat="10" />
            <div v-else-if="content" ref="contentEl" class="markdown-body whitespace-pre-wrap p-2 text-sm leading-relaxed">
              <template v-for="(segment, index) in contentSegments" :key="index">
                <mark
                  v-if="segment.focus"
                  data-testid="chat-preview-focus"
                  class="rounded-sm bg-amber-200/70 px-0.5 text-inherit dark:bg-amber-400/30"
                >{{ segment.text }}</mark>
                <template v-else>{{ segment.text }}</template>
              </template>
            </div>
            <n-empty v-else :description="t('chat.noContent')" />
          </div>
        </div>

        <div
          v-if="downloadError"
          data-testid="download-error"
          role="alert"
          class="mt-3 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700 dark:border-red-800 dark:bg-red-900/30 dark:text-red-300"
        >
          {{ downloadError }}
        </div>
      </div>

      <template #footer>
        <div class="flex flex-wrap justify-end gap-3">
          <n-button secondary data-testid="open-in-document-page" :disabled="!doc?.id" @click="$emit('openInPage')">
            {{ t('chat.openInPage') }}
          </n-button>
          <n-button @click="show = false">{{ t('common.close') }}</n-button>
          <n-button
            type="primary"
            secondary
            data-testid="download-document"
            :loading="downloadLoading"
            :disabled="downloadLoading || !doc?.id"
            @click="$emit('download', doc?.id as string)"
          >
            {{ downloadLoading ? t('chat.downloadPreparing') : t('chat.downloadDocument') }}
          </n-button>
        </div>
      </template>
    </n-drawer-content>
  </n-drawer>
</template>

<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import type { DocumentContent } from '@/api/knowledge'
import type { DocumentPageImage } from '@/api/documentPreview'
import type { AnchorBBox } from '@/types/chat'
import { splitFocusText } from '@/utils/focusText'
import { parseApiDate } from '@/utils/format'
import { NAlert, NButton, NDrawer, NDrawerContent, NEmpty, NSkeleton, NTag } from 'naive-ui'

const { t } = useI18n()

const PNG_BASE64_RE = /^[A-Za-z0-9+/]+={0,2}$/

const props = defineProps<{
  show: boolean
  loading: boolean
  doc?: {
    id?: string
    title?: string
    filename?: string
    file_name?: string
    file_type?: string
    file_size?: number
    source?: string
    created_at?: string
    description?: string
    summary?: string
    keywords?: string[]
    suggested_tags?: string[]
  }
  content: string
  /** 预览内容原文口径；缺失（旧后端/回滚）与未知值一律按不可信处理。 */
  textProvenance?: DocumentContent['text_provenance']
  /** 服务端读取有界：true 时 content 不是全文。 */
  truncated?: boolean
  /** 引用命中的分块原文：在全文里高亮并滚动到该处；找不到时安静降级。 */
  focusText?: string
  downloadLoading?: boolean
  downloadError?: string
  /** Phase 3A: PDF split-pane preview & normalized bbox highlights */
  pageNumber?: number | null
  anchorBboxes?: AnchorBBox[]
  sectionPath?: string | null
  pdfPageImage?: DocumentPageImage | null
  pdfLoading?: boolean
  pdfError?: string
}>()

const emit = defineEmits<{
  'update:show': [value: boolean]
  download: [id?: string]
  openInPage: []
  changePage: [page: number]
}>()

const show = computed({
  get: () => props.show,
  set: (val) => emit('update:show', val)
})

const isPdfDoc = computed(() => {
  const ft = props.doc?.file_type?.toLowerCase()
  const fn = (props.doc?.filename || props.doc?.file_name || '').toLowerCase()
  return ft === 'pdf' || fn.endsWith('.pdf') || Boolean(props.pdfPageImage)
})

const viewMode = ref<'split' | 'pdf' | 'text'>(isPdfDoc.value ? 'split' : 'text')
const zoom = ref(100)

watch(
  [() => props.show, () => props.doc?.id, isPdfDoc],
  () => {
    viewMode.value = isPdfDoc.value ? 'split' : 'text'
    zoom.value = 100
  },
  { immediate: true }
)

const showPdfPane = computed(() => isPdfDoc.value && viewMode.value !== 'text')
const showTextPane = computed(() => !isPdfDoc.value || viewMode.value !== 'pdf')

const drawerWidth = computed(() =>
  isPdfDoc.value && viewMode.value === 'split' ? 'min(94vw, 1120px)' : 'min(92vw, 760px)'
)

const activePage = computed(() => {
  const p = props.pageNumber ?? props.pdfPageImage?.page_number
  return typeof p === 'number' && Number.isInteger(p) && p >= 1 ? p : 1
})

const pageCount = computed(() => {
  const count = props.pdfPageImage?.page_count
  return typeof count === 'number' && Number.isInteger(count) && count >= 1 ? count : 0
})

const canPrevPage = computed(() => activePage.value > 1)
const canNextPage = computed(() => pageCount.value === 0 || activePage.value < pageCount.value)

function emitChangePage(target: number) {
  if (target < 1) return
  if (pageCount.value > 0 && target > pageCount.value) return
  emit('changePage', target)
}

function clamp01(val: unknown): number | null {
  if (typeof val !== 'number' || !Number.isFinite(val)) return null
  if (val < 0) return 0
  if (val > 1) return 1
  return val
}

const visibleBboxes = computed<AnchorBBox[]>(() => {
  const list = props.anchorBboxes
  if (!Array.isArray(list)) return []
  const result: AnchorBBox[] = []
  for (const raw of list) {
    if (!raw || typeof raw !== 'object') continue
    if (typeof raw.page !== 'number' || !Number.isInteger(raw.page) || raw.page !== activePage.value) {
      continue
    }
    const x0 = clamp01(raw.x0)
    const y0 = clamp01(raw.y0)
    const x1 = clamp01(raw.x1)
    const y1 = clamp01(raw.y1)
    if (x0 === null || y0 === null || x1 === null || y1 === null) continue
    const lx0 = Math.min(x0, x1)
    const lx1 = Math.max(x0, x1)
    const ly0 = Math.min(y0, y1)
    const ly1 = Math.max(y0, y1)
    if (lx1 <= lx0 || ly1 <= ly0) continue
    result.push({ page: raw.page, x0: lx0, y0: ly0, x1: lx1, y1: ly1 })
  }
  return result
})

function pct(val: number): string {
  return `${Number((val * 100).toFixed(4))}%`
}

function bboxStyle(box: AnchorBBox): Record<string, string> {
  return {
    left: pct(box.x0),
    top: pct(box.y0),
    width: pct(box.x1 - box.x0),
    height: pct(box.y1 - box.y0),
  }
}

const safePdfDataUrl = computed<string | null>(() => {
  const img = props.pdfPageImage
  if (!img || img.content_type !== 'image/png') return null
  if (typeof img.image_base64 !== 'string') return null
  if (!img.image_base64 || !PNG_BASE64_RE.test(img.image_base64)) return null
  return `data:image/png;base64,${img.image_base64}`
})

const contentEl = ref<HTMLElement | null>(null)
const pdfPaneEl = ref<HTMLElement | null>(null)

interface ContentSegment {
  text: string
  focus: boolean
}

const contentSegments = computed<ContentSegment[]>(() => splitFocusText(props.content, props.focusText))

function scrollBehavior(): ScrollBehavior {
  const reduceMotion =
    typeof window !== 'undefined' &&
    typeof window.matchMedia === 'function' &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches
  return reduceMotion ? 'auto' : 'smooth'
}

watch(
  [() => props.show, () => props.content, () => props.focusText, () => props.loading],
  async () => {
    if (!props.show) return
    await nextTick()
    contentEl.value
      ?.querySelector<HTMLElement>('[data-testid="chat-preview-focus"]')
      ?.scrollIntoView({ block: 'start', behavior: scrollBehavior() })
  },
  { flush: 'post' }
)

watch(
  [() => props.show, safePdfDataUrl, visibleBboxes],
  async () => {
    if (!props.show || !safePdfDataUrl.value || visibleBboxes.value.length === 0) return
    await nextTick()
    pdfPaneEl.value
      ?.querySelector<HTMLElement>('[data-testid="pdf-bbox-highlight"]')
      ?.scrollIntoView({ block: 'center', behavior: scrollBehavior() })
  },
  { flush: 'post' }
)
</script>

<style>
.docmind-preview-modal .n-drawer-body-content-wrapper {
  min-height: 0;
  overflow: hidden;
}
@media (max-width: 1023.98px) {
  .docmind-preview-modal .n-drawer-header__close {
    width: 44px;
    height: 44px;
  }
  .docmind-preview-modal .n-drawer-footer .n-button {
    min-height: 44px;
  }
}
</style>
