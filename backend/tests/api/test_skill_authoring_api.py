"""批次六十 API：手工创作/克隆/回滚、个人草稿、导入导出、脚本执行、RBAC。

判别点（标题即变异点）：
- 作者自审 403；审核/启用/回滚/导出/导入/脚本执行 API Key 一律 403；
- 普通成员不能跨组织导入（403）；显式目标组织 + 管理员可跨组织导入；
- 导入只落 pending（enabled=false），响应与审计不含 payload/脚本正文；
- 草稿跨用户/跨组织 404，API Key 403；提交后 pending；
- 脚本默认关闭；开启后管理员可执行；失败也写 script_execute 元数据审计；
- 有效目录中 org 技能遮蔽同名 curated，个人草稿不生效。
"""

from __future__ import annotations

import base64
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.agent.service  # noqa: F401 — 触发全部工具注册
import app.agent.tools  # noqa: F401
import app.models  # noqa: F401
from app.api.v1.endpoints import org_skills as org_skills_ep
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.core.security import require_org_admin as real_require_org_admin
from app.exceptions import AuthorizationError, PayloadTooLargeError
from app.models.organization import Organization
from app.models.rbac import ORG_ADMIN_ROLE_NAME, Role, user_organization_role_association
from app.models.user import User
from app.services import org_skill_service as skill_service
from app.services import skill_bundle_service
from app.services.audit_service import audit_service
from app.services.organization_settings_service import organization_settings_service

ORG = 1
OTHER_ORG = 2
AUTHOR = 1
ADMIN = 2
MEMBER = 3

TRIGGER = "绝密触发词OMEGA"
PAYLOAD = {
    "schema_version": 1,
    "trigger_phrases": [TRIGGER],
    "tool_sequence": [{"tool_name": "search_knowledge_base"}],
}
SCRIPT_SOURCE = "print('api-script')\n"


@pytest.fixture
async def factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'skill-api.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add_all(
            [
                User(id=AUTHOR, username="author", email="a@e.com", hashed_password="x"),
                User(id=ADMIN, username="admin", email="b@e.com", hashed_password="x"),
                User(id=MEMBER, username="member", email="c@e.com", hashed_password="x"),
            ]
        )
        await db.flush()
        db.add_all(
            [
                Organization(id=ORG, name="Org", owner_id=AUTHOR),
                Organization(id=OTHER_ORG, name="Other", owner_id=MEMBER),
            ]
        )
        await db.commit()
    yield maker
    await engine.dispose()


@pytest.fixture(autouse=True)
def captured_audit(monkeypatch):
    calls: list[dict] = []

    async def _log(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(audit_service, "log_activity", _log)
    return calls


@pytest.fixture(autouse=True)
def patch_admin_gate(monkeypatch):
    async def _gate(_db, user, _organization_id):
        if user.id != ADMIN:
            raise AuthorizationError("需要组织管理员权限")

    monkeypatch.setattr(org_skills_ep, "require_org_admin", _gate)


class _Ctx:
    def __init__(self, user, factory, *, scopes=None, api_key_id=None):
        self.user = user
        self.factory = factory
        self.scopes = scopes
        self.api_key_id = api_key_id

    async def __aenter__(self):
        from app.main import app

        user = self.user
        user.api_key_scopes = list(self.scopes) if self.scopes is not None else None
        user.api_key_id = self.api_key_id

        async def _user():
            return user

        async def _db():
            async with self.factory() as session:
                yield session

        app.dependency_overrides[get_current_user] = _user
        app.dependency_overrides[get_db] = _db
        self.app = app
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://skill-api")
        return self.client

    async def __aexit__(self, exc_type, exc, tb):
        await self.client.aclose()
        self.app.dependency_overrides.pop(get_current_user, None)
        self.app.dependency_overrides.pop(get_db, None)
        return False


def _user(user_id=AUTHOR, org=ORG, *, superuser=False):
    return SimpleNamespace(
        id=user_id,
        username=f"user{user_id}",
        is_active=True,
        is_superuser=superuser,
        organization_id=org,
        role="user",
    )


async def _propose(client, **overrides):
    body = {"name": "季度总结", "payload": PAYLOAD}
    body.update(overrides)
    resp = await client.post("/api/v1/org-skills/proposals", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


async def _approve(client, skill_id, version_no):
    return await client.post(
        f"/api/v1/org-skills/{skill_id}/versions/{version_no}/approve", json={}
    )


async def _enable(client, skill_id, version_no):
    return await client.post(
        f"/api/v1/org-skills/{skill_id}/enable", json={"version_no": version_no}
    )


async def test_manual_authoring_clone_review_rollback(factory):
    async with _Ctx(_user(AUTHOR), factory) as ac:
        created = await _propose(ac)
        skill_id = created["skill"]["id"]
        assert created["version"]["review_status"] == "pending"

    async with _Ctx(_user(ADMIN), factory) as ac:
        # 作者自审 403（管理员本人提议的版本也不能自己批）。
        own_created = await _propose(ac, name="管理员自审技能")
        self_review = await _approve(ac, own_created["skill"]["id"], 1)
        assert self_review.status_code == 403
        assert self_review.json()["error_code"] == "ORG_SKILL_SELF_REVIEW"

        assert (await _approve(ac, skill_id, 1)).status_code == 200
        assert (await _enable(ac, skill_id, 1)).status_code == 200

    async with _Ctx(_user(AUTHOR), factory) as ac:
        clone = await ac.post(
            f"/api/v1/org-skills/{skill_id}/versions/1/clone",
            json={"skill_id": skill_id},
        )
        assert clone.status_code == 200, clone.text
        cloned = clone.json()["data"]
        assert cloned["version"]["version_no"] == 2
        assert cloned["version"]["review_status"] == "pending"
        assert cloned["version"]["provenance"]["cloned_from_version_no"] == 1

        diff = await ac.get(
            f"/api/v1/org-skills/{skill_id}/diff?base_version_no=1&target_version_no=2"
        )
        assert diff.status_code == 200
        assert diff.json()["data"]["trigger_phrases"]["added"] == []

    async with _Ctx(_user(ADMIN), factory) as ac:
        assert (await _approve(ac, skill_id, 2)).status_code == 200
        assert (await _enable(ac, skill_id, 2)).status_code == 200
        rollback = await ac.post(f"/api/v1/org-skills/{skill_id}/rollback", json={"version_no": 1})
        assert rollback.status_code == 200
        assert rollback.json()["data"]["enabled_version_no"] == 1


async def test_api_key_cannot_govern_author_drafts_or_bundles(factory):
    async with _Ctx(_user(AUTHOR), factory, scopes=["chat:write"], api_key_id="key-1") as ac:
        # 提议（chat:write）仍允许：它是 pending 提案，不是治理动作。
        created = await _propose(ac)
        skill_id = created["skill"]["id"]
        approve = await _approve(ac, skill_id, 1)
        assert approve.status_code == 403
        enable = await _enable(ac, skill_id, 1)
        assert enable.status_code == 403
        export = await ac.get(f"/api/v1/org-skills/{skill_id}/export")
        assert export.status_code == 403
        # 个人草稿是人的工作区，API Key 一律 403。
        draft = await ac.post(
            "/api/v1/skill-drafts",
            json={"name": "API Key 草稿", "payload": PAYLOAD},
        )
        assert draft.status_code == 403
        import_resp = await ac.post(
            "/api/v1/org-skills/import",
            json={
                "bundle": {
                    "manifest": {},
                    "skill_md": "",
                    "script": None,
                }
            },
        )
        assert import_resp.status_code == 403
        run = await ac.post(f"/api/v1/org-skills/{skill_id}/versions/1/script/run", json={})
        assert run.status_code == 403


async def test_personal_draft_isolation_and_submit(factory):
    async with _Ctx(_user(AUTHOR), factory) as ac:
        created = await ac.post(
            "/api/v1/skill-drafts",
            json={"name": "我的草稿", "payload": PAYLOAD},
        )
        assert created.status_code == 200, created.text
        draft_id = created.json()["data"]["id"]

        listed = await ac.get("/api/v1/skill-drafts")
        assert listed.status_code == 200
        assert listed.json()["data"]["total"] == 1

        updated = await ac.put(
            f"/api/v1/skill-drafts/{draft_id}",
            json={"description": "更新说明"},
        )
        assert updated.status_code == 200
        assert updated.json()["data"]["description"] == "更新说明"

        submitted = await ac.post(f"/api/v1/skill-drafts/{draft_id}/submit")
        assert submitted.status_code == 200, submitted.text
        payload = submitted.json()["data"]
        assert payload["version"]["review_status"] == "pending"
        assert payload["skill"]["enabled_version_no"] is None
        assert (await ac.post(f"/api/v1/skill-drafts/{draft_id}/submit")).status_code == 409

        # 丢弃草稿：终态留档、默认列表隐藏、重复丢弃 409。
        extra = await ac.post(
            "/api/v1/skill-drafts", json={"name": "可丢弃草稿", "payload": PAYLOAD}
        )
        extra_id = extra.json()["data"]["id"]
        discarded = await ac.post(f"/api/v1/skill-drafts/{extra_id}/discard")
        assert discarded.status_code == 200, discarded.text
        assert discarded.json()["data"]["status"] == "discarded"
        assert (await ac.post(f"/api/v1/skill-drafts/{extra_id}/discard")).status_code == 409
        listed_after = await ac.get("/api/v1/skill-drafts")
        assert listed_after.json()["data"]["total"] == 1

    # 同组织其他用户：列表空、详情 404。
    async with _Ctx(_user(MEMBER), factory) as other:
        listed = await other.get("/api/v1/skill-drafts")
        assert listed.json()["data"]["total"] == 0
        detail = await other.get(f"/api/v1/skill-drafts/{draft_id}")
        assert detail.status_code == 404


async def test_import_export_cross_org_and_audit_minimal(factory, captured_audit):
    async with _Ctx(_user(AUTHOR), factory) as ac:
        created = await _propose(ac)
        skill_id = created["skill"]["id"]
        version_no = created["version"]["version_no"]

    async with _Ctx(_user(ADMIN), factory) as ac:
        assert (await _approve(ac, skill_id, version_no)).status_code == 200
        assert (await _enable(ac, skill_id, version_no)).status_code == 200
        export = await ac.get(f"/api/v1/org-skills/{skill_id}/export")
        assert export.status_code == 200, export.text
        bundle = export.json()["data"]
        assert bundle["manifest"]["payload_sha256"]
        assert TRIGGER in bundle["skill_md"]
        # 审计只有元数据：不含触发词正文 / payload。
        export_audit = [c for c in captured_audit if c["action"] == "export_org_skill_bundle"]
        assert export_audit and TRIGGER not in export_audit[-1]["detail"]

        # 管理员跨组织导入 → pending 且 enabled=false。
        imported = await ac.post(
            "/api/v1/org-skills/import",
            json={"bundle": bundle, "target_organization_id": OTHER_ORG},
        )
        assert imported.status_code == 200, imported.text
        data = imported.json()["data"]
        assert data["created_new"] is True
        assert data["review_status"] == "pending"
        assert data["enabled"] is False
        assert data["skill"]["organization_id"] == OTHER_ORG
        assert data["skill"]["enabled_version_no"] is None
        import_audit = [c for c in captured_audit if c["action"] == "import_org_skill_bundle"]
        assert import_audit
        detail = import_audit[-1]["detail"]
        assert "payload_sha256" in detail and TRIGGER not in detail
        assert '"skill_md"' not in detail and '"source"' not in detail

        # zip 导入（base64）同样只落 pending。
        zip_bytes = skill_bundle_service.bundle_to_zip(bundle)
        zip_import = await ac.post(
            "/api/v1/org-skills/import",
            json={
                "archive_base64": base64.b64encode(zip_bytes).decode(),
                "target_organization_id": ORG,
            },
        )
        assert zip_import.status_code == 200, zip_import.text
        assert zip_import.json()["data"]["review_status"] == "pending"

    # 普通成员跨组织导入 → 403（显式目标 + 管理员要求）。
    async with _Ctx(_user(MEMBER, org=ORG), factory) as member_ac:
        denied = await member_ac.post(
            "/api/v1/org-skills/import",
            json={"bundle": bundle, "target_organization_id": OTHER_ORG},
        )
        assert denied.status_code == 403


async def test_script_execution_api_fail_closed_and_audit(factory, captured_audit, monkeypatch):
    async with factory() as db:
        await organization_settings_service.update_settings(
            db, ORG, {"skill_scripts_enabled": True}
        )
    async with _Ctx(_user(AUTHOR), factory) as ac:
        created = await _propose(ac, script={"entry": "main.py", "source": SCRIPT_SOURCE})
        skill_id = created["skill"]["id"]
        assert created["version"]["script_entry"] == "main.py"
    async with _Ctx(_user(ADMIN), factory) as ac:
        assert (await _approve(ac, skill_id, 1)).status_code == 200

    from app.services import skill_script_service

    async def _fake_run(code, **kwargs):
        return "script output"

    monkeypatch.setattr(skill_script_service, "resolve_sandbox_mode", lambda: "docker")
    monkeypatch.setattr(skill_script_service, "run_in_docker", _fake_run)
    async with _Ctx(_user(ADMIN), factory) as ac:
        run = await ac.post(f"/api/v1/org-skills/{skill_id}/versions/1/script/run", json={})
        assert run.status_code == 200, run.text
        assert run.json()["data"]["output"] == "script output"
    audits = [c for c in captured_audit if c["action"] == "script_execute"]
    assert audits
    detail = audits[-1]["detail"]
    assert "script_sha256" in detail and "duration_ms" in detail
    assert SCRIPT_SOURCE not in detail
    assert "script output" not in detail

    async with _Ctx(_user(MEMBER), factory) as ac:
        denied = await ac.post(f"/api/v1/org-skills/{skill_id}/versions/1/script/run", json={})
        assert denied.status_code == 403

    async with factory() as db:
        await organization_settings_service.update_settings(
            db, ORG, {"skill_scripts_enabled": False}
        )
    async with _Ctx(_user(ADMIN), factory) as ac:
        disabled = await ac.post(f"/api/v1/org-skills/{skill_id}/versions/1/script/run", json={})
        assert disabled.status_code == 400
        assert disabled.json()["error_code"] == "SKILL_SCRIPTS_DISABLED"
    failed_audits = [
        c
        for c in captured_audit
        if c["action"] == "script_execute" and '"outcome": "error"' in c["detail"]
    ]
    assert failed_audits
    assert generated_error_detail_is_metadata_only(failed_audits[-1]["detail"])


def _valid_bundle(name: str = "跨组织导入技能") -> dict:
    manifest = {
        "format": skill_bundle_service.BUNDLE_FORMAT,
        "schema_version": 1,
        "name": name,
        "description": None,
        "version": 1,
        "triggers": PAYLOAD["trigger_phrases"],
        "tools": [step["tool_name"] for step in PAYLOAD["tool_sequence"]],
        "payload_sha256": skill_service.payload_digest(PAYLOAD),
        "script": None,
    }
    return {
        "manifest": manifest,
        "skill_md": skill_bundle_service.build_skill_md(
            name=name, description=None, payload=PAYLOAD
        ),
        "script": None,
    }


async def test_import_request_body_is_bounded_before_json_parse(factory):
    """原始请求体 >8MB：必须在 JSON 解析前拒绝（413，而非解析/500）。"""
    async with _Ctx(_user(ADMIN), factory) as ac:
        raw = b'{"bundle": {"x": "' + b"a" * (8 * 1024 * 1024) + b'"}}'
        resp = await ac.post(
            "/api/v1/org-skills/import",
            content=raw,
            headers={"content-type": "application/json"},
        )
        assert resp.status_code == 413
        assert resp.json()["error_code"] == "PAYLOAD_TOO_LARGE"


async def test_import_body_bytes_bound_without_content_length(factory):
    """无 Content-Length（chunked/伪造头）时仍按实际读取字节拒绝 >8MB。

    该用例刻意不经过 ASGI 客户端：httpx 会为 bytes 自动带 Content-Length，
    只测 header 分支无法杀死「移除实际字节判长」的变异。
    """

    class _FakeRequest:
        headers: dict[str, str] = {}

        async def stream(self):
            # 无 Content-Length 的 chunked 体：分块累计越界即拒绝。
            yield b"x" * (skill_bundle_service.MAX_IMPORT_REQUEST_BYTES)
            yield b"overflow"

    async with factory() as db:
        with pytest.raises(PayloadTooLargeError) as excinfo:
            await org_skills_ep.import_org_skill_bundle(
                _FakeRequest(), db=db, current_user=_user(ADMIN)
            )
        assert excinfo.value.error_code == "PAYLOAD_TOO_LARGE"


async def test_corrupt_zip_import_returns_400_not_500(factory):
    async with _Ctx(_user(ADMIN), factory) as ac:
        resp = await ac.post(
            "/api/v1/org-skills/import",
            json={"archive_base64": base64.b64encode(b"not a zip").decode()},
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["error_code"] == "SKILL_BUNDLE_INVALID"


async def test_cross_org_import_uses_real_org_admin_gate(factory, monkeypatch):
    """跨组织导入走真实 require_org_admin（非 stub）：角色在目标组织才放行。"""
    monkeypatch.setattr(org_skills_ep, "require_org_admin", real_require_org_admin)
    async with factory() as db:
        db.add(Role(id=99, name=ORG_ADMIN_ROLE_NAME, is_system_role=True))
        await db.flush()
        await db.execute(
            insert(user_organization_role_association).values(
                user_id=ADMIN, organization_id=OTHER_ORG, role_id=99
            )
        )
        await db.commit()

    bundle = _valid_bundle()
    # 普通成员：跨组织 403。
    async with _Ctx(_user(MEMBER, org=ORG), factory) as ac:
        denied = await ac.post(
            "/api/v1/org-skills/import",
            json={"bundle": bundle, "target_organization_id": OTHER_ORG},
        )
        assert denied.status_code == 403

    # ADMIN 虽以 ORG 为当前组织，但在 OTHER_ORG 拥有 OrgAdmin 角色 → 放行。
    async with _Ctx(_user(ADMIN, org=ORG), factory) as ac:
        imported = await ac.post(
            "/api/v1/org-skills/import",
            json={"bundle": bundle, "target_organization_id": OTHER_ORG},
        )
        assert imported.status_code == 200, imported.text
        data = imported.json()["data"]
        assert data["skill"]["organization_id"] == OTHER_ORG
        assert data["review_status"] == "pending"
        assert data["skill"]["enabled_version_no"] is None


async def test_effective_catalog_precedence(factory, monkeypatch):
    async with _Ctx(_user(AUTHOR), factory) as ac:
        created = await _propose(ac, name="ai-podcast")
        skill_id = created["skill"]["id"]
        draft = await ac.post("/api/v1/skill-drafts", json={"name": "私有草稿", "payload": PAYLOAD})
        assert draft.status_code == 200
    async with _Ctx(_user(ADMIN), factory) as ac:
        assert (await _approve(ac, skill_id, 1)).status_code == 200
        assert (await _enable(ac, skill_id, 1)).status_code == 200

    from app.agent.curated_skills import curated_skill_registry

    monkeypatch.setattr(curated_skill_registry, "load_all", lambda: 0)
    monkeypatch.setattr(
        curated_skill_registry,
        "list_summaries",
        lambda: [
            {"name": "ai-podcast", "description": "curated", "reference_count": 3},
            {"name": "global-only", "description": "global", "reference_count": 1},
        ],
    )
    # 用草稿作者本人查询：草稿计数=1 但永不进入 effective。
    async with _Ctx(_user(AUTHOR), factory) as ac:
        resp = await ac.get("/api/v1/org-skills/effective")
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        entries = {entry["name"]: entry for entry in data["effective"]}
        assert entries["ai-podcast"]["source"] == "org_approved"
        assert entries["ai-podcast"]["precedence"] == 2
        assert "ai-podcast" in data["shadowed_curated"]
        assert entries["global-only"]["source"] == "curated"
        assert data["personal_drafts_applied"] is False
        assert data["personal_draft_count"] == 1
        assert "私有草稿" not in entries


def generated_error_detail_is_metadata_only(detail: str) -> bool:
    """失败审计同样只含元数据：无脚本源码/输出正文。"""
    return SCRIPT_SOURCE not in detail and "script output" not in detail
