/**
 * Workflow native triggers API (/api/v1/workflows/{workflowId}/triggers).
 *
 * Contract notes (aligned with backend app/api/v1/endpoints/workflow_triggers.py):
 * - All responses are wrapped as {success, data}; writes are member-forbidden (403),
 *   cross-organization reads collapse to 404, invalid cron / mapping is 400.
 * - Webhook credentials (url/token/secret) are returned ONLY by create and rotate.
 *   List/detail responses never contain plaintext or hashes.
 * - Every call accepts a shared silent option (X-Silent-Error: 1) so callers can
 *   render backend semantics locally instead of the interceptor toast.
 *
 * No try/catch here: failures propagate to the caller unchanged.
 */
import request from '@/utils/request'
import type { AxiosResponse } from 'axios'

export type WorkflowTriggerType = 'schedule' | 'webhook'
export type WorkflowTriggerStatus =
  | 'running'
  | 'success'
  | 'failed'
  | 'paused'
  | 'skipped'
  | 'quota_exceeded'
  | 'auto_disabled'
  | 'cancelled'

export interface WorkflowTrigger {
  id: number
  workflow_id: number
  type: WorkflowTriggerType
  trigger_type: WorkflowTriggerType
  cron: string | null
  timezone: string
  enabled: boolean
  workflow_version_id: number | null
  version_number: number | null
  input_mapping: Record<string, string> | null
  next_run_at: string | null
  last_run_at: string | null
  last_status: WorkflowTriggerStatus | null
  webhook_token_hint: string | null
  has_webhook_secret: boolean
  created_by: number | null
  created_at: string | null
  updated_at: string | null
}

export interface WorkflowTriggerRun {
  id: number
  trigger_id: number
  execution_id: number | null
  status: string
  scheduled_for: string | null
  attempts: number
  is_test: boolean
  error: string | null
  started_at: string | null
  finished_at: string | null
  created_at: string | null
}

export interface WorkflowTriggerPayload {
  type: WorkflowTriggerType
  cron?: string | null
  timezone?: string
  workflow_version_id?: number | null
  input_mapping?: Record<string, string> | null
  enabled?: boolean
}

export interface WorkflowTriggerWebhookCredentials {
  url: string
  token: string
  secret: string
}

/** Create/rotate result: trigger plus one-time webhook credentials (both nested and flat). */
export type TriggerCreateResult = WorkflowTrigger & {
  webhook?: WorkflowTriggerWebhookCredentials
  webhook_url?: string
  token?: string
  secret?: string
}

export interface WorkflowTriggerTestFireResult {
  trigger_run_id: number
  execution_id: number | null
  status: string
  is_test: boolean
  error: string | null
}

export interface SilentRequestOptions {
  silent?: boolean
}

const SILENT_HEADERS = { headers: { 'X-Silent-Error': '1' } } as const

const silentConfig = (options?: SilentRequestOptions) =>
  options?.silent ? SILENT_HEADERS : undefined

export interface WorkflowTriggerListData {
  items: WorkflowTrigger[]
}

export interface WorkflowTriggerRunListData {
  items: WorkflowTriggerRun[]
}

export const getWorkflowTriggers = (
  workflowId: number,
  options?: SilentRequestOptions,
): Promise<AxiosResponse<{ success: boolean; data: WorkflowTriggerListData }>> =>
  request.get(`/workflows/${workflowId}/triggers`, silentConfig(options))

export const getWorkflowTrigger = (
  workflowId: number,
  triggerId: number,
  options?: SilentRequestOptions,
): Promise<AxiosResponse<{ success: boolean; data: WorkflowTrigger }>> =>
  request.get(`/workflows/${workflowId}/triggers/${triggerId}`, silentConfig(options))

export const createWorkflowTrigger = (
  workflowId: number,
  payload: WorkflowTriggerPayload,
  options?: SilentRequestOptions,
): Promise<AxiosResponse<{ success: boolean; data: TriggerCreateResult }>> =>
  request.post(`/workflows/${workflowId}/triggers`, payload, silentConfig(options))

export const updateWorkflowTrigger = (
  workflowId: number,
  triggerId: number,
  payload: Partial<Pick<WorkflowTriggerPayload, 'enabled' | 'cron' | 'timezone' | 'workflow_version_id' | 'input_mapping'>>,
  options?: SilentRequestOptions,
): Promise<AxiosResponse<{ success: boolean; data: WorkflowTrigger }>> =>
  request.patch(`/workflows/${workflowId}/triggers/${triggerId}`, payload, silentConfig(options))

export const deleteWorkflowTrigger = (
  workflowId: number,
  triggerId: number,
  options?: SilentRequestOptions,
): Promise<AxiosResponse<{ success: boolean; message?: string }>> =>
  request.delete(`/workflows/${workflowId}/triggers/${triggerId}`, silentConfig(options))

export const rotateWorkflowTrigger = (
  workflowId: number,
  triggerId: number,
  options?: SilentRequestOptions,
): Promise<AxiosResponse<{ success: boolean; data: TriggerCreateResult }>> =>
  request.post(`/workflows/${workflowId}/triggers/${triggerId}/rotate`, null, silentConfig(options))

export const testFireWorkflowTrigger = (
  workflowId: number,
  triggerId: number,
  input: Record<string, unknown>,
  options?: SilentRequestOptions,
): Promise<AxiosResponse<{ success: boolean; data: WorkflowTriggerTestFireResult }>> =>
  request.post(`/workflows/${workflowId}/triggers/${triggerId}/test`, { input }, silentConfig(options))

export const getWorkflowTriggerRuns = (
  workflowId: number,
  triggerId: number,
  params: { limit?: number } = {},
  options?: SilentRequestOptions,
): Promise<AxiosResponse<{ success: boolean; data: WorkflowTriggerRunListData }>> =>
  request.get(`/workflows/${workflowId}/triggers/${triggerId}/runs`, {
    params,
    ...(options?.silent ? SILENT_HEADERS : {}),
  })
