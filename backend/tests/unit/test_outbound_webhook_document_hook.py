"""文档处理终态失败 → 出站 webhook 入队的接线与隔离测试（批次四十四）。

钉住 ``DocumentProcessor._mark_failed`` / ``process`` 的行为边界：

- 只有**文档首次真正落入 FAILED 终态**才入队一次（以文档终态转换为界）；
- 成功路径（``_mark_success`` / ``process`` 成功）从不入队；
- 重复终态处理（run 开始前 doc 已是 FAILED）不重复入队；
- preserve-INDEXED 失败不入队，且**不阻断**之后真正的 FAILED 转换
  （attempt 1 保留 INDEXED → attempt 2 真正失败 → 恰好一次入队）；
- 入队异常（含出站侧 DB 读取失败）只记日志，绝不改变文档/任务状态、
  绝不向调用方抛出；开关关闭时不打开任何出站 session、不做读取；
- 入队参数只带 document_id/job_id/稳定 error_code（不含异常原文/路径）。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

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
    """run 开始前 doc 已是 FAILED：重复终态处理不得再次外发。

    ``notify_failure=False`` 由 ``process`` 依据
    ``_document_failed_before_run`` 传入，对应 consumer 重投同一终态文档。
    """
    sessions, enqueue = _patch(monkeypatch, _job())

    await DocumentProcessor()._mark_failed("doc-1", "boom", job_id=7, notify_failure=False)

    enqueue.assert_not_awaited()
    # 状态写入仍照常发生（事件去重不得影响文档/job 的 FAILED 收敛）。
    assert sum(session.commits for session in sessions) == 2


@pytest.mark.asyncio
async def test_process_duplicate_terminal_failure_does_not_enqueue(monkeypatch):
    """process 层接线：load 标记 doc 运行前已是 FAILED → 不传通知。"""
    processor = DocumentProcessor()
    sessions, enqueue = _patch(monkeypatch, _job())

    async def fake_lock(_document_id):
        return None

    async def fake_load(_document_id, _job_id):
        return SimpleNamespace(
            file_path="f.pdf",
            organization_id=1,
            id="doc-1",
            _document_failed_before_run=True,
        )

    async def boom(_file_path, _organization_id, parse_profile=None):
        raise RuntimeError("still failing")

    monkeypatch.setattr(processor, "_acquire_processing_lock", fake_lock)
    monkeypatch.setattr(processor, "_release_processing_lock", fake_lock)
    monkeypatch.setattr(processor, "_load_and_mark_parsing", fake_load)
    monkeypatch.setattr(processor.parser, "parse_document", boom)

    assert await processor.process("doc-1", 7) is False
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
        return None

    async def fake_load(_document_id, _job_id):
        return SimpleNamespace(file_path="f.pdf", organization_id=1, id="doc-1")

    async def fake_parse(_file_path, _organization_id, parse_profile=None):
        return {
            "chunks": [{"chunk_text": "hi", "chunk_index": 0, "chunk_length": 2, "metadata": {}}]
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
        return None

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


@pytest.mark.asyncio
async def test_webhook_read_failure_does_not_escape_or_block_terminal_writes(monkeypatch):
    """开关开启时出站侧 DB 读取抛错：被 enqueue try/except 吞掉，终态写入已提交。"""
    import app.services.outbound_webhook_service as ow_mod
    from app.core.config import settings

    factory, sessions = _factory(_job())
    monkeypatch.setattr(dp_mod, "AsyncSessionLocal", factory)
    monkeypatch.setattr(settings, "OUTBOUND_WEBHOOKS_ENABLED", True)

    class _BoomCtx:
        async def __aenter__(self):
            raise RuntimeError("webhook read boom")

        async def __aexit__(self, *_exc):
            return False

    monkeypatch.setattr(ow_mod, "AsyncSessionLocal", lambda: _BoomCtx())

    # 不替换 enqueue：走真实函数，让其上方的 DB 读取抛错。
    await DocumentProcessor()._mark_failed("doc-1", "boom", job_id=7)

    assert sum(session.commits for session in sessions) == 2


@pytest.mark.asyncio
async def test_flag_off_skips_webhook_session_and_read(monkeypatch):
    """开关关闭：真实 enqueue 在打开任何出站 session / 读取前返回。"""
    import app.services.outbound_webhook_service as ow_mod
    from app.core.config import settings

    factory, sessions = _factory(_job())
    monkeypatch.setattr(dp_mod, "AsyncSessionLocal", factory)
    monkeypatch.setattr(settings, "OUTBOUND_WEBHOOKS_ENABLED", False)

    opened: list[bool] = []

    def _spy():
        opened.append(True)
        raise AssertionError("flag off must not open a webhook session")

    monkeypatch.setattr(ow_mod, "AsyncSessionLocal", _spy)

    await DocumentProcessor()._mark_failed("doc-1", "boom", job_id=7)

    assert opened == []
    assert sum(session.commits for session in sessions) == 2


# ── 精确回归：preserve-INDEXED 失败不能毒化后续真正的 FAILED 转换 ──────
@pytest.fixture
async def sqlite_env(monkeypatch):
    """真实 SQLite 内存库：让 _load_and_mark_parsing/_mark_failed 走真实状态机。"""
    import app.models  # noqa: F401 — 填充 Base.metadata
    from app.core.database import Base
    from app.models.document import Document, DocumentStatus, DocumentType
    from app.models.knowledge_job import KnowledgeProcessingJob
    from app.models.organization import Organization
    from app.models.user import User

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as db:
        db.add_all(
            [
                User(
                    id=1,
                    username="owner1",
                    email="owner1@example.com",
                    hashed_password="h",
                    organization_id=1,
                ),
                Organization(id=1, name="org-a", owner_id=1),
            ]
        )
        await db.flush()
        db.add(
            Document(
                id="doc-1",
                filename="合同.pdf",
                file_path="orgs/1/secret.pdf",
                file_size=10,
                file_type=DocumentType.PDF,
                organization_id=1,
                uploaded_by=1,
                status=DocumentStatus.INDEXED,
            )
        )
        await db.flush()
        db.add(
            KnowledgeProcessingJob(
                id=7,
                document_id="doc-1",
                organization_id=1,
                trigger_type="reprocess",
                status=KnowledgeJobStatus.QUEUED,
                retry_count=0,
            )
        )
        await db.commit()
    monkeypatch.setattr(dp_mod, "AsyncSessionLocal", factory)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _db_statuses(factory):
    from sqlalchemy import select

    from app.models.document import Document
    from app.models.knowledge_job import KnowledgeProcessingJob

    async with factory() as db:
        doc = (await db.execute(select(Document).where(Document.id == "doc-1"))).scalar_one()
        job = await db.get(KnowledgeProcessingJob, 7)
        return doc.status, job.status


@pytest.mark.asyncio
async def test_preserve_failure_does_not_block_later_genuine_failure(sqlite_env, monkeypatch):
    """attempt 1 preserve-INDEXED（无事件）→ attempt 2 真正 FAILED（恰一次）→
    attempt 3 重复终态（仍只有一次）。"""
    from app.models.document import DocumentStatus

    processor = DocumentProcessor()
    enqueue = AsyncMock(return_value=1)
    monkeypatch.setattr(dp_mod, "enqueue_document_processing_failure", enqueue)

    async def fake_lock(_document_id):
        return None

    async def fake_release(_document_id):
        return None

    async def parser_boom(_file_path, _organization_id, parse_profile=None):
        raise RuntimeError("attempt 1: parse exploded before chunk commit")

    async def parser_ok(_file_path, _organization_id, parse_profile=None):
        return {
            "chunks": [{"chunk_text": "hi", "chunk_index": 0, "chunk_length": 2, "metadata": {}}]
        }

    async def fake_embeddings(texts):
        return [[1.0]] * len(texts)

    async def replace_fails_after_es_delete(doc, _chunks, _embeddings):
        doc._es_delete_started = True
        raise RuntimeError("attempt N: ES delete failed after old chunks removed")

    monkeypatch.setattr(processor, "_acquire_processing_lock", fake_lock)
    monkeypatch.setattr(processor, "_release_processing_lock", fake_release)
    monkeypatch.setattr(processor, "_get_embeddings", fake_embeddings)
    monkeypatch.setattr(processor, "_replace_document_state", replace_fails_after_es_delete)

    # attempt 1：解析失败发生在 DB chunk 提交/ES 删除之前 → 保留旧版 INDEXED。
    monkeypatch.setattr(processor.parser, "parse_document", parser_boom)
    assert await processor.process("doc-1", 7) is False
    enqueue.assert_not_awaited()
    doc_status, job_status = await _db_statuses(sqlite_env)
    assert doc_status == DocumentStatus.INDEXED, "preserve 路径必须恢复旧版可检索终态"
    assert job_status == KnowledgeJobStatus.FAILED

    # attempt 2（consumer 重投）：解析成功，但 ES 删除后失败 → 真正终态 FAILED。
    monkeypatch.setattr(processor.parser, "parse_document", parser_ok)
    assert await processor.process("doc-1", 7) is False
    enqueue.assert_awaited_once()
    assert enqueue.await_args.args[0] == "doc-1"
    assert enqueue.await_args.kwargs["job_id"] == 7
    doc_status, job_status = await _db_statuses(sqlite_env)
    assert doc_status == DocumentStatus.FAILED
    assert job_status == KnowledgeJobStatus.FAILED

    # attempt 3：同一终态文档的重复处理 → 不再入队。
    assert await processor.process("doc-1", 7) is False
    enqueue.assert_awaited_once()
    doc_status, job_status = await _db_statuses(sqlite_env)
    assert doc_status == DocumentStatus.FAILED
    assert job_status == KnowledgeJobStatus.FAILED


@pytest.mark.asyncio
async def test_malformed_parse_profile_redelivery_does_not_reemit(sqlite_env, monkeypatch):
    """非法 parse_profile 不经过 _load_and_mark_parsing，默认 notify_failure=True。

    第一次处理 PARSING 文档是真正的 FAILED 转换 → 通知一次；同一 malformed
    消息再次投递时文档已 FAILED，文档 UPDATE 的 ``status != FAILED`` 条件使
    rowcount=0，不得重复通知。
    """
    from sqlalchemy import update

    from app.models.document import Document, DocumentStatus

    processor = DocumentProcessor()
    enqueue = AsyncMock(return_value=1)
    monkeypatch.setattr(dp_mod, "enqueue_document_processing_failure", enqueue)

    async def fake_lock(_document_id):
        return None

    monkeypatch.setattr(processor, "_acquire_processing_lock", fake_lock)
    monkeypatch.setattr(processor, "_release_processing_lock", fake_lock)

    async with sqlite_env() as db:
        await db.execute(
            update(Document).where(Document.id == "doc-1").values(status=DocumentStatus.PARSING)
        )
        await db.commit()

    # 第一次 malformed 失败：PARSING → FAILED，恰好一次事件。
    assert await processor.process("doc-1", 7, parse_profile="magic_ocr") is True
    enqueue.assert_awaited_once()
    assert enqueue.await_args.args[0] == "doc-1"
    assert enqueue.await_args.kwargs["job_id"] == 7
    assert enqueue.await_args.kwargs["error_code"] == "PARSE_PROFILE_INVALID"
    doc_status, job_status = await _db_statuses(sqlite_env)
    assert doc_status == DocumentStatus.FAILED
    assert job_status == KnowledgeJobStatus.FAILED

    # 同一条 malformed 消息再次投递：文档已 FAILED，不得重复通知。
    assert await processor.process("doc-1", 7, parse_profile="magic_ocr") is True
    enqueue.assert_awaited_once()
    doc_status, job_status = await _db_statuses(sqlite_env)
    assert doc_status == DocumentStatus.FAILED
    assert job_status == KnowledgeJobStatus.FAILED
