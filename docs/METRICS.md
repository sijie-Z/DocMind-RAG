# DocMind 指标事实源（Single Source of Metrics）

> **规则**：任何对外数字必须能链到本表的一行；每行必须带 **值 · 口径 · 命令 · 日期 · 备注**。没有这五样的数字不写。
>
> **更新顺序**：先跑命令 → 改本表 → 改引用文档 → `cd backend && python scripts/check_doc_facts.py`（逐项校验全部 facts 与 `docs/facts.json` 同值）。
>
> **口径纪律**：`live`（真实嵌入 / 真实 ES / 真实模型）与 `fake`（确定性伪嵌入）不可混写；含嵌套 / 不含嵌套必须写明；旧版本（Eval v1：28 条）与新版本（Eval v1.5：80 条）不可混比。

维护：DocMind 维护者（issue #513）。最近复核：2026-11-27。

## 1. 源码派生 facts（机器校验，与 docs/facts.json 同值）

| 指标 | 值 | 口径 | 命令 | 日期 | 备注 |
|---|---|---|---|---|---|
| registered_tools | 37 | live：未隐藏（`hidden=False`）的 `@register_tool(name=...)`（`core_tools.py` 11 + `tools/` 26；批次七新增 `create_artifact`（扩展面，`enabled_predicate`）；批次五十八新增 1 个统一 `workspace` 工具（action=list/read/write/delete/rename，扩展面）；Phase 2B-1 新增 4 个 DocIR 文档导航工具（`get_document_outline`/`read_document_section`/`grep_document`/`inspect_document_page`，扩展面）；不含 MCP 动态工具与未接线模块；issue #509 合并/降级的旧名以 hidden 保留注册，仍可经别名调用但不计入本口径） | `cd backend && python scripts/check_doc_facts.py --print-derived` | 2026-12-25 | `docs/facts.json` 同值；源码 `backend/app/agent/` |
| default_tools | 10 | live：**默认 AgentConfig + 默认环境**（`TERMINAL_ENABLED=false`、未配置飞书凭据、MCP 未连接）下实际注入 schema 的工具数（非 hidden、未声明 `enabled_predicate`、且不在 `DEFAULT_DISABLED_TOOLS`；issue #509 目标常驻档 10–12，schema ≤1,500 tokens）。显式开启门控会按族增加：terminal +6 / 飞书 +1 / 委派 +1 / 扩展面按非空 `tool_tags` 解锁 | `cd backend && python scripts/check_doc_facts.py --print-derived` | 2026-10-25 | `docs/facts.json` 同值；运行时 token 实测 1,464（cl100k，2026-10-25） |
| sse_event_types | 25 | live：`EventType = Literal[...]` 闭集（含 agent 事件子集 17；不含 `ThinkingType` 等非事件 Literal；批次七新增 `artifact`） | `cd backend && python scripts/check_doc_facts.py --print-derived` | 2026-11-25 | `docs/facts.json` 同值；源码 `backend/app/agent/events.py` |
| endpoint_modules | 45 | live：`ROUTER_SPECS` 字典键（声明顺序、去重；不含嵌套 router 内部子模块；批次十新增 org_skills；批次十三新增 public_kb / public_kb_public 公开知识库两面；批次二十新增 knowledge_sources；批次五十七新增 im_gateway；批次五十八新增 workspaces；批次六十新增 skill_drafts；批次六十三新增 prompt_playground；批次七十二新增 workflow_triggers / workflow_hooks；批次七十三新增 evaluation） | `cd backend && python scripts/check_doc_facts.py --print-derived` | 2026-12-12 | `docs/facts.json` 同值；源码 `backend/app/api/v1/router.py` |
| endpoint_files | 45 | live：`backend/app/api/v1/endpoints` 目录下 `*.py` 文件数（含 `__init__.py`；批次十新增 org_skills.py，批次十三新增 public_kb.py，批次十五新增 openai_compat.py；批次二十新增 knowledge_sources.py；批次四十新增 outbound_webhooks.py；批次五十七新增 im_gateway.py；批次五十八新增 workspaces.py；批次六十新增 skill_drafts.py；批次六十三新增 prompt_playground.py；批次七十二新增 workflow_triggers.py / workflow_hooks.py；批次七十三新增 evaluation.py；与 `endpoint_modules` 的 ROUTER_SPECS 口径分开） | `cd backend && python scripts/check_doc_facts.py --print-derived` | 2026-12-12 | `docs/facts.json` 同值 |
| frontend_routes | 60 | live：`routes` 数组 `path:` 字面量（**含 `children` 嵌套**；注释与 redirect 回调内对象不计；批次十新增 `/organization-skills`，批次十三新增 `/public/kb/:token`，批次十九新增 `/auth/sso/callback`，批次二十新增 `/knowledge/sources`，批次五十新增 `/agent/runs`，批次五十六新增 `/approvals`，批次六十三新增 `/prompt-playground/:id?`，批次六十八新增 `/forgot-password`、`/reset-password`、`/accept-invitation`；批次七十三新增 `/evaluation`；批次七十八新增 `/mfa-setup`；批次八十四新增 `/knowledge/bases`） | `cd backend && python scripts/check_doc_facts.py --print-derived` | 2026-12-15 | `docs/facts.json` 同值；**55 条具名路由是另一口径** |
| http_route_decorators | 496 | live：`@router.get/post/put/patch/delete/head/options` 装饰器总数（`app/api/v1/endpoints/**`，含子目录；派生口径纳入主 `router` 与公开面 `public_router`，`compat_router` 别名不计；批次十新增 12 个组织技能端点装饰器，批次十一新增 1 个分享列表端点，批次十三新增 10 个公开知识库端点装饰器，批次十七新增 2 个公开聊天/聊天设置端点装饰器，批次十九新增 8 个 SSO 端点装饰器：start/callback/exchange + 管理 GET/PUT/DELETE/域名 POST/DELETE，批次二十新增 6 个数据源端点装饰器，批次二十一新增 1 个 RP-initiated logout 端点装饰器，批次二十四新增 1 个同步运行历史只读端点装饰器，批次三十八新增 1 个失败项重试端点装饰器，批次三十九新增 1 个组织连接器健康概览端点装饰器，批次四十新增 6 个组织出站 Webhook 端点装饰器：list/create/patch/delete/rotate-secret/test，批次四十二新增 2 个投递历史/手动重发端点装饰器：deliveries list/redeliver，批次四十六新增 1 个公开知识库聚合分析端点装饰器，批次四十八新增 1 个 Agent Runtime 队列 SSE 端点装饰器，批次五十新增 4 个组织级 Agent Run Trace/成本端点装饰器：list/export + trace/trace export，批次五十一新增 5 个工作流版本端点装饰器：versions list/detail/diff + publish/rollback，批次五十五新增 8 个出站 MCP 管理端点装饰器：detail/create/update/delete/test/reload/enablement/audit，批次五十六新增 3 个组织审批收件箱端点装饰器：list/counts/detail，批次五十七新增 15 个 IM 网关端点装饰器：feishu/dingtalk/slack events + slack interactions + channels list/create/patch/delete/rotate/test + bindings list/create/patch/delete + events list，批次五十八新增 7 个会话工作区端点装饰器：files list/write/upload/content/rename/delete + usage，批次六十新增 12 个技能创作/导入导出/脚本端点装饰器：effective/export/import/clone/script run + 个人草稿 list/create/get/update/submit/discard，批次六十三新增 13 个 Prompt Playground 端点装饰器：datasets + experiments list/create/detail/runs/compare/run/reset/archive/score/auto-score/promote/export；批次六十八新增 16 个身份/通知端点装饰器：MFA 5、密码重置 2、邀请 4、SMTP/outbox 5；批次七十一新增 5 个工作流深度端点装饰器：validate/paused list/resume/reject/cancel；批次七十二新增 12 个工作流触发器/Webhook 装饰器：triggers list/create/get/update(PATCH+PUT)/delete/rotate(+别名)/test(+别名)/runs + workflow-hooks 入站 1；批次七十三新增 28 个通用评测平台端点装饰器：datasets 5 + cases 4 + import/export/source/queue 4 + annotations 5 + sampling 5 + experiments 5；批次七十四新增 8 个多 Agent 编排端点装饰器：团队模板 5 + 子代理树 2 + 恢复 1；批次七十七新增 1 个 Prompt Playground 进度端点装饰器：progress；批次七十八新增 1 个管理员 MFA 重置端点装饰器（POST /users/{user_id}/mfa/reset）；批次八十三新增 4 个在线评测闭环端点装饰器：dashboard + samples/{id}/judge + regression/check + regression/alerts；Phase 3A 新增 1 个 PDF 原页预览端点装饰器：GET /documents/{document_id}/page-image） | `cd backend && python scripts/check_doc_facts.py --print-derived` | 2026-12-29 | `docs/facts.json` 同值；批次四后为 252，批次五新增 1 个 bad-case 捕获端点与 10 个模板库端点，批次六 feature B 新增 4 个对方红线台账端点，批次七新增 4 个工件端点，批次八新增 5 个会话树端点（tree/branch-context/branch-label/summary/share）；批次四十二新增 2；批次四十六新增 1；批次四十八新增 1；批次五十新增 4；批次五十一新增 5；批次五十五新增 8；批次五十六新增 3；批次六十三新增 13；批次七十一新增 5；不与 `endpoint_modules` 混用 |
| websocket_route_decorators | 3 | live：`@router.websocket` 装饰器数（`app/api/v1/endpoints/**`；与 HTTP 分开计） | `cd backend && python scripts/check_doc_facts.py --print-derived` | 2026-10-24 | `docs/facts.json` 同值 |

## 2. 检索评测（Eval v1.5）

**统一口径**：`mode=fake`（确定性伪嵌入 `hash-bigram-char-v1`，dim=256；只测检索层，不含 rerank / 缓存 / LLM）；日期 2026-10-24；语料 commit `d867a2b3`；语料指纹 `sha256:838fd02f…97d9e`；**来源 PR #525（已合并，squash 552efaad）**。**live 行**（`eval_v1.5_live_embedding`，2026-10-25）为真实嵌入口径，见行内标注与 `docs/evidence/EVAL_LIVE_2026-10-25.md`。批次六十九起 `make eval-ci` 额外运行 **rerank 门禁**（`run --rerank fake`：确定性 local 适配器覆盖真实 rerank 代码路径，基线 `evals/baselines/ci_rerank_baseline.json`，任一降级即非零退出）；该门禁与上面的检索层行分开计数，不可混写。

| 指标 | 值 | 口径 | 命令 | 日期 | 备注 |
|---|---|---|---|---|---|
| eval_golden_items | 80（60 正 + 20 负） | fake；检索层，不含 rerank / 缓存 / LLM | `cd backend && python -m evals check` | 2026-10-24 | 来源 PR #525（已合并，squash 552efaad）；语料 8 文件 / 362 chunks / 354 条 clause 定义 |
| eval_clause_hit_at_1 | 70.0% | fake；hybrid 检索，n=80 | `cd backend && make eval-ci` | 2026-10-24 | 来源 PR #525（已合并，squash 552efaad）；与 v1 的 28 条不可混比 |
| eval_clause_hit_at_3 | 76.7% | fake；hybrid 检索，n=80 | `cd backend && make eval-ci` | 2026-10-24 | 来源 PR #525（已合并，squash 552efaad）；与 v1 的 28 条不可混比 |
| eval_clause_hit_at_5 | 80.0% | fake；hybrid 检索，n=80 | `cd backend && make eval-ci` | 2026-10-24 | 来源 PR #525（已合并，squash 552efaad）；Wilson 95% CI 68.2–88.2% |
| eval_near_miss_at_5 | 25.0% | fake；cap 指标（越低越好），n=80 | `cd backend && make eval-ci` | 2026-10-24 | 来源 PR #525（已合并，squash 552efaad）；旧 v1 口径为 16.7%，不可混比 |
| eval_mrr | 0.74 | fake；hybrid 检索，n=80 | `cd backend && make eval-ci` | 2026-10-24 | 来源 PR #525（已合并，squash 552efaad） |
| eval_empty_accuracy | 100% | fake；负例空结果准确率，n=20 | `cd backend && make eval-ci` | 2026-10-24 | 来源 PR #525（已合并，squash 552efaad） |
| eval_errors | 0 | fake；评测执行错误数（cap） | `cd backend && make eval-ci` | 2026-10-24 | 来源 PR #525（已合并，squash 552efaad） |
| eval_gate_result | 7/7 PASS | fake；容差 0（floor 实测 ≥ 基线、cap 实测 ≤ 基线） | `cd backend && make eval-ci` | 2026-10-24 | 来源 PR #525（已合并，squash 552efaad）；基线在该 PR 内重盖为 v1.5 hybrid |
| eval_rerank_gate_result | 7/7 PASS；provider=local、status=ok（60 正例）/empty（20 负例）、degraded=false | fake 嵌入 + 确定性 local rerank 适配器 `deterministic-rerank-v1`（覆盖真实 rerank 代码路径，无 torch/网络）；容差 0 | `cd backend && python -m evals run --embedding fake --index docmind_knowledge_eval_ci_v1 --rerank fake --out evals/reports/ci-rerank` + `compare --baseline evals/baselines/ci_rerank_baseline.json` | 2026-12-12 | 批次六十九新增；基线 `evals/baselines/ci_rerank_baseline.json`；任一 provider≠local/降级即红 |
| eval_v1.5_live_embedding | ClauseHit@1 75.0% / @3 86.7% / @5 88.3%；NearMiss@5 21.7%；MRR 0.8125；EmptyAcc 100%；errors 0 | live embedding（Ollama qwen3-embedding:0.6b，1024 维）+ hybrid 检索 + LLM assist 关闭 + ES 8.11.0；n=80（60 正 + 20 负）；只测检索层；**非 rerank** | 见 `docs/evidence/EVAL_LIVE_2026-10-25.md`（`python -m evals seed --recreate --embedding live ...` + `run --embedding live --retriever hybrid ...`；索引 `docmind_knowledge_eval_live_v1`，`--org-id 9901`） | 2026-10-25 | Wilson 95% CI 77.8–94.2%（@5）；commit 2b0574ab；与 fake / v1 28 条不可混比；live 嵌入 ≠ rerank |

### 历史口径（保留以防混写；不得当作当前新数字对外引用）

| 指标 | 值 | 口径 | 命令 | 日期 | 备注 |
|---|---|---|---|---|---|
| eval_v1_ci_baseline | ClauseHit@1 80.0% / @3 84.0% / @5 84.0%；NearMiss@5 16.7%；MRR 0.82；EmptyAcc 100%；errors 0 | fake（v1：28 条 = 25 正 + 3 负；不含 rerank / 缓存 / LLM） | `cd backend && make eval-ci` | 2026-10-09 | develop 当前基线（PR #525 合并前）；与 v1.5 不可混比 |
| eval_live_qwen3 | ClauseHit@1 80.0% / @3 84.0%；MRR 0.82（n=25 正例） | live（Qwen3 真实嵌入 + 真实 ES；检索层） | `cd backend && make eval`（需真实 ES + embedding 服务） | 2026-10-09 | Wilson @1 65.3–93.6%；与 fake 不可混写；旧文档 88%@3/@5 为另一套 live 口径，已作废 |
| planning_benchmark_legacy | 30 题；L1 覆盖率 69%→93.1% | 历史 planning 实验（关键词覆盖率；live 模型，模型版本混杂） | 历史 benchmark 记录见 `docs/career/README.md`（非 CI 门禁） | 2026-06-21 | **不是** clause-level eval；与 Eval v1.5 不可混比；原文保留不删 |

## 3. 测试文件（静态派生）

**统一口径**：测试**文件数**由源码静态派生并逐 PR 校验；**通过/跳过/失败数只由 CI 证明**，本表不再记录易失的 passed 快照（批次六十九删除 2026-10-15 冻结数字）。

| 指标 | 值 | 口径 | 命令 | 日期 | 备注 |
|---|---|---|---|---|---|
| backend_test_files | 674 | live：`backend/tests` 递归 `test_*.py` 文件数（静态派生；不是 passed/skipped；批次七十四新增 6 个多 Agent 测试文件；批次七十七新增 8 个性能/迁移测试文件；批次七十六新增 1 个注入旁路测试文件；批次七十八新增 7 个身份/通知可靠性测试文件；批次七十九新增 2 个引用完整性测试文件；批次八十新增 7 个可靠性/引用/多 Agent/MFA/安全加固/worker 稳定性测试文件；批次八十一新增 4 个匿名用量/评测用量/解析放大/最终综合注入测试文件；批次八十三新增 6 个在线采样 hook/自动评委/看板与回归告警/迁移 087/API/生产接线测试文件；批次八十四新增 4 个切块配置/切块策略/parent-child 检索/迁移 088 测试文件；批次八十七新增 1 个切块性能/硬上限回归测试文件；批次八十八新增 1 个 worker 跨循环韧性测试文件；批次八十六新增 2 个安全 v4 回归测试文件（bound-superuser 租户隔离与 Zip64 预检）） | `cd backend && python scripts/check_doc_facts.py --print-derived` | 2026-12-16 | `docs/facts.json` 同值；通过数以 CI 为唯一真源 |
| frontend_test_files | 333 | live：`frontend/src` 递归 `*.spec.ts` / `*.test.ts` / `*.spec.tsx` / `*.test.tsx` 文件数（静态派生；批次七十八新增 1 个通知偏好组件测试文件；批次八十未新增前端测试文件；批次八十四在既有 knowledgeBasesApi 测试内追加用例，未新增测试文件；批次八十八新增 1 个聊天停止按钮测试文件） | `cd backend && python scripts/check_doc_facts.py --print-derived` | 2026-12-15 | `docs/facts.json` 同值；通过数以 CI 为唯一真源 |
| test_files_total | 1007 | live：后端 674 + 前端 333（静态测试文件合计） | `cd backend && python scripts/check_doc_facts.py --print-derived` | 2026-12-24 | 首页 / 架构页引用 954 时以本行为准 |

## 4. 引用与边界

- 文档引用写法：数字旁标注 `（见 docs/METRICS.md）`；同一文档同一指标只能出现一个数字，漂移由 `backend/scripts/check_doc_facts.py` 校验（多数字先告警，facts 不一致则红）。
- 父目录 `AI_projects/CLAUDE.md` 不在本仓库内，其 `25+ tools` 表述无法在本仓库修订；本仓库对外一律以本表 `registered_tools=37` / `default_tools=10`（2026-12-25）为准。
- `docs/USER_GUIDE*.md` 已同步 Eval v1.5（80 条，PR #617）。
- 本表不是 CI 实时结果；测试与评测的实时真源是 CI artifact / 报告。
