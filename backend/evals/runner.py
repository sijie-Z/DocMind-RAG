"""评估 CLI：`python -m evals {check,seed,run,compare}`（#208 Phase 1 + 第⑤步 CI 门禁）。

两种模式：

**live 模式**（本地工具，需要真实 ES + 嵌入服务）——先 seed 再 run：

```bash
cd backend
export ELASTICSEARCH_HOSTS='["http://localhost:9200"]'
export ELASTICSEARCH_INDEX_NAME=docmind_knowledge_eval_v1
export EMBEDDING_API_URL=http://localhost:11434/v1 EMBEDDING_API_KEY=ollama
export EMBEDDING_MODEL=qwen3-embedding:0.6b VECTOR_DIMENSION=1024
python -m evals seed   # 把 corpus/ 固定语料写进评估索引（可反复执行）
python -m evals run    # 跑全套 golden set，出 JSON + Markdown 报告
```

**CI 模式**（`--embedding fake`，门禁本体）——确定性伪嵌入 + 专用索引先删后建：

```bash
python -m evals seed --recreate --embedding fake --index docmind_knowledge_eval_ci_v1
python -m evals run  --embedding fake --index docmind_knowledge_eval_ci_v1 --out evals/reports/ci
python -m evals compare --report evals/reports/ci/latest.json \
    --baseline evals/baselines/ci_baseline.json   # 非零退出码 = 门禁红
```

（一键入口 `make eval-ci`；协议与维护纪律见 backend/docs/eval-gate-phase1.md 的
「CI 门禁」一节。物理状态纪律：门禁每次从零重建专用索引、refresh 到 visible、
回读 count 断言 == 写入块数——不同 seed 物理状态间的分数摆动因此被消除。）

接线纪律：`--index/--org-id/--es-hosts` 等参数先写进环境变量，**再** import app ——
settings 在导入时读环境，这是唯一正确的顺序（沿 #279 执行者的 env 法）。

检索层口径（有意收窄）：直接调用 `HybridRetriever.retrieve`
（关键词+向量+RRF/MMR+后处理），**不经过** rerank / 语义缓存 / LLM 环节，
且 `openai_client=None`（无 LLM 改写 / HyDE）——保证可复现。

批次六十九新增 **rerank-enabled gate**（`run --rerank fake`）：在检索结果之后
调用真实的 `app.rag.reranker.rerank(..., local_model=DeterministicCrossEncoder())`，
用确定性 local 适配器覆盖 passage 构建、predict、稳定排序、rerank_score 与
provider 上报；报告 meta 记录 `rerank_mode/provider/status`，任一降级即红。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from .chunking import split_corpus_file
from .clauses import clause_definitions
from .deterministic_embedding import (
    CI_EMBEDDING_DIM,
    CI_EMBEDDING_ID,
    DeterministicEmbeddingClient,
)
from .deterministic_reranker import CI_RERANK_IMPL, DeterministicCrossEncoder
from .golden import GoldenSet, GoldenSetError, load_golden_set
from .harness import RetrievalObservation, run_eval
from .report import build_report, render_v15_report, write_json, write_markdown

DEFAULT_GOLDEN = Path(__file__).resolve().parent / "golden_set" / "clause_set_v1_5.json"
DEFAULT_INDEX = "docmind_knowledge_eval_v1"
DEFAULT_CI_INDEX = "docmind_knowledge_eval_ci_v1"
DEFAULT_ORG_ID = 9901
DEFAULT_OUT_DIR = "evals/reports"
DEFAULT_CI_REPORT = "evals/reports/ci/latest.json"
DEFAULT_CI_BASELINE = Path(__file__).resolve().parent / "baselines" / "ci_baseline.json"
EMBED_BATCH = 8

# --recreate 的护栏：只允许重建「专用评估索引」（名字含 eval）。
_RECREATE_INDEX_MARKER = "eval"

# CI 门禁的固定指标 schema（顺序即输出顺序）。kind：
#   floor = 实测必须 ≥ 基线（越高越好）；cap = 实测必须 ≤ 基线（越低越好）。
# 容差 = 0：固定协议（伪嵌入 + 先删后建 seed + refresh）下逐位确定性，
# 基线值 = 首次 stamp 时观测值；任何下跌即红、任何提升都放行。
CI_METRIC_SPECS: tuple[tuple[str, str, str], ...] = (
    ("clause_hit@1", "floor", "aggregates"),
    ("clause_hit@3", "floor", "aggregates"),
    ("clause_hit@5", "floor", "aggregates"),
    ("near_miss@5", "cap", "aggregates"),
    ("mrr", "floor", "aggregates"),
    ("empty_accuracy", "floor", "aggregates"),
    ("errors", "cap", "counts"),
)

# 报告 meta 与基线 protocol 必须逐键一致的协议字段（防拿 apples 对 oranges）。
PROTOCOL_KEYS: tuple[str, ...] = (
    "embedding_mode",
    "retriever_mode",
    "rerank_mode",
    "top_k",
    "dataset_id",
    "dataset_version",
)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m evals",
        description="DocMind RAG 检索评估（#208 评估门禁；CI 模式 = --embedding fake + seed --recreate）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--golden", default=str(DEFAULT_GOLDEN), help="golden set JSON 路径")
        sp.add_argument("--index", default=DEFAULT_INDEX, help="ES 索引名（经环境变量生效）")
        sp.add_argument(
            "--es-hosts",
            default=None,
            help="ES 地址；JSON 数组字符串或逗号分隔，如 '[\"http://localhost:9200\"]'",
        )
        sp.add_argument("--org-id", type=int, default=DEFAULT_ORG_ID, help="评估用组织 id")

    def add_embedding(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "--embedding",
            choices=("live", "fake"),
            default="live",
            help=(
                "嵌入后端：live=真实服务（本地真嵌入模式）；fake=确定性伪嵌入"
                f"（CI 模式；{CI_EMBEDDING_ID}，dim 固定 {CI_EMBEDDING_DIM}，无网络）"
            ),
        )

    sp_check = sub.add_parser("check", help="校验 golden set（不联网、不碰 ES）")
    add_common(sp_check)
    sp_check.add_argument("--verbose", action="store_true", help="逐条列出条目")

    sp_seed = sub.add_parser("seed", help="把固定语料分块/向量化/写入评估索引")
    add_common(sp_seed)
    add_embedding(sp_seed)
    sp_seed.add_argument("--dry-run", action="store_true", help="只展示分块结果，不写 ES")
    sp_seed.add_argument(
        "--recreate",
        action="store_true",
        help=(
            "CI 协议：先删后建专用评估索引（要求索引名含 'eval'），把索引物理状态"
            "从零固定——消除不同 seed 状态间的分数摆动"
        ),
    )

    sp_run = sub.add_parser("run", help="对全套 golden set 跑分并出报告")
    add_common(sp_run)
    add_embedding(sp_run)
    sp_run.add_argument("--top-k", type=int, default=None, help="覆盖数据集 top_k")
    sp_run.add_argument("--out", default=DEFAULT_OUT_DIR, help="报告输出目录")
    sp_run.add_argument(
        "--type",
        action="append",
        dest="types",
        default=None,
        help="只跑指定 golden 类型（可重复；如 --type graph_multihop）",
    )
    sp_run.add_argument(
        "--graph-db",
        default=None,
        help="graph 检索臂使用的 SQLite 图谱库路径（默认临时目录，跑完清理）",
    )
    sp_run.add_argument(
        "--retriever",
        choices=("hybrid", "dense", "graph", "lexical"),
        default="hybrid",
        help=(
            "检索基线：hybrid=HybridRetriever（关键词+向量+RRF/MMR+后处理，CI 门禁口径）；"
            "dense=纯向量余弦 top-k（无关键词/RRF/后处理，v1.5 对照基线）；"
            "graph=GraphRAG 图谱臂（SQLite 图谱真源，离线）；"
            "lexical=离线字符 bigram 基线（ES 不可用时对照）"
        ),
    )
    sp_run.add_argument(
        "--allow-empty",
        action="store_true",
        help="索引里没有该组织的数据时也继续跑（默认拒绝，防止产出误导性的全 miss 报告）",
    )
    sp_run.add_argument(
        "--rerank",
        choices=("off", "fake"),
        default="off",
        help=(
            "rerank 门禁：off=既有检索层口径（不经过 rerank）；"
            "fake=确定性 local 适配器跑真实 rerank 代码路径（无 torch/网络），"
            "报告记录 rerank_mode/provider/status，任一降级即非零退出码"
        ),
    )

    sp_report = sub.add_parser(
        "report",
        help="生成 v1.5 汇总报告（dense vs hybrid per-slice + 失败分类）",
    )
    sp_report.add_argument("--hybrid", required=True, help="hybrid run 的 latest.json")
    sp_report.add_argument("--dense", default=None, help="dense run 的 latest.json（可选）")
    sp_report.add_argument(
        "--out", default="evals/reports/v1.5", help="汇总报告输出目录（写 comparison.md）"
    )
    sp_report.add_argument(
        "--report-md",
        default=None,
        help="同时把同一份 Markdown 写到该路径（如 evals/REPORT.md）",
    )

    sp_cmp = sub.add_parser(
        "compare", help="把报告与 CI 基线比对（门禁：非零退出码 = 红；fail-closed）"
    )
    sp_cmp.add_argument("--report", default=DEFAULT_CI_REPORT, help="run 产出的报告 JSON")
    sp_cmp.add_argument(
        "--baseline", default=str(DEFAULT_CI_BASELINE), help="基线 JSON（入库工件）"
    )
    sp_cmp.add_argument(
        "--update-baseline",
        action="store_true",
        help=(
            "用本次报告重盖基线文件（有意识的显式操作：改基线=显式 PR 行为、评审可见）；"
            "报告含 errors 时拒绝"
        ),
    )
    return parser


def _apply_env(args: argparse.Namespace) -> None:
    if getattr(args, "index", None):
        os.environ["ELASTICSEARCH_INDEX_NAME"] = str(args.index)
    hosts = getattr(args, "es_hosts", None)
    if hosts:
        raw = hosts.strip()
        value = (
            raw
            if raw.startswith("[")
            else json.dumps([h.strip() for h in raw.split(",") if h.strip()])
        )
        os.environ["ELASTICSEARCH_HOSTS"] = value
    # CI 模式（--embedding fake）：VECTOR_DIMENSION 写死为伪嵌入维度并覆盖环境——
    # 索引 mapping 的 dense_vector dims 与向量必须同源，本机残留的
    # VECTOR_DIMENSION（如 live 模式的 1024）绝不能改变桶宽、进而在基线里摆动。
    if getattr(args, "embedding", "live") == "fake":
        prev = os.environ.get("VECTOR_DIMENSION")
        os.environ["VECTOR_DIMENSION"] = str(CI_EMBEDDING_DIM)
        if prev and prev != str(CI_EMBEDDING_DIM):
            print(
                f"[evals] fake 嵌入模式：VECTOR_DIMENSION 固定为 {CI_EMBEDDING_DIM}"
                f"（原环境值 {prev} 已覆盖）"
            )
        # 索引 mapping 的 _meta.embedding_model 也必须是伪嵌入标识——否则 CI 索引
        # 会被标记成宿主机的真实模型名，换机器后模型一致性校验会误报（#196）。
        # 同时关掉本地 embedding 分支：resolve_embedding_model() 在本地模式下
        # 优先 LOCAL_EMBEDDING_MODEL，宿主 .env 开启本地模式时同样会记录错模型。
        prev_local = os.environ.get("ENABLE_LOCAL_EMBEDDING")
        os.environ["ENABLE_LOCAL_EMBEDDING"] = "false"
        if prev_local and prev_local.lower() in ("1", "true", "yes", "on"):
            print(
                "[evals] fake 嵌入模式：ENABLE_LOCAL_EMBEDDING 已固定为 false"
                "（保证索引 _meta 记录伪嵌入标识）"
            )
        prev_model = os.environ.get("EMBEDDING_MODEL")
        os.environ["EMBEDDING_MODEL"] = CI_EMBEDDING_ID
        if prev_model and prev_model != CI_EMBEDDING_ID:
            print(
                f"[evals] fake 嵌入模式：EMBEDDING_MODEL 固定为 {CI_EMBEDDING_ID}"
                f"（原环境值 {prev_model} 已覆盖）"
            )
        # 伪嵌入不需要在线 key，但 embedding_service 单例在模块导入时构造
        # （#196 唯一构造点）；补占位 key 以通过构造，绝不会发起真实调用。
        # 空串同样视为未配置（`setdefault` 不会覆盖空串）。
        if not os.environ.get("EMBEDDING_API_KEY"):
            os.environ["EMBEDDING_API_KEY"] = "eval-fake-placeholder"
    # 评估链不碰 DB / JWT，但 Settings 在生产模式下要求这三键非空 ——
    # 缺省时补纯占位值（只过校验，不会有任何连接或签发发生）。
    os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    os.environ.setdefault("SECRET_KEY", "evals-placeholder-not-for-production-0000")
    os.environ.setdefault("JWT_SECRET_KEY", "evals-placeholder-not-for-production-0000")


def _load_golden(args: argparse.Namespace) -> GoldenSet | None:
    try:
        return load_golden_set(args.golden)
    except GoldenSetError as e:
        print(f"[evals] golden set 加载失败: {e}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------


def _corpus_index(golden: GoldenSet) -> dict[str, list[tuple[str, set[str]]]]:
    """语料 → {文件名: [(chunk, 定义位集合), ...]}（check 的权威口径）。"""
    index: dict[str, list[tuple[str, set[str]]]] = {}
    for fname in golden.corpus_files:
        text = (golden.corpus_dir / fname).read_text(encoding="utf-8")
        chunks = split_corpus_file(text)
        index[fname] = [(chunk, clause_definitions(chunk)) for chunk in chunks]
    return index


def _cmd_check(args: argparse.Namespace, golden: GoldenSet) -> int:
    positives = golden.positive_items()
    negatives = golden.negative_items()
    nm_count = sum(1 for it in positives if it.near_miss)
    by_type: dict[str, int] = {}
    for it in golden.items:
        by_type[it.type] = by_type.get(it.type, 0) + 1
    print(f"[evals] golden set OK: {golden.dataset_id} v{golden.version}")
    print(f"  条目: {len(golden.items)}（正例 {len(positives)} + 负例 {len(negatives)}）")
    print(f"  声明 near-miss 的正例: {nm_count}")
    print(f"  类型分布: {json.dumps(by_type, ensure_ascii=False)}")

    corpus = _corpus_index(golden)
    total_chunks = sum(len(chunks) for chunks in corpus.values())
    per_file_defs: dict[str, int] = {}
    for fname, chunks in corpus.items():
        defs = set().union(*(d for _, d in chunks)) if chunks else set()
        per_file_defs[fname] = len(defs)
    total_defs = sum(per_file_defs.values())
    print(
        f"  语料: {len(golden.corpus_files)} 个文件 @ {golden.corpus_dir}"
        f" / {total_chunks} chunks / {total_defs} 条 clause-level 定义（按文件计）"
    )
    if args.verbose:
        for fname, chunks in corpus.items():
            print(f"    {fname}: {len(chunks)} chunks, {per_file_defs[fname]} 条定义")

    # 题目引用必须能在语料的**恰好一个 chunk 定义位**上解析（重复定义会污染命中判定）。
    problems: list[str] = []
    for it in golden.items:
        for loc in list(it.gold) + list(it.near_miss):
            chunks = corpus[loc.file]
            defining = [chunk for chunk, defs in chunks if loc.clause in defs]
            if len(defining) != 1:
                problems.append(f"{it.id}: {loc.label()} 定义位出现 {len(defining)} 次（应为 1）")
    if problems:
        print("[evals] golden 引用无法唯一解析：", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 1
    print("  引用解析: 全部 gold/near-miss 均在语料中有唯一定义位 ✓")
    if args.verbose:
        for it in golden.items:
            gold = " ".join(loc.label() for loc in it.gold) or "-"
            print(f"    [{it.expect:5s}] {it.id:36s} gold={gold}")
    return 0


# ---------------------------------------------------------------------------
# seed（live）
# ---------------------------------------------------------------------------


def _require_embedding_service(mode: str):
    """获取评估用 embedding provider（索引/检索共用同一契约，issue #196）。

    - fake：确定性伪嵌入（固定 dim，无网络），包装成生产同款
      ``EmbeddingService``，维度校验/调用面与 live 完全一致；
    - live：与生产索引/检索共用 ``app.services.embedding_service`` 单例
      （模型/维度由配置唯一解析）。
    """
    try:
        from app.services.embedding_service import (
            EmbeddingConfig,
            EmbeddingService,
            embedding_service,
        )
    except RuntimeError as e:
        # 单例在模块导入时构造（唯一构造点）；缺 key 时会抛 RuntimeError。
        print(
            f"[evals] embedding 配置不可用：{e}\n"
            "  需要 EMBEDDING_API_KEY（或 DEEPSEEK_API_KEY）与 EMBEDDING_API_URL。"
            "示例（本地 Ollama）：\n"
            "  export EMBEDDING_API_URL=http://localhost:11434/v1 EMBEDDING_API_KEY=ollama\n"
            "  export EMBEDDING_MODEL=qwen3-embedding:0.6b VECTOR_DIMENSION=1024\n"
            "（或在 CI 模式用 --embedding fake，无需任何嵌入服务）",
            file=sys.stderr,
        )
        return None

    if mode == "fake":
        print(
            f"[evals] 嵌入模式：fake（{CI_EMBEDDING_ID}，固定 dim={CI_EMBEDDING_DIM}）"
            "——确定性伪嵌入，无网络、无 Ollama"
        )
        return EmbeddingService(
            config=EmbeddingConfig(
                client=DeterministicEmbeddingClient(),
                model=CI_EMBEDDING_ID,
                dimension=CI_EMBEDDING_DIM,
                source="fake",
            )
        )
    # live：唯一真源（与生产索引路径同一实例/同一模型/同一维度契约）。
    return embedding_service


def _recreate_guard(index_name: str) -> str | None:
    """`--recreate` 的护栏：只允许重建名字含 'eval' 的专用评估索引。

    先删后建是破坏性操作；runner 的默认索引与 CI 索引都含 'eval'，
    这道护栏防的是「误把 --recreate 指向生产知识库索引」这一类不可逆事故。
    """
    if _RECREATE_INDEX_MARKER in index_name.lower():
        return None
    return (
        f"--recreate 会先删除再重建索引 {index_name!r}；为防误删生产数据，"
        f"仅允许索引名包含 {_RECREATE_INDEX_MARKER!r} 的专用评估索引。"
        f"请改用评估索引名（如 {DEFAULT_CI_INDEX}），或去掉 --recreate。"
    )


def _seed_readback_error(expected: int, actual: int) -> str | None:
    """seed 的 doc 数断言（CI 协议的一部分）：回读 count 必须等于写入块数。"""
    if actual == expected:
        return None
    return f"回读不一致（期望 {expected}，得到 {actual}）——先不要跑 run，检查 ES。"


async def _embed_texts(embed_service, texts: list[str]) -> list[list[float]]:
    """批量取向量（走统一 EmbeddingService：同 client/model/维度校验）。

    批量失败时降级为逐条——本地 Ollama 对批量支持不一致。
    """
    vectors: list[list[float]] = []
    for start in range(0, len(texts), EMBED_BATCH):
        batch = [t.replace("\n", " ") for t in texts[start : start + EMBED_BATCH]]
        try:
            vectors.extend(await embed_service.get_embeddings(batch))
        except Exception as batch_err:  # noqa: BLE001 — 降级逐条重试
            if len(batch) == 1:
                raise RuntimeError(f"embedding 调用失败: {batch_err}") from batch_err
            for text in batch:
                vectors.extend(await embed_service.get_embeddings([text]))
    return vectors


async def _close_clients(embed) -> None:
    """关掉 ES 与 embedding 客户端（含异常路径）——防 aiohttp 会话泄漏告警。"""
    from app.core.elasticsearch import close_elasticsearch

    try:
        await close_elasticsearch()
    except Exception:  # noqa: BLE001 — 关停失败不应再抛
        pass
    # embed 可能是 EmbeddingService（统一契约）或裸客户端；都尝试关底层 client。
    client = getattr(embed, "client", embed)
    close = getattr(client, "close", None)
    if close is not None:
        try:
            await close()
        except Exception:  # noqa: BLE001
            pass


def _seed_source(
    *,
    fname: str,
    chunk: str,
    vector: list[float],
    organization_id: str,
    document_id: str,
    chunk_index: int,
) -> dict:
    """评估索引的 _source 契约：E（content/chunk_text）+ 可信 O（original_text）。

    当前 fixture 的每个 chunk 同时充当 E 与 O（语料是纯原文，无增强前缀）。
    未来若引入 E≠O 的语料，必须在此拆分两种正文并分别标注 provenance，
    不能让 E 冒充 O。
    """
    return {
        "content": chunk,
        "chunk_text": chunk,
        "original_text": chunk,
        "text_provenance": "parser_original",
        "embedding": vector,
        "organization_id": organization_id,
        "document_id": document_id,
        "filename": fname,
        "file_type": "md",
        "file_size": len(chunk.encode("utf-8")),
        "upload_time": "2026-10-09T00:00:00+00:00",
        "user_id": "eval-seed",
        "metadata": {"chunk_index": chunk_index, "source": "evals/corpus"},
    }


async def _cmd_seed_async(args: argparse.Namespace, golden: GoldenSet) -> int:
    from app.core.config import settings
    from app.core.elasticsearch import (
        ElasticsearchTools,
        get_elasticsearch,
        get_index_error,
        init_elasticsearch,
    )

    index = settings.ELASTICSEARCH_INDEX_NAME
    org = str(args.org_id)

    if args.dry_run:
        for fname in golden.corpus_files:
            text = (golden.corpus_dir / fname).read_text(encoding="utf-8")
            chunks = split_corpus_file(text)
            print(f"[dry-run] {fname}: {len(chunks)} chunks")
            for i, chunk in enumerate(chunks):
                print(f"  c{i:02d}: {chunk.splitlines()[0][:60]}")
        return 0

    await init_elasticsearch()
    if args.recreate:
        # CI 协议（先删后建）：物理状态从零固定——实测不同 seed 状态间 BM25
        # 统计会因 tombstone/merge 时机摆动（评审 Minor-6），任何基线比对都必须
        # 在同一物理状态下做；每次重建 + 无删除 = 该状态可复现。
        guard = _recreate_guard(index)
        if guard:
            print(f"[evals] {guard}", file=sys.stderr)
            return 2
        from app.core.elasticsearch import recreate_knowledge_index

        try:
            ok = await recreate_knowledge_index(confirm=True)
        except RuntimeError as e:  # get_elasticsearch() 在连接失败时抛
            print(f"[evals] ES 不可用，无法重建索引: {e}", file=sys.stderr)
            return 2
        if not ok:
            print(f"[evals] 索引重建失败（{index}）——详情见日志。", file=sys.stderr)
            return 2
        print(f"[seed] 先删后建：索引 {index} 已重建（mapping/settings 按当前配置）")
    err = get_index_error()
    if err:
        print(f"[evals] ES 索引不可用: {err}", file=sys.stderr)
        return 2
    embed = _require_embedding_service(getattr(args, "embedding", "live"))
    if embed is None:
        return 2
    try:
        client = await get_elasticsearch()

        if args.recreate:
            # 协议断言：重建后索引必须为空（先删后建真的生效了）。
            c0 = await client.count(index=index)
            n0 = int(c0.get("count", 0))
            if n0 != 0:
                print(
                    f"[evals] 重建后索引应空（count=0），实际 {n0} —— 中止（协议断言失败）。",
                    file=sys.stderr,
                )
                return 3
            print("[seed] 重建后 count=0 断言通过")

        actions: list[dict] = []
        dim = settings.VECTOR_DIMENSION
        for fname in golden.corpus_files:
            text = (golden.corpus_dir / fname).read_text(encoding="utf-8")
            chunks = split_corpus_file(text)
            document_id = f"eval-{Path(fname).stem}"
            vectors = await _embed_texts(embed, chunks)
            for i, (chunk, vec) in enumerate(zip(chunks, vectors, strict=True)):
                if len(vec) != dim:
                    print(
                        f"[evals] 向量维度不符：{fname} chunk {i} 得到 {len(vec)}，"
                        f"VECTOR_DIMENSION={dim}。请对齐配置后重试（不改动已有数据）。",
                        file=sys.stderr,
                    )
                    return 2
                actions.append(
                    {
                        "_index": index,
                        "_id": f"{document_id}:c{i:02d}",
                        "_source": _seed_source(
                            fname=fname,
                            chunk=chunk,
                            vector=vec,
                            organization_id=org,
                            document_id=document_id,
                            chunk_index=i,
                        ),
                    }
                )
            # 幂等：先清同文档旧数据再写入（同 worker 的 delete_by_query 惯例）
            await client.delete_by_query(
                index=index, query={"term": {"document_id": document_id}}, refresh=True
            )
            print(f"[seed] {fname}: {len(chunks)} chunks → document_id={document_id}")

        await ElasticsearchTools.bulk_index_documents(actions)
        # bulk 默认不刷新：先 refresh 再回读，否则 count 会看到陈旧段（冒烟实测过）
        await client.indices.refresh(index=index)
        count = await client.count(index=index, query={"term": {"organization_id": org}})
        n = int(count.get("count", 0))
        expected = len(actions)
        print(f"[seed] 完成：写入 {len(actions)} chunks，回读 count(org={org})={n}")
        readback_err = _seed_readback_error(expected, n)
        if readback_err:
            print(f"[evals] {readback_err}", file=sys.stderr)
            return 3
        # doc 数断言（CI 协议的另一半）：组织内 distinct document_id 数 == 语料文件数
        docs_res = await client.search(
            index=index,
            size=0,
            query={"term": {"organization_id": org}},
            aggs={"docs": {"cardinality": {"field": "document_id"}}},
        )
        n_docs = int(docs_res["aggregations"]["docs"]["value"])
        expected_docs = len(golden.corpus_files)
        print(f"[seed] doc 数断言：distinct document_id={n_docs}（期望 {expected_docs}）")
        if n_docs != expected_docs:
            print(
                f"[evals] doc 数断言失败（期望 {expected_docs}，得到 {n_docs}）——中止。",
                file=sys.stderr,
            )
            return 3
        return 0
    finally:
        await _close_clients(embed)


# ---------------------------------------------------------------------------
# run（live / fake；hybrid 或 dense 基线）
# ---------------------------------------------------------------------------


def _corpus_digest(golden: GoldenSet) -> str:
    """语料内容指纹（文件名+字节，排序后 sha256）——对外引用数字的语料标识。

    **行尾归一化**：Windows 工作区（core.autocrlf）读到 CRLF，而 CI/Linux
    checkout 是 LF；若直接对原始字节做 sha256，同一语料在两种环境下会得到
    不同指纹，compare 的协议校验会把 CI 误判成 apples-or-oranges。因此先把
    CRLF 归一为 LF 再哈希（内容语义不变，跨平台稳定）。
    """
    digest = hashlib.sha256()
    for fname in sorted(golden.corpus_files):
        digest.update(fname.encode("utf-8"))
        digest.update(b"\0")
        data = (golden.corpus_dir / fname).read_bytes().replace(b"\r\n", b"\n")
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest()


def _git_commit() -> str | None:
    """当前代码/语料提交（拿不到就返回 None，不阻断跑分）。"""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except Exception:  # noqa: BLE001 — provenance 拿不到不阻断
        pass
    return None


async def _dense_retrieve(embed, query: str, org_id: int, top_k: int) -> RetrievalObservation:
    """dense-only 基线：查询向量 × ES cosine top-k（无关键词/RRF/后处理）。

    与生产向量臂同样的 ``cosineSimilarity + 1.0`` 与 min_score=1.15；不做
    HybridRetriever 的质量闸门——这正是「dense 基线」与「hybrid」的差异所在。
    """
    from app.core.elasticsearch import ElasticsearchTools

    query_vector = await embed.embed_query(query)
    if not query_vector:
        return RetrievalObservation(results=[], strategy="dense", degraded=["embedding_empty"])
    es_query = {
        "size": top_k,
        "min_score": 1.15,
        "query": {
            "script_score": {
                "query": {
                    "bool": {
                        "filter": [
                            {"term": {"organization_id": str(org_id)}},
                            {"exists": {"field": "embedding"}},
                        ]
                    }
                },
                "script": {
                    "source": "cosineSimilarity(params.query_vector, 'embedding') + 1.0",
                    "params": {"query_vector": query_vector},
                },
            }
        },
        "_source": [
            "content",
            "chunk_text",
            "original_text",
            "text_provenance",
            "filename",
            "document_id",
            "chunk_index",
            "upload_time",
        ],
    }
    res = await ElasticsearchTools.search_documents(es_query)
    hits = res.get("hits", {}).get("hits", [])
    results = []
    for hit in hits:
        source = hit.get("_source") or {}
        results.append(
            {
                "content": source.get("content") or source.get("chunk_text") or "",
                "original_text": source.get("original_text"),
                "text_provenance": source.get("text_provenance"),
                "filename": source.get("filename") or "",
                "document_id": source.get("document_id"),
                "chunk_index": source.get("chunk_index"),
                "score": hit.get("_score"),
            }
        )
    return RetrievalObservation(results=results, strategy="dense")


def _cmd_run_preflight(client_count: int, args: argparse.Namespace) -> int | None:
    if client_count > 0 or args.allow_empty:
        return None
    print(
        f"[evals] 索引里组织 {args.org_id} 的文档数为 0 —— 拒绝跑分（会产出误导性的全 miss 报告）。\n"
        f"  请先 `python -m evals seed`（或换 --index/--org-id）；确要空跑加 --allow-empty。",
        file=sys.stderr,
    )
    return 2


def _selected_items(golden: GoldenSet, types: list[str] | None) -> list:
    """按 golden 类型切片（`--type`）；空 = 全套。"""
    wanted = {value for value in (types or []) if value}
    if not wanted:
        return list(golden.items)
    return [item for item in golden.items if item.type in wanted]


def rerank_gate_problems(runs) -> list[str]:
    """rerank 门禁的判别函数：确定性 local 路径必须真实覆盖且不得降级。

    ``runs`` 为空（没跑任何条目）同样失败——空集不能证明 rerank 路径被覆盖。
    """
    providers = sorted({r.rerank_provider for r in runs if r.rerank_provider})
    degraded_items = [r.item.id for r in runs if r.rerank_degraded]
    problems: list[str] = []
    if "local" not in providers:
        problems.append(f"rerank provider 未覆盖 local：providers={providers or None}")
    if degraded_items:
        problems.append(f"rerank 发生降级：{degraded_items[:5]}")
    if not runs:
        problems.append("没有运行任何条目，无法证明 rerank 路径被覆盖")
    return problems


def wrap_retrieve_with_rerank(base_retrieve):
    """给任意检索分支（hybrid/dense/graph/lexical）套上真实 rerank 路径。

    批次六十九评审修复：此前 wrapper 只在 ES 分支定义，graph/lexical 分支
    既没有 ``rerank_impl`` 也不执行门禁断言。该 helper 与分支无关，统一注入
    确定性 local 适配器；provider/status 逐条写入 ``RetrievalObservation``。
    """
    from app.rag.reranker import rerank as _rerank_hits

    adapter = DeterministicCrossEncoder()

    async def rerank_retrieve(query: str, k: int) -> RetrievalObservation:
        obs = await base_retrieve(query, k)
        ordered, info = await _rerank_hits(query, list(obs.results or []), local_model=adapter)
        return RetrievalObservation(
            results=list(ordered or []),
            strategy=obs.strategy,
            degraded=list(obs.degraded),
            rerank_provider=info.get("provider"),
            rerank_status=info.get("status"),
            rerank_degraded=info.get("status") == "degraded",
        )

    return rerank_retrieve


async def _cmd_run_async(args: argparse.Namespace, golden: GoldenSet) -> int:
    import shutil
    import tempfile

    from app.core.config import settings
    from evals.harness import RetrievalObservation

    retriever_mode = getattr(args, "retriever", "hybrid")
    rerank_mode = getattr(args, "rerank", "off")
    rerank_impl: str | None = None
    items = _selected_items(golden, getattr(args, "types", None))
    if not items:
        print("[evals] --type 过滤后无可用用例", file=sys.stderr)
        return 2
    top_k = args.top_k or golden.top_k
    mode = getattr(args, "embedding", "live")
    embed = None
    graph_engine = None
    temp_graph_dir: Path | None = None
    es_version: str | None = None
    index_name = settings.ELASTICSEARCH_INDEX_NAME
    doc_count = len(golden.corpus_files)

    if retriever_mode in ("graph", "lexical"):
        from evals.graph_harness import (
            build_graph_database,
            fused_retrieve_fn,
            lexical_retrieve_fn,
        )

        if retriever_mode == "graph":
            if getattr(args, "graph_db", None):
                db_path = Path(args.graph_db)
                db_path.parent.mkdir(parents=True, exist_ok=True)
            else:
                temp_graph_dir = Path(tempfile.mkdtemp(prefix="docmind-graph-eval-"))
                db_path = temp_graph_dir / "graph_eval.db"
            graph_engine, factory = await build_graph_database(golden, db_path)
            retrieve = fused_retrieve_fn(golden, factory)
            index_name = f"sqlite-graph-eval:{db_path.name}"
            mode = "fake"
        else:
            retrieve = lexical_retrieve_fn(golden)
            index_name = "offline-lexical"
            mode = "fake"
        if rerank_mode == "fake":
            retrieve = wrap_retrieve_with_rerank(retrieve)
            rerank_impl = CI_RERANK_IMPL
        print(
            f"[evals] 跑分中：{len(items)} 条 × top_k={top_k} "
            f"（检索器={retriever_mode}，无 LLM 辅助，嵌入={mode}）"
        )
        runs = await run_eval(items, retrieve, top_k)
        if graph_engine is not None:
            await graph_engine.dispose()
        if temp_graph_dir is not None:
            shutil.rmtree(temp_graph_dir, ignore_errors=True)
    else:
        from app.core.elasticsearch import (
            get_elasticsearch,
            get_index_error,
            init_elasticsearch,
        )
        from app.rag.retriever import HybridRetriever

        await init_elasticsearch()
        err = get_index_error()
        if err:
            print(f"[evals] ES 索引不可用: {err}", file=sys.stderr)
            return 2
        embed = _require_embedding_service(mode)
        if embed is None:
            return 2
        try:
            client = await get_elasticsearch()

            count = await client.count(
                index=settings.ELASTICSEARCH_INDEX_NAME,
                query={"term": {"organization_id": str(args.org_id)}},
            )
            doc_count = int(count.get("count", 0))
            rc = _cmd_run_preflight(doc_count, args)
            if rc is not None:
                return rc

            try:
                info = await client.info()
                es_version = str((info.get("version") or {}).get("number") or "") or None
            except Exception:  # noqa: BLE001 — 版本只是 provenance，拿不到不阻断
                es_version = None

            if retriever_mode == "dense":

                async def retrieve(query: str, k: int) -> RetrievalObservation:
                    return await _dense_retrieve(embed, query, args.org_id, k)

            else:
                retriever = HybridRetriever(openai_client=None, embedding_provider=embed)

                async def retrieve(query: str, k: int) -> RetrievalObservation:
                    docs, _qv, debug, degraded = await retriever.retrieve(
                        query, args.org_id, k, debug=True
                    )
                    strategy = debug.get("strategy") if isinstance(debug, dict) else None
                    return RetrievalObservation(
                        results=list(docs or []),
                        strategy=strategy,
                        degraded=list(degraded or []),
                    )

            # 批次六十九：rerank-enabled gate。在检索之后调用**真实** rerank 路径，
            # 用确定性 local 适配器替代 torch 模型（passage 构建/predict/排序/分数
            # 全部照常执行）。provider/status 逐条记录到报告，降级即红。
            # 所有检索分支（hybrid/dense/graph/lexical）共用同一 wrapper。
            if rerank_mode == "fake":
                retrieve = wrap_retrieve_with_rerank(retrieve)
                rerank_impl = CI_RERANK_IMPL

            print(
                f"[evals] 跑分中：{len(items)} 条 × top_k={top_k} "
                f"（index={settings.ELASTICSEARCH_INDEX_NAME} org={args.org_id} "
                f"org 文档数={doc_count}，检索器={retriever_mode}，无 LLM 辅助，嵌入={mode}）"
            )
            runs = await run_eval(items, retrieve, top_k)
        finally:
            await _close_clients(embed)

    # 批次六十九评审修复：门禁断言对 hybrid/dense/graph/lexical 全部分支生效。
    if rerank_mode == "fake":
        problems = rerank_gate_problems(runs)
        if problems:
            print(
                "[evals] rerank gate FAILED：" + "；".join(problems),
                file=sys.stderr,
            )
            return 1

    # 分块数（协议记录：CI 基线的 seed 回读断言正是按这些数校验的）
    corpus_chunks = {
        fname: len(split_corpus_file((golden.corpus_dir / fname).read_text(encoding="utf-8")))
        for fname in golden.corpus_files
    }
    corpus_defs = 0
    for fname in golden.corpus_files:
        chunks = split_corpus_file((golden.corpus_dir / fname).read_text(encoding="utf-8"))
        corpus_defs += len(set().union(*(clause_definitions(c) for c in chunks))) if chunks else 0
    if retriever_mode == "graph":
        retriever_label = "LexicalProxyHybrid+GraphRetriever RRF (SQLite graph truth, LLM off)"
    elif retriever_mode == "lexical":
        retriever_label = "OfflineLexicalRetriever (char-bigram overlap, no ES)"
    elif retriever_mode == "dense":
        retriever_label = (
            f"DenseRetriever (cosine only, {mode} embedding {CI_EMBEDDING_ID}, LLM off)"
            if mode == "fake"
            else "DenseRetriever (cosine only, live embedding, LLM off)"
        )
    elif mode == "fake":
        retriever_label = f"HybridRetriever.retrieve (CI 确定性伪嵌入 {CI_EMBEDDING_ID}, LLM off)"
    else:
        retriever_label = "HybridRetriever.retrieve (live, LLM off)"
    report = build_report(
        golden,
        runs,
        index=index_name,
        org_id=args.org_id,
        top_k=top_k,
        retriever_label=retriever_label,
        retriever_mode=retriever_mode,
        embedding_mode=mode,
        es_version=es_version,
        corpus_chunks=corpus_chunks,
        corpus_defs=corpus_defs,
        corpus_digest=_corpus_digest(golden),
        git_commit=_git_commit(),
        provenance_mode=settings.RAG_SOURCE_PROVENANCE_MODE,
        rerank_mode=rerank_mode,
        rerank_impl=rerank_impl,
    )
    out_dir = Path(args.out)
    json_path = write_json(report, out_dir / "latest.json")
    md_path = write_markdown(report, out_dir / "latest.md")

    agg = report["aggregates"]
    counts = agg["counts"]

    def pct(v):
        return "n/a" if v is None else f"{v:.1%}"

    print("─" * 60)
    print(f"ClauseHit@1 = {pct(agg['clause_hit@1'])}")
    print(f"ClauseHit@3 = {pct(agg['clause_hit@3'])}")
    print(
        f"ClauseHit@{top_k} = {pct(agg[f'clause_hit@{top_k}'])}  "
        f"95%CI={agg['clause_hit_ci95']}  (正例 {counts['positives']})"
    )
    print(
        f"NearMiss@{top_k} = {pct(agg[f'near_miss@{top_k}'])}  "
        f"(声明 {counts['positives_with_near_miss']}，越低越好)"
    )
    print(
        f"MRR = {agg['mrr']}  EmptyAcc = {pct(agg['empty_accuracy'])} (负例 {counts['negatives']})"
    )
    if counts["errors"]:
        print(f"错误 {counts['errors']} 条: {agg['error_items']}")
    print(f"报告: {json_path} / {md_path}")
    return 0


# ---------------------------------------------------------------------------
# compare（CI 门禁本体；fail-closed）
# ---------------------------------------------------------------------------


class CompareError(ValueError):
    """报告/基线结构或协议不一致 —— 一律按失败处理（fail-closed），绝不静默放行。"""


def _load_json(path: str | Path, what: str) -> object:
    p = Path(path)
    if not p.is_file():
        raise CompareError(f"{what} 不存在: {p}")
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise CompareError(f"{what} 不是合法 JSON: {p}: {e}") from e


def validate_baseline(baseline: object) -> dict:
    """基线文件的 schema 校验（宁严勿松：缺键/多键/类型不对一律拒绝）。"""
    if not isinstance(baseline, dict):
        raise CompareError("基线顶层必须是对象")
    protocol = baseline.get("protocol")
    if not isinstance(protocol, dict):
        raise CompareError("基线缺少 protocol 对象")
    for key in PROTOCOL_KEYS:
        if key not in protocol:
            raise CompareError(f"基线 protocol 缺少 {key}")
    if not isinstance(protocol.get("corpus_chunks"), dict):
        raise CompareError("基线 protocol 缺少 corpus_chunks（分块协议记录）")
    metrics = baseline.get("metrics")
    if not isinstance(metrics, dict):
        raise CompareError("基线缺少 metrics 对象")
    want = {name for name, _, _ in CI_METRIC_SPECS}
    missing = want - set(metrics)
    extra = set(metrics) - want
    if missing or extra:
        raise CompareError(
            f"基线 metrics 与固定 schema 不符：缺少 {sorted(missing)} / 多余 {sorted(extra)}"
        )
    for name, kind, _section in CI_METRIC_SPECS:
        entry = metrics[name]
        if not isinstance(entry, dict) or entry.get("kind") != kind:
            raise CompareError(f"基线 metrics[{name}] 必须为 {{kind: {kind!r}, value: ...}}")
        value = entry.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise CompareError(f"基线 metrics[{name}].value 必须是数值，得到 {value!r}")
    return baseline


def _metric_actual(report: dict, name: str, section: str):
    aggregates = report.get("aggregates")
    if not isinstance(aggregates, dict):
        raise CompareError("报告缺少 aggregates 对象")
    if section == "counts":
        counts = aggregates.get("counts")
        if not isinstance(counts, dict) or "errors" not in counts:
            raise CompareError("报告 aggregates.counts.errors 缺失")
        return counts["errors"]
    if name not in aggregates:
        raise CompareError(f"报告 aggregates 缺少指标 {name}")
    return aggregates[name]


def _protocol_mismatches(report: dict, baseline: dict) -> list[str]:
    meta = report.get("meta")
    if not isinstance(meta, dict):
        raise CompareError("报告缺少 meta 对象")
    protocol = baseline["protocol"]
    out: list[str] = []
    for key in PROTOCOL_KEYS:
        reported, expected = meta.get(key), protocol.get(key)
        if reported != expected:
            out.append(f"{key}: 报告={reported!r} 基线={expected!r}")
    if meta.get("corpus_chunks") != protocol.get("corpus_chunks"):
        out.append(
            f"corpus_chunks: 报告={meta.get('corpus_chunks')!r} "
            f"基线={protocol.get('corpus_chunks')!r}"
        )
    return out


def compare_report(report: dict, baseline: dict) -> list[dict]:
    """逐项对比（纯函数）。结构/协议问题抛 CompareError；返回逐项判定行。

    容差 = 0：floor 用 ``实测 >= 基线``、cap 用 ``实测 <= 基线``——基线值就是
    固定协议下的观测值，相等即通过（任何下跌即红、任何提升都放行）。
    指标为 None（分母为 0 / 全部错误）按失败处理。
    """
    validate_baseline(baseline)
    mismatches = _protocol_mismatches(report, baseline)
    if mismatches:
        raise CompareError("报告与基线协议不一致：" + "；".join(mismatches))
    # rerank 门禁的纵深防御：即使 runner 内的覆盖断言被绕过，报告声称
    # rerank_mode=fake 却没有 local provider（或标记降级）时，compare 仍然红。
    meta = report.get("meta")
    if isinstance(meta, dict) and meta.get("rerank_mode") == "fake":
        if meta.get("rerank_provider") != "local" or meta.get("rerank_degraded"):
            raise CompareError(
                "rerank_mode=fake 但报告未证明 local 覆盖："
                f"provider={meta.get('rerank_provider')!r} "
                f"degraded={meta.get('rerank_degraded')!r}"
            )
    rows: list[dict] = []
    for name, kind, section in CI_METRIC_SPECS:
        expected = baseline["metrics"][name]["value"]
        actual = _metric_actual(report, name, section)
        if actual is None:
            rows.append(
                {
                    "name": name,
                    "kind": kind,
                    "expected": expected,
                    "actual": None,
                    "verdict": "fail",
                    "note": "指标为 None（分母为 0 / 全部错误）",
                }
            )
            continue
        if isinstance(actual, bool) or not isinstance(actual, (int, float)):
            raise CompareError(f"报告指标 {name} 类型异常: {actual!r}")
        ok = actual >= expected if kind == "floor" else actual <= expected
        note = ""
        if not ok:
            delta = actual - expected
            note = f"越界 {delta:+.4f}（{'应为 ≥' if kind == 'floor' else '应为 ≤'} {expected}）"
        rows.append(
            {
                "name": name,
                "kind": kind,
                "expected": expected,
                "actual": actual,
                "verdict": "pass" if ok else "fail",
                "note": note,
            }
        )
    return rows


def stamp_baseline(report: dict) -> dict:
    """从报告生成基线 dict（floors/caps = 本次观测值；容差 0 的口径即在此固化）。"""
    meta = report.get("meta")
    if not isinstance(meta, dict):
        raise CompareError("报告缺少 meta 对象")
    for key in PROTOCOL_KEYS:
        if key not in meta:
            raise CompareError(f"报告 meta 缺少协议字段 {key}（旧版报告不能盖基线）")
    if not isinstance(meta.get("corpus_chunks"), dict) or not meta["corpus_chunks"]:
        raise CompareError("报告 meta 缺少 corpus_chunks")
    metrics: dict = {}
    for name, kind, section in CI_METRIC_SPECS:
        actual = _metric_actual(report, name, section)
        if actual is None:
            raise CompareError(f"指标 {name} 为 None，拒绝盖基线")
        if name == "errors" and int(actual) != 0:
            raise CompareError(f"报告含 errors={actual}，拒绝盖基线（先修回归）")
        metrics[name] = {"kind": kind, "value": actual}
    return {
        "baseline_id": "ci-gate-v1",
        "description": (
            "CI 评估门禁基线（#208 第⑤步）。运行协议 = 专用评估索引先删后建 + "
            f"确定性伪嵌入 {CI_EMBEDDING_ID}(dim={CI_EMBEDDING_DIM}) + 无 LLM；此文件是门禁的"
            "唯一真相——更新它等于接受一次行为变化，属显式 PR 行为（评审可见）。"
        ),
        "tolerance": "0（固定协议下确定性：floor 实测≥基线、cap 实测≤基线，相等即通过）",
        "protocol": {
            "embedding_mode": meta["embedding_mode"],
            "retriever_mode": meta.get("retriever_mode", "hybrid"),
            "rerank_mode": meta.get("rerank_mode", "off"),
            "rerank_impl": meta.get("rerank_impl"),
            "embedding_impl": f"{CI_EMBEDDING_ID} (dim={CI_EMBEDDING_DIM})",
            "dataset_id": meta["dataset_id"],
            "dataset_version": meta["dataset_version"],
            "top_k": meta["top_k"],
            "index": meta.get("index"),
            "es_version": meta.get("es_version"),
            "corpus_chunks": meta["corpus_chunks"],
            "corpus_digest": meta.get("corpus_digest"),
            "seed": "recreate(先删后建) → bulk → refresh → 回读 count==写入块数 且 distinct doc==语料文件数",
        },
        "stamped_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "stamped_note": "由 python -m evals compare --update-baseline 生成",
        "metrics": metrics,
    }


def _cmd_compare(args: argparse.Namespace) -> int:
    in_ci = os.environ.get("GITHUB_ACTIONS") == "true"
    try:
        report = _load_json(args.report, "报告")
    except CompareError as e:
        print(f"[evals] 门禁比对前置检查失败（fail-closed）：{e}", file=sys.stderr)
        return 2
    if not isinstance(report, dict):
        print("[evals] 门禁比对前置检查失败（fail-closed）：报告顶层必须是对象", file=sys.stderr)
        return 2

    if args.update_baseline:
        old: dict | None = None
        try:
            loaded = _load_json(args.baseline, "基线")
            old = validate_baseline(loaded)
        except CompareError as e:
            print(f"[evals] 旧基线不可用（将新建）：{e}")
        try:
            new = stamp_baseline(report)
        except CompareError as e:
            print(f"[evals] 拒绝盖基线（fail-closed）：{e}", file=sys.stderr)
            return 2
        # 保留旧基线的人工标识/描述（例如 v1.5 hybrid/dense 对照基线）——
        # stamp 只负责指标与协议，不该把 baseline_id 改回 CI 门禁默认值。
        if old is not None:
            for key in ("baseline_id", "description"):
                if old.get(key):
                    new[key] = old[key]
        print(
            f"[evals] 盖基线（有意识操作）：{args.baseline}"
            "——改基线=显式 PR 行为，请把本文件的 diff 放进 PR 供评审。"
        )
        if old is not None:
            for name, _kind, _section in CI_METRIC_SPECS:
                old_v = old["metrics"].get(name, {}).get("value")
                new_v = new["metrics"][name]["value"]
                mark = "" if old_v == new_v else "   ← 变化"
                print(f"  {name:18s} {old_v} → {new_v}{mark}")
        p = Path(args.baseline)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(new, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[evals] 基线已写入：{p}（stamped_at={new['stamped_at']}）")
        return 0

    try:
        baseline = validate_baseline(_load_json(args.baseline, "基线"))
        rows = compare_report(report, baseline)
    except CompareError as e:
        print(f"[evals] 门禁比对前置检查失败（fail-closed）：{e}", file=sys.stderr)
        if in_ci:
            print(f"::error::Eval Gate 前置检查失败：{e}")
        return 2

    meta = report["meta"]
    print(
        f"[evals] CI 门禁比对：报告={args.report}（{meta.get('embedding_mode')} 模式，"
        f"生成于 {meta.get('generated_at')}）"
    )
    print(f"[evals] 基线={args.baseline}（stamped_at={baseline.get('stamped_at')}，容差=0）")
    print(f"  {'指标':<18s} {'要求':<8s} {'基线':>10s} {'实测':>10s}  判定")
    breaches: list[dict] = []
    for row in rows:
        requirement = "≥" if row["kind"] == "floor" else "≤"
        if row["actual"] is None:
            actual_str = "None"
        elif isinstance(row["actual"], float):
            actual_str = f"{row['actual']:.4f}"
        else:
            actual_str = f"{row['actual']}"
        expected_str = (
            f"{row['expected']:.4f}" if isinstance(row["expected"], float) else f"{row['expected']}"
        )
        verdict = "PASS" if row["verdict"] == "pass" else "FAIL"
        line = (
            f"  {row['name']:<18s} {requirement:<8s} {expected_str:>10s} {actual_str:>10s}"
            f"  {verdict}{('  ' + row['note']) if row['note'] else ''}"
        )
        print(line)
        if row["verdict"] != "pass":
            breaches.append(row)

    if breaches:
        for row in breaches:
            msg = (
                f"Eval Gate 越界：{row['name']} 实测={row['actual']} "
                f"{'<' if row['kind'] == 'floor' else '>'} 基线={row['expected']}"
                f"{'（' + row['note'] + '）' if row['note'] else ''}"
            )
            print(f"[evals] 门禁失败：{msg}", file=sys.stderr)
            if in_ci:
                print(f"::error::{msg}")
        print(
            f"[evals] CI 门禁失败：{len(breaches)}/{len(rows)} 项越界。"
            "若这是有意的行为变化：更新基线放到同一个 PR（python -m evals compare "
            "--update-baseline，或 make eval-ci-baseline），基线 diff 供评审核对；"
            "若是回归：修代码而不是改基线。",
            file=sys.stderr,
        )
        return 1
    print(f"[evals] CI 门禁通过：{len(rows)}/{len(rows)} 项达标（容差 0）")
    return 0


# ---------------------------------------------------------------------------
# report（v1.5 汇总：per-slice 对比 + 失败分类）
# ---------------------------------------------------------------------------


def _report_protocol(report: dict) -> dict:
    meta = report.get("meta")
    if not isinstance(meta, dict):
        raise CompareError("报告缺少 meta 对象")
    for key in (
        "dataset_id",
        "dataset_version",
        "top_k",
        "retriever_mode",
        "embedding_mode",
        "rerank_mode",
    ):
        if key not in meta:
            raise CompareError(f"报告 meta 缺少 {key}")
    return meta


def _cmd_report(args: argparse.Namespace) -> int:
    try:
        hybrid = _load_json(args.hybrid, "hybrid 报告")
        dense = _load_json(args.dense, "dense 报告") if args.dense else None
    except CompareError as e:
        print(f"[evals] 汇总报告前置检查失败：{e}", file=sys.stderr)
        return 2
    try:
        hmeta = _report_protocol(hybrid)
        if dense is not None:
            dmeta = _report_protocol(dense)
            for key in ("dataset_id", "dataset_version", "top_k"):
                if hmeta.get(key) != dmeta.get(key):
                    raise CompareError(
                        f"hybrid/dense 报告协议不一致：{key} "
                        f"{hmeta.get(key)!r} vs {dmeta.get(key)!r}"
                    )
            if (
                hmeta.get("corpus_digest")
                and dmeta.get("corpus_digest")
                and hmeta["corpus_digest"] != dmeta["corpus_digest"]
            ):
                raise CompareError("hybrid/dense 报告的语料指纹不一致（不是同一个语料）")
    except CompareError as e:
        print(f"[evals] 汇总报告前置检查失败：{e}", file=sys.stderr)
        return 2

    markdown = render_v15_report(hybrid, dense)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    comparison_path = out_dir / "comparison.md"
    comparison_path.write_text(markdown, encoding="utf-8")
    if args.report_md:
        report_path = Path(args.report_md)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(markdown, encoding="utf-8")
        print(f"[evals] REPORT 已写入：{report_path}")

    agg = hybrid.get("aggregates") or {}
    counts = agg.get("counts") or {}
    print(
        f"[evals] v1.5 汇总：hybrid ClauseHit@5={agg.get('clause_hit@5')} "
        f"MRR={agg.get('mrr')} EmptyAcc={agg.get('empty_accuracy')} "
        f"(正例 {counts.get('positives')} / 负例 {counts.get('negatives')})"
    )
    if dense is not None:
        dagg = dense.get("aggregates") or {}
        print(
            f"[evals] v1.5 汇总：dense  ClauseHit@5={dagg.get('clause_hit@5')} "
            f"MRR={dagg.get('mrr')} EmptyAcc={dagg.get('empty_accuracy')}"
        )
    print(f"[evals] 汇总报告：{comparison_path}")
    return 0


# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001 — 非交互环境无 reconfigure 也不该挂
        pass
    args = build_parser().parse_args(argv)
    _apply_env(args)
    if args.command == "compare":
        return _cmd_compare(args)
    if args.command == "report":
        return _cmd_report(args)
    golden = _load_golden(args)
    if golden is None:
        return 2
    if args.command == "check":
        return _cmd_check(args, golden)
    if args.command == "seed":
        return asyncio.run(_cmd_seed_async(args, golden))
    if args.command == "run":
        return asyncio.run(_cmd_run_async(args, golden))
    return 2
