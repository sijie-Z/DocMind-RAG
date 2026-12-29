"""批次六十九：reranker 部署真实性（缺失依赖不崩、provider/降级显式暴露）。

判别力：
- 本地依赖缺失 → 不尝试加载 torch、不崩溃，attempts 明确写 local_deps_missing，
  runtime status 按配置给出 zhipu/llm/degraded，绝不再静默假装 local；
- 依赖存在（或注入确定性模型）→ provider=local；
- 后备 provider 生效时 → provider 如实为 zhipu，且 local 失败原因可见；
- /health 载荷与检索响应 sink 携带 rerank_provider/rerank_degraded。
"""

from __future__ import annotations

import importlib.util
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.rag import reranker as reranker_module
from app.rag.pipeline import RAGPipeline
from app.rag.reranker import rerank, rerank_runtime_status


def _hits() -> list[dict]:
    # strict 为默认原文模式：pipeline 证据出口需要可验证的 parser_original O。
    return [
        {
            "chunk_id": "a",
            "content": "alpha 条款",
            "original_text": "alpha 条款",
            "text_provenance": "parser_original",
            "filename": "a.md",
            "score": 0.9,
        },
        {
            "chunk_id": "b",
            "content": "beta 条款",
            "original_text": "beta 条款",
            "text_provenance": "parser_original",
            "filename": "b.md",
            "score": 0.8,
        },
    ]


def _isolate(monkeypatch, *, missing: list[str], api_key: str | None = None) -> None:
    monkeypatch.setattr(settings, "RAG_ENABLE_RERANKER", True)
    monkeypatch.setattr(settings, "RERANK_USE_LOCAL", True)
    monkeypatch.setattr(settings, "RERANK_API_KEY", api_key)
    monkeypatch.setattr(settings, "RAG_RERANK_API_KEY", None)
    monkeypatch.setattr(settings, "RERANK_API_URL", "https://fake.local" if api_key else None)
    monkeypatch.setattr(settings, "RAG_RERANK_API_URL", None)
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", None)
    monkeypatch.setattr(settings, "ENABLE_LOCAL_LLM", False)

    # 不依赖运行环境是否真的装了 torch：直接 mock importlib.util.find_spec。
    # 缺失 → None；存在 → 假 spec（本地路径由测试注入的 fake cross-encoder 接管）。
    real_find_spec = importlib.util.find_spec

    def fake_find_spec(name, package=None):
        if name in reranker_module._LOCAL_RERANK_DEPS:
            return None if name in missing else SimpleNamespace(origin="mocked")
        return real_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    # 警告只发一次是进程级状态；同一测试会话里前面的用例可能已置位，必须重置，
    # 否则 caplog 断言依赖测试顺序（PR #846 失败根因）。
    monkeypatch.setattr(reranker_module, "_local_deps_warned", False)


@pytest.mark.asyncio
async def test_missing_deps_degrade_explicitly_without_crash(monkeypatch, caplog):
    _isolate(monkeypatch, missing=["torch", "sentence_transformers"])
    hits = _hits()

    result, info = await rerank("alpha", hits)

    assert result is hits  # original order preserved
    assert info["status"] == "degraded"
    assert info["provider"] == "degraded"
    assert info["path"] == "noop"
    assert info["attempts"][0] == {
        "path": "local",
        "ok": False,
        "reason": "local_deps_missing: torch,sentence_transformers",
    }
    assert all(attempt["ok"] is False for attempt in info["attempts"])
    assert any("dependencies missing" in rec.getMessage().lower() for rec in caplog.records)


def test_runtime_status_missing_deps_no_fallback_is_degraded(monkeypatch):
    _isolate(monkeypatch, missing=["torch", "sentence_transformers"])

    status = rerank_runtime_status()

    assert status["provider"] == "degraded"
    assert status["rerank_provider"] == "degraded"
    assert status["degraded"] is True
    assert status["rerank_degraded"] is True
    assert status["local_available"] is False
    assert status["local_missing_deps"] == ["torch", "sentence_transformers"]
    assert "local_deps_missing" in status["reason"]


def test_runtime_status_reports_configured_fallback(monkeypatch):
    _isolate(monkeypatch, missing=["torch"], api_key="test-key")

    status = rerank_runtime_status()

    assert status["provider"] == "zhipu"
    assert status["rerank_provider"] == "zhipu"
    assert status["rerank_degraded"] is False
    assert status["model"] == settings.RERANK_MODEL or status["model"] == "rerank"


@pytest.mark.asyncio
async def test_deps_present_uses_local(monkeypatch):
    _isolate(monkeypatch, missing=[])

    class _Fake:
        def predict(self, pairs, show_progress_bar=False):
            class _Arr:
                def tolist(self):
                    return [2.0, 1.0]

            return _Arr()

    monkeypatch.setattr(reranker_module, "_get_cross_encoder", lambda *a, **k: _Fake())

    ordered, info = await rerank("alpha", _hits())

    assert info["status"] == "ok"
    assert info["provider"] == "local"
    assert [h["chunk_id"] for h in ordered] == ["a", "b"]
    assert all("rerank_score" in h for h in ordered)


@pytest.mark.asyncio
async def test_configured_zhipu_fallback_is_reported(monkeypatch):
    _isolate(monkeypatch, missing=["torch"], api_key="test-key")

    async def _fake_zhipu(query, candidates, top_n):
        return list(reversed(candidates)), None

    monkeypatch.setattr(reranker_module, "_rerank_zhipu", _fake_zhipu)

    ordered, info = await rerank("alpha", _hits())

    assert info["status"] == "ok"
    assert info["provider"] == "zhipu"
    assert info["path"] == "zhipu"
    assert info["attempts"][0]["reason"] == "local_deps_missing: torch"
    assert [h["chunk_id"] for h in ordered] == ["b", "a"]


@pytest.mark.asyncio
async def test_pipeline_rerank_status_sink_exposes_provider(monkeypatch):
    pipeline = RAGPipeline()

    async def fake_retrieve(
        query,
        organization_id,
        top_k,
        document_ids=None,
        debug=False,
        search_mode=None,
        doc_cap=None,
        blocked_document_ids=None,
    ):
        return [dict(h) for h in _hits()], [], None, []

    async def fake_rerank(query, docs, client=None, **kwargs):
        return list(docs), {
            "status": "ok",
            "path": "zhipu",
            "provider": "zhipu",
            "reason": None,
            "attempts": [{"path": "local", "ok": False, "reason": "local_deps_missing: torch"}],
            "scores_attached": False,
            "model": "rerank-v1",
        }

    monkeypatch.setattr(pipeline.retriever, "retrieve", fake_retrieve)
    monkeypatch.setattr("app.rag.pipeline.rerank", fake_rerank)
    sink: dict = {}

    await pipeline.search_knowledge_base("alpha", 1, top_k=2, rerank_status_sink=sink)

    assert sink["rerank_provider"] == "zhipu"
    assert sink["rerank_degraded"] is False
    assert sink["rerank_status"] == "ok"
    assert sink["rerank_model"] == "rerank-v1"


def test_health_payload_exposes_reranker(monkeypatch):
    from app import bootstrap

    monkeypatch.setattr(
        "app.rag.reranker.rerank_runtime_status",
        lambda: {
            "provider": "degraded",
            "rerank_provider": "degraded",
            "degraded": True,
            "rerank_degraded": True,
            "reason": "local_deps_missing: torch",
            "model": None,
        },
    )

    payload = bootstrap._reranker_status_payload()

    assert payload["rerank_provider"] == "degraded"
    assert payload["rerank_degraded"] is True
    assert "local_deps_missing" in payload["reason"]


def test_health_and_readyz_endpoints_include_reranker(monkeypatch):
    """变异守护：健康端点漏掉 rerank_provider/rerank_degraded 必须红。"""
    from fastapi.testclient import TestClient

    from app import bootstrap
    from app.main import app

    async def _fake_checks():
        return {}, {}

    monkeypatch.setattr(bootstrap, "_run_health_checks", _fake_checks)
    monkeypatch.setattr(bootstrap, "_run_readiness_checks", _fake_checks)
    monkeypatch.setattr(
        "app.rag.reranker.rerank_runtime_status",
        lambda: {
            "provider": "zhipu",
            "rerank_provider": "zhipu",
            "degraded": False,
            "rerank_degraded": False,
            "reason": "local_deps_missing: torch",
            "model": "rerank",
        },
    )

    client = TestClient(app)
    health = client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["rerank_provider"] == "zhipu"
    assert body["rerank_degraded"] is False
    assert body["reranker"]["provider"] == "zhipu"

    ready = client.get("/readyz")
    assert ready.status_code in (200, 503)  # 依赖桩为空时只验证载荷，不验证就绪
    ready_body = ready.json()
    assert ready_body["rerank_provider"] == "zhipu"
    assert ready_body["rerank_degraded"] is False
    assert ready_body["reranker"]["model"] == "rerank"


@pytest.mark.asyncio
async def test_missing_local_deps_never_silently_calls_llm_by_default(monkeypatch):
    """ADR-009 D3：缺本地依赖且未配专用 Rerank API 时，默认不得静默调昂贵对话模型。"""
    _isolate(monkeypatch, missing=["torch", "sentence_transformers"])
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "sk-test")
    assert getattr(settings, "RERANK_ALLOW_LLM_FALLBACK", None) is False

    status = rerank_runtime_status()
    assert status["provider"] == "degraded"
    assert status["rerank_degraded"] is True
    assert "llm_fallback_disabled" in (status["reason"] or "")

    class _SpyClient:
        def with_options(self, **kwargs):
            raise AssertionError("must not call chat LLM by default")

    hits = _hits()
    ordered, info = await rerank("alpha", hits, llm_client=_SpyClient())
    assert ordered is hits
    assert info["status"] == "degraded"
    assert info["provider"] == "degraded"
    assert info["attempts"][-1] == {
        "path": "llm",
        "ok": False,
        "reason": "llm_fallback_disabled",
    }


@pytest.mark.asyncio
async def test_explicit_llm_fallback_opt_in_calls_llm(monkeypatch):
    """显式开启 RERANK_ALLOW_LLM_FALLBACK=True 时才允许走 LLM 后备。"""
    _isolate(monkeypatch, missing=["torch", "sentence_transformers"])
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setattr(settings, "RERANK_ALLOW_LLM_FALLBACK", True)

    status = rerank_runtime_status()
    assert status["provider"] == "llm"
    assert status["rerank_degraded"] is False

    async def _fake_llm(query, candidates, top_n, llm_client):
        return list(reversed(candidates)), None

    monkeypatch.setattr(reranker_module, "_rerank_llm", _fake_llm)
    ordered, info = await rerank("alpha", _hits(), llm_client=object())
    assert info["status"] == "ok"
    assert info["provider"] == "llm"
    assert [h["chunk_id"] for h in ordered] == ["b", "a"]


@pytest.mark.asyncio
async def test_rerank_api_url_trailing_rerank_not_duplicated_and_score_fallback(monkeypatch):
    """专用 Rerank API URL 已含 /rerank 时不重复拼接，且兼容 data/score 与索引去重。"""
    import sys
    import types

    monkeypatch.setattr(settings, "RERANK_API_KEY", "test-key")
    monkeypatch.setattr(settings, "RERANK_API_URL", "https://api.siliconflow.cn/v1/rerank")
    monkeypatch.setattr(settings, "RAG_RERANK_API_KEY", None)
    monkeypatch.setattr(settings, "RAG_RERANK_API_URL", None)

    captured_urls: list[str] = []

    class _FakeResp:
        status_code = 200

        def json(self):
            return {
                "data": [
                    {"index": 1, "score": 0.91},
                    {"index": 1, "score": 0.5},  # duplicate index ignored
                    {"index": 0, "score": 0.22},
                ]
            }

    class _FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None, timeout=None):
            captured_urls.append(url)
            return _FakeResp()

    monkeypatch.setitem(sys.modules, "httpx", types.SimpleNamespace(AsyncClient=_FakeClient))

    ordered, reason = await reranker_module._rerank_zhipu("alpha", _hits(), top_n=2)
    assert reason is None
    assert captured_urls == ["https://api.siliconflow.cn/v1/rerank"]
    assert [h["chunk_id"] for h in ordered] == ["b", "a"]
    assert ordered[0]["rerank_score"] == pytest.approx(0.91)
    assert ordered[1]["rerank_score"] == pytest.approx(0.22)


@pytest.mark.asyncio
async def test_rerank_api_edge_cases_scores_indices_and_urls(monkeypatch):
    """Kills surviving mutations: results=[] vs None, score=0.0, bool/NaN/Inf, invalid idx, query string URL."""
    import sys
    import types

    monkeypatch.setattr(settings, "RERANK_API_KEY", "test-key")
    monkeypatch.setattr(settings, "RAG_RERANK_API_KEY", None)
    monkeypatch.setattr(settings, "RAG_RERANK_API_URL", None)

    def _mock_httpx(payload, urls):
        class _Resp:
            status_code = 200

            def json(self):
                return payload

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, headers=None, json=None, timeout=None):
                urls.append(url)
                return _Resp()

        monkeypatch.setitem(sys.modules, "httpx", types.SimpleNamespace(AsyncClient=_Client))

    # 1. Explicit empty results=[] must NOT fall back to data
    urls: list[str] = []
    monkeypatch.setattr(settings, "RERANK_API_URL", "https://api.example.com/v1/")
    _mock_httpx({"results": [], "data": [{"index": 1, "score": 0.99}]}, urls)
    ordered, reason = await reranker_module._rerank_zhipu("alpha", _hits(), top_n=2)
    assert reason is None
    assert urls == ["https://api.example.com/v1/rerank"]
    assert [h["chunk_id"] for h in ordered] == ["a", "b"]
    assert all("rerank_score" not in h for h in ordered)

    # 2. relevance_score=0.0 preserved; relevance_score=None falls back to score; query string preserved
    urls = []
    monkeypatch.setattr(settings, "RERANK_API_URL", "https://api.example.com/v1?api-version=1")
    _mock_httpx(
        {
            "results": [
                {"index": 0, "relevance_score": 0.0, "score": 0.9},
                {"index": 1, "relevance_score": None, "score": 0.7},
            ]
        },
        urls,
    )
    ordered, reason = await reranker_module._rerank_zhipu("alpha", _hits(), top_n=2)
    assert reason is None
    assert urls == ["https://api.example.com/v1/rerank?api-version=1"]
    assert ordered[0]["rerank_score"] == pytest.approx(0.0)
    assert ordered[1]["rerank_score"] == pytest.approx(0.7)

    # 3. Reject bool/NaN/Inf scores and bool/negative/out-of-range/str indices
    for bad_score in ("NaN", float("inf"), False, True):
        urls = []
        _mock_httpx(
            {
                "results": [
                    {"index": True, "score": 0.99},
                    {"index": -1, "score": 0.99},
                    {"index": 99, "score": 0.99},
                    {"index": "0", "score": 0.99},
                    {"index": 1, "relevance_score": bad_score},
                ]
            },
            urls,
        )
        ordered, reason = await reranker_module._rerank_zhipu("alpha", _hits(), top_n=2)
        assert reason is None
        assert [h["chunk_id"] for h in ordered] == ["b", "a"]
        assert "rerank_score" not in ordered[0]
        assert "rerank_score" not in ordered[1]

    # 4. Malformed non-list results payload must fail honestly instead of returning status=ok
    _mock_httpx({"results": "bad"}, [])
    ordered_bad, reason_bad = await reranker_module._rerank_zhipu("alpha", _hits(), top_n=2)
    assert ordered_bad is None
    assert reason_bad == "zhipu_bad_results"


def test_runtime_status_local_llm_respects_allow_flag(monkeypatch):
    _isolate(monkeypatch, missing=["torch", "sentence_transformers"])
    monkeypatch.setattr(settings, "ENABLE_LOCAL_LLM", True)
    monkeypatch.setattr(settings, "RERANK_ALLOW_LLM_FALLBACK", False)
    status_off = rerank_runtime_status()
    assert status_off["provider"] == "degraded"
    assert "llm_fallback_disabled" in (status_off["reason"] or "")

    monkeypatch.setattr(settings, "RERANK_ALLOW_LLM_FALLBACK", True)
    assert rerank_runtime_status()["provider"] == "llm"
