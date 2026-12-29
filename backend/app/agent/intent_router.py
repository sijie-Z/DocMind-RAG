"""Deterministic zero-LLM intent router (<10ms) for PER Agent planning fast-paths.

Classifies incoming queries into:
- ``direct_chat``: greetings, acknowledgements, or tool-less conversational turns.
- ``fast_rag``: concise, single-hop factual/policy lookups that need one retrieval step.
- ``agent_loop``: multi-step, comparative, analytical, structured-navigation, export,
  listing, tool-heavy, referenced-doc, or long/ambiguous tasks requiring full planning.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Literal

IntentRoute = Literal["fast_rag", "agent_loop", "direct_chat"]

_LONG_QUERY_CHARS = 160

_DIRECT_CHAT_RE = re.compile(
    r"^(?:"
    r"你好|您好|嗨|哈喽|早上好|下午好|晚上好|早安|晚安|再见|拜拜|"
    r"谢谢|感谢|多谢|辛苦了|好的|收到|明白|了解|ok|okay|hi|hello|hey|thanks|thank you|bye"
    r")[\s!！。.~～，,？?]*$",
    re.IGNORECASE,
)

_COMPLEX_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "file_export",
        re.compile(
            r"(?:导出|生成|制作|输出|创建).{0,16}(?:报告|文档|word|docx|ppt|pptx|excel|xlsx|pdf|表格)"
            r"|\b(?:export|generate|create|build)\b.{0,24}\b(?:report|docx?|pptx?|xlsx?|pdf|excel|word|table|spreadsheet)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "comparison",
        re.compile(
            r"(?:对比|比较|差异|优缺点|区别|\bvs\.?\b|\bversus\b|\bcompare\b)", re.IGNORECASE
        ),
    ),
    (
        "analysis_framework",
        re.compile(
            r"(?:\bswot\b|\bpest\b|\bpestel\b|波特五力|风险评估|风险点|合同审查|合规核验|深度分析|全面分析|逐项核验|核对"
            r"|\breview\b.{0,24}\b(?:contract|compliance|risk)\b|\banalyz(?:e|is)\b.{0,16}\brisk\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "structural_nav",
        re.compile(
            r"(?:目录|章节|大纲|第[一二三四五六七八九十百千万\d]+条|附表|附件|公章|签章|扫描件|原页|bbox|正则)",
            re.IGNORECASE,
        ),
    ),
    (
        "code_or_sql",
        re.compile(
            r"(?:\bpython\b|\bsql\b|脚本|代码|编程|数据库查询|\birr\b|\bnpv\b|统计计算|画图|图表)",
            re.IGNORECASE,
        ),
    ),
    (
        "web_or_delegation",
        re.compile(
            r"(?:联网|上网|网页|抓取|爬虫|委派|子任务|多\s*agent|工作流|\bdelegate\b|\bworkflow\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "mutating_or_action",
        re.compile(
            r"(?:删除|清空|发送邮件|发邮件|邮件通知|定时任务|写入工作区|翻译成|修改.{0,10}(?:配置|文件|记录)"
            r"|\b(?:delete|remove|send\s+email|email\s+the|schedule|translate)\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "multi_step",
        re.compile(
            r"(?:先.{1,24}(?:再|然后|接着|最后)|第一步|第二步|分步骤|并整理|并总结|并汇总|并输出|并找出|所有.{1,16}并|分别"
            r"|\band\s+(?:then|email|build|export|summarize|list|compare)\b|\bsummarize\s+all\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "list_documents",
        re.compile(
            r"(?:列出|查看|展示|显示).{0,10}(?:所有|全部|哪些|清单|列表)?(?:文档|文件|资料|知识库)|有哪些(?:文档|文件|资料)"
            r"|\blist\s+(?:all\s+)?(?:documents|files|docs|knowledge\s+bases?)\b",
            re.IGNORECASE,
        ),
    ),
)

_FACTUAL_RAG_HINT_RE = re.compile(
    r"(?:多少|什么|怎么|如何|是否|能否|规定|标准|政策|制度|流程|上限|期限|条件|要求|天数|金额|比例|\?|？)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class IntentRouteDecision:
    """Immutable routing decision emitted by :func:`classify_intent`."""

    route: IntentRoute
    confidence: float
    reasons: tuple[str, ...]
    latency_ms: float
    skip_planning: bool
    suggested_planning_mode: str = "normal"


def classify_intent(
    query: str,
    *,
    has_history: bool = False,
    has_referenced_docs: bool = False,
    has_kb: bool = False,
    enable_tools: bool = True,
    planning_mode: str = "normal",
) -> IntentRouteDecision:
    """Classify ``query`` deterministically without any LLM or I/O call."""
    started = time.perf_counter()
    text = (query or "").strip()

    def _finish(
        route: IntentRoute,
        confidence: float,
        reasons: list[str],
        *,
        skip_planning: bool,
        suggested_mode: str = "normal",
    ) -> IntentRouteDecision:
        return IntentRouteDecision(
            route=route,
            confidence=confidence,
            reasons=tuple(reasons),
            latency_ms=(time.perf_counter() - started) * 1000.0,
            skip_planning=skip_planning,
            suggested_planning_mode=suggested_mode,
        )

    if not text:
        return _finish("direct_chat", 0.90, ["empty_query"], skip_planning=True)

    if not enable_tools:
        return _finish("direct_chat", 0.92, ["tools_disabled"], skip_planning=True)

    # Guard length BEFORE running any regex so huge inputs cannot stall the event loop.
    if len(text) > _LONG_QUERY_CHARS:
        return _finish("agent_loop", 0.85, ["long_query"], skip_planning=False)

    if planning_mode == "fine":
        return _finish("agent_loop", 0.95, ["fine_planning_mode"], skip_planning=False)

    if has_referenced_docs:
        return _finish("agent_loop", 0.92, ["has_referenced_docs"], skip_planning=False)

    if _DIRECT_CHAT_RE.match(text):
        return _finish(
            "direct_chat",
            0.95,
            ["greeting_or_ack"],
            skip_planning=True,
            suggested_mode="coarse",
        )

    complex_reasons = [name for name, pat in _COMPLEX_PATTERNS if pat.search(text)]
    if complex_reasons:
        return _finish("agent_loop", 0.90, complex_reasons, skip_planning=False)

    if text.count("\n") >= 2:
        return _finish("agent_loop", 0.82, ["multi_line_prompt"], skip_planning=False)

    reasons: list[str] = ["concise_single_hop"]
    confidence = 0.82
    if _FACTUAL_RAG_HINT_RE.search(text):
        reasons.append("factual_rag_hint")
        confidence = 0.88
    if has_kb:
        reasons.append("kb_present")
        confidence = min(0.95, confidence + 0.04)
    if has_history:
        # Follow-up turns may carry unresolved pronouns ("它/该条款"); keep planner active.
        reasons.append("has_history")
        confidence = min(confidence - 0.10, 0.74)

    skip = (not has_history) and confidence >= 0.80
    return _finish(
        "fast_rag",
        confidence,
        reasons,
        skip_planning=skip,
        suggested_mode="coarse" if skip else "normal",
    )
