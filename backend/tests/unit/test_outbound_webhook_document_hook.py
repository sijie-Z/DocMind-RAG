"""文档处理终态失败 → 出站 webhook 入队的接线与隔离测试（批次四十四）。

钉住 ``DocumentProcessor._mark_failed`` 的行为边界：

- 只有**首次**真正落入 Document FAILED 终态才入队一次；
- 成功路径（``_mark_success`` / ``process`` 成功）从不入队；
- 同一 job 的重复终态处理（consumer 重投/重试）不重复入队；
- 重建失败但保留旧版 INDEXED（``preserve_indexed``）不入队；
- 入队异常只记日志，绝不改变文档/任务状态、绝不向调用方抛出；
- 入队参数只带 document_id/job_id/稳定 error_code（不含异常原文/路径）。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.worker.doc_processor as dp_mod
from app.models.knowledge_job import KnowledgeJobStatus
from app.services.index_progress import IndexErrorCode
from app.worker.doc_processor import DocumentProcessor


class _Result:
    def __init__(self, rowcount: int = 1) -> None:
        self.rowcount = rowcount


class _Session:
    def __init__(self, job, rowcount: int = 1) -> None:
        self.job = job
        self.rowcount = rowcount
        self.commits = 0
        self.executed: list[object] = []

    async def get(self, _model, _pk):
        return self.job

    async def execute(self, stmt):
        self.executed.append(stmt)
        return _Result(self.rowcount)

    async def commit(self) -> None:
        self.commits += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


def _factory(job, *, rowcount: int = 1):
    """每个 ``AsyncSessionLocal()`` 返回新假 session；共享同一 job 替身。"""
    sessions: list[_Session] = []

    def _make():
        session = _Session(job, rowcount)
        sessions.append(session)
        return session

    return _make, sessions


def _patch(monkeypatch, job, *, rowcount: int = 1):
    factory, sessions = _factory(job, rowcount=rowcount)
    monkeypatch.setattr(dp_mod, "AsyncSessionLocal", factory)
    enqueue = AsyncMock(return_value=1)
    monkeypatch.setattr(dp_mod, "enqueue_document_processing_failure", enqueue)
    return sessions, enqueue


def _job(**overrides):
    fields = {
        "id": 7,
        "status": KnowledgeJobStatus.PROCESSING,
        "finished_at": None,
        "error_message": None,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


@pytest.mark.asyncio
async def test_first_terminal_failure_enqueues_once_with_stable_error_code(monkeypatch):
    sessions, enqueue = _patch(monkeypatch, _job())
    dp_mod._set_error_code(IndexErrorCode.PARSE_FAILED)

    await DocumentProcessor()._mark_failed("doc-1", "原始异常文本 /secret/path", job_id=7)

    enqueue.assert_awaited_once()
    assert enqueue.await_args.args[0] == "doc-1"
    assert enqueue.await_args.kwargs == {"job_id": 7, "error_code": "PARSE_FAILED"}
    # 文档与 job 的终态写入都已提交（入队是提交之后的旁路动作）。
    assert sum(session.commits for session in sessions) == 2
    executed = [stmt for session in sessions for stmt in session.executed]
    assert len(executed) == 2
    # 入队参数绝不携带异常原文：只有稳定码。
    assert "原始异常文本" not in str(enqueue.await_args.kwargs)


@pytest.mark.asyncio
async def test_duplicate_terminal_processing_does_not_enqueue_again(monkeypatch):
    """consumer 重投/重试把 job 重置为 PROCESSING，但 finished_at 仍保留：
    同一 job 的第二次失败是重复终态处理，不得重复外发。"""
    job = _job(status=KnowledgeJobStatus.PROCESSING, finished_at="2026-12-04T00:00:00Z")
    sessions, enqueue = _patch(monkeypatch, job)

    await DocumentProcessor()._mark_failed("doc-1", "boom", job_id=7)

    enqueue.assert_not_awaited()
    # 状态写入仍照常发生（事件去重不得影响文档/job 的 FAILED 收敛）。
    assert sum(session.commits for session in sessions) == 2


@pytest.mark.asyncio
async def test_concurrent_job_success_suppresses_event(monkeypatch):
    job = _job(status=KnowledgeJobStatus.SUCCESS, finished_at="2026-12-04T00:00:00Z")
    sessions, enqueue = _patch(monkeypatch, job)

    await DocumentProcessor()._mark_failed("doc-1", "late failure", job_id=7)

    enqueue.assert_not_awaited()
    assert sum(session.commits for session in sessions) == 2


@pytest.mark.asyncio
async def test_document_not_marked_failed_does_not_enqueue(monkeypatch):
    """文档已是 INDEXED（并发成功）或不存在：条件写入未生效，不得外发失败事件。"""
    sessions, enqueue = _patch(monkeypatch, _job(), rowcount=0)

    await DocumentProcessor()._mark_failed("doc-1", "late failure", job_id=7)

    enqueue.assert_not_awaited()
    assert sum(session.commits for session in sessions) == 2


@pytest.mark.asyncio
async def test_preserve_indexed_rebuild_failure_does_not_enqueue(monkeypatch):
    sessions, enqueue = _patch(monkeypatch, _job())

    await DocumentProcessor()._mark_failed(
        "doc-1", "rebuild failed", job_id=7, preserve_indexed=True
    )

    enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_mark_success_never_enqueues(monkeypatch):
    sessions, enqueue = _patch(monkeypatch, _job())
    chunks = [{"chunk_text": "hello", "chunk_index": 0, "chunk_length": 5}]

    await DocumentProcessor()._mark_success("doc-1", chunks, job_id=7)

    enqueue.assert_not_awaited()
    assert sum(session.commits for session in sessions) == 1


@pytest.mark.asyncio
async def test_process_success_path_never_enqueues(monkeypatch):
    """成功流水线不触碰 FAILED 终态路径，因此绝不会入队失败事件。"""
    processor = DocumentProcessor()
    _, enqueue = _patch(monkeypatch, _job())

    async def fake_lock(_document_id):
        return True

    async def fake_load(_document_id, _job_id):
        return SimpleNamespace(file_path="f.pdf", organization_id=1, id="doc-1")

    async def fake_parse(_file_path, _organization_id, parse_profile=None):
        return {
            "chunks": [
                {"chunk_text": "hi", "chunk_index": 0, "chunk_length": 2, "metadata": {}}
            ]
        }

    async def fake_embeddings(texts):
        return [[1.0]] * len(texts)

    async def fake_noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(processor, "_acquire_processing_lock", fake_lock)
    monkeypatch.setattr(processor, "_release_processing_lock", fake_noop)
    monkeypatch.setattr(processor, "_load_and_mark_parsing", fake_load)
    monkeypatch.setattr(processor.parser, "parse_document", fake_parse)
    monkeypatch.setattr(processor, "_get_embeddings", fake_embeddings)
    monkeypatch.setattr(processor, "_replace_document_state", fake_noop)
    monkeypatch.setattr(processor, "_mark_success", fake_noop)
    monkeypatch.setattr(processor, "_extract_graph_safely", fake_noop)

    assert await processor.process("doc-1", 7) is True
    enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_failure_path_enqueues_exactly_once(monkeypatch):
    """端到端接线：parser 抛错 → process 返回 False → 真实 _mark_failed 入队一次。"""
    processor = DocumentProcessor()
    sessions, enqueue = _patch(monkeypatch, _job())
    dp_mod._set_error_code(IndexErrorCode.PARSE_FAILED)

    async def fake_lock(_document_id):
        return True

    async def fake_load(_document_id, _job_id):
        return SimpleNamespace(file_path="f.pdf", organization_id=1, id="doc-1")

    async def fake_release(_document_id):
        return None

    async def boom(_file_path, _organization_id, parse_profile=None):
        raise RuntimeError("parser exploded /secret/path")

    monkeypatch.setattr(processor, "_acquire_processing_lock", fake_lock)
    monkeypatch.setattr(processor, "_release_processing_lock", fake_release)
    monkeypatch.setattr(processor, "_load_and_mark_parsing", fake_load)
    monkeypatch.setattr(processor.parser, "parse_document", boom)

    assert await processor.process("doc-1", 7) is False
    enqueue.assert_awaited_once()
    assert enqueue.await_args.args[0] == "doc-1"
    assert enqueue.await_args.kwargs["job_id"] == 7
    assert enqueue.await_args.kwargs["error_code"] == "PARSE_FAILED"
    assert sum(session.commits for session in sessions) == 2


@pytest.mark.asyncio
async def test_enqueue_failure_is_isolated_from_terminal_state(monkeypatch):
    """出站入队抛错：只记日志，不改变文档/job 终态、不向调用方抛出。"""
    job = _job()
    factory, sessions = _factory(job)
    monkeypatch.setattr(dp_mod, "AsyncSessionLocal", factory)
    enqueue = AsyncMock(side_effect=RuntimeError("db down"))
    monkeypatch.setattr(dp_mod, "enqueue_document_processing_failure", enqueue)

    await DocumentProcessor()._mark_failed("doc-1", "boom", job_id=7)

    enqueue.assert_awaited_once()
    assert sum(session.commits for session in sessions) == 2
