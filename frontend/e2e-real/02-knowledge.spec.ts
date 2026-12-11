import { expect, MAIN_STATE, SEED, test } from './fixtures'

test.use({ storageState: MAIN_STATE })

test.describe('knowledge list -> document detail/preview', () => {
  test('seeded document is listed and opens its detail with chunk preview', async ({ page }) => {
    await page.goto('/knowledge')
    await expect(page.locator('[data-testid="knowledge-page"]')).toBeVisible()

    const row = page.locator(
      `[data-testid="knowledge-doc-row"][data-doc-id="${SEED.document.id}"]`,
    )
    await expect(row.first()).toBeVisible()
    await expect(row.first()).toContainText(SEED.document.title)

    await row.first().locator('[data-testid="knowledge-doc-title"]').click()
    await expect(page).toHaveURL(new RegExp(`/knowledge/${SEED.document.id}`))
    await expect(page.locator('[data-testid="document-title"]')).toBeVisible()
    await expect(page.locator('[data-testid="document-title"]')).toContainText(
      SEED.document.title,
    )
    await expect(page.locator('[data-testid="document-error"]')).toHaveCount(0)

    await page.locator('[data-testid="open-chunk-browser"]').click()
    await expect(page.locator('[data-testid="chunk-browser"]')).toBeVisible()
    await expect(page.locator('[data-testid="chunk-browser-row"]').first()).toBeVisible()
    await expect(page.locator('[data-testid="chunk-browser-error"]')).toHaveCount(0)
  })

  test('client-side search shows explicit empty state and recovers', async ({ page }) => {
    await page.goto('/knowledge')
    const search = page.locator('[data-testid="knowledge-search"] input')
    await search.fill('definitely-not-a-doc-xyz')
    await expect(page.locator('[data-testid="knowledge-search-empty"]')).toBeVisible()
    await search.fill('')
    await expect(
      page.locator(`[data-testid="knowledge-doc-row"][data-doc-id="${SEED.document.id}"]`).first(),
    ).toBeVisible()
  })
})
