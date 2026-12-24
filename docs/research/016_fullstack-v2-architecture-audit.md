# DocMind-RAG 全栈深度审计与架构诊断报告（v2 演进基线）

> **编号**：`docs/research/016_fullstack-v2-architecture-audit.md`  
> **审计基线**：`origin/develop` @ `d9c92bd`（PR #865，Alembic 单 head `088_kb_chunk_config`）  
> **审计日期**：2026-12-16（两轮平行深挖：后端 RAG/GraphRAG、Agent/工作流/持久化运行时、前端 UX/状态/组件、测试/评测/CI）  
> **配合决策文档**：[ADR-009 · DocMind v2 架构蓝图与演进决策](../decisions/ADR-009-docmind-v2-architecture-blueprint.md)  
> **证据纪律**：下文明确区分 **【实测】**（通过源码核对、单测/CI 复现或日志实证）与 **【推导】**（基于协议/复杂度/架构边界的工程推演），全部路径均为仓库相对路径。

---

## 0. 核心结论与总体诊断

经过多批次安全审计与局部加固后，DocMind 在“多租户权限、审计日志、引用哈希防篡改、持久化运行时底座、工作流/触发器/连接器/MCP/SCIM/SSO”等功能广度上已覆盖极宽。然而，结合实际产品体验与全仓端到端核查，系统存在一个典型矛盾：**功能点清单很长，但主链路可用性、检索上限、模型成本效率与前端交互完成度却被 9 条根源级架构断层锁死**。

本报告的核心结论如下：

1. **体验卡顿与“功能看似存在实则失灵”并非孤立 Bug，而是架构断层**：
   - RAG 检索依赖 MySQL 拉取文档黑/白名单拼进 ES `terms` 过滤器，突破 10,000 篇文档直接拒答，且向量召回默认关闭 HNSW 走线性扫描；
   - Agent 每轮执行动态篡改 `system[0]` 并重排工具数组，主动破坏 DeepSeek/OpenAI 的 **KV Prefix Cache**，把最高可达 98% 折扣的缓存命中打回零；
   - 7 处辅助 LLM 调用（改写/分解/HyDE/文档摘要/历史压缩/分支摘要/评测）在默认推理模型下给 `max_tokens=200~300` 且未显式关闭思考模式（Thinking Mode），导致思考链耗尽配额并返回空正文；
   - 文档解析拍平为纯文本、无 PDF 原页坐标 `bbox`，缺少文档目录/正则精确跳转能力；
   - 前端交互断层集中在高频路径（Chat 无法直接选知识库、悬停才现开关、纯附件禁发、Agent 每次发送清空对话、3 套重复 SSE 解析绕过 401 刷新、工作流条件节点只认 4 个硬编码关键词）。
2. **必须立即止血 8 个主干活体故障**（已在 Phase 0 分支 `fix/phase0-critical-bugs-and-ci` / PR #866 优先修复）：包含 CI 并发小池抖动与 Python 3.11 lifespan 单测隔离死锁、GraphRAG 关闭态仍隐性建图及删组织 MySQL 1451 崩溃、纯向量工具丢失引用身份字段、`knowledge_analysis` JSON 解析断链、`format_converter` 显式格式失效、出站 MCP 异步 DNS `TypeError`、`queue` 模式客户端断连丢消息与审批归属错人。
3. **关于 GraphRAG 与 2025–2026 技术栈的正确演进姿势**：不应把高成本、高噪声的重型全量知识图谱作为普通企业问答的默认热路径；核心护城河应升级为 **“ES v2 原位 KB/ACL + HNSW kNN + 专用中文嵌入/重排 + `DocIR` 空间坐标解析 + Agentic 文档目录/章节/Grep 导航 + 按需视觉页回退”**，而将 GraphRAG 收口为 **KB 级显式开关的辅助能力**（未来按需可平滑替换为 LightRAG / HippoRAG 2）。

---

## 1. 两轮全栈审计发现：9 条根源级架构断层（F1–F9）

以下 9 条结构性断层均为 **【实测】源码定位确认**，共同决定了当前产品的体验瓶颈与演进上限：

| 编号 | 架构断层 | 仓库源码实证 | 生产与体验后果 |
|---|---|---|---|
| **F1** | **Elasticsearch 索引反模式（缺 KB/ACL 原位字段、单分片、无 kNN）** | `backend/app/core/elasticsearch.py:185-246`<br>`backend/app/rag/knowledge_base_filter.py:18-68`<br>`backend/app/services/document_acl.py:29-77`<br>`backend/app/core/config/ai.py:346` | ① ES mapping 没有 `knowledge_base_id` 与 `acl_principals` 顶层字段；<br>② 每次按知识库检索都先查 MySQL 拉 `MAX_KB_FILTER_SCAN = 10_000` 个 `document_id` 塞进 ES `terms`（**超 10,000 篇直接抛出 `RetrievalUnavailableError` 拒绝检索**）；<br>③ 文档级私有权限每次从 MySQL 拉全组织私有文档 ID 拼成 `must_not terms` 黑名单，击穿 ES Filter Cache；<br>④ 固定 `number_of_shards: 1` 且无读写 Alias 零停机切换模型机制；`ES_VECTOR_KNN_ENABLED` 默认 `False`，向量检索退化为全量线性 `script_score`。 |
| **F2** | **DeepSeek Thinking Mode 与全仓小预算辅助调用冲突** | `backend/app/rag/query_processor.py:356-518`<br>`backend/app/services/document_parser.py:3109-3114`<br>`backend/app/services/session_fork_service.py:1449-1463`<br>`backend/app/agent/context.py:261-269`<br>`backend/app/agent/executor.py:1654-1694` | ① `DEEPSEEK_MODEL` 指向推理模型 `deepseek-v4-flash`（`config/ai.py:112`），默认开启高思考预算；<br>② 查询改写（`200` tokens）、查询分解（`300`）、HyDE（`300`）、多视角 HyDE（`200`）、文档摘要（`200`）、分支摘要（`300`）、上下文压缩（`<=300`）均未通过网关显式关闭思考模式，极易被 `reasoning_content` 吃光输出额度导致正文为空；<br>③ 存在多处绕过 `create_chat_completion` 直调 `client.chat.completions.create` 的旁路（全仓至少 10+ 处直连点）；<br>④ 工具恢复/多轮工具调用消息构造未规范保留并回传 `reasoning_content`。 |
| **F3** | **主动摧毁 KV Prefix Cache 与流式真实用量盲区** | `backend/app/agent/executor.py:113-138, 3477-3485`<br>`backend/app/rag/pipeline.py:1257-1271, 1306-1313`<br>`backend/app/agent/usage.py:114-160` | ① `EXECUTION_SYSTEM_PROMPT` 在第 0 条 `system` 消息内嵌当前 `step_description`、`tool_hint`、`memory_context` 与 `previous_results`，每步必变；<br>② `_get_step_tools` 依据 `step.tool_hint` 把推荐工具 `pop` 并 `insert(0, ...)` 重排工具 schema 数组，导致请求前缀每步失效；<br>③ 仅靠字符启发式估计输入/输出 token（`rag/pipeline.py` 未传 `stream_options={"include_usage": True}`，按 `len(text) / 1.5` 估算），全仓无 `prompt_cache_hit_tokens` / `cached_tokens` 采集指标。 |
| **F4** | **记忆子系统“伪持久化”与中文失效** | `backend/app/services/memory_service.py:91-127, 554-572, 681-708` | ① `ShortTermMemory` 仅保存在进程内存 `list[MemoryItem]`，多 worker 隔离、服务重启即清零；<br>② 长期记忆与反思结果整包序列化成单一巨型 JSON（含原始浮点向量列表）调用 `r.setex(..., 86400 * 7)` 写入 Redis——7 天无写入自动过期丢失，并发写入 Last-Write-Wins 互相覆盖；<br>③ `_auto_reflect` 使用 `combined.lower().split()` + `len(word) > 3` 统计高频词，对无空格分词的中文长句完全失效；用户无法在前端查看、编辑或撤销模型记住的偏好与事实。 |
| **F5** | **文档解析拍平、缺空间坐标、缺智能导航、条号覆盖不全** | `backend/app/services/document_parser.py`（3,392 行巨石）<br>`backend/app/core/multimodal.py:72-83`<br>`frontend/src/views/chat/components/DocumentPreviewModal.vue:64-73`<br>`backend/evals/clauses.py:54-68` | ① `document_parser.py` 承担了全部格式解析 + OCR + LLM 摘要 + 上下文切块职责（3,392 行），PDF 未采集文本行/表格块精确 `bbox`（页面坐标系），图片/扫描复杂版面强行拍平为纯文本；<br>② 前端预览弹窗仅是对纯文本做 `<mark>` 子串匹配，**无法定位真实 PDF 页面并框选原文高亮**；<br>③ Agent 缺少 `get_document_outline` / `read_document_section` / `grep_document` 等精确翻阅工具，长合同交叉引用只能靠 chunk 向量运气；<br>④ 法律条款正则仅识别 `第X条`，不识别中国合同/法规高频变体 **`第X条之一` / `之二`**（`evals/clauses.py:54`）。 |
| **F6** | **4 套执行内核 + 3 套前端 SSE + 假工作流节点** | `backend/app/services/workflow_engine.py:836-857, 1305`（2,937 行）<br>`backend/app/worker/agent_worker.py` & `backend/app/api/v1/endpoints/agent.py`<br>`frontend/src/utils/sseService.ts` | ① 系统内并存 PER Agent Loop、Workflow Engine（且残留无实质产出的 LangGraph 兼容双路径）、Scheduled Task Runner、Subagent Runner 4 套执行骨架，取消/状态机/预算/幂等账本不统一；<br>② `ConditionNodeExecutor._evaluate_condition` 完全忽略作者写的条件表达式，只对输入文本匹配 `翻译`/`总结`/`代码`/`分析` 四个硬编码关键词；<br>③ 前端并存 3 套手写 `fetch` / EventSource 流式解析实现且绕过 Axios 统一 401 token 无感刷新；<br>④ 点击「停止」最长需等待当前 LLM 读超时/轮询周期（高达 ~15s），未主动中断在途 `asyncio.Task` 与上游 `httpx` 连接。 |
| **F7** | **主分支已存在的 8 项活体故障与隐性消耗** | 参见第 2 节详表（均在 Phase 0 PR #866 中定罪并修复） | GraphRAG 默认关闭却每次建索引偷调 LLM；删组织/删文档引发 MySQL 1451 或图谱孤儿；Agent 纯向量检索必败引用校验；`knowledge_analysis` 技能、`format_converter` 工具、出站 MCP DNS 在主干处于不可用状态；`queue` 断连丢历史且代审批错记归属。 |
| **F8** | **前端交互阻塞与巨石组件蔓延** | `frontend/src/views/chat/components/ChatInput.vue:137-249`<br>`frontend/src/views/agent/index.vue:1242-1250`（3,016 行）<br>`frontend/src/components/common/ErrorBoundary.vue:65-99`<br>`frontend/src/views/eval/evaluationPlatform.vue`（3,192 行）<br>`frontend/src/views/approvals/index.vue`（1,218 行） | ① Chat 页缺少主流程 KB 选择器；`ChatInput.vue` 3 个核心模式开关采用 `trigger="hover"`（触屏/移动端与快速点击极不友好），且发送按钮 `:disabled="!inputMessage.trim()"` 阻塞纯附件提问；<br>② `agent/index.vue` 的 `handleSend` 一发新问题立即执行 `agentStore.clearMessages()` 清空当前多轮历史；<br>③ `ErrorBoundary.vue` 一旦捕获全局 `window` 错误或 Promise 拒绝即置 `hasError = true` 锁死整站界面，路由切换也不复位；<br>④ 单文件巨石泛滥（`evaluationPlatform.vue` 3,192 行、`agent/index.vue` 3,016 行、`promptPlayground/index.vue` 2,126 行）；`approvals/index.vue` 未统一至 Naive UI，暗黑模式下对比度失真；约 60 条碎片路由导致入口迷宫。 |
| **F9** | **测试/评测错觉与 45 分钟 CI 瓶颈** | `.github/workflows/ci-fast.yml:473-483`<br>`backend/tests/unit/test_batch35_pipeline_contract.py:105`<br>`backend/tests/unit/test_a3_local_recovery.py:217-259`<br>`backend/eval_first_report.json` | ① `integration` job 重复全进程运行 8,400+ 个已由 matrix 分片的单元测试，拖垮 `develop` 合并后反馈到 40–45 分钟；<br>② `backend/tests/unit/test_a3_local_recovery.py::TestLifespanWiring` 未隔离后台任务与全局引擎，在 Python 3.11 全量序列下触发事件循环关闭 180s 看门狗死锁；<br>③ 仓库历史 `eval_first_report.json` 为 `0/10`，CI Eval Gate 使用确定性 fake hash（虽有效防止代码倒退，但无法度量真实中文模型效果、Claim 忠实度与 Agent 工具成功率）；大量前后端单测偏重源码字符串/AST 断言，缺少核心真实流程 `e2e-real`。 |

---

## 2. 主分支活体故障盘点与 Phase 0 止血实录（PR #866）

在启动大规模架构重构前，审计在 `origin/develop` (`d9c92bd`) 上实测复现了 8 项必须立即修复的活体问题，已全部通过 **“先写判别性测试（改前红）→ 最小修复（改后绿）→ 静态安全检查”** 收口至 Phase 0（PR #866）：

| # | 故障现象与根因 | 代码位置 | 修复与验证摘要 |
|---|---|---|---|
| **B1** | **CI 并发连接池偶发 500**（`tiny_engine` `pool_size=1, pool_timeout=1s` 在无 WAL 磁盘 SQLite 上被 6 并发打超时） | `backend/tests/api/test_public_kb_analytics_api.py:635-694` | 开启 SQLite `PRAGMA journal_mode=WAL` 并设 `pool_timeout=5`，在消除 runner I/O 抖动的同时严格保留 F1 `await db.close()` 死锁回归探测。 |
| **B2** | **GraphRAG 默认关闭态仍无条件调 LLM 建图**（`_extract_graph_safely` 未检查 `settings.GRAPH_RAG_ENABLED`） | `backend/app/worker/doc_processor.py:1297-1310` | 入口显式门控 `if not settings.GRAPH_RAG_ENABLED: return`；新增 `test_graph_ingest_skipped_when_disabled` 验证默认零消耗。 |
| **B3** | **删组织 MySQL 1451 崩溃 & 删文档遗留图谱孤儿**（`graph_*` 表外键无 `ON DELETE CASCADE`） | `backend/app/services/organization_service.py:513-547`<br>`backend/app/services/knowledge_service.py:572-716` | 删组织前按 FK 顺序探测并清理 `graph_relations → graph_entity_mentions → graph_entities`；删文档同事务分批（500 条/批）清理软引用 `graph_entity_mentions`、对应 `graph_relations` 与孤儿 `graph_entities`（不破坏 `information_schema` FK-only 契约）。 |
| **B4** | **Agent `vector_search` 引用核验必败 & 丢失 `parent_child` 上下文** | `backend/app/agent/core_tools.py:426-545` | ES `_source` 改用主检索一致的 `_HIT_SOURCE_FIELDS`（补齐 `document_version` / `chunk_sha256` / `document_process_fingerprint` / `role` / `parent_id` 等），并用 `get_prompt_text(src)` 替代直读 `prompt_text`。 |
| **B5** | **`knowledge_analysis` 技能永远跳过洞察与报告**（用旧文本 `"ID:"` 正则去解析 `docmind.search_results/v1` JSON） | `backend/app/agent/tools/skills.py:450-485` | 解析 JSON `sources[].documentId` 并保序去重，兼容旧文本行格式回退。 |
| **B6** | **`format_converter` 传显式 `input_format` 必失败且拒收空容器 `{}`/`[]`** | `backend/app/agent/tools/utility.py:159-231` | 抽取 `_parse_explicit` 支持显式 `json`/`yaml`/`csv` 与 `auto`，判断条件由 `if not parsed:` 修正为 `if parsed is None:`。 |
| **B7** | **出站 MCP DNS 解析器 `await socket.getaddrinfo(...)` 必抛 `TypeError`** | `backend/app/agent/mcp/security.py:226-236` | 改为 `await asyncio.get_running_loop().getaddrinfo(...)`。 |
| **B8** | **`queue` 模式断连丢历史 + 管理员代审批记错会话归属** | `backend/app/worker/agent_worker.py:256-303, 824-830`<br>`backend/app/api/v1/endpoints/agent.py:544-645, 1227, 1512, 1864` | Worker 持有租约且 `completed` 封口前按 `agent_task_id` 幂等持久化会话；3 处 continuation 入口显式透传 `owner_user_id=task.user_id` 并保持 V4-H3 `bypass_org` 安全隔离。 |
| **B9** | **Python 3.11 CI `TestLifespanWiring` 偶发 180s 事件循环退出挂死** | `backend/tests/unit/test_a3_local_recovery.py:217-259`<br>`backend/tests/conftest.py:73-80` | 隔离单元测试内的 `AsyncSessionLocal` / 后台 loop 开关与 MCP/Playground 副作用，并将看门狗堆栈定向输出到原始 `sys.__stderr__`。 |

---

## 3. 2025–2026 业界标杆对标与 GraphRAG 技术决策分析

### 3.1 GraphRAG 到底要不要做、怎么做？（含系统设计对照口径）

> **【推导 + 行业实证】**：这是企业 RAG 选型（也是技术面试高频问题）中最容易陷入过度设计陷阱的领域。

| 维度 | 传统重型 GraphRAG（如 MS GraphRAG 默认全量社区摘要） | **DocMind v2 目标方案：三层检索栈 + KB 级轻量可选图谱臂** |
|---|---|---|
| **建库成本与延迟** | 每上传一份文档都要对每个 chunk 调 LLM 抽实体/关系并做全局社区聚类，Token 成本暴涨 **5–20 倍**，且修改/删除文档引发局部图重算难题 | **主链路 0 额外图 LLM 消耗**：ES v2 原位字段 + 确定性上下文头（`section_path`）+ HNSW + Parent-Child；**仅在明确开启的 KB** 按批增量抽取图谱证据 |
| **精确条款 / 合同问答准确率** | 实体抽取容易把“第 7 条与第 12 条的例外条件”抽丢或抽象化，反而降低精确条款和数值准确率 | **Layer 1（Hybrid + 结构化条款 + 专用 Rerank）** + **Layer 2（Agentic `outline` / `section` / `grep` 精确翻阅）**，条款命中率与原文忠实度远优于图摘要 |
| **跨文档多跳关联 / 主体穿透场景** | **唯一真正占优的场景**：例如“A 公司的关联担保方在 20 份合同里通过子公司 C 涉及哪些违约风险？”或全库跨文档宏观归纳 | 作为 **Layer 3 辅助召回臂**（默认关，组织/KB 显式按需启用），严格要求每条实体/关系携带可回读的 `chunk_id` 与原文 `quote` 锚点；未来若评估集证实全局/多跳需求显著，底层接口可平滑切换 **LightRAG（双层图+向量增量检索）** 或 **HippoRAG 2** |
| **多租户删除与安全合规** | 图数据库共享节点极易出现跨文档/跨租户证据泄漏，删文档后很难彻底抹除衍生边 | 每个图节点与关系强绑定 `organization_id` 与 `evidence_mention_id`，删除文档同事务级联清理（已随 B3 修复） |

### 3.2 关键技术栈升级对照（2026 最佳实践）

1. **队列底座（保留 Kafka + 双轨降级）**：
   - **决策**：保留 **Kafka** 作为文档摄取与大批量异步处理的第一公民主通道（高并发削峰、分区保序、死信回溯），但抽取 `DocumentQueueTransport` 抽象接口，支持 **Redis Streams** 作为轻量化开发/单机/容灾降级通道。既满足企业高吞吐生产与技术栈深度，又避免单机部署被重型组件卡死。
2. **模型推理协议（DeepSeek Thinking Mode + KV Cache First）**：
   - 行业实测表明，长工具链 Agent 与长文档 RAG 的主要账单与延迟瓶颈在于 **未命中 Prompt Cache 的重复输入** 与 **无意义的推理令牌浪费**。通过固定前缀 `[System + Sorted Tool Schemas]` + 尾部 append-only 事件流 + 辅助任务强制 `thinking=disabled`，可同时把首字延迟压低 60%+、推理费用压低 50%–80%。
3. **重排（Reranker）诚实化**：
   - **禁止静默用昂贵对话模型做 Top-20 重排**：当本地 `torch` / `sentence-transformers` 不可用且未显式配置专用 Rerank API（如 `bge-reranker-v2-m3` / Qwen3-Reranker / Jina / 智谱 Rerank）时，应诚实退回 RRF 原序并在调试与 `/health` 暴露，不得默认偷偷发 20 段正文去调昂贵的对话大模型排序。
4. **记忆体系（从 Redis 大 JSON 到可治理双层记忆）**：
   - 收敛行业已验证的 **Letta Core Blocks + Bi-temporal Fact Ledger（Mem0/Graphiti 轻量化形态）** 范式：Core Blocks 存用户/组织可控的结构化工作记忆；Episodic Fact Ledger 用 MySQL 存带 `valid_from` / `invalidated_at` / `superseded_by_id` 的双时态原子事实，ES 存其向量以供召回，新旧冲突自动覆盖废止且全程可审计。

---

## 4. Phase 1–4 待攻克的核心重构队列摘要

架构设计与分阶段 PR 落地规格已全部固化于 [ADR-009 · DocMind v2 架构蓝图与演进决策](../decisions/ADR-009-docmind-v2-architecture-blueprint.md)：

1. **Phase 1（网关与可用性基线）**：统一 `LLMGateway`（解决 F2/F3）→ 前端 Chat/KB/Agent 核心阻塞修复与单 SSE SDK（解决 F6/F8）→ 工作流节点去假修真 + 真实 DeepSeek API 端到端冒烟验证。
2. **Phase 2（检索升维与 Agent 内核）**：ES v2 原位 KB/ACL + 蓝绿别名 + HNSW kNN（解决 F1）→ `document_parser.py` 拆分 `app/ingestion/` + `DocIR` / PDF `bbox` / Agentic 导航工具 + `DocumentQueueTransport`（解决 F5）→ Prefix-Stable 单主循环 Agent + 意图路由 + `<200ms` 主动任务取消（解决 F3/F6）。
3. **Phase 3（证据护城河与记忆重写）**：PDF 坐标高亮分屏抽屉 + Claim-Level Grounding + 合同核验 v2（条款对齐 + 可配 Checklist）+ 受治理两层记忆体系（解决 F4/F5）。
4. **Phase 4（工程收口、诚实评测与极速 CI）**：拆解 3,000 行级巨石组件、死代码清理（逐项报用户审批后删除）、80+ 题真实模型 Live Benchmark 基线与 Scorecard 归档、拆分 `ci-fast.yml` 冗余全量重复运行将 CI 压至 `<15` 分钟、完善 Lite/Enterprise 上云套件（解决 F8/F9）。
