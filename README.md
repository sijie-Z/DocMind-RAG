<p align="center">
  <a href="README_EN.md">English</a> · <strong>中文</strong>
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
  <p><strong>从文档到可信答案，再到可交付的核验单。</strong></p>
  <p>企业级 RAG × Agent 平台：混合检索 + PER 自主 Agent + 合同核验垂直场景。<br/>
  回答必须能回到原文；核验结论必须带版本、哈希与证据快照；不确定就标「未识别」，绝不假装成功。</p>
  <p>
    <a href="#快速开始">快速开始</a> ·
    <a href="#三分钟看懂">架构与请求生命周期</a> ·
    <a href="#工程质量五个可验证的承诺">质量门禁</a> ·
    <a href="#合同核验从一个真实业务场景切入">合同核验</a> ·
    <a href="docs/USER_GUIDE.md">使用手册</a>
  </p>
</div>

---

## 这是什么

DocMind 不是一个「聊天框套壳」：它把企业知识库当成一套**可验收的系统**来做——检索链路、答案出处、Agent 执行过程、核验交付物，每一层都有可核对的口径。

三个典型用法：

- **带出处的知识问答** — 上传 PDF/Word/Excel/PowerPoint/TXT/Markdown、扫描件（OCR），系统解析、分块、混合检索（BM25 + 向量 + RRF）、重排后流式回答；引用来自**未加工的解析原文**（parser_original），可溯源到条款/页码/字符区间。默认 `strict` 模式只允许 parser 原文作为证据；`compat` 是显式迁移开关，尚未重建的 legacy 文档可能回退到检索文本并**显式标记 `legacy_unverified`**，无原文的文档在 strict 下显式返回 409 `SOURCE_ORIGINAL_UNAVAILABLE`，绝不把检索文本伪装成原文。
- **能规划、能执行、能自检的 Agent** — PER（Plan → Execute → Reflect）循环，可调用 33 个工具完成多步任务；每轮运行产出 RunReport（做了什么、为何这么做、结果如何），支持执行回放与经验记忆。
- **合同核验（垂直场景）** — 把「制度/模板 + 合同 V1 + V2」绑成核验案件：文档版本身份与内容哈希、readiness 门禁、原文证据快照、确定性条款抽取与差异对齐，最后交付带覆盖范围与免责声明的核验单。这是本仓库最「产品化」的一块，见下文。

> **项目状态**：公开项目，功能完整度高于稳定度，适合学习、二次开发与本地演示；生产部署前请按自己的合规要求加固。工程纪律先于功能数量：**数字带口径、修复带证据、退化拦在合并前**（见「工程质量」）。

---

## 三分钟看懂

```
┌── 前端 ─────────────────────────────────────────────┐
│  Vue 3 · TypeScript · Naive UI · Vue Flow 工作流     │
├── API 网关 ─────────────────────────────────────────┤
│  FastAPI · JWT + RBAC · SSE · WebSocket · 请求 ID    │
├── AI Agent 核心 ────────────────────────────────────┤
│  PER Loop (Planner → Executor → Reflector)          │
│  Tool Registry (33) · RunReport · Hooks · 回放        │
├── RAG 管线 ─────────────────────────────────────────┤
│  HybridRetriever (BM25 + 向量 + RRF) · Reranker      │
│  二级缓存 · PII 掩码 · 原文/检索文本分离(O/E)          │
├── 数据层 ───────────────────────────────────────────┤
│  MySQL 8 · Elasticsearch 8 · Redis 7 · Kafka · MinIO │
└─────────────────────────────────────────────────────┘
```

一次 RAG 请求的生命周期：

```
上传 → 解析(原文 O 与检索文本 E 分离落库) → 分块 → 嵌入 → ES 索引
提问 → 意图/复杂度分类 → 混合检索 → 重排 → 上下文压缩 → LLM 流式生成
     → 引用只展示 parser 原文(O)；strict 为默认模式，legacy 显式 409/标记
     → 每条引用含页码/条款/字符区间/quote/hash；重建后版本或哈希变化标 stale
```

合同核验的端到端路径：

```
注册版本身份 → readiness 门禁 → 建案(blocked/ready + 原因码) → 证据快照(quote+哈希+定位)
→ 规则抽取/对齐 → 人工逐项决策 → 生成核验单(版本/哈希/覆盖范围/需人工项)
```

## 核心能力

| 方向 | 能力 | 关键事实 |
|------|------|----------|
| 知识库 / RAG | 多格式解析（含 OCR）、词法哈希边界分块（非神经语义：边界检测用确定性字符 n-gram 哈希向量，最终 chunk 向量仍由正式 embedding 模型生成）、混合检索、重排、查询改写/HyDE、语义缓存、严格模式、分块浏览与人工纠正、bad case 一键存为评测用例 | 检索评分按增强文本、**证据出口默认 strict（只放 parser 原文；compat 显式开关下 legacy 回退必须标记）**；不可用文档显式 `SOURCE_ORIGINAL_UNAVAILABLE`；人工修正只写独立审计行并标 `manual_override`，永不覆盖原文/证据哈希；评测用例按组织内 query+金标集合去重，重复保存幂等返回既有用例 |
| Agent | PER 三阶段循环、DAG 并行调度、超时/重试/回退、对抗式 Reviewer、RunReport、执行回放、经验记忆 | **33 个内置工具**（默认注入 10 个工具，终端/飞书/委派按门控开放） |
| 合同核验 | 文档角色/版本族/版本序/内容哈希、readiness、核验案件、原文证据快照、确定性抽取与对齐 | 只输出文本事实与差异类型（modified/renumbered/…），不输出任何法律结论；未识别不猜值 |
| 平台化 | 多租户组织隔离、RBAC + API Key scope、审计日志、Prometheus/Grafana、OpenTelemetry、25 种 SSE 事件 | 组织隔离贯穿检索/会话/文档/缓存/WS；失败语义可判定（4xx + error_code） |
| 企业身份 | 企业 SSO（OIDC BFF，JIT 开户、IdP 角色映射、RP-initiated logout）；SCIM 2.0 Users + Groups 供应（组织 Bearer 令牌、创建/更新/软禁用、组成员与组→角色） | SCIM 令牌库中只存 sha256 + 展示前缀，明文仅创建时返回一次；`/scim/v2` 与令牌管理 API 由 `SCIM_ENABLED` 门控；Groups 优先使用组织级 SCIM 组→角色映射，未配置时回退 SSO 映射（都没有则只同步成员、不改角色） |

<details>
<summary><b>33 个内置工具一览</b>（点击展开）</summary>

`core_tools.py` 11 个 + `tools/` 22 个，默认注入 10 个；口径见 `docs/METRICS.md`。兼容口径：`disabled_tools` 中的旧工具名按**能力粒度**生效（如 `calculate` 只禁用 `utility` 的 calculate operation），写规范名则禁用整个工具。

**企业身份（SSO / SCIM）**：SSO 走 `/api/v1/auth/sso/*`（OIDC BFF，JIT 只接受显式域名白名单）。SCIM 2.0 在应用根提供 `/scim/v2/ServiceProviderConfig`、`/scim/v2/Users` 与 `/scim/v2/Groups`（`GET` 列表/单个、`POST`、`PUT`、`PATCH`、`DELETE`；Users 的 `DELETE` 是**软禁用**，不删除用户/文档/会话），令牌由组织管理员在 `/api/v1/organizations/{id}/scim/tokens` 生成/列表/撤销，明文只展示一次。令牌即组织边界：跨组织 id/userName/displayName/externalId 一律 404/409，组成员只能是令牌组织内的用户；owner、平台超管与最后一名 active 组织管理员不可被禁用或降权；禁用后登录与刷新由既有 `is_active` 校验立即拒绝。Groups 组名 `displayName` 上限 128 字符（与映射键上限一致）。组→角色映射独立于 SSO 配置：组织管理员可在 `/api/v1/organizations/{id}/scim/settings` 维护 SCIM 组映射（`SCIM_ENABLED` 门控；空对象/null 清除）；同步时优先级为 **SCIM 设置映射 > SSO `group_role_mapping` > 无映射**——SCIM 映射非空时按用户所有 SCIM 组中的最高角色同步、未命中降为 `user`；未配置 SCIM 映射时回退 SSO 映射；两者都为空时**只同步成员关系、不改角色**。组改名/成员变化/删除后重算受影响用户。角色写入只走 `permission_service.set_org_admin`，`users.role` 仅作展示标签，绝不写 `is_superuser`。

| 类别 | 工具 | 说明 |
|------|------|------|
| 知识检索 | `search_knowledge_base` | 混合搜索；`mode=vector` 纯语义搜索 |
| 网络 | `web_search` | 实时搜索；`action=fetch` 网页正文提取 |
| 代码 | `execute_python`, `execute_sql` | 沙箱化 Python / SQL（默认禁用、opt-in） |
| 数据 | `utility` | 计算、格式转换、语言检测、数值分析、当前时间 |
| 翻译 | `translate_text` | 多语言翻译 |
| 文档 | `extract_insights`, `extract_keywords` | 摘要/结构化洞察、关键词提取 |
| 分析 | `cross_document_analysis`, `generate_report` | 跨文档分析、报告生成 |
| 管理 | `list_documents`, `get_document_info` | 文档管理 |
| 对话 | `list_conversations`, `get_conversation_history` | 会话历史（扩展面） |
| 外部 | `mcp_call`, `feishu_bitable_query` | MCP 协议桥接、飞书多维表格（默认门控） |
| 技能 | `load_skill_reference`, `deep_research`, `document_comparison`, `knowledge_analysis` | 技能加载、复合分析（后三者扩展面） |

</details>

---

## 工程质量：五个可验证的承诺

「不静默回退」不是口号，而是一组可以在 CI 里核对的机制：

1. **评测门禁进 CI（Eval Gate）** — 检索质量由零容差门禁逐 PR 守护：Eval v1.5 共 **80 条 golden set（60 正例 + 20 负例）**，ClauseHit@1/@3/@5、MRR、EmptyAcc、NearMiss@5、errors 七项指标容差为 0，任何下跌即红、fail-closed。`make eval-ci`（`mode=fake`，2026-10-24，语料 commit `d867a2b3`）实测 ClauseHit@1 **70.0%** / @3 **76.7%** / @5 **80.0%**、NearMiss@5 **25.0%**、MRR **0.74**、EmptyAcc **100%**、errors **0**（来源 PR #525，已合并，squash 552efaad；与 v1 的 28 条基线不可混比）。基线更新是显式 PR 行为（规则见 `backend/docs/eval-gate-phase1.md`，数字口径见 `docs/METRICS.md`）。
2. **静默假成功清零（#301）** — 全仓 ~551 处异常捕获全量审计，32 条静默假成功全部闭环（登出 fail-closed、检索三态、文档状态机诚实化、统计端点降级身份……），每条修复都带回归测试。
3. **先红后绿 + 变异验证** — 每笔修复先写失败测试；修复后注入缺陷必须「精确变红」，证明测试真的有判别力，而不是顺手写个能过的断言。
4. **文档数字不变量** — SSE 事件数、端点模块数、前端路由数、工具数由源码派生，期望值统一放在 `docs/facts.json`，对外口径（值/口径/命令/日期/备注）登记在 `docs/METRICS.md`；`backend/scripts/check_doc_facts.py` 在 CI 逐 PR 校验「代码 ↔ facts JSON ↔ METRICS ↔ 文档」一致。前端路由按两种口径记录：58 条路由记录（53 条具名路由，含顶层与 redirect 记录）。
5. **棘轮只缩不涨** — 后端覆盖率下限 `--cov-fail-under=42` + 前端四道基线棘轮（硬编码中文 / i18n 完备性 / 命名一致 / 用键定义）：只拦下滑、不追高分，新增长即红。

加固收口（已完成）：Agent 记忆接口按用户隔离、`/files` 代理鉴权（非公开对象需登录 + 组织归属校验）、纯 ASGI 监控与限流中间件、移除 legacy `ci.yml`；另有工作流归属隔离、API Key 掩码、Web 抓取 SSRF 防护、上传路径穿越与 MinIO 删除、Agent 沙箱逃逸封堵、`execute_sql` 租户过滤、MCP 子进程环境变量白名单、登录失败锁定 + 用户枚举时序防护、PII 全链路掩码等安全修复。

历史快照与当前口径分离：`docs/legacy/` 归档旧评测产物（如 2026-06-15 的 `eval_first_report_2026-06-15.json`），仅用于对照，**不代表当前质量**，不参与门禁；沿革见 [`docs/legacy/README.md`](docs/legacy/README.md)。

---

## 合同核验：从一个真实业务场景切入

通用「聊天 + 知识库」很难验收；合同核验是一个能定义完成标准的窄场景：

**输入**：一份制度（或模板）+ 同一份合同的 V1 与 V2（有文本层的 PDF/DOCX）。
**固定核验项**：付款期限、起算条件、验收/发票前提、例外/暂缓/另有约定——只做这四类，不宣称「全合同审查」。
**系统做的事**：

- `PUT /documents/{id}/review-meta`：注册文档角色、版本族/版本序、生效期，服务端从 MinIO 对象流式计算 SHA-256；
- `GET /documents/{id}/readiness`：`reviewable/blocked` + 原因码（legacy/未索引/解析失败/缺版本身份/无原文）；
- `POST /reviews`：三份文档同组织、角色正确、版本序递增才能 `ready`；否则 `blocked` 落库并带 `side:reason`；
- 证据快照：建案/选择时把 parser 原文的 quote、哈希、条款/页码/字符区间固化成行——文档 later 被重建或删除，快照仍可读，并用 chunk 指纹 + 文档处理指纹标注 `live_source_stale`；
- `POST /reviews/{id}/analyze`：纯规则抽取（期限值/单位、起算事件、条件、例外/交叉引用）+ V1↔V2 对齐（unchanged/modified/added/removed/renumbered/unidentified）；日期片段与保修/质保期不会被误认为账期，单位存疑标 `ambiguous` 不猜值；
- 模板/playbook 库：组织可编辑的核验模板，每次保存生成不可变版本（内置四项固定，只能追加自定义项）；建案可选模板版本，规则仍固化为不可变快照，历史案件不受后续编辑影响；版本间提供只读 diff。
- 对方红线变更台账（竞品批次六）：上传对方返回的带修订 DOCX，确定性解析 `w:ins`/`w:del`/批注为逐条事实（条款/前后文本/作者/时间/定位/原文哈希），不能无损表达的结构（moves/格式修订等）显式入表为 `unparsed`；只记录文本变化事实，不构成法律意见。台账只追加，人工 disposition 带乐观锁。
- 后续批次：逐项人工决策、导出带版本/哈希/覆盖范围的核验单（进行中）。

**明确不做**：不输出「合法/违法/合规/无风险/可签」等法律结论；`needs_human`/`insufficient` 不算完成；没有证据就不给结论。设计动机与已知缺口以模块注释与批次 PR 描述为准。

---

## 快速开始

### 前置要求

Docker Desktop（推荐），或手动安装：Python 3.11+ · Node.js 18+ · MySQL 8 · Redis 7 · Elasticsearch 8 · Kafka · MinIO。

### 一键本地演示（推荐首次体验）

```powershell
# Windows
powershell -ExecutionPolicy Bypass -File scripts/demo-up.ps1
# Linux / macOS / WSL
./scripts/demo-up.sh
```

脚本会检查 Docker/WSL、启动 MySQL/Redis/ES/MinIO/Kafka、执行迁移、通过真实 API seed 演示组织/账号/合同案件、启动后端 8010 与前端 5180，并逐项检查 `/health`、DB/Redis/ES/MinIO、迁移 head、演示登录、知识库列表和一次流式问答。演示账号与本地密钥只写入 `.scratch/demo-local/demo.env`（不提交）。**演示栈固定使用 8010/5180，与上文标准开发的 8000/5173 是两套独立端口。** 端口、重置数据和常见故障见 **[DEMO.md](DEMO.md)**。

### 1. 克隆

```bash
git clone https://github.com/sijie-Z/DocMind-RAG.git
cd DocMind-RAG/backend
```

### 2. 配置

```bash
# 本地开发（应用在宿主机跑）
cp .env.example .env               # Windows: copy .env.example .env
# 只要用到 Docker（含仅启动基础设施），都需要 .env.docker：
cp .env.docker.example .env.docker
```

- 本地开发必填：`SECRET_KEY`、`JWT_SECRET_KEY`（生成：`python -c "import secrets; print(secrets.token_hex(32))"`）。
- `.env.docker` 的 compose 必填项（不提供默认密码，全部自行生成）：`MYSQL_ROOT_PASSWORD`、`MYSQL_PASSWORD`、`MINIO_ACCESS_KEY`、`MINIO_SECRET_KEY`、`GRAFANA_PASSWORD`。
- 后端启动必填 `SECRET_KEY`、`JWT_SECRET_KEY`，Chat 需要 `DEEPSEEK_API_KEY`；Embedding 默认走本机 Ollama（nomic-embed-text / 768 维，复用 Chat Key；**当前本地部署以 `.env` 覆盖为 qwen3-embedding:0.6b / 1024 维**），云端 Embedding 再配置 `EMBEDDING_API_KEY` / `EMBEDDING_API_URL`。
- Compose 的**全文件插值**先于服务选择：即使不选择 Grafana，`GRAFANA_PASSWORD` 仍为必填。

### 3. 启动基础设施

```bash
docker compose --env-file .env.docker up -d mysql redis elasticsearch minio kafka zookeeper
```

### 4. 启动后端（含迁移）

```bash
python -m venv venv && source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
alembic upgrade head                              # schema guard 会在版本落后时拒绝启动（issue #495）
python -m app --profile web                       # 统一入口：web | worker | headless | sdk | acp
```

`python -m app --profile web` 会在启动期比对 `alembic_version` 与迁移 head，落后时打印 `current=... head=...` 与修复命令并以退出码 2 结束，而不是带病提供 500（`SCHEMA_GUARD`，`AUTO_MIGRATE` 默认关闭）。`uvicorn app.main:app` / `python run.py` 保留为兼容入口。

### 5. 启动前端

```bash
cd ../frontend && npm install && npm run dev      # http://localhost:5173
```

### 访问

| 地址 | 说明 |
|------|------|
| http://localhost:5173 | 前端界面 |
| http://localhost:8000/docs | Swagger API 文档 |
| http://localhost:8000/health | 健康检查（诊断视图） |
| http://localhost:8000/readyz | 就绪探针（DB/Redis/ES 依赖健康） |
| http://localhost:8000/metrics | Prometheus 指标 |

演示账号：`guest`（随机生成，首次创建时打印一次，或 `DEMO_PASSWORD` 指定，`ENABLE_DEMO_ACCOUNT=true` 时启用）；`admin` 通过 `reset_admin.py`（`ADMIN_PASSWORD`）创建。

---

## 目录结构

```
DocMind/
├── backend/
│   ├── app/
│   │   ├── main.py                  # FastAPI 兼容入口（组装在 bootstrap.py）
│   │   ├── agent/                   # PER Agent：loop / planner / executor / reflector
│   │   │   ├── events.py            #   SSE 事件类型（25 种）
│   │   │   ├── core_tools.py        #   基础工具（11 个）
│   │   │   └── tools/               #   扩展工具（22 个；合计 33 个内置工具）
│   │   ├── rag/                     # 检索管线：retriever / reranker / pipeline / cache
│   │   ├── api/v1/
│   │   │   ├── router.py            # 主路由（注册 45 个模块）
│   │   │   └── endpoints/           # 端点实现（45 个文件）
│   │   ├── services/                # 业务服务层（82 个服务）
│   │   ├── models/                  # ORM 模型（46 个模型文件）│   │   ├── core/                    # 配置 / DB / Redis / ES / MinIO / Kafka / JWT
│   │   └── worker/                  # Kafka 消费者（解析 → 分块 → 嵌入 → 索引）
│   ├── tests/                       # 后端测试（单测 + API + 集成）
│   ├── alembic/                     # 数据库迁移
│   ├── benchmark/                   # 评测框架（eval gate）
│   └── docker-compose.yml           # 基础设施与全量编排
├── frontend/
│   └── src/
│       ├── views/                   # 页面（28 个页面模块，58 条路由记录 / 53 条具名路由）
│       ├── components/ · api/ · stores/ · router/ · composables/ · locales/
└── docs/                            # 架构页 / 使用手册 / 决策记录 / 指标口径
```

### 🌐 API 层 (`backend/app/api/v1/`)

45 个端点模块，统一 `/api/v1` 前缀：
| 模块 | 路由前缀 | 说明 |
|------|----------|------|
| 认证 | `/auth` | 注册、登录、刷新 Token、密码重置、登出 |
| 用户管理 | `/users` | 用户 CRUD、个人资料、头像、会话管理、审计日志（个人 API Key 端点已弃用） |
| API Key | `/api-keys` | `dm_` API Key 创建/列表/吊销（bcrypt 哈希、scope；issue #480） |
| 文件管理 | `/files` | 上传/下载/删除，MinIO 存储，分块上传 |
| 文档管理 | `/documents` | 文档解析、向量化、知识库索引、状态追踪、分块分页浏览、人工修正与分块级启停 |
| 聊天 | `/chat` | 会话 CRUD、SSE 流式问答、严格模式、调试端点、OpenAI 兼容 `/chat/completions` |
| 知识库 | `/knowledge` | 知识库文档检索、统计、设置、检索评测用例/运行历史（bad case 捕获） |
| 知识库管理 | `/knowledge-bases` | 多知识库实体 CRUD（组织隔离） |
| 数据源 | `/knowledge-sources` | URL/Sitemap/GitHub/Notion/S3 连接器：数据源 CRUD、立即同步、失败项重试（`/retry-failed`）、定时增量抓取；`url` 源逐条抓取，`sitemap` 源每次同步先发现全站页面再增量抓取，`github` 源按仓库+分支递归发现 Markdown/文本文件并按 blob SHA 增量抓取，`notion` 源从根页面 BFS 发现页面树并按 `last_edited_time` 增量抓取，`s3` 源从 bucket + 前缀发现文本对象与 PDF/DOCX/XLSX/PPTX 并按对象 ETag 增量抓取；每次**实际持有同步锁**的运行（含跳过/中断）留一条只读运行历史 `/runs`，claim 前即返回的 locked/in_progress 不记录（批次二十/二十三/二十四/二十八/二十九/三十，`CONNECTOR_ENABLED` 门控） |
| Rubric 评测 | `/eval` | 回答级 rubric 评分表（加权 yes/no + NEUTRAL/STRICT/LENIENT 重映射）、不可变版本与只读 diff、judge/fake 运行与 judge 人工金标校准（一致率 + 混淆矩阵）；评的是**答案**，与 `/knowledge/eval` 的检索 recall@k 不同口径 |
| 答案质量评测 | `/eval/answer-quality` | 固定维度连续分评委运行的不可变历史快照与趋势；与 rubric（用户评分表）和检索 recall@k 是三套判定对象 |
| 通用评测平台 | `/evaluation` | 可复用数据集（组织/个人作用域、CSV/JSON 导入导出、从 golden/badcase/在线样本加入、秘密扫描）、人工标注队列（分页认领、并发不重复、完成/跳过）、在线采样（比例/条件/每日上限/保留期、PII/密钥脱敏）、A/B 实验（双配置、指标/成本/延迟、失败隔离、预算 429、描述统计不做显著性承诺，批次七十三） |
| 多 Agent 编排 | `/organizations/{org}/agent-team-templates`、`/organizations/{org}/agent-runs/{task_id}/subagents` | 角色定义（name/instructions/allowed_tools/model/context_mode，工具白名单只减不增）、依赖 DAG（无环、深度 ≤4、扇出 ≤8、就绪节点并行、依赖等待）、持久子任务（迁移 084；completed 恢复复用、不重复副作用；running 崩溃重跑）、isolated/summary/shared（只读）上下文、子代理独立 trace/tokens/cost/latency 与父 run 聚合、共享 token 预算 429、父取消传播/子失败 continue·fail 策略、团队模板 CRUD（批次七十四） |
| 合同核验 | `/reviews` | 核验案件/核验项/证据快照 + 确定性抽取与 V1/V2 对齐 + 逐项决策与核验单导出（原文证据 + 版本哈希）；组织级模板库（不可变版本 + 只读 diff）；对方红线事实台账（DOCX 修订/批注解析、显式 unparsed、append-only、乐观锁 disposition） |
| 会话工作区 | `/workspaces` | 会话内虚拟相对路径文件列表/写入/上传/认证下载/重命名/删除 + 会话/组织用量；路径 confine、配额、TTL；跨租户/用户/会话 404（批次五十八） |
| Agent 工件 | `/artifacts` | 工件列举/详情/内容流（内容寻址 sha256、版本链、组织+用户隔离）；创建/查询/撤销只读分享链接（绑定具体版本、owner-only，token 只存摘要）；HTML/SVG 内容响应带 CSP sandbox，仅允许在无同源沙箱中渲染 |
| 公开工件 | `/public` | 工件只读分享的公开面（凭 token 免登录）：元数据与正文；字段白名单不含内部标识；撤销/过期/开关关闭一律 404，带限流与安全响应头 |
| 公开知识库（管理） | `/kb-publications` | 组织管理员发布/轮换/撤销知识库只读链接与显式文档白名单（token 只存摘要、一次性展示；组织删除保护）；使用情况按 UTC 日聚合、仅保留 90 天、无个人数据（批次四十六） |
| 公开知识库（公开检索） | `/public` | 知识库公开面 `/kb/{token}`（与公开工件共用前缀）：匿名凭 token 的只读检索，只查显式白名单文档，返回 title/snippet/score + 统一引用 DTO（document_id/version/chunk/page/条款/字符范围/quote/hash/stale）；不含文件路径、组织、上传者或知识库 id；撤销/过期/开关关闭一律 404，带限流；成功元数据读取计一次访问（iframe/嵌入同口径） |
| 组织管理 | `/organizations` | 组织 CRUD、成员管理、角色分配；组织级审批收件箱（列表/计数/详情/决定，审批监督者/管理员，跨组织 404，批次五十六）；公开知识库访问/聊天聚合分析 `GET /{org_id}/publications/{publication_id}/analytics`（组织管理员 + `VIEW_ORGANIZATION`，跨组织 404，days clamp 1–90）；组织级 Agent Run Trace/成本 `GET /{org_id}/agent-runs[/{task_id}/trace][/export]`（分页 ≤50，CSV ≤10k 行，跨组织 404，不含 query/回答/prompt） |
| 组织设置 | `/organizations` | 组织级设置读写与审计（与组织管理共用前缀） |
| 组织技能 | `/org-skills` | 评审门控的组织技能库：手工创作/克隆版本/提议 / 审核 / 启用 / 回滚 / 归档；技能包导入导出（只落 pending）、有效目录优先级、脚本试运行（Docker 沙箱，默认关闭） |
| 个人技能草稿 | `/skill-drafts` | 作者私有草稿：创建/编辑/提交组织评审；跨用户/跨组织 404；API Key 403（批次六十） |
| 系统监控 | `/monitoring` | 性能指标、健康检查、告警、RAG 质量评估 |
| 通知 | `/notifications` | 通知 CRUD、已读标记、WebSocket 推送 |
| 提示词 | `/prompts` | 提示词模板 CRUD + 版本控制 |
| 提示词实验 | `/prompt-playground` | Prompt Playground：数据集快照 / 2–5 变体 / 后台运行 / 评分对比 / 提升新版本 |
| Token 用量 | `/token-usage` | 使用追踪 + 报告 |
| 操作手册 | `/manuals` | 系统手册管理 |
| 工作流 | `/workflows` | 工作流 CRUD、执行、调试、节点定义 |
| 工作流触发器 | `/workflows/{id}/triggers` | cron 定时 / 签名 Webhook 触发器 CRUD、启停、轮换、测试触发、运行历史 |
| 工作流 Webhook 入站 | `/workflow-hooks` | 公开 Webhook 入口（token 定位 + HMAC 验签 + 防重放） |
| 定时任务 | `/scheduled-tasks` | 定时任务 CRUD、暂停/恢复与手动触发 |
| LLM 配置（已弃用） | `/llm-config` | 工作流全局配置入口已移除；端点标 deprecated，待统一 Provider 层落地后删除 |
| 技能库 | `/curated-skills` | 技能发现与管理 |
| Agent 记忆 | `/memory` | 短期/长期/工作/反思记忆 CRUD、语义搜索 |
| 智能 Agent | `/agent` | PER Agent 对话（SSE 流式）、工具调用、配置 |
| 会话分叉 | `/sessions` | 会话 fork / seed / 谱系（issue #476） |
| 持久终端 | `/terminal` | 容器持久 PTY：会话 CRUD、一次性 WS 票据、WebSocket 桥（issue #477） |
| Agent 命令 | `/commands` | 服务端命令清单与无模型轮次执行（/help、/status、/export、/tools） |
| MCP 工具 | `/mcp` | 出站 MCP 服务器状态（管理员只读）与入站只读 Server `/mcp/server` |
| JSON-RPC | `/rpc` | HTTP JSON-RPC 2.0（API Key + `rpc` scope；`RPC_HTTP_ENABLED` 门控） |
| 用户设置 | `/user` | 个人 UI 偏好 |
| IM 网关 | `/im` | 飞书/钉钉/Slack 入站验签/解密、组织级渠道与绑定映射、最终回复 outbox、Slack 审批交互回调（批次五十七；`IM_GATEWAY_ENABLED` 门控） |
| Webhook 规则 | `/webhooks` | 入站 Webhook 规则管理、HMAC 验签投递与 outbox 处理（issue #478） |
| 示例数据 | `/demo` | 演示文档与数据填充 |

**出站 Webhook（批次四十 / 四十四）**：组织设置中可配置
`connector.sync_failed`、`document.processing_failed` 出站端点（多选），失败
终态后异步签名投递。请求头
`X-DocMind-Timestamp` + `X-DocMind-Signature: sha256=<hex(HMAC-SHA256(secret, timestamp + "." + body))>`；
secret 32 字节、只在创建/轮换响应返回一次，落库为 Fernet 密文（复用
`WEBHOOK_ENCRYPTION_KEY`）。URL 走与连接器一致的 SSRF 防护（仅 http/https、
拒绝 userinfo、DNS 全解析拒绝私网/环回/链路本地/元数据、连接固定到已校验 IP、
不跟随重定向、TLS 校验、连接 5s/总 10s、响应最多读 1 KiB）。投递在后台 worker
进行：2xx 成功，429/5xx/网络错误按 1m/5m 退避，3 次后终止；其它 4xx/3xx 立即
终止；禁用的端点不投递。`OUTBOUND_WEBHOOKS_ENABLED` 默认关闭（关闭时管理 API
404、poll 不启动）。

文档处理失败事件（批次四十四）：worker 在文档**首次真正**进入终态 FAILED 时为
启用且订阅 `document.processing_failed` 的端点入队一次；成功、中间态、run 前
文档已是 FAILED 的重复终态处理（consumer 重投/重试）以及保留旧版 INDEXED 的
重建失败都不入队。保留旧版 INDEXED 的失败不占用该通知，之后同一文档真正的
FAILED 转换仍会入队一次。payload 仅含 `event`/`occurred_at`/`organization_id`/
`document{id,filename,file_type}`/`error_code`/`job_id`（文件名 ≤255），绝不含
正文、文件路径、MinIO URL 或异常原文；入队失败（含出站侧读取失败）只记日志，
不影响文档/任务状态。

**投递历史与手动补发（批次四十二）**：组织管理员可在端点行展开「投递记录」，
查看最近投递的时间、事件、状态、尝试次数、响应码与脱敏错误摘要。
`GET /organizations/{org}/outbound-webhooks/{endpoint_id}/deliveries` 默认返回
20 条（上限 50，支持 `status` 闭集过滤），按 `created_at` 倒序；响应绝不含
payload、secret 或目标 URL。对 `failed`/`terminal` 的投递可调用
`POST .../deliveries/{delivery_id}/redeliver`：克隆原事件 payload 新建一条
`pending`（attempts=0、立即到点），**原记录保持不变**（审计事实）；`pending`/
`succeeded` 返回 409。终态投递默认保留 30 天
（`OUTBOUND_WEBHOOK_RETENTION_DAYS`，worker 每轮有界清理至多 100 行）。

**连接器测试边界**：URL/Sitemap/GitHub/Notion/S3 连接器的自动化测试用 fake
uploader/processor、fake 响应与注入客户端、SQLite/MySQL 行验证同步链路。CI 的
integration job 自批次三十三起提供**真实 MinIO 与 Kafka 服务**：MinIO 存储
put/get/stat/presign/remove 往返、S3 连接器真实同步（首次/ETag 未变不重下/单对象
变化只重抓/删除标记 `not_in_s3` 且保留文档）与 Kafka producer→consumer 往返均为
真实 E2E（`RUN_INTEGRATION=1` 且服务可达；CI 的 `REQUIRE_MINIO_KAFKA=1` 哨兵确保
不会静默 skip）。批次三十五把 **Kafka → worker → ES 文档处理链**也纳入真实 E2E：
生产消息 → 真实 consumer/`run_consume_loop` → 真实 `DocumentProcessor` → MinIO
下载/解析/分块 → 真实 ES 索引 → 文档 INDEXED/job SUCCESS（嵌入用确定性本地替身，
记录调用与维度）。**仍未 E2E**：外部 embedding 供应商调用（CI 无凭据，始终替身）、
MinIO 多部件上传/大文件/权限策略；这些仍由单元/接口测试替身覆盖。

**Sitemap 连接器已知边界**：仅支持 `urlset` / `sitemapindex`（命名空间不敏感；
index 嵌套深度 ≤2、单次文件数 ≤`CONNECTOR_SITEMAP_MAX_FILES`、页面数
≤`CONNECTOR_SITEMAP_MAX_PAGES`、单文件 XML 元素数
≤`CONNECTOR_SITEMAP_MAX_ELEMENTS`（默认 50000，按字节预扫描，元素放大在建树前
拒绝）；**支持 `.xml.gz`（gzip）**：入口与 sitemap index 子文件均可压缩，URL 以
`.gz` 结尾，或 Content-Type 为 `application/gzip`/`application/x-gzip`/
`application/octet-stream` 且响应体带 gzip magic 时解压；压缩后（wire）字节仍受
`CONNECTOR_SITEMAP_MAX_BYTES`（默认 10MB）约束，**超限为既有 `too_large`**；
解压后字节受 `CONNECTOR_SITEMAP_MAX_DECOMPRESSED_BYTES`（默认 20MB）约束，
**超限为 `sitemap_too_large`**；损坏/截断 gzip 为 `sitemap_gzip_invalid`；无
gzip magic 的 octet-stream 仍按 `content_type` 拒绝。解压结果与普通 XML 走同一套
DOCTYPE/ENTITY/元素/页数/文件数上限。仅支持 gzip——brotli/zstd、zip 多文件与
嵌套 index >2 不支持；只接受单个 gzip member（尾随零填充容忍，串联 member/
非零尾随数据按 `sitemap_gzip_invalid` 拒绝）；HTTP `Content-Encoding` 的透明
解码仍由 HTTP 客户端负责，本支持针对 sitemap 文件本身的 gzip 压缩。发现失败
（抓取/解析/为空/超上限）一律不改动既有条目；只有完全成功的发现才会把不在发现
集中的条目标记为 `not_found` + `not_in_sitemap`，且**保留已生成的文档与增量游标**
（文档删除需用户显式操作，URL 回归后可继续增量）。

**GitHub 仓库连接器（批次二十八）**：`source_type=github` 按 `owner/name` + 分支
（默认 `main`）递归发现 `.md/.mdx/.markdown/.txt/.rst` 文件，可选用最多 50 条路径
前缀过滤；单次发现文件数受 `CONNECTOR_GITHUB_MAX_FILES`（默认 100）限制，未配置
PAT 时受 `CONNECTOR_GITHUB_MAX_FILES_UNAUTH`（默认 20；未认证 API 限流 60/h）限制，
超限整次发现失败（`github_too_many_files`），绝不静默截断。GitHub API 主机固定为
`https://api.github.com`（不接受用户配置，无 SSRF 面）。增量按 blob SHA：未变化不
下载；变化/新文件走既有文档处理链路；路径移除标记 `not_found` + `not_in_github`
并保留已生成文档与增量游标。发现失败（认证/限流/网络/空仓库/超限）不改动任何
条目。私有仓库 PAT 使用 `WEBHOOK_ENCRYPTION_KEY`（Fernet）加密入库；未配置密钥时
拒绝保存令牌（422），公开仓库无需令牌；API 响应只暴露 `has_github_token`，令牌
明文与密文绝不出现在日志/审计/响应中。**令牌轮换/清除只影响后续请求的认证，不会
清空增量游标、也不会强制重新抓取**（内容未变仍按 blob SHA 跳过）；只有
repo/branch/paths 变更会清空受影响条目的游标并强制重抓。发现期间令牌被并发
轮换/清除时按 `source_changed` 放弃本轮（不裁剪任何条目）。不支持 GitHub
Webhook/实时同步、Issues/PR/Wiki、子模块与二进制/OCR。

**Notion 页面连接器（批次二十九）**：`source_type=notion` 从一个或多个根页面 ID
（32 位十六进制或标准 UUID，1–20 个）出发，经 `child_page` 块 BFS 递归发现子页面：
页面总数 ≤ `CONNECTOR_NOTION_MAX_PAGES`（默认 100）、子页面深度 ≤
`CONNECTOR_NOTION_MAX_DEPTH`（默认 4，根页面为第 0 层）、单页面块数 ≤
`CONNECTOR_NOTION_MAX_BLOCKS_PER_PAGE`（默认 2000）；子页面可能藏在
toggle/column_list/column/synced_block/template/callout 等容器块内，发现会穿透
容器收集任意深度的 `child_page`，容器嵌套深度 ≤
`CONNECTOR_NOTION_MAX_BLOCK_DEPTH`（默认 10）。任一上限被突破（以及认证/
未找到/限流/空页面树）都让**整次发现失败**（`notion_too_many_pages` /
`notion_too_many_blocks` / `notion_empty` 等），绝不静默截断，也不插入/裁剪 item。
Notion API 主机固定为 `https://api.notion.com`（不接受用户配置，无 SSRF 面）。
增量按 `last_edited_time`：未变化不下载；变化/新页面把块递归展平为有界纯文本
（≤ `CONNECTOR_NOTION_MAX_TEXT_BYTES`，默认 2 MB）后走既有文档处理链路；页面移除
标记 `not_found` + `not_in_notion` 并保留已生成文档与增量游标。Integration token
使用 `WEBHOOK_ENCRYPTION_KEY`（Fernet）加密入库；未配置密钥时拒绝保存（422），
响应只暴露 `has_notion_token`，明文与密文绝不出现在日志/审计/响应中。**令牌轮换/
清除只影响后续请求认证，不清空增量游标；只有根页面集合（page_ids）变化才会清空
受影响条目的游标并强制重抓。** 发现期间 page_ids/token 被并发改写时按
`source_changed` 放弃本轮（不裁剪任何条目）。不支持 OAuth、Notion 数据库查询/
属性映射、评论/附件下载、实时 Webhook 与跨 workspace。

**S3 / MinIO 对象存储连接器（批次三十）**：`source_type=s3` 从 `s3_endpoint` +
`s3_bucket` + 可选 `s3_prefix`（≤500，不能以 `/` 开头）列出对象（ListObjectsV2
递归分页），只导入 `.md/.markdown/.txt/.html/.htm/.rst/.csv/.json` 文本对象与
`.pdf/.docx/.xlsx/.pptx` 二进制文档并跳过目录占位键；单次发现对象数 ≤ `CONNECTOR_S3_MAX_FILES`
（默认 500），超过即整次发现
失败（`s3_too_many_files`），绝不静默截断；空结果 `s3_empty`。endpoint 由用户/
管理员提供，保存与每次同步都会做 SSRF 校验：仅 http/https、无
userinfo/query/fragment/路径；环回、链路本地与云元数据地址
（`169.254.169.254`、`fd00:ec2::254`、`fe80::/10`）**始终**拒绝；私网/ULA endpoint
仅在 `CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS=true`（默认 false，MinIO 内网部署需开启）
时允许，DNS 解析后的每个地址都会校验，并从**已校验地址集合**中固定一个 IP 作为
TCP 连接目标（HTTP Host 头与 HTTPS SNI 仍使用原主机名，连接阶段不再做第二次 DNS
解析，杜绝 DNS-rebinding 改写连接；集合为空/目标不在集合内一律 fail closed），HTTP
层禁用重定向跟随。ListObjects/错误 XML 等元数据响应体（含 minio 预载/缓存）统一受
`CONNECTOR_S3_MAX_RESPONSE_BYTES`（默认 4 MB，按线上字节计）约束，超限
`s3_response_too_large`；对象正文 GET 200 的响应体上限放宽到
`max(响应上限, CONNECTOR_S3_MAX_BINARY_BYTES)`，再由抓取层按对象类型判大小。
二进制对象读取超限统一报 `s3_file_too_large`（即使先触发的是 HTTP 有界 reader 的
`s3_response_too_large`）。
**非 identity 的 Content-Encoding（gzip/br 等）在读取正文前
直接拒绝**（`s3_error`）并关闭 urllib3 解压，防止 <4MB 的压缩炸弹展开成 GB。增量按
对象 ETag：未变化不下载；变化/新对象
读取正文（单对象 ≤ `CONNECTOR_S3_MAX_FILE_BYTES`，默认 2 MB；HTML 走现有正文抽取，
其它按 UTF-8 解码，失败 `s3_decode`）后走既有文档处理链路；`.pdf`/`.docx`/`.xlsx`/`.pptx`
读取**原始字节**（单对象 ≤ `CONNECTOR_S3_MAX_BINARY_BYTES`，默认 20 MB，超限
`s3_file_too_large`、空对象 `s3_empty_content`，绝不当文本解码），以
`connector/{org}/{sha256}{ext}` 原样上传，Document 标记 PDF/WORD/EXCEL/PPT 与真实 MIME
（`application/pdf` / docx / xlsx / pptx MIME）、`content_length=0`，并照常创建
`trigger_type=connector` 的处理任务交给现有解析管线（解析质量取决于现有 parser）。
对象移除标记
`not_found` + `not_in_s3` 并保留已生成文档与增量游标。access key/secret key 使用
`WEBHOOK_ENCRYPTION_KEY`（Fernet）加密入库；未配置密钥时拒绝保存（422），响应只
暴露 `has_s3_credentials`，明文与密文绝不出现在日志/审计/响应中。endpoint/bucket/
prefix/凭据变更会清空受影响条目的游标并强制重抓；发现/抓取期间这些配置被并发改写时
按 `source_changed` 放弃本轮（不裁剪任何条目、不落旧游标）。secret key 逐字符保留
（不 strip）。不支持 .doc/.xls 旧版二进制、PPTX 图片/媒体与演讲者备注、XLSX 公式求值、
图片 OCR（S3 路径）等其它二进制格式、S3 事件通知/队列、跨账号 AssumeRole 与
对象删除传播。

**失败项一键重试（批次三十八）**：`POST /knowledge-sources/{id}/retry-failed`
只把 `status=error` 的条目重置为 `active` 并清零 `retry_count`/`error`（单次最多
重置 500 项，重复调用可分批消化），`active`/`not_found` 条目以及
`document_id`、ETag、Last-Modified、`content_sha256` 等增量游标保持不变——下一轮
同步仍按既有游标增量抓取，不会强制全量重下。服务端先提交重置，再复用 run-now
的 `queue_manual_sync` 排队手动同步；若数据源已暂停、创建者停用或已有同步进行
中，重置仍保留，响应以 `{reset_count, queued:false}` 如实表达未排队（只有真正
排队成功才返回 `queued:true`），不会把排队失败谎报成已触发同步。0 个失败项时
安全 no-op（不排队、不写审计）。审计事件 `connector_failed_items_retry` 只含
组织、数据源、操作者与重置数量，不含 URL、错误文本或正文；门控/编辑权限/跨组织
404 与 run-now 完全一致（`CONNECTOR_ENABLED=false` 时 404，组织管理员 +
`knowledge:write` + `MANAGE_KNOWLEDGE_BASE`）。

**连接器健康概览（批次三十九）**：`GET
/organizations/{org_id}/operations/connectors/overview` 为运营面板提供组织级
只读聚合（与数据源家族同门控：`CONNECTOR_ENABLED=false` 时 404，API Key 需
`knowledge:read`；组织管理员/平台管理员，`VIEW_ORGANIZATION` + 组织隔离；跨组织
非成员统一 404，不泄露组织存在性）。`totals` 返回 `sources` / `enabled` /
`failing`（`last_status=failed` **或**仍有 `error` item 的源）/ `error_items` /
`running`（`last_status=running`，claim 时原子写入）/ `due_soon`
（`next_sync_at <= now+1h`，含已过期）；`sources` 每项只含
id/name/source_type/enabled/last_status/last_error（截断 ≤200 字符）/
last_synced_at/next_sync_at/item_count/error_count/running，最多 100 条（失败
优先、最近同步在前；超出 `truncated=true`，totals 仍覆盖全组织）。响应不含
URL/token/secret/知识库 id；端点只读，不触发同步。**知识库数据源页
（`/knowledge/sources`）顶部**对该页管理员展示「连接器健康」卡片（该页无 admin
路由门禁，组织管理员可实际到达）：totals、失败源列表（错误 tooltip/错误数/最近
同步），并对 `error_count>0` 的源复用批次三十八「重试失败项」，成功后回读概览；
组织切换时清空旧组织数据，加载失败显示错误态而不是旧源列表。

**同步运行历史已知边界**：每源只保留最近
`CONNECTOR_SYNC_RUN_RETENTION`（默认 50）条运行记录；超出部分按
`(started_at, id)` 排序后删除最旧行；运行记录
是排障快照（状态/计数/首个错误码），**不是审计替代品**——审计日志仍独立记录
create/update/delete/run-now 与每次同步结果。`error_summary` 只包含有界的错误码
集合，不含 URL、查询串或正文；崩溃/被抢占遗留的 `running` 行会在下一次运行
开始时标记为 `failed/interrupted`。

**同步失败告警（批次二十七）**：一次同步运行终态为 `failed`（含 sitemap 发现
失败、全部页面失败与未预期异常收尾）时，若该数据源 `alert_on_failure=true`
（默认开），系统向组织 owner 与当前 active 的 `OrgAdmin` 发站内通知（去重、
排除 inactive、按用户 id 排序取前 `CONNECTOR_ALERT_MAX_RECIPIENTS`，默认 20）。
`success` / `partial` / `skipped` 不告警。同一数据源两次告警至少间隔
`CONNECTOR_ALERT_COOLDOWN_MINUTES`（默认 60）：发送前用条件 UPDATE 抢占
`last_alert_at`，并发/重复 finalize 只告警一次。通知与审计
（`connector_alert`）只含有界的源类型、错误码与收件人数，不含 URL、正文、
邮箱或令牌；告警失败绝不影响同步结果与运行记录。开关可在数据源表单中按源关闭。

**OpenAI 兼容入口**：`POST /api/v1/chat/completions`。OpenAI Python / JS SDK 把
`base_url` 设为 `http://localhost:8000/api/v1` 即可接入；认证使用
`Authorization: Bearer dm_...`（需 `chat:write` scope）。`model` 仅支持
`docmind`（组织可见全部知识库）与 `docmind:<knowledge_base_id>`（指定知识库；
跨组织/不存在统一 404）；其它模型 400 `MODEL_NOT_SUPPORTED`。支持非流式与
SSE 流式（标准 `chat.completion.chunk` + `[DONE]`）；引用作为非破坏性扩展返回
（非流式 `choices[0].message.docmind_citations`，流式最终 chunk 的
`docmind_citations`），仅含公开 id / 标题 / 分数。

**v1 口径说明**：`temperature` / `max_tokens` 会被接受（不触发 422），但当前
**不改变**实际生成参数（仍使用服务端默认值）；`finish_reason` 恒为 `stop`；
`usage` 是服务端按输入/输出文本长度估算的 token 数，不是上游模型返回值。

**入站 MCP Server（只读知识库，批次十六 / 三十一 / 四十一 / 四十三）**：`/api/v1/mcp/server`
（Streamable HTTP，stateless + JSON response）。默认关闭
（`MCP_SERVER_ENABLED=false` 时一律 404）。只接受
`Authorization: Bearer dm_...`（要求 `knowledge:read` scope，且 organization
只取 key 绑定组织；JWT 与 org-unbound key 均拒绝）。提供六个只读工具：
`search_knowledge_base`、`get_document`、`list_knowledge_bases`、
`list_documents`、`get_document_metadata`、`ask_knowledge_base`。检索必传 `viewer_user_id`
（私有文档不进结果）；文档读取、文档元数据与列表均按绑定组织 + viewer ACL
收敛，跨组织/私有不可见统一返回同一条 not-found 文案（列表返回空页且与
不存在的 kb_id 同形），列表绝不返回正文；`list_knowledge_bases` 的
`document_count` 只统计同一 viewer 可见的文档；`top_k` / `max_chars` /
分页大小与搜索长度有服务端上限。每 key 进程内固定窗口限流（429 +
`Retry-After`），审计只记 tool/org/结果数/latency/outcome（无查询词、文件名、
正文或原始 key）。`ask_knowledge_base` 在组织 + viewer ACL 内检索并生成带引用
的单轮答案（复用 OpenAI 兼容链路的检索、掩码与运行时策略，不新造 RAG）：
`query` 去空白后 1..2000 字符；可选 `knowledge_base_id`（跨组织/不存在统一
`Knowledge base not found`）；`top_k` 默认 8，与 `MCP_SERVER_MAX_TOP_K` 及组织
运行时策略取较小值；`max_answer_chars` 默认 4000，超出服务端上限截断并标记
`truncated`。调用前强制组织月度 token 配额（超限时在任何检索/LLM 之前返回安全
错误）；无检索结果返回 `no_context=true` 且不调用 LLM。成功调用以及失败但已
产生 token 的调用都以 `source=mcp` / `feature=mcp_ask` 记用量，并写审计事件
`mcp_ask_knowledge_base`（不含查询词、答案正文或密钥）；引用按文档去重、最多
10 条，字段为 `cite_id` / `document_id` / `title` / `score`。同一组织 + viewer
ACL 边界下还提供只读 **MCP Resources**：`resources/list` 返回当前 API key 用户
可见、按 `updated_at` 倒序的最近 100 个文档（`uri=docmind://documents/{id}`，
`name` 为文件名，`mimeType` 固定 `text/plain`（读取返回解析文本而非源文件），
源文件 MIME 在 `_meta.sourceMimeType`，`description` 含源类型/大小/更新时间，
`_meta.readOnlyHint=true`），不返回正文、存储路径或跨组织/他人私有文档；
`resources/read` 只接受 `docmind://documents/{id}`，复用 `get_document` 的有界
读取（默认 `MCP_SERVER_MAX_CHARS`，截断时文本尾部追加 `[truncated]`，contents
`_meta.preview_chars` 是预览文本长度、`_meta.sourceMimeType` 是源文件类型），
跨组织/私有不可见/不存在统一返回 `Document not found`，其它 URI scheme/路径
返回固定 `Unsupported resource URI`（-32602）；列表查询/投影或正文读取故障
返回固定 -32603 安全文案（不含 DSN、MinIO 路径或异常文本）；每次读取写
`mcp_resource_read` 审计（document_id/字符数/outcome，无正文或密钥）。
Claude Desktop /
Cursor 等 MCP 客户端把该 URL 配成 Streamable HTTP server 即可接入。多副本部署
时各副本独立计数，跨副本一致性留后续。

Swagger 文档：`http://localhost:8000/docs`（OpenAPI：`/api/v1/openapi.json`）。

---

## 设计取舍（面试最常问的五个问题）

1. **为什么是 PER，而不是单轮 ReAct？** 企业任务需要「先规划、可回放、能解释」。Planner 产出可审阅的步骤 DAG，Executor 依赖感知并行执行，Reflector 在结束前自检；每次运行都有 RunReport 与回放快照——出问题能复盘，而不是只剩一段聊天记录。
2. **为什么把 `original_text` 和检索增强文本分开？** 检索要的是召回率，引用要的是可核验。长文档会拼接摘要增强文本（E）参与评分，但证据出口只放解析原文（O），并用 `text_provenance` 标记来源；默认 `strict` 下 legacy 文档显式 409 `SOURCE_ORIGINAL_UNAVAILABLE`，`compat` 仅作显式迁移开关且仍标 `legacy_unverified`，绝不把增强文本伪装成原文。chunk id 由 `document_id + document_version + chunk_index + 规范化文本` 确定性生成；引用固化 `quote_sha256` / `chunk_sha256` / 文档版本，重建后内容或版本变化显示「原文已更新」（stale），不静默指向新文本。
3. **为什么「不能核验」是一个状态，而不是一个异常？** 合同核验里「文档缺版本身份/是 legacy/跨版本族」都是业务事实，必须让用户看到原因码（`side:reason`）并阻止流程继续；异常只留给真正的程序错误。`blocked` 案件不能选择证据、不能完成，更不会被导出成「已核验」。
4. **为什么评测门禁要进 CI？** 检索/生成质量的退化是静默的。把 80 条 golden set 的七项指标做成零容差门禁，任何下跌直接红；基线更新必须走显式 PR——把「质量不可静默回退」变成流程约束，而不是人的自觉。
5. **为什么合同核验先做规则 + 人工，而不是 LLM 抽取？** 先建立可判定的 gold 与证据链：规则只输出「期限值/单位、起算事件、条件、例外」这类可逐字段比对的文本事实，无法确定就标 `ambiguous`/`not_found`；人工逐项决策并留痕。等 golden 稳定后，再考虑用模型增强，而不是让模型直接产出不可复核的结论。

**Hooks 扩展点**（默认关闭）：进程内事件总线，`waterfall`（可改写/短路）与 `serial`（顺序观察）两种语义，`tools/pre_execute` 的 `ask` 复用 HITL 审批门且不可绕过；语义与边界见 [`docs/decisions/ADR-004-hooks.md`](docs/decisions/ADR-004-hooks.md)。更多决策记录见 [`docs/decisions/`](docs/decisions/)。

---

## 配置说明

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `DEEPSEEK_API_KEY` | LLM API Key | 必填 |
| `DEEPSEEK_API_URL` | LLM API 地址 | `https://api.deepseek.com` |
| `EMBEDDING_API_KEY` | Embedding API Key | 留空时复用 `DEEPSEEK_API_KEY` |
| `EMBEDDING_API_URL` | Embedding API 地址 | 本机 Ollama |
| `DATABASE_URL` | MySQL 连接串 | 部署时必填 |
| `VECTOR_DIMENSION` | 向量维度 | `768` |
| `SCHEMA_GUARD` / `AUTO_MIGRATE` | 启动期 schema 校验 / 兜底迁移 | `true` / `false` |
| `ENABLE_TRACING` | OpenTelemetry 开关 | `false` |
| `ENABLE_DEMO_ACCOUNT` | 启用演示账号 | `false` |
| `ENABLE_WORKFLOW_CODE_NODES` | 允许工作流代码节点（安全风险，默认关闭） | `false` |
| `LLM_FAILOVER_ENABLED` | LLM 自动故障切换（401/403/429/5xx/不可达/建流前超时按链切换） | `false` |
| `LLM_FAILOVER_CHAIN` | 备用 provider JSON 数组（`name/base_url/api_key/model[/timeout_seconds]`），密钥只放环境变量 | 空 |
| `LLM_FAILOVER_COOLDOWN_SECONDS` | 备用 provider 失败后的熔断冷却（秒，按 provider 隔离） | `60` |

LLM 自动故障切换默认关闭，关闭时调用路径与修前一致。开启后，查询改写、重排 LLM 兜底、流式生成共用的 `create_chat_completion` 会在主模型认证/权限/限流/5xx/连接不可达/建流前超时时按 `LLM_FAILOVER_CHAIN` 顺序切换；400/422 等调用方错误不切换。全链失败返回只含类别（不含密钥/上游正文）的聚合错误。**流式限制**：只有建流前的失败可切换，已开始输出后的中断不会迁移到其它 provider。配置非法或空数组时告警并保持关闭；`LLM_FAILOVER_CHAIN` 在 `--dump-config` 中整体打码。

完整配置见 `backend/.env.example` 与 `backend/.env.docker.example`；模型/向量维度默认值以 `backend/app/core/config/ai.py` 为真源（CPU/8G/16G 显存自动档位，显式配置优先）。

### 持久化 Agent Runtime（批次四十八，可选）

默认 `AGENT_RUNTIME_MODE=inline`：PER loop 仍在 SSE 请求内联执行，旧行为零变化。切换 `queue` 后普通 Agent run 由独立 worker 托管（复用 `agent_tasks`，**无迁移**）：

```bash
AGENT_RUNTIME_MODE=queue
cd backend && python start_agent_worker.py   # 消费 Redis Streams；与文档处理 worker（Kafka）独立
```

- **队列/存储**：`agent:runs` Stream（consumer group `agent-workers`）、每 run 事件流 `agent:run:{id}:events`（MAXLEN 有界 + 显式 EXPIRE，默认 24h）、运行配置 `agent:run:{id}:config`（TTL 24h，显式白名单，密钥不入 Redis；历史按条数/单条字符/总字节裁剪）、所有权标记 `agent:run:{id}:owner`、租约 `agent:run:{id}:lease`（SET NX PX + Lua 原子续期/释放）。
- **所有权（关键）**：只有 queue API 创建的任务带 owner 标记 + config；inline 聊天、HITL、手动 resume、scheduler、fork 任务没有标记，worker 与对账**跳过且不改 DB**。审批/恢复转入 inline 或任务终态时显式撤销标记，worker 永不重新领取。行持有 `agent:task:lock:{id}`（inline resume）时同样跳过。
- **可靠性**：DB 条件更新领取（PENDING→RUNNING，CAS 防双跑）；租约过期后按既有 FAILED→RUNNING 重试边恢复（上限 `AGENT_RUNTIME_MAX_ATTEMPTS`）；启动/周期对账按 **id 键集分页**分别扫描 PENDING/RUNNING 与 `runtime_lease_expired` 的 FAILED（旧 FAILED 不会饿死新孤儿）；旧 worker 的迟到写被围栏拒绝，租约被抢后不再发布终态/错误事件。入队先写 config/owner 再落 DB 行（崩溃窗口不会留下无主 PENDING）；历史 PENDING+config 行可由对账恢复所有权；RUNNING+ready 快照收敛为 COMPLETED；所有权 TTL 过期（marker/config 双缺失且超龄）由有界清扫如实置 FAILED（`runtime_ownership_expired`）并发终态事件；清扫会跳过持有活跃租约的运行与 issue #499 fork 克隆，worker 心跳同时续 owner/config TTL，长跑不会老化过期。
- **SSE**：queue 模式的 `POST /agent/chat` 跟随事件流；`GET /agent/tasks/{id}/stream` 支持 `Last-Event-ID`（Redis Stream id）续读，裁剪/未知游标 → `SSE_RESUME_GONE`，空闲发 `: ping` 注释帧；既有事件类型不变。终态事件流保留到 TTL（默认 24h）供回放。
- **取消/并发**：PENDING 任务取消直接落 CANCELLED + 取消旗围栏；运行中任务沿用协作式取消旗。单 worker 信号量 + 单组织 Redis 计数，超限策略 `wait`（有界等待后**先释放租约再重投**）或 `reject`（如实失败）。
- **边界**：`WAITING_APPROVAL` / `WAITING_PLAN_APPROVAL` 是非终态的持久状态——queue 模式下审批/决定会重新建立队列所有权 + config 并重新入队一次 resume（不在 inline 请求里做长执行），inline 模式保持既有 inline 行为；最终提交结果未知（paused_for_final_commit）时保持 RUNNING，绝不伪造成 FAILED；个人模型设置在 worker 内从 DB 重新解析（API key 不落 Redis）；工具副作用在硬崩溃下为 at-least-once；当前前端未自动发送 `Last-Event-ID`，续读能力面向 SDK/手动重连。`AGENT_RUNTIME_MODE` 非法值会 warning 后回退 inline（不影响启动），数值旋钮有上下界。

---

## 测试与评测

```bash
cd backend
python -m pytest tests/ -v --tb=short          # 全部后端测试
python -m pytest tests/ --cov=app --cov-report=html
make eval-ci                                    # 评测门禁（CI 同口径）
cd ../frontend && npm run test                  # 前端测试
```

测试口径（代码派生，2026-12-12）：后端 **623 个测试文件**、前端 **330 个测试文件**，合计 **953 个测试文件**（由 `docs/facts.json` 在 CI 自动校验）。通过/跳过/失败数以 CI 为唯一真源，本页不再记录易失的 passed 快照；口径见 `docs/METRICS.md`。

---

## 部署

```bash
cd backend && docker compose --env-file .env.docker up -d
# 启动 migrate + backend + worker + mysql + redis + elasticsearch + minio
# + zookeeper + kafka + prometheus + grafana；migrate 成功退出后应用才启动
```

| 服务 | 端口 |
|------|------|
| FastAPI 后端 | 8000 |
| Vite 前端开发 | 5173 |
| MySQL | 3308 (Docker) / 3306 (本地) |
| Redis | 6390 (Docker) / 6379 (本地) |
| Elasticsearch | 9200 |
| MinIO API / Console | 9000 / 9001 |
| Kafka | 9092 / 29092 (内部) |
| Prometheus / Grafana | 9090 / 3001 |

K8s manifests 与部署说明见 [`deploy/`](deploy/)；Kafka 不可用时 `/documents/upload` 与重建接口自动降级为进程内处理，本地开发不会卡在 pending。

---

## 已知边界

- 知识检索可按组织内知识库（`knowledge_base_id`）与 `metadata_filters`（`tags` / `file_type`）收窄范围；条件取交集，指定知识库无匹配时返回空结果，不回退组织内全量。
- 工作流代码节点默认关闭，必须 `ENABLE_WORKFLOW_CODE_NODES=true` 且经 Docker 沙箱执行。
- GraphRAG 图谱检索臂参与 RAG 检索（`GRAPH_RAG_ENABLED`，默认关闭）：查询实体链接 → 1–2 跳 BFS → 真实 chunk 证据经 viewer ACL 过滤后作为第三路 RRF 候选；图谱臂失败/超时降级为空，不影响关键词/向量臂。上下文压缩为规则式，无 LLM 调用；Agent 的短期/工作记忆为进程内，长期/反思记忆走 Redis。
- 合同核验当前覆盖 4 类固定核验项的中文合同；证据引用是 chunk 级 quote + 条款/页码/字符区间，不是 PDF 高亮。
- 评测 `mode=fake` 的指标用于门禁回归，不代表真实模型在线效果。
- Agent Runtime（批次四十八；批次五十三扩展审批恢复）：`WAITING_APPROVAL` / `WAITING_PLAN_APPROVAL` 是非终态的持久状态，queue 模式下审批/决定重建队列所有权 + config 并重新入队 resume（不在 inline 长执行），inline 模式保持既有行为；硬崩溃下工具副作用 at-least-once；租约围栏是写前检查（check-before-write），不是分布式事务；最终提交结果未知时保持 RUNNING 等待读回；配置/事件流按 TTL 保留（默认 24h，可配置）并限量写入；前端尚未自动 `Last-Event-ID` 重连。
- 公开知识库分析只统计**成功**的匿名公开请求（元数据读取 / 聊天完成），按 UTC 自然日聚合；失败、限流、日预算拒绝、聊天/功能开关关闭均不计。仅保留最近 90 天（含当天），没有 IP、User-Agent、访客标识、提问或回答内容等个人数据；嵌入 iframe 加载与公开页共用同一元数据端点，计同一口径的访问。
- Agent Run Trace/成本控制台（批次五十）：历史 run 的新增成本列不回填（显示「—」）；调用级延迟/请求 id 依赖 `LLM_CALL_LOG_ENABLED` 的 JSONL 留存，缺失时只显示按模型聚合；CSV 导出硬顶 10,000 行；无实时 tail，步骤时间线依赖既有回放数据是否可读。

---

## 文档地图

| 文档 | 内容 |
|------|------|
| [`docs/USER_GUIDE.md`](docs/USER_GUIDE.md) | 5 分钟启动 → 上传第一份文档 → 带引用的回答 → Agent 工作台 |
| [`docs/architecture.html`](docs/architecture.html) | 交互式架构图（GitHub Pages：[sijie-z.github.io/DocMind-RAG](https://sijie-z.github.io/DocMind-RAG/)） |
| [`docs/METRICS.md`](docs/METRICS.md) | 所有对外数字的口径（值/命令/日期/备注） |
| [`docs/decisions/`](docs/decisions/) | ADR 决策记录 |
| [`backend/docs/eval-gate-phase1.md`](backend/docs/eval-gate-phase1.md) | 评测门禁规则与基线更新流程 |
| [研究仓库](https://github.com/sijie-Z/DocMind-Agent-Causal-Study) | 架构决策与实验数据 |

---

<p align="center">
  <sub>Built with ❤️ by the DocMind Team · MIT License</sub>
</p>
