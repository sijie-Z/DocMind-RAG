"""批次二十九：Notion 客户端/发现单测（固定主机 / 上限 / 错误码 / 保密）。

全部通过注入 ``httpx.MockTransport`` 或 fake client 执行，绝不发起真实外网请求。
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.services.connector_fetch import ConnectorFetchError
from app.services.connector_notion import (
    NOTION_API_BASE,
    NotionClient,
    NotionPage,
    NotionValidationError,
    discover_notion_pages,
    normalize_notion_page_id,
    normalize_notion_page_ids,
    validate_notion_token,
)

TOKEN = "ntn_SUPER_SECRET_INTEGRATION_TOKEN"
ROOT = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
ROOT_DASHED = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
CHILD = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
GRAND = "cccccccccccccccccccccccccccccccc"
OTHER = "dddddddddddddddddddddddddddddddd"
BLOCK_1 = "11111111111111111111111111111111"
BLOCK_2 = "22222222222222222222222222222222"
BLOCK_3 = "33333333333333333333333333333333"


def _client(handler, **kwargs) -> NotionClient:
    kwargs.setdefault("token", TOKEN)
    kwargs.setdefault("timeout_seconds", 5.0)
    kwargs.setdefault("total_timeout_seconds", 5.0)
    kwargs.setdefault("api_version", "2022-06-28")
    return NotionClient(transport=httpx.MockTransport(handler), **kwargs)


def _capture(handler, sink: list[httpx.Request]):
    def _wrapped(request: httpx.Request) -> httpx.Response:
        sink.append(request)
        return handler(request)

    return _wrapped


def _page_payload(
    page_id: str,
    *,
    title: str = "Doc",
    last_edited_time: str = "2026-12-01T00:00:00.000Z",
    archived: bool = False,
) -> dict:
    dashed = f"{page_id[0:8]}-{page_id[8:12]}-{page_id[12:16]}-{page_id[16:20]}-{page_id[20:32]}"
    return {
        "object": "page",
        "id": dashed,
        "archived": archived,
        "last_edited_time": last_edited_time,
        "properties": {
            "title": {
                "id": "title",
                "type": "title",
                "title": [{"type": "text", "plain_text": title}],
            }
        },
    }


def _children_payload(
    *blocks: dict,
    has_more: bool = False,
    next_cursor: str | None = None,
) -> dict:
    return {
        "object": "list",
        "results": list(blocks),
        "has_more": has_more,
        "next_cursor": next_cursor,
    }


def _block(block_id: str, block_type: str, data: dict, *, has_children: bool = False) -> dict:
    return {
        "object": "block",
        "id": block_id,
        "type": block_type,
        block_type: data,
        "has_children": has_children,
    }


def _container(block_id: str, block_type: str) -> dict:
    return _block(block_id, block_type, {"rich_text": []}, has_children=True)


# ── 页面 ID / token 校验 ────────────────────────────────────────────


def test_normalize_page_id_accepts_hex_and_uuid_forms():
    assert normalize_notion_page_id(ROOT) == ROOT
    assert normalize_notion_page_id(ROOT.upper()) == ROOT
    assert normalize_notion_page_id(ROOT_DASHED) == ROOT
    assert normalize_notion_page_id(f"  {ROOT_DASHED}  ") == ROOT


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "xyz",
        ROOT[:31],
        ROOT + "a",
        "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"[:-1],  # 35 位
        "aaaaaaa-aaaaa-aaaa-aaaa-aaaaaaaaaaaa",  # 连字符位置错误
        "aaaaaaaa_aaaa_aaaa_aaaa_aaaaaaaaaaaa",
        "g" * 32,
        "x" * 65,
        None,
        123,
    ],
)
def test_normalize_page_id_rejects_invalid_without_echo(raw):
    with pytest.raises(NotionValidationError) as exc:
        normalize_notion_page_id(raw)
    if isinstance(raw, str) and raw.strip():
        assert raw.strip() not in str(exc.value)


def test_normalize_page_id_list_dedupes_and_caps():
    assert normalize_notion_page_ids([ROOT_DASHED, ROOT, CHILD]) == [ROOT, CHILD]
    assert normalize_notion_page_ids([f"{i:032x}" for i in range(20)]) == [
        f"{i:032x}" for i in range(20)
    ]
    with pytest.raises(NotionValidationError):
        normalize_notion_page_ids([])
    with pytest.raises(NotionValidationError):
        normalize_notion_page_ids([f"{i:032x}" for i in range(21)])
    with pytest.raises(NotionValidationError):
        normalize_notion_page_ids("not-a-list")


def test_validate_token_rejects_whitespace_control_and_overlong():
    assert validate_notion_token("  ntn_abc  ") == "ntn_abc"
    for bad in ("", "   ", "abc def", "ab\nc", "x" * 501, None):
        with pytest.raises(NotionValidationError):
            validate_notion_token(bad)


# ── 固定主机 / 请求头 / 认证 ───────────────────────────────────────


@pytest.mark.asyncio
async def test_get_page_fixed_host_headers_and_normalized_path():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_page_payload(ROOT))

    client = _client(_capture(handler, requests))
    page = await client.get_page(ROOT_DASHED)

    assert page.page_id == ROOT
    assert page.title == "Doc"
    assert page.last_edited_time == "2026-12-01T00:00:00.000Z"
    assert len(requests) == 1
    request = requests[0]
    assert request.url.scheme == "https"
    assert request.url.host == "api.notion.com"
    assert str(request.url) == f"{NOTION_API_BASE}/v1/pages/{ROOT}"
    assert request.headers["user-agent"] == "DocMind-Connector/1.0"
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.headers["notion-version"] == "2022-06-28"
    # 测试断言/失败信息绝不包含 token。
    assert TOKEN not in str(page)


@pytest.mark.asyncio
async def test_get_page_archived_is_not_found():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_page_payload(ROOT, archived=True))

    with pytest.raises(ConnectorFetchError) as exc:
        await _client(handler).get_page(ROOT)
    assert exc.value.code == "notion_not_found"
    assert exc.value.not_found is True


@pytest.mark.asyncio
async def test_get_page_missing_last_edited_time_is_bounded_error():
    payload = _page_payload(ROOT)
    payload.pop("last_edited_time")

    with pytest.raises(ConnectorFetchError) as exc:
        await _client(lambda request: httpx.Response(200, json=payload)).get_page(ROOT)
    assert exc.value.code == "notion_error"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code", "not_found"),
    [
        (401, "notion_auth", False),
        (403, "notion_error", False),
        (404, "notion_not_found", True),
        (429, "notion_rate_limited", False),
        (500, "notion_error", False),
    ],
)
async def test_status_mapping_does_not_leak_token(status, code, not_found):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text=f"body {TOKEN}")

    with pytest.raises(ConnectorFetchError) as exc:
        await _client(handler).get_page(ROOT)
    assert exc.value.code == code
    assert exc.value.not_found is not_found
    assert TOKEN not in str(exc.value)
    assert TOKEN not in repr(exc.value)


@pytest.mark.asyncio
async def test_redirect_is_not_followed_to_other_host():
    hosts: list[str] = []
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        urls.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://evil.example/steal"})

    with pytest.raises(ConnectorFetchError) as exc:
        await _client(handler).get_page(ROOT)
    assert exc.value.code == "notion_error"
    assert hosts == ["api.notion.com"]
    assert len(urls) == 1


@pytest.mark.asyncio
async def test_async_client_hardening_kwargs(monkeypatch):
    from app.services import connector_notion as mod

    captured: list[dict] = []
    real_client = httpx.AsyncClient

    class RecordingClient(real_client):
        def __init__(self, *args, **kwargs):
            captured.append(dict(kwargs))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(mod.httpx, "AsyncClient", RecordingClient)
    client = _client(lambda request: httpx.Response(200, json=_page_payload(ROOT)))
    await client.get_page(ROOT)

    assert captured, "客户端必须通过 httpx.AsyncClient 发出请求"
    assert captured[0]["follow_redirects"] is False
    assert captured[0]["trust_env"] is False
    assert isinstance(captured[0]["timeout"], httpx.Timeout)


# ── 子块分页 / 块数上限 ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_children_paginates_with_cursor_and_page_size():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        query = parse_qs(urlsplit(str(request.url)).query)
        if "start_cursor" not in query:
            return httpx.Response(
                200,
                json=_children_payload(
                    _block(BLOCK_1, "paragraph", {"rich_text": []}),
                    has_more=True,
                    next_cursor="cursor-1",
                ),
            )
        assert query["start_cursor"] == ["cursor-1"]
        return httpx.Response(
            200, json=_children_payload(_block(BLOCK_2, "paragraph", {"rich_text": []}))
        )

    client = _client(_capture(handler, requests))
    blocks = await client.list_children(ROOT)
    assert [block["id"] for block in blocks] == [BLOCK_1, BLOCK_2]
    assert len(requests) == 2
    first_query = parse_qs(urlsplit(str(requests[0].url)).query)
    assert first_query["page_size"] == ["100"]
    assert str(requests[0].url).startswith(f"{NOTION_API_BASE}/v1/blocks/{ROOT}/children")


@pytest.mark.asyncio
async def test_list_children_block_cap_raises_notion_too_many_blocks():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_children_payload(
                _block(BLOCK_1, "paragraph", {"rich_text": []}),
                _block(BLOCK_2, "paragraph", {"rich_text": []}),
            ),
        )

    client = _client(handler, max_blocks_per_page=1)
    with pytest.raises(ConnectorFetchError) as exc:
        await client.list_children(ROOT)
    assert exc.value.code == "notion_too_many_blocks"


@pytest.mark.asyncio
async def test_list_children_repeated_cursor_is_bounded_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_children_payload(has_more=True, next_cursor="same-cursor"),
        )

    with pytest.raises(ConnectorFetchError) as exc:
        await _client(handler).list_children(ROOT)
    assert exc.value.code == "notion_error"


@pytest.mark.asyncio
async def test_list_children_missing_cursor_when_has_more_is_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_children_payload(has_more=True, next_cursor=None))

    with pytest.raises(ConnectorFetchError) as exc:
        await _client(handler).list_children(ROOT)
    assert exc.value.code == "notion_error"


# ── 文本展平 / 递归 / 上限 ─────────────────────────────────────────


def _text_children_handler(requests: list[httpx.Request]):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/v1/blocks/{ROOT}/children":
            return httpx.Response(
                200,
                json=_children_payload(
                    _block(
                        BLOCK_1,
                        "heading_1",
                        {"rich_text": [{"plain_text": "Title"}]},
                    ),
                    _block(
                        BLOCK_2,
                        "bulleted_list_item",
                        {"rich_text": [{"plain_text": "Item"}]},
                    ),
                    _block(
                        BLOCK_3,
                        "child_page",
                        {"title": "Child page"},
                        has_children=True,
                    ),
                    _block(
                        CHILD,
                        "toggle",
                        {"rich_text": [{"plain_text": "Toggle"}]},
                        has_children=True,
                    ),
                ),
            )
        if path == f"/v1/blocks/{CHILD}/children":
            return httpx.Response(
                200,
                json=_children_payload(
                    _block(
                        OTHER,
                        "paragraph",
                        {"rich_text": [{"plain_text": "Nested"}]},
                    )
                ),
            )
        raise AssertionError(f"unexpected path {path}")

    return _capture(handler, requests)


@pytest.mark.asyncio
async def test_get_page_text_flattens_blocks_and_expands_children_not_child_pages():
    requests: list[httpx.Request] = []
    text = await _client(_text_children_handler(requests)).get_page_text(ROOT)
    assert "# Title" in text
    assert "- Item" in text
    assert "Toggle" in text
    assert "Nested" in text
    # child_page 的正文交给发现阶段：不得对其块 ID 请求 children。
    paths = [request.url.path for request in requests]
    assert f"/v1/blocks/{BLOCK_3}/children" not in paths
    assert f"/v1/blocks/{CHILD}/children" in paths


@pytest.mark.asyncio
async def test_get_page_text_empty_is_notion_empty():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_children_payload(
                _block(BLOCK_3, "child_page", {"title": "Child"}, has_children=True)
            ),
        )

    with pytest.raises(ConnectorFetchError) as exc:
        await _client(handler).get_page_text(ROOT)
    assert exc.value.code == "notion_empty"


@pytest.mark.asyncio
async def test_get_page_text_byte_cap():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_children_payload(
                _block(
                    BLOCK_1,
                    "paragraph",
                    {"rich_text": [{"plain_text": "0123456789"}]},
                )
            ),
        )

    with pytest.raises(ConnectorFetchError) as exc:
        await _client(handler, max_text_bytes=5).get_page_text(ROOT)
    assert exc.value.code == "notion_text_too_large"


@pytest.mark.asyncio
async def test_get_page_text_depth_cap_is_bounded_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_children_payload(
                _block(
                    BLOCK_1,
                    "toggle",
                    {"rich_text": [{"plain_text": "Outer"}]},
                    has_children=True,
                )
            ),
        )

    with pytest.raises(ConnectorFetchError) as exc:
        await _client(handler, max_block_depth=0).get_page_text(ROOT)
    assert exc.value.code == "notion_too_many_blocks"


@pytest.mark.asyncio
async def test_get_page_text_block_cap_across_recursion():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/blocks/{ROOT}/children":
            return httpx.Response(
                200,
                json=_children_payload(
                    _block(
                        BLOCK_1,
                        "toggle",
                        {"rich_text": [{"plain_text": "Outer"}]},
                        has_children=True,
                    )
                ),
            )
        return httpx.Response(
            200,
            json=_children_payload(
                _block(BLOCK_2, "paragraph", {"rich_text": [{"plain_text": "Inner"}]})
            ),
        )

    with pytest.raises(ConnectorFetchError) as exc:
        await _client(handler, max_blocks_per_page=1).get_page_text(ROOT)
    assert exc.value.code == "notion_too_many_blocks"


# ── BFS 发现 / 页面数与深度上限 ────────────────────────────────────


def _child_block(page_id: str, title: str = "Child") -> dict:
    return _block(page_id, "child_page", {"title": title}, has_children=True)


class FakeNotionClient:
    def __init__(
        self,
        pages: dict[str, NotionPage],
        children: dict[str, list[dict]],
        *,
        page_error: Exception | None = None,
    ) -> None:
        self.pages = pages
        self.children = children
        self.page_error = page_error
        self.page_calls: list[str] = []
        self.child_calls: list[str] = []

    async def get_page(self, page_id: str) -> NotionPage:
        self.page_calls.append(page_id)
        if self.page_error is not None:
            raise self.page_error
        page = self.pages.get(page_id)
        if page is None:
            raise ConnectorFetchError("notion_not_found", "不存在", not_found=True)
        return page

    async def list_children(self, block_id: str) -> list[dict]:
        self.child_calls.append(block_id)
        return list(self.children.get(block_id, []))


def _page(page_id: str, title: str = "Doc") -> NotionPage:
    return NotionPage(page_id=page_id, title=title, last_edited_time="2026-12-01T00:00:00.000Z")


@pytest.mark.asyncio
async def test_discovery_bfs_dedupes_and_sorts():
    pages = {
        ROOT: _page(ROOT, "Root"),
        CHILD: _page(CHILD, "B"),
        GRAND: _page(GRAND, "C"),
        OTHER: _page(OTHER, "D"),
    }
    children = {
        ROOT: [_child_block(GRAND), _child_block(CHILD)],
        CHILD: [_child_block(OTHER)],
        GRAND: [_child_block(OTHER)],
        OTHER: [],
    }
    client = FakeNotionClient(pages, children)
    result = await discover_notion_pages(client, [ROOT], max_pages=100, max_depth=4)
    assert [page.page_id for page in result] == sorted(pages)
    assert client.page_calls.count(OTHER) == 1
    assert set(client.page_calls) == set(pages)


@pytest.mark.asyncio
async def test_discovery_page_cap_is_notion_too_many_pages():
    pages = {ROOT: _page(ROOT), CHILD: _page(CHILD), GRAND: _page(GRAND)}
    children = {ROOT: [_child_block(CHILD)], CHILD: [_child_block(GRAND)], GRAND: []}
    client = FakeNotionClient(pages, children)
    with pytest.raises(ConnectorFetchError) as exc:
        await discover_notion_pages(client, [ROOT], max_pages=2, max_depth=4)
    assert exc.value.code == "notion_too_many_pages"


@pytest.mark.asyncio
async def test_discovery_depth_cap_is_notion_too_many_pages_not_silent_truncation():
    pages = {ROOT: _page(ROOT), CHILD: _page(CHILD), GRAND: _page(GRAND)}
    children = {ROOT: [_child_block(CHILD)], CHILD: [_child_block(GRAND)], GRAND: []}
    client = FakeNotionClient(pages, children)
    with pytest.raises(ConnectorFetchError) as exc:
        await discover_notion_pages(client, [ROOT], max_pages=100, max_depth=1)
    assert exc.value.code == "notion_too_many_pages"
    # 深度上限内（root=0, child=1）可正常发现两页。
    shallow = FakeNotionClient(
        {ROOT: _page(ROOT), CHILD: _page(CHILD)},
        {ROOT: [_child_block(CHILD)], CHILD: []},
    )
    assert len(await discover_notion_pages(shallow, [ROOT], max_pages=100, max_depth=1)) == 2


@pytest.mark.asyncio
async def test_discovery_missing_root_and_empty_are_failures():
    client = FakeNotionClient({}, {})
    with pytest.raises(ConnectorFetchError) as exc:
        await discover_notion_pages(client, [ROOT])
    assert exc.value.code == "notion_not_found"

    with pytest.raises(ConnectorFetchError) as exc2:
        await discover_notion_pages(client, [], max_pages=100, max_depth=4)
    assert exc2.value.code == "notion_empty"


# ── 容器块内的子页面（toggle/column 等）────────────────────────────


@pytest.mark.asyncio
async def test_discovery_finds_child_page_inside_toggle():
    pages = {ROOT: _page(ROOT), CHILD: _page(CHILD)}
    children = {
        ROOT: [_container(BLOCK_1, "toggle")],
        BLOCK_1: [_child_block(CHILD)],
        CHILD: [],
    }
    client = FakeNotionClient(pages, children)
    result = await discover_notion_pages(client, [ROOT], max_pages=100, max_depth=4)
    assert [page.page_id for page in result] == sorted([ROOT, CHILD])
    assert client.page_calls.count(CHILD) == 1
    assert BLOCK_1 in client.child_calls


@pytest.mark.asyncio
async def test_discovery_finds_child_page_inside_columns():
    pages = {ROOT: _page(ROOT), CHILD: _page(CHILD)}
    children = {
        ROOT: [_container(BLOCK_1, "column_list")],
        BLOCK_1: [_container(BLOCK_2, "column")],
        BLOCK_2: [_child_block(CHILD)],
        CHILD: [],
    }
    client = FakeNotionClient(pages, children)
    result = await discover_notion_pages(client, [ROOT], max_pages=100, max_depth=4)
    assert [page.page_id for page in result] == sorted([ROOT, CHILD])
    assert BLOCK_2 in client.child_calls


@pytest.mark.asyncio
async def test_discovery_container_depth_cap_fails_not_silently_skipped():
    pages = {ROOT: _page(ROOT), CHILD: _page(CHILD)}
    children = {
        ROOT: [_container(BLOCK_1, "toggle")],
        BLOCK_1: [_container(BLOCK_2, "column")],
        BLOCK_2: [_child_block(CHILD)],
        CHILD: [],
    }
    client = FakeNotionClient(pages, children)
    with pytest.raises(ConnectorFetchError) as exc:
        await discover_notion_pages(
            client,
            [ROOT],
            max_pages=100,
            max_depth=4,
            max_block_depth=1,
        )
    assert exc.value.code == "notion_too_many_blocks"
    # 深度超限在发现子页面之前失败：不得静默跳过或继续抓取。
    assert CHILD not in client.page_calls


@pytest.mark.asyncio
async def test_discovery_nested_child_page_is_fetched_once():
    pages = {ROOT: _page(ROOT), CHILD: _page(CHILD)}
    children = {
        ROOT: [
            _container(BLOCK_1, "toggle"),
            _container(BLOCK_2, "column"),
        ],
        BLOCK_1: [_child_block(CHILD)],
        BLOCK_2: [_child_block(CHILD)],
        CHILD: [],
    }
    client = FakeNotionClient(pages, children)
    result = await discover_notion_pages(client, [ROOT], max_pages=100, max_depth=4)
    assert [page.page_id for page in result] == sorted([ROOT, CHILD])
    assert client.page_calls.count(CHILD) == 1


@pytest.mark.asyncio
async def test_discovery_aggregate_block_cap_across_containers():
    pages = {ROOT: _page(ROOT), CHILD: _page(CHILD)}
    children = {
        ROOT: [_container(BLOCK_1, "toggle"), _child_block(CHILD)],
        BLOCK_1: [],
        CHILD: [],
    }
    client = FakeNotionClient(pages, children)
    with pytest.raises(ConnectorFetchError) as exc:
        await discover_notion_pages(
            client,
            [ROOT],
            max_pages=100,
            max_depth=4,
            max_blocks_per_page=1,
        )
    assert exc.value.code == "notion_too_many_blocks"


@pytest.mark.asyncio
async def test_get_page_text_does_not_expand_child_page_inside_container():
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        paths.append(path)
        if path == f"/v1/blocks/{ROOT}/children":
            return httpx.Response(
                200,
                json=_children_payload(
                    _block(
                        BLOCK_1,
                        "toggle",
                        {"rich_text": [{"plain_text": "Outer"}]},
                        has_children=True,
                    )
                ),
            )
        if path == f"/v1/blocks/{BLOCK_1}/children":
            return httpx.Response(
                200,
                json=_children_payload(
                    _block(
                        BLOCK_2,
                        "paragraph",
                        {"rich_text": [{"plain_text": "Inner"}]},
                    ),
                    _block(
                        CHILD,
                        "child_page",
                        {"title": "Nested child"},
                        has_children=True,
                    ),
                ),
            )
        raise AssertionError(f"unexpected path {path}")

    text = await _client(handler).get_page_text(ROOT)
    assert "Outer" in text and "Inner" in text
    # 子页面正文由独立页面导入，父页展平不得重复展开。
    assert f"/v1/blocks/{CHILD}/children" not in paths


@pytest.mark.asyncio
async def test_list_children_endless_empty_cursors_is_bounded():
    requests = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        requests["count"] += 1
        return httpx.Response(
            200,
            json=_children_payload(has_more=True, next_cursor=f"cursor-{requests['count']}"),
        )

    with pytest.raises(ConnectorFetchError) as exc:
        await _client(handler, max_children_requests=3).list_children(ROOT)
    assert exc.value.code == "notion_error"
    assert requests["count"] == 3
