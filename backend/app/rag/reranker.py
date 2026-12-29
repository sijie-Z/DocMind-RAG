"""Reranker — local cross-encoder model with API/LLM fallbacks.

Primary: local cross-encoder (BAAI/bge-reranker-base, free, no API cost)
Fallback 1: Zhipu rerank API (paid, requires RERANK_API_KEY)
Fallback 2: LLM-based reranking (paid, uses DeepSeek/configured chat model)

**部署真实性（批次六十九）**：local 交叉编码器依赖 ``torch`` +
``sentence-transformers``，它们**不在**默认 ``requirements.txt`` / Docker 镜像里。
``RERANK_USE_LOCAL=True`` 只表示「本地可用时优先」——进程启动/健康检查用
:func:`rerank_runtime_status` 检测依赖是否真的可导入；缺失时按已配置的
zhipu/LLM 后备执行，并把真实 provider 与降级状态暴露到 ``/health``、
``/readyz``、检索响应与日志。绝不把「装了没装不知道」伪装成 local。

issue #190/#185/#189 契约（本模块的对外承诺）：
- ``rerank(query, hits)`` 返回 ``(hits, info)``。``info`` 结构：
  ``{status: ok|degraded|disabled|empty, path: local|zhipu|llm|noop,
  provider: local|zhipu|llm|degraded|none, reason: str|None,
  attempts: [{path, ok, reason}], scores_attached: bool,
  model: str|None}``。``provider`` 是本次**实际生效**的 provider（与
  ``path`` 的区别：全链失败时 path=noop、provider=degraded；未运行/关闭时
  provider=none）。``degraded`` 表示所有配置路径都失败、按原始顺序返回——
  不再静默（修复前全链失败零信号）。
- 打分路径（local/zhipu）在命中上写 ``rerank_score``（绝对分，不归一化）；
  LLM 路径在模型按契约返回 ``[{"index","score"}]`` 时同样落 ``rerank_score``
  （自报 0–10 分，同一次调用内产出、不增加成本）；模型只返回编号时仍只给序，
  不伪造分数（issue #209）。
- 配置单一真源：``RERANK_MODEL``/``RERANK_API_KEY``/``RERANK_API_URL`` 优先，
  ``RAG_RERANK_*`` 为 legacy 别名；local 模型用 ``RERANK_LOCAL_MODEL``；
  送审 passage 统一带 ``文件:<filename>`` 出处前缀。
"""

import asyncio
import importlib.util
import json
import logging
import math
import re
import time
from functools import lru_cache
from typing import Any

from app.core.config import settings
from app.core.llm_failfast import LLMUnreachableError, create_chat_completion
from app.core.llm_gateway import gateway_chat_completion
from app.core.llm_usage import record_response_usage, record_usage_tokens

logger = logging.getLogger(__name__)

# 本地交叉编码器真实依赖。**不放进默认 requirements / Docker 镜像**（约 2GB）；
# 需要 local 的部署显式安装 backend/requirements-rerank.txt。缺失时不是错误，
# 而是必须显式暴露的降级状态。
_LOCAL_RERANK_DEPS = ("torch", "sentence_transformers")
_local_deps_warned = False

# 送审片段上限（字符）。issue #190：本地 CE 此前截 512、zhipu 截 1000——
# 统一到同一口径，避免同一候选在不同后备路径看到不同正文长度。
_RERANK_PASSAGE_MAX_CHARS = 1000
_UNKNOWN_FILENAME = "未知"


# ── 配置解析（单一真源；legacy RAG_RERANK_* 别名兜底） ───────────


def _resolve_api_key() -> str | None:
    return getattr(settings, "RERANK_API_KEY", None) or getattr(
        settings, "RAG_RERANK_API_KEY", None
    )


def _resolve_api_url() -> str | None:
    return getattr(settings, "RERANK_API_URL", None) or getattr(
        settings, "RAG_RERANK_API_URL", None
    )


def _resolve_api_model() -> str:
    # issue #190：此前请求体写死 "rerank"，覆盖配置不生效。
    return (
        getattr(settings, "RERANK_MODEL", None)
        or getattr(settings, "RAG_RERANK_MODEL", None)
        or "rerank"
    )


def _resolve_local_model() -> str:
    return getattr(settings, "RERANK_LOCAL_MODEL", None) or "BAAI/bge-reranker-base"


def _resolve_llm_model() -> str:
    """LLM 兜底走 chat completions，模型必须是对话模型（不是 /rerank 的模型名）。"""
    return settings.LOCAL_LLM_MODEL if settings.ENABLE_LOCAL_LLM else settings.DEEPSEEK_MODEL


# ── 部署检测（启动 / 健康检查 / 每次 rerank 共用） ──────────────


def local_rerank_missing_deps() -> list[str]:
    """返回缺失的本地交叉编码器依赖（不导入重型模块，只查 spec）。"""
    return [name for name in _LOCAL_RERANK_DEPS if importlib.util.find_spec(name) is None]


def local_rerank_available() -> bool:
    return not local_rerank_missing_deps()


def _warn_missing_local_deps_once(missing: list[str]) -> None:
    global _local_deps_warned
    if _local_deps_warned:
        return
    _local_deps_warned = True
    logger.warning(
        "Local reranker dependencies missing (%s); RERANK_USE_LOCAL=True will not use "
        "local. Install backend/requirements-rerank.txt or set RERANK_USE_LOCAL=false. "
        "Configured fallback providers will be used and reported explicitly.",
        ", ".join(missing),
    )


def _configured_fallback_provider() -> tuple[str | None, str | None]:
    """未启用/不可用 local 时，按配置顺序判定后备 provider。"""
    api_key = _resolve_api_key()
    api_url = _resolve_api_url()
    if api_key and api_url:
        return "zhipu", None
    has_llm = bool(
        getattr(settings, "DEEPSEEK_API_KEY", None) or getattr(settings, "ENABLE_LOCAL_LLM", False)
    )
    if has_llm:
        if bool(getattr(settings, "RERANK_ALLOW_LLM_FALLBACK", False)):
            return "llm", None
        return None, "llm_fallback_disabled"
    return None, "no_fallback_provider_configured"


def rerank_runtime_status() -> dict:
    """当前部署的 reranker 配置/依赖真相（不加载模型、不发网络请求）。

    返回字段稳定供 ``/health``、``/readyz``、启动日志与测试使用：
    ``enabled, use_local, local_available, local_missing_deps, local_model,
    provider, rerank_provider, degraded, rerank_degraded, reason, model``。
    ``provider`` 是「若现在检索会优先走哪条路」；实际单次请求的 provider
    以 ``rerank()`` 返回的 ``info["provider"]`` 为准（后备路径仍可能失败）。
    """
    enabled = bool(getattr(settings, "RAG_ENABLE_RERANKER", True))
    use_local = bool(getattr(settings, "RERANK_USE_LOCAL", True))
    missing = local_rerank_missing_deps()
    local_available = not missing

    reason: str | None = None
    if not enabled:
        provider = "none"
        reason = "RAG_ENABLE_RERANKER=False"
    elif use_local and local_available:
        provider = "local"
    else:
        if use_local:
            reason = f"local_deps_missing: {','.join(missing)}"
        else:
            reason = "local_disabled_by_config"
        fallback, fallback_reason = _configured_fallback_provider()
        provider = fallback or "degraded"
        if fallback is None:
            reason = f"{reason}; {fallback_reason}"

    degraded = provider == "degraded"
    model = {
        "local": _resolve_local_model(),
        "zhipu": _resolve_api_model(),
        "llm": _resolve_llm_model(),
    }.get(provider)
    return {
        "enabled": enabled,
        "use_local": use_local,
        "local_available": local_available,
        "local_missing_deps": missing,
        "local_model": _resolve_local_model(),
        "provider": provider,
        "rerank_provider": provider,
        "degraded": degraded,
        "rerank_degraded": degraded,
        "reason": reason,
        "model": model,
    }


# ── 命中形态兼容 ─────────────────────────────────────────────────


def _hit_text(hit: dict) -> str:
    """提取命中片段的正文文本。

    修复（R1/PR2）：优先读取显式 retrieval_text，确保 original_text 用于证据后
    送审 passage 仍与旧 E 输入逐字一致。旧命中才回退 content/chunk_text/text；
    原始 ES 命中则以 _source.content/chunk_text 携带。
    """
    text = (
        hit.get("retrieval_text") or hit.get("content") or hit.get("chunk_text") or hit.get("text")
    )
    if text:
        return text
    src = hit.get("_source") or {}
    return src.get("content") or src.get("chunk_text") or ""


def _hit_filename(hit: dict) -> str:
    """提取命中片段的文件名（兼容后处理结果与原始 ES 命中两种形态）。"""
    text = hit.get("filename")
    if text:
        return text
    src = hit.get("_source") or {}
    return src.get("filename") or _UNKNOWN_FILENAME


def _hit_passage(hit: dict) -> str:
    """送审片段：出处前缀 + 截断正文（issue #190：本地/智谱输入此前无出处）。"""
    return f"文件:{_hit_filename(hit)}\n{_hit_text(hit)[:_RERANK_PASSAGE_MAX_CHARS]}"


# ── Local cross-encoder (lazy singleton) ─────────────────────────


@lru_cache(maxsize=1)
def _get_cross_encoder(model_name: str | None = None):
    """Load the cross-encoder model once and cache it for the process lifetime.

    缓存键含模型名；调用方显式传入 ``_resolve_local_model()``——配置变更会
    落到新的缓存键（超出 maxsize=1 时旧模型被逐出），而不是永远复用首个实例。
    Returns the model instance, or None if loading fails.
    """
    model_name = model_name or _resolve_local_model()
    try:
        import torch
        from sentence_transformers import CrossEncoder

        device = "cuda" if torch.cuda.is_available() else "cpu"
        logger.info("Loading local cross-encoder reranker: %s (device=%s)", model_name, device)
        model = CrossEncoder(model_name, device=device)
        logger.info("Local reranker loaded successfully")
        return model
    except Exception as e:
        logger.warning("Failed to load local cross-encoder reranker '%s': %s", model_name, e)
        return None


async def _rerank_local(
    query: str, candidates: list[dict], top_n: int, model=None
) -> tuple[list[dict] | None, str | None]:
    """Rerank using local cross-encoder model. Returns (ordered, reason).

    ``model`` 显式注入仅用于测试/评测（确定性 fake 交叉编码器）；生产路径
    为 None，走 :func:`_get_cross_encoder` 的进程级缓存。
    reason 为 None 表示成功；否则是机器可读的失败原因（写入 rerank info）。
    """
    if model is None:
        model = _get_cross_encoder(_resolve_local_model())
    if model is None:
        return None, "local_model_unavailable"

    if not candidates:
        return [], None

    pairs = [[query, _hit_passage(h)] for h in candidates]

    try:
        loop = asyncio.get_running_loop()
        scores = await loop.run_in_executor(
            None,
            lambda: model.predict(pairs, show_progress_bar=False).tolist(),
        )
    except Exception as e:
        logger.warning("Local reranker predict failed: %s", e)
        return None, f"local_predict_failed: {e}"

    # Pair scores back to candidates & sort descending.
    # issue #190：把绝对分写回命中（rerank_score）——此前分数只用于排序后被丢弃。
    scored = list(zip(candidates, scores, strict=False))
    scored.sort(key=lambda x: x[1], reverse=True)

    result: list[dict] = []
    for h, score in scored[:top_n]:
        h["rerank_score"] = float(score)
        result.append(h)
    # Append any remaining candidates beyond top_n
    remaining = [h for h in candidates if h not in result]
    return result + remaining, None


# ── Zhipu rerank API (paid) ──────────────────────────────────────


def _zhipu_usage_tokens(usage: Any) -> int:
    """从 Zhipu rerank 的 ``usage`` 提取计费 token（total/prompt/input）。

    不同版本返回 ``total_tokens`` 或 ``prompt_tokens``；非法值一律按 0 处理，
    由调用方决定是否使用输入长度估算，绝不 int() 任意对象。
    """
    if not isinstance(usage, dict):
        return 0
    for key in ("total_tokens", "prompt_tokens", "input_tokens"):
        value = usage.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        try:
            count = int(value)
        except (OverflowError, ValueError):
            continue
        if count > 0:
            return count
    return 0


async def _rerank_zhipu(
    query: str, candidates: list[dict], top_n: int
) -> tuple[list[dict] | None, str | None]:
    """Rerank using Zhipu rerank API. Returns (ordered, reason)."""
    api_key = _resolve_api_key()
    if not api_key:
        return None, "no_api_key"
    api_url = _resolve_api_url()
    if not api_url:
        return None, "no_api_url"

    try:
        import httpx

        documents = [_hit_passage(h) for h in candidates]
        async with httpx.AsyncClient() as client:
            from urllib.parse import urlsplit, urlunsplit

            parsed = urlsplit(api_url)
            path = parsed.path.rstrip("/")
            if not path.endswith("/rerank"):
                path = f"{path}/rerank"
            url = urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment))
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    # issue #190：配置驱动，不再写死 "rerank"。
                    "model": _resolve_api_model(),
                    "query": query,
                    "documents": documents,
                    "top_n": top_n,
                },
                timeout=settings.RAG_RERANK_TIMEOUT_SECONDS,
            )
            if resp.status_code != 200:
                logger.warning("Zhipu rerank failed (%s)", resp.status_code)
                return None, f"zhipu_http_{resp.status_code}"

            try:
                payload = resp.json()
            except Exception:  # noqa: BLE001 — 非 JSON 响应按失败降级
                logger.warning("Zhipu rerank returned non-JSON body")
                return None, "zhipu_bad_json"
            if not isinstance(payload, dict):
                return None, "zhipu_bad_json"

            # H-05：Zhipu rerank 是付费路径且不经 OpenAI 客户端；usage 只在
            # provider 返回 ``usage`` 时存在。归因上下文（用户检索 / 公开 KB）
            # 存在时按 org/user 记账；缺失时用输入字符/4 估算，避免成本完全
            # 不可见（公开匿名检索的组织预算硬停依赖这笔账）。
            usage_tokens = _zhipu_usage_tokens(payload.get("usage"))
            if usage_tokens <= 0:
                usage_tokens = max(1, (len(query) + sum(len(doc) for doc in documents)) // 4)
            await record_usage_tokens(
                input_tokens=usage_tokens,
                output_tokens=0,
                model=_resolve_api_model(),
            )

            results = payload.get("results")
            if results is None:
                results = payload.get("data", [])
            if not isinstance(results, list):
                return None, "zhipu_bad_results"
            ordered: list[dict] = []
            used: set[int] = set()
            for res in results:
                if not isinstance(res, dict):
                    continue
                idx = res.get("index")
                if (
                    not isinstance(idx, bool)
                    and isinstance(idx, int)
                    and 0 <= idx < len(candidates)
                    and idx not in used
                ):
                    hit = candidates[idx]
                    # issue #190：relevance_score 不再丢弃，作为绝对分落盘。
                    # 兼容 OpenAI/SiliconFlow 风格的 score 字段；拒绝 bool / NaN / Inf，
                    # 避免污染 JSON 序列化与拒答闸门，同时保留合法 0.0。
                    raw_rel = res.get("relevance_score")
                    raw_score = raw_rel if raw_rel is not None else res.get("score")
                    if raw_score is not None:
                        coerced = _coerce_llm_score(raw_score)
                        if coerced is not None:
                            hit["rerank_score"] = coerced
                        else:
                            logger.warning(
                                "Zhipu rerank returned invalid relevance_score for index %s: %r",
                                idx,
                                raw_score,
                            )
                    ordered.append(hit)
                    used.add(idx)
            for i, h in enumerate(candidates):
                if i not in used:
                    ordered.append(h)
            return ordered, None
    except Exception as e:
        logger.warning("Zhipu rerank error: %s", e)
        return None, f"zhipu_error: {e}"


# ── LLM-based reranker (paid fallback) ────────────────────────────

# 非贪婪匹配单个方括号片段：贪婪版本会把正文里的其它方括号一并吞掉，
# 导致 JSON 解析失败后落到「数字大杂烩」的兜底路径。
_JSON_ARRAY_RE = re.compile(r"\[[^\[\]]*\]", re.S)
# JSON 不合法（单引号、尾逗号等）但字段形态可辨认时的兜底抽取。
_INDEX_SCORE_PAIR_RE = re.compile(
    r"""['"]?index['"]?\s*:\s*['"]?(?P<idx>-?\d+(?:\.\d+)?)['"]?"""
    r"""[^}]*?['"]?score['"]?\s*:\s*['"]?(?P<score>-?\d+(?:\.\d+)?)['"]?""",
    re.S,
)


def _coerce_llm_score(value) -> float | None:
    """LLM 自报分 → float；布尔/非数值/非有限值一律视为无分数（不伪造）。"""
    if isinstance(value, bool):
        return None
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None
    # "NaN"/"Infinity" 是合法 JSON 字符串但会污染 sources.relevanceScore
    # （json.dumps 会输出非法 JSON 的 NaN），按无分数处理。
    return score if math.isfinite(score) else None


def _coerce_llm_index(value) -> int | None:
    """候选编号 → int；只接受整数语义（2 / 2.0 / "2"），其余视为无效条目。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
        return int(number) if number.is_integer() else None
    return None


def _parse_llm_rerank(content: str) -> list[tuple[int, float | None]]:
    """解析 LLM 重排输出为 ``[(候选编号 1-based, 自报分|None), ...]``。

    issue #209：首选 JSON 数组——既接受契约的 ``[{"index","score"}]``，也兼容
    只返回编号的 ``[3,1,2]``（不守格式的模型）。JSON 不合法（单引号/尾逗号等）
    时按 ``index``/``score`` 字段正则抽取，最后才退化为裸编号抓取——避免把
    「分数数字」当成候选编号排序。
    """
    for match in _JSON_ARRAY_RE.finditer(content):
        try:
            data = json.loads(match.group(0))
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(data, list):
            continue
        parsed: list[tuple[int, float | None]] = []
        for item in data:
            if isinstance(item, dict):
                idx = _coerce_llm_index(item.get("index"))
                if idx is not None:
                    parsed.append((idx, _coerce_llm_score(item.get("score"))))
            else:
                idx = _coerce_llm_index(item)
                if idx is not None:
                    parsed.append((idx, None))
        if parsed:
            return parsed
    pairs: list[tuple[int, float]] = []
    for m in _INDEX_SCORE_PAIR_RE.finditer(content):
        score = _coerce_llm_score(m.group("score"))
        if score is not None:
            pairs.append((int(float(m.group("idx"))), score))
    if pairs:
        return pairs
    return [(int(x), None) for x in re.findall(r"\d+", content)]


async def _rerank_llm(
    query: str, candidates: list[dict], top_n: int, llm_client
) -> tuple[list[dict] | None, str | None]:
    """Rerank using LLM (expensive fallback). Returns (ordered, reason)."""
    if not llm_client:
        return None, "no_llm_client"

    model_name = _resolve_llm_model()

    brief = []
    for idx, h in enumerate(candidates, 1):
        text = _hit_text(h)[:500]
        brief.append(f"[{idx}] 文件:{_hit_filename(h)}\n内容:{text}")

    prompt = (
        "你是检索重排器。请根据用户问题判断候选片段相关性，按相关性从高到低排序，"
        '只返回 JSON 数组，元素为 {"index": 候选编号, "score": 相关性分}；'
        "score 为 0-10 的整数（10=最相关，0=完全无关）。\n\n"
        f"用户问题: {query}\n\n候选片段:\n" + "\n\n".join(brief) + "\n\n"
        '输出示例: [{"index": 3, "score": 9}, {"index": 1, "score": 4}, '
        '{"index": 2, "score": 0}]'
    )
    try:
        rsp = await gateway_chat_completion(
            llm_client,
            # issue #467：重排是检索链的可选增强——端点不可达时立即降级
            # （不再等满 RAG_RERANK_TIMEOUT_SECONDS）；连接阶段另有独立短超时。
            read_timeout=settings.RAG_RERANK_TIMEOUT_SECONDS,
            tier="utility",
            _transport=create_chat_completion,
            model=model_name,
            messages=[
                {"role": "system", "content": "你是严格输出JSON数组的重排器。"},
                {"role": "user", "content": prompt},
            ],
            temperature=0,
        )
        # H-05：LLM 重排是检索期真实成本；usage 无论解析成败都先记账。
        await record_response_usage(rsp, model=model_name)
        content = (rsp.choices[0].message.content or "").strip()
        ordered, used = [], set()
        for n, score in _parse_llm_rerank(content):
            if 1 <= n <= len(candidates) and n not in used:
                hit = candidates[n - 1]
                if score is not None:
                    # issue #209：同一次调用内让模型自报 0–10 分（不增成本）；
                    # 口径与 local/zhipu 不同，闸门阈值必须按实际重排器校准。
                    hit["rerank_score"] = score
                ordered.append(hit)
                used.add(n)
        for i, h in enumerate(candidates, 1):
            if i not in used:
                ordered.append(h)
        # 只返回编号（无分数）的输出仍只给序，不伪造 rerank_score。
        return ordered, None
    except LLMUnreachableError as e:
        # issue #467：连接级不可达——零重试，立即降级并给出可判别原因。
        logger.warning("LLM reranker unreachable (fast-fail): %s", e)
        return None, "llm_unreachable"
    except Exception as e:
        logger.warning("LLM reranker failed: %s", e)
        return None, f"llm_error: {e}"


# ── Public API ────────────────────────────────────────────────────


def _record_rerank_metric(path: str, outcome: str) -> None:
    from app.core.prometheus import RAG_RERANK_TOTAL

    RAG_RERANK_TOTAL.labels(path=path, outcome=outcome).inc()


def _rerank_info(status: str, path: str, reason: str | None = None) -> dict:
    provider = {
        "ok": path,
        "degraded": "degraded",
        "disabled": "none",
        "empty": "none",
    }.get(status, "none")
    return {
        "status": status,
        "path": path,
        "provider": provider,
        "reason": reason,
        "attempts": [],
        "scores_attached": False,
        "model": None,
    }


async def rerank(
    query: str,
    hits: list[dict],
    rerank_client=None,
    llm_client=None,
    local_model=None,
) -> tuple[list[dict], dict]:
    """Rerank hits using local cross-encoder (free), with API/LLM fallbacks.

    Strategy priority:
      1. Local cross-encoder (only when RERANK_USE_LOCAL=True **and** the
         torch/sentence-transformers dependencies are importable; missing deps
         fall through with an explicit ``local_deps_missing`` reason)
      2. Zhipu rerank API (if RERANK_API_KEY/RERANK_API_URL are set)
      3. LLM-based reranking (if an LLM client is provided — llm_client 优先，
         回退 rerank_client；most expensive)
      4. Degraded no-op (original order) — 显式 status="degraded" +
         provider="degraded" + reason/attempts

    ``local_model`` 显式注入确定性交叉编码器（测试/评测）；生产路径为 None。

    Returns ``(hits, info)``；info 契约见模块 docstring（issue #189）。
    """
    if not hits:
        return hits, _rerank_info("empty", "noop", "no_candidates")

    if not settings.RAG_ENABLE_RERANKER:
        _record_rerank_metric("noop", "disabled")
        logger.info("Reranker disabled by configuration (RAG_ENABLE_RERANKER=False)")
        return hits, _rerank_info("disabled", "noop", "RAG_ENABLE_RERANKER=False")

    from app.core.prometheus import RAG_RERANK_LATENCY

    start = time.perf_counter()

    top_n = max(1, int(settings.RAG_RERANK_TOP_N or 20))
    candidates = hits[:top_n]
    info = _rerank_info("ok", "noop")
    attempts: list[dict] = []

    try:
        ordered: list[dict] | None = None

        # Strategy 1: local cross-encoder (free) — only when actually importable,
        # or when a deterministic model is explicitly injected (eval/tests).
        if getattr(settings, "RERANK_USE_LOCAL", True):
            if local_model is not None:
                ordered, reason = await _rerank_local(query, candidates, top_n, local_model)
            else:
                missing = local_rerank_missing_deps()
                if missing:
                    _warn_missing_local_deps_once(missing)
                    reason = f"local_deps_missing: {','.join(missing)}"
                else:
                    ordered, reason = await _rerank_local(query, candidates, top_n)
        else:
            reason = "disabled_by_config"
        attempts.append({"path": "local", "ok": ordered is not None, "reason": reason})

        # Strategy 2: Zhipu API (paid)
        if ordered is None:
            ordered, reason = await _rerank_zhipu(query, candidates, top_n)
            attempts.append({"path": "zhipu", "ok": ordered is not None, "reason": reason})

        # Strategy 3: LLM-based (paid, opt-in only per ADR-009 D3)
        if ordered is None:
            if bool(getattr(settings, "RERANK_ALLOW_LLM_FALLBACK", False)):
                ordered, reason = await _rerank_llm(
                    query, candidates, top_n, llm_client or rerank_client
                )
            else:
                reason = "llm_fallback_disabled"
            attempts.append({"path": "llm", "ok": ordered is not None, "reason": reason})

        info["attempts"] = attempts

        # Strategy 4: degraded no-op —— 全链失败绝不静默（#189）。
        if ordered is None:
            info.update(
                status="degraded",
                path="noop",
                provider="degraded",
                reason="all_rerank_paths_failed",
            )
            _record_rerank_metric("noop", "degraded")
            logger.warning(
                "Reranker degraded to original order (all paths failed): %s",
                "; ".join(f"{a['path']}={a['reason']}" for a in attempts),
            )
            return hits, info

        path = next(a["path"] for a in attempts if a["ok"])
        model = {
            "local": (
                _resolve_local_model()
                if local_model is None
                else f"{_resolve_local_model()} (injected)"
            ),
            "zhipu": _resolve_api_model(),
            "llm": _resolve_llm_model(),
        }.get(path)
        info.update(
            status="ok",
            path=path,
            provider=path,
            reason=None,
            scores_attached=any("rerank_score" in h for h in ordered[:top_n]),
            model=model,
        )
        _record_rerank_metric(path, "ok")
        # 部署真实性：日志如实记录本次实际 provider（degraded 分支上方另有 warning）。
        logger.info(
            "RAG rerank provider=%s status=ok model=%s scores_attached=%s",
            path,
            model,
            info["scores_attached"],
        )
        return ordered + hits[top_n:], info

    except Exception as e:
        info.update(
            status="degraded",
            path="noop",
            provider="degraded",
            reason=f"reranker_exception: {e}",
            attempts=attempts,
        )
        _record_rerank_metric("noop", "degraded")
        logger.warning("Reranker failed, fallback to original: %s", e)
        return hits, info
    finally:
        RAG_RERANK_LATENCY.observe(time.perf_counter() - start)
