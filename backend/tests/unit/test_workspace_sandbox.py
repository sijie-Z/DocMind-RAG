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
    DockerSandboxUnavailable,
    _docker_available,
    _execute_in_docker,
    _prepare_script_permissions,
    run_in_docker,
    sandbox_user_spec,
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
    assert "--name" in cmd
    container_name = cmd[cmd.index("--name") + 1]
    assert container_name.startswith("docmind-sbx-")
    assert "--network" in cmd and "none" in cmd
    assert "--read-only" in cmd
    from app.core.sandbox_identity import sandbox_identity

    identity = sandbox_identity()
    expected_user = "65534:65534" if identity is None else f"{identity[0]}:{identity[1]}"
    assert "--user" in cmd and expected_user in cmd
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
    second_name = captured["cmd"][captured["cmd"].index("--name") + 1]
    assert second_name != container_name, "每次执行必须使用唯一容器名"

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
    captured: dict = {}
    killed: dict = {}

    async def _fake_subprocess(*args, **kwargs):
        captured["cmd"] = list(args)
        return proc

    async def _fake_kill(name: str) -> None:
        killed["name"] = name

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_subprocess)
    monkeypatch.setattr("app.agent.tools.docker_sandbox._kill_named_container", _fake_kill)
    with pytest.raises(DockerSandboxTimeout):
        await _execute_in_docker("print(1)", timeout=0.01)
    assert proc.killed
    # 超时必须按名杀真实容器（只杀 CLI 会留下孤儿容器）。
    expected = captured["cmd"][captured["cmd"].index("--name") + 1]
    assert killed["name"] == expected


async def test_bounded_output_is_capped_while_reading(monkeypatch):
    """有输出上限时边读边截断，不把无界输出全量缓冲。"""

    class _Stream:
        def __init__(self, data: bytes):
            self.data = data
            self.pos = 0

        async def read(self, size: int) -> bytes:
            if self.pos >= len(self.data):
                return b""
            chunk = self.data[self.pos : self.pos + min(size, 4096)]
            self.pos += len(chunk)
            return chunk

    class _Proc:
        returncode = 0

        def __init__(self):
            self.stdout = _Stream(b"a" * 200_000)
            self.stderr = _Stream(b"")

        async def wait(self):
            return 0

    proc = _Proc()

    async def _fake_subprocess(*args, **kwargs):
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_subprocess)
    output = await _execute_in_docker("print(1)", max_output_bytes=1024)
    assert output.endswith("[output truncated]")
    assert len(output.encode("utf-8")) <= 1024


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


async def test_materialize_permission_failure_fails_closed(factory, monkeypatch):
    """CodeQL/Bandit 修复：宿主权限设置失败必须拒绝挂载，绝不回退宽权限。"""
    async with factory() as db:
        await ws.write_file(
            db,
            organization_id=ORG,
            user_id=USER,
            session_id=SESSION,
            path="perm.txt",
            content=b"x",
        )
        await db.commit()
        import os as os_module

        def _deny(_path, _mode):
            raise OSError("permission denied")

        monkeypatch.setattr(os_module, "chmod", _deny)
        with pytest.raises(ws.WorkspaceStorageError):
            await ws.materialize_execution_workspace(
                db, organization_id=ORG, user_id=USER, session_id=SESSION
            )


async def test_docker_script_permission_failure_fails_closed(monkeypatch):
    """脚本无法 chown/chmod 时 fail-closed，绝不以 0644 继续执行。"""
    import os as os_module

    def _deny(_path, _mode):
        raise OSError("permission denied")

    monkeypatch.setattr(os_module, "chmod", _deny)
    with pytest.raises(DockerSandboxUnavailable):
        await _execute_in_docker("print(1)")


def test_sandbox_identity_non_root_uses_current_identity(monkeypatch):
    from app.core import sandbox_identity as identity_module

    monkeypatch.setattr(identity_module.os, "name", "posix")
    monkeypatch.setattr(identity_module.os, "getuid", lambda: 1234, raising=False)
    monkeypatch.setattr(identity_module.os, "getgid", lambda: 5678, raising=False)
    assert identity_module.sandbox_identity() == (1234, 5678)


def test_sandbox_identity_root_maps_to_unprivileged(monkeypatch):
    from app.core import sandbox_identity as identity_module

    monkeypatch.setattr(identity_module.os, "name", "posix")
    monkeypatch.setattr(identity_module.os, "getuid", lambda: 0, raising=False)
    monkeypatch.setattr(identity_module.os, "getgid", lambda: 0, raising=False)
    assert identity_module.sandbox_identity() == (65534, 65534)


def test_workspace_permissions_non_root_do_not_chown(tmp_path, monkeypatch):
    from app.core import sandbox_identity as identity_module
    from app.services import workspace_service as service

    monkeypatch.setattr(identity_module, "sandbox_identity", lambda: (1234, 5678))
    monkeypatch.setattr(service.os, "getuid", lambda: 1234, raising=False)

    def _unexpected_chown(*_args):
        raise AssertionError("non-root owner must not chown")

    monkeypatch.setattr(service.os, "chown", _unexpected_chown, raising=False)
    target = tmp_path / "f.txt"
    target.write_text("x")
    service._set_sandbox_permissions(target, 0o600)
    assert target.read_text() == "x"


def test_workspace_permissions_root_chowns_to_unprivileged(tmp_path, monkeypatch):
    from app.core import sandbox_identity as identity_module
    from app.services import workspace_service as service

    monkeypatch.setattr(identity_module, "sandbox_identity", lambda: (65534, 65534))
    monkeypatch.setattr(service.os, "getuid", lambda: 0, raising=False)
    calls = []
    monkeypatch.setattr(
        service.os, "chown", lambda path, uid, gid: calls.append((uid, gid)), raising=False
    )
    target = tmp_path / "f.txt"
    target.write_text("x")
    service._set_sandbox_permissions(target, 0o600)
    assert calls == [(65534, 65534)]


def test_workspace_chown_failure_fails_closed(tmp_path, monkeypatch):
    from app.core import sandbox_identity as identity_module
    from app.services import workspace_service as service

    monkeypatch.setattr(identity_module, "sandbox_identity", lambda: (65534, 65534))
    monkeypatch.setattr(service.os, "getuid", lambda: 0, raising=False)

    def _deny(*_args):
        raise OSError("chown denied")

    monkeypatch.setattr(service.os, "chown", _deny, raising=False)
    with pytest.raises(service.WorkspaceStorageError):
        service._set_sandbox_permissions(tmp_path / "f.txt", 0o600)


def test_docker_script_chown_failure_fails_closed(monkeypatch, tmp_path):
    import os as os_module

    from app.core import sandbox_identity as identity_module

    monkeypatch.setattr(identity_module, "sandbox_identity", lambda: (65534, 65534))
    monkeypatch.setattr(os_module, "getuid", lambda: 0, raising=False)

    def _deny(*_args):
        raise OSError("chown denied")

    monkeypatch.setattr(os_module, "chown", _deny, raising=False)
    script = tmp_path / "b58-script.py"
    script.write_text("print(1)")
    with pytest.raises(DockerSandboxUnavailable):
        _prepare_script_permissions(str(script))


def test_sandbox_user_spec_tracks_identity(monkeypatch):
    from app.core import sandbox_identity as identity_module

    monkeypatch.setattr(identity_module, "sandbox_identity", lambda: (1234, 5678))
    assert sandbox_user_spec() == "1234:5678"
    monkeypatch.setattr(identity_module, "sandbox_identity", lambda: None)
    assert sandbox_user_spec() == "65534:65534"
