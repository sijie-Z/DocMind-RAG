# 决策记录（decisions）

本目录存放**设计决策与排查结论**，回答「为什么是这样」（Why），对应 `docs/` 其余部分回答「是什么」。

## 为什么会有这个目录

仓库此前**没有任何决策记录**。一个具体后果：`app/core/security.py:81` 那句
「必须先从数据库 reload 一下，确保 `is_superuser` 状态是最新的」——
`git log -S` 显示它自 **2026-04-29 初始提交**就存在，**没有记录任何理由**，
也没有 ADR 目录、设计文档或讨论记录可供追溯。到 2026-09 排查认证边界时，
只能靠代码反推意图。

这个目录是为了不再重复这件事。

## 与 git 历史的分工

- **git commit / PR** 回答「改了什么」——适合代码级、自解释的改动。
- **本目录**回答「为什么这么选、当时考虑过什么、哪些方案被否决了、哪些结论是推导而非实测」——
  这些在 commit message 里会被压扁，在 issue 里会被时间线冲散。

## 现有文档

| 文件 | 内容 |
|---|---|
| `2026-09-22-auth-failure-contract.md` | 认证失败响应契约：用户不存在 vs 账号被禁用为何必须不可区分；RFC 6750 / 9110 / 8725 与 OWASP 依据；前端影响核查；**明确标注了哪些是推导、哪些是实测** |
| `2026-09-22-backlog-and-execution-plan.md` | 一次外部审阅的**完整裁定**（认证缓存架构选路线 A、测试不搞全量真集成化、Dependabot 逐个 rebase、Release gate）+ 执行顺序 |
| `ADR-001-路线冻结.md` | **正式 ADR**（2026-10-19 批准）：C3=完整事件溯源（分阶段，A+ 轻量增强降为回退）/ 产品定位 A / per-org RBAC + 显式平台管理员 / 多实例就绪 / 组织=知识库；含被否决方案、硬前置与执行波次 |
| `2026-10-22-session-fork.md` | **ADR**（issue #476）：会话 fork 的边界语义（已结算轮次/assistant 中间消息 409）、记忆隔离与 seed、checkpoint 克隆取舍与降级口径 |
| `ADR-002-user-commands.md` | **正式 ADR**（2026-10-22，#475）：服务端命令与提示词模板的边界——无模型轮次执行、作用域/遮蔽、权限与多租户 fail-closed、并发锁的进程内边界、配置信任边界与回滚口径 |
| `ADR-007-sdk-jsonrpc.md` | **正式 ADR**（2026-10-23，#480）：API Key 存储（bcrypt + 前缀定位 + scope）、SSE 续传与调用者键隔离、双向 JSON-RPC dispatcher、stdio 身份与 stdout 纯净、被否决方案与残余风险 |
| `ADR-003-profiles-bundles-patch.md` | **正式 ADR**（2026-10-22，#479）：配置三层（profile/bundle/patch）与统一入口（web/worker/headless/sdk/acp）；合并优先级、`.env` 归环境层、键闭集与 secret 防护、回滚口径 |
| `ADR-004-hooks.md` | **正式 ADR**（2026-10-22，#474）：进程内 Hooks 扩展点——waterfall/serial 语义、7 个事件与真实插入点、失败策略与可观测、与 ToolRegistry 的分工、模块白名单/审批不可绕过、默认关闭与回滚 |
| `ADR-005-webhook-runtime.md` | **正式 ADR**（2026-10-23，#478）：入站 Webhook 的 Standard Webhooks 验签、Fernet secret、幂等状态机、DB outbox（SKIP LOCKED）与有界重试；含否决方案与对接/排查手册 |
| `ADR-006-terminal-pty.md` | **正式 ADR**（2026-10-23，#477）：容器持久 PTY（一终端一容器 + docker exec）、一次性 WS 票据、配额/回收/多 worker、Docker socket 威胁模型；含否决方案、实测与未验证项 |
| `ADR-008-acp-adapter.md` | **正式 ADR**（2026-10-23，#481）：ACP v1 stdio 适配器——方法面/能力声明、AgentEvent→session/update 映射、审批/取消与计划审批策略、stdout 纯净与身份注入、被否决方案与残余风险 |
| `ADR-009-docmind-v2-architecture-blueprint.md` | **正式 ADR**（2026-12）：DocMind v2 架构演进蓝图——统一 LLMGateway、Hybrid RAG（ES+RRF+独立 Reranker）、Kafka 主链路 + Redis Streams Lite/降级双模队列、持久化执行语义 v2、评测闭环与 Phase 0–4 实施路线图 |

两份文档是同一次排查的产物，**含大量 `文件:行号` 证据**，可直接复核。

## 写法要求（给后来者）

一份好的决策记录应当包含：

1. **结论**（放在最前，不要让人读到最后才知道选了什么）
2. **被否决的方案及否决理由**——这往往比结论本身更有价值
3. **依据**：规范原文 / 实测数据 / 代码证据，注明出处
4. **明确区分「实测」与「推导」**——推导的结论要写出推导链条，并说明它的前提在哪
5. **已知的不确定项**——写清楚哪些没验证，比假装都验证过更有用

> 反面例子见第一份文档的修订痕迹：它最初把「Redis 缓存 + 用户已从 DB 删除」
> 写成「最重要」的可达路径，后来实测发现该服务只做**软删除**（`users.py:903-904`
> 只设 `is_active = False`），该路径需要绕过 API 的手工硬删。**结论没变，但严重性
> 判断错了**——文档里保留了这次修正，而不是抹掉。
