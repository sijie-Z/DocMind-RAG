"""批次五十四：实体规范化 / 别名链接 / 类型隔离 / 有界 BFS。"""

from __future__ import annotations

from app.rag.graph_linking import (
    bfs_paths,
    build_adjacency,
    link_entities,
    normalize_entity_name,
)


def _entity(entity_id: int, name: str, entity_type: str, aliases=None):
    return {
        "id": entity_id,
        "canonical_name": name,
        "normalized_name": normalize_entity_name(name),
        "entity_type": entity_type,
        "aliases": aliases or [],
    }


def test_normalize_is_nfkc_casefold_and_strips_separators():
    assert normalize_entity_name("  星河 科技（公司） ") == "星河科技公司"
    assert normalize_entity_name("ＡＣＭＥ， Inc.") == "acmeinc"
    assert normalize_entity_name("") == ""
    assert normalize_entity_name(None) == ""


def test_link_matches_aliases_and_bounds_seed_count():
    entities = [
        _entity(1, "星河科技公司", "ORGANIZATION", ["星河科技"]),
        _entity(2, "华光研究院", "ORGANIZATION"),
        _entity(3, "无关实体", "CONCEPT"),
    ]
    seeds = link_entities("星河科技的蓝湖项目由谁负责？", entities, max_seeds=5)
    assert [seed["entity_id"] for seed in seeds] == [1]
    assert seeds[0]["name"] == "星河科技公司"

    seeds = link_entities("星河科技与华光研究院合作", entities, max_seeds=1)
    assert len(seeds) == 1, "max_seeds 必须有界"
    assert seeds[0]["entity_id"] == 2, "更长的匹配优先（华光研究院 5 字 > 别名 星河科技 4 字）"


def test_same_name_different_type_are_not_merged():
    entities = [
        _entity(10, "星河", "ORGANIZATION"),
        _entity(11, "星河", "PRODUCT"),
        _entity(12, "星河", "LOCATION"),
    ]
    seeds = link_entities("星河的最新安排", entities, max_seeds=10)
    assert {seed["entity_id"] for seed in seeds} == {10, 11, 12}
    assert {seed["type"] for seed in seeds} == {"ORGANIZATION", "PRODUCT", "LOCATION"}


def test_bfs_respects_hop_limit_and_prevents_cycles():
    adjacency = build_adjacency(
        [
            {"source_entity_id": 1, "target_entity_id": 2, "relation_type": "R", "weight": 0.9},
            {"source_entity_id": 2, "target_entity_id": 3, "relation_type": "R", "weight": 0.8},
            {"source_entity_id": 3, "target_entity_id": 4, "relation_type": "R", "weight": 0.7},
            # 环：4 -> 1 不得导致无限扩散（邻接表按无向展开）。
            {"source_entity_id": 4, "target_entity_id": 1, "relation_type": "R", "weight": 0.6},
        ]
    )
    one_hop = bfs_paths([1], adjacency, max_hops=1, max_neighbors_per_entity=10)
    assert set(one_hop) == {1, 2, 4}
    assert one_hop[2]["hops"] == 1

    two_hop = bfs_paths([1], adjacency, max_hops=2, max_neighbors_per_entity=10)
    assert set(two_hop) == {1, 2, 3, 4}
    assert two_hop[3]["hops"] == 2
    assert len(two_hop[3]["path_ids"]) == 3
    # 环回 1 已被 visited 阻止，不会被改写为更长跳数。
    assert two_hop[1]["hops"] == 0


def test_bfs_neighbor_cap_and_hop_cap_are_hard_bounds():
    relations = [
        {
            "source_entity_id": 1,
            "target_entity_id": target,
            "relation_type": "R",
            "weight": 1.0 - target * 0.01,
        }
        for target in range(2, 12)
    ]
    adjacency = build_adjacency(relations)
    paths = bfs_paths([1], adjacency, max_hops=2, max_neighbors_per_entity=3)
    assert len(paths) == 4, "每实体邻居上限 3 必须硬生效"
    assert all(path["hops"] <= 2 for path in paths.values())
    # max_hops 超过 2 时按 1–2 跳口径钳制。
    paths = bfs_paths([1], adjacency, max_hops=9, max_neighbors_per_entity=100)
    assert all(path["hops"] <= 2 for path in paths.values())
