"""文档预览原文口径（PR4 第一片）：原文优先、legacy 显式、截断显式。

真实 SQLite 分块行 + fake ES；不连接真实 DB/ES/模型。

关键变异点：
- 预览重新读取 ``chunk_text``（增强文本）→ 原文用例红；
- 缺 ``original_text`` 不降级标记 → legacy 用例红；
- 截断不报告/顺序错乱 → 截断与分页用例红；
- DB 有行仍回退 ES → DB 权威用例红。
"""

import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.services.document_preview as preview_mod
from app.core.database import Base
from app.models.document import Document, DocumentChunk, DocumentStatus, DocumentType
from app.services.document_preview import (
    load_document_chunk,
    load_document_preview_text,
    normalize_chunk_id,
)

BACKGROUND = "【文档背景：模型生成的摘要】\n\n"


@pytest.fixture
async def session_factory():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    tables = [Document.__table__, DocumentChunk.__table__]
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


async def _seed_document(factory, document_id: str) -> None:
    async with factory() as session:
        session.add(
            Document(
                id=document_id,
                filename="contract.txt",
                file_path=f"1/{document_id}.txt",
                file_size=1,
                file_type=DocumentType.TXT,
                status=DocumentStatus.INDEXED,
                organization_id=1,
                uploaded_by=1,
            )
        )
        await session.commit()


def _chunk(
    document_id: str,
    index: int,
    chunk_text: str,
    original_text: str | None,
    meta_data: dict | None = None,
):
    if meta_data is None:
        # 与 doc_processor 真实写入一致：原文行带 parser_original 标记，
        # 旧行带 legacy_unverified（或历史行为下的缺失标记）。
        meta_data = {
            "text_provenance": (
                "parser_original" if (original_text or "").strip() else "legacy_unverified"
            )
        }
    return DocumentChunk(
        id=str(uuid.uuid4()),
        document_id=document_id,
        chunk_index=index,
        chunk_text=chunk_text,
        original_text=original_text,
        chunk_length=len(chunk_text),
        meta_data=meta_data,
    )


async def _seed_chunks(factory, document_id: str, rows) -> None:
    await _seed_document(factory, document_id)
    async with factory() as session:
        session.add_all([_chunk(document_id, i, chunk, original) for i, chunk, original in rows])
        await session.commit()


async def _load(factory, document_id: str):
    async with factory() as session:
        return await load_document_preview_text(session, document_id)


@pytest.mark.asyncio
async def test_original_text_wins_over_enhanced_chunk_text(session_factory):
    """原文存在的分块必须返回 O，生成的背景摘要不得混进这些分块。"""
    doc_id = "doc-original"
    await _seed_chunks(
        session_factory,
        doc_id,
        [
            (0, BACKGROUND + "第一条 付款期限为 30 天。", "第一条 付款期限为 30 天。"),
            (1, BACKGROUND + "第二条 验收期限为 7 天。", "第二条 验收期限为 7 天。"),
            # 旧分块：没有原文，只能回退增强文本，并如实标记 legacy。
            (2, BACKGROUND + "第三条 仅旧索引文本。", None),
        ],
    )

    preview = await _load(session_factory, doc_id)

    assert preview.content.count(BACKGROUND) == 1
    assert "第一条 付款期限为 30 天。" in preview.content
    assert "第二条 验收期限为 7 天。" in preview.content
    assert preview.text_provenance == "mixed"
    assert (preview.original_chunk_count, preview.legacy_chunk_count) == (2, 1)
    assert (preview.total_chunks, preview.returned_chunks) == (3, 3)
    assert preview.truncated is False


@pytest.mark.asyncio
async def test_all_original_is_parser_original(session_factory):
    doc_id = "doc-all-original"
    await _seed_chunks(
        session_factory,
        doc_id,
        [
            (0, BACKGROUND + "甲原文", "甲原文"),
            (1, BACKGROUND + "乙原文", "乙原文"),
        ],
    )

    preview = await _load(session_factory, doc_id)

    assert preview.content == "甲原文\n乙原文"
    assert preview.text_provenance == "parser_original"
    assert preview.original_chunk_count == 2
    assert preview.legacy_chunk_count == 0


@pytest.mark.asyncio
async def test_legacy_rows_are_unverified_even_when_text_nonempty(session_factory):
    doc_id = "doc-legacy"
    await _seed_chunks(
        session_factory,
        doc_id,
        [(0, "旧版块一", None), (1, "旧版块二", "   ")],
    )

    preview = await _load(session_factory, doc_id)

    assert preview.content == "旧版块一\n旧版块二"
    assert preview.text_provenance == "legacy_unverified"
    assert preview.legacy_chunk_count == 2
    assert preview.original_chunk_count == 0


@pytest.mark.asyncio
async def test_pagination_keeps_chunk_order(session_factory, monkeypatch):
    """跨页读取仍按 chunk_index 顺序拼接（分页不能乱序/漏块）。"""
    monkeypatch.setattr(preview_mod, "PREVIEW_PAGE_SIZE", 2)
    doc_id = "doc-paged"
    rows = [(i, f"块{i}", f"块{i}") for i in range(5)]
    await _seed_chunks(session_factory, doc_id, rows)

    preview = await _load(session_factory, doc_id)

    assert preview.content == "\n".join(f"块{i}" for i in range(5))
    assert (preview.returned_chunks, preview.total_chunks) == (5, 5)
    assert preview.truncated is False


@pytest.mark.asyncio
async def test_char_budget_truncation_is_explicit(session_factory, monkeypatch):
    """字符预算截断必须 truncated=True，且计数如实反映实际返回的块。"""
    monkeypatch.setattr(preview_mod, "PREVIEW_MAX_CHARS", 10)
    doc_id = "doc-budget"
    await _seed_chunks(
        session_factory,
        doc_id,
        [(i, f"aaaa{i}", f"aaaa{i}") for i in range(5)],
    )

    preview = await _load(session_factory, doc_id)

    assert preview.content == "aaaa0\naaaa1"
    assert preview.truncated is True
    assert preview.returned_chunks == 2
    assert preview.total_chunks == 5
    assert preview.text_provenance == "parser_original"


@pytest.mark.asyncio
async def test_db_last_chunk_budget_cut_is_still_truncated(session_factory, monkeypatch):
    """DB 路径最后一个块被预算截断时也必须报告 truncated。"""
    monkeypatch.setattr(preview_mod, "PREVIEW_MAX_CHARS", 4)
    doc_id = "doc-db-cut"
    await _seed_chunks(session_factory, doc_id, [(0, "0123456789", "0123456789")])

    preview = await _load(session_factory, doc_id)

    assert preview.content == "0123"
    assert preview.truncated is True
    assert (preview.total_chunks, preview.returned_chunks) == (1, 1)


@pytest.mark.asyncio
async def test_chunk_budget_truncation_is_explicit(session_factory, monkeypatch):
    monkeypatch.setattr(preview_mod, "PREVIEW_MAX_CHUNKS", 2)
    doc_id = "doc-chunks"
    await _seed_chunks(
        session_factory,
        doc_id,
        [(i, f"块{i}", f"块{i}") for i in range(4)],
    )

    preview = await _load(session_factory, doc_id)

    assert preview.content == "块0\n块1"
    assert preview.truncated is True
    assert preview.returned_chunks == 2
    assert preview.total_chunks == 4


@pytest.mark.asyncio
async def test_db_rows_never_fall_back_to_es(session_factory, monkeypatch):
    """DB 已有分块行时，即使内容为空也不得被 ES 旧数据顶替。"""
    doc_id = "doc-db-authority"
    await _seed_chunks(session_factory, doc_id, [(0, "", None)])

    es_search = AsyncMock(return_value={"hits": {"total": {"value": 1}, "hits": []}})
    monkeypatch.setattr("app.core.elasticsearch.ElasticsearchTools.search_documents", es_search)

    preview = await _load(session_factory, doc_id)

    es_search.assert_not_called()
    assert preview.content == ""
    assert preview.text_provenance == "none"
    assert preview.total_chunks == 1


@pytest.mark.asyncio
async def test_original_text_without_marker_is_legacy(session_factory):
    """有 original_text 但缺写入方标记（如未来回填）不得被认作原文。"""
    doc_id = "doc-no-marker"
    await _seed_document(session_factory, doc_id)
    async with session_factory() as session:
        session.add(
            _chunk(
                doc_id,
                0,
                BACKGROUND + "甲增强文本",
                "甲原文",
                meta_data={},
            )
        )
        await session.commit()

    preview = await _load(session_factory, doc_id)

    assert preview.content == BACKGROUND + "甲增强文本"
    assert preview.text_provenance == "legacy_unverified"
    assert preview.original_chunk_count == 0


@pytest.mark.asyncio
async def test_es_fallback_uses_original_and_reports_ordering(session_factory, monkeypatch):
    doc_id = "doc-es-only"
    hits = [
        {
            "_source": {
                "chunk_index": 1,
                "chunk_text": BACKGROUND + "乙旧文",
                "original_text": "乙原文",
                "text_provenance": "parser_original",
            }
        },
        {
            "_source": {
                "chunk_index": 0,
                "chunk_text": "甲旧文",
                # 有 original_text 但无 marker：按不可信处理，回退检索文本。
                "original_text": "甲原文",
            }
        },
    ]
    es_search = AsyncMock(return_value={"hits": {"total": {"value": 2}, "hits": hits}})
    monkeypatch.setattr("app.core.elasticsearch.ElasticsearchTools.search_documents", es_search)

    preview = await _load(session_factory, doc_id)

    es_search.assert_awaited_once()
    query = es_search.await_args.args[0]
    # 回退查询必须显式取原文/标记字段并使用有界 size（删字段或丢 size 会静默退化）。
    assert query["size"] == preview_mod.ES_PREVIEW_SIZE
    assert {
        "chunk_text",
        "content",
        "original_text",
        "text_provenance",
        "chunk_index",
        "metadata",
    } <= set(query["_source"])
    assert preview.content == "甲旧文\n乙原文"
    assert preview.text_provenance == "mixed"
    assert (preview.original_chunk_count, preview.legacy_chunk_count) == (1, 1)
    assert (preview.total_chunks, preview.returned_chunks) == (2, 2)
    assert preview.truncated is False


@pytest.mark.asyncio
async def test_es_fallback_reports_page_truncation(session_factory, monkeypatch):
    doc_id = "doc-es-truncated"
    hits = [
        {
            "_source": {
                "chunk_index": 0,
                "chunk_text": "甲旧文",
            }
        }
    ]
    es_search = AsyncMock(return_value={"hits": {"total": {"value": 5}, "hits": hits}})
    monkeypatch.setattr("app.core.elasticsearch.ElasticsearchTools.search_documents", es_search)

    preview = await _load(session_factory, doc_id)

    assert preview.truncated is True
    assert (preview.total_chunks, preview.returned_chunks) == (5, 1)
    assert preview.text_provenance == "legacy_unverified"


@pytest.mark.asyncio
async def test_es_last_hit_budget_cut_is_still_truncated(session_factory, monkeypatch):
    """ES 回退里最后一个 hit 被预算截断时也必须报告 truncated。"""
    monkeypatch.setattr(preview_mod, "PREVIEW_MAX_CHARS", 4)
    hits = [{"_source": {"chunk_index": 0, "chunk_text": "0123456789"}}]
    es_search = AsyncMock(return_value={"hits": {"total": {"value": 1}, "hits": hits}})
    monkeypatch.setattr("app.core.elasticsearch.ElasticsearchTools.search_documents", es_search)

    preview = await _load(session_factory, "doc-es-cut")

    assert preview.content == "0123"
    assert preview.truncated is True
    assert (preview.total_chunks, preview.returned_chunks) == (1, 1)


@pytest.mark.asyncio
async def test_empty_document_reports_none(session_factory, monkeypatch):
    es_search = AsyncMock(return_value={"hits": {"total": {"value": 0}, "hits": []}})
    monkeypatch.setattr("app.core.elasticsearch.ElasticsearchTools.search_documents", es_search)

    preview = await _load(session_factory, "doc-missing")

    assert preview.content == ""
    assert preview.text_provenance == "none"
    assert preview.truncated is False


async def _chunk_ids(factory, document_id: str) -> list[str]:
    async with factory() as session:
        return list(
            (
                await session.execute(
                    select(DocumentChunk.id)
                    .where(DocumentChunk.document_id == document_id)
                    .order_by(DocumentChunk.chunk_index)
                )
            )
            .scalars()
            .all()
        )


@pytest.mark.asyncio
async def test_load_document_chunk_original_and_composite_ids(session_factory):
    """单块预览与全文同口径：原文优先，且兼容 {doc_id}_{chunk_id} 复合 id。"""
    await _seed_chunks(
        session_factory,
        "doc-chunk",
        [(0, "增强一", "原文一"), (1, "增强二", "原文二")],
    )
    ids = await _chunk_ids(session_factory, "doc-chunk")
    async with session_factory() as session:
        got = await load_document_chunk(session, "doc-chunk", ids[1])
        assert got is not None
        assert got.chunk_index == 1
        assert got.text == "原文二"
        assert got.text_provenance == "parser_original"

        composite = await load_document_chunk(session, "doc-chunk", f"doc-chunk_{ids[1]}")
        assert composite == got

        # chunk id 必须与 document_id 同时匹配，不能跨文档读取。
        assert await load_document_chunk(session, "other-doc", ids[1]) is None
        assert await load_document_chunk(session, "doc-chunk", "missing-chunk") is None
        assert await load_document_chunk(session, "doc-chunk", "") is None


@pytest.mark.asyncio
async def test_load_document_chunk_legacy_text_is_marked(session_factory):
    """旧分块没有 parser 原文时回退检索文本，但必须标 legacy_unverified。"""
    await _seed_chunks(session_factory, "doc-legacy", [(0, "增强文本", None)])
    ids = await _chunk_ids(session_factory, "doc-legacy")
    async with session_factory() as session:
        got = await load_document_chunk(session, "doc-legacy", ids[0])
        assert got is not None
        assert got.text == "增强文本"
        assert got.text_provenance == "legacy_unverified"


def test_normalize_chunk_id_only_strips_matching_document_prefix():
    assert normalize_chunk_id("doc-1", "doc-1_abc") == "abc"
    # 非本文档前缀不得去：否则会跨文档猜测 chunk 身份。
    assert normalize_chunk_id("doc-1", "doc-2_abc") == "doc-2_abc"
    assert normalize_chunk_id("doc-1", "  abc  ") == "abc"


@pytest.mark.asyncio
async def test_load_document_chunk_falls_back_to_chunk_index_for_legacy_demo_ids(session_factory):
    """旧 demo/seed 的 ES _id 是 {doc_id}_{chunk_index}（序号非 UUID），需安全回退。"""
    await _seed_chunks(
        session_factory,
        "doc-demo",
        [(0, "块零", None), (1, "块一", None)],
    )
    async with session_factory() as session:
        got = await load_document_chunk(session, "doc-demo", "doc-demo_1")
        assert got is not None
        assert got.chunk_index == 1
        assert got.text == "块一"

        # 纯数字但超出该文档的 chunk 范围：不得跨文档/猜测。
        assert await load_document_chunk(session, "doc-demo", "99") is None
        # 非本文档前缀的复合 id 不剥离，也不会按序号解析。
        assert await load_document_chunk(session, "doc-demo", "other-doc_1") is None


# ── Phase 3A: PDF bbox 归一化、chunk 透出与 /page-image 渲染端点 ──────────


def test_normalize_anchor_bboxes_filters_clamps_and_caps():
    """变异点：
    - 放行 NaN/Inf/零面积/非 dict/page<=0 → 产出脏坐标框；
    - 未 clamp 到 [0, 1] 或未排序 x0<=x1, y0<=y1 → 前端叠框越界；
    - 未限制 MAX_ANCHOR_BBOXES=32 → 超大 JSON 拖垮浏览器渲染。
    """
    from app.services.document_preview import MAX_ANCHOR_BBOXES, normalize_anchor_bboxes

    assert MAX_ANCHOR_BBOXES == 32
    raw = [
        {"page": 1, "x0": -0.2, "y0": 0.6, "x1": 1.4, "y1": 0.2},  # clamp + swap
        {"page": 2, "x0": 0.1, "y0": 0.2, "x1": 0.8, "y1": 0.3},  # valid
        {"page": 0, "x0": 0.1, "y0": 0.2, "x1": 0.8, "y1": 0.3},  # bad page
        {"page": True, "x0": 0.1, "y0": 0.2, "x1": 0.8, "y1": 0.3},  # bool page
        {"page": 1, "x0": float("nan"), "y0": 0.2, "x1": 0.5, "y1": 0.3},  # NaN
        {"page": 1, "x0": 0.1, "y0": float("inf"), "x1": 0.5, "y1": 0.3},  # Inf
        {"page": 1, "x0": 0.5, "y0": 0.2, "x1": 0.5, "y1": 0.3},  # zero width
        {"page": 1, "x0": 0.1, "y0": 0.3, "x1": 0.5, "y1": 0.3},  # zero height
        "not-a-dict",
        {"page": 1, "x0": "bad", "y0": 0.2, "x1": 0.5, "y1": 0.3},
    ]
    normalized = normalize_anchor_bboxes(raw)
    assert normalized == [
        {"page": 1, "x0": 0.0, "y0": 0.2, "x1": 1.0, "y1": 0.6},
        {"page": 2, "x0": 0.1, "y0": 0.2, "x1": 0.8, "y1": 0.3},
    ]
    many = [{"page": 1, "x0": 0.1, "y0": 0.1, "x1": 0.5, "y1": 0.5}] * 50
    assert len(normalize_anchor_bboxes(many)) == 32
    assert normalize_anchor_bboxes(None) == []
    assert normalize_anchor_bboxes("bad") == []


@pytest.mark.asyncio
async def test_load_document_chunk_and_endpoint_expose_section_path_and_bboxes(
    session_factory, monkeypatch
):
    """变异点：
    - load_document_chunk 未 select section_path / anchor_bboxes → 字段恒为空；
    - /documents/{id}/chunk 响应未透出 section_path / anchor_bboxes → 前端无坐标可高亮。
    """
    from types import SimpleNamespace

    from app.api.v1.endpoints import documents as docs_api

    doc_id = "doc-bbox"
    await _seed_document(session_factory, doc_id)
    async with session_factory() as session:
        chunk = _chunk(doc_id, 0, "增强", "原文")
        chunk.section_path = "第三章 违约责任 > 第五条"
        chunk.anchor_bboxes = [
            {"page": 2, "x0": 0.1, "y0": 0.2, "x1": 0.9, "y1": 0.25},
            {"page": 0, "x0": 0.1, "y0": 0.2, "x1": 0.9, "y1": 0.25},  # dropped
        ]
        session.add(chunk)
        await session.commit()
        cid = chunk.id

    async with session_factory() as session:
        got = await load_document_chunk(session, doc_id, cid)
        assert got is not None
        assert got.section_path == "第三章 违约责任 > 第五条"
        assert got.anchor_bboxes == [{"page": 2, "x0": 0.1, "y0": 0.2, "x1": 0.9, "y1": 0.25}]

    fake_doc = SimpleNamespace(id=doc_id, organization_id=1)
    monkeypatch.setattr(docs_api, "get_document_for_user", AsyncMock(return_value=fake_doc))
    async with session_factory() as session:
        resp = await docs_api.get_document_chunk(
            document_id=doc_id,
            chunk_id=cid,
            db=session,
            current_user=SimpleNamespace(id=1, organization_id=1),
        )
    assert resp["success"] is True
    assert resp["data"]["section_path"] == "第三章 违约责任 > 第五条"
    assert resp["data"]["anchor_bboxes"] == [
        {"page": 2, "x0": 0.1, "y0": 0.2, "x1": 0.9, "y1": 0.25}
    ]


@pytest.mark.asyncio
async def test_document_page_image_endpoint_contract_and_guards(monkeypatch):
    """变异点：
    - 未校验 PDF 类型 → 非 PDF 文档进入渲染器；
    - 未映射 page_out_of_range / validation_error → 400，payload_too_large → 413；
    - 跨组织/无权访问未调用 get_document_for_user → 泄露他租户原页；
    - 渲染失败直接回传原始异常/路径 → 信息泄露。
    """
    from types import SimpleNamespace

    from app.api.v1.endpoints import documents as docs_api
    from app.exceptions import AppError, NotFoundError, PayloadTooLargeError, ValidationError
    from app.models.document import DocumentType

    pdf_doc = SimpleNamespace(
        id="doc-pdf",
        filename="contract.pdf",
        file_type=DocumentType.PDF,
        file_path="uploads/contract.pdf",
        organization_id=1,
    )
    user = SimpleNamespace(id=1, organization_id=1)
    monkeypatch.setattr(docs_api, "get_document_for_user", AsyncMock(return_value=pdf_doc))
    monkeypatch.setattr(
        docs_api,
        "render_stored_pdf_page",
        AsyncMock(
            return_value=(
                {
                    "png_b64": "iVBORw0KGgo=",
                    "page_number": 2,
                    "page_count": 5,
                    "width": 1200,
                    "height": 1600,
                },
                None,
                None,
            )
        ),
    )

    resp = await docs_api.get_document_page_image(
        document_id="doc-pdf", page=2, db=AsyncMock(), current_user=user
    )
    assert resp == {
        "success": True,
        "data": {
            "document_id": "doc-pdf",
            "page_number": 2,
            "page_count": 5,
            "width": 1200,
            "height": 1600,
            "content_type": "image/png",
            "image_base64": "iVBORw0KGgo=",
        },
    }

    # 非 PDF 拒绝 400
    txt_doc = SimpleNamespace(
        id="doc-txt",
        filename="notes.txt",
        file_type=DocumentType.TXT,
        file_path="uploads/notes.txt",
        organization_id=1,
    )
    monkeypatch.setattr(docs_api, "get_document_for_user", AsyncMock(return_value=txt_doc))
    with pytest.raises(ValidationError) as exc_txt:
        await docs_api.get_document_page_image(
            document_id="doc-txt", page=1, db=AsyncMock(), current_user=user
        )
    assert exc_txt.value.status_code == 400

    # 越界页码 / 非 %PDF- -> 400
    monkeypatch.setattr(docs_api, "get_document_for_user", AsyncMock(return_value=pdf_doc))
    for code in ("page_out_of_range", "validation_error"):
        monkeypatch.setattr(
            docs_api,
            "render_stored_pdf_page",
            AsyncMock(return_value=(None, code, "invalid page or pdf")),
        )
        with pytest.raises(ValidationError):
            await docs_api.get_document_page_image(
                document_id="doc-pdf", page=99, db=AsyncMock(), current_user=user
            )

    # 超大 PDF -> 413
    monkeypatch.setattr(
        docs_api,
        "render_stored_pdf_page",
        AsyncMock(return_value=(None, "payload_too_large", "too large")),
    )
    with pytest.raises(PayloadTooLargeError) as exc_413:
        await docs_api.get_document_page_image(
            document_id="doc-pdf", page=1, db=AsyncMock(), current_user=user
        )
    assert exc_413.value.status_code == 413

    # 内部渲染失败不得泄露底层路径
    monkeypatch.setattr(
        docs_api,
        "render_stored_pdf_page",
        AsyncMock(return_value=(None, "render_failed", "/secret/path/boom.pdf")),
    )
    with pytest.raises(AppError) as exc_500:
        await docs_api.get_document_page_image(
            document_id="doc-pdf", page=1, db=AsyncMock(), current_user=user
        )
    assert "/secret/path" not in exc_500.value.message

    # 无权/跨组织原样透传 404
    monkeypatch.setattr(
        docs_api, "get_document_for_user", AsyncMock(side_effect=NotFoundError("not found"))
    )
    with pytest.raises(NotFoundError):
        await docs_api.get_document_page_image(
            document_id="doc-other", page=1, db=AsyncMock(), current_user=user
        )
