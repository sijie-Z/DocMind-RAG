# AGENTS.md — DocMind 接手说明（云端开发版）

> 更新时间：2026-12-01（本地）。读者：在 GitHub 上直接接管本仓库的 AI agent / 开发者。
> **以 `origin/develop` 为唯一事实源**；本地未推送的分支、`_scratch/` 计划与评审记录都不是产品代码。

## 1. 项目是什么

DocMind 是企业级文档问答 + 合同核验 + PER Agent 平台：

- 后端：FastAPI + SQLAlchemy(async) + MySQL 8 + Redis 7 + Elasticsearch 8 + Kafka + MinIO
- Agent：PER（Planner → Executor → Reflector）+ 工具注册表/上下文引擎/技能学习/子 Agent/HITL
- 前端：Vue 3 + TypeScript + Vite + Naive UI + Pinia + vue-i18n（zh/en/ja/fr 四语，zh 为源语言）
- 部署：docker-compose、K8s manifests、Prometheus/Grafana、OpenTelemetry
- 入口文档：根 `README.md`（功能矩阵/API 表/测试边界）、`docs/architecture.html`、`deploy/README.md`

## 2. 当前权威状态（开工前先核对）

- 分支：`develop` 为集成分支；`main` 只在发版时更新
- 基线：`origin/develop` = `5bb72971`（批次七十九合并）
- 迁移 head：`086_identity_reliability`（Alembic 单 head；新增迁移必须 `down_revision` 指向它）
- 最近合并（均有独立正确性 + 变异评审 + CI 全绿 + post-merge CI 读回）：
  - #856 引用 DTO 覆盖 + 独立源核验 → `5bb72971`
  - #855 组织级 MFA 强制 + 邮件 outbox 自动排空 → `f430975d`
  - #854 审批/触发器/工作流/聊天性能边界 → `b3729d97`
  - #853 SSO MFA / 令牌吊销 / 解析与分享安全 → `e75caf3b`
  - #852 注入旁路修复 → `74436073`
- 与本次交接无关的旧开 PR（不要顺便改）：#753（ACL 内部标记）、#672（dependabot）

先执行：

```bash
git fetch origin
git log --oneline -5 origin/develop
```

不要假设本文件里的 SHA 永远最新；以 fetch 结果为准。

## 3. 云端快速开始

```bash
git clone git@github.com:sijie-Z/DocMind-RAG.git
cd DocMind-RAG
git switch develop

# 后端（Python 3.12）
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m pytest tests/ -q          # 全量较慢；先跑改动相关文件
python -m ruff check app/ tests/ scripts/ evals/
python -m ruff format --check app/ tests/ scripts/ evals/

# 前端（Node >= 22.19；CI 用 Node 22）
cd ../frontend
npm ci
npm run test          # vitest run
npm run type-check    # vue-tsc --noEmit
npm run check:no-purple
```

- CI 提供 MySQL 8 / Redis 7 / Elasticsearch 8 服务；本地跑 `tests/integration` 需设置 `RUN_INTEGRATION=1` 与真实 `DATABASE_URL` 等。
- 迁移：`cd backend && alembic upgrade head`；迁移必须在 MySQL 上可 `upgrade head → downgrade base → upgrade head`。
- 文档数字不变量：`python scripts/check_doc_facts.py`；改路由/模块/服务/模型数量时要同步 `docs/facts.json`、`docs/METRICS.md`、README/README_EN 与 `tests/unit/test_outbound_claims.py`。
- CI 工作流：`.github/workflows/ci-fast.yml`（主门禁）、`ci-hygiene.yml`、`codeql.yml`、`ci-nightly.yml`。PR 必须等 CI 全绿再合并。

## 4. 不可违反的红线

1. **删除审批**：任何删除（文件/目录/缓存/临时产物/数据库行）都必须先给用户逐项清单（路径 + 大小 + 影响），等用户明确同意。不得 `rm -rf`、`git clean -fdx`、批量删分支。
2. **临时文件只放仓库内**：`<repo>/_scratch/` 或 `<repo>/.scratch/`；pytest `--basetemp=<repo>/.scratch/pytest/<run-id>`；禁止写到 `/tmp` 之外的盘符根/家目录根（仓库内 scratch 是允许的）。
3. **不直改 develop、不 force-push develop、不 amend 已推送提交**；一人一分支一 PR。
4. **commitlint**：conventional commits（`feat|fix|test|chore|docs|style|refactor|perf|ci|build|revert`）；`merge`、`harden` 等非法类型会被拒。提交前 `git status`，不要 `git add -A` 卷入无关文件。
5. **UI 禁紫**：改前端先读 `frontend/DESIGN_SYSTEM.md`（若存在）并跑 `npm run check:no-purple`；四语文案必须同步 `zh/en/ja/fr` 与 i18n key 快照/基线。
6. **秘密**：不提交 `.env`、token、密钥；GitHub token 不入库、不打印。仓库只用 `.env.example`。
7. **诚实**：测试失败/被杀/超时如实报告；不把跳过说成通过，不编造证据。

## 5. 交付工作流（每个任务）

1. 从最新 `origin/develop` 开分支：`git switch -c feat|fix/<域>-<主题> origin/develop`。
2. 先写**判别性测试**（改前会红、改后绿）；前端测试文件头注释「变异点」。
3. 实现最小充分改动；迁移保持幂等、单 head、MySQL 安全 downgrade。
4. 本地闸门：ruff check/format、相关 pytest（分块，低内存）、`vue-tsc`、eslint、相关 vitest、i18n 四道闸、`check_doc_facts.py`。
5. **两个独立评审**（只读、对抗式；至少一个做变异实验）：正确性/安全 + 变异；按 CRITICAL/IMPORTANT/NIT/FYI 汇总，修复后复评。
6. PR 到 `develop`：正文含背景/范围/验证（命令 + 数字）/已知边界。
7. CI 全绿（所有 check success/skipped/neutral）→ squash merge（commit 标题用 PR 标题）。
8. 合并后读回：`git fetch origin develop`，核对 merge SHA、迁移单 head、post-merge CI 全绿；更新状态记录。

## 6. 架构地图

```
backend/
  app/api/v1/endpoints/       # 路由（45 个路由模块 / 45 个端点文件，统一 /api/v1）
  app/services/               # 业务服务（86 个）
  app/models/                 # SQLAlchemy 模型（47 个文件）
  app/agent/                  # PER Agent、工具、子 Agent、HITL
  app/agent/runtime/          # 持久化 Agent Runtime（批次 48：队列/租约/事件重放）
  app/worker/                 # Kafka 文档 worker + agent_worker.py（Redis Streams）
  app/rag/                    # 检索、缓存、评测、索引
  app/scim/                   # SCIM 2.0 协议层（批次 25/26/37）
  app/mcp_server/             # MCP Server（dm_ API key）
  alembic/versions/           # 迁移（当前 head 086_identity_reliability）
  tests/{unit,api,integration,behavior}
frontend/src/
  views/                      # 28 个页面模块（59 条路由记录/54 具名）
  components/                 # 含 organization/SsoSettingsPanel（SSO + SCIM 令牌 + 组→角色映射）
  api/ stores/ locales/ utils/
```

关键入口：`backend/app/main.py`、`bootstrap.py`、`api/v1/router.py`；前端 `router/index.ts`、`locales/{zh,en,ja,fr}.ts`。

## 7. 已交付能力（避免重复造）

- RAG 检索/缓存/评测、文档上传解析、知识库多租户 RBAC
- PER Agent、工作流、调度任务、技能学习、HITL、MCP Server、OpenAI 兼容 `/chat/completions`
- 持久化 Agent Runtime（批次四十八，`AGENT_RUNTIME_MODE=queue` 时启用）：复用 `agent_tasks`（无迁移）+ Redis Streams。`agent:runs` 队列 / 每 run 事件流（MAXLEN + EXPIRE）/ config TTL + 大小裁剪 / owner 标记 / SET NX PX 租约（Lua 原子续期/释放）；**只有 queue API 创建的任务可被领取/对账**，inline/HITL/resume/scheduler/fork 行无标记一律跳过且不改 DB，审批/恢复/终态显式撤销所有权；worker 条件领取（PENDING→RUNNING CAS）、租约过期按 FAILED→RUNNING 重试边恢复、对账按 id 键集分页（PENDING/RUNNING 与 FAILED 两范围，旧行不饿死新孤儿）、旧 worker 迟到写/终态事件被围栏拒绝；SSE 支持 `Last-Event-ID` 从 Redis Stream id 续读、`: ping` 心跳、终态 done。启动：`python start_agent_worker.py`。HITL 暂停后 worker 退出，审批/恢复仍走现有 inline 端点（本批边界）。
- 公开知识库只读检索/聊天/iframe 嵌入；聚合日统计（批次四十六）：公开元数据成功读取计 views、成功聊天计 chat_requests/chat_messages/tokens（失败/限流/预算拒绝/开关关闭不计），按 UTC 日聚合、仅保留 90 天、无 IP/UA/访客标识/query/回答；发布管理页分析抽屉，无新路由
- 企业 SSO OIDC（PKCE/state/nonce/JWKS/JIT/角色映射/RP logout）
- SCIM 2.0 Users（token 供应、禁用保护）+ Groups（组→角色，优先组织级 SCIM 映射，未配置回退 SSO `group_role_mapping`）
- 连接器：URL 列表、sitemap 发现（页数/文件数/元素数上限、SSRF 安全）、同步运行历史、失败告警、失败项一键重试（`POST /knowledge-sources/{id}/retry-failed`，error→active、单次 ≤500、保留增量游标）、组织级连接器健康概览（`GET /organizations/{org_id}/operations/connectors/overview`，只读聚合、≤100 源/truncated、`VIEW_ORGANIZATION` + 跨组织 404）
- 组织级出站 Webhook（批次四十/四十四）：`/organizations/{org}/outbound-webhooks` CRUD/启停/删除/secret 轮换/同步测试；连接器同步失败终态后为启用且订阅 `connector.sync_failed` 的端点入队，worker 签名投递（2xx 成功，429/5xx/网络错误 1m/5m 退避、3 次后终止，其它 4xx/3xx 立即终止），入队失败不影响告警/同步。文档处理失败事件（批次四十四）：事件闭集扩为 `connector.sync_failed` + `document.processing_failed`（endpoint events 多选，旧数据/未传 events 仍默认 connector）；文档**首次真正**进入终态 FAILED 时分发一次（以文档终态转换为界，不用 job.finished_at），payload 仅 `event/occurred_at/organization_id/document{id,filename,file_type}/error_code/job_id`（filename ≤255，无正文/路径/MinIO URL/异常原文）；成功、中间态、run 前 doc 已 FAILED 的重复终态处理均不入队；保留旧版 INDEXED 的重建失败不入队且不占用通知（之后真正 FAILED 仍分发）；仅投递本组织启用且订阅该事件的端点；入队异常（含出站侧 DB 读取失败）只记日志，不改变文档/任务状态；开关关闭时同样 no-op 且不打开出站 session。**语义**：出站 webhook 是独立通知通道，站内告警无收件人/冷却去重时仍照常投递；告警异常不阻断入队，入队异常不影响告警；`OUTBOUND_WEBHOOKS_ENABLED=false` 时入队直接 no-op（不积累 pending 行），重新开启只处理新失败事件。
- 出站 Webhook 投递历史/手动补发（批次四十二）：`GET /organizations/{org}/outbound-webhooks/{endpoint_id}/deliveries`（`VIEW_ORGANIZATION`；默认 20 条、上限 50、`status` 闭集过滤、`created_at` 倒序；响应仅 id/event_type/status/attempts/last_response_code/last_error/created_at/next_attempt_at/completed_at，绝不含 payload/secret/URL）；`POST .../deliveries/{delivery_id}/redeliver`（`UPDATE_ORGANIZATION`；仅 `failed`/`terminal`，克隆原 payload/事件新建 `pending`（attempts=0、立即到点），原记录逐字段不变；`pending`/`succeeded` → 409；跨组织/不存在 → 404；审计 `outbound_webhook_redeliver` 含组织/端点/新旧 id，无 payload/secret）。前端为端点行内展开表 + 条件重发按钮，不新增页面/路由。
- 评测：检索 recall@k、rubric、答案质量、bad case 捕获
- 入站 MCP Server（批次十六/三十一/四十一/四十三）：`/api/v1/mcp/server` 六个只读工具（search/get/list×2/metadata/ask），另有只读资源 `docmind://documents/{id}`（`resources/list` 仅本组织 viewer 可见、≤100、`updated_at` 倒序、无正文/路径；`resources/read` 复用有界读取并追加 `[truncated]`，跨组织/无权/不存在统一 `Document not found`，非法 URI 固定 `Unsupported resource URI`（-32602）、列表/读取故障固定 -32603 安全文案，审计 `mcp_resource_read` 不含正文/密钥）；`ask_knowledge_base` 在 key 绑定组织 + viewer ACL 内单轮问答，复用 OpenAI 兼容链路的检索/掩码/配额/用量与审计：`query` 去空白后 1..2000 字符、`top_k` 默认 8（与 `MCP_SERVER_MAX_TOP_K`、组织 `retrieval_top_k` 取最小）、`max_answer_chars` 默认 4000（服务端上限截断 + `truncated`）；组织月度 token 配额在检索/LLM 前强制；无检索结果不调用 LLM（`no_context=true`）；引用按文档去重且最多 10 条（`cite_id`/`document_id`/`title`/`score`）；成功及失败但有 token 的调用记 `source=mcp`/`feature=mcp_ask`，审计 `mcp_ask_knowledge_base`（不含查询词/正文/密钥）。
- LLM 自动故障切换（批次四十七）：`app/core/llm_failfast.create_chat_completion` 在主模型 401/403/429/5xx/连接不可达/建流前超时时，按 `LLM_FAILOVER_CHAIN`（JSON 数组，默认空）顺序切换备用 provider；默认 `LLM_FAILOVER_ENABLED=false` 且行为与修前一致。备用 provider 用各自的 `AsyncOpenAI`（懒构造缓存）与 `model`/`timeout_seconds`；每 provider 熔断 `LLM_FAILOVER_COOLDOWN_SECONDS`（默认 60，按 name+base_url 隔离，成功清除）；全链失败抛 `LLMFailoverExhaustedError`（只含类别，不链接原始异常）；实际 provider/model 经 `get_last_llm_attribution()` contextvar + 结构化 `llm_failover` 日志暴露。
- Agent Run Trace 与成本控制台（批次五十）：迁移 067 给 `agent_tasks` 增加可空 `total_tokens` / `cost_usd` / `primary_model` / `usage_by_model` 与组织维度复合索引（历史行不回填）。run 终态/人工暂停的统一收尾从 `token_usage_records` 按 `task_id` **重算**聚合写回（resume 多段幂等，不是二次累加）。API：`GET /organizations/{org_id}/agent-runs`（分页默认 20、上限 50 收敛；时间/状态/主模型/错误类型/task_id/会话过滤）、`.../{task_id}/trace`（run 元数据 + 脱敏步骤时间线 + 按模型 token/成本 + `llm_call_log` 调用级元数据/span 层级，缺失时优雅降级 + 错误摘要）、`.../export` 与 `.../{task_id}/trace/export`（CSV ≤10k 行、表头固定、公式注入中和、审计 `agent_trace_export`）。权限：组织管理员 + `VIEW_ORGANIZATION`，跨组织统一 404；响应不含 query/回答/prompt/密钥。前端 `/agent/runs`（管理菜单）提供筛选/分页表格/CSV 导出/详情抽屉（成本分解 + ReplayTimeline + 调用明细），四语、无紫色。
- 多 Agent 编排深度（批次七十四）：迁移 084 新增 `agent_subagent_runs`（`(parent_run_id, child_task_id)` 唯一；completed 恢复复用、不重复副作用）与`agent_team_templates`（组织级角色模板）。角色支持 name/instructions/allowed_tools/model/context_mode；工具白名单只取子代理安全 universe 与父组织白名单的交集（永不提权），delegation 工具递归防护不变。DAG 校验无环、深度 ≤4、扇出 ≤8、就绪节点并行；子任务行带 lease_owner/lease_expires_at 租约（CAS 领取 + 心跳续期，并发恢复不重复执行）；上下文 isolated（默认）/summary/shared（只读）；子任务独立 trace/tokens/cost/latency 归到父 run，共享预算入口 429 `SUBAGENT_BUDGET_EXCEEDED`；父取消传播、子失败 continue/fail 策略（fail 写父`last_error_type=subagent_failed`）。API：`/organizations/{org}/agent-team-templates` CRUD、`/organizations/{org}/agent-runs/{task_id}/subagents` 启动/列表/恢复；trace 返回子代理树（不含 task 原文/结果摘要）。前端 `/agent/runs` 增加子代理树与团队模板管理，四语，无紫色。旧 `delegate_subtask(tasks=[str])` 行为逐字保持。批次八十补强：启动即持久化完整计划的全部节点（pending + role/model/context/budget 快照），恢复可重建从未领取的节点；outcome 对完整计划求值（缺节点不再报 completed）；终态写入要求具体 lease_owner 且拒绝覆盖已终态行；节点 `budget_tokens` 传入子循环并复核实际用量（超预算 `failed/budget_exceeded`）。

## 8. 已知边界 / 残余风险
- 多 Agent 编排（批次七十四）：子任务完成边界以 `agent_subagent_runs.status=completed` 为准；崩溃时处于 running 且租约为空/已过期的子任务在恢复时重跑（at-least-once，可能重复一次副作用），租约仍活跃的行由持有者拥有、恢复跳过；completed 行永不重跑（CAS 同时挡住并发窗口内刚完成的行）。DAG 深度/扇出上限是静态校验，不做运行中动态扩缩；shared 上下文只是只读提示 + 子代理无法写回父状态的结构边界，不是内容级沙箱；子任务 token 记账归到父 run（`token_usage_records.task_id=parent_run_id`，`request_id/feature` 带 child_run_id），父 run 收尾聚合因此包含子任务；取消传播依赖 cancel_check 轮询（≤0.25s 粒度），非强杀正在执行的子进程；恢复接口会重跑 failed/cancelled/skipped 的非完成行（显式重试语义）。API 启动/恢复继承组织 tool_whitelist；取消检查同时看 Redis 协作取消旗与 DB 终态；runner 抛异常/被取消时，已写入 usage sink 的 tokens/cost 仍落失败/取消行与用量记录。批次八十边界：完整计划持久化只对修复后启动的运行生效；修复前创建、且当时从未为某些计划节点落行的旧运行，恢复无法事后补造这些节点（只能恢复已有行）。组织删除的 attached-data 检查已纳入 agent_subagent_runs / agent_team_templates（避免 MySQL 1451）。

- LLM 自动故障切换（批次四十七）：只对 401/403/429/5xx/连接不可达/建流前超时切换，400/422 等调用方错误不切换；流式仅在**建流前**失败时切换，已开始输出后的中断不迁移（不做跨 provider 对话中途迁移）；熔断是进程内状态（按 provider name+base_url），多 worker 各持一份；实际 provider/model 目前只经 contextvar + 结构化日志归因，既有 usage/审计结构没有 provider 字段（跨任务不传播）；备用链密钥只来自环境变量，`LLM_FAILOVER_CHAIN` 已纳入 `mask_secrets` 整体打码，日志/异常只出现 provider 名与类别。
- Agent Runtime（批次四十八）：queue 模式 HITL 审批/计划审批暂停后由现有 inline 端点恢复，队列不重新领取；硬崩溃下工具副作用 at-least-once；租约围栏为写前检查而非分布式事务；最终提交结果未知（paused_for_final_commit）保持 RUNNING，绝不伪造成 FAILED；config/事件流 TTL 保留（默认 24h）且写入有大小上限；入队先写 config/owner 再落 DB 行，所有权 TTL 过期由有界清扫如实置 FAILED（`runtime_ownership_expired`），清扫跳过活跃租约与 fork 克隆，worker 心跳续 owner/config TTL；RUNNING+ready 快照收敛 COMPLETED；非法 `AGENT_RUNTIME_MODE` / `AGENT_RUNTIME_OVER_LIMIT_POLICY` 回退 inline/wait；前端尚未自动 `Last-Event-ID` 重连（续读面向 SDK/手动）。
- 真实 MinIO/Kafka E2E 已覆盖（批次三十三）：MinIO 存储往返（put/get/stat/presign/remove + bucket 懒创建）、S3 连接器真实同步（首次/ETag 未变不重下/单对象变化只重抓/删除标记 `not_in_s3` 且保留文档）、Kafka producer→consumer 往返；批次三十五补齐 **Kafka → worker → ES 文档处理链**真实 E2E（生产消息 → 真实 consumer/`run_consume_loop` → 真实 processor → MinIO 下载/解析/分块 → 真实 ES 索引 → 文档 INDEXED/job SUCCESS；嵌入为确定性本地替身，记录调用/维度）。CI integration 与 nightly 均带 MySQL+Redis+ES+MinIO+Kafka service，`REQUIRE_MINIO_KAFKA=1` 哨兵防止静默 skip。仍未 E2E：外部 embedding 供应商调用（CI 无凭据，始终替身）与 MinIO 多部件/权限策略。
- sitemap 支持 `.xml.gz`（有界 gzip：wire 10MB、解压后 20MB、仅单 member；wire 超限 `too_large`，解压超限 `sitemap_too_large`）；索引嵌套 >1 层失败；裁剪不删除文档（只标记下线）。
- S3 连接器（批次三十四/三十六）：`.pdf`/`.docx`/`.xlsx`/`.pptx` 原样上传（sha256 命名对象）+ 真实 PDF/WORD/EXCEL/PPT Document 类型/MIME + 现有解析管线任务；单个二进制 ≤ `CONNECTOR_S3_MAX_BINARY_BYTES`（默认 20MB，超限 `s3_file_too_large`，空对象 `s3_empty_content`），文本对象仍 2MB 且路径不变；旧版 `.doc/.xls`、PPTX 图片/媒体与演讲者备注、XLSX 公式求值、图片 OCR 仍不同步。对象正文 GET 200 的响应体上限放宽到二进制上限，ListObjects/错误 XML 仍 4MB；二进制读取超限（含 HTTP 有界 reader 触发）统一 `s3_file_too_large`。
- 解析器（批次三十六）：新增 `.pptx` 逐页文本框/表格文本抽取（group shape 深度有界、图片/媒体跳过、损坏/加密/非 PPTX 有界失败、空正文返回空 content）；`.xlsx` openpyxl 语义不变；不支持 `.ppt`/`.doc`/`.xls` 旧版二进制、PPTX 演讲者备注与图片 OCR、XLSX 公式求值。
- SCIM：Groups 角色映射优先级为组织级 SCIM 设置（`/organizations/{id}/scim/settings`）> SSO `group_role_mapping` > 无映射（只同步成员不改角色）；真实 MySQL RR 并发/死锁只在 SQL 顺序测试与编译守卫层面验证。
- 连接器告警：通知服务 1 分钟同 title 去重会让审计计数略高；全部发送失败时冷却已消费；fan-out 在同步锁释放前执行。
- 连接器失败项重试（批次三十八）：只重置 `status=error` 的 item（单次硬顶 500，重复调用分批），不触碰 `active`/`not_found`，保留 `document_id`/ETag/Last-Modified/`content_sha256` 与增量游标；先提交重置再复用 run-now 排队，暂停/创建者停用/已有同步时返回 `reset_count>0` + `queued=false`（重置不丢、不谎报排队）。若重置时该源已有同步在跑，运行中的同步在收尾时可能用旧的 item 快照覆盖本轮重置状态，下一轮同步会再次尝试；本批不做逐 item 重试、not_found 重置、清空 ETag 强制全量或自动重试策略变更。
- 连接器健康概览（批次三十九）：只读聚合，不返回 URL/token/secret/知识库 id；`sources` 最多 100 条（失败优先、最近同步在前，超出 `truncated=true`），`totals` 始终覆盖全组织；`failing` = `last_status=failed` 或 `error_count>0`，`running` 以 `last_status=running` 为准（进程内 `_active_sources` 只做单飞，不单独上报），`due_soon` 含已过期未跑；门控/scope 与数据源家族一致（`CONNECTOR_ENABLED=false` → 404，API Key 需 `knowledge:read`）。前端卡片挂在 `/knowledge/sources` 数据源页顶部（该页无 admin 路由门禁，组织管理员可实际到达；仅 `isAdmin` 渲染），复用批次三十八重试入口并在成功后回读概览；组织切换清空旧组织数据，加载失败显示错误态而非旧源列表；不新增页面/路由。
- 出站 Webhook（批次四十）：secret 只在创建/轮换响应出现一次，GET/审计/日志均不含 secret；URL 默认拒绝私网/环回/元数据（`OUTBOUND_WEBHOOK_ALLOW_PRIVATE=true` 仅本地开发例外），发送连接固定到 DNS 校验后的 IP、不跟随重定向、TLS 校验开启、连接 5s/总 10s、响应最多读 1 KiB；投递为 at-least-once（领取租约 60s，超时重领后旧 worker 的迟到结果按 attempts fencing 丢弃），可能重复投递；`OUTBOUND_WEBHOOKS_ENABLED` 默认关闭，关闭时管理 API 与投递 poll 均不工作；自定义 headers/模板、Slack/飞书专用格式仍不支持。
- 入站 MCP `ask_knowledge_base`（批次四十一）：单轮问答，无多轮会话记忆/流式/自定义 system prompt/跨组织；答案按 `max_answer_chars`（默认 4000，服务端上限 `MCP_SERVER_MAX_CHARS`）截断并标记，引用最多 10 条且含 `document_id`（同组织 + viewer ACL 内供客户端继续读文档）；配额是入口检查、不预扣（并发请求可短暂超限）；上游/检索失败只返回固定安全文案，已产生的 token 仍按 `mcp_ask` 入账；审计写入失败不影响答案。
- 入站 MCP Resources（批次四十三）：只读，无写入/订阅/变更通知；列表不做分页，固定返回最近 100 个 viewer 可见文档；资源 id 仅接受 `[A-Za-z0-9][A-Za-z0-9._:-]{0,63}`（首字符必须字母或数字、总长 ≤64）以免非法 URI，正常 UUID/短 id 不受影响；不通过 resources 提供二进制原文（PDF/图片），读取的始终是解析后的有界文本：列表与读取的 `mimeType` 固定 `text/plain`（源文件 MIME 在 `_meta.sourceMimeType`，列表 `size` 留空避免把源文件字节数误读成正文大小），上限与 `get_document` 共用 `MCP_SERVER_MAX_CHARS`，`_meta.preview_chars` 为预览文本长度（截断时不是全文长度）；列表查询/投影与正文读取故障分别返回固定 -32603 安全文案，非法 URI 返回 -32602；列表只按 `updated_at` 倒序，不提供搜索/过滤。
- 出站 Webhook 投递历史/手动补发（批次四十二）：列表/重发都复用端点组织归属校验（跨组织统一 404）；重发不修改原投递行、不重新构造 payload（直接克隆已存储的有界 JSON），可能造成一次重复投递（at-least-once）；对 `failed`（仍有自动重试计划）手动重发会与自动重试并存；无批量重发、payload 查看/下载、按组织配置的保留期或幂等键；终态记录默认保留 30 天（`OUTBOUND_WEBHOOK_RETENTION_DAYS`，每轮清理 ≤100 行）；前端无新页面/路由。
- 公开知识库分析（批次四十六）：只统计成功请求；聊天 analytics 写入使用独立 session（失败只记 warning，不影响公开响应），原子 upsert（MySQL `ON DUPLICATE KEY UPDATE` / SQLite `ON CONFLICT DO UPDATE`）避免并发丢更新；每发布仅保留最近 90 天（写入时按发布清理，不跨发布）；`days` 在服务层 clamp 到 1–90；管理 API 为组织管理员 + `VIEW_ORGANIZATION`，跨组织/不存在/`PUBLIC_KB_ENABLED=false` 统一 404。多副本部署下 views/chat 计数各自写库（无跨副本去重，浏览器重试可能重复计一次成功读取）。
- Agent Run Trace（批次五十）：历史 run 的新增成本列保持 NULL（不回填，前端显示「—」）；聚合只在 run 收尾（终态/暂停）写回，崩溃且未走收尾的 run 可能没有聚合；`usage_by_model` 是 `token_usage_records` 的重算投影，费率配置变更后不回改历史成本；调用级延迟/请求 id 依赖 `LLM_CALL_LOG_ENABLED` 的 JSONL 留存（读取为文件尾有界窗口：trace 5000 行 / 导出 50000 行、8MiB；极繁忙的全局单文件可能漏掉更早调用；缺失时 trace 只显示按模型聚合，latency/request id 为空）；CSV 硬顶 10k 行，无异步导出/分片；前端不做实时 tail，步骤时间线依赖既有 Redis/本地回放数据是否可读；不新建 span 存储、不做 OTel 全链路。调用级 `cost_usd` 按**当前**费率估算，费率调整后与历史落库成本可能不一致，run 级成本始终以 `token_usage_records` 为准；`error_summary.message` / 调用 error 经过 PII/密钥掩码与 200 字截断，但不是内容级脱敏（上游错误可能回显片段），排障时按敏感数据处理。
- 无真实 Okta/Entra/IdP E2E；云上可用测试容器/模拟 IdP 补。
- 迁移必须在 MySQL 上验证；SQLite 测试不能覆盖行锁/快照语义。

## 9. 下一批候选（按竞品差距）

1. 评测闭环：生产 capture hook、LLM judge、结果看板、回归告警、数据集版本化
2. RAG 摄取深度：布局/表格重建、parent-child/QA/overlap/per-KB 分块
3. 连接器广度与源 ACL：Feishu/Drive/Confluence/Slack/Teams/Jira 等
4. 企业身份与通知广度：SAML/LDAP、自定义角色/组 RBAC、计划审批/连接器/Agent 终态邮件

（GitHub/Notion/S3 连接器已交付，不再列为候选。）

## 10. 不在 GitHub 上的东西

- 本地执行方的特性分支提交（`feat/scim-*`、`feat/connector-*` 等）未推送；其内容已通过 squash 合并进 develop，**GitHub 上的 develop 是完整结果**。
- 本地的 `_scratch/orchestration/` 计划/任务书/评审报告、worktree、变异副本、pytest basetemp、MySQL 测试库未上传，也不需要上传；需要背景时读 PR #786–#790 的描述即可。
- 本地 `.env`、演示数据、本地数据库不在仓库；云端用环境变量/CI secrets 自行配置。

## 11. 接手后的第一件事

```bash
git fetch origin && git log --oneline -5 origin/develop
cd backend && python -m pytest tests/unit/test_outbound_claims.py -q   # 快速核对该基线可跑
cd ../frontend && npm ci && npm run check:no-purple
```

然后从「下一批候选」里选一个，开分支、写判别性测试、走第 5 节工作流。
