"""批次五十一：版本 diff / 快照相等 / 执行版本解析的纯逻辑测试。"""

from __future__ import annotations

from types import SimpleNamespace

from app.services.workflow_version_service import (
    MAX_DIFF_DATA_KEYS,
    MAX_DIFF_ITEMS,
    diff_flow_data,
    snapshot_matches,
)


def _node(node_id: str, *, label: str = "x", node_type: str = "transform") -> dict:
    return {
        "id": node_id,
        "type": node_type,
        "position": {"x": 0, "y": 0},
        "data": {"label": label},
    }


def _edge(edge_id: str, source: str, target: str) -> dict:
    return {"id": edge_id, "source": source, "target": target}


def test_diff_reports_node_and_edge_add_remove_modify():
    before = {
        "nodes": [_node("a"), _node("b", label="old"), _node("c")],
        "edges": [_edge("e1", "a", "b"), _edge("e2", "b", "c")],
    }
    after = {
        "nodes": [_node("a"), _node("b", label="new", node_type="llm"), _node("d")],
        "edges": [_edge("e1", "a", "b"), _edge("e3", "a", "d")],
    }

    diff = diff_flow_data(before, after)

    assert diff["summary"] == {
        "nodes_added": 1,
        "nodes_removed": 1,
        "nodes_modified": 1,
        "edges_added": 1,
        "edges_removed": 1,
        "edges_modified": 0,
    }
    assert diff["nodes"]["added"][0] == {"id": "d", "type": "transform"}
    assert diff["nodes"]["removed"][0]["id"] == "c"
    modified = diff["nodes"]["modified"][0]
    assert modified["id"] == "b"
    assert "type" in modified["fields"] and "data" in modified["fields"]
    assert modified["data_keys"] == ["label"], "只返回变更字段名，不回传原文"
    assert "old" not in str(diff) and "new" not in str(diff)
    assert diff["edges"]["modified"] == []
    assert diff["truncated"] is False


def test_diff_is_bounded_and_flags_truncation():
    before = {"nodes": [], "edges": []}
    after = {
        "nodes": [_node(f"n{index}") for index in range(MAX_DIFF_ITEMS + 25)],
        "edges": [
            _edge(f"e{index}", f"n{index}", f"n{index + 1}") for index in range(MAX_DIFF_ITEMS + 5)
        ],
    }

    diff = diff_flow_data(before, after)

    assert diff["summary"]["nodes_added"] == MAX_DIFF_ITEMS + 25
    assert diff["summary"]["edges_added"] == MAX_DIFF_ITEMS + 5
    assert len(diff["nodes"]["added"]) == MAX_DIFF_ITEMS
    assert len(diff["edges"]["added"]) == MAX_DIFF_ITEMS
    assert diff["truncated"] is True


def test_diff_data_keys_bounded():
    before = {"nodes": [_node("a")], "edges": []}
    after_node = _node("a")
    after_node["data"] = {f"key{index}": index for index in range(MAX_DIFF_DATA_KEYS + 10)}
    after = {"nodes": [after_node], "edges": []}

    diff = diff_flow_data(before, after)

    modified = diff["nodes"]["modified"][0]
    assert len(modified["data_keys"]) == MAX_DIFF_DATA_KEYS
    assert diff["truncated"] is True


def test_diff_handles_missing_or_malformed_flow_data():
    empty = diff_flow_data(None, {"nodes": "not-a-list", "edges": None})
    assert empty["summary"]["nodes_added"] == 0
    assert empty["truncated"] is False

    same = diff_flow_data({"nodes": [], "edges": []}, {"nodes": [], "edges": []})
    assert same["summary"] == {
        "nodes_added": 0,
        "nodes_removed": 0,
        "nodes_modified": 0,
        "edges_added": 0,
        "edges_removed": 0,
        "edges_modified": 0,
    }


def test_snapshot_matches_is_canonical_and_handles_missing_current():
    version = SimpleNamespace(
        name="wf",
        description=None,
        flow_data={"nodes": [{"id": "a", "data": {"x": 1, "y": 2}}], "edges": []},
    )
    assert snapshot_matches(
        version,
        name="wf",
        description=None,
        flow_data={"nodes": [{"id": "a", "data": {"y": 2, "x": 1}}], "edges": []},
    ), "键序不同不应视为内容变化"
    assert not snapshot_matches(
        version,
        name="wf2",
        description=None,
        flow_data=version.flow_data,
    )
    assert not snapshot_matches(None, name="wf", description=None, flow_data={})
