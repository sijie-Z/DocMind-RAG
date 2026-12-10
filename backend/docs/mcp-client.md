# MCP client（动态外部工具接入）

> 配置真源 = DB（迁移 070）；`/api/v1/mcp/servers` + 前端 `/mcp-servers` 做在线
> 生命周期管理；旧 `backend/mcp_servers.json` 仅在 DB 为空时一次性导入。
> 安全边界：SSRF/DNS rebinding、TLS、stdio allowlist、密钥加密/掩码、出站审计。
> 代码：`backend/app/agent/mcp/`（config / client / mapping / manager / security / store）。

---

## 1. 怎么接一个 server

**推荐：** 登录后进入「MCP 服务器」页（或直接调 `/api/v1/mcp/servers`）：

- 平台管理员：可管理平台全局 server（`organization_id=NULL`）与任意组织；
- 组织管理员：只能管理本组织 server，以及全局 server 的**本组织策略**
  （启用/禁用 + 工具 allowlist，只能收窄）；
- 普通成员：只读看到可用 server 与工具名。

请求示例（HTTP streamable）：

```jsonc
POST /api/v1/mcp/servers
{
  "name": "weather",
  "transport": "http",              // stdio | http | sse
  "url": "https://example.com/mcp",
  "headers": { "Authorization": "Bearer ..." },  // 只写：响应仅返回 {字段名: "••••"}
  "enabled": true,
  "timeout": 30,
  "rate_limit": 10
}
```

创建/更新成功后 Manager 会在线建连并原子交换工具注册（无需重启 API）。
`POST /mcp/servers/{id}/test` 做一次有界连接 + 工具发现（错误脱敏）；
`POST /mcp/servers/{id}/reload` 重建单个连接，冲突 409、失败保留旧注册。

**旧 JSON 兼容：** `backend/mcp_servers.json` 不再删除；启动时仅当
`mcp_server_configs` 一条记录都没有、且一次性标记
（`mcp_config_meta.legacy_json_import_v1`）不存在时导入为平台全局配置
（`MCP_LEGACY_JSON_IMPORT=true`，默认开）。导入尝试过一次后即使管理员删光
所有 server 行也不会重复导入。DB 一旦有记录即为唯一真源。
`${VAR}` 只解析 `MCP_ENV_EXPANSION_ALLOWLIST` 内的非敏感部署变量；敏感值必须
写入加密 headers/env。

## 2. 传输覆盖度

| 传输 | 状态 | 说明 |
|---|---|---|
| stdio | ✅ 完整 | initialize 握手 / tools list+call / 通知（list_changed）/ ping / 崩溃检测 / 重连；子进程经官方 SDK 以 Job Object 管理（Windows 树杀） |
| streamable HTTP | ✅ 完整 | 同一套 SDK 客户端：session id、协议版本头、SSE 响应解析、`terminate_on_close` DELETE 收尾。测试用 `httpx2.MockTransport` 全协议演练 |
| HTTP+SSE（旧传输） | ⚠️ 兼容项 | `"transport": "sse"` 走 SDK `sse_client`，未写专项测试（2024-11-05 旧规范，新 server 用 streamable http） |

## 3. 运行语义（故障时的行为）

| 场景 | 行为 |
|---|---|
| 启动时 server 起不来 / initialize 失败 / 超时（≤10s） | 该 server 工具**不注册** + warning，**不阻塞**其他 server 与主启动 |
| 调用时 server 已死（进程退出） | 结构化失败 `unreachable`（`ToolResult.fail`），连接标记 dead；**下一次调用自动重连** |
| 单次请求超时 | `timeout` 失败；会话存活可继续用（SDK 会向服务器发 courtesy cancel） |
| 服务器返回 isError / JSON-RPC error | `api_error` 失败，附原文；**绝不伪装成功**（#301 诚实原则） |
| 参数不符合工具 inputSchema | 本地 `validation_error` 直接拒绝，不发远端 |
| tools/list_changed 通知 | 防抖后重拉列表，增量注册/摘除；刷新失败保留现状 |
| 命名冲突（与其他 server 或既有工具撞名） | 启动/刷新：首个注册者保留，后来者 warning 跳过；在线 reload：409，旧注册回滚保留 |
| 首次连接失败 | 有界重试（`MCP_CONNECT_RETRIES`，指数退避）；仍失败则状态 `not_connected` + 脱敏 `last_error` |
| 平台禁用后组织尝试启用 | 409 `platform_disabled`（组织只能收窄，不能扩大平台启用面） |
| 目标命中私网/回环/元数据 | 创建/连接前拒绝（平台管理员可对全局 server 显式 `allow_private_network`，元数据仍拒绝） |
| 出站调用 | 每次 `tools/call` 写 `mcp_outbound_audit`（server/tool/status/latency/error_code；不含参数/结果/密钥） |
| 后端关闭 | `mcp_manager.shutdown()`：先摘动态工具再关连接（含子进程树） |

## 4. 实现要点（改代码前先读）

- **owner-task 模式**：SDK（mcp 2.x, anyio）要求上下文在同任务进出；每个连接由专属 asyncio
  task 持有 `stdio_client`/`ClientSession` 的生命周期，其他任务只跨任务调 session 方法。
  在别的任务里 close/reconnect 会触发 anyio cancel-scope 楔死（已实测），别改。
- **错误码方言**：`MCPError` 的 code=-32000（Connection closed，SDK 合成）→ 标记 dead；
  -32001 → 超时；其余 code 是服务器真实响应（服务器活着）。
- **stdio 编码**：`encoding_error_handler="replace"` 防止 server 用 GBK 等本地编码写 stdout
  时整个会话以“无响应超时”暴死（本机踩过：`UnicodeDecodeError` 打断读取流）。
- **注册表侧**：全局 server 工具名为 `mcp__<server>__<tool>`；组织私有 server
  为 `mcp__o<org>_<server>__<tool>`（避免跨租户撞名）。非法字符归一为 `_`，
  >64 字符用 sha1 尾缀。tags=`["mcp","external","mcp:<server>"]`。
  **动态工具默认 `risk_level="high"`**（仅 MCP 注解 `readOnlyHint=true` 降为
  medium）——risky 审批模式必须覆盖外部工具；每工具 QPS（`rate_limit`）与
  超时（`timeout`）由配置约束，结果按 `MCP_MAX_RESULT_CHARS` 截断。
- **租户可见性**：组织私有工具经 `enabled_predicate` 绑定当前运行组织
  （`app/agent/mcp/runtime.py` 的 ContextVar 由 `PERAgentLoop` 注入）；
  全局 server 的组织策略（enabled/allowlist）在谓词里收窄。无组织上下文时
  组织私有工具 fail closed（不注入 schema / 执行层同样拒绝）。
- **密钥**：headers/env 用既有 `encrypt_secret`（Fernet，复用
  `WEBHOOK_ENCRYPTION_KEY`）加密落库；API 只返回字段名 + 固定掩码；日志、
  审计、错误文本统一经 `security.sanitize_text` 脱敏。缺少密钥时创建/更新
  返回 503 `MCP_KEY_MISSING`，绝不落明文。
- **SSRF/传输**：DNS 全解析后逐地址校验，连接固定到已校验 IP（httpcore2
  pinned backend，HTTPS SNI/证书校验仍用原 hostname）；不跟随重定向；
  TLS 默认 verify；http 仅 `MCP_ALLOW_HTTP` 开发开关；stdio 仅平台管理员 +
  `MCP_STDIO_COMMAND_ALLOWLIST`（默认空 = 全拒），命令与参数均拒绝 shell
  元字符（`; | & \` $ < >` 等），且命令不走 shell。
- **平台级豁免只属于平台全局行**：`allow_private_network` / `verify_tls=false`
  只能存在于 `organization_id IS NULL` 的 server；组织私有行在 API、store、
  运行时映射与迁移中都被强制收敛为 `false/true`，避免组织管理员继承豁免。
- **API Key 组织绑定**：组织绑定的 API Key 在所有 MCP 端点只得到绑定组织
  作用域（跨组织按 404；平台管理员账号使用绑定 key 时同样不获得全局视图），
  与 outbound webhooks 同口径。
- **停用行可见性**：管理员（平台/组织管理员/全局 server 的组织策略持有者）
  在列表中仍能看到 disabled 行，用于重新启用/删除；普通成员只看有效启用的
  可用工具面。
- **老 `mcp_call` 工具**（tools/mcp_bridge.py）保持原样（默认禁用、硬编码 2 server），
  属历史通道；新接入一律走本模块。

## 5. 测试

- `tests/unit/test_mcp_config.py` / `test_mcp_mapping.py` — 纯本地单测；
- `tests/unit/test_mcp_client_stdio.py` — 真子进程 E2E（fixture：`tests/fixtures/fake_mcp_server.py`）；
- `tests/unit/test_mcp_manager.py` — 经全局 registry 的注册/冲突/刷新/关机；
- `tests/unit/test_mcp_http.py` — MockTransport 的 HTTP 全协议。

全部不依赖网络与真实 server。假 server 支持 `--silent`（初始化不响应）等故障注入。

## 6. 已知边界（多 worker 必读）

- **多 worker 各自一份运行态**：每个 API/worker 进程独立建连并持有自己的
  ToolRegistry 视图。管理 API 的写入只对处理该请求的进程立即生效；其它副本
  要到各自重启或收到 reload 才更新。当前不做配置版本广播/跨进程 pubsub。
  多副本部署请把 MCP 管理收敛到单副本、或在变更后对每个副本调用
  `POST /mcp/servers/{id}/reload`；同一 server 在每个进程各拉起一份连接（含
  stdio 子进程），资源按进程数线性增长。
- HTTP 的 server→client GET 流未消费（只走请求-响应 + SSE 响应流）；sampling /
  elicitation / roots 能力未声明。
- 不支持 OAuth 动态注册/刷新；不支持自定义 CA（`ca_cert` 显式 422）。
- 审计保留期由 `MCP_AUDIT_RETENTION_DAYS` 控制：启动时按天清理一次过期行
  （0 = 不清理，无独立定时任务）；表已建 `(organization_id, created_at)` /
  `(created_at)` 索引支撑有界清理与查询。
- 组织私有 server 的连接/工具在每个进程都注册（谓词按 ContextVar 隔离）；
  单组织 server 数受 `MCP_MAX_SERVERS` 约束，单 server 工具数受
  `MCP_MAX_TOOLS_PER_SERVER` 约束。
- stdio 参数中的 shell 元字符（`; | & \` $ < >`）会被拒绝（防御纵深）；确需
  此类字面量参数时请使用 http transport 或封装脚本。
