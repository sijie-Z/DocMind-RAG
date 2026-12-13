"""Prometheus metrics registry — fully lazy with no-op fallback.

prometheus_client has known multiprocess deadlock issues on Windows + Git Bash.
To keep the import chain fast and reliable, ALL metrics are no-op by default.
To enable real metrics, set PROMETHEUS_ENABLED=true before the first import.

Module-level objects (AGENT_PLANNING_TOTAL, etc.) exist and accept .inc() / .observe()
calls without importing prometheus_client. They silently no-op unless enabled.

Usage:
    from app.core.prometheus import AGENT_TOOL_CALLS
    AGENT_TOOL_CALLS.labels(tool="feishu", result="success").inc()  # no-op unless enabled
"""

import logging
import os
import threading
from typing import Any

logger = logging.getLogger(__name__)


def _resolve_enabled() -> bool:
    """总开关判定（issue #207）：真实环境变量优先；其次读 settings ——
    让 **.env 配置也能生效**（此前只看 os.environ，.env 里的开关无效，
    与 #232 同源）。settings 不可用（极端导入顺序）时安全回退 False。
    """
    env = os.environ.get("PROMETHEUS_ENABLED", "")
    if env:
        return env.lower() in ("1", "true", "yes")
    try:
        from app.core.config import settings

        return bool(getattr(settings, "PROMETHEUS_ENABLED", False))
    except Exception:
        return False


_METRICS_ENABLED = _resolve_enabled()
_lock = threading.Lock()
_real_metrics: dict[str, Any] | None = None
# issue #301：构建失败必须显形——记录失败原因并保证 ERROR 日志只打一次；
# /metrics 导出据此输出「不可用」自曝行（区别于「未启用」的声明性空输出）。
_build_failure: Exception | None = None
_build_failure_logged = False


class _NoopMetric:
    """Silent no-op — accepts all method calls, does nothing."""

    __slots__ = ()

    def inc(self, amount=1, **labels):
        pass

    def dec(self, amount=1, **labels):
        pass

    def observe(self, amount, **labels):
        pass

    def labels(self, **label_values):
        return self

    def set(self, value):
        pass

    def __repr__(self):
        return "<NoopMetric>"


class _LazyMetric:
    """Module-level metric that delegates to real or no-op implementation."""

    __slots__ = ("_name",)

    def __init__(self, name: str):
        self._name = name

    def _get(self):
        r = _get_real()
        return r.get(self._name) if r is not None else _NOOP

    def inc(self, amount=1, **labels):
        self._get().inc(amount, **labels)

    def dec(self, amount=1, **labels):
        self._get().dec(amount, **labels)

    def observe(self, amount, **labels):
        self._get().observe(amount, **labels)

    def labels(self, **label_values):
        return self._get().labels(**label_values)

    def set(self, value):
        self._get().set(value)

    def __repr__(self):
        return f"<LazyMetric:{self._name}>"


_NOOP = _NoopMetric()


def _get_real() -> dict[str, Any] | None:
    """Load real prometheus_client metrics on first call (if enabled).

    构建失败不再静默（issue #301）：记 ERROR 日志（每进程一次）并记录失败原因，
    所有埋点维持 no-op；`get_prometheus_metrics()` 会输出显式「不可用」自曝行，
    /metrics 不再无声地少掉整族指标。
    """
    global _real_metrics, _build_failure, _build_failure_logged
    if _real_metrics is not None:
        return _real_metrics
    if not _METRICS_ENABLED:
        return None
    with _lock:
        if _real_metrics is not None:
            return _real_metrics
        try:
            _real_metrics = _build_metrics()
            _build_failure = None
            return _real_metrics
        except Exception as exc:
            _build_failure = exc
            if not _build_failure_logged:
                _build_failure_logged = True
                logger.error(
                    "Prometheus 指标构建失败（%s: %s）：全部埋点降级为 no-op，"
                    "/metrics 将输出不可用自曝行",
                    type(exc).__name__,
                    exc,
                    exc_info=True,
                )
            return None


def _build_metrics() -> dict[str, Any]:
    """Create all prometheus_client metric objects."""
    from prometheus_client import Counter, Gauge, Histogram

    m: dict[str, Any] = {}
    m["RAG_RETRIEVAL_TOTAL"] = Counter("rag_retrieval_total", "Total RAG retrieval attempts")
    m["RAG_RETRIEVAL_HITS"] = Counter(
        "rag_retrieval_hits", "Retrievals that returned at least one document"
    )
    m["RAG_RETRIEVAL_ERRORS"] = Counter(
        "rag_retrieval_errors", "Retrieval attempts that raised an exception"
    )
    # issue #292：检索故障/超时的终态口径（state: failed / timeout / degraded）。
    # 与 RAG_RETRIEVAL_ERRORS（按次重试计数）不同，这里按「最终结论」计数：
    # failed/timeout = 未得出结论的查询；degraded = 有结果但检索臂降级。
    m["RAG_RETRIEVAL_UNAVAILABLE"] = Counter(
        "rag_retrieval_unavailable_total",
        "Retrievals that could not conclude (backend failure/timeout) or ran degraded",
        ["state"],
    )
    m["RAG_RETRIEVAL_LATENCY"] = Histogram(
        "rag_retrieval_latency_seconds",
        "RAG retrieval latency",
        buckets=[0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0],
    )
    # 批次五十四：GraphRAG 检索臂 / 抽取的独立观测口径。
    # outcome: ok / empty / disabled / error / timeout；失败只记指标，不进
    # pipeline 的 degraded（可选臂不得把正常检索拖成故障态）。
    m["GRAPH_RAG_RETRIEVAL_TOTAL"] = Counter(
        "graph_rag_retrieval_total",
        "GraphRAG retrieval arm executions by outcome",
        ["outcome"],
    )
    m["GRAPH_RAG_RETRIEVAL_LATENCY"] = Histogram(
        "graph_rag_retrieval_latency_seconds",
        "GraphRAG retrieval arm latency",
        buckets=[0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5],
    )
    m["GRAPH_RAG_CANDIDATES"] = Histogram(
        "graph_rag_candidates",
        "GraphRAG candidates produced per query",
        buckets=[0, 1, 2, 3, 5, 8, 13, 21, 34],
    )
    m["GRAPH_RAG_EXTRACTION_TOTAL"] = Counter(
        "graph_rag_extraction_total",
        "GraphRAG document extractions by method",
        ["method"],
    )
    m["GRAPH_RAG_EXTRACTION_LATENCY"] = Histogram(
        "graph_rag_extraction_latency_seconds",
        "GraphRAG chunk-batched extraction latency",
        buckets=[0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0],
    )
    m["RAG_CACHE_HITS"] = Counter("rag_cache_hits_total", "Cache hits", ["cache_type"])
    m["RAG_CACHE_MISSES"] = Counter("rag_cache_misses_total", "Cache misses")
    m["RAG_CACHE_EVICTIONS"] = Counter(
        "rag_cache_evictions_total", "Cache evictions", ["cache_type"]
    )
    m["LLM_REQUEST_TOTAL"] = Counter("rag_llm_requests_total", "Total LLM API requests")
    m["LLM_REQUEST_ERRORS"] = Counter(
        "rag_llm_request_errors_total", "LLM API requests that failed"
    )
    m["LLM_TOKENS"] = Counter("rag_llm_tokens_total", "LLM tokens consumed", ["direction"])
    # agent（PER 环 + 工具内调用）独立口径（issue #239 minor-9）：此前与 RAG 侧
    # 共用 rag_llm_tokens_total，观测上无法拆分两条链路。model 标签由 usage.py
    # 从 response.model 提取（取不到回退 "unknown"）。
    m["AGENT_TOKENS"] = Counter(
        "agent_tokens_total",
        "Agent-side LLM tokens consumed (PER loop + tool-internal calls)",
        ["model", "direction"],
    )
    m["LLM_LATENCY"] = Histogram(
        "rag_llm_latency_seconds",
        "LLM streaming response latency",
        buckets=[0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0],
    )
    m["RAG_GROUNDED_TOTAL"] = Counter("rag_grounded_total", "Total groundedness checks")
    m["RAG_GROUNDED_HITS"] = Counter("rag_grounded_hits", "Responses with source citations")
    m["RAG_RERANK_LATENCY"] = Histogram(
        "rag_rerank_latency_seconds",
        "Reranker latency",
        buckets=[0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0],
    )
    # issue #189：path/outcome 标签让「走了哪条重排路径 / 是否降级」可直接聚合查询
    # （修前只有裸计数，降级与正常无从区分）。
    m["RAG_RERANK_TOTAL"] = Counter(
        "rag_rerank_total", "Total rerank operations", ["path", "outcome"]
    )
    # issue #209：检索相关度闸门的终态口径（outcome: pass / refused /
    # strict_refused / fail_open_no_scores）。fail_open 表示阈值已配置但重排器
    # 没有产出绝对分（降级/关闭）——按 fail-open 放行，但绝不静默。
    m["RAG_RELEVANCE_GATE_TOTAL"] = Counter(
        "rag_relevance_gate_total", "RAG relevance gate decisions", ["outcome"]
    )
    m["RAG_QUERY_INTENT"] = Counter(
        "rag_query_intent_total", "Query intent classifications", ["intent"]
    )
    m["RAG_QUERY_REWRITE_TOTAL"] = Counter("rag_query_rewrite_total", "Query rewrite operations")
    m["RAG_ADAPTIVE_STRATEGY"] = Counter(
        "rag_adaptive_strategy_total", "Adaptive RAG strategy", ["strategy"]
    )
    m["RAG_PIPELINE_IN_FLIGHT"] = Gauge(
        "rag_pipeline_in_flight", "Currently executing RAG pipeline operations"
    )
    m["RAG_EVAL_TOTAL"] = Counter("rag_eval_total", "Total RAG evaluation runs")
    m["RAG_EVAL_FAITHFULNESS"] = Histogram(
        "rag_eval_faithfulness_score",
        "Faithfulness scores",
        buckets=[0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0],
    )
    m["RAG_EVAL_RELEVANCY"] = Histogram(
        "rag_eval_relevancy_score",
        "Relevancy scores",
        buckets=[0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0],
    )
    m["RAG_EVAL_CONTEXT_PRECISION"] = Histogram(
        "rag_eval_context_precision_score",
        "Context precision",
        buckets=[0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0],
    )
    # 批次 79：引用核验/legacy 滚动的健康口径。surface 区分 chat/agent/search/
    # public_kb/read；reason 区分 legacy_marker/source_unavailable/snapshot_drift
    # 等。strict 迁移期间「legacy 还有多少」必须可观测，而不是只看拒答率。
    m["CITATION_LEGACY_SOURCES"] = Counter(
        "citation_legacy_sources_total",
        "Citations served without a verifiable stored parser original",
        ["surface", "reason"],
    )
    m["CITATION_VERIFICATION_TOTAL"] = Counter(
        "citation_verification_total",
        "Independent citation source verification decisions",
        ["surface", "result"],
    )
    m["AGENT_PLANNING_TOTAL"] = Counter("agent_planning_total", "Total planning attempts")
    m["AGENT_PLANNING_LATENCY"] = Histogram(
        "agent_planning_latency_seconds",
        "Planning latency",
        buckets=[0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0],
    )
    m["AGENT_EXECUTION_STEPS"] = Counter(
        "agent_execution_steps_total", "Total execution steps performed"
    )
    m["AGENT_TOOL_CALLS"] = Counter("agent_tool_calls_total", "Tool calls", ["tool", "result"])
    m["AGENT_TOOL_LATENCY"] = Histogram(
        "agent_tool_latency_seconds",
        "Per-tool execution latency",
        buckets=[0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0],
    )
    m["AGENT_REFLECTION_DECISIONS"] = Counter(
        "agent_reflection_decisions_total", "Reflection decisions", ["decision"]
    )
    m["AGENT_MEMORY_RECALLS"] = Counter(
        "agent_memory_recalls_total", "Memory recall attempts", ["result"]
    )
    m["AGENT_FEEDBACK_TOTAL"] = Counter("agent_feedback_total", "User feedback", ["feedback_type"])
    # 批次七十：不可信内容影响审计面——只含工具名/来源/信号/决策，绝不含正文。
    m["AGENT_UNTRUSTED_INFLUENCE"] = Counter(
        "agent_untrusted_influence_total",
        "High-risk tool calls gated by untrusted-content influence",
        ["tool", "source", "signal", "decision"],
    )
    # User Commands（issue #475）：命令执行审计面——按命令名与结果
    # （success / 具体错误码）计数；失败可查（issue #475 任务 5）。
    m["AGENT_COMMAND_EXECUTIONS"] = Counter(
        "agent_command_executions_total", "User command executions", ["command", "result"]
    )
    # SDK / JSON-RPC（issue #480）：方法调用数（按方法+结果）与耗时分布。
    m["RPC_REQUESTS_TOTAL"] = Counter(
        "docmind_rpc_requests_total", "JSON-RPC method calls", ["method", "result"]
    )
    m["RPC_REQUEST_DURATION"] = Histogram(
        "docmind_rpc_request_duration_ms",
        "JSON-RPC method duration (ms)",
        ["method"],
        buckets=(5, 20, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000),
    )
    # Persistent terminal（issue #477）：会话数 / 寿命 / 字节吞吐 / 退出原因。
    # 异常退出单列（status=error 或 exit_code≠0），便于直接告警。
    m["TERMINAL_SESSIONS_ACTIVE"] = Gauge(
        "terminal_sessions_active", "Currently active persistent terminal sessions"
    )
    m["TERMINAL_SESSION_LIFETIME"] = Histogram(
        "terminal_session_lifetime_seconds",
        "Persistent terminal session lifetime",
        buckets=[10, 30, 60, 120, 300, 600, 900, 1800, 3600],
    )
    m["TERMINAL_BYTES_TOTAL"] = Counter(
        "terminal_bytes_total", "Persistent terminal I/O bytes", ["direction"]
    )
    m["TERMINAL_EXITS_TOTAL"] = Counter(
        "terminal_exits_total", "Persistent terminal session exits", ["reason"]
    )
    m["TERMINAL_ABNORMAL_EXITS_TOTAL"] = Counter(
        "terminal_abnormal_exits_total",
        "Persistent terminal sessions that exited abnormally (error or non-zero code)",
    )
    # Hooks（issue #474）：扩展点执行审计面——每次 hook 执行/失败都计数与计时。
    # outcome ∈ allow/deny/modify/ask/error/timeout/invalid_decision；失败不得静默。
    m["HOOK_EXECUTIONS"] = Counter(
        "docmind_hook_executions_total", "Hook executions", ["event", "hook", "outcome"]
    )
    m["HOOK_DURATION"] = Histogram(
        "docmind_hook_duration_seconds",
        "Hook execution duration",
        ["event", "hook"],
        buckets=[0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0],
    )
    # Webhook runtime（issue #478）：投递终态、poll 循环异常、幂等降级、限流。
    m["WEBHOOK_DELIVERY_TOTAL"] = Counter(
        "webhook_delivery_total", "Webhook delivery processing outcomes", ["status"]
    )
    m["WEBHOOK_POLL_ERRORS_TOTAL"] = Counter(
        "webhook_poll_errors_total", "Webhook outbox poll loop errors"
    )
    m["WEBHOOK_IDEMPOTENCY_REDIS_FALLBACK_TOTAL"] = Counter(
        "webhook_idempotency_redis_fallback_total",
        "Webhook idempotency checks degraded to DB-only (Redis unavailable)",
    )
    m["WEBHOOK_RATE_LIMITED_TOTAL"] = Counter(
        "webhook_rate_limited_total", "Webhook deliveries rejected by rate limit"
    )
    # IM 网关（批次五十七）：入站事件、回复投递、限流、poll 异常。
    m["IM_INBOUND_EVENTS_TOTAL"] = Counter(
        "im_inbound_events_total",
        "IM inbound events by provider and outcome",
        ["provider", "status"],
    )
    m["IM_REPLY_TOTAL"] = Counter(
        "im_reply_total", "IM reply deliveries by provider and outcome", ["provider", "status"]
    )
    m["IM_RATE_LIMITED_TOTAL"] = Counter(
        "im_rate_limited_total", "IM inbound requests rejected by rate limit"
    )
    m["IM_POLL_ERRORS_TOTAL"] = Counter("im_poll_errors_total", "IM outbox poll loop errors")
    # Agent Runtime（批次五十三）：Run 状态计数、审批等待时长、审批恢复次数、
    # 租约过期/对账动作、worker 在飞任务数。worker 侧指标为进程内计数（worker
    # 通过心跳文件暴露存活；/metrics 由 API 进程导出）。
    m["AGENT_RUN_STATE_TOTAL"] = Counter(
        "agent_run_state_total", "Agent run state transitions", ["state"]
    )
    m["AGENT_APPROVAL_WAIT_SECONDS"] = Histogram(
        "agent_approval_wait_seconds",
        "Time a run waited for a human approval decision",
        buckets=[1, 5, 15, 30, 60, 120, 300, 600, 1800, 3600, 86_400],
    )
    m["AGENT_APPROVAL_RESUME_TOTAL"] = Counter(
        "agent_approval_resume_total",
        "Approval decisions that resumed a run",
        ["mode", "decision"],
    )
    m["AGENT_LEASE_EXPIRY_TOTAL"] = Counter(
        "agent_lease_expiry_total", "Runs reclaimed after their execution lease expired"
    )
    m["AGENT_RECONCILE_TOTAL"] = Counter(
        "agent_reconcile_total", "Agent runtime reconciliation actions", ["action"]
    )
    m["AGENT_WORKER_INFLIGHT_RUNS"] = Gauge(
        "agent_worker_inflight_runs", "Currently executing agent runs in this worker"
    )
    # 组织预算策略（批次六十一）：读取失败 fail-open 与告警派发失败都必须
    # 有可观测计数——降级不得静默。
    m["BUDGET_POLICY_READ_FAILURES"] = Counter(
        "org_budget_policy_read_failures_total",
        "Organization budget policy reads that failed open (unlimited)",
    )
    m["BUDGET_ALERT_DISPATCH_FAILURES"] = Counter(
        "org_budget_alert_dispatch_failures_total",
        "Organization budget alert dispatches that failed (non-blocking)",
    )
    m["BUDGET_ALERT_NOTIFY_FAILURES"] = Counter(
        "org_budget_alert_notify_failures_total",
        "Organization budget alert notifications that failed per recipient",
    )
    m["BUDGET_ALERT_COMMIT_FAILURES"] = Counter(
        "org_budget_alert_commit_failures_total",
        "Organization budget alert rows that could not be committed",
    )
    m["BUDGET_NO_ORG_CONTEXT_TOTAL"] = Counter(
        "org_budget_no_org_context_total",
        "Budget evaluations skipped because the caller has no organization context",
    )
    m["BUDGET_UNGATED_SURFACE_TOTAL"] = Counter(
        "org_budget_ungated_surface_total",
        "LLM surfaces intentionally outside organization budget policy",
        ["surface"],
    )
    # 邮件 outbox 自动排空（批次七十八）：领取/投递结果与「无 SMTP 配置」都
    # 必须有计数——无配置时保持 pending 且不累加 attempts，靠该计数观测。
    m["EMAIL_OUTBOX_CLAIMED_TOTAL"] = Counter(
        "email_outbox_claimed_total", "Email outbox rows claimed for delivery"
    )
    m["EMAIL_OUTBOX_SENT_TOTAL"] = Counter(
        "email_outbox_sent_total", "Email outbox rows delivered successfully"
    )
    m["EMAIL_OUTBOX_FAILED_TOTAL"] = Counter(
        "email_outbox_failed_total", "Email outbox rows that failed delivery attempts"
    )
    m["EMAIL_OUTBOX_NO_CONFIG_TOTAL"] = Counter(
        "email_outbox_no_config_total",
        "Email outbox rows kept pending because no SMTP configuration exists",
    )
    m["EMAIL_OUTBOX_DRAIN_ERRORS_TOTAL"] = Counter(
        "email_outbox_drain_errors_total", "Email outbox drain loop iterations that failed"
    )
    return m


# ── Module-level convenience accessors (backward compat) ──
# These are real module objects that existing importers reference.
# They delegate to real or no-op metrics at runtime.

RAG_RETRIEVAL_TOTAL = _LazyMetric("RAG_RETRIEVAL_TOTAL")
RAG_RETRIEVAL_HITS = _LazyMetric("RAG_RETRIEVAL_HITS")
RAG_RETRIEVAL_ERRORS = _LazyMetric("RAG_RETRIEVAL_ERRORS")
RAG_RETRIEVAL_UNAVAILABLE = _LazyMetric("RAG_RETRIEVAL_UNAVAILABLE")
RAG_RETRIEVAL_LATENCY = _LazyMetric("RAG_RETRIEVAL_LATENCY")
GRAPH_RAG_RETRIEVAL_TOTAL = _LazyMetric("GRAPH_RAG_RETRIEVAL_TOTAL")
GRAPH_RAG_RETRIEVAL_LATENCY = _LazyMetric("GRAPH_RAG_RETRIEVAL_LATENCY")
GRAPH_RAG_CANDIDATES = _LazyMetric("GRAPH_RAG_CANDIDATES")
GRAPH_RAG_EXTRACTION_TOTAL = _LazyMetric("GRAPH_RAG_EXTRACTION_TOTAL")
GRAPH_RAG_EXTRACTION_LATENCY = _LazyMetric("GRAPH_RAG_EXTRACTION_LATENCY")
RAG_CACHE_HITS = _LazyMetric("RAG_CACHE_HITS")
RAG_CACHE_MISSES = _LazyMetric("RAG_CACHE_MISSES")
RAG_CACHE_EVICTIONS = _LazyMetric("RAG_CACHE_EVICTIONS")
LLM_REQUEST_TOTAL = _LazyMetric("LLM_REQUEST_TOTAL")
LLM_REQUEST_ERRORS = _LazyMetric("LLM_REQUEST_ERRORS")
LLM_TOKENS = _LazyMetric("LLM_TOKENS")
AGENT_TOKENS = _LazyMetric("AGENT_TOKENS")
LLM_LATENCY = _LazyMetric("LLM_LATENCY")
RAG_GROUNDED_TOTAL = _LazyMetric("RAG_GROUNDED_TOTAL")
RAG_GROUNDED_HITS = _LazyMetric("RAG_GROUNDED_HITS")
RAG_RERANK_LATENCY = _LazyMetric("RAG_RERANK_LATENCY")
RAG_RERANK_TOTAL = _LazyMetric("RAG_RERANK_TOTAL")
RAG_RELEVANCE_GATE_TOTAL = _LazyMetric("RAG_RELEVANCE_GATE_TOTAL")
RAG_QUERY_INTENT = _LazyMetric("RAG_QUERY_INTENT")
RAG_QUERY_REWRITE_TOTAL = _LazyMetric("RAG_QUERY_REWRITE_TOTAL")
RAG_ADAPTIVE_STRATEGY = _LazyMetric("RAG_ADAPTIVE_STRATEGY")
RAG_PIPELINE_IN_FLIGHT = _LazyMetric("RAG_PIPELINE_IN_FLIGHT")
RAG_EVAL_TOTAL = _LazyMetric("RAG_EVAL_TOTAL")
RAG_EVAL_FAITHFULNESS = _LazyMetric("RAG_EVAL_FAITHFULNESS")
RAG_EVAL_RELEVANCY = _LazyMetric("RAG_EVAL_RELEVANCY")
RAG_EVAL_CONTEXT_PRECISION = _LazyMetric("RAG_EVAL_CONTEXT_PRECISION")
CITATION_LEGACY_SOURCES = _LazyMetric("CITATION_LEGACY_SOURCES")
CITATION_VERIFICATION_TOTAL = _LazyMetric("CITATION_VERIFICATION_TOTAL")
AGENT_PLANNING_TOTAL = _LazyMetric("AGENT_PLANNING_TOTAL")
AGENT_PLANNING_LATENCY = _LazyMetric("AGENT_PLANNING_LATENCY")
AGENT_EXECUTION_STEPS = _LazyMetric("AGENT_EXECUTION_STEPS")
AGENT_TOOL_CALLS = _LazyMetric("AGENT_TOOL_CALLS")
AGENT_TOOL_LATENCY = _LazyMetric("AGENT_TOOL_LATENCY")
AGENT_REFLECTION_DECISIONS = _LazyMetric("AGENT_REFLECTION_DECISIONS")
AGENT_MEMORY_RECALLS = _LazyMetric("AGENT_MEMORY_RECALLS")
AGENT_FEEDBACK_TOTAL = _LazyMetric("AGENT_FEEDBACK_TOTAL")
AGENT_UNTRUSTED_INFLUENCE = _LazyMetric("AGENT_UNTRUSTED_INFLUENCE")
AGENT_COMMAND_EXECUTIONS = _LazyMetric("AGENT_COMMAND_EXECUTIONS")
RPC_REQUESTS_TOTAL = _LazyMetric("RPC_REQUESTS_TOTAL")
RPC_REQUEST_DURATION = _LazyMetric("RPC_REQUEST_DURATION")
TERMINAL_SESSIONS_ACTIVE = _LazyMetric("TERMINAL_SESSIONS_ACTIVE")
TERMINAL_SESSION_LIFETIME = _LazyMetric("TERMINAL_SESSION_LIFETIME")
TERMINAL_BYTES_TOTAL = _LazyMetric("TERMINAL_BYTES_TOTAL")
TERMINAL_EXITS_TOTAL = _LazyMetric("TERMINAL_EXITS_TOTAL")
TERMINAL_ABNORMAL_EXITS_TOTAL = _LazyMetric("TERMINAL_ABNORMAL_EXITS_TOTAL")
HOOK_EXECUTIONS = _LazyMetric("HOOK_EXECUTIONS")
HOOK_DURATION = _LazyMetric("HOOK_DURATION")
WEBHOOK_DELIVERY_TOTAL = _LazyMetric("WEBHOOK_DELIVERY_TOTAL")
WEBHOOK_POLL_ERRORS_TOTAL = _LazyMetric("WEBHOOK_POLL_ERRORS_TOTAL")
WEBHOOK_IDEMPOTENCY_REDIS_FALLBACK_TOTAL = _LazyMetric("WEBHOOK_IDEMPOTENCY_REDIS_FALLBACK_TOTAL")
WEBHOOK_RATE_LIMITED_TOTAL = _LazyMetric("WEBHOOK_RATE_LIMITED_TOTAL")
IM_INBOUND_EVENTS_TOTAL = _LazyMetric("IM_INBOUND_EVENTS_TOTAL")
IM_REPLY_TOTAL = _LazyMetric("IM_REPLY_TOTAL")
IM_RATE_LIMITED_TOTAL = _LazyMetric("IM_RATE_LIMITED_TOTAL")
IM_POLL_ERRORS_TOTAL = _LazyMetric("IM_POLL_ERRORS_TOTAL")
AGENT_RUN_STATE_TOTAL = _LazyMetric("AGENT_RUN_STATE_TOTAL")
AGENT_APPROVAL_WAIT_SECONDS = _LazyMetric("AGENT_APPROVAL_WAIT_SECONDS")
AGENT_APPROVAL_RESUME_TOTAL = _LazyMetric("AGENT_APPROVAL_RESUME_TOTAL")
AGENT_LEASE_EXPIRY_TOTAL = _LazyMetric("AGENT_LEASE_EXPIRY_TOTAL")
AGENT_RECONCILE_TOTAL = _LazyMetric("AGENT_RECONCILE_TOTAL")
AGENT_WORKER_INFLIGHT_RUNS = _LazyMetric("AGENT_WORKER_INFLIGHT_RUNS")
BUDGET_POLICY_READ_FAILURES = _LazyMetric("BUDGET_POLICY_READ_FAILURES")
BUDGET_ALERT_DISPATCH_FAILURES = _LazyMetric("BUDGET_ALERT_DISPATCH_FAILURES")
BUDGET_ALERT_NOTIFY_FAILURES = _LazyMetric("BUDGET_ALERT_NOTIFY_FAILURES")
BUDGET_ALERT_COMMIT_FAILURES = _LazyMetric("BUDGET_ALERT_COMMIT_FAILURES")
BUDGET_NO_ORG_CONTEXT_TOTAL = _LazyMetric("BUDGET_NO_ORG_CONTEXT_TOTAL")
BUDGET_UNGATED_SURFACE_TOTAL = _LazyMetric("BUDGET_UNGATED_SURFACE_TOTAL")
EMAIL_OUTBOX_CLAIMED_TOTAL = _LazyMetric("EMAIL_OUTBOX_CLAIMED_TOTAL")
EMAIL_OUTBOX_SENT_TOTAL = _LazyMetric("EMAIL_OUTBOX_SENT_TOTAL")
EMAIL_OUTBOX_FAILED_TOTAL = _LazyMetric("EMAIL_OUTBOX_FAILED_TOTAL")
EMAIL_OUTBOX_NO_CONFIG_TOTAL = _LazyMetric("EMAIL_OUTBOX_NO_CONFIG_TOTAL")
EMAIL_OUTBOX_DRAIN_ERRORS_TOTAL = _LazyMetric("EMAIL_OUTBOX_DRAIN_ERRORS_TOTAL")


# issue #301：启用但构建失败时的自曝输出（注释行 + 一个 gauge 样本）。
# 选「自曝行」而非 fail-fast/500：/metrics 语义是抓取端点，http/ws 等既有
# 指标族仍可用，整端 500 会把可用指标一起淹没；exposition 格式对注释行与
# 未注册样本都合法（untyped），抓取端安全，告警端可直接对
# docmind_metrics_unavailable 建规则。
_METRICS_UNAVAILABLE_TEXT = (
    b"# docmind prometheus metric build failed - see server logs\n"
    b"# HELP docmind_metrics_unavailable Metrics pipeline unavailable (1 = prometheus metric build failed)\n"
    b"# TYPE docmind_metrics_unavailable gauge\n"
    b"docmind_metrics_unavailable 1\n"
)


def get_prometheus_metrics() -> bytes:
    """Generate latest metrics in Prometheus exposition format (if enabled).

    启用但构建失败时返回「不可用」自曝行（issue #301）；未启用（no-op 模式）
    仍返回空——那是声明过的关闭态，不是故障（#207）。
    """
    r = _get_real()
    if r is None:
        if _build_failure is not None:
            return _METRICS_UNAVAILABLE_TEXT
        return b""
    from prometheus_client import REGISTRY, generate_latest

    return generate_latest(REGISTRY)


def read_counter_samples(registry_key: str) -> list[tuple[dict[str, str], float]]:
    """读回指定计数器的全部标签样本（issue #286：消费端读回已埋指标）。

    registry_key 为 `_build_metrics()` 的注册键（如 `"AGENT_TOKENS"`），
    返回 `[(labels, value), ...]`（已过滤 `_created` 时间戳样本）。
    真实指标未启用（no-op 模式）或键不存在时返回 `[]` —— 调用方按 0/空处理，
    与写入侧 no-op 语义**对称**（写入即静默丢弃，读取即静默为空）。
    """
    r = _get_real()
    if r is None:
        return []
    metric = r.get(registry_key)
    if metric is None:
        return []
    out: list[tuple[dict[str, str], float]] = []
    for family in metric.collect():
        for sample in family.samples:
            if sample.name.endswith("_created"):
                continue
            out.append((dict(sample.labels), float(sample.value)))
    return out


def get_content_type() -> str:
    from prometheus_client import CONTENT_TYPE_LATEST

    return CONTENT_TYPE_LATEST
