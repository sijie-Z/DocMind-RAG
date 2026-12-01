"""GitHub 仓库文档发现与读取（批次二十八）。

设计边界：

- **固定主机**：所有请求只发往 ``https://api.github.com``（模块常量），构造器
  不提供任何 base URL 参数——用户输入永远不能改变 API 主机（无 SSRF 面）；
- **可注入 transport**：测试注入 ``httpx.MockTransport``，生产使用真实网络；
  单元测试绝不发起真实外网请求；
- **明确超时 + User-Agent + trust_env=False**：不继承进程环境的代理配置；
- **Token 保密**：PAT 只放进 ``Authorization`` 头；错误码/日志/异常消息永远
  不含 token、响应体或仓库内容；
- **失败即整次发现失败**：文件数超过上限（含未认证收紧上限）、GitHub tree
  响应被截断、空结果（``github_empty``）都抛 ``ConnectorFetchError``，由服务层
  决定「发现失败不插入/不裁剪」，绝不静默截断。

本模块只做网络与纯函数校验，不触碰数据库。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from app.services.connector_fetch import ConnectorFetchError

logger = logging.getLogger(__name__)

# 生产固定 API 主机（不可由用户配置；测试通过 transport 注入）。
GITHUB_API_BASE = "https://api.github.com"
GITHUB_API_VERSION = "2022-11-28"
GITHUB_USER_AGENT = "DocMind-Connector/1.0"

GITHUB_DOC_EXTENSIONS = (".md", ".mdx", ".markdown", ".txt", ".rst")
GITHUB_REPO_MAX_LENGTH = 200
GITHUB_OWNER_MAX_LENGTH = 39
GITHUB_REPO_NAME_MAX_LENGTH = 100
GITHUB_BRANCH_MAX_LENGTH = 100
GITHUB_MAX_PATH_PREFIXES = 50
GITHUB_MAX_PATH_PREFIX_LENGTH = 200
GITHUB_MAX_TOKEN_LENGTH = 500
# Tree JSON 响应上限（递归列举大仓库时可能很大；200 万字节足够覆盖上万条目，
# 同时避免恶意/异常响应无限读入内存）。
GITHUB_MAX_TREE_BYTES = 2_000_000
GITHUB_MAX_PATH_LENGTH = 1024

_REPO_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.")
_BRANCH_FORBIDDEN = frozenset(' ~^:?*[\\"')
_RATE_LIMIT_403_STATUS = 403


class GithubValidationError(ValueError):
    """用户输入的 repo/branch/paths/token 校验失败（消息不回显 token）。"""


@dataclass(frozen=True)
class GithubDocFile:
    """发现阶段单个可导入文档（path 为仓库内相对路径）。"""

    path: str
    blob_sha: str


def normalize_github_repo(repo: str | None) -> str:
    """线性校验并归一化 ``owner/name``；不回溯、不依赖正则。

    规则（GitHub 兼容子集，安全侧更严）：恰好一个 ``/``；owner 1–39、
    name 1–100、整体 ≤200；仅 ASCII 字母/数字/``-``/``_``/``.``；两段均不得为
    ``.``/``..``，不得以 ``-`` 开头。任何失败抛 ``GithubValidationError``。
    """
    if not isinstance(repo, str):
        raise GithubValidationError("GitHub 仓库格式必须为 owner/name")
    value = repo.strip()
    if not value:
        raise GithubValidationError("GitHub 仓库不能为空")
    if len(value) > GITHUB_REPO_MAX_LENGTH:
        raise GithubValidationError("GitHub 仓库长度超过上限")
    parts = value.split("/")
    if len(parts) != 2:
        raise GithubValidationError("GitHub 仓库格式必须为 owner/name")
    owner, name = parts
    if not owner or not name:
        raise GithubValidationError("GitHub 仓库格式必须为 owner/name")
    if len(owner) > GITHUB_OWNER_MAX_LENGTH or len(name) > GITHUB_REPO_NAME_MAX_LENGTH:
        raise GithubValidationError("GitHub 仓库 owner/name 长度超过上限")
    for segment in (owner, name):
        if segment in {".", ".."}:
            raise GithubValidationError("GitHub 仓库不能包含路径穿越片段")
        for char in segment:
            if char not in _REPO_CHARS:
                raise GithubValidationError("GitHub 仓库仅允许字母、数字、- _ .")
    # GitHub 用户名不允许以 - 开头；仓库名允许（如 .github 仓库）。
    if owner.startswith("-"):
        raise GithubValidationError("GitHub 仓库 owner 不能以 - 开头")
    return value


def normalize_github_branch(branch: str | None) -> str:
    """校验分支/ref；``None``/空串按默认 ``main``（服务层补默认）。

    拒绝控制字符、空格与 Git ref 非法字符（``~^:?*[\\``）以及 ``..``、``@{``、
    前后 ``/``、``.lock`` 结尾；长度 ≤100。返回 strip 后的原值。
    """
    if branch is None:
        return "main"
    if not isinstance(branch, str):
        raise GithubValidationError("GitHub 分支不合法")
    value = branch.strip()
    if not value:
        return "main"
    if len(value) > GITHUB_BRANCH_MAX_LENGTH:
        raise GithubValidationError("GitHub 分支长度超过上限")
    if value.startswith(("/", "-")) or value.endswith(("/", ".lock")):
        raise GithubValidationError("GitHub 分支不合法")
    if ".." in value or "@{" in value:
        raise GithubValidationError("GitHub 分支不合法")
    for char in value:
        if ord(char) < 0x20 or char in _BRANCH_FORBIDDEN:
            raise GithubValidationError("GitHub 分支包含非法字符")
    return value


def _normalize_prefix(raw: str) -> str | None:
    """单个路径前缀归一化：拒绝绝对路径/穿越；空片段丢弃。"""
    value = raw.strip()
    while value.startswith("./"):
        value = value[2:]
    if value.startswith(("/", "\\")):
        raise GithubValidationError("GitHub 路径前缀不能是绝对路径")
    if "\\" in value:
        raise GithubValidationError("GitHub 路径前缀不能包含反斜杠")
    segments: list[str] = []
    for segment in value.split("/"):
        if segment in {"", "."}:
            continue
        if segment == "..":
            raise GithubValidationError("GitHub 路径前缀不能包含 .. 片段")
        segments.append(segment)
    if not segments:
        return None
    return "/".join(segments)


def normalize_github_paths(paths: list[str] | None) -> list[str] | None:
    """校验路径前缀列表：≤50 项、每项 ≤200 字符、无绝对路径/``..``。

    返回去重后的前缀（保持用户顺序）；``None`` 表示未配置（全仓库）；空列表
    同样视为全仓库（调用方按 ``None`` 处理）。
    """
    if paths is None:
        return None
    if not isinstance(paths, list):
        raise GithubValidationError("GitHub 路径前缀必须是数组")
    if len(paths) > GITHUB_MAX_PATH_PREFIXES:
        raise GithubValidationError(f"GitHub 路径前缀最多 {GITHUB_MAX_PATH_PREFIXES} 项")
    normalized: list[str] = []
    for raw in paths:
        if not isinstance(raw, str):
            raise GithubValidationError("GitHub 路径前缀必须是字符串")
        if len(raw.strip()) > GITHUB_MAX_PATH_PREFIX_LENGTH:
            raise GithubValidationError(
                f"单个 GitHub 路径前缀不能超过 {GITHUB_MAX_PATH_PREFIX_LENGTH} 个字符"
            )
        prefix = _normalize_prefix(raw)
        if prefix is None:
            continue
        if prefix not in normalized:
            normalized.append(prefix)
    return normalized


def validate_github_token(token: str) -> str:
    """Token 形状校验（长度 ≤500、无控制字符/空白）；消息绝不回显 token。"""
    if not isinstance(token, str):
        raise GithubValidationError("GitHub 令牌格式不合法")
    value = token.strip()
    if not value:
        raise GithubValidationError("GitHub 令牌不能为空")
    if len(value) > GITHUB_MAX_TOKEN_LENGTH:
        raise GithubValidationError(f"GitHub 令牌不能超过 {GITHUB_MAX_TOKEN_LENGTH} 个字符")
    for char in value:
        if ord(char) < 0x20 or char.isspace():
            raise GithubValidationError("GitHub 令牌不能包含空白或控制字符")
    return value


def is_safe_tree_path(path: object) -> bool:
    """GitHub tree 返回路径的安全检查（绝对路径/``..``/控制字符一律不可导入）。"""
    if not isinstance(path, str) or not path:
        return False
    if len(path) > GITHUB_MAX_PATH_LENGTH:
        return False
    if path.startswith(("/", "\\")) or "\\" in path:
        return False
    for char in path:
        if ord(char) < 0x20:
            return False
    segments = path.split("/")
    return not any(segment in {"", ".", ".."} for segment in segments)


def is_github_doc_path(path: str) -> bool:
    lowered = path.lower()
    return any(lowered.endswith(ext) and len(lowered) > len(ext) for ext in GITHUB_DOC_EXTENSIONS)


def matches_path_prefixes(path: str, prefixes: list[str] | None) -> bool:
    if not prefixes:
        return True
    return any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes)


def _split_repo_for_request(repo: str) -> tuple[str, str]:
    try:
        value = normalize_github_repo(repo)
    except GithubValidationError as exc:
        raise ConnectorFetchError("github_error", "仓库名不合法") from exc
    owner, name = value.split("/", 1)
    return owner, name


def _rate_limited(response: httpx.Response) -> bool:
    if response.status_code == 429:
        return True
    if response.status_code != _RATE_LIMIT_403_STATUS:
        return False
    remaining = (response.headers.get("x-ratelimit-remaining") or "").strip()
    return remaining == "0" or "retry-after" in response.headers


def _status_error(response: httpx.Response) -> ConnectorFetchError:
    """状态码 → 稳定错误码；绝不携带响应体/链接。"""
    if response.status_code == 401:
        return ConnectorFetchError("github_auth", "GitHub 认证失败")
    if _rate_limited(response):
        # Retry-After 只用于服务端日志（调用方此处不重试），不入错误文案。
        retry_after = (response.headers.get("retry-after") or "").strip()
        if retry_after:
            logger.warning("[CONNECTOR] GitHub 限流，Retry-After=%s 秒", retry_after[:20])
        return ConnectorFetchError("github_rate_limited", "GitHub API 触发限流")
    if response.status_code == 403:
        return ConnectorFetchError("github_auth", "GitHub 拒绝访问（令牌权限不足？）")
    if response.status_code == 404:
        return ConnectorFetchError(
            "github_not_found", "GitHub 仓库/分支/文件不存在", not_found=True
        )
    if response.status_code == 422:
        return ConnectorFetchError("github_error", "GitHub 无法处理该请求")
    return ConnectorFetchError("github_error", f"GitHub 返回 HTTP {response.status_code}")


class GithubClient:
    """GitHub REST 客户端（固定 api.github.com；transport 可注入）。"""

    def __init__(
        self,
        *,
        token: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 15.0,
        total_timeout_seconds: float = 30.0,
        user_agent: str = GITHUB_USER_AGENT,
        max_files: int | None = None,
        max_file_bytes: int | None = None,
        unauth_max_files: int | None = None,
    ) -> None:
        from app.core.config import settings

        self._token = token or None
        self._transport = transport
        self._timeout = max(1.0, float(timeout_seconds))
        self._total_timeout = max(self._timeout, float(total_timeout_seconds))
        self._user_agent = user_agent
        self._max_files = max(
            1,
            int(settings.CONNECTOR_GITHUB_MAX_FILES if max_files is None else max_files),
        )
        self._max_file_bytes = max(
            1,
            int(
                settings.CONNECTOR_GITHUB_MAX_FILE_BYTES
                if max_file_bytes is None
                else max_file_bytes
            ),
        )
        self._unauth_max_files = max(
            1,
            int(
                settings.CONNECTOR_GITHUB_MAX_FILES_UNAUTH
                if unauth_max_files is None
                else unauth_max_files
            ),
        )

    @property
    def authenticated(self) -> bool:
        return self._token is not None

    def _headers(self, accept: str) -> dict[str, str]:
        headers = {
            "Accept": accept,
            "User-Agent": self._user_agent,
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    async def _guarded(self, operation):
        try:
            async with asyncio.timeout(self._total_timeout):
                return await operation()
        except TimeoutError as exc:
            raise ConnectorFetchError("github_timeout", "GitHub 请求总时长超限") from exc
        except ConnectorFetchError:
            raise
        except httpx.TimeoutException as exc:
            raise ConnectorFetchError("github_timeout", "GitHub 请求超时") from exc
        except httpx.HTTPError as exc:
            raise ConnectorFetchError("github_network_error", "GitHub 网络连接失败") from exc

    async def _get_json(self, url: str, *, params: dict[str, str] | None = None) -> dict:
        async def _run() -> dict:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout),
                follow_redirects=False,
                transport=self._transport,
                trust_env=False,
            ) as client:
                async with client.stream(
                    "GET",
                    url,
                    params=params,
                    headers=self._headers("application/vnd.github+json"),
                ) as response:
                    if response.status_code != 200:
                        raise _status_error(response)
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > GITHUB_MAX_TREE_BYTES:
                            raise ConnectorFetchError(
                                "github_too_many_files",
                                "GitHub tree 响应超过大小上限",
                            )
            try:
                import json

                payload = json.loads(bytes(body))
            except ValueError as exc:
                raise ConnectorFetchError("github_error", "GitHub 返回的 JSON 无法解析") from exc
            if not isinstance(payload, dict):
                raise ConnectorFetchError("github_error", "GitHub 返回结构不合法")
            return payload

        return await self._guarded(_run)

    async def list_docs(
        self,
        repo: str,
        branch: str,
        paths: list[str] | None = None,
    ) -> list[GithubDocFile]:
        """递归列举仓库中可导入的 Markdown/文本文件（按 path 稳定排序）。

        任何失败（认证/限流/网络/空结果/超上限/响应截断）都抛
        ``ConnectorFetchError``；绝不返回被截断的部分列表。
        """
        owner, name = _split_repo_for_request(repo)
        try:
            ref = normalize_github_branch(branch)
            prefixes = normalize_github_paths(paths)
        except GithubValidationError as exc:
            raise ConnectorFetchError("github_error", "分支或路径前缀不合法") from exc

        cap = self._max_files if self._token else min(self._max_files, self._unauth_max_files)
        url = (
            f"{GITHUB_API_BASE}/repos/{quote(owner, safe='')}/{quote(name, safe='')}"
            f"/git/trees/{quote(ref, safe='')}"
        )
        payload = await self._get_json(url, params={"recursive": "1"})
        tree = payload.get("tree")
        if not isinstance(tree, list):
            raise ConnectorFetchError("github_error", "GitHub tree 响应缺少文件列表")
        if payload.get("truncated") is True:
            # 截断列表不能用于对账：未列出的条目会被误判为已删除。
            raise ConnectorFetchError(
                "github_too_many_files",
                f"GitHub tree 列表被截断（上限 {cap} 个文档）",
            )

        files: list[GithubDocFile] = []
        seen: set[str] = set()
        for entry in tree:
            if not isinstance(entry, dict) or entry.get("type") != "blob":
                continue
            if str(entry.get("mode") or "") == "120000":
                # git symlink：内容是链接目标路径而非文档正文，绝不能导入。
                continue
            path = entry.get("path")
            sha = entry.get("sha")
            if not is_safe_tree_path(path) or not isinstance(sha, str) or not sha:
                continue
            assert isinstance(path, str)
            if not is_github_doc_path(path):
                continue
            if not matches_path_prefixes(path, prefixes):
                continue
            if path in seen:
                continue
            seen.add(path)
            files.append(GithubDocFile(path=path, blob_sha=sha[:255]))

        files.sort(key=lambda item: item.path)
        if len(files) > cap:
            raise ConnectorFetchError(
                "github_too_many_files",
                f"GitHub 文档文件数超过上限 {cap}",
            )
        if not files:
            raise ConnectorFetchError("github_empty", "仓库中未发现可导入的文档文件")
        return files

    async def get_file(self, repo: str, branch: str, path: str) -> str:
        """读取单个文件文本；超字节上限/非文本/空内容均有界失败。"""
        owner, name = _split_repo_for_request(repo)
        try:
            ref = normalize_github_branch(branch)
        except GithubValidationError as exc:
            raise ConnectorFetchError("github_error", "分支不合法") from exc
        if not is_safe_tree_path(path) or not is_github_doc_path(path):
            raise ConnectorFetchError("github_error", "文件路径不合法")

        url = (
            f"{GITHUB_API_BASE}/repos/{quote(owner, safe='')}/{quote(name, safe='')}"
            f"/contents/{quote(path, safe='/')}"
        )

        async def _run() -> str:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout),
                follow_redirects=False,
                transport=self._transport,
                trust_env=False,
            ) as client:
                async with client.stream(
                    "GET",
                    url,
                    params={"ref": ref},
                    headers=self._headers("application/vnd.github.raw"),
                ) as response:
                    if response.status_code != 200:
                        raise _status_error(response)
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > self._max_file_bytes:
                            raise ConnectorFetchError(
                                "github_file_too_large",
                                f"文件超过大小上限 {self._max_file_bytes} 字节",
                            )
            try:
                text = bytes(body).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ConnectorFetchError("github_not_text", "文件不是 UTF-8 文本") from exc
            if not text.strip():
                raise ConnectorFetchError("github_empty_file", "文件内容为空")
            return text

        return await self._guarded(_run)


def build_default_github_client(*, token: str | None = None) -> GithubClient:
    """按当前配置构造生产客户端（调用时读取配置，便于测试 monkeypatch）。"""
    from app.core.config import settings

    return GithubClient(
        token=token,
        timeout_seconds=float(settings.CONNECTOR_TIMEOUT_SECONDS),
        total_timeout_seconds=float(settings.CONNECTOR_TOTAL_TIMEOUT_SECONDS),
        max_files=int(settings.CONNECTOR_GITHUB_MAX_FILES),
        max_file_bytes=int(settings.CONNECTOR_GITHUB_MAX_FILE_BYTES),
        unauth_max_files=int(settings.CONNECTOR_GITHUB_MAX_FILES_UNAUTH),
    )


def github_content_sha256(text: str) -> str:
    """与 ``ConnectorFetcher`` 相同的正文 sha256 口径。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


__all__ = [
    "GITHUB_API_BASE",
    "GITHUB_DOC_EXTENSIONS",
    "GithubClient",
    "GithubDocFile",
    "GithubValidationError",
    "build_default_github_client",
    "github_content_sha256",
    "is_github_doc_path",
    "is_safe_tree_path",
    "matches_path_prefixes",
    "normalize_github_branch",
    "normalize_github_paths",
    "normalize_github_repo",
    "validate_github_token",
]
