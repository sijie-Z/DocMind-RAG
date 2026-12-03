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
