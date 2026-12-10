# IM 网关（飞书 / 钉钉 / Slack）架构说明（批次五十七）

状态：MVS 已实现；WeCom/Telegram、token 级流式、飞书交互卡片不在本批范围。

## 1. 平面与工作单元

- **控制面**：`POST /api/v1/im/{provider}/{channel_id}/events` 只做限流、body
  上限、验签/解密、幂等登记，然后 **202** 返回；不在请求内跑 Agent/外呼。
- **执行面**：`im_gateway_service.poll_loop()`（web/worker 入口启动）领取事件、
  解析绑定、复用 `AgentService.chat` 的 durable 会话，生成最终回复后进入回复
  发送阶段。
- **状态面**：MySQL 三张表（迁移 071）为唯一真源；Redis 只做限流/幂等/nonce
  快路径（不可用时降级 DB 唯一约束）；无新增 Kafka topic。
- **观测面**：事件行记录 `status/attempts/reply_attempts/last_error_code/
  received_at/processed_at/reply_sent_at`；Prometheus 计数
  `im_inbound_events_total`、`im_reply_total`、`im_rate_limited_total`、
  `im_poll_errors_total`；审计 `receive_im_event`、`im_inbound_processed`、
  `im_inbound_unmapped`、`im_reply_delivered|failed`、`im_approval_decision`。

## 2. 状态机（`im_inbound_events.status`）

```
received ──claim──▶ processing ──Agent 成功──▶ replying ──send 2xx──▶ succeeded
    │                    │                          │
    │                    └─payload/Agent 失败──▶ replying(kind=error) ──send──▶ succeeded
    │                                               └─send 重试耗尽/不可重试──▶ failed
    └─不支持的事件类型──▶ ignored（终态，不回复）
```

- `processing` 租约超时（`IM_PROCESSING_LEASE_SECONDS`）可被重领；租约重领
  累计到 `IM_MAX_PROCESSING_ATTEMPTS`（默认 3）后诚实失败
  （`processing_attempts_exhausted`），绝不无限重跑 Agent/LLM；
- `replying` 按 `reply_next_attempt_at` 到点重领发送；发送租约超时也可重领；
- 每次领取轮换 `processing_token` 并 `lease_version += 1`；所有写回
  （`_enter_replying` / `_mark_failed` / `_finish_reply`）都带
  `id != processing_token` 条件，rowcount=0 的迟到写被丢弃（单写者不变量）。
- 终态：`succeeded`（回复已发送，明文/密文正文清空）、`failed`（处理或发送
  终态失败，payload/回复清空）、`ignored`（事件类型不处理）。

## 3. 幂等与副作用边界

| 副作用 | 幂等键 | 说明 |
|---|---|---|
| 入站事件登记 | DB UNIQUE `(channel_id, event_id)` | Redis SET NX 仅快路径；终态重复请求不重放副作用 |
| 飞书签名 nonce | Redis `im:nonce:{channel}:{nonce}` NX EX 600 | Redis 不可用降级为时间窗 + event_id 幂等 |
| 最终回复发送 | `event.id`（飞书消息 API `uuid`） | 飞书原生去重；Slack/DingTalk 无幂等键，靠单发租约 fencing + **领取前**发送上限判定把重复窗口限制在“发送成功后、写回前崩溃” |
| 绑定/渠道写入 | 组织内唯一约束 | `(org, provider, name)`、`(channel, tenant, chat, user)` |

**已知边界**：Slack/DingTalk 的 at-least-once 发送在“provider 已收、进程在写回
`succeeded` 前崩溃”时会重复发送一次；不伪造“恰好一次”。飞书用 `uuid` 消除该
窗口。

## 4. 租户 / ACL / 绑定

- 所有渠道/绑定/事件查询带 `organization_id`；跨组织管理请求 404（不泄露
  存在性），同组织非管理员 403。
- `im_channel_bindings` 是外部身份 → DocMind 用户的唯一映射；绑定行组织必须
  等于渠道组织（处理时二次校验，跨组织绑定按“无绑定”处理）。
- **未绑定 / 未映射用户**：不调用 `AgentService.chat`、不返回任何正文，只发送
  双语绑定引导；事件行 `binding_status=no_binding|unmapped`，审计
  `im_inbound_unmapped`。未知外部用户绝不回退到“猜一个组织/用户”。
- 映射用户在处理时必须仍存在、`is_active` 且属于渠道组织（停用/移出组织按
  未映射处理，只回引导，绝不以他人身份代答）。
- 会话：确定性 `uuid5` 键（per_user 含用户；per_chat 不含用户、归属渠道服务
  账号），复用现有 `ChatSession`/`AgentService.chat`/`save_session_interaction`，
  不新增会话映射表或 `chat_sessions` 列。复用前校验会话的 `organization_id`
  与 `user_id` 必须与本次渠道/所有者一致；墓碑会话拒绝复活。per_user 为默认；
  per_chat 仅共享会话归属服务账号，工具 ACL 仍以映射用户执行。
- IM 入站不使用 API key/SSO：只认证 provider 签名 + channel 绑定。

## 5. Provider 协议（本实现口径）

- **飞书**：URL challenge（verification token 常量时间比较）；可选 Encrypt Key：
  请求体 `{"encrypt": ...}` = `base64(IV + AES-256-CBC(PKCS7(json)))`，
  key=`SHA256(encrypt_key)`；签名
  `sha256(timestamp + nonce + encrypt_key + raw_body)`（`X-Lark-*` 头，±300s）。
  事件 v2 `header.token` 匹配 verification token；渠道创建/更新/轮换后必须至少
  保留签名密钥或验证 Token 之一，否则所有入站 401（不接受无凭据事件）；只处理
  `im.message.receive_v1` 文本，剥离 mention 占位符。回复走
  `im/v1/messages`（tenant_access_token，`uuid=事件行 id`；API 基址必须是
  `open.feishu.cn` / `open.larksuite.com`）。
- **钉钉**：事件订阅（推荐）走官方回调加密：`verification_token` 存
  EncodingAESKey（base64 43 字符，解码 32B），`signing_secret` 存回调 Token
  （签名密钥）。请求 `{"encrypt": ...}` 用 AES-256-CBC（IV=AES key 前 16B，
  明文 `random16 + len4 + json + ownerKey`）解密；`msg_signature`/`timestamp`/
  `nonce` 来自头或 query，签名 = `sha1(sorted([token,timestamp,nonce,encrypt]))`
  十六进制（算法由钉钉协议固定为 SHA-1；代码 `usedforsecurity=False` 并附
  CodeQL 弱哈希抑制说明），±300s。`check_url` 挑战用同一密钥加密 `"success"` 并回
  `{msg_signature,timeStamp,nonce,encrypt}`。自定义机器人明文回调（无 encrypt）
  走 `timestamp` + `sign` 头 HMAC（secret=signing_secret 或 app_secret），
  机器人消息取 `sessionWebhook` 回复；发送前校验 URL 必须 https、默认端口
  443、无 userinfo/fragment，主机命中**精确** allowlist（`oapi.dingtalk.com` /
  `api.dingtalk.com` / `dingtalk.com`；不做后缀通配），路径落在官方路径树
  （`/robot/`、`/v1.0/robot/`）。路径迭代 percent-decode 至稳定：拒绝编码引入的
  点/斜杠/反斜杠（`%2e`、`%2f`、`%5c`、`%252e` 双层等）、`.`/`..`/中间空段、
  反斜杠与控制字符；再做 NFKC 归一，拒绝全角点/斜杠/反斜杠、点引导符与
  fraction/division slash lookalike，并拒绝分号 path params（`..;/`）与带空白
  包围的 dot 段（`..%20`）。用校验后的 scheme/host/port/规范化 path+query
  重建 URL 后再外呼，不跟随重定向。同一渠道的 `signing_secret` 在“事件订阅 Token”与“机器人回调
  secret”间二选一（文档边界）。
- **Slack**：`url_verification` 同步回 challenge（3s 内）；事件请求
  `X-Slack-Signature: v0=HMAC-SHA256(signing_secret, "v0:ts:"+body)`（±300s）。
  只处理 `app_mention` 与 DM `message`，忽略 bot/编辑/删除子类型；mention 剥离
  为单次线性扫描（无正则回溯/ReDoS）。回复优先
  `response_url`（精确主机 `hooks.slack.com` / `slack.com`），否则
  `chat.postMessage`；配置基址同样走精确 allowlist。
- 三者共同：body 上限、channel+IP 限流（先于验签，坏签名同样消耗配额）、
  验签失败 401 不落业务行、错误不泄露密钥/正文；SSRF 校验拒绝元数据/环回/
  任意外域/非 https/非默认端口/userinfo/fragment，本地假 provider 仅在
  `IM_HTTP_ALLOW_PRIVATE=true` 时允许 dev host。

## 6. HITL 审批

- Agent run 停在 `waiting_approval` / `waiting_plan_approval` 时，向频道发送
  审批通知：工具名、风险等级、**脱敏参数摘要**（敏感 key 打码、长串截断）、
  任务 ID 与深链 `{FRONTEND_URL}/agent?id=<task_id>`（前端既有深链契约）。
- **Slack 交互卡片**：审批通知为文本+深链，不发送 Block Kit 按钮；但提供
  `/api/v1/im/slack/{channel_id}/interactions` 回调面：验签 →
  (team, channel, user) 绑定必须映射到本组织用户 → 调
  `checkpoint.apply_approval_decision`（既有 CAS，重复应答 409、越权 403/404
  统一 403）。queue 模式在 CAS 后按 `/agent/tasks/{id}/approval` 同一路径重建
  owner/config 并入队 `approval_resume`（否则 RUNNING 任务悬空）；入队失败
  Redis 不可用 503、配置损坏 422。inline 模式后台消费
  `resume_chat` 并把结果/下一个审批通知尽力回送 `response_url`。
- **飞书交互卡片未实现**（时间边界）：飞书渠道走深链；不暴露任何未验签的
  审批变更入口。后续若实现卡片，必须复用同一 CAS 与绑定校验。

## 7. 失败矩阵

| 场景 | 期望 | 证据 |
|---|---|---|
| 重复投递 | 不跑 Agent、不重复回复 | `test_im_gateway_service::test_mapped_event...`、API duplicate 用例 |
| 验签错误/过期/重放 | 401，不落业务行 | crypto/API 用例（bad sig、±300s、nonce replay） |
| Agent/LLM 失败 | 用户收到通用错误回复（不含内部异常） | `test_agent_failure_becomes_generic_error_reply` |
| 发送 5xx/429/网络 | 指数退避有界重试（默认 3 次）；领取前检查上限，崩溃重领不超发 | `test_reply_retry_*`、`test_reply_attempt_cap_enforced_before_send` |
| 发送终态失败 | `failed`，清空密文正文/payload | `test_reply_retry_exhaustion...` |
| worker 崩溃 | 租约超时重领，旧 token 写回被 fence | `test_stale_lease_token_cannot_write` |
| 未映射用户 | 只回引导，不跑 Agent | `test_unmapped_user...` |
| 跨组织绑定 / 停用或移出组织用户 | 按未映射处理，只回引导 | `test_cross_org_binding_is_ignored`、`test_inactive_mapped_user_*`、`test_mapped_user_outside_org_*` |
| 确定性会话归属碰撞 | 拒绝复用并失败 | `test_deterministic_session_*_mismatch_fails_closed` |
| 审批回调伪造/越权/重复 | 401 / 403 / 409 | API 交互回调用例 |
| 迁移失败/回滚 | 单 head 071，可 downgrade 仅删三表 | `test_im_gateway_071_migration` |

## 8. 数据与迁移

迁移 `071_im_gateway`（down_revision=`070_mcp_lifecycle`）：

- `im_channel_configs`：组织级渠道；三类密钥只存 Fernet 密文，管理 API 只回
  `has_*` 布尔；唯一 `(organization_id, provider, name)`。
- `im_channel_bindings`：外部身份 → 用户映射；唯一
  `(channel_id, external_tenant_id, external_chat_id, external_user_id)`。
- `im_inbound_events`：outbox + 状态机；`(channel_id, event_id)` 唯一；原始
  body 与回复正文只存 Fernet 密文，终态清空；`processing_token`/
  `lease_version` fencing。
- 加密密钥：`IM_ENCRYPTION_KEY`（独立 Fernet key，`IM_GATEWAY_ENABLED=true`
  时 fail-closed，且不得与 JWT/WEBHOOK/SSO key 复用）。
- 默认关闭：`IM_GATEWAY_ENABLED=false` 时入站/管理端点 404、poll 不启动，
  既有路径零扰动。

## 9. 测试与性能证据

- 后端：`tests/unit/test_im_gateway_crypto.py`、
  `tests/unit/test_im_gateway_service.py`、
  `tests/unit/test_im_gateway_071_migration.py`、
  `tests/unit/test_im_gateway_config.py`、
  `tests/api/test_im_gateway_api.py`。
- 前端：`src/components/organization/__tests__/imGatewaySection.test.ts`。
- 入站 ack P95（本地伪 provider）与回复重试边界见
  `_scratch/batch57_report.md`。
- 变异验证：`_scratch/b57_mutation/` 下逐项执行并记录 RED。
