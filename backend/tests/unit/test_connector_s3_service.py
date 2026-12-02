"""批次三十：S3 数据源服务层（创建/更新校验、发现对账、增量、凭据保密）。

SQLite in-memory + fake S3 客户端；不发起真实网络。endpoint 使用公网字面量 IP，
避免测试进程做 DNS 解析。
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
from types import SimpleNamespace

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
from app.models.document import Document, DocumentStatus, DocumentType
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_job import KnowledgeProcessingJob
from app.models.knowledge_source import KnowledgeSource, KnowledgeSourceItem
from app.models.organization import Organization
from app.models.user import User
from app.services.connector_fetch import ConnectorFetchError, FetchResult
from app.services.connector_s3 import S3Object, S3ObjectContent, s3_item_url
from app.services.connector_service import ConnectorService, connector_service
from app.services.webhook_service import decrypt_secret, encrypt_secret

ORG1 = 1
ORG2 = 2
USER1 = 1
USER2 = 2
KB1 = "kb-1"
KB2 = "kb-2"
ACCESS = "S3_ACCESS_KEY_SERVICE_TEST"
SECRET = "S3_SECRET_KEY_SERVICE_TEST"
FERNET_KEY = Fernet.generate_key().decode()

ENDPOINT = "https://8.8.8.8:9000"
BUCKET = "docs-bucket"
PREFIX = "docs/"
REGION = "us-east-1"

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
# 含非法 UTF-8 字节：若被当文本解码必然失败，能钉住「原始字节」语义。
PDF_BYTES = b"%PDF-1.7\n%\xff\xfe\x00\n1 0 obj\n<< /Type /Catalog >>\nendobj\n"
DOCX_BYTES = b"PK\x03\x04\x14\x00\xff\xfe" + b"word/document.xml" * 3
XLSX_BYTES = b"PK\x03\x04\x14\x00\xff\xfe" + b"xl/workbook.xml" * 3
PPTX_BYTES = b"PK\x03\x04\x14\x00\xff\xfe" + b"ppt/presentation.xml" * 3


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _sha_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _md5_bytes(raw: bytes) -> str:
    return hashlib.md5(raw, usedforsecurity=False).hexdigest()


def _obj(key: str, etag: str = "etag-1", size: int = 10) -> S3Object:
    return S3Object(key=key, size=size, etag=etag, last_modified=None)


class FakeS3Client:
    def __init__(
        self,
        objects: list[S3Object] | None = None,
        contents: dict[str, str | bytes] | None = None,
        *,
        list_error: Exception | None = None,
        get_errors: dict[str, Exception] | None = None,
        on_list=None,
        on_get=None,
    ) -> None:
        self.objects = list(objects or [])
        self.contents = dict(contents or {})
        self.list_error = list_error
        self.get_errors = dict(get_errors or {})
        self.on_list = on_list
        self.on_get = on_get
        self.list_calls: list[dict] = []
        self.get_calls: list[str] = []

    async def list_objects(
        self,
        endpoint: str,
        bucket: str,
        prefix: str | None = None,
        *,
        access_key: str,
        secret_key: str,
        region: str | None = None,
    ) -> list[S3Object]:
        self.list_calls.append(
            {
                "endpoint": endpoint,
                "bucket": bucket,
                "prefix": prefix,
                "access_key": access_key,
                "secret_key": secret_key,
                "region": region,
            }
        )
        if self.on_list is not None:
            await self.on_list()
        if self.list_error is not None:
            raise self.list_error
        return list(self.objects)

    async def get_object(
        self,
        endpoint: str,
        bucket: str,
        key: str,
        *,
        access_key: str,
        secret_key: str,
        region: str | None = None,
    ) -> S3ObjectContent:
        self.get_calls.append(key)
        if self.on_get is not None:
            await self.on_get()
        error = self.get_errors.get(key)
        if isinstance(error, Exception):
            raise error
        data = self.contents[key]
        if isinstance(data, bytes):
            # 二进制对象：与 S3ConnectorClient 的契约一致——原始字节，绝不解码。
            return S3ObjectContent(text=None, title=None, byte_length=len(data), raw=data)
        return S3ObjectContent(text=data, title=None, byte_length=len(data.encode("utf-8")))


async def _noop_uploader(object_name: str, data: bytes, content_type: str) -> None:
    return None


async def _noop_processor(document_id: str, job_id: int) -> object:
    return True


class _RecordingUploader:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def __call__(self, object_name: str, data: bytes, content_type: str) -> None:
        self.calls.append({"object_name": object_name, "data": data, "content_type": content_type})


class _RecordingProcessor:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    async def __call__(self, document_id: str, job_id: int) -> object:
        self.calls.append((document_id, job_id))
        return True


class _DiscardingUploader:
    """只计数、不保留 payload：用于证明 prepare 结果本身不驻留字节。"""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, object_name: str, data: bytes, content_type: str) -> None:
        self.calls += 1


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
    endpoint: str | None = ENDPOINT,
    bucket: str | None = BUCKET,
    prefix: str | None = PREFIX,
    region: str | None = REGION,
    access_key: str | None = ACCESS,
    secret_key: str | None = SECRET,
    urls: list[str] | None = None,
    sitemap_url: str | None = None,
    org_id: int = ORG1,
    kb_id: str = KB1,
    created_by: int = USER1,
    source_type: str = "s3",
) -> KnowledgeSource:
    async with factory() as db:
        return await connector_service.create_source(
            db,
            org_id,
            name="S3 docs",
            knowledge_base_id=kb_id,
            urls=urls or [],
            interval_minutes=60,
            enabled=True,
            created_by=created_by,
            source_type=source_type,
            sitemap_url=sitemap_url,
            s3_endpoint=endpoint,
            s3_bucket=bucket,
            s3_prefix=prefix,
            s3_region=region,
            s3_access_key=access_key,
            s3_secret_key=secret_key,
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


def _url(key: str) -> str:
    return s3_item_url(BUCKET, key)


async def _sync(source, client: FakeS3Client, **kwargs):
    return await connector_service.sync_source(
        source.id,
        s3_client=client,
        uploader=_noop_uploader,
        processor=_noop_processor,
        **kwargs,
    )


# ── 创建 / 更新校验 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_s3_source_encrypts_credentials(factory):
    source = await _create(factory)
    assert source.source_type == "s3"
    assert source.s3_endpoint == ENDPOINT
    assert source.s3_bucket == BUCKET
    assert source.s3_prefix == PREFIX
    assert source.s3_region == REGION
    assert source.urls == []
    assert source.items == []
    assert source.s3_access_key_ciphertext
    assert source.s3_secret_key_ciphertext
    assert ACCESS not in source.s3_access_key_ciphertext
    assert SECRET not in source.s3_secret_key_ciphertext
    assert decrypt_secret(source.s3_access_key_ciphertext) == ACCESS
    assert decrypt_secret(source.s3_secret_key_ciphertext) == SECRET


@pytest.mark.asyncio
async def test_create_s3_preserves_secret_key_exactly(factory):
    """secret key 必须逐字符保存：前后空格不得被 strip（access key 可 strip）。"""
    spaced_secret = "  spaced secret value  "
    source = await _create(factory, access_key="  AK  ", secret_key=spaced_secret)
    assert decrypt_secret(source.s3_access_key_ciphertext) == "AK"
    assert decrypt_secret(source.s3_secret_key_ciphertext) == spaced_secret


@pytest.mark.asyncio
async def test_create_s3_requires_fields_and_rejects_cross_fields(factory):
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, endpoint=None)
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, bucket=None)
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, access_key=None)
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, secret_key=None)
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, access_key=ACCESS, secret_key=None)
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, bucket="Bad_Bucket")
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, prefix="/docs")
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, region="r" * 65)
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, urls=["https://example.com/"])
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, sitemap_url="https://example.com/sitemap.xml")

    # URL 源不得携带任何 S3 字段（互斥）。
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, source_type="url", urls=["https://example.com/"])
    async with factory() as db:
        with pytest.raises(UnprocessableEntityError):
            await connector_service.create_source(
                db,
                ORG1,
                name="URL",
                knowledge_base_id=KB1,
                urls=["https://example.com/"],
                interval_minutes=60,
                enabled=True,
                created_by=USER1,
                source_type="url",
                s3_endpoint=ENDPOINT,
                s3_bucket=BUCKET,
                s3_access_key=ACCESS,
                s3_secret_key=SECRET,
            )


@pytest.mark.asyncio
async def test_create_s3_without_key_is_422_without_echo(factory, monkeypatch):
    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", "")
    with pytest.raises(UnprocessableEntityError) as exc:
        await _create(factory)
    assert ACCESS not in str(exc.value)
    assert SECRET not in str(exc.value)


@pytest.mark.asyncio
async def test_create_s3_endpoint_ssrf_policy(factory, monkeypatch):
    # 私网默认拒绝；显式开关后允许。
    with pytest.raises(UnprocessableEntityError) as exc:
        await _create(factory, endpoint="http://10.0.0.5:9000")
    assert "10.0.0.5" not in str(exc.value)

    monkeypatch.setattr(settings, "CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS", True)
    private = await _create(factory, endpoint="http://10.0.0.5:9000")
    assert private.s3_endpoint == "http://10.0.0.5:9000"

    # 元数据/环回地址无论开关如何都拒绝。
    for blocked in (
        "http://169.254.169.254:80",
        "http://[fd00:ec2::254]:80",
        "http://127.0.0.1:9000",
    ):
        with pytest.raises(UnprocessableEntityError):
            await _create(factory, endpoint=blocked)

    # userinfo/query/fragment 拒绝且不回显原始 endpoint。
    for bad in (
        "https://user:pass@8.8.8.8:9000",
        "https://8.8.8.8:9000?x=1",
        "https://8.8.8.8:9000#frag",
    ):
        with pytest.raises(UnprocessableEntityError) as exc:
            await _create(factory, endpoint=bad)
        assert "user:pass" not in str(exc.value)


@pytest.mark.asyncio
async def test_update_s3_credentials_blank_keeps_clear_removes_and_cursors_cleared(factory):
    source = await _create(factory)
    original_access = source.s3_access_key_ciphertext
    original_secret = source.s3_secret_key_ciphertext
    async with factory() as db:
        db.add(
            KnowledgeSourceItem(
                source_id=source.id,
                normalized_url=_url("docs/a.md"),
                url_hash=cs_mod.url_hash(_url("docs/a.md")),
                etag="etag-1",
                content_sha256="content",
                document_id="doc-1",
                status="active",
            )
        )
        await db.commit()

    async with factory() as db:
        updated = await connector_service.update_source(
            db, ORG1, source.id, s3_access_key="", s3_secret_key=""
        )
    assert updated.s3_access_key_ciphertext == original_access
    assert updated.s3_secret_key_ciphertext == original_secret
    item = (await _items(factory, source.id))[_url("docs/a.md")]
    assert item.etag == "etag-1" and item.document_id == "doc-1"

    # 凭据轮换：加密入库且清空受影响 item 的增量游标（强制重抓）。
    async with factory() as db:
        updated = await connector_service.update_source(
            db, ORG1, source.id, s3_access_key="NEW_ACCESS", s3_secret_key="NEW_SECRET"
        )
    assert decrypt_secret(updated.s3_access_key_ciphertext) == "NEW_ACCESS"
    item = (await _items(factory, source.id))[_url("docs/a.md")]
    assert item.etag is None
    assert item.content_sha256 is None
    assert item.document_id is None
    assert item.status == "active" and item.error is None

    # 只给一半凭据 / 同时清除与新增 → 422。
    async with factory() as db:
        with pytest.raises(UnprocessableEntityError):
            await connector_service.update_source(db, ORG1, source.id, s3_access_key="ONLY_ONE")
        with pytest.raises(UnprocessableEntityError):
            await connector_service.update_source(
                db,
                ORG1,
                source.id,
                s3_access_key="A",
                s3_secret_key="S",
                clear_s3_credentials=True,
            )

    async with factory() as db:
        updated = await connector_service.update_source(
            db, ORG1, source.id, clear_s3_credentials=True
        )
    assert updated.s3_access_key_ciphertext is None
    assert updated.s3_secret_key_ciphertext is None


@pytest.mark.asyncio
async def test_update_s3_config_changes_clear_cursors_but_region_does_not(factory):
    source = await _create(factory)
    async with factory() as db:
        db.add(
            KnowledgeSourceItem(
                source_id=source.id,
                normalized_url=_url("docs/a.md"),
                url_hash=cs_mod.url_hash(_url("docs/a.md")),
                etag="etag-1",
                content_sha256="content",
                document_id="doc-1",
                status="active",
            )
        )
        await db.commit()

    async with factory() as db:
        await connector_service.update_source(db, ORG1, source.id, s3_region="eu-west-1")
    item = (await _items(factory, source.id))[_url("docs/a.md")]
    assert item.etag == "etag-1" and item.document_id == "doc-1"

    async with factory() as db:
        await connector_service.update_source(db, ORG1, source.id, s3_prefix=None)
    item = (await _items(factory, source.id))[_url("docs/a.md")]
    assert item.etag is None and item.document_id is None
    assert (await _source(factory, source.id)).s3_prefix is None

    async with factory() as db:
        await connector_service.update_source(db, ORG1, source.id, s3_bucket="other-bucket")
    assert (await _source(factory, source.id)).s3_bucket == "other-bucket"

    async with factory() as db:
        await connector_service.update_source(
            db, ORG1, source.id, s3_endpoint="https://1.1.1.1:9000"
        )
    assert (await _source(factory, source.id)).s3_endpoint == "https://1.1.1.1:9000"


@pytest.mark.asyncio
async def test_s3_fields_forbidden_on_other_types_and_cross_org_invisible(factory):
    source = await _create(factory)
    url_source = await _create(
        factory,
        source_type="url",
        endpoint=None,
        bucket=None,
        prefix=None,
        region=None,
        access_key=None,
        secret_key=None,
        urls=["https://example.com/"],
    )
    with pytest.raises(UnprocessableEntityError):
        async with factory() as db:
            await connector_service.update_source(db, ORG1, url_source.id, s3_bucket=BUCKET)
    with pytest.raises(UnprocessableEntityError):
        async with factory() as db:
            await connector_service.update_source(
                db, ORG1, source.id, urls=["https://example.com/"]
            )
    with pytest.raises(UnprocessableEntityError):
        async with factory() as db:
            await connector_service.update_source(db, ORG1, source.id, source_type="url")

    async with factory() as db:
        with pytest.raises(NotFoundError):
            await connector_service.get_source(db, ORG2, source.id)
        with pytest.raises(NotFoundError):
            await connector_service.update_source(db, ORG2, source.id, s3_bucket="x-bucket")
    async with factory() as db:
        listed, total = await connector_service.list_sources(db, ORG2)
    assert total == 0 and listed == []
    assert (await _source(factory, source.id)).s3_bucket == BUCKET


# ── 发现 / 对账 / 增量 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_first_sync_lists_objects_and_creates_documents(factory, audits):
    objects = [_obj("docs/a.md", "etag-a"), _obj("docs/b.txt", "etag-b")]
    client = FakeS3Client(objects, {"docs/a.md": "Alpha", "docs/b.txt": "Beta"})
    source = await _create(factory)
    outcome = await _sync(source, client)

    assert outcome.status == "success"
    assert (outcome.ok, outcome.unchanged, outcome.failed, outcome.pruned) == (2, 0, 0, 0)
    assert client.list_calls == [
        {
            "endpoint": ENDPOINT,
            "bucket": BUCKET,
            "prefix": PREFIX,
            "access_key": ACCESS,
            "secret_key": SECRET,
            "region": REGION,
        }
    ]
    assert sorted(client.get_calls) == ["docs/a.md", "docs/b.txt"]

    items = await _items(factory, source.id)
    assert set(items) == {_url("docs/a.md"), _url("docs/b.txt")}
    assert items[_url("docs/a.md")].etag == "etag-a"
    assert items[_url("docs/a.md")].document_id
    assert items[_url("docs/a.md")].content_sha256 == _sha("Alpha")

    async with factory() as db:
        docs = (await db.execute(select(Document))).scalars().all()
    assert len(docs) == 2
    assert {doc.title for doc in docs} == {"a.txt", "b.txt"}
    assert all(ACCESS not in str(call.get("detail", "")) for call in audits)
    assert all(SECRET not in str(call.get("detail", "")) for call in audits)


@pytest.mark.asyncio
async def test_second_sync_unchanged_skips_download(factory):
    objects = [_obj("docs/a.md", "etag-a"), _obj("docs/b.txt", "etag-b")]
    contents = {"docs/a.md": "Alpha", "docs/b.txt": "Beta"}
    source = await _create(factory)
    await _sync(source, FakeS3Client(objects, contents))

    client = FakeS3Client(objects, contents)
    outcome = await _sync(source, client)
    assert outcome.status == "success"
    assert outcome.unchanged == 2
    assert outcome.ok == 2
    assert client.get_calls == []


@pytest.mark.asyncio
async def test_etag_change_refetches_one_object(factory):
    objects = [_obj("docs/a.md", "etag-a"), _obj("docs/b.txt", "etag-b")]
    contents = {"docs/a.md": "Alpha", "docs/b.txt": "Beta"}
    source = await _create(factory)
    await _sync(source, FakeS3Client(objects, contents))
    before = (await _items(factory, source.id))[_url("docs/b.txt")]

    changed_objects = [_obj("docs/a.md", "etag-a"), _obj("docs/b.txt", "etag-b2")]
    client = FakeS3Client(changed_objects, {"docs/a.md": "Alpha", "docs/b.txt": "Beta v2"})
    outcome = await _sync(source, client)
    # unchanged 也计入 ok（与既有连接器口径一致）。
    assert outcome.ok == 2 and outcome.unchanged == 1 and outcome.failed == 0
    assert client.get_calls == ["docs/b.txt"]
    item = (await _items(factory, source.id))[_url("docs/b.txt")]
    assert item.etag == "etag-b2"
    assert item.document_id != before.document_id
    assert item.content_sha256 == _sha("Beta v2")


@pytest.mark.asyncio
async def test_binary_office_raw_upload_and_real_document_types(factory):
    """批次三十四/三十六：PDF/DOCX/XLSX/PPTX 原字节上传 + 真实 file_type/MIME + 入队。"""
    objects = [
        _obj("docs/report.pdf", "etag-pdf"),
        _obj("docs/spec.docx", "etag-docx"),
        _obj("docs/data.xlsx", "etag-xlsx"),
        _obj("docs/slides.pptx", "etag-pptx"),
        _obj("docs/a.md", "etag-md"),
    ]
    contents = {
        "docs/report.pdf": PDF_BYTES,
        "docs/spec.docx": DOCX_BYTES,
        "docs/data.xlsx": XLSX_BYTES,
        "docs/slides.pptx": PPTX_BYTES,
        "docs/a.md": "Alpha",
    }
    uploader = _RecordingUploader()
    processor = _RecordingProcessor()
    source = await _create(factory)
    outcome = await connector_service.sync_source(
        source.id,
        s3_client=FakeS3Client(objects, contents),
        uploader=uploader,
        processor=processor,
    )

    assert outcome.status == "success"
    assert (outcome.ok, outcome.unchanged, outcome.failed, outcome.pruned) == (5, 0, 0, 0)
    await asyncio.sleep(0.05)
    assert len(processor.calls) == 5

    async with factory() as db:
        docs = {doc.filename: doc for doc in (await db.execute(select(Document))).scalars().all()}
        jobs = (await db.execute(select(KnowledgeProcessingJob))).scalars().all()
    assert set(docs) == {"report.pdf", "spec.docx", "data.xlsx", "slides.pptx", "a.txt"}

    pdf = docs["report.pdf"]
    assert pdf.file_type is DocumentType.PDF
    assert pdf.mime_type == "application/pdf"
    assert pdf.file_size == len(PDF_BYTES)
    assert pdf.md5_hash == _md5_bytes(PDF_BYTES)
    assert pdf.content_length == 0
    assert pdf.title == "report.pdf"
    assert pdf.description == "S3 数据源：S3 docs"
    assert pdf.status is DocumentStatus.PENDING
    assert pdf.file_path == f"connector/{ORG1}/{_sha_bytes(PDF_BYTES)}.pdf"

    docx = docs["spec.docx"]
    assert docx.file_type is DocumentType.WORD
    assert docx.mime_type == DOCX_MIME
    assert docx.file_size == len(DOCX_BYTES)
    assert docx.content_length == 0
    assert docx.file_path == f"connector/{ORG1}/{_sha_bytes(DOCX_BYTES)}.docx"

    xlsx = docs["data.xlsx"]
    assert xlsx.file_type is DocumentType.EXCEL
    assert xlsx.mime_type == XLSX_MIME
    assert xlsx.file_size == len(XLSX_BYTES)
    assert xlsx.content_length == 0
    assert xlsx.file_path == f"connector/{ORG1}/{_sha_bytes(XLSX_BYTES)}.xlsx"

    pptx = docs["slides.pptx"]
    assert pptx.file_type is DocumentType.PPT
    assert pptx.mime_type == PPTX_MIME
    assert pptx.file_size == len(PPTX_BYTES)
    assert pptx.content_length == 0
    assert pptx.file_path == f"connector/{ORG1}/{_sha_bytes(PPTX_BYTES)}.pptx"

    # 文本路径不回归：仍是 TXT/text/plain、正文抽取与长度（既有命名 a.txt）。
    text_doc = docs["a.txt"]
    assert text_doc.file_type is DocumentType.TXT
    assert text_doc.mime_type == "text/plain"
    assert text_doc.content_length == len("Alpha")
    assert text_doc.file_path == f"connector/{ORG1}/{_sha('Alpha')}.txt"

    uploads = {call["object_name"]: call for call in uploader.calls}
    assert uploads[pdf.file_path]["data"] == PDF_BYTES
    assert uploads[pdf.file_path]["content_type"] == "application/pdf"
    assert uploads[docx.file_path]["data"] == DOCX_BYTES
    assert uploads[docx.file_path]["content_type"] == DOCX_MIME
    assert uploads[xlsx.file_path]["data"] == XLSX_BYTES
    assert uploads[xlsx.file_path]["content_type"] == XLSX_MIME
    assert uploads[pptx.file_path]["data"] == PPTX_BYTES
    assert uploads[pptx.file_path]["content_type"] == PPTX_MIME
    assert uploads[text_doc.file_path]["data"] == b"Alpha"
    assert uploads[text_doc.file_path]["content_type"] == "text/plain; charset=utf-8"

    items = await _items(factory, source.id)
    assert items[_url("docs/report.pdf")].etag == "etag-pdf"
    assert items[_url("docs/report.pdf")].content_sha256 == _sha_bytes(PDF_BYTES)
    assert items[_url("docs/report.pdf")].document_id == pdf.id
    assert items[_url("docs/spec.docx")].content_sha256 == _sha_bytes(DOCX_BYTES)
    assert items[_url("docs/data.xlsx")].content_sha256 == _sha_bytes(XLSX_BYTES)
    assert items[_url("docs/data.xlsx")].document_id == xlsx.id
    assert items[_url("docs/slides.pptx")].content_sha256 == _sha_bytes(PPTX_BYTES)
    assert items[_url("docs/slides.pptx")].document_id == pptx.id

    assert len(jobs) == 5
    assert all(job.trigger_type == "connector" for job in jobs)
    doc_ids = {doc.id for doc in docs.values()}
    assert {job.document_id for job in jobs} == doc_ids
    assert {job.id for job in jobs} == {job_id for _doc_id, job_id in processor.calls}
    assert {doc_id for doc_id, _job_id in processor.calls} == doc_ids


@pytest.mark.asyncio
async def test_binary_etag_unchanged_skips_and_change_rebuilds(factory):
    objects = [_obj("docs/report.pdf", "etag-1")]
    uploader = _RecordingUploader()
    source = await _create(factory)
    first = await connector_service.sync_source(
        source.id,
        s3_client=FakeS3Client(objects, {"docs/report.pdf": PDF_BYTES}),
        uploader=uploader,
        processor=_noop_processor,
    )
    assert first.ok == 1
    before = (await _items(factory, source.id))[_url("docs/report.pdf")]

    unchanged_client = FakeS3Client(objects, {"docs/report.pdf": PDF_BYTES})
    second = await connector_service.sync_source(
        source.id,
        s3_client=unchanged_client,
        uploader=uploader,
        processor=_noop_processor,
    )
    assert (second.ok, second.unchanged, second.failed) == (1, 1, 0)
    assert unchanged_client.get_calls == []
    assert len(uploader.calls) == 1

    new_bytes = PDF_BYTES + b"% second page\n"
    changed_client = FakeS3Client(
        [_obj("docs/report.pdf", "etag-2")], {"docs/report.pdf": new_bytes}
    )
    third = await connector_service.sync_source(
        source.id,
        s3_client=changed_client,
        uploader=uploader,
        processor=_noop_processor,
    )
    assert (third.ok, third.unchanged, third.failed) == (1, 0, 0)
    assert changed_client.get_calls == ["docs/report.pdf"]
    after = (await _items(factory, source.id))[_url("docs/report.pdf")]
    assert after.etag == "etag-2"
    assert after.content_sha256 == _sha_bytes(new_bytes)
    assert after.document_id != before.document_id
    assert uploader.calls[-1]["data"] == new_bytes


@pytest.mark.asyncio
async def test_office_xlsx_pptx_etag_increment_and_not_in_s3_retention(factory):
    """XLSX/PPTX 与 PDF/DOCX 同口径：ETag 未变跳过、变化重建、下线保留文档。"""
    objects = [_obj("docs/data.xlsx", "etag-x1"), _obj("docs/slides.pptx", "etag-p1")]
    contents = {"docs/data.xlsx": XLSX_BYTES, "docs/slides.pptx": PPTX_BYTES}
    uploader = _RecordingUploader()
    source = await _create(factory)
    first = await connector_service.sync_source(
        source.id,
        s3_client=FakeS3Client(objects, contents),
        uploader=uploader,
        processor=_noop_processor,
    )
    assert first.ok == 2
    before = await _items(factory, source.id)
    xlsx_before = before[_url("docs/data.xlsx")]
    pptx_before = before[_url("docs/slides.pptx")]

    # ETag 全部未变：不下载。
    unchanged = FakeS3Client(objects, contents)
    second = await connector_service.sync_source(
        source.id,
        s3_client=unchanged,
        uploader=uploader,
        processor=_noop_processor,
    )
    assert (second.ok, second.unchanged, second.failed) == (2, 2, 0)
    assert unchanged.get_calls == []

    # 仅 XLSX ETag 变化：只重建该文档；PPTX 保持原 document_id。
    new_xlsx = XLSX_BYTES + b"extra"
    changed = FakeS3Client(
        [_obj("docs/data.xlsx", "etag-x2"), _obj("docs/slides.pptx", "etag-p1")],
        {"docs/data.xlsx": new_xlsx, "docs/slides.pptx": PPTX_BYTES},
    )
    third = await connector_service.sync_source(
        source.id, s3_client=changed, uploader=uploader, processor=_noop_processor
    )
    assert (third.ok, third.unchanged, third.failed) == (2, 1, 0)
    assert changed.get_calls == ["docs/data.xlsx"]
    after_change = await _items(factory, source.id)
    assert after_change[_url("docs/data.xlsx")].document_id != xlsx_before.document_id
    assert after_change[_url("docs/data.xlsx")].content_sha256 == _sha_bytes(new_xlsx)
    assert after_change[_url("docs/slides.pptx")].document_id == pptx_before.document_id

    # PPTX 从 S3 消失：not_in_s3 保留 document_id / sha / 已建文档。
    removed = FakeS3Client([_obj("docs/data.xlsx", "etag-x2")], {"docs/data.xlsx": new_xlsx})
    fourth = await connector_service.sync_source(
        source.id, s3_client=removed, uploader=uploader, processor=_noop_processor
    )
    assert fourth.pruned == 1
    removed_item = (await _items(factory, source.id))[_url("docs/slides.pptx")]
    assert removed_item.status == "not_found" and removed_item.error == "not_in_s3"
    assert removed_item.document_id == pptx_before.document_id
    assert removed_item.content_sha256 == _sha_bytes(PPTX_BYTES)
    async with factory() as db:
        remaining = {doc.filename for doc in (await db.execute(select(Document))).scalars().all()}
    assert remaining == {"data.xlsx", "slides.pptx"}


@pytest.mark.asyncio
async def test_pptx_fetch_failure_is_isolated(factory):
    """PPTX 单对象失败只标记自己，不阻断同批 XLSX/文本。"""
    objects = [
        _obj("docs/data.xlsx", "etag-x"),
        _obj("docs/slides.pptx", "etag-p"),
        _obj("docs/a.md", "etag-a"),
    ]
    client = FakeS3Client(
        objects,
        {"docs/data.xlsx": XLSX_BYTES, "docs/slides.pptx": PPTX_BYTES, "docs/a.md": "Alpha"},
        get_errors={"docs/slides.pptx": ConnectorFetchError("s3_file_too_large", "超限")},
    )
    source = await _create(factory)
    outcome = await connector_service.sync_source(
        source.id, s3_client=client, uploader=_noop_uploader, processor=_noop_processor
    )
    assert outcome.status == "partial"
    assert (outcome.ok, outcome.failed) == (2, 1)
    assert outcome.errors == ["s3_file_too_large"]
    items = await _items(factory, source.id)
    pptx_item = items[_url("docs/slides.pptx")]
    assert pptx_item.status == "error" and pptx_item.retry_count == 1
    assert pptx_item.document_id is None
    assert items[_url("docs/data.xlsx")].document_id
    async with factory() as db:
        docs = {doc.filename for doc in (await db.execute(select(Document))).scalars().all()}
    assert docs == {"data.xlsx", "a.txt"}


@pytest.mark.asyncio
async def test_binary_removed_object_not_in_s3_preserves_document(factory):
    objects = [_obj("docs/a.md", "etag-md"), _obj("docs/report.pdf", "etag-pdf")]
    contents = {"docs/a.md": "Alpha", "docs/report.pdf": PDF_BYTES}
    source = await _create(factory)
    await connector_service.sync_source(
        source.id,
        s3_client=FakeS3Client(objects, contents),
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    before = (await _items(factory, source.id))[_url("docs/report.pdf")]

    removed = FakeS3Client([_obj("docs/a.md", "etag-md")], {"docs/a.md": "Alpha"})
    outcome = await connector_service.sync_source(
        source.id, s3_client=removed, uploader=_noop_uploader, processor=_noop_processor
    )
    assert outcome.pruned == 1
    item = (await _items(factory, source.id))[_url("docs/report.pdf")]
    assert item.status == "not_found" and item.error == "not_in_s3"
    assert item.document_id == before.document_id
    assert item.content_sha256 == _sha_bytes(PDF_BYTES)
    async with factory() as db:
        remaining = {
            doc.filename: doc for doc in (await db.execute(select(Document))).scalars().all()
        }
    assert set(remaining) == {"a.txt", "report.pdf"}


@pytest.mark.asyncio
async def test_binary_fetch_failure_is_isolated(factory):
    objects = [_obj("docs/a.md", "etag-a"), _obj("docs/report.pdf", "etag-pdf")]
    client = FakeS3Client(
        objects,
        {"docs/a.md": "Alpha", "docs/report.pdf": PDF_BYTES},
        get_errors={"docs/report.pdf": ConnectorFetchError("s3_file_too_large", "超限")},
    )
    source = await _create(factory)
    outcome = await connector_service.sync_source(
        source.id, s3_client=client, uploader=_noop_uploader, processor=_noop_processor
    )
    assert outcome.status == "partial"
    assert (outcome.ok, outcome.failed) == (1, 1)
    assert outcome.errors == ["s3_file_too_large"]
    items = await _items(factory, source.id)
    pdf_item = items[_url("docs/report.pdf")]
    assert pdf_item.status == "error" and pdf_item.retry_count == 1
    assert "s3_file_too_large" in (pdf_item.error or "")
    assert pdf_item.document_id is None
    async with factory() as db:
        docs = {doc.filename for doc in (await db.execute(select(Document))).scalars().all()}
    assert docs == {"a.txt"}


@pytest.mark.asyncio
async def test_prepare_binary_document_bounds_filename_and_rejects_bad_input():
    uploader = _RecordingUploader()
    source = SimpleNamespace(organization_id=ORG1)
    long_key = "docs/" + "长" * 300 + ".pdf"
    prepared = await ConnectorService._prepare_binary_document(
        source, long_key, PDF_BYTES, uploader
    )
    assert prepared.file_type is DocumentType.PDF
    assert prepared.mime_type == "application/pdf"
    assert prepared.text_length == 0
    assert prepared.digest == _sha_bytes(PDF_BYTES)
    assert prepared.object_name == f"connector/{ORG1}/{_sha_bytes(PDF_BYTES)}.pdf"
    assert len(prepared.filename) == 255
    assert uploader.calls[0]["data"] == PDF_BYTES
    assert uploader.calls[0]["content_type"] == "application/pdf"

    with pytest.raises(ConnectorFetchError) as exc:
        await ConnectorService._prepare_binary_document(source, "docs/empty.pdf", b"", uploader)
    assert exc.value.code == "s3_empty_content"

    # 批次三十六：XLSX/PPTX 映射到 EXCEL/PPT 且原始字节不改写。
    xlsx = await ConnectorService._prepare_binary_document(
        source, "docs/data.xlsx", XLSX_BYTES, uploader
    )
    assert xlsx.file_type is DocumentType.EXCEL
    assert xlsx.mime_type == XLSX_MIME
    assert xlsx.object_name == f"connector/{ORG1}/{_sha_bytes(XLSX_BYTES)}.xlsx"
    assert uploader.calls[-1]["data"] == XLSX_BYTES
    assert uploader.calls[-1]["content_type"] == XLSX_MIME

    pptx = await ConnectorService._prepare_binary_document(
        source, "docs/slides.pptx", PPTX_BYTES, uploader
    )
    assert pptx.file_type is DocumentType.PPT
    assert pptx.mime_type == PPTX_MIME
    assert pptx.object_name == f"connector/{ORG1}/{_sha_bytes(PPTX_BYTES)}.pptx"
    assert uploader.calls[-1]["data"] == PPTX_BYTES
    assert uploader.calls[-1]["content_type"] == PPTX_MIME

    # 旧版二进制 .xls 不在白名单：发现阶段已过滤，这里防御性拒绝。
    with pytest.raises(ConnectorFetchError) as exc:
        await ConnectorService._prepare_binary_document(
            source, "docs/legacy.xls", b"PK\x03\x04", uploader
        )
    assert exc.value.code == "s3_error"


@pytest.mark.asyncio
async def test_prepared_documents_retain_no_payload_bytes():
    """M1 回归：prepare 完成后只保留元数据，绝不驻留对象 payload。

    20MB 二进制 × 500 对象若在 _ItemOutcome.prepared 里各留一份，单次同步会驻留
    约 10GB；这里直接探测 _PreparedDocument 的每个字段都不含 bytes。
    """
    uploader = _DiscardingUploader()
    source = SimpleNamespace(organization_id=ORG1)
    prepared_docs = []
    raws = [PDF_BYTES + str(index).encode() for index in range(3)]
    for index, raw in enumerate(raws):
        prepared_docs.append(
            await ConnectorService._prepare_binary_document(
                source, f"docs/report{index}.pdf", raw, uploader
            )
        )
    text_result = FetchResult(
        final_url="https://example.com/docs/a",
        status_code=200,
        etag=None,
        last_modified=None,
        content_type="text/plain",
        text="Alpha",
        title=None,
        sha256=None,
    )
    prepared_docs.append(await ConnectorService._prepare_document(source, text_result, uploader))

    assert uploader.calls == 4
    retained_bytes = 0
    for prepared in prepared_docs:
        assert not hasattr(prepared, "content")
        for field in dataclasses.fields(prepared):
            value = getattr(prepared, field.name)
            assert not isinstance(value, (bytes, bytearray)), field.name
            if isinstance(value, (bytes, bytearray)):
                retained_bytes += len(value)
    assert retained_bytes == 0

    assert [prepared.file_size for prepared in prepared_docs[:3]] == [len(raw) for raw in raws]
    assert prepared_docs[0].md5_hash == _md5_bytes(raws[0])
    assert prepared_docs[0].digest == _sha_bytes(raws[0])
    assert prepared_docs[3].file_size == len(b"Alpha")
    assert prepared_docs[3].md5_hash == _md5_bytes(b"Alpha")


@pytest.mark.asyncio
async def test_removed_object_not_in_s3_preserves_document_and_regression(factory):
    objects = [_obj("docs/a.md", "etag-a"), _obj("docs/b.txt", "etag-b")]
    contents = {"docs/a.md": "Alpha", "docs/b.txt": "Beta"}
    source = await _create(factory)
    await _sync(source, FakeS3Client(objects, contents))
    before = (await _items(factory, source.id))[_url("docs/b.txt")]

    removed_client = FakeS3Client([_obj("docs/a.md", "etag-a")], {"docs/a.md": "Alpha"})
    outcome = await _sync(source, removed_client)
    assert outcome.pruned == 1
    assert (outcome.ok, outcome.unchanged, outcome.failed) == (1, 1, 0)
    assert removed_client.get_calls == []
    item = (await _items(factory, source.id))[_url("docs/b.txt")]
    assert item.status == "not_found" and item.error == "not_in_s3"
    assert item.document_id == before.document_id
    assert item.etag == "etag-b" and item.content_sha256 == before.content_sha256

    regression_client = FakeS3Client(objects, contents)
    outcome = await _sync(source, regression_client)
    assert outcome.unchanged == 2
    assert regression_client.get_calls == []
    item = (await _items(factory, source.id))[_url("docs/b.txt")]
    assert item.status == "active" and item.error is None


@pytest.mark.asyncio
async def test_discovery_failure_changes_nothing(factory):
    objects = [_obj("docs/a.md", "etag-a")]
    source = await _create(factory)
    await _sync(source, FakeS3Client(objects, {"docs/a.md": "Alpha"}))
    before = await _items(factory, source.id)

    for code in ("s3_rate_limited", "s3_too_many_files", "s3_empty", "s3_auth"):
        failing = FakeS3Client(list_error=ConnectorFetchError(code, "失败"))
        outcome = await _sync(source, failing)
        assert outcome.status == "failed"
        assert outcome.skipped_reason == "discovery_failed"
        assert outcome.errors == [code]
        assert failing.get_calls == []
        after = await _items(factory, source.id)
        assert set(after) == set(before)
        for url, item in after.items():
            assert item.status == "active" and item.etag == before[url].etag
        updated_source = await _source(factory, source.id)
        assert f"s3_discovery_failed: {code}" in (updated_source.last_error or "")


@pytest.mark.asyncio
async def test_per_object_failure_isolated(factory):
    objects = [_obj("docs/a.md", "etag-a"), _obj("docs/b.txt", "etag-b")]
    contents = {"docs/a.md": "Alpha", "docs/b.txt": "Beta"}
    source = await _create(factory)
    await _sync(source, FakeS3Client(objects, contents))

    changed_objects = [_obj("docs/a.md", "etag-a"), _obj("docs/b.txt", "etag-b2")]
    client = FakeS3Client(
        changed_objects,
        {"docs/a.md": "Alpha", "docs/b.txt": "Beta v2"},
        get_errors={"docs/b.txt": ConnectorFetchError("s3_auth", "认证失败")},
    )
    outcome = await _sync(source, client)
    assert outcome.status == "partial"
    assert (outcome.ok, outcome.failed) == (1, 1)
    items = await _items(factory, source.id)
    assert items[_url("docs/b.txt")].retry_count == 1
    assert "s3_auth" in (items[_url("docs/b.txt")].error or "")
    assert items[_url("docs/a.md")].retry_count == 0


@pytest.mark.asyncio
async def test_credentials_decrypt_failure_is_discovery_failure(factory, monkeypatch):
    objects = [_obj("docs/a.md", "etag-a")]
    source = await _create(factory)
    await _sync(source, FakeS3Client(objects, {"docs/a.md": "Alpha"}))
    before = await _items(factory, source.id)

    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", Fernet.generate_key().decode())
    client = FakeS3Client(objects, {"docs/a.md": "Alpha"})
    outcome = await _sync(source, client)
    assert outcome.status == "failed"
    assert outcome.errors == ["s3_credentials_error"]
    assert client.list_calls == []
    after = await _items(factory, source.id)
    assert set(after) == set(before)


@pytest.mark.asyncio
async def test_credentials_rotation_during_discovery_skips_and_keeps_items(factory):
    objects = [_obj("docs/a.md", "etag-a")]
    source = await _create(factory)
    await _sync(source, FakeS3Client(objects, {"docs/a.md": "v1"}))
    before = await _items(factory, source.id)

    async def rotate_credentials() -> None:
        async with factory() as db:
            row = await db.get(KnowledgeSource, source.id)
            row.s3_access_key_ciphertext = encrypt_secret("ROTATED_ACCESS")
            row.s3_secret_key_ciphertext = encrypt_secret("ROTATED_SECRET")
            await db.commit()

    client = FakeS3Client(objects, {"docs/a.md": "v2"}, on_list=rotate_credentials)
    outcome = await _sync(source, client)
    assert outcome.status == "skipped"
    assert outcome.skipped_reason == "source_changed"
    assert client.get_calls == []
    after = await _items(factory, source.id)
    assert set(after) == set(before)
    assert after[_url("docs/a.md")].etag == before[_url("docs/a.md")].etag
    assert after[_url("docs/a.md")].document_id == before[_url("docs/a.md")].document_id


@pytest.mark.asyncio
async def test_credentials_clear_during_discovery_skips_and_keeps_items(factory):
    objects = [_obj("docs/a.md", "etag-a")]
    source = await _create(factory)
    await _sync(source, FakeS3Client(objects, {"docs/a.md": "v1"}))
    before = await _items(factory, source.id)

    async def clear_credentials() -> None:
        async with factory() as db:
            row = await db.get(KnowledgeSource, source.id)
            row.s3_access_key_ciphertext = None
            row.s3_secret_key_ciphertext = None
            await db.commit()

    client = FakeS3Client(objects, {"docs/a.md": "v2"}, on_list=clear_credentials)
    outcome = await _sync(source, client)
    assert outcome.status == "skipped"
    assert outcome.skipped_reason == "source_changed"
    assert client.get_calls == []
    assert set(await _items(factory, source.id)) == set(before)


@pytest.mark.asyncio
async def test_endpoint_or_bucket_or_prefix_change_during_discovery_skips(factory):
    objects = [_obj("docs/a.md", "etag-a")]
    source = await _create(factory)
    await _sync(source, FakeS3Client(objects, {"docs/a.md": "v1"}))
    before = await _items(factory, source.id)

    def mutator(column: str, value: object):
        async def mutate() -> None:
            async with factory() as db:
                row = await db.get(KnowledgeSource, source.id)
                setattr(row, column, value)
                await db.commit()

        return mutate

    for column, value in (
        ("s3_endpoint", "https://1.1.1.1:9000"),
        ("s3_bucket", "other-bucket"),
        ("s3_prefix", "other/"),
    ):
        client = FakeS3Client(objects, {"docs/a.md": "v2"}, on_list=mutator(column, value))
        outcome = await _sync(source, client)
        assert outcome.status == "skipped"
        assert outcome.skipped_reason == "source_changed"
        assert client.get_calls == []
        assert set(await _items(factory, source.id)) == set(before)
        # 恢复原配置供下一轮使用。
        async with factory() as db:
            row = await db.get(KnowledgeSource, source.id)
            row.s3_endpoint = ENDPOINT
            row.s3_bucket = BUCKET
            row.s3_prefix = PREFIX
            await db.commit()


@pytest.mark.asyncio
async def test_lock_lost_after_discovery_aborts_without_changes(factory):
    objects = [_obj("docs/a.md", "etag-a")]
    source = await _create(factory)
    await _sync(source, FakeS3Client(objects, {"docs/a.md": "v1"}))
    before = await _items(factory, source.id)

    async def steal_lock() -> None:
        async with factory() as db:
            row = await db.get(KnowledgeSource, source.id)
            row.sync_lock_token = "other-process-token"
            await db.commit()

    client = FakeS3Client(objects, {"docs/a.md": "v2"}, on_list=steal_lock)
    outcome = await _sync(source, client)
    assert outcome.status == "skipped"
    assert outcome.skipped_reason == "lock_lost"
    assert client.get_calls == []
    after = await _items(factory, source.id)
    assert set(after) == set(before)
    assert after[_url("docs/a.md")].etag == before[_url("docs/a.md")].etag


# ── 阶段 3 复检：同步期间配置变更不得落旧游标 ────────────────────────


@pytest.mark.asyncio
async def test_config_change_during_phase2_skips_without_stale_cursors(factory):
    objects = [_obj("docs/a.md", "etag-a"), _obj("docs/b.txt", "etag-b")]
    contents = {"docs/a.md": "Alpha", "docs/b.txt": "Beta"}
    source = await _create(factory)
    await _sync(source, FakeS3Client(objects, contents))
    before = await _items(factory, source.id)

    def mutator(column: str, value: object):
        async def mutate() -> None:
            async with factory() as db:
                row = await db.get(KnowledgeSource, source.id)
                setattr(row, column, value)
                await db.commit()

        return mutate

    changed_objects = [_obj("docs/a.md", "etag-a"), _obj("docs/b.txt", "etag-b2")]
    changed_contents = {"docs/a.md": "Alpha", "docs/b.txt": "Beta v2"}
    for column, value in (
        ("s3_endpoint", "https://1.1.1.1:9000"),
        ("s3_bucket", "other-bucket"),
        ("s3_prefix", "other/"),
    ):
        client = FakeS3Client(changed_objects, changed_contents, on_get=mutator(column, value))
        outcome = await _sync(source, client)
        assert outcome.status == "skipped"
        assert outcome.skipped_reason == "source_changed"
        # 阶段 2 已经下载了变化对象，但阶段 3 复检发现配置变更 → 结果不落库。
        assert client.get_calls == ["docs/b.txt"]
        after = await _items(factory, source.id)
        assert after[_url("docs/b.txt")].etag == before[_url("docs/b.txt")].etag
        assert after[_url("docs/b.txt")].document_id == before[_url("docs/b.txt")].document_id
        assert after[_url("docs/b.txt")].content_sha256 == before[_url("docs/b.txt")].content_sha256
        updated_source = await _source(factory, source.id)
        assert "同步期间被修改" in (updated_source.last_error or "")

        # 恢复原配置供下一轮使用。
        async with factory() as db:
            row = await db.get(KnowledgeSource, source.id)
            row.s3_endpoint = ENDPOINT
            row.s3_bucket = BUCKET
            row.s3_prefix = PREFIX
            await db.commit()


@pytest.mark.asyncio
async def test_credential_rotation_during_phase2_skips_without_stale_cursors(factory):
    objects = [_obj("docs/b.txt", "etag-b")]
    contents = {"docs/b.txt": "Beta"}
    source = await _create(factory)
    await _sync(source, FakeS3Client(objects, contents))
    before = (await _items(factory, source.id))[_url("docs/b.txt")]

    async def rotate_credentials() -> None:
        async with factory() as db:
            row = await db.get(KnowledgeSource, source.id)
            row.s3_access_key_ciphertext = encrypt_secret("ROTATED_ACCESS")
            row.s3_secret_key_ciphertext = encrypt_secret("ROTATED_SECRET")
            await db.commit()

    client = FakeS3Client(
        [_obj("docs/b.txt", "etag-b2")],
        {"docs/b.txt": "Beta v2"},
        on_get=rotate_credentials,
    )
    outcome = await _sync(source, client)
    assert outcome.status == "skipped"
    assert outcome.skipped_reason == "source_changed"
    assert client.get_calls == ["docs/b.txt"]
    after = (await _items(factory, source.id))[_url("docs/b.txt")]
    assert after.etag == before.etag
    assert after.document_id == before.document_id
    assert after.content_sha256 == before.content_sha256
    assert "同步期间被修改" in ((await _source(factory, source.id)).last_error or "")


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

    result = await connector_service._reconcile_s3_items(
        source.id,
        token,
        [_obj("docs/a.md", "etag-a")],
        expected_endpoint=ENDPOINT,
        expected_bucket=BUCKET,
        expected_prefix=PREFIX,
        expected_credentials_fingerprint=cs_mod.s3_credentials_fingerprint(
            (await _source(factory, source.id)).s3_access_key_ciphertext,
            (await _source(factory, source.id)).s3_secret_key_ciphertext,
        ),
    )
    assert result.error_code is None and result.skipped_reason is None
    assert [snapshot.normalized_url for snapshot in result.snapshots] == [_url("docs/a.md")]
    assert flaky.calls == 2
    assert set(await _items(factory, source.id)) == {_url("docs/a.md")}
