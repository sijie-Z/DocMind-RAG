"""MCP 运行时上下文：当前 Agent 运行所属组织。

为什么用 ContextVar 而不是 AgentConfig 字段：
- AgentConfig 是被冻结的会话配置（`_CONFIG_FIELD_SPECS` 与 dataclass 字段集
  全等，且会持久化到 Redis）；组织是**运行上下文**，不是用户偏好，不能混入。
- ``ToolEntry.enabled_predicate(config) -> bool`` 只拿得到 AgentConfig；组织
  私有 MCP 工具的可见性必须绑定真实调用组织，因此由 ``PERAgentLoop`` 在构造
  时把 ``organization_id`` 写入本 ContextVar，谓词读取它（缺失 = 无组织上下文
  → 组织私有工具 fail closed 不可见）。
"""

from __future__ import annotations

from contextvars import ContextVar, Token

current_org_id: ContextVar[int | None] = ContextVar("docmind_mcp_org_id", default=None)


def get_current_org_id() -> int | None:
    value = current_org_id.get()
    return int(value) if value is not None else None


def set_current_org_id(organization_id: int | None) -> Token:
    return current_org_id.set(int(organization_id) if organization_id is not None else None)


def reset_current_org_id(token: Token) -> None:
    current_org_id.reset(token)
