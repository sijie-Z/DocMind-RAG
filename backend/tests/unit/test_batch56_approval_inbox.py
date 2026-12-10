"""批次五十六：审批收件箱纯逻辑 + durable 状态机的组织管理员授权。

覆盖：
- ``summarize_tool_args`` 的脱敏/截断矩阵（密钥/密码/Bearer/长 hex/连接串/嵌套）；
- ``approval_rows_for_task`` 的 pending/approved/rejected/expired/cancelled 映射、
  "已决不重复列 pending"、账本缺失摘要的历史降级、时间倒序；
- 状态机：组织管理员（allow_org_admin）可应答本组织他人审批，普通调用仍是
  owner-only 404；两个管理员并发决策只有一个赢家（另一个 409），账本单条；
- load_task 的 allow_org_admin 需要非空 organization_id（fail closed）。
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 — 注册全部表
from app.agent import approval, checkpoint
from app.agent.config import AgentConfig
from app.agent.exec_context import ExecutionContext
from app.agent.planner import Plan, PlanStep
from app.core.database import Base
from app.models.agent_task import AgentTask, TaskStatus
from app.services.approval_inbox_service import (
    ApprovalScope,
    _scan_decisions,
    approval_rows_for_task,
    split_approval_id,
)

pytestmark = pytest.mark.asyncio


class _FakeRedis:
    def __bool__(self):
        return True

    def __init__(self):
        self.store: dict[str, str] = {}

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def setex(self, key, ttl, value):
        self.store[key] = value
        return True

    async def get(self, key):
        return self.store.get(key)

    async def delete(self, key):
        self.store.pop(key, None)
        return 1

    async def expire(self, key, ttl):
        return key in self.store


@pytest.fixture
async def db_factory(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'b56.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(checkpoint, "AsyncSessionLocal", factory)
    yield factory
    await engine.dispose()


@pytest.fixture
def fake_redis(monkeypatch):
    r = _FakeRedis()
    monkeypatch.setattr(checkpoint, "redis_client", r)
    return r


def _pending(
    *,
    args_hash: str = "0123456789abcdef",
    tool: str = "execute_python",
    args: dict | None = None,
    requested_at: float | None = None,
    expires_at: float | None = None,
) -> dict:
    return approval.ApprovalRequest(
        tool_name=tool,
        tool_args=args
        if args is not None
        else {"code": "print(1)", "api_key": "sk-live-secret", "password": "hunter2"},
        tool_call_id="tc-1",
        risk_level="high",
        reason="高风险工具",
        reason_code="high_risk_tool",
        requested_at=requested_at if requested_at is not None else time.time() - 10,
        expires_at=expires_at,
        step_id="s1",
        plan_id="p1",
    ).to_dict()


async def _seed_waiting(db_factory, *, owner_id: int = 7, org_id: int = 1) -> str:
    task_id = await checkpoint.create_task(user_id=owner_id, organization_id=org_id, query="跑脚本")
    ctx = ExecutionContext(query="跑脚本", task_id=task_id)
    plan = Plan(id="p1", goal="g", steps=[PlanStep(id="s1", description="一")])
    assert await checkpoint.save_checkpoint(
        task_id=task_id,
        ctx=ctx,
        plan=plan,
        trigger="before_approval",
        config=AgentConfig(),
        run_state={"pending_approval": _pending()},
        session_id="sess-1",
    )
    assert await checkpoint.mark_waiting_approval(task_id)
    return task_id


# ── 纯函数：脱敏 ────────────────────────────────────────────────────────────


def test_summarize_tool_args_redacts_secrets_and_bounds_output():
    args = {
        "api_key": "sk-live-abcdef123456",
        "password": "hunter2",
        "authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.payload.signature",
        "url": "postgres://admin:supersecret@db.internal/app",
        "code": "print('hello world')\n" * 40,
        "headers": {"Authorization": "Bearer abcdefghijklmnop", "X-Trace": "t1"},
        "long_hex": "a" * 64,
        "query": "SELECT 1",
    }
    summary = approval.summarize_tool_args(args)
    text = " ".join(summary["args_summary"])
    assert summary["args_redacted"] is True
    for secret in (
        "sk-live-abcdef123456",
        "hunter2",
        "eyJhbGciOiJIUzI1NiJ9",
        "supersecret@db",
        "abcdefghijklmnop",
        "a" * 64,
    ):
        assert secret not in text, (secret, text)
    assert "api_key=[REDACTED]" in text
    assert "password=[REDACTED]" in text
    assert "authorization=[REDACTED]" in text
    assert len(text) <= 600
    assert "print('hello world')" in text and text.count("print") >= 1  # 非敏感内容可读

    # 条目数/总长有界：20 个键只保留前 8 条 + 计数提示
    many = {f"key{i:02d}": i for i in range(20)}
    bounded = approval.summarize_tool_args(many)
    bounded_text = " ".join(bounded["args_summary"])
    assert bounded["args_redacted"] is True
    assert len(bounded["args_summary"]) <= 9
    assert "+12 more" in bounded_text
    assert "key19" not in bounded_text
    # 非 dict / 空 dict 不炸
    assert approval.summarize_tool_args(None) == {"args_summary": [], "args_redacted": False}
    assert approval.summarize_tool_args([]) == {"args_summary": [], "args_redacted": False}


def test_summarize_keeps_harmless_args_readable():
    summary = approval.summarize_tool_args({"query": "SELECT 1", "limit": 10, "dry": True})
    assert summary["args_redacted"] is False
    assert "query=SELECT 1" in summary["args_summary"]


# ── 纯函数：状态映射 ────────────────────────────────────────────────────────


def _row(status: str, **kwargs):
    base = dict(
        task_id="t1",
        requester_id=7,
        session_id="s1",
        run_status=status,
        task_created_at=datetime(2026, 1, 1),
        last_error_type=None,
        pending_raw=None,
        decisions_raw=None,
        now=time.time(),
    )
    base.update(kwargs)
    return approval_rows_for_task(**base)


def test_summarize_redacts_nested_sensitive_keys():
    """嵌套容器里的敏感键也必须按键名脱敏（不能只护顶层）。"""
    summary = approval.summarize_tool_args(
        {
            "headers": {"X-Api-Key": "plain-nested-key", "X-Trace": "trace-1"},
            "password": "hunter2-nested",
            "nested": {"deeper": {"authorization": "Bearer nested-bearer-value"}},
        }
    )
    text = " ".join(summary["args_summary"])
    assert summary["args_redacted"] is True
    for leaked in (
        "plain-nested-key",
        "hunter2-nested",
        "nested-bearer-value",
        "X-Api-Key=plain",
    ):
        assert leaked not in text, (leaked, text)
    assert "X-Api-Key=[REDACTED]" in text
    assert "password=[REDACTED]" in text
    # 非敏感嵌套字段仍可读（脱敏不能把整棵树吞掉）
    assert "trace-1" in text


def test_summarize_caps_huge_input_scan():
    """超大参数不得整段跑正则：只扫描前 64KB，且很快返回。"""
    huge = "password=hunter2-big " + ("A" * 50_000_000)
    started = time.perf_counter()
    summary = approval.summarize_tool_args({"blob": huge})
    elapsed = time.perf_counter() - started
    text = " ".join(summary["args_summary"])
    assert "hunter2-big" not in text
    assert summary["args_redacted"] is True
    assert len(text) < 200
    assert elapsed < 1.0, f"50MB 参数扫描耗时 {elapsed:.2f}s，超过上限"
    assert approval._MAX_SCAN_CHARS <= 64 * 1024


def test_summarize_redacts_empty_username_urls_live_keys_and_long_keys():
    """空用户名连接串、sk_live_、裸 JWT、超长敏感键都必须被脱敏。"""
    long_key = "prefix_" + "b" * 60 + "_password"
    summary = approval.summarize_tool_args(
        {
            "redis": "redis://:s3cr3tpw@cache:6379/0",
            "mongo": "mongodb://:hunter2@db:27017/app",
            "stripe": "sk_live_51Habcdefghijklmnop",
            "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
            long_key: "long-key-plaintext-value",
        }
    )
    text = " ".join(summary["args_summary"])
    assert summary["args_redacted"] is True
    for leaked in (
        "s3cr3tpw",
        "hunter2",
        "sk_live_51H",
        "eyJhbGciOiJIUzI1NiJ9",
        "long-key-plaintext-value",
    ):
        assert leaked not in text, (leaked, text)
    # 连接串保留主机信息（便于定位），只吞掉 userinfo
    assert "cache:6379" in text


def test_summarize_redacts_oversized_keys_conservatively():
    """超长键不跑正则（防 DoS），按敏感处理，值不进入摘要。"""
    oversized = "safe-" + "z" * 2000
    summary = approval.summarize_tool_args({oversized: "plain-oversized-value"})
    text = " ".join(summary["args_summary"])
    assert summary["args_redacted"] is True
    assert "plain-oversized-value" not in text
    assert "[REDACTED]" in text


def test_rows_map_pending_expired_and_cancelled():
    now = time.time()
    pending = _pending(requested_at=now - 5)
    rows = _row("waiting_approval", pending_raw=pending, now=now)
    assert len(rows) == 1 and rows[0]["status"] == "pending"
    assert rows[0]["approval_id"] == "t1:" + pending["args_hash"]
    assert rows[0]["args_redacted"] is True

    expired_pending = _pending(requested_at=now - 100, expires_at=now - 1)
    expired = _row("waiting_approval", pending_raw=expired_pending, now=now)
    assert expired[0]["status"] == "expired"

    cancelled = _row("cancelled", pending_raw=pending, now=now)
    assert cancelled[0]["status"] == "cancelled"
    timeout = _row(
        "failed", pending_raw=expired_pending, last_error_type="approval_timeout", now=now
    )
    assert timeout[0]["status"] == "expired"
    # 运行中但不是等待态：快照不一致，不伪装成可审批
    assert _row("running", pending_raw=pending, now=now) == []


def test_rows_use_decision_ledger_and_dedupe_pending():
    now = time.time()
    pending = _pending(requested_at=now - 5)
    args_hash = pending["args_hash"]
    decisions = [
        {
            "tool_name": "execute_sql",
            "args_hash": "1111222233334444",
            "decision": "deny",
            "decided_by": 11,
            "decided_at": datetime.now(UTC).replace(tzinfo=None).isoformat() + "Z",
            "requested_at": now - 50,
            "args_summary": ["sql=SELECT 1"],
            "args_redacted": False,
        },
        # 与当前 pending 同指纹的已决记录：pending 必须被抑制
        {
            "tool_name": "execute_python",
            "args_hash": args_hash,
            "decision": "approve",
            "decided_by": 10,
            "decided_at": datetime.now(UTC).replace(tzinfo=None).isoformat() + "Z",
            "requested_at": now - 60,
        },
    ]
    rows = _row(
        "waiting_approval",
        pending_raw=pending,
        decisions_raw=decisions,
        now=now,
    )
    assert {row["status"] for row in rows} == {"approved", "rejected"}
    assert len(rows) == 2
    approved = next(row for row in rows if row["status"] == "approved")
    assert approved["args_summary_available"] is False  # 历史账本缺摘要：诚实降级
    assert approved["args_redacted"] is True
    # created_at 倒序：deny 的 requested_at 更晚，排在最前。
    assert rows[0]["status"] == "rejected"


def test_rows_tolerate_string_task_created_at_for_legacy_decisions():
    """SQLite 原生 SQL 的 DATETIME 可能是 ISO 字符串；历史账本缺 requested_at 时不炸。"""
    now = time.time()
    legacy = {
        "tool_name": "execute_sql",
        "args_hash": "2222333344445555",
        "decision": "approve",
        "decided_by": 11,
        "decided_at": "2026-01-01T00:00:00Z",
    }
    rows = _row(
        "completed",
        decisions_raw=[legacy],
        task_created_at="2026-01-01 00:00:00",
        now=now,
    )
    assert len(rows) == 1
    assert rows[0]["status"] == "approved"
    assert isinstance(rows[0]["_sort_dt"], datetime)


async def test_scan_decisions_applies_sql_limit_not_python_expansion(db_factory):
    """decided/all 的分页必须在 SQL LIMIT 生效：>page_size 时不多取行。

    用法：25 条决定、page_size=20 → 第一页恰好 20 行、第二页 5 行；捕获执行
    SQL 断言页面查询带 LIMIT。若移除 LIMIT，本用例会看到 25 行而 RED——防止
    "把 20k 行拉回 Python 再切片"的隐性回退。
    """
    now = time.time()
    async with db_factory() as db:
        for i in range(25):
            snapshot = {
                "v": 1,
                "ctx": {"task_id": f"lim{i:03d}", "query": "q"},
                "run": {
                    "approval_decisions": [
                        {
                            "tool_name": "execute_sql",
                            "args_hash": f"{i:016x}",
                            "decision": "approve" if i % 2 == 0 else "deny",
                            "decided_by": 7,
                            "decided_at": datetime.now(UTC).replace(tzinfo=None).isoformat() + "Z",
                            "requested_at": now - i,
                        }
                    ]
                },
                "updated_by": "test",
            }
            db.add(
                AgentTask(
                    id=f"lim{i:03d}",
                    user_id=7,
                    organization_id=1,
                    status=TaskStatus.COMPLETED,
                    query="q",
                    created_at=datetime.now(UTC).replace(tzinfo=None),
                    context_snapshot=snapshot,
                )
            )
        await db.commit()

        statements: list[str] = []
        original_execute = db.execute

        async def _capture(statement, *args, **kwargs):
            statements.append(str(statement))
            return await original_execute(statement, *args, **kwargs)

        db.execute = _capture  # type: ignore[method-assign]
        try:
            total, page1 = await _scan_decisions(
                db,
                ApprovalScope(1, None),
                status_filter="decided",
                tool_name=None,
                requester_id=None,
                task_id=None,
                session_id=None,
                created_after=None,
                created_before=None,
                offset=0,
                page_size=20,
            )
            total2, page2 = await _scan_decisions(
                db,
                ApprovalScope(1, None),
                status_filter="decided",
                tool_name=None,
                requester_id=None,
                task_id=None,
                session_id=None,
                created_after=None,
                created_before=None,
                offset=20,
                page_size=20,
            )
        finally:
            db.execute = original_execute  # type: ignore[method-assign]

    assert total == 25 and total2 == 25
    assert len(page1) == 20, f"SQL LIMIT 未生效：返回 {len(page1)} 行"
    assert len(page2) == 5
    page_statements = [s for s in statements if "ORDER BY sort_epoch" in s]
    assert len(page_statements) == 2
    assert all("LIMIT" in statement.upper() for statement in page_statements)
    # 第一页不能泄露第二页的 approval_id（证明数据库侧已截断）
    page1_ids = {item["approval_id"] for item in page1}
    page2_ids = {item["approval_id"] for item in page2}
    assert page1_ids.isdisjoint(page2_ids)


def test_split_approval_id_rejects_malformed():
    assert split_approval_id("task1:hash1") == ("task1", "hash1")
    assert split_approval_id("nocolon") is None
    assert split_approval_id(":hash") is None
    assert split_approval_id("task:") is None
    assert split_approval_id("task:../../etc") is None


# ── durable 状态机：组织管理员授权 + 并发单赢家 ─────────────────────────────


async def test_load_task_org_admin_flag_is_fail_closed(db_factory, fake_redis):
    task_id = await _seed_waiting(db_factory, owner_id=7, org_id=1)
    with pytest.raises(checkpoint.TaskNotFoundError):
        await checkpoint.load_task(task_id=task_id, user_id=10, organization_id=1)
    loaded = await checkpoint.load_task(
        task_id=task_id, user_id=10, organization_id=1, allow_org_admin=True
    )
    assert loaded.id == task_id
    with pytest.raises(checkpoint.TaskNotFoundError):
        await checkpoint.load_task(
            task_id=task_id, user_id=10, organization_id=2, allow_org_admin=True
        )
    with pytest.raises(checkpoint.TaskNotFoundError):
        await checkpoint.load_task(
            task_id=task_id, user_id=10, organization_id=None, allow_org_admin=True
        )


async def test_org_admin_can_decide_other_users_approval_once(db_factory, fake_redis):
    task_id = await _seed_waiting(db_factory, owner_id=7, org_id=1)
    with pytest.raises(checkpoint.TaskNotFoundError):
        await checkpoint.apply_approval_decision(
            task_id=task_id, user_id=10, organization_id=1, decision="approve"
        )
    task, envelope, record = await checkpoint.apply_approval_decision(
        task_id=task_id,
        user_id=10,
        organization_id=1,
        decision="approve",
        allow_org_admin=True,
    )
    assert task.status == TaskStatus.RUNNING
    assert record["decided_by"] == 10
    assert record["args_summary"]  # 决策时冻结脱敏摘要
    assert any("api_key=[REDACTED]" in item for item in record["args_summary"])
    assert record["requested_at"] and record["expires_at"] is None
    ledger = envelope["run"]["approval_decisions"]
    assert len(ledger) == 1 and ledger[0]["decided_by"] == 10
    # 重复决策 409（已恢复运行）
    with pytest.raises((checkpoint.TaskBusyError, checkpoint.TaskNotWaitingApprovalError)):
        await checkpoint.apply_approval_decision(
            task_id=task_id,
            user_id=11,
            organization_id=1,
            decision="deny",
            allow_org_admin=True,
        )


async def test_two_admins_concurrent_decision_single_winner(db_factory, fake_redis, monkeypatch):
    task_id = await _seed_waiting(db_factory, owner_id=7, org_id=1)
    # 协调存储降级：Redis 快路径锁不串行化，两个管理员都读到 WAITING_APPROVAL。
    monkeypatch.setattr(checkpoint, "claim_task", AsyncMock(return_value=True))

    a_reached_cas = asyncio.Event()
    release_a = asyncio.Event()
    first_update = {"seen": False}
    from sqlalchemy.ext.asyncio import AsyncSession

    original_execute = AsyncSession.execute

    async def coordinated_execute(self, statement, *args, **kwargs):
        is_update = bool(getattr(statement, "is_update", False))
        if is_update and not first_update["seen"]:
            first_update["seen"] = True
            await self.rollback()
            a_reached_cas.set()
            await asyncio.wait_for(release_a.wait(), timeout=10)
        return await original_execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", coordinated_execute)

    first = asyncio.create_task(
        checkpoint.apply_approval_decision(
            task_id=task_id,
            user_id=10,
            organization_id=1,
            decision="approve",
            allow_org_admin=True,
        )
    )
    await asyncio.wait_for(a_reached_cas.wait(), timeout=10)
    second = asyncio.create_task(
        checkpoint.apply_approval_decision(
            task_id=task_id,
            user_id=11,
            organization_id=1,
            decision="deny",
            note="second admin wins",
            allow_org_admin=True,
        )
    )
    _, second_envelope, second_record = await asyncio.wait_for(second, timeout=10)
    release_a.set()
    with pytest.raises(checkpoint.TaskNotWaitingApprovalError):
        await asyncio.wait_for(first, timeout=10)

    async with db_factory() as db:
        fresh = await db.get(AgentTask, task_id)
    assert fresh.status == TaskStatus.RUNNING
    assert second_record["decision"] == "deny"
    assert second_record["decided_by"] == 11
    ledger = second_envelope["run"]["approval_decisions"]
    assert len(ledger) == 1 and ledger[0]["decided_by"] == 11
