"""#239 minor-7：两处"用量接线"的回归钉子（#202 遗留）。

planner 流式采集与 loop 无工具直答分支此前无自动化测试（评审实测可用但无保护）。
两处各一条判别性用例：删掉对应 `record_llm_usage(...)` 调用，用例必须变红。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agent.config import AgentConfig
from app.agent.exec_context import ExecutionContext
from app.agent.planner import Planner


def _chunk(content=None, usage=None, model=None):
    c = MagicMock()
    if content is None:
        c.choices = []
    else:
        c.choices = [SimpleNamespace(delta=SimpleNamespace(content=content))]
    c.usage = usage
    c.model = model
    return c


class _FakeStream:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    def __aiter__(self):
        self._it = iter(self._chunks)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration from None


@pytest.mark.asyncio
async def test_planner_streaming_collects_usage_into_ctx():
    """变异点：删 planner 里 `record_llm_usage(SimpleNamespace(usage=stream_usage), ctx)`
    → 本用例红（ctx.total_tokens 变回 0）。"""
    plan_json = (
        '{"goal": "g", "reasoning": "r", '
        '"steps": [{"id": "s1", "description": "d", "dependencies": []}]}'
    )
    chunks = [
        _chunk("```json\n"),
        _chunk(plan_json),
        _chunk("\n```"),
        _chunk(None, SimpleNamespace(prompt_tokens=100, completion_tokens=20)),
    ]

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=_FakeStream(chunks))

    planner = Planner(client, AgentConfig())
    ctx = ExecutionContext(query="q")

    [_ async for _ in planner.plan("q", ctx=ctx)]

    assert ctx.total_tokens == 120, (
        "流式 usage（include_usage 末块）必须经单一入口入账（#202 / #239 minor-7）"
    )
    sent = client.chat.completions.create.await_args.kwargs
    assert sent.get("stream_options") == {"include_usage": True}, (
        "请求侧必须显式索取 usage（评审 minor-1：删掉该参数此前无断言拦截）"
    )


def _agent_tokens(model: str, direction: str) -> float:
    from app.core.prometheus import _get_real

    real = _get_real()
    assert real is not None, "conftest 应已开启 PROMETHEUS_ENABLED（真实指标）"
    return real["AGENT_TOKENS"].labels(model=model, direction=direction)._value.get()


@pytest.mark.asyncio
async def test_planner_streaming_model_label_carried_into_metric():
    """issue #269 附带项：流式包装必须带上 chunk 的 model —— 此前恒落 "unknown"。

    变异验证：把 planner 的包装改回 `SimpleNamespace(usage=stream_usage)`
    （不带 model）→ 本用例红（#239 residual R5 的"后续可给 wrapper 带上 model"）。
    """
    plan_json = (
        '{"goal": "g", "reasoning": "r", '
        '"steps": [{"id": "s1", "description": "d", "dependencies": []}]}'
    )
    chunks = [
        _chunk("```json\n", model="deepseek-v4-pro"),
        _chunk(plan_json, model="deepseek-v4-pro"),
        _chunk("\n```", model="deepseek-v4-pro"),
        _chunk(
            None,
            SimpleNamespace(prompt_tokens=100, completion_tokens=20),
            model="deepseek-v4-pro",
        ),
    ]

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=_FakeStream(chunks))

    planner = Planner(client, AgentConfig())
    ctx = ExecutionContext(query="q")

    before = _agent_tokens("deepseek-v4-pro", "input")
    [_ async for _ in planner.plan("q", ctx=ctx)]

    assert ctx.total_tokens == 120
    assert _agent_tokens("deepseek-v4-pro", "input") == before + 100, (
        "流式 usage 的 model 标签必须来自 chunk（此前包装丢 model → 恒 unknown）"
    )


@pytest.mark.asyncio
async def test_toolless_run_accounts_usage_into_execution_context(monkeypatch):
    """变异点：删 loop 无工具直答分支的 `record_llm_usage(response, ctx)` → 本用例红。"""
    from app.agent.loop import PERAgentLoop

    async def _no_save(self, ttl=86400 * 7):
        return False

    monkeypatch.setattr(ExecutionContext, "save", _no_save)

    class _FakeMemory:
        def reset_working(self):
            pass

        def get_all_results(self):
            return {}

        def store_step_result(self, *a, **k):
            pass

        def get_step_result(self, *a, **k):
            return None

        async def record_interaction(self, *a, **k):
            pass

    resp = MagicMock()
    msg = MagicMock()
    msg.content = "直答内容"
    msg.tool_calls = None
    resp.choices = [MagicMock()]
    resp.choices[0].message = msg
    resp.usage = SimpleNamespace(prompt_tokens=50, completion_tokens=10)

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=resp)

    loop = PERAgentLoop(
        client,
        AgentConfig(
            enable_planning=False,
            enable_tools=False,
            enable_reflection=False,
            enable_memory=False,
            enable_thinking=False,
            enable_experience=False,
        ),
        organization_id=1,
        user_id=0,
    )
    loop.memory = _FakeMemory()
    loop._write_experiences = AsyncMock()

    events = await asyncio.wait_for(_collect(loop), timeout=15.0)

    ctx_events = [e for e in events if e.type == "execution_context"]
    assert ctx_events, "run 必须发出 execution_context 事件"
    assert ctx_events[-1].content["total_tokens"] == 60, (
        "无工具直答分支的 usage 必须入账（#202 / #239 minor-7）"
    )
    assert any(e.type == "done" for e in events)


async def _collect(loop) -> list:
    return [e async for e in loop.run("问题")]


@pytest.mark.asyncio
async def test_rag_pipeline_stream_requests_and_reports_real_chunk_usage():
    """变异点：chat_stream 不传 include_usage 或不读取 chunk.usage → 实报 token 退回 len/1.5 估算。"""
    from app.rag.pipeline import RAGPipeline

    chunks = [
        _chunk("hi"),
        _chunk(
            None,
            SimpleNamespace(
                prompt_tokens=320,
                completion_tokens=45,
                total_tokens=365,
                prompt_cache_hit_tokens=200,
            ),
        ),
    ]
    client = MagicMock()
    client.with_options = MagicMock(return_value=client)
    client.chat.completions.create = AsyncMock(return_value=_FakeStream(chunks))

    pipeline = RAGPipeline(openai_client=client)
    received = [
        c
        async for c in pipeline.chat_stream(
            "q",
            [
                {
                    "chunk_id": "c1",
                    "filename": "doc.md",
                    "content": "context body",
                    "original_text": "context body",
                    "text_provenance": "parser_original",
                }
            ],
            enable_compression=False,
            enable_masking=False,
        )
    ]

    assert received == ["hi"]
    sent = client.chat.completions.create.await_args.kwargs
    assert sent.get("stream_options") == {"include_usage": True}
    assert "extra_body" not in sent
    assert pipeline.get_last_token_usage() == (320, 45), (
        "末块携带真实 usage 时 report_tokens 必须使用真实值，而非 len/1.5 启发式估算"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tail_usage",
    [None, SimpleNamespace(prompt_tokens=0, completion_tokens=0), MagicMock()],
)
async def test_rag_pipeline_stream_falls_back_when_chunk_usage_absent_or_zero(tail_usage):
    from app.rag.pipeline import RAGPipeline

    chunks = [_chunk("hello world response"), _chunk(None, tail_usage)]
    client = MagicMock()
    client.with_options = MagicMock(return_value=client)
    client.chat.completions.create = AsyncMock(return_value=_FakeStream(chunks))

    pipeline = RAGPipeline(openai_client=client)
    received = [
        c
        async for c in pipeline.chat_stream(
            "question",
            [
                {
                    "chunk_id": "c1",
                    "filename": "doc.md",
                    "content": "ctx",
                    "original_text": "ctx",
                    "text_provenance": "parser_original",
                }
            ],
            enable_compression=False,
            enable_masking=False,
        )
    ]
    assert received == ["hello world response"]
    usage = pipeline.get_last_token_usage()
    assert usage is not None and usage[0] > 0 and usage[1] > 0


@pytest.mark.asyncio
async def test_rag_pipeline_stream_split_usage_and_partial_abort_billing():
    """分片 usage 不得后覆盖前，携带初块 prompt_tokens 后中途断流仍需计费生成长度。"""
    from app.rag.pipeline import RAGPipeline

    ctx_doc = [
        {
            "chunk_id": "c1",
            "filename": "doc.md",
            "content": "ctx",
            "original_text": "ctx",
            "text_provenance": "parser_original",
        }
    ]

    # (a) 分片 usage: chunk 1 报 prompt=300, chunk 2 报 completion=50 (prompt=0), 末尾 (0, 0) 块不覆盖
    split_chunks = [
        _chunk("part1 ", SimpleNamespace(prompt_tokens=300, completion_tokens=0)),
        _chunk("part2", SimpleNamespace(prompt_tokens=0, completion_tokens=50)),
        _chunk(None, SimpleNamespace(prompt_tokens=0, completion_tokens=0)),
    ]
    split_client = MagicMock()
    split_client.with_options = MagicMock(return_value=split_client)
    split_client.chat.completions.create = AsyncMock(return_value=_FakeStream(split_chunks))

    p_split = RAGPipeline(openai_client=split_client)
    out = [
        c
        async for c in p_split.chat_stream(
            "question", ctx_doc, enable_compression=False, enable_masking=False
        )
    ]
    assert "".join(out) == "part1 part2"
    assert p_split.get_last_token_usage() == (300, 50)

    # (b) 携带 prompt=300 后产出文本并中途抛错：completion 必须走启发式兜底 (>0)
    class _BrokenStream:
        def __init__(self):
            self._idx = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            self._idx += 1
            if self._idx == 1:
                return _chunk(
                    "x" * 60,
                    SimpleNamespace(prompt_tokens=300, completion_tokens=0),
                )
            raise RuntimeError("upstream mid-stream disconnect")

    from app.rag.pipeline import LLMStreamInterruptedError

    abort_client = MagicMock()
    abort_client.with_options = MagicMock(return_value=abort_client)
    abort_client.chat.completions.create = AsyncMock(return_value=_BrokenStream())

    p_abort = RAGPipeline(openai_client=abort_client)
    yielded: list[str] = []
    with pytest.raises(LLMStreamInterruptedError):
        async for c in p_abort.chat_stream(
            "question", ctx_doc, enable_compression=False, enable_masking=False
        ):
            yielded.append(c)
    assert any("x" * 60 in item for item in yielded)
    usage = p_abort.get_last_token_usage()
    assert usage is not None
    assert usage[0] == 300
    assert usage[1] >= 40
