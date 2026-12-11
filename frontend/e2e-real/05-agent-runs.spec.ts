import { expect, MAIN_STATE, SEED, test } from './fixtures'

test.use({ storageState: MAIN_STATE })

test.describe('agent runs -> trace detail with cost/timeline', () => {
  test('org admin opens a completed run trace and sees cost plus timeline', async ({
    page,
    api,
  }) => {
    await page.goto('/agent/runs')
    await expect(page.locator('[data-testid="agent-runs-page"]')).toBeVisible()
    await expect(page.locator('[data-testid="agent-runs-error"]')).toHaveCount(0)

    const row = page.locator(
      `[data-testid="agent-run-row"][data-run-id="${SEED.completed_task_id}"]`,
    )
    await expect(row).toBeVisible({ timeout: 30_000 })
    await row.locator('[data-testid="agent-run-open"]').click()

    await expect(page.locator('[data-testid="agent-run-drawer"]')).toBeVisible()
    await expect(page.locator('[data-testid="agent-run-trace-error"]')).toHaveCount(0)
    await expect(page.locator('[data-testid="agent-run-summary"]')).toBeVisible({
      timeout: 30_000,
    })
    const cost = page.locator('[data-testid="agent-run-cost"]')
    await expect(cost).toBeVisible()
    await expect(cost).not.toHaveAttribute('data-cost', '')
    await expect(page.locator('[data-testid="agent-run-timeline-section"]')).toBeVisible()

    const trace = await api.get(
      `/api/v1/organizations/${SEED.main.org_id}/agent-runs/${SEED.completed_task_id}/trace`,
    )
    expect(trace.status()).toBe(200)
    const body = await trace.json()
    expect(body?.success).toBe(true)
    expect(body?.data?.run?.status).toBe('completed')
    expect(Number(body?.data?.usage?.total_tokens ?? 0)).toBeGreaterThan(0)
  })
})
