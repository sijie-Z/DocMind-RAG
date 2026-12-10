"""旧 ``mcp_servers.json`` → DB 070 一次性导入测试。

覆盖：DB 为空才导入；导入后 headers/env 只存 Fernet 密文（可解密）；再次
导入为 0（DB 真源优先）；缺少加密密钥时跳过密钥字段且不落明文。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.agent.mcp import store as mcp_store
from app.agent.mcp.security import decrypt_mapping
from app.core.database import Base
from app.models.mcp import MCPOutboundAudit
from app.models.mcp import MCPServerConfig as Row


async def _make_session():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    return engine, factory


def _write_legacy(path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps({"servers": payload}), encoding="utf-8")


@pytest.mark.asyncio
async def test_legacy_json_import_once_and_encrypted(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet

    from app.core.config import settings

    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", Fernet.generate_key().decode())
    path = tmp_path / "mcp_servers.json"
    _write_legacy(
        path,
        {
            "http_remote": {
                "transport": "http",
                "url": "https://example.com/mcp",
                "headers": {"Authorization": "Bearer super-secret-token"},
                "enabled": True,
            },
            "stdio_remote": {
                "transport": "stdio",
                "command": "python",
                "args": ["server.py"],
                "env": {"GITHUB_TOKEN": "ghp_plaintext"},
                "enabled": False,
            },
        },
    )
    engine, factory = await _make_session()
    try:
        async with factory() as session:
            imported = await mcp_store.import_legacy_json(session, path=str(path))
            assert imported == 2
            rows = list((await session.execute(select(Row))).scalars().all())
            by_name = {row.name: row for row in rows}
            assert by_name["http_remote"].organization_id is None
            assert by_name["http_remote"].enabled is True
            assert by_name["stdio_remote"].enabled is False
            assert "super-secret-token" not in (by_name["http_remote"].headers_encrypted or "")
            assert "ghp_plaintext" not in (by_name["stdio_remote"].env_encrypted or "")
            assert decrypt_mapping(by_name["http_remote"].headers_encrypted) == {
                "Authorization": "Bearer super-secret-token"
            }
            assert decrypt_mapping(by_name["stdio_remote"].env_encrypted) == {
                "GITHUB_TOKEN": "ghp_plaintext"
            }

            # 一次性标记：即使管理员删光所有 server 行，也不会重新导入旧 JSON。
            from sqlalchemy import delete

            await session.execute(delete(Row))
            await session.commit()
            again = await mcp_store.import_legacy_json(session, path=str(path))
            assert again == 0
            count = (await session.execute(select(func.count()).select_from(Row))).scalar_one()
            assert count == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_audit_retention_and_allowlist_parse():
    from datetime import timedelta

    from app.core.time_utils import utcnow

    assert mcp_store.parse_tool_allowlist(None) is None
    assert mcp_store.parse_tool_allowlist('["echo","search"]') == ["echo", "search"]
    assert mcp_store.parse_tool_allowlist("not-json") is None

    engine, factory = await _make_session()
    try:
        async with factory() as session:
            old = utcnow() - timedelta(days=40)
            new = utcnow()
            session.add_all(
                [
                    MCPOutboundAudit(
                        organization_id=1,
                        server_name="s",
                        tool_name="t",
                        status="success",
                        created_at=old,
                    ),
                    MCPOutboundAudit(
                        organization_id=1,
                        server_name="s",
                        tool_name="t",
                        status="success",
                        created_at=new,
                    ),
                ]
            )
            await session.commit()
            removed = await mcp_store.delete_audit_older_than(
                session, utcnow() - timedelta(days=30)
            )
            assert removed == 1
            remaining = (
                await session.execute(select(func.count()).select_from(MCPOutboundAudit))
            ).scalar_one()
            assert remaining == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_legacy_import_without_key_never_stores_plaintext(tmp_path, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", "")
    path = tmp_path / "mcp_servers.json"
    _write_legacy(
        path,
        {
            "with_secret": {
                "transport": "http",
                "url": "https://example.com/mcp",
                "headers": {"Authorization": "Bearer super-secret-token"},
                "enabled": True,
            }
        },
    )
    engine, factory = await _make_session()
    try:
        async with factory() as session:
            imported = await mcp_store.import_legacy_json(session, path=str(path))
            assert imported == 1
            row = (await session.execute(select(Row))).scalars().one()
            assert row.headers_encrypted is None
            assert "super-secret-token" not in (row.headers_encrypted or "")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_org_row_exemptions_sanitized_in_runtime():
    """F1：即使 DB 历史脏行带平台豁免，运行时映射也必须收敛。"""
    engine, factory = await _make_session()
    try:
        async with factory() as session:
            row = Row(
                organization_id=1,
                name="dirty-org-row",
                transport="http",
                url="https://example.com/mcp",
                enabled=True,
                allow_private_network=True,
                verify_tls=False,
            )
            session.add(row)
            await session.commit()
            cfg = mcp_store.row_to_runtime_config(row)
            assert cfg.allow_private_network is False
            assert cfg.verify_tls is True
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_existing_rows_block_import_and_set_marker(tmp_path):
    """DB 已有记录时导入 0 且写一次性标记（删光记录后也不再导入）。"""
    from sqlalchemy import delete

    path = tmp_path / "mcp_servers.json"
    _write_legacy(
        path,
        {"legacy": {"transport": "http", "url": "https://example.com/mcp", "enabled": True}},
    )
    engine, factory = await _make_session()
    try:
        async with factory() as session:
            session.add(
                Row(
                    organization_id=None,
                    name="manual",
                    transport="http",
                    url="https://example.com/mcp",
                    enabled=True,
                )
            )
            await session.commit()
            assert await mcp_store.import_legacy_json(session, path=str(path)) == 0
            await session.execute(delete(Row))
            await session.commit()
            assert await mcp_store.import_legacy_json(session, path=str(path)) == 0
            count = (await session.execute(select(func.count()).select_from(Row))).scalar_one()
            assert count == 0
    finally:
        await engine.dispose()
