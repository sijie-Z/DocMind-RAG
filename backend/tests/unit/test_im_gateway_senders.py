"""IM 出站发送器 SSRF allowlist 单测（批次五十七补强）。

覆盖真实 ``_validate_provider_url`` 与 ``IMReplySender.send`` 路径（不使用
FakeSender）：元数据/环回/任意外域/后缀伪装/非 https/端口/userinfo/fragment
技巧必须拒绝；飞书/钉钉/Slack 官方主机必须接受；本地假 provider 仅在显式
``IM_HTTP_ALLOW_PRIVATE=true`` 时放行。
"""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx
import pytest

from app.core.config import settings
from app.services.im_gateway import senders
from app.services.im_gateway.providers import ChannelSecrets
from app.services.im_gateway.senders import IMReplySender, _validate_provider_url

DINGTALK_OK = "https://oapi.dingtalk.com/robot/sendBySession?session=x"
SLACK_RESPONSE_OK = "https://hooks.slack.com/actions/x"


@pytest.fixture(autouse=True)
def _clean_sender_state(monkeypatch):
    monkeypatch.setattr(settings, "IM_HTTP_ALLOW_PRIVATE", False)
    senders._feishu_token_cache.clear()
    yield
    senders._feishu_token_cache.clear()


UNTRUSTED_DINGTALK_URLS = [
    "https://169.254.169.254/latest/meta-data",  # 云元数据
    "https://127.0.0.1/hook",  # 环回
    "https://evil.example.com/robot/sendBySession",  # 任意外域 + 合法路径
    "https://oapi.dingtalk.com.evil.example.com/robot/sendBySession",  # 后缀伪装
    "https://evil.dingtalk.com/robot/sendBySession",  # 子域不在精确 allowlist
    "https://oapi.dingtalk.com\\@evil.example.com/hook",  # userinfo/反斜杠技巧
    "https://oapi.dingtalk.com:444/robot/sendBySession",  # 非默认端口
    "https://user:pass@oapi.dingtalk.com/robot/sendBySession",  # userinfo
    "https://oapi.dingtalk.com/robot/sendBySession#@evil.example.com",  # fragment
    "http://oapi.dingtalk.com/robot/sendBySession",  # 非 https
    "ftp://oapi.dingtalk.com/robot/sendBySession",  # 非 http(s) scheme
    "//oapi.dingtalk.com/robot/sendBySession",  # scheme-relative
    "https:///oapi.dingtalk.com/robot/sendBySession",  # 空 host
    "javascript:alert(1)",
    "",
]


def test_validate_provider_url_rejects_untrusted_hosts():
    for url in UNTRUSTED_DINGTALK_URLS:
        assert _validate_provider_url(url, kind="dingtalk") is None, url


def test_validate_provider_url_rejects_non_https_schemes():
    for url in (
        "http://oapi.dingtalk.com/robot/sendBySession",
        "http://open.feishu.cn/open-apis/im/v1/messages",
        "http://hooks.slack.com/actions/x",
        "ftp://oapi.dingtalk.com/robot/sendBySession",
        "ws://oapi.dingtalk.com/robot/sendBySession",
        "//oapi.dingtalk.com/robot/sendBySession",
        "oapi.dingtalk.com/robot/sendBySession",
    ):
        assert _validate_provider_url(url, kind="dingtalk") is None, url


def test_validate_provider_url_accepts_exact_provider_hosts():
    accepted = {
        "feishu": [
            "https://open.feishu.cn/open-apis/im/v1/messages",
            "https://open.larksuite.com/open-apis/im/v1/messages",
        ],
        "dingtalk": [
            "https://oapi.dingtalk.com/robot/sendBySession?session=x",
            "https://api.dingtalk.com/v1.0/robot/groupMessages/send",
            "https://dingtalk.com/robot/send",
        ],
        "slack": [
            "https://hooks.slack.com/actions/x",
            "https://slack.com/api/chat.postMessage",
        ],
    }
    for kind, urls in accepted.items():
        for url in urls:
            assert _validate_provider_url(url, kind=kind) == url


def test_validate_provider_url_rejects_non_provider_paths():
    assert _validate_provider_url("https://oapi.dingtalk.com/admin", kind="dingtalk") is None
    assert (
        _validate_provider_url("https://oapi.dingtalk.com/robot/../admin", kind="dingtalk") is None
    )
    assert _validate_provider_url("https://hooks.slack.com/services/x", kind="slack") is None
    assert _validate_provider_url("https://open.feishu.cn/admin", kind="feishu") is None
    assert (
        _validate_provider_url("https://slack.com/api/chat.postMessage", kind="slack")
        == "https://slack.com/api/chat.postMessage"
    )


ENCODED_TRAVERSAL_URLS = [
    ("dingtalk", "https://oapi.dingtalk.com/robot/%2e%2e/admin"),
    ("dingtalk", "https://oapi.dingtalk.com/robot/%2E%2E/admin"),
    ("dingtalk", "https://oapi.dingtalk.com/robot/..%2fadmin"),
    ("dingtalk", "https://oapi.dingtalk.com/robot/..%2Fadmin"),
    ("dingtalk", "https://oapi.dingtalk.com/robot/%2e%2e%2fadmin"),
    ("dingtalk", "https://oapi.dingtalk.com/robot/%2e/admin"),
    ("dingtalk", "https://oapi.dingtalk.com/robot/%252e%252e/admin"),
    ("dingtalk", "https://oapi.dingtalk.com/robot/%252fadmin"),
    ("dingtalk", "https://oapi.dingtalk.com/robot/%5c..%5cadmin"),
    ("dingtalk", "https://oapi.dingtalk.com/robot/%255cadmin"),
    ("slack", "https://hooks.slack.com/actions/%2e%2e/admin"),
    ("slack", "https://hooks.slack.com/actions/%252e%252e/admin"),
]


def test_validate_provider_url_rejects_encoded_path_traversal():
    """单/双 URL 编码的 dot/slash/backslash 不得绕过路径 allowlist。"""
    for kind, url in ENCODED_TRAVERSAL_URLS:
        assert _validate_provider_url(url, kind=kind) is None, url
    # 正常官方路径仍接受，证明拒绝来自编码规范化而非误杀整类路径。
    assert _validate_provider_url(DINGTALK_OK, kind="dingtalk") == DINGTALK_OK


PARAM_UNICODE_TRAVERSAL_URLS = [
    "https://oapi.dingtalk.com/robot/..;/admin",  # path param 伪装的 ..
    "https://oapi.dingtalk.com/robot/..%20/admin",  # 尾随空白的 dot 段
    "https://oapi.dingtalk.com/robot/%2e%2e%20/admin",
    "https://oapi.dingtalk.com/robot/ .. /admin",  # 字面空白包围的 dot 段
    "https://oapi.dingtalk.com/robot/．．/admin",  # 全角点
    "https://oapi.dingtalk.com/robot／..／admin",  # 全角斜杠
    "https://oapi.dingtalk.com/robot＼..＼admin",  # 全角反斜杠
    "https://oapi.dingtalk.com/robot/⁄⁄admin",  # fraction slash
    "https://oapi.dingtalk.com/robot/∕∕admin",  # division slash
    "https://oapi.dingtalk.com/robot/..；/admin",  # 全角分号 -> NFKC ;
    "https://oapi.dingtalk.com/robot/%ef%bc%8e%ef%bc%8e/admin",  # 编码全角点
    "https://oapi.dingtalk.com/robot/%e2%88%95%e2%88%95admin",  # 编码 division slash
]


def test_validate_provider_url_rejects_unicode_and_param_traversal():
    """semicolon path params、空白包围 dot 段与 Unicode 点/斜杠 lookalike 不得绕过。"""
    for url in PARAM_UNICODE_TRAVERSAL_URLS:
        assert _validate_provider_url(url, kind="dingtalk") is None, url
    assert (
        _validate_provider_url("https://hooks.slack.com/actions/．．/admin", kind="slack") is None
    )
    assert _validate_provider_url(DINGTALK_OK, kind="dingtalk") == DINGTALK_OK


def test_validate_provider_url_rejects_unknown_kind_and_subdomains():
    assert _validate_provider_url(DINGTALK_OK, kind="unknown") is None
    assert _validate_provider_url("https://evil.dingtalk.com/hook", kind="dingtalk") is None
    assert _validate_provider_url("https://evil.slack.com/hook", kind="slack") is None
    assert _validate_provider_url("https://evil.feishu.cn/hook", kind="feishu") is None


def test_validate_provider_url_local_fake_provider_requires_explicit_flag(monkeypatch):
    local = "http://127.0.0.1:9000/hook"
    assert _validate_provider_url(local, kind="dingtalk") is None
    assert _validate_provider_url("http://localhost:9000/hook", kind="dingtalk") is None

    monkeypatch.setattr(settings, "IM_HTTP_ALLOW_PRIVATE", True)
    assert _validate_provider_url(local, kind="dingtalk") == local
    assert _validate_provider_url("http://localhost:9000/hook", kind="dingtalk") is not None
    # 本地例外不放宽元数据/任意外域/非默认端口。
    assert _validate_provider_url("http://169.254.169.254/hook", kind="dingtalk") is None
    assert _validate_provider_url("https://evil.example.com/hook", kind="dingtalk") is None
    assert _validate_provider_url("https://oapi.dingtalk.com:444/hook", kind="dingtalk") is None


@pytest.mark.asyncio
async def test_dingtalk_send_uses_allowlist_and_blocks_evil():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={"errcode": 0})

    sender = IMReplySender(transport=httpx.MockTransport(handler))
    outcome = await sender.send(
        provider="dingtalk",
        secrets=ChannelSecrets(app_id="", app_secret="secret"),
        context={"session_webhook": DINGTALK_OK},
        text="hi",
        idempotency_key="k1",
    )
    assert outcome.success is True
    assert len(calls) == 1 and calls[0].startswith(DINGTALK_OK)

    for url in (
        "https://evil.example.com/hook",
        "https://169.254.169.254/latest/meta-data",
        "https://127.0.0.1/hook",
        "http://oapi.dingtalk.com/hook",
    ):
        blocked = await sender.send(
            provider="dingtalk",
            secrets=ChannelSecrets(app_id="", app_secret="secret"),
            context={"session_webhook": url},
            text="hi",
            idempotency_key="k",
        )
        assert blocked.success is False
        assert blocked.error_code == "dingtalk_webhook_blocked"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_slack_response_url_and_base_are_allowlisted():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={})

    sender = IMReplySender(transport=httpx.MockTransport(handler))
    outcome = await sender.send(
        provider="slack",
        secrets=ChannelSecrets(app_id="", app_secret="xoxb-token"),
        context={"response_url": SLACK_RESPONSE_OK},
        text="hi",
        idempotency_key="k",
    )
    assert outcome.success is True
    assert len(calls) == 1 and calls[0].startswith(SLACK_RESPONSE_OK)

    blocked = await sender.send(
        provider="slack",
        secrets=ChannelSecrets(app_id="", app_secret="xoxb-token"),
        context={"response_url": "https://evil.example.com/actions/x"},
        text="hi",
        idempotency_key="k",
    )
    assert blocked.error_code == "slack_response_url_blocked"

    for bad_host in ("https://evil.example.com", "https://169.254.169.254"):
        bad_base = IMReplySender(transport=httpx.MockTransport(handler), slack_base=bad_host)
        base_blocked = await bad_base.send(
            provider="slack",
            secrets=ChannelSecrets(app_id="", app_secret="xoxb-token"),
            context={"channel": "C1"},
            text="hi",
            idempotency_key="k",
        )
        assert base_blocked.error_code == "slack_base_blocked"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_feishu_base_is_allowlisted():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "tenant_access_token" in str(request.url):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "tok", "expire": 7200}
            )
        return httpx.Response(200, json={"code": 0})

    sender = IMReplySender(transport=httpx.MockTransport(handler))
    outcome = await sender.send(
        provider="feishu",
        secrets=ChannelSecrets(app_id="cli_allowlist_test", app_secret="secret"),
        context={"chat_id": "chat-1"},
        text="hi",
        idempotency_key="k",
    )
    assert outcome.success is True
    assert calls and all(urlsplit(url).hostname == "open.feishu.cn" for url in calls)

    blocked_sender = IMReplySender(
        transport=httpx.MockTransport(handler), feishu_base="https://evil.example.com"
    )
    blocked = await blocked_sender.send(
        provider="feishu",
        secrets=ChannelSecrets(app_id="cli_blocked", app_secret="secret"),
        context={"chat_id": "chat-1"},
        text="hi",
        idempotency_key="k",
    )
    assert blocked.error_code == "feishu_base_blocked"
