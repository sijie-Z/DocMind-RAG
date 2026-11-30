"""URL/网站连接器模型（批次二十 MVP）。

- ``knowledge_sources``：组织内的一个定时抓取配置（URL 列表 + 间隔 + 启停）；
- ``knowledge_source_items``：每个 URL 的同步状态/增量游标/最近文档。

租户边界：source 同时携带 ``organization_id`` 与 ``knowledge_base_id``，二者
在 API 层必须同属调用者组织；items 只经 source 关联，不跨组织独立暴露。

``document_id`` **刻意不建外键**：文档被用户彻底删除时，数据源仍需保留该 URL
的抓取记录（否则下次同步会把「已删除」误当成「从未抓取」）。悬空 id 由下一次
成功同步覆盖；``knowledge_service`` 的 documents 子表清单（issue #174）也因此
不需要把本表列为级联清理对象。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from app.core.database import Base
from app.core.time_utils import utcnow as _utcnow_model_default

# last_status 闭集（source 级）
SOURCE_RUNNING = "running"
SOURCE_SUCCESS = "success"
SOURCE_PARTIAL = "partial"
SOURCE_FAILED = "failed"

# source_type 闭集（source 级，批次二十三）
SOURCE_TYPE_URL = "url"
SOURCE_TYPE_SITEMAP = "sitemap"
SOURCE_TYPES = (SOURCE_TYPE_URL, SOURCE_TYPE_SITEMAP)

# status 闭集（item 级）
ITEM_ACTIVE = "active"
ITEM_NOT_FOUND = "not_found"
ITEM_ERROR = "error"

MAX_NORMALIZED_URL_LENGTH = 2048


class KnowledgeSource(Base):
    """组织内的一个 URL 列表数据源（定时增量同步）。"""

    __tablename__ = "knowledge_sources"
    __table_args__ = (
        Index("ix_knowledge_sources_org_kb", "organization_id", "knowledge_base_id"),
        # 到期扫描（enabled + next_sync_at）的覆盖索引；SKIP LOCKED 领取走它。
        Index("ix_knowledge_sources_due", "enabled", "next_sync_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, comment="数据源ID")
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="所属组织（租户根；删除组织级联清理）",
    )
    knowledge_base_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="目标知识库（必须与组织同属）",
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False, comment="数据源名称")
    # 批次二十三：url（用户配置 URL 列表）/ sitemap（从 sitemap.xml 发现页面）。
    # 创建后不可变；sitemap 源的 urls 固定为空数组，条目全部来自发现。
    source_type: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=SOURCE_TYPE_URL,
        server_default=SOURCE_TYPE_URL,
        comment="数据源类型：url/sitemap（创建后不可变）",
    )
    sitemap_url: Mapped[str | None] = mapped_column(
        String(MAX_NORMALIZED_URL_LENGTH),
        nullable=True,
        comment="sitemap 入口 URL（仅 sitemap 源）",
    )
    urls: Mapped[list[str]] = mapped_column(JSON, nullable=False, comment="原始 URL 列表")
    interval_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=60, server_default="60", comment="同步间隔（分钟）"
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="1",
        comment="是否启用（false=暂停自动同步）",
    )
    created_by: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="创建者用户ID（创建者停用后自动同步停止）",
    )
    next_sync_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True, comment="下次到期时间（naive UTC）"
    )
    last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="最近一次同步时间"
    )
    last_status: Mapped[str | None] = mapped_column(
        String(20), nullable=True, comment="最近同步状态：running/success/partial/failed"
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True, comment="最近错误摘要")
    # 批次二十二：跨进程同步互斥。claim 用原子 UPDATE 写入 token/until；
    # 进程崩溃来不及释放时，锁在 ``sync_lock_until`` 到期后可被重新领取。
    sync_lock_token: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="同步锁令牌（NULL=未锁定；原子 claim 写入）"
    )
    sync_lock_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="同步锁到期时间（naive UTC；过期可重新领取）",
    )
    last_sync_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="最近一次同步开始时间（naive UTC）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=_utcnow_model_default,
        comment="创建时间",
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), comment="更新时间"
    )

    items: Mapped[list[KnowledgeSourceItem]] = relationship(
        "KnowledgeSourceItem",
        back_populates="source",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="KnowledgeSourceItem.id",
    )


class KnowledgeSourceItem(Base):
    """数据源中单个 URL 的抓取状态与增量游标。"""

    __tablename__ = "knowledge_source_items"
    __table_args__ = (
        # MySQL 默认 utf8mb4_unicode_ci 下列名唯一键大小写不敏感，/Page 与 /page
        # 会被误判重复（1062→500）。唯一键改为 normalized_url 的 sha256 十六进制，
        # 大小写敏感且定长；URL 列保留用于展示/调试。
        UniqueConstraint("source_id", "url_hash", name="uq_knowledge_source_items_source_hash"),
        Index("ix_knowledge_source_items_source_status", "source_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("knowledge_sources.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="所属数据源",
    )
    normalized_url: Mapped[str] = mapped_column(
        String(MAX_NORMALIZED_URL_LENGTH),
        nullable=False,
        comment="归一化 URL（去 fragment/默认端口、host 小写；不参与唯一键）",
    )
    url_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="normalized_url 的 sha256（小写十六进制；source 内唯一）",
    )
    etag: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="响应 ETag")
    last_modified: Mapped[str | None] = mapped_column(
        String(128), nullable=True, comment="响应 Last-Modified"
    )
    content_sha256: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="最近成功抽取文本的 sha256（增量判重）"
    )
    document_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True, comment="最近生成文档ID（无外键，见模块说明）"
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=ITEM_ACTIVE,
        server_default=ITEM_ACTIVE,
        comment="active/not_found/error",
    )
    error: Mapped[str | None] = mapped_column(
        String(500), nullable=True, comment="最近错误（脱敏/有界）"
    )
    retry_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
        comment="连续失败次数（成功归零）",
    )
    last_fetched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="最近抓取时间"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=_utcnow_model_default,
        comment="创建时间",
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), comment="更新时间"
    )

    source: Mapped[KnowledgeSource] = relationship("KnowledgeSource", back_populates="items")
