"""批次七十八 C：outbox 自动排空（租约去重 / 重试退避 / 无配置不风暴）。"""

from __future__ import annotations

import logging
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet
from sqlalchemy.dialects import mysql
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.core.config import settings
from app.core.database import Base
from app.core.time_utils import utcnow
from app.models.notification_outbox import NotificationOutbox
from app.models.organization import Organization
from app.models.user import User
from app.services import email_service


@pytest.fixture
async def outbox_env(monkeypatch):
    monkeypatch.setattr(settings, "SMTP_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "SMTP_HOST", "")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "")
    monkeypatch.setattr(settings, "SMTP_ALLOWED_HOSTS", "smtp.test,smtp.example.com")
    monkeypatch.setattr(settings, "EMAIL_OUTBOX_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(settings, "EMAIL_OUTBOX_RETRY_BASE_SECONDS", 60)
    monkeypatch.setattr(settings, "EMAIL_OUTBOX_CLAIM_LEASE_SECONDS", 120)
    monkeypatch.setattr(settings, "EMAIL_OUTBOX_NO_CONFIG_RETRY_SECONDS", 300)
    email_service.reset_caches()

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        db.add(User(id=1, username="alice", email="alice@example.com", hashed_password="h"))
        await db.flush()
        db.add(Organization(id=1, name="Org A", owner_id=1))
        await db.commit()
        yield db
    await engine.dispose()


async def _configure_smtp(db) -> None:
    await email_service.save_smtp_config(
        db,
        1,
        host="smtp.test",
        port=25,
        username=None,
        password=None,
        from_email="noreply@example.com",
        from_name="DocMind",
        use_tls=False,
    )
    await db.commit()


async def _queue(db, recipient: str = "alice@example.com") -> NotificationOutbox:
    return await email_service.queue_email(
        db,
        organization_id=1,
        recipient=recipient,
        template="smtp_test",
        locale="en",
        context={"timestamp": "now"},
    )


async def test_claim_lease_prevents_duplicate_delivery(outbox_env, monkeypatch):
    db = outbox_env
    await _configure_smtp(db)
    row = await _queue(db)

    first = await email_service.claim_due_outbox(db, limit=10)
    assert first == [row.id]
    # 租约有效期内第二个副本不得再次领取（重复投递变异会在这里变红）。
    second = await email_service.claim_due_outbox(db, limit=10)
    assert second == []

    # 租约到期（进程崩溃恢复语义）后可重新领取。
    row = await db.get(NotificationOutbox, row.id)
    row.claimed_until = utcnow() - timedelta(seconds=1)
    await db.commit()
    third = await email_service.claim_due_outbox(db, limit=10)
    assert third == [row.id]


def test_claim_stmt_compiles_skip_locked_for_mysql():
    stmt = email_service.build_due_outbox_claim_stmt(utcnow(), limit=20)
    compiled = str(stmt.compile(dialect=mysql.dialect()))
    assert "FOR UPDATE SKIP LOCKED" in compiled.upper()


async def test_drain_delivers_once_and_retries_with_backoff(outbox_env, monkeypatch):
    db = outbox_env
    await _configure_smtp(db)
    sent: list[str] = []

    def _ok(config, recipient, subject, text, html):
        sent.append(recipient)

    monkeypatch.setattr(email_service, "_smtp_send", _ok)
    row = await _queue(db)
    assert await email_service.process_due_outbox(db, limit=10) == 1
    await db.refresh(row)
    assert row.status == "sent" and row.sent_at is not None
    assert row.claimed_until is None
    assert sent == ["alice@example.com"]

    # 已发送行不会被第二轮重复投递。
    assert await email_service.process_due_outbox(db, limit=10) == 0
    assert sent == ["alice@example.com"]

    # SMTP 失败 → attempts +1、pending、指数退避、释放租约。
    def _fail(*_args, **_kwargs):
        raise TimeoutError("boom")

    monkeypatch.setattr(email_service, "_smtp_send", _fail)
    retry_row = await _queue(db, "bob@example.com")
    assert await email_service.process_due_outbox(db, limit=10) == 1
    await db.refresh(retry_row)
    assert retry_row.status == "pending"
    assert retry_row.attempts == 1
    assert retry_row.last_error == "smtp_timeout"
    assert retry_row.claimed_until is None
    assert retry_row.next_retry_at > utcnow()

    retry_row.next_retry_at = utcnow() - timedelta(seconds=1)
    await db.commit()
    monkeypatch.setattr(email_service, "_smtp_send", _ok)
    assert await email_service.process_due_outbox(db, limit=10) == 1
    await db.refresh(retry_row)
    assert retry_row.status == "sent" and retry_row.attempts == 2


async def test_no_smtp_config_stays_pending_without_retry_storm(outbox_env, monkeypatch, caplog):
    db = outbox_env  # 平台与组织均未配置 SMTP

    class _Counter:
        def __init__(self) -> None:
            self.count = 0

        def inc(self, amount: int = 1) -> None:
            self.count += amount

    counter = _Counter()
    monkeypatch.setattr(email_service, "EMAIL_OUTBOX_NO_CONFIG_TOTAL", counter)
    smtp_calls: list[str] = []
    monkeypatch.setattr(
        email_service, "_smtp_send", lambda *args, **kwargs: smtp_calls.append("sent")
    )

    row = await _queue(db)
    caplog.set_level(logging.WARNING, logger="app.services.email_service")
    assert await email_service.process_due_outbox(db, limit=10) == 1
    await db.refresh(row)
    assert row.status == "pending"
    assert row.attempts == 0  # 不累加 attempts（无配置不是投递失败）
    assert row.last_error == "smtp_not_configured"
    assert row.claimed_until is None
    assert row.next_retry_at > utcnow()
    assert smtp_calls == []
    assert counter.count >= 1
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]

    # 强制到期后再跑一次：仍保持 pending / attempts 0，不形成错误风暴。
    row.next_retry_at = utcnow() - timedelta(seconds=1)
    await db.commit()
    assert await email_service.process_due_outbox(db, limit=10) == 1
    await db.refresh(row)
    assert row.status == "pending" and row.attempts == 0
    assert counter.count >= 2


async def test_update_lease_condition_rejects_already_claimed_row(outbox_env):
    """F7：领取 UPDATE 自身必须校验租约（仅 SELECT 过滤不够）。"""
    db = outbox_env
    await _configure_smtp(db)
    row = await _queue(db)

    assert await email_service._claim_outbox_row(db, row.id) is True
    # 候选 id 已持有有效租约：条件 UPDATE 必须 rowcount=0。
    claimed = await email_service._claim_outbox_ids(db, [row.id])
    assert claimed == []


async def test_worker_consume_calls_drain_start(monkeypatch):
    """F6：consume() 本身必须接线排空启动（只测 helper 不足以钉住调用点）。"""
    from app.worker import consumer

    calls: list[int] = []

    def _start():
        calls.append(1)
        return

    class _FakeKafkaConsumer:
        def __init__(self, *_args, **_kwargs):
            pass

        async def start(self):
            raise RuntimeError("stop after start")

        async def stop(self):
            return None

    monkeypatch.setattr(consumer, "start_email_outbox_drain", _start)
    monkeypatch.setattr(consumer, "AIOKafkaConsumer", _FakeKafkaConsumer)
    await consumer.consume()
    assert calls == [1]


async def test_worker_entrypoint_starts_outbox_drain(monkeypatch):
    """F6：worker 不进入 lifespan，必须由 consumer 单独启动排空循环。"""
    import asyncio

    from app.worker import consumer

    async def _loop():
        await asyncio.sleep(3600)

    monkeypatch.setattr("app.services.email_service.outbox_drain_loop", _loop)
    monkeypatch.setattr(settings, "EMAIL_OUTBOX_DRAIN_ENABLED", True)
    task = consumer.start_email_outbox_drain()
    assert task is not None and not task.done()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    monkeypatch.setattr(settings, "EMAIL_OUTBOX_DRAIN_ENABLED", False)
    assert consumer.start_email_outbox_drain() is None


async def test_drain_loop_wiring_uses_email_service(monkeypatch):
    from app import bootstrap

    called = AsyncMock()
    monkeypatch.setattr("app.services.email_service.outbox_drain_loop", called)
    await bootstrap.email_outbox_drain_loop()
    called.assert_awaited_once()
    # lifespan 依赖默认绑定该循环，且自动排空默认开启。
    assert "email_outbox_drain_loop" in {
        field.name for field in bootstrap.LifespanDeps.__dataclass_fields__.values()
    }
    assert settings.EMAIL_OUTBOX_DRAIN_ENABLED is True
