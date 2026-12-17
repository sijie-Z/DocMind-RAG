"""T6 回归：vector_search 的 top_k 上限钳制（≤20）。

修复前：vector_search 把调用方传入的 top_k 原样写进 ES 请求的 ``size``，
top_k=1000 时就会向 ES 请求 1000 条命中（工具 schema 也未声明上限）。
修复后：ES 请求 size 被钳制到 20，schema 声明 ``maximum: 20``。

变异点（红→绿判别）：回退 core_tools 的 ``min(top_k, 20)`` 与 schema
``maximum`` → 两条用例均红。
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.mark.asyncio
async def test_vector_search_clamps_top_k_to_20_in_es_request():
    """top_k=1000 时，发给 ES 的请求 size 不得超过 20。"""
    from app.agent.core_tools import vector_search
    from app.core.elasticsearch import ElasticsearchTools

    captured: dict = {}

    async def fake_search(es_query):
        captured["es_query"] = es_query
        return {"hits": {"hits": []}}

    pipeline = MagicMock()
    pipeline.get_embedding = AsyncMock(return_value=[0.1, 0.2])

    with (
        patch("app.dependencies.get_rag_pipeline", return_value=pipeline),
        patch.object(ElasticsearchTools, "search_documents", AsyncMock(side_effect=fake_search)),
    ):
        await vector_search("查询", top_k=1000, organization_id=1)

    assert captured["es_query"]["size"] <= 20, (
        "top_k 超限必须钳制：ES 请求 size 不得随调用方任意放大（T6）"
    )


def test_vector_search_schema_declares_top_k_maximum():
    """工具 schema 必须声明 top_k 上限，避免模型给出超限参数。"""
    from app.agent.core_tools import vector_search  # noqa: F401  （触发工具注册）
    from app.agent.registry import tool_registry

    entry = tool_registry.get("vector_search")
    assert entry is not None
    top_k_schema = entry.parameters["properties"]["top_k"]
    assert top_k_schema.get("maximum") == 20


@pytest.mark.asyncio
async def test_vector_search_projects_identity_fields_and_uses_parent_context():
    """Phase 0 回归：纯向量检索必须投影完整引用身份字段，并优先使用父块 context_text。

    修复前：
    1. ``_source`` 缺少 ``document_version`` / ``chunk_sha256`` / ``document_process_fingerprint``
       等身份字段，strict 引用核验恒以 ``missing_identity`` 丢弃所有命中；
    2. 文本提取直接读 ``src.get("prompt_text")``，绕过 ``get_prompt_text``，丢失 parent_child
       展开后的 ``context_text``。

    变异点：删除 ``_source`` 中的身份字段或把 ``get_prompt_text(src)`` 改回
    ``src.get("prompt_text")`` → 本用例红。
    """
    import json

    from app.agent import core_tools
    from app.core.elasticsearch import ElasticsearchTools

    captured: dict = {}

    async def fake_search(es_query):
        captured["es_query"] = es_query
        return {
            "hits": {
                "hits": [
                    {
                        "_id": "doc-1_0",
                        "_score": 1.85,
                        "_source": {
                            "document_id": "doc-1",
                            "filename": "contract.pdf",
                            "chunk_id": "chunk-child-1",
                            "content": "短子块命中文本",
                            "original_text": "短子块命中文本",
                            "text_provenance": "parser_original",
                            "document_version": 2,
                            "chunk_sha256": "a" * 64,
                            "document_content_sha256": "b" * 64,
                            "document_process_fingerprint": "fp-1",
                            "role": "child",
                            "parent_id": "chunk-parent-1",
                        },
                    }
                ]
            }
        }

    async def fake_verify(hits, **_kwargs):
        # 模拟引用核验服务回填 parent_child 展开后的父块上下文 context_text
        enriched = []
        for item in hits:
            copied = dict(item)
            copied["context_source"] = "parent_chunk"
            copied["context_text"] = "完整父块上下文：包含前置背景与违约金 20% 完整条款"
            enriched.append(copied)
        return enriched

    pipeline = MagicMock()
    pipeline.get_embedding = AsyncMock(return_value=[0.1, 0.2])

    with (
        patch("app.dependencies.get_rag_pipeline", return_value=pipeline),
        patch.object(ElasticsearchTools, "search_documents", AsyncMock(side_effect=fake_search)),
        patch.object(core_tools, "_verify_agent_sources", AsyncMock(side_effect=fake_verify)),
    ):
        raw = await core_tools.vector_search("违约金", top_k=5, organization_id=1)

    source_fields = set(captured["es_query"]["_source"])
    required = {
        "document_version",
        "chunk_sha256",
        "document_content_sha256",
        "document_process_fingerprint",
        "role",
        "parent_id",
        "page_number",
        "section_title",
        "clause_no",
        "section_no",
    }
    assert required.issubset(source_fields), f"缺少 ES _source 投影字段: {required - source_fields}"
    payload = json.loads(raw)
    assert "完整父块上下文" in payload["content"], "必须通过 get_prompt_text 消费父块 context_text"
