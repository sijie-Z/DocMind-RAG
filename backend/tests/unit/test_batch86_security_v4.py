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
from app.models.rbac import Permission, Role, user_organization_role_association
from app.models.user import User
from app.models.workflow import Workflow, WorkflowExecution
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
        session.add_all(
            [
                Permission(name="document:read", description="doc read"),
                Permission(name="user:manage_roles", description="manage roles"),
            ]
        )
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
    assert exc.value.limit_type == "ooxml_max_entries"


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


# ── V4-H4（复审）：Zip64 locator/record 覆盖非哨兵 EOCD ─────────────────


def _zip64_record(entries: int, cd_size: int, cd_offset: int = 0) -> bytes:
    return struct.pack(
        "<4sQ2H2I4Q",
        b"PK\x06\x06",
        44,
        45,
        45,
        0,
        0,
        entries,
        entries,
        cd_size,
        cd_offset,
    )


def _zip64_locator(reloff: int) -> bytes:
    return struct.pack("<4sIQI", b"PK\x06\x07", 0, reloff, 1)


def test_zip_preflight_rejects_non_sentinel_eocd_overridden_by_zip64(tmp_path):
    """EOCD entries=1/cd_size=46 不足以放行：固定位置 Zip64 record 可推翻它。"""
    record_count = 50_000
    cd_bytes = (b"PK\x01\x02" + b"\x00" * 42) * record_count  # 2.3MB / 50k 记录
    record_pos = len(cd_bytes)
    z64_record = _zip64_record(record_count, len(cd_bytes))
    locator = _zip64_locator(record_pos)
    eocd = _eocd(entries=1, cd_size=46, cd_offset=0)
    path = tmp_path / "zip64-override.docx"
    path.write_bytes(cd_bytes + z64_record + locator + eocd)

    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_zip_entry_count(str(path))
    assert exc.value.limit_type == "ooxml_max_entries"
    with pytest.raises(DocumentResourceLimitError):
        _preflight_ooxml_zip(str(path))


def test_zip_preflight_rejects_eocd_zip64_mismatch(tmp_path):
    cd_bytes = b"\x00" * 100
    z64_record = _zip64_record(entries=2, cd_size=100)
    locator = _zip64_locator(len(cd_bytes))
    eocd = _eocd(entries=1, cd_size=46)
    path = tmp_path / "zip64-mismatch.docx"
    path.write_bytes(cd_bytes + z64_record + locator + eocd)

    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_zip_entry_count(str(path))
    assert exc.value.limit_type == "ooxml_max_entries"


def _cd_record(filename_len: int = 0, extra_len: int = 0) -> bytes:
    return struct.pack(
        "<4s4B4HL2L5H2L",
        b"PK\x01\x02",
        20,
        0,
        20,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        filename_len,
        extra_len,
        0,
        0,
        0,
        0,
        0,
    )


def _build_eocd_mismatch_polyglot(path, m: int = 50_000, trailing: int = 10) -> None:
    """CPython 选择最后一个签名 EOCD（fake），旧预检却回溯到文件名内的真 EOCD。"""
    name_len = 500
    cd = _cd_record() * (m - 1) + _cd_record(filename_len=name_len) + b"\x00" * name_len
    L = len(cd)
    record = _zip64_record(m, L)
    locator = _zip64_locator(L)
    fake_eocd = _eocd(entries=1, cd_size=46, cd_offset=0, comment_len=0)
    Q = L + len(record) + len(locator)
    size = Q + len(fake_eocd) + trailing
    last_rec_start = L - (46 + name_len)
    P = last_rec_start + 46 + 160
    comment_len = size - (P + 22)
    real_eocd = _eocd(entries=1, cd_size=46, cd_offset=0, comment_len=comment_len)
    buf = bytearray(size)
    buf[0:L] = cd
    buf[P : P + 22] = real_eocd
    buf[L : L + len(record)] = record
    buf[L + len(record) : L + len(record) + len(locator)] = locator
    buf[Q : Q + len(fake_eocd)] = fake_eocd
    path.write_bytes(buf)


def test_zip_preflight_rejects_eocd_last_signature_polyglot_before_zipfile(tmp_path, monkeypatch):
    """复审探针：2.3MB polyglot（隐藏真 EOCD + fake EOCD + Zip64 50k 条目）。"""
    path = tmp_path / "eocd-mismatch-polyglot.docx"
    _build_eocd_mismatch_polyglot(path, m=50_000, trailing=10)

    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_zip_entry_count(str(path))
    assert exc.value.limit_type == "ooxml_max_entries"

    zipfile_called: list[int] = []
    original = zipfile.ZipFile

    def _guard(*_args, **_kwargs):
        zipfile_called.append(1)
        raise AssertionError("ZipFile must not be constructed before preflight passes")

    monkeypatch.setattr(zipfile, "ZipFile", _guard)
    try:
        with pytest.raises(DocumentResourceLimitError):
            _preflight_ooxml_zip(str(path))
    finally:
        monkeypatch.setattr(zipfile, "ZipFile", original)
    assert zipfile_called == []


def test_zip_preflight_accepts_valid_zip64_trailer(tmp_path):
    """真实 zip 基础上补齐 Zip64 record/locator（标准 reloff）仍应通过。"""
    path = tmp_path / "valid-zip64.docx"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<w:document/>")
    data = path.read_bytes()
    eocd_pos = data.rfind(b"PK\x05\x06")
    assert eocd_pos >= 0 and len(data) - eocd_pos == 22
    entries = int.from_bytes(data[eocd_pos + 10 : eocd_pos + 12], "little")
    cd_size = int.from_bytes(data[eocd_pos + 12 : eocd_pos + 16], "little")
    cd_offset = int.from_bytes(data[eocd_pos + 16 : eocd_pos + 20], "little")
    record = _zip64_record(entries, cd_size, cd_offset)
    locator = _zip64_locator(eocd_pos)
    path.write_bytes(data[:eocd_pos] + record + locator + data[eocd_pos:])

    _preflight_zip_entry_count(str(path))
    _preflight_ooxml_zip(str(path))
    with zipfile.ZipFile(path) as zf:
        assert sorted(zf.namelist()) == ["[Content_Types].xml", "word/document.xml"]


def _write_zip64_preflight_case(
    path,
    *,
    eocd_entries: int = 1,
    eocd_cd_size: int = 46,
    eocd_cd_offset: int = 0,
    z64_entries: int = 1,
    z64_cd_size: int = 46,
    z64_cd_offset: int = 0,
    locator_reloff: int | None = None,
    locator_diskno: int = 0,
    locator_disks: int = 1,
    corrupt_record_sig: bool = False,
) -> None:
    cd_bytes = b"\x00" * 46
    record_pos = len(cd_bytes)
    record = _zip64_record(z64_entries, z64_cd_size, z64_cd_offset)
    if corrupt_record_sig:
        record = b"BAD!" + record[4:]
    locator = struct.pack(
        "<4sIQI",
        b"PK\x06\x07",
        locator_diskno,
        record_pos if locator_reloff is None else locator_reloff,
        locator_disks,
    )
    eocd = _eocd(entries=eocd_entries, cd_size=eocd_cd_size, cd_offset=eocd_cd_offset)
    path.write_bytes(cd_bytes + record + locator + eocd)


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"locator_reloff": 9}, id="locator_record_offset_mismatch"),
        pytest.param({"locator_disks": 2}, id="multi_disk_locator"),
        pytest.param({"locator_diskno": 1}, id="non_zero_disk_number"),
        pytest.param({"corrupt_record_sig": True}, id="corrupt_record_signature"),
        pytest.param(
            {"eocd_cd_size": 92, "z64_entries": 2, "z64_cd_size": 92},
            id="eocd_zip64_entries_mismatch",
        ),
        pytest.param({"z64_cd_size": 92}, id="eocd_zip64_cd_size_mismatch"),
        pytest.param({"z64_cd_offset": 10}, id="eocd_zip64_cd_offset_mismatch"),
    ],
)
def test_zip_preflight_zip64_individual_guards(tmp_path, kwargs):
    path = tmp_path / f"zip64-guard-{next(iter(kwargs))}.docx"
    _write_zip64_preflight_case(path, **kwargs)
    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_zip_entry_count(str(path))
    assert exc.value.limit_type == "ooxml_max_entries"


# ── V4-H1（复审）：混合祖先+后代批次父链 provenance + 会话 scope ──────────


@pytest.mark.asyncio
async def test_parent_provenance_resolves_mixed_child_and_grandchild_batch():
    from app.api.v1.endpoints.workflow import _trigger_execution_creators

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as db:
            db.add(
                Workflow(
                    id=1,
                    name="wf",
                    flow_data={"nodes": [], "edges": []},
                    is_active=True,
                    organization_id=1,
                    created_by=10,
                )
            )
            await db.flush()
            db.add_all(
                [
                    WorkflowExecution(
                        id=100,
                        workflow_id=1,
                        organization_id=1,
                        executed_by=10,
                        status="completed",
                        input_data={"input": "t", "_workflow_trigger_creator": 11},
                    ),
                    WorkflowExecution(
                        id=101,
                        workflow_id=1,
                        organization_id=1,
                        executed_by=10,
                        status="completed",
                        input_data={},
                        parent_execution_id=100,
                    ),
                    WorkflowExecution(
                        id=102,
                        workflow_id=1,
                        organization_id=1,
                        executed_by=10,
                        status="completed",
                        input_data={},
                        parent_execution_id=101,
                    ),
                ]
            )
            await db.commit()
            child = await db.get(WorkflowExecution, 101)
            grandchild = await db.get(WorkflowExecution, 102)
            # 同批混入祖先(101)与后代(102)：全局 seen 会把 100 提前标记，
            # 导致 102 的回溯在 101->100 处被截断（漏掉创建者 11）。
            creators = await _trigger_execution_creators(db, [grandchild, child])
            assert creators.get(101) == 11
            assert creators.get(102) == 11
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_session_scope_bound_superuser_confined_to_bound_org():
    from app.services.session_service import (
        resolve_session_access_scope,
        resolve_session_scope,
    )

    bound_superuser = _bound(12, 1, superuser=True)
    assert await resolve_session_scope(bound_superuser, None) == 1
    bound_scope = await resolve_session_access_scope(bound_superuser, None)
    assert bound_scope.bypass_org is False
    assert bound_scope.org_id == 1

    unbound_superuser = SimpleNamespace(id=12, is_superuser=True, organization_id=1)
    assert await resolve_session_scope(unbound_superuser, None) is None
    unbound_scope = await resolve_session_access_scope(unbound_superuser, None)
    assert unbound_scope.bypass_org is True


@pytest.mark.asyncio
async def test_agent_chat_history_bypass_org_false_for_bound_superuser(monkeypatch):
    from app.api.v1.endpoints import agent as agent_module

    captured: dict = {}

    async def fake_load(session_id, user_id, scope):
        captured["scope"] = scope
        return []

    monkeypatch.setattr(agent_module, "_load_session_messages", fake_load)
    body = SimpleNamespace(session_id="sess-x", history=None)

    await agent_module._resolve_chat_history(body, _bound(12, 1, superuser=True), 1)
    assert captured["scope"].bypass_org is False
    assert captured["scope"].org_id == 1

    unbound_superuser = SimpleNamespace(id=12, is_superuser=True, organization_id=1)
    await agent_module._resolve_chat_history(body, unbound_superuser, 1)
    assert captured["scope"].bypass_org is True


def test_resume_save_bypass_org_requires_unbound_current_user():
    """V4-H3：绑定超管 Key 审批平台超管任务也不得获得 bypass_org=True。"""
    from app.api.v1.endpoints import agent as agent_module

    bound_key = _bound(12, 1, superuser=True)
    unbound_superuser = SimpleNamespace(id=12, is_superuser=True, organization_id=1)
    db_loaded_superuser = SimpleNamespace(id=13, is_superuser=True, organization_id=1)
    normal_user = SimpleNamespace(id=14, is_superuser=False, organization_id=1)

    assert agent_module._resume_save_bypass_org(bound_key, db_loaded_superuser) is False
    assert agent_module._resume_save_bypass_org(bound_key, bound_key) is False
    assert agent_module._resume_save_bypass_org(unbound_superuser, db_loaded_superuser) is True
    assert agent_module._resume_save_bypass_org(unbound_superuser, normal_user) is False
    # 其它落库/队列/审批/计划审批路径共用同一绑定旁路判定。
    assert agent_module._bound_org_bypass(bound_key) is False
    assert agent_module._bound_org_bypass(unbound_superuser) is True
    assert agent_module._bound_org_bypass(normal_user) is False


@pytest.mark.asyncio
async def test_knowledge_suggestions_and_stats_direct_bound_org_guard(monkeypatch):
    """直接调用端点函数（绕过 permission_required）也必须有绑定组织守卫。"""
    from app.api.v1.endpoints import knowledge as knowledge_api
    from app.exceptions import AuthorizationError
    from app.services.knowledge_service import knowledge_service
    from app.services.organization_settings_service import organization_settings_service

    bound_superuser = _bound(12, 1, superuser=True)

    async def _no_quota(*_args, **_kwargs):
        return None

    async def _fake_suggestions(**_kwargs):
        return []

    async def _fake_stats(_org_id):
        return {"total_documents": 0}

    monkeypatch.setattr(organization_settings_service, "ensure_monthly_quota", _no_quota)
    monkeypatch.setattr(knowledge_service, "get_search_suggestions", _fake_suggestions)
    monkeypatch.setattr(knowledge_service, "get_knowledge_stats", _fake_stats)

    with pytest.raises(AuthorizationError):
        await knowledge_api.get_search_suggestions(
            q="hello", organization_id=2, limit=5, current_user=bound_superuser, db=None
        )
    own_suggestions = await knowledge_api.get_search_suggestions(
        q="hello", organization_id=1, limit=5, current_user=bound_superuser, db=None
    )
    assert own_suggestions["success"] is True

    with pytest.raises(AuthorizationError):
        await knowledge_api.get_knowledge_stats(
            organization_id=2, current_user=bound_superuser, db=None
        )
    own_stats = await knowledge_api.get_knowledge_stats(
        organization_id=1, current_user=bound_superuser, db=None
    )
    assert own_stats["success"] is True


@pytest.mark.asyncio
async def test_bound_superuser_permission_set_confined_and_org_visibility_scoped(org_role_db):
    from app.services.organization_service import organization_service
    from app.services.permission_service import permission_service

    db = org_role_db
    bound_superuser = _bound(12, 1, superuser=True)
    unbound_superuser = SimpleNamespace(id=12, is_superuser=True, organization_id=1)

    # 绑定组织内保留显式超管权限集（superuser-in-bound-org 语义）。
    own_perms = await permission_service.get_user_permissions(db, bound_superuser, 1)
    assert own_perms == {"document:read", "user:manage_roles"}
    # 跨组织 fail-closed，不得返回全局权限集。
    assert await permission_service.get_user_permissions(db, bound_superuser, 2) == set()
    # 未绑定超管保持全局权限集。
    assert await permission_service.get_user_permissions(db, unbound_superuser, 2) == {
        "document:read",
        "user:manage_roles",
    }

    # 可见组织集合：绑定超管仅见绑定组织，绝不是全局 None 哨兵；即使其
    # primary org 与绑定组织不同，也不得把 primary/成员关系带进可见集合。
    bound_other_primary = SimpleNamespace(
        id=12,
        is_superuser=True,
        organization_id=2,
        api_key_id="key-12-1",
        token_organization_id=1,
    )
    assert await organization_service.resolve_visible_organization_ids(db, bound_superuser) == {1}
    assert await organization_service.resolve_visible_organization_ids(db, bound_other_primary) == {
        1
    }
    assert (
        await organization_service.resolve_visible_organization_ids(db, unbound_superuser) is None
    )


def test_review_redline_assert_scope_bound_superuser_confined():
    from app.exceptions import NotFoundError
    from app.services.review_redline_service import _assert_scope

    case_org_b = SimpleNamespace(id="rev-org-b", organization_id=2)
    bound_superuser = _bound(12, 1, superuser=True)
    unbound_superuser = SimpleNamespace(id=12, is_superuser=True, organization_id=1)

    with pytest.raises(NotFoundError):
        _assert_scope(case_org_b, bound_superuser)
    # 绑定组织内案件仍允许。
    _assert_scope(SimpleNamespace(id="rev-org-a", organization_id=1), bound_superuser)
    # 未绑定平台超管保持全局旁路。
    _assert_scope(case_org_b, unbound_superuser)


@pytest.mark.asyncio
async def test_bound_superuser_quota_bypass_only_within_bound_org(monkeypatch):
    from decimal import Decimal
    from unittest.mock import AsyncMock

    from app.exceptions import QuotaExceededError
    from app.services.organization_settings_service import (
        MonthlyUsage,
        QuotaSnapshot,
        organization_settings_service,
    )

    snapshot = QuotaSnapshot(
        expires_at=time.monotonic(),
        token_quota=10,
        cost_quota=None,
        usage=MonthlyUsage(tokens=11, cost_usd=Decimal("0")),
        policy=None,
    )
    audit = AsyncMock()
    monkeypatch.setattr(organization_settings_service, "_audit_quota_bypass", audit)

    bound_superuser = _bound(12, 1, superuser=True)
    with pytest.raises(QuotaExceededError):
        await organization_settings_service._evaluate_quota(
            snapshot, organization_id=2, user=bound_superuser
        )
    audit.assert_not_awaited()

    # 绑定组织内保留显式超管旁路（并审计）。
    await organization_settings_service._evaluate_quota(
        snapshot, organization_id=1, user=bound_superuser
    )
    audit.assert_awaited_once()

    # 未绑定平台超管保持全局旁路语义。
    audit.reset_mock()
    unbound_superuser = SimpleNamespace(id=12, is_superuser=True, organization_id=1)
    await organization_settings_service._evaluate_quota(
        snapshot, organization_id=2, user=unbound_superuser
    )
    audit.assert_awaited_once()


@pytest.mark.asyncio
async def test_bound_superuser_quota_bypass_cost_branch_only_within_bound_org(monkeypatch):
    from decimal import Decimal
    from unittest.mock import AsyncMock

    from app.exceptions import OrgCostQuotaExceededError
    from app.services.organization_settings_service import (
        MonthlyUsage,
        QuotaSnapshot,
        organization_settings_service,
    )

    snapshot = QuotaSnapshot(
        expires_at=time.monotonic(),
        token_quota=None,
        cost_quota=Decimal("10"),
        usage=MonthlyUsage(tokens=0, cost_usd=Decimal("11")),
        policy=None,
    )
    audit = AsyncMock()
    monkeypatch.setattr(organization_settings_service, "_audit_quota_bypass", audit)

    bound_superuser = _bound(12, 1, superuser=True)
    with pytest.raises(OrgCostQuotaExceededError):
        await organization_settings_service._evaluate_quota(
            snapshot, organization_id=2, user=bound_superuser
        )
    audit.assert_not_awaited()

    await organization_settings_service._evaluate_quota(
        snapshot, organization_id=1, user=bound_superuser
    )
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["action"] == "org_cost_quota_bypass"
    assert audit.await_args.kwargs["kind"] == "cost"

    audit.reset_mock()
    unbound_superuser = SimpleNamespace(id=12, is_superuser=True, organization_id=1)
    await organization_settings_service._evaluate_quota(
        snapshot, organization_id=2, user=unbound_superuser
    )
    audit.assert_awaited_once()


@pytest.mark.asyncio
async def test_organization_tree_bound_superuser_sees_only_bound_org(org_role_db):
    from app.services.organization_service import organization_service

    def _ids(nodes):
        found: set[int] = set()
        for entry in nodes:
            found.add(entry["id"])
            found.update(_ids(entry.get("children") or []))
        return found

    db = org_role_db
    bound_other_primary = SimpleNamespace(
        id=12,
        is_superuser=True,
        organization_id=2,
        api_key_id="key-12-1",
        token_organization_id=1,
    )
    tree = await organization_service.get_organization_tree(db, bound_other_primary)
    assert _ids(tree) == {1}
    assert all(node["name"] != "Org B" for node in tree)

    unbound_superuser = SimpleNamespace(id=12, is_superuser=True, organization_id=1)
    full_tree = await organization_service.get_organization_tree(db, unbound_superuser)
    assert _ids(full_tree) == {1, 2}
