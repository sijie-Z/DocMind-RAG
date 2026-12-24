<template>
  <div class="min-h-screen bg-transparent p-5 md:p-8">
    <div class="mx-auto max-w-7xl">
      <PageBreadcrumb :show-back="true" class="mb-3" />

      <div class="mb-6 flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
        <div class="min-w-0">
          <h1 class="text-[28px] font-semibold leading-tight tracking-[-0.02em] text-[#1d1d1f] dark:text-slate-100">
            {{ t('menu.promptPlayground') }}
          </h1>
          <p class="mt-1.5 max-w-3xl text-[15px] leading-relaxed text-[#6e6e73] dark:text-slate-400">
            {{ t('promptPlayground.subtitle') }}
          </p>
        </div>

        <!-- 列表页操作 -->
        <div v-if="!isDetail" class="flex shrink-0 flex-wrap items-center gap-2">
          <n-select
            v-model:value="statusFilter"
            :options="statusFilterOptions"
            :aria-label="t('promptPlayground.list.columns.status')"
            class="w-40"
            data-testid="pg-status-filter"
            @update:value="applyListFilter"
          />
          <n-button secondary round :loading="listLoading" data-testid="pg-list-refresh" @click="loadList">
            {{ t('promptPlayground.common.refresh') }}
          </n-button>
          <n-button v-if="isAdmin" type="primary" round data-testid="pg-create-open" @click="openCreate">
            <template #icon><n-icon><AddOutline /></n-icon></template>
            {{ t('promptPlayground.list.create') }}
          </n-button>
        </div>

        <!-- 详情页操作 -->
        <div v-else class="flex flex-wrap items-center gap-2">
          <n-button
            v-if="isAdmin"
            type="primary"
            :disabled="!canRun"
            :loading="runningAction"
            data-testid="pg-run-action"
            @click="runExperiment"
          >
            {{ t('promptPlayground.detail.run') }}
          </n-button>
          <n-popconfirm v-if="showReset" @positive-click="resetExperiment">
            <template #trigger>
              <n-button secondary :loading="resetting" data-testid="pg-reset-action">
                {{ t('promptPlayground.detail.reset') }}
              </n-button>
            </template>
            {{ t('promptPlayground.detail.resetConfirm') }}
          </n-popconfirm>
          <n-popconfirm v-if="showArchive" @positive-click="archiveExperiment">
            <template #trigger>
              <n-button secondary :loading="archiving" data-testid="pg-archive-action">
                {{ t('promptPlayground.detail.archive') }}
              </n-button>
            </template>
            {{ t('promptPlayground.detail.archiveConfirm') }}
          </n-popconfirm>
          <n-button
            v-if="canScoreRuns"
            secondary
            :loading="autoScoring"
            data-testid="pg-auto-score-action"
            @click="autoScore"
          >
            {{ t('promptPlayground.detail.autoScore') }}
          </n-button>
          <n-button secondary :loading="detailLoading" data-testid="pg-detail-refresh" @click="loadDetailPage">
            {{ t('promptPlayground.common.refresh') }}
          </n-button>
          <n-button secondary :loading="exporting" data-testid="pg-export-action" @click="exportExperiment">
            {{ t('promptPlayground.detail.export') }}
          </n-button>
        </div>
      </div>

      <n-alert v-if="actionError" type="error" :bordered="false" class="mb-4" data-testid="pg-action-error">
        {{ actionError }}
        <n-button text type="primary" class="ml-2" @click="actionError = ''">
          {{ t('promptPlayground.common.close') }}
        </n-button>
      </n-alert>
      <n-alert v-if="actionNotice" type="success" :bordered="false" class="mb-4" data-testid="pg-action-notice">
        {{ actionNotice }}
        <n-button text type="primary" class="ml-2" @click="actionNotice = ''">
          {{ t('promptPlayground.common.close') }}
        </n-button>
      </n-alert>

      <!-- ── 列表模式 ─────────────────────────────────────────────────── -->
      <template v-if="!isDetail">
        <n-alert v-if="listError" type="error" :bordered="false" class="mb-4" data-testid="pg-list-error">
          {{ t('promptPlayground.list.loadFailed') }}
          <n-button text type="primary" class="ml-2" data-testid="pg-list-retry" @click="loadList">
            {{ t('promptPlayground.common.retry') }}
          </n-button>
        </n-alert>

        <div>
          <div
            v-if="listLoading"
            data-testid="pg-list-skeleton"
            aria-hidden="true"
            class="rounded-[18px] border border-black/[0.06] bg-white p-5 shadow-[0_1px_2px_rgba(0,0,0,0.03)] dark:border-slate-700/70 dark:bg-slate-900"
          >
            <div class="flex items-center justify-between gap-3">
              <div class="h-4 w-32 rounded bg-slate-100 dark:bg-slate-800" />
              <div class="h-3 w-20 rounded bg-slate-100 dark:bg-slate-800" />
            </div>
            <div v-for="i in 4" :key="i" class="mt-4 flex items-center gap-4">
              <div class="h-4 flex-1 rounded bg-slate-100 dark:bg-slate-800" />
              <div class="h-4 w-16 rounded bg-slate-100 dark:bg-slate-800" />
              <div class="h-4 w-24 rounded bg-slate-100 dark:bg-slate-800" />
            </div>
          </div>
          <div
            v-else-if="!listError && experiments.length === 0"
            class="mx-auto flex w-full max-w-2xl flex-col items-center justify-center rounded-[18px] border border-black/[0.06] bg-white px-6 py-14 text-center shadow-[0_8px_30px_-20px_rgba(0,0,0,0.18)] dark:border-slate-700/70 dark:bg-slate-900/70"
            data-testid="pg-list-empty"
          >
            <div class="mb-5 flex h-14 w-14 items-center justify-center rounded-2xl bg-[#eef6ff] text-[#0071e3] dark:bg-blue-900/40 dark:text-blue-400">
              <n-icon size="26">
                <DocumentTextOutline />
              </n-icon>
            </div>
            <h2 class="mb-2 text-[18px] font-semibold tracking-[-0.01em] text-[#1d1d1f] dark:text-slate-100">
              {{ t('promptPlayground.list.empty') }}
            </h2>
            <p class="mb-6 max-w-md text-sm leading-relaxed text-[#6e6e73] dark:text-slate-400">
              {{ t('promptPlayground.list.emptyHint') }}
            </p>
            <n-button v-if="isAdmin" type="primary" round data-testid="pg-create-empty" @click="openCreate">
              <template #icon><n-icon><AddOutline /></n-icon></template>
              {{ t('promptPlayground.list.create') }}
            </n-button>
          </div>

          <section
            v-else-if="experiments.length > 0"
            class="overflow-hidden rounded-[18px] border border-black/[0.06] bg-white shadow-[0_1px_2px_rgba(0,0,0,0.03)] dark:border-slate-700/70 dark:bg-slate-900/70"
            data-testid="pg-list-table"
          >
            <div class="flex flex-wrap items-center justify-between gap-2 border-b border-black/[0.05] px-5 py-4 dark:border-slate-700/60">
              <h2 class="text-[15px] font-semibold tracking-[-0.01em] text-[#1d1d1f] dark:text-slate-100">
                {{ t('promptPlayground.list.title') }}
              </h2>
              <span class="text-[12px] tabular-nums text-[#86868b] dark:text-slate-400" data-testid="pg-list-count">
                {{ t('promptPlayground.list.count', { total: experimentsTotal }) }}
              </span>
            </div>
            <div class="overflow-x-auto">
              <table class="w-full border-collapse text-left text-[13px]">
                <thead>
                  <tr class="border-b border-black/[0.05] bg-[#fafafa] dark:border-slate-700/60 dark:bg-slate-800/40">
                    <th class="px-4 py-2.5 pl-5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.list.columns.name') }}</th>
                    <th class="px-4 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.list.columns.status') }}</th>
                    <th class="px-4 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.list.columns.dataset') }}</th>
                    <th class="px-4 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.list.columns.variants') }}</th>
                    <th class="px-4 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.list.columns.progress') }}</th>
                    <th class="px-4 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.list.columns.createdAt') }}</th>
                    <th class="px-4 py-2.5 pr-5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.list.columns.actions') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr
                    v-for="row in experiments"
                    :key="row.id"
                    class="border-b border-black/[0.04] align-top transition-colors last:border-b-0 hover:bg-black/[0.02] dark:border-slate-800/70 dark:hover:bg-slate-800/30"
                    :data-testid="`pg-experiment-row-${row.id}`"
                  >
                    <td class="max-w-[18rem] px-4 py-3.5 pl-5 pr-3">
                      <p class="truncate text-[14px] font-medium text-[#1d1d1f] dark:text-slate-100" :title="row.name">
                        {{ row.name }}
                      </p>
                      <p v-if="row.description" class="mt-0.5 line-clamp-2 text-[12px] leading-5 text-[#86868b] dark:text-slate-400">
                        {{ row.description }}
                      </p>
                    </td>
                    <td class="px-4 py-3.5">
                      <n-tag size="small" round :bordered="false" :type="statusTagType(row.status)">
                        {{ statusLabel(row.status) }}
                      </n-tag>
                    </td>
                    <td class="px-4 py-3.5 text-[#424245] dark:text-slate-300">
                      {{ t('promptPlayground.list.datasetCell', { kind: datasetLabel(row.dataset_kind), count: row.dataset_case_count }) }}
                    </td>
                    <td class="px-4 py-3.5 tabular-nums text-[#424245] dark:text-slate-300">
                      {{ t('promptPlayground.list.variantsValue', { count: row.variant_count }) }}
                    </td>
                    <td class="px-4 py-3.5">
                      <span class="tabular-nums text-[#1d1d1f] dark:text-slate-100">
                        {{ t('promptPlayground.list.progressValue', { completed: row.run_counts.completed, total: row.run_counts.total }) }}
                      </span>
                      <span
                        v-if="row.run_counts.failed > 0"
                        class="ml-1 tabular-nums text-red-600 dark:text-red-400"
                        :data-testid="`pg-experiment-failed-${row.id}`"
                      >
                        {{ t('promptPlayground.list.failedValue', { count: row.run_counts.failed }) }}
                      </span>
                    </td>
                    <td class="whitespace-nowrap px-4 py-3.5 tabular-nums text-[#6e6e73] dark:text-slate-400">
                      {{ formatDate(row.created_at) }}
                    </td>
                    <td class="px-4 py-3.5 pr-5">
                      <n-button
                        text
                        type="primary"
                        size="small"
                        class="font-medium"
                        :data-testid="`pg-experiment-open-${row.id}`"
                        @click="openExperiment(row.id)"
                      >
                        {{ t('promptPlayground.list.open') }}
                      </n-button>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div class="flex justify-end border-t border-black/[0.05] px-5 py-3.5 dark:border-slate-700/60">
              <n-pagination
                v-model:page="listPage"
                :page-size="listPageSize"
                :item-count="experimentsTotal"
                @update:page="loadList"
              />
            </div>
          </section>
        </div>
      </template>

      <!-- ── 详情模式 ─────────────────────────────────────────────────── -->
      <template v-else>
        <n-alert v-if="detailError" type="error" :bordered="false" class="mb-4" data-testid="pg-detail-error">
          {{ t('promptPlayground.detail.loadFailed') }}
          <n-button text type="primary" class="ml-2" data-testid="pg-detail-retry" @click="loadDetailPage">
            {{ t('promptPlayground.common.retry') }}
          </n-button>
        </n-alert>

        <div>
          <div
            v-if="!detail && detailLoading"
            data-testid="pg-detail-skeleton"
            aria-hidden="true"
            class="space-y-3"
          >
            <div class="h-28 rounded-[18px] border border-black/[0.06] bg-white dark:border-slate-700/70 dark:bg-slate-900/70" />
            <div class="h-40 rounded-[18px] border border-black/[0.06] bg-white dark:border-slate-700/70 dark:bg-slate-900/70" />
          </div>
          <template v-else-if="detail">
            <!-- 概览 -->
            <section class="mb-4 rounded-[18px] border border-black/[0.06] bg-white p-5 shadow-[0_1px_2px_rgba(0,0,0,0.03)] dark:border-slate-700/70 dark:bg-slate-900/70 md:p-6">
              <div class="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
                <div class="min-w-0">
                  <div class="flex flex-wrap items-center gap-2">
                    <h2 class="truncate text-lg font-semibold text-slate-900 dark:text-slate-100">
                      {{ detail.name }}
                    </h2>
                    <n-tag size="small" :bordered="false" :type="statusTagType(detail.status)">
                      {{ statusLabel(detail.status) }}
                    </n-tag>
                  </div>
                  <p class="mt-1 text-xs text-slate-600 dark:text-slate-400" data-testid="pg-dataset-summary">
                    {{ t('promptPlayground.detail.datasetSummary', { kind: datasetLabel(detail.dataset_kind), count: detail.dataset_case_count }) }}
                  </p>
                  <p class="mt-1 break-all font-mono text-[11px] text-slate-500 dark:text-slate-400">
                    {{ detail.id }}
                  </p>
                </div>
                <p v-if="!isAdmin" class="text-xs text-slate-500 dark:text-slate-400" data-testid="pg-readonly-hint">
                  {{ t('promptPlayground.detail.readOnlyHint') }}
                </p>
              </div>
            </section>

            <!-- 进度卡片 -->
            <section
              class="mb-4 rounded-[18px] border border-black/[0.06] bg-white p-5 shadow-[0_1px_2px_rgba(0,0,0,0.03)] dark:border-slate-700/70 dark:bg-slate-900/70 md:p-6"
              data-testid="pg-progress"
            >
              <div class="flex flex-wrap items-baseline justify-between gap-2">
                <h2 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
                  {{ t('promptPlayground.detail.progressTitle') }}
                </h2>
                <span
                  v-if="detail.status === 'running'"
                  class="text-xs font-medium text-blue-700 dark:text-blue-400"
                  data-testid="pg-polling-hint"
                >
                  {{ t('promptPlayground.detail.polling') }}
                </span>
              </div>
              <n-progress
                type="line"
                :percentage="progressPercent"
                :show-indicator="false"
                class="mt-3"
                data-testid="pg-progress-bar"
              />
              <div class="mt-3 grid grid-cols-2 gap-3 md:grid-cols-4">
                <div class="rounded-xl border border-black/[0.05] bg-[#fafafa] p-3.5 dark:border-slate-700/70 dark:bg-slate-800/40">
                  <p class="text-xs text-slate-600 dark:text-slate-400">{{ t('promptPlayground.detail.progressTotal') }}</p>
                  <p class="mt-1 text-xl font-semibold tabular-nums text-slate-900 dark:text-slate-100" data-testid="pg-progress-total">
                    {{ detail.run_counts.total }}
                  </p>
                </div>
                <div class="rounded-xl border border-black/[0.05] bg-[#fafafa] p-3.5 dark:border-slate-700/70 dark:bg-slate-800/40">
                  <p class="text-xs text-slate-600 dark:text-slate-400">{{ t('promptPlayground.detail.progressRunning') }}</p>
                  <p class="mt-1 text-xl font-semibold tabular-nums text-blue-700 dark:text-blue-400" data-testid="pg-progress-running">
                    {{ detail.run_counts.running }}
                  </p>
                </div>
                <div class="rounded-xl border border-black/[0.05] bg-[#fafafa] p-3.5 dark:border-slate-700/70 dark:bg-slate-800/40">
                  <p class="text-xs text-slate-600 dark:text-slate-400">{{ t('promptPlayground.detail.progressCompleted') }}</p>
                  <p class="mt-1 text-xl font-semibold tabular-nums text-emerald-700 dark:text-emerald-400" data-testid="pg-progress-completed">
                    {{ detail.run_counts.completed }}
                  </p>
                </div>
                <div class="rounded-xl border border-black/[0.05] bg-[#fafafa] p-3.5 dark:border-slate-700/70 dark:bg-slate-800/40">
                  <p class="text-xs text-slate-600 dark:text-slate-400">{{ t('promptPlayground.detail.progressFailed') }}</p>
                  <p class="mt-1 text-xl font-semibold tabular-nums text-red-600 dark:text-red-400" data-testid="pg-progress-failed">
                    {{ detail.run_counts.failed }}
                  </p>
                </div>
              </div>
              <p class="mt-2 text-xs text-slate-500 dark:text-slate-400">
                {{ t('promptPlayground.detail.progressHint', { completed: detail.run_counts.completed, total: detail.run_counts.total, failed: detail.run_counts.failed }) }}
              </p>
              <n-alert
                v-if="autoScoreResult"
                type="info"
                :bordered="false"
                class="mt-3"
                data-testid="pg-auto-score-result"
              >
                <p>
                  {{ t('promptPlayground.detail.autoScoreDone', {
                    scored: autoScoreResult.scored,
                    skipped: autoScoreResult.skipped_no_context,
                    failed: autoScoreResult.failed
                  }) }}
                </p>
                <p v-if="Object.keys(autoScoreResult.error_codes).length > 0" class="mt-1 font-mono text-[11px]">
                  {{ t('promptPlayground.detail.autoScoreErrors') }}
                  <span v-for="(count, code) in autoScoreResult.error_codes" :key="code" class="mr-1">
                    {{ code }} ×{{ count }}
                  </span>
                </p>
              </n-alert>
            </section>

            <!-- 变体对比 -->
            <section
              class="mb-4 rounded-[18px] border border-black/[0.06] bg-white p-5 shadow-[0_1px_2px_rgba(0,0,0,0.03)] dark:border-slate-700/70 dark:bg-slate-900/70 md:p-6"
              data-testid="pg-compare"
            >
              <div>
                <h2 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
                  {{ t('promptPlayground.compare.title') }}
                </h2>
                <p class="mt-0.5 text-xs text-slate-500 dark:text-slate-400">
                  {{ t('promptPlayground.compare.hint') }}
                </p>
              </div>

              <n-alert v-if="compareError" type="error" :bordered="false" class="mt-3" data-testid="pg-compare-error">
                {{ t('promptPlayground.compare.loadFailed') }}
                <n-button text type="primary" class="ml-2" data-testid="pg-compare-retry" @click="loadCompare()">
                  {{ t('promptPlayground.common.retry') }}
                </n-button>
              </n-alert>

              <template v-if="compare && compare.variants.length > 0">
                <div class="mt-3 overflow-x-auto">
                  <table class="w-full border-collapse text-left text-xs" data-testid="pg-compare-table">
                    <thead>
                      <tr class="border-b border-black/[0.05] bg-[#fafafa] dark:border-slate-700/60 dark:bg-slate-800/40">
                        <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.compare.columns.variant') }}</th>
                        <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.compare.columns.model') }}</th>
                        <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.compare.columns.completed') }}</th>
                        <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.compare.columns.latency') }}</th>
                        <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.compare.columns.cost') }}</th>
                        <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.compare.columns.clauseHit') }}</th>
                        <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.compare.columns.manual') }}</th>
                        <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.compare.columns.faithfulness') }}</th>
                        <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.compare.columns.relevancy') }}</th>
                        <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.compare.columns.contextPrecision') }}</th>
                        <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.compare.columns.errors') }}</th>
                        <th class="px-3 py-2.5 pr-4 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.compare.columns.actions') }}</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr
                        v-for="variant in compare.variants"
                        :key="variant.id"
                        class="border-b border-black/[0.04] align-top transition-colors last:border-b-0 hover:bg-black/[0.02] dark:border-slate-800/70 dark:hover:bg-slate-800/30"
                        :data-testid="`pg-compare-row-${variant.id}`"
                      >
                        <td class="py-2 pr-3 font-medium text-slate-900 dark:text-slate-100">
                          {{ variant.name }}
                        </td>
                        <td class="py-2 pr-3 font-mono text-[11px] text-slate-700 dark:text-slate-300">
                          {{ variant.model }}
                        </td>
                        <td class="py-2 pr-3 tabular-nums">
                          <span class="text-slate-900 dark:text-slate-100">
                            {{ t('promptPlayground.compare.completedValue', { completed: variant.run_counts.completed, total: variant.run_counts.total }) }}
                          </span>
                          <span
                            v-if="variant.run_counts.failed > 0"
                            class="ml-1 tabular-nums text-red-600 dark:text-red-400"
                            :data-testid="`pg-compare-failed-${variant.id}`"
                          >
                            {{ t('promptPlayground.list.failedValue', { count: variant.run_counts.failed }) }}
                          </span>
                        </td>
                        <td class="py-2 pr-3 tabular-nums" :class="metricCellClass(variant, 'latency_ms_avg')">
                          {{ formatLatency(variant.latency_ms_avg) }}
                          <span
                            v-if="isBest(variant, 'latency_ms_avg')"
                            class="ml-1 rounded bg-emerald-50 px-1 text-[10px] font-medium text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-400"
                            :data-testid="`pg-best-latency_ms_avg-${variant.id}`"
                          >
                            {{ t('promptPlayground.compare.best') }}
                          </span>
                        </td>
                        <td class="py-2 pr-3 tabular-nums" :class="metricCellClass(variant, 'cost_usd_total')">
                          {{ formatCost(variant.cost_usd_total) }}
                          <span
                            v-if="isBest(variant, 'cost_usd_total')"
                            class="ml-1 rounded bg-emerald-50 px-1 text-[10px] font-medium text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-400"
                            :data-testid="`pg-best-cost_usd_total-${variant.id}`"
                          >
                            {{ t('promptPlayground.compare.best') }}
                          </span>
                        </td>
                        <td class="py-2 pr-3 tabular-nums" :class="metricCellClass(variant, 'clause_hit_rate')">
                          {{ formatRate(variant.clause_hit_rate) }}
                          <span
                            v-if="isBest(variant, 'clause_hit_rate')"
                            class="ml-1 rounded bg-emerald-50 px-1 text-[10px] font-medium text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-400"
                            :data-testid="`pg-best-clause_hit_rate-${variant.id}`"
                          >
                            {{ t('promptPlayground.compare.best') }}
                          </span>
                        </td>
                        <td class="py-2 pr-3 tabular-nums" :class="metricCellClass(variant, 'manual_score_avg')">
                          {{ formatScore(variant.manual_score_avg) }}
                          <span
                            v-if="isBest(variant, 'manual_score_avg')"
                            class="ml-1 rounded bg-emerald-50 px-1 text-[10px] font-medium text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-400"
                            :data-testid="`pg-best-manual_score_avg-${variant.id}`"
                          >
                            {{ t('promptPlayground.compare.best') }}
                          </span>
                        </td>
                        <td
                          v-for="metric in AUTO_METRIC_KEYS"
                          :key="metric"
                          class="py-2 pr-3 tabular-nums"
                          :class="metricCellClass(variant, metric)"
                        >
                          {{ formatRate(variant.metrics[metric]) }}
                          <span
                            v-if="isBest(variant, metric)"
                            class="ml-1 rounded bg-emerald-50 px-1 text-[10px] font-medium text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-400"
                            :data-testid="`pg-best-${metric}-${variant.id}`"
                          >
                            {{ t('promptPlayground.compare.best') }}
                          </span>
                        </td>
                        <td class="py-2 pr-3">
                          <span v-if="Object.keys(variant.error_codes).length === 0" class="text-slate-500 dark:text-slate-400">
                            {{ t('promptPlayground.compare.noValue') }}
                          </span>
                          <span
                            v-for="(count, code) in variant.error_codes"
                            :key="code"
                            class="mr-1 inline-block rounded border border-red-200 bg-red-50 px-1 py-0.5 font-mono text-[10px] text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300"
                          >
                            {{ code }} ×{{ count }}
                          </span>
                        </td>
                        <td class="py-2">
                          <n-button
                            v-if="canPromoteVariant"
                            text
                            type="primary"
                            size="small"
                            :data-testid="`pg-promote-${variant.id}`"
                            @click="openPromote(variant)"
                          >
                            {{ t('promptPlayground.compare.promote') }}
                          </n-button>
                          <span v-else class="text-slate-500 dark:text-slate-400">
                            {{ t('promptPlayground.compare.noValue') }}
                          </span>
                        </td>
                      </tr>
                    </tbody>
                  </table>
                </div>

                <!-- 单指标条形图（纯 CSS，非颜色单一表达） -->
                <div class="mt-5 rounded-xl border border-black/[0.05] bg-[#fafafa] p-3.5 dark:border-slate-700/70 dark:bg-slate-800/40" data-testid="pg-chart">
                  <div class="flex flex-wrap items-end justify-between gap-2">
                    <div>
                      <h3 class="text-xs font-semibold text-slate-900 dark:text-slate-100">
                        {{ t('promptPlayground.compare.chartTitle') }}
                      </h3>
                      <p class="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                        {{ t('promptPlayground.compare.chartHint') }}
                      </p>
                    </div>
                    <n-select
                      v-model:value="chartMetric"
                      :options="chartMetricOptions"
                      :aria-label="t('promptPlayground.compare.chartMetric')"
                      class="w-52"
                      data-testid="pg-chart-metric"
                    />
                  </div>
                  <p
                    v-if="isLowerBetter(chartMetric)"
                    class="mt-2 text-[11px] font-medium text-slate-600 dark:text-slate-400"
                  >
                    {{ t('promptPlayground.compare.chartLowerBetter') }}
                  </p>
                  <div v-if="chartRows.length > 0" class="mt-3 space-y-2">
                    <div
                      v-for="row in chartRows"
                      :key="row.id"
                      class="grid grid-cols-[minmax(6rem,12rem)_1fr_auto] items-center gap-2"
                      :data-testid="`pg-chart-row-${row.id}`"
                    >
                      <span class="truncate text-xs text-slate-700 dark:text-slate-300" :title="row.name">
                        {{ row.name }}
                      </span>
                      <div class="h-3 w-full overflow-hidden rounded bg-slate-100 dark:bg-slate-800">
                        <div
                          class="h-full rounded"
                          :class="row.isBest ? 'bg-emerald-600 dark:bg-emerald-500' : 'bg-blue-600 dark:bg-blue-500'"
                          :style="{ width: `${row.width}%` }"
                        />
                      </div>
                      <span class="min-w-[4.5rem] text-right text-xs tabular-nums text-slate-700 dark:text-slate-300">
                        {{ row.label }}
                        <span v-if="row.isBest" class="ml-1 text-[10px] font-medium text-emerald-700 dark:text-emerald-400">
                          {{ t('promptPlayground.compare.best') }}
                        </span>
                      </span>
                    </div>
                  </div>
                  <p v-else class="mt-2 text-xs text-slate-500 dark:text-slate-400">
                    {{ t('promptPlayground.compare.chartEmpty') }}
                  </p>
                </div>
              </template>
              <p v-else-if="!compareError" class="mt-3 text-xs text-slate-500 dark:text-slate-400" data-testid="pg-compare-empty">
                {{ t('promptPlayground.compare.empty') }}
              </p>
            </section>

            <!-- 逐条运行 -->
            <section
              class="rounded-[18px] border border-black/[0.06] bg-white p-5 shadow-[0_1px_2px_rgba(0,0,0,0.03)] dark:border-slate-700/70 dark:bg-slate-900/70 md:p-6"
              data-testid="pg-runs"
            >
              <div class="flex flex-col gap-2 sm:flex-row sm:items-end sm:justify-between">
                <div>
                  <h2 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
                    {{ t('promptPlayground.runs.title') }}
                  </h2>
                  <p class="mt-0.5 text-xs text-slate-500 dark:text-slate-400">
                    {{ t('promptPlayground.runs.hint') }}
                  </p>
                </div>
                <span class="text-xs tabular-nums text-slate-500 dark:text-slate-400" data-testid="pg-runs-count">
                  {{ t('promptPlayground.runs.pageCount', { total: runsTotal }) }}
                </span>
              </div>

              <div class="mt-3 flex flex-wrap items-end gap-2">
                <n-select
                  v-model:value="runFilters.variantId"
                  :options="runVariantOptions"
                  :aria-label="t('promptPlayground.runs.filters.variant')"
                  class="w-48"
                  data-testid="pg-run-variant-filter"
                  @update:value="applyRunFilters"
                />
                <n-select
                  v-model:value="runFilters.status"
                  :options="runStatusOptions"
                  :aria-label="t('promptPlayground.runs.filters.status')"
                  class="w-40"
                  data-testid="pg-run-status-filter"
                  @update:value="applyRunFilters"
                />
                <n-button secondary :loading="runsLoading" data-testid="pg-runs-refresh" @click="loadRuns()">
                  {{ t('promptPlayground.common.refresh') }}
                </n-button>
              </div>

              <n-alert v-if="runsError" type="error" :bordered="false" class="mt-3" data-testid="pg-runs-error">
                {{ t('promptPlayground.runs.loadFailed') }}
                <n-button text type="primary" class="ml-2" data-testid="pg-runs-retry" @click="loadRuns()">
                  {{ t('promptPlayground.common.retry') }}
                </n-button>
              </n-alert>

              <div
                v-if="!runsLoading && !runsError && runs.length === 0"
                class="mt-3 rounded-lg border border-dashed border-slate-200 px-4 py-10 text-center dark:border-slate-700"
                data-testid="pg-runs-empty"
              >
                <p class="text-sm font-medium text-slate-700 dark:text-slate-300">
                  {{ t('promptPlayground.runs.empty') }}
                </p>
                <p class="mt-1 text-xs text-slate-500 dark:text-slate-400">
                  {{ t('promptPlayground.runs.emptyHint') }}
                </p>
              </div>

              <div v-else-if="runs.length > 0" class="mt-3 overflow-x-auto">
                <table class="w-full border-collapse text-left text-xs">
                  <thead>
                    <tr class="border-b border-black/[0.05] bg-[#fafafa] dark:border-slate-700/60 dark:bg-slate-800/40">
                      <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.runs.columns.variant') }}</th>
                      <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.runs.columns.case') }}</th>
                      <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.runs.columns.status') }}</th>
                      <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.runs.columns.answer') }}</th>
                      <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.runs.columns.latency') }}</th>
                      <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.runs.columns.tokens') }}</th>
                      <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.runs.columns.cost') }}</th>
                      <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.runs.columns.autoMetrics') }}</th>
                      <th class="px-3 py-2.5 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.runs.columns.manual') }}</th>
                      <th class="px-3 py-2.5 pr-4 text-[12px] font-medium text-[#6e6e73] dark:text-slate-400">{{ t('promptPlayground.runs.columns.createdAt') }}</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr
                      v-for="run in runs"
                      :key="run.id"
                      class="border-b border-black/[0.04] align-top transition-colors last:border-b-0 hover:bg-black/[0.02] dark:border-slate-800/70 dark:hover:bg-slate-800/30"
                      :data-testid="`pg-run-row-${run.id}`"
                    >
                      <td class="py-2 pr-3 text-slate-700 dark:text-slate-300">
                        {{ run.variant_name ?? run.variant_id }}
                      </td>
                      <td class="max-w-[14rem] py-2 pr-3">
                        <p class="font-mono text-[11px] text-slate-500 dark:text-slate-400">{{ run.case_id }}</p>
                        <p v-if="run.case_question" class="mt-0.5 line-clamp-2 text-slate-700 dark:text-slate-300" :title="run.case_question">
                          {{ run.case_question }}
                        </p>
                      </td>
                      <td class="py-2 pr-3">
                        <n-tag size="tiny" :bordered="false" :type="runStatusTagType(run.status)">
                          {{ runStatusLabel(run.status) }}
                        </n-tag>
                        <span
                          v-if="run.status === 'failed'"
                          class="mt-1 block font-mono text-[10px] text-red-600 dark:text-red-400"
                          :data-testid="`pg-run-error-${run.id}`"
                        >
                          {{ t('promptPlayground.runs.errorCode') }}: {{ run.error_code || 'UNKNOWN' }}
                        </span>
                      </td>
                      <td class="max-w-[20rem] py-2 pr-3">
                        <details v-if="run.answer" class="group">
                          <summary class="cursor-pointer select-none text-blue-700 hover:underline dark:text-blue-400">
                            {{ t('promptPlayground.runs.showAnswer') }}
                          </summary>
                          <p class="mt-1 whitespace-pre-wrap break-words text-xs text-slate-700 dark:text-slate-300">
                            {{ run.answer }}
                          </p>
                        </details>
                        <span v-else class="text-slate-500 dark:text-slate-400">—</span>
                        <div v-if="run.citations.length > 0" class="mt-1 flex flex-wrap gap-1">
                          <n-tag
                            v-for="(citation, index) in run.citations"
                            :key="index"
                            size="tiny"
                            :bordered="false"
                          >
                            {{ citationLabel(citation, index) }}
                          </n-tag>
                        </div>
                        <span v-else class="mt-1 block text-[10px] text-slate-400 dark:text-slate-500">
                          {{ t('promptPlayground.runs.noCitations') }}
                        </span>
                      </td>
                      <td class="py-2 pr-3 tabular-nums text-slate-700 dark:text-slate-300">
                        {{ formatLatency(run.latency_ms) }}
                      </td>
                      <td class="py-2 pr-3 tabular-nums text-slate-700 dark:text-slate-300">
                        {{ t('promptPlayground.runs.tokensValue', { input: run.tokens_in ?? '—', output: run.tokens_out ?? '—' }) }}
                      </td>
                      <td class="py-2 pr-3 tabular-nums text-slate-700 dark:text-slate-300">
                        {{ formatCost(run.cost_usd) }}
                      </td>
                      <td class="py-2 pr-3 text-[11px] leading-5 text-slate-700 dark:text-slate-300">
                        <span class="block">{{ t('promptPlayground.metrics.faithfulness') }}: {{ formatRate(run.auto_metrics.faithfulness) }}</span>
                        <span class="block">{{ t('promptPlayground.metrics.relevancy') }}: {{ formatRate(run.auto_metrics.relevancy) }}</span>
                        <span class="block">{{ t('promptPlayground.metrics.context_precision') }}: {{ formatRate(run.auto_metrics.context_precision) }}</span>
                      </td>
                      <td class="py-2 pr-3" :data-testid="`pg-run-manual-${run.id}`">
                        <template v-if="run.status !== 'completed' || !canScoreRuns">
                          <span class="text-slate-500 dark:text-slate-400">—</span>
                        </template>
                        <template v-else-if="isAdmin">
                          <div class="flex items-center gap-1">
                            <n-rate
                              :value="scoreDrafts[run.id] ?? null"
                              :count="5"
                              size="small"
                              :aria-label="t('promptPlayground.runs.columns.manual')"
                              :data-testid="`pg-rate-${run.id}`"
                              @update:value="(value) => (scoreDrafts[run.id] = value)"
                            />
                            <n-button
                              text
                              type="primary"
                              size="tiny"
                              :loading="savingRunId === run.id"
                              :disabled="!scoreDrafts[run.id] || savingRunId !== null"
                              :data-testid="`pg-score-save-${run.id}`"
                              @click="saveManualScore(run)"
                            >
                              {{ t('promptPlayground.runs.manualSave') }}
                            </n-button>
                          </div>
                        </template>
                        <span v-else class="tabular-nums text-slate-700 dark:text-slate-300">
                          {{ run.manual_score ?? '—' }}
                        </span>
                      </td>
                      <td class="py-2 whitespace-nowrap text-slate-600 dark:text-slate-400">
                        {{ formatDate(run.created_at) }}
                      </td>
                    </tr>
                  </tbody>
                </table>
                <div class="mt-4 flex justify-end">
                  <n-pagination
                    v-model:page="runsPage"
                    :page-size="runsPageSize"
                    :item-count="runsTotal"
                    @update:page="loadRuns()"
                  />
                </div>
              </div>
            </section>
          </template>
        </div>
      </template>
    </div>

    <!-- ── 创建实验弹窗 ─────────────────────────────────────────────── -->
    <n-modal
      :show="createVisible"
      preset="card"
      :title="t('promptPlayground.create.title')"
      class="max-w-3xl"
      :mask-closable="!creating"
      :closable="!creating"
      data-testid="pg-create-modal"
      @update:show="handleCreateShow"
    >
      <div class="flex flex-col gap-3">
        <div>
          <div class="mb-1 text-xs font-medium text-slate-500 dark:text-slate-400">
            {{ t('promptPlayground.create.name') }}
          </div>
          <n-input
            v-model:value="createForm.name"
            :placeholder="t('promptPlayground.create.namePlaceholder')"
            :aria-label="t('promptPlayground.create.name')"
            maxlength="100"
            data-testid="pg-create-name"
          />
        </div>
        <div>
          <div class="mb-1 text-xs font-medium text-slate-500 dark:text-slate-400">
            {{ t('promptPlayground.create.description') }}
          </div>
          <n-input
            v-model:value="createForm.description"
            type="textarea"
            :placeholder="t('promptPlayground.create.descriptionPlaceholder')"
            :aria-label="t('promptPlayground.create.description')"
            maxlength="500"
            :autosize="{ minRows: 2, maxRows: 3 }"
            data-testid="pg-create-description"
          />
        </div>

        <div>
          <div class="mb-1 text-xs font-medium text-slate-500 dark:text-slate-400">
            {{ t('promptPlayground.create.datasetKind') }}
          </div>
          <n-select
            v-model:value="createForm.datasetKind"
            :options="datasetKindOptions"
            :aria-label="t('promptPlayground.create.datasetKind')"
            data-testid="pg-create-dataset-kind"
          />
        </div>

        <n-alert v-if="datasetsError" type="error" :bordered="false" data-testid="pg-datasets-error">
          {{ t('promptPlayground.create.datasetsLoadFailed') }}
          <n-button text type="primary" class="ml-2" data-testid="pg-datasets-retry" @click="loadDatasets">
            {{ t('promptPlayground.common.retry') }}
          </n-button>
        </n-alert>

        <n-spin :show="datasetsLoading">
          <div v-if="createForm.datasetKind === 'golden'" data-testid="pg-golden-meta">
            <template v-if="datasets">
              <p class="text-sm font-medium text-slate-900 dark:text-slate-100">
                {{ t('promptPlayground.create.goldenMeta', { dataset: datasets.golden.dataset_id, version: datasets.golden.version, count: datasets.golden.case_count }) }}
              </p>
              <p class="mt-1 text-xs text-slate-500 dark:text-slate-400">
                {{ datasets.golden.description }}
              </p>
              <p class="mt-1 text-xs text-slate-500 dark:text-slate-400">
                {{ t('promptPlayground.create.goldenDescription') }}
              </p>
            </template>
            <p v-else-if="!datasetsLoading && !datasetsError" class="text-xs text-slate-500 dark:text-slate-400">
              {{ t('promptPlayground.create.goldenEmpty') }}
            </p>
          </div>

          <div v-else-if="createForm.datasetKind === 'retrieval_eval'" data-testid="pg-retrieval-meta">
            <div class="mb-1 text-xs font-medium text-slate-500 dark:text-slate-400">
              {{ t('promptPlayground.dataset.selectCases') }}
            </div>
            <n-select
              v-model:value="createForm.caseIds"
              multiple
              :options="retrievalCaseOptions"
              :placeholder="t('promptPlayground.dataset.selectCases')"
              :aria-label="t('promptPlayground.dataset.selectCases')"
              :max-tag-count="3"
              data-testid="pg-create-cases"
            />
            <p class="mt-1 text-[11px] text-slate-500 dark:text-slate-400">
              {{ t('promptPlayground.dataset.retrievalHint') }}
            </p>
            <p
              v-if="datasets && datasets.retrieval_eval_cases.length === 0"
              class="mt-1 text-[11px] text-amber-700 dark:text-amber-400"
            >
              {{ t('promptPlayground.dataset.retrievalEmpty') }}
            </p>
          </div>

          <div v-else data-testid="pg-custom-meta">
            <div class="mb-1 text-xs font-medium text-slate-500 dark:text-slate-400">
              {{ t('promptPlayground.create.customQuestions') }}
            </div>
            <n-input
              v-model:value="createForm.customQuestions"
              type="textarea"
              :placeholder="t('promptPlayground.dataset.customPlaceholder')"
              :aria-label="t('promptPlayground.create.customQuestions')"
              :autosize="{ minRows: 4, maxRows: 10 }"
              data-testid="pg-create-custom"
            />
            <p class="mt-1 text-[11px] text-slate-500 dark:text-slate-400">
              {{ t('promptPlayground.dataset.customHint') }}
            </p>
          </div>
        </n-spin>

        <div>
          <div class="mb-2 flex items-center justify-between">
            <div>
              <p class="text-xs font-medium text-slate-500 dark:text-slate-400">
                {{ t('promptPlayground.create.variants') }}
              </p>
              <p class="text-[11px] text-slate-500 dark:text-slate-400">
                {{ t('promptPlayground.create.variantRange') }}
              </p>
            </div>
            <n-button
              text
              type="primary"
              size="small"
              :disabled="!canAddVariant"
              data-testid="pg-variant-add"
              @click="addVariant"
            >
              {{ t('promptPlayground.create.addVariant') }}
            </n-button>
          </div>

          <div class="grid gap-3 md:grid-cols-2">
            <div
              v-for="(variant, index) in createForm.variants"
              :key="index"
              class="rounded-xl border border-black/[0.05] bg-[#fafafa] p-3.5 dark:border-slate-700/70 dark:bg-slate-800/40"
              :data-testid="`pg-variant-${index}`"
            >
              <div class="mb-2 flex items-center justify-between">
                <span class="text-xs font-semibold text-slate-700 dark:text-slate-300">
                  {{ t('promptPlayground.create.variantCard', { n: index + 1 }) }}
                </span>
                <n-button
                  text
                  type="error"
                  size="tiny"
                  :disabled="!canRemoveVariant"
                  :data-testid="`pg-variant-remove-${index}`"
                  @click="removeVariant(index)"
                >
                  {{ t('promptPlayground.create.removeVariant') }}
                </n-button>
              </div>
              <div class="flex flex-col gap-2">
                <n-input
                  v-model:value="variant.name"
                  :placeholder="t('promptPlayground.create.variantNamePlaceholder')"
                  :aria-label="t('promptPlayground.create.variantNamePlaceholder')"
                  maxlength="100"
                  :data-testid="`pg-variant-name-${index}`"
                />
                <n-input
                  v-model:value="variant.prompt"
                  type="textarea"
                  :placeholder="t('promptPlayground.create.promptPlaceholder')"
                  :aria-label="t('promptPlayground.create.promptPlaceholder')"
                  :autosize="{ minRows: 3, maxRows: 6 }"
                  :data-testid="`pg-variant-prompt-${index}`"
                />
                <n-input
                  v-model:value="variant.model"
                  :placeholder="t('promptPlayground.create.modelPlaceholder')"
                  :aria-label="t('promptPlayground.create.modelPlaceholder')"
                  maxlength="128"
                  :data-testid="`pg-variant-model-${index}`"
                />
                <div class="grid grid-cols-3 gap-2">
                  <div>
                    <p class="mb-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                      {{ t('promptPlayground.create.temperature') }}
                    </p>
                    <n-input-number
                      v-model:value="variant.temperature"
                      :min="0"
                      :max="2"
                      :step="0.1"
                      :precision="2"
                      class="w-full"
                      :aria-label="t('promptPlayground.create.temperature')"
                      :data-testid="`pg-variant-temperature-${index}`"
                    />
                  </div>
                  <div>
                    <p class="mb-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                      {{ t('promptPlayground.create.topP') }}
                    </p>
                    <n-input-number
                      v-model:value="variant.top_p"
                      :min="0"
                      :max="1"
                      :step="0.05"
                      :precision="2"
                      class="w-full"
                      :aria-label="t('promptPlayground.create.topP')"
                      :data-testid="`pg-variant-top-p-${index}`"
                    />
                  </div>
                  <div>
                    <p class="mb-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                      {{ t('promptPlayground.create.maxTokens') }}
                    </p>
                    <n-input-number
                      v-model:value="variant.max_tokens"
                      :min="1"
                      :max="8192"
                      :step="1"
                      :precision="0"
                      class="w-full"
                      :aria-label="t('promptPlayground.create.maxTokens')"
                      :data-testid="`pg-variant-max-tokens-${index}`"
                    />
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>

        <n-alert v-if="createError" type="error" :bordered="false" data-testid="pg-create-error">
          {{ createError }}
        </n-alert>
      </div>
      <template #footer>
        <div class="flex justify-end gap-2">
          <n-button quaternary :disabled="creating" data-testid="pg-create-cancel" @click="createVisible = false">
            {{ t('promptPlayground.common.cancel') }}
          </n-button>
          <n-button
            type="primary"
            :loading="creating"
            :disabled="creating"
            data-testid="pg-create-submit"
            @click="submitCreate"
          >
            {{ t('promptPlayground.create.submit') }}
          </n-button>
        </div>
      </template>
    </n-modal>

    <!-- ── 提升确认弹窗 ─────────────────────────────────────────────── -->
    <n-modal
      :show="promoteTarget !== null"
      preset="card"
      :title="t('promptPlayground.promote.title')"
      class="max-w-xl"
      :mask-closable="!promoting"
      :closable="!promoting"
      data-testid="pg-promote-modal"
      @update:show="(value) => (!value ? closePromote() : undefined)"
    >
      <div class="flex flex-col gap-3">
        <p class="text-sm text-slate-700 dark:text-slate-300">
          {{ t('promptPlayground.promote.hint', { name: promoteTarget?.name ?? '' }) }}
        </p>

        <n-alert v-if="promoteError" type="error" :bordered="false" data-testid="pg-promote-error">
          {{ promoteError }}
        </n-alert>

        <div v-if="promoteResult" data-testid="pg-promote-result">
          <n-alert type="success" :bordered="false">
            <p class="font-medium">
              {{ t('promptPlayground.promote.result', {
                name: promoteResult.template_name ?? promoteResult.template_id,
                version: promoteResult.version
              }) }}
            </p>
            <p class="mt-1 text-xs">
              {{ promoteResult.idempotent
                ? t('promptPlayground.promote.idempotent')
                : promoteResult.created_new_template
                  ? t('promptPlayground.promote.createdNew')
                  : t('promptPlayground.promote.createdVersion') }}
            </p>
          </n-alert>
        </div>
        <template v-else>
          <n-checkbox v-model:checked="promoteAck" data-testid="pg-promote-ack">
            {{ t('promptPlayground.promote.ack') }}
          </n-checkbox>
        </template>
      </div>
      <template #footer>
        <div class="flex justify-end gap-2">
          <n-button quaternary :disabled="promoting" data-testid="pg-promote-cancel" @click="closePromote">
            {{ t('promptPlayground.common.cancel') }}
          </n-button>
          <n-button
            v-if="!promoteResult"
            type="primary"
            :loading="promoting"
            :disabled="!promoteAck || promoting"
            data-testid="pg-promote-confirm"
            @click="confirmPromote"
          >
            {{ t('promptPlayground.promote.confirm') }}
          </n-button>
        </div>
      </template>
    </n-modal>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import {
  NAlert,
  NButton,
  NCheckbox,
  NIcon,
  NInput,
  NInputNumber,
  NModal,
  NPagination,
  NPopconfirm,
  NProgress,
  NRate,
  NSelect,
  NSpin,
  NTag
} from 'naive-ui'
import { AddOutline, DocumentTextOutline } from '@vicons/ionicons5'
import PageBreadcrumb from '@/components/common/PageBreadcrumb.vue'
import {
  promptPlaygroundApi,
  type PromptPlaygroundAutoScoreResult,
  type PromptPlaygroundCompare,
  type PromptPlaygroundDatasetCatalog,
  type PromptPlaygroundDatasetInput,
  type PromptPlaygroundDatasetKind,
  type PromptPlaygroundExperimentCreatePayload,
  type PromptPlaygroundExperimentDetail,
  type PromptPlaygroundExperimentStatus,
  type PromptPlaygroundExperimentSummary,
  type PromptPlaygroundList,
  type PromptPlaygroundProgress,
  type PromptPlaygroundPromoteResult,
  type PromptPlaygroundRun,
  type PromptPlaygroundRunListParams,
  type PromptPlaygroundRunRequestResult,
  type PromptPlaygroundRunStatus,
  type PromptPlaygroundRunStatusFilter,
  type PromptPlaygroundStatusFilter,
  type PromptPlaygroundVariantInput,
  type PromptPlaygroundVariantMetrics
} from '@/api/promptPlayground'
import { useUserStore } from '@/stores/user'
import { apiUnwrap } from '@/utils/apiUnwrap'
import { getErrorMessage } from '@/utils/apiError'
import { parseApiDate } from '@/utils/format'

const { t, locale } = useI18n()
const route = useRoute()
const router = useRouter()
const userStore = useUserStore()

const isAdmin = computed(() => userStore.isAdmin)

const listPageSize = 20
const runsPageSize = 20
const AUTO_METRIC_KEYS = ['faithfulness', 'relevancy', 'context_precision'] as const
type AutoMetricKey = (typeof AUTO_METRIC_KEYS)[number]

type CompareMetric =
  | 'latency_ms_avg'
  | 'cost_usd_total'
  | 'clause_hit_rate'
  | 'manual_score_avg'
  | 'faithfulness'
  | 'relevancy'
  | 'context_precision'

const CHART_METRICS = [
  'clause_hit_rate',
  'manual_score_avg',
  'faithfulness',
  'latency_ms_avg',
  'cost_usd_total'
] as const
type ChartMetric = (typeof CHART_METRICS)[number]

const LOWER_IS_BETTER = new Set<CompareMetric>(['latency_ms_avg', 'cost_usd_total'])

const experimentId = computed<string | null>(() => {
  const raw = route.params.id
  const value = Array.isArray(raw) ? raw[0] : raw
  return typeof value === 'string' && value.length > 0 ? value : null
})
const isDetail = computed(() => experimentId.value !== null)

// ── 列表状态 ───────────────────────────────────────────────────────────────

const experiments = ref<PromptPlaygroundExperimentSummary[]>([])
const experimentsTotal = ref(0)
const listPage = ref(1)
const listLoading = ref(false)
const listError = ref(false)
const statusFilter = ref<PromptPlaygroundStatusFilter>('all')

const statusFilterOptions = computed(() => [
  { label: t('promptPlayground.status.all'), value: 'all' },
  { label: t('promptPlayground.status.draft'), value: 'draft' },
  { label: t('promptPlayground.status.running'), value: 'running' },
  { label: t('promptPlayground.status.completed'), value: 'completed' },
  { label: t('promptPlayground.status.archived'), value: 'archived' }
])

// ── 详情状态 ───────────────────────────────────────────────────────────────

const detail = ref<PromptPlaygroundExperimentDetail | null>(null)
const detailLoading = ref(false)
const detailError = ref(false)
const compare = ref<PromptPlaygroundCompare | null>(null)
const compareError = ref(false)
const runs = ref<PromptPlaygroundRun[]>([])
const runsTotal = ref(0)
const runsPage = ref(1)
const runsLoading = ref(false)
const runsError = ref(false)
const runFilters = reactive<{
  variantId: string
  status: PromptPlaygroundRunStatusFilter
}>({ variantId: '', status: 'all' })

const scoreDrafts = reactive<Record<string, number>>({})
const savingRunId = ref<string | null>(null)
const autoScoreResult = ref<PromptPlaygroundAutoScoreResult | null>(null)
const autoScoring = ref(false)
const runningAction = ref(false)
const resetting = ref(false)
const archiving = ref(false)
const exporting = ref(false)
const actionError = ref('')
const actionNotice = ref('')

const chartMetric = ref<ChartMetric>('clause_hit_rate')

// ── 创建/提升状态 ─────────────────────────────────────────────────────────

interface VariantForm {
  name: string
  prompt: string
  model: string
  temperature: number
  top_p: number
  max_tokens: number
}

interface CreateForm {
  name: string
  description: string
  datasetKind: PromptPlaygroundDatasetKind
  caseIds: string[]
  customQuestions: string
  variants: VariantForm[]
}

const createVisible = ref(false)
const creating = ref(false)
const createError = ref('')
const datasets = ref<PromptPlaygroundDatasetCatalog | null>(null)
const datasetsLoading = ref(false)
const datasetsError = ref(false)
const createForm = reactive<CreateForm>({
  name: '',
  description: '',
  datasetKind: 'golden',
  caseIds: [],
  customQuestions: '',
  variants: []
})

const promoteTarget = ref<PromptPlaygroundVariantMetrics | null>(null)
const promoteAck = ref(false)
const promoting = ref(false)
const promoteError = ref('')
const promoteResult = ref<PromptPlaygroundPromoteResult | null>(null)

const canAddVariant = computed(() => createForm.variants.length < 5)
const canRemoveVariant = computed(() => createForm.variants.length > 2)

const datasetKindOptions = computed(() => [
  { label: datasetLabel('golden'), value: 'golden' },
  { label: datasetLabel('retrieval_eval'), value: 'retrieval_eval' },
  { label: datasetLabel('custom'), value: 'custom' }
])

const retrievalCaseOptions = computed(() =>
  (datasets.value?.retrieval_eval_cases ?? []).map((item) => ({
    label: item.name || item.query,
    value: item.id
  }))
)

// ── 通用格式化 ─────────────────────────────────────────────────────────────

function statusLabel(status: PromptPlaygroundExperimentStatus): string {
  return t(`promptPlayground.status.${status}`)
}

function runStatusLabel(status: PromptPlaygroundRunStatus): string {
  return t(`promptPlayground.runs.status.${status}`)
}

function datasetLabel(kind: PromptPlaygroundDatasetKind): string {
  return t(`promptPlayground.dataset.${kind}`)
}

function statusTagType(
  status: PromptPlaygroundExperimentStatus
): 'default' | 'info' | 'success' | 'warning' | 'error' {
  if (status === 'running') return 'info'
  if (status === 'completed') return 'success'
  return 'default'
}

function runStatusTagType(
  status: PromptPlaygroundRunStatus
): 'default' | 'info' | 'success' | 'warning' | 'error' {
  if (status === 'running') return 'info'
  if (status === 'completed') return 'success'
  return 'error'
}

function parseErrorStatus(error: unknown): number | null {
  const status = (error as { response?: { status?: number } })?.response?.status
  return typeof status === 'number' ? status : null
}

function actionErrorMessage(error: unknown, fallbackKey: string): string {
  const status = parseErrorStatus(error)
  if (status === 429) return t('promptPlayground.detail.quotaExceeded')
  if (status === 503) return t('promptPlayground.detail.llmNotConfigured')
  return getErrorMessage(error, t(fallbackKey))
}

function formatDate(value: string | null): string {
  const date = parseApiDate(value)
  if (!date) return '—'
  return date.toLocaleString(locale.value)
}

function formatRate(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return '—'
  return `${(value * 100).toFixed(1)}%`
}

function formatScore(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return '—'
  return value.toFixed(2)
}

function formatLatency(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return '—'
  return `${Math.round(value)} ms`
}

function formatCost(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return '—'
  return `$${value.toFixed(4)}`
}

function citationLabel(citation: Record<string, unknown>, index: number): string {
  const title =
    citation.title ?? citation.doc_id ?? citation.document_id ?? citation.chunk_id ?? citation.id
  if (title !== null && title !== undefined && String(title).length > 0) return String(title)
  const marker = citation.index ?? index + 1
  return `#${String(marker)}`
}

function isLowerBetter(metric: ChartMetric): boolean {
  return metric === 'latency_ms_avg' || metric === 'cost_usd_total'
}

// ── 列表加载 ───────────────────────────────────────────────────────────────

async function loadList(): Promise<void> {
  listLoading.value = true
  listError.value = false
  try {
    const res = await promptPlaygroundApi.listExperiments({
      status: statusFilter.value,
      page: listPage.value,
      page_size: listPageSize
    })
    const data = apiUnwrap<PromptPlaygroundList<PromptPlaygroundExperimentSummary>>(res)
    experiments.value = data?.items ?? []
    experimentsTotal.value = data?.total ?? experiments.value.length
  } catch {
    listError.value = true
    experiments.value = []
    experimentsTotal.value = 0
  } finally {
    listLoading.value = false
  }
}

function applyListFilter(): void {
  listPage.value = 1
  void loadList()
}

function openExperiment(id: string): void {
  void router.push(`/prompt-playground/${id}`)
}

// ── 详情加载 ───────────────────────────────────────────────────────────────

let pollTimer: ReturnType<typeof setInterval> | null = null
let pollInFlight = false

function stopPolling(): void {
  if (pollTimer !== null) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

function startPolling(): void {
  if (pollTimer !== null) return
  // 批次七十七：轮询只打轻量 progress 端点，5s 一次；隐藏标签页不轮询。
  pollTimer = setInterval(() => {
    void refreshWhileRunning()
  }, 5000)
}

function syncPollingFromStatus(): void {
  if (detail.value?.id === experimentId.value && detail.value?.status === 'running') {
    startPolling()
  } else {
    stopPolling()
  }
}

async function refreshWhileRunning(): Promise<void> {
  const id = experimentId.value
  if (!id || pollInFlight) return
  if (typeof document !== 'undefined' && document.hidden) return
  pollInFlight = true
  try {
    const res = await promptPlaygroundApi.getExperimentProgress(id)
    // 路由已切走（列表/另一个实验）：丢弃迟到响应，且不得重启轮询。
    if (experimentId.value !== id) return
    const progress = apiUnwrap<PromptPlaygroundProgress>(res)
    if (!progress) return
    if (detail.value?.id === id) {
      detail.value = {
        ...detail.value,
        status: progress.status as PromptPlaygroundExperimentStatus,
        run_counts: progress.run_counts
      }
    }
    detailError.value = false
    if (progress.status !== 'running') {
      // 终态：停止轻量轮询，一次性刷新完整 detail/compare/runs。
      stopPolling()
      await Promise.all([loadDetail(true), loadCompare(true), loadRuns(true)])
    }
  } catch {
    // 轮询失败保留最后一次已知进度，不打断页面。
  } finally {
    pollInFlight = false
  }
}

function onPlaygroundVisibilityChange(): void {
  if (typeof document === 'undefined') return
  if (!document.hidden && detail.value?.status === 'running') {
    void refreshWhileRunning()
  }
}

async function loadDetail(silent = false): Promise<boolean> {
  const id = experimentId.value
  if (!id) return false
  if (!silent) {
    detailLoading.value = true
    detailError.value = false
  }
  try {
    const res = await promptPlaygroundApi.getExperiment(id)
    if (experimentId.value !== id) return false
    detail.value = apiUnwrap<PromptPlaygroundExperimentDetail>(res) ?? null
    if (!detail.value) {
      if (!silent) detailError.value = true
      stopPolling()
      return false
    }
    detailError.value = false
    syncPollingFromStatus()
    return true
  } catch {
    if (experimentId.value !== id) return false
    if (!silent) {
      detailError.value = true
      detail.value = null
    }
    stopPolling()
    return false
  } finally {
    if (!silent) detailLoading.value = false
  }
}

async function loadDetailPage(): Promise<void> {
  const ok = await loadDetail(false)
  if (ok) await Promise.all([loadCompare(), loadRuns()])
}

async function loadCompare(silent = false): Promise<void> {
  const id = experimentId.value
  if (!id) return
  if (!silent) compareError.value = false
  try {
    const res = await promptPlaygroundApi.compare(id)
    if (experimentId.value !== id) return
    compare.value = apiUnwrap<PromptPlaygroundCompare>(res) ?? null
    compareError.value = false
  } catch {
    if (experimentId.value !== id) return
    if (!silent) {
      compareError.value = true
      compare.value = null
    }
  }
}

async function loadRuns(silent = false): Promise<void> {
  const id = experimentId.value
  if (!id) return
  if (!silent) {
    runsLoading.value = true
    runsError.value = false
  }
  try {
    const params: PromptPlaygroundRunListParams = {
      status: runFilters.status,
      page: runsPage.value,
      page_size: runsPageSize
    }
    if (runFilters.variantId) params.variant_id = runFilters.variantId
    const res = await promptPlaygroundApi.listRuns(id, params)
    if (experimentId.value !== id) return
    const data = apiUnwrap<PromptPlaygroundList<PromptPlaygroundRun>>(res)
    runs.value = data?.items ?? []
    runsTotal.value = data?.total ?? runs.value.length
    runsError.value = false
    syncScoreDrafts()
  } catch {
    if (experimentId.value !== id) return
    if (!silent) {
      runsError.value = true
      runs.value = []
      runsTotal.value = 0
    }
  } finally {
    if (!silent) runsLoading.value = false
  }
}

function applyRunFilters(): void {
  runsPage.value = 1
  void loadRuns()
}

function syncScoreDrafts(): void {
  for (const run of runs.value) {
    if (run.status !== 'completed') continue
    if (scoreDrafts[run.id] === undefined && run.manual_score !== null) {
      scoreDrafts[run.id] = run.manual_score
    }
  }
}

const runVariantOptions = computed(() => {
  const variants = compare.value?.variants ?? detail.value?.variants ?? []
  return [
    { label: t('promptPlayground.runs.filters.variantAll'), value: '' },
    ...variants.map((variant) => ({ label: variant.name, value: variant.id }))
  ]
})

const runStatusOptions = computed(() => [
  { label: t('promptPlayground.runs.filters.statusAll'), value: 'all' },
  { label: runStatusLabel('running'), value: 'running' },
  { label: runStatusLabel('completed'), value: 'completed' },
  { label: runStatusLabel('failed'), value: 'failed' }
])

// ── 进度 / 对比 ────────────────────────────────────────────────────────────

const progressPercent = computed(() => {
  const counts = detail.value?.run_counts
  if (!counts || counts.total <= 0) return 0
  return Math.round(((counts.completed + counts.failed) / counts.total) * 100)
})

function variantMetricValue(
  variant: PromptPlaygroundVariantMetrics,
  metric: CompareMetric
): number | null {
  // 没有已完成运行的变体不参与「最佳」/图表：$0 成本、0 延迟不是成绩，
  // 与失败行不伪造 0 分是同一原则。
  if (variant.run_counts.completed <= 0) return null
  if (metric === 'latency_ms_avg') return variant.latency_ms_avg
  if (metric === 'cost_usd_total') return variant.cost_usd_total
  if (metric === 'clause_hit_rate') return variant.clause_hit_rate
  if (metric === 'manual_score_avg') return variant.manual_score_avg
  return variant.metrics[metric as AutoMetricKey] ?? null
}

function bestValue(metric: CompareMetric): number | null {
  const variants = compare.value?.variants ?? []
  const values = variants
    .map((variant) => variantMetricValue(variant, metric))
    .filter((value): value is number => value !== null && Number.isFinite(value))
  if (values.length < 2) return null
  return LOWER_IS_BETTER.has(metric) ? Math.min(...values) : Math.max(...values)
}

function isBest(variant: PromptPlaygroundVariantMetrics, metric: CompareMetric): boolean {
  const best = bestValue(metric)
  if (best === null) return false
  const value = variantMetricValue(variant, metric)
  return value !== null && value === best
}

function metricCellClass(variant: PromptPlaygroundVariantMetrics, metric: CompareMetric): string {
  return isBest(variant, metric)
    ? 'font-semibold text-emerald-700 dark:text-emerald-400'
    : 'text-slate-700 dark:text-slate-300'
}

const canPromoteVariant = computed(
  () => isAdmin.value && detail.value?.status === 'completed'
)

const canRun = computed(
  () =>
    detail.value?.status === 'draft' || detail.value?.status === 'completed'
)
const showReset = computed(() => isAdmin.value && detail.value?.status === 'running')
const canScoreRuns = computed(
  () => isAdmin.value && detail.value !== null && detail.value.status !== 'archived'
)
const showArchive = computed(
  () =>
    isAdmin.value &&
    detail.value !== null &&
    detail.value.status !== 'running' &&
    detail.value.status !== 'archived'
)

const chartMetricOptions = computed(() =>
  CHART_METRICS.map((metric) => ({
    label: t(`promptPlayground.compare.metrics.${metric}`),
    value: metric
  }))
)

interface ChartRow {
  id: string
  name: string
  label: string
  width: number
  isBest: boolean
}

function chartDisplayValue(
  variant: PromptPlaygroundVariantMetrics,
  metric: ChartMetric
): string {
  if (variant.run_counts.completed <= 0) return '—'
  if (metric === 'latency_ms_avg') return formatLatency(variant.latency_ms_avg)
  if (metric === 'cost_usd_total') return formatCost(variant.cost_usd_total)
  if (metric === 'manual_score_avg') return formatScore(variant.manual_score_avg)
  if (metric === 'clause_hit_rate') return formatRate(variant.clause_hit_rate)
  return formatRate(variant.metrics[metric])
}

const chartRows = computed<ChartRow[]>(() => {
  const variants = compare.value?.variants ?? []
  const metric = chartMetric.value
  const values = variants.map((variant) => variantMetricValue(variant, metric))
  const finite = values.filter(
    (value): value is number => value !== null && Number.isFinite(value)
  )
  const max = finite.length > 0 ? Math.max(...finite) : 0
  return variants
    .map((variant, index) => {
      const value = values[index]
      const width =
        value !== null && Number.isFinite(value) && max > 0
          ? Math.max(2, (value / max) * 100)
          : 0
      return {
        id: variant.id,
        name: variant.name,
        label: chartDisplayValue(variant, metric),
        width,
        isBest: isBest(variant, metric)
      }
    })
})

// ── 人工评分 ───────────────────────────────────────────────────────────────

async function saveManualScore(run: PromptPlaygroundRun): Promise<void> {
  const id = experimentId.value
  const score = scoreDrafts[run.id]
  if (!id || !isAdmin.value || run.status !== 'completed' || !score) return
  if (savingRunId.value !== null) return
  savingRunId.value = run.id
  actionError.value = ''
  actionNotice.value = ''
  try {
    const res = await promptPlaygroundApi.scoreRun(id, run.id, { score })
    const updated = apiUnwrap<PromptPlaygroundRun>(res)
    if (updated?.id) {
      const index = runs.value.findIndex((item) => item.id === updated.id)
      if (index >= 0) {
        // PATCH 响应不含列表专用字段（variant_name/case_question）；合并而不是替换。
        runs.value[index] = { ...runs.value[index], ...updated }
      }
      scoreDrafts[updated.id] = updated.manual_score ?? score
    }
    actionNotice.value = t('promptPlayground.runs.manualSaved')
    await loadDetail(true)
    await loadCompare(true)
  } catch (error) {
    actionError.value = actionErrorMessage(error, 'promptPlayground.runs.manualFailed')
  } finally {
    savingRunId.value = null
  }
}

// ── 实验操作 ───────────────────────────────────────────────────────────────

async function runExperiment(): Promise<void> {
  const id = experimentId.value
  if (!id || !isAdmin.value || !canRun.value || runningAction.value) return
  runningAction.value = true
  actionError.value = ''
  actionNotice.value = ''
  try {
    const res = await promptPlaygroundApi.run(id)
    const data = apiUnwrap<PromptPlaygroundRunRequestResult>(res)
    actionNotice.value = t('promptPlayground.detail.runStarted', {
      count: data?.scheduled_runs ?? 0
    })
    await loadDetail(true)
    await Promise.all([loadCompare(true), loadRuns(true)])
  } catch (error) {
    actionError.value = actionErrorMessage(error, 'promptPlayground.detail.runFailed')
  } finally {
    runningAction.value = false
  }
}

async function resetExperiment(): Promise<void> {
  const id = experimentId.value
  if (!id || !isAdmin.value || detail.value?.status !== 'running' || resetting.value) return
  resetting.value = true
  actionError.value = ''
  actionNotice.value = ''
  try {
    await promptPlaygroundApi.reset(id)
    actionNotice.value = t('promptPlayground.detail.resetDone')
    await loadDetail(true)
    await Promise.all([loadCompare(true), loadRuns(true)])
  } catch (error) {
    actionError.value = actionErrorMessage(error, 'promptPlayground.detail.resetFailed')
  } finally {
    resetting.value = false
  }
}

async function archiveExperiment(): Promise<void> {
  const id = experimentId.value
  if (!id || !isAdmin.value || !showArchive.value || archiving.value) return
  archiving.value = true
  actionError.value = ''
  actionNotice.value = ''
  try {
    await promptPlaygroundApi.archive(id)
    actionNotice.value = t('promptPlayground.detail.archiveDone')
    await loadDetail(true)
  } catch (error) {
    actionError.value = actionErrorMessage(error, 'promptPlayground.detail.archiveFailed')
  } finally {
    archiving.value = false
  }
}

async function autoScore(): Promise<void> {
  const id = experimentId.value
  if (!id || !isAdmin.value || autoScoring.value) return
  autoScoring.value = true
  actionError.value = ''
  actionNotice.value = ''
  try {
    const res = await promptPlaygroundApi.autoScore(id, { limit: 20 })
    autoScoreResult.value = apiUnwrap<PromptPlaygroundAutoScoreResult>(res) ?? null
    await loadDetail(true)
    await Promise.all([loadCompare(true), loadRuns(true)])
  } catch (error) {
    actionError.value = actionErrorMessage(error, 'promptPlayground.detail.autoScoreFailed')
  } finally {
    autoScoring.value = false
  }
}

async function exportExperiment(): Promise<void> {
  const id = experimentId.value
  if (!id || exporting.value) return
  exporting.value = true
  actionError.value = ''
  actionNotice.value = ''
  try {
    const res = await promptPlaygroundApi.exportCsv(id)
    const payload = (res as { data?: unknown })?.data
    const blob =
      payload instanceof Blob
        ? payload
        : new Blob([payload as BlobPart], { type: 'text/csv;charset=utf-8' })
    if (typeof URL !== 'undefined' && typeof URL.createObjectURL === 'function') {
      const url = URL.createObjectURL(blob)
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = `prompt-experiment-${id}.csv`
      anchor.style.display = 'none'
      document.body.appendChild(anchor)
      anchor.click()
      document.body.removeChild(anchor)
      // 立即 revoke 在部分浏览器会取消下载；延迟回收。
      setTimeout(() => URL.revokeObjectURL(url), 1000)
    }
    actionNotice.value = t('promptPlayground.detail.exportDone')
  } catch (error) {
    actionError.value = actionErrorMessage(error, 'promptPlayground.detail.exportFailed')
  } finally {
    exporting.value = false
  }
}

// ── 提升 ───────────────────────────────────────────────────────────────────

function openPromote(variant: PromptPlaygroundVariantMetrics): void {
  if (!isAdmin.value || detail.value?.status !== 'completed') return
  promoteTarget.value = variant
  promoteAck.value = false
  promoteError.value = ''
  promoteResult.value = null
}

function closePromote(): void {
  if (promoting.value) return
  promoteTarget.value = null
  promoteAck.value = false
  promoteError.value = ''
  promoteResult.value = null
}

async function confirmPromote(): Promise<void> {
  const id = experimentId.value
  const target = promoteTarget.value
  if (!id || !target || !isAdmin.value || !promoteAck.value || promoting.value) return
  promoting.value = true
  promoteError.value = ''
  try {
    const res = await promptPlaygroundApi.promote(id, target.id, { confirm: true })
    promoteResult.value = apiUnwrap<PromptPlaygroundPromoteResult>(res) ?? null
    actionNotice.value = t('promptPlayground.promote.done')
  } catch (error) {
    promoteError.value = actionErrorMessage(error, 'promptPlayground.promote.failed')
  } finally {
    promoting.value = false
  }
}

// ── 创建实验 ───────────────────────────────────────────────────────────────

function makeVariant(index: number): VariantForm {
  return {
    name: `variant-${index}`,
    prompt: '',
    model: 'deepseek-chat',
    temperature: 0.7,
    top_p: 1,
    max_tokens: 1024
  }
}

async function loadDatasets(): Promise<void> {
  datasetsLoading.value = true
  datasetsError.value = false
  try {
    const res = await promptPlaygroundApi.datasets()
    datasets.value = apiUnwrap<PromptPlaygroundDatasetCatalog>(res) ?? null
  } catch {
    datasetsError.value = true
    datasets.value = null
  } finally {
    datasetsLoading.value = false
  }
}

function openCreate(): void {
  if (!isAdmin.value) return
  createForm.name = ''
  createForm.description = ''
  createForm.datasetKind = 'golden'
  createForm.caseIds = []
  createForm.customQuestions = ''
  createForm.variants = [makeVariant(1), makeVariant(2)]
  createError.value = ''
  createVisible.value = true
  if (!datasets.value) void loadDatasets()
}

function nextVariantName(): string {
  const used = new Set(createForm.variants.map((variant) => variant.name))
  let suffix = 1
  while (used.has(`variant-${suffix}`)) suffix += 1
  return `variant-${suffix}`
}

function addVariant(): void {
  if (!canAddVariant.value) return
  createForm.variants.push(makeVariant(createForm.variants.length + 1))
  const name = nextVariantName()
  createForm.variants[createForm.variants.length - 1].name = name
}

function removeVariant(index: number): void {
  if (!canRemoveVariant.value) return
  createForm.variants.splice(index, 1)
}

function handleCreateShow(value: boolean): void {
  if (!value && !creating.value) createVisible.value = false
}

function buildDatasetInput(): PromptPlaygroundDatasetInput | null {
  if (createForm.datasetKind === 'golden') {
    return { kind: 'golden', limit: datasets.value?.golden.case_count ?? 100 }
  }
  if (createForm.datasetKind === 'retrieval_eval') {
    const caseIds = [...new Set(createForm.caseIds.filter((id) => id.trim().length > 0))]
    if (caseIds.length === 0) {
      createError.value = t('promptPlayground.create.datasetCasesRequired')
      return null
    }
    return { kind: 'retrieval_eval', case_ids: caseIds }
  }
  const questions = createForm.customQuestions
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => line.length > 0)
  if (questions.length === 0) {
    createError.value = t('promptPlayground.create.customRequired')
    return null
  }
  if (questions.length > 100) {
    createError.value = t('promptPlayground.create.customTooMany', { max: 100 })
    return null
  }
  return {
    kind: 'custom',
    cases: questions.map((question, index) => ({
      case_id: `case-${index + 1}`,
      question
    }))
  }
}

function buildVariants(): PromptPlaygroundVariantInput[] | null {
  if (createForm.variants.length < 2 || createForm.variants.length > 5) {
    createError.value = t('promptPlayground.create.variantsRange')
    return null
  }
  const seen = new Set<string>()
  const variants: PromptPlaygroundVariantInput[] = []
  for (const variant of createForm.variants) {
    const name = variant.name.trim()
    const prompt = variant.prompt.trim()
    const model = variant.model.trim()
    if (!name) {
      createError.value = t('promptPlayground.create.variantNameRequired')
      return null
    }
    if (!prompt) {
      createError.value = t('promptPlayground.create.variantPromptRequired')
      return null
    }
    if (!model) {
      createError.value = t('promptPlayground.create.variantModelRequired')
      return null
    }
    if (seen.has(name)) {
      createError.value = t('promptPlayground.create.variantDuplicateName')
      return null
    }
    seen.add(name)
    variants.push({
      name,
      prompt,
      model,
      params: {
        temperature: variant.temperature,
        top_p: variant.top_p,
        max_tokens: variant.max_tokens
      }
    })
  }
  return variants
}

async function submitCreate(): Promise<void> {
  if (!isAdmin.value || creating.value) return
  createError.value = ''
  if (!createForm.name.trim()) {
    createError.value = t('promptPlayground.create.nameRequired')
    return
  }
  const dataset = buildDatasetInput()
  if (!dataset) return
  const variants = buildVariants()
  if (!variants) return
  const payload: PromptPlaygroundExperimentCreatePayload = {
    name: createForm.name.trim(),
    description: createForm.description.trim() || null,
    dataset,
    variants
  }
  creating.value = true
  try {
    const res = await promptPlaygroundApi.createExperiment(payload)
    const created = apiUnwrap<PromptPlaygroundExperimentDetail>(res)
    createVisible.value = false
    if (created?.id) {
      void router.push(`/prompt-playground/${created.id}`)
    } else {
      await loadList()
    }
  } catch (error) {
    createError.value = getErrorMessage(error, t('promptPlayground.create.failed'))
  } finally {
    creating.value = false
  }
}

// ── 生命周期 ───────────────────────────────────────────────────────────────

function resetDetailState(): void {
  stopPolling()
  detail.value = null
  detailError.value = false
  compare.value = null
  compareError.value = false
  runs.value = []
  runsTotal.value = 0
  runsPage.value = 1
  runsError.value = false
  runFilters.variantId = ''
  runFilters.status = 'all'
  autoScoreResult.value = null
  promoteTarget.value = null
  promoteAck.value = false
  promoteResult.value = null
  promoteError.value = ''
  for (const key of Object.keys(scoreDrafts)) delete scoreDrafts[key]
}

watch(
  experimentId,
  (id) => {
    actionError.value = ''
    actionNotice.value = ''
    resetDetailState()
    if (id) void loadDetailPage()
    else void loadList()
  },
  { immediate: true }
)

onMounted(() => {
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onPlaygroundVisibilityChange)
  }
})
onBeforeUnmount(() => {
  stopPolling()
  if (typeof document !== 'undefined') {
    document.removeEventListener('visibilitychange', onPlaygroundVisibilityChange)
  }
})

defineExpose({
  experiments,
  experimentsTotal,
  listPage,
  listLoading,
  listError,
  statusFilter,
  detail,
  detailLoading,
  detailError,
  compare,
  compareError,
  runs,
  runsTotal,
  runsPage,
  runsLoading,
  runsError,
  runFilters,
  scoreDrafts,
  savingRunId,
  autoScoreResult,
  actionError,
  actionNotice,
  chartMetric,
  chartRows,
  createVisible,
  createForm,
  createError,
  creating,
  datasets,
  datasetsLoading,
  datasetsError,
  promoteTarget,
  promoteAck,
  promoteResult,
  promoteError,
  promoting,
  isAdmin,
  canAddVariant,
  canRemoveVariant,
  canRun,
  showReset,
  showArchive,
  canPromoteVariant,
  bestValue,
  isBest,
  loadList,
  applyListFilter,
  openExperiment,
  openCreate,
  addVariant,
  removeVariant,
  submitCreate,
  loadDatasets,
  loadDetail,
  loadDetailPage,
  loadCompare,
  loadRuns,
  applyRunFilters,
  saveManualScore,
  openPromote,
  closePromote,
  confirmPromote,
  runExperiment,
  resetExperiment,
  archiveExperiment,
  autoScore,
  exportExperiment
})
</script>

<style scoped>
/* 详情表格：统一首尾单元格留白与行距（列表表格已在模板内显式排版） */
section table th:first-child,
section table td:first-child {
  padding-left: 1rem;
}
section table th:last-child,
section table td:last-child {
  padding-right: 1rem;
}
section table td {
  padding-top: 0.65rem;
  padding-bottom: 0.65rem;
}
</style>
