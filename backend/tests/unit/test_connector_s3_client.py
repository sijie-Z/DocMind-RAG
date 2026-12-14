"""批次三十：S3/MinIO 客户端与 endpoint SSRF 校验（完全离线）。

覆盖：endpoint 语法/字面量/DNS 逐地址校验（元数据/环回/链路本地始终拒绝；私网仅
显式开关放行；NAT64/IPv4 兼容拒绝）；bucket/prefix/region/凭据线性校验；ListObjects
过滤/排序/上限/空结果；get_object 字节上限/html 抽取/UTF-8 失败/空内容；S3Error
映射为稳定错误码且不泄露凭据/响应体；HTTP 层不跟随重定向。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import urllib3
from minio.error import S3Error

from app.services.connector_fetch import ConnectorFetchError
from app.services.connector_s3 import (
    S3ConnectorClient,
    S3ValidationError,
    build_default_s3_client,
    is_s3_binary_key,
    is_s3_doc_key,
    normalize_s3_bucket,
    normalize_s3_etag,
    normalize_s3_prefix,
    normalize_s3_region,
    parse_s3_endpoint,
    s3_binary_mime_type,
    s3_item_url,
    validate_s3_access_key,
    validate_s3_endpoint,
    validate_s3_secret_key,
)

PUBLIC_ENDPOINT = "https://8.8.8.8:9000"
SECRET = "S3_SECRET_VALUE_SHOULD_NEVER_LEAK"
ACCESS = "S3_ACCESS_VALUE_SHOULD_NEVER_LEAK"


def _resolver(mapping: dict[str, list[str]], *, error: Exception | None = None):
    async def resolve(host: str, port: int) -> list[str]:
        if error is not None:
            raise error
        return list(mapping.get(host, []))

    return resolve


# ── endpoint 语法 ────────────────────────────────────────────────────


def test_parse_endpoint_normalizes_and_accepts_non_default_ports():
    https = parse_s3_endpoint(" HTTPS://MinIO.Example.COM. ")
    assert https.scheme == "https"
    assert https.host == "minio.example.com"
    assert https.port == 443
    assert https.secure is True
    assert https.normalized == "https://minio.example.com"
    assert https.host_port == "minio.example.com:443"

    http = parse_s3_endpoint("http://minio.example.com:9000/")
    assert http.secure is False
    assert http.port == 9000
    assert http.normalized == "http://minio.example.com:9000"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "ftp://minio.example.com",
        "minio.example.com:9000",
        "https://user:pass@minio.example.com",
        "https://minio.example.com?x=1",
        "https://minio.example.com#frag",
        "https://minio.example.com:9000/api",
        "https://minio.example.com:0",
        "https://minio.example.com:70000",
        "https://min io.example.com",
        "https://minio.example.com\\path",
        "https://" + "a" * 600,
    ],
)
def test_parse_endpoint_rejects_invalid_forms(raw):
    with pytest.raises(S3ValidationError):
        parse_s3_endpoint(raw)


def test_parse_endpoint_rejects_localhost_and_metadata_host_names():
    for raw in (
        "http://localhost:9000",
        "http://127.0.0.1:9000",
        "http://[::1]:9000",
        "http://metadata.google.internal",
        "http://metadata",
        "http://instance-data.ec2.internal",
        "http://foo.localhost",
    ):
        with pytest.raises(S3ValidationError):
            parse_s3_endpoint(raw)


def test_endpoint_validation_messages_never_echo_input():
    """422/校验错误文案必须通用：绝不回显 endpoint（可能含 userinfo/password）。"""
    with pytest.raises(S3ValidationError) as exc:
        parse_s3_endpoint("https://user:supersecret@minio.example.com:9000")
    assert str(exc.value) == "S3 endpoint 不合法"
    assert "supersecret" not in str(exc.value)

    with pytest.raises(S3ValidationError) as exc:
        parse_s3_endpoint("https://user:supersecret@" + "a" * 600)
    assert str(exc.value) == "S3 endpoint 不合法"
    assert "supersecret" not in str(exc.value)


# ── endpoint 地址/DNS 校验 ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_endpoint_public_literal_and_hostname_accepted():
    literal = await validate_s3_endpoint("https://8.8.8.8:9000", allow_private_endpoints=False)
    assert literal.addresses == ("8.8.8.8",)

    resolver = _resolver({"minio.example.com": ["8.8.8.8", "2606:4700:4700::1111"]})
    hostname = await validate_s3_endpoint(
        "https://minio.example.com:9000",
        allow_private_endpoints=False,
        resolver=resolver,
    )
    assert hostname.addresses == ("8.8.8.8", "2606:4700:4700::1111")


@pytest.mark.asyncio
async def test_endpoint_dns_every_address_is_validated():
    # 解析结果中混入一个私网地址：即使首选是公网也必须拒绝。
    resolver = _resolver({"minio.example.com": ["8.8.8.8", "10.0.0.5"]})
    with pytest.raises(S3ValidationError):
        await validate_s3_endpoint(
            "https://minio.example.com:9000",
            allow_private_endpoints=False,
            resolver=resolver,
        )


@pytest.mark.asyncio
async def test_endpoint_dns_failures_are_bounded():
    with pytest.raises(S3ValidationError):
        await validate_s3_endpoint(
            "https://minio.example.com:9000",
            allow_private_endpoints=False,
            resolver=_resolver({}, error=OSError("boom")),
        )
    with pytest.raises(S3ValidationError):
        await validate_s3_endpoint(
            "https://minio.example.com:9000",
            allow_private_endpoints=False,
            resolver=_resolver({"minio.example.com": []}),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint",
    [
        "http://127.0.0.1:9000",
        "http://[::1]:9000",
        "http://169.254.169.254:80",
        "http://[fd00:ec2::254]:80",
        "http://[fe80::1]:9000",
    ],
)
async def test_endpoint_loopback_link_local_metadata_always_blocked(endpoint):
    for allow_private in (False, True):
        with pytest.raises(S3ValidationError):
            await validate_s3_endpoint(endpoint, allow_private_endpoints=allow_private)


@pytest.mark.asyncio
async def test_endpoint_private_requires_explicit_switch():
    for endpoint in (
        "http://10.0.0.5:9000",
        "http://172.16.0.10:9000",
        "http://192.168.1.20:9000",
        "http://[fd12:3456::1]:9000",
    ):
        with pytest.raises(S3ValidationError):
            await validate_s3_endpoint(endpoint, allow_private_endpoints=False)
        allowed = await validate_s3_endpoint(endpoint, allow_private_endpoints=True)
        assert allowed.addresses

    # ULA 私网同样遵循开关。
    with pytest.raises(S3ValidationError):
        await validate_s3_endpoint("http://[fd12:3456::1]:9000", allow_private_endpoints=False)


@pytest.mark.asyncio
async def test_endpoint_ipv4_mapped_and_nat64_are_blocked():
    with pytest.raises(S3ValidationError):
        await validate_s3_endpoint("http://[::ffff:10.0.0.5]:9000", allow_private_endpoints=False)
    # NAT64 即使内嵌公网 IPv4 也始终拒绝（避免绕过私网/元数据判定）。
    with pytest.raises(S3ValidationError):
        await validate_s3_endpoint("http://[64:ff9b::808:808]:9000", allow_private_endpoints=True)


@pytest.mark.asyncio
async def test_endpoint_private_switch_is_read_from_settings(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS", False)
    with pytest.raises(S3ValidationError):
        await validate_s3_endpoint("http://10.0.0.5:9000")
    monkeypatch.setattr(settings, "CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS", True)
    endpoint = await validate_s3_endpoint("http://10.0.0.5:9000")
    assert endpoint.normalized == "http://10.0.0.5:9000"


# ── bucket / prefix / region / 凭据 / 键 ─────────────────────────────


def test_bucket_validation():
    assert normalize_s3_bucket(" docs-bucket ") == "docs-bucket"
    assert normalize_s3_bucket("my.docs.bucket") == "my.docs.bucket"
    assert normalize_s3_bucket("a" * 63) == "a" * 63
    assert normalize_s3_bucket("a-b.c-d") == "a-b.c-d"
    for bad in (
        "",
        "ab",
        "A" * 3,
        "-docs",
        "docs-",
        "docs..bucket",
        "docs.-bucket",
        "docs.bucket-",
        "docs_bucket",
        "xn--docs",
        "sthree-docs",
        "amzn-s3-demo-bucket",
        "192.168.1.1",
        "a" * 64,
        None,
        123,
    ):
        with pytest.raises(S3ValidationError):
            normalize_s3_bucket(bad)


def test_prefix_validation():
    assert normalize_s3_prefix(None) is None
    assert normalize_s3_prefix("   ") is None
    assert normalize_s3_prefix(" docs/ ") == "docs/"
    with pytest.raises(S3ValidationError):
        normalize_s3_prefix("/docs")
    with pytest.raises(S3ValidationError):
        normalize_s3_prefix("a" * 501)
    with pytest.raises(S3ValidationError):
        normalize_s3_prefix("docs/\x00")


def test_region_and_credential_validation():
    assert normalize_s3_region(None) is None
    assert normalize_s3_region("  ") is None
    assert normalize_s3_region(" us-east-1 ") == "us-east-1"
    with pytest.raises(S3ValidationError):
        normalize_s3_region("a" * 65)
    with pytest.raises(S3ValidationError):
        normalize_s3_region("us east 1")

    assert validate_s3_access_key(" AKIA123 ") == "AKIA123"
    # secret key 必须逐字符保留（不 strip）：前后空格是凭据的一部分。
    assert validate_s3_secret_key(" s3cr3t+/= ") == " s3cr3t+/= "
    assert validate_s3_secret_key("  spaced secret  ") == "  spaced secret  "
    for bad in ("", "   ", "a" * 501, "bad\x00key", None):
        with pytest.raises(S3ValidationError):
            validate_s3_access_key(bad)
    for bad in ("", "   ", "a" * 501, "bad\x00key", None):
        with pytest.raises(S3ValidationError):
            validate_s3_secret_key(bad)


def test_doc_key_filter_and_etag_normalization():
    for key in (
        "a.md",
        "a.MARKDOWN",
        "b.txt",
        "c.html",
        "d.htm",
        "e.rst",
        "f.csv",
        "g.json",
        "docs/report.PDF",
        "docs/spec.docx",
        "a.xlsx",
        "docs/slides.PPTX",
    ):
        assert is_s3_doc_key(key)
    # 旧版二进制 .doc/.xls 与其它非白名单扩展名仍不同步；目录占位与不安全键继续拒绝。
    for key in (
        "docs/",
        ".md",
        "",
        "a" * 1100,
        "a\x00.md",
        None,
        "a.doc",
        "a.xls",
        "a.exe",
        "a.pdf/",
    ):
        assert not is_s3_doc_key(key)

    assert is_s3_binary_key("docs/report.PDF")
    assert is_s3_binary_key("docs/spec.DOCX")
    assert is_s3_binary_key("docs/data.XLSX")
    assert is_s3_binary_key("docs/slides.PPTX")
    assert not is_s3_binary_key("a.md")
    assert not is_s3_binary_key(".pdf")
    assert not is_s3_binary_key("a.doc")
    assert not is_s3_binary_key("a.xls")
    assert s3_binary_mime_type("a.pdf") == "application/pdf"
    assert (
        s3_binary_mime_type("a.docx")
        == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    assert (
        s3_binary_mime_type("a.xlsx")
        == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert (
        s3_binary_mime_type("a.pptx")
        == "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    )
    assert s3_binary_mime_type("a.md") is None

    assert normalize_s3_etag('"abc123"') == "abc123"
    assert normalize_s3_etag(" abc123 ") == "abc123"
    assert normalize_s3_etag(None) is None
    assert normalize_s3_etag("") is None
    assert s3_item_url("docs-bucket", "a/b.md") == "s3://docs-bucket/a/b.md"


# ── fake Minio SDK ───────────────────────────────────────────────────


class FakeObject:
    def __init__(self, key: str, size: int = 10, etag: str | None = '"etag-1"', modified=None):
        self.object_name = key
        self.size = size
        self.etag = etag
        self.last_modified = modified


class FakeResponse:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._position = 0
        self.closed = False
        self.released = False

    def read(self, amount: int = -1) -> bytes:
        if amount is None or amount < 0:
            chunk = self._data[self._position :]
            self._position = len(self._data)
            return chunk
        chunk = self._data[self._position : self._position + amount]
        self._position += len(chunk)
        return chunk

    def close(self) -> None:
        self.closed = True

    def release_conn(self) -> None:
        self.released = True


class FakeMinio:
    def __init__(
        self,
        objects: list[FakeObject] | None = None,
        contents: dict[str, bytes] | None = None,
        *,
        list_error: Exception | None = None,
        get_error: Exception | None = None,
    ) -> None:
        self.objects = list(objects or [])
        self.contents = dict(contents or {})
        self.list_error = list_error
        self.get_error = get_error
        self.list_calls: list[dict] = []
        self.get_calls: list[str] = []
        self.responses: list[FakeResponse] = []

    def list_objects(self, bucket_name, prefix=None, recursive=False):
        self.list_calls.append({"bucket": bucket_name, "prefix": prefix, "recursive": recursive})
        if self.list_error is not None:
            raise self.list_error
        return [obj for obj in self.objects if prefix is None or obj.object_name.startswith(prefix)]

    def get_object(self, bucket_name, object_name, **_kwargs):
        self.get_calls.append(object_name)
        if self.get_error is not None:
            raise self.get_error
        response = FakeResponse(self.contents[object_name])
        self.responses.append(response)
        return response


def _client(minio: FakeMinio, **kwargs) -> tuple[S3ConnectorClient, dict]:
    captured: dict = {}

    def factory(**factory_kwargs):
        captured.update(factory_kwargs)
        return minio

    kwargs.setdefault("allow_private_endpoints", False)
    kwargs.setdefault("max_files", 500)
    kwargs.setdefault("max_file_bytes", 2_000_000)
    kwargs.setdefault("max_binary_bytes", 2_000_000)
    return S3ConnectorClient(client_factory=factory, **kwargs), captured


async def _list(client: S3ConnectorClient, endpoint: str = PUBLIC_ENDPOINT):
    return await client.list_objects(
        endpoint,
        "docs-bucket",
        "docs/",
        access_key=ACCESS,
        secret_key=SECRET,
        region="us-east-1",
    )


# ── list_objects ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_objects_filters_sorts_and_passes_credentials():
    modified = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    minio = FakeMinio(
        [
            FakeObject("docs/z.txt", 5, '"e-z"', modified),
            FakeObject("docs/a.md", 7, "e-a", None),
            FakeObject("docs/report.pdf", 11, '"e-pdf"'),
            FakeObject("docs/data.xlsx"),
            FakeObject("docs/slides.pptx"),
            FakeObject("docs/dir/"),
            FakeObject("docs/sub/b.HTML", 9, '"e-b"'),
            FakeObject("other.md"),
        ]
    )
    client, captured = _client(minio)
    objects = await _list(client)
    assert [obj.key for obj in objects] == [
        "docs/a.md",
        "docs/data.xlsx",
        "docs/report.pdf",
        "docs/slides.pptx",
        "docs/sub/b.HTML",
        "docs/z.txt",
    ]
    assert objects[0].etag == "e-a"
    assert objects[2].etag == "e-pdf"
    assert objects[4].etag == "e-b"
    assert objects[5].last_modified == modified.isoformat()
    assert minio.list_calls == [{"bucket": "docs-bucket", "prefix": "docs/", "recursive": True}]
    assert captured["access_key"] == ACCESS
    assert captured["secret_key"] == SECRET
    assert captured["region"] == "us-east-1"
    assert captured["endpoint"].normalized == "https://8.8.8.8:9000"


@pytest.mark.asyncio
async def test_list_objects_cap_fails_instead_of_truncating():
    minio = FakeMinio([FakeObject(f"docs/{i:03d}.md") for i in range(3)])
    client, _ = _client(minio, max_files=2)
    with pytest.raises(ConnectorFetchError) as exc:
        await _list(client)
    assert exc.value.code == "s3_too_many_files"
    assert "对象数超过上限" in str(exc.value)
    assert "文本对象" not in str(exc.value)


@pytest.mark.asyncio
async def test_list_objects_empty_fails():
    client, _ = _client(FakeMinio([FakeObject("docs/legacy.doc")]))
    with pytest.raises(ConnectorFetchError) as exc:
        await _list(client)
    assert exc.value.code == "s3_empty"
    assert "可导入的对象" in str(exc.value)
    assert "文本对象" not in str(exc.value)


@pytest.mark.asyncio
async def test_list_objects_rejects_private_endpoint_by_default():
    minio = FakeMinio([FakeObject("docs/a.md")])
    client, _ = _client(minio, allow_private_endpoints=False)
    with pytest.raises(ConnectorFetchError) as exc:
        await _list(client, endpoint="http://10.0.0.5:9000")
    assert exc.value.code == "s3_endpoint_invalid"
    assert minio.list_calls == []

    allowed, _ = _client(minio, allow_private_endpoints=True)
    objects = await _list(allowed, endpoint="http://10.0.0.5:9000")
    assert [obj.key for obj in objects] == ["docs/a.md"]


# ── get_object ───────────────────────────────────────────────────────


async def _get(client: S3ConnectorClient, key: str):
    return await client.get_object(
        PUBLIC_ENDPOINT,
        "docs-bucket",
        key,
        access_key=ACCESS,
        secret_key=SECRET,
        region=None,
    )


@pytest.mark.asyncio
async def test_get_object_text_and_size_cap():
    minio = FakeMinio(contents={"docs/a.md": b"# Hello\nworld\n"})
    client, _ = _client(minio)
    content = await _get(client, "docs/a.md")
    assert content.text == "# Hello\nworld"
    assert content.title is None
    assert content.byte_length == len(b"# Hello\nworld\n")
    assert minio.responses[0].closed is True
    assert minio.responses[0].released is True

    oversized = FakeMinio(contents={"docs/a.md": b"x" * 11})
    client, _ = _client(oversized, max_file_bytes=10)
    with pytest.raises(ConnectorFetchError) as exc:
        await _get(client, "docs/a.md")
    assert exc.value.code == "s3_file_too_large"
    assert oversized.responses[0].closed is True


@pytest.mark.asyncio
async def test_get_object_html_extraction_and_title():
    html = b"<html><head><title>Doc Title</title></head><body><h1>Hi</h1><script>x</script></body></html>"
    minio = FakeMinio(contents={"docs/page.html": html})
    client, _ = _client(minio)
    content = await _get(client, "docs/page.html")
    assert "Hi" in content.text
    assert "script" not in content.text
    assert content.title == "Doc Title"


@pytest.mark.asyncio
async def test_get_object_decode_and_empty_content_failures():
    minio = FakeMinio(contents={"docs/bad.txt": b"\xff\xfe\x00"})
    client, _ = _client(minio)
    with pytest.raises(ConnectorFetchError) as exc:
        await _get(client, "docs/bad.txt")
    assert exc.value.code == "s3_decode"

    empty = FakeMinio(contents={"docs/empty.txt": b"   \n"})
    client, _ = _client(empty)
    with pytest.raises(ConnectorFetchError) as exc:
        await _get(client, "docs/empty.txt")
    assert exc.value.code == "s3_empty_content"


@pytest.mark.asyncio
async def test_get_object_rejects_invalid_key():
    client, _ = _client(FakeMinio(contents={}))
    with pytest.raises(ConnectorFetchError) as exc:
        await _get(client, "docs/\x00bad.md")
    assert exc.value.code == "s3_error"


# ── get_object：二进制文档（批次三十四）────────────────────────────


# 含非法 UTF-8 字节：一旦被当文本解码必然失败，因此能钉住「原始字节」语义。
PDF_BYTES = b"%PDF-1.7\n%\xff\xfe\x00\n1 0 obj\n<< /Type /Catalog >>\nendobj\n"
DOCX_BYTES = b"PK\x03\x04\x14\x00\xff\xfe" + b"word/document.xml" * 3


@pytest.mark.asyncio
async def test_get_object_binary_returns_original_bytes_without_decoding():
    minio = FakeMinio(contents={"docs/report.pdf": PDF_BYTES})
    client, _ = _client(minio, max_file_bytes=5, max_binary_bytes=len(PDF_BYTES))
    content = await _get(client, "docs/report.pdf")
    assert content.text is None
    assert content.raw == PDF_BYTES
    assert content.byte_length == len(PDF_BYTES)
    assert b"\xff\xfe" in content.raw
    assert minio.responses[0].closed is True
    assert minio.responses[0].released is True

    docx = FakeMinio(contents={"docs/spec.DOCX": DOCX_BYTES})
    client, _ = _client(docx, max_file_bytes=5, max_binary_bytes=len(DOCX_BYTES))
    assert (await _get(client, "docs/spec.DOCX")).raw == DOCX_BYTES


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "mime"),
    [
        (
            "docs/data.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
        (
            "docs/slides.pptx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ),
    ],
)
async def test_get_object_ooxml_office_returns_original_bytes(key, mime):
    """批次三十六：XLSX/PPTX 与 PDF/DOCX 同一条原字节路径（绝不 UTF-8 解码）。"""
    payload = b"PK\x03\x04\x14\x00\xff\xfe" + key.encode() * 2
    minio = FakeMinio(contents={key: payload})
    client, _ = _client(minio, max_file_bytes=5, max_binary_bytes=len(payload))
    content = await _get(client, key)
    assert content.text is None
    assert content.raw == payload
    assert content.byte_length == len(payload)
    assert s3_binary_mime_type(key) == mime
    assert minio.responses[0].closed is True
    assert minio.responses[0].released is True


@pytest.mark.asyncio
async def test_get_object_binary_cap_uses_binary_limit_not_text_limit():
    payload = DOCX_BYTES
    oversized = FakeMinio(contents={"docs/spec.docx": payload})
    client, _ = _client(oversized, max_file_bytes=5, max_binary_bytes=len(payload) - 1)
    with pytest.raises(ConnectorFetchError) as exc:
        await _get(client, "docs/spec.docx")
    assert exc.value.code == "s3_file_too_large"
    assert oversized.responses[0].closed is True

    # 超过文本对象上限（5 字节）但不超过二进制上限：必须成功。
    allowed = FakeMinio(contents={"docs/spec.docx": payload})
    client, _ = _client(allowed, max_file_bytes=5, max_binary_bytes=len(payload))
    content = await _get(client, "docs/spec.docx")
    assert content.raw == payload
    assert len(content.raw) > 5


@pytest.mark.asyncio
async def test_get_object_binary_empty_content_fails():
    minio = FakeMinio(contents={"docs/empty.pdf": b""})
    client, _ = _client(minio)
    with pytest.raises(ConnectorFetchError) as exc:
        await _get(client, "docs/empty.pdf")
    assert exc.value.code == "s3_empty_content"
    assert minio.responses[0].closed is True


# ── 错误映射 ─────────────────────────────────────────────────────────


def _s3_error(status: int, code: str, message: str = "body SECRET") -> S3Error:
    response = SimpleNamespace(status=status, headers={})
    return S3Error(response, code, message, "/resource", "req", "host")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code", "expected", "not_found"),
    [
        (403, "AccessDenied", "s3_auth", False),
        (401, "InvalidAccessKeyId", "s3_auth", False),
        (429, "SlowDown", "s3_rate_limited", False),
        (503, "SlowDown", "s3_rate_limited", False),
        (404, "NoSuchKey", "s3_not_found", True),
        (404, "NoSuchBucket", "s3_not_found", True),
        (500, "InternalError", "s3_error", False),
    ],
)
async def test_s3_error_mapping_is_bounded(status, code, expected, not_found):
    minio = FakeMinio(list_error=_s3_error(status, code))
    client, _ = _client(minio)
    with pytest.raises(ConnectorFetchError) as exc:
        await _list(client)
    assert exc.value.code == expected
    assert exc.value.not_found is not_found
    assert SECRET not in str(exc.value)
    assert "SECRET" not in str(exc.value)
    assert code not in str(exc.value)


@pytest.mark.asyncio
async def test_network_and_unexpected_errors_map_to_bounded_codes():
    for error, expected in (
        (urllib3.exceptions.HTTPError("boom"), "s3_network_error"),
        (OSError("boom"), "s3_network_error"),
        (ValueError("boom"), "s3_error"),
    ):
        minio = FakeMinio(list_error=error)
        client, _ = _client(minio)
        with pytest.raises(ConnectorFetchError) as exc:
            await _list(client)
        assert exc.value.code == expected
        assert "boom" not in str(exc.value)


@pytest.mark.asyncio
async def test_rate_limit_failure_makes_exactly_one_sdk_call():
    """429 只允许一次 SDK 调用：限流必须立即有界失败，绝不重试风暴。

    只断言最终错误码无法发现「有限次数重试」；这里同时钉住 fake 客户端的调用次数。
    """
    list_minio = FakeMinio(list_error=_s3_error(429, "SlowDown"))
    client, _ = _client(list_minio)
    with pytest.raises(ConnectorFetchError) as list_exc:
        await _list(client)
    assert list_exc.value.code == "s3_rate_limited"
    assert len(list_minio.list_calls) == 1

    get_minio = FakeMinio(
        contents={"docs/a.md": b"text"},
        get_error=_s3_error(429, "SlowDown"),
    )
    client, _ = _client(get_minio)
    with pytest.raises(ConnectorFetchError) as get_exc:
        await _get(client, "docs/a.md")
    assert get_exc.value.code == "s3_rate_limited"
    assert len(get_minio.get_calls) == 1


# ── 重定向 / 默认工厂 ────────────────────────────────────────────────


def test_pool_manager_never_follows_redirects(monkeypatch):
    from app.services import connector_s3

    captured: dict = {}

    def fake_urlopen(self, method, url, redirect=True, **kwargs):
        captured["redirect"] = redirect
        captured["preload_content"] = kwargs.get("preload_content")
        return "response"

    monkeypatch.setattr(urllib3.PoolManager, "urlopen", fake_urlopen)
    pool = connector_s3._PinnedNoRedirectPoolManager(pinned_ip="8.8.8.8", max_body_bytes=100)
    assert pool.urlopen("GET", "https://example.com/") == "response"
    assert captured["redirect"] is False
    # 预载必须被关闭，否则超大 ListObjects/错误 XML 会在返回前被读进内存。
    assert captured["preload_content"] is False


def test_oversized_response_body_fails_bounded(monkeypatch):
    """minio 预载/缓存 ListObjects 或错误 XML 时也必须受响应体上限约束。"""
    import io

    from urllib3.response import HTTPResponse

    from app.services import connector_s3

    def make_response() -> HTTPResponse:
        return HTTPResponse(
            body=io.BytesIO(b"x" * 500),
            headers={"content-length": "500"},
            status=200,
            preload_content=False,
            request_method="GET",
        )

    captured: dict = {}

    def fake_urlopen(self, method, url, redirect=True, **kwargs):
        captured["preload_content"] = kwargs.get("preload_content")
        return make_response()

    monkeypatch.setattr(urllib3.PoolManager, "urlopen", fake_urlopen)
    pool = connector_s3._PinnedNoRedirectPoolManager(pinned_ip="8.8.8.8", max_body_bytes=100)

    response = pool.urlopen("GET", "http://minio.example:9000/bucket?list-type=2")
    assert captured["preload_content"] is False
    with pytest.raises(ConnectorFetchError) as exc:
        response.read()
    assert exc.value.code == "s3_response_too_large"
    response.close()

    data_response = pool.urlopen("GET", "http://minio.example:9000/bucket?list-type=2")
    with pytest.raises(ConnectorFetchError) as exc:
        _ = data_response.data
    assert exc.value.code == "s3_response_too_large"
    data_response.close()


@pytest.mark.asyncio
async def test_real_minio_list_body_is_bounded_over_fake_transport(monkeypatch):
    """真实 Minio list 路径（preload/XML 缓存）在超大响应下必须有界失败。"""
    import socket
    import threading
    from dataclasses import replace

    from app.services import connector_s3

    body = b"<ListBucketResult>" + b"x" * 5000 + b"</ListBucketResult>"
    server_sock, client_sock = socket.socketpair()
    done = threading.Event()

    def serve() -> None:
        try:
            received = b""
            while b"\r\n\r\n" not in received:
                chunk = server_sock.recv(4096)
                if not chunk:
                    return
                received += chunk
            server_sock.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/xml\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode()
                + body
            )
        except OSError:
            pass
        finally:
            done.set()

    threading.Thread(target=serve, daemon=True).start()

    def fake_create_connection(address, *args, **kwargs):
        return client_sock

    monkeypatch.setattr(
        connector_s3._urllib3_connection, "create_connection", fake_create_connection
    )

    client = connector_s3.S3ConnectorClient(allow_private_endpoints=False, max_response_bytes=1000)
    endpoint = replace(
        connector_s3.parse_s3_endpoint("http://8.8.8.8:9000"), addresses=("8.8.8.8",)
    )
    minio = client._build_minio(
        endpoint=endpoint, access_key="ACCESS", secret_key="SECRET", region="us-east-1"
    )
    # 直接调用真实 Minio 的 list（绕过 injectable factory，确保走生产 PoolManager）。
    with pytest.raises(ConnectorFetchError) as exc:
        await connector_s3.S3ConnectorClient._guarded(
            client,
            lambda: list(minio.list_objects("docs-bucket", recursive=True)),
        )
    assert exc.value.code == "s3_response_too_large"
    assert done.wait(5)
    server_sock.close()


def _fake_http_transport(monkeypatch, response_bytes: bytes):
    """socketpair fake transport：返回已连接 socket，并回写给定原始 HTTP 响应。"""
    import socket
    import threading

    from app.services import connector_s3

    server_sock, client_sock = socket.socketpair()
    done = threading.Event()

    def serve() -> None:
        try:
            received = b""
            while b"\r\n\r\n" not in received:
                chunk = server_sock.recv(4096)
                if not chunk:
                    return
                received += chunk
            server_sock.sendall(response_bytes)
        except OSError:
            pass
        finally:
            done.set()

    threading.Thread(target=serve, daemon=True).start()

    def fake_create_connection(address, *args, **kwargs):
        return client_sock

    monkeypatch.setattr(
        connector_s3._urllib3_connection, "create_connection", fake_create_connection
    )
    return server_sock, done


def _count_response_reads(monkeypatch):
    """统计 urllib3 HTTPResponse.read 调用：用于证明拒绝发生在读正文之前。"""
    from urllib3.response import HTTPResponse

    reads: list[int] = []
    original = HTTPResponse.read

    def counting_read(self, *args, **kwargs):
        reads.append(1)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(HTTPResponse, "read", counting_read)
    return reads


def _gzip_wire(decoded: bytes) -> bytes:
    import gzip

    return gzip.compress(decoded, 9)


@pytest.mark.asyncio
async def test_binary_object_can_exceed_metadata_response_cap(monkeypatch):
    """对象正文受二进制上限约束，不被 4MB 级元数据响应体上限误杀。"""
    from dataclasses import replace

    from app.services import connector_s3

    body = b"%PDF-1.7\n" + b"x" * (5_000_000 - 9)
    response = (
        b"HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\n"
        + f"Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    server_sock, done = _fake_http_transport(monkeypatch, response)

    client = S3ConnectorClient(
        allow_private_endpoints=False,
        max_response_bytes=1000,
        max_file_bytes=1000,
        max_binary_bytes=len(body),
        total_timeout_seconds=30.0,
    )
    endpoint = replace(
        connector_s3.parse_s3_endpoint("http://8.8.8.8:9000"), addresses=("8.8.8.8",)
    )
    real_minio = client._build_minio(
        endpoint=endpoint, access_key="ACCESS", secret_key="SECRET", region="us-east-1"
    )
    client._factory = lambda **kwargs: real_minio  # type: ignore[assignment]

    content = await client.get_object(
        "http://8.8.8.8:9000",
        "docs-bucket",
        "docs/big.pdf",
        access_key="ACCESS",
        secret_key="SECRET",
        region="us-east-1",
    )
    assert content.text is None
    assert content.raw is not None
    assert len(content.raw) == len(body)
    assert content.raw.startswith(b"%PDF-1.7")
    assert done.wait(5)
    server_sock.close()


@pytest.mark.asyncio
async def test_gzip_list_response_rejected_before_decode(monkeypatch):
    """gzip 压缩炸弹（wire < cap，decoded 远超 cap）必须在读取正文前拒绝。"""
    import gzip
    from dataclasses import replace

    from app.services import connector_s3

    decoded = b"<ListBucketResult>" + b"x" * 200_000 + b"</ListBucketResult>"
    wire = _gzip_wire(decoded)
    assert len(wire) < 1000 < len(decoded)
    assert len(gzip.decompress(wire)) == len(decoded)

    response = (
        b"HTTP/1.1 200 OK\r\nContent-Type: application/xml\r\n"
        b"Content-Encoding: gzip\r\n" + f"Content-Length: {len(wire)}\r\n\r\n".encode() + wire
    )
    server_sock, done = _fake_http_transport(monkeypatch, response)
    reads = _count_response_reads(monkeypatch)

    client = connector_s3.S3ConnectorClient(allow_private_endpoints=False, max_response_bytes=1000)
    endpoint = replace(
        connector_s3.parse_s3_endpoint("http://8.8.8.8:9000"), addresses=("8.8.8.8",)
    )
    minio = client._build_minio(
        endpoint=endpoint, access_key="ACCESS", secret_key="SECRET", region="us-east-1"
    )
    with pytest.raises(ConnectorFetchError) as exc:
        await connector_s3.S3ConnectorClient._guarded(
            client, lambda: list(minio.list_objects("docs-bucket", recursive=True))
        )
    assert exc.value.code == "s3_error"
    assert "Content-Encoding" in str(exc.value)
    # 证据：解码后 200KB+（远超 1000 上限），但客户端一次正文读取都没有发生。
    assert len(decoded) > 200_000
    assert reads == []
    assert done.wait(5)
    server_sock.close()


@pytest.mark.asyncio
async def test_gzip_error_response_rejected_before_decode(monkeypatch):
    """gzip 压缩的 500 错误响应同样在读取/解析正文前有界失败。"""
    from dataclasses import replace

    from app.services import connector_s3

    decoded = b"<Error>" + b"e" * 200_000 + b"</Error>"
    wire = _gzip_wire(decoded)
    assert len(wire) < 1000 < len(decoded)

    response = (
        b"HTTP/1.1 500 Internal Server Error\r\nContent-Type: application/xml\r\n"
        b"Content-Encoding: gzip\r\n" + f"Content-Length: {len(wire)}\r\n\r\n".encode() + wire
    )
    server_sock, done = _fake_http_transport(monkeypatch, response)
    reads = _count_response_reads(monkeypatch)

    client = connector_s3.S3ConnectorClient(allow_private_endpoints=False, max_response_bytes=1000)
    endpoint = replace(
        connector_s3.parse_s3_endpoint("http://8.8.8.8:9000"), addresses=("8.8.8.8",)
    )
    minio = client._build_minio(
        endpoint=endpoint, access_key="ACCESS", secret_key="SECRET", region="us-east-1"
    )
    with pytest.raises(ConnectorFetchError) as exc:
        await connector_s3.S3ConnectorClient._guarded(
            client, lambda: list(minio.list_objects("docs-bucket", recursive=True))
        )
    assert exc.value.code == "s3_error"
    assert "Content-Encoding" in str(exc.value)
    assert len(decoded) > 200_000
    assert reads == []
    assert done.wait(5)
    server_sock.close()


@pytest.mark.asyncio
async def test_gzip_get_object_response_rejected_before_decode(monkeypatch):
    """get_object 的 gzip 响应也在读取正文前拒绝（2MB 对象上限之外的双保险）。"""
    from dataclasses import replace

    from app.services import connector_s3

    decoded = b"A" * 300_000
    wire = _gzip_wire(decoded)
    assert len(wire) < 1000 < len(decoded)

    response = (
        b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
        b"Content-Encoding: gzip\r\n" + f"Content-Length: {len(wire)}\r\n\r\n".encode() + wire
    )
    server_sock, done = _fake_http_transport(monkeypatch, response)
    reads = _count_response_reads(monkeypatch)

    client = connector_s3.S3ConnectorClient(allow_private_endpoints=False, max_response_bytes=1000)
    endpoint = replace(
        connector_s3.parse_s3_endpoint("http://8.8.8.8:9000"), addresses=("8.8.8.8",)
    )
    real_minio = client._build_minio(
        endpoint=endpoint, access_key="ACCESS", secret_key="SECRET", region="us-east-1"
    )
    client._factory = lambda **kwargs: real_minio  # type: ignore[assignment]

    with pytest.raises(ConnectorFetchError) as exc:
        await client.get_object(
            "http://8.8.8.8:9000",
            "docs-bucket",
            "docs/a.md",
            access_key="ACCESS",
            secret_key="SECRET",
            region="us-east-1",
        )
    assert exc.value.code == "s3_error"
    assert "Content-Encoding" in str(exc.value)
    assert len(decoded) >= 300_000
    assert reads == []
    assert done.wait(5)
    server_sock.close()


@pytest.mark.asyncio
async def test_oversized_binary_response_maps_to_file_too_large(monkeypatch):
    """真实 Minio 风格的响应读取超限：二进制必须报 s3_file_too_large。

    对象正文的有界 reader 上限是 max(响应上限, 二进制上限)；命中 HTTP 层
    ``s3_response_too_large`` 时，二进制路径要映射为对象语义的错误码。
    """
    from dataclasses import replace

    from app.services import connector_s3

    body = b"%PDF-1.7\n" + b"x" * 5000
    response = (
        b"HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\n"
        + f"Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    server_sock, done = _fake_http_transport(monkeypatch, response)

    client = S3ConnectorClient(
        allow_private_endpoints=False,
        max_response_bytes=1000,
        max_file_bytes=1000,
        max_binary_bytes=1000,
        total_timeout_seconds=30.0,
    )
    endpoint = replace(
        connector_s3.parse_s3_endpoint("http://8.8.8.8:9000"), addresses=("8.8.8.8",)
    )
    real_minio = client._build_minio(
        endpoint=endpoint, access_key="ACCESS", secret_key="SECRET", region="us-east-1"
    )
    client._factory = lambda **kwargs: real_minio  # type: ignore[assignment]

    with pytest.raises(ConnectorFetchError) as exc:
        await client.get_object(
            "http://8.8.8.8:9000",
            "docs-bucket",
            "docs/big.pdf",
            access_key="ACCESS",
            secret_key="SECRET",
            region="us-east-1",
        )
    assert exc.value.code == "s3_file_too_large"
    assert "大小上限" in str(exc.value)
    assert done.wait(5)
    server_sock.close()


def test_identity_content_encoding_is_allowed_and_decode_disabled(monkeypatch):
    """identity/无编码仍正常工作，且 response.decode_content 被强制 False。"""
    import io

    from urllib3.response import HTTPResponse

    from app.services import connector_s3

    fake_response = HTTPResponse(
        body=io.BytesIO(b"ok"),
        headers={"content-encoding": "identity", "content-length": "2"},
        status=200,
        preload_content=False,
        request_method="GET",
    )
    monkeypatch.setattr(urllib3.PoolManager, "urlopen", lambda *a, **k: fake_response)
    pool = connector_s3._PinnedNoRedirectPoolManager(pinned_ip="8.8.8.8", max_body_bytes=100)
    response = pool.urlopen("GET", "http://minio.example:9000/x")
    assert response.decode_content is False
    assert response.read() == b"ok"


@pytest.mark.asyncio
async def test_endpoint_pins_validated_ip_against_rebinding_dns(monkeypatch):
    """校验解析公网地址、连接阶段模拟第二次解析返回 127.0.0.1：必须仍连已校验 IP。"""
    from dataclasses import replace

    from app.services import connector_s3

    resolutions: list[str] = []

    async def resolver(host: str, port: int) -> list[str]:
        resolutions.append(host)
        return ["93.184.216.34"] if len(resolutions) == 1 else ["127.0.0.1"]

    endpoint = await validate_s3_endpoint(
        "http://rebind.example:9000", allow_private_endpoints=False, resolver=resolver
    )
    assert endpoint.addresses == ("93.184.216.34",)

    client = S3ConnectorClient(allow_private_endpoints=False)
    minio = client._build_minio(
        endpoint=endpoint, access_key="ACCESS", secret_key="SECRET", region="us-east-1"
    )
    pool = minio._http
    assert isinstance(pool, connector_s3._PinnedNoRedirectPoolManager)

    # 连接层探针：未固定 IP 时 urllib3 会把主机名交给 create_connection，
    # 这里模拟“第二次解析返回 127.0.0.1”；固定后目标只会是已校验 IP。
    targets: list[tuple[str, int]] = []

    def fake_create_connection(address, *args, **kwargs):
        host, port = address
        if host == "rebind.example":
            host = "127.0.0.1"  # 模拟 rebinding 的第二次解析
        targets.append((host, port))
        raise OSError("probe stop")

    monkeypatch.setattr(
        connector_s3._urllib3_connection, "create_connection", fake_create_connection
    )

    with pytest.raises(urllib3.exceptions.HTTPError):
        pool.urlopen("GET", "http://rebind.example:9000/bucket?list-type=2")
    assert targets == [("93.184.216.34", 9000)]
    assert resolutions == ["rebind.example"]  # 只有校验阶段解析过一次

    # Host/SNI 仍使用原主机名：pin 只改 TCP 目标，不改连接对象 host。
    conn_pool = pool.connection_from_host("rebind.example", 9000, scheme="http")
    conn = conn_pool.ConnectionCls(conn_pool.host, conn_pool.port, **conn_pool.conn_kw)
    assert conn.host == "rebind.example"
    assert conn._pinned_ip == "93.184.216.34"

    https_resolutions: list[str] = []

    async def https_resolver(host: str, port: int) -> list[str]:
        https_resolutions.append(host)
        return ["93.184.216.34"]

    https_endpoint = await validate_s3_endpoint(
        "https://rebind.example:9000",
        allow_private_endpoints=False,
        resolver=https_resolver,
    )
    https_pool = client._build_minio(
        endpoint=https_endpoint, access_key="ACCESS", secret_key="SECRET", region="us-east-1"
    )._http
    https_conn_pool = https_pool.connection_from_host("rebind.example", 9000, scheme="https")
    https_conn = https_conn_pool.ConnectionCls(
        https_conn_pool.host, https_conn_pool.port, **https_conn_pool.conn_kw
    )
    assert https_conn.host == "rebind.example"
    assert https_conn.server_hostname is None  # SNI/证书校验仍取原主机名
    assert https_conn._pinned_ip == "93.184.216.34"

    # 地址集合为空（未经校验/被篡改）必须 fail closed。
    with pytest.raises(ConnectorFetchError) as exc:
        client._build_minio(
            endpoint=replace(endpoint, addresses=()),
            access_key="ACCESS",
            secret_key="SECRET",
            region=None,
        )
    assert exc.value.code == "s3_endpoint_invalid"


@pytest.mark.asyncio
async def test_endpoint_validation_timeout_is_bounded():
    import asyncio

    async def hanging_resolver(host: str, port: int) -> list[str]:
        # 远长于超时：若超时语义被删除，用例会等待 30s 并因 elapsed 上界变红。
        await asyncio.sleep(30)
        return ["8.8.8.8"]

    client = S3ConnectorClient(
        resolver=hanging_resolver,
        allow_private_endpoints=False,
        timeout_seconds=1.0,
        total_timeout_seconds=1.0,
    )
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(ConnectorFetchError) as exc:
        await client.list_objects(
            "http://hang.example:9000",
            "docs-bucket",
            None,
            access_key="ACCESS",
            secret_key="SECRET",
        )
    elapsed = loop.time() - started
    assert exc.value.code == "s3_endpoint_invalid"
    # 超时预算仍是 1s。CI/共享 runner 的调度停顿会让 1s 定时器晚触发（实测
    # 4.7s），因此用 6s 上界吸收调度抖动；resolver 挂起 30s——若超时语义被
    # 删除，elapsed 会到 30s 并变红。
    assert elapsed < 6.0


def test_default_minio_factory_builds_client_without_network():
    """默认工厂必须能构造 Minio 客户端（构造不联网），且固定 IP/禁用重试。"""
    from dataclasses import replace

    from minio import Minio

    from app.services import connector_s3

    client = S3ConnectorClient(allow_private_endpoints=False)
    endpoint = replace(
        connector_s3.parse_s3_endpoint("https://8.8.8.8:9000"), addresses=("8.8.8.8",)
    )
    minio = client._build_minio(
        endpoint=endpoint, access_key="ACCESS", secret_key="SECRET", region="us-east-1"
    )
    assert isinstance(minio, Minio)
    assert isinstance(minio._http, connector_s3._PinnedNoRedirectPoolManager)
    retries = minio._http.connection_pool_kw.get("retries")
    assert getattr(retries, "total", None) == 0
    conn_pool = minio._http.connection_from_host(endpoint.host, endpoint.port, scheme="https")
    conn = conn_pool.ConnectionCls(conn_pool.host, conn_pool.port, **conn_pool.conn_kw)
    assert conn._pinned_ip == "8.8.8.8"


def test_build_default_client_reads_settings(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "CONNECTOR_S3_MAX_FILES", 7)
    monkeypatch.setattr(settings, "CONNECTOR_S3_MAX_FILE_BYTES", 11)
    monkeypatch.setattr(settings, "CONNECTOR_S3_MAX_BINARY_BYTES", 17)
    monkeypatch.setattr(settings, "CONNECTOR_S3_MAX_RESPONSE_BYTES", 13)
    monkeypatch.setattr(settings, "CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS", True)
    client = build_default_s3_client()
    assert client.max_files == 7
    assert client.max_file_bytes == 11
    assert client.max_binary_bytes == 17
    assert client.max_response_bytes == 13
