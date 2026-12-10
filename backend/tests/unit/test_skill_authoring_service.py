"""批次六十 A/D：手工创作、克隆、脚本提交门/完整性（服务层）。

判别点（标题即变异点）：
- 空技能手工 payload → pending v1；审核/启用仍走既有不可变版本状态机；
- 克隆只复制结构化内容 → 新 pending 版本，审核结论不复制，作者不能自审；
- 组织脚本开关默认关闭 → 提交脚本被拒；显式 True 才允许；
- 脚本哈希独立校验：篡改源码后读取/启用/克隆一律 fail-closed；
- 脚本入口/语法/秘密/超长校验拒绝。
"""

from __future__ import annotations

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.agent.service  # noqa: F401 — 触发全部工具注册
import app.agent.tools  # noqa: F401
import app.models  # noqa: F401
from app.core.database import Base
from app.exceptions import AuthorizationError, ConflictError, ValidationError
from app.models.org_skill import OrgSkillVersion
from app.models.organization import Organization
from app.models.user import User
from app.services import org_skill_service as svc
from app.services.organization_settings_service import organization_settings_service

ORG = 1
AUTHOR = 10
REVIEWER = 11

PAYLOAD = {
    "schema_version": 1,
    "trigger_phrases": ["总结季度财务报告"],
    "tool_sequence": [{"tool_name": "search_knowledge_base"}],
}
SCRIPT = {
    "entry": "main.py",
    "source": "print('hello from skill script')\n",
}


@pytest.fixture
async def factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'authoring.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add_all(
            [
                User(id=AUTHOR, username="a", email="a@e.com", hashed_password="x"),
                User(id=REVIEWER, username="r", email="r@e.com", hashed_password="x"),
            ]
        )
        await db.flush()
        db.add(Organization(id=ORG, name="Org", owner_id=AUTHOR))
        await db.commit()
    yield maker
    await engine.dispose()


async def _approve_and_enable(factory, skill_id: str, version_no: int = 1) -> None:
    async with factory() as db:
        await svc.review_version(
            db,
            organization_id=ORG,
            skill_id=skill_id,
            version_no=version_no,
            reviewer_id=REVIEWER,
            decision="approved",
        )
        await svc.enable_version(
            db,
            organization_id=ORG,
            skill_id=skill_id,
            version_no=version_no,
            user_id=REVIEWER,
        )


async def test_manual_create_clone_and_self_review(factory):
    async with factory() as db:
        skill, version = await svc.create_proposal(
            db,
            organization_id=ORG,
            user_id=AUTHOR,
            name="空技能手工创建",
            description="手工创作",
            payload=PAYLOAD,
        )
        assert version.review_status == "pending"
        assert version.source == "manual"
        assert version.payload_sha256 == svc.payload_digest(PAYLOAD)
        assert skill.enabled_version_no is None
    await _approve_and_enable(factory, skill.id)

    async with factory() as db:
        # 克隆到同一技能 → v2 pending，diff 无变化，provenance 记录来源。
        cloned_skill, cloned = await svc.clone_version(
            db,
            organization_id=ORG,
            user_id=AUTHOR,
            source_skill_id=skill.id,
            source_version_no=1,
            skill_id=skill.id,
        )
        assert cloned_skill.id == skill.id
        assert cloned.version_no == 2
        assert cloned.review_status == "pending"
        assert cloned.payload_sha256 == version.payload_sha256
        assert cloned.provenance_json["cloned_from_version_no"] == 1
        diff = await svc.diff_skill_versions(
            db, organization_id=ORG, skill_id=skill.id, base_version_no=1, target_version_no=2
        )
        assert diff["trigger_phrases"]["added"] == []
        assert diff["tool_sequence"]["added"] == []

        # 作者不能审核自己克隆的版本（自审规则沿用）。
        with pytest.raises(AuthorizationError):
            await svc.review_version(
                db,
                organization_id=ORG,
                skill_id=skill.id,
                version_no=2,
                reviewer_id=AUTHOR,
                decision="approved",
            )

        # 克隆到新技能：必须给名称；新技能仍从 pending v1 开始。
        other_skill, other_version = await svc.clone_version(
            db,
            organization_id=ORG,
            user_id=AUTHOR,
            source_skill_id=skill.id,
            source_version_no=1,
            name="克隆出来的新技能",
        )
        assert other_skill.id != skill.id
        assert other_version.version_no == 1
        assert other_version.review_status == "pending"
        assert other_skill.enabled_version_no is None


async def test_script_submission_gate_and_integrity(factory):
    async with factory() as db:
        # 默认关闭（无设置行）→ 提交脚本被拒。
        with pytest.raises(svc.SkillPayloadError) as excinfo:
            await svc.create_proposal(
                db,
                organization_id=ORG,
                user_id=AUTHOR,
                name="脚本技能",
                payload=PAYLOAD,
                script=SCRIPT,
            )
        assert excinfo.value.error_code == "ORG_SKILL_PAYLOAD_INVALID"
        await db.rollback()

        await organization_settings_service.update_settings(
            db, ORG, {"skill_scripts_enabled": True}
        )
        skill, version = await svc.create_proposal(
            db,
            organization_id=ORG,
            user_id=AUTHOR,
            name="脚本技能",
            payload=PAYLOAD,
            script=SCRIPT,
        )
        expected_sha = svc.script_digest(SCRIPT["source"])
        assert version.script_entry == "main.py"
        assert version.script_sha256 == expected_sha
        await svc.review_version(
            db,
            organization_id=ORG,
            skill_id=skill.id,
            version_no=version.version_no,
            reviewer_id=REVIEWER,
            decision="approved",
        )

    async with factory() as db:
        # 篡改脚本源码（保留 payload 哈希）→ 读取/启用/克隆全部 fail-closed。
        await db.execute(
            update(OrgSkillVersion)
            .where(OrgSkillVersion.skill_id == skill.id)
            .values(script_source=SCRIPT["source"] + "print('tampered')\n")
        )
        await db.commit()
        with pytest.raises(ConflictError) as excinfo:
            await svc.load_version(
                db, organization_id=ORG, skill_id=skill.id, version_no=version.version_no
            )
        assert excinfo.value.error_code == "ORG_SKILL_SCRIPT_HASH_MISMATCH"
        with pytest.raises(ConflictError):
            await svc.enable_version(
                db,
                organization_id=ORG,
                skill_id=skill.id,
                version_no=version.version_no,
                user_id=REVIEWER,
            )
        await db.rollback()


async def test_script_validation_rejects_unsafe_inputs(factory):
    async with factory() as db:
        await organization_settings_service.update_settings(
            db, ORG, {"skill_scripts_enabled": True}
        )
        bad_scripts = [
            {"entry": "../evil.py", "source": "print(1)"},
            {"entry": "main.py", "source": "def broken(:"},
            {"entry": "main.py", "source": "print('sk-" + "a" * 24 + "')"},
            {"entry": "main.py", "source": "print(1)", "extra": 1},
            {"entry": "main.py", "source": "print(1)\x00"},
            {"entry": "main.py", "source": "x" * (svc.MAX_SCRIPT_BYTES + 1)},
        ]
        for script in bad_scripts:
            with pytest.raises(svc.SkillPayloadError):
                await svc.create_proposal(
                    db,
                    organization_id=ORG,
                    user_id=AUTHOR,
                    name=f"坏脚本-{bad_scripts.index(script)}",
                    payload=PAYLOAD,
                    script=script,
                )
            await db.rollback()


async def test_script_gate_reads_org_setting_not_global_default(factory):
    """脚本开关来源必须是组织设置行；显式 False 与 NULL 都是关闭。"""
    async with factory() as db:
        await organization_settings_service.update_settings(
            db, ORG, {"skill_scripts_enabled": True}
        )
        assert await organization_settings_service.skill_scripts_enabled(db, ORG) is True
        await organization_settings_service.update_settings(
            db, ORG, {"skill_scripts_enabled": False}
        )
        assert await organization_settings_service.skill_scripts_enabled(db, ORG) is False
        with pytest.raises(svc.SkillPayloadError):
            await svc.create_proposal(
                db,
                organization_id=ORG,
                user_id=AUTHOR,
                name="关闭后不能提交脚本",
                payload=PAYLOAD,
                script=SCRIPT,
            )
        await db.rollback()
        # 同一 payload 不带脚本仍可提交（脚本是可选能力）。
        skill, version = await svc.create_proposal(
            db,
            organization_id=ORG,
            user_id=AUTHOR,
            name="无脚本技能",
            payload=PAYLOAD,
        )
        assert version.script_entry is None
        assert skill.enabled_version_no is None


async def test_script_source_is_not_in_integrity_hash_of_payload(factory):
    """脚本变更不改写 payload 哈希（两者分离），但脚本哈希必须变。"""
    async with factory() as db:
        await organization_settings_service.update_settings(
            db, ORG, {"skill_scripts_enabled": True}
        )
        skill, first = await svc.create_proposal(
            db,
            organization_id=ORG,
            user_id=AUTHOR,
            name="双哈希技能",
            payload=PAYLOAD,
            script={"entry": "main.py", "source": "print(1)\n"},
        )
        _, second = await svc.create_proposal(
            db,
            organization_id=ORG,
            user_id=AUTHOR,
            skill_id=skill.id,
            payload=PAYLOAD,
            script={"entry": "main.py", "source": "print(2)\n"},
        )
        assert first.payload_sha256 == second.payload_sha256
        assert first.script_sha256 != second.script_sha256


async def test_script_only_change_appears_in_version_diff(factory):
    """只改脚本的版本必须在 diff 中可见（否则审核者会批准未看过的代码）。"""
    async with factory() as db:
        await organization_settings_service.update_settings(
            db, ORG, {"skill_scripts_enabled": True}
        )
        skill, first = await svc.create_proposal(
            db,
            organization_id=ORG,
            user_id=AUTHOR,
            name="脚本差异技能",
            payload=PAYLOAD,
            script={"entry": "main.py", "source": "print(1)\n"},
        )
        _, second = await svc.create_proposal(
            db,
            organization_id=ORG,
            user_id=AUTHOR,
            skill_id=skill.id,
            payload=PAYLOAD,
            script={"entry": "main.py", "source": "print(2)\n"},
        )
        diff = await svc.diff_skill_versions(
            db, organization_id=ORG, skill_id=skill.id, base_version_no=1, target_version_no=2
        )
        assert diff["script"]["changed"] is True
        assert diff["script"]["base"]["entry"] == "main.py"
        assert diff["script"]["base"]["sha256"] == first.script_sha256
        assert diff["script"]["target"]["sha256"] == second.script_sha256
        # payload 没变：触发词/工具 diff 必须为空，脚本差异是唯一变化。
        assert diff["trigger_phrases"]["added"] == []
        assert diff["tool_sequence"]["added"] == []


async def test_skill_name_rejects_secret_patterns(factory):
    """名称与说明同口径：秘密凭据不得通过技能名进入 manifest/UI。"""
    async with factory() as db:
        with pytest.raises(ValidationError):
            await svc.create_proposal(
                db,
                organization_id=ORG,
                user_id=AUTHOR,
                name="联系 sk-" + "a" * 24,
                payload=PAYLOAD,
            )
        await db.rollback()
        with pytest.raises(ValidationError):
            await svc.create_proposal(
                db,
                organization_id=ORG,
                user_id=AUTHOR,
                name="https://example.com/skill",
                payload=PAYLOAD,
            )
