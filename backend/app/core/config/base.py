"""Core application settings — app metadata, logging, monitoring, rate limiting."""

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class BaseAppSettings(BaseSettings):
    """Application-level settings: identity, logging, monitoring, rate limiting."""

    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=True,
        extra="ignore",
    )

    # App identity
    APP_NAME: str = "DocMind 文档问答与合同核验平台"
    APP_VERSION: str = "1.25.0"
    DEBUG: bool = False
    ENABLE_DEMO_ACCOUNT: bool = False
    ENABLE_ENSURE_DEMO_ENDPOINT: bool = False
    EXPOSE_EXCEPTION_DETAIL: bool = False
    HOST: str = "0.0.0.0"  # nosec B104 - 容器内需绑定全部网卡，可由环境变量覆盖
    PORT: int = 8000

    # ── 数据库迁移（issue #495）────────────────────────────────────────────
    # 启动期 schema guard：数据库 alembic_version 与迁移 head 不一致时拒绝启动
    # （exit 2）。迁移本身由 compose 一次性 migrate 服务 / K8s Job 串行执行，
    # 不依赖下面两个开关；它们只控制「启动期是否校验 / 是否兜底自动迁移」。
    SCHEMA_GUARD: bool = True
    # 兜底自动迁移：仅显式打开时才在启动期执行 alembic upgrade head（审计日志）。
    # 默认关闭——多个 backend/worker 并发启动时各自迁移会竞争，迁移必须串行。
    AUTO_MIGRATE: bool = False

    # Logging
    LOG_LEVEL: str = "INFO"
    LOG_FILE: str = "logs/docmind.log"
    LOG_JSON: bool = True
    # LLM 调用级 JSONL（issue #510 第一步）：每次 LLM 调用追加一行元数据
    # （ts/task_id/request_id/model/tokens/latency/prompt_hash/tool_calls/error），
    # **不含 prompt/completion 正文**。默认开启——这是替代 Langfuse 调用级
    # 记录的第一步（删除步骤须另行审批，见 issue #510）。
    # 路径相对进程工作目录（部署即 backend/），默认 backend/logs/llm_calls.jsonl。
    LLM_CALL_LOG_ENABLED: bool = True
    LLM_CALL_LOG_FILE: str = "logs/llm_calls.jsonl"
    # 可选 OTel GenAI 语义属性导出（默认关闭）：只在既有 LLM 调用元数据 JSONL
    # 写入点额外投影 gen_ai.* 属性到当前 OTel TracerProvider；不落正文。
    # 复用 ENABLE_TRACING / OTLP_ENDPOINT 的既有 provider 与 transport。
    OTEL_GEN_AI_EXPORT_ENABLED: bool = False
    # true → 按 run 分文件（llm_calls-run-<sha256(task_id)[:16]>.jsonl）；false → 单文件追加。
    # 文件名只含摘要，原始 task_id 绝不进入路径（CodeQL path-injection 结构性修法）。
    LLM_CALL_LOG_PER_RUN: bool = False
    # 供外部运维读取的只读筛选配置，不执行删除：None = 不清理（默认）。
    LLM_CALL_LOG_RETENTION_DAYS: int | None = None
    # SQL 语句回显开关（issue #493）：与 DEBUG 解耦，默认关闭。SQLAlchemy 在
    # echo=True 时会往具名 logger ``sqlalchemy.engine.Engine`` 挂
    # ``StreamHandler(sys.stdout)``——stdio 协议进程的 stdout 只允许协议帧，
    # 因此不得再用 DEBUG 顺带打开 SQL 回显；需要排障时显式置 true。
    SQL_ECHO: bool = False

    # Request ID —— 头名不是配置项（issue #242 已删除原 REQUEST_ID_HEADER 字段）：
    # X-Request-ID 是「前端 request.ts ↔ CORS 白名单 ↔ RequestIDMiddleware 默认参」
    # 三处硬编码的跨栈契约，单侧 env 旋钮没有可独立生效的空间。

    # Monitoring —— ENABLE_MONITORING 只控制「后台指标快照任务」（main.py lifespan）；
    # /metrics 端点与 PROMETHEUS_ENABLED 是独立开关，不受此值影响（issue #242 接线）。
    ENABLE_MONITORING: bool = True
    MONITORING_INTERVAL: int = 60
    SLOW_REQUEST_THRESHOLD_MS: int = 1200
    METRICS_DURATION_SAMPLE_SIZE: int = 2000
    METRICS_ROUTE_SAMPLE_SIZE: int = 300
    METRICS_LIVE_PERSIST_SECONDS: int = 5

    # Metrics endpoint protection: when non-empty, /metrics requires
    # "Authorization: Bearer <METRICS_TOKEN>". Leave empty to keep it open.
    METRICS_TOKEN: str = ""

    # Scheduler —— ENABLE_SCHEDULER 只控制「进程内定时任务调度器」（main.py lifespan
    # 启动的 asyncio 循环）；CRUD/run-now 接口不受此值影响。默认 true（与
    # ENABLE_MONITORING 同模式），测试环境 conftest 置 false。
    # 单实例语义：调度是进程内循环、无分布式锁——多 worker 部署需外部调度，
    # 属已知边界（见 app/models/scheduled_task.py 模块 docstring）。
    ENABLE_SCHEDULER: bool = True
    # 调度循环的轮询间隔（秒）。分钟级精度即够（cron 最细粒度为分钟），
    # 30s 保证到点后最迟半分钟触发。
    SCHEDULER_POLL_SECONDS: int = 30
    # 创建定时任务未显式给 timezone 时的默认 IANA 时区名（只影响 cron 解释）。
    SCHEDULER_DEFAULT_TIMEZONE: str = "UTC"

    # ── 工作流原生触发器（批次七十二）──────────────────────────────────
    # 调度循环与 ENABLE_SCHEDULER 同门控（web 入口启动；worker 不重复执行）。
    WORKFLOW_TRIGGER_POLL_SECONDS: int = Field(default=30, ge=5, le=3600)
    # 单次调度失败后的重试次数（同一运行记录内；0 = 不重试）。
    WORKFLOW_TRIGGER_MAX_RETRIES: int = Field(default=2, ge=0, le=10)
    # 单工作流并发运行上限（定时/webhook 共用）；超限的到点运行记为 skipped。
    WORKFLOW_TRIGGER_MAX_CONCURRENT_PER_WORKFLOW: int = Field(default=1, ge=1, le=50)
    # 单次触发执行的墙钟上限（秒）；超时按失败收口（时间预算）。
    WORKFLOW_TRIGGER_MAX_RUNTIME_SECONDS: int = Field(default=900, ge=1, le=86_400)
    # 单次调度扫描/对账的触发器上限（批次七十五）：避免触发器总量增长后
    # 每个 tick 全表扫描造成无界内存/CPU 占用；无效触发器在对账中停用后
    # 自然退出扫描集合，积压会在后续 tick 逐步消化。
    WORKFLOW_TRIGGER_SCAN_BATCH: int = Field(default=200, ge=1, le=5_000)
    # 批次七十七 P1：调度器扇出上限。此前进程内只按「单工作流」限并发，
    # 组织级/全局没有上限——5,000 个到点触发器会同时创建 5,000 个任务。
    # 达到上限时本 tick 不再领取，到点行保留 next_run_at 由后续 tick 消化。
    WORKFLOW_TRIGGER_MAX_GLOBAL_CONCURRENCY: int = Field(default=20, ge=1, le=1_000)
    WORKFLOW_TRIGGER_MAX_CONCURRENT_PER_ORGANIZATION: int = Field(default=5, ge=1, le=100)
    # 调度器 leader 租约：多副本部署下同一时刻只有一个副本扫描/领取；
    # 租约到期（进程崩溃）后其它副本自动接管。原子领取仍是最终去重防线。
    WORKFLOW_TRIGGER_LEADER_LEASE_SECONDS: int = Field(default=60, ge=5, le=3_600)
    # 批次七十七 P1：运行中 checkpoint 间隔（每完成 N 个节点持久化一次完整
    # state；暂停/终态总是立即持久化）。此前每个节点都把累计 state 全量重写。
    WORKFLOW_CHECKPOINT_INTERVAL_NODES: int = Field(default=10, ge=1, le=1_000)
    # 批次七十七 P2：通用评测平台的 A/B 运行墙钟预算。单次请求最多运行
    # 该时长，超时后未执行的行如实落 budget_exceeded（不伪装完成）。
    EVAL_EXPERIMENT_MAX_RUN_SECONDS: float = Field(default=120.0, ge=1.0, le=3_600.0)

    # ── 文档解析隔离（批次七十五复审）──────────────────────────────────
    # PDF 解析（含 pypdfium2 渲染/OCR）在独立子进程中执行，超时强制终止，
    # 避免 to_thread 超时后工作线程继续占用 CPU/内存并造成信号量“假释放”。
    # 默认值与 /chat/parse-upload 的 300s 端点上限对齐；可按部署调整。
    DOCUMENT_PDF_ISOLATION_ENABLED: bool = True
    DOCUMENT_PDF_ISOLATION_TIMEOUT_SECONDS: int = Field(default=300, ge=1, le=900)
    # POSIX 子进程内存上限（RLIMIT_AS）。Linux 上 RLIMIT_AS 统计**全部地址
    # 空间**（含已映射的共享库），512MB 会在导入 pandas/pdfplumber 等依赖后
    # 不足以分配堆内存（CI 实测子进程失败）；默认 2048MB，最小 512MB 可配。
    # **Windows 无原生等价机制**：该值在 Windows 上被忽略，只能依赖父进程
    # 超时 terminate/kill 兜底，进程内峰值内存不受此上限约束（部署文档需按此评估并发）。
    DOCUMENT_PDF_SUBPROCESS_MEMORY_MB: int = Field(default=2_048, ge=512, le=4_096)
    # CCITT 压缩流默认拒绝：即使限制 Columns/Rows，pdfminer 的位流解析仍可
    # 被极小输入放大成分钟级 CPU（385B → 120s 复现）。仅在明确信任来源时开启。
    DOCUMENT_PDF_ALLOW_CCITT: bool = False
    # Webhook HMAC 时间戳容差（秒）：|now - timestamp| 超过即 401（5 分钟窗口）。
    WORKFLOW_HOOK_TIMESTAMP_TOLERANCE_SECONDS: int = Field(default=300, ge=1, le=3600)
    # Webhook 每触发器每分钟限流（另有未知 token 的按 IP 桶）。
    WORKFLOW_HOOK_RATE_LIMIT_PER_MINUTE: int = Field(default=60, ge=1, le=1_000_000)
    # Webhook 正文大小上限（字节）；超限 413，不读剩余 stream。
    WORKFLOW_HOOK_MAX_BODY_BYTES: int = Field(default=262_144, ge=1024, le=16_777_216)

    # 批次五十二：文档入库 Kafka 消费者的**分区级**并行度（性能审计 #5）。
    # 单个 `file-processing` 分区仍严格保序（处理与按条提交均为顺序执行）；
    # 不同分区可并发消费文档，因此提高本值只影响吞吐，不破坏同分区顺序。
    # 默认 2 保守；上限 32 防止单进程过载。单分区 topic 下该值不改变行为。
    DOC_PROCESSING_CONCURRENCY: int = Field(default=2, ge=1, le=32)

    # Prometheus 指标总开关（issue #207）：31 个指标默认 no-op。此前只有**真实
    # 环境变量**能打开它（prometheus.py 用 os.environ 判定），.env 配置无效——
    # 与 #232 同源的静默覆盖问题。现由 settings 承接；部署侧在
    # compose / k8s configmap / .env.docker 里置 true 即可。
    PROMETHEUS_ENABLED: bool = False

    # Alerting thresholds
    ALERT_ERROR_RATE_PERCENT: float = 5.0
    ALERT_P95_MS: float = 1200.0
    ALERT_ACTIVE_CONNECTIONS: int = 200
    ALERT_WEBHOOK_TOKEN: str = "dev-alert-token"
    ALERT_WEBHOOK_DEDUP_TTL_SECONDS: int = 300
    ALERT_RECENT_BUFFER_SIZE: int = 200

    # Rate limiting (fixed window)
    ENABLE_RATE_LIMIT: bool = True
    RATE_LIMIT_REQUESTS_PER_MINUTE: int = 10000
    RATE_LIMIT_WINDOW_SECONDS: int = 60
    RATE_LIMIT_EXCLUDE_PATHS: list[str] = [
        "/health",
        # issue #223：探针端点必须免限流（k8s 每 10–15s 打一次，且不带业务身份）
        "/livez",
        "/readyz",
        "/metrics",
        "/docs",
        "/openapi.json",
        "/redoc",
        "/static",
    ]

    # Workflow safety: code nodes run in-process unless explicitly enabled.
    ENABLE_WORKFLOW_CODE_NODES: bool = False

    # ── 工件公开分享（批次九）──────────────────────────────────────────────
    # 默认关闭：关闭时**创建分享**与**公开读取**一律 404（功能不可见）。
    # 状态查询与撤销不受开关影响——撤下已发出的链接是安全操作，必须始终可用。
    ARTIFACT_PUBLIC_SHARE_ENABLED: bool = False
    # 公开分享端点限流：每 IP / 每 token 每分钟上限（进程内固定窗口桶）。
    ARTIFACT_PUBLIC_RATE_LIMIT_PER_MINUTE: int = 60

    # ── 公开知识库只读检索（批次十三）──────────────────────────────────────
    # 默认关闭：关闭时**创建发布**与**公开读取**一律 404（功能不可见）。
    # 状态查询 / 撤销 / 白名单维护不受开关影响——撤下已发出的链接是安全操作。
    PUBLIC_KB_ENABLED: bool = False
    # 公开知识库端点限流：每 token / 每 IP 每分钟上限（进程内固定窗口桶）。
    PUBLIC_KB_RATE_LIMIT_PER_MINUTE: int = 60

    # ── 公开知识库匿名聊天（批次十七）──────────────────────────────────────
    # 总开关，默认关闭：关闭时 ``POST /public/kb/{token}/chat`` 统一 404，
    # 公开元数据中的 ``chat_enabled`` 也按 false 投影（前端隐藏聊天区）。
    PUBLIC_KB_CHAT_ENABLED: bool = False
    # 发布未显式设置 ``daily_token_budget`` 时的每日 token 上限。
    # <=0 等价于禁止聊天（每次请求 429）。
    PUBLIC_KB_CHAT_DAILY_TOKENS_DEFAULT: int = 50_000
    # 公开聊天每 token 每分钟上限（与只读检索的 60/min 分开，聊天成本更高）。
    PUBLIC_KB_CHAT_RATE_LIMIT_PER_MINUTE: int = 10
    # 客户端可携带的历史消息条数上限（只收 user/assistant）。
    PUBLIC_KB_CHAT_MAX_HISTORY: int = 6
    # 单次提问字符上限。
    PUBLIC_KB_CHAT_MAX_QUERY_CHARS: int = 200

    # ── 入站 MCP Server（批次十六）────────────────────────────────────────
    # 默认关闭：关闭时 ``/api/v1/mcp/server`` 一律 404（路由仍挂载但不暴露）。
    # 开启后只接受 ``dm_`` API Key（要求 knowledge:read scope 且 key 绑定组织），
    # 提供只读知识库工具。不影响既有出站 MCP client / ``/mcp/servers`` 管理面。
    MCP_SERVER_ENABLED: bool = False
    # 每把 API Key 的进程内固定窗口限流（60s）；<=0 表示不限制。
    # 多副本部署时各副本独立计数，跨副本一致性留后续（README 已写明）。
    MCP_SERVER_RATE_LIMIT_PER_MINUTE: int = 60
    # 单次检索返回的分块上限；调用方传更大值会被钳制到该值。
    MCP_SERVER_MAX_TOP_K: int = 10
    # get_document 单次返回的字符上限；调用方传更大值会被钳制到该值。
    MCP_SERVER_MAX_CHARS: int = 20_000

    # ── 出站 MCP client 生命周期与安全（批次五十五）────────────────────
    # 与上面的入站 MCP Server 完全独立：这里治理 ``/mcp/servers`` 管理的、
    # 供 Agent 动态接入的外部 MCP server（DB 为真源，迁移 070）。
    #
    # http:// 端点仅开发开关：默认 false 只允许 https。开启后仍受 SSRF 校验
    # （私网/回环/元数据默认拒绝），生产部署不得开启。
    MCP_ALLOW_HTTP: bool = False
    # TLS 证书校验默认开启；仅当本开关为 true 时平台管理员才能把单个 server
    # 标记为 verify_tls=false（本地自签证书开发用）。不支持自定义 CA。
    MCP_ALLOW_INSECURE_TLS: bool = False
    # stdio transport 的命令 allowlist（默认空 = 一律拒绝 stdio）。比较的是
    # 命令的 basename（大小写不敏感），例如 ["npx", "uvx"]。绝不经过 shell。
    MCP_STDIO_COMMAND_ALLOWLIST: list[str] = []
    # DB 配置里 ${VAR} 展开的 allowlist（默认空 = 不展开）；敏感变量名
    # （TOKEN/SECRET/KEY/PASSWORD/CREDENTIAL）即使登记也拒绝展开。
    MCP_ENV_EXPANSION_ALLOWLIST: list[str] = []
    # DB 配置导入后，首次启动是否把旧 backend/mcp_servers.json 一次性导入为
    # 平台全局 server（仅当 DB 里一条配置都没有时）。旧文件不删除；DB 有记录
    # 后以 DB 为唯一真源。
    MCP_LEGACY_JSON_IMPORT: bool = True
    # 单组织/全局 server 数量上限与单 server 工具数上限（发现分页有界）。
    MCP_MAX_SERVERS: int = 50
    MCP_MAX_TOOLS_PER_SERVER: int = 200
    # 首次连接失败的有界重试次数与退避基数（秒，指数退避）。
    MCP_CONNECT_RETRIES: int = 2
    MCP_RETRY_BACKOFF_SECONDS: float = 0.2
    # 单次连接/工具发现的总超时上限（秒）与每工具默认 QPS。
    MCP_CONNECT_TIMEOUT_SECONDS: float = 10.0
    MCP_DEFAULT_RATE_LIMIT: int = 10
    # MCP 工具结果字符上限（与 mapping 的 100k 兜底同口径，可配置收紧）。
    MCP_MAX_RESULT_CHARS: int = 100_000
    # 出站调用审计保留天数（0 = 不清理；清理由显式运维脚本/后续批次执行）。
    MCP_AUDIT_RETENTION_DAYS: int = 30

    # User Commands（issue #475）kill-switch：关闭后命令通道整体回退——
    # GET /commands 返回 enabled=false + 空清单（前端回退本地模板），
    # POST /commands/execute 返回 503 SERVICE_UNAVAILABLE，聊天入口不再拦截 "/"
    # 前缀（恢复到"斜杠文本按普通提示词处理"的旧行为）。
    COMMANDS_ENABLED: bool = True
    # 命令并发锁 / 幂等键的 Redis TTL（issue #498）。锁用 SET NX EX 30：
    # 单命令超时上限 120s，超过 TTL 的命令存在失去互斥的已知边界（报告记录）。
    COMMANDS_LOCK_TTL_SECONDS: int = 30
    COMMANDS_IDEMPOTENCY_TTL_SECONDS: int = 86400
    # 幂等 pending 占位的短 TTL（评审 M2）：worker 崩溃/被 kill 后同 key 最长
    # 等这么久即可重试，不再 24h 锁死。必须覆盖单命令超时上限（120s），
    # 运行时按 max(配置值, MAX_COMMAND_TIMEOUT + 30) 兜底。
    COMMANDS_IDEMPOTENCY_PENDING_TTL_SECONDS: int = 300

    # ── SDK / JSON-RPC / SSE 续传（issue #480）────────────────────────────
    # ``POST /api/v1/rpc`` 开关（issue #493：默认开启）。仅构建了 FastAPI app
    # 的入口（web 等）才会挂载该路由；sdk profile 只跑 stdio、不构建 HTTP app，
    # 因此不受本开关影响。关闭时端点如实 404。
    RPC_HTTP_ENABLED: bool = True
    # HTTP 批量请求上限（issue §5.3：批量 ≤ 20）。
    RPC_BATCH_MAX: int = 20
    # stdio NDJSON 单行上限（1MB）。
    RPC_LINE_MAX_BYTES: int = 1_048_576
    # 服务端→客户端请求（session/request_permission）等待上限（秒）。
    RPC_PERMISSION_TIMEOUT_SECONDS: int = 300

    # ── ACP v1（issue #481）────────────────────────────────────────────────
    # ``session/request_permission``（审批桥）等待上限（秒）；超时按拒绝（deny）
    # 收尾，任务不得悬空。与 RPC 面同默认值、独立旋钮（两种入口可分别调）。
    ACP_PERMISSION_TIMEOUT_SECONDS: int = 300
    # ACP 不支持交互式计划审批：收到 plan_approval_required 时，
    #   reject（默认）— 计划审批按拒绝收尾并回 JSON-RPC -32009；
    #   auto          — 记录审计日志后自动批准并续跑（计划照常执行）。
    ACP_PLAN_APPROVAL_MODE: Literal["reject", "auto"] = "reject"

    # SSE 断连保留：true 时不立即取消 pipeline，交给 SSE_ORPHAN_TTL_SECONDS 兜底。
    SSE_KEEPALIVE_ON_DISCONNECT: bool = True
    # 孤儿 pipeline 最长保留（秒）；到期取消，绝不无限保留。
    SSE_ORPHAN_TTL_SECONDS: int = 600
    # 每会话 Redis ring buffer 条数上限 / TTL。
    SSE_BUFFER_MAXLEN: int = 1000
    SSE_BUFFER_TTL_SECONDS: int = 3600

    # ── Agent Runtime（批次四十八：队列 + worker + 租约 + 事件重放）──────────
    # inline（默认）= 现行行为不变：PER loop 在 SSE 请求内联执行。
    # queue = API 建 PENDING 任务 + 入队，worker 领取执行，SSE 跟随事件流。
    # 刻意声明为 str 而不是 Literal：非法值由 app.agent.runtime.runtime_mode()
    # 安全回退 inline 并 warning，**不得**因环境变量拼写错误让整个进程起不来。
    AGENT_RUNTIME_MODE: str = "inline"
    # 队列 Stream / consumer group / 有界长度。
    AGENT_RUNTIME_QUEUE_KEY: str = "agent:runs"
    AGENT_RUNTIME_GROUP: str = "agent-workers"
    AGENT_RUNTIME_QUEUE_MAXLEN: int = Field(default=10_000, ge=100, le=1_000_000)
    # 每 Run 事件流有界长度（MAXLEN 近似裁剪）与 SSE 重放窗口。
    AGENT_RUNTIME_STREAM_MAXLEN: int = Field(default=2_000, ge=100, le=1_000_000)
    # Run 配置（JSON）TTL：worker 必须在 TTL 内领取；配置/所有权标记/事件流
    # 共用该保留口径（事件流另有独立 TTL 旋钮）。到期即不可执行（诚实失败边界）。
    AGENT_RUNTIME_CONFIG_TTL_SECONDS: int = Field(default=86_400, ge=60, le=604_800)
    # 每 Run 事件流 TTL（秒）：XADD 只做 MAXLEN，必须显式 EXPIRE，否则终态
    # 事件流永久占内存。
    AGENT_RUNTIME_EVENT_TTL_SECONDS: int = Field(default=86_400, ge=60, le=604_800)
    # Run 配置入 Redis 前的大小上限（JSON 字节）与历史条数/单条字符上限。
    # 历史按“丢弃最旧”裁剪到上限；仍超限则拒绝入队（绝不无界写 Redis）。
    AGENT_RUNTIME_CONFIG_MAX_BYTES: int = Field(default=262_144, ge=4_096, le=4_194_304)
    AGENT_RUNTIME_HISTORY_MAX_MESSAGES: int = Field(default=50, ge=0, le=200)
    AGENT_RUNTIME_HISTORY_MESSAGE_MAX_CHARS: int = Field(default=32_768, ge=1_024, le=131_072)
    # 租约：SET NX PX 的 TTL 与心跳续期间隔（worker 会把心跳夹到 TTL/3 以内）。
    AGENT_RUNTIME_LEASE_MS: int = Field(default=30_000, ge=1_000, le=600_000)
    AGENT_RUNTIME_HEARTBEAT_SECONDS: int = Field(default=10, ge=1, le=300)
    # 单 worker 并发执行数 / 单组织并发执行数（Redis 计数器）。
    AGENT_RUNTIME_WORKER_CONCURRENCY: int = Field(default=2, ge=1, le=64)
    AGENT_RUNTIME_ORG_CONCURRENCY: int = Field(default=4, ge=1, le=1_000)
    # 超过组织并发时的策略：wait=有界等待后重新入队；reject=如实失败并收尾。
    # 与 AGENT_RUNTIME_MODE 同口径：声明为 str，非法值由
    # app.agent.runtime.over_limit_policy() warning 后回退 wait（不阻断启动）。
    AGENT_RUNTIME_OVER_LIMIT_POLICY: str = "wait"
    AGENT_RUNTIME_ORG_WAIT_SECONDS: int = Field(default=60, ge=0, le=3_600)
    # 等待超限后重新入队前的延迟（避免热循环）。
    AGENT_RUNTIME_REQUEUE_DELAY_SECONDS: float = Field(default=2.0, ge=0, le=300)
    # 总执行次数上限（首次 + 租约过期重领）。达到后停留 FAILED（可经 resume 收敛）。
    AGENT_RUNTIME_MAX_ATTEMPTS: int = Field(default=2, ge=1, le=10)
    # 启动/周期对账：把「队列自有 + 无租约」的 RUNNING / 无人领取的 PENDING
    # 重新入队。对账按 id 键集分页扫描全部范围内行（不受旧 FAILED 行挤压）。
    AGENT_RUNTIME_RECONCILE_SECONDS: int = Field(default=60, ge=5, le=3_600)
    AGENT_RUNTIME_RECONCILE_BATCH: int = Field(default=200, ge=10, le=5_000)
    AGENT_RUNTIME_RECONCILE_MAX_ROWS: int = Field(default=5_000, ge=100, le=100_000)
    # SSE 跟随事件流的 XREAD 阻塞窗口与心跳间隔（注释帧 ``: ping``）。
    AGENT_RUNTIME_SSE_BLOCK_MS: int = Field(default=15_000, ge=100, le=300_000)
    AGENT_RUNTIME_SSE_HEARTBEAT_SECONDS: int = Field(default=15, ge=1, le=300)
    # 执行面部署（批次五十三）：worker 存活心跳文件（空 = 系统临时目录下的
    # docmind_agent_worker.heartbeat）；compose/K8s 探针读取其 mtime。
    AGENT_WORKER_HEARTBEAT_FILE: str = ""
    AGENT_WORKER_HEARTBEAT_MAX_AGE_SECONDS: int = Field(default=60, ge=5, le=3_600)
    # SIGTERM 后等待在飞 run 自然完成的宽限；用尽则取消（取消路径释放租约，
    # 未完成的行由下一个 worker 对账恢复）。
    AGENT_WORKER_SHUTDOWN_GRACE_SECONDS: int = Field(default=25, ge=1, le=600)

    # API Key 默认 scope（新建 key 未显式指定时使用）。
    API_KEY_DEFAULT_SCOPES: list[str] = [
        "chat:read",
        "chat:write",
        "knowledge:read",
        "rpc",
    ]

    # Hooks（issue #474）默认关闭：false 时**不读取** HOOKS_CONFIG_PATH、不注册
    # 任何外部 hook，agent loop / executor 行为与基线逐字节一致（回滚开关）。
    # true 时启动期加载并严格校验；非法配置 fail-closed（进程退出）。
    HOOKS_ENABLED: bool = False
    HOOKS_CONFIG_PATH: str = "config/hooks.yaml"

    # Webhook runtime（issue #478）——默认全关。开启接收/outbox poll 需要
    # WEBHOOKS_ENABLED=true，且必须同时配置 SecuritySettings.WEBHOOK_ENCRYPTION_KEY
    # （独立 Fernet key；缺失/非法则启动失败，见 config loader 的 fail-closed 校验）。
    WEBHOOKS_ENABLED: bool = False
    # 签名时间戳容差（秒）：|now - webhook-timestamp| 超过即 401（防重放）。
    WEBHOOK_TIMESTAMP_TOLERANCE_SECONDS: int = 300
    # 全局 body 上限（规则 max_body_bytes 只能收紧到不高于此值）。
    WEBHOOK_MAX_BODY_BYTES: int = 1048576
    # 每规则默认每分钟限流（规则可单独下调）。未知 rule_id 的请求也按此值
    # 以 ``unknown:{ip}`` 桶计数（issue #497：限流先于验签，坏签名同样消耗配额）。
    WEBHOOK_RATE_LIMIT_PER_MINUTE: int = 60
    # outbox poll 间隔（秒）。
    WEBHOOK_WORKER_POLL_SECONDS: int = 2
    # 有界重试次数；达到后 failed + next_attempt_at=NULL（终态，可被同 id 重投重置）。
    WEBHOOK_MAX_ATTEMPTS: int = 3
    # session_mode=reuse 命中后加载的历史消息条数上限（issue #497）：最近 N 条，
    # 按 agent 聊天格式传入 AgentService.chat(history=...)。
    WEBHOOK_REUSE_HISTORY_LIMIT: int = 20

    # ── 出站 Webhook（批次四十）────────────────────────────────────────────
    # 组织级出站 webhook：连接器同步失败事件异步签名投递。默认全关；关闭时
    # /organizations/{org}/outbound-webhooks 一律 404，后台 poll 不启动，既有
    # 入站 webhook / 连接器告警 / 同步行为完全不变。开启时复用入站 webhook 的
    # ``WEBHOOK_ENCRYPTION_KEY``（Fernet）保存签名 secret（启动 fail-closed 校验），
    # 不新增第二把数据密钥。
    OUTBOUND_WEBHOOKS_ENABLED: bool = False
    # 显式本地开发/测试例外（默认 false）：仅当它为 true 时允许向
    # 私网/环回/链路本地地址投递（本机假 server 测试用）。生产绝不可开启。
    OUTBOUND_WEBHOOK_ALLOW_PRIVATE: bool = False
    # 投递 poll 间隔（秒）。
    OUTBOUND_WEBHOOK_POLL_SECONDS: int = 5
    # 单次投递的最大发送尝试次数（含首次）。失败退避见服务层常量 1m/5m。
    OUTBOUND_WEBHOOK_MAX_ATTEMPTS: int = 3
    # 终态（succeeded/terminal）投递行保留天数；到期由 poll 循环有界清理。
    OUTBOUND_WEBHOOK_RETENTION_DAYS: int = 30

    # ── IM 网关（飞书/钉钉/Slack，批次五十七）──────────────────────────────
    # 默认全关：关闭时 /api/v1/im/* 入站与管理端点一律 404，poll 循环不启动；
    # 既有 webhook / 通知 / 聊天路径完全不受影响。开启需配置独立 Fernet key
    # ``IM_ENCRYPTION_KEY``（SecuritySettings），缺失/非法由 config loader
    # fail-closed（启动失败）。
    IM_GATEWAY_ENABLED: bool = False
    # 签名时间戳容差（秒）：三个 provider 的请求时间戳偏差超过即 401（防重放）。
    IM_TIMESTAMP_TOLERANCE_SECONDS: int = 300
    # 全局 body 上限（provider 事件通常 ≪ 1 MiB；超限 413，绝不先读再判）。
    IM_MAX_BODY_BYTES: int = 1048576
    # 每 channel+IP 每分钟入站限流（先于验签，坏签名同样消耗配额）。
    IM_RATE_LIMIT_PER_MINUTE: int = 120
    # outbox poll 间隔（秒）。
    IM_WORKER_POLL_SECONDS: int = 3
    # 处理租约（秒）：超时后事件可被其它 worker 重领；fencing token 防双写。
    IM_PROCESSING_LEASE_SECONDS: int = 600
    # 处理阶段有界重试上限（崩溃/租约超时重领累计）；达到后诚实 failed，绝
    # 不无限重跑 Agent/LLM。
    IM_MAX_PROCESSING_ATTEMPTS: int = 3
    # 回复发送有界重试次数（含首次）；达到后 failed + next_attempt_at=NULL。
    IM_REPLY_MAX_ATTEMPTS: int = 3
    # 回复重试退避基数（秒）：第 n 次失败后 2^(n-1) * base。
    IM_REPLY_RETRY_BASE_SECONDS: int = 30
    # 每会话加载的历史消息条数上限（按 agent 聊天格式传入 history）。
    IM_REUSE_HISTORY_LIMIT: int = 20
    # provider HTTP 基址（可覆盖，用于本地假 provider/E2E；默认官方域名）。
    IM_FEISHU_OPEN_BASE: str = "https://open.feishu.cn"
    IM_DINGTALK_API_BASE: str = "https://oapi.dingtalk.com"
    IM_SLACK_API_BASE: str = "https://slack.com"
    # 出站 HTTP 超时（秒）。
    IM_HTTP_TIMEOUT_SECONDS: int = 10
    # 显式本地开发/测试例外：仅当 true 时允许向私网/环回 provider 地址发送
    # （默认 false；生产绝不可开启）。入站 sessionWebhook/response_url 同样
    # 受此约束。
    IM_HTTP_ALLOW_PRIVATE: bool = False
    # 审批通知深链基址；为空时回退 FRONTEND_URL。最终链接形如
    # ``{base}/agent?id=<task_id>``（前端既有深链契约）。
    IM_APPROVAL_LINK_BASE: str = ""

    # ── 企业 SSO（OIDC BFF MVP，批次十九）────────────────────────────────
    # 默认全关：关闭时公开 SSO 端点一律 404、管理端点 503，既有密码登录路径
    # 完全不受影响。开启需同时配置 SecuritySettings.SSO_ENCRYPTION_KEY（独立
    # Fernet key）以及 PUBLIC_BASE_URL / FRONTEND_URL；缺失或非法由 config
    # loader fail-closed（启动失败），绝不带着半配置状态运行。
    SSO_ENABLED: bool = False
    # 后端固定回调基址（如 https://docmind.example.com）。绝不从请求 Host/
    # X-Forwarded-* 拼 redirect_uri——Host 头可被伪造，会把授权码送到攻击者域。
    PUBLIC_BASE_URL: str = ""
    # 前端站点基址（如 https://docmind.example.com）。回调成功后只跳这里。
    FRONTEND_URL: str = ""
    # 可选全局 issuer allowlist，逗号分隔；为空时仅执行 HTTPS + SSRF 防护。
    SSO_ALLOWED_ISSUERS: str = ""
    # 显式本地开发/测试例外（默认 false）：仅当它为 true 时，PUBLIC_BASE_URL /
    # FRONTEND_URL 允许 http://localhost。IdP issuer 与外呼端点始终要求 HTTPS，
    # 且默认拒绝 localhost/私网/元数据地址——绝不能靠此开关在生产放开。
    SSO_ALLOW_LOCALHOST: bool = False

    # ── SCIM 2.0 用户供应（批次二十五）────────────────────────────────────
    # 默认关闭：关闭时 ``/scim/v2/*`` 与组织 SCIM 令牌管理 API 一律 404，
    # 既有 SSO / 本地登录 / 用户管理路径完全不受影响。开启后仍只允许携带
    # ``dm_scim_`` Bearer 令牌访问 SCIM 协议面；令牌管理需要组织管理员。
    SCIM_ENABLED: bool = False

    # ── URL/网站连接器（批次二十）────────────────────────────────────────
    # 总开关，默认关闭：关闭时 /api/v1/knowledge-sources 一律 404，后台同步
    # 循环也不启动；既有上传/检索路径完全不受影响。
    CONNECTOR_ENABLED: bool = False
    # 单个数据源允许的 URL 数（去重后）。超过在创建/更新时返回 400（批次二十
    # 既有契约；批次二十二新增的配额/长度/间隔上限返回 422）。
    CONNECTOR_MAX_URLS_PER_SOURCE: int = 20
    # 每个组织允许的数据源数量上限（含已暂停）。创建时达到上限返回 422。
    CONNECTOR_MAX_SOURCES_PER_ORG: int = 20
    # 单条原始 URL 的字符数上限（归一化前）。超过在创建/更新时 422。
    CONNECTOR_MAX_URL_LENGTH: int = 2048
    # 同步间隔上限（分钟，默认 7 天）。超过在创建/更新时 422。
    CONNECTOR_MAX_INTERVAL_MINUTES: int = 10080
    # 同步锁 TTL（秒）：一次 claim 的租约；进程崩溃后到达该时间即可被重新领取。
    CONNECTOR_SYNC_LOCK_SECONDS: int = 300
    # 每源保留的同步运行历史条数（批次二十四）：终态写入后删除超出该值的
    # 最旧行（产品内数据清理，不是文件删除）。<=0 由服务层按 1 兜底。
    CONNECTOR_SYNC_RUN_RETENTION: int = 50
    # 批次二十七：同一数据源两次失败告警的最小间隔（分钟，默认 60）。
    # 告警仅针对终态为 failed 的运行；成功/部分失败/跳过一律不告警。
    CONNECTOR_ALERT_COOLDOWN_MINUTES: int = 60
    # 单次失败告警最多通知的收件人数（owner + active OrgAdmin，去重后取前 N）。
    CONNECTOR_ALERT_MAX_RECIPIENTS: int = 20
    # 单次抓取的响应体字节上限（流式读取，超限立即中止）。
    CONNECTOR_MAX_BYTES: int = 2_000_000
    # 单次抓取超时（秒）——连接/读取/写入/池等待统一上限。
    CONNECTOR_TIMEOUT_SECONDS: int = 15
    # 单次抓取的总时长上限（秒）：包住 DNS 解析、重定向、读取与正文抽取；
    # 防止慢滴流/多跳用 per-op timeout 无限拖长。必须 >= CONNECTOR_TIMEOUT_SECONDS。
    CONNECTOR_TOTAL_TIMEOUT_SECONDS: int = 30
    # 显式本地开发/测试例外（默认 false）：仅当它为 true 时允许
    # http://localhost / http://127.0.0.1 / http://[::1]（任意端口）。
    # 其它私网/回环/链路本地/元数据地址始终拒绝，绝不能靠此开关在生产放开。
    CONNECTOR_ALLOW_LOCALHOST: bool = False
    # 同步间隔下限（分钟）。创建/更新时小于该值一律 422。
    CONNECTOR_MIN_INTERVAL_MINUTES: int = 15
    # 到期数据源扫描间隔（秒）。与文档处理无关，只控制连接器后台循环。
    CONNECTOR_POLL_SECONDS: int = 60
    # 每次抓取最多跟随的重定向跳数（逐跳重新做 URL/DNS 校验）。
    CONNECTOR_MAX_REDIRECTS: int = 5
    # ── Sitemap 发现（批次二十三）────────────────────────────────────────
    # 单个 sitemap 源一次发现允许的页面数（归一化去重后）。超过即整次发现失败
    # （sitemap_too_many_pages），**不裁剪**既有条目——每个页面都会变成一个
    # Document + 向量化任务，宁可不跑也不能静默截断/下线。
    CONNECTOR_SITEMAP_MAX_PAGES: int = 200
    # sitemap index 展开的文件数上限（含入口文件；深度上限固定为 2 跳）。
    CONNECTOR_SITEMAP_MAX_FILES: int = 5
    # sitemap 原始响应体字节上限（仅 sitemap 抓取使用；页面抓取仍用
    # CONNECTOR_MAX_BYTES）。大型企业 sitemap 可达数 MB，2MB 页面上限会误拒。
    # 对 ``.xml.gz`` 指**线上（压缩后）**字节：wire 上限与解压上限分别设防。
    CONNECTOR_SITEMAP_MAX_BYTES: int = 10_000_000
    # sitemap gzip 解压后的字节上限（批次三十二）：仅对 `.xml.gz`/gzip 响应生效，
    # 边解压边计数，超过即 ``sitemap_too_large`` 失败——小 wire、大解压的压缩炸弹
    # 必须在有界内存内被拒绝，绝不把整个解压结果读进内存。
    CONNECTOR_SITEMAP_MAX_DECOMPRESSED_BYTES: int = 20_000_000
    # sitemap 单个文件的 XML 元素数上限（按原始字节 ``b"<"`` 计数，O(n) 预扫描）。
    # 元素放大攻击可把小响应变成数百万节点/数百 MB 内存，必须在 defusedxml
    # 建树前失败。超过即整次发现失败（sitemap_too_many_elements），不裁剪。
    CONNECTOR_SITEMAP_MAX_ELEMENTS: int = 50_000
    # ── GitHub 仓库连接器（批次二十八）──────────────────────────────────
    # 单次发现允许导入的文档文件数（携带 PAT）。超过即整次发现失败
    # （github_too_many_files），绝不静默截断——截断会让未列出的既有条目被
    # 误判为「已删除」而裁剪。
    CONNECTOR_GITHUB_MAX_FILES: int = 100
    # 未配置 PAT 时的文件数上限：GitHub 未认证 API 限流为 60 次/小时，
    # 大仓库的逐个内容请求会迅速耗尽额度，因此默认收紧到 20。
    CONNECTOR_GITHUB_MAX_FILES_UNAUTH: int = 20
    # 单个文件内容字节上限（与 CONNECTOR_MAX_BYTES 独立；超过即该文件失败）。
    CONNECTOR_GITHUB_MAX_FILE_BYTES: int = 1_000_000
    # ── Notion 页面连接器（批次二十九）──────────────────────────────────
    # Notion API 版本头（固定主机 https://api.notion.com；版本可随官方升级显式调整）。
    NOTION_API_VERSION: str = "2022-06-28"
    # 单次发现允许的页面总数（根页面 + 子页面，去重后）。超过即整次发现失败
    # （notion_too_many_pages），绝不静默截断——截断会让未列出的既有条目被误判
    # 为「已删除」而裁剪。
    CONNECTOR_NOTION_MAX_PAGES: int = 100
    # 单页面块数上限（list_children 全量分页计数）；超过即 notion_too_many_blocks。
    CONNECTOR_NOTION_MAX_BLOCKS_PER_PAGE: int = 2000
    # 子页面 BFS 深度上限（根页面为第 0 层；超过即发现失败，不静默丢弃子树）。
    CONNECTOR_NOTION_MAX_DEPTH: int = 4
    # 容器块（toggle/column_list/column/synced_block/template/callout 等）嵌套
    # 深度上限：Notion 只返回直接子块，子页面可能藏在容器内，必须递归穿透；
    # 超过即发现失败（notion_too_many_blocks），绝不静默跳过。
    CONNECTOR_NOTION_MAX_BLOCK_DEPTH: int = 10
    # 单页面展平文本的 UTF-8 字节上限（与 CONNECTOR_MAX_BYTES 独立）。
    CONNECTOR_NOTION_MAX_TEXT_BYTES: int = 2_000_000
    # ── S3 / MinIO 对象存储连接器（批次三十）────────────────────────────
    # 单次发现允许导入的文本对象数（按扩展名过滤、目录占位键已跳过）。超过即
    # 整次发现失败（s3_too_many_files），绝不静默截断——截断会让未列出的既有
    # 条目被误判为「已删除」而裁剪。
    CONNECTOR_S3_MAX_FILES: int = 500
    # 单个对象正文的字节上限（与 CONNECTOR_MAX_BYTES 独立；超过即该对象失败）。
    CONNECTOR_S3_MAX_FILE_BYTES: int = 2_000_000
    # 单个二进制文档（.pdf/.docx/.xlsx/.pptx，批次三十四/三十六）的原始字节上限：
    # 二进制走原始文件上传 + 现有解析管线，文本对象仍用上面的
    # CONNECTOR_S3_MAX_FILE_BYTES。
    CONNECTOR_S3_MAX_BINARY_BYTES: int = 20_000_000
    # 单个 HTTP 响应体（含 ListObjects XML 与错误 XML，minio 会预载/缓存）的字节
    # 上限：超过即 s3_response_too_large，避免恶意 endpoint 用超大响应耗尽内存。
    CONNECTOR_S3_MAX_RESPONSE_BYTES: int = 4_000_000
    # 私网/ULA endpoint 开关（默认 false）：endpoint 由用户/管理员提供，默认只
    # 允许全球可路由地址；MinIO 内网部署需显式开启。环回、链路本地与云元数据
    # 地址（169.254.169.254、fd00:ec2::254、fe80::/10）无论开关如何都拒绝。
    CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS: bool = False
