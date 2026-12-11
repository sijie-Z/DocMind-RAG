import fs from 'node:fs'
import path from 'node:path'
import { test as base, request, type APIRequestContext } from '@playwright/test'

/** Shape produced by scripts/e2e/seed_e2e.py. */
export interface SeedState {
  run_id: string
  base_url: string
  frontend_origin: string
  main: {
    username: string
    org_id: number
    user_id: number
    token: string
    is_org_admin?: boolean
    is_superuser?: boolean
  }
  quota: {
    username: string
    org_id: number
    user_id: number
  }
  document: { id: string; title: string; chunks: number }
  agent_session_id: string
  workspace_path: string
  completed_task_id: string
  approvals: Array<{ task_id: string; approval_id: string; tool_name: string }>
  workflow_id: number
  workflow_execution: { execution_id: number; version_number: number; status: string }
  im_channel_id?: string | null
}

export const STATE_DIR = process.env.E2E_STATE_DIR || path.resolve(__dirname, '.state')
export const SEED: SeedState = JSON.parse(
  fs.readFileSync(path.join(STATE_DIR, 'seed.json'), 'utf-8'),
)
export const MAIN_STATE = path.join(STATE_DIR, 'main.storage.json')
export const QUOTA_STATE = path.join(STATE_DIR, 'quota.storage.json')
export const E2E_PASSWORD = process.env.E2E_PASSWORD || ''

if (!E2E_PASSWORD) {
  throw new Error(
    'E2E_PASSWORD is required (the seed credential is passed via env, never seed.json)',
  )
}

export const test = base.extend<{
  api: APIRequestContext
  quotaApi: APIRequestContext
}>({
  api: async ({}, use) => {
    const ctx = await request.newContext({
      baseURL: SEED.base_url,
      extraHTTPHeaders: { Authorization: `Bearer ${SEED.main.token}` },
    })
    await use(ctx)
    await ctx.dispose()
  },
  quotaApi: async ({}, use) => {
    const login = await request.newContext({ baseURL: SEED.base_url })
    const resp = await login.post('/api/v1/auth/login/json', {
      data: { username: SEED.quota.username, password: E2E_PASSWORD },
    })
    const body = await resp.json()
    const token = body?.data?.access_token as string
    await login.dispose()
    const ctx = await request.newContext({
      baseURL: SEED.base_url,
      extraHTTPHeaders: { Authorization: `Bearer ${token}` },
    })
    await use(ctx)
    await ctx.dispose()
  },
})

export { expect } from '@playwright/test'
