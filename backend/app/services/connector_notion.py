"""Notion 页面发现与读取（批次二十九）。

设计边界：

- **固定主机**：所有请求只发往 ``https://api.notion.com``（模块常量），构造器
  不提供任何 base URL 参数——用户输入永远不能改变 API 主机（无 SSRF 面）；
- **可注入 transport**：测试注入 ``httpx.MockTransport``，生产使用真实网络；
  单元测试绝不发起真实外网请求；
- **明确超时 + User-Agent + trust_env=False + follow_redirects=False**：不继承
  进程环境的代理配置，也不跟随 302 到其它主机；
- **Token 保密**：integration token 只放进 ``Authorization: Bearer`` 头；错误码/
  日志/异常消息永远不含 token、响应体或页面正文；
- **上限即失败**：页面数、子页面深度、单页面块数、展平文本字节数超过配置上限
  一律抛 ``ConnectorFetchError``，由服务层决定「发现失败不插入/不裁剪」，绝不
  静默截断（截断会让未列出的既有条目被误判为已删除而裁剪）。

本模块只做网络与纯函数校验/展平，不触碰数据库。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from app.services.connector_fetch import ConnectorFetchError

logger = logging.getLogger(__name__)

# 生产固定 API 主机（不可由用户配置；测试通过 transport 注入）。
NOTION_API_BASE = "https://api.notion.com"
NOTION_USER_AGENT = "DocMind-Connector/1.0"

NOTION_PAGE_ID_HEX_LENGTH = 32
NOTION_PAGE_ID_INPUT_MAX_LENGTH = 64
NOTION_MAX_PAGE_IDS = 20
NOTION_MAX_TOKEN_LENGTH = 500
NOTION_PAGE_SIZE = 100
# 单个块 ID 的分页请求次数上限：防御「has_more=true + 每次返回空结果 + 唯一
# 游标」的伪分页，避免无限循环；超过即 notion_error。
NOTION_MAX_CHILDREN_REQUESTS = 1000
# JSON 响应体字节上限（流式读取，超限立即中止）；块分页响应可能较大。
NOTION_MAX_RESPONSE_BYTES = 8_000_000

_HEX_CHARS = frozenset("0123456789abcdef")
_UUID_HYPHEN_POSITIONS = frozenset({8, 13, 18, 23})


class NotionValidationError(ValueError):
    """用户输入的页面 ID / token 校验失败（消息不回显 token）。"""


@dataclass(frozen=True)
class NotionPage:
    """发现阶段单个可导入页面（page_id 为 32 位小写十六进制）。"""

    page_id: str
    title: str
    last_edited_time: str


def normalize_notion_page_id(raw: object) -> str:
    """线性校验页面 ID（无回溯正则），接受带/不带连字符的 UUID。

    - 32 位十六进制：直接小写化；
    - 36 位带连字符 UUID：连字符必须恰在 8/13/18/23 位；
    - 其它长度/字符一律 ``NotionValidationError``；消息不回显原始输入。
    """
    if not isinstance(raw, str):
        raise NotionValidationError("Notion 页面 ID 必须是字符串")
    value = raw.strip()
    if not value:
        raise NotionValidationError("Notion 页面 ID 不能为空")
    if len(value) > NOTION_PAGE_ID_INPUT_MAX_LENGTH:
        raise NotionValidationError("Notion 页面 ID 长度超过上限")
    if len(value) == NOTION_PAGE_ID_HEX_LENGTH:
        chars = value
    elif len(value) == NOTION_PAGE_ID_HEX_LENGTH + 4:
        for position in _UUID_HYPHEN_POSITIONS:
            if value[position] != "-":
                raise NotionValidationError("Notion 页面 ID 格式不合法")
        chars = value[0:8] + value[9:13] + value[14:18] + value[19:23] + value[24:36]
    else:
        raise NotionValidationError("Notion 页面 ID 必须为 32 位十六进制（可含连字符 UUID）")
    normalized = chars.lower()
    if any(char not in _HEX_CHARS for char in normalized):
        raise NotionValidationError("Notion 页面 ID 仅允许十六进制字符")
    return normalized


def normalize_notion_page_ids(raw: object) -> list[str]:
    """校验根页面 ID 列表：1–20 项、逐项线性校验、去重（保持用户顺序）。"""
    if not isinstance(raw, list):
        raise NotionValidationError("Notion 页面 ID 必须是数组")
    if not raw:
        raise NotionValidationError("至少需要一个 Notion 根页面 ID")
    if len(raw) > NOTION_MAX_PAGE_IDS:
        raise NotionValidationError(f"Notion 根页面最多 {NOTION_MAX_PAGE_IDS} 个")
    normalized: list[str] = []
    for item in raw:
        page_id = normalize_notion_page_id(item)
        if page_id not in normalized:
            normalized.append(page_id)
    if not normalized:
        raise NotionValidationError("至少需要一个 Notion 根页面 ID")
    return normalized


def validate_notion_token(token: object) -> str:
    """Token 形状校验（长度 <=500、无控制字符/空白）；消息绝不回显 token。"""
    if not isinstance(token, str):
        raise NotionValidationError("Notion integration token 格式不合法")
    value = token.strip()
    if not value:
        raise NotionValidationError("Notion integration token 不能为空")
    if len(value) > NOTION_MAX_TOKEN_LENGTH:
        raise NotionValidationError(
            f"Notion integration token 不能超过 {NOTION_MAX_TOKEN_LENGTH} 个字符"
        )
    for char in value:
        if ord(char) < 0x20 or char.isspace():
            raise NotionValidationError("Notion integration token 不能包含空白或控制字符")
    return value


def notion_item_url(page_id: str) -> str:
    """item 的展示/唯一键 URL（仅展示；不发起请求）。"""
    return f"https://www.notion.so/{page_id}"


def _status_error(response: httpx.Response) -> ConnectorFetchError:
    """状态码 → 稳定错误码；绝不携带响应体/链接。"""
    if response.status_code == 401:
        return ConnectorFetchError("notion_auth", "Notion 认证失败（integration token 无效）")
    if response.status_code == 429:
        # 只记录有界的 Retry-After 用于服务端日志；本轮不重试，避免限流风暴。
        retry_after = (response.headers.get("retry-after") or "").strip()
        if retry_after:
            logger.warning("[CONNECTOR] Notion 限流，Retry-After=%s 秒", retry_after[:20])
        return ConnectorFetchError("notion_rate_limited", "Notion API 触发限流")
    if response.status_code == 404:
        return ConnectorFetchError("notion_not_found", "Notion 页面不存在或未授权", not_found=True)
    if response.status_code in (400, 403):
        return ConnectorFetchError("notion_error", "Notion 拒绝该请求（权限或参数不足？）")
    return ConnectorFetchError("notion_error", f"Notion 返回 HTTP {response.status_code}")


def _plain_text_of(items: object) -> str:
    if not isinstance(items, list):
        return ""
    parts: list[str] = []
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("plain_text"), str):
            parts.append(item["plain_text"])
    return "".join(parts)


def _page_title(payload: dict) -> str:
    properties = payload.get("properties")
    if not isinstance(properties, dict):
        return ""
    for prop in properties.values():
        if isinstance(prop, dict) and prop.get("type") == "title":
            return _plain_text_of(prop.get("title")).strip()
    return ""


class NotionClient:
    """Notion REST 客户端（固定 api.notion.com；transport 可注入）。"""

    def __init__(
        self,
        *,
        token: str,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 15.0,
        total_timeout_seconds: float = 30.0,
        user_agent: str = NOTION_USER_AGENT,
        api_version: str | None = None,
        max_blocks_per_page: int | None = None,
        max_text_bytes: int | None = None,
        max_block_depth: int | None = None,
        max_children_requests: int = NOTION_MAX_CHILDREN_REQUESTS,
        max_response_bytes: int = NOTION_MAX_RESPONSE_BYTES,
    ) -> None:
        from app.core.config import settings

        self._token = token or ""
        self._transport = transport
        self._timeout = max(1.0, float(timeout_seconds))
        self._total_timeout = max(self._timeout, float(total_timeout_seconds))
        self._user_agent = user_agent
        self._version = (api_version or settings.NOTION_API_VERSION or "").strip() or "2022-06-28"
        self._max_blocks_per_page = max(
            1,
            int(
                settings.CONNECTOR_NOTION_MAX_BLOCKS_PER_PAGE
                if max_blocks_per_page is None
                else max_blocks_per_page
            ),
        )
        self._max_text_bytes = max(
            1,
            int(
                settings.CONNECTOR_NOTION_MAX_TEXT_BYTES
                if max_text_bytes is None
                else max_text_bytes
            ),
        )
        self._max_block_depth = max(
            0,
            int(
                settings.CONNECTOR_NOTION_MAX_BLOCK_DEPTH
                if max_block_depth is None
                else max_block_depth
            ),
        )
        self._max_children_requests = max(1, int(max_children_requests))
        self._max_response_bytes = max(1, int(max_response_bytes))

    @property
    def max_blocks_per_page(self) -> int:
        return self._max_blocks_per_page

    @property
    def max_block_depth(self) -> int:
        return self._max_block_depth

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "User-Agent": self._user_agent,
            "Notion-Version": self._version,
            "Authorization": f"Bearer {self._token}",
        }

    async def _guarded(self, operation):
        try:
            async with asyncio.timeout(self._total_timeout):
                return await operation()
        except TimeoutError as exc:
            raise ConnectorFetchError("notion_error", "Notion 请求总时长超限") from exc
        except ConnectorFetchError:
            raise
        except httpx.TimeoutException as exc:
            raise ConnectorFetchError("notion_error", "Notion 请求超时") from exc
        except httpx.HTTPError as exc:
            raise ConnectorFetchError("notion_error", "Notion 网络连接失败") from exc

    @staticmethod
    def _normalize_id(raw: object) -> str:
        try:
            return normalize_notion_page_id(raw)
        except NotionValidationError as exc:
            raise ConnectorFetchError("notion_error", "Notion 页面 ID 不合法") from exc

    async def _get_json(self, url: str, *, params: dict[str, str] | None = None) -> dict:
        async def _run() -> dict:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout),
                follow_redirects=False,
                transport=self._transport,
                trust_env=False,
            ) as client:
                async with client.stream(
                    "GET", url, params=params, headers=self._headers()
                ) as response:
                    if response.status_code != 200:
                        raise _status_error(response)
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > self._max_response_bytes:
                            raise ConnectorFetchError("notion_error", "Notion 响应超过大小上限")
            try:
                payload = json.loads(bytes(body))
            except ValueError as exc:
                raise ConnectorFetchError("notion_error", "Notion 返回的 JSON 无法解析") from exc
            if not isinstance(payload, dict):
                raise ConnectorFetchError("notion_error", "Notion 返回结构不合法")
            return payload

        return await self._guarded(_run)

    async def get_page(self, page_id: str) -> NotionPage:
        """读取页面元信息；归档/不存在统一 ``notion_not_found``。"""
        normalized = self._normalize_id(page_id)
        url = f"{NOTION_API_BASE}/v1/pages/{quote(normalized, safe='')}"
        payload = await self._get_json(url)
        if payload.get("archived") is True:
            raise ConnectorFetchError(
                "notion_not_found", "Notion 页面不存在或已归档", not_found=True
            )
        last_edited_time = payload.get("last_edited_time")
        if not isinstance(last_edited_time, str) or not last_edited_time.strip():
            raise ConnectorFetchError("notion_error", "Notion 页面缺少 last_edited_time")
        return NotionPage(
            page_id=self._normalize_id(payload.get("id", normalized)),
            title=_page_title(payload),
            last_edited_time=last_edited_time.strip(),
        )

    async def list_children(self, block_id: str) -> list[dict]:
        """全量分页读取块的直接子块；块数超过上限即整页失败。"""
        normalized = self._normalize_id(block_id)
        blocks: list[dict] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        requests = 0
        while True:
            requests += 1
            if requests > self._max_children_requests:
                # 伪分页防御：has_more=true + 空结果 + 每轮新游标时块数不增长，
                # 仅靠块数上限无法终止；请求次数必须有界。
                raise ConnectorFetchError(
                    "notion_error",
                    f"Notion 块分页请求超过上限 {self._max_children_requests}",
                )
            params: dict[str, str] = {"page_size": str(NOTION_PAGE_SIZE)}
            if cursor:
                params["start_cursor"] = cursor
            url = f"{NOTION_API_BASE}/v1/blocks/{quote(normalized, safe='')}/children"
            payload = await self._get_json(url, params=params)
            results = payload.get("results")
            if not isinstance(results, list):
                raise ConnectorFetchError("notion_error", "Notion 块列表缺少 results")
            for block in results:
                if not isinstance(block, dict):
                    continue
                blocks.append(block)
                if len(blocks) > self._max_blocks_per_page:
                    raise ConnectorFetchError(
                        "notion_too_many_blocks",
                        f"单页面块数超过上限 {self._max_blocks_per_page}",
                    )
            if payload.get("has_more") is not True:
                break
            next_cursor = payload.get("next_cursor")
            if not isinstance(next_cursor, str) or not next_cursor:
                raise ConnectorFetchError("notion_error", "Notion 分页游标缺失")
            if next_cursor in seen_cursors:
                # 防御异常响应导致同一游标死循环。
                raise ConnectorFetchError("notion_error", "Notion 分页游标重复")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return blocks

    async def get_page_text(self, page_id: str) -> str:
        """递归展平页面块为有界纯文本（子页面正文交给发现阶段，不在此展开）。"""
        normalized = self._normalize_id(page_id)
        lines: list[str] = []
        state = {"blocks": 0, "bytes": 0}
        await self._expand_blocks(normalized, depth=0, lines=lines, state=state)
        text = "\n".join(line for line in lines if line.strip()).strip()
        if not text:
            raise ConnectorFetchError("notion_empty", "Notion 页面没有可导入的文本")
        return text

    async def _expand_blocks(
        self,
        block_id: str,
        *,
        depth: int,
        lines: list[str],
        state: dict[str, int],
    ) -> None:
        blocks = await self.list_children(block_id)
        for block in blocks:
            state["blocks"] += 1
            if state["blocks"] > self._max_blocks_per_page:
                raise ConnectorFetchError(
                    "notion_too_many_blocks",
                    f"单页面块数超过上限 {self._max_blocks_per_page}",
                )
            line = _block_text(block)
            if line:
                self._append_text(line, lines, state)
            block_type = block.get("type")
            if block_type in {"child_page", "child_database"}:
                # 子页面正文由发现阶段作为独立文档导入。
                continue
            if block.get("has_children") is not True:
                continue
            if depth >= self._max_block_depth:
                raise ConnectorFetchError(
                    "notion_too_many_blocks",
                    f"块嵌套深度超过上限 {self._max_block_depth}",
                )
            child_id = block.get("id")
            if not isinstance(child_id, str) or not child_id:
                raise ConnectorFetchError("notion_error", "Notion 块缺少 ID")
            await self._expand_blocks(child_id, depth=depth + 1, lines=lines, state=state)

    def _append_text(self, line: str, lines: list[str], state: dict[str, int]) -> None:
        state["bytes"] += len(line.encode("utf-8")) + 1
        if state["bytes"] > self._max_text_bytes:
            raise ConnectorFetchError(
                "notion_text_too_large",
                f"页面文本超过大小上限 {self._max_text_bytes} 字节",
            )
        lines.append(line)


def _rich_text(data: object) -> str:
    if not isinstance(data, dict):
        return ""
    return _plain_text_of(data.get("rich_text")).strip()


def _block_text(block: dict) -> str:
    """单个块转一行文本；二进制/子页面/容器块返回空串（容器由子块展开）。"""
    block_type = block.get("type")
    data = block.get(block_type) if isinstance(block_type, str) else None
    if not isinstance(data, dict):
        return ""
    if block_type == "divider":
        return "---"
    if block_type == "table_row":
        cells = data.get("cells")
        if not isinstance(cells, list):
            return ""
        rendered = [_plain_text_of(cell).strip() for cell in cells]
        return " | ".join(rendered).strip()
    if block_type in {"bookmark", "link_preview", "embed", "image", "video", "file", "pdf"}:
        caption = _plain_text_of(data.get("caption")).strip()
        url = data.get("url")
        if caption:
            return caption
        return url.strip() if isinstance(url, str) else ""
    if block_type == "equation":
        expression = data.get("expression")
        return expression.strip() if isinstance(expression, str) else ""
    text = _rich_text(data)
    if not text:
        return ""
    if block_type == "heading_1":
        return f"# {text}"
    if block_type == "heading_2":
        return f"## {text}"
    if block_type == "heading_3":
        return f"### {text}"
    if block_type == "bulleted_list_item":
        return f"- {text}"
    if block_type == "numbered_list_item":
        return f"1. {text}"
    if block_type == "to_do":
        checked = data.get("checked") is True
        return f"[{'x' if checked else ' '}] {text}"
    if block_type == "quote":
        return f"> {text}"
    return text


def _child_page_id(block: dict) -> str | None:
    if block.get("type") != "child_page":
        return None
    block_id = block.get("id")
    if not isinstance(block_id, str) or not block_id:
        raise ConnectorFetchError("notion_error", "Notion 子页面块缺少 ID")
    try:
        return normalize_notion_page_id(block_id)
    except NotionValidationError as exc:
        raise ConnectorFetchError("notion_error", "Notion 子页面 ID 不合法") from exc


async def collect_child_page_ids(
    client: NotionClient,
    page_id: str,
    *,
    max_block_depth: int,
    max_blocks_per_page: int,
) -> list[str]:
    """穿透容器块收集页面内的全部 ``child_page``（含 toggle/column 等内部）。

    Notion 的 ``/blocks/{id}/children`` 只返回直接子块，子页面可能藏在
    toggle/column_list/column/synced_block/template/callout 等容器里；这里对
    ``has_children=true`` 的非页面块递归下钻（块深度上限
    ``max_block_depth``），把任意深度的 child_page 记为发现结果。

    - 单页面累计块数受 ``max_blocks_per_page`` 约束；
    - 块嵌套深度超过上限 → ``notion_too_many_blocks``（绝不静默跳过子树）；
    - 同一页面内的 child_page 去重，保持首次出现顺序。
    """
    found: list[str] = []
    seen_pages: set[str] = set()
    visited_blocks: set[str] = set()
    total_blocks = 0

    async def walk(block_id: str, depth: int) -> None:
        nonlocal total_blocks
        blocks = await client.list_children(block_id)
        for block in blocks:
            if not isinstance(block, dict):
                continue
            total_blocks += 1
            if total_blocks > max_blocks_per_page:
                raise ConnectorFetchError(
                    "notion_too_many_blocks",
                    f"单页面块数超过上限 {max_blocks_per_page}",
                )
            block_type = block.get("type")
            if block_type == "child_page":
                child_id = _child_page_id(block)
                if child_id is not None and child_id not in seen_pages:
                    seen_pages.add(child_id)
                    found.append(child_id)
                continue
            if block_type == "child_database":
                continue
            if block.get("has_children") is not True:
                continue
            if depth >= max_block_depth:
                raise ConnectorFetchError(
                    "notion_too_many_blocks",
                    f"块嵌套深度超过上限 {max_block_depth}",
                )
            child_block_id = block.get("id")
            if not isinstance(child_block_id, str) or not child_block_id:
                raise ConnectorFetchError("notion_error", "Notion 块缺少 ID")
            if child_block_id in visited_blocks:
                continue
            visited_blocks.add(child_block_id)
            await walk(child_block_id, depth + 1)

    await walk(page_id, 0)
    return found


async def discover_notion_pages(
    client: NotionClient,
    root_page_ids: list[str],
    *,
    max_pages: int | None = None,
    max_depth: int | None = None,
    max_block_depth: int | None = None,
    max_blocks_per_page: int | None = None,
) -> list[NotionPage]:
    """从根页面 BFS 子页面，返回按 page_id 稳定排序的页面列表。

    子页面不仅来自页面的直接子块，也来自容器块（toggle/column 等）内部；
    容器穿透受 ``CONNECTOR_NOTION_MAX_BLOCK_DEPTH`` 限制。任一上限（页面总数/
    子页面深度/容器块深度/单页块数）被突破、根页面缺失/归档、或结果为空都抛
    ``ConnectorFetchError``；调用方据此判定整次发现失败，绝不裁剪既有条目。
    """
    from app.core.config import settings

    if not root_page_ids:
        # 防御性空集合：服务层创建时已拒绝空根页面，这里仍按「空」失败处理。
        raise ConnectorFetchError("notion_empty", "Notion 未发现任何页面")
    roots = normalize_notion_page_ids(root_page_ids)
    page_cap = max(1, int(settings.CONNECTOR_NOTION_MAX_PAGES if max_pages is None else max_pages))
    depth_cap = max(0, int(settings.CONNECTOR_NOTION_MAX_DEPTH if max_depth is None else max_depth))
    block_depth_cap = max(
        0,
        int(
            settings.CONNECTOR_NOTION_MAX_BLOCK_DEPTH
            if max_block_depth is None
            else max_block_depth
        ),
    )
    if max_blocks_per_page is None:
        max_blocks_per_page = int(
            getattr(
                client,
                "max_blocks_per_page",
                settings.CONNECTOR_NOTION_MAX_BLOCKS_PER_PAGE,
            )
        )
    block_cap = max(1, int(max_blocks_per_page))

    pages: list[NotionPage] = []
    visited: set[str] = set()
    queued: set[str] = set(roots)
    queue: deque[tuple[str, int]] = deque((page_id, 0) for page_id in roots)
    while queue:
        page_id, depth = queue.popleft()
        if page_id in visited:
            continue
        page = await client.get_page(page_id)
        visited.add(page_id)
        if len(visited) > page_cap:
            raise ConnectorFetchError(
                "notion_too_many_pages",
                f"Notion 页面总数超过上限 {page_cap}",
            )
        pages.append(page)
        discovered = await collect_child_page_ids(
            client,
            page_id,
            max_block_depth=block_depth_cap,
            max_blocks_per_page=block_cap,
        )
        children = [
            child_id
            for child_id in discovered
            if child_id not in visited and child_id not in queued
        ]
        if depth >= depth_cap:
            if children:
                # 深度上限不是「静默丢弃更深子树」：存在更深子页面即整次失败。
                raise ConnectorFetchError(
                    "notion_too_many_pages",
                    f"Notion 子页面深度超过上限 {depth_cap}",
                )
            continue
        for child_id in children:
            queued.add(child_id)
            queue.append((child_id, depth + 1))
    if not pages:
        raise ConnectorFetchError("notion_empty", "Notion 未发现任何页面")
    pages.sort(key=lambda item: item.page_id)
    return pages


def build_default_notion_client(*, token: str) -> NotionClient:
    """按当前配置构造生产客户端（调用时读取配置，便于测试 monkeypatch）。"""
    from app.core.config import settings

    return NotionClient(
        token=token,
        timeout_seconds=float(settings.CONNECTOR_TIMEOUT_SECONDS),
        total_timeout_seconds=float(settings.CONNECTOR_TOTAL_TIMEOUT_SECONDS),
        api_version=settings.NOTION_API_VERSION,
        max_blocks_per_page=int(settings.CONNECTOR_NOTION_MAX_BLOCKS_PER_PAGE),
        max_text_bytes=int(settings.CONNECTOR_NOTION_MAX_TEXT_BYTES),
        max_block_depth=int(settings.CONNECTOR_NOTION_MAX_BLOCK_DEPTH),
    )


__all__ = [
    "NOTION_API_BASE",
    "NotionClient",
    "NotionPage",
    "NotionValidationError",
    "build_default_notion_client",
    "collect_child_page_ids",
    "discover_notion_pages",
    "normalize_notion_page_id",
    "normalize_notion_page_ids",
    "notion_item_url",
    "validate_notion_token",
]
