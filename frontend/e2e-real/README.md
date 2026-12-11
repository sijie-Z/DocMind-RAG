# Real-stack E2E (`frontend/e2e-real`)

This suite runs a real Chromium against the real FastAPI backend, MySQL, Redis,
Elasticsearch, MinIO and SSE. Only the external LLM/embedding provider is a
deterministic local stub (`scripts/e2e/fake_llm_server.py`).

## Run locally

Prerequisites (see `DEMO.md` for the one-click path):

- backend at `E2E_API_URL` (default `http://127.0.0.1:8010`)
- provider stub at `E2E_LLM_STUB_URL` (default `http://127.0.0.1:8011`)
- MySQL/Redis/ES/MinIO reachable by the backend
- `frontend/node_modules` installed

```bash
cd frontend
E2E_REAL_BASE_URL=http://127.0.0.1:5180 \
E2E_API_URL=http://127.0.0.1:8010 \
E2E_PYTHON=python \
npm run e2e
# headed debugging: npm run e2e:real:headed
# mocked smoke suite: npm run e2e:smoke
```

Playwright starts the Vite dev server itself (`--mode` default, port 5180).

The fixture password is never persisted: `playwright.real.config.ts` generates
one per run (or uses an explicit `E2E_PASSWORD`) and passes it via the process
environment to both the seed script and the test workers. `seed.json` and the
storage states contain no password. CI sets a fixed low-entropy fake value.
Reusing a previous fixture with `E2E_SKIP_SEED=1` therefore requires exporting
the same `E2E_PASSWORD` used by that seed run.

## Fixture lifecycle

1. `global-setup.ts` invokes `scripts/e2e/seed_e2e.py` (unless `E2E_SKIP_SEED=1`).
2. The seed script registers a unique `e2e_main_<run>` user/org, uploads a
   prefixed document, waits for real indexing, creates an agent session +
   workspace file, runs one completed agent task and two `approval_mode=always`
   tasks, and creates + executes a simple workflow. It also creates a second
   quota-zero org for the 429 case and writes Playwright storage states.
3. Tests use those storage states; no `page.route` mocks exist for the core
   journeys. Failure-injection tests abort/limit network deliberately.
4. `global-teardown.ts` can run cleanup when `E2E_CLEANUP_ON_TEARDOWN=1`.
   Cleanup refuses any database not ending in `_e2e`, preserves global RBAC
   catalogs, deletes all documents from the dedicated `*_e2e` ES index, and
   `DELETE`s business rows (not `TRUNCATE`, so auto-increment ids are not
   reused while stale object/ES data could still exist).

CI runs the cleanup as a separate `if: always()` step.

## Selector contract

All interactions use `data-testid`; see the specs for the exact values. Do not
add text/CSS-class selectors for new interactions. Node testids were added to
workflow node components so overlap assertions use stable roots.

## Harness invariants

`python scripts/e2e/check_harness.py` fails if a load-bearing assertion, the
auto-login test, a health-check dependency, the `_e2e` cleanup guard, or the
failure-artifact config is removed. It runs in CI before Playwright. This is
the mutation gate: removing any of those turns it RED (verified with the four
required mutants).
