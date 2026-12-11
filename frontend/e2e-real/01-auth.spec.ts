import { test, expect } from '@playwright/test'
import { E2E_PASSWORD, MAIN_STATE, SEED } from './fixtures'

test.describe('auth and dashboard', () => {
  test('explicit login lands on dashboard', async ({ page }) => {
    await page.goto('/login')
    await page.locator('[data-testid="login-username"] input').fill(SEED.main.username)
    await page.locator('[data-testid="login-password"] input').fill(E2E_PASSWORD)
    await page.locator('[data-testid="login-submit"]').click()

    await expect(page).toHaveURL(/\/dashboard/)
    await expect(page.locator('[data-testid="dashboard-page"]')).toBeVisible()
  })

  test('persisted session auto-login restores dashboard without login redirect', async ({
    browser,
  }) => {
    const context = await browser.newContext({ storageState: MAIN_STATE })
    const page = await context.newPage()
    await page.goto('/dashboard')
    await expect(page.locator('[data-testid="dashboard-page"]')).toBeVisible()
    await expect(page).toHaveURL(/\/dashboard/)
    await context.close()
  })

  test('unauthenticated protected route redirects to login', async ({ page }) => {
    await page.goto('/knowledge')
    await expect(page).toHaveURL(/\/login/)
    await expect(page.locator('[data-testid="login-form"]')).toBeVisible()
  })
})
