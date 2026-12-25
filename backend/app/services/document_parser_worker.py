"""PDF 解析隔离 worker（批次七十五复审）。

由父进程以 ``python -m app.services.document_parser_worker <result.json>``
方式启动：

- 输入：stdin 上的 UTF-8 JSON（file_path / profile / attribution / memory_mb）；
- 输出：``<result.json>`` 上的 UTF-8 JSON（ok/limit/error）；
- 不在父进程使用 multiprocessing fork/spawn，避免与图像/OCR C 扩展的
  线程导入相互干扰（CI 曾在 spawn 后段触发父进程 segfault）。

本模块**只导入标准库**；RLIMIT 设置完成后再惰性导入 app/PDF 依赖，使
POSIX 内存上限覆盖依赖导入阶段。
"""

from __future__ import annotations

import contextlib
import json
import os
import sys


def _set_memory_limit(memory_mb: int) -> None:
    try:
        import resource

        limit_bytes = max(64, int(memory_mb)) * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, limit_bytes))
    except Exception:  # noqa: BLE001 — Windows/无 resource 模块：跳过
        pass


def run_payload(payload: dict, *, write_result) -> None:
    """执行一次 worker 请求并把 JSON 响应写入 ``write_result(dict)``。

    抽成函数便于单测在进程内验证归因/收集器，而不必真的启动子进程。
    """
    from app.core.llm_usage import (
        LLMUsageAttribution,
        collect_usage_records,
        llm_usage_attribution,
    )
    from app.services.document_parser import (
        DocumentParser,
        DocumentResourceLimitError,
        chunk_config_scope,
    )

    attribution_data = payload.get("attribution")
    attribution = (
        LLMUsageAttribution(**attribution_data) if isinstance(attribution_data, dict) else None
    )
    try:
        import asyncio

        if os.environ.get("DOCMIND_PDF_WORKER_TEST_CRASH") == "1":
            # 仅用于跨平台回归：模拟 worker 崩溃/被 OOM kill。
            os._exit(7)
        attribution_ctx = (
            llm_usage_attribution(attribution)
            if attribution is not None
            else contextlib.nullcontext()
        )
        # 批次八十四：在子进程内恢复父进程传入的 per-KB 切块配置。
        chunk_config = payload.get("chunk_config")
        config_ctx = (
            chunk_config_scope(chunk_config)
            if chunk_config is not None
            else contextlib.nullcontext()
        )
        if payload.get("op") == "render_page_png":
            from app.agent.tools.doc_navigation import _render_pdf_page_png_b64

            png_b64, render_err = _render_pdf_page_png_b64(
                str(payload.get("file_path") or ""),
                int(payload.get("page_number") or 0),
            )
            if render_err or not png_b64:
                write_result(
                    {
                        "kind": "error",
                        "error_type": "RenderError",
                        "message": str(render_err or "Failed to render PDF page")[:500],
                    }
                )
            else:
                write_result({"kind": "ok", "png_b64": png_b64})
            return

        with attribution_ctx, collect_usage_records() as usage_records, config_ctx:
            result = asyncio.run(
                DocumentParser()._parse_pdf(
                    str(payload.get("file_path") or ""),
                    str(payload.get("profile") or "auto"),
                )
            )
        write_result({"kind": "ok", "result": result, "usage_records": usage_records})
    except DocumentResourceLimitError as exc:
        write_result(
            {
                "kind": "limit",
                "message": str(exc),
                "limit_type": exc.limit_type,
                "limit": exc.limit,
            }
        )
    except BaseException as exc:  # noqa: BLE001 — 必须把失败如实回报父进程
        write_result(
            {
                "kind": "error",
                "error_type": type(exc).__name__,
                "message": str(exc)[:2000],
            }
        )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: python -m app.services.document_parser_worker <result.json>", file=sys.stderr)
        return 2
    result_path = args[0]
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        _set_memory_limit(int(payload.get("memory_mb") or 2048))
    except Exception as exc:  # noqa: BLE001 — 参数错误也写回结构化错误
        _write_json(
            result_path,
            {
                "kind": "error",
                "error_type": type(exc).__name__,
                "message": f"invalid worker payload: {exc}",
            },
        )
        return 0

    def _write(result: dict) -> None:
        _write_json(result_path, result)

    run_payload(payload, write_result=_write)
    return 0


def _write_json(path: str, payload: dict) -> None:
    import tempfile

    # 原子写：同目录临时文件 + replace，父进程不会读到半截 JSON。
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, temp_path = tempfile.mkstemp(prefix=".pdf-worker-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, default=str)
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
