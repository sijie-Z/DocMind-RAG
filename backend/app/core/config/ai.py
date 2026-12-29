"""AI and RAG settings — LLM, embedding, reranker, vector search, caching."""

import math
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field, ValidationInfo
from pydantic_settings import BaseSettings, SettingsConfigDict


def _validate_cost_rate(value: Any, info: ValidationInfo) -> tuple[float, float]:
    """成本费率二元组的入参闸门：必须恰好 2 个非负有限数。

    配置层 fail-fast：``TOKEN_COST_RATES={"gpt-4": [0.03]}`` 这类坏配置在
    Settings 构造（含 YAML/ENV 加载）时就抛可读 ValidationError，而不是等
    ``_estimate_cost`` 索引 [1] 时 500 或静默吞掉用量记录。
    bool 是 int 子类但语义上不是费率，明确拒绝；NaN/inf 同样拒绝。
    """
    label = info.field_name or "TOKEN_COST_RATE"
    if isinstance(value, (str, bytes)) or not isinstance(value, (tuple, list)):
        raise ValueError(f"{label} 必须是 [输入费率, 输出费率] 二元组")
    if len(value) != 2:
        raise ValueError(f"{label} 必须恰好 2 个费率，收到 {len(value)} 个")
    rates: list[float] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValueError(f"{label} 的费率必须是非负有限数，收到 {item!r}")
        try:
            number = float(item)
        except (OverflowError, ValueError, TypeError) as exc:
            # 10**400 这类大整数 float() 会 OverflowError——不能让配置校验自身 500。
            raise ValueError(f"{label} 的费率必须是非负有限数，收到 {item!r}") from exc
        if not math.isfinite(number) or number < 0:
            raise ValueError(f"{label} 的费率必须是非负有限数，收到 {item!r}")
        rates.append(number)
    return (rates[0], rates[1])


CostRate = Annotated[tuple[float, float], BeforeValidator(_validate_cost_rate)]


def unified_final_enabled() -> bool:
    """内部灰度门：阶段 2 覆盖单一最终综合；默认关闭，不启用阶段 3 恢复语义。"""
    from app.core.config import settings

    return bool(getattr(settings, "AGENT_UNIFIED_FINAL_ENABLED", False))


def intent_router_fast_skip_enabled() -> bool:
    """意图路由快跳过规划开关（ADR-009 D4）：默认关闭，开启后简单问答跳过规划 LLM。"""
    from app.core.config import settings

    return bool(getattr(settings, "AGENT_INTENT_ROUTER_FAST_SKIP_PLANNING", False))


def _auto_tier_defaults(
    *,
    explicitly_set: set[str] | frozenset[str] | None = None,
    local_embedding: bool = False,
) -> dict[str, object]:
    """Apply hardware-detected defaults for fields the user did NOT set anywhere.

    ``explicitly_set`` 应传 pydantic 的 ``settings.model_fields_set`` —— 它包含
    **所有显式来源**（真实环境变量 / `.env` 文件 / 初始化参数）。**不能只查
    `os.environ`**：`.env` 的值不在 `os.environ` 里，曾经因此把 `.env` 里显式
    配置的字段静默覆盖成硬件档位默认值（issue #232：`.env` 写
    `EMBEDDING_MODEL=qwen3-embedding:0.6b`，运行时被覆盖成 `bge-m3`，
    worker 报 `404 model not found`，排查代价极高）。

    ``local_embedding=True``（``ENABLE_LOCAL_EMBEDDING``）时**不套用硬件档**：
    本地 embedding 的模型由 ``LOCAL_EMBEDDING_MODEL`` 决定（默认
    ``nomic-embed-text`` = 768 维），而硬件档面向的是在线模型
    （bge-m3/1024、Qwen3/2048+）。混用会制造「模型 nomic、维度 1024」的固有
    冲突（issue #196 的启动维度校验会拒绝启动）。此时保留字段默认值
    （768），用户换了本地模型时须显式设置 ``VECTOR_DIMENSION``——启动校验会
    给出可读错误，而不是静默写坏数据。

    **不要在这里对返回值做 `str()`。** 调用方（`app/core/config/__init__.py`）用
    `object.__setattr__` 写进 settings，**绕过 pydantic 的类型校验与转换** ——
    所以这里给的类型就是最终生效的类型。

    曾经这里写的是 `str(getattr(hw, attr))`，于是 `VECTOR_DIMENSION`（int 字段）
    在运行时变成字符串 `'1024'`，而它被直接塞进 ES 的索引 mapping，
    ES 以 `400 mapper_parsing_exception: Property [dims] must be an integer` 拒绝 ——
    **在没把 VECTOR_DIMENSION 写进环境变量的机器上（即全新部署的默认路径），
    索引根本建不出来。**
    """
    if local_embedding:
        return {}
    try:
        from app.core.hardware import detect as _detect

        hw = _detect()
    except Exception:
        return {}
    overrides: dict[str, object] = {}
    explicit = explicitly_set or set()
    for field, attr, env_var in [
        ("EMBEDDING_MODEL", "embedding_model", "EMBEDDING_MODEL"),
        ("VECTOR_DIMENSION", "vector_dim", "VECTOR_DIMENSION"),
    ]:
        if field in explicit or env_var in __import__("os").environ:
            continue
        overrides[field] = getattr(hw, attr)
    return overrides


class AISettings(BaseSettings):
    """AI model, embedding, reranker, vector, and RAG pipeline settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=True,
        extra="ignore",
    )

    # DeepSeek / LLM
    DEEPSEEK_API_KEY: str = ""
    DEEPSEEK_API_URL: str = "https://api.deepseek.com"
    DEEPSEEK_MODEL: str = "deepseek-v4-flash"
    AI_MAX_TOKENS: int = 10000
    AI_STREAM_TIMEOUT: int = 120

    # 成本归因：模型费率表（每 1K token，USD；输入/输出二元组）。
    # 仅做粗估，默认值与迁入前 token_usage._estimate_cost 的硬编码表逐字一致。
    # 配置来源与既有 Settings 一致（YAML profile/bundle/patch、.env JSON、环境变量）。
    # CostRate 的 BeforeValidator 在加载期拒绝长度/类型/NaN 非法值（fail-fast）。
    TOKEN_COST_RATES: dict[str, CostRate] = {
        "deepseek": (0.0005, 0.002),
        "deepseek-chat": (0.0005, 0.002),
        "gpt-4": (0.03, 0.06),
        "gpt-4o": (0.01, 0.03),
        "gpt-4o-mini": (0.00015, 0.0006),
        "claude": (0.008, 0.024),
        "gemini": (0.0005, 0.0015),
    }
    # 未命中上表时的兜底费率（旧实现固定为 DeepSeek-like）。
    TOKEN_COST_DEFAULT_RATE: CostRate = (0.0005, 0.002)

    # issue #467：LLM 连接级快速失败（RAG 查询改写 / 查询分解 / HyDE / 重排 LLM
    # 兜底 / 流式生成共用 `app.core.llm_failfast`）。连接阶段独立短超时：死主机
    # （SYN 被丢弃）不再拖满读超时；连接被拒 / DNS 失败由 APIConnectionError 直接
    # 判定。**读/写阶段的慢与连接建立后的瞬时中断不在此快速失败**——那两类属
    # 可恢复故障，仍走调用方既有超时、重试与降级。默认 1.0s 低于改写站 1.2s
    # 外层预算，保证首个串行调用点也能判定并写入负缓存（<3s 上界的结构前提）；
    # 高延迟链路可上调，但会同比抬高不可达的暴露时间。
    LLM_CONNECT_TIMEOUT_SECONDS: float = Field(default=1.0, gt=0.0)
    # 瞬时故障（408/409/429/5xx 与连接建立后的传输中断）的重试次数。连接类
    # 不可达不在此列——零重试；读/写超时也不重试（已花掉完整读预算，重试只会
    # 成倍放大失败路径耗时）。
    LLM_TRANSIENT_MAX_RETRIES: int = Field(default=1, ge=0, le=5)
    LLM_TRANSIENT_RETRY_BACKOFF_SECONDS: float = Field(default=0.4, ge=0.0)
    # 连接级不可达的进程级负缓存（秒），**按端点（client.base_url）区分**：
    # 一次判定不可达后，窗口内同一端点的调用直接快速失败（任一调用成功即清除）；
    # 不同端点互不封锁。0 = 关闭负缓存。
    LLM_UNREACHABLE_COOLDOWN_SECONDS: float = Field(default=5.0, ge=0.0)

    # ── LLM 自动故障切换（批次四十七）────────────────────────────────────
    # 默认关闭：关闭时 ``create_chat_completion`` 走与修前逐字节相同的单调用
    # 路径（不解析链、不建 provider 客户端、不触碰熔断器）。开启后，主调用在
    # 401/403/429/5xx/连接不可达/建流前超时时，按 ``LLM_FAILOVER_CHAIN`` 顺序
    # 尝试备用 provider；400/422 等调用方错误不切换。**密钥只来自环境变量**，
    # 不进日志/审计/响应；进程级熔断按 provider（name+base_url）隔离。
    LLM_FAILOVER_ENABLED: bool = False
    # JSON 数组，元素 {name, base_url, api_key, model, timeout_seconds?}。
    # 用 str 而非结构化字段是刻意的：非法 JSON / 空数组 / 缺字段必须在运行时
    # 「告警并保持关闭」，不能在 Settings 构造期抛 ValidationError 让进程起不来。
    # 该字段含明文密钥，``mask_secrets`` 会整体打码（--dump-config 不泄露）。
    LLM_FAILOVER_CHAIN: str = ""
    # 备用 provider 失败后的熔断冷却（秒）；窗口内该 provider 被跳过。
    # 任一成功清除。0 = 关闭熔断（每次仍尝试）。
    LLM_FAILOVER_COOLDOWN_SECONDS: float = Field(default=60.0, ge=0.0)

    # ── Agent 模型降级路由（批次五十九）──────────────────────────────────
    # 默认关闭：关闭时 deep 角色模型 = AgentConfig.get_deep_model()，与修前
    # 逐字节一致。开启后，planner/reflector/reviewer/final_synthesis 等
    # "deep" 角色改走 AGENT_MODEL_DOWNGRADE_TARGET（未配置则回退 quick 模型）。
    # 只影响**模型选择**，不改变调用链、failover 语义或任何提示词。
    AGENT_MODEL_DOWNGRADE_ENABLED: bool = False
    # 显式目标模型名；空串 = 使用 AgentConfig.get_quick_model()。
    AGENT_MODEL_DOWNGRADE_TARGET: str = ""

    # 多模态输入（图片）：默认关闭 → 图片一律走 OCR 降级路径，行为与现状完全一致。
    # 只有 MULTIMODAL_ENABLED=true 且模型名命中 VISION_MODEL_ALLOWLIST 时，
    # 才把图片作为 image_url content part 直接交给视觉模型（见 core/multimodal.py）。
    MULTIMODAL_ENABLED: bool = False
    VISION_MODEL_ALLOWLIST: str = ""  # 逗号分隔，如 "deepseek-vl2,qwen2.5-vl-7b"

    # Workflow LLM 节点的环境默认 key（services/workflow_engine.py 的 get_llm）。
    # issue #273：此前引擎用 getattr(settings, 'OPENAI_API_KEY', '')（单引号写法）
    # 兜底读取，但 Settings 无对应字段——extra="ignore" 下 .env 配置被静默吞掉，
    # key 恒为空串（与 #259 同族反向缺口，前两轮全仓扫描因单引号口径漏网）。
    # deepseek 节点复用上方既有 DEEPSEEK_API_KEY，引擎侧已同口径直读。
    OPENAI_API_KEY: str = ""
    DASHSCOPE_API_KEY: str = ""

    # Workflow 单次运行预算（安全审计 M-11）：服务端强制基线，作者配置只能
    # 收紧、不能关闭——未设置 max_tokens/max_cost_usd 时使用默认值，超过 hard
    # 上限一律钳制；节点级 maxTokens 同样按 WORKFLOW_MAX_NODE_TOKENS 钳制，
    # 防止单个节点把整次运行预算一次烧完。
    WORKFLOW_DEFAULT_MAX_TOKENS: int = Field(default=200_000, ge=1)
    WORKFLOW_HARD_MAX_TOKENS: int = Field(default=1_000_000, ge=1)
    WORKFLOW_DEFAULT_MAX_COST_USD: float = Field(default=1.0, ge=0)
    WORKFLOW_HARD_MAX_COST_USD: float = Field(default=10.0, ge=0)
    WORKFLOW_MAX_NODE_TOKENS: int = Field(default=8_192, ge=1)

    # 批次七十一：工作流图执行深度（并行 / 子流程 / HITL）的服务端硬上限。
    # 与预算门禁同风格：作者配置只能在区间内收紧，超过上限一律钳制/拒绝。
    WORKFLOW_MAX_NODES: int = Field(default=200, ge=1)
    WORKFLOW_MAX_DEPTH: int = Field(default=100, ge=1)
    WORKFLOW_MAX_PARALLEL: int = Field(default=8, ge=1)
    WORKFLOW_MAX_DURATION_SECONDS: int = Field(default=900, ge=1)
    WORKFLOW_MAX_SUBWORKFLOW_DEPTH: int = Field(default=5, ge=0)
    WORKFLOW_MAX_LOOP_ITERATIONS: int = Field(default=100, ge=1)
    WORKFLOW_MAX_STEPS: int = Field(default=5_000, ge=1)
    WORKFLOW_DEFAULT_APPROVAL_TIMEOUT_SECONDS: int = Field(default=86_400, ge=1)
    WORKFLOW_HARD_APPROVAL_TIMEOUT_SECONDS: int = Field(default=604_800, ge=1)
    # 恢复租约：一次恢复运行持有 lease token；租约内重复 resume 返回 409，
    # 超过该窗口视为 worker 已崩溃，允许新的恢复接管。
    WORKFLOW_RESUME_LEASE_SECONDS: int = Field(default=120, ge=1)
    # 长节点执行期间的心跳间隔：刷新 checkpoint.saved_at，避免租约过期被误接管。
    WORKFLOW_RESUME_HEARTBEAT_SECONDS: int = Field(default=30, ge=1)

    # Local LLM (Ollama / LocalAI)
    ENABLE_LOCAL_LLM: bool = False
    LOCAL_LLM_URL: str = "http://localhost:11434/v1"
    LOCAL_LLM_MODEL: str = "llama3"

    # Local embedding model
    ENABLE_LOCAL_EMBEDDING: bool = False
    LOCAL_EMBEDDING_MODEL: str = "nomic-embed-text"

    # Embedding — default to local Ollama (free); set env vars for paid API
    # 注：EMBEDDING_BASE_URL 曾是零消费的重复旋钮（真正的旋钮是上方 EMBEDDING_API_URL，
    # 与 #241 已删的 DEEPSEEK_BASE_URL 同形态，issue #242 已删除）。
    EMBEDDING_API_KEY: str | None = None
    EMBEDDING_API_URL: str = "http://localhost:11434/v1"
    EMBEDDING_MODEL: str = "nomic-embed-text"
    # ADR-009 D3：非对称检索查询指令前缀。None=按模型族自动选择
    # （Qwen3-Embedding / BGE-zh / E5），""=强制关闭，非空=自定义前缀。
    EMBEDDING_QUERY_INSTRUCTION: str | None = None

    # issue #196：embedding 一致性契约。
    # - SEND_DIMENSIONS 默认关闭：请求服务端截断会掩盖「VECTOR_DIMENSION 已过期」
    #   的漂移（截断后维度“恰好”匹配 mapping，但模型已经换了）。只有确认
    #   provider 支持 dimensions 截断且确实想用截断时才开启。
    # - 启动 probe：服务可达但返回维度 ≠ VECTOR_DIMENSION → 拒绝启动；
    #   服务不可达 → 显式告警后继续（离线开发属预期）。
    EMBEDDING_SEND_DIMENSIONS: bool = False
    EMBEDDING_STARTUP_PROBE: bool = True
    EMBEDDING_PROBE_TIMEOUT_SECONDS: float = Field(default=5.0, gt=0.0)

    # 批次五十二：索引期 embedding 批处理/限速（性能审计 #5）。
    # - BATCH_SIZE：每次 provider 调用的文本条数（原硬编码 8）。32 是本地
    #   Ollama 与常见在线 provider 都安全的保守值；32–64 为建议区间。
    # - MAX_CONCURRENCY：同时在途的 provider 调用数（背压上限）。批次间用
    #   semaphore 限流，内存里最多保留该数量的批；默认 2 保守，避免瞬时
    #   RPM/TPM 突刺。
    # - RATE_LIMIT_RPM：调用起始速率上限（0 = 不额外限速）。原实现每批固定
    #   sleep 0.25s（与 provider 无关、纯粹浪费墙钟时间）已删除；需要保护
    #   provider RPM 时用本旋钮做令牌桶式限速，无需限速时零等待。
    # - MAX_RETRIES / RETRY_MAX_BACKOFF_SECONDS：瞬时错误（429/超时）重试
    #   必须有界；维度漂移等配置错误仍不重试。MAX_RETRIES 是**总尝试次数**
    #   （含首次），不是“额外重试数”；默认 5 与旧实现的 5 次尝试对齐。
    EMBEDDING_BATCH_SIZE: int = Field(default=32, ge=1, le=256)
    EMBEDDING_MAX_CONCURRENCY: int = Field(default=2, ge=1, le=16)
    EMBEDDING_RATE_LIMIT_RPM: int = Field(default=0, ge=0)
    EMBEDDING_MAX_RETRIES: int = Field(default=5, ge=1, le=10)
    EMBEDDING_RETRY_MAX_BACKOFF_SECONDS: float = Field(default=8.0, ge=0.0, le=60.0)

    # Vector search
    VECTOR_DIMENSION: int = 768  # nomic-embed-text
    # 注：SIMILARITY_THRESHOLD 曾是 README:108 的承诺（默认 0.7），但实现从未存在
    # 对应机制（真实过滤是 retriever.py 的两处 min_score 硬编码），issue #242 已
    # 删除字段与文档承诺。未来若真做「最低相似度」旋钮，应映射 min_score 空间，
    # 属新功能而不是接线。
    # 搜索结果默认数量（issue #242 接线）：供 KnowledgeSearchRequest.top_k 的
    # 默认值使用。注意 chat 检索链路的独立默认值是 5（rag/pipeline.py），
    # 本字段只承诺 README 所说的「搜索」层。
    TOP_K_RESULTS: int = 10

    # RAG retrieval strategy
    RAG_ENABLE_MMR: bool = True
    RAG_MMR_LAMBDA: float = 0.65
    RAG_MMR_CANDIDATE_MULTIPLIER: int = 4
    RAG_HYDE_WEIGHT: float = 0.3

    # #186：提示词正文上限（字符）与展示 snippet 上限（字符）。
    # 提示词正文单一来源是 `prompt_text`（完整 chunk）；超过上限时按
    # context_compressor 的规则式句子抽取截断，不硬切头部。默认值与原硬编码
    # （3000 / 260）一致，行为只在「超限且关键句不在头部」时改善。
    RAG_PROMPT_TEXT_MAX_CHARS: int = Field(default=3000, ge=1)
    RAG_SNIPPET_MAX_CHARS: int = Field(default=260, ge=1)
    # 批次八十四：parent_child 命中子块时，展开父块作为提示词上下文的最大字符数
    # （有界：无论父块行多长，上下文最多截断到此上限）。
    RAG_PARENT_CONTEXT_MAX_CHARS: int = Field(default=8000, ge=1)

    # 引用完整性（批次六十六）：strict 只允许本次检索的 parser_original 证据，
    # legacy 检索文本永不作为证据展示/导出。compat 仅为显式迁移开关——它仍会
    # 输出 ``legacy_unverified`` 标记，绝不冒充原文。默认 strict。
    RAG_SOURCE_PROVENANCE_MODE: Literal["compat", "strict"] = "strict"
    # Phase 3A (ADR-009 D5)：逐断言引用核验开关（纯规则核验，零额外 LLM 调用）。
    RAG_CLAIM_GROUNDING_ENABLED: bool = True

    # Query rewrite (multi-query expansion)
    RAG_ENABLE_QUERY_REWRITE: bool = True
    RAG_QUERY_REWRITE_COUNT: int = 4
    # LLM 改写等待超时（秒）。issue #259：此前 retriever 经 getattr 兜底读取但
    # Settings 无此字段，extra="ignore" 下 .env 配置被静默忽略；现补字段可覆盖。
    # issue #273 顺带：补下界（负数此前可入 Settings）。0 是合法显式值——消费端
    # retriever 以 max(0.2, ·) 钳下限（该偏离由常驻用例钉住）。
    RAG_QUERY_REWRITE_TIMEOUT_SECONDS: float = Field(default=1.2, ge=0.0)

    # Reranker
    RAG_ENABLE_RERANKER: bool = True
    RAG_RERANK_TOP_N: int = 20
    RAG_RERANK_TIMEOUT_SECONDS: float = 8.0

    # issue #209：检索不合格 → 拒答闸门（默认关闭，行为与修前一致）。
    # 消费点只在 chat 生成链路（services/chat_service.run_rag_pipeline 检索后、
    # 生成前），**不**进共享的 search_knowledge_base（REST/agent/workflow 共用，
    # 静默截断会是回归）。阈值与重排绝对分同一口径：本地 CE 是原始 logit、
    # 智谱是 relevance_score 0–1、LLM 兜底是自报 0–10 分——三种口径不可互换，
    # 必须按**实际启用的 reranker** 用 backend/evals 金标集校准后再开启。
    # None = 不启用闸门。NaN/Inf 在配置加载期即拒绝（否则 NaN 恒「通过」、
    # Inf 恒「拒答」，且都没有可读信号）。
    RAG_RELEVANCE_GATE_THRESHOLD: float | None = Field(default=None, allow_inf_nan=False)

    # Local cross-encoder reranker (free, no API cost).
    # 批次六十九：True = 「本地依赖可导入时优先」。torch/sentence-transformers
    # **不在**默认 requirements/Docker 镜像（约 2GB）；缺失时自动落到已配置的
    # zhipu/LLM 后备，并由 /health、/readyz 与检索响应显式暴露真实
    # rerank_provider/rerank_degraded——绝不静默假装 local 生效。
    # 需要 local 的部署：pip install -r backend/requirements-rerank.txt（或
    # Docker build --build-arg INSTALL_RERANK=true）。
    RERANK_USE_LOCAL: bool = True
    RERANK_LOCAL_MODEL: str = "BAAI/bge-reranker-base"
    # ADR-009 D3：禁止在缺失本地依赖或未配专用 Rerank API 时静默回退到昂贵
    # 对话模型跑 Top-20 重排；必须显式开启才允许 LLM 重排后备。
    RERANK_ALLOW_LLM_FALLBACK: bool = False

    # Reranker API fallback — None = disabled, only use local BGE
    RERANK_API_KEY: str | None = None
    RERANK_API_URL: str | None = None
    # issue #190：默认值移到 reranker 的解析器（RERANK_MODEL → legacy
    # RAG_RERANK_MODEL → 协议默认 "rerank"）。此处保留 None 才能让
    # legacy 别名在未显式设置 RERANK_MODEL 时真正生效。
    RERANK_MODEL: str | None = None

    # Legacy reranker env var aliases
    RAG_RERANK_MODEL: str | None = None
    RAG_RERANK_API_KEY: str | None = None
    RAG_RERANK_API_URL: str | None = None

    # Elasticsearch
    ELASTICSEARCH_VERIFY_CERTS: bool = False
    ELASTICSEARCH_REPLICAS: int = 0
    # ADR-009 D3：ES v2 主分片数（仅新建索引生效）、读写分离别名与原位过滤开关。
    ELASTICSEARCH_SHARDS: int = Field(default=1, ge=1, le=64)
    ELASTICSEARCH_READ_ALIAS: str = ""
    ELASTICSEARCH_WRITE_ALIAS: str = ""
    ES_IN_PLACE_KB_FILTER_ENABLED: bool = False
    ES_IN_PLACE_ACL_ENABLED: bool = False
    # ADR-009 D3：默认开启 HNSW kNN 向量臂；若底层旧索引 mapping 不支持，
    # retriever 会自动进入 60s 冷却并回退 script_score。
    ES_VECTOR_KNN_ENABLED: bool = True

    # Retrieval cache + retry
    RAG_ENABLE_CACHE: bool = True
    RAG_CACHE_TTL_SECONDS: int = 600
    RAG_CACHE_MAX_SIZE: int = 1000
    # 批次四十九：viewer 维度精确缓存（键含 viewer ACL 指纹 + acl_generation）。
    # 默认开启；置 False 时 viewer 请求恢复「每次重跑」的旧行为（仅应急开关）。
    RAG_CACHE_VIEWER_SCOPED_ENABLED: bool = True
    # 正常空结果的短负缓存 TTL（秒）。0 = 不缓存空结果（回到 issue #292 旧口径）。
    RAG_CACHE_EMPTY_TTL_SECONDS: int = Field(default=30, ge=0)
    # viewer ACL 指纹 memo TTL（秒）：键含组织/用户/代次，代次 bump 即失效；
    # 仅消除热路径 DB 查询，0 = 每次重新计算（最保守）。
    RAG_CACHE_ACL_FP_TTL_SECONDS: int = Field(default=10, ge=0)
    RAG_RETRIEVAL_MAX_RETRIES: int = 2

    # Semantic cache（rag/cache.py 的 SemanticCache）。issue #259：此前经
    # getattr(settings, …) 兜底读取但 Settings 无字段，.env 配置被静默忽略；
    # 现补字段，类型/默认值与原 getattr 兜底一致。issue #273 顺带：补合理性校验
    # （阈值 [0,1]；TTL ≥0——负值此前可入 Settings，setex 报 invalid expire）。
    SEMANTIC_CACHE_THRESHOLD: float = Field(default=0.92, ge=0.0, le=1.0)
    SEMANTIC_CACHE_TTL_SECONDS: int = Field(default=3600, ge=0)
    # issue #195：阈值 0.92 只能做粗筛——相邻条款（第七条 vs 第十三条）或
    # 同句式换实体（北京 vs 上海）的向量余弦也在阈值内，会跨问题返回他人的
    # sources（检索链）/ 完整答案（问答链）。两个语义缓存命名空间因此默认
    # 关闭：检索 sources（精确缓存 RetrievalCache 已按 query+org+top_k 足够）
    # 与问答 answer。显式开启后，命中仍必须通过条号/数字/实体等价判定
    # （rag/cache.py::queries_equivalent），阈值不是唯一判据。
    SEMANTIC_CACHE_RETRIEVAL_ENABLED: bool = False
    SEMANTIC_CACHE_ANSWER_ENABLED: bool = False

    # Query decomposition (multi-perspective RAG)
    RAG_ENABLE_QUERY_DECOMPOSITION: bool = True
    RAG_DECOMPOSITION_MAX_SUBQUERIES: int = 4

    # GraphRAG retrieval arm（批次五十四）：默认关闭，开启后作为 keyword/vector
    # 之外的第三路 RRF 候选。图谱候选必须有真实 chunk 证据，并在取 chunk 前
    # 应用 viewer/org ACL；图谱臂失败/超时降级为空，不影响 hybrid 臂。
    GRAPH_RAG_ENABLED: bool = False
    # 1–2 跳（任务书口径）；超过 2 跳不做。
    GRAPH_RAG_MAX_HOPS: int = Field(default=2, ge=1, le=2)
    GRAPH_RAG_MAX_SEEDS: int = Field(default=5, ge=1, le=20)
    GRAPH_RAG_MAX_NEIGHBORS: int = Field(default=20, ge=1, le=100)
    GRAPH_RAG_MAX_CANDIDATES: int = Field(default=20, ge=1, le=100)
    GRAPH_RAG_MIN_CONFIDENCE: float = Field(default=0.3, ge=0.0, le=1.0)
    # 图谱臂在 RRF 中的权重：图谱是**支持性**第三路（2 跳扩展噪声高于
    # 词面/向量臂）。0.1 由 graph_multihop 切片校准：低权重避免图候选把
    # exact 命中挤下榜首，同时在 hybrid 空结果/弱结果查询上补召回；0 = 关闭融合。
    GRAPH_RAG_RRF_WEIGHT: float = Field(default=0.1, ge=0.0, le=1.0)
    # 检索臂延迟预算（秒）：超时按空结果降级（只记指标/debug，不污染 degraded）。
    GRAPH_RAG_TIMEOUT_SECONDS: float = Field(default=0.5, ge=0.05, le=10.0)
    # 抽取：按 chunk 批量调用；单批超时回退正则。模型空 = DEEPSEEK_MODEL。
    GRAPH_RAG_EXTRACT_MODEL: str | None = None
    GRAPH_RAG_EXTRACT_BATCH_SIZE: int = Field(default=4, ge=1, le=20)
    GRAPH_RAG_EXTRACT_TIMEOUT_SECONDS: float = Field(default=60.0, ge=1.0, le=300.0)
    # 单批 LLM 超时（不超过文档总预算）；超时批回退正则，不拖死 worker。
    GRAPH_RAG_EXTRACT_BATCH_TIMEOUT_SECONDS: float = Field(default=20.0, ge=1.0, le=120.0)
    GRAPH_RAG_EXTRACT_MAX_ENTITIES_PER_CHUNK: int = Field(default=10, ge=1, le=50)
    GRAPH_RAG_EXTRACT_MAX_RELATIONS_PER_CHUNK: int = Field(default=10, ge=1, le=50)
    # 查询侧 LLM 实体抽取（默认关闭：词表/别名匹配是确定性路径）。
    GRAPH_RAG_QUERY_LLM_ENABLED: bool = False

    # Privacy & security
    ENABLE_PII_MASKING: bool = True

    # Code execution sandbox — issue #206：闭集校验 + fail-closed 语义。
    #   "auto"   — Docker 可用时走容器，不可用时**拒绝执行**（不再静默回落进程内）；
    #   "docker" — 仅容器，Docker 不可用即拒绝；
    #   "ast"    — 显式选择进程内 AST 沙箱（子进程执行，仅 AST 白名单约束）。
    # 未知值在配置加载期即 ValidationError；auto/docker 的拒绝发生在执行侧
    # （见 docker_sandbox.resolve_sandbox_mode）。
    SANDBOX_MODE: Literal["auto", "docker", "ast"] = "auto"
    SANDBOX_DOCKER_IMAGE: str = "python:3.11-slim"
    SANDBOX_DOCKER_MEMORY_MB: int = 256
    SANDBOX_DOCKER_NETWORK: str = "none"
    SANDBOX_DOCKER_TIMEOUT_SECONDS: int = 30

    # ── 会话工作区（批次五十八）────────────────────────────────────────────
    # 每个聊天会话一个持久、租户/用户隔离的虚拟文件空间（MinIO 对象 + MySQL
    # manifest）。配额在写入前按 session/org 两级原子校验；TTL 到期由 reaper
    # 标记删除并释放额度（对象只在其最后引用消失后移除）。
    WORKSPACE_ENABLED: bool = True
    # 单文件上限（字节）；API 与工具层同源校验，超限 413/结构化失败。
    WORKSPACE_MAX_FILE_BYTES: int = 10 * 1024 * 1024
    # 单会话文件数 / 字节上限。
    WORKSPACE_MAX_FILES_PER_SESSION: int = 500
    WORKSPACE_MAX_BYTES_PER_SESSION: int = 100 * 1024 * 1024
    # 组织级文件数 / 字节上限（跨所有会话）。
    WORKSPACE_MAX_FILES_PER_ORG: int = 20000
    WORKSPACE_MAX_BYTES_PER_ORG: int = 2 * 1024 * 1024 * 1024
    # 文件 TTL（天）；0 = 不自动过期。写入/重命名时刷新。
    WORKSPACE_TTL_DAYS: int = 30
    # 周期 reaper（web 入口启动；多实例靠条件 UPDATE 互斥）。
    WORKSPACE_REAPER_ENABLED: bool = True
    WORKSPACE_REAPER_INTERVAL_SECONDS: int = 3600
    WORKSPACE_REAPER_BATCH_SIZE: int = 100
    # workspace_read 工具单次返回上限（超出按结构化失败，绝不静默截断正文）。
    WORKSPACE_MAX_READ_BYTES: int = 512 * 1024
    # 沙箱挂载时 copy-in 的总字节上限；超过则拒绝执行（不静默给部分快照）。
    WORKSPACE_SANDBOX_MAX_BYTES: int = 64 * 1024 * 1024
    # 孤儿对象 GC：覆盖写/回滚失败留下的无引用对象，必须超过宽限期才删除，
    # 避免删掉并发写者刚复制、尚未提交 manifest 的最终对象。
    WORKSPACE_ORPHAN_GRACE_SECONDS: int = 3600
    WORKSPACE_ORPHAN_GC_BATCH: int = 200
    # 事务级并发重试（MySQL 死锁 1213/1205、SQLite locked、唯一键冲突）。
    # 10 路上限压测下 3 次不够；10 次指数退避是仍可解释的有界值。
    WORKSPACE_WRITE_RETRY_ATTEMPTS: int = 10

    # Persistent terminal（issue #477）：容器持久 PTY + WebSocket。
    # 默认关闭——开启后 backend 进程需要 Docker socket（= 宿主 root 等价权限），
    # 只应通过显式 overlay（backend/docker-compose.terminal.yml）启用。
    # 语义：TERMINAL_ENABLED=false 或 SANDBOX_MODE=ast 或 Docker 不可达时，
    # 所有终端 API / 工具一律 503 / terminal_disabled，绝不创建半成品资源。
    TERMINAL_ENABLED: bool = False
    # 空串 = 回落到 SANDBOX_DOCKER_IMAGE；显式覆盖时也必须固定 tag/digest
    # （禁止 latest），保证容器基线与审计可复现。
    TERMINAL_CONTAINER_IMAGE: str = ""
    TERMINAL_IDLE_TIMEOUT_SECONDS: int = Field(default=900, gt=0)
    TERMINAL_MAX_LIFETIME_SECONDS: int = Field(default=3600, gt=0)
    TERMINAL_MAX_PER_USER: int = Field(default=3, ge=1)
    TERMINAL_MAX_PER_ORG: int = Field(default=10, ge=1)
    TERMINAL_RING_BUFFER_BYTES: int = Field(default=262144, ge=1024)
    TERMINAL_MAX_READ_BYTES: int = Field(default=65536, ge=1)
    TERMINAL_MAX_INPUT_BYTES: int = Field(default=65536, ge=1)
    TERMINAL_TICKET_TTL_SECONDS: int = Field(default=60, gt=0)
    # true 时 executor 对 terminal_* 强制走人工审批（即使 approval_mode="never"）；
    # 无审批通道时 fail-closed（结构化 approval_denied），绝不静默执行。
    TERMINAL_REQUIRE_APPROVAL: bool = True

    # 最终综合阶段 2 的内部灰度门。默认 False；只用于 fake-provider 验证单一
    # 最终综合与质量链，不代表 final-only resume、done.final_answer 或会话迁移
    # 已经实现，也不得据此在真实环境默认启用。
    AGENT_UNIFIED_FINAL_ENABLED: bool = False
    # 意图路由快跳过规划开关（ADR-009 D4）。默认 False，保持既有规划行为不变；
    # 开启后，低复杂度 fast_rag / direct_chat 请求跳过规划 LLM 调用直出单步计划。
    AGENT_INTENT_ROUTER_FAST_SKIP_PLANNING: bool = False

    # Observability — Langfuse
    # Deprecated candidate（issue #510 第三步待仓库所有者批准删除；未获批准前
    # 文件/依赖/埋点全部保留）。显式总开关：默认 True 维持既有语义
    # （配了 key 才真正启用）；置 false 可在保留代码的同时彻底关闭。
    LANGFUSE_ENABLED: bool = True
    LANGFUSE_PUBLIC_KEY: str = ""
    LANGFUSE_SECRET_KEY: str = ""
    LANGFUSE_HOST: str = "https://cloud.langfuse.com"
