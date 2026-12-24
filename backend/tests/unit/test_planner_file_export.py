"""File-export intent: creation requests route to generate_report(docx), Q&A is not hijacked."""

from __future__ import annotations

import pytest

from app.agent.config import AgentConfig
from app.agent.planner import Planner


def _planner() -> Planner:
    return Planner(openai_client=None, config=AgentConfig())  # type: ignore[arg-type]


class TestFileExportIntent:
    @pytest.mark.parametrize(
        "query",
        [
            "在桌面写一个word文档",
            "帮我生成一份Word报告",
            "把这批合同要点整理成word保存到桌面",
            "Write a summary as a docx file on Desktop",
        ],
    )
    def test_creation_requests_classified_as_file_export(self, query: str) -> None:
        planner = _planner()
        assert planner._classify_task_type(query) == "file_export"
        plan = planner._try_structured_planning("p1", query)
        assert plan is not None
        last = plan.steps[-1]
        assert last.tool_hint == "generate_report"
        assert 'format 必须为 "docx"' in last.description

    @pytest.mark.parametrize(
        "query",
        [
            "怎么上传 word 文档到知识库？",
            "word文档解析失败怎么办",
            "帮我查 keyword search 的用法",
            "帮我生成 excel 表格",
        ],
    )
    def test_questions_are_not_routed_to_docx_export(self, query: str) -> None:
        assert _planner()._classify_task_type(query) != "file_export"
