"""批次八十四：per-KB 切块配置（校验/默认兼容/CRUD/API/入库接线）。

变异点：
- 放宽 overlap >= size 或未知 strategy → 校验用例红；
- 默认值偏离 lexical_hash/1200/0/2400 → 默认兼容用例红；
- KB 服务/端点漏传切块字段或未合并旧值校验 → 持久化/局部更新用例红；
- worker 忽略 KB 配置 / parser 忽略 chunk_config → 接线判别用例红。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — 注册全部表
import app.worker.doc_processor as doc_processor_mod
from app.api.v1.endpoints import knowledge_bases as kb_endpoints
from app.core.database import Base
from app.exceptions import NotFoundError
from app.exceptions import ValidationError as AppValidationError
from app.models.knowledge_base import KnowledgeBase
from app.rag.chunk_config import (
    DEFAULT_CHUNK_OVERLAP,
    DEFAULT_CHUNK_SIZE,
    DEFAULT_CHUNK_STRATEGY,
    DEFAULT_PARENT_CHUNK_SIZE,
    ChunkConfig,
    resolve_chunk_config,
    resolve_kb_chunk_config,
    validate_chunk_config,
)
from app.schemas.knowledge_base import KnowledgeBaseCreate, KnowledgeBaseUpdate
from app.services.document_parser import DocumentParser
from app.services.knowledge_base_service import knowledge_base_service
from app.worker.doc_processor import DocumentProcessor


@pytest.fixture
async def kb_db():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    yield maker
    await engine.dispose()


class TestChunkConfigValidation:
    def test_defaults_preserve_historical_behavior(self):
        cfg = validate_chunk_config()
        assert cfg.strategy == "lexical_hash" == DEFAULT_CHUNK_STRATEGY
        assert cfg.chunk_size == 1200 == DEFAULT_CHUNK_SIZE
        assert cfg.chunk_overlap == 0 == DEFAULT_CHUNK_OVERLAP
        assert cfg.parent_chunk_size == 2400 == DEFAULT_PARENT_CHUNK_SIZE
        assert resolve_chunk_config(None) == cfg
        assert resolve_kb_chunk_config(None) == cfg
        # None / 缺失字段一律回退默认值（旧 KB / 组织级文档行为不变）。
        assert resolve_chunk_config({}) == cfg
        assert (
            resolve_chunk_config(
                {
                    "strategy": None,
                    "chunk_size": None,
                    "chunk_overlap": None,
                    "parent_chunk_size": None,
                }
            )
            == cfg
        )

    @pytest.mark.parametrize("strategy", ["fixed", "clause", "lexical_hash", "qa", "parent_child"])
    def test_all_strategies_accepted(self, strategy):
        cfg = validate_chunk_config(strategy=strategy, chunk_size=600, parent_chunk_size=2400)
        assert cfg.strategy == strategy

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"strategy": "semantic_magic"},
            {"strategy": ""},
            {"chunk_size": 99},
            {"chunk_size": 4001},
            {"chunk_overlap": -1},
            {"chunk_overlap": 1200},  # overlap == size
            {"chunk_overlap": 1500, "chunk_size": 1200},  # overlap > size
            {"chunk_overlap": 100, "chunk_size": 100},  # overlap == size (boundary)
            {"parent_chunk_size": 199},
            {"parent_chunk_size": 8001},
            {"strategy": "parent_child", "chunk_size": 600, "parent_chunk_size": 600},
            {"strategy": "parent_child", "chunk_size": 900, "parent_chunk_size": 600},
            {"chunk_size": True},
            {"chunk_overlap": "abc"},
        ],
    )
    def test_invalid_values_rejected(self, kwargs):
        with pytest.raises(ValueError):
            validate_chunk_config(**kwargs)

    def test_overlap_boundary_accepted_when_strictly_smaller(self):
        cfg = validate_chunk_config(strategy="fixed", chunk_size=100, chunk_overlap=99)
        assert cfg.chunk_overlap == 99 and cfg.chunk_size == 100

    def test_parent_child_requires_larger_parent(self):
        cfg = validate_chunk_config(
            strategy="parent_child", chunk_size=600, chunk_overlap=50, parent_chunk_size=2400
        )
        assert cfg.parent_chunk_size > cfg.chunk_size

    def test_resolve_from_object_and_mapping(self):
        row = SimpleNamespace(
            chunk_strategy="qa", chunk_size=800, chunk_overlap=40, parent_chunk_size=2400
        )
        assert resolve_kb_chunk_config(row) == ChunkConfig("qa", 800, 40, 2400)
        assert resolve_chunk_config({"strategy": "fixed", "chunk_size": 500}) == ChunkConfig(
            "fixed", 500, 0, 2400
        )


class TestKnowledgeBaseSchemaAndService:
    def test_schema_rejects_invalid_strategy_and_ranges(self):
        with pytest.raises(ValidationError):
            KnowledgeBaseCreate(name="kb", chunk_strategy="nope")
        with pytest.raises(ValidationError):
            KnowledgeBaseCreate(name="kb", chunk_size=50)
        with pytest.raises(ValidationError):
            KnowledgeBaseCreate(name="kb", chunk_overlap=-1)
        with pytest.raises(ValidationError):
            KnowledgeBaseCreate(name="kb", parent_chunk_size=10)
        # bool 不得被宽松强转为 1/0（chunk_overlap=true -> 1 必须拒绝）。
        for field in ("chunk_size", "chunk_overlap", "parent_chunk_size"):
            with pytest.raises(ValidationError):
                KnowledgeBaseCreate(name="kb", **{field: True})
            with pytest.raises(ValidationError):
                KnowledgeBaseUpdate(**{field: False})
        payload = KnowledgeBaseCreate(
            name="kb",
            chunk_strategy="parent_child",
            chunk_size=600,
            chunk_overlap=50,
            parent_chunk_size=2400,
        )
        assert payload.chunk_strategy == "parent_child"
        assert KnowledgeBaseUpdate(name="x").chunk_strategy is None

    @pytest.mark.asyncio
    async def test_service_create_and_update_persist_and_validate(self, kb_db):
        async with kb_db() as session:
            kb = await knowledge_base_service.create(
                session,
                1,
                name="PC",
                chunk_strategy="parent_child",
                chunk_size=600,
                chunk_overlap=50,
                parent_chunk_size=2400,
            )
            assert (kb.chunk_strategy, kb.chunk_size, kb.chunk_overlap, kb.parent_chunk_size) == (
                "parent_child",
                600,
                50,
                2400,
            )

            # 局部更新：只改 size 时 overlap 仍与旧值合并校验。
            kb2 = await knowledge_base_service.update(session, 1, kb.id, chunk_size=700)
            assert kb2.chunk_size == 700 and kb2.chunk_overlap == 50
            with pytest.raises(AppValidationError):
                await knowledge_base_service.update(session, 1, kb.id, chunk_overlap=700)
            with pytest.raises(AppValidationError):
                await knowledge_base_service.update(
                    session, 1, kb.id, chunk_strategy="parent_child", chunk_size=2500
                )
            # 合并合法值：同时把 parent 提到 1200 才允许 chunk_size=900。
            kb3 = await knowledge_base_service.update(
                session, 1, kb.id, chunk_size=900, parent_chunk_size=1200
            )
            assert kb3.chunk_size == 900 and kb3.parent_chunk_size == 1200
            # 失败更新不得写入部分字段。
            assert (await knowledge_base_service.get(session, 1, kb.id)).chunk_overlap == 50

    @pytest.mark.asyncio
    async def test_service_create_rejects_invalid_config(self, kb_db):
        async with kb_db() as session:
            with pytest.raises(AppValidationError):
                await knowledge_base_service.create(
                    session,
                    1,
                    name="bad",
                    chunk_strategy="fixed",
                    chunk_size=400,
                    chunk_overlap=400,
                )
            with pytest.raises(AppValidationError):
                await knowledge_base_service.create(
                    session,
                    1,
                    name="bad",
                    chunk_strategy="parent_child",
                    chunk_size=600,
                    parent_chunk_size=500,
                )

    @pytest.mark.asyncio
    async def test_cross_org_update_still_404_before_validation(self, kb_db):
        async with kb_db() as session:
            other = await knowledge_base_service.create(session, 2, name="Org2")
            with pytest.raises(NotFoundError):
                await knowledge_base_service.update(session, 1, other.id, chunk_overlap=99999)

    @pytest.mark.asyncio
    async def test_endpoints_forward_chunk_config_on_create_and_update(self, kb_db):
        user = SimpleNamespace(id=7, is_superuser=False, organization_id=1)
        async with kb_db() as session:
            with (
                patch.object(kb_endpoints, "require_org_admin", new=AsyncMock()),
                patch(
                    "app.services.audit_service.audit_service.log_activity",
                    new=AsyncMock(),
                ),
            ):
                created = await kb_endpoints.create_knowledge_base(
                    KnowledgeBaseCreate(
                        name="API KB",
                        chunk_strategy="fixed",
                        chunk_size=500,
                        chunk_overlap=80,
                        parent_chunk_size=2400,
                    ),
                    current_user=user,
                    db=session,
                )
                assert (
                    created.chunk_strategy,
                    created.chunk_size,
                    created.chunk_overlap,
                    created.parent_chunk_size,
                ) == ("fixed", 500, 80, 2400)

                updated = await kb_endpoints.update_knowledge_base(
                    created.id,
                    KnowledgeBaseUpdate(chunk_strategy="qa", chunk_size=800, chunk_overlap=40),
                    current_user=user,
                    db=session,
                )
                assert (updated.chunk_strategy, updated.chunk_size, updated.chunk_overlap) == (
                    "qa",
                    800,
                    40,
                )
                with pytest.raises(AppValidationError):
                    await kb_endpoints.update_knowledge_base(
                        created.id,
                        KnowledgeBaseUpdate(chunk_overlap=800),
                        current_user=user,
                        db=session,
                    )


class TestIngestionWiring:
    @pytest.mark.asyncio
    async def test_worker_resolves_kb_config_same_org_only(self, kb_db):
        async with kb_db() as session:
            session.add(
                KnowledgeBase(
                    id="kb-pc",
                    organization_id=1,
                    name="PC KB",
                    chunk_strategy="parent_child",
                    chunk_size=600,
                    chunk_overlap=50,
                    parent_chunk_size=2400,
                )
            )
            await session.commit()
        processor = DocumentProcessor()
        original = doc_processor_mod.AsyncSessionLocal
        doc_processor_mod.AsyncSessionLocal = kb_db
        try:
            cfg = await processor._resolve_chunk_config(
                SimpleNamespace(id="d1", organization_id=1, knowledge_base_id="kb-pc")
            )
            assert cfg == ChunkConfig("parent_child", 600, 50, 2400)
            default = await processor._resolve_chunk_config(
                SimpleNamespace(id="d2", organization_id=1, knowledge_base_id=None)
            )
            assert default == ChunkConfig()
            # 跨组织 kb_id 不得改变本文档切块配置。
            foreign = await processor._resolve_chunk_config(
                SimpleNamespace(id="d3", organization_id=2, knowledge_base_id="kb-pc")
            )
            assert foreign == ChunkConfig()
        finally:
            doc_processor_mod.AsyncSessionLocal = original

    @pytest.mark.asyncio
    async def test_process_passes_kb_config_to_parser_and_embeds_only_children(self, monkeypatch):
        processor = DocumentProcessor()
        captured: dict = {}

        async def fake_lock(_document_id):
            return True

        async def fake_load(_document_id, _job_id):
            return SimpleNamespace(
                file_path="doc.txt",
                organization_id=1,
                id="doc-1",
                uploaded_by=None,
                knowledge_base_id="kb-pc",
            )

        async def fake_resolve(_doc):
            return ChunkConfig("parent_child", 600, 50, 2400)

        async def fake_parse(file_path, organization_id, parse_profile=None, chunk_config=None):
            captured["config"] = chunk_config
            return {
                "chunks": [
                    {
                        "chunk_index": 0,
                        "chunk_text": "PARENT",
                        "original_text": "PARENT",
                        "chunk_length": 6,
                        "role": "parent",
                        "metadata": {"role": "parent"},
                    },
                    {
                        "chunk_index": 1,
                        "chunk_text": "CHILD-ONE",
                        "original_text": "CHILD-ONE",
                        "chunk_length": 9,
                        "role": "child",
                        "parent_chunk_index": 0,
                        "metadata": {},
                    },
                    {
                        "chunk_index": 2,
                        "chunk_text": "CHILD-TWO",
                        "original_text": "CHILD-TWO",
                        "chunk_length": 9,
                        "role": "child",
                        "parent_chunk_index": 0,
                        "metadata": {},
                    },
                ]
            }

        async def fake_embeddings(texts):
            captured["embed_texts"] = list(texts)
            return [[1.0] for _ in texts]

        async def fake_replace(_doc, chunks_data, embeddings):
            captured["chunks"] = chunks_data
            captured["embeddings"] = embeddings

        async def fake_success(_document_id, chunks_data, _job_id):
            captured["success_chunks"] = chunks_data

        async def fake_release(_document_id):
            pass

        async def fake_graph(_doc, _chunks):
            pass

        monkeypatch.setattr(processor, "_acquire_processing_lock", fake_lock)
        monkeypatch.setattr(processor, "_load_and_mark_parsing", fake_load)
        monkeypatch.setattr(processor, "_resolve_chunk_config", fake_resolve)
        monkeypatch.setattr(processor.parser, "parse_document", fake_parse)
        monkeypatch.setattr(processor, "_get_embeddings", fake_embeddings)
        monkeypatch.setattr(processor, "_replace_document_state", fake_replace)
        monkeypatch.setattr(processor, "_mark_success", fake_success)
        monkeypatch.setattr(processor, "_release_processing_lock", fake_release)
        monkeypatch.setattr(processor, "_extract_graph_safely", fake_graph)

        ok = await processor.process("doc-1", 1)
        assert ok is True
        assert captured["config"] == ChunkConfig("parent_child", 600, 50, 2400)
        assert captured["embed_texts"] == ["CHILD-ONE", "CHILD-TWO"]
        assert len(captured["embeddings"]) == 2
        assert [c["role"] for c in captured["chunks"]] == ["parent", "child", "child"]

    @pytest.mark.asyncio
    async def test_parse_document_applies_chunk_config_and_resets_context(
        self, tmp_path, monkeypatch
    ):
        parser = DocumentParser()
        monkeypatch.setattr(parser, "_generate_summary", AsyncMock(return_value=""))
        text = ("数据安全管理制度条款正文，用于验证按知识库配置切块。" * 20).strip()
        path = tmp_path / "kb.txt"
        path.write_text(text, encoding="utf-8")

        result = await parser.parse_document(
            str(path),
            "1",
            chunk_config={
                "strategy": "fixed",
                "chunk_size": 120,
                "chunk_overlap": 30,
                "parent_chunk_size": 2400,
            },
        )
        chunks = result["chunks"]
        assert len(chunks) > 1
        assert all(c["metadata"]["chunk_strategy"] == "fixed" for c in chunks)
        assert all(c["metadata"]["type"] == "fixed_chunk" for c in chunks)
        assert all(len(c["original_text"]) <= 120 for c in chunks)
        # 相邻块确有 30 字重叠（忽略 KB 配置/丢失 overlap 都会让本断言红）。
        for prev, nxt in zip(chunks, chunks[1:], strict=False):
            assert prev["original_text"][-30:] == nxt["original_text"][:30]
        # 切片偏移精确对应原文。
        for ch in chunks:
            assert text[ch["start_pos"] : ch["end_pos"]] == ch["original_text"]

        # 上下文已重置：后续默认调用回到历史 lexical_hash 行为。
        default_chunks = await parser._create_contextual_chunks(text)
        assert all(c["metadata"]["type"] == "contextual_semantic_split" for c in default_chunks)
        assert all(c["metadata"]["chunk_strategy"] == "lexical_hash" for c in default_chunks)

    def test_worker_run_payload_applies_chunk_config_scope(self, monkeypatch):
        from app.services import document_parser as parser_mod
        from app.services import document_parser_worker as worker

        captured: dict = {}

        async def fake_parse_pdf(self, _path, _profile):
            captured["config"] = parser_mod._CURRENT_CHUNK_CONFIG.get()
            return {"content": "ok", "content_length": 2, "metadata": {}, "chunks": []}

        monkeypatch.setattr(DocumentParser, "_parse_pdf", fake_parse_pdf)
        results: list[dict] = []
        worker.run_payload(
            {
                "file_path": "ignored.pdf",
                "profile": "auto",
                "chunk_config": {
                    "strategy": "parent_child",
                    "chunk_size": 600,
                    "chunk_overlap": 50,
                    "parent_chunk_size": 2400,
                },
            },
            write_result=results.append,
        )
        assert results and results[0]["kind"] == "ok"
        assert captured["config"] == ChunkConfig("parent_child", 600, 50, 2400)
        # worker 结束后 contextvar 已复位，不污染后续解析。
        assert parser_mod._CURRENT_CHUNK_CONFIG.get() is None

    @pytest.mark.asyncio
    async def test_isolation_enabled_passes_chunk_config_into_isolated_worker(
        self, tmp_path, monkeypatch
    ):
        import app.services.document_parser as parser_mod
        from app.core.config import settings

        captured: dict = {}

        async def fake_isolated(
            file_path, profile="auto", *, attribution=None, chunk_config=None, **_kwargs
        ):
            captured["chunk_config"] = chunk_config
            return {
                "content": "text",
                "content_length": 4,
                "metadata": {},
                "chunks": [
                    {
                        "chunk_index": 0,
                        "chunk_text": "text",
                        "original_text": "text",
                        "text_provenance": "parser_original",
                        "chunk_length": 4,
                        "role": "child",
                        "metadata": {"type": "parent_child_child"},
                    }
                ],
            }

        monkeypatch.setattr(parser_mod, "parse_pdf_isolated", fake_isolated)
        monkeypatch.setattr(settings, "DOCUMENT_PDF_ISOLATION_ENABLED", True)
        path = tmp_path / "isolated.pdf"
        path.write_bytes(b"%PDF-1.4 stub")
        cfg = ChunkConfig("parent_child", 600, 50, 2400)
        result = await DocumentParser().parse_document(str(path), "1", chunk_config=cfg.as_dict())
        assert captured["chunk_config"] == cfg
        assert result["chunks"][0]["role"] == "child"

    @pytest.mark.asyncio
    async def test_isolation_enabled_real_worker_applies_parent_child_config(self, monkeypatch):
        """DOCUMENT_PDF_ISOLATION_ENABLED=true 时真实子进程 worker 仍按 KB 配置切块。"""
        from app.core.config import settings

        pdf = Path(__file__).resolve().parents[3] / "docs" / "evidence" / "QUALITY-1page.pdf"
        if not pdf.exists():
            pytest.skip("仓库内缺少 docs/evidence/QUALITY-1page.pdf")
        monkeypatch.setattr(settings, "DOCUMENT_PDF_ISOLATION_ENABLED", True)
        result = await DocumentParser().parse_document(
            str(pdf),
            "1",
            chunk_config={
                "strategy": "parent_child",
                "chunk_size": 120,
                "chunk_overlap": 20,
                "parent_chunk_size": 400,
            },
        )
        chunks = result["chunks"]
        assert chunks, "隔离子进程必须返回 chunks"
        roles = {c.get("role") for c in chunks}
        assert roles == {"parent", "child"}, (
            f"隔离 ON 时 worker 丢失 KB 配置（roles={roles}）：应产出 parent_child 分块"
        )
        assert all(c["metadata"]["chunk_strategy"] == "parent_child" for c in chunks)
        assert any(c["metadata"]["type"] == "parent_child_parent" for c in chunks)
        assert any(c["metadata"]["type"] == "parent_child_child" for c in chunks)


class TestDocIrMigration089:
    """Phase 2B-1: migration 089_doc_ir_outline idempotency and single-head check."""

    def test_migration_089_upgrade_downgrade_upgrade_idempotent(self, tmp_path):
        import importlib.util

        import sqlalchemy as sa
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        mig_path = (
            Path(__file__).resolve().parents[2] / "alembic" / "versions" / "089_doc_ir_outline.py"
        )
        assert mig_path.exists(), "migration 089_doc_ir_outline.py must exist"
        spec = importlib.util.spec_from_file_location("mig_089_doc_ir_outline", mig_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod.revision == "089_doc_ir_outline"
        assert mod.down_revision == "088_kb_chunk_config"

        engine = sa.create_engine(f"sqlite:///{tmp_path}/mig089.db")
        try:
            with engine.begin() as conn:
                conn.execute(sa.text("CREATE TABLE documents (id VARCHAR(36) PRIMARY KEY)"))
                conn.execute(sa.text("CREATE TABLE document_chunks (id VARCHAR(36) PRIMARY KEY)"))
                ctx = MigrationContext.configure(conn)
                ops = Operations(ctx)
                orig_op = mod.op
                mod.op = ops
                try:
                    mod.upgrade()
                    mod.upgrade()  # idempotent
                    doc_cols = {c["name"] for c in sa.inspect(conn).get_columns("documents")}
                    chunk_cols = {
                        c["name"] for c in sa.inspect(conn).get_columns("document_chunks")
                    }
                    assert "outline_json" in doc_cols
                    assert {"section_path", "anchor_bboxes"} <= chunk_cols

                    mod.downgrade()
                    mod.downgrade()  # idempotent
                    doc_cols_down = {c["name"] for c in sa.inspect(conn).get_columns("documents")}
                    chunk_cols_down = {
                        c["name"] for c in sa.inspect(conn).get_columns("document_chunks")
                    }
                    assert "outline_json" not in doc_cols_down
                    assert "section_path" not in chunk_cols_down
                    assert "anchor_bboxes" not in chunk_cols_down

                    mod.upgrade()
                    doc_cols_re = {c["name"] for c in sa.inspect(conn).get_columns("documents")}
                    assert "outline_json" in doc_cols_re
                finally:
                    mod.op = orig_op
        finally:
            engine.dispose()

    @pytest.mark.asyncio
    async def test_doc_processor_persists_docir_fields(self, kb_db, monkeypatch):
        from sqlalchemy import select

        from app.models.document import Document, DocumentChunk, DocumentStatus, DocumentType

        async with kb_db() as s:
            s.add(
                Document(
                    id="doc-ir-1",
                    filename="ir.pdf",
                    file_path="1/ir.pdf",
                    file_size=10,
                    file_type=DocumentType.PDF,
                    status=DocumentStatus.INDEXED,
                    organization_id=1,
                    uploaded_by=7,
                )
            )
            await s.commit()
            doc = await s.get(Document, "doc-ir-1")

        doc.outline_json = {"schema_version": 1, "nodes": [{"title": "第一章"}], "total_nodes": 1}
        fake_es = SimpleNamespace(
            delete_by_query=AsyncMock(
                return_value={"deleted": 0, "failures": [], "timed_out": False}
            ),
            count=AsyncMock(return_value={"count": 0}),
        )
        monkeypatch.setattr(doc_processor_mod, "AsyncSessionLocal", kb_db)
        monkeypatch.setattr(doc_processor_mod, "create_index_if_not_exists", AsyncMock())
        monkeypatch.setattr(doc_processor_mod, "get_elasticsearch", AsyncMock(return_value=fake_es))
        monkeypatch.setattr(doc_processor_mod, "_verify_indexed", AsyncMock(return_value=1))
        monkeypatch.setattr(
            doc_processor_mod.ElasticsearchTools,
            "bulk_index_documents",
            AsyncMock(return_value={"indexed": 1, "batches": 1, "retried": 0}),
        )
        monkeypatch.setattr("app.rag.cache.bump_acl_generation", AsyncMock(return_value=1))

        await DocumentProcessor()._replace_document_state(
            doc,
            [
                {
                    "chunk_index": 0,
                    "chunk_text": "第一章 总则 内容",
                    "original_text": "第一章 总则 内容",
                    "chunk_length": 9,
                    "section_path": "第一章 总则",
                    "anchor_bboxes": [{"page": 1, "x0": 0.1, "y0": 0.1, "x1": 0.5, "y1": 0.2}],
                    "metadata": {"page_number": 1},
                }
            ],
            [[0.1, 0.2]],
        )
        async with kb_db() as check_s:
            saved_doc = await check_s.get(Document, "doc-ir-1")
            saved_chunk = (
                await check_s.execute(
                    select(DocumentChunk).where(DocumentChunk.document_id == "doc-ir-1")
                )
            ).scalar_one()
        assert saved_doc.outline_json == doc.outline_json
        assert saved_chunk.section_path == "第一章 总则"
        assert saved_chunk.anchor_bboxes == [
            {"page": 1, "x0": 0.1, "y0": 0.1, "x1": 0.5, "y1": 0.2}
        ]

        # Re-run with outline_json=None must NOT overwrite existing outline_json,
        # section_path must cap at 500 chars, metadata fallback works, and non-list bboxes drop.
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        alembic_cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
        alembic_cfg.set_main_option(
            "script_location", str(Path(__file__).resolve().parents[2] / "alembic")
        )
        assert ScriptDirectory.from_config(alembic_cfg).get_heads() == ["089_doc_ir_outline"]

        preserved_outline = dict(doc.outline_json)
        doc.outline_json = None
        await DocumentProcessor()._replace_document_state(
            doc,
            [
                {
                    "chunk_index": 0,
                    "chunk_text": "回退元数据测试",
                    "original_text": "回退元数据测试",
                    "chunk_length": 7,
                    "anchor_bboxes": "not-a-list",
                    "metadata": {"page_number": 1, "section_path": "p" * 600},
                }
            ],
            [[0.1, 0.2]],
        )
        async with kb_db() as check_s2:
            saved_doc2 = await check_s2.get(Document, "doc-ir-1")
            saved_chunk2 = (
                await check_s2.execute(
                    select(DocumentChunk).where(DocumentChunk.document_id == "doc-ir-1")
                )
            ).scalar_one()
        assert saved_doc2.outline_json == preserved_outline
        assert saved_chunk2.section_path == "p" * 500
        assert saved_chunk2.anchor_bboxes is None

        # Verify _process_document_impl / parse_result propagation of outline_json
        seen_outline: list = []

        async def _capture_replace(target_doc, _chunks, _embs):
            seen_outline.append(getattr(target_doc, "outline_json", None))

        doc_p = DocumentProcessor()
        monkeypatch.setattr(
            doc_p.parser,
            "parse_document",
            AsyncMock(
                return_value={
                    "outline_json": {"schema_version": 1, "nodes": [], "total_nodes": 0},
                    "chunks": [
                        {
                            "chunk_index": 0,
                            "chunk_text": "hello",
                            "original_text": "hello",
                            "chunk_length": 5,
                            "metadata": {},
                        }
                    ],
                }
            ),
        )
        monkeypatch.setattr(doc_p, "_get_embeddings", AsyncMock(return_value=[[0.1, 0.2]]))
        monkeypatch.setattr(doc_p, "_replace_document_state", _capture_replace)
        monkeypatch.setattr(doc_p, "_mark_success", AsyncMock())
        monkeypatch.setattr(doc_p, "_extract_graph_safely", AsyncMock())
        monkeypatch.setattr(doc_p, "_resolve_chunk_config", AsyncMock(return_value=None))
        monkeypatch.setattr(
            "app.services.organization_settings_service.enforce_organization_quota",
            AsyncMock(return_value=None),
        )
        from app.models.document import Document as DocModel

        async with kb_db() as s3:
            s3.add(
                DocModel(
                    id="doc-ir-2",
                    filename="ir2.md",
                    file_path="1/ir2.md",
                    file_size=5,
                    file_type=DocumentType.TXT,
                    status=DocumentStatus.PENDING,
                    organization_id=1,
                    uploaded_by=7,
                )
            )
            await s3.commit()
        monkeypatch.setattr(doc_p, "_acquire_processing_lock", AsyncMock(return_value=None))
        monkeypatch.setattr(doc_p, "_release_processing_lock", AsyncMock())
        monkeypatch.setattr(
            doc_p,
            "_load_and_mark_parsing",
            AsyncMock(return_value=await _get_doc(kb_db, "doc-ir-2")),
        )
        monkeypatch.setattr(doc_p, "_checkpoint", lambda *_a, **_kw: None)
        await doc_p.process("doc-ir-2")
        assert seen_outline == [{"schema_version": 1, "nodes": [], "total_nodes": 0}]


async def _get_doc(maker, doc_id: str):
    from app.models.document import Document

    async with maker() as s:
        return await s.get(Document, doc_id)
