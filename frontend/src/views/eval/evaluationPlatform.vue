<template>
  <div class="p-4 md:p-6">
    <div class="mx-auto max-w-7xl">
      <PageBreadcrumb :show-back="true" class="mb-4" />

      <header class="mb-6 flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <h1 class="text-2xl font-semibold tracking-tight text-slate-900 dark:text-slate-100 md:text-[28px]">
            {{ t('router.evaluationPlatform') }}
          </h1>
          <p class="mt-1 max-w-3xl text-sm text-slate-500 dark:text-slate-400">
            {{ t('evaluationPlatform.subtitle') }}
          </p>
        </div>
        <n-button secondary :loading="refreshing" data-testid="evaluation-refresh" @click="refresh">
          {{ t('evaluationPlatform.common.refresh') }}
        </n-button>
      </header>

      <n-alert type="info" :bordered="false" class="mb-4" data-testid="evaluation-scope-banner">
        {{ t('evaluationPlatform.scopeBanner') }}
      </n-alert>

      <nav
        class="mb-4 flex flex-wrap gap-2"
        role="tablist"
        :aria-label="t('evaluationPlatform.subtitle')"
      >
        <button
          v-for="tab in TABS"
          :key="tab.key"
          type="button"
          role="tab"
          :aria-selected="activeTab === tab.key"
          class="rounded-lg border px-3 py-1.5 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500"
          :class="
            activeTab === tab.key
              ? 'border-blue-600 bg-blue-50 text-blue-700 dark:border-blue-500 dark:bg-blue-950/40 dark:text-blue-300'
              : 'border-slate-200 bg-white text-slate-600 hover:border-slate-300 hover:text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:text-slate-100'
          "
          :data-testid="`evaluation-tab-${tab.key}`"
          @click="setTab(tab.key)"
        >
          {{ t(tab.label) }}
        </button>
      </nav>

      <!-- ── 数据集 ────────────────────────────────────────────────────── -->
      <section v-if="activeTab === 'datasets'" data-testid="evaluation-datasets">
        <div class="mb-3 flex flex-wrap items-end justify-between gap-3">
          <div>
            <h2 class="text-lg font-semibold text-slate-900 dark:text-slate-100">
              {{ t('evaluationPlatform.datasets.title') }}
            </h2>
            <p class="mt-1 max-w-3xl text-sm text-slate-500 dark:text-slate-400">
              {{ t('evaluationPlatform.datasets.hint') }}
            </p>
          </div>
          <n-button type="primary" data-testid="evaluation-dataset-create-open" @click="openCreateDataset">
            {{ t('evaluationPlatform.datasets.createOpen') }}
          </n-button>
        </div>

        <n-alert
          v-if="datasetNotice"
          type="success"
          :bordered="false"
          class="mb-3"
          data-testid="evaluation-dataset-notice"
        >
          {{ datasetNotice }}
        </n-alert>

        <div
          v-if="datasetsLoading"
          class="flex items-center gap-2 rounded-lg border border-slate-200 bg-white p-4 text-sm text-slate-500 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-400"
          data-testid="evaluation-datasets-loading"
        >
          <n-spin size="small" />
          <span>{{ t('evaluationPlatform.common.loading') }}</span>
        </div>

        <div
          v-else-if="datasetsError"
          class="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300"
          data-testid="evaluation-datasets-error"
        >
          <p class="font-medium">{{ t('evaluationPlatform.datasets.loadFailed') }}</p>
          <p class="mt-1 font-mono text-xs">{{ datasetsError }}</p>
          <n-button
            secondary
            size="small"
            class="mt-2"
            data-testid="evaluation-datasets-retry"
            @click="loadDatasets"
          >
            {{ t('evaluationPlatform.common.retry') }}
          </n-button>
        </div>

        <div
          v-else-if="datasets.length === 0"
          class="flex flex-col items-center justify-center rounded-2xl border border-dashed border-slate-200 bg-white px-6 py-14 dark:border-slate-700 dark:bg-slate-900"
          data-testid="evaluation-datasets-empty"
        >
          <div class="mb-4 flex h-14 w-14 items-center justify-center rounded-2xl border border-slate-200 bg-slate-50 dark:border-slate-700 dark:bg-slate-800">
            <n-icon size="26" class="text-slate-500 dark:text-slate-400">
              <DocumentTextOutline />
            </n-icon>
          </div>
          <h3 class="text-base font-semibold text-slate-800 dark:text-slate-100">
            {{ t('evaluationPlatform.datasets.empty') }}
          </h3>
          <p class="mt-1 max-w-md text-center text-sm text-slate-500 dark:text-slate-400">
            {{ t('evaluationPlatform.datasets.emptyHint') }}
          </p>
          <n-button
            type="primary"
            class="mt-4"
            data-testid="evaluation-dataset-empty-create"
            @click="openCreateDataset"
          >
            {{ t('evaluationPlatform.datasets.emptyAction') }}
          </n-button>
        </div>

        <section
          v-else
          class="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-700 dark:bg-slate-900"
          data-testid="evaluation-datasets-table"
        >
          <div class="overflow-x-auto">
            <table class="w-full border-collapse text-left text-sm">
              <thead>
                <tr class="border-b border-slate-200 text-xs text-slate-500 dark:border-slate-700 dark:text-slate-400">
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.datasets.columns.name') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.datasets.columns.scope') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.datasets.columns.caseCount') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.datasets.columns.created') }}</th>
                  <th class="py-1.5 font-medium">{{ t('evaluationPlatform.datasets.columns.actions') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="row in datasets"
                  :key="row.id"
                  class="border-b border-slate-100 align-top dark:border-slate-800"
                  :data-testid="`evaluation-dataset-row-${row.id}`"
                >
                  <td class="py-2 pr-3 font-medium text-slate-900 dark:text-slate-100">{{ row.name }}</td>
                  <td class="py-2 pr-3 text-slate-600 dark:text-slate-300">
                    {{ t(`evaluationPlatform.datasets.scopeOptions.${row.scope}`) }}
                  </td>
                  <td class="py-2 pr-3 tabular-nums text-slate-600 dark:text-slate-300">{{ row.case_count }}</td>
                  <td class="py-2 pr-3 whitespace-nowrap text-xs text-slate-500 dark:text-slate-400">
                    {{ formatDate(row.created_at) }}
                  </td>
                  <td class="py-2">
                    <n-button
                      text
                      type="primary"
                      size="small"
                      :data-testid="`evaluation-dataset-open-${row.id}`"
                      @click="openDataset(row)"
                    >
                      {{ t('evaluationPlatform.datasets.open') }}
                    </n-button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="mt-2 text-xs text-slate-500 dark:text-slate-400">
            {{ t('evaluationPlatform.common.total', { total: datasetsTotal }) }}
          </p>
        </section>
      </section>

      <!-- ── 标注队列 ──────────────────────────────────────────────────── -->
      <section v-if="activeTab === 'annotations'" data-testid="evaluation-annotations">
        <div class="mb-3">
          <h2 class="text-lg font-semibold text-slate-900 dark:text-slate-100">
            {{ t('evaluationPlatform.annotations.title') }}
          </h2>
          <p class="mt-1 max-w-3xl text-sm text-slate-500 dark:text-slate-400">
            {{ t('evaluationPlatform.annotations.hint') }}
          </p>
        </div>

        <div
          class="mb-3 flex flex-wrap items-end gap-3 rounded-lg border border-slate-200 bg-white p-3 dark:border-slate-700 dark:bg-slate-900"
          data-testid="evaluation-annotation-filters"
        >
          <div class="flex flex-col gap-1">
            <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
              {{ t('evaluationPlatform.annotations.datasetFilter') }}
            </span>
            <n-select
              v-model:value="annotationDatasetId"
              :options="annotationDatasetOptions"
              class="w-48"
              :aria-label="t('evaluationPlatform.annotations.datasetFilter')"
              data-testid="evaluation-annotation-dataset-filter"
              @update:value="loadAnnotations"
            />
          </div>
          <div class="flex flex-col gap-1">
            <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
              {{ t('evaluationPlatform.annotations.statusFilter') }}
            </span>
            <n-select
              v-model:value="annotationStatus"
              :options="annotationStatusOptions"
              class="w-40"
              :aria-label="t('evaluationPlatform.annotations.statusFilter')"
              data-testid="evaluation-annotation-status-filter"
              @update:value="loadAnnotations"
            />
          </div>
          <div class="flex flex-col gap-1">
            <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
              {{ t('evaluationPlatform.annotations.limit') }}
            </span>
            <n-input-number
              v-model:value="claimLimit"
              :min="1"
              :max="50"
              :precision="0"
              class="w-28"
              :aria-label="t('evaluationPlatform.annotations.limit')"
              data-testid="evaluation-annotation-limit"
            />
          </div>
          <n-button
            type="primary"
            :loading="claiming"
            data-testid="evaluation-annotation-claim"
            @click="claimAnnotations"
          >
            {{ t('evaluationPlatform.annotations.claim') }}
          </n-button>
        </div>

        <n-alert
          v-if="annotationNotice"
          type="success"
          :bordered="false"
          class="mb-3"
          data-testid="evaluation-annotation-notice"
        >
          {{ annotationNotice }}
        </n-alert>

        <div
          v-if="annotationStats && !annotationsLoading && !annotationsError"
          class="mb-3 grid grid-cols-2 gap-3 sm:grid-cols-5"
          data-testid="evaluation-annotation-stats"
        >
          <div
            v-for="statKey in STAT_KEYS"
            :key="statKey"
            class="rounded-lg border border-slate-200 bg-white p-3 dark:border-slate-700 dark:bg-slate-900"
            :data-testid="`evaluation-annotation-stat-${statKey}`"
          >
            <p class="text-xs text-slate-500 dark:text-slate-400">
              {{ t(`evaluationPlatform.annotations.stats.${statKey}`) }}
            </p>
            <p class="mt-1 text-xl font-semibold tabular-nums text-slate-900 dark:text-slate-100">
              {{ annotationStats[statKey] }}
            </p>
          </div>
        </div>

        <div
          v-if="annotationsLoading"
          class="flex items-center gap-2 rounded-lg border border-slate-200 bg-white p-4 text-sm text-slate-500 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-400"
          data-testid="evaluation-annotations-loading"
        >
          <n-spin size="small" />
          <span>{{ t('evaluationPlatform.common.loading') }}</span>
        </div>

        <div
          v-else-if="annotationsError"
          class="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300"
          data-testid="evaluation-annotations-error"
        >
          <p class="font-medium">{{ t('evaluationPlatform.annotations.loadFailed') }}</p>
          <p class="mt-1 font-mono text-xs">{{ annotationsError }}</p>
          <n-button
            secondary
            size="small"
            class="mt-2"
            data-testid="evaluation-annotations-retry"
            @click="loadAnnotations"
          >
            {{ t('evaluationPlatform.common.retry') }}
          </n-button>
        </div>

        <div
          v-else-if="annotations.length === 0"
          class="flex flex-col items-center justify-center rounded-2xl border border-dashed border-slate-200 bg-white px-6 py-14 dark:border-slate-700 dark:bg-slate-900"
          data-testid="evaluation-annotations-empty"
        >
          <h3 class="text-base font-semibold text-slate-800 dark:text-slate-100">
            {{ t('evaluationPlatform.annotations.empty') }}
          </h3>
          <p class="mt-1 max-w-md text-center text-sm text-slate-500 dark:text-slate-400">
            {{ t('evaluationPlatform.annotations.emptyHint') }}
          </p>
          <n-button
            secondary
            class="mt-4"
            data-testid="evaluation-annotations-empty-action"
            @click="setTab('datasets')"
          >
            {{ t('evaluationPlatform.annotations.emptyAction') }}
          </n-button>
        </div>

        <section
          v-else
          class="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-700 dark:bg-slate-900"
          data-testid="evaluation-annotations-table"
        >
          <div class="overflow-x-auto">
            <table class="w-full border-collapse text-left text-sm">
              <thead>
                <tr class="border-b border-slate-200 text-xs text-slate-500 dark:border-slate-700 dark:text-slate-400">
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.annotations.columns.case') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.annotations.columns.dataset') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.annotations.columns.status') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.annotations.columns.annotator') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.annotations.columns.label') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.annotations.columns.score') }}</th>
                  <th class="py-1.5 font-medium">{{ t('evaluationPlatform.annotations.columns.actions') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="row in annotations"
                  :key="row.id"
                  class="border-b border-slate-100 align-top dark:border-slate-800"
                  :data-testid="`evaluation-annotation-row-${row.id}`"
                >
                  <td class="max-w-xs truncate py-2 pr-3 text-slate-800 dark:text-slate-200">
                    {{ row.case?.input ?? t('evaluationPlatform.common.none') }}
                  </td>
                  <td class="py-2 pr-3 tabular-nums text-slate-600 dark:text-slate-300">#{{ row.dataset_id }}</td>
                  <td class="py-2 pr-3">
                    <n-tag
                      size="tiny"
                      :bordered="false"
                      :type="row.status === 'done' ? 'success' : row.status === 'skip' ? 'warning' : 'default'"
                    >
                      {{ t(`evaluationPlatform.annotations.status.${row.status}`) }}
                    </n-tag>
                  </td>
                  <td class="py-2 pr-3 text-slate-600 dark:text-slate-300">
                    {{ row.annotator_id === null ? t('evaluationPlatform.annotations.unassigned') : `#${row.annotator_id}` }}
                  </td>
                  <td class="py-2 pr-3 text-slate-600 dark:text-slate-300">
                    {{ row.label ?? t('evaluationPlatform.common.none') }}
                  </td>
                  <td class="py-2 pr-3 tabular-nums text-slate-600 dark:text-slate-300">
                    {{ row.score ?? t('evaluationPlatform.common.none') }}
                  </td>
                  <td class="py-2">
                    <div v-if="row.status === 'pending'" class="flex flex-wrap gap-2">
                      <n-button
                        text
                        type="primary"
                        size="small"
                        :data-testid="`evaluation-annotation-complete-${row.id}`"
                        @click="openComplete(row)"
                      >
                        {{ t('evaluationPlatform.annotations.completeOpen') }}
                      </n-button>
                      <n-button
                        text
                        size="small"
                        :data-testid="`evaluation-annotation-skip-${row.id}`"
                        @click="openSkip(row)"
                      >
                        {{ t('evaluationPlatform.annotations.skipOpen') }}
                      </n-button>
                    </div>
                    <span v-else class="text-xs text-slate-400 dark:text-slate-500">
                      {{ t('evaluationPlatform.common.none') }}
                    </span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="mt-2 text-xs text-slate-500 dark:text-slate-400">
            {{ t('evaluationPlatform.common.total', { total: annotationTotal }) }}
          </p>
        </section>
      </section>

      <!-- ── 在线采样 ──────────────────────────────────────────────────── -->
      <section v-if="activeTab === 'sampling'" data-testid="evaluation-sampling">
        <div class="mb-3">
          <h2 class="text-lg font-semibold text-slate-900 dark:text-slate-100">
            {{ t('evaluationPlatform.sampling.title') }}
          </h2>
          <p class="mt-1 max-w-3xl text-sm text-slate-500 dark:text-slate-400">
            {{ t('evaluationPlatform.sampling.hint') }}
          </p>
        </div>

        <section
          class="mb-4 rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-700 dark:bg-slate-900"
          data-testid="evaluation-sampling-dashboard"
        >
          <div class="flex flex-wrap items-end justify-between gap-3">
            <div>
              <h3 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
                {{ t('evaluationPlatform.sampling.dashboard.title') }}
              </h3>
              <p class="mt-1 max-w-2xl text-xs text-slate-500 dark:text-slate-400">
                {{ t('evaluationPlatform.sampling.dashboard.hint') }}
              </p>
            </div>
            <div class="flex flex-wrap items-end gap-2">
              <div class="flex flex-col gap-1">
                <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
                  {{ t('evaluationPlatform.sampling.dashboard.window') }}
                </span>
                <n-select
                  v-model:value="dashboardWindowDays"
                  :options="dashboardWindowOptions"
                  class="w-28"
                  :aria-label="t('evaluationPlatform.sampling.dashboard.window')"
                  data-testid="evaluation-dashboard-window"
                  @update:value="loadDashboard"
                />
              </div>
              <div class="flex flex-col gap-1">
                <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
                  {{ t('evaluationPlatform.sampling.dashboard.sourceFilter') }}
                </span>
                <n-select
                  v-model:value="dashboardSource"
                  :options="dashboardSourceOptions"
                  class="w-36"
                  :aria-label="t('evaluationPlatform.sampling.dashboard.sourceFilter')"
                  data-testid="evaluation-dashboard-source"
                  @update:value="loadDashboard"
                />
              </div>
              <div class="flex flex-col gap-1">
                <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
                  {{ t('evaluationPlatform.sampling.dashboard.datasetFilter') }}
                </span>
                <n-select
                  v-model:value="dashboardDatasetId"
                  :options="dashboardDatasetOptions"
                  class="w-44"
                  :aria-label="t('evaluationPlatform.sampling.dashboard.datasetFilter')"
                  data-testid="evaluation-dashboard-dataset"
                  @update:value="loadDashboard"
                />
              </div>
              <n-button
                secondary
                :loading="dashboardLoading"
                data-testid="evaluation-dashboard-refresh"
                @click="loadDashboard"
              >
                {{ t('evaluationPlatform.common.refresh') }}
              </n-button>
              <n-button
                type="primary"
                :loading="alertChecking"
                data-testid="evaluation-regression-check"
                @click="checkRegressionAlert"
              >
                {{ t('evaluationPlatform.sampling.dashboard.checkAlert') }}
              </n-button>
            </div>
          </div>

          <p
            v-if="dashboardNotice"
            class="mt-3 text-xs text-emerald-700 dark:text-emerald-500"
            data-testid="evaluation-regression-notice"
          >
            {{ dashboardNotice }}
          </p>

          <div
            v-if="dashboardLoading"
            class="mt-3 flex items-center gap-2 text-sm text-slate-500 dark:text-slate-400"
            data-testid="evaluation-dashboard-loading"
          >
            <n-spin size="small" />
            <span>{{ t('evaluationPlatform.common.loading') }}</span>
          </div>

          <div
            v-else-if="dashboardError"
            class="mt-3 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300"
            data-testid="evaluation-dashboard-error"
          >
            <p class="font-medium">{{ t('evaluationPlatform.sampling.dashboard.loadFailed') }}</p>
            <p class="mt-1 font-mono text-xs">{{ dashboardError }}</p>
            <n-button
              secondary
              size="small"
              class="mt-2"
              data-testid="evaluation-dashboard-retry"
              @click="loadDashboard"
            >
              {{ t('evaluationPlatform.common.retry') }}
            </n-button>
          </div>

          <template v-else-if="dashboard">
            <div class="mt-3 grid gap-3 sm:grid-cols-2 lg:grid-cols-3" data-testid="evaluation-dashboard-cards">
              <div class="rounded-lg border border-slate-200 p-3 dark:border-slate-700" data-testid="evaluation-dashboard-total">
                <p class="text-xs text-slate-500 dark:text-slate-400">{{ t('evaluationPlatform.sampling.dashboard.total') }}</p>
                <p class="mt-1 text-xl font-semibold tabular-nums text-slate-900 dark:text-slate-100">{{ dashboard.sampling.total }}</p>
              </div>
              <div class="rounded-lg border border-slate-200 p-3 dark:border-slate-700" data-testid="evaluation-dashboard-completion">
                <p class="text-xs text-slate-500 dark:text-slate-400">{{ t('evaluationPlatform.sampling.dashboard.completionRate') }}</p>
                <p class="mt-1 text-xl font-semibold tabular-nums text-slate-900 dark:text-slate-100">{{ formatPercent(dashboard.completion.completion_rate) }}</p>
              </div>
              <div class="rounded-lg border border-slate-200 p-3 dark:border-slate-700" data-testid="evaluation-dashboard-judged">
                <p class="text-xs text-slate-500 dark:text-slate-400">{{ t('evaluationPlatform.sampling.dashboard.judged') }}</p>
                <p class="mt-1 text-xl font-semibold tabular-nums text-slate-900 dark:text-slate-100">{{ dashboard.completion.judged }}</p>
                <p class="mt-0.5 text-xs text-slate-500 dark:text-slate-400">{{ formatPercent(dashboard.completion.judged_rate) }}</p>
              </div>
              <div class="rounded-lg border border-slate-200 p-3 dark:border-slate-700" data-testid="evaluation-dashboard-auto-avg">
                <p class="text-xs text-slate-500 dark:text-slate-400">{{ t('evaluationPlatform.sampling.dashboard.autoAvg') }}</p>
                <p class="mt-1 text-xl font-semibold tabular-nums text-slate-900 dark:text-slate-100">{{ formatScore(dashboard.auto_scores.avg) }}</p>
              </div>
              <div class="rounded-lg border border-slate-200 p-3 dark:border-slate-700" data-testid="evaluation-dashboard-manual-avg">
                <p class="text-xs text-slate-500 dark:text-slate-400">{{ t('evaluationPlatform.sampling.dashboard.manualAvg') }}</p>
                <p class="mt-1 text-xl font-semibold tabular-nums text-slate-900 dark:text-slate-100">{{ formatScore(dashboard.manual_scores.avg) }}</p>
              </div>
              <div class="rounded-lg border border-slate-200 p-3 dark:border-slate-700" data-testid="evaluation-dashboard-cost">
                <p class="text-xs text-slate-500 dark:text-slate-400">{{ t('evaluationPlatform.sampling.dashboard.cost') }}</p>
                <p class="mt-1 text-xl font-semibold tabular-nums text-slate-900 dark:text-slate-100">{{ formatCost(dashboard.cost.total_usd) }}</p>
              </div>
            </div>

            <div class="mt-4 grid gap-4 lg:grid-cols-2">
              <div data-testid="evaluation-dashboard-by-source">
                <h4 class="text-xs font-semibold text-slate-700 dark:text-slate-200">{{ t('evaluationPlatform.sampling.dashboard.bySource') }}</h4>
                <ul class="mt-1 space-y-1 text-xs text-slate-600 dark:text-slate-300">
                  <li v-for="(count, key) in dashboard.sampling.by_source" :key="key" class="flex justify-between">
                    <span>{{ t(`evaluationPlatform.sampling.sourceOptions.${key}`) }}</span>
                    <span class="tabular-nums">{{ count }}</span>
                  </li>
                </ul>
              </div>
              <div data-testid="evaluation-dashboard-auto-dist">
                <h4 class="text-xs font-semibold text-slate-700 dark:text-slate-200">{{ t('evaluationPlatform.sampling.dashboard.autoDistribution') }}</h4>
                <ul class="mt-1 space-y-1 text-xs text-slate-600 dark:text-slate-300">
                  <li v-for="(count, key) in dashboard.auto_scores.distribution" :key="key" class="flex justify-between">
                    <span>{{ key }}</span>
                    <span class="tabular-nums">{{ count }}</span>
                  </li>
                </ul>
              </div>
              <div data-testid="evaluation-dashboard-manual-dist">
                <h4 class="text-xs font-semibold text-slate-700 dark:text-slate-200">{{ t('evaluationPlatform.sampling.dashboard.manualDistribution') }}</h4>
                <ul class="mt-1 space-y-1 text-xs text-slate-600 dark:text-slate-300">
                  <li v-for="(count, key) in dashboard.manual_scores.distribution" :key="key" class="flex justify-between">
                    <span>{{ key }}</span>
                    <span class="tabular-nums">{{ count }}</span>
                  </li>
                </ul>
              </div>
              <div data-testid="evaluation-dashboard-judge">
                <h4 class="text-xs font-semibold text-slate-700 dark:text-slate-200">{{ t('evaluationPlatform.sampling.dashboard.judgeStatusTitle') }}</h4>
                <ul class="mt-1 space-y-1 text-xs text-slate-600 dark:text-slate-300">
                  <li v-for="(count, key) in dashboard.judge.by_status" :key="key" class="flex justify-between">
                    <span>{{ t(`evaluationPlatform.sampling.judgeStatus.${key}`) }}</span>
                    <span class="tabular-nums">{{ count }}</span>
                  </li>
                </ul>
              </div>
            </div>
          </template>

          <div class="mt-4" data-testid="evaluation-regression-alerts">
            <h4 class="text-xs font-semibold text-slate-700 dark:text-slate-200">{{ t('evaluationPlatform.sampling.dashboard.regressionAlertsTitle') }}</h4>
            <p v-if="regressionAlerts.length === 0" class="mt-1 text-xs text-slate-500 dark:text-slate-400" data-testid="evaluation-regression-alerts-empty">
              {{ t('evaluationPlatform.sampling.dashboard.noAlerts') }}
            </p>
            <ul v-else class="mt-1 space-y-1 text-xs text-slate-600 dark:text-slate-300">
              <li v-for="alert in regressionAlerts" :key="alert.id" :data-testid="`evaluation-regression-alert-${alert.id}`">
                {{ t(`evaluationPlatform.sampling.dashboard.metrics.${alert.metric}`) }} · {{ formatScore(alert.current_value) }} / {{ formatScore(alert.baseline_value) }} · {{ formatPercent(alert.drop_ratio) }}
              </li>
            </ul>
          </div>
        </section>

        <section
          class="mb-4 rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-700 dark:bg-slate-900"
          data-testid="evaluation-sampling-settings"
        >
          <h3 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
            {{ t('evaluationPlatform.sampling.settingsTitle') }}
          </h3>

          <div
            v-if="samplingSettingsLoading"
            class="mt-3 flex items-center gap-2 text-sm text-slate-500 dark:text-slate-400"
            data-testid="evaluation-sampling-settings-loading"
          >
            <n-spin size="small" />
            <span>{{ t('evaluationPlatform.common.loading') }}</span>
          </div>

          <div
            v-else-if="samplingSettingsError"
            class="mt-3 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300"
            data-testid="evaluation-sampling-settings-error"
          >
            <p class="font-medium">{{ t('evaluationPlatform.sampling.settingsLoadFailed') }}</p>
            <p class="mt-1 font-mono text-xs">{{ samplingSettingsError }}</p>
            <n-button
              secondary
              size="small"
              class="mt-2"
              data-testid="evaluation-sampling-settings-retry"
              @click="loadSamplingSettings"
            >
              {{ t('evaluationPlatform.common.retry') }}
            </n-button>
          </div>

          <template v-else>
            <div class="mt-3 grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
              <label class="flex flex-col gap-1">
                <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
                  {{ t('evaluationPlatform.sampling.enabled') }}
                </span>
                <n-switch
                  v-model:checked="samplingForm.enabled"
                  :aria-label="t('evaluationPlatform.sampling.enabled')"
                  data-testid="evaluation-sampling-enabled"
                />
              </label>
              <label class="flex flex-col gap-1">
                <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
                  {{ t('evaluationPlatform.sampling.rate') }}
                </span>
                <n-input-number
                  v-model:value="samplingForm.sample_rate"
                  :min="0"
                  :max="1"
                  :step="0.05"
                  class="w-full"
                  :aria-label="t('evaluationPlatform.sampling.rate')"
                  data-testid="evaluation-sampling-rate"
                />
              </label>
              <label class="flex flex-col gap-1">
                <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
                  {{ t('evaluationPlatform.sampling.maxPerDay') }}
                </span>
                <n-input-number
                  v-model:value="samplingForm.max_per_day"
                  :min="1"
                  :max="10000"
                  :precision="0"
                  class="w-full"
                  :aria-label="t('evaluationPlatform.sampling.maxPerDay')"
                  data-testid="evaluation-sampling-max-per-day"
                />
              </label>
              <label class="flex flex-col gap-1">
                <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
                  {{ t('evaluationPlatform.sampling.retentionDays') }}
                </span>
                <n-input-number
                  v-model:value="samplingForm.retention_days"
                  :min="1"
                  :max="365"
                  :precision="0"
                  class="w-full"
                  :aria-label="t('evaluationPlatform.sampling.retentionDays')"
                  data-testid="evaluation-sampling-retention-days"
                />
              </label>
              <div class="flex flex-col gap-1">
                <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
                  {{ t('evaluationPlatform.sampling.source') }}
                </span>
                <n-select
                  v-model:value="samplingForm.source"
                  :options="samplingSourceOptions"
                  :aria-label="t('evaluationPlatform.sampling.source')"
                  data-testid="evaluation-sampling-source"
                />
              </div>
              <div class="flex flex-col gap-1">
                <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
                  {{ t('evaluationPlatform.sampling.targetDataset') }}
                </span>
                <n-select
                  v-model:value="samplingForm.target_dataset_id"
                  :options="samplingTargetOptions"
                  :aria-label="t('evaluationPlatform.sampling.targetDataset')"
                  data-testid="evaluation-sampling-target-dataset"
                />
              </div>
              <label class="flex flex-col gap-1">
                <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
                  {{ t('evaluationPlatform.sampling.regressionEnabled') }}
                </span>
                <n-switch
                  v-model:checked="samplingForm.regression_alert_enabled"
                  :aria-label="t('evaluationPlatform.sampling.regressionEnabled')"
                  data-testid="evaluation-sampling-regression-enabled"
                />
              </label>
              <div class="flex flex-col gap-1">
                <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
                  {{ t('evaluationPlatform.sampling.regressionMetric') }}
                </span>
                <n-select
                  v-model:value="samplingForm.regression_metric"
                  :options="regressionMetricOptions"
                  :aria-label="t('evaluationPlatform.sampling.regressionMetric')"
                  data-testid="evaluation-sampling-regression-metric"
                />
              </div>
              <label class="flex flex-col gap-1">
                <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
                  {{ t('evaluationPlatform.sampling.regressionThreshold') }}
                </span>
                <n-input-number
                  v-model:value="samplingForm.regression_threshold"
                  :min="0"
                  :max="1"
                  :step="0.05"
                  class="w-full"
                  :aria-label="t('evaluationPlatform.sampling.regressionThreshold')"
                  data-testid="evaluation-sampling-regression-threshold"
                />
              </label>
              <label class="flex flex-col gap-1">
                <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
                  {{ t('evaluationPlatform.sampling.regressionMinSamples') }}
                </span>
                <n-input-number
                  v-model:value="samplingForm.regression_min_samples"
                  :min="1"
                  :max="10000"
                  :precision="0"
                  class="w-full"
                  :aria-label="t('evaluationPlatform.sampling.regressionMinSamples')"
                  data-testid="evaluation-sampling-regression-min-samples"
                />
              </label>
              <label class="flex flex-col gap-1">
                <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
                  {{ t('evaluationPlatform.sampling.regressionWindowHours') }}
                </span>
                <n-input-number
                  v-model:value="samplingForm.regression_window_hours"
                  :min="1"
                  :max="2160"
                  :precision="0"
                  class="w-full"
                  :aria-label="t('evaluationPlatform.sampling.regressionWindowHours')"
                  data-testid="evaluation-sampling-regression-window-hours"
                />
              </label>
              <label class="flex flex-col gap-1">
                <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
                  {{ t('evaluationPlatform.sampling.regressionBaselineHours') }}
                </span>
                <n-input-number
                  v-model:value="samplingForm.regression_baseline_hours"
                  :min="1"
                  :max="8760"
                  :precision="0"
                  class="w-full"
                  :aria-label="t('evaluationPlatform.sampling.regressionBaselineHours')"
                  data-testid="evaluation-sampling-regression-baseline-hours"
                />
              </label>
            </div>
            <div class="mt-3 flex items-center gap-3">
              <n-button
                type="primary"
                :loading="samplingSaving"
                data-testid="evaluation-sampling-save"
                @click="saveSamplingSettings"
              >
                {{ t('evaluationPlatform.sampling.save') }}
              </n-button>
              <span v-if="samplingNotice" class="text-xs text-emerald-700 dark:text-emerald-500" data-testid="evaluation-sampling-settings-notice">
                {{ samplingNotice }}
              </span>
            </div>
          </template>
        </section>

        <section
          class="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-700 dark:bg-slate-900"
          data-testid="evaluation-samples"
        >
          <div class="flex flex-wrap items-end justify-between gap-3">
            <div>
              <h3 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
                {{ t('evaluationPlatform.sampling.samplesTitle') }}
              </h3>
              <p class="mt-1 text-xs text-slate-500 dark:text-slate-400">
                {{ t('evaluationPlatform.sampling.hint') }}
              </p>
            </div>
            <div class="flex flex-wrap items-end gap-2">
              <div class="flex flex-col gap-1">
                <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
                  {{ t('evaluationPlatform.sampling.statusFilter') }}
                </span>
                <n-select
                  v-model:value="sampleStatus"
                  :options="sampleStatusOptions"
                  class="w-40"
                  :aria-label="t('evaluationPlatform.sampling.statusFilter')"
                  data-testid="evaluation-samples-status-filter"
                  @update:value="loadSamples"
                />
              </div>
              <div class="flex flex-col gap-1">
                <span class="text-xs font-medium text-slate-600 dark:text-slate-400">
                  {{ t('evaluationPlatform.sampling.promoteTarget') }}
                </span>
                <n-select
                  v-model:value="promoteDatasetId"
                  :options="samplingTargetOptions"
                  class="w-48"
                  :aria-label="t('evaluationPlatform.sampling.promoteTarget')"
                  data-testid="evaluation-sampling-promote-dataset"
                />
              </div>
              <n-button
                secondary
                :loading="promoting"
                data-testid="evaluation-sampling-promote"
                @click="promoteSelectedSamples"
              >
                {{ t('evaluationPlatform.sampling.promote') }}
              </n-button>
            </div>
          </div>

          <p
            v-if="samplesNotice"
            class="mt-3 text-xs text-emerald-700 dark:text-emerald-500"
            data-testid="evaluation-sampling-promote-notice"
          >
            {{ samplesNotice }}
          </p>
          <p
            v-if="promoteError"
            class="mt-3 text-xs text-red-600 dark:text-red-400"
            data-testid="evaluation-sampling-promote-error"
          >
            {{ promoteError }}
          </p>

          <div
            v-if="samplesLoading"
            class="mt-3 flex items-center gap-2 text-sm text-slate-500 dark:text-slate-400"
            data-testid="evaluation-samples-loading"
          >
            <n-spin size="small" />
            <span>{{ t('evaluationPlatform.common.loading') }}</span>
          </div>

          <div
            v-else-if="samplesError"
            class="mt-3 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300"
            data-testid="evaluation-samples-error"
          >
            <p class="font-medium">{{ t('evaluationPlatform.sampling.loadFailed') }}</p>
            <p class="mt-1 font-mono text-xs">{{ samplesError }}</p>
            <n-button
              secondary
              size="small"
              class="mt-2"
              data-testid="evaluation-samples-retry"
              @click="loadSamples"
            >
              {{ t('evaluationPlatform.common.retry') }}
            </n-button>
          </div>

          <div
            v-else-if="samples.length === 0"
            class="mt-3 flex flex-col items-center justify-center rounded-xl border border-dashed border-slate-200 px-6 py-10 dark:border-slate-700"
            data-testid="evaluation-samples-empty"
          >
            <h4 class="text-sm font-semibold text-slate-800 dark:text-slate-100">
              {{ t('evaluationPlatform.sampling.empty') }}
            </h4>
            <p class="mt-1 max-w-md text-center text-xs text-slate-500 dark:text-slate-400">
              {{ t('evaluationPlatform.sampling.emptyHint') }}
            </p>
            <n-button
              secondary
              size="small"
              class="mt-3"
              data-testid="evaluation-samples-empty-refresh"
              @click="loadSamples"
            >
              {{ t('evaluationPlatform.common.refresh') }}
            </n-button>
          </div>

          <div v-else class="mt-3 overflow-x-auto" data-testid="evaluation-samples-table">
            <table class="w-full border-collapse text-left text-sm">
              <thead>
                <tr class="border-b border-slate-200 text-xs text-slate-500 dark:border-slate-700 dark:text-slate-400">
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.sampling.columns.select') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.sampling.columns.preview') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.sampling.columns.source') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.sampling.columns.status') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.sampling.columns.judgeStatus') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.sampling.columns.autoScore') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.sampling.columns.judgeModel') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.sampling.columns.cost') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.sampling.columns.redactions') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.sampling.columns.capturedAt') }}</th>
                  <th class="py-1.5 font-medium">{{ t('evaluationPlatform.sampling.columns.promoted') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="row in samples"
                  :key="row.id"
                  class="border-b border-slate-100 align-top dark:border-slate-800"
                  :data-testid="`evaluation-sample-row-${row.id}`"
                >
                  <td class="py-2 pr-3">
                    <n-checkbox
                      :checked="selectedSampleIds.includes(row.id)"
                      :aria-label="`${t('evaluationPlatform.sampling.columns.select')} #${row.id}`"
                      :data-testid="`evaluation-sample-select-${row.id}`"
                      @update:checked="(checked) => toggleSample(row.id, checked)"
                    />
                  </td>
                  <td class="max-w-md py-2 pr-3 font-mono text-xs text-slate-700 dark:text-slate-300">
                    {{ samplePreview(row.payload_preview ?? row.payload) }}
                  </td>
                  <td class="py-2 pr-3 text-slate-600 dark:text-slate-300">
                    {{ t(`evaluationPlatform.sampling.sourceOptions.${row.source}`) }}
                  </td>
                  <td class="py-2 pr-3">
                    <n-tag
                      size="tiny"
                      :bordered="false"
                      :type="row.status === 'labeled' ? 'success' : row.status === 'discarded' ? 'default' : 'warning'"
                    >
                      {{ t(`evaluationPlatform.sampling.status.${row.status}`) }}
                    </n-tag>
                  </td>
                  <td class="py-2 pr-3">
                    <n-tag
                      size="tiny"
                      :bordered="false"
                      :type="row.judge_status === 'judged' ? 'success' : row.judge_status === 'failed' ? 'error' : row.judge_status === 'skipped_budget' ? 'warning' : 'default'"
                    >
                      {{ t(`evaluationPlatform.sampling.judgeStatus.${row.judge_status ?? 'unjudged'}`) }}
                    </n-tag>
                  </td>
                  <td class="py-2 pr-3 tabular-nums text-slate-600 dark:text-slate-300">
                    {{ row.judged_score == null ? t('evaluationPlatform.common.none') : formatScore(row.judged_score) }}
                  </td>
                  <td class="py-2 pr-3 text-xs text-slate-600 dark:text-slate-300">
                    {{ row.judge_model ?? t('evaluationPlatform.common.none') }}
                  </td>
                  <td class="py-2 pr-3 tabular-nums text-slate-600 dark:text-slate-300">
                    {{ formatCost(row.judge_cost_usd) }}
                  </td>
                  <td class="py-2 pr-3 tabular-nums text-slate-600 dark:text-slate-300">{{ row.redaction_count }}</td>
                  <td class="py-2 pr-3 whitespace-nowrap text-xs text-slate-500 dark:text-slate-400">
                    {{ formatDate(row.captured_at) }}
                  </td>
                  <td class="py-2 text-xs text-slate-600 dark:text-slate-300">
                    {{ row.dataset_case_id === null ? t('evaluationPlatform.common.none') : `#${row.dataset_case_id}` }}
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="mt-2 text-xs text-slate-500 dark:text-slate-400">
            {{ t('evaluationPlatform.common.total', { total: samplesTotal }) }}
          </p>
        </section>
      </section>

      <!-- ── A/B 实验 ──────────────────────────────────────────────────── -->
      <section v-if="activeTab === 'experiments'" data-testid="evaluation-experiments">
        <div class="mb-3 flex flex-wrap items-end justify-between gap-3">
          <div>
            <h2 class="text-lg font-semibold text-slate-900 dark:text-slate-100">
              {{ t('evaluationPlatform.experiments.title') }}
            </h2>
            <p class="mt-1 max-w-3xl text-sm text-slate-500 dark:text-slate-400">
              {{ t('evaluationPlatform.experiments.hint') }}
            </p>
          </div>
          <n-button type="primary" data-testid="evaluation-experiment-create-open" @click="openCreateExperiment">
            {{ t('evaluationPlatform.experiments.createOpen') }}
          </n-button>
        </div>

        <n-alert
          v-if="experimentNotice"
          type="success"
          :bordered="false"
          class="mb-3"
          data-testid="evaluation-experiment-notice"
        >
          {{ experimentNotice }}
        </n-alert>

        <div
          v-if="experimentsLoading"
          class="flex items-center gap-2 rounded-lg border border-slate-200 bg-white p-4 text-sm text-slate-500 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-400"
          data-testid="evaluation-experiments-loading"
        >
          <n-spin size="small" />
          <span>{{ t('evaluationPlatform.common.loading') }}</span>
        </div>

        <div
          v-else-if="experimentsError"
          class="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300"
          data-testid="evaluation-experiments-error"
        >
          <p class="font-medium">{{ t('evaluationPlatform.experiments.loadFailed') }}</p>
          <p class="mt-1 font-mono text-xs">{{ experimentsError }}</p>
          <n-button
            secondary
            size="small"
            class="mt-2"
            data-testid="evaluation-experiments-retry"
            @click="loadExperiments"
          >
            {{ t('evaluationPlatform.common.retry') }}
          </n-button>
        </div>

        <div
          v-else-if="experiments.length === 0"
          class="flex flex-col items-center justify-center rounded-2xl border border-dashed border-slate-200 bg-white px-6 py-14 dark:border-slate-700 dark:bg-slate-900"
          data-testid="evaluation-experiments-empty"
        >
          <h3 class="text-base font-semibold text-slate-800 dark:text-slate-100">
            {{ t('evaluationPlatform.experiments.empty') }}
          </h3>
          <p class="mt-1 max-w-md text-center text-sm text-slate-500 dark:text-slate-400">
            {{ t('evaluationPlatform.experiments.emptyHint') }}
          </p>
          <n-button
            type="primary"
            class="mt-4"
            data-testid="evaluation-experiment-empty-create"
            @click="openCreateExperiment"
          >
            {{ t('evaluationPlatform.experiments.emptyAction') }}
          </n-button>
        </div>

        <section
          v-else
          class="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-700 dark:bg-slate-900"
          data-testid="evaluation-experiments-table"
        >
          <div class="overflow-x-auto">
            <table class="w-full border-collapse text-left text-sm">
              <thead>
                <tr class="border-b border-slate-200 text-xs text-slate-500 dark:border-slate-700 dark:text-slate-400">
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.experiments.columns.name') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.experiments.columns.dataset') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.experiments.columns.status') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.experiments.columns.runs') }}</th>
                  <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.experiments.columns.created') }}</th>
                  <th class="py-1.5 font-medium">{{ t('evaluationPlatform.experiments.columns.actions') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="row in experiments"
                  :key="row.id"
                  class="border-b border-slate-100 align-top dark:border-slate-800"
                  :data-testid="`evaluation-experiment-row-${row.id}`"
                >
                  <td class="py-2 pr-3 font-medium text-slate-900 dark:text-slate-100">{{ row.name }}</td>
                  <td class="py-2 pr-3 text-slate-600 dark:text-slate-300">{{ datasetName(row.dataset_id) }}</td>
                  <td class="py-2 pr-3">
                    <n-tag
                      size="tiny"
                      :bordered="false"
                      :type="row.status === 'completed' ? 'success' : row.status === 'failed' ? 'error' : 'default'"
                    >
                      {{ t(`evaluationPlatform.experiments.status.${row.status}`) }}
                    </n-tag>
                  </td>
                  <td class="py-2 pr-3 tabular-nums text-slate-600 dark:text-slate-300">{{ row.run_count }}</td>
                  <td class="py-2 pr-3 whitespace-nowrap text-xs text-slate-500 dark:text-slate-400">
                    {{ formatDate(row.created_at) }}
                  </td>
                  <td class="py-2">
                    <div class="flex flex-wrap gap-2">
                      <n-button
                        text
                        type="primary"
                        size="small"
                        :loading="runningExperimentId === row.id"
                        :data-testid="`evaluation-experiment-run-${row.id}`"
                        @click="runExperiment(row)"
                      >
                        {{ t('evaluationPlatform.experiments.run') }}
                      </n-button>
                      <n-button
                        text
                        size="small"
                        :data-testid="`evaluation-experiment-open-${row.id}`"
                        @click="openComparison(row)"
                      >
                        {{ t('evaluationPlatform.experiments.openComparison') }}
                      </n-button>
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="mt-2 text-xs text-slate-500 dark:text-slate-400">
            {{ t('evaluationPlatform.common.total', { total: experimentsTotal }) }}
          </p>
        </section>

        <section
          v-if="comparisonOpen"
          class="mt-4 rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-700 dark:bg-slate-900"
          data-testid="evaluation-experiment-comparison"
        >
          <div class="flex flex-wrap items-start justify-between gap-3">
            <div>
              <h3 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
                {{ t('evaluationPlatform.experiments.comparisonTitle') }}
              </h3>
              <p class="mt-1 text-xs text-slate-500 dark:text-slate-400">
                {{ comparisonExperimentName }}
              </p>
            </div>
            <n-button
              secondary
              size="small"
              data-testid="evaluation-experiment-comparison-close"
              @click="comparisonOpen = false"
            >
              {{ t('evaluationPlatform.experiments.closeComparison') }}
            </n-button>
          </div>

          <div
            v-if="comparisonLoading"
            class="mt-3 flex items-center gap-2 text-sm text-slate-500 dark:text-slate-400"
            data-testid="evaluation-experiment-comparison-loading"
          >
            <n-spin size="small" />
            <span>{{ t('evaluationPlatform.common.loading') }}</span>
          </div>

          <div
            v-else-if="comparisonError"
            class="mt-3 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300"
            data-testid="evaluation-experiment-comparison-error"
          >
            <p class="font-medium">{{ t('evaluationPlatform.experiments.comparisonLoadFailed') }}</p>
            <p class="mt-1 font-mono text-xs">{{ comparisonError }}</p>
            <n-button
              secondary
              size="small"
              class="mt-2"
              data-testid="evaluation-experiment-comparison-retry"
              @click="reloadComparison"
            >
              {{ t('evaluationPlatform.common.retry') }}
            </n-button>
          </div>

          <div
            v-else-if="comparisonCards.length === 0"
            class="mt-3 rounded-xl border border-dashed border-slate-200 px-6 py-10 text-center dark:border-slate-700"
            data-testid="evaluation-experiment-comparison-empty"
          >
            <h4 class="text-sm font-semibold text-slate-800 dark:text-slate-100">
              {{ t('evaluationPlatform.experiments.comparisonEmpty') }}
            </h4>
            <p class="mt-1 text-xs text-slate-500 dark:text-slate-400">
              {{ t('evaluationPlatform.experiments.comparisonEmptyHint') }}
            </p>
            <n-button
              secondary
              size="small"
              class="mt-3"
              data-testid="evaluation-experiment-comparison-empty-close"
              @click="comparisonOpen = false"
            >
              {{ t('evaluationPlatform.experiments.closeComparison') }}
            </n-button>
          </div>

          <div v-else class="mt-3">
            <div class="grid gap-3 md:grid-cols-2">
              <div
                v-for="card in comparisonCards"
                :key="card.key"
                class="rounded-lg border border-slate-200 p-3 dark:border-slate-700"
                :data-testid="`evaluation-experiment-variant-${card.key}`"
              >
                <div class="flex items-baseline justify-between gap-2">
                  <h4 class="text-sm font-semibold text-slate-900 dark:text-slate-100">{{ card.label }}</h4>
                  <span class="text-xs text-slate-500 dark:text-slate-400">
                    {{ t(`evaluationPlatform.experiments.retrieverOptions.${card.config.retriever}`) }}
                    · {{ card.config.mode === 'live' ? t('evaluationPlatform.experiments.modeOptions.live') : t('evaluationPlatform.experiments.modeOptions.simulated') }}
                  </span>
                </div>
                <dl class="mt-2 grid grid-cols-2 gap-x-3 gap-y-1 text-xs">
                  <div class="flex justify-between gap-2">
                    <dt class="text-slate-500 dark:text-slate-400">{{ t('evaluationPlatform.experiments.comparisonColumns.total') }}</dt>
                    <dd class="tabular-nums text-slate-800 dark:text-slate-200">{{ card.aggregate?.total ?? t('evaluationPlatform.common.none') }}</dd>
                  </div>
                  <div class="flex justify-between gap-2">
                    <dt class="text-slate-500 dark:text-slate-400">{{ t('evaluationPlatform.experiments.comparisonColumns.completed') }}</dt>
                    <dd class="tabular-nums text-slate-800 dark:text-slate-200">{{ card.aggregate?.completed ?? t('evaluationPlatform.common.none') }}</dd>
                  </div>
                  <div class="flex justify-between gap-2">
                    <dt class="text-slate-500 dark:text-slate-400">{{ t('evaluationPlatform.experiments.comparisonColumns.failed') }}</dt>
                    <dd class="tabular-nums text-slate-800 dark:text-slate-200">{{ card.aggregate?.failed ?? t('evaluationPlatform.common.none') }}</dd>
                  </div>
                  <div class="flex justify-between gap-2">
                    <dt class="text-slate-500 dark:text-slate-400">{{ t('evaluationPlatform.experiments.comparisonColumns.exactRate') }}</dt>
                    <dd class="tabular-nums text-slate-800 dark:text-slate-200">{{ formatPercent(card.aggregate?.exact_match_rate) }}</dd>
                  </div>
                  <div class="flex justify-between gap-2">
                    <dt class="text-slate-500 dark:text-slate-400">{{ t('evaluationPlatform.experiments.comparisonColumns.containsRate') }}</dt>
                    <dd class="tabular-nums text-slate-800 dark:text-slate-200">{{ formatPercent(card.aggregate?.contains_expected_rate) }}</dd>
                  </div>
                  <div class="flex justify-between gap-2">
                    <dt class="text-slate-500 dark:text-slate-400">{{ t('evaluationPlatform.experiments.comparisonColumns.avgLatency') }}</dt>
                    <dd class="tabular-nums text-slate-800 dark:text-slate-200">{{ formatLatency(card.aggregate?.avg_latency_ms) }}</dd>
                  </div>
                  <div class="col-span-2 flex justify-between gap-2">
                    <dt class="text-slate-500 dark:text-slate-400">{{ t('evaluationPlatform.experiments.comparisonColumns.cost') }}</dt>
                    <dd class="tabular-nums text-slate-800 dark:text-slate-200">{{ formatCost(card.aggregate?.total_cost_usd) }}</dd>
                  </div>
                </dl>
              </div>
            </div>

            <div
              class="mt-3 rounded-lg border border-amber-200 bg-amber-50 p-3 text-xs text-amber-800 dark:border-amber-900 dark:bg-amber-950/40 dark:text-amber-300"
              data-testid="evaluation-experiment-disclaimer"
            >
              <p class="font-semibold">{{ t('evaluationPlatform.experiments.disclaimerTitle') }}</p>
              <p class="mt-1">{{ comparison?.disclaimer }}</p>
              <p class="mt-1">
                {{ t('evaluationPlatform.experiments.significanceNotEvaluated') }}：{{ comparison?.significance?.reason }}
              </p>
            </div>
          </div>
        </section>
      </section>

      <!-- ── 数据集详情 ────────────────────────────────────────────────── -->
      <div
        v-if="detailOpen"
        class="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-slate-900/50 p-4"
        role="presentation"
      >
        <div
          class="max-h-[85vh] w-full max-w-5xl overflow-y-auto rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-700 dark:bg-slate-900"
          role="dialog"
          data-testid="evaluation-dataset-detail"
        >
          <div class="flex flex-wrap items-start justify-between gap-3">
            <div>
              <h3 class="text-base font-semibold text-slate-900 dark:text-slate-100">
                {{ t('evaluationPlatform.datasets.detailTitle') }}
                <span v-if="detail" class="ml-1 text-slate-500 dark:text-slate-400">· {{ detail.name }}</span>
              </h3>
              <p class="mt-1 text-xs text-slate-500 dark:text-slate-400">
                {{ t('evaluationPlatform.datasets.detailHint') }}
              </p>
            </div>
            <n-button secondary size="small" data-testid="evaluation-dataset-detail-close" @click="closeDetail">
              {{ t('evaluationPlatform.common.close') }}
            </n-button>
          </div>

          <div
            v-if="detailLoading"
            class="mt-3 flex items-center gap-2 text-sm text-slate-500 dark:text-slate-400"
            data-testid="evaluation-dataset-detail-loading"
          >
            <n-spin size="small" />
            <span>{{ t('evaluationPlatform.common.loading') }}</span>
          </div>

          <div
            v-else-if="detailError"
            class="mt-3 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300"
            data-testid="evaluation-dataset-detail-error"
          >
            <p class="font-medium">{{ t('evaluationPlatform.datasets.detailLoadFailed') }}</p>
            <p class="mt-1 font-mono text-xs">{{ detailError }}</p>
            <n-button
              secondary
              size="small"
              class="mt-2"
              data-testid="evaluation-dataset-detail-retry"
              @click="reloadDetail"
            >
              {{ t('evaluationPlatform.common.retry') }}
            </n-button>
          </div>

          <template v-else-if="detail">
            <div class="mt-3 flex flex-wrap gap-2">
              <n-button secondary size="small" data-testid="evaluation-case-add-open" @click="openAddCase">
                {{ t('evaluationPlatform.datasets.addCaseOpen') }}
              </n-button>
              <n-button secondary size="small" data-testid="evaluation-import-open" @click="openImport">
                {{ t('evaluationPlatform.datasets.importOpen') }}
              </n-button>
              <n-button secondary size="small" data-testid="evaluation-source-open" @click="openSource">
                {{ t('evaluationPlatform.datasets.sourceOpen') }}
              </n-button>
              <n-button secondary size="small" :loading="exportLoading === 'json'" data-testid="evaluation-export-json" @click="exportDataset('json')">
                {{ t('evaluationPlatform.datasets.exportJson') }}
              </n-button>
              <n-button secondary size="small" :loading="exportLoading === 'csv'" data-testid="evaluation-export-csv" @click="exportDataset('csv')">
                {{ t('evaluationPlatform.datasets.exportCsv') }}
              </n-button>
              <n-button type="primary" size="small" :loading="enqueueLoading" data-testid="evaluation-enqueue" @click="enqueueActiveDataset">
                {{ t('evaluationPlatform.datasets.enqueue') }}
              </n-button>
            </div>

            <p
              v-if="exportError"
              class="mt-2 text-xs text-red-600 dark:text-red-400"
              data-testid="evaluation-export-error"
            >
              {{ t('evaluationPlatform.datasets.exportFailed') }}：{{ exportError }}
            </p>
            <p
              v-if="detailNotice"
              class="mt-2 text-xs text-emerald-700 dark:text-emerald-500"
              data-testid="evaluation-dataset-detail-notice"
            >
              {{ detailNotice }}
            </p>

            <div class="mt-4 flex flex-wrap items-baseline justify-between gap-2">
              <h4 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
                {{ t('evaluationPlatform.datasets.casesTitle') }}
              </h4>
              <span class="text-xs text-slate-500 dark:text-slate-400">
                {{ t('evaluationPlatform.datasets.casesTotal', { total: casesTotal }) }}
              </span>
            </div>

            <div
              v-if="casesLoading"
              class="mt-2 flex items-center gap-2 text-sm text-slate-500 dark:text-slate-400"
              data-testid="evaluation-cases-loading"
            >
              <n-spin size="small" />
              <span>{{ t('evaluationPlatform.common.loading') }}</span>
            </div>

            <div
              v-else-if="casesError"
              class="mt-2 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300"
              data-testid="evaluation-cases-error"
            >
              <p class="font-medium">{{ t('evaluationPlatform.datasets.casesLoadFailed') }}</p>
              <p class="mt-1 font-mono text-xs">{{ casesError }}</p>
              <n-button
                secondary
                size="small"
                class="mt-2"
                data-testid="evaluation-cases-retry"
                @click="reloadDetail"
              >
                {{ t('evaluationPlatform.common.retry') }}
              </n-button>
            </div>

            <div
              v-else-if="cases.length === 0"
              class="mt-2 rounded-xl border border-dashed border-slate-200 px-6 py-8 text-center dark:border-slate-700"
              data-testid="evaluation-cases-empty"
            >
              <h5 class="text-sm font-semibold text-slate-800 dark:text-slate-100">
                {{ t('evaluationPlatform.datasets.casesEmpty') }}
              </h5>
              <p class="mt-1 text-xs text-slate-500 dark:text-slate-400">
                {{ t('evaluationPlatform.datasets.casesEmptyHint') }}
              </p>
              <n-button
                secondary
                size="small"
                class="mt-3"
                data-testid="evaluation-cases-empty-add"
                @click="openAddCase"
              >
                {{ t('evaluationPlatform.datasets.addCaseOpen') }}
              </n-button>
            </div>

            <div v-else class="mt-2 overflow-x-auto" data-testid="evaluation-cases-table">
              <table class="w-full border-collapse text-left text-xs">
                <thead>
                  <tr class="border-b border-slate-200 text-slate-500 dark:border-slate-700 dark:text-slate-400">
                    <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.datasets.caseColumns.key') }}</th>
                    <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.datasets.caseColumns.input') }}</th>
                    <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.datasets.caseColumns.expected') }}</th>
                    <th class="py-1.5 pr-3 font-medium">{{ t('evaluationPlatform.datasets.caseColumns.source') }}</th>
                    <th class="py-1.5 font-medium">{{ t('evaluationPlatform.datasets.caseColumns.tags') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr
                    v-for="row in cases"
                    :key="row.id"
                    class="border-b border-slate-100 align-top dark:border-slate-800"
                    :data-testid="`evaluation-case-row-${row.id}`"
                  >
                    <td class="max-w-[12rem] truncate py-1.5 pr-3 font-mono text-[11px] text-slate-600 dark:text-slate-300">
                      {{ row.case_key }}
                    </td>
                    <td class="max-w-xs truncate py-1.5 pr-3 text-slate-800 dark:text-slate-200">{{ row.input }}</td>
                    <td class="max-w-[12rem] truncate py-1.5 pr-3 text-slate-500 dark:text-slate-400">
                      {{ row.expected_output_preview ?? row.expected_output ?? t('evaluationPlatform.common.none') }}
                    </td>
                    <td class="py-1.5 pr-3 text-slate-600 dark:text-slate-300">
                      {{ t(`evaluationPlatform.datasets.caseSource.${row.source}`) }}
                    </td>
                    <td class="py-1.5 text-slate-500 dark:text-slate-400">{{ row.tags.join(', ') || t('evaluationPlatform.common.none') }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </template>
        </div>
      </div>

      <!-- 新建数据集 -->
      <div
        v-if="createDatasetOpen"
        class="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-slate-900/50 p-4"
        role="presentation"
      >
        <div class="w-full max-w-xl rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-700 dark:bg-slate-900" role="dialog" data-testid="evaluation-dataset-create-modal">
          <h3 class="text-base font-semibold text-slate-900 dark:text-slate-100">
            {{ t('evaluationPlatform.datasets.createTitle') }}
          </h3>
          <div class="mt-3 space-y-3">
            <label class="flex flex-col gap-1">
              <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.datasets.name') }}</span>
              <n-input
                v-model:value="datasetForm.name"
                :placeholder="t('evaluationPlatform.datasets.namePlaceholder')"
                :maxlength="200"
                :aria-label="t('evaluationPlatform.datasets.name')"
                data-testid="evaluation-dataset-name"
              />
            </label>
            <label class="flex flex-col gap-1">
              <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.datasets.description') }}</span>
              <n-input
                v-model:value="datasetForm.description"
                type="textarea"
                :rows="3"
                :placeholder="t('evaluationPlatform.datasets.descriptionPlaceholder')"
                :maxlength="2000"
                :aria-label="t('evaluationPlatform.datasets.description')"
                data-testid="evaluation-dataset-description"
              />
            </label>
            <div class="flex flex-col gap-1">
              <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.datasets.scope') }}</span>
              <n-select
                v-model:value="datasetForm.scope"
                :options="scopeOptions"
                :aria-label="t('evaluationPlatform.datasets.scope')"
                data-testid="evaluation-dataset-scope"
              />
            </div>
          </div>
          <p v-if="createDatasetError" class="mt-2 text-xs text-red-600 dark:text-red-400" data-testid="evaluation-dataset-create-error">
            {{ createDatasetError }}
          </p>
          <div class="mt-4 flex justify-end gap-2">
            <n-button secondary data-testid="evaluation-dataset-create-cancel" @click="createDatasetOpen = false">
              {{ t('evaluationPlatform.common.cancel') }}
            </n-button>
            <n-button type="primary" :loading="createDatasetLoading" data-testid="evaluation-dataset-create-submit" @click="submitDatasetCreate">
              {{ t('evaluationPlatform.datasets.createSubmit') }}
            </n-button>
          </div>
        </div>
      </div>

      <!-- 添加用例 -->
      <div
        v-if="caseFormOpen"
        class="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-slate-900/50 p-4"
        role="presentation"
      >
        <div class="w-full max-w-xl rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-700 dark:bg-slate-900" role="dialog" data-testid="evaluation-case-add-modal">
          <h3 class="text-base font-semibold text-slate-900 dark:text-slate-100">
            {{ t('evaluationPlatform.datasets.addCaseTitle') }}
          </h3>
          <div class="mt-3 space-y-3">
            <label class="flex flex-col gap-1">
              <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.datasets.caseKey') }}</span>
              <n-input
                v-model:value="caseForm.case_key"
                :placeholder="t('evaluationPlatform.datasets.caseKeyPlaceholder')"
                :maxlength="200"
                :aria-label="t('evaluationPlatform.datasets.caseKey')"
                data-testid="evaluation-case-key"
              />
            </label>
            <label class="flex flex-col gap-1">
              <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.datasets.caseInput') }}</span>
              <n-input
                v-model:value="caseForm.input"
                type="textarea"
                :rows="3"
                :placeholder="t('evaluationPlatform.datasets.caseInputPlaceholder')"
                :maxlength="20000"
                :aria-label="t('evaluationPlatform.datasets.caseInput')"
                data-testid="evaluation-case-input"
              />
            </label>
            <label class="flex flex-col gap-1">
              <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.datasets.caseExpected') }}</span>
              <n-input
                v-model:value="caseForm.expected_output"
                type="textarea"
                :rows="2"
                :maxlength="20000"
                :aria-label="t('evaluationPlatform.datasets.caseExpected')"
                data-testid="evaluation-case-expected"
              />
            </label>
            <label class="flex flex-col gap-1">
              <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.datasets.caseTags') }}</span>
              <n-input
                v-model:value="caseForm.tags"
                :placeholder="t('evaluationPlatform.datasets.caseTagsPlaceholder')"
                :aria-label="t('evaluationPlatform.datasets.caseTags')"
                data-testid="evaluation-case-tags"
              />
            </label>
            <div class="flex flex-col gap-1">
              <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.datasets.caseSourceLabel') }}</span>
              <n-select
                v-model:value="caseForm.source"
                :options="caseSourceOptions"
                :aria-label="t('evaluationPlatform.datasets.caseSourceLabel')"
                data-testid="evaluation-case-source"
              />
            </div>
          </div>
          <p v-if="caseFormError" class="mt-2 text-xs text-red-600 dark:text-red-400" data-testid="evaluation-case-add-error">
            {{ caseFormError }}
          </p>
          <div class="mt-4 flex justify-end gap-2">
            <n-button secondary data-testid="evaluation-case-add-cancel" @click="caseFormOpen = false">
              {{ t('evaluationPlatform.common.cancel') }}
            </n-button>
            <n-button type="primary" :loading="caseFormLoading" data-testid="evaluation-case-add-submit" @click="submitCase">
              {{ t('evaluationPlatform.datasets.addCaseSubmit') }}
            </n-button>
          </div>
        </div>
      </div>

      <!-- 导入用例 -->
      <div
        v-if="importOpen"
        class="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-slate-900/50 p-4"
        role="presentation"
      >
        <div class="w-full max-w-xl rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-700 dark:bg-slate-900" role="dialog" data-testid="evaluation-import-modal">
          <h3 class="text-base font-semibold text-slate-900 dark:text-slate-100">
            {{ t('evaluationPlatform.datasets.importTitle') }}
          </h3>
          <div class="mt-3 space-y-3">
            <div class="flex flex-col gap-1">
              <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.datasets.importFormat') }}</span>
              <n-select
                v-model:value="importForm.format"
                :options="importFormatOptions"
                :aria-label="t('evaluationPlatform.datasets.importFormat')"
                data-testid="evaluation-import-format"
              />
            </div>
            <label class="flex flex-col gap-1">
              <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.datasets.importContent') }}</span>
              <n-input
                v-model:value="importForm.content"
                type="textarea"
                :rows="8"
                :placeholder="t('evaluationPlatform.datasets.importContentPlaceholder')"
                :aria-label="t('evaluationPlatform.datasets.importContent')"
                data-testid="evaluation-import-content"
              />
            </label>
            <div class="flex flex-col gap-1">
              <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.datasets.importSource') }}</span>
              <n-select
                v-model:value="importForm.source"
                :options="caseSourceOptions"
                :aria-label="t('evaluationPlatform.datasets.importSource')"
                data-testid="evaluation-import-source"
              />
            </div>
          </div>
          <p v-if="importError" class="mt-2 text-xs text-red-600 dark:text-red-400" data-testid="evaluation-import-error">
            {{ importError }}
          </p>
          <p v-if="importNotice" class="mt-2 text-xs text-emerald-700 dark:text-emerald-500" data-testid="evaluation-import-notice">
            {{ importNotice }}
          </p>
          <div class="mt-4 flex justify-end gap-2">
            <n-button secondary data-testid="evaluation-import-cancel" @click="importOpen = false">
              {{ t('evaluationPlatform.common.cancel') }}
            </n-button>
            <n-button type="primary" :loading="importLoading" data-testid="evaluation-import-submit" @click="submitImport">
              {{ t('evaluationPlatform.datasets.importSubmit') }}
            </n-button>
          </div>
        </div>
      </div>

      <!-- 从来源加入 -->
      <div
        v-if="sourceOpen"
        class="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-slate-900/50 p-4"
        role="presentation"
      >
        <div class="w-full max-w-md rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-700 dark:bg-slate-900" role="dialog" data-testid="evaluation-source-modal">
          <h3 class="text-base font-semibold text-slate-900 dark:text-slate-100">
            {{ t('evaluationPlatform.datasets.sourceTitle') }}
          </h3>
          <div class="mt-3 space-y-3">
            <div class="flex flex-col gap-1">
              <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.datasets.sourceSource') }}</span>
              <n-select
                v-model:value="sourceForm.source"
                :options="sourceOptions"
                :aria-label="t('evaluationPlatform.datasets.sourceSource')"
                data-testid="evaluation-source-source"
              />
            </div>
            <label class="flex flex-col gap-1">
              <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.datasets.sourceLimit') }}</span>
              <n-input-number
                v-model:value="sourceForm.limit"
                :min="1"
                :max="1000"
                :precision="0"
                :aria-label="t('evaluationPlatform.datasets.sourceLimit')"
                data-testid="evaluation-source-limit"
              />
            </label>
          </div>
          <p v-if="sourceError" class="mt-2 text-xs text-red-600 dark:text-red-400" data-testid="evaluation-source-error">
            {{ sourceError }}
          </p>
          <p v-if="sourceNotice" class="mt-2 text-xs text-emerald-700 dark:text-emerald-500" data-testid="evaluation-source-notice">
            {{ sourceNotice }}
          </p>
          <div class="mt-4 flex justify-end gap-2">
            <n-button secondary data-testid="evaluation-source-cancel" @click="sourceOpen = false">
              {{ t('evaluationPlatform.common.cancel') }}
            </n-button>
            <n-button type="primary" :loading="sourceLoading" data-testid="evaluation-source-submit" @click="submitSource">
              {{ t('evaluationPlatform.datasets.sourceSubmit') }}
            </n-button>
          </div>
        </div>
      </div>

      <!-- 完成标注 -->
      <div
        v-if="completeOpen"
        class="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-slate-900/50 p-4"
        role="presentation"
      >
        <div class="w-full max-w-md rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-700 dark:bg-slate-900" role="dialog" data-testid="evaluation-complete-modal">
          <h3 class="text-base font-semibold text-slate-900 dark:text-slate-100">
            {{ t('evaluationPlatform.annotations.completeTitle') }}
          </h3>
          <div class="mt-3 space-y-3">
            <label class="flex flex-col gap-1">
              <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.annotations.label') }}</span>
              <n-input
                v-model:value="completeForm.label"
                :placeholder="t('evaluationPlatform.annotations.labelPlaceholder')"
                :maxlength="100"
                :aria-label="t('evaluationPlatform.annotations.label')"
                data-testid="evaluation-complete-label"
              />
            </label>
            <label class="flex flex-col gap-1">
              <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.annotations.score') }}</span>
              <n-input-number
                v-model:value="completeForm.score"
                :min="1"
                :max="5"
                :precision="0"
                clearable
                :aria-label="t('evaluationPlatform.annotations.score')"
                data-testid="evaluation-complete-score"
              />
            </label>
            <label class="flex flex-col gap-1">
              <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.annotations.notes') }}</span>
              <n-input
                v-model:value="completeForm.notes"
                type="textarea"
                :rows="3"
                :maxlength="2000"
                :aria-label="t('evaluationPlatform.annotations.notes')"
                data-testid="evaluation-complete-notes"
              />
            </label>
          </div>
          <p v-if="completeError" class="mt-2 text-xs text-red-600 dark:text-red-400" data-testid="evaluation-complete-error">
            {{ completeError }}
          </p>
          <div class="mt-4 flex justify-end gap-2">
            <n-button secondary data-testid="evaluation-complete-cancel" @click="completeOpen = false">
              {{ t('evaluationPlatform.common.cancel') }}
            </n-button>
            <n-button type="primary" :loading="completeLoading" data-testid="evaluation-complete-submit" @click="submitComplete">
              {{ t('evaluationPlatform.annotations.completeSubmit') }}
            </n-button>
          </div>
        </div>
      </div>

      <!-- 跳过标注 -->
      <div
        v-if="skipOpen"
        class="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-slate-900/50 p-4"
        role="presentation"
      >
        <div class="w-full max-w-md rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-700 dark:bg-slate-900" role="dialog" data-testid="evaluation-skip-modal">
          <h3 class="text-base font-semibold text-slate-900 dark:text-slate-100">
            {{ t('evaluationPlatform.annotations.skipTitle') }}
          </h3>
          <label class="mt-3 flex flex-col gap-1">
            <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.annotations.skipNotes') }}</span>
            <n-input
              v-model:value="skipForm.notes"
              type="textarea"
              :rows="3"
              :maxlength="2000"
              :aria-label="t('evaluationPlatform.annotations.skipNotes')"
              data-testid="evaluation-skip-notes"
            />
          </label>
          <p v-if="skipError" class="mt-2 text-xs text-red-600 dark:text-red-400" data-testid="evaluation-skip-error">
            {{ skipError }}
          </p>
          <div class="mt-4 flex justify-end gap-2">
            <n-button secondary data-testid="evaluation-skip-cancel" @click="skipOpen = false">
              {{ t('evaluationPlatform.common.cancel') }}
            </n-button>
            <n-button type="primary" :loading="skipLoading" data-testid="evaluation-skip-submit" @click="submitSkip">
              {{ t('evaluationPlatform.annotations.skipSubmit') }}
            </n-button>
          </div>
        </div>
      </div>

      <!-- 新建实验 -->
      <div
        v-if="experimentCreateOpen"
        class="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-slate-900/50 p-4"
        role="presentation"
      >
        <div class="max-h-[85vh] w-full max-w-3xl overflow-y-auto rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-700 dark:bg-slate-900" role="dialog" data-testid="evaluation-experiment-create-modal">
          <h3 class="text-base font-semibold text-slate-900 dark:text-slate-100">
            {{ t('evaluationPlatform.experiments.createTitle') }}
          </h3>
          <div class="mt-3 space-y-3">
            <label class="flex flex-col gap-1">
              <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.experiments.name') }}</span>
              <n-input
                v-model:value="experimentForm.name"
                :placeholder="t('evaluationPlatform.experiments.namePlaceholder')"
                :maxlength="200"
                :aria-label="t('evaluationPlatform.experiments.name')"
                data-testid="evaluation-experiment-name"
              />
            </label>
            <div class="flex flex-col gap-1">
              <span class="text-xs font-medium text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.experiments.dataset') }}</span>
              <n-select
                v-model:value="experimentForm.dataset_id"
                :options="experimentDatasetOptions"
                :placeholder="t('evaluationPlatform.experiments.datasetPlaceholder')"
                :aria-label="t('evaluationPlatform.experiments.dataset')"
                data-testid="evaluation-experiment-dataset"
              />
            </div>

            <div class="grid gap-3 md:grid-cols-2">
              <div
                v-for="(config, index) in experimentConfigs"
                :key="CONFIG_KEYS[index]"
                class="rounded-lg border border-slate-200 p-3 dark:border-slate-700"
                :data-testid="`evaluation-experiment-config-${CONFIG_KEYS[index]}`"
              >
                <h4 class="text-sm font-semibold text-slate-900 dark:text-slate-100">
                  {{ CONFIG_KEYS[index] === 'a' ? t('evaluationPlatform.experiments.configA') : t('evaluationPlatform.experiments.configB') }}
                </h4>
                <div class="mt-2 space-y-2">
                  <div class="flex flex-col gap-1">
                    <span class="text-xs text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.experiments.retriever') }}</span>
                    <n-select
                      v-model:value="config.retriever"
                      :options="retrieverOptions"
                      size="small"
                      :aria-label="`${t('evaluationPlatform.experiments.retriever')} ${CONFIG_KEYS[index]}`"
                      :data-testid="`evaluation-experiment-config-${CONFIG_KEYS[index]}-retriever`"
                    />
                  </div>
                  <label class="flex items-center justify-between gap-2">
                    <span class="text-xs text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.experiments.rerank') }}</span>
                    <n-switch
                      v-model:checked="config.rerank"
                      size="small"
                      :aria-label="`${t('evaluationPlatform.experiments.rerank')} ${CONFIG_KEYS[index]}`"
                      :data-testid="`evaluation-experiment-config-${CONFIG_KEYS[index]}-rerank`"
                    />
                  </label>
                  <label class="flex flex-col gap-1">
                    <span class="text-xs text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.experiments.prompt') }}</span>
                    <n-input
                      v-model:value="config.prompt"
                      type="textarea"
                      :rows="2"
                      :placeholder="t('evaluationPlatform.experiments.promptPlaceholder')"
                      size="small"
                      :aria-label="`${t('evaluationPlatform.experiments.prompt')} ${CONFIG_KEYS[index]}`"
                      :data-testid="`evaluation-experiment-config-${CONFIG_KEYS[index]}-prompt`"
                    />
                  </label>
                  <label class="flex flex-col gap-1">
                    <span class="text-xs text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.experiments.model') }}</span>
                    <n-input
                      v-model:value="config.model"
                      size="small"
                      :maxlength="100"
                      :aria-label="`${t('evaluationPlatform.experiments.model')} ${CONFIG_KEYS[index]}`"
                      :data-testid="`evaluation-experiment-config-${CONFIG_KEYS[index]}-model`"
                    />
                  </label>
                  <div class="flex flex-col gap-1">
                    <span class="text-xs text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.experiments.mode') }}</span>
                    <n-select
                      v-model:value="config.mode"
                      :options="modeOptions"
                      size="small"
                      :aria-label="`${t('evaluationPlatform.experiments.mode')} ${CONFIG_KEYS[index]}`"
                      :data-testid="`evaluation-experiment-config-${CONFIG_KEYS[index]}-mode`"
                    />
                  </div>
                  <div class="grid grid-cols-2 gap-2">
                    <label class="flex flex-col gap-1">
                      <span class="text-xs text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.experiments.priceIn') }}</span>
                      <n-input-number
                        v-model:value="config.price_per_1k_input"
                        :min="0"
                        :max="1000"
                        :step="0.001"
                        size="small"
                        :aria-label="`${t('evaluationPlatform.experiments.priceIn')} ${CONFIG_KEYS[index]}`"
                        :data-testid="`evaluation-experiment-config-${CONFIG_KEYS[index]}-price-in`"
                      />
                    </label>
                    <label class="flex flex-col gap-1">
                      <span class="text-xs text-slate-600 dark:text-slate-400">{{ t('evaluationPlatform.experiments.priceOut') }}</span>
                      <n-input-number
                        v-model:value="config.price_per_1k_output"
                        :min="0"
                        :max="1000"
                        :step="0.001"
                        size="small"
                        :aria-label="`${t('evaluationPlatform.experiments.priceOut')} ${CONFIG_KEYS[index]}`"
                        :data-testid="`evaluation-experiment-config-${CONFIG_KEYS[index]}-price-out`"
                      />
                    </label>
                  </div>
                </div>
              </div>
            </div>
          </div>
          <p v-if="experimentCreateError" class="mt-2 text-xs text-red-600 dark:text-red-400" data-testid="evaluation-experiment-create-error">
            {{ experimentCreateError }}
          </p>
          <div class="mt-4 flex justify-end gap-2">
            <n-button secondary data-testid="evaluation-experiment-create-cancel" @click="experimentCreateOpen = false">
              {{ t('evaluationPlatform.common.cancel') }}
            </n-button>
            <n-button type="primary" :loading="experimentCreateLoading" data-testid="evaluation-experiment-create-submit" @click="submitExperiment">
              {{ t('evaluationPlatform.experiments.createSubmit') }}
            </n-button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  NAlert,
  NButton,
  NCheckbox,
  NIcon,
  NInput,
  NInputNumber,
  NSelect,
  NSpin,
  NSwitch,
  NTag
} from 'naive-ui'
import { DocumentTextOutline } from '@vicons/ionicons5'
import PageBreadcrumb from '@/components/common/PageBreadcrumb.vue'
import {
  evaluationApi,
  type AnnotationStatus,
  type CaseSource,
  type DatasetScope,
  type EvalAnnotation,
  type EvalAnnotationClaimResult,
  type EvalAnnotationList,
  type EvalAnnotationListParams,
  type EvalAnnotationStats,
  type EvalCaseList,
  type EvalDataset,
  type EvalDatasetCase,
  type EvalDatasetDetail,
  type EvalDatasetFromSourcePayload,
  type EvalDatasetList,
  type EvalExperiment,
  type EvalExperimentComparison,
  type EvalExperimentComparisonResponse,
  type EvalExperimentConfig,
  type EvalExperimentDetail,
  type EvalExperimentList,
  type EvalExperimentListParams,
  type EvalImportResult,
  type EvalOnlineSample,
  type EvalPromoteResult,
  type EvalRegressionAlert,
  type EvalRegressionAlertList,
  type EvalRegressionCheckResult,
  type EvalSampleList,
  type EvalSampleListParams,
  type EvalSamplingDashboard,
  type EvalSamplingDashboardParams,
  type EvalSamplingSettings,
  type EvalSamplingSettingsPayload,
  type EvalVariantAggregate,
  type ExperimentVariant,
  type ImportFormat,
  type RegressionMetric,
  type RetrieverKind,
  type SampleStatus,
  type SampleSource,
  type SamplingSource
} from '@/api/evaluation'
import { apiUnwrap } from '@/utils/apiUnwrap'
import { parseApiDate } from '@/utils/format'

const { t, locale } = useI18n()

type TabKey = 'datasets' | 'annotations' | 'sampling' | 'experiments'
type AnnotationStatusFilter = 'all' | AnnotationStatus
type SampleStatusFilter = 'all' | SampleStatus
type SourceImportKind = 'golden' | 'badcase' | 'online'

const TABS: Array<{ key: TabKey; label: string }> = [
  { key: 'datasets', label: 'evaluationPlatform.tabs.datasets' },
  { key: 'annotations', label: 'evaluationPlatform.tabs.annotations' },
  { key: 'sampling', label: 'evaluationPlatform.tabs.sampling' },
  { key: 'experiments', label: 'evaluationPlatform.tabs.experiments' }
]
const STAT_KEYS = ['pending', 'claimed', 'done', 'skip', 'total'] as const
const VARIANT_KEYS: ExperimentVariant[] = ['a', 'b']
const CONFIG_KEYS = ['a', 'b'] as const

const activeTab = ref<TabKey>('datasets')
const refreshing = ref(false)

function errorMessage(err: unknown): string {
  const candidate = err as {
    response?: { data?: unknown }
    message?: string
  }
  const data = candidate?.response?.data
  if (data && typeof data === 'object') {
    const detail = (data as Record<string, unknown>).detail
    const message = (data as Record<string, unknown>).message
    const raw = detail ?? message
    if (typeof raw === 'string' && raw.trim()) return raw
    if (Array.isArray(raw)) {
      const messages = raw
        .map((item) =>
          item && typeof item === 'object' && 'msg' in item
            ? String((item as Record<string, unknown>).msg)
            : String(item)
        )
        .filter(Boolean)
      if (messages.length > 0) return messages.join('; ')
    }
  }
  if (candidate?.message) return candidate.message
  return t('evaluationPlatform.common.loadFailed')
}

function formatDate(value: string | null | undefined): string {
  const date = parseApiDate(value)
  if (!date) return t('evaluationPlatform.common.none')
  return date.toLocaleString(locale.value)
}

function formatPercent(value: number | null | undefined): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return t('evaluationPlatform.common.none')
  return `${(value * 100).toFixed(1)}%`
}

function formatLatency(value: number | null | undefined): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return t('evaluationPlatform.common.none')
  return `${value.toFixed(1)} ms`
}

function formatCost(value: number | null | undefined): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return t('evaluationPlatform.common.none')
  return `$${value.toFixed(4)}`
}

function formatScore(value: number | null | undefined): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return t('evaluationPlatform.common.none')
  return value.toFixed(4)
}

function samplePreview(payload: unknown): string {
  let text: string
  if (typeof payload === 'string') {
    text = payload
  } else {
    try {
      text = JSON.stringify(payload)
    } catch {
      text = String(payload)
    }
  }
  if (!text) return t('evaluationPlatform.sampling.payloadEmpty')
  return text.length > 140 ? `${text.slice(0, 140)}…` : text
}

// ── 数据集 ────────────────────────────────────────────────────────────────
const datasets = ref<EvalDataset[]>([])
const datasetsTotal = ref(0)
const datasetsLoading = ref(false)
const datasetsError = ref<string | null>(null)
const datasetNotice = ref<string | null>(null)

const scopeOptions = computed(() => [
  { label: t('evaluationPlatform.datasets.scopeOptions.org'), value: 'org' },
  { label: t('evaluationPlatform.datasets.scopeOptions.personal'), value: 'personal' }
])
const caseSourceOptions = computed(() => [
  { label: t('evaluationPlatform.datasets.caseSource.custom'), value: 'custom' },
  { label: t('evaluationPlatform.datasets.caseSource.golden'), value: 'golden' },
  { label: t('evaluationPlatform.datasets.caseSource.badcase'), value: 'badcase' },
  { label: t('evaluationPlatform.datasets.caseSource.online'), value: 'online' }
])
const importFormatOptions = computed(() => [
  { label: t('evaluationPlatform.datasets.importFormatOptions.json'), value: 'json' },
  { label: t('evaluationPlatform.datasets.importFormatOptions.csv'), value: 'csv' }
])
const sourceOptions = computed(() => [
  { label: t('evaluationPlatform.datasets.sourceSourceOptions.golden'), value: 'golden' },
  { label: t('evaluationPlatform.datasets.sourceSourceOptions.badcase'), value: 'badcase' },
  { label: t('evaluationPlatform.datasets.sourceSourceOptions.online'), value: 'online' }
])
const datasetOptions = computed(() =>
  datasets.value.map((row) => ({ label: row.name, value: row.id }))
)
const annotationDatasetOptions = computed(() => [
  { label: t('evaluationPlatform.annotations.datasetFilterAll'), value: 0 },
  ...datasetOptions.value
])
const samplingSourceOptions = computed(() => [
  { label: t('evaluationPlatform.sampling.sourceOptions.any'), value: 'any' },
  { label: t('evaluationPlatform.sampling.sourceOptions.run'), value: 'run' },
  { label: t('evaluationPlatform.sampling.sourceOptions.chat'), value: 'chat' },
  { label: t('evaluationPlatform.sampling.sourceOptions.agent'), value: 'agent' },
  { label: t('evaluationPlatform.sampling.sourceOptions.workflow'), value: 'workflow' },
  { label: t('evaluationPlatform.sampling.sourceOptions.public_kb'), value: 'public_kb' }
])
const regressionMetricOptions = computed(() => [
  { label: t('evaluationPlatform.sampling.dashboard.metrics.auto_score'), value: 'auto_score' },
  { label: t('evaluationPlatform.sampling.dashboard.metrics.manual_score'), value: 'manual_score' },
  {
    label: t('evaluationPlatform.sampling.dashboard.metrics.completion_rate'),
    value: 'completion_rate'
  }
])
const samplingTargetOptions = computed(() => [
  { label: t('evaluationPlatform.sampling.targetDatasetNone'), value: 0 },
  ...datasetOptions.value
])
const experimentDatasetOptions = computed(() => datasetOptions.value)

function datasetName(datasetId: number): string {
  const found = datasets.value.find((row) => row.id === datasetId)
  return found ? found.name : `#${datasetId}`
}

async function loadDatasets(): Promise<void> {
  datasetsLoading.value = true
  datasetsError.value = null
  try {
    const res = await evaluationApi.listDatasets({ page: 1, page_size: 20 })
    const data = apiUnwrap<EvalDatasetList>(res)
    datasets.value = data?.items ?? []
    datasetsTotal.value = data?.total ?? datasets.value.length
  } catch (err) {
    datasetsError.value = errorMessage(err)
    datasets.value = []
    datasetsTotal.value = 0
  } finally {
    datasetsLoading.value = false
  }
}

// 新建数据集
const createDatasetOpen = ref(false)
const createDatasetLoading = ref(false)
const createDatasetError = ref<string | null>(null)
const datasetForm = reactive({
  name: '',
  description: '',
  scope: 'org' as DatasetScope
})

function openCreateDataset(): void {
  datasetForm.name = ''
  datasetForm.description = ''
  datasetForm.scope = 'org'
  createDatasetError.value = null
  createDatasetOpen.value = true
}

async function submitDatasetCreate(): Promise<void> {
  const name = datasetForm.name.trim()
  if (!name) {
    createDatasetError.value = t('evaluationPlatform.datasets.nameRequired')
    return
  }
  createDatasetLoading.value = true
  createDatasetError.value = null
  try {
    await evaluationApi.createDataset({
      name,
      description: datasetForm.description.trim() || null,
      scope: datasetForm.scope
    })
    createDatasetOpen.value = false
    datasetNotice.value = t('evaluationPlatform.datasets.created')
    await loadDatasets()
  } catch (err) {
    createDatasetError.value = errorMessage(err)
  } finally {
    createDatasetLoading.value = false
  }
}

// 数据集详情 / 用例
const detailOpen = ref(false)
const detailLoading = ref(false)
const detailError = ref<string | null>(null)
const detail = ref<EvalDatasetDetail | null>(null)
const activeDatasetId = ref<number | null>(null)
const cases = ref<EvalDatasetCase[]>([])
const casesTotal = ref(0)
const casesLoading = ref(false)
const casesError = ref<string | null>(null)
const detailNotice = ref<string | null>(null)
const exportLoading = ref<ImportFormat | null>(null)
const exportError = ref<string | null>(null)
const enqueueLoading = ref(false)

async function loadDatasetDetail(datasetId: number): Promise<void> {
  activeDatasetId.value = datasetId
  detailLoading.value = true
  detailError.value = null
  casesLoading.value = true
  casesError.value = null
  try {
    const res = await evaluationApi.getDataset(datasetId)
    detail.value = apiUnwrap<EvalDatasetDetail>(res) ?? null
  } catch (err) {
    detail.value = null
    detailError.value = errorMessage(err)
  } finally {
    detailLoading.value = false
  }
  try {
    const res = await evaluationApi.listCases(datasetId, { page: 1, page_size: 50 })
    const data = apiUnwrap<EvalCaseList>(res)
    cases.value = data?.items ?? []
    casesTotal.value = data?.total ?? cases.value.length
  } catch (err) {
    cases.value = []
    casesTotal.value = 0
    casesError.value = errorMessage(err)
  } finally {
    casesLoading.value = false
  }
}

function openDataset(row: EvalDataset): void {
  detailOpen.value = true
  detailNotice.value = null
  exportError.value = null
  void loadDatasetDetail(row.id)
}

function closeDetail(): void {
  detailOpen.value = false
  detail.value = null
  cases.value = []
  detailNotice.value = null
  exportError.value = null
}

function reloadDetail(): void {
  if (activeDatasetId.value !== null) {
    void loadDatasetDetail(activeDatasetId.value)
  }
}

async function refreshCases(): Promise<void> {
  if (activeDatasetId.value === null) return
  await loadDatasetDetail(activeDatasetId.value)
  await loadDatasets()
}

function triggerBlobDownload(blob: Blob, filename: string): void {
  if (typeof URL === 'undefined' || typeof URL.createObjectURL !== 'function') return
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  URL.revokeObjectURL(url)
}

async function exportDataset(format: ImportFormat): Promise<void> {
  if (activeDatasetId.value === null) return
  exportLoading.value = format
  exportError.value = null
  try {
    const res = await evaluationApi.exportDataset(activeDatasetId.value, format)
    const mediaType = format === 'csv' ? 'text/csv;charset=utf-8' : 'application/json;charset=utf-8'
    triggerBlobDownload(
      new Blob([res.data], { type: mediaType }),
      `eval-dataset-${activeDatasetId.value}.${format}`
    )
  } catch (err) {
    exportError.value = errorMessage(err)
  } finally {
    exportLoading.value = null
  }
}

async function enqueueActiveDataset(): Promise<void> {
  if (activeDatasetId.value === null) return
  enqueueLoading.value = true
  detailNotice.value = null
  try {
    const res = await evaluationApi.enqueueDataset(activeDatasetId.value)
    const data = apiUnwrap<{ dataset_id: number; created: number }>(res)
    detailNotice.value = t('evaluationPlatform.datasets.enqueueDone', {
      created: data?.created ?? 0
    })
    await loadDatasets()
  } catch (err) {
    detailNotice.value = `${t('evaluationPlatform.datasets.enqueueFailed')}：${errorMessage(err)}`
  } finally {
    enqueueLoading.value = false
  }
}

// 添加用例
const caseFormOpen = ref(false)
const caseFormLoading = ref(false)
const caseFormError = ref<string | null>(null)
const caseForm = reactive({
  case_key: '',
  input: '',
  expected_output: '',
  tags: '',
  source: 'custom' as CaseSource
})

function openAddCase(): void {
  caseForm.case_key = ''
  caseForm.input = ''
  caseForm.expected_output = ''
  caseForm.tags = ''
  caseForm.source = 'custom'
  caseFormError.value = null
  caseFormOpen.value = true
}

async function submitCase(): Promise<void> {
  if (activeDatasetId.value === null) return
  const input = caseForm.input.trim()
  if (!input) {
    caseFormError.value = t('evaluationPlatform.datasets.caseInputRequired')
    return
  }
  caseFormLoading.value = true
  caseFormError.value = null
  try {
    await evaluationApi.createCase(activeDatasetId.value, {
      case_key: caseForm.case_key.trim() || null,
      input,
      expected_output: caseForm.expected_output.trim() || null,
      tags: caseForm.tags
        .split(',')
        .map((tag) => tag.trim())
        .filter(Boolean),
      source: caseForm.source
    })
    caseFormOpen.value = false
    detailNotice.value = t('evaluationPlatform.datasets.caseAdded')
    await refreshCases()
  } catch (err) {
    caseFormError.value = errorMessage(err)
  } finally {
    caseFormLoading.value = false
  }
}

// 导入
const importOpen = ref(false)
const importLoading = ref(false)
const importError = ref<string | null>(null)
const importNotice = ref<string | null>(null)
const importForm = reactive({
  format: 'json' as ImportFormat,
  content: '',
  source: 'custom' as CaseSource
})

function openImport(): void {
  importForm.format = 'json'
  importForm.content = ''
  importForm.source = 'custom'
  importError.value = null
  importNotice.value = null
  importOpen.value = true
}

async function submitImport(): Promise<void> {
  if (activeDatasetId.value === null) return
  if (!importForm.content.trim()) {
    importError.value = t('evaluationPlatform.datasets.importContentRequired')
    return
  }
  importLoading.value = true
  importError.value = null
  importNotice.value = null
  try {
    const res = await evaluationApi.importCases(activeDatasetId.value, {
      format: importForm.format,
      content: importForm.content,
      source: importForm.source
    })
    const data = apiUnwrap<EvalImportResult>(res)
    importNotice.value = t('evaluationPlatform.datasets.importResult', {
      imported: data?.imported ?? 0,
      skipped: data?.skipped ?? 0,
      failed: data?.failed ?? 0,
      total: data?.total ?? 0
    })
    await refreshCases()
  } catch (err) {
    importError.value = errorMessage(err)
  } finally {
    importLoading.value = false
  }
}

// 从来源加入
const sourceOpen = ref(false)
const sourceLoading = ref(false)
const sourceError = ref<string | null>(null)
const sourceNotice = ref<string | null>(null)
const sourceForm = reactive({
  source: 'golden' as SourceImportKind,
  limit: 200
})

function openSource(): void {
  sourceForm.source = 'golden'
  sourceForm.limit = 200
  sourceError.value = null
  sourceNotice.value = null
  sourceOpen.value = true
}

async function submitSource(): Promise<void> {
  if (activeDatasetId.value === null) return
  sourceLoading.value = true
  sourceError.value = null
  sourceNotice.value = null
  const payload: EvalDatasetFromSourcePayload = {
    source: sourceForm.source,
    limit: sourceForm.limit
  }
  try {
    const res = await evaluationApi.importFromSource(activeDatasetId.value, payload)
    const data = apiUnwrap<{ imported: number; skipped: number; failed: number }>(res)
    sourceNotice.value = t('evaluationPlatform.datasets.sourceResult', {
      imported: data?.imported ?? 0,
      skipped: data?.skipped ?? 0,
      failed: data?.failed ?? 0
    })
    await refreshCases()
  } catch (err) {
    sourceError.value = errorMessage(err)
  } finally {
    sourceLoading.value = false
  }
}

// ── 标注队列 ──────────────────────────────────────────────────────────────
const annotations = ref<EvalAnnotation[]>([])
const annotationTotal = ref(0)
const annotationStats = ref<EvalAnnotationStats | null>(null)
const annotationsLoading = ref(false)
const annotationsError = ref<string | null>(null)
const annotationNotice = ref<string | null>(null)
const annotationDatasetId = ref(0)
const annotationStatus = ref<AnnotationStatusFilter>('all')
const claimLimit = ref(10)
const claiming = ref(false)

const annotationStatusOptions = computed(() => [
  { label: t('evaluationPlatform.annotations.statusOptions.all'), value: 'all' },
  { label: t('evaluationPlatform.annotations.statusOptions.pending'), value: 'pending' },
  { label: t('evaluationPlatform.annotations.statusOptions.done'), value: 'done' },
  { label: t('evaluationPlatform.annotations.statusOptions.skip'), value: 'skip' }
])

async function loadAnnotations(): Promise<void> {
  annotationsLoading.value = true
  annotationsError.value = null
  try {
    const params: EvalAnnotationListParams = { page: 1, page_size: 20 }
    if (annotationDatasetId.value > 0) params.dataset_id = annotationDatasetId.value
    if (annotationStatus.value !== 'all') params.status = annotationStatus.value
    const [listRes, statsRes] = await Promise.all([
      evaluationApi.listAnnotations(params),
      evaluationApi.annotationStats(annotationDatasetId.value > 0 ? annotationDatasetId.value : null)
    ])
    const list = apiUnwrap<EvalAnnotationList>(listRes)
    annotations.value = list?.items ?? []
    annotationTotal.value = list?.total ?? annotations.value.length
    annotationStats.value = apiUnwrap<EvalAnnotationStats>(statsRes) ?? null
  } catch (err) {
    annotationsError.value = errorMessage(err)
    annotations.value = []
    annotationTotal.value = 0
    annotationStats.value = null
  } finally {
    annotationsLoading.value = false
  }
}

async function claimAnnotations(): Promise<void> {
  claiming.value = true
  annotationNotice.value = null
  annotationsError.value = null
  try {
    const res = await evaluationApi.claimAnnotations({
      dataset_id: annotationDatasetId.value > 0 ? annotationDatasetId.value : null,
      limit: claimLimit.value
    })
    const data = apiUnwrap<EvalAnnotationClaimResult>(res)
    annotationNotice.value = t('evaluationPlatform.annotations.claimed', {
      count: data?.claimed ?? 0
    })
    await loadAnnotations()
  } catch (err) {
    annotationsError.value = `${t('evaluationPlatform.annotations.claimFailed')}：${errorMessage(err)}`
  } finally {
    claiming.value = false
  }
}

// 完成标注
const completeOpen = ref(false)
const completeLoading = ref(false)
const completeError = ref<string | null>(null)
const completeTarget = ref<EvalAnnotation | null>(null)
const completeForm = reactive({
  label: '',
  score: 3 as number | null,
  notes: ''
})

function openComplete(row: EvalAnnotation): void {
  completeTarget.value = row
  completeForm.label = row.label ?? ''
  completeForm.score = row.score ?? 3
  completeForm.notes = row.notes ?? ''
  completeError.value = null
  completeOpen.value = true
}

async function submitComplete(): Promise<void> {
  const target = completeTarget.value
  if (!target) return
  const label = completeForm.label.trim()
  if (!label) {
    completeError.value = t('evaluationPlatform.annotations.labelRequired')
    return
  }
  completeLoading.value = true
  completeError.value = null
  try {
    await evaluationApi.completeAnnotation(target.id, {
      label,
      score: completeForm.score,
      notes: completeForm.notes.trim() || null
    })
    completeOpen.value = false
    annotationNotice.value = t('evaluationPlatform.annotations.completed')
    await loadAnnotations()
  } catch (err) {
    completeError.value = errorMessage(err)
  } finally {
    completeLoading.value = false
  }
}

// 跳过标注
const skipOpen = ref(false)
const skipLoading = ref(false)
const skipError = ref<string | null>(null)
const skipTarget = ref<EvalAnnotation | null>(null)
const skipForm = reactive({ notes: '' })

function openSkip(row: EvalAnnotation): void {
  skipTarget.value = row
  skipForm.notes = ''
  skipError.value = null
  skipOpen.value = true
}

async function submitSkip(): Promise<void> {
  const target = skipTarget.value
  if (!target) return
  skipLoading.value = true
  skipError.value = null
  try {
    await evaluationApi.skipAnnotation(target.id, {
      notes: skipForm.notes.trim() || null
    })
    skipOpen.value = false
    annotationNotice.value = t('evaluationPlatform.annotations.skipped')
    await loadAnnotations()
  } catch (err) {
    skipError.value = errorMessage(err)
  } finally {
    skipLoading.value = false
  }
}

// ── 在线采样 ──────────────────────────────────────────────────────────────
const samplingSettingsLoading = ref(false)
const samplingSettingsError = ref<string | null>(null)
const samplingSaving = ref(false)
const samplingNotice = ref<string | null>(null)
const samplingForm = reactive({
  enabled: false,
  sample_rate: 0,
  max_per_day: 200,
  retention_days: 30,
  source: 'any' as SamplingSource,
  target_dataset_id: 0,
  regression_alert_enabled: false,
  regression_metric: 'auto_score' as RegressionMetric,
  regression_threshold: 0.1,
  regression_min_samples: 5,
  regression_window_hours: 24,
  regression_baseline_hours: 168
})

const samples = ref<EvalOnlineSample[]>([])
const samplesTotal = ref(0)
const samplesLoading = ref(false)
const samplesError = ref<string | null>(null)
const samplesNotice = ref<string | null>(null)
const sampleStatus = ref<SampleStatusFilter>('all')
const selectedSampleIds = ref<number[]>([])
const promoteDatasetId = ref(0)
const promoting = ref(false)
const promoteError = ref<string | null>(null)

const sampleStatusOptions = computed(() => [
  { label: t('evaluationPlatform.sampling.statusOptions.all'), value: 'all' },
  { label: t('evaluationPlatform.sampling.statusOptions.pending'), value: 'pending' },
  { label: t('evaluationPlatform.sampling.statusOptions.labeled'), value: 'labeled' },
  { label: t('evaluationPlatform.sampling.statusOptions.discarded'), value: 'discarded' }
])

// 在线评测看板与回归告警
const dashboard = ref<EvalSamplingDashboard | null>(null)
const dashboardLoading = ref(false)
const dashboardError = ref<string | null>(null)
const dashboardWindowDays = ref(7)
const dashboardSource = ref<'all' | SampleSource>('all')
const dashboardDatasetId = ref(0)
const dashboardNotice = ref<string | null>(null)
const alertChecking = ref(false)
const regressionAlerts = ref<EvalRegressionAlert[]>([])

const dashboardWindowOptions = computed(() => [
  { label: t('evaluationPlatform.sampling.dashboard.windowOptions.d1'), value: 1 },
  { label: t('evaluationPlatform.sampling.dashboard.windowOptions.d7'), value: 7 },
  { label: t('evaluationPlatform.sampling.dashboard.windowOptions.d30'), value: 30 }
])
const dashboardSourceOptions = computed(() => [
  { label: t('evaluationPlatform.sampling.sourceOptions.any'), value: 'all' },
  ...samplingSourceOptions.value.filter((item) => item.value !== 'any')
])
const dashboardDatasetOptions = computed(() => [
  { label: t('evaluationPlatform.sampling.dashboard.allDatasets'), value: 0 },
  ...datasetOptions.value
])

async function loadDashboard(): Promise<void> {
  dashboardLoading.value = true
  dashboardError.value = null
  try {
    const params: EvalSamplingDashboardParams = { window_days: dashboardWindowDays.value }
    if (dashboardSource.value !== 'all') params.source = dashboardSource.value
    if (dashboardDatasetId.value > 0) params.dataset_id = dashboardDatasetId.value
    const res = await evaluationApi.getSamplingDashboard(params)
    dashboard.value = apiUnwrap<EvalSamplingDashboard>(res) ?? null
  } catch (err) {
    dashboardError.value = errorMessage(err)
    dashboard.value = null
  } finally {
    dashboardLoading.value = false
  }
}

async function loadRegressionAlerts(): Promise<void> {
  try {
    const res = await evaluationApi.listRegressionAlerts(20)
    const data = apiUnwrap<EvalRegressionAlertList>(res)
    regressionAlerts.value = data?.items ?? []
  } catch {
    regressionAlerts.value = []
  }
}

async function checkRegressionAlert(): Promise<void> {
  alertChecking.value = true
  dashboardNotice.value = null
  try {
    const payload: { source?: SampleSource; dataset_id?: number } = {}
    if (dashboardSource.value !== 'all') payload.source = dashboardSource.value
    if (dashboardDatasetId.value > 0) payload.dataset_id = dashboardDatasetId.value
    const res = await evaluationApi.checkRegressionAlert(payload)
    const data = apiUnwrap<EvalRegressionCheckResult>(res)
    const status = data?.status ?? 'ok'
    dashboardNotice.value = t(`evaluationPlatform.sampling.dashboard.checkResult.${status}`)
    await Promise.all([loadRegressionAlerts(), loadDashboard()])
  } catch (err) {
    dashboardError.value = errorMessage(err)
  } finally {
    alertChecking.value = false
  }
}

function applySamplingSettings(settings: EvalSamplingSettings | null): void {
  samplingForm.enabled = settings?.enabled ?? false
  samplingForm.sample_rate = settings?.sample_rate ?? 0
  samplingForm.max_per_day = settings?.max_per_day ?? 200
  samplingForm.retention_days = settings?.retention_days ?? 30
  samplingForm.source = settings?.source ?? 'any'
  samplingForm.target_dataset_id = settings?.target_dataset_id ?? 0
  samplingForm.regression_alert_enabled = settings?.regression_alert_enabled ?? false
  samplingForm.regression_metric = settings?.regression_metric ?? 'auto_score'
  samplingForm.regression_threshold = settings?.regression_threshold ?? 0.1
  samplingForm.regression_min_samples = settings?.regression_min_samples ?? 5
  samplingForm.regression_window_hours = settings?.regression_window_hours ?? 24
  samplingForm.regression_baseline_hours = settings?.regression_baseline_hours ?? 168
}

async function loadSamplingSettings(): Promise<void> {
  samplingSettingsLoading.value = true
  samplingSettingsError.value = null
  try {
    const res = await evaluationApi.getSamplingSettings()
    applySamplingSettings(apiUnwrap<EvalSamplingSettings>(res) ?? null)
  } catch (err) {
    samplingSettingsError.value = errorMessage(err)
  } finally {
    samplingSettingsLoading.value = false
  }
}

async function saveSamplingSettings(): Promise<void> {
  samplingSaving.value = true
  samplingNotice.value = null
  samplingSettingsError.value = null
  const payload: EvalSamplingSettingsPayload = {
    enabled: samplingForm.enabled,
    sample_rate: samplingForm.sample_rate,
    max_per_day: samplingForm.max_per_day,
    retention_days: samplingForm.retention_days,
    source: samplingForm.source,
    target_dataset_id: samplingForm.target_dataset_id > 0 ? samplingForm.target_dataset_id : null,
    regression_alert_enabled: samplingForm.regression_alert_enabled,
    regression_metric: samplingForm.regression_metric,
    regression_threshold: samplingForm.regression_threshold,
    regression_min_samples: samplingForm.regression_min_samples,
    regression_window_hours: samplingForm.regression_window_hours,
    regression_baseline_hours: samplingForm.regression_baseline_hours
  }
  try {
    const res = await evaluationApi.updateSamplingSettings(payload)
    applySamplingSettings(apiUnwrap<EvalSamplingSettings>(res) ?? null)
    samplingNotice.value = t('evaluationPlatform.sampling.saved')
  } catch (err) {
    samplingSettingsError.value = errorMessage(err)
  } finally {
    samplingSaving.value = false
  }
}

async function loadSamples(): Promise<void> {
  samplesLoading.value = true
  samplesError.value = null
  try {
    const params: EvalSampleListParams = { page: 1, page_size: 20 }
    if (sampleStatus.value !== 'all') params.status = sampleStatus.value
    const res = await evaluationApi.listSamples(params)
    const data = apiUnwrap<EvalSampleList>(res)
    samples.value = data?.items ?? []
    samplesTotal.value = data?.total ?? samples.value.length
  } catch (err) {
    samplesError.value = errorMessage(err)
    samples.value = []
    samplesTotal.value = 0
  } finally {
    samplesLoading.value = false
  }
}

function toggleSample(sampleId: number, checked: boolean): void {
  if (checked) {
    if (!selectedSampleIds.value.includes(sampleId)) {
      selectedSampleIds.value = [...selectedSampleIds.value, sampleId]
    }
  } else {
    selectedSampleIds.value = selectedSampleIds.value.filter((id) => id !== sampleId)
  }
}

async function promoteSelectedSamples(): Promise<void> {
  promoteError.value = null
  samplesNotice.value = null
  if (promoteDatasetId.value <= 0 || selectedSampleIds.value.length === 0) {
    promoteError.value = t('evaluationPlatform.sampling.selectRequired')
    return
  }
  promoting.value = true
  try {
    const res = await evaluationApi.promoteSamples({
      dataset_id: promoteDatasetId.value,
      sample_ids: [...selectedSampleIds.value]
    })
    const data = apiUnwrap<EvalPromoteResult>(res)
    samplesNotice.value = t('evaluationPlatform.sampling.promoted', {
      promoted: data?.promoted ?? 0,
      skipped: data?.skipped ?? 0
    })
    selectedSampleIds.value = []
    await loadSamples()
    await loadDatasets()
  } catch (err) {
    promoteError.value = errorMessage(err)
  } finally {
    promoting.value = false
  }
}

// ── A/B 实验 ──────────────────────────────────────────────────────────────
const experiments = ref<EvalExperiment[]>([])
const experimentsTotal = ref(0)
const experimentsLoading = ref(false)
const experimentsError = ref<string | null>(null)
const experimentNotice = ref<string | null>(null)
const runningExperimentId = ref<number | null>(null)

const retrieverOptions = computed(() => [
  { label: t('evaluationPlatform.experiments.retrieverOptions.vector'), value: 'vector' },
  { label: t('evaluationPlatform.experiments.retrieverOptions.hybrid'), value: 'hybrid' },
  { label: t('evaluationPlatform.experiments.retrieverOptions.keyword'), value: 'keyword' },
  { label: t('evaluationPlatform.experiments.retrieverOptions.none'), value: 'none' }
])
const modeOptions = computed(() => [
  { label: t('evaluationPlatform.experiments.modeOptions.simulated'), value: 'simulated' },
  { label: t('evaluationPlatform.experiments.modeOptions.live'), value: 'live' }
])

const comparisonOpen = ref(false)
const comparisonLoading = ref(false)
const comparisonError = ref<string | null>(null)
const comparison = ref<EvalExperimentComparison | null>(null)
const comparisonExperiment = ref<EvalExperiment | null>(null)
const comparisonExperimentId = ref<number | null>(null)
const comparisonExperimentName = ref('')

interface ComparisonCard {
  key: ExperimentVariant
  label: string
  config: EvalExperimentConfig
  aggregate: EvalVariantAggregate | null
}

const comparisonCards = computed<ComparisonCard[]>(() => {
  if (!comparison.value || !comparisonExperiment.value) return []
  const experiment = comparisonExperiment.value
  return VARIANT_KEYS.map((key) => ({
    key,
    label: t(
      key === 'a' ? 'evaluationPlatform.experiments.variantA' : 'evaluationPlatform.experiments.variantB'
    ),
    config: key === 'a' ? experiment.config_a : experiment.config_b,
    aggregate: comparison.value?.variants?.[key] ?? null
  }))
})

async function loadExperiments(): Promise<void> {
  experimentsLoading.value = true
  experimentsError.value = null
  try {
    const params: EvalExperimentListParams = { page: 1, page_size: 20 }
    const res = await evaluationApi.listExperiments(params)
    const data = apiUnwrap<EvalExperimentList>(res)
    experiments.value = data?.items ?? []
    experimentsTotal.value = data?.total ?? experiments.value.length
  } catch (err) {
    experimentsError.value = errorMessage(err)
    experiments.value = []
    experimentsTotal.value = 0
  } finally {
    experimentsLoading.value = false
  }
}

// 新建实验
const experimentCreateOpen = ref(false)
const experimentCreateLoading = ref(false)
const experimentCreateError = ref<string | null>(null)
const experimentForm = reactive({
  name: '',
  dataset_id: 0
})

function defaultConfig(variant: ExperimentVariant): EvalExperimentConfig {
  return variant === 'a'
    ? {
        retriever: 'vector',
        rerank: false,
        prompt: '',
        model: '',
        mode: 'simulated',
        price_per_1k_input: 0,
        price_per_1k_output: 0
      }
    : {
        retriever: 'hybrid',
        rerank: true,
        prompt: '',
        model: '',
        mode: 'simulated',
        price_per_1k_input: 0,
        price_per_1k_output: 0
      }
}

const experimentConfigs = reactive<EvalExperimentConfig[]>([
  defaultConfig('a'),
  defaultConfig('b')
])

function resetExperimentConfigs(): void {
  experimentConfigs[0] = defaultConfig('a')
  experimentConfigs[1] = defaultConfig('b')
}

function openCreateExperiment(): void {
  experimentForm.name = ''
  experimentForm.dataset_id = 0
  resetExperimentConfigs()
  experimentCreateError.value = null
  experimentCreateOpen.value = true
}

function configPayload(index: number): EvalExperimentConfig {
  const config = experimentConfigs[index]
  return {
    retriever: config.retriever as RetrieverKind,
    rerank: config.rerank,
    prompt: config.prompt,
    model: config.model,
    mode: config.mode,
    price_per_1k_input: config.price_per_1k_input,
    price_per_1k_output: config.price_per_1k_output
  }
}

async function submitExperiment(): Promise<void> {
  const name = experimentForm.name.trim()
  if (!name) {
    experimentCreateError.value = t('evaluationPlatform.experiments.nameRequired')
    return
  }
  if (experimentForm.dataset_id <= 0) {
    experimentCreateError.value = t('evaluationPlatform.experiments.datasetRequired')
    return
  }
  const configA = configPayload(0)
  const configB = configPayload(1)
  if (JSON.stringify(configA) === JSON.stringify(configB)) {
    experimentCreateError.value = t('evaluationPlatform.experiments.configsMustDiffer')
    return
  }
  experimentCreateLoading.value = true
  experimentCreateError.value = null
  try {
    await evaluationApi.createExperiment({
      name,
      dataset_id: experimentForm.dataset_id,
      config_a: configA,
      config_b: configB
    })
    experimentCreateOpen.value = false
    experimentNotice.value = t('evaluationPlatform.experiments.created')
    await loadExperiments()
  } catch (err) {
    experimentCreateError.value = errorMessage(err)
  } finally {
    experimentCreateLoading.value = false
  }
}

async function runExperiment(row: EvalExperiment): Promise<void> {
  runningExperimentId.value = row.id
  experimentNotice.value = null
  experimentsError.value = null
  try {
    const res = await evaluationApi.runExperiment(row.id)
    const data = apiUnwrap<EvalExperimentDetail>(res)
    const statusKey = data?.status
      ? t(`evaluationPlatform.experiments.status.${data.status}`)
      : t('evaluationPlatform.common.none')
    experimentNotice.value = t('evaluationPlatform.experiments.runDone', { status: statusKey })
    await loadExperiments()
    await openComparison(row)
  } catch (err) {
    experimentsError.value = `${t('evaluationPlatform.experiments.runFailed')}：${errorMessage(err)}`
  } finally {
    runningExperimentId.value = null
  }
}

async function loadComparison(experimentId: number): Promise<void> {
  comparisonLoading.value = true
  comparisonError.value = null
  comparison.value = null
  try {
    const res = await evaluationApi.getExperimentComparison(experimentId)
    const data = apiUnwrap<EvalExperimentComparisonResponse>(res)
    comparison.value = data?.comparison ?? null
    comparisonExperiment.value = data?.experiment ?? null
    if (!comparison.value) {
      comparisonError.value = t('evaluationPlatform.experiments.comparisonEmpty')
    }
  } catch (err) {
    comparisonError.value = errorMessage(err)
  } finally {
    comparisonLoading.value = false
  }
}

async function openComparison(row: EvalExperiment): Promise<void> {
  comparisonOpen.value = true
  comparisonExperimentId.value = row.id
  comparisonExperimentName.value = row.name
  comparisonExperiment.value = row
  await loadComparison(row.id)
}

function reloadComparison(): void {
  if (comparisonExperimentId.value !== null) {
    void loadComparison(comparisonExperimentId.value)
  }
}

// ── 标签切换 / 刷新 ───────────────────────────────────────────────────────
function loadTab(tab: TabKey): void {
  if (tab === 'datasets') {
    void loadDatasets()
  } else if (tab === 'annotations') {
    void loadAnnotations()
  } else if (tab === 'sampling') {
    void loadSamplingSettings()
    void loadSamples()
    void loadDashboard()
    void loadRegressionAlerts()
  } else {
    void loadExperiments()
  }
}

function setTab(tab: TabKey): void {
  activeTab.value = tab
  loadTab(tab)
}

async function refresh(): Promise<void> {
  refreshing.value = true
  try {
    await loadDatasets()
    if (activeTab.value === 'annotations') {
      await loadAnnotations()
    } else if (activeTab.value === 'sampling') {
      await Promise.all([
        loadSamplingSettings(),
        loadSamples(),
        loadDashboard(),
        loadRegressionAlerts()
      ])
    } else if (activeTab.value === 'experiments') {
      await loadExperiments()
    }
  } finally {
    refreshing.value = false
  }
}

onMounted(() => {
  void loadDatasets()
})

defineExpose({
  activeTab,
  datasets,
  datasetsTotal,
  datasetsLoading,
  datasetsError,
  datasetForm,
  createDatasetOpen,
  createDatasetError,
  createDatasetLoading,
  annotations,
  annotationStats,
  annotationsLoading,
  annotationsError,
  annotationDatasetId,
  annotationStatus,
  claimLimit,
  claiming,
  annotationNotice,
  samplingForm,
  dashboard,
  dashboardLoading,
  dashboardError,
  dashboardWindowDays,
  dashboardSource,
  dashboardDatasetId,
  dashboardNotice,
  alertChecking,
  regressionAlerts,
  samplingSettingsLoading,
  samplingSettingsError,
  samplingSaving,
  samplingNotice,
  samples,
  samplesLoading,
  samplesError,
  sampleStatus,
  selectedSampleIds,
  promoteDatasetId,
  samplingSourceOptions,
  experiments,
  experimentsLoading,
  experimentsError,
  experimentForm,
  experimentConfigs,
  experimentCreateOpen,
  experimentCreateError,
  experimentCreateLoading,
  experimentNotice,
  comparisonOpen,
  comparisonLoading,
  comparisonError,
  comparison,
  comparisonCards,
  TABS,
  setTab,
  loadDatasets,
  loadAnnotations,
  claimAnnotations,
  loadSamplingSettings,
  saveSamplingSettings,
  loadSamples,
  loadDashboard,
  loadRegressionAlerts,
  checkRegressionAlert,
  loadExperiments,
  submitDatasetCreate,
  submitExperiment,
  runExperiment,
  openComparison,
  openCreateDataset,
  openCreateExperiment,
  openDataset,
  openComplete,
  openSkip,
  openImport,
  openSource,
  submitComplete,
  submitSkip,
  submitImport,
  submitSource,
  exportDataset,
  enqueueActiveDataset,
  promoteSelectedSamples,
  toggleSample
})
</script>
