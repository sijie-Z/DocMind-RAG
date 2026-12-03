"""出站 Webhook 投递历史与手动重发 API（批次四十二）。

覆盖：

- 门控 ``OUTBOUND_WEBHOOKS_ENABLED=false`` → 404；组织管理员 + VIEW/UPDATE
  权限；成员 403；跨组织/不存在 404；
- 列表：created_at desc、limit 默认 20/上限 50/下限 1、status 闭集过滤、
  空列表；响应绝不含 payload/secret/目标 URL；
- 重发：仅 failed/terminal；新建 pending（attempts=0、next_attempt_at 非空），
  原记录逐字段不变；pending/succeeded → 409；审计含新旧 id 且无敏感性内容。
"""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.models.outbound_webhook import OutboundWebhookDelivery
from app.services import outbound_webhook_service as svc

ORGS = "/api/v1/organizations"
PAYLOAD_SENTINEL = "LEAK-PAYLOAD-9f3c"


def _url(org: int = 1, endpoint_id: int | None = None) -> str:
    base = f"{ORGS}/{org}/outbound-webhooks"
    return base if endpoint_id is None else f"{base}/{endpoint_id}"


def _deliveries_url(endpoint_id: int, org: int = 1) -> str:
    return f"{_url(org, endpoint_id)}/deliveries"


def _redeliver_url(endpoint_id: int, delivery_id: int, org: int = 1) -> str:
    return f"{_deliveries_url(endpoint_id, org)}/{delivery_id}/redeliver"


def _as(api, uid: int, org: int, *, superuser: bool = False):
    api.state.user = SimpleNamespace(
        id=uid,
        username=f"user{uid}",
        organization_id=org,
        is_superuser=superuser,
        is_active=True,
        role="user",
    )


async def _create_endpoint(api, *, org: int = 1, name: str = "hook", url: str | None = None):
    response = await api.client.post(
        _url(org),
        json={
            "name": name,
            "url": url or f"http://127.0.0.1:9/{name}",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _payload_text(sentinel: str = PAYLOAD_SENTINEL) -> str:
    return json.dumps(
        {
            "event": svc.EVENT_CONNECTOR_SYNC_FAILED,
            "occurred_at": "2026-12-01T00:00:00Z",
            "organization_id": 1,
            "source": {"id": "src-1", "name": sentinel, "type": "url"},
            "error_code": "http_500",
            "run_id": 7,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


async def _seed_delivery(
    api,
    endpoint_id: int,
    *,
    org: int = 1,
    status: str = "terminal",
    attempts: int = 3,
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
    payload: str | None = None,
    last_response_code: int | None = 500,
    last_error: str | None = "http_500",
    next_attempt_at: datetime | None = None,
) -> int:
    async with api.factory() as db:
        delivery = OutboundWebhookDelivery(
            endpoint_id=endpoint_id,
            org_id=org,
            event_type=svc.EVENT_CONNECTOR_SYNC_FAILED,
            payload=payload or _payload_text(),
            status=status,
            attempts=attempts,
            created_at=created_at or datetime(2026, 12, 1, 10, 0, 0),
            updated_at=updated_at,
            last_response_code=last_response_code,
            last_error=last_error,
            next_attempt_at=next_attempt_at,
        )
        db.add(delivery)
        await db.commit()
        await db.refresh(delivery)
        return delivery.id


async def _get_delivery(api, delivery_id: int) -> OutboundWebhookDelivery:
    async with api.factory() as db:
        return await db.get(OutboundWebhookDelivery, delivery_id)


async def _count_deliveries(api, endpoint_id: int) -> int:
    async with api.factory() as db:
        rows = (
            await db.execute(
                select(OutboundWebhookDelivery.id).where(
                    OutboundWebhookDelivery.endpoint_id == endpoint_id
                )
            )
        ).scalars()
        return len(list(rows))


# ── 门控与权限 ───────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_deliveries_gate_permissions_and_cross_org_404(webhook_api, monkeypatch):
    from app.core.config import settings

    _as(webhook_api, 10, 1)
    endpoint = await _create_endpoint(webhook_api)
    endpoint_id = endpoint["id"]
    delivery_id = await _seed_delivery(webhook_api, endpoint_id)

    # 功能关闭：列表与重发都必须 404（router 级门控）。
    monkeypatch.setattr(settings, "OUTBOUND_WEBHOOKS_ENABLED", False)
    assert (await webhook_api.client.get(_deliveries_url(endpoint_id))).status_code == 404
    assert (
        await webhook_api.client.post(_redeliver_url(endpoint_id, delivery_id))
    ).status_code == 404
    monkeypatch.setattr(settings, "OUTBOUND_WEBHOOKS_ENABLED", True)

    # 本组织普通成员：列表/重发均 403（是成员但非管理员）。
    _as(webhook_api, 11, 1)
    assert (await webhook_api.client.get(_deliveries_url(endpoint_id))).status_code == 403
    assert (
        await webhook_api.client.post(_redeliver_url(endpoint_id, delivery_id))
    ).status_code == 403

    # 跨组织成员访问组织 1 的端点：404（不泄露存在性）。
    _as(webhook_api, 20, 2)
    assert (await webhook_api.client.get(_deliveries_url(endpoint_id))).status_code == 404
    assert (
        await webhook_api.client.post(_redeliver_url(endpoint_id, delivery_id))
    ).status_code == 404

    # 平台管理员绕过成员检查：服务层仍必须强制端点/投递组织归属。
    org2_endpoint = (await _create_endpoint(webhook_api, org=2, name="org2-hook"))["id"]
    org2_delivery = await _seed_delivery(webhook_api, org2_endpoint, org=2)
    _as(webhook_api, 99, 1, superuser=True)
    assert (
        await webhook_api.client.get(
            f"{ORGS}/1/outbound-webhooks/{org2_endpoint}/deliveries"
        )
    ).status_code == 404
    assert (
        await webhook_api.client.post(
            f"{ORGS}/1/outbound-webhooks/{org2_endpoint}/deliveries/{org2_delivery}/redeliver"
        )
    ).status_code == 404

    # 不存在的端点 / 投递：404。
    _as(webhook_api, 10, 1)
    assert (await webhook_api.client.get(_deliveries_url(99999))).status_code == 404
    assert (
        await webhook_api.client.post(_redeliver_url(endpoint_id, 99999))
    ).status_code == 404


# ── 列表：排序 / limit / status 过滤 / 空列表 ────────────────────────
@pytest.mark.asyncio
async def test_list_deliveries_ordering_limit_and_status_filter(webhook_api):
    _as(webhook_api, 10, 1)
    endpoint_id = (await _create_endpoint(webhook_api))["id"]
    t1 = datetime(2026, 12, 1, 10, 0, 0)
    t2 = datetime(2026, 12, 1, 11, 0, 0)
    t3 = datetime(2026, 12, 1, 12, 0, 0)
    first = await _seed_delivery(
        webhook_api, endpoint_id, status="terminal", created_at=t1, updated_at=t1
    )
    second = await _seed_delivery(
        webhook_api,
        endpoint_id,
        status="failed",
        created_at=t2,
        updated_at=t2,
        next_attempt_at=t2,
    )
    third = await _seed_delivery(
        webhook_api, endpoint_id, status="pending", created_at=t3, updated_at=None
    )

    response = await webhook_api.client.get(_deliveries_url(endpoint_id))
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["id"] for item in items] == [third, second, first]
    assert items[0]["completed_at"] is None  # pending 未完成
    assert items[1]["completed_at"] is None  # failed 重试中，不是终态
    assert items[2]["completed_at"].startswith("2026-12-01T10:00:00")

    limited = await webhook_api.client.get(_deliveries_url(endpoint_id), params={"limit": 1})
    assert [item["id"] for item in limited.json()["items"]] == [third]
    clamped_high = await webhook_api.client.get(
        _deliveries_url(endpoint_id), params={"limit": 999}
    )
    assert len(clamped_high.json()["items"]) == 3
    clamped_low = await webhook_api.client.get(
        _deliveries_url(endpoint_id), params={"limit": 0}
    )
    assert [item["id"] for item in clamped_low.json()["items"]] == [third]

    failed_only = await webhook_api.client.get(
        _deliveries_url(endpoint_id), params={"status": "failed"}
    )
    assert [item["id"] for item in failed_only.json()["items"]] == [second]

    invalid = await webhook_api.client.get(
        _deliveries_url(endpoint_id), params={"status": "unknown"}
    )
    assert invalid.status_code == 422
    assert invalid.json()["detail"] == "invalid_status"

    empty_endpoint = (await _create_endpoint(webhook_api, name="empty"))["id"]
    empty = await webhook_api.client.get(_deliveries_url(empty_endpoint))
    assert empty.status_code == 200
    assert empty.json()["items"] == []


# ── 列表：字段闭集，绝不泄露 payload/secret/URL ──────────────────────
@pytest.mark.asyncio
async def test_list_deliveries_never_leaks_payload_secret_or_url(webhook_api):
    _as(webhook_api, 10, 1)
    created = await _create_endpoint(
        webhook_api, name="leak-check", url="http://127.0.0.1:9/leak-hook-path"
    )
    endpoint_id = created["id"]
    secret = created["secret"]
    await _seed_delivery(webhook_api, endpoint_id)

    response = await webhook_api.client.get(_deliveries_url(endpoint_id))
    assert response.status_code == 200
    text = response.text
    assert PAYLOAD_SENTINEL not in text
    assert secret not in text
    assert "leak-hook-path" not in text
    assert "payload" not in text
    assert "secret" not in text
    assert "url" not in text
    item = response.json()["items"][0]
    assert set(item) == {
        "id",
        "event_type",
        "status",
        "attempts",
        "last_response_code",
        "last_error",
        "created_at",
        "next_attempt_at",
        "completed_at",
    }


# ── 重发 terminal：克隆 payload、原记录不变、审计无敏感内容 ──────────
@pytest.mark.asyncio
async def test_redeliver_terminal_clones_and_preserves_original(webhook_api):
    _as(webhook_api, 10, 1)
    created = await _create_endpoint(webhook_api)
    endpoint_id = created["id"]
    secret = created["secret"]
    original_id = await _seed_delivery(
        webhook_api,
        endpoint_id,
        status="terminal",
        attempts=3,
        created_at=datetime(2026, 12, 1, 9, 0, 0),
        updated_at=datetime(2026, 12, 1, 9, 5, 0),
        last_response_code=500,
        last_error="http_500",
    )
    before = await _get_delivery(webhook_api, original_id)

    response = await webhook_api.client.post(_redeliver_url(endpoint_id, original_id))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] != original_id
    assert body["status"] == "pending"

    # 原记录是审计事实：逐字段不变。
    after = await _get_delivery(webhook_api, original_id)
    assert after.status == "terminal"
    assert after.attempts == 3
    assert after.payload == before.payload
    assert after.last_response_code == 500
    assert after.last_error == "http_500"
    assert after.created_at == before.created_at
    assert after.updated_at == before.updated_at

    # 新记录：pending、attempts=0、next_attempt_at 到点、payload/event 相同。
    clone = await _get_delivery(webhook_api, body["id"])
    assert clone.status == "pending"
    assert clone.attempts == 0
    assert clone.next_attempt_at is not None
    assert clone.payload == before.payload
    assert clone.event_type == before.event_type
    assert clone.last_response_code is None and clone.last_error is None

    # 列表最新一条就是新 pending。
    listed = await webhook_api.client.get(_deliveries_url(endpoint_id))
    assert listed.json()["items"][0]["id"] == body["id"]

    # 审计：动作正确、含组织/端点/新旧 id、无 payload/secret。
    redeliver_calls = [
        call
        for call in webhook_api.audit.await_args_list
        if call.kwargs.get("action") == "outbound_webhook_redeliver"
    ]
    assert len(redeliver_calls) == 1
    call = redeliver_calls[0]
    assert call.kwargs["target_type"] == "outbound_webhook"
    assert call.kwargs["target_id"] == str(endpoint_id)
    detail = json.loads(call.kwargs["detail"])
    assert detail["organization_id"] == 1
    assert detail["endpoint_id"] == endpoint_id
    assert detail["delivery_id"] == original_id
    assert detail["new_delivery_id"] == body["id"]
    assert PAYLOAD_SENTINEL not in call.kwargs["detail"]
    assert secret not in call.kwargs["detail"]


# ── 重发 failed 允许；pending/succeeded 409；未知 id 404 ──────────────
@pytest.mark.asyncio
async def test_redeliver_status_matrix(webhook_api):
    _as(webhook_api, 10, 1)
    endpoint_id = (await _create_endpoint(webhook_api))["id"]
    failed_id = await _seed_delivery(
        webhook_api, endpoint_id, status="failed", next_attempt_at=datetime(2026, 12, 1, 10, 0, 0)
    )
    allowed = await webhook_api.client.post(_redeliver_url(endpoint_id, failed_id))
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["status"] == "pending"

    pending_id = await _seed_delivery(
        webhook_api, endpoint_id, status="pending", attempts=0, next_attempt_at=datetime(2026, 12, 1, 10, 0, 0)
    )
    pending = await webhook_api.client.post(_redeliver_url(endpoint_id, pending_id))
    assert pending.status_code == 409
    assert pending.json()["detail"] == "delivery_not_redeliverable"
    assert (await _get_delivery(webhook_api, pending_id)).status == "pending"

    succeeded_id = await _seed_delivery(
        webhook_api,
        endpoint_id,
        status="succeeded",
        attempts=1,
        last_response_code=204,
        last_error=None,
    )
    succeeded = await webhook_api.client.post(_redeliver_url(endpoint_id, succeeded_id))
    assert succeeded.status_code == 409
    assert succeeded.json()["detail"] == "delivery_not_redeliverable"
    assert (await _get_delivery(webhook_api, succeeded_id)).status == "succeeded"

    missing = await webhook_api.client.post(_redeliver_url(endpoint_id, 99999))
    assert missing.status_code == 404

    # 同组织另一个端点的投递：不属于当前端点 → 404，且不产生新行。
    other_endpoint = (await _create_endpoint(webhook_api, name="other"))["id"]
    foreign_delivery = await _seed_delivery(webhook_api, other_endpoint, status="terminal")
    before_count = await _count_deliveries(webhook_api, endpoint_id)
    mismatch = await webhook_api.client.post(
        _redeliver_url(endpoint_id, foreign_delivery)
    )
    assert mismatch.status_code == 404
    assert await _count_deliveries(webhook_api, endpoint_id) == before_count


# ── 跨组织投递 404（即使组织管理员）──────────────────────────────────
@pytest.mark.asyncio
async def test_redeliver_cross_org_delivery_404(webhook_api):
    _as(webhook_api, 20, 2)
    org2_endpoint = (await _create_endpoint(webhook_api, org=2, name="org2-hook"))["id"]
    org2_delivery = await _seed_delivery(webhook_api, org2_endpoint, org=2)

    # org1 管理员带 org2 的端点/投递 id：端点先 404，且不产生任何行。
    _as(webhook_api, 10, 1)
    org1_endpoint = (await _create_endpoint(webhook_api, name="org1-hook"))["id"]
    response = await webhook_api.client.post(
        _redeliver_url(org1_endpoint, org2_delivery)
    )
    assert response.status_code == 404
    assert await _count_deliveries(webhook_api, org1_endpoint) == 0

    # 直接访问 org2 端点路径：跨组织 404。
    cross = await webhook_api.client.post(
        _redeliver_url(org2_endpoint, org2_delivery, org=2)
    )
    assert cross.status_code == 404
    assert await _count_deliveries(webhook_api, org2_endpoint) == 1
