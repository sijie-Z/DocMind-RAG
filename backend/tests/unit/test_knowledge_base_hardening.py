"""P2 知识库安全护栏的判别性补强测试（对抗式变异清单）。

每条用例对应一个具体变异，断言点写在用例 docstring 中：
- 过滤解析器的 documents.org 条件：跨组织同 kb_id 文档不得被召回；
- 上传端点的 KB 归属校验：跨组织/不存在的 kb_id 必须拒绝，合法同组织 id 必须放行；
- pipeline 精确/语义缓存门：KB 查询必须绕过 exact/semantic 缓存读写；
- service.delete 解绑 org 条件：org2 文档不得被 org1 删除操作解绑；
- 迁移 033 的静态结构与降级顺序；
- schema 空白 kb_id 不得变成「不限定」；
- search 端点必须把 kb_id 透传给 service；
- viewer_user_id=0 必须按「有 viewer」处理。
"""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from starlette.datastructures import UploadFile

import app.models  # noqa: F401 — register every table for create_all
from app.api.v1.endpoints import documents as documents_ep
from app.api.v1.endpoints import knowledge as knowledge_ep
from app.core.config import settings
from app.core.database import Base
from app.exceptions import ConflictError, NotFoundError
from app.models.document import (
    Document,
    DocumentStatus,
    DocumentType,
    DocumentVisibility,
)
from app.models.knowledge_base import KnowledgeBase
from app.models.organization import Organization
from app.models.user import User
from app.rag.cache import _viewer_segment
from app.rag.knowledge_base_filter import resolve_knowledge_base_document_ids
from app.rag.pipeline import RAGPipeline
from app.rag.source_provenance import PARSER_ORIGINAL
from app.schemas.knowledge import KnowledgeSearchRequest
from app.services.knowledge_base_service import knowledge_base_service
from app.services.organization_service import organization_service

_BACKEND = Path(__file__).resolve().parents[2]


def _doc(doc_id: str, org_id: int, kb_id: str | None, *, title: str | None = None) -> Document:
    return Document(
        id=doc_id,
        filename=f"{doc_id}.txt",
        title=title or doc_id,
        file_path=f"{org_id}/{doc_id}.txt",
        file_size=1,
        file_type=DocumentType.TXT,
        status=DocumentStatus.INDEXED,
        organization_id=org_id,
        uploaded_by=7,
        knowledge_base_id=kb_id,
        visibility=DocumentVisibility.ORGANIZATION,
    )


@pytest.fixture
async def kb_db():
    """Org1 owns kb-org1; org2 has a doc that illegally references kb-org1."""
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        session.add_all(
            [
                Organization(id=1, name="kb-hardening-org1", owner_id=7),
                Organization(id=2, name="kb-hardening-org2", owner_id=7),
                User(
                    id=7,
                    username="kb-uploader",
                    email="kb-uploader@example.invalid",
                    hashed_password="not-used",
                    organization_id=1,
                ),
                KnowledgeBase(id="kb-org1", organization_id=1, name="Org1 KB"),
                KnowledgeBase(id="kb-org2", organization_id=2, name="Org2 KB"),
                _doc("doc-org1", 1, "kb-org1"),
                _doc("doc-org1-null", 1, None),
                _doc("doc-org2", 2, "kb-org1"),
            ]
        )
        await session.commit()
    yield maker
    await engine.dispose()


class _MemoryExactCache:
    """Minimal shared exact-cache stand-in: the full scope is the observable key."""

    def __init__(self):
        self.store: dict[tuple, list] = {}
        self.get_calls: list[tuple] = []
        self.set_calls: list[tuple] = []

    @staticmethod
    def _key(query, organization_id, top_k, kwargs):
        return (
            query,
            organization_id,
            top_k,
            kwargs.get("search_mode"),
            tuple(kwargs.get("document_ids") or ()),
            repr(kwargs.get("metadata_filters") or {}),
            kwargs.get("knowledge_base_id"),
            kwargs.get("viewer_acl_fingerprint"),
            kwargs.get("acl_generation"),
        )

    async def get(self, query, organization_id, top_k, **kwargs):
        key = self._key(query, organization_id, top_k, kwargs)
        self.get_calls.append(key)
        return self.store.get(key)

    async def set(self, query, organization_id, top_k, result, **kwargs):
        key = self._key(query, organization_id, top_k, kwargs)
        self.set_calls.append((key, [r.get("document_id") for r in result]))
        self.store[key] = result

    def describe_key(self, query, organization_id, top_k, search_mode=None, **kwargs):
        return {
            "key_digest": "memory-fake",
            "organization_id": organization_id,
            "top_k": top_k,
            "search_mode": search_mode,
            "viewer_scoped": kwargs.get("viewer_user_id") is not None,
        }


def _approval_hit(doc_id: str) -> dict:
    """A verified original hit that survives the strict source-provenance gate."""
    return {
        "id": f"chunk-{doc_id}",
        "document_id": doc_id,
        "chunk_id": f"chunk-{doc_id}",
        "text": "policy original text",
        "original_text": "policy original text",
        "text_provenance": PARSER_ORIGINAL,
        "content": "policy original text",
        "score": 1.0,
        "metadata": {},
        "source": {},
    }


class TestResolveCrossOrgDocument:
    @pytest.mark.asyncio
    async def test_org2_document_in_org1_kb_is_excluded(self, kb_db):
        """Mutation: remove `Document.organization_id == organization_id` at
        knowledge_base_filter.py:48 -> org2 doc joins kb-org1 and appears;
        assertion `ids == ["doc-org1"]` turns red.
        """
        async with kb_db() as session:
            ids = await resolve_knowledge_base_document_ids(session, 1, "kb-org1")
            assert ids == ["doc-org1"]
            # Same KB from the other tenant's side: only its own doc, not org1's.
            ids2 = await resolve_knowledge_base_document_ids(session, 2, "kb-org1")
            assert ids2 == []  # KB belongs to org1, so tenant 2 cannot use it at all


class TestUploadKnowledgeBaseAssociation:
    @pytest.mark.asyncio
    async def test_foreign_and_unknown_kb_ids_rejected_valid_org_kb_accepted(
        self, kb_db, monkeypatch
    ):
        """Mutations at documents.py:238-244:
        - removing `knowledge_base_service.get(db, org_id, kb_id)` ->
          org2/unknown id reaches Document creation and a 201 is returned;
          the `pytest.raises(NotFoundError)` assertions turn red.
        - passing the wrong org (e.g. no org filter in service.get) ->
          `kb-org2` would be accepted for org1 and the first assertion turns red.
        Real endpoint function + real SQLite KB rows; only IO side effects stubbed.
        """
        monkeypatch.setattr(documents_ep.minio_client, "stat_object", MagicMock(return_value={}))
        monkeypatch.setattr(
            documents_ep.kafka_producer, "send_message", AsyncMock(return_value=True)
        )

        async def _upload(db, kb_id):
            return await documents_ep.upload_document(
                file=UploadFile(io.BytesIO(b"policy text\n"), filename="policy.txt"),
                title=None,
                description=None,
                tags=None,
                db=db,
                current_user=await db.merge(
                    User(
                        id=7,
                        username="kb-uploader",
                        email="kb-uploader@example.invalid",
                        hashed_password="not-used",
                        organization_id=1,
                    )
                ),
                knowledge_base_id=kb_id,
            )

        async with kb_db() as session:
            for bad_id in ("kb-org2", "kb-missing"):
                with pytest.raises(NotFoundError, match="知识库不存在"):
                    await _upload(session, bad_id)
            # No Document row may be left behind by the rejected uploads.
            rows = (await session.execute(select(Document))).scalars().all()
            assert {row.filename for row in rows} == {
                "doc-org1.txt",
                "doc-org1-null.txt",
                "doc-org2.txt",
            }

            result = await _upload(session, "kb-org1")
            assert result["success"] is True
            new_doc = (
                await session.execute(select(Document).where(Document.id == result["data"]["id"]))
            ).scalar_one()
            assert new_doc.organization_id == 1
            assert new_doc.knowledge_base_id == "kb-org1"


class TestExactCacheGateForKbScope:
    @pytest.mark.asyncio
    async def test_kb_scoped_read_is_scoped_and_does_not_borrow_org_wide(self, monkeypatch):
        """Mutations: drop `knowledge_base_id` from the exact-cache read or write
        scope -> the KB query hits the pre-seeded org-wide entry (retriever not
        called, wrong document) or the unfiltered query reads the KB entry;
        assertions on results/retrieval count turn red.

        No viewer => acl_enabled False, isolating the KB scope.
        """
        monkeypatch.setattr(settings, "RAG_ENABLE_RERANKER", False)
        pipeline = RAGPipeline()
        pipeline.cache = _MemoryExactCache()
        session = MagicMock()
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)
        seen: dict = {}

        async def _fake_resolve(db, org_id, kb_id):
            seen["args"] = (org_id, kb_id)
            return ["doc-kb"]

        async def _fake_retrieve(*args, **kwargs):
            seen["document_ids"] = args[3] if len(args) > 3 else kwargs.get("document_ids")
            return [_approval_hit("doc-kb")], [0.1, 0.2], {}, []

        pipeline.retriever.retrieve = AsyncMock(side_effect=_fake_retrieve)
        pipeline.semantic_cache = MagicMock()
        pipeline.semantic_cache.enabled = False

        query = "kb-scope-q"
        org_wide = [_approval_hit("doc-org-wide")]
        from app.rag.cache import acl_generation

        generation = await acl_generation(1)
        await pipeline.cache.set(query, 1, 5, org_wide, acl_generation=generation)
        assert await pipeline.cache.get(query, 1, 5, acl_generation=generation) == org_wide

        with (
            patch("app.core.database.AsyncSessionLocal", return_value=session),
            patch(
                "app.rag.knowledge_base_filter.resolve_knowledge_base_document_ids",
                new=_fake_resolve,
            ),
        ):
            result_kb, _ = await pipeline.search_knowledge_base(
                query, 1, top_k=5, knowledge_base_id="kb-org1"
            )
            result_all, _ = await pipeline.search_knowledge_base(query, 1, top_k=5)
            result_kb_again, debug = await pipeline.search_knowledge_base(
                query, 1, top_k=5, knowledge_base_id="kb-org1", debug=True
            )

        assert seen["args"] == (1, "kb-org1")
        assert seen["document_ids"] == ["doc-kb"]
        assert [r["document_id"] for r in result_kb] == ["doc-kb"], (
            "KB 查询不得借用 org-wide 缓存条目"
        )
        assert [r["document_id"] for r in result_all] == ["doc-org-wide"], (
            "无过滤查询不得借到 KB 条目"
        )
        assert [r["document_id"] for r in result_kb_again] == ["doc-kb"]
        assert debug["cache_hit"] is True and debug["cache_type"] == "exact"
        assert pipeline.retriever.retrieve.await_count == 1, (
            "KB 首次 miss 后同 scope 重复查询必须命中缓存"
        )
        kb_set_keys = [key for key, _ in pipeline.cache.set_calls if key[6] == "kb-org1"]
        assert len(kb_set_keys) == 1, "KB 结果必须写回自己的 scope"

    @pytest.mark.asyncio
    async def test_kb_scoped_result_is_not_shared_with_unfiltered_or_other_kb(self, monkeypatch):
        """批次四十九：KB-A / KB-B / 无过滤各自独立的精确缓存 scope。

        同 scope 重复查询命中缓存（retrieval_calls 不增长）；任一 scope 维度
        从 key/写侧丢失 → A/B/unfiltered 互相借位，结果或 retrieval_calls 断言红。
        """
        monkeypatch.setattr(settings, "RAG_ENABLE_RERANKER", False)
        pipeline = RAGPipeline()
        pipeline.cache = _MemoryExactCache()
        session = MagicMock()
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr(pipeline.semantic_cache, "_namespace", "chat")

        retrieval_calls = 0
        scope_seen: list = []

        async def _fake_retrieve(*args, **kwargs):
            nonlocal retrieval_calls
            retrieval_calls += 1
            scope_seen.append(args[3] if len(args) > 3 else kwargs.get("document_ids"))
            ids = args[3] if len(args) > 3 else kwargs.get("document_ids")
            doc_id = "doc-org2" if ids == ["doc-org2"] else "doc-org1"
            return [_approval_hit(doc_id)], None, {}, []

        pipeline.retriever.retrieve = AsyncMock(side_effect=_fake_retrieve)

        async def _resolve(db, org_id, kb_id):
            return ["doc-org1"] if kb_id == "kb-org1" else ["doc-org2"]

        with (
            patch("app.core.database.AsyncSessionLocal", return_value=session),
            patch(
                "app.rag.knowledge_base_filter.resolve_knowledge_base_document_ids",
                new=_resolve,
            ),
        ):
            result_a, _ = await pipeline.search_knowledge_base(
                "shared q", 1, top_k=5, knowledge_base_id="kb-org1"
            )
            result_b, _ = await pipeline.search_knowledge_base(
                "shared q", 1, top_k=5, knowledge_base_id="kb-org2"
            )
            result_all, _ = await pipeline.search_knowledge_base("shared q", 1, top_k=5)
            result_a_again, debug_a = await pipeline.search_knowledge_base(
                "shared q", 1, top_k=5, knowledge_base_id="kb-org1", debug=True
            )
            result_b_again, _ = await pipeline.search_knowledge_base(
                "shared q", 1, top_k=5, knowledge_base_id="kb-org2"
            )
            result_all_again, _ = await pipeline.search_knowledge_base("shared q", 1, top_k=5)

        assert [r["document_id"] for r in result_a] == ["doc-org1"]
        assert [r["document_id"] for r in result_b] == ["doc-org2"]
        assert [r["document_id"] for r in result_all] == ["doc-org1"]
        assert [r["document_id"] for r in result_a_again] == ["doc-org1"]
        assert [r["document_id"] for r in result_b_again] == ["doc-org2"]
        assert [r["document_id"] for r in result_all_again] == ["doc-org1"]
        assert retrieval_calls == 3, "三个 scope 各检索一次；重复查询必须命中各自缓存"
        assert scope_seen == [["doc-org1"], ["doc-org2"], None]
        assert len(pipeline.cache.set_calls) == 3
        assert len(pipeline.cache.get_calls) == 6
        assert debug_a["cache_hit"] is True and debug_a["cache_type"] == "exact"

    @pytest.mark.asyncio
    async def test_kb_scoped_skips_semantic_cache_read_and_write(self, monkeypatch):
        """Mutation: remove `kb_scoped` from the semantic read/write gate ->
        semantic_cache.get / set is awaited; assertions turn red.

        批次四十九：精确缓存对 KB scope 正常读写（命中不重复检索），语义缓存
        仍按 kb_scoped 跳过。A MagicMock semantic cache exposes `enabled=True`
        so the namespace is active, and skips must be explicit.
        """
        monkeypatch.setattr(settings, "RAG_ENABLE_RERANKER", False)
        pipeline = RAGPipeline()
        pipeline.cache = _MemoryExactCache()
        session = MagicMock()
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)
        pipeline.semantic_cache = MagicMock()
        pipeline.semantic_cache.get = AsyncMock(return_value=None)
        pipeline.semantic_cache.set = AsyncMock()
        pipeline.semantic_cache.enabled = True
        # If the kb_scoped read gate is removed, the pipeline computes a vector
        # and reaches semantic_cache.get; without this stub that path would fail
        # on a real embedding call instead of deterministically hitting the spy.
        pipeline.get_embedding = AsyncMock(return_value=[0.1, 0.2])

        async def _fake_retrieve(*args, **kwargs):
            return [_approval_hit("doc-org1")], [0.1, 0.2], {}, []

        pipeline.retriever.retrieve = AsyncMock(side_effect=_fake_retrieve)
        with (
            patch("app.core.database.AsyncSessionLocal", return_value=session),
            patch(
                "app.rag.knowledge_base_filter.resolve_knowledge_base_document_ids",
                new=AsyncMock(return_value=None),
            ),
        ):
            result, _ = await pipeline.search_knowledge_base(
                "semantic q", 1, top_k=5, knowledge_base_id="kb-org1"
            )
            result_again, debug = await pipeline.search_knowledge_base(
                "semantic q", 1, top_k=5, knowledge_base_id="kb-org1", debug=True
            )

        assert [r["document_id"] for r in result] == ["doc-org1"]
        assert [r["document_id"] for r in result_again] == ["doc-org1"]
        pipeline.semantic_cache.get.assert_not_awaited()
        pipeline.semantic_cache.set.assert_not_awaited()
        assert len(pipeline.cache.get_calls) == 2
        assert len(pipeline.cache.set_calls) == 1
        assert debug["cache_hit"] is True
        assert pipeline.retriever.retrieve.await_count == 1, "同 KB scope 重复查询命中精确缓存"


class TestOrganizationDeletionGuardsKnowledgeBases:
    @pytest.mark.asyncio
    async def test_kb_only_org_delete_raises_conflict_with_kb_count(self):
        """Mutation: remove ("知识库", KnowledgeBase) from
        organization_service._ATTACHED_DATA_MODELS -> the delete proceeds past
        the attachment check and no ConflictError is raised; assertion turns red.
        The message must name "知识库 1 条" so operators know what to migrate.
        """
        engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        try:
            maker = async_sessionmaker(engine, expire_on_commit=False)
            async with maker() as session:
                session.add_all(
                    [
                        Organization(id=1, name="kb-only-org", owner_id=7),
                        KnowledgeBase(id="kb-only", organization_id=1, name="Only KB"),
                    ]
                )
                await session.commit()
                with pytest.raises(ConflictError, match="知识库 1 条"):
                    await organization_service.delete_organization_thoroughly(session, 1)
                assert await session.get(Organization, 1) is not None
        finally:
            await engine.dispose()


class TestDeleteUnlinkCrossOrg:
    @pytest.mark.asyncio
    async def test_delete_does_not_unlink_org2_document_referencing_org1_kb(self, kb_db):
        """Mutation: remove `Document.organization_id == organization_id` from
        service.delete's UPDATE at line 161 -> doc-org2.knowledge_base_id becomes
        None; the assertion `== "kb-org1"` turns red.
        """
        async with kb_db() as session:
            await knowledge_base_service.delete(session, 1, "kb-org1")
            by_id = {
                row.id: row for row in (await session.execute(select(Document))).scalars().all()
            }
            assert by_id["doc-org1"].knowledge_base_id is None
            assert by_id["doc-org2"].knowledge_base_id == "kb-org1"
            assert by_id["doc-org1-null"].knowledge_base_id is None
            with pytest.raises(NotFoundError):
                await knowledge_base_service.get(session, 1, "kb-org1")


class TestMigration033StaticShape:
    @classmethod
    def _module(cls):
        path = _BACKEND / "alembic" / "versions" / "033_knowledge_base.py"
        spec = importlib.util.spec_from_file_location("kb033_hardening", path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module, path.read_text(encoding="utf-8")

    def test_revision_chain_and_object_names(self):
        module, source = self._module()
        assert module.revision == "033_knowledge_base"
        assert module.down_revision == "032_review_rule_snapshot"
        assert module.TABLE == "knowledge_bases"
        assert module.DOC_TABLE == "documents"
        assert module.COLUMN == "knowledge_base_id"
        assert module.INDEX == "ix_documents_knowledge_base_id"
        assert module.FK == "fk_documents_knowledge_base_id_knowledge_bases"

    def test_kb_org_fk_and_nullable_document_column(self):
        module, source = self._module()
        assert 'sa.ForeignKey("organizations.id")' in source
        assert '"created_by",' in source and 'sa.ForeignKey("users.id")' in source
        # Both real DDL and ORM metadata must keep the column nullable: NULL is
        # the legacy "all documents in org" semantics, never an implicit KB.
        assert module.upgrade is not None
        assert "nullable=True" in source
        from app.models.document import Document as DocumentModel

        assert DocumentModel.__table__.c.knowledge_base_id.nullable is True

    def test_doc_kb_index_and_mysql_only_fk(self):
        _, source = self._module()
        assert "op.create_index(INDEX, DOC_TABLE, [COLUMN])" in source
        assert "if not _is_sqlite() and FK not in _foreign_keys(DOC_TABLE):" in source
        assert 'op.create_foreign_key(FK, DOC_TABLE, TABLE, [COLUMN], ["id"])' in source

    def test_orm_kb_index_matches_migration(self):
        """create_all 与 alembic 路径的 KB 索引必须同形。

        变异点：把 KnowledgeBase.organization_id 改回 index=True（生成
        ix_knowledge_bases_organization_id）或删掉复合 Index，本用例红。
        """
        module, source = self._module()
        from app.models.knowledge_base import KnowledgeBase

        orm_indexes = {
            idx.name: tuple(col.name for col in idx.columns)
            for idx in KnowledgeBase.__table__.indexes
        }
        assert orm_indexes[module.KB_ORG_INDEX] == ("organization_id", "created_at")
        assert "ix_knowledge_bases_organization_id" not in orm_indexes
        assert 'op.create_index(KB_ORG_INDEX, TABLE, ["organization_id", "created_at"])' in source

    def test_downgrade_drops_doc_objects_before_kb_table(self):
        """Static order assertion: SQLite cannot ALTER DROP FK, but the
        downgrade must still drop constraint -> document index -> column ->
        KB table in that order on MySQL. Mutation = moving `op.drop_table(TABLE)`
        above the document-column block -> red.
        """
        _, source = self._module()
        downgrade = source.split("def downgrade() -> None:", 1)[1]
        positions = [
            downgrade.index("op.drop_constraint(FK, DOC_TABLE"),
            downgrade.index("op.drop_index(INDEX, table_name=DOC_TABLE)"),
            downgrade.index("op.drop_column(DOC_TABLE, COLUMN)"),
            downgrade.index("op.drop_table(TABLE)"),
        ]
        assert positions == sorted(positions)
        # MySQL 外键需要 (organization_id, created_at) 索引的左前缀；单独删该
        # 索引会触发 1553，必须随 drop_table 一起删除。
        assert "op.drop_index(KB_ORG_INDEX, table_name=TABLE)" not in downgrade


class TestSchemaBlankKnowledgeBaseId:
    @pytest.mark.parametrize("bad", ["", "   ", "\t\n"])
    def test_blank_kb_id_rejected_not_coerced_to_none(self, bad):
        """Mutation: delete the validator at knowledge.py:74-80 -> blank string
        becomes the stripped '' and `pytest.raises(ValidationError)` turns red;
        without stripping, '' would silently disable the KB filter.
        """
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            KnowledgeSearchRequest(query="q", organization_id=1, knowledge_base_id=bad)

    def test_whitespace_padded_id_is_trimmed_not_blanked(self):
        req = KnowledgeSearchRequest(query="q", organization_id=1, knowledge_base_id="  kb-1  ")
        assert req.knowledge_base_id == "kb-1"


class TestSearchEndpointKbPropagation:
    @pytest.mark.asyncio
    async def test_search_passes_kb_id_to_service(self, monkeypatch):
        """Mutation: drop `knowledge_base_id=request.knowledge_base_id` at
        knowledge.py:321 -> spy receives None; `assert kwargs[...]` turns red.
        Direct endpoint call with a service spy, no external services.
        """
        seen: dict = {}

        async def _spy(**kwargs):
            seen.update(kwargs)
            return [], None

        monkeypatch.setattr(
            knowledge_ep,
            "knowledge_service",
            SimpleNamespace(search_knowledge_with_meta=AsyncMock(side_effect=_spy)),
        )
        monkeypatch.setattr(
            knowledge_ep.organization_settings_service,
            "resolve_retrieval_top_k",
            AsyncMock(return_value=7),
        )
        monkeypatch.setattr(knowledge_ep, "require_organization", AsyncMock(return_value=1))
        monkeypatch.setattr(
            knowledge_ep, "_diagnose_empty_results", AsyncMock(return_value=("ok", 1))
        )

        request = KnowledgeSearchRequest(
            query="q",
            organization_id=1,
            knowledge_base_id="kb-org1",
            top_k=5,
        )
        await knowledge_ep.search_knowledge(
            request=request,
            current_user=SimpleNamespace(id=42, organization_id=1, is_superuser=False),
            db=MagicMock(),
        )

        assert seen["knowledge_base_id"] == "kb-org1"
        assert seen["viewer_user_id"] == 42
        assert seen["organization_id"] == 1
        assert seen["top_k"] == 5


class TestViewerZeroWithKbFilter:
    @pytest.mark.asyncio
    async def test_viewer_zero_remains_scoped_with_kb_filter(self, kb_db, monkeypatch):
        """Mutation A: `acl_enabled = bool(viewer_user_id)` -> 0 treated as no
        viewer, `get_blocked_document_ids` never called; assertion on blocked
        turns red. Mutation B: cache key drops the viewer fingerprint -> viewer 0
        shares the no-viewer scope; the fingerprint assertion turns red.
        """
        assert _viewer_segment(0, "r1") != _viewer_segment(None, "r1")

        monkeypatch.setattr(settings, "RAG_ENABLE_RERANKER", False)
        pipeline = RAGPipeline()
        pipeline.cache = _MemoryExactCache()
        session = MagicMock()
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)
        blocked_calls: list = []

        async def _fake_blocked(db, org_id, viewer_id):
            blocked_calls.append((org_id, viewer_id))
            return []

        async def _fake_fingerprint(_db, _org, _viewer, _generation):
            return "fp-viewer-0"

        async def _fake_generation(_org):
            return 0

        monkeypatch.setattr("app.services.document_acl.viewer_acl_fingerprint", _fake_fingerprint)
        monkeypatch.setattr("app.rag.cache.acl_generation", _fake_generation)
        seen: dict = {}

        async def _fake_retrieve(*args, **kwargs):
            seen.update(kwargs)
            seen["document_ids"] = args[3] if len(args) > 3 else kwargs.get("document_ids")
            return [], [], None, []

        pipeline.retriever.retrieve = AsyncMock(side_effect=_fake_retrieve)
        with (
            patch("app.core.database.AsyncSessionLocal", return_value=session),
            patch(
                "app.services.document_acl.get_blocked_document_ids",
                new=_fake_blocked,
            ),
            patch(
                "app.rag.knowledge_base_filter.resolve_knowledge_base_document_ids",
                new=AsyncMock(return_value=["doc-org1"]),
            ),
        ):
            await pipeline.search_knowledge_base(
                "q", 1, top_k=5, knowledge_base_id="kb-org1", viewer_user_id=0
            )

        assert blocked_calls == [(1, 0)]
        assert seen["blocked_document_ids"] == []
        assert seen["document_ids"] == ["doc-org1"]
        assert "knowledge_base_id" not in seen
        assert "acl_principals" not in seen
        assert "viewer_user_id" not in seen
        assert pipeline.cache.get_calls, "viewer 0 的 scoped 查询要走 reader cache"
        assert pipeline.cache.set_calls
        # _MemoryExactCache key index 7 = viewer_acl_fingerprint.
        assert all(key[7] == "fp-viewer-0" for key, _ in pipeline.cache.set_calls)
        assert all(key[7] is not None for key in pipeline.cache.get_calls)


class TestInPlaceKbFilterAndGraphParity:
    @pytest.mark.asyncio
    async def test_in_place_kb_filter_breaks_10k_scan_limit_and_enforces_org_isolation(
        self, kb_db, monkeypatch
    ):
        """ES_IN_PLACE_KB_FILTER_ENABLED=True 时不再扫 documents 表拼 10k terms。"""
        from app.rag.errors import RetrievalUnavailableError
        from app.rag.knowledge_base_filter import verify_knowledge_base_exists
        from app.rag.retriever import build_retrieval_filters

        monkeypatch.setattr(settings, "ES_IN_PLACE_KB_FILTER_ENABLED", True)
        monkeypatch.setattr(settings, "RAG_ENABLE_RERANKER", False)

        # build_retrieval_filters emits term(knowledge_base_id) without document_id terms
        filters = build_retrieval_filters(1, knowledge_base_id="kb-org1")
        assert {"term": {"knowledge_base_id": "kb-org1"}} in filters
        assert not any("terms" in f and "document_id" in f["terms"] for f in filters)

        pipeline = RAGPipeline()
        pipeline.cache = _MemoryExactCache()
        seen: dict = {}

        async def _fake_retrieve(*args, **kwargs):
            seen.update(kwargs)
            seen["document_ids"] = args[3] if len(args) > 3 else kwargs.get("document_ids")
            return [], [], None, []

        pipeline.retriever.retrieve = AsyncMock(side_effect=_fake_retrieve)

        with (
            patch("app.core.database.AsyncSessionLocal", side_effect=lambda: kb_db()),
            patch(
                "app.rag.knowledge_base_filter.resolve_knowledge_base_document_ids",
                new=AsyncMock(side_effect=AssertionError("must not scan documents table")),
            ),
        ):
            await pipeline.search_knowledge_base(
                "q", 1, top_k=5, knowledge_base_id="kb-org1", debug=True
            )
            assert seen["knowledge_base_id"] == "kb-org1"
            assert seen["document_ids"] is None

            # Foreign-org / missing KB early-returns [] without calling retrieve
            pipeline.retriever.retrieve.reset_mock()
            res_foreign, dbg_foreign = await pipeline.search_knowledge_base(
                "q", 1, top_k=5, knowledge_base_id="kb-org2", debug=True
            )
            assert res_foreign == []
            assert dbg_foreign["knowledge_base_filter"]["matched_document_ids"] == []
            pipeline.retriever.retrieve.assert_not_awaited()

        # DB failure in verify_knowledge_base_exists fails closed
        broken_db = AsyncMock()
        broken_db.execute = AsyncMock(side_effect=RuntimeError("db down"))
        with pytest.raises(RetrievalUnavailableError):
            await verify_knowledge_base_exists(broken_db, 1, "kb-org1")

    @pytest.mark.asyncio
    async def test_kb_delete_syncs_es_in_place_field(self, kb_db, monkeypatch):
        """ES_IN_PLACE_KB_FILTER_ENABLED=True 时删 KB 必须在 flush 后、提交前严格同步 ES，冲突/失败回滚。"""
        from app.exceptions import AppError

        monkeypatch.setattr(settings, "ES_IN_PLACE_KB_FILTER_ENABLED", True)

        events: list[str] = []

        async def _fake_update(**kwargs):
            events.append("es_sync")
            return {"updated": 1, "failures": [], "timed_out": False, "version_conflicts": 0}

        update_mock = AsyncMock(side_effect=_fake_update)
        with (
            patch(
                "app.core.elasticsearch.ElasticsearchTools.update_documents_by_query", update_mock
            ),
            patch("app.rag.cache.clear_all_for_org", AsyncMock(return_value=1)),
        ):
            async with kb_db() as session:
                real_flush = session.flush

                async def _tracked_flush(*args, **kwargs):
                    events.append("flush")
                    return await real_flush(*args, **kwargs)

                session.flush = _tracked_flush
                await knowledge_base_service.delete(session, 1, "kb-org1")
        update_mock.assert_awaited_once()
        assert events.index("flush") < events.index("es_sync")
        assert update_mock.await_args.kwargs["conflicts"] == "abort"
        assert update_mock.await_args.kwargs["script"] == {
            "source": "ctx._source.knowledge_base_id = null"
        }
        call_query = update_mock.await_args.kwargs["query"]
        assert {"term": {"organization_id": "1"}} in call_query["bool"]["filter"]
        assert {"term": {"knowledge_base_id": "kb-org1"}} in call_query["bool"]["filter"]

        # ES exception rolls back DB delete and raises AppError
        with patch(
            "app.core.elasticsearch.ElasticsearchTools.update_documents_by_query",
            AsyncMock(side_effect=RuntimeError("es down")),
        ):
            async with kb_db() as session:
                with pytest.raises(AppError):
                    await knowledge_base_service.delete(session, 2, "kb-org2")
                still_there = (
                    await session.execute(
                        select(KnowledgeBase).where(KnowledgeBase.id == "kb-org2")
                    )
                ).scalar_one_or_none()
                assert still_there is not None

        # HTTP 200 with version_conflicts > 0 must also raise AppError and roll back DB delete
        with patch(
            "app.core.elasticsearch.ElasticsearchTools.update_documents_by_query",
            AsyncMock(
                return_value={
                    "updated": 1,
                    "failures": [],
                    "timed_out": False,
                    "version_conflicts": 1,
                }
            ),
        ):
            async with kb_db() as session:
                with pytest.raises(AppError):
                    await knowledge_base_service.delete(session, 2, "kb-org2")
                still_there = (
                    await session.execute(
                        select(KnowledgeBase).where(KnowledgeBase.id == "kb-org2")
                    )
                ).scalar_one_or_none()
                assert still_there is not None

    @pytest.mark.asyncio
    async def test_graph_retriever_respects_in_place_kb_and_viewer_acl(self, kb_db, monkeypatch):
        """GraphRetriever 与 visible_entity_ids 按 KB、ACL 授权、visibility=None 与 viewer=0 严格过滤。"""
        from app.models.document import DocumentAcl, DocumentChunk
        from app.models.graph import GraphEntity, GraphEntityMention, GraphRelation
        from app.rag.graph_retriever import GraphRetriever
        from app.rag.graph_visibility import visible_entity_ids

        monkeypatch.setattr(settings, "GRAPH_RAG_ENABLED", True)
        monkeypatch.setattr(settings, "GRAPH_RAG_MIN_CONFIDENCE", 0.1)

        async with kb_db() as session:
            # kb-org1 doc (org-visible) + private doc in kb-org1 owned by user 7 (granted to user 55)
            # + doc with visibility=None in kb-org1 + doc in kb-org1b
            session.add(
                User(
                    id=55,
                    username="kb-acl-grantee",
                    email="kb-acl-grantee@example.invalid",
                    hashed_password="not-used",
                    organization_id=1,
                )
            )
            session.add(KnowledgeBase(id="kb-org1b", organization_id=1, name="Org1 KB B"))
            session.add(
                Document(
                    id="doc-priv",
                    filename="priv.txt",
                    title="priv",
                    file_path="1/priv.txt",
                    file_size=1,
                    file_type=DocumentType.TXT,
                    status=DocumentStatus.INDEXED,
                    organization_id=1,
                    uploaded_by=7,
                    knowledge_base_id="kb-org1",
                    visibility=DocumentVisibility.PRIVATE,
                )
            )
            session.add(
                Document(
                    id="doc-null-vis",
                    filename="null_vis.txt",
                    title="null_vis",
                    file_path="1/null_vis.txt",
                    file_size=1,
                    file_type=DocumentType.TXT,
                    status=DocumentStatus.INDEXED,
                    organization_id=1,
                    uploaded_by=7,
                    knowledge_base_id="kb-org1",
                    visibility=None,
                )
            )
            session.add(_doc("doc-kb-b", 1, "kb-org1b"))
            await session.flush()
            session.add(
                DocumentAcl(
                    id="acl-doc-priv-55",
                    document_id="doc-priv",
                    subject_type="user",
                    subject_id=55,
                )
            )
            # Group ACL row colliding with viewer user_id=99 must NOT grant access
            session.add(
                DocumentAcl(
                    id="acl-doc-priv-grp-99",
                    document_id="doc-priv",
                    subject_type="group",
                    subject_id=99,
                )
            )
            session.add_all(
                [
                    DocumentChunk(
                        id="c-pub",
                        document_id="doc-org1",
                        chunk_index=0,
                        chunk_text="alpha links beta",
                        original_text="alpha links beta",
                        chunk_length=16,
                        meta_data={"text_provenance": PARSER_ORIGINAL},
                    ),
                    DocumentChunk(
                        id="c-priv",
                        document_id="doc-priv",
                        chunk_index=0,
                        chunk_text="alpha secret gamma beta-priv",
                        original_text="alpha secret gamma beta-priv",
                        chunk_length=28,
                        meta_data={"text_provenance": PARSER_ORIGINAL},
                    ),
                    DocumentChunk(
                        id="c-null-vis",
                        document_id="doc-null-vis",
                        chunk_index=0,
                        chunk_text="alpha legacy epsilon",
                        original_text="alpha legacy epsilon",
                        chunk_length=20,
                        meta_data={"text_provenance": PARSER_ORIGINAL},
                    ),
                    DocumentChunk(
                        id="c-kbb",
                        document_id="doc-kb-b",
                        chunk_index=0,
                        chunk_text="alpha other delta beta-kbb",
                        original_text="alpha other delta beta-kbb",
                        chunk_length=26,
                        meta_data={"text_provenance": PARSER_ORIGINAL},
                    ),
                ]
            )
            e_alpha = GraphEntity(
                id=101,
                organization_id=1,
                canonical_name="Alpha",
                normalized_name="alpha",
                entity_type="ORG",
                aliases=[],
            )
            e_beta = GraphEntity(
                id=102,
                organization_id=1,
                canonical_name="Beta",
                normalized_name="beta",
                entity_type="ORG",
                aliases=[],
            )
            e_gamma = GraphEntity(
                id=103,
                organization_id=1,
                canonical_name="Gamma",
                normalized_name="gamma",
                entity_type="ORG",
                aliases=[],
            )
            e_delta = GraphEntity(
                id=104,
                organization_id=1,
                canonical_name="Delta",
                normalized_name="delta",
                entity_type="ORG",
                aliases=[],
            )
            e_epsilon = GraphEntity(
                id=105,
                organization_id=1,
                canonical_name="Epsilon",
                normalized_name="epsilon",
                entity_type="ORG",
                aliases=[],
            )
            session.add_all([e_alpha, e_beta, e_gamma, e_delta, e_epsilon])
            await session.flush()
            m_pub = GraphEntityMention(
                id=201,
                organization_id=1,
                entity_id=102,
                document_id="doc-org1",
                chunk_id="c-pub",
                quote="beta",
                confidence=0.9,
            )
            m_pub_a = GraphEntityMention(
                id=202,
                organization_id=1,
                entity_id=101,
                document_id="doc-org1",
                chunk_id="c-pub",
                quote="alpha",
                confidence=0.9,
            )
            m_priv = GraphEntityMention(
                id=203,
                organization_id=1,
                entity_id=103,
                document_id="doc-priv",
                chunk_id="c-priv",
                quote="gamma",
                confidence=0.9,
            )
            m_kbb = GraphEntityMention(
                id=204,
                organization_id=1,
                entity_id=104,
                document_id="doc-kb-b",
                chunk_id="c-kbb",
                quote="delta",
                confidence=0.9,
            )
            # Query 3 traps: visible entity e_beta (102) mentioned in private doc & other KB
            m_beta_priv = GraphEntityMention(
                id=205,
                organization_id=1,
                entity_id=102,
                document_id="doc-priv",
                chunk_id="c-priv",
                quote="beta-priv",
                confidence=0.9,
            )
            m_beta_kbb = GraphEntityMention(
                id=206,
                organization_id=1,
                entity_id=102,
                document_id="doc-kb-b",
                chunk_id="c-kbb",
                quote="beta-kbb",
                confidence=0.9,
            )
            m_null_vis = GraphEntityMention(
                id=207,
                organization_id=1,
                entity_id=105,
                document_id="doc-null-vis",
                chunk_id="c-null-vis",
                quote="epsilon",
                confidence=0.9,
            )
            session.add_all([m_pub, m_pub_a, m_priv, m_kbb, m_beta_priv, m_beta_kbb, m_null_vis])
            await session.flush()
            session.add_all(
                [
                    GraphRelation(
                        id=301,
                        organization_id=1,
                        source_entity_id=101,
                        target_entity_id=102,
                        relation_type="REL",
                        weight=1.0,
                        evidence_mention_id=201,
                    ),
                    GraphRelation(
                        id=302,
                        organization_id=1,
                        source_entity_id=101,
                        target_entity_id=103,
                        relation_type="REL",
                        weight=1.0,
                        evidence_mention_id=203,
                    ),
                    GraphRelation(
                        id=303,
                        organization_id=1,
                        source_entity_id=101,
                        target_entity_id=104,
                        relation_type="REL",
                        weight=1.0,
                        evidence_mention_id=204,
                    ),
                    # Query 2 traps: higher weights than 301 so they SHADOW 301 if Query 2
                    # KB/ACL filters are removed (prevents lower-ID public edge from masking bugs).
                    GraphRelation(
                        id=304,
                        organization_id=1,
                        source_entity_id=101,
                        target_entity_id=102,
                        relation_type="SECRET_REL",
                        weight=5.0,
                        evidence_mention_id=205,
                    ),
                    GraphRelation(
                        id=305,
                        organization_id=1,
                        source_entity_id=101,
                        target_entity_id=102,
                        relation_type="OTHER_KB_REL",
                        weight=4.0,
                        evidence_mention_id=206,
                    ),
                    GraphRelation(
                        id=306,
                        organization_id=1,
                        source_entity_id=101,
                        target_entity_id=105,
                        relation_type="LEGACY_REL",
                        weight=1.0,
                        evidence_mention_id=207,
                    ),
                ]
            )
            await session.commit()

            # Viewer 99 (unauthorized for doc-priv; colliding group row ignored) in kb-org1 sees Alpha/Beta/Epsilon
            vis_99 = await visible_entity_ids(
                session, 1, knowledge_base_id="kb-org1", viewer_user_id=99
            )
            assert vis_99 == {101, 102, 105}

            # Viewer 0 (falsy int, must NOT be treated as None) gets same restriction as viewer 99
            vis_0 = await visible_entity_ids(
                session, 1, knowledge_base_id="kb-org1", viewer_user_id=0
            )
            assert vis_0 == {101, 102, 105}

            # ACL grantee 55 and owner 7 in kb-org1 see Alpha/Beta/Gamma/Epsilon (NOT Delta from kb-org1b)
            vis_55 = await visible_entity_ids(
                session, 1, knowledge_base_id="kb-org1", viewer_user_id=55
            )
            assert vis_55 == {101, 102, 103, 105}
            vis_7 = await visible_entity_ids(
                session, 1, knowledge_base_id="kb-org1", viewer_user_id=7
            )
            assert vis_7 == {101, 102, 103, 105}

        retriever = GraphRetriever(session_factory=kb_db)
        res_99 = await retriever.retrieve(
            "Alpha",
            1,
            blocked_document_ids=[],
            knowledge_base_id="kb-org1",
            viewer_user_id=99,
        )
        assert {h["_source"]["document_id"] for h in res_99.hits} == {"doc-org1", "doc-null-vis"}
        hits_text_99 = " ".join(str(h) for h in res_99.hits)
        assert "SECRET_REL" not in hits_text_99
        assert "OTHER_KB_REL" not in hits_text_99
        assert "beta-priv" not in hits_text_99
        assert "beta-kbb" not in hits_text_99
        assert "SECRET_REL" not in str(res_99.seeds)
        assert "OTHER_KB_REL" not in str(res_99.seeds)

        res_0 = await retriever.retrieve(
            "Alpha",
            1,
            blocked_document_ids=[],
            knowledge_base_id="kb-org1",
            viewer_user_id=0,
        )
        assert {h["_source"]["document_id"] for h in res_0.hits} == {"doc-org1", "doc-null-vis"}
        hits_text_0 = " ".join(str(h) for h in res_0.hits)
        assert "SECRET_REL" not in hits_text_0
        assert "OTHER_KB_REL" not in hits_text_0
        assert "SECRET_REL" not in str(res_0.seeds)
        assert "OTHER_KB_REL" not in str(res_0.seeds)

        res_55 = await retriever.retrieve(
            "Alpha",
            1,
            blocked_document_ids=[],
            knowledge_base_id="kb-org1",
            viewer_user_id=55,
        )
        assert {h["_source"]["document_id"] for h in res_55.hits} == {
            "doc-org1",
            "doc-priv",
            "doc-null-vis",
        }

    @pytest.mark.asyncio
    async def test_hybrid_retriever_forwards_in_place_filters_and_graph_args(self, monkeypatch):
        """HybridRetriever.retrieve 必须把 KB/ACL filter 注入关键词与向量臂，并向 GraphRetriever 透传 viewer=0。"""
        from app.rag.graph_retriever import GraphArmResult
        from app.rag.retriever import HybridRetriever

        monkeypatch.setattr(settings, "GRAPH_RAG_ENABLED", True)

        fake_graph = MagicMock()
        fake_graph.retrieve = AsyncMock(return_value=GraphArmResult())
        retriever = HybridRetriever(graph_retriever=fake_graph)

        captured_kw: dict = {}
        captured_vec: dict = {}

        async def _fake_kw(query, filters, candidate_size, **kwargs):
            captured_kw["filters"] = filters
            return []

        async def _fake_vec(query, filters, candidate_size, **kwargs):
            captured_vec["filters"] = filters
            return [], [0.1, 0.2], None

        with (
            patch.object(retriever, "_keyword_hits", side_effect=_fake_kw),
            patch.object(retriever, "_vector_hits", side_effect=_fake_vec),
        ):
            await retriever.retrieve(
                "alpha",
                1,
                top_k=5,
                search_mode="hybrid",
                knowledge_base_id="kb-1",
                acl_principals=["org:1", "user:0"],
                viewer_user_id=0,
            )

        for arm_filters in (captured_kw["filters"], captured_vec["filters"]):
            assert {"term": {"knowledge_base_id": "kb-1"}} in arm_filters
            assert {"terms": {"acl_principals": ["org:1", "user:0"]}} in arm_filters

        fake_graph.retrieve.assert_awaited_once()
        assert fake_graph.retrieve.await_args.kwargs["knowledge_base_id"] == "kb-1"
        assert fake_graph.retrieve.await_args.kwargs["viewer_user_id"] == 0
