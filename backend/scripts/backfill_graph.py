"""回填：为已 INDEXED 的文档补做知识图谱抽取（幂等，可重复执行）。

批次五十四起 DB 是图谱真源（``graph_entities`` / ``graph_entity_mentions`` /
``graph_relations``）；Redis 只保留读缓存。本脚本按文档读取真实 chunk
（id + 原文）交给 ``GraphRAGService.ingest_document``，证据 mention 必须
能回到 ``document_chunks`` 行。

幂等：同一文档重复执行 = 按文档替换 mentions/relations，不叠加、不重复；
已抽取的文档默认跳过（``--force`` 可强制重建）。

用法（在 backend 目录下运行，与后端同一份 .env / venv）：
    python scripts/backfill_graph.py                 # 全部已索引文档
    python scripts/backfill_graph.py --org 3         # 只补某个组织
    python scripts/backfill_graph.py --document-id <uuid> --dry-run
    python scripts/backfill_graph.py --force          # 已抽取也重建

退出码：0 全部成功；1 存在单文档失败（其余照常）；2 致命（DB 不可用等）。
"""

import argparse
import asyncio
import os
import sys

# 确保 backend 在 path 中（与 scripts 目录其他脚本同款）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import select  # noqa: E402

from app.core.database import AsyncSessionLocal  # noqa: E402
from app.models.document import Document, DocumentChunk, DocumentStatus  # noqa: E402
from app.rag.source_provenance import PARSER_ORIGINAL, provenance_of  # noqa: E402
from app.services.graph_rag_service import graph_rag_service  # noqa: E402

EXIT_OK = 0
EXIT_PARTIAL = 1
EXIT_FATAL = 2


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="回填已索引文档的知识图谱数据（幂等）")
    parser.add_argument("--org", type=int, default=None, help="只处理该组织 id（默认全部）")
    parser.add_argument("--document-id", default=None, help="只处理该文档 id（默认全部已索引文档）")
    parser.add_argument("--dry-run", action="store_true", help="只列出计划，不写任何数据")
    parser.add_argument("--force", action="store_true", help="已抽取的文档也重建（默认跳过）")
    return parser


async def fetch_indexed_documents(
    session, *, organization_id: int | None = None, document_id: str | None = None
) -> list[tuple[str, int]]:
    """返回 [(document_id, organization_id)]，按创建时间排序。"""
    stmt = select(Document.id, Document.organization_id).where(
        Document.status == DocumentStatus.INDEXED
    )
    if organization_id is not None:
        stmt = stmt.where(Document.organization_id == organization_id)
    if document_id:
        stmt = stmt.where(Document.id == document_id)
    stmt = stmt.order_by(Document.created_at)
    return [(str(row[0]), row[1]) for row in (await session.execute(stmt)).all()]


def _chunk_text(chunk_text: str, original_text: str | None, meta_data) -> str:
    is_original = (
        isinstance(meta_data, dict)
        and provenance_of(meta_data) == PARSER_ORIGINAL
        and isinstance(original_text, str)
        and bool(original_text.strip())
    )
    return original_text if is_original else chunk_text


async def fetch_document_chunks(session, document_id: str) -> list[dict]:
    """按 chunk_index 顺序返回 [{chunk_id, text}]（图谱 mention 的真实证据锚点）。"""
    stmt = (
        select(
            DocumentChunk.id,
            DocumentChunk.chunk_text,
            DocumentChunk.original_text,
            DocumentChunk.meta_data,
        )
        .where(DocumentChunk.document_id == document_id)
        .order_by(DocumentChunk.chunk_index)
    )
    rows = (await session.execute(stmt)).all()
    return [
        {"chunk_id": str(chunk_id), "text": _chunk_text(chunk_text, original_text, meta_data)}
        for chunk_id, chunk_text, original_text, meta_data in rows
        if _chunk_text(chunk_text, original_text, meta_data).strip()
    ]


async def fetch_document_text(session, document_id: str) -> str:
    """兼容旧测试/调用：拼接文档全文。"""
    return "\n".join(chunk["text"] for chunk in await fetch_document_chunks(session, document_id))


async def backfill(
    documents: list[tuple[str, int]],
    chunks_loader,
    *,
    service=None,
    llm_client=None,
    dry_run: bool = False,
    force: bool = False,
) -> dict:
    """核心回填循环：单文档失败不中断整批。

    返回分类报告：extracted/skipped/empty/failed/planned（均为 doc_id 列表，
    failed 为 (doc_id, 错误str) 二元组）。
    """
    service = service or graph_rag_service
    report: dict = {
        "extracted": [],
        "skipped": [],
        "empty": [],
        "failed": [],
        "planned": [],
    }
    for doc_id, org_id in documents:
        if dry_run:
            already = await service.is_document_extracted(doc_id, org_id)
            (report["skipped"] if already is True else report["planned"]).append(doc_id)
            continue
        if not force and await service.is_document_extracted(doc_id, org_id):
            report["skipped"].append(doc_id)
            continue
        try:
            chunks = await chunks_loader(doc_id)
            result = await service.ingest_document(
                document_id=doc_id,
                organization_id=org_id,
                chunks=chunks,
                llm_client=llm_client,
            )
            if result["entities"] == 0:
                report["empty"].append(doc_id)
            else:
                report["extracted"].append(doc_id)
        except Exception as e:
            report["failed"].append((doc_id, f"{type(e).__name__}: {e}"))
    return report


async def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    args = build_arg_parser().parse_args(argv)

    from app.services.rag_service import rag_service

    llm_client = rag_service.openai_client
    if llm_client is None:
        print("[WARN] 未取到 LLM 客户端（key 未配？）——将回退规则抽取，实体质量会明显下降")

    try:
        async with AsyncSessionLocal() as session:
            docs = await fetch_indexed_documents(
                session, organization_id=args.org, document_id=args.document_id
            )
    except Exception as e:
        print(f"[FATAL] DB 不可达（图谱真源）：{e}")
        return EXIT_FATAL
    run_mode = "（dry-run，不写数据）" if args.dry_run else ""
    print(f"已索引文档：{len(docs)} 篇{run_mode}")

    async def _chunks_loader(doc_id: str) -> list[dict]:
        async with AsyncSessionLocal() as session:
            return await fetch_document_chunks(session, doc_id)

    report = await backfill(
        docs,
        _chunks_loader,
        llm_client=llm_client,
        dry_run=args.dry_run,
        force=args.force,
    )

    # 写后读回核验：有文档被真抽取过，DB 必须有对应 mention 证据行。
    if report["extracted"]:
        extracted = set(report["extracted"])
        for org in {org for doc_id, org in docs if doc_id in extracted}:
            doc_ids = [doc_id for doc_id in extracted if dict(docs).get(doc_id) == org]
            if not doc_ids or not await graph_rag_service.is_document_extracted(doc_ids[0], org):
                print(f"[FATAL] 组织 {org} 图谱写后读回失败——DB 无 mention 证据")
                return EXIT_FATAL

    for doc_id, err in report["failed"]:
        print(f"  [FAILED] {doc_id}: {err}")
    for doc_id in report["planned"]:
        print(f"  [PLANNED] {doc_id}")
    summary = (
        f"extracted={len(report['extracted'])} skipped={len(report['skipped'])} "
        f"empty={len(report['empty'])} failed={len(report['failed'])}"
    )
    if args.dry_run:
        summary += f" planned={len(report['planned'])}"
    print(summary)
    return EXIT_PARTIAL if report["failed"] else EXIT_OK


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
