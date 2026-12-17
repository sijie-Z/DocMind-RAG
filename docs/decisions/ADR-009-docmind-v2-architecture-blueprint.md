# ADR-009 · DocMind v2 架构蓝图与分阶段重构决策

- **状态**：**已批准（待执行 Phase 1–4；Phase 0 已收口至 PR #866）**
- **决策日期**：2026-12-16
- **基线参照**：`origin/develop` @ `d9c92bd`（Alembic head `088_kb_chunk_config`）
- **依据**：[016 · DocMind-RAG 全栈深度审计与架构诊断报告](../research/016_fullstack-v2-architecture-audit.md)
- **定位承诺**：**证据可核验（Evidence-First）、缓存高效（Cache-Efficient）、持久可靠（Durable）的企业级文档问答、合同核验与 Agent 平台**

---

## 0. 通俗版结论：DocMind v2 到底要变成什么样？

如果把 DocMind 比作一座“企业级文档智能工厂”，过去的问题是**车间接了很多，但原料传送带会卡住（F1/F5）、大脑经常想太多导致说话被截断或忘掉缓存（F2/F3）、前端工作台几个主要开关不好点甚至一发消息就清屏（F8）**。

v2 重构将把这座工厂理顺为 **5 层清晰结构**：

1. **大脑网关层（`LLMGateway`）**：所有模型调用统一经过这里——小杂活（改写查询、抽摘要、做评委）自动关闭“深度思考”以提速 5–10 倍并防止 200 token 被思考链吃光；复杂分析与多轮工具调用保持“深度思考 + `reasoning_content` 协议回传”；系统提示与工具列表固定在前缀，吃满 DeepSeek KV Prefix Cache（缓存命中可省 90%+ 输入费用），流式调用也能精准统计真实费用与缓存命中率。
2. **摄取与三层检索引擎（`DocIR` + ES v2 + 专业 Embedding/Rerank）**：
   - 上传文件先解析为带**目录树 + PDF 原页坐标（`bbox`）**的统一中间结构 `DocIR`；
   - ES v2 把“所属知识库 ID”和“权限主体 `acl_principals`”直接建在索引字段里，打破 10,000 篇文档上限，并开启 HNSW 向量索引与蓝绿别名零停机换模型；
   - 日常问答走 **Layer 1 混合检索 + 独立重排 + 拒答门**，复杂长合同允许 Agent 像人类专家一样使用 **Layer 2 翻目录 / 读章节 / 正则精查（`outline` / `section` / `grep`）**，遇到扫描公章或复杂图表触发 **Layer 3 按需视觉页直读**；GraphRAG 则收敛为 KB 级显式按需开关，不无故烧钱。
3. **双轨高可靠队列底座（Kafka 主通道 + Redis Streams 降级通道）**：保留企业级 **Kafka** 作为生产高并发文档摄取的主力（分区保序、消费组扩容、死信回放，兼顾大流量抗压与系统分布式技术深度），同时通过 `DocumentQueueTransport` 接口抽象无缝支持 **Redis Streams** 作为单机 Lite / 容灾降级通道。
4. **前缀稳定 Agent 内核与统一持久化执行（`Execution Kernel`）**：`<10ms` 意图路由器让简单问答直出（不空转 4 阶段循环），复杂任务进入前缀锁定的单主循环并支持大工具输出落 Workspace；统一运行状态机、租约围栏、幂等账本与进程内主动任务取消（点停止 `<200ms` 中止在途调用）。
5. **可核验的前端四大工作台**：在 `/chat` 直接选知识库、纯附件发送、统一 SSE 客户端与 401 自动续期，**点击任意引用直接分屏渲染原 PDF 页并在精确坐标框处高亮**；收拢碎片路由，拆分 3,000 行级巨石组件；建立真实模型驱动的 Live Benchmark 评测体系并把 CI 压到 15 分钟以内。

---

## 1. 核心架构决策（D1–D6）与被否决方案

### D1 · 文档摄取队列：双轨可降级传输（Kafka 主通道 + Redis Streams 降级）
- **决策**：定义统一的 `DocumentQueueTransport` 抽象接口。**Enterprise/生产默认使用 Kafka** 承担文档解析与索引任务队列（利用分区保序、消费组横向扩展、消息持久化重放与死信队列 DLQ）；同时内置 **Redis Streams 实现**作为 `QUEUE_TRANSPORT=redis_streams`（Lite 单机模式）或 Kafka 不可达时的自动降级传输。
- **被否决方案**：完全移除 Kafka 仅保留 Redis Streams。**否决理由**：Redis Streams 在海量文档重灌、跨节点持久化回溯与背压隔离上不如 Kafka 稳健，且不利于体现分布式异步架构能力；保留双轨抽象既守住高并发上限，又解决轻量部署门槛。
- **已知不确定项**：双轨切换下需确保同一 `job_id` 幂等锁（由 `doc_processor` 既有分布式锁与终态条件更新保障，不依赖单一 MQ 语义）。

### D2 · 大脑控制面：统一 `LLMGateway`、分级思考策略与 KV Cache 可观测
- **决策**：建立 `backend/app/core/llm_gateway.py`，封装 `ModelProfile`、分级路由（`utility` / `chat` / `agent` / `vision`）与缓存用量抽取；全仓消除直连 `openai_client.chat.completions.create` 旁路，统一经网关委托给 `llm_failfast.create_chat_completion`。
  - `tier="utility"`（查询改写、分解、HyDE、文档/分支摘要、历史压缩、轻量评委）对支持推理开关的模型默认注入 `thinking={"type": "disabled"}`；
  - `tier="agent"` 开启深度思考并在多轮工具对话消息中保留 `reasoning_content`；
  - 流式生成默认附加 `stream_options={"include_usage": True}`（遇到不支持该参数的第三方端点自动 400 回退一次），采集 `prompt_cache_hit_tokens` / `cached_tokens`。
- **被否决方案**：保留各模块散落调用，只逐处放大 `max_tokens`。**否决理由**：放大 `max_tokens` 只会继续在简单改写/摘要任务上白烧推理 token 并把延迟拖高 5–10 倍；且无法集中治理协议差异与缓存命中统计。

### D3 · 下一代摄取与检索栈：`DocIR` + ES v2 + 诚实 Embedding/Rerank + Opt-in GraphRAG
- **决策**：
  1. 将 `document_parser.py` 拆入 `backend/app/ingestion/`，输出统一 `DocIR`（章节树 `outline_json` + 带归一化 `bbox` 的 `ParsedBlock` + 确定性 `section_path` 上下文头 + 补充 `第X条之一` 条号变体）；
  2. 新建 ES v2 索引结构，写入顶层 `knowledge_base_id`（`keyword`）与 `acl_principals`（`keyword` 数组），启用读写分离 Alias（`docmind_kb_read` / `docmind_kb_write`）与 HNSW `knn`；
  3. 中文/多语默认推荐基线升级为 **`Qwen3-Embedding` / `BGE-M3`（带非对称查询指令前缀）+ 显式独立 Reranker（API 或可选本地模型）**；**禁止在未显式配置时静默回退到昂贵对话大模型跑 Top-20 重排**（仅保留明确配置的可选路径，未配置或失败时诚实退回 RRF 原序并暴露 `rerank_degraded`）；
  4. Agent 暴露 `get_document_outline`、`read_document_section`、`grep_document` 与按需视觉页工具 `inspect_document_page`；GraphRAG 保持 KB 级显式开关（默认关闭）。
- **被否决方案**：① 继续在 ES v1 上靠增大 `MAX_KB_FILTER_SCAN` 堆 `document_id terms` 过滤（规模一大必崩）；② 默认对所有上传文档启用全量 GraphRAG（成本、延迟与精确条款噪声不可控，详见证据 [016 §3.1](../research/016_fullstack-v2-architecture-audit.md)）。

### D4 · Prefix-Stable 单主循环 Agent、统一运行底座与真实工作流
- **决策**：
  1. 引入 `<10ms` 意图路由器，常规检索问答 1 次流式直出，低置信度或复杂任务无缝升级到 **Prefix-Stable Agent Loop**；
  2. 严格锁定请求前缀 `[Fixed System Prompt + 字典序固定核心 Tool Schemas]`，所有记忆/时间/步骤上下文一律尾部 append，>4K 工具输出卸载至会话 Workspace；核心常驻工具收拢到 6–8 个，扩展工具按需发现；
  3. 用进程内 `ActiveRunRegistry` 支持 `<200ms` 主动 `asyncio.Task` 取消与上游流关闭；在 `agent_worker` 与运行底座固化租约围栏、幂等账本与子 Agent 预算原子预扣；
  4. 工作流清理未实际驱动执行的 LangGraph 死引用，基于安全 AST 表达式求值器实现真实 `ConditionNodeExecutor` 与 `TransformNodeExecutor`；
  5. 前后端流式事件收敛为统一 AG-UI 对齐信封，前端整合 3 套手写 SSE 解析器为单一 `streamClient.ts`（带 `silentRefreshAccessToken` 401 自动刷新与 `Last-Event-ID` 断线续传）。

### D5 · 证据可信护城河与受治理两层记忆
- **决策**：
  1. 前端按需懒加载 `pdfjs-dist`，将 `DocumentPreviewModal` 升级为**分屏原件定位抽屉**（PDF 页面 Canvas + `anchor_bboxes` 琥珀色高亮框）；在严格/合规场景增加可选的逐断言核验器（Claim-Level Grounding）并升级合同核验 v2（条款结构对齐 + 可配 Checklist + 强制原文回读锁定）；
  2. 用 **Core Memory Blocks（MySQL 持久化、≤800 tokens、用户可编辑）+ Episodic Fact Ledger（MySQL 双时态事实账本 + ES 向量召回，冲突自动废止）** 取代 `memory_service.py` 中的 RAM 短期缓冲与 7 天 TTL Redis 大 JSON。
- **被否决方案**：另起独立的 Neo4j/专用图记忆库。**否决理由**：维护第 6 个有状态组件会显著增加云端部署成本与多租户事务一致性负担；直接基于现有 MySQL + ES 实现双时态事实账本已能覆盖全部语义与审计需求。

### D6 · 前端工作台整合、巨石瘦身与诚实评测/高速 CI
- **决策**：
  1. 将零散导航页面整合为 4 大工作台：**对话与分析台**、**知识与核验台**、**自动化台**、**治理与评测台**；修复所有阻塞性交互问题（Chat 选 KB、发送纯附件、可点击控制条、Agent 不清屏、ErrorBoundary 路由复位、`approvals` 暗黑模式与四语 i18n）；
  2. 拆分 2,000–3,000+ 行级巨石 SFC（目标单文件 ≤400 行）与庞大后端单文件服务；任何死代码/废弃文件删除必须列清单取得仓库所有者明确同意后再执行；
  3. CI `integration` job 与快速分片解耦，消除 8,400+ 单测在单进程内的重复执行（同步调整并记录跨套件日志隔离测试），建立 3 层诚实评测金字塔并归档可复现的真实模型 Scorecard。

---

## 2. 目标系统拓扑与关键交互流

```mermaid
flowchart TB
    subgraph Client["前端工作台（Vue 3 + Naive UI + 统一设计体系）"]
        W1["对话与深度分析台<br/>(Chat + Agent + KB选择 + PDF坐标高亮)"]
        W2["知识与合同核验台<br/>(KB管理 + 失败诊断 + 核验清单)"]
        W3["自动化工作流台<br/>(真条件/转换节点 + 触发器 + 审批)"]
        W4["治理与评测控制台<br/>(Run Trace + KV Cache统计 + 评测)"]
        SSE["单一 streamClient.ts<br/>(401自动续期 + Last-Event-ID续传)"]
        W1 & W2 & W3 & W4 --> SSE
    end

    subgraph Edge["API 网关与多租户安全层（FastAPI）"]
        Auth["Auth / OIDC SSO / MFA / SCIM / API Key"]
        Ingress["统一路由网关 + 租户/配额拦截器"]
        MCPIn["Inbound MCP Server (Streamable HTTP)"]
    end

    SSE --> Ingress
    Ingress --> Auth

    subgraph Core["核心领域引擎层"]
        Router["意图路由器 (<10ms)<br/>Fast RAG / Agent Loop / CRAG 升级"]
        AgentKernel["Prefix-Stable 单主循环 Agent<br/>(Workspace卸载 + 按需工具 + 子Agent)"]
        RunKernel["统一 Durable Execution Kernel<br/>(状态机 + 租约围栏 + 幂等账本 + 主动取消)"]
        Grounder["证据可信层<br/>(Chunk Provenance + Claim Grounding)"]
        ReviewV2["合同核验 v2<br/>(条款对齐 + Checklist + 原文回读)"]
        MemoryV2["受治理两层记忆<br/>(Core Blocks + 双时态 Fact Ledger)"]
        Gateway["统一 LLMGateway<br/>(能力画像 + Thinking路由 + Failover + Cache计量)"]
    end

    Ingress --> Router & ReviewV2
    MCPIn --> Grounder
    Router -->|"常规问答 (1次流式)"| Grounder
    Router -->|"复杂任务 / 低置信度升级"| AgentKernel
    AgentKernel --> RunKernel & MemoryV2 & Grounder
    AgentKernel & Grounder & ReviewV2 & MemoryV2 --> Gateway

    subgraph Retrieval["下一代摄取与三层检索栈"]
        Ingest["Pluggable Parser (CPU / Docling / VLM)<br/>产出统一 DocIR (outline + block + bbox)"]
        L1["Layer 1: ES v2 混合检索<br/>(KB/ACL原位字段 + HNSW + 独立Rerank + 拒答门)"]
        L2["Layer 2: Agentic 文档导航<br/>(get_outline / read_section / grep_doc)"]
        L3["Layer 3: 按需视觉页直读 + KB级 Opt-in GraphRAG"]
        Ingest --> L1 & L2 & L3
    end

    Grounder --> L1
    AgentKernel --> L1 & L2 & L3

    subgraph Infra["基础设施（双轨队列：Kafka 主通道 + Redis Streams 降级）"]
        MySQL[("MySQL 8<br/>真源 / Run账本 / 记忆 / DocIR")]
        Redis[("Redis 7<br/>Agent Streams / 降级队列 / 租约 / 缓存")]
        ES[("Elasticsearch 8 (Alias蓝绿)<br/>向量+BM25+结构化条款+ACL")]
        MinIO[("MinIO / S3<br/>原文件 / PDF页图 / Workspace")]
        Kafka[("Kafka (生产主摄取队列<br/>分区保序 + 背压 + DLQ)")]
    end

    RunKernel --> MySQL & Redis
    Ingest --> MinIO & MySQL & ES
    L1 --> ES
    L2 --> MySQL
    L3 --> MinIO & MySQL
    Ingest --> Kafka
    Ingest -.->|"Lite / 容灾降级"| Redis
```

### 意图路由与 Prefix-Stable Agent 执行时序

```mermaid
sequenceDiagram
    participant U as User / UI
    participant R as Intent Router (<10ms)
    participant F as Fast RAG Stream
    participant L as Unified Agent Loop
    participant G as LLMGateway (KV Cache)
    participant T as Tool / Workspace / Subagent

    U->>R: Query + kb_id + mode
    alt 常规知识问答 (mode=auto 且简单事实/条款)
        R->>F: Hybrid检索 + Rerank + 置信度判定
        alt 置信度高
            F->>G: 1次流式生成 (带Verified Citations + include_usage)
            G-->>U: TTFT < 1.5s 流式输出
        else 置信度低 / 需跨条款查证 (CRAG升级)
            F->>L: 携带初检结果无缝升级至 Agent Loop
        end
    else 深度分析 / 工具任务 / 显式 Agent 模式
        R->>L: 启动 Unified Agent Loop
        Note over L,G: Prefix锁定: [Fixed System + Sorted Tool Schemas] 全程不变
        loop 多轮流式 Tool-Calling (append-only)
            L->>G: Append 消息流 (保留完整 reasoning_content)
            G-->>U: 实时流式输出 thinking + tool_call 预览
            L->>T: 执行工具 (大结果 >4K 落 Workspace，仅返摘要+句柄)
            T-->>L: Append ToolResult (绝不回改 system[0] 或重排 tools)
        end
        G-->>U: 最终流式答案 + 证据核验 + Cache命中统计
    end
```

---

## 3. 分阶段 PR 执行路线图与可量化验收门禁

所有变更均严格遵循 Git Flow（`develop` 集成分支，一人一分支一 PR，先写判别性测试红→绿，双独立复核含变异实验，CI 全绿后 squash 合并并读回校验）：

| 阶段 | PR 拆解 | 状态 | 核心交付物与可量化验收标准 |
|---|---|---|---|
| **Phase 0：止血与 CI 复绿** | **PR #866**（`fix/phase0-critical-bugs-and-ci`） | **✅ 已完成待合 / 合并后读回** | ① 修复 `test_public_kb_analytics_api.py` 小池并发 500 与 `test_a3_local_recovery.py` Python 3.11 隔离死锁；<br>② 门控 `doc_processor.py` 默认关闭态零图谱 LLM 调用、补齐删组织/删文档图谱清理（消除 MySQL 1451）；<br>③ 修通 `_vector_search_impl`、`knowledge_analysis`、`format_converter`、出站 MCP 异步 DNS、`queue` 模式断连持久化与管理员代审批归属。 |
| **文档基线固化** | **Docs PR**（`docs/v2-architecture-blueprint`） | **✅ 当前执行** | 将全栈审计报告 `docs/research/016_fullstack-v2-architecture-audit.md` 与 `ADR-009` 正式落盘入库，同步索引目录，通过 `check_doc_facts.py` 与 `test_outbound_claims.py`。 |
| **Phase 1：网关与主链路可用性** | **PR-1A**：统一 `LLMGateway`<br>**PR-1B**：前端 Chat/KB/Agent 核心修复 + 单 SSE SDK<br>**PR-1C**：工作流条件/转换节点修真 + VueFlow 全节点 + 实网 DeepSeek 冒烟 | **⏳ 紧接启动** | ① 统一 `LLMGateway` 接入 Thinking Mode 路由（7 处辅助调用强制 `thinking=disabled`）、`reasoning_content` 透传、流式 `include_usage` 与 KV Cache 指标解析；用真实 DeepSeek API 端到端验真（不落密钥）；<br>② `/chat` 顶部可选知识库、上传可选 KB、`ChatInput` 全可点击+纯附件可发、`/agent` 不清屏、`ErrorBoundary` 可复位、3 套 SSE 收敛为带 401 刷新的单一 `streamClient.ts`；<br>③ `ConditionNode`/`TransformNode` 真表达式执行 + 完整四语 i18n 与 `check:no-purple` 通过。 |
| **Phase 2：检索升维与 Agent 内核** | **PR-2A**：ES v2 索引（KB/ACL 原位字段 + 蓝绿别名 + HNSW kNN + 诚实 Rerank）<br>**PR-2B**：`DocIR` 解析解耦 + PDF `bbox` + `第X条之一` + Agentic 导航工具 + 双轨 `DocumentQueueTransport`<br>**PR-2C**：Prefix-Stable 单主循环 + 意图路由 + `<200ms` 主动取消 + 原子预算 | **📋 规划就绪** | ① KB 检索突破 10,000 篇限制，ACL 不再传全量黑名单，支持零停机重索引；<br>② `document_parser.py` 拆入 `app/ingestion/`，暴露 `get_document_outline` / `read_document_section` / `grep_document` / `inspect_document_page`；文档队列支持 Kafka 主通道 + Redis Streams 降级；<br>③ 简单问答 1 次流式直出（TTFT 明显降低），Agent 多轮调用 Prefix 不再抖动、停止按钮 `<500ms` 生效、子 Agent 预算原子预扣无并发超支。 |
| **Phase 3：差异化护城河与记忆重写** | **PR-3A**：PDF `bbox` 坐标高亮分屏抽屉 + Claim-Level Grounding<br>**PR-3B**：合同核验 v2（条款对齐 + 可配 Checklist + 回读锁定）<br>**PR-3C**：受治理两层记忆（Core Blocks + 双时态 Fact Ledger） | **📋 规划就绪** | ① 前端点击任意引用直接定位原 PDF 页并绘制坐标高亮框；严格模式提供逐断言核验徽标；<br>② 合同核验支持多合同模板与强制原文引用锁定；<br>③ 替换 7 天 Redis 大 JSON，记忆跨重启/多 worker 持久且用户可查看/编辑/覆盖冲突。 |
| **Phase 4：巨石瘦身、真实评测与上云收口** | **PR-4A**：前后端巨石文件拆分与死代码清理（逐项报用户审批）<br>**PR-4B**：Live Benchmark 真实基线与 `e2e-real` 核心旅程<br>**PR-4C**：`ci-fast.yml` Integration 提速（<15 min）+ Lite/Enterprise 上云套件 | **📋 规划就绪** | ① `evaluationPlatform.vue` / `agent/index.vue` / `executor.py` / `workflow_engine.py` 拆分为职责清晰的模块；<br>② 归档真实中文 Embedding + Rerank + DeepSeek 80+ 题条款集与 Agent 轨迹评测报告；<br>③ 生产 Compose（Kafka 主队列 + 可选 Redis Lite 模式）与 K8s 清单完成端到端压测验收。 |

---

## 4. 需要用户显式介入/决策的触发边界（其余自主推进）

按照仓库纪律与协作约定，**仅以下场景**会暂停并请用户拍板，其余均按本 ADR 自动推进、验证并 PR 合入 `develop`：

1. **任何文件/死代码/分支删除前**：必须给出逐项清单（路径、大小、影响范围），等待明确同意（遵循 `AGENTS.md` §4.1）。
2. **线上云环境部署与凭据提供**：构建推送正式镜像、写入真实云端域名/TLS 证书、生产数据库/Kafka/DeepSeek/Embedding/Rerank 密钥注入时。
3. **破坏性产品/交互重大取舍**：如变更既有公开 API 鉴权契约、强制改变已有企业租户默认配置或涉及路由结构重整影响旧书签兼容策略时。
4. **CI / 第三方 API 契约出现未预期硬阻断且二次修复未果时**：如实暴露现状与备选方案由用户拍板。
