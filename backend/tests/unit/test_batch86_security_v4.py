"""批次八十六安全 v4 单元回归：V4-C1 / V4-H2 / V4-H4 / V4-H1（引擎输入清洗）。

变异点（任一修复被删 → 对应用例红）：
- ``is_org_admin`` 对组织绑定 Key 直接返回「目标组织 == 绑定组织」→ C1 用例红；
- Schema 校验器删除节点预算 / 记忆化 → 对抗 schema/预算用例红；
- ZIP 预检删除 EOCD ``cd_size`` 约束 → 伪造 cd_size/entries 用例红；
- 子流程 ``_subworkflow_input`` 放行保留键 → 引擎映射清洗用例红。
"""

from __future__ import annotations

import struct
import time
import zipfile
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.agent.schema_validation as schema_mod
import app.services.document_parser as parser_mod
from app.agent.schema_validation import prepare_arguments, validate_against_schema
from app.core.security import is_org_admin, is_platform_admin_unbound
from app.models import Base
from app.models.organization import Organization
from app.models.rbac import Role, user_organization_role_association
from app.models.user import User
from app.services.document_parser import (
    DocumentResourceLimitError,
    _preflight_ooxml_zip,
    _preflight_zip_entry_count,
)
from app.services.workflow_engine import WorkflowEngine
from tests.unit._batch71_helpers import config, edge, node

# ── V4-C1：组织绑定 API Key 不得由绑定推导 OrgAdmin ──────────────────────


@pytest.fixture()
async def org_role_db():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all(
            [
                Organization(id=1, name="Org A", owner_id=12),
                Organization(id=2, name="Org B", owner_id=99),
                User(
                    id=10,
                    username="member",
                    email="member@example.test",
                    hashed_password="x",
                    organization_id=1,
                    is_active=True,
                ),
                User(
                    id=11,
                    username="orgadmin",
                    email="orgadmin@example.test",
                    hashed_password="x",
                    organization_id=1,
                    is_active=True,
                ),
                User(
                    id=12,
                    username="root",
                    email="root@example.test",
                    hashed_password="x",
                    organization_id=1,
                    is_active=True,
                    is_superuser=True,
                ),
            ]
        )
        await session.flush()
        role = Role(name="OrgAdmin", description="org admin", is_system_role=False)
        session.add(role)
        await session.flush()
        await session.execute(
            user_organization_role_association.insert(),
            [{"user_id": 11, "organization_id": 1, "role_id": role.id}],
        )
        await session.commit()
        try:
            yield session
        finally:
            pass
    await engine.dispose()


def _bound(user_id: int, org_id: int, *, superuser: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id,
        is_superuser=superuser,
        organization_id=org_id,
        is_active=True,
        api_key_id=f"key-{user_id}-{org_id}",
        token_organization_id=org_id,
    )


@pytest.mark.asyncio
async def test_is_org_admin_bound_member_key_denied_but_orgadmin_and_superuser_scoped(org_role_db):
    db = org_role_db

    # 普通成员的组织绑定 key：即使目标组织 == 绑定组织，也不能获得 OrgAdmin。
    member_key = _bound(10, 1)
    assert await is_org_admin(db, member_key, 1) is False
    assert await is_org_admin(db, member_key, 2) is False
    assert await is_org_admin(db, member_key, None) is False
    assert is_platform_admin_unbound(member_key) is False

    # 真正的 OrgAdmin（无绑定 key / 绑定本组织 key）仍允许本组织管理，跨组织拒绝。
    org_admin_jwt = SimpleNamespace(id=11, is_superuser=False, organization_id=1)
    org_admin_key = _bound(11, 1)
    for user in (org_admin_jwt, org_admin_key):
        assert await is_org_admin(db, user, 1) is True
        assert await is_org_admin(db, user, 2) is False
        assert await is_org_admin(db, user, "not-an-org") is False

    # 绑定超管 key：仅绑定组织内是管理员；跨组织/非法组织 false。
    bound_superuser = _bound(12, 1, superuser=True)
    assert await is_org_admin(db, bound_superuser, 1) is True
    assert await is_org_admin(db, bound_superuser, 2) is False
    assert await is_org_admin(db, bound_superuser, None) is False
    assert is_platform_admin_unbound(bound_superuser) is False

    # 未绑定超管（JWT / 非绑定 key）保持全局旁路。
    unbound_superuser = SimpleNamespace(id=12, is_superuser=True, organization_id=1)
    assert await is_org_admin(db, unbound_superuser, 1) is True
    assert await is_org_admin(db, unbound_superuser, 2) is True
    assert is_platform_admin_unbound(unbound_superuser) is True

    # 普通成员即使不绑定 key 也绝不能被判为 OrgAdmin。
    member_jwt = SimpleNamespace(id=10, is_superuser=False, organization_id=1)
    assert await is_org_admin(db, member_jwt, 1) is False


# ── V4-H2：JSON Schema 复杂度预算 / 记忆化 ──────────────────────────────


def _nested_anyof_ref_schema(levels: int) -> dict:
    definitions: dict[str, object] = {"a0": {"type": "string"}}
    for level in range(1, levels + 1):
        definitions[f"a{level}"] = {
            "anyOf": [
                {"$ref": f"#/$defs/a{level - 1}"},
                {"$ref": f"#/$defs/a{level - 1}"},
            ]
        }
    return {
        "$defs": definitions,
        "anyOf": [
            {"$ref": f"#/$defs/a{levels}"},
            {"$ref": f"#/$defs/a{levels}"},
        ],
    }


def test_adversarial_nested_anyof_ref_schema_finishes_fast_and_fails_closed():
    schema = _nested_anyof_ref_schema(40)
    started = time.monotonic()
    prepared = prepare_arguments(123, schema)
    elapsed = time.monotonic() - started
    assert not prepared.ok
    assert elapsed < 2.0, f"对抗 schema 校验耗时过长: {elapsed:.2f}s"
    ok, reason = validate_against_schema(123, schema)
    assert ok is False
    assert reason

    # 合法值仍按 schema 语义通过（防止预算修复把一切拒绝）。
    valid = prepare_arguments("ok", schema)
    assert valid.ok, valid.error_dicts()


def test_validation_budget_exceeded_fails_closed_with_schema_error(monkeypatch):
    schema = {
        "type": "object",
        "properties": {f"p{index}": {"type": "string"} for index in range(30)},
    }
    value = {f"p{index}": index for index in range(30)}

    monkeypatch.setattr(schema_mod, "_MAX_VALIDATION_NODES", 10)
    prepared = prepare_arguments(value, schema)
    assert not prepared.ok
    assert any(
        issue.code == "schema_error" and "budget" in issue.reason for issue in prepared.errors
    ), prepared.error_dicts()

    ok, reason = validate_against_schema(value, schema)
    assert ok is False
    assert "budget" in reason

    # 预算恢复后同一输入只产生普通类型错误（证明失败确由预算触发）。
    monkeypatch.setattr(schema_mod, "_MAX_VALIDATION_NODES", 10_000)
    restored = prepare_arguments(value, schema)
    assert not restored.ok
    assert all(issue.code != "schema_error" for issue in restored.errors)


def test_defaults_apply_budget_is_bounded(monkeypatch):
    schema = {
        "allOf": [
            {"$ref": "#/$defs/loop"},
            {"$ref": "#/$defs/loop"},
        ],
        "$defs": {
            "loop": {
                "allOf": [
                    {"$ref": "#/$defs/leaf"},
                    {"$ref": "#/$defs/leaf"},
                ]
            },
            "leaf": {"type": "string", "default": "x"},
        },
    }
    monkeypatch.setattr(schema_mod, "_MAX_VALIDATION_NODES", 4)
    prepared = prepare_arguments({}, schema)
    assert not prepared.ok
    assert any(
        issue.code == "schema_error" and "budget" in issue.reason for issue in prepared.errors
    ), prepared.error_dicts()


@pytest.mark.asyncio
async def test_registry_maps_budget_failure_to_invalid_arguments(monkeypatch):
    from app.agent.registry import ToolRegistry

    registry = ToolRegistry()

    async def handler(**_kwargs):
        return "never"

    schema = {
        "type": "object",
        "properties": {f"p{index}": {"type": "string"} for index in range(30)},
        "required": [f"p{index}" for index in range(30)],
    }
    registry.register(name="adv_tool", description="adv", parameters=schema, handler=handler)
    monkeypatch.setattr(schema_mod, "_MAX_VALIDATION_NODES", 10)

    result = await registry.execute_detailed(
        "adv_tool", {f"p{index}": index for index in range(30)}
    )
    assert result.success is False
    assert result.error is not None and result.error.code == "invalid_arguments"
    assert any(err.get("code") == "schema_error" for err in result.error.raw["errors"])


# ── V4-H4：ZIP/OOXML 中央目录预检（cd_size / entries） ───────────────────


def _eocd(entries: int, cd_size: int, cd_offset: int = 0, comment_len: int = 0) -> bytes:
    return struct.pack(
        "<4s4H2IH",
        b"PK\x05\x06",
        0,
        0,
        entries,
        entries,
        cd_size,
        cd_offset,
        comment_len,
    )


def test_zip_preflight_rejects_crafted_small_entries_large_cd_size(tmp_path, monkeypatch):
    path = tmp_path / "forged-cd.docx"
    cd_bytes = b"\x00" * 4000
    path.write_bytes(cd_bytes + _eocd(entries=1, cd_size=len(cd_bytes)))
    monkeypatch.setattr(parser_mod, "_OOXML_MAX_ENTRIES", 10)

    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_zip_entry_count(str(path))
    assert exc.value.limit_type == "ooxml_max_entries"
    with pytest.raises(DocumentResourceLimitError):
        _preflight_ooxml_zip(str(path))


def test_zip_preflight_rejects_entries_count_inconsistent_with_cd_size(tmp_path, monkeypatch):
    path = tmp_path / "entries-mismatch.docx"
    # 声明 20 条记录但 cd_size 仅 100 字节（最小 20*46=920），结构自相矛盾。
    path.write_bytes(b"\x00" * 100 + _eocd(entries=20, cd_size=100))
    monkeypatch.setattr(parser_mod, "_OOXML_MAX_ENTRIES", 100)

    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_zip_entry_count(str(path))
    assert exc.value.limit_type == "ooxml_max_entries"


def test_zip_preflight_zip64_cd_size_is_also_bounded(tmp_path, monkeypatch):
    path = tmp_path / "zip64-forged.docx"
    cd_size = 4000
    z64_offset = cd_size
    record = struct.pack(
        "<4sQ2H2I4Q",
        b"PK\x06\x06",
        44,
        45,
        45,
        0,
        0,
        1,
        1,
        cd_size,
        0,
    )
    locator = struct.pack("<4sIQI", b"PK\x06\x07", 0, z64_offset, 1)
    eocd = _eocd(entries=0xFFFF, cd_size=0xFFFFFFFF, cd_offset=0xFFFFFFFF)
    path.write_bytes(b"\x00" * cd_size + record + locator + eocd)
    monkeypatch.setattr(parser_mod, "_OOXML_MAX_ENTRIES", 10)

    with pytest.raises(DocumentResourceLimitError):
        _preflight_zip_entry_count(str(path))


def test_zip_preflight_rejects_trailing_bytes_after_eocd(tmp_path):
    path = tmp_path / "trailing.docx"
    path.write_bytes(_eocd(entries=0, cd_size=0) + b"garbage")
    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_zip_entry_count(str(path))
    assert exc.value.limit_type == "ooxml_eocd_mismatch"


def test_zip_preflight_accepts_valid_docx_like_archive(tmp_path):
    path = tmp_path / "valid.docx"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<w:document/>")
    _preflight_zip_entry_count(str(path))
    _preflight_ooxml_zip(str(path))


# ── V4-H1：子流程 inputMapping 保留键剥离（引擎层） ─────────────────────


@pytest.mark.asyncio
async def test_subworkflow_input_mapping_strips_reserved_trigger_keys():
    flow = config(
        [
            node(
                "sub",
                "subworkflow",
                workflowId=2,
                version="latest",
                inputMapping={
                    "query": "{{input.text}}",
                    "_workflow_trigger_creator": 99,
                    "_workflow_trigger_id": 7,
                    "_workflow_trigger_test": True,
                },
                outputMapping={"child_answer": "output"},
            ),
            node("out", "output"),
        ],
        [edge("e1", "sub", "out")],
    )
    calls: list[dict] = []

    async def runner(workflow_id, version, child_input, **kwargs):
        calls.append({"workflow_id": workflow_id, "input": child_input})
        return {
            "success": True,
            "execution_id": 77,
            "output": "done",
            "context": {},
            "node_outputs": {},
            "tokens_used": 0,
            "cost_used": 0.0,
        }

    engine = WorkflowEngine(flow, workflow_id=1)
    engine.set_subworkflow_runner(runner)
    result = await engine.execute(
        {
            "text": "hello",
            "_workflow_trigger_creator": 42,
            "_workflow_trigger_id": 3,
        }
    )
    assert result["success"] is True, result
    assert calls and calls[0]["input"] == {"query": "hello"}
