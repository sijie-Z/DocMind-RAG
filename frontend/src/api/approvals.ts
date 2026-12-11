/**
 * 统一审批收件箱 API（批次五十六）。
 *
 * 后端契约：GET /organizations/{org_id}/approvals[/counts|/{approval_id}]
 * - 组织管理员 + VIEW_ORGANIZATION 看全组织；普通成员只看本人；
 * - 参数摘要已脱敏/截断（不含完整参数/密钥/query/回答）；
 * - 决策复用既有 POST /agent/tasks/{task_id}/approval（不新增决策端点）。
 */
import request from '@/utils/request'
import { getToken } from '@/utils/auth'
import type { AxiosResponse } from 'axios'
import type { ApiResponse } from '@/types/common'

export type ApprovalStatus = 'pending' | 'approved' | 'rejected' | 'expired' | 'cancelled'
export type ApprovalStatusFilter =
  | 'pending'
  | 'decided'
  | 'all'
  | 'approved'
  | 'rejected'
  | 'expired'
  | 'cancelled'

export interface ApprovalPerson {
  user_id: number | null
  username: string | null
}

export interface ApprovalItem {
  approval_id: string
  args_hash: string
  task_id: string
  session_id: string | null
  tool_name: string
  risk_level: string | null
  reason_code: string | null
  args_summary: string[]
  args_summary_available: boolean
  args_redacted: boolean
  requester: ApprovalPerson
  status: ApprovalStatus
  decision: 'approve' | 'deny' | null
  decision_by: ApprovalPerson | null
  created_at: string | null
  expires_at: string | null
  decided_at: string | null
  run_status: string
  more_pending: number
  can_decide: boolean
}

export interface ApprovalListData {
  approvals: ApprovalItem[]
  total: number
  page: number
  page_size: number
  has_more: boolean
  /** 键集游标：取下一页时原样回传；超过页码 offset 上限后只能靠它继续。 */
  next_cursor: string | null
  pending_count: number
  pending_total: number
  scope: 'organization' | 'self'
}

export interface ApprovalCountsData {
  pending_count: number
  pending_total: number
  expired_count: number
  scope: 'organization' | 'self'
}

export interface ApprovalListQuery {
  status?: ApprovalStatusFilter
  page?: number
  page_size?: number
  /** keyset 游标（上一页 next_cursor）；提供后忽略 page 偏移。 */
  cursor?: string
  task_id?: string
  session_id?: string
  tool_name?: string
  requester_id?: number
  created_after?: string
  created_before?: string
}

export interface ApprovalDecisionInput {
  decision: 'approve' | 'deny'
  approval_id?: string
  modified_instruction?: string
  note?: string
}

export interface ApprovalDecisionError extends Error {
  status?: number
  detail?: string
}

/** 列表（X-Silent-Error：页面自行呈现空/错态，避免通用 toast 盖掉业务文案）。 */
export function listApprovals(
  orgId: number,
  params: ApprovalListQuery,
): Promise<AxiosResponse<ApiResponse<ApprovalListData>>> {
  return request.get(`/organizations/${orgId}/approvals`, {
    params,
    headers: { 'X-Silent-Error': '1' },
  })
}

/** 轻量角标计数（菜单轮询；后端按可见范围统计）。 */
export function getApprovalCounts(
  orgId: number,
): Promise<AxiosResponse<ApiResponse<ApprovalCountsData>>> {
  return request.get(`/organizations/${orgId}/approvals/counts`, {
    headers: { 'X-Silent-Error': '1' },
  })
}

/** 详情（脱敏摘要 + 关联 run 元数据）。 */
export function getApproval(
  orgId: number,
  approvalId: string,
): Promise<AxiosResponse<ApiResponse<ApprovalItem>>> {
  return request.get(
    `/organizations/${orgId}/approvals/${encodeURIComponent(approvalId)}`,
    { headers: { 'X-Silent-Error': '1' } },
  )
}

/**
 * 审批决策（复用既有端点；不消费续跑 SSE——收件箱只关心决定是否被受理，
 * 随后刷新列表/角标）。失败保留 HTTP 状态与后端 detail，供 409 明确提示。
 */
export async function decideApprovalFromInbox(
  taskId: string,
  input: ApprovalDecisionInput,
): Promise<{ status: number }> {
  const token = getToken()
  const baseUrl = import.meta.env.VITE_API_BASE_URL || '/api/v1'
  const response = await fetch(`${baseUrl}/agent/tasks/${taskId}/approval`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-Silent-Error': '1',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify({
      decision: input.decision,
      approval_id: input.approval_id || undefined,
      modified_instruction: input.modified_instruction || undefined,
      note: input.note || undefined,
    }),
  })
  if (!response.ok) {
    const failure = new Error(
      `Approval request failed: ${response.status}`,
    ) as ApprovalDecisionError
    failure.status = response.status
    try {
      const body = await response.json()
      const raw = body?.detail ?? body?.message
      if (raw !== undefined) {
        failure.detail = Array.isArray(raw)
          ? raw
              .map((entry: unknown) =>
                entry && typeof entry === 'object' && 'msg' in entry
                  ? String((entry as { msg: unknown }).msg)
                  : String(entry),
              )
              .join('; ')
          : String(raw)
      }
    } catch {
      // 非 JSON 错误体：保留状态码
    }
    throw failure
  }
  // 决定已记账；不再跟随续跑流（页面刷新列表/角标即可）。
  try {
    await response.body?.cancel()
  } catch {
    // 取消失败不影响已受理的决定
  }
  return { status: response.status }
}
