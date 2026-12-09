"""批次四十九：列表分页参数的越界校验（FastAPI ``Query(ge/le)`` → 422）。

此前 chat/files/users/workflow/prompts 的 skip/limit/page/page_size 直接使用
裸 int，无上下界；本用例通过真实 ASGI 请求断言越界值被 422 拒绝（错误信封
由全站 RequestValidationError handler 统一生成）。鉴权走 dependency_overrides。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.database import get_db
from app.core.security import get_current_user

# (路径, 越界参数)
INVALID_PAGINATION = [
    ("/api/v1/chat/conversations", {"page": 0}),
    ("/api/v1/chat/conversations", {"page_size": 0}),
    ("/api/v1/chat/conversations", {"page_size": 101}),
    ("/api/v1/files/list", {"skip": -1}),
    ("/api/v1/files/list", {"limit": 0}),
    ("/api/v1/files/list", {"limit": 101}),
    ("/api/v1/users/audit-logs", {"skip": -1}),
    ("/api/v1/users/audit-logs", {"limit": 0}),
    ("/api/v1/users/audit-logs", {"limit": 201}),
    ("/api/v1/users/", {"skip": -1}),
    ("/api/v1/users/", {"limit": 0}),
    ("/api/v1/users/", {"limit": 201}),
    ("/api/v1/workflows/executions", {"skip": -1}),
    ("/api/v1/workflows/executions", {"limit": 0}),
    ("/api/v1/workflows/executions", {"limit": 101}),
    ("/api/v1/workflows/", {"skip": -1}),
    ("/api/v1/workflows/", {"limit": 0}),
    ("/api/v1/workflows/", {"limit": 101}),
    ("/api/v1/knowledge/", {"page": 0}),
    ("/api/v1/knowledge/", {"page_size": 0}),
    ("/api/v1/knowledge/", {"page_size": 101}),
    ("/api/v1/knowledge/jobs", {"page": 0}),
    ("/api/v1/knowledge/jobs", {"page_size": 101}),
    ("/api/v1/prompts/", {"skip": -1}),
]


@pytest.fixture
async def client():
    from app.main import app

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    # 超管：permission_required 在查询前短路，越界参数不会进入业务查询。
    user = SimpleNamespace(id=1, organization_id=1, is_active=True, is_superuser=True)

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = _override_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.parametrize(("path", "params"), INVALID_PAGINATION)
def test_out_of_range_pagination_is_rejected(client, path, params):
    response = client.get(path, params=params)
    assert response.status_code == 422, (path, params, response.status_code, response.text)
    payload = response.json()
    assert payload["success"] is False
    assert payload["code"] == 422
    assert any(item["loc"][-1] in params for item in payload["detail"]), payload
