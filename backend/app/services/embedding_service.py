# backend/app/services/embedding_service.py
"""Embedding 单一真源（issue #196）。

索引期（``doc_processor`` / ``semantic_chunker`` / demo / seed）与检索期
（``rag/retriever``）**必须**共用本模块解析出的客户端、模型与维度：

- **唯一构造点**：``resolve_embedding_config()`` / ``EmbeddingService``。
  别处不得再构造第二套 embedding 客户端（旧 ``dependencies._build_embedding_client``
  不读 ``ENABLE_LOCAL_EMBEDDING``，曾造成索引 ``nomic-embed-text`` / 查询 ``bge-m3``
  的模型漂移——不同模型即使维度相同，向量空间也不可混用）。
- **单一模型来源**：本地模式 = ``LOCAL_EMBEDDING_MODEL``，在线模式 =
  ``EMBEDDING_MODEL``；``ENABLE_LOCAL_EMBEDDING`` 只在这里判断。
- **维度契约**：返回向量长度必须等于 ``VECTOR_DIMENSION``（ES dense_vector
  mapping 的 dims）。不一致抛 ``EmbeddingDimensionMismatchError``，让漂移在
  写入路径上显式失败，而不是等 ES 抛 mapping 错误或静默混用两种向量。
"""

import asyncio
import inspect
import logging
from dataclasses import dataclass

from openai import AsyncOpenAI

from app.core.config import resolve_embedding_model, settings
from app.rag.errors import EmbeddingConfigError

logger = logging.getLogger(__name__)


class EmbeddingDimensionMismatchError(RuntimeError):
    """embedding 服务返回的向量维度与 ``VECTOR_DIMENSION`` 不一致（模型/配置漂移）。"""


class EmbeddingProbeUnavailableError(RuntimeError):
    """启动探测无法完成（服务不可达/超时）。是否致命由调用方决定。"""


@dataclass(frozen=True)
class EmbeddingConfig:
    """一次解析得到的 embedding 契约（client + model + dimension）。"""

    client: AsyncOpenAI
    model: str
    dimension: int
    source: str  # "local" | "online"
    send_dimensions: bool = False


def resolve_embedding_config() -> EmbeddingConfig:
    """构造 embedding 客户端 —— **全仓唯一构造点**。"""
    dimension = int(settings.VECTOR_DIMENSION)
    send_dimensions = bool(settings.EMBEDDING_SEND_DIMENSIONS)
    # 模型名只经 resolve_embedding_model() 解析（config 单一真源）。
    model = resolve_embedding_model()

    if settings.ENABLE_LOCAL_EMBEDDING:
        # 优先使用本地 Embedding 模型（共享 Ollama 基础 URL）
        client = AsyncOpenAI(
            api_key="ollama",
            base_url=settings.LOCAL_LLM_URL,
            timeout=60.0,
        )
        return EmbeddingConfig(
            client=client,
            model=model,
            dimension=dimension,
            source="local",
            send_dimensions=send_dimensions,
        )

    api_key = settings.EMBEDDING_API_KEY or settings.DEEPSEEK_API_KEY
    if not api_key:
        raise EmbeddingConfigError(
            "Embedding API key is missing. Set EMBEDDING_API_KEY or DEEPSEEK_API_KEY"
        )

    raw_base = settings.EMBEDDING_API_URL or "https://api.openai.com/v1"
    # 兼容误配: 用户可能把完整 /embeddings endpoint 填进 base_url
    base_url = raw_base.replace("/embeddings", "").rstrip("/")
    client = AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=60.0)
    return EmbeddingConfig(
        client=client,
        model=model,
        dimension=dimension,
        source="online",
        send_dimensions=send_dimensions,
    )


_QWEN3_QUERY_INSTRUCTION = (
    "Instruct: Given a search query, retrieve relevant passages that answer the query\nQuery: "
)
_BGE_ZH_QUERY_INSTRUCTION = "为这个句子生成表示以用于检索相关文章："
_E5_QUERY_INSTRUCTION = "query: "


def resolve_query_instruction(model: str, explicit_instruction: str | None = None) -> str:
    """Resolve query-side asymmetric instruction prefix for known embedding model families."""
    if explicit_instruction is not None:
        return explicit_instruction
    lower = (model or "").strip().lower()
    if "qwen3-embedding" in lower or "qwen3_embedding" in lower:
        return _QWEN3_QUERY_INSTRUCTION
    if "bge-" in lower and "-zh" in lower:
        return _BGE_ZH_QUERY_INSTRUCTION
    if lower.startswith("e5-") or "/e5-" in lower or "multilingual-e5" in lower:
        return _E5_QUERY_INSTRUCTION
    return ""


def format_query_for_embedding(
    text: str, model: str, explicit_instruction: str | None = None
) -> str:
    """Format a retrieval query with model-specific instruction without mutating document text."""
    raw = (text or "").replace("\r\n", "\n")
    if not raw.strip():
        return ""
    prefix = resolve_query_instruction(model, explicit_instruction)
    if not prefix or not prefix.strip():
        return raw.replace("\n", " ")
    leading = raw.lstrip()
    if leading.startswith(prefix):
        body = leading[len(prefix) :].replace("\n", " ")
        return f"{prefix}{body}" if body.strip() else ""
    cleaned = raw.replace("\n", " ")
    if prefix.endswith((" ", "\n", "\t", "：")):
        return f"{prefix}{cleaned}"
    return f"{prefix} {cleaned}"


class EmbeddingService:
    def __init__(self, config: EmbeddingConfig | None = None):
        cfg = config or resolve_embedding_config()
        self.client = cfg.client
        self.model = cfg.model
        self.dimension = cfg.dimension
        self.source = cfg.source
        self.send_dimensions = cfg.send_dimensions

        # 批次五十二（性能审计 #5）：批大小/并发/限速全部可配，删除固定
        # 0.25s 批间 sleep。背压 = 同时在途调用数（semaphore）；provider
        # RPM 保护 = 可选的调用起始限速（0 = 不限速）。
        self.batch_size = int(settings.EMBEDDING_BATCH_SIZE)
        self.max_concurrency = int(settings.EMBEDDING_MAX_CONCURRENCY)
        self.rate_limit_rpm = int(settings.EMBEDDING_RATE_LIMIT_RPM)
        self.max_retries = int(settings.EMBEDDING_MAX_RETRIES)
        self.retry_max_backoff_seconds = float(settings.EMBEDDING_RETRY_MAX_BACKOFF_SECONDS)
        self._rate_lock = asyncio.Lock()
        self._next_call_at = 0.0
        # 服务级并发闸门（跨多次 get_embeddings 调用共享，覆盖 worker 内多个
        # 文档任务/API 请求叠加的场景）。惰性创建并按事件循环重建，避免
        # 测试里多个 asyncio.run 复用同一 primitive。
        self._batch_semaphore: asyncio.Semaphore | None = None
        self._batch_semaphore_loop = None
        logger.info(
            "EmbeddingService 已初始化，使用%s模型: %s（维度=%s, batch=%d, "
            "concurrency=%d, rpm=%s, retries=%d）",
            "本地" if cfg.source == "local" else "在线",
            self.model,
            self.dimension,
            self.batch_size,
            self.max_concurrency,
            self.rate_limit_rpm or "unlimited",
            self.max_retries,
        )

    # ---- 维度契约 ----

    def _ensure_dimensions(self, vectors: list[list[float]]) -> None:
        """返回向量长度必须等于配置维度；否则显式失败（issue #196）。"""
        for vector in vectors:
            actual = len(vector)
            if actual != self.dimension:
                raise EmbeddingDimensionMismatchError(
                    f"Embedding 维度不一致：模型 {self.model!r} 返回 {actual} 维向量，"
                    f"但 VECTOR_DIMENSION={self.dimension}"
                    f"（ES 索引 dense_vector dims 依赖该值）。"
                    "这通常意味着 embedding 模型与配置漂移："
                    f"请把 VECTOR_DIMENSION 改为 {actual}，或切回原模型；"
                    "更换模型后必须重建索引并重新索引全部文档"
                    "（scripts/reconcile_knowledge_index.py --reindex）。"
                )

    # ---- 调用 ----

    async def _create_embeddings(self, batch: list[str]) -> list[list[float]]:
        params: dict = {"input": batch, "model": self.model}
        if self.send_dimensions:
            # 仅在确认服务端支持 dimensions 截断时开启（默认关闭：截断会掩盖
            # 「VECTOR_DIMENSION 已过期」的漂移，维度校验才是数据正确性防线）。
            params["dimensions"] = self.dimension
        response = await self.client.embeddings.create(**params)
        # H-05/M-17：在线 embedding 的 provider usage 此前被丢弃。归因上下文
        # 存在时（用户检索 / 公开 KB 匿名检索）按 org/user 记账；索引期无归因
        # 时 record_response_usage 自动 no-op，行为与旧版一致。
        from app.core.llm_usage import record_response_usage

        await record_response_usage(response, model=self.model)
        vectors = [data.embedding for data in response.data]
        self._ensure_dimensions(vectors)
        return vectors

    async def _wait_for_rate_limit(self) -> None:
        """调用起始限速（令牌桶的固定间隔近似）。

        ``EMBEDDING_RATE_LIMIT_RPM`` > 0 时把调用起始时间按 ``60/RPM`` 均匀
        摊开；0（默认）时零等待——原实现每批无条件的 0.25s sleep 已删除。
        限速只约束“发起调用”的节奏，不限制已在途调用（并发由 semaphore 控）。
        """
        if self.rate_limit_rpm <= 0:
            return
        interval = 60.0 / self.rate_limit_rpm
        async with self._rate_lock:
            loop = asyncio.get_running_loop()
            now = loop.time()
            start_at = max(now, self._next_call_at)
            self._next_call_at = start_at + interval
            wait_s = start_at - now
        if wait_s > 0:
            await asyncio.sleep(wait_s)

    async def aclose(self) -> None:
        """释放绑定当前事件循环的客户端/锁并为下一次循环重建。

        进程内 worker supervisor 会在同一进程里用新的 ``asyncio.run`` 重投；
        AsyncOpenAI 的底层 httpx 连接池和本服务的 asyncio 原语都绑定在首次
        使用的循环上，必须在该循环关闭前关闭并重建，避免下一次循环复用
        已关闭循环的资源（"Event loop is closed"）。
        """
        client = self.client
        close = getattr(client, "close", None)
        try:
            if callable(close):
                result = close()
                if inspect.isawaitable(result):
                    await result
        finally:
            cfg = resolve_embedding_config()
            self.client = cfg.client
            self.model = cfg.model
            self.dimension = cfg.dimension
            self.source = cfg.source
            self.send_dimensions = cfg.send_dimensions
            self._rate_lock = asyncio.Lock()
            self._next_call_at = 0.0
            self._batch_semaphore = None
            self._batch_semaphore_loop = None

    def _get_batch_semaphore(self) -> asyncio.Semaphore:
        """服务级并发闸门（按当前事件循环惰性创建）。"""
        loop = asyncio.get_running_loop()
        if self._batch_semaphore is None or self._batch_semaphore_loop is not loop:
            self._batch_semaphore = asyncio.Semaphore(self.max_concurrency)
            self._batch_semaphore_loop = loop
        return self._batch_semaphore

    async def _embed_batch_with_retry(self, batch: list[str]) -> list[list[float]]:
        last_err: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                await self._wait_for_rate_limit()
                return await self._create_embeddings(batch)
            except EmbeddingDimensionMismatchError:
                # 配置/模型漂移不是瞬态错误，不重试、不降级。
                raise
            except Exception as e:
                last_err = e
                msg = str(e).lower()
                is_rate_limit = (
                    ("429" in msg) or ("rpm" in msg) or ("tpm" in msg) or ("rate" in msg)
                )
                is_forbidden_quota = ("403" in msg) and (
                    ("rpm" in msg) or ("quota" in msg) or ("limit" in msg)
                )
                is_timeout = ("timeout" in msg) or ("timed out" in msg)

                if is_rate_limit or is_forbidden_quota or is_timeout:
                    # 有界退避：attempt 到顶时不再 sleep，直接进入终局失败。
                    sleep_s = min(self.retry_max_backoff_seconds, 0.8 * (2 ** (attempt - 1)))
                    logger.warning(
                        f"Embedding batch retry {attempt}/{self.max_retries} due to transient error: {e}; sleep={sleep_s}s"
                    )
                    if attempt < self.max_retries:
                        await asyncio.sleep(sleep_s)
                    continue

                logger.error(f"Embedding batch failed (non-retryable): {e}")
                raise

        raise RuntimeError(f"Embedding batch failed after retries: {last_err}")

    async def get_embeddings(self, texts: list[str]) -> list[list[float]]:
        """批量获取文本向量（索引期），带限速、背压、有界重试与维度校验。

        批次按 ``EMBEDDING_BATCH_SIZE`` 切分，最多 ``EMBEDDING_MAX_CONCURRENCY``
        个批次同时在途（semaphore 背压）。结果**按输入顺序**回填，调用方无需
        关心并发完成顺序。批间不再有固定 sleep。
        """
        try:
            valid_texts = [t for t in texts if t and t.strip()]
            if not valid_texts:
                return []

            total = len(valid_texts)
            batches = [
                valid_texts[i : i + self.batch_size] for i in range(0, total, self.batch_size)
            ]
            results: list[list[list[float]] | None] = [None] * len(batches)
            semaphore = self._get_batch_semaphore()

            async def run_batch(idx: int, batch: list[str]) -> None:
                async with semaphore:
                    results[idx] = await self._embed_batch_with_retry(batch)

            logger.info(
                "Embedding %d texts in %d batch(es) (size=%d, concurrency=%d)",
                total,
                len(batches),
                self.batch_size,
                self.max_concurrency,
            )
            tasks = [
                asyncio.create_task(run_batch(idx, batch)) for idx, batch in enumerate(batches)
            ]
            try:
                await asyncio.gather(*tasks)
            except BaseException:
                # 任一批次失败 → 取消其余在途/排队批次，避免文档失败后仍继续
                # 消耗 provider 配额（有界重试/背压的目标包括失败路径）。
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

            all_embeddings: list[list[float]] = []
            for batch_result in results:
                # gather 无异常时每个槽必然已回填；断言式防御避免静默丢数据。
                if batch_result is None:  # pragma: no cover - 仅防御未来改动
                    raise RuntimeError("Embedding batch result missing")
                all_embeddings.extend(batch_result)
            return all_embeddings

        except Exception as e:
            logger.error(f"Failed to generate embeddings: {str(e)}")
            raise

    async def embed_query(self, text: str) -> list[float]:
        """检索期单条 embedding —— 与索引期共用同一 client/model/维度校验。"""
        formatted = format_query_for_embedding(
            text,
            self.model,
            getattr(settings, "EMBEDDING_QUERY_INSTRUCTION", None),
        )
        if not formatted:
            return []
        vectors = await self._embed_batch_with_retry([formatted])
        return vectors[0] if vectors else []

    async def probe(self) -> int:
        """真实调用一次 embedding 并返回维度（启动一致性校验用）。"""
        vectors = await self._embed_batch_with_retry(["embedding consistency probe"])
        if not vectors:
            raise EmbeddingProbeUnavailableError("embedding probe 未返回向量")
        return len(vectors[0])


async def verify_embedding_consistency(*, service: EmbeddingService | None = None) -> dict:
    """启动时校验「模型可用 + 返回维度 == VECTOR_DIMENSION」（issue #196）。

    Returns:
        校验通过（或被配置禁用）的信息 dict。

    Raises:
        EmbeddingDimensionMismatchError: 服务可达但返回维度与配置不符
            —— 调用方应 fail fast（继续运行只会写坏数据）。
        EmbeddingProbeUnavailableError: 服务不可达/超时
            —— 调用方应显式告警后继续（离线开发属预期；检索向量臂已有降级信号）。
    """
    if not bool(settings.EMBEDDING_STARTUP_PROBE):
        return {"skipped": True}

    svc = service or embedding_service
    timeout = float(settings.EMBEDDING_PROBE_TIMEOUT_SECONDS)
    try:
        probed_dimension = await asyncio.wait_for(svc.probe(), timeout=timeout)
    except EmbeddingDimensionMismatchError:
        raise
    except Exception as e:
        raise EmbeddingProbeUnavailableError(
            f"embedding 启动探测失败（模型 {svc.model!r}，{svc.source}）：{e}"
        ) from e

    if probed_dimension != svc.dimension:
        # 防御未来替身未在 probe 内校验的路径；正常流程 probe 已抛错。
        raise EmbeddingDimensionMismatchError(
            f"Embedding 维度不一致：probe 返回 {probed_dimension} 维，"
            f"但 VECTOR_DIMENSION={svc.dimension}（模型 {svc.model!r}）。"
        )
    return {
        "skipped": False,
        "model": svc.model,
        "source": svc.source,
        "dimension": probed_dimension,
    }


# 单例模式 —— 索引与检索共用这一份客户端/模型/维度。
embedding_service = EmbeddingService()
