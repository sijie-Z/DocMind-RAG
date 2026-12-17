"""GraphRAG 图谱服务（批次五十四）。

写链（worker INDEXED 之后 / backfill 脚本）：

    chunks → 按批 LLM 抽取（可配模型/批量/超时，失败逐块正则回退）
           → 证据校验（quote 必须能在 chunk 原文回读）
           → DB 事务内按文档重建 mentions/relations（幂等替换）
           → 失效 Redis 读缓存

读链（检索臂 / 图谱 API）：

    DB 真源 → 实体链接 → 1–2 跳 BFS → mention.chunk_id → 真实 chunk
           → viewer/org ACL 过滤 → 候选（provenance 不能回原文则丢弃）

Redis 只保留 ``rag:graph:{org}`` 的读缓存语义（旧键/旧 TTL 兼容），不再承担
"整图 last-writer-wins" 的写入真源职责。
"""

import asyncio
import hashlib
import json
import logging
import re
import time
from collections import defaultdict
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.llm_gateway import gateway_chat_completion
from app.core.llm_usage import record_response_usage_for
from app.core.prometheus import GRAPH_RAG_EXTRACTION_LATENCY, GRAPH_RAG_EXTRACTION_TOTAL
from app.models.document import Document, DocumentChunk, DocumentChunkOverride, DocumentStatus
from app.models.graph import GraphEntity, GraphEntityMention, GraphRelation
from app.rag.graph_chunk_policy import (
    chunk_enabled_condition,
    effective_chunk_text,
)
from app.rag.graph_linking import (
    bfs_paths,
    build_adjacency,
    link_entities,
    normalize_entity_name,
    query_entity_spans,
)

logger = logging.getLogger(__name__)

# 图数据与幂等标记共用同一 TTL（旧读缓存兼容；DB 才是真源）。
_TTL_SECONDS = 86400 * 30

# 引用片段上限：证据是原文子串，2000 字符足以覆盖一句/一段，避免异常长证据。
_MAX_QUOTE_CHARS = 2000
# LLM 提示中的单块截断：控制批量提示的体积。
_MAX_PROMPT_CHUNK_CHARS = 1800

_GRAPH_TYPES = (
    "PERSON",
    "ORGANIZATION",
    "LOCATION",
    "EVENT",
    "CONCEPT",
    "PRODUCT",
    "TECHNOLOGY",
    "UNKNOWN",
)

# 关系类型白名单（LLM 输出越界时收敛为 RELATED_TO，避免脏字符串进 DB）。
_RELATION_TYPES = {
    "WORK_AT",
    "OWN",
    "OWNS",
    "LOCATED_IN",
    "PART_OF",
    "KNOWS",
    "CREATE",
    "BELONGS_TO",
    "BELONG_TO",
    "EMPLOYS",
    "SUBSIDIARY_OF",
    "PARTICIPATES",
    "REQUIRES",
    "RESPONSIBLE_FOR",
    "MANAGES",
    "PARTNERS",
    "CO_OCCURS",
    "RELATED_TO",
}


def _require_org(organization_id: int | None, method: str) -> int:
    """A2 P0（fail-closed）：图谱按组织分区，缺组织上下文一律拒绝。"""
    if organization_id is None:
        raise ValueError(f"GraphRAGService.{method} 缺少 organization_id，拒绝跨租户访问")
    return int(organization_id)


def _new_session_factory(session_factory: Any = None) -> async_sessionmaker[AsyncSession]:
    return session_factory or AsyncSessionLocal


def _normalize_text(text: str) -> str:
    return " ".join((text or "").split())


def _clamp_confidence(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    return max(0.0, min(1.0, number))


def _normalize_entity_type(value: Any) -> str:
    entity_type = str(value or "UNKNOWN").strip().upper()
    return entity_type if entity_type in _GRAPH_TYPES else "UNKNOWN"


def _normalize_relation_type(value: Any) -> str:
    relation_type = re.sub(r"[^A-Z0-9_]+", "_", str(value or "RELATED_TO").strip().upper())
    relation_type = relation_type.strip("_")[:64] or "RELATED_TO"
    return relation_type if relation_type in _RELATION_TYPES else "RELATED_TO"


def _clean_aliases(aliases: Any, normalized_name: str) -> list[str]:
    """别名校验：仅非空字符串、<=255、规范化后不重复且不等于本体名。"""
    cleaned: list[str] = []
    seen: set[str] = set()
    if not isinstance(aliases, list):
        return cleaned
    for alias in aliases:
        if not isinstance(alias, str):
            continue
        text = alias.strip()
        if not text or len(text) > 255:
            continue
        normalized = normalize_entity_name(text)
        if len(normalized) < 2 or normalized == normalized_name or normalized in seen:
            continue
        seen.add(normalized)
        cleaned.append(text)
        if len(cleaned) >= 20:
            break
    return cleaned


def _contains_span(text: str, needle: str) -> bool:
    """证据校验：按空白归一后做包含判断（不忽略正文中间的真实标点差异）。"""
    haystack = _normalize_text(text)
    target = _normalize_text(needle)
    return bool(target) and target.casefold() in haystack.casefold()


def _derive_quote(text: str, name: str, target: str | None = None) -> str:
    """从 chunk 原文推导证据片段（实体名必须真实出现，否则返回空串）。"""
    if not text or not name:
        return ""
    lowered = text.casefold()
    start = lowered.find(name.casefold())
    if start < 0:
        return ""
    end = start + len(name)
    if target:
        target_start = lowered.find(target.casefold())
        if target_start >= 0:
            start = min(start, target_start)
            end = max(end, target_start + len(target))
    quote_start = max(0, start - 60)
    quote_end = min(len(text), end + 120)
    quote = text[quote_start:quote_end].strip()
    return quote[:_MAX_QUOTE_CHARS]


class GraphRAGService:
    entity_types = {
        "PERSON": "人物",
        "ORGANIZATION": "组织/公司",
        "LOCATION": "地点",
        "EVENT": "事件",
        "CONCEPT": "概念",
        "PRODUCT": "产品",
        "TECHNOLOGY": "技术",
    }

    def __init__(self) -> None:
        self._redis_key = "rag:graph"
        # 旧读缓存的内存态（仅 load/save 兼容路径使用；检索与 API 一律读 DB）。
        self._graphs: dict[int, dict[str, dict[str, Any]]] = {}

    # ---- legacy Redis read cache（不再作为真源） ----

    def _graph_for(self, organization_id: int) -> dict[str, dict[str, Any]]:
        if organization_id not in self._graphs:
            self._graphs[organization_id] = defaultdict(
                lambda: {
                    "entity_type": "UNKNOWN",
                    "description": "",
                    "relationships": [],
                    "occurrences": 0,
                }
            )
        return self._graphs[organization_id]

    def _redis_key_for(self, organization_id: int) -> str:
        return f"{self._redis_key}:{organization_id}"

    def _docs_key_for(self, organization_id: int) -> str:
        return f"{self._redis_key}:docs:{organization_id}"

    async def load(self, organization_id: int | None = None) -> None:
        """读取旧 Redis 缓存（只读辅助；缺缓存/Redis 故障均静默保持内存态）。"""
        organization_id = _require_org(organization_id, "load")
        from app.core.redis import redis_client

        if not redis_client:
            return
        try:
            raw = await redis_client.get(self._redis_key_for(organization_id))
            if raw:
                data = json.loads(raw)
                graph = self._graph_for(organization_id)
                graph.clear()
                graph.update(data)
        except Exception as e:
            logger.warning(f"GraphRAG load from Redis failed: {e}")

    async def save(self, organization_id: int | None = None) -> None:
        """把当前内存态写成 Redis 读缓存（旧调用兼容；不承担真源职责）。"""
        organization_id = _require_org(organization_id, "save")
        from app.core.redis import redis_client

        if not redis_client:
            return
        try:
            await redis_client.setex(
                self._redis_key_for(organization_id),
                _TTL_SECONDS,
                json.dumps(dict(self._graph_for(organization_id)), ensure_ascii=False),
            )
        except Exception as e:
            logger.warning(f"GraphRAG save to Redis failed: {e}")

    async def _invalidate_read_cache(self, organization_id: int) -> None:
        """写后失效：旧整图缓存可能落后于 DB，删除后由读方按 DB 重建。"""
        from app.core.redis import redis_client

        if not redis_client:
            return
        try:
            await redis_client.delete(self._redis_key_for(organization_id))
        except Exception as e:  # noqa: BLE001 — 缓存失效失败不得影响 DB 写入结果
            logger.warning(f"GraphRAG read cache invalidation failed: {e}")

    # ---- legacy LLM/规则抽取（兼容旧调用；写链使用下方 chunk 批量路径） ----

    async def extract_entities_with_llm(
        self, text: str, llm_client: Any = None
    ) -> list[dict[str, Any]]:
        if not text or len(text) < 50:
            return []

        prompt = f"""从以下文本中提取实体及其关系。以JSON数组格式返回。

文本内容：
{text[:2000]}

要求：
1. 识别实体类型：PERSON（人物）、ORGANIZATION（组织/公司）、LOCATION（地点）、EVENT（事件）、CONCEPT（概念）、PRODUCT（产品）、TECHNOLOGY（技术）
2. 识别实体间关系：WORK_AT（任职）、OWN（拥有）、LOCATED_IN（位于）、PART_OF（属于）、KNOWS（认识）、CREATE（创造）、BELONG_TO（属于）
3. 返回格式：[{{"entity": "实体名", "type": "类型", "description": "描述", "relations": [{{"target": "目标实体", "relation": "关系类型"}}]}}]

JSON返回："""

        try:
            if llm_client:
                from app.core.config import settings as app_settings

                response = await gateway_chat_completion(
                    llm_client,
                    read_timeout=float(getattr(app_settings, "AI_STREAM_TIMEOUT", 60)),
                    tier="utility",
                    model=app_settings.DEEPSEEK_MODEL,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.1,
                )
                content = response.choices[0].message.content
                content = content.strip().strip("```json").strip("```").strip()
                parsed = json.loads(content)
                if not isinstance(parsed, list) or any(not isinstance(e, dict) for e in parsed):
                    raise ValueError("LLM 提取结果不是实体对象数组")
                return parsed
        except Exception as e:
            logger.warning(f"LLM entity extraction failed: {e}")

        return self._rule_based_extraction(text)

    def _rule_based_extraction(self, text: str) -> list[dict[str, Any]]:
        entities = []
        for name, entity_type, _start, _end in self._rule_based_spans(text):
            entities.append(
                {"entity": name, "type": entity_type, "description": "", "relations": []}
            )
        return entities[:20]

    # 回退抽取的边界词/字符：实体名不跨越谓词、介词、标点与空白。
    _BOUNDARY_WORDS = (
        "批准",
        "负责",
        "推进",
        "参与",
        "建设",
        "开展",
        "担任",
        "根据",
        "要求",
        "由",
        "让",
        "的",
        "和",
        "与",
        "及",
        "在",
        "为",
        "是",
        "对",
        "将",
        "把",
        "从",
        "向",
        "并",
    )
    _BOUNDARY_CHARS = frozenset("，。；：、！？,.;:!?（）()[]【】《》\"'“”‘’ \t\r\n")
    _ORG_SUFFIXES = (
        "公司",
        "集团",
        "大学",
        "研究院",
        "研究所",
        "中心",
        "机构",
        "银行",
        "酒店",
        "委员会",
        "事业部",
    )
    _LOCATION_SUFFIXES = ("市", "省", "区", "县", "镇", "街道", "路", "大厦", "园区")
    _CONCEPT_SUFFIXES = ("项目", "计划", "系统", "平台", "工程", "方案")
    _ROLE_WORDS = (
        "负责",
        "担任",
        "经理",
        "总监",
        "总裁",
        "主任",
        "教授",
        "博士",
        "先生",
        "女士",
        "出席",
        "参加",
    )

    @classmethod
    def _name_start_before(cls, text: str, end_index: int) -> int:
        """实体名起点：最后一个边界词/标点之后。"""
        prefix = text[:end_index]
        cut = 0
        for word in cls._BOUNDARY_WORDS:
            index = prefix.rfind(word)
            if index >= 0:
                cut = max(cut, index + len(word))
        for index, char in enumerate(prefix):
            if char in cls._BOUNDARY_CHARS:
                cut = max(cut, index + 1)
        return cut

    @classmethod
    def _suffix_spans(
        cls, text: str, suffixes: tuple[str, ...], entity_type: str, max_len: int
    ) -> list[tuple[str, str, int, int]]:
        spans: list[tuple[str, str, int, int]] = []
        for suffix in suffixes:
            cursor = 0
            while True:
                index = text.find(suffix, cursor)
                if index < 0:
                    break
                end = index + len(suffix)
                cut = cls._name_start_before(text, index)
                name = text[cut:end].strip()
                if len(name) > max_len:
                    name = name[-max_len:]
                if len(name) >= len(suffix) + 1:
                    start = end - len(name)
                    spans.append((name, entity_type, start, end))
                cursor = end
        return spans

    def _rule_based_spans(self, text: str) -> list[tuple[str, str, int, int]]:
        """确定性回退：返回（名称, 类型, 起, 止），关系由共现门控另行生成。

        实体名从后缀锚点向前取到最近边界（谓词/介词/标点/空白），避免旧回退
        把「星河科技公司批准张伟负责蓝湖项目」整句吞成一个实体。关系不在
        这里生成——回退关系必须经过「同一对实体 >=2 个 chunk 共现」门控。
        """
        spans: list[tuple[str, str, int, int]] = []
        spans.extend(self._suffix_spans(text, self._ORG_SUFFIXES, "ORGANIZATION", 30))
        spans.extend(self._suffix_spans(text, self._LOCATION_SUFFIXES, "LOCATION", 20))
        spans.extend(self._suffix_spans(text, self._CONCEPT_SUFFIXES, "CONCEPT", 30))

        # 人物：取职位/动作词前的 2–4 个 CJK 字符（张伟负责、李娜参加）。
        for role in self._ROLE_WORDS:
            for match in re.finditer(role, text):
                cut = self._name_start_before(text, match.start())
                segment = text[cut : match.start()]
                person = re.search(r"([㐀-䶿一-鿿]{2,4})$", segment)
                if person:
                    spans.append(
                        (
                            person.group(1),
                            "PERSON",
                            cut + person.start(1),
                            cut + person.end(1),
                        )
                    )
        # 拉丁人名（Two Words 形式）。
        for match in re.finditer(r"([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)", text):
            spans.append((match.group(1), "PERSON", match.start(1), match.end(1)))

        deduped: list[tuple[str, str, int, int]] = []
        seen: set[tuple[str, str]] = set()
        for name, entity_type, start, end in sorted(spans, key=lambda row: (row[2], row[3])):
            name = name.strip()
            if len(name) < 2:
                continue
            key = (normalize_entity_name(name), entity_type)
            if not key[0] or key in seen:
                continue
            seen.add(key)
            deduped.append((name, entity_type, start, end))
        return deduped[: settings.GRAPH_RAG_EXTRACT_MAX_ENTITIES_PER_CHUNK]

    # ---- chunk-batched extraction ----

    @staticmethod
    def _normalize_chunks(chunks: list[dict[str, Any]] | None) -> list[dict[str, str]]:
        normalized: list[dict[str, str]] = []
        for chunk in chunks or []:
            chunk_id = str(chunk.get("chunk_id") or "").strip()
            text = str(chunk.get("text") or chunk.get("chunk_text") or "")
            if chunk_id and text.strip():
                normalized.append({"chunk_id": chunk_id, "text": text})
        return normalized

    def _validate_llm_entities(
        self, parsed: Any, chunk_map: dict[str, str]
    ) -> list[dict[str, Any]]:
        """逐条校验 LLM 输出：实体/证据必须能在对应 chunk 回读，否则丢弃。"""
        if isinstance(parsed, dict):
            parsed = parsed.get("entities")
        if not isinstance(parsed, list):
            return []
        max_entities = settings.GRAPH_RAG_EXTRACT_MAX_ENTITIES_PER_CHUNK
        max_relations = settings.GRAPH_RAG_EXTRACT_MAX_RELATIONS_PER_CHUNK
        accepted: list[dict[str, Any]] = []
        per_chunk: dict[str, int] = defaultdict(int)

        for item in parsed:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or item.get("entity") or "").strip()
            chunk_id = str(item.get("chunk_id") or "").strip()
            text = chunk_map.get(chunk_id)
            if not name or text is None or len(name) > 255:
                continue
            if per_chunk[chunk_id] >= max_entities:
                continue
            # 严格 provenance：实体名必须逐字出现在该 chunk；不能回读就不入图。
            if not _contains_span(text, name):
                continue
            quote = item.get("quote")
            if not isinstance(quote, str) or not _contains_span(text, quote):
                quote = _derive_quote(text, name)
            quote = quote.strip()[:_MAX_QUOTE_CHARS]
            if not quote:
                continue
            aliases = _clean_aliases(item.get("aliases"), normalize_entity_name(name)[:255])
            relations: list[dict[str, Any]] = []
            for relation in item.get("relations") or []:
                if not isinstance(relation, dict):
                    continue
                target = str(relation.get("target") or relation.get("target_entity") or "").strip()
                if (
                    not target
                    or len(target) > 255
                    or target == name
                    or not _contains_span(text, target)
                ):
                    continue
                relation_quote = relation.get("quote")
                if not isinstance(relation_quote, str) or not _contains_span(text, relation_quote):
                    relation_quote = _derive_quote(text, name, target) or quote
                relation_quote = relation_quote.strip()[:_MAX_QUOTE_CHARS]
                if not relation_quote:
                    continue
                relations.append(
                    {
                        "source": name,
                        "target": target,
                        "relation_type": _normalize_relation_type(
                            relation.get("relation") or relation.get("type")
                        ),
                        "chunk_id": chunk_id,
                        "quote": relation_quote[:_MAX_QUOTE_CHARS],
                        "confidence": _clamp_confidence(relation.get("confidence"), 0.7),
                    }
                )
                if len(relations) >= max_relations:
                    break
            per_chunk[chunk_id] += 1
            accepted.append(
                {
                    "name": name[:255],
                    "entity_type": _normalize_entity_type(item.get("type")),
                    "aliases": aliases,
                    "chunk_id": chunk_id,
                    "quote": quote[:_MAX_QUOTE_CHARS],
                    "confidence": _clamp_confidence(item.get("confidence"), 0.7),
                    "relations": relations,
                }
            )
        return accepted

    def _fallback_chunk_entities(self, chunk: dict[str, str]) -> list[dict[str, Any]]:
        text = chunk["text"]
        entities: list[dict[str, Any]] = []
        for name, entity_type, start, end in self._rule_based_spans(text):
            quote = text[max(0, start - 60) : min(len(text), end + 120)].strip()
            if not quote:
                continue
            entities.append(
                {
                    "name": name[:255],
                    "entity_type": entity_type,
                    "aliases": [],
                    "chunk_id": chunk["chunk_id"],
                    "quote": quote[:_MAX_QUOTE_CHARS],
                    # 回退实体置信度刻意低：只有重复共现（>=2 chunk）才升级为边。
                    "confidence": 0.4,
                    "relations": [],
                }
            )
        return entities

    def _fallback_cooccurrence_relations(
        self, chunk_entities: list[tuple[str, str, list[dict[str, Any]]]]
    ) -> list[dict[str, Any]]:
        """回退模式的关系：同一对实体在 >=2 个 chunk 共现才写边（不写低置信边）。"""
        pair_chunks: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
        chunk_texts: dict[str, str] = {}
        for chunk_id, text, entities in chunk_entities:
            chunk_texts[chunk_id] = text
            names: list[tuple[str, str]] = []
            seen: set[tuple[str, str]] = set()
            for entity in entities:
                key = (normalize_entity_name(entity["name"]), entity["name"])
                if not key[0] or key in seen:
                    continue
                seen.add(key)
                names.append(key)
            for index, (norm_a, name_a) in enumerate(names):
                for norm_b, name_b in names[index + 1 :]:
                    if norm_a == norm_b:
                        continue
                    ordered = sorted([(norm_a, name_a), (norm_b, name_b)])
                    pair_key = (ordered[0][1], ordered[1][1])
                    pair_chunks[pair_key].append((chunk_id, ""))

        relations: list[dict[str, Any]] = []
        max_relations = settings.GRAPH_RAG_EXTRACT_MAX_RELATIONS_PER_CHUNK
        for (source, target), occurrences in sorted(pair_chunks.items()):
            distinct_chunks = {chunk_id for chunk_id, _ in occurrences}
            if len(distinct_chunks) < 2:
                continue
            chunk_id = sorted(distinct_chunks)[0]
            quote = _derive_quote(chunk_texts.get(chunk_id, ""), source, target) or ""
            if not quote:
                continue
            relations.append(
                {
                    "source": source,
                    "target": target,
                    "relation_type": "CO_OCCURS",
                    "chunk_id": chunk_id,
                    "quote": quote[:_MAX_QUOTE_CHARS],
                    "confidence": min(0.8, 0.4 + 0.2 * len(distinct_chunks)),
                }
            )
            if len(relations) >= max_relations * max(1, len(chunk_entities)):
                break
        return relations

    async def _llm_extract_batch(
        self,
        chunks: list[dict[str, str]],
        llm_client: Any,
        model: str,
        *,
        organization_id: int | None = None,
        user_id: int | None = None,
    ) -> Any:
        max_entities = settings.GRAPH_RAG_EXTRACT_MAX_ENTITIES_PER_CHUNK
        blocks = "\n\n".join(
            f"[{chunk['chunk_id']}]\n{chunk['text'][:_MAX_PROMPT_CHUNK_CHARS]}" for chunk in chunks
        )
        prompt = f"""你是企业知识图谱抽取器。输入是若干文本块，每块以 [chunk_id] 开头。
抽取实体和实体间关系，严格返回 JSON 数组，不要输出其它文字。
每个元素：
{{"name": "实体标准名", "type": "PERSON|ORGANIZATION|LOCATION|EVENT|CONCEPT|PRODUCT|TECHNOLOGY",
 "aliases": ["别名"], "chunk_id": "输入块 id",
 "quote": "包含该实体的原文片段（必须逐字来自该块）", "confidence": 0.0-1.0,
 "relations": [{{"target": "目标实体名", "type": "WORK_AT|LOCATED_IN|PART_OF|BELONGS_TO|RELATED_TO",
   "quote": "同时包含两个实体的原文片段", "confidence": 0.0-1.0}}]}}
约束：name 与 quote 必须逐字出现在对应 chunk；无法给出证据的实体/关系不要输出；
每个 chunk 最多 {max_entities} 个实体；只输出 JSON 数组。

文本块：
{blocks}

JSON 数组："""
        response = await gateway_chat_completion(
            llm_client,
            read_timeout=float(getattr(settings, "AI_STREAM_TIMEOUT", 60)),
            tier="utility",
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
        )
        # M-10：GraphRAG 抽取使用服务端 key——provider usage 有值即按
        # source=graph_extraction 归因（无 user 上下文的内部任务不写账）。
        await record_response_usage_for(
            response,
            model=model,
            source="graph_extraction",
            organization_id=organization_id,
            user_id=user_id,
            feature="graph_extraction",
        )
        content = (response.choices[0].message.content or "").strip()
        if content.startswith("```"):
            content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.IGNORECASE)
        return json.loads(content)

    async def extract_graph_from_chunks(
        self,
        chunks: list[dict[str, Any]],
        *,
        llm_client: Any = None,
        model: str | None = None,
        timeout: float | None = None,
        organization_id: int | None = None,
        user_id: int | None = None,
    ) -> dict[str, Any]:
        """按 chunk 批量抽取实体/关系；单批失败只回退该批，不阻断整篇。

        ``organization_id`` / ``user_id`` 仅用于 LLM usage 归因
        （source=graph_extraction），不参与抽取逻辑；缺省时保持旧行为。
        """
        normalized = self._normalize_chunks(chunks)
        if not normalized:
            return {"entities": [], "relations": [], "method": "empty", "batches": 0}

        batch_size = max(1, int(settings.GRAPH_RAG_EXTRACT_BATCH_SIZE))
        # timeout = 整篇文档的 LLM 抽取预算（默认 60s < worker 心跳 90s）；
        # 单批另有更短的超时，超预算/超时的批回退正则，不拖死 worker。
        overall_budget = float(timeout or settings.GRAPH_RAG_EXTRACT_TIMEOUT_SECONDS or 60.0)
        batch_timeout_cap = float(settings.GRAPH_RAG_EXTRACT_BATCH_TIMEOUT_SECONDS or 20.0)
        deadline = time.monotonic() + overall_budget
        model_name = model or settings.GRAPH_RAG_EXTRACT_MODEL or settings.DEEPSEEK_MODEL
        entities: list[dict[str, Any]] = []
        relations: list[dict[str, Any]] = []
        fallback_chunk_entities: list[tuple[str, str, list[dict[str, Any]]]] = []
        llm_batches = 0
        fallback_batches = 0

        batches = [
            normalized[index : index + batch_size]
            for index in range(0, len(normalized), batch_size)
        ]
        for batch in batches:
            chunk_map = {chunk["chunk_id"]: chunk["text"] for chunk in batch}
            accepted: list[dict[str, Any]] = []
            remaining = deadline - time.monotonic()
            if llm_client is not None and remaining > 0.05:
                try:
                    parsed = await asyncio.wait_for(
                        self._llm_extract_batch(
                            batch,
                            llm_client,
                            model_name,
                            organization_id=organization_id,
                            user_id=user_id,
                        ),
                        timeout=min(batch_timeout_cap, remaining),
                    )
                    accepted = self._validate_llm_entities(parsed, chunk_map)
                    if accepted:
                        llm_batches += 1
                except Exception as e:
                    logger.warning(
                        "GraphRAG LLM extraction batch failed, falling back: %s",
                        type(e).__name__,
                    )
            if not accepted:
                fallback_batches += 1
                batch_entities: list[dict[str, Any]] = []
                for chunk in batch:
                    chunk_entities = self._fallback_chunk_entities(chunk)
                    batch_entities.extend(chunk_entities)
                    fallback_chunk_entities.append(
                        (chunk["chunk_id"], chunk["text"], chunk_entities)
                    )
                accepted = batch_entities
            for entity in accepted:
                entities.append(entity)

        if fallback_chunk_entities:
            relations.extend(self._fallback_cooccurrence_relations(fallback_chunk_entities))

        if llm_batches and fallback_batches:
            method = "mixed"
        elif llm_batches:
            method = "llm"
        elif fallback_batches:
            method = "fallback"
        else:
            method = "empty"
        return {
            "entities": entities,
            "relations": relations,
            "method": method,
            "batches": len(batches),
        }

    # ---- DB storage (truth) ----

    async def _entity_index(
        self, session: AsyncSession, organization_id: int
    ) -> dict[tuple[str, str], GraphEntity]:
        rows = (
            await session.execute(
                select(GraphEntity).where(GraphEntity.organization_id == organization_id)
            )
        ).scalars()
        return {(row.normalized_name, row.entity_type): row for row in rows}

    async def _ensure_entity(
        self,
        session: AsyncSession,
        index: dict[tuple[str, str], GraphEntity],
        organization_id: int,
        name: str,
        entity_type: str,
        aliases: list[str],
    ) -> GraphEntity:
        normalized = normalize_entity_name(name)[:255]
        entity_type = _normalize_entity_type(entity_type)
        key = (normalized, entity_type)
        existing = index.get(key)
        if existing is not None:
            current = existing.aliases if isinstance(existing.aliases, list) else []
            existing.aliases = _clean_aliases([*current, *aliases], normalized)
            if len(name) > len(existing.canonical_name or ""):
                existing.canonical_name = name[:255]
            return existing

        entity = GraphEntity(
            organization_id=organization_id,
            canonical_name=name[:255],
            normalized_name=normalized,
            entity_type=entity_type,
            aliases=_clean_aliases(aliases, normalized),
        )
        try:
            async with session.begin_nested():
                session.add(entity)
                await session.flush()
        except IntegrityError:
            # 并发写同一实体：唯一约束是最终防线，失败后回读已存在行。
            entity = (
                await session.execute(
                    select(GraphEntity).where(
                        GraphEntity.organization_id == organization_id,
                        GraphEntity.normalized_name == normalized,
                        GraphEntity.entity_type == entity_type,
                    )
                )
            ).scalar_one()
        index[key] = entity
        return entity

    @staticmethod
    def _entity_candidates(
        index: dict[tuple[str, str], GraphEntity], name: str
    ) -> list[GraphEntity]:
        """同名（任意类型）候选，按实体 id 排序保证确定性。"""
        normalized = normalize_entity_name(name)[:255]
        return sorted(
            (entity for (norm, _type), entity in index.items() if norm == normalized),
            key=lambda entity: entity.id,
        )

    @staticmethod
    async def _insert_relation_if_absent(session: AsyncSession, **values: Any) -> bool:
        """并发安全的关系 upsert：唯一约束冲突时回滚 savepoint 并返回 False。"""
        try:
            async with session.begin_nested():
                session.add(GraphRelation(**values))
                await session.flush()
            return True
        except IntegrityError:
            # 另一个 writer 已写入同一 (org, source, target, type) 边。
            return False

    async def rebuild_document_graph(
        self,
        *,
        document_id: str,
        organization_id: int | None,
        chunks: list[dict[str, Any]],
        extraction: dict[str, Any] | None = None,
        llm_client: Any = None,
        model: str | None = None,
        timeout: float | None = None,
        session_factory: Any = None,
        user_id: int | None = None,
    ) -> dict[str, Any]:
        """单文档图谱重建（幂等）：替换该文档的 mentions/relations，不产生重复。

        DB 事务内先删本文件的旧 mentions（及其作为证据的关系），再插入校验
        通过的实体/证据/边；实体行按 ``(org, normalized_name, entity_type)``
        upsert，别名并集保留。任何证据不能回读的实体/关系在抽取阶段已被丢弃。
        """
        organization_id = _require_org(organization_id, "rebuild_document_graph")
        normalized_chunks = self._normalize_chunks(chunks)
        if extraction is None:
            # 批次六十一：LLM 抽取是真实成本面——预算超限时降级为规则抽取
            # （llm_client=None），图谱可能更稀疏但绝不偷偷烧模型。
            from app.exceptions import QuotaExceededError
            from app.services.organization_settings_service import enforce_organization_quota

            try:
                await enforce_organization_quota(
                    session_factory or AsyncSessionLocal,
                    organization_id,
                    user_id=None,
                )
            except QuotaExceededError:
                llm_client = None
            started = time.perf_counter()
            extraction = await self.extract_graph_from_chunks(
                normalized_chunks,
                llm_client=llm_client,
                model=model,
                timeout=timeout,
                organization_id=organization_id,
                user_id=user_id,
            )
            GRAPH_RAG_EXTRACTION_LATENCY.observe(time.perf_counter() - started)
            GRAPH_RAG_EXTRACTION_TOTAL.labels(method=str(extraction.get("method") or "empty")).inc()
        entities = extraction.get("entities") or []
        relations = extraction.get("relations") or []
        method = str(extraction.get("method") or "empty")
        if not normalized_chunks:
            return {
                "status": "empty",
                "entities": 0,
                "mentions": 0,
                "relations": 0,
                "method": method,
            }

        chunk_map = {chunk["chunk_id"]: chunk["text"] for chunk in normalized_chunks}
        factory = _new_session_factory(session_factory)
        async with factory() as session:
            old_mention_ids = list(
                (
                    await session.execute(
                        select(GraphEntityMention.id).where(
                            GraphEntityMention.organization_id == organization_id,
                            GraphEntityMention.document_id == document_id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            if old_mention_ids:
                await session.execute(
                    delete(GraphRelation).where(
                        GraphRelation.organization_id == organization_id,
                        GraphRelation.evidence_mention_id.in_(old_mention_ids),
                    )
                )
            await session.execute(
                delete(GraphEntityMention).where(
                    GraphEntityMention.organization_id == organization_id,
                    GraphEntityMention.document_id == document_id,
                )
            )

            index = await self._entity_index(session, organization_id)
            mentions: dict[tuple[int, str], dict[str, Any]] = {}
            relation_specs: list[dict[str, Any]] = []
            entity_ids: set[int] = set()

            for entity_spec in entities:
                name = str(entity_spec.get("name") or "").strip()
                chunk_id = str(entity_spec.get("chunk_id") or "").strip()
                quote = str(entity_spec.get("quote") or "").strip()
                text = chunk_map.get(chunk_id)
                if not name or text is None or not quote:
                    continue
                if not _contains_span(text, name) or not _contains_span(text, quote):
                    continue
                entity = await self._ensure_entity(
                    session,
                    index,
                    organization_id,
                    name,
                    str(entity_spec.get("entity_type") or "UNKNOWN"),
                    list(entity_spec.get("aliases") or []),
                )
                confidence = _clamp_confidence(entity_spec.get("confidence"), 0.4)
                mention_key = (entity.id, chunk_id)
                previous = mentions.get(mention_key)
                if previous is None or confidence > previous["confidence"]:
                    mentions[mention_key] = {
                        "entity_id": entity.id,
                        "organization_id": organization_id,
                        "document_id": document_id,
                        "chunk_id": chunk_id,
                        "quote": quote[:_MAX_QUOTE_CHARS],
                        "confidence": confidence,
                    }
                entity_ids.add(entity.id)

                for relation in entity_spec.get("relations") or []:
                    relation_specs.append(
                        {
                            "source": name,
                            "source_type": entity.entity_type,
                            "target": str(relation.get("target") or "").strip(),
                            "chunk_id": chunk_id,
                            "relation_type": _normalize_relation_type(
                                relation.get("relation_type") or relation.get("relation")
                            ),
                            "quote": str(relation.get("quote") or quote)[:_MAX_QUOTE_CHARS],
                            "confidence": _clamp_confidence(relation.get("confidence"), confidence),
                        }
                    )

            for relation in relations:
                relation_specs.append(
                    {
                        "source": str(relation.get("source") or "").strip(),
                        "source_type": "UNKNOWN",
                        "target": str(relation.get("target") or "").strip(),
                        "chunk_id": str(relation.get("chunk_id") or "").strip(),
                        "relation_type": _normalize_relation_type(
                            relation.get("relation_type") or relation.get("relation")
                        ),
                        "quote": str(relation.get("quote") or "")[:_MAX_QUOTE_CHARS],
                        "confidence": _clamp_confidence(relation.get("confidence"), 0.5),
                    }
                )

            mention_rows: list[GraphEntityMention] = []
            mention_by_entity_chunk: dict[tuple[int, str], GraphEntityMention] = {}
            for mention in mentions.values():
                row = GraphEntityMention(
                    entity_id=mention["entity_id"],
                    organization_id=organization_id,
                    document_id=document_id,
                    chunk_id=mention["chunk_id"],
                    quote=mention["quote"],
                    confidence=mention["confidence"],
                )
                mention_rows.append(row)
                mention_by_entity_chunk[(mention["entity_id"], mention["chunk_id"])] = row
            if mention_rows:
                session.add_all(mention_rows)
                await session.flush()

            inserted_relations = 0
            touched_entity_ids = set(entity_ids)
            relation_keys: set[tuple[int, int, str]] = set()
            existing_relations = {
                (int(row[0]), int(row[1]), str(row[2]))
                for row in (
                    await session.execute(
                        select(
                            GraphRelation.source_entity_id,
                            GraphRelation.target_entity_id,
                            GraphRelation.relation_type,
                        ).where(GraphRelation.organization_id == organization_id)
                    )
                ).all()
            }
            for spec in relation_specs:
                target_name = spec["target"]
                source_name = spec["source"]
                chunk_id = spec["chunk_id"]
                text = chunk_map.get(chunk_id)
                if (
                    not source_name
                    or not target_name
                    or source_name == target_name
                    or text is None
                    or not _contains_span(text, source_name)
                    or not _contains_span(text, target_name)
                ):
                    continue
                source_candidates = self._entity_candidates(index, source_name)
                source_type = _normalize_entity_type(spec["source_type"])
                source_entity = next(
                    (
                        candidate
                        for candidate in source_candidates
                        if candidate.entity_type == source_type
                    ),
                    None,
                )
                if source_entity is None:
                    source_entity = next(
                        (
                            candidate
                            for candidate in source_candidates
                            if (candidate.id, chunk_id) in mention_by_entity_chunk
                        ),
                        source_candidates[0] if source_candidates else None,
                    )
                if source_entity is None:
                    source_entity = await self._ensure_entity(
                        session,
                        index,
                        organization_id,
                        source_name,
                        "UNKNOWN",
                        [],
                    )
                target_candidates = self._entity_candidates(index, target_name)
                target_entity = next(
                    (
                        candidate
                        for candidate in target_candidates
                        if (candidate.id, chunk_id) in mention_by_entity_chunk
                    ),
                    target_candidates[0] if target_candidates else None,
                )
                if target_entity is None:
                    target_entity = await self._ensure_entity(
                        session, index, organization_id, target_name, "UNKNOWN", []
                    )
                touched_entity_ids.update({source_entity.id, target_entity.id})
                # 目标实体也必须有本 chunk 的证据 mention（不能凭空出现）。
                mention_key = (target_entity.id, chunk_id)
                if mention_key not in mention_by_entity_chunk:
                    target_mention = GraphEntityMention(
                        entity_id=target_entity.id,
                        organization_id=organization_id,
                        document_id=document_id,
                        chunk_id=chunk_id,
                        quote=spec["quote"] or _derive_quote(text, target_name),
                        confidence=min(0.7, spec["confidence"]),
                    )
                    session.add(target_mention)
                    await session.flush()
                    mention_by_entity_chunk[mention_key] = target_mention
                    mention_rows.append(target_mention)
                source_mention = mention_by_entity_chunk.get((source_entity.id, chunk_id))
                if source_mention is None:
                    continue
                relation_key = (
                    source_entity.id,
                    target_entity.id,
                    spec["relation_type"],
                )
                if relation_key in relation_keys or relation_key in existing_relations:
                    continue
                inserted = await self._insert_relation_if_absent(
                    session,
                    organization_id=organization_id,
                    source_entity_id=source_entity.id,
                    target_entity_id=target_entity.id,
                    relation_type=spec["relation_type"],
                    weight=max(0.0, min(1.0, spec["confidence"])),
                    evidence_mention_id=source_mention.id,
                )
                relation_keys.add(relation_key)
                inserted_relations += int(inserted)

            await session.commit()
            status = "extracted" if touched_entity_ids else "empty"
            result = {
                "status": status,
                "entities": len(touched_entity_ids),
                "mentions": len(mention_rows),
                "relations": inserted_relations,
                "method": method,
            }
        await self._invalidate_read_cache(organization_id)
        return result

    async def ingest_document(
        self,
        *,
        document_id: str,
        organization_id: int | None = None,
        text: str | None = None,
        chunks: list[dict[str, Any]] | None = None,
        llm_client: Any = None,
        timeout: float | None = None,
        model: str | None = None,
        session_factory: Any = None,
        user_id: int | None = None,
    ) -> dict[str, Any]:
        """worker INDEXED 之后 / backfill 的唯一写入口（幂等重建）。

        ``user_id``：可选的文档上传者；用于把抽取 LLM usage 归因到真实用户
        （M-10），不影响图谱内容与幂等语义。
        """
        organization_id = _require_org(organization_id, "ingest_document")
        if chunks is None:
            # 兼容旧 text 调用：合成单块（chunk_id=document_id）。若 DB 中不
            # 存在同 id 的真实 chunk，检索侧 provenance JOIN 会丢弃它。
            chunks = [
                {"chunk_id": document_id, "text": text or ""},
            ]
        return await self.rebuild_document_graph(
            document_id=document_id,
            organization_id=organization_id,
            chunks=chunks,
            llm_client=llm_client,
            model=model,
            timeout=timeout,
            session_factory=session_factory,
            user_id=user_id,
        )

    async def is_document_extracted(
        self,
        document_id: str,
        organization_id: int | None = None,
        session_factory: Any = None,
    ) -> bool:
        organization_id = _require_org(organization_id, "is_document_extracted")
        factory = _new_session_factory(session_factory)
        async with factory() as session:
            count = (
                await session.execute(
                    select(func.count(GraphEntityMention.id))
                    .join(
                        DocumentChunk,
                        (DocumentChunk.id == GraphEntityMention.chunk_id)
                        & (DocumentChunk.document_id == GraphEntityMention.document_id),
                    )
                    .join(Document, Document.id == GraphEntityMention.document_id)
                    .where(
                        GraphEntityMention.organization_id == organization_id,
                        GraphEntityMention.document_id == document_id,
                        Document.organization_id == organization_id,
                        Document.status == DocumentStatus.INDEXED,
                    )
                )
            ).scalar_one()
        return bool(count)

    async def mark_document_extracted(
        self, document_id: str, organization_id: int | None = None
    ) -> None:
        """兼容旧接口：DB 既是真源，幂等由 mention 行本身表达，不再写标记。"""
        _require_org(organization_id, "mark_document_extracted")

    async def clear(self, organization_id: int | None = None, session_factory: Any = None) -> None:
        """清空组织图谱（downgrade/管理入口）；只删本组织行。"""
        organization_id = _require_org(organization_id, "clear")
        factory = _new_session_factory(session_factory)
        async with factory() as session:
            await session.execute(
                delete(GraphRelation).where(GraphRelation.organization_id == organization_id)
            )
            await session.execute(
                delete(GraphEntityMention).where(
                    GraphEntityMention.organization_id == organization_id
                )
            )
            await session.execute(
                delete(GraphEntity).where(GraphEntity.organization_id == organization_id)
            )
            await session.commit()
        self._graph_for(organization_id).clear()
        await self._invalidate_read_cache(organization_id)
        from app.core.redis import redis_client

        if redis_client:
            try:
                await redis_client.delete(self._docs_key_for(organization_id))
            except Exception as e:
                logger.warning(f"GraphRAG doc markers clear failed: {e}")

    # ---- DB reads ----

    async def _load_entities(
        self, session: AsyncSession, organization_id: int
    ) -> list[dict[str, Any]]:
        rows = (
            await session.execute(
                select(GraphEntity).where(GraphEntity.organization_id == organization_id)
            )
        ).scalars()
        return [
            {
                "id": row.id,
                "canonical_name": row.canonical_name,
                "normalized_name": row.normalized_name,
                "entity_type": row.entity_type,
                "aliases": row.aliases if isinstance(row.aliases, list) else [],
            }
            for row in rows
        ]

    async def _load_relations(
        self,
        session: AsyncSession,
        organization_id: int,
        limit: int = 5000,
        blocked_document_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """只加载证据 mention 对当前 viewer 可见的关系边（图结构同样受 ACL 约束）。"""
        blocked = [str(doc_id) for doc_id in (blocked_document_ids or []) if doc_id]
        stmt = (
            select(GraphRelation)
            .join(
                GraphEntityMention,
                GraphEntityMention.id == GraphRelation.evidence_mention_id,
            )
            .join(Document, Document.id == GraphEntityMention.document_id)
            .join(DocumentChunk, DocumentChunk.id == GraphEntityMention.chunk_id)
            .outerjoin(
                DocumentChunkOverride,
                DocumentChunkOverride.document_chunk_id == DocumentChunk.id,
            )
            .where(
                GraphRelation.organization_id == organization_id,
                Document.organization_id == organization_id,
                Document.is_enabled.is_(True),
                Document.status == DocumentStatus.INDEXED,
                chunk_enabled_condition(),
            )
            .order_by(GraphRelation.weight.desc(), GraphRelation.id.asc())
            .limit(max(1, int(limit)))
        )
        if blocked:
            stmt = stmt.where(Document.id.notin_(blocked))
        rows = (await session.execute(stmt)).scalars()
        return [
            {
                "source_entity_id": row.source_entity_id,
                "target_entity_id": row.target_entity_id,
                "relation_type": row.relation_type,
                "weight": row.weight,
            }
            for row in rows
        ]

    async def _visible_entity_ids(
        self,
        session: AsyncSession,
        organization_id: int,
        blocked_document_ids: list[str] | None = None,
    ) -> set[int]:
        """当前 viewer 至少有一条可见 mention 的实体集合（ACL 在展示/链接前应用）。"""
        from app.rag.graph_visibility import visible_entity_ids

        return await visible_entity_ids(session, organization_id, blocked_document_ids)

    async def get_analytics(
        self, organization_id: int | None = None, session_factory: Any = None
    ) -> dict[str, Any]:
        organization_id = _require_org(organization_id, "get_analytics")
        factory = _new_session_factory(session_factory)
        async with factory() as session:
            # 统计只计入“仍然可见”的图数据：文档存在、INDEXED、启用、chunk 未禁用。
            # 删除/重建后遗留的孤儿 mention/关系不再虚增计数。
            mention_conditions = (
                GraphEntityMention.organization_id == organization_id,
                Document.organization_id == organization_id,
                Document.is_enabled.is_(True),
                Document.status == DocumentStatus.INDEXED,
                chunk_enabled_condition(),
            )
            mention_join = (
                select(GraphEntityMention.id, GraphEntityMention.entity_id)
                .join(Document, Document.id == GraphEntityMention.document_id)
                .join(DocumentChunk, DocumentChunk.id == GraphEntityMention.chunk_id)
                .outerjoin(
                    DocumentChunkOverride,
                    DocumentChunkOverride.document_chunk_id == DocumentChunk.id,
                )
                .where(*mention_conditions)
            )
            live_mentions = mention_join.subquery()
            entities = (
                await session.execute(select(func.count(func.distinct(live_mentions.c.entity_id))))
            ).scalar_one()
            mentions = (await session.execute(select(func.count(live_mentions.c.id)))).scalar_one()
            relations = (
                await session.execute(
                    select(func.count(GraphRelation.id))
                    .join(
                        GraphEntityMention,
                        GraphEntityMention.id == GraphRelation.evidence_mention_id,
                    )
                    .join(Document, Document.id == GraphEntityMention.document_id)
                    .join(DocumentChunk, DocumentChunk.id == GraphEntityMention.chunk_id)
                    .outerjoin(
                        DocumentChunkOverride,
                        DocumentChunkOverride.document_chunk_id == DocumentChunk.id,
                    )
                    .where(GraphRelation.organization_id == organization_id, *mention_conditions)
                )
            ).scalar_one()
            type_rows = (
                await session.execute(
                    select(GraphEntity.entity_type, func.count(func.distinct(GraphEntity.id)))
                    .join(
                        GraphEntityMention,
                        GraphEntityMention.entity_id == GraphEntity.id,
                    )
                    .join(Document, Document.id == GraphEntityMention.document_id)
                    .join(DocumentChunk, DocumentChunk.id == GraphEntityMention.chunk_id)
                    .outerjoin(
                        DocumentChunkOverride,
                        DocumentChunkOverride.document_chunk_id == DocumentChunk.id,
                    )
                    .where(GraphEntity.organization_id == organization_id, *mention_conditions)
                    .group_by(GraphEntity.entity_type)
                )
            ).all()
            last_build_at = (
                await session.execute(
                    select(func.max(GraphEntityMention.created_at))
                    .join(Document, Document.id == GraphEntityMention.document_id)
                    .join(DocumentChunk, DocumentChunk.id == GraphEntityMention.chunk_id)
                    .outerjoin(
                        DocumentChunkOverride,
                        DocumentChunkOverride.document_chunk_id == DocumentChunk.id,
                    )
                    .where(*mention_conditions)
                )
            ).scalar_one()
        return {
            "total_entities": int(entities),
            "total_relations": int(relations),
            "total_mentions": int(mentions),
            "last_build_at": last_build_at,
            "type_distribution": {str(row[0]): int(row[1]) for row in type_rows},
            "entity_types": self.entity_types,
        }

    async def get_graph_snapshot(
        self,
        organization_id: int | None = None,
        *,
        query: str | None = None,
        max_nodes: int = 50,
        max_hops: int | None = None,
        blocked_document_ids: list[str] | None = None,
        session_factory: Any = None,
    ) -> dict[str, Any]:
        """图谱可视化数据（DB 真源；ACL 过滤在节点/边/计数前应用）。"""
        organization_id = _require_org(organization_id, "get_graph_snapshot")
        blocked = [str(doc_id) for doc_id in (blocked_document_ids or []) if doc_id]
        factory = _new_session_factory(session_factory)
        async with factory() as session:
            visible_ids = await self._visible_entity_ids(session, organization_id, blocked)
            entities = [
                entity
                for entity in await self._load_entities(session, organization_id)
                if int(entity["id"]) in visible_ids
            ]
            counts_stmt = (
                select(
                    GraphEntityMention.entity_id,
                    func.count(GraphEntityMention.id),
                )
                .join(Document, Document.id == GraphEntityMention.document_id)
                .join(DocumentChunk, DocumentChunk.id == GraphEntityMention.chunk_id)
                .outerjoin(
                    DocumentChunkOverride,
                    DocumentChunkOverride.document_chunk_id == DocumentChunk.id,
                )
                .where(
                    GraphEntityMention.organization_id == organization_id,
                    Document.organization_id == organization_id,
                    Document.is_enabled.is_(True),
                    Document.status == DocumentStatus.INDEXED,
                    chunk_enabled_condition(),
                )
                .group_by(GraphEntityMention.entity_id)
            )
            if blocked:
                counts_stmt = counts_stmt.where(Document.id.notin_(blocked))
            counts_rows = (await session.execute(counts_stmt)).all()
            counts = {int(row[0]): int(row[1]) for row in counts_rows}
            entity_by_id = {int(entity["id"]): entity for entity in entities}

            selected_ids: set[int]
            if query:
                seeds = link_entities(
                    query,
                    entities,
                    max_seeds=max(1, min(20, max_nodes)),
                )
                seed_ids = [seed["entity_id"] for seed in seeds]
                relations = await self._load_relations(
                    session, organization_id, blocked_document_ids=blocked
                )
                paths = bfs_paths(
                    seed_ids,
                    build_adjacency(relations),
                    max_hops=max_hops or settings.GRAPH_RAG_MAX_HOPS,
                    max_neighbors_per_entity=settings.GRAPH_RAG_MAX_NEIGHBORS,
                )
                selected_ids = set(list(paths)[:max_nodes])
            else:
                ordered = sorted(
                    entities,
                    key=lambda entity: (-counts.get(int(entity["id"]), 0), int(entity["id"])),
                )
                selected_ids = {int(entity["id"]) for entity in ordered[:max_nodes]}

            selected = [
                entity_by_id[entity_id]
                for entity_id in sorted(selected_ids)
                if entity_id in entity_by_id
            ]
            id_to_name = {int(entity["id"]): str(entity["canonical_name"]) for entity in selected}
            nodes = [
                {
                    "id": str(entity["canonical_name"]),
                    "type": entity["entity_type"],
                    "description": "",
                    "occurrences": counts.get(int(entity["id"]), 0),
                }
                for entity in selected
            ]
            edges = []
            if selected_ids:
                # 只展示证据 mention 对当前 viewer 可见的边（图结构同样受 ACL 约束）。
                relation_stmt = (
                    select(GraphRelation)
                    .join(
                        GraphEntityMention,
                        GraphEntityMention.id == GraphRelation.evidence_mention_id,
                    )
                    .join(Document, Document.id == GraphEntityMention.document_id)
                    .join(DocumentChunk, DocumentChunk.id == GraphEntityMention.chunk_id)
                    .outerjoin(
                        DocumentChunkOverride,
                        DocumentChunkOverride.document_chunk_id == DocumentChunk.id,
                    )
                    .where(
                        GraphRelation.organization_id == organization_id,
                        GraphRelation.source_entity_id.in_(selected_ids),
                        GraphRelation.target_entity_id.in_(selected_ids),
                        Document.organization_id == organization_id,
                        Document.is_enabled.is_(True),
                        Document.status == DocumentStatus.INDEXED,
                        chunk_enabled_condition(),
                    )
                )
                if blocked:
                    relation_stmt = relation_stmt.where(Document.id.notin_(blocked))
                relation_rows = (await session.execute(relation_stmt)).scalars()
                for relation in relation_rows:
                    source_name = id_to_name.get(relation.source_entity_id)
                    target_name = id_to_name.get(relation.target_entity_id)
                    if source_name and target_name:
                        edges.append(
                            {
                                "source": source_name,
                                "target": target_name,
                                "relation": relation.relation_type,
                            }
                        )
            analytics = await self.get_analytics(organization_id, session_factory=session_factory)
            return {"nodes": nodes[:max_nodes], "edges": edges, "analytics": analytics}

    async def explain_retrieval_path(
        self,
        query: str,
        organization_id: int | None = None,
        *,
        blocked_document_ids: list[str] | None = None,
        max_hops: int | None = None,
        max_evidence: int = 20,
        session_factory: Any = None,
    ) -> dict[str, Any]:
        """只读解释：查询实体 → 链接 seeds → BFS → 证据 chunk（ACL 已过滤）。

        该解释路径不进入上下文，也不受 ``GRAPH_RAG_ENABLED`` 开关影响；
        但所有文档访问仍走 viewer ACL（blocked ids）与组织隔离。
        """
        organization_id = _require_org(organization_id, "explain_retrieval_path")
        factory = _new_session_factory(session_factory)
        blocked = [str(doc_id) for doc_id in (blocked_document_ids or []) if doc_id]
        async with factory() as session:
            visible_ids = await self._visible_entity_ids(session, organization_id, blocked)
            entities = [
                entity
                for entity in await self._load_entities(session, organization_id)
                if int(entity["id"]) in visible_ids
            ]
            seeds = link_entities(
                query,
                entities,
                max_seeds=settings.GRAPH_RAG_MAX_SEEDS,
            )
            entity_by_id = {int(entity["id"]): entity for entity in entities}
            relations = await self._load_relations(
                session, organization_id, blocked_document_ids=blocked
            )
            paths = bfs_paths(
                [seed["entity_id"] for seed in seeds],
                build_adjacency(relations),
                max_hops=max_hops or settings.GRAPH_RAG_MAX_HOPS,
                max_neighbors_per_entity=settings.GRAPH_RAG_MAX_NEIGHBORS,
            )
            paths = {
                entity_id: path for entity_id, path in paths.items() if entity_id in visible_ids
            }
            entity_ids = list(paths)
            evidence: list[dict[str, Any]] = []
            if entity_ids:
                stmt = (
                    select(GraphEntityMention, DocumentChunk, Document, DocumentChunkOverride)
                    .join(
                        DocumentChunk,
                        (DocumentChunk.id == GraphEntityMention.chunk_id)
                        & (DocumentChunk.document_id == GraphEntityMention.document_id),
                    )
                    .join(Document, Document.id == GraphEntityMention.document_id)
                    .outerjoin(
                        DocumentChunkOverride,
                        DocumentChunkOverride.document_chunk_id == DocumentChunk.id,
                    )
                    .where(
                        GraphEntityMention.organization_id == organization_id,
                        GraphEntityMention.entity_id.in_(entity_ids),
                        GraphEntityMention.confidence >= float(settings.GRAPH_RAG_MIN_CONFIDENCE),
                        Document.organization_id == organization_id,
                        Document.is_enabled.is_(True),
                        Document.status == DocumentStatus.INDEXED,
                        chunk_enabled_condition(),
                    )
                )
                if blocked:
                    stmt = stmt.where(Document.id.notin_(blocked))
                rows = (
                    await session.execute(
                        stmt.order_by(GraphEntityMention.confidence.desc()).limit(
                            max(1, int(max_evidence))
                        )
                    )
                ).all()
                for mention, chunk, document, override in rows:
                    path = paths.get(mention.entity_id) or {}
                    path_names = [
                        entity_by_id[path_id]["canonical_name"]
                        for path_id in path.get("path_ids", [])
                        if path_id in entity_by_id
                    ]
                    retrieval_text, retrieval_provenance = effective_chunk_text(chunk, override)
                    evidence.append(
                        {
                            "entity": entity_by_id.get(mention.entity_id, {}).get(
                                "canonical_name", ""
                            ),
                            "chunk_id": mention.chunk_id,
                            "document_id": mention.document_id,
                            "filename": document.filename,
                            "chunk_index": chunk.chunk_index,
                            "quote": mention.quote,
                            # 面板展示的检索正文与检索臂同口径（人工文本生效时用
                            # override_text），并显式标注来源。
                            "retrieval_text": retrieval_text,
                            "retrieval_text_provenance": retrieval_provenance,
                            "confidence": round(float(mention.confidence), 4),
                            "hops": path.get("hops", 0),
                            "path": path_names,
                            "relations": path.get("relations", []),
                        }
                    )
            seed_payload = []
            for seed in seeds:
                seed_payload.append(
                    {
                        **seed,
                        "mentions": sum(1 for item in evidence if item["entity"] == seed["name"]),
                    }
                )
            return {
                "enabled": bool(settings.GRAPH_RAG_ENABLED),
                "query_entities": [seed["name"] for seed in seeds] or query_entity_spans(query),
                "seeds": seed_payload,
                "max_hops": int(max_hops or settings.GRAPH_RAG_MAX_HOPS),
                "visited_entities": len(paths),
                "evidence": evidence,
                "truncated": len(evidence) >= max_evidence,
            }

    async def search_graph(
        self,
        query: str,
        organization_id: int | None = None,
        max_hops: int = 2,
        llm_client: Any = None,
        session_factory: Any = None,
    ) -> list[dict[str, Any]]:
        """兼容旧读接口：链接 + BFS 返回实体节点（无 chunk 证据，不用于上下文）。"""
        organization_id = _require_org(organization_id, "search_graph")
        factory = _new_session_factory(session_factory)
        async with factory() as session:
            visible_ids = await self._visible_entity_ids(session, organization_id)
            entities = [
                entity
                for entity in await self._load_entities(session, organization_id)
                if int(entity["id"]) in visible_ids
            ]
            seeds = link_entities(query, entities, max_seeds=5)
            if not seeds:
                return []
            relations = await self._load_relations(session, organization_id)
            paths = bfs_paths(
                [seed["entity_id"] for seed in seeds],
                build_adjacency(relations),
                max_hops=max_hops,
                max_neighbors_per_entity=settings.GRAPH_RAG_MAX_NEIGHBORS,
            )
            counts_rows = (
                await session.execute(
                    select(
                        GraphEntityMention.entity_id,
                        func.count(GraphEntityMention.id),
                    )
                    .where(GraphEntityMention.organization_id == organization_id)
                    .group_by(GraphEntityMention.entity_id)
                )
            ).all()
            counts = {int(row[0]): int(row[1]) for row in counts_rows}
            name_by_id = {int(entity["id"]): entity["canonical_name"] for entity in entities}
            results = []
            for entity_id, path in paths.items():
                if entity_id not in name_by_id:
                    continue
                results.append(
                    {
                        "entity": name_by_id[entity_id],
                        "type": next(
                            (
                                entity["entity_type"]
                                for entity in entities
                                if int(entity["id"]) == entity_id
                            ),
                            "UNKNOWN",
                        ),
                        "description": "",
                        "occurrences": counts.get(entity_id, 0),
                        "hops": path["hops"],
                        "relationships": [
                            {
                                "target": name_by_id.get(path["path_ids"][index + 1], ""),
                                "relation": path["relations"][index],
                            }
                            for index in range(len(path["relations"]))
                        ][:10],
                    }
                )
            return results

    def get_subgraph_context(
        self, entities: list[str], organization_id: int | None = None, max_hops: int = 1
    ) -> str:
        """旧内存接口（读缓存态）保留；检索链不消费它。"""
        organization_id = _require_org(organization_id, "get_subgraph_context")
        context_parts = []
        graph = self._graph_for(organization_id)
        for ent in entities:
            entity_key = hashlib.md5(ent.lower().encode(), usedforsecurity=False).hexdigest()[:16]
            if entity_key not in graph:
                continue
            node = graph[entity_key]
            rels = [
                str(rel.get("relation", "RELATED")) for rel in node.get("relationships", [])[:5]
            ]
            context_parts.append(
                f"实体：{node.get('entity_name', ent)}\n类型：{node.get('entity_type', 'UNKNOWN')}"
                f"\n关系：{', '.join(rels) if rels else '无直接关系'}"
            )
        return "\n---\n".join(context_parts[:10])


graph_rag_service = GraphRAGService()
