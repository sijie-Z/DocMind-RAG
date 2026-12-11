import { spawnSync } from 'node:child_process'
import path from 'node:path'

/**
 * Best-effort fixture cleanup. Disabled by default; enable with
 * E2E_CLEANUP_ON_TEARDOWN=1. CI runs the cleanup as a separate `if: always()`
 * step so a crashed test run still gets cleaned.
 */
const STATE_DIR = process.env.E2E_STATE_DIR || path.resolve(__dirname, '.state')
const SEED_SCRIPT =
  process.env.E2E_SEED_SCRIPT || path.resolve(__dirname, '../../scripts/e2e/seed_e2e.py')
const PYTHON = process.env.E2E_PYTHON || (process.platform === 'win32' ? 'python' : 'python3')

export default async function globalTeardown(): Promise<void> {
  if (process.env.E2E_CLEANUP_ON_TEARDOWN !== '1') return
  const args = [SEED_SCRIPT, '--cleanup', '--state-dir', STATE_DIR]
  if (process.env.DATABASE_URL) args.push('--database-url', process.env.DATABASE_URL)
  if (process.env.ELASTICSEARCH_INDEX_NAME) {
    args.push('--es-index', process.env.ELASTICSEARCH_INDEX_NAME)
  }
  const result = spawnSync(PYTHON, args, { stdio: 'inherit', env: process.env })
  if (result.error) console.warn('[e2e-real] cleanup spawn failed:', result.error)
  else if (result.status !== 0) console.warn('[e2e-real] cleanup exited', result.status)
}
