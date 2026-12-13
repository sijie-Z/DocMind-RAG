"""批次 79：引用完整性残余闭环（Agent DTO / 指纹 / 独立核验 / 导出 / 公开面）。

变异点（任一实现被放宽 → 对应用例红）：
- Agent 来源卡丢失 locator（document/version/chunk/page/clause/range/quote/hash）
  → test_agent_payload_and_extract_keep_unified_citation_dto；
- stale 引用仍 verified=true → test_stale_citation_is_never_verified；
- quote 只与自身比较 / 不查存储原文 → test_quote_verification_is_independent_*；
- 导出/JSON/Markdown/CSV 缺新字段 → test_export_surfaces_include_new_fields；
- 指纹变化不判 stale → test_document_process_fingerprint_change_is_stale；
- 公开分享泄露非白名单字段 → test_public_share_allowlist_only_locator_fields。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 — 填充 Base.metadata
from app.agent.commands.builtins import _citation_export_line, _export_csv, _message_sources
from app.agent.core_tools import _build_search_payload
from app.api.v1.endpoints.chat import _PUBLIC_SOURCE_FIELDS, _extract_agent_sources
from app.core.database import Base
from app.models.document import Document, DocumentChunk, DocumentStatus, DocumentType
from app.rag.citation_integrity import (
    CITATION_FIELDS,
    build_citation,
    chunk_text_sha256,
    citation_view_camel,
    citation_view_snake,
    document_process_fingerprint,
    mark_stale,
    normalize_stored_citation,
    quote_sha256,
    verify_quote_against_stored_source,
)
from app.rag.source_provenance import COMPAT, PARSER_ORIGINAL, STRICT
from app.services.citation_verification_service import verify_retrieval_results

DOC_ID = "doc-b79"
CHUNK_ID = "chunk-b79"
TEXT = "第十二条 引用必须可定位。第十三条 引用过期必须显式标注。"
QUERY = "引用"
VERSION = 4
CONTENT_SHA = "c" * 64


@pytest.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'batch79.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        db.add(
            Document(
                id=DOC_ID,
                filename="legal.md",
                file_path="legal.md",
                file_size=1,
                file_type=DocumentType.TXT,
                status=DocumentStatus.INDEXED,
                organization_id=1,
                uploaded_by=1,
                version_seq=VERSION,
                content_sha256=CONTENT_SHA,
            )
        )
        db.add(
            DocumentChunk(
                id=CHUNK_ID,
                document_id=DOC_ID,
                document_version=VERSION,
                chunk_sha256=chunk_text_sha256(TEXT),
                chunk_index=0,
                chunk_text=TEXT,
                original_text=TEXT,
                chunk_length=len(TEXT),
                start_pos=100,
                end_pos=140,
                page_number=3,
            )
        )
        await db.commit()
        yield db
    await engine.dispose()


def _result(**overrides):
    base = {
        "document_id": DOC_ID,
        "document_version": VERSION,
        "chunk_id": CHUNK_ID,
        "chunk_sha256": chunk_text_sha256(TEXT),
        "document_process_fingerprint": document_process_fingerprint(VERSION, CONTENT_SHA),
        "page_number": 3,
        "clause_no": [12],
        "start_pos": 100,
        "end_pos": 140,
        "original_text": TEXT,
        "text": TEXT,
        "snippet": TEXT,
        "text_provenance": PARSER_ORIGINAL,
        "filename": "legal.md",
        "score": 0.9,
    }
    base.update(overrides)
    return base


def _citation(**overrides):
    base = {
        "document_id": DOC_ID,
        "document_version": VERSION,
        "chunk_id": CHUNK_ID,
        "chunk_sha256": chunk_text_sha256(TEXT),
        "document_process_fingerprint": document_process_fingerprint(VERSION, CONTENT_SHA),
        "page": 3,
        "clause_no": [12],
        "start_pos": 100,
        "end_pos": 140,
        "quote": TEXT,
        "quote_sha256": quote_sha256(TEXT),
        "stale": False,
        "live_source_stale": False,
        "verified": True,
        "text_provenance": PARSER_ORIGINAL,
    }
    base.update(overrides)
    return base


def test_unified_dto_has_fingerprint_and_live_stale_fields():
    citation = build_citation(_result(), query=QUERY, mode=STRICT)
    assert citation is not None
    snake = citation_view_snake(citation)
    for field in CITATION_FIELDS:
        assert field in snake
    assert snake["document_process_fingerprint"] == document_process_fingerprint(
        VERSION, CONTENT_SHA
    )
    assert snake["live_source_stale"] is False
    camel = citation_view_camel(citation)
    assert camel["documentProcessFingerprint"] == snake["document_process_fingerprint"]
    assert camel["liveSourceStale"] is False
    # legacy 记录补字段但不伪造指纹/核验。
    legacy = normalize_stored_citation({"chunkId": "old"})
    assert legacy["documentProcessFingerprint"] is None
    assert legacy["liveSourceStale"] is False
    assert legacy["verified"] is False


def test_stale_citation_is_never_verified():
    citation = _citation()
    stale = mark_stale(
        citation,
        current_chunk={
            "chunk_sha256": chunk_text_sha256("完全不同的新正文"),
            "document_version": VERSION + 1,
            "document_process_fingerprint": document_process_fingerprint(VERSION + 1, "e" * 64),
            "text": "完全不同的新正文",
        },
    )
    assert stale["stale"] is True
    assert stale["live_source_stale"] is True
    assert stale["verified"] is False
    # 旧记录即使带着 verified=true，只要 stale 也必须收敛为 false。
    normalized = normalize_stored_citation({**citation, "stale": True, "verified": True})
    assert normalized["verified"] is False
    # 构建期同样禁止 stale 输入产出 verified 引用。
    built_stale = build_citation(_result(live_source_stale=True), query=QUERY, mode=STRICT)
    assert built_stale is not None
    assert built_stale["stale"] is True and built_stale["verified"] is False


def test_document_process_fingerprint_change_is_stale():
    changed = mark_stale(
        _citation(),
        current_chunk={
            "chunk_sha256": chunk_text_sha256(TEXT),
            "document_version": VERSION,
            "document_process_fingerprint": "f" * 64,
            "text": TEXT,
        },
    )
    assert changed["stale"] is True
    assert "document_process_fingerprint_changed" in changed["stale_reasons"]
    assert changed["verified"] is False


def test_quote_verification_is_independent_not_self_referential():
    citation = _citation()
    ok = verify_quote_against_stored_source(
        citation,
        TEXT,
        stored_chunk_sha256=chunk_text_sha256(TEXT),
        stored_document_version=VERSION,
        stored_document_process_fingerprint=document_process_fingerprint(VERSION, CONTENT_SHA),
    )
    assert ok["verified"] is True and ok["reasons"] == []

    # 变异：把 quote 与自身比较（或信任 citations 自带 hash）→ drift 仍绿。
    drifted = verify_quote_against_stored_source(
        citation,
        "存储原文已被改写，不再包含该引用。",
        stored_chunk_sha256=chunk_text_sha256("存储原文已被改写，不再包含该引用。"),
        stored_document_version=VERSION,
    )
    assert drifted["verified"] is False
    assert "quote_drift" in drifted["reasons"]

    unavailable = verify_quote_against_stored_source(citation, None)
    assert unavailable["verified"] is False
    assert "source_unavailable" in unavailable["reasons"]

    bad_hash = verify_quote_against_stored_source(
        _citation(quote_sha256="0" * 64), TEXT, stored_chunk_sha256=chunk_text_sha256(TEXT)
    )
    assert bad_hash["verified"] is False
    assert "quote_hash_mismatch" in bad_hash["reasons"]


@pytest.mark.asyncio
async def test_generation_verification_reads_stored_source(session):
    results = await verify_retrieval_results(
        [_result()], query=QUERY, mode=STRICT, db=session, surface="test"
    )
    assert len(results) == 1
    verified = results[0]
    assert verified["citation_verification"] == "verified"
    assert verified["original_text"] == TEXT
    assert verified["document_process_fingerprint"] == document_process_fingerprint(
        VERSION, CONTENT_SHA
    )
    citation = build_citation(verified, query=QUERY, mode=STRICT)
    assert citation is not None and citation["verified"] is True
    assert citation["document_process_fingerprint"] == document_process_fingerprint(
        VERSION, CONTENT_SHA
    )


@pytest.mark.asyncio
async def test_generation_verification_fails_closed_on_snapshot_drift(session):
    # ES 快照谎称 parser_original，但正文与存储 chunk hash 不一致。
    tampered = _result(original_text="被篡改的检索快照")
    strict_out = await verify_retrieval_results(
        [tampered], query=QUERY, mode=STRICT, db=session, surface="test"
    )
    assert strict_out == [], "strict 不得把漂移快照当证据"

    compat_out = await verify_retrieval_results(
        [tampered], query=QUERY, mode=COMPAT, db=session, surface="test"
    )
    assert len(compat_out) == 1
    assert compat_out[0]["verified"] is False
    assert compat_out[0]["text_provenance"] == "legacy_unverified"

    missing = _result(chunk_id="chunk-deleted")
    assert (
        await verify_retrieval_results(
            [missing], query=QUERY, mode=STRICT, db=session, surface="test"
        )
        == []
    )

    version_changed = _result(document_version=VERSION + 1)
    assert (
        await verify_retrieval_results(
            [version_changed], query=QUERY, mode=STRICT, db=session, surface="test"
        )
        == []
    )

    fingerprint_changed = _result(document_process_fingerprint="f" * 64)
    assert (
        await verify_retrieval_results(
            [fingerprint_changed], query=QUERY, mode=STRICT, db=session, surface="test"
        )
        == []
    )

    document_changed = _result(document_id="doc-other")
    assert (
        await verify_retrieval_results(
            [document_changed], query=QUERY, mode=STRICT, db=session, surface="test"
        )
        == []
    )


@pytest.mark.asyncio
async def test_generation_verification_store_unavailable_fails_closed():
    class _BrokenSession:
        async def execute(self, *_args, **_kwargs):
            raise RuntimeError("db down")

    assert (
        await verify_retrieval_results(
            [_result()], query=QUERY, mode=STRICT, db=_BrokenSession(), surface="test"
        )
        == []
    )
    compat_out = await verify_retrieval_results(
        [_result()], query=QUERY, mode=COMPAT, db=_BrokenSession(), surface="test"
    )
    assert compat_out[0]["verified"] is False


@pytest.mark.asyncio
async def test_legacy_citation_health_metric_is_real_counts(monkeypatch, tmp_path):
    """健康指标必须来自真实 COUNT；legacy/未知不得伪装成 0/ok。"""
    import app.bootstrap as bootstrap

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'health.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        db.add(
            Document(
                id="doc-health",
                filename="health.md",
                file_path="health.md",
                file_size=1,
                file_type=DocumentType.TXT,
                status=DocumentStatus.INDEXED,
                organization_id=1,
                uploaded_by=1,
                version_seq=1,
                content_sha256=None,
            )
        )
        db.add_all(
            [
                DocumentChunk(
                    id="chunk-legacy",
                    document_id="doc-health",
                    document_version=1,
                    chunk_sha256=chunk_text_sha256("旧检索文本"),
                    chunk_index=0,
                    chunk_text="旧检索文本",
                    original_text=None,
                    chunk_length=5,
                ),
                DocumentChunk(
                    id="chunk-original",
                    document_id="doc-health",
                    document_version=1,
                    chunk_sha256=chunk_text_sha256(TEXT),
                    chunk_index=1,
                    chunk_text=TEXT,
                    original_text=TEXT,
                    chunk_length=len(TEXT),
                ),
            ]
        )
        await db.commit()
    monkeypatch.setattr("app.core.database.AsyncSessionLocal", factory)
    monkeypatch.setattr(bootstrap, "_citation_inventory_cache", None)

    payload = await bootstrap._citation_inventory_health()
    assert payload["status"] == "needs_reindex"
    assert payload["total_chunks"] == 2
    assert payload["legacy_chunks"] == 1
    assert payload["legacy_documents"] == 1
    assert payload["legacy_ratio"] == 0.5
    assert payload["provenance_mode"] == "strict"
    await engine.dispose()


def test_agent_payload_and_extract_keep_unified_citation_dto():
    citation = citation_view_camel(build_citation(_result(), query=QUERY, mode=STRICT))
    entry = (
        0.9,
        0.77,
        "legal.md",
        DOC_ID,
        TEXT,
        PARSER_ORIGINAL,
        CHUNK_ID,
        citation,
    )
    payload = json.loads(_build_search_payload([entry], include_evidence=True))
    source = payload["sources"][0]
    for field in (
        "documentId",
        "documentVersion",
        "chunkId",
        "pageNumber",
        "clauseNo",
        "startPos",
        "endPos",
        "quote",
        "quoteSha256",
        "chunkSha256",
        "documentProcessFingerprint",
        "stale",
        "liveSourceStale",
        "verified",
        "textProvenance",
    ):
        assert field in source, f"Agent 来源卡缺字段 {field}"
    assert source["documentId"] == DOC_ID
    assert source["quote"] in TEXT
    assert source["verified"] is True

    extracted: list[dict] = []
    _extract_agent_sources(json.dumps(payload, ensure_ascii=False), extracted)
    assert extracted[0]["documentProcessFingerprint"] == source["documentProcessFingerprint"]
    assert extracted[0]["liveSourceStale"] is False
    assert extracted[0]["verified"] is True
    # chat.py 的来源透传必须保留全部 locator/quote/hash 字段；删掉任一项 → 本用例红。
    assert extracted[0]["clauseNo"] == [12]
    assert extracted[0]["startPos"] == 100
    assert extracted[0]["endPos"] == 140
    assert extracted[0]["quoteSha256"] == source["quoteSha256"]
    assert extracted[0]["chunkSha256"] == source["chunkSha256"]
    assert extracted[0]["documentVersion"] == VERSION
    assert extracted[0]["chunkId"] == CHUNK_ID
    assert extracted[0]["pageNumber"] == 3


def test_export_surfaces_include_new_fields():
    source = normalize_stored_citation(
        citation_view_camel(build_citation(_result(), query=QUERY, mode=STRICT))
    )
    message = SimpleNamespace(
        meta_data={"sources": [source]},
        content="回答正文",
        created_at=None,
        message_type=SimpleNamespace(value="assistant"),
    )
    # dict 形状的 legacy meta_data 也必须解析（旧实现 json.loads(dict) 静默丢卡）。
    assert (
        _message_sources(message)[0]["documentProcessFingerprint"]
        == source["documentProcessFingerprint"]
    )

    markdown = _citation_export_line(source, 1)
    assert "处理指纹" in markdown
    assert "第 3 页" in markdown and "字符 100-140" in markdown
    assert "实时源已变化" not in markdown

    # liveSourceStale 正向分支：只测 False 会让删除该提示的变异存活。
    stale_source = {**source, "stale": True, "liveSourceStale": True, "verified": False}
    stale_markdown = _citation_export_line(stale_source, 1)
    assert "实时源已变化" in stale_markdown
    assert "原文已更新" in stale_markdown
    assert "未核验" in stale_markdown, "stale 的 parser 原文引用必须显式标注未核验"
    stale_csv = _export_csv([message], [[stale_source]])
    import csv as csv_module
    import io as io_module

    csv_rows = list(csv_module.reader(io_module.StringIO(stale_csv)))
    stale_row = dict(zip(csv_rows[0], csv_rows[1], strict=True))
    assert stale_row["stale"] == "true"
    assert stale_row["live_source_stale"] == "true"
    assert stale_row["verified"] == "false"

    csv_text = _export_csv([message], [[source]])
    header = csv_text.splitlines()[0]
    for column in (
        "document_version",
        "chunk_id",
        "page",
        "quote",
        "quote_sha256",
        "chunk_sha256",
        "document_process_fingerprint",
        "stale",
        "live_source_stale",
        "verified",
        "text_provenance",
    ):
        assert column in header
    assert str(VERSION) in csv_text and CHUNK_ID in csv_text


def test_public_share_allowlist_only_locator_fields():
    source = citation_view_camel(build_citation(_result(), query=QUERY, mode=STRICT))
    source.update(
        {
            "filename": "secret.pdf",
            "file_path": "/srv/secret.pdf",
            "organization_id": 7,
            "uploadedBy": 9,
            "knowledge_base_id": "kb-secret",
        }
    )
    filtered = {key: value for key, value in source.items() if key in _PUBLIC_SOURCE_FIELDS}
    for field in (
        "documentId",
        "documentVersion",
        "chunkId",
        "pageNumber",
        "clauseNo",
        "startPos",
        "endPos",
        "quote",
        "quoteSha256",
        "chunkSha256",
        "documentProcessFingerprint",
        "stale",
        "liveSourceStale",
        "verified",
        "textProvenance",
    ):
        assert field in filtered
    for forbidden in (
        "filename",
        "file_path",
        "organization_id",
        "uploadedBy",
        "knowledge_base_id",
    ):
        assert forbidden not in filtered
