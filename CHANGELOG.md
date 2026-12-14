# Changelog

All notable changes to DocMind will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- **可靠性与引用面收口（竞品批次八十）**：触发器执行的 `cancel_check` 返回
  bool 不再被引擎忽略（取消后在下个超步停止，结果如实 `cancelled`）；调度器
  收口改为 `status=running` 条件 CAS，迟到的成功结果不会覆盖人工取消/拒绝，
  `trigger.last_status` 也只在赢得状态迁移时更新；到点扫描改为
  `(enabled, next_run_at)` 索引有界候选 + 应用层组织轮转，不再对全部到点行
  做窗口排序。多 Agent：启动即持久化完整计划全部节点（pending + 角色/模型/
  上下文/预算快照），恢复可重建从未领取节点；outcome 对完整计划求值（缺节点
  不报 completed）；终态写入要求具体 `lease_owner` 且拒绝覆盖已终态行；
  节点 `budget_tokens` 传入子循环并复核实际用量。引用核验接入 OpenAI 兼容、
  工作流知识节点与 MCP 检索/问答；Markdown 导出补齐 document/chunk id 与
  quote/chunk hash。组织 MFA 的 HTTP 门禁改为对所有 JWT 业务请求按 DB 实时
  策略判定（策略上线前的旧 token 不再有 claim 窗口）；refresh 同样按实时策略
  重新计算受限标记。MFA 登录审计移到登录事务提交/回滚之后写入，避免
  `user_activity_logs.user_id` 外键等待 users 行锁（实测 ~50s 且丢审计行）。
  worker 入口改走 `supervise`，单个损坏 PDF 的 `RedeliveryHalt` 不再让 demo
  队列停摆。文档更正 `SECRET_KEY` 实际消费、AGENTS 基线/迁移 head/计数、
  在线采样仍为管理员端点捕获、多 Agent 恢复边界与引用 runbook 迁移 head。

### Added

- **通用评测平台：数据集 / 人工标注队列 / 在线采样 / A-B 实验（竞品批次七十三）**：
  迁移 083（`eval_datasets` 组织/个人作用域，`(organization_id, owner_key, name)`
  唯一；`eval_dataset_cases` 的 `(dataset_id, case_key)` 唯一；`eval_annotations`
  以 `(dataset_id, case_id)` 唯一，认领用条件 UPDATE `annotator_id IS NULL`
  保证并发只有一人成功；`eval_online_samples` 只存脱敏 payload、按
  `(organization_id, payload_hash)` 去重；`eval_sampling_settings` 存组织级
  开关/比例/条件/每日上限/保留期；`eval_experiments` / `eval_experiment_runs`
  以 `(experiment_id, case_id, variant)` 唯一保证幂等续跑）。数据集支持组织/
  个人作用域、CSV/JSON 导入导出、从内置 golden、检索 badcase、在线样本加入、
  用例数/字段/秘密扫描（疑似凭据拒绝保存，导出兜底脱敏）。标注队列支持分页
  认领、完成/跳过、标签/1–5 分/备注与统计；组织管理员看全组织，成员看未认领
  与自己认领项，跨组织/他人已认领项一律 404。在线采样按比例（确定性哈希）与
  条件（来源/长度）处理管理员通过 `POST /evaluation/sampling/capture` 提交的
  样本（当前**没有** chat/agent/workflow/worker 的生产捕获 hook；不调用采样
  端点就不会产生样本），递归脱敏 PII/密钥，强制每日上限与保留期
  （过期标记 discarded），可推进到数据集并自动建标注项。A/B 实验选择数据集与
  两个配置（retriever/rerank/prompt/model），逐用例记录完成/失败/预算终止、
  指标/成本/延迟，单条失败隔离不中断整批；入口复用组织月度预算闸门（超限 429
  且不产生半截运行），对比只给描述统计并显式 `significance.evaluated=false`，
  不做统计显著性承诺。API `/api/v1/evaluation/*` 读写分离（`knowledge:read` /
  `knowledge:write` + `SEARCH_KNOWLEDGE_BASE`），跨组织 404，审计仅元数据；
  前端 `/evaluation` 四语、no-purple、空/错态与数据集/标注/采样/实验四区。
- **工作流原生触发器：定时与签名 Webhook（竞品批次七十二）**：迁移 082
  （`workflow_triggers`：组织/工作流/固定版本或 latest、`schedule|webhook`
  类型、5 字段 cron + IANA 时区、Webhook token/secret 的 SHA-256 与 Fernet
  密文（库内无明文）、输入映射、启用状态、`next_run_at` 与最近运行状态；
  `workflow_trigger_runs`：`(trigger_id, scheduled_for)` 唯一 = 同一调度时刻
  只执行一次，`(trigger_id, replay_key)` 唯一拒绝签名重放，重试次数/测试
  标记/错误摘要）。进程内调度器与 `ENABLE_SCHEDULER` 同门控：条件 UPDATE +
  唯一约束原子领取、单工作流并发上限（超限记 skipped）、失败有界重试与
  站内告警、组织月配额闸门（拒绝不重试）、执行时间预算与僵尸运行回收、
  工作流停用/删除或固定版本丢失时自动停用触发器。公开
  `POST /api/v1/workflow-hooks/{token}` 对原始 body 做 HMAC-SHA256
  （timestamp + body，5 分钟窗口、按 token/IP 限流、正文硬上限、防重放），
  未知/停用/跨组织统一 404、签名错误统一 401，输入映射为工作流 input，
  审计/运行记录不含 secret 或正文。管理 API 提供触发器 CRUD、启停、凭据
  轮换（token+secret 仅创建/轮换返回一次）、测试触发（明确标记 test）与
  运行历史；RBAC 组织管理员写/成员只读/跨组织 404，API Key 声明
  `workflow:read` / `workflow:write`。前端工作流页新增触发器面板（cron/时区、
  Webhook URL+secret 一次性展示、运行历史、四语、空错态）。
- **Prompt Playground：提示词/模型对比实验（竞品批次六十三）**：迁移 077
  （`prompt_experiments`：组织/名称/说明/固化用例快照 `dataset_json` +
  `dataset_hash` + 状态机 draft/running/completed/archived + 运行租约
  `run_owner`/`run_token`/`heartbeat_at`；`prompt_variants`：不可变
  prompt/model/params 快照与来源模板版本/层级；`prompt_variant_runs`：
  `(variant_id, case_id)` 唯一，保存答案/引用/延迟/tokens/成本/评分/错误码）。
  创建实验选择内置 golden 80、组织已保存检索评测用例或自定义用例，提交
  2–5 个变体（内联提示词或模板版本快照）；组织管理员可运行（后台任务、
  有界并发、单次超时、逐批落库、心跳续约、reset/归档租约围栏）、人工 1–5
  分、复用 RAGEvaluator 的三维自动评分（每次评委调用前预算闸门）、对比
  （clause_hit/faithfulness/relevancy/context_precision/延迟/成本/人工分）、
  CSV 导出（不含 prompt/答案/上下文/密钥）与提升为组织 PromptTemplate
  （追加新版本、已激活模板改为新建草稿、未固化内容先入历史、幂等、审计）；
  组织成员只读自己创建的实验，跨组织一律 404。前端 `/prompt-playground`
  列表/创建/变体编辑/运行进度轮询/对比表与图表/人工评分/提升确认，四语、
  no-purple。
- **组织预算阈值 / 告警 / 硬停（竞品批次六十一）**：迁移 076
  （`organization_settings` 新增 `monthly_cost_quota_usd` /
  `budget_warning_thresholds` / `budget_alert_enabled` / `budget_alert_recipients`；
  新表 `budget_alerts` 以 `(organization_id, period, threshold, kind)` 唯一约束
  去重，只存用量/配额聚合快照；`token_usage_records` 新增
  `(organization_id, created_at)` 复合索引）。单一评估器在全部 LLM / RAG /
  Agent / 工作流 / 调度 / 公开 KB / MCP / RPC / ACP / worker / headless / IM /
  webhook 入口的调用前检查月度 token 与成本配额：token 超限返回 429
  `ORG_TOKEN_QUOTA_EXCEEDED`（既有），成本超限返回 429
  `ORG_COST_QUOTA_EXCEEDED`（detail 带 used/quota/reset_at）；无配额配置 =
  不限额，策略读取失败 fail-open + Prometheus 计数，超管旁路分口径审计。
  默认阈值 80/100 可配置，同组织同月同阈值同类型只告警一次（先读后写的
  幂等派发；同一管理员跨组织的同阈值告警标题含组织），通知组织管理员或
  组织内配置的接收人，告警派发/通知/持久化失败均计数且不阻断业务。会话
  LLM 摘要与答案质量/rubric 评委 usage 入 `token_usage_records`。组织设置
  新增成本配额、阈值、告警开关、接收人与成本控制台（阈值状态 + 告警历史）；
  匿名公开知识库 429 只回重置时间，跨组织告警历史按 404 处理；429 文案四语
  （no-purple）。检索期 LLM 查询改写（知识库搜索/检索评测、公开 KB 检索、
  MCP `search_knowledge_base`）、文档解析摘要与 GraphRAG LLM 抽取同样纳入
  闸门（预算拒绝时文档诚实失败、图谱降级为规则抽取）；dev-only
  `app.agent_api` 显式不计组织预算并计入 `org_budget_ungated_surface_total`。
- **技能创作 / 个人草稿 / 导入导出 / 脚本沙箱（竞品批次六十）**：迁移 075
  （`user_skill_drafts` 作者私有草稿表；`org_skill_version` 可选脚本三列
  `script_entry` / `script_source` / `script_sha256`；组织设置
  `skill_scripts_enabled` 默认关闭）。组织技能库新增手工创作（空草稿 1–8
  触发短语 + 1–8 工具）、不可变版本克隆、结构化 diff/回滚（复用既有
  pending→approved 状态机与作者不可自审；只改脚本的版本在 diff 中显示
  entry/hash 变更，审核 UI 可查看脚本正文）。个人草稿仅本人可读写（跨用户/
  跨组织 404、API Key 403），提交只落组织 pending 版本；丢弃为终态留档并
  释放配额。技能包导出 JSON/zip（manifest + 确定性 SKILL.md + 可选脚本，
  ≤5MB、zip 路径白名单/条目数/解压总量/单脚本条目），导入端点先按原始
  字节限制 8MB 再解析 JSON（损坏 zip 收敛 400），复验 schema/payload 与脚本
  哈希、组织工具白名单，只落 pending、绝不自动启用；跨组织导入必须显式
  目标组织 + 管理员。脚本仅在
  组织开关开启且版本已批准时可提交/执行，执行固定走 Docker 沙箱
  （network=none、只读 rootfs、非 root、128MB/1CPU/128 pids/10s、32KB
  输出截断），AST/不可用一律拒绝且无宿主回退；审计 `script_execute` 只记
  技能/版本/入口/哈希/耗时/退出码。有效目录优先级固定为个人草稿（不生效）
  < curated 全局 < 组织已批准（同名冲突组织胜出）。前端技能页新增
  新建/编辑草稿/克隆/导入导出/脚本试运行与个人草稿区（四语、no-purple）。
- **IM 网关（竞品批次五十七）**：新增迁移 071 三表
  `im_channel_configs` / `im_channel_bindings` / `im_inbound_events`
  （组织隔离；渠道 app/signing/verification 密钥与事件/回复正文只存独立
  `IM_ENCRYPTION_KEY` 的 Fernet 密文，终态清空；`(channel_id,event_id)` 幂等；
  处理/发送租约 fencing）。入站端点只认证 provider 签名 + channel 绑定：
  飞书 URL challenge / Encrypt Key AES / `X-Lark-Signature`；钉钉
  `check_url`（EncodingAESKey AES + Token SHA-1 签名）与机器人
  `timestamp+sign` 回调；Slack `url_verification` 3s ack / `v0` HMAC /
  `event_id` 去重。±300s、常量时间比较、body 上限、channel+IP 限流、202 异步、
  坏签名/重放 401 不落业务。外部身份绑定到 DocMind 用户/会话策略，复用现有
  `AgentService.chat`/`save_session_interaction`；未映射用户只回绑定引导，
  不跑 Agent 且绝不跨组织。最终回答经 DB outbox 发送（飞书
  `im/v1/messages`+`uuid`、钉钉 `sessionWebhook`（域名白名单防 SSRF）、Slack
  `chat.postMessage`/`response_url`），有界指数退避、不重复回复、发送状态审计。
  HITL `waiting_approval` 发送脱敏审批通知 + `/agent?id=` 深链；Slack 交互回调
  验签 + 用户绑定 + 现有 `apply_approval_decision` CAS（越权 403/重复 409），
  飞书交互卡片未实现（明确边界）。组织设置新增 IM 渠道页（CRUD/密钥写-only
  轮换/测试发送/绑定映射/入站失败查看，四语、no-purple）；`IM_GATEWAY_ENABLED`
  默认关闭，无新 Kafka topic。评审修复：加密 provider 事件验签/解密后存归一化
  事件（worker 正确还原身份/文本）；飞书渠道创建/更新/轮换必须保留签名密钥或
  验证 Token，无凭据入站一律 401；Slack queue 审批 CAS 后重建 owner/config 并
  入队 `approval_resume`；回复发送上限在领取前判定（崩溃重领不超发）；确定性
  会话复用校验组织/所有者/墓碑，停用或移出组织的映射用户只回绑定引导。
- **Agent 会话工作区 / 沙箱挂载（竞品批次五十八）**：新增迁移 072
  `workspace_files` / `workspace_usage`（虚拟相对路径、唯一
  `(org,user,session,path)`、对象 key、TTL；组织/会话 bytes+files 原子配额），
  073 `workspace_objects`（对象登记行锁，GC 锁行重数串行化）与 074 对象 key
  引用前缀索引。会话文件 API（list/write/upload/认证下载/rename/delete）+
  Agent `workspace` 工具（action=list/read/write/delete/rename，扩展面）；
  路径 confine 拒绝 `..`/绝对/编码/控制字符，跨组织/用户/会话 404。写入
  “临时对象 → 内容寻址最终对象 → manifest+用量同事务”；回滚不删共享最终
  对象，孤儿由宽限期 + 引用计数 GC 回收；MySQL 死锁/唯一键冲突有界重试。
  Docker `execute_python` / workflow 代码节点 copy-in/out 工作区（保留
  network none、只读 rootfs、非 root、cap-drop、pids/mem/time、--rm），
  AST 模式拒绝工作区路径直通。RunContext 修复为原始 chat session id，子代理
  继承 rw/ro/none 策略。TTL/会话删除钩子/周期 reaper（游标分页）释放额度；
  组织设置显示工作区用量；前端会话文件树（四语、no-purple、响应式）。
- **公开知识库访问/聊天分析（竞品批次四十六）**：新增迁移 065
  `kb_publication_daily_stats`（`(publication_id, day)` 复合主键、`day` 索引、
  发布删除级联），按 UTC 自然日聚合 views / chat_requests / chat_messages /
  tokens。公开元数据成功读取计 1 次访问（iframe/嵌入同口径）；成功完成的
  公开聊天（非流式 200 / 流式 done）计 1 次请求、2 条消息与实际 usage tokens，
  失败、限流、日预算拒绝、功能/聊天关闭均不计，零上下文成功请求 tokens=0。
  写入使用原子 upsert（MySQL `ON DUPLICATE KEY UPDATE` / SQLite `ON CONFLICT
  DO UPDATE`）且失败只记日志、不影响公开响应；每发布仅保留最近 90 天。新增
  `GET /organizations/{org_id}/publications/{publication_id}/analytics`
  （组织管理员 + `VIEW_ORGANIZATION`，跨组织/不存在/`PUBLIC_KB_ENABLED=false`
  统一 404，days 收敛到 1–90，空日补零），发布管理页新增分析抽屉（最近 30 天
  汇总 + 按日柱状趋势，四语文案）；无新前端路由，无 IP/UA/query/回答等个人数据。

### Fixed

- **注入防御旁路修复（批次七十六，A17 P1）**：执行器 `system_prompt_override`
  不再以 `不可信数据策略` 短语作为去重条件——规范层级/策略改由独立 system
  消息追加，override 无法删除或触发跳过；委派子代理的父上下文一律包进
  `<untrusted source="parent_context">`，父轮次受不可信影响时子任务 query
  同步降级并在子循环登记继承来源，子代理高风险工具调用无审批通道即拒绝
  （`delegate_subtask` 本身也纳入不可信影响审批面）；reflector/reviewer、
  执行错误上下文、翻译与报告生成内部提示词中的外部文本改走 spotlight，
  RAG 上下文窗口的策略去重改为只认完整规范正文；调用级 JSONL 错误脱敏同时
  覆盖 `<untrusted>` 边界内正文（provider 回显正文也不会落盘）。新增
  MCP/连接器/委派红队用例；变异验证：恢复短语去重、跳过父上下文包裹、把
  委派任务当可信、移除 reviewer 包裹均会精确变红。
- **提示词版本对齐与生命周期治理（批次六十五，P1-4）**：模板更新改为按
  「新内容」写版本行（v{N}→v{N+1}），配合行锁 + `WHERE version = expected`
  条件 UPDATE 守卫并发（过期写者 409，不产生重复/错位版本）；回滚只移动
  当前版本指针、不新增或复用版本号，恢复 vN 原样得到 vN 的
  name/content/description，回滚后下一次编辑追加 max(历史版本)+1；创建/更新/
  删除/回滚新增审计（create_prompt / update_prompt / delete_prompt /
  restore_prompt，detail 仅元数据、不含提示词正文），纯激活/停用仍只记
  activate/deactivate；删除在行锁内重新读取并重验权限（读取后被管理员并发
  激活的模板，草稿创建者删除返回 403 且模板保留），条件 DELETE 再以版本号
  收紧窗口；只带未变化 `is_active`（或空负载）的 PUT 为幂等无操作，不制造
  空版本行、不写审计。

## [1.25.0] - 2026-12-04

### Added

- **MCP Resources（竞品批次四十三）**：入站 MCP Server 新增只读文档资源
  `docmind://documents/{id}`。`resources/list` 仅返回 key 绑定组织内 viewer ACL
  可见文档（≤100、`updated_at` 倒序；含文件名、源类型/大小/更新时间描述与
  `readOnlyHint`，无正文/存储路径）；列表与读取的 `mimeType` 是载荷类型
  `text/plain`，源文件 MIME 在 `_meta.sourceMimeType`。`resources/read` 复用
  `get_document` 的有界读取（默认 `MCP_SERVER_MAX_CHARS`，截断追加
  `[truncated]`，`_meta.preview_chars` 为预览文本长度），跨组织/无权/不存在
  统一 `Document not found`，非法 URI 固定 `Unsupported resource URI`（-32602），
  列表/读取故障固定 -32603 安全文案；每次读取审计 `mcp_resource_read`
  （document_id/字符数/outcome，不含正文或密钥）。现有六个只读工具行为不变。
- **文档处理失败出站 Webhook（竞品批次四十四）**：出站事件闭集新增
  `document.processing_failed`，由文档处理的唯一终态 `FAILED` 迁移入队；每个
  文档/任务仅在首次终态失败时入队一次（重复投递/重试、保留 `INDEXED` 的重建
  失败均不入队）。payload 仅含 `event`/`occurred_at`/`organization_id`/
  `document{id,filename,file_type}`/`error_code`/`job_id`（文件名字段有界；
  不含正文、存储路径、MinIO URL 或异常文本）；仅投递到文档所属组织内订阅该
  事件且启用的端点，旧版仅订阅连接器事件的端点保持有效；功能开关关闭时无操作
  且不打开数据库会话，入队错误只记日志、不影响文档/任务状态。设置页事件多选、
  投递历史标签与 zh/en/ja/fr 四语文案同步。

### Changed

- **CI 测试稳定化（竞品批次四十五）**：公开知识库日预算相关 API/服务测试固定
  UTC 时钟，消除跨日边界引起的偶发失败；本批仅改测试，无运行时代码变化
  （后端 CI 超时已在 1.24.x 提升）。

## [1.24.0] - 2026-12-04

### Added

- **MCP `ask_knowledge_base`（竞品批次四十一）**：入站 MCP Server 新增第六个只读工具
  `ask_knowledge_base`，在 key 绑定组织 + `viewer_user_id` 文档 ACL 内检索并生成带引用的
  单轮答案（复用 OpenAI 兼容链路的检索、掩码与运行时策略，不新造 RAG）。`query` 去空白后
  1..2000 字符；`top_k` 默认 8（与 `MCP_SERVER_MAX_TOP_K`、组织运行时策略取较小值）；
  `max_answer_chars` 默认 4000（超服务端上限截断并标记 `truncated`）；引用按文档去重、
  最多 10 条（`cite_id` / `document_id` / `title` / `score`）。调用前强制组织月度 token
  配额（超限在检索/LLM 之前返回安全错误）；无检索结果返回 `no_context=true` 且不调用
  LLM。用量记 `source=mcp` / `feature=mcp_ask`，审计事件 `mcp_ask_knowledge_base` 不含
  查询词、答案正文或密钥。
- **出站 Webhook 投递历史与手动补发（竞品批次四十二）**：端点新增投递记录查询
  `GET /organizations/{org}/outbound-webhooks/{endpoint_id}/deliveries`（默认 20 条、
  上限 50，支持 `status` 闭集过滤，按创建时间倒序；响应绝不含 payload、secret 或目标
  URL），对 `failed`/`terminal` 投递可调用
  `POST .../deliveries/{delivery_id}/redeliver` 克隆原 payload 新建 `pending` 投递
  （原记录保持不变；`pending`/`succeeded` 返回 409）。终态投递默认保留 30 天
  （`OUTBOUND_WEBHOOK_RETENTION_DAYS`，worker 每轮有界清理至多 100 行）；组织设置页
  新增投递历史面板与补发操作，并补齐 zh/en/ja/fr 四语词条。

## [1.23.0] - 2026-12-03

### Highlights — 竞品批次 8–40

本版收口 2026-11-27 至 2026-12-03 的 33 个竞品批次（8–40），按主题归纳如下。

- **安全与 CI**：合入 main 的依赖安全修复（`dompurify` 3.4.17、`markdown-it` 15.0.3、
  `vue-i18n` 11.4.14、`happy-dom` 21.0.4、`vite` 8.3.4、`follow-redirects` 1.16.3、
  `undici` 8.12.4、`handlebars` 4.7.10），并固化 CodeQL / ruff / gitleaks / 发布同步门禁；
  各批次安全评审修复覆盖 SSRF 与 DNS rebinding、ReDoS、日志注入、跨租户隔离与分享令牌。
- **身份与企业接入**：OIDC SSO（BFF + PKCE、JIT 最低权限、IdP group→角色映射、
  RP-initiated logout），SCIM 2.0 用户/组同步与 SCIM group→role 映射设置。
- **知识连接器**：URL/网站、sitemap（含 `.xml.gz`）、GitHub、Notion、S3/MinIO
  （含 PDF/DOCX/XLSX/PPTX 二进制文档）连接器；定时增量同步、同步历史、失败告警、
  失败项重试、健康概览，以及组织配额、原子租约与运营加固。
- **Agent / API / MCP**：会话树导航与答案质量评测历史、Agent 工件层与只读分享
  （访问统计/审计）、公开知识库只读检索/匿名聊天/iframe 嵌入、OpenAI 兼容
  `/api/v1/chat/completions`、MCP Server（只读知识库工具）。
- **向外通知**：连接器失败出站 Webhook（HMAC 签名、SSRF 防护、失败重试与毒丸隔离）。
- **运营与可靠性**：组织月度 token 配额与工具白名单运行时强制执行、评审门控组织技能库、
  分享过期/审计/`no-store`、MinIO/Kafka 与 worker→ES 真实链路 E2E、Office 解析。
- **文档与测试**：每批执行双轮独立评审与变异测试（存活变异均作为覆盖缺口记录或补测转红），
  同步 README / README_EN / AGENTS、四语 i18n 与文档事实门禁。

### Added

- **版本化 Agent 工件层 + 右栏预览（竞品批次七）**：工具产出不再只是 500 字符截断的
  SSE 文本。新增迁移 `041_agent_artifact`（单表 `agent_artifact`：内容寻址 sha256 +
  确定性 MinIO 对象名 `artifacts/{org}/{sha[:2]}/{sha}.{ext}`，自引用
  `replaces_artifact_id` 串成版本链；`conversation_id`/`task_id` 刻意不建外键，
  会话/任务清理后工件仍可读）。服务层 `artifact_service` 提供创建（同调用幂等、
  同内容不刷版本、正文 ≤512 KiB 显式拒绝）、列表、详情+完整版本链、正文读取，
  全部按组织 + 用户双重隔离（跨组织/跨用户一律 404，超管按平台口径）。新增
  `create_artifact` 工具（扩展面 `enabled_predicate`，`risk_level=medium`）与
  `generate_report` 的显式工件通道（`ToolMeta.extra["artifact"]`）；执行器只对
  **显式载荷**落库并发 `artifact` 事件（新增第 25 种 SSE 事件），普通工具结果的
  500 字符截断语义不变。4 个端点（`POST/GET /api/v1/artifacts`、详情、正文）沿用
  `chat:read|write` scope + `document:read` 权限；正文按入库 MIME 返回，文件名走
  RFC 5987 `filename*`。前端新增工件右栏（真实 API 列表 / 预览↔源码 / 版本历史 /
  下载），HTML/SVG **只在 `sandbox="allow-scripts"`（无 same-origin）iframe** 中
  渲染，并补齐 zh/en/ja/fr 四语词条。
- **对方红线变更事实台账（竞品批次六）**：合同核验案件详情新增对方 DOCX 红线上传与逐条事实台账
  （迁移 `040_inbound_redline_ledger`，新增 `review_redline_submission` / `review_redline_row` 两表）。
  后端用 `zipfile` + `defusedxml` 在内存中确定性解析 `w:ins`/`w:del`/批注，20 MB/2000 行/4000 字硬上限；
  moves、格式修订、嵌套修订等无法无损表达的结构显式入表为 `unparsed` 并附原因码，超限标 `partial`，绝不静默丢弃。
  原文 DOCX 按 `{org}/{case}/{submission}.docx` 存 MinIO，无下载端点；每行固定 `text_provenance='counterparty_docx_ooxml'`，
  哈希覆盖原始字节与精确解析文本。4 个端点（上传/列表/台账/乐观锁 disposition）沿用案件 ACL 与 RBAC，
  跨租户 404、归档只读、`REVIEW_REDLINE_CONFLICT` 409；台账 append-only，disposition 只写 id/状态到同事务审计，
  绝不写条款文本或作者姓名。前端在案件详情导出历史下方嵌入台账面板（上传/批次选择/筛选/before→after/关联/处置）
  与 zh/en/ja/fr 四语词条，永久免责声明：**只记录文本变化事实，不构成法律意见**。
  台账响应同时回传整批解析告警 `parse_warnings` 与截断标记 `has_truncation`，前端在面板中提示原文解析是否触及上限；
  乐观锁冲突返回 409 `REVIEW_REDLINE_CONFLICT` 时携带 `current_lock_version`，应重新读取台账再以最新版本号重试。
- **bad case → 检索评测用例（竞品批次五）**：搜索页结果状态栏新增「保存为评测用例」，
  把本次 query 与「本该命中的文档」直接存为 `RetrievalEvalCase`（`POST /api/v1/knowledge/eval/cases/capture`）；
  与 `POST /eval/cases` 共用同一条 `retrieval_eval_service.create_case`，复用组织隔离、
  viewer ACL 金标校验与审计，只接受本组织、已索引启用且可见的文档。组织内「同 query +
  同金标集合」去重：重复保存幂等返回既有用例（响应 `created=false`），并发由
  `(organization_id, dedup_key)` 唯一索引兜底；更新成与另一条重复的内容返回 409
  `EVAL_CASE_DUPLICATE`。迁移 `038_eval_case_dedup` 只加可空 `dedup_key` 列与唯一索引，
  不回填/不删除历史行。前端四语词条、弹窗内期望文档勾选 + 组织文档补充。
- **合同审查模板/Playbook 可编辑库 + 版本 diff（竞品批次五）**：新增组织级
  `review_template` / `review_template_version`（迁移 `038_review_template`）。
  模板头可改名/说明/归档；每次保存生成**不可变版本**（`items_json` +
  `payload_sha256`，编辑=新增版本，旧版本永不改写）；版本支持列表、查看与
  **只读 diff**（按 item key 对齐、关键词按集合语义）。四个内置核验项（付款
  期限/起算/验收/例外）由确定性抽取器固定，模板只能追加自定义项 —— 模板编辑
  不会改变判定算法。建案可选用模板版本（`template_id` / `template_version_no`），
  规则仍固化为既有不可变 `ReviewRuleSet` 快照；模板后续编辑/归档不影响历史
  案件。归档是唯一终态（**不提供物理删除**），组织删除守卫已纳入两表。
  `/reviews/templates` 10 个端点，前端新增模板库列表页、版本历史与只读 diff
  视图，并在建案弹窗中提供模板版本选择（zh/en/ja/fr）。
- **会话 Fork / Seed / 谱系（#476）**：新增 `POST /api/v1/sessions/{id}/fork`
  与 `GET /api/v1/sessions/{id}/lineage`。fork 只能落在已结算轮次（前缀以
  assistant 结尾或为空；assistant 中间消息 / 开放轮次 409），复制前缀消息并
  在子会话内重新编号 `seq`；`ChatSession` 增加 `parent_session_id` /
  `root_session_id` / `fork_point_message_id` / `fork_reason` 谱系字段，
  `ChatMessage` 增加会话内单调 `seq`（唯一约束，存量按 `created_at,id` 回填）。
  子会话使用独立记忆命名空间（`session:<id>`，默认不复制母记忆，可选 `seed`
  种子）；`include_checkpoint` 可深拷最近一个已结算 checkpoint 为新
  `PAUSED` 任务（可 resume，`run.fork_origin` 记录来源；待审批/执行中工具拒绝）。
  `Idempotency-Key` 幂等、单次复制 2000 条上限、跨组织/越权 404、操作审计。
- **首页首屏「开始做事」与注册后 4 步引导（#416）**：首页第一屏改为
  「新对话 / 上传文档 / 创建 Agent」三入口 + 最近会话列表，统计卡整体下移
  （不删除）；新用户首页展示 4 步清单（连模型 → 建知识库 → 传文档 → 首次问答），
  完成态优先由服务端真实数据推导（新增只读端点
  `GET /api/v1/monitoring/llm-status`），可跳过且跳过不消失——清单折叠为常驻
  入口，刷新/重登后仍可再次查看。

### Removed

- **死设定清理**：个人设置页移除「API Key 管理」（个人 API Key 无消费方）；
  工作流编辑器移除「LLM 配置」入口与「使用全局配置」开关（执行引擎从未消费，
  节点级 → 引擎配置 → `.env` 的回退行为保持不变）；设备管理移除仅写
  localStorage 的「信任此设备」假开关；聊天请求不再携带后端从未读取的
  `payload.systemPrompt` 字段。

### Deprecated

- `POST/DELETE /api/v1/users/api-key`：UI 入口已移除，端点保留一个 minor 后删除。
- `/api/v1/llm-config` 全部操作：工作流全局配置入口已移除，端点待统一
  Provider 层落地后删除；期间调用方不应新增依赖。

### Changed

- **搜索接口 `search_mode` 真正生效（#225）**：`POST /api/v1/knowledge/search` 的
  `search_mode`（hybrid/vector/keyword）此前被调用链静默丢弃、实际恒走自动路由，
  现在**非空时强制本次请求的检索臂组合**（缺省保持自动路由，行为不变）。响应同名字段
  回显**实际生效**的模式——连带一处行为变更：**缺省请求且查询命中 simple 档时，
  回显由恒定的 `hybrid` 改为 `keyword`**（与真实路由一致；前端只消费 `results`，不受影响）。
- 检索缓存按模式分域：显式模式的精确缓存与自动路由互不可见，且不读写语义缓存
  （「换个模式再试」不会经缓存取到另一模式的结果）。
- 请求字段 `search_type`（从未在 schema 中存在、一直被解析器忽略）从文档中移除；
  前端搜索页改用 `search_mode` 并新增「自动」（默认）选项。

## [1.22.1-rc.1] - 2026-10-05

> **预发布（pre-release）**。本版的主体是**依赖大版本升级与 CI 加固**，没有面向产品的新功能。
> 之所以先走 RC 而不是直接标稳定：三个大版本里有**运行时依赖**（markdown-it、katex 渲染插件），
> 而自动化测试只能证明「类型正确、能构建、单测通过」，**证明不了渲染效果**。
> 确认无误后再标 1.22.1 稳定版。

### Changed

- **markdown-it 14 → 15**（运行时依赖）。破坏性变更只有一处：v15 起默认导出是
  `MarkdownItCallable`（一个 `const`，为兼容不带 `new` 的旧写法而包了一层），
  **只有值、没有类型含义**，`MarkdownIt` 作为类型改为仅具名导出。已去掉显式类型标注，
  让 TS 从 `new` 的构造签名推断。**markdown 渲染效果建议实测确认。**
- **换用 `@vscode/markdown-it-katex` 替代已停维护的 `markdown-it-katex`**。
  后者有 high 级 XSS 公告 `GHSA-5ff8-jcf9-fw62`（影响全部版本、**无补丁版本**），
  此前只能靠 DOMPurify 缓解 + 允许清单豁免。换成 VS Code 在用的维护分支后，
  **漏洞从根上消失**，允许清单随之从两条减到一条。新包自带类型定义，
  顺带删掉了手写的类型 shim 与那条为适配老包（它依赖 2017 年的 `katex ^0.6.0`）
  而存在的 `overrides`。**数学公式渲染效果建议实测确认。**
- **vitest 4 → 5**（含 `@vitest/coverage-v8` 5、`@types/node` 20 → 22）。
  这三个必须一起升：`coverage-v8@5` 的 peer 要求 `vitest@5`，`vitest@5` 要求
  `@types/node >= 22`。`@types/node` 的跳跃改变 Node API 类型签名，已用 vue-tsc 全量确认。
- **pytest 8 → 9**。仓库约束原本钉在 `<9.0`，而修复 medium 级 tmpdir 漏洞
  （`GHSA-6w46-j5rx-g56g`）必须跨大版本。已实测 612 个测试在 pytest 9 下全部通过。
- **依赖错位修复**：`markdown-it` 曾被误置于 `devDependencies`（运行时依赖）。
  当前 CI 下不暴露（`npm ci` 装全量 + Vite 构建时打包），但任何 `npm ci --omit=dev`
  的部署都会挂。已移回 `dependencies`。

### Added

- **PR 自动截图**（`screenshots.yml`）：改动 `frontend/**` 的 PR 会自动抓取登录页 /
  仪表盘 / 对话页并发到 PR 评论。脚本自带 dev server 与 API 打桩，**不需要后端**；
  图片托管在独立的 `screenshots` 分支（不占用 PR 正文、不留悬空 blob 链接、只保留最近 20 次）。
- **E2E 冒烟**（`frontend-e2e` job，4 条用例）：未登录跳转 / 登录页渲染 / 空表单校验 /
  登录成功全流程。纯前端 + `page.route` 打桩，不需要后端与数据库。
  做成**独立并行 job** 而非塞进前端单测 —— 后者会把关键路径从约 78 秒推到约 180 秒。
- **抓图断言**：截图脚本现在会比较当前 pathname 与目标路径，被重定向（拍到登录页）即失败。

### Security

- **Dependency Review 的 scope 收紧到 `runtime + development`**。默认只含 `runtime`，
  而本仓库 4/6 个 high 级漏洞源自 `devDependency`（eslint 工具链）——
  按默认配置，最该被拦的那一类恰好不在门禁范围内。
- **`fail-on-severity: high` 阻断经实测验证**：加入已知有漏洞的运行时依赖时该 job 确实失败。

### Notes

- 当前允许清单仅剩一条：`braces <= 3.0.3` 的 DoS（**最新版即受影响版，官方无修复**，
  且仅在构建/lint 期使用）。豁免理由写在配置注释与 `docs/ci-charter.md` 里。
- 根因链：`main` 落后 `develop` 曾导致 Dependabot 显示 92 个告警而实际只有 6 个 ——
  告警基于默认分支计算。本版发布后该偏差消除。

## [1.22.0] - 2026-10-05

### Security

- **工作流检索节点可跨租户读取知识库**（P0）。`tool_search` 节点的 `organization_id`
  取自**请求体** `input`，而执行端点只校验工作流归属 —— 任意登录用户 POST
  `{"organization_id": 42}` 即可读取其他组织的知识库内容，省略该字段则读 1 号组织。
  现改为由服务端注入调用者所属组织，客户端传值一律忽略。
- **组织域接口只校验权限、不校验成员身份**。`role` 是用户表上的**全局**字段，
  因此任一租户管理员（`role="admin"`）可跨组织读写删其他组织的数据。
  现为非超管必须 `current_user.organization_id == org_id`。
- **`get_document_for_user` 移除 `role != "admin"` 旁路**（契约变更）。该条件让
  任一租户管理员可读其他组织的文档。超管的跨组织访问不受影响。
  原有的 `test_admin_crosses_org_boundary` 断言的正是该越权行为，已改写为
  `test_tenant_admin_does_not_cross_org_boundary` 并补同组织放行的对照用例。
- **"无组织"被静默当作 1 号组织**。注册产生的 `organization_id=None` 用户，
  在 `current_user.organization_id or 1` 的兜底路径下会获得 1 号组织的读写权限。
  现改为 fail-closed（403）。
- **`execute_sql` 的列白名单与租户过滤均可绕过**。旧实现只要求每个 select 表达式中
  **有一个**标识符命中白名单，且只要查询里出现 `organization_id` 字样就跳过过滤注入。
  现要求全部标识符命中、函数名走白名单，且仅在等值限定为调用者组织时才跳过注入
  （`OR` 放宽与 SELECT 投影伪装两种绕过已封堵）。
- **代码沙箱可经 `string.Formatter().get_field()` 逃逸至 RCE**。AST 检查看不到
  字符串字面量内部的属性访问。现封禁 `format`/`format_map`/`Formatter` 家族并扫描
  字面量中的 dunder。
- **用户删除与审计日志缺少组织校验**；补齐后与兄弟端点一致。

### Added

- **`integration` job**（`ci-fast.yml`）：`needs: [backend-tests, migration-mysql]` +
  `if: push && refs/heads/develop`。语义是「integration 永远验证一个已通过快速门禁的
  develop 提交」。**此前 179 个集成测试从未在 CI 中运行过**（nightly 在第一步即失败，
  后续被 skip）。
- **`dependency-review.yml`**：只审查本 PR 新增/升级依赖的已知漏洞，`high+` 阻断，
  scope 为 `runtime + development`（默认只含 runtime，而本仓库 4/6 个 high 源自
  devDependency）。
- **`docs/ci-charter.md`**：CI 章程，写明各门禁职责、边界、以及"新增检查必须验证
  fail-closed"的硬规则。
- **`ci-hygiene.yml`**：commitlint（只校验 PR 新增提交）、PR 自动打标签、冲突标记检测。
- **`docker-build.yml`**：容器相关文件变更时才构建（此前占 nightly 墙钟的 99%，
  且每天无条件重跑）。

### Changed

- **`ci-nightly.yml` 由每天改为每周一**，定位调整为「环境漂移检查」；其 `checkout`
  显式指向 `develop`（`schedule` 只在默认分支触发的平台语义）。
- **pip 全面换 `uv`**（`ci-fast` 三处 + `ci-nightly` 一处）。`security` job 有意保留
  pip：它没有 `setup-python`，`--system` 的锚定方式不同且与 `pip-audit` 行为耦合。
- **覆盖率门禁收口**：`fail_under` 从 `pyproject.toml`（全局）移到使用点
  （`--cov-fail-under=42` 只加在 backend-tests 的 3.12 腿）。全局设置会让只跑
  `tests/integration/`（约 32%）的 integration job 误报失败 —— 尽管 179 个测试全过。
- 依赖更新：axios、redis、pypdf、pyjwt、python-jose、aiosqlite、vue-i18n 等。

### Fixed

- **agent 核心 13 处「架构存在但运行时不生效」的接线断点**：
  - `executor` 向 `AgentEvent` 传了不存在的关键字 `reflect_result`，任何工具失败都会
    抛 `TypeError` 并被外层 `except` 吞掉，模型收到的是 Python 报错；
  - **重试机制整条是死代码**：`error_type` 从未被赋值，策略恒落到 `unknown → fatal`，
    首次失败即跳 fallback，`max_retries`/退避/重试提示全部不可达；
  - `ContextEngine` 被实例化但 `fit()` 从未调用，上下文压缩从未运行；且其
    `_truncate_messages` 用字符数换算 token 预算，每轮必然超支；
  - `ReflectionResult` 被丢弃（异步生成器不允许 `return` 值），`retry_step_id`
    既未进事件也未使用，loop 中的重试分支从未触发；
  - `plan_goal` 被 `plan_id` 覆盖，所有目标感知的 LLM 评估都在评判一个随机 hex id；
  - 条件路由 `_should_continue_execution` 恒不可达；工作记忆跨轮次污染下游提示词；
    并行步骤在客户端断开时不取消；`ExecutorAgent` 以空参数调用工具；
    `web_search` 的阻塞调用冻结事件循环。
- **RAG 管线**：重排器拿到空文档文本；语义分块超长时截断而非切分（静默丢内容）；
  子查询合并去重键恒为空；检索缓存与答案缓存共用命名空间导致空回答。
- **CI**：`pip-audit` 结构校验把正常报告判成"工具失败"；`pytest.ini` 遮蔽
  `pyproject.toml` 导致 markers 失效；`requirements.txt` 缺 `sqlalchemy[asyncio]`
  导致 CI 无 greenlet；`conflict-markers` 首版恒绿（三点 diff 在浅克隆下 fatal，
  被管道 grep 的退出码掩盖）；`retriever.py` 的 SHA1 静态扫描告警。


- **CI：nightly 的 pip-audit 结构校验把正常报告判成"工具失败"**（`ci-nightly.yml`）。
  该校验内联在 workflow 里，并写死了「pip-audit 的 JSON 是顶层数组」这个假设；而 pip-audit 2.x
  实际输出的是 `{"dependencies": [...], "fixes": [...]}`。于是一份**结构完全正常、也确实扫出了
  漏洞**的报告被判为工具失败，Security Scan 长期红着却指向一个错误的原因——比不做校验更糟，
  因为它消耗掉排查者的信任。解析逻辑已移入 `backend/scripts/audit_report.py`（兼容两种顶层形态，
  未知形态按工具失败拒绝并打印实际结构），格式假设由 `tests/unit/test_audit_report.py` 用真实输出
  样本钉住。顺带修正两处：diagnostic 不再被 `2>/dev/null` 吞掉；摘要强制 UTF-8 输出
  （`$GITHUB_STEP_SUMMARY` 要求 UTF-8，而 stdout 被重定向时 Python 默认用 locale 编码）。
- **测试配置：`pytest.ini` 遮蔽了 `pyproject.toml`，导致 markers 全部失效**（issue #86）。
  pytest 的配置优先级是 `pytest.ini` > `pyproject.toml`，两份配置并存时后者被整体忽略，
  于是 `pyproject.toml` 里声明的 `unit` / `integration` / `slow` 三个 marker **从未生效**，
  且全仓没有一个测试使用它们——`-m` 过滤实际不可用。已删除 `backend/pytest.ini`，把
  `testpaths` / `asyncio_mode` / `filterwarnings` 三键与 markers 合并进 `pyproject.toml`
  （单一配置源），并新增 `tests/integration/conftest.py` 按目录自动给该目录下的用例
  打 `integration` marker。
  合并前后 `--collect-only` 逐项一致（裸跑 633 / unit 427 / behavior 40 / integration 156），
  `-m integration` 与 `-m "not integration"` 现可正确切分（156 / 477）。
- **认证：缓存恢复路径的认证决策被 `except Exception` 吞掉**（issue #85）。
  `auth_service.get_current_user` 中，「账号已被禁用」有意抛出的 `HTTPException(401)` 落在
  同一个 `try` 的 `except Exception` 里，被吞成「回退到数据库查询」——与那行「安全加固」注释
  声称的行为相反。最终响应仍然正确（数据库路径也会拦），但日志自相矛盾，且**任何未来加在
  这个 `try` 里的 `HTTPException` 都会被静默吞掉**。已在 `except Exception` 之前补
  `except HTTPException: raise`。
- **资源不存在 / 无权限时接口返回 500 而非 404/403**（issue #90）。
  `app/core/security.py` 的 `get_document_for_user` 抛的是 `HTTPException(404/403)` ——
  **状态码是对的**，但 `HTTPException` 不是 `AppError`。而调用方清一色只
  `except (AppError, NotFoundError, AuthorizationError, ...)` 放行，于是它落进各自的
  `except Exception` 被包装成 `AppError("...失败")` → **500**。表现是日志里记着
  「404: 文档不存在」而响应却是 500，自相矛盾。
  已改为抛 `NotFoundError` / `AuthorizationError`（`AppError` 子类），
  **一处修改覆盖全部 5 个调用点**（`documents.py:279,330,383`、`knowledge.py:312,519`）。
  回归测试 `tests/unit/test_document_access_guard.py` 断言的核心是**「异常类型必须是
  `AppError` 子类」而不是「状态码是 404」** —— 只有前者才能保证调用方的 `except` 接得住，
  后者正是漏掉的那一半。
- **认证失败响应契约：「用户不存在」与「账号被禁用」不再可区分**（issue #82 的 PR A）。
  此前同一件事有**三种答案**：DB 路径对用户不存在返回 **404** `"用户不存在"`、
  禁用返回 **401** `"账号已被禁用"`、而 `permission_required` 路径直接 **500**。
  OWASP Authentication Cheat Sheet 要求这两种情况返回同一个 generic 响应，
  否则构成 discrepancy factor —— 攻击者拿一个过期 token 轮询即可枚举有效用户 id。
  现统一为 **401 + 同一 `detail`（"认证失败"）+ 同一响应头**，区分只保留在服务端日志
  （`user_not_found` / `user_inactive`）。
  同时修正 `app/main.py` 的 HTTPException handler **静默丢弃 `WWW-Authenticate`**：
  它构造 `JSONResponse` 时没传 `headers=exc.headers`，导致 `auth_service` 里四处显式
  设置的响应头**一个都到不了客户端**，而 RFC 9110 规定 401 **MUST** 携带该头。

  **行为变更**：客户端若依赖「用户不存在 → 404」需同步调整。
  已核查前端 `src/`：**不存在**这种依赖（`404` 的用法只有两处，且都是死代码；
  也没有任何按 `detail` 文案判断的逻辑）。

  同一 oracle 在 `/auth/refresh` 还有一处（`auth.py` 用「用户不存在」与
  「账号已被禁用」两个不同文案），也已统一。修它时暴露出**同一 bug 类的第 5 处**：
  该端点的 `except Exception` 会把 `_auth_failed()` 抛出的 `HTTPException` 吞成
  `AppError("刷新令牌失败")` → 500，已一并补上 `except HTTPException: raise`。
  同时给 `AppError` handler 的 **401 响应补上 `WWW-Authenticate`** ——
  `AuthenticationError` 及其子类走的是这条 handler，此前同样没有该头。
- **`GET /knowledge/suggestions` 不可能返回 200**（issue #91）。
  端点声明 `response_model=SearchSuggestionResponse`，而该模型的 `query` 字段是必填
  （字段描述即「原始查询」），handler 的成功返回值里却只有 `success` / `suggestions`。
  于是**成功路径必然触发响应模型校验失败**
  （`ResponseValidationError: {'type': 'missing', 'loc': ('response', 'query')}`），
  被全局异常处理兜成 500 —— 该端点**没有任何一条路径能返回 200**，而 500 的成因
  （响应模型不匹配）在报错里完全看不出来。已按裁定补上 `"query": q`（回显原始查询串，
  与字段描述一致），**schema 未改**。
  回归测试 `TestKnowledgeSuggestions::test_get_suggestions_response_matches_model`
  直接拿端点自己声明的模型校验响应体。同文件原有的 `test_get_suggestions` 也一并修好：
  它只 override 了 `get_current_user` 而没 override `get_db`，请求在 `permission_required`
  依赖里就炸了，**从未跑到过 handler**（issue #83 的 mock 装配类问题），
  并非「一直红着」的合法红灯。

  回归（`tests/unit` + `tests/integration`）：基线 7 failed / 589 passed → 6 failed / 595 passed，
  失败集合逐条相同，多出的 6 个 passed 即本 PR 新增与修好的用例。
- **组织树查询对「认证主体不存在」无防护**（issue #82 的 5.2）。
  `organization_service.get_organization_tree` 直接解引用 `user.is_superuser`，
  `user` 为 None 时抛 `AttributeError` —— 与 `permission_service.py:30` 是同一类缺陷。
  **实测症状与 issue 描述不同**：方法体内的兜底 `except Exception` 把它吞成空树
  （`await get_organization_tree(db, None)` → `[]`），调用方拿到的是
  **200 + `data: []`** 而不是 500 —— 问题没变小，反而更难发现：
  **认证失败被伪装成一次成功的空查询**。
  已加显式守卫并抛 `AuthenticationError`（**401**）：401 而非 403，因为 403 的前提是
  「已认证但权限不足」，而这里根本不知道请求者是谁；401 而非空结果，因为本方法返回的
  正是**授权可见范围**（超管看全树），对未建立身份的主体回一个「成功的空结果」
  等于用一个合法业务响应回答认证问题。这与 PR A 刚统一的 401 契约一致
  （`_auth_failed()` 覆盖的第三种情形正是「主体无法建立」）。
  守卫**放在 `try` 之外** —— 放进 try 会被同一个兜底 `except` 吞掉，等于没抛。
  同时给调用方 `app/api/v1/endpoints/organizations.py` 的 `except Exception` 之前补
  `except AppError: raise`，否则 401 会被重新包装成 `AppError` → 500（与 issue #90 同一修法）。

## [1.21.0] - 2026-09-12

### Fixed
- **CI：迁移冒烟步骤的 shell 引号 bug**（`ci-fast.yml` / `ci-nightly.yml`）。`python -c "..."`
  内嵌了双引号，内层把外层字符串提前闭合，导致该步骤每次都报
  `SyntaxError: '(' was never closed`，自 2026-08-18 引入后从未通过。
- **Alembic 迁移链在真实 MySQL 上从不可用**——共 4 处独立缺陷，此前只在 SQLite 上验证过
  （SQLite 不校验外键目标表与 collation），因此长期假绿：
  - `001`：`users` 先于 `organizations` 创建，但前者外键指向后者 → MySQL 1824。已调整顺序。
  - `003`：`prompt_template_versions.prompt_id` 外键指向 `prompt_templates`，而该表只在 `005`
    创建，`003` 执行时并不存在 → MySQL 1824。已将该表定义移入 `003`。
  - `003`：revision id `003_add_prompt_versions_token_usage` 长 35 字符，超出 MySQL
    `alembic_version.version_num` 的 VARCHAR(32) → 1406。已改名为
    `003_prompt_versions_token_usage`（31 字符）。
  - `001`：downgrade 显式 `DROP INDEX`，MySQL 拒绝删除外键仍引用的索引 → 1553；且末尾
    `DROP TYPE IF EXISTS` 是 PostgreSQL 语法，在 MySQL/SQLite 上必然报错。已改为只删表，
    枚举类型仅在 PostgreSQL 下清理。
- **CI 的 MySQL 与生产配置不一致**（3780 的成因）。`docker-compose.yml` 的 MySQL 以
  `--collation-server=utf8mb4_unicode_ci` 启动，而 CI 的 service container 用的是 MySQL 8
  默认的 `utf8mb4_0900_ai_ci`——`backend/app/models/document.py` 曾为 documents/
  document_chunks/document_tags/tags 显式声明 `utf8mb4_unicode_ci`，与其余继承库默认的表
  混用即在字符串外键上报 3780。**CI 一直在测一个生产里不存在的配置。**
- **schema 定义缺少唯一来源**：`004`/`005` 逐表硬编码 collation，而 4 个模型又各自覆盖，
  迁移路径与 `create_all` 路径会因数据库默认值不同而分歧。现已统一收敛（见 Changed）。
- **B314：用标准库 `xml.etree` 解析用户上传的 DOCX 内嵌 XML**。改为 `defusedxml`，
  拒绝实体定义与外部引用，防住实体膨胀/XXE。
- **前端 4 个 lint 错误**（自 2026-08-04 起使 CI 常红）：
  `KnowledgeUploadPanel.vue` 直接修改 `uploadForm` prop（`vue/no-mutating-props` ×3，改为
  `:value` + `@update:value` 经 emit 更新，恢复单向数据流）；`useProfilePage.ts` 空 catch 块。

### Added
- **CI 新增 MySQL schema 门禁**（`ci-fast.yml` 的 `migration-mysql` job）。同一个 MySQL service
  上开两个库，覆盖**两条路径**：
  - `test_alembic`：`upgrade head` → 校验 → `downgrade base` → `upgrade head` → 再校验
    （round-trip，验证迁移可逆、可重建）
  - `test_create_all`：`init_db()` → 校验

  此前只验证 Alembic 会漏掉**生产实际走的 `create_all` 路径**，这是本次最大的覆盖缺口。
- `backend/scripts/check_schema.py`：
  - revision 校验改为**集合相等**（原先用 `scalar()` 只取首行，数据库里有多行 revision 时会漏检）
  - 新增 revision id ≤32 字符检查（MySQL 的 `version_num` 是 VARCHAR(32)）
  - 新增 MySQL collation 断言（所有表必须等于约定的 canonical collation）
  - 新增 `--report-columns`：打印模型与数据库的**列级漂移报告**（仅报告，不阻断）。
    首次运行即发现 5 张表存在真实漂移（如 `document_chunks.meta_data` vs 库里的 `metadata`）
  - 新增 `--create-all`：供未经过 Alembic 的库跳过 revision 校验
- **CodeQL** 工作流（Python + JavaScript/TypeScript，`security-and-quality` 查询集）。
- **workflow 自检**（actionlint）纳入 PR 门禁。
- CI 通用加固：`concurrency` 取消同分支过期运行、`permissions: contents: read` 最小权限、
  各 job `timeout-minutes`、`ci-nightly` 集成测试矩阵启用 `fail-fast: false`（此前一个 Python
  版本失败会取消另一个，导致结果不可见）。
- bandit 静态扫描纳入 nightly，阻断档位提升到 **Medium 及以上**（当前为 0）；依赖漏洞审计由
  `safety` 换为 `pip-audit`，并**区分「发现漏洞」与「工具自身失败」**——两者退出码都可能为 1，
  故按报告判定。判定条件是「**结构完整的报告**」而非「JSON 能解析」：工具失败时也可能留下
  合法但结构不对的 JSON（如 `{"error": ...}`），只查可解析性会把这类故障误判为正常结果。
  审计步骤的摘要以 `STATUS: ADVISORY ONLY` 开头，job 名也标注 `audits advisory`，避免绿色
  对勾被误读为"没有已知漏洞"。

### Changed
- **canonical MySQL collation 收敛为 `utf8mb4_unicode_ci`**（与 `docker-compose.yml`、
  `SETUP.md` 一致），并让三处强制它：
  - CI：MySQL service 用 `services.mysql.command` 传入与生产相同的 `--collation-server`
    （GitHub 2026-04 新增的 service container 覆盖能力，语义与 docker-compose 的 `command` 一致；
    actionlint 1.7.12 的 schema 尚未跟进，已用 `-ignore` 标注为误报）
  - 校验：`check_schema.py` 断言所有表的 collation
  - 运行时：`init_db()` 在 MySQL 上若发现数据库默认 collation 不符会打明确告警
- 移除 `app/models/document.py` 中 4 张表的逐表 collation 覆盖，并去掉 `004`/`005` 里冗余的
  硬编码——**全库统一继承数据库默认值**。这样迁移路径与 `create_all` 路径在任何数据库默认值下
  都产出一致的 schema（此前在非 canonical 的库上，`create_all` 会以 3780 直接崩溃）。
- 6 处 `hashlib.md5()` 显式标注 `usedforsecurity=False`（均为缓存键/指纹/ID 生成等非安全用途）。
- B102（沙箱 exec）/ B104（容器内 bind 0.0.0.0）×2 改为带理由的精确 `# nosec`，不做全局忽略。
- `mcp_bridge` 的文件系统 MCP 默认根目录由硬编码 `/tmp` 改为 `tempfile.gettempdir()`
  （Windows 上没有 `/tmp`）。
- `requirements.txt` 新增 `defusedxml>=0.7.1`。

## [1.20.0] - 2026-08-06

### Security hardening
- **Agent 沙箱**：`execute_python` 的 AST 检查拦截一切下划线前缀属性访问（封堵
  random._os.system 逃逸链，已实证），增加代码长度/输出上限；`execute_sql`
  拒绝 UNION/子查询/INTO OUTFILE，移除 users 敏感列，执行时自动注入
  organization_id 租户过滤（无组织上下文 fail-closed）。
- **工具授权**：/agent/chat 与 /agent/config 的 disabled_tools 由服务端
  强制合并黑名单（客户端无法重新启用 execute_python/execute_sql/mcp_call）；
  mcp_call 默认禁用且子进程环境变量白名单化（不再透传 os.environ）。
- **认证**：注册禁止自选 organization_id；update_user_role 限同组织；
  登录失败锁定（5 次/15 分钟）+ dummy bcrypt 消除用户枚举时序侧信道；
  refresh token 轮换 + 登出双吊销 + 禁用用户拒绝续期；WS 端点仅接受
  access token 且校验黑名单。
- **缓存一致性**：get_current_user 双路径校验 is_active；改密/角色/状态
  变更后主动失效用户 Redis 缓存（修复改密 24h 内必失败）；RAG 精确/语义缓存
  在文档删除/重建时按组织清理。
- **数据边界**：/files 代理按对象名前缀校验组织归属 + nosniff/attachment
  头；GraphRAG 图谱按组织分区（rag:graph:{org}）；workflow executions 增加
  归属校验；llm_config 写操作仅限管理员；知识库任务列表对无组织用户恒空。
- **PII 掩码链路重构**：检索上下文与 query 进 prompt 前统一掩码（占位符编号
  全局唯一），流式 chunk 出服务器前掩码，最终消息仅还原引用型占位符；
  身份证/银行卡正则修正（按真实身份证结构，避免互相吞并）。
- **前端凭证面**：WS token 移出 URL（改 subprotocol）；PWA 不再缓存 /api/*；
  KaTeX 嵌套依赖强制升至 0.16.28（消除 2015 版 XSS 向量）；手册页复用
  DOMPurify 净化组件；登出清理 user_info 等 PII。
- **API Key**：不再进入公共响应 schema 与 Redis 缓存，/me 仅返回掩码。
- /metrics 支持 METRICS_TOKEN Bearer 鉴权。

### Correctness & reliability
- organizations 四个写端点补 commit（修复静默数据丢失）。
- SQLAlchemy 恒假条件修复：通知未读 is_(False)、会话列表 is_(None)。
- 聊天历史取最近 10 条（原取最旧）；SSE agent 模式加载会话历史。
- SSE/WS 断连时取消孤儿 pipeline 任务（停止烧 LLM 费用）。
- 限流器 zadd 成员唯一化（修复同秒漏计）；token 计量改 ContextVar 隔离。
- 分块上传限制（单块 5MB、总块 ≤21）；/rag-eval-batch 上限 20 条。
- Kafka 消费者手动提交 + 消息类型防护；文档处理加 Redis 处理锁；
  create_task 全部模块级引用持有。
- Docker Compose：Redis 端口修正、默认凭据占位化、中间件端口仅本机绑定。

### Migrations
- 修复 001 外键列类型（String(36) → Integer，MySQL FK 3780 错误）。
- 新增 005 迁移补齐 15 张缺失表（RBAC/通知/工作流/审计等），
  alembic upgrade head 冒烟通过（SQLite 全链验证 26 张表齐备）。

### Testing
- 后端 tests/unit + tests/behavior：446 passed / 1 skipped。
- 新增 24 个安全回归测试（沙箱逃逸/SQL 租户过滤/PII 掩码/工具禁用合并等）。

## [1.19.0] - 2026-08-05

### Agent SDK learnings
- 新增轻量 JSON Schema 校验器 `schema_validation.py`。
- `ToolRegistry` 在工具成功返回后按 `output_schema` 校验输出，不匹配时返回 `validation_error`。

### Testing
- 后端 `tests/unit + tests/behavior`：422 passed / 1 skipped。

## [1.18.0] - 2026-08-05

### Agent SDK learnings
- 新增类型化 `RunContext`，Executor 在工具调用时构造并传入，工具可显式声明
  `run_context: RunContext`，对齐 OpenAI Agents SDK / Claude Agent SDK 的上下文传递方式。
- 新增 `docs/sdk_learnings.md`，记录从两个 SDK 学到的架构点与落地清单。

### Testing
- 后端 `tests/unit + tests/behavior`：416 passed / 1 skipped。

## [1.17.0] - 2026-08-04

### Frontend performance
- ECharts 改为 `echarts/core` 按需注册，charts chunk 从约 1MB 降到 528KB。
- highlight.js 使用 `lib/common`，markdown/highlight/katex 拆分为独立 chunk。
- 构建不再出现循环 chunk 和超过 800KB 的大 chunk 警告。

### Testing
- 前端 `vue-tsc --noEmit` 与 `vite build` 通过。

## [1.16.0] - 2026-08-04

### Ops and observability
- 指标实时计数改为按实例写入 Redis 并在读取时聚合，支持多实例部署下的请求数/错误数恢复。
- pre-commit 新增前端 `vue-tsc` 类型检查钩子。

### Testing
- 后端 `tests/unit + tests/behavior`：414 passed / 1 skipped。

## [1.15.0] - 2026-08-04

### Build and deployment
- 前端 `manualChunks` 改为按包名精确分组，消除 `vendor -> vue -> vendor` 循环 chunk 警告。
- `.env.example` / `.env.docker.example` 补充 `METRICS_LIVE_PERSIST_SECONDS`、`ENABLE_WORKFLOW_CODE_NODES`、`SANDBOX_MODE`。
- `docker-compose.yml` 为后端增加 Python 健康检查。

### Testing
- 前端 `vue-tsc --noEmit` 与 `vite build` 通过。

## [1.14.0] - 2026-08-04

### Metrics persistence
- 指标实时计数支持 Redis 持久化：请求计数、错误数、状态码分布会按 `METRICS_LIVE_PERSIST_SECONDS` 间隔写回 Redis，服务重启后自动恢复。
- 新增实时计数恢复单元测试。

### Testing
- 后端 `tests/unit + tests/behavior`：412 passed / 1 skipped。

## [1.13.0] - 2026-08-04

### Memory persistence
- Agent 记忆 API 在读取前从 Redis 加载，避免服务重启后读不到历史记忆。
- 清空和导入记忆后立即写回 Redis，保持 API 与 Redis 状态一致。

### Testing
- 后端 `tests/unit + tests/behavior`：412 passed / 1 skipped。

## [1.12.0] - 2026-08-04

### Observability and state
- GraphRAG 图谱支持 Redis 持久化：`build_graph_from_entities`、`clear` 后自动保存，查询前自动加载。
- `MetricsCollector` 快照支持 Redis 持久化，服务重启后仍可恢复历史趋势。
- 新增 GraphRAG 与 Metrics Redis 持久化单元测试。

### Testing
- 后端 `tests/unit + tests/behavior`：410 passed / 1 skipped。

## [1.11.0] - 2026-08-04

### Frontend architecture
- 将工作流编辑器的业务逻辑抽取到 `composables/useWorkflowEditor.ts`。
- `editor.vue` 从 1820 行降到 971 行，三个超大前端页面全部完成拆分。

### Testing
- 前端 `vue-tsc --noEmit` 与 `vite build` 通过。

## [1.10.0] - 2026-08-04

### Frontend architecture
- 将个人中心页面的业务逻辑抽取到 `composables/useProfilePage.ts`。
- `profile/index.vue` 从 1432 行降到 514 行，模板与脚本职责分离。

### Testing
- 前端 `vue-tsc --noEmit` 与 `vite build` 通过。

## [1.9.0] - 2026-08-04

### Frontend architecture
- 拆分知识库页面：上传面板、上传任务抽屉、文档详情/错误弹窗独立为组件。
- `knowledge/index.vue` 从 1119 行降到 904 行，新增 `KnowledgeUploadPanel.vue` 和 `KnowledgeDetailModals.vue`。
- 修复前端上传格式 accept 与后端支持的格式对齐（新增 `.csv`，移除 `.doc/.ppt`）。

### Testing
- 前端 `vue-tsc --noEmit` 与 `vite build` 通过。

## [1.8.0] - 2026-08-04

### Features and fixes
- 补齐用户管理后端接口：管理员创建用户、更新用户信息、重置用户密码。
- 前端用户管理新增初始密码字段，创建用户不再依赖不存在的 `/users/create`。
- 移除前端无效/死代码 API：`/chat/completions`、`PUT /knowledge/{id}`、GET `/knowledge/search`、批量删除会话。

### Testing
- 后端 `tests/unit + tests/behavior`：410 passed / 1 skipped。
- 前端 `vue-tsc --noEmit` 通过。

## [1.7.0] - 2026-08-04

### Security
- 工作流代码节点不再在进程内执行 Python；开启后必须通过 Docker 沙箱运行。
- 移除了进程内 `exec` 与受限 builtins 实现，代码节点现在只在容器内执行。

### Testing
- 后端 `tests/unit + tests/behavior`：409 passed / 1 skipped。
- 前端 `vue-tsc --noEmit` 通过。

## [1.6.0] - 2026-08-04

### Security and operations
- Agent 记忆 API 按用户命名空间隔离，`agent_id` 不再全局可读写。
- `/files/{path}` 资源代理对非公开对象要求登录；`avatars/` 和 `demo/` 保持公开。
- 移除 legacy `ci.yml`，CI 只保留 `ci-fast.yml` 与 `ci-nightly.yml`。
- 监控与限流改为纯 ASGI 中间件：`/metrics` 现在真正采集请求指标，限流在 `ENABLE_RATE_LIMIT=true` 时生效。

### Testing
- 后端 `tests/unit + tests/behavior`：409 passed / 1 skipped。
- 前端 `vue-tsc --noEmit` 通过。

## [1.5.0] - 2026-08-04

### Architecture
- 统一文档处理管线：`worker/doc_processor.py` 成为解析、分块、向量化、ES 索引的唯一实现，任务状态同步到 `knowledge_processing_jobs`。
- 知识库构建接口改为委托统一 Processor，移除三套并行索引逻辑。
- 聊天核心管线从 `api/v1/endpoints/chat.py` 下沉到 `services/chat_service.py`，路由层只保留协议编排。
- 新增统一文档授权辅助 `get_document_for_user`，文档查看/内容/下载/删除/重建共用同一组织校验。
- 增加文档处理端到端集成测试（默认跳过，`RUN_INTEGRATION=1` 时运行）。

### Testing
- 后端 `tests/unit + tests/behavior`：409 passed / 1 skipped。
- 前端 `vue-tsc --noEmit` 通过。

## [1.4.0] - 2026-08-04

### Security hardening and local usability

### Fixed
- 语义缓存改为按组织隔离，避免跨租户命中检索结果和回答。
- 会话写入增加归属校验，禁止向他人会话追加消息。
- 知识库搜索、建议、统计、重建、删除、任务事件补上组织归属校验。
- 文件分块上传增加 `file_hash/file_name` 合法性校验，修复路径穿越与 MinIO 对象残留。
- LLM API Key 在接口响应中掩码；Web 抓取增加 SSRF 防护。
- Agent 文档摘要/详情工具按组织过滤；`agent_api` 未配置 `AGENT_API_KEY` 时拒绝访问。
- 工作流接口按创建者隔离；工作流代码节点默认关闭，需设置 `ENABLE_WORKFLOW_CODE_NODES=true`。
- 上传格式与解析器能力对齐，补充 `.csv` 解析支持。
- Kafka 不可用时，文档上传与知识库重建自动切换为进程内处理。
- 修复 Windows 启动脚本对 `.venv` 和 worker 文件名的识别。
- 将开发数据库、向量存储、benchmark 产物等敏感/生成文件移出 git 跟踪。

### Testing
- 后端 `tests/unit + tests/behavior`：408 passed / 1 skipped。
- 前端 `vue-tsc --noEmit` 通过。

## [1.3.0] - 2026-06-28

### 重大功能: PaiAgent 工作流编辑器特性全量吸收

> **背景**: PaiAgent 是一个 Java/React 技术栈的开源 AI 工作流可视化编排平台（已作为参考项目研究）。
> 经过全面的功能对比分析，将其所有有价值的特性吸收到 DocMind 的 Vue 3 工作流编辑器中，
> 同时完全保留了 DocMind 原有的差异化优势。吸收完成后 PaiAgent 参考项目已删除。

### Added — 新增功能 (13 项)

#### 工作流编辑器 UI/UX 升级 (`frontend/src/views/workflow/editor.vue`)

1. **自动保存（500ms 防抖）**: 修改节点属性后自动保存到 Pinia store + 后端 API，
   用户再也不会因忘记点"保存"丢失工作。参考 PaiAgent `EditorPage.tsx` 的 `useEffect` + `setTimeout` 模式。

2. **动态节点面板**: 节点列表从 `GET /api/v1/workflows/nodes/definitions` 动态加载，
   API 失败时回退到硬编码列表。不再需要修改前端代码来新增节点类型。

3. **Skill 选择器**: LLM 节点属性面板中可以通过下拉框选择已学习的 Skill，
   将 Skill 指南注入到 LLM 的 system prompt。前端接入 `GET /api/v1/agent/skills`。

4. **工作流加载列表**: 工具栏"加载"按钮弹出 Modal 列表，浏览所有已保存工作流，
   点击加载到画布。参考 PaiAgent 的 `Modal + List` 模式。

5. **参数引用系统**: 参数支持"输入"（静态值）和"引用"（上游节点输出）两种模式。
   引用模式自动列出所有上游节点的可用输出字段。

6. **模板变量校验**: 保存前自动检查 prompt 中的 `{{paramName}}` 是否在已定义的参数列表中，
   未定义参数弹出警告。参考 PaiAgent 的 `validateTemplateParams` 模式。

7. **调试面板 emoji 升级**: 执行日志使用 🚀/✅/❌/📊 emoji 标记事件类型，
   Timeline 时间线自动着色。

#### LLM 全局配置系统 (`backend/app/api/v1/endpoints/llm_config.py`)

8. **多配置 per provider 的表格式管理**: 每个 LLM 供应商支持创建**多套**配置
   （如 OpenAI 的"国内代理"和"官方直连"），配置拥有唯一 ID、支持 CRUD、
   设默认（每供应商仅一个默认）。存储在 Redis Hash。

   API 端点:
   - `GET /api/v1/llm-config` — 列出所有配置
   - `POST /api/v1/llm-config` — 创建新配置
   - `PUT/PATCH/DELETE /api/v1/llm-config/{id}` — 更新/删除配置
   - `POST /api/v1/llm-config/{id}/default` — 设为默认
   - `GET /api/v1/llm-config/providers` — 列出支持的供应商
   - `GET /api/v1/llm-config/default/{provider}` — 获取供应商默认配置

9. **LLM 全局配置前端 UI**: `n-data-table` 表格式展示所有配置（供应商/配置名/API URL/
   模型/温度/默认标记），表格行内编辑/删除/设默认按钮，表单支持新建和编辑。

10. **LLM 节点全局配置引用**: 节点属性面板中"使用全局配置"开关 + provider 配置下拉选择器。
    参考 PaiAgent 的 `configId` 全局配置引用模式。

#### TTS 节点配置面板

11. **TTS 节点可配置**: 语音合成节点从"该节点暂无可配置项"升级为完整配置面板，
    包含: 15 种音色选择（Cherry/Serena/Ethan/Momo...）、语言类型、API Key、模型名称、
    输入输出参数列表。参考 PaiAgent 的 TTS 节点配置 UI。

#### 引擎类型选择器

12. **DAG / LangGraph 引擎切换**: 工具栏添加引擎类型下拉框（DAG 引擎 / LangGraph 引擎），
    保存/加载/自动保存时携带 `engine_type` 字段。后端已有双引擎支持，前端此前未暴露。

#### 通用 LLM 节点

13. **通用 `llm` 节点 + provider 下拉**: 新增 `llm` 节点类型，拖出后通过下拉框
    选择供应商（OpenAI/DeepSeek/Qwen/Step/Zhipu/AI平），替代原本每种供应商一种节点类型
    的硬编码限制。LLMNode 支持 `purple` 颜色。LLM 节点新增输出参数配置
    （name/type/description 列表）。

#### Curated Skill 系统 (`backend/app/agent/curated_skills.py`)

14. **SKILL.md 文件系统**: 支持人工编写 YAML frontmatter + Markdown 格式的 curated skill，
    放在 `skills/` 目录下，启动时自动加载。支持 `reference/` 子目录下的参考文档。

    API 端点:
    - `GET /api/v1/curated-skills` — 列出所有 curated skills
    - `GET /api/v1/curated-skills/{name}` — 获取详情
    - `GET /api/v1/curated-skills/{name}/references/{ref}` — 获取参考文档
    - `POST /api/v1/curated-skills/reload` — 强制重新扫描

15. **预置 ai-podcast skill**: 附带完整的播客脚本生成 skill，包含 SKILL.md、
    `reference/script-template.md`、`reference/voice-guide.md`，
    作为 curated skill 的参考实现。

### Changed — 已有功能改进

- **LLMNode.vue**: `color` prop 新增 `purple` 选项，支持通用 llm 节点
- **Workflow TypeScript 接口**: 新增 `engine_type?: string` 字段
- **CLAUDE.md**: 移除 PaiAgent 相关文档，更新为单项目结构
- **Router (`backend/app/api/v1/router.py`)**: 注册 `llm_config` 和 `curated_skills` 路由

### Stats — 数据统计

| 指标 | 变化 |
|------|------|
| `editor.vue` | 1115 → 1839 行 (+724, +65%) |
| 新增 Python 文件 | 3 个 (`llm_config.py` 313行, `curated_skills.py` 199行, `curated_skills.py` API 69行) |
| 新增 TypeScript 文件 | 2 个 (`api/llmConfig.ts` 49行, `stores/llmConfigStore.ts` 110行) |
| 新增 Markdown 文件 | 3 个 (`skills/ai-podcast/` 目录下的 SKILL.md + 2 refs) |
| PaiAgent 吸收完成度 | **15/15 项（100%）** |
| 后端单测 | **265 passed**, 0 failures |
| TypeScript | 6 个预存 error (v-for idx 类型)，0 个新引入 |

## [1.2.1] - 2026-05-24

### Fixed
- **Agent page crash**: Fixed `tools.value.filter is not a function` — API response nested `data` field was not properly extracted
- **Auth bypass**: Route guard now checks token expiry via `isTokenExpired()`, expired tokens are cleared and user is redirected to login
- **Error propagation**: Agent `onMounted` wrapped in double try/catch to prevent errors from bubbling through Suspense to ErrorBoundary
- **CSS `@apply` broken**: Converted all UnoCSS `@apply` directives in `Markdown.vue` to standard CSS (transformerDirectives was not configured)
- **API response parsing**: Fixed `response.data` vs `response.data.data` mismatch in agent view and config panel

### Changed
- **Agent parallel execution**: Independent plan steps now execute concurrently via `asyncio.gather` instead of sequential `for` loop
- **Page transitions**: Layout router-view wrapped in `<Transition name="page-slide">` with slide-up + fade animation (0.35s)
- **Login page animation**: Brand panel fades in from bottom (0.6s), form panel slides in with 0.15s delay, submit button has bounce hover effect
- **ErrorBoundary**: Now shows actual error details in collapsible `<details>` section; captures `window.onerror` and `unhandledrejection` events
- **Route guard**: Added `isTokenExpired()` check, `removeToken()` on validation failure, `sessionValidated` reset on logout

## [1.2.0] - 2026-05-24

### Added
- **PER Agent Architecture**: Upgraded from ReAct to Plan-Execute-Reflect (PER) with streaming event pipeline
  - 12 SSE event types: thinking, plan_start, plan_step, plan_complete, tool_call, tool_result, reflection, chunk, done, error, message, heartbeat
  - Lazy-initialized Planner/Executor/Reflector components
  - Quick-pass reflection for simple tasks, LLM-based reflection with fast-pass fallback
- **Deep Analysis Tools**: 3 new tools for document analysis
  - `extract_insights`: Entity, metrics, claims, structure extraction from documents
  - `cross_document_analysis`: Multi-document pattern analysis (common themes, differences, trends)
  - `generate_report`: Polished markdown report generation from analysis data
- **Total 25 registered tools** (up from 11): 7 analysis tools with tag-based categorization
- **Agent SSE in Main Chat**: Chat stream endpoint (`/api/v1/chat/stream`) now forwards all 12 agent event types when `useAgent: true`
- **Agent sources extraction**: `_extract_agent_sources()` parses search tool output for citation metadata

### Fixed
- **ES field mapping**: All tools now correctly use `chunk_text` instead of empty `content` field (5 files)
- **ES health check**: Single-node ES cluster (yellow status) now correctly reports "healthy"
- **Model name consistency**: All 9 instances of `deepseek-chat` corrected to `deepseek-v4-flash`
- **MinIO blocking**: Bucket check removed from synchronous `.client` property — no longer blocks event loop on startup
- **list_documents ID truncation**: Now returns full UUIDs instead of 8-char truncated IDs
- **cross_document_analysis**: Added filename-fallback lookup when document_id search returns empty
- **Frontend SSE service**: Expanded from 4 to 13 event types with typed event dispatch
- **Tool result synthesis**: Executor now synthesizes tool output into natural language via LLM

### Changed
- Agent SSE events use `data:` format (not named events) for consistent frontend parsing
- Frontend chat composable handles 8 agent event types with inline progress display
- Agent model dropdown now shows `deepseek-v4-flash` and `deepseek-v4-pro` (not deprecated `deepseek-chat`)

## [1.1.0] - 2026-05-17

### Added
- SQLite dev mode for no-Docker development
- Vite WebSocket proxy with SSE as default transport
- Agent mode toggle in main chat input
- Seed knowledge base with demo documents (architecture.md, python_tutorial.md)
- DuckDuckGo web search integration
- CJK analyzer fallback for Chinese text search

### Fixed
- Duplicate SSE event emission in Agent mode
- Agent response quality (raw tool output → natural language synthesis)
- ES CJK search with `cjk` analyzer (IK analyzer optional)
- Missing agent sources in SSE response
- Frontend HTTP error logging

## [1.0.0] - 2026-05-17

### Added
- **RAG Pipeline**: Full hybrid search (BM25 + KNN vector + RRF fusion) with Cross-Encoder reranking
- **Document Processing**: PDF, Word, Excel, TXT, Markdown parsing via LangChain + async Kafka pipeline
- **AI Chat**: WebSocket streaming with multi-turn context, citation-backed answers, response regeneration
- **ReAct Agent**: 11 built-in tools (search, analysis, code execution, translation, etc.) with SSE streaming
- **Knowledge Graph**: Force-directed graph visualization with entity extraction (7 categories)
- **Workflow Editor**: Visual DAG builder with LLM/API/Code/Condition nodes and real-time debugging
- **Agent Memory**: Short-term, long-term, and workspace memory with embedding-based recall
- **Authentication**: JWT-based auth with RBAC (User → Role → Organization) multi-tenancy
- **Monitoring**: Prometheus + Grafana dashboards, OpenTelemetry tracing, audit log
- **Internationalization**: Chinese, English, Japanese, French
- **PWA**: Offline support via service worker
- **Onboarding**: Empty state guides, demo data loading, 8 prompt templates
- **Infrastructure**: Docker Compose (MySQL, Redis, ES, Kafka, MinIO), multi-stage builds

### Architecture
- `backend/`: FastAPI async backend with SQLAlchemy 2.0, Alembic migrations
- `frontend/`: Vue 3 + TypeScript + Naive UI + Pinia
- `agent/`: ReAct loop with tool registry, context engine, skill learning
