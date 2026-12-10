"""MySQL 10 路并发写稳定性（批次五十八评审 F3）。

默认跳过；本地/CI 显式提供**专用空库**时运行：

    WORKSPACE_MYSQL_TEST_URL=mysql+aiomysql://root:root@localhost:3306/b58_probe \
      python -m pytest tests/unit/test_workspace_mysql_concurrency.py

判别点：死锁 1213/唯一键冲突必须经有界回滚重试收敛；10 路不同路径/同路径同
内容/同路径不同内容全部成功，且 workspace_usage 与 active 行 SUM 一致。
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.core.database import Base
from app.models.chat import ChatSession
from app.models.organization import Organization
from app.models.user import User
from app.models.workspace import WorkspaceFile, WorkspaceObject, WorkspaceUsage
from app.services import workspace_service as ws

_TABLES = [
    Organization.__table__,
    User.__table__,
    ChatSession.__table__,
    WorkspaceFile.__table__,
    WorkspaceUsage.__table__,
    WorkspaceObject.__table__,
]

MYSQL_URL = os.environ.get("WORKSPACE_MYSQL_TEST_URL", "").strip()
pytestmark = pytest.mark.skipif(
    not MYSQL_URL, reason="WORKSPACE_MYSQL_TEST_URL 未设置：跳过 MySQL 并发用例"
)


def _fresh_database_url() -> str:
    """为 TOCTOU 探针创建独立空库（避免依赖前序用例的快照/数据）。"""
    import pymysql
    from sqlalchemy.engine import make_url

    url = make_url(MYSQL_URL)
    db_name = f"b58_ws_race_{uuid.uuid4().hex[:10]}"
    connection = pymysql.connect(
        host=url.host or "localhost",
        user=url.username or "root",
        password=url.password or "",
        port=url.port or 3306,
    )
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"CREATE DATABASE `{db_name}`")
        connection.commit()
    finally:
        connection.close()
    return url.set(database=db_name).render_as_string(hide_password=False)


ORG = 5802
USER = 5802


class FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_object(self, object_name, data, length, content_type="application/octet-stream", **kw):
        self.objects[object_name] = data.read()
        return object_name

    def get_object(self, name):
        payload = self.objects[name]

        class R:
            def read(self):
                return payload

            def close(self):
                return None

            def release_conn(self):
                return None

        return R()

    def copy_object(self, source_object_name=None, target_object_name=None, **kw):
        self.objects[target_object_name] = self.objects[source_object_name]
        return target_object_name

    def remove_object(self, name, bucket_name=None):
        self.objects.pop(name, None)

    def list_objects(self, prefix="", *, max_items=None):
        items = [(k, None) for k in sorted(self.objects) if k.startswith(prefix)]
        return items[:max_items] if max_items is not None else items

    def stat_object(self, name, **kw):
        class S:
            last_modified = None

        return S()


async def test_mysql_ten_way_concurrent_writes_are_stable():
    engine = create_async_engine(MYSQL_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    import app.core.database as db_module

    original_session_local = db_module.AsyncSessionLocal
    db_module.AsyncSessionLocal = maker
    store = FakeStorage()
    ws.minio_client.put_object = store.put_object
    ws.minio_client.get_object = store.get_object
    ws.minio_client.copy_object = store.copy_object
    ws.minio_client.remove_object = store.remove_object
    ws.minio_client.list_objects = store.list_objects
    ws.minio_client.stat_object = store.stat_object

    session_id = f"mysql-probe-{uuid.uuid4().hex[:8]}"
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sc: Base.metadata.create_all(sc, tables=_TABLES))
        async with maker() as db:
            await db.execute(text("SET FOREIGN_KEY_CHECKS=0"))
            await db.execute(
                text(
                    "INSERT INTO organizations (id, name, color, is_private, level, sort_order, owner_id, created_at, updated_at) "
                    "VALUES (:id, 'probe5802', '#18a058', 0, 1, 0, :owner, NOW(), NOW()) "
                    "ON DUPLICATE KEY UPDATE name=name"
                ),
                {"id": ORG, "owner": USER},
            )
            await db.execute(
                text(
                    "INSERT INTO users (id, username, email, hashed_password, organization_id, role, is_active, is_superuser, scim_managed, created_at, updated_at) "
                    "VALUES (:id, 'probe5802', 'probe5802@example.com', 'h', :org, 'user', 1, 0, 0, NOW(), NOW()) "
                    "ON DUPLICATE KEY UPDATE username=username"
                ),
                {"id": USER, "org": ORG},
            )
            await db.execute(
                text(
                    "INSERT INTO chat_sessions (id, user_id, organization_id, title, status, message_count, next_message_seq, created_at, updated_at) "
                    "VALUES (:sid, :uid, :org, 'probe5802', 'ACTIVE', 0, 0, NOW(), NOW())"
                ),
                {"sid": session_id, "uid": USER, "org": ORG},
            )
            await db.execute(text("SET FOREIGN_KEY_CHECKS=1"))
            await db.commit()

        async def _write(path: str, content: bytes) -> None:
            async with maker() as db:
                row = await ws.write_file(
                    db,
                    organization_id=ORG,
                    user_id=USER,
                    session_id=session_id,
                    path=path,
                    content=content,
                )
                await db.commit()
                await db.refresh(row)
                try:
                    await ws.cleanup_replaced_object(db, row)
                    await db.commit()
                except Exception:  # noqa: BLE001
                    await db.rollback()

        async def _scenario(paths):
            return await asyncio.gather(
                *[_write(path, content) for path, content in paths],
                return_exceptions=True,
            )

        for label, paths in (
            ("distinct", [(f"d/{i}.txt", f"v{i}".encode()) for i in range(10)]),
            ("same_content", [("same/content.txt", b"same")] * 10),
            ("same_diff", [("same/racing.txt", f"c{i}".encode()) for i in range(10)]),
        ):
            results = await _scenario(paths)
            errors = [item for item in results if isinstance(item, Exception)]
            assert not errors, f"{label}: {errors[0]!r} cause={errors[0].__cause__!r}"

        async with maker() as db:
            active = (
                await db.execute(
                    select(func.count(WorkspaceFile.id)).where(
                        WorkspaceFile.session_id == session_id,
                        WorkspaceFile.status == "active",
                    )
                )
            ).scalar_one()
            total_bytes = (
                await db.execute(
                    select(func.coalesce(func.sum(WorkspaceFile.size), 0)).where(
                        WorkspaceFile.session_id == session_id,
                        WorkspaceFile.status == "active",
                    )
                )
            ).scalar_one()
            usage = (
                (
                    await db.execute(
                        select(WorkspaceUsage).where(
                            WorkspaceUsage.organization_id == ORG,
                            WorkspaceUsage.session_id == session_id,
                        )
                    )
                )
                .scalars()
                .first()
            )
        assert int(active) == 12
        assert usage is not None
        assert int(usage.total_files) == int(active)
        assert int(usage.total_bytes) == int(total_bytes)
    finally:
        db_module.AsyncSessionLocal = original_session_local
        await engine.dispose()


async def test_mysql_gc_rechecks_reference_after_scan():
    """M2 MySQL 探针：候选扫描后插入 manifest 引用，GC 锁行重数后不得删除。"""
    engine = create_async_engine(_fresh_database_url())
    maker = async_sessionmaker(engine, expire_on_commit=False)
    import app.core.database as db_module

    original_session_local = db_module.AsyncSessionLocal
    db_module.AsyncSessionLocal = maker
    store = FakeStorage()
    ws.minio_client.put_object = store.put_object
    ws.minio_client.get_object = store.get_object
    ws.minio_client.copy_object = store.copy_object
    ws.minio_client.remove_object = store.remove_object
    ws.minio_client.list_objects = store.list_objects
    ws.minio_client.stat_object = store.stat_object

    org, user = 5803, 5803
    session_id = f"mysql-race-{uuid.uuid4().hex[:8]}"
    key = f"workspaces/{org}/{session_id}/race/win"
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sc: Base.metadata.create_all(sc, tables=_TABLES))
        async with maker() as db:
            await db.execute(text("SET FOREIGN_KEY_CHECKS=0"))
            await db.execute(
                text(
                    "INSERT INTO organizations (id, name, color, is_private, level, sort_order, owner_id, created_at, updated_at) "
                    "VALUES (:id, 'probe5803', '#18a058', 0, 1, 0, :owner, NOW(), NOW()) "
                    "ON DUPLICATE KEY UPDATE name=name"
                ),
                {"id": org, "owner": user},
            )
            await db.execute(
                text(
                    "INSERT INTO users (id, username, email, hashed_password, organization_id, role, is_active, is_superuser, scim_managed, created_at, updated_at) "
                    "VALUES (:id, 'probe5803', 'probe5803@example.com', 'h', :org, 'user', 1, 0, 0, NOW(), NOW()) "
                    "ON DUPLICATE KEY UPDATE username=username"
                ),
                {"id": user, "org": org},
            )
            await db.execute(
                text(
                    "INSERT INTO chat_sessions (id, user_id, organization_id, title, status, message_count, next_message_seq, created_at, updated_at) "
                    "VALUES (:sid, :uid, :org, 'probe5803', 'ACTIVE', 0, 0, NOW(), NOW())"
                ),
                {"sid": session_id, "uid": user, "org": org},
            )
            await db.execute(text("SET FOREIGN_KEY_CHECKS=1"))
            await db.commit()
        async with maker() as db:
            isolation = (await db.execute(text("SELECT @@transaction_isolation"))).scalar_one()
            assert str(isolation).upper() == "REPEATABLE-READ"
            store.objects[key] = b"payload"
            db.add(
                WorkspaceObject(
                    object_key_hash=ws.object_key_hash(key),
                    object_name=key,
                    created_at=datetime.now(UTC) - timedelta(days=1),
                    last_touched_at=datetime.now(UTC) - timedelta(days=1),
                )
            )
            await db.commit()

            inserted = {"done": False}

            async def _racing_reference():
                # 候选集可能包含同库其它用例的登记行；只插入一次引用。
                if inserted["done"]:
                    return
                inserted["done"] = True
                async with maker() as other:
                    other.add(
                        WorkspaceFile(
                            id=str(uuid.uuid4()),
                            organization_id=org,
                            user_id=user,
                            session_id=session_id,
                            path="race/winner.txt",
                            size=7,
                            sha256="b" * 64,
                            mime_type="text/plain; charset=utf-8",
                            storage_object_name=key,
                            status="active",
                        )
                    )
                    await other.commit()

            original_hook = ws.gc_before_row_lock
            ws.gc_before_row_lock = _racing_reference
            try:
                result = await ws.purge_orphan_objects(db, grace_seconds=0, limit=5000)
                await db.commit()
                assert "deleted" in result
            finally:
                ws.gc_before_row_lock = original_hook
            assert key in store.objects, "GC 锁行重数必须看到扫描后提交的引用"
    finally:
        db_module.AsyncSessionLocal = original_session_local
        await engine.dispose()
