"""Elasticsearch connection module with lazy-initialized holder pattern.

Uses a proxy object for `es_client` so that module-level imports
always resolve to the live client after `init_elasticsearch()`.
"""

import asyncio
import json
import logging

from elasticsearch import AsyncElasticsearch, NotFoundError

from app.core.config import resolve_embedding_model, settings
from app.core.log_safety import log_safe

logger = logging.getLogger(__name__)


class BulkIndexTerminalError(RuntimeError):
    """bulk 写入出现**不可重试**的逐项失败（mapping 冲突、非法字段等）。

    与瞬时错误（429/503/超时）区分：瞬时错误在 ``ES_BULK_MAX_RETRIES`` 内
    逐项重试；本异常一旦抛出即终局失败，调用方（doc_processor）会走
    INDEX_WRITE_FAILED，绝不把部分写入的文档标成 INDEXED。
    """


class IndexConfigError(Exception):
    """索引配置与现存索引不一致（向量维度不匹配、mapping 缺字段等）。

    **这个异常的存在意义是阻止自动删数据。**
    维度对不上时重建索引会销毁全部已索引内容，所以这里一律只报告、不重建 ——
    删除必须由人显式发起。
    """


class _ESHolder:
    """Lifecycle-managed Elasticsearch client holder."""

    def __init__(self):
        self._client: AsyncElasticsearch | None = None
        self.es_analyzer: str = "cjk"
        self.es_search_analyzer: str = "cjk"
        # 索引配置问题：不阻断 ES 客户端的其他用途，但索引/检索会不可用。
        # 由 /health 与文档处理路径读取（见 get_index_error）。
        self.index_error: str | None = None

    @property
    def client(self) -> AsyncElasticsearch | None:
        return self._client

    async def initialize(self):
        if self._client is not None:
            return
        try:
            logger.info(f"Connecting to Elasticsearch: {settings.ELASTICSEARCH_HOSTS} ...")
            self._client = AsyncElasticsearch(
                hosts=settings.ELASTICSEARCH_HOSTS,
                # 安全修复：TLS 校验由配置控制（生产 https 下默认不应关闭）
                verify_certs=getattr(settings, "ELASTICSEARCH_VERIFY_CERTS", False),
                ssl_show_warn=False,
                request_timeout=5,
            )
            info = await self._client.info()
            logger.info(
                f"Elasticsearch connected, version: {info.get('version', {}).get('number', 'unknown')}"
            )

            # Detect IK analyzer at init time — store on holder, not settings
            try:
                await self._client.indices.analyze(
                    body={"analyzer": "ik_smart", "text": "你好世界"}
                )
                logger.info("IK analyzer detected — using ik_smart/ik_max_word")
                self.es_analyzer = "ik_smart"
                self.es_search_analyzer = "ik_max_word"
            except Exception:
                logger.info(f"IK analyzer not found — using built-in '{self.es_analyzer}' analyzer")

            try:
                await _create_index_if_not_exists(self._client)
            except Exception as e:
                # **索引这一层出问题，不该把整个 ES 客户端打掉。**
                #
                # 这里原先是 `except IndexConfigError` —— 只保护了「索引已存在、维度不匹配」
                # 那一条路径。但**索引不存在时 `indices.create` 失败**（典型：mapping 里
                # `dims` 是字符串，ES 返回 400 mapper_parsing_exception）会落进下面的通用
                # `except`，把 `_client` 置为 None。后果是 `get_elasticsearch()` 每次都抛
                # RuntimeError ——「索引配置错了」表现成「ES 连不上」，正是本 PR 要消除的
                # 那种误导。（这一条由对抗评审指出，已在真机上复现。）
                #
                # 注意：**真的连不上 ES** 不会走到这里 —— 上面那句 `self._client.info()`
                # 会先失败并落进通用 except，那时把 client 置空才是对的。
                self.index_error = str(e)
                logger.error(f"[索引不可用] {type(e).__name__}: {e}")
        except Exception as e:
            logger.error(f"Elasticsearch connection failed: {e}")
            self._client = None

    async def close(self):
        if self._client:
            try:
                await self._client.close()
                logger.info("Elasticsearch connection closed")
            except Exception as e:
                logger.error(f"Error closing Elasticsearch: {e}")
            finally:
                self._client = None


class _ESProxy:
    """Proxy that delegates attribute access to the holder's client."""

    __slots__ = ("_holder",)

    def __init__(self, holder: _ESHolder):
        object.__setattr__(self, "_holder", holder)

    def __bool__(self) -> bool:
        return self._holder.client is not None

    def __getattr__(self, name: str):
        client = self._holder.client
        if client is None:
            raise RuntimeError(
                "Elasticsearch client not available — call init_elasticsearch() first"
            )
        return getattr(client, name)

    def __repr__(self) -> str:
        client = self._holder.client
        return f"<ESProxy client={client!r}>"


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------
_holder = _ESHolder()
es_client = _ESProxy(_holder)


async def init_elasticsearch():
    """Initialize Elasticsearch connection (called at app startup)."""
    await _holder.initialize()


async def get_elasticsearch() -> AsyncElasticsearch:
    """Get Elasticsearch client, initializing lazily if needed."""
    if _holder.client is None:
        await _holder.initialize()
    if _holder.client is None:
        raise RuntimeError("Elasticsearch client not available")
    return _holder.client


async def close_elasticsearch():
    """Close Elasticsearch connection (called at app shutdown)."""
    await _holder.close()


# ---------------------------------------------------------------------------
# Index management
# ---------------------------------------------------------------------------
def _source_provenance_mapping_properties() -> dict:
    """Additive fields for provenance/manual override; retrieval mapping stays unchanged."""
    return {
        "original_text": {"type": "text", "index": False},
        "text_provenance": {"type": "keyword"},
        # 分块级启停与人工检索文本标记：独立于 text_provenance，
        # strict 原文 replay 只看后者，人工文本不能冒充 parser 原文。
        "is_chunk_enabled": {"type": "boolean"},
        "retrieval_text_provenance": {"type": "keyword"},
        # 批次 66（P0-1/P11）：引用可核验的稳定身份。旧索引缺这些字段时，
        # 引用层回退 document_version=1 并从原文计算 chunk hash，不冒充新版本。
        "document_version": {"type": "integer"},
        "chunk_sha256": {"type": "keyword"},
        # 批次 79：内容/处理契约指纹（读路径/核验服务据此检测引用过期）。
        "document_content_sha256": {"type": "keyword"},
        "document_process_fingerprint": {"type": "keyword"},
        "start_pos": {"type": "integer"},
        "end_pos": {"type": "integer"},
    }


def resolve_read_index_name() -> str:
    """Resolve ES read target: explicit read alias when configured, else ELASTICSEARCH_INDEX_NAME."""
    alias = (getattr(settings, "ELASTICSEARCH_READ_ALIAS", "") or "").strip()
    return alias or settings.ELASTICSEARCH_INDEX_NAME


def resolve_write_index_name() -> str:
    """Resolve ES write target: explicit write alias when configured, else ELASTICSEARCH_INDEX_NAME."""
    alias = (getattr(settings, "ELASTICSEARCH_WRITE_ALIAS", "") or "").strip()
    return alias or settings.ELASTICSEARCH_INDEX_NAME


def _v2_retrieval_mapping_properties() -> dict:
    """ADR-009 D3 additive v2 retrieval fields (in-place KB and ACL filtering)."""
    return {
        "knowledge_base_id": {"type": "keyword"},
        "acl_principals": {"type": "keyword"},
    }


def _as_response_dict(response: object) -> dict:
    """Unwrap ``elastic_transport.ObjectApiResponse`` (not a ``dict``/``Mapping`` subclass) to its body dict."""
    body = getattr(response, "body", response)
    return body if isinstance(body, dict) else {}


def _extract_mapping_entries(mapping: object, index_name: str) -> list[tuple[str, dict]]:
    """Extract ``(physical_index_name, entry_dict)`` pairs for both concrete indices and aliases."""
    body = _as_response_dict(mapping)
    if not body:
        return []
    direct = body.get(index_name)
    if isinstance(direct, dict):
        return [(index_name, direct)]
    return [(k, v) for k, v in body.items() if isinstance(v, dict)]


def _knowledge_index_mapping() -> dict:
    analyzer = _holder.es_analyzer
    search_analyzer = _holder.es_search_analyzer
    shards = min(64, max(1, int(getattr(settings, "ELASTICSEARCH_SHARDS", 1) or 1)))
    return {
        "mappings": {
            # issue #196：把 embedding 模型写进索引元数据。维度相同但模型不同的
            # 向量空间同样不可混用；没有这条元数据，换模型后检索会静默失真。
            "_meta": {
                "schema_version": 2,
                "embedding_model": resolve_embedding_model(),
                "vector_dimension": settings.VECTOR_DIMENSION,
            },
            "properties": {
                "content": {
                    "type": "text",
                    "analyzer": analyzer,
                    "search_analyzer": search_analyzer,
                },
                "chunk_text": {
                    "type": "text",
                    "analyzer": analyzer,
                    "search_analyzer": search_analyzer,
                },
                **_source_provenance_mapping_properties(),
                **_v2_retrieval_mapping_properties(),
                "chunk_id": {"type": "keyword"},
                "chunk_index": {"type": "integer"},
                "section_title": {"type": "text"},
                # #197：PDF 页码提升为顶层整型字段（可检索/可按页过滤）；
                # 非 PDF 格式写入 None（ES 视为缺省，不占索引值）。
                "page_number": {"type": "integer"},
                # #188：结构化条款字段（doc_processor 从定义位抽取后写入顶层）。
                # clause_no 为整型数组：一个 chunk 可定义多条（数组字段合法）；
                # section_no 为 X.Y 章节编号（keyword，精确 term 查询用）。
                "clause_no": {"type": "integer"},
                "section_no": {"type": "keyword"},
                # 批次八十四：parent_child 切块角色与父块引用（普通块 role=child）。
                # 旧索引缺这两个字段时按 child / NULL 处理，不阻断写入。
                "role": {"type": "keyword"},
                "parent_id": {"type": "keyword"},
                "document_id": {"type": "keyword"},
                "filename": {"type": "text", "fields": {"keyword": {"type": "keyword"}}},
                "file_type": {"type": "keyword"},
                "file_size": {"type": "long"},
                "content_length": {"type": "integer"},
                "upload_time": {"type": "date"},
                "user_id": {"type": "keyword"},
                "organization_id": {"type": "keyword"},
                "tags": {"type": "keyword"},
                "embedding": {
                    "type": "dense_vector",
                    "dims": settings.VECTOR_DIMENSION,
                    "index": True,
                    "similarity": "cosine",
                    "index_options": {
                        "type": "hnsw",
                        "m": 16,
                        "ef_construction": 100,
                    },
                },
                "metadata": {"type": "object", "enabled": False},
            },
        },
        # 安全修复：副本数由配置控制（生产建议 ≥1，避免节点故障丢数据）
        "settings": {
            "number_of_shards": shards,
            "number_of_replicas": int(getattr(settings, "ELASTICSEARCH_REPLICAS", 0)),
        },
    }


async def _count_index_docs(client: AsyncElasticsearch, index_name: str) -> int:
    """索引里现有文档数。

    用于在任何破坏性操作**之前**如实报告「将要失去什么」。
    统计失败返回 -1（区别于「确实是 0 篇」）。
    """
    try:
        res = await client.count(index=index_name)
        return int(res.get("count", 0))
    except Exception as e:  # noqa: BLE001 — 统计失败不该阻断主流程，但必须如实标注
        logger.warning(f"统计索引文档数失败（{index_name}）: {e}")
        return -1


async def _validate_index_mapping(client: AsyncElasticsearch, index_name: str) -> None:
    """Validate dims/model compatibility across every backing index behind ``index_name``."""
    mapping = await client.indices.get_mapping(index=index_name)
    entries = _extract_mapping_entries(mapping, index_name)
    if not entries:
        doc_count = await _count_index_docs(client, index_name)
        raise IndexConfigError(
            f"索引 {index_name} 存在但读不到 mapping（空响应）。"
            f"索引现有 {doc_count} 篇文档，**不自动重建**。"
        )

    current_model = resolve_embedding_model()
    for backing_name, entry in entries:
        mappings_body = entry.get("mappings", {}) or {}
        props = mappings_body.get("properties", {}) or {}
        current_dims = (props.get("embedding") or {}).get("dims")

        if current_dims is None:
            doc_count = await _count_index_docs(client, backing_name)
            raise IndexConfigError(
                f"索引 {backing_name} 存在但读不到 embedding 维度（mapping 缺该字段）。"
                f"索引现有 {doc_count} 篇文档，**不自动重建**。"
                f"确认可以丢弃这些数据后，显式调用 recreate_knowledge_index(confirm=True)。"
            )

        if current_dims != settings.VECTOR_DIMENSION:
            doc_count = await _count_index_docs(client, backing_name)
            raise IndexConfigError(
                f"向量维度不匹配：索引里是 {current_dims}，配置（VECTOR_DIMENSION）是 "
                f"{settings.VECTOR_DIMENSION}。索引现有 {doc_count} 篇文档，**不自动重建**。"
                f"处理方式二选一："
                f"① 把 VECTOR_DIMENSION 改回 {current_dims} —— 不动数据，立刻恢复；"
                f"② 确认可以丢弃这 {doc_count} 篇索引后，显式调用 "
                f"recreate_knowledge_index(confirm=True)，**并重新索引全部文档**。"
            )

        # issue #196：模型一致性——维度相同不代表向量空间相同。
        index_meta = mappings_body.get("_meta") or {}
        index_model = index_meta.get("embedding_model")
        if index_model is None:
            logger.warning(
                "索引 %s 未记录 embedding 模型（旧索引），无法验证与当前模型 %r 的一致性。"
                "若曾更换 embedding 模型，请重建索引并重新索引全部文档"
                "（recreate_knowledge_index + scripts/reconcile_knowledge_index.py --reindex）。",
                log_safe(backing_name),
                current_model,
            )
        elif index_model != current_model:
            doc_count = await _count_index_docs(client, backing_name)
            raise IndexConfigError(
                f"embedding 模型不匹配：索引 {backing_name} 建于模型 {index_model!r}，"
                f"当前配置解析为 {current_model!r}。不同模型的向量空间不可混用"
                f"（即使维度相同，检索结果也会失真）。索引现有 {doc_count} 篇文档，"
                f"**不自动重建**。处理方式二选一："
                f"① 把 embedding 配置改回 {index_model!r} —— 不动数据，立刻恢复；"
                f"② 确认可以丢弃这 {doc_count} 篇索引后，显式调用 "
                f"recreate_knowledge_index(confirm=True)，并运行 "
                f"scripts/reconcile_knowledge_index.py --reindex 重新索引全部文档。"
            )

        missing_structured = [f for f in ("clause_no", "section_no") if f not in props]
        if missing_structured:
            logger.warning(
                "索引 %s 缺少结构化条款字段 %s —— 条号/章节精确检索腿不会生效。"
                "迁移方式：确认可重建后调用 recreate_knowledge_index(confirm=True)，"
                "并重新索引全部文档（文档处理链会写入这些字段）。",
                log_safe(backing_name),
                missing_structured,
            )

        missing_provenance = [
            field for field in _source_provenance_mapping_properties() if field not in props
        ]
        if missing_provenance:
            logger.warning(
                "索引 %s 缺少原文溯源字段 %s —— 请显式运行 "
                "scripts/add_rag_source_provenance_mapping.py（仅 additive put_mapping，"
                "不会创建或重建索引）。",
                log_safe(backing_name),
                missing_provenance,
            )

        missing_v2 = [field for field in _v2_retrieval_mapping_properties() if field not in props]
        if missing_v2:
            logger.warning(
                "索引 %s 缺少 ES v2 原位过滤字段 %s —— 请显式运行 "
                "scripts/migrate_es_v2_index.py --mode additive（仅 additive put_mapping，"
                "不会创建或重建索引）。",
                log_safe(backing_name),
                missing_v2,
            )


async def _create_index_if_not_exists(client: AsyncElasticsearch):
    """索引不存在则创建；**存在则只校验，永不删除**。

    维度或 mapping 不一致时抛 `IndexConfigError`，由调用方决定怎么处理。
    这个函数**不会**销毁已有数据 —— 删除必须显式发起（见 recreate_knowledge_index）。
    """
    explicit_write_alias = (getattr(settings, "ELASTICSEARCH_WRITE_ALIAS", "") or "").strip()
    write_index = resolve_write_index_name()
    read_index = resolve_read_index_name()

    try:
        exists = await client.indices.exists(index=write_index)
    except Exception as e:  # noqa: BLE001 — 连不上 ES 是另一类问题，由 initialize 处理
        logger.error("检查索引 %s 是否存在失败: %s", log_safe(write_index), type(e).__name__)
        return

    if not exists:
        if explicit_write_alias:
            raise IndexConfigError(
                f"写别名 {write_index!r} 尚未绑定底层物理索引；拒绝自动创建同名具体索引，"
                "请运行 scripts/migrate_es_v2_index.py --mode blue-green。"
            )
        logger.info("Creating index: %s", log_safe(write_index))
        mapping = _knowledge_index_mapping()
        try:
            await client.indices.create(
                index=write_index, mappings=mapping["mappings"], settings=mapping["settings"]
            )
        except Exception as e:
            if "resource_already_exists" not in str(e):
                raise
            logger.warning(
                "索引 %s 并发创建竞态（resource_already_exists），改走已存在校验",
                log_safe(write_index),
            )
        else:
            logger.info("Index created")
            _holder.index_error = None
            return

    await _validate_index_mapping(client, write_index)

    if read_index != write_index:
        try:
            read_exists = await client.indices.exists(index=read_index)
        except Exception as e:  # noqa: BLE001 — 读别名探测失败不应掩盖写校验结果
            logger.warning("检查读别名 %s 是否存在失败: %s", log_safe(read_index), type(e).__name__)
            read_exists = False
        if read_exists:
            await _validate_index_mapping(client, read_index)
        else:
            logger.warning(
                "读别名 %s 不存在；不会自动创建同名具体索引，请通过 "
                "scripts/migrate_es_v2_index.py --mode blue-green 绑定别名。",
                log_safe(read_index),
            )

    # 校验通过：闩锁反映「最近一次校验结果」。
    _holder.index_error = None
    logger.info(
        "Index validated with matching dims: %s (dims=%s)",
        log_safe(write_index),
        settings.VECTOR_DIMENSION,
    )


async def ensure_v2_additive_mapping(
    client: AsyncElasticsearch, index_name: str | None = None
) -> list[str]:
    """Add missing ES v2 fields (``knowledge_base_id``, ``acl_principals``) via additive put_mapping."""
    target = index_name or resolve_write_index_name()
    exists = await client.indices.exists(index=target)
    if not exists:
        raise IndexConfigError(f"索引 {target!r} 不存在；additive 迁移不会创建或重建索引。")

    expected = _v2_retrieval_mapping_properties()
    current_mapping = await client.indices.get_mapping(index=target)
    entries = _extract_mapping_entries(current_mapping, target)
    if not entries:
        raise IndexConfigError(f"索引 {target!r} 无法读取 mapping。")

    additions: dict = {}
    for backing_name, entry in entries:
        props = (entry.get("mappings") or {}).get("properties") or {}
        for field, wanted in expected.items():
            if field in props:
                actual = props[field] or {}
                mismatches = {
                    k: {"expected": v, "actual": actual.get(k)}
                    for k, v in wanted.items()
                    if actual.get(k) != v
                }
                if mismatches:
                    raise IndexConfigError(
                        f"索引 {backing_name} 的字段 {field!r} 已存在但 mapping 不兼容：{mismatches}"
                    )
            else:
                additions[field] = wanted

    if additions:
        response = await client.indices.put_mapping(index=target, properties=additions)
        if _as_response_dict(response).get("acknowledged") is not True:
            raise RuntimeError(f"additive put_mapping 未获确认：{response!r}")

    readback = await client.indices.get_mapping(index=target)
    rb_entries = _extract_mapping_entries(readback, target)
    if not rb_entries:
        raise RuntimeError(f"索引 {target!r} mapping 读回为空")
    for backing_name, entry in rb_entries:
        persisted = (entry.get("mappings") or {}).get("properties") or {}
        for field, wanted in expected.items():
            if field not in persisted:
                raise RuntimeError(f"索引 {backing_name} mapping 读回仍缺字段 {field!r}")
            actual = persisted[field] or {}
            if actual.get("type") != wanted["type"]:
                raise IndexConfigError(
                    f"索引 {backing_name} 字段 {field!r} 读回类型不兼容：actual={actual.get('type')!r}"
                )
    return sorted(additions)


async def create_versioned_index(
    client: AsyncElasticsearch,
    physical_index_name: str,
    *,
    mapping: dict | None = None,
) -> str:
    """Create a new versioned physical v2 index (refuses to overwrite an existing index)."""
    name = (physical_index_name or "").strip()
    if not name:
        raise IndexConfigError("physical_index_name 不能为空")
    if await client.indices.exists(index=name):
        raise IndexConfigError(f"物理索引 {name!r} 已存在；拒绝覆盖。")
    body = mapping or _knowledge_index_mapping()
    await client.indices.create(index=name, mappings=body["mappings"], settings=body["settings"])
    logger.info("Created versioned ES index: %s", log_safe(name))
    return name


async def atomic_swap_aliases(
    client: AsyncElasticsearch,
    *,
    alias_specs: list[tuple[str, bool | None]],
    target_index: str,
    require_v2_fields: bool = False,
) -> dict:
    """Atomically swap one or more aliases onto ``target_index`` in one ES ``update_aliases`` call."""
    target = (target_index or "").strip()
    if not target:
        raise IndexConfigError("target_index 不能为空")
    if not alias_specs:
        raise IndexConfigError("alias_specs 不能为空")

    normalized_specs: list[tuple[str, bool | None]] = []
    seen_aliases: set[str] = set()
    for raw_alias, is_write_index in alias_specs:
        alias = (raw_alias or "").strip()
        if not alias:
            raise IndexConfigError("alias_name 与 target_index 均不能为空")
        if alias == target:
            raise IndexConfigError("alias_name 不能与 target_index 同名")
        if alias in seen_aliases:
            raise IndexConfigError(f"重复的 alias_name: {alias!r}")
        seen_aliases.add(alias)
        normalized_specs.append((alias, is_write_index))

    if await client.indices.exists_alias(name=target):
        raise IndexConfigError(f"目标 {target!r} 本身是别名而非物理索引；拒绝嵌套别名切换。")
    if not await client.indices.exists(index=target):
        raise IndexConfigError(f"目标索引 {target!r} 不存在，拒绝切换别名")
    await _validate_index_mapping(client, target)
    if require_v2_fields:
        expected = _v2_retrieval_mapping_properties()
        target_mapping = await client.indices.get_mapping(index=target)
        entries = _extract_mapping_entries(target_mapping, target)
        if not entries:
            raise IndexConfigError(f"目标索引 {target!r} 无法读取 mapping。")
        for backing_name, entry in entries:
            props = (entry.get("mappings") or {}).get("properties") or {}
            for field, wanted in expected.items():
                actual = props.get(field)
                if not isinstance(actual, dict) or actual.get("type") != wanted["type"]:
                    raise IndexConfigError(
                        f"目标索引 {backing_name} 缺少兼容的 v2 字段 {field!r} ({wanted['type']})"
                    )

    # Validate every alias upfront before submitting any mutation.
    actions: list[dict] = []
    results: list[dict] = []
    for alias, is_write_index in normalized_specs:
        is_alias = await client.indices.exists_alias(name=alias)
        if not is_alias and await client.indices.exists(index=alias):
            raise IndexConfigError(f"名称 {alias!r} 已是具体索引而非别名；拒绝覆盖或删除既有索引。")

        existing_indices: list[str] = []
        if is_alias:
            try:
                alias_info = await client.indices.get_alias(name=alias)
                alias_body = _as_response_dict(alias_info)
                if alias_body:
                    existing_indices = list(alias_body.keys())
            except NotFoundError:
                existing_indices = []

        removed = sorted(idx for idx in existing_indices if idx != target)
        actions.extend({"remove": {"index": idx, "alias": alias}} for idx in removed)
        add_spec: dict = {"index": target, "alias": alias}
        if is_write_index is not None:
            add_spec["is_write_index"] = bool(is_write_index)
        actions.append({"add": add_spec})
        results.append(
            {
                "alias": alias,
                "target_index": target,
                "removed_indices": removed,
                "is_write_index": is_write_index,
            }
        )

    response = await client.indices.update_aliases(actions=actions)
    if _as_response_dict(response).get("acknowledged") is not True:
        raise RuntimeError(f"update_aliases 未获确认：{response!r}")

    for item in results:
        logger.info(
            "Atomic alias swap ok: alias=%s target=%s removed_count=%d",
            log_safe(item["alias"]),
            log_safe(target),
            len(item["removed_indices"]),
        )
    return {"target_index": target, "swaps": results}


async def atomic_swap_alias(
    client: AsyncElasticsearch,
    *,
    alias_name: str,
    target_index: str,
    is_write_index: bool | None = None,
    require_v2_fields: bool = False,
) -> dict:
    """Atomically point ``alias_name`` to ``target_index`` without deleting any old index."""
    res = await atomic_swap_aliases(
        client,
        alias_specs=[(alias_name, is_write_index)],
        target_index=target_index,
        require_v2_fields=require_v2_fields,
    )
    return res["swaps"][0]


async def create_index_if_not_exists():
    """公开包装 —— 用 holder 的客户端。

    **索引配置不一致时会抛 IndexConfigError**（而不是静默重建）。
    调用方应捕获它并如实上报，不要吞掉。
    """
    client = await get_elasticsearch()
    try:
        await _create_index_if_not_exists(client)
    except IndexConfigError as e:
        # 写路径上的漂移也要让查询侧感知：pipeline 的检索 gate 读这个闩锁，
        # 避免「写入被拒、查询仍用新模型撞旧索引」（issue #196）。
        _holder.index_error = str(e)
        raise


def get_index_error() -> str | None:
    """返回最近一次索引配置错误（没有则 None）。

    供 /health 与文档处理路径读取 —— 让"索引坏了"这件事有个可读的出口，
    而不是只留在日志里。
    """
    return _holder.index_error


async def recreate_knowledge_index(*, confirm: bool = False) -> bool:
    """**删除并重建**知识库索引。会丢失索引中的全部数据。

    必须显式传 `confirm=True` 才执行。

    加这道门槛是因为此前的自动调用路径极其危险：维度一旦不匹配就静默重建，
    而"改配置换 embedding 模型"正是维度不匹配的常见来源 ——
    等于换一次模型就把知识库清空，且没有二次确认、没有备份。
    """
    if not confirm:
        logger.error(
            "recreate_knowledge_index() 被调用但未确认（confirm=False）—— 拒绝执行。"
            "该操作会删除整个索引；确实需要时请显式传 confirm=True。"
        )
        return False

    read_alias = (getattr(settings, "ELASTICSEARCH_READ_ALIAS", "") or "").strip()
    write_alias = (getattr(settings, "ELASTICSEARCH_WRITE_ALIAS", "") or "").strip()
    if read_alias or write_alias:
        logger.error(
            "recreate_knowledge_index() 拒绝执行：已配置读写别名（read=%s write=%s）。"
            "请改用 create_versioned_index + atomic_swap_alias 零停机切换。",
            log_safe(read_alias),
            log_safe(write_alias),
        )
        return False

    client = await get_elasticsearch()
    index_name = settings.ELASTICSEARCH_INDEX_NAME
    try:
        exists_alias = getattr(client.indices, "exists_alias", None)
        if callable(exists_alias) and await exists_alias(name=index_name):
            logger.error(
                "recreate_knowledge_index() 拒绝执行：目标 %s 是别名而非物理索引。"
                "请改用 create_versioned_index + atomic_swap_alias。",
                log_safe(index_name),
            )
            return False
        exists = await client.indices.exists(index=index_name)
        if exists:
            doc_count = await _count_index_docs(client, index_name)
            logger.warning(
                f"[破坏性操作] 即将删除索引 {index_name}，其中含 {doc_count} 篇文档。"
                f"删除后这些文档必须重新索引才能被检索到。"
            )
            await client.indices.delete(index=index_name)
            logger.warning(f"已删除索引 {index_name}（原有 {doc_count} 篇文档）")
        mapping = _knowledge_index_mapping()
        await client.indices.create(
            index=index_name, mappings=mapping["mappings"], settings=mapping["settings"]
        )
        logger.info(f"Recreated index: {index_name}")
        _holder.index_error = None  # 重建成功，清掉此前记录的错误
        return True
    except Exception as e:
        logger.error(f"Index recreation failed: {e}")
        return False


# ---------------------------------------------------------------------------
# Elasticsearch helper utilities
# ---------------------------------------------------------------------------

# bulk 逐项失败中可重试的 HTTP 状态与 ES 错误类型（瞬时过载/可用性问题）。
_BULK_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})
_BULK_RETRYABLE_ERROR_TYPES = frozenset(
    {
        "es_rejected_execution_exception",
        "circuit_breaking_exception",
        "unavailable_shards_exception",
        "cluster_block_exception",
        "node_not_connected_exception",
        "node_disconnected_exception",
        "process_cluster_event_timeout_exception",
    }
)


def _bulk_action_bytes(action: dict) -> int:
    """单条 action 的近似序列化字节数（用于 max_bytes 切批）。"""
    return len(json.dumps(action, ensure_ascii=False, default=str).encode("utf-8"))


def _expand_bulk_actions(actions: list) -> list:
    """把 helpers 风格的 action dict 展开为 ``client.bulk`` 需要的 NDJSON 行。

    ``client.bulk(operations=[...])`` 的每个元素就是**一行** NDJSON：
    索引/创建/更新的动作必须写成 ``{"index": {meta...}}`` 后才跟源文档行；
    旧的 ``{"_index", "_id", "_source"}`` 扁平 dict 会被序列化成一行 metadata
    再跟一行 source，ES 会以 malformed action 400 拒绝。这里显式展开，
    同时保留 ``_op_type``（delete 无 source 行）。
    """
    lines: list = []
    for action in actions:
        if not isinstance(action, dict):
            raise BulkIndexTerminalError(f"bulk action 必须是 dict，实际 {type(action).__name__}")
        op_type = str(action.get("_op_type") or "index")
        meta = {k: v for k, v in action.items() if k not in ("_source", "_op_type")}
        lines.append({op_type: meta})
        source = action.get("_source")
        if op_type in {"index", "create", "update"}:
            if source is None:
                raise BulkIndexTerminalError(
                    f"bulk {op_type} action 缺少 _source（id={log_safe(action.get('_id'))}）"
                )
            lines.append(source)
    return lines


def split_bulk_actions(actions: list, *, chunk_size: int, max_bytes: int) -> list[list]:
    """按 action 数量与近似字节数切批（两个边界谁先到谁切）。

    单条 action 自身超过 ``max_bytes`` 时单独成批——宁可一个超限请求，也不
    丢数据或死循环。返回的批次按输入顺序，保序。
    """
    batches: list[list] = []
    current: list = []
    current_bytes = 0
    for action in actions:
        action_bytes = _bulk_action_bytes(action)
        if current and (len(current) >= chunk_size or current_bytes + action_bytes > max_bytes):
            batches.append(current)
            current = []
            current_bytes = 0
        current.append(action)
        current_bytes += action_bytes
    if current:
        batches.append(current)
    return batches


def _is_retryable_bulk_request_error(exc: BaseException) -> bool:
    """整个 bulk 请求失败时，是否属于可重试的瞬时错误。

    逐项失败走 ``_bulk_item_outcome``；这里覆盖请求级失败：HTTP 429/502/503/504
    与连接/超时类 TransportError 可重试；mapping/参数错误（400 等）立即终局。
    """
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and status in _BULK_RETRYABLE_STATUSES:
        return True
    name = type(exc).__name__.lower()
    return any(token in name for token in ("connection", "timeout", "transport"))


def _bulk_item_outcome(item) -> tuple[str, int, str, str | None]:
    """解析 bulk 响应中的单条 item → (kind, status, error_type, id)。

    kind ∈ {"ok", "retryable", "terminal"}。响应形状异常（非单键 dict）按
    terminal 处理——写路径不允许“看起来成功”的未知响应。
    """
    if not isinstance(item, dict) or len(item) != 1:
        return "terminal", 0, "malformed_bulk_item", None
    op_name, payload = next(iter(item.items()))
    if not isinstance(payload, dict):
        return "terminal", 0, "malformed_bulk_item", None
    status = payload.get("status", 0)
    try:
        status = int(status)
    except (TypeError, ValueError):
        return "terminal", 0, "malformed_bulk_status", None
    doc_id = payload.get("_id")
    error = payload.get("error")
    error_type = ""
    if isinstance(error, dict):
        error_type = str(error.get("type") or "")
    elif error is not None:
        error_type = "unknown_error"
    if 200 <= status < 300 and not error:
        return "ok", status, "", doc_id
    if status in _BULK_RETRYABLE_STATUSES or error_type in _BULK_RETRYABLE_ERROR_TYPES:
        return "retryable", status, error_type or f"http_{status}", doc_id
    # 未知操作类型 / 缺失状态也走终局失败，避免静默吞掉。
    if op_name not in {"index", "create", "update", "delete"}:
        return "terminal", status, f"unexpected_op_{op_name}", doc_id
    if status == 0 and not error_type:
        return "terminal", status, "missing_bulk_status", doc_id
    return "terminal", status, error_type or f"http_{status}", doc_id


async def bulk_index_with_item_retry(
    client,
    actions: list,
    *,
    chunk_size: int | None = None,
    max_bytes: int | None = None,
    max_retries: int | None = None,
    sleep=None,
) -> dict:
    """有界 bulk 写入：数量/字节切批 + 逐项重试 + 终局失败快速抛出。

    - **幂等**：重试复用同一批 action（含原 ``_id``），ES 的 index 操作按
      ``_id`` 覆盖，重复请求不会产生重复文档；
    - **有界重试**：仅对 429/5xx 与 ES 过载类错误按指数退避重试
      ``ES_BULK_MAX_RETRIES`` 轮；最后一次仍失败则抛错，调用方不得标记成功；
    - **终局失败**：mapping 冲突、非法字段等不可重试错误立即抛
      :class:`BulkIndexTerminalError`，附带（截断的）失败 id/状态/类型。
    """
    if not actions:
        return {"indexed": 0, "batches": 0, "retried": 0}

    chunk_size = int(settings.ES_BULK_CHUNK_SIZE if chunk_size is None else chunk_size)
    max_bytes = int(settings.ES_BULK_MAX_BYTES if max_bytes is None else max_bytes)
    max_retries = int(settings.ES_BULK_MAX_RETRIES if max_retries is None else max_retries)
    backoff = float(settings.ES_BULK_RETRY_BACKOFF_SECONDS)
    sleep_fn = sleep or asyncio.sleep

    batches = split_bulk_actions(
        actions, chunk_size=max(1, chunk_size), max_bytes=max(1, max_bytes)
    )
    indexed = 0
    retried = 0

    for batch in batches:
        pending = batch
        attempt = 0
        while pending:
            # NDJSON：每个 action 展开为 metadata 行（+ source 行），顺序与
            # 响应 items 一一对应。
            operations = _expand_bulk_actions(pending)
            try:
                response = await client.bulk(operations=operations, refresh=False)
            except Exception as exc:
                if _is_retryable_bulk_request_error(exc) and attempt < max_retries:
                    attempt += 1
                    sleep_s = min(30.0, backoff * (2 ** (attempt - 1)))
                    logger.warning(
                        "[ES_BULK] request retry %d/%d (%s), sleep=%.2fs",
                        attempt,
                        max_retries,
                        type(exc).__name__,
                        sleep_s,
                    )
                    if sleep_s > 0:
                        await sleep_fn(sleep_s)
                    continue
                raise
            if not response:
                raise BulkIndexTerminalError(f"bulk 响应为空（batch size={len(pending)}）")
            if not response.get("errors"):
                # 无错误：整个批次成功（响应可能不带 items 的轻量实现也在此收口）。
                indexed += len(pending)
                break

            items = response.get("items")
            if not isinstance(items, list) or len(items) != len(pending):
                raise BulkIndexTerminalError(
                    "bulk 响应 items 缺失或条数不匹配："
                    f"items={0 if not isinstance(items, list) else len(items)}, "
                    f"sent={len(pending)}"
                )

            retry_actions: list = []
            terminal: list[tuple[str | None, int, str]] = []
            for action, item in zip(pending, items, strict=True):
                kind, status, error_type, doc_id = _bulk_item_outcome(item)
                if kind == "ok":
                    indexed += 1
                elif kind == "retryable":
                    retry_actions.append(action)
                else:
                    terminal.append((doc_id or action.get("_id"), status, error_type))

            if terminal:
                # 日志安全：id 来自写入 action（可含上层文档标识），经 log_safe
                # 转义控制字符并限长，避免伪造日志行（CodeQL py/log-injection）。
                preview = [
                    (log_safe(doc_id), status, error_type)
                    for doc_id, status, error_type in terminal[:5]
                ]
                raise BulkIndexTerminalError(
                    f"bulk 写入存在 {len(terminal)} 条不可重试失败（示例 id/status/type={preview}）"
                )
            if not retry_actions:
                # items 全为 ok（理论上 errors 应为 false）；避免死循环。
                break
            attempt += 1
            if attempt > max_retries:
                raise BulkIndexTerminalError(
                    f"bulk 写入重试 {max_retries} 轮后仍有 {len(retry_actions)} 条失败"
                    f"（示例 id={[log_safe(a.get('_id')) for a in retry_actions[:5]]}）"
                )
            retried += len(retry_actions)
            sleep_s = min(30.0, backoff * (2 ** (attempt - 1)))
            logger.warning(
                "[ES_BULK] retry %d/%d for %d item(s), sleep=%.2fs",
                attempt,
                max_retries,
                len(retry_actions),
                sleep_s,
            )
            if sleep_s > 0:
                await sleep_fn(sleep_s)
            pending = retry_actions

    if indexed != len(actions):
        raise BulkIndexTerminalError(
            f"bulk 写入计数不一致：indexed={indexed}, expected={len(actions)}"
        )
    return {"indexed": indexed, "batches": len(batches), "retried": retried}


class ElasticsearchTools:
    """Static convenience wrappers around common ES operations."""

    @staticmethod
    async def bulk_index_documents(actions: list, **kwargs):
        """批量写入（批次五十二：数量/字节有界 + 逐项重试 + 终局失败）。

        返回 ``{"indexed", "batches", "retried"}`` 统计；调用方（doc_processor）
        在写入后仍必须回读校验——本函数成功只代表“每条都收到 2xx”，不代表
        刷新后一定可检索。
        """
        client = await get_elasticsearch()
        stats = await bulk_index_with_item_retry(client, actions, **kwargs)
        logger.info(
            "bulk index ok: indexed=%s batches=%s retried=%s",
            stats["indexed"],
            stats["batches"],
            stats["retried"],
        )
        return stats

    @staticmethod
    async def index_document(doc_id: str, document: dict):
        client = await get_elasticsearch()
        return await client.index(index=resolve_write_index_name(), id=doc_id, document=document)

    @staticmethod
    async def get_document(doc_id: str):
        client = await get_elasticsearch()
        try:
            return await client.get(index=resolve_read_index_name(), id=doc_id)
        except NotFoundError:
            return None

    @staticmethod
    async def update_document(doc_id: str, document: dict, *, refresh: bool = True):
        """更新单个 ES 文档；默认 ``refresh=True`` 让启停/修正即刻可检索。

        文档级启停走 ``update_by_query(refresh=True)``；分块级写入也必须
        显式 refresh，否则「停用立即生效」只是文档里的承诺——refresh 前
        旧 `_source` 仍会被检索命中。显式传 ``refresh=False`` 仅用于批量
        写入后统一刷新，不用于用户可见的单块操作。
        """
        client = await get_elasticsearch()
        return await client.update(
            index=resolve_write_index_name(),
            id=doc_id,
            doc=document,
            refresh=refresh,
        )

    @staticmethod
    async def update_documents_by_query(
        query: dict, script: dict, *, conflicts: str = "proceed"
    ) -> dict:
        """按查询批量更新（不重写文档、不重算向量，只改字段）。

        文档级启停用它把 ``is_enabled`` 刷到该文档的全部 chunk 上；严格 ACL/KB
        同步路径传入 ``conflicts="abort"`` 并配合 ``require_update_by_query_response``。
        """
        client = await get_elasticsearch()
        return await client.update_by_query(
            index=resolve_write_index_name(),
            query=query,
            script=script,
            conflicts=conflicts,
            refresh=True,
        )

    @staticmethod
    async def delete_document(doc_id: str):
        client = await get_elasticsearch()
        return await client.delete(index=resolve_write_index_name(), id=doc_id)

    @staticmethod
    async def search_documents(query: dict):
        client = await get_elasticsearch()
        # ES 缺省查询即 match_all；不再无条件注入 `query`——批次四十九的 kNN 臂
        # 需要「只有 knn 子句」的形状，否则 match_all 的 1.0 分会与 knn 分相加，
        # 破坏与 script_score 臂（cosine+1）可比的分数量纲。
        search_params: dict = {"index": resolve_read_index_name()}
        for key in [
            "query",
            "knn",
            "size",
            "from",
            "sort",
            "_source",
            "highlight",
            "min_score",
            "aggs",
            "post_filter",
            "runtime_mappings",
        ]:
            if key in query:
                search_params[key] = query[key]
        return await client.search(**search_params)

    @staticmethod
    async def get_embeddings(document_ids: list[str]) -> dict[str, list[float]]:
        """按需读取命中向量的 mget（批次四十九：`_source` 裁剪后供 MMR 使用）。

        只请求 `embedding` 字段；缺失/失败返回空字典，由调用方按「无向量候选」
        降级（绝不因向量补取失败而丢掉关键词候选）。
        """
        ids = [str(doc_id) for doc_id in document_ids if doc_id]
        if not ids:
            return {}
        try:
            client = await get_elasticsearch()
            result = await client.mget(
                index=resolve_read_index_name(),
                ids=ids,
                source_includes=["embedding"],
            )
        except Exception:  # noqa: BLE001 — 向量补取是 MMR 的可选增强，失败即降级
            return {}
        embeddings: dict[str, list[float]] = {}
        for doc in result.get("docs", []) or []:
            if not isinstance(doc, dict) or not doc.get("found"):
                continue
            vector = (doc.get("_source") or {}).get("embedding")
            if isinstance(vector, list) and vector:
                embeddings[str(doc.get("_id"))] = vector
        return embeddings

    @staticmethod
    async def vector_search(embedding: list, size: int = 10, min_score: float = 0.7):
        query = {
            "size": size,
            "min_score": min_score,
            "query": {
                "script_score": {
                    "query": {"match_all": {}},
                    "script": {
                        "source": "cosineSimilarity(params.query_vector, 'embedding') + 1.0",
                        "params": {"query_vector": embedding},
                    },
                }
            },
        }
        return await ElasticsearchTools.search_documents(query)

    @staticmethod
    async def keyword_search(keywords: str, fields: list[str] | None = None, size: int = 10):
        if fields is None:
            fields = ["chunk_text", "content", "filename"]
        query = {
            "size": size,
            "query": {
                "multi_match": {
                    "query": keywords,
                    "fields": fields,
                    "type": "best_fields",
                    "fuzziness": "AUTO",
                }
            },
            "highlight": {"fields": {"chunk_text": {}, "content": {}, "filename": {}}},
        }
        return await ElasticsearchTools.search_documents(query)

    @staticmethod
    async def hybrid_search(keywords: str, embedding: list, size: int = 10, min_score: float = 0.7):
        query = {
            "size": size,
            "query": {
                "bool": {
                    "should": [
                        {
                            "multi_match": {
                                "query": keywords,
                                "fields": ["chunk_text^2", "content^2", "filename"],
                                "type": "best_fields",
                                "boost": 1.0,
                            }
                        },
                        {
                            "script_score": {
                                "query": {"match_all": {}},
                                "script": {
                                    "source": "cosineSimilarity(params.query_vector, 'embedding') + 1.0",
                                    "params": {"query_vector": embedding},
                                },
                                "boost": 2.0,
                            }
                        },
                    ]
                }
            },
            "min_score": min_score,
            "highlight": {"fields": {"content": {}, "filename": {}}},
        }
        return await ElasticsearchTools.search_documents(query)
