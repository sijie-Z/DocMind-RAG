import fs from 'node:fs'
import { expect, MAIN_STATE, QUOTA_STATE, test } from './fixtures'

test.describe('backend unavailable', () => {
  test('shows service-unavailable page with retry, not a white screen', async ({ browser }) => {
    // Token present but no cached user_info -> the router must validate against
    // /users/me; aborting the API therefore lands on the explicit error page.
    const state = JSON.parse(fs.readFileSync(MAIN_STATE, 'utf-8'))
    for (const origin of state.origins) {
      origin.localStorage = origin.localStorage.filter(
        (entry: { name: string }) => entry.name !== 'user_info',
      )
    }
    const context = await browser.newContext({ storageState: state })
    const page = await context.newPage()
    await page.route('**/api/v1/**', (route) => route.abort('connectionrefused'))
    await page.goto('/dashboard')
    await expect(page.locator('[data-testid="service-unavailable-page"]')).toBeVisible({
      timeout: 30_000,
    })
    await expect(page.locator('[data-testid="service-unavailable-page-retry"]')).toBeVisible()
    await context.close()
  })
})

test.describe('quota 429', () => {
  test.use({ storageState: QUOTA_STATE })

  test('authenticated 429 shows detailed usage for a real quota hit', async ({ page }) => {
    await page.goto('/chat')
    await expect(page.locator('[data-testid="chat-page"]')).toBeVisible()

    const newChat = page.locator('[data-testid="chat-new"]')
    if (await newChat.isVisible().catch(() => false)) await newChat.click()
    await page.locator('[data-testid="chat-input"] textarea').fill('付款条件是什么？')
    await page.locator('[data-testid="chat-send"]').click()

    const banner = page.locator('[data-testid="chat-error"]')
    await expect(banner).toBeVisible({ timeout: 30_000 })
    await expect(banner).toHaveAttribute('data-error-code', 'ORG_TOKEN_QUOTA_EXCEEDED')
    // Authenticated quota hit: backend returns used/quota/reset_at, and the UI
    // must render the detailed copy (not the anonymous generic fallback).
    await expect(banner).toContainText('token 配额')
    await expect(banner).toContainText(/已用\s*\d+\s*\/\s*配额\s*\d+/)
    await expect(banner).toContainText('重置')
    await expect(page.locator('[data-testid="chat-page"]')).toBeVisible()
    await expect(page.locator('[data-testid="generation-loading"]')).toHaveCount(0)
    const input = page.locator('[data-testid="chat-input"] textarea')
    await expect(input).toBeEditable()
    await input.fill('恢复后可重试')
    await expect(page.locator('[data-testid="chat-send"]')).toBeEnabled()
  })
})

test.describe('upload error surfaces', () => {
  test.use({ storageState: MAIN_STATE })

  test('backend 500 shows an explicit knowledge error with retry', async ({ page }) => {
    await page.route('**/api/v1/knowledge**', (route) =>
      route.fulfill({
        status: 500,
        contentType: 'application/json',
        body: JSON.stringify({
          success: false,
          code: 500,
          message: 'internal server error',
          data: null,
        }),
      }),
    )
    await page.goto('/knowledge')
    await expect(page.locator('[data-testid="knowledge-load-error"]')).toBeVisible({
      timeout: 30_000,
    })
    await expect(page.locator('[data-testid="knowledge-retry"]')).toBeVisible()
    await expect(page.locator('[data-testid="knowledge-page"]')).toBeVisible()
  })

  test('oversized upload surfaces a visible task error', async ({ page }) => {
    await page.goto('/knowledge')
    await page.locator('[data-testid="knowledge-upload-open"]').click()
    await expect(page.locator('[data-testid="knowledge-upload-modal"]')).toBeVisible()

    const big = Buffer.alloc(11 * 1024 * 1024, 0x61)
    await page.locator('[data-testid="knowledge-upload-input"] input[type="file"]').setInputFiles({
      name: 'too-big.txt',
      mimeType: 'text/plain',
      buffer: big,
    })
    await page.locator('[data-testid="knowledge-upload-confirm"]').click()
    await expect(page.locator('[data-testid="knowledge-upload-task-error"]')).toBeVisible({
      timeout: 60_000,
    })
    await expect(page.locator('[data-testid="knowledge-page"]')).toBeVisible()
  })

  test('bad file type surfaces a visible task error', async ({ page }) => {
    await page.goto('/knowledge')
    await page.locator('[data-testid="knowledge-upload-open"]').click()
    await page.locator('[data-testid="knowledge-upload-input"] input[type="file"]').setInputFiles({
      name: 'malware.exe',
      mimeType: 'application/octet-stream',
      buffer: Buffer.from('MZ'),
    })
    await page.locator('[data-testid="knowledge-upload-confirm"]').click()
    await expect(page.locator('[data-testid="knowledge-upload-task-error"]')).toBeVisible({
      timeout: 60_000,
    })
    await expect(page.locator('[data-testid="knowledge-page"]')).toBeVisible()
  })
})
