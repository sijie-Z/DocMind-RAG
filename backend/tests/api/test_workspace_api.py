"""会话工作区 API（真实 SQLite + ASGI + 假 MinIO）：CRUD/代理下载/隔离/配额。

判别点：
- 去掉会话归属校验 → 同组织其它用户/跨组织用例红；
- 去掉路径 canonicalize → 穿越请求返回 200 而非 400；
- 下载走对象名或返回 MinIO 信息 → 响应头/正文断言红；
- 上传不按上限截断 → 上传超限用例红（413/422）。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.models.chat import ChatSession
from app.models.organization import Organization
from app.models.user import User
from app.services import workspace_service

ORG = 1
OTHER_ORG = 2
USER = 11
OTHER_USER = 12
OTHER_ORG_USER = 21
SESSION = "sess-api-1"
SESSION_OTHER_USER = "sess-api-2"


class FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_object(
        self, object_name, data, length, content_type="application/octet-stream", **kwargs
    ):
        self.objects[object_name] = data.read()
        return object_name

    def get_object(self, object_name):
        if object_name not in self.objects:
            raise KeyError(object_name)
        storage = self.objects

        class _Response:
            def read(self):
                return storage[object_name]

            def close(self):
                return None

            def release_conn(self):
                return None

        return _Response()

    def copy_object(self, source_object_name=None, target_object_name=None, **kwargs):
        source = source_object_name or kwargs.get("source_object_name")
        target = target_object_name or kwargs.get("target_object_name")
        self.objects[target] = self.objects[source]
        return target

    def remove_object(self, object_name, bucket_name=None):
        self.objects.pop(object_name, None)

    def list_objects(self, prefix="", *, max_items=None):
        items = [(key, None) for key in sorted(self.objects) if key.startswith(prefix)]
        return items[:max_items] if max_items is not None else items

    def stat_object(self, object_name, **kwargs):
        if object_name not in self.objects:
            raise KeyError(object_name)

        class _Stat:
            last_modified = None

        return _Stat()


@pytest.fixture
async def factory(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'workspace-api.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add(Organization(id=ORG, name="Org", owner_id=USER))
        db.add(Organization(id=OTHER_ORG, name="Other", owner_id=OTHER_ORG_USER))
        for uid, org, name in (
            (USER, ORG, "u1"),
            (OTHER_USER, ORG, "u2"),
            (OTHER_ORG_USER, OTHER_ORG, "u3"),
        ):
            db.add(
                User(
                    id=uid,
                    username=name,
                    email=f"{name}@x.com",
                    hashed_password="h",
                    organization_id=org,
                )
            )
        db.add(ChatSession(id=SESSION, user_id=USER, organization_id=ORG, title="s1"))
        db.add(
            ChatSession(
                id=SESSION_OTHER_USER,
                user_id=OTHER_USER,
                organization_id=ORG,
                title="s2",
            )
        )
        await db.commit()
    import app.core.database as db_module

    monkeypatch.setattr(db_module, "AsyncSessionLocal", maker)
    yield maker
    await engine.dispose()


@pytest.fixture(autouse=True)
def fake_storage(monkeypatch):
    storage = FakeStorage()
    monkeypatch.setattr(workspace_service.minio_client, "put_object", storage.put_object)
    monkeypatch.setattr(workspace_service.minio_client, "get_object", storage.get_object)
    monkeypatch.setattr(workspace_service.minio_client, "copy_object", storage.copy_object)
    monkeypatch.setattr(workspace_service.minio_client, "remove_object", storage.remove_object)
    monkeypatch.setattr(workspace_service.minio_client, "list_objects", storage.list_objects)
    monkeypatch.setattr(workspace_service.minio_client, "stat_object", storage.stat_object)
    from app.core.config import settings

    monkeypatch.setattr(settings, "WORKSPACE_ORPHAN_GRACE_SECONDS", 0)
    return storage


@pytest.fixture(autouse=True)
def grant_permissions(monkeypatch):
    async def _grant_all(_db, _user_obj, organization_id=None):
        from app.models.rbac import PermissionType

        return {PermissionType.DOCUMENT_READ.value}

    monkeypatch.setattr("app.core.security.permission_service.get_user_permissions", _grant_all)


class _Ctx:
    def __init__(self, user, factory):
        self.user = user
        self.factory = factory

    async def __aenter__(self):
        from app.main import app

        user = self.user
        user.api_key_scopes = None

        async def _user():
            return user

        async def _db():
            async with self.factory() as session:
                yield session

        app.dependency_overrides[get_current_user] = _user
        app.dependency_overrides[get_db] = _db
        self.app = app
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://ws")
        return self.client

    async def __aexit__(self, exc_type, exc, tb):
        await self.client.aclose()
        self.app.dependency_overrides.pop(get_current_user, None)
        self.app.dependency_overrides.pop(get_db, None)
        return False


def _user(org=ORG, *, user_id=USER, superuser=False):
    return SimpleNamespace(
        id=user_id,
        username=f"t{user_id}",
        is_active=True,
        is_superuser=superuser,
        organization_id=org,
        role="user",
    )


async def _write(client, path, content, mime_type=None):
    return await client.post(
        f"/api/v1/workspaces/{SESSION}/files",
        json={"path": path, "content": content, "mime_type": mime_type},
    )


async def test_write_list_content_rename_delete_roundtrip(factory, fake_storage):
    async with _Ctx(_user(), factory) as client:
        resp = await _write(client, "notes/a.md", "# hello")
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["path"] == "notes/a.md"
        assert data["size"] == 7

        listed = await client.get(f"/api/v1/workspaces/{SESSION}/files")
        assert listed.status_code == 200, listed.text
        body = listed.json()["data"]
        assert [item["path"] for item in body["items"]] == ["notes/a.md"]
        assert body["usage"]["session"]["files"] == 1

        usage = await client.get(f"/api/v1/workspaces/{SESSION}/usage")
        assert usage.status_code == 200
        assert usage.json()["data"]["session"]["bytes"] == 7

        content = await client.get(
            f"/api/v1/workspaces/{SESSION}/files/content", params={"path": "notes/a.md"}
        )
        assert content.status_code == 200
        assert content.content == b"# hello"
        assert content.headers["content-type"].startswith("text/markdown")
        assert "attachment" not in content.headers["content-disposition"]
        assert "nosniff" in content.headers["x-content-type-options"]
        # 响应绝不包含 MinIO 对象名。
        assert "workspaces/" not in content.text

        renamed = await client.patch(
            f"/api/v1/workspaces/{SESSION}/files",
            json={"path": "notes/a.md", "new_path": "notes/b.md"},
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["data"]["path"] == "notes/b.md"

        deleted = await client.delete(
            f"/api/v1/workspaces/{SESSION}/files", params={"path": "notes/b.md"}
        )
        assert deleted.status_code == 200, deleted.text
        listed = await client.get(f"/api/v1/workspaces/{SESSION}/files")
        assert listed.json()["data"]["items"] == []
        assert fake_storage.objects == {}


async def test_upload_and_binary_content(factory, fake_storage):
    async with _Ctx(_user(), factory) as client:
        resp = await client.post(
            f"/api/v1/workspaces/{SESSION}/files/upload",
            files={"file": ("logo.png", b"\x89PNG\r\n", "image/png")},
            data={"path": "assets/logo.png"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["mime_type"] == "image/png"

        content = await client.get(
            f"/api/v1/workspaces/{SESSION}/files/content", params={"path": "assets/logo.png"}
        )
        assert content.status_code == 200
        assert content.content == b"\x89PNG\r\n"
        assert content.headers["content-type"] == "image/png"


async def test_cross_org_and_cross_user_are_404(factory):
    async with _Ctx(_user(), factory) as client:
        assert (await _write(client, "x.txt", "x")).status_code == 200

    async with _Ctx(_user(user_id=OTHER_USER), factory) as client:
        # 同组织但会话归属他人：所有读写都 404。
        assert (await client.get(f"/api/v1/workspaces/{SESSION}/files")).status_code == 404
        assert (
            await client.get(
                f"/api/v1/workspaces/{SESSION}/files/content", params={"path": "x.txt"}
            )
        ).status_code == 404
        assert (await _write(client, "y.txt", "y")).status_code == 404

    async with _Ctx(_user(org=OTHER_ORG, user_id=OTHER_ORG_USER), factory) as client:
        assert (await client.get(f"/api/v1/workspaces/{SESSION}/files")).status_code == 404
        assert (await _write(client, "y.txt", "y")).status_code == 404


async def test_traversal_and_absolute_paths_are_400(factory, fake_storage):
    async with _Ctx(_user(), factory) as client:
        for bad in ("../escape.txt", "/etc/passwd", "C:/x", "a\\b.txt", "a%252fb"):
            resp = await _write(client, bad, "x")
            assert resp.status_code == 400, f"{bad!r} -> {resp.status_code} {resp.text}"
        listed = await client.get(f"/api/v1/workspaces/{SESSION}/files")
        assert listed.json()["data"]["items"] == []
        assert fake_storage.objects == {}

        # 查询参数路径同样过 canonicalize。
        resp = await client.get(
            f"/api/v1/workspaces/{SESSION}/files/content", params={"path": "../secret"}
        )
        assert resp.status_code == 400


async def test_upload_quota_and_invalid_mime_rejected(factory, fake_storage, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "WORKSPACE_MAX_FILE_BYTES", 4)
    async with _Ctx(_user(), factory) as client:
        resp = await client.post(
            f"/api/v1/workspaces/{SESSION}/files/upload",
            files={"file": ("big.bin", b"12345", "application/octet-stream")},
            data={"path": "big.bin"},
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["error_code"] == "WORKSPACE_QUOTA_EXCEEDED"
        assert fake_storage.objects == {}

    monkeypatch.setattr(settings, "WORKSPACE_MAX_FILE_BYTES", 1024)
    async with _Ctx(_user(), factory) as client:
        resp = await client.post(
            f"/api/v1/workspaces/{SESSION}/files",
            json={"path": "evil.exe", "content": "MZ", "mime_type": "application/x-msdownload"},
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["error_code"] == "WORKSPACE_UNSUPPORTED_TYPE"
