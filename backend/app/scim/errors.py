"""SCIM 2.0 错误体（RFC 7644 §3.12）。

所有 SCIM 面错误都返回 ``application/scim+json``：

    {"schemas": ["urn:ietf:params:scim:api:messages:2.0:Error"],
     "detail": "...", "status": "400", "scimType": "invalidFilter"}

``detail`` 绝不包含令牌、哈希、Authorization 或跨租户资源信息。
"""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse

ERROR_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:Error"


class ScimAPIError(Exception):
    """带 SCIM 状态码/scimType 的协议错误。"""

    def __init__(self, status_code: int, detail: str, scim_type: str | None = None) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.scim_type = scim_type


def scim_error_response(
    status_code: int, detail: str, scim_type: str | None = None
) -> JSONResponse:
    body: dict[str, object] = {
        "schemas": [ERROR_SCHEMA],
        "detail": detail,
        "status": str(status_code),
    }
    if scim_type:
        body["scimType"] = scim_type
    headers = {"WWW-Authenticate": "Bearer"} if status_code == 401 else None
    return JSONResponse(
        status_code=status_code,
        content=body,
        media_type="application/scim+json",
        headers=headers,
    )


def scim_json_response(payload: object, status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=payload,
        media_type="application/scim+json",
    )


async def scim_error_handler(request: Request, exc: ScimAPIError) -> JSONResponse:  # noqa: ARG001
    return scim_error_response(exc.status_code, exc.detail, exc.scim_type)
