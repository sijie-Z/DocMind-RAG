"""批次八十安全 v3：H02 绑定 key 跨组织、H03 引用核验租户/身份、H04 执行可见性、
H08 WS 令牌生命周期、H10 分块上传 RBAC。

变异点（任一修复被删 → 对应用例红）：
- bound-key 校验放回超管旁路之后 → H02 用例红；
- 引用核验去掉 organization_id/身份要求 → H03 跨租户/缺身份用例红；
- 执行详情恢复「工作流作者可见」→ H04 用例红；
- WS 握手去掉 password_changed_at / 会话校验 → H08 用例红；
- /files/upload-chunk 去掉 DOCUMENT_UPLOAD 依赖 → H10 用例红。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.api.v1.endpoints.im_gateway import _load_channel_for_admin
from app.api.v1.endpoints.organization_settings import _ensure_membership, _ensure_scim_admin
from app.api.v1.endpoints.organizations import _ensure_org_membership
from app.api.v1.endpoints.outbound_webhooks import _ensure_outbound_admin
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.security import get_current_user, is_org_admin, permission_required
from app.exceptions import AuthorizationError, NotFoundError
from app.main import app
from app.models.document import (
    Document,
    DocumentChunk,
    DocumentStatus,
    DocumentType,
    DocumentVisibility,
)
from app.models.rbac import PermissionType
from app.models.user import User
from app.models.user_audit import UserLoginSession
from app.models.workflow import Workflow, WorkflowExecution
from app.rag.citation_integrity import chunk_text_sha256, document_process_fingerprint
from app.rag.source_provenance import PARSER_ORIGINAL, STRICT
from app.services import identity_rate_limit
from app.services.auth_service import auth_service
from app.services.citation_verification_service import verify_retrieval_results

ORG_A = 1
ORG_B = 2
DOC_A = "doc-h03-a"
CHUNK_A = "chunk-h03-a"
DOC_B = "doc-h03-b"
CHUNK_B = "chunk-h03-b"
TEXT = "第十条 核验必须回读本条组织内的存储原文。"
CONTENT_SHA = "a" * 64


@pytest.fixture()
async def db_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory, engine
    finally:
        await engine.dispose()


def _bound_superuser(org_id: int = ORG_A) -> SimpleNamespace:
    return SimpleNamespace(
        id=10,
        is_superuser=True,
        organization_id=org_id,
        api_key_id="key-h02",
        token_organization_id=org_id,
        is_active=True,
    )


@pytest.mark.asyncio
async def test_bound_api_key_superuser_cannot_manage_other_org(monkeypatch):
    user = _bound_superuser(ORG_A)
    with pytest.raises(AuthorizationError):
        await _ensure_membership(None, user, ORG_B)
    with pytest.raises(AuthorizationError):
        _ensure_org_membership(user, ORG_B)
    assert await is_org_admin(None, user, ORG_B) is False
    assert await is_org_admin(None, user, ORG_A) is True

    request = SimpleNamespace(path_params={"org_id": str(ORG_B)}, method="GET", query_params={})
    checker = permission_required([PermissionType.VIEW_ORGANIZATION], "org_id")
    with pytest.raises(HTTPException) as exc_info:
        await checker(request=request, current_user=user, db=None)
    assert exc_info.value.status_code == 403

    monkeypatch.setattr(settings, "OUTBOUND_WEBHOOKS_ENABLED", True)

    class _FakeDb:
        async def get(self, _model, org_id):
            return SimpleNamespace(id=org_id)

    with pytest.raises(NotFoundError):
        await _ensure_outbound_admin(
            _FakeDb(), user, ORG_B, permission=PermissionType.UPDATE_ORGANIZATION
        )


@pytest.mark.asyncio
async def test_bound_key_superuser_cannot_manage_other_org_scim_or_im(monkeypatch):
    """H02 residual: SCIM token admin and IM channel admin must honor key org."""
    monkeypatch.setattr(settings, "SCIM_ENABLED", True)
    user = _bound_superuser(ORG_A)

    class _ScimDb:
        async def get(self, _model, org_id):
            return SimpleNamespace(id=org_id)

    with pytest.raises(NotFoundError):
        await _ensure_scim_admin(_ScimDb(), user, ORG_B)
    # 绑定组织本身仍可由平台超管 key 管理（不放宽也不误伤）。
    assert await _ensure_scim_admin(_ScimDb(), user, ORG_A) is None

    class _ImDb:
        async def get(self, _model, channel_id):
            return SimpleNamespace(id=channel_id, organization_id=ORG_B)

    with pytest.raises(NotFoundError):
        await _load_channel_for_admin(_ImDb(), user, "channel-b")

    class _ImDbOwn:
        async def get(self, _model, channel_id):
            return SimpleNamespace(id=channel_id, organization_id=ORG_A)

    channel = await _load_channel_for_admin(_ImDbOwn(), user, "channel-a")
    assert channel.organization_id == ORG_A


def _chunk(document_id: str, chunk_id: str, org_id: int):
    return (
        Document(
            id=document_id,
            filename=f"{document_id}.md",
            file_path=f"{document_id}.md",
            file_size=1,
            file_type=DocumentType.TXT,
            status=DocumentStatus.INDEXED,
            organization_id=org_id,
            uploaded_by=1,
            version_seq=1,
            content_sha256=CONTENT_SHA,
        ),
        DocumentChunk(
            id=chunk_id,
            document_id=document_id,
            document_version=1,
            chunk_sha256=chunk_text_sha256(TEXT),
            chunk_index=0,
            chunk_text=TEXT,
            original_text=TEXT,
            chunk_length=len(TEXT),
            start_pos=0,
            end_pos=len(TEXT),
        ),
    )


def _forged_result(document_id: str | None, chunk_id: str) -> dict:
    result = {
        "document_version": 1,
        "chunk_id": chunk_id,
        "chunk_sha256": chunk_text_sha256(TEXT),
        "document_process_fingerprint": document_process_fingerprint(1, CONTENT_SHA),
        "original_text": TEXT,
        "text_provenance": PARSER_ORIGINAL,
        "score": 0.9,
    }
    if document_id is not None:
        result["document_id"] = document_id
    return result


@pytest.mark.asyncio
async def test_citation_verification_is_tenant_scoped_and_requires_identity(db_factory):
    factory, _engine = db_factory
    async with factory() as session:
        doc_a, chunk_a = _chunk(DOC_A, CHUNK_A, ORG_A)
        doc_b, chunk_b = _chunk(DOC_B, CHUNK_B, ORG_B)
        session.add_all([doc_a, doc_b, chunk_a, chunk_b])
        await session.commit()

        # 跨租户：用 B 组织 chunk id 的伪造快照在 A 组织核验必须失败。
        cross_tenant = await verify_retrieval_results(
            [_forged_result(DOC_B, CHUNK_B)],
            query="核验",
            mode=STRICT,
            organization_id=ORG_A,
            db=session,
            surface="test_cross_tenant",
        )
        assert cross_tenant == [], "跨租户 chunk id 不得在其他组织核验通过"

        # 缺 document_id：不得用存储行补全身份后宣称 verified。
        missing_identity = await verify_retrieval_results(
            [_forged_result(None, CHUNK_A)],
            query="核验",
            mode=STRICT,
            organization_id=ORG_A,
            db=session,
            surface="test_missing_identity",
        )
        assert missing_identity == [], "缺 document_id 的引用必须拒绝而非升级"

        # 同组织完整身份仍可核验（防止修复把所有引用都拒绝）。
        verified = await verify_retrieval_results(
            [_forged_result(DOC_A, CHUNK_A)],
            query="核验",
            mode=STRICT,
            organization_id=ORG_A,
            db=session,
            surface="test_ok",
        )
        assert len(verified) == 1 and verified[0]["citation_verification"] == "verified"

        # 版本 / chunk hash / 指纹任一缺失都不得「用存储行补全」后 verified。
        for field in ("document_version", "chunk_sha256", "document_process_fingerprint"):
            incomplete = _forged_result(DOC_A, CHUNK_A)
            incomplete.pop(field)
            assert (
                await verify_retrieval_results(
                    [incomplete],
                    query="核验",
                    mode=STRICT,
                    organization_id=ORG_A,
                    db=session,
                    surface=f"test_missing_{field}",
                )
                == []
            ), f"缺 {field} 的引用必须拒绝"


@pytest.mark.asyncio
async def test_citation_verification_enforces_document_status_and_acl(db_factory):
    """非 INDEXED/停用/私有未授权文档不得作为可核验证据。"""
    factory, _engine = db_factory
    async with factory() as session:
        doc = Document(
            id="doc-acl",
            filename="acl.md",
            file_path="acl.md",
            file_size=1,
            file_type=DocumentType.TXT,
            status=DocumentStatus.INDEXED,
            organization_id=ORG_A,
            uploaded_by=2,
            visibility=DocumentVisibility.PRIVATE,
            version_seq=1,
            content_sha256=CONTENT_SHA,
        )
        chunk = DocumentChunk(
            id="chunk-acl",
            document_id="doc-acl",
            document_version=1,
            chunk_sha256=chunk_text_sha256(TEXT),
            chunk_index=0,
            chunk_text=TEXT,
            original_text=TEXT,
            chunk_length=len(TEXT),
        )
        session.add_all([doc, chunk])
        await session.commit()

        # 私有文档：非上传者且无 grant 的 viewer 不能核验。
        denied = await verify_retrieval_results(
            [_forged_result("doc-acl", "chunk-acl")],
            query="核验",
            mode=STRICT,
            organization_id=ORG_A,
            viewer_user_id=1,
            db=session,
            surface="test_private_denied",
        )
        assert denied == []
        # 上传者本人可以核验。
        owner = await verify_retrieval_results(
            [_forged_result("doc-acl", "chunk-acl")],
            query="核验",
            mode=STRICT,
            organization_id=ORG_A,
            viewer_user_id=2,
            db=session,
            surface="test_private_owner",
        )
        assert owner and owner[0]["citation_verification"] == "verified"

        # 停用文档立即失去证据资格。
        doc.is_enabled = False
        await session.commit()
        disabled = await verify_retrieval_results(
            [_forged_result("doc-acl", "chunk-acl")],
            query="核验",
            mode=STRICT,
            organization_id=ORG_A,
            viewer_user_id=2,
            db=session,
            surface="test_disabled",
        )
        assert disabled == []

        # 非 INDEXED 状态同样拒绝。
        doc.is_enabled = True
        doc.status = DocumentStatus.PENDING
        await session.commit()
        not_indexed = await verify_retrieval_results(
            [_forged_result("doc-acl", "chunk-acl")],
            query="核验",
            mode=STRICT,
            organization_id=ORG_A,
            viewer_user_id=2,
            db=session,
            surface="test_not_indexed",
        )
        assert not_indexed == []


@pytest.mark.asyncio
async def test_workflow_author_cannot_read_admin_execution_detail(db_factory):
    factory, _engine = db_factory
    async with factory() as session:
        session.add_all(
            [
                User(
                    id=1,
                    username="author",
                    email="author@example.com",
                    hashed_password="x",
                    organization_id=ORG_A,
                    is_active=True,
                ),
                User(
                    id=2,
                    username="root",
                    email="root@example.com",
                    hashed_password="x",
                    organization_id=ORG_A,
                    is_active=True,
                    is_superuser=True,
                ),
                Workflow(
                    id=1,
                    name="wf",
                    flow_data={"nodes": [], "edges": []},
                    organization_id=ORG_A,
                    created_by=1,
                    is_active=True,
                ),
                WorkflowExecution(
                    id=1,
                    workflow_id=1,
                    organization_id=ORG_A,
                    executed_by=2,
                    status="paused",
                    input_data={},
                    output_data={"private": "admin-only"},
                    resume_token="secret-resume-token",
                ),
            ]
        )
        await session.commit()

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    try:
        author = SimpleNamespace(
            id=1, organization_id=ORG_A, is_superuser=False, is_active=True, role="user"
        )
        app.dependency_overrides[get_current_user] = lambda: author
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            denied = await client.get("/api/v1/workflows/executions/1")
            paused_list = await client.get("/api/v1/workflows/executions/paused")
        assert denied.status_code == 404, "工作流作者不得读取管理员代执行的详情"
        assert paused_list.status_code == 200, paused_list.text
        assert paused_list.json()["data"]["items"] == [], (
            "暂停列表也不得向工作流作者暴露他人执行的 resume_token"
        )

        root = SimpleNamespace(
            id=2, organization_id=ORG_A, is_superuser=True, is_active=True, role="admin"
        )
        app.dependency_overrides[get_current_user] = lambda: root
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            allowed = await client.get("/api/v1/workflows/executions/1")
            paused_admin = await client.get("/api/v1/workflows/executions/paused")
        assert allowed.status_code == 200, allowed.text
        data = allowed.json()["data"]
        assert data["output_data"] == {"private": "admin-only"}
        assert data["resume_token"] == "secret-resume-token"
        assert paused_admin.status_code == 200
        admin_items = paused_admin.json()["data"]["items"]
        assert [item["id"] for item in admin_items] == [1]
        assert admin_items[0]["resume_token"] == "secret-resume-token"
    finally:
        app.dependency_overrides.clear()


class _FakeRedis:
    async def exists(self, _key: str) -> int:
        return 0

    async def get(self, _key: str):
        return None

    async def incr(self, _key: str) -> int:
        return 1

    async def expire(self, _key: str, _seconds: int) -> bool:
        return True

    async def delete(self, _key: str) -> int:
        return 0


class _FakeWS:
    def __init__(self, token: str):
        self.headers = {"sec-websocket-protocol": f"auth.{token}"}
        self.query_params: dict[str, str] = {}
        self.closed: tuple[int, str] | None = None

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed = (code, reason)


@pytest.mark.asyncio
async def test_ws_handshake_enforces_password_anchor_and_session_revocation(
    db_factory, monkeypatch
):
    factory, _engine = db_factory
    monkeypatch.setattr(settings, "MFA_ENABLED", True)
    identity_rate_limit.reset_caches()
    from app.core import redis as redis_module

    redis_module._holder._client = _FakeRedis()
    try:
        async with factory() as session:
            session.add_all(
                [
                    User(
                        id=1,
                        username="ws-user",
                        email="ws@example.com",
                        hashed_password="x",
                        organization_id=ORG_A,
                        is_active=True,
                        password_changed_at=datetime.now(UTC) + timedelta(minutes=5),
                    ),
                    UserLoginSession(
                        id=7,
                        user_id=1,
                        token_hash="hash-7",
                        is_active=False,
                    ),
                ]
            )
            await session.commit()

        from app.core import ws_auth

        token_old = auth_service.create_access_token(
            {"sub": "ws-user", "user_id": 1, "role": "user", "organization_id": ORG_A}
        )
        ws_old = _FakeWS(token_old)
        async with factory() as session:
            state = await ws_auth.authenticate_ws(ws_old, session)
        assert state is None
        assert ws_old.closed == (4001, ws_auth.WS_REASON_TOKEN_REVOKED)

        # 会话吊销：密码锚点不存在时，仍须拒绝 inactive 的登录会话。
        async with factory() as session:
            user = await session.get(User, 1)
            user.password_changed_at = None
            await session.commit()
        token_session = auth_service.create_access_token(
            {
                "sub": "ws-user",
                "user_id": 1,
                "role": "user",
                "organization_id": ORG_A,
                "session_id": 7,
            }
        )
        ws_session = _FakeWS(token_session)
        async with factory() as session:
            state = await ws_auth.authenticate_ws(ws_session, session)
        assert state is None
        assert ws_session.closed == (4001, ws_auth.WS_REASON_TOKEN_REVOKED)
    finally:
        redis_module._holder._client = None


@pytest.mark.asyncio
async def test_upload_chunk_cleans_temp_on_processing_failure(tmp_path, monkeypatch):
    """合并/处理失败不得永久占用 UPLOAD_TEMP_DIR（H10 临时文件清理）。"""
    from app.services.file_service import FileUploadService

    monkeypatch.setattr(settings, "UPLOAD_TEMP_DIR", str(tmp_path))
    service = FileUploadService()

    async def _boom(*_args, **_kwargs):
        raise RuntimeError("parse failed")

    monkeypatch.setattr(service, "_process_merged_file", _boom)
    file_hash = "a" * 64
    with pytest.raises(HTTPException):
        await service.upload_chunk(b"x", 0, 1, "a.txt", file_hash, "1", "1")
    assert not (tmp_path / file_hash).exists(), "失败路径残留分块临时目录"


@pytest.mark.asyncio
async def test_upload_chunk_requires_document_upload_permission(db_factory, monkeypatch):
    factory, _engine = db_factory
    async with factory() as session:
        session.add(
            User(
                id=3,
                username="no-upload",
                email="no-upload@example.com",
                hashed_password="x",
                organization_id=ORG_A,
                is_active=True,
            )
        )
        await session.commit()

    async def _override_db():
        async with factory() as session:
            yield session

    monkeypatch.setattr(
        "app.core.security.permission_service.get_user_permissions",
        AsyncMock(return_value=set()),
    )
    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=3, organization_id=ORG_A, is_superuser=False, is_active=True, role="user"
    )
    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/api/v1/files/upload-chunk",
                files={"chunk_data": ("part", b"x")},
                data={
                    "chunk_index": "0",
                    "total_chunks": "1",
                    "file_name": "a.txt",
                    "file_hash": "a" * 64,
                },
            )
        assert response.status_code == 403, response.text
        assert "document:upload" in response.text
    finally:
        app.dependency_overrides.clear()
