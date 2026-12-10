import request from '@/utils/request'
import type { AxiosResponse } from 'axios'

/** IM 渠道（后端永不回传明文/密文密钥，只回 has_* 布尔与掩码状态）。 */
export interface ImChannel {
  id: string
  organization_id: number
  provider: 'feishu' | 'dingtalk' | 'slack'
  name: string
  app_id: string
  enabled: boolean
  has_app_secret: boolean
  has_signing_secret: boolean
  has_verification_token: boolean
  webhook_url: string
  interactions_url?: string
  created_by: number | null
  created_at: string
  updated_at: string | null
}

export interface ImChannelList {
  items: ImChannel[]
}

export interface ImChannelCreatePayload {
  organization_id?: number
  provider: 'feishu' | 'dingtalk' | 'slack'
  name: string
  app_id?: string
  app_secret: string
  signing_secret?: string | null
  verification_token?: string | null
  enabled?: boolean
}

export interface ImChannelUpdatePayload {
  name?: string
  app_id?: string
  app_secret?: string
  signing_secret?: string | null
  verification_token?: string | null
  enabled?: boolean
}

export interface ImRotateSecretsPayload {
  app_secret?: string
  signing_secret?: string | null
  verification_token?: string | null
}

export interface ImTestSendPayload {
  external_chat_id?: string
  session_webhook?: string
  text?: string
}

export interface ImTestSendResult {
  success: boolean
  status_code: number | null
  error_code: string | null
  latency_ms: number
}

export interface ImBinding {
  id: string
  organization_id: number
  channel_id: string
  external_tenant_id: string
  external_chat_id: string
  external_user_id: string
  docmind_user_id: number | null
  default_agent_id: string | null
  session_mode: 'per_user' | 'per_chat'
  created_at: string
}

export interface ImBindingList {
  items: ImBinding[]
}

export interface ImBindingCreatePayload {
  external_tenant_id?: string
  external_chat_id: string
  external_user_id: string
  docmind_user_id?: number | null
  default_agent_id?: string | null
  session_mode?: 'per_user' | 'per_chat'
}

export interface ImBindingUpdatePayload {
  docmind_user_id?: number | null
  default_agent_id?: string | null
  session_mode?: 'per_user' | 'per_chat'
}

/** 入站事件安全视图（无 payload/回复正文）。 */
export interface ImInboundEvent {
  id: string
  channel_id: string
  organization_id: number
  provider: string
  event_id: string
  event_type: string
  status: 'received' | 'processing' | 'replying' | 'succeeded' | 'failed' | 'ignored'
  payload_hash: string
  binding_status: string
  reply_kind: string | null
  reply_attempts: number
  reply_error: string | null
  last_error_code: string | null
  attempts: number
  external_chat_id: string
  external_user_id: string
  received_at: string
  processed_at: string | null
  reply_sent_at: string | null
}

export interface ImInboundEventList {
  items: ImInboundEvent[]
}

const SILENT = { headers: { 'X-Silent-Error': '1' } }

export function listImChannels(
  organizationId: number
): Promise<AxiosResponse<{ success: boolean; data: ImChannelList }>> {
  return request.get(`/im/channels`, { ...SILENT, params: { organization_id: organizationId } })
}

export function createImChannel(
  payload: ImChannelCreatePayload
): Promise<AxiosResponse<{ success: boolean; data: ImChannel }>> {
  return request.post(`/im/channels`, payload, SILENT)
}

export function updateImChannel(
  channelId: string,
  payload: ImChannelUpdatePayload
): Promise<AxiosResponse<{ success: boolean; data: ImChannel }>> {
  return request.patch(`/im/channels/${channelId}`, payload, SILENT)
}

export function deleteImChannel(
  channelId: string
): Promise<AxiosResponse<{ success: boolean; data: { deleted: boolean; id: string } }>> {
  return request.delete(`/im/channels/${channelId}`, SILENT)
}

export function rotateImChannelSecrets(
  channelId: string,
  payload: ImRotateSecretsPayload
): Promise<AxiosResponse<{ success: boolean; data: ImChannel }>> {
  return request.post(`/im/channels/${channelId}/rotate-secret`, payload, SILENT)
}

export function testImChannelSend(
  channelId: string,
  payload: ImTestSendPayload
): Promise<AxiosResponse<{ success: boolean; data: ImTestSendResult }>> {
  return request.post(`/im/channels/${channelId}/test`, payload, SILENT)
}

export function listImBindings(
  channelId: string
): Promise<AxiosResponse<{ success: boolean; data: ImBindingList }>> {
  return request.get(`/im/channels/${channelId}/bindings`, SILENT)
}

export function createImBinding(
  channelId: string,
  payload: ImBindingCreatePayload
): Promise<AxiosResponse<{ success: boolean; data: ImBinding }>> {
  return request.post(`/im/channels/${channelId}/bindings`, payload, SILENT)
}

export function updateImBinding(
  bindingId: string,
  payload: ImBindingUpdatePayload
): Promise<AxiosResponse<{ success: boolean; data: ImBinding }>> {
  return request.patch(`/im/bindings/${bindingId}`, payload, SILENT)
}

export function deleteImBinding(
  bindingId: string
): Promise<AxiosResponse<{ success: boolean; data: { deleted: boolean; id: string } }>> {
  return request.delete(`/im/bindings/${bindingId}`, SILENT)
}

export function listImChannelEvents(
  channelId: string,
  params: { status?: string; limit?: number } = {}
): Promise<AxiosResponse<{ success: boolean; data: ImInboundEventList }>> {
  return request.get(`/im/channels/${channelId}/events`, { ...SILENT, params })
}
