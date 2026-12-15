"""批次八十四：parent_child 落库/检索展开/引用/严格核验与隔离。

变异点（必须 RED）：
- 父块被向量化/写入 ES（或子块丢失 parent_id / role）→ 落库用例红；
- 命中子块不展开父块，或上下文未用父块 → 展开/上下文用例红；
- 父块展开无界（不截断到 RAG_PARENT_CONTEXT_MAX_CHARS）→ bounded 用例红；
- 父块展开不做同文档校验（跨文档 parent_id 生效）→ 跨文档用例红；
- 父块展开不校验组织/ACL/启停 → 隔离用例红；
- 信任 ES 快照的 parent_id/context_text → 伪造快照用例红；
- 引用丢失子块 quote/位置或丢失 parent id/范围 → 引用 DTO 用例红；
- 重建相同内容改变 id/版本 → 确定性用例红。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — 注册全部表
import app.rag.cache as cache_mod
import app.worker.doc_processor as doc_processor_mod
from app.core.config import settings
from app.core.database import Base
from app.core.elasticsearch import _knowledge_index_mapping
from app.models.document import (
    Document,
    DocumentAcl,
    DocumentChunk,
    DocumentStatus,
    DocumentType,
    DocumentVisibility,
)
from app.rag.chunk_config import validate_chunk_config
from app.rag.citation_integrity import (
    CITATION_FIELDS,
    build_citation,
    chunk_text_sha256,
    citation_view_camel,
    citation_view_snake,
    deterministic_chunk_id,
    document_content_sha256,
    document_process_fingerprint,
    mark_stale,
)
from app.rag.context_compressor import compress_context_list, get_prompt_text
from app.rag.retriever import _HIT_SOURCE_FIELDS
from app.rag.source_provenance import PARSER_ORIGINAL
from app.services.chat_service import build_sources_list
from app.services.citation_verification_service import verify_retrieval_results
from app.services.document_parser import DocumentParser
from app.worker.doc_processor import DocumentProcessor

CONTENT_SHA = "c" * 64


@pytest.fixture
async def pc_db():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    yield maker
    await engine.dispose()


def _doc(
    doc_id: str,
    *,
    org_id: int = 1,
    status: DocumentStatus = DocumentStatus.INDEXED,
    enabled: bool = True,
    visibility: DocumentVisibility = DocumentVisibility.ORGANIZATION,
    uploaded_by: int = 7,
    content_sha256: str | None = CONTENT_SHA,
) -> Document:
    return Document(
        id=doc_id,
        filename=f"{doc_id}.txt",
        file_path=f"{org_id}/{doc_id}.txt",
        file_size=10,
        file_type=DocumentType.TXT,
        status=status,
        organization_id=org_id,
        uploaded_by=uploaded_by,
        visibility=visibility,
        is_enabled=enabled,
        version_seq=1,
        content_sha256=content_sha256,
    )


def _parent_row(
    doc_id: str,
    chunk_id: str = "parent-1",
    *,
    text: str,
    start: int = 0,
    end: int | None = None,
    chunk_index: int = 0,
) -> DocumentChunk:
    return DocumentChunk(
        id=chunk_id,
        document_id=doc_id,
        document_version=1,
        chunk_sha256=chunk_text_sha256(text),
        chunk_index=chunk_index,
        chunk_text=text,
        original_text=text,
        chunk_length=len(text),
        role="parent",
        parent_id=None,
        start_pos=start,
        end_pos=end if end is not None else start + len(text),
        meta_data={"text_provenance": PARSER_ORIGINAL, "role": "parent"},
    )


def _child_row(
    doc_id: str,
    chunk_id: str,
    *,
    text: str,
    parent_id: str | None = "parent-1",
    start: int = 0,
    end: int | None = None,
    chunk_index: int = 1,
) -> DocumentChunk:
    return DocumentChunk(
        id=chunk_id,
        document_id=doc_id,
        document_version=1,
        chunk_sha256=chunk_text_sha256(text),
        chunk_index=chunk_index,
        chunk_text=text,
        original_text=text,
        chunk_length=len(text),
        role="child",
        parent_id=parent_id,
        start_pos=start,
        end_pos=end if end is not None else start + len(text),
        meta_data={"text_provenance": PARSER_ORIGINAL},
    )


def _hit(doc: Document, child: DocumentChunk, **extra) -> dict:
    result = {
        "document_id": doc.id,
        "document_version": doc.version_seq or 1,
        "chunk_id": child.id,
        "chunk_sha256": child.chunk_sha256,
        "document_process_fingerprint": document_process_fingerprint(
            doc.version_seq or 1, doc.content_sha256
        ),
        "original_text": child.original_text,
        "text": child.chunk_text,
        "snippet": (child.original_text or "")[:100],
        "text_provenance": PARSER_ORIGINAL,
        "filename": doc.filename,
        "score": 0.91,
        "relevance_score": 0.77,
        "start_pos": child.start_pos,
        "end_pos": child.end_pos,
        "page_number": None,
    }
    result.update(extra)
    return result


class _FakeES:
    async def delete_by_query(self, **kwargs):
        return {"deleted": 0, "failures": [], "timed_out": False}

    async def count(self, **kwargs):
        return {"count": 0}


@pytest.mark.asyncio
async def test_processor_stores_parents_indexes_only_children_and_keeps_identity(
    pc_db, monkeypatch
):
    parser = DocumentParser()
    monkeypatch.setattr(parser, "_generate_summary", AsyncMock(return_value=""))
    text = "".join(
        f"第{i}段：数据安全管理制度条款正文，规定数据分类分级与访问审批要求。" * 3 + "\n"
        for i in range(40)
    )
    cfg = validate_chunk_config(
        strategy="parent_child", chunk_size=300, chunk_overlap=50, parent_chunk_size=1200
    )
    chunks = await parser._create_contextual_chunks(text, chunk_config=cfg)
    parents = [c for c in chunks if c["role"] == "parent"]
    children = [c for c in chunks if c["role"] == "child"]
    assert parents and children

    doc = _doc("doc-pc", status=DocumentStatus.PENDING, content_sha256=None)
    doc.version_seq = 1
    async with pc_db() as session:
        session.add(doc)
        await session.commit()

    bulk_calls: list[list[dict]] = []

    async def fake_bulk(actions):
        bulk_calls.append(list(actions))

    async def async_noop(*args, **kwargs):
        return None

    monkeypatch.setattr(doc_processor_mod, "AsyncSessionLocal", pc_db)
    monkeypatch.setattr(doc_processor_mod, "create_index_if_not_exists", async_noop)
    monkeypatch.setattr(doc_processor_mod, "get_elasticsearch", AsyncMock(return_value=_FakeES()))
    monkeypatch.setattr(
        doc_processor_mod.ElasticsearchTools,
        "bulk_index_documents",
        staticmethod(fake_bulk),
    )
    monkeypatch.setattr(doc_processor_mod, "_verify_indexed", async_noop)
    monkeypatch.setattr(cache_mod, "bump_acl_generation", AsyncMock(return_value=None))

    embeddings = [[float(i)] for i in range(len(children))]
    processor = DocumentProcessor()
    await processor._replace_document_state(doc, chunks, embeddings)

    # ES 只索引子块，且携带权威 parent_id/role。
    assert len(bulk_calls) == 1
    actions = bulk_calls[0]
    assert len(actions) == len(children)
    async with pc_db() as session:
        rows = (
            (
                await session.execute(
                    select(DocumentChunk)
                    .where(DocumentChunk.document_id == "doc-pc")
                    .order_by(DocumentChunk.chunk_index)
                )
            )
            .scalars()
            .all()
        )
        parent_rows = [r for r in rows if r.role == "parent"]
        child_rows = [r for r in rows if r.role == "child"]
        assert len(parent_rows) == len(parents)
        assert len(child_rows) == len(children)
        parent_ids = {r.id for r in parent_rows}
        assert all(r.parent_id is None for r in parent_rows)
        assert all(r.parent_id in parent_ids for r in child_rows)
        # 确定性 id / 哈希 / 文本一致。
        for row in rows:
            expected_id = deterministic_chunk_id("doc-pc", 1, row.chunk_index, row.original_text)
            assert row.id == expected_id
            assert row.chunk_sha256 == chunk_text_sha256(row.original_text)
        # parent_id 与 parser 的 parent_chunk_index 对应。
        by_index = {r.chunk_index: r for r in rows}
        for ch in children:
            row = by_index[ch["chunk_index"]]
            assert row.parent_id == by_index[ch["parent_chunk_index"]].id
        # ES source 只来自子块且 parent_id 指向真实父块；
        by_child_row = {r.id: r for r in child_rows}
        for action in actions:
            src = action["_source"]
            assert src["role"] == "child"
            assert src["parent_id"] in parent_ids
            assert src["chunk_id"] in by_child_row
            assert src["original_text"] == by_child_row[src["chunk_id"]].original_text
        # 确定性 content hash 覆盖全部证据块（含父块）。
        expected_hash = document_content_sha256(
            [c["original_text"] for c in sorted(chunks, key=lambda c: c["chunk_index"])]
        )
        assert doc.content_sha256 == expected_hash
        assert doc.version_seq == 1
        old_ids = {r.id for r in rows}
        old_child = child_rows[0]

    # _mark_success 的 chunk_count 只计可检索子块。
    await processor._mark_success("doc-pc", chunks, None)
    async with pc_db() as session:
        refreshed = await session.get(Document, "doc-pc")
        assert refreshed.status == DocumentStatus.INDEXED
        assert refreshed.chunk_count == len(children)

    # 相同内容重建：版本不变、id 集合不变。
    chunks_rebuild = await parser._create_contextual_chunks(text, chunk_config=cfg)
    await processor._replace_document_state(doc, chunks_rebuild, embeddings)
    async with pc_db() as session:
        rows2 = (
            (
                await session.execute(
                    select(DocumentChunk).where(DocumentChunk.document_id == "doc-pc")
                )
            )
            .scalars()
            .all()
        )
        assert doc.version_seq == 1
        assert doc.content_sha256 == expected_hash
        assert {r.id for r in rows2} == old_ids

    # 内容变化重建：版本 +1、id 变化；旧引用按当前态判定为 stale。
    changed_text = text + "\n新增条款：本制度自修订之日起执行。"
    chunks_changed = await parser._create_contextual_chunks(changed_text, chunk_config=cfg)
    changed_children = [c for c in chunks_changed if c["role"] == "child"]
    await processor._replace_document_state(
        doc, chunks_changed, [[float(i)] for i in range(len(changed_children))]
    )
    async with pc_db() as session:
        rows3 = (
            (
                await session.execute(
                    select(DocumentChunk).where(DocumentChunk.document_id == "doc-pc")
                )
            )
            .scalars()
            .all()
        )
        assert doc.version_seq == 2
        assert {r.id for r in rows3}.isdisjoint(old_ids)
        old_citation = build_citation(
            {
                "document_id": "doc-pc",
                "document_version": 1,
                "chunk_id": old_child.id,
                "chunk_sha256": old_child.chunk_sha256,
                "original_text": old_child.original_text,
                "text_provenance": PARSER_ORIGINAL,
            },
            query="第0段",
            mode="strict",
        )
        assert old_citation is not None and old_citation["verified"] is True
        stale = mark_stale(old_citation, current_chunk=None)
        assert stale["stale"] is True and stale["verified"] is False


@pytest.mark.asyncio
async def test_child_hit_expands_bounded_parent_and_keeps_child_citation(pc_db, monkeypatch):
    parent_text = "父块完整上下文：" + "".join(
        f"父块句子{i}：数据安全制度规定数据分类分级与访问审批流程。" for i in range(12)
    )
    child_text = "数据安全制度规定数据分类分级与访问审批流程。"
    child_start = parent_text.find(child_text)
    assert child_start >= 0
    child_end = child_start + len(child_text)

    doc = _doc("doc-expand")
    parent = _parent_row("doc-expand", "parent-1", text=parent_text)
    child = _child_row(
        "doc-expand",
        "child-1",
        text=child_text,
        parent_id="parent-1",
        start=child_start,
        end=child_end,
    )
    async with pc_db() as session:
        session.add_all([doc, parent, child])
        await session.commit()

    hit = _hit(doc, child, query="数据分类")
    async with pc_db() as session:
        verified = await verify_retrieval_results(
            [hit], query="数据分类", mode="strict", organization_id=1, db=session, viewer_user_id=7
        )
    assert len(verified) == 1, "父块展开不得新增/重复计分结果"
    v = verified[0]
    assert v["original_text"] == child_text, "子块证据原文必须保持为子块（quote 来源）"
    assert v["chunk_id"] == "child-1"
    assert v["score"] == 0.91 and v["relevance_score"] == 0.77
    assert v["parent_chunk_id"] == "parent-1"
    assert v["parent_start_pos"] == 0 and v["parent_end_pos"] == len(parent_text)
    assert v["context_source"] == "parent_chunk"
    assert v["context_text"] == parent_text
    assert v["parent_truncated"] is False
    # 上下文使用父块（而非子块）。
    assert get_prompt_text(v) == parent_text
    assert get_prompt_text(v) != child_text

    # 压缩后提示词仍是（压缩后的）父块上下文，子块 original_text 不受污染。
    compressed = compress_context_list([dict(v)], "数据分类", max_context_chars=200)
    assert len(compressed) == 1
    assert compressed[0]["original_text"] == child_text
    assert get_prompt_text(compressed[0]) != child_text
    assert len(get_prompt_text(compressed[0])) <= 200

    # 引用 DTO：quote/范围指向子块，同时提供父块 id/范围。
    citation = build_citation(v, query="数据分类", mode="strict")
    assert citation is not None and citation["verified"] is True
    assert citation["quote"] in child_text
    assert citation["start_pos"] == child_start and citation["end_pos"] == child_end
    assert citation["parent_chunk_id"] == "parent-1"
    assert citation["parent_start_pos"] == 0
    assert citation["parent_end_pos"] == len(parent_text)
    snake = citation_view_snake(citation)
    camel = citation_view_camel(citation)
    for field in CITATION_FIELDS:
        assert field in snake
    assert snake["parent_chunk_id"] == "parent-1"
    assert camel["parentChunkId"] == "parent-1"
    assert camel["parentStartPos"] == 0 and camel["parentEndPos"] == len(parent_text)
    assert camel["startPos"] == child_start and camel["endPos"] == child_end

    card = build_sources_list([v], query="数据分类")[0]
    assert card["chunkId"] == "child-1"
    assert card["startPos"] == child_start and card["endPos"] == child_end
    assert card["parentChunkId"] == "parent-1"
    assert card["parentStartPos"] == 0 and card["parentEndPos"] == len(parent_text)

    # 有界：上限收紧后父块上下文按上限截断（不超上限）。
    monkeypatch.setattr(settings, "RAG_PARENT_CONTEXT_MAX_CHARS", 80)
    async with pc_db() as session:
        bounded = await verify_retrieval_results(
            [hit], query="数据分类", mode="strict", organization_id=1, db=session, viewer_user_id=7
        )
    assert len(bounded) == 1
    b = bounded[0]
    assert b["parent_truncated"] is True
    assert len(b["context_text"]) == 80
    assert b["context_text"] == parent_text[:80]
    assert get_prompt_text(b) == parent_text[:80]
    # 引用仍保留子块 quote/范围 + 父块范围（子块证据不因截断受损）。
    bounded_citation = build_citation(b, query="数据分类", mode="strict")
    assert bounded_citation["quote"] in child_text
    assert bounded_citation["start_pos"] == child_start
    assert bounded_citation["parent_end_pos"] == len(parent_text)

    # 严格 DB 校验仍针对子块原文：快照漂移即使父块存在也必须被拒绝。
    tampered = dict(hit, original_text="被篡改的子块快照文本")
    async with pc_db() as session:
        dropped = await verify_retrieval_results(
            [tampered],
            query="数据分类",
            mode="strict",
            organization_id=1,
            db=session,
            viewer_user_id=7,
        )
    assert dropped == []


@pytest.mark.asyncio
async def test_parent_expansion_fails_closed_cross_doc_forged_and_acl(pc_db):
    parent_text = "SECRET-FOREIGN-PARENT-CONTEXT：" + "不该泄漏的父块正文。" * 20
    own_parent_text = "本文件父块上下文：" + "合法同文档父块正文。" * 10
    child_text = "子块命中正文：数据分级规则。"
    doc_a = _doc("doc-a")
    doc_b = _doc("doc-b")
    doc_private = _doc(
        "doc-private",
        visibility=DocumentVisibility.PRIVATE,
        uploaded_by=99,
    )
    doc_disabled = _doc("doc-disabled", enabled=False)
    doc_other_org = _doc("doc-org2", org_id=2)

    async with pc_db() as session:
        session.add_all(
            [
                doc_a,
                doc_b,
                doc_private,
                doc_disabled,
                doc_other_org,
                # 跨文档：doc-a 的子块 parent_id 指向 doc-b 的父块。
                _parent_row("doc-b", "foreign-parent", text=parent_text),
                _child_row("doc-a", "child-cross", text=child_text, parent_id="foreign-parent"),
                # 合法同文档父子（doc-a）。
                _parent_row("doc-a", "own-parent", text=own_parent_text),
                _child_row(
                    "doc-a",
                    "child-own",
                    text=child_text,
                    parent_id="own-parent",
                    chunk_index=2,
                ),
                # 伪造快照：DB 子块没有 parent_id，但 ES 快照伪造父块字段。
                _child_row("doc-a", "child-plain", text=child_text, parent_id=None, chunk_index=3),
                # 私有文档（上传者 99）父子；viewer=7 经显式授权可见。
                _parent_row("doc-private", "priv-parent", text="PRIVATE-PARENT-CONTEXT"),
                _child_row("doc-private", "priv-child", text=child_text, parent_id="priv-parent"),
                DocumentAcl(
                    id="acl-priv-7",
                    document_id="doc-private",
                    subject_type="user",
                    subject_id=7,
                ),
                # 停用文档父子。
                _parent_row("doc-disabled", "dis-parent", text="DISABLED-PARENT-CONTEXT"),
                _child_row("doc-disabled", "dis-child", text=child_text, parent_id="dis-parent"),
                # 跨组织父块 + 子块。
                _parent_row("doc-org2", "org2-parent", text="ORG2-PARENT-CONTEXT"),
                _child_row("doc-org2", "org2-child", text=child_text, parent_id="org2-parent"),
                _child_row(
                    "doc-a",
                    "child-org-ref",
                    text=child_text,
                    parent_id="org2-parent",
                    chunk_index=4,
                ),
            ]
        )
        await session.commit()

    async with pc_db() as session:
        children = {
            c.id: c
            for c in (await session.execute(select(DocumentChunk))).scalars().all()
            if c.role == "child"
        }
        # 1) 跨文档 parent_id：绝不展开/泄漏 doc-b 的父块。
        cross_hit = _hit(doc_a, children["child-cross"])
        out = await verify_retrieval_results(
            [cross_hit],
            query="数据分级",
            mode="strict",
            organization_id=1,
            db=session,
            viewer_user_id=7,
        )
        assert len(out) == 1
        assert "parent_chunk_id" not in out[0]
        assert "context_source" not in out[0]
        assert "SECRET-FOREIGN" not in (out[0].get("context_text") or "")
        cit = build_citation(out[0], query="数据分级", mode="strict")
        assert cit["parent_chunk_id"] is None and cit["parent_start_pos"] is None

        # 2) 跨组织 parent_id：同样不展开。
        org_hit = _hit(doc_a, children["child-org-ref"])
        out = await verify_retrieval_results(
            [org_hit],
            query="数据分级",
            mode="strict",
            organization_id=1,
            db=session,
            viewer_user_id=7,
        )
        assert len(out) == 1
        assert "parent_chunk_id" not in out[0]
        assert "ORG2-PARENT" not in (out[0].get("context_text") or "")

        # 3) 伪造 ES 快照父块字段：一律忽略（不得泄漏 doc-b 父块文本）。
        forged_hit = _hit(
            doc_a,
            children["child-plain"],
            parent_id="foreign-parent",
            parent_chunk_id="foreign-parent",
            parent_start_pos=0,
            parent_end_pos=len(parent_text),
            context_source="parent_chunk",
            context_text=parent_text,
        )
        out = await verify_retrieval_results(
            [forged_hit],
            query="数据分级",
            mode="strict",
            organization_id=1,
            db=session,
            viewer_user_id=7,
        )
        assert len(out) == 1
        assert "parent_chunk_id" not in out[0]
        assert "context_source" not in out[0]
        assert "SECRET-FOREIGN" not in (out[0].get("context_text") or "")
        assert "SECRET-FOREIGN" not in str(build_citation(out[0], query="q", mode="strict"))

        # 4) 合法同文档父子：展开本文件父块（不是其它文档）。
        own_hit = _hit(doc_a, children["child-own"])
        out = await verify_retrieval_results(
            [own_hit],
            query="数据分级",
            mode="strict",
            organization_id=1,
            db=session,
            viewer_user_id=7,
        )
        assert out[0]["parent_chunk_id"] == "own-parent"
        assert out[0]["context_text"] == own_parent_text

        # 5) 私有文档 ACL：被授权 viewer=7 可展开；未授权 viewer=8 完全看不到。
        priv_hit = _hit(doc_private, children["priv-child"])
        granted = await verify_retrieval_results(
            [priv_hit], query="q", mode="strict", organization_id=1, db=session, viewer_user_id=7
        )
        assert len(granted) == 1
        assert granted[0]["parent_chunk_id"] == "priv-parent"
        assert granted[0]["context_text"] == "PRIVATE-PARENT-CONTEXT"
        denied = await verify_retrieval_results(
            [priv_hit], query="q", mode="strict", organization_id=1, db=session, viewer_user_id=8
        )
        assert denied == []
        # 上传者本人可见。
        owner = await verify_retrieval_results(
            [priv_hit], query="q", mode="strict", organization_id=1, db=session, viewer_user_id=99
        )
        assert len(owner) == 1 and owner[0]["context_text"] == "PRIVATE-PARENT-CONTEXT"

        # 6) 停用/跨组织文档：核验直接拒绝，绝不展开。
        disabled_hit = _hit(doc_disabled, children["dis-child"])
        assert (
            await verify_retrieval_results(
                [disabled_hit],
                query="q",
                mode="strict",
                organization_id=1,
                db=session,
                viewer_user_id=7,
            )
            == []
        )
        org2_doc = await session.get(Document, "doc-org2")
        org2_hit = _hit(org2_doc, children["org2-child"])
        out = await verify_retrieval_results(
            [org2_hit],
            query="q",
            mode="strict",
            organization_id=1,
            db=session,
            viewer_user_id=7,
        )
        assert out == []
        assert "ORG2-PARENT-CONTEXT" not in str(out)


@pytest.mark.asyncio
async def test_preview_and_chunk_browser_exclude_parent_rows(pc_db, monkeypatch):
    from app.services import chunk_override_service
    from app.services.document_preview import load_document_chunk, load_document_preview_text

    doc = _doc("doc-prev")
    parent = _parent_row("doc-prev", "p-prev", text="PARENT-DUPLICATE", chunk_index=0)
    child = _child_row("doc-prev", "c-prev", text="CHILD-ONLY", parent_id="p-prev", chunk_index=1)
    async with pc_db() as session:
        session.add_all([doc, parent, child])
        await session.commit()

    async with pc_db() as session:
        preview = await load_document_preview_text(session, "doc-prev")
        assert preview.content == "CHILD-ONLY"
        assert preview.total_chunks == 1
        assert await load_document_chunk(session, "doc-prev", "p-prev") is None
        child_preview = await load_document_chunk(session, "doc-prev", "c-prev")
        assert child_preview is not None and child_preview.text == "CHILD-ONLY"

        monkeypatch.setattr(
            chunk_override_service, "get_document_for_user", AsyncMock(return_value=doc)
        )
        browsed = await chunk_override_service.browse_chunks(
            session,
            SimpleNamespace(id=7),
            "doc-prev",
            page=1,
            page_size=10,
        )
        assert browsed["data"]["total"] == 1
        assert [item["chunk_id"] for item in browsed["data"]["items"]] == ["c-prev"]


@pytest.mark.asyncio
async def test_compat_legacy_and_demoted_strip_forged_parent_fields(pc_db):
    doc = _doc("doc-legacy-forged")
    parent = _parent_row("doc-legacy-forged", "p-lf", text="LEGIT-PARENT")
    child = _child_row("doc-legacy-forged", "c-lf", text="child text", parent_id="p-lf")
    async with pc_db() as session:
        session.add_all([doc, parent, child])
        await session.commit()

    forged_keys = (
        "parent_chunk_id",
        "parentChunkId",
        "parent_start_pos",
        "parentStartPos",
        "parent_end_pos",
        "parentEndPos",
        "context_source",
        "context_text",
        "parent_original_text",
        "parent_truncated",
    )
    legacy = {
        "document_id": "doc-legacy-forged",
        "snippet": "legacy snippet",
        "text_provenance": "legacy_unverified",
        "parent_chunk_id": "evil-parent",
        "parentChunkId": "evil-parent",
        "parent_start_pos": 0,
        "parentStartPos": 0,
        "parent_end_pos": 10,
        "parentEndPos": 10,
        "context_source": "parent_chunk",
        "context_text": "FORGED LEGACY PARENT CONTEXT",
        "parent_original_text": "FORGED LEGACY PARENT CONTEXT",
        "parent_truncated": False,
    }
    async with pc_db() as session:
        compat = await verify_retrieval_results(
            [legacy], query="q", mode="compat", organization_id=1, db=session, viewer_user_id=7
        )
    assert len(compat) == 1
    for key in forged_keys:
        assert key not in compat[0], f"compat legacy 结果不得保留伪造的 {key}"
    legacy_citation = build_citation(compat[0], query="q", mode="compat")
    assert legacy_citation["parent_chunk_id"] is None
    assert legacy_citation["parent_start_pos"] is None
    assert legacy_citation["parent_end_pos"] is None
    # 即使绕过核验直接对伪造 legacy 源构图，也不得输出 parent 字段。
    direct_legacy = build_citation(legacy, query="q", mode="compat")
    assert direct_legacy["parent_chunk_id"] is None
    assert direct_legacy["parent_start_pos"] is None
    assert direct_legacy["parent_end_pos"] is None

    # 核验漂移的 parser_original 在 compat 下降级 legacy，同样剥离伪造父块字段。
    tampered = _hit(
        doc,
        child,
        original_text="被篡改的快照正文",
        parent_chunk_id="p-lf",
        parent_start_pos=0,
        parent_end_pos=10,
        context_source="parent_chunk",
        context_text="FORGED DEMOTED PARENT CONTEXT",
    )
    async with pc_db() as session:
        demoted = await verify_retrieval_results(
            [tampered], query="q", mode="compat", organization_id=1, db=session, viewer_user_id=7
        )
    assert len(demoted) == 1
    assert demoted[0]["verified"] is False
    assert demoted[0]["text_provenance"] == "legacy_unverified"
    for key in forged_keys:
        assert key not in demoted[0], f"降级 legacy 结果不得保留伪造的 {key}"


@pytest.mark.asyncio
async def test_load_parent_chunks_role_acl_org_status_predicates(pc_db):
    from app.services.citation_verification_service import _load_parent_chunks

    doc_ok = _doc("doc-ok")
    doc_off = _doc("doc-off", enabled=False)
    doc_pending = _doc("doc-pending", status=DocumentStatus.PARSED)
    doc_org2 = _doc("doc-o2", org_id=2)
    doc_priv = _doc("doc-priv", visibility=DocumentVisibility.PRIVATE, uploaded_by=99)
    async with pc_db() as session:
        session.add_all(
            [
                doc_ok,
                doc_off,
                doc_pending,
                doc_org2,
                doc_priv,
                _parent_row("doc-ok", "p-ok", text="ok parent"),
                _child_row(
                    "doc-ok", "c-not-parent", text="not a parent", parent_id=None, chunk_index=2
                ),
                _parent_row("doc-off", "p-off", text="disabled parent"),
                _parent_row("doc-pending", "p-pend", text="pending parent"),
                _parent_row("doc-o2", "p-o2", text="org2 parent"),
                _parent_row("doc-priv", "p-priv", text="private parent"),
                DocumentAcl(
                    id="acl-priv-load",
                    document_id="doc-priv",
                    subject_type="user",
                    subject_id=7,
                ),
            ]
        )
        await session.commit()

    async with pc_db() as session:
        ok = await _load_parent_chunks(
            session, {("p-ok", "doc-ok")}, organization_id=1, viewer_user_id=7
        )
        assert set(ok) == {("p-ok", "doc-ok")}

        # role 必须为 parent（同文档 child 行不能被当作父块展开）。
        assert (
            await _load_parent_chunks(
                session, {("c-not-parent", "doc-ok")}, organization_id=1, viewer_user_id=7
            )
            == {}
        )
        # 停用文档 / 非 INDEXED 文档均不展开。
        assert (
            await _load_parent_chunks(
                session, {("p-off", "doc-off")}, organization_id=1, viewer_user_id=7
            )
            == {}
        )
        assert (
            await _load_parent_chunks(
                session, {("p-pend", "doc-pending")}, organization_id=1, viewer_user_id=7
            )
            == {}
        )
        # 组织不匹配不展开；匹配时展开。
        assert (
            await _load_parent_chunks(
                session, {("p-o2", "doc-o2")}, organization_id=1, viewer_user_id=7
            )
            == {}
        )
        assert set(
            await _load_parent_chunks(
                session, {("p-o2", "doc-o2")}, organization_id=2, viewer_user_id=7
            )
        ) == {("p-o2", "doc-o2")}
        # 私有文档 ACL：被授权 viewer=7 / 上传者 99 可读；未授权 viewer=8 拒绝。
        assert set(
            await _load_parent_chunks(
                session, {("p-priv", "doc-priv")}, organization_id=1, viewer_user_id=7
            )
        ) == {("p-priv", "doc-priv")}
        assert (
            await _load_parent_chunks(
                session, {("p-priv", "doc-priv")}, organization_id=1, viewer_user_id=8
            )
            == {}
        )
        assert set(
            await _load_parent_chunks(
                session, {("p-priv", "doc-priv")}, organization_id=1, viewer_user_id=99
            )
        ) == {("p-priv", "doc-priv")}


@pytest.mark.asyncio
async def test_review_readiness_and_chunk_iteration_exclude_parent_rows(pc_db):
    from app.services.review_document_service import compute_readiness, iter_chunks

    doc = _doc("doc-ready")
    parent = _parent_row("doc-ready", "p-r", text="第一条 父块重复条款。", chunk_index=0)
    child = _child_row(
        "doc-ready", "c-r", text="第一条 子块条款正文。", parent_id="p-r", chunk_index=1
    )
    child.page_number = 1
    async with pc_db() as session:
        session.add_all([doc, parent, child])
        await session.commit()

    async with pc_db() as session:
        loaded = await session.get(Document, "doc-ready")
        readiness = await compute_readiness(session, loaded)
        assert readiness.total_chunks == 1
        assert readiness.original_text_chunks == 1
        assert readiness.page_number_chunks == 1
        assert readiness.clause_candidate_chunks == 1
        assert readiness.legacy_chunk_count == 0
        ids = [chunk.id async for chunk in iter_chunks(session, "doc-ready")]
        assert ids == ["c-r"]


def test_es_mapping_and_source_fields_include_parent_child_columns():
    props = _knowledge_index_mapping()["mappings"]["properties"]
    assert props["role"]["type"] == "keyword"
    assert props["parent_id"]["type"] == "keyword"
    assert "role" in _HIT_SOURCE_FIELDS and "parent_id" in _HIT_SOURCE_FIELDS

    doc = SimpleNamespace(
        id="doc-map",
        organization_id=1,
        filename="a.txt",
        file_type=DocumentType.TXT,
        file_size=1,
        created_at=None,
        uploaded_by=7,
        is_enabled=True,
        version_seq=1,
        content_sha256=CONTENT_SHA,
    )
    chunk_data = {
        "chunk_text": "child body",
        "original_text": "child body",
        "text_provenance": PARSER_ORIGINAL,
        "chunk_length": 10,
        "role": "child",
        "parent_id": "parent-1",
        "metadata": {},
        "_chunk_sha256": chunk_text_sha256("child body"),
    }
    source = DocumentProcessor._build_es_source(doc, "child-1", 1, chunk_data)
    assert source["role"] == "child"
    assert source["parent_id"] == "parent-1"
    assert source["metadata"]["parent_id"] == "parent-1"
