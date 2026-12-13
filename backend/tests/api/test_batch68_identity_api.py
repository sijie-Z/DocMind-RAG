"""批次六十八 API：MFA 登录挑战/重放/恢复码、密码重置枚举/一次性/撤销会话、
邀请接受/跨组织/重发/撤销、SMTP 掩码/测试发送/失败重试。

全部用 SQLite + dependency_overrides；SMTP 用内存假发送器，不连外网。
"""

from __future__ import annotations

import json
import logging
import re
import statistics
import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import bcrypt
import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.core.time_utils import utcnow
from app.core.totp import code_at
from app.main import app
from app.models.notification_outbox import NotificationOutbox
from app.models.organization import Organization, user_organization
from app.models.organization_settings import OrganizationSettings
from app.models.rbac import (
    ORG_ADMIN_ROLE_NAME,
    Role,
    user_organization_role_association,
)
from app.models.user import User
from app.models.user_audit import UserLoginSession
from app.services import email_service, identity_rate_limit
from app.services.audit_service import audit_service
from app.services.auth_service import auth_service


def _password_hash(password: str = "Password123") -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=4)).decode()


TOKEN_RE = re.compile(r"(?:reset-password|accept-invitation)\?token=([^\s\"'<]+)")


@pytest.fixture
async def batch68_api(monkeypatch):
    monkeypatch.setattr(settings, "MFA_ENABLED", True)
    monkeypatch.setattr(settings, "MFA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "SMTP_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.test")
    monkeypatch.setattr(settings, "SMTP_PORT", 25)
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "noreply@test.local")
    monkeypatch.setattr(settings, "SMTP_FROM_NAME", "DocMind Test")
    monkeypatch.setattr(settings, "SMTP_USE_TLS", False)
    monkeypatch.setattr(
        settings, "SMTP_ALLOWED_HOSTS", "smtp.example.com,smtp.test,smtp2.example.com"
    )
    monkeypatch.setattr(settings, "FRONTEND_URL", "https://app.test")
    monkeypatch.setattr(settings, "PASSWORD_RESET_EMAIL_PER_HOUR", 3)
    identity_rate_limit.reset_caches()
    email_service.reset_caches()

    sent: list[dict] = []
    fail_smtp = {"enabled": False}

    def _fake_smtp(config, recipient, subject, text, html):
        if fail_smtp["enabled"]:
            raise TimeoutError("simulated")
        sent.append({"recipient": recipient, "subject": subject, "text": text, "html": html})

    monkeypatch.setattr(email_service, "_smtp_send", _fake_smtp)
    # forgot-password 改为后台投递；测试里用 AsyncMock 避免后台任务连真实 DB。
    background_delivery = AsyncMock()
    monkeypatch.setattr(email_service, "deliver_outbox_row", background_delivery)
    audit_mock = AsyncMock()
    monkeypatch.setattr(audit_service, "log_activity", audit_mock)

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    password_hash = _password_hash()
    async with factory() as session:
        session.add_all(
            [
                User(
                    id=10,
                    username="alice",
                    email="alice@example.com",
                    hashed_password=password_hash,
                    organization_id=1,
                ),
                User(
                    id=11,
                    username="admin1",
                    email="admin1@example.com",
                    hashed_password=password_hash,
                    organization_id=1,
                ),
                User(
                    id=20,
                    username="bob",
                    email="bob@example.com",
                    hashed_password=password_hash,
                    organization_id=2,
                ),
                User(
                    id=30,
                    username="outsider",
                    email="outsider@example.com",
                    hashed_password=password_hash,
                    organization_id=3,
                ),
                User(
                    id=40,
                    username="newbie",
                    email="newbie@example.com",
                    hashed_password=password_hash,
                    organization_id=None,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                Organization(id=1, name="Org A", owner_id=10),
                Organization(id=2, name="Org B", owner_id=20),
                Organization(id=3, name="Org C", owner_id=30),
            ]
        )
        await session.flush()
        await session.execute(
            user_organization.insert(),
            [
                {"user_id": 10, "organization_id": 1},
                {"user_id": 11, "organization_id": 1},
                {"user_id": 20, "organization_id": 2},
                {"user_id": 30, "organization_id": 3},
            ],
        )
        admin_role = Role(name=ORG_ADMIN_ROLE_NAME, description="组织管理员", is_system_role=False)
        session.add(admin_role)
        await session.flush()
        await session.execute(
            user_organization_role_association.insert(),
            [{"user_id": 11, "organization_id": 1, "role_id": admin_role.id}],
        )
        # 为密码重置撤销会话用例预置一个活跃会话。
        session.add(
            UserLoginSession(
                user_id=10,
                token_hash="deadbeef",
                device_name="test",
                is_active=True,
            )
        )
        await session.commit()

    state = SimpleNamespace(user=None)

    async def _override_db():
        async with factory() as session:
            yield session

    def _override_user():
        return state.user

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield SimpleNamespace(
            client=client,
            state=state,
            factory=factory,
            engine=engine,
            sent=sent,
            audit=audit_mock,
            fail_smtp=fail_smtp,
            password_hash=password_hash,
        )
    app.dependency_overrides.clear()
    await engine.dispose()


async def _user(factory, user_id: int) -> User:
    async with factory() as session:
        return (await session.execute(select(User).where(User.id == user_id))).scalar_one()


async def _enable_mfa(client, state, user: User) -> tuple[str, list[str]]:
    state.user = user
    response = await client.post("/api/v1/auth/mfa/enroll")
    assert response.status_code == 200, response.text
    secret = response.json()["data"]["secret"]
    code = code_at(secret, time.time())
    response = await client.post("/api/v1/auth/mfa/verify", json={"code": code})
    assert response.status_code == 200, response.text
    return secret, response.json()["data"]["recovery_codes"]


async def _latest_payload(factory, template: str) -> dict:
    async with factory() as session:
        row = (
            (
                await session.execute(
                    select(NotificationOutbox)
                    .where(NotificationOutbox.status.in_(("pending", "sent")))
                    .order_by(NotificationOutbox.id.desc())
                    .limit(20)
                )
            )
            .scalars()
            .all()
        )
    for item in row:
        if isinstance(item.payload, dict) and item.payload.get("template") == template:
            decrypted = email_service.decrypt_outbox_payload(item.payload)
            if decrypted:
                return decrypted
    raise AssertionError(f"未找到模板 {template} 的 outbox 行")


async def _raw_outbox_payload(factory, template: str) -> dict:
    """数据库中的原始 outbox payload（用于断言敏感 token 不以明文落库）。"""
    async with factory() as session:
        rows = (
            (
                await session.execute(
                    select(NotificationOutbox).order_by(NotificationOutbox.id.desc()).limit(20)
                )
            )
            .scalars()
            .all()
        )
    for item in rows:
        if isinstance(item.payload, dict) and item.payload.get("template") == template:
            return item.payload
    raise AssertionError(f"未找到模板 {template} 的 outbox 行")


def _wrong_totp_code(secret: str) -> str:
    """挑一个不在当前 ±1 窗口内的 6 位码（避免随机碰撞导致用例偶发失败）。"""
    valid = {code_at(secret, time.time() + offset) for offset in (-30, 0, 30)}
    for candidate in ("000000", "111111", "222222", "123123"):
        if candidate not in valid:
            return candidate
    raise AssertionError("无法构造无效 TOTP 码")


class _FakeRedis:
    """最小异步 Redis 替身：登录失败计数/锁定的确定性测试。"""

    def __init__(self) -> None:
        self.values: dict[str, int] = {}

    async def get(self, key: str):
        return self.values.get(key)

    async def incr(self, key: str) -> int:
        self.values[key] = self.values.get(key, 0) + 1
        return self.values[key]

    async def expire(self, key: str, seconds: int) -> bool:
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.values.pop(key, None) is not None else 0


@pytest.mark.asyncio
async def test_mfa_login_challenge_replay_and_disable(batch68_api):
    client, state, factory = batch68_api.client, batch68_api.state, batch68_api.factory
    alice = await _user(factory, 10)
    secret, recovery_codes = await _enable_mfa(client, state, alice)
    assert len(recovery_codes) == 10

    # 仅密码 → MFA 挑战，不签发 token。
    response = await client.post(
        "/api/v1/auth/login/json",
        json={"username": "alice", "password": "Password123"},
    )
    assert response.status_code == 401
    assert response.json()["error_code"] == "MFA_REQUIRED"
    assert "access_token" not in response.text

    # 错误验证码拒绝。
    response = await client.post(
        "/api/v1/auth/login/json",
        json={"username": "alice", "password": "Password123", "totp_code": "000000"},
    )
    assert response.status_code == 401

    # 正确验证码登录成功。
    future_code = code_at(secret, time.time() + 30)
    response = await client.post(
        "/api/v1/auth/login/json",
        json={"username": "alice", "password": "Password123", "totp_code": future_code},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["access_token"]

    # 重放同一个码 → 拒绝。
    response = await client.post(
        "/api/v1/auth/login/json",
        json={"username": "alice", "password": "Password123", "totp_code": future_code},
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_mfa_disable_requires_password_and_totp(batch68_api):
    client, state, factory = batch68_api.client, batch68_api.state, batch68_api.factory
    alice = await _user(factory, 10)
    secret, _codes = await _enable_mfa(client, state, alice)
    state.user = alice
    code = code_at(secret, time.time() + 30)

    # 密码错误 → 400（且不消费 TOTP）。
    response = await client.post(
        "/api/v1/auth/mfa/disable",
        json={"password": "WrongPassword", "code": code},
    )
    assert response.status_code == 400
    response = await client.post(
        "/api/v1/auth/mfa/disable",
        json={"password": "Password123", "code": code},
    )
    assert response.status_code == 200, response.text
    # 关闭后无验证码可直接登录。
    response = await client.post(
        "/api/v1/auth/login/json",
        json={"username": "alice", "password": "Password123"},
    )
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_mfa_full_success_clears_failure_counter(batch68_api, monkeypatch):
    """失败计数只在「密码 + MFA」完整成功后清除（F1）。"""
    client, state, factory = batch68_api.client, batch68_api.state, batch68_api.factory
    fake_redis = _FakeRedis()
    monkeypatch.setattr("app.core.redis.redis_client", fake_redis)
    alice = await _user(factory, 10)
    secret, _codes = await _enable_mfa(client, state, alice)
    wrong_code = _wrong_totp_code(secret)

    for _ in range(4):
        response = await client.post(
            "/api/v1/auth/login/json",
            json={
                "username": "alice",
                "password": "Password123",
                "totp_code": wrong_code,
            },
        )
        assert response.status_code == 401
    assert fake_redis.values.get("login:fail:alice") == 4

    response = await client.post(
        "/api/v1/auth/login/json",
        json={
            "username": "alice",
            "password": "Password123",
            "totp_code": code_at(secret, time.time() + 30),
        },
    )
    assert response.status_code == 200, response.text
    assert "login:fail:alice" not in fake_redis.values


@pytest.mark.asyncio
async def test_mfa_wrong_totp_reaches_lockout_after_five_failures(batch68_api, monkeypatch):
    """密码正确 + 连续 5 次错误 TOTP → 账号锁定（不再被密码成功清零）。"""
    client, state, factory = batch68_api.client, batch68_api.state, batch68_api.factory
    fake_redis = _FakeRedis()
    monkeypatch.setattr("app.core.redis.redis_client", fake_redis)
    alice = await _user(factory, 10)
    secret, _codes = await _enable_mfa(client, state, alice)
    wrong_code = _wrong_totp_code(secret)

    for attempt in range(5):
        response = await client.post(
            "/api/v1/auth/login/json",
            json={
                "username": "alice",
                "password": "Password123",
                "totp_code": wrong_code,
            },
        )
        assert response.status_code == 401
        if attempt < 4:
            assert response.json()["error_code"] != "ACCOUNT_LOCKED"
    assert fake_redis.values.get("login:fail:alice") == 5
    # 第 5 次失败即达到阈值（_record_login_failure 当次抛锁定）。
    assert response.json()["error_code"] == "ACCOUNT_LOCKED"

    # 后续即使密码正确也先被锁定检查拦下。
    response = await client.post(
        "/api/v1/auth/login/json",
        json={
            "username": "alice",
            "password": "Password123",
            "totp_code": _wrong_totp_code(secret),
        },
    )
    assert response.status_code == 401
    assert response.json()["error_code"] == "ACCOUNT_LOCKED"


@pytest.mark.asyncio
async def test_login_lockout_shared_across_username_case_variants(batch68_api, monkeypatch):
    """R14：MySQL 用户名大小写不敏感，锁定期计数也必须大小写归一。"""
    client, state, factory = batch68_api.client, batch68_api.state, batch68_api.factory
    fake_redis = _FakeRedis()
    monkeypatch.setattr("app.core.redis.redis_client", fake_redis)
    alice = await _user(factory, 10)
    secret, _codes = await _enable_mfa(client, state, alice)
    wrong_code = _wrong_totp_code(secret)

    variants = ("alice", "Alice", "ALICE", "aLiCe", "alIce")
    for index, username in enumerate(variants):
        response = await client.post(
            "/api/v1/auth/login/json",
            json={
                "username": username,
                "password": "Password123",
                "totp_code": wrong_code,
            },
        )
        assert response.status_code == 401
        if index < 4:
            assert response.json()["error_code"] != "ACCOUNT_LOCKED"
    # 所有大小写变体共享同一个计数键，达到阈值即锁定。
    assert fake_redis.values.get("login:fail:alice") == 5
    assert response.json()["error_code"] == "ACCOUNT_LOCKED"


@pytest.mark.asyncio
async def test_mfa_recovery_code_single_use_and_regenerate(batch68_api):
    client, state, factory = batch68_api.client, batch68_api.state, batch68_api.factory
    alice = await _user(factory, 10)
    secret, codes = await _enable_mfa(client, state, alice)

    response = await client.post(
        "/api/v1/auth/login/json",
        json={
            "username": "alice",
            "password": "Password123",
            "recovery_code": codes[0],
        },
    )
    assert response.status_code == 200, response.text
    # 同一恢复码不可复用。
    response = await client.post(
        "/api/v1/auth/login/json",
        json={
            "username": "alice",
            "password": "Password123",
            "recovery_code": codes[0],
        },
    )
    assert response.status_code == 401

    # 重新生成需要密码 + TOTP（使用新窗口避免重放）。
    state.user = alice
    response = await client.post(
        "/api/v1/auth/mfa/recovery-codes/regenerate",
        json={"password": "Password123", "code": code_at(secret, time.time() + 30)},
    )
    assert response.status_code == 200, response.text
    new_codes = response.json()["data"]["recovery_codes"]
    assert set(new_codes).isdisjoint(set(codes))


@pytest.mark.asyncio
async def test_password_reset_constant_response_one_time_and_session_revoked(
    batch68_api, monkeypatch
):
    client, factory = batch68_api.client, batch68_api.factory
    existing = await client.post(
        "/api/v1/auth/forgot-password", json={"email": "alice@example.com"}
    )
    missing = await client.post(
        "/api/v1/auth/forgot-password", json={"email": "nobody@example.com"}
    )
    # 恒定响应：状态码与 body 完全一致（防用户枚举）。
    assert existing.status_code == 200
    assert missing.status_code == 200
    assert existing.json() == missing.json()

    payload = await _latest_payload(factory, "password_reset")
    match = TOKEN_RE.search(payload["text"])
    assert match is not None, payload["text"]
    token = match.group(1)
    # R2：outbox 落库载荷整体加密，数据库里不得出现重置 token 明文。
    raw_payload = await _raw_outbox_payload(factory, "password_reset")
    assert token not in json.dumps(raw_payload, ensure_ascii=False)
    assert "encrypted" in raw_payload

    # 用真实登录会话拿 refresh token；重置后该会话必须被撤销。
    login_response = await client.post(
        "/api/v1/auth/login/json",
        json={"username": "alice", "password": "Password123"},
    )
    assert login_response.status_code == 200, login_response.text
    old_refresh = login_response.json()["data"]["refresh_token"]
    # 测试环境 Redis 不可用：吊销黑名单查询显式放行，让流程走到会话校验。
    monkeypatch.setattr(auth_service, "is_token_blacklisted", AsyncMock(return_value=False))

    response = await client.post(
        "/api/v1/auth/reset-password",
        json={"token": token, "new_password": "NewPassword123"},
    )
    assert response.status_code == 200, response.text
    response = await client.post("/api/v1/auth/refresh", json={"refresh_token": old_refresh})
    assert response.status_code == 401
    assert "失效" in response.json()["message"]
    # 令牌一次性。
    response = await client.post(
        "/api/v1/auth/reset-password",
        json={"token": token, "new_password": "AnotherPassword123"},
    )
    assert response.status_code == 400

    async with factory() as session:
        session_rows = (
            (await session.execute(select(UserLoginSession).where(UserLoginSession.user_id == 10)))
            .scalars()
            .all()
        )
        assert session_rows and all(row.is_active is False for row in session_rows)
    # 旧密码失效，新密码可登录。
    response = await client.post(
        "/api/v1/auth/login/json",
        json={"username": "alice", "password": "Password123"},
    )
    assert response.status_code in (401, 400)
    response = await client.post(
        "/api/v1/auth/login/json",
        json={"username": "alice", "password": "NewPassword123"},
    )
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_forgot_password_smtp_unconfigured_and_rate_limit(batch68_api, monkeypatch):
    client = batch68_api.client
    monkeypatch.setattr(settings, "SMTP_HOST", "")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "")

    # 固定窗口键包含 `now // 3600`。若请求恰好跨整点，计数会落到新窗口，
    # 使「第 4 次必 429」偶发失效（CI 曾出现 200 != 429）。冻结限流时钟到
    # 窗口中部，并用每次运行唯一的邮箱作为 key，避免跨测试/跨 worker 的
    # Redis/内存桶残留。IP 维度与本用例无关，设为高上限隔离。
    class _FrozenClock:
        @staticmethod
        def time() -> float:
            return 1_800_001_234.0  # 非整点边界（1_800_000_000 为整点）

    monkeypatch.setattr(identity_rate_limit, "time", _FrozenClock)
    monkeypatch.setattr(settings, "PASSWORD_RESET_IP_PER_HOUR", 1000)

    smtp_missing_email = f"smtp-missing-{uuid.uuid4().hex}@example.com"
    response = await client.post("/api/v1/auth/forgot-password", json={"email": smtp_missing_email})
    assert response.status_code == 503
    assert response.json()["error_code"] == "SMTP_NOT_CONFIGURED"

    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.test")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "noreply@test.local")
    # 503 阶段消费的邮箱桶与限流阶段无关：换唯一邮箱从 0 开始计数。
    rate_limit_email = f"rate-limit-{uuid.uuid4().hex}@example.com"
    identity_rate_limit.reset_caches()
    for _ in range(3):
        response = await client.post(
            "/api/v1/auth/forgot-password", json={"email": rate_limit_email}
        )
        assert response.status_code == 200
    response = await client.post("/api/v1/auth/forgot-password", json={"email": rate_limit_email})
    assert response.status_code == 429


@pytest.mark.asyncio
async def test_invitations_resend_cross_org_accept_and_revoke(batch68_api):
    client, state, factory = batch68_api.client, batch68_api.state, batch68_api.factory
    admin = await _user(factory, 11)
    state.user = admin
    response = await client.post(
        "/api/v1/organizations/1/invitations",
        json={"email": "newbie@example.com", "role": "member"},
    )
    assert response.status_code == 200, response.text
    invitation_id = response.json()["data"]["id"]
    # 重复邀请幂等：同一行重发且生成新 token。
    response = await client.post(
        "/api/v1/organizations/1/invitations",
        json={"email": "newbie@example.com", "role": "member"},
    )
    assert response.status_code == 200
    assert response.json()["data"]["id"] == invitation_id
    payload = await _latest_payload(factory, "org_invitation")
    match = TOKEN_RE.search(payload["text"])
    assert match is not None
    token = match.group(1)
    # R2：邀请 token 同样不得以明文落库。
    raw_payload = await _raw_outbox_payload(factory, "org_invitation")
    assert token not in json.dumps(raw_payload, ensure_ascii=False)
    assert "encrypted" in raw_payload

    # 跨组织/非本人邮箱接受 → 同一句泛化错误（不泄露邀请存在性）。
    outsider = await _user(factory, 30)
    state.user = outsider
    response = await client.post("/api/v1/auth/invitations/accept", json={"token": token})
    assert response.status_code == 400
    assert response.json()["message"] == "邀请无效或已过期"

    newbie = await _user(factory, 40)
    state.user = newbie
    response = await client.post("/api/v1/auth/invitations/accept", json={"token": token})
    assert response.status_code == 200, response.text
    async with factory() as session:
        membership = (
            await session.execute(
                select(user_organization.c.user_id).where(
                    user_organization.c.user_id == 40,
                    user_organization.c.organization_id == 1,
                )
            )
        ).scalar_one_or_none()
    assert membership == 40

    # 已接受后重复接受 → 泛化错误。
    response = await client.post("/api/v1/auth/invitations/accept", json={"token": token})
    assert response.status_code == 400

    # 撤销未接受的邀请；列表不返回 token_hash。
    state.user = admin
    response = await client.post(
        "/api/v1/organizations/1/invitations",
        json={"email": "outsider@example.com", "role": "admin"},
    )
    assert response.status_code == 200
    revoke_id = response.json()["data"]["id"]
    response = await client.delete(f"/api/v1/organizations/1/invitations/{revoke_id}")
    assert response.status_code == 200
    response = await client.get("/api/v1/organizations/1/invitations")
    assert response.status_code == 200
    items = response.json()["data"]["items"]
    assert all("token_hash" not in item for item in items)
    assert any(item["id"] == revoke_id and item["status"] == "revoked" for item in items)


@pytest.mark.asyncio
async def test_invitation_admin_only_and_email_failure_non_blocking(batch68_api):
    client, state, factory = batch68_api.client, batch68_api.state, batch68_api.factory
    alice = await _user(factory, 10)
    state.user = alice
    response = await client.post(
        "/api/v1/organizations/1/invitations",
        json={"email": "newbie@example.com", "role": "member"},
    )
    assert response.status_code == 403

    admin = await _user(factory, 11)
    state.user = admin
    batch68_api.fail_smtp["enabled"] = True
    response = await client.post(
        "/api/v1/organizations/1/invitations",
        json={"email": "newbie@example.com", "role": "member"},
    )
    assert response.status_code == 200, response.text
    async with factory() as session:
        outbox = (
            await session.execute(
                select(NotificationOutbox).order_by(NotificationOutbox.id.desc()).limit(1)
            )
        ).scalar_one()
        assert outbox.status == "pending" and outbox.attempts == 1
        assert outbox.last_error == "smtp_timeout"
        outbox.next_retry_at = utcnow().replace(year=2000)
        await session.commit()
        outbox_id = outbox.id

    batch68_api.fail_smtp["enabled"] = False
    response = await client.post("/api/v1/organizations/1/notification-outbox/retry?limit=10")
    assert response.status_code == 200, response.text
    async with factory() as session:
        outbox = (
            await session.execute(
                select(NotificationOutbox).where(NotificationOutbox.id == outbox_id)
            )
        ).scalar_one()
        assert outbox.status == "sent"


@pytest.mark.asyncio
async def test_logs_never_contain_secrets_recovery_codes_or_tokens(batch68_api, caplog):
    """MFA secret/恢复码、重置 token、邀请 token、SMTP 密码都不得进入日志。

    变异：任一服务在 logger 中输出这些值 → 本用例红（见变异脚本
    log_mfa_secret / log_recovery_codes / log_reset_token）。
    """
    caplog.set_level(logging.INFO)

    client, state, factory = batch68_api.client, batch68_api.state, batch68_api.factory

    alice = await _user(factory, 10)
    secret, recovery_codes = await _enable_mfa(client, state, alice)
    # 登录（TOTP）与恢复码登录均覆盖日志路径。
    response = await client.post(
        "/api/v1/auth/login/json",
        json={
            "username": "alice",
            "password": "Password123",
            "totp_code": code_at(secret, time.time() + 30),
        },
    )
    assert response.status_code == 200, response.text
    response = await client.post(
        "/api/v1/auth/login/json",
        json={
            "username": "alice",
            "password": "Password123",
            "recovery_code": recovery_codes[1],
        },
    )
    assert response.status_code == 200, response.text

    response = await client.post(
        "/api/v1/auth/forgot-password", json={"email": "alice@example.com"}
    )
    assert response.status_code == 200
    reset_payload = await _latest_payload(factory, "password_reset")
    reset_match = TOKEN_RE.search(reset_payload["text"])
    assert reset_match is not None
    reset_token = reset_match.group(1)
    response = await client.post(
        "/api/v1/auth/reset-password",
        json={"token": reset_token, "new_password": "NewPassword123"},
    )
    assert response.status_code == 200, response.text

    admin = await _user(factory, 11)
    state.user = admin
    response = await client.post(
        "/api/v1/organizations/1/invitations",
        json={"email": "newbie@example.com", "role": "member"},
    )
    assert response.status_code == 200, response.text
    invite_payload = await _latest_payload(factory, "org_invitation")
    invite_match = TOKEN_RE.search(invite_payload["text"])
    assert invite_match is not None
    invite_token = invite_match.group(1)

    smtp_password = "smtp-super-secret-123"
    response = await client.put(
        "/api/v1/organizations/1/smtp",
        json={
            "host": "smtp.example.com",
            "port": 587,
            "username": "mailer",
            "password": smtp_password,
            "from_email": "noreply@example.com",
            "from_name": "DocMind",
            "use_tls": True,
        },
    )
    assert response.status_code == 200, response.text
    response = await client.post(
        "/api/v1/organizations/1/smtp/test", json={"recipient": "admin1@example.com"}
    )
    assert response.status_code == 200, response.text

    forbidden = [secret, *recovery_codes, reset_token, invite_token, smtp_password]
    # 只检查应用自身日志（app.*）：SQLite 驱动在 DEBUG 下会打印 SQL 参数，
    # 那是第三方驱动的调试输出，生产默认不开启（SQL_ECHO=false）。
    app_log_text = "\n".join(
        record.getMessage() for record in caplog.records if record.name.startswith("app.")
    )
    assert app_log_text, "应捕获到应用日志"
    for value in forbidden:
        assert value not in app_log_text, "敏感值出现在应用日志中"


@pytest.mark.asyncio
async def test_forgot_password_timing_bounded(batch68_api, monkeypatch):
    """存在/不存在账号的响应时间差有界（固定下限 + 邮箱后台投递，不 flaky）。"""
    client = batch68_api.client
    monkeypatch.setattr(settings, "PASSWORD_RESET_EMAIL_PER_HOUR", 1000)
    monkeypatch.setattr(settings, "PASSWORD_RESET_IP_PER_HOUR", 1000)
    monkeypatch.setattr(settings, "PASSWORD_RESET_MIN_RESPONSE_SECONDS", 0.05)
    identity_rate_limit.reset_caches()

    async def _post(email: str) -> float:
        started = time.perf_counter()
        response = await client.post("/api/v1/auth/forgot-password", json={"email": email})
        elapsed = time.perf_counter() - started
        assert response.status_code == 200
        return elapsed

    # 预热：排除首次依赖/连接建立的开销。
    await _post("alice@example.com")
    await _post("nobody@example.com")

    existing: list[float] = []
    missing: list[float] = []
    for _ in range(5):
        existing.append(await _post("alice@example.com"))
        missing.append(await _post("nobody@example.com"))

    median_existing = statistics.median(existing)
    median_missing = statistics.median(missing)
    # 两条路径都被补足到同一 50ms 下限；差异应远小于网络/调度噪声阈值。
    assert median_existing >= 0.02 and median_missing >= 0.02
    assert abs(median_existing - median_missing) <= 0.15, (
        f"exists={median_existing:.3f}s missing={median_missing:.3f}s"
    )


@pytest.mark.asyncio
async def test_smtp_host_ssrf_rejected(batch68_api, monkeypatch):
    """R5：管理员配置的 SMTP 主机不得指向本机/私网/云元数据地址。"""
    client, state, factory = batch68_api.client, batch68_api.state, batch68_api.factory
    admin = await _user(factory, 11)
    state.user = admin

    def _put(host: str):
        return client.put(
            "/api/v1/organizations/1/smtp",
            json={
                "host": host,
                "port": 587,
                "username": "mailer",
                "password": "secret",
                "from_email": "noreply@example.com",
                "from_name": "DocMind",
                "use_tls": True,
            },
        )

    for host in ("127.0.0.1", "localhost", "metadata.google.internal", "169.254.169.254"):
        response = await _put(host)
        assert response.status_code == 400, (host, response.text)

    # 域名解析到私网 IP 同样拒绝（DNS 校验，不只是字面量 IP）。
    def _private_getaddrinfo(*_args, **_kwargs):
        return [(2, 1, 6, "", ("10.0.0.7", 0))]

    monkeypatch.setattr(email_service.socket, "getaddrinfo", _private_getaddrinfo)
    response = await _put("internal.example.com")
    assert response.status_code == 400
    assert "私网" in response.json()["message"] or "保留" in response.json()["message"]


@pytest.mark.asyncio
async def test_smtp_settings_masking_test_send_and_permissions(batch68_api):
    client, state, factory = batch68_api.client, batch68_api.state, batch68_api.factory
    admin = await _user(factory, 11)
    state.user = admin
    response = await client.put(
        "/api/v1/organizations/1/smtp",
        json={
            "host": "smtp.example.com",
            "port": 465,
            "username": "mailer",
            "password": "smtp-secret-password",
            "from_email": "noreply@example.com",
            "from_name": "DocMind",
            "use_tls": True,
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["password"] == "********"
    assert "smtp-secret-password" not in response.text
    async with factory() as session:
        row = (
            await session.execute(
                select(OrganizationSettings).where(OrganizationSettings.organization_id == 1)
            )
        ).scalar_one()
        assert row.smtp_password_encrypted != "smtp-secret-password"
        assert "smtp-secret-password" not in (row.smtp_password_encrypted or "")

    response = await client.get("/api/v1/organizations/1/smtp")
    assert response.status_code == 200
    assert response.json()["data"]["password"] == "********"

    response = await client.post(
        "/api/v1/organizations/1/smtp/test", json={"recipient": "admin1@example.com"}
    )
    assert response.status_code == 200, response.text
    assert batch68_api.sent[-1]["recipient"] == "admin1@example.com"

    alice = await _user(factory, 10)
    state.user = alice
    response = await client.get("/api/v1/organizations/1/smtp")
    assert response.status_code == 403
