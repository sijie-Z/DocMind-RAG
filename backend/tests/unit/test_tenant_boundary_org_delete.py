"""A2 ⑤：组织删除的级联检查（禁止裸删 → MySQL 1451）。

- 组织（含子组织）下存在文档 / 会话 / 任务等工作数据时，删除返回 409 并提示转移；
- 干净组织可正常删除，引用它的成员用户被安全摘除（organization_id → NULL），
  不触发外键 1451；
- 批量删除不得把 409 吞成 "删除失败" 的 200。

真 SQLite（``Base.metadata.create_all``），不依赖外部服务。
"""

from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.database import get_db
from app.core.security import get_current_user
from app.exceptions import ConflictError
from app.models import Base
from app.models.agent_task import AgentTask
from app.models.answer_quality_eval import AnswerQualityEvalRun
from app.models.chat import ChatSession
from app.models.document import Document, DocumentType
from app.models.eval_rubric import EvalRubric, EvalRubricRun, EvalRubricVersion
from app.models.multi_agent import AgentSubagentRun, AgentTeamTemplate
from app.models.organization import Organization
from app.models.retrieval_eval import RetrievalEvalCase, RetrievalEvalRun
from app.models.review import ReviewCase, ReviewExport, ReviewRuleSet
from app.models.user import User
from app.services.organization_service import organization_service


async def _setup():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        s.add_all(
            [
                Organization(id=10, name="BusyOrg", owner_id=20),
                Organization(id=11, name="EmptyOrg", owner_id=20),
                Organization(id=12, name="ChildOrg", owner_id=20, parent_id=10, level=2),
                User(
                    id=20,
                    username="owner",
                    email="o@example.com",
                    hashed_password="x",
                    role="admin",
                    organization_id=10,
                    is_active=True,
                ),
            ]
        )
        await s.commit()
    return engine, factory


def _doc(doc_id: str, org_id: int) -> Document:
    return Document(
        id=doc_id,
        filename=f"{doc_id}.txt",
        file_path=f"/tmp/{doc_id}.txt",
        file_size=1,
        file_type=DocumentType.TXT,
        organization_id=org_id,
        uploaded_by=20,
    )


def _superuser() -> SimpleNamespace:
    return SimpleNamespace(
        id=999,
        username="root",
        organization_id=None,
        role="admin",
        is_superuser=True,
        is_active=True,
    )


@pytest.mark.asyncio
async def test_delete_org_with_documents_returns_409_with_transfer_hint():
    engine, factory = await _setup()
    try:
        async with factory() as s:
            s.add(_doc("doc-1", 10))
            await s.commit()

        from app.main import app

        async def _override_db():
            async with factory() as session:
                yield session

        app.dependency_overrides[get_db] = _override_db
        app.dependency_overrides[get_current_user] = lambda: _superuser()
        try:
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                r = await ac.delete("/api/v1/organizations/10")
        finally:
            app.dependency_overrides.clear()

        assert r.status_code == 409, f"非空组织删除必须 409（不落到外键 1451）: {r.text[:400]}"
        assert "转移" in r.text, "409 文案必须提示先转移数据"
        async with factory() as s:
            assert await s.get(Organization, 10) is not None, "409 时组织不得被删除"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_org_with_child_org_documents_blocks():
    engine, factory = await _setup()
    try:
        async with factory() as s:
            s.add(_doc("doc-child", 12))  # 子组织里的文档同样阻断父组织删除
            await s.commit()
        async with factory() as s:
            with pytest.raises(ConflictError):
                await organization_service.delete_organization_thoroughly(s, 10)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_org_with_chat_sessions_blocks():
    engine, factory = await _setup()
    try:
        async with factory() as s:
            s.add(ChatSession(id="sess-1", user_id=20, organization_id=10, title="t"))
            await s.commit()
        async with factory() as s:
            with pytest.raises(ConflictError):
                await organization_service.delete_organization_thoroughly(s, 10)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_org_with_agent_tasks_blocks():
    engine, factory = await _setup()
    try:
        async with factory() as s:
            s.add(AgentTask(id="task-1", user_id=20, organization_id=10, query="q"))
            await s.commit()
        async with factory() as s:
            with pytest.raises(ConflictError):
                await organization_service.delete_organization_thoroughly(s, 10)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_org_with_review_cases_blocks():
    """核验案件属于组织挂载数据：必须先转移/清理，不允许裸删触发 1451。"""
    engine, factory = await _setup()
    try:
        async with factory() as s:
            s.add(
                ReviewCase(
                    id="case-1",
                    organization_id=10,
                    title="case",
                    policy_document_id="doc-p1",
                    base_document_id="doc-b1",
                    revised_document_id="doc-r1",
                    checklist_version="v1",
                    status="blocked",
                    created_by=20,
                    lock_version=1,
                )
            )
            await s.commit()
        async with factory() as s:
            with pytest.raises(ConflictError) as excinfo:
                await organization_service.delete_organization_thoroughly(s, 10)
        assert "核验案件 1 条" in str(excinfo.value)
        async with factory() as s:
            assert await s.get(Organization, 10) is not None, "409 时组织不得被删除"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_org_with_review_exports_blocks():
    """核验单导出也属于组织挂载数据：存在导出时组织删除必须 409。"""
    engine, factory = await _setup()
    try:
        async with factory() as s:
            s.add(
                ReviewCase(
                    id="case-export-1",
                    organization_id=10,
                    title="case",
                    policy_document_id="doc-p1",
                    base_document_id="doc-b1",
                    revised_document_id="doc-r1",
                    checklist_version="v1",
                    status="completed",
                    created_by=20,
                    lock_version=1,
                )
            )
            s.add(
                ReviewExport(
                    id="export-1",
                    case_id="case-export-1",
                    organization_id=10,
                    schema_version=1,
                    payload={"schema_version": 1},
                    payload_sha256="a" * 64,
                    item_count=4,
                    needs_human_count=0,
                    unidentified_count=0,
                    created_by=20,
                )
            )
            await s.commit()
        async with factory() as s:
            with pytest.raises(ConflictError) as excinfo:
                await organization_service.delete_organization_thoroughly(s, 10)
        assert "核验单导出 1 条" in str(excinfo.value)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_org_with_review_rule_sets_blocks():
    """规则快照也有组织外键：未纳入清理会触发 MySQL 1451，必须先转移。"""
    engine, factory = await _setup()
    try:
        async with factory() as s:
            s.add(
                ReviewRuleSet(
                    id="ruleset-1",
                    organization_id=10,
                    version="v1",
                    payload_json={"schema_version": 1, "organization_id": 10, "rules": []},
                    payload_sha256="b" * 64,
                )
            )
            await s.commit()
        async with factory() as s:
            with pytest.raises(ConflictError) as excinfo:
                await organization_service.delete_organization_thoroughly(s, 10)
        assert "规则快照 1 条" in str(excinfo.value)
        async with factory() as s:
            assert await s.get(Organization, 10) is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_org_with_retrieval_eval_cases_blocks():
    """P2 检索评测用例也有组织外键：未纳入清理会触发 MySQL 1451，必须先转移。

    变异点：从 organization_service._ATTACHED_DATA_MODELS 删除
    ("检索评测用例", RetrievalEvalCase) 后，本用例不再抛 ConflictError 而变红。
    """
    engine, factory = await _setup()
    try:
        async with factory() as s:
            s.add(
                RetrievalEvalCase(
                    id="eval-case-1",
                    organization_id=10,
                    name="saved eval",
                    query="q",
                    expected_document_ids=["doc-1"],
                    created_by=20,
                )
            )
            await s.commit()
        async with factory() as s:
            with pytest.raises(ConflictError) as excinfo:
                await organization_service.delete_organization_thoroughly(s, 10)
        assert "检索评测用例 1 条" in str(excinfo.value)
        async with factory() as s:
            assert await s.get(Organization, 10) is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_org_with_retrieval_eval_runs_blocks():
    """评测运行历史有组织外键：未纳入清理会触发 MySQL 1451，必须先转移。

    变异点：从 organization_service._ATTACHED_DATA_MODELS 删除
    ("检索评测运行", RetrievalEvalRun) 后，本用例不再抛 ConflictError 而变红。
    """
    engine, factory = await _setup()
    try:
        async with factory() as s:
            s.add(
                RetrievalEvalRun(
                    id="eval-run-1",
                    organization_id=10,
                    created_by=20,
                    top_k=5,
                    case_ids=["eval-case-1"],
                    case_scope="subset",
                    case_set_hash="a" * 64,
                    counts={"cases": 1, "evaluated": 1, "errors": 0},
                    metrics={"recall_at_k": 1.0},
                    error_case_ids=[],
                    results=[],
                )
            )
            await s.commit()
        async with factory() as s:
            with pytest.raises(ConflictError) as excinfo:
                await organization_service.delete_organization_thoroughly(s, 10)
        assert "检索评测运行 1 条" in str(excinfo.value)
        async with factory() as s:
            assert await s.get(Organization, 10) is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_org_with_answer_quality_eval_runs_blocks():
    """答案质量评测运行有组织外键：未纳入清理会触发 MySQL 1451，必须先转移。

    变异点：从 organization_service._ATTACHED_DATA_MODELS 删除
    ("答案质量评测运行", AnswerQualityEvalRun) 后，本用例不再抛 ConflictError 而变红。
    """
    engine, factory = await _setup()
    try:
        async with factory() as s:
            s.add(
                AnswerQualityEvalRun(
                    id="aq-run-1",
                    organization_id=10,
                    user_id=20,
                    dataset_hash="a" * 64,
                    judge_model="fake",
                    prompt_version="rag-eval-v1",
                    mode="fake",
                    status="completed",
                    case_count=1,
                    aggregate={"faithfulness": 1.0, "relevancy": 1.0, "context_precision": 1.0},
                    results=[],
                    created_by=20,
                )
            )
            await s.commit()
        async with factory() as s:
            with pytest.raises(ConflictError) as excinfo:
                await organization_service.delete_organization_thoroughly(s, 10)
        assert "答案质量评测运行 1 条" in str(excinfo.value)
        async with factory() as s:
            assert await s.get(Organization, 10) is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_org_with_eval_rubrics_blocks():
    """Rubric 评分表/版本/运行都有组织外键：未纳入清理会触发 MySQL 1451。

    变异点：从 organization_service._ATTACHED_DATA_MODELS 删除任一
    ("评分表", ...) / ("评分表版本", ...) / ("评分表评测运行", ...) → 本用例红。
    """
    engine, factory = await _setup()
    try:
        async with factory() as s:
            s.add(
                EvalRubric(
                    id="rubric-1",
                    organization_id=10,
                    name="rubric",
                    status="active",
                    latest_version=1,
                    created_by=20,
                    lock_version=1,
                )
            )
            s.add(
                EvalRubricVersion(
                    id="rubric-ver-1",
                    rubric_id="rubric-1",
                    organization_id=10,
                    version_no=1,
                    payload_json=[
                        {"key": "a", "question": "q", "weight": 1, "strictness": "neutral"}
                    ],
                    payload_sha256="a" * 64,
                    item_count=1,
                    source="manual",
                    created_by=20,
                )
            )
            await s.commit()
        async with factory() as s:
            with pytest.raises(ConflictError) as excinfo:
                await organization_service.delete_organization_thoroughly(s, 10)
        message = str(excinfo.value)
        assert "评分表 1 条" in message
        assert "评分表版本 1 条" in message
        async with factory() as s:
            assert await s.get(Organization, 10) is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_org_with_eval_rubric_runs_blocks():
    """Rubric 运行同样是组织资产：未纳入清理会触发 MySQL 1451。"""
    engine, factory = await _setup()
    try:
        async with factory() as s:
            s.add(
                EvalRubric(
                    id="rubric-2",
                    organization_id=10,
                    name="rubric2",
                    status="active",
                    latest_version=1,
                    created_by=20,
                    lock_version=1,
                )
            )
            s.add(
                EvalRubricRun(
                    id="rubric-run-1",
                    organization_id=10,
                    rubric_id="rubric-2",
                    rubric_version_no=1,
                    dataset_hash="b" * 64,
                    mode="fake",
                    status="completed",
                    aggregate=None,
                    results=None,
                    case_count=1,
                    judge_model="fake",
                    created_by=20,
                )
            )
            await s.commit()
        async with factory() as s:
            with pytest.raises(ConflictError) as excinfo:
                await organization_service.delete_organization_thoroughly(s, 10)
        assert "评分表评测运行 1 条" in str(excinfo.value)
        async with factory() as s:
            assert await s.get(Organization, 10) is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_org_with_subagent_runs_blocks():
    """批次七十四评审 F5：agent_subagent_runs 有组织外键，裸删会在 MySQL 1451。"""
    engine, factory = await _setup()
    try:
        async with factory() as s:
            s.add(
                AgentSubagentRun(
                    organization_id=10,
                    parent_run_id="run-1",
                    child_task_id="a",
                    child_run_id="child-a",
                    task="work",
                    status="completed",
                    context_mode="isolated",
                    depth=1,
                    created_at=datetime.utcnow(),
                    updated_at=datetime.utcnow(),
                )
            )
            await s.commit()
        async with factory() as s:
            with pytest.raises(ConflictError) as exc_info:
                await organization_service.delete_organization_thoroughly(s, 10)
        assert "子任务运行" in str(exc_info.value)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_org_with_team_templates_blocks():
    """批次七十四评审 F5：agent_team_templates 有组织外键，裸删会在 MySQL 1451。"""
    engine, factory = await _setup()
    try:
        async with factory() as s:
            s.add(
                AgentTeamTemplate(
                    organization_id=10,
                    name="tpl",
                    roles_json=[],
                    created_by=20,
                    created_at=datetime.utcnow(),
                    updated_at=datetime.utcnow(),
                )
            )
            await s.commit()
        async with factory() as s:
            with pytest.raises(ConflictError) as exc_info:
                await organization_service.delete_organization_thoroughly(s, 10)
        assert "团队模板" in str(exc_info.value)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_clean_org_deletes_and_detaches_members():
    engine, factory = await _setup()
    try:
        # 让用户成为空组织 11 的成员（users.organization_id 指向 11）
        async with factory() as s:
            user = await s.get(User, 20)
            user.organization_id = 11
            await s.commit()

        async with factory() as s:
            ok = await organization_service.delete_organization_thoroughly(s, 11)
            await s.commit()
            assert ok is True
            assert await s.get(Organization, 11) is None
            user = await s.get(User, 20)
            assert user.organization_id is None, "删除组织后成员用户必须被摘除，而不是留下悬空外键"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_batch_delete_propagates_conflict_instead_of_swallowing():
    engine, factory = await _setup()
    try:
        async with factory() as s:
            s.add(_doc("doc-batch", 10))
            await s.commit()
        async with factory() as s:
            with pytest.raises(ConflictError):
                await organization_service.batch_delete_organizations(s, [10])
            assert await s.get(Organization, 10) is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_org_on_migration_shaped_fk_with_roles(tmp_path, monkeypatch):
    """A2 评审 M-1：迁移 005 的角色关联外键没有 ON DELETE CASCADE。

    用与 alembic 迁移同形的 schema（无 CASCADE）+ PRAGMA foreign_keys=ON 复刻
    生产库形状，证明删除路径**显式清理**角色关联后不会触发 1451。
    """
    import sqlite3

    db_path = tmp_path / "migshape.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript("""
            CREATE TABLE organizations (
                id INTEGER PRIMARY KEY, name TEXT, parent_id INTEGER,
                owner_id INTEGER
            );
            CREATE TABLE users (
                id INTEGER PRIMARY KEY, organization_id INTEGER REFERENCES organizations(id),
                updated_at DATETIME
            );
            CREATE TABLE roles (id INTEGER PRIMARY KEY);
            CREATE TABLE user_organization (
                user_id INTEGER,
                organization_id INTEGER REFERENCES organizations(id),
                PRIMARY KEY (user_id, organization_id)
            );
            CREATE TABLE user_organization_role_association (
                user_id INTEGER,
                organization_id INTEGER REFERENCES organizations(id),
                role_id INTEGER REFERENCES roles(id),
                PRIMARY KEY (user_id, organization_id, role_id)
            );
            INSERT INTO organizations (id, name, parent_id, owner_id) VALUES (30, 'O', NULL, 40);
            INSERT INTO users (id, organization_id) VALUES (40, 30);
            INSERT INTO roles (id) VALUES (1);
            INSERT INTO user_organization (user_id, organization_id) VALUES (40, 30);
            INSERT INTO user_organization_role_association (user_id, organization_id, role_id)
                VALUES (40, 30, 1);
        """)
        conn.commit()
    finally:
        conn.close()

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    eng = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    factory = async_sessionmaker(eng, expire_on_commit=False)
    # 本用例只校验外键清理路径；工作数据表不在最小 schema 内。
    monkeypatch.setattr(organization_service, "_ATTACHED_DATA_MODELS", ())
    try:
        async with factory() as s:
            await s.execute(text("PRAGMA foreign_keys=ON"))
            assert await organization_service.delete_organization_thoroughly(s, 30) is True
            await s.commit()
    finally:
        await eng.dispose()

    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM organizations WHERE id = 30").fetchone()[0] == 0
        assert (
            conn.execute("SELECT COUNT(*) FROM user_organization_role_association").fetchone()[0]
            == 0
        )
        assert conn.execute("SELECT organization_id FROM users WHERE id = 40").fetchone()[0] is None
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_delete_org_cleans_derived_graph_rows_under_fk_enforcement(tmp_path, monkeypatch):
    """Phase 0 回归：graph_entities / graph_entity_mentions / graph_relations 外键无 CASCADE。

    当组织下曾建过知识图谱衍生表行、文档已清空后删除组织时，必须按外键顺序显式清理
    graph_relations → graph_entity_mentions → graph_entities，避免 MySQL 1451 崩溃。

    变异点：删除 organization_service.delete_organization_thoroughly 中的 graph_* 清理 → 本用例红。
    """
    import sqlite3

    db_path = tmp_path / "org_graph_fk.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript("""
            CREATE TABLE organizations (
                id INTEGER PRIMARY KEY, name TEXT, parent_id INTEGER, owner_id INTEGER
            );
            CREATE TABLE users (
                id INTEGER PRIMARY KEY, organization_id INTEGER REFERENCES organizations(id),
                updated_at DATETIME
            );
            CREATE TABLE roles (id INTEGER PRIMARY KEY);
            CREATE TABLE user_organization (
                user_id INTEGER,
                organization_id INTEGER REFERENCES organizations(id),
                PRIMARY KEY (user_id, organization_id)
            );
            CREATE TABLE user_organization_role_association (
                user_id INTEGER,
                organization_id INTEGER REFERENCES organizations(id),
                role_id INTEGER REFERENCES roles(id),
                PRIMARY KEY (user_id, organization_id, role_id)
            );
            CREATE TABLE graph_entities (
                id INTEGER PRIMARY KEY,
                organization_id INTEGER NOT NULL REFERENCES organizations(id),
                canonical_name TEXT NOT NULL,
                normalized_name TEXT NOT NULL,
                entity_type TEXT NOT NULL
            );
            CREATE TABLE graph_entity_mentions (
                id INTEGER PRIMARY KEY,
                organization_id INTEGER NOT NULL REFERENCES organizations(id),
                entity_id INTEGER NOT NULL REFERENCES graph_entities(id) ON DELETE CASCADE,
                document_id TEXT NOT NULL,
                chunk_id TEXT NOT NULL,
                quote TEXT NOT NULL
            );
            CREATE TABLE graph_relations (
                id INTEGER PRIMARY KEY,
                organization_id INTEGER NOT NULL REFERENCES organizations(id),
                source_entity_id INTEGER NOT NULL REFERENCES graph_entities(id) ON DELETE CASCADE,
                target_entity_id INTEGER NOT NULL REFERENCES graph_entities(id) ON DELETE CASCADE,
                relation_type TEXT NOT NULL,
                evidence_mention_id INTEGER REFERENCES graph_entity_mentions(id) ON DELETE SET NULL
            );
            INSERT INTO organizations (id, name, parent_id, owner_id) VALUES (31, 'GraphOrg', NULL, 41);
            INSERT INTO users (id, organization_id) VALUES (41, 31);
            INSERT INTO graph_entities VALUES (1, 31, '甲方', '甲方', 'organization');
            INSERT INTO graph_entities VALUES (2, 31, '乙方', '乙方', 'organization');
            INSERT INTO graph_entity_mentions VALUES (10, 31, 1, 'old-doc', 'chunk-1', '甲方证据');
            INSERT INTO graph_relations VALUES (100, 31, 1, 2, 'signs_with', 10);
        """)
        conn.commit()
    finally:
        conn.close()

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    eng = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    factory = async_sessionmaker(eng, expire_on_commit=False)
    monkeypatch.setattr(organization_service, "_ATTACHED_DATA_MODELS", ())
    try:
        async with factory() as s:
            await s.execute(text("PRAGMA foreign_keys=ON"))
            assert await organization_service.delete_organization_thoroughly(s, 31) is True
            await s.commit()
    finally:
        await eng.dispose()

    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM organizations WHERE id = 31").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM graph_entities").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM graph_entity_mentions").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM graph_relations").fetchone()[0] == 0
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_delete_document_cleans_graph_mentions_and_orphan_entities(tmp_path, monkeypatch):
    """Phase 0 回归：彻底删除文档时必须清理该文档的 graph_entity_mentions 及孤儿实体。

    变异点：删除 knowledge_service.delete_knowledge_thoroughly 中的图谱清理 → 本用例红。
    """
    from unittest.mock import AsyncMock

    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import app.models  # noqa: F401
    from app.core.database import Base
    from app.models.document import Document, DocumentStatus, DocumentType
    from app.models.graph import GraphEntity, GraphEntityMention, GraphRelation
    from app.services import knowledge_service as ks_mod

    eng = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'doc_graph.db').as_posix()}")
    factory = async_sessionmaker(eng, expire_on_commit=False)
    try:
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with factory() as s:
            s.add(Organization(id=77, name="DocGraphOrg", owner_id=1))
            await s.flush()
            ent_orphan = GraphEntity(
                organization_id=77,
                canonical_name="仅删文档实体",
                normalized_name="仅删文档实体",
                entity_type="concept",
            )
            ent_shared = GraphEntity(
                organization_id=77,
                canonical_name="共享实体",
                normalized_name="共享实体",
                entity_type="concept",
            )
            s.add_all(
                [
                    Document(
                        id="doc-del",
                        filename="del.txt",
                        file_path="org/77/del.txt",
                        file_type=DocumentType.TXT,
                        file_size=10,
                        organization_id=77,
                        uploaded_by=1,
                        status=DocumentStatus.INDEXED,
                    ),
                    Document(
                        id="doc-keep",
                        filename="keep.txt",
                        file_path="org/77/keep.txt",
                        file_type=DocumentType.TXT,
                        file_size=10,
                        organization_id=77,
                        uploaded_by=1,
                        status=DocumentStatus.INDEXED,
                    ),
                    ent_orphan,
                    ent_shared,
                ]
            )
            await s.flush()
            m_del_1 = GraphEntityMention(
                organization_id=77,
                entity_id=ent_orphan.id,
                document_id="doc-del",
                chunk_id="c-1",
                quote="证据1",
            )
            m_del_2 = GraphEntityMention(
                organization_id=77,
                entity_id=ent_shared.id,
                document_id="doc-del",
                chunk_id="c-1",
                quote="证据2",
            )
            m_keep_1 = GraphEntityMention(
                organization_id=77,
                entity_id=ent_shared.id,
                document_id="doc-keep",
                chunk_id="c-2",
                quote="保留证据",
            )
            s.add_all([m_del_1, m_del_2, m_keep_1])
            await s.flush()
            s.add(
                GraphRelation(
                    organization_id=77,
                    source_entity_id=ent_orphan.id,
                    target_entity_id=ent_shared.id,
                    relation_type="relates_to",
                    evidence_mention_id=m_del_1.id,
                )
            )
            await s.commit()
            keep_mention_id = m_keep_1.id
            shared_entity_id = ent_shared.id

        svc = ks_mod.KnowledgeService()
        monkeypatch.setattr(ks_mod, "AsyncSessionLocal", factory)
        monkeypatch.setattr(svc, "delete_es_by_document_id", AsyncMock(return_value=True))
        monkeypatch.setattr(svc.file_upload_service, "delete_file", AsyncMock(return_value=True))
        monkeypatch.setattr("app.rag.cache.clear_all_for_org", AsyncMock(return_value=None))

        outcome = await svc.delete_knowledge_thoroughly("doc-del", organization_id=77)
        assert outcome.success is True

        async with factory() as s:
            remaining_mentions = (
                (
                    await s.execute(
                        select(GraphEntityMention).where(GraphEntityMention.organization_id == 77)
                    )
                )
                .scalars()
                .all()
            )
            remaining_entities = (
                (await s.execute(select(GraphEntity).where(GraphEntity.organization_id == 77)))
                .scalars()
                .all()
            )
            remaining_relations = (
                (await s.execute(select(GraphRelation).where(GraphRelation.organization_id == 77)))
                .scalars()
                .all()
            )

        assert [m.id for m in remaining_mentions] == [keep_mention_id]
        assert [e.id for e in remaining_entities] == [shared_entity_id]
        assert remaining_relations == []
    finally:
        await eng.dispose()
