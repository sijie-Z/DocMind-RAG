import request from '@/utils/request'
import type { AxiosResponse } from 'axios'

/** 组织出站 Webhook 端点（列表/更新响应，永不包含 secret 或密文）。 */
export interface OutboundWebhookEndpoint {
  id: number
  organization_id: number
  name: string
  url: string
  events: string[]
  enabled: boolean
  created_by: number | null
  created_at: string
  updated_at: string | null
  last_delivery_status: string | null
  last_delivery_at: string | null
}

/** 创建响应：`secret` 明文只返回这一次。 */
export interface OutboundWebhookCreated extends OutboundWebhookEndpoint {
  secret: string
}

/** 轮换响应：新 `secret` 明文只返回这一次。 */
export interface OutboundWebhookRotated {
  id: number
  organization_id: number
  name: string
  secret: string
}

export interface OutboundWebhookTestResult {
  success: boolean
  status_code: number | null
  latency_ms: number
  error: string | null
}

export interface OutboundWebhookList {
  items: OutboundWebhookEndpoint[]
}

export interface OutboundWebhookCreatePayload {
  name: string
  url: string
  events?: string[]
  enabled?: boolean
}

/** 投递历史安全摘要（不含 payload/secret/目标 URL）。 */
export interface OutboundWebhookDelivery {
  id: number
  event_type: string
  status: string
  attempts: number
  last_response_code: number | null
  last_error: string | null
  created_at: string
  next_attempt_at: string | null
  completed_at: string | null
}

export interface OutboundWebhookDeliveryList {
  items: OutboundWebhookDelivery[]
}

/** 手动重发结果：新建投递的 id/status（原记录保持不变）。 */
export interface OutboundWebhookRedelivered {
  id: number
  status: string
}

const SILENT = { headers: { 'X-Silent-Error': '1' } }

export function listOutboundWebhooks(
  organizationId: number
): Promise<AxiosResponse<OutboundWebhookList>> {
  return request.get(`/organizations/${organizationId}/outbound-webhooks`, SILENT)
}

export function createOutboundWebhook(
  organizationId: number,
  payload: OutboundWebhookCreatePayload
): Promise<AxiosResponse<OutboundWebhookCreated>> {
  return request.post(
    `/organizations/${organizationId}/outbound-webhooks`,
    payload,
    SILENT
  )
}

export function updateOutboundWebhook(
  organizationId: number,
  endpointId: number,
  payload: Partial<OutboundWebhookCreatePayload>
): Promise<AxiosResponse<OutboundWebhookEndpoint>> {
  return request.patch(
    `/organizations/${organizationId}/outbound-webhooks/${endpointId}`,
    payload,
    SILENT
  )
}

export function deleteOutboundWebhook(
  organizationId: number,
  endpointId: number
): Promise<AxiosResponse<{ success: boolean; message: string }>> {
  return request.delete(
    `/organizations/${organizationId}/outbound-webhooks/${endpointId}`,
    SILENT
  )
}

export function rotateOutboundWebhookSecret(
  organizationId: number,
  endpointId: number
): Promise<AxiosResponse<OutboundWebhookRotated>> {
  return request.post(
    `/organizations/${organizationId}/outbound-webhooks/${endpointId}/rotate-secret`,
    null,
    SILENT
  )
}

export function testOutboundWebhook(
  organizationId: number,
  endpointId: number
): Promise<AxiosResponse<OutboundWebhookTestResult>> {
  return request.post(
    `/organizations/${organizationId}/outbound-webhooks/${endpointId}/test`,
    null,
    SILENT
  )
}

export function listOutboundWebhookDeliveries(
  organizationId: number,
  endpointId: number,
  params: { limit?: number; status?: string } = {}
): Promise<AxiosResponse<OutboundWebhookDeliveryList>> {
  return request.get(
    `/organizations/${organizationId}/outbound-webhooks/${endpointId}/deliveries`,
    { params, ...SILENT }
  )
}

export function redeliverOutboundWebhookDelivery(
  organizationId: number,
  endpointId: number,
  deliveryId: number
): Promise<AxiosResponse<OutboundWebhookRedelivered>> {
  return request.post(
    `/organizations/${organizationId}/outbound-webhooks/${endpointId}/deliveries/${deliveryId}/redeliver`,
    null,
    SILENT
  )
}
