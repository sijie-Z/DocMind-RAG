"""SCIM PATCH 操作解析（RFC 7644 §3.5.2 的受支持子集）。

支持计划声明的路径：``active``、``name.givenName``、``name.familyName``、
``externalId``，以及 Okta 风格「无 path + value 对象」里的 ``active``。
未知路径 → 400 ``invalidPath``；非法值/畸形操作 → 400 ``invalidValue`` /
``invalidSyntax``。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.scim.errors import ScimAPIError

_SUPPORTED_OPERATIONS = {"add", "replace", "remove"}
_NAME_PATHS = {"name.givenname": "given", "name.familyname": "family"}


@dataclass
class PatchChanges:
    """PATCH 后要写入的字段；``*_set`` 表示该字段被显式触及。"""

    active_set: bool = False
    active: bool = False
    given_set: bool = False
    given: str | None = None
    family_set: bool = False
    family: str | None = None
    external_id_set: bool = False
    external_id: str | None = None


def _invalid_syntax(detail: str = "PATCH 请求体非法") -> ScimAPIError:
    return ScimAPIError(400, detail, "invalidSyntax")


def _invalid_path(path: str) -> ScimAPIError:
    return ScimAPIError(400, f"不支持的 PATCH 路径: {path}", "invalidPath")


def _invalid_value(detail: str = "PATCH 值非法") -> ScimAPIError:
    return ScimAPIError(400, detail, "invalidValue")


def parse_active_value(value: Any) -> bool:
    """解析 SCIM active 值：布尔或 IdP 常见字符串布尔（大小写不敏感）。

    Entra ID 会发送 ``"True"/"False"`` 字符串；Okta 发送布尔。其它字符串
    （如 ``"yes"``）保持 400 ``invalidValue``。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized == "true":
            return True
        if normalized == "false":
            return False
    raise _invalid_value("active 必须是布尔值或 true/false 字符串")


def _validate_external_id(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 255:
        raise _invalid_value("externalId 必须是不超过 255 字符的字符串")
    stripped = value.strip()
    return stripped or None


def _validate_name_part(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 100:
        raise _invalid_value("name 子字段必须是不超过 100 字符的字符串")
    stripped = value.strip()
    return stripped or None


def _parse_no_path_value(value: Any) -> PatchChanges:
    if not isinstance(value, dict):
        raise _invalid_path("无 path 的 PATCH 只支持包含 active 的对象")
    changes = PatchChanges()
    for key, item in value.items():
        # 无 path 的 value 对象可能来自真实 IdP，会夹带 userName 等只读/未知键；
        # 只取 active，其余键忽略（显式 path 的未知属性仍按 invalidPath 拒绝）。
        if str(key).casefold() != "active":
            continue
        changes.active_set = True
        changes.active = parse_active_value(item)
    if not changes.active_set:
        raise _invalid_path("无 path 的 PATCH 只支持包含 active 的对象")
    return changes


def parse_patch(body: Any) -> PatchChanges:
    """解析 PATCH 请求体；多个操作按顺序覆盖同一字段（最后一次生效）。"""
    if not isinstance(body, dict):
        raise _invalid_syntax()
    operations = body.get("Operations")
    if operations is None:
        operations = body.get("operations")
    if not isinstance(operations, list) or not operations:
        raise _invalid_syntax("Operations 必须是非空数组")

    changes = PatchChanges()
    for operation in operations:
        if not isinstance(operation, dict):
            raise _invalid_syntax()
        op = operation.get("op")
        if not isinstance(op, str) or op.casefold() not in _SUPPORTED_OPERATIONS:
            raise _invalid_syntax("不支持的 PATCH op")
        op = op.casefold()
        path = operation.get("path")
        value = operation.get("value")

        if path is None or (isinstance(path, str) and not path.strip()):
            if op == "remove":
                raise _invalid_path("remove 必须携带 path")
            parsed = _parse_no_path_value(value)
            if parsed.active_set:
                changes.active_set = True
                changes.active = parsed.active
            continue

        if not isinstance(path, str):
            raise _invalid_path(str(path))
        normalized = path.strip().casefold()

        if normalized == "active":
            if op == "remove":
                changes.active_set = True
                changes.active = False
                continue
            changes.active_set = True
            changes.active = parse_active_value(value)
        elif normalized in _NAME_PATHS:
            target = _NAME_PATHS[normalized]
            if op == "remove":
                parsed_value = None
            else:
                parsed_value = _validate_name_part(value)
            if target == "given":
                changes.given_set = True
                changes.given = parsed_value
            else:
                changes.family_set = True
                changes.family = parsed_value
        elif normalized == "externalid":
            if op == "remove":
                parsed_value = None
            else:
                parsed_value = _validate_external_id(value)
            changes.external_id_set = True
            changes.external_id = parsed_value
        else:
            raise _invalid_path(path)

    return changes
