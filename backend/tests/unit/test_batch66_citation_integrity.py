"""批次 66 P0-1/P11：引用完整性 / 稳定证据身份判别测试。

变异点（任一实现被放宽 → 对应用例红）：
- 默认不是 strict / compat 未显式 → test_default_provenance_mode_is_strict_and_compat_is_explicit；
- strict 接受 legacy 作为证据 → test_strict_never_serves_legacy_as_evidence；
- 跳过 quote 定位 → test_quote_must_locate_and_drift_is_rejected；
- 忽略 stale（hash/版本/quote 漂移）→ test_chunk_hash_version_and_quote_drift_mark_stale；
- chunk id 退回 UUID / 内容变化不升版本 → test_deterministic_chunk_identity_and_versioning；
- chat/search/share/export DTO 丢失范围/quote/hash → test_citation_dto_parity_across_surfaces；
- 旧记录冒充 verified → test_old_citations_are_marked_legacy_unverified。
"""

from __future__ import annotations

import inspect
import time
from unittest.mock import AsyncMock

import pytest

from app.agent.commands.builtins import _citation_export_line
from app.api.v1.endpoints.chat import _PUBLIC_SOURCE_FIELDS
from app.core.config import settings
from app.rag.citation_integrity import (
    CITATION_FIELDS,
    build_citation,
    chunk_text_sha256,
    citation_view_camel,
    citation_view_snake,
    deterministic_chunk_id,
    document_content_sha256,
    has_verified_citation,
    locate_quote,
    mark_stale,
    next_document_version,
    normalize_stored_citation,
)
from app.rag.source_provenance import (
    COMPAT,
    LEGACY_UNVERIFIED,
    PARSER_ORIGINAL,
    STRICT,
    SourceProvenanceUnavailableError,
    filter_original_results,
    normalize_mode,
)
from app.services.chat_service import build_sources_list
from app.services.knowledge_service import KnowledgeService

ORIGINAL = "第九条 文档保存期限为十年。第十条 到期后应归档至档案库。"
QUERY = "保存期限"


def _source(**overrides):
    base = {
        "document_id": "doc-66",
        "document_version": 3,
        "chunk_id": "a" * 32,
        "page_number": 7,
        "clause_no": [9],
        "start_pos": 100,
        "end_pos": 140,
        "original_text": ORIGINAL,
        "text": ORIGINAL,
        "snippet": "第九条 文档保存期限为十年。",
        "text_provenance": PARSER_ORIGINAL,
        "chunk_sha256": chunk_text_sha256(ORIGINAL),
        "filename": "policy.md",
        "score": 0.9,
        "relevance_score": 6.5,
    }
    base.update(overrides)
    return base


def _legacy_source(**overrides):
    base = {
        "document_id": "doc-legacy",
        "chunk_id": "legacy-chunk",
        "snippet": "系统生成的背景摘要：保存期限相关内容",
        "text": "系统生成的背景摘要：保存期限相关内容",
        "text_provenance": LEGACY_UNVERIFIED,
        "filename": "old.md",
        "score": 0.5,
    }
    base.update(overrides)
    return base


def test_default_provenance_mode_is_strict_and_compat_is_explicit():
    assert settings.RAG_SOURCE_PROVENANCE_MODE == "strict"
    assert normalize_mode(None) == STRICT
    assert normalize_mode("") == STRICT  # 空串同样不是合法 compat 显式值
    assert normalize_mode("compat") == COMPAT
    assert normalize_mode("strict") == STRICT


def test_strict_never_serves_legacy_as_evidence(monkeypatch):
    monkeypatch.setattr(settings, "RAG_SOURCE_PROVENANCE_MODE", STRICT)
    legacy = _legacy_source()

    assert build_citation(legacy, query=QUERY, mode=STRICT) is None
    assert build_sources_list([legacy], query=QUERY) == []
    with pytest.raises(SourceProvenanceUnavailableError):
        filter_original_results(
            [legacy], mode=STRICT, query=QUERY, snippet_builder=lambda text, _q: text
        )

    monkeypatch.setattr(settings, "RAG_SOURCE_PROVENANCE_MODE", COMPAT)
    compat = build_citation(legacy, query=QUERY, mode=COMPAT)
    assert compat is not None
    assert compat["verified"] is False
    assert compat["text_provenance"] == LEGACY_UNVERIFIED
    card = build_sources_list([legacy], query=QUERY)[0]
    assert card["textProvenance"] == LEGACY_UNVERIFIED
    assert card["verified"] is False


def test_quote_must_locate_and_drift_is_rejected(monkeypatch):
    source = _source()
    citation = build_citation(source, query=QUERY, mode=STRICT)
    assert citation is not None
    assert citation["verified"] is True
    assert locate_quote(citation["quote"], ORIGINAL)
    assert citation["quote"] in ORIGINAL
    assert (
        citation["quote_sha256"] == build_citation(source, query=QUERY, mode=STRICT)["quote_sha256"]
    )

    # 变异：跳过 quote 定位 → 下面返回非 None，本用例红。
    monkeypatch.setattr(
        "app.rag.citation_integrity.extract_quote",
        lambda *args, **kwargs: "原文中不存在的引用",
    )
    assert build_citation(source, query=QUERY, mode=STRICT) is None


def test_chunk_hash_version_and_quote_drift_mark_stale():
    citation = build_citation(_source(), query=QUERY, mode=STRICT)
    same = mark_stale(
        citation,
        current_chunk={
            "chunk_sha256": citation["chunk_sha256"],
            "document_version": citation["document_version"],
            "text": ORIGINAL,
        },
    )
    assert same["stale"] is False

    hash_changed = mark_stale(
        citation,
        current_chunk={
            "chunk_sha256": "b" * 64,
            "document_version": citation["document_version"],
            "text": ORIGINAL,
        },
    )
    assert hash_changed["stale"] is True
    assert "chunk_hash_changed" in hash_changed["stale_reasons"]

    version_changed = mark_stale(
        citation,
        current_chunk={
            "chunk_sha256": citation["chunk_sha256"],
            "document_version": int(citation["document_version"]) + 1,
            "text": ORIGINAL,
        },
    )
    assert version_changed["stale"] is True
    assert "document_version_changed" in version_changed["stale_reasons"]

    quote_drift = mark_stale(
        citation,
        current_chunk={
            "chunk_sha256": citation["chunk_sha256"],
            "document_version": citation["document_version"],
            "text": "完全不同的新正文",
        },
    )
    assert quote_drift["stale"] is True
    assert "quote_drift" in quote_drift["stale_reasons"]

    missing = mark_stale(citation, current_chunk=None)
    assert missing["stale"] is True
    assert missing["stale_reasons"] == ["chunk_missing"]


def test_deterministic_chunk_identity_and_versioning():
    first = deterministic_chunk_id("doc-66", 1, 0, ORIGINAL)
    rebuilt = deterministic_chunk_id("doc-66", 1, 0, ORIGINAL)
    assert first == rebuilt
    assert len(first) == 32
    assert deterministic_chunk_id("doc-66", 1, 0, ORIGINAL + "新增") != first
    assert deterministic_chunk_id("doc-66", 1, 1, ORIGINAL) != first
    assert deterministic_chunk_id("doc-66", 2, 0, ORIGINAL) != first
    assert deterministic_chunk_id("doc-other", 1, 0, ORIGINAL) != first

    texts = [ORIGINAL, "第十一条 附则。"]
    content_hash = document_content_sha256(texts)
    assert next_document_version(1, None, content_hash) == 1
    assert next_document_version(1, content_hash, content_hash) == 1
    changed_hash = document_content_sha256([ORIGINAL + "新增", "第十一条 附则。"])
    assert next_document_version(1, content_hash, changed_hash) == 2

    ids_v1 = [deterministic_chunk_id("doc-66", 1, i, text) for i, text in enumerate(texts)]
    ids_v1_rebuild = [deterministic_chunk_id("doc-66", 1, i, text) for i, text in enumerate(texts)]
    ids_v2 = [deterministic_chunk_id("doc-66", 2, i, text) for i, text in enumerate(texts)]
    assert ids_v1 == ids_v1_rebuild
    assert ids_v1 != ids_v2


def test_worker_uses_deterministic_identity_not_uuid4():
    """变异：worker 退回 uuid4 每条重建 → 本用例红（引用无法稳定复现）。"""
    from app.worker.doc_processor import DocumentProcessor

    source = inspect.getsource(DocumentProcessor._replace_document_state)
    assert "deterministic_chunk_id(" in source
    assert "uuid.uuid4()" not in source
    assert "chunk_sha256=" in source
    assert "document_version=" in source


def test_old_citations_are_marked_legacy_unverified():
    normalized = normalize_stored_citation(
        {"chunkId": "old-chunk", "rank": 1, "textProvenance": PARSER_ORIGINAL}
    )
    assert normalized["textProvenance"] == LEGACY_UNVERIFIED
    assert normalized["verified"] is False
    assert normalized["stale"] is False


def test_citation_dto_parity_across_surfaces():
    source = _source()
    citation = build_citation(source, query=QUERY, mode=STRICT)
    snake = citation_view_snake(citation)
    for field in CITATION_FIELDS:
        assert field in snake, f"canonical DTO 缺字段 {field}"
    assert snake["document_id"] == "doc-66"
    assert snake["document_version"] == 3
    assert snake["page"] == 7
    assert snake["clause_no"] == [9]
    assert snake["start_pos"] == 100
    assert snake["end_pos"] == 140
    assert snake["quote"] and snake["quote_sha256"] and snake["chunk_sha256"]
    assert snake["stale"] is False and snake["verified"] is True

    camel = citation_view_camel(citation)
    mapping = {
        "document_id": "documentId",
        "document_version": "documentVersion",
        "chunk_id": "chunkId",
        "page": "pageNumber",
        "clause_no": "clauseNo",
        "start_pos": "startPos",
        "end_pos": "endPos",
        "quote": "quote",
        "quote_sha256": "quoteSha256",
        "chunk_sha256": "chunkSha256",
        "stale": "stale",
        "verified": "verified",
        "text_provenance": "textProvenance",
    }
    for snake_field, camel_field in mapping.items():
        assert camel[camel_field] == snake[snake_field]

    card = build_sources_list([source], query=QUERY)[0]
    for camel_field, value in camel.items():
        assert card[camel_field] == value
    assert has_verified_citation([card]) is True
    assert has_verified_citation([_legacy_source_card()]) is False

    # 分享快照白名单必须保留全部引用定位/范围字段（删任一项 → 本用例红）。
    for camel_field in (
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
        "stale",
        "verified",
        "textProvenance",
    ):
        assert camel_field in _PUBLIC_SOURCE_FIELDS

    line = _citation_export_line(card, 1)
    assert "第 7 页" in line
    assert "条款 9" in line
    assert "字符 100-140" in line
    assert citation["quote"] in line
    stale_line = _citation_export_line({**card, "stale": True}, 1)
    assert "原文已更新" in stale_line
    legacy_line = _citation_export_line(_legacy_source_card(), 1)
    assert "legacy_unverified" in legacy_line


def _legacy_source_card():
    return {
        "rank": 1,
        "quote": "旧片段",
        "content": "旧片段",
        "textProvenance": LEGACY_UNVERIFIED,
        "verified": False,
    }


@pytest.mark.asyncio
async def test_knowledge_search_service_returns_unified_citation_dto(monkeypatch):
    source = _source()
    fake = AsyncMock(return_value=([source], None))
    monkeypatch.setattr("app.services.rag_service.RagServiceFacade.search_knowledge_base", fake)

    out = await KnowledgeService().search_knowledge(QUERY, 1)

    assert len(out) == 1
    for field in CITATION_FIELDS:
        assert field in out[0], f"/knowledge/search 缺字段 {field}"
    assert out[0]["verified"] is True
    assert out[0]["quote"] in ORIGINAL


def test_100_citation_validation_p95_increment_under_20ms():
    sources = [
        _source(
            chunk_id=f"{index:032x}",
            document_id=f"doc-{index}",
            chunk_sha256=chunk_text_sha256(f"{ORIGINAL} #{index}"),
            original_text=f"{ORIGINAL} #{index}",
        )
        for index in range(100)
    ]
    durations: list[float] = []
    for _ in range(30):
        started = time.perf_counter()
        for source in sources:
            citation = build_citation(source, query=QUERY, mode=STRICT)
            assert citation is not None and citation["verified"] is True
            assert locate_quote(citation["quote"], source["original_text"])
        durations.append(time.perf_counter() - started)

    ordered = sorted(durations)
    p95 = ordered[max(0, int(len(ordered) * 0.95) - 1)]
    # 校验必须远低于 20ms；固定阈值覆盖 CI 抖动，同时能抓住 O(n²)/重复 DB 查询。
    assert p95 < 0.020, f"100 条引用校验 P95={p95 * 1000:.2f}ms ≥ 20ms"


# ── Phase 3A: Claim-Level Grounding 逐断言证据核验 ──────────────────────────


def test_claim_grounding_supported_zh_and_en():
    from app.rag.claim_grounding import verify_answer_claims

    sources = [
        {
            "rank": 1,
            "verified": True,
            "stale": False,
            "textProvenance": "parser_original",
            "quote": "合同约定逾期违约金为每日合同总额的5%，且最高不超过20%。",
        },
        {
            "rank": 2,
            "verified": True,
            "stale": False,
            "textProvenance": "parser_original",
            "quote": "The Vendor shall deliver the software package within 30 calendar days.",
        },
    ]
    answer = (
        "逾期违约金为每日合同总额的5%，最高不超过20% [1]。"
        "The vendor must deliver the software package within 30 calendar days [2]."
    )
    out = verify_answer_claims(answer, sources, mode="strict")
    assert out["status"] == "verified"
    assert out["total_claims"] == 2
    assert out["supported_count"] == 2
    assert out["partial_count"] == 0
    assert out["unsupported_count"] == 0
    assert out["truncated"] is False
    assert all(
        item["status"] == "supported" and item["reason"] == "grounded" for item in out["claims"]
    )

    post_punct = verify_answer_claims(
        "合同约定逾期违约金为每日合同总额的5%。[1]", sources, mode="strict"
    )
    assert post_punct["total_claims"] == 1
    assert post_punct["claims"][0]["cited_ranks"] == [1]
    assert post_punct["claims"][0]["status"] == "supported"


def test_claim_grounding_numeric_mismatch_overrides_high_lexical_overlap():
    from app.rag.claim_grounding import extract_factual_anchors, verify_answer_claims

    assert "15%" in extract_factual_anchors("逾期违约金为15% [1]")
    sources = [
        {
            "rank": 1,
            "verified": True,
            "stale": False,
            "textProvenance": "parser_original",
            "quote": "逾期违约金为合同总额的5%，甲方可按周扣款。",
        }
    ]
    out = verify_answer_claims(
        "逾期违约金为合同总额的15%，甲方可按周扣款 [1]。", sources, mode="strict"
    )
    assert out["status"] == "unverified"
    assert out["claims"][0]["status"] == "unsupported"
    assert out["claims"][0]["reason"] == "numeric_mismatch"
    assert "15%" in out["claims"][0]["unmatched_anchors"]

    cjk_num_sources = [
        {
            "rank": 1,
            "verified": True,
            "stale": False,
            "textProvenance": "parser_original",
            "quote": "乙方需在收到通知后10个工作日内完成整改。",
        }
    ]
    cjk_num_out = verify_answer_claims(
        "乙方需在收到通知后20个工作日内完成整改 [1]。", cjk_num_sources, mode="strict"
    )
    assert cjk_num_out["claims"][0]["status"] == "unsupported"
    assert cjk_num_out["claims"][0]["reason"] == "numeric_mismatch"
    assert "20" in cjk_num_out["claims"][0]["unmatched_anchors"]


def test_claim_grounding_strict_vs_compat_uncited_and_bad_sources():
    from app.rag.claim_grounding import verify_answer_claims

    sources = [
        {
            "rank": 1,
            "verified": True,
            "stale": False,
            "textProvenance": "parser_original",
            "quote": "乙方需在收到通知后10个工作日内完成整改。",
        },
        {
            "rank": 2,
            "verified": False,
            "stale": False,
            "textProvenance": "legacy_unverified",
            "quote": "旧版归档说明提到保密期限为三年。",
        },
    ]
    uncited = "乙方需在收到通知后10个工作日内完成整改。"
    strict_res = verify_answer_claims(uncited, sources, mode="strict")
    assert strict_res["claims"][0]["status"] == "unsupported"
    assert strict_res["claims"][0]["reason"] == "missing_citation"

    compat_res = verify_answer_claims(uncited, sources, mode="compat")
    assert compat_res["claims"][0]["status"] == "partially_supported"
    assert compat_res["claims"][0]["reason"] == "uncited_but_matched"

    unverified_res = verify_answer_claims("保密期限为三年 [2]。", sources, mode="strict")
    assert unverified_res["claims"][0]["status"] == "unsupported"
    assert unverified_res["claims"][0]["reason"] == "unverified_source"

    invalid_res = verify_answer_claims("不存在的引用条款内容如下 [99]。", sources, mode="strict")
    assert invalid_res["claims"][0]["status"] == "unsupported"
    assert invalid_res["claims"][0]["reason"] == "invalid_citation"


def test_claim_grounding_skips_code_headings_disclaimers_and_caps_40():
    from app.rag.claim_grounding import MAX_CLAIMS, split_claims, verify_answer_claims

    assert MAX_CLAIMS == 40
    trivial = "# 标题\n```python\nx = 1\n```\n好的。\n希望这能帮到您。"
    assert split_claims(trivial) == []
    empty_out = verify_answer_claims(trivial, [], mode="strict")
    assert empty_out["status"] == "no_claims"
    assert empty_out["total_claims"] == 0

    long_answer = "。".join(f"第{i}条规定乙方应当在{i}日内履行合同义务 [1]" for i in range(1, 55))
    capped = verify_answer_claims(
        long_answer,
        [
            {
                "rank": 1,
                "verified": True,
                "stale": False,
                "textProvenance": "parser_original",
                "quote": "合同义务",
            }
        ],
        mode="strict",
    )
    assert capped["total_claims"] == 40
    assert capped["truncated"] is True
