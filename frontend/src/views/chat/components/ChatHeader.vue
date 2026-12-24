<template>
  <header class="absolute top-0 left-0 right-0 z-10 h-[54px] px-3 sm:px-5 flex items-center justify-between bg-[#f5f5f7]/85 dark:bg-gray-900/85 backdrop-blur-xl border-b border-black/[0.06] dark:border-gray-800/80 transition-colors duration-300">
    <div class="flex items-center gap-2.5 min-w-0">
      <n-button quaternary circle size="small" data-testid="chat-sidebar-toggle" :aria-label="sidebarOpen ? t('chat.closeSidebar') : t('chat.openSidebar')" @click="$emit('toggleSidebar')" class="text-[#6e6e73] hover:text-[#1d1d1f] dark:text-gray-400 dark:hover:text-white">
        <template #icon>
          <n-icon size="19">
            <ChatbubblesOutline v-if="!sidebarOpen" />
            <CloseOutline v-else />
          </n-icon>
        </template>
      </n-button>

      <div class="flex items-center gap-2.5 min-w-0">
        <div class="inline-flex h-[30px] w-[30px] shrink-0 items-center justify-center rounded-[9px] bg-[#0071e3] text-white">
          <DocMindMark :size="17" />
        </div>
        <div class="min-w-0">
          <h1 class="truncate text-[15px] font-semibold leading-tight tracking-[-0.01em] text-[#1d1d1f] dark:text-white">
            {{ title || t('chat.aiAssistant') }}
          </h1>
          <div v-if="isBoundMode" class="mt-1">
            <n-tag size="tiny" round :bordered="false" type="primary">
              <template #icon>
                <n-icon :component="AttachOutline" />
              </template>
              {{ t('chat.documentModeOnly') }}
              <n-button text size="tiny" @click="$emit('unbind')" class="ml-2 hover:text-white">{{ t('chat.unbindBtn') }}</n-button>
            </n-tag>
          </div>
          <!-- E14/P2：B3 后已无 systemPrompt 通道，「当前模板」徽标（宣称已生效）
               与实际不符，已移除；提示词「应用到对话」改为填入输入框。 -->
        </div>
      </div>
    </div>

    <div class="flex items-center gap-0.5 shrink-0">
      <n-select
        v-if="kbOptions.length > 0"
        data-testid="chat-kb-select"
        size="small"
        clearable
        class="w-28 sm:w-40 mr-1"
        :aria-label="t('chat.selectKnowledgeBase')"
        :placeholder="t('chat.allKnowledgeBases')"
        :value="selectedKnowledgeBaseId ?? null"
        :options="kbOptions"
        @update:value="(v: string | null) => emit('update:selectedKnowledgeBaseId', v || null)"
      />
      <n-tooltip trigger="hover">
        <template #trigger>
          <n-button
            quaternary circle size="small" data-testid="chat-share-toggle"
            :aria-label="t('chat.share.title')" @click="$emit('share')" class="text-[#6e6e73] hover:text-[#1d1d1f] dark:text-gray-400"
            :disabled="!hasConversation"
          >
            <template #icon><n-icon><ShareOutline /></n-icon></template>
          </n-button>
        </template>
        {{ t('chat.share.title') }}
      </n-tooltip>
      <n-tooltip trigger="hover">
        <template #trigger>
          <n-button
            quaternary circle size="small"
            :aria-label="debugEnabled ? t('chat.closeDebug') : t('chat.openDebug')"
            :type="debugEnabled ? 'warning' : 'default'"
            @click="$emit('toggleDebug')"
            class="text-[#6e6e73] hover:text-[#1d1d1f] dark:text-gray-400"
          >
            <template #icon><n-icon><BugOutline /></n-icon></template>
          </n-button>
        </template>
        {{ debugEnabled ? t('chat.closeDebug') : t('chat.openDebug') }}
      </n-tooltip>
      <n-tooltip trigger="hover">
        <template #trigger>
          <n-button quaternary circle size="small" :aria-label="t('chat.exportChat')" @click="$emit('exportChat')" class="text-[#6e6e73] hover:text-[#1d1d1f] dark:text-gray-400" :disabled="!hasConversation">
            <template #icon><n-icon><DownloadOutline /></n-icon></template>
          </n-button>
        </template>
        {{ t('chat.exportChat') }}
      </n-tooltip>
      <n-tooltip trigger="hover">
        <template #trigger>
          <n-button quaternary circle size="small" :aria-label="t('chat.clearChat')" @click="$emit('clearChat')" class="text-[#6e6e73] hover:text-[#d70015] dark:text-gray-400" :disabled="!hasConversation">
            <template #icon><n-icon><TrashOutline /></n-icon></template>
          </n-button>
        </template>
        {{ t('chat.clearChat') }}
      </n-tooltip>
    </div>
  </header>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { ChatbubblesOutline, CloseOutline, TrashOutline, AttachOutline, DownloadOutline, BugOutline, ShareOutline } from '@vicons/ionicons5'
import DocMindMark from '@/components/brand/DocMindMark.vue'
import { NButton, NIcon, NSelect, NTag, NTooltip } from 'naive-ui'
import type { KnowledgeBaseEntity } from '@/api/knowledgeBases'

const { t } = useI18n()

const props = defineProps<{
  sidebarOpen: boolean
  title?: string
  hasConversation: boolean
  isBoundMode: boolean
  debugEnabled: boolean
  knowledgeBases?: KnowledgeBaseEntity[]
  selectedKnowledgeBaseId?: string | null
}>()

const emit = defineEmits<{
  toggleSidebar: []
  clearChat: []
  unbind: []
  exportChat: []
  share: []
  toggleDebug: []
  'update:selectedKnowledgeBaseId': [value: string | null]
}>()

const kbOptions = computed(() =>
  (props.knowledgeBases ?? []).map((kb) => ({
    label: kb.name,
    value: kb.id,
  })),
)
</script>
