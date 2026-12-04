"""出站 Webhook 服务：SSRF / 签名 / 重试 / 入队 / worker 单元测试（批次四十）。

测试绝不访问公网：

- URL/DNS 校验用注入 resolver；
- 发送用本机 127.0.0.1 临时 HTTP server 或 ``httpx.MockTransport``；
- worker/入队用 SQLite 内存库 + 注入 sender。

覆盖安全红线：私网/环回/元数据拒绝、DNS rebinding（校验后固定 IP）、禁止
重定向、TLS 校验不可跳过、超时、响应有界、HMAC 可独立验证、payload 不含
URL/正文/令牌/错误原文、disabled 端点不投递、重试矩阵 1m/5m/terminal、领取
fencing、终态清理有界、测试发送不入队。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import ssl
import threading
import time
from contextlib import contextmanager
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.dialects import mysql
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.time_utils import utcnow
from app.models.outbound_webhook import (
    OutboundWebhookDelivery,
    OutboundWebhookDeliveryStatus,
    OutboundWebhookEndpoint,
)
from app.services import outbound_webhook_service as svc

PUBLIC_IP = "93.184.216.34"


# ── 基础 fixture：SQLite 内存库 + Fernet key + 组织/用户/数据源 ─────────
@pytest.fixture
async def env(monkeypatch):
    from cryptography.fernet import Fernet

    import app.models  # noqa: F401 — 填充 Base.metadata
    from app.core.config import settings
    from app.core.database import Base
    from app.models.knowledge_base import KnowledgeBase
    from app.models.knowledge_source import KnowledgeSource
    from app.models.organization import Organization
    from app.models.user import User

    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", Fernet.generate_key().decode())
    # 本机临时 server 测试需要私网例外；URL 校验测试显式传 allow_private=False。
    monkeypatch.setattr(settings, "OUTBOUND_WEBHOOK_ALLOW_PRIVATE", True)
    monkeypatch.setattr(settings, "OUTBOUND_WEBHOOKS_ENABLED", True)

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as db:
        db.add_all(
            [
                User(
                    id=1,
                    username="owner1",
                    email="owner1@example.com",
                    hashed_password="h",
                    organization_id=1,
                ),
                User(
                    id=2,
                    username="owner2",
                    email="owner2@example.com",
                    hashed_password="h",
                    organization_id=2,
                ),
                Organization(id=1, name="org-a", owner_id=1),
                Organization(id=2, name="org-b", owner_id=2),
            ]
        )
        await db.flush()
        db.add_all(
            [
                KnowledgeBase(id="kb-1", organization_id=1, name="kb", created_by=1),
                KnowledgeBase(id="kb-2", organization_id=2, name="kb2", created_by=2),
            ]
        )
        await db.flush()
        db.add_all(
            [
                KnowledgeSource(
                    id="src-1",
                    organization_id=1,
                    knowledge_base_id="kb-1",
                    name="产品文档",
                    source_type="url",
                    urls=["https://docs.example.com"],
                    created_by=1,
                ),
                KnowledgeSource(
                    id="src-2",
                    organization_id=2,
                    knowledge_base_id="kb-2",
                    name="org-b docs",
                    source_type="url",
                    urls=["https://b.example.com"],
                    created_by=2,
                ),
            ]
        )
        await db.commit()
    try:
        yield SimpleNamespace(factory=factory, engine=engine, monkeypatch=monkeypatch)
    finally:
        await engine.dispose()


async def _make_endpoint(
    env,
    *,
    org_id=1,
    name="hook",
    url="http://127.0.0.1:9/hook",
    enabled=True,
    events=None,
):
    async with env.factory() as db:
        endpoint, secret = await svc.create_endpoint(
            db,
            org_id,
            name=name,
            url=url,
            events=events,
            enabled=enabled,
            created_by=1,
            allow_private=True,
        )
    return endpoint, secret


async def _add_delivery(env, endpoint, *, status=OutboundWebhookDeliveryStatus.PENDING):
    payload = svc.build_connector_sync_failed_payload(
        organization_id=endpoint.org_id,
        source_id="src-1",
        source_name="产品文档",
        source_type="url",
        error_code="http_500",
        run_id=7,
    )
    async with env.factory() as db:
        delivery = OutboundWebhookDelivery(
            endpoint_id=endpoint.id,
            org_id=endpoint.org_id,
            event_type=svc.EVENT_CONNECTOR_SYNC_FAILED,
            payload=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            status=status,
            attempts=0,
            next_attempt_at=utcnow(),
        )
        db.add(delivery)
        await db.commit()
        await db.refresh(delivery)
    return delivery


async def _get_delivery(env, delivery_id: int) -> OutboundWebhookDelivery:
    async with env.factory() as db:
        return await db.get(OutboundWebhookDelivery, delivery_id)


# ── 本机 HTTP server 工具 ─────────────────────────────────────────────
class _RecordingHandler(BaseHTTPRequestHandler):
    status = 200
    body = b'{"ok":true}'
    location: str | None = None
    records: list[dict] = []

    def do_POST(self):  # noqa: N802 — BaseHTTPRequestHandler 协议
        length = int(self.headers.get("Content-Length", "0") or 0)
        payload = self.rfile.read(length)
        type(self).records.append(
            {"headers": dict(self.headers), "body": payload, "path": self.path}
        )
        self.send_response(type(self).status)
        if type(self).location:
            self.send_header("Location", type(self).location)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(type(self).body)))
        self.end_headers()
        self.wfile.write(type(self).body)

    def log_message(self, *args):  # 静默
        pass


@contextmanager
def _local_server(handler_cls):
    handler_cls.records = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _self_signed_certificate(tmp_path):
    """生成 127.0.0.1 的自签名证书（测试专用，不落仓库）。"""
    import datetime as dt
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "docmind-webhook-test")])
    now = dt.datetime.now(dt.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "webhook-test-cert.pem"
    key_path = tmp_path / "webhook-test-key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


@contextmanager
def _local_tls_server(handler_cls, cert_path, key_path):
    """自签名 HTTPS server：验证开启时必须拒绝，验证关闭时才会收到请求。

    显式设置 ``minimum_version=TLSv1_2``：测试 server 不得回退到 TLSv1/TLSv1_1
    （CodeQL weak-ssl 告警；现代客户端与生产 TLS 基线也不应接受旧协议）。
    """
    handler_cls.records = []
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(str(cert_path), str(key_path))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class _RetrySender(svc.OutboundWebhookSender):
    def __init__(self, outcomes):
        super().__init__()
        self.outcomes = list(outcomes)
        self.calls: list[tuple] = []

    async def send(self, url, secret, payload, **kwargs):
        self.calls.append((url, secret, payload))
        return self.outcomes.pop(0)


# ── SSRF / URL 校验 ──────────────────────────────────────────────────
def test_url_syntax_and_private_literal_rejected():
    for raw, code in [
        ("ftp://example.com/hook", "invalid_scheme"),
        ("javascript:alert(1)", "invalid_scheme"),
        ("https://user:pass@example.com/hook", "invalid_url"),
        ("http://127.0.0.1/hook", "blocked_url"),
        ("http://localhost/hook", "blocked_url"),
        ("http://169.254.169.254/latest/meta-data", "blocked_url"),
        ("http://[::1]/hook", "blocked_url"),
        ("http://metadata.google.internal/hook", "blocked_url"),
    ]:
        with pytest.raises(svc.OutboundWebhookValidationError) as exc:
            svc.parse_webhook_url(raw, allow_private=False)
        assert exc.value.code == code, raw
    # 显式私网例外只影响私网判定，不放过 userinfo/非 http(s)。
    with pytest.raises(svc.OutboundWebhookValidationError):
        svc.parse_webhook_url("https://user:pass@127.0.0.1/hook", allow_private=True)
    target = svc.parse_webhook_url("HTTP://LOCALHOST:8080/a?b=1#frag", allow_private=True)
    assert target.normalized == "http://localhost:8080/a?b=1"
    assert target.port == 8080


@pytest.mark.asyncio
async def test_dns_private_and_mixed_answers_rejected_unless_allow_private():
    async def resolver(host, port):
        return ["10.0.0.5"]

    with pytest.raises(svc.OutboundWebhookValidationError) as exc:
        await svc.validate_webhook_target(
            "https://hook.example.com/x", resolver=resolver, allow_private=False
        )
    assert exc.value.code == "blocked_url"

    # 任一解析结果为私网即整体拒绝（不允许挑公网地址蒙混）。
    async def mixed(host, port):
        return [PUBLIC_IP, "192.168.1.10"]

    with pytest.raises(svc.OutboundWebhookValidationError) as exc:
        await svc.validate_webhook_target(
            "https://hook.example.com/x", resolver=mixed, allow_private=False
        )
    assert exc.value.code == "blocked_url"

    # 注入 resolver 返回私网仍可被显式本地例外放行（仅开发/测试）。
    target, pinned = await svc.validate_webhook_target(
        "https://hook.example.com/x", resolver=resolver, allow_private=True
    )
    assert target.host == "hook.example.com"
    assert pinned == "10.0.0.5"


@pytest.mark.asyncio
async def test_dns_empty_and_failure_are_bounded_errors():
    async def empty(host, port):
        return []

    with pytest.raises(svc.OutboundWebhookValidationError) as exc:
        await svc.validate_webhook_target(
            "https://hook.example.com/x", resolver=empty, allow_private=False
        )
    assert exc.value.code == "dns_failed"

    async def boom(host, port):
        raise svc.OutboundWebhookValidationError("dns_failed", "解析失败")

    with pytest.raises(svc.OutboundWebhookValidationError) as exc:
        await svc.validate_webhook_target(
            "https://hook.example.com/x", resolver=boom, allow_private=False
        )
    assert exc.value.code == "dns_failed"


# ── 固定 IP 连接（DNS rebinding 防护）────────────────────────────────
@pytest.mark.asyncio
async def test_sender_pins_validated_ip_while_preserving_host(monkeypatch, env):

    class RecordingBackend:
        def __init__(self):
            self.pins: list[tuple[str, int, str]] = []

        def pin(self, host, port, ip):
            self.pins.append((host, port, ip))

    class RecordingTransport(httpx.AsyncBaseTransport):
        def __init__(self, backend):
            self.backend = backend
            self.requests: list[httpx.Request] = []
            transports.append(self)

        async def handle_async_request(self, request):
            self.requests.append(request)
            return httpx.Response(200, content=b"{}", request=request)

    created: list[object] = []
    transports: list[object] = []

    def backend_factory():
        backend = RecordingBackend()
        created.append(backend)
        return backend

    monkeypatch.setattr(svc, "_PinnedNetworkBackend", backend_factory)
    monkeypatch.setattr(svc, "_PinnedAsyncHTTPTransport", RecordingTransport)

    async def resolver(host, port):
        return [PUBLIC_IP]

    sender = svc.OutboundWebhookSender(resolver=resolver)
    outcome = await sender.send(
        "http://hook.example.com/callback",
        "s" * 32,
        {"event": svc.EVENT_CONNECTOR_SYNC_FAILED},
    )
    assert outcome.success is True
    assert created and created[0].pins == [("hook.example.com", 80, PUBLIC_IP)]
    assert transports and len(transports[0].requests) == 1
    request = transports[0].requests[0]
    # 连接固定到校验 IP；URL/Host 仍是原主机名（SNI 由同一 hostname 参与 TLS 校验）。
    assert request.url.host == "hook.example.com"
    assert request.headers.get("host") == "hook.example.com"
    assert request.headers.get("x-docmind-signature", "").startswith("sha256=")


# ── 发送：签名、payload、重定向、超时、TLS、重试矩阵 ─────────────────
@pytest.mark.asyncio
async def test_sender_signature_payload_and_bounded_response(env):
    class Handler(_RecordingHandler):
        body = b"x" * 5000  # 响应远超 1 KiB：发送端必须仍有界读取并成功

    with _local_server(Handler) as server:
        port = server.server_address[1]
        secret = svc.generate_outbound_secret()
        assert len(secret) >= 32
        payload = svc.build_connector_sync_failed_payload(
            organization_id=1,
            source_id="src-1",
            source_name="产品文档",
            source_type="url",
            error_code="http_500",
            run_id=42,
        )
        sender = svc.OutboundWebhookSender()
        outcome = await sender.send(f"http://127.0.0.1:{port}/hook", secret, payload)

    assert outcome.success is True
    assert outcome.status_code == 200
    assert len(Handler.records) == 1
    record = Handler.records[0]
    headers = {key.lower(): value for key, value in record["headers"].items()}
    timestamp = headers["x-docmind-timestamp"]
    # 独立按规范重算（不调用被测 build_signature，防止自洽式假绿）。
    expected = (
        "sha256="
        + hmac.new(
            secret.encode("utf-8"),
            timestamp.encode("utf-8") + b"." + record["body"],
            hashlib.sha256,
        ).hexdigest()
    )
    assert headers["x-docmind-signature"] == expected
    assert abs(time.time() - int(timestamp)) < 60
    body = json.loads(record["body"])
    assert set(body) == {
        "event",
        "occurred_at",
        "organization_id",
        "source",
        "error_code",
        "run_id",
    }
    assert body["event"] == svc.EVENT_CONNECTOR_SYNC_FAILED
    assert body["source"] == {"id": "src-1", "name": "产品文档", "type": "url"}
    assert body["run_id"] == 42
    serialized = record["body"].decode("utf-8")
    assert "docs.example.com" not in serialized  # 不含 URL
    assert "secret" not in serialized.lower()
    assert "token" not in serialized.lower()


@pytest.mark.asyncio
async def test_sender_does_not_follow_redirects(env):
    class RedirectHandler(_RecordingHandler):
        status = 302
        location = "http://169.254.169.254/latest/meta-data/"

    with _local_server(RedirectHandler) as server:
        port = server.server_address[1]
        sender = svc.OutboundWebhookSender()
        outcome = await sender.send(
            f"http://127.0.0.1:{port}/hook", "s" * 32, {"event": "connector.sync_failed"}
        )

    assert outcome.success is False
    assert outcome.retryable is False
    assert outcome.status_code == 302
    assert outcome.error == "redirect_not_followed"
    # 只 hit 一次：绝不跟随到元数据地址。
    assert len(RedirectHandler.records) == 1


@pytest.mark.asyncio
async def test_sender_timeout_and_tls_failure_are_safe(env):
    async def slow_handler(request):
        await asyncio.sleep(2)
        return httpx.Response(200, content=b"{}")

    sender = svc.OutboundWebhookSender(
        transport=httpx.MockTransport(slow_handler), connect_timeout=0.1, total_timeout=0.3
    )
    started = time.monotonic()
    outcome = await sender.send(f"http://{PUBLIC_IP}/hook", "s" * 32, {"event": "x"})
    assert outcome.success is False and outcome.retryable is True
    assert outcome.error == "timeout"
    assert time.monotonic() - started < 1.5

    # https 指向明文 HTTP server：TLS 握手失败必须报安全摘要，绝不静默降级。
    class Handler(_RecordingHandler):
        pass

    with _local_server(Handler) as server:
        port = server.server_address[1]
        tls_sender = svc.OutboundWebhookSender()
        tls_outcome = await tls_sender.send(
            f"https://127.0.0.1:{port}/hook", "s" * 32, {"event": "x"}
        )
    assert tls_outcome.success is False
    assert tls_outcome.retryable is True
    assert tls_outcome.error in {"network_error", "timeout"}


@pytest.mark.asyncio
async def test_sender_enforces_tls_verification(env, monkeypatch, tmp_path):
    """TLS 校验必须真实生效：自签名证书被拒、验证参数为 True、SSL context 强制校验。"""
    # 1) 客户端构造参数：verify=True（mutation verify=False 在这里变红）。
    captured: dict = {}

    class CapturingClient:
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)
            raise RuntimeError("stop after construction")

    with monkeypatch.context() as scoped:
        scoped.setattr(svc.httpx, "AsyncClient", CapturingClient)
        outcome = await svc.OutboundWebhookSender().send(
            f"http://{PUBLIC_IP}/hook", "s" * 32, {"event": "x"}
        )
    assert captured.get("verify") is True
    assert captured.get("follow_redirects") is False
    assert outcome.success is False

    # 2) 生产 pinned transport 的 SSL context：CERT_REQUIRED + hostname 校验。
    from app.services.connector_fetch import _PinnedAsyncHTTPTransport, _PinnedNetworkBackend

    transport = _PinnedAsyncHTTPTransport(_PinnedNetworkBackend())
    ssl_context = transport._pool._ssl_context
    assert ssl_context.verify_mode == ssl.CERT_REQUIRED
    assert ssl_context.check_hostname is True

    # 3) 真实自签名 HTTPS server：verify 关闭才会完成握手并收到请求。
    cert_path, key_path = _self_signed_certificate(tmp_path)

    class Handler(_RecordingHandler):
        body = b'{"ok":true}'

    with _local_tls_server(Handler, cert_path, key_path) as server:
        server_context = server.socket.context
        assert server_context.minimum_version == ssl.TLSVersion.TLSv1_2
        assert server_context.minimum_version not in (
            ssl.TLSVersion.TLSv1,
            ssl.TLSVersion.TLSv1_1,
        )
        port = server.server_address[1]
        tls_outcome = await svc.OutboundWebhookSender().send(
            f"https://127.0.0.1:{port}/hook", "s" * 32, {"event": "x"}
        )
    assert tls_outcome.success is False
    assert tls_outcome.retryable is True
    assert tls_outcome.error in {"network_error", "timeout"}
    # 证书校验失败发生在 HTTP 之前：server 不得收到任何请求体。
    assert Handler.records == []


@pytest.mark.asyncio
async def test_rotate_secret_persists_new_secret_and_invalidates_old(env):
    """轮换后：密文解出新 secret；新签名通过、旧签名失败；测试发送用新 secret。"""
    endpoint, old_secret = await _make_endpoint(env)
    async with env.factory() as db:
        rotated, new_secret = await svc.rotate_endpoint_secret(db, 1, endpoint.id)
        assert rotated.id == endpoint.id
        assert new_secret != old_secret
        stored = await db.get(OutboundWebhookEndpoint, endpoint.id)
        decrypted = svc.decrypt_secret(stored.secret_encrypted)
        assert decrypted == new_secret
        assert decrypted != old_secret
        # 轮换响应/密文不互相泄露。
        assert new_secret not in rotated.secret_encrypted

    payload = svc.build_connector_sync_failed_payload(
        organization_id=1,
        source_id="src-1",
        source_name="产品文档",
        source_type="url",
        error_code="http_500",
        run_id=7,
    )
    body = svc.serialize_payload(payload)
    timestamp = "1700000000"

    def verify(secret: str, header: str) -> bool:
        expected = (
            "sha256="
            + hmac.new(
                secret.encode("utf-8"),
                f"{timestamp}.".encode() + body,
                hashlib.sha256,
            ).hexdigest()
        )
        return hmac.compare_digest(expected, header)

    new_header = svc.build_signature(new_secret, timestamp, body)
    old_header = svc.build_signature(old_secret, timestamp, body)
    assert verify(new_secret, new_header) is True
    assert verify(new_secret, old_header) is False
    assert verify(old_secret, new_header) is False

    # 后续发送（测试发送路径）必须使用轮换后的密文解出的新 secret。
    class CaptureSender(svc.OutboundWebhookSender):
        def __init__(self):
            super().__init__()
            self.secrets: list[str] = []

        async def send(self, url, secret, payload, **kwargs):
            self.secrets.append(secret)
            return svc.SendOutcome(True, False, 200, 1, None)

    sender = CaptureSender()
    async with env.factory() as db:
        outcome = await svc.test_endpoint_delivery(db, 1, endpoint.id, sender=sender)
    assert outcome.success is True
    assert sender.secrets == [new_secret]


@pytest.mark.asyncio
async def test_sender_transport_construction_failure_is_safe(env, monkeypatch):
    """坏 SSL_CERT_FILE 等 SSL context 构造失败不得冒出 send()（API 500/worker 中断）。"""

    class BoomTransport:
        def __init__(self, backend):
            raise FileNotFoundError(r"C:\secret\cert.pem")

    monkeypatch.setattr(svc, "_PinnedAsyncHTTPTransport", BoomTransport)
    outcome = await svc.OutboundWebhookSender().send(
        f"http://{PUBLIC_IP}/hook", "super-secret-value", {"event": "x"}
    )
    assert outcome.success is False
    assert outcome.retryable is True
    assert outcome.error == "network_error"
    # 摘要固定，不回显本地路径/secret/body。
    assert "secret" not in (outcome.error or "").lower()
    assert "cert.pem" not in (outcome.error or "")


@pytest.mark.asyncio
async def test_sender_http_status_retry_matrix():
    statuses_success = [200, 201, 204]
    statuses_retry = [429, 500, 502, 503]
    statuses_terminal = [300, 301, 302, 400, 401, 403, 404, 422]

    def make_sender(status: int):
        def handler(request):
            return httpx.Response(status, content=b"ignored")

        return svc.OutboundWebhookSender(transport=httpx.MockTransport(handler))

    for status in statuses_success:
        outcome = await make_sender(status).send(
            f"http://{PUBLIC_IP}/hook", "s" * 32, {"event": "x"}
        )
        assert outcome.success is True and outcome.status_code == status
    for status in statuses_retry:
        outcome = await make_sender(status).send(
            f"http://{PUBLIC_IP}/hook", "s" * 32, {"event": "x"}
        )
        assert (
            outcome.success is False and outcome.retryable is True and outcome.status_code == status
        )
    for status in statuses_terminal:
        outcome = await make_sender(status).send(
            f"http://{PUBLIC_IP}/hook", "s" * 32, {"event": "x"}
        )
        assert (
            outcome.success is False
            and outcome.retryable is False
            and outcome.status_code == status
        )


# ── 入队：payload 闭集/不含敏感内容 + disabled 端点过滤 ─────────────
@pytest.mark.asyncio
async def test_enqueue_builds_bounded_payload_and_skips_disabled(env):
    enabled_endpoint, _ = await _make_endpoint(env, name="enabled")
    await _make_endpoint(env, name="disabled", enabled=False)

    count = await svc.enqueue_connector_sync_failure(
        "src-1",
        run_id=42,
        error_code="http_500",
        session_factory=env.factory,
    )
    assert count == 1

    async with env.factory() as db:
        deliveries = (await db.execute(select(OutboundWebhookDelivery))).scalars().all()
    assert len(deliveries) == 1
    delivery = deliveries[0]
    assert delivery.endpoint_id == enabled_endpoint.id
    assert delivery.status == OutboundWebhookDeliveryStatus.PENDING
    assert delivery.attempts == 0
    payload = json.loads(delivery.payload)
    assert set(payload) == {
        "event",
        "occurred_at",
        "organization_id",
        "source",
        "error_code",
        "run_id",
    }
    assert payload["organization_id"] == 1
    assert payload["source"] == {"id": "src-1", "name": "产品文档", "type": "url"}
    assert payload["error_code"] == "http_500"
    assert len(delivery.payload.encode("utf-8")) <= svc.MAX_PAYLOAD_BYTES
    # 明确不含 URL/正文/令牌/错误原文。
    assert "docs.example.com" not in delivery.payload
    assert "url" not in payload


@pytest.mark.asyncio
async def test_enqueue_unknown_source_is_noop(env):
    assert (
        await svc.enqueue_connector_sync_failure(
            "missing-source", run_id=None, error_code="x", session_factory=env.factory
        )
        == 0
    )
    async with env.factory() as db:
        assert (await db.execute(select(OutboundWebhookDelivery))).scalars().all() == []


@pytest.mark.asyncio
async def test_enqueue_is_noop_when_feature_disabled(env, monkeypatch):
    """功能关闭时连接器失败不得积累 pending 行；重新开启只处理新事件。"""
    from app.core.config import settings

    await _make_endpoint(env)
    monkeypatch.setattr(settings, "OUTBOUND_WEBHOOKS_ENABLED", False)

    def _no_session():
        raise AssertionError("disabled enqueue must not open a DB session")

    count = await svc.enqueue_connector_sync_failure(
        "src-1", run_id=1, error_code="http_500", session_factory=_no_session
    )
    assert count == 0
    # 直接调用 enqueue_event 也必须 no-op（纵深防御，不依赖调用方）。
    async with env.factory() as db:
        assert (
            await svc.enqueue_event(
                db, 1, svc.EVENT_CONNECTOR_SYNC_FAILED, {"event": "connector.sync_failed"}
            )
            == 0
        )
    async with env.factory() as db:
        assert (await db.execute(select(OutboundWebhookDelivery))).scalars().all() == []

    # 重新开启后不为关闭期间的事件补发；只有新的失败事件入队。
    monkeypatch.setattr(settings, "OUTBOUND_WEBHOOKS_ENABLED", True)
    count = await svc.enqueue_connector_sync_failure(
        "src-1", run_id=2, error_code="http_500", session_factory=env.factory
    )
    assert count == 1
    async with env.factory() as db:
        rows = (await db.execute(select(OutboundWebhookDelivery))).scalars().all()
    assert len(rows) == 1
    assert json.loads(rows[0].payload)["run_id"] == 2


# ── 文档处理失败事件（批次四十四）────────────────────────────────────
def test_document_failure_payload_is_bounded_and_secret_free():
    from app.core.time_utils import utcnow

    payload = svc.build_document_processing_failed_payload(
        organization_id=1,
        document_id="doc-1",
        filename="合同.pdf",
        file_type="pdf",
        error_code="PARSE_FAILED",
        job_id=7,
        occurred_at=utcnow(),
    )
    assert set(payload) == {
        "event",
        "occurred_at",
        "organization_id",
        "document",
        "error_code",
        "job_id",
    }
    assert payload["event"] == "document.processing_failed"
    assert payload["organization_id"] == 1
    assert payload["document"] == {"id": "doc-1", "filename": "合同.pdf", "file_type": "pdf"}
    assert payload["error_code"] == "PARSE_FAILED"
    assert payload["job_id"] == 7
    # 文档子对象只有稳定标识/元数据：绝不含正文、路径、MinIO 对象名、URL。
    assert set(payload["document"]) == {"id", "filename", "file_type"}
    assert "minio" not in json.dumps(payload).lower()
    assert len(svc.serialize_payload(payload)) <= svc.MAX_PAYLOAD_BYTES

    # filename 有界（≤255），未知字段回退为稳定占位符。
    bounded = svc.build_document_processing_failed_payload(
        organization_id=1,
        document_id="doc-1",
        filename="x" * 400,
        file_type=None,
        error_code=None,
        job_id=None,
    )
    assert len(bounded["document"]["filename"]) == svc.MAX_FILENAME_LENGTH
    assert bounded["document"]["file_type"] == "unknown"
    assert bounded["error_code"] == "unknown"
    assert bounded["job_id"] is None


@pytest.mark.asyncio
async def test_document_failure_enqueue_is_org_scoped_and_event_filtered(env):
    from app.models.document import Document, DocumentStatus, DocumentType

    async with env.factory() as db:
        db.add(
            Document(
                id="doc-1",
                filename="合同.pdf",
                file_path="orgs/1/secret/minio-object.pdf",
                file_size=123,
                file_type=DocumentType.PDF,
                organization_id=1,
                uploaded_by=1,
                status=DocumentStatus.FAILED,
            )
        )
        await db.commit()

    connector_only, _ = await _make_endpoint(env, name="connector-only")
    document_only, _ = await _make_endpoint(
        env,
        name="document-only",
        events=[svc.EVENT_DOCUMENT_PROCESSING_FAILED],
    )
    both, _ = await _make_endpoint(
        env,
        name="both",
        events=[svc.EVENT_CONNECTOR_SYNC_FAILED, svc.EVENT_DOCUMENT_PROCESSING_FAILED],
    )
    await _make_endpoint(
        env,
        name="other-org",
        org_id=2,
        events=[svc.EVENT_DOCUMENT_PROCESSING_FAILED],
    )
    await _make_endpoint(
        env,
        name="disabled",
        events=[svc.EVENT_DOCUMENT_PROCESSING_FAILED],
        enabled=False,
    )

    count = await svc.enqueue_document_processing_failure(
        "doc-1", job_id=7, error_code="PARSE_FAILED", session_factory=env.factory
    )
    assert count == 2

    async with env.factory() as db:
        rows = (await db.execute(select(OutboundWebhookDelivery))).scalars().all()
    # 只有本组织启用且订阅 document.processing_failed 的端点各一行。
    assert {row.endpoint_id for row in rows} == {document_only.id, both.id}
    assert connector_only.id not in {row.endpoint_id for row in rows}
    for row in rows:
        assert row.event_type == svc.EVENT_DOCUMENT_PROCESSING_FAILED
        assert row.org_id == 1
        payload = json.loads(row.payload)
        assert payload["document"] == {"id": "doc-1", "filename": "合同.pdf", "file_type": "pdf"}
        # 路径/MinIO 对象名/正文绝不进入 payload。
        assert "minio" not in row.payload.lower()
        assert "file_path" not in payload
        assert len(row.payload.encode("utf-8")) <= svc.MAX_PAYLOAD_BYTES


@pytest.mark.asyncio
async def test_connector_event_does_not_deliver_to_document_only_endpoint(env):
    from app.models.document import Document, DocumentStatus, DocumentType

    async with env.factory() as db:
        db.add(
            Document(
                id="doc-1",
                filename="合同.pdf",
                file_path="p.pdf",
                file_size=1,
                file_type=DocumentType.PDF,
                organization_id=1,
                uploaded_by=1,
                status=DocumentStatus.FAILED,
            )
        )
        await db.commit()

    connector_only, _ = await _make_endpoint(env, name="connector-only")
    document_only, _ = await _make_endpoint(
        env, name="document-only", events=[svc.EVENT_DOCUMENT_PROCESSING_FAILED]
    )

    assert (
        await svc.enqueue_connector_sync_failure(
            "src-1", run_id=1, error_code="http_500", session_factory=env.factory
        )
        == 1
    )
    async with env.factory() as db:
        rows = (await db.execute(select(OutboundWebhookDelivery))).scalars().all()
    assert [row.endpoint_id for row in rows] == [connector_only.id]
    assert document_only.id not in {row.endpoint_id for row in rows}


@pytest.mark.asyncio
async def test_document_failure_enqueue_unknown_document_is_noop(env):
    await _make_endpoint(env, events=[svc.EVENT_DOCUMENT_PROCESSING_FAILED])
    assert (
        await svc.enqueue_document_processing_failure(
            "missing-doc", job_id=1, error_code="x", session_factory=env.factory
        )
        == 0
    )
    async with env.factory() as db:
        assert (await db.execute(select(OutboundWebhookDelivery))).scalars().all() == []


@pytest.mark.asyncio
async def test_document_failure_enqueue_is_noop_when_feature_disabled(env, monkeypatch):
    from app.core.config import settings

    await _make_endpoint(env, events=[svc.EVENT_DOCUMENT_PROCESSING_FAILED])
    monkeypatch.setattr(settings, "OUTBOUND_WEBHOOKS_ENABLED", False)

    def _no_session():
        raise AssertionError("disabled document-failure enqueue must not open a DB session")

    assert (
        await svc.enqueue_document_processing_failure(
            "doc-1", job_id=1, error_code="x", session_factory=_no_session
        )
        == 0
    )
    # 重新开启后只为新失败入队；关闭期间不积累陈旧事件。
    monkeypatch.setattr(settings, "OUTBOUND_WEBHOOKS_ENABLED", True)
    async with env.factory() as db:
        assert (await db.execute(select(OutboundWebhookDelivery))).scalars().all() == []


def test_event_closed_set_supports_document_failure_and_rejects_unknown():
    assert svc.normalize_events(None) == [svc.EVENT_CONNECTOR_SYNC_FAILED]
    assert svc.normalize_events(
        [
            svc.EVENT_DOCUMENT_PROCESSING_FAILED,
            svc.EVENT_CONNECTOR_SYNC_FAILED,
            svc.EVENT_DOCUMENT_PROCESSING_FAILED,
        ]
    ) == [svc.EVENT_DOCUMENT_PROCESSING_FAILED, svc.EVENT_CONNECTOR_SYNC_FAILED]
    with pytest.raises(svc.OutboundWebhookValidationError) as exc:
        svc.normalize_events(["document.processing_succeeded"])
    assert exc.value.code == "invalid_events"

    # 旧数据（仅 connector）仍可解析；未知事件的遗留行在读取时被安全丢弃。
    assert svc.parse_events('["connector.sync_failed"]') == [svc.EVENT_CONNECTOR_SYNC_FAILED]
    assert svc.parse_events(
        '["connector.sync_failed","document.processing_failed","bogus.event"]'
    ) == [svc.EVENT_CONNECTOR_SYNC_FAILED, svc.EVENT_DOCUMENT_PROCESSING_FAILED]


# ── worker：领取/重试/terminal/禁用/清理/fencing ───────────────────
@pytest.mark.asyncio
async def test_worker_success_and_retry_terminal_matrix(env):
    endpoint, _ = await _make_endpoint(env)
    delivery = await _add_delivery(env, endpoint)
    retryable = svc.SendOutcome(False, True, 500, 10, "http_500")
    terminal = svc.SendOutcome(False, False, 400, 10, "http_400")
    success = svc.SendOutcome(True, False, 200, 10, None)

    # 1) 三连 5xx：failed(1m) → failed(5m) → terminal（max attempts=3）。
    sender = _RetrySender([retryable, retryable, retryable])
    assert (
        await svc.outbound_webhook_service.poll_once(session_factory=env.factory, sender=sender)
        == 1
    )
    row = await _get_delivery(env, delivery.id)
    assert row.status == OutboundWebhookDeliveryStatus.FAILED
    assert row.attempts == 1
    delta = (row.next_attempt_at - utcnow()).total_seconds()
    assert 40 <= delta <= 70, delta  # ~1 分钟

    async with env.factory() as db:
        await db.execute(
            update(OutboundWebhookDelivery)
            .where(OutboundWebhookDelivery.id == delivery.id)
            .values(next_attempt_at=utcnow() - timedelta(seconds=1))
        )
        await db.commit()
    assert (
        await svc.outbound_webhook_service.poll_once(session_factory=env.factory, sender=sender)
        == 1
    )
    row = await _get_delivery(env, delivery.id)
    assert row.status == OutboundWebhookDeliveryStatus.FAILED and row.attempts == 2
    delta = (row.next_attempt_at - utcnow()).total_seconds()
    assert 270 <= delta <= 330, delta  # ~5 分钟

    async with env.factory() as db:
        await db.execute(
            update(OutboundWebhookDelivery)
            .where(OutboundWebhookDelivery.id == delivery.id)
            .values(next_attempt_at=utcnow() - timedelta(seconds=1))
        )
        await db.commit()
    assert (
        await svc.outbound_webhook_service.poll_once(session_factory=env.factory, sender=sender)
        == 1
    )
    row = await _get_delivery(env, delivery.id)
    assert row.status == OutboundWebhookDeliveryStatus.TERMINAL
    assert row.attempts == 3
    assert row.next_attempt_at is None
    # 终态不再领取。
    assert (
        await svc.outbound_webhook_service.poll_once(session_factory=env.factory, sender=sender)
        == 0
    )

    # 2) 400 立即 terminal。
    delivery2 = await _add_delivery(env, endpoint)
    sender2 = _RetrySender([terminal])
    await svc.outbound_webhook_service.poll_once(session_factory=env.factory, sender=sender2)
    row2 = await _get_delivery(env, delivery2.id)
    assert row2.status == OutboundWebhookDeliveryStatus.TERMINAL

    # 3) 2xx succeeded。
    delivery3 = await _add_delivery(env, endpoint)
    sender3 = _RetrySender([success])
    await svc.outbound_webhook_service.poll_once(session_factory=env.factory, sender=sender3)
    row3 = await _get_delivery(env, delivery3.id)
    assert row3.status == OutboundWebhookDeliveryStatus.SUCCEEDED
    assert row3.last_response_code == 200


@pytest.mark.asyncio
async def test_disabled_endpoint_is_not_delivered(env):
    endpoint, _ = await _make_endpoint(env)
    delivery = await _add_delivery(env, endpoint)
    async with env.factory() as db:
        await db.execute(
            update(OutboundWebhookEndpoint)
            .where(OutboundWebhookEndpoint.id == endpoint.id)
            .values(enabled=False)
        )
        await db.commit()

    sender = _RetrySender([])  # 一旦发送会 IndexError
    await svc.outbound_webhook_service.poll_once(session_factory=env.factory, sender=sender)
    row = await _get_delivery(env, delivery.id)
    assert row.status == OutboundWebhookDeliveryStatus.TERMINAL
    assert row.last_error == "endpoint_disabled"
    assert sender.calls == []


@pytest.mark.asyncio
async def test_delivery_claim_is_fenced_by_attempts(env):
    endpoint, _ = await _make_endpoint(env)
    delivery = await _add_delivery(env, endpoint)

    # 未领取（attempts=0）时旧 worker 以 claimed_attempt=1 写回：必须落空。
    await svc.outbound_webhook_service._finish_delivery(
        env.factory, delivery.id, 1, svc.SendOutcome(True, False, 200, 1, None)
    )
    row = await _get_delivery(env, delivery.id)
    assert row.status == OutboundWebhookDeliveryStatus.PENDING

    # 领取一次后 attempts=1；携带旧代数 0 的迟到结果不得覆盖。
    sender = _RetrySender([svc.SendOutcome(False, True, 500, 1, "http_500")])
    await svc.outbound_webhook_service.poll_once(session_factory=env.factory, sender=sender)
    await svc.outbound_webhook_service._finish_delivery(
        env.factory, delivery.id, 0, svc.SendOutcome(True, False, 200, 1, None)
    )
    row = await _get_delivery(env, delivery.id)
    assert row.status == OutboundWebhookDeliveryStatus.FAILED
    assert row.attempts == 1


@pytest.mark.asyncio
async def test_claim_statement_uses_skip_locked_on_mysql(env):
    stmt = svc.build_claim_stmt(utcnow())
    sql = str(stmt.compile(dialect=mysql.dialect(), compile_kwargs={"literal_binds": True}))
    normalized = " ".join(sql.upper().split())
    assert "FOR UPDATE SKIP LOCKED" in normalized
    assert "NEXT_ATTEMPT_AT" in normalized


@pytest.mark.asyncio
async def test_cleanup_is_bounded_and_only_terminal(env):
    endpoint, _ = await _make_endpoint(env)
    old = utcnow() - timedelta(days=31)
    new = utcnow()

    async def add(status, created_at):
        async with env.factory() as db:
            row = OutboundWebhookDelivery(
                endpoint_id=endpoint.id,
                org_id=1,
                event_type=svc.EVENT_CONNECTOR_SYNC_FAILED,
                payload="{}",
                status=status,
                attempts=0,
                next_attempt_at=None,
                created_at=created_at,
            )
            db.add(row)
            await db.commit()
            await db.refresh(row)
            return row.id

    old_terminal = await add(OutboundWebhookDeliveryStatus.TERMINAL, old)
    old_succeeded = await add(OutboundWebhookDeliveryStatus.SUCCEEDED, old)
    old_pending = await add(OutboundWebhookDeliveryStatus.PENDING, old)
    new_terminal = await add(OutboundWebhookDeliveryStatus.TERMINAL, new)

    removed = await svc.cleanup_terminal_deliveries(env.factory, limit=1)
    assert removed == 1
    async with env.factory() as db:
        ids = {row.id for row in (await db.execute(select(OutboundWebhookDelivery))).scalars()}
    assert old_terminal not in ids  # 最旧终态先删
    assert {old_succeeded, old_pending, new_terminal} <= ids
    # 每轮限量：再清 1 行；pending 永不被清理。
    assert await svc.cleanup_terminal_deliveries(env.factory, limit=1) == 1
    assert await svc.cleanup_terminal_deliveries(env.factory, limit=10) == 0
    async with env.factory() as db:
        rows = (await db.execute(select(OutboundWebhookDelivery))).scalars().all()
    assert {row.id for row in rows} == {old_pending, new_terminal}


@pytest.mark.asyncio
async def test_test_send_is_synchronous_and_not_queued(env):
    endpoint, _ = await _make_endpoint(env)
    sender = _RetrySender([svc.SendOutcome(True, False, 200, 12, None)])
    async with env.factory() as db:
        outcome = await svc.test_endpoint_delivery(db, 1, endpoint.id, sender=sender)
    assert outcome.success is True and outcome.status_code == 200
    assert len(sender.calls) == 1
    async with env.factory() as db:
        assert (await db.execute(select(OutboundWebhookDelivery))).scalars().all() == []
