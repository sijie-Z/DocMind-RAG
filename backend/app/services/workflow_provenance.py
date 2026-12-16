"""工作流执行 provenance 保留键与输入清洗（批次八十六 V4-H1）。

触发器/子流程执行归属标记只允许服务端写入：
- 任何客户端可控的工作流输入（手工执行 body、子流程 inputMapping、webhook
  映射）在进入执行记录/子流程前都必须剥离 ``_workflow_trigger*`` 保留键；
- 子执行不信任自身 input_data 里的标记，而是经服务端拥有的
  ``parent_execution_id`` 链回溯父执行（运行关联优先，根执行标记兜底）。
"""

from __future__ import annotations

from typing import Any

RESERVED_INPUT_PREFIX = "_workflow_trigger"
TRIGGER_CREATOR_MARKER = "_workflow_trigger_creator"
TRIGGER_ID_MARKER = "_workflow_trigger_id"
TRIGGER_TEST_MARKER = "_workflow_trigger_test"


def is_reserved_input_key(key: Any) -> bool:
    return isinstance(key, str) and key.startswith(RESERVED_INPUT_PREFIX)


def strip_reserved_input_keys(value: Any) -> Any:
    """返回去除 ``_workflow_trigger*`` 顶层键的浅拷贝（非 dict 原样返回）。"""
    if not isinstance(value, dict):
        return value
    return {key: item for key, item in value.items() if not is_reserved_input_key(key)}
