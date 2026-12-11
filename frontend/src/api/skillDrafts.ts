/**
 * 个人技能草稿 API 客户端（批次六十 B）。
 *
 * 口径：草稿作者私有（后端按 org+user 过滤，跨用户/跨组织 404）；提交只写
 * 组织 pending 版本，绝不自动启用；全部端点仅 JWT（API Key 403）。
 */
import request from '@/utils/request'
import type {
  OrgSkillPayload,
  OrgSkillSummary,
  OrgSkillVersion,
  OrgSkillReviewStatus,
} from '@/api/orgSkills'

export type SkillDraftStatus = 'draft' | 'submitted' | 'discarded'

export interface SkillDraft {
  id: string
  organization_id: number
  user_id: number
  source_skill_id: string | null
  source_version_no: number | null
  name: string
  description: string | null
  payload: OrgSkillPayload
  payload_sha256: string
  script_entry: string | null
  script_sha256: string | null
  script_source?: string | null
  status: SkillDraftStatus
  submitted_skill_id: string | null
  submitted_version_no: number | null
  created_at: string | null
  updated_at: string | null
}

export interface SkillDraftListData {
  items: SkillDraft[]
  total: number
}

export interface SkillDraftCreatePayload {
  name?: string
  description?: string | null
  payload?: OrgSkillPayload
  script?: { entry: string; source: string } | null
  source_skill_id?: string
  source_version_no?: number
}

export interface SkillDraftUpdatePayload {
  name?: string
  description?: string | null
  payload?: OrgSkillPayload
  script?: { entry: string; source: string } | null
}

export interface SkillDraftSubmitResult {
  skill: OrgSkillSummary
  version: OrgSkillVersion
  review_status: OrgSkillReviewStatus
}

const SILENT_HEADERS = { headers: { 'X-Silent-Error': '1' } }

export const skillDraftsApi = {
  list(params?: { status?: SkillDraftStatus }) {
    return request.get('/skill-drafts', { params })
  },

  create(payload: SkillDraftCreatePayload) {
    return request.post('/skill-drafts', payload, SILENT_HEADERS)
  },

  get(draftId: string) {
    return request.get(`/skill-drafts/${encodeURIComponent(draftId)}`)
  },

  update(draftId: string, payload: SkillDraftUpdatePayload) {
    return request.put(`/skill-drafts/${encodeURIComponent(draftId)}`, payload, SILENT_HEADERS)
  },

  submit(draftId: string) {
    return request.post(`/skill-drafts/${encodeURIComponent(draftId)}/submit`, {}, SILENT_HEADERS)
  },

  /** 丢弃草稿（终态留档、释放每用户配额；不物理删除）。 */
  discard(draftId: string) {
    return request.post(`/skill-drafts/${encodeURIComponent(draftId)}/discard`, {}, SILENT_HEADERS)
  },
}
