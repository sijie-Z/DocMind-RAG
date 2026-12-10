"""IM 网关启动校验（批次五十七）：fail-closed 独立 Fernet key。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from app.core.config.loader import validate_im_runtime
from app.core.config.schema import ConfigError


def _settings(enabled: bool, key: str, **overrides):
    base = {
        "IM_GATEWAY_ENABLED": enabled,
        "IM_ENCRYPTION_KEY": key,
        "JWT_SECRET_KEY": "jwt",
        "SECRET_KEY": "secret",
        "WEBHOOK_ENCRYPTION_KEY": "wh",
        "SSO_ENCRYPTION_KEY": "sso",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_disabled_does_not_require_key():
    validate_im_runtime(_settings(False, ""))
    validate_im_runtime(_settings(False, "not-a-key"))


def test_enabled_missing_key_fails_closed():
    with pytest.raises(ConfigError):
        validate_im_runtime(_settings(True, ""))


def test_enabled_invalid_key_fails_closed():
    with pytest.raises(ConfigError):
        validate_im_runtime(_settings(True, "not-a-valid-fernet-key"))


def test_enabled_valid_key_passes():
    key = Fernet.generate_key().decode()
    validate_im_runtime(_settings(True, key))


def test_enabled_key_must_not_reuse_other_data_keys():
    key = Fernet.generate_key().decode()
    with pytest.raises(ConfigError):
        validate_im_runtime(_settings(True, key, WEBHOOK_ENCRYPTION_KEY=key))
    with pytest.raises(ConfigError):
        validate_im_runtime(_settings(True, key, SSO_ENCRYPTION_KEY=key))
