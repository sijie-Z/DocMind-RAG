"""批次八十七：切块性能与 ``lexical_hash`` 硬上限回归测试。

判别点（修复前/变异后必须 RED）：

- **QA O(N²)**（``app/rag/chunking.py::_parse_marked_qa``）：旧实现在每个 Q
  标记上执行 ``any(start <= am.start() < end for am in a_markers)``，复杂度
  O(Q×A)（1 MB QA 文本约 8–16 s）。用 1 MB / 200 KB 的相对缩放比（< 8x；
  线性期望 ~5x，旧实现 ~25x）判别，避免宿主争用下绝对墙钟阈值抖动误报。
- **超长块切片 O(N²)**（``app/services/semantic_chunker.py::_split_overlong_with_spans``）：
  旧实现每片执行 ``remaining = remaining[cut:]`` 复制剩余全文，整体 O(N²)；
  大块无断点/纯空白输入需同时满足宽松的 5 s 绝对上限与 1 MB / 200 KB
  缩放比 < 12x（线性 ~5–6x，旧实现 ~17–23x）。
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
from app.services.semantic_chunker import SemanticChunker, _split_overlong_with_spans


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


def _time_split_overlong(text: str, limit: int) -> float:
    started = time.perf_counter()
    _split_overlong_with_spans(text, limit)
    return time.perf_counter() - started


class TestQaPerformance:
    def test_1mb_qa_chunking_scales_linearly_vs_200kb(self):
        small_text = _make_qa_text(200_000)
        large_text = _make_qa_text(1_000_000)
        assert len(small_text) == 200_000
        assert len(large_text) == 1_000_000
        cfg = ChunkConfig("qa", 1200, 0, 2400)
        small_times: list[float] = []
        large_times: list[float] = []
        first_large: list[dict] | None = None
        for _ in range(3):
            started = time.perf_counter()
            split_qa(small_text, cfg)
            small_t = time.perf_counter() - started
            started = time.perf_counter()
            large_chunks = split_qa(large_text, cfg)
            large_t = time.perf_counter() - started
            small_times.append(small_t)
            large_times.append(large_t)
            if first_large is None:
                first_large = large_chunks
            else:
                assert large_chunks == first_large, "QA 切块必须确定性"
        # 两边各取多次最小值：宿主瞬时争用只抬高个别采样，不扭曲线性缩放比。
        small_best = min(small_times)
        large_best = min(large_times)
        ratio = large_best / max(small_best, 1e-9)
        assert ratio < 8.0, (
            f"1MB/200KB QA 缩放比 {ratio:.2f}x ≥ 8x（线性期望 ~5x；旧 O(Q×A) ~25x）；"
            f"small={small_best:.4f}s large={large_best:.4f}s"
        )
        assert first_large is not None and len(first_large) >= 9000, (
            f"1 MB QA 应产出约 9.8k 对，实际 {len(first_large) if first_large else 0}"
        )
        for ch in first_large:
            s, e = ch["metadata"]["start_pos"], ch["metadata"]["end_pos"]
            assert large_text[s:e] == ch["text"], "QA 块偏移必须精确对应源文"


class TestSplitOverlongPerformance:
    def test_large_unbroken_and_whitespace_input_is_linear(self):
        limit = 50
        for label, char in (("unbroken", "A"), ("whitespace", " ")):
            small = char * 200_000
            large = char * 1_000_000
            # 两边交替采样、各取最小值，过滤宿主争用造成的单次调度抖动。
            small_times: list[float] = []
            large_times: list[float] = []
            for _ in range(3):
                small_times.append(_time_split_overlong(small, limit))
                large_times.append(_time_split_overlong(large, limit))
            small_best = min(small_times)
            large_best = min(large_times)
            ratio = large_best / max(small_best, 1e-9)
            assert large_best < 5.0, (
                f"1 MB {label} _split_overlong_with_spans 耗时 {large_best:.3f}s ≥ 5.0s"
            )
            assert ratio < 12.0, (
                f"{label} 1MB/200KB 缩放比 {ratio:.2f}x ≥ 12x"
                f"（线性 ~5–6x；旧 O(N²) ~17–23x）；small={small_best:.4f}s large={large_best:.4f}s"
            )
            pieces = _split_overlong_with_spans(large, limit)
            assert "".join(piece for piece, _s, _e in pieces) == large
            assert all(0 < len(piece) <= limit for piece, _s, _e in pieces)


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
