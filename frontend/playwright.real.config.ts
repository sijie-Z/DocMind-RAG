import { randomBytes } from 'node:crypto'
import { defineConfig, devices } from '@playwright/test'

/**
 * Real-stack E2E configuration (batch 62).
 *
 * Unlike playwright.config.ts (pure frontend + page.route mocks), this suite
 * runs against a real FastAPI backend, MySQL, Redis, Elasticsearch, MinIO and
 * real SSE. Only the external LLM/embedding provider is replaced by
 * scripts/e2e/fake_llm_server.py.
 *
 * Required services before running:
 *   - backend on E2E_API_URL (default http://127.0.0.1:8010)
 *   - fake LLM stub on E2E_LLM_STUB_URL (default http://127.0.0.1:8011)
 *   - frontend dev server (started by Playwright webServer below)
 *
 * Seed data is created by global-setup via scripts/e2e/seed_e2e.py unless
 * E2E_SKIP_SEED=1.
 */
const BASE_URL = process.env.E2E_REAL_BASE_URL || 'http://127.0.0.1:5180'

// The fixture credential is passed through the process environment to both the
// seed script and the Playwright workers. It is never written to seed.json or
// any storage state. CI supplies a fixed low-entropy test value; local runs
// generate a per-run secret (E2E_SKIP_SEED reuse must supply E2E_PASSWORD).
if (!process.env.E2E_PASSWORD) {
  if (process.env.E2E_SKIP_SEED === '1') {
    throw new Error(
      'E2E_SKIP_SEED=1 requires E2E_PASSWORD for the existing fixture users; ' +
        'export the password used by the seed run.',
    )
  }
  process.env.E2E_PASSWORD = `E2e-${randomBytes(12).toString('hex')}!`
}

export default defineConfig({
  testDir: './e2e-real',
  fullyParallel: false,
  // Core journeys share one seeded org/session; serial execution keeps the
  // evidence deterministic (the batch requires 3 consecutive clean runs).
  workers: 1,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,
  reporter: [
    ['list'],
    ['html', { outputFolder: 'playwright-report-real', open: 'never' }],
  ],
  outputDir: 'test-results-real',
  globalSetup: './e2e-real/global-setup.ts',
  globalTeardown: './e2e-real/global-teardown.ts',
  timeout: 120_000,
  expect: { timeout: 20_000 },
  use: {
    baseURL: BASE_URL,
    headless: true,
    actionTimeout: 20_000,
    navigationTimeout: 30_000,
    screenshot: 'only-on-failure',
    video: 'retain-on-failure',
    trace: 'retain-on-failure',
    launchOptions: process.env.PW_CHROMIUM_EXECUTABLE
      ? { executablePath: process.env.PW_CHROMIUM_EXECUTABLE }
      : undefined,
  },
  projects: [
    {
      name: 'chromium',
      use: { ...devices['Desktop Chrome'] },
    },
  ],
  webServer: {
    command: 'npm run dev -- --host 127.0.0.1 --port 5180 --strictPort',
    url: BASE_URL,
    reuseExistingServer: !process.env.CI,
    timeout: 180_000,
  },
})
