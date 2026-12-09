"""回填脚本 `scripts/backfill_graph.py` 的幂等/失败边界/参数测试（DB 真源版）。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "backfill_graph.py"


def _load_script_module():
    spec = importlib.util.spec_from_file_location("backfill_graph_b54", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeService:
    def __init__(self, *, fail_docs: set[str] | None = None):
        self.extracted: set[str] = set()
        self.calls: list[str] = []
        self.fail_docs = fail_docs or set()

    async def is_document_extracted(self, document_id, organization_id=None):
        return document_id in self.extracted

    async def ingest_document(self, *, document_id, organization_id, chunks, llm_client=None):
        self.calls.append(document_id)
        if document_id in self.fail_docs:
            raise RuntimeError("boom")
        if not chunks:
            return {
                "status": "empty",
                "entities": 0,
                "mentions": 0,
                "relations": 0,
                "method": "empty",
            }
        self.extracted.add(document_id)
        return {
            "status": "extracted",
            "entities": 1,
            "mentions": len(chunks),
            "relations": 0,
            "method": "fixture",
        }


DOCS = [("doc-a", 7), ("doc-b", 7)]


async def _chunks_loader(doc_id: str):
    return [{"chunk_id": f"{doc_id}:c0", "text": "张伟负责蓝湖项目。"}]


@pytest.mark.asyncio
async def test_backfill_skips_extracted_and_force_rebuilds():
    mod = _load_script_module()
    service = _FakeService()

    first = await mod.backfill(DOCS, _chunks_loader, service=service)
    assert sorted(first["extracted"]) == ["doc-a", "doc-b"]
    assert first["failed"] == []
    assert service.calls == ["doc-a", "doc-b"]

    second = await mod.backfill(DOCS, _chunks_loader, service=service)
    assert sorted(second["skipped"]) == ["doc-a", "doc-b"]
    assert service.calls == ["doc-a", "doc-b"], "已抽取文档默认不再调用写入口"

    forced = await mod.backfill(DOCS, _chunks_loader, service=service, force=True)
    assert sorted(forced["extracted"]) == ["doc-a", "doc-b"]
    assert service.calls == ["doc-a", "doc-b", "doc-a", "doc-b"]


@pytest.mark.asyncio
async def test_backfill_surfaces_per_document_failure_without_aborting_batch():
    mod = _load_script_module()
    service = _FakeService(fail_docs={"doc-b"})

    report = await mod.backfill(DOCS, _chunks_loader, service=service)
    assert report["extracted"] == ["doc-a"]
    assert [doc_id for doc_id, _err in report["failed"]] == ["doc-b"]


@pytest.mark.asyncio
async def test_backfill_dry_run_does_not_call_writer():
    mod = _load_script_module()
    service = _FakeService()

    report = await mod.backfill(DOCS, _chunks_loader, service=service, dry_run=True)
    assert sorted(report["planned"]) == ["doc-a", "doc-b"]
    assert service.calls == []
    assert service.extracted == set()


def test_script_arg_parser_accepts_core_flags():
    mod = _load_script_module()
    parser = mod.build_arg_parser()
    args = parser.parse_args(["--org", "7", "--document-id", "doc-a", "--dry-run", "--force"])
    assert args.org == 7
    assert args.document_id == "doc-a"
    assert args.dry_run is True
    assert args.force is True
