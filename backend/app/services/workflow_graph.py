"""工作流图校验与静态分析（批次七十一）。

从「线性节点链」升级为可并行、可复用、可暂停恢复的工作流后，执行器不能
再把所有多出边都当条件分支（旧行为：多于一条出边一律按 label 选一条）。
本模块是图语义的唯一静态判定点：

- 恰好一个入口（入度 0 的起始节点；兼容旧图里 input 之外的起始节点）；
- 至少一个终点（出度 0），执行模式下所有节点必须从入口可达；
- 环只允许经过 ``loop`` 节点，且 loop 节点必须有环外出口；
- 条件/路由/循环节点的多出边是分支边（至多一条 default）；
- 普通节点多出边 = 并行 fan-out（合法）；
- 显式边类型 ``edgeType``（normal/condition/parallel/error）；缺省按源节点推导。

保存/发布走 ``preflight_workflow_graph``（只做结构性检查：空画布/编辑中的
孤立节点是合法草稿）；执行与 ``/validate`` 走 ``validate_workflow_graph``
（严格：入口/终点/可达/环/深度全部拒绝）。这样存量编辑器"先放节点后连线"
的草稿保存不被破坏，而真正运行的工作流必须语义完整。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.core.config import settings
from app.schemas.workflow import WORKFLOW_EDGE_TYPES, WorkflowConfig, WorkflowEdge

#: 条件类源节点：多出边按 label/default 选择一条，而不是并行。
CONDITION_SOURCE_TYPES = frozenset({"condition", "router", "loop"})
#: 纯编排节点（无外部副作用）；与 workflow_engine 的 allowlist 口径保持一致。
PURE_ORCHESTRATION_NODE_TYPES = frozenset(
    {"input", "output", "condition", "transform", "router", "loop", "approval", "subworkflow"}
)


class WorkflowGraphValidationError(ValueError):
    """图校验失败：携带全部问题，便于 UI 一次展示。"""

    def __init__(self, issues: list[str]):
        self.issues = list(issues)
        super().__init__("；".join(self.issues) if self.issues else "工作流图不合法")


@dataclass(frozen=True)
class GraphAnalysis:
    """校验通过的图静态视图（引擎调度直接复用，避免二次推断）。"""

    nodes: dict[str, Any]
    incoming: dict[str, list[WorkflowEdge]]
    outgoing: dict[str, list[WorkflowEdge]]
    edge_types: dict[str, str]
    entry_id: str | None
    end_ids: tuple[str, ...]
    depth: int
    cycles: tuple[tuple[str, ...], ...]


def _setting(name: str, default: int) -> int:
    value = getattr(settings, name, default)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def effective_edge_type(edge: WorkflowEdge, source_type: str | None) -> str:
    """显式 edgeType 优先；否则按源节点推导（condition/router/loop => condition）。"""
    raw = getattr(edge, "edgeType", None)
    if isinstance(raw, str) and raw.strip():
        return raw.strip().lower()
    if source_type in CONDITION_SOURCE_TYPES:
        return "condition"
    return "normal"


def _edge_label(edge: WorkflowEdge) -> str | None:
    label = edge.label
    return label.strip().lower() if isinstance(label, str) and label.strip() else None


def _strongly_connected_components(
    node_ids: list[str], outgoing: dict[str, list[WorkflowEdge]]
) -> list[list[str]]:
    """Tarjan SCC（递归实现；节点数受 WORKFLOW_MAX_NODES 限制）。"""
    index: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    components: list[list[str]] = []
    counter = 0

    def visit(node_id: str) -> None:
        nonlocal counter
        index[node_id] = lowlink[node_id] = counter
        counter += 1
        stack.append(node_id)
        on_stack.add(node_id)
        for edge in outgoing.get(node_id, []):
            target = edge.target
            if target not in index:
                visit(target)
                lowlink[node_id] = min(lowlink[node_id], lowlink[target])
            elif target in on_stack:
                lowlink[node_id] = min(lowlink[node_id], index[target])
        if lowlink[node_id] == index[node_id]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.append(member)
                if member == node_id:
                    break
            components.append(component)

    for node_id in node_ids:
        if node_id not in index:
            visit(node_id)
    return components


def _condensation_depth(
    components: list[list[str]], outgoing: dict[str, list[WorkflowEdge]]
) -> int:
    """缩点 DAG 上的最长节点链（每进入一个 SCC 计该 SCC 的节点数）。"""
    component_of: dict[str, int] = {}
    sizes: list[int] = []
    for position, component in enumerate(components):
        sizes.append(len(component))
        for node_id in component:
            component_of[node_id] = position
    dag: dict[int, set[int]] = {position: set() for position in range(len(components))}
    indegree: dict[int, int] = {position: 0 for position in range(len(components))}
    for node_id, edges in outgoing.items():
        source_component = component_of[node_id]
        for edge in edges:
            target_component = component_of.get(edge.target)
            if target_component is None or target_component == source_component:
                continue
            if target_component not in dag[source_component]:
                dag[source_component].add(target_component)
                indegree[target_component] += 1
    queue = [position for position, degree in indegree.items() if degree == 0]
    depth: dict[int, int] = {position: sizes[position] for position in queue}
    while queue:
        current = queue.pop(0)
        for target in sorted(dag[current]):
            depth[target] = max(depth.get(target, sizes[target]), depth[current] + sizes[target])
            indegree[target] -= 1
            if indegree[target] == 0:
                queue.append(target)
    return max(depth.values(), default=0)


def analyze_workflow_graph(
    config: WorkflowConfig,
    *,
    strict: bool = True,
) -> GraphAnalysis:
    """校验并返回图静态视图。

    ``strict=True``（执行/显式校验）：入口/终点/可达性/深度全部强制；
    ``strict=False``（保存/发布 preflight）：只拒绝会破坏结构一致性的问题
    （重复 ID、悬空边、非法边类型、非法环、超限节点数），允许编辑器中间态。
    任何情况下空配置都不是可执行工作流，但 preflight 允许空画布草稿。
    """
    issues: list[str] = []
    nodes = list(config.nodes)
    edges = list(config.edges)

    node_count = len(nodes)
    max_nodes = _setting("WORKFLOW_MAX_NODES", 200)
    if node_count > max_nodes:
        issues.append(f"节点数 {node_count} 超过上限 {max_nodes}")

    node_by_id: dict[str, Any] = {}
    for node in nodes:
        node_id = str(node.id)
        if node_id in node_by_id:
            issues.append(f"节点 ID 重复: {node_id}")
            continue
        if not node_id.strip():
            issues.append("存在空节点 ID")
            continue
        node_by_id[node_id] = node
    if not node_by_id and strict:
        issues.append("工作流至少需要一个节点")

    incoming: dict[str, list[WorkflowEdge]] = {node_id: [] for node_id in node_by_id}
    outgoing: dict[str, list[WorkflowEdge]] = {node_id: [] for node_id in node_by_id}
    edge_types: dict[str, str] = {}
    seen_edges: set[str] = set()

    valid_edges: list[WorkflowEdge] = []
    for edge in edges:
        edge_id = str(edge.id)
        if edge_id in seen_edges:
            issues.append(f"边 ID 重复: {edge_id}")
            continue
        seen_edges.add(edge_id)
        source = str(edge.source)
        target = str(edge.target)
        if source not in node_by_id or target not in node_by_id:
            issues.append(f"边 {edge_id} 引用了不存在的节点: {source} -> {target}")
            continue
        if source == target:
            issues.append(f"边 {edge_id} 是自环（{source}）：环只允许通过 loop 节点")
            continue
        source_type = node_by_id[source].type
        edge_type = effective_edge_type(edge, source_type)
        if edge_type not in WORKFLOW_EDGE_TYPES:
            issues.append(f"边 {edge_id} 类型非法: {edge_type}")
            continue
        if edge_type == "condition" and source_type not in CONDITION_SOURCE_TYPES:
            issues.append(
                f"边 {edge_id} 声明为 condition，但源节点 {source} 不是条件/路由/循环节点"
            )
            continue
        edge_types[edge_id] = edge_type
        valid_edges.append(edge)
        incoming[target].append(edge)
        outgoing[source].append(edge)

    # 条件类源节点：多出边必须全部是 condition 边；至多一条 default；标签不重复。
    for node_id, node in node_by_id.items():
        outs = outgoing[node_id]
        if node.type in CONDITION_SOURCE_TYPES:
            if not outs and strict:
                issues.append(f"条件/路由/循环节点 {node_id} 没有出边")
            defaults = [edge for edge in outs if _edge_label(edge) == "default"]
            if len(defaults) > 1:
                issues.append(f"节点 {node_id} 存在多条 default 分支边")
            labels = [
                label for edge in outs if (label := _edge_label(edge)) not in (None, "default")
            ]
            if len(labels) != len(set(labels)):
                issues.append(f"节点 {node_id} 的分支标签重复")
            for edge in outs:
                if edge_types.get(edge.id) != "condition":
                    issues.append(
                        f"节点 {node_id} 是条件类节点，但其出边 {edge.id} 声明为 "
                        f"{edge_types.get(edge.id)}；条件节点只能使用 condition 边"
                    )
        else:
            for edge in outs:
                if edge_types.get(edge.id) == "condition":
                    issues.append(f"普通节点 {node_id} 的出边 {edge.id} 不能是 condition 边")

    entry_ids = [node_id for node_id in node_by_id if not incoming[node_id]]
    end_ids = tuple(node_id for node_id in node_by_id if not outgoing[node_id])
    if strict:
        if node_by_id and len(entry_ids) != 1:
            issues.append(
                "工作流必须恰好有一个起始节点（入度 0），实际: "
                + (", ".join(sorted(entry_ids)) or "无")
            )
        if node_by_id and not end_ids:
            issues.append("工作流至少需要一个终点（出度 0）")

    components = _strongly_connected_components(list(node_by_id), outgoing)
    cycles: list[tuple[str, ...]] = []
    component_of: dict[str, int] = {}
    for position, component in enumerate(components):
        for node_id in component:
            component_of[node_id] = position
        is_cycle = len(component) > 1
        if is_cycle:
            cycle = tuple(sorted(component))
            cycles.append(cycle)
            loop_nodes = [node_id for node_id in component if node_by_id[node_id].type == "loop"]
            if not loop_nodes:
                issues.append("存在未经 loop 节点的环: " + " -> ".join(sorted(component)))
                continue
            for loop_node in loop_nodes:
                outside = [
                    edge
                    for edge in outgoing[loop_node]
                    if component_of.get(edge.target) != component_of[loop_node]
                ]
                if not outside:
                    issues.append(f"循环节点 {loop_node} 没有环外出口，循环无法终止")
            # 环的入口必须直接连到 loop 节点：若从环内普通节点进入，该节点
            # 的入边同时来自环外与环内，join 语义会等待尚未执行的 loop 回边
            # （运行时死锁）。校验期直接拒绝这种图。
            loop_set = set(loop_nodes)
            for member in component:
                if member in loop_set:
                    continue
                for edge in incoming[member]:
                    if component_of.get(edge.source) != component_of[member]:
                        issues.append(f"环只能从 loop 节点进入：外部边 {edge.id} 指向 {member}")

    reachable: set[str] = set()
    if strict and node_by_id:
        entry_id = entry_ids[0] if len(entry_ids) == 1 else None
        if entry_id is not None:
            stack = [entry_id]
            reachable.add(entry_id)
            while stack:
                current = stack.pop()
                for edge in outgoing[current]:
                    if edge.target not in reachable:
                        reachable.add(edge.target)
                        stack.append(edge.target)
            unreachable = [node_id for node_id in node_by_id if node_id not in reachable]
            if unreachable:
                issues.append("存在从起始节点不可达的节点: " + ", ".join(sorted(unreachable)[:10]))

    depth = _condensation_depth(components, outgoing)
    max_depth = _setting("WORKFLOW_MAX_DEPTH", 100)
    if depth > max_depth:
        issues.append(f"工作流深度 {depth} 超过上限 {max_depth}")

    if issues:
        raise WorkflowGraphValidationError(issues)

    entry_id = entry_ids[0] if len(entry_ids) == 1 else None
    return GraphAnalysis(
        nodes=node_by_id,
        incoming=incoming,
        outgoing=outgoing,
        edge_types=edge_types,
        entry_id=entry_id,
        end_ids=end_ids,
        depth=depth,
        cycles=tuple(cycles),
    )


def validate_workflow_graph(config: WorkflowConfig) -> GraphAnalysis:
    """执行/显式校验：严格模式。"""
    return analyze_workflow_graph(config, strict=True)


def preflight_workflow_graph(config: WorkflowConfig) -> GraphAnalysis | None:
    """保存/发布前的结构性校验；空画布草稿直接放行（返回 None）。

    可执行性（入口/终点/可达/深度）在发布后的执行入口严格校验，并在
    ``POST /workflows/{id}/validate`` 提前暴露，避免编辑器自动保存报错。
    """
    if not config.nodes:
        return None
    return analyze_workflow_graph(config, strict=False)
