"""IM 网关 API 测试（批次五十七）：挑战/验签/幂等/限流/绑定/RBAC/Slack 审批 CAS。

SQLite 内存库 + dependency_overrides；不连真实 provider/LLM。入站端点只做
验签+登记（202），outbox 处理由服务单测覆盖。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
import time
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — 注册全部表
from app.agent.checkpoint import TaskBusyError
from app.agent.events import AgentEvent
from app.core.config import settings
from app.core.database import Base
from app.models.im_gateway import IMChannelConfig, IMInboundEvent
from app.services.im_gateway import crypto
from app.services.im_gateway.dingtalk_signature import (
    dingtalk_event_signature as _dingtalk_event_sig,
)
from app.services.im_gateway.senders import SendOutcome

BASE = "/api/v1/im"
FERNET_KEY = Fernet.generate_key().decode()
DONE_EVENT = AgentEvent(
    type="done", final_answer="这是最终回答", task_state="completed", task_id="task-e2e"
)


class ApiFakeAgent:
    def __init__(self, events: list[AgentEvent] | None = None):
        self.events = events if events is not None else [DONE_EVENT]
        self.calls: list[dict] = []

    async def chat(self, **kwargs):
        self.calls.append(kwargs)
        for event in self.events:
            yield event


class ApiFakeSender:
    def __init__(self):
        self.calls: list[dict] = []

    async def send(self, **kwargs):
        self.calls.append(kwargs)
        return SendOutcome(True, False, 200, None)


def _make_user(uid=1, org=1, superuser=True):
    return SimpleNamespace(
        id=uid,
        username=f"user{uid}",
        organization_id=org,
        is_superuser=superuser,
        is_active=True,
        role="user",
    )


def _feishu_encrypt(encrypt_key: str, payload: dict) -> str:
    key = hashlib.sha256(encrypt_key.encode()).digest()
    iv = os.urandom(16)
    padder = padding.PKCS7(128).padder()
    body = padder.update(json.dumps(payload, ensure_ascii=False).encode()) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return base64.b64encode(iv + encryptor.update(body) + encryptor.finalize()).decode()


DING_ENCODING_AES_KEY = base64.b64encode(os.urandom(32)).decode().rstrip("=")


def _dingtalk_event_encrypt(payload: dict, owner_key: str = "ding-app-key") -> str:
    key = base64.b64decode(DING_ENCODING_AES_KEY + "=")
    body = json.dumps(payload, ensure_ascii=False).encode()
    plain = os.urandom(16) + struct.pack(">I", len(body)) + body + owner_key.encode()
    pad = 32 - (len(plain) % 32)
    plain += bytes([pad]) * pad
    encryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
    return base64.b64encode(encryptor.update(plain) + encryptor.finalize()).decode()


def _dingtalk_event_decrypt(encrypted: str) -> str:
    key = base64.b64decode(DING_ENCODING_AES_KEY + "=")
    raw = base64.b64decode(encrypted)
    decryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).decryptor()
    padded = decryptor.update(raw) + decryptor.finalize()
    pad = padded[-1]
    content = padded[:-pad]
    length = struct.unpack(">I", content[16:20])[0]
    return content[20 : 20 + length].decode()


def _feishu_headers(encrypt_key: str, raw: bytes, *, nonce="nonce-1", ts=None):
    ts = str(int(time.time()) if ts is None else ts)
    return {
        "X-Lark-Request-Timestamp": ts,
        "X-Lark-Request-Nonce": nonce,
        "X-Lark-Signature": crypto.feishu_signature(ts, nonce, encrypt_key, raw),
        "Content-Type": "application/json",
    }


def _dingtalk_headers(secret: str, *, ts=None):
    ts = str(int(time.time()) if ts is None else ts)
    return {"timestamp": ts, "sign": crypto.dingtalk_signature(ts, secret)}


def _slack_headers(secret: str, raw: bytes, *, ts=None):
    ts = str(int(time.time()) if ts is None else ts)
    return {
        "X-Slack-Request-Timestamp": ts,
        "X-Slack-Signature": crypto.slack_signature(secret, ts, raw),
        "Content-Type": "application/json",
    }


class FakeRedis:
    def __init__(self):
        self.seen: set[str] = set()
        self.counters: dict[str, int] = {}

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.seen:
            return None
        self.seen.add(key)
        return True

    async def incr(self, key):
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]

    async def expire(self, key, ttl):
        return True


@pytest.fixture
async def api(monkeypatch):
    monkeypatch.setattr(settings, "IM_GATEWAY_ENABLED", True)
    monkeypatch.setattr(settings, "IM_ENCRYPTION_KEY", FERNET_KEY)
    monkeypatch.setattr(settings, "IM_MAX_BODY_BYTES", 1048576)
    monkeypatch.setattr(settings, "IM_RATE_LIMIT_PER_MINUTE", 1000)
    monkeypatch.setattr(settings, "IM_TIMESTAMP_TOLERANCE_SECONDS", 300)
    monkeypatch.setattr(settings, "FRONTEND_URL", "https://app.example.com")
    monkeypatch.setattr(settings, "IM_APPROVAL_LINK_BASE", "")
    crypto._memory_rate.clear()
    monkeypatch.setattr(crypto, "redis_client", FakeRedis())

    from app.core.database import get_db
    from app.core.security import get_current_user
    from app.main import app
    from app.services.audit_service import audit_service

    async def _noop_log_activity(**kwargs):
        return None

    monkeypatch.setattr(audit_service, "log_activity", _noop_log_activity)

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    # 绑定映射校验要求目标用户真实存在且属于渠道组织。
    async with factory() as db:
        from app.models.user import User

        db.add(
            User(
                id=42,
                username="mapped",
                email="mapped@example.com",
                hashed_password="h",
                organization_id=1,
                is_active=True,
            )
        )
        await db.commit()
    state = SimpleNamespace(user=_make_user(superuser=True))

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: state.user
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield SimpleNamespace(client=client, state=state, factory=factory)
    app.dependency_overrides.clear()
    await engine.dispose()


async def _create_channel(api, **overrides) -> dict:
    body = {
        "provider": "feishu",
        "name": "feishu-main",
        "app_id": "cli_1",
        "app_secret": "app-secret",
        "signing_secret": "encrypt-key",
        "verification_token": "verify-token",
        "enabled": True,
    }
    body.update(overrides)
    response = await api.client.post(f"{BASE}/channels", json=body)
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _seed_binding(api, channel_id: str, **overrides):
    body = {
        "external_tenant_id": "tenant-1",
        "external_chat_id": "chat-1",
        "external_user_id": "ou-1",
        "docmind_user_id": 42,
        "session_mode": "per_user",
    }
    body.update(overrides)
    return await api.client.post(f"{BASE}/channels/{channel_id}/bindings", json=body)


def _feishu_event_payload(event_id="evt-1", text="hello"):
    return {
        "header": {
            "event_id": event_id,
            "event_type": "im.message.receive_v1",
            "tenant_key": "tenant-1",
            "token": "verify-token",
        },
        "event": {
            "message": {
                "chat_id": "chat-1",
                "message_id": "msg-1",
                "message_type": "text",
                "content": json.dumps({"text": text}),
            },
            "sender": {"sender_id": {"open_id": "ou-1"}},
        },
    }


def _slack_event_payload(event_id="Ev1", *, channel_type="im"):
    return {
        "type": "event_callback",
        "event_id": event_id,
        "team_id": "T1",
        "event": {
            "type": "message" if channel_type == "im" else "app_mention",
            "channel_type": channel_type,
            "channel": "C1",
            "user": "U1",
            "text": "hello slack",
            "ts": "123.456",
        },
    }


# ── 管理面：CRUD/掩码/RBAC ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_channel_crud_masks_secrets_and_audits(api):
    channel = await _create_channel(api)
    assert channel["has_app_secret"] is True
    assert channel["has_signing_secret"] is True
    assert channel["has_verification_token"] is True
    serialized = json.dumps(channel)
    assert "app-secret" not in serialized
    assert "encrypt-key" not in serialized
    assert "cipher" not in serialized
    assert channel["webhook_url"].endswith(f"/api/v1/im/feishu/{channel['id']}/events")

    async with api.factory() as db:
        row = await db.get(IMChannelConfig, channel["id"])
        assert row.app_secret_encrypted != "app-secret"
        assert "app-secret" not in row.app_secret_encrypted

    listed = await api.client.get(f"{BASE}/channels")
    assert listed.status_code == 200
    assert len(listed.json()["data"]["items"]) == 1

    patched = await api.client.patch(f"{BASE}/channels/{channel['id']}", json={"name": "renamed"})
    assert patched.status_code == 200
    assert patched.json()["data"]["name"] == "renamed"

    rotated = await api.client.post(
        f"{BASE}/channels/{channel['id']}/rotate-secret",
        json={"signing_secret": "new-signing"},
    )
    assert rotated.status_code == 200
    assert rotated.json()["data"]["has_signing_secret"] is True
    assert "new-signing" not in rotated.text


@pytest.mark.asyncio
async def test_platform_admin_global_channel_health_masks_secrets(api):
    await _create_channel(api)
    async with api.factory() as db:
        db.add(
            IMChannelConfig(
                id="chan-other-org",
                organization_id=2,
                provider="slack",
                name="slack-other",
                app_id="client-2",
                app_secret_encrypted=crypto.encrypt_text("other-secret"),
                enabled=False,
            )
        )
        await db.commit()
    response = await api.client.get(f"{BASE}/channels")
    assert response.status_code == 200, response.text
    items = response.json()["data"]["items"]
    assert {item["organization_id"] for item in items} == {1, 2}
    assert "other-secret" not in response.text


@pytest.mark.asyncio
async def test_channel_admin_rbac_and_cross_org_404(api):
    channel = await _create_channel(api)
    api.state.user = _make_user(uid=9, org=1, superuser=False)
    forbidden = await api.client.get(f"{BASE}/channels")
    assert forbidden.status_code == 403

    api.state.user = _make_user(uid=10, org=2, superuser=False)
    hidden = await api.client.patch(f"{BASE}/channels/{channel['id']}", json={"name": "x"})
    assert hidden.status_code == 404


# ── 飞书：challenge/签名/幂等/重放/body 上限/限流 ────────────────────────


@pytest.mark.asyncio
async def test_feishu_url_challenge_plain_token(api):
    channel = await _create_channel(api)
    url = f"{BASE}/feishu/{channel['id']}/events"
    ok = await api.client.post(
        url, json={"type": "url_verification", "challenge": "abc", "token": "verify-token"}
    )
    assert ok.status_code == 200
    assert ok.json() == {"challenge": "abc"}

    bad = await api.client.post(
        url, json={"type": "url_verification", "challenge": "abc", "token": "wrong"}
    )
    assert bad.status_code == 401


@pytest.mark.asyncio
async def test_feishu_encrypted_challenge_and_event(api):
    channel = await _create_channel(api)
    url = f"{BASE}/feishu/{channel['id']}/events"
    challenge = {
        "type": "url_verification",
        "challenge": "c-1",
        "token": "verify-token",
    }
    raw = json.dumps({"encrypt": _feishu_encrypt("encrypt-key", challenge)}).encode()
    ok = await api.client.post(url, content=raw, headers=_feishu_headers("encrypt-key", raw))
    assert ok.status_code == 200
    assert ok.json() == {"challenge": "c-1"}

    bad = await api.client.post(
        url,
        content=raw,
        headers=_feishu_headers("encrypt-key", raw, nonce="bad", ts=123),
    )
    assert bad.status_code == 401

    # 合法事件 → 202；payload 只存密文。
    payload = _feishu_event_payload(text="机密客户问题")
    raw_event = json.dumps({"encrypt": _feishu_encrypt("encrypt-key", payload)}).encode()
    accepted = await api.client.post(
        url, content=raw_event, headers=_feishu_headers("encrypt-key", raw_event, nonce="n-evt")
    )
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["data"]["status"] == "received"

    async with api.factory() as db:
        row = (
            (await db.execute(select(IMInboundEvent).where(IMInboundEvent.event_id == "evt-1")))
            .scalars()
            .one()
        )
        assert row.organization_id == 1
        assert "机密客户问题" not in (row.payload_encrypted or "")
        assert "hello" not in (row.payload_encrypted or "")

    duplicate = await api.client.post(
        url,
        content=raw_event,
        headers=_feishu_headers("encrypt-key", raw_event, nonce="n-evt-2"),
    )
    assert duplicate.status_code == 202
    assert duplicate.json()["data"]["duplicate"] is True
    async with api.factory() as db:
        count = len((await db.execute(select(IMInboundEvent))).scalars().all())
    assert count == 1


@pytest.mark.asyncio
async def test_feishu_replay_nonce_rejected(api):
    channel = await _create_channel(api)
    url = f"{BASE}/feishu/{channel['id']}/events"
    payload = _feishu_event_payload(event_id="evt-replay")
    raw = json.dumps({"encrypt": _feishu_encrypt("encrypt-key", payload)}).encode()
    headers = _feishu_headers("encrypt-key", raw, nonce="same-nonce")
    first = await api.client.post(url, content=raw, headers=headers)
    assert first.status_code == 202
    second = await api.client.post(url, content=raw, headers=headers)
    assert second.status_code == 401


@pytest.mark.asyncio
async def test_feishu_old_timestamp_rejected(api):
    channel = await _create_channel(api)
    url = f"{BASE}/feishu/{channel['id']}/events"
    payload = _feishu_event_payload()
    raw = json.dumps({"encrypt": _feishu_encrypt("encrypt-key", payload)}).encode()
    old = int(time.time()) - 301
    response = await api.client.post(
        url, content=raw, headers=_feishu_headers("encrypt-key", raw, nonce="n-old", ts=old)
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_unknown_or_disabled_channel_404(api):
    channel = await _create_channel(api)
    missing = await api.client.post(f"{BASE}/feishu/not-a-channel/events", json={"challenge": "x"})
    assert missing.status_code == 404
    await api.client.patch(f"{BASE}/channels/{channel['id']}", json={"enabled": False})
    disabled = await api.client.post(
        f"{BASE}/feishu/{channel['id']}/events", json={"challenge": "x"}
    )
    assert disabled.status_code == 404


@pytest.mark.asyncio
async def test_body_limit_and_rate_limit(api, monkeypatch):
    channel = await _create_channel(api)
    url = f"{BASE}/feishu/{channel['id']}/events"
    monkeypatch.setattr(settings, "IM_MAX_BODY_BYTES", 10)
    big = await api.client.post(url, content=b"x" * 100)
    assert big.status_code == 413

    monkeypatch.setattr(settings, "IM_MAX_BODY_BYTES", 1048576)
    monkeypatch.setattr(settings, "IM_RATE_LIMIT_PER_MINUTE", 1)
    crypto._memory_rate.clear()
    crypto.redis_client.counters.clear()
    first = await api.client.post(
        url, json={"type": "url_verification", "challenge": "a", "token": "verify-token"}
    )
    assert first.status_code == 200
    second = await api.client.post(
        url, json={"type": "url_verification", "challenge": "b", "token": "verify-token"}
    )
    assert second.status_code == 429
    assert second.headers.get("Retry-After")


# ── 钉钉 ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_dingtalk_encrypted_challenge_and_signed_message(api):
    channel = await _create_channel(
        api,
        provider="dingtalk",
        name="ding-main",
        app_id="ding-app-key",
        app_secret="ding-app-secret",
        signing_secret="ding-callback-token",
        verification_token=DING_ENCODING_AES_KEY,
    )
    url = f"{BASE}/dingtalk/{channel['id']}/events"
    encrypted = _dingtalk_event_encrypt({"EventType": "check_url"})
    ts = str(int(time.time()))
    nonce = "n" * 16
    signature = _dingtalk_event_sig("ding-callback-token", ts, nonce, encrypted)
    ok = await api.client.post(
        url,
        params={"signature": signature, "timestamp": ts, "nonce": nonce},
        content=json.dumps({"encrypt": encrypted}).encode(),
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert set(body) == {"msg_signature", "timeStamp", "nonce", "encrypt"}
    assert _dingtalk_event_decrypt(body["encrypt"]) == "success"
    assert body["msg_signature"] == _dingtalk_event_sig(
        "ding-callback-token", body["timeStamp"], body["nonce"], body["encrypt"]
    )

    bad = await api.client.post(
        url,
        params={"signature": "bad", "timestamp": ts, "nonce": nonce},
        content=json.dumps({"encrypt": encrypted}).encode(),
    )
    assert bad.status_code == 401

    message = {
        "msgtype": "text",
        "text": {"content": "钉钉提问"},
        "msgId": "msg-d1",
        "conversationId": "cid-1",
        "senderStaffId": "staff-1",
        "conversationCorpId": "corp-1",
        "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=x",
    }
    raw_msg = json.dumps(message).encode()
    accepted = await api.client.post(
        url, content=raw_msg, headers=_dingtalk_headers("ding-callback-token")
    )
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["data"]["status"] == "received"


# ── Slack ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_slack_url_verification_and_signed_event(api):
    channel = await _create_channel(
        api,
        provider="slack",
        name="slack-main",
        app_id="client-1",
        app_secret="xoxb-token",
        signing_secret="slack-signing",
        verification_token="slack-verify",
    )
    url = f"{BASE}/slack/{channel['id']}/events"
    challenge = {"type": "url_verification", "challenge": "slack-c", "token": "slack-verify"}
    raw = json.dumps(challenge).encode()
    ok = await api.client.post(url, content=raw, headers=_slack_headers("slack-signing", raw))
    assert ok.status_code == 200
    assert ok.json() == {"challenge": "slack-c"}

    bad = await api.client.post(
        url,
        content=raw,
        headers={"X-Slack-Request-Timestamp": str(int(time.time())), "X-Slack-Signature": "v0=bad"},
    )
    assert bad.status_code == 401

    event = _slack_event_payload("Ev-1")
    raw_event = json.dumps(event).encode()
    accepted = await api.client.post(
        url, content=raw_event, headers=_slack_headers("slack-signing", raw_event)
    )
    assert accepted.status_code == 202, accepted.text
    duplicate = await api.client.post(
        url, content=raw_event, headers=_slack_headers("slack-signing", raw_event)
    )
    assert duplicate.status_code == 202
    assert duplicate.json()["data"]["duplicate"] is True


# ── 绑定/RBAC/跨组织 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_binding_crud_and_cross_org_mapping_rejected(api):
    channel = await _create_channel(api)
    created = await _seed_binding(api, channel["id"])
    assert created.status_code == 200, created.text
    binding_id = created.json()["data"]["id"]

    listed = await api.client.get(f"{BASE}/channels/{channel['id']}/bindings")
    assert listed.status_code == 200
    assert listed.json()["data"]["items"][0]["docmind_user_id"] == 42

    # 跨组织映射：目标用户不属于渠道组织 → 403。
    async with api.factory() as db:
        from app.models.user import User

        db.add(
            User(
                id=77,
                username="other-org",
                email="o@example.com",
                hashed_password="h",
                organization_id=2,
                is_active=True,
            )
        )
        await db.commit()
    rejected = await _seed_binding(api, channel["id"], external_user_id="ou-2", docmind_user_id=77)
    assert rejected.status_code == 403

    unmapped = await api.client.patch(
        f"{BASE}/bindings/{binding_id}", json={"docmind_user_id": None}
    )
    assert unmapped.status_code == 200
    assert unmapped.json()["data"]["docmind_user_id"] is None

    deleted = await api.client.delete(f"{BASE}/bindings/{binding_id}")
    assert deleted.status_code == 200


@pytest.mark.asyncio
async def test_events_list_never_returns_payload_or_reply_text(api):
    channel = await _create_channel(api)
    url = f"{BASE}/feishu/{channel['id']}/events"
    payload = _feishu_event_payload(text="secret question")
    raw = json.dumps({"encrypt": _feishu_encrypt("encrypt-key", payload)}).encode()
    await api.client.post(
        url, content=raw, headers=_feishu_headers("encrypt-key", raw, nonce="n-list")
    )
    listed = await api.client.get(f"{BASE}/channels/{channel['id']}/events")
    assert listed.status_code == 200
    item = listed.json()["data"]["items"][0]
    serialized = json.dumps(item)
    assert "secret question" not in serialized
    assert "payload_encrypted" not in serialized
    assert "reply_text" not in serialized
    assert item["status"] == "received"


# ── Slack 审批交互回调：验签 + 绑定 + CAS ───────────────────────────────


def _interactivity_body(
    *,
    user="U1",
    team="T1",
    channel="C1",
    task="task-1",
    action="docmind_approve",
    approval_id="fp-1",
):
    payload = {
        "type": "block_actions",
        "user": {"id": user},
        "team": {"id": team},
        "channel": {"id": channel},
        "response_url": "https://hooks.slack.com/actions/x",
        "actions": [
            {
                "action_id": action,
                "value": json.dumps({"task_id": task, "approval_id": approval_id}),
            }
        ],
    }
    from urllib.parse import urlencode

    return urlencode({"payload": json.dumps(payload)}).encode()


async def _slack_interaction_fixture(api):
    channel = await _create_channel(
        api,
        provider="slack",
        name="slack-main",
        app_id="client-1",
        app_secret="xoxb-token",
        signing_secret="slack-signing",
        verification_token=None,
    )
    binding = await _seed_binding(
        api,
        channel["id"],
        external_tenant_id="T1",
        external_chat_id="C1",
        external_user_id="U1",
        docmind_user_id=42,
    )
    assert binding.status_code == 200, binding.text
    return channel


async def _no_runtime_lease(_task_id: str) -> bool:
    """queue 模式测试：Redis 不可用时 lease_exists fail-closed；这里明确无租约。"""
    return False


@pytest.mark.asyncio
async def test_slack_interaction_valid_signed_decision_uses_cas(api, monkeypatch):
    channel = await _slack_interaction_fixture(api)
    calls: list[dict] = []
    enqueued: list[dict] = []
    task = SimpleNamespace(id="task-1", status="running")
    snapshot = {"session_id": "session-1"}

    async def fake_apply(**kwargs):
        calls.append(kwargs)
        return (task, snapshot, {"decision": kwargs["decision"]})

    async def fake_arm(task_obj, payload, *, claim_kind, request_id=None):
        enqueued.append(
            {
                "task": task_obj,
                "payload": payload,
                "claim_kind": claim_kind,
                "request_id": request_id,
            }
        )
        return "entry-1"

    import app.agent.checkpoint as checkpoint_mod
    import app.agent.runtime.queue_resume as queue_resume_mod

    monkeypatch.setattr(checkpoint_mod, "apply_approval_decision", fake_apply)
    monkeypatch.setattr(queue_resume_mod, "arm_continuation", fake_arm)
    import app.api.v1.endpoints.im_gateway as endpoint_mod

    monkeypatch.setattr(endpoint_mod, "runtime_mode", lambda: "queue")
    monkeypatch.setattr(endpoint_mod.runtime_store, "lease_exists", _no_runtime_lease)
    raw = _interactivity_body()
    response = await api.client.post(
        f"{BASE}/slack/{channel['id']}/interactions",
        content=raw,
        headers=_slack_headers("slack-signing", raw),
    )
    assert response.status_code == 200, response.text
    assert calls and calls[0]["user_id"] == 42
    assert calls[0]["organization_id"] == 1
    assert calls[0]["decision"] == "approve"
    assert calls[0]["approval_id"] == "fp-1"
    assert calls[0]["queue_resume"] is True
    # queue 模式必须真正入队 approval_resume，否则任务 CAS 到 RUNNING 后悬空。
    assert len(enqueued) == 1
    assert enqueued[0]["task"] is task
    assert enqueued[0]["payload"] == snapshot
    assert enqueued[0]["claim_kind"] == "approval_resume"


@pytest.mark.asyncio
async def test_slack_interaction_queue_mode_lease_busy_is_409(api, monkeypatch):
    """queue 模式 worker 仍持租约：审批先 409，不得 CAS 后再被 lease-busy 吞掉。"""
    channel = await _slack_interaction_fixture(api)
    calls: list[dict] = []

    async def fake_apply(**kwargs):  # pragma: no cover - 不应被调用
        calls.append(kwargs)

    async def _lease_held(_task_id: str) -> bool:
        return True

    import app.agent.checkpoint as checkpoint_mod
    import app.api.v1.endpoints.im_gateway as endpoint_mod

    monkeypatch.setattr(checkpoint_mod, "apply_approval_decision", fake_apply)
    monkeypatch.setattr(endpoint_mod, "runtime_mode", lambda: "queue")
    monkeypatch.setattr(endpoint_mod.runtime_store, "lease_exists", _lease_held)
    raw = _interactivity_body()
    response = await api.client.post(
        f"{BASE}/slack/{channel['id']}/interactions",
        content=raw,
        headers=_slack_headers("slack-signing", raw),
    )
    assert response.status_code == 409, response.text
    assert response.json()["error_code"] == "TASK_BUSY"
    assert calls == []


@pytest.mark.asyncio
async def test_slack_interaction_queue_enqueue_failure_is_503(api, monkeypatch):
    channel = await _slack_interaction_fixture(api)
    import app.agent.checkpoint as checkpoint_mod
    import app.agent.runtime.queue_resume as queue_resume_mod
    import app.agent.runtime.store as runtime_store
    import app.api.v1.endpoints.im_gateway as endpoint_mod

    async def fake_apply(**kwargs):
        return (SimpleNamespace(id="task-1"), {}, {"decision": "approve"})

    async def fake_arm(*args, **kwargs):
        raise runtime_store.RuntimeUnavailable("redis down")

    monkeypatch.setattr(checkpoint_mod, "apply_approval_decision", fake_apply)
    monkeypatch.setattr(queue_resume_mod, "arm_continuation", fake_arm)
    monkeypatch.setattr(endpoint_mod, "runtime_mode", lambda: "queue")
    monkeypatch.setattr(endpoint_mod.runtime_store, "lease_exists", _no_runtime_lease)
    raw = _interactivity_body()
    response = await api.client.post(
        f"{BASE}/slack/{channel['id']}/interactions",
        content=raw,
        headers=_slack_headers("slack-signing", raw),
    )
    assert response.status_code == 503, response.text


@pytest.mark.asyncio
async def test_slack_interaction_bad_signature_never_touches_cas(api, monkeypatch):
    channel = await _slack_interaction_fixture(api)
    calls: list[dict] = []

    async def fake_apply(**kwargs):  # pragma: no cover - 不应被调用
        calls.append(kwargs)

    import app.agent.checkpoint as checkpoint_mod
    import app.agent.runtime.queue_resume as queue_resume_mod
    import app.api.v1.endpoints.im_gateway as endpoint_mod

    monkeypatch.setattr(checkpoint_mod, "apply_approval_decision", fake_apply)

    async def fake_arm(*args, **kwargs):  # pragma: no cover - 正常验签失败不会走到
        return "entry"

    monkeypatch.setattr(queue_resume_mod, "arm_continuation", fake_arm)
    monkeypatch.setattr(endpoint_mod, "runtime_mode", lambda: "queue")
    monkeypatch.setattr(endpoint_mod.runtime_store, "lease_exists", _no_runtime_lease)
    raw = _interactivity_body()
    response = await api.client.post(
        f"{BASE}/slack/{channel['id']}/interactions",
        content=raw,
        headers={
            "X-Slack-Request-Timestamp": str(int(time.time())),
            "X-Slack-Signature": "v0=deadbeef",
        },
    )
    assert response.status_code == 401
    assert calls == []


@pytest.mark.asyncio
async def test_slack_interaction_unmapped_user_403(api, monkeypatch):
    channel = await _slack_interaction_fixture(api)
    calls: list[dict] = []

    async def fake_apply(**kwargs):  # pragma: no cover
        calls.append(kwargs)

    import app.agent.checkpoint as checkpoint_mod

    monkeypatch.setattr(checkpoint_mod, "apply_approval_decision", fake_apply)
    raw = _interactivity_body(user="U-unmapped")
    response = await api.client.post(
        f"{BASE}/slack/{channel['id']}/interactions",
        content=raw,
        headers=_slack_headers("slack-signing", raw),
    )
    assert response.status_code == 403
    assert calls == []


@pytest.mark.asyncio
async def test_slack_interaction_duplicate_decision_409(api, monkeypatch):
    channel = await _slack_interaction_fixture(api)

    async def fake_apply(**kwargs):
        raise TaskBusyError("任务正在被另一个恢复请求处理")

    import app.agent.checkpoint as checkpoint_mod

    monkeypatch.setattr(checkpoint_mod, "apply_approval_decision", fake_apply)
    raw = _interactivity_body()
    response = await api.client.post(
        f"{BASE}/slack/{channel['id']}/interactions",
        content=raw,
        headers=_slack_headers("slack-signing", raw),
    )
    assert response.status_code == 409


# ── 加密 provider 端到端（归一化落库 → worker 解密 → 绑定 → 回复）────────


@pytest.mark.asyncio
async def test_feishu_encrypted_event_end_to_end_mapped(api):
    channel = await _create_channel(api)
    binding = await _seed_binding(api, channel["id"])
    assert binding.status_code == 200, binding.text
    payload = _feishu_event_payload(event_id="evt-e2e", text="加密端到端问题")
    raw = json.dumps({"encrypt": _feishu_encrypt("encrypt-key", payload)}).encode()
    response = await api.client.post(
        f"{BASE}/feishu/{channel['id']}/events",
        content=raw,
        headers=_feishu_headers("encrypt-key", raw, nonce="n-e2e"),
    )
    assert response.status_code == 202, response.text

    from app.services.im_gateway.service import im_gateway_service

    agent = ApiFakeAgent()
    sender = ApiFakeSender()
    assert (
        await im_gateway_service.poll_once(
            session_factory=api.factory, agent_service=agent, sender=sender
        )
        == 1
    )
    assert len(agent.calls) == 1
    assert agent.calls[0]["user_id"] == 42
    assert agent.calls[0]["organization_id"] == 1
    # 批次七十：IM 正文是不可信外部输入，Agent 收到的是 spotlight 包裹后的
    # 问题；提取内部原文断言，而不是与裸问题做等值比较。
    query = agent.calls[0]["query"]
    assert '<untrusted source="im"' in query
    assert "加密端到端问题" in query
    assert "不可信消息" in query
    assert agent.calls[0]["session_id"]
    assert (
        await im_gateway_service.poll_once(
            session_factory=api.factory, agent_service=agent, sender=sender
        )
        == 1
    )
    assert len(sender.calls) == 1
    assert sender.calls[0]["text"] == "这是最终回答"
    async with api.factory() as db:
        event = (
            (await db.execute(select(IMInboundEvent).where(IMInboundEvent.event_id == "evt-e2e")))
            .scalars()
            .one()
        )
    assert event.status == "succeeded"
    assert event.binding_status == "mapped"
    assert event.payload_encrypted is None


@pytest.mark.asyncio
async def test_dingtalk_encrypted_event_end_to_end_mapped(api):
    channel = await _create_channel(
        api,
        provider="dingtalk",
        name="ding-e2e",
        app_id="ding-app-key",
        app_secret="ding-app-secret",
        signing_secret="ding-callback-token",
        verification_token=DING_ENCODING_AES_KEY,
    )
    binding = await _seed_binding(
        api,
        channel["id"],
        external_tenant_id="corp-1",
        external_chat_id="cid-1",
        external_user_id="staff-1",
    )
    assert binding.status_code == 200, binding.text
    message = {
        "msgtype": "text",
        "text": {"content": "钉钉加密问题"},
        "msgId": "msg-e2e",
        "conversationId": "cid-1",
        "senderStaffId": "staff-1",
        "conversationCorpId": "corp-1",
        "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=x",
    }
    encrypted = _dingtalk_event_encrypt(message)
    ts = str(int(time.time()))
    nonce = "n" * 16
    signature = _dingtalk_event_sig("ding-callback-token", ts, nonce, encrypted)
    response = await api.client.post(
        f"{BASE}/dingtalk/{channel['id']}/events",
        params={"signature": signature, "timestamp": ts, "nonce": nonce},
        content=json.dumps({"encrypt": encrypted}).encode(),
    )
    assert response.status_code == 202, response.text

    from app.services.im_gateway.service import im_gateway_service

    agent = ApiFakeAgent()
    sender = ApiFakeSender()
    await im_gateway_service.poll_once(
        session_factory=api.factory, agent_service=agent, sender=sender
    )
    assert agent.calls and agent.calls[0]["user_id"] == 42
    query = agent.calls[0]["query"]
    assert '<untrusted source="im"' in query
    assert "钉钉加密问题" in query
    assert "不可信消息" in query
    await im_gateway_service.poll_once(
        session_factory=api.factory, agent_service=agent, sender=sender
    )
    assert sender.calls and sender.calls[0]["text"] == "这是最终回答"
    assert (
        sender.calls[0]["context"]["session_webhook"]
        == "https://oapi.dingtalk.com/robot/sendBySession?session=x"
    )


# ── 飞书认证密钥强制 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_feishu_channel_requires_shared_secret_and_rejects_unsigned(api):
    response = await api.client.post(
        f"{BASE}/channels",
        json={
            "provider": "feishu",
            "name": "no-secrets",
            "app_id": "cli_x",
            "app_secret": "app-secret",
            "enabled": True,
        },
    )
    assert response.status_code == 400, response.text

    channel = await _create_channel(api)
    cleared = await api.client.patch(
        f"{BASE}/channels/{channel['id']}",
        json={"signing_secret": "", "verification_token": ""},
    )
    assert cleared.status_code == 400, cleared.text
    rotated = await api.client.post(
        f"{BASE}/channels/{channel['id']}/rotate-secret",
        json={"signing_secret": "", "verification_token": ""},
    )
    assert rotated.status_code == 400, rotated.text

    signing_only = await _create_channel(api, name="feishu-signing-only", verification_token=None)
    raw = json.dumps(_feishu_event_payload(event_id="evt-unsigned")).encode()
    unsigned = await api.client.post(f"{BASE}/feishu/{signing_only['id']}/events", content=raw)
    assert unsigned.status_code == 401, unsigned.text

    token_only = await _create_channel(
        api, name="feishu-token-only", signing_secret=None, verification_token="verify-token"
    )
    token_auth = await api.client.post(
        f"{BASE}/feishu/{token_only['id']}/events",
        content=raw,
    )
    assert token_auth.status_code == 202, token_auth.text


# ── 批次六十一：IM 入口组织预算闸门 ────────────────────────────────────────


async def _seed_org_quota(api, *, monthly_token_quota=1, tokens=5):
    from datetime import UTC, datetime

    from app.models.organization_settings import OrganizationSettings
    from app.models.token_usage import TokenUsageRecord

    async with api.factory() as db:
        db.add(OrganizationSettings(organization_id=1, monthly_token_quota=monthly_token_quota))
        db.add(
            TokenUsageRecord(
                user_id=42,
                organization_id=1,
                model="m",
                source="rag_chat",
                input_tokens=tokens,
                output_tokens=0,
                created_at=datetime.now(UTC),
            )
        )
        await db.commit()


@pytest.mark.asyncio
async def test_im_inbound_blocked_by_org_quota_before_agent(api):
    channel = await _create_channel(api)
    binding = await _seed_binding(api, channel["id"])
    assert binding.status_code == 200, binding.text
    await _seed_org_quota(api)

    payload = _feishu_event_payload(event_id="evt-quota", text="超限问题")
    raw = json.dumps({"encrypt": _feishu_encrypt("encrypt-key", payload)}).encode()
    response = await api.client.post(
        f"{BASE}/feishu/{channel['id']}/events",
        content=raw,
        headers=_feishu_headers("encrypt-key", raw, nonce="n-quota"),
    )
    assert response.status_code == 202, response.text

    from app.services.im_gateway.service import im_gateway_service

    agent = ApiFakeAgent()
    sender = ApiFakeSender()
    await im_gateway_service.poll_once(
        session_factory=api.factory, agent_service=agent, sender=sender
    )
    assert agent.calls == [], "配额拒绝必须先于 Agent/LLM 调用"
    await im_gateway_service.poll_once(
        session_factory=api.factory, agent_service=agent, sender=sender
    )
    assert sender.calls and "配额" in sender.calls[0]["text"]
    assert "5" not in sender.calls[0]["text"], "IM 回复不得回显组织用量"
    async with api.factory() as db:
        event = (
            (await db.execute(select(IMInboundEvent).where(IMInboundEvent.event_id == "evt-quota")))
            .scalars()
            .one()
        )
    # 成功发送后 last_error_code 会被清空；终态回复类型仍如实标记 error。
    assert event.reply_kind == "error"


@pytest.mark.asyncio
async def test_im_approval_resume_blocked_by_quota_marks_failed(api, monkeypatch):
    from datetime import UTC, datetime

    from app.agent import checkpoint
    from app.agent.service import AgentService
    from app.api.v1.endpoints import im_gateway as im_gateway_endpoint
    from app.models.agent_task import AgentTask, TaskStatus

    await _seed_org_quota(api)
    async with api.factory() as db:
        db.add(
            AgentTask(
                id="task-im-quota",
                user_id=42,
                organization_id=1,
                query="审批续跑",
                status=TaskStatus.RUNNING,
                created_at=datetime.now(UTC),
            )
        )
        await db.commit()

    monkeypatch.setattr(im_gateway_endpoint, "AsyncSessionLocal", api.factory)
    monkeypatch.setattr(checkpoint, "AsyncSessionLocal", api.factory)
    import app.agent.tool_ledger as tool_ledger

    monkeypatch.setattr(tool_ledger, "AsyncSessionLocal", api.factory)

    async def _no_resume(*_args, **_kwargs):
        raise AssertionError("quota must block before resume_chat")

    monkeypatch.setattr(AgentService, "resume_chat", _no_resume)
    sent: list[dict] = []

    async def _fake_send(self, **kwargs):
        sent.append(kwargs)

    monkeypatch.setattr(im_gateway_endpoint.IMReplySender, "send", _fake_send)

    await im_gateway_endpoint.resume_after_im_approval(
        "task-im-quota", 42, "https://response.example/hook"
    )
    assert sent and "配额" in sent[0]["text"]
    async with api.factory() as db:
        row = await db.get(AgentTask, "task-im-quota")
    assert row.status == TaskStatus.FAILED
    assert row.last_error_type == "org_quota_exceeded"
