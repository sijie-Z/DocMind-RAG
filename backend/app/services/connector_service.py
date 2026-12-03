"""URL/网站连接器服务（批次二十 MVP）。

职责：

- 数据源 CRUD（组织内、KB 同组织校验、URL 归一化去重、上限/间隔校验）；
- 到期领取（``FOR UPDATE SKIP LOCKED``，MySQL；SQLite 忽略锁子句）；
- 单数据源同步：条件 GET → 增量判重（ETag/304/sha256）→ 成功后才建
  Document + Job（trigger_type=connector，本机处理，不新增 Kafka topic）；
- 404/网络错误保留旧文档并记状态；创建者停用即自动停同步。

并发语义（批次二十二起）：跨进程互斥由数据库行上的**同步锁**承担——
``claim_source`` 用原子 ``UPDATE ... WHERE sync_lock_until IS NULL OR <= now``
写入随机 token 与租约到期时间；调度与 run-now 共用这一条路径。锁持有期间
第二个 claim 失败（run-now → 409 ``CONNECTOR_SYNC_IN_PROGRESS``，调度 → skip）；
同步结束在 ``finally`` 中按 token 释放；进程崩溃来不及释放时，锁在 TTL 到期后
可被重新领取。``_active_sources`` 仍是进程内单飞，作为廉价的第一道闸。

运行历史（批次二十四）：成功持有锁后写一条 running 运行记录，同步返回/抛
异常时在同一旁路事务里收尾（含 skipped）；运行记录失败绝不影响同步。开始新
运行会先把该源遗留的 running 行标为 failed/interrupted；收尾只更新
``WHERE status='running'``，失锁旧运行不会覆盖新持有者的行。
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

from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.time_utils import utcnow
from app.exceptions import (
    ConflictError,
    NotFoundError,
    UnprocessableEntityError,
    ValidationError,
)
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
    RUN_ERROR_INTERRUPTED,
    RUN_FAILED,
    RUN_RUNNING,
    RUN_STATUSES,
    RUN_TRIGGER_MANUAL,
    RUN_TRIGGER_SCHEDULED,
    RUN_TRIGGERS,
    SOURCE_FAILED,
    SOURCE_PARTIAL,
    SOURCE_RUNNING,
    SOURCE_SUCCESS,
    SOURCE_TYPE_GITHUB,
    SOURCE_TYPE_NOTION,
    SOURCE_TYPE_S3,
    SOURCE_TYPE_SITEMAP,
    SOURCE_TYPE_URL,
    SOURCE_TYPES,
    KnowledgeSource,
    KnowledgeSourceItem,
    KnowledgeSourceSyncRun,
)
from app.models.organization import Organization
from app.models.user import User
from app.services.audit_service import audit_service
from app.services.connector_alert_service import notify_sync_failure
from app.services.connector_fetch import (
    ConnectorFetcher,
    ConnectorFetchError,
    FetchResult,
    RawFetcher,
    build_default_fetcher,
    build_default_sitemap_fetcher,
    parse_connector_url,
)
from app.services.connector_github import (
    GithubClient,
    GithubDocFile,
    GithubValidationError,
    build_default_github_client,
    github_content_sha256,
    normalize_github_branch,
    normalize_github_paths,
    normalize_github_repo,
    validate_github_token,
)
from app.services.connector_notion import (
    NotionClient,
    NotionPage,
    NotionValidationError,
    build_default_notion_client,
    discover_notion_pages,
    normalize_notion_page_ids,
    notion_item_url,
    validate_notion_token,
)
from app.services.connector_s3 import (
    S3_BINARY_MIME_TYPES,
    S3ClientProtocol,
    S3ConnectorClient,
    S3Object,
    S3ValidationError,
    build_default_s3_client,
    is_s3_binary_key,
    normalize_s3_bucket,
    normalize_s3_prefix,
    normalize_s3_region,
    s3_binary_extension,
    s3_item_url,
    validate_s3_access_key,
    validate_s3_endpoint,
    validate_s3_secret_key,
)
from app.services.connector_sitemap import discover_sitemap
from app.services.knowledge_base_service import knowledge_base_service
from app.services.outbound_webhook_service import enqueue_connector_sync_failure
from app.services.scheduler.schedule import as_naive_utc
from app.services.webhook_service import (
    WebhookEncryptionError,
    decrypt_secret,
    encrypt_secret,
)

logger = logging.getLogger(__name__)

Uploader = Callable[[str, bytes, str], Awaitable[None]]
Processor = Callable[[str, int], Awaitable[object]]

# 持有后台任务引用，避免 asyncio 在任务完成前将其当作垃圾回收
_background_tasks: set[asyncio.Task] = set()

# 进程内单飞：同一 source 同一时刻只允许一个同步（手动/到点共用）。
_active_sources: set[str] = set()

# 本进程已 claim、尚未被 sync_source 消费的锁令牌（source_id -> token）。
# 调度/run-now 在同一进程内 claim 后经此交给后台任务；跨进程互斥仍以数据库
# ``sync_lock_token`` 为准，本表只是避免复制 token 到每个调用签名。
_claimed_lock_tokens: dict[str, str] = {}


def _max_sources_per_org() -> int:
    return max(1, int(settings.CONNECTOR_MAX_SOURCES_PER_ORG))


def _max_url_length() -> int:
    return max(1, int(settings.CONNECTOR_MAX_URL_LENGTH))


def _max_interval_minutes() -> int:
    minimum = max(1, int(settings.CONNECTOR_MIN_INTERVAL_MINUTES))
    return max(minimum, int(settings.CONNECTOR_MAX_INTERVAL_MINUTES))


def _lock_ttl_seconds() -> int:
    return max(1, int(settings.CONNECTOR_SYNC_LOCK_SECONDS))


# 批次三十八：单次「重试失败项」最多重置的 item 数。硬顶 500，调用方传入更大
# 的 limit 也会被截断，避免一次清空海量失败条目；重复点击可分批消化。
MAX_RETRY_FAILED_ITEMS = 500

# 批次三十九：连接器健康概览。sources 列表最多返回 100 条（totals 仍按全组织
# 聚合）；last_error 出参截断到 200 字符（源侧可存到 2000）；due_soon 窗口 1h。
HEALTH_OVERVIEW_MAX_SOURCES = 100
HEALTH_OVERVIEW_ERROR_MAX_CHARS = 200
HEALTH_OVERVIEW_DUE_SOON = timedelta(hours=1)


def _run_retention() -> int:
    """每源保留的运行历史条数（<=0 按 1 兜底，避免误删当前行之外的全部历史）。"""
    return max(1, int(settings.CONNECTOR_SYNC_RUN_RETENTION))


def _normalize_run_trigger(trigger: str | None) -> str:
    """触发方式闭集校验：未知值一律按 scheduled（不信任调用方自由字符串）。"""
    return trigger if trigger in RUN_TRIGGERS else RUN_TRIGGER_SCHEDULED


def _bounded_error_summary(errors: list[str]) -> str | None:
    """错误码汇总：排序去重的稳定码集合，有界（≤10 项 / ≤500 字符）。

    只放错误码，绝不拼接 URL、正文或原始异常文本。
    """
    if not errors:
        return None
    unique = sorted({str(code) for code in errors if code})
    if not unique:
        return None
    return ", ".join(unique[:10])[:500]


def _claim_statement(source_id: str, *, token: str, now: datetime, until: datetime):
    """原子 claim：仅当锁空闲或已过期时写入 token/租约。

    MySQL 默认 UPDATE 返回「实际变更行数」；token 每次随机，成功 claim 必然
    变更 1 行，失败（锁未过期）变更 0 行，因此 ``rowcount`` 可作判据。
    """
    return (
        update(KnowledgeSource)
        .where(
            KnowledgeSource.id == source_id,
            or_(
                KnowledgeSource.sync_lock_until.is_(None),
                KnowledgeSource.sync_lock_until <= now,
            ),
        )
        .values(
            sync_lock_token=token,
            sync_lock_until=until,
            last_sync_started_at=now,
            last_status=SOURCE_RUNNING,
            last_error=None,
        )
        .execution_options(synchronize_session=False)
    )


async def claim_source(
    source_id: str,
    *,
    ttl_seconds: int | None = None,
    now: datetime | None = None,
    session_factory=None,
) -> str | None:
    """尝试领取数据源同步锁；成功返回 token，锁被占用返回 None。

    原子性完全由 ``_claim_statement`` 的单条 UPDATE 保证（无需先读后写）。
    """
    factory = session_factory or AsyncSessionLocal
    current = now if now is not None else utcnow()
    ttl = max(1, int(ttl_seconds)) if ttl_seconds is not None else _lock_ttl_seconds()
    token = uuid.uuid4().hex
    async with factory() as db:
        result = await db.execute(
            _claim_statement(
                source_id,
                token=token,
                now=current,
                until=current + timedelta(seconds=ttl),
            )
        )
        await db.commit()
        return token if result.rowcount == 1 else None


async def release_source_lock(
    source_id: str,
    token: str,
    *,
    session_factory=None,
) -> bool:
    """按 token 释放同步锁；token 不匹配（锁已过期被他人重领）时不动。

    返回是否实际清除了本 token 持有的锁。
    """
    factory = session_factory or AsyncSessionLocal
    async with factory() as db:
        result = await db.execute(
            update(KnowledgeSource)
            .where(
                KnowledgeSource.id == source_id,
                KnowledgeSource.sync_lock_token == token,
            )
            .values(sync_lock_token=None, sync_lock_until=None)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        return result.rowcount == 1


async def renew_source_lock(
    source_id: str,
    token: str,
    *,
    ttl_seconds: int | None = None,
    now: datetime | None = None,
    session_factory=None,
) -> bool:
    """续租同步锁（持有者心跳）：token 匹配才延长 ``sync_lock_until``。

    长同步（多 URL × 抓取预算）可能超过一次租约；stage 2 在抓取循环中定期
    续租，避免合法长跑被误判为崩溃遗留锁。token 不匹配返回 False（锁已丢）。
    """
    factory = session_factory or AsyncSessionLocal
    current = now if now is not None else utcnow()
    ttl = max(1, int(ttl_seconds)) if ttl_seconds is not None else _lock_ttl_seconds()
    async with factory() as db:
        result = await db.execute(
            update(KnowledgeSource)
            .where(
                KnowledgeSource.id == source_id,
                KnowledgeSource.sync_lock_token == token,
            )
            .values(sync_lock_until=current + timedelta(seconds=ttl))
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        return result.rowcount == 1


@dataclass
class SyncOutcome:
    source_id: str
    status: str
    ok: int = 0
    unchanged: int = 0
    failed: int = 0
    pruned: int = 0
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
    source_type: str = SOURCE_TYPE_URL
    sitemap_url: str | None = None
    github_repo: str | None = None
    github_branch: str | None = None
    github_paths: list[str] | None = None
    github_token_ciphertext: str | None = None
    github_token_fingerprint: str | None = None
    notion_page_ids: list[str] | None = None
    notion_token_ciphertext: str | None = None
    notion_token_fingerprint: str | None = None
    s3_endpoint: str | None = None
    s3_bucket: str | None = None
    s3_prefix: str | None = None
    s3_region: str | None = None
    s3_access_key_ciphertext: str | None = None
    s3_secret_key_ciphertext: str | None = None
    s3_credentials_fingerprint: str | None = None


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
    # github 源专用：仓库内相对路径与本次发现返回的 blob sha（增量判据）。
    github_path: str | None = None
    github_blob_sha: str | None = None
    # notion 源专用：页面 ID、本次发现返回的 last_edited_time 与标题。
    notion_page_id: str | None = None
    notion_last_edited_time: str | None = None
    notion_title: str | None = None
    # s3 源专用：对象键与本次发现返回的 ETag（增量判据）。
    s3_key: str | None = None
    s3_object_etag: str | None = None


@dataclass(frozen=True)
class _PreparedDocument:
    """抓取阶段完成的对象上传与正文派生（不触碰 DB）。

    批次三十四修订：**不保留对象正文/原始字节**。二进制文档可达 20MB，若每个
    待落库条目都持有 payload，500 个对象会让一次同步驻留数 GB 内存；上传在
    ``prepare`` 阶段完成，后续只保留元数据（``file_size``/``md5_hash`` 等）。
    """

    doc_id: str
    object_name: str
    file_size: int
    digest: str
    filename: str
    title: str
    md5_hash: str
    text_length: int
    file_type: DocumentType = DocumentType.TXT
    mime_type: str = "text/plain"


@dataclass
class _ItemOutcome:
    kind: str  # error | unchanged | changed
    item_status: str = ITEM_ERROR
    error_code: str | None = None
    error_text: str | None = None
    result: FetchResult | None = None
    prepared: _PreparedDocument | None = None
    clear_cursor: bool = False


@dataclass(frozen=True)
class _ReconcileResult:
    """sitemap 发现成功后的对账结果（短事务产物）。"""

    snapshots: list[_ItemSnapshot] = field(default_factory=list)
    pruned: int = 0
    skipped_reason: str | None = None
    error_code: str | None = None


# item.error 的稳定值：条目不在最近一次成功的 sitemap 发现集中（下线但保留游标）。
ITEM_ERROR_NOT_IN_SITEMAP = "not_in_sitemap"
# 同上，github 源：文件不在最近一次成功的仓库发现集中（下线但保留游标）。
ITEM_ERROR_NOT_IN_GITHUB = "not_in_github"
# 同上，notion 源：页面不在最近一次成功的页面发现集中（下线但保留游标）。
ITEM_ERROR_NOT_IN_NOTION = "not_in_notion"
# 同上，s3 源：对象不在最近一次成功的 bucket/prefix 发现集中（下线但保留游标）。
ITEM_ERROR_NOT_IN_S3 = "not_in_s3"
# update_source 的「未提供」哨兵：None 是显式 null（sitemap 源不合法），二者必须区分。
_UNSET = object()


def github_item_url(repo: str, branch: str, path: str) -> str:
    """github item 的展示/唯一键 URL（仅展示；不发起请求）。"""
    return f"https://github.com/{repo}/blob/{branch}/{path}"


def _github_validation(fn, *args):
    """把客户端模块的输入校验异常映射为 422（消息不回显 token）。"""
    try:
        return fn(*args)
    except GithubValidationError as exc:
        raise UnprocessableEntityError(str(exc)) from exc


def encrypt_github_token(token: str) -> str:
    """用现有 Fernet helper 加密 PAT；未配置密钥时 422（公开仓库可不填）。"""
    try:
        return encrypt_secret(token)
    except WebhookEncryptionError as exc:
        raise UnprocessableEntityError(
            "未配置 WEBHOOK_ENCRYPTION_KEY，无法保存私有仓库 GitHub 令牌；公开仓库可不填令牌"
        ) from exc


def decrypt_github_token(ciphertext: str) -> str:
    """解密 PAT；密钥不匹配/密文损坏时抛有界 ConnectorFetchError。"""
    try:
        return decrypt_secret(ciphertext)
    except WebhookEncryptionError as exc:
        raise ConnectorFetchError(
            "github_token_error", "GitHub 令牌无法解密（加密密钥已变更或密文损坏）"
        ) from exc


def github_token_fingerprint(ciphertext: str | None) -> str | None:
    """密文的 sha256 指纹（只用于「发现期间令牌被轮换/清除」检测）。

    指纹不是凭据，也不可逆推明文；调用方只比较相等性，绝不记录/回显。
    """
    if not ciphertext:
        return None
    return hashlib.sha256(ciphertext.encode("utf-8")).hexdigest()


def _notion_validation(fn, *args):
    """把客户端模块的 Notion 输入校验异常映射为 422（消息不回显 token）。"""
    try:
        return fn(*args)
    except NotionValidationError as exc:
        raise UnprocessableEntityError(str(exc)) from exc


def encrypt_notion_token(token: str) -> str:
    """用现有 Fernet helper 加密 Notion integration token；未配置密钥时 422。"""
    try:
        return encrypt_secret(token)
    except WebhookEncryptionError as exc:
        raise UnprocessableEntityError(
            "未配置 WEBHOOK_ENCRYPTION_KEY，无法保存 Notion integration token"
        ) from exc


def decrypt_notion_token(ciphertext: str) -> str:
    """解密 token；密钥不匹配/密文损坏时抛有界 ConnectorFetchError。"""
    try:
        return decrypt_secret(ciphertext)
    except WebhookEncryptionError as exc:
        raise ConnectorFetchError(
            "notion_token_error", "Notion 令牌无法解密（加密密钥已变更或密文损坏）"
        ) from exc


def notion_token_fingerprint(ciphertext: str | None) -> str | None:
    """密文的 sha256 指纹（只用于「发现期间令牌被轮换/清除」检测）。"""
    if not ciphertext:
        return None
    return hashlib.sha256(ciphertext.encode("utf-8")).hexdigest()


def _s3_validation(fn, *args):
    """把 S3 客户端模块的输入校验异常映射为 422（消息不回显输入值/凭据）。"""
    try:
        return fn(*args)
    except S3ValidationError as exc:
        raise UnprocessableEntityError(exc.message) from exc


async def validate_s3_endpoint_input(raw: str | None) -> str:
    """校验 endpoint（语法 + DNS 全解析逐地址）并返回归一化字符串。

    私网/ULA 是否放行由 ``CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS``（默认 false）
    决定；环回/链路本地/元数据地址始终拒绝。任何失败 422 且不回显原始 endpoint
    （可能含 userinfo）。
    """
    try:
        endpoint = await validate_s3_endpoint(
            raw or "",
            allow_private_endpoints=bool(settings.CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS),
        )
    except S3ValidationError as exc:
        raise UnprocessableEntityError(exc.message) from exc
    return endpoint.normalized


def encrypt_s3_credentials(access_key: str, secret_key: str) -> tuple[str, str]:
    """用现有 Fernet helper 加密 S3 凭据；未配置密钥时 422（不回显凭据）。"""
    try:
        return encrypt_secret(access_key), encrypt_secret(secret_key)
    except WebhookEncryptionError as exc:
        raise UnprocessableEntityError("未配置 WEBHOOK_ENCRYPTION_KEY，无法保存 S3 凭据") from exc


def decrypt_s3_credentials(
    access_key_ciphertext: str | None, secret_key_ciphertext: str | None
) -> tuple[str, str]:
    """解密 S3 凭据；缺失/密钥不匹配/密文损坏时抛有界 ConnectorFetchError。"""
    if not access_key_ciphertext or not secret_key_ciphertext:
        raise ConnectorFetchError("s3_credentials_error", "S3 凭据缺失")
    try:
        return (
            decrypt_secret(access_key_ciphertext),
            decrypt_secret(secret_key_ciphertext),
        )
    except WebhookEncryptionError as exc:
        raise ConnectorFetchError(
            "s3_credentials_error", "S3 凭据无法解密（加密密钥已变更或密文损坏）"
        ) from exc


def s3_credentials_fingerprint(
    access_key_ciphertext: str | None, secret_key_ciphertext: str | None
) -> str | None:
    """凭据密文的 sha256 指纹（只比较相等性；绝不记录/回显明文或密文）。"""
    if not access_key_ciphertext and not secret_key_ciphertext:
        return None
    digest = hashlib.sha256()
    digest.update((access_key_ciphertext or "").encode("utf-8"))
    digest.update(b"\x00")
    digest.update((secret_key_ciphertext or "").encode("utf-8"))
    return digest.hexdigest()


def _validate_interval(interval_minutes: int) -> None:
    minimum = max(1, int(settings.CONNECTOR_MIN_INTERVAL_MINUTES))
    if interval_minutes < minimum:
        raise UnprocessableEntityError(f"同步间隔不能少于 {minimum} 分钟")
    maximum = _max_interval_minutes()
    if interval_minutes > maximum:
        raise UnprocessableEntityError(f"同步间隔不能超过 {maximum} 分钟")


def normalize_source_urls(raw_urls: list[str]) -> list[str]:
    """归一化 + 去重 + 数量/长度上限；语法/字面量不安全一律 4xx。"""
    allow_localhost = bool(settings.CONNECTOR_ALLOW_LOCALHOST)
    max_length = _max_url_length()
    normalized: list[str] = []
    for raw in raw_urls:
        if isinstance(raw, str) and len(raw.strip()) > max_length:
            # 不回显原始 URL（可能含敏感 query）。
            raise UnprocessableEntityError(f"单个 URL 不能超过 {max_length} 个字符")
        try:
            parsed = parse_connector_url(raw, allow_localhost=allow_localhost)
        except ConnectorFetchError as exc:
            # 不把原始 URL 回显进错误（可能含敏感 query）。
            raise ValidationError(f"URL 不合法：{exc.code}（{exc.message}）") from exc
        if len(parsed.normalized) > max_length:
            raise UnprocessableEntityError(f"单个 URL 不能超过 {max_length} 个字符")
        if parsed.normalized not in normalized:
            normalized.append(parsed.normalized)
    if not normalized:
        raise ValidationError("至少需要一个有效 URL")
    maximum = max(1, int(settings.CONNECTOR_MAX_URLS_PER_SOURCE))
    if len(normalized) > maximum:
        raise ValidationError(f"URL 数量超过上限 {maximum}")
    return normalized


def normalize_sitemap_url(raw: str | None) -> str:
    """校验并归一化 sitemap 入口 URL；任何失败都 422 且不回显原始 URL。"""
    max_length = _max_url_length()
    if not isinstance(raw, str) or not raw.strip():
        raise UnprocessableEntityError("sitemap 数据源必须提供 sitemap URL")
    if len(raw.strip()) > max_length:
        raise UnprocessableEntityError(f"sitemap URL 不能超过 {max_length} 个字符")
    try:
        parsed = parse_connector_url(raw, allow_localhost=bool(settings.CONNECTOR_ALLOW_LOCALHOST))
    except ConnectorFetchError as exc:
        # 不回显原始 URL（可能含敏感 query）；只带稳定错误码与有界文案。
        raise UnprocessableEntityError(f"sitemap URL 不合法：{exc.code}（{exc.message}）") from exc
    if len(parsed.normalized) > max_length:
        raise UnprocessableEntityError(f"sitemap URL 不能超过 {max_length} 个字符")
    return parsed.normalized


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

    async def get_health_overview(
        self,
        db: AsyncSession,
        org_id: int,
        *,
        max_sources: int = HEALTH_OVERVIEW_MAX_SOURCES,
    ) -> dict:
        """批次三十九：组织级连接器健康概览（只读聚合，不触发同步）。

        口径：
        - ``failing`` = ``last_status=failed`` 或该源仍有 ``status=error`` item；
          只用 item 的**计数**，不把 URL/正文带出；
        - ``error_items`` = 本组织全部 error item 数；
        - ``running`` = ``last_status=running``（claim 时原子写入，跨进程一致）；
        - ``due_soon`` = ``next_sync_at <= now + 1h``（含已过期未跑）。

        查询形态：固定两条 SELECT —— 一条对 ``source LEFT JOIN item`` 的分组
        子查询做 totals 聚合，一条取排序后的前 N 个源（N 默认 100，多取 1 条
        判定 truncated）。无论源/条目多少都不按源或条目逐条查询（无 N+1），
        也不读取关系属性（``items`` 的 selectin 加载不会触发）。
        """
        limit = max(1, min(int(max_sources), HEALTH_OVERVIEW_MAX_SOURCES))
        due_cutoff = utcnow() + HEALTH_OVERVIEW_DUE_SOON
        error_count = func.coalesce(
            func.sum(case((KnowledgeSourceItem.status == ITEM_ERROR, 1), else_=0)), 0
        )
        per_source = (
            select(
                KnowledgeSource.id.label("id"),
                KnowledgeSource.name.label("name"),
                KnowledgeSource.source_type.label("source_type"),
                KnowledgeSource.enabled.label("enabled"),
                KnowledgeSource.last_status.label("last_status"),
                KnowledgeSource.last_error.label("last_error"),
                KnowledgeSource.last_synced_at.label("last_synced_at"),
                KnowledgeSource.next_sync_at.label("next_sync_at"),
                func.count(KnowledgeSourceItem.id).label("item_count"),
                error_count.label("error_count"),
            )
            .select_from(KnowledgeSource)
            .outerjoin(KnowledgeSourceItem, KnowledgeSourceItem.source_id == KnowledgeSource.id)
            .where(KnowledgeSource.organization_id == org_id)
            .group_by(
                KnowledgeSource.id,
                KnowledgeSource.name,
                KnowledgeSource.source_type,
                KnowledgeSource.enabled,
                KnowledgeSource.last_status,
                KnowledgeSource.last_error,
                KnowledgeSource.last_synced_at,
                KnowledgeSource.next_sync_at,
            )
            .subquery()
        )
        failing = or_(
            per_source.c.last_status == SOURCE_FAILED,
            per_source.c.error_count > 0,
        )
        totals_row = (
            await db.execute(
                select(
                    func.count(per_source.c.id),
                    func.coalesce(func.sum(case((per_source.c.enabled.is_(True), 1), else_=0)), 0),
                    func.coalesce(func.sum(case((failing, 1), else_=0)), 0),
                    func.coalesce(func.sum(per_source.c.error_count), 0),
                    func.coalesce(
                        func.sum(case((per_source.c.last_status == SOURCE_RUNNING, 1), else_=0)),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    and_(
                                        per_source.c.next_sync_at.is_not(None),
                                        per_source.c.next_sync_at <= due_cutoff,
                                    ),
                                    1,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                )
            )
        ).one()

        # 失败源优先；同组内最近同步在前（null 最后），再按名称/ID 稳定排序。
        rows = (
            await db.execute(
                select(per_source)
                .order_by(
                    case((failing, 1), else_=0).desc(),
                    per_source.c.last_synced_at.is_(None),
                    per_source.c.last_synced_at.desc(),
                    per_source.c.name.asc(),
                    per_source.c.id.asc(),
                )
                .limit(limit + 1)
            )
        ).all()
        truncated = len(rows) > limit

        sources: list[dict] = []
        for row in rows[:limit]:
            last_error = row.last_error or None
            if last_error is not None:
                last_error = last_error[:HEALTH_OVERVIEW_ERROR_MAX_CHARS]
            sources.append(
                {
                    "id": row.id,
                    "name": row.name,
                    "source_type": row.source_type or SOURCE_TYPE_URL,
                    "enabled": bool(row.enabled),
                    "last_status": row.last_status,
                    "last_error": last_error,
                    "last_synced_at": row.last_synced_at,
                    "next_sync_at": row.next_sync_at,
                    "item_count": int(row.item_count or 0),
                    "error_count": int(row.error_count or 0),
                    "running": row.last_status == SOURCE_RUNNING,
                }
            )
        return {
            "totals": {
                "sources": int(totals_row[0] or 0),
                "enabled": int(totals_row[1] or 0),
                "failing": int(totals_row[2] or 0),
                "error_items": int(totals_row[3] or 0),
                "running": int(totals_row[4] or 0),
                "due_soon": int(totals_row[5] or 0),
            },
            "sources": sources,
            "truncated": truncated,
        }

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

    async def list_runs(
        self,
        db: AsyncSession,
        org_id: int,
        source_id: str,
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[KnowledgeSourceSyncRun], int]:
        """组织内单数据源的同步运行历史（started_at DESC, id DESC 分页）。

        先 ``get_source(org_id, source_id)``：跨组织/不存在统一 404，绝不因
        source_id 猜中而泄露其它组织的运行记录。
        """
        await self.get_source(db, org_id, source_id)
        page = max(1, int(page))
        page_size = min(100, max(1, int(page_size)))
        conditions = (
            KnowledgeSourceSyncRun.source_id == source_id,
            KnowledgeSourceSyncRun.organization_id == org_id,
        )
        total = (
            await db.execute(select(func.count(KnowledgeSourceSyncRun.id)).where(*conditions))
        ).scalar() or 0
        rows = (
            await db.execute(
                select(KnowledgeSourceSyncRun)
                .where(*conditions)
                .order_by(
                    KnowledgeSourceSyncRun.started_at.desc(),
                    KnowledgeSourceSyncRun.id.desc(),
                )
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).scalars()
        return list(rows), int(total)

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
        source_type: str = SOURCE_TYPE_URL,
        sitemap_url: str | None = None,
        github_repo: str | None = None,
        github_branch: str | None = None,
        github_paths: list[str] | None = None,
        github_token: str | None = None,
        notion_page_ids: list[str] | None = None,
        notion_token: str | None = None,
        s3_endpoint: str | None = None,
        s3_bucket: str | None = None,
        s3_prefix: str | None = None,
        s3_region: str | None = None,
        s3_access_key: str | None = None,
        s3_secret_key: str | None = None,
        alert_on_failure: bool = True,
    ) -> KnowledgeSource:
        await self._validate_knowledge_base(db, org_id, knowledge_base_id)
        # 配额是 check-then-insert：MySQL 下必须用组织行锁把同一组织的并发创建
        # 串行化（锁随本次 commit 释放），否则两个请求可能同读 count 后都插入。
        # SQLite 忽略 FOR UPDATE；串行语义由单测覆盖，真实并发由 integration 覆盖。
        await db.execute(select(Organization.id).where(Organization.id == org_id).with_for_update())
        maximum_sources = _max_sources_per_org()
        # 必须用锁定读（current read）计数：MySQL 默认 REPEATABLE READ 下，
        # 普通 COUNT 会复用事务开始时的快照，即使组织行锁已串行化，也可能
        # 看不到前一个创建者刚提交的 source。锁定读始终读最新已提交版本。
        existing_sources = len(
            (
                await db.execute(
                    select(KnowledgeSource.id)
                    .where(KnowledgeSource.organization_id == org_id)
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        if existing_sources >= maximum_sources:
            raise UnprocessableEntityError(
                f"数据源数量已达上限 {maximum_sources}，请先删除不用的数据源"
            )
        _validate_interval(interval_minutes)
        clean_name = name.strip() if isinstance(name, str) else ""
        if not clean_name:
            raise ValidationError("数据源名称不能为空")
        if source_type not in SOURCE_TYPES:
            raise UnprocessableEntityError("数据源类型不合法")
        normalized: list[str] = []
        normalized_sitemap: str | None = None
        normalized_github_repo: str | None = None
        normalized_github_branch: str | None = None
        normalized_github_paths: list[str] | None = None
        github_token_ciphertext: str | None = None
        normalized_notion_page_ids: list[str] | None = None
        notion_token_ciphertext: str | None = None
        normalized_s3_endpoint: str | None = None
        normalized_s3_bucket: str | None = None
        normalized_s3_prefix: str | None = None
        normalized_s3_region: str | None = None
        s3_access_key_ciphertext: str | None = None
        s3_secret_key_ciphertext: str | None = None
        # 「提供了任何 S3 字段」按 None 判定而非真值：空串也视为跨类型误用。
        s3_field_provided = (
            s3_endpoint is not None
            or s3_bucket is not None
            or s3_prefix is not None
            or s3_region is not None
            or s3_access_key is not None
            or s3_secret_key is not None
        )
        if source_type == SOURCE_TYPE_SITEMAP:
            # 互斥：sitemap 源的条目全部来自发现，urls 必须为空数组。
            if urls:
                raise UnprocessableEntityError("sitemap 数据源不能配置 URL 列表")
            if github_repo is not None or github_branch is not None or github_paths or github_token:
                raise UnprocessableEntityError("sitemap 数据源不支持 GitHub 字段")
            if notion_page_ids is not None or notion_token:
                raise UnprocessableEntityError("sitemap 数据源不支持 Notion 字段")
            if s3_field_provided:
                raise UnprocessableEntityError("sitemap 数据源不支持 S3 字段")
            normalized_sitemap = normalize_sitemap_url(sitemap_url)
        elif source_type == SOURCE_TYPE_GITHUB:
            # 互斥：github 源的条目全部来自仓库发现，urls 必须为空，且不接受 sitemap。
            if urls:
                raise UnprocessableEntityError("GitHub 数据源不能配置 URL 列表")
            if sitemap_url is not None:
                raise UnprocessableEntityError("GitHub 数据源不支持 sitemap_url")
            if notion_page_ids is not None or notion_token:
                raise UnprocessableEntityError("GitHub 数据源不支持 Notion 字段")
            if s3_field_provided:
                raise UnprocessableEntityError("GitHub 数据源不支持 S3 字段")
            if not github_repo or not str(github_repo).strip():
                raise UnprocessableEntityError("GitHub 数据源必须提供 owner/name 仓库")
            normalized_github_repo = _github_validation(normalize_github_repo, github_repo)
            normalized_github_branch = _github_validation(normalize_github_branch, github_branch)
            normalized_github_paths = _github_validation(normalize_github_paths, github_paths)
            if github_token is not None and str(github_token).strip():
                token = _github_validation(validate_github_token, github_token)
                # 明文只在本函数栈内存在：落库前立即加密，绝不写日志/审计。
                github_token_ciphertext = encrypt_github_token(token)
        elif source_type == SOURCE_TYPE_NOTION:
            # 互斥：notion 源的条目全部来自页面发现，urls 必须为空，且不接受
            # sitemap/GitHub/S3 字段；根页面 ID 与 token 均必填。
            if urls:
                raise UnprocessableEntityError("Notion 数据源不能配置 URL 列表")
            if sitemap_url is not None:
                raise UnprocessableEntityError("Notion 数据源不支持 sitemap_url")
            if github_repo is not None or github_branch is not None or github_paths or github_token:
                raise UnprocessableEntityError("Notion 数据源不支持 GitHub 字段")
            if s3_field_provided:
                raise UnprocessableEntityError("Notion 数据源不支持 S3 字段")
            if not notion_page_ids:
                raise UnprocessableEntityError("Notion 数据源必须提供至少一个根页面 ID")
            normalized_notion_page_ids = _notion_validation(
                normalize_notion_page_ids, notion_page_ids
            )
            if not notion_token or not str(notion_token).strip():
                raise UnprocessableEntityError("Notion 数据源必须提供 integration token")
            token = _notion_validation(validate_notion_token, notion_token)
            # 明文只在本函数栈内存在：落库前立即加密，绝不写日志/审计。
            notion_token_ciphertext = encrypt_notion_token(token)
        elif source_type == SOURCE_TYPE_S3:
            # 互斥：s3 源的条目全部来自 bucket/prefix 发现，urls 必须为空，且不
            # 接受 sitemap/GitHub/Notion 字段；endpoint/bucket/凭据均必填。
            if urls:
                raise UnprocessableEntityError("S3 数据源不能配置 URL 列表")
            if sitemap_url is not None:
                raise UnprocessableEntityError("S3 数据源不支持 sitemap_url")
            if github_repo is not None or github_branch is not None or github_paths or github_token:
                raise UnprocessableEntityError("S3 数据源不支持 GitHub 字段")
            if notion_page_ids is not None or notion_token:
                raise UnprocessableEntityError("S3 数据源不支持 Notion 字段")
            if not s3_endpoint or not str(s3_endpoint).strip():
                raise UnprocessableEntityError("S3 数据源必须提供 endpoint")
            normalized_s3_endpoint = await validate_s3_endpoint_input(s3_endpoint)
            normalized_s3_bucket = _s3_validation(normalize_s3_bucket, s3_bucket)
            normalized_s3_prefix = _s3_validation(normalize_s3_prefix, s3_prefix)
            normalized_s3_region = _s3_validation(normalize_s3_region, s3_region)
            if (
                not s3_access_key
                or not str(s3_access_key).strip()
                or not s3_secret_key
                or not str(s3_secret_key).strip()
            ):
                raise UnprocessableEntityError("S3 数据源必须提供 access key 与 secret key")
            access_key = _s3_validation(validate_s3_access_key, s3_access_key)
            secret_key = _s3_validation(validate_s3_secret_key, s3_secret_key)
            # 明文只在本函数栈内存在：落库前立即加密，绝不写日志/审计。
            s3_access_key_ciphertext, s3_secret_key_ciphertext = encrypt_s3_credentials(
                access_key, secret_key
            )
        else:
            if sitemap_url is not None:
                raise UnprocessableEntityError("URL 数据源不支持 sitemap_url")
            if github_repo is not None or github_branch is not None or github_paths or github_token:
                raise UnprocessableEntityError("URL 数据源不支持 GitHub 字段")
            if notion_page_ids is not None or notion_token:
                raise UnprocessableEntityError("URL 数据源不支持 Notion 字段")
            if s3_field_provided:
                raise UnprocessableEntityError("URL 数据源不支持 S3 字段")
            normalized = normalize_source_urls(urls)
        now = utcnow()
        source = KnowledgeSource(
            id=str(uuid.uuid4()),
            organization_id=org_id,
            knowledge_base_id=knowledge_base_id,
            name=clean_name,
            source_type=source_type,
            sitemap_url=normalized_sitemap,
            github_repo=normalized_github_repo,
            github_branch=normalized_github_branch,
            github_paths=normalized_github_paths,
            github_token_ciphertext=github_token_ciphertext,
            notion_page_ids=normalized_notion_page_ids,
            notion_token_ciphertext=notion_token_ciphertext,
            s3_endpoint=normalized_s3_endpoint,
            s3_bucket=normalized_s3_bucket,
            s3_prefix=normalized_s3_prefix,
            s3_region=normalized_s3_region,
            s3_access_key_ciphertext=s3_access_key_ciphertext,
            s3_secret_key_ciphertext=s3_secret_key_ciphertext,
            urls=normalized,
            interval_minutes=int(interval_minutes),
            enabled=bool(enabled),
            alert_on_failure=bool(alert_on_failure),
            created_by=created_by,
            next_sync_at=now + timedelta(minutes=interval_minutes) if enabled else None,
        )
        if source_type == SOURCE_TYPE_URL:
            source.items = [
                KnowledgeSourceItem(normalized_url=url, url_hash=url_hash(url), status=ITEM_ACTIVE)
                for url in normalized
            ]
        else:
            # 显式置空：避免响应投影在新对象上触发异步懒加载（MissingGreenlet）。
            source.items = []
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
        source_type: str | None = None,
        sitemap_url: str | None | object = _UNSET,
        github_repo: str | None = None,
        github_branch: str | None | object = _UNSET,
        github_paths: list[str] | None | object = _UNSET,
        github_token: str | None = None,
        clear_github_token: bool = False,
        notion_page_ids: list[str] | None = None,
        notion_token: str | None = None,
        clear_notion_token: bool = False,
        s3_endpoint: str | None = None,
        s3_bucket: str | None = None,
        s3_prefix: str | None | object = _UNSET,
        s3_region: str | None | object = _UNSET,
        s3_access_key: str | None = None,
        s3_secret_key: str | None = None,
        clear_s3_credentials: bool = False,
        alert_on_failure: bool | None = None,
    ) -> KnowledgeSource:
        source = await self.get_source(db, org_id, source_id)
        current_type = source.source_type or SOURCE_TYPE_URL
        if source_type is not None and source_type != current_type:
            raise UnprocessableEntityError("数据源类型创建后不可修改")
        is_sitemap = current_type == SOURCE_TYPE_SITEMAP
        is_github = current_type == SOURCE_TYPE_GITHUB
        is_notion = current_type == SOURCE_TYPE_NOTION
        is_s3 = current_type == SOURCE_TYPE_S3
        github_field_provided = (
            github_repo is not None
            or github_branch is not _UNSET
            or github_paths is not _UNSET
            or bool(github_token and github_token.strip())
            or bool(clear_github_token)
        )
        if not is_github and github_field_provided:
            raise UnprocessableEntityError("仅 GitHub 数据源支持 GitHub 字段")
        notion_field_provided = (
            notion_page_ids is not None
            or bool(notion_token and notion_token.strip())
            or bool(clear_notion_token)
        )
        if not is_notion and notion_field_provided:
            raise UnprocessableEntityError("仅 Notion 数据源支持 Notion 字段")
        s3_field_provided = (
            s3_endpoint is not None
            or s3_bucket is not None
            or s3_prefix is not _UNSET
            or s3_region is not _UNSET
            or s3_access_key is not None
            or s3_secret_key is not None
            or bool(clear_s3_credentials)
        )
        if not is_s3 and s3_field_provided:
            raise UnprocessableEntityError("仅 S3 数据源支持 S3 字段")
        if is_sitemap:
            if urls:
                # sitemap 源的条目全部来自发现：非空 URL 列表一律拒绝；
                # 显式空数组（前端表单会带 urls: []）视为 no-op。
                raise UnprocessableEntityError("sitemap 数据源不支持 URL 列表")
            if sitemap_url is not _UNSET:
                if sitemap_url is None:
                    raise UnprocessableEntityError("sitemap URL 不能为空")
                source.sitemap_url = normalize_sitemap_url(str(sitemap_url))
        elif is_github:
            if urls:
                raise UnprocessableEntityError("GitHub 数据源不支持 URL 列表")
            if sitemap_url is not _UNSET:
                raise UnprocessableEntityError("GitHub 数据源不支持 sitemap_url")
        elif is_notion:
            if urls:
                raise UnprocessableEntityError("Notion 数据源不支持 URL 列表")
            if sitemap_url is not _UNSET:
                raise UnprocessableEntityError("Notion 数据源不支持 sitemap_url")
        elif is_s3:
            if urls:
                raise UnprocessableEntityError("S3 数据源不支持 URL 列表")
            if sitemap_url is not _UNSET:
                raise UnprocessableEntityError("S3 数据源不支持 sitemap_url")
        elif sitemap_url is not _UNSET:
            raise UnprocessableEntityError("URL 数据源不支持 sitemap_url")
        kb_changed = knowledge_base_id is not None and knowledge_base_id != source.knowledge_base_id
        if knowledge_base_id is not None:
            await self._validate_knowledge_base(db, org_id, knowledge_base_id)
            source.knowledge_base_id = knowledge_base_id
        if interval_minutes is not None:
            _validate_interval(interval_minutes)
            source.interval_minutes = int(interval_minutes)
        if alert_on_failure is not None:
            source.alert_on_failure = bool(alert_on_failure)
        if name is not None:
            clean_name = name.strip() if isinstance(name, str) else ""
            if not clean_name:
                raise ValidationError("数据源名称不能为空")
            source.name = clean_name
        github_config_changed = False
        if is_github:
            if clear_github_token and github_token is not None and github_token.strip():
                raise UnprocessableEntityError("不能同时提供新令牌与清除令牌")
            if github_repo is not None:
                validated_repo = _github_validation(normalize_github_repo, github_repo)
                if validated_repo != source.github_repo:
                    source.github_repo = validated_repo
                    github_config_changed = True
            if github_branch is not _UNSET and github_branch is not None:
                validated_branch = _github_validation(normalize_github_branch, str(github_branch))
                if validated_branch != (source.github_branch or "main"):
                    source.github_branch = validated_branch
                    github_config_changed = True
            if github_paths is not _UNSET:
                validated_paths = _github_validation(normalize_github_paths, github_paths)
                if list(validated_paths or []) != list(source.github_paths or []):
                    source.github_paths = validated_paths
                    github_config_changed = True
            if github_token is not None and github_token.strip():
                token = _github_validation(validate_github_token, github_token)
                source.github_token_ciphertext = encrypt_github_token(token)
            if clear_github_token:
                source.github_token_ciphertext = None
        notion_config_changed = False
        if is_notion:
            if clear_notion_token and notion_token is not None and notion_token.strip():
                raise UnprocessableEntityError("不能同时提供新令牌与清除令牌")
            if notion_page_ids is not None:
                validated_ids = _notion_validation(normalize_notion_page_ids, notion_page_ids)
                if validated_ids != list(source.notion_page_ids or []):
                    source.notion_page_ids = validated_ids
                    notion_config_changed = True
            if notion_token is not None and notion_token.strip():
                # 令牌轮换不改变页面内容：不强制重抓（计划口径）；发现期间
                # 轮换由 _reconcile_notion_items 的指纹复检判定 source_changed。
                token = _notion_validation(validate_notion_token, notion_token)
                source.notion_token_ciphertext = encrypt_notion_token(token)
            if clear_notion_token:
                source.notion_token_ciphertext = None
        s3_config_changed = False
        if is_s3:
            access_provided = bool(s3_access_key and s3_access_key.strip())
            secret_provided = bool(s3_secret_key and s3_secret_key.strip())
            if clear_s3_credentials and (access_provided or secret_provided):
                raise UnprocessableEntityError("不能同时提供新 S3 凭据与清除凭据")
            if access_provided != secret_provided:
                raise UnprocessableEntityError("S3 access key 与 secret key 必须同时提供")
            if s3_endpoint is not None:
                validated_endpoint = await validate_s3_endpoint_input(s3_endpoint)
                if validated_endpoint != source.s3_endpoint:
                    source.s3_endpoint = validated_endpoint
                    s3_config_changed = True
            if s3_bucket is not None:
                validated_bucket = _s3_validation(normalize_s3_bucket, s3_bucket)
                if validated_bucket != source.s3_bucket:
                    source.s3_bucket = validated_bucket
                    s3_config_changed = True
            if s3_prefix is not _UNSET:
                validated_prefix = _s3_validation(normalize_s3_prefix, s3_prefix)
                if validated_prefix != (source.s3_prefix or None):
                    source.s3_prefix = validated_prefix
                    s3_config_changed = True
            if s3_region is not _UNSET:
                validated_region = _s3_validation(normalize_s3_region, s3_region)
                if validated_region != (source.s3_region or None):
                    # 区域只影响请求签名/路由，不改变对象内容：不强制重抓。
                    source.s3_region = validated_region
            if access_provided and secret_provided:
                access_key = _s3_validation(validate_s3_access_key, s3_access_key)
                secret_key = _s3_validation(validate_s3_secret_key, s3_secret_key)
                # 凭据轮换：明文只在本函数栈内存在，落库前立即加密。
                source.s3_access_key_ciphertext, source.s3_secret_key_ciphertext = (
                    encrypt_s3_credentials(access_key, secret_key)
                )
                s3_config_changed = True
            if clear_s3_credentials:
                source.s3_access_key_ciphertext = None
                source.s3_secret_key_ciphertext = None
                s3_config_changed = True
        deleted_item_ids: set[int] = set()
        if urls is not None and not is_sitemap and not is_github and not is_notion and not is_s3:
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
        if github_config_changed:
            # repo/branch/paths 变化后旧展示 URL 与 blob sha 游标全部失效：
            # 清空 document_id/etag/content_sha256 强制重新抓取；旧路径由下一次
            # 成功发现的裁剪逻辑标记 not_in_github（保留已生成文档）。
            for item in source.items:
                item.document_id = None
                item.etag = None
                item.last_modified = None
                item.content_sha256 = None
                item.status = ITEM_ACTIVE
                item.error = None
                item.retry_count = 0
        if notion_config_changed:
            # 根页面集合变化后，旧 last_edited_time 游标可能属于不再可达的页面；
            # 清空 document_id/etag/content_sha256 强制下一次发现后重抓。旧页面由
            # 下一次成功发现的裁剪逻辑标记 not_in_notion（保留已生成文档）。
            for item in source.items:
                item.document_id = None
                item.etag = None
                item.last_modified = None
                item.content_sha256 = None
                item.status = ITEM_ACTIVE
                item.error = None
                item.retry_count = 0
        if s3_config_changed:
            # endpoint/bucket/prefix/凭据变更后旧 ETag 游标与已生成文档可能属于
            # 另一套对象空间：清空游标强制下一次发现成功后重新下载/建文档。旧对象
            # 由下一次成功发现的裁剪逻辑标记 not_in_s3（保留已生成文档）。
            for item in source.items:
                item.document_id = None
                item.etag = None
                item.last_modified = None
                item.content_sha256 = None
                item.status = ITEM_ACTIVE
                item.error = None
                item.retry_count = 0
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
                item.retry_count = 0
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
        """run-now：原子 claim 后把同步交给后台任务；锁被占用返回 409。"""
        source = await self.get_source(db, org_id, source_id)
        if not source.enabled:
            raise ConflictError("数据源已暂停，请先恢复后再手动同步")
        if source.id in _active_sources:
            raise ConflictError(
                "该数据源正在同步，请稍后再试",
                error_code="CONNECTOR_SYNC_IN_PROGRESS",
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
            raise ConflictError("创建者已停用，不能同步该数据源")
        now = utcnow()
        token = uuid.uuid4().hex
        result = await db.execute(
            _claim_statement(
                source.id,
                token=token,
                now=now,
                until=now + timedelta(seconds=_lock_ttl_seconds()),
            )
        )
        if result.rowcount != 1:
            # 跨进程/跨请求已有同步持有未过期锁。
            await db.rollback()
            raise ConflictError(
                "该数据源正在同步，请稍后再试",
                error_code="CONNECTOR_SYNC_IN_PROGRESS",
            )
        await db.commit()
        # 只有 commit 成功后才登记 token：commit 失败时不得把“未持有的锁”
        # 留给同进程后续 sync_source 直接消费。
        _claimed_lock_tokens[source.id] = token
        try:
            # 默认 trigger=manual（run-now 入口）；签名保持向后兼容，
            # 既有只接受 status_already_running 的调用方/测试不需要改。
            self.start_background_sync(
                source.id,
                status_already_running=True,
            )
        except Exception:
            # 任务未能创建（如事件循环已关闭）：立即归还锁，避免白占 TTL。
            _claimed_lock_tokens.pop(source.id, None)
            await self._release_lock_quietly(source.id, token)
            raise
        return source

    async def retry_failed_items(
        self,
        db: AsyncSession,
        org_id: int,
        source_id: str,
        actor_id: int,
        limit: int = MAX_RETRY_FAILED_ITEMS,
    ) -> int:
        """批次三十八：把该源 ``status=error`` 的 item 批量重置为 ``active``。

        语义：

        - 组织隔离：先走 ``get_source``，不存在/跨组织统一 404，不泄露存在性；
        - 只改 ``status/retry_count/error``：active 与 not_found 条目不动，
          ``document_id``、ETag、Last-Modified、``content_sha256`` 等增量游标
          全部保留——下一轮同步仍按既有游标增量抓取，不会强制全量重下；
        - 单条 UPDATE：先按 id 取至多 ``min(limit, 500)`` 个 error 条目，再用
          一条 ``UPDATE ... WHERE id IN (...) AND status=error`` 重置；UPDATE
          再次校验 status，避免覆盖并发中已被同步改写的行；
        - 返回**实际重置行数**；0 个失败项时安全 no-op（不写审计、不提交空事务）；
        - 提交后审计一次 ``connector_failed_items_retry``，detail 只含组织、
          数据源 id 与重置数量，不含 URL、错误文本或正文。

        排队不在此方法内：API 层重置成功后复用 ``queue_manual_sync``；排队
        冲突不会撤销已提交的重置（由响应 ``queued=false`` 如实表达）。
        """
        await self.get_source(db, org_id, source_id)
        effective_limit = max(1, min(int(limit), MAX_RETRY_FAILED_ITEMS))
        item_ids = list(
            (
                await db.execute(
                    select(KnowledgeSourceItem.id)
                    .where(
                        KnowledgeSourceItem.source_id == source_id,
                        KnowledgeSourceItem.status == ITEM_ERROR,
                    )
                    .order_by(KnowledgeSourceItem.id)
                    .limit(effective_limit)
                )
            ).scalars()
        )
        if not item_ids:
            # 0 个失败项：安全 no-op（不写审计、不做空写入）。
            return 0
        result = await db.execute(
            update(KnowledgeSourceItem)
            .where(
                KnowledgeSourceItem.id.in_(item_ids),
                KnowledgeSourceItem.source_id == source_id,
                KnowledgeSourceItem.status == ITEM_ERROR,
            )
            .values(
                status=ITEM_ACTIVE,
                retry_count=0,
                error=None,
                updated_at=func.now(),
            )
            .execution_options(synchronize_session=False)
        )
        reset_count = int(result.rowcount or 0)
        await db.commit()
        if reset_count:
            await audit_service.log_activity(
                user_id=actor_id,
                action="connector_failed_items_retry",
                target_type="knowledge_source",
                target_id=source_id,
                detail=f"重试数据源失败项: 组织 {org_id}，重置 {reset_count} 项",
            )
        return reset_count

    def start_background_sync(
        self,
        source_id: str,
        *,
        status_already_running: bool = False,
        trigger: str = RUN_TRIGGER_MANUAL,
    ) -> None:
        coro = self.sync_source(
            source_id,
            advance_schedule=False,
            status_already_running=status_already_running,
            trigger=trigger,
        )
        try:
            task = asyncio.create_task(coro)
        except Exception:
            coro.close()
            raise
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

    # ── 同步运行历史（批次二十四）────────────────────────────────────
    #
    # 运行记录是旁路可观测性：始终开自己的短事务、吞掉自身所有异常。任何
    # 记录失败都只写日志，绝不影响同步本身的状态、计数或返回值。

    async def _record_run_start(
        self,
        source_id: str,
        *,
        trigger: str,
        started: datetime | None = None,
    ) -> int | None:
        """``_start_sync_run`` 的哨兵包装：连助手自身的意外异常也不外泄。"""
        try:
            return await self._start_sync_run(source_id, trigger=trigger, started=started)
        except Exception:
            logger.exception("[CONNECTOR] 运行记录开始写入异常 source=%s", source_id)
            return None

    async def _record_run_finish(
        self,
        source_id: str,
        run_id: int | None,
        *,
        outcome: SyncOutcome | None = None,
        error_code: str | None = None,
    ) -> None:
        """``_finish_sync_run`` 的哨兵包装：记录失败不得掩盖同步的原始结果/异常。"""
        try:
            await self._finish_sync_run(source_id, run_id, outcome=outcome, error_code=error_code)
        except Exception:
            logger.exception("[CONNECTOR] 运行记录结束写入异常 source=%s", source_id)

    async def _start_sync_run(
        self,
        source_id: str,
        *,
        trigger: str,
        started: datetime | None = None,
    ) -> int | None:
        """锁已持有后写一条 running 运行记录，返回行 id（失败返回 None）。

        同一事务内先把该源遗留的 running 行收尾为 failed/interrupted（进程
        崩溃或被新持有者抢占后的诚实记录），再插入本轮 running 行。
        """
        try:
            async with AsyncSessionLocal() as db:
                source = await db.get(KnowledgeSource, source_id)
                if source is None:
                    # 锁对应 source 已被删除：由同步核心按 not_found 处理。
                    return None
                now = started or utcnow()
                await db.execute(
                    update(KnowledgeSourceSyncRun)
                    .where(
                        KnowledgeSourceSyncRun.source_id == source_id,
                        KnowledgeSourceSyncRun.status == RUN_RUNNING,
                    )
                    .values(
                        status=RUN_FAILED,
                        error_code=RUN_ERROR_INTERRUPTED,
                        finished_at=now,
                    )
                    .execution_options(synchronize_session=False)
                )
                run = KnowledgeSourceSyncRun(
                    source_id=source_id,
                    organization_id=source.organization_id,
                    trigger=_normalize_run_trigger(trigger),
                    status=RUN_RUNNING,
                    started_at=now,
                )
                db.add(run)
                await db.flush()
                run_id = int(run.id)
                await db.commit()
            # 开始即清理一次：崩溃循环只写 running 行、从不收尾时，历史也不能
            # 无限增长（每次 start 都插入一行）。终态收尾后还会再清理一次。
            await self._prune_sync_runs(source_id, keep_run_id=run_id)
            return run_id
        except Exception:
            logger.exception("[CONNECTOR] 写同步运行记录失败（开始） source=%s", source_id)
            return None

    async def _finish_sync_run(
        self,
        source_id: str,
        run_id: int | None,
        *,
        outcome: SyncOutcome | None = None,
        error_code: str | None = None,
        finished: datetime | None = None,
    ) -> None:
        """把运行记录写成终态（失败静默），随后按保留策略清理旧行。

        - 正常返回：status/计数映射自 ``SyncOutcome``；
        - 未预期异常：调用方传 ``outcome=None``，记 failed + 稳定错误码；
        - ``WHERE status='running'``：已被新持有者标为 interrupted/收尾的行
          不会被本轮（失锁的旧运行）覆盖。
        - 只有真正把 running 行收尾为 failed 的那一次（rowcount==1）才旁路
          触发失败告警；告警异常只记日志，绝不改变运行记录/同步结果。
        """
        terminal_failed = False
        alert_error_code: str | None = None
        alert_error_summary: str | None = None
        try:
            values: dict[str, object] = {
                "finished_at": finished or utcnow(),
            }
            if outcome is None:
                values["status"] = RUN_FAILED
                values["error_code"] = (error_code or "sync_exception")[:64]
                values["error_summary"] = None
            else:
                values["status"] = outcome.status if outcome.status in RUN_STATUSES else RUN_FAILED
                values["ok"] = int(outcome.ok)
                values["unchanged"] = int(outcome.unchanged)
                values["failed"] = int(outcome.failed)
                values["pruned"] = int(outcome.pruned)
                code = outcome.errors[0] if outcome.errors else outcome.skipped_reason
                values["error_code"] = str(code)[:64] if code else None
                values["error_summary"] = _bounded_error_summary(outcome.errors)
            async with AsyncSessionLocal() as db:
                result = await db.execute(
                    update(KnowledgeSourceSyncRun)
                    .where(
                        KnowledgeSourceSyncRun.id == run_id,
                        KnowledgeSourceSyncRun.status == RUN_RUNNING,
                    )
                    .values(**values)
                    .execution_options(synchronize_session=False)
                )
                await db.commit()
            # 重复 finalize（行已非 running）rowcount=0：不告警，天然去重。
            terminal_failed = result.rowcount == 1 and values.get("status") == RUN_FAILED
            if terminal_failed:
                raw_code = values.get("error_code")
                raw_summary = values.get("error_summary")
                alert_error_code = str(raw_code) if raw_code else None
                alert_error_summary = str(raw_summary) if raw_summary else None
        except Exception:
            logger.exception("[CONNECTOR] 写同步运行记录失败（结束） source=%s", source_id)
            return
        await self._prune_sync_runs(source_id, keep_run_id=run_id)
        if terminal_failed:
            # 告警是旁路事务：任何失败只记日志，绝不改变同步结果/运行记录。
            try:
                await notify_sync_failure(
                    source_id,
                    error_code=alert_error_code,
                    error_summary=alert_error_summary,
                    session_factory=AsyncSessionLocal,
                )
            except Exception:
                logger.exception("[CONNECTOR] 同步失败告警异常 source=%s", source_id)
            # 批次四十：出站 webhook 是**独立通知通道**——告警之后入队，即使
            # 站内告警因无收件人/冷却被去重也照常投递；告警异常不阻断入队，
            # 入队异常只记日志，绝不影响告警/同步结果。只写 DB，不联网。
            try:
                await enqueue_connector_sync_failure(
                    source_id,
                    run_id=run_id,
                    error_code=alert_error_code,
                    session_factory=AsyncSessionLocal,
                )
            except Exception:
                logger.exception(
                    "[CONNECTOR] 出站 webhook 入队异常 source=%s（不影响告警/同步）",
                    source_id,
                )

    async def _prune_sync_runs(self, source_id: str, *, keep_run_id: int | None) -> None:
        """只保留该源最近 N 条运行记录（按 id 列表删除，SQLite/MySQL 通用）。

        先按 ``started_at DESC, id DESC`` 取该源全部行 id，再切片出第 N 条之后
        的最旧 id；删除时排除本轮刚收尾的行。任何失败只记日志。
        """
        try:
            retention = _run_retention()
            async with AsyncSessionLocal() as db:
                ids = list(
                    (
                        await db.execute(
                            select(KnowledgeSourceSyncRun.id)
                            .where(KnowledgeSourceSyncRun.source_id == source_id)
                            .order_by(
                                KnowledgeSourceSyncRun.started_at.desc(),
                                KnowledgeSourceSyncRun.id.desc(),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                stale_ids = [
                    int(run_id)
                    for run_id in ids[retention:]
                    if keep_run_id is None or int(run_id) != int(keep_run_id)
                ]
                if not stale_ids:
                    return
                await db.execute(
                    delete(KnowledgeSourceSyncRun).where(KnowledgeSourceSyncRun.id.in_(stale_ids))
                )
                await db.commit()
        except Exception:
            logger.exception("[CONNECTOR] 清理同步运行记录失败 source=%s", source_id)

    # ── 同步核心 ─────────────────────────────────────────────────────

    async def sync_source(
        self,
        source_id: str,
        *,
        fetcher: ConnectorFetcher | None = None,
        sitemap_fetcher: RawFetcher | None = None,
        github_client: GithubClient | None = None,
        notion_client: NotionClient | None = None,
        s3_client: S3ConnectorClient | None = None,
        uploader: Uploader | None = None,
        processor: Processor | None = None,
        now: datetime | None = None,
        advance_schedule: bool = True,
        status_already_running: bool = False,
        lock_token: str | None = None,
        trigger: str = RUN_TRIGGER_SCHEDULED,
    ) -> SyncOutcome:
        token = lock_token or _claimed_lock_tokens.pop(source_id, None)
        if source_id in _active_sources:
            # 进程内已有同步；若刚拿到新 claim（旧锁过期），立刻归还，避免白占 TTL。
            if token is not None:
                await self._release_lock_quietly(source_id, token)
            return SyncOutcome(
                source_id=source_id,
                status="skipped",
                skipped_reason="in_progress",
            )
        if token is None:
            token = await claim_source(
                source_id,
                now=as_naive_utc(now) if now is not None else None,
            )
            if token is None:
                return SyncOutcome(
                    source_id=source_id,
                    status="skipped",
                    skipped_reason="locked",
                )
        _active_sources.add(source_id)
        run_id: int | None = None
        try:
            # 锁已成功持有才记运行历史；claim 之前/失败就返回的路径不产生行。
            # 必须在 try 内 await：CancelledError（BaseException）发生在写入
            # 运行记录期间时也要走 finally，避免泄漏 _active_sources 与 DB
            # 同步锁直到 TTL 过期。
            run_id = await self._record_run_start(
                source_id,
                trigger=trigger,
                started=as_naive_utc(now) if now is not None else None,
            )
            outcome = await self._sync_source_locked(
                source_id,
                fetcher=fetcher,
                sitemap_fetcher=sitemap_fetcher,
                github_client=github_client,
                notion_client=notion_client,
                s3_client=s3_client,
                uploader=uploader,
                processor=processor,
                now=now,
                advance_schedule=advance_schedule,
                status_already_running=status_already_running,
                lock_token=token,
            )
        except Exception:
            # 未预期异常不得把 source 永久留在 running（可观测的失败终态）；
            # 只有仍持有锁时才写状态，避免覆盖已重领锁的新一轮同步结果。
            await self._record_run_finish(source_id, run_id, outcome=None)
            await self._mark_source_failed(source_id, token)
            raise
        else:
            await self._record_run_finish(source_id, run_id, outcome=outcome)
            return outcome
        finally:
            _active_sources.discard(source_id)
            await self._release_lock_quietly(source_id, token)

    @staticmethod
    async def _release_lock_quietly(source_id: str, token: str) -> None:
        try:
            await release_source_lock(source_id, token)
        except Exception:
            # 释放失败不改变同步结果；锁会在 TTL 到期后自然失效。
            logger.exception("[CONNECTOR] 释放同步锁失败 source=%s（TTL 到期后可重领）", source_id)

    @staticmethod
    async def _mark_source_failed(source_id: str, token: str) -> None:
        try:
            async with AsyncSessionLocal() as db:
                await db.execute(
                    update(KnowledgeSource)
                    .where(
                        KnowledgeSource.id == source_id,
                        KnowledgeSource.sync_lock_token == token,
                    )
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
        sitemap_fetcher: RawFetcher | None,
        github_client: GithubClient | None,
        notion_client: NotionClient | None,
        s3_client: S3ConnectorClient | None,
        uploader: Uploader | None,
        processor: Processor | None,
        now: datetime | None,
        advance_schedule: bool,
        status_already_running: bool,
        lock_token: str,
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
            if source.sync_lock_token != lock_token:
                # 租约已过期且被其它进程重领：本轮的快照/结果全部作废。
                return SyncOutcome(
                    source_id=source_id, status="skipped", skipped_reason="lock_lost"
                )
            if not source.enabled:
                source.last_status = SOURCE_FAILED
                source.last_error = "数据源已暂停，本次同步跳过"
                await db.commit()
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
                source_type=source.source_type or SOURCE_TYPE_URL,
                sitemap_url=source.sitemap_url,
                github_repo=source.github_repo,
                github_branch=source.github_branch,
                github_paths=list(source.github_paths or []) or None,
                github_token_ciphertext=source.github_token_ciphertext,
                github_token_fingerprint=github_token_fingerprint(source.github_token_ciphertext),
                notion_page_ids=list(source.notion_page_ids or []) or None,
                notion_token_ciphertext=source.notion_token_ciphertext,
                notion_token_fingerprint=notion_token_fingerprint(source.notion_token_ciphertext),
                s3_endpoint=source.s3_endpoint,
                s3_bucket=source.s3_bucket,
                s3_prefix=source.s3_prefix,
                s3_region=source.s3_region,
                s3_access_key_ciphertext=source.s3_access_key_ciphertext,
                s3_secret_key_ciphertext=source.s3_secret_key_ciphertext,
                s3_credentials_fingerprint=s3_credentials_fingerprint(
                    source.s3_access_key_ciphertext, source.s3_secret_key_ciphertext
                ),
            )
            if not status_already_running:
                source.last_status = SOURCE_RUNNING
                source.last_error = None
            await db.commit()
        # 连接已归还：下面的 DNS/网络/抽取/对象上传期间不持有 DB 会话。

        # 阶段 1.5：sitemap 源发现与对账（发现/解析期间同样不持有 DB 会话）。
        # 只有**完全成功**的发现才会插入/裁剪 item；任何失败都不动 item。
        effective_snapshots = snapshots
        pruned = 0
        if source_snapshot.source_type == SOURCE_TYPE_SITEMAP:
            raw_fetcher = sitemap_fetcher or build_default_sitemap_fetcher()
            try:
                discovery = await discover_sitemap(
                    source_snapshot.sitemap_url or "", fetcher=raw_fetcher
                )
            except ConnectorFetchError as exc:
                return await self._finish_sitemap_discovery_failure(
                    source_id,
                    lock_token,
                    started=started,
                    advance_schedule=advance_schedule,
                    creator_id=creator_id,
                    error_code=exc.code,
                    error_text=exc.message,
                )
            except Exception as exc:  # 未预期异常同样按发现失败处理（不裁剪）
                logger.warning(
                    "[CONNECTOR] sitemap 发现异常 source=%s: %s",
                    source_id,
                    type(exc).__name__,
                )
                return await self._finish_sitemap_discovery_failure(
                    source_id,
                    lock_token,
                    started=started,
                    advance_schedule=advance_schedule,
                    creator_id=creator_id,
                    error_code="sitemap_error",
                    error_text="sitemap 发现异常中止",
                )
            reconcile = await self._reconcile_sitemap_items(
                source_id,
                lock_token,
                discovery.urls,
                expected_sitemap_url=source_snapshot.sitemap_url,
            )
            if reconcile.skipped_reason is not None:
                return SyncOutcome(
                    source_id=source_id,
                    status="skipped",
                    skipped_reason=reconcile.skipped_reason,
                )
            if reconcile.error_code is not None:
                return await self._finish_sitemap_discovery_failure(
                    source_id,
                    lock_token,
                    started=started,
                    advance_schedule=advance_schedule,
                    creator_id=creator_id,
                    error_code=reconcile.error_code,
                    error_text="sitemap 对账冲突（并发更新），本轮未应用",
                )
            effective_snapshots = reconcile.snapshots
            pruned = reconcile.pruned

        # 阶段 1.5（github）：仓库发现与对账。与 sitemap 同口径——只有完全成功
        # 的发现才会插入/裁剪 item；任何失败都不动 item（不静默截断）。
        if source_snapshot.source_type == SOURCE_TYPE_GITHUB:
            client = github_client
            if client is None:
                token: str | None = None
                if source_snapshot.github_token_ciphertext:
                    try:
                        token = decrypt_github_token(source_snapshot.github_token_ciphertext)
                    except ConnectorFetchError as exc:
                        return await self._finish_github_discovery_failure(
                            source_id,
                            lock_token,
                            started=started,
                            advance_schedule=advance_schedule,
                            creator_id=creator_id,
                            error_code=exc.code,
                            error_text=exc.message,
                        )
                client = build_default_github_client(token=token)
            try:
                files = await client.list_docs(
                    source_snapshot.github_repo or "",
                    source_snapshot.github_branch or "main",
                    source_snapshot.github_paths,
                )
            except ConnectorFetchError as exc:
                return await self._finish_github_discovery_failure(
                    source_id,
                    lock_token,
                    started=started,
                    advance_schedule=advance_schedule,
                    creator_id=creator_id,
                    error_code=exc.code,
                    error_text=exc.message,
                )
            except Exception as exc:  # 未预期异常同样按发现失败处理（不裁剪）
                logger.warning(
                    "[CONNECTOR] GitHub 发现异常 source=%s: %s",
                    source_id,
                    type(exc).__name__,
                )
                return await self._finish_github_discovery_failure(
                    source_id,
                    lock_token,
                    started=started,
                    advance_schedule=advance_schedule,
                    creator_id=creator_id,
                    error_code="github_error",
                    error_text="GitHub 发现异常中止",
                )
            reconcile = await self._reconcile_github_items(
                source_id,
                lock_token,
                files,
                expected_repo=source_snapshot.github_repo or "",
                expected_branch=source_snapshot.github_branch or "main",
                expected_paths=list(source_snapshot.github_paths or []),
                expected_token_fingerprint=source_snapshot.github_token_fingerprint,
            )
            if reconcile.skipped_reason is not None:
                return SyncOutcome(
                    source_id=source_id,
                    status="skipped",
                    skipped_reason=reconcile.skipped_reason,
                )
            if reconcile.error_code is not None:
                return await self._finish_github_discovery_failure(
                    source_id,
                    lock_token,
                    started=started,
                    advance_schedule=advance_schedule,
                    creator_id=creator_id,
                    error_code=reconcile.error_code,
                    error_text="GitHub 对账冲突（并发更新），本轮未应用",
                )
            effective_snapshots = reconcile.snapshots
            pruned = reconcile.pruned

        # 阶段 1.5（notion）：页面发现与对账。与 sitemap/github 同口径——只有
        # 完全成功的发现才会插入/裁剪 item；任何失败都不动 item（不静默截断）。
        if source_snapshot.source_type == SOURCE_TYPE_NOTION:
            client = notion_client
            if client is None:
                token: str | None = None
                if source_snapshot.notion_token_ciphertext:
                    try:
                        token = decrypt_notion_token(source_snapshot.notion_token_ciphertext)
                    except ConnectorFetchError as exc:
                        return await self._finish_notion_discovery_failure(
                            source_id,
                            lock_token,
                            started=started,
                            advance_schedule=advance_schedule,
                            creator_id=creator_id,
                            error_code=exc.code,
                            error_text=exc.message,
                        )
                if not token:
                    return await self._finish_notion_discovery_failure(
                        source_id,
                        lock_token,
                        started=started,
                        advance_schedule=advance_schedule,
                        creator_id=creator_id,
                        error_code="notion_token_error",
                        error_text="Notion integration token 缺失",
                    )
                client = build_default_notion_client(token=token)
            # BFS 发现最多约 2×MAX_PAGES 次 API 请求，可能超过一次租约：发现前
            # 与发现成功后各续租一次；续租失败（锁被其它进程重领）立即中止，
            # 不得用旧轮次结果落库。
            try:
                if not await renew_source_lock(
                    source_id, lock_token, ttl_seconds=_lock_ttl_seconds()
                ):
                    return SyncOutcome(
                        source_id=source_id, status="skipped", skipped_reason="lock_lost"
                    )
                pages = await discover_notion_pages(
                    client, list(source_snapshot.notion_page_ids or [])
                )
                if not await renew_source_lock(
                    source_id, lock_token, ttl_seconds=_lock_ttl_seconds()
                ):
                    return SyncOutcome(
                        source_id=source_id, status="skipped", skipped_reason="lock_lost"
                    )
            except ConnectorFetchError as exc:
                return await self._finish_notion_discovery_failure(
                    source_id,
                    lock_token,
                    started=started,
                    advance_schedule=advance_schedule,
                    creator_id=creator_id,
                    error_code=exc.code,
                    error_text=exc.message,
                )
            except Exception as exc:  # 未预期异常同样按发现失败处理（不裁剪）
                logger.warning(
                    "[CONNECTOR] Notion 发现异常 source=%s: %s",
                    source_id,
                    type(exc).__name__,
                )
                return await self._finish_notion_discovery_failure(
                    source_id,
                    lock_token,
                    started=started,
                    advance_schedule=advance_schedule,
                    creator_id=creator_id,
                    error_code="notion_error",
                    error_text="Notion 发现异常中止",
                )
            reconcile = await self._reconcile_notion_items(
                source_id,
                lock_token,
                pages,
                expected_page_ids=list(source_snapshot.notion_page_ids or []),
                expected_token_fingerprint=source_snapshot.notion_token_fingerprint,
            )
            if reconcile.skipped_reason is not None:
                return SyncOutcome(
                    source_id=source_id,
                    status="skipped",
                    skipped_reason=reconcile.skipped_reason,
                )
            if reconcile.error_code is not None:
                return await self._finish_notion_discovery_failure(
                    source_id,
                    lock_token,
                    started=started,
                    advance_schedule=advance_schedule,
                    creator_id=creator_id,
                    error_code=reconcile.error_code,
                    error_text="Notion 对账冲突（并发更新），本轮未应用",
                )
            effective_snapshots = reconcile.snapshots
            pruned = reconcile.pruned

        # 阶段 1.5（s3）：bucket/prefix 对象发现与对账。与 sitemap/github/notion
        # 同口径——只有完全成功的发现才会插入/裁剪 item；任何失败都不动 item
        # （不静默截断、不因一次网络失败把既有对象标记下线）。
        s3_access_key: str | None = None
        s3_secret_key: str | None = None
        if source_snapshot.source_type == SOURCE_TYPE_S3:
            client = s3_client or build_default_s3_client()
            # 凭据必填：即使测试注入了客户端也先解密（缺失/密钥变更 →
            # s3_credentials_error 发现失败，不插入/不裁剪）。
            try:
                s3_access_key, s3_secret_key = decrypt_s3_credentials(
                    source_snapshot.s3_access_key_ciphertext,
                    source_snapshot.s3_secret_key_ciphertext,
                )
            except ConnectorFetchError as exc:
                return await self._finish_s3_discovery_failure(
                    source_id,
                    lock_token,
                    started=started,
                    advance_schedule=advance_schedule,
                    creator_id=creator_id,
                    error_code=exc.code,
                    error_text=exc.message,
                )
            # ListObjectsV2 分页在超大 bucket 上可能超过一次租约：发现前与发现
            # 成功后各续租一次；续租失败（锁被其它进程重领）立即中止，不得用
            # 旧轮次结果落库。
            try:
                if not await renew_source_lock(
                    source_id, lock_token, ttl_seconds=_lock_ttl_seconds()
                ):
                    return SyncOutcome(
                        source_id=source_id, status="skipped", skipped_reason="lock_lost"
                    )
                objects = await client.list_objects(
                    source_snapshot.s3_endpoint or "",
                    source_snapshot.s3_bucket or "",
                    source_snapshot.s3_prefix,
                    access_key=s3_access_key,
                    secret_key=s3_secret_key,
                    region=source_snapshot.s3_region,
                )
                if not await renew_source_lock(
                    source_id, lock_token, ttl_seconds=_lock_ttl_seconds()
                ):
                    return SyncOutcome(
                        source_id=source_id, status="skipped", skipped_reason="lock_lost"
                    )
            except ConnectorFetchError as exc:
                return await self._finish_s3_discovery_failure(
                    source_id,
                    lock_token,
                    started=started,
                    advance_schedule=advance_schedule,
                    creator_id=creator_id,
                    error_code=exc.code,
                    error_text=exc.message,
                )
            except Exception as exc:  # 未预期异常同样按发现失败处理（不裁剪）
                logger.warning(
                    "[CONNECTOR] S3 发现异常 source=%s: %s",
                    source_id,
                    type(exc).__name__,
                )
                return await self._finish_s3_discovery_failure(
                    source_id,
                    lock_token,
                    started=started,
                    advance_schedule=advance_schedule,
                    creator_id=creator_id,
                    error_code="s3_error",
                    error_text="S3 发现异常中止",
                )
            reconcile = await self._reconcile_s3_items(
                source_id,
                lock_token,
                objects,
                expected_endpoint=source_snapshot.s3_endpoint,
                expected_bucket=source_snapshot.s3_bucket,
                expected_prefix=source_snapshot.s3_prefix,
                expected_credentials_fingerprint=source_snapshot.s3_credentials_fingerprint,
            )
            if reconcile.skipped_reason is not None:
                return SyncOutcome(
                    source_id=source_id,
                    status="skipped",
                    skipped_reason=reconcile.skipped_reason,
                )
            if reconcile.error_code is not None:
                return await self._finish_s3_discovery_failure(
                    source_id,
                    lock_token,
                    started=started,
                    advance_schedule=advance_schedule,
                    creator_id=creator_id,
                    error_code=reconcile.error_code,
                    error_text="S3 对账冲突（并发更新），本轮未应用",
                )
            effective_snapshots = reconcile.snapshots
            pruned = reconcile.pruned

        # 阶段 2：逐 URL 抓取与预处理（无 DB 会话）；按 TTL/3 续租避免长跑丢锁。
        outcomes: dict[int, _ItemOutcome] = {}
        ttl_seconds = _lock_ttl_seconds()
        renew_every_seconds = max(1.0, ttl_seconds / 3)
        last_renewed_at = as_naive_utc(started) or utcnow()
        for snapshot in effective_snapshots:
            if (utcnow() - last_renewed_at).total_seconds() >= renew_every_seconds:
                renewed = await renew_source_lock(source_id, lock_token, ttl_seconds=ttl_seconds)
                if not renewed:
                    # 锁已被其它进程重领：停止抓取，阶段 3 也不得落库。
                    return SyncOutcome(
                        source_id=source_id, status="skipped", skipped_reason="lock_lost"
                    )
                last_renewed_at = utcnow()
            if source_snapshot.source_type == SOURCE_TYPE_S3:
                outcomes[snapshot.id] = await self._process_s3_item(
                    source_snapshot,
                    snapshot,
                    client,
                    upload,
                    access_key=s3_access_key or "",
                    secret_key=s3_secret_key or "",
                )
                continue
            if source_snapshot.source_type == SOURCE_TYPE_NOTION:
                outcomes[snapshot.id] = await self._process_notion_item(
                    source_snapshot, snapshot, client, upload
                )
                continue
            if source_snapshot.source_type == SOURCE_TYPE_GITHUB:
                outcomes[snapshot.id] = await self._process_github_item(
                    source_snapshot, snapshot, client, upload
                )
                continue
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
            # 行锁包住“校验 token → 落库 → 提交”，防止校验后租约被重领：
            # 锁丢失时本轮结果一律不写（由新持有者负责）。
            source = (
                await db.execute(
                    select(KnowledgeSource).where(KnowledgeSource.id == source_id).with_for_update()
                )
            ).scalar_one_or_none()
            if source is None:
                return SyncOutcome(
                    source_id=source_id, status="skipped", skipped_reason="not_found"
                )
            if source.sync_lock_token != lock_token:
                return SyncOutcome(
                    source_id=source_id, status="skipped", skipped_reason="lock_lost"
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

            if (source.source_type or SOURCE_TYPE_URL) == SOURCE_TYPE_S3 and (
                source.s3_endpoint != source_snapshot.s3_endpoint
                or source.s3_bucket != source_snapshot.s3_bucket
                or (source.s3_prefix or None) != (source_snapshot.s3_prefix or None)
                or s3_credentials_fingerprint(
                    source.s3_access_key_ciphertext,
                    source.s3_secret_key_ciphertext,
                )
                != source_snapshot.s3_credentials_fingerprint
            ):
                # 阶段 2 期间 endpoint/bucket/prefix/凭据被并发修改：本轮的
                # item 游标/文档属于旧配置，不得落库（由新配置的下一轮负责）。
                source.last_status = SOURCE_FAILED
                source.last_error = "数据源在同步期间被修改，本轮未应用"
                await db.commit()
                return SyncOutcome(
                    source_id=source_id, status="skipped", skipped_reason="source_changed"
                )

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
            for snapshot in effective_snapshots:
                item = current_items.get(snapshot.id)
                outcome = outcomes.get(snapshot.id)
                if item is None or outcome is None:
                    # 抓取期间 URL 被移除/替换：旧结果不落到新 item 上。
                    continue
                item.last_fetched_at = started
                if outcome.kind == "error":
                    item.status = outcome.item_status
                    item.error = outcome.error_text
                    # 抓取/抽取/建文档任一失败都累加连续失败次数；成功路径归零。
                    item.retry_count = int(item.retry_count or 0) + 1
                    if outcome.clear_cursor:
                        item.etag = None
                        item.last_modified = None
                    failed += 1
                    errors.append(outcome.error_code or "unknown")
                    continue
                if outcome.kind == "unchanged":
                    item.status = ITEM_ACTIVE
                    item.error = None
                    item.retry_count = 0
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
                item.retry_count = 0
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
            pruned=pruned,
            errors=errors,
        )
        # 审计只记计数/状态，不含 URL/正文。
        await audit_service.log_activity(
            user_id=creator_id,
            action="connector_sync",
            target_type="knowledge_source",
            target_id=source_id,
            detail=(
                f"连接器同步 {outcome_summary.status}: 成功 {ok}（未变化 {unchanged}），"
                f"失败 {failed}，下线 {pruned}"
            ),
        )
        return outcome_summary

    async def _finish_sitemap_discovery_failure(
        self,
        source_id: str,
        lock_token: str,
        *,
        started: datetime,
        advance_schedule: bool,
        creator_id: int,
        error_code: str,
        error_text: str,
    ) -> SyncOutcome:
        return await self._finish_discovery_failure(
            source_id,
            lock_token,
            started=started,
            advance_schedule=advance_schedule,
            creator_id=creator_id,
            error_code=error_code,
            error_text=error_text,
            error_prefix="sitemap_discovery_failed",
            error_label="sitemap",
        )

    async def _finish_github_discovery_failure(
        self,
        source_id: str,
        lock_token: str,
        *,
        started: datetime,
        advance_schedule: bool,
        creator_id: int,
        error_code: str,
        error_text: str,
    ) -> SyncOutcome:
        return await self._finish_discovery_failure(
            source_id,
            lock_token,
            started=started,
            advance_schedule=advance_schedule,
            creator_id=creator_id,
            error_code=error_code,
            error_text=error_text,
            error_prefix="github_discovery_failed",
            error_label="GitHub",
        )

    async def _finish_notion_discovery_failure(
        self,
        source_id: str,
        lock_token: str,
        *,
        started: datetime,
        advance_schedule: bool,
        creator_id: int,
        error_code: str,
        error_text: str,
    ) -> SyncOutcome:
        return await self._finish_discovery_failure(
            source_id,
            lock_token,
            started=started,
            advance_schedule=advance_schedule,
            creator_id=creator_id,
            error_code=error_code,
            error_text=error_text,
            error_prefix="notion_discovery_failed",
            error_label="Notion",
        )

    async def _finish_s3_discovery_failure(
        self,
        source_id: str,
        lock_token: str,
        *,
        started: datetime,
        advance_schedule: bool,
        creator_id: int,
        error_code: str,
        error_text: str,
    ) -> SyncOutcome:
        return await self._finish_discovery_failure(
            source_id,
            lock_token,
            started=started,
            advance_schedule=advance_schedule,
            creator_id=creator_id,
            error_code=error_code,
            error_text=error_text,
            error_prefix="s3_discovery_failed",
            error_label="S3",
        )

    async def _finish_discovery_failure(
        self,
        source_id: str,
        lock_token: str,
        *,
        started: datetime,
        advance_schedule: bool,
        creator_id: int,
        error_code: str,
        error_text: str,
        error_prefix: str,
        error_label: str,
    ) -> SyncOutcome:
        """发现失败：只写 source 的失败终态，绝不插入/裁剪任何 item。"""
        skipped_reason = "discovery_failed"
        async with AsyncSessionLocal() as db:
            source = (
                await db.execute(
                    select(KnowledgeSource).where(KnowledgeSource.id == source_id).with_for_update()
                )
            ).scalar_one_or_none()
            if source is None:
                return SyncOutcome(
                    source_id=source_id, status="skipped", skipped_reason="not_found"
                )
            if source.sync_lock_token != lock_token:
                return SyncOutcome(
                    source_id=source_id, status="skipped", skipped_reason="lock_lost"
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
                source.last_error = "数据源已暂停，本次同步跳过"
                await db.commit()
                return SyncOutcome(source_id=source_id, status="skipped", skipped_reason="disabled")
            finished = utcnow()
            source.last_synced_at = finished
            source.last_status = SOURCE_FAILED
            source.last_error = (f"{error_prefix}: {error_code}: {error_text}")[:2000]
            if advance_schedule:
                source.next_sync_at = finished + timedelta(minutes=source.interval_minutes)
            await db.commit()

        await audit_service.log_activity(
            user_id=creator_id,
            action="connector_sync",
            target_type="knowledge_source",
            target_id=source_id,
            detail=f"连接器同步 failed: {error_label} 发现失败（{error_code}），条目未变更",
        )
        return SyncOutcome(
            source_id=source_id,
            status=SOURCE_FAILED,
            skipped_reason=skipped_reason,
            errors=[error_code],
        )

    async def _reconcile_sitemap_items(
        self,
        source_id: str,
        lock_token: str,
        urls: list[str],
        *,
        expected_sitemap_url: str | None,
    ) -> _ReconcileResult:
        """发现成功后用短事务对账 item。

        - 行锁内重查 ``sync_lock_token``（以及类型/sitemap URL 未被并发改写）；
        - 不在发现集中的条目 → ``not_found`` + ``not_in_sitemap`` + retry_count=0，
          **保留** document_id / etag / last_modified / content_sha256；
        - 新 URL 插入 item；唯一键冲突（并发更新）回滚后整套重试一次。
        """
        for attempt in (1, 2):
            async with AsyncSessionLocal() as db:
                try:
                    source = (
                        await db.execute(
                            select(KnowledgeSource)
                            .where(KnowledgeSource.id == source_id)
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                    if source is None:
                        return _ReconcileResult(skipped_reason="not_found")
                    if source.sync_lock_token != lock_token:
                        return _ReconcileResult(skipped_reason="lock_lost")
                    if not source.enabled:
                        source.last_status = SOURCE_FAILED
                        source.last_error = "数据源已暂停，本次同步跳过"
                        await db.commit()
                        return _ReconcileResult(skipped_reason="disabled")
                    creator_active = (
                        await db.execute(select(User.is_active).where(User.id == source.created_by))
                    ).scalar_one_or_none()
                    if creator_active is not True:
                        source.enabled = False
                        source.next_sync_at = None
                        source.last_status = SOURCE_FAILED
                        source.last_error = "创建者已停用，自动同步已停止"
                        await db.commit()
                        return _ReconcileResult(skipped_reason="creator_inactive")
                    if (
                        source.source_type or SOURCE_TYPE_URL
                    ) != SOURCE_TYPE_SITEMAP or source.sitemap_url != expected_sitemap_url:
                        # 发现期间入口被并发修改：旧发现集不可用于裁剪。
                        # 必须落一个可观测的失败终态，不能把 source 留在 running。
                        source.last_status = SOURCE_FAILED
                        source.last_error = "数据源在发现期间被修改，本轮未应用"
                        await db.commit()
                        return _ReconcileResult(skipped_reason="source_changed")

                    existing = list(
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
                    by_hash = {item.url_hash: item for item in existing}
                    desired = [(url_hash(url), url) for url in urls]
                    desired_hashes = {digest for digest, _url in desired}

                    pruned = 0
                    for item in existing:
                        if item.url_hash in desired_hashes:
                            continue
                        # 只有「active/error → 不在发现集」才算本轮新下线；
                        # 已因 404 处于 not_found 的条目再被移除不是新增裁剪。
                        if item.status != ITEM_NOT_FOUND:
                            pruned += 1
                        item.status = ITEM_NOT_FOUND
                        item.error = ITEM_ERROR_NOT_IN_SITEMAP
                        item.retry_count = 0
                        # document_id / etag / last_modified / content_sha256 刻意保留：
                        # URL 回归时仍可走增量，文档也不因下线而删除。

                    created: dict[str, KnowledgeSourceItem] = {}
                    for digest, url in desired:
                        if digest in by_hash:
                            continue
                        item = KnowledgeSourceItem(
                            source_id=source_id,
                            normalized_url=url,
                            url_hash=digest,
                            status=ITEM_ACTIVE,
                        )
                        db.add(item)
                        created[digest] = item
                    await db.flush()

                    snapshots = []
                    for digest, url in desired:
                        item = by_hash.get(digest) or created[digest]
                        snapshots.append(
                            _ItemSnapshot(
                                id=item.id,
                                normalized_url=item.normalized_url or url,
                                etag=item.etag,
                                last_modified=item.last_modified,
                                content_sha256=item.content_sha256,
                                document_id=item.document_id,
                                status=item.status,
                            )
                        )
                    await db.commit()
                    return _ReconcileResult(snapshots=snapshots, pruned=pruned)
                except IntegrityError:
                    await db.rollback()
                    if attempt == 1:
                        continue
                    return _ReconcileResult(error_code="sitemap_reconcile_conflict")

        # 循环两轮内必然 return/continue（类型上不可达）；显式兜底满足
        # ruff RET503，语义与次轮冲突一致。
        return _ReconcileResult(error_code="sitemap_reconcile_conflict")

    @staticmethod
    async def _process_github_item(
        source: _SourceSnapshot,
        snapshot: _ItemSnapshot,
        client: GithubClient,
        uploader: Uploader,
    ) -> _ItemOutcome:
        """单个 github item：blob sha 未变则跳过下载，否则走既有建文档链路。"""
        blob_sha = snapshot.github_blob_sha
        path = snapshot.github_path
        if blob_sha and path and snapshot.document_id and snapshot.etag == blob_sha:
            # 增量命中：不下载、不建文档；调用方计入 unchanged。
            return _ItemOutcome(
                "unchanged",
                result=FetchResult(
                    final_url=snapshot.normalized_url,
                    status_code=200,
                    etag=blob_sha,
                    last_modified=None,
                    content_type="text/plain",
                    text=None,
                    title=None,
                    sha256=None,
                ),
            )
        if not path:
            return _ItemOutcome(
                "error", error_code="github_error", error_text="github_error: 缺少文件路径"
            )
        try:
            text = await client.get_file(
                source.github_repo or "", source.github_branch or "main", path
            )
        except ConnectorFetchError as exc:
            return _ItemOutcome(
                "error",
                item_status=ITEM_NOT_FOUND if exc.not_found else ITEM_ERROR,
                error_code=exc.code,
                error_text=_error_text(exc),
            )
        except Exception as exc:  # 单文件失败隔离，不影响其它文件
            logger.warning(
                "[CONNECTOR] GitHub 读取异常 item=%s: %s", snapshot.id, type(exc).__name__
            )
            return _ItemOutcome(
                "error",
                error_code="github_error",
                error_text=f"github_error: {type(exc).__name__}",
            )
        result = FetchResult(
            final_url=snapshot.normalized_url,
            status_code=200,
            etag=blob_sha,
            last_modified=None,
            content_type="text/plain",
            text=text,
            title=None,
            sha256=github_content_sha256(text),
        )
        try:
            prepared = await ConnectorService._prepare_document(source, result, uploader)
        except ConnectorFetchError as exc:
            return _ItemOutcome("error", error_code=exc.code, error_text=_error_text(exc))
        except Exception as exc:
            logger.error(
                "[CONNECTOR] GitHub 建文档前置处理失败 item=%s: %s",
                snapshot.id,
                type(exc).__name__,
            )
            return _ItemOutcome(
                "error",
                error_code="document_error",
                error_text=f"document_error: {type(exc).__name__}",
            )
        return _ItemOutcome("changed", result=result, prepared=prepared)

    async def _reconcile_github_items(
        self,
        source_id: str,
        lock_token: str,
        files: list[GithubDocFile],
        *,
        expected_repo: str,
        expected_branch: str,
        expected_paths: list[str],
        expected_token_fingerprint: str | None = None,
    ) -> _ReconcileResult:
        """发现成功后用短事务对账 github item。

        - 行锁内重查 token 与 repo/branch/paths/令牌指纹（发现期间被并发改写 →
          ``source_changed``，本轮不应用）；
        - 新路径插入 item（``etag`` 先记本次 blob sha，``document_id`` 为空，
          阶段 2 仍会下载——增量命中要求 document_id 存在）；
        - 不在发现集中的条目 → ``not_found`` + ``not_in_github``（保留
          document_id/etag/content_sha256，路径回归后可继续增量）；
        - 唯一键冲突（并发更新）回滚后整套重试一次。
        """
        for attempt in (1, 2):
            async with AsyncSessionLocal() as db:
                try:
                    source = (
                        await db.execute(
                            select(KnowledgeSource)
                            .where(KnowledgeSource.id == source_id)
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                    if source is None:
                        return _ReconcileResult(skipped_reason="not_found")
                    if source.sync_lock_token != lock_token:
                        return _ReconcileResult(skipped_reason="lock_lost")
                    if not source.enabled:
                        source.last_status = SOURCE_FAILED
                        source.last_error = "数据源已暂停，本次同步跳过"
                        await db.commit()
                        return _ReconcileResult(skipped_reason="disabled")
                    creator_active = (
                        await db.execute(select(User.is_active).where(User.id == source.created_by))
                    ).scalar_one_or_none()
                    if creator_active is not True:
                        source.enabled = False
                        source.next_sync_at = None
                        source.last_status = SOURCE_FAILED
                        source.last_error = "创建者已停用，自动同步已停止"
                        await db.commit()
                        return _ReconcileResult(skipped_reason="creator_inactive")
                    if (
                        (source.source_type or SOURCE_TYPE_URL) != SOURCE_TYPE_GITHUB
                        or source.github_repo != expected_repo
                        or (source.github_branch or "main") != expected_branch
                        or list(source.github_paths or []) != list(expected_paths)
                        or github_token_fingerprint(source.github_token_ciphertext)
                        != expected_token_fingerprint
                    ):
                        # 发现期间配置被并发修改：旧发现集不可用于裁剪。
                        source.last_status = SOURCE_FAILED
                        source.last_error = "数据源在发现期间被修改，本轮未应用"
                        await db.commit()
                        return _ReconcileResult(skipped_reason="source_changed")

                    existing = list(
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
                    by_hash = {item.url_hash: item for item in existing}
                    desired: list[tuple[str, str, GithubDocFile]] = []
                    for file in files:
                        normalized = github_item_url(expected_repo, expected_branch, file.path)
                        desired.append((url_hash(normalized), normalized, file))
                    desired_hashes = {digest for digest, _url, _file in desired}

                    pruned = 0
                    for item in existing:
                        if item.url_hash in desired_hashes:
                            continue
                        if item.status != ITEM_NOT_FOUND:
                            pruned += 1
                        item.status = ITEM_NOT_FOUND
                        item.error = ITEM_ERROR_NOT_IN_GITHUB
                        item.retry_count = 0
                        # document_id / etag / content_sha256 刻意保留：文件回归时
                        # 仍可走增量，已生成文档也不会因下线而被删除。

                    created: dict[str, KnowledgeSourceItem] = {}
                    for digest, normalized, file in desired:
                        if digest in by_hash:
                            continue
                        item = KnowledgeSourceItem(
                            source_id=source_id,
                            normalized_url=normalized,
                            url_hash=digest,
                            etag=file.blob_sha,
                            status=ITEM_ACTIVE,
                        )
                        db.add(item)
                        created[digest] = item
                    await db.flush()

                    snapshots = []
                    for digest, normalized, file in desired:
                        item = by_hash.get(digest) or created[digest]
                        snapshots.append(
                            _ItemSnapshot(
                                id=item.id,
                                normalized_url=item.normalized_url or normalized,
                                etag=item.etag,
                                last_modified=item.last_modified,
                                content_sha256=item.content_sha256,
                                document_id=item.document_id,
                                status=item.status,
                                github_path=file.path,
                                github_blob_sha=file.blob_sha,
                            )
                        )
                    await db.commit()
                    return _ReconcileResult(snapshots=snapshots, pruned=pruned)
                except IntegrityError:
                    await db.rollback()
                    if attempt == 1:
                        continue
                    return _ReconcileResult(error_code="github_reconcile_conflict")

        # 循环两轮内必然 return/continue（类型上不可达）；显式兜底满足
        # ruff RET503，语义与次轮冲突一致。
        return _ReconcileResult(error_code="github_reconcile_conflict")

    @staticmethod
    async def _process_notion_item(
        source: _SourceSnapshot,
        snapshot: _ItemSnapshot,
        client: NotionClient,
        uploader: Uploader,
    ) -> _ItemOutcome:
        """单个 notion 页面：last_edited_time 未变则跳过下载，否则展平重抓。"""
        page_id = snapshot.notion_page_id
        last_edited_time = snapshot.notion_last_edited_time
        if not page_id or not last_edited_time:
            return _ItemOutcome(
                "error",
                error_code="notion_error",
                error_text="notion_error: 缺少页面游标",
            )
        if snapshot.document_id and snapshot.etag == last_edited_time:
            # 增量命中：不下载、不建文档；调用方计入 unchanged。
            return _ItemOutcome(
                "unchanged",
                result=FetchResult(
                    final_url=snapshot.normalized_url,
                    status_code=200,
                    etag=last_edited_time,
                    last_modified=None,
                    content_type="text/plain",
                    text=None,
                    title=snapshot.notion_title,
                    sha256=None,
                ),
            )
        try:
            text = await client.get_page_text(page_id)
        except ConnectorFetchError as exc:
            return _ItemOutcome(
                "error",
                item_status=ITEM_NOT_FOUND if exc.not_found else ITEM_ERROR,
                error_code=exc.code,
                error_text=_error_text(exc),
            )
        except Exception as exc:  # 单页失败隔离，不影响其它页面
            logger.warning(
                "[CONNECTOR] Notion 读取异常 item=%s: %s", snapshot.id, type(exc).__name__
            )
            return _ItemOutcome(
                "error",
                error_code="notion_error",
                error_text=f"notion_error: {type(exc).__name__}",
            )
        result = FetchResult(
            final_url=snapshot.normalized_url,
            status_code=200,
            etag=last_edited_time,
            last_modified=None,
            content_type="text/plain",
            text=text,
            title=snapshot.notion_title,
            sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        )
        try:
            prepared = await ConnectorService._prepare_document(source, result, uploader)
        except ConnectorFetchError as exc:
            return _ItemOutcome("error", error_code=exc.code, error_text=_error_text(exc))
        except Exception as exc:
            logger.error(
                "[CONNECTOR] Notion 建文档前置处理失败 item=%s: %s",
                snapshot.id,
                type(exc).__name__,
            )
            return _ItemOutcome(
                "error",
                error_code="document_error",
                error_text=f"document_error: {type(exc).__name__}",
            )
        return _ItemOutcome("changed", result=result, prepared=prepared)

    async def _reconcile_notion_items(
        self,
        source_id: str,
        lock_token: str,
        pages: list[NotionPage],
        *,
        expected_page_ids: list[str],
        expected_token_fingerprint: str | None = None,
    ) -> _ReconcileResult:
        """发现成功后用短事务对账 notion item。

        - 行锁内重查页面集合与 token 指纹（发现期间被并发改写 →
          ``source_changed``，本轮不应用）；
        - 新页面插入 item（``etag`` 先记本次 last_edited_time，``document_id``
          为空，阶段 2 仍会下载——增量命中要求 document_id 存在）；
        - 不在发现集中的条目 → ``not_found`` + ``not_in_notion``（保留
          document_id/etag/content_sha256，页面回归后可继续增量）；
        - 唯一键冲突（并发更新）回滚后整套重试一次。
        """
        for attempt in (1, 2):
            async with AsyncSessionLocal() as db:
                try:
                    source = (
                        await db.execute(
                            select(KnowledgeSource)
                            .where(KnowledgeSource.id == source_id)
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                    if source is None:
                        return _ReconcileResult(skipped_reason="not_found")
                    if source.sync_lock_token != lock_token:
                        return _ReconcileResult(skipped_reason="lock_lost")
                    if not source.enabled:
                        source.last_status = SOURCE_FAILED
                        source.last_error = "数据源已暂停，本次同步跳过"
                        await db.commit()
                        return _ReconcileResult(skipped_reason="disabled")
                    creator_active = (
                        await db.execute(select(User.is_active).where(User.id == source.created_by))
                    ).scalar_one_or_none()
                    if creator_active is not True:
                        source.enabled = False
                        source.next_sync_at = None
                        source.last_status = SOURCE_FAILED
                        source.last_error = "创建者已停用，自动同步已停止"
                        await db.commit()
                        return _ReconcileResult(skipped_reason="creator_inactive")
                    if (
                        (source.source_type or SOURCE_TYPE_URL) != SOURCE_TYPE_NOTION
                        or list(source.notion_page_ids or []) != list(expected_page_ids)
                        or notion_token_fingerprint(source.notion_token_ciphertext)
                        != expected_token_fingerprint
                    ):
                        # 发现期间配置/令牌被并发修改：旧发现集不可用于裁剪。
                        source.last_status = SOURCE_FAILED
                        source.last_error = "数据源在发现期间被修改，本轮未应用"
                        await db.commit()
                        return _ReconcileResult(skipped_reason="source_changed")

                    existing = list(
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
                    by_hash = {item.url_hash: item for item in existing}
                    desired: list[tuple[str, str, NotionPage]] = []
                    for page in pages:
                        normalized = notion_item_url(page.page_id)
                        desired.append((url_hash(normalized), normalized, page))
                    desired_hashes = {digest for digest, _url, _page in desired}

                    pruned = 0
                    for item in existing:
                        if item.url_hash in desired_hashes:
                            continue
                        if item.status != ITEM_NOT_FOUND:
                            pruned += 1
                        item.status = ITEM_NOT_FOUND
                        item.error = ITEM_ERROR_NOT_IN_NOTION
                        item.retry_count = 0
                        # document_id / etag / content_sha256 刻意保留：页面回归时
                        # 仍可走增量，已生成文档也不会因下线而被删除。

                    created: dict[str, KnowledgeSourceItem] = {}
                    for digest, normalized, page in desired:
                        if digest in by_hash:
                            continue
                        item = KnowledgeSourceItem(
                            source_id=source_id,
                            normalized_url=normalized,
                            url_hash=digest,
                            etag=page.last_edited_time,
                            status=ITEM_ACTIVE,
                        )
                        db.add(item)
                        created[digest] = item
                    await db.flush()

                    snapshots = []
                    for digest, normalized, page in desired:
                        item = by_hash.get(digest) or created[digest]
                        snapshots.append(
                            _ItemSnapshot(
                                id=item.id,
                                normalized_url=item.normalized_url or normalized,
                                etag=item.etag,
                                last_modified=item.last_modified,
                                content_sha256=item.content_sha256,
                                document_id=item.document_id,
                                status=item.status,
                                notion_page_id=page.page_id,
                                notion_last_edited_time=page.last_edited_time,
                                notion_title=page.title,
                            )
                        )
                    await db.commit()
                    return _ReconcileResult(snapshots=snapshots, pruned=pruned)
                except IntegrityError:
                    await db.rollback()
                    if attempt == 1:
                        continue
                    return _ReconcileResult(error_code="notion_reconcile_conflict")

        # 循环两轮内必然 return/continue（类型上不可达）；显式兜底满足
        # ruff RET503，语义与次轮冲突一致。
        return _ReconcileResult(error_code="notion_reconcile_conflict")

    @staticmethod
    async def _process_s3_item(
        source: _SourceSnapshot,
        snapshot: _ItemSnapshot,
        client: S3ClientProtocol,
        uploader: Uploader,
        *,
        access_key: str,
        secret_key: str,
    ) -> _ItemOutcome:
        """单个 s3 对象：ETag 未变且已有文档则跳过下载。

        按扩展名分派（批次三十四/三十六）：文本对象走既有 html 抽取/UTF-8 解码
        路径；``.pdf``/``.docx``/``.xlsx``/``.pptx`` 使用 ``get_object`` 返回的
        **原始字节**建文档（绝不把二进制当文本解码），Document 类型/MIME 与对象名
        后缀均来自扩展名。
        """
        key = snapshot.s3_key
        current_etag = snapshot.s3_object_etag
        if not key or not current_etag:
            return _ItemOutcome(
                "error",
                error_code="s3_error",
                error_text="s3_error: 缺少对象键或 ETag",
            )
        if snapshot.document_id and snapshot.etag and snapshot.etag == current_etag:
            # 增量命中：不下载、不建文档；调用方计入 unchanged。
            return _ItemOutcome(
                "unchanged",
                result=FetchResult(
                    final_url=snapshot.normalized_url,
                    status_code=200,
                    etag=current_etag,
                    last_modified=None,
                    content_type="text/plain",
                    text=None,
                    title=None,
                    sha256=None,
                ),
            )
        try:
            content = await client.get_object(
                source.s3_endpoint or "",
                source.s3_bucket or "",
                key,
                access_key=access_key,
                secret_key=secret_key,
                region=source.s3_region,
            )
        except ConnectorFetchError as exc:
            return _ItemOutcome(
                "error",
                item_status=ITEM_NOT_FOUND if exc.not_found else ITEM_ERROR,
                error_code=exc.code,
                error_text=_error_text(exc),
            )
        except Exception as exc:  # 单对象失败隔离，不影响其它对象
            logger.warning("[CONNECTOR] S3 读取异常 item=%s: %s", snapshot.id, type(exc).__name__)
            return _ItemOutcome(
                "error",
                error_code="s3_error",
                error_text=f"s3_error: {type(exc).__name__}",
            )
        try:
            if is_s3_binary_key(key):
                raw = content.raw
                if not isinstance(raw, bytes) or not raw:
                    raise ConnectorFetchError("s3_empty_content", "对象内容为空")
                prepared = await ConnectorService._prepare_binary_document(
                    source, key, raw, uploader
                )
                result = FetchResult(
                    final_url=snapshot.normalized_url,
                    status_code=200,
                    etag=current_etag,
                    last_modified=None,
                    content_type=prepared.mime_type,
                    text=None,
                    title=None,
                    sha256=prepared.digest,
                )
            else:
                if content.text is None:
                    raise ConnectorFetchError("s3_decode", "文本对象缺少正文")
                result = FetchResult(
                    final_url=snapshot.normalized_url,
                    status_code=200,
                    etag=current_etag,
                    last_modified=None,
                    content_type="text/plain",
                    text=content.text,
                    title=content.title,
                    sha256=hashlib.sha256(content.text.encode("utf-8")).hexdigest(),
                )
                prepared = await ConnectorService._prepare_document(source, result, uploader)
        except ConnectorFetchError as exc:
            return _ItemOutcome(
                "error",
                item_status=ITEM_NOT_FOUND if exc.not_found else ITEM_ERROR,
                error_code=exc.code,
                error_text=_error_text(exc),
            )
        except Exception as exc:
            logger.error(
                "[CONNECTOR] S3 建文档前置处理失败 item=%s: %s",
                snapshot.id,
                type(exc).__name__,
            )
            return _ItemOutcome(
                "error",
                error_code="document_error",
                error_text=f"document_error: {type(exc).__name__}",
            )
        return _ItemOutcome("changed", result=result, prepared=prepared)

    async def _reconcile_s3_items(
        self,
        source_id: str,
        lock_token: str,
        objects: list[S3Object],
        *,
        expected_endpoint: str | None,
        expected_bucket: str | None,
        expected_prefix: str | None,
        expected_credentials_fingerprint: str | None = None,
    ) -> _ReconcileResult:
        """发现成功后用短事务对账 s3 item。

        - 行锁内重查 endpoint/bucket/prefix/凭据密文指纹（发现期间被并发改写 →
          ``source_changed``，本轮不应用）；
        - 新对象插入 item（``etag`` 先记本次对象 ETag，``document_id`` 为空，
          阶段 2 仍会下载——增量命中要求 document_id 存在）；
        - 不在发现集中的条目 → ``not_found`` + ``not_in_s3``（保留
          document_id/etag/content_sha256，对象回归后可继续增量）；
        - 唯一键冲突（并发更新）回滚后整套重试一次。
        """
        for attempt in (1, 2):
            async with AsyncSessionLocal() as db:
                try:
                    source = (
                        await db.execute(
                            select(KnowledgeSource)
                            .where(KnowledgeSource.id == source_id)
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                    if source is None:
                        return _ReconcileResult(skipped_reason="not_found")
                    if source.sync_lock_token != lock_token:
                        return _ReconcileResult(skipped_reason="lock_lost")
                    if not source.enabled:
                        source.last_status = SOURCE_FAILED
                        source.last_error = "数据源已暂停，本次同步跳过"
                        await db.commit()
                        return _ReconcileResult(skipped_reason="disabled")
                    creator_active = (
                        await db.execute(select(User.is_active).where(User.id == source.created_by))
                    ).scalar_one_or_none()
                    if creator_active is not True:
                        source.enabled = False
                        source.next_sync_at = None
                        source.last_status = SOURCE_FAILED
                        source.last_error = "创建者已停用，自动同步已停止"
                        await db.commit()
                        return _ReconcileResult(skipped_reason="creator_inactive")
                    if (
                        (source.source_type or SOURCE_TYPE_URL) != SOURCE_TYPE_S3
                        or source.s3_endpoint != expected_endpoint
                        or source.s3_bucket != expected_bucket
                        or (source.s3_prefix or None) != (expected_prefix or None)
                        or s3_credentials_fingerprint(
                            source.s3_access_key_ciphertext,
                            source.s3_secret_key_ciphertext,
                        )
                        != expected_credentials_fingerprint
                    ):
                        # 发现期间配置/凭据被并发修改：旧发现集不可用于裁剪。
                        source.last_status = SOURCE_FAILED
                        source.last_error = "数据源在发现期间被修改，本轮未应用"
                        await db.commit()
                        return _ReconcileResult(skipped_reason="source_changed")

                    existing = list(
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
                    by_hash = {item.url_hash: item for item in existing}
                    bucket = expected_bucket or ""
                    desired: list[tuple[str, str, S3Object]] = []
                    seen_hashes: set[str] = set()
                    for obj in objects:
                        normalized = s3_item_url(bucket, obj.key)
                        digest = url_hash(normalized)
                        if digest in seen_hashes:
                            continue
                        seen_hashes.add(digest)
                        desired.append((digest, normalized, obj))
                    desired_hashes = set(seen_hashes)

                    pruned = 0
                    for item in existing:
                        if item.url_hash in desired_hashes:
                            continue
                        if item.status != ITEM_NOT_FOUND:
                            pruned += 1
                        item.status = ITEM_NOT_FOUND
                        item.error = ITEM_ERROR_NOT_IN_S3
                        item.retry_count = 0
                        # document_id / etag / content_sha256 刻意保留：对象回归时
                        # 仍可走增量，已生成文档也不会因下线而被删除。

                    created: dict[str, KnowledgeSourceItem] = {}
                    for digest, normalized, obj in desired:
                        if digest in by_hash:
                            continue
                        item = KnowledgeSourceItem(
                            source_id=source_id,
                            normalized_url=normalized,
                            url_hash=digest,
                            etag=obj.etag,
                            status=ITEM_ACTIVE,
                        )
                        db.add(item)
                        created[digest] = item
                    await db.flush()

                    snapshots = []
                    for digest, normalized, obj in desired:
                        item = by_hash.get(digest) or created[digest]
                        snapshots.append(
                            _ItemSnapshot(
                                id=item.id,
                                normalized_url=item.normalized_url or normalized,
                                etag=item.etag,
                                last_modified=item.last_modified,
                                content_sha256=item.content_sha256,
                                document_id=item.document_id,
                                status=item.status,
                                s3_key=obj.key,
                                s3_object_etag=obj.etag,
                            )
                        )
                    await db.commit()
                    return _ReconcileResult(snapshots=snapshots, pruned=pruned)
                except IntegrityError:
                    await db.rollback()
                    if attempt == 1:
                        continue
                    return _ReconcileResult(error_code="s3_reconcile_conflict")

        # 循环两轮内必然 return/continue（类型上不可达）；显式兜底满足
        # ruff RET503，语义与次轮冲突一致。
        return _ReconcileResult(error_code="s3_reconcile_conflict")

    @staticmethod
    async def _prepare_binary_document(
        source: _SourceSnapshot,
        key: str,
        raw: bytes,
        uploader: Uploader,
    ) -> _PreparedDocument:
        """S3 二进制文档（批次三十四/三十六）：原始字节上传 + 现有解析管线。

        - sha256(raw) 作为 digest（item.content_sha256）与对象名；
        - 上传的是**原始文件字节**，content_type 按扩展名（pdf/docx/xlsx/pptx）；
        - filename = key 的 basename（有界 255），title = filename；
        - Document 类型为 PDF/WORD/EXCEL/PPT、MIME 为真实二进制类型，
          ``text_length=0``（绝不把二进制当文本解码）。
        """
        ext = s3_binary_extension(key)
        if ext is None:
            raise ConnectorFetchError("s3_error", "S3 二进制对象扩展名不受支持")
        if not raw:
            raise ConnectorFetchError("s3_empty_content", "对象内容为空")
        mime_type = S3_BINARY_MIME_TYPES[ext]
        document_type = {
            ".pdf": DocumentType.PDF,
            ".docx": DocumentType.WORD,
            ".xlsx": DocumentType.EXCEL,
            ".pptx": DocumentType.PPT,
        }[ext]
        digest = hashlib.sha256(raw).hexdigest()
        object_name = f"connector/{source.organization_id}/{digest}{ext}"
        await uploader(object_name, raw, mime_type)
        basename = key.rsplit("/", 1)[-1].strip()
        filename = (basename or f"connector-{digest[:8]}{ext}")[:255]
        return _PreparedDocument(
            doc_id=str(uuid.uuid4()),
            object_name=object_name,
            file_size=len(raw),
            digest=digest,
            filename=filename,
            title=filename[:500],
            md5_hash=hashlib.md5(raw, usedforsecurity=False).hexdigest(),
            text_length=0,
            file_type=document_type,
            mime_type=mime_type,
        )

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
            file_size=len(content),
            digest=digest,
            filename=filename,
            title=(result.title or filename)[:500],
            md5_hash=hashlib.md5(content, usedforsecurity=False).hexdigest(),
            text_length=len(text),
            file_type=DocumentType.TXT,
            mime_type="text/plain",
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
            file_size=prepared.file_size,
            file_type=prepared.file_type,
            mime_type=prepared.mime_type,
            md5_hash=prepared.md5_hash,
            status=DocumentStatus.PENDING,
            organization_id=source.organization_id,
            knowledge_base_id=source.knowledge_base_id,
            uploaded_by=source.created_by,
            title=prepared.title,
            description=(
                f"{'GitHub' if source.source_type == SOURCE_TYPE_GITHUB else ('Notion' if source.source_type == SOURCE_TYPE_NOTION else ('S3' if source.source_type == SOURCE_TYPE_S3 else 'URL'))} "
                f"数据源：{source.name}"
            )[:2000],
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
        return f"{failed} 个条目同步失败（{recent}）"[:2000]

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
    """领取到期数据源：行锁（SKIP LOCKED）+ 原子同步锁双重去重。

    - MySQL 用 ``FOR UPDATE SKIP LOCKED`` 避免多进程同时选中同一行；
    - 逐行尝试原子 claim（``sync_lock_until`` 空闲/过期才成功），成功才推进
      ``next_sync_at`` 并把 token 交给后台任务；
    - 锁被 run-now/其它进程占用时**不推进** next_sync_at，本轮跳过（等锁释放
      或 TTL 到期后的下一轮再领）。
    - 创建者已停用的到期源先置为暂停（可观测），不进入同步队列。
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
                        # 被 run-now 持有且未过期的锁不进入 SELECT，避免 LIMIT
                        # 先截断导致后面的到期源被饿死；过期锁仍可被选中重领。
                        or_(
                            KnowledgeSource.sync_lock_until.is_(None),
                            KnowledgeSource.sync_lock_until <= now,
                        ),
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
        tokens: dict[str, str] = {}
        ttl = timedelta(seconds=_lock_ttl_seconds())
        for source in rows:
            token = uuid.uuid4().hex
            result = await db.execute(
                _claim_statement(
                    source.id,
                    token=token,
                    now=now,
                    until=now + ttl,
                )
            )
            if result.rowcount != 1:
                # 已有未过期锁（典型：run-now 正在跑）；不推进，等下一轮。
                continue
            source.next_sync_at = now + timedelta(minutes=source.interval_minutes)
            tokens[source.id] = token
            ids.append(source.id)
        await db.commit()
        _claimed_lock_tokens.update(tokens)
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
    "claim_source",
    "connector_scheduler",
    "connector_service",
    "normalize_source_urls",
    "release_source_lock",
    "renew_source_lock",
]
