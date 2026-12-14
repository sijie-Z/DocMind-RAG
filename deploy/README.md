# DocMind Deployment Guide

## Option 1: Docker Compose (Recommended for Production)

```bash
# 1. Configure environment
cp backend/.env.docker.example backend/.env.docker
# Edit .env.docker: API keys + middleware passwords
#   (MYSQL_ROOT_PASSWORD / MYSQL_PASSWORD / MINIO_ACCESS_KEY / MINIO_SECRET_KEY / GRAFANA_PASSWORD)

# 2. Start all services
cd backend
docker compose --env-file .env.docker up -d
# compose 会先启动一次性 migrate 服务（alembic upgrade head），
# backend / worker 只有在它成功退出（exit 0）后才启动；迁移失败则整个启动中断。

# 手动重跑迁移（拉取含新迁移的代码后）：
docker compose --env-file .env.docker run --rm migrate

# 3. Verify
curl http://localhost:8000/readyz   # 就绪（依赖故障 → 503）；/livez 为存活，恒 200
curl http://localhost:8000/health   # 详细诊断视图（恒 200，含 services/ready/版本）
```

### 数据库迁移（compose）

- 迁移**只**由 `migrate` 服务执行一次，`backend` / `worker` 通过
  `depends_on: { migrate: { condition: service_completed_successfully } }` 串行等待；
  镜像入口**不会**自动跑迁移（多副本各自 upgrade 会竞争 Alembic 版本表与 DDL）。
- 后端启动期还有一道 schema guard（`python -m app`）：`alembic_version` 与迁移
  head 不一致时打印 `current=... head=...` 与修复命令并以**退出码 2** 结束进程。
- 两个开关（`.env.docker` / 环境变量）：
  - `SCHEMA_GUARD=true`（默认）：启动期校验 schema；
  - `AUTO_MIGRATE=false`（默认）：仅在显式设为 `true` 时允许启动期兜底执行
    `alembic upgrade head`（审计日志；并发启动多副本时不要开）。
- 既有**非迁移建库**（create_all 建库、没有 `alembic_version` 表）不会被自动接管：
  先按启动日志的修复指引 `alembic stamp <与库现状一致的 revision>` 纳入迁移管理，
  再 `alembic upgrade head`；否则 schema guard / initContainer 会 fail-closed。

### Service Ports

| Service | Port | Notes |
|---------|------|-------|
| Backend API | 8000 | FastAPI + Swagger at /docs |
| Frontend | (build & serve via nginx) | Run separately or via K8s |
| MySQL | 3306 | Internal only |
| Redis | 6379 | Internal only |
| Elasticsearch | 9200 | Internal only |
| MinIO Console | 9001 | Internal only |
| Kafka | 9092 | Internal only |
| Grafana | 3000 | Internal only — set GRAFANA_PASSWORD (no default credentials) |

> 安全提示：compose 中所有中间件端口仅绑定 127.0.0.1；口令类变量全部改为
> `${VAR:?required}` 引用——未在 `.env.docker`（经 `--env-file` 传入）中设置时
> compose 直接报错，不再回退到已知弱默认值。必填：MYSQL_ROOT_PASSWORD、
> MYSQL_PASSWORD、MINIO_ACCESS_KEY、MINIO_SECRET_KEY、GRAFANA_PASSWORD；
> REDIS_PASSWORD 可选（留空时 Redis 无密码，且仅绑定 127.0.0.1）。

## Option 2: Kubernetes

```bash
# 1. Create namespace
kubectl apply -f deploy/k8s/00-namespace.yaml

# 2. Create Secret（见下方「Secret 创建方式」，方式 A / B 二选一）
#    升级既有部署：先更新 Secret（含 DATABASE_URL 键），再 apply ConfigMap，
#    否则新 Pod 会因缺少 DATABASE_URL 启动失败。

# 3. Apply config
kubectl apply -f deploy/k8s/01-configmap.yaml

# 4. Run database migrations (one-shot Job) and wait for completion
kubectl apply -f deploy/k8s/09-migrate-job.yaml
kubectl wait --for=condition=complete job/docmind-migrate -n docmind --timeout=600s

# 5. Apply workloads（必须在 Job 成功之后；Job 失败时不要继续）
kubectl apply -f deploy/k8s/03-backend-deployment.yaml
kubectl apply -f deploy/k8s/04-backend-service.yaml
kubectl apply -f deploy/k8s/05-worker.yaml
kubectl apply -f deploy/k8s/10-agent-worker-deployment.yaml   # Agent Runtime 执行面（无 Service）

# 6. Deploy frontend
kubectl apply -f deploy/k8s/06-frontend-deployment.yaml
kubectl apply -f deploy/k8s/07-frontend-service.yaml

# 7. (Optional) Ingress with TLS
kubectl apply -f deploy/k8s/08-ingress.yaml

# 8. Verify
kubectl get pods -n docmind
kubectl get svc -n docmind
```

### 数据库迁移（Kubernetes）

- `09-migrate-job.yaml` 的 Job 是**唯一**执行 `alembic upgrade head` 的地方，
  迁移串行、只跑一次；Job 失败（`backoffLimit: 2` 内未成功）时**不要**继续
  rollout 后端/worker。
- backend / worker 的 Pod 带 `schema-check` initContainer（只读运行
  `scripts/check_schema.py`）：库未到迁移 head 时 init 失败、Pod 不启动 ——
  即使有人绕过发布顺序，也不会带着落后 schema 提供服务（fail-closed）。
  注意它执行的是**与 CI 相同的完整校验**（表 / 列定义 / collation），比单纯
  「版本 = head」更严：无关漂移同样会阻塞发布。失败时先看 initContainer 日志，
  按 `scripts/check_schema.py` 的列级输出修复库/迁移，不要跳过校验。
- 升级发布：先更新镜像与 Secret/ConfigMap，再重跑 Job，最后 `kubectl rollout
  restart deployment/docmind-backend deployment/docmind-worker
  deployment/docmind-agent-worker -n docmind`。
  重跑前需删除已完成的 Job：
  `kubectl delete job docmind-migrate -n docmind`（再 apply）。
- 也可以只靠启动期 schema guard 兜底：backend 在版本不一致时以退出码 2
  崩溃并打印 `current=... head=...`；但 worker 不经过 HTTP 启动路径，仍以
  Job + initContainer 为准。

### 会话工作区与代码沙箱（Kubernetes）

- 本目录 manifests **不挂载** `docker.sock`。`SANDBOX_MODE=auto/docker` 在
  Pod 内探测不到 Docker 时会 **fail-closed**（`execute_python` / 工作流代码
  节点返回 `sandbox_unavailable`），绝不静默降级为宿主进程执行。
- 会话工作区（MinIO + MySQL manifest、配额/TTL/reaper）本身不依赖 Docker：
  文件 API 与 Agent 工作区工具在 K8s 下可正常使用；只有“代码沙箱挂载工作区”
  需要可用的容器运行时。
- 确需在 K8s 中运行代码时，三选一：
  1. sidecar 暴露 Docker API（挂 `docker.sock` 等价宿主 root，仅限受信集群）；
  2. DinD sidecar（`docker:dind`，需要 privileged/适当 securityContext）；
  3. 外部沙箱执行器（推荐的生产边界）。
- 显式设置 `SANDBOX_MODE=ast` 只启用进程内 AST 沙箱：**不**提供工作区挂载，
  代码引用 `/workspace` 会被拒绝（`workspace_requires_docker`）；AST 模式不是
  宿主文件系统边界，生产环境不应把它当作 Docker 的静默替代。

### Secret 创建方式

`deploy/k8s/02-secrets.yaml` 中 `SECRET_KEY` / `JWT_SECRET_KEY` / `DATABASE_URL`
为空串（未替换则应用启动即失败，fail-closed），其余条目为 `REPLACE_ME_*` 占位符。
数据库连接串（含口令）、MinIO / Redis 口令与 API Key 只存 Secret；ConfigMap 不含
任何凭据。以下两种方式任选其一：

```bash
# 方式 A（推荐）：直接用 kubectl 创建，跳过 02-secrets.yaml
kubectl create secret generic docmind-secrets -n docmind \
  --from-literal=SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')" \
  --from-literal=JWT_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')" \
  --from-literal=DATABASE_URL="mysql+aiomysql://docmind:<DB_PASSWORD>@docmind-mysql:3306/docmind" \
  --from-literal=MYSQL_ROOT_PASSWORD="<ROOT_PASSWORD>" \
  --from-literal=MINIO_ACCESS_KEY="<ACCESS_KEY>" \
  --from-literal=MINIO_SECRET_KEY="<SECRET_KEY>" \
  --from-literal=DEEPSEEK_API_KEY="<API_KEY>" \
  --from-literal=EMBEDDING_API_KEY="<API_KEY>"

# 方式 B：编辑 02-secrets.yaml 中的空串/占位符后再 apply
kubectl apply -f deploy/k8s/02-secrets.yaml
```

> 方式 A 与 02-secrets.yaml 二选一：已用 `kubectl create` 创建的 Secret 不要再用
> `kubectl apply -f 02-secrets.yaml` 覆盖（会用空串/占位符回写）。backend 与 worker
> 通过 `envFrom.secretRef` 注入 Secret，ConfigMap 只提供非敏感配置。
> 若既有 Secret 中配置过 `RERANK_API_KEY`（云端 Rerank），升级时请保留该键；
> 模板默认优先本地 BGE（需可选依赖 `requirements-rerank.txt`；缺失自动 fallback
> 并暴露真实 provider），不包含该键。

## Agent Runtime worker (queue mode)

The durable Agent Runtime can execute agent runs on a separate execution plane
instead of inside the API request. Batch 53 adds the deployment pieces for it.

- **Topology**: the API stays the control plane (accepts requests, enqueues
  `PENDING` runs, handles cancel and approval decisions); Redis Streams provide
  the queue (`agent:runs`), the per-run lease and the per-run event stream;
  **MySQL remains the source of truth** for run state; the `agent-worker`
  (`python start_agent_worker.py`) is the execution plane (claims runs, executes
  the PER loop, publishes events); SSE clients follow the per-run event stream
  (`Last-Event-ID` replay).
- **Enabling (Compose)**: set `AGENT_RUNTIME_MODE=queue` in `.env.docker` (or the
  shell environment) and start `backend` + `agent-worker` together with
  `docker compose --env-file .env.docker up -d` (the Makefile's `docker-up`
  already does this — the flag is required for `${AGENT_RUNTIME_MODE}` compose
  interpolation). The single variable drives both services. With the default
  `inline` the API executes in-request as before and the worker stays idle.
- **Enabling (Kubernetes)**: `01-configmap.yaml` already sets
  `AGENT_RUNTIME_MODE: "queue"`; `10-agent-worker-deployment.yaml
  (docmind-agent-worker, 2 replicas)` pins the same value explicitly and injects
  ConfigMap + Secret like the other workloads.
- **Scaling**: capacity = `replicas × AGENT_RUNTIME_WORKER_CONCURRENCY`; each
  organization is capped by `AGENT_RUNTIME_ORG_CONCURRENCY` (Redis counter), with
  over-limit policy `wait` or `reject`. Workers must share the same Redis and
  MySQL; scaling out adds consumers to the same consumer group.
- **Rolling upgrade / graceful termination**: on SIGTERM the worker stops
  claiming new runs; in-flight runs finish within
  `AGENT_WORKER_SHUTDOWN_GRACE_SECONDS` (default 25s — the K8s manifest uses
  `terminationGracePeriodSeconds: 60` for headroom), leases are released, and any
  lease that still expires is reconciled/retried by another worker (bounded by
  `AGENT_RUNTIME_MAX_ATTEMPTS`). `maxUnavailable: 0` keeps capacity during a
  rollout.
- **Rollback**: set `AGENT_RUNTIME_MODE=inline` and restart the API — it executes
  in-request again and the worker stays idle. A given run is never owned by both
  inline and queue at once: moving a run inline revokes the queue ownership
  marker, and queue mode re-establishes ownership + config on resume.
- **Troubleshooting**:
  - Run `python scripts/check_agent_worker_health.py` inside the container/Pod:
    it checks `AGENT_WORKER_HEARTBEAT_FILE` freshness against
    `AGENT_WORKER_HEARTBEAT_MAX_AGE_SECONDS` (default 60s). A stale file means a
    frozen loop, a stuck claim, or a wrong path.
  - Expired leases show up as `runtime_lease_expired` retries plus reconcile
    counters/logs (`AGENT_RUNTIME_RECONCILE_*`); check worker logs for claim and
    reconcile decisions.
  - `SSE_RESUME_GONE` means the requested `Last-Event-ID` fell outside the
    stream's MAXLEN/TTL window — reconnect without the cursor, or raise
    `AGENT_RUNTIME_EVENT_TTL_SECONDS`.
  - Queue mode needs Redis and MySQL healthy; a growing PENDING backlog with no
    execution suggests the worker is absent or failing its probes.
- **Honest fallback**: queue mode without a running worker leaves runs `PENDING`
  — they are reconciled and executed once a worker starts. If you are not
  deploying the worker, keep `AGENT_RUNTIME_MODE=inline`; there is no mixed
  inline/queue ownership for a run.

## Option 3: Manual (Development)

See [CONTRIBUTING.md](../CONTRIBUTING.md) for dev setup instructions.

## Environment Variables

Key environment variables (set in `.env.docker` or the k8s Secret):

| Variable | Required | Description |
|----------|----------|-------------|
| SECRET_KEY | Yes | 32-byte hex key（部署契约：k8s/样例注入 + 启动非空校验）。**会被代码消费**：MFA secret、SMTP 口令、邮件 outbox payload、工作流触发器 secret 在未配置各自专用加密密钥时以 `SECRET_KEY` 域分离派生密钥做 Fernet 加密；个人 LLM key 始终由它派生。轮换会导致既有密文不可解密（需先轮换/重录相关凭据） |
| JWT_SECRET_KEY | Yes | 32-byte hex key for JWT signing |
| DEEPSEEK_API_KEY | Yes | LLM API key (DeepSeek / OpenAI-compatible) |
| EMBEDDING_API_KEY | No | Embedding API key（默认本机 Ollama，可复用 DEEPSEEK_API_KEY） |
| RERANK_API_KEY | No | Rerank model API key（默认优先本地 BGE，需可选依赖；缺失自动 fallback） |
| DATABASE_URL | Yes | MySQL 连接串（含口令，仅存 k8s Secret） |
| SCHEMA_GUARD | No | 默认 `true`：启动期校验数据库版本是否为迁移 head，落后则 exit 2 |
| AUTO_MIGRATE | No | 默认 `false`：设为 `true` 才允许启动期兜底执行 `alembic upgrade head`（并发副本勿开） |
| MYSQL_ROOT_PASSWORD | Yes | MySQL root password |
| MINIO_ACCESS_KEY | Yes | MinIO access key |
| MINIO_SECRET_KEY | Yes | MinIO secret key |
| REDIS_PASSWORD | No | Redis 口令（启用认证时填入 Secret） |

Generate secure keys:
```bash
python -c "import secrets; print(secrets.token_hex(32))"
python -c "import secrets; print(secrets.token_urlsafe(24))"   # 数据库/中间件密码
```

### Metrics endpoint

设置 METRICS_TOKEN 后，Prometheus 抓取需携带 Bearer 头：
```bash
curl -H "Authorization: Bearer $METRICS_TOKEN" http://localhost:8000/metrics
```

### Monitoring stack（可选）

`deploy/monitoring/docker-compose.monitoring.yml` 需要两个环境变量（Compose 插值，
未设置时直接报错）：

```bash
cd deploy/monitoring
GRAFANA_PASSWORD='<强口令>' ALERT_WEBHOOK_TOKEN='<URL 安全随机串>' \
  docker compose -f docker-compose.monitoring.yml up -d
```

- `ALERT_WEBHOOK_TOKEN` 必须与后端 `ALERT_WEBHOOK_TOKEN` 一致（后端可在
  `.env` / `.env.docker` 中设置）；两端不一致时告警会被后端拒绝。
- Alertmanager v0.26.0 不支持配置文件内环境变量展开：容器启动时用 `sed` 把
  token 渲染到 `/tmp/alertmanager.yml`，仓库内配置只保留
  `__ALERT_WEBHOOK_TOKEN__` 占位符（不落明文 token）。
- `host.docker.internal` 由 compose 的 `extra_hosts: host-gateway` 提供（Linux 可用）。

### Demo account

默认禁用（ENABLE_DEMO_ACCOUNT=false）。开启后 guest 账号仅在**首次创建**时
使用随机生成（或 DEMO_PASSWORD 环境变量指定）的初始密码，不再每次启动重置。

## 公开知识库嵌入（iframe）安全边界

- 仅 `/public/kb/` 允许被任意来源 iframe 嵌入：该路径用 CSP
  `frame-ancestors *` 放行，并且**不再发送** `X-Frame-Options`；其余
  SPA（含管理/登录）路由仍发送 `X-Frame-Options: SAMEORIGIN`。公开入口
  文档内还会禁止客户端路由跳转到管理/登录界面（CSP 不随 `router.push`
  重新协商），避免这些界面在可嵌入文档里被框住。
- 公开链接是 bearer 凭证：任何拿到链接或嵌入代码的人都能访问公开页；
  嵌入后 token 会出现在宿主页面源码中。只发布可公开的文档；链接泄露时
  在管理面板「重新生成链接」或「撤销」。
- 若前置 Cloudflare Access、nginx `auth_basic` 或类似访问闸，必须对
  `/public/kb/*` 放行匿名请求（例如 Access 策略排除该路径、该 location
  加 `auth_basic off;`），否则匿名 iframe 会拿到登录/401 而不是公开页。
- 如需收紧来源，把 `frontend/nginx.conf` 与
  `deploy/demo/security_headers_embed.conf` 中的 `frame-ancestors *`
  改为 `frame-ancestors https://your-site.example`，再重新构建前端镜像。
- nginx 的 `add_header` 不跨层继承合并：任何自行声明 `add_header` 的
  location 必须重复安全头。`frontend/src/__tests__/nginxPublicKbEmbed.test.ts`
  会对「公开路径漏放行 / 管理路径误放行 / 安全头丢失 / server 级兜底被删」
  做静态断言。

## Production Checklist

- [ ] Run database migrations before rolling out app (compose `migrate` service / k8s `09-migrate-job.yaml`)
- [ ] Generate unique SECRET_KEY and JWT_SECRET_KEY
- [ ] Set all required passwords in `.env.docker` (compose is fail-closed without them)
- [ ] Set matching ALERT_WEBHOOK_TOKEN on backend and monitoring stack (if alerting)
- [ ] Set `DEBUG=false` and `EXPOSE_EXCEPTION_DETAIL=false`
- [ ] Configure HTTPS (TLS certificate)
- [ ] Set up database backups
- [ ] Configure resource limits (CPU/memory)
- [ ] Enable monitoring (Prometheus + Grafana)
- [ ] Set up log aggregation (ELK/Loki)

## Demo（公网演示）

面向个人域名 + Cloudflare（Tunnel / Access）的公网演示部署见
[`deploy/demo/README.md`](demo/README.md)，含安全闸清单（`demo/SECURITY.md`）、
演示数据种子（`demo/seed_demo.py`）、上线自检（`demo/verify_demo.sh`）与备份脚本。
