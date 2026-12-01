"""批次二十八：GitHub 客户端单测（固定主机 / 过滤 / 上限 / 错误码 / 保密）。

全部通过注入 ``httpx.MockTransport`` 执行，绝不发起真实外网请求。
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.services.connector_fetch import ConnectorFetchError
from app.services.connector_github import (
    GITHUB_API_BASE,
    GithubClient,
    GithubValidationError,
    normalize_github_branch,
    normalize_github_paths,
    normalize_github_repo,
    validate_github_token,
)

REPO = "acme/docs"
BRANCH = "main"
TOKEN = "ghp_SUPER_SECRET_TOKEN_VALUE"


def _tree(*entries: tuple[str, str], truncated: bool = False) -> httpx.Response:
    payload = {
        "sha": "root",
        "truncated": truncated,
        "tree": [{"path": path, "type": "blob", "sha": sha, "size": 10} for path, sha in entries],
    }
    return httpx.Response(200, json=payload)


def _client(handler, **kwargs) -> GithubClient:
    kwargs.setdefault("timeout_seconds", 5.0)
    kwargs.setdefault("total_timeout_seconds", 5.0)
    kwargs.setdefault("max_files", 100)
    kwargs.setdefault("max_file_bytes", 1_000_000)
    kwargs.setdefault("unauth_max_files", 20)
    return GithubClient(transport=httpx.MockTransport(handler), **kwargs)


def _capture(handler, sink: list[httpx.Request]):
    def _wrapped(request: httpx.Request) -> httpx.Response:
        sink.append(request)
        return handler(request)

    return _wrapped


@pytest.mark.asyncio
async def test_list_docs_fixed_host_headers_and_auth():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return _tree(("README.md", "sha-1"))

    client = _client(_capture(handler, requests), token=TOKEN)
    files = await client.list_docs(REPO, "main")

    assert files[0].path == "README.md" and files[0].blob_sha == "sha-1"
    assert len(requests) == 1
    request = requests[0]
    assert request.url.scheme == "https"
    assert request.url.host == "api.github.com"
    assert str(request.url).startswith(f"{GITHUB_API_BASE}/repos/acme/docs/git/trees/main")
    assert request.headers["user-agent"] == "DocMind-Connector/1.0"
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.headers["x-github-api-version"] == "2022-11-28"
    assert parse_qs(urlsplit(str(request.url)).query) == {"recursive": ["1"]}


@pytest.mark.asyncio
async def test_list_docs_without_token_has_no_authorization_header():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return _tree(("docs/a.md", "s1"))

    client = _client(_capture(handler, requests))
    await client.list_docs(REPO, "main")
    assert "authorization" not in requests[0].headers


@pytest.mark.asyncio
async def test_list_docs_filters_blobs_extensions_prefixes_and_sorts():
    def handler(request: httpx.Request) -> httpx.Response:
        payload = {
            "tree": [
                {"path": "docs/b.md", "type": "blob", "sha": "b"},
                {"path": "docs/a.md", "type": "blob", "sha": "a"},
                {"path": "docs/c.MD", "type": "blob", "sha": "c"},
                {"path": "docs/guide.rst", "type": "blob", "sha": "r"},
                {"path": "docs/image.png", "type": "blob", "sha": "p"},
                {"path": "docs/tree", "type": "tree", "sha": "t"},
                {"path": "src/x.md", "type": "blob", "sha": "x"},
                {"path": "notes.mdx", "type": "blob", "sha": "m"},
                {"path": "docs/nested/deep.markdown", "type": "blob", "sha": "d"},
                {"path": "docs/plain.txt", "type": "blob", "sha": "t2"},
            ]
        }
        return httpx.Response(200, json=payload)

    client = _client(handler)
    files = await client.list_docs(REPO, "main", ["docs"])
    assert [file.path for file in files] == [
        "docs/a.md",
        "docs/b.md",
        "docs/c.MD",
        "docs/guide.rst",
        "docs/nested/deep.markdown",
        "docs/plain.txt",
    ]


@pytest.mark.asyncio
async def test_list_docs_skips_traversal_and_absolute_tree_paths():
    def handler(request: httpx.Request) -> httpx.Response:
        return _tree(
            ("../secret.md", "x"),
            ("/etc/passwd.md", "y"),
            ("docs/../escape.md", "z"),
            ("docs\\windows.md", "w"),
            ("docs/ok.md", "v"),
        )

    client = _client(handler)
    files = await client.list_docs(REPO, "main")
    assert [file.path for file in files] == ["docs/ok.md"]


@pytest.mark.asyncio
async def test_list_docs_unauth_cap_and_authed_cap():
    entries = tuple((f"docs/{i}.md", f"sha-{i}") for i in range(3))

    def handler(request: httpx.Request) -> httpx.Response:
        return _tree(*entries)

    unauth = _client(handler, unauth_max_files=2, max_files=100)
    with pytest.raises(ConnectorFetchError) as exc:
        await unauth.list_docs(REPO, "main")
    assert exc.value.code == "github_too_many_files"

    authed = _client(handler, token=TOKEN, unauth_max_files=2, max_files=100)
    assert len(await authed.list_docs(REPO, "main")) == 3

    too_small = _client(handler, token=TOKEN, max_files=2)
    with pytest.raises(ConnectorFetchError) as exc2:
        await too_small.list_docs(REPO, "main")
    assert exc2.value.code == "github_too_many_files"


@pytest.mark.asyncio
async def test_list_docs_skips_git_symlink_blobs():
    def handler(request: httpx.Request) -> httpx.Response:
        payload = {
            "tree": [
                {"path": "docs/link.md", "type": "blob", "sha": "link", "mode": "120000"},
                {"path": "docs/real.md", "type": "blob", "sha": "real", "mode": "100644"},
                {"path": "docs/exec.md", "type": "blob", "sha": "exec", "mode": "100755"},
            ]
        }
        return httpx.Response(200, json=payload)

    files = await _client(handler).list_docs(REPO, "main")
    # git symlink 的内容是链接目标而非文档正文；普通/可执行 blob 保留。
    assert [file.path for file in files] == ["docs/exec.md", "docs/real.md"]


@pytest.mark.asyncio
async def test_async_client_hardening_kwargs(monkeypatch):
    from app.services import connector_github as mod

    captured: list[dict] = []
    real_client = httpx.AsyncClient

    class RecordingClient(real_client):
        def __init__(self, *args, **kwargs):
            captured.append(dict(kwargs))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(mod.httpx, "AsyncClient", RecordingClient)
    client = _client(lambda request: _tree(("README.md", "sha-1")))
    await client.list_docs(REPO, "main")

    assert captured, "客户端必须通过 httpx.AsyncClient 发出请求"
    assert captured[0]["follow_redirects"] is False
    assert captured[0]["trust_env"] is False
    assert isinstance(captured[0]["timeout"], httpx.Timeout)


@pytest.mark.asyncio
async def test_redirect_response_is_not_followed_to_other_host():
    hosts: list[str] = []
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        urls.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://evil.example/steal"})

    with pytest.raises(ConnectorFetchError) as exc:
        await _client(handler).list_docs(REPO, "main")
    assert exc.value.code == "github_error"
    # 只请求过固定 API 主机一次；302 的 Location 绝不被跟随。
    assert hosts == ["api.github.com"]
    assert len(urls) == 1


@pytest.mark.asyncio
async def test_list_docs_truncated_and_empty_are_failures():
    def truncated(request: httpx.Request) -> httpx.Response:
        return _tree(("a.md", "1"), truncated=True)

    with pytest.raises(ConnectorFetchError) as exc:
        await _client(truncated).list_docs(REPO, "main")
    assert exc.value.code == "github_too_many_files"

    def only_binary(request: httpx.Request) -> httpx.Response:
        return _tree(("logo.png", "1"), ("docs", "2"))

    with pytest.raises(ConnectorFetchError) as exc2:
        await _client(only_binary).list_docs(REPO, "main")
    assert exc2.value.code == "github_empty"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "headers", "code"),
    [
        (401, {}, "github_auth"),
        (403, {"x-ratelimit-remaining": "0"}, "github_rate_limited"),
        (403, {}, "github_auth"),
        (404, {}, "github_not_found"),
        (422, {}, "github_error"),
        (429, {"retry-after": "30"}, "github_rate_limited"),
        (500, {}, "github_error"),
    ],
)
async def test_list_docs_status_mapping_never_leaks_body_or_token(status, headers, code):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers=headers, text="TOP-SECRET-RESPONSE-BODY")

    with pytest.raises(ConnectorFetchError) as exc:
        await _client(handler, token=TOKEN).list_docs(REPO, "main")
    assert exc.value.code == code
    assert TOKEN not in str(exc.value)
    assert "TOP-SECRET-RESPONSE-BODY" not in str(exc.value)


@pytest.mark.asyncio
async def test_get_file_returns_utf8_text_and_uses_raw_accept():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"# Hello\n\nDoc body.")

    client = _client(_capture(handler, requests))
    text = await client.get_file(REPO, "main", "docs/readme.md")
    assert text == "# Hello\n\nDoc body."
    request = requests[0]
    assert request.headers["accept"] == "application/vnd.github.raw"
    assert request.url.host == "api.github.com"
    assert request.url.path.endswith("/contents/docs/readme.md")
    assert parse_qs(urlsplit(str(request.url)).query) == {"ref": ["main"]}


@pytest.mark.asyncio
async def test_get_file_size_non_text_empty_and_404():
    def too_large(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"a" * 20)

    with pytest.raises(ConnectorFetchError) as exc:
        await _client(too_large, max_file_bytes=10).get_file(REPO, "main", "a.md")
    assert exc.value.code == "github_file_too_large"

    def binary(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"\xff\xfe\x00bad")

    with pytest.raises(ConnectorFetchError) as exc2:
        await _client(binary).get_file(REPO, "main", "a.md")
    assert exc2.value.code == "github_not_text"

    def empty(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"   \n")

    with pytest.raises(ConnectorFetchError) as exc3:
        await _client(empty).get_file(REPO, "main", "a.md")
    assert exc3.value.code == "github_empty_file"

    def missing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    with pytest.raises(ConnectorFetchError) as exc4:
        await _client(missing).get_file(REPO, "main", "a.md")
    assert exc4.value.code == "github_not_found" and exc4.value.not_found


def test_input_validation_linear_and_bounded():
    assert normalize_github_repo(" acme/docs ") == "acme/docs"
    assert normalize_github_repo("acme/.github") == "acme/.github"
    for bad in (
        "acme",
        "acme/docs/extra",
        "/docs",
        "acme/docs/",
        "acme/../docs",
        "acme/do cs",
        "acme/do\\cs",
        "acme/" + "x" * 101,
        "../docs",
    ):
        with pytest.raises(GithubValidationError):
            normalize_github_repo(bad)
    with pytest.raises(GithubValidationError):
        normalize_github_repo("x" * 40 + "/docs")

    assert normalize_github_branch(None) == "main"
    assert normalize_github_branch(" release/v1 ") == "release/v1"
    for bad_branch in ("a" * 101, "../x", "/x", "x/", "x..y", "a b", "a~b", "a@{b"):
        with pytest.raises(GithubValidationError):
            normalize_github_branch(bad_branch)

    assert normalize_github_paths(None) is None
    assert normalize_github_paths([]) == []
    assert normalize_github_paths(["./docs/", "docs", "src//guide", ""]) == [
        "docs",
        "src/guide",
    ]
    for bad_paths in (
        ["/etc"],
        ["../secret"],
        ["docs/../secret"],
        ["C:\\docs"],
        ["a" * 201],
        [f"p{i}" for i in range(51)],
    ):
        with pytest.raises(GithubValidationError):
            normalize_github_paths(bad_paths)

    assert validate_github_token(" ghp_abc ") == "ghp_abc"
    for bad_token in ("", "a" * 501, "ghp_abc def", "ghp_\x01abc"):
        with pytest.raises(GithubValidationError):
            validate_github_token(bad_token)


@pytest.mark.asyncio
async def test_client_rejects_unsafe_repo_without_network():
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("不得发出请求")

    client = _client(handler)
    with pytest.raises(ConnectorFetchError) as exc:
        await client.list_docs("acme/../docs", "main")
    assert exc.value.code == "github_error"


@pytest.mark.asyncio
async def test_tree_payload_size_guard_is_bounded():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"{" + b"a" * 2_100_000 + b"}")

    with pytest.raises(ConnectorFetchError) as exc:
        await _client(handler).list_docs(REPO, "main")
    assert exc.value.code == "github_too_many_files"
