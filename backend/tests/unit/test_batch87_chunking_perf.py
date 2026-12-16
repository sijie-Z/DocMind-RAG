"""批次八十七：切块性能与 ``lexical_hash`` 硬上限回归测试。

判别点（修复前/变异后必须 RED）：

- **QA O(N²)**（``app/rag/chunking.py::_parse_marked_qa``）：旧实现在每个 Q
  标记上执行 ``any(start <= am.start() < end for am in a_markers)``，复杂度
  O(Q×A)，1 MB QA 文本实测约 16 s（审计 v4 §8）；1 MB QA p95 断言阈值取宽松的
  1.5 s（线性目标 < 0.5 s），修复后实测约 0.3–0.4 s。
- **lexical_hash 硬上限**（``app/services/semantic_chunker.py``）：配置
  ``chunk_size`` 小于整段文本时，旧实现的短文本（<500 字）/少于 5 句/
  窗口预算回退/向量化失败回退分支会返回整段超限 chunk
  （``SemanticChunker(chunk_max_chars=300).split_text("A"*800)`` → 1 chunk
  800 字）；所有分支必须 ≤ ``chunk_size``，切片确定性且偏移精确对应原文。
- **overlap 保留**：``lexical_hash`` 配置 ``chunk_size=300, chunk_overlap=50``
  时在硬上限内相邻块精确重叠 50 字符（parser 端到端）。
- **默认兼容**：默认 ``1200`` 且原本未超限的路径保持旧输出（单块/少句旧行为）。
"""

from __future__ import annotations

import time
from unittest.mock import AsyncMock

import pytest

from app.rag.chunk_config import ChunkConfig
from app.rag.chunking import chunk_text_with_config, split_qa
from app.services.document_parser import DocumentParser
from app.services.semantic_chunker import SemanticChunker


def _make_qa_text(n_chars: int = 1_000_000) -> str:
    """与性能审计 v4 相同的确定性 1 MB QA 语料生成器。"""
    parts: list[str] = []
    i = 0
    total = 0
    while total < n_chars:
        pair = (
            f"Q{i}: 如何配置第{i}个知识库的切块策略？\n"
            f"A{i}: 在知识库设置页选择 fixed、clause、qa 或 parent_child，"
            f"并保存 chunk_size 与 overlap。\n\n"
        )
        parts.append(pair)
        total += len(pair)
        i += 1
    return "".join(parts)[:n_chars]


def _p95(durations: list[float]) -> float:
    ordered = sorted(durations)
    return ordered[max(0, int(len(ordered) * 0.95) - 1)]


class TestQaPerformance:
    def test_1mb_qa_chunking_p95_under_threshold(self):
        text = _make_qa_text(1_000_000)
        assert len(text) == 1_000_000
        cfg = ChunkConfig("qa", 1200, 0, 2400)
        threshold = 1.5
        durations: list[float] = []
        chunks: list[dict] = []
        for _ in range(5):
            started = time.perf_counter()
            chunks = split_qa(text, cfg)
            elapsed = time.perf_counter() - started
            durations.append(elapsed)
            assert elapsed < threshold, (
                f"1 MB QA 切块耗时 {elapsed:.3f}s ≥ {threshold}s（旧 O(Q×A) 约 16 s）"
            )
        assert _p95(durations) < threshold, f"1 MB QA p95={_p95(durations):.3f}s"
        assert len(chunks) >= 9000, f"1 MB QA 应产出约 9.8k 对，实际 {len(chunks)}"
        for ch in chunks:
            s, e = ch["metadata"]["start_pos"], ch["metadata"]["end_pos"]
            assert text[s:e] == ch["text"], "QA 块偏移必须精确对应源文"
        # 确定性：同一输入再次切块逐字一致。
        assert split_qa(text, cfg) == chunks


class TestLexicalHashHardBound:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("text", "cap"),
        [
            ("A" * 800, 300),  # 少句分支（1 句）必须硬切
            ("短文本。" * 100, 300),  # 短文本分支（400 字 < 500，> 300）
            (("很长的第一句话" * 40 + "。") + ("很长的第二句话" * 40 + "。"), 300),
        ],
    )
    async def test_lexical_hash_chunks_never_exceed_configured_size(self, text, cap):
        chunker = SemanticChunker(chunk_max_chars=cap)
        chunks = await chunker.split_text(text)
        assert len(chunks) >= 2
        assert all(len(c["text"]) <= cap for c in chunks)
        assert "".join(c["text"] for c in chunks) == text
        for ch in chunks:
            s, e = ch["metadata"]["start_pos"], ch["metadata"]["end_pos"]
            assert text[s:e] == ch["text"]
        assert await chunker.split_text(text) == chunks

    @pytest.mark.asyncio
    async def test_lexical_hash_vectorize_failure_fallback_is_bounded(self):
        def boom(_window):
            raise RuntimeError("vectorize down")

        text = "".join(f"这是第{i}句普通的说明文字。" for i in range(60))
        chunker = SemanticChunker(chunk_max_chars=300, vectorize=boom)
        chunks = await chunker.split_text(text)
        assert len(chunks) >= 2
        assert all(len(c["text"]) <= 300 for c in chunks)
        assert "".join(c["text"] for c in chunks) == text
        for ch in chunks:
            s, e = ch["metadata"]["start_pos"], ch["metadata"]["end_pos"]
            assert text[s:e] == ch["text"]

    @pytest.mark.asyncio
    async def test_lexical_hash_window_budget_fallback_is_bounded(self):
        text = "".join(f"第{i}句说明文字。" for i in range(130))
        chunker = SemanticChunker(chunk_max_chars=300)
        chunks = await chunker.split_text(text)
        assert len(chunks) >= 2
        assert all(len(c["text"]) <= 300 for c in chunks)
        assert "".join(c["text"] for c in chunks) == text
        for ch in chunks:
            s, e = ch["metadata"]["start_pos"], ch["metadata"]["end_pos"]
            assert text[s:e] == ch["text"]

    def test_tail_merge_cannot_break_hard_cap(self):
        chunker = SemanticChunker(chunk_max_chars=300)
        chunks = [
            {"text": "A" * 260, "metadata": {"_partition": 0, "start_pos": 0, "end_pos": 260}},
            {"text": "B" * 100, "metadata": {"_partition": 0, "start_pos": 260, "end_pos": 360}},
        ]
        out = chunker._merge_small_tails(chunks)
        assert len(out) == 2, "合并后超过 chunk_max_chars 的尾块不得并入前块"
        assert all(len(c["text"]) <= 300 for c in out)
        # 未超限的同分区小尾块仍按旧行为合并。
        small = [
            {"text": "A" * 250, "metadata": {"_partition": 0, "start_pos": 0, "end_pos": 250}},
            {"text": "短尾块", "metadata": {"_partition": 0, "start_pos": 250, "end_pos": 253}},
        ]
        merged = chunker._merge_small_tails(small)
        assert len(merged) == 1 and merged[0]["text"].endswith("短尾块")

    @pytest.mark.asyncio
    async def test_default_1200_legacy_paths_unchanged(self):
        # 未超过默认 1200 上限的短文本/少句路径保持旧输出（单块原文）。
        short = "短文本。" * 50
        assert await SemanticChunker().split_text(short) == [
            {
                "text": short,
                "metadata": {
                    "index": 0,
                    "section_title": None,
                    "start_pos": 0,
                    "end_pos": len(short),
                },
            }
        ]
        few = "A" * 800
        chunks = await SemanticChunker().split_text(few)
        assert len(chunks) == 1 and chunks[0]["text"] == few
        # 窗口预算回退且两半都在 1200 内时保留旧二分行为。
        text = "".join(f"第{i}句说明文字。" for i in range(130))
        old_style = await SemanticChunker().split_text(text)
        assert len(old_style) == 2
        assert all(len(c["text"]) <= 1200 for c in old_style)


class TestLexicalHashOverlap:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("text", "size", "overlap"),
        [
            ("A" * 800, 300, 50),
            ("短文本。" * 100, 300, 50),
        ],
    )
    async def test_parser_lexical_hash_bounded_and_preserves_exact_overlap(
        self, monkeypatch, text, size, overlap
    ):
        parser = DocumentParser()
        monkeypatch.setattr(parser, "_generate_summary", AsyncMock(return_value=""))
        cfg = ChunkConfig("lexical_hash", size, overlap, 2400)
        chunks = await parser._create_contextual_chunks(text, chunk_config=cfg)
        assert len(chunks) >= 2
        assert all(len(c["original_text"]) <= size for c in chunks)
        for ch in chunks:
            assert text[ch["start_pos"] : ch["end_pos"]] == ch["original_text"]
        overlaps = []
        for prev, nxt in zip(chunks, chunks[1:], strict=False):
            k = prev["end_pos"] - nxt["start_pos"]
            overlaps.append(k)
            assert k == overlap, f"相邻块必须精确重叠 {overlap} 字符，实际 {k}"
            assert prev["original_text"][-overlap:] == nxt["original_text"][:overlap]
        assert overlaps, "至少应有一对相邻重叠块"


class TestOtherStrategiesUnaffected:
    def test_fixed_clause_parent_child_contracts_unchanged(self):
        text = "".join(
            f"第{i}条 数据安全规定内容，本条包含若干要求与说明，适用于全体员工及部门。\n"
            for i in range(1, 40)
        )
        fixed = chunk_text_with_config(text, ChunkConfig("fixed", 200, 40, 2400))
        assert fixed and all(len(c["text"]) <= 200 for c in fixed)
        assert all(
            text[c["metadata"]["start_pos"] : c["metadata"]["end_pos"]] == c["text"] for c in fixed
        )
        for prev, nxt in zip(fixed, fixed[1:], strict=False):
            assert prev["text"][-40:] == nxt["text"][:40]

        clause = chunk_text_with_config(text, ChunkConfig("clause", 200, 40, 2400))
        assert clause and all(len(c["text"]) <= 200 for c in clause)
        assert all(
            text[c["metadata"]["start_pos"] : c["metadata"]["end_pos"]] == c["text"] for c in clause
        )

        pc = chunk_text_with_config(text, ChunkConfig("parent_child", 200, 40, 800))
        assert pc
        parents = [c for c in pc if c["metadata"]["role"] == "parent"]
        children = [c for c in pc if c["metadata"]["role"] == "child"]
        assert parents and children
        assert all(len(c["text"]) <= 800 for c in parents)
        assert all(len(c["text"]) <= 200 for c in children)
        assert all(
            text[c["metadata"]["start_pos"] : c["metadata"]["end_pos"]] == c["text"] for c in pc
        )
