<template>
  <!-- B5 · 注册后 4 步清单：完成态由真实数据推导；跳过折叠为常驻入口，不消失 -->
  <section
    v-if="statsReady"
    data-testid="onboarding-checklist"
    :aria-busy="statsLoading"
    class="onboarding-card"
  >
    <!-- 折叠态（跳过之后）：保留进度与再次查看入口 -->
    <div
      v-if="showCollapsed"
      data-testid="onboarding-collapsed"
      class="onboarding-collapsed"
    >
      <div class="flex items-center gap-3 min-w-0">
        <div class="onboarding-icon">
          <n-icon size="19"><RocketOutline /></n-icon>
        </div>
        <div class="min-w-0">
          <p class="onboarding-title truncate">{{ t('dashboard.onboarding.title') }}</p>
          <p class="onboarding-sub truncate">
            <span data-testid="onboarding-progress">{{ progressText }}</span>
            · {{ allDone ? t('dashboard.onboarding.completedHint') : t('dashboard.onboarding.skippedHint') }}
          </p>
        </div>
      </div>
      <n-button size="small" type="primary" secondary data-testid="onboarding-expand" @click="expand">
        {{ t('dashboard.onboarding.show') }}
      </n-button>
    </div>

    <!-- 展开态：4 步清单 -->
    <div v-else data-testid="onboarding-steps">
      <div class="onboarding-head">
        <div class="flex items-center gap-3 min-w-0">
          <div class="onboarding-icon">
            <n-icon size="19"><RocketOutline /></n-icon>
          </div>
          <div class="min-w-0">
            <h3 class="onboarding-title truncate">{{ t('dashboard.onboarding.title') }}</h3>
            <p class="onboarding-sub truncate">{{ t('dashboard.onboarding.subtitle') }}</p>
          </div>
        </div>
        <div class="onboarding-actions">
          <span data-testid="onboarding-progress" class="onboarding-progress">
            {{ progressText }}
          </span>
          <!-- T8：父级统计刷新在途时局部 loading；块本身保持挂载，重试入口不消失 -->
          <div
            v-if="statsLoading"
            data-testid="onboarding-refreshing"
            role="status"
            aria-live="polite"
            class="onboarding-refreshing"
          >
            <n-spin :size="14" aria-hidden="true" />
            {{ t('common.loading') }}
          </div>
          <n-button text size="small" :loading="llmLoading" data-testid="onboarding-refresh" @click="refreshAll">
            {{ t('dashboard.onboarding.refresh') }}
          </n-button>
          <n-button text size="small" data-testid="onboarding-skip" @click="skip">
            {{ t('dashboard.onboarding.skip') }}
          </n-button>
        </div>
      </div>

      <div class="onboarding-grid">
        <div
          v-for="(step, idx) in steps"
          :key="step.key"
          :data-testid="`onboarding-step-${step.key}`"
          :data-done="step.done ? 'true' : 'false'"
          class="onboarding-step"
          :class="{ 'is-done': step.done }"
        >
          <div class="onboarding-step-top">
            <span class="onboarding-step-index">
              {{ t('dashboard.onboarding.stepLabel', { index: idx + 1 }) }}
            </span>
            <n-icon :size="19" :class="step.done ? 'onboarding-step-check is-done' : 'onboarding-step-check'">
              <CheckmarkCircleOutline v-if="step.done" />
              <EllipseOutline v-else />
            </n-icon>
          </div>
          <p class="onboarding-step-title">{{ step.title }}</p>
          <p class="onboarding-step-desc">{{ step.desc }}</p>
          <n-button
            v-if="step.route && !step.done"
            size="tiny"
            secondary
            type="primary"
            :data-testid="`onboarding-action-${step.key}`"
            @click="$router.push(step.route)"
          >
            {{ step.action }}
          </n-button>
          <span v-else-if="step.key === 'model' && !step.done" class="onboarding-step-hint">
            {{ modelStatusText }}
          </span>
          <span v-else-if="step.done" class="onboarding-step-done">
            {{ t('dashboard.onboarding.done') }}
          </span>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  CheckmarkCircleOutline,
  EllipseOutline,
  RocketOutline,
} from '@vicons/ionicons5'
import { getLLMStatus } from '@/api/monitoring'
import { NButton, NIcon, NSpin } from 'naive-ui'

/**
 * B5 · 注册后 4 步清单（连模型 → 建知识库 → 传文档 → 首次问答）。
 *
 * 完成态口径（优先真实数据）：
 * - 连模型：GET /monitoring/llm-status 的 configured（服务端实际生效配置）；
 * - 建知识库：file_count > 0（知识库中已有文档条目）；
 * - 传文档：knowledge_count > 0（文档完成索引，可被检索）；
 * - 首次问答：message_count >= 2（至少一轮用户提问 + 助手回答）。
 *
 * 跳过/恢复：跳过只折叠清单，不删除；折叠态按用户写入 localStorage
 * （docmind.onboarding.skipped.<userId>），刷新/重登后恢复，换账号互不影响。
 */
const props = defineProps<{
  /** 父级「曾就绪」记忆位：首次 ready 后恒为 true，刷新期间清单不卸载 */
  statsReady: boolean
  /** 父级统计刷新在途：清单内显示局部 loading（不阻塞块内重试） */
  statsLoading?: boolean
  fileCount: number
  knowledgeCount: number
  messageCount: number
  userId?: number
}>()

const emit = defineEmits<{ refresh: [] }>()

const { t } = useI18n()

const llmConfigured = ref<boolean | null>(null)
const llmChecked = ref(false)
const llmError = ref(false)
const llmLoading = ref(false)
const collapsed = ref(false)
const userExpanded = ref(false)

const skippedKey = computed(() => `docmind.onboarding.skipped.${props.userId ?? 'guest'}`)

function syncFromStorage() {
  try {
    collapsed.value = localStorage.getItem(skippedKey.value) === '1'
  } catch {
    collapsed.value = false
  }
}

function skip() {
  collapsed.value = true
  try {
    localStorage.setItem(skippedKey.value, '1')
  } catch {
    /* 隐私模式/存储不可用时仅本次会话折叠 */
  }
}

function expand() {
  collapsed.value = false
  userExpanded.value = true
  try {
    localStorage.removeItem(skippedKey.value)
  } catch {
    /* 同上 */
  }
}

/** 模型状态请求序号：并发重检时只认最新一次响应（旧响应成功/失败均丢弃） */
let modelSeq = 0

async function checkModel() {
  const seq = ++modelSeq
  llmLoading.value = true
  llmError.value = false
  try {
    const res = await getLLMStatus()
    if (seq !== modelSeq) return
    llmConfigured.value = res.data?.data?.configured === true
  } catch {
    if (seq !== modelSeq) return
    // 网络/服务失败 ≠ 未配置：保持 null 并单独提示，避免误报「未检测到模型」
    llmConfigured.value = null
    llmError.value = true
  } finally {
    if (seq === modelSeq) {
      llmChecked.value = true
      llmLoading.value = false
    }
  }
}

/** 模型步骤状态文案：检查中 / 检查失败 / 确认未配置，三种状态不混为一谈。 */
const modelStatusText = computed(() => {
  // 请求在途一律显示「检查中」：重检时不得先闪回上一次的「未配置」文案
  if (llmLoading.value || !llmChecked.value) return t('dashboard.onboarding.steps.model.checking')
  if (llmError.value) return t('dashboard.onboarding.steps.model.unknown')
  return t('dashboard.onboarding.steps.model.hint')
})

/** 重新检查：本地模型状态 + 让父级重拉统计/会话（步骤 2-4 的真实数据）。 */
function refreshAll() {
  emit('refresh')
  void checkModel()
}

onMounted(() => {
  syncFromStorage()
  void checkModel()
})

watch(skippedKey, syncFromStorage)

const steps = computed(() => [
  {
    key: 'model',
    done: llmConfigured.value === true,
    title: t('dashboard.onboarding.steps.model.title'),
    desc: t('dashboard.onboarding.steps.model.desc'),
    action: '',
    route: '',
  },
  {
    key: 'knowledge',
    done: props.fileCount > 0,
    title: t('dashboard.onboarding.steps.knowledge.title'),
    desc: t('dashboard.onboarding.steps.knowledge.desc'),
    action: t('dashboard.onboarding.steps.knowledge.action'),
    route: '/knowledge',
  },
  {
    key: 'upload',
    done: props.knowledgeCount > 0,
    title: t('dashboard.onboarding.steps.upload.title'),
    desc: t('dashboard.onboarding.steps.upload.desc'),
    action: t('dashboard.onboarding.steps.upload.action'),
    route: '/knowledge',
  },
  {
    key: 'chat',
    done: props.messageCount >= 2,
    title: t('dashboard.onboarding.steps.chat.title'),
    desc: t('dashboard.onboarding.steps.chat.desc'),
    action: t('dashboard.onboarding.steps.chat.action'),
    route: '/chat',
  },
])

const doneCount = computed(() => steps.value.filter((s) => s.done).length)
const allDone = computed(() => steps.value.length > 0 && doneCount.value === steps.value.length)
// 全部完成后默认收成一行摘要（避免已完成清单压过「开始做事」）；用户展开后本次会话保持展开。
const showCollapsed = computed(() => collapsed.value || (allDone.value && !userExpanded.value))
const progressText = computed(() =>
  t('dashboard.onboarding.progress', { done: doneCount.value, total: steps.value.length }),
)
</script>

<style scoped>
.onboarding-card {
  border-radius: 18px;
  border: 1px solid var(--c-border);
  background: var(--c-surface);
  box-shadow: var(--shadow-card);
  overflow: hidden;
}
.onboarding-collapsed {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 18px;
}
.onboarding-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 38px;
  height: 38px;
  flex-shrink: 0;
  border-radius: 11px;
  background: var(--c-accent-bg);
  color: var(--c-primary);
}
.onboarding-title {
  font-size: 14.5px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--c-text-1);
}
.onboarding-sub {
  margin-top: 2px;
  font-size: 12.5px;
  color: var(--c-text-4);
}
.onboarding-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 16px 18px;
  border-bottom: 1px solid var(--c-hairline);
}
.onboarding-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}
.onboarding-progress {
  display: inline-flex;
  align-items: center;
  height: 24px;
  padding: 0 10px;
  border-radius: 999px;
  background: var(--c-primary-soft);
  color: var(--c-primary);
  font-size: 12px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
.onboarding-refreshing {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  color: var(--c-text-4);
}
.onboarding-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
  padding: 16px 18px 18px;
}
@media (max-width: 1279px) {
  .onboarding-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
@media (max-width: 767px) {
  .onboarding-grid {
    grid-template-columns: minmax(0, 1fr);
    padding: 14px;
  }
  .onboarding-head,
  .onboarding-collapsed {
    padding: 14px;
  }
}
.onboarding-step {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 14px;
  border-radius: 14px;
  border: 1px solid var(--c-hairline);
  background: var(--c-surface-2);
  min-width: 0;
  transition:
    border-color var(--dur-2) var(--ease-out),
    background-color var(--dur-2) var(--ease-out);
}
.onboarding-step.is-done {
  border-color: rgba(26, 127, 55, 0.2);
  background: var(--c-success-bg);
}
.onboarding-step-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.onboarding-step-index {
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.04em;
  color: var(--c-text-4);
}
.onboarding-step-check {
  color: var(--c-text-5);
}
.onboarding-step-check.is-done {
  color: var(--c-success);
}
.onboarding-step-title {
  font-size: 13.5px;
  font-weight: 600;
  letter-spacing: -0.005em;
  color: var(--c-text-1);
}
.onboarding-step-desc {
  flex: 1 1 auto;
  font-size: 12px;
  line-height: 1.5;
  color: var(--c-text-3);
}
.onboarding-step-hint {
  font-size: 12px;
  color: var(--c-warning);
}
.onboarding-step-done {
  font-size: 12px;
  font-weight: 500;
  color: var(--c-success);
}
</style>
