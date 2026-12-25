"""文档级 ACL 判别性测试（两档可见性：organization / private）。

覆盖：
- get_blocked_document_ids：上传者与授权人可见、其他人不可见、无 viewer
  时保持组织级行为、DB 故障 fail-closed；
- with_acl_filter：must_not 结构合法（裸 must_not 会被 ES 400）；
- get_document_for_user：私有文档只有所有者/授权人可读；超管审计放行。

变异点：删 ACL 查询 / 改成 fail-open / 去掉访问守门 → 对应用例红。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.exceptions import NotFoundError
from app.services.document_acl import get_blocked_document_ids, with_acl_filter


class TestAclFilterDsl:
    def test_with_acl_filter_uses_valid_bool_must_not(self):
        filters = [{"term": {"organization_id": "3"}}]
        out = with_acl_filter(filters, ["d-private"])
        assert out[0] == filters[0]
        assert out[1] == {"bool": {"must_not": [{"terms": {"document_id": ["d-private"]}}]}}

    def test_no_blocked_ids_leaves_filters_untouched(self):
        filters = [{"term": {"organization_id": "3"}}]
        assert with_acl_filter(filters, []) is filters


class TestBlockedDocumentIds:
    @pytest.mark.asyncio
    async def test_no_viewer_keeps_org_wide_behavior(self):
        db = AsyncMock()
        assert await get_blocked_document_ids(db, 3, None) == []
        db.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_uploader_and_granted_user_are_not_blocked(self):
        private = [SimpleNamespace(id="d1", uploaded_by=7)]
        db = AsyncMock()
        db.execute = AsyncMock(
            side_effect=[
                MagicMock(all=MagicMock(return_value=private)),
                MagicMock(
                    scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=["d1"])))
                ),
            ]
        )
        assert await get_blocked_document_ids(db, 3, 42) == []

    @pytest.mark.asyncio
    async def test_unauthorized_viewer_is_blocked(self):
        private = [SimpleNamespace(id="d1", uploaded_by=7)]
        db = AsyncMock()
        db.execute = AsyncMock(
            side_effect=[
                MagicMock(all=MagicMock(return_value=private)),
                MagicMock(
                    scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))
                ),
            ]
        )
        assert await get_blocked_document_ids(db, 3, 42) == ["d1"]

    @pytest.mark.asyncio
    async def test_db_failure_fails_closed(self):
        """ACL 查询异常 → 屏蔽该组织所有私有文档，绝不 fail-open。

        变异点：except 分支直接 `return []` → 本条红（已实测原变异存活）。
        """
        db = AsyncMock()
        db.execute = AsyncMock(side_effect=RuntimeError("ACL table missing"))
        fallback = MagicMock()
        fallback.scalars = MagicMock(
            return_value=MagicMock(all=MagicMock(return_value=["d1", "d2"]))
        )
        db.execute = AsyncMock(side_effect=[RuntimeError("ACL table missing"), fallback])

        blocked = await get_blocked_document_ids(db, 3, 42)
        assert blocked == ["d1", "d2"]

    @pytest.mark.asyncio
    async def test_owner_always_sees_own_private_document(self):
        """上传者不需要授权行；变异：只看 ACL 表 → 所有者自己被屏蔽，本条红。"""
        private = [SimpleNamespace(id="d1", uploaded_by=7)]
        db = AsyncMock()
        db.execute = AsyncMock(
            side_effect=[
                MagicMock(all=MagicMock(return_value=private)),
                MagicMock(
                    scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))
                ),
            ]
        )
        assert await get_blocked_document_ids(db, 3, 7) == []


class TestDocumentAccessGuard:
    @pytest.mark.asyncio
    async def test_private_document_denied_to_other_org_member(self):
        from app.core.security import get_document_for_user

        doc = MagicMock()
        doc.organization_id = 3
        doc.uploaded_by = 7
        doc.visibility = "private"
        user = MagicMock()
        user.is_superuser = False
        user.id = 42
        db = AsyncMock()
        db.get = AsyncMock(return_value=doc)

        with (
            patch("app.core.security.get_user_org_id", return_value=3),
            patch("app.core.security._user_has_document_acl", AsyncMock(return_value=False)),
        ):
            with pytest.raises(NotFoundError):
                await get_document_for_user(db, user, "d1")

    @pytest.mark.asyncio
    async def test_private_document_allowed_to_granted_user(self):
        from app.core.security import get_document_for_user

        doc = MagicMock()
        doc.organization_id = 3
        doc.uploaded_by = 7
        doc.visibility = "private"
        user = MagicMock()
        user.is_superuser = False
        user.id = 42
        db = AsyncMock()
        db.get = AsyncMock(return_value=doc)

        with (
            patch("app.core.security.get_user_org_id", return_value=3),
            patch("app.core.security._user_has_document_acl", AsyncMock(return_value=True)),
        ):
            assert await get_document_for_user(db, user, "d1") is doc

    @pytest.mark.asyncio
    async def test_organization_document_keeps_old_behavior(self):
        from app.core.security import get_document_for_user

        doc = MagicMock()
        doc.organization_id = 3
        doc.uploaded_by = 7
        doc.visibility = "organization"
        user = MagicMock()
        user.is_superuser = False
        user.id = 42
        db = AsyncMock()
        db.get = AsyncMock(return_value=doc)

        with (
            patch("app.core.security.get_user_org_id", return_value=3),
            patch("app.core.security._user_has_document_acl", AsyncMock()) as acl_mock,
        ):
            assert await get_document_for_user(db, user, "d1") is doc
            acl_mock.assert_not_awaited()


class TestAclMutationCacheInvalidation:
    @pytest.mark.asyncio
    async def test_authorized_users_change_clears_cache_and_bumps_generation(self):
        """撤权/授权成功后必须清组织缓存，否则私有 chunk 仍从旧 key 命中。

        变异点：删掉 documents.py 中 clear_all_for_org 调用 → 本条红。
        """
        from app.api.v1.endpoints import documents as documents_mod

        fake_doc = MagicMock()
        fake_doc.organization_id = 7
        fake_doc.uploaded_by = 1
        fake_doc.id = "doc-acl"
        fake_doc.user_id = 1

        existing = MagicMock()
        existing.scalars.return_value.all.return_value = [2]
        db = AsyncMock()
        db.execute = AsyncMock(return_value=existing)

        clear = AsyncMock(return_value=2)
        with (
            patch.object(documents_mod, "get_document_for_user", AsyncMock(return_value=fake_doc)),
            patch.object(documents_mod, "is_org_admin", AsyncMock(return_value=False)),
            patch.object(documents_mod, "_can_manage_document_acl", return_value=True),
            patch.object(documents_mod, "_is_private", return_value=True),
            patch.object(documents_mod.audit_service, "log_activity", AsyncMock()),
            patch.object(
                documents_mod, "get_document_authorized_users", AsyncMock(return_value={})
            ),
            patch("app.rag.cache.clear_all_for_org", new=clear),
        ):
            await documents_mod.put_document_authorized_users(
                document_id="doc-acl",
                body=documents_mod.AuthorizedUsersUpdate(user_ids=[]),
                db=db,
                current_user=MagicMock(),
            )

        clear.assert_awaited_once_with(7)


class TestInPlaceAclPrincipals:
    def test_build_document_acl_principals_and_in_place_filter(self):
        from app.models.document import DocumentVisibility
        from app.rag.retriever import build_retrieval_filters
        from app.services.document_acl import (
            build_document_acl_principals,
            viewer_acl_principals,
            with_in_place_acl_filter,
        )

        assert build_document_acl_principals(3, "organization", 7, [42]) == ["org:3"]
        assert build_document_acl_principals(3, None, 7, [42]) == ["org:3"]
        assert build_document_acl_principals(3, "private", 7, [42, 9]) == [
            "user:42",
            "user:7",
            "user:9",
        ]
        assert build_document_acl_principals(3, DocumentVisibility.PRIVATE, 7, [None, "", 42]) == [
            "user:42",
            "user:7",
        ]
        assert build_document_acl_principals(3, "PRIVATE", None, [42]) == ["user:42"]
        assert viewer_acl_principals(3, 42) == ["org:3", "user:42"]

        base = [{"term": {"organization_id": "3"}}]
        assert with_in_place_acl_filter(base, 3, None) is base
        filtered = with_in_place_acl_filter(base, 3, 42)
        assert filtered[-1] == {"terms": {"acl_principals": ["org:3", "user:42"]}}

        # Empty and non-empty acl_principals filters
        closed = build_retrieval_filters(3, acl_principals=[])
        assert {"terms": {"acl_principals": []}} in closed
        assert {"terms": {"acl_principals": []}} in build_retrieval_filters(
            3, acl_principals=["", None]
        )
        assert {"terms": {"acl_principals": ["org:3", "user:42"]}} in build_retrieval_filters(
            3, acl_principals=["org:3", "user:42"]
        )

    def test_doc_processor_build_es_source_writes_kb_and_acl_principals(self):
        from datetime import datetime

        from app.models.document import DocumentType, DocumentVisibility
        from app.worker.doc_processor import DocumentProcessor

        org_doc = SimpleNamespace(
            id="doc-org",
            organization_id=3,
            knowledge_base_id="kb-1",
            visibility=DocumentVisibility.ORGANIZATION,
            is_enabled=True,
            filename="a.txt",
            file_type=DocumentType.TXT,
            file_size=10,
            created_at=datetime(2026, 1, 1),
            uploaded_by=7,
            version_seq=1,
            content_sha256="abc",
        )
        src_org = DocumentProcessor._build_es_source(
            org_doc, "c1", 0, {"chunk_text": "hi", "metadata": {}}
        )
        assert src_org["knowledge_base_id"] == "kb-1"
        assert src_org["acl_principals"] == ["org:3"]

        priv_doc = SimpleNamespace(
            **{**org_doc.__dict__, "id": "doc-priv", "visibility": DocumentVisibility.PRIVATE}
        )
        src_priv = DocumentProcessor._build_es_source(
            priv_doc,
            "c2",
            0,
            {"chunk_text": "secret", "metadata": {}},
            acl_principals=["user:42", "user:7"],
        )
        assert src_priv["knowledge_base_id"] == "kb-1"
        assert src_priv["acl_principals"] == ["user:42", "user:7"]

    @pytest.mark.asyncio
    async def test_doc_processor_replace_reads_private_acl_and_reconciles_bulk_race(
        self, monkeypatch
    ):
        """Kills CRITICAL #1 and C2: _replace_document_state queries DocumentAcl for private docs and reconciles concurrent revocations post-bulk."""
        from datetime import datetime

        from sqlalchemy import delete as sa_delete
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from sqlalchemy.pool import StaticPool

        import app.models  # noqa: F401
        from app.core.config import settings
        from app.core.database import Base
        from app.models.document import (
            Document,
            DocumentAcl,
            DocumentStatus,
            DocumentType,
            DocumentVisibility,
        )
        from app.models.organization import Organization
        from app.models.user import User
        from app.worker import doc_processor as dp_mod

        engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with maker() as s:
                s.add(Organization(id=3, name="dp-org", owner_id=7))
                s.add(
                    User(
                        id=7,
                        username="dp-u",
                        email="dp@example.invalid",
                        hashed_password="x",
                        organization_id=3,
                    )
                )
                doc = Document(
                    id="doc-priv-dp",
                    filename="priv.txt",
                    title="priv",
                    file_path="3/priv.txt",
                    file_size=10,
                    file_type=DocumentType.TXT,
                    status=DocumentStatus.PARSING,
                    organization_id=3,
                    uploaded_by=7,
                    knowledge_base_id="kb-dp",
                    visibility=DocumentVisibility.PRIVATE,
                    created_at=datetime(2026, 1, 1),
                    is_enabled=True,
                )
                s.add(doc)
                s.add(
                    DocumentAcl(
                        id="acl-u42",
                        document_id="doc-priv-dp",
                        subject_type="user",
                        subject_id=42,
                    )
                )
                s.add(
                    DocumentAcl(
                        id="acl-grp",
                        document_id="doc-priv-dp",
                        subject_type="group",
                        subject_id=99,
                    )
                )
                await s.commit()

            events: list[str] = []
            bulk_captured: list[list[dict]] = []
            es_indices_seen: list[tuple[str, str]] = []
            mutate_during_bulk = True

            async def _fake_bulk(actions):
                events.append(
                    f"bulk:{actions[0]['_source']['knowledge_base_id']}:{','.join(actions[0]['_source']['acl_principals'])}"
                )
                # Snapshot because production updates action['_source'] in place on drift.
                bulk_captured.append(
                    [{"_index": a["_index"], "_source": dict(a["_source"])} for a in actions]
                )
                if mutate_during_bulk and len(bulk_captured) == 1:
                    # Simulate concurrent ACL revocation AND KB unlink during bulk write (C2)
                    async with maker() as rev_s:
                        await rev_s.execute(
                            sa_delete(DocumentAcl).where(DocumentAcl.id == "acl-u42")
                        )
                        d = await rev_s.get(Document, "doc-priv-dp")
                        d.knowledge_base_id = None
                        await rev_s.commit()
                return {"indexed": len(actions), "batches": 1, "retried": 0}

            async def _fake_verify(*_args, **_kwargs):
                events.append("verify")
                return 1

            class _FakeES:
                async def delete_by_query(self, **kw):
                    es_indices_seen.append(("delete", kw.get("index")))
                    return {"deleted": 0, "failures": [], "timed_out": False}

                async def count(self, **kw):
                    es_indices_seen.append(("count", kw.get("index")))
                    return {"count": 0}

            monkeypatch.setattr(settings, "ELASTICSEARCH_WRITE_ALIAS", "kb_write_alias")
            monkeypatch.setattr(dp_mod, "AsyncSessionLocal", maker)
            monkeypatch.setattr(dp_mod, "create_index_if_not_exists", AsyncMock())
            monkeypatch.setattr(dp_mod, "get_elasticsearch", AsyncMock(return_value=_FakeES()))
            monkeypatch.setattr(dp_mod, "_verify_indexed", _fake_verify)
            monkeypatch.setattr(
                dp_mod.ElasticsearchTools, "bulk_index_documents", staticmethod(_fake_bulk)
            )
            monkeypatch.setattr("app.rag.cache.bump_acl_generation", AsyncMock(return_value=1))

            await dp_mod.DocumentProcessor()._replace_document_state(
                doc,
                [
                    {
                        "chunk_text": "secret text",
                        "chunk_length": 11,
                        "chunk_index": 0,
                        "metadata": {},
                    }
                ],
                [[0.1, 0.2]],
            )

            assert es_indices_seen == [("delete", "kb_write_alias"), ("count", "kb_write_alias")]
            assert len(bulk_captured) == 2
            assert bulk_captured[0][0]["_index"] == "kb_write_alias"
            assert bulk_captured[0][0]["_source"]["knowledge_base_id"] == "kb-dp"
            assert bulk_captured[0][0]["_source"]["acl_principals"] == ["user:42", "user:7"]
            assert bulk_captured[1][0]["_source"]["knowledge_base_id"] is None
            assert bulk_captured[1][0]["_source"]["acl_principals"] == ["user:7"]
            # Drift re-bulk MUST run BEFORE _verify_indexed refreshes the index (IMPORTANT-4)
            assert events == [
                "bulk:kb-dp:user:42,user:7",
                "bulk:None:user:7",
                "verify",
            ]

            # Negative case: when scope is unchanged during bulk, bulk runs ONLY once.
            mutate_during_bulk = False
            bulk_captured.clear()
            events.clear()
            await dp_mod.DocumentProcessor()._replace_document_state(
                doc,
                [
                    {
                        "chunk_text": "secret text",
                        "chunk_length": 11,
                        "chunk_index": 0,
                        "metadata": {},
                    }
                ],
                [[0.1, 0.2]],
            )
            assert len(bulk_captured) == 1
            assert events == ["bulk:None:user:7", "verify"]
        finally:
            await engine.dispose()

    @pytest.mark.asyncio
    async def test_core_tools_vector_search_acl_viewer_zero(self, monkeypatch):
        """Kills CRITICAL #2 and I5: _vector_search_impl, search_knowledge_base, agent.service, and helpers honor viewer_user_id=0."""
        from app.agent import core_tools as ct_mod
        from app.agent import service as agent_svc_mod
        from app.core.config import settings
        from app.services.document_acl import (
            build_document_acl_principals,
            with_in_place_acl_filter,
        )

        # Pure helper checks for uploaded_by=0 / authorized_user_ids=[0] / viewer_user_id=0
        assert build_document_acl_principals(1, "private", 0, [0, 5, 5]) == ["user:0", "user:5"]
        assert build_document_acl_principals(1, "private", 7, [0, 5, 5]) == [
            "user:0",
            "user:5",
            "user:7",
        ]
        assert with_in_place_acl_filter([], 1, viewer_user_id=0) == [
            {"terms": {"acl_principals": ["org:1", "user:0"]}}
        ]

        captured_queries: list[dict] = []
        pipeline_calls: list[dict] = []

        class _FakePipeline:
            async def get_embedding(self, _q):
                return [0.1, 0.2]

            async def search_knowledge_base(self, *args, **kwargs):
                pipeline_calls.append(kwargs)
                return [], {}

        async def _fake_search(q):
            captured_queries.append(q)
            return {"hits": {"hits": []}}

        fake_pipe = _FakePipeline()
        monkeypatch.setattr("app.dependencies.get_rag_pipeline", lambda: fake_pipe)
        monkeypatch.setattr(
            "app.core.elasticsearch.ElasticsearchTools.search_documents", _fake_search
        )

        # In-place ACL enabled, viewer_user_id=0
        monkeypatch.setattr(settings, "ES_IN_PLACE_ACL_ENABLED", True)
        with patch(
            "app.services.document_acl.get_blocked_document_ids",
            AsyncMock(side_effect=AssertionError("must not scan DB")),
        ):
            await ct_mod._vector_search_impl("q", 5, 1, viewer_user_id=0)
        filters_on = captured_queries[-1]["query"]["script_score"]["query"]["bool"]["filter"]
        assert {"terms": {"acl_principals": ["org:1", "user:0"]}} in filters_on

        # core_tools.search_knowledge_base (hybrid) forwards user_id=0
        await ct_mod.search_knowledge_base("q", top_k=5, organization_id=1, user_id=0)
        assert pipeline_calls[-1]["viewer_user_id"] == 0

        # agent.service.build_referenced_document_context honors viewer_user_id=0
        fake_doc = MagicMock(
            id="doc-ref-0",
            organization_id=1,
            title="t",
            filename="f.txt",
        )
        fake_res = MagicMock()
        fake_res.scalars.return_value.first.return_value = fake_doc
        ref_session = MagicMock()
        ref_session.__aenter__ = AsyncMock(return_value=ref_session)
        ref_session.__aexit__ = AsyncMock(return_value=False)
        ref_session.execute = AsyncMock(return_value=fake_res)
        blocked_ref = AsyncMock(return_value=[])
        with (
            patch("app.core.database.AsyncSessionLocal", return_value=ref_session),
            patch("app.services.document_acl.get_blocked_document_ids", blocked_ref),
        ):
            await agent_svc_mod.build_referenced_document_context(
                ["doc-ref-0"], "q", 1, fake_pipe, viewer_user_id=0
            )
        blocked_ref.assert_awaited_once_with(ref_session, 1, 0)
        assert pipeline_calls[-1]["viewer_user_id"] == 0

        # Legacy ACL mode, viewer_user_id=0
        monkeypatch.setattr(settings, "ES_IN_PLACE_ACL_ENABLED", False)
        fake_session = MagicMock()
        fake_session.__aenter__ = AsyncMock(return_value=fake_session)
        fake_session.__aexit__ = AsyncMock(return_value=False)
        blocked_mock = AsyncMock(return_value=["priv-1"])
        with (
            patch("app.core.database.AsyncSessionLocal", return_value=fake_session),
            patch("app.services.document_acl.get_blocked_document_ids", blocked_mock),
        ):
            await ct_mod._vector_search_impl("q", 5, 1, viewer_user_id=0)
        blocked_mock.assert_awaited_once_with(fake_session, 1, 0)
        filters_off = captured_queries[-1]["query"]["script_score"]["query"]["bool"]["filter"]
        assert {"bool": {"must_not": [{"terms": {"document_id": ["priv-1"]}}]}} in filters_off

    @pytest.mark.asyncio
    async def test_pipeline_in_place_acl_skips_db_scan_and_passes_principals(self, monkeypatch):
        """Kills CRITICAL #3: viewer_user_id=42 and viewer_user_id=0 stay scoped under ES_IN_PLACE_ACL_ENABLED."""
        from app.core.config import settings
        from app.rag.pipeline import RAGPipeline

        monkeypatch.setattr(settings, "ES_IN_PLACE_ACL_ENABLED", True)
        monkeypatch.setattr(settings, "RAG_ENABLE_RERANKER", False)
        monkeypatch.setattr(settings, "RAG_ENABLE_CACHE", False)

        pipeline = RAGPipeline()
        seen: dict = {}

        async def _fake_retrieve(*args, **kwargs):
            seen.update(kwargs)
            return [], [], None, []

        pipeline.retriever.retrieve = AsyncMock(side_effect=_fake_retrieve)

        session = MagicMock()
        session.__aenter__ = AsyncMock(side_effect=AssertionError("must not open DB for ACL"))
        session.__aexit__ = AsyncMock(return_value=False)

        with (
            patch("app.core.database.AsyncSessionLocal", return_value=session),
            patch(
                "app.services.document_acl.get_blocked_document_ids",
                new=AsyncMock(side_effect=AssertionError("must not call get_blocked_document_ids")),
            ),
        ):
            await pipeline.search_knowledge_base("q", 1, top_k=5, viewer_user_id=42)
            assert seen["acl_principals"] == ["org:1", "user:42"]
            assert seen["viewer_user_id"] == 42

            seen.clear()
            await pipeline.search_knowledge_base("q", 1, top_k=5, viewer_user_id=0)
            assert seen["acl_principals"] == ["org:1", "user:0"]
            assert seen["viewer_user_id"] == 0

    @pytest.mark.asyncio
    async def test_put_authorized_users_strict_es_sync_fails_closed_before_commit(
        self, monkeypatch, caplog
    ):
        """Kills C1, C3, IMPORTANT-1, and mutation #5/#9: real sync_document_acl_in_es, flush, strict conflicts, rollback compensation, and SQLite group isolation."""
        import logging

        from sqlalchemy import select
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from sqlalchemy.pool import StaticPool

        import app.models  # noqa: F401
        from app.api.v1.endpoints import documents as documents_mod
        from app.core import elasticsearch as es_mod
        from app.core.config import settings
        from app.core.database import Base
        from app.exceptions import AppError
        from app.models.document import Document, DocumentAcl, DocumentStatus, DocumentType
        from app.models.organization import Organization
        from app.models.user import User
        from app.rag.knowledge_base_filter import sync_kb_deleted_in_es
        from app.services.document_acl import sync_document_acl_in_es

        monkeypatch.setattr(settings, "ES_IN_PLACE_ACL_ENABLED", True)
        # Explicitly set holder client to None so skip_if_uninitialized behavior is proven deterministically.
        monkeypatch.setattr(es_mod._holder, "_client", None)

        # Default strict=False, skip_if_uninitialized=True with es_client=None skips ES cleanly.
        assert await sync_document_acl_in_es("doc-x", ["user:1"], strict=False) is False
        # Non-strict conflict tolerance when es_client is initialized
        monkeypatch.setattr(es_mod._holder, "_client", object())
        with patch(
            "app.core.elasticsearch.ElasticsearchTools.update_documents_by_query",
            AsyncMock(
                return_value={
                    "updated": 1,
                    "failures": [],
                    "timed_out": False,
                    "version_conflicts": 2,
                }
            ),
        ):
            assert await sync_document_acl_in_es("doc-x", ["user:1"], strict=False) is True
            assert (
                await sync_document_acl_in_es(
                    "doc-x", ["user:1"], strict=False, require_no_conflicts=True
                )
                is False
            )
            assert await sync_kb_deleted_in_es(1, "kb-1", strict=False) is True
        monkeypatch.setattr(es_mod._holder, "_client", None)

        # Real SQLite test verifies group ACL row with same subject_id=2 is NOT touched or read as user grant.
        engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with maker() as s:
                s.add(Organization(id=7, name="acl-org", owner_id=1))
                for uid in (1, 2, 3):
                    s.add(
                        User(
                            id=uid,
                            username=f"u{uid}",
                            email=f"u{uid}@example.invalid",
                            hashed_password="x",
                            organization_id=7,
                        )
                    )
                s.add(
                    Document(
                        id="doc-acl",
                        filename="acl.txt",
                        title="acl",
                        file_path="7/acl.txt",
                        file_size=1,
                        file_type=DocumentType.TXT,
                        status=DocumentStatus.INDEXED,
                        organization_id=7,
                        uploaded_by=1,
                        visibility="private",
                    )
                )
                s.add(
                    DocumentAcl(
                        id="acl-u2", document_id="doc-acl", subject_type="user", subject_id=2
                    )
                )
                # Distinct subject_id respects uq_document_acl_doc_subject while still killing
                # removing subject_type=='user' in SELECT/DELETE inside put_document_authorized_users.
                s.add(
                    DocumentAcl(
                        id="acl-g9", document_id="doc-acl", subject_type="group", subject_id=9
                    )
                )
                await s.commit()

            # Rollback-compensation check on real SQLite rows (while ('user', 2) and ('group', 9)
            # are seeded) kills deleting subject_type=='user' at documents.py:1079 alone
            # (otherwise old_principals leaks 'user:9' from group row 9).
            comp_calls: list[dict] = []

            async def _es_comp(query, script, *, conflicts="proceed"):
                comp_calls.append({"query": query, "script": script, "conflicts": conflicts})
                return {"updated": 2, "failures": [], "timed_out": False, "version_conflicts": 0}

            async with maker() as db_fail:
                doc_row_fail = await db_fail.get(Document, "doc-acl")
                db_fail.commit = AsyncMock(side_effect=RuntimeError("commit lost"))
                with (
                    patch.object(
                        documents_mod, "get_document_for_user", AsyncMock(return_value=doc_row_fail)
                    ),
                    patch.object(documents_mod, "is_org_admin", AsyncMock(return_value=False)),
                    patch.object(documents_mod, "_can_manage_document_acl", return_value=True),
                    patch.object(documents_mod, "_is_private", return_value=True),
                    patch(
                        "app.core.elasticsearch.ElasticsearchTools.update_documents_by_query",
                        new=_es_comp,
                    ),
                ):
                    with pytest.raises(AppError):
                        await documents_mod.put_document_authorized_users(
                            document_id="doc-acl",
                            body=documents_mod.AuthorizedUsersUpdate(user_ids=[3]),
                            db=db_fail,
                            current_user=MagicMock(),
                        )
            assert len(comp_calls) == 2
            assert comp_calls[1]["conflicts"] == "abort"
            assert comp_calls[1]["script"]["params"]["acl_principals"] == ["user:1", "user:2"]

            order: list[str] = []
            es_calls: list[dict] = []

            async def _es_ok(query, script, *, conflicts="proceed"):
                order.append(f"sync:{conflicts}")
                es_calls.append({"query": query, "script": script, "conflicts": conflicts})
                return {"updated": 2, "failures": [], "timed_out": False, "version_conflicts": 0}

            async with maker() as db:
                doc_row = await db.get(Document, "doc-acl")
                real_flush = db.flush
                real_commit = db.commit

                async def _flush():
                    order.append("flush")
                    return await real_flush()

                async def _commit():
                    order.append("commit")
                    return await real_commit()

                db.flush = _flush
                db.commit = _commit
                with (
                    patch.object(
                        documents_mod, "get_document_for_user", AsyncMock(return_value=doc_row)
                    ),
                    patch.object(documents_mod, "is_org_admin", AsyncMock(return_value=False)),
                    patch.object(documents_mod, "_can_manage_document_acl", return_value=True),
                    patch.object(documents_mod, "_is_private", return_value=True),
                    patch.object(documents_mod.audit_service, "log_activity", AsyncMock()),
                    patch.object(
                        documents_mod, "get_document_authorized_users", AsyncMock(return_value={})
                    ),
                    patch("app.rag.cache.clear_all_for_org", AsyncMock(return_value=1)),
                    patch(
                        "app.core.elasticsearch.ElasticsearchTools.update_documents_by_query",
                        new=_es_ok,
                    ),
                ):
                    await documents_mod.put_document_authorized_users(
                        document_id="doc-acl",
                        body=documents_mod.AuthorizedUsersUpdate(user_ids=[3]),
                        db=db,
                        current_user=MagicMock(),
                    )
            assert order == ["flush", "sync:abort", "commit"]
            assert es_calls[0]["query"] == {"term": {"document_id": "doc-acl"}}
            assert es_calls[0]["script"] == {
                "source": "ctx._source.acl_principals = params.acl_principals",
                "params": {"acl_principals": ["user:1", "user:3"]},
            }
            async with maker() as check_s:
                remaining = list(
                    (
                        await check_s.execute(
                            select(DocumentAcl.subject_type, DocumentAcl.subject_id).where(
                                DocumentAcl.document_id == "doc-acl"
                            )
                        )
                    ).all()
                )
            assert sorted(remaining) == [("group", 9), ("user", 3)]
        finally:
            await engine.dispose()

        # Mock DB tests for strict forward conflict/partial compensation + commit-failure rollback
        fake_doc = MagicMock()
        fake_doc.organization_id = 7
        fake_doc.uploaded_by = 1
        fake_doc.visibility = "private"
        fake_doc.id = "doc-acl"

        existing = MagicMock()
        existing.scalars.return_value.all.return_value = [2]
        db = AsyncMock()
        db.add = MagicMock()
        db.execute = AsyncMock(return_value=existing)

        # Forward version_conflicts=1 fails closed before commit AND triggers strict compensating rollback
        es_calls.clear()

        async def _es_conflict(query, script, *, conflicts="proceed"):
            es_calls.append({"query": query, "script": script, "conflicts": conflicts})
            return {"updated": 1, "failures": [], "timed_out": False, "version_conflicts": 1}

        caplog.clear()
        with (
            caplog.at_level(logging.ERROR),
            patch.object(documents_mod, "get_document_for_user", AsyncMock(return_value=fake_doc)),
            patch.object(documents_mod, "is_org_admin", AsyncMock(return_value=False)),
            patch.object(documents_mod, "_can_manage_document_acl", return_value=True),
            patch.object(documents_mod, "_is_private", return_value=True),
            patch(
                "app.core.elasticsearch.ElasticsearchTools.update_documents_by_query",
                new=_es_conflict,
            ),
        ):
            with pytest.raises(AppError):
                await documents_mod.put_document_authorized_users(
                    document_id="doc-acl",
                    body=documents_mod.AuthorizedUsersUpdate(user_ids=[3]),
                    db=db,
                    current_user=MagicMock(),
                )
        db.commit.assert_not_awaited()
        db.rollback.assert_awaited()
        assert len(es_calls) == 2
        assert es_calls[1]["conflicts"] == "abort"
        assert es_calls[1]["script"]["params"]["acl_principals"] == ["user:1", "user:2"]
        assert "可能存在部分授权漂移" in caplog.text

        # Commit failure after ES sync triggers strict compensating ES restore to old_principals (even when _holder.client is None)
        es_calls.clear()
        db.commit = AsyncMock(side_effect=RuntimeError("commit lost"))
        db.rollback.reset_mock()
        with (
            patch.object(documents_mod, "get_document_for_user", AsyncMock(return_value=fake_doc)),
            patch.object(documents_mod, "is_org_admin", AsyncMock(return_value=False)),
            patch.object(documents_mod, "_can_manage_document_acl", return_value=True),
            patch.object(documents_mod, "_is_private", return_value=True),
            patch(
                "app.core.elasticsearch.ElasticsearchTools.update_documents_by_query",
                new=_es_ok,
            ),
        ):
            with pytest.raises(AppError):
                await documents_mod.put_document_authorized_users(
                    document_id="doc-acl",
                    body=documents_mod.AuthorizedUsersUpdate(user_ids=[3]),
                    db=db,
                    current_user=MagicMock(),
                )
        db.rollback.assert_awaited()
        assert len(es_calls) == 2
        assert es_calls[0]["script"]["params"]["acl_principals"] == ["user:1", "user:3"]
        assert es_calls[1]["conflicts"] == "abort"
        assert es_calls[1]["query"] == {"term": {"document_id": "doc-acl"}}
        assert es_calls[1]["script"]["params"]["acl_principals"] == ["user:1", "user:2"]

        # Commit failure where compensating ES restore hits version_conflicts=1 logs ERROR instead of silent comp_ok=True
        call_n = 0

        async def _es_ok_then_conflict(query, script, *, conflicts="proceed"):
            nonlocal call_n
            call_n += 1
            return {
                "updated": 1,
                "failures": [],
                "timed_out": False,
                "version_conflicts": 0 if call_n == 1 else 1,
            }

        caplog.clear()
        with (
            caplog.at_level(logging.ERROR),
            patch.object(documents_mod, "get_document_for_user", AsyncMock(return_value=fake_doc)),
            patch.object(documents_mod, "is_org_admin", AsyncMock(return_value=False)),
            patch.object(documents_mod, "_can_manage_document_acl", return_value=True),
            patch.object(documents_mod, "_is_private", return_value=True),
            patch(
                "app.core.elasticsearch.ElasticsearchTools.update_documents_by_query",
                new=_es_ok_then_conflict,
            ),
        ):
            with pytest.raises(AppError):
                await documents_mod.put_document_authorized_users(
                    document_id="doc-acl",
                    body=documents_mod.AuthorizedUsersUpdate(user_ids=[3]),
                    db=db,
                    current_user=MagicMock(),
                )
        assert "ES 补偿回滚失败" in caplog.text
