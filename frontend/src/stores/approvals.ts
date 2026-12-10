/**
 * 审批角标 store（批次五十六）。
 *
 * 只保存「当前可见范围内的 pending_count」，用于侧栏菜单角标：
 * - 单飞 + 15s 节流（布局层 60s 轮询 + 窗口重新可见时刷新，有界频率）；
 * - 失败诚实地归零/保留旧值但不伪造数量（lastError 供调试/样式点）；
 * - 身份/组织切换由调用方显式 reset/refresh。
 */
import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import { apiUnwrap } from '@/utils/apiUnwrap'
import { getApprovalCounts, type ApprovalCountsData } from '@/api/approvals'

const MIN_REFRESH_INTERVAL_MS = 15_000

export const useApprovalsStore = defineStore('approvals', () => {
  const pendingCount = ref(0)
  const lastError = ref(false)
  const orgId = ref<number | null>(null)
  let inflight: Promise<void> | null = null
  let lastLoadedAt = 0

  const badgeValue = computed(() => Math.min(pendingCount.value, 99))

  function reset(): void {
    pendingCount.value = 0
    lastError.value = false
    orgId.value = null
    lastLoadedAt = 0
    inflight = null
  }

  /** 列表响应自带 pending_count 时同步角标（避免页面已刷新、菜单仍旧值）。 */
  function setPendingCount(count: number): void {
    pendingCount.value = Math.max(0, Number(count) || 0)
    lastError.value = false
    lastLoadedAt = Date.now()
  }

  async function refresh(id: number | null, options: { force?: boolean } = {}): Promise<void> {
    if (id == null) {
      reset()
      return
    }
    orgId.value = id
    if (!options.force && Date.now() - lastLoadedAt < MIN_REFRESH_INTERVAL_MS) {
      return
    }
    if (inflight) return inflight
    inflight = (async () => {
      try {
        const res = await getApprovalCounts(id)
        const data = apiUnwrap<ApprovalCountsData>(res)
        pendingCount.value = Math.max(0, Number(data?.pending_count) || 0)
        lastError.value = false
      } catch {
        // 角标失败不弹出全局错误；保留旧值，明确标记错误态。
        lastError.value = true
      } finally {
        lastLoadedAt = Date.now()
        inflight = null
      }
    })()
    return inflight
  }

  return { pendingCount, badgeValue, lastError, orgId, refresh, reset, setPendingCount }
})
