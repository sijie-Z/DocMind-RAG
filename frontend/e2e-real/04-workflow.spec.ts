import { expect, MAIN_STATE, SEED, test } from './fixtures'

test.use({ storageState: MAIN_STATE })

type Box = { x: number; y: number; width: number; height: number }

function overlaps(a: Box, b: Box, tolerance = 1): boolean {
  return (
    a.x + tolerance < b.x + b.width &&
    b.x + tolerance < a.x + a.width &&
    a.y + tolerance < b.y + b.height &&
    b.y + tolerance < a.y + a.height
  )
}

test.describe('workflow editor and execution versioning', () => {
  test('template -> non-overlapping nodes -> save/publish/rollback', async ({ page }) => {
    await page.goto('/workflow')
    await expect(page.locator('[data-testid="workflow-page"]')).toBeVisible()
    await expect(
      page.locator(`[data-testid="workflow-card"][data-workflow-id="${SEED.workflow_id}"]`),
    ).toBeVisible()

    await page.locator('[data-testid="workflow-new"]').click()
    await expect(page).toHaveURL(/\/workflow\/editor/)
    await expect(page.locator('[data-testid="workflow-editor-page"]')).toBeVisible()

    await page.locator('[data-testid="workflow-template-rag"]').click()
    const nodes = page.locator('[data-testid="workflow-node"]')
    await expect(nodes).toHaveCount(4)

    const boxes = (await nodes.evaluateAll((els) =>
      els.map((el) => {
        const rect = el.getBoundingClientRect()
        return { x: rect.x, y: rect.y, width: rect.width, height: rect.height }
      }),
    )) as Box[]
    for (let i = 0; i < boxes.length; i += 1) {
      expect(boxes[i].width).toBeGreaterThan(0)
      expect(boxes[i].height).toBeGreaterThan(0)
      for (let j = i + 1; j < boxes.length; j += 1) {
        expect(
          overlaps(boxes[i], boxes[j]),
          `nodes ${i} and ${j} overlap: ${JSON.stringify([boxes[i], boxes[j]])}`,
        ).toBe(false)
      }
    }

    await page.locator('[data-testid="workflow-save"]').click()
    await expect(page.locator('[data-testid="workflow-save-status"]')).toHaveAttribute(
      'data-status',
      'saved',
      { timeout: 30_000 },
    )
    await expect(page.locator('[data-testid="workflow-current-version"]')).toContainText('v1')
    // Creating a workflow auto-publishes v1 (backend contract).
    await expect(page.locator('[data-testid="workflow-published-version"]')).toContainText('v1', {
      timeout: 30_000,
    })

    // Modify a node (LLM system prompt) without clearing the canvas -> v2.
    await page.locator('[data-testid="workflow-node"]').nth(2).click()
    const promptInput = page.locator('[data-testid="workflow-node-system-prompt"] textarea')
    await expect(promptInput).toBeVisible()
    await promptInput.fill(`E2E modified prompt ${SEED.run_id}`)
    await page.locator('[data-testid="workflow-save"]').click()
    await expect(page.locator('[data-testid="workflow-current-version"]')).toContainText('v2', {
      timeout: 30_000,
    })

    // Publish v2 from the toolbar (v1 is already published).
    await page.locator('[data-testid="workflow-publish-current"]').click()
    await page.locator('[data-testid="workflow-confirm-positive"]').click()
    await expect(page.locator('[data-testid="workflow-published-version"]')).toContainText('v2', {
      timeout: 30_000,
    })

    // Rollback v1 -> creates a new current version v3 (history preserved).
    await page.locator('[data-testid="workflow-version-history"]').click()
    await expect(page.locator('[data-testid="workflow-version-rollback-1"]')).toBeVisible()
    await page.locator('[data-testid="workflow-version-rollback-1"]').click()
    await page.locator('[data-testid="workflow-confirm-positive"]').click()
    await expect(page.locator('[data-testid="workflow-current-version"]')).toContainText('v3', {
      timeout: 30_000,
    })
    // Programmatic load after rollback must not trigger a 500ms auto-save that
    // immediately creates v4 (would make rollback invisible to the user).
    await page.waitForTimeout(1_500)
    await expect(page.locator('[data-testid="workflow-current-version"]')).toContainText('v3')
    await expect(page.locator('[data-testid="workflow-save-status"]')).not.toHaveAttribute(
      'data-status',
      'error',
    )
  })

  test('execution history shows the bound workflow version', async ({ page, api }) => {
    await page.goto('/workflow')
    await expect(
      page.locator(`[data-testid="workflow-card"][data-workflow-id="${SEED.workflow_id}"]`),
    ).toBeVisible()

    await page
      .locator(`[data-testid="workflow-history"][data-workflow-id="${SEED.workflow_id}"]`)
      .click()
    await expect(page.locator('[data-testid="workflow-history-drawer"]')).toBeVisible()

    const row = page
      .locator(
        `[data-testid="workflow-execution-row"][data-execution-id="${SEED.workflow_execution.execution_id}"]`,
      )
      .first()
    await expect(row).toBeVisible({ timeout: 30_000 })
    await expect(row.locator('[data-testid="workflow-execution-version"]')).toContainText('v1')

    const history = await api.get(
      `/api/v1/workflows/executions?workflow_id=${SEED.workflow_id}`,
    )
    expect(history.status()).toBe(200)
    const items = (await history.json())?.data?.items ?? []
    expect(items.some((item: { version_number?: number }) => item.version_number === 1)).toBe(true)
  })

  test('paused approval can be resumed from the history drawer', async ({ page, api }) => {
    const created = await api.post('/api/v1/workflows/', {
      data: {
        name: `E2E approval ${SEED.run_id}`,
        flow_data: {
          nodes: [
            {
              id: 'in1',
              type: 'input',
              data: { prompt: '{{input}}' },
              position: { x: 0, y: 0 },
            },
            {
              id: 'ap1',
              type: 'approval',
              data: { reason: 'E2E approval required', timeoutSeconds: 3600 },
              position: { x: 1, y: 0 },
            },
            { id: 'out1', type: 'output', data: {}, position: { x: 2, y: 0 } },
          ],
          edges: [
            { id: 'e1', source: 'in1', target: 'ap1' },
            { id: 'e2', source: 'ap1', target: 'out1' },
          ],
        },
      },
    })
    expect(created.ok()).toBeTruthy()
    const workflowId = (await created.json()).data.id as number

    const executed = await api.post(
      `/api/v1/workflows/${workflowId}/execute?stream=false`,
      { data: { text: 'e2e approval' } },
    )
    expect(executed.ok()).toBeTruthy()
    const paused = (await executed.json()).data
    expect(paused.status).toBe('paused')

    await page.goto('/workflow')
    await page
      .locator(`[data-testid="workflow-history"][data-workflow-id="${workflowId}"]`)
      .click()
    const row = page.locator(
      `[data-testid="workflow-paused-row"][data-execution-id="${paused.execution_id}"]`,
    )
    await expect(row).toBeVisible({ timeout: 30_000 })
    await expect(row.locator('[data-testid="workflow-paused-reason"]')).toContainText(
      'E2E approval required',
    )
    await row.locator('[data-testid="workflow-paused-approve"]').click()
    await expect(row).toHaveCount(0, { timeout: 30_000 })
  })
})
