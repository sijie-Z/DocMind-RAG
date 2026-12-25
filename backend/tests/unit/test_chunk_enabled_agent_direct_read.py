"""评审必修 1：Agent 直读 ES 路径必须复用分块启停过滤。

变异点：
- 把任一 summarize_document / extract_insights / cross_document_analysis 的
  ``with_chunk_enabled_filter`` 去掉 → 对应用例精确红（断言 must 含 must_not）；
- 把 compare_documents 自建查询的 ``with_chunk_enabled_filter`` 去掉 →
  ``test_compare_documents_...`` 红；
- 把 @引用直读兜底（agent.service）的 ``with_chunk_enabled_filter`` 去掉 →
  ``test_referenced_direct_read_...`` 红；
- 把共享 helper 改成空过滤 → hybrid + Agent 全部红。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent import core_tools
from app.agent.tools import data_analysis as data_analysis_tool
from app.core.elasticsearch import ElasticsearchTools
from app.rag.source_provenance import PARSER_ORIGINAL

CHUNK_DISABLED = {"bool": {"must_not": [{"term": {"is_chunk_enabled": False}}]}}


def _llm_pipeline():
    pipeline = MagicMock()

    async def _create(**_kwargs):
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content='{"summary": "ok", "entities": {}}')
                )
            ],
            usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2),
            model="fake-llm",
        )

    pipeline.openai_client.chat.completions.create = _create
    pipeline.get_embedding = AsyncMock(return_value=[0.1, 0.2])
    return pipeline


def _hit(doc_id: str = "doc-1") -> dict:
    return {
        "_source": {
            "content": "第一条 付款期限为30天。",
            "original_text": "第一条 付款期限为30天。",
            "text_provenance": PARSER_ORIGINAL,
            "filename": f"{doc_id}.pdf",
            "document_id": doc_id,
        }
    }


def _assert_chunk_filter(query: dict) -> None:
    must = query["query"]["bool"]["must"]
    assert CHUNK_DISABLED in must, "禁用 chunk 必须被 Agent 直读查询排除"
    # ACL/tenant 条件仍须保留，不能被新 filter 顶掉。
    assert any("organization_id" in cond.get("term", {}) for cond in must if isinstance(cond, dict))


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["summarize", "insights", "cross"])
async def test_agent_direct_read_queries_exclude_disabled_chunks(tool_name):
    search = AsyncMock(return_value={"hits": {"hits": [_hit("doc-1"), _hit("doc-2")]}})
    with (
        patch("app.dependencies.get_rag_pipeline", return_value=_llm_pipeline()),
        patch.object(ElasticsearchTools, "search_documents", search),
    ):
        if tool_name == "summarize":
            await core_tools.summarize_document(document_id="doc-1", organization_id=1)
        elif tool_name == "insights":
            await core_tools.extract_insights(document_id="doc-1", organization_id=1)
        else:
            await core_tools.cross_document_analysis(
                document_ids=["doc-1", "doc-2"], organization_id=1
            )

    assert search.await_count >= 1
    for call in search.await_args_list:
        _assert_chunk_filter(call.args[0])


@pytest.mark.asyncio
async def test_cross_document_filename_fallback_excludes_disabled_chunks():
    """文件名兜底腿是独立 query，也必须带分块启停 filter。"""
    calls: list[dict] = []

    async def _search(query):
        calls.append(query)
        # 第一次（document_id 查询）返回空，强制走 filename 兜底。
        if any("document_id" in cond.get("term", {}) for cond in query["query"]["bool"]["must"]):
            return {"hits": {"hits": []}}
        return {"hits": {"hits": [_hit("doc-1")]}}

    with (
        patch("app.dependencies.get_rag_pipeline", return_value=_llm_pipeline()),
        patch.object(ElasticsearchTools, "search_documents", AsyncMock(side_effect=_search)),
    ):
        await core_tools.cross_document_analysis(
            document_ids=["contract.pdf", "policy.pdf"], organization_id=1
        )

    assert len(calls) >= 3  # 两份文档各 2 个查询（id + filename 兜底）
    filename_queries = [
        q
        for q in calls
        if any("filename" in cond.get("term", {}) for cond in q["query"]["bool"]["must"])
    ]
    assert len(filename_queries) == 2
    for query in filename_queries:
        _assert_chunk_filter(query)


@pytest.mark.asyncio
async def test_agent_disabled_chunk_cannot_reach_summary_body():
    """行为级：ES 按 filter 只返回启用块时，摘要/分析不出现禁用块正文。"""
    secret = "DISABLED-CANARY-9917"
    enabled = {
        "_source": {
            "content": "可召回正文",
            "original_text": "可召回正文",
            "text_provenance": PARSER_ORIGINAL,
            "filename": "doc-1.pdf",
        }
    }
    captured = []

    pipeline = MagicMock()

    async def _create(**kwargs):
        captured.append(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="摘要：可召回正文"))],
            usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2),
            model="fake-llm",
        )

    pipeline.openai_client.chat.completions.create = _create

    async def _search(query):
        _assert_chunk_filter(query)
        return {"hits": {"hits": [enabled]}}  # 禁用块正文 secret 不在返回集

    with (
        patch("app.dependencies.get_rag_pipeline", return_value=pipeline),
        patch.object(ElasticsearchTools, "search_documents", AsyncMock(side_effect=_search)),
    ):
        out = await core_tools.summarize_document(document_id="doc-1", organization_id=1)

    assert secret not in str(captured)
    assert secret not in str(out)


# ── compare_documents（评审 IMPORTANT 1）────────────────────────────────────


async def _allow_all(*_args, **_kwargs):
    return None


def _assert_chunk_filter_at_must(query: dict) -> None:
    """compare_documents 的 must 是 list（ACL 另行拼接前的形态）。"""
    must = query["query"]["bool"]["must"]
    assert isinstance(must, list)
    assert CHUNK_DISABLED in must, "compare_documents 自建查询必须排除禁用 chunk"


@pytest.mark.asyncio
async def test_compare_documents_queries_exclude_disabled_chunks():
    """compare_documents 自建 ES 查询必须带分块启停过滤（不绕 shared helper）。

    变异点：删除 data_analysis.compare_documents 里的 with_chunk_enabled_filter
    → 本用例在断言处精确红。
    """
    calls: list[dict] = []

    async def _search(query):
        calls.append(query)
        return {"hits": {"hits": [_hit("doc-1")]}}

    with (
        patch.object(core_tools, "_ensure_document_readable", _allow_all),
        patch.object(ElasticsearchTools, "search_documents", AsyncMock(side_effect=_search)),
    ):
        out = await data_analysis_tool.compare_documents(["doc-1", "doc-2"], organization_id=1)

    assert isinstance(out, str), out
    assert len(calls) == 2
    for query in calls:
        _assert_chunk_filter_at_must(query)


@pytest.mark.asyncio
async def test_compare_documents_disabled_chunk_never_reaches_preview():
    """行为级：ES 按 filter 只回启用块时，compare_documents 输出不含禁用块正文。"""
    secret = "DISABLED-COMPARE-CANARY-7712"
    enabled = {
        "_source": {
            "filename": "a.txt",
            "chunk_text": "可对比正文",
            "original_text": "可对比正文",
            "text_provenance": PARSER_ORIGINAL,
        }
    }

    async def _search(query):
        _assert_chunk_filter_at_must(query)
        return {"hits": {"hits": [enabled]}}

    with (
        patch.object(core_tools, "_ensure_document_readable", _allow_all),
        patch.object(ElasticsearchTools, "search_documents", AsyncMock(side_effect=_search)),
    ):
        out = await data_analysis_tool.compare_documents(["doc-1", "doc-2"], organization_id=1)

    assert secret not in str(out)
    assert "可对比正文" in str(out)


# ── Phase 2B-1: Layer 2 & Layer 3 document navigation tools ──────────────────


@pytest.mark.asyncio
async def test_doc_navigation_tools_registered_on_extended_surface():
    import app.agent.tools  # noqa: F401
    from app.agent.registry import extended_surface_enabled, tool_registry

    for name in (
        "get_document_outline",
        "read_document_section",
        "grep_document",
        "inspect_document_page",
    ):
        entry = tool_registry.get(name)
        assert entry is not None, f"{name} must be registered"
        assert entry.enabled_predicate is extended_surface_enabled


@pytest.mark.asyncio
async def test_doc_navigation_tools_acl_chunk_enabled_grep_and_inspect(monkeypatch, tmp_path):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    import app.models  # noqa: F401
    from app.agent.registry import ToolResult
    from app.agent.tools import doc_navigation as nav
    from app.core.config import settings
    from app.core.database import Base
    from app.models.document import (
        Document,
        DocumentChunk,
        DocumentChunkOverride,
        DocumentStatus,
        DocumentType,
        DocumentVisibility,
    )
    from app.models.organization import Organization
    from app.models.user import User

    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as s:
            s.add(Organization(id=1, name="nav-org1", owner_id=7))
            s.add(Organization(id=2, name="nav-org2", owner_id=8))
            s.add(
                User(
                    id=7,
                    username="u7",
                    email="u7@example.invalid",
                    hashed_password="x",
                    organization_id=1,
                )
            )
            s.add(
                User(
                    id=8,
                    username="u8",
                    email="u8@example.invalid",
                    hashed_password="x",
                    organization_id=2,
                )
            )
            s.add(
                Document(
                    id="doc-nav-1",
                    filename="contract.pdf",
                    file_path="1/contract.pdf",
                    file_size=100,
                    file_type=DocumentType.PDF,
                    status=DocumentStatus.INDEXED,
                    organization_id=1,
                    uploaded_by=7,
                    visibility=DocumentVisibility.ORGANIZATION,
                    outline_json={
                        "schema_version": 1,
                        "nodes": [
                            {
                                "node_id": "n1",
                                "title": "第一章 总则",
                                "level": 1,
                                "section_path": "第一章 总则",
                                "start_pos": 0,
                                "end_pos": 100,
                                "page_start": 1,
                                "page_end": 2,
                                "children": [],
                            }
                        ],
                        "total_nodes": 1,
                        "truncated": False,
                    },
                )
            )
            s.add(
                Document(
                    id="doc-nav-priv",
                    filename="secret.txt",
                    file_path="1/secret.txt",
                    file_size=50,
                    file_type=DocumentType.TXT,
                    status=DocumentStatus.INDEXED,
                    organization_id=1,
                    uploaded_by=7,
                    visibility=DocumentVisibility.PRIVATE,
                )
            )
            s.add_all(
                [
                    DocumentChunk(
                        id="nc-1",
                        document_id="doc-nav-1",
                        chunk_index=0,
                        chunk_text="第一章 总则 付款期限为30天。",
                        original_text="第一章 总则 付款期限为30天。",
                        chunk_length=16,
                        page_number=1,
                        section_title="第一章 总则",
                        section_path="第一章 总则",
                    ),
                    DocumentChunk(
                        id="nc-2",
                        document_id="doc-nav-1",
                        chunk_index=1,
                        chunk_text="DISABLED-CANARY-8821 违约金50%",
                        original_text="DISABLED-CANARY-8821 违约金50%",
                        chunk_length=28,
                        page_number=1,
                        section_title="第一章 总则",
                        section_path="第一章 总则",
                    ),
                    DocumentChunk(
                        id="nc-3",
                        document_id="doc-nav-1",
                        chunk_index=2,
                        chunk_text="第二章 违约责任 赔偿金额上限100万。",
                        original_text="第二章 违约责任 赔偿金额上限100万。",
                        chunk_length=20,
                        page_number=2,
                        section_title="第二章 违约责任",
                        section_path="第二章 违约责任",
                    ),
                    DocumentChunk(
                        id="nc-priv",
                        document_id="doc-nav-priv",
                        chunk_index=0,
                        chunk_text="PRIVATE-SECRET-TOKEN",
                        original_text="PRIVATE-SECRET-TOKEN",
                        chunk_length=20,
                        page_number=1,
                    ),
                ]
            )
            await s.flush()
            s.add(
                DocumentChunkOverride(
                    id="ovr-nc2",
                    document_chunk_id="nc-2",
                    document_id="doc-nav-1",
                    organization_id=1,
                    is_enabled=False,
                    apply_to_retrieval=False,
                    created_by=7,
                    updated_by=7,
                )
            )
            await s.commit()

        monkeypatch.setattr("app.core.database.AsyncSessionLocal", maker)

        # ACL: user_id=0 (falsy int!) must go through get_document_for_user (never treated as None!)
        r_zero = await nav.grep_document(
            document_id="doc-nav-priv", pattern="PRIVATE", organization_id=1, user_id=0
        )
        assert isinstance(r_zero, ToolResult) and not r_zero.success
        zero_seen: list[int] = []
        from app.core import security as _sec_mod

        _orig_get_doc = _sec_mod.get_document_for_user

        async def _spy_get_doc(sess, usr, did):
            zero_seen.append(usr.id)
            return await _orig_get_doc(sess, usr, did)

        with patch("app.core.security.get_document_for_user", side_effect=_spy_get_doc):
            r_zero_org = await nav.grep_document(
                document_id="doc-nav-1",
                pattern="付款",
                organization_id=1,
                user_id=0,
                run_context=SimpleNamespace(extra={}),
            )
        assert isinstance(r_zero_org, ToolResult) and r_zero_org.success
        assert zero_seen == [0]

        # user_id=None with RunContext fails closed; without RunContext denies PRIVATE; internal allows PRIVATE
        fake_ctx = SimpleNamespace(extra={})
        r_none_ctx = await nav.get_document_outline(
            document_id="doc-nav-1", organization_id=1, user_id=None, run_context=fake_ctx
        )
        assert isinstance(r_none_ctx, ToolResult) and not r_none_ctx.success

        r_none_priv = await nav.grep_document(
            document_id="doc-nav-priv", pattern="PRIVATE", organization_id=1, user_id=None
        )
        assert isinstance(r_none_priv, ToolResult) and not r_none_priv.success

        r_internal_priv = await nav.grep_document(
            document_id="doc-nav-priv",
            pattern="PRIVATE",
            organization_id=1,
            user_id=None,
            run_context=SimpleNamespace(extra={"internal_system_task": True}),
        )
        assert isinstance(r_internal_priv, ToolResult) and r_internal_priv.success

        r_cross = await nav.read_document_section(
            document_id="doc-nav-1", organization_id=2, user_id=8
        )
        assert isinstance(r_cross, ToolResult) and not r_cross.success

        # Disabled document fails closed (I3); parent chunk excluded from reads/grep/fallback
        async with maker() as s:
            s.add(
                Document(
                    id="doc-nav-disabled",
                    filename="disabled.txt",
                    file_path="1/disabled.txt",
                    file_size=10,
                    file_type=DocumentType.TXT,
                    status=DocumentStatus.INDEXED,
                    is_enabled=False,
                    organization_id=1,
                    uploaded_by=7,
                    visibility=DocumentVisibility.ORGANIZATION,
                )
            )
            s.add(
                DocumentChunk(
                    id="nc-parent",
                    document_id="doc-nav-1",
                    chunk_index=3,
                    role="parent",
                    chunk_text="PARENT-CANARY-9911 第一章",
                    original_text="PARENT-CANARY-9911 第一章",
                    chunk_length=22,
                    page_number=1,
                    section_title="第一章 总则",
                    section_path="第一章 总则",
                )
            )
            await s.commit()

        r_disabled_doc = await nav.get_document_outline(
            document_id="doc-nav-disabled", organization_id=1, user_id=7
        )
        assert isinstance(r_disabled_doc, ToolResult) and not r_disabled_doc.success
        assert r_disabled_doc.error.code == "not_found"

        # Defense-in-depth doc.organization_id mismatch / None check
        for bad_org in (2, None):
            with patch(
                "app.core.security.get_document_for_user",
                AsyncMock(return_value=SimpleNamespace(id="doc-nav-1", organization_id=bad_org)),
            ):
                r_mismatch = await nav.get_document_outline(
                    document_id="doc-nav-1", organization_id=1, user_id=7
                )
            assert isinstance(r_mismatch, ToolResult) and not r_mismatch.success
            assert r_mismatch.error.code == "not_found"

        # Invalid/bool arguments fail closed
        for bad_org_arg in (None, 0, -1, True):
            r_org = await nav.get_document_outline(
                document_id="doc-nav-1", organization_id=bad_org_arg, user_id=7
            )
            assert not r_org.success and r_org.error.code == "auth_required"
        assert not (
            await nav.get_document_outline(document_id="doc-nav-1", organization_id=1, user_id=True)
        ).success
        assert (
            await nav.read_document_section(
                document_id="doc-nav-1", page_number=0, organization_id=1, user_id=7
            )
        ).error.code == "validation_error"
        assert (
            await nav.read_document_section(
                document_id="doc-nav-1", page_number=True, organization_id=1, user_id=7
            )
        ).error.code == "validation_error"
        assert (
            await nav.read_document_section(
                document_id="doc-nav-1", max_chars=True, organization_id=1, user_id=7
            )
        ).error.code == "validation_error"
        assert (
            await nav.grep_document(
                document_id="doc-nav-1", pattern="付款", max_matches=0, organization_id=1, user_id=7
            )
        ).error.code == "validation_error"
        assert (
            await nav.grep_document(
                document_id="doc-nav-1",
                pattern="付款",
                max_matches=True,
                organization_id=1,
                user_id=7,
            )
        ).error.code == "validation_error"
        assert (
            await nav.inspect_document_page(
                document_id="doc-nav-1", page_number=True, organization_id=1, user_id=7
            )
        ).error.code == "validation_error"

        # Outline works for authorized user
        out_res = await nav.get_document_outline(
            document_id="doc-nav-1", organization_id=1, user_id=7
        )
        assert isinstance(out_res, ToolResult) and out_res.success
        assert out_res.data["nodes"][0]["title"] == "第一章 总则"

        # read_document_section excludes disabled chunk nc-2 AND parent chunk nc-parent
        sec_res = await nav.read_document_section(
            document_id="doc-nav-1", section_query="第一章", organization_id=1, user_id=7
        )
        assert isinstance(sec_res, ToolResult) and sec_res.success
        assert "付款期限为30天" in sec_res.data["content"]
        assert "DISABLED-CANARY-8821" not in sec_res.data["content"]
        assert "PARENT-CANARY-9911" not in sec_res.data["content"]

        # Verify _load_enabled_chunks SQL includes NULL-safe role filter
        captured_sqls: list[str] = []

        class _SpySession:
            async def execute(self, stmt):
                captured_sqls.append(str(stmt))
                return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))

        await nav._load_enabled_chunks(_SpySession(), "doc-nav-1")
        assert captured_sqls and "role IS NULL" in captured_sqls[0]

        # grep_document excludes disabled/parent chunks, supports regex, and rejects ReDoS shapes
        grep_ok = await nav.grep_document(
            document_id="doc-nav-1",
            pattern=r"上限\d+万",
            is_regex=True,
            organization_id=1,
            user_id=7,
        )
        assert isinstance(grep_ok, ToolResult) and grep_ok.success
        assert len(grep_ok.data["matches"]) == 1

        grep_disabled = await nav.grep_document(
            document_id="doc-nav-1", pattern="DISABLED-CANARY", organization_id=1, user_id=7
        )
        assert isinstance(grep_disabled, ToolResult) and grep_disabled.success
        assert grep_disabled.data["matches"] == []

        grep_parent = await nav.grep_document(
            document_id="doc-nav-1", pattern="PARENT-CANARY", organization_id=1, user_id=7
        )
        assert isinstance(grep_parent, ToolResult) and grep_parent.success
        assert grep_parent.data["matches"] == []

        for evil_pat in (
            "(a+)+$",
            "((a+))+b",
            "((?:a+))+b",
            "(?:[^)]+)+b",
            "a*a*a*a*a*a*a*a*a*a*b",
            "(a{2,3}){2,3}$",
            "(a|aa)+$",
            "a**",
            r"(a)\1",
            "(?P<g>a+)(?P=g)",
            "(?x)(a+) {1,5}b",
            "(?x:(a+) {1,3})",
            "[unclosed",
        ):
            grep_bad = await nav.grep_document(
                document_id="doc-nav-1",
                pattern=evil_pat,
                is_regex=True,
                organization_id=1,
                user_id=7,
            )
            assert isinstance(grep_bad, ToolResult) and not grep_bad.success, (
                f"should reject {evil_pat}"
            )
            assert grep_bad.error.code == "validation_error", f"wrong code for {evil_pat}"

        # inspect_document_page: rejects non-PDF (even if filename ends with .pdf) and page < 1
        async with maker() as s:
            s.add(
                Document(
                    id="doc-nav-fake-pdf",
                    filename="renamed.pdf",
                    file_path="1/renamed.pdf",
                    file_size=10,
                    file_type=DocumentType.TXT,
                    status=DocumentStatus.INDEXED,
                    organization_id=1,
                    uploaded_by=7,
                    visibility=DocumentVisibility.ORGANIZATION,
                )
            )
            s.add(
                DocumentChunk(
                    id="nc-big",
                    document_id="doc-nav-1",
                    chunk_index=9,
                    chunk_text="Z" * 21_000,
                    original_text="Z" * 21_000,
                    chunk_length=21_000,
                    page_number=2,
                )
            )
            await s.commit()

        bad_ext = await nav.inspect_document_page(
            document_id="doc-nav-priv", page_number=1, organization_id=1, user_id=7
        )
        assert isinstance(bad_ext, ToolResult) and not bad_ext.success
        assert bad_ext.error.code == "validation_error"

        bad_renamed = await nav.inspect_document_page(
            document_id="doc-nav-fake-pdf", page_number=1, organization_id=1, user_id=7
        )
        assert isinstance(bad_renamed, ToolResult) and not bad_renamed.success
        assert bad_renamed.error.code == "validation_error"

        bad_pg = await nav.inspect_document_page(
            document_id="doc-nav-1", page_number=0, organization_id=1, user_id=7
        )
        assert isinstance(bad_pg, ToolResult) and not bad_pg.success
        assert bad_pg.error.code == "validation_error"

        # inspect_document_page: honest text_fallback when MULTIMODAL_ENABLED=False (incl. truncation)
        monkeypatch.setattr(settings, "MULTIMODAL_ENABLED", False)
        fb_res = await nav.inspect_document_page(
            document_id="doc-nav-1", page_number=1, organization_id=1, user_id=7
        )
        assert isinstance(fb_res, ToolResult) and fb_res.success
        assert fb_res.data["mode"] == "text_fallback"
        assert fb_res.data["vision_available"] is False
        assert fb_res.data["truncated"] is False
        assert "DISABLED-CANARY-8821" not in fb_res.data["text"]
        assert "PARENT-CANARY-9911" not in fb_res.data["text"]
        assert "付款期限为30天" in fb_res.data["text"]

        fb_big = await nav.inspect_document_page(
            document_id="doc-nav-1", page_number=2, organization_id=1, user_id=7
        )
        assert fb_big.success and fb_big.data["truncated"] is True
        assert len(fb_big.data["text"]) == 20_000

        # inspect_document_page: vision path size cap, %PDF- magic, preflight, usage attribution, temp cleanup
        import pathlib

        sample_pdf = (
            pathlib.Path(__file__).resolve().parents[3] / "docs" / "evidence" / "QUALITY-1page.pdf"
        )
        assert sample_pdf.exists(), "QUALITY-1page.pdf fixture missing"
        monkeypatch.setattr(settings, "MULTIMODAL_ENABLED", True)
        monkeypatch.setattr(settings, "VISION_MODEL_ALLOWLIST", "qwen2.5-vl-7b")
        monkeypatch.setattr(settings, "DEEPSEEK_MODEL", "qwen2.5-vl-7b")
        monkeypatch.setattr(settings, "DOCUMENT_PDF_ISOLATION_ENABLED", False)

        # Oversized object rejected before download
        with (
            patch(
                "app.core.minio_client.minio_client.stat_object",
                return_value=SimpleNamespace(size=60 * 1024 * 1024),
            ),
            patch("app.core.minio_client.minio_client.fget_object") as fget_spy,
        ):
            oversized = await nav.inspect_document_page(
                document_id="doc-nav-1", page_number=1, organization_id=1, user_id=7
            )
        assert not oversized.success and oversized.error.code == "payload_too_large"
        fget_spy.assert_not_called()

        # Non-PDF magic bytes rejected and temp file removed
        fake_dsts: list[str] = []

        def _copy_fake(_bucket, _obj, dst):
            fake_dsts.append(dst)
            pathlib.Path(dst).write_bytes(b"NOTAPDFCONTENT")

        with (
            patch(
                "app.core.minio_client.minio_client.stat_object",
                return_value=SimpleNamespace(size=14),
            ),
            patch("app.core.minio_client.minio_client.fget_object", side_effect=_copy_fake),
        ):
            bad_magic = await nav.inspect_document_page(
                document_id="doc-nav-1", page_number=1, organization_id=1, user_id=7
            )
        assert not bad_magic.success and bad_magic.error.code == "validation_error"
        assert fake_dsts and not pathlib.Path(fake_dsts[-1]).exists()

        # Happy vision path + preflight + attribution + record_llm_usage + temp cleanup
        copied_dsts: list[str] = []

        def _copy_pdf(_bucket, _obj, dst):
            copied_dsts.append(dst)
            pathlib.Path(dst).write_bytes(sample_pdf.read_bytes())

        gw_calls: list[dict] = []
        seen_attr: list[object] = []

        async def _fake_gw(_client, *, tier, **kwargs):
            from app.core.llm_usage import _attribution

            seen_attr.append(_attribution.get())
            gw_calls.append({"tier": tier, **kwargs})
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="视觉检查结果OK"))],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
                model="qwen2.5-vl-7b",
            )

        usage_mock = AsyncMock()
        agent_usage_mock = MagicMock()
        real_stat_client = MagicMock()
        real_stat_client.stat_object.return_value = SimpleNamespace(size=sample_pdf.stat().st_size)
        with (
            patch(
                "app.core.minio_client.minio_client._client",
                real_stat_client,
            ),
            patch("app.core.minio_client.minio_client.fget_object", side_effect=_copy_pdf),
            patch("app.services.document_parser._preflight_pdf_streams") as preflight_spy,
            patch(
                "app.dependencies.get_rag_pipeline",
                return_value=SimpleNamespace(openai_client=MagicMock()),
            ),
            patch.object(nav, "gateway_chat_completion", side_effect=_fake_gw),
            patch.object(nav, "record_response_usage", usage_mock),
            patch.object(nav, "record_llm_usage", agent_usage_mock),
        ):
            vis_res = await nav.inspect_document_page(
                document_id="doc-nav-1",
                page_number=1,
                question="公章位置?",
                organization_id=1,
                user_id=7,
            )
        assert isinstance(vis_res, ToolResult) and vis_res.success
        assert vis_res.data["mode"] == "vision"
        assert vis_res.data["vision_available"] is True
        assert vis_res.data["model"] == "qwen2.5-vl-7b"
        assert vis_res.data["answer"] == "视觉检查结果OK"
        assert gw_calls and gw_calls[0]["tier"] == "standard"
        assert seen_attr and seen_attr[0] is not None
        assert seen_attr[0].source == "agent_vision"
        assert seen_attr[0].organization_id == 1 and seen_attr[0].user_id == 7
        content_parts = gw_calls[0]["messages"][0]["content"]
        assert any(
            p.get("type") == "image_url"
            and str(p.get("image_url", {}).get("url", "")).startswith("data:image/png;base64,")
            for p in content_parts
        )
        real_stat_client.stat_object.assert_called_once()
        preflight_spy.assert_called_once()
        # Standalone (no exec_ctx): records via record_response_usage ONLY (no double-count)
        usage_mock.assert_awaited_once()
        agent_usage_mock.assert_not_called()
        assert copied_dsts and not pathlib.Path(copied_dsts[-1]).exists()

        # Render exception still cleans up temp file
        err_dsts: list[str] = []

        def _copy_err(_bucket, _obj, dst):
            err_dsts.append(dst)
            pathlib.Path(dst).write_bytes(sample_pdf.read_bytes())

        with (
            patch(
                "app.core.minio_client.minio_client.stat_object",
                return_value=SimpleNamespace(size=sample_pdf.stat().st_size),
            ),
            patch("app.core.minio_client.minio_client.fget_object", side_effect=_copy_err),
            patch(
                "app.services.document_parser._preflight_pdf_streams",
                side_effect=RuntimeError("boom"),
            ),
        ):
            err_res = await nav.inspect_document_page(
                document_id="doc-nav-1", page_number=1, organization_id=1, user_id=7
            )
        assert not err_res.success and err_res.error.code == "image_processing_error"
        assert err_dsts and not pathlib.Path(err_dsts[-1]).exists()

        # grep_document timeout branch returns structured timeout error
        with patch.object(
            nav,
            "_find_matches_in_chunks",
            side_effect=TimeoutError("grep regex total budget exceeded"),
        ):
            timeout_res = await nav.grep_document(
                document_id="doc-nav-1",
                pattern=r"上限\d+万",
                is_regex=True,
                organization_id=1,
                user_id=7,
            )
        assert not timeout_res.success and timeout_res.error.code == "timeout"

        # document_parser_worker render_page_png op returns ok + non-empty png_b64
        from app.services import document_parser_worker

        worker_out: list[dict] = []
        document_parser_worker.run_payload(
            {"op": "render_page_png", "file_path": str(sample_pdf), "page_number": 1},
            write_result=worker_out.append,
        )
        assert worker_out and worker_out[0]["kind"] == "ok" and worker_out[0]["png_b64"]

        # inspect_document_page with exec_ctx + isolation: routes isolated AND calls record_llm_usage ONLY
        monkeypatch.setattr(settings, "DOCUMENT_PDF_ISOLATION_ENABLED", True)
        iso_spy = AsyncMock(return_value=("ZmFrZQ==", None))
        iso_usage_mock = AsyncMock()
        iso_agent_usage_mock = MagicMock()
        exec_ctx_stub = SimpleNamespace(total_tokens=0)
        with (
            patch(
                "app.core.minio_client.minio_client._client",
                real_stat_client,
            ),
            patch("app.core.minio_client.minio_client.fget_object", side_effect=_copy_pdf),
            patch.object(nav, "_render_pdf_page_isolated", iso_spy),
            patch(
                "app.dependencies.get_rag_pipeline",
                return_value=SimpleNamespace(openai_client=MagicMock()),
            ),
            patch.object(nav, "gateway_chat_completion", side_effect=_fake_gw),
            patch.object(nav, "record_response_usage", iso_usage_mock),
            patch.object(nav, "record_llm_usage", iso_agent_usage_mock),
        ):
            iso_res = await nav.inspect_document_page(
                document_id="doc-nav-1",
                page_number=1,
                organization_id=1,
                user_id=7,
                run_context=SimpleNamespace(extra={"exec_ctx": exec_ctx_stub}),
            )
        assert iso_res.success and iso_res.data["mode"] == "vision"
        iso_spy.assert_awaited_once()
        iso_agent_usage_mock.assert_called_once()
        iso_usage_mock.assert_not_awaited()

        # _render_pdf_page_png_b64 rejects NaN page dimensions
        class _FakePdfPage:
            def get_size(self):
                return (float("nan"), 800.0)

            def close(self):
                pass

        class _FakePdfDoc:
            def __len__(self):
                return 1

            def __getitem__(self, _idx):
                return _FakePdfPage()

            def close(self):
                pass

        with (
            patch("app.services.document_parser._preflight_pdf_streams"),
            patch("pypdfium2.PdfDocument", return_value=_FakePdfDoc()),
        ):
            nan_png, nan_err = nav._render_pdf_page_png_b64("dummy.pdf", 1)
        assert nan_png is None and nan_err == "Invalid PDF page dimensions"
    finally:
        await engine.dispose()
