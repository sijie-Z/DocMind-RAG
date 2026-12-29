"""Layer 2/3 Agentic Document Navigation tools (Phase 2B-1).

Four read-only extended-surface tools (``enabled_predicate=extended_surface_enabled``):
- ``get_document_outline``: returns nested DocIR outline tree (falls back to building from enabled chunks).
- ``read_document_section``: reads enabled chunks matching a section heading/path or page number.
- ``grep_document``: bounded literal/regex search across enabled chunks using AST checks +
  ``regex`` hard timeout in a worker thread (never blocks the asyncio event loop).
- ``inspect_document_page``: PDF page visual inspection via isolated worker subprocess +
  unified LLMGateway + vision allowlist + full usage attribution, or honest
  ``text_fallback`` (``vision_available=False``) when multimodal is unavailable.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import logging
import math
import os
import re
import re._parser as _sre_parse
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import regex as _regex
from sqlalchemy import or_, select

from app.agent.registry import (
    ToolResult,
    extended_surface_enabled,
    register_tool,
)
from app.agent.usage import ctx_from_run_context, record_llm_call_error, record_llm_usage
from app.core.config import settings
from app.core.llm_gateway import gateway_chat_completion
from app.core.llm_usage import (
    LLMUsageAttribution,
    llm_usage_attribution,
    record_response_usage,
)
from app.core.multimodal import build_vision_user_content, supports_vision
from app.ingestion.outline import build_outline_tree

logger = logging.getLogger(__name__)

_READ_ONLY_SEMANTIC = {"type": "read_only", "idempotent": True, "retry_safe": True}

_MAX_GREP_PATTERN_LEN = 200
_MAX_GREP_SCAN_CHARS = 500_000
_MAX_GREP_MATCHES_LIMIT = 100
_GREP_CHUNK_REGEX_TIMEOUT_SECONDS = 0.25
_GREP_TOTAL_REGEX_BUDGET_SECONDS = 1.0
_MAX_SECTION_CHARS_LIMIT = 20_000
_MAX_QUESTION_CHARS = 2_000
_INSPECT_MAX_PDF_BYTES = 50 * 1024 * 1024
_INSPECT_MAX_RENDER_PIXELS = 4_000_000
_INSPECT_DEFAULT_DPI = 150.0
_INSPECT_MIN_SCALE = 0.05
_INSPECT_WORKER_TIMEOUT_SECONDS = 30.0

_REPEAT_OPS = frozenset(
    {
        _sre_parse.MAX_REPEAT,
        _sre_parse.MIN_REPEAT,
        getattr(_sre_parse, "POSSESSIVE_REPEAT", _sre_parse.MAX_REPEAT),
    }
)
_GROUPREF_OPS = frozenset({_sre_parse.GROUPREF, _sre_parse.GROUPREF_EXISTS})


def _is_internal_system_task(run_context: Any) -> bool:
    extra = getattr(run_context, "extra", None)
    return bool(isinstance(extra, dict) and extra.get("internal_system_task", False))


def _walk_regex_ast(items: Any, *, in_repeat: bool = False) -> str | None:
    """Reject nested quantifiers, backreferences, quantified alternations, and repeat chains."""
    consecutive_repeats = 0
    for op, av in items:
        if op in _GROUPREF_OPS:
            return "backreference rejected"
        if op in _REPEAT_OPS:
            if in_repeat:
                return "nested quantifier rejected"
            consecutive_repeats += 1
            if consecutive_repeats >= 3:
                return "excessive consecutive quantifiers rejected"
            _min_c, _max_c, sub = av
            err = _walk_regex_ast(sub, in_repeat=True)
            if err:
                return err
            continue
        consecutive_repeats = 0
        if op == _sre_parse.SUBPATTERN:
            if av[1] & re.VERBOSE:
                return "Verbose regex flag (?x) is not allowed"
            err = _walk_regex_ast(av[3], in_repeat=in_repeat)
            if err:
                return err
        elif op == _sre_parse.BRANCH:
            if in_repeat:
                return "quantified alternation rejected"
            for branch in av[1]:
                err = _walk_regex_ast(branch, in_repeat=in_repeat)
                if err:
                    return err
        elif op in (_sre_parse.ASSERT, _sre_parse.ASSERT_NOT):
            err = _walk_regex_ast(av[1], in_repeat=in_repeat)
            if err:
                return err
    return None


def _validate_regex_pattern(pattern: str) -> str | None:
    """AST-based static ReDoS screen; returns error string or ``None`` if safe to run with timeout."""
    try:
        parsed = _sre_parse.parse(pattern)
    except re.error as exc:
        return f"Invalid regex: {exc}"
    if parsed.state.flags & re.VERBOSE:
        return "Verbose regex flag (?x) is not allowed"
    return _walk_regex_ast(parsed)


def _is_unsafe_regex(pattern: str) -> bool:
    return _validate_regex_pattern(pattern) is not None


def _chunk_text(chunk: Any) -> str:
    original = getattr(chunk, "original_text", None)
    if isinstance(original, str) and original:
        return original
    return str(getattr(chunk, "chunk_text", "") or "")


def _is_private_doc(doc: Any) -> bool:
    from app.models.document import DocumentVisibility

    visibility = getattr(doc, "visibility", None)
    return visibility == DocumentVisibility.PRIVATE or (
        isinstance(visibility, str) and visibility == DocumentVisibility.PRIVATE.value
    )


async def _load_readable_document(
    session: Any,
    document_id: str,
    *,
    organization_id: int | None,
    user_id: int | None,
    run_context: Any = None,
) -> tuple[Any | None, ToolResult | None]:
    """Fail-closed tenant/ACL/enabled check; never uses ``if not user_id`` (preserves ``user_id=0``)."""
    from app.core.security import get_document_for_user
    from app.exceptions import AppError
    from app.models.document import Document

    doc_id = (document_id or "").strip() if isinstance(document_id, str) else ""
    if not doc_id:
        return None, ToolResult.fail(code="validation_error", message="document_id is required")
    if (
        organization_id is None
        or isinstance(organization_id, bool)
        or not isinstance(organization_id, int)
        or organization_id <= 0
    ):
        return None, ToolResult.fail(
            code="auth_required", message="缺少有效组织上下文，拒绝访问文档"
        )

    org_id = int(organization_id)
    internal = _is_internal_system_task(run_context)

    if user_id is None:
        if run_context is not None and not internal:
            return None, ToolResult.fail(
                code="not_found",
                message=f"Document {doc_id} not found or not accessible.",
            )
        stmt = select(Document).where(Document.id == doc_id, Document.organization_id == org_id)
        doc = (await session.execute(stmt)).scalar_one_or_none()
        if doc is None or getattr(doc, "is_enabled", True) is False:
            return None, ToolResult.fail(
                code="not_found",
                message=f"Document {doc_id} not found or not accessible.",
            )
        if not internal and _is_private_doc(doc):
            return None, ToolResult.fail(
                code="not_found",
                message=f"Document {doc_id} not found or not accessible.",
            )
        return doc, None

    if isinstance(user_id, bool) or not isinstance(user_id, int):
        return None, ToolResult.fail(
            code="not_found",
            message=f"Document {doc_id} not found or not accessible.",
        )

    user = SimpleNamespace(
        id=int(user_id),
        is_superuser=False,
        organization_id=org_id,
        token_organization_id=None,
    )
    try:
        doc = await get_document_for_user(session, user, doc_id)
    except AppError:
        return None, ToolResult.fail(
            code="not_found",
            message=f"Document {doc_id} not found or not accessible.",
        )
    doc_org_id = getattr(doc, "organization_id", None)
    if (
        doc is None
        or doc_org_id is None
        or int(doc_org_id) != org_id
        or getattr(doc, "is_enabled", True) is False
    ):
        return None, ToolResult.fail(
            code="not_found",
            message=f"Document {doc_id} not found or not accessible.",
        )
    return doc, None


async def _load_enabled_chunks(
    session: Any, document_id: str, *, page_number: int | None = None
) -> list[Any]:
    from app.models.document import DocumentChunk, DocumentChunkOverride

    stmt = (
        select(DocumentChunk)
        .outerjoin(
            DocumentChunkOverride,
            DocumentChunkOverride.document_chunk_id == DocumentChunk.id,
        )
        .where(
            DocumentChunk.document_id == document_id,
            or_(DocumentChunk.role.is_(None), DocumentChunk.role != "parent"),
            or_(
                DocumentChunkOverride.id.is_(None),
                DocumentChunkOverride.is_enabled.is_(True),
            ),
        )
        .order_by(DocumentChunk.chunk_index.asc())
    )
    if page_number is not None:
        stmt = stmt.where(DocumentChunk.page_number == int(page_number))
    return list((await session.execute(stmt)).scalars().all())


def _safe_pdf_object_name(file_path: Any) -> str | None:
    if not isinstance(file_path, str):
        return None
    raw = file_path.strip()
    if not raw or "\x00" in raw:
        return None
    from app.core.minio_client import normalize_object_name

    name = normalize_object_name(raw).split("?", 1)[0].strip()
    if not name or name.startswith("/"):
        return None
    parts = [p for p in name.replace("\\", "/").split("/")]
    if any(p == ".." for p in parts):
        return None
    if not name.lower().endswith(".pdf"):
        return None
    return name


def _render_pdf_page_with_meta(
    file_path: str, page_number: int
) -> tuple[dict[str, Any] | None, str | None]:
    """Render one PDF page under decode preflight and strict finite 4MP pixel cap."""
    import pypdfium2 as pdfium

    from app.services.document_parser import _preflight_pdf_streams

    _preflight_pdf_streams(file_path)
    pdf = pdfium.PdfDocument(file_path)
    page = None
    bitmap = None
    pil_img = None
    try:
        page_count = len(pdf)
        if page_number < 1 or page_number > page_count:
            return None, f"page_number {page_number} out of range (1..{page_count})"
        page = pdf[page_number - 1]
        width_pt, height_pt = page.get_size()
        width = float(width_pt)
        height = float(height_pt)
        if not math.isfinite(width) or not math.isfinite(height) or width <= 0.0 or height <= 0.0:
            return None, "Invalid PDF page dimensions"
        scale = _INSPECT_DEFAULT_DPI / 72.0
        pixels = (width * scale) * (height * scale)
        if not math.isfinite(pixels):
            return None, "PDF page exceeds rendering pixel budget"
        if pixels > _INSPECT_MAX_RENDER_PIXELS:
            scale *= math.sqrt(_INSPECT_MAX_RENDER_PIXELS / pixels)
        if not math.isfinite(scale) or scale < _INSPECT_MIN_SCALE:
            return None, "PDF page exceeds rendering pixel budget"
        bitmap = page.render(scale=scale)
        pil_img = bitmap.to_pil()
        img_w, img_h = pil_img.size
        buf = io.BytesIO()
        pil_img.save(buf, format="PNG")
        return (
            {
                "png_b64": base64.b64encode(buf.getvalue()).decode("ascii"),
                "page_number": int(page_number),
                "page_count": int(page_count),
                "width": int(img_w),
                "height": int(img_h),
            },
            None,
        )
    finally:
        if pil_img is not None:
            with contextlib.suppress(Exception):
                pil_img.close()
        if bitmap is not None:
            with contextlib.suppress(Exception):
                bitmap.close()
        if page is not None:
            with contextlib.suppress(Exception):
                page.close()
        with contextlib.suppress(Exception):
            pdf.close()


def _render_pdf_page_png_b64(file_path: str, page_number: int) -> tuple[str | None, str | None]:
    """Return base64 PNG only (wrapper over :func:`_render_pdf_page_with_meta`)."""
    meta, err = _render_pdf_page_with_meta(file_path, page_number)
    if err or not meta:
        return None, err
    return str(meta["png_b64"]), None


_PDF_RESOURCE_LIMIT_PREFIX = "RESOURCE_LIMIT: "
_MAX_CONCURRENT_PDF_RENDERS = 4
_PDF_RENDER_SEMAPHORE_WAIT_SECONDS = 1.0
_PDF_RENDER_SEMAPHORES: dict[int, tuple[object, asyncio.Semaphore]] = {}


def _get_pdf_render_semaphore() -> asyncio.Semaphore:
    import weakref

    loop = asyncio.get_running_loop()
    key = id(loop)
    entry = _PDF_RENDER_SEMAPHORES.get(key)
    if entry is not None:
        ref, sem = entry
        if callable(ref) and ref() is loop:
            return sem
    sem = asyncio.Semaphore(_MAX_CONCURRENT_PDF_RENDERS)
    _PDF_RENDER_SEMAPHORES[key] = (weakref.ref(loop), sem)
    # Prune dead loop refs opportunistically.
    for old_key in [
        k for k, (r, _) in _PDF_RENDER_SEMAPHORES.items() if callable(r) and r() is None
    ]:
        _PDF_RENDER_SEMAPHORES.pop(old_key, None)
    return sem


async def render_pdf_page_image_isolated(
    file_path: str, page_number: int
) -> tuple[dict[str, Any] | None, str | None]:
    """Render one PDF page with dimensions inside the isolated worker subprocess."""
    from app.services.document_parser import _pdf_worker_env, _terminate_pdf_worker

    payload = {
        "op": "render_page_png",
        "file_path": file_path,
        "page_number": int(page_number),
        "memory_mb": int(getattr(settings, "DOCUMENT_PDF_SUBPROCESS_MEMORY_MB", 2048)),
    }
    fd, result_path = tempfile.mkstemp(prefix="docmind_pdf_render_", suffix=".json")
    os.close(fd)
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "app.services.document_parser_worker",
            result_path,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            env=_pdf_worker_env(),
        )
        try:
            await asyncio.wait_for(
                process.communicate(json.dumps(payload, ensure_ascii=False).encode("utf-8")),
                timeout=_INSPECT_WORKER_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            await _terminate_pdf_worker(process)
            return None, "PDF page render timed out"
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await _terminate_pdf_worker(process)
            raise
        except BaseException:
            if process is not None and process.returncode is None:
                with contextlib.suppress(Exception):
                    await _terminate_pdf_worker(process)
            raise
        try:
            msg = json.loads(Path(result_path).read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None, "PDF render worker returned no valid result"
        png_b64 = msg.get("png_b64")
        if msg.get("kind") == "ok" and isinstance(png_b64, str) and bool(png_b64):
            return (
                {
                    "png_b64": png_b64,
                    "page_number": int(msg.get("page_number") or page_number),
                    "page_count": int(msg.get("page_count") or 0),
                    "width": int(msg.get("width") or 0),
                    "height": int(msg.get("height") or 0),
                },
                None,
            )
        if msg.get("kind") == "limit":
            return (
                None,
                f"{_PDF_RESOURCE_LIMIT_PREFIX}{str(msg.get('message') or 'PDF resource limit exceeded')[:300]}",
            )
        return None, str(msg.get("message") or "PDF page render failed")[:500]
    finally:
        with contextlib.suppress(OSError):
            os.remove(result_path)


async def _render_pdf_page_isolated(
    file_path: str, page_number: int
) -> tuple[str | None, str | None]:
    """Render one PDF page inside the existing isolated worker subprocess with RLIMIT_AS."""
    meta, err = await render_pdf_page_image_isolated(file_path, page_number)
    if err or not meta:
        if err and err.startswith(_PDF_RESOURCE_LIMIT_PREFIX):
            err = err[len(_PDF_RESOURCE_LIMIT_PREFIX) :]
        return None, err
    return str(meta["png_b64"]), None


async def render_stored_pdf_page(
    file_path_or_object: Any, page_number: int
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Fetch a stored PDF from MinIO under safety caps and render one page as PNG.

    Returns ``(meta_dict, error_code, error_message)`` where ``error_code`` is one of
    ``validation_error``, ``payload_too_large``, ``page_out_of_range``, ``render_busy``,
    ``render_failed``.
    """
    from app.core.log_safety import log_safe
    from app.core.minio_client import minio_client
    from app.services.document_parser import DocumentResourceLimitError, _pdf_isolation_enabled

    if isinstance(page_number, bool) or not isinstance(page_number, int) or page_number < 1:
        return None, "validation_error", "页码必须是大于等于 1 的整数"
    object_name = _safe_pdf_object_name(file_path_or_object)
    if not object_name:
        return None, "validation_error", "PDF 文件路径缺失或非法"

    sem = _get_pdf_render_semaphore()
    try:
        await asyncio.wait_for(sem.acquire(), timeout=_PDF_RENDER_SEMAPHORE_WAIT_SECONDS)
    except TimeoutError:
        return None, "render_busy", "PDF 渲染服务繁忙，请稍后重试"

    temp_path: str | None = None
    try:
        stat = await asyncio.to_thread(
            minio_client.stat_object,
            object_name,
            bucket_name=settings.MINIO_BUCKET_NAME,
        )
        obj_size = getattr(stat, "size", None)
        if isinstance(obj_size, int) and obj_size > _INSPECT_MAX_PDF_BYTES:
            return None, "payload_too_large", "PDF 文件超过原页预览大小上限"

        fd, temp_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        await asyncio.to_thread(
            minio_client.fget_object,
            settings.MINIO_BUCKET_NAME,
            object_name,
            temp_path,
        )
        file_size = await asyncio.to_thread(os.path.getsize, temp_path)
        if file_size > _INSPECT_MAX_PDF_BYTES:
            return None, "payload_too_large", "PDF 文件超过原页预览大小上限"
        with open(temp_path, "rb") as fh:
            header = fh.read(5)
        if not header.startswith(b"%PDF-"):
            return None, "validation_error", "文件内容不是有效的 PDF"

        if _pdf_isolation_enabled():
            meta, render_err = await render_pdf_page_image_isolated(temp_path, page_number)
        else:
            meta, render_err = await asyncio.to_thread(
                _render_pdf_page_with_meta, temp_path, page_number
            )
        if render_err or not meta:
            err_text = str(render_err or "Failed to render PDF page")
            if err_text.startswith(_PDF_RESOURCE_LIMIT_PREFIX):
                return None, "payload_too_large", "PDF 文件资源超限，无法渲染原页预览"
            if "out of range" in err_text:
                return None, "page_out_of_range", "页码超出 PDF 总页数范围"
            if "Invalid PDF" in err_text:
                return None, "validation_error", "文件内容不是有效的 PDF"
            if "pixel budget" in err_text:
                return None, "validation_error", "PDF 页面尺寸超出渲染预算"
            return None, "render_failed", "PDF 页面渲染失败"
        return meta, None, None
    except DocumentResourceLimitError:
        return None, "payload_too_large", "PDF 文件资源超限，无法渲染原页预览"
    except Exception as exc:  # noqa: BLE001 — fail closed without leaking paths/secrets
        logger.warning(
            "render_stored_pdf_page failed page=%s err=%s",
            log_safe(page_number),
            log_safe(type(exc).__name__),
        )
        return None, "render_failed", "PDF 页面渲染失败"
    finally:
        sem.release()
        if temp_path and os.path.exists(temp_path):
            with contextlib.suppress(OSError):
                os.remove(temp_path)


def _find_matches_in_chunks(
    compiled: Any,
    chunk_rows: list[tuple[Any, str]],
    *,
    limit: int,
    deadline: float,
    timeout_per_chunk: float,
) -> tuple[list[dict[str, Any]], bool]:
    """Run bounded regex matching in a worker thread with per-chunk and total timeouts."""
    matches: list[dict[str, Any]] = []
    truncated = False
    for chunk, text in chunk_rows:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("grep regex total budget exceeded")
        chunk_timeout = min(timeout_per_chunk, remaining)
        for m in compiled.finditer(text, timeout=chunk_timeout):
            start, end = m.span()
            ctx_start = max(0, start - 60)
            ctx_end = min(len(text), end + 100)
            matches.append(
                {
                    "chunk_index": getattr(chunk, "chunk_index", None),
                    "page_number": getattr(chunk, "page_number", None),
                    "section_path": getattr(chunk, "section_path", None),
                    "match": m.group(0),
                    "snippet": text[ctx_start:ctx_end],
                    "start_pos": start,
                    "end_pos": end,
                }
            )
            if len(matches) >= limit:
                truncated = True
                break
        if len(matches) >= limit:
            break
    return matches, truncated


@register_tool(
    name="get_document_outline",
    description=(
        "Return the hierarchical outline tree (chapters, sections, clauses, page spans) "
        "for a readable document in the current organization."
    ),
    parameters={
        "type": "object",
        "properties": {
            "document_id": {
                "type": "string",
                "description": "Target document ID.",
            },
        },
        "required": ["document_id"],
    },
    tags=["document", "knowledge", "navigation"],
    semantic=_READ_ONLY_SEMANTIC,
    enabled_predicate=extended_surface_enabled,
    risk_level="low",
    timeout=30.0,
)
async def get_document_outline(
    document_id: str,
    organization_id: int | None = None,
    user_id: int | None = None,
    run_context: Any = None,
    **_: Any,
) -> ToolResult:
    from app.core.database import AsyncSessionLocal

    async with AsyncSessionLocal() as session:
        doc, err = await _load_readable_document(
            session,
            document_id,
            organization_id=organization_id,
            user_id=user_id,
            run_context=run_context,
        )
        if err is not None or doc is None:
            return err or ToolResult.fail(code="not_found", message="Document not found")

        outline = getattr(doc, "outline_json", None)
        if not isinstance(outline, dict) or not outline.get("nodes"):
            chunks = await _load_enabled_chunks(session, doc.id)
            combined = "\n\n".join(_chunk_text(c) for c in chunks if _chunk_text(c).strip())
            outline = build_outline_tree(combined)

    return ToolResult.ok(
        data={
            "document_id": doc.id,
            "filename": doc.filename,
            "schema_version": outline.get("schema_version", 1),
            "nodes": outline.get("nodes", []),
            "total_nodes": outline.get("total_nodes", 0),
            "truncated": bool(outline.get("truncated", False)),
        }
    )


@register_tool(
    name="read_document_section",
    description=(
        "Read enabled document chunks matching a section heading/path query and/or page number."
    ),
    parameters={
        "type": "object",
        "properties": {
            "document_id": {"type": "string", "description": "Target document ID."},
            "section_query": {
                "type": "string",
                "description": "Substring matching section_path, section_title, or text.",
                "default": "",
            },
            "page_number": {
                "type": "integer",
                "description": "Optional 1-based page filter.",
            },
            "max_chars": {
                "type": "integer",
                "description": "Maximum returned characters (200-20000).",
                "default": 8000,
            },
        },
        "required": ["document_id"],
    },
    tags=["document", "knowledge", "navigation"],
    semantic=_READ_ONLY_SEMANTIC,
    enabled_predicate=extended_surface_enabled,
    risk_level="low",
    timeout=30.0,
)
async def read_document_section(
    document_id: str,
    section_query: str = "",
    page_number: int | None = None,
    max_chars: int = 8000,
    organization_id: int | None = None,
    user_id: int | None = None,
    run_context: Any = None,
    **_: Any,
) -> ToolResult:
    from app.core.database import AsyncSessionLocal

    if page_number is not None and (
        isinstance(page_number, bool) or not isinstance(page_number, int) or page_number < 1
    ):
        return ToolResult.fail(
            code="validation_error", message="page_number must be an integer >= 1"
        )
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        return ToolResult.fail(code="validation_error", message="max_chars must be an integer")
    if section_query is not None and not isinstance(section_query, str):
        return ToolResult.fail(code="validation_error", message="section_query must be a string")
    budget = max(200, min(_MAX_SECTION_CHARS_LIMIT, max_chars))
    needle = (section_query or "").strip().lower()

    async with AsyncSessionLocal() as session:
        doc, err = await _load_readable_document(
            session,
            document_id,
            organization_id=organization_id,
            user_id=user_id,
            run_context=run_context,
        )
        if err is not None or doc is None:
            return err or ToolResult.fail(code="not_found", message="Document not found")
        chunks = await _load_enabled_chunks(session, doc.id, page_number=page_number)

    if needle:
        heading_hits = [
            c
            for c in chunks
            if needle in str(getattr(c, "section_path", "") or "").lower()
            or needle in str(getattr(c, "section_title", "") or "").lower()
        ]
        selected = heading_hits or [c for c in chunks if needle in _chunk_text(c).lower()]
    else:
        selected = chunks

    parts: list[str] = []
    pages: list[int] = []
    used = 0
    truncated = False
    for chunk in selected:
        text = _chunk_text(chunk)
        if not text:
            continue
        sep_cost = 2 if parts else 0
        remaining = budget - used - sep_cost
        if remaining <= 0:
            truncated = True
            break
        if len(text) > remaining:
            parts.append(text[:remaining])
            used += sep_cost + remaining
            truncated = True
        else:
            parts.append(text)
            used += sep_cost + len(text)
        pg = getattr(chunk, "page_number", None)
        if isinstance(pg, int) and pg not in pages:
            pages.append(pg)
        if truncated:
            break

    return ToolResult.ok(
        data={
            "document_id": doc.id,
            "filename": doc.filename,
            "section_query": section_query,
            "content": "\n\n".join(parts),
            "chunk_count": len(parts),
            "page_numbers": pages,
            "truncated": truncated,
        }
    )


@register_tool(
    name="grep_document",
    description=(
        "Search enabled chunks inside a readable document by literal substring or bounded regex."
    ),
    parameters={
        "type": "object",
        "properties": {
            "document_id": {"type": "string", "description": "Target document ID."},
            "pattern": {"type": "string", "description": "Literal query or regex (<= 200 chars)."},
            "is_regex": {"type": "boolean", "default": False},
            "case_sensitive": {"type": "boolean", "default": False},
            "max_matches": {"type": "integer", "default": 20},
        },
        "required": ["document_id", "pattern"],
    },
    tags=["document", "knowledge", "navigation"],
    semantic=_READ_ONLY_SEMANTIC,
    enabled_predicate=extended_surface_enabled,
    risk_level="low",
    timeout=30.0,
)
async def grep_document(
    document_id: str,
    pattern: str,
    is_regex: bool = False,
    case_sensitive: bool = False,
    max_matches: int = 20,
    organization_id: int | None = None,
    user_id: int | None = None,
    run_context: Any = None,
    **_: Any,
) -> ToolResult:
    from app.core.database import AsyncSessionLocal

    if not isinstance(pattern, str) or not pattern:
        return ToolResult.fail(code="validation_error", message="pattern is required")
    if len(pattern) > _MAX_GREP_PATTERN_LEN:
        return ToolResult.fail(
            code="validation_error",
            message=f"pattern exceeds maximum length ({_MAX_GREP_PATTERN_LEN})",
        )

    flags = 0 if case_sensitive else _regex.IGNORECASE
    if is_regex:
        validation_err = _validate_regex_pattern(pattern)
        if validation_err is not None:
            return ToolResult.fail(
                code="validation_error",
                message=f"Unsafe or invalid regex rejected ({validation_err})",
            )
        try:
            compiled = _regex.compile(pattern, flags)
        except _regex.error as exc:
            return ToolResult.fail(code="validation_error", message=f"Invalid regex: {exc}")
    else:
        compiled = _regex.compile(_regex.escape(pattern), flags)

    if isinstance(max_matches, bool) or not isinstance(max_matches, int) or max_matches <= 0:
        return ToolResult.fail(
            code="validation_error", message="max_matches must be an integer >= 1"
        )
    limit = min(_MAX_GREP_MATCHES_LIMIT, max_matches)

    async with AsyncSessionLocal() as session:
        doc, err = await _load_readable_document(
            session,
            document_id,
            organization_id=organization_id,
            user_id=user_id,
            run_context=run_context,
        )
        if err is not None or doc is None:
            return err or ToolResult.fail(code="not_found", message="Document not found")
        chunks = await _load_enabled_chunks(session, doc.id)

    chunk_rows: list[tuple[Any, str]] = []
    scanned = 0
    scan_truncated = False
    for chunk in chunks:
        text = _chunk_text(chunk)
        if not text:
            continue
        remaining_scan = _MAX_GREP_SCAN_CHARS - scanned
        if remaining_scan <= 0:
            scan_truncated = True
            break
        if len(text) > remaining_scan:
            text = text[:remaining_scan]
            scan_truncated = True
        scanned += len(text)
        chunk_rows.append((chunk, text))
        if scan_truncated:
            break

    deadline = time.monotonic() + _GREP_TOTAL_REGEX_BUDGET_SECONDS
    try:
        matches, match_truncated = await asyncio.to_thread(
            _find_matches_in_chunks,
            compiled,
            chunk_rows,
            limit=limit,
            deadline=deadline,
            timeout_per_chunk=_GREP_CHUNK_REGEX_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        return ToolResult.fail(
            code="timeout",
            message="Regex search timed out; please simplify the pattern",
        )

    return ToolResult.ok(
        data={
            "document_id": doc.id,
            "filename": doc.filename,
            "pattern": pattern,
            "is_regex": bool(is_regex),
            "matches": matches,
            "truncated": match_truncated or scan_truncated,
        }
    )


@register_tool(
    name="inspect_document_page",
    description=(
        "Visually inspect a specific PDF page when multimodal vision is enabled and allowlisted; "
        "otherwise returns enabled page text honestly with mode='text_fallback'."
    ),
    parameters={
        "type": "object",
        "properties": {
            "document_id": {"type": "string", "description": "Target PDF document ID."},
            "page_number": {"type": "integer", "description": "1-based PDF page number."},
            "question": {
                "type": "string",
                "description": "Optional visual question about the rendered page.",
                "default": "",
            },
        },
        "required": ["document_id", "page_number"],
    },
    tags=["document", "knowledge", "navigation", "vision"],
    semantic=_READ_ONLY_SEMANTIC,
    enabled_predicate=extended_surface_enabled,
    risk_level="low",
    timeout=90.0,
)
async def inspect_document_page(
    document_id: str,
    page_number: int,
    question: str = "",
    organization_id: int | None = None,
    user_id: int | None = None,
    run_context: Any = None,
    **_: Any,
) -> ToolResult:
    from app.core.database import AsyncSessionLocal
    from app.models.document import DocumentType
    from app.services.document_parser import _pdf_isolation_enabled

    if isinstance(page_number, bool) or not isinstance(page_number, int) or page_number < 1:
        return ToolResult.fail(
            code="validation_error", message="page_number must be an integer >= 1"
        )
    if question is not None and not isinstance(question, str):
        return ToolResult.fail(code="validation_error", message="question must be a string")

    async with AsyncSessionLocal() as session:
        doc, err = await _load_readable_document(
            session,
            document_id,
            organization_id=organization_id,
            user_id=user_id,
            run_context=run_context,
        )
        if err is not None or doc is None:
            return err or ToolResult.fail(code="not_found", message="Document not found")

        if getattr(doc, "file_type", None) != DocumentType.PDF:
            return ToolResult.fail(
                code="validation_error",
                message="inspect_document_page 仅支持 PDF 文档",
            )

        page_chunks = await _load_enabled_chunks(session, doc.id, page_number=page_number)

    model = str(getattr(settings, "DEEPSEEK_MODEL", "") or "").strip()
    if not supports_vision(model):
        full_text = "\n\n".join(_chunk_text(c) for c in page_chunks if _chunk_text(c).strip())
        truncated = len(full_text) > _MAX_SECTION_CHARS_LIMIT
        page_text = full_text[:_MAX_SECTION_CHARS_LIMIT] if truncated else full_text
        return ToolResult.ok(
            data={
                "document_id": doc.id,
                "filename": doc.filename,
                "page_number": page_number,
                "mode": "text_fallback",
                "vision_available": False,
                "text": page_text,
                "truncated": truncated,
                "reason": "MULTIMODAL_ENABLED 未开启或当前模型不在 VISION_MODEL_ALLOWLIST 内",
            }
        )

    object_name = _safe_pdf_object_name(getattr(doc, "file_path", None))
    if not object_name:
        return ToolResult.fail(
            code="validation_error",
            message="PDF 文件路径缺失或非法，无法执行视觉页面检查",
        )

    from app.core.minio_client import minio_client
    from app.dependencies import get_rag_pipeline

    temp_path: str | None = None
    try:
        stat = await asyncio.to_thread(
            minio_client.stat_object,
            object_name,
            bucket_name=settings.MINIO_BUCKET_NAME,
        )
        obj_size = getattr(stat, "size", None)
        if isinstance(obj_size, int) and obj_size > _INSPECT_MAX_PDF_BYTES:
            return ToolResult.fail(
                code="payload_too_large",
                message="PDF 文件超过视觉检查大小上限",
            )

        fd, temp_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        await asyncio.to_thread(
            minio_client.fget_object,
            settings.MINIO_BUCKET_NAME,
            object_name,
            temp_path,
        )
        file_size = await asyncio.to_thread(os.path.getsize, temp_path)
        if file_size > _INSPECT_MAX_PDF_BYTES:
            return ToolResult.fail(
                code="payload_too_large",
                message="PDF 文件超过视觉检查大小上限",
            )
        with open(temp_path, "rb") as fh:
            header = fh.read(5)
        if not header.startswith(b"%PDF-"):
            return ToolResult.fail(
                code="validation_error",
                message="文件内容不是有效的 PDF",
            )

        if _pdf_isolation_enabled():
            png_b64, render_err = await _render_pdf_page_isolated(temp_path, page_number)
        else:
            png_b64, render_err = await asyncio.to_thread(
                _render_pdf_page_png_b64, temp_path, page_number
            )
        if render_err or not png_b64:
            return ToolResult.fail(
                code="image_processing_error",
                message=render_err or "Failed to render PDF page",
            )
    except Exception as exc:  # noqa: BLE001 — fail closed without leaking paths/secrets
        logger.warning(
            "inspect_document_page render failed doc=%s page=%s err=%s",
            doc.id,
            page_number,
            type(exc).__name__,
        )
        return ToolResult.fail(
            code="image_processing_error",
            message=f"PDF 页面渲染失败（{type(exc).__name__}）",
        )
    finally:
        if temp_path and os.path.exists(temp_path):
            with contextlib.suppress(OSError):
                os.remove(temp_path)

    pipeline = get_rag_pipeline()
    client = getattr(pipeline, "openai_client", None)
    if client is None:
        return ToolResult.fail(
            code="invalid_configuration",
            message="LLM 客户端不可用，无法执行视觉页面检查",
        )

    prompt = (question or "").strip()[:_MAX_QUESTION_CHARS] or (
        "请描述该 PDF 页面的版面结构、关键内容、表格与印章/签名位置。"
    )
    data_url = f"data:image/png;base64,{png_b64}"
    content_parts = build_vision_user_content(prompt, [data_url])
    messages = [{"role": "user", "content": content_parts}]

    exec_ctx = ctx_from_run_context(run_context)
    extra = getattr(run_context, "extra", None)
    task_id = extra.get("task_id") if isinstance(extra, dict) else None
    attribution_ctx = (
        llm_usage_attribution(
            LLMUsageAttribution(
                organization_id=int(organization_id) if isinstance(organization_id, int) else None,
                user_id=int(user_id),
                source="agent_vision",
                feature="inspect_document_page",
                task_id=str(task_id) if task_id else None,
            )
        )
        if exec_ctx is None
        and user_id is not None
        and not isinstance(user_id, bool)
        and isinstance(user_id, int)
        else contextlib.nullcontext()
    )

    llm_started = time.perf_counter()
    llm_recorded = False
    try:
        with attribution_ctx:
            response = await gateway_chat_completion(
                client,
                read_timeout=60.0,
                tier="standard",
                model=model,
                messages=messages,
            )
            used_model = getattr(response, "model", None) or model
            if exec_ctx is None:
                await record_response_usage(response, model=used_model, source="agent_vision")
        if exec_ctx is not None:
            record_llm_usage(
                response,
                exec_ctx,
                latency_ms=(time.perf_counter() - llm_started) * 1000,
                messages=messages,
            )
        llm_recorded = True
        choices = getattr(response, "choices", None) or []
        answer = ""
        if choices:
            msg = getattr(choices[0], "message", None)
            answer = str(getattr(msg, "content", "") or "")
    except Exception as exc:  # noqa: BLE001
        if not llm_recorded:
            record_llm_call_error(
                exec_ctx,
                model=model,
                error=exc,
                latency_ms=(time.perf_counter() - llm_started) * 1000,
                messages=messages,
            )
        logger.warning(
            "inspect_document_page vision call failed doc=%s err=%s",
            doc.id,
            type(exc).__name__,
        )
        return ToolResult.fail(
            code="api_error",
            message=f"视觉模型调用失败（{type(exc).__name__}）",
        )

    return ToolResult.ok(
        data={
            "document_id": doc.id,
            "filename": doc.filename,
            "page_number": page_number,
            "mode": "vision",
            "vision_available": True,
            "model": used_model,
            "answer": answer,
        }
    )
