"""Docker 沙箱工作区挂载（批次五十八）：隔离参数 / copy-in-out / 归属 / AST。

- 命令级用例不依赖 Docker：拦截 ``asyncio.create_subprocess_exec`` 断言
  network=none、只读 rootfs、非 root、cap-drop、pids/mem/cpu/time 限制、--rm
  与工作区挂载模式；
- 真容器用例以 ``DOCKER_AVAILABLE`` 门控（本机无 Docker 时 skip，不假装通过）；
- 物化前归属/额度校验在无 Docker 下也必须成立；AST 模式绝不物化宿主路径。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.agent.tools.docker_sandbox import (
    DockerSandboxTimeout,
    _docker_available,
    _execute_in_docker,
    run_in_docker,
)
from app.core.database import Base
from app.exceptions import NotFoundError
from app.models.chat import ChatSession
from app.models.organization import Organization
from app.models.user import User
from app.services import workspace_service as ws

ORG = 1
USER = 7
SESSION = "sess-sandbox-1"
DOCKER_AVAILABLE = _docker_available()


class FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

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
        items = [(key, None) for key in sorted(self.objects) if key.startswith(prefix)]
        return items[:max_items] if max_items is not None else items

    def stat_object(self, object_name, **kwargs):
        if object_name not in self.objects:
            raise KeyError(object_name)

        class _Stat:
            last_modified = None

        return _Stat()


@pytest.fixture
async def factory(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'workspace-sandbox.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add(Organization(id=ORG, name="Org", owner_id=USER))
        db.add(
            User(
                id=USER,
                username="u",
                email="u@x.com",
                hashed_password="h",
                organization_id=ORG,
            )
        )
        db.add(ChatSession(id=SESSION, user_id=USER, organization_id=ORG, title="t"))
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


async def test_docker_command_keeps_isolation_and_mounts_workspace(monkeypatch):
    captured: dict = {}

    class _Proc:
        returncode = 0

        async def communicate(self):
            return b"ok", b""

    async def _fake_subprocess(*args, **kwargs):
        captured["cmd"] = list(args)
        captured["kwargs"] = kwargs
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_subprocess)
    output = await _execute_in_docker(
        "print(1)",
        workspace_dir="/host/ws",
        workspace_writable=True,
    )
    assert output == "ok"
    cmd = captured["cmd"]
    joined = " ".join(cmd)
    assert "--rm" in cmd
    assert "--network" in cmd and "none" in cmd
    assert "--read-only" in cmd
    assert "--user" in cmd and "65534:65534" in cmd
    assert "--cap-drop=ALL" in cmd
    assert "--pids-limit=128" in cmd
    assert "--memory=256m" in cmd
    assert "--cpus=1" in cmd
    assert "/host/ws:/workspace:rw" in joined
    assert "DOCMIND_WORKSPACE=/workspace" in cmd
    assert "--workdir" in cmd and "/workspace" in cmd
    # 用户脚本只读挂载；容器命令只执行该脚本。
    assert any(arg.endswith(":/code/user_script.py:ro") for arg in cmd)

    # 只读策略：同一物化目录按 :ro 挂载。
    output = await _execute_in_docker(
        "print(2)", workspace_dir="/host/ws", workspace_writable=False
    )
    assert output == "ok"
    assert "/host/ws:/workspace:ro" in " ".join(captured["cmd"])

    # 无工作区：不得出现 /workspace 挂载或工作目录。
    output = await _execute_in_docker("print(3)")
    assert output == "ok"
    assert "/workspace" not in " ".join(captured["cmd"])


async def test_client_timeout_kills_container(monkeypatch):
    class _SlowProc:
        returncode = None

        def __init__(self):
            self.killed = False

        async def communicate(self):
            await asyncio.sleep(60)

        def kill(self):
            self.killed = True
            self.returncode = -9

        async def wait(self):
            return -9

    proc = _SlowProc()

    async def _fake_subprocess(*args, **kwargs):
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_subprocess)
    with pytest.raises(DockerSandboxTimeout):
        await _execute_in_docker("print(1)", timeout=0.01)
    assert proc.killed


@pytest.mark.skipif(not DOCKER_AVAILABLE, reason="DOCKER_AVAILABLE=false：跳过真实容器用例")
async def test_real_docker_mount_copy_in_and_out(factory):
    """真容器：读 /workspace 预置文件 + 写回新文件，sync_back 落 manifest。"""
    async with factory() as db:
        await ws.write_file(
            db,
            organization_id=ORG,
            user_id=USER,
            session_id=SESSION,
            path="in.txt",
            content=b"hello-from-workspace",
        )
        await db.commit()
        mount = await ws.materialize_execution_workspace(
            db, organization_id=ORG, user_id=USER, session_id=SESSION
        )
    assert mount is not None
    try:
        output = await run_in_docker(
            "print(open('/workspace/in.txt').read())\nopen('/workspace/out.txt','w').write('bye')",
            workspace_dir=mount.host_dir,
            workspace_writable=True,
        )
        assert "hello-from-workspace" in output
        result = await mount.sync_back()
        assert result["written"] == 1
        assert result["errors"] == []
    finally:
        mount.cleanup()

    async with factory() as db:
        _, payload = await ws.read_file(
            db,
            organization_id=ORG,
            user_id=USER,
            session_id=SESSION,
            path="out.txt",
        )
        assert payload == b"bye"


async def test_materialize_validates_ownership_and_cap(factory, monkeypatch):
    from app.core.config import settings

    async with factory() as db:
        await ws.write_file(
            db,
            organization_id=ORG,
            user_id=USER,
            session_id=SESSION,
            path="a.txt",
            content=b"abc",
        )
        await db.commit()
        with pytest.raises(NotFoundError):
            await ws.materialize_execution_workspace(
                db,
                organization_id=ORG,
                user_id=USER + 1,
                session_id=SESSION,
            )
        with pytest.raises(NotFoundError):
            await ws.materialize_execution_workspace(
                db,
                organization_id=ORG,
                user_id=USER,
                session_id="another-session",
            )

        monkeypatch.setattr(settings, "WORKSPACE_SANDBOX_MAX_BYTES", 2)
        with pytest.raises(ws.WorkspaceQuotaExceeded):
            await ws.materialize_execution_workspace(
                db, organization_id=ORG, user_id=USER, session_id=SESSION
            )


async def test_materialized_symlink_is_ignored_on_sync_back(factory, tmp_path):
    async with factory() as db:
        mount = await ws.materialize_execution_workspace(
            db, organization_id=ORG, user_id=USER, session_id=SESSION
        )
    assert mount is not None
    try:
        target = tmp_path / "outside.txt"
        target.write_text("outside")
        link = Path(mount.host_dir) / "link.txt"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            pytest.skip("平台不支持创建符号链接")
        result = await mount.sync_back()
        assert any(
            "symlink_skipped" in item or "special_skipped" in item for item in result["errors"]
        )
    finally:
        mount.cleanup()

    async with factory() as db:
        rows, _ = await ws.list_files(db, organization_id=ORG, user_id=USER, session_id=SESSION)
        assert rows == []
