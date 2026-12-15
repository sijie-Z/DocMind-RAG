"""批次八十 HIGH：MFA 登录审计必须在登录事务提交后写入。

缺陷形态：``authenticate_user`` 写 ``users.last_login_at`` 后再查 MFA 行，
autoflush 对 users 行持有 InnoDB X 锁；``audit_service.log_activity`` 用独立
session 写 ``user_activity_logs``，其 ``user_id`` 外键需要 users 行 S 锁，于是
等待 ``innodb_lock_wait_timeout``（实测 ~50s）后 1205 失败，mfa_login 审计行
丢失。修复：所有登录成功/失败审计都移到提交（或回滚）之后。

本用例用文件型 SQLite + 短 busy timeout 模拟锁竞争：若审计在提交前写，
独立连接 INSERT 会因写锁失败 → mfa_login 行缺失；提交后写则成功。
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.core.config import settings
from app.core.database import Base, get_db
from app.main import app
from app.models.mfa import UserMfa
from app.models.organization import Organization
from app.models.user import User
from app.models.user_audit import UserActivityLog
from app.services import identity_rate_limit
from app.services.auth_service import auth_service
from app.services.mfa_service import mfa_service


class _FakeRedis:
    async def exists(self, _key: str) -> int:
        return 0

    async def get(self, _key: str):
        return None

    async def incr(self, _key: str) -> int:
        return 1

    async def expire(self, _key: str, _seconds: int) -> bool:
        return True

    async def delete(self, _key: str) -> int:
        return 0

    async def setex(self, _key: str, _seconds: int, _value) -> bool:
        return True


@pytest.mark.asyncio
async def test_mfa_login_audit_written_after_commit_without_lock_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "MFA_ENABLED", True)
    identity_rate_limit.reset_caches()
    from app.core import redis as redis_module

    redis_module._holder._client = _FakeRedis()
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'mfa-login.db').as_posix()}",
        connect_args={"timeout": 0.2},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Organization(id=1, name="Org A", owner_id=1))
        session.add(
            User(
                id=10,
                username="alice",
                email="alice@example.com",
                hashed_password=auth_service.hash_password("Password123"),
                organization_id=1,
                is_active=True,
                role="user",
            )
        )
        session.add(
            UserMfa(
                user_id=10,
                secret_encrypted="placeholder",
                enabled_at=datetime.now(UTC),
            )
        )
        await session.commit()

    async def _override_db():
        async with factory() as session:
            yield session

    audit_calls: list[str] = []
    audit_failures: list[str] = []

    async def _audit(user_id, action, **kwargs):
        audit_calls.append(action)
        try:
            async with factory() as session:
                session.add(
                    UserActivityLog(
                        user_id=user_id,
                        action=action,
                        target_type=kwargs.get("target_type"),
                        target_id=kwargs.get("target_id"),
                        detail=kwargs.get("detail"),
                    )
                )
                await session.commit()
        except Exception as exc:  # noqa: BLE001 — 模拟真实审计吞错
            audit_failures.append(f"{action}:{type(exc).__name__}")

    monkeypatch.setattr("app.api.v1.endpoints.auth.audit_service.log_activity", _audit)
    monkeypatch.setattr(mfa_service, "verify_login_code", AsyncMock(return_value=True))
    app.dependency_overrides[get_db] = _override_db
    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        started = time.perf_counter()
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/api/v1/auth/login/json",
                json={"username": "alice", "password": "Password123", "totp_code": "123456"},
            )
        elapsed = time.perf_counter() - started
        assert response.status_code == 200, response.text
        # 真实 InnoDB 行锁等待是 innodb_lock_wait_timeout（~50s）；2s 上限在
        # PR #860 CI 上被 2.11s 的调度抖动误杀。放宽到 5s 仍与 50s 锁等待有
        # 一个数量级区分，同时下方「提交后仍能写入 mfa_login 审计行」的断言
        # 仍是主判别（提交前写会在短 busy timeout 下丢审计）。
        assert elapsed < 5.0, f"MFA 登录耗时 {elapsed:.2f}s（疑似 users 行锁等待）"

        async with factory() as session:
            rows = list(
                (
                    await session.execute(
                        select(UserActivityLog.action).where(
                            UserActivityLog.user_id == 10,
                            UserActivityLog.action == "mfa_login",
                        )
                    )
                ).scalars()
            )
        assert rows == ["mfa_login"], (
            f"mfa_login 审计缺失；calls={audit_calls} failures={audit_failures}"
        )
        assert "mfa_login" in audit_calls
        assert not [item for item in audit_failures if item.startswith("mfa_login")]
    finally:
        app.dependency_overrides.clear()
        redis_module._holder._client = None
        await engine.dispose()
