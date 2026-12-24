import { expect, MAIN_STATE, SEED, test } from './fixtures'

test.use({ storageState: MAIN_STATE })

test.describe('session workspace and settings pages', () => {
  test('workspace file tree -> preview -> upload -> delete', async ({ page }) => {
    await page.goto('/agent')
    await expect(page.locator('[data-testid="agent-page"]')).toBeVisible()

    const sessionSelect = page.locator('[data-testid="agent-session-select"]')
    await expect(sessionSelect).toBeVisible({ timeout: 30_000 })
    await expect
      .poll(
        async () =>
          await sessionSelect.locator(`option[value="${SEED.agent_session_id}"]`).count(),
        { timeout: 30_000 },
      )
      .toBeGreaterThan(0)
    await sessionSelect.selectOption(SEED.agent_session_id)

    await page.locator('[data-testid="agent-workspace-toggle"]').click()
    await expect(page.locator('[data-testid="workspace-panel"]')).toBeVisible()
    await expect(page.locator('[data-testid="workspace-error"]')).toHaveCount(0)

    const seededFile = page.locator(
      `[data-testid="workspace-file-${SEED.workspace_path}"]`,
    )
    await expect(seededFile).toBeVisible({ timeout: 30_000 })
    await seededFile.click()
    await expect(page.locator('[data-testid="workspace-preview-text"]')).toBeVisible()
    await expect(page.locator('[data-testid="workspace-preview-text"]')).toContainText(
      SEED.run_id,
    )

    const uploadName = `e2e-upload-${SEED.run_id}.txt`
    await page.locator('[data-testid="workspace-upload-input"]').setInputFiles({
      name: uploadName,
      mimeType: 'text/plain',
      buffer: Buffer.from(`uploaded by e2e ${SEED.run_id}`, 'utf-8'),
    })
    const uploadedFile = page.locator(`[data-testid="workspace-file-${uploadName}"]`)
    await expect(uploadedFile).toBeVisible({ timeout: 30_000 })

    page.once('dialog', (dialog) => dialog.accept())
    await page.locator(`[data-testid="workspace-delete-${uploadName}"]`).click()
    await expect(uploadedFile).toHaveCount(0, { timeout: 30_000 })
  })

  test('IM gateway and MCP settings pages are reachable', async ({ page }) => {
    await page.goto('/organization-settings')
    await expect(page.locator('[data-testid="org-settings-page"]')).toBeVisible()
    // 组织设置按分区懒挂载：集成与通知在独立 Tab 内按需渲染。
    await page.locator('[data-testid="org-tab-integrations"]').click()
    await expect(page.locator('[data-testid="im-gateway-card"]')).toBeVisible({
      timeout: 30_000,
    })
    const imContent = page.locator(
      '[data-testid="im-list"], [data-testid="im-empty"], [data-testid="im-disabled-alert"]',
    )
    await expect(imContent.first()).toBeVisible({ timeout: 30_000 })
    await expect(page.locator('[data-testid="im-load-error"]')).toHaveCount(0)

    await page.goto('/mcp-servers')
    await expect(page.locator('[data-testid="mcp-page"]')).toBeVisible()
    const mcpContent = page.locator(
      '[data-testid="mcp-list"], [data-testid="mcp-empty"]',
    )
    await expect(mcpContent.first()).toBeVisible({ timeout: 30_000 })
    await expect(page.locator('[data-testid="mcp-load-error"]')).toHaveCount(0)
  })
})
