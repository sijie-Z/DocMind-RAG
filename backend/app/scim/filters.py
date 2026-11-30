"""SCIM ``filter`` 单表达式解析（批次二十五/二十六）。

用户面只支持计划声明的三个属性：``userName eq`` / ``externalId eq`` /
``active eq true|false``。Groups 面只支持 ``displayName eq`` /
``externalId eq``。属性名大小写不敏感；``userName``/``displayName`` 值由
查询层按大小写不敏感比较。其它任何形态（复合表达式、别的运算符/属性、
未闭合引号）→ 400 ``invalidFilter``。
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from app.scim.errors import ScimAPIError

_ALLOWED_ATTRIBUTES = {"username": "userName", "externalid": "externalId", "active": "active"}
_GROUP_ALLOWED_ATTRIBUTES = {"displayname": "displayName", "externalid": "externalId"}


@dataclass(frozen=True)
class ScimFilter:
    attribute: str  # userName | externalId | active
    value: str | bool


def _invalid(detail: str = "不支持的 SCIM 过滤器") -> ScimAPIError:
    return ScimAPIError(400, detail, "invalidFilter")


def _string_value(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith('"'):
        if len(raw) < 2 or not raw.endswith('"'):
            raise _invalid()
        try:
            value = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise _invalid() from exc
        if not isinstance(value, str):
            raise _invalid()
        return value
    # 宽容接受未加引号的简单值，但拒绝空白/复合表达式。
    if not raw or any(char.isspace() for char in raw):
        raise _invalid()
    return raw


def parse_filter(raw: str | None) -> ScimFilter | None:
    """解析单个 eq 表达式；空过滤器返回 None。

    线性扫描（无正则）：属性、操作符、值三段按空白切分；值内部允许引号内
    空格。复合表达式/别的操作符最终都会在操作符或值校验处失败。
    """
    if raw is None or not raw.strip():
        return None
    head = raw.strip().split(None, 1)
    if len(head) != 2:
        raise _invalid()
    attribute_token, remainder = head
    operator_and_value = remainder.split(None, 1)
    if len(operator_and_value) != 2:
        raise _invalid()
    operator, value_text = operator_and_value
    if operator.casefold() != "eq":
        raise _invalid()
    attribute = _ALLOWED_ATTRIBUTES.get(attribute_token.casefold())
    if attribute is None:
        raise _invalid()

    if attribute == "active":
        value = _string_value(value_text).casefold()
        if value not in {"true", "false"}:
            raise _invalid("active 过滤器只接受 true/false")
        return ScimFilter(attribute="active", value=value == "true")

    return ScimFilter(attribute=attribute, value=_string_value(value_text))


def parse_group_filter(raw: str | None) -> ScimFilter | None:
    """Groups 专用：只接受 ``displayName eq`` / ``externalId eq``。"""
    if raw is None or not raw.strip():
        return None
    head = raw.strip().split(None, 1)
    if len(head) != 2:
        raise _invalid()
    attribute_token, remainder = head
    operator_and_value = remainder.split(None, 1)
    if len(operator_and_value) != 2:
        raise _invalid()
    operator, value_text = operator_and_value
    if operator.casefold() != "eq":
        raise _invalid()
    attribute = _GROUP_ALLOWED_ATTRIBUTES.get(attribute_token.casefold())
    if attribute is None:
        raise _invalid()
    return ScimFilter(attribute=attribute, value=_string_value(value_text))
