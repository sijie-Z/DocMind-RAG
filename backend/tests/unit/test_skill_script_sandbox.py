"""批次六十 D：技能脚本执行 fail-closed / Docker 隔离参数 / 输出截断。

判别点（标题即变异点）：
- 组织脚本开关关闭 → 拒绝（不执行）；
- 未批准版本 → 拒绝；脚本哈希篡改 → 拒绝；
- 沙箱解析为 ast / 不可用 → 拒绝且绝不调用 Docker（不降级宿主）；
- Docker 路径参数：network=none、只读 rootfs、128MB、10s 上限、输出 32KB；
- 超时映射为结构化错误；输出超限截断并带标记。
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.agent.service  # noqa: F401 — 触发全部工具注册
import app.agent.tools  # noqa: F401
import app.models  # noqa: F401
from app.agent.tools import docker_sandbox
from app.core.database import Base
from app.exceptions import (
    ConflictError,
    ExternalServiceError,
    ServiceUnavailableError,
    ValidationError,
)
from app.models.org_skill import OrgSkillVersion
from app.models.organization import Organization
from app.models.user import User
from app.services import org_skill_service as svc
from app.services import skill_script_service
from app.services.organization_settings_service import organization_settings_service

ORG = 1
OWNER = 10
REVIEWER = 11
PAYLOAD = {
    "schema_version": 1,
    "trigger_phrases": ["运行脚本"],
    "tool_sequence": [{"tool_name": "search_knowledge_base"}],
}
SCRIPT = {"entry": "main.py", "source": "print('sandbox-ok')\n"}


@pytest.fixture
async def factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'script.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add_all(
            [
                User(id=OWNER, username="o", email="o@e.com", hashed_password="x"),
                User(id=REVIEWER, username="r", email="r@e.com", hashed_password="x"),
            ]
        )
        await db.flush()
        db.add(Organization(id=ORG, name="Org", owner_id=OWNER))
        await db.commit()
    yield maker
    await engine.dispose()


async def _seed_script_version(factory, *, approve: bool = True) -> tuple[str, int]:
    async with factory() as db:
        await organization_settings_service.update_settings(
            db, ORG, {"skill_scripts_enabled": True}
        )
        skill, version = await svc.create_proposal(
            db,
            organization_id=ORG,
            user_id=OWNER,
            name="脚本技能",
            payload=PAYLOAD,
            script=SCRIPT,
        )
        if approve:
            await svc.review_version(
                db,
                organization_id=ORG,
                skill_id=skill.id,
                version_no=version.version_no,
                reviewer_id=REVIEWER,
                decision="approved",
            )
        return skill.id, version.version_no


async def test_script_disabled_and_unapproved_and_tampered(factory):
    skill_id, version_no = await _seed_script_version(factory)
    async with factory() as db:
        # 关闭开关 → 拒绝（即使版本已批准）。
        await organization_settings_service.update_settings(
            db, ORG, {"skill_scripts_enabled": False}
        )
        with pytest.raises(ValidationError) as excinfo:
            await skill_script_service.execute_skill_script(
                db, organization_id=ORG, skill_id=skill_id, version_no=version_no
            )
        assert excinfo.value.error_code == "SKILL_SCRIPTS_DISABLED"

        await organization_settings_service.update_settings(
            db, ORG, {"skill_scripts_enabled": True}
        )
        # 未批准版本 → 拒绝。
        pending_skill, pending_version = await svc.create_proposal(
            db,
            organization_id=ORG,
            user_id=OWNER,
            name="待审脚本",
            payload=PAYLOAD,
            script={"entry": "pending.py", "source": "print('pending')\n"},
        )
        with pytest.raises(ConflictError) as excinfo:
            await skill_script_service.execute_skill_script(
                db,
                organization_id=ORG,
                skill_id=pending_skill.id,
                version_no=pending_version.version_no,
            )
        assert excinfo.value.error_code == "SKILL_SCRIPT_VERSION_NOT_APPROVED"

        # 脚本哈希篡改 → 在执行前拒绝。
        await db.execute(
            update(OrgSkillVersion)
            .where(OrgSkillVersion.skill_id == skill_id)
            .values(script_source="print('tampered')\n")
        )
        await db.commit()
        with pytest.raises(ConflictError):
            await skill_script_service.execute_skill_script(
                db, organization_id=ORG, skill_id=skill_id, version_no=version_no
            )


async def test_ast_mode_is_rejected_and_docker_not_called(factory, monkeypatch):
    skill_id, version_no = await _seed_script_version(factory)
    called = {"docker": 0}

    async def _fake_run(*args, **kwargs):
        called["docker"] += 1
        return "should-not-run"

    monkeypatch.setattr(skill_script_service, "resolve_sandbox_mode", lambda: "ast")
    monkeypatch.setattr(skill_script_service, "run_in_docker", _fake_run)
    async with factory() as db:
        with pytest.raises(ServiceUnavailableError) as excinfo:
            await skill_script_service.execute_skill_script(
                db, organization_id=ORG, skill_id=skill_id, version_no=version_no
            )
        assert excinfo.value.error_code == "SKILL_SCRIPT_SANDBOX_UNAVAILABLE"
        assert called["docker"] == 0


async def test_ast_unavailable_resolver_is_rejected(factory, monkeypatch):
    skill_id, version_no = await _seed_script_version(factory)

    def _raise():
        raise docker_sandbox.SandboxUnavailableError("no docker")

    monkeypatch.setattr(skill_script_service, "resolve_sandbox_mode", _raise)
    async with factory() as db:
        with pytest.raises(ServiceUnavailableError) as excinfo:
            await skill_script_service.execute_skill_script(
                db, organization_id=ORG, skill_id=skill_id, version_no=version_no
            )
        assert excinfo.value.error_code == "SKILL_SCRIPT_SANDBOX_UNAVAILABLE"


async def test_docker_execution_passes_isolation_caps(factory, monkeypatch):
    skill_id, version_no = await _seed_script_version(factory)
    captured: dict = {}

    async def _fake_run(code, **kwargs):
        captured["code"] = code
        captured.update(kwargs)
        return "sandbox output"

    monkeypatch.setattr(skill_script_service, "resolve_sandbox_mode", lambda: "docker")
    monkeypatch.setattr(skill_script_service, "run_in_docker", _fake_run)
    async with factory() as db:
        result = await skill_script_service.execute_skill_script(
            db, organization_id=ORG, skill_id=skill_id, version_no=version_no
        )
    assert captured["code"] == SCRIPT["source"]
    assert captured["network"] == "none"
    assert captured["read_only"] is True
    assert captured["memory_mb"] == 128
    assert captured["timeout"] == 10
    assert captured["max_output_bytes"] == 32 * 1024
    assert captured["raise_on_error"] is True
    assert captured.get("workspace_dir") is None
    assert result["exit_code"] == 0
    assert result["output"] == "sandbox output"
    assert result["network"] == "none"
    assert result["read_only_rootfs"] is True
    assert result["non_root"] is True


async def test_docker_timeout_maps_to_structured_error(factory, monkeypatch):
    skill_id, version_no = await _seed_script_version(factory)

    async def _timeout(*args, **kwargs):
        raise docker_sandbox.DockerSandboxTimeout("slow")

    monkeypatch.setattr(skill_script_service, "resolve_sandbox_mode", lambda: "docker")
    monkeypatch.setattr(skill_script_service, "run_in_docker", _timeout)
    async with factory() as db:
        with pytest.raises(ExternalServiceError) as excinfo:
            await skill_script_service.execute_skill_script(
                db, organization_id=ORG, skill_id=skill_id, version_no=version_no
            )
        assert excinfo.value.error_code == "SKILL_SCRIPT_TIMEOUT"


async def test_docker_output_is_truncated_with_marker(monkeypatch):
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
            self.stdout = _Stream(b"a" * 100_000)
            self.stderr = _Stream(b"")

        async def wait(self):
            return 0

    async def _fake_subprocess(*args, **kwargs):
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_subprocess)
    output = await docker_sandbox._execute_in_docker("print('x')", max_output_bytes=1024)
    assert output.endswith("[output truncated]")
    assert len(output.encode("utf-8")) <= 1024
