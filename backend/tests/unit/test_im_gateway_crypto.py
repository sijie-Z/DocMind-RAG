"""IM 网关加解密/验签/脱敏单测（批次五十七）。

覆盖：Fernet 往返与错误 key；飞书 AES+签名（正确/错误/过期）；钉钉 AES+签名；
Slack v0 签名；body 上限；审批参数脱敏。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time

import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app.exceptions import AuthenticationError, PayloadTooLargeError
from app.services.im_gateway import crypto
from app.services.im_gateway.dingtalk_signature import dingtalk_event_signature


@pytest.fixture(autouse=True)
def _im_key(monkeypatch):
    monkeypatch.setattr(crypto.settings, "IM_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(crypto.settings, "IM_TIMESTAMP_TOLERANCE_SECONDS", 300)


def _feishu_encrypt(encrypt_key: str, payload: dict) -> str:
    key = hashlib.sha256(encrypt_key.encode()).digest()
    iv = os.urandom(16)
    padder = padding.PKCS7(128).padder()
    body = padder.update(json.dumps(payload).encode()) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return base64.b64encode(iv + encryptor.update(body) + encryptor.finalize()).decode()


def _dingtalk_encrypt(app_secret: str, payload: dict) -> str:
    key = app_secret.encode()[:32].ljust(32, b"\x00")
    iv = os.urandom(16)
    padder = padding.PKCS7(128).padder()
    body = padder.update(json.dumps(payload).encode()) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return base64.b64encode(iv + encryptor.update(body) + encryptor.finalize()).decode()


def test_text_encrypt_decrypt_roundtrip():
    token = crypto.encrypt_text("需要加密的正文")
    assert "需要加密" not in token
    assert crypto.decrypt_text(token) == "需要加密的正文"


def test_encrypt_without_key_fails_closed(monkeypatch):
    monkeypatch.setattr(crypto.settings, "IM_ENCRYPTION_KEY", "")
    with pytest.raises(crypto.IMEncryptionError):
        crypto.encrypt_text("x")


def test_decrypt_with_wrong_key_fails(monkeypatch):
    token = crypto.encrypt_text("x")
    monkeypatch.setattr(crypto.settings, "IM_ENCRYPTION_KEY", Fernet.generate_key().decode())
    with pytest.raises(crypto.IMEncryptionError):
        crypto.decrypt_text(token)


def test_feishu_decrypt_roundtrip():
    key = "feishu-encrypt-key"
    encrypted = _feishu_encrypt(key, {"type": "url_verification", "challenge": "abc"})
    plain = crypto.feishu_decrypt(key, encrypted)
    assert json.loads(plain)["challenge"] == "abc"


def test_feishu_signature_valid_bad_and_expired():
    key = "feishu-encrypt-key"
    body = b'{"encrypt":"x"}'
    ts = str(int(time.time()))
    nonce = "n-1"
    sig = crypto.feishu_signature(ts, nonce, key, body)
    crypto.verify_feishu_signature(
        timestamp=ts, nonce=nonce, signature=sig, encrypt_key=key, raw_body=body
    )
    with pytest.raises(AuthenticationError):
        crypto.verify_feishu_signature(
            timestamp=ts, nonce=nonce, signature="deadbeef", encrypt_key=key, raw_body=body
        )
    old = str(int(time.time()) - 301)
    old_sig = crypto.feishu_signature(old, nonce, key, body)
    with pytest.raises(AuthenticationError):
        crypto.verify_feishu_signature(
            timestamp=old, nonce=nonce, signature=old_sig, encrypt_key=key, raw_body=body
        )


def test_dingtalk_decrypt_roundtrip_and_signature():
    secret = "dingtalk-app-secret"
    encrypted = _dingtalk_encrypt(secret, {"msgtype": "text", "text": {"content": "hi"}})
    assert json.loads(crypto.dingtalk_decrypt(secret, encrypted))["msgtype"] == "text"

    ts = str(int(time.time()))
    sign = crypto.dingtalk_signature(ts, secret)
    crypto.verify_dingtalk_signature(timestamp=ts, signature=sign, secret=secret, raw_body=b"{}")
    with pytest.raises(AuthenticationError):
        crypto.verify_dingtalk_signature(
            timestamp=ts, signature="bad", secret=secret, raw_body=b"{}"
        )


def test_dingtalk_event_crypto_roundtrip_and_signature():
    """官方事件订阅：EncodingAESKey AES + token SHA-1 签名。"""
    encoding_aes_key = base64.b64encode(os.urandom(32)).decode().rstrip("=")
    encrypted = crypto.dingtalk_event_encrypt(
        encoding_aes_key, json.dumps({"EventType": "check_url"}), "app-key"
    )
    assert json.loads(crypto.dingtalk_event_decrypt(encoding_aes_key, encrypted))["EventType"] == (
        "check_url"
    )

    token = "callback-token"
    ts = str(int(time.time()))
    nonce = "n" * 16
    signature = dingtalk_event_signature(token, ts, nonce, encrypted)
    crypto.verify_dingtalk_event_signature(
        token=token, timestamp=ts, nonce=nonce, signature=signature, encrypted=encrypted
    )
    with pytest.raises(AuthenticationError):
        crypto.verify_dingtalk_event_signature(
            token=token, timestamp=ts, nonce=nonce, signature="bad", encrypted=encrypted
        )
    old = str(int(time.time()) - 301)
    old_signature = dingtalk_event_signature(token, old, nonce, encrypted)
    with pytest.raises(AuthenticationError):
        crypto.verify_dingtalk_event_signature(
            token=token, timestamp=old, nonce=nonce, signature=old_signature, encrypted=encrypted
        )


def test_dingtalk_event_crypto_rejects_bad_key():
    with pytest.raises(AuthenticationError):
        crypto.dingtalk_event_decrypt("short-key", "AAAA")
    with pytest.raises(AuthenticationError):
        crypto.dingtalk_event_encrypt("short-key", "success")


def test_slack_signature_valid_bad_and_expired():
    secret = "slack-signing-secret"
    body = b'{"type":"event_callback"}'
    ts = str(int(time.time()))
    sig = crypto.slack_signature(secret, ts, body)
    crypto.verify_slack_signature(timestamp=ts, signature=sig, signing_secret=secret, raw_body=body)
    with pytest.raises(AuthenticationError):
        crypto.verify_slack_signature(
            timestamp=ts, signature="v0=bad", signing_secret=secret, raw_body=body
        )
    old = str(int(time.time()) - 301)
    old_sig = crypto.slack_signature(secret, old, body)
    with pytest.raises(AuthenticationError):
        crypto.verify_slack_signature(
            timestamp=old, signature=old_sig, signing_secret=secret, raw_body=body
        )


def test_redact_args_hides_sensitive_keys_and_truncates():
    text = crypto.redact_args(
        {
            "query": "show me",
            "api_key": "sk-secret-value",
            "nested": {"authorization": "Bearer abc", "items": list(range(20))},
            "long": "x" * 500,
        }
    )
    assert "sk-secret-value" not in text
    assert "Bearer abc" not in text
    assert "[REDACTED]" in text
    assert len(text) <= 500


class _FakeRequest:
    def __init__(self, chunks: list[bytes], content_length: str | None = None):
        self.headers = {}
        if content_length is not None:
            self.headers["content-length"] = content_length
        self._chunks = chunks

    async def stream(self):
        for chunk in self._chunks:
            yield chunk


@pytest.mark.asyncio
async def test_body_limit_declared_length_rejected_without_reading():
    request = _FakeRequest([], content_length="999")
    with pytest.raises(PayloadTooLargeError):
        await crypto.read_body_with_limit(request, 10)


@pytest.mark.asyncio
async def test_body_limit_chunked_cumulative():
    request = _FakeRequest([b"123456", b"789012"])
    with pytest.raises(PayloadTooLargeError):
        await crypto.read_body_with_limit(request, 10)


def test_constant_time_equal():
    assert crypto.constant_time_equal("abc", "abc")
    assert not crypto.constant_time_equal("abc", "abd")


def test_slack_signature_matches_reference():
    secret = "s"
    ts = "123"
    body = b"x"
    expected = "v0=" + hmac.new(secret.encode(), b"v0:123:x", hashlib.sha256).hexdigest()
    assert crypto.slack_signature(secret, ts, body) == expected
