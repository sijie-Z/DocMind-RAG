"""工作流原生触发器（批次七十二）：迁移 082（单 head 081→082，全部幂等）。

新增：

- ``workflow_triggers``：定时（5 字段 cron + IANA 时区）与签名 Webhook 触发器。
  Webhook 凭据只存 SHA-256（token 查找键 / secret 审计哈希）与 Fernet 密文
  （HMAC 校验用），库内无明文 secret。
- ``workflow_trigger_runs``：触发器运行记录。``(trigger_id, scheduled_for)``
  唯一 = 同一调度时刻只执行一次；Webhook 另以 ``(trigger_id, replay_key)``
  唯一拒绝签名重放。
- 索引：``(enabled,next_run_at)`` 供调度扫描；``(workflow_id)`` 供联动停用；
  运行记录按触发器/创建时间与状态查询。

所有 DDL 先 inspect；downgrade 只回收本迁移新增的对象（先删运行记录表，
再删触发器表，避免外键阻塞）。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "082_workflow_triggers"
down_revision = "081_workflow_execution_depth"
branch_labels = None
depends_on = None

TRIGGERS = "workflow_triggers"
RUNS = "workflow_trigger_runs"

TRIGGER_INDEXES: tuple[tuple[str, list[str]], ...] = (
    ("ix_workflow_triggers_enabled_next_run", ["enabled", "next_run_at"]),
    ("ix_workflow_triggers_workflow", ["workflow_id"]),
)
RUN_INDEXES: tuple[tuple[str, list[str]], ...] = (
    ("ix_workflow_trigger_runs_trigger_created", ["trigger_id", "created_at"]),
    ("ix_workflow_trigger_runs_status", ["status"]),
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _index_names(table: str) -> set[str]:
    try:
        return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}
    except Exception:  # pragma: no cover — 方言不支持 introspection
        return set()


def _create_triggers_table(tables: set[str]) -> None:
    if TRIGGERS in tables:
        return
    op.create_table(
        TRIGGERS,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column(
            "organization_id",
            sa.Integer(),
            sa.ForeignKey("organizations.id"),
            nullable=False,
            comment="所属组织（必填）",
        ),
        sa.Column(
            "workflow_id",
            sa.Integer(),
            sa.ForeignKey("workflows.id"),
            nullable=False,
            comment="所属工作流",
        ),
        sa.Column(
            "workflow_version_id",
            sa.Integer(),
            nullable=True,
            comment="固定版本快照（软引用 workflow_versions.id）；NULL = 触发时解析 latest",
        ),
        sa.Column("type", sa.String(20), nullable=False, comment="schedule | webhook"),
        sa.Column("cron", sa.String(100), nullable=True, comment="5 字段 cron（schedule 必填）"),
        sa.Column(
            "timezone",
            sa.String(64),
            nullable=False,
            comment="IANA 时区名（只影响 cron 解释）",
        ),
        sa.Column(
            "webhook_token_hash",
            sa.String(64),
            nullable=True,
            comment="Webhook token 的 SHA-256（唯一，无明文）",
        ),
        sa.Column(
            "webhook_token_hint",
            sa.String(16),
            nullable=True,
            comment="token 前 8 位展示提示（不足以通过认证）",
        ),
        sa.Column(
            "secret_hash",
            sa.String(64),
            nullable=True,
            comment="HMAC secret 的 SHA-256（泄露审计/轮换比对）",
        ),
        sa.Column(
            "secret_encrypted",
            sa.Text(),
            nullable=True,
            comment="HMAC secret 的 Fernet 密文（校验用；无明文）",
        ),
        sa.Column(
            "input_mapping_json",
            sa.JSON(),
            nullable=True,
            comment="Webhook JSON → workflow input 的映射（见服务层）",
        ),
        sa.Column(
            "enabled",
            sa.Boolean(),
            nullable=False,
            comment="False=暂停/Auto-disable",
        ),
        sa.Column(
            "next_run_at",
            sa.DateTime(),
            nullable=True,
            comment="下一次调度时刻（UTC）；NULL=不再调度",
        ),
        sa.Column(
            "last_run_at",
            sa.DateTime(),
            nullable=True,
            comment="最近一次真实触发时刻（UTC）",
        ),
        sa.Column(
            "last_status",
            sa.String(20),
            nullable=True,
            comment="最近一次运行/自动停用状态",
        ),
        sa.Column(
            "created_by",
            sa.Integer(),
            sa.ForeignKey("users.id"),
            nullable=False,
            comment="创建者（运行归属）",
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("webhook_token_hash", name="uq_workflow_triggers_token_hash"),
    )


def _create_runs_table(tables: set[str]) -> None:
    if RUNS in tables:
        return
    op.create_table(
        RUNS,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column(
            "trigger_id",
            sa.Integer(),
            sa.ForeignKey(f"{TRIGGERS}.id"),
            nullable=False,
            comment="所属触发器",
        ),
        sa.Column(
            "execution_id",
            sa.Integer(),
            nullable=True,
            comment="工作流执行 id（软引用 workflow_executions.id）",
        ),
        sa.Column(
            "status",
            sa.String(20),
            nullable=False,
            comment="running/success/failed/paused/skipped/quota_exceeded",
        ),
        sa.Column(
            "scheduled_for",
            sa.DateTime(),
            nullable=True,
            comment="调度时刻（schedule 专用；唯一去重键）",
        ),
        sa.Column(
            "replay_key",
            sa.String(128),
            nullable=True,
            comment="Webhook 请求指纹（防重放；唯一）",
        ),
        sa.Column(
            "attempts",
            sa.Integer(),
            nullable=False,
            comment="执行尝试次数（含重试）",
        ),
        sa.Column(
            "is_test",
            sa.Boolean(),
            nullable=False,
            comment="测试触发（明确标记，不污染 last_status）",
        ),
        sa.Column("error", sa.Text(), nullable=True, comment="失败原因摘要"),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "trigger_id", "scheduled_for", name="uq_workflow_trigger_runs_trigger_scheduled"
        ),
        sa.UniqueConstraint(
            "trigger_id", "replay_key", name="uq_workflow_trigger_runs_trigger_replay"
        ),
    )


def _ensure_indexes(table: str, specs: tuple[tuple[str, list[str]], ...]) -> None:
    existing = _index_names(table)
    for name, columns in specs:
        if name not in existing:
            op.create_index(name, table, columns)


def upgrade() -> None:
    tables = _tables()
    _create_triggers_table(tables)
    tables = _tables()
    _create_runs_table(tables)
    _ensure_indexes(TRIGGERS, TRIGGER_INDEXES)
    _ensure_indexes(RUNS, RUN_INDEXES)


def downgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if RUNS in tables:
        op.drop_table(RUNS)
    if TRIGGERS in tables:
        op.drop_table(TRIGGERS)
