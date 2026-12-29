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
        {"page": 1, "x0": -0.2, "y0": 0.6, "x1": 1.4, "y1": 0.2},  # clamp + y swap
        {"page": 2, "x0": 0.8, "y0": 0.2, "x1": 0.1, "y1": 0.3},  # x swap
        {"page": 3, "x0": 0.123456, "y0": 0.2, "x1": 0.5, "y1": 0.4},  # round to 4dp
        {"page": 0, "x0": 0.1, "y0": 0.2, "x1": 0.8, "y1": 0.3},  # bad page
        {"page": -1, "x0": 0.1, "y0": 0.2, "x1": 0.8, "y1": 0.3},  # negative page
        {"page": 1.5, "x0": 0.1, "y0": 0.2, "x1": 0.8, "y1": 0.3},  # float page
        {"page": True, "x0": 0.1, "y0": 0.2, "x1": 0.8, "y1": 0.3},  # bool page
        {"page": 1, "x0": True, "y0": False, "x1": 0.5, "y1": 0.5},  # bool coords
        {"page": 1, "x0": float("nan"), "y0": 0.2, "x1": 0.5, "y1": 0.3},  # NaN
        {"page": 1, "x0": float("-inf"), "y0": 0.2, "x1": 0.5, "y1": 0.3},  # -Inf
        {"page": 1, "x0": 0.1, "y0": float("inf"), "x1": 0.5, "y1": 0.3},  # +Inf
        {"page": 1, "y0": 0.2, "x1": 0.5, "y1": 0.3},  # missing coord (TypeError)
        {"page": 1, "x0": 0.5, "y0": 0.2, "x1": 0.5, "y1": 0.3},  # zero width
        {"page": 1, "x0": 0.1, "y0": 0.3, "x1": 0.5, "y1": 0.3},  # zero height
        {"page": 1, "x0": -0.5, "y0": 0.1, "x1": -0.1, "y1": 0.4},  # post-clamp zero area
        {"page": 1, "x0": 0.1, "y0": 0.1, "x1": 0.10001, "y1": 0.4},  # post-round zero area
        "not-a-dict",
        {"page": 1, "x0": "bad", "y0": 0.2, "x1": 0.5, "y1": 0.3},
    ]
    normalized = normalize_anchor_bboxes(raw)
    assert normalized == [
        {"page": 1, "x0": 0.0, "y0": 0.2, "x1": 1.0, "y1": 0.6},
        {"page": 2, "x0": 0.1, "y0": 0.2, "x1": 0.8, "y1": 0.3},
        {"page": 3, "x0": 0.1235, "y0": 0.2, "x1": 0.5, "y1": 0.4},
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
    - 未校验 PDF 类型 / 路由权限依赖 → 非 PDF 或越权请求进入渲染器；
    - 未映射 page_out_of_range / validation_error / payload_too_large / render_busy；
    - 400/500 直接回传原始异常或路径 → 信息泄露。
    """
    from types import SimpleNamespace

    from app.api.v1.endpoints import documents as docs_api
    from app.exceptions import (
        AppError,
        AuthorizationError,
        NotFoundError,
        PayloadTooLargeError,
        ServiceUnavailableError,
        ValidationError,
    )
    from app.models.document import DocumentType

    # Verify FastAPI route metadata has scope/permission deps and page Query bounds
    route = next(
        r for r in docs_api.router.routes if getattr(r, "path", None) == "/{document_id}/page-image"
    )
    assert "GET" in route.methods
    assert len(route.dependencies) >= 2
    page_param = next(p for p in route.dependant.query_params if p.name == "page")
    meta_str = str(page_param.field_info.metadata)
    assert "ge=1" in meta_str and "le=5000" in meta_str

    pdf_doc = SimpleNamespace(
        id="doc-pdf",
        filename="contract.pdf",
        file_type=DocumentType.PDF,
        file_path="uploads/contract.pdf",
        organization_id=1,
    )
    str_pdf_doc = SimpleNamespace(
        id="doc-pdf-str",
        filename="noext",
        file_type="pdf",
        file_path="uploads/contract.pdf",
        organization_id=1,
    )
    user = SimpleNamespace(id=1, organization_id=1)
    monkeypatch.setattr(docs_api, "get_document_for_user", AsyncMock(return_value=pdf_doc))
    render_mock = AsyncMock(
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
    )
    monkeypatch.setattr(docs_api, "render_stored_pdf_page", render_mock)

    resp = await docs_api.get_document_page_image(
        document_id="doc-pdf", page=2, db=AsyncMock(), current_user=user
    )
    render_mock.assert_awaited_once_with("uploads/contract.pdf", 2)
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

    # file_type="pdf" string branch
    monkeypatch.setattr(docs_api, "get_document_for_user", AsyncMock(return_value=str_pdf_doc))
    resp_str = await docs_api.get_document_page_image(
        document_id="doc-pdf-str", page=2, db=AsyncMock(), current_user=user
    )
    assert resp_str["success"] is True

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
    assert exc_txt.value.error_code == "NOT_A_PDF_DOCUMENT"

    # 越界页码 / 非 %PDF- -> 400 且不泄露内部消息
    monkeypatch.setattr(docs_api, "get_document_for_user", AsyncMock(return_value=pdf_doc))
    for code, expected_err in (
        ("page_out_of_range", "PAGE_OUT_OF_RANGE"),
        ("validation_error", "VALIDATION_ERROR"),
    ):
        monkeypatch.setattr(
            docs_api,
            "render_stored_pdf_page",
            AsyncMock(return_value=(None, code, "/secret/leak.pdf")),
        )
        with pytest.raises(ValidationError) as exc_val:
            await docs_api.get_document_page_image(
                document_id="doc-pdf", page=99, db=AsyncMock(), current_user=user
            )
        assert exc_val.value.error_code == expected_err
        assert "/secret/leak" not in exc_val.value.message

    # 超大 PDF / 资源超限 -> 413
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
    assert exc_413.value.error_code == "PDF_TOO_LARGE"

    # 并发繁忙 -> 503
    monkeypatch.setattr(
        docs_api,
        "render_stored_pdf_page",
        AsyncMock(return_value=(None, "render_busy", "busy")),
    )
    with pytest.raises(ServiceUnavailableError) as exc_503:
        await docs_api.get_document_page_image(
            document_id="doc-pdf", page=1, db=AsyncMock(), current_user=user
        )
    assert exc_503.value.status_code == 503
    assert exc_503.value.error_code == "PDF_RENDER_BUSY"

    # 内部渲染失败 / (None, None, None) / 意外异常均不得泄露路径
    for side in (
        AsyncMock(return_value=(None, "render_failed", "/secret/path/boom.pdf")),
        AsyncMock(return_value=(None, None, None)),
        AsyncMock(side_effect=RuntimeError("/secret/boom")),
    ):
        monkeypatch.setattr(docs_api, "render_stored_pdf_page", side)
        with pytest.raises(AppError) as exc_500:
            await docs_api.get_document_page_image(
                document_id="doc-pdf", page=1, db=AsyncMock(), current_user=user
            )
        assert exc_500.value.error_code == "PDF_RENDER_FAILED"
        assert "/secret" not in exc_500.value.message

    # 无权/跨组织原样透传 404 / 403
    for auth_exc in (NotFoundError("not found"), AuthorizationError("forbidden")):
        monkeypatch.setattr(docs_api, "get_document_for_user", AsyncMock(side_effect=auth_exc))
        with pytest.raises(type(auth_exc)):
            await docs_api.get_document_page_image(
                document_id="doc-other", page=1, db=AsyncMock(), current_user=user
            )


@pytest.mark.asyncio
async def test_render_stored_pdf_page_guards_and_cleanup(monkeypatch, tmp_path):
    """Direct unit tests for render_stored_pdf_page & worker render_page_png payload."""
    import asyncio
    import json
    import os
    from types import SimpleNamespace

    from app.agent.tools import doc_navigation as nav
    from app.core import minio_client as mc
    from app.services import document_parser as dp
    from app.services import document_parser_worker as worker

    # Invalid page numbers and unsafe object names
    for bad_page in (True, 0, -1, "1"):
        meta, code, _ = await nav.render_stored_pdf_page("uploads/a.pdf", bad_page)  # type: ignore[arg-type]
        assert meta is None and code == "validation_error"
    for bad_name in ("../a.pdf", "/abs.pdf", "a.pdf\x00", "a.txt", ""):
        meta, code, _ = await nav.render_stored_pdf_page(bad_name, 1)
        assert meta is None and code == "validation_error"

    # Pre-download stat_object size cap prevents fget_object
    fget_calls = 0

    def _stat_big(*_a, **_kw):
        return SimpleNamespace(size=nav._INSPECT_MAX_PDF_BYTES + 1)

    def _fget_write(bucket, obj, dest):
        nonlocal fget_calls
        fget_calls += 1
        with open(dest, "wb") as fh:
            fh.write(b"%PDF-1.4 test")

    monkeypatch.setattr(mc.minio_client, "stat_object", _stat_big)
    monkeypatch.setattr(mc.minio_client, "fget_object", _fget_write)
    meta, code, _ = await nav.render_stored_pdf_page("uploads/big.pdf", 1)
    assert meta is None and code == "payload_too_large" and fget_calls == 0

    # Post-download size cap + temp cleanup
    captured_paths: list[str] = []

    def _stat_missing_size(*_a, **_kw):
        return SimpleNamespace(size=None)

    def _fget_huge(bucket, obj, dest):
        captured_paths.append(dest)
        with open(dest, "wb") as fh:
            fh.truncate(nav._INSPECT_MAX_PDF_BYTES + 1)

    monkeypatch.setattr(mc.minio_client, "stat_object", _stat_missing_size)
    monkeypatch.setattr(mc.minio_client, "fget_object", _fget_huge)
    meta, code, _ = await nav.render_stored_pdf_page("uploads/huge.pdf", 1)
    assert meta is None and code == "payload_too_large"
    assert captured_paths and all(not os.path.exists(p) for p in captured_paths)

    # Non-%PDF- magic header rejected and cleaned up
    captured_paths.clear()

    def _fget_not_pdf(bucket, obj, dest):
        captured_paths.append(dest)
        with open(dest, "wb") as fh:
            fh.write(b"NOT_PDF")

    monkeypatch.setattr(mc.minio_client, "fget_object", _fget_not_pdf)
    meta, code, _ = await nav.render_stored_pdf_page("uploads/fake.pdf", 1)
    assert meta is None and code == "validation_error"
    assert captured_paths and all(not os.path.exists(p) for p in captured_paths)

    # Valid PDF header: isolated dispatch, RESOURCE_LIMIT -> payload_too_large,
    # fixed safe error messages (no path echo)
    def _fget_valid(bucket, obj, dest):
        captured_paths.append(dest)
        with open(dest, "wb") as fh:
            fh.write(b"%PDF-1.4\n%%EOF")

    monkeypatch.setattr(mc.minio_client, "fget_object", _fget_valid)
    monkeypatch.setattr(dp, "_pdf_isolation_enabled", lambda: True)
    ok_meta = {"png_b64": "YWJj", "page_number": 1, "page_count": 3, "width": 600, "height": 800}
    with monkeypatch.context() as mp:
        mp.setattr(nav, "render_pdf_page_image_isolated", AsyncMock(return_value=(ok_meta, None)))
        meta, code, err = await nav.render_stored_pdf_page("uploads/ok.pdf", 1)
        assert meta == ok_meta and code is None and err is None

        for raw_err, expected_code in (
            (f"{nav._PDF_RESOURCE_LIMIT_PREFIX}stream limit /secret", "payload_too_large"),
            ("Page 99 out of range /secret/path", "page_out_of_range"),
            ("Invalid PDF header /secret/path", "validation_error"),
            ("Page exceeds pixel budget /secret/path", "validation_error"),
            ("unexpected boom /secret/path", "render_failed"),
        ):
            mp.setattr(
                nav, "render_pdf_page_image_isolated", AsyncMock(return_value=(None, raw_err))
            )
            meta, code, msg = await nav.render_stored_pdf_page("uploads/err.pdf", 1)
            assert meta is None and code == expected_code
            assert "/secret" not in (msg or "")

    # Inline DocumentResourceLimitError -> payload_too_large
    monkeypatch.setattr(dp, "_pdf_isolation_enabled", lambda: False)

    def _raise_limit(_path, _page):
        raise dp.DocumentResourceLimitError("too many streams", limit_type="streams", limit=10)

    monkeypatch.setattr(nav, "_render_pdf_page_with_meta", _raise_limit)
    meta, code, msg = await nav.render_stored_pdf_page("uploads/bomb.pdf", 1)
    assert meta is None and code == "payload_too_large" and "streams" not in (msg or "")

    # Unexpected exception does not leak message/path
    monkeypatch.setattr(
        mc.minio_client,
        "stat_object",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("/secret")),
    )
    meta, code, msg = await nav.render_stored_pdf_page("uploads/boom.pdf", 1)
    assert meta is None and code == "render_failed" and "/secret" not in (msg or "")
    assert all(not os.path.exists(p) for p in captured_paths)

    # render_pdf_page_image_isolated: empty png_b64 rejected, kind=limit prefixed,
    # CancelledError terminates worker subprocess
    monkeypatch.setattr(dp, "_pdf_isolation_enabled", lambda: True)

    class _FakeProc:
        def __init__(self, result_file: str, msg_dict: dict | None = None, hang: bool = False):
            self.returncode = None
            self._result_file = result_file
            self._msg = msg_dict
            self._hang = hang

        async def communicate(self, _data):
            if self._hang:
                await asyncio.sleep(30)
            if self._msg is not None:
                with open(self._result_file, "w", encoding="utf-8") as fh:
                    json.dump(self._msg, fh)
            self.returncode = 0
            return b"", b""

    for payload_out, expect_substr in (
        (
            {
                "kind": "ok",
                "png_b64": "",
                "page_number": 1,
                "page_count": 1,
                "width": 10,
                "height": 10,
            },
            "failed",
        ),
        ({"kind": "limit", "message": "pdf bomb"}, nav._PDF_RESOURCE_LIMIT_PREFIX),
    ):

        async def _spawn_msg(*cmd, _msg=payload_out, **_kw):
            return _FakeProc(cmd[3], _msg)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn_msg)
        res_meta, res_err = await nav.render_pdf_page_image_isolated(str(tmp_path / "a.pdf"), 1)
        assert res_meta is None and expect_substr in (res_err or "")

    terminated = []

    async def _spawn_hang(*cmd, **_kw):
        return _FakeProc(cmd[3], hang=True)

    async def _fake_term(proc):
        terminated.append(proc)
        proc.returncode = -9

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn_hang)
    monkeypatch.setattr(dp, "_terminate_pdf_worker", _fake_term)
    task = asyncio.create_task(nav.render_pdf_page_image_isolated(str(tmp_path / "hang.pdf"), 1))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(terminated) == 1

    # Direct worker run_payload test for render_page_png forwarding full metadata
    written = []
    monkeypatch.setattr(nav, "_render_pdf_page_with_meta", lambda _p, _pg: (ok_meta, None))
    worker.run_payload(
        {"op": "render_page_png", "file_path": "a.pdf", "page_number": 1},
        write_result=written.append,
    )
    assert written == [{"kind": "ok", **ok_meta}]


@pytest.mark.asyncio
async def test_load_current_chunk_state_normalizes_bboxes_and_caps_section_path(session_factory):
    """Direct SQLite test for load_current_chunk_state Phase 3A columns."""
    from app.services.citation_state_service import load_current_chunk_state

    await _seed_document(session_factory, "doc-st-1")
    async with session_factory() as session:
        c1 = _chunk("doc-st-1", 0, "正文", "正文")
        c1.id = "chunk-st-1"
        c1.section_path = "章" * 600
        c1.anchor_bboxes = [
            {"page": 1, "x0": -0.1, "y0": 0.2, "x1": 1.2, "y1": 0.4},
            {"page": 0, "x0": 0.1, "y0": 0.2, "x1": 0.5, "y1": 0.3},
        ]
        c2 = _chunk("doc-st-1", 1, "空章节", "空章节")
        c2.id = "chunk-st-2"
        c2.section_path = ""
        c2.anchor_bboxes = None
        session.add(c1)
        session.add(c2)
        await session.commit()

    async with session_factory() as session:
        state = await load_current_chunk_state(
            session, ["chunk-st-1", "chunk-st-2"], organization_id=1
        )
    assert len(state["chunk-st-1"]["section_path"]) == 500
    assert state["chunk-st-1"]["anchor_bboxes"] == [
        {"page": 1, "x0": 0.0, "y0": 0.2, "x1": 1.0, "y1": 0.4}
    ]
    assert state["chunk-st-2"]["section_path"] is None
    assert state["chunk-st-2"]["anchor_bboxes"] == []


@pytest.mark.asyncio
async def test_render_stored_pdf_page_busy_semaphore(monkeypatch):
    """Holding all render semaphore slots must fail fast with render_busy."""
    from app.agent.tools import doc_navigation as nav

    monkeypatch.setattr(nav, "_PDF_RENDER_SEMAPHORE_WAIT_SECONDS", 0.05)
    sem = nav._get_pdf_render_semaphore()
    for _ in range(nav._MAX_CONCURRENT_PDF_RENDERS):
        await sem.acquire()
    try:
        meta, code, msg = await nav.render_stored_pdf_page("uploads/ok.pdf", 1)
        assert meta is None
        assert code == "render_busy"
        assert "繁忙" in (msg or "")
    finally:
        for _ in range(nav._MAX_CONCURRENT_PDF_RENDERS):
            sem.release()
