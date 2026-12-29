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


def test_claim_grounding_redos_anchor_normalization_and_branches():
    """Kill mutants across ReDoS anchoring, sign/decimal/万/亿/leading-zero/currency
    normalization, zero-term guard, unclosed fences, verification clauses,
    overlap thresholds, compat tiebreak, source_texts_by_rank, and caps.
    """
    import time

    from app.rag.claim_grounding import (
        _TABLE_SEP_RE,
        MAX_ANSWER_CHARS,
        MAX_CLAIM_TEXT_CHARS,
        extract_factual_anchors,
        split_claims,
        verify_answer_claims,
    )

    # ReDoS / O(m^2) regression: digit/comma/space-dense strings must finish quickly
    t0 = time.monotonic()
    for payload in ("1" * 24_000 + "X", "1," * 12_000 + "X", "1 " * 12_000):
        extract_factual_anchors(payload)
    assert time.monotonic() - t0 < 0.5
    t1 = time.monotonic()
    assert _TABLE_SEP_RE.match(" " * 24_000 + "X") is None
    assert time.monotonic() - t1 < 0.5

    dense_sources = [
        {
            "rank": r,
            "verified": True,
            "stale": False,
            "textProvenance": "parser_original",
            "quote": "x",
        }
        for r in range(1, 9)
    ]
    dense_texts = {r: "1 " * 4_000 for r in range(1, 9)}
    t2 = time.monotonic()
    verify_answer_claims(
        "违约金比例为5% [1]。", dense_sources, mode="strict", source_texts_by_rank=dense_texts
    )
    assert time.monotonic() - t2 < 0.5

    # Exact-set anchor checks (kills _overlaps removal, ％, sign, leading decimal, 万, ranges)
    assert extract_factual_anchors("逾期违约金为15% [1]") == {"15%"}
    assert extract_factual_anchors("利率为15％") == {"15%"}
    assert extract_factual_anchors("金额为.5万元") == {".5万元"}
    assert extract_factual_anchors("营收100万") == {"100万"}
    assert extract_factual_anchors("违约金为-5%") == {"-5%"}
    assert extract_factual_anchors("违约金为3%-5%") == {"3%", "5%"}
    assert extract_factual_anchors("调整$-100") == {"$-100"}
    assert extract_factual_anchors("-$ -100") == {"$-100"}
    neg_usd_src = [
        {
            "rank": 1,
            "verified": True,
            "stale": False,
            "textProvenance": "parser_original",
            "quote": "x",
        }
    ]
    assert (
        verify_answer_claims(
            "本季度费用调整为$-100 [1]。",
            neg_usd_src,
            mode="strict",
            source_texts_by_rank={1: "本季度费用调整为-$100"},
        )["claims"][0]["status"]
        == "supported"
    )
    assert (
        verify_answer_claims(
            "本季度费用调整为USD -100 [1]。",
            neg_usd_src,
            mode="strict",
            source_texts_by_rank={1: "本季度费用调整为-100美元"},
        )["claims"][0]["status"]
        == "supported"
    )
    mismatch_pos_usd = verify_answer_claims(
        "本季度费用调整为$-100 [1]。",
        neg_usd_src,
        mode="strict",
        source_texts_by_rank={1: "本季度费用调整为$100"},
    )
    assert mismatch_pos_usd["claims"][0]["status"] == "unsupported"
    assert mismatch_pos_usd["claims"][0]["reason"] == "numeric_mismatch"

    # Unclosed code fence stripped
    assert split_claims("```python\n违约金为99%[1]。") == []

    # Sign mismatch overrides high lexical overlap
    pos_src = [
        {
            "rank": 1,
            "verified": True,
            "stale": False,
            "textProvenance": "parser_original",
            "quote": "违约金为5%，金额为100元，日期2024年1月5日，费用USD 100。",
        }
    ]
    neg_out = verify_answer_claims("违约金为-5%，金额为100元 [1]。", pos_src, mode="strict")
    assert neg_out["claims"][0]["status"] == "unsupported"
    assert neg_out["claims"][0]["reason"] == "numeric_mismatch"

    # Leading zeros, date format, fullwidth %, decimal trailing zeros, currency alias/order match
    norm_out = verify_answer_claims(
        "违约金为05.0％，金额为0100元人民币，日期2024-01-05，费用100 USD [1]。",
        pos_src,
        mode="strict",
    )
    assert norm_out["claims"][0]["status"] == "supported"

    # Bare 万 does not match plain number
    wan_src = [
        {
            "rank": 1,
            "verified": True,
            "stale": False,
            "textProvenance": "parser_original",
            "quote": "公司年度目标100。",
        }
    ]
    assert (
        verify_answer_claims("公司年度目标100万 [1]。", wan_src, mode="strict")["claims"][0][
            "reason"
        ]
        == "numeric_mismatch"
    )

    # Zero-term claim must NOT be marked supported/grounded
    zero_out = verify_answer_claims("的是和与或及 [1]。", pos_src, mode="strict")
    assert zero_out["claims"][0]["status"] == "unsupported"
    assert zero_out["claims"][0]["reason"] == "low_overlap"

    # Verification gate clauses: stale, verified=False w/ parser_original, verified=True w/ legacy, snake_case
    for bad_src in (
        {
            "rank": 1,
            "verified": True,
            "stale": True,
            "textProvenance": "parser_original",
            "quote": "乙方按时履行义务",
        },
        {
            "rank": 1,
            "verified": False,
            "stale": False,
            "textProvenance": "parser_original",
            "quote": "乙方按时履行义务",
        },
        {
            "rank": 1,
            "verified": True,
            "stale": False,
            "textProvenance": "legacy_unverified",
            "quote": "乙方按时履行义务",
        },
    ):
        res = verify_answer_claims("乙方按时履行合同义务 [1]。", [bad_src], mode="strict")
        assert res["claims"][0]["reason"] == "unverified_source"
    snake_ok = verify_answer_claims(
        "乙方按时履行合同义务 [1]。",
        [
            {
                "rank": 1,
                "verified": True,
                "stale": False,
                "text_provenance": "parser_original",
                "content": "乙方按时履行合同义务",
            }
        ],
        mode="strict",
    )
    assert snake_ok["claims"][0]["status"] == "supported"

    # partial_overlap vs low_overlap & source_texts_by_rank override & multi-citation [1][2]
    ov_src = [
        {
            "rank": 1,
            "verified": True,
            "stale": False,
            "textProvenance": "parser_original",
            "quote": "甲乙双方约定违约赔偿",
        }
    ]
    partial_ov = verify_answer_claims(
        "alpha beta epsilon zeta eta theta [1].",
        [
            {
                "rank": 1,
                "verified": True,
                "stale": False,
                "textProvenance": "parser_original",
                "quote": "alpha beta gamma delta",
            }
        ],
        mode="strict",
    )
    assert partial_ov["claims"][0]["status"] == "partially_supported"
    assert partial_ov["claims"][0]["reason"] == "partial_overlap"
    low_ov = verify_answer_claims(
        "weather forecast tomorrow looks sunny in tokyo [1].", ov_src, mode="strict"
    )
    assert low_ov["claims"][0]["reason"] == "low_overlap"

    override_out = verify_answer_claims(
        "系统备份周期为每日凌晨 [1]。",
        [
            {
                "rank": 1,
                "verified": True,
                "stale": False,
                "textProvenance": "parser_original",
                "quote": "无关短句",
            }
        ],
        mode="strict",
        source_texts_by_rank={1: "系统备份周期为每日凌晨两点"},
    )
    assert override_out["claims"][0]["status"] == "supported"

    multi_src = [
        {
            "rank": 1,
            "verified": True,
            "stale": False,
            "textProvenance": "parser_original",
            "quote": "付款比例为首付60%",
        },
        {
            "rank": 2,
            "verified": True,
            "stale": False,
            "textProvenance": "parser_original",
            "quote": "尾款40%于验收后支付",
        },
    ]
    multi_out = verify_answer_claims(
        "付款比例为首付60%，尾款40%于验收后支付 [1][2]。", multi_src, mode="strict"
    )
    assert multi_out["claims"][0]["status"] == "supported"
    assert multi_out["claims"][0]["matched_ranks"] == [1, 2]

    # compat uncited tiebreak prefers exact-number source over higher-overlap wrong-number source
    tie_src = [
        {
            "rank": 1,
            "verified": True,
            "stale": False,
            "textProvenance": "parser_original",
            "quote": "逾期违约金为合同的5%",
        },
        {
            "rank": 2,
            "verified": True,
            "stale": False,
            "textProvenance": "parser_original",
            "quote": "逾期违约金为合同总额的9%",
        },
    ]
    tie_out = verify_answer_claims("逾期违约金为合同总额的5%。", tie_src, mode="compat")
    assert tie_out["status"] == "partial"
    assert tie_out["claims"][0]["status"] == "partially_supported"
    assert tie_out["claims"][0]["reason"] == "uncited_but_matched"
    assert tie_out["claims"][0]["matched_ranks"] == [1]

    # compat uncited numeric_mismatch & low-overlap missing_citation
    mm_compat = verify_answer_claims("逾期违约金为合同总额的15%。", tie_src, mode="compat")
    assert mm_compat["claims"][0]["reason"] == "numeric_mismatch"
    miss_compat = verify_answer_claims(
        "completely unrelated claim sentence here.", tie_src, mode="compat"
    )
    assert miss_compat["claims"][0]["reason"] == "missing_citation"

    # MAX_ANSWER_CHARS truncation flag (< 40 claims) and MAX_CLAIM_TEXT_CHARS cap
    long_claim_ans = "违约责任条款" + "甲" * 300 + " [1]。"
    cap_out = verify_answer_claims(long_claim_ans, ov_src, mode="strict")
    assert len(cap_out["claims"][0]["text"]) == MAX_CLAIM_TEXT_CHARS

    padded_ans = "乙方按时履行合同义务 [1]。" + " " * (MAX_ANSWER_CHARS + 10)
    trunc_out = verify_answer_claims(padded_ans, ov_src, mode="strict")
    assert trunc_out["truncated"] is True
    assert trunc_out["total_claims"] == 1
