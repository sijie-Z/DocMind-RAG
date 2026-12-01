"""批次二十八：GitHub 数据源服务层（创建/更新校验、发现对账、增量、保密）。

SQLite in-memory + fake GitHub 客户端；不发起真实网络。
"""

from __future__ import annotations

import hashlib

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  # 注册全部表供 create_all
import app.services.connector_service as cs_mod
from app.core.config import settings
from app.core.database import Base
from app.exceptions import NotFoundError, UnprocessableEntityError
from app.models.document import Document
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_source import KnowledgeSource, KnowledgeSourceItem
from app.models.organization import Organization
from app.models.user import User
from app.services.connector_fetch import ConnectorFetchError
from app.services.connector_github import GithubDocFile
from app.services.connector_service import connector_service
from app.services.webhook_service import decrypt_secret, encrypt_secret

ORG1 = 1
ORG2 = 2
USER1 = 1
USER2 = 2
KB1 = "kb-1"
KB2 = "kb-2"
REPO = "acme/docs"
BRANCH = "main"
TOKEN = "ghp_SERVICE_TEST_SECRET_TOKEN"
FERNET_KEY = Fernet.generate_key().decode()


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class FakeGithubClient:
    def __init__(
        self,
        tree=None,
        contents=None,
        *,
        list_error: Exception | None = None,
        get_errors: dict[str, Exception] | None = None,
        on_list=None,
    ) -> None:
        self.tree = list(tree or [])
        self.contents = dict(contents or {})
        self.list_error = list_error
        self.get_errors = dict(get_errors or {})
        self.on_list = on_list
        self.list_calls: list[tuple[str, str, list[str] | None]] = []
        self.get_calls: list[str] = []

    async def list_docs(self, repo: str, branch: str, paths: list[str] | None = None):
        self.list_calls.append((repo, branch, paths))
        if self.on_list is not None:
            await self.on_list()
        if isinstance(self.list_error, Exception):
            raise self.list_error
        return list(self.tree)

    async def get_file(self, repo: str, branch: str, path: str) -> str:
        self.get_calls.append(path)
        error = self.get_errors.get(path)
        if isinstance(error, Exception):
            raise error
        return self.contents[path]


async def _noop_uploader(object_name: str, data: bytes, content_type: str) -> None:
    return None


async def _noop_processor(document_id: str, job_id: int) -> object:
    return True


@pytest_asyncio.fixture
async def factory(monkeypatch):
    cs_mod._claimed_lock_tokens.clear()
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add_all(
            [
                User(
                    id=USER1,
                    username="u1",
                    email="u1@example.com",
                    hashed_password="x",
                    organization_id=ORG1,
                    role="user",
                    is_active=True,
                ),
                User(
                    id=USER2,
                    username="u2",
                    email="u2@example.com",
                    hashed_password="x",
                    organization_id=ORG2,
                    role="user",
                    is_active=True,
                ),
                Organization(id=ORG1, name="Org1", owner_id=USER1),
                Organization(id=ORG2, name="Org2", owner_id=USER2),
                KnowledgeBase(id=KB1, organization_id=ORG1, name="KB1", created_by=USER1),
                KnowledgeBase(id=KB2, organization_id=ORG2, name="KB2", created_by=USER2),
            ]
        )
        await db.commit()
    monkeypatch.setattr(cs_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", FERNET_KEY)
    yield maker
    cs_mod._claimed_lock_tokens.clear()
    await engine.dispose()


@pytest_asyncio.fixture
async def audits(monkeypatch):
    calls: list[dict] = []

    async def fake_audit(**kwargs):
        calls.append(kwargs)

    from app.services.audit_service import audit_service

    monkeypatch.setattr(audit_service, "log_activity", fake_audit)
    return calls


async def _create(
    factory,
    *,
    repo: str | None = REPO,
    branch: str | None = None,
    paths: list[str] | None = None,
    token: str | None = None,
    urls: list[str] | None = None,
    sitemap_url: str | None = None,
    org_id: int = ORG1,
    kb_id: str = KB1,
    created_by: int = USER1,
    source_type: str = "github",
) -> KnowledgeSource:
    async with factory() as db:
        return await connector_service.create_source(
            db,
            org_id,
            name="GitHub docs",
            knowledge_base_id=kb_id,
            urls=urls or [],
            interval_minutes=60,
            enabled=True,
            created_by=created_by,
            source_type=source_type,
            sitemap_url=sitemap_url,
            github_repo=repo,
            github_branch=branch,
            github_paths=paths,
            github_token=token,
        )


async def _source(factory, source_id: str) -> KnowledgeSource:
    async with factory() as db:
        return await db.get(KnowledgeSource, source_id)


async def _items(factory, source_id: str) -> dict[str, KnowledgeSourceItem]:
    async with factory() as db:
        rows = (
            (
                await db.execute(
                    select(KnowledgeSourceItem).where(KnowledgeSourceItem.source_id == source_id)
                )
            )
            .scalars()
            .all()
        )
        return {row.normalized_url: row for row in rows}


def _url(path: str, repo: str = REPO, branch: str = BRANCH) -> str:
    return f"https://github.com/{repo}/blob/{branch}/{path}"


async def _sync(source, client: FakeGithubClient, **kwargs):
    return await connector_service.sync_source(
        source.id,
        github_client=client,
        uploader=_noop_uploader,
        processor=_noop_processor,
        **kwargs,
    )


# ── 创建 / 更新校验 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_github_source_encrypts_token_and_defaults_branch(factory):
    source = await _create(factory, token=TOKEN)
    assert source.source_type == "github"
    assert source.github_repo == REPO
    assert source.github_branch == "main"
    assert source.github_paths is None
    assert source.urls == []
    assert source.items == []
    assert source.github_token_ciphertext
    assert TOKEN not in source.github_token_ciphertext
    assert decrypt_secret(source.github_token_ciphertext) == TOKEN

    public = await _create(factory, repo="acme/public", token=None)
    assert public.github_token_ciphertext is None


@pytest.mark.asyncio
async def test_create_github_requires_repo_and_rejects_cross_fields(factory):
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, repo=None)
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, repo="acme")
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, repo="acme/../docs")
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, branch="a" * 101)
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, paths=["/etc"])
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, paths=["docs/../secret"])
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, paths=[f"p{i}" for i in range(51)])
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, urls=["https://example.com/"])
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, sitemap_url="https://example.com/sitemap.xml")

    # url/sitemap 源不得携带 github 字段（互斥）。
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, source_type="url", repo=REPO, urls=["https://example.com/"])
    with pytest.raises(UnprocessableEntityError):
        await _create(
            factory,
            source_type="sitemap",
            repo=REPO,
            sitemap_url="https://example.com/sitemap.xml",
        )


@pytest.mark.asyncio
async def test_create_github_token_without_key_is_422_without_echo(factory, monkeypatch):
    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", "")
    with pytest.raises(UnprocessableEntityError) as exc:
        await _create(factory, token=TOKEN)
    assert TOKEN not in str(exc.value)
    # 公开仓库不需要令牌，仍可创建。
    source = await _create(factory, repo="acme/public", token=None)
    assert source.github_token_ciphertext is None


@pytest.mark.asyncio
async def test_update_github_token_blank_keeps_and_clear_removes(factory):
    source = await _create(factory, token=TOKEN)
    original = source.github_token_ciphertext

    async with factory() as db:
        updated = await connector_service.update_source(db, ORG1, source.id, github_token="")
    assert updated.github_token_ciphertext == original

    async with factory() as db:
        updated = await connector_service.update_source(
            db, ORG1, source.id, github_token=None, clear_github_token=False
        )
    assert updated.github_token_ciphertext == original

    async with factory() as db:
        updated = await connector_service.update_source(
            db, ORG1, source.id, clear_github_token=True
        )
    assert updated.github_token_ciphertext is None

    async with factory() as db:
        updated = await connector_service.update_source(
            db, ORG1, source.id, github_token="ghp_NEW_TOKEN"
        )
    assert decrypt_secret(updated.github_token_ciphertext) == "ghp_NEW_TOKEN"

    async with factory() as db:
        with pytest.raises(UnprocessableEntityError):
            await connector_service.update_source(
                db, ORG1, source.id, github_token="ghp_X", clear_github_token=True
            )


@pytest.mark.asyncio
async def test_update_github_config_change_clears_cursors(factory):
    source = await _create(factory)
    async with factory() as db:
        db.add(
            KnowledgeSourceItem(
                source_id=source.id,
                normalized_url=_url("a.md"),
                url_hash=cs_mod.url_hash(_url("a.md")),
                etag="sha-a",
                content_sha256="content",
                document_id="doc-1",
                status="active",
            )
        )
        await db.commit()

    async with factory() as db:
        updated = await connector_service.update_source(db, ORG1, source.id, github_repo="acme/new")
    assert updated.github_repo == "acme/new"
    items = await _items(factory, source.id)
    item = items[_url("a.md")]
    assert item.etag is None and item.content_sha256 is None and item.document_id is None

    # 类型不可变；url/sitemap 源不接受 github 字段。
    with pytest.raises(UnprocessableEntityError):
        async with factory() as db:
            await connector_service.update_source(db, ORG1, source.id, source_type="url")
    url_source = await _create(factory, source_type="url", repo=None, urls=["https://example.com/"])
    with pytest.raises(UnprocessableEntityError):
        async with factory() as db:
            await connector_service.update_source(db, ORG1, url_source.id, github_repo=REPO)
    with pytest.raises(UnprocessableEntityError):
        async with factory() as db:
            await connector_service.update_source(
                db, ORG1, source.id, urls=["https://example.com/"]
            )


@pytest.mark.asyncio
async def test_cross_org_github_source_is_invisible(factory):
    source = await _create(factory)
    async with factory() as db:
        with pytest.raises(NotFoundError):
            await connector_service.get_source(db, ORG2, source.id)
        with pytest.raises(NotFoundError):
            await connector_service.update_source(db, ORG2, source.id, github_repo="evil/repo")
    async with factory() as db:
        listed, total = await connector_service.list_sources(db, ORG2)
    assert total == 0 and listed == []
    assert (await _source(factory, source.id)).github_repo == REPO


# ── 发现 / 对账 / 增量 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_first_sync_discovers_and_creates_documents(factory, audits):
    source = await _create(factory, paths=["docs"])
    client = FakeGithubClient(
        tree=[GithubDocFile("docs/a.md", "sha-a"), GithubDocFile("README.md", "sha-r")],
        contents={"docs/a.md": "# A", "README.md": "# Root"},
    )
    outcome = await _sync(source, client)

    assert outcome.status == "success"
    assert (outcome.ok, outcome.unchanged, outcome.failed, outcome.pruned) == (2, 0, 0, 0)
    assert client.list_calls == [(REPO, BRANCH, ["docs"])]
    assert sorted(client.get_calls) == ["README.md", "docs/a.md"]

    items = await _items(factory, source.id)
    assert set(items) == {_url("docs/a.md"), _url("README.md")}
    for path, _sha_value in (("docs/a.md", "sha-a"), ("README.md", "sha-r")):
        item = items[_url(path)]
        assert item.status == "active"
        assert item.etag == _sha_value
        assert item.document_id
        assert item.content_sha256 == _sha(_sha_content(path))

    async with factory() as db:
        docs = (await db.execute(select(Document))).scalars().all()
    assert len(docs) == 2
    assert not any(TOKEN in call.get("detail", "") for call in audits)


def _sha_content(path: str) -> str:
    return {"docs/a.md": "# A", "README.md": "# Root"}[path]


@pytest.mark.asyncio
async def test_second_sync_unchanged_skips_downloads(factory):
    source = await _create(factory)
    tree = [GithubDocFile("README.md", "sha-r")]
    contents = {"README.md": "# Root"}
    await _sync(source, FakeGithubClient(tree=tree, contents=contents))

    client = FakeGithubClient(tree=tree, contents=contents)
    outcome = await _sync(source, client)
    assert outcome.status == "success"
    assert outcome.unchanged == 1
    assert outcome.ok == 1
    assert client.get_calls == []


@pytest.mark.asyncio
async def test_blob_change_refetches_and_replaces_document(factory):
    source = await _create(factory)
    await _sync(
        source,
        FakeGithubClient(tree=[GithubDocFile("README.md", "sha-1")], contents={"README.md": "v1"}),
    )
    first = (await _items(factory, source.id))[_url("README.md")]

    client = FakeGithubClient(
        tree=[GithubDocFile("README.md", "sha-2")], contents={"README.md": "v2"}
    )
    outcome = await _sync(source, client)
    assert outcome.ok == 1 and outcome.unchanged == 0
    assert client.get_calls == ["README.md"]
    item = (await _items(factory, source.id))[_url("README.md")]
    assert item.etag == "sha-2"
    assert item.document_id != first.document_id
    assert item.content_sha256 == _sha("v2")


@pytest.mark.asyncio
async def test_removed_path_not_in_github_preserves_document_and_regression(factory):
    source = await _create(factory)
    await _sync(
        source,
        FakeGithubClient(
            tree=[GithubDocFile("docs/a.md", "sha-a"), GithubDocFile("README.md", "sha-r")],
            contents={"docs/a.md": "# A", "README.md": "# Root"},
        ),
    )
    before = (await _items(factory, source.id))[_url("docs/a.md")]

    removed_client = FakeGithubClient(
        tree=[GithubDocFile("README.md", "sha-r")], contents={"README.md": "# Root"}
    )
    outcome = await _sync(source, removed_client)
    assert outcome.pruned == 1
    assert (outcome.ok, outcome.unchanged, outcome.failed) == (1, 1, 0)
    assert removed_client.get_calls == []

    item = (await _items(factory, source.id))[_url("docs/a.md")]
    assert item.status == "not_found" and item.error == "not_in_github"
    assert item.document_id == before.document_id
    assert item.etag == "sha-a" and item.content_sha256 == before.content_sha256

    # 路径回归：同一 blob sha + 保留游标 → 增量命中，不重复下载。
    regression_client = FakeGithubClient(
        tree=[GithubDocFile("docs/a.md", "sha-a"), GithubDocFile("README.md", "sha-r")],
        contents={"docs/a.md": "# A", "README.md": "# Root"},
    )
    outcome = await _sync(source, regression_client)
    assert outcome.unchanged == 2
    assert regression_client.get_calls == []
    item = (await _items(factory, source.id))[_url("docs/a.md")]
    assert item.status == "active" and item.error is None


@pytest.mark.asyncio
async def test_discovery_failure_changes_nothing(factory):
    source = await _create(factory)
    await _sync(
        source,
        FakeGithubClient(
            tree=[GithubDocFile("docs/a.md", "sha-a"), GithubDocFile("README.md", "sha-r")],
            contents={"docs/a.md": "# A", "README.md": "# Root"},
        ),
    )
    before = await _items(factory, source.id)

    failing = FakeGithubClient(list_error=ConnectorFetchError("github_rate_limited", "限流"))
    outcome = await _sync(source, failing)
    assert outcome.status == "failed"
    assert outcome.skipped_reason == "discovery_failed"
    assert outcome.errors == ["github_rate_limited"]
    assert failing.get_calls == []
    after = await _items(factory, source.id)
    assert set(after) == set(before)
    for url, item in after.items():
        assert item.status == "active" and item.etag == before[url].etag

    updated_source = await _source(factory, source.id)
    assert "github_discovery_failed: github_rate_limited" in (updated_source.last_error or "")

    empty = FakeGithubClient(list_error=ConnectorFetchError("github_empty", "空仓库"))
    outcome2 = await _sync(source, empty)
    assert outcome2.status == "failed" and outcome2.errors == ["github_empty"]
    assert set(await _items(factory, source.id)) == set(before)


@pytest.mark.asyncio
async def test_per_file_failure_isolated(factory):
    source = await _create(factory)
    await _sync(
        source,
        FakeGithubClient(
            tree=[GithubDocFile("docs/a.md", "sha-a"), GithubDocFile("docs/b.md", "sha-b")],
            contents={"docs/a.md": "a1", "docs/b.md": "b1"},
        ),
    )
    client = FakeGithubClient(
        tree=[GithubDocFile("docs/a.md", "sha-a2"), GithubDocFile("docs/b.md", "sha-b2")],
        contents={"docs/b.md": "b2"},
        get_errors={"docs/a.md": ConnectorFetchError("github_auth", "认证失败")},
    )
    outcome = await _sync(source, client)
    assert outcome.status == "partial"
    assert (outcome.ok, outcome.failed) == (1, 1)
    items = await _items(factory, source.id)
    assert items[_url("docs/a.md")].retry_count == 1
    assert "github_auth" in (items[_url("docs/a.md")].error or "")
    assert items[_url("docs/b.md")].retry_count == 0
    assert items[_url("docs/b.md")].etag == "sha-b2"


@pytest.mark.asyncio
async def test_token_decrypt_failure_is_discovery_failure(factory, monkeypatch):
    source = await _create(factory, token=TOKEN)
    await _sync(
        source,
        FakeGithubClient(tree=[GithubDocFile("README.md", "sha-r")], contents={"README.md": "x"}),
    )
    before = await _items(factory, source.id)

    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", Fernet.generate_key().decode())
    outcome = await connector_service.sync_source(
        source.id, uploader=_noop_uploader, processor=_noop_processor
    )
    assert outcome.status == "failed"
    assert outcome.errors == ["github_token_error"]
    after = await _items(factory, source.id)
    assert set(after) == set(before)


@pytest.mark.asyncio
async def test_reconcile_source_changed_does_not_prune(factory):
    source = await _create(factory)
    await _sync(
        source,
        FakeGithubClient(tree=[GithubDocFile("docs/a.md", "sha-a")], contents={"docs/a.md": "a"}),
    )
    async with factory() as db:
        result = await connector_service._reconcile_github_items(
            source.id,
            "wrong-token",
            [GithubDocFile("README.md", "sha-r")],
            expected_repo=REPO,
            expected_branch=BRANCH,
            expected_paths=[],
        )
    assert result.skipped_reason == "lock_lost"

    async with factory() as db:
        lock_token = (await db.get(KnowledgeSource, source.id)).sync_lock_token
    # 手动持锁后用错误 repo 触发 source_changed：既有 item 不得被裁剪。
    async with factory() as db:
        db_source = await db.get(KnowledgeSource, source.id)
        db_source.sync_lock_token = "held-token"
        await db.commit()
    async with factory() as db:
        result = await connector_service._reconcile_github_items(
            source.id,
            "held-token",
            [GithubDocFile("README.md", "sha-r")],
            expected_repo="acme/other",
            expected_branch=BRANCH,
            expected_paths=[],
        )
    assert result.skipped_reason == "source_changed"
    items = await _items(factory, source.id)
    assert items[_url("docs/a.md")].status == "active"
    assert _url("README.md") not in items
    assert lock_token is None  # 首次错误 token 未持锁


@pytest.mark.asyncio
async def test_token_rotation_during_discovery_skips_and_keeps_items(factory):
    """发现期间轮换令牌：指纹变化 → source_changed，旧令牌不得继续抓取。"""
    source = await _create(factory, token=TOKEN)
    await _sync(
        source,
        FakeGithubClient(tree=[GithubDocFile("README.md", "sha-r")], contents={"README.md": "v1"}),
    )
    before = await _items(factory, source.id)

    async def rotate_token() -> None:
        async with factory() as db:
            row = await db.get(KnowledgeSource, source.id)
            row.github_token_ciphertext = encrypt_secret("ghp_ROTATED_TOKEN")
            await db.commit()

    client = FakeGithubClient(
        tree=[GithubDocFile("README.md", "sha-r2")],
        contents={"README.md": "v2"},
        on_list=rotate_token,
    )
    outcome = await _sync(source, client)
    assert outcome.status == "skipped"
    assert outcome.skipped_reason == "source_changed"
    assert client.get_calls == []

    after = await _items(factory, source.id)
    assert set(after) == set(before)
    assert after[_url("README.md")].etag == before[_url("README.md")].etag
    assert after[_url("README.md")].document_id == before[_url("README.md")].document_id
    assert after[_url("README.md")].content_sha256 == before[_url("README.md")].content_sha256


# ── 对账事务：IntegrityError 回滚重试一次 ───────────────────────────


class _FlakyCommitSession:
    def __init__(self, session, *, fail: bool) -> None:
        self._session = session
        self._fail = fail

    def __getattr__(self, name):
        return getattr(self._session, name)

    async def commit(self):
        if self._fail:
            from sqlalchemy.exc import IntegrityError

            raise IntegrityError("INSERT", {}, Exception("Duplicate entry"))
        return await self._session.commit()


class _FlakyCommitContext:
    def __init__(self, factory: FlakyCommitFactory) -> None:
        self._factory = factory
        self._ctx = None

    async def __aenter__(self):
        self._ctx = self._factory.maker()
        session = await self._ctx.__aenter__()
        self._factory.calls += 1
        return _FlakyCommitSession(session, fail=self._factory.calls <= self._factory.fail_first)

    async def __aexit__(self, *args):
        return await self._ctx.__aexit__(*args)


class FlakyCommitFactory:
    def __init__(self, maker, *, fail_first: int) -> None:
        self.maker = maker
        self.fail_first = fail_first
        self.calls = 0

    def __call__(self):
        return _FlakyCommitContext(self)


@pytest.mark.asyncio
async def test_reconcile_retries_once_after_integrity_error(factory, monkeypatch):
    source = await _create(factory)
    token = await cs_mod.claim_source(source.id, ttl_seconds=300, session_factory=factory)
    assert token
    flaky = FlakyCommitFactory(factory, fail_first=1)
    monkeypatch.setattr(cs_mod, "AsyncSessionLocal", flaky)

    result = await connector_service._reconcile_github_items(
        source.id,
        token,
        [GithubDocFile("docs/a.md", "sha-a")],
        expected_repo=REPO,
        expected_branch=BRANCH,
        expected_paths=[],
        expected_token_fingerprint=None,
    )
    assert result.error_code is None and result.skipped_reason is None
    assert [snapshot.normalized_url for snapshot in result.snapshots] == [_url("docs/a.md")]
    assert flaky.calls == 2
    assert set(await _items(factory, source.id)) == {_url("docs/a.md")}
