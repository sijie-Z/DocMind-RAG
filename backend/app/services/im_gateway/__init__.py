"""IM 网关（飞书/钉钉/Slack）服务包（批次五十七）。"""

from app.services.im_gateway.service import (
    GENERIC_ERROR_TEXT,
    GUIDANCE_TEXT,
    IMGatewayService,
    RegistrationResult,
    build_approval_link,
    build_approval_message,
    channel_secrets,
    deterministic_session_id,
    im_gateway_service,
    register_event,
)

__all__ = [
    "GENERIC_ERROR_TEXT",
    "GUIDANCE_TEXT",
    "IMGatewayService",
    "RegistrationResult",
    "build_approval_link",
    "build_approval_message",
    "channel_secrets",
    "deterministic_session_id",
    "im_gateway_service",
    "register_event",
]
