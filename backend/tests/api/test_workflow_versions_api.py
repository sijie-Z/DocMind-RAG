"""批次五十一：工作流版本序列 / 发布 / 回滚 / 执行绑定 / RBAC / 兼容矩阵。

真 SQLite（``Base.metadata.create_all``）+ ``httpx.ASGITransport``；执行端点用
假引擎抓取实际传入的 config，验证「执行绑定 published 而非 current 草稿」。
"""

from __future__ import annotations

import copy

import httpx
import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.database import get_db
from app.core.security import get_current_user
from app.models import Base
from app.models.organization import Organization
from app.models.rbac import (
    Permission,
    PermissionType,
    Role,
    role_permission_association,
    user_organization_role_association,
)
from app.models.user import User
from app.models.workflow import Workflow, WorkflowExecution, WorkflowVersion

_MIN_FLOW = {
    "nodes": [
        {
            "id": "in1",
            "type": "input",
            "data": {"prompt": "{{input}}"},
            "position": {"x": 0, "y": 0},
        },
        {"id": "out1", "type": "output", "data": {}, "position": {"x": 1, "y": 0}},
    ],
    "edges": [{"id": "e1", "source": "in1", "target": "out1"}],
}


def _flow(node_count: int = 2) -> dict:
    flow = copy.deepcopy(_MIN_FLOW)
    while len(flow["nodes"]) < node_count:
        index = len(flow["nodes"])
        flow["nodes"].append(
            {
                "id": f"n{index}",
                "type": "transform",
                "data": {"label": f"node {index}"},
                "position": {"x": index, "y": 0},
            }
        )
    return flow


def _user(uid: int, org: int | None, *, role: str = "user", superuser: bool = False) -> User:
    return User(
        id=uid,
        username=f"user{uid}",
        email=f"user{uid}@example.com",
        hashed_password="x",
        role=role,
        organization_id=org,
        is_active=True,
        is_superuser=superuser,
    )


async def _setup():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        s.add_all(
            [
                Organization(id=1, name="OrgA", owner_id=1),
                Organization(id=2, name="OrgB", owner_id=3),
                _user(1, 1, role="admin"),  # org A OrgAdmin
                _user(2, 1),  # org A 普通用户 / 创建者
                _user(3, 2, role="admin"),  # org B OrgAdmin
                _user(4, 1),  # org A 普通用户，但有 organization:update
                _user(99, None, role="admin", superuser=True),
            ]
        )
        await s.flush()
        org_admin_role = Role(name="OrgAdmin", description="组织管理员", is_system_role=False)
        publisher_role = Role(name="WorkflowPublisher", description="发布者", is_system_role=False)
        permission = Permission(
            name=PermissionType.UPDATE_ORGANIZATION.value,
            description="更新组织",
        )
        s.add_all([org_admin_role, publisher_role, permission])
        await s.flush()
        await s.execute(
            user_organization_role_association.insert(),
            [
                {"user_id": 1, "organization_id": 1, "role_id": org_admin_role.id},
                {"user_id": 3, "organization_id": 2, "role_id": org_admin_role.id},
                {"user_id": 4, "organization_id": 1, "role_id": publisher_role.id},
            ],
        )
        await s.execute(
            role_permission_association.insert(),
            [{"role_id": publisher_role.id, "permission_id": permission.id}],
        )
        await s.commit()
    return engine, factory


class _FakeWorkflowEngine:
    last_config = None
    instances: list[_FakeWorkflowEngine] = []

    def __init__(self, config, organization_id=None, user_id=None, session_id=None):
        type(self).last_config = config
        type(self).instances.append(self)
        self._results: list = []

    def set_event_callback(self, callback):
        self.callback = callback

    async def execute(self, input_data):
        return {"success": True, "output": "ok"}

    def get_node_results(self):
        return self._results


async def _call(factory, user, method: str, url: str, **kwargs):
    from app.main import app

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            return await ac.request(method, url, **kwargs)
    finally:
        app.dependency_overrides.clear()


async def _create_workflow(factory, user, *, name="wf", flow=None):
    response = await _call(
        factory,
        user,
        "POST",
        "/api/v1/workflows/",
        json={"name": name, "flow_data": flow or _flow()},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _get_versions(factory, user, workflow_id: int):
    response = await _call(factory, user, "GET", f"/api/v1/workflows/{workflow_id}/versions")
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _version_rows(factory, workflow_id: int) -> list[WorkflowVersion]:
    async with factory() as session:
        rows = (
            (
                await session.execute(
                    select(WorkflowVersion)
                    .where(WorkflowVersion.workflow_id == workflow_id)
                    .order_by(WorkflowVersion.version_number)
                )
            )
            .scalars()
            .all()
        )
        session.expunge_all()
        return list(rows)


@pytest.mark.asyncio
async def test_create_update_publish_rollback_sequence_and_immutability():
    engine, factory = await _setup()
    try:
        admin = _user(1, 1)
        created = await _create_workflow(factory, admin, flow=_flow(2))
        workflow_id = created["id"]
        assert created["current_version_number"] == 1
        assert created["published_version_number"] == 1, "创建默认发布 v1，保持可直接执行"

        versions = await _get_versions(factory, admin, workflow_id)
        assert versions["total"] == 1
        assert versions["items"][0]["version_number"] == 1
        assert versions["items"][0]["is_current"] is True
        assert versions["items"][0]["is_published"] is True

        # 保存 → v2（current 前进，published 不动）；历史 v1 快照不可变。
        response = await _call(
            factory,
            admin,
            "PUT",
            f"/api/v1/workflows/{workflow_id}",
            json={
                "flow_data": {
                    **_flow(3),
                    "allowed_tools": ["tool_search"],
                    "max_tokens": 1000,
                }
            },
        )
        assert response.status_code == 200, response.text
        updated = response.json()["data"]
        assert updated["version_created"] is True
        assert updated["current_version_number"] == 2
        assert updated["published_version_number"] == 1

        v1 = await _call(factory, admin, "GET", f"/api/v1/workflows/{workflow_id}/versions/1")
        assert v1.status_code == 200
        assert len(v1.json()["data"]["flow_data"]["nodes"]) == 2, "历史版本被改写"

        # 列表标记与草稿/发布指针一致；列表项不得回传整份快照。
        after_update = await _get_versions(factory, admin, workflow_id)
        by_number = {item["version_number"]: item for item in after_update["items"]}
        assert by_number[1]["is_current"] is False
        assert by_number[1]["is_published"] is True
        assert by_number[2]["is_current"] is True
        assert by_number[2]["is_published"] is False
        assert "flow_data" not in by_number[1], "版本列表不得携带 flow_data"

        # 相同内容重复保存不得制造新版本（自动保存防抖）。
        response = await _call(
            factory,
            admin,
            "PUT",
            f"/api/v1/workflows/{workflow_id}",
            json={
                "flow_data": {
                    **_flow(3),
                    "allowed_tools": ["tool_search"],
                    "max_tokens": 1000,
                }
            },
        )
        assert response.status_code == 200
        assert response.json()["data"]["version_created"] is False
        assert response.json()["data"]["current_version_number"] == 2

        # 显式发布 v2。
        response = await _call(
            factory,
            admin,
            "POST",
            f"/api/v1/workflows/{workflow_id}/publish",
            json={"version_number": 2},
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["published_version_number"] == 2

        # 回滚到 v1 = 复制为 v3（current=3；published 仍 2；历史 v1/v2 原样）。
        response = await _call(
            factory,
            admin,
            "POST",
            f"/api/v1/workflows/{workflow_id}/rollback",
            json={"version_number": 1},
        )
        assert response.status_code == 200, response.text
        rolled = response.json()["data"]
        assert rolled["rolled_back_to"] == 1
        assert rolled["version"]["version_number"] == 3
        assert rolled["current_version_number"] == 3
        assert rolled["published_version_number"] == 2

        rows = await _version_rows(factory, workflow_id)
        assert [row.version_number for row in rows] == [1, 2, 3]
        assert len(rows[0].flow_data["nodes"]) == 2, "回滚改写了历史版本"
        assert len(rows[1].flow_data["nodes"]) == 3
        assert len(rows[2].flow_data["nodes"]) == 2, "回滚快照未复制旧内容"

        # 回滚结果未发布：执行仍须绑定已发布 v2（3 节点）。
        detail = await _call(factory, admin, "GET", f"/api/v1/workflows/{workflow_id}")
        assert detail.json()["data"]["current_version_number"] == 3
        assert detail.json()["data"]["published_version_number"] == 2
        # 回滚必须把旧快照写回草稿（编辑器重新加载后看到的应与 v1 一致）。
        assert detail.json()["data"]["flow_data"] == v1.json()["data"]["flow_data"], (
            "回滚未把旧快照写回当前草稿"
        )

        # 发布指定版本（非 current）：回滚后 current=3，发布 v1 必须把 published 指向 v1，
        # 而不是把 current 草稿发布出去；再次发布 v2 不刷新其首次发布时间。
        v2_before_republish = (await _get_versions(factory, admin, workflow_id))["items"]
        v2_published_at = next(
            item["published_at"] for item in v2_before_republish if item["version_number"] == 2
        )
        response = await _call(
            factory,
            admin,
            "POST",
            f"/api/v1/workflows/{workflow_id}/publish",
            json={"version_number": 1},
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["published_version_number"] == 1

        response = await _call(
            factory,
            admin,
            "POST",
            f"/api/v1/workflows/{workflow_id}/publish",
            json={"version_number": 2},
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["published_version_number"] == 2
        v2_after_republish = (await _get_versions(factory, admin, workflow_id))["items"]
        assert (
            next(item["published_at"] for item in v2_after_republish if item["version_number"] == 2)
            == v2_published_at
        ), "重复发布不得改写首次发布时间"

        # 结构化 diff：v2(3 节点) → v3(2 节点) = 删除 1 节点。
        diff = await _call(
            factory,
            admin,
            "GET",
            f"/api/v1/workflows/{workflow_id}/versions/diff?from=2&to=3",
        )
        assert diff.status_code == 200, diff.text
        diff_data = diff.json()["data"]
        assert diff_data["summary"]["nodes_removed"] == 1
        assert diff_data["summary"]["config_changed"] == 2, "运行配置变化必须在 diff 中可见"
        assert {item["field"] for item in diff_data["config"]["changed"]} == {
            "allowed_tools",
            "max_tokens",
        }
        assert diff_data["nodes"]["removed"][0]["id"] == "n2"
        assert diff_data["truncated"] is False
        assert "flow_data" not in diff_data["from"], "diff 响应不得回传整份快照"

        missing = await _call(factory, admin, "GET", f"/api/v1/workflows/{workflow_id}/versions/99")
        assert missing.status_code == 404

        # 仅名称变更也必须生成新版本；随后同名重复保存去重。
        response = await _call(
            factory,
            admin,
            "PUT",
            f"/api/v1/workflows/{workflow_id}",
            json={"name": "renamed"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["version_created"] is True
        assert response.json()["data"]["current_version_number"] == 4
        version4 = await _call(factory, admin, "GET", f"/api/v1/workflows/{workflow_id}/versions/4")
        assert version4.json()["data"]["name"] == "renamed"
        assert len(version4.json()["data"]["flow_data"]["nodes"]) == 2

        response = await _call(
            factory,
            admin,
            "PUT",
            f"/api/v1/workflows/{workflow_id}",
            json={"name": "renamed"},
        )
        assert response.status_code == 200
        assert response.json()["data"]["version_created"] is False
        assert response.json()["data"]["current_version_number"] == 4
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_execute_binds_published_version_not_draft(monkeypatch):
    import app.api.v1.endpoints.workflow as workflow_ep

    monkeypatch.setattr(workflow_ep, "WorkflowEngine", _FakeWorkflowEngine)
    _FakeWorkflowEngine.last_config = None
    _FakeWorkflowEngine.instances = []

    engine, factory = await _setup()
    try:
        admin = _user(1, 1)
        created = await _create_workflow(factory, admin, flow=_flow(2))
        workflow_id = created["id"]

        # v2 是草稿：current=2，published=1。
        await _call(
            factory,
            admin,
            "PUT",
            f"/api/v1/workflows/{workflow_id}",
            json={"flow_data": _flow(3)},
        )

        response = await _call(
            factory,
            admin,
            "POST",
            f"/api/v1/workflows/{workflow_id}/execute?stream=false",
            json={"text": "hello"},
        )
        assert response.status_code == 200, response.text
        assert _FakeWorkflowEngine.last_config is not None
        assert len(_FakeWorkflowEngine.last_config.nodes) == 2, "执行读到了 current 草稿 v2"
        execution_id = response.json()["data"]["execution_id"]
        assert response.json()["data"]["version_number"] == 1

        detail = await _call(factory, admin, "GET", f"/api/v1/workflows/executions/{execution_id}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["data"]["version_number"] == 1
        assert detail.json()["data"]["workflow_version_id"] == created["current_version_id"]

        listed = await _call(
            factory,
            admin,
            "GET",
            f"/api/v1/workflows/executions?workflow_id={workflow_id}",
        )
        assert listed.status_code == 200
        item = listed.json()["data"]["items"][0]
        assert item["version_number"] == 1
        assert item["workflow_version_id"] == created["current_version_id"]

        async with factory() as session:
            execution = await session.get(WorkflowExecution, execution_id)
            assert execution.organization_id == 1
            assert execution.executed_by == 1
            assert execution.workflow_version_id == created["current_version_id"]

        # 发布 v2 后，执行绑定新发布版本。
        publish = await _call(
            factory,
            admin,
            "POST",
            f"/api/v1/workflows/{workflow_id}/publish",
            json={"version_number": 2},
        )
        assert publish.status_code == 200
        _FakeWorkflowEngine.last_config = None
        response = await _call(
            factory,
            admin,
            "POST",
            f"/api/v1/workflows/{workflow_id}/execute?stream=false",
            json={"text": "hello"},
        )
        assert response.status_code == 200
        assert len(_FakeWorkflowEngine.last_config.nodes) == 3
        assert response.json()["data"]["version_number"] == 2

        # 脏指针防御：published 指向别的 workflow 的版本时忽略该指针、回退 current，
        # 绝不把他人快照拿来执行。
        other = await _create_workflow(factory, admin, name="foreign", flow=_flow(4))
        async with factory() as session:
            workflow = await session.get(Workflow, workflow_id)
            workflow.published_version_id = other["current_version_id"]
            await session.commit()

        _FakeWorkflowEngine.last_config = None
        response = await _call(
            factory,
            admin,
            "POST",
            f"/api/v1/workflows/{workflow_id}/execute?stream=false",
            json={"text": "hello"},
        )
        assert response.status_code == 200, response.text
        assert len(_FakeWorkflowEngine.last_config.nodes) == 3, "执行了外 workflow 的快照"
        assert response.json()["data"]["version_number"] == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_execute_current_fallback_and_legacy_unknown_version(monkeypatch):
    import app.api.v1.endpoints.workflow as workflow_ep

    monkeypatch.setattr(workflow_ep, "WorkflowEngine", _FakeWorkflowEngine)
    _FakeWorkflowEngine.last_config = None

    engine, factory = await _setup()
    try:
        admin = _user(1, 1)
        # 迁移前历史工作流：直接落库、无版本行。
        async with factory() as session:
            legacy = Workflow(name="legacy", flow_data=_flow(2), created_by=1, organization_id=1)
            session.add(legacy)
            await session.commit()
            legacy_id = legacy.id

        response = await _call(
            factory,
            admin,
            "POST",
            f"/api/v1/workflows/{legacy_id}/execute?stream=false",
            json={"text": "hi"},
        )
        assert response.status_code == 200, response.text
        assert len(_FakeWorkflowEngine.last_config.nodes) == 2
        assert response.json()["data"]["version_number"] is None, "旧工作流不得伪造版本号"

        # 无 published 但有 current：执行回退 current。
        created = await _create_workflow(factory, admin, flow=_flow(2))
        workflow_id = created["id"]
        await _call(
            factory,
            admin,
            "PUT",
            f"/api/v1/workflows/{workflow_id}",
            json={"flow_data": _flow(3)},
        )
        async with factory() as session:
            workflow = await session.get(Workflow, workflow_id)
            workflow.published_version_id = None
            await session.commit()

        _FakeWorkflowEngine.last_config = None
        response = await _call(
            factory,
            admin,
            "POST",
            f"/api/v1/workflows/{workflow_id}/execute?stream=false",
            json={"text": "hi"},
        )
        assert response.status_code == 200, response.text
        assert len(_FakeWorkflowEngine.last_config.nodes) == 3
        assert response.json()["data"]["version_number"] == 2

        # 旧执行行（version 三列为 NULL）在列表/详情里版本号为 null。
        async with factory() as session:
            session.add(
                WorkflowExecution(
                    workflow_id=workflow_id,
                    status="completed",
                    input_data={"text": "old"},
                )
            )
            await session.commit()
            old_id = (
                await session.execute(
                    select(WorkflowExecution.id).where(
                        WorkflowExecution.workflow_id == workflow_id,
                        WorkflowExecution.workflow_version_id.is_(None),
                    )
                )
            ).scalar_one()

        listed = await _call(
            factory,
            admin,
            "GET",
            f"/api/v1/workflows/executions?workflow_id={workflow_id}",
        )
        old_item = next(item for item in listed.json()["data"]["items"] if item["id"] == old_id)
        assert old_item["version_number"] is None
        assert old_item["workflow_version_id"] is None
        detail = await _call(factory, admin, "GET", f"/api/v1/workflows/executions/{old_id}")
        assert detail.status_code == 200
        assert detail.json()["data"]["version_number"] is None

        # 脏软引用：执行记录的 workflow_version_id 指向别的 workflow 的版本，
        # 列表 join 必须同时校验 workflow_id，否则会显示他人的版本号。
        foreign = await _create_workflow(factory, admin, name="foreign-exec", flow=_flow(4))
        async with factory() as session:
            session.add(
                WorkflowExecution(
                    workflow_id=workflow_id,
                    workflow_version_id=foreign["current_version_id"],
                    status="completed",
                    input_data={"text": "dirty"},
                )
            )
            await session.commit()
            dirty_id = (
                await session.execute(
                    select(WorkflowExecution.id).where(
                        WorkflowExecution.workflow_id == workflow_id,
                        WorkflowExecution.workflow_version_id == foreign["current_version_id"],
                    )
                )
            ).scalar_one()

        listed = await _call(
            factory,
            admin,
            "GET",
            f"/api/v1/workflows/executions?workflow_id={workflow_id}",
        )
        dirty_item = next(item for item in listed.json()["data"]["items"] if item["id"] == dirty_id)
        assert dirty_item["version_number"] is None, "列表显示了外 workflow 的版本号"
        dirty_detail = await _call(
            factory, admin, "GET", f"/api/v1/workflows/executions/{dirty_id}"
        )
        assert dirty_detail.status_code == 200
        assert dirty_detail.json()["data"]["version_number"] is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_publish_rollback_rbac_and_cross_org_404():
    engine, factory = await _setup()
    try:
        admin_a = _user(1, 1)
        creator = _user(2, 1)
        admin_b = _user(3, 2)
        publisher = _user(4, 1)

        created = await _create_workflow(factory, creator, name="creator-wf")
        workflow_id = created["id"]

        # 普通创建者能读自己的版本，但发布/回滚 403。
        assert (await _get_versions(factory, creator, workflow_id))["total"] == 1
        for path in ("publish", "rollback"):
            response = await _call(
                factory,
                creator,
                "POST",
                f"/api/v1/workflows/{workflow_id}/{path}",
                json={"version_number": 1},
            )
            assert response.status_code == 403, (path, response.text)

        # OrgAdmin 与显式 organization:update 均可发布。
        for principal in (admin_a, publisher):
            response = await _call(
                factory,
                principal,
                "POST",
                f"/api/v1/workflows/{workflow_id}/publish",
                json={"version_number": 1},
            )
            assert response.status_code == 200, response.text

        # 跨组织（org B 管理员访问 org A 工作流）→ 404（不泄露存在性）。
        for method, url in (
            ("GET", f"/api/v1/workflows/{workflow_id}/versions"),
            ("GET", f"/api/v1/workflows/{workflow_id}/versions/1"),
            ("GET", f"/api/v1/workflows/{workflow_id}/versions/diff?from=1&to=1"),
            ("POST", f"/api/v1/workflows/{workflow_id}/publish"),
            ("POST", f"/api/v1/workflows/{workflow_id}/rollback"),
        ):
            response = await _call(factory, admin_b, method, url, json={"version_number": 1})
            assert response.status_code == 404, (method, url, response.text)

        # 目标版本不存在 → 404；跨 workflow 版本号不串用。
        for path in ("publish", "rollback"):
            response = await _call(
                factory,
                admin_a,
                "POST",
                f"/api/v1/workflows/{workflow_id}/{path}",
                json={"version_number": 99},
            )
            assert response.status_code == 404, response.text
        response = await _call(
            factory,
            admin_a,
            "GET",
            f"/api/v1/workflows/{workflow_id}/versions/diff?from=1&to=99",
        )
        assert response.status_code == 404

        # 版本归属：另一个 workflow 有 v3，但当前 workflow 只有 v1；
        # 若不校验 workflow 归属（只按 version_number 全局查），会错误地发布他人版本。
        other = await _create_workflow(factory, admin_a, name="other-wf")
        other_id = other["id"]
        for node_count in (4, 5):
            await _call(
                factory,
                admin_a,
                "PUT",
                f"/api/v1/workflows/{other_id}",
                json={"flow_data": _flow(node_count)},
            )

        # 版本列表/详情按 workflow 隔离：A 只有 v1，不得看到 other 的 v3。
        own_versions = await _get_versions(factory, admin_a, workflow_id)
        assert own_versions["total"] == 1
        assert all(item["workflow_id"] == workflow_id for item in own_versions["items"])
        foreign_detail = await _call(
            factory, admin_a, "GET", f"/api/v1/workflows/{workflow_id}/versions/3"
        )
        assert foreign_detail.status_code == 404, "跨 workflow 版本详情串号"
        own_v1 = await _call(factory, admin_a, "GET", f"/api/v1/workflows/{workflow_id}/versions/1")
        assert own_v1.status_code == 200
        assert len(own_v1.json()["data"]["flow_data"]["nodes"]) == 2

        for path in ("publish", "rollback"):
            response = await _call(
                factory,
                admin_a,
                "POST",
                f"/api/v1/workflows/{workflow_id}/{path}",
                json={"version_number": 3},
            )
            assert response.status_code == 404, (path, response.text)
        response = await _call(
            factory,
            admin_a,
            "GET",
            f"/api/v1/workflows/{workflow_id}/versions/diff?from=1&to=3",
        )
        assert response.status_code == 404

        # 平台超管可管理任意组织工作流。
        response = await _call(
            factory,
            _user(99, None, superuser=True),
            "POST",
            f"/api/v1/workflows/{workflow_id}/publish",
            json={"version_number": 1},
        )
        assert response.status_code == 200, response.text
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_concurrent_version_number_conflict_returns_409(monkeypatch):
    from app.services import workflow_version_service as service

    engine, factory = await _setup()
    try:
        admin = _user(1, 1)
        created = await _create_workflow(factory, admin, flow=_flow(2))
        workflow_id = created["id"]

        # 模拟并发：两个请求都算出了已被占用的版本号 → 唯一键冲突 → 409。
        async def _stale_number(db, wf_id):
            return 1

        monkeypatch.setattr(service, "next_version_number", _stale_number)
        response = await _call(
            factory,
            admin,
            "PUT",
            f"/api/v1/workflows/{workflow_id}",
            json={"name": "renamed", "flow_data": _flow(3)},
        )
        assert response.status_code == 409, response.text

        # 409 不得留下半提交状态：仍是 v1 且内容未变。
        versions = await _get_versions(factory, admin, workflow_id)
        assert versions["total"] == 1
        detail = await _call(factory, admin, "GET", f"/api/v1/workflows/{workflow_id}")
        assert detail.json()["data"]["name"] == "wf"
        assert len(detail.json()["data"]["flow_data"]["nodes"]) == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_version_list_selects_summary_columns_only():
    """列表不得 SELECT/hydrate flow_data（大快照会让 50 行列表退化到秒级）。"""
    engine, factory = await _setup()
    statements: list[str] = []

    def _capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _capture)
    try:
        admin = _user(1, 1)
        created = await _create_workflow(factory, admin, flow=_flow(2))
        statements.clear()

        response = await _call(
            factory,
            admin,
            "GET",
            f"/api/v1/workflows/{created['id']}/versions",
        )
        assert response.status_code == 200, response.text

        version_selects = [
            statement for statement in statements if "FROM workflow_versions" in statement
        ]
        assert version_selects, "未捕获到版本查询"
        assert all("flow_data" not in statement for statement in version_selects), (
            "版本列表/指针查询不得选择 flow_data",
            version_selects,
        )
        assert response.json()["data"]["items"][0]["version_number"] == 1
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _capture)
        await engine.dispose()
