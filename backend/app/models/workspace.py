"""会话工作区（批次五十八）：manifest + 用量计数。

设计边界：

- **虚拟路径**：``path`` 是会话内相对路径（``/`` 分隔，无前导斜杠、无 ``..``），
  唯一键 ``(organization_id, user_id, session_id, path)`` 是文件身份。对象存储
  里的 key 由服务层以 ``workspaces/{org}/{session}/{path}/{sha256[:16]}`` 生成，
  路径与内容哈希共同决定 key —— 覆盖写不会改写旧 key 指向的字节，写入失败
  时可安全回收新对象。
- **状态**：``active`` 可读；``deleted`` 是 tombstone（先释放用量额度，对象
  在确认无引用后由 reaper/删除路径移除，随后行被硬删）。用户删除文件和 TTL
  到期都走同一条 tombstone → purge 路径，幂等可重试。
- **用量**：``workspace_usage`` 每组织一行（``session_id=""``）+ 每会话一行，
  ``(organization_id, session_id)`` 唯一。写入/删除在**同一事务**内对两行做
  条件更新（``SELECT ... FOR UPDATE`` + 额度检查），避免全表 SUM；历史数据
  缺失计数器时按首次写入懒建行。
- **租户隔离**：所有读取至少带 ``organization_id``；会话归属（user/session）
  在服务层校验，跨组织/用户/会话一律 404。
- 不建 ``session_id`` 外键：会话可能被清理，而工作区行必须能由 reaper 继续
  清理；会话删除钩子会显式标记该会话的全部行。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.core.database import Base

WORKSPACE_FILE_STATUSES = ("active", "deleted")

# MySQL 唯一键长度上限 3072 字节（utf8mb4）：path 512 字符 = 2048 字节，
# session_id 36 字符 = 144 字节，org/user 各 4 字节，合计 ~2200 字节，安全。
_MAX_PATH_CHARS = 512


class WorkspaceFile(Base):
    """一行 = 某用户某会话虚拟路径上的当前文件（manifest + 内容指针）。"""

    __tablename__ = "workspace_files"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "user_id",
            "session_id",
            "path",
            name="uq_workspace_files_scope_path",
        ),
        Index("ix_workspace_files_org_session", "organization_id", "session_id"),
        Index("ix_workspace_files_session_status", "session_id", "status"),
        Index("ix_workspace_files_status_expires", "status", "expires_at"),
        # 批次六十七：列表按 (org, session, status) 过滤并按 path 排序；
        # 该复合索引让过滤 + ORDER BY path 都走索引序，避免 filesort。
        Index(
            "ix_workspace_files_org_session_status_path",
            "organization_id",
            "session_id",
            "status",
            "path",
        ),
        # GC 锁行重数按对象 key 等值查询；MySQL 前缀索引（1024*4 超限）。
        Index(
            "ix_workspace_files_object_name",
            "storage_object_name",
            mysql_length=191,
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属组织（租户根）",
    )
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属用户（会话归属者）",
    )
    session_id: Mapped[str] = mapped_column(
        String(36),
        nullable=False,
        comment="聊天会话 id（无外键：会话清理不阻塞工作区回收）",
    )
    path: Mapped[str] = mapped_column(
        String(_MAX_PATH_CHARS),
        nullable=False,
        comment="会话内规范化相对路径（/ 分隔）",
    )
    size: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, comment="内容字节数")
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, comment="内容 SHA-256")
    mime_type: Mapped[str] = mapped_column(
        String(128), nullable=False, comment="MIME（白名单校验）"
    )
    storage_object_name: Mapped[str] = mapped_column(
        String(1024), nullable=False, comment="MinIO 对象名（服务端生成，永不外泄）"
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="active",
        server_default="active",
        comment="active/deleted（deleted = 待回收 tombstone）",
    )
    created_by: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="写入者（工具/用户；可空）",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql"),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql"),
        onupdate=func.now(),
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql"),
        nullable=True,
        comment="TTL 到期时间；NULL = 不自动过期",
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql"),
        nullable=True,
    )


class WorkspaceUsage(Base):
    """组织/会话两级用量计数（写入前原子校验配额）。"""

    __tablename__ = "workspace_usage"
    __table_args__ = (
        UniqueConstraint("organization_id", "session_id", name="uq_workspace_usage_scope"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属组织",
    )
    session_id: Mapped[str] = mapped_column(
        String(36),
        nullable=False,
        default="",
        server_default="",
        comment="会话 id；空串 = 组织聚合行",
    )
    total_bytes: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0", comment="已用字节"
    )
    total_files: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0", comment="文件数"
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql"),
        onupdate=func.now(),
    )


class WorkspaceObject(Base):
    """MinIO 对象登记表（批次五十八评审 M2）。

    一行 = 一个已知对象 key（含覆盖写历史 key、临时对象）。写入方在**提交
    manifest 引用之前**先登记并锁定该行（``SELECT ... FOR UPDATE``）；孤儿 GC
    锁定同一行、在同一事务内重新统计 manifest 引用后才删除对象与行。这样
    「GC 先扫到无引用 → 并发写者提交引用 → GC 删除对象」的 TOCTOU 被行锁
    串行化，而不是只靠宽限期窗口。

    ``object_key_hash`` 是对象 key 的 SHA-256（唯一索引；避免 1024 字节 key
    的超长唯一索引）。``last_touched_at`` 是写入方最近一次锁定/复制的时间，
    GC 的宽限期以它（缺失时用 ``created_at``）为基准。
    """

    __tablename__ = "workspace_objects"
    __table_args__ = (
        UniqueConstraint("object_key_hash", name="uq_workspace_objects_key_hash"),
        Index("ix_workspace_objects_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    object_key_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="对象 key 的 SHA-256（唯一索引）"
    )
    object_name: Mapped[str] = mapped_column(
        String(1024), nullable=False, comment="MinIO 对象 key（服务端生成）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql"),
        server_default=func.now(),
        nullable=False,
    )
    last_touched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql"),
        nullable=True,
        comment="写入方最近锁定/复制时间（GC 宽限期基准）",
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql"),
        onupdate=func.now(),
    )
