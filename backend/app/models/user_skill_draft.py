"""个人技能草稿（批次六十 B）：仅本人可见、可编辑，提交后进入组织评审。

边界（与 ``app.services.user_skill_draft_service`` 共同保证）：

- 草稿是**作者私有**的工作区：跨用户/跨组织一律 404，不向其他人暴露存在性；
- 草稿永远不进入运行时：只有提交并通过组织评审 + 启用后，技能才生效；
- payload 复用组织技能的结构化校验（1–8 触发短语、1–8 工具名、拒绝高风险
  工具/URL/路径/命令/秘密）；脚本仅在组织开启 ``skill_scripts_enabled`` 时可写；
- 提交后草稿标记为 ``submitted``（只读留档），作者可 ``discard``（终态留档并
  释放配额），均不物理删除；重复提交用条件 UPDATE 收敛为 409。

优先级（文档与测试共同固定，见 ``app.services.skill_precedence``）：
个人草稿（无运行时效果） < curated 全局技能（背景索引） < 组织已批准技能
（按触发词覆盖；同名冲突时组织技能胜出）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.core.database import Base

USER_SKILL_DRAFT_STATUSES = ("draft", "submitted", "discarded")
"""draft=可编辑；submitted=已提交组织评审（只读留档）；discarded=作者丢弃（终态留档，释放配额）。"""


class UserSkillDraft(Base):
    """个人技能草稿（作者私有；提交后只读留档）。"""

    __tablename__ = "user_skill_drafts"
    __table_args__ = (Index("ix_user_skill_draft_owner", "organization_id", "user_id", "status"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属组织（租户隔离键）",
    )
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        comment="草稿所有者（唯一可读写者）",
    )
    source_skill_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("org_skill.id", ondelete="SET NULL"),
        comment="克隆来源组织技能 id（可选，仅元数据）",
    )
    source_version_no: Mapped[int | None] = mapped_column(
        Integer, comment="克隆来源版本号（可选，仅元数据）"
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="技能名称")
    description: Mapped[str | None] = mapped_column(String(300), comment="说明（仅 UI）")
    payload_json: Mapped[Any] = mapped_column(
        JSON, nullable=False, comment="结构化 payload（与组织技能版本同构）"
    )
    payload_sha256: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="payload 规范化内容哈希"
    )
    script_entry: Mapped[str | None] = mapped_column(
        String(64), comment="可选脚本入口文件名（仅 .py）"
    )
    script_source: Mapped[str | None] = mapped_column(
        Text().with_variant(mysql.LONGTEXT(), "mysql"), comment="可选脚本源码"
    )
    script_sha256: Mapped[str | None] = mapped_column(String(64), comment="脚本内容哈希")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="draft", comment="draft/submitted/discarded"
    )
    submitted_skill_id: Mapped[str | None] = mapped_column(
        String(36), comment="提交后落到的组织技能 id"
    )
    submitted_version_no: Mapped[int | None] = mapped_column(
        Integer, comment="提交后落到的 pending 版本号"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql"),
        server_default=func.now(),
        nullable=False,
        comment="创建时间",
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql"),
        onupdate=func.now(),
        comment="更新时间",
    )
