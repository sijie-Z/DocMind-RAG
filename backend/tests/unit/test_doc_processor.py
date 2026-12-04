"""Unit tests for the unified document processor."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.worker.doc_processor import DocumentProcessor


@pytest.mark.asyncio
async def test_get_embeddings_preserves_length(monkeypatch):
    async def fake_get_embeddings(texts):
        return [[1.0]] * len(texts)

    monkeypatch.setattr(
        "app.worker.doc_processor.embedding_service.get_embeddings",
        fake_get_embeddings,
    )

    processor = DocumentProcessor()
    embeddings = await processor._get_embeddings(["hello", "", "world"])

    assert len(embeddings) == 3


@pytest.mark.asyncio
async def test_invalid_parse_profile_is_terminal_failure_not_redelivered(monkeypatch):
    """非法档位是永久缺陷：文档/job 落 FAILED、processor 返回 True（consumer
    提交偏移），不再重投；processing 锁必须在 finally 中释放。"""
    processor = DocumentProcessor()
    events = []

    async def fake_lock(_document_id):
        events.append("lock")
        return True

    async def fake_release(_document_id):
        events.append("release")

    async def fake_mark_failed(
        document_id, error, job_id, *, preserve_indexed=False, notify_failure=True
    ):
        events.append(("failed", document_id, job_id))
        assert "非法解析档位" in error

    monkeypatch.setattr(processor, "_acquire_processing_lock", fake_lock)
    monkeypatch.setattr(processor, "_release_processing_lock", fake_release)
    monkeypatch.setattr(processor, "_mark_failed", fake_mark_failed)
    monkeypatch.setattr(
        processor,
        "_load_and_mark_parsing",
        AsyncMock(side_effect=AssertionError("非法档位不得进入解析阶段")),
    )

    ok = await processor.process("doc-1", 7, parse_profile="magic_ocr")

    assert ok is True
    assert events == ["lock", ("failed", "doc-1", 7), "release"]


@pytest.mark.asyncio
async def test_process_forwards_parse_profile_to_parser(monkeypatch):
    """非 auto 档位必须传到 parser；chunk meta_data 带上实际档位（无 migration）。"""
    processor = DocumentProcessor()
    captured = {}

    async def fake_lock(_document_id):
        return True

    async def fake_load(_document_id, _job_id):
        return SimpleNamespace(file_path="f.pdf", organization_id="1", id="doc-1")

    async def fake_parse(file_path, organization_id, parse_profile=None):
        captured["profile"] = parse_profile
        return {
            "parse_profile_used": parse_profile,
            "chunks": [
                {
                    "chunk_text": "hi",
                    "chunk_index": 0,
                    "chunk_length": 2,
                    "metadata": {"type": "contextual_semantic_split"},
                }
            ],
        }

    async def fake_embeddings(texts):
        return [[1.0]] * len(texts)

    async def fake_replace(_doc, chunks_data, _embeddings):
        captured["chunks"] = chunks_data

    async def fake_success(_document_id, _chunks_data, _job_id):
        pass

    async def fake_release(_document_id):
        pass

    async def fake_graph(_doc, _chunks):
        pass

    monkeypatch.setattr(processor, "_acquire_processing_lock", fake_lock)
    monkeypatch.setattr(processor, "_load_and_mark_parsing", fake_load)
    monkeypatch.setattr(processor.parser, "parse_document", fake_parse)
    monkeypatch.setattr(processor, "_get_embeddings", fake_embeddings)
    monkeypatch.setattr(processor, "_replace_document_state", fake_replace)
    monkeypatch.setattr(processor, "_mark_success", fake_success)
    monkeypatch.setattr(processor, "_release_processing_lock", fake_release)
    monkeypatch.setattr(processor, "_extract_graph_safely", fake_graph)

    ok = await processor.process("doc-1", 7, parse_profile="table_accurate")

    assert ok is True
    assert captured["profile"] == "table_accurate"
    assert captured["chunks"][0]["metadata"]["parse_profile"] == "table_accurate"


@pytest.mark.parametrize("with_progress", [True, False])
@pytest.mark.asyncio
async def test_process_reports_progress_at_stage_boundaries(monkeypatch, with_progress):
    """心跳回调（issue #156）应在每个阶段边界各触发一次；缺省时为 no-op。"""
    processor = DocumentProcessor()
    events = []

    async def fake_lock(document_id):
        events.append("lock")
        return True

    async def fake_load(document_id, job_id):
        events.append("load")
        return SimpleNamespace(file_path="f.pdf", organization_id="org", id="doc-1")

    async def fake_parse(file_path, organization_id):
        events.append("parse")
        return {"chunks": [{"chunk_text": "hi", "chunk_index": 0, "chunk_length": 2}]}

    async def fake_embeddings(texts):
        events.append("embed")
        return [[1.0]]

    async def fake_replace(doc, chunks_data, embeddings):
        events.append("replace")

    async def fake_success(document_id, chunks_data, job_id):
        events.append("success")

    async def fake_release(document_id):
        events.append("release")

    async def fake_graph(doc, chunks_data):
        # 图谱抽取（a8a3d155）：INDEXED 之后的尽力而为步骤，不计入心跳阶段边界，
        # 由 tests/unit/test_doc_processor_graph_wiring.py 专门覆盖。此处只隔离 I/O。
        pass

    monkeypatch.setattr(processor, "_acquire_processing_lock", fake_lock)
    monkeypatch.setattr(processor, "_load_and_mark_parsing", fake_load)
    monkeypatch.setattr(processor.parser, "parse_document", fake_parse)
    monkeypatch.setattr(processor, "_get_embeddings", fake_embeddings)
    monkeypatch.setattr(processor, "_replace_document_state", fake_replace)
    monkeypatch.setattr(processor, "_mark_success", fake_success)
    monkeypatch.setattr(processor, "_release_processing_lock", fake_release)
    monkeypatch.setattr(processor, "_extract_graph_safely", fake_graph)

    on_progress = (lambda: events.append("beat")) if with_progress else None
    ok = await processor.process("doc-1", 7, on_progress=on_progress)

    assert ok is True
    expected = ["lock", "load", "parse", "embed", "replace", "success"]
    if with_progress:
        # 阶段边界：加锁后 / 解析后 / 向量化后 / 替换后 / 标记成功后
        expected = [
            "lock",
            "beat",
            "load",
            "parse",
            "beat",
            "embed",
            "beat",
            "replace",
            "beat",
            "success",
            "beat",
        ]
    expected.append("release")
    assert events == expected


@pytest.mark.asyncio
async def test_mark_failed_writes_document_and_job_failed(monkeypatch):
    """真实 _mark_failed 的落库写入（评审 R7：批内用例全部用替身，实现零覆盖）。

    #28 端到端「文档 FAILED」与 #30 终局日志「doc/job already marked FAILED」
    都依赖这两次真实状态写入；此前 S7 变异（删 `doc.status=FAILED` 一行）全绿。

    A3-P0 起文档与 job 都改为条件 UPDATE：
    - 文档：``WHERE status != 'INDEXED'``（终态不回退）；
    - job：``WHERE status != 'SUCCESS'``（预审建议②：并发成功 run 不被晚到失败覆盖）。

    变异点：去掉任一条件 / 删除任一 UPDATE → 本用例红。
    """
    import app.worker.doc_processor as dp_mod
    from app.models.document import DocumentStatus
    from app.models.knowledge_job import KnowledgeJobStatus

    commits = []
    executed = []

    class _Result:
        rowcount = 1

    class _Session:
        async def execute(self, stmt):
            executed.append(stmt)
            return _Result()

        async def get(self, model, pk):
            # 批次四十四：_mark_failed 先读 job 判断是否首次终态失败；
            # 本用例只关心两次终态写入，job 行不存在按首次处理。
            return None

        async def commit(self):
            commits.append(True)

    class _Ctx:
        async def __aenter__(self):
            return _Session()

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(dp_mod, "AsyncSessionLocal", lambda: _Ctx())
    enqueue = AsyncMock(return_value=1)
    monkeypatch.setattr(dp_mod, "enqueue_document_processing_failure", enqueue)

    processor = DocumentProcessor()
    await processor._mark_failed("doc-1", "boom", job_id=7)

    assert enqueue.await_count == 1, "首次进入最终 FAILED 应入队一次出站事件"

    assert len(executed) == 2, "文档与 job 各一条条件 UPDATE"
    doc_stmt = executed[0].compile()
    assert "documents.status !=" in str(doc_stmt), "FAILED 写入必须带 status != INDEXED 条件"
    assert DocumentStatus.FAILED in doc_stmt.params.values()
    assert DocumentStatus.INDEXED in doc_stmt.params.values()
    assert "boom" in doc_stmt.params.values()

    job_stmt = executed[1].compile()
    assert "knowledge_processing_jobs.status !=" in str(job_stmt), (
        "job FAILED 写入必须带 status != SUCCESS 条件（并发成功 run 不回退）"
    )
    assert KnowledgeJobStatus.FAILED in job_stmt.params.values()
    assert KnowledgeJobStatus.SUCCESS in job_stmt.params.values()
    assert "boom" in job_stmt.params.values()
    assert len(commits) == 2, "doc 与 job 各提交一次（两次独立 session）"


@pytest.mark.asyncio
async def test_mark_success_single_commit_covers_doc_and_job(monkeypatch):
    """N3（独立对抗评审）：doc 条件写与 job SUCCESS 必须同一次 commit。

    若拆成两个 session/commit，「文档已 INDEXED、job 仍 QUEUED」的中间态
    会重新出现（启动对账/重投可据此重复处理）。变异点：把 job 写入拆到
    第二个 session → commits == 2，本用例红。
    """
    import app.worker.doc_processor as dp_mod
    from app.models.knowledge_job import KnowledgeJobStatus

    job = SimpleNamespace(
        status=KnowledgeJobStatus.PROCESSING,
        error_message=None,
        finished_at=None,
    )
    commits = []

    class _Result:
        rowcount = 1

    class _Session:
        async def execute(self, stmt):
            return _Result()

        async def get(self, model, pk):
            return job

        async def commit(self):
            commits.append(True)

    class _Ctx:
        async def __aenter__(self):
            return _Session()

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(dp_mod, "AsyncSessionLocal", lambda: _Ctx())

    chunks = [{"chunk_text": "hello", "chunk_index": 0, "chunk_length": 5}]
    await DocumentProcessor()._mark_success("doc-1", chunks, job_id=7)

    assert len(commits) == 1, "doc 与 job 终态必须在同一事务提交；拆成两次 commit 会留下中间态窗口"
    assert job.status == KnowledgeJobStatus.SUCCESS
    assert job.finished_at is not None


# ── 图片 OCR 链路（worker 级；仅引擎与边界服务用替身）────────────────


def _make_image_doc(tmp_path, monkeypatch, engine_result):
    """搭好图片链路：本地 PNG + 引擎替身 + MinIO 下载替身。

    路径含 '/'，两个平台都会走 parse_document 的 MinIO 分支 —— fget_object
    被替身覆盖为"从本地拷贝到解析层临时文件"，从而在不联网的情况下把
    「下载 → 格式分发 → _parse_image」整条真链路跑通。
    """
    import shutil

    from PIL import Image

    import app.services.document_parser as parser_mod

    png = tmp_path / "photo.png"
    Image.linear_gradient("L").convert("RGB").resize((320, 200)).save(str(png))

    class _FakeEngine:
        def __call__(self, img, **kwargs):
            return engine_result

    monkeypatch.setattr(parser_mod, "_get_ocr_engine", lambda: _FakeEngine())
    monkeypatch.setattr(
        "app.core.minio_client.minio_client.fget_object",
        lambda bucket, name, dest: shutil.copyfile(str(png), dest),
    )

    return SimpleNamespace(
        id="doc-img",
        file_path=tmp_path.as_posix() + "/photo.png",
        organization_id="org-1",
    )


@pytest.mark.asyncio
async def test_process_image_document_zero_text_marks_failed(monkeypatch, tmp_path):
    """引擎检测不到文字 → worker 必须判 False 且 FAILED 原因含「未识别到文字」。

    这是 #301 诚实语义在图片链路上的落点：照片类图片不许被伪装成有内容的
    INDEXED（既不是 INDEXED，也不是含糊的通用解析错误）。
    """
    doc = _make_image_doc(tmp_path, monkeypatch, engine_result=(None, None))

    processor = DocumentProcessor()
    failed = {}

    async def fake_lock(_document_id):
        return True

    async def fake_load(_document_id, _job_id):
        return doc

    async def fake_failed(_document_id, error, _job_id, **_kwargs):
        failed["error"] = error

    async def fake_release(_document_id):
        pass

    monkeypatch.setattr(processor, "_acquire_processing_lock", fake_lock)
    monkeypatch.setattr(processor, "_load_and_mark_parsing", fake_load)
    monkeypatch.setattr(processor, "_mark_failed", fake_failed)
    monkeypatch.setattr(processor, "_release_processing_lock", fake_release)

    ok = await processor.process("doc-img")

    assert ok is False
    assert "未识别到文字" in failed["error"]


@pytest.mark.asyncio
async def test_process_image_document_success_path_feeds_chunks(monkeypatch, tmp_path):
    """引擎识别出文字 → OCR 文本进入 chunks/嵌入/索引替换链路，process 判 True。"""
    engine_result = (
        [[[[10, 10], [300, 10], [300, 50], [10, 50]], "文档图像识别文本", 0.93]],
        [0.05],
    )
    doc = _make_image_doc(tmp_path, monkeypatch, engine_result=engine_result)

    processor = DocumentProcessor()
    captured = {}

    async def fake_lock(_document_id):
        return True

    async def fake_load(_document_id, _job_id):
        return doc

    async def fake_embeddings(texts):
        captured["texts"] = texts
        return [[1.0]] * len(texts)

    async def fake_replace(_doc, chunks_data, _embeddings):
        captured["chunks"] = chunks_data

    async def fake_success(_document_id, _chunks_data, _job_id):
        pass

    async def fake_release(_document_id):
        pass

    monkeypatch.setattr(processor, "_acquire_processing_lock", fake_lock)
    monkeypatch.setattr(processor, "_load_and_mark_parsing", fake_load)
    monkeypatch.setattr(processor, "_get_embeddings", fake_embeddings)
    monkeypatch.setattr(processor, "_replace_document_state", fake_replace)
    monkeypatch.setattr(processor, "_mark_success", fake_success)
    monkeypatch.setattr(processor, "_release_processing_lock", fake_release)

    ok = await processor.process("doc-img")

    assert ok is True
    assert any("文档图像识别文本" in c["chunk_text"] for c in captured["chunks"])
    assert any("文档图像识别文本" in t for t in captured["texts"])


@pytest.mark.asyncio
async def test_empty_pptx_parse_result_is_rejected_by_chunk_empty_guard(monkeypatch):
    """空 PPTX（chunks=[]）必须由 CHUNK_EMPTY 护栏判失败，不得写成 INDEXED。

    解析器对空 deck 返回空 content + 零 chunk（注意与空 .xlsx 不同：后者仍输出
    工作表标题行）；worker 的空分块护栏是安全网。本用例钉住两者的交互契约。
    """
    import app.worker.doc_processor as dp_mod
    from app.services.index_progress import IndexErrorCode, IndexStage

    processor = DocumentProcessor()
    failed = {}

    async def fake_lock(_document_id):
        return True

    async def fake_load(_document_id, _job_id):
        return SimpleNamespace(file_path="empty.pptx", organization_id="1", id="doc-1")

    async def fake_parse(_file_path, _organization_id, parse_profile=None):
        return {"chunks": []}

    async def fake_mark_failed(
        document_id, error, job_id, *, preserve_indexed=False, notify_failure=True
    ):
        failed["error"] = error
        failed["notify_failure"] = notify_failure
        failed["fields"] = dp_mod._structured_fields()

    async def fake_release(_document_id):
        pass

    monkeypatch.setattr(processor, "_acquire_processing_lock", fake_lock)
    monkeypatch.setattr(processor, "_load_and_mark_parsing", fake_load)
    monkeypatch.setattr(processor.parser, "parse_document", fake_parse)
    monkeypatch.setattr(processor, "_mark_failed", fake_mark_failed)
    monkeypatch.setattr(processor, "_release_processing_lock", fake_release)

    ok = await processor.process("doc-1", 7)

    assert ok is False
    assert "无有效文本内容" in failed["error"]
    assert failed["fields"]["index_error_code"] == IndexErrorCode.CHUNK_EMPTY.value
    assert failed["fields"]["index_stage"] == IndexStage.CHUNK.value
