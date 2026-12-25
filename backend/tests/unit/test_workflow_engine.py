"""Workflow engine unit tests — node executors, conditions, transforms, routing."""

from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app.core.config import settings
from app.schemas.workflow import WorkflowConfig, WorkflowNode
from app.services.workflow_engine import (
    CodeExecuteNodeExecutor,
    ConditionNodeExecutor,
    ExecutionStatus,
    InputNodeExecutor,
    OutputNodeExecutor,
    RouterNodeExecutor,
    TransformNodeExecutor,
    TTSNodeExecutor,
    WorkflowEngine,
    WorkflowState,
    merge_dicts,
    merge_lists,
)

# ── Helpers ──────────────────────────────────────────────────────────


def _make_node(node_id: str = "n1", node_type: str = "input", data: dict = None) -> WorkflowNode:
    return WorkflowNode(id=node_id, type=node_type, data=data or {}, position={"x": 0, "y": 0})


def _make_state(**overrides) -> WorkflowState:
    base: WorkflowState = {
        "input": {"text": "hello"},
        "messages": [],
        "current_node": None,
        "node_outputs": {},
        "context": {},
        "errors": [],
        "memory": {},
        "iteration_count": 0,
        "tool_results": [],
    }
    base.update(overrides)
    return base


# ── Pure functions ───────────────────────────────────────────────────


class TestMergeFunctions:
    def test_merge_dicts_prefers_right(self):
        assert merge_dicts({"a": 1}, {"a": 2, "b": 3}) == {"a": 2, "b": 3}

    def test_merge_dicts_empty(self):
        assert merge_dicts({}, {}) == {}

    def test_merge_lists_concatenates(self):
        assert merge_lists([1, 2], [3, 4]) == [1, 2, 3, 4]

    def test_merge_lists_empty(self):
        assert merge_lists([], []) == []


class TestExecutionStatus:
    def test_values_are_strings(self):
        assert ExecutionStatus.PENDING == "pending"
        assert ExecutionStatus.RUNNING == "running"
        assert ExecutionStatus.COMPLETED == "completed"
        assert ExecutionStatus.FAILED == "failed"


# ── InputNodeExecutor ────────────────────────────────────────────────


class TestInputNodeExecutor:
    @pytest.mark.asyncio
    async def test_template_replacement(self):
        node = _make_node(data={"prompt": "请翻译：{{input}}"})
        state = _make_state(input={"text": "hello world"})
        result = await InputNodeExecutor(node).execute(state)
        assert "hello world" in result["messages"][0].content
        assert result["context"]["original_input"] == "hello world"

    @pytest.mark.asyncio
    async def test_no_template_appends_input(self):
        node = _make_node(data={"prompt": "翻译"})
        state = _make_state(input={"text": "hi"})
        result = await InputNodeExecutor(node).execute(state)
        assert "hi" in result["messages"][0].content

    @pytest.mark.asyncio
    async def test_empty_prompt_uses_input(self):
        node = _make_node(data={"prompt": ""})
        state = _make_state(input={"text": "just this"})
        result = await InputNodeExecutor(node).execute(state)
        assert result["messages"][0].content == "just this"


# ── OutputNodeExecutor ──────────────────────────────────────────────


class TestOutputNodeExecutor:
    @pytest.mark.asyncio
    async def test_prefers_final_output_from_context(self):
        node = _make_node(data={}, node_type="output")
        state = _make_state(context={"final_output": "context answer"})
        result = await OutputNodeExecutor(node).execute(state)
        assert result["node_outputs"]["n1"]["output"] == "context answer"

    @pytest.mark.asyncio
    async def test_falls_back_to_ai_message(self):
        node = _make_node(data={}, node_type="output")
        state = _make_state(messages=[AIMessage(content="ai reply")])
        result = await OutputNodeExecutor(node).execute(state)
        assert result["node_outputs"]["n1"]["output"] == "ai reply"

    @pytest.mark.asyncio
    async def test_empty_when_nothing(self):
        node = _make_node(data={}, node_type="output")
        state = _make_state(messages=[])
        result = await OutputNodeExecutor(node).execute(state)
        assert result["node_outputs"]["n1"]["output"] == ""

    @pytest.mark.asyncio
    async def test_falls_back_to_last_output_and_transformed_data(self):
        node = _make_node(data={}, node_type="output")
        final_wins = await OutputNodeExecutor(node).execute(
            _make_state(
                messages=[AIMessage(content="stale ai")],
                context={"final_output": "explicit final", "last_output": "fresh transform"},
            )
        )
        assert final_wins["node_outputs"]["n1"]["output"] == "explicit final"

        last_out = await OutputNodeExecutor(node).execute(
            _make_state(
                messages=[AIMessage(content="stale ai")],
                context={"last_output": "fresh transform", "transformed_data": "older"},
            )
        )
        assert last_out["node_outputs"]["n1"]["output"] == "fresh transform"

        for falsy_val, expected in (("", ""), (0, "0"), (None, "")):
            falsy_out = await OutputNodeExecutor(node).execute(
                _make_state(
                    messages=[AIMessage(content="stale ai")],
                    context={"last_output": falsy_val},
                )
            )
            assert falsy_out["node_outputs"]["n1"]["output"] == expected

        tuple_out = await OutputNodeExecutor(node).execute(
            _make_state(context={"last_output": (1, 2)})
        )
        assert tuple_out["node_outputs"]["n1"]["output"] == "[1, 2]"

        transformed = await OutputNodeExecutor(node).execute(
            _make_state(
                messages=[AIMessage(content="stale ai")],
                context={"transformed_data": {"k": "中文"}},
            )
        )
        assert transformed["node_outputs"]["n1"]["output"] == '{"k": "中文"}'

    @pytest.mark.asyncio
    async def test_llm_node_sets_last_output_in_context(self, monkeypatch):
        from app.services.workflow_engine import LLMNodeExecutor

        class _FakeLLM:
            async def ainvoke(self, _messages):
                return AIMessage(content="llm answer")

        monkeypatch.setattr(LLMNodeExecutor, "get_llm", lambda _self, _m: _FakeLLM())
        node = _make_node(node_type="llm_deepseek", data={"systemPrompt": "hi"})
        res = await LLMNodeExecutor(node).execute(_make_state(context={"last_output": "stale"}))
        assert res["context"]["last_response"] == "llm answer"
        assert res["context"]["last_output"] == "llm answer"


# ── ConditionNodeExecutor ────────────────────────────────────────────


class TestConditionNodeExecutor:
    @pytest.mark.asyncio
    async def test_translate_keyword(self):
        node = _make_node(data={"condition": "translate"})
        state = _make_state(input={"text": "请翻译这段话"})
        result = await ConditionNodeExecutor(node).execute(state)
        assert result["context"]["condition_result"] == "translate"

    @pytest.mark.asyncio
    async def test_summarize_keyword(self):
        node = _make_node(data={"condition": "summarize"})
        state = _make_state(input={"text": "帮我总结一下"})
        result = await ConditionNodeExecutor(node).execute(state)
        assert result["context"]["condition_result"] == "summarize"

    @pytest.mark.asyncio
    async def test_code_keyword(self):
        node = _make_node(data={"condition": "code"})
        state = _make_state(input={"text": "写一段代码"})
        result = await ConditionNodeExecutor(node).execute(state)
        assert result["context"]["condition_result"] == "code"

    @pytest.mark.asyncio
    async def test_default_when_no_match(self):
        node = _make_node(data={"condition": ""})
        state = _make_state(input={"text": "随便聊聊"})
        result = await ConditionNodeExecutor(node).execute(state)
        assert result["context"]["condition_result"] == "default"

    @pytest.mark.asyncio
    async def test_english_keywords(self):
        node = _make_node(data={"condition": "auto"})
        state = _make_state(input={"text": "please translate this"})
        result = await ConditionNodeExecutor(node).execute(state)
        assert result["context"]["condition_result"] == "translate"

    @pytest.mark.asyncio
    async def test_auto_condition_routes_translate_and_summarize(self):
        """批次六十九评审：新建条件节点用 auto，必须按关键词路由而非短路 default。"""
        cases = [("请翻译这段话", "translate"), ("帮我总结一下", "summarize")]
        for text, expected in cases:
            node = _make_node(data={"condition": "auto"})
            state = _make_state(input={"text": text})
            result = await ConditionNodeExecutor(node).execute(state)
            assert result["context"]["condition_result"] == expected

    @pytest.mark.asyncio
    async def test_uses_last_message_content(self):
        node = _make_node(data={"condition": "auto"})
        state = _make_state(input={"text": ""}, messages=[HumanMessage(content="请分析这个数据")])
        result = await ConditionNodeExecutor(node).execute(state)
        assert result["context"]["condition_result"] == "analyze"

    @pytest.mark.asyncio
    async def test_boolean_expression_true_and_false(self):
        """Phase 1C 变异点：恢复旧关键词匹配则无法求值布尔表达式并返回 true/false。"""
        node = _make_node(data={"condition": "len(text) > 5 and '合同' in text"})
        true_result = await ConditionNodeExecutor(node).execute(
            _make_state(input={"text": "请审查这份合同金额"})
        )
        false_result = await ConditionNodeExecutor(node).execute(
            _make_state(input={"text": "你好"})
        )
        assert true_result["context"]["condition_result"] == "true"
        assert false_result["context"]["condition_result"] == "false"

    @pytest.mark.asyncio
    async def test_expression_context_node_outputs_get_contains(self):
        state = _make_state(
            input={"text": "需要加急处理"},
            context={"score": 0.9, "tier": "vip"},
            node_outputs={"n1": {"count": 3}},
        )
        cases = [
            ("context.score >= 0.8", "true"),
            ("get(context, 'missing', 0) < 1", "true"),
            ("context.get('tier', 'low') == 'vip'", "true"),
            ("node_outputs['n1']['count'] > 0", "true"),
            ("contains(text, '加急')", "true"),
        ]
        for expr, expected in cases:
            node = _make_node(data={"condition": expr})
            result = await ConditionNodeExecutor(node).execute(state)
            assert result["context"]["condition_result"] == expected, expr

    @pytest.mark.asyncio
    async def test_expression_ternary_branch_label(self):
        node = _make_node(data={"condition": "'high' if context.score >= 0.8 else 'low'"})
        high = await ConditionNodeExecutor(node).execute(_make_state(context={"score": 0.95}))
        low = await ConditionNodeExecutor(node).execute(_make_state(context={"score": 0.2}))
        assert high["context"]["condition_result"] == "high"
        assert low["context"]["condition_result"] == "low"

    @pytest.mark.asyncio
    async def test_structured_branches_and_default_branch(self):
        node = _make_node(
            data={
                "branches": [
                    {"label": "urgent", "expression": "contains(text, '加急')"},
                    {"label": "normal", "expression": "len(text) > 0"},
                ],
                "defaultBranch": "fallback",
            }
        )
        urgent = await ConditionNodeExecutor(node).execute(_make_state(input={"text": "加急处理"}))
        normal = await ConditionNodeExecutor(node).execute(_make_state(input={"text": "普通请求"}))
        fallback = await ConditionNodeExecutor(node).execute(_make_state(input={"text": ""}))
        assert urgent["context"]["condition_result"] == "urgent"
        assert normal["context"]["condition_result"] == "normal"
        assert fallback["context"]["condition_result"] == "fallback"

    @pytest.mark.asyncio
    async def test_branches_precedence_empty_branches_legacy_analyze_and_edge_cases(self):
        """I7 / M17b / M18 / M21b / M23."""
        # branches 优先于非空 condition="auto" 且能访问 input.*
        node = _make_node(
            data={
                "condition": "auto",
                "branches": [{"label": "vip", "expression": "input.tier == 'vip'"}],
                "defaultBranch": "fallback",
            }
        )
        res = await ConditionNodeExecutor(node).execute(
            _make_state(input={"text": "请翻译", "tier": "vip"})
        )
        assert res["context"]["condition_result"] == "vip"

        # branches=[] + condition="auto" 回退 defaultBranch；显式表达式仍求值
        empty_auto = _make_node(
            data={"condition": "auto", "branches": [], "defaultBranch": "fallback"}
        )
        assert (
            await ConditionNodeExecutor(empty_auto).execute(_make_state(input={"text": "请翻译"}))
        )["context"]["condition_result"] == "fallback"

        empty_expr = _make_node(
            data={"condition": "len(text) > 0", "branches": [], "defaultBranch": "fallback"}
        )
        assert (await ConditionNodeExecutor(empty_expr).execute(_make_state(input={"text": "hi"})))[
            "context"
        ]["condition_result"] == "true"

        # 显式 legacy analyze 关键词 + 空/None condition 尊重 defaultBranch
        analyze = _make_node(data={"condition": "analyze", "defaultBranch": "fallback"})
        assert (
            await ConditionNodeExecutor(analyze).execute(_make_state(input={"text": "请分析"}))
        )["context"]["condition_result"] == "analyze"
        assert (await ConditionNodeExecutor(analyze).execute(_make_state(input={"text": "无关"})))[
            "context"
        ]["condition_result"] == "fallback"

        for empty_cond in (None, ""):
            c_node = _make_node(data={"condition": empty_cond, "defaultBranch": "fb"})
            assert (await ConditionNodeExecutor(c_node).execute(_make_state()))["context"][
                "condition_result"
            ] == "fb"

        # 非布尔 truthiness 与空白字符串回退 defaultBranch
        truthy_node = _make_node(data={"condition": "len(text)"})
        assert (await ConditionNodeExecutor(truthy_node).execute(_make_state(input={"text": ""})))[
            "context"
        ]["condition_result"] == "false"
        assert (
            await ConditionNodeExecutor(truthy_node).execute(_make_state(input={"text": "hi"}))
        )["context"]["condition_result"] == "true"

        blank_str = _make_node(data={"condition": "'   '", "defaultBranch": "fallback"})
        assert (await ConditionNodeExecutor(blank_str).execute(_make_state()))["context"][
            "condition_result"
        ] == "fallback"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("data", "pattern"),
        [
            ({"branches": "not-a-list"}, "数组"),
            ({"branches": ["not-a-dict"]}, "对象"),
            ({"branches": [{"label": " ", "expression": "True"}]}, "非空 label"),
            ({"branches": [{"label": "x", "expression": "open('/')"}]}, "Function call"),
            ({"defaultBranch": 123, "condition": ""}, "defaultBranch"),
        ],
    )
    async def test_invalid_branches_and_default_branch_fail_closed(self, data, pattern):
        with pytest.raises(ValueError, match=pattern):
            await ConditionNodeExecutor(_make_node(data=data)).execute(_make_state())

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("bad_condition", "expected_pattern"),
        [
            ('"".__class__', "Private attribute"),
            ('"".upper', "only allowed on mappings"),
            ("context.__dict__", "Private attribute"),
            ("context._secret", "Private attribute"),
            ("context['_secret']", "Private key"),
            ("get(context, '_secret')", "Private key"),
            ("context.get('_secret')", "Private key"),
            ("'_secret' in context", "Private key"),
            ("'_secret' not in context", "Private key"),
            ("contains(context, '_secret')", "Private key"),
            ("{'_secret': 1}", "Private key"),
            ("{**context}", "Dict unpacking"),
            ("__import__('os')", "Function call"),
            ("open('/etc/passwd')", "Function call"),
            ("(lambda x: x)(1)", "Unsupported expression syntax"),
            ("[x for x in [1]]", "Unsupported expression syntax"),
            ("{1, 2}", "Unsupported expression syntax"),
            ("{(1, 2): 'a'}", "Dict keys must be strings"),
            ('"%(_secret)s" % context', "numeric operands"),
            ('"%9999999999s" % "a"', "numeric operands"),
            ("True + 1", "numeric operands"),
            ("True % 2", "numeric operands"),
            ("abs(True)", "numeric value"),
            ("round(True)", "numeric value"),
            ("round(10**100, -101)", "ndigits"),
            ("round(1.5, 101)", "ndigits"),
            ("1 ** 129", "Exponent exceeds"),
            ("10000000000 ** 40", "Power result exceeds"),
            ("(-1) ** 0.5", "Complex exponentiation"),
            ("float('inf') > 0", "Non-finite"),
            ("float('nan') == 0", "Non-finite"),
            ("int('0' * 400 + '1') == 1", "Integer exceeds"),
            ("int('9' * 310) > 0", "Integer exceeds"),
            ("((16 ** 128) * (16 ** 128)) > 0", "Integer exceeds"),
            ("1 << 1000", "Shift count exceeds"),
            ("1 >> 65", "Shift count exceeds"),
            ("(256 ** 125) << 64", "Shift result exceeds"),
            ("context | {'a': 1}", "Bitwise operator"),
            ("'abcd'[True:3]", "Slice bounds must be integers"),
            ("'abcd'[::0]", "Slice step"),
            ("'a' * 50000", "maximum length"),
            ("50000 * 'a'", "maximum length"),
            ("len([''] * 6000) > 0", "Repeated sequence exceeds maximum length"),
            ("len([[[''] * 100] * 100]) > 0", "Repeated sequence exceeds maximum length"),
            (
                "len(([''] * 4000) + ([''] * 4000) + ([''] * 4000)) > 0",
                "Concatenation result exceeds maximum length",
            ),
            ("len([{'a': 'x' * 500}] * 30) > 0", "Repeated sequence exceeds maximum length"),
            ("len([['a' * 100] * 50] * 20) > 0", "Repeated sequence exceeds maximum length"),
            ("len(['a' * 6000] + ['b' * 6000]) > 0", "Concatenation result exceeds maximum length"),
            ("[['a' * 1000] * 100] * 100", "maximum length"),
            ("len(str([10**100] * 200)) > 0", r"str\(\) result exceeds maximum length"),
            ("('a' * 6000) + ('b' * 6000)", "maximum length"),
            ("join(',', ['a' * 6000, 'b' * 6000])", "maximum length"),
            ("join('', context.huge_empty)", r"join\(\) items exceed maximum length"),
            ("len(split('a' * 10000, 'a')) > 0", r"split\(\) result exceeds maximum length"),
            ("split(context.long_str, 'a')", r"split\(\) input exceeds maximum length"),
            ("split('a,b', ',', 10001)", r"split\(\) maxsplit exceeds maximum length"),
            ("'" + "a" * 1024 + "'", "max length"),
            ("str(" * 18 + "'a'" + ")" * 18, "max AST depth"),
            ("[" + ",".join(["1"] * 129) + "]", "max AST nodes"),
            ("min(1, 2, key=str)", "Keyword arguments"),
            ("context.get(key='pub')", "Keyword arguments"),
            ("context.get()", "Mapping\\.get"),
            ("context.get('a', 'b', 'c')", "Mapping\\.get"),
            ("[1].get(0)", "only allowed on mappings"),
            ("context.pop('pub')", "whitelisted"),
            ("1 +", "Invalid expression syntax"),
            (123, "字符串"),
        ],
    )
    async def test_unsafe_or_invalid_condition_fails_closed(self, bad_condition, expected_pattern):
        node = _make_node(data={"condition": bad_condition})
        state = _make_state(
            context={
                "x": 1,
                "pub": "ok",
                "_secret": "TOP_SECRET",
                "long_str": "a" * 10_001,
                "huge_empty": [""] * 10_001,
            }
        )
        with pytest.raises(ValueError, match=expected_pattern):
            await ConditionNodeExecutor(node).execute(state)

    @pytest.mark.asyncio
    async def test_private_keys_stripped_from_keys_values_str_and_return_value(self):
        """I1 / I-R2-2 / I-R2-3：嵌套剥离、真值/等值隔离、非字符串键拒绝及 round 正常路径。"""
        from app.core.workflow_expr import safe_eval_expr

        env = {
            "context": {
                "_secret": "TOP_SECRET",
                "pub": "ok",
                "nested": {"_inner": "X", "v": 1},
                "items": [{"_tok": "T", "id": 1}],
            },
            "only_priv": {"_secret": "TOP_SECRET"},
            "same_pub_a": {"pub": 1, "_secret": "A"},
            "same_pub_b": {"pub": 1, "_secret": "B"},
        }
        assert safe_eval_expr("round(1.56, 1)", env) == 1.6
        assert safe_eval_expr("keys(context)", env) == ["pub", "nested", "items"]
        assert "TOP_SECRET" not in safe_eval_expr("str(context)", env)
        assert "X" not in safe_eval_expr("str(context.nested)", env)
        assert safe_eval_expr("context", env) == {
            "pub": "ok",
            "nested": {"v": 1},
            "items": [{"id": 1}],
        }
        assert safe_eval_expr("len(context)", env) == 3
        assert safe_eval_expr("values(only_priv)", env) == []

        # I-R2-2：私有键不得影响 bool / not / IfExp / or / ==
        assert safe_eval_expr("bool(only_priv)", env) is False
        assert safe_eval_expr("not only_priv", env) is True
        assert safe_eval_expr("1 if only_priv else 0", env) == 0
        assert safe_eval_expr("only_priv or 'fallback'", env) == "fallback"
        assert safe_eval_expr("only_priv == {}", env) is True
        assert safe_eval_expr("same_pub_a == {'pub': 1}", env) is True
        assert safe_eval_expr("same_pub_a == same_pub_b", env) is True
        assert safe_eval_expr("context.nested == {'v': 1}", env) is True
        assert safe_eval_expr("context.items == [{'id': 1}]", env) is True
        # I-R3-1：序列成员判断与 contains() 也必须忽略私有键
        assert safe_eval_expr("{'id': 1} in context.items", env) is True
        assert safe_eval_expr("{'id': 1} not in context.items", env) is False
        assert safe_eval_expr("contains(context.items, {'id': 1})", env) is True
        # FYI-R3-1：is / is not 比较底层对象而非临时视图
        assert safe_eval_expr("context is context", env) is True

        # I-R2-3：env 中的非字符串 dict 键必须被拒绝
        with pytest.raises(ValueError, match="Dict keys must be strings"):
            safe_eval_expr("bad_map", {"bad_map": {(1, 2): "a"}})


# ── TTSNodeExecutor ──────────────────────────────────────────────────


class TestTTSNodeExecutor:
    @pytest.mark.asyncio
    async def test_not_supported_without_fake_url(self):
        """TTS 未实现：必须显式 not_supported，不得返回任何假 URL。

        修前此处断言 `/api/v1/tts/generate` 出现在 audio_url 里——为一个不存在的
        端点（死链）背书（第二轮 §7.2②）。诚实化后：error=="not_supported" 且
        输出中不含该 URL。
        """
        node = _make_node(data={}, node_type="tool_tts")
        state = _make_state(messages=[AIMessage(content="这是要朗读的文本")])
        result = await TTSNodeExecutor(node).execute(state)
        output = result["node_outputs"]["n1"]
        assert output.get("error") == "not_supported"
        assert not output.get("audio_url")
        assert "tts/generate" not in str(result)

    @pytest.mark.asyncio
    async def test_registry_keeps_tool_tts(self):
        """节点注册表保留 tool_tts（存量工作流不炸，只是如实标注未支持）。"""
        node = _make_node(data={}, node_type="tool_tts")
        engine = WorkflowEngine(WorkflowConfig(nodes=[], edges=[]))
        executor = engine.get_executor(node)
        assert isinstance(executor, TTSNodeExecutor)

    @pytest.mark.asyncio
    async def test_uses_context_final_output(self):
        node = _make_node(data={}, node_type="tool_tts")
        state = _make_state(messages=[], context={"final_output": "来自上下文的文本"})
        result = await TTSNodeExecutor(node).execute(state)
        assert "来自上下文" in result["node_outputs"]["n1"]["text"]


# ── TransformNodeExecutor ────────────────────────────────────────────


class TestTransformNodeExecutor:
    @pytest.mark.asyncio
    async def test_json_extract(self):
        node = _make_node(
            data={
                "transformType": "json_extract",
                "jsonPath": "$.name",
                "inputSource": "last",
            }
        )
        state = _make_state(context={"last_response": '{"name": "Alice", "age": 30}'})
        result = await TransformNodeExecutor(node).execute(state)
        assert result["context"]["transformed_data"] == "Alice"

    @pytest.mark.asyncio
    async def test_json_extract_nested(self):
        node = _make_node(
            data={
                "transformType": "json_extract",
                "jsonPath": "$.user.city",
                "inputSource": "last",
            }
        )
        state = _make_state(context={"last_response": '{"user": {"city": "Beijing"}}'})
        result = await TransformNodeExecutor(node).execute(state)
        assert result["context"]["transformed_data"] == "Beijing"

    @pytest.mark.asyncio
    async def test_text_slice(self):
        node = _make_node(
            data={
                "transformType": "text_slice",
                "startIndex": 0,
                "endIndex": 5,
                "inputSource": "last",
            }
        )
        state = _make_state(context={"last_response": "Hello World"})
        result = await TransformNodeExecutor(node).execute(state)
        assert result["context"]["transformed_data"] == "Hello"

    @pytest.mark.asyncio
    async def test_regex_extract(self):
        node = _make_node(
            data={
                "transformType": "regex_extract",
                "pattern": r"\d+",
                "inputSource": "last",
            }
        )
        state = _make_state(context={"last_response": "Order 12345 confirmed"})
        result = await TransformNodeExecutor(node).execute(state)
        assert result["context"]["transformed_data"] == "12345"

    @pytest.mark.asyncio
    async def test_json_extract_invalid_json(self):
        node = _make_node(
            data={
                "transformType": "json_extract",
                "jsonPath": "$.key",
                "inputSource": "last",
            }
        )
        state = _make_state(context={"last_response": "not json"})
        result = await TransformNodeExecutor(node).execute(state)
        assert "error" in result["context"]["transformed_data"]

    @pytest.mark.asyncio
    async def test_explicit_input_source_runs_all_transform_modes(self):
        """Phase 1C 变异点：inputSource != 'last' 直接返回原始 dict 则全部失败。"""
        base_state = _make_state(
            input={"text": "hello"},
            node_outputs={"node_1": {"items": [{"name": "doc-a"}]}},
        )
        json_node = _make_node(
            data={
                "transformType": "json_extract",
                "jsonPath": "$.items[0].name",
                "inputSource": "node_1",
            }
        )
        assert (await TransformNodeExecutor(json_node).execute(base_state))["context"][
            "transformed_data"
        ] == "doc-a"

        text_state = _make_state(node_outputs={"node_1": {"result": "abcdef"}})
        slice_node = _make_node(
            data={
                "transformType": "text_slice",
                "inputSource": "node_1",
                "startIndex": 1,
                "endIndex": 4,
            }
        )
        assert (await TransformNodeExecutor(slice_node).execute(text_state))["context"][
            "transformed_data"
        ] == "bcd"

        regex_state = _make_state(node_outputs={"node_1": {"content": "Order 987"}})
        regex_node = _make_node(
            data={
                "transformType": "regex_extract",
                "inputSource": "node_1",
                "pattern": r"\d+",
            }
        )
        assert (await TransformNodeExecutor(regex_node).execute(regex_state))["context"][
            "transformed_data"
        ] == "987"

        tpl_state = _make_state(
            input={"text": "hello"},
            node_outputs={"node_1": {"name": "doc-a"}},
        )
        tpl_node = _make_node(
            data={
                "transformType": "template",
                "inputSource": "node_1",
                "template": "item={{source.name}}, user={{input.text}}",
            }
        )
        assert (await TransformNodeExecutor(tpl_node).execute(tpl_state))["context"][
            "transformed_data"
        ] == "item=doc-a, user=hello"

        expr_state = _make_state(node_outputs={"node_1": {"result": "  abc  "}})
        expr_node = _make_node(
            data={
                "transformType": "expression",
                "inputSource": "node_1",
                "expression": "upper(strip(source.result))",
            }
        )
        assert (await TransformNodeExecutor(expr_node).execute(expr_state))["context"][
            "transformed_data"
        ] == "ABC"

    @pytest.mark.asyncio
    async def test_json_extract_bracket_missing_key_and_input_fallback(self):
        bracket_node = _make_node(
            data={
                "transformType": "json_extract",
                "jsonPath": "$.items[0].name",
                "inputSource": "last",
            }
        )
        state = _make_state(context={"last_response": '{"items": [{"name": "first"}]}'})
        assert (await TransformNodeExecutor(bracket_node).execute(state))["context"][
            "transformed_data"
        ] == "first"

        missing_node = _make_node(
            data={
                "transformType": "json_extract",
                "jsonPath": "$.items[0].missing",
                "inputSource": "last",
            }
        )
        assert (await TransformNodeExecutor(missing_node).execute(state))["context"][
            "transformed_data"
        ] is None

        missing_nested = _make_node(
            data={
                "transformType": "json_extract",
                "jsonPath": "$.user.nonexistent",
                "inputSource": "last",
            }
        )
        assert (
            await TransformNodeExecutor(missing_nested).execute(
                _make_state(context={"last_response": '{"user": {"city": "BJ"}}'})
            )
        )["context"]["transformed_data"] is None

        fallback_node = _make_node(
            data={
                "transformType": "json_extract",
                "jsonPath": "$.k",
                "inputSource": "last",
            }
        )
        fallback_state = _make_state(input={"text": '{"k": "from-input"}'}, context={})
        assert (await TransformNodeExecutor(fallback_node).execute(fallback_state))["context"][
            "transformed_data"
        ] == "from-input"

    @pytest.mark.asyncio
    async def test_text_slice_coercion_none_end_and_invalid_raises(self):
        node = _make_node(
            data={
                "transformType": "text_slice",
                "inputSource": "last",
                "startIndex": "2",
                "endIndex": None,
            }
        )
        result = await TransformNodeExecutor(node).execute(
            _make_state(context={"last_response": "abcdef"})
        )
        assert result["context"]["transformed_data"] == "cdef"

        blank_start = _make_node(
            data={
                "transformType": "text_slice",
                "inputSource": "last",
                "startIndex": "",
                "endIndex": "4",
            }
        )
        assert (
            await TransformNodeExecutor(blank_start).execute(
                _make_state(context={"last_response": "abcdef"})
            )
        )["context"]["transformed_data"] == "abcd"

        for bad_kwargs in (
            {"startIndex": "bad", "endIndex": 3},
            {"startIndex": True, "endIndex": 3},
            {"startIndex": 0, "endIndex": False},
            {"startIndex": 1.9, "endIndex": 3},
            {"startIndex": float("inf"), "endIndex": 3},
            {"startIndex": 0, "endIndex": "bad"},
        ):
            bad_node = _make_node(
                data={"transformType": "text_slice", "inputSource": "last", **bad_kwargs}
            )
            with pytest.raises(ValueError, match="必须是整数"):
                await TransformNodeExecutor(bad_node).execute(
                    _make_state(context={"last_response": "abcdef"})
                )

    @pytest.mark.asyncio
    async def test_regex_extract_guards_capture_groups_and_redos_timeout(self):
        import time

        for pattern, msg in (
            ("[unclosed", "无效的正则表达式"),
            ("a" * 257, "正则表达式长度超出上限"),
            ("", "非空正则表达式"),
            (None, "非空正则表达式"),
        ):
            node = _make_node(
                data={
                    "transformType": "regex_extract",
                    "inputSource": "last",
                    "pattern": pattern,
                }
            )
            with pytest.raises(ValueError, match=msg):
                await TransformNodeExecutor(node).execute(
                    _make_state(context={"last_response": "abc123"})
                )

        # 输入长度超限
        huge_input = _make_node(
            data={"transformType": "regex_extract", "inputSource": "last", "pattern": r"\d+"}
        )
        with pytest.raises(ValueError, match="输入长度超出上限"):
            await TransformNodeExecutor(huge_input).execute(
                _make_state(context={"last_response": "a" * 100_001})
            )

        # I6：单捕获组兼容旧 re.findall；多捕获组返回完整匹配；可选未命中单组返回空串；无匹配返回空串
        cap_node = _make_node(
            data={
                "transformType": "regex_extract",
                "inputSource": "last",
                "pattern": r"Order #(\d+)",
            }
        )
        assert (
            await TransformNodeExecutor(cap_node).execute(
                _make_state(context={"last_response": "Order #12345 ok"})
            )
        )["context"]["transformed_data"] == "12345"
        assert (
            await TransformNodeExecutor(cap_node).execute(
                _make_state(context={"last_response": "no order"})
            )
        )["context"]["transformed_data"] == ""

        multi_cap = _make_node(
            data={
                "transformType": "regex_extract",
                "inputSource": "last",
                "pattern": r"(Order) #(\d+)",
            }
        )
        assert (
            await TransformNodeExecutor(multi_cap).execute(
                _make_state(context={"last_response": "Order #123"})
            )
        )["context"]["transformed_data"] == "Order #123"

        opt_cap = _make_node(
            data={
                "transformType": "regex_extract",
                "inputSource": "last",
                "pattern": r"foo(bar)?",
            }
        )
        assert (
            await TransformNodeExecutor(opt_cap).execute(
                _make_state(context={"last_response": "foo"})
            )
        )["context"]["transformed_data"] == ""

        # C4：灾难性回溯必须快速超时，不能卡死事件循环
        redos_node = _make_node(
            data={
                "transformType": "regex_extract",
                "inputSource": "last",
                "pattern": r"^(a|aa)+b$",
            }
        )
        t0 = time.monotonic()
        with pytest.raises(ValueError, match="超时"):
            await TransformNodeExecutor(redos_node).execute(
                _make_state(context={"last_response": "a" * 40 + "!"})
            )
        assert time.monotonic() - t0 < 1.0

        # C-R2-2 / C-R3-1：编译期量词/嵌套量词/注释与括号绕过 DoS 必须在 regex.compile 前毫秒级拒绝；合法 UUID 与命名组放行
        for bomb_pattern in (
            r"a{1001}",
            r"a{1000000000}",
            r"a{1000000,1000001}",
            r"(a{1000}){1000}",
            r"((((((a{10}){10}){10}){10}){10}){10}){10}",
            r"(?#[)a{1000000}",
            r"(?#[)(a{1000}){1000}",
            r"a{{1000000}",
        ):
            t_q = time.monotonic()
            bomb_node = _make_node(
                data={
                    "transformType": "regex_extract",
                    "inputSource": "last",
                    "pattern": bomb_pattern,
                }
            )
            with pytest.raises(ValueError, match="量词"):
                await TransformNodeExecutor(bomb_node).execute(
                    _make_state(context={"last_response": "a" * 10})
                )
            assert time.monotonic() - t_q < 0.5, bomb_pattern

        for verbose_pattern in (
            "(?x)#[\na{1000000}",
            "(?x)a{1 0 0 0 0 0 0}",
            "(?x)a{1000#}\n000}",
            r"\\(?x)a{1 0}",
            "a{(?x)}a{1 0 0 0 0 0 0}",
            r"a\{(?x)}a{1 0 0 0 0 0 0}",
        ):
            t_v = time.monotonic()
            verbose_node = _make_node(
                data={
                    "transformType": "regex_extract",
                    "inputSource": "last",
                    "pattern": verbose_pattern,
                }
            )
            with pytest.raises(ValueError, match="宽松空白模式"):
                await TransformNodeExecutor(verbose_node).execute(
                    _make_state(context={"last_response": "a" * 10})
                )
            assert time.monotonic() - t_v < 0.5, verbose_pattern

        named_group_node = _make_node(
            data={
                "transformType": "regex_extract",
                "inputSource": "last",
                "pattern": r"(?P<x>\d+)",
            }
        )
        assert (
            await TransformNodeExecutor(named_group_node).execute(
                _make_state(context={"last_response": "id=42"})
            )
        )["context"]["transformed_data"] == "42"

        uuid_node = _make_node(
            data={
                "transformType": "regex_extract",
                "inputSource": "last",
                "pattern": r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            }
        )
        assert (
            await TransformNodeExecutor(uuid_node).execute(
                _make_state(
                    context={"last_response": "id=123e4567-e89b-12d3-a456-426614174000 end"}
                )
            )
        )["context"]["transformed_data"] == "123e4567-e89b-12d3-a456-426614174000"

        # N-R2-2：直接调用 safe_regex_extract 传非字符串 text 抛 WorkflowExpressionError
        from app.core.workflow_expr import WorkflowExpressionError, safe_regex_extract

        with pytest.raises(WorkflowExpressionError, match="字符串"):
            safe_regex_extract(r"\d+", None)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_json_path_legacy_dot_index_unicode_quoted_and_bounds(self):
        """I3 / I-R2-1 / M14 / M15 / N4 / NIT-3."""
        payload = {
            "items": [{"name": "first"}, {"name": "last"}],
            "map": {"0": "zero"},
            "0abc": "lead-digit-key",
            "姓名": "张三",
            "a.b": "dot-val",
            "a b": "space-val",
            "a\\": "bs-val",
            "_secret": "TOP_SECRET",
            "nested": {"_inner": "X", "pub": "ok"},
        }
        cases = [
            ("$.items.0.name", "first"),
            ("$.map.0", "zero"),
            ("$.0abc", "lead-digit-key"),
            ("$.姓名", "张三"),
            ("$.items[-1].name", "last"),
            ("$.items[5].name", None),
            ("$['a.b']", "dot-val"),
            ('$["a b"]', "space-val"),
            ("$['a\\\\']", "bs-val"),
            ("$._secret", None),
            ("$.nested._inner", None),
            ("$." + "a" * 520, None),
            ("$[12345678901]", None),
            ("", None),
        ]
        for path, expected in cases:
            node = _make_node(
                data={
                    "transformType": "json_extract",
                    "inputSource": "last",
                    "jsonPath": path,
                }
            )
            res = await TransformNodeExecutor(node).execute(
                _make_state(context={"last_response": payload})
            )
            assert res["context"]["transformed_data"] == expected, path

        root_res = await TransformNodeExecutor(
            _make_node(
                data={"transformType": "json_extract", "inputSource": "last", "jsonPath": "$"}
            )
        ).execute(_make_state(context={"last_response": payload}))
        assert "_secret" not in root_res["context"]["transformed_data"]
        assert "_inner" not in root_res["context"]["transformed_data"]["nested"]

        # 未知 transformType 分支也必须剥离 _ 开头私有键
        unknown_res = await TransformNodeExecutor(
            _make_node(data={"transformType": "passthrough", "inputSource": "last"})
        ).execute(_make_state(context={"last_output": {"_secret": "S", "pub": "ok"}}))
        assert unknown_res["context"]["transformed_data"] == {"pub": "ok"}

    @pytest.mark.asyncio
    async def test_source_resolution_chaining_falsy_as_text_and_invalid_source(self):
        """I4 / M25 / M26 / M29."""
        # inputSource="input" 读取 source
        src_input = _make_node(
            data={
                "transformType": "template",
                "inputSource": "input",
                "template": "{{source.text}}",
            }
        )
        assert (await TransformNodeExecutor(src_input).execute(_make_state(input={"text": "raw"})))[
            "context"
        ]["transformed_data"] == "raw"

        # last_output 优先于陈旧 last_response；transformed_data 回退；falsy last_response 不被跳过
        slice_node = _make_node(
            data={"transformType": "text_slice", "inputSource": "last", "startIndex": 0}
        )
        assert (
            await TransformNodeExecutor(slice_node).execute(
                _make_state(context={"last_response": "STALE", "last_output": "FRESH"})
            )
        )["context"]["transformed_data"] == "FRESH"
        assert (
            await TransformNodeExecutor(slice_node).execute(
                _make_state(context={"transformed_data": "PREV"})
            )
        )["context"]["transformed_data"] == "PREV"
        assert (
            await TransformNodeExecutor(slice_node).execute(
                _make_state(input={"text": "FALLBACK"}, context={"last_response": 0})
            )
        )["context"]["transformed_data"] == "0"
        assert (
            await TransformNodeExecutor(slice_node).execute(
                _make_state(input={"text": "FALLBACK"}, context={"last_response": False})
            )
        )["context"]["transformed_data"] == "False"

        # 空/None inputSource 规范化为 last；非字符串报错
        blank_src = _make_node(
            data={
                "transformType": "text_slice",
                "inputSource": "  ",
                "startIndex": 0,
                "endIndex": 2,
            }
        )
        assert (
            await TransformNodeExecutor(blank_src).execute(
                _make_state(context={"last_response": "abcdef"})
            )
        )["context"]["transformed_data"] == "ab"
        bad_src = _make_node(data={"transformType": "text_slice", "inputSource": ["x"]})
        with pytest.raises(ValueError, match="inputSource"):
            await TransformNodeExecutor(bad_src).execute(_make_state())

        # _as_text：output/text 键、任意字典 ensure_ascii=False JSON、标量
        for source, expected in (
            ({"output": "out-val"}, "out-val"),
            ({"text": "txt-val"}, "txt-val"),
            ({"k": "中文"}, '{"k": "中文"}'),
            (12345, "12345"),
        ):
            n = _make_node(
                data={"transformType": "text_slice", "inputSource": "last", "startIndex": 0}
            )
            assert (
                await TransformNodeExecutor(n).execute(_make_state(context={"last_output": source}))
            )["context"]["transformed_data"] == expected

    @pytest.mark.asyncio
    async def test_template_rendering_missing_keys_and_guards(self):
        node = _make_node(
            data={
                "transformType": "template",
                "inputSource": "last",
                "template": "用户={{input.text}}, 分数={{context.score}}, 缺失={{context.none_key}}, 空值={{context.explicit_none}}",
            }
        )
        result = await TransformNodeExecutor(node).execute(
            _make_state(input={"text": "hello"}, context={"score": 0.9, "explicit_none": None})
        )
        assert result["context"]["transformed_data"] == "用户=hello, 分数=0.9, 缺失=, 空值="

        # I1：{{context}} 整体序列化也必须递归过滤 _ 开头私有键
        whole_ctx = _make_node(
            data={"transformType": "template", "inputSource": "last", "template": "{{context}}"}
        )
        assert (
            await TransformNodeExecutor(whole_ctx).execute(
                _make_state(
                    context={"_secret": "hidden", "pub": "ok", "nested": {"_inner": "X", "v": 1}}
                )
            )
        )["context"]["transformed_data"] == '{"pub": "ok", "nested": {"v": 1}}'

        for bad_tpl, pattern in (
            ("{{context._secret}}", "private key"),
            ("{{$}}", "Invalid template placeholder"),
            ("x" * 8193, "max length"),
            # C6 流式判定：必须在第 10 次扩展即中止，不能继续求值到后面的 {{context._secret}}
            ("{{context.big}}" * 10 + "{{context._secret}}", "maximum output length"),
        ):
            bad_node = _make_node(
                data={"transformType": "template", "inputSource": "last", "template": bad_tpl}
            )
            with pytest.raises(ValueError, match=pattern):
                await TransformNodeExecutor(bad_node).execute(
                    _make_state(context={"_secret": "hidden", "big": "a" * 7000})
                )

        # C-R3-2：render_safe_template 不得在限长前无界 deep-copy strip_private_data
        import time
        from unittest.mock import patch

        from app.core.workflow_expr import WorkflowExpressionError, render_safe_template

        t_tpl = time.monotonic()
        with (
            patch(
                "app.core.workflow_expr.strip_private_data",
                side_effect=AssertionError("strip_private_data must not be called"),
            ),
            pytest.raises(WorkflowExpressionError, match="maximum size limit"),
        ):
            render_safe_template("{{source}}", {"source": [[""] * 10000] * 5000})
        assert time.monotonic() - t_tpl < 1.0

    @pytest.mark.asyncio
    async def test_expression_transform_and_security(self):
        math_node = _make_node(
            data={
                "transformType": "expression",
                "inputSource": "last",
                "expression": "context.price * 2",
            }
        )
        assert (await TransformNodeExecutor(math_node).execute(_make_state(context={"price": 21})))[
            "context"
        ]["transformed_data"] == 42

        bad_node = _make_node(
            data={
                "transformType": "expression",
                "inputSource": "last",
                "expression": '"".__class__',
            }
        )
        with pytest.raises(ValueError, match="Private attribute"):
            await TransformNodeExecutor(bad_node).execute(_make_state())


# ── RouterNodeExecutor ──────────────────────────────────────────────


class TestRouterNodeExecutor:
    @pytest.mark.asyncio
    async def test_matches_first_route(self):
        node = _make_node(
            data={
                "routes": [
                    {"keywords": ["翻译", "translate"], "target": "translate_node"},
                    {"keywords": ["总结"], "target": "summary_node"},
                ]
            }
        )
        state = _make_state(input={"text": "帮我翻译一下"})
        result = await RouterNodeExecutor(node).execute(state)
        assert result["node_outputs"]["n1"]["matched_route"] == "translate_node"

    @pytest.mark.asyncio
    async def test_matches_second_route(self):
        node = _make_node(
            data={
                "routes": [
                    {"keywords": ["翻译"], "target": "translate_node"},
                    {"keywords": ["总结", "摘要"], "target": "summary_node"},
                ]
            }
        )
        state = _make_state(input={"text": "帮我摘要"})
        result = await RouterNodeExecutor(node).execute(state)
        assert result["node_outputs"]["n1"]["matched_route"] == "summary_node"

    @pytest.mark.asyncio
    async def test_default_when_no_match(self):
        node = _make_node(data={"routes": [{"keywords": ["翻译"], "target": "t"}]})
        state = _make_state(input={"text": "今天天气怎么样"})
        result = await RouterNodeExecutor(node).execute(state)
        assert result["node_outputs"]["n1"]["matched_route"] == "default"

    @pytest.mark.asyncio
    async def test_empty_routes(self):
        node = _make_node(data={"routes": []})
        state = _make_state(input={"text": "anything"})
        result = await RouterNodeExecutor(node).execute(state)
        assert result["node_outputs"]["n1"]["matched_route"] == "default"


# ── CodeExecuteNodeExecutor ──────────────────────────────────────────


class TestCodeExecuteNodeExecutor:
    @pytest.mark.asyncio
    async def test_code_node_disabled_by_default(self):
        node = _make_node(data={"code": "result = 2 + 3", "language": "python"})
        state = _make_state()
        with pytest.raises(ValueError, match="代码执行节点未启用"):
            await CodeExecuteNodeExecutor(node).execute(state)

    @pytest.mark.asyncio
    async def test_code_node_requires_docker(self, monkeypatch):
        monkeypatch.setattr(settings, "ENABLE_WORKFLOW_CODE_NODES", True)
        monkeypatch.setattr("app.services.workflow_engine._docker_available", lambda: False)
        node = _make_node(data={"code": "result = 2 + 3", "language": "python"})
        state = _make_state()
        with pytest.raises(ValueError, match="需要 Docker 沙箱"):
            await CodeExecuteNodeExecutor(node).execute(state)

    @pytest.mark.asyncio
    async def test_simple_code_runs_in_docker(self, monkeypatch):
        monkeypatch.setattr(settings, "ENABLE_WORKFLOW_CODE_NODES", True)
        monkeypatch.setattr(settings, "SANDBOX_MODE", "auto")
        monkeypatch.setattr("app.services.workflow_engine._docker_available", lambda: True)

        async def fake_run_in_docker(code, **_kwargs):
            return "5"

        monkeypatch.setattr("app.services.workflow_engine.run_in_docker", fake_run_in_docker)
        node = _make_node(data={"code": "result = 2 + 3", "language": "python"})
        state = _make_state()
        result = await CodeExecuteNodeExecutor(node).execute(state)
        assert result["node_outputs"]["n1"]["result"] == "5"
        assert result["node_outputs"]["n1"]["sandbox"] == "docker"

    @pytest.mark.asyncio
    async def test_empty_code_raises(self):
        node = _make_node(data={"code": "", "language": "python"})
        state = _make_state()
        with pytest.raises(ValueError, match="需要提供代码"):
            await CodeExecuteNodeExecutor(node).execute(state)

    @pytest.mark.asyncio
    async def test_non_python_raises(self):
        node = _make_node(data={"code": "print(1)", "language": "javascript"})
        state = _make_state()
        with pytest.raises(ValueError, match="仅支持 python"):
            await CodeExecuteNodeExecutor(node).execute(state)

    @pytest.mark.asyncio
    async def test_import_blocked(self):
        node = _make_node(data={"code": "import os\nresult = 1", "language": "python"})
        state = _make_state()
        with pytest.raises(ValueError, match="不允许 import"):
            await CodeExecuteNodeExecutor(node).execute(state)

    @pytest.mark.asyncio
    async def test_exec_blocked(self):
        node = _make_node(data={"code": "exec('result = 1')", "language": "python"})
        state = _make_state()
        with pytest.raises(ValueError, match="不允许调用 exec"):
            await CodeExecuteNodeExecutor(node).execute(state)

    @pytest.mark.asyncio
    async def test_syntax_error(self):
        node = _make_node(data={"code": "def (", "language": "python"})
        state = _make_state()
        with pytest.raises(ValueError, match="语法错误"):
            await CodeExecuteNodeExecutor(node).execute(state)

    @pytest.mark.asyncio
    async def test_access_to_state_context_in_docker(self, monkeypatch):
        monkeypatch.setattr(settings, "ENABLE_WORKFLOW_CODE_NODES", True)
        monkeypatch.setattr(settings, "SANDBOX_MODE", "auto")
        monkeypatch.setattr("app.services.workflow_engine._docker_available", lambda: True)

        async def fake_run_in_docker(code, **_kwargs):
            return "15"

        monkeypatch.setattr("app.services.workflow_engine.run_in_docker", fake_run_in_docker)
        node = _make_node(
            data={
                "code": "result = context.get('x', 0) + 10",
                "language": "python",
            }
        )
        state = _make_state(context={"x": 5})
        result = await CodeExecuteNodeExecutor(node).execute(state)
        assert result["node_outputs"]["n1"]["result"] == "15"


# ── NodeExecutor retry ──────────────────────────────────────────────


class TestNodeExecutorRetry:
    @pytest.mark.asyncio
    async def test_succeeds_on_first_try(self):
        node = _make_node()
        executor = InputNodeExecutor(node)
        state = _make_state(input={"text": "hi"})
        result = await executor.execute_with_retry(state)
        assert "messages" in result

    @pytest.mark.asyncio
    async def test_raises_not_implemented_for_base_class(self):
        node = _make_node()
        from app.services.workflow_engine import NodeExecutor

        with pytest.raises(NotImplementedError):
            await NodeExecutor(node).execute(_make_state())


# ── WorkflowEngine ───────────────────────────────────────────────────


class TestWorkflowEngine:
    def test_get_executor_known_types(self):
        config = WorkflowConfig(
            nodes=[
                _make_node("n1", "input"),
                _make_node("n2", "output"),
                _make_node("n3", "condition"),
                _make_node("n4", "tool_tts"),
                _make_node("n5", "code"),
                _make_node("n6", "transform"),
                _make_node("n7", "router"),
            ],
            edges=[],
        )
        engine = WorkflowEngine(config)
        for node in config.nodes:
            executor = engine.get_executor(node)
            assert executor is not None

    def test_get_executor_unknown_type_raises(self):
        config = WorkflowConfig(
            nodes=[
                _make_node("n1", "nonexistent"),
            ],
            edges=[],
        )
        engine = WorkflowEngine(config)
        with pytest.raises(ValueError, match="Unknown node type"):
            engine.get_executor(config.nodes[0])

    @pytest.mark.asyncio
    async def test_emit_event_with_callback(self):
        config = WorkflowConfig(nodes=[], edges=[])
        engine = WorkflowEngine(config)
        callback = AsyncMock()
        engine.set_event_callback(callback)
        await engine.emit_event("test", {"key": "value"})
        callback.assert_called_once_with("test", {"key": "value"})

    @pytest.mark.asyncio
    async def test_emit_event_without_callback(self):
        config = WorkflowConfig(nodes=[], edges=[])
        engine = WorkflowEngine(config)
        # Should not raise
        await engine.emit_event("test", {})
