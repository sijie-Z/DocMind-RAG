"""文档索引状态统一写入（A3-P0 一致性收口）。

两条写侧不变式：

1. **INDEXED 只能在校验通过之后写入**：状态 = INDEXED 必须意味着该文档真的
   可被检索（``verify_indexed`` 回读三条：有 chunk、有带 embedding 的 chunk、
   organization_id 一致——issue #181 / #224）。
2. **FAILED 不得覆盖 INDEXED**：终态回退事故的写侧防线。晚到的失败（重投、
   兜底异常、并发 run）只能把非终态文档推进为 FAILED。

worker 主链（``app.worker.doc_processor``）复用 ``verify_indexed``；demo 种子
路径此前直接赋值 ``doc.status``，现在统一走本模块（``mark_document_indexed`` /
``mark_document_failed``）——demo 路径不再有绕过校验的旁路（其它历史路径不在
本模块收口范围内）。
"""

import logging
from datetime import UTC, datetime

from app.core.elasticsearch import get_elasticsearch
from app.models.document import Document, DocumentStatus

logger = logging.getLogger(__name__)


def require_delete_by_query_response(response, *, context: str) -> int:
    """Return the deleted count only when a ``delete_by_query`` response is trustworthy.

    Same strictness contract as :func:`require_count_response`, shared by every
    ``delete_by_query`` caller (document deletion chain and worker replacement)
    so the two paths cannot drift apart again:

    - falsy/``None``/``False``/``{}`` responses are failures;
    - ``failures`` / ``_shards.failures`` / ``_shards.failed > 0`` / ``timed_out``
      are failures even if ``deleted`` looks plausible;
    - malformed metadata (wrong types, negative numbers, unreadable mappings) is a
      failure — a response is not "probably fine" just because it parses.

    Required fields: ``deleted``, ``failures`` and ``timed_out``. Elasticsearch's
    delete-by-query response always contains all three, so a response missing any
    of them is truncated/malformed and must not pass ("all missing metadata
    fails"). ``_shards`` is the one deliberate exception: the canonical
    delete-by-query response does not always include it, so its absence is
    tolerated; when present, any failed shard or shard-failure detail rejects the
    response. This narrow tolerance is only safe because every caller pairs the
    parser with an explicit refresh + ``count(document_id) == 0`` readback — the
    readback is the final proof that deletion is visible, not the shard summary.
    """
    if not response:
        raise RuntimeError(f"{context}: empty/false response")
    try:
        deleted = response["deleted"]
        failures = response["failures"]
        timed_out = response["timed_out"]
        shards = response.get("_shards")
        if shards is None:
            shard_failures = []
            failed_shards = 0
        else:
            shard_failures = shards.get("failures", [])
            failed_shards = shards.get("failed", 0)
    except (AttributeError, KeyError, IndexError, TypeError, ValueError) as e:
        raise RuntimeError(f"{context}: missing or invalid delete response") from e

    if not isinstance(failures, list) or not isinstance(shard_failures, list):
        raise RuntimeError(f"{context}: invalid failure details")
    if not isinstance(timed_out, bool):
        raise RuntimeError(f"{context}: invalid timed_out={timed_out!r}")
    if isinstance(failed_shards, bool) or not isinstance(failed_shards, int) or failed_shards < 0:
        raise RuntimeError(f"{context}: invalid failed_shards={failed_shards!r}")
    if isinstance(deleted, bool) or not isinstance(deleted, int) or deleted < 0:
        raise RuntimeError(f"{context}: invalid deleted={deleted!r}")
    if failures or shard_failures or failed_shards or timed_out:
        raise RuntimeError(
            f"{context}: failures={failures!r}, shard_failures={shard_failures!r}, "
            f"failed_shards={failed_shards}, timed_out={timed_out}"
        )
    return deleted


def require_update_by_query_response(
    response, *, context: str, allow_conflicts: bool = False
) -> int:
    """Return the updated count only when an ``update_by_query`` response is trustworthy."""
    if not response:
        raise RuntimeError(f"{context}: empty/false response")
    try:
        updated = response["updated"]
        failures = response["failures"]
        timed_out = response["timed_out"]
        version_conflicts = response.get("version_conflicts", 0)
        shards = response.get("_shards")
        if shards is None:
            shard_failures = []
            failed_shards = 0
        else:
            shard_failures = shards.get("failures", [])
            failed_shards = shards.get("failed", 0)
    except (AttributeError, KeyError, IndexError, TypeError, ValueError) as e:
        raise RuntimeError(f"{context}: missing or invalid update response") from e

    if not isinstance(failures, list) or not isinstance(shard_failures, list):
        raise RuntimeError(f"{context}: invalid failure details")
    if not isinstance(timed_out, bool):
        raise RuntimeError(f"{context}: invalid timed_out={timed_out!r}")
    if isinstance(failed_shards, bool) or not isinstance(failed_shards, int) or failed_shards < 0:
        raise RuntimeError(f"{context}: invalid failed_shards={failed_shards!r}")
    if isinstance(updated, bool) or not isinstance(updated, int) or updated < 0:
        raise RuntimeError(f"{context}: invalid updated={updated!r}")
    if (
        isinstance(version_conflicts, bool)
        or not isinstance(version_conflicts, int)
        or version_conflicts < 0
    ):
        raise RuntimeError(f"{context}: invalid version_conflicts={version_conflicts!r}")
    if failures or shard_failures or failed_shards or timed_out:
        raise RuntimeError(
            f"{context}: failures={failures!r}, shard_failures={shard_failures!r}, "
            f"failed_shards={failed_shards}, timed_out={timed_out}"
        )
    if version_conflicts and not allow_conflicts:
        raise RuntimeError(f"{context}: version_conflicts={version_conflicts}")
    return updated


def require_count_response(response, *, context: str) -> int:
    """Return a non-negative ES count only when the response is fully trustworthy.

    ``ObjectApiResponse`` intentionally supports mapping-style access without being a
    ``Mapping`` subclass, so this parser uses its actual key-access/``get`` protocol.
    Missing or malformed fields, partial shards, failure details, and timeouts are all
    hard failures: a plausible-looking ``count`` cannot make a partial response safe.
    """
    if not response:
        raise RuntimeError(f"{context}: empty/false count response")
    try:
        count = response["count"]
        failures = response.get("failures", [])
        shards = response.get("_shards", {})
        shard_failures = shards.get("failures", [])
        failed_shards = shards.get("failed", 0)
        timed_out = response.get("timed_out", False)
    except (AttributeError, KeyError, IndexError, TypeError, ValueError) as e:
        raise RuntimeError(f"{context}: missing or invalid count response") from e

    if not isinstance(failures, list) or not isinstance(shard_failures, list):
        raise RuntimeError(f"{context}: invalid failure details")
    if not isinstance(timed_out, bool):
        raise RuntimeError(f"{context}: invalid timed_out={timed_out!r}")
    if isinstance(failed_shards, bool) or not isinstance(failed_shards, int) or failed_shards < 0:
        raise RuntimeError(f"{context}: invalid failed_shards={failed_shards!r}")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise RuntimeError(f"{context}: invalid count={count!r}")
    if failures or shard_failures or failed_shards or timed_out:
        raise RuntimeError(
            f"{context}: failures={failures!r}, shard_failures={shard_failures!r}, "
            f"failed_shards={failed_shards}, timed_out={timed_out}"
        )
    return count


async def verify_indexed(
    client,
    document_id: str,
    expected: int,
    *,
    organization_id: str,
    require_complete: bool = False,
) -> int:
    """确认该文档的 chunk **真的**能被检索到；不能就抛错。

    三条不变式（issue #181 / #224）——「状态 = INDEXED」必须意味着文档可被检索：

    1. 该文档至少有一条 chunk 落在索引里（#181）；
    2. 其中至少一条带 **embedding 字段**（#224；`exists` 判据只证"存在"，
       不证"非退化" —— 零向量由写入路径保证不产生）：空值在 ES 里 `exists=false`，
       而向量通道硬过滤 `exists: embedding` —— 一条都没有 = 混合检索的向量臂
       永远查不到它；
    3. chunk 的 `organization_id` 与该文档一致（#224）：检索通道硬过滤组织 ——
       org 写错 = 谁都搜不到。

    为什么必须校验（issue #181）：**`_mark_success` 是无条件把状态置成 `INDEXED` 的** ——
    它不看 ES 里到底有没有东西。而「已索引」这个状态是运维、前端与监控判断
    「知识库到底能不能用」的唯一依据。

    **不要用「库会抛错」当判据。** 我最初在这里写的是"bulk 不抛错 ≠ 数据进去了"，
    但**实测不成立**：`async_bulk` 默认 `raise_on_error=True`，遇到 mapping 冲突会抛
    `BulkIndexError`（对抗评审 F1 指出，已实测复现）。那条因果故事当时没验证过。
    批次五十二起 bulk 封装改为逐项校验（每项 2xx 才算成功），但**成功 ≠ 刷新后
    一定可检索**——索引可见性仍只能由本函数的 refresh + 回读证明。

    真正的理由是**不变式要在它被断言的地方强制**：
    「状态 = INDEXED ⟹ 这篇文档在 ES 里查得到」这条不变式，此前唯一的执行者是
    「bulk 库大概会抛错」这个假设。回读校验把它变成一条可执行的断言 ——
    库的行为变了、mapping 改了、将来有人把 bulk 换成别的写法，都不再能让它悄悄失效。

    ``require_complete=True`` 用于文档替换成功路径：实际条数必须等于预期，
    且每条 chunk 都必须带 embedding 并属于预期组织。部分写入或新旧混杂只能
    失败，不能只留 warning 后仍由调用方写入 INDEXED/job SUCCESS。

    返回实际索引到的条数（便于调用方记录）。
    """
    from app.core.elasticsearch import resolve_write_index_name

    index_name = resolve_write_index_name()
    count_context = f"索引校验失败：文档 {document_id} 的 count 回读"
    await client.indices.refresh(index=index_name)

    res = await client.count(index=index_name, query={"term": {"document_id": document_id}})
    if require_complete:
        indexed = require_count_response(res, context=count_context)
    else:
        indexed = int(res.get("count", 0))

    if indexed == 0:
        raise RuntimeError(
            f"索引校验失败：文档 {document_id} 的 {expected} 个 chunk 已提交给 Elasticsearch，"
            f"但刷新后在索引 {index_name} 里查不到任何一条。"
            f"拒绝把该文档标记为已索引 —— 否则会出现「状态已索引、检索却查不到」。"
        )

    res_emb = await client.count(
        index=index_name,
        query={
            "bool": {
                "filter": [
                    {"term": {"document_id": document_id}},
                    {"exists": {"field": "embedding"}},
                ]
            }
        },
    )
    if require_complete:
        with_embedding = require_count_response(res_emb, context=count_context)
    else:
        with_embedding = int(res_emb.get("count", 0))
    if with_embedding == 0:
        raise RuntimeError(
            f"索引校验失败：文档 {document_id} 在索引 {index_name} 里有 {indexed} 条 chunk，"
            f"但**没有任何一条带 embedding 字段** —— 向量通道硬过滤 exists:embedding，"
            f"这些内容对混合检索的向量臂永远不可见（#224）。拒绝把该文档标记为已索引。"
        )

    res_org = await client.count(
        index=index_name,
        query={
            "bool": {
                "filter": [
                    {"term": {"document_id": document_id}},
                    {"term": {"organization_id": str(organization_id)}},
                ]
            }
        },
    )
    if require_complete:
        with_org = require_count_response(res_org, context=count_context)
    else:
        with_org = int(res_org.get("count", 0))
    if with_org == 0:
        raise RuntimeError(
            f"索引校验失败：文档 {document_id} 的 chunk 的 organization_id 与文档不一致"
            f"（期望 {organization_id!r}）—— 检索通道硬过滤组织，谁都搜不到它（#224）。"
            f"拒绝把该文档标记为已索引。"
        )

    if indexed != expected:
        if require_complete:
            raise RuntimeError(
                f"索引校验失败：文档 {document_id} 预期 {expected} 条 chunk，"
                f"实际 {indexed} 条。拒绝把不完整或混杂的替换结果标记为已索引。"
            )
        # 非替换调用方保留既有留痕语义；worker 替换链必须 require_complete。
        logger.warning(
            "[DOC_STATE] 索引条数与预期不符 document_id=%s 预期=%d 实际=%d",
            document_id,
            expected,
            indexed,
        )
    if require_complete and (with_embedding != indexed or with_org != indexed):
        raise RuntimeError(
            f"索引校验失败：文档 {document_id} 的 chunk 可检索性不完整"
            f"（总数={indexed}，带 embedding={with_embedding}，组织匹配={with_org}，"
            f"预期={expected}）。拒绝把该文档标记为已索引。"
        )
    if with_embedding < indexed or with_org < indexed:
        # 部分 chunk 对某条检索引擎通道不可见：文档整体可检索（有带向量的、
        # 组织匹配的 chunk），但不完整。不阻断，必须留痕。
        logger.warning(
            "[DOC_STATE] 索引可检索性不完整 document_id=%s 总数=%d 带embedding=%d 组织匹配=%d",
            document_id,
            indexed,
            with_embedding,
            with_org,
        )
    return indexed


async def mark_document_indexed(
    document: Document,
    *,
    expected_chunks: int,
    organization_id: int | str,
    verify_client=None,
) -> int:
    """回读校验通过后把文档写为 INDEXED；校验失败抛错且不改状态。

    ``verify_client`` 仅用于测试注入；缺省取全局 ES 客户端。
    """
    client = verify_client if verify_client is not None else await get_elasticsearch()
    indexed = await verify_indexed(
        client, document.id, expected_chunks, organization_id=str(organization_id)
    )
    document.status = DocumentStatus.INDEXED
    document.indexed_at = datetime.now(UTC)
    document.parse_error = None
    return indexed


def mark_document_failed(document: Document, error: str) -> bool:
    """把文档如实推进为 FAILED；已 INDEXED 的终态不覆盖（返回 False 并留痕）。"""
    if document.status == DocumentStatus.INDEXED:
        logger.warning(
            "[DOC_STATE] 拒绝 FAILED 写入：文档已是 INDEXED document_id=%s 原因=%s",
            document.id,
            error,
        )
        return False
    document.status = DocumentStatus.FAILED
    document.parse_error = error
    return True
