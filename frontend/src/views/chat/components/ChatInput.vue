<template>
  <footer class="absolute bottom-0 left-0 right-0 z-10 px-4 pb-3 pt-2 sm:px-6 md:pb-4 bg-gradient-to-t from-[#f5f5f7] via-[#f5f5f7]/95 to-transparent dark:from-gray-950 dark:via-gray-950/95 transition-colors duration-300">
    <div class="max-w-3xl mx-auto relative">
      <!-- Stop generation button（仅生成期间/最短可见窗口内渲染；E2E 以 count=0 判定已结束） -->
      <div
        v-if="showStopAffordance"
        class="absolute -top-12 left-1/2 -translate-x-1/2 z-20 pointer-events-auto"
      >
        <n-button
          round
          size="small"
          data-testid="chat-stop"
          class="!bg-white/95 dark:!bg-gray-800/95 border border-black/[0.08] dark:border-gray-700 shadow-[0_4px_16px_rgba(0,0,0,0.10)] text-[#d70015] backdrop-blur-md"
          @click="$emit('stopGeneration')"
        >
          <template #icon><n-icon><StopCircleOutline /></n-icon></template>
          {{ t('chat.stopGenerating') }}
        </n-button>
      </div>

      <div class="composer-card bg-white dark:bg-gray-800 rounded-[20px] shadow-[0_4px_20px_rgba(0,0,0,0.05)] border border-black/[0.08] dark:border-gray-700 p-2.5 transition-all duration-200 focus-within:shadow-[0_6px_24px_rgba(0,113,227,0.10)] focus-within:border-[#0071e3]/45 dark:focus-within:border-primary-700">
        <!-- Attached files -->
        <div v-if="attachedFiles.length > 0" class="flex flex-wrap gap-2 px-3 pt-2 items-center">
          <div v-for="(file, index) in attachedFiles" :key="index"
            class="flex items-center gap-1.5 px-2.5 py-1 rounded-full border text-xs transition-all duration-300"
            :class="file.status === 'done'
              ? 'bg-green-50 border-green-200 text-green-600 dark:bg-green-900/30 dark:border-green-800/50 dark:text-green-400'
              : file.status === 'error'
               ? 'bg-red-50 border-red-200 text-red-600 dark:bg-red-900/30 dark:border-red-800/50 dark:text-red-400'
               : 'bg-gray-50 border-gray-200 text-gray-500 dark:bg-gray-800 dark:border-gray-700 animate-pulse'"
          >
            <n-icon size="14">
              <DocumentTextOutline v-if="file.name.endsWith('.pdf')" />
              <DocumentOutline v-else />
            </n-icon>
            <span class="truncate max-w-[120px]" :title="file.name">{{ file.name }}</span>

            <span v-if="file.status === 'uploading'" class="ml-1 text-[10px] text-gray-400 flex items-center gap-1">
              <n-icon size="10"><CloudUploadOutline /></n-icon>
              {{ t('chat.fileUploading') }}
            </span>
            <span v-else-if="file.status === 'parsing'" class="ml-1 text-[10px] text-amber-500 flex items-center gap-1">
              <n-spin :size="10" stroke="currentColor" />
              {{ file.statusDetail || t('chat.fileParsing') }}
            </span>
            <span v-else-if="file.status === 'indexing'" class="ml-1 text-[10px] text-blue-500 flex items-center gap-1">
              <n-spin :size="10" stroke="currentColor" />
              {{ file.statusDetail || t('chat.fileIndexing') }}
            </span>
            <span v-else-if="file.status === 'done'" class="ml-1 text-[10px] text-green-500 flex items-center gap-1">
              <n-icon size="10"><CheckmarkCircleOutline /></n-icon>
              {{ file.statusDetail || t('chat.fileCompleted') }}
            </span>
            <span v-else-if="file.status === 'error'" class="ml-1 text-[10px] flex items-center gap-1">
              <n-icon size="12" class="flex-shrink-0"><CloseCircleOutline /></n-icon>
              <span class="truncate max-w-[80px]" :title="file.errorMsg">{{ file.errorMsg || t('chat.fileFailed') }}</span>
            </span>

            <button @click.stop="$emit('removeAttachment', index)" class="ml-1 hover:text-red-500 transition-colors p-0.5 rounded-full hover:bg-red-50 dark:hover:bg-red-900/20">
              <n-icon size="14"><CloseOutline /></n-icon>
            </button>
          </div>

          <div v-if="attachedFileIds.length > 0" class="ml-auto pr-2 flex items-center gap-2">
            <n-tooltip trigger="hover">
              <template #trigger>
                <div class="flex items-center gap-2 bg-amber-50 dark:bg-amber-900/20 px-3 py-1.5 rounded-lg border border-amber-200 dark:border-amber-800/50 hover:border-amber-400 dark:hover:border-amber-600 transition-colors">
                  <n-icon size="14" class="text-amber-600 dark:text-amber-400"><ShieldOutline /></n-icon>
                  <span class="text-[11px] font-bold text-amber-700 dark:text-amber-400 uppercase tracking-wider">{{ t('chat.attachmentModeOnly') }}</span>
                  <n-switch v-model:value="strictMode" size="small" :round="false" />
                </div>
              </template>
              <div class="text-xs leading-relaxed">
                <div class="font-bold mb-1">{{ t('chat.strictModeTitle') }}</div>
                <div v-html="t('chat.strictModeDesc')"></div>
              </div>
            </n-tooltip>
          </div>
        </div>

        <!-- Input area -->
        <n-input
          v-model:value="inputMessage"
          type="textarea"
          :placeholder="t('chat.inputPlaceholder')"
          :autosize="{ minRows: 1, maxRows: 6 }"
          :bordered="false"
          data-testid="chat-input"
          class="chat-textarea text-[16px] sm:text-[15px] leading-relaxed px-2 py-1 !bg-transparent text-[#1d1d1f] dark:text-gray-100"
          @keydown.enter.prevent="onKeydown"
          :disabled="isLoading"
        />

        <!-- issue #475：普通 RAG 通道没有斜杠命令入口（后端仅在 Agent 分支拦截）。
             非 Agent 模式下如实提示，避免用户以为 /help 会被执行。 -->
        <div
          v-if="showSlashAgentHint"
          class="px-3 pb-1 text-[11px] text-amber-600 dark:text-amber-400"
          data-testid="slash-agent-only-hint"
        >
          {{ t('chat.slashCommandsAgentOnly') }}
        </div>

        <div class="mt-1.5 flex items-center justify-between gap-2 px-1.5 pb-0.5">
          <div class="chat-toolbar flex min-w-0 flex-1 flex-wrap items-center gap-0.5 sm:gap-1.5">
            <n-tooltip trigger="hover">
              <template #trigger>
                <n-button size="tiny" quaternary circle class="text-[#6e6e73] hover:text-[#0071e3] hover:bg-[#0071e3]/5 dark:text-gray-400" :aria-label="t('chat.uploadFile')" @click="$emit('triggerFileUpload')">
                  <template #icon><n-icon size="18"><AttachOutline /></n-icon></template>
                </n-button>
              </template>
              {{ t('chat.uploadFile') }}
            </n-tooltip>

            <!-- 移动端只留状态点（完整状态走 aria-label / 桌面文字），避免控制条撑破 375px -->
            <span
              class="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full border px-1 py-0.5 text-[11px] font-medium sm:px-2.5 sm:py-1"
              data-testid="connection-status"
              role="status"
              aria-live="polite"
              :aria-label="`${useSSE ? 'SSE ' : ''}${connectionStatusText}`"
              :class="connectionStatus === 'connected'
                ? 'bg-emerald-50/80 dark:bg-emerald-900/20 text-emerald-700 dark:text-emerald-400 border-emerald-200/80 dark:border-emerald-800/50'
                : (connectionStatus === 'connecting'
                ? 'bg-amber-50 dark:bg-amber-900/20 text-amber-700 dark:text-amber-400 border-amber-200/80 dark:border-amber-800/50'
                : (connectionStatus === 'error'
                ? 'bg-red-50 dark:bg-red-900/20 text-red-700 dark:text-red-400 border-red-200/80 dark:border-red-800/50'
                : 'bg-gray-50 dark:bg-gray-900/60 text-gray-600 dark:text-gray-400 border-gray-200/80 dark:border-gray-700'))"
            >
              <span
                class="w-1.5 h-1.5 rounded-full shrink-0"
                :class="connectionStatus === 'connected' ? 'bg-[#34c759]' : connectionStatus === 'connecting' ? 'bg-amber-500 animate-pulse' : connectionStatus === 'error' ? 'bg-red-500' : 'bg-gray-400'"
              ></span>
              <span class="hidden sm:inline">{{ useSSE ? 'SSE ' : '' }}{{ connectionStatusText }}</span>
            </span>

            <n-popover trigger="click" placement="top">
              <template #trigger>
                <n-button size="tiny" quaternary circle :aria-label="t('chat.streamResponse')" :aria-pressed="useStream" :class="useStream ? 'text-[#0071e3] hover:bg-[#0071e3]/5' : 'text-[#86868b] hover:text-[#1d1d1f]'">
                  <template #icon><n-icon size="17"><FlashOutline /></n-icon></template>
                </n-button>
              </template>
              <div class="flex items-center gap-2">
                <n-switch v-model:value="useStream" size="small" />
                <span class="text-xs">{{ t('chat.streamResponse') }}</span>
              </div>
            </n-popover>

            <n-popover trigger="click" placement="top">
              <template #trigger>
                <span data-testid="privacy-lock" :data-disabled="String(!orgPrivacyAllowed)">
                  <n-button
                    size="tiny"
                    quaternary
                    circle
                    :aria-label="t('chat.privacyMode')"
                    :aria-pressed="privacyMode && orgPrivacyAllowed"
                    :class="privacyMode && orgPrivacyAllowed ? 'text-[#248a3d] hover:bg-[#248a3d]/5' : 'text-[#86868b] hover:text-[#1d1d1f]'"
                  >
                    <template #icon><n-icon size="17"><ShieldCheckmarkOutline /></n-icon></template>
                  </n-button>
                </span>
              </template>
              <div class="flex flex-col gap-2">
                <div class="flex items-center gap-2">
                  <n-switch
                    v-model:value="privacyMode"
                    size="small"
                    :disabled="!orgPrivacyAllowed"
                    data-testid="privacy-switch"
                    :data-disabled="String(!orgPrivacyAllowed)"
                  />
                  <span class="text-xs">{{ t('chat.privacyMode') }}</span>
                </div>
                <span v-if="!orgPrivacyAllowed" class="text-xs text-gray-400" data-testid="privacy-policy-note">
                  {{ t('chat.orgPrivacyDisabled') }}
                </span>
              </div>
            </n-popover>

            <!-- issue #508：深度分析迁至 /agent 工作台后，传输开关恢复为纯
                 SSE/WS 选择——不再与 Agent 模式联动，没有锁定态。 -->
            <n-popover trigger="click" placement="top">
              <template #trigger>
                <span data-testid="transport-control">
                  <n-button
                    size="tiny"
                    quaternary
                    circle
                    :aria-label="t('chat.sseMode')"
                    :aria-pressed="useSSE"
                    :class="useSSE ? 'text-amber-600 hover:bg-amber-500/5' : 'text-[#86868b] hover:text-[#1d1d1f]'"
                  >
                    <template #icon><n-icon size="17"><RocketOutline /></n-icon></template>
                  </n-button>
                </span>
              </template>
              <div class="flex items-center gap-2">
                <n-switch
                  v-model:value="useSSE"
                  size="small"
                  data-testid="transport-switch"
                />
                <span class="text-xs">{{ t('chat.sseMode') }}</span>
              </div>
            </n-popover>

            <!-- issue #508（方案 B）：深度分析不再是 Chat 内的模式开关——Agent/PER
                 的审批、计划审批、取消与回放只在 /agent 工作台可用。入口保持一键
                 可达，当前输入由父组件经 ?prompt= 带过去；文案走 i18n
                 （chat.openAgentWorkbench，四语）。 -->
            <n-button
              size="tiny"
              quaternary
              class="shrink-0 rounded-lg font-medium text-[#0071e3] hover:bg-[#0071e3]/5 dark:text-blue-400"
              data-testid="agent-workbench-entry"
              :aria-label="t('chat.openAgentWorkbench')"
              @click="openAgentWorkbench"
            >
              <template #icon><n-icon size="15"><OpenOutline /></n-icon></template>
              <span class="hidden sm:inline">{{ t('chat.openAgentWorkbench') }}</span>
            </n-button>
            <span
              v-if="!orgPrivacyAllowed"
              class="hidden max-w-[260px] truncate text-[11px] text-[#86868b] md:inline"
              data-testid="privacy-policy-note-inline"
            >
              {{ t('chat.orgPrivacyDisabled') }}
            </span>

          </div>

          <div class="flex shrink-0 items-center gap-3">
            <n-button
              type="primary"
              round
              size="small"
              data-testid="chat-send"
              class="chat-send !px-4"
              :loading="isLoading"
              :disabled="isLoading || (!inputMessage.trim() && !hasReadyAttachment)"
              @click="$emit('send')"
            >
              <template #icon>
                <n-icon><SendOutline /></n-icon>
              </template>
              {{ t('chat.send') }}
            </n-button>
          </div>
        </div>
      </div>

      <div class="text-center mt-2.5 text-[11px] text-[#86868b] dark:text-gray-500 hidden sm:block">
        {{ t('chat.disclaimer') }}
      </div>
    </div>
  </footer>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  SendOutline, AttachOutline, FlashOutline, ShieldCheckmarkOutline,
  StopCircleOutline, DocumentTextOutline, DocumentOutline, CloseOutline,
  CloudUploadOutline, CheckmarkCircleOutline, CloseCircleOutline, ShieldOutline,
  RocketOutline, OpenOutline
} from '@vicons/ionicons5'
import type { AttachedFile } from '@/types/chat'
import { NButton, NIcon, NInput, NPopover, NSpin, NSwitch, NTooltip } from 'naive-ui'

const { t } = useI18n()

const inputMessage = defineModel<string>('inputMessage', { default: '' })
const strictMode = defineModel<boolean>('strictMode', { default: false })
const privacyMode = defineModel<boolean>('privacyMode', { default: true })
const useSSE = defineModel<boolean>('useSSE', { default: false })
const useStream = defineModel<boolean>('useStream', { default: true })

/** issue #475：Chat 没有斜杠命令入口（后端仅在 Agent 分支拦截）——输入即如实提示。 */
const showSlashAgentHint = computed(
  () => inputMessage.value.trim().startsWith('/'),
)

const props = withDefaults(defineProps<{
  isLoading: boolean
  /**
   * 额外保持停止按钮可见（默认 false；与 isLoading 取或）。
   * 父组件传入 useChatSend.stopButtonVisible（isLoading || 最短可见窗口），
   * 保证极短流也能稳定看见/点击，同时不改变 isLoading 的生成态语义。
   */
  showStopButton?: boolean
  attachedFiles: AttachedFile[]
  attachedFileIds: string[]
  connectionStatus: string
  connectionStatusText: string
  /** 组织策略是否允许隐私模式（B4/D5）；默认允许，保持既有行为 */
  orgPrivacyAllowed?: boolean
}>(), {
  orgPrivacyAllowed: true,
})

const hasReadyAttachment = computed(() => {
  if (props.attachedFiles.some((f) => f.status !== 'done')) return false
  return (
    props.attachedFileIds.length > 0 ||
    props.attachedFiles.some(
      (f) =>
        f.status === 'done' &&
        Boolean(f.id || (f as { fileId?: string }).fileId || f.parsedContent),
    )
  )
})

const showStopAffordance = computed(() => props.isLoading || props.showStopButton)

const emit = defineEmits<{
  send: []
  stopGeneration: []
  triggerFileUpload: []
  removeAttachment: [index: number]
  /** issue #508：前往 Agent 工作台（深度分析的新入口，只做导航）。 */
  openAgentWorkbench: []
}>()

const openAgentWorkbench = () => emit('openAgentWorkbench')

const onKeydown = (e: KeyboardEvent) => {
  if (!e.shiftKey) emit('send')
}
</script>

<style scoped>
/* 键盘焦点：Naive textarea 内部会吃掉 outline，焦点环画在整张输入卡上 */
.composer-card:focus-within {
  outline: 2px solid rgba(0, 113, 227, 0.35);
  outline-offset: 2px;
}

/* 输入框占位符与文本基线：Apple 浅灰占位、避免 textarea 自带的额外内边距 */
.chat-textarea :deep(.n-input-wrapper) {
  padding-left: 0;
  padding-right: 0;
}
.chat-textarea :deep(.n-input__textarea-el) {
  line-height: 1.6;
  color: inherit;
}
.chat-textarea :deep(.n-input__textarea-el::placeholder) {
  color: #86868b;
}

/* 移动端触控目标：工具条图标按钮 40×40（一行放得下），发送键加高（视觉密度让位于可点性） */
@media (max-width: 639.98px) {
  .chat-toolbar :deep(.n-button) {
    height: 40px !important;
    width: 40px !important;
  }
  .chat-send.n-button {
    height: 44px !important;
    min-width: 76px;
    padding-left: 12px !important;
    padding-right: 12px !important;
  }
}
</style>
