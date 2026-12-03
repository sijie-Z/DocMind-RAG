"""出站 Webhook 启动校验（批次四十）：fail-closed Fernet key。

关闭（默认）不消费 key；开启时缺失/非法 key 必须在加载期抛 ConfigError，
合法 key 通过。复用入站 webhook 的 WEBHOOK_ENCRYPTION_KEY，不新增数据密钥。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from app.core.config.loader import validate_outbound_webhook_runtime
from app.core.config.schema import ConfigError
from app.core.middleware import OutboundWebhookGateMiddleware


def _settings(enabled: bool, key: str):
    return SimpleNamespace(OUTBOUND_WEBHOOKS_ENABLED=enabled, WEBHOOK_ENCRYPTION_KEY=key)


def test_disabled_does_not_require_key():
    validate_outbound_webhook_runtime(_settings(False, ""))
    validate_outbound_webhook_runtime(_settings(False, "not-a-key"))


def test_enabled_missing_key_fails_closed():
    with pytest.raises(ConfigError):
        validate_outbound_webhook_runtime(_settings(True, ""))


def test_enabled_invalid_key_fails_closed():
    with pytest.raises(ConfigError):
        validate_outbound_webhook_runtime(_settings(True, "not-a-valid-fernet-key"))


def test_enabled_valid_key_passes():
    key = Fernet.generate_key().decode()
    validate_outbound_webhook_runtime(_settings(True, key))


def test_gate_matches_any_org_segment_but_only_outbound_paths():
    """门控只认 /organizations/<任意段>/outbound-webhooks*，不依赖数字组织段。"""
    matches = OutboundWebhookGateMiddleware.matches
    for path in (
        "/api/v1/organizations/1/outbound-webhooks",
        "/api/v1/organizations/abc/outbound-webhooks",
        "/api/v1/organizations/+1/outbound-webhooks",
        "/api/v1/organizations/abc/outbound-webhooks/5/test",
    ):
        assert matches(path) is True, path
    for path in (
        "/api/v1/organizations/abc/scim/tokens",
        "/api/v1/organizations/outbound-webhooks",
        "/api/v1/outbound-webhooks",
        "/api/v1/organizations/abc/outbound-webhooks-foo",
        "/api/v1/organizations/abc/other/outbound-webhooks",
        "/health",
    ):
        assert matches(path) is False, path
