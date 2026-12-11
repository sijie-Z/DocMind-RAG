"""批次六十 B：个人草稿隔离/提交/优先级（服务层）。

判别点（标题即变异点）：
- 草稿只属于作者：跨用户/跨组织读取/编辑/提交一律 404；
- 高风险工具不能进草稿（复用组织技能校验）；
- 提交只写组织 pending 版本，绝不自动启用；重复提交 409；提交后只读；
- 克隆组织版本 → 个人草稿；脚本受组织开关约束；
- 优先级：个人草稿永不生效；org approved > curated；同名 curated 被遮蔽。
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.agent.service  # noqa: F401 — 触发全部工具注册
import app.agent.tools  # noqa: F401
import app.models  # noqa: F401
from app.core.database import Base
from app.exceptions import ConflictError, NotFoundError
from app.models.organization import Organization
from app.models.user import User
from app.services import org_skill_service as svc
from app.services import skill_precedence
from app.services import user_skill_draft_service as draft_svc
from app.services.organization_settings_service import organization_settings_service

ORG = 1
OTHER_ORG = 2
OWNER = 10
OTHER_USER = 11
REVIEWER = 12

PAYLOAD = {
    "schema_version": 1,
    "trigger_phrases": ["整理会议纪要"],
    "tool_sequence": [{"tool_name": "search_knowledge_base"}],
}


@pytest.fixture
async def factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'drafts.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add_all(
            [
                User(id=OWNER, username="owner", email="o@e.com", hashed_password="x"),
                User(id=OTHER_USER, username="other", email="u@e.com", hashed_password="x"),
                User(id=REVIEWER, username="rev", email="r@e.com", hashed_password="x"),
            ]
        )
        await db.flush()
        db.add_all(
            [
                Organization(id=ORG, name="Org", owner_id=OWNER),
                Organization(id=OTHER_ORG, name="Other", owner_id=OTHER_USER),
            ]
        )
        await db.commit()
    yield maker
    await engine.dispose()


async def test_draft_is_author_private_across_users_and_orgs(factory):
    async with factory() as db:
        draft = await draft_svc.create_draft(
            db,
            organization_id=ORG,
            user_id=OWNER,
            name="我的草稿",
            payload=PAYLOAD,
        )
        # 同组织其他用户：读/改/提交全部 404（不泄露存在性）。
        with pytest.raises(NotFoundError):
            await draft_svc.get_draft(
                db, organization_id=ORG, user_id=OTHER_USER, draft_id=draft.id
            )
        with pytest.raises(NotFoundError):
            await draft_svc.update_draft(
                db,
                organization_id=ORG,
                user_id=OTHER_USER,
                draft_id=draft.id,
                name="偷改",
            )
        with pytest.raises(NotFoundError):
            await draft_svc.submit_draft(
                db, organization_id=ORG, user_id=OTHER_USER, draft_id=draft.id
            )
        # 跨组织同样 404。
        with pytest.raises(NotFoundError):
            await draft_svc.get_draft(
                db, organization_id=OTHER_ORG, user_id=OWNER, draft_id=draft.id
            )
        listed = await draft_svc.list_drafts(db, organization_id=ORG, user_id=OTHER_USER)
        assert listed == []
        # 本人仍可读取。
        mine = await draft_svc.get_draft(db, organization_id=ORG, user_id=OWNER, draft_id=draft.id)
        assert mine["name"] == "我的草稿"


async def test_draft_rejects_high_risk_tools_and_script_when_disabled(factory):
    async with factory() as db:
        with pytest.raises(svc.SkillPayloadError):
            await draft_svc.create_draft(
                db,
                organization_id=ORG,
                user_id=OWNER,
                name="高风险",
                payload={
                    "schema_version": 1,
                    "trigger_phrases": ["执行代码"],
                    "tool_sequence": [{"tool_name": "execute_python"}],
                },
            )
        await db.rollback()
        with pytest.raises(svc.SkillPayloadError) as excinfo:
            await draft_svc.create_draft(
                db,
                organization_id=ORG,
                user_id=OWNER,
                name="脚本草稿",
                payload=PAYLOAD,
                script={"entry": "main.py", "source": "print(1)\n"},
            )
        assert excinfo.value.error_code == "ORG_SKILL_PAYLOAD_INVALID"
        await db.rollback()
        # 组织开启后才能保存脚本草稿。
        await organization_settings_service.update_settings(
            db, ORG, {"skill_scripts_enabled": True}
        )
        draft = await draft_svc.create_draft(
            db,
            organization_id=ORG,
            user_id=OWNER,
            name="脚本草稿",
            payload=PAYLOAD,
            script={"entry": "main.py", "source": "print(1)\n"},
        )
        assert draft.script_entry == "main.py"
        assert draft.script_sha256 == svc.script_digest("print(1)\n")


async def test_update_resets_hash_and_submit_creates_pending_only(factory):
    async with factory() as db:
        draft = await draft_svc.create_draft(
            db,
            organization_id=ORG,
            user_id=OWNER,
            name="待提交",
            payload=PAYLOAD,
        )
        new_payload = {
            "schema_version": 1,
            "trigger_phrases": ["整理会议纪要", "生成周报"],
            "tool_sequence": [{"tool_name": "web_search"}],
        }
        updated = await draft_svc.update_draft(
            db,
            organization_id=ORG,
            user_id=OWNER,
            draft_id=draft.id,
            payload=new_payload,
        )
        assert updated.payload_sha256 == svc.payload_digest(new_payload)

        skill, version = await draft_svc.submit_draft(
            db, organization_id=ORG, user_id=OWNER, draft_id=draft.id
        )
        assert version.review_status == "pending"
        assert skill.enabled_version_no is None
        assert version.provenance_json["personal_draft_id"] == draft.id
        submitted = await draft_svc.get_draft(
            db, organization_id=ORG, user_id=OWNER, draft_id=draft.id
        )
        assert submitted["status"] == "submitted"

        # 提交后不可编辑；重复提交 409。
        with pytest.raises(ConflictError):
            await draft_svc.update_draft(
                db,
                organization_id=ORG,
                user_id=OWNER,
                draft_id=draft.id,
                name="提交后改名",
            )
        with pytest.raises(ConflictError):
            await draft_svc.submit_draft(db, organization_id=ORG, user_id=OWNER, draft_id=draft.id)

        # 审核仍要求他人；通过后可以启用。
        await svc.review_version(
            db,
            organization_id=ORG,
            skill_id=skill.id,
            version_no=version.version_no,
            reviewer_id=REVIEWER,
            decision="approved",
        )
        enabled = await svc.enable_version(
            db,
            organization_id=ORG,
            skill_id=skill.id,
            version_no=version.version_no,
            user_id=REVIEWER,
        )
        assert enabled.enabled_version_no == version.version_no


async def test_submit_appends_to_existing_same_name_skill(factory):
    async with factory() as db:
        existing, _ = await svc.create_proposal(
            db,
            organization_id=ORG,
            user_id=REVIEWER,
            name="同名技能",
            payload=PAYLOAD,
        )
        draft = await draft_svc.create_draft(
            db,
            organization_id=ORG,
            user_id=OWNER,
            name="同名技能",
            payload=PAYLOAD,
        )
        skill, version = await draft_svc.submit_draft(
            db, organization_id=ORG, user_id=OWNER, draft_id=draft.id
        )
        assert skill.id == existing.id
        assert version.version_no == 2
        assert version.review_status == "pending"


async def test_clone_draft_copies_version_content(factory):
    async with factory() as db:
        source, source_version = await svc.create_proposal(
            db,
            organization_id=ORG,
            user_id=REVIEWER,
            name="来源技能",
            description="来源说明",
            payload=PAYLOAD,
        )
        draft = await draft_svc.create_draft_from_version(
            db,
            organization_id=ORG,
            user_id=OWNER,
            source_skill_id=source.id,
            source_version_no=source_version.version_no,
        )
        assert draft.name == "来源技能"
        assert draft.payload_sha256 == source_version.payload_sha256
        assert draft.source_skill_id == source.id
        assert draft.source_version_no == 1
        # 跨组织克隆来源 → 404。
        with pytest.raises(NotFoundError):
            await draft_svc.create_draft_from_version(
                db,
                organization_id=OTHER_ORG,
                user_id=OWNER,
                source_skill_id=source.id,
                source_version_no=1,
            )


def test_precedence_org_over_curated_and_drafts_never_effective():
    result = skill_precedence.merge_effective_catalog(
        org_skills=[{"name": "shared-skill", "description": "org"}],
        curated_skills=[
            {"name": "shared-skill", "description": "curated", "reference_count": 2},
            {"name": "global-only", "description": "global", "reference_count": 1},
        ],
        personal_drafts=[{"name": "my-private-draft"}],
    )
    names = [entry["name"] for entry in result["effective"]]
    assert result["effective"][0]["name"] == "shared-skill"
    assert result["effective"][0]["source"] == "org_approved"
    assert result["effective"][0]["precedence"] == 2
    assert "global-only" in names
    assert result["shadowed_curated"] == ["shared-skill"]
    assert result["personal_drafts_applied"] is False
    assert result["personal_draft_count"] == 1
    assert "my-private-draft" not in names
    # 数值顺序固定：org(2) > curated(1) > personal(0, 不生效)。
    assert (
        skill_precedence.PRECEDENCE_PERSONAL_DRAFT
        < skill_precedence.PRECEDENCE_CURATED
        < skill_precedence.PRECEDENCE_ORG_APPROVED
    )


async def test_discard_frees_quota_and_is_author_private(factory, monkeypatch):
    """丢弃草稿：终态留档、默认列表隐藏、释放 100 条配额；不能跨用户。"""
    monkeypatch.setattr(draft_svc, "MAX_DRAFTS_PER_USER", 1)
    async with factory() as db:
        first = await draft_svc.create_draft(
            db, organization_id=ORG, user_id=OWNER, name="丢弃我", payload=PAYLOAD
        )
        first_id = first.id
        with pytest.raises(ConflictError):
            await draft_svc.create_draft(
                db, organization_id=ORG, user_id=OWNER, name="超限", payload=PAYLOAD
            )
        await db.rollback()

        discarded = await draft_svc.discard_draft(
            db, organization_id=ORG, user_id=OWNER, draft_id=first_id
        )
        assert discarded.status == "discarded"
        assert await draft_svc.list_drafts(db, organization_id=ORG, user_id=OWNER) == []
        kept = await draft_svc.list_drafts(
            db, organization_id=ORG, user_id=OWNER, status="discarded"
        )
        assert [draft.id for draft in kept] == [first_id]

        # 配额已释放；提交后的草稿不能再丢弃；跨用户丢弃 404。
        second = await draft_svc.create_draft(
            db, organization_id=ORG, user_id=OWNER, name="新草稿", payload=PAYLOAD
        )
        await draft_svc.submit_draft(db, organization_id=ORG, user_id=OWNER, draft_id=second.id)
        with pytest.raises(ConflictError):
            await draft_svc.discard_draft(
                db, organization_id=ORG, user_id=OWNER, draft_id=second.id
            )
        with pytest.raises(NotFoundError):
            await draft_svc.discard_draft(
                db, organization_id=ORG, user_id=OTHER_USER, draft_id=first_id
            )
