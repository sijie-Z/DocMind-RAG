"""URL/网站连接器服务（批次二十 MVP）。

职责：

- 数据源 CRUD（组织内、KB 同组织校验、URL 归一化去重、上限/间隔校验）；
- 到期领取（``FOR UPDATE SKIP LOCKED``，MySQL；SQLite 忽略锁子句）；
- 单数据源同步：条件 GET → 增量判重（ETag/304/sha256）→ 成功后才建
  Document + Job（trigger_type=connector，本机处理，不新增 Kafka topic）；
- 404/网络错误保留旧文档并记状态；创建者停用即自动停同步。

并发语义：``_active_sources`` 是**进程内**互斥（同名数据源同一时刻只跑一次）；
多进程部署由到期领取的行锁（SKIP LOCKED）保证自动同步不重复领取，手动
run-now 跨进程的互斥留后续（与仓内进程内调度器的已知边界一致）。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from io import BytesIO
from typing import Awaitable, Callable
from urllib.parse import urlsplit

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.time_utils import utcnow
from app.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.document import (
    Document,
    DocumentStatus,
    DocumentType,
    DocumentVisibility,
)
from app.models.knowledge_job import KnowledgeJobStatus, KnowledgeProcessingJob
from app.models.knowledge_source import (
    ITEM_ACTIVE,
    ITEM_ERROR,
    ITEM_NOT_FOUND,
    SOURCE_FAILED,
    SOURCE_PARTIAL,
    SOURCE_RUNNING,
    SOURCE_SUCCESS,
    KnowledgeSource,
    KnowledgeSourceItem,
)
from app.models.user import User
from app.services.audit_service import audit_service
from app.services.connector_fetch import (
    ConnectorFetcher,
    ConnectorFetchError,
    FetchResult,
    build_default_fetcher,
    parse_connector_url,
)
from app.services.knowledge_base_service import knowledge_base_service
from app.services.scheduler.schedule import as_naive_utc

logger = logging.getLogger(__name__)

Uploader = Callable[[str, bytes, str], Awaitable[None]]
Processor = Callable[[str, int], Awaitable[object]]

# 持有后台任务引用，避免 asyncio 在任务完成前将其当作垃圾回收
_background_tasks: set[asyncio.Task] = set()

# 进程内单飞：同一 source 同一时刻只允许一个同步（手动/到点共用）。
_active_sources: set[str] = set()


@dataclass
class SyncOutcome:
    source_id: str
    status: str
    ok: int = 0
    unchanged: int = 0
    failed: int = 0
    skipped_reason: str | None = None
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _SourceSnapshot:
    """抓取前从短事务读出、抓取期间只读的 source 快照。"""

    organization_id: int
    knowledge_base_id: str
    name: str
    created_by: int
    interval_minutes: int
    enabled: bool


@dataclass(frozen=True)
class _ItemSnapshot:
    """抓取前从短事务读出、抓取期间只读的 item 快照。"""

    id: int
    normalized_url: str
    etag: str | None
    last_modified: str | None
    content_sha256: str | None
    document_id: str | None
    status: str


@dataclass(frozen=True)
class _PreparedDocument:
    """抓取阶段完成的对象上传与正文派生（不触碰 DB）。"""

    doc_id: str
    object_name: str
    content: bytes
    digest: str
    filename: str
    title: str
    md5_hash: str
    text_length: int


@dataclass
class _ItemOutcome:
    kind: str  # error | unchanged | changed
    item_status: str = ITEM_ERROR
    error_code: str | None = None
    error_text: str | None = None
    result: FetchResult | None = None
    prepared: _PreparedDocument | None = None
    clear_cursor: bool = False


def _validate_interval(interval_minutes: int) -> None:
    minimum = max(1, int(settings.CONNECTOR_MIN_INTERVAL_MINUTES))
    if interval_minutes < minimum:
        raise ValidationError(f"同步间隔不能少于 {minimum} 分钟")
    if interval_minutes > 10080:
        raise ValidationError("同步间隔不能超过 10080 分钟（7 天）")


def normalize_source_urls(raw_urls: list[str]) -> list[str]:
    """归一化 + 去重 + 数量上限；语法/字面量不安全一律 422。"""
    allow_localhost = bool(settings.CONNECTOR_ALLOW_LOCALHOST)
    normalized: list[str] = []
    for raw in raw_urls:
        try:
            parsed = parse_connector_url(raw, allow_localhost=allow_localhost)
        except ConnectorFetchError as exc:
            # 不把原始 URL 回显进错误（可能含敏感 query）。
            raise ValidationError(f"URL 不合法：{exc.code}（{exc.message}）") from exc
        if parsed.normalized not in normalized:
            normalized.append(parsed.normalized)
    if not normalized:
        raise ValidationError("至少需要一个有效 URL")
    maximum = max(1, int(settings.CONNECTOR_MAX_URLS_PER_SOURCE))
    if len(normalized) > maximum:
        raise ValidationError(f"URL 数量超过上限 {maximum}")
    return normalized


def _filename_from_url(url: str, *, fallback: str) -> str:
    path = urlsplit(url).path
    basename = path.rsplit("/", 1)[-1] if "/" in path else path
    basename = basename.strip()
    if not basename or len(basename) > 200:
        return fallback
    stem = basename.rsplit(".", 1)[0] if "." in basename else basename
    stem = stem.strip() or "webpage"
    return f"{stem[:180]}.txt"


def _error_text(exc: ConnectorFetchError) -> str:
    return f"{exc.code}: {exc.message}"[:500]


def url_hash(normalized_url: str) -> str:
    """唯一键派生：sha256 十六进制（大小写敏感，规避 utf8mb4_ci 的唯一键折叠）。"""
    return hashlib.sha256(normalized_url.encode("utf-8")).hexdigest()


class ConnectorService:
    async def list_sources(
        self,
        db: AsyncSession,
        org_id: int,
        *,
        page: int = 1,
        page_size: int = 20,
        search: str | None = None,
    ) -> tuple[list[KnowledgeSource], int]:
        conditions = [KnowledgeSource.organization_id == org_id]
        if search and search.strip():
            conditions.append(KnowledgeSource.name.like(f"%{search.strip()}%"))
        total = (
            await db.execute(select(func.count(KnowledgeSource.id)).where(*conditions))
        ).scalar() or 0
        page = max(1, int(page))
        page_size = min(100, max(1, int(page_size)))
        rows = (
            await db.execute(
                select(KnowledgeSource)
                .where(*conditions)
                .order_by(KnowledgeSource.created_at.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).scalars()
        return list(rows), int(total)

    async def get_source(self, db: AsyncSession, org_id: int, source_id: str) -> KnowledgeSource:
        source = (
            await db.execute(
                select(KnowledgeSource).where(
                    KnowledgeSource.id == source_id,
                    KnowledgeSource.organization_id == org_id,
                )
            )
        ).scalar_one_or_none()
        if source is None:
            # 跨组织/不存在统一 404，不泄露存在性。
            raise NotFoundError("数据源不存在")
        return source

    async def _validate_knowledge_base(
        self, db: AsyncSession, org_id: int, knowledge_base_id: str
    ) -> None:
        await knowledge_base_service.get(db, org_id, knowledge_base_id)

    async def create_source(
        self,
        db: AsyncSession,
        org_id: int,
        *,
        name: str,
        knowledge_base_id: str,
        urls: list[str],
        interval_minutes: int,
        enabled: bool,
        created_by: int,
    ) -> KnowledgeSource:
        await self._validate_knowledge_base(db, org_id, knowledge_base_id)
        _validate_interval(interval_minutes)
        clean_name = name.strip() if isinstance(name, str) else ""
        if not clean_name:
            raise ValidationError("数据源名称不能为空")
        normalized = normalize_source_urls(urls)
        now = utcnow()
        source = KnowledgeSource(
            id=str(uuid.uuid4()),
            organization_id=org_id,
            knowledge_base_id=knowledge_base_id,
            name=clean_name,
            urls=normalized,
            interval_minutes=int(interval_minutes),
            enabled=bool(enabled),
            created_by=created_by,
            next_sync_at=now + timedelta(minutes=interval_minutes) if enabled else None,
        )
        source.items = [
            KnowledgeSourceItem(normalized_url=url, url_hash=url_hash(url), status=ITEM_ACTIVE)
            for url in normalized
        ]
        db.add(source)
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise ConflictError("数据源 URL 冲突（并发创建？），请重试") from exc
        return source

    async def update_source(
        self,
        db: AsyncSession,
        org_id: int,
        source_id: str,
        *,
        name: str | None = None,
        knowledge_base_id: str | None = None,
        urls: list[str] | None = None,
        interval_minutes: int | None = None,
        enabled: bool | None = None,
    ) -> KnowledgeSource:
        source = await self.get_source(db, org_id, source_id)
        kb_changed = knowledge_base_id is not None and knowledge_base_id != source.knowledge_base_id
        if knowledge_base_id is not None:
            await self._validate_knowledge_base(db, org_id, knowledge_base_id)
            source.knowledge_base_id = knowledge_base_id
        if interval_minutes is not None:
            _validate_interval(interval_minutes)
            source.interval_minutes = int(interval_minutes)
        if name is not None:
            clean_name = name.strip() if isinstance(name, str) else ""
            if not clean_name:
                raise ValidationError("数据源名称不能为空")
            source.name = clean_name
        deleted_item_ids: set[int] = set()
        if urls is not None:
            normalized = normalize_source_urls(urls)
            existing = {item.url_hash: item for item in source.items}
            keep = {url_hash(url) for url in normalized}
            for item in list(source.items):
                if item.url_hash not in keep:
                    deleted_item_ids.add(item.id)
                    await db.delete(item)
            for url in normalized:
                digest = url_hash(url)
                if digest not in existing:
                    db.add(
                        KnowledgeSourceItem(
                            source_id=source.id,
                            normalized_url=url,
                            url_hash=digest,
                        )
                    )
            source.urls = normalized
        if kb_changed:
            # 目标知识库变化：旧增量游标属于旧库，必须清空以强制重新抓取/建文档，
            # 否则同内容 sha256 会命中 unchanged，新库永远拿不到文档。
            for item in source.items:
                if item.id in deleted_item_ids:
                    continue
                item.document_id = None
                item.etag = None
                item.last_modified = None
                item.content_sha256 = None
                item.status = ITEM_ACTIVE
                item.error = None
        if enabled is not None:
            was_enabled = bool(source.enabled)
            source.enabled = bool(enabled)
            if not enabled:
                source.next_sync_at = None
            elif not was_enabled:
                source.next_sync_at = utcnow() + timedelta(minutes=source.interval_minutes)
        elif source.enabled and source.next_sync_at is None:
            # 兼容手工修正：启用但无下次时间时补一个，避免永远不跑。
            source.next_sync_at = utcnow() + timedelta(minutes=source.interval_minutes)
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise ConflictError("数据源 URL 冲突（并发更新？），请重试") from exc
        # 重新查询：refresh(attribute_names=["items"]) 会把其它标量属性置为过期，
        # 在 async 会话里随后投影会触发 MissingGreenlet。整行重查最稳妥。
        return await self.get_source(db, org_id, source_id)

    async def delete_source(self, db: AsyncSession, org_id: int, source_id: str) -> None:
        source = await self.get_source(db, org_id, source_id)
        # get_source 已 selectin 加载 items，ORM 级联删除即可；MySQL 侧另有
        # FK ON DELETE CASCADE 兜底，避免「显式批量删 + 级联删」重复执行。
        await db.delete(source)
        await db.commit()

    async def queue_manual_sync(
        self, db: AsyncSession, org_id: int, source_id: str
    ) -> KnowledgeSource:
        """run-now：校验后把 source 置 running 并在后台启动一次同步。"""
        source = await self.get_source(db, org_id, source_id)
        if not source.enabled:
            raise ConflictError("数据源已暂停，请先恢复后再手动同步")
        if source.id in _active_sources:
            raise ConflictError("该数据源正在同步，请稍后再试")
        creator_active = (
            await db.execute(select(User.is_active).where(User.id == source.created_by))
        ).scalar_one_or_none()
        if creator_active is not True:
            source.enabled = False
            source.next_sync_at = None
            source.last_status = SOURCE_FAILED
            source.last_error = "创建者已停用，自动同步已停止"
            await db.commit()
            raise ConflictError("创建者已停用，不能同步该数据源")
        source.last_status = SOURCE_RUNNING
        source.last_error = None
        await db.commit()
        self.start_background_sync(source.id, status_already_running=True)
        return source

    def start_background_sync(
        self, source_id: str, *, status_already_running: bool = False
    ) -> None:
        coro = self.sync_source(
            source_id,
            advance_schedule=False,
            status_already_running=status_already_running,
        )
        try:
            task = asyncio.create_task(coro)
        except Exception:
            coro.close()
            raise
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

    # ── 同步核心 ─────────────────────────────────────────────────────

    async def sync_source(
        self,
        source_id: str,
        *,
        fetcher: ConnectorFetcher | None = None,
        uploader: Uploader | None = None,
        processor: Processor | None = None,
        now: datetime | None = None,
        advance_schedule: bool = True,
        status_already_running: bool = False,
    ) -> SyncOutcome:
        if source_id in _active_sources:
            return SyncOutcome(
                source_id=source_id,
                status="skipped",
                skipped_reason="in_progress",
            )
        _active_sources.add(source_id)
        try:
            return await self._sync_source_locked(
                source_id,
                fetcher=fetcher,
                uploader=uploader,
                processor=processor,
                now=now,
                advance_schedule=advance_schedule,
                status_already_running=status_already_running,
            )
        except Exception:
            # 未预期异常不得把 source 永久留在 running（可观测的失败终态）。
            await self._mark_source_failed(source_id)
            raise
        finally:
            _active_sources.discard(source_id)

    @staticmethod
    async def _mark_source_failed(source_id: str) -> None:
        try:
            async with AsyncSessionLocal() as db:
                await db.execute(
                    update(KnowledgeSource)
                    .where(KnowledgeSource.id == source_id)
                    .values(last_status=SOURCE_FAILED, last_error="同步异常中止")
                    .execution_options(synchronize_session=False)
                )
                await db.commit()
        except Exception:
            logger.exception("[CONNECTOR] 标记同步失败状态时出错 source=%s", source_id)

    async def _sync_source_locked(
        self,
        source_id: str,
        *,
        fetcher: ConnectorFetcher | None,
        uploader: Uploader | None,
        processor: Processor | None,
        now: datetime | None,
        advance_schedule: bool,
        status_already_running: bool,
    ) -> SyncOutcome:
        started = now or utcnow()
        fetch = fetcher or build_default_fetcher()
        upload = uploader or self._default_uploader
        process_call = processor or self._default_processor
        created_jobs: list[tuple[str, int]] = []

        # 阶段 1：短事务读快照，随后立即释放连接。
        async with AsyncSessionLocal() as db:
            source = await db.get(KnowledgeSource, source_id)
            if source is None:
                return SyncOutcome(
                    source_id=source_id, status="skipped", skipped_reason="not_found"
                )
            if not source.enabled:
                return SyncOutcome(source_id=source_id, status="skipped", skipped_reason="disabled")

            creator_active = (
                await db.execute(select(User.is_active).where(User.id == source.created_by))
            ).scalar_one_or_none()
            creator_id = source.created_by
            if creator_active is not True:
                source.enabled = False
                source.next_sync_at = None
                source.last_status = SOURCE_FAILED
                source.last_error = "创建者已停用，自动同步已停止"
                await db.commit()
                return SyncOutcome(
                    source_id=source_id, status="skipped", skipped_reason="creator_inactive"
                )

            items = list(
                (
                    await db.execute(
                        select(KnowledgeSourceItem)
                        .where(KnowledgeSourceItem.source_id == source_id)
                        .order_by(KnowledgeSourceItem.id)
                    )
                )
                .scalars()
                .all()
            )
            snapshots = [
                _ItemSnapshot(
                    id=item.id,
                    normalized_url=item.normalized_url,
                    etag=item.etag,
                    last_modified=item.last_modified,
                    content_sha256=item.content_sha256,
                    document_id=item.document_id,
                    status=item.status,
                )
                for item in items
            ]
            source_snapshot = _SourceSnapshot(
                organization_id=source.organization_id,
                knowledge_base_id=source.knowledge_base_id,
                name=source.name,
                created_by=source.created_by,
                interval_minutes=source.interval_minutes,
                enabled=source.enabled,
            )
            if not status_already_running:
                source.last_status = SOURCE_RUNNING
                source.last_error = None
            await db.commit()
        # 连接已归还：下面的 DNS/网络/抽取/对象上传期间不持有 DB 会话。

        # 阶段 2：逐 URL 抓取与预处理（无 DB 会话）。
        outcomes: dict[int, _ItemOutcome] = {}
        for snapshot in snapshots:
            try:
                result = await fetch.fetch(
                    snapshot.normalized_url,
                    etag=snapshot.etag,
                    last_modified=snapshot.last_modified,
                )
            except ConnectorFetchError as exc:
                outcomes[snapshot.id] = _ItemOutcome(
                    "error",
                    item_status=ITEM_NOT_FOUND if exc.not_found else ITEM_ERROR,
                    error_code=exc.code,
                    error_text=_error_text(exc),
                )
                continue
            except Exception as exc:  # 未预期异常：同样有界失败，不留 running
                logger.warning(
                    "[CONNECTOR] 抓取异常 source=%s item=%s: %s",
                    source_id,
                    snapshot.id,
                    type(exc).__name__,
                )
                outcomes[snapshot.id] = _ItemOutcome(
                    "error",
                    error_code="fetch_error",
                    error_text=f"fetch_error: {type(exc).__name__}",
                )
                continue

            if result.not_modified:
                if not snapshot.document_id:
                    outcomes[snapshot.id] = _ItemOutcome(
                        "error",
                        error_code="unexpected_304",
                        error_text="unexpected_304: 目标在无条件请求下返回 304",
                        clear_cursor=True,
                    )
                else:
                    outcomes[snapshot.id] = _ItemOutcome("unchanged", result=result)
                continue

            if snapshot.document_id and result.sha256 and result.sha256 == snapshot.content_sha256:
                outcomes[snapshot.id] = _ItemOutcome("unchanged", result=result)
                continue

            try:
                prepared = await self._prepare_document(source_snapshot, result, upload)
            except ConnectorFetchError as exc:
                outcomes[snapshot.id] = _ItemOutcome(
                    "error", error_code=exc.code, error_text=_error_text(exc)
                )
                continue
            except Exception as exc:
                logger.error(
                    "[CONNECTOR] 建文档前置处理失败 source=%s item=%s: %s",
                    source_id,
                    snapshot.id,
                    type(exc).__name__,
                )
                outcomes[snapshot.id] = _ItemOutcome(
                    "error",
                    error_code="document_error",
                    error_text=f"document_error: {type(exc).__name__}",
                )
                continue
            outcomes[snapshot.id] = _ItemOutcome("changed", result=result, prepared=prepared)

        # 阶段 3：短事务落库（Document/Job/item/source 状态）。
        ok = unchanged = failed = 0
        errors: list[str] = []
        async with AsyncSessionLocal() as db:
            source = await db.get(KnowledgeSource, source_id)
            if source is None:
                return SyncOutcome(
                    source_id=source_id, status="skipped", skipped_reason="not_found"
                )

            creator_active = (
                await db.execute(select(User.is_active).where(User.id == source.created_by))
            ).scalar_one_or_none()
            if creator_active is not True:
                source.enabled = False
                source.next_sync_at = None
                source.last_status = SOURCE_FAILED
                source.last_error = "创建者已停用，自动同步已停止"
                await db.commit()
                return SyncOutcome(
                    source_id=source_id, status="skipped", skipped_reason="creator_inactive"
                )
            if not source.enabled:
                source.last_status = SOURCE_FAILED
                source.last_error = "同步期间数据源被暂停，结果未应用"
                await db.commit()
                return SyncOutcome(source_id=source_id, status="skipped", skipped_reason="disabled")

            current_items = {
                item.id: item
                for item in (
                    (
                        await db.execute(
                            select(KnowledgeSourceItem).where(
                                KnowledgeSourceItem.source_id == source_id
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            }
            for snapshot in snapshots:
                item = current_items.get(snapshot.id)
                outcome = outcomes.get(snapshot.id)
                if item is None or outcome is None:
                    # 抓取期间 URL 被移除/替换：旧结果不落到新 item 上。
                    continue
                item.last_fetched_at = started
                if outcome.kind == "error":
                    item.status = outcome.item_status
                    item.error = outcome.error_text
                    if outcome.clear_cursor:
                        item.etag = None
                        item.last_modified = None
                    failed += 1
                    errors.append(outcome.error_code or "unknown")
                    continue
                if outcome.kind == "unchanged":
                    item.status = ITEM_ACTIVE
                    item.error = None
                    if outcome.result is not None:
                        if outcome.result.etag:
                            item.etag = outcome.result.etag
                        if outcome.result.last_modified:
                            item.last_modified = outcome.result.last_modified
                    unchanged += 1
                    ok += 1
                    continue

                assert outcome.prepared is not None
                doc_id, job_id = await self._create_document_for_item(db, source, outcome.prepared)
                item.status = ITEM_ACTIVE
                item.error = None
                item.document_id = doc_id
                item.content_sha256 = outcome.prepared.digest
                if outcome.result is not None:
                    item.etag = outcome.result.etag
                    item.last_modified = outcome.result.last_modified
                created_jobs.append((doc_id, job_id))
                ok += 1

            finished = utcnow()
            source.last_synced_at = finished
            if failed == 0:
                source.last_status = SOURCE_SUCCESS
                source.last_error = None
            elif ok == 0:
                source.last_status = SOURCE_FAILED
                source.last_error = self._summary_error(failed, errors)
            else:
                source.last_status = SOURCE_PARTIAL
                source.last_error = self._summary_error(failed, errors)
            if source.enabled and advance_schedule:
                source.next_sync_at = finished + timedelta(minutes=source.interval_minutes)
            await db.commit()

        for doc_id, job_id in created_jobs:
            self._schedule_processing(process_call, doc_id, job_id)

        outcome_summary = SyncOutcome(
            source_id=source_id,
            status=SOURCE_FAILED
            if failed and not ok
            else (SOURCE_PARTIAL if failed else SOURCE_SUCCESS),
            ok=ok,
            unchanged=unchanged,
            failed=failed,
            errors=errors,
        )
        # 审计只记计数/状态，不含 URL/正文。
        await audit_service.log_activity(
            user_id=creator_id,
            action="connector_sync",
            target_type="knowledge_source",
            target_id=source_id,
            detail=(
                f"连接器同步 {outcome_summary.status}: 成功 {ok}（未变化 {unchanged}），失败 {failed}"
            ),
        )
        return outcome_summary

    @staticmethod
    async def _prepare_document(
        source: _SourceSnapshot,
        result: FetchResult,
        uploader: Uploader,
    ) -> _PreparedDocument:
        text = result.text or ""
        content = text.encode("utf-8")
        max_bytes = max(1, int(settings.CONNECTOR_MAX_BYTES))
        if len(content) > max_bytes:
            raise ConnectorFetchError("too_large", "抽取正文超过大小上限")
        digest = result.sha256 or hashlib.sha256(content).hexdigest()
        object_name = f"connector/{source.organization_id}/{digest}.txt"
        await uploader(object_name, content, "text/plain; charset=utf-8")
        fallback = f"connector-{digest[:8]}.txt"
        filename = _filename_from_url(result.final_url, fallback=fallback)
        return _PreparedDocument(
            doc_id=str(uuid.uuid4()),
            object_name=object_name,
            content=content,
            digest=digest,
            filename=filename,
            title=(result.title or filename)[:500],
            md5_hash=hashlib.md5(content, usedforsecurity=False).hexdigest(),
            text_length=len(text),
        )

    @staticmethod
    async def _create_document_for_item(
        db: AsyncSession,
        source: KnowledgeSource,
        prepared: _PreparedDocument,
    ) -> tuple[str, int]:
        document = Document(
            id=prepared.doc_id,
            filename=prepared.filename,
            file_path=prepared.object_name,
            file_size=len(prepared.content),
            file_type=DocumentType.TXT,
            mime_type="text/plain",
            md5_hash=prepared.md5_hash,
            status=DocumentStatus.PENDING,
            organization_id=source.organization_id,
            knowledge_base_id=source.knowledge_base_id,
            uploaded_by=source.created_by,
            title=prepared.title,
            description=f"URL 数据源：{source.name}"[:2000],
            keywords=[],
            visibility=DocumentVisibility.ORGANIZATION,
            content_length=prepared.text_length,
        )
        db.add(document)
        job = KnowledgeProcessingJob(
            document_id=prepared.doc_id,
            organization_id=source.organization_id,
            trigger_type="connector",
            status=KnowledgeJobStatus.QUEUED,
            retry_count=0,
            local_fallback=True,
        )
        db.add(job)
        await db.flush()
        return prepared.doc_id, int(job.id)

    @staticmethod
    def _summary_error(failed: int, errors: list[str]) -> str:
        recent = "、".join(sorted(set(errors))[:5])
        return f"{failed} 个 URL 同步失败（{recent}）"[:2000]

    @staticmethod
    async def _default_uploader(object_name: str, data: bytes, content_type: str) -> None:
        from app.core.minio_client import minio_client

        await asyncio.to_thread(
            minio_client.put_object,
            object_name=object_name,
            data=BytesIO(data),
            length=len(data),
            content_type=content_type,
        )

    @staticmethod
    async def _default_processor(document_id: str, job_id: int) -> object:
        from app.worker.doc_processor import processor

        return await processor.process(document_id, job_id)

    @staticmethod
    def _schedule_processing(process_call: Processor, document_id: str, job_id: int) -> None:
        async def _run() -> None:
            try:
                await process_call(document_id, job_id)
            except Exception as exc:  # 单任务异常不拖垮调度循环
                logger.error(
                    "[CONNECTOR] 文档处理异常 document=%s job=%s: %s",
                    document_id,
                    job_id,
                    type(exc).__name__,
                )

        try:
            task = asyncio.create_task(_run())
        except Exception:
            logger.exception(
                "[CONNECTOR] 无法调度文档处理 document=%s job=%s（启动对账会回收）",
                document_id,
                job_id,
            )
            return
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)


async def claim_due_sources(
    now: datetime,
    *,
    limit: int = 5,
    session_factory=None,
) -> list[str]:
    """领取到期数据源并推进下次时间；MySQL 用 ``FOR UPDATE SKIP LOCKED``。

    创建者已停用的到期源先置为暂停（可观测），不进入同步队列。
    """
    factory = session_factory or AsyncSessionLocal
    now = as_naive_utc(now)
    limit = max(1, int(limit))
    async with factory() as db:
        active_creator_ids = select(User.id).where(User.is_active.is_(True))
        # 创建者停用即停：显式落 enabled=False，避免每轮重复扫描。
        await db.execute(
            update(KnowledgeSource)
            .where(
                KnowledgeSource.enabled.is_(True),
                KnowledgeSource.next_sync_at.isnot(None),
                KnowledgeSource.next_sync_at <= now,
                ~KnowledgeSource.created_by.in_(active_creator_ids),
            )
            .values(
                enabled=False,
                next_sync_at=None,
                last_status=SOURCE_FAILED,
                last_error="创建者已停用，自动同步已停止",
            )
            .execution_options(synchronize_session=False)
        )
        rows = list(
            (
                await db.execute(
                    select(KnowledgeSource)
                    .where(
                        KnowledgeSource.enabled.is_(True),
                        KnowledgeSource.next_sync_at.isnot(None),
                        KnowledgeSource.next_sync_at <= now,
                        KnowledgeSource.created_by.in_(active_creator_ids),
                    )
                    .order_by(KnowledgeSource.next_sync_at)
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        ids: list[str] = []
        for source in rows:
            source.next_sync_at = now + timedelta(minutes=source.interval_minutes)
            ids.append(source.id)
        await db.commit()
        return ids


class ConnectorScheduler:
    """进程内连接器同步循环（CONNECTOR_ENABLED 门控，见 bootstrap）。"""

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] | None = None,
        poll_seconds: int | None = None,
        session_factory=None,
        sync=None,
        sleep=None,
        max_concurrent: int = 3,
    ) -> None:
        self._clock = clock or utcnow
        self._poll_seconds = poll_seconds
        self._session_factory = session_factory
        self._sync = sync or connector_service.sync_source
        self._sleep = sleep or asyncio.sleep
        self._max_concurrent = max(1, int(max_concurrent))
        self._in_flight: dict[str, asyncio.Task] = {}

    @property
    def poll_seconds(self) -> int:
        if self._poll_seconds is not None:
            return max(1, int(self._poll_seconds))
        return max(10, int(settings.CONNECTOR_POLL_SECONDS))

    @property
    def in_flight_count(self) -> int:
        return sum(1 for task in self._in_flight.values() if not task.done())

    async def run_loop(self) -> None:
        while True:
            try:
                await self.tick_once()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # 单次 tick 失败不终止循环
                logger.error("[CONNECTOR] 调度 tick 异常: %s", type(exc).__name__)
            try:
                await self._sleep(self.poll_seconds)
            except asyncio.CancelledError:
                break

    async def tick_once(self, now: datetime | None = None) -> list[str]:
        current = now or self._clock()
        capacity = self._max_concurrent - self.in_flight_count
        if capacity <= 0:
            return []
        ids = await claim_due_sources(
            current, limit=capacity, session_factory=self._session_factory
        )
        for source_id in ids:
            task = asyncio.create_task(self._sync(source_id, advance_schedule=False))
            self._in_flight[source_id] = task
            task.add_done_callback(
                lambda t, sid=source_id: (
                    self._in_flight.pop(sid, None) if self._in_flight.get(sid) is t else None
                )
            )
        return ids

    async def wait_for_idle(self) -> None:
        tasks = list(self._in_flight.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


connector_service = ConnectorService()
connector_scheduler = ConnectorScheduler()

__all__ = [
    "ConnectorScheduler",
    "ConnectorService",
    "SyncOutcome",
    "claim_due_sources",
    "connector_scheduler",
    "connector_service",
    "normalize_source_urls",
]
