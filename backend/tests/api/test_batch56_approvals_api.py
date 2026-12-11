"""批次五十六：统一审批收件箱 API（RBAC/隔离/过滤/脱敏/状态映射/计数）。

真源是 durable HITL 快照（agent_tasks.context_snapshot），本组测试直接种行
（与生产写路径同形），不依赖 Redis/LLM。覆盖：

- 普通成员只看自己的审批；组织管理员 + VIEW_ORGANIZATION 看全组织；
- 跨组织/不存在统一 404；组织绑定 API Key 不得漂移（即使 owner 同时属于两组织）；
- 列表分页（20/50 收敛）、task/session/tool/requester/时间过滤、created_at 倒序；
- 参数摘要脱敏/截断（密钥、密码、完整参数均不得出现）；不返回 query/回答；
- pending/approved/rejected/expired/cancelled 映射与"已决不重复列 pending"；
- pending_count 有界且按可见范围统计；详情与列表同口径；
- 决策复用 POST /agent/tasks/{id}/approval：管理员可应答本组织他人审批，
  普通成员仍是 owner-only（端点把 allow_org_admin 传给状态机）。
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — 注册全部表
from app.agent import checkpoint
from app.agent.events import AgentEvent
from app.agent.service import agent_service
from app.core import database as db_module
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.models.agent_task import AgentTask, TaskStatus
from app.models.organization import Organization, user_organization
from app.models.rbac import (
    ORG_ADMIN_ROLE_NAME,
    PermissionType,
    Role,
    user_organization_role_association,
)
from app.models.user import User
from app.services import organization_settings_service as oss_module
from app.services.permission_service import permission_service

pytestmark = pytest.mark.asyncio

BASE_URL = "/api/v1/organizations"
SECRET = "sk-live-supersecret-9f8e7d"
PASSWORD = "hunter2-must-not-leak"
REDIS_PW = "s3cr3tpw-redis"
MONGO_PW = "hunter2-mongo"
STRIPE_LIVE = "sk_live_51Habcdefghijklmnop"
JWT_VALUE = (
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)
LONG_KEY_VALUE = "long-key-plaintext-value"
LONG_SENSITIVE_KEY = "prefix_" + "a" * 50 + "_password"


class _FakeRedis:
    def __bool__(self):
        return True

    def __init__(self):
        self.store: dict[str, str] = {}

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def setex(self, key, ttl, value):
        self.store[key] = value
        return True

    async def get(self, key):
        return self.store.get(key)

    async def delete(self, *keys):
        for key in keys:
            self.store.pop(key, None)
        return 1

    async def exists(self, key):
        return 1 if key in self.store else 0

    async def expire(self, key, ttl):
        return key in self.store


def _user(
    uid: int,
    org: int | None,
    *,
    superuser: bool = False,
    api_key_id: str | None = None,
    token_org: int | None = None,
):
    return SimpleNamespace(
        id=uid,
        username=f"user{uid}",
        organization_id=org,
        is_superuser=superuser,
        is_active=True,
        role="user",
        api_key_id=api_key_id,
        token_organization_id=token_org,
        api_key_scopes=None if api_key_id is None else ["chat:read", "chat:write"],
    )


def _envelope(run_state: dict) -> dict:
    return {
        "v": 1,
        "session_id": "sess-1",
        "ctx": {"task_id": "seed", "query": "SECRET_QUERY_TEXT"},
        "plan": None,
        "history": [],
        "config": {},
        "run": run_state,
        "partial_output": "",
        "updated_by": "test",
    }


def _pending(
    *,
    args_hash: str,
    tool: str = "execute_python",
    requested_at: float | None = None,
    expires_at: float | None = None,
    args: dict | None = None,
) -> dict:
    return {
        "tool_name": tool,
        "tool_args": args
        if args is not None
        else {
            "code": "print(1)",
            "api_key": SECRET,
            "password": PASSWORD,
            "cache_url": f"redis://:{REDIS_PW}@cache:6379/0",
            "mongo_url": f"mongodb://:{MONGO_PW}@db:27017/app",
            "stripe_key": STRIPE_LIVE,
            "jwt": JWT_VALUE,
            LONG_SENSITIVE_KEY: LONG_KEY_VALUE,
        },
        "tool_call_id": f"tc-{args_hash}",
        "args_hash": args_hash,
        "risk_level": "high",
        "reason": "高风险工具",
        "reason_code": "high_risk_tool",
        "reason_params": {"tool": tool, "risk": "high"},
        "step_id": "s1",
        "plan_id": "p1",
        "requested_at": requested_at if requested_at is not None else time.time() - 60,
        "expires_at": expires_at,
        "more_pending": 0,
    }


def _decision(
    *,
    args_hash: str,
    decision: str = "approve",
    tool: str = "execute_sql",
    decided_by: int = 11,
    requested_at: float | None = None,
    summary: list[str] | None = None,
) -> dict:
    return {
        "tool_name": tool,
        "args_hash": args_hash,
        "tool_call_id": f"tc-{args_hash}",
        "decision": decision,
        "modified_instruction": None,
        "note": None,
        "decided_by": decided_by,
        "decided_at": datetime.now(UTC).replace(tzinfo=None).isoformat() + "Z",
        "requested_at": requested_at if requested_at is not None else time.time() - 120,
        "risk_level": "high",
        "reason_code": "high_risk_tool",
        "args_summary": summary if summary is not None else ["sql=SELECT 1"],
        "args_redacted": False,
    }


@pytest.fixture
async def api(monkeypatch):
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_module, "AsyncSessionLocal", factory, raising=True)
    monkeypatch.setattr(checkpoint, "AsyncSessionLocal", factory, raising=True)

    async with factory() as db:
        db.add_all(
            [
                Organization(id=1, name="Org One", owner_id=10),
                Organization(id=2, name="Org Two", owner_id=20),
                User(
                    id=10, username="admin1", email="a1@x", hashed_password="x", organization_id=1
                ),
                User(
                    id=11, username="member1", email="m1@x", hashed_password="x", organization_id=1
                ),
                User(
                    id=20, username="admin2", email="a2@x", hashed_password="x", organization_id=2
                ),
                User(
                    id=99,
                    username="root",
                    email="r@x",
                    hashed_password="x",
                    organization_id=None,
                    is_superuser=True,
                ),
                Role(id=1, name=ORG_ADMIN_ROLE_NAME, is_system_role=True),
            ]
        )
        await db.flush()
        for uid, org in ((10, 1), (10, 2), (11, 1), (20, 2)):
            await db.execute(user_organization.insert().values(user_id=uid, organization_id=org))
            if uid in (10, 20):
                await db.execute(
                    user_organization_role_association.insert().values(
                        user_id=uid, organization_id=org, role_id=1
                    )
                )
        await db.commit()

    async def _permissions(db, user, organization_id=None):
        if getattr(user, "id", None) in (10, 20):
            return {PermissionType.VIEW_ORGANIZATION.value}
        return set()

    monkeypatch.setattr(permission_service, "get_user_permissions", _permissions)

    async def _no_quota(*args, **kwargs):
        return None

    monkeypatch.setattr(oss_module.organization_settings_service, "ensure_monthly_quota", _no_quota)

    from app.main import app

    state = SimpleNamespace(user=_user(11, 1))

    async def _db_gen():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _db_gen
    app.dependency_overrides[get_current_user] = lambda: state.user
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    client = httpx.AsyncClient(transport=transport, base_url="http://test")
    try:
        yield SimpleNamespace(client=client, factory=factory, state=state, monkeypatch=monkeypatch)
    finally:
        await client.aclose()
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)
        await engine.dispose()


async def _add_task(
    factory,
    task_id: str,
    *,
    user_id: int,
    org_id: int = 1,
    status: TaskStatus = TaskStatus.WAITING_APPROVAL,
    run_state: dict | None = None,
    created_at: datetime | None = None,
    session_id: str = "sess-1",
    last_error_type: str | None = None,
):
    async with factory() as db:
        db.add(
            AgentTask(
                id=task_id,
                user_id=user_id,
                organization_id=org_id,
                session_id=session_id,
                status=status,
                query="SECRET_QUERY_TEXT",
                created_at=created_at or datetime.now(UTC).replace(tzinfo=None),
                last_error_type=last_error_type,
                context_snapshot=_envelope(run_state or {}),
            )
        )
        await db.commit()


async def _seed_matrix(factory):
    now = time.time()
    # A：本人 pending（含密钥参数）
    await _add_task(
        factory,
        "taskA",
        user_id=11,
        run_state={
            "pending_approval": _pending(args_hash="aaaaaaaaaaaaaaaa", requested_at=now - 10)
        },
        session_id="sess-A",
    )
    # B：本人已批准（两条决定，验证多条账本）
    await _add_task(
        factory,
        "taskB",
        user_id=11,
        status=TaskStatus.COMPLETED,
        run_state={
            "approval_decisions": [
                _decision(
                    args_hash="bbbbbbbbbbbbbbbb",
                    decision="approve",
                    decided_by=11,
                    requested_at=now - 200,
                ),
                _decision(
                    args_hash="cccccccccccccccc",
                    decision="deny",
                    tool="execute_python",
                    decided_by=10,
                    requested_at=now - 150,
                ),
            ]
        },
    )
    # C：本人 cancelled 残留 pending
    await _add_task(
        factory,
        "taskC",
        user_id=11,
        status=TaskStatus.CANCELLED,
        run_state={
            "pending_approval": _pending(args_hash="dddddddddddddddd", requested_at=now - 300)
        },
    )
    # D：本人 expired pending（expires_at 已过，状态仍 waiting）
    await _add_task(
        factory,
        "taskD",
        user_id=11,
        run_state={
            "pending_approval": _pending(
                args_hash="eeeeeeeeeeeeeeee", requested_at=now - 400, expires_at=now - 50
            )
        },
    )
    # F：同组织他人 pending
    await _add_task(
        factory,
        "taskF",
        user_id=10,
        run_state={
            "pending_approval": _pending(args_hash="ffffffffffffffff", requested_at=now - 20)
        },
        session_id="sess-F",
    )
    # G：同一 args_hash 已有决定、快照仍残留 pending → 不得重复列 pending
    await _add_task(
        factory,
        "taskG",
        user_id=11,
        run_state={
            "pending_approval": _pending(args_hash="1111222233334444", requested_at=now - 500),
            "approval_decisions": [
                _decision(
                    args_hash="1111222233334444",
                    decision="approve",
                    decided_by=11,
                    requested_at=now - 500,
                )
            ],
        },
    )
    # E：另一组织 pending（跨组织隔离）
    await _add_task(
        factory,
        "taskE",
        user_id=20,
        org_id=2,
        run_state={
            "pending_approval": _pending(args_hash="9999999999999999", requested_at=now - 5)
        },
    )


async def _get(api, path: str, **params):
    return await api.client.get(path, params={k: v for k, v in params.items() if v is not None})


async def test_member_scope_redaction_and_no_query_leak(api):
    await _seed_matrix(api.factory)
    resp = await _get(api, f"{BASE_URL}/1/approvals", status="all", page_size=50)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["scope"] == "self"
    ids = {item["approval_id"] for item in data["approvals"]}
    # 自己 6 条：A、B×2、C、D、G（G 只留已决，不重复 pending）
    assert ids == {
        "taskA:aaaaaaaaaaaaaaaa",
        "taskB:bbbbbbbbbbbbbbbb",
        "taskB:cccccccccccccccc",
        "taskC:dddddddddddddddd",
        "taskD:eeeeeeeeeeeeeeee",
        "taskG:1111222233334444",
    }, ids
    assert "taskF:ffffffffffffffff" not in ids
    assert "taskE:9999999999999999" not in ids
    assert data["total"] == 6
    # 排序：created_at 倒序
    created = [item["created_at"] for item in data["approvals"]]
    assert created == sorted(created, reverse=True)

    raw = resp.text
    for leaked in (
        SECRET,
        PASSWORD,
        REDIS_PW,
        MONGO_PW,
        STRIPE_LIVE,
        JWT_VALUE,
        LONG_KEY_VALUE,
    ):
        assert leaked not in raw, leaked
    assert "SECRET_QUERY_TEXT" not in raw
    assert '"tool_args"' not in raw
    # pending 摘要已脱敏，但保留非敏感键
    pending_row = next(item for item in data["approvals"] if item["status"] == "pending")
    summary = " ".join(pending_row["args_summary"])
    assert "api_key=[REDACTED]" in summary and "password=[REDACTED]" in summary
    for leaked in (REDIS_PW, MONGO_PW, STRIPE_LIVE, JWT_VALUE, LONG_KEY_VALUE):
        assert leaked not in summary, leaked
    assert pending_row["args_redacted"] is True
    assert pending_row["can_decide"] is True


async def test_member_pending_excludes_expired_and_cancelled(api):
    await _seed_matrix(api.factory)
    resp = await _get(api, f"{BASE_URL}/1/approvals", status="pending")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert [item["approval_id"] for item in data["approvals"]] == ["taskA:aaaaaaaaaaaaaaaa"]
    assert data["total"] == 1
    assert data["pending_count"] == 1
    assert data["pending_total"] == 2  # taskA + taskD（过期残留）
    # expired / cancelled 过滤映射
    expired = (await _get(api, f"{BASE_URL}/1/approvals", status="expired")).json()["data"]
    assert [item["approval_id"] for item in expired["approvals"]] == ["taskD:eeeeeeeeeeeeeeee"]
    cancelled = (await _get(api, f"{BASE_URL}/1/approvals", status="cancelled")).json()["data"]
    assert [item["approval_id"] for item in cancelled["approvals"]] == ["taskC:dddddddddddddddd"]
    decided = (await _get(api, f"{BASE_URL}/1/approvals", status="decided")).json()["data"]
    assert {item["status"] for item in decided["approvals"]} == {"approved", "rejected"}
    assert decided["total"] == 3  # B×2 + G


async def test_admin_scope_filters_and_pagination(api):
    await _seed_matrix(api.factory)
    api.state.user = _user(10, 1)
    resp = await _get(api, f"{BASE_URL}/1/approvals", status="all", page_size=50)
    data = resp.json()["data"]
    assert data["scope"] == "organization"
    ids = {item["approval_id"] for item in data["approvals"]}
    assert "taskF:ffffffffffffffff" in ids
    assert "taskE:9999999999999999" not in ids
    assert data["pending_count"] == 2  # A + F

    # requester 过滤
    own = (
        await _get(api, f"{BASE_URL}/1/approvals", status="all", requester_id=11, page_size=50)
    ).json()["data"]
    assert {item["requester"]["user_id"] for item in own["approvals"]} == {11}
    # tool 过滤
    tool = (
        await _get(api, f"{BASE_URL}/1/approvals", status="all", tool_name="execute_sql")
    ).json()["data"]
    assert tool["total"] == 2  # taskB 的第一条决定 + taskG
    # task/session 过滤
    task = (await _get(api, f"{BASE_URL}/1/approvals", status="all", task_id="taskF")).json()[
        "data"
    ]
    assert [i["approval_id"] for i in task["approvals"]] == ["taskF:ffffffffffffffff"]
    sess = (await _get(api, f"{BASE_URL}/1/approvals", status="all", session_id="sess-A")).json()[
        "data"
    ]
    assert [i["approval_id"] for i in sess["approvals"]] == ["taskA:aaaaaaaaaaaaaaaa"]
    # 时间过滤（taskB 的两条决定在 now-200/now-150）
    cutoff = datetime.now(UTC) - timedelta(seconds=170)
    recent = (
        await _get(
            api,
            f"{BASE_URL}/1/approvals",
            status="decided",
            created_after=cutoff.isoformat(),
            page_size=50,
        )
    ).json()["data"]
    assert [i["approval_id"] for i in recent["approvals"]] == ["taskB:cccccccccccccccc"]

    # 分页上限收敛到 200（批次六十七：默认 50 / 上限 200），非法状态 422，倒置时间 400
    huge = await _get(api, f"{BASE_URL}/1/approvals", status="all", page_size=999)
    assert huge.status_code == 200 and huge.json()["data"]["page_size"] == 200
    # 游标翻页：首页携带 next_cursor，下一页不重叠；损坏游标 400。
    cursor_first = await _get(api, f"{BASE_URL}/1/approvals", status="all", page_size=1)
    first_data = cursor_first.json()["data"]
    assert first_data["next_cursor"], "有更多数据时必须返回 next_cursor"
    cursor_second = await _get(
        api,
        f"{BASE_URL}/1/approvals",
        status="all",
        page_size=1,
        cursor=first_data["next_cursor"],
    )
    assert cursor_second.status_code == 200
    second_data = cursor_second.json()["data"]
    assert second_data["approvals"][0]["approval_id"] != first_data["approvals"][0]["approval_id"]
    # 游标页 total 必须是全量过滤总数，不随翻页递减。
    assert second_data["total"] == first_data["total"]
    bad_cursor = await _get(api, f"{BASE_URL}/1/approvals", status="all", cursor="garbage")
    assert bad_cursor.status_code == 400
    # 页码超过 offset 上限（5000/50=100）：400 + 提示 cursor，不得静默重复末页。
    beyond = await _get(api, f"{BASE_URL}/1/approvals", status="all", page=101)
    assert beyond.status_code == 400
    assert "cursor" in beyond.text.lower()
    bad = await _get(api, f"{BASE_URL}/1/approvals", status="nope")
    assert bad.status_code == 422
    inverted = await _get(
        api,
        f"{BASE_URL}/1/approvals",
        created_after=(datetime.now(UTC) - timedelta(days=1)).isoformat(),
        created_before=(datetime.now(UTC) - timedelta(days=2)).isoformat(),
    )
    assert inverted.status_code == 400


async def test_cross_org_bound_key_and_superuser(api):
    await _seed_matrix(api.factory)
    # 普通成员访问他组织 → 404（不泄露组织存在性）
    resp = await _get(api, f"{BASE_URL}/2/approvals", status="all")
    assert resp.status_code == 404
    # 组织绑定 API Key：owner 同时属于两组织，但 key 绑定 org1 不得漂移
    api.state.user = _user(10, 1, api_key_id="key-bound-1", token_org=1)
    assert (await _get(api, f"{BASE_URL}/2/approvals")).status_code == 404
    assert (await _get(api, f"{BASE_URL}/1/approvals")).status_code == 200
    # API Key 还必须具备 chat:read scope（收件箱读面）
    restricted = _user(10, 1, api_key_id="key-no-read", token_org=1)
    restricted.api_key_scopes = ["chat:write"]
    api.state.user = restricted
    assert (await _get(api, f"{BASE_URL}/1/approvals")).status_code == 403
    # 平台管理员可看任意现有组织
    api.state.user = _user(99, None, superuser=True)
    assert (await _get(api, f"{BASE_URL}/2/approvals", status="all")).status_code == 200
    # 不存在的组织：平台管理员同样 404
    assert (await _get(api, f"{BASE_URL}/404/approvals")).status_code == 404


async def test_detail_visibility_and_redaction(api):
    await _seed_matrix(api.factory)
    url = f"{BASE_URL}/1/approvals/taskA:aaaaaaaaaaaaaaaa"
    member = await api.client.get(url)
    assert member.status_code == 200
    item = member.json()["data"]
    assert item["tool_name"] == "execute_python"
    assert item["can_decide"] is True
    assert SECRET not in member.text and PASSWORD not in member.text
    assert "SECRET_QUERY_TEXT" not in member.text

    # 同事的审批：普通成员 404；组织管理员可见
    other = f"{BASE_URL}/1/approvals/taskF:ffffffffffffffff"
    assert (await api.client.get(other)).status_code == 404
    api.state.user = _user(10, 1)
    admin = await api.client.get(other)
    assert admin.status_code == 200
    assert admin.json()["data"]["can_decide"] is True  # supervisor 可应答
    # 跨组织详情 404（成员只属于 org1；admin10 同时是 org2 成员，故换回普通成员）
    api.state.user = _user(11, 1)
    assert (
        await api.client.get(f"{BASE_URL}/2/approvals/taskE:9999999999999999")
    ).status_code == 404
    # 非法/不存在 approval_id 404
    assert (await api.client.get(f"{BASE_URL}/1/approvals/nope")).status_code == 404


async def test_counts_endpoint_is_scoped_and_pagination_count_bounded(api):
    await _seed_matrix(api.factory)
    counts = await api.client.get(f"{BASE_URL}/1/approvals/counts")
    data = counts.json()["data"]
    assert data == {
        "pending_count": 1,
        "pending_total": 2,
        "expired_count": 1,
        "scope": "self",
    }
    # 分页不影响 pending_count（不是当前页条数）
    page = await _get(api, f"{BASE_URL}/1/approvals", status="pending", page_size=1)
    assert page.json()["data"]["pending_count"] == 1
    # 管理员：全组织计数（A + F，D 过期不计）
    api.state.user = _user(10, 1)
    admin_counts = (await api.client.get(f"{BASE_URL}/1/approvals/counts")).json()["data"]
    assert admin_counts["pending_count"] == 2 and admin_counts["scope"] == "organization"
    # 普通成员无法通过 requester_id 窥探他人
    api.state.user = _user(11, 1)
    peek = (
        await _get(api, f"{BASE_URL}/1/approvals", status="all", requester_id=10, page_size=50)
    ).json()["data"]
    assert {item["requester"]["user_id"] for item in peek["approvals"]} == {11}


async def test_pending_created_before_uses_requested_at(api):
    """created_before 必须过滤审批请求时间，而不是任务创建时间。"""
    now = time.time()
    old_task_created = datetime(2026, 1, 1)
    await _add_task(
        api.factory,
        "taskOld",
        user_id=11,
        run_state={
            "pending_approval": _pending(args_hash="4444444444444444", requested_at=now - 10)
        },
        created_at=old_task_created,
    )
    api.state.user = _user(11, 1)
    cutoff = datetime.now(UTC) - timedelta(hours=1)
    filtered = await _get(
        api,
        f"{BASE_URL}/1/approvals",
        status="pending",
        created_before=cutoff.isoformat(),
    )
    assert filtered.status_code == 200
    data = filtered.json()["data"]
    assert data["total"] == 0, "requested_at 晚于 cutoff，但任务创建时间早——不应出现"
    assert data["approvals"] == []
    unfiltered = await _get(api, f"{BASE_URL}/1/approvals", status="pending")
    assert unfiltered.json()["data"]["total"] == 1


async def test_malformed_snapshot_rows_do_not_break_inbox(api):
    """SQLite 毒丸快照（非法 JSON）不得让 JSON 谓词炸成 500。"""
    await _seed_matrix(api.factory)
    async with api.factory() as db:
        db.add(
            AgentTask(
                id="poison",
                user_id=11,
                organization_id=1,
                status=TaskStatus.WAITING_APPROVAL,
                query="q",
                created_at=datetime.now(UTC).replace(tzinfo=None),
                context_snapshot={"v": 1, "ctx": {"task_id": "poison", "query": "q"}, "run": {}},
            )
        )
        await db.commit()
        await db.execute(
            text("UPDATE agent_tasks SET context_snapshot = '{not-json' WHERE id = 'poison'")
        )
        await db.commit()

    api.state.user = _user(11, 1)
    for status in ("pending", "all", "decided", "expired", "cancelled"):
        resp = await _get(api, f"{BASE_URL}/1/approvals", status=status, page_size=50)
        assert resp.status_code == 200, (status, resp.text)
        assert "poison" not in resp.text
    counts = await api.client.get(f"{BASE_URL}/1/approvals/counts")
    assert counts.status_code == 200
    detail = await api.client.get(f"{BASE_URL}/1/approvals/poison:deadbeefdeadbeef")
    assert detail.status_code == 404


async def test_decision_endpoint_passes_org_admin_flag(api):
    await _seed_matrix(api.factory)
    captured: dict = {}

    async def _fake_apply(**kwargs):
        captured.update(kwargs)
        raise checkpoint.TaskNotWaitingApprovalError(
            "sentinel", detail={"task_id": kwargs.get("task_id")}
        )

    api.monkeypatch.setattr(checkpoint, "apply_approval_decision", _fake_apply)
    api.state.user = _user(10, 1)
    resp = await api.client.post(
        "/api/v1/agent/tasks/taskF/approval",
        json={"decision": "approve", "approval_id": "ffffffffffffffff"},
    )
    assert resp.status_code == 409, resp.text
    assert captured["user_id"] == 10
    assert captured["allow_org_admin"] is True
    assert captured["organization_id"] == 1

    # 普通成员应答自己的审批：allow_org_admin=False（owner-only CAS 语义不变）
    captured.clear()
    api.state.user = _user(11, 1)
    resp = await api.client.post(
        "/api/v1/agent/tasks/taskA/approval",
        json={"decision": "deny", "approval_id": "aaaaaaaaaaaaaaaa"},
    )
    assert resp.status_code == 409
    assert captured["user_id"] == 11
    assert captured["allow_org_admin"] is False


async def test_inline_admin_decision_resumes_as_owner_and_completes(api, monkeypatch):
    """F1：组织管理员代答后，inline 续跑必须以任务所有者身份执行并完成。"""
    fake = _FakeRedis()
    monkeypatch.setattr(checkpoint, "redis_client", fake)
    await _add_task(
        api.factory,
        "taskOwner",
        user_id=11,
        run_state={"pending_approval": _pending(args_hash="7777777777777777")},
        session_id="",
    )
    captured: dict = {}

    async def _fake_resume(task_id, user_id, **kwargs):
        captured["user_id"] = user_id
        captured["claim"] = kwargs.get("claim")
        await checkpoint.mark_terminal(task_id, TaskStatus.COMPLETED)
        yield AgentEvent(type="done", content="", task_id=task_id)

    monkeypatch.setattr(agent_service, "resume_chat", _fake_resume)
    api.state.user = _user(10, 1)  # 组织管理员，非任务所有者
    resp = await api.client.post(
        "/api/v1/agent/tasks/taskOwner/approval",
        json={"decision": "approve", "approval_id": "7777777777777777"},
    )
    assert resp.status_code == 200, resp.text
    assert captured["user_id"] == 11, "续跑必须使用 task.user_id，而不是管理员身份"
    assert captured["claim"] is False
    async with api.factory() as db:
        task = await db.get(AgentTask, "taskOwner")
    assert task.status == TaskStatus.COMPLETED
    assert "agent:task:lock:taskOwner" not in fake.store


async def test_inline_resume_failure_releases_lease(api, monkeypatch):
    """F1：续跑在接管前失败时，本次 decision 持有的 900s 租约必须归还。"""
    fake = _FakeRedis()
    monkeypatch.setattr(checkpoint, "redis_client", fake)
    await _add_task(
        api.factory,
        "taskFail",
        user_id=11,
        run_state={"pending_approval": _pending(args_hash="8888888888888888")},
        session_id="",
    )

    async def _boom(task_id, user_id, **kwargs):
        if False:  # pragma: no cover — 保持 async generator 形状
            yield AgentEvent(type="done", content="")
        raise RuntimeError("resume boom before ownership")

    monkeypatch.setattr(agent_service, "resume_chat", _boom)
    api.state.user = _user(10, 1)
    resp = await api.client.post(
        "/api/v1/agent/tasks/taskFail/approval",
        json={"decision": "approve", "approval_id": "8888888888888888"},
    )
    assert resp.status_code == 200, resp.text
    assert '"type": "error"' in resp.text or '"type":"error"' in resp.text
    assert "agent:task:lock:taskFail" not in fake.store, "失败路径不得把租约悬置 900s"
    async with api.factory() as db:
        task = await db.get(AgentTask, "taskFail")
    assert task.status == TaskStatus.RUNNING  # 诚实：决策已记账，续跑失败未伪造终态
