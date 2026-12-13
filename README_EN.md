<p align="center">
  <strong>English</strong> · <a href="README.md">中文</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11+-blue?logo=python" alt="Python">
  <img src="https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi" alt="FastAPI">
  <img src="https://img.shields.io/badge/Vue_3-3.4-4FC08D?logo=vuedotjs" alt="Vue 3">
  <img src="https://github.com/sijie-Z/DocMind-RAG/actions/workflows/ci-fast.yml/badge.svg?branch=develop" alt="CI">
  <img src="https://img.shields.io/badge/License-MIT-green" alt="License">
</p>

<div align="center">
  <h1>DocMind</h1>
  <p><strong>From documents to trustworthy answers — and to deliverable review reports.</strong></p>
  <p>An enterprise RAG × Agent platform: hybrid retrieval, a PER autonomous agent, and a contract-review vertical.<br/>
  Every answer traces back to traceable source text (parser-original by default; compat fallbacks are explicitly marked); every review conclusion carries version, hash and evidence snapshots; uncertainty is reported as unidentified — never silently guessed.</p>
  <p>
    <a href="#quick-start">Quick Start</a> ·
    <a href="#architecture-in-three-minutes">Architecture</a> ·
    <a href="#engineering-quality-five-verifiable-commitments">Quality Gates</a> ·
    <a href="#contract-review-a-concrete-business-slice">Contract Review</a> ·
    <a href="docs/USER_GUIDE_EN.md">User Guide</a>
  </p>
</div>

---

## What this is

DocMind is not a chat box wrapped around an LLM. It treats an enterprise knowledge base as a system that can be **accepted by business owners** — retrieval, answer provenance, agent execution, and review deliverables each come with verifiable semantics.

Three typical uses:

- **Knowledge Q&A with provenance** — upload PDF/Word/Excel/PowerPoint/TXT/Markdown or scanned images (OCR); the system parses, chunks, retrieves with hybrid search (BM25 + vector + RRF) and reranking, then streams an answer. Citations come from **parser-original text** (parser_original) with clause/page/character anchors. `strict` is the default and only serves parser-original evidence; `compat` is an explicit migration switch where legacy documents may fall back to retrieval text **marked `legacy_unverified`**. Documents without originals return 409 `SOURCE_ORIGINAL_UNAVAILABLE` in strict mode, never disguising retrieval text as original.
- **An agent that plans, executes and self-checks** — a PER (Plan → Execute → Reflect) loop with 33 tools for complex multi-step tasks; every run produces a RunReport (what was done, why, with what result), with replay and experience memory.
- **Contract review (vertical slice)** — bind “policy/template + contract V1 + V2” into a review case: document identity and content hashes, readiness gates, evidence snapshots, deterministic clause extraction and V1↔V2 alignment, and finally a review report with coverage and disclaimers. This is the most product-oriented part of the repo.

> **Project status**: public project, completeness ahead of stability — suitable for learning, secondary development and local demos; harden security and operations before any production use. Engineering discipline comes before feature count: **numbers have a stated method, fixes come with evidence, regressions are blocked before merge** (see “Engineering quality”).

---

## Architecture in three minutes

```
┌── Frontend ─────────────────────────────────────────┐
│  Vue 3 · TypeScript · Naive UI · Vue Flow editor    │
├── API Gateway ──────────────────────────────────────┤
│  FastAPI · JWT + RBAC · SSE · WebSocket · Request ID│
├── AI Agent Core ────────────────────────────────────┤
│  PER Loop (Planner → Executor → Reflector)          │
│  Tool Registry (33) · RunReport · Hooks · Replay    │
├── RAG Pipeline ─────────────────────────────────────┤
│  HybridRetriever (BM25 + vector + RRF) · Reranker   │
│  two-level cache · PII masking · original O/E split │
├── Data layer ───────────────────────────────────────┤
│  MySQL 8 · Elasticsearch 8 · Redis 7 · Kafka · MinIO│
└─────────────────────────────────────────────────────┘
```

Lifecycle of a RAG request:

```
upload → parse (original O vs retrieval text E stored separately) → chunk → embed → index
ask → intent/complexity routing → hybrid retrieval → rerank → context compression → streaming LLM answer
    → citations only expose parser-original text (O); strict is the default, while compat is an explicit migration switch (legacy text marked legacy_unverified); rebuilt/version-hash changes are marked stale
```

Contract review end-to-end:

```
register document identity → readiness gate → create case (blocked/ready + reason codes)
→ evidence snapshots (quote + hash + locator) → rule-based extraction/alignment
→ per-item human decisions → export review report (versions/hashes/coverage/human-review items)
```

## Capabilities

| Area | What it does | Key facts |
|------|--------------|-----------|
| Knowledge base / RAG | multi-format parsing (OCR included), lexical-hash boundary chunking (not neural semantic chunking: boundaries use deterministic character n-gram hash vectors, while final chunk vectors still come from the real embedding model), hybrid retrieval, reranking, query rewriting/HyDE, semantic cache, strict mode, chunk browsing and manual correction, one-click bad case → eval case | scoring happens on enhanced text; **the evidence exit defaults to strict (parser-original only; compat is an explicit switch whose legacy fallback must be marked)**; unusable documents return `SOURCE_ORIGINAL_UNAVAILABLE`; manual corrections are stored in a separate audited row labeled `manual_override` and never overwrite originals or evidence hashes; eval cases deduplicate by organization-scoped query + golden set, so repeated saves return the existing case |
| Agent | PER loop, DAG-based parallel scheduling, timeout/retry/fallback, adversarial reviewer, RunReport, replay, experience memory | **33 Built-In Tools** (10 tools are injected by default; terminal/Feishu/delegation are gated) |
| Contract review | document role/family/version/content hash, readiness, review cases, evidence snapshots, deterministic extraction and alignment | text facts and change types only (modified/renumbered/…); no legal conclusions; ambiguous facts are never guessed |
| Platform | multi-tenant org isolation, RBAC + API-Key scopes, audit logs, Prometheus/Grafana, OpenTelemetry, 25 SSE event types | org isolation spans retrieval/chat/documents/cache/WS; failure semantics are decidable (4xx + error_code) |
| Enterprise identity | Enterprise SSO (OIDC BFF, JIT provisioning, IdP role mapping, RP-initiated logout); SCIM 2.0 Users + Groups provisioning (org Bearer tokens, create/update/soft-deactivate, group membership and group → role) | SCIM tokens store only sha256 + a display prefix; plaintext is returned once on create. `/scim/v2` and the token API are gated by `SCIM_ENABLED`; Groups prefer the organization-level SCIM group → role mapping and fall back to the SSO mapping (with neither, membership only, roles unchanged) |

<details>
<summary><b>33 Built-In Tools</b> (click to expand)</summary>

11 in `core_tools.py` + 22 under `tools/` (33 built-in tools total), with 10 tools are injected by default; see `docs/METRICS.md` for the derivation. Legacy names in `disabled_tools` act at capability granularity (e.g. `calculate` disables only the calculate operation of `utility`); canonical names disable the whole tool.

**Enterprise identity (SSO / SCIM)**: SSO lives at `/api/v1/auth/sso/*` (OIDC BFF; JIT only for explicitly allow-listed domains). SCIM 2.0 is exposed at the application root: `/scim/v2/ServiceProviderConfig`, `/scim/v2/Users` and `/scim/v2/Groups` (`GET` list/one, `POST`, `PUT`, `PATCH`, `DELETE`; the Users `DELETE` is a **soft deactivation** and never deletes users, documents or sessions). Org admins manage tokens at `/api/v1/organizations/{id}/scim/tokens`; plaintext is shown once. A token is the tenant boundary: cross-org id/userName/displayName/externalId is 404/409 and group members must belong to the token organization; owners, platform superusers and the last active org admin can be neither deactivated nor demoted; after deactivation, login and refresh are rejected by the existing `is_active` checks. Group displayName is capped at 128 characters (the mapping-key limit). The group → role mapping is independent of SSO: org admins manage the SCIM mapping at `/api/v1/organizations/{id}/scim/settings` (gated by `SCIM_ENABLED`; empty object/null clears it). Sync priority is **SCIM settings mapping > SSO `group_role_mapping` > no mapping**: a non-empty SCIM mapping gives each affected user the highest mapped role across their SCIM groups (no match → `user`); when SCIM mapping is unset, the SSO mapping applies; when both are empty, **only membership is synced and roles stay unchanged**. Group renames, membership changes and deletes recompute affected users. Roles are written only through `permission_service.set_org_admin`; `users.role` is a display label and `is_superuser` is never written.

| Category | Tools | Notes |
|----------|-------|-------|
| Knowledge | `search_knowledge_base` | hybrid search; `mode=vector` for pure semantic search |
| Web | `web_search` | live search; `action=fetch` extracts page text |
| Code | `execute_python`, `execute_sql` | sandboxed (disabled by default, opt-in) |
| Data | `utility` | calculation, conversion, language detection, numeric analysis, time |
| Translation | `translate_text` | multi-language translation |
| Documents | `extract_insights`, `extract_keywords` | summaries/structured insights, keywords |
| Analysis | `cross_document_analysis`, `generate_report` | cross-document analysis, report generation |
| Management | `list_documents`, `get_document_info` | document management |
| Conversations | `list_conversations`, `get_conversation_history` | history (extended surface) |
| External | `mcp_call`, `feishu_bitable_query` | MCP bridge, Feishu Bitable (gated) |
| Skills | `load_skill_reference`, `deep_research`, `document_comparison`, `knowledge_analysis` | skill loading, composite analysis |

</details>

---

## Engineering quality: five verifiable commitments

“No silent regressions” is not a slogan; it is a set of mechanisms enforced in CI:

1. **Evaluation gate in CI** — retrieval quality is guarded per PR with zero tolerance: Eval v1.5 ships **80 golden cases (60 positive + 20 negative)**; ClauseHit@1/@3/@5, MRR, EmptyAcc, NearMiss@5 and errors are all zero-tolerance, fail-closed. `make eval-ci` (`mode=fake`, 2026-10-24, corpus commit `d867a2b3`) measured ClauseHit@1 **70.0%** / @3 **76.7%** / @5 **80.0%**, NearMiss@5 **25.0%**, MRR **0.74**, EmptyAcc **100%**, errors **0** (PR #525, squash 552efaad; not comparable with the 28-case v1 baseline). Baseline updates are explicit PRs (`backend/docs/eval-gate-phase1.md`; method in `docs/METRICS.md`).
2. **Silent false-success cleanup (#301)** — ~551 exception handlers audited, 32 silent false-success paths closed (logout fail-closed, three-state retrieval, honest document state machine, degraded stats identity…), each with a regression test.
3. **Red first, then green + mutation checks** — every fix starts with a failing test; after the fix, injecting the defect back must fail *that* test — proof the test has discriminating power.
4. **Documented-number invariants** — SSE event count, endpoint-module count, frontend-route count and tool count are derived from source; expected values live in `docs/facts.json`, the public method for every metric (value / method / command / date / note) lives in `docs/METRICS.md`, and `backend/scripts/check_doc_facts.py` verifies code ↔ facts JSON ↔ METRICS.md ↔ docs on every PR. Frontend routes are recorded in two ways: 58 route records (53 named routes, including top-level and redirect records).
5. **Ratchet only tightens** — backend coverage floor `--cov-fail-under=42` plus four frontend baseline ratchets (hardcoded Chinese / i18n completeness / naming consistency / key usage): they block drops, never chase scores.

Hardening closed (completed): user-scoped agent memory, `/files` proxy authorization (auth + org ownership for non-public objects), pure-ASGI metrics and rate-limit middleware, legacy `ci.yml` removed; plus workflow ownership isolation, API-key masking, SSRF protection for web fetch, upload path traversal and MinIO delete fixes, agent sandbox escape closure, `execute_sql` tenant filtering, MCP subprocess env allow-list, login-failure lockout + enumeration timing defense, and end-to-end PII masking.

Historical snapshots are kept separate from current quality: `docs/legacy/` archives old evaluation artifacts (e.g. `eval_first_report_2026-06-15.json`), for reference only — **not representative of current quality** and not part of the gate.

---

## Contract review: a concrete business slice

Generic “chat + knowledge base” is hard to accept. Contract review is narrow enough to define “done”:

**Input**: one policy (or template) plus V1 and V2 of the same contract (text-layer PDF/DOCX).
**Fixed checklist**: payment term, start condition, acceptance/invoice prerequisites, exceptions/deferrals/other agreements — only these four; no “full-contract review” claim.
**What the system does**:

- `PUT /documents/{id}/review-meta`: register role, version family/sequence, effective dates; SHA-256 computed server-side from the MinIO object;
- `GET /documents/{id}/readiness`: `reviewable/blocked` with reason codes (legacy / not indexed / parse failed / missing version meta / no original text);
- `POST /reviews`: the three documents must share an org, have correct roles and increasing version sequence to become `ready`; otherwise the case is stored as `blocked` with `side:reason` codes;
- evidence snapshots: at case creation / selection, parser-original quotes are frozen with hashes, clause/page/character anchors — snapshots survive document rebuilds or deletion, while chunk and document fingerprints flag `live_source_stale`;
- `POST /reviews/{id}/analyze`: rule-based extraction (term value/unit, start events, conditions, exceptions/cross-refs) and V1↔V2 alignment (unchanged/modified/added/removed/renumbered/unidentified); date fragments and warranty periods are never mistaken for payment terms, unclear units stay `ambiguous` instead of guessing;
- Template/playbook library: organization-editable review templates; every save creates an immutable version (the four built-in items are fixed, only custom additions are allowed). A case can select a template version, while rules remain frozen in an immutable snapshot so later template edits cannot affect historic cases. Versions have a read-only diff.
- Inbound counterparty redline ledger (competitor batch six): upload a counterparty DOCX with tracked changes; a deterministic parser turns `w:ins`/`w:del`/comments into fact-only rows (clause, before/after text, author, time, location, source hash). Structures that cannot be represented losslessly (moves, formatting revisions, etc.) are explicitly recorded as `unparsed`. The ledger is append-only and uses optimistic locking for human disposition. It records only textual changes, not legal advice.
- Next batches: per-item human decisions and export with versions/hashes/coverage (in progress).

**Explicitly out of scope**: no legal conclusions (lawful/unlawful, compliant/non-compliant, risk-free, safe-to-sign), `needs_human`/`insufficient` never count as done, and no conclusion without evidence.

---

## Quick start

### Prerequisites

Docker Desktop (recommended), or: Python 3.11+ · Node.js 18+ · MySQL 8 · Redis 7 · Elasticsearch 8 · Kafka · MinIO.

### 1. Clone

```bash
git clone https://github.com/sijie-Z/DocMind-RAG.git
cd DocMind-RAG/backend
```

### 2. Configure

```bash
# host app
cp .env.example .env               # Windows: copy .env.example .env
# required for any Docker usage:
cp .env.docker.example .env.docker
```

- Host app requires `SECRET_KEY`, `JWT_SECRET_KEY` (generate with `python -c "import secrets; print(secrets.token_hex(32))"`).
- `.env.docker` requires self-generated values for `MYSQL_ROOT_PASSWORD`, `MYSQL_PASSWORD`, `MINIO_ACCESS_KEY`, `MINIO_SECRET_KEY`, `GRAFANA_PASSWORD` (no default passwords).
- Backend startup requires `SECRET_KEY`, `JWT_SECRET_KEY`; chat requires `DEEPSEEK_API_KEY`. Embedding defaults to local Ollama (nomic-embed-text / 768 dims, reusing the chat key; **the current local deployment overrides this via `.env` to qwen3-embedding:0.6b / 1024 dims**); configure `EMBEDDING_API_KEY` / `EMBEDDING_API_URL` for a cloud provider.
- Compose does whole-file interpolation before service selection: `GRAFANA_PASSWORD` is required even without selecting Grafana.

### 3. Start Infrastructure

```bash
docker compose --env-file .env.docker up -d mysql redis elasticsearch minio kafka zookeeper
```

### 4. Start the backend (with migrations)

```bash
python -m venv venv && source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
alembic upgrade head                              # schema guard refuses to start on a stale DB (issue #495)
python -m app --profile web                       # profiles: web | worker | headless | sdk | acp
```

`python -m app --profile web` compares `alembic_version` with the migration head at startup; when stale it prints `current=... head=...` and the fix command, then exits with code 2 instead of serving 500s (`SCHEMA_GUARD`; `AUTO_MIGRATE` is off by default). `uvicorn app.main:app` / `python run.py` remain compatible entrypoints.

### 5. Start the frontend

```bash
cd ../frontend && npm install && npm run dev      # http://localhost:5173
```

### Endpoints

| URL | Purpose |
|-----|---------|
| http://localhost:5173 | frontend |
| http://localhost:8000/docs | Swagger UI |
| http://localhost:8000/health | diagnostic health view |
| http://localhost:8000/readyz | readiness probe (DB/Redis/ES) |
| http://localhost:8000/metrics | Prometheus metrics |

Demo accounts: `guest` (random password printed once at creation, or `DEMO_PASSWORD`; enabled by `ENABLE_DEMO_ACCOUNT=true`); `admin` via `reset_admin.py` (`ADMIN_PASSWORD`).

---

## Project layout

```
DocMind/
├── backend/
│   ├── app/
│   │   ├── main.py                  # FastAPI compatibility entry (assembly lives in bootstrap.py)
│   │   ├── agent/                   # PER agent: loop / planner / executor / reflector
│   │   │   ├── events.py            #   SSE event types (25 types)
│   │   │   ├── core_tools.py        #   base tools (11)
│   │   │   └── tools/               #   extended tools (22; 33 built-in tools total)
│   │   ├── rag/                     # retriever / reranker / pipeline / cache
│   │   ├── api/v1/
│   │   │   ├── router.py            # main router (45 modules registered)
│   │   │   └── endpoints/           # Endpoint implementations (45 files)
│   │   ├── services/                # business services (82 services)
│   │   ├── models/                  # ORM models (46 model files)│   │   ├── core/                    # config / DB / Redis / ES / MinIO / Kafka / JWT
│   │   └── worker/                  # Kafka consumer (parse → chunk → embed → index)
│   ├── tests/                       # backend tests (unit + API + integration)
│   ├── alembic/                     # migrations
│   ├── benchmark/                   # evaluation framework (eval gate)
│   └── docker-compose.yml
├── frontend/
│   └── src/
│       ├── views/                   # pages (28 page modules, 58 route records / 53 named routes)
│       ├── components/ · api/ · stores/ · router/ · composables/ · locales/
└── docs/                            # architecture page / user guide / ADRs / metrics
```

### 🌐 API Layer (`backend/app/api/v1/`)

45 endpoint modules under `/api/v1`:
| Module | Prefix | Description |
|--------|--------|-------------|
| Auth | `/auth` | Register, login, refresh token, password reset, logout |
| Users | `/users` | User CRUD, profiles, avatars, session management, audit logs (personal API-key endpoints deprecated) |
| API Keys | `/api-keys` | Create/list/revoke `dm_` API keys (bcrypt hash, scopes; issue #480) |
| Files | `/files` | Upload/download/delete, MinIO storage, chunked upload |
| Documents | `/documents` | Document parsing, vectorization, knowledge base indexing, status tracking, paginated chunk browsing, manual correction and chunk-level enable/disable |
| Chat | `/chat` | Session CRUD, SSE streaming Q&A, strict mode, debug endpoints, OpenAI-compatible `/chat/completions` |
| Knowledge | `/knowledge` | Knowledge retrieval, statistics, settings, retrieval eval cases and run history (bad case capture) |
| Knowledge Bases | `/knowledge-bases` | Multi-knowledge-base entity CRUD (organization-scoped) |
| Data Sources | `/knowledge-sources` | URL/sitemap/GitHub/Notion/S3 connector: source CRUD, sync-now, failed-item retry (`/retry-failed`), scheduled incremental fetch; `url` sources fetch configured pages, `sitemap` sources discover the whole site before incremental fetch, `github` sources recursively discover Markdown/text files in a repository + branch and sync by blob SHA, `notion` sources BFS-discover a page tree from root pages and sync by `last_edited_time`, and `s3` sources discover text objects and PDF/DOCX/XLSX/PPTX under a bucket + prefix and sync by object ETag; every run that actually holds the sync lock (including skipped/interrupted) leaves a read-only run-history row at `/runs`; pre-claim locked/in_progress attempts are not recorded (batches 20/23/24/28/29/30, gated by `CONNECTOR_ENABLED`) |
| Rubric Eval | `/eval` | Answer-level rubric specs (weighted yes/no with NEUTRAL/STRICT/LENIENT remapping), immutable versions and read-only diff, judge/fake runs with judge-vs-human-gold calibration (agreement + confusion matrix); scores **answers**, distinct from retrieval recall@k under `/knowledge/eval` |
| Answer Quality Eval | `/eval/answer-quality` | Immutable run snapshots and trends from fixed-dimension judge scoring; distinct from rubric (user specs) and retrieval recall@k |
| Evaluation Platform | `/evaluation` | Reusable datasets (org/personal scope, CSV/JSON import-export, add from golden/badcase/online samples, secret scanning), human annotation queue (paginated claim, no duplicate claims, complete/skip), online sampling (rate/conditions/daily cap/retention, PII/secret redaction), A/B experiments (two configs, metrics/cost/latency, failure isolation, budget 429, descriptive statistics only — no significance claims; batch 73) |
| Multi-agent orchestration | `/organizations/{org}/agent-team-templates`, `/organizations/{org}/agent-runs/{task_id}/subagents` | Role definitions (name/instructions/allowed_tools/model/context_mode; tool allowlists only narrow), dependency DAG (acyclic, depth ≤4, fanout ≤8, parallel ready nodes, dependency waiting), durable child tasks (migration 084; completed rows reused on recovery without duplicate side effects, running rows re-run after a crash), isolated/summary/shared (read-only) context, per-child trace/tokens/cost/latency aggregated into the parent run, shared token budget 429, parent-cancel propagation, child failure continue/fail policy, team template CRUD (batch 74) |
| Contract Review | `/reviews` | Review cases / items / evidence snapshots + deterministic extraction and V1/V2 alignment + per-item decisions and report export (parser-original quotes + version hashes); org template library (immutable versions + read-only diff); inbound counterparty redline fact ledger (DOCX revisions/comments parsed, explicit unparsed rows, append-only, optimistic-locking disposition) |
| Session Workspace | `/workspaces` | Virtual-relative-path file list/write/upload/authenticated download/rename/delete plus session/org usage; path confinement, quotas and TTL; cross-tenant/user/session 404 (batch 58) |
| Agent Artifacts | `/artifacts` | Artifact list / detail / content (content-addressed sha256, version chain, org+user isolation); create/read/revoke read-only share links bound to a specific version (owner-only, token stored as digest); HTML/SVG responses carry a CSP sandbox |
| Public Artifacts | `/public` | Public face of artifact share links (token-only, no sign-in): metadata and content; field allowlist with no internal identifiers; revoked/expired/disabled all 404, with rate limiting and security headers |
| Public KB (admin) | `/kb-publications` | Org admins publish/rotate/revoke read-only knowledge-base links with an explicit document allow-list (token stored as digest, shown once; org-deletion protection); usage aggregated by UTC day, 90-day retention, no personal data (batch 46) |
| Public KB (anonymous read) | `/public` | Knowledge-base public face at `/kb/{token}` (shares the `/public` prefix with artifacts): token-only read-only search over the explicit allow-list only, returning title/snippet/score with no internal identifiers; revoked/expired/disabled all 404, rate-limited; each successful metadata read counts one view (iframe/embed shares the same rule) |
| Organizations | `/organizations` | Org CRUD, member management, role assignment; public knowledge-base access/chat analytics at `GET /{org_id}/publications/{publication_id}/analytics` (org admin + `VIEW_ORGANIZATION`, cross-org 404, days clamped to 1–90); organization-level agent run traces/costs at `GET /{org_id}/agent-runs[/{task_id}/trace][/export]` (page ≤50, CSV ≤10k rows, cross-org 404, no query/answer/prompt)  ; organization approval inbox (list/counts/detail/decisions, approval supervisors/admins, cross-org 404, batch 56) |
| Organization skills | `/org-skills` | Reviewed org skill library: manual authoring/version cloning, proposals, review, enable, rollback, archive; bundle import/export (pending only), effective-catalog precedence, sandboxed script test-run (Docker, off by default) |
| Personal skill drafts | `/skill-drafts` | Author-private drafts: create/edit/submit to organization review; cross-user/org 404; API keys 403 (batch 60) |
| Organization Settings | `/organizations` | Org-level settings and audit (shared prefix with Organizations) |
| Monitoring | `/monitoring` | Performance metrics, health checks, alerts, RAG quality scoring |
| Notifications | `/notifications` | Notification CRUD, read marking, WebSocket push |
| Prompts | `/prompts` | Prompt template CRUD + versioning |
| Prompt Playground | `/prompt-playground` | experiments: dataset snapshot / 2–5 variants / background runs / scoring & compare / promote new version |
| Token Usage | `/token-usage` | Usage tracking + reports |
| Manuals | `/manuals` | System user guide management |
| Workflows | `/workflows` | Workflow CRUD, execution, debugging, node definitions |
| Workflow triggers | `/workflows/{id}/triggers` | cron/webhook trigger CRUD, enable/disable, rotation, test-fire, run history |
| Workflow webhook ingress | `/workflow-hooks` | Public webhook entry (token lookup + HMAC verification + replay rejection) |
| Scheduled Tasks | `/scheduled-tasks` | Scheduled task CRUD, pause/resume, and manual trigger |
| LLM Config (deprecated) | `/llm-config` | Global config entry removed from the workflow editor; endpoints marked deprecated pending the unified Provider layer |
| Skills | `/curated-skills` | Skill discovery & management |
| Agent Memory | `/memory` | Short/long/working/reflective memory CRUD, semantic search |
| Agent | `/agent` | PER Agent conversations (SSE streaming), tool calls, configuration |
| Session Fork | `/sessions` | Session fork / seed / lineage (issue #476) |
| Persistent Terminal | `/terminal` | Container-backed persistent PTY: session CRUD, one-time WS tickets, WebSocket bridge (issue #477) |
| Agent Commands | `/commands` | Server-side command catalog and model-free execution (/help, /status, /export, /tools) |
| MCP | `/mcp` | Outbound MCP server status (admin, read-only) and inbound read-only server `/mcp/server` |
| JSON-RPC | `/rpc` | HTTP JSON-RPC 2.0 (API key + `rpc` scope; gated by `RPC_HTTP_ENABLED`) |
| User Settings | `/user` | Personal UI preferences |
| IM Gateway | `/im` | Feishu/DingTalk/Slack inbound verification/decryption, org-scoped channels and binding maps, final-reply outbox, Slack approval interactivity callback (batch 57; gated by `IM_GATEWAY_ENABLED`) |
| Webhooks | `/webhooks` | Inbound webhook rule management, HMAC-verified delivery, outbox processing (issue #478) |
| Demo Data | `/demo` | Seed demo documents & data |

**Outbound webhooks (batch 40 / 44)**: organization admins can register
`connector.sync_failed` and `document.processing_failed` endpoints (multi-select);
a terminal failure enqueues an asynchronous signed delivery. Headers are
`X-DocMind-Timestamp` and
`X-DocMind-Signature: sha256=<hex(HMAC-SHA256(secret, timestamp + "." + body))>`.
The 32-byte secret is returned only once on create/rotate and stored as Fernet
ciphertext under `WEBHOOK_ENCRYPTION_KEY`. URLs use the same SSRF protections as
connectors (http/https only, no userinfo, DNS answers must be public unless
`OUTBOUND_WEBHOOK_ALLOW_PRIVATE=true`, connection pinned to the validated IP, no
redirects, TLS verification, 5s connect / 10s total, response bounded to 1 KiB).
A background worker delivers: 2xx succeeds; 429/5xx/network errors retry after
1m/5m and terminate after 3 attempts; other 4xx/3xx terminate immediately;
disabled endpoints are never delivered. `OUTBOUND_WEBHOOKS_ENABLED` defaults to
false (management API 404 and the poll loop stays off).

Document processing failure events (batch 44): when a document first genuinely
reaches the terminal FAILED state, the worker enqueues exactly one event for
enabled endpoints subscribed to `document.processing_failed`. Success,
intermediate states, duplicate terminal processing where the document was
already FAILED before the run (consumer redelivery/retry) and rebuild failures
that preserve the previous INDEXED version never enqueue. A preserve-INDEXED
failure does not consume the notification: a later genuine FAILED transition of
the same document still enqueues once. The payload contains only `event`/
`occurred_at`/`organization_id`/`document{id,filename,file_type}`/`error_code`/
`job_id` (filename ≤255) and never document content, file paths, MinIO URLs or
exception text. Enqueue failures (including outbound-side read failures) are
only logged and never change document/job status.

**Delivery history and manual redelivery (batch 42)**: org admins can expand the
"deliveries" panel per endpoint to inspect the latest deliveries (time, event,
status, attempts, response code and a redacted error summary).
`GET /organizations/{org}/outbound-webhooks/{endpoint_id}/deliveries` returns 20
rows by default (max 50, closed-set `status` filter), newest first; responses
never include the payload, secret or target URL. A `failed`/`terminal` delivery
can be redelivered via `POST .../deliveries/{delivery_id}/redeliver`, which
clones the stored event payload into a **new** `pending` row (attempts=0, due
immediately) while leaving the original immutable audit row untouched;
`pending`/`succeeded` return 409. Terminal deliveries are retained for 30 days
by default (`OUTBOUND_WEBHOOK_RETENTION_DAYS`, bounded cleanup of at most 100
rows per worker poll).

**Connector test boundary**: URL/sitemap/GitHub/Notion/S3 connector automation
validates the sync path with a fake uploader/processor, fake responses, injected
clients and SQLite/MySQL rows. Since batch 33 the CI integration job provides
**real MinIO and Kafka services**: MinIO storage put/get/stat/presign/remove
round-trips, real S3 connector sync (first sync / unchanged ETag with no
re-download / only the changed object re-fetched / deleted object marked
`not_in_s3` while its document is kept) and a Kafka producer→consumer round-trip
are real E2E tests (`RUN_INTEGRATION=1` plus reachable services; the CI
`REQUIRE_MINIO_KAFKA=1` sentinel fails instead of silently skipping). Batch 35
adds the **Kafka → worker → ES document processing chain** as real E2E: a
produced message → real consumer/`run_consume_loop` → real `DocumentProcessor`
→ MinIO download/parse/chunk → real ES indexing → document INDEXED/job SUCCESS
(embedding uses a deterministic local stand-in that records calls/dimension).
**Still not E2E**: external embedding-provider calls (no CI credentials, the
stand-in is always used), and MinIO multipart upload/large-file/policy
behaviour; those remain covered by unit/API test doubles.

**Sitemap connector known boundaries**: only `urlset` / `sitemapindex` are
supported (namespace-insensitive; index nesting depth ≤2, files per discovery
≤`CONNECTOR_SITEMAP_MAX_FILES`, pages ≤`CONNECTOR_SITEMAP_MAX_PAGES`, XML
elements per file ≤`CONNECTOR_SITEMAP_MAX_ELEMENTS` (default 50000, byte
pre-scan, element amplification rejected before tree building)). **`.xml.gz`
(gzip) is supported**: both the entry file and sitemap-index children may be
compressed; a response is decompressed when the URL path ends in `.gz`, or the
Content-Type is `application/gzip`/`application/x-gzip`/`application/octet-stream`
and the body starts with the gzip magic bytes. Compressed (wire) bytes remain
capped by `CONNECTOR_SITEMAP_MAX_BYTES` (default 10MB) and decompressed bytes by
`CONNECTOR_SITEMAP_MAX_DECOMPRESSED_BYTES` (default 20MB); exceeding the latter
fails with `sitemap_too_large`, and corrupt/truncated gzip fails with
`sitemap_gzip_invalid`. An `application/octet-stream` body without gzip magic is
still rejected with the existing `content_type` error. Decompressed content goes
through the same DOCTYPE/ENTITY/element/page/file caps as plain XML. Only gzip
is supported: brotli/zstd, multi-file zip and nested indexes deeper than 2 are
out of scope. Only a single gzip member is accepted (trailing zero padding is
tolerated; concatenated members or non-zero trailing data fail with
`sitemap_gzip_invalid`). HTTP `Content-Encoding` decoding remains the HTTP
client's responsibility; this support targets gzip-compressed sitemap files
themselves. Failed discovery (fetch/parse/empty/cap) never changes existing
items; only a fully successful discovery marks items missing from the result as
`not_found` + `not_in_sitemap` while keeping generated documents and incremental
cursors (document deletion requires an explicit user action; URLs that return
keep syncing incrementally).

**GitHub repository connector (batch 28)**: `source_type=github` recursively
discovers `.md/.mdx/.markdown/.txt/.rst` files for an `owner/name` repository and
branch (default `main`), optionally filtered by up to 50 path prefixes. A single
discovery is capped at `CONNECTOR_GITHUB_MAX_FILES` (default 100), or
`CONNECTOR_GITHUB_MAX_FILES_UNAUTH` (default 20; the unauthenticated API limit is
60/h) without a PAT; exceeding the cap fails the whole discovery
(`github_too_many_files`) instead of silently truncating. The GitHub API host is
fixed to `https://api.github.com` (never user-configurable, so there is no SSRF
surface). Incremental sync uses the blob SHA: unchanged files are not downloaded;
changed/new files go through the existing document pipeline; removed paths are
marked `not_found` + `not_in_github` while keeping the document and cursor.
Discovery failures (auth/rate limit/network/empty repo/cap) change no items.
Private-repository PATs are encrypted at rest with `WEBHOOK_ENCRYPTION_KEY`
(Fernet); saving a token without a key is rejected with 422, while public repos
need no token. Responses only expose `has_github_token`; plaintext and ciphertext
never appear in logs, audit entries or responses. **Token rotation/removal only
changes authentication for subsequent requests; it does not clear incremental
cursors or force a refetch** (unchanged content is still skipped by blob SHA).
Only repo/branch/paths changes clear the affected items' cursors and force a
refetch. If the token is rotated or cleared concurrently during discovery, the
run is abandoned as `source_changed` without pruning any items. GitHub
webhooks/real-time sync, Issues/PR/Wiki, submodules and binary/OCR are out of
scope.

**Notion pages connector (batch 29)**: `source_type=notion` starts from one or
more root page IDs (32 hex characters or a standard UUID, 1–20) and BFS-discovers
child pages through `child_page` blocks. Total pages are capped at
`CONNECTOR_NOTION_MAX_PAGES` (default 100), child depth at
`CONNECTOR_NOTION_MAX_DEPTH` (default 4, roots at depth 0) and blocks per page at
`CONNECTOR_NOTION_MAX_BLOCKS_PER_PAGE` (default 2000); child pages hidden inside
container blocks (toggle/column_list/column/synced_block/template/callout etc.)
are found by traversing those containers up to
`CONNECTOR_NOTION_MAX_BLOCK_DEPTH` (default 10). Exceeding any cap (or
auth/not-found/rate-limit/empty-tree failures) fails the whole discovery
(`notion_too_many_pages` / `notion_too_many_blocks` / `notion_empty` etc.)
instead of silently truncating, and no item is inserted or pruned. The Notion API
host is fixed to `https://api.notion.com` (never user-configurable, so there is
no SSRF surface). Incremental sync compares `last_edited_time`: unchanged pages
are not downloaded; changed/new pages are recursively flattened into bounded
plain text (≤ `CONNECTOR_NOTION_MAX_TEXT_BYTES`, default 2 MB) and go through the
existing document pipeline; removed pages are marked `not_found` +
`not_in_notion` while keeping the document and cursor. Integration tokens are
encrypted at rest with `WEBHOOK_ENCRYPTION_KEY` (Fernet); saving one without a
key is rejected with 422, and responses only expose `has_notion_token` — never
plaintext or ciphertext in logs, audit entries or responses. **Token
rotation/removal only affects authentication for subsequent requests and does
not clear incremental cursors; only changing the root page set (page_ids) clears
affected items' cursors and forces a refetch.** If page_ids/token are changed
concurrently during discovery, the run is abandoned as `source_changed` without
pruning any items. OAuth, Notion database queries/property mapping,
comments/attachment downloads, real-time webhooks and cross-workspace access are
out of scope.

**S3 / MinIO object storage connector (batch 30)**: `source_type=s3` lists objects
(ListObjectsV2 with recursive pagination) under `s3_endpoint` + `s3_bucket` and an
optional `s3_prefix` (≤500 characters, must not start with `/`), importing only
`.md/.markdown/.txt/.html/.htm/.rst/.csv/.json` text objects and `.pdf/.docx/.xlsx/.pptx`
binary documents while skipping directory placeholder keys. A single discovery is capped at
`CONNECTOR_S3_MAX_FILES` (default 500); exceeding it fails the whole discovery
(`s3_too_many_files`) instead of silently truncating, and an empty result is
`s3_empty`. The endpoint is user/admin supplied, so both save and each sync run
validate it for SSRF: http/https only, no userinfo/query/fragment/path; loopback,
link-local and cloud metadata addresses (`169.254.169.254`, `fd00:ec2::254`,
`fe80::/10`) are **always** rejected; private/ULA endpoints require
`CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS=true` (default false; MinIO on an internal
network must enable it), every DNS-resolved address is checked, and one address
from the **validated set** is pinned as the TCP target (HTTP Host header and
HTTPS SNI keep the original hostname and there is no second DNS lookup at connect
time, closing DNS-rebinding; an empty set or a target outside the set fails
closed). HTTP redirects are disabled. Metadata response bodies (the ListObjects and
error XML that minio preloads/caches) are capped by
`CONNECTOR_S3_MAX_RESPONSE_BYTES` (default 4 MB, measured on the wire) with
`s3_response_too_large`; object-body GET 200 responses are allowed up to
`max(response cap, CONNECTOR_S3_MAX_BINARY_BYTES)` and are then bounded by object
type in the fetch layer. Oversized binary objects always surface
`s3_file_too_large`, including when the HTTP bounded reader trips first. **Non-identity Content-Encoding (gzip/br etc.) is
rejected before any body is read** (`s3_error`) and urllib3 decompression is
disabled, so a <4 MB compression bomb cannot expand into GBs.
Incremental sync uses object ETags: unchanged objects are not
downloaded; changed/new objects are read (≤ `CONNECTOR_S3_MAX_FILE_BYTES`,
default 2 MB; HTML goes through the existing text extractor, other files are
strictly UTF-8 decoded, failure `s3_decode`) and go through the existing document
pipeline; `.pdf`/`.docx`/`.xlsx`/`.pptx` files are read as **raw bytes** (≤
`CONNECTOR_S3_MAX_BINARY_BYTES`, default 20 MB; oversized `s3_file_too_large`,
empty `s3_empty_content`; never text-decoded), uploaded byte-for-byte as
`connector/{org}/{sha256}{ext}`, stored as a PDF/WORD/EXCEL/PPT Document with the real MIME
(`application/pdf` / docx / xlsx / pptx MIME) and `content_length=0`, and still enqueue a
`trigger_type=connector` processing job for the existing parser (parse quality
depends on that parser); removed objects are marked `not_found` + `not_in_s3` while keeping the
document and cursor. Access/secret keys are encrypted at rest with
`WEBHOOK_ENCRYPTION_KEY` (Fernet); saving them without a key is rejected with 422,
and responses only expose `has_s3_credentials` — never plaintext or ciphertext in
logs, audit entries or responses. Changing endpoint/bucket/prefix/credentials
clears the affected items' cursors and forces a refetch; if any of these are
changed concurrently during discovery or per-object fetch, the run is abandoned
as `source_changed` without pruning items or writing stale cursors. Secret keys
are preserved byte-for-byte (never stripped). Legacy .doc/.xls binaries, PPTX
images/media and speaker notes, XLSX formula evaluation, image OCR (S3 path) and other
binary formats, S3 event notifications/queues, cross-account AssumeRole and object-deletion
propagation are out of scope.

**One-click failed-item retry (batch 38)**: `POST /knowledge-sources/{id}/retry-failed`
resets only `status=error` items to `active` and clears `retry_count`/`error` (at
most 500 items per call; repeated calls drain the remainder). `active`/`not_found`
items and all incremental cursors (`document_id`, ETag, Last-Modified,
`content_sha256`) are left untouched, so the next sync continues incrementally
instead of forcing a full re-download. The server commits the reset first, then
reuses run-now's `queue_manual_sync` to enqueue a manual sync; if the source is
paused, its creator is disabled, or a sync is already running, the reset is
still kept and the response truthfully reports `{reset_count, queued:false}` —
only a real enqueue returns `queued:true`, and a failed enqueue is never
reported as a triggered sync. Zero failed items is a safe no-op (no queue, no
audit). The `connector_failed_items_retry` audit event contains only the
organization, source, actor and reset count — never URLs, error text or bodies.
Gate, edit permission, cross-organization 404 and admin check are identical to
run-now (`CONNECTOR_ENABLED=false` → 404; org admin + `knowledge:write` +
`MANAGE_KNOWLEDGE_BASE`).

**Connector health overview (batch 39)**: `GET
/organizations/{org_id}/operations/connectors/overview` gives the operations
panel a read-only organization-level aggregate (same gate as the data-source
family: `CONNECTOR_ENABLED=false` → 404, API keys need `knowledge:read`; org
admin / platform admin, `VIEW_ORGANIZATION` + organization isolation; a
non-member of the target organization gets 404 without learning whether it
exists). `totals` returns `sources` / `enabled` / `failing` (`last_status=failed`
**or** the source still has `error` items) / `error_items` / `running`
(`last_status=running`, written atomically when the sync lock is claimed) /
`due_soon` (`next_sync_at <= now+1h`, including overdue). Each `sources` entry
only contains id/name/source_type/enabled/last_status/last_error (truncated to
≤200 chars)/last_synced_at/next_sync_at/item_count/error_count/running, capped
at 100 rows (failing first, most recently synced first; `truncated=true` when
there are more, while `totals` still covers the whole organization). Responses
never contain URLs, tokens, secrets or knowledge-base ids; the endpoint is
read-only and never triggers a sync. The **knowledge data-source page
(`/knowledge/sources`) shows a "connector health" card at the top to admins**
(that page has no admin route guard, so org admins can actually reach it):
totals, the failing-source list (error tooltip / error count / last sync), and
the batch-38 "retry failed items" action for sources with `error_count>0`,
refreshing the overview after a successful retry. Switching organizations
clears the previous organization's data, and a failed load shows an error state
instead of the stale source list.

**Sync run history boundary**: each source keeps only the newest
`CONNECTOR_SYNC_RUN_RETENTION` (default 50) runs; older rows are deleted by id
after ordering by `(started_at, id)`. Run
rows are troubleshooting snapshots (status/counts/first error code), **not an
audit replacement** — audit logging for create/update/delete/run-now and each
sync result remains independent. `error_summary` only holds a bounded set of error
codes, never URLs, query strings or page bodies; a `running` row left by a crash
or lock takeover is marked `failed/interrupted` when the next run starts.

**Sync failure alerts (batch 27)**: when a sync run ends in `failed` (sitemap
discovery failure, all pages failed, or an unexpected exception), and the
source's `alert_on_failure` is true (default), DocMind sends an in-app
notification to the organization owner and currently active `OrgAdmin` users
(deduplicated, inactive users excluded, sorted by user id, capped at
`CONNECTOR_ALERT_MAX_RECIPIENTS`, default 20). `success` / `partial` / `skipped`
runs never alert. Two alerts for the same source are at least
`CONNECTOR_ALERT_COOLDOWN_MINUTES` (default 60) apart: a conditional UPDATE
claims `last_alert_at` before sending, so concurrent or duplicate finalizes
alert at most once. Notifications and the `connector_alert` audit entry contain
only the bounded source type, error code and recipient count — never URLs, page
bodies, emails or tokens; alert failures never change the sync outcome or run
record. The switch can be turned off per source in the data source form.

**OpenAI-compatible entry**: `POST /api/v1/chat/completions`. Point the OpenAI
Python / JS SDK `base_url` at `http://localhost:8000/api/v1`; authenticate with
`Authorization: Bearer dm_...` (requires the `chat:write` scope). `model` accepts
only `docmind` (all knowledge bases visible to the organization) and
`docmind:<knowledge_base_id>` (one knowledge base; cross-org and missing KBs both
return 404); any other model returns 400 `MODEL_NOT_SUPPORTED`. Both non-streaming
and SSE streaming (`chat.completion.chunk` + `[DONE]`) are supported; citations are
a non-breaking extension (non-streaming `choices[0].message.docmind_citations`,
streaming final-chunk `docmind_citations`) with public id / title / score only.

**v1 semantics**: `temperature` / `max_tokens` are accepted (never 422) but do
**not** change the actual generation parameters (server defaults are used);
`finish_reason` is always `stop`; `usage` is a server-side token estimate derived
from input/output text length, not a value returned by the upstream model.

**Inbound MCP Server (read-only knowledge base, batch 16 / batch 31 / batch 41 / batch 43)**:
`/api/v1/mcp/server` (Streamable HTTP, stateless + JSON responses). Disabled by
default (`MCP_SERVER_ENABLED=false` returns 404). Accepts only
`Authorization: Bearer dm_...` (requires the `knowledge:read` scope; the
organization is always the key-bound organization — JWTs and org-unbound keys
are rejected). Exposes six read-only tools: `search_knowledge_base`,
`get_document`, `list_knowledge_bases`, `list_documents`,
`get_document_metadata` and `ask_knowledge_base`. Retrieval always passes
`viewer_user_id` (private documents never enter results); document reads,
document metadata and both listings are constrained by the key-bound
organization plus the viewer ACL — cross-organization/private documents return
the same not-found text while listings return an empty page that is identical
to an unknown kb_id, and listings never return document content.
`list_knowledge_bases` counts only documents visible to the same viewer.
`top_k`/`max_chars`, page size and search length are server-capped. Each key has
an in-process fixed-window rate limit (429 + `Retry-After`), and audit records
only tool/org/result count/latency/outcome (never query text, filenames,
document text or the raw key). `ask_knowledge_base` retrieves within the
organization + viewer ACL and generates a single-turn answer with citations
(reusing the OpenAI-compatible retrieval, masking and runtime-policy chain — no
second RAG stack): `query` is stripped and must be 1..2000 characters; optional
`knowledge_base_id` returns the same `Knowledge base not found` text for
cross-organization and unknown ids; `top_k` defaults to 8 and is clamped to
`MCP_SERVER_MAX_TOP_K` and the organization runtime policy; `max_answer_chars`
defaults to 4000, is clamped to the server cap and marks `truncated` when the
answer is cut. The organization monthly token quota is enforced before any
retrieval/LLM call; when retrieval finds nothing the tool returns
`no_context=true` without calling the LLM. Successful calls and failed calls
that already consumed tokens are recorded with `source=mcp` /
`feature=mcp_ask`, plus an `mcp_ask_knowledge_base` audit event (never query
text, answer body or secrets). Citations are deduplicated per document, capped
at 10, and expose `cite_id` / `document_id` / `title` / `score`. Under the same
organization + viewer-ACL boundary the server also exposes read-only **MCP
Resources**: `resources/list` returns up to the 100 most recently updated
documents visible to the API key's user (`uri=docmind://documents/{id}`, `name`
is the filename, `mimeType` is always `text/plain` because reads return parsed
text rather than the source binary, the source MIME is in
`_meta.sourceMimeType`, `description` carries source type/size/updated time,
`_meta.readOnlyHint=true`) and never returns document
text, storage paths, cross-organization documents or other users' private
documents; `resources/read` accepts only `docmind://documents/{id}`, reuses the
bounded `get_document` reader (default `MCP_SERVER_MAX_CHARS`, with an explicit
`[truncated]` marker appended when the text is cut; contents
`_meta.preview_chars` is the preview text length and `_meta.sourceMimeType` the
source MIME), returns the same
`Document not found` for cross-organization/private/invisible/missing documents,
returns a fixed `Unsupported resource URI` (-32602) for any other URI scheme or
path, maps list-query/projection/content-read failures to a fixed -32603 safe
message (no DSN, MinIO path or exception text), and writes an
`mcp_resource_read` audit event (document_id/char count/outcome, never the text
or secrets). Point any MCP
client's Streamable HTTP URL at this endpoint. Counters are per replica;
cross-replica consistency is future work.

Swagger docs: `http://localhost:8000/docs` (OpenAPI: `/api/v1/openapi.json`).

---

## Design trade-offs (the five questions interviewers ask)

1. **Why PER instead of single-turn ReAct?** Enterprise tasks need planning, replay and explanations. The planner produces an auditable step DAG, the executor runs independent steps in parallel with retries, and the reflector self-checks before finishing; every run leaves a RunReport and replay snapshots — debuggable, not just a chat transcript.
2. **Why separate `original_text` from retrieval-augmented text?** Retrieval optimizes recall; citations must be verifiable. Long documents prepend generated summaries for scoring (E), while the evidence exit prefers parser-original text (O) marked via `text_provenance`. `strict` is the default and only allows parser-original evidence; `compat` is an explicit migration switch where legacy documents may fall back to retrieval text marked `legacy_unverified`. Documents without originals return 409 `SOURCE_ORIGINAL_UNAVAILABLE` in strict mode instead of disguising enhanced text as original. Chunk IDs are deterministic from `document_id + document_version + chunk_index + normalized text`; citations pin `quote_sha256` / `chunk_sha256` / document version, and rebuild changes are marked stale rather than silently re-pointed.
3. **Why is “cannot review” a state, not an exception?** Missing version identity, legacy text or cross-family versions are business facts; users must see reason codes (`side:reason`) and the flow must stop. Exceptions are reserved for genuine program errors. A `blocked` case cannot select evidence, cannot complete, and will never be exported as “reviewed”.
4. **Why put the evaluation gate in CI?** Retrieval/generation quality degrades silently. A zero-tolerance gate over 80 golden cases (seven metrics) turns “quality must not silently regress” into a process constraint, not a matter of discipline.
5. **Why rule-based extraction + human decisions before LLM extraction?** Build a decidable gold set and evidence chain first: rules only output text facts that can be compared field by field (term value/unit, start events, conditions, exceptions); anything unclear is `ambiguous`/`not_found`. Humans decide per item with an audit trail. Once the gold set is stable, model assistance can be added — without letting the model emit unverifiable conclusions.

**Hooks extension points** (off by default): an in-process event bus with `waterfall` (rewrite/short-circuit) and `serial` (observe) semantics; `ask` on `tools/pre_execute` reuses the HITL approval gate and cannot be bypassed. See [`docs/decisions/ADR-004-hooks.md`](docs/decisions/ADR-004-hooks.md) and more records in [`docs/decisions/`](docs/decisions/).

---

## Configuration

| Variable | Purpose | Default |
|----------|---------|---------|
| `DEEPSEEK_API_KEY` | LLM API key | required |
| `DEEPSEEK_API_URL` | LLM API URL | `https://api.deepseek.com` |
| `EMBEDDING_API_KEY` | embedding key | falls back to `DEEPSEEK_API_KEY` |
| `EMBEDDING_API_URL` | embedding URL | local Ollama |
| `DATABASE_URL` | MySQL DSN | required in deployment |
| `VECTOR_DIMENSION` | vector dimension | `768` |
| `SCHEMA_GUARD` / `AUTO_MIGRATE` | startup schema check / fallback migration | `true` / `false` |
| `ENABLE_TRACING` | OpenTelemetry | `false` |
| `ENABLE_DEMO_ACCOUNT` | demo account | `false` |
| `ENABLE_WORKFLOW_CODE_NODES` | allow workflow code nodes (security risk, off by default) | `false` |
| `LLM_FAILOVER_ENABLED` | automatic LLM failover (401/403/429/5xx/unreachable/pre-stream timeout) | `false` |
| `LLM_FAILOVER_CHAIN` | JSON array of backup providers (`name/base_url/api_key/model[/timeout_seconds]`); keys belong in env only | empty |
| `LLM_FAILOVER_COOLDOWN_SECONDS` | per-provider breaker cooldown after a failure (seconds) | `60` |

LLM failover is off by default; when off, the call path is unchanged. When enabled, the shared `create_chat_completion` (query rewrite, rerank LLM fallback, streaming generation) tries `LLM_FAILOVER_CHAIN` in order on auth/permission/rate-limit/5xx/unreachable/pre-stream-timeout failures; caller errors such as 400/422 are never retried on another provider. Exhausting the whole chain raises an aggregate error carrying category labels only (no keys or upstream bodies). **Streaming limitation**: only failures before the stream object is created can fail over; an interruption after tokens start is never migrated to another provider. Invalid or empty JSON logs a warning and keeps the feature disabled; `LLM_FAILOVER_CHAIN` is fully masked by `--dump-config`.

See `backend/.env.example` and `backend/.env.docker.example`; model/vector defaults are sourced from `backend/app/core/config/ai.py` (CPU/8G/16G auto tiers; explicit config wins).

### Durable Agent Runtime (batch 48, optional)

The default `AGENT_RUNTIME_MODE=inline` keeps the PER loop inside the SSE request (no behavior change). With `queue`, ordinary agent runs are hosted by a separate worker (reuses `agent_tasks`, **no migration**):

```bash
AGENT_RUNTIME_MODE=queue
cd backend && python start_agent_worker.py   # Redis Streams consumer; independent of the Kafka document worker
```

- **Queue/storage**: `agent:runs` Stream (consumer group `agent-workers`), per-run event stream `agent:run:{id}:events` (bounded MAXLEN + explicit EXPIRE, 24h default), run config `agent:run:{id}:config` (24h TTL, explicit whitelist, no secrets; history bounded by count/per-message/bytes), ownership marker `agent:run:{id}:owner`, lease `agent:run:{id}:lease` (SET NX PX + Lua compare-and-renew/release).
- **Ownership (critical)**: only queue-API-created runs carry the owner marker + config. Inline chat, HITL, manual resume, scheduler and fork rows have none: the worker and reconciler **skip them without touching the DB**. Approval/resume moving a run inline (or any terminal state) explicitly revokes the marker, so the worker can never reclaim it. Rows holding `agent:task:lock:{id}` (inline resume) are skipped too.
- **Reliability**: conditional DB claim (PENDING→RUNNING CAS, no double execution); expired leases recover through the existing FAILED→RUNNING retry edge (bounded by `AGENT_RUNTIME_MAX_ATTEMPTS`); startup/periodic reconciliation scans PENDING/RUNNING and `runtime_lease_expired` FAILED scopes separately with **id-keyed pagination** (old FAILED rows cannot starve newer orphans); stale workers' late writes are rejected and a worker whose lease was stolen never publishes terminal/error frames. Enqueue writes config/owner before the DB row (a crash cannot leave an ownerless PENDING row); legacy PENDING+config rows recover ownership; a RUNNING row with a ready final snapshot converges to COMPLETED; ownership-TTL-expired rows (owner+config gone, older than the TTL) are failed honestly as `runtime_ownership_expired` with a terminal event by a bounded sweep; the sweep skips runs holding an active lease and issue #499 fork clones, and the worker heartbeat refreshes owner/config TTL so a live run never ages out.
- **SSE**: queue-mode `POST /agent/chat` follows the stream; `GET /agent/tasks/{id}/stream` supports `Last-Event-ID` (Redis Stream id) replay; trimmed/unknown cursors yield `SSE_RESUME_GONE`; idle connections get `: ping` comments; existing event types are unchanged. Terminal event streams are retained until their TTL (24h default) for replay.
- **Cancel/concurrency**: cancelling a PENDING task converges to CANCELLED (DB authoritative) with a cancel-flag fence; running tasks keep cooperative cancellation. Per-worker semaphore + per-org Redis counter; over-limit policy `wait` (release the lease **before** requeueing) or `reject` (honest failure).
- **Boundaries**: `WAITING_APPROVAL` / `WAITING_PLAN_APPROVAL` are non-terminal durable states — in queue mode an approval/decision re-establishes queue ownership + config and re-enqueues a resume (no long inline execution), while inline mode keeps the existing inline behavior. An unknown final-commit outcome keeps the task RUNNING (never a fabricated FAILED). Personal LLM settings are re-resolved inside the worker from the DB (API keys never enter Redis); tool side effects are at-least-once across hard crashes; the frontend does not yet send `Last-Event-ID` automatically. Invalid `AGENT_RUNTIME_MODE` warns and falls back to inline (startup never fails on a typo); numeric knobs are bounded.

---

## Tests and evaluation

```bash
cd backend
python -m pytest tests/ -v --tb=short          # all backend tests
python -m pytest tests/ --cov=app --cov-report=html
make eval-ci                                    # evaluation gate (same as CI)
cd ../frontend && npm run test                  # frontend tests
```

Test accounting (code-derived, 2026-12-12): backend **623 test files**, frontend **330 test files**, **953 test files** in total (checked against `docs/facts.json` in CI). Pass/skip/failure counts live in CI only; this page no longer keeps a frozen passed snapshot — see `docs/METRICS.md`.

---

## Deployment

```bash
cd backend && docker compose --env-file .env.docker up -d
# starts migrate + backend + worker + mysql + redis + elasticsearch + minio
# + zookeeper + kafka + prometheus + grafana; apps wait for the one-shot migrate to exit successfully
```

| Service | Port |
|---------|------|
| FastAPI backend | 8000 |
| Vite dev server | 5173 |
| MySQL | 3308 (Docker) / 3306 (local) |
| Redis | 6390 (Docker) / 6379 (local) |
| Elasticsearch | 9200 |
| MinIO API / Console | 9000 / 9001 |
| Kafka | 9092 / 29092 (internal) |
| Prometheus / Grafana | 9090 / 3001 |

K8s manifests and deployment notes live in [`deploy/`](deploy/). When Kafka is unavailable, `/documents/upload` and rebuild endpoints automatically fall back to in-process processing, so local development never gets stuck in `pending`.

---

## Known boundaries

- Knowledge retrieval can be narrowed by an organization's knowledge base (`knowledge_base_id`) and `metadata_filters` (`tags` / `file_type`); conditions are intersected, and no match in the selected knowledge base returns no results instead of falling back to all documents in the organization.
- Workflow code nodes are off by default and must run in the Docker sandbox with `ENABLE_WORKFLOW_CODE_NODES=true`.
- The GraphRAG retrieval arm participates in the RAG retrieval path (`GRAPH_RAG_ENABLED`, off by default): query entity linking → 1–2 hop BFS → real chunk evidence filtered by viewer ACL and fused as a third RRF arm; graph-arm failures/timeouts degrade to empty without affecting keyword/vector arms. Context compression is rule-based, no LLM call; short-term/working memory is in-process while long-term/reflective memory uses Redis.
- Contract review currently covers four fixed checklist items for Chinese contracts; evidence is chunk-level quotes with clause/page/character anchors, not PDF highlighting.
- Evaluation `mode=fake` metrics guard regressions; they are not an online-quality claim for a specific model.
- Agent Runtime (batch 48; approval-resume extended in batch 53): `WAITING_APPROVAL` / `WAITING_PLAN_APPROVAL` are non-terminal durable states; in queue mode approvals/decisions re-establish queue ownership + config and re-enqueue a resume (no inline long execution), while inline mode keeps the existing behavior. Tool side effects are at-least-once across hard crashes; the lease fence is check-before-write, not a distributed transaction; unknown final-commit outcomes keep RUNNING; config/event streams are TTL-bounded (24h default) and size-capped; the frontend does not auto-reconnect with `Last-Event-ID` yet.
- Public knowledge-base analytics count **successful** anonymous requests only (metadata reads / completed chats), aggregated by UTC day; failures, rate limits, daily-budget denials and disabled chat/feature switches are not counted. Only the last 90 days (today included) are retained, and no IP, User-Agent, visitor identifier, query or answer text is stored. An embedded iframe loads the same metadata endpoint as the public page and therefore uses the same view rule.
- Agent run trace/cost console (batch 50): new cost columns are not backfilled for historical runs (shown as "—"); call-level latency/request ids depend on `LLM_CALL_LOG_ENABLED` JSONL retention and degrade to per-model aggregates; CSV export is capped at 10,000 rows; there is no real-time tail and the step timeline depends on replay data availability.

---

## Documentation map

| Document | Content |
|----------|---------|
| [`docs/USER_GUIDE_EN.md`](docs/USER_GUIDE_EN.md) | 5-minute setup → first document → first grounded answer → agent workbench |
| [`docs/architecture.html`](docs/architecture.html) | interactive architecture page (GitHub Pages: [sijie-z.github.io/DocMind-RAG](https://sijie-z.github.io/DocMind-RAG/)) |
| [`docs/METRICS.md`](docs/METRICS.md) | method behind every public number (value / command / date / note) |
| [`docs/decisions/`](docs/decisions/) | ADRs |
| [`backend/docs/eval-gate-phase1.md`](backend/docs/eval-gate-phase1.md) | eval-gate rules and baseline-update process |
| [Research repo](https://github.com/sijie-Z/DocMind-Agent-Causal-Study) | architecture decisions and experiment data |

---

<p align="center">
  <sub>Built with ❤️ by the DocMind Team · MIT License</sub>
</p>
