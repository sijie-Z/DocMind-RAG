export type OrgQuotaErrorCode = 'ORG_TOKEN_QUOTA_EXCEEDED' | 'ORG_COST_QUOTA_EXCEEDED'

export const isOrgQuotaErrorCode = (value: unknown): value is OrgQuotaErrorCode =>
  value === 'ORG_TOKEN_QUOTA_EXCEEDED' || value === 'ORG_COST_QUOTA_EXCEEDED'

/**
 * 后端只在已认证/有组织上下文的入口返回 used/quota；匿名公开入口把 detail
 * 收敛为 { reset_at }（租户用量最小化）。只有拿到数值用量时才展示详细文案，
 * 否则回退到不含用量的通用文案。
 */
export const hasDetailedQuota = (detail: unknown): boolean => {
  if (!detail || typeof detail !== 'object') return false
  const { used, quota } = detail as Record<string, unknown>
  if (used === null || used === undefined || quota === null || quota === undefined) {
    return false
  }
  return Number.isFinite(Number(used)) && Number.isFinite(Number(quota))
}

export function quotaMessageKey(code: unknown, detail: unknown): string {
  const base =
    code === 'ORG_COST_QUOTA_EXCEEDED'
      ? 'errors.orgCostQuotaExceeded'
      : 'errors.orgTokenQuotaExceeded'
  return hasDetailedQuota(detail) ? `${base}Detailed` : base
}
