"""批次八十四：切块策略判别测试（fixed/clause/qa/parent_child/默认兼容）。

变异点（必须 RED）：
- fixed 忽略 overlap（step=size）→ Overlap 断言红；
- overlap >= chunk_size 不被拒绝 → 校验用例红；
- qa 错切（把多对并成一块 / 忽略问答题 / 不识别 FAQ / 无模式不回退）→ QA 用例红；
- parent_child 子块越出父块范围 / 父块超 parent_chunk_size / 角色缺失 → 结构用例红；
- 默认配置不再走 lexical_hash → 默认兼容用例红。
"""

from __future__ import annotations

import time
from unittest.mock import AsyncMock

import pytest

from app.rag.chunk_config import ChunkConfig, validate_chunk_config
from app.rag.chunking import (
    chunk_text_with_config,
    split_clause,
    split_fixed,
    split_parent_child,
    split_qa,
)
from app.services.document_parser import DocumentParser


def _long_text(paragraphs: int = 30) -> str:
    return "".join(
        f"第{i}段内容：数据安全管理制度条款正文，规定数据分类分级与访问审批要求。\n"
        for i in range(paragraphs)
    )


class TestFixedChunking:
    def test_fixed_respects_size_and_exact_overlap(self):
        text = _long_text(30)
        cfg = ChunkConfig("fixed", 300, 60, 2400)
        chunks = split_fixed(text, cfg)
        assert len(chunks) >= 2
        assert all(len(c["text"]) <= 300 for c in chunks)
        assert all(c["metadata"]["type"] == "fixed_chunk" for c in chunks)
        for prev, nxt in zip(chunks, chunks[1:], strict=False):
            assert len(prev["text"]) >= 60
            assert prev["text"][-60:] == nxt["text"][:60], (
                "相邻 fixed 块必须精确重叠 chunk_overlap 个字符"
            )
            assert nxt["metadata"]["start_pos"] == prev["metadata"]["end_pos"] - 60
        for ch in chunks:
            s, e = ch["metadata"]["start_pos"], ch["metadata"]["end_pos"]
            assert text[s:e] == ch["text"]
        # 确定性：相同输入 + 相同配置逐字一致。
        assert split_fixed(text, cfg) == chunks

    def test_fixed_zero_overlap_has_no_duplicate_boundary(self):
        text = _long_text(20)
        cfg = ChunkConfig("fixed", 250, 0, 2400)
        chunks = split_fixed(text, cfg)
        assert len(chunks) >= 2
        for prev, nxt in zip(chunks, chunks[1:], strict=False):
            assert nxt["metadata"]["start_pos"] >= prev["metadata"]["end_pos"]
        assert chunks[0]["text"][:10] != chunks[1]["text"][:10]

    def test_overlap_equal_to_size_rejected(self):
        with pytest.raises(ValueError):
            validate_chunk_config(strategy="fixed", chunk_size=300, chunk_overlap=300)
        with pytest.raises(ValueError):
            validate_chunk_config(strategy="fixed", chunk_size=300, chunk_overlap=301)

    def test_fixed_whitespace_only_slices_skip_without_partial_overlap(self):
        text = "A" * 100 + " " * 120 + "B" * 100
        cfg = ChunkConfig("fixed", 100, 60, 2400)
        chunks = split_fixed(text, cfg)
        assert chunks and all(c["text"].strip() for c in chunks)
        assert all(len(c["text"]) <= 100 for c in chunks)
        for prev, nxt in zip(chunks, chunks[1:], strict=False):
            if nxt["metadata"]["start_pos"] < prev["metadata"]["end_pos"]:
                # 重叠时必须是精确配置的 overlap，不允许"部分重叠"。
                assert nxt["metadata"]["start_pos"] == prev["metadata"]["end_pos"] - 60
                assert prev["text"][-60:] == nxt["text"][:60]
            else:
                assert nxt["metadata"]["start_pos"] >= prev["metadata"]["end_pos"]
        assert split_fixed(" " * 500, cfg) == []

    def test_short_text_single_chunk(self):
        cfg = ChunkConfig("fixed", 300, 60, 2400)
        chunks = split_fixed("短文本。", cfg)
        assert len(chunks) == 1
        assert chunks[0]["metadata"]["start_pos"] == 0
        assert chunks[0]["metadata"]["end_pos"] == len("短文本。")


class TestClauseChunking:
    def _clause_text(self) -> str:
        return (
            "第一条 总则\n"
            + "为规范数据安全管理，保障数据全生命周期安全，依据法律法规制定本制度。" * 8
            + "\n第二条 数据分级\n"
            + "公司数据分为公开、内部、机密三级，不同等级对应不同审批流程。" * 8
            + "\n第三条 附则\n本制度自发布之日起施行。"
        )

    def test_clause_partitions_bounded_and_overlapped_when_split(self):
        text = self._clause_text()
        cfg = ChunkConfig("clause", 200, 40, 2400)
        chunks = split_clause(text, cfg)
        assert len(chunks) >= 3
        assert all(len(c["text"]) <= 200 for c in chunks)
        assert all(c["metadata"]["type"] == "clause_chunk" for c in chunks)
        for ch in chunks:
            s, e = ch["metadata"]["start_pos"], ch["metadata"]["end_pos"]
            assert text[s:e] == ch["text"]
        # 最后一条短条款完整保留且标题被识别。
        final = [c for c in chunks if "第三条" in c["text"]]
        assert final and "第三条" in (final[0]["metadata"]["section_title"] or "")
        # 超长条款被拆分后，相邻同标题块有 40 字重叠。
        overlapped = [
            (prev, nxt)
            for prev, nxt in zip(chunks, chunks[1:], strict=False)
            if prev["metadata"]["section_title"] == nxt["metadata"]["section_title"]
            and nxt["metadata"]["start_pos"] < prev["metadata"]["end_pos"]
        ]
        assert overlapped, "超长条款拆分必须产生重叠块"
        for prev, nxt in overlapped:
            assert prev["metadata"]["end_pos"] - nxt["metadata"]["start_pos"] == 40
            assert prev["text"][-40:] == nxt["text"][:40]
        assert split_clause(text, cfg) == chunks

    def test_clause_section_titles_assigned(self):
        text = self._clause_text()
        cfg = ChunkConfig("clause", 200, 40, 2400)
        chunks = split_clause(text, cfg)
        clause2 = [c for c in chunks if "数据分为" in c["text"] or c["text"].startswith("第二条")]
        assert clause2
        assert any("第二条" in (c["metadata"]["section_title"] or "") for c in clause2)


class TestQaChunking:
    def test_qa_markers_q_colon_a_colon(self):
        text = (
            "常见问题\n"
            "Q1: 什么是数据分级？\nA1: 数据分为公开、内部、机密三级。\n"
            "Q2: 谁负责安全？\nA2: 信息安全部负责监督检查。\n"
            "Q3: 多久演练一次？\nA3: 每年至少组织一次应急演练。"
        )
        cfg = ChunkConfig("qa", 600, 0, 2400)
        chunks = split_qa(text, cfg)
        pairs = [c for c in chunks if c["metadata"]["type"] == "qa_pair"]
        assert len(pairs) == 3
        assert "Q1" in pairs[0]["text"] and "A1" in pairs[0]["text"]
        assert "Q2" not in pairs[0]["text"]
        assert "Q2" in pairs[1]["text"] and "Q3" not in pairs[1]["text"]
        assert "Q3" in pairs[2]["text"]
        for ch in pairs:
            s, e = ch["metadata"]["start_pos"], ch["metadata"]["end_pos"]
            assert text[s:e] == ch["text"]

    def test_qa_markers_chinese_wen_da(self):
        text = (
            "问：什么是保密数据？\n答：需要加密存储并限制访问的数据。\n"
            "问：如何申请访问？\n答：在系统提交审批流程并经负责人确认。"
        )
        cfg = ChunkConfig("qa", 600, 0, 2400)
        chunks = split_qa(text, cfg)
        pairs = [c for c in chunks if c["metadata"]["type"] == "qa_pair"]
        assert len(pairs) == 2
        assert pairs[0]["text"].startswith("问：什么是保密数据？")
        assert "答：需要加密存储" in pairs[0]["text"]
        assert "如何申请访问" in pairs[1]["text"]
        assert "如何申请访问" not in pairs[0]["text"]

    def test_qa_faq_block_without_q_a_markers(self):
        text = (
            "FAQ\n"
            "1. 什么是数据分级？\n数据分为公开、内部、机密三级。\n"
            "2. 数据多久备份一次？\n每天进行一次增量备份。"
        )
        cfg = ChunkConfig("qa", 600, 0, 2400)
        chunks = split_qa(text, cfg)
        pairs = [c for c in chunks if c["metadata"]["type"] == "qa_pair"]
        assert len(pairs) == 2
        assert "什么是数据分级" in pairs[0]["text"] and "三级" in pairs[0]["text"]
        assert "多久备份" in pairs[1]["text"] and "增量备份" in pairs[1]["text"]

    def test_qa_compact_single_line_inline_pairs(self):
        text = "Q1: 问题一？ A1: 答案一。 Q2: 问题二？ A2: 答案二。"
        cfg = ChunkConfig("qa", 600, 0, 2400)
        chunks = split_qa(text, cfg)
        pairs = [c for c in chunks if c["metadata"]["type"] == "qa_pair"]
        assert len(pairs) == 2
        assert "Q1" in pairs[0]["text"] and "A1" in pairs[0]["text"]
        assert "Q2" not in pairs[0]["text"]
        assert "Q2" in pairs[1]["text"] and "A2" in pairs[1]["text"]
        assert "Q1" not in pairs[1]["text"]
        assert pairs[0]["metadata"]["end_pos"] <= pairs[1]["metadata"]["start_pos"]
        for ch in pairs:
            s, e = ch["metadata"]["start_pos"], ch["metadata"]["end_pos"]
            assert text[s:e] == ch["text"]

    def test_qa_compact_chinese_single_line_without_spaces(self):
        text = "问：什么是数据分级？答：数据分为公开、内部、机密三级。"
        cfg = ChunkConfig("qa", 600, 0, 2400)
        chunks = split_qa(text, cfg)
        pairs = [c for c in chunks if c["metadata"]["type"] == "qa_pair"]
        assert len(pairs) == 1
        assert pairs[0]["text"] == text
        assert pairs[0]["metadata"]["type"] == "qa_pair"

    def test_qa_falls_back_to_clause_without_pattern(self):
        text = "第一条 总则\n本制度适用于公司全体员工。\n第二条 附则\n本制度自发布之日起施行。"
        cfg = ChunkConfig("qa", 300, 0, 2400)
        qa_chunks = split_qa(text, cfg)
        clause_chunks = split_clause(text, cfg)
        assert qa_chunks == clause_chunks
        assert all(c["metadata"]["type"] == "clause_chunk" for c in qa_chunks)

    def test_qa_oversized_pair_split_with_overlap(self):
        answer = "答：" + "这是一段很长的回答内容，用于验证超长问答对被拆分且保留重叠。" * 12
        text = f"Q: 请解释制度？\n{answer}"
        cfg = ChunkConfig("qa", 200, 30, 2400)
        chunks = split_qa(text, cfg)
        pairs = [c for c in chunks if c["metadata"]["type"] == "qa_pair"]
        assert len(pairs) >= 2
        assert all(len(c["text"]) <= 200 for c in pairs)
        for prev, nxt in zip(pairs, pairs[1:], strict=False):
            assert prev["text"][-30:] == nxt["text"][:30]
            assert nxt["metadata"]["start_pos"] == prev["metadata"]["end_pos"] - 30


class TestParentChildChunking:
    def test_parent_child_structure_bounds_and_roles(self):
        text = _long_text(60)
        cfg = ChunkConfig("parent_child", 300, 50, 1200)
        chunks = split_parent_child(text, cfg)
        parents = [c for c in chunks if c["metadata"]["role"] == "parent"]
        children = [c for c in chunks if c["metadata"]["role"] == "child"]
        assert len(parents) >= 2 and len(children) >= len(parents)
        assert all(len(p["text"]) <= 1200 for p in parents)
        assert all(len(c["text"]) <= 300 for c in children)
        assert sum(
            1 for c in children if c["metadata"].get("parent_chunk_index") is not None
        ) == len(children)
        for parent in parents:
            ps, pe = parent["metadata"]["start_pos"], parent["metadata"]["end_pos"]
            assert text[ps:pe] == parent["text"]
            assert parent["metadata"]["type"] == "parent_child_parent"
        for child in children:
            parent_index = child["metadata"]["parent_chunk_index"]
            assert chunks[parent_index] is not None
            assert chunks[parent_index]["metadata"]["role"] == "parent"
            parent = chunks[parent_index]
            cs, ce = child["metadata"]["start_pos"], child["metadata"]["end_pos"]
            assert parent["metadata"]["start_pos"] <= cs < ce <= parent["metadata"]["end_pos"], (
                "子块范围必须完全落在其父块范围内"
            )
            assert text[cs:ce] == child["text"]
            assert child["metadata"]["type"] == "parent_child_child"
        # 同一父块下的相邻子块保留 overlap。
        for parent in parents:
            idx = chunks.index(parent)
            kids = [c for c in children if c["metadata"]["parent_chunk_index"] == idx]
            for prev, nxt in zip(kids, kids[1:], strict=False):
                assert prev["text"][-50:] == nxt["text"][:50]
        assert split_parent_child(text, cfg) == chunks

    @pytest.mark.asyncio
    async def test_parser_emits_roles_and_stable_chunk_indices(self, monkeypatch):
        parser = DocumentParser()
        monkeypatch.setattr(parser, "_generate_summary", AsyncMock(return_value=""))
        text = _long_text(60)
        cfg = validate_chunk_config(
            strategy="parent_child", chunk_size=300, chunk_overlap=50, parent_chunk_size=1200
        )
        chunks = await parser._create_contextual_chunks(text, chunk_config=cfg)
        assert len(chunks) > 2
        assert [c["chunk_index"] for c in chunks] == list(range(len(chunks)))
        roles = [c["role"] for c in chunks]
        assert roles[0] == "parent" and "child" in roles
        for ch in chunks:
            assert ch["metadata"]["chunk_strategy"] == "parent_child"
            assert ch["text_provenance"] == "parser_original"
            assert text[ch["start_pos"] : ch["end_pos"]] == ch["original_text"]
            if ch["role"] == "parent":
                assert ch["metadata"]["type"] == "parent_child_parent"
                assert ch["metadata"].get("role") == "parent"
            else:
                parent_index = ch["parent_chunk_index"]
                assert chunks[parent_index]["chunk_index"] == parent_index
                assert chunks[parent_index]["role"] == "parent"
                assert ch["metadata"]["parent_chunk_index"] == parent_index
        again = await parser._create_contextual_chunks(text, chunk_config=cfg)
        assert [(c["role"], c["original_text"], c["start_pos"], c["end_pos"]) for c in chunks] == [
            (c["role"], c["original_text"], c["start_pos"], c["end_pos"]) for c in again
        ]


class TestDefaultCompatibility:
    @pytest.mark.asyncio
    async def test_default_config_matches_legacy_semantic_chunker(self, monkeypatch):
        parser = DocumentParser()
        monkeypatch.setattr(parser, "_generate_summary", AsyncMock(return_value=""))
        text = (
            "第一条 总则\n" + "为规范数据安全管理，保障数据全生命周期安全。" * 20 + "\n"
            "第二条 附则\n本制度自发布之日起施行。"
        )
        default_chunks = await parser._create_contextual_chunks(text)
        explicit = await parser._create_contextual_chunks(
            text, chunk_config=ChunkConfig("lexical_hash", 1200, 0, 2400)
        )
        assert [(c["original_text"], c["start_pos"], c["end_pos"]) for c in default_chunks] == [
            (c["original_text"], c["start_pos"], c["end_pos"]) for c in explicit
        ]
        assert all(c["metadata"]["type"] == "contextual_semantic_split" for c in default_chunks)

    def test_chunk_text_with_config_returns_none_for_lexical_hash(self):
        assert chunk_text_with_config("文本", ChunkConfig("lexical_hash", 1200, 0, 2400)) is None

    @pytest.mark.asyncio
    async def test_lexical_hash_honors_configured_overlap(self, monkeypatch):
        parser = DocumentParser()
        monkeypatch.setattr(parser, "_generate_summary", AsyncMock(return_value=""))
        text = "".join(
            f"第{i}条 数据安全规定内容，本条包含若干要求与说明，适用于全体员工及部门。"
            f"各部门应按期完成自查并提交报告。\n"
            for i in range(12)
        )
        cfg = ChunkConfig("lexical_hash", 220, 40, 2400)
        chunks = await parser._create_contextual_chunks(text, chunk_config=cfg)
        assert len(chunks) >= 2
        assert all(len(c["original_text"]) <= 220 for c in chunks)
        assert all(c["metadata"]["chunk_strategy"] == "lexical_hash" for c in chunks)
        overlaps = []
        for prev, nxt in zip(chunks, chunks[1:], strict=False):
            k = prev["end_pos"] - nxt["start_pos"]
            overlaps.append(k)
            if k > 0:
                assert k <= 40
                assert prev["original_text"][-k:] == nxt["original_text"][:k]
        assert any(k > 0 for k in overlaps), "lexical_hash 配置的 chunk_overlap 不得被忽略"


class TestPerformance:
    def test_1mb_fixed_and_parent_child_chunking_p95_reasonable(self):
        unit = "第一条 总则\n为规范数据安全管理，保障数据全生命周期安全，依据法律法规制定本制度。\n"
        text = (unit * (1_050_000 // len(unit) + 1))[:1_050_000]
        assert len(text) >= 1_000_000

        def p95(durations: list[float]) -> float:
            ordered = sorted(durations)
            return ordered[max(0, int(len(ordered) * 0.95) - 1)]

        fixed_cfg = ChunkConfig("fixed", 1200, 100, 2400)
        fixed_durations: list[float] = []
        chunks_count = 0
        for _ in range(5):
            started = time.perf_counter()
            chunks = split_fixed(text, fixed_cfg)
            fixed_durations.append(time.perf_counter() - started)
            chunks_count = len(chunks)
        assert chunks_count > 700
        assert p95(fixed_durations) < 2.0, f"1MB fixed p95={p95(fixed_durations):.3f}s"

        pc_cfg = ChunkConfig("parent_child", 600, 50, 2400)
        pc_durations: list[float] = []
        for _ in range(3):
            started = time.perf_counter()
            pc_chunks = split_parent_child(text, pc_cfg)
            pc_durations.append(time.perf_counter() - started)
        assert len(pc_chunks) > 1000
        assert p95(pc_durations) < 3.0, f"1MB parent_child p95={p95(pc_durations):.3f}s"
