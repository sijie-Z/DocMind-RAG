"""Prompt Playground API（真实 SQLite + ASGI）：CRUD / RBAC / 运行 / 预算 / 评分 / 提升。

判别性覆盖（标题即变异点）：
- 创建/列表/详情/数据集目录；1 或 6 个变体、双 prompt 来源 → 422；
- 成员只读自己创建的实验，管理员读全组织；跨组织 404；API Key scope 读写分离；
- 运行：预算预检 429（不认领）、LLM 未配置 503、条件认领 202、重复 409、
  reset/archive 状态机；
- 人工评分/自动评分/对比/CSV：失败行不产生 0 分；CSV 不含答案/prompt/密钥；
- 提升：新 PromptTemplateVersion、历史行不变、幂等、审计 spy、
  confirm=false 422、成员 403、未完成实验 409。
"""

from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.models.organization import Organization
from app.models.organization_settings import OrganizationSettings
from app.models.prompt import PromptTemplate
from app.models.prompt_playground import (
    PromptExperiment,
    PromptVariant,
    PromptVariantRun,
)
from app.models.prompt_version import PromptTemplateVersion
from app.models.rbac import (
    PermissionType,
    Role,
    user_organization_role_association,
)
from app.models.token_usage import TokenUsageRecord
from app.models.user import User
from app.rag.errors import EvalJudgeUnavailableError
from app.services import prompt_playground_service as service

ORG = 1
OTHER_ORG = 2
ADMIN = 1
OTHER_ADMIN = 2
MEMBER = 3
ADMIN2 = 4

BASE = "/api/v1/prompt-playground"
PROMPT_SENTINEL = "SECRET-PROMPT-API-别导出-11aa"
ANSWER_SENTINEL = "SECRET-ANSWER-API-别导出-22bb"
CONTEXT_SENTINEL = "SECRET-CONTEXT-API-别导出-33cc"


@pytest.fixture
async def factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'playground-api.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add(Organization(id=ORG, name="Org", owner_id=0))
        db.add(Organization(id=OTHER_ORG, name="Other", owner_id=0))
        # W0-1：组织管理员 = (user, org, OrgAdmin) 三元组，不是 users.role。
        # 不用平台超管，避免组织配额硬停被超管旁路绕过（预算测试必须真 429）。
        db.add(Role(id=1, name="OrgAdmin", description=None, is_system_role=True))
        for uid, org, superuser in (
            (ADMIN, ORG, False),
            (OTHER_ADMIN, OTHER_ORG, False),
            (MEMBER, ORG, False),
            (ADMIN2, ORG, False),
        ):
            db.add(
                User(
                    id=uid,
                    username=f"user{uid}",
                    email=f"user{uid}@example.com",
                    hashed_password="x",
                    is_active=True,
                    is_superuser=superuser,
                    organization_id=org,
                )
            )
        await db.flush()
        for uid, org in ((ADMIN, ORG), (OTHER_ADMIN, OTHER_ORG), (ADMIN2, ORG)):
            await db.execute(
                user_organization_role_association.insert().values(
                    user_id=uid, organization_id=org, role_id=1
                )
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
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://pg")
        return self.client

    async def __aexit__(self, exc_type, exc, tb):
        await self.client.aclose()
        self.app.dependency_overrides.pop(get_current_user, None)
        self.app.dependency_overrides.pop(get_db, None)
        return False


def _user(*, uid=ADMIN, org=ORG, superuser=False, scopes=None):
    user = SimpleNamespace(
        id=uid,
        username=f"user{uid}",
        is_active=True,
        is_superuser=superuser,
        organization_id=org,
        role="admin" if superuser else "user",
    )
    if scopes is not None:
        user.api_key_scopes = scopes
    return user


def _grant_search(monkeypatch):
    async def _grant(_db, _user_obj, organization_id=None):
        return {PermissionType.SEARCH_KNOWLEDGE_BASE.value}

    monkeypatch.setattr("app.core.security.permission_service.get_user_permissions", _grant)


def _spy_audit(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    async def _log(**kwargs):
        calls.append(kwargs)

    from app.services.audit_service import audit_service

    monkeypatch.setattr(audit_service, "log_activity", _log)
    return calls


def _payload(*, variants=None, dataset=None):
    return {
        "name": "实验一号",
        "description": "API 测试",
        "dataset": dataset
        or {
            "kind": "custom",
            "cases": [
                {
                    "case_id": "c1",
                    "question": "第3条规定了什么？",
                    "context": [
                        {
                            "doc_id": "doc-1",
                            "text": f"{CONTEXT_SENTINEL} 第3条规定付款期限30天。",
                        }
                    ],
                    "gold_clauses": ["第3条"],
                },
                {"case_id": "c2", "question": "预算上限是多少？"},
            ],
        },
        "variants": variants
        or [
            {"name": "A", "prompt": PROMPT_SENTINEL, "model": "deepseek-chat"},
            {"name": "B", "prompt": "你是严谨助手。", "model": "deepseek-chat"},
        ],
    }


async def _create(ac, payload=None, *, name=None):
    body = payload or _payload()
    if name:
        body = {**body, "name": name}
    response = await ac.post(f"{BASE}/experiments", json=body)
    assert response.status_code == 200, response.text
    return response.json()["data"]


@pytest.mark.asyncio
async def test_run_response_exposes_process_local_durability(factory, monkeypatch):
    """批次八十二：后台运行是进程内任务，API 必须显式暴露「重启会丢」。

    变异判别：删掉 durability 字段（或改成 restart_safe=true）→ 本用例红。
    """
    _grant_search(monkeypatch)
    _spy_audit(monkeypatch)
    scheduled_calls: list[dict] = []

    async def _resolve(_db, _user):
        return SimpleNamespace(client=object(), source="server", model="deepseek-chat")

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr("app.api.v1.endpoints.prompt_playground.resolve_for_user", _resolve)
    monkeypatch.setattr(
        "app.api.v1.endpoints.prompt_playground.schedule_experiment_run",
        lambda **kwargs: scheduled_calls.append(kwargs),
    )
    monkeypatch.setattr(
        "app.services.organization_settings_service.organization_settings_service.ensure_monthly_quota",
        _noop,
    )
    async with _Ctx(_user(), factory) as ac:
        experiment = await _create(ac)
        run = await ac.post(f"{BASE}/experiments/{experiment['id']}/run")
        assert run.status_code == 202, run.text
        durability = run.json()["data"]["durability"]
        assert durability["execution"] == "in_process"
        assert durability["restart_safe"] is False
        assert durability["recovery_endpoint"].endswith(f"/experiments/{experiment['id']}/reset")
        assert "failed(INTERRUPTED)" in durability["note"]
        assert len(scheduled_calls) == 1


async def _seed_template(factory) -> int:
    async with factory() as db:
        template = PromptTemplate(
            name="组织模板",
            content="模板旧内容",
            description=None,
            is_active=False,
            is_system=False,
            scope="organization",
            organization_id=ORG,
            category="general",
            version=1,
            creator_id=ADMIN,
        )
        db.add(template)
        await db.flush()
        db.add(
            PromptTemplateVersion(
                prompt_id=template.id,
                version=1,
                name=template.name,
                content=template.content,
                creator_id=ADMIN,
            )
        )
        await db.commit()
        return int(template.id)


async def _insert_run(factory, *, variant_id, run_id, status="completed", **extra):
    async with factory() as db:
        db.add(
            PromptVariantRun(
                id=run_id,
                organization_id=ORG,
                variant_id=variant_id,
                case_id=extra.pop("case_id", "c1"),
                case_index=0,
                status=status,
                completed_at=service._now(),
                **extra,
            )
        )
        await db.commit()


# ── 1. 创建 / 列表 / 详情 / 数据集目录 / 载荷校验 ──────────────────────────


@pytest.mark.asyncio
async def test_create_list_detail_and_dataset_catalog(factory, monkeypatch):
    _grant_search(monkeypatch)
    _spy_audit(monkeypatch)
    async with _Ctx(_user(), factory) as ac:
        created = await _create(ac)
        assert created["dataset_case_count"] == 2
        assert created["variant_count"] == 2
        assert created["status"] == "draft"
        assert {variant["name"] for variant in created["variants"]} == {"A", "B"}
        prompt_by_name = {
            variant["name"]: variant["prompt_text"] for variant in created["variants"]
        }
        assert prompt_by_name["A"] == PROMPT_SENTINEL

        listed = await ac.get(f"{BASE}/experiments")
        assert listed.status_code == 200
        data = listed.json()["data"]
        assert data["total"] == 1 and data["items"][0]["id"] == created["id"]
        assert data["items"][0]["run_counts"]["total"] == 0

        detail = await ac.get(f"{BASE}/experiments/{created['id']}")
        assert detail.status_code == 200
        assert detail.json()["data"]["dataset"]["case_count"] == 2

        catalog = await ac.get(f"{BASE}/datasets")
        assert catalog.status_code == 200
        golden = catalog.json()["data"]["golden"]
        assert golden["case_count"] == 80 and golden["dataset_id"]

        golden_experiment = await _create(
            ac,
            payload=_payload(dataset={"kind": "golden", "limit": 3}),
            name="golden 实验",
        )
        assert golden_experiment["dataset_kind"] == "golden"
        assert golden_experiment["dataset_case_count"] == 3

        # 变体数量/提示词来源校验（Pydantic 422）。
        bad_variants = _payload(variants=[{"name": "唯一", "prompt": "x", "model": "m"}])
        assert (await ac.post(f"{BASE}/experiments", json=bad_variants)).status_code == 422
        six = [{"name": f"V{index}", "prompt": "x", "model": "m"} for index in range(6)]
        assert (
            await ac.post(f"{BASE}/experiments", json=_payload(variants=six))
        ).status_code == 422


# ── 2. 成员只读策略 / 跨组织 404 / API Key scope ──────────────────────────


@pytest.mark.asyncio
async def test_member_read_policy_cross_org_404_and_scopes(factory, monkeypatch):
    _grant_search(monkeypatch)
    _spy_audit(monkeypatch)
    async with _Ctx(_user(), factory) as ac:
        admin_experiment = await _create(ac)
    async with factory() as db:
        db.add(
            PromptExperiment(
                id="member-exp",
                organization_id=ORG,
                name="成员自己的实验",
                description=None,
                dataset_json={"kind": "custom", "cases": [{"case_id": "c1", "question": "q"}]},
                dataset_hash="h" * 64,
                dataset_case_count=1,
                status="draft",
                created_by=MEMBER,
            )
        )
        await db.commit()

    member = _user(uid=MEMBER, superuser=False)
    async with _Ctx(member, factory) as ac:
        # 成员读自己的实验：200；读管理员的实验：404（不泄露存在性）。
        own = await ac.get(f"{BASE}/experiments/member-exp")
        assert own.status_code == 200, own.text
        foreign = await ac.get(f"{BASE}/experiments/{admin_experiment['id']}")
        assert foreign.status_code == 404
        listed = await ac.get(f"{BASE}/experiments")
        assert listed.status_code == 200
        items = listed.json()["data"]["items"]
        assert [item["id"] for item in items] == ["member-exp"]
        # 成员写操作 403。
        assert (await ac.post(f"{BASE}/experiments", json=_payload())).status_code == 403
        assert (
            await ac.post(f"{BASE}/experiments/{admin_experiment['id']}/run")
        ).status_code == 403

    async with _Ctx(_user(uid=OTHER_ADMIN, org=OTHER_ORG), factory) as ac:
        experiment_id = admin_experiment["id"]
        variant_id = admin_experiment["variants"][0]["id"]
        assert (await ac.get(f"{BASE}/experiments/{experiment_id}")).status_code == 404
        assert (await ac.get(f"{BASE}/experiments")).json()["data"]["total"] == 0
        # 跨组织的写操作一律 404（先组织隔离，再谈权限/状态）。
        for method, path, body in (
            ("post", f"{BASE}/experiments/{experiment_id}/run", None),
            ("post", f"{BASE}/experiments/{experiment_id}/reset", None),
            ("post", f"{BASE}/experiments/{experiment_id}/archive", None),
            ("patch", f"{BASE}/experiments/{experiment_id}/runs/any-run", {"score": 3}),
            ("post", f"{BASE}/experiments/{experiment_id}/auto-score", {"limit": 5}),
            (
                "post",
                f"{BASE}/experiments/{experiment_id}/variants/{variant_id}/promote",
                {"confirm": True},
            ),
        ):
            response = (
                await getattr(ac, method)(path, json=body)
                if body is not None
                else await getattr(ac, method)(path)
            )
            assert response.status_code == 404, (method, path, response.text)
        assert (await ac.get(f"{BASE}/experiments/{experiment_id}/export.csv")).status_code == 404

    # API Key scope：只读 key 不能写（403，先于管理员判定）。
    readonly_key = _user(scopes=["knowledge:read"])
    async with _Ctx(readonly_key, factory) as ac:
        assert (await ac.get(f"{BASE}/experiments")).status_code == 200
        assert (await ac.post(f"{BASE}/experiments", json=_payload())).status_code == 403


@pytest.mark.asyncio
async def test_personal_template_snapshot_redacted_from_other_admin(factory, monkeypatch):
    """个人模板正文只对实验创建者可见：同组织另一管理员读详情/对比拿到 null。"""
    _grant_search(monkeypatch)
    _spy_audit(monkeypatch)
    async with factory() as db:
        personal = PromptTemplate(
            name="ADMIN 的个人模板",
            content="PERSONAL-PROMPT-SENTINEL",
            description=None,
            is_active=False,
            is_system=False,
            scope="personal",
            organization_id=ORG,
            category="general",
            version=1,
            creator_id=ADMIN,
        )
        db.add(personal)
        await db.flush()
        db.add(
            PromptTemplateVersion(
                prompt_id=personal.id,
                version=1,
                name=personal.name,
                content=personal.content,
                creator_id=ADMIN,
            )
        )
        await db.commit()
        personal_id = int(personal.id)
    async with _Ctx(_user(), factory) as ac:
        experiment = await _create(
            ac,
            payload=_payload(
                variants=[
                    {
                        "name": "个人模板变体",
                        "prompt_template_id": personal_id,
                        "model": "deepseek-chat",
                    },
                    {"name": "内联变体", "prompt": PROMPT_SENTINEL, "model": "deepseek-chat"},
                ]
            ),
        )
        own = await ac.get(f"{BASE}/experiments/{experiment['id']}")
        own_prompt = {row["name"]: row["prompt_text"] for row in own.json()["data"]["variants"]}
        assert own_prompt["个人模板变体"] == "PERSONAL-PROMPT-SENTINEL"
        personal_variant_id = next(
            row["id"] for row in own.json()["data"]["variants"] if row["name"] == "个人模板变体"
        )
    async with factory() as db:
        row = await db.get(PromptExperiment, experiment["id"])
        row.status = "completed"
        await db.commit()
    async with _Ctx(_user(uid=ADMIN2), factory) as other_admin:
        detail = await other_admin.get(f"{BASE}/experiments/{experiment['id']}")
        assert detail.status_code == 200
        prompts = {row["name"]: row["prompt_text"] for row in detail.json()["data"]["variants"]}
        assert prompts["个人模板变体"] is None, "他人个人模板正文不得经快照泄露"
        assert prompts["内联变体"] == PROMPT_SENTINEL
        comparison = await other_admin.get(f"{BASE}/experiments/{experiment['id']}/compare")
        compare_prompts = {
            row["name"]: row["prompt_text"] for row in comparison.json()["data"]["variants"]
        }
        assert compare_prompts["个人模板变体"] is None
        denied = await other_admin.post(
            f"{BASE}/experiments/{experiment['id']}/variants/{personal_variant_id}/promote",
            json={"confirm": True},
        )
        assert denied.status_code == 403, "个人模板变体不得被其他管理员提升复制"


# ── 3. 运行认领 / 202 / 重复 409 / reset / archive ────────────────────────


@pytest.mark.asyncio
async def test_run_claim_202_conflict_reset_and_archive(factory, monkeypatch):
    _grant_search(monkeypatch)
    _spy_audit(monkeypatch)
    scheduled_calls: list[dict] = []

    async def _resolve(_db, _user):
        return SimpleNamespace(client=object(), source="server", model="deepseek-chat")

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr("app.api.v1.endpoints.prompt_playground.resolve_for_user", _resolve)
    monkeypatch.setattr(
        "app.api.v1.endpoints.prompt_playground.schedule_experiment_run",
        lambda **kwargs: scheduled_calls.append(kwargs),
    )
    monkeypatch.setattr(
        "app.services.organization_settings_service.organization_settings_service.ensure_monthly_quota",
        _noop,
    )
    async with _Ctx(_user(), factory) as ac:
        experiment = await _create(ac)
        run = await ac.post(f"{BASE}/experiments/{experiment['id']}/run")
        assert run.status_code == 202, run.text
        body = run.json()["data"]
        assert body["status"] == "running" and body["scheduled_runs"] == 4
        assert len(scheduled_calls) == 1
        assert scheduled_calls[0]["experiment_id"] == experiment["id"]

        again = await ac.post(f"{BASE}/experiments/{experiment['id']}/run")
        assert again.status_code == 409
        assert again.json()["error_code"] == "EXPERIMENT_NOT_RUNNABLE"

        reset = await ac.post(f"{BASE}/experiments/{experiment['id']}/reset")
        assert reset.status_code == 200
        assert reset.json()["data"]["status"] == "draft"

        archived = await ac.post(f"{BASE}/experiments/{experiment['id']}/archive")
        assert archived.status_code == 200
        assert archived.json()["data"]["status"] == "archived"
        blocked = await ac.post(f"{BASE}/experiments/{experiment['id']}/run")
        assert blocked.status_code == 409


# ── 4. 预算 429 / LLM 未配置 503（预检在认领之前）─────────────────────────


@pytest.mark.asyncio
async def test_budget_429_and_llm_not_configured(factory, monkeypatch):
    _grant_search(monkeypatch)
    _spy_audit(monkeypatch)
    scheduled_calls: list[dict] = []
    state = {"client": object()}

    async def _resolve(_db, _user):
        return SimpleNamespace(client=state["client"], source="server", model="deepseek-chat")

    monkeypatch.setattr("app.api.v1.endpoints.prompt_playground.resolve_for_user", _resolve)
    monkeypatch.setattr(
        "app.api.v1.endpoints.prompt_playground.schedule_experiment_run",
        lambda **kwargs: scheduled_calls.append(kwargs),
    )
    async with factory() as db:
        db.add(
            OrganizationSettings(
                organization_id=ORG,
                monthly_token_quota=1,
                budget_alert_enabled=False,
            )
        )
        db.add(
            TokenUsageRecord(
                user_id=ADMIN,
                organization_id=ORG,
                model="deepseek-chat",
                source="rag_chat",
                input_tokens=10,
                output_tokens=0,
                cost_usd=0.001,
            )
        )
        await db.commit()
    async with _Ctx(_user(), factory) as ac:
        experiment = await _create(ac)
        blocked = await ac.post(f"{BASE}/experiments/{experiment['id']}/run")
        assert blocked.status_code == 429, blocked.text
        assert blocked.json()["error_code"] == "ORG_TOKEN_QUOTA_EXCEEDED"
        assert scheduled_calls == [], "预算超限必须在认领/调度之前返回 429"
        detail = await ac.get(f"{BASE}/experiments/{experiment['id']}")
        assert detail.json()["data"]["status"] == "draft"

        # 自动评分同样在每次评委调用前走预算闸门 → 429。
        await _insert_run(
            factory,
            variant_id=experiment["variants"][0]["id"],
            run_id="run-quota",
            answer="第3条规定付款期限30天。",
            score_json=None,
        )
        auto = await ac.post(f"{BASE}/experiments/{experiment['id']}/auto-score", json={"limit": 5})
        assert auto.status_code == 429, auto.text
        assert auto.json()["error_code"] == "ORG_TOKEN_QUOTA_EXCEEDED"

        # 移除配额，验证 LLM 未配置 → 503 且不认领。
        async with factory() as db:
            await db.execute(delete(TokenUsageRecord))
            await db.execute(delete(OrganizationSettings))
            await db.commit()
        state["client"] = None
        missing = await ac.post(f"{BASE}/experiments/{experiment['id']}/run")
        assert missing.status_code == 503, missing.text
        assert missing.json()["error_code"] == "LLM_NOT_CONFIGURED"
        assert scheduled_calls == []


# ── 5. 人工评分 / 自动评分 / 对比 / CSV 无答案与 prompt ────────────────────


@pytest.mark.asyncio
async def test_manual_auto_score_compare_and_csv_privacy(factory, monkeypatch):
    _grant_search(monkeypatch)
    audit_calls = _spy_audit(monkeypatch)

    async def _resolve(_db, _user):
        return SimpleNamespace(client=object(), source="server", model="judge-model")

    class _FakeEvaluator:
        def __init__(self, client=None, model=None):
            self.usage_by_model = {}

        async def evaluate(self, *, question, answer, context):
            return SimpleNamespace(
                faithfulness=0.9, relevancy=0.8, context_precision=0.7, details={}
            )

    monkeypatch.setattr("app.api.v1.endpoints.prompt_playground.resolve_for_user", _resolve)
    monkeypatch.setattr("app.rag.evaluator.RAGEvaluator", _FakeEvaluator)
    async with _Ctx(_user(), factory) as ac:
        experiment = await _create(ac)
        variants = experiment["variants"]
        first, second = variants[0], variants[1]
        await _insert_run(
            factory,
            variant_id=first["id"],
            run_id="run-ok",
            answer=ANSWER_SENTINEL,
            citations=[{"index": 1, "doc_id": "doc-1"}],
            latency_ms=120,
            tokens_in=10,
            tokens_out=5,
            cost_usd=0.0001,
            score_json={"clause_hit": {"hit": True, "gold": ["第3条"], "matched": ["第3条"]}},
        )
        await _insert_run(
            factory,
            variant_id=second["id"],
            run_id="run-bad",
            status="failed",
            error_code="LLM_TIMEOUT",
        )

        scored = await ac.patch(
            f"{BASE}/experiments/{experiment['id']}/runs/run-ok", json={"score": 5}
        )
        assert scored.status_code == 200, scored.text
        assert scored.json()["data"]["manual_score"] == 5
        assert (
            await ac.patch(f"{BASE}/experiments/{experiment['id']}/runs/run-bad", json={"score": 3})
        ).status_code == 409
        assert (
            await ac.patch(f"{BASE}/experiments/{experiment['id']}/runs/run-ok", json={"score": 6})
        ).status_code == 422

        auto = await ac.post(
            f"{BASE}/experiments/{experiment['id']}/auto-score", json={"limit": 20}
        )
        assert auto.status_code == 200, auto.text
        assert auto.json()["data"]["scored"] == 1
        runs = await ac.get(f"{BASE}/experiments/{experiment['id']}/runs", params={"page_size": 50})
        run_rows = {row["id"]: row for row in runs.json()["data"]["items"]}
        assert run_rows["run-ok"]["auto_metrics"]["faithfulness"] == 0.9
        assert run_rows["run-bad"]["auto_metrics"]["faithfulness"] is None
        assert run_rows["run-bad"]["manual_score"] is None
        assert run_rows["run-ok"]["answer"] == ANSWER_SENTINEL
        assert run_rows["run-ok"]["manual_score"] == 5, "自动评分不得覆盖人工分"

        # 反向：自动评分后再人工评分，auto 指标不得丢失。
        rescored = await ac.patch(
            f"{BASE}/experiments/{experiment['id']}/runs/run-ok", json={"score": 4}
        )
        assert rescored.status_code == 200
        fresh = await ac.get(
            f"{BASE}/experiments/{experiment['id']}/runs", params={"page_size": 50}
        )
        fresh_row = {row["id"]: row for row in fresh.json()["data"]["items"]}["run-ok"]
        assert fresh_row["manual_score"] == 4
        assert fresh_row["auto_metrics"]["faithfulness"] == 0.9

        comparison = await ac.get(f"{BASE}/experiments/{experiment['id']}/compare")
        assert comparison.status_code == 200
        rows = {row["name"]: row for row in comparison.json()["data"]["variants"]}
        assert rows["A"]["manual_score_avg"] == 4.0
        assert rows["A"]["clause_hit_rate"] == 1.0
        assert rows["B"]["error_codes"] == {"LLM_TIMEOUT": 1}
        assert rows["B"]["latency_ms_avg"] is None

        exported = await ac.get(f"{BASE}/experiments/{experiment['id']}/export.csv")
        assert exported.status_code == 200
        assert "text/csv" in exported.headers["content-type"]
        text = exported.content.decode("utf-8-sig")
        assert text.splitlines()[0].startswith("experiment_id,experiment_name")
        assert ANSWER_SENTINEL not in text
        assert PROMPT_SENTINEL not in text
        assert CONTEXT_SENTINEL not in text
        assert "sk-" not in text
        assert "LLM_TIMEOUT" in text
        assert any(call.get("action") == "export_prompt_experiment" for call in audit_calls)

        # judge 不可用 → 502，且绝不写 0 分。
        class _FailingEvaluator(_FakeEvaluator):
            async def evaluate(self, **kwargs):
                raise EvalJudgeUnavailableError("down")

        monkeypatch.setattr("app.rag.evaluator.RAGEvaluator", _FailingEvaluator)
        failed = await ac.post(
            f"{BASE}/experiments/{experiment['id']}/auto-score", json={"limit": 20}
        )
        assert failed.status_code == 502
        after = await ac.get(
            f"{BASE}/experiments/{experiment['id']}/runs", params={"page_size": 50}
        )
        run_after = {row["id"]: row for row in after.json()["data"]["items"]}
        assert run_after["run-bad"]["auto_metrics"]["faithfulness"] is None


# ── 6. 提升：新版本 / 历史不变 / 幂等 / 审计 / confirm / 权限 ──────────────


@pytest.mark.asyncio
async def test_promote_new_version_history_audit_and_confirm(factory, monkeypatch):
    _grant_search(monkeypatch)
    audit_calls = _spy_audit(monkeypatch)
    template_id = await _seed_template(factory)
    async with _Ctx(_user(), factory) as ac:
        experiment = await _create(
            ac,
            payload=_payload(
                variants=[
                    {
                        "name": "模板变体",
                        "prompt_template_id": template_id,
                        "model": "deepseek-chat",
                    },
                    {"name": "内联变体", "prompt": PROMPT_SENTINEL, "model": "deepseek-chat"},
                ]
            ),
        )
        async with factory() as db:
            row = await db.get(PromptExperiment, experiment["id"])
            row.status = "completed"
            await db.commit()
            variant_row = (
                await db.execute(
                    select(PromptVariant).where(
                        PromptVariant.experiment_id == experiment["id"],
                        PromptVariant.prompt_template_id == template_id,
                    )
                )
            ).scalar_one()
            variant_row.prompt_text = "提升版本内容-V2"
            await db.commit()
            variant_id = variant_row.id
        audit_calls.clear()

        unconfirmed = await ac.post(
            f"{BASE}/experiments/{experiment['id']}/variants/{variant_id}/promote",
            json={"confirm": False},
        )
        assert unconfirmed.status_code == 422

        promoted = await ac.post(
            f"{BASE}/experiments/{experiment['id']}/variants/{variant_id}/promote",
            json={"confirm": True},
        )
        assert promoted.status_code == 200, promoted.text
        data = promoted.json()["data"]
        assert data["version"] == 2 and data["created_new_template"] is False
        assert any(call.get("action") == "promote_prompt_variant" for call in audit_calls)
        promote_detail = next(
            call for call in audit_calls if call.get("action") == "promote_prompt_variant"
        )["detail"]
        assert PROMPT_SENTINEL not in promote_detail
        assert "提升版本内容-V2" not in promote_detail, "审计不得写被提升的 prompt 正文"

        again = await ac.post(
            f"{BASE}/experiments/{experiment['id']}/variants/{variant_id}/promote",
            json={"confirm": True},
        )
        assert again.status_code == 200 and again.json()["data"]["idempotent"] is True

        # 未完成实验提升 → 409。
        draft = await _create(ac, name="草稿实验")
        draft_variant = draft["variants"][0]
        draft_promote = await ac.post(
            f"{BASE}/experiments/{draft['id']}/variants/{draft_variant['id']}/promote",
            json={"confirm": True},
        )
        assert draft_promote.status_code == 409

        # 成员提升：403（管理员门先于资源读取）。放在最后：覆盖/销毁依赖
        # overrides 后不再复用外层客户端。
        async with _Ctx(_user(uid=MEMBER, superuser=False), factory) as member_ac:
            denied = await member_ac.post(
                f"{BASE}/experiments/{experiment['id']}/variants/{variant_id}/promote",
                json={"confirm": True},
            )
            assert denied.status_code == 403

    async with factory() as db:
        template = await db.get(PromptTemplate, template_id)
        versions = (
            (
                await db.execute(
                    select(PromptTemplateVersion)
                    .where(PromptTemplateVersion.prompt_id == template_id)
                    .order_by(PromptTemplateVersion.version)
                )
            )
            .scalars()
            .all()
        )
    assert template.content == "提升版本内容-V2"
    assert template.version == 2
    assert [row.version for row in versions] == [1, 2]
    assert versions[0].content == "模板旧内容", "历史版本行不得被覆盖"
    assert versions[1].content == "提升版本内容-V2"
