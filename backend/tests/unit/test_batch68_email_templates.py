"""批次六十八：SMTP 配置加密/掩码、四语模板 HTML 转义与 outbox 重试。

变异点：HTML 不做转义 → 转义用例红；密码明文落库 → 密文用例红；
发送失败上抛/不落重试状态 → outbox 用例红。
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.core.config import settings
from app.core.database import Base
from app.core.time_utils import utcnow
from app.exceptions import ValidationError
from app.models.organization import Organization
from app.models.user import User
from app.services import email_service


@pytest.fixture
async def email_env(monkeypatch):
    monkeypatch.setattr(settings, "SMTP_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "SMTP_HOST", "")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "")
    monkeypatch.setattr(
        settings, "SMTP_ALLOWED_HOSTS", "smtp.example.com,smtp2.example.com,smtp.test"
    )
    monkeypatch.setattr(settings, "EMAIL_OUTBOX_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(settings, "EMAIL_OUTBOX_RETRY_BASE_SECONDS", 60)
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        user = User(id=1, username="alice", email="alice@example.com", hashed_password="h")
        db.add(user)
        await db.flush()
        org = Organization(id=1, name="Org A", owner_id=user.id)
        db.add(org)
        await db.commit()
        yield db
    await engine.dispose()


def test_four_locale_templates_and_html_escaping():
    hostile = '<img src=x onerror="alert(1)">\nBcc: evil@example.com'
    for locale in ("zh", "en", "ja", "fr"):
        subject, text, body_html = email_service.render_template(
            "password_reset",
            locale,
            {
                "user_name": hostile,
                "action_url": "https://app.example.com/reset?token=abc",
                "expires_minutes": 30,
            },
        )
        # subject 不得被换行注入 header。
        assert "\n" not in subject and "\r" not in subject
        # HTML 必须转义：原始标签不得出现，转义实体必须出现。
        assert "<img src=x" not in body_html
        assert "&lt;img src=x" in body_html
        assert "https://app.example.com/reset?token=abc" in body_html
        # 纯文本保留原值（不是 HTML 上下文）。
        assert hostile.splitlines()[0] in text

    # 邀请模板也要四语且转义组织名/邀请人名。
    for locale in ("zh", "en", "ja", "fr"):
        _, _, body_html = email_service.render_template(
            "org_invitation",
            locale,
            {
                "inviter_name": "<b>admin</b>",
                "org_name": "<script>org</script>",
                "role_label": "member",
                "action_url": "https://app.example.com/accept?token=abc",
                "expires_days": 7,
            },
        )
        assert "<script>" not in body_html
        assert "&lt;script&gt;" in body_html

    # 未知 locale 回退 zh；未知模板抛错。
    subject, _, _ = email_service.render_template("smtp_test", "xx", {"timestamp": "2026-01-01"})
    assert "DocMind" in subject
    with pytest.raises(ValidationError):
        email_service.render_template("nope", "zh", {})


@pytest.mark.asyncio
async def test_smtp_config_encrypted_masked_and_any_configured(email_env, monkeypatch):
    db = email_env
    assert await email_service.any_smtp_configured(db) is False
    row = await email_service.save_smtp_config(
        db,
        1,
        host="smtp.example.com",
        port=465,
        username="mailer",
        password="super-secret-password",
        from_email="noreply@example.com",
        from_name="DocMind",
        use_tls=True,
    )
    await db.commit()
    assert row.smtp_password_encrypted
    assert row.smtp_password_encrypted != "super-secret-password"
    assert "super-secret-password" not in row.smtp_password_encrypted
    assert email_service.decrypt_password(row.smtp_password_encrypted) == "super-secret-password"
    assert await email_service.any_smtp_configured(db) is True

    config = await email_service.resolve_smtp_config(db, 1)
    assert config is not None and config.password == "super-secret-password"
    view = config.masked()
    assert view["password"] == "********"
    assert "super-secret-password" not in str(view)

    # password=None 保留原密文。
    await email_service.save_smtp_config(
        db,
        1,
        host="smtp2.example.com",
        port=587,
        username=None,
        password=None,
        from_email="noreply@example.com",
        from_name=None,
        use_tls=False,
    )
    await db.commit()
    config = await email_service.resolve_smtp_config(db, 1)
    assert config is not None and config.password == "super-secret-password"
    assert config.host == "smtp2.example.com"


@pytest.mark.asyncio
async def test_outbox_failure_is_non_blocking_and_retries(email_env, monkeypatch):
    db = email_env
    await email_service.save_smtp_config(
        db,
        1,
        host="smtp.example.com",
        port=25,
        username=None,
        password=None,
        from_email="noreply@example.com",
        from_name="DocMind",
        use_tls=False,
    )
    await db.commit()

    def _fail(*_args, **_kwargs):
        raise TimeoutError("boom (must not leak)")

    monkeypatch.setattr(email_service, "_smtp_send", _fail)
    # 失败不抛给业务调用方。
    row = await email_service.send_email(
        db,
        organization_id=1,
        recipient="alice@example.com",
        template="password_reset",
        locale="zh",
        context={"user_name": "Alice", "action_url": "https://x", "expires_minutes": 30},
    )
    assert row is not None
    await db.refresh(row)
    assert row.status == "pending"
    assert row.attempts == 1
    assert row.last_error == "smtp_timeout"
    assert row.next_retry_at is not None

    # 到期重试成功 → sent。
    row.next_retry_at = utcnow() - timedelta(seconds=1)
    await db.commit()
    sent: list[str] = []

    def _ok(config, recipient, subject, text, html):
        sent.append(recipient)

    monkeypatch.setattr(email_service, "_smtp_send", _ok)
    attempted = await email_service.process_due_outbox(db, limit=10)
    assert attempted == 1
    await db.refresh(row)
    assert row.status == "sent" and row.sent_at is not None
    assert sent == ["alice@example.com"]

    # 达到最大尝试次数 → failed 且不再自动重试。
    monkeypatch.setattr(email_service, "_smtp_send", _fail)
    failed_row = await email_service.send_email(
        db,
        organization_id=1,
        recipient="bob@example.com",
        template="smtp_test",
        locale="en",
        context={"timestamp": "now"},
    )
    assert failed_row is not None
    await db.refresh(failed_row)
    assert failed_row.status == "pending" and failed_row.attempts == 1
    failed_row.next_retry_at = utcnow() - timedelta(seconds=1)
    await db.commit()
    await email_service.process_due_outbox(db, limit=10)
    await db.refresh(failed_row)
    assert failed_row.status == "failed"
    assert failed_row.attempts == 2
    assert failed_row.next_retry_at is None


@pytest.mark.asyncio
async def test_queue_payload_never_contains_credentials(email_env):
    db = email_env
    row = await email_service.queue_email(
        db,
        organization_id=None,
        recipient="alice@example.com",
        template="org_invitation",
        locale="fr",
        context={
            "inviter_name": "Admin",
            "org_name": "Org",
            "role_label": "membre",
            "action_url": "https://app/accept?token=SECRET-TOKEN-VALUE",
            "expires_days": 7,
        },
    )
    payload = str(row.payload)
    # R2：正文/链接整体加密落库，数据库载荷里不得出现 token 明文。
    assert "SECRET-TOKEN-VALUE" not in payload
    assert "encrypted" in row.payload and row.payload["template"] == "org_invitation"
    decrypted = email_service.decrypt_outbox_payload(row.payload)
    assert "SECRET-TOKEN-VALUE" in decrypted["text"]  # 投递时仍可完整渲染
    assert "SECRET-TOKEN-VALUE" in decrypted["html"]
    # 但 SMTP 密码/密文绝不能进入 outbox。
    assert "smtp_password" not in payload and "password_encrypted" not in payload
    assert row.status == "pending" and row.attempts == 0
    # R4：新行自带 now 重试时间，崩溃后仍可被 process_due_outbox 领取。
    assert row.next_retry_at is not None


@pytest.mark.asyncio
async def test_pending_outbox_with_null_retry_at_is_still_retried(email_env, monkeypatch):
    """R4：历史/崩溃残留的 next_retry_at=NULL pending 行也必须被重试。"""
    db = email_env
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.test")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "noreply@example.com")
    monkeypatch.setattr(settings, "SMTP_PORT", 25)
    row = await email_service.queue_email(
        db,
        organization_id=None,
        recipient="alice@example.com",
        template="smtp_test",
        locale="zh",
        context={"timestamp": "now"},
    )
    # 模拟旧版本/崩溃残留：队列行 next_retry_at 为 NULL。
    row.next_retry_at = None
    await db.commit()

    sent: list[str] = []
    monkeypatch.setattr(
        email_service,
        "_smtp_send",
        lambda config, recipient, subject, text, html: sent.append(recipient),
    )
    attempted = await email_service.process_due_outbox(db, limit=10)
    assert attempted == 1
    await db.refresh(row)
    assert row.status == "sent"
    assert sent == ["alice@example.com"]
