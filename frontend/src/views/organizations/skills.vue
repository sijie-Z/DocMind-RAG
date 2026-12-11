<template>
  <div class="p-4 md:p-6">
    <div class="mx-auto max-w-6xl">
      <div class="mb-6 flex flex-col gap-4 lg:flex-row lg:items-end lg:justify-between">
        <div>
          <h1 class="text-2xl font-semibold tracking-tight text-slate-900 dark:text-slate-100 md:text-[28px]">
            {{ t('router.orgSkills') }}
          </h1>
          <p class="mt-1 flex items-center gap-2 text-sm text-slate-500 dark:text-slate-400">
            <span class="h-0.5 w-6 rounded-full bg-emerald-600"></span>
            {{ t('orgSkills.subtitle') }}
          </p>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <n-select
            v-model:value="statusFilter"
            :options="statusOptions"
            class="w-40"
            data-testid="org-skill-status-filter"
            @update:value="applyFilter"
          />
          <n-button secondary round :loading="loading" data-testid="org-skill-refresh" @click="load">
            {{ t('orgSkills.refresh') }}
          </n-button>
          <n-button type="primary" round data-testid="org-skill-new" @click="openCompose()">
            {{ t('orgSkills.compose.create') }}
          </n-button>
          <n-button secondary round data-testid="org-skill-import-open" @click="openImport">
            {{ t('orgSkills.import.title') }}
          </n-button>
        </div>
      </div>

      <n-alert type="info" :bordered="false" class="mb-4" data-testid="org-skill-scope-banner">
        {{ t('orgSkills.scopeBanner') }}
      </n-alert>

      <n-alert v-if="loadError" type="error" class="mb-4" :bordered="false" data-testid="org-skill-load-error">
        {{ loadError }}
        <n-button text type="primary" class="ml-2" @click="load">{{ t('orgSkills.retry') }}</n-button>
      </n-alert>

      <!-- 待审队列：跨技能汇总 pending 版本 -->
      <n-card
        v-if="pendingRows.length > 0 || pendingLoading"
        :title="t('orgSkills.pendingQueue.title')"
        class="mb-5"
        :bordered="false"
        data-testid="org-skill-pending-queue"
      >
        <p class="mb-3 text-xs text-slate-500 dark:text-slate-400">
          {{ t('orgSkills.pendingQueue.subtitle') }}
        </p>
        <n-spin :show="pendingLoading">
          <div class="space-y-2">
            <div
              v-for="item in pendingRows"
              :key="`${item.skill.id}:${item.version.version_no}`"
              class="flex flex-col gap-2 rounded-xl border border-amber-200 bg-amber-50/40 p-3 dark:border-amber-900/40 dark:bg-amber-950/10 sm:flex-row sm:items-center sm:justify-between"
              :data-testid="`org-skill-pending-${item.skill.id}-${item.version.version_no}`"
            >
              <div class="min-w-0">
                <div class="text-sm font-semibold text-slate-900 dark:text-slate-100">
                  {{ item.skill.name }}
                  <span class="ml-1 text-xs font-normal text-slate-500 dark:text-slate-400">
                    v{{ item.version.version_no }} · {{ t(`orgSkills.source.${item.version.source}`) }}
                  </span>
                </div>
                <div class="mt-1 text-xs text-slate-500 dark:text-slate-400">
                  {{ t('orgSkills.pendingQueue.authorHint', { id: item.version.created_by }) }}
                </div>
                <div v-if="item.version.review_status === 'pending' && isAuthor(item.version)" class="mt-1 text-xs text-amber-600 dark:text-amber-400" data-testid="org-skill-self-review-hint">
                  {{ t('orgSkills.pendingQueue.authorCannotReview') }}
                </div>
                <div
                  class="mt-2 flex flex-wrap items-center gap-1"
                  :data-testid="`org-skill-pending-payload-${item.skill.id}-${item.version.version_no}`"
                >
                  <n-tag
                    v-for="(phrase, idx) in item.version.payload?.trigger_phrases || []"
                    :key="`p-${idx}-${phrase}`"
                    size="small"
                    :bordered="false"
                  >
                    {{ phrase }}
                  </n-tag>
                  <n-tag
                    v-for="(step, idx) in item.version.payload?.tool_sequence || []"
                    :key="`s-${idx}-${step.tool_name}`"
                    type="info"
                    size="small"
                    :bordered="false"
                  >
                    {{ step.tool_name }}
                  </n-tag>
                </div>
              </div>
              <div class="flex shrink-0 items-center gap-2">
                <n-button
                  size="small"
                  type="primary"
                  :disabled="!canReview(item.version)"
                  :loading="actionBusy === `approve-${item.skill.id}-${item.version.version_no}`"
                  :data-testid="`org-skill-approve-${item.skill.id}-${item.version.version_no}`"
                  @click="approveVersion(item.skill.id, item.version)"
                >
                  {{ t('orgSkills.pendingQueue.approve') }}
                </n-button>
                <n-button
                  size="small"
                  secondary
                  type="error"
                  :disabled="!canReview(item.version)"
                  :loading="actionBusy === `reject-${item.skill.id}-${item.version.version_no}`"
                  :data-testid="`org-skill-reject-${item.skill.id}-${item.version.version_no}`"
                  @click="rejectVersion(item.skill.id, item.version)"
                >
                  {{ t('orgSkills.pendingQueue.reject') }}
                </n-button>
              </div>
            </div>
          </div>
        </n-spin>
      </n-card>

      <!-- 批次六十 B：我的个人草稿（仅本人可见；提交后进入组织评审，不自动生效） -->
      <n-card
        :title="t('orgSkills.drafts.title')"
        class="mb-5"
        :bordered="false"
        data-testid="skill-drafts-card"
      >
        <template #header-extra>
          <div class="flex items-center gap-2">
            <n-button text type="primary" size="tiny" data-testid="skill-draft-new" @click="openCompose('draft')">
              {{ t('orgSkills.compose.createDraftTitle') }}
            </n-button>
            <n-button text size="tiny" :loading="draftsLoading" data-testid="skill-drafts-refresh" @click="loadDrafts">
              {{ t('orgSkills.refresh') }}
            </n-button>
          </div>
        </template>
        <p class="mb-3 text-xs text-slate-500 dark:text-slate-400">{{ t('orgSkills.drafts.subtitle') }}</p>
        <div v-if="drafts.length === 0" class="text-xs text-slate-500 dark:text-slate-400" data-testid="skill-drafts-empty">
          {{ t('orgSkills.drafts.empty') }}
        </div>
        <div v-else class="space-y-2">
          <div
            v-for="draft in drafts"
            :key="draft.id"
            class="flex flex-col gap-2 rounded-xl border border-slate-200 p-3 dark:border-slate-700 sm:flex-row sm:items-center sm:justify-between"
            :data-testid="`skill-draft-row-${draft.id}`"
          >
            <div class="min-w-0">
              <div class="flex flex-wrap items-center gap-2">
                <span class="text-sm font-semibold text-slate-900 dark:text-slate-100">{{ draft.name }}</span>
                <n-tag size="small" :type="draft.status === 'submitted' ? 'success' : 'warning'" :bordered="false">
                  {{ t(`orgSkills.drafts.status.${draft.status}`) }}
                </n-tag>
                <n-tag v-if="draft.script_entry" size="small" :bordered="false">
                  {{ t('orgSkills.detail.scriptTag', { entry: draft.script_entry }) }}
                </n-tag>
              </div>
              <p v-if="draft.description" class="mt-1 line-clamp-2 text-xs text-slate-500 dark:text-slate-400">
                {{ draft.description }}
              </p>
              <p class="mt-1 text-[11px] text-slate-400 dark:text-slate-500">
                {{ t('orgSkills.drafts.notEffective') }}
              </p>
            </div>
            <div class="flex shrink-0 flex-wrap items-center gap-2">
              <n-button
                size="tiny"
                secondary
                :disabled="draft.status !== 'draft'"
                :data-testid="`skill-draft-edit-${draft.id}`"
                @click="openComposeFromDraft(draft)"
              >
                {{ t('orgSkills.drafts.edit') }}
              </n-button>
              <n-button
                size="tiny"
                type="primary"
                :disabled="draft.status !== 'draft'"
                :loading="draftBusy === `submit-${draft.id}`"
                :data-testid="`skill-draft-submit-${draft.id}`"
                @click="submitDraft(draft)"
              >
                {{ t('orgSkills.drafts.submit') }}
              </n-button>
              <n-button
                size="tiny"
                secondary
                type="error"
                :disabled="draft.status !== 'draft'"
                :loading="draftBusy === `discard-${draft.id}`"
                :data-testid="`skill-draft-discard-${draft.id}`"
                @click="discardDraft(draft)"
              >
                {{ t('orgSkills.drafts.discard') }}
              </n-button>
            </div>
          </div>
        </div>
      </n-card>

      <n-spin :show="loading">
        <div
          v-if="!loading && !loadError && rows.length === 0"
          class="flex flex-col items-center justify-center rounded-2xl border border-dashed border-slate-200 bg-white px-6 py-16 dark:border-slate-700 dark:bg-slate-900"
          data-testid="org-skill-empty"
        >
          <h2 class="mb-2 text-lg font-semibold text-slate-800 dark:text-slate-100">
            {{ t('orgSkills.empty') }}
          </h2>
          <p class="max-w-md text-center text-sm leading-relaxed text-slate-500 dark:text-slate-400">
            {{ t('orgSkills.emptyHint') }}
          </p>
        </div>

        <div v-else-if="rows.length > 0" class="space-y-3">
          <div
            v-for="row in rows"
            :key="row.id"
            class="rounded-xl border border-slate-200 bg-white p-4 dark:border-slate-700 dark:bg-slate-900"
            :data-testid="`org-skill-row-${row.id}`"
          >
            <div class="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
              <div class="min-w-0">
                <div class="flex flex-wrap items-center gap-2">
                  <span class="text-sm font-semibold text-slate-900 dark:text-slate-100">{{ row.name }}</span>
                  <n-tag :type="row.status === 'archived' ? 'default' : 'success'" size="small">
                    {{ t(`orgSkills.status.${row.status}`) }}
                  </n-tag>
                  <n-tag v-if="(row.pending_count || 0) > 0" type="warning" size="small" :bordered="false">
                    {{ t('orgSkills.pendingCount', { n: row.pending_count }) }}
                  </n-tag>
                </div>
                <p v-if="row.description" class="mt-1 line-clamp-2 text-xs text-slate-500 dark:text-slate-400">
                  {{ row.description }}
                </p>
                <div class="mt-2 flex flex-wrap gap-3 text-[11px] text-slate-500 dark:text-slate-400">
                  <span>{{ t('orgSkills.latestVersion') }}: v{{ row.latest_version }}</span>
                  <span data-testid="org-skill-enabled-state">
                    {{ row.enabled_version_no === null ? t('orgSkills.notEnabled') : t('orgSkills.enabledVersion', { n: row.enabled_version_no }) }}
                  </span>
                </div>
              </div>
              <div class="flex shrink-0 items-center gap-2">
                <n-button text type="primary" size="small" :data-testid="`org-skill-open-${row.id}`" @click="openDetail(row.id)">
                  {{ t('orgSkills.open') }}
                </n-button>
              </div>
            </div>
          </div>
          <div class="mt-4 flex justify-end">
            <n-pagination v-model:page="page" :page-size="pageSize" :item-count="total" @update:page="load" />
          </div>
        </div>
      </n-spin>

      <!-- 详情 / 版本 / diff / 审核 / 启用回滚归档 -->
      <n-modal
        v-model:show="detailVisible"
        preset="card"
        :title="selected?.name || t('orgSkills.detail.title')"
        class="max-w-4xl"
        data-testid="org-skill-detail-modal"
      >
        <n-spin :show="detailLoading">
          <template v-if="selected">
            <div class="mb-4 flex flex-wrap items-center gap-2">
              <n-tag :type="selected.status === 'archived' ? 'default' : 'success'" size="small">
                {{ t(`orgSkills.status.${selected.status}`) }}
              </n-tag>
              <n-tag type="info" size="small" :bordered="false">
                {{ selected.enabled_version_no === null ? t('orgSkills.notEnabled') : t('orgSkills.enabledVersion', { n: selected.enabled_version_no }) }}
              </n-tag>
              <n-tag size="small" :bordered="false">{{ t('orgSkills.latestVersion') }}: v{{ selected.latest_version }}</n-tag>
            </div>
            <p v-if="selected.description" class="mb-4 text-sm text-slate-600 dark:text-slate-300">
              {{ selected.description }}
            </p>

            <div class="mb-4 flex flex-wrap items-center gap-2">
              <n-button
                v-if="selected.enabled_version_no !== null"
                size="small"
                secondary
                :disabled="!isAdmin"
                :loading="actionBusy === 'disable'"
                data-testid="org-skill-disable"
                @click="disableSkill"
              >
                {{ t('orgSkills.detail.disable') }}
              </n-button>
              <n-button
                v-if="selected.enabled_version_no !== null"
                size="small"
                secondary
                :disabled="!isAdmin || rollbackTarget === null"
                :loading="actionBusy === 'rollback'"
                data-testid="org-skill-rollback"
                @click="rollbackSkill"
              >
                {{ t('orgSkills.detail.rollback') }}
              </n-button>
              <n-button
                v-if="selected.status === 'active'"
                size="small"
                secondary
                type="error"
                :disabled="!isAdmin"
                :loading="actionBusy === 'archive'"
                data-testid="org-skill-archive"
                @click="archiveSkill"
              >
                {{ t('orgSkills.detail.archive') }}
              </n-button>
            </div>

            <h3 class="mb-2 text-sm font-semibold text-slate-800 dark:text-slate-100">
              {{ t('orgSkills.detail.versions') }}
            </h3>
            <p v-if="selected.versions.length === 0" class="text-xs text-slate-500 dark:text-slate-400">
              {{ t('orgSkills.detail.noVersions') }}
            </p>
            <div v-else class="space-y-2">
              <div
                v-for="version in selected.versions"
                :key="version.id"
                class="rounded-xl border border-slate-200 p-3 dark:border-slate-700"
                :data-testid="`org-skill-version-${version.version_no}`"
              >
                <div class="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
                  <div class="min-w-0">
                    <div class="flex flex-wrap items-center gap-2">
                      <span class="text-sm font-semibold text-slate-900 dark:text-slate-100">v{{ version.version_no }}</span>
                      <n-tag :type="reviewTagType(version.review_status)" size="small">
                        {{ t(`orgSkills.reviewStatus.${version.review_status}`) }}
                      </n-tag>
                      <n-tag size="small" :bordered="false">{{ t(`orgSkills.source.${version.source}`) }}</n-tag>
                      <n-tag v-if="version.script_entry" type="warning" size="small" :bordered="false">
                        {{ t('orgSkills.detail.scriptTag', { entry: version.script_entry }) }}
                      </n-tag>
                      <n-tag v-if="selected.enabled_version_no === version.version_no" type="success" size="small" :bordered="false">
                        {{ t('orgSkills.detail.enabled') }}
                      </n-tag>
                    </div>
                    <div class="mt-1 text-[11px] text-slate-500 dark:text-slate-400">
                      <span>{{ t('orgSkills.detail.createdAt') }}: {{ formatDate(version.created_at) }}</span>
                      <span class="ml-3">{{ t('orgSkills.detail.hash') }}: {{ version.payload_sha256.slice(0, 12) }}…</span>
                    </div>
                    <p v-if="version.review_note" class="mt-1 text-xs text-slate-500 dark:text-slate-400">
                      {{ t('orgSkills.detail.reviewNote') }}: {{ version.review_note }}
                    </p>
                    <!-- 审核人必须看到实际会进入运行时的 payload（v1 无上一版可 diff） -->
                    <div
                      class="mt-2 flex flex-wrap items-center gap-1"
                      :data-testid="`org-skill-version-payload-${version.version_no}`"
                    >
                      <span class="text-[11px] text-slate-400 dark:text-slate-500">{{ t('orgSkills.detail.triggerPhrases') }}:</span>
                      <n-tag
                        v-for="(phrase, idx) in version.payload?.trigger_phrases || []"
                        :key="`vp-${idx}-${phrase}`"
                        size="small"
                        :bordered="false"
                      >
                        {{ phrase }}
                      </n-tag>
                      <span class="ml-2 text-[11px] text-slate-400 dark:text-slate-500">{{ t('orgSkills.detail.toolSequence') }}:</span>
                      <n-tag
                        v-for="(step, idx) in version.payload?.tool_sequence || []"
                        :key="`vs-${idx}-${step.tool_name}`"
                        type="info"
                        size="small"
                        :bordered="false"
                      >
                        {{ step.tool_name }}
                      </n-tag>
                    </div>
                    <p v-if="version.review_status === 'pending' && isAuthor(version)" class="mt-1 text-xs text-amber-600 dark:text-amber-400" data-testid="org-skill-detail-self-review-hint">
                      {{ t('orgSkills.pendingQueue.authorCannotReview') }}
                    </p>
                  </div>
                  <div class="flex shrink-0 flex-wrap items-center gap-2">
                    <template v-if="version.review_status === 'pending'">
                      <n-button
                        size="tiny"
                        type="primary"
                        :disabled="!canReview(version)"
                        :loading="actionBusy === `approve-${selected.id}-${version.version_no}`"
                        :data-testid="`org-skill-detail-approve-${version.version_no}`"
                        @click="approveVersion(selected.id, version)"
                      >
                        {{ t('orgSkills.pendingQueue.approve') }}
                      </n-button>
                      <n-button
                        size="tiny"
                        secondary
                        type="error"
                        :disabled="!canReview(version)"
                        :loading="actionBusy === `reject-${selected.id}-${version.version_no}`"
                        :data-testid="`org-skill-detail-reject-${version.version_no}`"
                        @click="rejectVersion(selected.id, version)"
                      >
                        {{ t('orgSkills.pendingQueue.reject') }}
                      </n-button>
                    </template>
                    <n-button
                      v-if="version.review_status === 'approved'"
                      size="tiny"
                      type="primary"
                      :disabled="
                        !isAdmin ||
                        selected.status !== 'active' ||
                        selected.enabled_version_no === version.version_no
                      "
                      :loading="actionBusy === `enable-${version.version_no}`"
                      :data-testid="`org-skill-enable-${version.version_no}`"
                      @click="enableVersion(version)"
                    >
                      {{ selected.enabled_version_no === version.version_no ? t('orgSkills.detail.enabled') : t('orgSkills.detail.enable') }}
                    </n-button>
                    <n-button
                      v-if="previousVersion(version)"
                      size="tiny"
                      secondary
                      :loading="diffLoading"
                      :data-testid="`org-skill-diff-${version.version_no}`"
                      @click="showDiff(version)"
                    >
                      {{ t('orgSkills.detail.comparePrevious') }}
                    </n-button>
                    <n-button
                      v-if="version.script_entry"
                      size="tiny"
                      secondary
                      :data-testid="`org-skill-script-view-${version.version_no}`"
                      @click="viewScript(version)"
                    >
                      {{ t('orgSkills.detail.viewScript') }}
                    </n-button>
                    <n-button
                      size="tiny"
                      secondary
                      :data-testid="`org-skill-edit-${version.version_no}`"
                      @click="openComposeFromVersion(version)"
                    >
                      {{ t('orgSkills.compose.newVersion') }}
                    </n-button>
                    <n-button
                      size="tiny"
                      secondary
                      :data-testid="`org-skill-clone-${version.version_no}`"
                      @click="openClone(version)"
                    >
                      {{ t('orgSkills.clone.action') }}
                    </n-button>
                    <n-button
                      v-if="isAdmin && version.script_entry && version.review_status === 'approved'"
                      size="tiny"
                      secondary
                      :loading="scriptRunning"
                      :data-testid="`org-skill-script-run-${version.version_no}`"
                      @click="runScript(version)"
                    >
                      {{ t('orgSkills.script.run') }}
                    </n-button>
                    <n-button
                      v-if="isAdmin"
                      size="tiny"
                      secondary
                      :data-testid="`org-skill-export-json-${version.version_no}`"
                      @click="exportBundle(version, 'json')"
                    >
                      {{ t('orgSkills.export.json') }}
                    </n-button>
                    <n-button
                      v-if="isAdmin"
                      size="tiny"
                      secondary
                      :data-testid="`org-skill-export-zip-${version.version_no}`"
                      @click="exportBundle(version, 'zip')"
                    >
                      {{ t('orgSkills.export.zip') }}
                    </n-button>
                  </div>
                </div>
              </div>
            </div>

            <!-- 结构化 diff -->
            <div
              v-if="diff"
              class="mt-4 rounded-xl border border-blue-200 bg-blue-50/40 p-3 dark:border-blue-900/40 dark:bg-blue-950/10"
              data-testid="org-skill-diff"
            >
              <div class="mb-2 flex items-center justify-between">
                <h3 class="text-sm font-semibold text-slate-800 dark:text-slate-100">
                  {{ t('orgSkills.detail.diffTitle', { base: diff.base_version_no, target: diff.target_version_no }) }}
                </h3>
                <n-button text size="tiny" @click="diff = null">{{ t('orgSkills.detail.close') }}</n-button>
              </div>
              <div class="space-y-3 text-xs">
                <div>
                  <div class="mb-1 font-medium text-slate-700 dark:text-slate-200">{{ t('orgSkills.detail.triggerPhrases') }}</div>
                  <div class="flex flex-wrap gap-1">
                    <n-tag v-for="item in diff.trigger_phrases.added" :key="`t-add-${item}`" type="success" size="small" :bordered="false">
                      + {{ item }}
                    </n-tag>
                    <n-tag v-for="item in diff.trigger_phrases.removed" :key="`t-del-${item}`" type="error" size="small" :bordered="false">
                      - {{ item }}
                    </n-tag>
                    <span v-if="diff.trigger_phrases.added.length === 0 && diff.trigger_phrases.removed.length === 0" class="text-slate-500 dark:text-slate-400">
                      {{ t('orgSkills.detail.diffNone') }}
                    </span>
                  </div>
                </div>
                <div>
                  <div class="mb-1 font-medium text-slate-700 dark:text-slate-200">{{ t('orgSkills.detail.toolSequence') }}</div>
                  <div class="flex flex-wrap gap-1">
                    <n-tag v-for="item in diff.tool_sequence.added" :key="`s-add-${item}`" type="success" size="small" :bordered="false">
                      + {{ item }}
                    </n-tag>
                    <n-tag v-for="item in diff.tool_sequence.removed" :key="`s-del-${item}`" type="error" size="small" :bordered="false">
                      - {{ item }}
                    </n-tag>
                    <span v-if="diff.tool_sequence.added.length === 0 && diff.tool_sequence.removed.length === 0" class="text-slate-500 dark:text-slate-400">
                      {{ t('orgSkills.detail.diffNone') }}
                    </span>
                  </div>
                </div>
                <div v-if="diff.script" data-testid="org-skill-diff-script">
                  <div class="mb-1 font-medium text-slate-700 dark:text-slate-200">{{ t('orgSkills.detail.script') }}</div>
                  <div class="flex flex-wrap items-center gap-1">
                    <n-tag v-if="diff.script.base.entry" size="small" :bordered="false">
                      {{ diff.script.base.entry }} · {{ (diff.script.base.sha256 || '').slice(0, 12) }}…
                    </n-tag>
                    <span v-else class="text-slate-500 dark:text-slate-400">{{ t('orgSkills.detail.noScript') }}</span>
                    <span class="text-slate-400">→</span>
                    <n-tag v-if="diff.script.target.entry" size="small" :bordered="false">
                      {{ diff.script.target.entry }} · {{ (diff.script.target.sha256 || '').slice(0, 12) }}…
                    </n-tag>
                    <span v-else class="text-slate-500 dark:text-slate-400">{{ t('orgSkills.detail.noScript') }}</span>
                    <n-tag size="small" :type="diff.script.changed ? 'warning' : 'default'" :bordered="false">
                      {{ diff.script.changed ? t('orgSkills.detail.scriptChanged') : t('orgSkills.detail.scriptUnchanged') }}
                    </n-tag>
                  </div>
                </div>
              </div>
            </div>
          </template>
        </n-spin>
      </n-modal>

      <!-- 批次六十 A/B：手工创作（组织 pending 或个人草稿） -->
      <n-modal
        v-model:show="composeVisible"
        preset="card"
        :title="composeTitle"
        class="max-w-2xl"
        :mask-closable="!composeBusy"
        data-testid="org-skill-compose-modal"
      >
        <div class="flex flex-col gap-3">
          <n-alert v-if="composeError" type="error" :bordered="false" data-testid="org-skill-compose-error">
            {{ composeError }}
          </n-alert>
          <n-alert v-if="compose.mode === 'draft'" type="info" :bordered="false">
            {{ t('orgSkills.compose.draftHint') }}
          </n-alert>
          <div v-if="!compose.skillId">
            <div class="mb-1 text-xs font-medium text-slate-500 dark:text-slate-400">
              {{ t('orgSkills.saveName') }}
            </div>
            <n-input v-model:value="compose.name" maxlength="100" data-testid="org-skill-compose-name" />
          </div>
          <div v-if="!compose.skillId">
            <div class="mb-1 text-xs font-medium text-slate-500 dark:text-slate-400">
              {{ t('orgSkills.saveDescription') }}
            </div>
            <n-input
              v-model:value="compose.description"
              type="textarea"
              maxlength="300"
              :autosize="{ minRows: 2, maxRows: 3 }"
              data-testid="org-skill-compose-description"
            />
          </div>
          <div>
            <div class="mb-1 text-xs font-medium text-slate-500 dark:text-slate-400">
              {{ t('orgSkills.compose.triggers') }}
            </div>
            <n-input
              v-model:value="compose.triggersText"
              type="textarea"
              :autosize="{ minRows: 2, maxRows: 4 }"
              :placeholder="t('orgSkills.compose.triggersPlaceholder')"
              data-testid="org-skill-compose-triggers"
            />
          </div>
          <div>
            <div class="mb-1 text-xs font-medium text-slate-500 dark:text-slate-400">
              {{ t('orgSkills.compose.tools') }}
            </div>
            <n-input
              v-model:value="compose.toolsText"
              type="textarea"
              :autosize="{ minRows: 2, maxRows: 4 }"
              :placeholder="t('orgSkills.compose.toolsPlaceholder')"
              data-testid="org-skill-compose-tools"
            />
          </div>
          <n-checkbox v-model:checked="compose.scriptEnabled" data-testid="org-skill-compose-script-enabled">
            {{ t('orgSkills.compose.scriptEnabled') }}
          </n-checkbox>
          <template v-if="compose.scriptEnabled">
            <n-input
              v-model:value="compose.scriptEntry"
              maxlength="64"
              placeholder="main.py"
              data-testid="org-skill-compose-script-entry"
            />
            <n-input
              v-model:value="compose.scriptSource"
              type="textarea"
              :autosize="{ minRows: 4, maxRows: 10 }"
              :placeholder="t('orgSkills.compose.scriptPlaceholder')"
              data-testid="org-skill-compose-script-source"
            />
            <p class="text-xs text-slate-500 dark:text-slate-400">{{ t('orgSkills.compose.scriptHint') }}</p>
          </template>
        </div>
        <template #footer>
          <div class="flex justify-end gap-2">
            <n-button :disabled="composeBusy" @click="composeVisible = false">{{ t('orgSkills.cancel') }}</n-button>
            <n-button type="primary" :loading="composeBusy" data-testid="org-skill-compose-submit" @click="submitCompose">
              {{ compose.mode === 'draft' ? t('orgSkills.compose.saveDraft') : t('orgSkills.compose.submit') }}
            </n-button>
          </div>
        </template>
      </n-modal>

      <!-- 批次六十 A：克隆版本 -->
      <n-modal
        v-model:show="cloneVisible"
        preset="card"
        :title="t('orgSkills.clone.title')"
        class="max-w-lg"
        data-testid="org-skill-clone-modal"
      >
        <div class="flex flex-col gap-3">
          <n-alert v-if="cloneError" type="error" :bordered="false">{{ cloneError }}</n-alert>
          <n-checkbox v-model:checked="cloneSameSkill" data-testid="org-skill-clone-same">
            {{ t('orgSkills.clone.sameSkill') }}
          </n-checkbox>
          <template v-if="!cloneSameSkill">
            <n-input
              v-model:value="cloneName"
              maxlength="100"
              :placeholder="t('orgSkills.clone.newName')"
              data-testid="org-skill-clone-name"
            />
            <n-input
              v-model:value="cloneDescription"
              type="textarea"
              maxlength="300"
              :autosize="{ minRows: 2, maxRows: 3 }"
              :placeholder="t('orgSkills.saveDescriptionPlaceholder')"
            />
          </template>
          <p class="text-xs text-slate-500 dark:text-slate-400">{{ t('orgSkills.clone.hint') }}</p>
        </div>
        <template #footer>
          <div class="flex justify-end gap-2">
            <n-button @click="cloneVisible = false">{{ t('orgSkills.cancel') }}</n-button>
            <n-button type="primary" :loading="cloneBusy" data-testid="org-skill-clone-submit" @click="submitClone">
              {{ t('orgSkills.clone.action') }}
            </n-button>
          </div>
        </template>
      </n-modal>

      <!-- 批次六十 C：导入技能包（默认落 pending；不会自动启用） -->
      <n-modal
        v-model:show="importVisible"
        preset="card"
        :title="t('orgSkills.import.title')"
        class="max-w-2xl"
        data-testid="org-skill-import-modal"
      >
        <div class="flex flex-col gap-3">
          <n-alert v-if="importError" type="error" :bordered="false" data-testid="org-skill-import-error">
            {{ importError }}
          </n-alert>
          <p class="text-xs text-slate-500 dark:text-slate-400">{{ t('orgSkills.import.hint') }}</p>
          <input
            type="file"
            accept=".json,.zip,application/json,application/zip"
            class="text-xs"
            data-testid="org-skill-import-file"
            @change="onImportFile"
          />
          <n-input
            v-model:value="importJson"
            type="textarea"
            :autosize="{ minRows: 4, maxRows: 10 }"
            :placeholder="t('orgSkills.import.jsonPlaceholder')"
            data-testid="org-skill-import-json"
          />
          <div>
            <div class="mb-1 text-xs font-medium text-slate-500 dark:text-slate-400">
              {{ t('orgSkills.import.targetOrg') }}
            </div>
            <n-input-number
              v-model:value="importTargetOrg"
              :min="1"
              clearable
              :placeholder="t('orgSkills.import.targetOrgPlaceholder')"
              data-testid="org-skill-import-target-org"
            />
          </div>
        </div>
        <template #footer>
          <div class="flex justify-end gap-2">
            <n-button :disabled="importBusy" @click="importVisible = false">{{ t('orgSkills.cancel') }}</n-button>
            <n-button type="primary" :loading="importBusy" data-testid="org-skill-import-submit" @click="submitImport">
              {{ t('orgSkills.import.submit') }}
            </n-button>
          </div>
        </template>
      </n-modal>

      <!-- 批次六十 D：脚本试运行输出 -->
      <n-modal
        v-model:show="scriptOutputVisible"
        preset="card"
        :title="t('orgSkills.script.title')"
        class="max-w-2xl"
        data-testid="org-skill-script-modal"
      >
        <div class="flex flex-col gap-2">
          <div class="text-xs text-slate-500 dark:text-slate-400">
            {{ t('orgSkills.script.meta', {
              entry: scriptResult?.script_entry,
              duration: scriptResult?.duration_ms,
              truncated: scriptResult?.truncated ? t('orgSkills.script.truncated') : t('orgSkills.script.complete'),
            }) }}
          </div>
          <pre
            class="max-h-96 overflow-auto rounded-xl bg-slate-50 p-3 text-xs text-slate-800 dark:bg-slate-950 dark:text-slate-100"
            data-testid="skill-script-output"
          >{{ scriptResult?.output }}</pre>
        </div>
      </n-modal>

      <!-- 批次六十 A：审核者查看脚本正文（只改脚本的 diff 必须可见） -->
      <n-modal
        v-model:show="scriptSourceVisible"
        preset="card"
        :title="t('orgSkills.detail.scriptTitle', { entry: scriptSourceEntry })"
        class="max-w-3xl"
        data-testid="org-skill-script-source-modal"
      >
        <n-spin :show="scriptSourceLoading">
          <p class="mb-2 text-xs text-slate-500 dark:text-slate-400">
            {{ t('orgSkills.detail.scriptHash') }}: {{ scriptSourceSha }}
          </p>
          <pre
            class="max-h-[28rem] overflow-auto rounded-xl bg-slate-50 p-3 text-xs text-slate-800 dark:bg-slate-950 dark:text-slate-100"
            data-testid="org-skill-script-source"
          >{{ scriptSourceText }}</pre>
        </n-spin>
      </n-modal>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { useUserStore } from '@/stores/user'
import { useDedupedMessage } from '@/utils/message'
import { getErrorMessage } from '@/utils/apiError'
import { apiUnwrap } from '@/utils/apiUnwrap'
import { formatDateTime } from '@/utils/format'
import {
  orgSkillsApi,
  type OrgSkillBundle,
  type OrgSkillDiff,
  type OrgSkillDetail,
  type OrgSkillImportPayload,
  type OrgSkillImportResult,
  type OrgSkillListData,
  type OrgSkillPayload,
  type OrgSkillScriptRunResult,
  type OrgSkillSummary,
  type OrgSkillVersion,
} from '@/api/orgSkills'
import { skillDraftsApi, type SkillDraft } from '@/api/skillDrafts'
import {
  NAlert,
  NButton,
  NCard,
  NCheckbox,
  NInput,
  NInputNumber,
  NModal,
  NPagination,
  NSelect,
  NSpin,
  NTag
} from 'naive-ui'

const { t, locale } = useI18n()
const userStore = useUserStore()
const message = useDedupedMessage()

type StatusFilter = 'active' | 'archived' | 'all'

const loading = ref(false)
const actionBusy = ref('')
const loadError = ref('')
const statusFilter = ref<StatusFilter>('active')
const rows = ref<OrgSkillSummary[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = 20

const selected = ref<OrgSkillDetail | null>(null)
const detailVisible = ref(false)
const detailLoading = ref(false)
const diff = ref<OrgSkillDiff | null>(null)
const diffLoading = ref(false)

const pendingRows = ref<Array<{ skill: OrgSkillSummary; version: OrgSkillVersion }>>([])
const pendingLoading = ref(false)

// ── 批次六十：个人草稿 / 手工创作 / 克隆 / 导入导出 / 脚本 ─────────────
const drafts = ref<SkillDraft[]>([])
const draftsLoading = ref(false)
const draftBusy = ref('')

const composeVisible = ref(false)
const composeBusy = ref(false)
const composeError = ref('')
const compose = reactive({
  mode: 'org' as 'org' | 'draft',
  skillId: null as string | null,
  draftId: null as string | null,
  name: '',
  description: '',
  triggersText: '',
  toolsText: '',
  scriptEnabled: false,
  scriptEntry: 'main.py',
  scriptSource: '',
})

const cloneVisible = ref(false)
const cloneBusy = ref(false)
const cloneError = ref('')
const cloneSameSkill = ref(false)
const cloneName = ref('')
const cloneDescription = ref('')
const cloneVersion = ref<OrgSkillVersion | null>(null)

const importVisible = ref(false)
const importBusy = ref(false)
const importError = ref('')
const importJson = ref('')
const importTargetOrg = ref<number | null>(null)
const importArchiveBase64 = ref('')

const scriptOutputVisible = ref(false)
const scriptRunning = ref(false)
const scriptResult = ref<OrgSkillScriptRunResult | null>(null)
const scriptSourceVisible = ref(false)
const scriptSourceLoading = ref(false)
const scriptSourceEntry = ref('')
const scriptSourceText = ref('')
const scriptSourceSha = ref('')

const currentUserId = computed(() => userStore.userInfo?.id ?? null)
const isAdmin = computed(() => userStore.isAdmin)

const statusOptions = computed(() => [
  { label: t('orgSkills.filters.active'), value: 'active' },
  { label: t('orgSkills.filters.archived'), value: 'archived' },
  { label: t('orgSkills.filters.all'), value: 'all' },
])

const rollbackTarget = computed<number | null>(() => {
  const skill = selected.value
  if (!skill || skill.enabled_version_no === null) return null
  const candidates = skill.versions
    .filter((v) => v.review_status === 'approved' && v.version_no < (skill.enabled_version_no as number))
    .sort((a, b) => b.version_no - a.version_no)
  return candidates.length > 0 ? candidates[0].version_no : null
})

function isAuthor(version: OrgSkillVersion): boolean {
  return currentUserId.value !== null && version.created_by === currentUserId.value
}

function canReview(version: OrgSkillVersion): boolean {
  return isAdmin.value && !isAuthor(version)
}

function reviewTagType(status: OrgSkillVersion['review_status']): 'warning' | 'success' | 'error' {
  if (status === 'pending') return 'warning'
  if (status === 'approved') return 'success'
  return 'error'
}

function formatDate(value: string | null): string {
  if (!value) return '—'
  return formatDateTime(value, locale.value)
}

function previousVersion(version: OrgSkillVersion): OrgSkillVersion | null {
  if (!selected.value) return null
  const lower = selected.value.versions
    .filter((v) => v.version_no < version.version_no)
    .sort((a, b) => b.version_no - a.version_no)
  return lower.length > 0 ? lower[0] : null
}

async function load(): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    const data = apiUnwrap<OrgSkillListData>(
      await orgSkillsApi.list({ status: statusFilter.value, page: page.value, page_size: pageSize }),
    )
    rows.value = data?.items || []
    total.value = data?.total || 0
  } catch (error) {
    loadError.value = getErrorMessage(error) || t('orgSkills.loadFailed')
    rows.value = []
    total.value = 0
  } finally {
    loading.value = false
  }
  void loadPendingQueue()
}

async function loadPendingQueue(): Promise<void> {
  pendingLoading.value = true
  try {
    const collected: Array<{ skill: OrgSkillSummary; version: OrgSkillVersion }> = []
    let pageNo = 1
    let seen = 0
    // 分页扫描全部 active 技能（后端单页上限 100）；不再按技能详情 N+1。
    for (;;) {
      const list = apiUnwrap<OrgSkillListData>(
        await orgSkillsApi.list({ status: 'active', page: pageNo, page_size: 100 }),
      )
      const items = list?.items || []
      collected.push(
        ...items.flatMap((row) =>
          (row.pending_versions || []).map((version) => ({ skill: row, version })),
        ),
      )
      seen += items.length
      const total = list?.total || 0
      if (items.length === 0 || seen >= total || pageNo >= 100) break
      pageNo += 1
    }
    pendingRows.value = collected
  } catch {
    // 待审队列是辅助视图：失败不覆盖主列表错误态。
    pendingRows.value = []
  } finally {
    pendingLoading.value = false
  }
}

function applyFilter(): void {
  page.value = 1
  void load()
}

async function openDetail(skillId: string): Promise<void> {
  detailVisible.value = true
  detailLoading.value = true
  diff.value = null
  try {
    selected.value = apiUnwrap<OrgSkillDetail>(await orgSkillsApi.get(skillId))
  } catch (error) {
    message.error(getErrorMessage(error) || t('orgSkills.loadFailed'))
    detailVisible.value = false
  } finally {
    detailLoading.value = false
  }
}

async function refreshDetail(): Promise<void> {
  if (!selected.value) return
  try {
    selected.value = apiUnwrap<OrgSkillDetail>(await orgSkillsApi.get(selected.value.id))
  } catch {
    // 详情刷新失败保留旧视图；下一次动作/刷新会再试。
  }
}

async function runAction(key: string, fn: () => Promise<unknown>, successKey: string): Promise<void> {
  actionBusy.value = key
  try {
    await fn()
    message.success(t(successKey))
    await Promise.all([load(), refreshDetail()])
  } catch (error) {
    message.error(getErrorMessage(error) || t('orgSkills.actionFailed'))
  } finally {
    actionBusy.value = ''
  }
}

function approveVersion(skillId: string, version: OrgSkillVersion): void {
  void runAction(
    `approve-${skillId}-${version.version_no}`,
    () => orgSkillsApi.approve(skillId, version.version_no),
    'orgSkills.pendingQueue.approveSuccess',
  )
}

function rejectVersion(skillId: string, version: OrgSkillVersion): void {
  void runAction(
    `reject-${skillId}-${version.version_no}`,
    () => orgSkillsApi.reject(skillId, version.version_no),
    'orgSkills.pendingQueue.rejectSuccess',
  )
}
function enableVersion(version: OrgSkillVersion): void {
  if (!selected.value) return
  void runAction(
    `enable-${version.version_no}`,
    () => orgSkillsApi.enable(selected.value!.id, version.version_no),
    'orgSkills.detail.enableSuccess',
  )
}

function disableSkill(): void {
  if (!selected.value) return
  void runAction('disable', () => orgSkillsApi.disable(selected.value!.id), 'orgSkills.detail.disableSuccess')
}

function rollbackSkill(): void {
  if (!selected.value || rollbackTarget.value === null) return
  void runAction(
    'rollback',
    () => orgSkillsApi.rollback(selected.value!.id, rollbackTarget.value as number),
    'orgSkills.detail.rollbackSuccess',
  )
}

function archiveSkill(): void {
  if (!selected.value) return
  void runAction('archive', () => orgSkillsApi.archive(selected.value!.id), 'orgSkills.detail.archiveSuccess')
}

async function showDiff(version: OrgSkillVersion): Promise<void> {
  if (!selected.value) return
  const previous = previousVersion(version)
  if (!previous) return
  diffLoading.value = true
  try {
    diff.value = apiUnwrap<OrgSkillDiff>(
      await orgSkillsApi.diff(selected.value.id, previous.version_no, version.version_no),
    )
  } catch (error) {
    message.error(getErrorMessage(error) || t('orgSkills.actionFailed'))
  } finally {
    diffLoading.value = false
  }
}

// ── 批次六十：个人草稿 / 手工创作 / 克隆 / 导入导出 / 脚本 ─────────────

const composeTitle = computed(() => {
  if (compose.mode === 'draft') {
    return compose.draftId ? t('orgSkills.compose.editDraftTitle') : t('orgSkills.compose.createDraftTitle')
  }
  if (compose.skillId) {
    return t('orgSkills.compose.newVersionTitle', { name: selected.value?.name ?? '' })
  }
  return t('orgSkills.compose.create')
})

async function loadDrafts(): Promise<void> {
  draftsLoading.value = true
  try {
    const data = apiUnwrap<{ items: SkillDraft[] }>(await skillDraftsApi.list())
    drafts.value = data?.items || []
  } catch {
    // 草稿区是辅助视图：失败不覆盖主列表错误态。
    drafts.value = []
  } finally {
    draftsLoading.value = false
  }
}

function resetCompose(): void {
  compose.mode = 'org'
  compose.skillId = null
  compose.draftId = null
  compose.name = ''
  compose.description = ''
  compose.triggersText = ''
  compose.toolsText = ''
  compose.scriptEnabled = false
  compose.scriptEntry = 'main.py'
  compose.scriptSource = ''
  composeError.value = ''
}

function openCompose(mode: 'org' | 'draft' = 'org'): void {
  resetCompose()
  compose.mode = mode
  composeVisible.value = true
}

function applyPayloadToCompose(payload?: OrgSkillPayload | null): void {
  compose.triggersText = (payload?.trigger_phrases || []).join('\n')
  compose.toolsText = (payload?.tool_sequence || []).map((step) => step.tool_name).join('\n')
}

async function openComposeFromVersion(version: OrgSkillVersion): Promise<void> {
  if (!selected.value) return
  resetCompose()
  compose.mode = 'org'
  compose.skillId = selected.value.id
  applyPayloadToCompose(version.payload)
  compose.scriptEnabled = Boolean(version.script_entry)
  compose.scriptEntry = version.script_entry || 'main.py'
  compose.scriptSource = version.script_source || ''
  composeVisible.value = true
  try {
    const full = apiUnwrap<OrgSkillVersion>(
      await orgSkillsApi.getVersion(selected.value.id, version.version_no),
    )
    applyPayloadToCompose(full?.payload)
    compose.scriptEntry = full?.script_entry || compose.scriptEntry
    compose.scriptSource = full?.script_source || ''
  } catch {
    // 详情拉取失败时保留列表内已有的 payload 预填。
  }
}

async function openComposeFromDraft(draft: SkillDraft): Promise<void> {
  resetCompose()
  compose.mode = 'draft'
  compose.draftId = draft.id
  compose.name = draft.name
  compose.description = draft.description || ''
  applyPayloadToCompose(draft.payload)
  compose.scriptEnabled = Boolean(draft.script_entry)
  compose.scriptEntry = draft.script_entry || 'main.py'
  composeVisible.value = true
  try {
    const full = apiUnwrap<SkillDraft>(await skillDraftsApi.get(draft.id))
    compose.name = full?.name || compose.name
    compose.description = full?.description || ''
    applyPayloadToCompose(full?.payload)
    compose.scriptEntry = full?.script_entry || compose.scriptEntry
    compose.scriptSource = full?.script_source || ''
  } catch {
    // 同上：详情失败不阻断编辑。
  }
}

function buildComposeContent(): { payload: OrgSkillPayload; script: { entry: string; source: string } | null } {
  const triggers = compose.triggersText
    .split(/\r?\n/)
    .map((item) => item.trim())
    .filter(Boolean)
  const tools = compose.toolsText
    .split(/\r?\n/)
    .map((item) => item.trim())
    .filter(Boolean)
  if (triggers.length < 1 || triggers.length > 8) {
    throw new Error(t('orgSkills.compose.triggersInvalid'))
  }
  if (tools.length < 1 || tools.length > 8) {
    throw new Error(t('orgSkills.compose.toolsInvalid'))
  }
  const payload: OrgSkillPayload = {
    schema_version: 1,
    trigger_phrases: triggers,
    tool_sequence: tools.map((tool_name) => ({ tool_name })),
  }
  let script: { entry: string; source: string } | null = null
  if (compose.scriptEnabled) {
    const entry = compose.scriptEntry.trim()
    const source = compose.scriptSource
    if (!entry || !source.trim()) {
      throw new Error(t('orgSkills.compose.scriptInvalid'))
    }
    script = { entry, source }
  }
  return { payload, script }
}

async function submitCompose(): Promise<void> {
  if (composeBusy.value) return
  composeBusy.value = true
  composeError.value = ''
  try {
    const { payload, script } = buildComposeContent()
    if (compose.mode === 'draft') {
      const name = compose.name.trim()
      if (!name) throw new Error(t('orgSkills.saveNameRequired'))
      const body = {
        name,
        description: compose.description.trim() || null,
        payload,
        script,
      }
      if (compose.draftId) {
        await skillDraftsApi.update(compose.draftId, body)
        message.success(t('orgSkills.drafts.updated'))
      } else {
        await skillDraftsApi.create(body)
        message.success(t('orgSkills.drafts.created'))
      }
      composeVisible.value = false
      await loadDrafts()
      return
    }
    if (compose.skillId) {
      await orgSkillsApi.propose({ skill_id: compose.skillId, payload, script })
    } else {
      const name = compose.name.trim()
      if (!name) throw new Error(t('orgSkills.saveNameRequired'))
      await orgSkillsApi.propose({
        name,
        description: compose.description.trim() || null,
        payload,
        script,
      })
    }
    message.success(t('orgSkills.saveSuccess'))
    composeVisible.value = false
    await Promise.all([load(), refreshDetail()])
  } catch (error) {
    composeError.value = getErrorMessage(error) || t('orgSkills.saveFailed')
  } finally {
    composeBusy.value = false
  }
}

async function submitDraft(draft: SkillDraft): Promise<void> {
  if (draftBusy.value) return
  draftBusy.value = `submit-${draft.id}`
  try {
    await skillDraftsApi.submit(draft.id)
    message.success(t('orgSkills.drafts.submitted'))
    await Promise.all([loadDrafts(), load()])
  } catch (error) {
    message.error(getErrorMessage(error) || t('orgSkills.actionFailed'))
  } finally {
    draftBusy.value = ''
  }
}

function openClone(version: OrgSkillVersion): void {
  cloneVersion.value = version
  cloneSameSkill.value = true
  cloneName.value = ''
  cloneDescription.value = ''
  cloneError.value = ''
  cloneVisible.value = true
}

async function submitClone(): Promise<void> {
  if (!selected.value || !cloneVersion.value || cloneBusy.value) return
  if (!cloneSameSkill.value && !cloneName.value.trim()) {
    cloneError.value = t('orgSkills.saveNameRequired')
    return
  }
  cloneBusy.value = true
  cloneError.value = ''
  try {
    const body = cloneSameSkill.value
      ? { skill_id: selected.value.id }
      : { name: cloneName.value.trim(), description: cloneDescription.value.trim() || null }
    await orgSkillsApi.clone(selected.value.id, cloneVersion.value.version_no, body)
    message.success(t('orgSkills.clone.success'))
    cloneVisible.value = false
    await Promise.all([load(), refreshDetail()])
  } catch (error) {
    cloneError.value = getErrorMessage(error) || t('orgSkills.actionFailed')
  } finally {
    cloneBusy.value = false
  }
}

function openImport(): void {
  importVisible.value = true
  importError.value = ''
  importJson.value = ''
  importArchiveBase64.value = ''
  importTargetOrg.value = null
}

function bytesToBase64(bytes: Uint8Array): string {
  let binary = ''
  const chunk = 0x8000
  for (let index = 0; index < bytes.length; index += chunk) {
    binary += String.fromCharCode(...bytes.subarray(index, index + chunk))
  }
  return btoa(binary)
}

async function onImportFile(event: Event): Promise<void> {
  const file = (event.target as HTMLInputElement).files?.[0]
  if (!file) return
  importError.value = ''
  try {
    if (file.name.toLowerCase().endsWith('.zip')) {
      const buffer = await file.arrayBuffer()
      importArchiveBase64.value = bytesToBase64(new Uint8Array(buffer))
      importJson.value = ''
    } else {
      importJson.value = await file.text()
      importArchiveBase64.value = ''
    }
  } catch {
    importError.value = t('orgSkills.import.readFailed')
  }
}

async function submitImport(): Promise<void> {
  if (importBusy.value) return
  importBusy.value = true
  importError.value = ''
  try {
    let body: OrgSkillImportPayload
    if (importArchiveBase64.value) {
      body = { archive_base64: importArchiveBase64.value }
    } else {
      if (!importJson.value.trim()) throw new Error(t('orgSkills.import.needBundle'))
      let parsed: OrgSkillBundle
      try {
        parsed = JSON.parse(importJson.value) as OrgSkillBundle
      } catch {
        throw new Error(t('orgSkills.import.invalidJson'))
      }
      body = { bundle: parsed }
    }
    if (importTargetOrg.value) {
      body.target_organization_id = importTargetOrg.value
    }
    const result = apiUnwrap<OrgSkillImportResult>(await orgSkillsApi.importBundle(body))
    message.success(t('orgSkills.import.success', { name: result?.skill?.name ?? '' }))
    importVisible.value = false
    await Promise.all([load(), loadDrafts()])
  } catch (error) {
    importError.value = getErrorMessage(error) || t('orgSkills.import.failed')
  } finally {
    importBusy.value = false
  }
}

function downloadBlob(blob: Blob, filename: string): void {
  if (typeof URL === 'undefined' || typeof URL.createObjectURL !== 'function') return
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  anchor.click()
  URL.revokeObjectURL(url)
}

async function exportBundle(version: OrgSkillVersion, format: 'json' | 'zip'): Promise<void> {
  if (!selected.value) return
  try {
    if (format === 'zip') {
      const response = (await orgSkillsApi.exportBundleZip(selected.value.id, version.version_no)) as {
        data?: Blob
      }
      const payload = response?.data
      if (!(payload instanceof Blob)) throw new Error(t('orgSkills.export.failed'))
      downloadBlob(payload, 'skill-bundle.zip')
    } else {
      const bundle = apiUnwrap<OrgSkillBundle>(
        await orgSkillsApi.exportBundle(selected.value.id, version.version_no),
      )
      downloadBlob(
        new Blob([JSON.stringify(bundle, null, 2)], { type: 'application/json' }),
        'skill-bundle.json',
      )
    }
    message.success(t('orgSkills.export.success'))
  } catch (error) {
    message.error(getErrorMessage(error) || t('orgSkills.export.failed'))
  }
}

async function discardDraft(draft: SkillDraft): Promise<void> {
  if (draftBusy.value) return
  draftBusy.value = `discard-${draft.id}`
  try {
    await skillDraftsApi.discard(draft.id)
    message.success(t('orgSkills.drafts.discarded'))
    await loadDrafts()
  } catch (error) {
    message.error(getErrorMessage(error) || t('orgSkills.actionFailed'))
  } finally {
    draftBusy.value = ''
  }
}

async function viewScript(version: OrgSkillVersion): Promise<void> {
  if (!selected.value) return
  scriptSourceEntry.value = version.script_entry || ''
  scriptSourceText.value = version.script_source || ''
  scriptSourceSha.value = version.script_sha256 || ''
  scriptSourceVisible.value = true
  scriptSourceLoading.value = true
  try {
    const full = apiUnwrap<OrgSkillVersion>(
      await orgSkillsApi.getVersion(selected.value.id, version.version_no),
    )
    scriptSourceEntry.value = full?.script_entry || scriptSourceEntry.value
    scriptSourceText.value = full?.script_source || ''
    scriptSourceSha.value = full?.script_sha256 || scriptSourceSha.value
  } catch (error) {
    message.error(getErrorMessage(error) || t('orgSkills.actionFailed'))
  } finally {
    scriptSourceLoading.value = false
  }
}

async function runScript(version: OrgSkillVersion): Promise<void> {
  if (!selected.value || scriptRunning.value) return
  scriptRunning.value = true
  try {
    const result = apiUnwrap<OrgSkillScriptRunResult>(
      await orgSkillsApi.runScript(selected.value.id, version.version_no),
    )
    scriptResult.value = result ?? null
    scriptOutputVisible.value = true
  } catch (error) {
    message.error(getErrorMessage(error) || t('orgSkills.script.failed'))
  } finally {
    scriptRunning.value = false
  }
}

onMounted(() => {
  void load()
  void loadDrafts()
})
</script>
