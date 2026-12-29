<template>
  <div
    ref="chatContainer"
    class="chat-scroll flex-1 overflow-y-auto px-4 sm:px-6 pt-20 pb-40 scroll-smooth relative"
    :style="isLoading ? 'padding-bottom: 216px' : undefined"
    @scroll="$emit('scroll')"
  >
    <div class="max-w-3xl mx-auto">
      <!-- Welcome screen（E7：历史加载中不显示空态欢迎屏，避免「加载中」与「新会话」混淆）
           纸面式首屏：小字品牌眉题 + 标题 + 任务卡，不再用大色块/彩色阴影抢占输入区焦点。 -->
      <div v-if="messages.length === 0 && !isLoadingHistory" class="mt-2 animate-fade-in sm:mt-8 md:mt-14">
        <div class="max-w-2xl">
          <div class="mb-4 inline-flex items-center gap-1.5 rounded-full border border-[#0071e3]/15 bg-[#e8f1ff]/70 px-2.5 py-1 text-[11px] font-semibold uppercase tracking-[0.14em] text-[#0066cc] dark:border-blue-800/40 dark:bg-blue-900/20 dark:text-blue-300">
            DocMind
          </div>
          <h2 class="mb-3 text-[28px] font-semibold leading-[1.18] tracking-[-0.02em] text-[#1d1d1f] dark:text-white md:text-[32px]" style="text-wrap: balance">
            {{ t('chat.welcome') }}
          </h2>
          <p class="mb-6 max-w-xl text-[15px] leading-relaxed text-[#6e6e73] dark:text-slate-400 sm:mb-8">
            {{ t('chat.welcomeDesc') }}
          </p>
        </div>
        <div class="grid max-w-2xl grid-cols-1 gap-2.5 sm:grid-cols-2 sm:gap-3">
          <button
            v-for="(suggestion, index) in suggestions"
            :key="index"
            type="button"
            class="group flex items-start gap-3 rounded-2xl border border-black/[0.06] bg-white px-4 py-3.5 text-left shadow-[0_1px_2px_rgba(0,0,0,0.03)] transition-all duration-200 hover:border-[#0071e3]/25 hover:shadow-[0_6px_18px_-8px_rgba(0,0,0,0.12)] dark:border-slate-700/70 dark:bg-slate-900 dark:hover:border-slate-600 dark:hover:bg-slate-800/60"
            @click="$emit('useSuggestion', suggestion)"
          >
            <span class="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-[10px] bg-[#f5f5f7] text-[#6e6e73] transition-colors group-hover:bg-[#e8f1ff] group-hover:text-[#0071e3] dark:bg-slate-800 dark:text-slate-400 dark:group-hover:bg-blue-900/40 dark:group-hover:text-blue-300">
              <n-icon size="16"><ArrowForwardOutline /></n-icon>
            </span>
            <span class="min-w-0">
              <span class="mb-1 block text-sm font-medium text-[#1d1d1f] dark:text-slate-200">
                {{ suggestion.title }}
              </span>
              <span class="block text-xs leading-relaxed text-[#6e6e73] dark:text-slate-400">
                {{ suggestion.desc }}
              </span>
            </span>
          </button>
        </div>
      </div>

      <!-- E7：历史加载态 —— 与生成态严格分离（独立指示，不出现停止按钮/生成
           loading/流式光标；loadConversation 不再复用 isLoading） -->
      <div v-if="isLoadingHistory" data-testid="history-loading" class="flex items-center gap-3 py-2 text-sm text-[#6e6e73] dark:text-gray-400 animate-pulse">
        <div class="w-8 h-8 bg-white dark:bg-gray-800 rounded-[10px] border border-black/[0.06] dark:border-gray-700 flex items-center justify-center">
          <n-icon size="18" class="text-[#0071e3] dark:text-blue-400 animate-spin-slow"><SparklesOutline /></n-icon>
        </div>
        <span>{{ t('chat.loadingHistory') }}</span>
      </div>

      <!-- 批次七十七：历史 keyset 分页——只加载最近一页，向上按需加载更早。 -->
      <div v-if="hasMoreHistory" class="flex justify-center py-1" data-testid="chat-load-older-wrap">
        <n-button
          text
          size="small"
          :loading="isLoadingOlder"
          data-testid="chat-load-older"
          @click="$emit('loadOlder')"
        >
          {{ t('chat.loadOlder') }}
        </n-button>
      </div>

      <!-- Message list -->
      <DynamicScroller
        :items="messages"
        :min-item-size="120"
        key-field="id"
        class="flex-1"
        v-slot="{ item: message, index, active }"
      >
        <DynamicScrollerItem
          :item="message"
          :active="active"
          :index="index"
          :data-index="index"
        >
          <!-- 间距放在 DynamicScrollerItem 内部：虚拟滚动按该项内容高度测量，
               若用子元素 margin 会折叠到测量盒之外，导致相邻消息 0 间距/错位。 -->
          <div class="pb-6 sm:pb-7">
          <div
            class="flex gap-3.5 animate-slide-in-bottom group"
            :class="{ 'flex-row-reverse': message.messageType === 'user' }"
            data-testid="chat-message"
            :data-message-role="message.messageType"
            :data-message-id="String(message.id)"
          >
            <div
              class="flex-shrink-0 w-8 h-8 flex items-center justify-center overflow-hidden mt-0.5"
              :class="message.messageType === 'user'
                ? 'rounded-full bg-[#e8f1ff] border border-[#0071e3]/15 dark:bg-blue-900/40 dark:border-blue-800/50'
                : 'rounded-[10px] bg-white dark:bg-gray-800 border border-black/[0.07] dark:border-gray-700'"
            >
              <n-avatar
                v-if="message.messageType === 'user' && userAvatar"
                :src="userAvatar"
                :fallback-src="'/default-avatar.png'"
                :size="32"
                class="bg-transparent"
              />
              <n-icon v-else-if="message.messageType === 'user'" size="16" class="text-[#0071e3] dark:text-blue-300"><PersonOutline /></n-icon>
              <DocMindMark v-else :size="18" class="text-[#0071e3] dark:text-slate-300" />
            </div>

            <div class="relative group/bubble min-w-0" :class="message.messageType === 'user' ? 'max-w-[78%]' : 'flex-1'">
              <div
                class="text-[15px] leading-[1.7] transition-colors duration-200"
                :class="message.messageType === 'user'
                  ? 'user-bubble px-4 py-2.5 rounded-[18px] rounded-br-[6px] bg-[#e8f1ff] text-[#1d1d1f] border border-[#0071e3]/10 dark:bg-blue-900/30 dark:text-slate-100 dark:border-blue-800/40'
                  : 'assistant-bubble px-5 py-4 rounded-[18px] rounded-tl-[6px] bg-white text-[#1d1d1f] border border-black/[0.06] shadow-[0_1px_2px_rgba(0,0,0,0.03)] dark:bg-gray-800 dark:text-gray-100 dark:border-gray-700'"
              >
                <!-- P1 双渲染修复（UI 验收 round2 待办#1）：原结构中光标 span 的
                     v-if 劫持了 v-else 的配对——loading 结束后 v-else=true，
                     assistant 消息的 Markdown 与纯文本副本同时渲染。
                     重排为「assistant → Markdown(+光标) | 否则 → 纯文本」严格互斥。 -->
                <template v-if="message.messageType === 'assistant'">
                  <!-- E7：thinking 折叠区（SSE thinking 事件 reasoning/planning/correction
                       已由 useChatSend 落账到 message.thinking，此前聊天页零渲染）——
                       默认收起，点击展开，避免推理过程长期占屏 -->
                  <div v-if="message.thinking" class="mb-2" data-testid="thinking-block">
                    <button
                      type="button"
                      data-testid="thinking-toggle"
                      class="thinking-toggle inline-flex items-center gap-1 text-xs font-medium text-gray-500 dark:text-gray-400 hover:text-gray-700 dark:hover:text-gray-200 transition-colors"
                      :aria-expanded="isThinkingOpen(message, index)"
                      @click="toggleThinking(message, index)"
                    >
                      <n-icon size="12">
                        <ChevronDownOutline v-if="isThinkingOpen(message, index)" />
                        <ChevronForwardOutline v-else />
                      </n-icon>
                      {{ t('chat.thinkingLabel') }}
                    </button>
                    <div
                      v-if="isThinkingOpen(message, index)"
                      data-testid="thinking-content"
                      class="mt-1.5 whitespace-pre-wrap rounded-lg border border-gray-100 dark:border-gray-700/60 bg-gray-50 dark:bg-gray-900/40 px-3 py-2 text-xs leading-relaxed text-gray-500 dark:text-gray-400"
                    >{{ message.thinking }}</div>
                  </div>
                  <!-- E3：最后一条流式消息标记 streaming —— 中间态轻量渲染，终态一次完整 Markdown -->
                  <!-- 引用角标：回答正文里的 [n] 映射到 message.sources[n-1]，点击打开原文 -->
                  <Markdown
                    :content="message.content"
                    :streaming="isLoading && index === messages.length - 1"
                    :citations="message.messageType === 'assistant' && (message.sources?.length ?? 0) > 0"
                    @citation="handleCitation(message, $event)"
                  />
                  <span
                    v-if="isLoading && index === messages.length - 1"
                    data-testid="streaming-cursor"
                    class="inline-block w-0.5 h-4 bg-slate-500 dark:bg-slate-400 ml-0.5 align-middle animate-blink"
                  />
                  <!-- E7：已停止态 —— 停止生成后给该条消息打标，与「完成」明确区分 -->
                  <div v-if="message.stopped" data-testid="stopped-notice" class="mt-2 flex flex-wrap items-center gap-2 text-xs">
                    <span class="inline-flex items-center gap-1 rounded-full border border-amber-200 dark:border-amber-800/50 bg-amber-50 dark:bg-amber-900/20 px-2 py-0.5 font-medium text-amber-700 dark:text-amber-400">
                      <n-icon size="12"><StopCircleOutline /></n-icon>
                      {{ t('chat.generationStopped') }}
                    </span>
                    <span class="text-gray-400 dark:text-gray-500">{{ t('chat.stoppedHint') }}</span>
                  </div>
                  <!-- 批次五十九：上游流中断态 —— 保留已到达的部分正文，明确标记「回答中断」 -->
                  <div v-if="message.interrupted" data-testid="interrupted-notice" class="mt-2 flex flex-wrap items-center gap-2 text-xs">
                    <span class="inline-flex items-center gap-1 rounded-full border border-red-200 dark:border-red-800/50 bg-red-50 dark:bg-red-900/20 px-2 py-0.5 font-medium text-red-700 dark:text-red-400">
                      <n-icon size="12"><AlertCircleOutline /></n-icon>
                      {{ t('chat.generationInterrupted') }}
                    </span>
                    <span class="text-gray-400 dark:text-gray-500">{{ t('chat.interruptedHint') }}</span>
                  </div>
                  <!-- 批次五十九：检索/重排部分降级 —— 回答可能不完整，明确标注 -->
                  <div v-if="message.degraded" data-testid="degraded-notice" class="mt-2 flex flex-wrap items-center gap-2 text-xs">
                    <span class="inline-flex items-center gap-1 rounded-full border border-sky-200 dark:border-sky-800/50 bg-sky-50 dark:bg-sky-900/20 px-2 py-0.5 font-medium text-sky-700 dark:text-sky-400">
                      <n-icon size="12"><WarningOutline /></n-icon>
                      {{ t('chat.degradedNotice') }}
                    </span>
                  </div>
                </template>
                <div v-else class="whitespace-pre-wrap break-words">{{ message.content }}</div>

                <!-- Agent 模式（useAgent）PER 事件（issue #289）：run_report 折叠块
                     + retry_hint 提示行 + 计划树 + reflection，与 Agent 页复用同一
                     组组件/口径，保证同一 run 双入口信息同构 -->
                <template v-if="message.messageType === 'assistant'">
                  <RunReportBlock :report="message.runReport" :total-tokens="totalTokensOf(message)" />
                  <RetryHintLine
                    v-for="(evt, eIdx) in agentEventsOf(message, 'retry_hint')"
                    :key="'rh-' + eIdx"
                    :content="evt.content"
                  />
                  <PlanTree
                    v-if="message.planSteps && message.planSteps.length"
                    :steps="message.planSteps"
                    :progress="message.planProgress"
                    class="mt-3"
                  />
                  <ReflectionBanner
                    v-for="(evt, eIdx) in agentEventsOf(message, 'reflection')"
                    :key="'rf-' + eIdx"
                    :result="evt.reflection_result || 'pass'"
                    :text="evt.content"
                  />
                </template>

                <div
                  v-if="message.messageType === 'assistant' && message.claimGrounding && message.claimGrounding.total_claims > 0"
                  class="mt-3"
                >
                  <button
                    type="button"
                    data-testid="claim-grounding-badge"
                    class="inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition-colors"
                    :class="groundingBadgeClass(message.claimGrounding.status)"
                    :aria-expanded="isGroundingOpen(message, index)"
                    @click="toggleGrounding(message, index)"
                  >
                    <span>{{ groundingBadgeLabel(message.claimGrounding) }}</span>
                    <n-icon size="12">
                      <ChevronDownOutline v-if="isGroundingOpen(message, index)" />
                      <ChevronForwardOutline v-else />
                    </n-icon>
                  </button>
                  <div
                    v-if="isGroundingOpen(message, index)"
                    data-testid="claim-grounding-panel"
                    class="mt-2 space-y-2 rounded-xl border border-black/[0.06] bg-[#fafafa] p-3 dark:border-gray-700 dark:bg-gray-900/50"
                  >
                    <div
                      v-for="item in message.claimGrounding.claims"
                      :key="item.index"
                      class="rounded-lg border border-black/[0.05] bg-white px-2.5 py-2 text-xs dark:border-gray-700 dark:bg-gray-800/80"
                    >
                      <div class="flex flex-wrap items-center gap-1.5">
                        <n-tag size="tiny" :type="claimStatusType(item.status)" round>
                          {{ claimStatusLabel(item.status) }}
                        </n-tag>
                        <span class="text-[#6e6e73] dark:text-gray-400">
                          {{ claimReasonLabel(item.reason) }}
                        </span>
                        <template v-for="rank in claimRanks(item)" :key="rank">
                          <button
                            v-if="hasSourceForRank(message, rank)"
                            type="button"
                            data-testid="claim-citation-link"
                            class="rounded bg-[#e8f1ff] px-1.5 py-0.5 text-[11px] font-medium text-[#0066cc] hover:bg-[#d4e6ff] dark:bg-blue-900/40 dark:text-blue-300 dark:hover:bg-blue-900/60"
                            @click="handleCitation(message, rank)"
                          >
                            [{{ rank }}]
                          </button>
                          <span
                            v-else
                            data-testid="claim-citation-unavailable"
                            class="rounded bg-gray-100 px-1.5 py-0.5 text-[11px] text-gray-400 dark:bg-gray-800 dark:text-gray-500"
                          >
                            [{{ rank }}]
                          </span>
                        </template>
                      </div>
                      <p class="mt-1 leading-relaxed text-[#1d1d1f] dark:text-gray-200">{{ item.text }}</p>
                      <p
                        v-if="item.unmatched_anchors && item.unmatched_anchors.length > 0"
                        class="mt-1 text-[11px] text-red-600 dark:text-red-400"
                      >
                        {{ t('chat.groundingUnmatchedAnchors', { anchors: item.unmatched_anchors.join(', ') }) }}
                      </p>
                    </div>
                  </div>
                </div>

                <div v-if="message.sources && message.sources.length > 0" class="mt-4 pt-3.5 border-t border-black/[0.06] dark:border-gray-700">
                  <div class="flex items-center gap-1.5 mb-2">
                    <span class="text-xs text-[#6e6e73] dark:text-gray-400 font-medium">{{ t('chat.sourcesLabel') }}</span>
                    <!-- T4（第二轮 §7.2④）：示例对话来源是写死的假分数（demo 标记），
                         角标如实标注「演示数据」；分数数字保留（体验价值），只标注不隐藏 -->
                    <span
                      v-if="hasDemoSources(message)"
                      data-testid="demo-source-badge"
                      class="inline-flex items-center rounded-full border border-amber-200 dark:border-amber-800/50 bg-amber-50 dark:bg-amber-900/20 px-1.5 py-[1px] text-[10px] font-medium leading-4 text-amber-700 dark:text-amber-400"
                    >{{ t('chat.demoData') }}</span>
                  </div>
                  <div class="flex flex-wrap gap-1.5">
                    <n-popover
                      v-for="(source, idx) in message.sources"
                      :key="idx"
                      trigger="hover"
                      placement="top"
                      :delay="200"
                      :duration="200"
                    >
                      <template #trigger>
                        <n-tag
                          size="tiny"
                          round
                          :bordered="false"
                          data-testid="chat-citation"
                          :data-document-id="source.documentId || ''"
                          :data-citation-rank="citationRank(source, Number(idx))"
                          class="bg-[#f5f5f7] dark:bg-gray-900/60 text-[#424245] dark:text-gray-300 border border-black/[0.05] dark:border-gray-700 transition-colors"
                          :class="source.documentId ? 'cursor-pointer hover:bg-[#e8f1ff] hover:text-[#0066cc] dark:hover:bg-blue-900/40 dark:hover:text-blue-300' : 'cursor-default opacity-70'"
                          :role="source.documentId ? 'button' : undefined"
                          :tabindex="source.documentId ? 0 : undefined"
                          @click="source.documentId && $emit('openSource', source)"
                          @keydown.enter.prevent="source.documentId && $emit('openSource', source)"
                          @keydown.space.prevent="source.documentId && $emit('openSource', source)"
                        >
                          <template #icon>
                            <n-icon size="10" class="mr-0.5"><DocumentTextOutline /></n-icon>
                          </template>
                          [{{ citationRank(source, Number(idx)) }}] {{ source.filename || source.title || t('chat.sourceDoc') }}
                        </n-tag>
                      </template>
                      <div class="max-w-sm p-2">
                        <div class="flex items-start justify-between gap-2">
                          <div class="text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">
                            {{ source.filename || t('chat.unknownDoc') }}
                          </div>
                          <!-- 批次 66：引用固化的 hash/version 与当前分块不一致 -->
                          <span
                            v-if="source.stale || source.liveSourceStale"
                            data-testid="source-stale-badge"
                            class="shrink-0 rounded-full border border-amber-200 dark:border-amber-800/50 bg-amber-50 dark:bg-amber-900/20 px-1.5 py-[1px] text-[10px] font-medium leading-4 text-amber-700 dark:text-amber-400"
                          >{{ t('chat.sourceStale') }}</span>
                        </div>
                        <div
                          class="max-h-40 overflow-y-auto text-xs text-gray-500 dark:text-gray-400 leading-relaxed whitespace-pre-wrap"
                          data-testid="source-quote"
                        >
                          {{ source.quote || source.content || t('chat.noPreview') }}
                        </div>
                        <div
                          v-if="source.content && (source.textProvenance !== 'parser_original' || source.verified === false)"
                          data-testid="source-provenance-warning"
                          class="mt-1 text-[10px] text-amber-700 dark:text-amber-400"
                        >
                          {{ t('chat.sourceLegacyWarning') }}
                        </div>
                        <!-- issue #197 / 批次 66：页码、条款与字符范围 -->
                        <div
                          v-if="typeof source.pageNumber === 'number'"
                          class="mt-1 text-[10px] text-gray-400"
                          data-testid="source-page"
                        >
                          {{ t('chat.sourcePage', { page: source.pageNumber }) }}
                        </div>
                        <div
                          v-if="source.clauseNo && source.clauseNo.length"
                          class="mt-0.5 text-[10px] text-gray-400"
                          data-testid="source-clause"
                        >
                          {{ t('chat.sourceClause', { clause: source.clauseNo.join(', ') }) }}
                        </div>
                        <div
                          v-if="typeof source.startPos === 'number' && typeof source.endPos === 'number'"
                          class="mt-0.5 text-[10px] text-gray-400"
                          data-testid="source-range"
                        >
                          {{ t('chat.sourceRange', { start: source.startPos, end: source.endPos }) }}
                        </div>
                        <!-- issue #185：诚实分数口径——有重排绝对分才显示「重排分」，
                             否则只报排序序位；不再把 min-max 相对分当「相关度 %」 -->
                        <div class="mt-1.5 text-[10px] text-gray-400">
                          {{ sourceScoreText(source, idx) }}
                        </div>
                      </div>
                    </n-popover>
                  </div>
                </div>
              </div>

              <!-- T11：键盘/触屏可达的操作排——hover 显隐只在支持 hover 的设备上生效，
                   键盘 :focus-visible 与无 hover 设备常显（样式见 scoped CSS） -->
              <div v-if="message.messageType === 'assistant' && !(isLoading && index === messages.length - 1)" class="msg-actions flex items-center gap-1.5 mt-2" data-testid="message-actions">
                <n-tooltip trigger="hover">
                  <template #trigger>
                    <n-button size="small" quaternary circle
                      data-testid="msg-feedback-up"
                      :title="t('chat.useful')"
                      :aria-label="t('chat.useful')"
                      :aria-pressed="message.feedback === 1"
                      :class="message.feedback === 1 ? 'text-green-600 bg-green-50 dark:bg-green-900/30' : 'text-slate-500 hover:text-green-600'"
                      @click.stop="$emit('feedback', message, 1)"
                    >
                      <template #icon><n-icon><ThumbsUpOutline /></n-icon></template>
                    </n-button>
                  </template>
                  {{ t('chat.useful') }}
                </n-tooltip>
                <n-tooltip trigger="hover">
                  <template #trigger>
                    <n-button size="small" quaternary circle
                      data-testid="msg-feedback-down"
                      :title="t('chat.notUseful')"
                      :aria-label="t('chat.notUseful')"
                      :aria-pressed="message.feedback === -1"
                      :class="message.feedback === -1 ? 'text-red-600 bg-red-50 dark:bg-red-900/30' : 'text-slate-500 hover:text-red-600'"
                      @click.stop="$emit('feedback', message, -1)"
                    >
                      <template #icon><n-icon><ThumbsDownOutline /></n-icon></template>
                    </n-button>
                  </template>
                  {{ t('chat.notUseful') }}
                </n-tooltip>
                <n-button size="small" quaternary circle
                  data-testid="msg-copy"
                  class="text-slate-500 hover:text-blue-600"
                  :title="t('common.copy')"
                  :aria-label="t('common.copy')"
                  @click.stop="$emit('copy', message.content)"
                >
                  <template #icon><n-icon><CopyOutline /></n-icon></template>
                </n-button>
                <n-tooltip v-if="index === messages.length - 1 && message.messageType === 'assistant'" trigger="hover">
                  <template #trigger>
                    <n-button size="small" quaternary circle
                      data-testid="msg-regenerate"
                      class="text-slate-500 hover:text-blue-600"
                      :title="t('chat.regenerate')"
                      :aria-label="t('chat.regenerate')"
                      @click.stop="$emit('regenerate', message)"
                    >
                      <template #icon><n-icon><RefreshOutline /></n-icon></template>
                    </n-button>
                  </template>
                  {{ t('chat.regenerate') }}
                </n-tooltip>
              </div>
            </div>
          </div>
          </div>
        </DynamicScrollerItem>
      </DynamicScroller>

      <!-- Loading indicator（E7：生成态专用，历史加载走上方 history-loading）。
           已有流式 assistant 占位消息时不再重复显示（否则会出现「气泡内光标 +
           全局 sparkles 三点」两套等待指示）。 -->
      <div v-if="showGenerationLoading" data-testid="generation-loading" class="flex gap-3.5 pb-6 animate-pulse">
        <div class="w-8 h-8 bg-white dark:bg-gray-800 rounded-[10px] border border-black/[0.07] dark:border-gray-700 flex items-center justify-center">
          <n-icon size="18" class="text-[#0071e3] dark:text-blue-400 animate-spin-slow"><SparklesOutline /></n-icon>
        </div>
        <div class="flex items-center h-8">
          <div class="flex space-x-1.5">
            <div class="w-1.5 h-1.5 bg-[#86868b] rounded-full animate-bounce" style="animation-delay: 0ms"></div>
            <div class="w-1.5 h-1.5 bg-[#86868b] rounded-full animate-bounce" style="animation-delay: 150ms"></div>
            <div class="w-1.5 h-1.5 bg-[#86868b] rounded-full animate-bounce" style="animation-delay: 300ms"></div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { SparklesOutline, ArrowForwardOutline, PersonOutline, ThumbsUpOutline, ThumbsDownOutline, CopyOutline, DocumentTextOutline, RefreshOutline, ChevronDownOutline, ChevronForwardOutline, StopCircleOutline, AlertCircleOutline, WarningOutline } from '@vicons/ionicons5'
import DocMindMark from '@/components/brand/DocMindMark.vue'
import { NPopover, NAvatar, NButton, NIcon, NTag, NTooltip } from 'naive-ui'
// 首屏瘦身（E5）：虚拟滚动只在聊天页使用——从全局注册（main.ts）改为本组件局部引入，
// 模块与样式随 Chat 路由 chunk 按需加载，不再计入首屏。
import { DynamicScroller, DynamicScrollerItem } from 'vue-virtual-scroller'
import 'vue-virtual-scroller/dist/vue-virtual-scroller.css'
import Markdown from '@/components/common/Markdown.vue'
import PlanTree from '@/components/agent/PlanTree.vue'
import ReflectionBanner from '@/components/agent/ReflectionBanner.vue'
import RetryHintLine from '@/components/agent/RetryHintLine.vue'
import RunReportBlock from '@/components/agent/RunReportBlock.vue'
import type { ChatMessage, ClaimGroundingItem, ClaimGroundingSummary, KnowledgeSource } from '@/types/chat'
import type { AgentEvent } from '@/types/agent'
import { citationRank, findSourceByCitation } from '../utils/citations'

const { t } = useI18n()

const chatContainer = ref<HTMLElement>()

defineExpose({ scrollEl: chatContainer })

const props = defineProps<{
  messages: ChatMessage[]
  isLoading: boolean
  /** E7：历史加载态（与生成态 isLoading 分离，二者互斥出现） */
  isLoadingHistory?: boolean
  hasMoreHistory?: boolean
  isLoadingOlder?: boolean
  showBackToBottom: boolean
  userAvatar?: string
  suggestions: { title: string; desc: string }[]
}>()

// 流式 assistant 占位气泡已经承担等待指示（光标），全局 sparkles 三点仅在
// 还没有占位消息时显示，避免双等待指示。
const showGenerationLoading = computed(() => {
  if (!props.isLoading) return false
  const last = props.messages[props.messages.length - 1]
  return !last || last.messageType !== 'assistant'
})

// E7：thinking 折叠区展开状态（按消息 id 记忆；无 id 时回退索引）
const expandedThinking = ref<Record<string, boolean>>({})

function thinkingKey(message: ChatMessage, index: number): string {
  return String(message.id ?? index)
}

function isThinkingOpen(message: ChatMessage, index: number): boolean {
  return expandedThinking.value[thinkingKey(message, index)] === true
}

function toggleThinking(message: ChatMessage, index: number): void {
  const key = thinkingKey(message, index)
  expandedThinking.value = { ...expandedThinking.value, [key]: !expandedThinking.value[key] }
}

const expandedGrounding = ref<Record<string, boolean>>({})

function isGroundingOpen(message: ChatMessage, index: number): boolean {
  return expandedGrounding.value[thinkingKey(message, index)] === true
}

function toggleGrounding(message: ChatMessage, index: number): void {
  const key = thinkingKey(message, index)
  expandedGrounding.value = { ...expandedGrounding.value, [key]: !expandedGrounding.value[key] }
}

function groundingBadgeClass(status: ClaimGroundingSummary['status']): string {
  if (status === 'verified') {
    return 'border-emerald-200 bg-emerald-50 text-emerald-700 hover:bg-emerald-100 dark:border-emerald-800/50 dark:bg-emerald-900/20 dark:text-emerald-300'
  }
  if (status === 'partial') {
    return 'border-amber-200 bg-amber-50 text-amber-700 hover:bg-amber-100 dark:border-amber-800/50 dark:bg-amber-900/20 dark:text-amber-300'
  }
  return 'border-red-200 bg-red-50 text-red-700 hover:bg-red-100 dark:border-red-800/50 dark:bg-red-900/20 dark:text-red-300'
}

function groundingBadgeLabel(summary: ClaimGroundingSummary): string {
  return t('chat.groundingSummaryBadge', {
    supported: summary.supported_count,
    total: summary.total_claims,
  })
}

function claimStatusType(status: ClaimGroundingItem['status']): 'success' | 'warning' | 'error' {
  if (status === 'supported') return 'success'
  if (status === 'partially_supported') return 'warning'
  return 'error'
}

function claimStatusLabel(status: ClaimGroundingItem['status']): string {
  if (status === 'supported') return t('chat.groundingStatusSupported')
  if (status === 'partially_supported') return t('chat.groundingStatusPartial')
  return t('chat.groundingStatusUnsupported')
}

function claimReasonLabel(reason: string): string {
  switch (reason) {
    case 'grounded':
      return t('chat.groundingReasonGrounded')
    case 'numeric_mismatch':
      return t('chat.groundingReasonNumericMismatch')
    case 'missing_citation':
      return t('chat.groundingReasonMissingCitation')
    case 'uncited_but_matched':
      return t('chat.groundingReasonUncitedMatched')
    case 'unverified_source':
      return t('chat.groundingReasonUnverifiedSource')
    case 'invalid_citation':
      return t('chat.groundingReasonInvalidCitation')
    case 'partial_overlap':
      return t('chat.groundingReasonPartialOverlap')
    case 'low_overlap':
      return t('chat.groundingReasonLowOverlap')
    default:
      return reason
  }
}

function claimRanks(item: ClaimGroundingItem): number[] {
  return Array.from(new Set([...(item.cited_ranks || []), ...(item.matched_ranks || [])]))
}

function hasSourceForRank(message: ChatMessage, rank: number): boolean {
  return Boolean(findSourceByCitation(message.sources ?? [], rank))
}

// issue #289：Agent 模式事件（落账见 useChatSend）的取数与渲染辅助
function agentEventsOf(message: ChatMessage, type: AgentEvent['type']): AgentEvent[] {
  return (message.events || []).filter((e) => e.type === type)
}

function totalTokensOf(message: ChatMessage): number | undefined {
  const value = message.executionContext?.total_tokens
  return typeof value === 'number' ? value : undefined
}

// T4（第二轮 §7.2④）：来源含 demo 标记（示例对话写死的假分数）→ 渲染「演示数据」角标；
// 真实检索结果不带该键、不得误标
function hasDemoSources(message: ChatMessage): boolean {
  return (message.sources || []).some((s) => s.demo === true)
}

// issue #185：分数展示契约——
// - relevanceScore 是重排器绝对分（仅新契约数据带 rank 标记时展示为「重排分」）；
// - 拿不到绝对分时只报排序序位（rank / 列表位置），不以 rankScore×100 冒充相关度。
function sourceScoreText(source: KnowledgeSource, index: number | string): string {
  if (typeof source.relevanceScore === 'number' && source.rank != null) {
    return t('chat.rerankScore', { score: source.relevanceScore.toFixed(2) })
  }
  return t('chat.rankPosition', { rank: source.rank ?? Number(index) + 1 })
}

const emit = defineEmits<{
  scroll: []
  scrollToBottom: [behavior: ScrollBehavior, force?: boolean]
  useSuggestion: [suggestion: { title: string; desc: string }]
  feedback: [msg: ChatMessage, feedback: number]
  copy: [text: string]
  regenerate: [msg: ChatMessage]
  openSource: [source: KnowledgeSource]
  loadOlder: []
}>()

/** 正文引用 [n] → 按原始 rank 找来源（终态 sources 可能只保留被引用项）。 */
const handleCitation = (message: ChatMessage, index: number) => {
  const source = findSourceByCitation(message.sources ?? [], index)
  if (source) emit('openSource', source)
}
</script>

<style scoped>
@keyframes blink {
  0%, 100% { opacity: 1; }
  50% { opacity: 0; }
}
.animate-blink {
  animation: blink 0.8s step-end infinite;
}

/* 阅读体验：回答正文 15px / 1.72 行高，表格圆角细边、不撑破气泡 */
.assistant-bubble :deep(.markdown-body) {
  font-size: 15px;
  line-height: 1.72;
  color: inherit;
  overflow-wrap: anywhere;
}
.assistant-bubble :deep(.markdown-body > :first-child) {
  margin-top: 0;
}
.assistant-bubble :deep(.markdown-body > :last-child) {
  margin-bottom: 0;
}
.assistant-bubble :deep(.markdown-body h1),
.assistant-bubble :deep(.markdown-body h2),
.assistant-bubble :deep(.markdown-body h3) {
  margin-top: 1.25em;
  margin-bottom: 0.5em;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: #1d1d1f;
}
.assistant-bubble :deep(.markdown-body h1) { font-size: 1.25rem; }
.assistant-bubble :deep(.markdown-body h2) { font-size: 1.125rem; }
.assistant-bubble :deep(.markdown-body h3) { font-size: 1rem; }
.dark .assistant-bubble :deep(.markdown-body h1),
.dark .assistant-bubble :deep(.markdown-body h2),
.dark .assistant-bubble :deep(.markdown-body h3) {
  color: #f5f5f7;
}
.assistant-bubble :deep(.markdown-body p) {
  margin-bottom: 0.75em;
}
.assistant-bubble :deep(.markdown-body table) {
  width: 100%;
  margin: 0.9rem 0;
  border-collapse: separate;
  border-spacing: 0;
  font-size: 13.5px;
  line-height: 1.55;
  border: 1px solid rgba(0, 0, 0, 0.08);
  border-radius: 10px;
  overflow: hidden;
}
.assistant-bubble :deep(.markdown-body th),
.assistant-bubble :deep(.markdown-body td) {
  border: none;
  border-bottom: 1px solid rgba(0, 0, 0, 0.06);
  padding: 8px 11px;
  vertical-align: top;
  text-align: left;
}
.assistant-bubble :deep(.markdown-body th + th),
.assistant-bubble :deep(.markdown-body td + td) {
  border-left: 1px solid rgba(0, 0, 0, 0.05);
}
.assistant-bubble :deep(.markdown-body tr:last-child td) {
  border-bottom: none;
}
.assistant-bubble :deep(.markdown-body th) {
  background: #f5f5f7;
  font-weight: 600;
  color: #1d1d1f;
  white-space: nowrap;
}
.dark .assistant-bubble :deep(.markdown-body th) {
  background: rgba(31, 41, 55, 0.6);
  color: #f3f4f6;
}
.dark .assistant-bubble :deep(.markdown-body th),
.dark .assistant-bubble :deep(.markdown-body td),
.dark .assistant-bubble :deep(.markdown-body th + th),
.dark .assistant-bubble :deep(.markdown-body td + td) {
  border-color: rgba(255, 255, 255, 0.08);
}

/* T11 消息操作排显隐（键盘 / 触屏可达，鼠标行为不回退）：
   - 默认隐藏，保持界面干净；
   - 键盘聚焦 :has(:focus-visible) 常显（媒体查询之外，任何设备都生效）；
     用 :focus-visible 而非 :focus-within——鼠标点击按钮也会聚焦，用后者会
     在鼠标移开后把操作排滞留（旧 bug）；
   - hover 显隐只在支持 hover 的设备上生效，触屏不依赖它；
   - 无 hover 能力的设备（触屏）常显，保证可点可达。 */
.msg-actions {
  opacity: 1;
  transition: opacity 0.2s ease;
}
.msg-actions:has(:focus-visible) {
  opacity: 1;
}
@media (hover: hover) {
  .group\/bubble:hover .msg-actions {
    opacity: 1;
  }
}
@media (hover: none) {
  .msg-actions {
    opacity: 1;
  }
}
</style>
