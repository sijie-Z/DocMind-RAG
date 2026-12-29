"""Planner — generates structured execution plans from user queries.

The Planner makes a dedicated LLM call to break down a user request into
a plan DAG (goal + steps + dependencies + tool hints). Planning reasoning
is streamed as `thinking` events so the frontend can render it in real time.

Plan format (JSON, extracted from LLM response):
{
    "goal": "分析最近10份财报，找出共同风险点",
    "steps": [
        {
            "id": "s1",
            "description": "列出所有文档",
            "dependencies": [],
            "tool_hint": "list_documents"
        },
        ...
    ]
}
"""

import asyncio
import copy
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from openai import AsyncOpenAI

from app.agent import untrusted_content as untrusted
from app.agent.config import AgentConfig
from app.agent.events import AgentEvent
from app.agent.registry import canonical_tool_name, tool_registry
from app.agent.usage import record_llm_call_error, record_llm_usage
from app.core.llm_failfast import create_chat_completion, get_last_llm_attribution
from app.core.llm_failures import (
    USER_LLM_REQUEST_FAILED_MESSAGE,
    UserLLMRequestError,
    is_provider_call_error,
    is_user_llm_client,
)
from app.core.prometheus import AGENT_PLANNING_LATENCY, AGENT_PLANNING_TOTAL

logger = logging.getLogger(__name__)

PLANNING_SYSTEM_PROMPT = (
    """你是一个任务规划专家。你的职责是将用户的复杂请求拆解为可执行的步骤。

## 语义感知规划原则（必须遵守）
1. 每步骤的工具选择必须匹配工具的**能力类型**:
   - read_only → 适合查询、检索、只读操作
   - mutating  → 修改数据的操作，需标记 risk_level="medium" 以上
   - long_running → 长时间任务，自动标记 risk_level="medium"

2. 并行执行规则（parallel_group）:
   - **read_only 且无依赖的步骤分配相同 parallel_group** → 同时执行
   - mutating 步骤单独分配 parallel_group → 不能与其它步骤并行
   - 数据依赖的步骤必须声明 dependencies，不能并行

3. 重试策略（retry_strategy）:
   - retry_safe=True → "auto_retry"（自动重试）
   - retry_safe=False 或 mutating 操作 → "ask_user"（询问用户后重试）

4. 风险等级（risk_level）:
   - 只读查询 → "low"
   - 涉及数据修改 → "medium" 或 "high"
   - 涉及删除/覆盖 → "high"

5. 总步骤数不得超过本次规划给定的步骤上限
6. 如果请求简单（无需多步），只生成 1-2 个步骤

## 输出格式
请严格按照以下 JSON 格式输出（不要包含其他文字）：
```json
{{
    "goal": "用户目标的一句话概括",
    "reasoning": "你的规划思路（2-3句话）",
    "steps": [
        {{
            "id": "s1",
            "description": "清晰的步骤描述",
            "dependencies": [],
            "tool_hint": "tool_name 或 null",
            "parallel_group": 1,
            "risk_level": "low",
            "retry_strategy": "auto_retry",
            "fallback_tool": null
        }}
    ]
}}
```
"""
    + untrusted.INSTRUCTION_HIERARCHY
    + "\n\n"
    + untrusted.UNTRUSTED_POLICY
    + """

## 本次可用工具与预算
总步骤数不超过 {max_steps} 个
{tools_description}
"""
)


@dataclass
class PlanStep:
    """A single step in an execution plan.

    v1 semantic-aware fields:
        parallel_group    — steps with the same group number can run in parallel
        risk_level        — "low" | "medium" | "high" (guides auto-execution)
        retry_strategy    — "auto_retry" | "ask_user" | "skip" (failure behaviour)
        fallback_tool     — alternative tool if the primary tool_hint fails
    """

    id: str
    description: str
    dependencies: list[str] = field(default_factory=list)
    tool_hint: str | None = None
    status: str = "pending"  # pending, ready, running, completed, failed, skipped
    result: str | None = None
    error_context: str | None = None
    retry_count: int = 0

    # ── v1 semantic-aware fields ──
    parallel_group: int | None = None  # same number = can parallelize
    risk_level: str = "low"  # low | medium | high
    retry_strategy: str = "auto_retry"  # auto_retry | ask_user | skip
    fallback_tool: str | None = None  # alternative tool

    # ── 阶段 1 结构化证据（legacy 缺省不写回旧 checkpoint）──
    evidence: list[dict[str, Any]] = field(default_factory=list)
    local_synthesis: dict[str, Any] | None = None
    evidence_schema: str = "legacy"

    # ── Checkpoint（issue #201 最小版）──

    def to_checkpoint_dict(self) -> dict[str, Any]:
        """快照形状（v1）：= _save_plan 的 payload + result/error_context/retry_count。

        _save_plan 的 payload 缺这三项——对"步骤做没做完"这个问题它答不了，
        因此 checkpoint 里存的是**全量**步骤状态（result 在 executor 侧已截 [:2000]）。
        阶段 1 证据只在实际产生时做加法；legacy 步骤的键集保持原样。
        """
        payload = {
            "id": self.id,
            "description": self.description,
            "dependencies": list(self.dependencies),
            "tool_hint": self.tool_hint,
            "status": self.status,
            "result": self.result,
            "error_context": self.error_context,
            "retry_count": self.retry_count,
            "parallel_group": self.parallel_group,
            "risk_level": self.risk_level,
            "retry_strategy": self.retry_strategy,
            "fallback_tool": self.fallback_tool,
            "fallback_chain": getattr(self, "fallback_chain", None),
        }
        if self.evidence_schema != "legacy" or self.evidence or self.local_synthesis is not None:
            payload.update(
                {
                    "evidence_schema": self.evidence_schema,
                    "evidence": copy.deepcopy(self.evidence),
                    "local_synthesis": copy.deepcopy(self.local_synthesis),
                }
            )
        return payload

    @classmethod
    def from_checkpoint_dict(cls, data: dict[str, Any]) -> "PlanStep":
        has_evidence = any(
            key in data for key in ("evidence_schema", "evidence", "local_synthesis")
        )
        raw_evidence = data.get("evidence") or []
        if not isinstance(raw_evidence, list) or not all(
            isinstance(item, dict) for item in raw_evidence
        ):
            raise ValueError("PlanStep.evidence 必须是对象列表")
        local_synthesis = data.get("local_synthesis")
        if local_synthesis is not None and not isinstance(local_synthesis, dict):
            raise ValueError("PlanStep.local_synthesis 必须是对象")
        evidence_schema = data.get("evidence_schema")
        if evidence_schema is None:
            evidence_schema = "docmind.step_evidence/v1" if has_evidence else "legacy"
        if not isinstance(evidence_schema, str) or not evidence_schema:
            raise ValueError("PlanStep.evidence_schema 必须是非空字符串")
        step = cls(
            id=data.get("id", ""),
            description=data.get("description", ""),
            dependencies=list(data.get("dependencies") or []),
            tool_hint=data.get("tool_hint"),
            status=data.get("status", "pending"),
            result=data.get("result"),
            error_context=data.get("error_context"),
            retry_count=int(data.get("retry_count") or 0),
            parallel_group=data.get("parallel_group"),
            risk_level=data.get("risk_level", "low"),
            retry_strategy=data.get("retry_strategy", "auto_retry"),
            fallback_tool=data.get("fallback_tool"),
            evidence=copy.deepcopy(raw_evidence),
            local_synthesis=copy.deepcopy(local_synthesis),
            evidence_schema=evidence_schema,
        )
        # fallback_chain 是 v2 字段（dataclass 未声明、executor 用 getattr 读）：
        # 只在快照里出现过才回填，保持"没有该属性的步骤"与旧行为一致。
        if data.get("fallback_chain") is not None:
            step.fallback_chain = list(data["fallback_chain"])
        return step


@dataclass
class Plan:
    """A structured execution plan."""

    id: str
    goal: str
    reasoning: str = ""
    steps: list[PlanStep] = field(default_factory=list)
    completed_steps: int = 0
    failed_steps: int = 0
    created_at: float = field(default_factory=time.time)

    @property
    def total_steps(self) -> int:
        return len(self.steps)

    @property
    def progress(self) -> float:
        if not self.steps:
            return 1.0
        return self.completed_steps / len(self.steps)

    @property
    def is_complete(self) -> bool:
        return all(s.status in ("completed", "skipped", "failed") for s in self.steps)

    def get_ready_steps(self) -> list[PlanStep]:
        """Return steps whose dependencies are all satisfied or failed."""
        completed_ids = {s.id for s in self.steps if s.status == "completed"}
        failed_ids = {s.id for s in self.steps if s.status in ("failed", "skipped")}
        ready = []
        for step in self.steps:
            if step.status != "pending":
                continue
            if all(dep in completed_ids for dep in step.dependencies):
                ready.append(step)
            elif any(dep in failed_ids for dep in step.dependencies):
                # Dependency failed — skip this step automatically
                step.status = "skipped"
        return ready

    # ── Checkpoint（issue #201 最小版）──

    def to_checkpoint_dict(self) -> dict[str, Any]:
        """快照形状（v1）：全量步骤状态 + 轮内计数（completed/failed）。"""
        return {
            "v": 1,
            "id": self.id,
            "goal": self.goal,
            "reasoning": self.reasoning,
            "steps": [s.to_checkpoint_dict() for s in self.steps],
            "completed_steps": self.completed_steps,
            "failed_steps": self.failed_steps,
            "created_at": self.created_at,
        }

    @classmethod
    def from_checkpoint_dict(cls, data: dict[str, Any]) -> "Plan":
        import uuid as _uuid_mod

        steps = [PlanStep.from_checkpoint_dict(s) for s in (data.get("steps") or [])]
        return cls(
            id=data.get("id") or _uuid_mod.uuid4().hex[:12],
            goal=data.get("goal") or "",
            reasoning=data.get("reasoning") or "",
            steps=steps,
            completed_steps=int(data.get("completed_steps") or 0),
            failed_steps=int(data.get("failed_steps") or 0),
            created_at=float(data.get("created_at") or time.time()),
        )


class Planner:
    """Generates structured execution plans from user queries."""

    def __init__(self, openai_client: AsyncOpenAI, config: AgentConfig):
        self.client = openai_client
        self.config = config

    async def plan(
        self,
        query: str,
        history: list[dict[str, str]] | None = None,
        memory_context: str = "",
        ctx: Any = None,  # ExecutionContext (avoid circular import)
        replan_feedback: str = "",
    ) -> AsyncGenerator[AgentEvent, Plan | None]:
        """Generate a plan, yielding thinking events as reasoning streams.

        Args:
            replan_feedback: 反思判定 replan 时携带的缺口/质量问题文本
                （issue #106 §5a）。非空表示这是一次**重新规划**：规则模板
                只会原样复用上一版计划、修不了缺口，因此跳过模板直接走 LLM
                规划，并把反馈注入提示词。

        Yields: thinking events during plan generation
        Sends back: Plan object when complete (via generator return)
        """
        plan_id = uuid.uuid4().hex[:12]
        tools_desc = self._build_tools_description()

        # Langfuse trace
        lf = None
        span = None
        try:
            from app.agent.observability import get_langfuse

            lf = get_langfuse()
            if lf:
                span = lf.span(name="planning", input={"query": query, "plan_id": plan_id})
        except Exception:
            pass

        AGENT_PLANNING_TOTAL.inc()
        planning_start = time.time()

        # ── Structured planning: rule-based task decomposition ──
        # Experiments 001-003 proved the LLM-based Planner will not decompose
        # tasks (avg_steps ≈ 1).  When structured planning is enabled, the
        # system classifies the query and builds a template plan directly.
        # 重新规划时跳过模板：同一 query 分类出的模板与上一版完全相同，
        # 复制一份一模一样的计划无法回应反思指出的缺口。
        structured_plan = None if replan_feedback else self._try_structured_planning(plan_id, query)
        if structured_plan:
            self._validate_dag(structured_plan)
            yield AgentEvent(
                type="plan_start", plan_id=plan_id, content="分析任务类型，制定执行计划..."
            )
            for step in structured_plan.steps:
                yield AgentEvent(
                    type="plan_step",
                    plan_id=plan_id,
                    plan_step_id=step.id,
                    content=step.description,
                    dependencies=step.dependencies,
                    tool_hint=step.tool_hint or "",
                    plan_progress=0.0,
                    parallel_group=step.parallel_group,
                    risk_level=step.risk_level,
                    retry_strategy=step.retry_strategy,
                    fallback_tool=step.fallback_tool,
                )
                await asyncio.sleep(0.005)
            yield AgentEvent(
                type="plan_complete",
                plan_id=plan_id,
                plan_goal=structured_plan.goal,
                content=f"计划已生成: {structured_plan.total_steps} 个步骤",
                plan_progress=0.0,
            )
            if ctx:
                ctx.record_decision(
                    "plan", "structured", f"Generated {len(structured_plan.steps)} steps"
                )
            AGENT_PLANNING_LATENCY.observe(time.time() - planning_start)
            return

        # Determine planning granularity
        mode = getattr(self.config, "planning_mode", "normal")
        if mode == "coarse":
            max_steps = 1
            granularity_instruction = (
                "\n\n**重要**: 请一步完成，不要拆分步骤。直接将用户需求作为一个步骤输出。"
            )
        elif mode == "fine":
            max_steps = 12
            granularity_instruction = (
                "\n\n**重要**: 请尽可能细粒度地拆分任务。每个独立子目标作为一个步骤，"
                "宁可多步也不要合并。如果多个步骤可以并行执行，请设置相同的 parallel_group。"
            )
        else:
            max_steps = self.config.max_plan_steps
            granularity_instruction = ""

        system_prompt = PLANNING_SYSTEM_PROMPT.format(
            tools_description=tools_desc,
            max_steps=max_steps,
        )
        if granularity_instruction:
            system_prompt += granularity_instruction

        if memory_context:
            system_prompt += f"\n\n{memory_context}"

        # ── Experience Memory (self-improving via failure learning) ──
        if self.config.enable_experience:
            try:
                from app.agent.experience import get_experience_store

                # ctx 由 PERAgentLoop 创建，携带服务端组织上下文
                planner_org_id = getattr(ctx, "organization_id", None)
                store = get_experience_store(planner_org_id)
                exp_context = await store.format_for_planner(query, top_k=3)
                if exp_context:
                    system_prompt += f"\n\n{exp_context}"
            except Exception:
                pass

        # ── Re-planning feedback (issue #106 §5a) ──
        # 反思判定 replan 时注入：上一版计划哪里不行、缺什么。让 LLM 据此
        # 修正计划，而不是重复上一版。
        if replan_feedback:
            # 批次七十六：反思反馈由执行结果（不可信数据）推导，可能夹带注入；
            # 以数据边界进入系统提示，不得升格为可执行指令。
            system_prompt += (
                "\n\n## 反思反馈（重新规划的依据）\n"
                "上一轮执行被反思判定为 **计划需要重新制定**，反馈如下：\n"
                f"{untrusted.wrap_untrusted(str(replan_feedback)[:4000], 'step')}\n"
                "\n请针对以上反馈重新制定计划：补齐缺失的信息、更换无效的工具、"
                "调整步骤拆分。用户目标没有变化；不要原样重复上一版计划。"
            )

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
        ]
        if history:
            for msg in history[-4:]:  # last 4 history messages for context
                role = msg.get("role", "user")
                content = msg.get("content", "")
                if content and role in ("user", "assistant"):
                    messages.append({"role": role, "content": content[:500]})
        messages.append({"role": "user", "content": query})

        # Yield plan_start event
        yield AgentEvent(
            type="plan_start",
            plan_id=plan_id,
            content="正在分析任务并制定执行计划...",
        )

        try:
            # Real streaming: tokens flow to frontend as they arrive from the LLM
            # issue #510：墙钟从发起请求计到流读完（第一次 token 前的等待也计入）。
            llm_started = time.perf_counter()
            llm_recorded = False
            stream = await create_chat_completion(
                self.client,
                # 批次五十九：planner 与其他 Agent LLM 调用统一走可 failover
                # 入口（批次四十七链）；单次读预算 30s。个人模型客户端显式
                # 禁用切换链（用户提示词不得落到服务端备用 provider）。
                read_timeout=30.0,
                allow_failover=not is_user_llm_client(self.client),
                model=self.config.resolve_agent_model("deep"),
                messages=messages,
                temperature=0.1,
                max_tokens=self.config.plan_max_tokens,
                stream=True,
                # 流式调用默认不带 usage，显式索取（issue #202；DeepSeek 支持）。
                # 可移植性注（#239 minor-4）：仅 DeepSeek / OpenAI 兼容端点实测；
                # 目标服务不支持该参数时可能报错或被忽略——被忽略时流式用量将静默
                # 计 0（服务端行为，非本调用点问题）。
                stream_options={"include_usage": True},
            )

            full_content = ""
            stream_usage = None  # 最后一个 chunk 携带（include_usage）
            # 流式 chunk 携带的 model（issue #269 附带项：此前包装只带 usage，
            # 不带 model → agent_tokens_total 的 model 标签恒为 "unknown"）
            stream_model = None
            fence_start = -1  # index of opening "```" in full_content, -1 = not found

            async for chunk in stream:
                if isinstance(getattr(chunk, "model", None), str) and chunk.model:
                    stream_model = chunk.model
                if getattr(chunk, "usage", None):
                    stream_usage = chunk.usage
                delta = chunk.choices[0].delta if chunk.choices else None
                if not delta or not delta.content:
                    continue

                token = delta.content
                full_content += token

                # Track code-fence boundaries in the accumulated content.
                # Before the opening fence: stream tokens in real time.
                # After the opening fence: accumulate silently (JSON / structured data).
                if fence_start < 0:
                    idx = full_content.find("```")
                    if idx >= 0:
                        fence_start = idx
                        # Emit any content that arrived in the same chunk before the fence
                        # (earlier chunks were already yielded token by token)
                    else:
                        # Yield every token as a thinking event in real time
                        yield AgentEvent(
                            type="thinking",
                            content=token,
                            thinking_type="planning",
                            plan_id=plan_id,
                        )

            # 用量记账（issue #202）：流式 usage 统一走单一入口；
            # issue #510：同入口写调用级 JSONL（延迟 + 提示词摘要，不落正文）。
            record_llm_usage(
                SimpleNamespace(usage=stream_usage, model=stream_model),
                ctx,
                latency_ms=(time.perf_counter() - llm_started) * 1000,
                messages=messages,
                # 批次五十九：provider/model/failover 归因随成功调用落账。
                attribution=get_last_llm_attribution(),
            )
            llm_recorded = True

            # Parse the complete response
            plan_json = self._extract_json(full_content)
            plan = self._parse_plan(plan_id, plan_json)
            if not plan or not plan.steps:
                # Fallback: single-step plan
                plan = Plan(
                    id=plan_id,
                    goal=query[:80],
                    reasoning="任务简单，直接执行。",
                    steps=[
                        PlanStep(
                            id="s1",
                            description=query,
                            tool_hint=None,
                        )
                    ],
                )

            # Validate DAG — ensure dependencies reference valid step IDs
            self._validate_dag(plan)

            if ctx:
                ctx.record_decision(
                    "plan", "complete", f"Generated plan with {len(plan.steps)} steps"
                )

            # Yield plan steps
            for step in plan.steps:
                yield AgentEvent(
                    type="plan_step",
                    plan_id=plan_id,
                    plan_step_id=step.id,
                    content=step.description,
                    dependencies=step.dependencies,
                    tool_hint=step.tool_hint or "",
                    plan_progress=0.0,
                    parallel_group=step.parallel_group,
                    risk_level=step.risk_level,
                    retry_strategy=step.retry_strategy,
                    fallback_tool=step.fallback_tool,
                )
                await asyncio.sleep(0.005)

            # Yield plan_complete
            yield AgentEvent(
                type="plan_complete",
                plan_id=plan_id,
                plan_goal=plan.goal,
                content=f"计划已生成: {plan.total_steps} 个步骤",
                plan_progress=0.0,
            )

            # Store plan in Redis for persistence
            await self._save_plan(plan)

            AGENT_PLANNING_LATENCY.observe(time.time() - planning_start)

            if span:
                span.end(output=f"planned {len(plan.steps)} steps")

            # Plan is yielded as events; caller builds from events (Python < 3.12 compat)
            return

        except Exception as e:
            if is_user_llm_client(self.client) and is_provider_call_error(e):
                # 个人模型端点失败：不降级为「单步计划」继续执行（后续调用只会
                # 同样失败），上抛由 service 发带码 error 事件并终止本次运行。
                raise UserLLMRequestError(USER_LLM_REQUEST_FAILED_MESSAGE) from e
            logger.error(f"Planning failed: {e}", exc_info=True)
            # issue #510：失败调用同样留一行（error 字段，无 usage）；已成功
            # 记账后的下游解析/落盘异常不重复记（避免成功调用被记成失败）。
            if not llm_recorded:
                record_llm_call_error(
                    ctx,
                    model=self.config.resolve_agent_model("deep"),
                    error=e,
                    latency_ms=(time.perf_counter() - llm_started) * 1000,
                    messages=messages,
                )
            if span:
                span.end(output=f"error: {e}", level="ERROR")
            # Fallback: single-step plan on error
            plan = Plan(
                id=plan_id,
                goal=query[:80],
                reasoning="计划生成失败，直接执行。",
                steps=[PlanStep(id="s1", description=query)],
            )
            yield AgentEvent(
                type="plan_complete",
                plan_id=plan_id,
                plan_goal=plan.goal,
                content="使用默认计划（单步执行）",
                plan_progress=0.0,
            )
            return

    # ═══════════════════════════════════════════════════════════════════
    # Structured planning — rule-based task decomposition
    # ═══════════════════════════════════════════════════════════════════
    # Experiments 001-003 proved the LLM-based Planner will not decompose
    # tasks (avg_steps ≈ 1).  When structured planning is enabled, the
    # system classifies the query and builds a template plan directly.

    # ── Task classification keywords ──
    # These are grouped by priority: comparison > analysis > research.
    # A query is classified into the first matching type.

    # Comparison: must have BOTH a comparison word AND multi-entity indicator
    _CMP_WORDS = [
        "对比",
        "比较",
        "compare",
        "vs",
        "versus",
        "差异",
        "区别",
        "不同之处",
        "异同",
        "孰优",
    ]
    _CMP_ENTITIES = ["和", "与", "、", "两家", "三家", "多个", "分别", "双方", "各方"]

    # Analysis: typically uses a named framework
    _ANALYSIS_WORDS = [
        "swot",
        "pest",
        "杜邦",
        "框架分析",
        "财务健康",
        "健康评估",
        "风险评估",
        "合同风险",
    ]

    # Research: broader — tasks that need gather → extract → synthesize
    _RESEARCH_WORDS = [
        "总结",
        "综述",
        "概述",
        "概括",
        "归纳",
        "研究",
        "调研",
        "趋势",
        "发展",
        "行业",
        "市场",
        "报告",
        "分析报告",
        "预测",
        "前景",
        "竞争格局",
        "市场份额",
        "政策",
        "变化",
        "影响",
        "融资",
        "新闻",
        "消费者",
        "规模",
        "竞争",
    ]

    # File export: explicit request to create a deliverable file (Word/.docx etc.)
    # Handled before research/knowledge so "写一个 Word 到桌面" routes to generate_report.
    # Patterns require an explicit creation/export verb near the format keyword so
    # ordinary questions such as "怎么上传 word 文档到知识库" or "keyword search"
    # are not hijacked into Desktop docx generation.
    _FILE_EXPORT_PATTERNS = (
        re.compile(r"(?:写|生成|创建|导出|保存|做|整理|起草)[^\n]{0,12}?(?:word|docx)", re.I),
        re.compile(
            r"(?:word|docx)[^\n]{0,8}?(?:保存|导出|输出|写)[^\n]{0,8}?(?:到|至|在)?[^\n]{0,4}桌面",
            re.I,
        ),
        re.compile(r"(?:写|生成|创建|导出|起草)\s*(?:一[份个篇])?\s*(?:文档|报告)", re.I),
        re.compile(r"(?:保存|导出|输出|写)[^\n]{0,8}?(?:到|至)\s*桌面", re.I),
        re.compile(r"桌面[^\n]{0,6}?(?:写|生成|创建|保存|导出)", re.I),
        re.compile(r"\b(?:write|create|generate|export|save)\b[^\n]{0,40}\b(?:word|docx)\b", re.I),
    )

    # ── Template: file export (Word/docx) ─────────────────────────────
    #  检索（按需） → generate_report(format="docx") 落盘到桌面并返回路径。
    def _build_file_export_plan(self, plan_id: str, query: str) -> Plan:
        q = query.lower()
        needs_search = any(
            kw in q
            for kw in [
                "知识库",
                "合同",
                "文档内容",
                "资料",
                "依据",
                "参考",
                "论文",
                "政策",
                "上传",
                "检索",
            ]
        )
        steps: list[PlanStep] = []
        if needs_search:
            steps.append(
                PlanStep(
                    id="s1",
                    description=f"检索相关知识库内容以撰写文档: {query[:50]}",
                    dependencies=[],
                    tool_hint="search_knowledge_base",
                    parallel_group=1,
                    risk_level="low",
                    retry_strategy="auto_retry",
                )
            )
        gen_deps = ["s1"] if needs_search else []
        steps.append(
            PlanStep(
                id=f"s{len(steps) + 1}",
                description=(
                    '调用 generate_report 工具生成 Word 文档：format 必须为 "docx"，'
                    f"title 取用户要求的文档标题，sections 为 JSON 数组（含各章节 heading/content）。"
                    f"用户需求: {query[:160]}"
                ),
                dependencies=gen_deps,
                tool_hint="generate_report",
                risk_level="medium",
                retry_strategy="none",
            )
        )
        return Plan(
            id=plan_id,
            goal=query[:80],
            reasoning="文件导出任务: 检索（按需） → 生成 Word (.docx) 到桌面",
            steps=steps,
        )

    # ── Template: knowledge ───────────────────────────────────────────
    #  知识库类问句必须绑定「检索」或「清单」工具，禁止凭 LLM 直接作答：
    #  否则用户问「知识库里有哪些文档」时，Agent 会不查就编（零工具调用的静默假成功）。
    _KNOWLEDGE_WORDS = [
        "知识库",
        "文档",
        "合同",
        "条款",
        "资料",
        "上传",
        "knowledge base",
        "document",
        "contract",
    ]
    #  问「有哪些 / 列出」时走清单工具，其余走检索工具
    _KNOWLEDGE_LIST_HINTS = ["哪些", "列出", "清单", "列表", "有什么", "list", "which"]

    def _classify_task_type(self, query: str) -> str | None:
        """Classify query into known task types for template-based planning.

        Order matters: comparison has highest priority (strictest match),
        then analysis, then research.  Queries that match none fall through
        to the LLM-based planner (simple / single-step tasks).
        """
        q = query.lower().strip()

        # 0. Explicit deliverable-file request (Word/docx/etc.) — needs generate_report(format=docx)
        #    Keep before research/knowledge so "生成 Word 报告" is not swallowed as a Q&A template.
        if any(pattern.search(q) for pattern in self._FILE_EXPORT_PATTERNS):
            return "file_export"

        # 1. Comparison — needs comparison word + multi-entity signal
        has_cmp = any(kw in q for kw in self._CMP_WORDS)
        has_multi = any(kw in q for kw in self._CMP_ENTITIES)
        if has_cmp and has_multi:
            return "comparison"
        if has_cmp and any(kw in q for kw in ["对比", "比较"]):
            # Loose match: "对比..." alone implies multi-entity
            return "comparison"

        # 2. Analysis — named framework
        if any(kw in q for kw in self._ANALYSIS_WORDS):
            return "analysis"

        # 3. Research — gather / summarize / investigate
        if any(kw in q for kw in self._RESEARCH_WORDS):
            return "research"

        # 4. Knowledge — 知识库/文档类问句（必须绑定工具，不允许直接作答）
        #    放在 research 之后：带「总结/综述」的问句仍走既有 research 模板，行为不变。
        if any(kw in q for kw in self._KNOWLEDGE_WORDS):
            return "knowledge"

        return None

    def _try_structured_planning(self, plan_id: str, query: str) -> Plan | None:
        """Attempt rule-based plan generation for known task types.

        This is now the PRIMARY planning path.  The LLM-based planner is only
        reached as fallback for queries that match no known type.
        """
        task_type = self._classify_task_type(query)
        if task_type == "comparison":
            return self._build_comparison_plan(plan_id, query)
        if task_type == "file_export":
            return self._build_file_export_plan(plan_id, query)
        if task_type == "analysis":
            return self._build_analysis_plan(plan_id, query)
        if task_type == "research":
            return self._build_research_plan(plan_id, query)
        if task_type == "knowledge":
            return self._build_knowledge_plan(plan_id, query)
        return None

    # ── Template: knowledge ───────────────────────────────────────────
    #  s1 检索/清单（必绑工具）  →  s2 基于结果作答
    #  关键：s1 一定带 tool_hint。以前这类问句落到 LLM 规划器时 tool_hint 为空，
    #  执行器无工具可调，直接由 LLM 凭上下文作答 —— 有文档也等于没查。

    def _build_knowledge_plan(self, plan_id: str, query: str) -> Plan:
        """Template: 知识库问句 → 先查（清单或检索）→ 再作答。"""
        q = query.lower()
        is_list = any(kw in q for kw in self._KNOWLEDGE_LIST_HINTS)
        first_tool = "list_documents" if is_list else "search_knowledge_base"
        first_desc = (
            f"列出知识库中的文档清单: {query[:50]}"
            if is_list
            else f"在知识库中检索相关内容: {query[:50]}"
        )
        steps = [
            PlanStep(
                id="s1",
                description=first_desc,
                dependencies=[],
                tool_hint=first_tool,
                parallel_group=1,
                risk_level="low",
                retry_strategy="auto_retry",
            ),
            PlanStep(
                id="s2",
                description=f"基于检索结果作答；若结果为空则如实说明未检索到: {query[:50]}",
                dependencies=["s1"],
                tool_hint=None,
                risk_level="low",
                retry_strategy="auto_retry",
            ),
        ]
        return Plan(
            id=plan_id,
            goal=query,
            reasoning=f"knowledge 模板：{'清单' if is_list else '检索'}后作答",
            steps=steps,
        )

    # ── Template: comparison ──────────────────────────────────────────
    #  Research Entity A (parallel)    \
    #  Research Entity B (parallel)     →  Compare & Synthesize
    #  Research Entity C (parallel)    /
    #  4-6 steps depending on entity count

    def _build_comparison_plan(self, plan_id: str, query: str) -> Plan:
        """Template: parallel entity research → compare → synthesize."""
        import re as _re

        # Extract named entities: split by 和/与/、, then strip known prefixes
        parts = _re.split(r"\s*(?:和|与|、|vs\.?|versus)\s*", query)
        strip_words = (
            self._CMP_WORDS
            + self._CMP_ENTITIES
            + [
                "搜索",
                "找",
                "查",
                "search",
                "find",
                "分析",
                "两份",
                "三份",
                "两家",
                "三家",
                "同行业",
                "的",
                "财务表现",
                "相关信息",
                "信息",
            ]
        )
        entities = []
        for p in parts:
            p = p.strip()
            if not p:
                continue
            # Strip known keywords from start and end (not whole-segment skip)
            for kw in strip_words:
                kw_lower = kw.lower()
                while p.lower().startswith(kw_lower):
                    p = p[len(kw) :].strip()
                while p.lower().endswith(kw_lower):
                    p = p[: -len(kw)].strip()
            if p and len(p) >= 2 and p not in entities:  # min 2 chars to be a valid entity
                entities.append(p)
        # Remove duplicates while preserving order
        seen = set()
        entities = [e for e in entities if not (e in seen or seen.add(e))]
        entities = entities[:5]

        # If no specific entities extracted, use generic descriptions
        if len(entities) < 2:
            entity_keywords = ["相关内容"]
            if "公司" in query or "供应商" in query or "企业" in query:
                entity_keywords = ["公司A", "公司B"]
            elif "行业" in query or "市场" in query:
                entity_keywords = ["行业A", "行业B"]
            elif "合同" in query:
                entity_keywords = ["合同A", "合同B"]
            elif "年报" in query or "财报" in query or "报告" in query:
                entity_keywords = ["报告A", "报告B"]
            else:
                entity_keywords = ["实体A", "实体B"]
            # Add a third slot for queries that hint at 3+
            if any(kw in query for kw in ["三家", "三份", "多个"]):
                entity_keywords.append("实体C")
            entities = entity_keywords

        steps: list[PlanStep] = []
        for i, entity in enumerate(entities):
            steps.append(
                PlanStep(
                    id=f"s{i + 1}",
                    description=f"研究{entity}的相关信息，提取关键指标",
                    dependencies=[],
                    tool_hint="search_knowledge_base",
                    parallel_group=1,
                    risk_level="low",
                    retry_strategy="auto_retry",
                )
            )

        # Compare step
        all_search = [s.id for s in steps]
        steps.append(
            PlanStep(
                id=f"s{len(entities) + 1}",
                description=f"对比各实体的关键信息，找出差异和共性: {query[:50]}",
                dependencies=all_search,
                tool_hint="cross_document_analysis",
                risk_level="low",
                retry_strategy="auto_retry",
            )
        )

        return Plan(
            id=plan_id,
            goal=query[:80],
            reasoning=f"对比任务: {len(entities)} 个实体并行搜索 → 综合对比",
            steps=steps,
        )

    # ── Template: analysis ────────────────────────────────────────────
    #  Collect Data (parallel) → Apply Framework → Generate Conclusions
    #  3-4 steps

    def _build_analysis_plan(self, plan_id: str, query: str) -> Plan:
        """Template: collect data → apply framework → conclusions."""
        q_lower = query.lower()
        framework_name = "分析"
        if "swot" in q_lower:
            framework_name = "SWOT"
        elif "pest" in q_lower:
            framework_name = "PEST"
        elif "杜邦" in q_lower:
            framework_name = "杜邦"

        steps = [
            PlanStep(
                id="s1",
                description=f"搜索相关信息: {query[:50]}",
                dependencies=[],
                tool_hint="search_knowledge_base",
                parallel_group=1,
                risk_level="low",
                retry_strategy="auto_retry",
            ),
            PlanStep(
                id="s2",
                description=f"用{framework_name}框架进行分析: {query[:50]}",
                dependencies=["s1"],
                tool_hint="extract_insights",
                risk_level="low",
                retry_strategy="auto_retry",
            ),
            PlanStep(
                id="s3",
                description=f"生成{framework_name}分析结论: {query[:50]}",
                dependencies=["s2"],
                tool_hint="generate_report",
                risk_level="low",
                retry_strategy="auto_retry",
            ),
        ]
        return Plan(
            id=plan_id,
            goal=query[:80],
            reasoning=f"分析任务: 搜索 → {framework_name}分析 → 生成结论",
            steps=steps,
        )

    # ── Template: research ────────────────────────────────────────────
    #  Gather Sources → Extract Facts → Synthesize
    #  3-4 steps

    def _build_research_plan(self, plan_id: str, query: str) -> Plan:
        """Template: gather sources → extract → synthesize."""
        steps = [
            PlanStep(
                id="s1",
                description=f"搜集相关资料: {query[:50]}",
                dependencies=[],
                tool_hint="search_knowledge_base",
                parallel_group=1,
                risk_level="low",
                retry_strategy="auto_retry",
            ),
            PlanStep(
                id="s2",
                description=f"提取关键事实和数据: {query[:50]}",
                dependencies=["s1"],
                tool_hint="extract_insights",
                risk_level="low",
                retry_strategy="auto_retry",
            ),
            PlanStep(
                id="s3",
                description=f"综合归纳研究结果（使用 extract_insights 的 mode=summary 生成摘要）: {query[:50]}",
                dependencies=["s2"],
                tool_hint="extract_insights",
                risk_level="low",
                retry_strategy="auto_retry",
            ),
        ]

        # For queries that explicitly mention "对比趋势" or "变化",
        # add a trend-analysis step between extract and synthesize
        if any(kw in query.lower() for kw in ["趋势", "变化", "对比", "多年", "三年"]):
            steps.insert(
                2,
                PlanStep(
                    id="s2b",
                    description=f"分析跨期趋势和变化: {query[:50]}",
                    dependencies=["s2"],
                    tool_hint="cross_document_analysis",
                    risk_level="low",
                    retry_strategy="auto_retry",
                ),
            )
            # Re-wire dependency: trend → synthesize
            steps[-1].dependencies = ["s2b"]

        return Plan(
            id=plan_id, goal=query[:80], reasoning="研究任务: 搜集 → 提取 → 归纳", steps=steps
        )

    def _build_tools_description(self) -> str:
        """Build a semantic-aware tool list for the planning prompt.

        Groups tools by category and annotates each with its semantic
        capabilities so the planner can make informed decisions about
        parallelization, retry strategy, and risk level.
        """
        tools = tool_registry.list_active_tools(self.config)
        if not tools:
            return "(无可用工具)"

        # Group by category
        from collections import defaultdict

        groups: dict[str, list] = defaultdict(list)
        for t in tools:
            cat = t.category or "general"
            groups[cat].append(t)

        lines = []
        for cat in sorted(groups):
            lines.append(f"\n[{cat}]")
            for t in sorted(groups[cat], key=lambda x: x.name):
                sem = t.semantic
                sem_tags = []
                if sem.get("type") == "read_only":
                    sem_tags.append("🔍只读")
                elif sem.get("type") == "mutating":
                    sem_tags.append("✏️修改")
                elif sem.get("type") == "long_running":
                    sem_tags.append("⏱长任务")
                if sem.get("idempotent"):
                    sem_tags.append("幂等")
                if sem.get("retry_safe"):
                    sem_tags.append("可重试")
                tag_str = f" ({', '.join(sem_tags)})" if sem_tags else ""

                desc = t.description.split(".")[0]
                lines.append(f"  - **{t.name}**{tag_str}: {desc}")

        return "\n".join(lines)

    def _extract_json(self, text: str) -> dict[str, Any]:
        """Extract JSON from LLM response, handling markdown code fences."""
        # Try to find JSON inside ```json ... ``` blocks
        json_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
        if json_match:
            try:
                return json.loads(json_match.group(1))
            except json.JSONDecodeError:
                pass

        # Try raw JSON
        try:
            return json.loads(text.strip())
        except json.JSONDecodeError:
            pass

        # Try to find { ... } spanning multiple lines
        try:
            brace_match = re.search(r"\{[\s\S]*\}", text)
            if brace_match:
                return json.loads(brace_match.group(0))
        except json.JSONDecodeError:
            pass

        return {}

    def _parse_plan(self, plan_id: str, data: dict[str, Any]) -> Plan | None:
        """Parse plan JSON into a Plan object, including semantic fields."""
        goal = data.get("goal", "")
        reasoning = data.get("reasoning", "")
        steps_data = data.get("steps", [])

        if not isinstance(steps_data, list) or not steps_data:
            return None

        # 安全加固：LLM 可能忽略 max_steps 指令生成超长计划，
        # 服务端强制截断，防止长任务成本失控。
        max_steps = getattr(self.config, "max_plan_steps", 10)
        if len(steps_data) > max_steps:
            logger.warning(
                f"Plan has {len(steps_data)} steps, truncating to max_plan_steps={max_steps}"
            )
            steps_data = steps_data[:max_steps]

        steps = []
        step_ids = set()
        for i, s in enumerate(steps_data):
            if not isinstance(s, dict):
                continue
            sid = s.get("id", f"s{i + 1}")
            # Ensure unique step IDs
            while sid in step_ids:
                sid = f"{sid}_{i}"
            step_ids.add(sid)

            # Parse risk_level with validation
            risk = s.get("risk_level", "low")
            if risk not in ("low", "medium", "high"):
                risk = "low"

            # Parse retry_strategy with validation
            retry = s.get("retry_strategy", "auto_retry")
            if retry not in ("auto_retry", "ask_user", "skip"):
                retry = "auto_retry"

            steps.append(
                PlanStep(
                    id=sid,
                    description=s.get("description", f"步骤 {i + 1}"),
                    dependencies=s.get("dependencies", []) or [],
                    # issue #509：模型可能仍输出旧工具名（vector_search 等）——
                    # 计划阶段先 canonicalize，执行器拿到的是规范名。
                    tool_hint=(
                        canonical_tool_name(s.get("tool_hint")) if s.get("tool_hint") else None
                    ),
                    # v1 semantic-aware fields
                    parallel_group=s.get("parallel_group"),
                    risk_level=risk,
                    retry_strategy=retry,
                    fallback_tool=s.get("fallback_tool") or None,
                )
            )

        return Plan(
            id=plan_id,
            goal=goal or "执行任务",
            reasoning=reasoning,
            steps=steps,
        )

    def _validate_dag(self, plan: Plan) -> None:
        """Validate that the plan DAG has no cycles and valid dependency references."""
        step_ids = {s.id for s in plan.steps}

        for step in plan.steps:
            # Filter out invalid dependency references
            step.dependencies = [d for d in step.dependencies if d in step_ids]

        # Simple cycle detection via topological sort (Kahn's algorithm)
        in_degree = {s.id: len(s.dependencies) for s in plan.steps}
        adj = {s.id: [] for s in plan.steps}
        for step in plan.steps:
            for dep in step.dependencies:
                if dep in adj:
                    adj[dep].append(step.id)

        queue = [sid for sid, deg in in_degree.items() if deg == 0]
        sorted_count = 0

        while queue:
            node = queue.pop(0)
            sorted_count += 1
            for neighbor in adj.get(node, []):
                in_degree[neighbor] -= 1
                if in_degree[neighbor] == 0:
                    queue.append(neighbor)

        if sorted_count != len(plan.steps):
            logger.warning(f"Plan {plan.id} has cycles! Removing all dependencies.")
            for step in plan.steps:
                step.dependencies = []

    async def _save_plan(self, plan: Plan) -> None:
        """Persist plan to Redis for session recovery."""
        try:
            from app.core.redis import redis_client

            if not redis_client:
                return
            key = f"agent:plan:{plan.id}"
            data = {
                "id": plan.id,
                "goal": plan.goal,
                "reasoning": plan.reasoning,
                "steps": [
                    {
                        "id": s.id,
                        "description": s.description,
                        "dependencies": s.dependencies,
                        "tool_hint": s.tool_hint,
                        "status": s.status,
                        # v1 semantic fields
                        "parallel_group": s.parallel_group,
                        "risk_level": s.risk_level,
                        "retry_strategy": s.retry_strategy,
                        "fallback_tool": s.fallback_tool,
                    }
                    for s in plan.steps
                ],
                "completed_steps": plan.completed_steps,
                "failed_steps": plan.failed_steps,
            }
            await redis_client.setex(key, 3600, json.dumps(data, ensure_ascii=False))
        except Exception:
            logger.debug("Failed to save plan to Redis", exc_info=True)

    @staticmethod
    async def load_plan(plan_id: str) -> Plan | None:
        """Load a plan from Redis."""
        try:
            from app.core.redis import redis_client

            if not redis_client:
                return None
            key = f"agent:plan:{plan_id}"
            raw = await redis_client.get(key)
            if not raw:
                return None
            data = json.loads(raw)
            steps = [
                PlanStep(
                    id=s["id"],
                    description=s["description"],
                    dependencies=s.get("dependencies", []),
                    tool_hint=s.get("tool_hint"),
                    status=s.get("status", "pending"),
                    # v1 semantic fields (with safe defaults for old plans)
                    parallel_group=s.get("parallel_group"),
                    risk_level=s.get("risk_level", "low"),
                    retry_strategy=s.get("retry_strategy", "auto_retry"),
                    fallback_tool=s.get("fallback_tool"),
                )
                for s in data["steps"]
            ]
            return Plan(
                id=data["id"],
                goal=data["goal"],
                reasoning=data.get("reasoning", ""),
                steps=steps,
                completed_steps=data.get("completed_steps", 0),
                failed_steps=data.get("failed_steps", 0),
            )
        except Exception:
            return None
