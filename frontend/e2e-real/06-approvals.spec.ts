import { expect, MAIN_STATE, SEED, test } from './fixtures'

test.use({ storageState: MAIN_STATE })

test.describe('approvals inbox approve/reject', () => {
  test('approve one pending tool approval from the inbox', async ({ page, api }) => {
    const approval = SEED.approvals[0]
    await page.goto('/approvals')
    await expect(page.locator('[data-testid="approvals-page"]')).toBeVisible()
    await expect(page.locator('[data-testid="approvals-error"]')).toHaveCount(0)

    const row = page.locator(
      `[data-testid="approval-row"][data-task-id="${approval.task_id}"]`,
    )
    await expect(row).toBeVisible({ timeout: 30_000 })
    await row.click()

    await expect(page.locator('[data-testid="approval-drawer"]')).toBeVisible()
    await page.locator('[data-testid="approval-note"]').fill('E2E approved')
    await page.locator('[data-testid="approval-approve"]').click()
    await page.locator('[data-testid="approval-confirm"]').click()
    // Successful decisions close the drawer and refresh the pending list.
    await expect(page.locator('[data-testid="approval-drawer"]')).toHaveCount(0)
    await expect(
      page.locator(`[data-testid="approval-row"][data-task-id="${approval.task_id}"]`),
    ).toHaveCount(0, { timeout: 30_000 })
    await page.locator('[data-testid="approvals-tab-decided"]').click()
    const approvedRow = page.locator(
      `[data-testid="approval-row"][data-task-id="${approval.task_id}"]`,
    )
    await expect(approvedRow).toBeVisible({ timeout: 30_000 })
    await expect(approvedRow).toHaveAttribute('data-status', 'approved')

    await expect
      .poll(
        async () => {
          const resp = await api.get(
            `/api/v1/organizations/${SEED.main.org_id}/approvals?status=approved&page_size=50`,
          )
          const body = await resp.json()
          return (body?.data?.approvals ?? []).some(
            (item: { task_id: string }) => item.task_id === approval.task_id,
          )
        },
        { timeout: 30_000 },
      )
      .toBe(true)
  })

  test('reject another pending approval from the inbox', async ({ page, api }) => {
    const approval = SEED.approvals[1]
    await page.goto('/approvals')
    const row = page.locator(
      `[data-testid="approval-row"][data-task-id="${approval.task_id}"]`,
    )
    await expect(row).toBeVisible({ timeout: 30_000 })
    await row.click()

    await expect(page.locator('[data-testid="approval-drawer"]')).toBeVisible()
    await page.locator('[data-testid="approval-note"]').fill('E2E rejected')
    await page.locator('[data-testid="approval-reject"]').click()
    await page.locator('[data-testid="approval-confirm"]').click()
    await expect(page.locator('[data-testid="approval-drawer"]')).toHaveCount(0)
    await expect(
      page.locator(`[data-testid="approval-row"][data-task-id="${approval.task_id}"]`),
    ).toHaveCount(0, { timeout: 30_000 })
    await page.locator('[data-testid="approvals-tab-decided"]').click()
    const rejectedRow = page.locator(
      `[data-testid="approval-row"][data-task-id="${approval.task_id}"]`,
    )
    await expect(rejectedRow).toBeVisible({ timeout: 30_000 })
    await expect(rejectedRow).toHaveAttribute('data-status', 'rejected')

    await expect
      .poll(
        async () => {
          const resp = await api.get(
            `/api/v1/organizations/${SEED.main.org_id}/approvals?status=rejected&page_size=50`,
          )
          const body = await resp.json()
          return (body?.data?.approvals ?? []).some(
            (item: { task_id: string }) => item.task_id === approval.task_id,
          )
        },
        { timeout: 30_000 },
      )
      .toBe(true)
  })
})
