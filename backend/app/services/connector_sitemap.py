"""Sitemap 发现与解析（批次二十三）。

职责：给定一个 sitemap 入口 URL，抓取并展开 ``urlset`` / ``sitemapindex``，
返回归一化、去重、保持 sitemap 顺序的页面 URL 列表。本模块**不触碰数据库**，
发现失败一律抛 ``ConnectorFetchError``（稳定错误码 + 有界文案），由服务层决定
「失败不裁剪、成功才对账」。

安全边界：

- 原始响应由抓取层限制字节数（``CONNECTOR_SITEMAP_MAX_BYTES``）并做 SSRF/
  重定向/超时校验；本模块不做网络直接调用；
- 解析前显式拒绝包含 ``<!DOCTYPE`` / ``<!ENTITY`` 的响应（sitemap 不需要 DTD，
  这些构造只可能是 XXE/实体膨胀载体）；随后使用 ``defusedxml.ElementTree``
  再解析一次（与 ``review_redline_service`` 的既有安全 XML 先例一致）；
- 命名空间不敏感：剥离 ``{namespace}`` 只比较本地名；
- 只收 http/https；单条 loc 语法非法/超长时忽略并计数，不因一条坏 URL
  拖垮整站；全部无效或空 urlset → ``sitemap_empty``；
- 文件数与页面数上限在**发现阶段**失败（``sitemap_too_many_files`` /
  ``sitemap_too_many_pages``），绝不静默截断——截断会导致条目被误裁剪。
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass
from xml.etree.ElementTree import ParseError

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring

from app.services.connector_fetch import (
    SITEMAP_CONTENT_TYPES,
    ConnectorFetchError,
    RawFetcher,
    parse_connector_url,
)

# 入口文件为第 1 层；最多再展开一层（子文件为第 2 层）。第 2 层若仍是
# sitemapindex 则失败——Google 明确不支持嵌套 index，继续递归只会放大开销。
MAX_SITEMAP_DEPTH = 2

# 解析前的字节级拒绝：XML 语法中 DOCTYPE/ENTITY 不允许 `< !` 之间有空白，
# 这里放宽为容忍空白与大小写（安全侧超集，合法 sitemap 永不包含它们）。
_UNSAFE_XML = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)", re.IGNORECASE)

_URLSET = "urlset"
_SITEMAPINDEX = "sitemapindex"


@dataclass(frozen=True)
class SitemapDiscovery:
    """一次完全成功的 sitemap 发现结果（失败时不会返回本对象）。"""

    urls: list[str]
    sitemap_files: list[str]
    ignored_invalid: int = 0


@dataclass(frozen=True)
class SitemapDocument:
    """单个 sitemap 文件的结构化内容。"""

    kind: str  # urlset | sitemapindex
    locs: tuple[str, ...]


def _local_name(tag: object) -> str:
    """剥离 XML 命名空间后的本地名；非字符串标签（注释等）视为空。"""
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def parse_sitemap_bytes(raw: bytes) -> SitemapDocument:
    """解析单个 sitemap 响应体；任何结构/安全异常都转为有界错误。"""
    if _UNSAFE_XML.search(raw):
        raise ConnectorFetchError(
            "sitemap_doctype", "sitemap 包含 DOCTYPE/ENTITY，拒绝解析"
        )
    try:
        root = fromstring(raw)
    except (DefusedXmlException, ParseError, ValueError) as exc:
        raise ConnectorFetchError("sitemap_parse", "sitemap XML 解析失败") from exc

    kind = _local_name(root.tag)
    if kind not in (_URLSET, _SITEMAPINDEX):
        raise ConnectorFetchError(
            "sitemap_invalid_root", "sitemap 根元素必须是 urlset 或 sitemapindex"
        )

    child_name = "url" if kind == _URLSET else "sitemap"
    locs: list[str] = []
    for child in list(root):
        if _local_name(child.tag) != child_name:
            continue
        for sub in list(child):
            if _local_name(sub.tag) == "loc":
                text = (sub.text or "").strip()
                if text:
                    locs.append(text)
                break
    return SitemapDocument(kind=kind, locs=tuple(locs))


def _normalize_loc(
    loc: str,
    *,
    allow_localhost: bool,
    max_url_length: int,
) -> str | None:
    """归一化单条 loc；非法/超长的返回 None（调用方计数并忽略）。"""
    if not isinstance(loc, str) or not loc.strip():
        return None
    value = loc.strip()
    if len(value) > max_url_length:
        return None
    try:
        parsed = parse_connector_url(value, allow_localhost=allow_localhost)
    except ConnectorFetchError:
        return None
    if len(parsed.normalized) > max_url_length:
        return None
    return parsed.normalized


async def discover_sitemap(
    entry_url: str,
    *,
    fetcher: RawFetcher,
    max_pages: int | None = None,
    max_files: int | None = None,
    max_url_length: int | None = None,
    allow_localhost: bool | None = None,
) -> SitemapDiscovery:
    """抓取并展开 sitemap；只有完整成功才返回，任何失败都抛错。

    参数默认值在调用时读取配置（便于测试 monkeypatch 与显式注入）。
    """
    from app.core.config import settings

    page_limit = max(
        1,
        int(settings.CONNECTOR_SITEMAP_MAX_PAGES if max_pages is None else max_pages),
    )
    file_limit = max(
        1,
        int(settings.CONNECTOR_SITEMAP_MAX_FILES if max_files is None else max_files),
    )
    url_limit = max(
        1,
        int(settings.CONNECTOR_MAX_URL_LENGTH if max_url_length is None else max_url_length),
    )
    dev = bool(settings.CONNECTOR_ALLOW_LOCALHOST if allow_localhost is None else allow_localhost)

    entry = _normalize_loc(entry_url, allow_localhost=dev, max_url_length=url_limit)
    if entry is None:
        raise ConnectorFetchError("sitemap_invalid_url", "sitemap 入口 URL 不合法")

    sitemap_files: list[str] = []
    seen_files: set[str] = set()
    urls: list[str] = []
    seen_urls: set[str] = set()
    ignored_invalid = 0
    queue: deque[tuple[str, int]] = deque([(entry, 1)])

    while queue:
        current, depth = queue.popleft()
        if current in seen_files:
            continue
        if len(sitemap_files) >= file_limit:
            raise ConnectorFetchError(
                "sitemap_too_many_files", f"sitemap 文件数超过上限 {file_limit}"
            )
        seen_files.add(current)
        raw = await fetcher.fetch_raw(current, allowed_content_types=SITEMAP_CONTENT_TYPES)
        sitemap_files.append(current)

        document = parse_sitemap_bytes(raw.body)
        if document.kind == _URLSET:
            for loc in document.locs:
                normalized = _normalize_loc(
                    loc, allow_localhost=dev, max_url_length=url_limit
                )
                if normalized is None:
                    ignored_invalid += 1
                    continue
                if normalized in seen_urls:
                    continue
                seen_urls.add(normalized)
                urls.append(normalized)
                if len(urls) > page_limit:
                    raise ConnectorFetchError(
                        "sitemap_too_many_pages", f"sitemap 页面数超过上限 {page_limit}"
                    )
            continue

        # sitemapindex
        if depth >= MAX_SITEMAP_DEPTH:
            raise ConnectorFetchError(
                "sitemap_depth", f"sitemap index 嵌套超过 {MAX_SITEMAP_DEPTH} 层"
            )
        for loc in document.locs:
            normalized = _normalize_loc(
                loc, allow_localhost=dev, max_url_length=url_limit
            )
            if normalized is None:
                ignored_invalid += 1
                continue
            queue.append((normalized, depth + 1))

    if not urls:
        raise ConnectorFetchError("sitemap_empty", "sitemap 未发现有效页面")
    return SitemapDiscovery(
        urls=urls,
        sitemap_files=sitemap_files,
        ignored_invalid=ignored_invalid,
    )


__all__ = [
    "MAX_SITEMAP_DEPTH",
    "SitemapDiscovery",
    "SitemapDocument",
    "discover_sitemap",
    "parse_sitemap_bytes",
]
