"""组织出站 Webhook API（批次四十）：门控/权限/CRUD/secret 一次性/审计/测试发送。

覆盖：

- ``OUTBOUND_WEBHOOKS_ENABLED=false`` → 整个子路由 404（先于请求体校验）；
- 组织管理员 + VIEW/UPDATE_ORGANIZATION；成员非管理员 403；跨组织 404；
- 创建/轮换响应含一次 secret，GET/PATCH 永不含 secret 或密文；
- 名称唯一、事件闭集、URL SSRF 校验（私网/元数据/非法 scheme）→ 422；
- 审计创建/更新/删除/轮换/测试且不含 secret；
- ``POST /test`` 同步返回状态码/耗时，不写投递行；被安全校验拒绝 → 422。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.models.outbound_webhook import OutboundWebhookDelivery
from app.services import outbound_webhook_service as svc

ORGS = "/api/v1/organizations"


def _url(org: int = 1) -> str:
    return f"{ORGS}/{org}/outbound-webhooks"


def _item_url(endpoint_id: int, org: int = 1) -> str:
    return f"{_url(org)}/{endpoint_id}"


def _as(api, uid: int, org: int, *, superuser: bool = False):
    api.state.user = SimpleNamespace(
        id=uid,
        username=f"user{uid}",
        organization_id=org,
        is_superuser=superuser,
        is_active=True,
        role="user",
    )


async def _create(
    api, *, org: int = 1, name: str = "hook", url: str = "http://127.0.0.1:9/hook", **extra
):
    payload = {"name": name, "url": url, **extra}
    return await api.client.post(_url(org), json=payload)


# ── 门控与权限 ───────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_gate_disabled_404_before_body_validation(webhook_api, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "OUTBOUND_WEBHOOKS_ENABLED", False)
    _as(webhook_api, 10, 1)
    assert (await webhook_api.client.get(_url(1))).status_code == 404
    response = await webhook_api.client.post(
        _url(1), content=b'{"name": ', headers={"content-type": "application/json"}
    )
    assert response.status_code == 404
    # 畸形/非数字组织段：关闭时同样必须在路由/请求体校验之前 404，
    # 不能因 organization_id 解析失败先返回 422 而泄露端点形状。
    for org_segment in ("abc", "+1"):
        base = f"{ORGS}/{org_segment}/outbound-webhooks"
        assert (await webhook_api.client.get(base)).status_code == 404, org_segment
        malformed = await webhook_api.client.post(
            base, content=b'{"name": ', headers={"content-type": "application/json"}
        )
        assert malformed.status_code == 404, org_segment


@pytest.mark.asyncio
async def test_member_403_and_cross_org_404(webhook_api):
    _as(webhook_api, 10, 1)
    created = await _create(webhook_api)
    assert created.status_code == 201, created.text
    endpoint_id = created.json()["id"]

    # 本组织普通成员：403（是成员但非管理员）。
    _as(webhook_api, 11, 1)
    assert (await webhook_api.client.get(_url(1))).status_code == 403
    # 跨组织成员：404（不泄露组织/端点存在性）。
    _as(webhook_api, 20, 2)
    assert (await webhook_api.client.get(_url(1))).status_code == 404
    assert (
        await webhook_api.client.patch(_item_url(endpoint_id, 1), json={"enabled": False})
    ).status_code == 404
    assert (await webhook_api.client.delete(_item_url(endpoint_id, 1))).status_code == 404
    assert (
        await webhook_api.client.post(f"{_item_url(endpoint_id, 1)}/rotate-secret")
    ).status_code == 404
    assert (await webhook_api.client.post(f"{_item_url(endpoint_id, 1)}/test")).status_code == 404
    # 不存在的组织：404。
    _as(webhook_api, 99, 1, superuser=True)
    assert (await webhook_api.client.get(_url(999))).status_code == 404


# ── CRUD + secret 一次性 ─────────────────────────────────────────────
@pytest.mark.asyncio
async def test_create_list_update_delete_and_secret_not_leaked(webhook_api):
    _as(webhook_api, 10, 1)
    created = await _create(webhook_api, name="生产告警")
    assert created.status_code == 201, created.text
    body = created.json()
    secret = body["secret"]
    assert secret and len(secret) >= 32
    assert body["events"] == ["connector.sync_failed"]
    assert body["enabled"] is True
    endpoint_id = body["id"]

    # 列表：不含 secret/密文/payload。
    listed = await webhook_api.client.get(_url(1))
    assert listed.status_code == 200
    assert secret not in listed.text
    assert "secret" not in listed.text
    assert "secret_encrypted" not in listed.text
    items = listed.json()["items"]
    assert len(items) == 1 and items[0]["id"] == endpoint_id
    assert items[0]["last_delivery_status"] is None

    # 更新：只回显字段，不含 secret。
    patched = await webhook_api.client.patch(
        _item_url(endpoint_id), json={"enabled": False, "name": "生产告警2"}
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["enabled"] is False
    assert secret not in patched.text and "secret" not in patched.text

    # 轮换：新 secret 只出现一次；列表仍无 secret。
    rotated = await webhook_api.client.post(f"{_item_url(endpoint_id)}/rotate-secret")
    assert rotated.status_code == 200, rotated.text
    new_secret = rotated.json()["secret"]
    assert new_secret and new_secret != secret
    assert secret not in rotated.text
    listed2 = await webhook_api.client.get(_url(1))
    assert new_secret not in listed2.text and "secret" not in listed2.text

    # 删除：幂等 404 + 列表清空。
    assert (await webhook_api.client.delete(_item_url(endpoint_id))).status_code == 200
    assert (await webhook_api.client.delete(_item_url(endpoint_id))).status_code == 404
    assert (await webhook_api.client.get(_url(1))).json()["items"] == []

    # 审计：创建/更新/轮换/删除各一次，detail 不含 secret。
    actions = [call.kwargs["action"] for call in webhook_api.audit.await_args_list]
    for action in (
        "outbound_webhook_create",
        "outbound_webhook_update",
        "outbound_webhook_rotate_secret",
        "outbound_webhook_delete",
    ):
        assert action in actions
    for call in webhook_api.audit.await_args_list:
        detail = str(call.kwargs.get("detail") or "")
        assert secret not in detail and new_secret not in detail
        assert "secret_encrypted" not in detail


# ── 校验矩阵 ─────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_validation_errors(webhook_api, monkeypatch):
    from app.core.config import settings

    _as(webhook_api, 10, 1)
    ok = await _create(webhook_api, name="dup")
    assert ok.status_code == 201

    duplicate = await _create(webhook_api, name="dup")
    assert duplicate.status_code == 422
    assert duplicate.json()["detail"] == "name_conflict"

    invalid_event = await _create(webhook_api, name="events", events=["connector.sync_succeeded"])
    assert invalid_event.status_code == 422

    monkeypatch.setattr(settings, "OUTBOUND_WEBHOOK_ALLOW_PRIVATE", False)
    blocked = await _create(webhook_api, name="metadata", url="http://169.254.169.254/hook")
    assert blocked.status_code == 422
    monkeypatch.setattr(settings, "OUTBOUND_WEBHOOK_ALLOW_PRIVATE", True)

    bad_scheme = await _create(webhook_api, name="ftp", url="ftp://example.com/hook")
    assert bad_scheme.status_code == 422

    userinfo = await _create(webhook_api, name="userinfo", url="https://user:pass@example.com/hook")
    assert userinfo.status_code == 422

    too_long = await _create(webhook_api, name="x" * 101)
    assert too_long.status_code == 422

    empty_patch = await webhook_api.client.patch(_item_url(ok.json()["id"]), json={})
    assert empty_patch.status_code == 422

    missing = await webhook_api.client.patch(_item_url(99999), json={"enabled": True})
    assert missing.status_code == 404  # 不存在/跨组织统一 404，不泄露存在性

    # 不存在端点：DELETE / rotate / test 均 404。
    assert (await webhook_api.client.delete(_item_url(99999))).status_code == 404
    assert (await webhook_api.client.post(f"{_item_url(99999)}/rotate-secret")).status_code == 404
    assert (await webhook_api.client.post(f"{_item_url(99999)}/test")).status_code == 404


# ── 事件多选 / 旧端点兼容（批次四十四）──────────────────────────────
@pytest.mark.asyncio
async def test_events_support_document_failure_and_legacy_default(webhook_api):
    _as(webhook_api, 10, 1)

    # 新事件：文档处理失败可单独订阅，也可与连接器事件多选。
    doc_only = await _create(
        webhook_api, name="doc-only", events=["document.processing_failed"]
    )
    assert doc_only.status_code == 201, doc_only.text
    assert doc_only.json()["events"] == ["document.processing_failed"]

    both = await _create(
        webhook_api,
        name="both",
        events=["connector.sync_failed", "document.processing_failed"],
    )
    assert both.status_code == 201, both.text
    assert both.json()["events"] == ["connector.sync_failed", "document.processing_failed"]

    # 不传 events 的旧请求/旧数据仍按 connector.sync_failed 兼容。
    legacy = await _create(webhook_api, name="legacy")
    assert legacy.status_code == 201, legacy.text
    assert legacy.json()["events"] == ["connector.sync_failed"]

    # PATCH 也支持新事件闭集；未知事件仍 422。
    patched = await webhook_api.client.patch(
        _item_url(doc_only.json()["id"]),
        json={"events": ["connector.sync_failed", "document.processing_failed"]},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["events"] == [
        "connector.sync_failed",
        "document.processing_failed",
    ]
    unknown = await webhook_api.client.patch(
        _item_url(doc_only.json()["id"]),
        json={"events": ["document.processing_failed", "document.processing_succeeded"]},
    )
    assert unknown.status_code == 422


@pytest.mark.asyncio
async def test_test_send_returns_status_latency_and_queues_nothing(webhook_api, monkeypatch):
    _as(webhook_api, 10, 1)
    created = await _create(webhook_api)
    endpoint_id = created.json()["id"]
    calls: list[tuple] = []

    async def fake_send(self, url, secret, payload, **kwargs):
        calls.append((url, secret, payload))
        return svc.SendOutcome(True, False, 204, 15, None)

    monkeypatch.setattr(svc.OutboundWebhookSender, "send", fake_send)
    response = await webhook_api.client.post(f"{_item_url(endpoint_id)}/test")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {"success": True, "status_code": 204, "latency_ms": 15, "error": None}
    assert len(calls) == 1
    assert calls[0][1] == created.json()["secret"]  # 服务端解密后用于签名

    async with webhook_api.factory() as db:
        deliveries = (await db.execute(select(OutboundWebhookDelivery))).scalars().all()
    assert deliveries == []  # 测试发送不进入重试队列

    audit_actions = [call.kwargs["action"] for call in webhook_api.audit.await_args_list]
    assert "outbound_webhook_test" in audit_actions
    for call in webhook_api.audit.await_args_list:
        assert created.json()["secret"] not in str(call.kwargs.get("detail") or "")


@pytest.mark.asyncio
async def test_test_send_blocked_url_is_422(webhook_api, monkeypatch):
    from app.core.config import settings

    _as(webhook_api, 10, 1)
    created = await _create(webhook_api)  # 创建时 allow_private=true
    endpoint_id = created.json()["id"]
    # 发送时收紧为生产口径：私网目标必须 422，且绝不发起请求。
    monkeypatch.setattr(settings, "OUTBOUND_WEBHOOK_ALLOW_PRIVATE", False)
    response = await webhook_api.client.post(f"{_item_url(endpoint_id)}/test")
    assert response.status_code == 422
    assert response.json()["detail"] == "blocked_url"
