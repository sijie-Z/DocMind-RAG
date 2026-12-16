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
    // 等待真实活跃流证据：流式光标可见 + 已收到部分正文（generation-loading
    // 按 E7 契约仅在尚无 assistant 占位气泡时渲染，不能作为活跃流判据）。
    // 禁止固定等待：回答流可能在此之前结束，使点击落在完成后的最短可见窗口上
    // （此时产品侧只收起按钮、不改消息状态，stopped-notice 不会出现）。
    await expect(page.locator('[data-testid="streaming-cursor"]')).toBeVisible({
      timeout: 20_000,
    })
    await expect(assistant.first()).not.toBeEmpty({ timeout: 20_000 })
    await stop.click()

    await expect(page.locator('[data-testid="stopped-notice"]')).toBeVisible({ timeout: 20_000 })
    await expect(page.locator('[data-testid="generation-loading"]')).toHaveCount(0)
    await expect(page.locator('[data-testid="streaming-cursor"]')).toHaveCount(0)
    await expect(page.locator('[data-testid="chat-stop"]')).toHaveCount(0)
    await expect(page.locator('[data-testid="chat-input"] textarea')).toBeEditable()
    await expect(assistant).toHaveCount(1)
    // 真实中断：保留的是部分正文，而非完整终态回答
    const partialText = await assistant.first().innerText()
    expect(partialText.trim().length).toBeGreaterThan(0)
    expect(partialText).not.toContain('以上结论均来自知识库检索结果')
    expect(partialText).not.toContain('验证流式链路与前端渲染')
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
