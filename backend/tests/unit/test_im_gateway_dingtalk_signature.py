"""钉钉官方事件订阅签名 helper 单测（批次五十七）。"""

from __future__ import annotations

from app.services.im_gateway.dingtalk_signature import dingtalk_event_signature


def test_matches_protocol_reference_vector():
    """固定参考向量：sha1(sorted([token,timestamp,nonce,encrypt]).join(''))。"""
    assert (
        dingtalk_event_signature(
            token="callback-token",
            timestamp="1700000000",
            nonce="0123456789abcdef",
            encrypted="ZW5jcnlwdGVk",
        )
        == "7ae6e5998043da16f9674138796e41eed5732e0c"
    )


def test_parameter_order_does_not_change_signature():
    first = dingtalk_event_signature("token", "1700000000", "nonce", "cipher")
    second = dingtalk_event_signature("cipher", "nonce", "1700000000", "token")
    assert first == second
