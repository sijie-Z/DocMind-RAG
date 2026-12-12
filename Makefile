# DocMind Makefile — common dev & ops commands

.PHONY: help dev dev-backend dev-frontend install-backend install-frontend
.PHONY: test test-backend test-frontend lint build build-frontend
.PHONY: eval eval-check eval-ci eval-ci-baseline eval-public eval-v15-baselines eval-rerank-live
.PHONY: review-eval review-eval-baseline review-mutation narrative-eval
.PHONY: rc-accept
.PHONY: docker-up docker-down docker-logs docker-build docker-migrate db-migrate
.PHONY: clean clean-logs check

SHELL := /bin/bash
BACKEND_DIR := backend
FRONTEND_DIR := frontend

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-20s\033[0m %s\n", $$1, $$2}'

# === Development ===

dev: ## Start both backend and frontend in dev mode
	@echo "Starting backend + frontend..."
	@cd $(BACKEND_DIR) && source venv/bin/activate && uvicorn app.main:app --reload --host 0.0.0.0 --port 8000 &
	@cd $(FRONTEND_DIR) && npm run dev

dev-backend: ## Start backend dev server
	cd $(BACKEND_DIR) && source venv/bin/activate && uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

dev-frontend: ## Start frontend dev server
	cd $(FRONTEND_DIR) && npm run dev

# === Setup ===

install-backend: ## Install backend dependencies
	cd $(BACKEND_DIR) && python -m venv venv && source venv/bin/activate && pip install -r requirements.txt

install-frontend: ## Install frontend dependencies
	cd $(FRONTEND_DIR) && npm install

install: install-backend install-frontend ## Install all dependencies

# === Testing ===

test: test-backend test-frontend ## Run all tests

test-backend: ## Run backend tests
	cd $(BACKEND_DIR) && source venv/bin/activate && python -m pytest tests/ -v --tb=short

test-backend-coverage: ## Run backend tests with coverage
	cd $(BACKEND_DIR) && source venv/bin/activate && python -m pytest tests/ -v --tb=short --cov=app --cov-report=term --cov-report=html

test-frontend: ## Run frontend tests
	cd $(FRONTEND_DIR) && npx vitest run

test-frontend-coverage: ## Run frontend tests with coverage
	cd $(FRONTEND_DIR) && npx vitest run --coverage

# === RAG 评估（#208）===
# CI 门禁专用评估索引（固定名；seed --recreate 先删后建的就是它）
EVAL_CI_INDEX := docmind_knowledge_eval_ci_v1
EVAL_CI_RERANK_BASELINE := evals/baselines/ci_rerank_baseline.json

eval: ## Run RAG retrieval eval (live ES + live embeddings, #208; see backend/docs/eval-gate-phase1.md)
	cd $(BACKEND_DIR) && python -m evals run $(ARGS)

eval-check: ## Validate the golden set only (no ES/network, #208)
	cd $(BACKEND_DIR) && python -m evals check

eval-ci: ## CI 评估门禁（#208 第⑤步）：确定性重建索引 → 伪嵌入跑分 → 检索门禁 + rerank 门禁（红=非零退出；需 ES 8.11，无需 Ollama/torch）
	cd $(BACKEND_DIR) && python -m evals seed --recreate --embedding fake --index $(EVAL_CI_INDEX) $(ARGS)
	cd $(BACKEND_DIR) && python -m evals run --embedding fake --index $(EVAL_CI_INDEX) --out evals/reports/ci
	cd $(BACKEND_DIR) && python -m evals compare --report evals/reports/ci/latest.json --baseline evals/baselines/ci_baseline.json
	cd $(BACKEND_DIR) && python -m evals run --embedding fake --index $(EVAL_CI_INDEX) --rerank fake --out evals/reports/ci-rerank
	cd $(BACKEND_DIR) && python -m evals compare --report evals/reports/ci-rerank/latest.json --baseline $(EVAL_CI_RERANK_BASELINE)

eval-ci-baseline: ## 有意识更新 CI 基线（重跑并重盖 ci_baseline.json + ci_rerank_baseline.json；改基线=显式 PR 行为，评审可见）
	cd $(BACKEND_DIR) && python -m evals seed --recreate --embedding fake --index $(EVAL_CI_INDEX) $(ARGS)
	cd $(BACKEND_DIR) && python -m evals run --embedding fake --index $(EVAL_CI_INDEX) --out evals/reports/ci
	cd $(BACKEND_DIR) && python -m evals compare --report evals/reports/ci/latest.json --baseline evals/baselines/ci_baseline.json --update-baseline
	cd $(BACKEND_DIR) && python -m evals run --embedding fake --index $(EVAL_CI_INDEX) --rerank fake --out evals/reports/ci-rerank
	cd $(BACKEND_DIR) && python -m evals compare --report evals/reports/ci-rerank/latest.json --baseline $(EVAL_CI_RERANK_BASELINE) --update-baseline

review-eval: ## 核验 golden set（离线、确定性）：三张表 + 基线比对（红=回归或未登记提升）
	cd $(BACKEND_DIR) && python -m evals.review_golden

review-eval-baseline: ## 显式更新核验基线（改基线=显式 PR 行为，评审可见）
	cd $(BACKEND_DIR) && python -m evals.review_golden --update-baseline

review-mutation: ## golden 变异敏感性自检：已知破坏必须让 golden 变红
	cd $(BACKEND_DIR) && python -m evals.review_mutation

narrative-eval: ## 批次五十二 A1：叙述型分块 base(neural windows) vs HEAD(local) 检索非退化（需 embedding provider）
	cd $(BACKEND_DIR) && python -m evals.narrative_chunking $(ARGS)

# v1.5 公开复现（issue #512）：只需 ES 8.11 + 伪嵌入，无 Ollama / 无网络。
EVAL_PUBLIC_INDEX := docmind_knowledge_eval_public_v1
EVAL_PUBLIC_OUT := evals/reports/v1.5

eval-public: ## v1.5 公开复现（fake：seed --recreate → hybrid run → dense run → report，<30 分钟）
	cd $(BACKEND_DIR) && python -m evals seed --recreate --embedding fake --index $(EVAL_PUBLIC_INDEX)
	cd $(BACKEND_DIR) && python -m evals run --embedding fake --index $(EVAL_PUBLIC_INDEX) --retriever hybrid --out $(EVAL_PUBLIC_OUT)
	cd $(BACKEND_DIR) && python -m evals run --embedding fake --index $(EVAL_PUBLIC_INDEX) --retriever dense --out $(EVAL_PUBLIC_OUT)/dense
	cd $(BACKEND_DIR) && python -m evals report --hybrid $(EVAL_PUBLIC_OUT)/latest.json --dense $(EVAL_PUBLIC_OUT)/dense/latest.json --out $(EVAL_PUBLIC_OUT) --report-md evals/REPORT.md

eval-v15-baselines: ## 显式重盖 v1.5 hybrid/dense 基线（改基线=显式 PR 行为，评审可见）
	cd $(BACKEND_DIR) && python -m evals compare --report $(EVAL_PUBLIC_OUT)/latest.json --baseline evals/baselines/v1_5_hybrid_baseline.json --update-baseline
	cd $(BACKEND_DIR) && python -m evals compare --report $(EVAL_PUBLIC_OUT)/dense/latest.json --baseline evals/baselines/v1_5_dense_baseline.json --update-baseline

eval-rerank-live: ## live rerank 报告（需真实 embedding + RERANK_* 配置；provider 不可用时拒绝写数字）
	cd $(BACKEND_DIR) && python -m evals.live_rerank --out evals/reports/v1.5/live_rerank.json

# === Linting & Type Check ===

lint: ## Run all linters
	cd $(FRONTEND_DIR) && npm run lint

type-check: ## Run TypeScript type check
	cd $(FRONTEND_DIR) && npx vue-tsc --noEmit

# === Build ===

build-frontend: ## Build frontend for production
	cd $(FRONTEND_DIR) && npm run build

build: build-frontend ## Build everything for production

# === Docker ===

docker-up: ## Start all services with Docker Compose
	cd $(BACKEND_DIR) && docker compose --env-file .env.docker up -d

docker-down: ## Stop all Docker services
	cd $(BACKEND_DIR) && docker compose --env-file .env.docker down

docker-logs: ## View Docker logs
	cd $(BACKEND_DIR) && docker compose --env-file .env.docker logs -f

docker-build: ## Build Docker images
	cd $(BACKEND_DIR) && docker compose --env-file .env.docker build
	cd $(FRONTEND_DIR) && docker build -t docmind-frontend .

docker-restart: docker-down docker-up ## Restart all Docker services

docker-migrate: ## Run Alembic migrations via the one-shot compose migrate service (issue #495)
	cd $(BACKEND_DIR) && docker compose --env-file .env.docker run --rm migrate

# === Database ===

db-migrate: ## Run Alembic migrations
	cd $(BACKEND_DIR) && source venv/bin/activate && alembic upgrade head

db-migrate-new: ## Create a new Alembic migration
	cd $(BACKEND_DIR) && source venv/bin/activate && alembic revision --autogenerate -m "$(name)"

# === RC 验收 ===

# 真实全流程验收：需 DATABASE_URL 指向被测库、独立 ES 索引（未显式配置时按库名派生）、
# backend 与 Kafka worker 同库同索引运行。断言为独立命名的 PASS/FAIL，非零退出=失败。
rc-accept: ## RC 全流程验收（真实上传/解析/嵌入/索引/检索/Chat/核验/导出/归档）
	cd $(BACKEND_DIR) && python scripts/rc_accept_full_flow.py --base-url $${RC_BASE_URL:-http://127.0.0.1:8020}

# === Utility ===

clean: clean-logs ## Clean all generated files
	cd $(BACKEND_DIR) && find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
	cd $(FRONTEND_DIR) && rm -rf dist/

clean-logs: ## Clean log files
	cd $(BACKEND_DIR) && rm -f logs/*.log logs/*.log.* 

check: ## Health check for running services
	@echo "Backend:  $$(curl -s -o /dev/null -w '%{http_code}' http://localhost:8000/health || echo 'down')"
	@echo "Frontend: $$(curl -s -o /dev/null -w '%{http_code}' http://localhost:5173 || echo 'down')"
