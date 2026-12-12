"""批次七十三：通用评测平台 API（真实 SQLite + ASGI）。

判别性覆盖（标题即变异点）：

- 数据集 CRUD/导入导出/秘密拒绝；成员不能写组织作用域数据集；
- 个人数据集对他人不可见（404）；跨组织 404；API Key scope 读写分离；
- 标注队列：并发安全认领（服务层另有 CAS 用例）、完成/跳过、审计不含正文；
- 在线采样：管理员开关、比例、每日上限、PII/秘密脱敏、推进标注队列；
- 实验：A/B 描述统计（无显著性承诺）、失败隔离（服务层）、预算 429、
  live 模式缺 LLM -> 503、成员只读自己的实验。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.models.eval_platform import EvalAnnotation, EvalExperiment, EvalExperimentRun
from app.models.organization import Organization
from app.models.organization_settings import OrganizationSettings
from app.models.rbac import PermissionType, Role, user_organization_role_association
from app.models.user import User

ORG = 1
OTHER_ORG = 2
ADMIN = 1
MEMBER = 2
MEMBER2 = 3
OTHER_ADMIN = 4


@pytest.fixture(autouse=True)
def audit_calls(monkeypatch):
    calls: list[dict] = []

    async def fake(*args, **kwargs):
        calls.append(kwargs)
        return

    monkeypatch.setattr("app.services.audit_service.audit_service.log_activity", fake)
    return calls


@pytest.fixture()
async def factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'eval-api.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add_all(
            [
                Organization(id=ORG, name="OrgA", owner_id=ADMIN),
                Organization(id=OTHER_ORG, name="OrgB", owner_id=OTHER_ADMIN),
            ]
        )
        for uid, org in (
            (ADMIN, ORG),
            (MEMBER, ORG),
            (MEMBER2, ORG),
            (OTHER_ADMIN, OTHER_ORG),
        ):
            db.add(
                User(
                    id=uid,
                    username=f"user{uid}",
                    email=f"user{uid}@example.com",
                    hashed_password="x",
                    role="user",
                    is_active=True,
                    organization_id=org,
                )
            )
        await db.flush()
        role = Role(name="OrgAdmin", description="组织管理员", is_system_role=False)
        db.add(role)
        await db.flush()
        await db.execute(
            user_organization_role_association.insert(),
            [
                {"user_id": ADMIN, "organization_id": ORG, "role_id": role.id},
                {"user_id": OTHER_ADMIN, "organization_id": OTHER_ORG, "role_id": role.id},
            ],
        )
        await db.commit()
    yield maker
    await engine.dispose()


class _Ctx:
    def __init__(self, user, factory):
        self.user = user
        self.factory = factory

    async def __aenter__(self):
        from app.main import app

        async def _user():
            return self.user

        async def _db():
            async with self.factory() as session:
                yield session

        app.dependency_overrides[get_current_user] = _user
        app.dependency_overrides[get_db] = _db
        self.app = app
        self.client = AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://eval",
        )
        return self.client

    async def __aexit__(self, exc_type, exc, tb):
        await self.client.aclose()
        self.app.dependency_overrides.pop(get_current_user, None)
        self.app.dependency_overrides.pop(get_db, None)
        return False


def _user(uid: int, org: int = ORG, *, scopes=None, api_key: bool = False) -> SimpleNamespace:
    user = SimpleNamespace(
        id=uid,
        username=f"user{uid}",
        email=f"user{uid}@example.com",
        is_active=True,
        is_superuser=False,
        organization_id=org,
        role="user",
    )
    if scopes is not None:
        user.api_key_scopes = scopes
    if api_key:
        user.api_key_id = f"key-{uid}"
        user.token_organization_id = org
    return user


def _grant_read_write(monkeypatch):
    async def _grant(_db, _user_obj, organization_id=None):
        return {PermissionType.SEARCH_KNOWLEDGE_BASE.value}

    monkeypatch.setattr("app.core.security.permission_service.get_user_permissions", _grant)


async def _create_dataset(ac, *, name="ds", scope="org"):
    r = await ac.post(
        "/api/v1/evaluation/datasets",
        json={"name": name, "description": "d", "scope": scope},
    )
    assert r.status_code == 200, r.text
    return r.json()["data"]


async def _create_case(ac, dataset_id, *, key, input_text, expected=None):
    r = await ac.post(
        f"/api/v1/evaluation/datasets/{dataset_id}/cases",
        json={
            "case_key": key,
            "input": input_text,
            "expected_output": expected,
            "source": "custom",
        },
    )
    assert r.status_code == 200, r.text
    return r.json()["data"]


async def _create_experiment(ac, dataset_id, *, name="exp", mode="simulated"):
    payload = {
        "name": name,
        "dataset_id": dataset_id,
        "config_a": {
            "retriever": "vector",
            "rerank": False,
            "prompt": "A {input}",
            "model": "m-a",
            "mode": mode,
            "price_per_1k_input": 1.0,
            "price_per_1k_output": 2.0,
        },
        "config_b": {
            "retriever": "hybrid",
            "rerank": True,
            "prompt": "B {input}",
            "model": "m-b",
            "mode": mode,
            "price_per_1k_input": 0.5,
            "price_per_1k_output": 1.0,
        },
    }
    r = await ac.post("/api/v1/evaluation/experiments", json=payload)
    assert r.status_code == 200, r.text
    return r.json()["data"]


async def test_dataset_crud_import_export_and_secret_reject(factory, monkeypatch):
    _grant_read_write(monkeypatch)
    async with _Ctx(_user(ADMIN), factory) as ac:
        dataset = await _create_dataset(ac, name="docs")
        assert dataset["scope"] == "org" and dataset["case_count"] == 0

        listed = await ac.get("/api/v1/evaluation/datasets")
        assert listed.status_code == 200
        assert listed.json()["data"]["total"] == 1

        detail = await ac.get(f"/api/v1/evaluation/datasets/{dataset['id']}")
        assert detail.status_code == 200
        assert detail.json()["data"]["annotation_stats"]["total"] == 0

        case = await _create_case(ac, dataset["id"], key="k1", input_text="hello", expected="hi")
        assert case["case_key"] == "k1"

        duplicate = await ac.post(
            f"/api/v1/evaluation/datasets/{dataset['id']}/cases",
            json={"case_key": "k1", "input": "other"},
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["error_code"] == "EVAL_CASE_KEY_EXISTS"

        secret = await ac.post(
            f"/api/v1/evaluation/datasets/{dataset['id']}/cases",
            json={
                "case_key": "leak",
                "input": "token sk-test-not-a-real-key",
            },
        )
        assert secret.status_code == 400
        assert secret.json()["error_code"] == "EVAL_CASE_SECRET_DETECTED"
        assert "sk-test-not-a-real-key" not in secret.text

        imported = await ac.post(
            f"/api/v1/evaluation/datasets/{dataset['id']}/import",
            json={
                "format": "json",
                "source": "custom",
                "content": json.dumps(
                    [
                        {"case_key": "i1", "input": "imported"},
                        {"case_key": "bad", "input": "api_key=test-aws-key-not-real"},
                    ]
                ),
            },
        )
        assert imported.status_code == 200, imported.text
        assert imported.json()["data"]["imported"] == 1
        assert imported.json()["data"]["failed"] == 1

        exported = await ac.get(
            f"/api/v1/evaluation/datasets/{dataset['id']}/export", params={"format": "csv"}
        )
        assert exported.status_code == 200
        assert "attachment" in exported.headers["content-disposition"]
        assert exported.text.lstrip("﻿").startswith("case_key,input")
        assert "sk-test-not-a-real-key" not in exported.text

    # 成员不能建组织数据集，但可以建个人数据集；也不能写别人的组织数据集。
    async with _Ctx(_user(MEMBER), factory) as ac:
        denied = await ac.post(
            "/api/v1/evaluation/datasets",
            json={"name": "member-org", "scope": "org"},
        )
        assert denied.status_code == 403
        personal = await _create_dataset(ac, name="member-personal", scope="personal")
        assert personal["scope"] == "personal"
        add_case = await ac.post(
            f"/api/v1/evaluation/datasets/{dataset['id']}/cases",
            json={"case_key": "nope", "input": "x"},
        )
        assert add_case.status_code == 403
        source_import = await ac.post(
            f"/api/v1/evaluation/datasets/{dataset['id']}/import-source",
            json={"source": "golden", "limit": 1},
        )
        assert source_import.status_code == 403


async def test_dataset_visibility_rbac_api_key_and_cross_org(factory, monkeypatch):
    _grant_read_write(monkeypatch)
    async with _Ctx(_user(MEMBER), factory) as ac:
        personal = await _create_dataset(ac, name="private", scope="personal")
        await _create_case(ac, personal["id"], key="private-1", input_text="private q")
        queued = await ac.post(f"/api/v1/evaluation/datasets/{personal['id']}/queue")
        assert queued.status_code == 200
        assert queued.json()["data"]["created"] == 1
    async with factory() as db:
        private_annotation_id = (
            await db.execute(
                select(EvalAnnotation.id).where(EvalAnnotation.dataset_id == personal["id"])
            )
        ).scalar_one()
    async with _Ctx(_user(MEMBER2), factory) as ac:
        hidden = await ac.get(f"/api/v1/evaluation/datasets/{personal['id']}")
        assert hidden.status_code == 404
        listed = await ac.get("/api/v1/evaluation/datasets")
        assert personal["id"] not in {item["id"] for item in listed.json()["data"]["items"]}
        other_member = await ac.get("/api/v1/evaluation/datasets", params={"scope": "personal"})
        assert other_member.json()["data"]["total"] == 0
        private_claim = await ac.post(
            "/api/v1/evaluation/annotations/claim",
            json={"dataset_id": personal["id"], "limit": 10},
        )
        assert private_claim.status_code == 200
        assert private_claim.json()["data"]["claimed"] == 0
        private_complete = await ac.post(
            f"/api/v1/evaluation/annotations/{private_annotation_id}/complete",
            json={"label": "hijack", "score": 5},
        )
        assert private_complete.status_code == 404
    async with _Ctx(_user(ADMIN), factory) as ac:
        visible = await ac.get(f"/api/v1/evaluation/datasets/{personal['id']}")
        assert visible.status_code == 200
    async with _Ctx(_user(OTHER_ADMIN, org=OTHER_ORG), factory) as ac:
        cross = await ac.get(f"/api/v1/evaluation/datasets/{personal['id']}")
        assert cross.status_code == 404

    # 只读 API Key：读 200，写 403（缺 knowledge:write）。
    async with _Ctx(_user(MEMBER2, scopes=["knowledge:read"], api_key=True), factory) as ac:
        readable = await ac.get("/api/v1/evaluation/datasets")
        assert readable.status_code == 200
        write_denied = await ac.post(
            "/api/v1/evaluation/datasets", json={"name": "via-key", "scope": "personal"}
        )
        assert write_denied.status_code == 403

    # 有 scope 但缺 RBAC 权限：403（防止只凭 API Key scope 绕过 RBAC）。
    async def _deny(_db, _user_obj, organization_id=None):
        return set()

    monkeypatch.setattr("app.core.security.permission_service.get_user_permissions", _deny)
    async with _Ctx(_user(MEMBER), factory) as ac:
        no_rbac = await ac.get("/api/v1/evaluation/datasets")
        assert no_rbac.status_code == 403


async def test_annotation_claim_complete_skip_and_audit_no_content(
    factory, monkeypatch, audit_calls
):
    _grant_read_write(monkeypatch)
    async with _Ctx(_user(ADMIN), factory) as ac:
        dataset = await _create_dataset(ac, name="queue")
        for index in range(3):
            await _create_case(ac, dataset["id"], key=f"q{index}", input_text=f"question {index}")
        queued = await ac.post(f"/api/v1/evaluation/datasets/{dataset['id']}/queue")
        assert queued.status_code == 200
        assert queued.json()["data"]["created"] == 3

    async with _Ctx(_user(MEMBER), factory) as ac:
        claimed = await ac.post(
            "/api/v1/evaluation/annotations/claim",
            json={"dataset_id": dataset["id"], "limit": 2},
        )
        assert claimed.status_code == 200, claimed.text
        items = claimed.json()["data"]["items"]
        assert len(items) == 2
        assert {item["annotator_id"] for item in items} == {MEMBER}

        done = await ac.post(
            f"/api/v1/evaluation/annotations/{items[0]['id']}/complete",
            json={"label": "good-note", "score": 4, "notes": "secret notes text"},
        )
        assert done.status_code == 200, done.text
        assert done.json()["data"]["status"] == "done"

        skipped = await ac.post(
            f"/api/v1/evaluation/annotations/{items[1]['id']}/skip",
            json={"notes": "not applicable"},
        )
        assert skipped.status_code == 200
        assert skipped.json()["data"]["status"] == "skip"

        stats = await ac.get(
            "/api/v1/evaluation/annotations/stats", params={"dataset_id": dataset["id"]}
        )
        assert stats.status_code == 200
        assert stats.json()["data"]["total"] == 3  # 成员可见：自己的 2 条 + 未认领 1 条

    async with _Ctx(_user(ADMIN), factory) as ac:
        listing = await ac.get(
            "/api/v1/evaluation/annotations", params={"dataset_id": dataset["id"]}
        )
        pending = [item for item in listing.json()["data"]["items"] if item["status"] == "pending"]
        assert len(pending) == 1
        admin_done = await ac.post(
            f"/api/v1/evaluation/annotations/{pending[0]['id']}/complete",
            json={"label": "admin-label", "score": 5},
        )
        assert admin_done.status_code == 200
        assert admin_done.json()["data"]["annotator_id"] == ADMIN

    # 成员看不到别人已认领/完成的标注项（404，不泄露存在性）。
    async with _Ctx(_user(MEMBER2), factory) as ac:
        invisible = await ac.post(
            f"/api/v1/evaluation/annotations/{pending[0]['id']}/complete",
            json={"label": "hijack"},
        )
        assert invisible.status_code == 404

    combined = json.dumps(
        [
            {
                key: call.get(key)
                for key in ("action", "target_type", "target_id", "detail", "user_id")
            }
            for call in audit_calls
        ],
        ensure_ascii=False,
    )
    assert "good-note" not in combined
    assert "secret notes text" not in combined
    assert "admin-label" not in combined


async def test_sampling_settings_redaction_cap_and_promote(factory, monkeypatch):
    _grant_read_write(monkeypatch)
    async with _Ctx(_user(ADMIN), factory) as ac:
        dataset = await _create_dataset(ac, name="samples")
        settings = await ac.put(
            "/api/v1/evaluation/sampling/settings",
            json={
                "enabled": True,
                "sample_rate": 1.0,
                "max_per_day": 2,
                "retention_days": 7,
                "target_dataset_id": dataset["id"],
            },
        )
        assert settings.status_code == 200, settings.text
        assert settings.json()["data"]["enabled"] is True

        first = await ac.post(
            "/api/v1/evaluation/sampling/capture",
            json={
                "source": "run",
                "source_ref": "run-1",
                "payload": {
                    "input": "email alice@example.com phone 13800138000",
                    "api_key": "sk-test-not-a-real-key",
                },
            },
        )
        assert first.status_code == 200, first.text
        body = first.json()["data"]
        assert body["status"] == "captured"
        stored = json.dumps(body["sample"]["payload"], ensure_ascii=False)
        assert "alice@example.com" not in stored
        assert "13800138000" not in stored
        assert "sk-test-not-a-real-key" not in stored
        assert body["sample"]["redaction_count"] >= 2

        second = await ac.post(
            "/api/v1/evaluation/sampling/capture",
            json={"source": "run", "payload": {"input": "second sample"}},
        )
        assert second.json()["data"]["status"] == "captured"
        capped = await ac.post(
            "/api/v1/evaluation/sampling/capture",
            json={"source": "run", "payload": {"input": "third sample"}},
        )
        assert capped.json()["data"]["status"] == "skipped"
        assert capped.json()["data"]["reason"] == "daily_cap_reached"

        samples = await ac.get("/api/v1/evaluation/sampling/samples")
        assert samples.status_code == 200
        assert samples.json()["data"]["total"] == 2

        promote = await ac.post(
            "/api/v1/evaluation/sampling/promote",
            json={
                "dataset_id": dataset["id"],
                "sample_ids": [
                    first.json()["data"]["sample"]["id"],
                    second.json()["data"]["sample"]["id"],
                ],
            },
        )
        assert promote.status_code == 200, promote.text
        assert promote.json()["data"]["promoted"] == 2
        assert promote.json()["data"]["annotations_created"] == 2

        cases = await ac.get(f"/api/v1/evaluation/datasets/{dataset['id']}/cases")
        assert {item["source"] for item in cases.json()["data"]["items"]} == {"online"}

    async with _Ctx(_user(MEMBER), factory) as ac:
        denied_settings = await ac.get("/api/v1/evaluation/sampling/settings")
        assert denied_settings.status_code == 403
        denied_capture = await ac.post(
            "/api/v1/evaluation/sampling/capture",
            json={"source": "run", "payload": {"input": "member"}},
        )
        assert denied_capture.status_code == 403


async def test_experiment_run_comparison_budget_and_live_gate(factory, monkeypatch):
    _grant_read_write(monkeypatch)
    async with _Ctx(_user(ADMIN), factory) as ac:
        dataset = await _create_dataset(ac, name="ab-api")
        await _create_case(ac, dataset["id"], key="a", input_text="in-a", expected="alpha")
        await _create_case(ac, dataset["id"], key="b", input_text="in-b", expected="beta")

    async with _Ctx(_user(MEMBER), factory) as ac:
        experiment = await _create_experiment(ac, dataset["id"], name="member-exp")
        run = await ac.post(f"/api/v1/evaluation/experiments/{experiment['id']}/run")
        assert run.status_code == 200, run.text
        data = run.json()["data"]
        assert data["status"] == "completed"
        assert len(data["runs"]) == 4
        assert data["comparison"]["variants"]["a"]["exact_match_rate"] == 1.0
        assert data["comparison"]["significance"]["evaluated"] is False

        compared = await ac.get(f"/api/v1/evaluation/experiments/{experiment['id']}/comparison")
        assert compared.status_code == 200
        assert compared.json()["data"]["no_statistical_claims"] is True

    async with _Ctx(_user(MEMBER2), factory) as ac:
        hidden = await ac.get(f"/api/v1/evaluation/experiments/{experiment['id']}")
        assert hidden.status_code == 404
        own_list = await ac.get("/api/v1/evaluation/experiments")
        assert own_list.json()["data"]["total"] == 0
    async with _Ctx(_user(ADMIN), factory) as ac:
        visible = await ac.get(f"/api/v1/evaluation/experiments/{experiment['id']}")
        assert visible.status_code == 200
        case_list = await ac.get(f"/api/v1/evaluation/datasets/{dataset['id']}/cases")
        case_id = case_list.json()["data"]["items"][0]["id"]
        blocked_delete = await ac.delete(
            f"/api/v1/evaluation/datasets/{dataset['id']}/cases/{case_id}"
        )
        assert blocked_delete.status_code == 409, blocked_delete.text
        assert blocked_delete.json()["error_code"] == "EVAL_CASE_IN_USE"
        after_delete = await ac.get(f"/api/v1/evaluation/experiments/{experiment['id']}")
        assert len(after_delete.json()["data"]["runs"]) == 4

    # 预算闸门：quota=0 -> 429，且不产生半截运行。
    async with factory() as db:
        db.add(OrganizationSettings(organization_id=ORG, monthly_token_quota=0))
        await db.commit()
    from app.services.organization_settings_service import (
        invalidate_quota_cache,
        invalidate_quota_snapshot,
    )

    invalidate_quota_cache()
    invalidate_quota_snapshot(ORG)
    async with _Ctx(_user(MEMBER), factory) as ac:
        blocked = await ac.post(f"/api/v1/evaluation/experiments/{experiment['id']}/run")
        assert blocked.status_code == 429, blocked.text
        assert blocked.json()["error_code"] == "ORG_TOKEN_QUOTA_EXCEEDED"
    async with factory() as db:
        row = (
            await db.execute(select(EvalExperiment).where(EvalExperiment.id == experiment["id"]))
        ).scalar_one()
        assert row.status == "completed"
        run_count = len(
            (
                await db.execute(
                    select(EvalExperimentRun).where(
                        EvalExperimentRun.experiment_id == experiment["id"]
                    )
                )
            )
            .scalars()
            .all()
        )
        assert run_count == 4

    # live 模式在 LLM 未配置时 503（绝不静默降级成模拟结果）。
    async def _no_llm(_db, _user_obj):
        return SimpleNamespace(client=None, model="m", source="platform")

    monkeypatch.setattr("app.services.llm_settings_service.resolve_for_user", _no_llm)
    async with _Ctx(_user(MEMBER), factory) as ac:
        live = await _create_experiment(ac, dataset["id"], name="live-exp", mode="live")
        live_run = await ac.post(f"/api/v1/evaluation/experiments/{live['id']}/run")
        assert live_run.status_code == 503
        assert live_run.json()["error_code"] == "LLM_NOT_CONFIGURED"

    # 跨组织：用别组织的管理员身份建实验（数据集不可见 -> 404）。
    async with _Ctx(_user(OTHER_ADMIN, org=OTHER_ORG), factory) as ac:
        cross = await ac.post(
            "/api/v1/evaluation/experiments",
            json={
                "name": "cross",
                "dataset_id": dataset["id"],
                "config_a": {"mode": "simulated", "prompt": "A"},
                "config_b": {"mode": "simulated", "prompt": "B", "rerank": True},
            },
        )
        assert cross.status_code == 404
