# MFA 强制与通知可靠性（批次七十八）

本文件是组织级 MFA 强制、管理员 MFA 重置、邮件 outbox 自动排空与通知偏好
的**语义契约**（代码真源见文中路径）。面向部署者与安全评审。

## 1. 组织级 MFA 强制（`organization_settings.require_mfa`）

- 组织管理员通过 `PUT /api/v1/organizations/{id}/settings` 写入
  `require_mfa`；所有变更经 `update_organization_settings` 审计。
- 开启后，**未启用 MFA** 的成员仍可用密码登录，但只得到**受限会话**：
  access/refresh token 带 `mfa_enrollment_required`，`user_info` 同步标记。
  受限会话只能访问：
  - `GET /api/v1/auth/mfa/status`
  - `POST /api/v1/auth/mfa/enroll`
  - `POST /api/v1/auth/mfa/verify`
  - `GET /api/v1/auth/me`、`GET /api/v1/users/me`
  - `POST /api/v1/auth/logout`

  其它业务 API 返回 403 `MFA_ENROLLMENT_REQUIRED`。前端登录/SSO 成功后跳转
  `/mfa-setup` 强制绑定页。
- 完成绑定后，限制由请求门禁按 **DB 实时状态**解除（同一受限 token 立即
  可用），无需重新登录；未完成前刷新 token 仍保持受限。
- **关闭开关同样实时解除**：门禁不只看 token claim，而是重读当前组织策略；
  关闭 `require_mfa` 后，已签发的受限 token 立即恢复业务访问。
- **策略上线前的旧 token 同样受门禁约束**：HTTP 业务请求不再以 token 是否
  携带 `mfa_enrollment_required` claim 为前提，而是对**所有** JWT 业务请求
  按 DB 实时策略重新判定；因此策略开启前签发、无 claim 的 access token
  也会在下一个请求被 403 `MFA_ENROLLMENT_REQUIRED`（不再存在 claim 窗口）。
- **多组织**：判定覆盖主组织 + `user_organization` 成员关系 + 组织角色关联；
  任一关联组织强制 MFA，即约束该用户（不只 primary org）。
- **所有认证面同口径**：HTTP 业务 API、WebSocket 握手
  （`authenticate_ws`，close 4001 + `MFA enrollment required`）与可选鉴权
  端点（`optional_current_user`，如 `/files` 代理）都会拒绝受限会话；
  受限用户完成绑定/策略关闭后自动放行。
- **关闭开关只解除强制，不删除任何用户 MFA**；已启用 MFA 的成员继续走
  TOTP/恢复码 challenge。
- 全局 `MFA_ENABLED=false` 是平台 kill switch：关闭时组织强制也不生效
  （运维必须明确知晓此优先级）。

### SSO 语义

企业 SSO（OIDC BFF）与密码登录共用同一 `_enforce_mfa_challenge`：

- 已启用 MFA 的 SSO 用户必须在 `POST /auth/sso/exchange` 携带
  `totp_code`/`recovery_code`，否则 401 `MFA_REQUIRED` 且一次性 code
  不被消费；
- 组织 `require_mfa` 且用户未绑定 MFA 时，SSO 兑换同样只签发受限会话。

### API Key 语义（明确策略）

`dm_` API Key 是**机器凭据**，不参与交互式 TOTP challenge（既有语义，本期
不改变）。因此：

- 组织开启 `require_mfa` **不会**吊销或阻止已存在的 API Key；
- 若组织要求「人机访问都必须多因子」，管理员应同时停用/轮换该组织的
  API Key（`/api/v1/api-keys` 管理面），或限制其在 MFA 完成前不可创建
  （后续批次可在创建端点加策略）；
- API Key 请求不会得到受限会话，也不受 `mfa_enrollment_required` 限制。

## 2. 管理员 MFA 重置（丢失设备）

`POST /api/v1/users/{user_id}/mfa/reset`（JWT 会话；需要
`credentials:manage` scope）：

- **权限门禁与管理员重置密码同口径**：必须持有
  `MANAGE_USER_ROLES`（OrgAdmin 默认具备）；同组织普通成员一律 403
  （`require_scope` 对 JWT 是兼容性 no-op，不能单独作为授权依据）。

- **组织管理员**只能重置本组织成员（主组织 + 可见组织并集都必须落在管理
  组织内）；跨组织/无组织目标 403。
- **平台超管**目标只能由平台超管重置；组织管理员重置平台超管 403。
- 可选 step-up：`MFA_ADMIN_RESET_STEP_UP_REQUIRED=true` 时必须提供管理员
  当前密码或管理员自己的 TOTP；提供错误凭据一律 400。默认关闭以兼容
  SSO-only 管理员。
- 重置删除 `user_mfa` 行（secret/恢复码清除），撤销目标用户全部登录会话，
  并写审计 `mfa_admin_reset`（不含任何 secret/恢复码）。
- 目标下次登录重新 enroll；组织 `require_mfa` 时进入受限会话引导绑定。
- 用户自助恢复码流程保持；无恢复码时使用本管理员重置流程。

## 3. 邮件 outbox 自动排空

- lifespan 在 **web** 入口启动后台循环；**worker 入口不进入 lifespan**，
  由 `app/worker/consumer.py` 的 `start_email_outbox_drain()` 在 Kafka
  消费进程内单独启动同一循环（`EMAIL_OUTBOX_DRAIN_ENABLED` 默认 true；
  `EMAIL_OUTBOX_DRAIN_INTERVAL_SECONDS` 默认 15s）。
- 领取：到期 pending 行 `SELECT ... FOR UPDATE SKIP LOCKED`（MySQL）+ 条件
  UPDATE + `claimed_until` 租约；**SELECT 与 UPDATE 两侧都校验租约**，
  SQLite 下条件 UPDATE 的 rowcount 同样保证只有一个副本领到同一行
  （并发 SELECT 到同一候选时，第二个 UPDATE rowcount=0）。
  投递失败按 `EMAIL_OUTBOX_RETRY_BASE_SECONDS` 指数退避，达到
  `EMAIL_OUTBOX_MAX_ATTEMPTS` 后 `failed`。
- **没有 SMTP 配置时保持 pending**：不累加 `attempts`、不标 failed、不打
  warning；按 `EMAIL_OUTBOX_NO_CONFIG_RETRY_SECONDS`（默认 300s）重查，
  配置补好后自动投递。`email_outbox_no_config_total` 计数用于观测。
- 进程崩溃后租约到期可重领（at-least-once；SMTP 不提供跨副本 exactly-once）。
- 指标：`email_outbox_claimed_total`、`email_outbox_sent_total`、
  `email_outbox_failed_total`、`email_outbox_no_config_total`、
  `email_outbox_drain_errors_total`。
- SMTP 主机 SSRF 校验（allowlist / 私网拒绝）沿用批次六十八实现。

## 4. 通知偏好（最小）

- 组织级：`organization_settings.email_notify_approval` /
  `email_notify_budget`（NULL/True=允许；组织设置更新审计）。
- 用户级：`user_settings.email_notify_approval` / `email_notify_budget`
  （NULL/True=接收；`PUT /user/settings` 变更写审计
  `update_notification_preferences`）。
- 生效值 = 组织允许 **AND** 用户允许；默认全部开启。
- 关闭只停止对应邮件；预算告警等既有站内通知保留，且预算告警还受既有
  `budget_alert_enabled` 总开关约束。**审批（WAITING_APPROVAL）目前只有邮件
  通道，不会创建站内通知**；计划审批/连接器失败/Agent 终态也未接入邮件。
- 四语（zh/en/ja/fr）界面文案见前端 locales。
