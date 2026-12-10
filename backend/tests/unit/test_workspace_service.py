"""会话工作区服务（批次五十八）：路径/隔离/配额/原子性/TTL/会话删除。

判别点（每个用例标题写出变异点）：
- 去掉路径 canonicalize 的前缀/`..`/编码检查 → 穿越用例红；
- 去掉 organization/user/session 任一作用域条件 → 跨租户用例红；
- 去掉配额检查 → 配额用例红；
- 写入失败不清理对象 → 原子失败用例红；
- reaper 删除仍被引用的对象 → 引用保护用例红；
- 会话删除不释放用量 → 会话钩子用例红。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.core.database import Base
from app.exceptions import ConflictError, NotFoundError, PayloadTooLargeError
from app.models.chat import ChatSession
from app.models.organization import Organization
from app.models.user import User
from app.models.workspace import WorkspaceFile, WorkspaceObject
from app.services import workspace_service as ws

ORG = 1
OTHER_ORG = 2
USER = 11
OTHER_USER = 12
OTHER_ORG_USER = 21
SESSION = "sess-1"
SESSION_SAME_ORG_OTHER_USER = "sess-2"
SESSION_OTHER_ORG = "sess-3"


class FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.last_modified: dict[str, object] = {}

    def put_object(
        self, object_name, data, length, content_type="application/octet-stream", **kwargs
    ):
        self.objects[object_name] = data.read()
        return object_name

    def get_object(self, object_name):
        if object_name not in self.objects:
            raise KeyError(object_name)
        storage = self.objects

        class _Response:
            def read(self):
                return storage[object_name]

            def close(self):
                return None

            def release_conn(self):
                return None

        return _Response()

    def copy_object(self, source_object_name=None, target_object_name=None, **kwargs):
        source = source_object_name or kwargs.get("source_object_name")
        target = target_object_name or kwargs.get("target_object_name")
        self.objects[target] = self.objects[source]
        return target

    def remove_object(self, object_name, bucket_name=None):
        self.objects.pop(object_name, None)

    def list_objects(self, prefix="", *, max_items=None):
        items = [
            (key, self.last_modified.get(key))
            for key in sorted(self.objects)
            if key.startswith(prefix)
        ]
        return items[:max_items] if max_items is not None else items

    def stat_object(self, object_name, **kwargs):
        if object_name not in self.objects:
            raise KeyError(object_name)

        class _Stat:
            last_modified = self.last_modified.get(object_name)

        return _Stat()


@pytest.fixture
async def factory(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'workspace.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add(Organization(id=ORG, name="Org", owner_id=USER))
        db.add(Organization(id=OTHER_ORG, name="Other", owner_id=OTHER_ORG_USER))
        for uid, org, name in (
            (USER, ORG, "u1"),
            (OTHER_USER, ORG, "u2"),
            (OTHER_ORG_USER, OTHER_ORG, "u3"),
        ):
            db.add(
                User(
                    id=uid,
                    username=name,
                    email=f"{name}@example.com",
                    hashed_password="h",
                    organization_id=org,
                )
            )
        db.add(ChatSession(id=SESSION, user_id=USER, organization_id=ORG, title="s1"))
        db.add(
            ChatSession(
                id=SESSION_SAME_ORG_OTHER_USER,
                user_id=OTHER_USER,
                organization_id=ORG,
                title="s2",
            )
        )
        db.add(
            ChatSession(
                id=SESSION_OTHER_ORG,
                user_id=OTHER_ORG_USER,
                organization_id=OTHER_ORG,
                title="s3",
            )
        )
        await db.commit()
    import app.core.database as db_module

    monkeypatch.setattr(db_module, "AsyncSessionLocal", maker)
    yield maker
    await engine.dispose()


@pytest.fixture(autouse=True)
def fake_storage(monkeypatch):
    storage = FakeStorage()
    monkeypatch.setattr(ws.minio_client, "put_object", storage.put_object)
    monkeypatch.setattr(ws.minio_client, "get_object", storage.get_object)
    monkeypatch.setattr(ws.minio_client, "copy_object", storage.copy_object)
    monkeypatch.setattr(ws.minio_client, "remove_object", storage.remove_object)
    monkeypatch.setattr(ws.minio_client, "list_objects", storage.list_objects)
    monkeypatch.setattr(ws.minio_client, "stat_object", storage.stat_object)
    return storage


@pytest.fixture(autouse=True)
def reset_limits(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "WORKSPACE_ENABLED", True)
    monkeypatch.setattr(settings, "WORKSPACE_MAX_FILE_BYTES", 10 * 1024 * 1024)
    monkeypatch.setattr(settings, "WORKSPACE_MAX_FILES_PER_SESSION", 500)
    monkeypatch.setattr(settings, "WORKSPACE_MAX_BYTES_PER_SESSION", 100 * 1024 * 1024)
    monkeypatch.setattr(settings, "WORKSPACE_MAX_FILES_PER_ORG", 20000)
    monkeypatch.setattr(settings, "WORKSPACE_MAX_BYTES_PER_ORG", 2 * 1024 * 1024 * 1024)
    monkeypatch.setattr(settings, "WORKSPACE_TTL_DAYS", 30)
    monkeypatch.setattr(settings, "WORKSPACE_REAPER_BATCH_SIZE", 100)
    monkeypatch.setattr(settings, "WORKSPACE_ORPHAN_GRACE_SECONDS", 0)
    monkeypatch.setattr(settings, "WORKSPACE_WRITE_RETRY_ATTEMPTS", 3)


async def _write(db, path, content=b"hello", **kwargs):
    return await ws.write_file(
        db,
        organization_id=kwargs.pop("organization_id", ORG),
        user_id=kwargs.pop("user_id", USER),
        session_id=kwargs.pop("session_id", SESSION),
        path=path,
        content=content,
        **kwargs,
    )


async def test_write_list_read_roundtrip_and_usage(factory, fake_storage):
    async with factory() as db:
        row = await _write(db, "reports/q3.md", b"# Q3")
        await db.commit()
        assert row.path == "reports/q3.md"
        assert row.storage_object_name.startswith(f"workspaces/{ORG}/{SESSION}/reports/q3.md/")
        assert fake_storage.objects

        rows, usage = await ws.list_files(db, organization_id=ORG, user_id=USER, session_id=SESSION)
        assert [item.path for item in rows] == ["reports/q3.md"]
        assert usage["session"]["bytes"] == 4
        assert usage["session"]["files"] == 1
        assert usage["organization"]["bytes"] == 4

        _, payload = await ws.read_file(
            db, organization_id=ORG, user_id=USER, session_id=SESSION, path="reports/q3.md"
        )
        assert payload == b"# Q3"

        # 覆盖写：计数按增量更新（不是叠加），对象 key 随内容变化。
        old_key = row.storage_object_name
        row2 = await _write(db, "reports/q3.md", b"# Q3 v2 longer")
        await db.commit()
        assert row2.id == row.id
        assert row2.storage_object_name != old_key
        usage = await ws.get_usage(db, organization_id=ORG, session_id=SESSION)
        assert usage["session"]["bytes"] == len(b"# Q3 v2 longer")
        assert usage["session"]["files"] == 1


@pytest.mark.parametrize(
    "bad",
    [
        "../escape.txt",
        "a/../../escape.txt",
        "/etc/passwd",
        "C:/Windows/system32",
        "a\\b.txt",
        "a//b.txt",
        "a/./b.txt",
        "a/../b.txt",
        "%2e%2e/escape.txt",
        "a%2fb",  # 单次解码成 a/b 是合法规范化；见下方专门断言
        "a%252fb",  # 二次编码 → 拒绝
        "nul\x00byte",
        "trailing ",
        "a/",
    ],
)
async def test_path_traversal_absolute_and_encoded_rejected(factory, bad):
    if bad == "a%2fb":
        # 单次编码解码为 a/b：规范化接受，但拼接后仍不得逃出会话前缀。
        assert ws.canonicalize_path(bad) == "a/b"
        return
    with pytest.raises(ws.WorkspacePathError):
        ws.canonicalize_path(bad)


async def test_invalid_path_on_write_creates_no_row(factory, fake_storage):
    async with factory() as db:
        with pytest.raises(ws.WorkspacePathError):
            await _write(db, "../../etc/passwd", b"x")
        await db.rollback()
        assert fake_storage.objects == {}
        count = (
            (await db.execute(select(WorkspaceFile).where(WorkspaceFile.session_id == SESSION)))
            .scalars()
            .all()
        )
        assert count == []
        usage = await ws.get_usage(db, organization_id=ORG, session_id=SESSION)
        assert usage["session"]["files"] == 0


async def test_cross_org_user_session_is_404_shape(factory):
    async with factory() as db:
        await _write(db, "secret.txt", b"top")
        await db.commit()

        # 同组织其它用户（会话归属校验）
        with pytest.raises(NotFoundError):
            await ws.read_file(
                db,
                organization_id=ORG,
                user_id=OTHER_USER,
                session_id=SESSION,
                path="secret.txt",
            )
        # 跨组织（会话 id 存在但组织不符）
        with pytest.raises(NotFoundError):
            await ws.read_file(
                db,
                organization_id=OTHER_ORG,
                user_id=OTHER_ORG_USER,
                session_id=SESSION,
                path="secret.txt",
            )
        # 同组织同用户但别人的会话
        with pytest.raises(NotFoundError):
            await ws.read_file(
                db,
                organization_id=ORG,
                user_id=USER,
                session_id=SESSION_SAME_ORG_OTHER_USER,
                path="secret.txt",
            )
        # 写入同样校验归属（verify_session=True 默认）
        with pytest.raises(NotFoundError):
            await _write(db, "x.txt", b"x", user_id=OTHER_USER)
        await db.rollback()


async def test_quotas_bytes_files_and_single_file(factory, fake_storage):
    from app.core.config import settings

    settings.WORKSPACE_MAX_FILE_BYTES = 4
    async with factory() as db:
        with pytest.raises(PayloadTooLargeError):
            await _write(db, "big.txt", b"12345")
        await db.rollback()
        assert fake_storage.objects == {}

    settings.WORKSPACE_MAX_FILE_BYTES = 1024
    settings.WORKSPACE_MAX_FILES_PER_SESSION = 2
    async with factory() as db:
        await _write(db, "a.txt", b"1")
        await _write(db, "b.txt", b"2")
        await db.commit()
        with pytest.raises(ws.WorkspaceQuotaExceeded) as exc:
            await _write(db, "c.txt", b"3")
        await db.rollback()
        assert exc.value.detail["scope"] == "session_files"
        usage = await ws.get_usage(db, organization_id=ORG, session_id=SESSION)
        assert usage["session"]["files"] == 2

    settings.WORKSPACE_MAX_FILES_PER_SESSION = 500
    settings.WORKSPACE_MAX_BYTES_PER_SESSION = 3
    async with factory() as db:
        await _write(db, "a.txt", b"12")
        await db.commit()
        with pytest.raises(ws.WorkspaceQuotaExceeded) as exc:
            await _write(db, "b.txt", b"34")
        await db.rollback()
        assert exc.value.detail["scope"] == "session_bytes"


async def test_atomic_write_cleanup_when_manifest_flush_fails(factory, fake_storage):
    async with factory() as db:
        original_flush = db.flush
        calls = {"n": 0}

        async def flaky_flush():
            calls["n"] += 1
            # 1 = 对象登记行 touch；2 = 用量计数；3 = manifest 行（失败点）。
            if calls["n"] >= 3:
                raise RuntimeError("simulated manifest failure")
            await original_flush()

        db.flush = flaky_flush  # type: ignore[method-assign]
        with pytest.raises(RuntimeError):
            await _write(db, "lost.txt", b"data")
        await db.rollback()
        db.flush = original_flush  # type: ignore[method-assign]

        # 临时对象必须回收；最终对象是内容寻址共享资源，回滚时**不得**删除
        # （并发同内容写者可能已提交引用），由引用检查+宽限期的孤儿 GC 回收。
        assert not any("/.tmp/" in key for key in fake_storage.objects)
        assert fake_storage.objects
        await ws.purge_orphan_objects(db, grace_seconds=0)
        await db.commit()
        assert fake_storage.objects == {}
        usage = await ws.get_usage(db, organization_id=ORG, session_id=SESSION)
        assert usage["session"] == {
            "bytes": 0,
            "files": 0,
            "max_bytes": 100 * 1024 * 1024,
            "max_files": 500,
        }
        rows = (
            (await db.execute(select(WorkspaceFile).where(WorkspaceFile.path == "lost.txt")))
            .scalars()
            .all()
        )
        assert rows == []


async def test_rollback_never_deletes_shared_content_addressed_object(
    factory, fake_storage, monkeypatch
):
    """F1：回滚不得删除最终对象——并发同内容写者可能已提交引用它。"""
    # 写者 A：模拟「已复制最终对象、manifest flush 失败」；不碰真实 DB 事务。
    fake_db = MagicMock()
    fake_db.add = MagicMock()
    fake_db.rollback = AsyncMock()
    monkeypatch.setattr(ws, "lock_object_row", AsyncMock(return_value=None))
    monkeypatch.setattr(ws, "_upsert_object_row", AsyncMock(return_value=None))
    winner_key: dict[str, str] = {}

    async def _interleaved_flush():
        # 写者 A 已复制最终对象；在它 flush 失败/回滚之前，写者 B 用真实 DB
        # 写入同路径同内容并提交（这正是内容寻址共享窗口）。
        async with factory() as db_b:
            row_b = await _write(db_b, "shared.txt", b"same")
            await db_b.commit()
            winner_key["key"] = row_b.storage_object_name
        raise RuntimeError("manifest failure")

    fake_db.flush = _interleaved_flush

    async def _no_usage(*args, **kwargs):
        return {}

    async def _no_row(*args, **kwargs):
        return None

    original_usage = ws.apply_usage_delta
    original_find = ws._find_row
    ws.apply_usage_delta = _no_usage
    ws._find_row = _no_row
    try:
        with pytest.raises(RuntimeError):
            await ws.write_file(
                fake_db,
                organization_id=ORG,
                user_id=USER,
                session_id=SESSION,
                path="shared.txt",
                content=b"same",
                verify_session=False,
            )
    finally:
        ws.apply_usage_delta = original_usage
        ws._find_row = original_find

    key = winner_key["key"]
    assert key in fake_storage.objects, "A 的回滚不得删除 B 已提交引用的最终对象"
    async with factory() as db:
        _, payload = await ws.read_file(
            db, organization_id=ORG, user_id=USER, session_id=SESSION, path="shared.txt"
        )
        assert payload == b"same"


async def test_overwrite_cleans_old_object_after_commit_and_zero_refs(factory, fake_storage):
    async with factory() as db:
        first = await _write(db, "doc.txt", b"v1")
        await db.commit()
        old_key = first.storage_object_name

        second = await _write(db, "doc.txt", b"v2")
        await db.commit()
        await db.refresh(second)
        assert second.storage_object_name != old_key
        # 提交前旧对象仍在（rollback 安全）；提交后 cleanup 才删除。
        assert old_key in fake_storage.objects
        assert await ws.cleanup_replaced_object(db, second) is True
        await db.commit()
        assert old_key not in fake_storage.objects
        assert second.storage_object_name in fake_storage.objects


async def test_orphan_gc_grace_and_reference_count(factory, fake_storage):
    now = datetime.now(UTC)
    async with factory() as db:
        row = await _write(db, "kept.txt", b"kept")
        await db.commit()
        referenced = row.storage_object_name
        # 直接注入两个孤儿对象：一个旧（可删）、一个新（宽限期内保留）。
        for key, touched in (
            ("workspaces/1/s/orphan-old", now - timedelta(days=1)),
            ("workspaces/1/s/orphan-young", now),
        ):
            fake_storage.objects[key] = b"orphan"
            fake_storage.last_modified[key] = touched
            db.add(
                WorkspaceObject(
                    object_key_hash=ws.object_key_hash(key),
                    object_name=key,
                    created_at=touched,
                    last_touched_at=touched,
                )
            )
        await db.commit()

        result = await ws.purge_orphan_objects(db, now=now, grace_seconds=3600)
        await db.commit()
        assert result["deleted"] == 1
        assert "workspaces/1/s/orphan-old" not in fake_storage.objects
        assert "workspaces/1/s/orphan-young" in fake_storage.objects
        assert referenced in fake_storage.objects, "仍被 manifest 引用的对象绝不能删"


async def test_purge_conditional_delete_never_removes_reactivated_row(
    factory, fake_storage, monkeypatch
):
    """F4：状态在读取后被并发改回 active → 条件 DELETE 必须 0 行。"""
    async with factory() as db:
        await _write(db, "race.txt", b"x")
        await db.commit()
        deleted = await ws.delete_file(
            db, organization_id=ORG, user_id=USER, session_id=SESSION, path="race.txt"
        )
        await db.commit()
        file_id = deleted.id
        storage = deleted.storage_object_name

        # 并发重新激活（另一事务已提交 active 状态）。
        reactivated = (
            (await db.execute(select(WorkspaceFile).where(WorkspaceFile.id == file_id)))
            .scalars()
            .first()
        )
        reactivated.status = "active"
        reactivated.deleted_at = None
        await db.commit()

        # 模拟清理方看到一个陈旧的 deleted 快照（读取与 DELETE 之间的窗口）。
        stale = SimpleNamespace(id=file_id, status="deleted", storage_object_name=storage)

        async def _stale_loader(_db, _file_id):
            return stale

        monkeypatch.setattr(ws, "_load_purge_row", _stale_loader)
        assert await ws.purge_tombstone(db, file_id=file_id) is False
        await db.commit()

        still = (
            (await db.execute(select(WorkspaceFile).where(WorkspaceFile.id == file_id)))
            .scalars()
            .first()
        )
        assert still is not None and still.status == "active"
        assert storage in fake_storage.objects


async def test_rename_delete_releases_and_cleans_objects(factory, fake_storage):
    async with factory() as db:
        row = await _write(db, "a.txt", b"alpha")
        await db.commit()
        old_key = row.storage_object_name

        renamed, old_object = await ws.rename_file(
            db,
            organization_id=ORG,
            user_id=USER,
            session_id=SESSION,
            path="a.txt",
            new_path="dir/b.txt",
        )
        await db.commit()
        assert renamed.path == "dir/b.txt"
        assert old_object == old_key
        assert await ws.purge_object_if_unreferenced(db, old_object) is True
        await db.commit()
        assert old_key not in fake_storage.objects
        usage = await ws.get_usage(db, organization_id=ORG, session_id=SESSION)
        assert usage["session"]["files"] == 1
        assert usage["session"]["bytes"] == 5

        # 目标已存在 → 409 语义（ConflictError），不覆盖。
        await _write(db, "dir/c.txt", b"c")
        await db.commit()
        with pytest.raises(ConflictError):
            await ws.rename_file(
                db,
                organization_id=ORG,
                user_id=USER,
                session_id=SESSION,
                path="dir/b.txt",
                new_path="dir/c.txt",
            )
        await db.rollback()

        # 删除：先释放配额；purge 后对象与行都消失。
        deleted = await ws.delete_file(
            db,
            organization_id=ORG,
            user_id=USER,
            session_id=SESSION,
            path="dir/b.txt",
        )
        await db.commit()
        usage = await ws.get_usage(db, organization_id=ORG, session_id=SESSION)
        assert usage["session"]["files"] == 1
        assert usage["session"]["bytes"] == 1
        assert await ws.purge_tombstone(db, file_id=deleted.id) is True
        await db.commit()
        assert renamed.storage_object_name not in fake_storage.objects
        remaining = (await db.execute(select(WorkspaceFile.path))).scalars().all()
        assert "dir/b.txt" not in remaining


async def test_ttl_reaper_expires_and_purges(factory, fake_storage, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "WORKSPACE_TTL_DAYS", 1)
    async with factory() as db:
        row = await _write(db, "old.txt", b"old")
        await db.commit()
        key = row.storage_object_name
        # 直接把到期时间拨到过去（TTL 判定不依赖 wall clock 等待）。
        row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        await db.commit()

        result = await ws.run_reaper_once(db)
        await db.commit()
        assert result["expired"] == 1
        assert result["purged"] == 1
        assert key not in fake_storage.objects
        usage = await ws.get_usage(db, organization_id=ORG, session_id=SESSION)
        assert usage["session"]["files"] == 0
        assert usage["session"]["bytes"] == 0
        remaining = (await db.execute(select(WorkspaceFile))).scalars().all()
        assert remaining == []


async def test_reaper_never_deletes_referenced_object(factory, fake_storage):
    async with factory() as db:
        row_a = await _write(db, "a.txt", b"same")
        row_b = await _write(db, "b.txt", b"other")
        await db.commit()
        # 人为制造「同一对象被两行引用」（内容去重/未来迁移场景）。
        row_b.storage_object_name = row_a.storage_object_name
        await db.commit()
        shared_key = row_a.storage_object_name

        await ws.delete_file(
            db, organization_id=ORG, user_id=USER, session_id=SESSION, path="a.txt"
        )
        await db.commit()
        assert await ws.purge_tombstone(db, file_id=row_a.id) is True
        await db.commit()
        # 对象仍被 row_b 引用：绝不能删除。
        assert shared_key in fake_storage.objects
        assert (
            await db.execute(select(WorkspaceFile).where(WorkspaceFile.id == row_b.id))
        ).scalars().first() is not None

        await ws.delete_file(
            db, organization_id=ORG, user_id=USER, session_id=SESSION, path="b.txt"
        )
        await db.commit()
        assert await ws.purge_tombstone(db, file_id=row_b.id) is True
        await db.commit()
        assert shared_key not in fake_storage.objects


async def test_session_delete_hook_releases_usage_and_purges(factory, fake_storage):
    async with factory() as db:
        await _write(db, "one.txt", b"1")
        await _write(db, "two/three.txt", b"333")
        await db.commit()
        keys_before = set(fake_storage.objects)
        assert len(keys_before) == 2

        cleanup = await ws.delete_session_workspace(db, organization_id=ORG, session_id=SESSION)
        await db.commit()
        assert cleanup["files"] == 2
        assert cleanup["bytes"] == 4
        usage = await ws.get_usage(db, organization_id=ORG, session_id=SESSION)
        assert usage["session"]["files"] == 0
        assert usage["session"]["bytes"] == 0

        purged = await ws.purge_tombstones(db, file_ids=cleanup["file_ids"])
        await db.commit()
        assert purged == 2
        assert fake_storage.objects == {}
        assert (await db.execute(select(WorkspaceFile))).scalars().all() == []

        # 幂等：再次调用不产生副作用。
        again = await ws.delete_session_workspace(db, organization_id=ORG, session_id=SESSION)
        assert again["files"] == 0


async def test_write_file_retries_mysql_deadlock_with_rollback(monkeypatch):
    """F3：死锁 1213 先 rollback 再有界重试，不能把坏事务继续用。"""
    fake_db = MagicMock()
    fake_db.rollback = AsyncMock()
    sentinel = object()
    calls = {"n": 0}

    async def _flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OperationalError("SELECT ...", {}, Exception(1213, "Deadlock found"))
        return sentinel

    monkeypatch.setattr(ws, "_write_file_once", _flaky)
    result = await ws.write_file(
        fake_db,
        organization_id=ORG,
        user_id=USER,
        session_id=SESSION,
        path="retry.txt",
        content=b"x",
    )
    assert result is sentinel
    assert calls["n"] == 2
    fake_db.rollback.assert_awaited()


async def test_write_file_integrity_conflict_retries_then_409(monkeypatch):
    """F3：唯一键冲突重试耗尽 → 回滚 + 409 Conflict，不是 PendingRollback。"""
    fake_db = MagicMock()
    fake_db.rollback = AsyncMock()
    calls = {"n": 0}

    async def _conflict(*args, **kwargs):
        calls["n"] += 1
        raise IntegrityError("INSERT", {}, Exception(1062, "Duplicate entry"))

    monkeypatch.setattr(ws, "_write_file_once", _conflict)
    with pytest.raises(ConflictError):
        await ws.write_file(
            fake_db,
            organization_id=ORG,
            user_id=USER,
            session_id=SESSION,
            path="conflict.txt",
            content=b"x",
        )
    assert calls["n"] == 3
    assert fake_db.rollback.await_count == 3


async def test_write_file_non_deadlock_operational_error_is_not_retried(monkeypatch):
    fake_db = MagicMock()
    fake_db.rollback = AsyncMock()
    calls = {"n": 0}

    async def _down(*args, **kwargs):
        calls["n"] += 1
        raise OperationalError("SELECT ...", {}, Exception(2003, "Can't connect"))

    monkeypatch.setattr(ws, "_write_file_once", _down)
    with pytest.raises(OperationalError):
        await ws.write_file(
            fake_db,
            organization_id=ORG,
            user_id=USER,
            session_id=SESSION,
            path="down.txt",
            content=b"x",
        )
    assert calls["n"] == 1


async def test_orphan_gc_cursor_reaches_orphan_after_200_referenced(factory, fake_storage):
    """M1：前 200 个对象全被引用时，下一轮游标必须继续扫到后面的孤儿。"""
    now = datetime.now(UTC)
    async with factory() as db:
        referenced_keys = []
        for i in range(200):
            key = f"workspaces/1/ref/{i:04d}"
            referenced_keys.append(key)
            fake_storage.objects[key] = b"ref"
            db.add(
                WorkspaceFile(
                    id=str(uuid.uuid4()),
                    organization_id=ORG,
                    user_id=USER,
                    session_id=SESSION,
                    path=f"ref/{i:04d}.txt",
                    size=3,
                    sha256="a" * 64,
                    mime_type="text/plain; charset=utf-8",
                    storage_object_name=key,
                    status="active",
                )
            )
            db.add(
                WorkspaceObject(
                    object_key_hash=ws.object_key_hash(key),
                    object_name=key,
                    created_at=now - timedelta(days=1),
                    last_touched_at=now - timedelta(days=1),
                )
            )
        orphan = "workspaces/1/zzz-orphan"
        fake_storage.objects[orphan] = b"orphan"
        db.add(
            WorkspaceObject(
                object_key_hash=ws.object_key_hash(orphan),
                object_name=orphan,
                created_at=now - timedelta(days=1),
                last_touched_at=now - timedelta(days=1),
            )
        )
        await db.commit()

        first = await ws.purge_orphan_objects(db, grace_seconds=0, limit=200)
        await db.commit()
        assert first["scanned"] == 200
        assert first["deleted"] == 0
        assert first["next_cursor"] is not None

        second = await ws.purge_orphan_objects(
            db, grace_seconds=0, limit=200, cursor=first["next_cursor"]
        )
        await db.commit()
        assert second["deleted"] == 1
        assert orphan not in fake_storage.objects
        assert all(key in fake_storage.objects for key in referenced_keys)


async def test_gc_rechecks_refs_after_initial_scan(factory, fake_storage, monkeypatch):
    """M2：候选扫描后、锁行删除前出现的 manifest 引用必须阻止删除。"""
    now = datetime.now(UTC)
    key = "workspaces/1/race/tombstone"
    async with factory() as db:
        fake_storage.objects[key] = b"payload"
        db.add(
            WorkspaceObject(
                object_key_hash=ws.object_key_hash(key),
                object_name=key,
                created_at=now - timedelta(days=1),
                last_touched_at=now - timedelta(days=1),
            )
        )
        await db.commit()

        async def _racing_reference():
            async with factory() as other:
                other.add(
                    WorkspaceFile(
                        id=str(uuid.uuid4()),
                        organization_id=ORG,
                        user_id=USER,
                        session_id=SESSION,
                        path="race/winner.txt",
                        size=7,
                        sha256="b" * 64,
                        mime_type="text/plain; charset=utf-8",
                        storage_object_name=key,
                        status="active",
                    )
                )
                await other.commit()

        monkeypatch.setattr(ws, "gc_before_row_lock", _racing_reference)
        result = await ws.purge_orphan_objects(db, grace_seconds=0, limit=10)
        await db.commit()
        assert result["deleted"] == 0
        assert key in fake_storage.objects, "锁行后重数引用必须看到并发写入的引用"
