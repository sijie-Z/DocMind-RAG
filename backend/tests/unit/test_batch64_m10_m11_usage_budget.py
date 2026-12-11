"""批次六十四 M-10 / M-11：摘要与 GraphRAG usage 入账、工作流运行预算。

覆盖：
- M-10 文档背景摘要（document_summary）与 GraphRAG 实体抽取
  （graph_extraction）的 provider usage 落 token_usage_records；
- M-11 服务端默认运行预算不可被作者关闭、作者值只能收紧；
- 节点级 maxTokens 服务端钳制；
- 每个 LLM 节点前的组织配额复查，拒绝时节点根本不被调用。

变异点：
- 删除摘要/GraphRAG 的 record 调用 → 对应用例红；
- 删除 ``_bounded_run_budget`` 默认值/上限钳制 → 预算用例红；
- 删除 get_llm 的 maxTokens 钳制 → 节点钳制用例红；
- 删除 ``_check_org_quota_before_node`` 调用 → 节点配额用例红。
"""

import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage

import app.api.v1.endpoints.token_usage as token_usage_module
import app.services.workflow_engine as workflow_engine
from app.core.llm_usage import LLMUsageAttribution, llm_usage_attribution
from app.exceptions import QuotaExceededError
from app.schemas.workflow import WorkflowConfig, WorkflowEdge, WorkflowNode
from app.services.document_parser import DocumentParser
from app.services.graph_rag_service import graph_rag_service
from app.services.workflow_engine import WorkflowEngine

ORG = 31
USER = 47


@pytest.fixture
def capture_usage(monkeypatch):
    captured: list[dict] = []

    async def _record(**kwargs):
        captured.append(kwargs)

    monkeypatch.setattr(token_usage_module, "record_token_usage", _record)
    return captured


def _client_with_response(content: str):
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(prompt_tokens=13, completion_tokens=5),
    )

    class _Completions:
        async def create(self, **_kwargs):
            return response

    client = SimpleNamespace()
    client.chat = SimpleNamespace(completions=_Completions())
    return client


# ── M-10：文档摘要 usage ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_document_summary_records_usage(capture_usage, monkeypatch, tmp_path):
    import app.services.rag_service as rag_service_module

    fake_pipeline = SimpleNamespace(openai_client=_client_with_response("背景摘要"))
    monkeypatch.setattr(rag_service_module, "get_rag_pipeline", lambda: fake_pipeline)
    path = tmp_path / "long.txt"
    path.write_text("A" * 1500, encoding="utf-8")

    result = await DocumentParser().parse_local_file(str(path), str(ORG), user_id=USER)

    assert result["content"].startswith("AAA")
    summary_records = [r for r in capture_usage if r["source"] == "document_summary"]
    assert len(summary_records) == 1
    record = summary_records[0]
    assert record["organization_id"] == ORG
    assert record["user_id"] == USER
    assert record["feature"] == "document_summary"
    assert (record["input_tokens"], record["output_tokens"]) == (13, 5)


@pytest.mark.asyncio
async def test_document_summary_without_user_does_not_record(capture_usage, monkeypatch, tmp_path):
    import app.services.rag_service as rag_service_module

    fake_pipeline = SimpleNamespace(openai_client=_client_with_response("背景摘要"))
    monkeypatch.setattr(rag_service_module, "get_rag_pipeline", lambda: fake_pipeline)
    path = tmp_path / "long.txt"
    path.write_text("A" * 1500, encoding="utf-8")

    await DocumentParser().parse_local_file(str(path), str(ORG), user_id=None)

    assert capture_usage == [], "无真实用户上下文不得把成本记到 0 号用户"


@pytest.mark.asyncio
async def test_graph_extraction_records_usage(capture_usage):
    payload = json.dumps(
        [
            {
                "name": "甲公司",
                "type": "ORGANIZATION",
                "aliases": [],
                "chunk_id": "c1",
                "quote": "甲公司与乙公司",
                "confidence": 0.9,
                "relations": [],
            }
        ],
        ensure_ascii=False,
    )
    client = _client_with_response(payload)

    parsed = await graph_rag_service._llm_extract_batch(
        [{"chunk_id": "c1", "text": "甲公司与乙公司"}],
        client,
        "graph-model",
        organization_id=ORG,
        user_id=USER,
    )

    assert isinstance(parsed, list) and parsed[0]["name"] == "甲公司"
    assert len(capture_usage) == 1
    record = capture_usage[0]
    assert record["source"] == "graph_extraction"
    assert record["feature"] == "graph_extraction"
    assert record["organization_id"] == ORG
    assert record["user_id"] == USER
    assert record["model"] == "graph-model"
    assert (record["input_tokens"], record["output_tokens"]) == (13, 5)


@pytest.mark.asyncio
async def test_context_attribution_still_works_for_explicit_recorder(capture_usage):
    """显式归因接口与上下文归因共用同一写入口，不重复记账。"""
    from app.core.llm_usage import record_response_usage_for

    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="x"))],
        usage=SimpleNamespace(prompt_tokens=3, completion_tokens=4),
    )
    with llm_usage_attribution(
        LLMUsageAttribution(organization_id=1, user_id=2, source="rag_retrieval")
    ):
        await record_response_usage_for(
            response,
            model="m",
            source="graph_extraction",
            organization_id=ORG,
            user_id=USER,
        )
    assert len(capture_usage) == 1
    assert capture_usage[0]["source"] == "graph_extraction"


# ── M-11：工作流运行预算 ──────────────────────────────────────────────────


class _RecordingLLM:
    def __init__(self, *responses: AIMessage):
        self.responses = list(responses)
        self.calls = 0

    async def ainvoke(self, messages):
        self.calls += 1
        return self.responses[min(self.calls - 1, len(self.responses) - 1)]


def _llm_response(tokens_in: int, tokens_out: int) -> AIMessage:
    return AIMessage(
        content="ok",
        response_metadata={"model_name": "gpt-4o-mini"},
        usage_metadata={
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "total_tokens": tokens_in + tokens_out,
        },
    )


def _qwen_response(tokens_in: int, tokens_out: int) -> AIMessage:
    """ChatTongyi/DashScope 形态：usage 在 response_metadata["token_usage"]。"""
    return AIMessage(
        content="ok",
        response_metadata={
            "model_name": "qwen-plus",
            "token_usage": {
                "input_tokens": tokens_in,
                "output_tokens": tokens_out,
                "total_tokens": tokens_in + tokens_out,
            },
        },
    )


def _flow(*node_types: str, **limits) -> WorkflowConfig:
    nodes = [
        WorkflowNode(id=f"n{i}", type=t, data={}, position={}) for i, t in enumerate(node_types)
    ]
    edges = [
        WorkflowEdge(id=f"e{i}", source=nodes[i].id, target=nodes[i + 1].id)
        for i in range(len(nodes) - 1)
    ]
    return WorkflowConfig(nodes=nodes, edges=edges, **limits)


def _patch_llm(monkeypatch, llm):
    monkeypatch.setattr(
        "app.services.workflow_engine.NodeExecutor.get_llm", lambda self, _t="openai": llm
    )


@pytest.mark.asyncio
async def test_default_budget_applies_when_author_omits_it(monkeypatch):
    """作者不配 max_tokens 时服务端默认预算生效（不可通过省略关闭）。"""
    monkeypatch.setattr(workflow_engine.settings, "WORKFLOW_DEFAULT_MAX_TOKENS", 150)
    monkeypatch.setattr(workflow_engine.settings, "WORKFLOW_HARD_MAX_TOKENS", 1000)
    monkeypatch.setattr(workflow_engine.settings, "WORKFLOW_DEFAULT_MAX_COST_USD", 100.0)
    llm = _RecordingLLM(_llm_response(100, 100))
    _patch_llm(monkeypatch, llm)

    engine = WorkflowEngine(_flow("input", "llm_openai", "llm_openai", "output"))
    assert engine.max_tokens == 150
    result = await engine.execute({"text": "hi"})

    assert result["success"] is False
    assert "token 预算" in result["error"]
    assert llm.calls == 1, "默认预算必须拦住第二个付费节点"


@pytest.mark.asyncio
async def test_author_budget_can_tighten_but_not_disable(monkeypatch):
    monkeypatch.setattr(workflow_engine.settings, "WORKFLOW_DEFAULT_MAX_TOKENS", 1000)
    monkeypatch.setattr(workflow_engine.settings, "WORKFLOW_HARD_MAX_TOKENS", 1234)
    monkeypatch.setattr(workflow_engine.settings, "WORKFLOW_DEFAULT_MAX_COST_USD", 0.5)
    monkeypatch.setattr(workflow_engine.settings, "WORKFLOW_HARD_MAX_COST_USD", 2.5)

    tightened = WorkflowEngine(_flow("input", max_tokens=10, max_cost_usd=0.1))
    assert tightened.max_tokens == 10
    assert tightened.max_cost_usd == pytest.approx(0.1)

    clamped = WorkflowEngine(_flow("input", max_tokens=10**9, max_cost_usd=10**9))
    assert clamped.max_tokens == 1234, "作者超限值必须钳制到服务端 hard 上限"
    assert clamped.max_cost_usd == pytest.approx(2.5)

    omitted = WorkflowEngine(_flow("input"))
    assert omitted.max_tokens == 1000
    assert omitted.max_cost_usd == pytest.approx(0.5)


def test_node_max_tokens_is_clamped(monkeypatch):
    captured: list[dict] = []

    class _FakeChatOpenAI:
        def __init__(self, **kwargs):
            captured.append(kwargs)

        def with_options(self, **_kwargs):  # pragma: no cover - 本用例只检查构造参数
            return self

    monkeypatch.setattr(workflow_engine, "ChatOpenAI", _FakeChatOpenAI)
    monkeypatch.setattr(workflow_engine.settings, "WORKFLOW_MAX_NODE_TOKENS", 256)
    monkeypatch.setattr(workflow_engine.settings, "OPENAI_API_KEY", "k")

    node = WorkflowNode(id="n", type="llm_openai", data={"maxTokens": 10**6})
    workflow_engine.NodeExecutor(node).get_llm("openai")

    assert captured and captured[0]["max_tokens"] == 256


@pytest.mark.asyncio
async def test_qwen_two_nodes_usage_recorded_and_run_completes(monkeypatch):
    """F1：ChatTongyi 的 token_usage 必须被读取，2 节点 Qwen 工作流不得被默认预算误杀。"""
    monkeypatch.setattr(workflow_engine.settings, "WORKFLOW_DEFAULT_MAX_TOKENS", 1000)
    monkeypatch.setattr(workflow_engine.settings, "WORKFLOW_HARD_MAX_TOKENS", 10_000)
    monkeypatch.setattr(workflow_engine.settings, "WORKFLOW_DEFAULT_MAX_COST_USD", 1.0)
    llm = _RecordingLLM(_qwen_response(60, 40))
    _patch_llm(monkeypatch, llm)

    engine = WorkflowEngine(_flow("input", "llm_qwen", "llm_qwen", "output"))
    result = await engine.execute({"text": "hi"})

    assert result["success"] is True, result.get("error")
    assert llm.calls == 2, "第二个 Qwen 节点必须能执行"
    qwen_nodes = [r for r in engine.get_node_results() if r.node_type == "llm_qwen"]
    assert [(r.tokens_in, r.tokens_out) for r in qwen_nodes] == [(60, 40), (60, 40)]
    assert all(r.cost_usd is None for r in qwen_nodes), "Qwen 未定价，不得猜成本"
    assert engine._cost_unpriced is True
    assert engine._tokens_used == 200


@pytest.mark.asyncio
async def test_unpriced_model_two_nodes_complete_with_token_cap(monkeypatch):
    """F1：未定价模型（gpt-3.5-turbo）有 token 但无价格 → 不触发成本超支。"""
    monkeypatch.setattr(workflow_engine.settings, "WORKFLOW_DEFAULT_MAX_TOKENS", 1000)
    monkeypatch.setattr(workflow_engine.settings, "WORKFLOW_HARD_MAX_TOKENS", 10_000)
    monkeypatch.setattr(workflow_engine.settings, "WORKFLOW_DEFAULT_MAX_COST_USD", 0.0001)
    response = AIMessage(
        content="ok",
        response_metadata={"model_name": "gpt-3.5-turbo"},
        usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    )
    llm = _RecordingLLM(response)
    _patch_llm(monkeypatch, llm)

    engine = WorkflowEngine(_flow("input", "llm_openai", "llm_openai", "output"))
    result = await engine.execute({"text": "hi"})

    assert result["success"] is True, result.get("error")
    assert llm.calls == 2
    nodes = [r for r in engine.get_node_results() if r.node_type == "llm_openai"]
    assert [(r.tokens_in, r.tokens_out) for r in nodes] == [(10, 5), (10, 5)]
    assert all(r.cost_usd is None for r in nodes)
    # token 上限仍硬生效：把预算调到低于已用值时，后续调用必须被拦。
    engine2 = WorkflowEngine(_flow("input", max_tokens=10))
    engine2._tokens_used = 10
    with pytest.raises(workflow_engine.WorkflowBudgetExceededError):
        engine2._check_budget()


@pytest.mark.asyncio
async def test_per_node_quota_check_blocks_before_llm_call(monkeypatch):
    async def _quota() -> None:
        raise QuotaExceededError(detail={"used": 9, "quota": 9, "reset_at": "2027-01-01"})

    llm = _RecordingLLM(_llm_response(10, 5))
    _patch_llm(monkeypatch, llm)
    engine = WorkflowEngine(
        _flow("input", "llm_openai", "output"),
        organization_id=1,
        user_id=2,
        quota_check=_quota,
    )

    result = await engine.execute({"text": "hi"})

    assert result["success"] is False
    assert "组织月度配额" in result["error"]
    assert llm.calls == 0, "配额拒绝必须发生在 LLM 节点调用之前"
