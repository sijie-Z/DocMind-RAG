"""批次八十三 API：在线看板 / 样本评委 / 回归告警端点（管理员边界 + 审计无正文）。"""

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
from app.core.time_utils import utcnow
from app.models.eval_platform import EvalDataset, EvalOnlineSample
from app.models.organization import Organization
from app.models.rbac import (
    ORG_ADMIN_ROLE_NAME,
    PermissionType,
    Role,
    user_organization_role_association,
)
from app.models.user import User
from app.services import eval_online_loop_service as loop_service

ORG = 1
OTHER_ORG = 2
ADMIN = 1
MEMBER = 2
OTHER_ADMIN = 4
SECRET_BODY = "private-contract-text-do-not-audit"


@pytest.fixture(autouse=True)
def audit_calls(monkeypatch):
    calls: list[dict] = []

    async def fake(*args, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr("app.services.audit_service.audit_service.log_activity", fake)
    return calls


@pytest.fixture()
async def factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'batch83-api.db'}")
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
        for uid, org in ((ADMIN, ORG), (MEMBER, ORG), (OTHER_ADMIN, OTHER_ORG)):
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
        role = Role(name=ORG_ADMIN_ROLE_NAME, description="org admin", is_system_role=False)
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
            base_url="http://batch83",
        )
        return self.client

    async def __aexit__(self, exc_type, exc, tb):
        await self.client.aclose()
        self.app.dependency_overrides.pop(get_current_user, None)
        self.app.dependency_overrides.pop(get_db, None)
        return False


def _user(uid: int, org: int = ORG) -> SimpleNamespace:
    return SimpleNamespace(
        id=uid,
        username=f"user{uid}",
        email=f"user{uid}@example.com",
        is_active=True,
        is_superuser=False,
        organization_id=org,
        role="user",
    )


def _grant_read_write(monkeypatch):
    async def _grant(_db, _user_obj, organization_id=None):
        return {PermissionType.SEARCH_KNOWLEDGE_BASE.value}

    monkeypatch.setattr("app.core.security.permission_service.get_user_permissions", _grant)


async def _seed_sample(factory, *, org=ORG, ref="chat:api-1", payload=None, **overrides):
    async with factory() as db:
        row = EvalOnlineSample(
            organization_id=org,
            source="chat",
            run_ref=ref,
            source_ref=ref,
            sample_rate=1.0,
            payload_hash=f"hash-{ref}",
            payload_json=payload or {"input": SECRET_BODY, "answer": SECRET_BODY},
            redaction_count=0,
            status="pending",
            captured_at=utcnow(),
            created_at=utcnow(),
            **overrides,
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return int(row.id)


@pytest.mark.asyncio
async def test_dashboard_settings_regression_api_and_admin_gates(factory, monkeypatch, audit_calls):
    _grant_read_write(monkeypatch)
    sample_id = await _seed_sample(
        factory,
        judged_score=0.8,
        judge_status="judged",
        judge_model="fake-model",
        judge_cost_usd=0.002,
    )
    assert sample_id
    async with factory() as db:
        db.add(
            EvalDataset(
                organization_id=OTHER_ORG,
                name="other",
                scope="org",
                owner_key="org",
                created_by=OTHER_ADMIN,
            )
        )
        await db.commit()
        other_ds = (await db.execute(select(EvalDataset))).scalar_one()

    async with _Ctx(_user(ADMIN), factory) as ac:
        settings = await ac.put(
            "/api/v1/evaluation/sampling/settings",
            json={
                "enabled": True,
                "sample_rate": 1.0,
                "regression_alert_enabled": True,
                "regression_metric": "auto_score",
                "regression_threshold": 0.2,
                "regression_min_samples": 2,
                "regression_window_hours": 24,
                "regression_baseline_hours": 168,
            },
        )
        assert settings.status_code == 200, settings.text
        data = settings.json()["data"]
        assert data["regression_alert_enabled"] is True
        assert data["regression_metric"] == "auto_score"
        assert data["regression_threshold"] == 0.2
        assert data["regression_min_samples"] == 2
        assert data["regression_window_hours"] == 24
        assert data["regression_baseline_hours"] == 168

        dash = await ac.get("/api/v1/evaluation/sampling/dashboard", params={"window_days": 7})
        assert dash.status_code == 200, dash.text
        body = dash.json()["data"]
        assert body["sampling"]["total"] == 1
        assert body["auto_scores"]["avg"] == pytest.approx(0.8)
        assert body["cost"]["total_usd"] == pytest.approx(0.002)
        assert SECRET_BODY not in dash.text

        filtered = await ac.get(
            "/api/v1/evaluation/sampling/dashboard",
            params={"window_days": 7, "source": "chat"},
        )
        assert filtered.status_code == 200
        assert filtered.json()["data"]["sampling"]["total"] == 1

        cross = await ac.get(
            "/api/v1/evaluation/sampling/dashboard",
            params={"dataset_id": other_ds.id},
        )
        assert cross.status_code == 404, cross.text

        # 回归检查同样校验 dataset 归属（跨组织 → 404）。
        cross_check = await ac.post(
            "/api/v1/evaluation/sampling/regression/check",
            json={"dataset_id": other_ds.id},
        )
        assert cross_check.status_code == 404, cross_check.text

        check = await ac.post("/api/v1/evaluation/sampling/regression/check", json={})
        assert check.status_code == 200, check.text
        check_data = check.json()["data"]
        assert check_data["status"] == "insufficient_data"  # min_samples=2 > 1 sample

        alerts = await ac.get("/api/v1/evaluation/sampling/regression/alerts")
        assert alerts.status_code == 200
        assert alerts.json()["data"]["items"] == []

        # 禁用（默认关闭场景）：显式关闭后检查返回 disabled。
        await ac.put(
            "/api/v1/evaluation/sampling/settings",
            json={"regression_alert_enabled": False},
        )
        check_off = await ac.post("/api/v1/evaluation/sampling/regression/check", json={})
        assert check_off.json()["data"]["status"] == "disabled"

    async with _Ctx(_user(MEMBER), factory) as ac:
        for path in (
            "/api/v1/evaluation/sampling/dashboard",
            "/api/v1/evaluation/sampling/regression/alerts",
        ):
            denied = await ac.get(path)
            assert denied.status_code == 403, (path, denied.text)
        denied_check = await ac.post("/api/v1/evaluation/sampling/regression/check", json={})
        assert denied_check.status_code == 403

    async with _Ctx(_user(OTHER_ADMIN, OTHER_ORG), factory) as ac:
        other_dash = await ac.get("/api/v1/evaluation/sampling/dashboard")
        assert other_dash.status_code == 200
        assert other_dash.json()["data"]["sampling"]["total"] == 0

    for call in audit_calls:
        detail = str(call.get("detail") or "")
        assert SECRET_BODY not in detail


@pytest.mark.asyncio
async def test_judge_endpoint_failure_and_success_without_audit_body(
    factory, monkeypatch, audit_calls
):
    _grant_read_write(monkeypatch)
    sample_id = await _seed_sample(
        factory,
        ref="chat:judge-api",
        payload={
            "input": SECRET_BODY,
            "answer": SECRET_BODY,
            "context": [{"title": "doc", "prompt_text": SECRET_BODY}],
        },
    )

    async with _Ctx(_user(MEMBER), factory) as ac:
        denied = await ac.post(f"/api/v1/evaluation/sampling/samples/{sample_id}/judge", json={})
        assert denied.status_code == 403

    # LLM 未配置：如实 failed + 无分数。
    async def _no_llm(db, user=None, *, user_id=None):
        return SimpleNamespace(client=None, model="m", source="server")

    monkeypatch.setattr("app.services.llm_settings_service.resolve_for_user", _no_llm)
    async with _Ctx(_user(ADMIN), factory) as ac:
        failed = await ac.post(f"/api/v1/evaluation/sampling/samples/{sample_id}/judge", json={})
        assert failed.status_code == 200, failed.text
        data = failed.json()["data"]
        assert data["status"] == "failed"
        assert data["sample"]["judge_status"] == "failed"
        assert data["sample"]["judge_error"] == "LLM_NOT_CONFIGURED"
        assert data["sample"]["judged_score"] is None
        assert data["sample"]["score_json"] is None

    # 成功路径：注入假 RAGEvaluator + 假记账，验证落库字段与审计无正文。
    async def _with_llm(db, user=None, *, user_id=None):
        return SimpleNamespace(client=object(), model="fake-judge", source="server")

    usage: list[dict] = []

    async def _record_usage(**kwargs):
        usage.append(kwargs)

    class _FakeRAGEvaluator:
        def __init__(self, client=None, model=None):
            self.model = model or "fake-judge"
            self.usage_by_model = {self.model: (200, 100)}

        async def evaluate(self, *, question, answer, context):
            assert question == SECRET_BODY and answer == SECRET_BODY
            return SimpleNamespace(
                faithfulness=0.8, relevancy=0.9, context_precision=0.7, details={}
            )

    monkeypatch.setattr("app.services.llm_settings_service.resolve_for_user", _with_llm)
    monkeypatch.setattr(loop_service.rag_evaluator, "RAGEvaluator", _FakeRAGEvaluator)
    monkeypatch.setattr(loop_service, "record_token_usage", _record_usage)
    async with _Ctx(_user(ADMIN), factory) as ac:
        ok = await ac.post(f"/api/v1/evaluation/sampling/samples/{sample_id}/judge", json={})
        assert ok.status_code == 200, ok.text
        data = ok.json()["data"]
        assert data["status"] == "judged"
        assert data["sample"]["judge_status"] == "judged"
        assert data["sample"]["judge_annotator"] == "auto"
        assert data["sample"]["judge_model"] == "fake-judge"
        assert data["sample"]["judged_score"] == pytest.approx(0.8)
        assert data["sample"]["judge_cost_usd"] > 0
        assert usage and usage[0]["source"] == "eval_online_judge"

        again = await ac.post(f"/api/v1/evaluation/sampling/samples/{sample_id}/judge", json={})
        assert again.status_code == 200
        assert again.json()["data"]["status"] == "already_judged"

        missing = await ac.post("/api/v1/evaluation/sampling/samples/999999/judge", json={})
        assert missing.status_code == 404

    # 审计只记元数据，不含样本正文/答案。
    judge_audits = [c for c in audit_calls if c.get("action") == "eval_sampling_judge"]
    assert judge_audits
    for call in audit_calls:
        assert SECRET_BODY not in json.dumps(call, ensure_ascii=False, default=str)
