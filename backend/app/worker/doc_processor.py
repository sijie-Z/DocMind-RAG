"""Unified document processor — the single pipeline for parse, chunk, embed, and index.

All document processing entry points (Kafka worker, in-process fallback, ``/files/upload``,
knowledge-base rebuild) should go through ``processor.process()`` so chunk/ES/job state
stays consistent.
"""

import asyncio
import inspect
import logging
import os
import socket
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from contextvars import ContextVar
from typing import Any

from sqlalchemy import delete, select, update

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.elasticsearch import (
    ElasticsearchTools,
    create_index_if_not_exists,
    get_elasticsearch,
)
from app.core.log_safety import log_safe
from app.core.time_utils import utcnow
from app.models.document import Document, DocumentChunk, DocumentStatus
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_job import KnowledgeJobStatus, KnowledgeProcessingJob
from app.rag.chunk_config import ChunkConfig, resolve_kb_chunk_config
from app.rag.citation_integrity import (
    chunk_text_sha256,
    deterministic_chunk_id,
    document_content_sha256,
    document_process_fingerprint,
    next_document_version,
)
from app.rag.source_provenance import PARSER_ORIGINAL
from app.services.clause_refs import extract_clause_fields
from app.services.document_parser import document_service, normalize_parse_profile
from app.services.document_status import (
    require_count_response,
    require_delete_by_query_response,
)
from app.services.document_status import verify_indexed as _verify_indexed
from app.services.embedding_service import embedding_service
from app.services.index_progress import (
    STAGE_PROGRESS,
    SUCCESS_PROGRESS,
    IndexErrorCode,
    IndexPipelineError,
    IndexStage,
    build_error_detail,
    fallback_code,
)
from app.services.outbound_webhook_service import enqueue_document_processing_failure

logger = logging.getLogger(__name__)

# 本次处理 run 的结构化阶段/错误码上下文。processor 是跨并发任务共享的单例，
# 因此用 ContextVar（每个 asyncio task 独立）而非实例属性，避免串写。
# 只承载元数据，不改变任何既有状态机或返回值契约。
_current_stage: ContextVar[IndexStage | None] = ContextVar("index_stage", default=None)
_current_code: ContextVar[IndexErrorCode | None] = ContextVar("index_error_code", default=None)
_current_exception: ContextVar[BaseException | None] = ContextVar("index_exception", default=None)


def _enter_stage(stage: IndexStage) -> None:
    """在阶段边界更新上下文；无 I/O，不影响既有 on_progress 心跳回调。"""
    _current_stage.set(stage)


def _set_error_code(code: IndexErrorCode) -> None:
    """记录本次失败的稳定码；后设置者更具体（如 index 写失败 → 校验失败）。"""
    _current_code.set(code)


def _structured_fields(
    *, success: bool = False, code: IndexErrorCode | None = None
) -> dict[str, Any]:
    """供 DB UPDATE 使用的结构化字段；不触碰 parse_error/error_message。"""
    stage = _current_stage.get()
    if success:
        return {
            "index_stage": IndexStage.INDEX.value,
            "index_progress": SUCCESS_PROGRESS,
            "index_error_code": None,
            "index_error_detail": None,
        }
    resolved = code or _current_code.get() or fallback_code(stage)
    return {
        "index_stage": stage.value if stage is not None else None,
        "index_progress": STAGE_PROGRESS.get(stage, 0),
        "index_error_code": resolved.value,
        "index_error_detail": build_error_detail(
            stage, _current_exception.get(), code=resolved.value
        ),
    }


# 文档处理并发锁：Redis SETNX + TTL 兜底，防止同一文档被并发重复处理
#
# 2026-11-15 实测：原先 TTL=600s、心跳 200s。worker 被 kill 后残留的锁会把**整个分区**
# 头阻塞近 10 分钟（Kafka 不提交偏移 → 同一条消息每 5s 重投 → 其后所有文档停在 PENDING）。
# 实测：上传 10 份只处理 2 份，其余 20+ 分钟不动。
#
# 现在：TTL 180s、心跳 60s，锁值带 **worker 身份**，并维护 worker 存活键 —— 同伴据此判定
# 持有者已死并当场接管，最坏阻塞从 600s 降到存活键 TTL（≈150s）。
_WORKER_ID = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
_LOCK_TTL_SECONDS = 180
# 本进程内**当前确实在处理中**的文档锁 token（跨 DocumentProcessor 实例共享）。
# 用于区分两种 holder_worker == _WORKER_ID 的锁：
# - token 仍在登记表：本进程内另一个任务正在处理（并发重复投递）→ 不得抢；
# - token 不在登记表：本进程上一轮 run / 上一事件循环遗留的孤儿锁（释放失败
#   或循环已关闭）→ 立即 CAS 接管，不能等 180s TTL 阻塞整个 Kafka 分区。
_PROCESS_ACTIVE_LOCKS: dict[str, str] = {}


def reset_process_lock_registry() -> None:
    """清空进程内活动锁登记（事件循环关闭收口时调用）。"""
    _PROCESS_ACTIVE_LOCKS.clear()


# 持锁期间每 1/3 TTL 续期一次：大文档解析/向量化/批量索引可能远超 TTL，
# 不续期则锁中途过期、第二个 worker 并发处理同一文档（A3-P0）。
_LOCK_HEARTBEAT_INTERVAL_SECONDS = max(30, _LOCK_TTL_SECONDS // 3)
# worker 存活键 TTL：2.5 × 心跳 —— 连续错过 2 次续期才判定持有者已死。
_ALIVE_TTL_SECONDS = int(_LOCK_HEARTBEAT_INTERVAL_SECONDS * 2.5)

# 锁的**绝对最长持有时间**（lease 上限）。
#
# 为什么需要：死锁可以由同伴接管（存活键消失），但「活着却卡死」的持有者会一直续期 ——
# 存活键有效、TTL 也不过期，于是消费端的 DEFERRED 永无终点，整个分区头阻塞且没有尽头
# （issue #708）。有绝对上限后：到点续期失败 → 持有者在下一个 checkpoint 中止（不再写
# chunk/ES），同伴可立即 CAS 接管，分区继续推进。
_LOCK_MAX_HOLD_SECONDS = 1800


def _now_ms() -> int:
    """当前 epoch 毫秒（lease 计算用；与 Redis TTL 同一时钟语义）。"""
    return int(time.time() * 1000)


def _worker_alive_key(worker_id: str | None = None) -> str:
    """worker 存活键：锁的同伴用它判断持有者是否还活着。"""
    return f"worker:{worker_id or _WORKER_ID}:alive"


def _lock_value(token: str, worker_id: str | None = None, deadline_ms: int | None = None) -> str:
    """锁值 = `<worker_id>|<token>|<deadline_ms>`。

    - token：只续/只删自己的锁；
    - worker_id：同伴据此判断持有者是否存活；
    - deadline_ms：lease 绝对上限，过期即可被接管（无论持有者是否存活）。
    """
    stamp = "" if deadline_ms is None else str(deadline_ms)
    return f"{worker_id or _WORKER_ID}|{token}|{stamp}"


def _parse_lock_value(value: str) -> tuple[str, str, int | None]:
    """解析锁值，兼容旧的两段式（`worker|token`，无 deadline）。"""
    parts = str(value).split("|")
    holder = parts[0] if parts else ""
    token = parts[1] if len(parts) > 1 else ""
    deadline: int | None = None
    if len(parts) > 2 and parts[2].strip():
        with suppress(ValueError):
            deadline = int(parts[2])
    return holder, token, deadline


# 只续/只删**自己**的锁：值必须等于本 run 的 token。
# 否则 TTL 过期后新持有者刚拿到的锁会被旧 run 的释放/续期踩掉。
_LOCK_RENEW_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('expire', KEYS[1], ARGV[2])
end
return 0
"""
_LOCK_RELEASE_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""
# 接管死锁：只有当前值仍是「观察到的旧值」时才覆盖（compare-and-swap），
# 避免两个 worker 同时抢同一条死锁时后者踩掉前者刚拿到的锁。
_LOCK_STEAL_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    redis.call('set', KEYS[1], ARGV[2], 'EX', ARGV[3])
    return 1
end
return 0
"""


class DeferredOutcome:
    """第三种终局：消息**未了结**，必须延迟重投（不提交偏移、不记失败）。"""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return "DEFERRED"


DEFERRED = DeferredOutcome()


class StaleRunOutcome:
    """内部哨兵：该消息对应的 job 已完成（SUCCESS）——陈旧重投，不得再触碰文档。"""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return "STALE_RUN"


STALE_RUN = StaleRunOutcome()


def _original_text_and_provenance(chunk_data: dict) -> tuple[str | None, str]:
    """Return only a real parser original; never promote retrieval text as a fallback."""
    original_text = chunk_data.get("original_text")
    if isinstance(original_text, str) and original_text.strip():
        return original_text, "parser_original"
    return None, "legacy_unverified"


def _graph_chunk_text(chunk_data: dict) -> str:
    """GraphRAG 抽取输入：只有被 parser_original 标记证实且非空的 O 才算原文。

    与 preview/review/backfill 的读口径一致；无标记、空白或非字符串
    original_text 一律回退 chunk_text（检索增强文本）。
    """
    original_text = chunk_data.get("original_text")
    if (
        chunk_data.get("text_provenance") == PARSER_ORIGINAL
        and isinstance(original_text, str)
        and original_text.strip()
    ):
        return original_text
    return str(chunk_data.get("chunk_text") or "")


class LockLostError(Exception):
    """持锁 run 在阶段边界发现锁已被接管：立即中止，不再写终态/索引。"""


def _noop() -> None:
    """默认进度回调（不关心进度的调用方）。"""


class DocumentProcessor:
    """Parse, embed, and index one document with idempotent replacement."""

    def __init__(self):
        self.parser = document_service
        # document_id -> 本次处理 run 的锁 token（续期/释放时校验归属）
        self._lock_tokens: dict[str, str] = {}
        # document_id -> lease 绝对上限（epoch ms）：到点必须停手
        self._lock_deadlines: dict[str, int] = {}
        # 心跳续期发现锁已被接管的 document_id 集合：阶段边界据此中止本 run
        self._lock_lost: set[str] = set()

    async def _acquire_processing_lock(self, document_id: str) -> bool | None:
        """Redis SETNX 并发锁（值 = `<worker_id>|<token>|<deadline_ms>`）。

        抢不到锁时按序判断能否接管（都是为了不让一条消息把整个分区堵死）：
        1. 持有者 **lease 已过期** → 接管（即便它还"活着"：活着但卡死同样必须让路，issue #708）；
        2. 持有者 worker 的**存活键不存在**（进程已死）→ 接管。

        Returns:
            True  — 拿到锁（含接管；处理完成后需释放）；
            False — 同一文档有**活着的、lease 未过期**的处理者在跑，本次**不得**当成功提交；
            None  — Redis 不可用，降级为不加锁直接处理（与现有容错风格一致）。
        """
        from app.core.redis import get_redis

        try:
            client = await get_redis()
        except Exception as e:
            logger.warning("[DOC_PROC] Redis unavailable, processing without lock: %s", e)
            return None

        key = f"doc:{document_id}:processing"
        token = uuid.uuid4().hex
        deadline_ms = _now_ms() + _LOCK_MAX_HOLD_SECONDS * 1000
        value = _lock_value(token, deadline_ms=deadline_ms)
        try:
            acquired = await client.set(key, value, nx=True, ex=_LOCK_TTL_SECONDS)
            if acquired:
                self._remember_lock(document_id, token, deadline_ms)
                await self._mark_worker_alive(client)
                return True

            holder = await client.get(key)
            if holder and await self._takeover_if_possible(
                client, key, str(holder), value, document_id
            ):
                self._remember_lock(document_id, token, deadline_ms)
                await self._mark_worker_alive(client)
                return True
            return False
        except Exception as e:
            logger.warning("[DOC_PROC] Redis lock error, processing without lock: %s", e)
            return None

    def _remember_lock(self, document_id: str, token: str, deadline_ms: int) -> None:
        self._lock_tokens[document_id] = token
        self._lock_deadlines[document_id] = deadline_ms
        _PROCESS_ACTIVE_LOCKS[document_id] = token

    async def _mark_worker_alive(self, client) -> None:
        """刷新本 worker 的存活键（锁的同伴据此判断持有者是否还活着）。"""
        with suppress(Exception):
            await client.set(_worker_alive_key(), "1", ex=_ALIVE_TTL_SECONDS)

    async def _takeover_if_possible(
        self, client, key: str, holder_value: str, new_value: str, document_id: str
    ) -> bool:
        """lease 过期 / 持有者已死 / 本进程孤儿锁 → CAS 接管；否则不抢。"""
        holder_worker, token, deadline_ms = _parse_lock_value(holder_value)
        if not holder_worker:
            # 无法识别的旧格式值：保守交给 TTL。
            return False

        if holder_worker == _WORKER_ID:
            # 本进程内仍有活跃处理者：并发重复投递不得抢锁。
            if _PROCESS_ACTIVE_LOCKS.get(document_id) == token:
                return False
            # 本进程遗留的孤儿锁（上一 run 释放失败或旧事件循环已关闭）：
            # 立即接管，避免 TTL 180s 阻塞分区；仍用 CAS 防止并发双抢。
            reason = "local_orphan"
        else:
            lease_expired = deadline_ms is not None and deadline_ms < _now_ms()
            if not lease_expired:
                try:
                    alive = await client.exists(_worker_alive_key(holder_worker))
                except Exception:
                    return False  # 无法确认存活 → 保守不抢
                if alive:
                    return False
            reason = "lease_expired" if lease_expired else "holder_dead"

        stolen = await client.eval(
            _LOCK_STEAL_SCRIPT,
            1,
            key,
            holder_value,
            new_value,
            str(_LOCK_TTL_SECONDS),
        )
        if stolen:
            logger.warning(
                "[DOC_PROC] took over lock document_id=%s holder=%s reason=%s",
                document_id,
                holder_worker,
                reason,
            )
        return bool(stolen)

    async def _renew_processing_lock(self, document_id: str) -> bool:
        """按 TTL 心跳续期（同时刷新 worker 存活键）；token 不匹配或 lease 到顶返回 False。"""
        token = self._lock_tokens.get(document_id)
        if not token:
            return False
        deadline_ms = self._lock_deadlines.get(document_id)
        if deadline_ms is not None and _now_ms() + _LOCK_TTL_SECONDS * 1000 > deadline_ms:
            # lease 绝对上限到了：不再续期，标记锁已丢 → 下一个 checkpoint 中止本 run，
            # 让同伴（或本 worker 的下一次投递）接管，避免"活着但卡死"无限阻塞分区（#708）。
            self._lock_lost.add(document_id)
            logger.error(
                "[DOC_PROC] lease limit reached document_id=%s (max hold=%ss): "
                "stop renewing, abort at next checkpoint",
                document_id,
                _LOCK_MAX_HOLD_SECONDS,
            )
            return False
        try:
            from app.core.redis import get_redis

            client = await get_redis()
            renewed = await client.eval(
                _LOCK_RENEW_SCRIPT,
                1,
                f"doc:{document_id}:processing",
                _lock_value(token, deadline_ms=deadline_ms),
                str(_LOCK_TTL_SECONDS),
            )
            await self._mark_worker_alive(client)
            if not renewed:
                # 锁已过期且被他人接管：本 run 必须尽快中止（阶段边界检查），
                # 否则两个 run 会交替重写 chunk/ES（最后写入者胜）。
                self._lock_lost.add(document_id)
                logger.error(
                    "[DOC_PROC] lock lost during processing document_id=%s: "
                    "token no longer owns the lock; aborting at next checkpoint",
                    document_id,
                )
            return bool(renewed)
        except Exception as e:
            logger.warning("[DOC_PROC] Redis lock renewal failed (TTL will expire): %s", e)
            return False

    async def _lock_heartbeat_loop(self, document_id: str) -> None:
        """持锁期间周期续期，直到被 ``process`` 取消。"""
        while True:
            await asyncio.sleep(_LOCK_HEARTBEAT_INTERVAL_SECONDS)
            await self._renew_processing_lock(document_id)

    def _checkpoint(self, document_id: str, notify: Callable[[], None]) -> None:
        """阶段边界：先刷新进度/心跳，再检查锁归属；丢失则中止本 run。"""
        notify()
        if document_id in self._lock_lost:
            raise LockLostError(document_id)

    async def _release_processing_lock(self, document_id: str) -> None:
        """释放并发锁（仅释放本实例持有且 token 匹配的锁）；失败由 TTL 兜底过期。"""
        token = self._lock_tokens.pop(document_id, None)
        deadline_ms = self._lock_deadlines.pop(document_id, None)
        if token is None:
            # 本实例没有该文档的锁 token（非持有者）：绝不删除/篡改其他持有者的
            # Redis 锁键，也不得清除其进程内活动登记。
            logger.debug(
                "[DOC_PROC] skip lock release document_id=%s: caller holds no token",
                document_id,
            )
            return
        # 只注销自己的登记：token 必须匹配才 pop（即便下面的 Redis 删除失败，
        # 下一次同进程重投也会把该锁视为孤儿并立即 CAS 接管）。
        if _PROCESS_ACTIVE_LOCKS.get(document_id) == token:
            _PROCESS_ACTIVE_LOCKS.pop(document_id, None)
        try:
            from app.core.redis import get_redis

            client = await get_redis()
            await client.eval(
                _LOCK_RELEASE_SCRIPT,
                1,
                f"doc:{document_id}:processing",
                _lock_value(token, deadline_ms=deadline_ms),
            )
        except Exception as e:
            logger.warning("[DOC_PROC] Redis lock release failed (TTL will expire): %s", e)

    async def process(
        self,
        document_id: str,
        job_id: int | None = None,
        on_progress: Callable[[], None] | None = None,
        parse_profile: str | None = None,
    ) -> bool | DeferredOutcome:
        """Run the full document pipeline once.

        Old chunks and ES entries are replaced only after a successful parse, so a
        retry never leaves partial duplicates behind.

        ``on_progress``（可选）在每个阶段边界各调用一次：worker 用它刷新心跳，
        避免单篇大文档的长耗时解析/向量化被健康检查误判为"卡死"（issue #156）。

        返回值契约（issue #301 批 D / #30 起对 consumer 生效；A3-P0 增加第三种）：

        - ``True``——该消息**已了结**：本进程完成索引，或经判断无需（也不应）重投的
          跳过（对象已不存在——响亮日志）。consumer 可以安全提交偏移；
        - ``False``——处理**失败**：文档与任务已尽力如实落 ``FAILED``（含原因），
          consumer 必须按"未提交偏移"处理（走受限重投，见 ``worker/consumer.py``
          的 ``MAX_DELIVERY_ATTEMPTS``），绝不允许当成功提交；
        - ``DEFERRED``——**未了结**（锁被另一处理者持有）：既不是成功也不是失败。
          consumer 必须不提交偏移、不计失败预算，把消息回卷做延迟重投——持锁者
          崩溃时这条投递是文档唯一的恢复路径（A3-P0：修前这里返回 True，
          偏移被提交后文档永久卡 PARSING）。
        """
        notify = on_progress or _noop
        # 每次 run 从干净的结构化上下文开始；processor 单例被并发任务共享。
        _current_stage.set(None)
        _current_code.set(None)
        _current_exception.set(None)
        self._lock_lost.discard(document_id)
        lock_acquired = await self._acquire_processing_lock(document_id)
        if lock_acquired is False:
            # A3-P0：锁竞争不得当成功提交。持锁者自己的投递在成功前不会提交偏移，
            # 本消息保持未提交 → 崩溃/超时后 Kafka 仍能重投，不会留下永久 PARSING。
            logger.warning(
                "[DOC_PROC] defer document_id=%s job_id=%s: another worker holds the "
                "lock; message stays uncommitted for delayed redelivery",
                document_id,
                job_id,
            )
            return DEFERRED
        notify()
        heartbeat_task: asyncio.Task | None = None
        doc = None
        if lock_acquired is True:
            heartbeat_task = asyncio.create_task(self._lock_heartbeat_loop(document_id))
        try:
            try:
                profile = normalize_parse_profile(parse_profile)
            except ValueError as exc:
                # 消息自身的永久缺陷：按终局失败处理（文档/job 落 FAILED，
                # 返回 True 让 consumer 提交偏移），绝不抛出去变成毒消息重投。
                # 外层 finally 仍会释放 processing 锁/心跳，不留悬挂状态。
                _current_stage.set(IndexStage.PARSE)
                _set_error_code(IndexErrorCode.PARSE_PROFILE_INVALID)
                logger.error(
                    "[DOC_PROC] invalid parse_profile, terminal failure document_id=%s "
                    "job_id=%s error=%s",
                    document_id,
                    job_id,
                    exc,
                )
                await self._mark_failed(document_id, str(exc), job_id)
                return True
            logger.info(
                "[DOC_PROC] start document_id=%s job_id=%s parse_profile=%s",
                document_id,
                job_id,
                profile,
            )
            doc = await self._load_and_mark_parsing(document_id, job_id)
            if doc is None:
                _set_error_code(IndexErrorCode.DOCUMENT_NOT_FOUND)
            if doc is STALE_RUN:
                # A3-P0：该 job 已 SUCCESS（INDEXED 与 job 成功同事务提交）。
                # 这是「成功提交后、偏移提交前」崩溃造成的重投：绝不能再进入
                # PARSING/FAILED，否则一次重投失败就能把 INDEXED 终态打回 FAILED。
                logger.info(
                    "[DOC_PROC] stale redelivery of completed job, keeping terminal "
                    "state document_id=%s job_id=%s",
                    document_id,
                    job_id,
                )
                return True
            if doc is None:
                # 对象已不存在：重投永远不会成功——响亮记录后视同"已了结"，
                # 避免 consumer 对毒消息做无意义的重投/重启循环。同时把 job
                # 收敛为 FAILED，避免启动对账每次重启都重新调度这个孤儿任务。
                logger.error("[DOC_PROC] document not found, message is terminal: %s", document_id)
                await self._mark_job_failed(job_id, "文档不存在，任务无法继续（终局）")
                return True

            # 批次六十一：解析阶段包含 LLM 背景摘要与嵌入生成——预算闸门必须先于
            # 任何 LLM/嵌入调用；拒绝时文档/任务诚实 FAILED，不再偷偷烧模型。
            from app.exceptions import QuotaExceededError
            from app.services.organization_settings_service import enforce_organization_quota

            try:
                await enforce_organization_quota(
                    AsyncSessionLocal,
                    doc.organization_id,
                    user_id=getattr(doc, "uploaded_by", None),
                )
            except QuotaExceededError as exc:
                await self._mark_failed(document_id, exc.message, job_id)
                return True

            # 批次八十四：解析前解析本 KB 的切块配置（NULL KB = 历史默认，
            # 行为与旧版逐字一致）。传入 parser 的 chunk_config 让入库按 KB
            # 配置切块；重建/重解析会重新读取，因此配置修改在重建后生效。
            chunk_config = await self._resolve_chunk_config(doc)

            # auto 走原有两参调用，兼容既有 parser 替身/自定义实现；
            # 非 auto 才传第三参（档位差异仅在 PDF 解析内部生效）。
            # M-10：只有解析器真的接受 user_id（或 **kwargs）时才传——旧替身
            # 不因新增的 usage 归因参数而报 unexpected keyword。
            parser_extra: dict[str, Any] = {}
            uploader_id = getattr(doc, "uploaded_by", None)
            try:
                parameters = inspect.signature(self.parser.parse_document).parameters
                accepts_kwargs = any(
                    parameter.kind == inspect.Parameter.VAR_KEYWORD
                    for parameter in parameters.values()
                )
            except (TypeError, ValueError):
                parameters = {}
                accepts_kwargs = False
            if uploader_id is not None and ("user_id" in parameters or accepts_kwargs):
                parser_extra["user_id"] = uploader_id
            if "chunk_config" in parameters or accepts_kwargs:
                parser_extra["chunk_config"] = chunk_config
            _enter_stage(IndexStage.PARSE)
            try:
                if profile == "auto":
                    parse_result = await self.parser.parse_document(
                        doc.file_path,
                        str(doc.organization_id),
                        **parser_extra,
                    )
                else:
                    parse_result = await self.parser.parse_document(
                        doc.file_path,
                        str(doc.organization_id),
                        parse_profile=profile,
                        **parser_extra,
                    )
            except Exception as exc:
                # 保留原异常文本（parse_error 契约不变），只附加稳定码。
                text = str(exc)
                code = (
                    IndexErrorCode.PARSE_UNSUPPORTED_FORMAT
                    if "不支持的文件格式" in text
                    else IndexErrorCode.PARSE_FAILED
                )
                raise IndexPipelineError(text, code=code) from exc
            self._checkpoint(document_id, notify)
            # 分块阶段：parse_document 内部完成语义切分；此处对分块结果做校验
            # （空白块剔除/空内容护栏），失败归 chunk 阶段。
            _enter_stage(IndexStage.CHUNK)
            # 下游 chunk meta_data 来自 chunk["metadata"]：强制把实际档位注入，
            # 兼容 parser 替身/旧实现不写该字段的情况（无 DB migration）。
            profile_used = parse_result.get("parse_profile_used", profile)
            if parse_result.get("outline_json") is not None:
                doc.outline_json = parse_result["outline_json"]
            for chunk_info in parse_result.get("chunks", []):
                chunk_meta = chunk_info.get("metadata")
                if isinstance(chunk_meta, dict):
                    chunk_meta.setdefault("parse_profile", profile_used)
            chunks_data = parse_result.get("chunks", [])
            # issue #301 批 D（#28）：先剔除全空白 chunk 再判空。修前只看"列表非空"，
            # 而扫描件/OCR 缺失时解析链会产出一个**空文本 chunk**（content="" →
            # semantic_chunker 返回 [{"text": ""}]）——空内容因此绕过本护栏，
            # 一路向量化并写 INDEXED（"已完成"的文档永远搜不到）。空内容 = 处理失败。
            non_empty = [c for c in chunks_data if (c.get("chunk_text") or "").strip()]
            if len(non_empty) != len(chunks_data):
                logger.warning(
                    "[DOC_PROC] dropped %d blank chunk(s) document_id=%s",
                    len(chunks_data) - len(non_empty),
                    document_id,
                )
            chunks_data = non_empty
            # 批次八十四：parent_child 策略中父块只落 DB 供上下文展开，不参与
            # 向量化/ES 检索；其余策略全部 chunk 均为可索引子块（行为不变）。
            indexable_chunks = [c for c in chunks_data if (c.get("role") or "child") != "parent"]
            if not chunks_data or not indexable_chunks:
                _set_error_code(IndexErrorCode.CHUNK_EMPTY)
                raise ValueError(
                    "文件解析后无有效文本内容：可能为空文件、扫描件（OCR 依赖不可用）或解析失败。"
                )

            # 嵌入阶段：向量化入口即进入 embed，任何失败都归 embed 阶段。
            _enter_stage(IndexStage.EMBED)
            embeddings = await self._get_embeddings([c["chunk_text"] for c in indexable_chunks])
            self._checkpoint(document_id, notify)
            if len(embeddings) != len(indexable_chunks):
                _set_error_code(IndexErrorCode.EMBED_COUNT_MISMATCH)
                raise ValueError(
                    f"向量生成数量与文本块数量不匹配: {len(embeddings)} vs {len(indexable_chunks)}"
                )

            # 索引阶段：DB chunk 替换 + ES delete/bulk/回读校验都在此完成。
            # 必须先把阶段切到 index，否则这些失败会被误标为 embed 阶段。
            _enter_stage(IndexStage.INDEX)
            await self._replace_document_state(doc, chunks_data, embeddings)
            self._checkpoint(document_id, notify)
            await self._mark_success(document_id, chunks_data, job_id)
            # 注意：这里只刷新进度心跳，不再做锁归属检查——INDEXED/job SUCCESS
            # 已经提交，锁在成功后被接管不影响终态；若在此抛 DEFERRED，会永久
            # 跳过下面的图谱抽取（重投会因 job SUCCESS 走 STALE_RUN）。
            notify()
            # 图谱抽取（GraphRAG 写链 a8a3d155）：放在 INDEXED 落库之后、独立
            # try/except 内（见 _extract_graph_safely）——抽取失败/LLM 不可用
            # 不得把已成功的文档拖成 FAILED。
            await self._extract_graph_safely(doc, chunks_data)
            logger.info("[DOC_PROC] done document_id=%s chunks=%d", document_id, len(chunks_data))
            return True
        except LockLostError:
            # 锁被接管：不写 FAILED（文档可能由新持有者正常推进），按未了结处理，
            # 让 consumer 重投；若新持有者已完成，重投会走 STALE_RUN 跳过。
            logger.warning(
                "[DOC_PROC] aborting run on lost lock document_id=%s job_id=%s "
                "(no terminal state written; message must be redelivered)",
                document_id,
                job_id,
            )
            return DEFERRED
        except Exception as e:
            # 包装异常时以原始 cause 的类名写脱敏详情，便于运维定位真实故障源。
            _current_exception.set(e.__cause__ if isinstance(e, IndexPipelineError) else e)
            if isinstance(e, IndexPipelineError):
                _set_error_code(e.index_error_code)
            logger.error("[DOC_PROC] failed document_id=%s: %s", document_id, e, exc_info=True)
            preserve_indexed = (
                getattr(doc, "_reprocess_previous_status", None) == DocumentStatus.INDEXED
                and not getattr(doc, "_db_chunks_committed", False)
                and not getattr(doc, "_es_delete_started", False)
            )
            # 本次 run 开始前文档已经是 FAILED：这是重复终态处理，不得再次
            # 外发事件（preserve-INDEXED 失败恢复 INDEXED 的 run 不受影响）。
            document_was_failed_before_run = bool(
                doc is not None and getattr(doc, "_document_failed_before_run", False)
            )
            if preserve_indexed:
                logger.info(
                    "[DOC_PROC] rebuild failed before DB chunk commit and ES delete; "
                    "restoring INDEXED document_id=%s job_id=%s",
                    log_safe(document_id),
                    job_id,
                )
                await self._mark_failed(
                    document_id,
                    str(e),
                    job_id,
                    preserve_indexed=True,
                    notify_failure=not document_was_failed_before_run,
                )
            else:
                await self._mark_failed(
                    document_id,
                    str(e),
                    job_id,
                    notify_failure=not document_was_failed_before_run,
                )
            return False
        finally:
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                with suppress(asyncio.CancelledError):
                    await heartbeat_task
            if lock_acquired is True:
                await self._release_processing_lock(document_id)

    async def _resolve_chunk_config(self, doc: Any) -> ChunkConfig:
        """Resolve the document's KB chunk config (NULL KB / legacy => defaults).

        KB lookup is scoped to the document's own organization, so a foreign
        knowledge_base_id can never change how a document is chunked.
        """
        kb_id = getattr(doc, "knowledge_base_id", None)
        if not kb_id:
            return resolve_kb_chunk_config(None)
        try:
            async with AsyncSessionLocal() as session:
                kb = (
                    await session.execute(
                        select(KnowledgeBase).where(
                            KnowledgeBase.id == kb_id,
                            KnowledgeBase.organization_id == doc.organization_id,
                        )
                    )
                ).scalar_one_or_none()
            return resolve_kb_chunk_config(kb)
        except ValueError:
            # 非法持久化配置必须显式失败（不得静默回退默认切块）。
            raise
        except Exception as exc:  # noqa: BLE001 - DB 抖动按默认配置继续，解析后写库会再校验
            logger.warning(
                "[DOC_PROC] load KB chunk config failed document_id=%s: %s",
                getattr(doc, "id", None),
                type(exc).__name__,
            )
            return resolve_kb_chunk_config(None)

    async def _load_and_mark_parsing(
        self, document_id: str, job_id: int | None
    ) -> Document | None | StaleRunOutcome:
        """加载文档并推进到 PARSING；陈旧重投返回 ``STALE_RUN``（不触碰状态）。

        陈旧判定（A3-P0，独立对抗评审 B2）：该消息携带的 job 已 ``SUCCESS``
        ——意味着上一 run 已把文档写成 INDEXED（两者同事务提交），本次是
        「成功提交后、偏移提交前」崩溃造成的重投；或消息没有 job 且文档已
        INDEXED（无 job 的重复投递）。这两种情况一律跳过，否则重投 run 一旦
        解析失败，就会把 INDEXED 终态打回 FAILED。

        有意重处理（知识库重建）会创建**新的 QUEUED job**，不命中判定。
        """
        async with AsyncSessionLocal() as session:
            doc = (
                await session.execute(select(Document).where(Document.id == document_id))
            ).scalar_one_or_none()
            if not doc:
                logger.error("[DOC_PROC] document not found: %s", document_id)
                return None

            job = None
            latest_job_id = None
            if job_id:
                job = await session.get(KnowledgeProcessingJob, job_id)
                # 该文档当前最新 job 的代次：比本消息 job 更新的 job 已存在时，
                # 本消息属于被取代的旧 run（如失败重投期间用户已重建成功），
                # 不得再进入 PARSING/FAILED（否则会把 INDEXED 终态打回）。
                latest_job_id = (
                    await session.execute(
                        select(KnowledgeProcessingJob.id)
                        .where(KnowledgeProcessingJob.document_id == document_id)
                        .order_by(KnowledgeProcessingJob.id.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
            superseded = latest_job_id is not None and job_id is not None and latest_job_id > job_id
            if (
                (job is not None and job.status == KnowledgeJobStatus.SUCCESS)
                or superseded
                or (job is None and doc.status == DocumentStatus.INDEXED)
            ):
                logger.info(
                    "[DOC_PROC] skip stale run (job SUCCESS / superseded by newer job "
                    "/ duplicate delivery of INDEXED document) document_id=%s "
                    "job_id=%s latest_job_id=%s",
                    document_id,
                    job_id,
                    latest_job_id,
                )
                return STALE_RUN

            # 仅本次 run 的瞬态上下文，不落库/不改迁移。只有 DB chunk 替换
            # 尚未提交且 ES delete 尚未开始时，失败才可恢复最后可用版本。
            doc._reprocess_previous_status = (
                doc.status if job is not None and job.trigger_type == "reprocess" else None
            )
            # 出站失败事件以「文档首次进入 FAILED 终态」为界：本次 run 开始前
            # 文档已是 FAILED 时，重复终态处理不得再次通知。preserve-INDEXED
            # 失败会把文档恢复为 INDEXED，因此不会阻断后续真正的 FAILED 转换。
            doc._document_failed_before_run = doc.status == DocumentStatus.FAILED
            doc._db_chunks_committed = False
            doc._es_delete_started = False
            doc.status = DocumentStatus.PARSING
            doc.parse_error = None
            doc.index_stage = IndexStage.PARSE.value
            doc.index_progress = STAGE_PROGRESS[IndexStage.PARSE]
            doc.index_error_code = None
            doc.index_error_detail = None
            if job:
                job.status = KnowledgeJobStatus.PROCESSING
                job.started_at = utcnow()
                job.index_stage = IndexStage.PARSE.value
                job.index_progress = STAGE_PROGRESS[IndexStage.PARSE]
                job.index_error_code = None
                job.index_error_detail = None
            await session.commit()
            return doc

    async def _mark_job_failed(self, job_id: int | None, error: str) -> None:
        """把孤儿 job 收敛为 FAILED（不覆盖已 SUCCESS 的任务）。"""
        if not job_id:
            return
        async with AsyncSessionLocal() as session:
            await session.execute(
                update(KnowledgeProcessingJob)
                .where(
                    KnowledgeProcessingJob.id == job_id,
                    KnowledgeProcessingJob.status != KnowledgeJobStatus.SUCCESS,
                )
                .values(
                    status=KnowledgeJobStatus.FAILED,
                    error_message=error,
                    finished_at=utcnow(),
                    **_structured_fields(),
                )
                .execution_options(synchronize_session=False)
            )
            await session.commit()

    @staticmethod
    def _build_es_source(
        doc: Document,
        chunk_id: str,
        chunk_index: int,
        chunk_data: dict,
        *,
        acl_principals: list[str] | None = None,
    ) -> dict:
        """构造写入 ES 的单条 chunk ``_source``（#188：顶层结构化字段）。

        收口 #188 的三重断链：``section_title`` / ``chunk_index`` / ``chunk_id``
        此前只存在于 ``metadata``（mapping ``enabled=false``，存而不索引）或缺失，
        结构检索/boost 永远命中空气。此处把 mapping 已就绪的字段提升到顶层，
        并新增 ``clause_no`` / ``section_no``（由 ``evals/clauses.py`` 的定义位
        口径抽取，见 ``app/services/clause_refs.py``）。

        条号从 ``original_text``（未加【文档背景】摘要前缀的原文）抽取——
        摘要行不得参与「行首定义位」判定，否则上下文增强会污染条号字段。

        #197：``page_number`` 提升为顶层整型字段（mapping 已就绪）。旧实现只写
        ``metadata.page_number``（``metadata.enabled=false``，存而不索引），而
        上游一直取不到的 None 值也让它无从救起；解析/切分侧产出页码后才真正生效。

        PR1 只增加持久化：``content/chunk_text`` 仍是检索文本；``original_text``
        只保存 parser 真实原文。缺原文时写 ``legacy_unverified``，不把检索文本
        复制成原文。消费者仍沿用原字段，本 PR 不改变 prompt/sources/UI。

        ``embedding`` 由调用方注入（本 helper 不关心向量来源，便于单测）。
        """
        from app.services.document_acl import build_document_acl_principals

        metadata = chunk_data.get("metadata", {}) or {}
        original_text, text_provenance = _original_text_and_provenance(chunk_data)
        # 条款兼容可以回退到 chunk_text；持久化 original 绝不能使用该 fallback。
        clause_fields = extract_clause_fields(original_text or chunk_data["chunk_text"])
        effective_acl = (
            list(acl_principals)
            if acl_principals is not None
            else build_document_acl_principals(
                doc.organization_id,
                getattr(doc, "visibility", None),
                getattr(doc, "uploaded_by", None),
            )
        )
        source = {
            "content": chunk_data["chunk_text"],
            "chunk_text": chunk_data["chunk_text"],
            "text_provenance": text_provenance,
            "organization_id": str(doc.organization_id),
            "knowledge_base_id": getattr(doc, "knowledge_base_id", None),
            "acl_principals": effective_acl,
            "document_id": doc.id,
            # 文档级启停：检索 filter 读这个字段（旧索引无此字段时按 True 兜底）
            "is_enabled": bool(getattr(doc, "is_enabled", True)),
            "filename": doc.filename,
            "file_type": (
                doc.file_type.value if hasattr(doc.file_type, "value") else str(doc.file_type)
            ),
            "file_size": doc.file_size or 0,
            "upload_time": (doc.created_at.isoformat() if doc.created_at else None),
            "user_id": str(doc.uploaded_by),
            "chunk_id": chunk_id,
            "chunk_index": chunk_index,
            # 批次八十四：parent_child 角色/父块引用（普通块 role=child、
            # parent_id=None）。旧索引缺字段时按 child 处理。
            "role": chunk_data.get("role") or "child",
            "parent_id": chunk_data.get("parent_id"),
            # 批次 66：引用可核验的稳定身份。document_version 与 chunk_sha256
            # 随命中返回给 chat/search/share，旧索引缺字段时由引用层回退并
            # 显式标记。
            "document_version": int(getattr(doc, "version_seq", 1) or 1),
            "chunk_sha256": chunk_data.get("_chunk_sha256"),
            # 批次 79：文档内容/处理契约指纹随命中返回，读路径据此检测
            # 「版本号没变但处理契约/内容指纹变了」的引用过期。
            "document_content_sha256": getattr(doc, "content_sha256", None),
            "document_process_fingerprint": document_process_fingerprint(
                getattr(doc, "version_seq", 1), getattr(doc, "content_sha256", None)
            ),
            "start_pos": chunk_data.get("start_pos"),
            "end_pos": chunk_data.get("end_pos"),
            "section_title": metadata.get("section_title"),
            # #197：顶层页码（可检索/可过滤）；非 PDF 格式为 None
            "page_number": metadata.get("page_number"),
            "clause_no": clause_fields["clause_no"],
            "section_no": clause_fields["section_no"],
            "metadata": {
                "chunk_index": chunk_index,
                "chunk_id": chunk_id,
                "page_number": metadata.get("page_number"),
                "section_title": metadata.get("section_title"),
                "role": chunk_data.get("role") or "child",
                "parent_id": chunk_data.get("parent_id"),
            },
        }
        if original_text is not None:
            source["original_text"] = original_text
        return source

    async def _read_authoritative_es_scope(
        self, doc: Document
    ) -> tuple[str | None, list[str], bool]:
        """Re-read authoritative ``(knowledge_base_id, acl_principals)`` from DB for ES indexing.

        Returns ``(kb_id, acl_principals, loaded_from_db)``. Minimal unit-test DB stubs
        whose ``execute()`` returns ``None`` fall back gracefully to in-memory ``doc`` fields.
        """
        from app.models.document import DocumentAcl
        from app.services.document_acl import build_document_acl_principals

        fallback_kb = getattr(doc, "knowledge_base_id", None)
        fallback_vis = getattr(doc, "visibility", None)
        fallback_owner = getattr(doc, "uploaded_by", None)

        async with AsyncSessionLocal() as scope_session:
            res = await scope_session.execute(
                select(
                    Document.visibility,
                    Document.uploaded_by,
                    Document.knowledge_base_id,
                ).where(Document.id == doc.id)
            )
            if res is None:
                return (
                    fallback_kb,
                    build_document_acl_principals(
                        doc.organization_id, fallback_vis, fallback_owner
                    ),
                    False,
                )
            row = res.first()
            if row is not None:
                vis, uploaded_by, kb_id = row
            else:
                vis, uploaded_by, kb_id = fallback_vis, fallback_owner, fallback_kb

            vis_val = vis.value if hasattr(vis, "value") else str(vis or "")
            grants: list[Any] = []
            if vis_val.lower() == "private":
                acl_res = await scope_session.execute(
                    select(DocumentAcl.subject_id).where(
                        DocumentAcl.document_id == doc.id,
                        DocumentAcl.subject_type == "user",
                    )
                )
                if acl_res is not None:
                    grants = list(acl_res.scalars().all())
            principals = build_document_acl_principals(
                doc.organization_id, vis, uploaded_by, grants
            )
            return kb_id, principals, True

    async def _replace_document_state(
        self, doc: Document, chunks_data: list[dict], embeddings: list[list[float]]
    ) -> None:
        chunk_rows: list[DocumentChunk] = []
        es_docs: list[dict] = []

        # 批次 66：版本只在规范化证据文本真正变化时推进。先算整篇指纹，再决定
        # document_version；确定性 chunk id 依赖该版本，因此重建相同内容会得到
        # 完全相同的 id 集合（ES _id 也稳定）。
        # 批次 84：parent_child 的父块也参与证据文本指纹与确定性 id，但只有
        # child（可索引块）拿到 embedding / ES 文档；父块仅落 DB 供上下文展开。
        evidence_texts: list[str] = []
        for chunk_data in chunks_data:
            original_text, _provenance = _original_text_and_provenance(chunk_data)
            evidence_texts.append(
                original_text if original_text is not None else chunk_data["chunk_text"]
            )
        new_content_sha256 = document_content_sha256(evidence_texts)
        doc.version_seq = next_document_version(
            getattr(doc, "version_seq", 1),
            getattr(doc, "content_sha256", None),
            new_content_sha256,
        )
        doc.content_sha256 = new_content_sha256

        indexable_positions = [
            i
            for i, chunk_data in enumerate(chunks_data)
            if (chunk_data.get("role") or "child") != "parent"
        ]
        if len(embeddings) != len(indexable_positions):
            raise ValueError(
                f"向量生成数量与可索引文本块数量不匹配: {len(embeddings)} vs {len(indexable_positions)}"
            )
        embedding_by_position = dict(zip(indexable_positions, embeddings, strict=True))

        # 第一遍：为所有块（含父块）计算确定性 id / 哈希；按 chunk_index 建索引。
        chunk_ids: list[str] = []
        chunk_hashes: list[str] = []
        id_by_index: dict[int, str] = {}
        role_by_index: dict[int, str] = {}
        for i, chunk_data in enumerate(chunks_data):
            chunk_index = chunk_data.get("chunk_index", i)
            evidence_text = evidence_texts[i]
            chunk_sha256 = chunk_text_sha256(evidence_text)
            chunk_id = deterministic_chunk_id(doc.id, doc.version_seq, chunk_index, evidence_text)
            # 批次五十四：把真实 DB chunk id 回写给调用方，图谱抽取的 mention
            # 必须指向真实 document_chunks.id（evidence/provenance 的前提）。
            chunk_data["chunk_id"] = chunk_id
            chunk_data["_chunk_sha256"] = chunk_sha256
            chunk_data["_document_version"] = doc.version_seq
            chunk_ids.append(chunk_id)
            chunk_hashes.append(chunk_sha256)
            try:
                id_by_index[int(chunk_index)] = chunk_id
                role_by_index[int(chunk_index)] = chunk_data.get("role") or "child"
            except (TypeError, ValueError):
                pass

        # 第二遍：解析 parent_id（只接受同一文档内 role=parent 的目标块；
        # 非法/悬空 parent_chunk_index 一律置 None，绝不跨文档挂接）。
        for chunk_data in chunks_data:
            role = chunk_data.get("role") or "child"
            if role == "parent":
                chunk_data["parent_id"] = None
                continue
            meta = chunk_data.get("metadata", {}) or {}
            parent_index = chunk_data.get("parent_chunk_index", meta.get("parent_chunk_index"))
            parent_id = None
            if parent_index is not None:
                try:
                    target_idx = int(parent_index)
                except (TypeError, ValueError):
                    target_idx = None
                if (
                    target_idx is not None
                    and role_by_index.get(target_idx) == "parent"
                    and id_by_index.get(target_idx)
                ):
                    parent_id = id_by_index[target_idx]
            chunk_data["parent_id"] = parent_id

        # ADR-009 D3：先写入基础 ES source；权威 knowledge_base_id / acl_principals 在
        # delete_by_query 之后、bulk_index_documents 之前即时重读，并在 bulk 后复核收敛（C2）。
        from app.core.elasticsearch import resolve_write_index_name

        write_index = resolve_write_index_name()

        for i, chunk_data in enumerate(chunks_data):
            chunk_index = chunk_data.get("chunk_index", i)
            chunk_id = chunk_ids[i]
            chunk_sha256 = chunk_hashes[i]
            role = chunk_data.get("role") or "child"
            metadata = chunk_data.get("metadata", {}) or {}
            original_text, text_provenance = _original_text_and_provenance(chunk_data)
            row_metadata = {**metadata, "text_provenance": text_provenance}
            if role == "parent":
                row_metadata["role"] = "parent"
            raw_section_path = chunk_data.get("section_path") or metadata.get("section_path")
            raw_bboxes = chunk_data.get("anchor_bboxes")
            if raw_bboxes is None:
                raw_bboxes = metadata.get("anchor_bboxes")
            chunk_rows.append(
                DocumentChunk(
                    id=chunk_id,
                    document_id=doc.id,
                    document_version=doc.version_seq,
                    chunk_sha256=chunk_sha256,
                    chunk_index=chunk_index,
                    chunk_text=chunk_data["chunk_text"],
                    original_text=original_text,
                    chunk_length=chunk_data["chunk_length"],
                    role=role,
                    parent_id=chunk_data.get("parent_id"),
                    start_pos=chunk_data.get("start_pos"),
                    end_pos=chunk_data.get("end_pos"),
                    page_number=metadata.get("page_number"),
                    section_title=metadata.get("section_title"),
                    section_path=(str(raw_section_path)[:500] if raw_section_path else None),
                    anchor_bboxes=raw_bboxes if isinstance(raw_bboxes, list) else None,
                    meta_data=row_metadata,
                )
            )
            if i in embedding_by_position:
                source = self._build_es_source(doc, chunk_id, chunk_index, chunk_data)
                source["embedding"] = embedding_by_position[i]
                es_docs.append(
                    {
                        "_index": write_index,
                        "_id": f"{doc.id}_{chunk_id}",
                        "_source": source,
                    }
                )

        async with AsyncSessionLocal() as session:
            # 版本序/内容指纹必须与 chunk 替换同一事务提交：否则「新 chunk +
            # 旧版本」会让下一次重建误判内容未变，或让引用校验指向错误版本。
            doc_update_values: dict[str, Any] = {
                "version_seq": doc.version_seq,
                "content_sha256": doc.content_sha256,
            }
            outline_json = getattr(doc, "outline_json", None)
            if outline_json is not None:
                doc_update_values["outline_json"] = outline_json
            await session.execute(
                update(Document)
                .where(Document.id == doc.id)
                .values(**doc_update_values)
                .execution_options(synchronize_session=False)
            )
            await session.execute(delete(DocumentChunk).where(DocumentChunk.document_id == doc.id))
            session.add_all(chunk_rows)
            await session.commit()
            # 旧 DB chunks 已不可恢复。此后的任何失败都只能收敛为 FAILED，
            # 不得把「旧 ES + 新 DB」重新标成代表旧版可检索的 INDEXED。
            doc._db_chunks_committed = True

        # 批次四十九：旧 ES 删除一旦开始，后续任一失败都可能留下「新旧混合 /
        # 无内容」的索引状态；先 bump 代次，让旧检索结果立即不可达（不 SCAN）。
        try:
            from app.rag.cache import bump_acl_generation

            await bump_acl_generation(doc.organization_id)
        except Exception as cache_err:  # noqa: BLE001 — 失效失败不得阻断重建主流程
            logger.warning(
                "重建开始后推进 ACL 代次失败（org=%s）: %s", doc.organization_id, cache_err
            )

        await create_index_if_not_exists()
        client = await get_elasticsearch()
        # delete 开始后的失败不在本阶段旧版保留承诺内。响应没有异常并不
        # 等于删除成功：false/空响应、shard failures、超时都必须 fail closed。
        # 严格解析与知识库删除链共用同一实现（document_status），避免再次漂移。
        doc._es_delete_started = True
        delete_response = await client.delete_by_query(
            index=write_index,
            query={"term": {"document_id": doc.id}},
            refresh=True,
        )
        require_delete_by_query_response(
            delete_response, context=f"ES delete failed for document {doc.id}"
        )

        # 即使响应看似成功，也必须在 bulk 前回读确认旧 chunk 已清零；否则
        # 「部分删除 + 部分 bulk」可能碰巧达到预期总数并混入旧版。
        remaining_response = await client.count(
            index=write_index,
            query={"term": {"document_id": doc.id}},
        )
        remaining = require_count_response(
            remaining_response,
            context=f"ES delete verification for document {doc.id}",
        )
        if remaining:
            raise RuntimeError(
                f"ES delete verification failed for document {doc.id}: "
                f"{remaining} old chunk(s) remain"
            )

        kb_id_before, acl_before, scope_from_db = await self._read_authoritative_es_scope(doc)
        for action in es_docs:
            action["_source"]["knowledge_base_id"] = kb_id_before
            action["_source"]["acl_principals"] = list(acl_before)

        try:
            bulk_stats = await ElasticsearchTools.bulk_index_documents(es_docs)
            logger.info(
                "[DOC_PROC] ES bulk done document_id=%s chunks=%d batches=%s retried=%s",
                doc.id,
                len(es_docs),
                (bulk_stats or {}).get("batches"),
                (bulk_stats or {}).get("retried"),
            )
            # C2: reconcile scope drift BEFORE _verify_indexed calls refresh so newly indexed
            # chunks carrying stale acl_before are overwritten in place prior to becoming searchable.
            if scope_from_db and es_docs:
                kb_id_after, acl_after, _ = await self._read_authoritative_es_scope(doc)
                if (kb_id_after, acl_after) != (kb_id_before, acl_before):
                    for action in es_docs:
                        action["_source"]["knowledge_base_id"] = kb_id_after
                        action["_source"]["acl_principals"] = list(acl_after)
                    await ElasticsearchTools.bulk_index_documents(es_docs)
        except Exception:
            _set_error_code(IndexErrorCode.INDEX_WRITE_FAILED)
            raise
        # 回读确认把「INDEXED ⟹ 可检索」变成可执行断言（issue #181；
        # bulk 的 raise_on_error 只防部分失败，不能代替这条断言——
        # 完整说明见 document_status.verify_indexed 的 docstring；
        # 校验范围在 #224 加严：embedding 有效性与 organization_id 一致性）。
        # 替换成功还必须精确匹配条数且所有 chunk 完整可检索，不能只 warning。
        try:
            await _verify_indexed(
                client,
                doc.id,
                len(es_docs),
                organization_id=str(doc.organization_id),
                require_complete=True,
            )
        except Exception:
            _set_error_code(IndexErrorCode.INDEX_VERIFICATION_FAILED)
            raise

        # 新内容已校验可检索：再 bump 一次代次，使重建窗口内可能写入的
        # 空/部分结果也立即退出（依旧不 SCAN，旧键随 TTL 自然过期）。
        from app.rag.cache import bump_acl_generation

        await bump_acl_generation(doc.organization_id)

    async def _mark_success(
        self, document_id: str, chunks_data: list[dict], job_id: int | None
    ) -> None:
        """条件写入 INDEXED：已 INDEXED 的终态不被过期 run 的元数据覆盖（A3-P0）。

        doc 条件更新与 job 终态在**同一事务**提交：避免「文档已 INDEXED、job 仍
        QUEUED」的中间态（单次 commit 保证两者要么都写、要么都不写）。
        批次 66 的版本序/内容指纹由 ``_replace_document_state`` 与 chunk 替换
        同事务写入，本函数不重复搬运。
        """
        now = utcnow()
        indexed_chunks = [c for c in chunks_data if (c.get("role") or "child") != "parent"]
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                update(Document)
                .where(
                    Document.id == document_id,
                    Document.status != DocumentStatus.INDEXED,
                )
                .values(
                    status=DocumentStatus.INDEXED,
                    chunk_count=len(indexed_chunks),
                    parsed_at=now,
                    indexed_at=now,
                    content_length=sum(len(c["chunk_text"]) for c in indexed_chunks),
                    parse_error=None,
                    # 成功终态：结构化进度收敛到 100%，错误码/详情清空。
                    **_structured_fields(success=True),
                )
                .execution_options(synchronize_session=False)
            )
            if job_id:
                job = await session.get(KnowledgeProcessingJob, job_id)
                if job:
                    job.status = KnowledgeJobStatus.SUCCESS
                    job.error_message = None
                    job.finished_at = utcnow()
                    for key, value in _structured_fields(success=True).items():
                        setattr(job, key, value)
            await session.commit()
            if not getattr(result, "rowcount", 0):
                # SQLAlchemy 的 MySQL 方言启用 CLIENT.FOUND_ROWS，rowcount 为
                # 「匹配行数」；0 即没有任何行满足 id + status != INDEXED
                # （文档不存在或已是 INDEXED 终态）。
                logger.warning(
                    "[DOC_PROC] INDEXED 写入未生效（文档不存在或已是 INDEXED） document_id=%s",
                    document_id,
                )

    async def _mark_failed(
        self,
        document_id: str,
        error: str,
        job_id: int | None,
        *,
        preserve_indexed: bool = False,
        notify_failure: bool = True,
    ) -> None:
        """写入失败终态；符合条件的 ES 前重建失败恢复最后可用版本。

        批次四十四：仅当本文档**真正落入 FAILED 终态**（``preserve_indexed``
        为 False）、条件 UPDATE 确实生效（``doc_applied``；WHERE 同时排除
        INDEXED 与 FAILED，因此只有真正的 FAILED 转换 rowcount=1）、且本次
        run 不是重复终态处理（``notify_failure``；见 ``_load_and_mark_parsing``
        的 ``_document_failed_before_run``）时，才入队一次
        ``document.processing_failed`` 出站事件。以**文档终态转换**去重，
        不使用 ``job.finished_at``——preserve-INDEXED 失败也会把 job 置 FAILED，
        但文档恢复 INDEXED，之后真正的 FAILED 转换仍必须通知。排除 FAILED
        还覆盖不经过 ``_load_and_mark_parsing`` 的路径（如非法 parse_profile）：
        已 FAILED 文档的重复投递不会再次通知。
        入队放在两次终态写入提交之后、独立 try/except 内：任何异常（含出站
        侧 DB 读取失败）只记日志，绝不改变文档/任务状态或向上抛出。
        """
        target_status = DocumentStatus.INDEXED if preserve_indexed else DocumentStatus.FAILED
        parse_error = None if preserve_indexed else error
        # 同一次失败的结构化字段只解析一次（doc/job 共用），并复用它得到稳定
        # 的 error_code 供出站事件使用（绝不外发异常原文）。
        structured = _structured_fields()
        failure_code = structured.get("index_error_code")
        # 重建失败但保留旧版 INDEXED 时，不往文档写任何新错误字段：文档仍是旧版
        # 可检索内容，写失败码会误导运维。结构化上下文只在真正 FAILED 时落文档。
        doc_fields: dict[str, Any] = {} if preserve_indexed else structured
        job_fields = structured
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                update(Document)
                .where(
                    Document.id == document_id,
                    Document.status != DocumentStatus.INDEXED,
                    # 只有真正的 FAILED 转换才允许 rowcount=1：已 FAILED 的
                    # 文档（含不经过 _load_and_mark_parsing 的 malformed
                    # parse_profile 重复投递）不得再次触发终态通知。
                    Document.status != DocumentStatus.FAILED,
                )
                .values(status=target_status, parse_error=parse_error, **doc_fields)
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            if not getattr(result, "rowcount", 0):
                logger.warning(
                    "[DOC_PROC] 终态写入未生效（文档不存在或已是 INDEXED/FAILED） "
                    "document_id=%s error=%s",
                    log_safe(document_id),
                    log_safe(error),
                )
            doc_applied = bool(getattr(result, "rowcount", 0))

        if job_id:
            async with AsyncSessionLocal() as session:
                # 条件写：并发成功 run 已把 job 置 SUCCESS 时，晚到的失败
                # 不得把任务终态回退为 FAILED（预审建议②）。
                await session.execute(
                    update(KnowledgeProcessingJob)
                    .where(
                        KnowledgeProcessingJob.id == job_id,
                        KnowledgeProcessingJob.status != KnowledgeJobStatus.SUCCESS,
                    )
                    .values(
                        status=KnowledgeJobStatus.FAILED,
                        error_message=error,
                        finished_at=utcnow(),
                        **job_fields,
                    )
                    .execution_options(synchronize_session=False)
                )
                await session.commit()

        if not preserve_indexed and notify_failure and doc_applied:
            # 出站 webhook 是旁路通道：只写 outbox，不联网；失败只记日志。
            try:
                await enqueue_document_processing_failure(
                    document_id,
                    job_id=job_id,
                    error_code=failure_code,
                )
            except Exception as exc:
                # 安全：document_id/job_id 来自 Kafka 消息（用户可控）。本条
                # 日志不引用任何消息值（含长度/存在性），只记录异常类型与稳定
                # error_code（闭集），杜绝 CodeQL py/log-injection / 日志伪造。
                logger.exception(
                    "[DOC_PROC] 出站 webhook 入队异常 error_type=%s error_code=%s"
                    "（不影响文档/任务状态）",
                    type(exc).__name__,
                    failure_code,
                )

    async def _extract_graph_safely(self, doc: Document, chunks_data: list[dict]) -> None:
        """索引成功后的知识图谱抽取（非阻塞契约）。

        - 任何失败（LLM 不可用/超时/DB 异常）只记 warning，文档保持 INDEXED，
          绝不进入 ``_mark_failed``；
        - llm_client 取自 RAG 管线（与 document_parser 摘要生成同口径）；
        - 批次五十四：传入真实 chunk id + 原文，mention 证据必须能回到
          ``document_chunks`` 行；幂等由 rebuild 的按文档替换保证。
        """
        if not settings.GRAPH_RAG_ENABLED:
            return
        try:
            from app.services.graph_rag_service import graph_rag_service
            from app.services.rag_service import rag_service

            # 图谱实体抽取的输入是原文 O——与 DB/preview 同口径：只有
            # parser_original 标记证实且非空的 original_text 才算原文，
            # legacy/无标记/空白一律回退检索增强文本。
            chunks = [
                {
                    "chunk_id": str(chunk_data.get("chunk_id") or ""),
                    "text": _graph_chunk_text(chunk_data),
                }
                for chunk_data in chunks_data
                # 父块只存 DB 供上下文展开、不进入检索索引；图谱提及不得指向
                # 非检索块（否则证据回查会落到不可召回的 parent 行）。
                if (chunk_data.get("role") or "child") != "parent"
            ]
            chunks = [chunk for chunk in chunks if chunk["chunk_id"] and chunk["text"].strip()]
            result = await graph_rag_service.ingest_document(
                document_id=doc.id,
                organization_id=doc.organization_id,
                chunks=chunks,
                llm_client=rag_service.openai_client,
                # M-10：GraphRAG 抽取 usage 归因到文档上传者（缺失时内部任务
                # 不写账，绝不记到 0 号用户）。
                user_id=getattr(doc, "uploaded_by", None),
            )
            logger.info(
                "[DOC_PROC] graph rebuilt document_id=%s entities=%d mentions=%d relations=%d method=%s",
                doc.id,
                result["entities"],
                result["mentions"],
                result["relations"],
                result["method"],
            )
        except Exception as e:
            logger.warning(
                "[DOC_PROC] graph extraction failed (non-blocking) document_id=%s: %s",
                doc.id,
                e,
            )

    async def _get_embeddings(self, texts: list[str]) -> list[list[float]]:
        """Batch embedding with stable length; empty text becomes a placeholder."""
        cleaned = [t.replace("\n", " ") if t and t.strip() else " " for t in texts]
        return await embedding_service.get_embeddings(cleaned)


# Global instance used by the worker, API fallback, and rebuild endpoints.
processor = DocumentProcessor()
