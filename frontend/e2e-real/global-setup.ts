import { spawnSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'

/**
 * Creates the real-stack fixture (org/user/document/workflow/agent runs) via
 * scripts/e2e/seed_e2e.py. Set E2E_SKIP_SEED=1 to reuse an existing state dir.
 */
const STATE_DIR = process.env.E2E_STATE_DIR || path.resolve(__dirname, '.state')
const SEED_FILE = path.join(STATE_DIR, 'seed.json')
const SEED_SCRIPT =
  process.env.E2E_SEED_SCRIPT || path.resolve(__dirname, '../../scripts/e2e/seed_e2e.py')
const PYTHON = process.env.E2E_PYTHON || (process.platform === 'win32' ? 'python' : 'python3')

export default async function globalSetup(): Promise<void> {
  if (process.env.E2E_SKIP_SEED === '1') {
    if (!fs.existsSync(SEED_FILE)) {
      throw new Error(`E2E_SKIP_SEED=1 but ${SEED_FILE} does not exist`)
    }
    return
  }
  fs.mkdirSync(STATE_DIR, { recursive: true })
  const args = [
    SEED_SCRIPT,
    '--state-dir',
    STATE_DIR,
    '--base-url',
    process.env.E2E_API_URL || 'http://127.0.0.1:8010',
    '--frontend-origin',
    process.env.E2E_REAL_BASE_URL || 'http://127.0.0.1:5180',
  ]
  if (process.env.E2E_RUN_ID) args.push('--run-id', process.env.E2E_RUN_ID)
  if (process.env.E2E_LLM_STUB_URL) args.push('--llm-stub-url', process.env.E2E_LLM_STUB_URL)
  console.log(`[e2e-real] seeding via ${PYTHON} ${args.join(' ')}`)
  const result = spawnSync(PYTHON, args, {
    stdio: 'inherit',
    env: { ...process.env, PYTHONIOENCODING: 'utf-8' },
  })
  if (result.error) throw result.error
  if (result.status !== 0) {
    throw new Error(`seed script exited with ${result.status}`)
  }
  if (!fs.existsSync(SEED_FILE)) {
    throw new Error(`seed script did not produce ${SEED_FILE}`)
  }
}
