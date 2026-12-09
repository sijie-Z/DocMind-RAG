"""Deterministic entity linking / bounded BFS primitives for the GraphRAG arm.

本模块不依赖 DB / Redis / LLM，便于用确定性单测钉住：
- 名称规范化（NFKC + casefold + 去掉空白/标点）；
- 同名不同类型不合并（链接结果保留 entity_type）；
- 查询串中的实体匹配（别名/规范名，有界）；
- 1–2 跳 BFS（访问集去重防环、每实体邻居上限、总跳数上限）。
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from typing import Any

# 规范化时保留字母/数字/CJK，去掉空白、标点与下划线。
_NON_WORD_RE = re.compile(r"[\W_]+", re.UNICODE)
# 查询串的候选实体片段（仅用于展示"查询实体"与兜底匹配，不参与打分）。
_QUERY_SPAN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.\-]{1,40}|[㐀-䶿一-鿿]{2,20}")


def normalize_entity_name(name: Any) -> str:
    """链接键：NFKC → casefold → 去空白/标点（空结果回退到去空白小写）。"""
    if not isinstance(name, str):
        return ""
    text = unicodedata.normalize("NFKC", name).casefold()
    normalized = _NON_WORD_RE.sub("", text)
    if normalized:
        return normalized
    return "".join(text.split())


def query_entity_spans(query: str, limit: int = 20) -> list[str]:
    """从查询串提取候选实体片段（确定性、有界；只用于解释面板）。"""
    if not query:
        return []
    spans: list[str] = []
    for match in _QUERY_SPAN_RE.finditer(unicodedata.normalize("NFKC", query)):
        value = match.group(0).strip()
        if value and value not in spans:
            spans.append(value)
        if len(spans) >= limit:
            break
    return spans


def link_entities(
    query: str,
    entities: list[dict[str, Any]],
    *,
    max_seeds: int = 5,
) -> list[dict[str, Any]]:
    """把查询串链接到组织图谱实体（规范名/别名包含匹配，长度优先）。

    ``entities`` 每项至少含 ``id`` / ``canonical_name`` / ``normalized_name`` /
    ``entity_type`` / ``aliases``。返回按（名称长度降序, entity id）排序的
    有界 seed 列表；同一规范化名的不同类型是**两条** seed（不合并）。
    """
    normalized_query = normalize_entity_name(query)
    if not normalized_query or not entities:
        return []

    matched: list[tuple[int, int, dict[str, Any]]] = []
    seen_ids: set[int] = set()
    for entity in entities:
        entity_id = entity.get("id")
        if entity_id is None or entity_id in seen_ids:
            continue
        names = [entity.get("canonical_name"), entity.get("normalized_name")]
        aliases = entity.get("aliases") or []
        if isinstance(aliases, list):
            names.extend(aliases)
        match_len = 0
        for name in names:
            normalized = normalize_entity_name(name)
            if len(normalized) < 2:
                continue
            if normalized in normalized_query:
                match_len = max(match_len, len(normalized))
        if not match_len:
            continue
        seen_ids.add(int(entity_id))
        matched.append((match_len, int(entity_id), entity))

    matched.sort(key=lambda row: (-row[0], row[1]))
    seeds: list[dict[str, Any]] = []
    for _length, _entity_id, entity in matched[: max(0, int(max_seeds))]:
        seeds.append(
            {
                "entity_id": int(entity["id"]),
                "name": entity.get("canonical_name") or entity.get("normalized_name") or "",
                "type": entity.get("entity_type") or "UNKNOWN",
            }
        )
    return seeds


def build_adjacency(
    relations: list[dict[str, Any]],
) -> dict[int, list[dict[str, Any]]]:
    """把关系行展开为双向邻接表（按边权降序、邻居 id 升序保证确定性）。"""
    adjacency: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for relation in relations:
        source = relation.get("source_entity_id")
        target = relation.get("target_entity_id")
        if source is None or target is None or source == target:
            continue
        relation_type = str(relation.get("relation_type") or "RELATED_TO")
        try:
            weight = float(relation.get("weight", 1.0))
        except (TypeError, ValueError):
            weight = 1.0
        adjacency[int(source)].append(
            {
                "neighbor": int(target),
                "relation": relation_type,
                "weight": weight,
                "direction": "out",
            }
        )
        adjacency[int(target)].append(
            {
                "neighbor": int(source),
                "relation": relation_type,
                "weight": weight,
                "direction": "in",
            }
        )
    for edges in adjacency.values():
        edges.sort(key=lambda edge: (-edge["weight"], edge["neighbor"]))
    return dict(adjacency)


def bfs_paths(
    seed_ids: list[int],
    adjacency: dict[int, list[dict[str, Any]]],
    *,
    max_hops: int = 2,
    max_neighbors_per_entity: int = 20,
) -> dict[int, dict[str, Any]]:
    """从 seeds 出发的有界 BFS。

    返回 ``entity_id -> {"hops", "path_ids", "relations", "score"}``；
    ``path_ids`` 含起点与终点，``relations`` 为沿途关系类型。访问集去重
    防止环上无限扩散；每实体只展开边权最高的 ``max_neighbors_per_entity``
    条；总跳数受 ``max_hops`` 限制（调用方另行约束 seed 数与总访问数）。
    """
    paths: dict[int, dict[str, Any]] = {}
    frontier: list[int] = []
    for seed_id in seed_ids:
        if seed_id in paths:
            continue
        paths[seed_id] = {
            "hops": 0,
            "path_ids": [seed_id],
            "relations": [],
            "score": 1.0,
        }
        frontier.append(seed_id)

    hops_limit = max(0, min(2, int(max_hops)))
    neighbor_limit = max(1, int(max_neighbors_per_entity))
    for hop in range(1, hops_limit + 1):
        next_frontier: list[int] = []
        for entity_id in frontier:
            edges = adjacency.get(entity_id, [])[:neighbor_limit]
            origin = paths[entity_id]
            for edge in edges:
                neighbor = edge["neighbor"]
                if neighbor in paths:
                    continue
                paths[neighbor] = {
                    "hops": hop,
                    "path_ids": [*origin["path_ids"], neighbor],
                    "relations": [*origin["relations"], edge["relation"]],
                    "score": min(float(origin["score"]), float(edge["weight"])),
                }
                next_frontier.append(neighbor)
        frontier = next_frontier
        if not frontier:
            break
    return paths
