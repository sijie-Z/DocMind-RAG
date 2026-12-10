"""IM provider 协议解析与验签（飞书 / 钉钉 / Slack，批次五十七）。

每个 provider 的入口只做两件事：**验签/解密**（失败一律 401，不落业务行）
与**解析**为统一的 ``ParsedEvent``。解析只提取必要字段（事件ID、外部身份、
文本、回复上下文），原始 body 由调用方加密落库。

协议要点：

- 飞书：URL challenge；可选 Encrypt Key（AES-256-CBC，key=SHA256(encrypt_key)）
  与 ``X-Lark-Signature``（sha256(timestamp+nonce+encrypt_key+body)）；事件
  版本 2.0 的 ``header.token`` 必须匹配 verification token（若配置）。
- 钉钉：加密事件 ``{"encrypt": ...}``（AES-CBC，key=AppSecret 32B）+ 头
  ``timestamp``/``sign``（base64(HMAC-SHA256(secret, timestamp+"\\n"+secret))）；
  ``check_url`` 挑战回 ``{"success": true}``；机器人消息取 ``sessionWebhook``
  作为回复通道（发送前再做域名白名单校验，防 SSRF）。
- Slack：``url_verification`` 原样回 challenge（3 秒内）；事件请求用
  ``X-Slack-Signature``（v0=HMAC-SHA256(signing_secret, "v0:ts:body")）；
  仅处理 ``app_mention`` 与 DM ``message``，忽略 bot 自身消息。
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.exceptions import AuthenticationError, ValidationError
from app.models.im_gateway import IMProvider
from app.services.im_gateway.crypto import (
    constant_time_equal,
    dingtalk_decrypt,
    dingtalk_event_decrypt,
    dingtalk_event_encrypt,
    feishu_decrypt,
    verify_dingtalk_event_signature,
    verify_dingtalk_signature,
    verify_feishu_signature,
    verify_slack_signature,
)
from app.services.im_gateway.dingtalk_signature import dingtalk_event_signature

STORED_EVENT_VERSION = 1
STORED_EVENT_KEY = "_im_event_version"


@dataclass(frozen=True)
class ChannelSecrets:
    """渠道密钥明文（仅在单次请求/单次发送的作用域内存活，绝不落库/日志）。"""

    app_id: str
    app_secret: str
    signing_secret: str = ""
    verification_token: str = ""


@dataclass(frozen=True)
class ProviderChallenge:
    """URL 验证/挑战响应（不做事件登记，不消耗业务幂等）。"""

    body: dict[str, Any]
    status_code: int = 200


@dataclass
class ParsedEvent:
    """统一事件形状；``supported=False`` 的事件会被登记为 ignored（不回复）。"""

    event_id: str
    event_type: str
    tenant_id: str = ""
    chat_id: str = ""
    user_id: str = ""
    text: str = ""
    supported: bool = True
    raw: dict[str, Any] = field(default_factory=dict)
    reply_context: dict[str, Any] = field(default_factory=dict)


def _headers(headers: Any) -> dict[str, str]:
    return {str(key).lower(): str(value) for key, value in headers.items()}


def _json_body(raw_body: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw_body)
    except (TypeError, ValueError) as exc:
        raise ValidationError("IM 事件 body 必须是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise ValidationError("IM 事件 body 必须是 JSON 对象")
    return payload


def _fallback_event_id(raw_body: bytes) -> str:
    """provider 未给事件ID时的确定性兜底（body 摘要）——只用于幂等去重。"""
    return "sha256:" + hashlib.sha256(raw_body).hexdigest()[:40]


def _clean_text(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    return text.replace("\r\n", "\n").strip()


# ── 飞书 ───────────────────────────────────────────────────────────────


def _feishu_text(message: dict[str, Any]) -> str:
    if message.get("message_type") != "text":
        return ""
    content = message.get("content")
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return ""
    if not isinstance(content, dict):
        return ""
    text = _clean_text(content.get("text"))
    # 去掉 @_user_1 之类的 mention 占位符（只保留纯文本提问）。
    for mention in message.get("mentions") or []:
        if isinstance(mention, dict):
            key = mention.get("key")
            if isinstance(key, str) and key:
                text = text.replace(key, " ")
    return " ".join(text.split())


def parse_feishu(
    secrets: ChannelSecrets,
    raw_body: bytes,
    headers: Any,
) -> ProviderChallenge | ParsedEvent:
    normalized = _headers(headers)
    body = _json_body(raw_body)
    if not secrets.signing_secret and not secrets.verification_token:
        # 没有任何共享密钥时不存在可验证的认证凭据：拒绝所有未认证入站。
        raise AuthenticationError("飞书渠道未配置签名密钥/验证 Token，拒绝未认证事件")

    if "encrypt" in body:
        if not secrets.signing_secret:
            raise AuthenticationError("飞书 Encrypt Key 未配置，拒绝加密事件")
        if not isinstance(body.get("encrypt"), str):
            raise ValidationError("飞书 encrypt 字段非法")
        verify_feishu_signature(
            timestamp=normalized.get("x-lark-request-timestamp"),
            nonce=normalized.get("x-lark-request-nonce"),
            signature=normalized.get("x-lark-signature"),
            encrypt_key=secrets.signing_secret,
            raw_body=raw_body,
        )
        plain = feishu_decrypt(secrets.signing_secret, body["encrypt"])
        try:
            payload = json.loads(plain)
        except ValueError as exc:
            raise AuthenticationError("飞书加密事件解密后不是合法 JSON") from exc
        if not isinstance(payload, dict):
            raise AuthenticationError("飞书加密事件解密后不是 JSON 对象")
    else:
        payload = body
        # 未加密请求：配置了 Encrypt Key 时必须带合法签名头（fail-closed）。
        # URL challenge 若只配置了 Encrypt Key（无 verification token），同样
        # 要求签名；配置了 verification token 时由下方 token 常量时间比较认证。
        if secrets.signing_secret and (
            payload.get("type") != "url_verification" or not secrets.verification_token
        ):
            verify_feishu_signature(
                timestamp=normalized.get("x-lark-request-timestamp"),
                nonce=normalized.get("x-lark-request-nonce"),
                signature=normalized.get("x-lark-signature"),
                encrypt_key=secrets.signing_secret,
                raw_body=raw_body,
            )

    if payload.get("type") == "url_verification":
        if secrets.verification_token:
            token = payload.get("token")
            if not isinstance(token, str) or not constant_time_equal(
                token, secrets.verification_token
            ):
                raise AuthenticationError("飞书 URL challenge token 校验失败")
        challenge = payload.get("challenge")
        if not isinstance(challenge, str):
            raise ValidationError("飞书 challenge 字段缺失")
        return ProviderChallenge(body={"challenge": challenge})

    header = payload.get("header") if isinstance(payload.get("header"), dict) else {}
    if secrets.verification_token:
        token = header.get("token") or payload.get("token")
        if not isinstance(token, str) or not constant_time_equal(token, secrets.verification_token):
            raise AuthenticationError("飞书事件 verification token 校验失败")
    return _extract_feishu(payload, raw_body)


def _extract_feishu(payload: dict[str, Any], raw_body: bytes) -> ParsedEvent:
    header = payload.get("header") if isinstance(payload.get("header"), dict) else {}
    event = payload.get("event") if isinstance(payload.get("event"), dict) else {}
    message = event.get("message") if isinstance(event.get("message"), dict) else {}
    sender = event.get("sender") if isinstance(event.get("sender"), dict) else {}
    sender_id = sender.get("sender_id") if isinstance(sender.get("sender_id"), dict) else {}

    event_type = str(header.get("event_type") or payload.get("type") or "")
    event_id = str(header.get("event_id") or payload.get("uuid") or "").strip()
    if not event_id:
        event_id = _fallback_event_id(raw_body)

    chat_id = str(message.get("chat_id") or "").strip()
    user_id = str(
        sender_id.get("open_id") or sender_id.get("user_id") or sender.get("sender_id") or ""
    ).strip()
    tenant_id = str(header.get("tenant_key") or "").strip()
    text = _feishu_text(message)

    supported = event_type == "im.message.receive_v1" and bool(chat_id) and bool(text)
    return ParsedEvent(
        event_id=event_id,
        event_type=event_type or "unknown",
        tenant_id=tenant_id,
        chat_id=chat_id,
        user_id=user_id,
        text=text,
        supported=supported,
        raw=payload,
        reply_context={
            "receive_id_type": "chat_id",
            "chat_id": chat_id,
            "message_id": str(message.get("message_id") or ""),
        },
    )


# ── 钉钉 ───────────────────────────────────────────────────────────────


def _dingtalk_text(payload: dict[str, Any]) -> str:
    msgtype = payload.get("msgtype")
    if msgtype == "text":
        text_block = payload.get("text")
        if isinstance(text_block, dict):
            return _clean_text(text_block.get("content"))
        return _clean_text(text_block)
    if msgtype == "markdown":
        block = payload.get("markdown")
        if isinstance(block, dict):
            return _clean_text(block.get("text"))
        return _clean_text(block)
    # 事件订阅形态（非机器人消息）也可能带纯文本。
    return _clean_text(payload.get("content"))


def parse_dingtalk(
    secrets: ChannelSecrets,
    raw_body: bytes,
    headers: Any,
    query: Any | None = None,
) -> ProviderChallenge | ParsedEvent:
    normalized = _headers(headers)
    query_params = {str(key): str(value) for key, value in (query or {}).items()}
    body = _json_body(raw_body)
    signing_key = secrets.signing_secret or secrets.app_secret

    if "encrypt" in body:
        if not isinstance(body.get("encrypt"), str):
            raise ValidationError("钉钉 encrypt 字段非法")
        if secrets.verification_token:
            # 官方事件订阅：EncodingAESKey 解密 + Token（signing_secret）签名。
            if not secrets.signing_secret:
                raise AuthenticationError("钉钉事件订阅 Token 未配置（signing_secret）")
            verify_dingtalk_event_signature(
                token=secrets.signing_secret,
                timestamp=normalized.get("timestamp")
                or query_params.get("timestamp")
                or query_params.get("timeStamp"),
                nonce=normalized.get("nonce") or query_params.get("nonce"),
                signature=normalized.get("msg_signature")
                or query_params.get("msg_signature")
                or query_params.get("signature"),
                encrypted=body["encrypt"],
            )
            plain = dingtalk_event_decrypt(secrets.verification_token, body["encrypt"])
        else:
            # 兼容旧/简化回调：AppSecret 派生 AES key + timestamp/sign HMAC。
            verify_dingtalk_signature(
                timestamp=normalized.get("timestamp"),
                signature=normalized.get("sign"),
                secret=signing_key,
                raw_body=raw_body,
            )
            plain = dingtalk_decrypt(secrets.app_secret, body["encrypt"])
        try:
            payload = json.loads(plain)
        except ValueError as exc:
            raise AuthenticationError("钉钉加密事件解密后不是合法 JSON") from exc
        if not isinstance(payload, dict):
            raise AuthenticationError("钉钉加密事件解密后不是 JSON 对象")
    else:
        payload = body
        # 机器人消息回调必须带签名头；挑战请求（check_url）允许无签名。
        is_challenge = bool(payload.get("challenge")) or payload.get("EventType") == "check_url"
        if not is_challenge:
            verify_dingtalk_signature(
                timestamp=normalized.get("timestamp"),
                signature=normalized.get("sign"),
                secret=signing_key,
                raw_body=raw_body,
            )

    if payload.get("EventType") == "check_url" or payload.get("msgtype") == "check_url":
        if secrets.verification_token and secrets.signing_secret:
            # 官方要求：返回 {"msg_signature","timeStamp","nonce","encrypt"}，
            # encrypt 是 "success" 用同一 EncodingAESKey 加密后的值。
            response_encrypt = dingtalk_event_encrypt(
                secrets.verification_token, "success", secrets.app_id
            )
            response_timestamp = str(int(time.time()))
            response_nonce = uuid.uuid4().hex[:16]
            response_signature = dingtalk_event_signature(
                secrets.signing_secret, response_timestamp, response_nonce, response_encrypt
            )
            return ProviderChallenge(
                body={
                    "msg_signature": response_signature,
                    "timeStamp": response_timestamp,
                    "nonce": response_nonce,
                    "encrypt": response_encrypt,
                }
            )
        return ProviderChallenge(body={"success": True})
    if "challenge" in payload:
        challenge = payload.get("challenge")
        if not isinstance(challenge, str):
            raise ValidationError("钉钉 challenge 字段非法")
        return ProviderChallenge(body={"challenge": challenge})
    return _extract_dingtalk(payload, raw_body)


def _extract_dingtalk(payload: dict[str, Any], raw_body: bytes) -> ParsedEvent:
    event_type = str(payload.get("EventType") or payload.get("msgtype") or "unknown")
    event_id = str(payload.get("msgId") or payload.get("eventId") or "").strip()
    if not event_id:
        event_id = _fallback_event_id(raw_body)

    chat_id = str(
        payload.get("conversationId")
        or payload.get("openConversationId")
        or payload.get("chatId")
        or ""
    ).strip()
    user_id = str(
        payload.get("senderStaffId")
        or payload.get("senderId")
        or payload.get("senderUnionId")
        or payload.get("senderNick")
        or ""
    ).strip()
    tenant_id = str(payload.get("conversationCorpId") or payload.get("senderCorpId") or "").strip()
    text = _dingtalk_text(payload)
    session_webhook = payload.get("sessionWebhook") or payload.get("sessionWebhookUrl")

    supported = bool(chat_id) and bool(text) and isinstance(session_webhook, str)
    return ParsedEvent(
        event_id=event_id,
        event_type=event_type,
        tenant_id=tenant_id,
        chat_id=chat_id,
        user_id=user_id,
        text=text,
        supported=supported,
        raw=payload,
        reply_context={
            "session_webhook": session_webhook if isinstance(session_webhook, str) else "",
            "conversation_id": chat_id,
            "sender_id": user_id,
        },
    )


# ── Slack ──────────────────────────────────────────────────────────────


def _strip_slack_mentions(text: str) -> str:
    """去掉 Slack `<@U123>` mention，单次线性扫描（无正则回溯 / ReDoS）。

    每个 ``<@`` 的结束位置只向后查找一次；未闭合的 ``<@`` 直接追加剩余文本
    并结束，避免 ``<@[^>]+>`` 在多段 ``<@`` 无 ``>`` 时的二次复杂度。
    """
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        if text.startswith("<@", index):
            end = text.find(">", index + 2)
            if end == -1:
                out.append(text[index:])
                break
            out.append(" ")
            index = end + 1
        else:
            out.append(text[index])
            index += 1
    return "".join(out)


def _slack_text(event: dict[str, Any]) -> str:
    text = _clean_text(event.get("text"))
    # app_mention 的文本包含 <@U123>；去掉后再交给 Agent。
    text = _strip_slack_mentions(text)
    return " ".join(text.split())


def parse_slack(
    secrets: ChannelSecrets,
    raw_body: bytes,
    headers: Any,
) -> ProviderChallenge | ParsedEvent:
    normalized = _headers(headers)
    body = _json_body(raw_body)

    if body.get("type") == "url_verification":
        if secrets.signing_secret:
            verify_slack_signature(
                timestamp=normalized.get("x-slack-request-timestamp"),
                signature=normalized.get("x-slack-signature"),
                signing_secret=secrets.signing_secret,
                raw_body=raw_body,
            )
        if secrets.verification_token:
            token = body.get("token")
            if not isinstance(token, str) or not constant_time_equal(
                token, secrets.verification_token
            ):
                raise AuthenticationError("Slack verification token 校验失败")
        challenge = body.get("challenge")
        if not isinstance(challenge, str):
            raise ValidationError("Slack challenge 字段缺失")
        return ProviderChallenge(body={"challenge": challenge})

    if not secrets.signing_secret:
        raise AuthenticationError("Slack Signing Secret 未配置，拒绝事件请求")
    verify_slack_signature(
        timestamp=normalized.get("x-slack-request-timestamp"),
        signature=normalized.get("x-slack-signature"),
        signing_secret=secrets.signing_secret,
        raw_body=raw_body,
    )
    if secrets.verification_token:
        token = body.get("token")
        if token is not None and (
            not isinstance(token, str) or not constant_time_equal(token, secrets.verification_token)
        ):
            raise AuthenticationError("Slack verification token 校验失败")
    return _extract_slack(body, raw_body)


def _extract_slack(body: dict[str, Any], raw_body: bytes) -> ParsedEvent:
    event = body.get("event") if isinstance(body.get("event"), dict) else {}
    event_type = str(body.get("type") or "unknown")
    inner_type = str(event.get("type") or "")
    if inner_type:
        event_type = f"{event_type}.{inner_type}" if event_type == "event_callback" else inner_type
    event_id = str(body.get("event_id") or "").strip()
    if not event_id:
        event_id = _fallback_event_id(raw_body)

    chat_id = str(event.get("channel") or "").strip()
    user_id = str(event.get("user") or "").strip()
    tenant_id = str(body.get("team_id") or event.get("team") or "").strip()
    text = _slack_text(event)
    bot_message = bool(event.get("bot_id")) or str(event.get("subtype") or "") in (
        "bot_message",
        "message_changed",
        "message_deleted",
    )
    supported = (
        not bot_message
        and inner_type in ("app_mention", "message")
        and (inner_type == "app_mention" or event.get("channel_type") == "im")
        and bool(chat_id)
        and bool(text)
    )
    return ParsedEvent(
        event_id=event_id,
        event_type=event_type,
        tenant_id=tenant_id,
        chat_id=chat_id,
        user_id=user_id,
        text=text,
        supported=supported,
        raw=body,
        reply_context={
            "channel": chat_id,
            "thread_ts": str(event.get("thread_ts") or event.get("ts") or ""),
            "response_url": str(body.get("response_url") or ""),
        },
    )


def parse_unverified(provider: str, payload: dict[str, Any], raw_body: bytes = b"") -> ParsedEvent:
    """已验签事件的二次解析（outbox 处理阶段用；不再重复验签/解密）。

    入站端点验签后只加密落原始 body；后台处理时解密后走这里提取文本/身份/
    回复上下文。绝不用于入站请求的首次校验。
    """
    if provider == IMProvider.FEISHU:
        return _extract_feishu(payload, raw_body)
    if provider == IMProvider.DINGTALK:
        return _extract_dingtalk(payload, raw_body)
    if provider == IMProvider.SLACK:
        return _extract_slack(payload, raw_body)
    raise ValidationError("未知 IM provider")


def stored_event_payload(parsed: ParsedEvent) -> dict[str, Any]:
    """入库用的**归一化**事件（只含处理所需字段，不存 provider 原始信封）。

    加密 provider（飞书 Encrypt Key / 钉钉 EncodingAESKey）的原始 body 是
    ``{"encrypt": ...}``；若直接落库，worker 在没有密钥/验签上下文时无法还原
    身份与文本。这里在验签/解密成功后固化归一化字段，再由 IM 数据密钥加密落库
    （正文不落明文）。
    """
    return {
        STORED_EVENT_KEY: STORED_EVENT_VERSION,
        "event_id": parsed.event_id,
        "event_type": parsed.event_type,
        "tenant_id": parsed.tenant_id,
        "chat_id": parsed.chat_id,
        "user_id": parsed.user_id,
        "text": parsed.text,
        "supported": parsed.supported,
        "reply_context": dict(parsed.reply_context),
    }


def parsed_from_stored_event(payload: dict[str, Any]) -> ParsedEvent:
    """从归一化入库 payload 还原 ``ParsedEvent``（严格校验形状）。"""
    if not isinstance(payload, dict) or payload.get(STORED_EVENT_KEY) != STORED_EVENT_VERSION:
        raise ValidationError("未知 IM 事件存储格式")
    reply_context = payload.get("reply_context")
    if not isinstance(reply_context, dict):
        raise ValidationError("IM 事件存储格式缺少 reply_context")
    return ParsedEvent(
        event_id=str(payload.get("event_id") or ""),
        event_type=str(payload.get("event_type") or ""),
        tenant_id=str(payload.get("tenant_id") or ""),
        chat_id=str(payload.get("chat_id") or ""),
        user_id=str(payload.get("user_id") or ""),
        text=str(payload.get("text") or ""),
        supported=bool(payload.get("supported")),
        raw={},
        reply_context=dict(reply_context),
    )


def verify_and_parse(
    provider: str,
    secrets: ChannelSecrets,
    raw_body: bytes,
    headers: Any,
    query: Any | None = None,
) -> ProviderChallenge | ParsedEvent:
    """按 provider 分派；未知 provider 显式拒绝（绝不静默放行）。"""
    if provider == IMProvider.FEISHU:
        return parse_feishu(secrets, raw_body, headers)
    if provider == IMProvider.DINGTALK:
        return parse_dingtalk(secrets, raw_body, headers, query)
    if provider == IMProvider.SLACK:
        return parse_slack(secrets, raw_body, headers)
    raise AuthenticationError("未知 IM provider")


def verify_slack_interactivity(
    secrets: ChannelSecrets,
    raw_body: bytes,
    headers: Any,
) -> dict[str, Any]:
    """Slack 交互回调（form-encoded，payload 字段为 JSON）验签 + 解析。"""
    if not secrets.signing_secret:
        raise AuthenticationError("Slack Signing Secret 未配置，拒绝交互回调")
    normalized = _headers(headers)
    verify_slack_signature(
        timestamp=normalized.get("x-slack-request-timestamp"),
        signature=normalized.get("x-slack-signature"),
        signing_secret=secrets.signing_secret,
        raw_body=raw_body,
    )
    from urllib.parse import parse_qs

    try:
        form_body = raw_body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError("Slack 交互 payload 编码非法") from exc
    form = parse_qs(form_body, keep_blank_values=True)
    raw_payload = (form.get("payload") or [""])[0]
    try:
        payload = json.loads(raw_payload)
    except ValueError as exc:
        raise ValidationError("Slack 交互 payload 不是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise ValidationError("Slack 交互 payload 必须是 JSON 对象")
    return payload


__all__ = [
    "ChannelSecrets",
    "ParsedEvent",
    "ProviderChallenge",
    "parse_dingtalk",
    "parse_feishu",
    "parse_slack",
    "parse_unverified",
    "parsed_from_stored_event",
    "stored_event_payload",
    "verify_and_parse",
    "verify_slack_interactivity",
]
