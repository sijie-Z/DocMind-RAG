"""IM provider 认证与归一化存储格式单测（批次五十七补强）。"""

from __future__ import annotations

import json
import time

import pytest

from app.exceptions import AuthenticationError, ValidationError
from app.services.im_gateway.providers import (
    ChannelSecrets,
    ParsedEvent,
    _slack_text,
    parse_feishu,
    parsed_from_stored_event,
    stored_event_payload,
)

EMPTY = ChannelSecrets(app_id="", app_secret="")


def _event_body() -> bytes:
    return json.dumps(
        {
            "header": {
                "event_id": "evt-1",
                "event_type": "im.message.receive_v1",
                "tenant_key": "t",
                "token": "vt",
            },
            "event": {
                "message": {
                    "chat_id": "c",
                    "message_type": "text",
                    "content": json.dumps({"text": "hi"}),
                },
                "sender": {"sender_id": {"open_id": "u"}},
            },
        }
    ).encode()


def test_feishu_without_any_shared_secret_rejects_events():
    with pytest.raises(AuthenticationError):
        parse_feishu(EMPTY, _event_body(), {})


def test_feishu_without_any_shared_secret_rejects_challenge():
    body = json.dumps({"type": "url_verification", "challenge": "x"}).encode()
    with pytest.raises(AuthenticationError):
        parse_feishu(EMPTY, body, {})


def test_stored_event_roundtrip_keeps_identity_text_and_reply_context():
    parsed = ParsedEvent(
        event_id="evt-1",
        event_type="im.message.receive_v1",
        tenant_id="tenant",
        chat_id="chat",
        user_id="user",
        text="问题",
        supported=True,
        reply_context={"chat_id": "chat", "session_webhook": "https://x"},
    )
    stored = stored_event_payload(parsed)
    assert "raw" not in stored
    restored = parsed_from_stored_event(json.loads(json.dumps(stored)))
    assert restored.event_id == "evt-1"
    assert restored.tenant_id == "tenant"
    assert restored.chat_id == "chat"
    assert restored.user_id == "user"
    assert restored.text == "问题"
    assert restored.supported is True
    assert restored.reply_context["chat_id"] == "chat"


def test_parsed_from_stored_event_rejects_unknown_shape():
    with pytest.raises(ValidationError):
        parsed_from_stored_event({"event_id": "legacy"})
    with pytest.raises(ValidationError):
        parsed_from_stored_event({"_im_event_version": 1})


def _best_slack_text_seconds(text: str, *, repeats: int = 3) -> float:
    best = float("inf")
    for _ in range(repeats):
        started = time.perf_counter()
        _slack_text({"text": text})
        best = min(best, time.perf_counter() - started)
    return best


def test_slack_mention_stripping_is_linear_and_bounded():
    """恢复旧正则 `<@[^>]+>`（二次复杂度）必须 RED。

    小规模 N=25k 的绝对上限即足以杀死旧正则（实测 ~0.9s）；同时用 N vs 4N
    的缩放（线性 ~4x，二次 ~16x）钉住线性行为，避免只靠宽松绝对阈值。
    """
    assert _slack_text({"text": "<@U1> hello <@U2>"}) == "hello"
    small = "<@" * 25_000 + "payload"
    large = "<@" * 100_000 + "payload"
    t_small = _best_slack_text_seconds(small)
    t_large = _best_slack_text_seconds(large)
    assert t_small < 0.25, f"25k unclosed mentions too slow: {t_small:.3f}s"
    assert t_large < 1.0, f"100k unclosed mentions too slow: {t_large:.3f}s"
    # 线性扫描的 4x 输入应远低于 10x；floor 吸收计时粒度噪声。
    assert t_large <= max(t_small * 10, 0.02), (
        f"mention stripping not linear: {t_small:.6f}s -> {t_large:.6f}s"
    )
    assert _slack_text({"text": large})
