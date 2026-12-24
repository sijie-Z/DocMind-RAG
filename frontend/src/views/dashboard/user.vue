<template>
  <div class="user-dashboard" data-testid="dashboard-page">
    <!-- 欢迎区：纸面、克制，主操作只有一个强调蓝 -->
    <section class="dash-hero">
      <div class="dash-hero-copy">
        <span class="dash-hero-mark">
          <DocMindMark :size="22" />
        </span>
        <div class="min-w-0">
          <p class="dash-eyebrow">{{ t('dashboard.home.eyebrow') }} · {{ todayLabel }}</p>
          <h1 class="dash-title">{{ t('dashboard.welcome') }}, {{ userInfo?.nickname || userInfo?.username }}</h1>
          <p class="dash-subtitle">{{ t('dashboard.welcomeDesc') }}</p>
        </div>
      </div>
      <div class="dash-hero-actions">
        <n-button class="dash-btn dash-btn--ghost" secondary size="medium" data-testid="home-header-search" @click="$router.push('/search')">
          <template #icon><n-icon><SearchOutline /></n-icon></template>
          {{ t('dashboard.searchKB') }}
        </n-button>
        <n-button class="dash-btn dash-btn--primary" type="primary" size="medium" data-testid="home-header-chat" @click="$router.push('/chat')">
          <template #icon><n-icon><ChatbubbleEllipsesOutline /></n-icon></template>
          {{ t('dashboard.newChat') }}
        </n-button>
      </div>
    </section>

    <!-- B5 · 首屏「开始做事」：三个真实入口 -->
    <section data-testid="home-quickstart" class="dash-block">
      <div class="dash-block-head">
        <div class="dash-block-heading">
          <h2 class="dash-section-title">{{ t('dashboard.startTitle') }}</h2>
          <p class="dash-section-desc">{{ t('dashboard.startDesc') }}</p>
        </div>
        <button
          type="button"
          data-testid="home-action-docs"
          class="dash-help-btn"
          @click="$router.push('/system-help')"
        >
          <n-icon size="15"><HelpCircleOutline /></n-icon>
          {{ t('help.center.title') }}
        </button>
      </div>
      <div data-testid="home-quickstart-grid" class="quick-grid">
        <button
          type="button"
          data-testid="home-action-chat"
          class="quick-card quick-card--accent"
          @click="$router.push('/chat')"
        >
          <span class="quick-icon"><n-icon size="20"><ChatbubbleEllipsesOutline /></n-icon></span>
          <span class="quick-text">
            <span class="quick-title">{{ t('dashboard.startNewChat') }}</span>
            <span class="quick-desc">{{ t('dashboard.startNewChatDesc') }}</span>
          </span>
          <span class="quick-arrow" aria-hidden="true"><n-icon size="15"><ArrowForwardOutline /></n-icon></span>
        </button>
        <button
          type="button"
          data-testid="home-action-upload"
          class="quick-card"
          @click="$router.push('/knowledge')"
        >
          <span class="quick-icon"><n-icon size="20"><CloudUploadOutline /></n-icon></span>
          <span class="quick-text">
            <span class="quick-title">{{ t('dashboard.startUpload') }}</span>
            <span class="quick-desc">{{ t('dashboard.startUploadDesc') }}</span>
          </span>
          <span class="quick-arrow" aria-hidden="true"><n-icon size="15"><ArrowForwardOutline /></n-icon></span>
        </button>
        <button
          type="button"
          data-testid="home-action-agent"
          class="quick-card"
          @click="$router.push('/agent')"
        >
          <span class="quick-icon"><n-icon size="20"><HardwareChipOutline /></n-icon></span>
          <span class="quick-text">
            <span class="quick-title">{{ t('dashboard.startAgent') }}</span>
            <span class="quick-desc">{{ t('dashboard.startAgentDesc') }}</span>
          </span>
          <span class="quick-arrow" aria-hidden="true"><n-icon size="15"><ArrowForwardOutline /></n-icon></span>
        </button>
      </div>
    </section>

    <!-- B5 · 注册后 4 步清单：真实数据推导完成态；跳过折叠不消失 -->
    <OnboardingChecklist
      :stats-ready="statsEverReady"
      :stats-loading="statsState === 'loading'"
      :file-count="stats.file_count"
      :knowledge-count="stats.knowledge_count"
      :message-count="stats.message_count"
      :user-id="userInfo?.id"
      @refresh="loadData"
    />

    <!-- 最近会话 + 最近文档 -->
    <div class="dash-grid-2">
      <section
        data-testid="home-recent-conversations"
        class="panel"
      >
        <header class="panel-head">
          <span class="panel-icon"><n-icon size="16"><TimeOutline /></n-icon></span>
          <div class="panel-heading">
            <h3 class="panel-title">{{ t('dashboard.recentConversations') }}</h3>
            <p class="panel-sub">
              <template v-if="convState === 'ready'">{{ t('dashboard.recentConversationsCount', { count: recentConversations.length }) }}</template>
              <span v-else class="sk sk-line sk-line--inline" />
            </p>
          </div>
          <n-button text type="primary" size="small" class="panel-link" data-testid="home-view-all" @click="$router.push('/chat')">
            {{ t('dashboard.viewAll') }}
            <template #icon><n-icon size="13"><ChevronForwardOutline /></n-icon></template>
          </n-button>
        </header>
        <div class="panel-body">
          <div v-if="convState === 'loading'" class="row-skeleton" data-testid="conv-skeleton" aria-hidden="true">
            <div v-for="i in 4" :key="i" class="row-skeleton-item">
              <span class="sk sk-tile" />
              <span class="sk-lines">
                <span class="sk sk-line" style="width: 66%" />
                <span class="sk sk-line sk-line--sm" style="width: 48%" />
              </span>
            </div>
          </div>
          <div v-else-if="convState === 'error'" class="state-block" data-testid="conv-error">
            <span class="state-text">{{ t('dashboard.loadFailed') }}</span>
            <n-button size="small" @click="loadConversations">{{ t('dashboard.retry') }}</n-button>
          </div>
          <template v-else>
            <div v-if="recentConversations.length === 0" class="state-block state-block--empty">
              <span class="state-icon"><n-icon size="20"><ChatbubbleEllipsesOutline /></n-icon></span>
              <p class="state-title">{{ t('dashboard.noConversations') }}</p>
              <n-button type="primary" size="small" @click="$router.push('/chat')">
                {{ t('dashboard.newChat') }}
              </n-button>
            </div>
            <div v-else class="row-list">
              <div
                v-for="conv in recentConversations"
                :key="conv.id"
                class="row-item row-link cursor-pointer"
                role="link"
                tabindex="0"
                @click="$router.push(`/chat?conversation_id=${conv.id}`)"
                @keydown.enter.prevent="$router.push(`/chat?conversation_id=${conv.id}`)"
                @keydown.space.prevent="$router.push(`/chat?conversation_id=${conv.id}`)"
              >
                <span class="row-icon row-icon--accent"><n-icon size="16"><ChatbubbleEllipsesOutline /></n-icon></span>
                <div class="row-main">
                  <p class="row-title">{{ conv.title || t('dashboard.untitled') }}</p>
                  <p class="row-sub">{{ toPlainPreview(conv.last_message, 100) }}</p>
                </div>
                <span class="row-time">{{ formatDate(conv.updated_at) }}</span>
              </div>
            </div>
          </template>
        </div>
      </section>

      <!-- 最近文档 -->
      <section
        data-testid="home-recent-docs"
        class="panel"
      >
        <header class="panel-head">
          <span class="panel-icon"><n-icon size="16"><DocumentTextOutline /></n-icon></span>
          <div class="panel-heading">
            <h3 class="panel-title">{{ t('dashboard.home.recentDocs') }}</h3>
            <p class="panel-sub">
              <template v-if="docsState === 'ready'">{{ t('dashboard.home.recentDocsCount', { count: docsTotal }) }}</template>
              <span v-else class="sk sk-line sk-line--inline" />
            </p>
          </div>
          <n-button text type="primary" size="small" class="panel-link" data-testid="home-docs-view-all" @click="$router.push('/knowledge')">
            {{ t('dashboard.viewAll') }}
            <template #icon><n-icon size="13"><ChevronForwardOutline /></n-icon></template>
          </n-button>
        </header>
        <div class="panel-body">
          <div v-if="docsState === 'loading'" class="row-skeleton" data-testid="docs-skeleton" aria-hidden="true">
            <div v-for="i in 4" :key="i" class="row-skeleton-item">
              <span class="sk sk-tile" />
              <span class="sk-lines">
                <span class="sk sk-line" style="width: 58%" />
                <span class="sk sk-line sk-line--sm" style="width: 40%" />
              </span>
            </div>
          </div>
          <div v-else-if="docsState === 'error'" class="state-block" data-testid="docs-error">
            <span class="state-text">{{ t('dashboard.home.docsLoadFailed') }}</span>
            <n-button size="small" @click="loadDocs">{{ t('dashboard.retry') }}</n-button>
          </div>
          <div v-else-if="docs.length === 0" class="state-block state-block--empty" data-testid="docs-empty">
            <span class="state-icon"><n-icon size="20"><DocumentTextOutline /></n-icon></span>
            <p class="state-title">{{ t('dashboard.home.docsEmptyTitle') }}</p>
            <p class="state-desc">{{ t('dashboard.home.docsEmptyDesc') }}</p>
            <n-button type="primary" size="small" @click="$router.push('/knowledge')">
              {{ t('dashboard.home.docsEmptyAction') }}
            </n-button>
          </div>
          <div v-else class="row-list">
            <router-link
              v-for="doc in docs"
              :key="doc.id"
              :to="`/knowledge/${doc.id}`"
              class="row-item row-link home-row no-underline"
            >
              <span class="row-icon"><n-icon size="16"><DocumentOutline /></n-icon></span>
              <div class="row-main">
                <p class="row-title">{{ doc.title }}</p>
                <p class="row-sub">
                  {{ doc.file_type?.toUpperCase() }} · {{ formatSize(doc.file_size) }} · {{ formatDate(doc.updated_at || doc.created_at) }}
                </p>
              </div>
              <n-tag size="tiny" :bordered="false" :type="docStatusTone(doc.status)">{{ docStatusLabel(doc.status) }}</n-tag>
            </router-link>
          </div>
        </div>
      </section>
    </div>

    <!-- 最近核验 / 提示词 / 工作流 -->
    <div class="dash-grid-3">
      <section
        data-testid="home-recent-reviews"
        class="panel"
      >
        <header class="panel-head">
          <span class="panel-icon"><n-icon size="16"><ShieldCheckmarkOutline /></n-icon></span>
          <div class="panel-heading">
            <h3 class="panel-title">{{ t('dashboard.home.recentReviews') }}</h3>
            <p class="panel-sub">
              <template v-if="reviewsState === 'ready'">{{ t('dashboard.home.recentReviewsCount', { count: recentReviewsTotal }) }}</template>
              <span v-else class="sk sk-line sk-line--inline" />
            </p>
          </div>
          <n-button text type="primary" size="small" class="panel-link" data-testid="home-reviews-view-all" @click="$router.push('/reviews')">
            {{ t('dashboard.viewAll') }}
            <template #icon><n-icon size="13"><ChevronForwardOutline /></n-icon></template>
          </n-button>
        </header>
        <div class="panel-body">
          <div v-if="reviewsState === 'loading'" class="row-skeleton" data-testid="reviews-skeleton-home" aria-hidden="true">
            <div v-for="i in 2" :key="i" class="row-skeleton-item row-skeleton-item--text">
              <span class="sk-lines">
                <span class="sk sk-line" style="width: 64%" />
                <span class="sk sk-line sk-line--sm" style="width: 42%" />
              </span>
            </div>
          </div>
          <div v-else-if="reviewsState === 'error'" class="state-block" data-testid="reviews-home-error">
            <span class="state-text">{{ t('dashboard.home.reviewsLoadFailed') }}</span>
            <n-button size="small" @click="loadReviews">{{ t('dashboard.retry') }}</n-button>
          </div>
          <div v-else-if="recentReviews.length === 0" class="state-block state-block--empty" data-testid="reviews-home-empty">
            <span class="state-icon"><n-icon size="20"><ShieldCheckmarkOutline /></n-icon></span>
            <p class="state-title">{{ t('dashboard.home.reviewsEmptyTitle') }}</p>
            <p class="state-desc">{{ t('dashboard.home.reviewsEmptyDesc') }}</p>
            <n-button type="primary" size="small" @click="$router.push('/reviews')">
              {{ t('dashboard.home.reviewsEmptyAction') }}
            </n-button>
          </div>
          <div v-else class="row-list">
            <router-link
              v-for="item in recentReviews"
              :key="item.id"
              :to="`/reviews/${item.id}`"
              class="row-item row-link row-item--stack home-row no-underline"
            >
              <div class="row-inline">
                <p class="row-title">{{ item.title }}</p>
                <n-tag size="tiny" :bordered="false" :type="reviewStatusTone(item.status)">{{ reviewStatusLabel(item.status) }}</n-tag>
              </div>
              <div class="row-meta">
                <span class="tabular-nums">{{ t('dashboard.home.reviewProgress', { decided: item.decided_count ?? 0, total: item.item_count ?? 0 }) }}</span>
                <span aria-hidden="true">·</span>
                <span class="tabular-nums">{{ t('dashboard.home.reviewChanged', { n: item.changed_count ?? 0 }) }}</span>
                <template v-if="item.archived_at">
                  <span aria-hidden="true">·</span>
                  <span>{{ t('dashboard.home.reviewArchived') }}</span>
                </template>
              </div>
            </router-link>
          </div>
        </div>
      </section>

      <!-- 提示词模板 -->
      <section
        data-testid="home-prompts-card"
        class="panel"
      >
        <header class="panel-head">
          <span class="panel-icon"><n-icon size="16"><TerminalOutline /></n-icon></span>
          <div class="panel-heading">
            <h3 class="panel-title">{{ t('dashboard.home.promptsTitle') }}</h3>
            <p class="panel-sub">
              <template v-if="promptsState === 'ready'">{{ t('dashboard.home.promptsCount', { count: recentPromptsTotal }) }}</template>
              <span v-else class="sk sk-line sk-line--inline" />
            </p>
          </div>
          <n-button text type="primary" size="small" class="panel-link" data-testid="home-prompts-open" @click="$router.push('/prompts')">
            {{ t('dashboard.viewAll') }}
            <template #icon><n-icon size="13"><ChevronForwardOutline /></n-icon></template>
          </n-button>
        </header>
        <div class="panel-body">
          <div v-if="promptsState === 'loading'" class="row-skeleton" data-testid="prompts-skeleton-home" aria-hidden="true">
            <div v-for="i in 2" :key="i" class="row-skeleton-item row-skeleton-item--text">
              <span class="sk-lines">
                <span class="sk sk-line" style="width: 52%" />
                <span class="sk sk-line sk-line--sm" style="width: 74%" />
              </span>
            </div>
          </div>
          <div v-else-if="promptsState === 'error'" class="state-block" data-testid="prompts-home-error">
            <span class="state-text">{{ t('dashboard.home.promptsLoadFailed') }}</span>
            <n-button size="small" @click="loadPrompts">{{ t('dashboard.retry') }}</n-button>
          </div>
          <div v-else-if="recentPrompts.length === 0" class="state-block state-block--empty" data-testid="prompts-home-empty">
            <span class="state-icon"><n-icon size="20"><TerminalOutline /></n-icon></span>
            <p class="state-title">{{ t('dashboard.home.promptsEmptyTitle') }}</p>
            <p class="state-desc">{{ t('dashboard.home.promptsEmptyDesc') }}</p>
            <n-button type="primary" size="small" @click="$router.push('/prompts')">
              {{ t('dashboard.home.promptsEmptyAction') }}
            </n-button>
          </div>
          <div v-else class="row-list">
            <router-link
              v-for="prompt in recentPrompts"
              :key="prompt.id"
              to="/prompts"
              class="row-item row-link row-item--stack home-row no-underline"
            >
              <p class="row-title">{{ prompt.name }}</p>
              <p class="row-sub">{{ prompt.category || prompt.description || '—' }}</p>
            </router-link>
          </div>
        </div>
      </section>

      <!-- 工作流 -->
      <section
        data-testid="home-workflows-card"
        class="panel"
      >
        <header class="panel-head">
          <span class="panel-icon"><n-icon size="16"><GitNetworkOutline /></n-icon></span>
          <div class="panel-heading">
            <h3 class="panel-title">{{ t('dashboard.home.workflowsTitle') }}</h3>
            <p class="panel-sub">
              <template v-if="workflowsState === 'ready'">{{ t('dashboard.home.workflowsCount', { count: recentWorkflowsTotal }) }}</template>
              <span v-else class="sk sk-line sk-line--inline" />
            </p>
          </div>
          <n-button text type="primary" size="small" class="panel-link" data-testid="home-workflows-open" @click="$router.push('/workflow')">
            {{ t('dashboard.viewAll') }}
            <template #icon><n-icon size="13"><ChevronForwardOutline /></n-icon></template>
          </n-button>
        </header>
        <div class="panel-body">
          <div v-if="workflowsState === 'loading'" class="row-skeleton" data-testid="workflows-skeleton-home" aria-hidden="true">
            <div v-for="i in 2" :key="i" class="row-skeleton-item row-skeleton-item--text">
              <span class="sk-lines">
                <span class="sk sk-line" style="width: 52%" />
                <span class="sk sk-line sk-line--sm" style="width: 74%" />
              </span>
            </div>
          </div>
          <div v-else-if="workflowsState === 'error'" class="state-block" data-testid="workflows-home-error">
            <span class="state-text">{{ t('dashboard.home.workflowsLoadFailed') }}</span>
            <n-button size="small" @click="loadWorkflows">{{ t('dashboard.retry') }}</n-button>
          </div>
          <div v-else-if="recentWorkflows.length === 0" class="state-block state-block--empty" data-testid="workflows-home-empty">
            <span class="state-icon"><n-icon size="20"><GitNetworkOutline /></n-icon></span>
            <p class="state-title">{{ t('dashboard.home.workflowsEmptyTitle') }}</p>
            <p class="state-desc">{{ t('dashboard.home.workflowsEmptyDesc') }}</p>
            <n-button type="primary" size="small" @click="$router.push('/workflow')">
              {{ t('dashboard.home.workflowsEmptyAction') }}
            </n-button>
          </div>
          <div v-else class="row-list">
            <router-link
              v-for="flow in recentWorkflows"
              :key="flow.id"
              to="/workflow"
              class="row-item row-link row-item--stack home-row no-underline"
            >
              <div class="row-inline">
                <p class="row-title">{{ flow.name }}</p>
                <span class="row-status">{{ flow.is_active ? t('dashboard.home.workflowActive') : t('dashboard.home.workflowInactive') }}</span>
              </div>
              <p class="row-sub">{{ flow.description || '—' }}</p>
            </router-link>
          </div>
        </div>
      </section>
    </div>

    <!-- 数据概览 KPI（纯展示卡：不带 hover/点击样式） -->
    <section data-testid="home-stats" class="dash-block">
      <div class="dash-block-head">
        <div class="dash-block-heading">
          <h2 class="dash-section-title">{{ t('dashboard.overview') }}</h2>
          <p class="dash-section-desc">{{ t('dashboard.overviewDesc') }}</p>
        </div>
      </div>
      <div v-if="statsState === 'loading'" class="kpi-grid" data-testid="kpi-skeleton" aria-hidden="true">
        <div v-for="i in 4" :key="i" class="kpi-card kpi-card--skeleton">
          <span class="sk sk-tile" />
          <span class="sk sk-line" style="width: 46%; margin-top: 14px" />
          <span class="sk sk-line sk-line--lg" style="width: 64%; margin-top: 10px" />
        </div>
      </div>
      <div
        v-else-if="statsState === 'error'"
        class="state-block state-block--card"
        data-testid="kpi-error"
      >
        <span class="state-text">{{ t('dashboard.loadFailed') }}</span>
        <n-button size="small" @click="loadStats">{{ t('dashboard.retry') }}</n-button>
      </div>
      <div v-else-if="statsDegraded && !statsEverReady" class="state-block state-block--card state-block--warn">
        <span class="state-text state-text--warn">{{ t('dashboard.statsUnavailable') }}</span>
        <n-button size="small" @click="loadStats">{{ t('dashboard.retry') }}</n-button>
      </div>
      <div v-else class="kpi-grid">
        <div
          v-if="statsDegraded"
          class="notice notice--warn"
          data-testid="stats-degraded"
        >
          {{ t('dashboard.statsStale') }}
        </div>
        <div
          v-for="card in statCards"
          :key="card.key"
          class="kpi-card"
        >
          <div class="kpi-top">
            <span class="kpi-label">{{ card.label }}</span>
            <span class="kpi-icon"><n-icon size="16"><component :is="card.icon" /></n-icon></span>
          </div>
          <p class="stat-value">{{ card.value }}</p>
          <p class="kpi-hint">{{ card.hint }}</p>
        </div>
      </div>
    </section>

    <!-- 活动趋势 + RAG 检索质量 -->
    <div class="dash-grid-3">
      <section class="panel dash-span-2">
        <header class="panel-head">
          <span class="panel-icon"><n-icon size="16"><TrendingUpOutline /></n-icon></span>
          <div class="panel-heading">
            <h3 class="panel-title">{{ t('dashboard.activityTrend') }}</h3>
            <p class="panel-sub">{{ t('dashboard.activitySubtitle') }}</p>
          </div>
          <span v-if="statsState === 'ready' && !statsDegraded" class="panel-meta">
            {{ t('dashboard.home.activityTotal', { total: activityTotal }) }}
          </span>
        </header>
        <div class="chart-body">
          <div v-if="statsState === 'loading'" class="chart-skeleton" data-testid="chart-skeleton" aria-hidden="true">
            <div
              v-for="i in 7"
              :key="i"
              class="chart-skeleton-bar"
              :style="{ height: `${30 + ((i * 37) % 60)}%` }"
            />
          </div>
          <div v-else-if="statsState === 'error'" class="state-block" data-testid="chart-error">
            <span class="state-text">{{ t('dashboard.loadFailed') }}</span>
            <n-button size="small" @click="loadStats">{{ t('dashboard.retry') }}</n-button>
          </div>
          <div v-else-if="statsDegraded && !statsEverReady" class="state-block">
            <span class="state-text">{{ t('dashboard.dataUnavailable') }}</span>
          </div>
          <div v-else-if="!hasActivity" class="state-block">
            <span class="state-text">{{ t('dashboard.activityNoData') }}</span>
          </div>
          <div v-else ref="chartRef" class="chart-canvas"></div>
        </div>
      </section>

      <!-- RAG 命中率模块 -->
      <section class="panel">
        <header class="panel-head">
          <span class="panel-icon"><n-icon size="16"><AnalyticsOutline /></n-icon></span>
          <div class="panel-heading">
            <h3 class="panel-title">{{ t('dashboard.ragStats') }}</h3>
            <p class="panel-sub">{{ t('dashboard.ragSubtitle7d') }}</p>
          </div>
          <n-tag v-if="ragHasData" :type="ragQualityTag" size="tiny" round>{{ ragQualityLabel }}</n-tag>
          <n-tag v-else type="default" size="tiny" round>{{ t('dashboard.ragNoData') }}</n-tag>
        </header>
        <div class="panel-body">
          <div v-if="ragState === 'loading'" data-testid="rag-skeleton" aria-hidden="true">
            <div class="rag-skeleton-head">
              <span class="sk sk-line sk-line--sm" style="width: 30%" />
              <span class="sk sk-line" style="width: 100%; margin-top: 12px" />
            </div>
            <div class="rag-tiles">
              <div v-for="i in 3" :key="i" class="rag-tile rag-tile--skeleton">
                <span class="sk sk-line sk-line--sm" style="width: 70%" />
                <span class="sk sk-line" style="width: 46%; margin-top: 8px" />
              </div>
            </div>
          </div>
          <div v-else-if="ragState === 'error' || (ragDegraded && !ragEverReady)" class="state-block" data-testid="rag-error">
            <span class="state-text">
              {{ ragDegraded ? t('dashboard.dataUnavailable') : t('dashboard.loadFailed') }}
            </span>
            <span class="state-desc">{{ t('dashboard.errorHint') }}</span>
            <n-button size="small" @click="loadRag">{{ t('dashboard.retry') }}</n-button>
          </div>
          <template v-else>
            <div
              v-if="ragDegraded"
              class="notice notice--warn"
              data-testid="rag-degraded"
            >
              {{ t('dashboard.statsStale') }}
            </div>
            <div v-if="ragHasData" class="rag-rate">
              <div class="rag-rate-head">
                <span class="rag-rate-label">{{ t('dashboard.hitRate') }}</span>
                <span class="rag-rate-value" :class="hitRateClass">{{ ragStats.hitRate }}<span class="rag-rate-unit">%</span></span>
              </div>
              <n-progress
                type="line"
                :percentage="ragStats.hitRate"
                :show-indicator="false"
                :height="8"
                :border-radius="4"
                :fill-border-radius="4"
                :color="ragStats.hitRate > 60 ? CHART_COLORS.secondary : ragStats.hitRate > 30 ? CHART_COLORS.warning : CHART_COLORS.danger"
                :rail-color="isDark ? '#1f2937' : '#f1f5f9'"
              />
            </div>
            <div v-else class="rag-empty">
              <span class="state-icon"><n-icon :size="18"><AnalyticsOutline /></n-icon></span>
              <p class="state-text">{{ t('dashboard.ragNoDataHint') }}</p>
            </div>
            <div class="rag-tiles">
              <div class="rag-tile">
                <p class="rag-tile-label">{{ t('dashboard.queries7d') }}</p>
                <p class="rag-tile-value">{{ ragStats.totalQueries.toLocaleString() }}</p>
              </div>
              <div class="rag-tile" :class="{ 'rag-tile--hit': ragStats.hits > 0 }">
                <p class="rag-tile-label">{{ t('dashboard.hits') }}</p>
                <p class="rag-tile-value" :class="{ 'is-hit': ragStats.hits > 0 }">{{ ragStats.hits.toLocaleString() }}</p>
              </div>
              <div class="rag-tile">
                <p class="rag-tile-label">{{ t('dashboard.avgDocs') }}</p>
                <p
                  class="rag-tile-value"
                  :title="ragStats.totalQueries > 0 ? undefined : t('dashboard.avgDocsNoData')"
                >{{ ragStats.totalQueries > 0 ? ragStats.avgDocs.toLocaleString(undefined, { maximumFractionDigits: 2 }) : '—' }}</p>
              </div>
            </div>
          </template>
        </div>
      </section>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, onUnmounted, computed, watch, nextTick } from 'vue'
import { useI18n } from 'vue-i18n'
import { NButton, NIcon, NProgress, NTag } from 'naive-ui'
import { useUserStore } from '@/stores/user'
import { useIsDark } from '@/composables/useIsDark'
import DocMindMark from '@/components/brand/DocMindMark.vue'
import { getUserStats } from '@/api/user'
import { getConversations, type Conversation } from '@/api/conversation'
import { getRAGStats } from '@/api/monitoring'
import { getKnowledgeBases, type KnowledgeBase } from '@/api/knowledge'
import { reviewsApi, type ReviewCaseSummary, type ReviewCaseStatus } from '@/api/reviews'
import { getPrompts, type PromptTemplate } from '@/api/prompt'
import { getWorkflows, type Workflow } from '@/api/workflow'
import { apiUnwrap } from '@/utils/apiUnwrap'
import { FIRST_SCREEN_REQUEST_CONFIG } from '@/utils/request'
import { formatFileSize, formatDate as formatDateUtil } from '@/utils/format'
import { CHART_COLORS, CHART_THEME, DARK_CHART_THEME } from '@/utils/chartTheme'
import { classifyRagQuality } from '@/utils/ragQuality'
import { toPlainPreview } from '@/utils/plainText'
import {
  ChatbubbleEllipsesOutline, TextOutline, DocumentOutline, DocumentTextOutline,
  ServerOutline, CloudUploadOutline, SearchOutline, TimeOutline,
  ChevronForwardOutline, AnalyticsOutline, TrendingUpOutline,
  HardwareChipOutline, ArrowForwardOutline, HelpCircleOutline,
  ShieldCheckmarkOutline, TerminalOutline, GitNetworkOutline,
} from '@vicons/ionicons5'
import OnboardingChecklist from './components/OnboardingChecklist.vue'
import echarts from '@/utils/echarts'
import type { EChartsType } from 'echarts/core'

const { t, locale } = useI18n()
const userStore = useUserStore()
const isDark = useIsDark()
const userInfo = computed(() => userStore.userInfo)

const todayLabel = computed(() =>
  new Intl.DateTimeFormat(locale.value, { month: 'long', day: 'numeric', weekday: 'long' }).format(new Date()),
)

const stats = ref({
  conversation_count: 0,
  message_count: 0,
  file_count: 0,
  knowledge_count: 0,
  storage_used: 0,
  storage_limit: 0,
  activity_trend: [0, 0, 0, 0, 0, 0, 0]
})

const ragStats = ref({
  hitRate: 0,
  totalQueries: 0,
  hits: 0,
  avgDocs: 0
})

const recentConversations = ref<Conversation[]>([])
const docs = ref<KnowledgeBase[]>([])
const docsTotal = ref(0)
const recentReviews = ref<ReviewCaseSummary[]>([])
const recentReviewsTotal = ref(0)
const recentPrompts = ref<PromptTemplate[]>([])
const recentPromptsTotal = ref(0)
const recentWorkflows = ref<Workflow[]>([])
const recentWorkflowsTotal = ref(0)
const chartRef = ref<HTMLElement | null>(null)
let chart: EChartsType | null = null

/** 分块加载状态：各路请求独立落位（骨架 → 内容 / 错误态 + 重试） */
type BlockState = 'loading' | 'ready' | 'error'
const statsState = ref<BlockState>('loading')
const convState = ref<BlockState>('loading')
const ragState = ref<BlockState>('loading')
const docsState = ref<BlockState>('loading')
const reviewsState = ref<BlockState>('loading')
const promptsState = ref<BlockState>('loading')
const workflowsState = ref<BlockState>('loading')
/** 「曾就绪」记忆位（T8）：首次拿到非降级真实统计后置 true，刷新期间不回落。 */
const statsEverReady = ref(false)
const statsDegraded = ref(false)
const ragDegraded = ref(false)
const ragEverReady = ref(false)

const statCards = computed(() => [
  {
    key: 'conversations',
    label: t('dashboard.conversations'),
    value: stats.value.conversation_count.toLocaleString(),
    hint: t('dashboard.home.kpiConversationsHint', { count: stats.value.message_count }),
    icon: ChatbubbleEllipsesOutline,
  },
  {
    key: 'messages',
    label: t('dashboard.messages'),
    value: stats.value.message_count.toLocaleString(),
    hint: t('dashboard.home.kpiMessagesHint'),
    icon: TextOutline,
  },
  {
    key: 'files',
    label: t('dashboard.files'),
    value: stats.value.file_count.toLocaleString(),
    hint: t('dashboard.home.kpiFilesHint', { count: stats.value.knowledge_count }),
    icon: DocumentOutline,
  },
  {
    key: 'storage',
    label: t('dashboard.storage'),
    value: formatSize(stats.value.storage_used),
    hint: stats.value.storage_limit > 0
      ? `${formatSize(stats.value.storage_used)} / ${formatSize(stats.value.storage_limit)}`
      : t('dashboard.home.storageNoLimit'),
    icon: ServerOutline,
  },
])
const hasActivity = computed(() => stats.value.activity_trend.some((value) => value > 0))
const activityTotal = computed(() => stats.value.activity_trend.reduce((sum, value) => sum + value, 0))
const activityDayLabels = computed(() => {
  const formatter = new Intl.DateTimeFormat(locale.value, { weekday: 'short' })
  return Array.from({ length: 7 }, (_, index) =>
    formatter.format(new Date(Date.now() - (6 - index) * 24 * 60 * 60 * 1000))
  )
})
const ragHasData = computed(() => ragStats.value.totalQueries > 0)
// 档位先看样本量：1–4 次检索不足以判质量，一律显示「样本不足」。
const ragQualityLevel = computed(() =>
  classifyRagQuality(ragStats.value.totalQueries, ragStats.value.hitRate)
)
const hitRateClass = computed(() => {
  if (ragQualityLevel.value === 'no-data' || ragQualityLevel.value === 'insufficient') {
    return 'text-slate-900 dark:text-white'
  }
  const rate = ragStats.value.hitRate
  return rate > 60
    ? 'text-emerald-700 dark:text-emerald-400'
    : rate > 30
      ? 'text-amber-700 dark:text-amber-400'
      : 'text-red-600 dark:text-red-400'
})
const ragQualityLabel = computed(() => {
  switch (ragQualityLevel.value) {
    case 'good': return t('dashboard.ragQualityGood')
    case 'fair': return t('dashboard.ragQualityMedium')
    case 'poor': return t('dashboard.ragQualityPoor')
    case 'insufficient': return t('dashboard.ragQualityInsufficient')
    default: return t('dashboard.ragNoData')
  }
})
const ragQualityTag = computed(() => {
  switch (ragQualityLevel.value) {
    case 'good': return 'success'
    case 'fair': return 'warning'
    case 'poor': return 'error'
    default: return 'default'
  }
})

const formatSize = (bytes: number) => formatFileSize(bytes)
const formatDate = (date: string) => formatDateUtil(date)

const docStatusTone = (status: KnowledgeBase['status']): 'default' | 'success' | 'warning' | 'error' => {
  if (status === 'indexed' || status === 'completed') return 'success'
  if (status === 'failed') return 'error'
  if (status === 'pending' || status === 'uploaded') return 'default'
  return 'warning'
}
const docStatusLabel = (status: KnowledgeBase['status']) => {
  if (status === 'indexed' || status === 'completed') return t('dashboard.home.docStatusIndexed')
  if (status === 'failed') return t('dashboard.home.docStatusFailed')
  if (status === 'pending' || status === 'uploaded') return t('dashboard.home.docStatusPending')
  return t('dashboard.home.docStatusProcessing')
}
const reviewStatusTone = (status: ReviewCaseStatus): 'default' | 'success' | 'warning' | 'error' => {
  switch (status) {
    case 'completed': return 'success'
    case 'in_review': return 'warning'
    case 'blocked': return 'error'
    default: return 'default'
  }
}
const reviewStatusLabel = (status: ReviewCaseStatus) => {
  switch (status) {
    case 'completed': return t('dashboard.home.reviewStatusCompleted')
    case 'in_review': return t('dashboard.home.reviewStatusInReview')
    case 'blocked': return t('dashboard.home.reviewStatusBlocked')
    default: return t('dashboard.home.reviewStatusReady')
  }
}

const initChart = () => {
  if (!chartRef.value) return
  chart?.dispose()
  chart = echarts.init(chartRef.value)
  updateChart()
}

const updateChart = () => {
  if (!chart) return
  const theme = isDark.value ? DARK_CHART_THEME : CHART_THEME
  const option = {
    tooltip: theme.tooltip,
    grid: { ...theme.grid, left: '2%', right: '3%', bottom: '3%', top: '10%' },
    xAxis: {
      ...theme.xAxis,
      type: 'category',
      // 后端 activity_trend 是「今天往前 7 天」滚动序列；标签按真实日期生成。
      data: activityDayLabels.value,
      splitLine: { show: false }
    },
    yAxis: { ...theme.yAxis, type: 'value' },
    series: [{
      data: stats.value.activity_trend,
      type: 'bar',
      barWidth: '56%',
      itemStyle: {
        color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
          { offset: 0, color: CHART_COLORS.primary },
          { offset: 1, color: CHART_COLORS.sky }
        ]),
        borderRadius: [4, 4, 0, 0]
      },
      emphasis: {
        itemStyle: {
          color: CHART_COLORS.primary
        }
      }
    }]
  }
  chart.setOption(option, { notMerge: true })
}

const handleResize = () => chart?.resize()

watch(
  () => stats.value.activity_trend,
  () => {
    if (!chartRef.value) return
    if (!chart) initChart()
    else updateChart()
  },
  { deep: true }
)
watch(locale, () => {
  if (chart) updateChart()
})

watch(isDark, () => {
  if (chart) updateChart()
})

// ---- 分块加载器：各路请求并行发起，各自落位、各自骨架/错误态 ----

/** 统计请求序号：并发刷新时只让最新一次请求落位（旧请求成功/失败均丢弃） */
let statsSeq = 0

const loadStats = async () => {
  const seq = ++statsSeq
  statsState.value = 'loading'
  try {
    const statsRes = await getUserStats(FIRST_SCREEN_REQUEST_CONFIG)
    if (seq !== statsSeq) return
    if (!statsRes.data) throw new Error('empty user-stats payload')
    const degraded = statsRes.data.degraded === true
    statsDegraded.value = degraded
    // issue #301：降级响应（200 + 全零）不得覆盖已展示的真实数据，更不能驱动清单进度
    if (!degraded) {
      stats.value = {
        conversation_count: statsRes.data.conversation_count || 0,
        message_count: statsRes.data.message_count || 0,
        file_count: statsRes.data.file_count || 0,
        knowledge_count: statsRes.data.knowledge_count || 0,
        storage_used: statsRes.data.storage_used || 0,
        storage_limit: statsRes.data.storage_limit || 0,
        activity_trend: statsRes.data.activity_trend || [0, 0, 0, 0, 0, 0, 0]
      }
      statsEverReady.value = true
    }
    statsState.value = 'ready'
    // 等本区块内容（含图表容器）渲染后再初始化，不依赖其它区块
    await nextTick()
    if (seq === statsSeq) initChart()
  } catch {
    if (seq !== statsSeq) return
    statsState.value = 'error'
  }
}

const loadConversations = async () => {
  convState.value = 'loading'
  try {
    const convRes = await getConversations(undefined, FIRST_SCREEN_REQUEST_CONFIG)
    const convData = convRes.data as unknown as Record<string, unknown>
    const convInner = convData?.data as Record<string, unknown> | undefined
    if (convInner?.data && Array.isArray(convInner.data)) {
      // 过滤失败/空会话（只剩用户单条消息），只展示完整问答
      recentConversations.value = (convInner.data as Conversation[])
        .filter((c) => (c.message_count ?? 0) >= 2)
        .slice(0, 5)
    }
    convState.value = 'ready'
  } catch {
    convState.value = 'error'
  }
}

const loadRag = async () => {
  ragState.value = 'loading'
  try {
    const ragRes = await getRAGStats()
    if (!ragRes.data) throw new Error('empty rag-stats payload')
    const degraded = ragRes.data.degraded === true
    ragDegraded.value = degraded
    // 降级响应不得覆盖上次真实数据；从未成功过则显示「暂不可用」而不是 0/暂无数据。
    if (!degraded) {
      ragStats.value = {
        hitRate: ragRes.data.hit_rate || 0,
        totalQueries: ragRes.data.total_queries_7d || 0,
        hits: ragRes.data.hits_with_documents || 0,
        avgDocs: ragRes.data.avg_documents_retrieved || 0
      }
      ragEverReady.value = true
    }
    ragState.value = 'ready'
  } catch {
    ragState.value = 'error'
  }
}

let docsSeq = 0
const loadDocs = async () => {
  const seq = ++docsSeq
  docsState.value = 'loading'
  try {
    const res = await getKnowledgeBases({ page: 1, page_size: 5 }, { silent: true })
    if (seq !== docsSeq) return
    const data = apiUnwrap<{ data?: KnowledgeBase[]; total?: number }>(res)
    docs.value = Array.isArray(data?.data) ? data.data.slice(0, 5) : []
    docsTotal.value = typeof data?.total === 'number' ? data.total : docs.value.length
    docsState.value = 'ready'
  } catch {
    if (seq === docsSeq) docsState.value = 'error'
  }
}

let reviewsSeq = 0
const loadReviews = async () => {
  const seq = ++reviewsSeq
  reviewsState.value = 'loading'
  try {
    const res = await reviewsApi.list({ archived: 'all', page: 1, page_size: 3 })
    if (seq !== reviewsSeq) return
    const data = apiUnwrap<{ items?: ReviewCaseSummary[]; total?: number }>(res)
    recentReviews.value = Array.isArray(data?.items) ? data.items.slice(0, 3) : []
    recentReviewsTotal.value = typeof data?.total === 'number' ? data.total : recentReviews.value.length
    reviewsState.value = 'ready'
  } catch {
    if (seq !== reviewsSeq) reviewsState.value = 'error'
  }
}

let promptsSeq = 0
const loadPrompts = async () => {
  const seq = ++promptsSeq
  promptsState.value = 'loading'
  try {
    // 列表接口只返回数组、没有 total 字段；多取一些才能显示真实总数，
    // 页面上仍只展示前 3 个最近模板（此前 limit=3 会把总数错显示成 3）。
    const res = await getPrompts({ skip: 0, limit: 200 })
    if (seq !== promptsSeq) return
    const data = apiUnwrap<PromptTemplate[] | { items?: PromptTemplate[]; data?: PromptTemplate[] }>(res)
    const list = Array.isArray(data)
      ? data
      : Array.isArray(data?.items)
        ? data.items
        : Array.isArray(data?.data)
          ? data.data
          : []
    recentPrompts.value = list.slice(0, 3)
    recentPromptsTotal.value = list.length
    promptsState.value = 'ready'
  } catch {
    if (seq === promptsSeq) promptsState.value = 'error'
  }
}

let workflowsSeq = 0
const loadWorkflows = async () => {
  const seq = ++workflowsSeq
  workflowsState.value = 'loading'
  try {
    const res = await getWorkflows({ skip: 0, limit: 3 }, { silent: true })
    if (seq !== workflowsSeq) return
    const data = apiUnwrap<{ items?: Workflow[]; total?: number }>(res)
    recentWorkflows.value = Array.isArray(data?.items) ? data.items.slice(0, 3) : []
    recentWorkflowsTotal.value = typeof data?.total === 'number' ? data.total : recentWorkflows.value.length
    workflowsState.value = 'ready'
  } catch {
    if (seq !== workflowsSeq) workflowsState.value = 'error'
  }
}

/** 首屏各路请求一次性并行发出，谁先到谁先替换自己的区块 */
const loadData = () => {
  void loadStats()
  void loadConversations()
  void loadRag()
  void loadDocs()
  void loadReviews()
  void loadPrompts()
  void loadWorkflows()
}

onMounted(() => {
  loadData()
  window.addEventListener('resize', handleResize)
})

onUnmounted(() => {
  window.removeEventListener('resize', handleResize)
  chart?.dispose()
  chart = null
})
</script>

<style scoped>
/* ===== 工作台：纸面画布 + 纯白卡片 + 发丝线 + 单一动作蓝 ===== */
.user-dashboard {
  max-width: 1280px;
  margin: 0 auto;
  padding: 26px 32px 56px;
  display: flex;
  flex-direction: column;
  gap: 28px;
  color: var(--c-text-1);
}
@media (max-width: 767px) {
  .user-dashboard {
    padding: 18px 16px 40px;
    gap: 22px;
  }
}

/* ===== 欢迎区 ===== */
.dash-hero {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
  flex-wrap: wrap;
}
.dash-hero-copy {
  display: flex;
  align-items: center;
  gap: 14px;
  min-width: 0;
}
.dash-hero-mark {
  display: none;
  align-items: center;
  justify-content: center;
  width: 46px;
  height: 46px;
  flex-shrink: 0;
  border-radius: 14px;
  background: var(--c-surface);
  color: var(--c-primary);
  border: 1px solid var(--c-border);
  box-shadow: var(--shadow-1);
}
@media (min-width: 640px) {
  .dash-hero-mark {
    display: inline-flex;
  }
}
.dash-eyebrow {
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.02em;
  color: var(--c-text-4);
}
.dash-title {
  margin-top: 4px;
  font-size: 28px;
  line-height: 1.2;
  font-weight: 600;
  letter-spacing: -0.025em;
  color: var(--c-text-1);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
@media (max-width: 767px) {
  .dash-title {
    font-size: 23px;
  }
}
.dash-subtitle {
  margin-top: 6px;
  font-size: 14.5px;
  color: var(--c-text-3);
}
.dash-hero-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.dash-btn {
  --n-height: 38px !important;
  --n-border-radius: 10px !important;
  font-weight: 500;
}
.dash-btn--ghost {
  --n-color: var(--c-surface) !important;
  --n-color-hover: var(--c-surface) !important;
  --n-color-pressed: var(--c-surface-2) !important;
  --n-color-focus: var(--c-surface) !important;
  --n-text-color: var(--c-text-1) !important;
  --n-text-color-hover: var(--c-text-1) !important;
  --n-text-color-pressed: var(--c-text-1) !important;
  --n-text-color-focus: var(--c-text-1) !important;
  --n-border: 1px solid var(--c-border) !important;
  --n-border-hover: 1px solid var(--c-border-strong) !important;
  --n-border-pressed: 1px solid var(--c-border-strong) !important;
  --n-border-focus: 1px solid var(--c-primary) !important;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.04);
}

/* ===== 区块标题 ===== */
.dash-block {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.dash-block-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}
.dash-block-heading {
  min-width: 0;
}
.dash-section-title {
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.015em;
  color: var(--c-text-1);
}
.dash-section-desc {
  margin-top: 3px;
  font-size: 13.5px;
  color: var(--c-text-3);
}
.dash-help-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  min-height: 34px;
  padding: 0 13px;
  border-radius: 999px;
  border: 1px solid var(--c-border);
  background: var(--c-surface);
  color: var(--c-text-2);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.03);
  transition:
    border-color 0.15s ease,
    color 0.15s ease,
    box-shadow 0.2s ease;
}
.dash-help-btn:hover {
  border-color: var(--c-border-strong);
  color: var(--c-primary);
  box-shadow: 0 4px 12px -6px rgba(0, 0, 0, 0.14);
}

/* ===== 快捷入口 ===== */
.quick-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 14px;
}
@media (max-width: 767px) {
  .quick-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
.quick-card {
  display: flex;
  align-items: center;
  gap: 13px;
  width: 100%;
  padding: 17px 18px;
  border-radius: 16px;
  border: 1px solid var(--c-border);
  background: var(--c-surface);
  text-align: left;
  box-shadow: var(--shadow-card);
  cursor: pointer;
  transition:
    border-color var(--dur-2) var(--ease-out),
    box-shadow var(--dur-2) var(--ease-out),
    transform var(--dur-2) var(--ease-out);
}
.quick-card:hover {
  border-color: rgba(0, 113, 227, 0.28);
  box-shadow: 0 12px 28px -14px rgba(0, 0, 0, 0.16), 0 2px 6px rgba(0, 0, 0, 0.04);
  transform: translateY(-2px);
}
.quick-card:active {
  transform: translateY(0) scale(0.995);
}
.quick-card:focus-visible {
  outline: 2px solid var(--c-primary);
  outline-offset: 2px;
}
.quick-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 42px;
  height: 42px;
  flex-shrink: 0;
  border-radius: 12px;
  background: var(--c-surface-2);
  border: 1px solid var(--c-hairline);
  color: var(--c-text-3);
  transition:
    background-color var(--dur-2) var(--ease-out),
    color var(--dur-2) var(--ease-out);
}
.quick-card--accent .quick-icon {
  background: var(--c-accent-bg);
  border-color: transparent;
  color: var(--c-primary);
}
.quick-card:hover .quick-icon {
  color: var(--c-primary);
}
.quick-card--accent:hover .quick-icon {
  background: var(--c-primary);
  color: #ffffff;
}
.quick-text {
  display: flex;
  flex-direction: column;
  min-width: 0;
  flex: 1 1 auto;
}
.quick-title {
  display: block;
  font-size: 14px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--c-text-1);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.quick-desc {
  display: -webkit-box;
  margin-top: 3px;
  font-size: 12.5px;
  line-height: 1.5;
  color: var(--c-text-3);
  -webkit-line-clamp: 2;
  line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.quick-arrow {
  flex-shrink: 0;
  display: inline-flex;
  color: var(--c-text-5);
  transition:
    color var(--dur-2) var(--ease-out),
    transform var(--dur-2) var(--ease-out);
}
.quick-card:hover .quick-arrow {
  color: var(--c-primary);
  transform: translateX(2px);
}

/* ===== 通用卡片面板 ===== */
.dash-grid-2 {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 16px;
}
@media (min-width: 1200px) {
  .dash-grid-2 {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
.dash-grid-3 {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 16px;
}
@media (min-width: 1024px) {
  .dash-grid-3 {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
@media (min-width: 1200px) {
  .dash-span-2 {
    grid-column: span 2;
  }
}
.panel {
  display: flex;
  flex-direction: column;
  border-radius: 16px;
  border: 1px solid var(--c-border);
  background: var(--c-surface);
  box-shadow: var(--shadow-card);
  overflow: hidden;
  min-width: 0;
}
.panel-head {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 14px 16px;
  border-bottom: 1px solid var(--c-hairline);
}
.panel-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  flex-shrink: 0;
  border-radius: 9px;
  background: var(--c-surface-2);
  border: 1px solid var(--c-hairline);
  color: var(--c-text-3);
}
.panel-heading {
  min-width: 0;
  flex: 1 1 auto;
}
.panel-title {
  font-size: 14px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--c-text-1);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.panel-sub {
  margin-top: 2px;
  font-size: 12px;
  color: var(--c-text-4);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.panel-link {
  flex-shrink: 0;
  color: var(--c-primary) !important;
  font-size: 12.5px !important;
  font-weight: 500;
}
.panel-link:hover {
  background: var(--c-primary-softer) !important;
  border-radius: 8px;
}
.panel-meta {
  flex-shrink: 0;
  font-size: 12px;
  color: var(--c-text-4);
  font-variant-numeric: tabular-nums;
}
.panel-body {
  padding: 10px 10px 12px;
  flex: 1 1 auto;
  min-height: 0;
}

/* ===== 列表行 ===== */
.row-list {
  display: flex;
  flex-direction: column;
  gap: 1px;
}
.row-item {
  display: flex;
  align-items: center;
  gap: 11px;
  padding: 9px 8px;
  border-radius: 10px;
  min-width: 0;
  transition: background-color var(--dur-1) ease;
}
.row-item--stack {
  flex-direction: column;
  align-items: stretch;
  gap: 4px;
}
.row-link {
  color: inherit;
  text-decoration: none;
}
.row-link:hover {
  background: var(--c-hover);
}
.row-link:focus-visible {
  outline: 2px solid var(--c-primary);
  outline-offset: -2px;
}
.row-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  flex-shrink: 0;
  border-radius: 9px;
  background: var(--c-surface-2);
  border: 1px solid var(--c-hairline);
  color: var(--c-text-3);
}
.row-icon--accent {
  background: var(--c-accent-bg);
  border-color: transparent;
  color: var(--c-primary);
}
.row-main {
  min-width: 0;
  flex: 1 1 auto;
}
.row-title {
  font-size: 13.5px;
  font-weight: 500;
  line-height: 1.4;
  color: var(--c-text-1);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.row-sub {
  margin-top: 2px;
  font-size: 12px;
  line-height: 1.45;
  color: var(--c-text-4);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.row-time {
  flex-shrink: 0;
  font-size: 11.5px;
  color: var(--c-text-4);
  font-variant-numeric: tabular-nums;
}
.row-inline {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  min-width: 0;
}
.row-inline .row-title {
  min-width: 0;
}
.row-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 6px;
  font-size: 12px;
  color: var(--c-text-4);
}
.row-status {
  flex-shrink: 0;
  font-size: 11.5px;
  color: var(--c-text-4);
}

/* ===== 状态块 / 骨架 ===== */
.state-block {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 28px 16px;
  text-align: center;
}
.state-block--card {
  border-radius: 16px;
  border: 1px solid var(--c-border);
  background: var(--c-surface);
  box-shadow: var(--shadow-card);
  padding: 36px 16px;
}
.state-block--warn {
  border-color: rgba(154, 103, 0, 0.25);
  background: var(--c-warning-bg);
}
.state-block--empty {
  padding: 26px 16px;
}
.state-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  border-radius: 12px;
  background: var(--c-surface-2);
  border: 1px solid var(--c-hairline);
  color: var(--c-text-4);
}
.state-text {
  font-size: 13px;
  color: var(--c-text-3);
}
.state-text--warn {
  color: var(--c-warning);
}
.state-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--c-text-1);
}
.state-desc {
  max-width: 20rem;
  font-size: 12px;
  line-height: 1.5;
  color: var(--c-text-4);
}
.notice {
  grid-column: 1 / -1;
  padding: 7px 12px;
  border-radius: 9px;
  font-size: 12px;
  line-height: 1.5;
}
.notice--warn {
  border: 1px solid rgba(154, 103, 0, 0.22);
  background: var(--c-warning-bg);
  color: var(--c-warning);
}
.row-skeleton {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.row-skeleton-item {
  display: flex;
  align-items: center;
  gap: 11px;
  padding: 9px 8px;
}
.row-skeleton-item--text {
  padding: 11px 8px;
}
.sk-lines {
  display: flex;
  flex-direction: column;
  gap: 7px;
  min-width: 0;
  flex: 1 1 auto;
}
.sk {
  display: block;
  border-radius: 6px;
  background: linear-gradient(
    90deg,
    var(--c-surface-2) 0%,
    var(--c-surface) 50%,
    var(--c-surface-2) 100%
  );
  background-size: 200% 100%;
  animation: skeleton-sweep 1.6s var(--ease-in) infinite;
}
.sk-tile {
  width: 32px;
  height: 32px;
  flex-shrink: 0;
  border-radius: 9px;
}
.sk-line {
  display: block;
  height: 11px;
  border-radius: 5px;
}
.sk-line--sm {
  height: 9px;
  opacity: 0.75;
}
.sk-line--lg {
  height: 20px;
  border-radius: 7px;
}
.sk-line--inline {
  display: inline-block;
  width: 84px;
  height: 9px;
  vertical-align: middle;
}

/* ===== KPI 卡片 ===== */
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}
@media (min-width: 1024px) {
  .kpi-grid {
    grid-template-columns: repeat(4, minmax(0, 1fr));
  }
}
.kpi-card {
  padding: 18px 18px 16px;
  border-radius: 16px;
  border: 1px solid var(--c-border);
  background: var(--c-surface);
  box-shadow: var(--shadow-card);
  min-width: 0;
}
.kpi-card--skeleton {
  min-height: 124px;
}
.kpi-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 12px;
}
.kpi-label {
  font-size: 12.5px;
  font-weight: 500;
  color: var(--c-text-3);
}
.kpi-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  flex-shrink: 0;
  border-radius: 9px;
  background: var(--c-surface-2);
  border: 1px solid var(--c-hairline);
  color: var(--c-text-3);
}
.stat-value {
  font-size: 29px;
  line-height: 1.15;
  font-weight: 600;
  letter-spacing: -0.025em;
  font-variant-numeric: tabular-nums;
  color: var(--c-text-1);
}
.kpi-hint {
  margin-top: 5px;
  font-size: 12px;
  color: var(--c-text-4);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* ===== 图表 ===== */
.chart-body {
  height: 248px;
  padding: 14px 16px 12px;
}
.chart-canvas {
  width: 100%;
  height: 100%;
}
.chart-skeleton {
  display: flex;
  align-items: flex-end;
  gap: 14px;
  width: 100%;
  height: 100%;
  padding: 0 4px;
}
.chart-skeleton-bar {
  width: 100%;
  border-radius: 6px 6px 3px 3px;
  background: var(--c-surface-subtle);
}

/* ===== RAG 检索质量 ===== */
.rag-skeleton-head {
  margin-bottom: 14px;
}
.rag-rate {
  margin-bottom: 16px;
}
.rag-rate-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}
.rag-rate-label {
  font-size: 13px;
  color: var(--c-text-3);
}
.rag-rate-value {
  font-size: 24px;
  font-weight: 600;
  letter-spacing: -0.02em;
  font-variant-numeric: tabular-nums;
}
.rag-rate-unit {
  font-size: 13px;
  font-weight: 500;
  margin-left: 1px;
}
.rag-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  margin-bottom: 16px;
  padding: 22px 16px;
  border-radius: 12px;
  background: var(--c-surface-2);
  border: 1px solid var(--c-hairline);
  text-align: center;
}
.rag-tiles {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
}
.rag-tile {
  padding: 11px 10px;
  border-radius: 12px;
  background: var(--c-surface-2);
  border: 1px solid var(--c-hairline);
  text-align: center;
  min-width: 0;
}
.rag-tile--skeleton {
  text-align: left;
}
.rag-tile--hit {
  background: var(--c-success-bg);
  border-color: rgba(26, 127, 55, 0.18);
}
.rag-tile-label {
  margin-bottom: 4px;
  font-size: 11.5px;
  color: var(--c-text-4);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.rag-tile-value {
  font-size: 15px;
  font-weight: 600;
  letter-spacing: -0.01em;
  font-variant-numeric: tabular-nums;
  color: var(--c-text-1);
}
.rag-tile-value.is-hit {
  color: var(--c-success);
}

@media (prefers-reduced-motion: reduce) {
  .quick-card,
  .quick-arrow,
  .quick-icon,
  .row-item,
  .sk {
    transition: none;
    animation: none;
  }
  .quick-card:hover,
  .quick-card:active {
    transform: none;
  }
  .quick-card:hover .quick-arrow {
    transform: none;
  }
}
</style>
