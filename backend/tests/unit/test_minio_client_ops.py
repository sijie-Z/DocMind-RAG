"""批次三十三：MinioClient 包装层的直接单测（mock SDK，不连服务）。

覆盖变异评审关注的三条调用路径：put/get/remove（以及 stat/presign 的
bucket/参数转发）。断言的是**生产包装层确实调用了 SDK**，防止移除/改写调用
却在 E2E 之外无感知。
"""

import io
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from minio.error import S3Error

import app.core.minio_client as mc_module
from app.core.config import settings


def _client(monkeypatch, *, exists: bool = True):
    fake = MagicMock()
    fake.bucket_exists.return_value = exists
    monkeypatch.setattr(mc_module, "Minio", lambda *args, **kwargs: fake)
    return mc_module.MinioClient(), fake


def _s3_error(code: str = "NoSuchKey") -> S3Error:
    return S3Error(
        SimpleNamespace(status=404, headers={}), code, "missing", "/resource", "req", "host"
    )


def test_put_object_calls_sdk_with_bucket_and_payload(monkeypatch):
    client, fake = _client(monkeypatch)
    payload = b"hello-batch-33"

    result = client.put_object(
        "e2e/obj.bin", io.BytesIO(payload), len(payload), content_type="application/octet-stream"
    )

    assert result == "e2e/obj.bin"
    fake.put_object.assert_called_once()
    args, kwargs = fake.put_object.call_args
    assert args[0] == settings.MINIO_BUCKET_NAME
    assert args[1] == "e2e/obj.bin"
    assert args[2].read() == payload
    assert args[3] == len(payload)
    assert kwargs["content_type"] == "application/octet-stream"


def test_put_object_honours_custom_bucket_kwarg(monkeypatch):
    client, fake = _client(monkeypatch, exists=False)

    client.put_object("o", io.BytesIO(b"x"), 1, bucket_name="custom-bucket")

    fake.make_bucket.assert_called_once_with(settings.MINIO_BUCKET_NAME)
    assert fake.put_object.call_args.args[0] == "custom-bucket"


def test_get_object_calls_sdk_and_returns_response(monkeypatch):
    client, fake = _client(monkeypatch)
    expected = object()
    fake.get_object.return_value = expected

    assert client.get_object("e2e/obj.bin") is expected
    fake.get_object.assert_called_once_with(settings.MINIO_BUCKET_NAME, "e2e/obj.bin")


def test_get_object_propagates_s3_error_after_calling_sdk(monkeypatch):
    client, fake = _client(monkeypatch)
    fake.get_object.side_effect = _s3_error()

    with pytest.raises(S3Error):
        client.get_object("missing.bin")
    fake.get_object.assert_called_once()


def test_remove_object_uses_default_bucket(monkeypatch):
    client, fake = _client(monkeypatch)

    client.remove_object("e2e/obj.bin")

    fake.remove_object.assert_called_once_with(settings.MINIO_BUCKET_NAME, "e2e/obj.bin")


def test_remove_object_uses_explicit_bucket_and_propagates_error(monkeypatch):
    client, fake = _client(monkeypatch)
    fake.remove_object.side_effect = _s3_error("AccessDenied")

    with pytest.raises(S3Error):
        client.remove_object("o", bucket_name="other-bucket")
    fake.remove_object.assert_called_once_with("other-bucket", "o")


def test_stat_object_uses_explicit_bucket(monkeypatch):
    client, fake = _client(monkeypatch)
    fake.stat_object.return_value = SimpleNamespace(size=3, etag="etag")

    stat = client.stat_object("o", bucket_name="b")

    assert stat.size == 3
    fake.stat_object.assert_called_once_with("b", "o")


def test_presigned_url_uses_get_and_default_bucket(monkeypatch):
    client, fake = _client(monkeypatch)
    fake.get_presigned_url.return_value = "http://example/presigned"

    url = client.get_presigned_url("o")

    assert url == "http://example/presigned"
    args, kwargs = fake.get_presigned_url.call_args
    assert args[0] == "GET"
    assert args[1] == settings.MINIO_BUCKET_NAME
    assert args[2] == "o"
    assert "expires" in kwargs
