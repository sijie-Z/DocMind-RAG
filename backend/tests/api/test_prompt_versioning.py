"""提示词版本对齐与生命周期审计（批次六十五，P1-4）。

钉住的不变量：

- 版本行 N 精确记录模板在版本 N 时的 name/content/description；
  更新 v{N}→v{N+1} 写入的是**新内容**，不是变更前的旧内容；
- 回滚 vN 原样恢复该版本行（name/content/description），且不新增/消耗版本号；
  回滚后下一次编辑追加 max(历史版本)+1（v1→v2→restore v1→update ⇒ v3），
  不会产生重复或错位版本行；
- 并发更新：行锁不可用的数据库（SQLite）由 ``WHERE version = expected``
  版本守卫兜底——过期写者收到 409，不得写出重复/覆盖版本；
- 删除在行锁内重读并重验权限：读取后被管理员并发激活的模板，草稿创建者
  不得删除（403，模板保留）；
- 只带未变化 ``is_active``（或空负载）的 PUT 是幂等无操作：不制造空版本行、
  不写审计；
- create/update/delete/restore 全部写审计，detail 只含元数据（名称/层级/
  版本号/字段名），绝不包含提示词正文。

真 SQLite 文件库 + ``httpx.ASGITransport``，仅覆盖提示词端点。
"""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.models.organization import Organization
from app.models.prompt import PromptTemplate
from app.models.rbac import Role, user_organization_role_association
from app.models.user import User

PROMPTS = "/api/v1/prompts"


def _user(uid: int = 1, org: int | None = 1) -> SimpleNamespace:
    return SimpleNamespace(
        id=uid,
        username=f"user{uid}",
        organization_id=org,
        is_superuser=False,
        is_active=True,
        role="user",
    )


@pytest.fixture
async def api(tmp_path):
    from app.main import app

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'prompts.db').as_posix()}",
        connect_args={"timeout": 5},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        s.add(Organization(id=1, name="org-a", owner_id=1))
        s.add(
            User(
                id=1,
                username="user1",
                email="user1@example.com",
                hashed_password="x",
                is_active=True,
                organization_id=1,
            )
        )
        org_admin_role = Role(name="OrgAdmin", description="组织管理员", is_system_role=False)
        s.add(org_admin_role)
        await s.flush()
        # user 10 = 本组织管理员（用于「管理员并发激活」竞态用例）
        await s.execute(
            user_organization_role_association.insert().values(
                user_id=10, organization_id=1, role_id=org_admin_role.id
            )
        )
        await s.commit()

    async def _override_db():
        async with factory() as s:
            yield s

    state = SimpleNamespace(user=_user())
    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: state.user
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield SimpleNamespace(client=ac, factory=factory, engine=engine, state=state)
    app.dependency_overrides.clear()
    await engine.dispose()


async def _versions(api, prompt_id: int) -> dict[int, dict]:
    r = await api.client.get(f"{PROMPTS}/{prompt_id}/versions")
    assert r.status_code == 200, r.text
    return {row["version"]: row for row in r.json()}


async def _create(api, name: str, content: str, description: str | None = None) -> int:
    r = await api.client.post(
        f"{PROMPTS}/",
        json={"name": name, "content": content, "description": description},
    )
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 1
    return r.json()["id"]


async def test_version_rows_match_content_across_update_restore_update(api):
    pid = await _create(api, "align", "C1", "D1")

    versions = await _versions(api, pid)
    assert set(versions) == {1}
    assert (
        versions[1]["name"],
        versions[1]["content"],
        versions[1]["description"],
    ) == ("align", "C1", "D1")

    # 更新 v1 -> v2：v2 版本行必须持有**新**内容/名称/描述。
    r = await api.client.put(
        f"{PROMPTS}/{pid}",
        json={"name": "align-v2", "content": "C2", "description": "D2"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 2
    assert (r.json()["name"], r.json()["content"], r.json()["description"]) == (
        "align-v2",
        "C2",
        "D2",
    )
    versions = await _versions(api, pid)
    assert set(versions) == {1, 2}
    assert versions[2]["content"] == "C2", "v2 行必须是变更后的内容（旧实现写的是 v1 内容）"
    assert (versions[2]["name"], versions[2]["description"]) == ("align-v2", "D2")
    # v1 历史行不可变
    assert (
        versions[1]["name"],
        versions[1]["content"],
        versions[1]["description"],
    ) == ("align", "C1", "D1")

    # 回滚 v1：原样恢复 v1，且不新增版本行、不消耗版本号。
    r = await api.client.post(f"{PROMPTS}/{pid}/restore/1")
    assert r.status_code == 200, r.text
    assert (
        r.json()["name"],
        r.json()["content"],
        r.json()["description"],
        r.json()["version"],
    ) == ("align", "C1", "D1", 1)
    assert set(await _versions(api, pid)) == {1, 2}, "回滚不得追加版本行"

    # 回滚 v2：原样恢复 v2。
    r = await api.client.post(f"{PROMPTS}/{pid}/restore/2")
    assert r.status_code == 200, r.text
    assert (
        r.json()["name"],
        r.json()["content"],
        r.json()["description"],
        r.json()["version"],
    ) == ("align-v2", "C2", "D2", 2)
    assert set(await _versions(api, pid)) == {1, 2}

    # 回滚后继续编辑：必须追加 v3（max 历史版本 + 1），不得复用/覆盖 v2。
    r = await api.client.put(f"{PROMPTS}/{pid}", json={"content": "C3"})
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 3
    assert r.json()["content"] == "C3"
    versions = await _versions(api, pid)
    assert set(versions) == {1, 2, 3}
    assert versions[3]["content"] == "C3"
    assert versions[2]["content"] == "C2", "v2 历史行必须保持不变"
    assert versions[1]["content"] == "C1"

    r = await api.client.get(f"{PROMPTS}/{pid}/version/2")
    assert r.status_code == 200 and r.json()["content"] == "C2"

    # 指针回退到 v1（历史最大仍是 v3）后再编辑：必须追加 v4，
    # 不能按「当前指针 + 1」复用已存在的 v2/v3。
    r = await api.client.post(f"{PROMPTS}/{pid}/restore/1")
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 1
    r = await api.client.put(f"{PROMPTS}/{pid}", json={"content": "C4"})
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 4, "回滚后编辑必须追加在历史最大版本之后"
    assert r.json()["content"] == "C4"
    versions = await _versions(api, pid)
    assert set(versions) == {1, 2, 3, 4}
    assert versions[2]["content"] == "C2"
    assert versions[3]["content"] == "C3"
    assert versions[4]["content"] == "C4"


async def test_concurrent_update_stale_writer_conflicts_without_duplicate_versions(
    api, monkeypatch
):
    """过期写者（读到 v1 后另一请求已提交 v2）必须 409，不得写出重复/错位 v2。"""
    from app.api.v1.endpoints import prompts as prompts_module

    pid = await _create(api, "race", "base")

    stale: dict = {}
    paused = asyncio.Event()
    release = asyncio.Event()

    original_load = prompts_module._load_prompt_in_scope

    async def capturing_load(db, current_user, prompt_id, org_id):
        prompt = await original_load(db, current_user, prompt_id, org_id)
        stale.setdefault("prompt", prompt)
        return prompt

    original_lock = prompts_module._lock_prompt_for_write
    calls = {"count": 0}

    async def stale_first_lock(db, prompt_id):
        calls["count"] += 1
        if calls["count"] == 1:
            # 写者 A：读取事务已提交、未持锁时暂停；B 先完成 v2。
            paused.set()
            await release.wait()
            return stale["prompt"]
        return await original_lock(db, prompt_id)

    monkeypatch.setattr(prompts_module, "_load_prompt_in_scope", capturing_load)
    monkeypatch.setattr(prompts_module, "_lock_prompt_for_write", stale_first_lock)

    async def writer_a():
        return await api.client.put(f"{PROMPTS}/{pid}", json={"content": "writer-a"})

    task = asyncio.create_task(writer_a())
    await asyncio.wait_for(paused.wait(), timeout=5)
    r_b = await api.client.put(f"{PROMPTS}/{pid}", json={"content": "writer-b"})
    assert r_b.status_code == 200, r_b.text
    assert r_b.json()["version"] == 2
    release.set()
    r_a = await asyncio.wait_for(task, timeout=10)

    assert r_a.status_code == 409, r_a.text
    versions = await _versions(api, pid)
    assert sorted(versions) == [1, 2], "过期写者不得追加重复 v2 或覆盖历史"
    assert versions[2]["content"] == "writer-b"
    async with api.factory() as s:
        template = await s.get(PromptTemplate, pid)
        assert template.version == 2
        assert template.content == "writer-b", "主表内容必须与 v2 版本行一致"


async def test_lifecycle_audit_metadata_only(api, monkeypatch):
    calls: list[dict] = []

    async def _capture(**kwargs):
        calls.append(kwargs)

    from app.services.audit_service import audit_service

    monkeypatch.setattr(audit_service, "log_activity", _capture)

    # 低熵显式假值（非凭据）：勿改成高熵串，gitleaks 会按密钥误报。
    body_sentinel = "test-secret-not-real"
    r = await api.client.post(
        f"{PROMPTS}/",
        json={"name": "audited", "content": body_sentinel, "scope": "personal"},
    )
    assert r.status_code == 200, r.text
    pid = r.json()["id"]

    creates = [c for c in calls if c["action"] == "create_prompt"]
    assert len(creates) == 1
    assert creates[0]["target_type"] == "prompt_template"
    assert creates[0]["target_id"] == str(pid)
    assert "audited" in (creates[0]["detail"] or "")
    assert body_sentinel not in (creates[0]["detail"] or "")

    r = await api.client.put(f"{PROMPTS}/{pid}", json={"content": body_sentinel + "-v2"})
    assert r.status_code == 200, r.text
    updates = [c for c in calls if c["action"] == "update_prompt"]
    assert len(updates) == 1
    assert updates[0]["target_id"] == str(pid)
    assert "content" in (updates[0]["detail"] or ""), "应记录变更字段名"
    assert body_sentinel not in (updates[0]["detail"] or "")

    r = await api.client.post(f"{PROMPTS}/{pid}/restore/1")
    assert r.status_code == 200, r.text
    restores = [c for c in calls if c["action"] == "restore_prompt"]
    assert len(restores) == 1
    assert restores[0]["target_id"] == str(pid)
    assert "v1" in (restores[0]["detail"] or "")
    assert body_sentinel not in (restores[0]["detail"] or "")

    r = await api.client.delete(f"{PROMPTS}/{pid}")
    assert r.status_code == 200, r.text
    deletes = [c for c in calls if c["action"] == "delete_prompt"]
    assert len(deletes) == 1
    assert deletes[0]["target_id"] == str(pid)
    assert "audited" in (deletes[0]["detail"] or "")
    assert body_sentinel not in (deletes[0]["detail"] or "")


async def test_delete_rechecks_authorization_under_lock_after_concurrent_activation(
    api, monkeypatch
):
    """读取后被管理员并发激活：草稿创建者的删除必须 403 且模板保留（R1）。"""
    from app.api.v1.endpoints import prompts as prompts_module

    pid = await _create(api, "race-delete", "content")

    paused = asyncio.Event()
    release = asyncio.Event()
    original_lock = prompts_module._lock_prompt_for_write
    calls = {"count": 0}

    async def pause_first_lock(db, prompt_id):
        calls["count"] += 1
        if calls["count"] == 1:
            paused.set()
            await release.wait()
        return await original_lock(db, prompt_id)

    monkeypatch.setattr(prompts_module, "_lock_prompt_for_write", pause_first_lock)

    async def delete_task():
        return await api.client.delete(f"{PROMPTS}/{pid}")

    task = asyncio.create_task(delete_task())
    await asyncio.wait_for(paused.wait(), timeout=5)

    # 删除请求已读完（事务已提交）但尚未加锁时，管理员并发激活模板。
    api.state.user = _user(uid=10, org=1)
    r_activate = await api.client.put(f"{PROMPTS}/{pid}", json={"is_active": True})
    assert r_activate.status_code == 200, r_activate.text
    assert r_activate.json()["is_active"] is True
    api.state.user = _user()

    release.set()
    r_delete = await asyncio.wait_for(task, timeout=10)
    assert r_delete.status_code == 403, r_delete.text

    async with api.factory() as s:
        still = await s.get(PromptTemplate, pid)
        assert still is not None, "已激活模板不得被旧快照删除"
        assert still.is_active is True
    assert set(await _versions(api, pid)) == {1, 2}


async def test_unchanged_is_active_only_put_is_noop(api, monkeypatch):
    """只带未变化 is_active（或空负载）的 PUT 不制造版本行、不写审计（R4）。"""
    pid = await _create(api, "noop-activation", "body")

    calls: list[dict] = []

    async def _capture(**kwargs):
        calls.append(kwargs)

    from app.services.audit_service import audit_service

    monkeypatch.setattr(audit_service, "log_activity", _capture)

    # 组织模板为非管理员创建的草稿（is_active=False）；回传未变化的值应无操作。
    r = await api.client.put(f"{PROMPTS}/{pid}", json={"is_active": False})
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 1
    assert r.json()["is_active"] is False
    assert set(await _versions(api, pid)) == {1}, "未变化的 is_active 不得新增版本行"
    assert calls == [], "无变化的 PUT 不写审计"

    # 空负载同为幂等无操作。
    r = await api.client.put(f"{PROMPTS}/{pid}", json={})
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 1
    assert set(await _versions(api, pid)) == {1}
    assert calls == []
