"""批次六十七 P0 性能护栏：User / Organization 关联关系禁止隐式加载。

背景（final_performance_audit.md）：``User.documents`` / ``chat_sessions`` /
``organization`` 与 ``Organization.documents`` / ``chat_sessions`` / ``members``
曾是 ``lazy="selectin"``，每次加载任一实体都会顺带全量 SELECT，20k 文档组织
``/auth/me`` 实测 4.2s。本文件钉住两件事：

1. 模型 lazy 策略保持 ``raise``（回归到 selectin/joined 会立刻 RED）；
2. 加载 User / Organization 实体时绝不发出 documents / chat_sessions /
   user_organization / role 关联表的查询（即使该组织有大量文档）。
"""

from __future__ import annotations

import pytest
from sqlalchemy import event, inspect, select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.database import Base
from app.models.document import Document, DocumentStatus, DocumentType
from app.models.organization import Organization
from app.models.user import User

_RAISE_USER_RELS = (
    "organization",
    "documents",
    "chat_sessions",
    "organizations",
    "roles_in_organizations",
)
_RAISE_ORG_RELS = ("members", "documents", "chat_sessions", "user_organization_roles")


def test_user_relationships_do_not_implicitly_load():
    mapper = inspect(User)
    for name in _RAISE_USER_RELS:
        assert mapper.relationships[name].lazy == "raise", (
            f"User.{name} 必须 lazy='raise'（禁止隐式加载）；当前为 "
            f"{mapper.relationships[name].lazy!r}"
        )


def test_organization_relationships_do_not_implicitly_load():
    mapper = inspect(Organization)
    for name in _RAISE_ORG_RELS:
        assert mapper.relationships[name].lazy == "raise", (
            f"Organization.{name} 必须 lazy='raise'（禁止隐式加载）；当前为 "
            f"{mapper.relationships[name].lazy!r}"
        )


@pytest.fixture
async def db():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(
            Organization(id=1, name="org-a", owner_id=1),
        )
        session.add(
            User(
                id=1,
                username="u1",
                email="u1@example.com",
                hashed_password="x",
                organization_id=1,
                is_active=True,
            )
        )
        # 组织内大量文档：旧 selectin 策略会给每次 User 加载都补一条
        # "SELECT ... FROM documents WHERE organization_id IN (...)"。
        session.add_all(
            [
                Document(
                    id=f"doc-{index:05d}",
                    filename=f"f{index}.txt",
                    file_path=f"/tmp/f{index}.txt",
                    file_size=10,
                    file_type=DocumentType.TXT,
                    status=DocumentStatus.PARSED,
                    organization_id=1,
                    uploaded_by=1,
                )
                for index in range(500)
            ]
        )
        await session.commit()
        session.info["sync_engine"] = engine.sync_engine
        yield session
    await engine.dispose()


def _capture_statements(sync_engine):
    statements: list[str] = []

    def _before(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        statements.append(statement)

    event.listen(sync_engine, "before_cursor_execute", _before)
    return statements, lambda: event.remove(sync_engine, "before_cursor_execute", _before)


async def test_loading_user_executes_no_relationship_selects(db):
    statements, detach = _capture_statements(db.info["sync_engine"])
    try:
        user = (await db.execute(select(User).where(User.id == 1))).scalar_one()
        assert user.username == "u1"
    finally:
        detach()

    sql = "\n".join(statements).lower()
    assert "from documents" not in sql, f"加载 User 时不得查询 documents：\n{sql}"
    assert "from chat_sessions" not in sql, f"加载 User 时不得查询 chat_sessions：\n{sql}"
    assert "from user_organization" not in sql, f"加载 User 时不得查询成员关系：\n{sql}"
    assert "from user_organization_role_association" not in sql, (
        f"加载 User 时不得查询角色关系：\n{sql}"
    )

    # 未显式加载的集合访问必须显式失败，而不是静默触发 IO。
    with pytest.raises(InvalidRequestError):
        _ = user.documents
    with pytest.raises(InvalidRequestError):
        _ = user.organization


async def test_loading_organization_executes_no_relationship_selects(db):
    statements, detach = _capture_statements(db.info["sync_engine"])
    try:
        org = (await db.execute(select(Organization).where(Organization.id == 1))).scalar_one()
        assert org.name == "org-a"
    finally:
        detach()

    sql = "\n".join(statements).lower()
    assert "from documents" not in sql, f"加载 Organization 时不得查询 documents：\n{sql}"
    assert "from chat_sessions" not in sql, f"加载 Organization 时不得查询 chat_sessions：\n{sql}"
    assert "from user_organization" not in sql, f"加载 Organization 时不得查询成员关系：\n{sql}"

    with pytest.raises(InvalidRequestError):
        _ = org.members
    with pytest.raises(InvalidRequestError):
        _ = org.documents
