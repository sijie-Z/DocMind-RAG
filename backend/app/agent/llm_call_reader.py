"""LLM 调用 JSONL 的纯只读解析（issue #510 MVP）。

复用 :func:`app.agent.llm_call_log.resolve_log_path` 的落点/配置语义，按
``task_id`` / ``request_id`` / 时间范围过滤调用记录。设计约束：

- **只读**：不创建、不追加、不改写任何文件；日志不存在时返回空列表；
- **绝不返回正文**：按固定白名单投影字段，原行若夹带 prompt/completion
  正文字段（或任意额外键）一律丢弃；
- **有界 I/O**：最多读取 ``max_lines`` 个物理行（含坏行/无关行），达到上限且
  文件未读完时记录固定告警；
- **坏行跳过**：非法 JSON / 非对象行 / 单行超限 / 时间戳不可解析的行均跳过。

时间过滤用 UTC aware datetime 比较，与写入端 ``ts`` 的 ISO-8601（带
``+00:00`` 偏移）一致；无论是否带时间过滤，输出记录的时间戳都必须可解析。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.agent.llm_call_log import resolve_log_path

logger = logging.getLogger(__name__)

# 只允许这些元数据字段离开解析器（与写入端记录字段集一致）。
_ALLOWED_FIELDS = (
    "ts",
    "task_id",
    "request_id",
    "model",
    "tokens_in",
    "tokens_out",
    "latency_ms",
    "prompt_hash",
    "tool_calls",
    "error",
    # 层级 trace 扩展字段：旧行没有这些键时投影结果也不放键。
    "span_id",
    "parent_span_id",
    "span_type",
    "start_time",
    "end_time",
    # 提示词版本/实验标签：同样只在旧行实际带键时才输出。
    "prompt_id",
    "prompt_version",
    "prompt_label",
    "experiment_id",
    # 批次五十九：failover 归因（只在切换时写出）。
    "llm_provider",
    "llm_failover",
    # Phase 1A：KV Prefix Cache 命中计数（只在 >0 时写出）。
    "cached_prompt_tokens",
)

DEFAULT_MAX_LINES = 10_000
# 单行上限：阻止单行超大 JSON 吃掉无界内存（评审 IMPORTANT #1）。
MAX_LINE_BYTES = 1_048_576
# 只读留存筛选返回的标识字段：现有 JSONL schema 没有物理行号/唯一记录 id，
# 因此用时间戳 + 关联 id 标识应清理的记录，供未来运维流程自行定位。
_RETENTION_ID_FIELDS = ("ts", "task_id", "request_id", "span_id")


def _discard_rest_of_line(stream: Any) -> None:
    """放弃当前超限行的剩余字节；分块读取，精确停在换行之后。"""
    while True:
        chunk = stream.read(MAX_LINE_BYTES)
        if not chunk:
            return
        newline_at = chunk.find(b"\n")
        if newline_at != -1:
            # 回退到换行之后，不能吞掉下一行的开头（文本模式 read 无法精确定位）。
            stream.seek(newline_at + 1 - len(chunk), 1)
            return


def _utc_timestamp(value: object) -> datetime | None:
    """解析写入端 ISO 时间戳；naive 按 UTC，坏值返回 None（统一跳过）。"""
    if not isinstance(value, str):
        return None
    try:
        return _as_utc(datetime.fromisoformat(value))
    except ValueError:
        return None


def _as_utc(value: datetime) -> datetime:
    """naive 视为 UTC（写入端固定 UTC），aware 按真实偏移换算。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _project_record(
    raw: dict[str, Any],
    *,
    task_id: str | None,
    request_id: str | None,
    since_utc: datetime | None,
    until_utc: datetime | None,
) -> dict[str, Any] | None:
    """单行白名单投影 + 过滤；坏时间戳/不匹配返回 None。"""
    ts = _utc_timestamp(raw.get("ts"))
    if ts is None:
        return None
    if task_id is not None and raw.get("task_id") != task_id:
        return None
    if request_id is not None and raw.get("request_id") != request_id:
        return None
    if since_utc is not None and ts < since_utc:
        return None
    if until_utc is not None and ts > until_utc:
        return None
    return {key: raw[key] for key in _ALLOWED_FIELDS if key in raw}


def _tail_raw_lines(target: Path, max_lines: int, max_bytes: int) -> tuple[list[bytes], bool]:
    """从文件尾读取最近 ``max_lines`` 个物理行（字节上限 ``max_bytes``）。

    返回 (原始行, 是否因字节上限丢弃了更早的行)。用于默认单文件 JSONL：
    ``read_llm_calls`` 的 ``max_lines`` 在 head 模式下是"从头扫描行数上限"，
    全局日志增长后最近 run 永远落在扫描窗口之外；tail 模式只读文件尾，
    保证近期 run 的调用记录仍可见。
    """
    with open(target, "rb") as stream:
        stream.seek(0, 2)
        end = stream.tell()
        position = end
        data = b""
        bytes_read = 0
        while position > 0 and bytes_read < max_bytes:
            step = min(65_536, position, max_bytes - bytes_read)
            position -= step
            stream.seek(position)
            data = stream.read(step) + data
            bytes_read += step
            if data.count(b"\n") > max_lines:
                break
        truncated_from_start = position > 0
        if truncated_from_start:
            # 丢弃被截断的首个半行，避免把半个 JSON 喂给解析器。
            first_newline = data.find(b"\n")
            data = data[first_newline + 1 :] if first_newline != -1 else b""
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return lines[-max_lines:], truncated_from_start


def read_llm_calls(
    *,
    task_id: str | None = None,
    request_id: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    max_lines: int = DEFAULT_MAX_LINES,
    tail: bool = False,
    max_bytes: int = 8 * 1024 * 1024,
) -> list[dict[str, Any]]:
    """读取并过滤 LLM 调用记录。

    - 路径只来自 :func:`resolve_log_path`（配置 + ``task_id`` 分 run 语义），
      本函数不接受调用方传路径；
    - ``since`` / ``until`` 为闭区间边界，naive datetime 按 UTC 解释；
    - ``max_lines`` 是扫描的物理行上限（head 模式从头扫描；``tail=True`` 时
      只读文件尾最近 ``max_lines`` 行），必须 >= 1；``max_bytes`` 是 tail 模式
      反向读取的字节硬顶（默认 8 MiB）；
    - 默认 head 模式保持既有语义不变（旧调用方零行为变化）。

    返回的新字典只含固定白名单字段，绝不共享原始 JSON 对象，也不含正文。
    """
    if max_lines < 1:
        raise ValueError("max_lines must be >= 1")

    target: Path | None = resolve_log_path(task_id)
    if target is None:
        return []

    since_utc = _as_utc(since) if since is not None else None
    until_utc = _as_utc(until) if until is not None else None
    result: list[dict[str, Any]] = []
    try:
        if tail:
            raw_lines, truncated = _tail_raw_lines(target, max_lines, max_bytes)
            if truncated:
                logger.warning("LLM 调用日志 tail 读取达到字节上限，更早的行未扫描")
            for raw_line in raw_lines:
                if len(raw_line) > MAX_LINE_BYTES:
                    logger.warning("LLM 调用日志单行超过上限，已跳过")
                    continue
                try:
                    raw = json.loads(raw_line.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                if not isinstance(raw, dict):
                    continue
                projected = _project_record(
                    raw,
                    task_id=task_id,
                    request_id=request_id,
                    since_utc=since_utc,
                    until_utc=until_utc,
                )
                if projected is not None:
                    result.append(projected)
            return result

        # 二进制有界读取：避免单行/全文件无界内存，并精确处理超限行边界。
        with open(target, "rb") as stream:
            for line_no in range(max_lines):
                raw_line = stream.readline(MAX_LINE_BYTES + 1)
                if raw_line == b"":  # EOF
                    break
                if line_no == max_lines - 1 and stream.read(1):
                    logger.warning("LLM 调用日志达到扫描行数上限，结果可能不完整")
                    stream.seek(-1, 1)
                if len(raw_line) > MAX_LINE_BYTES:
                    logger.warning("LLM 调用日志单行超过上限，已跳过")
                    _discard_rest_of_line(stream)
                    continue
                try:
                    line = raw_line.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                if not line.strip():
                    continue
                try:
                    raw = json.loads(line)
                except ValueError:
                    continue  # 坏行跳过
                if not isinstance(raw, dict):
                    continue
                projected = _project_record(
                    raw,
                    task_id=task_id,
                    request_id=request_id,
                    since_utc=since_utc,
                    until_utc=until_utc,
                )
                if projected is not None:
                    result.append(projected)
    except FileNotFoundError:
        return []
    return result


def select_llm_calls_for_retention(
    records: Iterable[Any],
    retention_days: int | None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """只读筛选超过留存期的调用记录，**不删除任何文件/记录**。

    - ``retention_days is None`` → 不清理，返回空列表；
    - ``retention_days <= 0`` → ValueError（避免误把所有记录判为过期）；
    - 过期条件：``ts < now - retention_days``；边界（恰好等于 cutoff）
      视为未过期，保留；
    - 坏记录（非 mapping / 时间戳不可解析）跳过；``now`` 为 naive 时按 UTC；
    - 返回新字典，仅含 :data:`_RETENTION_ID_FIELDS` 中实际存在的字段，
      不含正文，也不共享输入对象。

    本函数只产出"应清理标识列表"，供未来经审批的运维流程使用；本身没有
    文件写入、``unlink`` / ``remove`` 等副作用。
    """
    if retention_days is None:
        return []
    if retention_days <= 0:
        raise ValueError("retention_days must be > 0 when configured")
    reference = _as_utc(now) if now is not None else datetime.now(UTC)
    cutoff = reference - timedelta(days=retention_days)
    expired: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, Mapping):
            continue
        ts = _utc_timestamp(record.get("ts"))
        if ts is None or ts >= cutoff:
            continue
        expired.append({key: record[key] for key in _RETENTION_ID_FIELDS if key in record})
    return expired


def build_trace_tree(records: Iterable[Any]) -> list[dict[str, Any]]:
    """按 ``span_id`` / ``parent_span_id`` 把记录组装成只读层级树。

    语义（MVP，纯函数）：

    - 不修改传入记录，也不输出正文：节点只含白名单字段，``children`` 为新增键；
    - 非 mapping 记录（None/str/int 等坏数据）直接跳过，不抛异常；
    - ``parent_span_id`` 指向不存在的 span（或为空）→ 挂到 ``root`` 列表；
    - 自环、互环不会死循环：只有**起点自身**出现在向上祖先链里才算该节点成环、
      提升为 ``root``；环外的严格后代照常挂到直接 parent；
    - 缺少 ``span_id`` 或 ``span_id`` 重复的记录按孤儿处理（独立 root）；
      ``parent_span_id`` 指向重复 id 时只认第一条节点。

    输出节点形如 ``{**projected_record, "children": [...]}``，保持输入顺序。
    """
    nodes: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, Mapping):
            continue
        projected = {key: record[key] for key in _ALLOWED_FIELDS if key in record}
        projected["children"] = []
        nodes.append(projected)

    # 第一遍：记录 index（同一 span_id 只认第一条），避免后续节点指向第二条。
    index: dict[str, int] = {}
    for position, node in enumerate(nodes):
        span_id = node.get("span_id")
        if isinstance(span_id, str) and span_id and span_id not in index:
            index[span_id] = position

    # 第二遍：按 parent 连接。向上遍历只用于区分「起点自身成环」与
    # 「祖先链上游成环」：前者提升起点为 root，后者只说明上游有环，起点的
    # 父节点仍存在，正常挂到直接 parent。visited 保证任何环都不死循环。
    roots: list[dict[str, Any]] = []
    for position, node in enumerate(nodes):
        parent_id = node.get("parent_span_id")
        own_id = node.get("span_id")
        # 缺 id 或重复 id 都是坏数据：保留为独立节点，不参与 parent 链接。
        if (
            not isinstance(parent_id, str)
            or not parent_id
            or not isinstance(own_id, str)
            or not own_id
            or index.get(own_id) != position
        ):
            roots.append(node)
            continue
        parent_pos = index.get(parent_id)
        if parent_pos is None:
            # 直接 parent 不存在 → 孤儿，挂 root。
            roots.append(node)
            continue
        visited: set[str] = set()
        cursor = parent_id
        while True:
            if cursor == own_id:
                # 向上回到起点自身：自环/互环，提升为 root。
                roots.append(node)
                break
            if cursor in visited:
                # 上游有环但起点不在环内：严格后代照常挂到直接 parent。
                nodes[parent_pos]["children"].append(node)
                break
            visited.add(cursor)
            ancestor_pos = index.get(cursor)
            if ancestor_pos is None:
                nodes[parent_pos]["children"].append(node)
                break
            ancestor_parent = nodes[ancestor_pos].get("parent_span_id")
            if not isinstance(ancestor_parent, str) or not ancestor_parent:
                nodes[parent_pos]["children"].append(node)
                break
            cursor = ancestor_parent

    return roots
