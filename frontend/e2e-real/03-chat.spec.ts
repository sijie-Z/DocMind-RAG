import { expect, MAIN_STATE, SEED, test } from './fixtures'

test.use({ storageState: MAIN_STATE })

async function startNewChat(page: import('@playwright/test').Page): Promise<void> {
  await page.goto('/chat')
  await expect(page.locator('[data-testid="chat-page"]')).toBeVisible()
  await page.locator('[data-testid="chat-new"]').click()
  await expect(page.locator('[data-testid="chat-message"]')).toHaveCount(0, {
    timeout: 20_000,
  })
  await expect(page.locator('[data-testid="chat-input"] textarea')).toBeEditable()
}

async function send(page: import('@playwright/test').Page, text: string): Promise<void> {
  const input = page.locator('[data-testid="chat-input"] textarea')
  await input.fill(text)
  await page.locator('[data-testid="chat-send"]').click()
}

test.describe('chat SSE answer, citations and stop', () => {
  test('send -> streamed answer -> citation card, single spinner', async ({ page }) => {
    await startNewChat(page)
    await send(page, '付款条件是什么？')

    const assistant = page.locator('[data-testid="chat-message"][data-message-role="assistant"]')
    await expect(assistant.first()).toBeVisible()
    await expect(assistant.first()).toContainText('付款条件', { timeout: 30_000 })

    const citation = page.locator('[data-testid="chat-citation"]').first()
    await expect(citation).toBeVisible({ timeout: 30_000 })
    await expect(citation).toHaveAttribute('data-document-id', SEED.document.id)

    // No duplicate spinner / duplicate assistant bubble once the stream ends.
    await expect(page.locator('[data-testid="generation-loading"]')).toHaveCount(0)
    await expect(assistant).toHaveCount(1)
    await expect(page.locator('[data-testid="chat-stop"]')).toHaveCount(0)
  })

  test('stop button cancels the stream and marks the message stopped', async ({ page }) => {
    await startNewChat(page)
    await send(page, '请详细说明付款条件与验收流程')

    const stop = page.locator('[data-testid="chat-stop"]')
    await expect(stop).toBeVisible({ timeout: 20_000 })
    await expect(stop).toBeEnabled()
    const assistant = page.locator('[data-testid="chat-message"][data-message-role="assistant"]')
    await expect(assistant.first()).toBeVisible()
    // 不要在这里插入固定 waitForTimeout：回答流可能很短，等待期间流已结束会让
    // 停止按钮消失/点击落空。可见后立即点击（产品侧另有最短可见窗口兜底）。
    await stop.click()

    await expect(page.locator('[data-testid="stopped-notice"]')).toBeVisible({ timeout: 20_000 })
    await expect(page.locator('[data-testid="generation-loading"]')).toHaveCount(0)
    await expect(page.locator('[data-testid="chat-stop"]')).toHaveCount(0)
    await expect(page.locator('[data-testid="chat-input"] textarea')).toBeEditable()
    await expect(assistant).toHaveCount(1)
  })

  test('upstream interruption keeps partial text and flags it explicitly', async ({ page }) => {
    await startNewChat(page)
    await send(page, 'E2E_INTERRUPT 付款条件是什么？')

    await expect(page.locator('[data-testid="interrupted-notice"]')).toBeVisible({
      timeout: 40_000,
    })
    const assistant = page.locator('[data-testid="chat-message"][data-message-role="assistant"]')
    await expect(assistant.first()).not.toBeEmpty()
    await expect(page.locator('[data-testid="chat-error"]')).toBeVisible()
    await expect(page.locator('[data-testid="chat-error"]')).toHaveAttribute(
      'data-error-code',
      /LLM_STREAM_INTERRUPTED|SSE_ERROR/,
    )
    await expect(page.locator('[data-testid="generation-loading"]')).toHaveCount(0)
    const input = page.locator('[data-testid="chat-input"] textarea')
    await expect(input).toBeEditable()
    await input.fill('仍可继续输入')
    await expect(page.locator('[data-testid="chat-send"]')).toBeEnabled()
  })
})
