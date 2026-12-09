"""批次五十一：版本 diff / 快照相等 / 执行版本解析的纯逻辑测试。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.workflow_version_service import (
    MAX_DIFF_DATA_KEYS,
    MAX_DIFF_ITEMS,
    create_version,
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
        "config_changed": 0,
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


def test_diff_absolute_bounds_are_small():
    # 不依赖实现常量自证：绝对值上限是响应大小承诺的一部分。
    assert MAX_DIFF_ITEMS <= 100
    assert MAX_DIFF_DATA_KEYS <= 50


def test_diff_fields_bounded_for_wide_nodes_and_edges():
    before = {"nodes": [_node("a")], "edges": [_edge("e1", "a", "a")]}
    after_node = _node("a")
    after_node.update({f"extra{index}": index for index in range(MAX_DIFF_DATA_KEYS + 10)})
    after_edge = _edge("e1", "a", "a")
    after_edge.update({f"extra{index}": index for index in range(MAX_DIFF_DATA_KEYS + 10)})
    after = {"nodes": [after_node], "edges": [after_edge]}

    diff = diff_flow_data(before, after)

    assert len(diff["nodes"]["modified"][0]["fields"]) == MAX_DIFF_DATA_KEYS
    assert len(diff["edges"]["modified"][0]["fields"]) == MAX_DIFF_DATA_KEYS
    assert diff["truncated"] is True


def test_diff_modified_summary_reports_true_count_beyond_preview_limit():
    before = {"nodes": [_node(f"n{index}") for index in range(MAX_DIFF_ITEMS + 30)], "edges": []}
    after_nodes = []
    for index in range(MAX_DIFF_ITEMS + 30):
        node = _node(f"n{index}")
        node["data"]["label"] = "changed"
        after_nodes.append(node)
    after = {"nodes": after_nodes, "edges": []}

    diff = diff_flow_data(before, after)

    assert diff["summary"]["nodes_modified"] == MAX_DIFF_ITEMS + 30
    assert len(diff["nodes"]["modified"]) == MAX_DIFF_ITEMS, "预览列表仍须有界"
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
        "config_changed": 0,
    }


def test_diff_reports_runtime_config_changes_and_bounds_lists():
    before = {
        "nodes": [],
        "edges": [],
        "allowed_tools": ["tool_search"],
        "max_cost_usd": 1.0,
        "max_tokens": 1000,
    }
    after = {
        "nodes": [],
        "edges": [],
        "allowed_tools": ["tool_search", "tool_tts"],
        "max_cost_usd": 2.0,
        "max_tokens": 1000,
    }

    diff = diff_flow_data(before, after)

    changed = {item["field"]: item for item in diff["config"]["changed"]}
    assert diff["summary"]["config_changed"] == 2
    assert changed["allowed_tools"]["before"] == ["tool_search"]
    assert changed["allowed_tools"]["after"] == ["tool_search", "tool_tts"]
    assert changed["max_cost_usd"]["before"] == 1.0
    assert changed["max_cost_usd"]["after"] == 2.0
    assert "max_tokens" not in changed, "未变化的配置字段不得出现在 diff"
    assert diff["truncated"] is False

    # allowed_tools 超长时列表有界；字段仍能看出变化。
    huge_before = {**before, "allowed_tools": [f"tool_{i}" for i in range(MAX_DIFF_ITEMS + 10)]}
    huge_after = {**after, "allowed_tools": ["tool_new"]}
    bounded = diff_flow_data(huge_before, huge_after)
    entry = bounded["config"]["changed"][0]
    assert len(entry["before"]) == MAX_DIFF_ITEMS
    assert bounded["truncated"] is True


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


class _FakeResult:
    def scalar(self):
        return 0


class _FakeDB:
    """只满足 create_version 需要的 execute/add/flush。"""

    def __init__(self) -> None:
        self.added: list = []

    async def execute(self, _stmt):
        return _FakeResult()

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None


@pytest.mark.asyncio
async def test_create_version_deepcopies_flow_snapshot():
    flow = {"nodes": [_node("a")], "edges": [_edge("e1", "a", "a")]}
    workflow = SimpleNamespace(id=1, organization_id=2)

    version = await create_version(
        _FakeDB(),
        workflow,
        flow_data=flow,
        name="wf",
        description=None,
        actor_id=7,
    )
    # 调用方后续原地修改草稿不得污染不可变快照（JSON 列写入前也必须稳定）。
    flow["nodes"].append(_node("b"))
    flow["edges"].clear()

    assert len(version.flow_data["nodes"]) == 1
    assert len(version.flow_data["edges"]) == 1
    assert version.version_number == 1
    assert version.organization_id == 2
