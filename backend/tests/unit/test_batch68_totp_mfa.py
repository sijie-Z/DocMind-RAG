"""批次六十八：TOTP 纯函数与 MFA 服务（加密/重放/恢复码）。

判别点：
- RFC 6238 向量一致，±1 窗口生效、±2 拒绝；
- secret 落库为 Fernet 密文（明文不得出现在列值中）；
- 同一 TOTP 码第二次验证被拒绝（重放）；
- 恢复码只存哈希、使用一次即失效。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import time
from datetime import timedelta
from unittest.mock import AsyncMock

import bcrypt
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.core.config import settings
from app.core.database import Base
from app.core.time_utils import utcnow
from app.core.totp import build_otpauth_uri, code_at, generate_secret, verify_code
from app.models.organization import Organization
from app.models.password_reset import PasswordResetToken
from app.models.user import User
from app.services.mfa_service import decrypt_secret, mfa_service
from app.services.password_reset_service import hash_token, password_reset_service


def test_totp_rfc6238_vector_and_window():
    # RFC 6238 附录 B 的公开测试向量。secret 由低熵 ASCII 在运行时编码为
    # Base32，仓库中不保存高熵固定字符串（gitleaks 误报源）；该值不是凭据。
    fake_totp_secret = base64.b32encode(b"12345678901234567890").decode("ascii").rstrip("=")
    assert code_at(fake_totp_secret, 59, digits=8) == "94287082"
    assert code_at(fake_totp_secret, 1111111109, digits=8) == "07081804"

    current = code_at(fake_totp_secret, 1000)
    assert verify_code(fake_totp_secret, current, at_time=1000, window=1) == 1000 // 30
    previous = code_at(fake_totp_secret, 1000 - 30)
    next_code = code_at(fake_totp_secret, 1000 + 30)
    assert verify_code(fake_totp_secret, previous, at_time=1000, window=1) is not None
    assert verify_code(fake_totp_secret, next_code, at_time=1000, window=1) is not None
    assert (
        verify_code(fake_totp_secret, code_at(fake_totp_secret, 1000 - 60), at_time=1000, window=1)
        is None
    )
    assert (
        verify_code(fake_totp_secret, code_at(fake_totp_secret, 1000 + 60), at_time=1000, window=1)
        is None
    )
    assert verify_code(fake_totp_secret, "000000", at_time=1000, window=1) is None


def test_generated_secret_and_uri_are_authenticator_compatible():
    generated_totp_secret = generate_secret()
    assert len(generated_totp_secret) == 32
    uri = build_otpauth_uri(generated_totp_secret, "alice@example.com", issuer="DocMind")
    assert uri.startswith("otpauth://totp/")
    assert f"secret={generated_totp_secret}" in uri
    assert "issuer=DocMind" in uri


@pytest.fixture
async def mfa_env(monkeypatch):
    monkeypatch.setattr(settings, "MFA_ENABLED", True)
    monkeypatch.setattr(settings, "MFA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "MFA_RECOVERY_CODE_COUNT", 10)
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
        org = Organization(id=1, name="org-a", owner_id=user.id)
        db.add(org)
        await db.flush()
        user.organization_id = org.id
        await db.commit()
        yield db, user
    await engine.dispose()


@pytest.mark.asyncio
async def test_secret_encrypted_at_rest_and_replay_rejected(mfa_env):
    db, user = mfa_env
    secret, uri = await mfa_service.enroll(db, user)
    await db.commit()
    row = await mfa_service.get_row(db, user.id)
    assert row is not None
    # 落库必须是密文：明文 secret 不得出现在列值中。
    assert row.secret_encrypted != secret
    assert secret not in row.secret_encrypted
    assert decrypt_secret(row.secret_encrypted) == secret
    assert row.enabled_at is None

    now = time.time()
    activation_code = code_at(secret, now)
    codes = await mfa_service.activate(db, user, activation_code)
    await db.commit()
    assert len(codes) == 10
    row = await mfa_service.get_row(db, user.id)
    assert row is not None and row.enabled_at is not None
    # 恢复码只存哈希：明文不得出现在 JSON 列。
    stored = "".join(str(item) for item in (row.recovery_hashes or []))
    for code in codes:
        assert code.replace("-", "").lower() not in stored.lower()

    # 重放：激活码刚刚用过，同一步再次登录必须拒绝。
    assert await mfa_service.verify_login_code(db, user.id, activation_code) is False
    # 下一窗口可用，且再次重放仍拒绝。
    next_code = code_at(secret, now + 30)
    assert await mfa_service.verify_login_code(db, user.id, next_code) is True
    assert await mfa_service.verify_login_code(db, user.id, next_code) is False


@pytest.mark.asyncio
async def test_recovery_codes_hashed_and_single_use(mfa_env):
    db, user = mfa_env
    secret, _ = await mfa_service.enroll(db, user)
    codes = await mfa_service.activate(db, user, code_at(secret, time.time()))
    await db.commit()

    assert await mfa_service.consume_recovery_code(db, user.id, codes[0]) is True
    # 同一码不可复用。
    assert await mfa_service.consume_recovery_code(db, user.id, codes[0]) is False
    # 其它码仍可用，剩余数量正确。
    status = await mfa_service.status(db, user.id)
    assert status.recovery_codes_remaining == 9
    assert await mfa_service.consume_recovery_code(db, user.id, codes[1]) is True
    assert (await mfa_service.status(db, user.id)).recovery_codes_remaining == 8

    # 重新生成使旧码全部失效。
    regenerated = await mfa_service.regenerate_recovery_codes(db, user.id)
    await db.commit()
    assert await mfa_service.consume_recovery_code(db, user.id, codes[2]) is False
    assert await mfa_service.consume_recovery_code(db, user.id, regenerated[0]) is True


def _normalized_recovery(code: str) -> str:
    return "".join(ch for ch in code.lower() if ch.isalnum())


@pytest.mark.asyncio
async def test_new_recovery_codes_are_128bit_salted_bcrypt(mfa_env):
    """批次七十五 M-05 格式钉死：新码必须 128-bit + 逐码加盐 bcrypt。

    变异（把 `_new_recovery_codes` 改回 ``token_hex(5)`` 且哈希改回无盐
    SHA-256）会同时打破熵、bcrypt 前缀/成本与「不得等于 legacy SHA-256」
    断言 → RED。旧格式仅作为**校验**兼容，绝不能用于新码生成。
    """
    db, user = mfa_env
    secret, _ = await mfa_service.enroll(db, user)
    codes = await mfa_service.activate(db, user, code_at(secret, time.time()))
    await db.commit()

    row = await mfa_service.get_row(db, user.id)
    assert row is not None
    hashes = list(row.recovery_hashes or [])
    assert len(codes) == len(hashes) == settings.MFA_RECOVERY_CODE_COUNT
    assert len({_normalized_recovery(code) for code in codes}) == len(codes)

    legacy_sha256 = {
        hashlib.sha256(_normalized_recovery(code).encode()).hexdigest() for code in codes
    }
    salts: set[str] = set()
    for code, stored in zip(codes, hashes, strict=True):
        normalized = _normalized_recovery(code)
        # 40-bit 旧码是 10 个 hex 字符；新码固定 32 hex chars（128 bit）。
        assert len(normalized) == 32, code
        assert all(ch in "0123456789abcdef" for ch in normalized), code

        assert isinstance(stored, str)
        assert stored.startswith("bcrypt$"), stored
        digest = stored[len("bcrypt$") :]
        assert digest.startswith(("$2a$", "$2b$", "$2y$")), digest
        cost = int(digest.split("$")[2])
        assert cost == settings.MFA_RECOVERY_HASH_ROUNDS
        salt_and_hash = digest.split("$")[3]
        salts.add(salt_and_hash[:22])

        # 不得以旧版无盐 SHA-256 落库，且 bcrypt 能验证明文。
        assert stored not in legacy_sha256
        assert legacy_sha256.isdisjoint(hashes)
        assert bcrypt.checkpw(normalized.encode(), digest.encode())

    assert len(salts) == len(codes), "恢复码必须逐码独立加盐"

    # 重新生成同样必须走新格式（不能只在首次激活时修补）。
    regenerated = await mfa_service.regenerate_recovery_codes(db, user.id)
    await db.commit()
    row = await mfa_service.get_row(db, user.id)
    assert row is not None
    assert len(regenerated) == len(row.recovery_hashes or [])
    assert all(
        isinstance(item, str) and item.startswith("bcrypt$") for item in row.recovery_hashes or []
    )


@pytest.mark.asyncio
async def test_recovery_code_concurrent_double_use_is_atomic(tmp_path, monkeypatch):
    """R6：两个并发请求使用同一恢复码，最多一个成功（条件 UPDATE CAS）。"""
    monkeypatch.setattr(settings, "MFA_ENABLED", True)
    monkeypatch.setattr(settings, "MFA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'mfa-concurrent.db'}",
        connect_args={"check_same_thread": False, "timeout": 10},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        user = User(id=1, username="alice", email="alice@example.com", hashed_password="h")
        db.add(user)
        await db.flush()
        org = Organization(id=1, name="org-a", owner_id=user.id)
        db.add(org)
        await db.flush()
        user.organization_id = org.id
        secret, _uri = await mfa_service.enroll(db, user)
        codes = await mfa_service.activate(db, user, code_at(secret, time.time()))
        await db.commit()

    async def consume_once() -> bool:
        async with factory() as session:
            consumed = await mfa_service.consume_recovery_code(session, 1, codes[0])
            # 登录事务语义：消费成功后由调用方提交；并发成功的行必须先提交，
            # 另一个事务的版本 CAS 才能观察到版本变化。
            await session.commit()
            return consumed

    results = await asyncio.gather(consume_once(), consume_once(), return_exceptions=True)
    assert sorted(results) == [False, True], results

    async with factory() as db:
        status = await mfa_service.status(db, 1)
    assert status.recovery_codes_remaining == 9
    await engine.dispose()


@pytest.mark.asyncio
async def test_recovery_code_version_cas_is_deterministic(tmp_path, monkeypatch):
    """R6 确定性：两个事务先读到同一版本，再并发 CAS；只有一个能成功。

    若把版本条件从 UPDATE 中移除（unconditional mutant），两个事务都会
    rowcount=1 → 本用例红。
    """
    monkeypatch.setattr(settings, "MFA_ENABLED", True)
    monkeypatch.setattr(settings, "MFA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'mfa-cas.db'}",
        connect_args={"check_same_thread": False, "timeout": 10},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        user = User(id=1, username="alice", email="alice@example.com", hashed_password="h")
        db.add(user)
        await db.flush()
        org = Organization(id=1, name="org-a", owner_id=user.id)
        db.add(org)
        await db.flush()
        user.organization_id = org.id
        secret, _uri = await mfa_service.enroll(db, user)
        codes = await mfa_service.activate(db, user, code_at(secret, time.time()))
        await db.commit()

    session_a = factory()
    session_b = factory()
    try:
        row_a = await mfa_service.load_recovery_row(session_a, 1)
        row_b = await mfa_service.load_recovery_row(session_b, 1)
        assert row_a is not None and row_b is not None
        assert row_a.recovery_version == row_b.recovery_version
        candidate = codes[0]
        barrier = asyncio.Barrier(2)

        async def cas(session, row) -> bool:
            await barrier.wait()
            result = await mfa_service.cas_consume_recovery_code(session, row, candidate)
            await session.commit()
            return result

        results = await asyncio.gather(cas(session_a, row_a), cas(session_b, row_b))
        assert sorted(results) == [False, True], results
    finally:
        await session_a.close()
        await session_b.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_authenticate_user_clears_failures_only_without_mfa(mfa_env, monkeypatch):
    """F1/CI：密码成功后仅在无 MFA 行时清计数；MFA 用户留给第二步。

    该路径只做显式 UserMfa 查询，不访问 User 的任何懒加载关系
    （``User.organization`` 等为 lazy="raise"，访问会 MissingGreenlet）。
    """
    db, user = mfa_env
    from app.services.auth_service import auth_service

    monkeypatch.setattr(auth_service, "verify_password", lambda plain, hashed: True)
    clear_mock = AsyncMock()
    monkeypatch.setattr(auth_service, "_clear_login_failures", clear_mock)

    # 无 MFA：密码即完整认证 → 清除失败计数。
    assert await auth_service.authenticate_user(db, user.username, "pw") is user
    assert clear_mock.await_count == 1

    # 启用 MFA 后：密码成功不得清零（否则错误 TOTP 无法累计到锁定）。
    secret, _uri = await mfa_service.enroll(db, user)
    await mfa_service.activate(db, user, code_at(secret, time.time()))
    await db.commit()
    clear_mock.reset_mock()
    assert await auth_service.authenticate_user(db, user.username, "pw") is user
    assert clear_mock.await_count == 0


@pytest.mark.asyncio
async def test_password_reset_token_hashed_expired_and_one_time(mfa_env):
    db, user = mfa_env
    raw = await password_reset_service.create_token(db, user)
    await db.commit()
    row = (
        await db.execute(
            select(PasswordResetToken).where(PasswordResetToken.token_hash == hash_token(raw))
        )
    ).scalar_one()
    # 库里只存哈希，不存明文。
    assert row.token_hash != raw
    assert raw not in row.token_hash

    # 过期令牌不可兑换。
    row.expires_at = utcnow() - timedelta(seconds=1)
    await db.commit()
    assert await password_reset_service.consume_token(db, raw) is None

    # 新令牌一次性：第一次成功，第二次失败。
    fresh = await password_reset_service.create_token(db, user)
    await db.commit()
    assert await password_reset_service.consume_token(db, fresh) is not None
    await db.commit()
    assert await password_reset_service.consume_token(db, fresh) is None
