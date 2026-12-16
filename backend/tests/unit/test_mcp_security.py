"""出站 MCP 安全边界测试（批次五十五）。

覆盖：SSRF 矩阵（localhost/回环/私网/链路本地/云元数据/NAT64/映射 IPv6/
元数据主机/`.localhost`/DNS 全解析/重绑定固定/重定向不跟随）、http 开发
开关、TLS 校验默认、stdio 平台管理员 + 命令 allowlist + 无 shell 展开、
密钥加密/掩码/脱敏、`${VAR}` 展开策略、工具发现脱敏与上限。
"""

from __future__ import annotations

import asyncio
import ipaddress

import pytest

from app.agent.mcp import security


def _parse(url: str, **kwargs):
    return security.parse_server_url(url, **kwargs)


@pytest.mark.parametrize(
    "url",
    [
        "https://localhost/mcp",
        "https://127.0.0.1/mcp",
        "https://[::1]/mcp",
        "https://10.0.0.1/mcp",
        "https://172.16.0.9/mcp",
        "https://192.168.1.1/mcp",
        "https://169.254.169.254/latest/meta-data",
        "https://100.100.100.200/latest/meta-data",
        "https://metadata.google.internal/computeMetadata/v1",
        "https://instance-data/latest",
        "https://foo.localhost/mcp",
        "https://[::ffff:127.0.0.1]/mcp",
        "https://[64:ff9b::7f00:1]/mcp",
    ],
)
def test_ssrf_blocks_private_loopback_metadata(url):
    with pytest.raises(security.MCPBlockedTargetError) as excinfo:
        _parse(url)
    assert excinfo.value.code in ("blocked_url", "blocked_host")


def test_ssrf_allows_public_https_and_rejects_http_by_default():
    target = _parse("https://example.com/mcp")
    assert target.host == "example.com" and target.port == 443
    with pytest.raises(security.MCPValidationError) as excinfo:
        _parse("http://example.com/mcp")
    assert excinfo.value.code == "insecure_scheme"


def test_ssrf_http_dev_switch_and_userinfo():
    target = _parse("http://example.com:8080/mcp", allow_http=True)
    assert target.scheme == "http" and target.port == 8080
    with pytest.raises(security.MCPValidationError):
        _parse("https://user:pass@example.com/mcp")
    with pytest.raises(security.MCPValidationError):
        _parse("ftp://example.com/mcp")


def test_ssrf_platform_exemption_allows_private_but_not_metadata():
    assert _parse("https://127.0.0.1:9000/mcp", allow_private=True).host == "127.0.0.1"
    assert _parse("https://10.1.2.3/mcp", allow_private=True).port == 443
    # 豁免不打开云元数据（链路本地）面。
    for url in (
        "https://169.254.169.254/latest",
        "https://metadata.google.internal/",
    ):
        with pytest.raises(security.MCPBlockedTargetError):
            _parse(url, allow_private=True)


def test_dns_all_resolved_addresses_must_pass():
    async def public(host, port):
        return ["93.184.216.34", "2606:2800:220:1::1"]

    async def mixed(host, port):
        return ["93.184.216.34", "10.0.0.5"]

    async def private_only(host, port):
        return ["192.168.0.10"]

    async def empty(host, port):
        return []

    target = asyncio.run(
        security.resolve_connect_target("https://example.com/mcp", resolver=public)
    )
    assert target[1] == "93.184.216.34"  # IPv4 优先

    for resolver in (mixed, private_only, empty):
        with pytest.raises(security.MCPBlockedTargetError):
            asyncio.run(
                security.resolve_connect_target("https://evil.example/mcp", resolver=resolver)
            )


def test_dns_rebinding_is_closed_by_ip_pinning():
    """校验通过的 IP 被固定；未登记 host 的连接在传输层 fail closed。"""
    target = _parse("https://example.com/mcp")

    async def public(host, port):
        return ["93.184.216.34"]

    parsed, pinned = asyncio.run(
        security.resolve_connect_target("https://example.com/mcp", resolver=public)
    )
    assert pinned == "93.184.216.34"
    client = security.build_pinned_client(parsed, pinned, timeout=5, verify_tls=True)

    async def attempt():
        import httpcore2

        backend = client._transport._pool._network_backend
        with pytest.raises(httpcore2.ConnectError):
            await backend.connect_tcp("rebound.attacker.test", 443, timeout=0.1)
        await client.aclose()

    asyncio.run(attempt())
    assert target.host == "example.com"


async def _serve_http_once():
    """本地一次性 HTTP server：返回 200 ok，用于证明连接落到了 pinned IP。"""

    async def handler(reader, writer):
        try:
            await asyncio.wait_for(reader.read(4096), timeout=0.5)
        except Exception:  # noqa: BLE001
            pass
        try:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        except Exception:  # noqa: BLE001
            pass
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    return server, port


def test_pinned_transport_refuses_unpinned_host():
    """传输层 fail-closed：未登记的 host 必须拒绝，即使它能被本地解析/连接。

    变异杀伤力：把 ``if pinned is None: raise`` 改成回退到 host（或直接传 None）
    时，本测试会真的连上本地 server / 抛非 ConnectError，从而 RED。
    """

    async def scenario():
        import httpcore2

        server, port = await _serve_http_once()
        try:
            parsed = _parse("https://pinned.example/mcp")
            client = security.build_pinned_client(parsed, "127.0.0.1", timeout=2, verify_tls=False)
            try:
                backend = client._transport._pool._network_backend
                with pytest.raises(httpcore2.ConnectError):
                    await backend.connect_tcp("127.0.0.1", port, timeout=0.5)
            finally:
                await client.aclose()
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


def test_pinned_client_uses_validated_ip_without_re_resolution():
    """DNS rebinding：首次解析只发生一次；请求期使用已固定 IP（不再解析 host）。

    解析器第一次给公网地址、若再次解析会给私网地址；实际请求落到本地 pinned
    IP 并成功，且解析器调用次数保持 1 —— 证明没有校验后的二次解析窗口。
    """

    async def scenario():
        server, port = await _serve_http_once()
        try:
            calls: list[tuple[str, int]] = []

            async def resolver(host: str, p: int) -> list[str]:
                calls.append((host, p))
                return ["93.184.216.34"] if len(calls) == 1 else ["10.0.0.5"]

            parsed, pinned = await security.resolve_connect_target(
                f"http://rebind.invalid:{port}/mcp", resolver=resolver, allow_http=True
            )
            assert pinned == "93.184.216.34"
            assert len(calls) == 1

            client = security.build_pinned_client(parsed, "127.0.0.1", timeout=3, verify_tls=False)
            try:
                response = await client.get(f"http://rebind.invalid:{port}/ping")
                assert response.status_code == 200
                assert response.text == "ok"
                # 请求期间没有任何二次 DNS 解析。
                assert len(calls) == 1
            finally:
                await client.aclose()
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


def test_redirects_not_followed_and_tls_default():
    parsed = _parse("https://example.com/mcp")
    client = security.build_pinned_client(parsed, "93.184.216.34", timeout=5, verify_tls=True)
    assert client.follow_redirects is False
    assert client.trust_env is False
    asyncio.run(client.aclose())


def test_manager_rejects_insecure_tls_without_switch(monkeypatch):
    from app.agent.mcp.config import MCPServerConfig
    from app.agent.mcp.manager import MCPManager
    from app.core.config import settings

    monkeypatch.setattr(settings, "MCP_ALLOW_INSECURE_TLS", False)
    cfg = MCPServerConfig(
        name="tls",
        transport="http",
        url="https://example.com/mcp",
        verify_tls=False,
    )
    with pytest.raises(security.MCPSecurityError) as excinfo:
        MCPManager()._validate_runtime_config(cfg)
    assert excinfo.value.code == "insecure_tls"


# ── stdio ────────────────────────────────────────────────────────────


def test_stdio_platform_admin_only():
    with pytest.raises(security.MCPValidationError) as excinfo:
        security.validate_stdio_config(
            command="npx", args=[], env={}, cwd=None, platform_admin=False
        )
    assert excinfo.value.code == "stdio_forbidden"


def test_stdio_command_allowlist_default_empty(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "MCP_STDIO_COMMAND_ALLOWLIST", [])
    with pytest.raises(security.MCPValidationError) as excinfo:
        security.validate_stdio_config(
            command="npx", args=["-y", "pkg"], env={}, cwd=None, platform_admin=True
        )
    assert excinfo.value.code == "stdio_not_allowed"


def test_stdio_command_allowlist_and_shell_metacharacters(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "MCP_STDIO_COMMAND_ALLOWLIST", ["npx"])
    security.validate_stdio_config(
        command="npx", args=["-y", "pkg"], env={}, cwd=None, platform_admin=True
    )
    for command in ("npx; rm -rf /", "npx && curl evil", "`npx`", "npx\nmalicious"):
        with pytest.raises(security.MCPValidationError):
            security.validate_stdio_config(
                command=command, args=[], env={}, cwd=None, platform_admin=True
            )
    with pytest.raises(security.MCPValidationError) as excinfo:
        security.validate_stdio_config(
            command="python", args=[], env={}, cwd=None, platform_admin=True
        )
    assert excinfo.value.code == "command_not_allowed"


def test_stdio_arg_bounds(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "MCP_STDIO_COMMAND_ALLOWLIST", ["npx"])
    with pytest.raises(security.MCPValidationError):
        security.validate_stdio_config(
            command="npx",
            args=[str(i) for i in range(security.MAX_ARGS + 1)],
            env={},
            cwd=None,
            platform_admin=True,
        )
    with pytest.raises(security.MCPValidationError):
        security.validate_stdio_config(
            command="npx",
            args=["x" * (security.MAX_ARG_LENGTH + 1)],
            env={},
            cwd=None,
            platform_admin=True,
        )
    with pytest.raises(security.MCPValidationError):
        security.validate_stdio_config(
            command="npx", args=["ok\x00bad"], env={}, cwd=None, platform_admin=True
        )


def test_stdio_shell_metacharacters_in_args_rejected(monkeypatch):
    """allowlisted command + 含 shell 元字符的参数也必须拒绝（独立于 allowlist）。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "MCP_STDIO_COMMAND_ALLOWLIST", ["npx"])
    # 正常参数仍允许，确保不是 allowlist/长度分支误杀。
    security.validate_stdio_config(
        command="npx", args=["-y", "pkg"], env={}, cwd=None, platform_admin=True
    )
    for bad in ("pkg; rm -rf /", "a | b", "`id`", "$(id)", "x > out", "a && b"):
        with pytest.raises(security.MCPValidationError) as excinfo:
            security.validate_stdio_config(
                command="npx", args=["-y", bad], env={}, cwd=None, platform_admin=True
            )
        assert excinfo.value.code == "invalid_args", bad


def test_stdio_metachar_command_rejected_even_when_allowlisted(monkeypatch):
    """命令级元字符检查必须独立于 allowlist：allowlist 含该命令也不能放行。

    变异杀伤力：只删 ``_SHELL_META_RE.search(cmd)`` 时，命令会通过 allowlist
    校验（测试把同一字符串登记进 allowlist），函数静默通过 → 本测试 RED。
    """
    from app.core.config import settings

    for bad in ("npx;rm", "npx|cat", "npx`id`", "npx$(id)", "npx>out", "npx&&x"):
        monkeypatch.setattr(settings, "MCP_STDIO_COMMAND_ALLOWLIST", [bad.lower()])
        with pytest.raises(security.MCPValidationError) as excinfo:
            security.validate_stdio_config(
                command=bad, args=[], env={}, cwd=None, platform_admin=True
            )
        assert excinfo.value.code == "invalid_command", bad


# ── 密钥 ─────────────────────────────────────────────────────────────


@pytest.fixture
def fernet_key(monkeypatch):
    from cryptography.fernet import Fernet

    from app.core.config import settings

    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", key)
    return key


def test_secret_mapping_encrypt_mask_and_no_plaintext(fernet_key):
    plaintext = {"Authorization": "Bearer super-secret-token", "X-Api-Key": "abc123"}
    ciphertext = security.encrypt_mapping(plaintext)
    assert ciphertext and "super-secret-token" not in ciphertext
    assert "abc123" not in ciphertext
    assert security.decrypt_mapping(ciphertext) == plaintext
    assert security.mask_mapping(plaintext) == {
        "Authorization": "••••",
        "X-Api-Key": "••••",
    }
    assert security.encrypt_mapping({}) is None
    assert security.decrypt_mapping(None) == {}


def test_secret_decrypt_wrong_key_is_explicit(fernet_key, monkeypatch):
    from cryptography.fernet import Fernet

    from app.core.config import settings

    ciphertext = security.encrypt_mapping({"token": "value"})
    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", Fernet.generate_key().decode())
    with pytest.raises(security.MCPSecretError) as excinfo:
        security.decrypt_mapping(ciphertext)
    assert excinfo.value.code in ("mcp_key_mismatch", "mcp_secret_corrupt")


def test_secret_encrypt_without_key_is_explicit(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", "")
    with pytest.raises(security.MCPSecretError) as excinfo:
        security.encrypt_mapping({"token": "x"})
    assert excinfo.value.code == "mcp_key_missing"


def test_sanitize_text_removes_secrets_and_urls(fernet_key):
    raw = (
        "connect https://user:pass@example.com/mcp?token=leaked failed; "
        "Authorization=Bearer abcdef123; api_key=xyz; "
        "Proxy-Authorization: Basic dXNlcjpwYXNz; "
        "cipher gAAAAAabcdefghijklmnop"
    )
    clean = security.sanitize_text(raw)
    for leaked in (
        "leaked",
        "abcdef123",
        "xyz",
        "dXNlcjpwYXNz",
        "gAAAAAabcdefghijklmnop",
        "user:pass",
    ):
        assert leaked not in clean
    assert "[url]" in clean


def test_env_expansion_only_allowlisted_non_sensitive(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "MCP_ENV_EXPANSION_ALLOWLIST", ["PUBLIC_BASE_URL"])
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://docmind.example.com")
    assert (
        security.expand_deployment_vars("${PUBLIC_BASE_URL}/mcp")
        == "https://docmind.example.com/mcp"
    )
    with pytest.raises(security.MCPValidationError):
        security.expand_deployment_vars("${GITHUB_TOKEN}")
    with pytest.raises(security.MCPValidationError):
        security.expand_deployment_vars("${PUBLIC_BASE_URL}-${SOME_TOKEN}")


def test_tool_descriptor_is_bounded_and_sanitized():
    class Desc:
        name = "t" * 300
        description = "https://secret.example/?token=leak " + ("x" * 1000)
        input_schema = {
            "type": "object",
            "properties": {f"p{i}": {"type": "string"} for i in range(2000)},
        }
        read_only = True

    safe = security.sanitize_tool_descriptor(Desc())
    assert len(safe["name"]) <= 200
    assert "token=leak" not in safe["description"]
    assert len(safe["description"]) <= security.MAX_TOOL_DESCRIPTION_LENGTH
    assert safe["input_schema"].get("x-truncated") is True
    assert safe["read_only"] is True


def test_ip_matrix_covers_metadata_and_exemption():
    assert security.is_forbidden_ip("169.254.169.254") is True
    assert security.is_forbidden_ip("169.254.169.254", allow_private=True) is True
    assert security.is_forbidden_ip("127.0.0.1") is True
    assert security.is_forbidden_ip("127.0.0.1", allow_private=True) is False
    assert security.is_forbidden_ip("10.0.0.1", allow_private=True) is False
    assert security.is_forbidden_ip("8.8.8.8") is False
    assert security.is_forbidden_ip("::ffff:10.0.0.1") is True
    assert security.is_forbidden_ip("64:ff9b::a00:1") is True
    assert ipaddress.ip_address("8.8.8.8").is_global


@pytest.mark.asyncio
async def test_default_resolver_uses_async_loop_getaddrinfo(monkeypatch):
    """Phase 0 回归：_default_resolver 必须调用异步 loop.getaddrinfo 而非 await 同步 socket.getaddrinfo。

    修复前：``await socket.getaddrinfo(...)`` 必然抛出 ``TypeError: object list can't be used in 'await' expression``。

    变异点：改回 ``await socket.getaddrinfo(...)`` → 本用例红。
    """
    import asyncio
    import socket
    from unittest.mock import AsyncMock

    fake_infos = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        (
            socket.AF_INET6,
            socket.SOCK_STREAM,
            6,
            "",
            ("2606:2800:220:1:248:1893:25c8:1946", 443, 0, 0),
        ),
    ]
    loop = asyncio.get_running_loop()
    mock_getaddrinfo = AsyncMock(return_value=fake_infos)
    monkeypatch.setattr(loop, "getaddrinfo", mock_getaddrinfo)

    addresses = await security._default_resolver("example.com", 443)

    assert addresses == ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]
    mock_getaddrinfo.assert_awaited_once_with("example.com", 443, type=socket.SOCK_STREAM)
