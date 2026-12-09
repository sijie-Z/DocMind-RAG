"""GraphRAG 多跳评测夹具（批次五十四，app 侧；不进入生产请求路径）。

职责：
- 从 ``golden_set/graph_corpus`` 的合成语料构建 SQLite 图谱真源
  （Document/DocumentChunk + 图谱表），供 ``GraphRetriever`` 离线评测；
- 提供图谱臂与离线 lexical 基线两个 ``RetrieveFn``，复用
  ``evals.harness.run_eval`` / ``evals.metrics.aggregate`` 的既有口径；
- 输出两臂对比与非退化结论（ClauseHit@k / MRR / NearMiss / EmptyAcc）。

语料实体/关系是**评测夹具**（明确声明），本模块不验证生产抽取质量；
生产抽取另有单测（批量/证据/回退/幂等）。
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 — 注册全部 ORM 元数据
from app.core.database import Base
from app.core.time_utils import utcnow
from app.models.document import Document, DocumentChunk, DocumentStatus, DocumentType
from app.rag.graph_retriever import GraphRetriever
from evals.chunking import split_corpus_file
from evals.golden import GoldenSet
from evals.harness import RetrievalObservation, run_eval
from evals.metrics import aggregate, evaluate_item

GRAPH_ORG_ID = 9901

# 评测语料实体表（含同名前缀干扰项：张伟/张伟明、蓝湖市/蓝湖镇、星河科技/星河物流）。
ENTITY_LEXICON: tuple[dict[str, Any], ...] = (
    {"name": "张伟", "type": "PERSON", "aliases": []},
    {"name": "张伟明", "type": "PERSON", "aliases": []},
    {"name": "王芳", "type": "PERSON", "aliases": []},
    {"name": "李娜", "type": "PERSON", "aliases": []},
    {"name": "蓝湖项目", "type": "CONCEPT", "aliases": ["蓝湖计划"]},
    {"name": "蓝湖市", "type": "LOCATION", "aliases": []},
    {"name": "蓝湖镇", "type": "LOCATION", "aliases": []},
    {"name": "环保审批", "type": "CONCEPT", "aliases": []},
    {"name": "数据合规", "type": "CONCEPT", "aliases": []},
    {"name": "星河科技公司", "type": "ORGANIZATION", "aliases": ["星河科技"]},
    {"name": "星河物流公司", "type": "ORGANIZATION", "aliases": ["星河物流"]},
    {"name": "华光研究院", "type": "ORGANIZATION", "aliases": []},
    {"name": "物流园", "type": "PRODUCT", "aliases": []},
)

RELATION_LEXICON: tuple[tuple[str, str, str], ...] = (
    ("张伟", "蓝湖项目", "PARTICIPATES"),
    ("张伟", "星河科技公司", "WORK_AT"),
    ("蓝湖项目", "蓝湖市", "LOCATED_IN"),
    ("蓝湖项目", "环保审批", "REQUIRES"),
    ("王芳", "蓝湖项目", "PARTICIPATES"),
    ("王芳", "环保审批", "RESPONSIBLE_FOR"),
    ("张伟", "李娜", "KNOWS"),
    ("李娜", "华光研究院", "WORK_AT"),
    ("李娜", "数据合规", "RESPONSIBLE_FOR"),
    ("华光研究院", "数据合规", "REQUIRES"),
    ("星河科技公司", "华光研究院", "PARTNERS"),
    ("星河物流公司", "物流园", "OWNS"),
    ("张伟明", "物流园", "MANAGES"),
    ("物流园", "蓝湖镇", "LOCATED_IN"),
)

_NAME_INDEX: tuple[tuple[str, dict[str, Any]], ...] = tuple(
    sorted(
        (
            (alias, entity)
            for entity in ENTITY_LEXICON
            for alias in [entity["name"], *entity.get("aliases", [])]
        ),
        key=lambda row: len(row[0]),
        reverse=True,
    )
)


def _match_chunk(text: str) -> list[tuple[dict[str, Any], int, int]]:
    """最长名称优先的确定性匹配；短名不会命中长名内部（张伟 != 张伟明）。"""
    occupied: list[tuple[int, int]] = []
    matches: list[tuple[dict[str, Any], int, int]] = []
    for name, entity in _NAME_INDEX:
        start = 0
        while True:
            index = text.find(name, start)
            if index < 0:
                break
            end = index + len(name)
            if not any(index < used_end and end > used_start for used_start, used_end in occupied):
                occupied.append((index, end))
                matches.append((entity, index, end))
            start = end
    return matches


def _quote(text: str, start: int, end: int) -> str:
    return text[max(0, start - 30) : min(len(text), end + 60)].strip()


def _document_extraction(
    chunk_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    entities: list[dict[str, Any]] = []
    relations: list[dict[str, Any]] = []
    matches_by_chunk: dict[str, list[tuple[dict[str, Any], int, int]]] = {}
    for row in chunk_rows:
        matches = _match_chunk(row["text"])
        matches_by_chunk[row["chunk_id"]] = matches
        for entity, start, end in matches:
            entities.append(
                {
                    "name": entity["name"],
                    "entity_type": entity["type"],
                    "aliases": list(entity.get("aliases", [])),
                    "chunk_id": row["chunk_id"],
                    "quote": _quote(row["text"], start, end),
                    "confidence": 0.9,
                    "relations": [],
                }
            )

    for source, target, relation_type in RELATION_LEXICON:
        for row in chunk_rows:
            matches = matches_by_chunk[row["chunk_id"]]
            source_match = next(
                (
                    (entity, start, end)
                    for entity, start, end in matches
                    if entity["name"] == source
                ),
                None,
            )
            target_match = next(
                (
                    (entity, start, end)
                    for entity, start, end in matches
                    if entity["name"] == target
                ),
                None,
            )
            if not source_match or not target_match:
                continue
            start = min(source_match[1], target_match[1])
            end = max(source_match[2], target_match[2])
            relations.append(
                {
                    "source": source,
                    "target": target,
                    "relation_type": relation_type,
                    "chunk_id": row["chunk_id"],
                    "quote": _quote(row["text"], start, end),
                    "confidence": 0.9,
                }
            )
            break
    return {"entities": entities, "relations": relations, "method": "fixture"}


async def seed_eval_graph(
    golden: GoldenSet,
    session_factory,
    organization_id: int = GRAPH_ORG_ID,
) -> dict[str, int]:
    """把 golden 语料写成 Document/Chunk + 图谱真源（幂等：先清空本组织）。"""
    from app.services.graph_rag_service import GraphRAGService

    service = GraphRAGService()
    await service.clear(organization_id, session_factory=session_factory)

    documents: list[tuple[str, list[dict[str, Any]]]] = []
    for filename in golden.corpus_files:
        path = (golden.corpus_dir / filename).resolve()
        text = path.read_text(encoding="utf-8")
        document_id = f"eval-{Path(filename).stem}"
        chunk_rows = [
            {
                "chunk_id": f"{document_id}:c{index:02d}",
                "text": chunk,
            }
            for index, chunk in enumerate(split_corpus_file(text))
        ]
        documents.append((document_id, chunk_rows))

    async with session_factory() as session:
        for document_id, chunk_rows in documents:
            session.add(
                Document(
                    id=document_id,
                    filename=next(
                        filename
                        for filename in golden.corpus_files
                        if document_id == f"eval-{Path(filename).stem}"
                    ),
                    file_path=f"evals/golden_set/graph_corpus/{document_id}",
                    file_size=sum(len(row["text"]) for row in chunk_rows),
                    file_type=DocumentType.OTHER,
                    mime_type="text/markdown",
                    status=DocumentStatus.INDEXED,
                    is_enabled=True,
                    content_length=sum(len(row["text"]) for row in chunk_rows),
                    chunk_count=len(chunk_rows),
                    organization_id=organization_id,
                    uploaded_by=1,
                    created_at=utcnow(),
                    indexed_at=utcnow(),
                )
            )
            session.add_all(
                [
                    DocumentChunk(
                        id=row["chunk_id"],
                        document_id=document_id,
                        chunk_index=index,
                        chunk_text=row["text"],
                        original_text=row["text"],
                        chunk_length=len(row["text"]),
                        meta_data={"text_provenance": "parser_original"},
                    )
                    for index, row in enumerate(chunk_rows)
                ]
            )
        await session.commit()

    totals = {"entities": 0, "mentions": 0, "relations": 0}
    for document_id, chunk_rows in documents:
        extraction = _document_extraction(chunk_rows)
        result = await service.rebuild_document_graph(
            document_id=document_id,
            organization_id=organization_id,
            chunks=chunk_rows,
            extraction=extraction,
            session_factory=session_factory,
        )
        totals["entities"] += result["entities"]
        totals["mentions"] += result["mentions"]
        totals["relations"] += result["relations"]
    return totals


async def build_graph_database(golden: GoldenSet, db_path: Path):
    """建 SQLite 图谱库并播种；返回 (engine, session_factory)。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    await seed_eval_graph(golden, factory)
    return engine, factory


def _graph_result(hit: dict[str, Any]) -> dict[str, Any]:
    source = hit.get("_source") or {}
    return {
        "filename": source.get("filename"),
        "content": source.get("content"),
        "text": source.get("content"),
        "original_text": source.get("original_text"),
        "text_provenance": source.get("text_provenance"),
        "document_id": source.get("document_id"),
        "chunk_id": source.get("chunk_id"),
        "score": hit.get("_score"),
        "has_graph": True,
        "graph_evidence": hit.get("graph_evidence") or [],
    }


def graph_retrieve_fn(session_factory, organization_id: int = GRAPH_ORG_ID):
    """生产 GraphRetriever 的 eval RetrieveFn（启用开关仅在本进程内）。"""
    from app.core.config import settings

    settings.GRAPH_RAG_ENABLED = True
    retriever = GraphRetriever(session_factory=session_factory)

    async def retrieve(query: str, top_k: int) -> RetrievalObservation:
        result = await retriever.retrieve(
            query,
            organization_id,
            max_candidates=max(top_k, 10),
        )
        return RetrievalObservation(
            results=[_graph_result(hit) for hit in result.hits],
            strategy="graph",
            degraded=[result.degraded] if result.degraded else [],
        )

    return retrieve


_CJK_RE = re.compile(r"[㐀-䶿一-鿿]+")
_ASCII_RE = re.compile(r"[a-z0-9_]+")


def _lexical_tokens(text: str) -> set[str]:
    normalized = text.casefold()
    tokens: set[str] = set(_ASCII_RE.findall(normalized))
    for run in _CJK_RE.findall(normalized):
        tokens.update(run[index : index + 2] for index in range(max(1, len(run) - 1)))
        if len(run) == 1:
            tokens.add(run)
    return {token for token in tokens if token.strip()}


def _corpus_chunks(golden: GoldenSet) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    for filename in golden.corpus_files:
        path = (golden.corpus_dir / filename).resolve()
        text = path.read_text(encoding="utf-8")
        for index, chunk in enumerate(split_corpus_file(text)):
            chunks.append(
                {
                    "filename": filename,
                    "document_id": f"eval-{Path(filename).stem}",
                    "chunk_id": f"eval-{Path(filename).stem}:c{index:02d}",
                    "content": chunk,
                    "tokens": _lexical_tokens(chunk),
                }
            )
    return chunks


def _lexical_scored(
    chunks: list[dict[str, Any]], query: str, top_k: int
) -> list[tuple[float, dict[str, Any]]]:
    query_tokens = _lexical_tokens(query)
    scored = []
    for chunk in chunks:
        overlap = len(query_tokens & chunk["tokens"])
        if overlap <= 0:
            continue
        score = overlap / math.sqrt(max(1, len(query_tokens)))
        scored.append((score, chunk))
    scored.sort(key=lambda row: (-row[0], row[1]["chunk_id"]))
    return scored[:top_k]


def lexical_retrieve_fn(golden: GoldenSet):
    """离线 lexical 基线（ES 不可用时的对照臂；唯一用途是本地非退化证据）。"""
    chunks = _corpus_chunks(golden)

    async def retrieve(query: str, top_k: int) -> RetrievalObservation:
        scored = _lexical_scored(chunks, query, top_k)
        results = [
            {
                "filename": chunk["filename"],
                "content": chunk["content"],
                "text": chunk["content"],
                "chunk_id": chunk["chunk_id"],
                "score": round(score, 4),
                "has_keyword": True,
            }
            for score, chunk in scored
        ]
        return RetrievalObservation(results=results, strategy="lexical_offline", degraded=[])

    return retrieve


def _as_keyword_hits(scored: list[tuple[float, dict[str, Any]]]) -> list[dict[str, Any]]:
    return [
        {
            "_id": f"{chunk['document_id']}_{chunk['chunk_id']}",
            "_source": {
                "content": chunk["content"],
                "chunk_text": chunk["content"],
                "filename": chunk["filename"],
                "document_id": chunk["document_id"],
                "chunk_id": chunk["chunk_id"],
            },
            "_score": score,
            "has_keyword": True,
        }
        for score, chunk in scored
    ]


def fused_retrieve_fn(golden: GoldenSet, session_factory):
    """图谱臂真实形态：lexical 代理 hybrid + graph 作为第三路 RRF。

    生产 hybrid 是 keyword+vector；ES 不可用时以离线 lexical 代 keyword，
    融合仍走生产 ``HybridRetriever._rrf_fuse``（与第三路 graph 同一实现）。
    """
    from app.core.config import settings
    from app.rag.retriever import HybridRetriever

    settings.GRAPH_RAG_ENABLED = True
    chunks = _corpus_chunks(golden)
    graph_retriever = GraphRetriever(session_factory=session_factory)

    async def retrieve(query: str, top_k: int) -> RetrievalObservation:
        keyword_hits = _as_keyword_hits(_lexical_scored(chunks, query, max(top_k, 10)))
        graph_result = await graph_retriever.retrieve(
            query,
            GRAPH_ORG_ID,
        )
        fused = HybridRetriever._rrf_fuse(
            keyword_hits,
            [],
            list(graph_result.hits),
            graph_weight=float(settings.GRAPH_RAG_RRF_WEIGHT),
        )
        results = []
        for row in fused[: max(top_k, 20)]:
            source = row.get("_source") or {}
            results.append(
                {
                    "filename": source.get("filename"),
                    "content": source.get("content"),
                    "text": source.get("content"),
                    "original_text": source.get("original_text"),
                    "text_provenance": source.get("text_provenance"),
                    "document_id": source.get("document_id"),
                    "chunk_id": source.get("chunk_id") or row.get("_id"),
                    "score": round(float(row.get("_score", 0)), 6),
                    "has_graph": bool(row.get("has_graph")),
                    "graph_evidence": list(row.get("graph_evidence") or []),
                    "retrieval_sources": [
                        source_name
                        for source_name, present in (
                            ("keyword", row.get("has_keyword")),
                            ("graph", row.get("has_graph")),
                        )
                        if present
                    ],
                }
            )
        return RetrievalObservation(
            results=results,
            strategy="lexical_graph_rrf",
            degraded=[graph_result.degraded] if graph_result.degraded else [],
        )

    return retrieve


async def run_slice(
    golden: GoldenSet,
    *,
    top_k: int | None = None,
    session_factory=None,
) -> dict[str, Any]:
    """同一批 items 跑 baseline（离线 lexical）与 graph 两臂并对比。

    ``session_factory`` 为空时自动建临时 SQLite 图谱库（调用方负责清理）。
    """
    import shutil
    import tempfile

    cutoff = top_k or golden.top_k
    engine = None
    temp_dir: Path | None = None
    if session_factory is None:
        temp_dir = Path(tempfile.mkdtemp(prefix="docmind-graph-eval-"))
        engine, session_factory = await build_graph_database(golden, temp_dir / "graph_eval.db")

    baseline_runs = await run_eval(golden.items, lexical_retrieve_fn(golden), cutoff)
    graph_runs = await run_eval(golden.items, fused_retrieve_fn(golden, session_factory), cutoff)
    graph_only_runs = await run_eval(golden.items, graph_retrieve_fn(session_factory), cutoff)
    baseline = aggregate([run.outcome for run in baseline_runs])
    graph = aggregate([run.outcome for run in graph_runs])
    graph_only = aggregate([run.outcome for run in graph_only_runs])

    def _metric(block: dict[str, Any], key: str) -> float | None:
        value = block.get(key)
        return None if value is None else float(value)

    def _not_worse(key: str, *, lower_is_better: bool = False) -> bool:
        base_value = _metric(baseline, key)
        graph_value = _metric(graph, key)
        if graph_value is None:
            return base_value is None
        if base_value is None:
            return True
        return graph_value <= base_value if lower_is_better else graph_value >= base_value

    non_degradation = {
        "clause_hit@5": _not_worse("clause_hit@5"),
        "mrr": _not_worse("mrr"),
        "near_miss@5": _not_worse("near_miss@5", lower_is_better=True),
        "empty_accuracy": _not_worse("empty_accuracy"),
    }
    result = {
        "dataset_id": golden.dataset_id,
        "items": len(golden.items),
        "top_k": cutoff,
        "baseline": baseline,
        "graph": graph,
        "graph_only": graph_only,
        "non_degradation": non_degradation,
        "non_degradation_all": all(non_degradation.values()),
        "graph_provenance_violations": [
            run.outcome.item_id
            for run in [*graph_runs, *graph_only_runs]
            if run.outcome.status == "ok"
            and any(
                not (result.get("chunk_id") and result.get("document_id"))
                for result in run.results
                if result.get("has_graph")
            )
        ],
    }
    if engine is not None:
        await engine.dispose()
    if temp_dir is not None:
        shutil.rmtree(temp_dir, ignore_errors=True)
    return result


def evaluate_single_item(item, results: list[dict[str, Any]]):
    """兼容导出：单条判定（测试/调试用）。"""
    return evaluate_item(item, results)
