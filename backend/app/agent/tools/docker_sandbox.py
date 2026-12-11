"""Docker sandbox executor — isolated code execution in containers.

issue #206：本模块同时提供代码工具（``execute_python``）的 ``SANDBOX_MODE``
解析入口 ``resolve_sandbox_mode``。语义为 **fail-closed**：只有显式
``SANDBOX_MODE=ast`` 才允许进程内执行；``auto`` / ``docker`` 在 Docker 不可用时
拒绝执行，绝不再静默回落到 AST 沙箱。

注意：workflow 代码节点仍保留自己的 Docker-only 判定（节点语义不允许进程内
执行），未复用本解析器。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import tempfile
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

from app.core import sandbox_identity as sandbox_identity_module

# 默认镜像：仅当调用方未显式传 image 时使用。仓库内主调用侧（code_execution.py /
# workflow_engine.py）都显式传 settings.SANDBOX_DOCKER_IMAGE —— 此处不再读
# os.environ：宿主直跑时 .env 不注入 os.environ，该通道永远看不到 .env 值，
# 双通道既不一致也无实际消费者（issue #242 疑点 1，统一入口）。
_SANDBOX_IMAGE = "python:3.11-slim"

# ── Detection ────────────────────────────────────────────────────────


def _docker_available() -> bool:
    """Check if Docker daemon is installed and reachable."""
    if not shutil.which("docker"):
        return False
    try:
        import subprocess

        result = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            timeout=3,
            text=True,
        )
        return result.returncode == 0 and result.stdout.strip() != ""
    except Exception:
        return False


# ── Mode resolution (issue #206) ─────────────────────────────────────


class SandboxUnavailableError(RuntimeError):
    """Configured sandbox cannot be honoured — refuse to execute (fail-closed)."""


# 进程级"已记录 resolved mode"标记：启动/首用记录一次，避免每次调用刷屏。
# 测试可直接 monkeypatch 复位。
_resolve_logged = False


def resolve_sandbox_mode() -> str:
    """Resolve ``settings.SANDBOX_MODE`` to ``"docker"`` or ``"ast"``.

    Fail-closed contract (issue #206):

    - ``"ast"``    — explicitly selected in-process AST sandbox; never probes Docker.
    - ``"auto"``   — Docker when reachable, otherwise **refuse** (raise
      :class:`SandboxUnavailableError`). There is no silent downgrade to the
      weaker in-process sandbox.
    - ``"docker"`` — same, Docker is mandatory.

    The resolved mode is logged once per process at WARNING level so operators
    can see the actual execution surface (and a fail-closed deployment) in logs.
    """
    global _resolve_logged
    from app.core.config import settings

    configured = getattr(settings, "SANDBOX_MODE", "auto")
    if configured not in ("auto", "docker", "ast"):
        # Settings 的 Literal 校验应在加载期拒绝未知值；防御性兜底同样 fail-closed。
        if not _resolve_logged:
            _resolve_logged = True
            logger.warning(
                "Sandbox mode resolved to unavailable (configured=%r is not one of "
                "auto/docker/ast); code execution will fail closed.",
                configured,
            )
        raise SandboxUnavailableError(
            f"SANDBOX_MODE={configured!r} 不是受支持的模式（auto/docker/ast），已拒绝执行代码。"
        )

    if configured == "ast":
        resolved = "ast"  # 显式选择：不探测 Docker（也不受 Docker 状态影响）
    elif _docker_available():
        resolved = "docker"
    else:
        resolved = "unavailable"

    if not _resolve_logged:
        _resolve_logged = True
        if resolved == "unavailable":
            logger.warning(
                "Sandbox mode resolved to unavailable (configured=%s, "
                "docker_available=False); code execution will fail closed. "
                "Set SANDBOX_MODE=ast to allow the in-process AST sandbox, or "
                "make Docker reachable.",
                configured,
            )
        else:
            logger.warning(
                "Sandbox mode resolved: %s (configured=%s)",
                resolved,
                configured,
            )

    if resolved == "unavailable":
        raise SandboxUnavailableError(
            f"Docker 沙箱不可用（SANDBOX_MODE={configured}），已拒绝执行代码。"
            "如需进程内 AST 沙箱，请显式设置 SANDBOX_MODE=ast。"
        )
    return resolved


# ── Sandbox runner ────────────────────────────────────────────────────

# 结构化失败（issue #206 评审 M2）：run_in_docker 的默认契约仍返回字符串
# （workflow 代码节点直接消费），但 "Error: ..." 字符串经 registry 会被包成
# success=True。execute_python 因此用 raise_on_error=True 取结构化异常，再转
# ToolResult.fail——Docker 超时/启动失败不再伪装成成功。


class DockerSandboxError(RuntimeError):
    """Docker execution failed. ``code`` is a ToolErrorType-compatible code."""

    code = "unknown"

    def __init__(self, message: str, *, legacy_text: str | None = None):
        super().__init__(message)
        self.legacy_text = legacy_text if legacy_text is not None else message


class DockerSandboxTimeout(DockerSandboxError):
    code = "timeout"


class DockerSandboxUnavailable(DockerSandboxError):
    code = "sandbox_unavailable"


def sandbox_user_spec() -> str:
    """Docker ``--user`` 值：与沙箱文件 owner 一致（Windows 无身份用 65534）。"""
    identity = sandbox_identity_module.sandbox_identity()
    if identity is None:
        return (
            f"{sandbox_identity_module.SANDBOX_FALLBACK_UID}:"
            f"{sandbox_identity_module.SANDBOX_FALLBACK_GID}"
        )
    return f"{identity[0]}:{identity[1]}"


def _prepare_script_permissions(script_path: str) -> None:
    """把用户脚本设为 sandbox 身份的 owner-only；失败则拒绝执行。

    非 root 部署由当前进程拥有脚本（无需 chown）；root 部署 chown 到 65534。
    绝不回退到 world-readable。
    """
    import os

    identity = sandbox_identity_module.sandbox_identity()
    if identity is None:
        # Windows：Docker 沙箱不可用；保留可删除性（owner-only）。
        try:
            os.chmod(script_path, 0o600)
        except OSError as exc:
            raise DockerSandboxUnavailable(
                "Docker 沙箱不可用：无法设置用户脚本权限",
                legacy_text=(
                    "Error: Docker sandbox unavailable: cannot restrict user script permissions"
                ),
            ) from exc
        return
    target_uid, target_gid = identity
    current_uid = int(os.getuid())
    if current_uid != target_uid:
        try:
            os.chown(script_path, target_uid, target_gid)
        except OSError as exc:
            raise DockerSandboxUnavailable(
                "Docker 沙箱不可用：无法把用户脚本交给沙箱 uid/gid",
                legacy_text=(
                    "Error: Docker sandbox unavailable: cannot chown user script to sandbox uid"
                ),
            ) from exc
    try:
        os.chmod(script_path, 0o400)
    except OSError as exc:
        raise DockerSandboxUnavailable(
            "Docker 沙箱不可用：无法设置用户脚本权限",
            legacy_text=(
                "Error: Docker sandbox unavailable: cannot restrict user script permissions"
            ),
        ) from exc


def _truncate_output(value: str, limit: int) -> str:
    """响应级输出截断（批次六十）：超限保留尾部并附明确标记。

    注意：这是**返回面**上限，不是容器内写盘/内存上限（后者由 cgroups 的
    memory/pids 限制承接）；标记让调用方知道内容不完整，绝不静默截断。
    """
    if limit <= 0:
        return ""
    encoded = value.encode("utf-8")
    if len(encoded) <= limit:
        return value
    marker = "\n...[output truncated]"
    tail = encoded[-max(0, limit - len(marker.encode("utf-8"))) :]
    return tail.decode("utf-8", errors="ignore").lstrip("\n") + marker


async def _kill_named_container(container_name: str) -> None:
    """超时/取消时按容器名杀掉真实容器（只杀 docker CLI 会留下孤儿容器）。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "kill",
            container_name,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=5)
    except Exception as exc:  # noqa: BLE001 — best-effort 清理，不得掩盖原始错误
        logger.warning(
            "Failed to kill sandbox container %s: %s", container_name, type(exc).__name__
        )


async def _read_capped(stream: asyncio.StreamReader | None, cap: int) -> bytes:
    """按上限收集子进程输出，边读边丢弃超额部分（避免 communicate 全量缓冲）。"""
    if stream is None:
        return b""
    kept: list[bytes] = []
    total = 0
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        if total < cap:
            piece = chunk[: cap - total]
            kept.append(piece)
            total += len(piece)
    return b"".join(kept)


async def _execute_in_docker(
    code: str,
    *,
    image: str = _SANDBOX_IMAGE,
    memory_mb: int = 256,
    network: str = "none",
    timeout: int = 30,
    read_only: bool = True,
    workspace_dir: str | None = None,
    workspace_writable: bool = True,
    max_output_bytes: int | None = None,
) -> str:
    """Run code in a container; raise DockerSandboxError on any failure.

    ``workspace_dir`` 是服务层物化好的会话工作区宿主目录（仅该目录被挂载到
    ``/workspace``）；``workspace_writable=False`` 时按只读挂载（AST/只读策略
    的容器路径同样不开放写）。所有权/路径 confine 由调用方在物化前完成。
    """
    with tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".py",
        encoding="utf-8",
        delete=False,
    ) as f:
        f.write(code)
        script_path = f.name

    try:
        # 容器以 sandbox_identity 运行：脚本 owner-only 且归属该 uid；失败 fail-closed。
        _prepare_script_permissions(script_path)
        container_name = f"docmind-sbx-{uuid.uuid4().hex[:12]}"
        cmd = [
            "docker",
            "run",
            "--rm",
            # 命名容器：超时/取消时按名 docker kill，避免只杀 CLI 留下孤儿容器。
            "--name",
            container_name,
            "--network",
            network,
            f"--memory={memory_mb}m",
            "--cpus=1",
            # 批次五十八安全基线：非 root、降权、进程数上限、无新特权。
            "--user",
            sandbox_user_spec(),
            "--cap-drop=ALL",
            "--pids-limit=128",
            "--security-opt=no-new-privileges",
        ]
        if read_only:
            cmd += ["--read-only", "--tmpfs=/tmp:exec,mode=1777"]
        if workspace_dir:
            mode = "rw" if workspace_writable else "ro"
            cmd += [
                "-v",
                f"{workspace_dir}:/workspace:{mode}",
                "--env",
                "DOCMIND_WORKSPACE=/workspace",
                "--workdir",
                "/workspace",
            ]
        cmd += [
            "-v",
            f"{script_path}:/code/user_script.py:ro",
            image,
            "python",
            "-u",
            "/code/user_script.py",
        ]

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except NotImplementedError as e:
            # 评审复核 minor ②：与 AST 路径同一平台限制（Windows SelectorEventLoop
            # 不支持子进程），映射为可操作的结构化失败。
            raise DockerSandboxUnavailable(
                "当前事件循环不支持子进程执行（Windows 下 uvicorn --reload / workers>1 "
                "会使用 SelectorEventLoop）。请以单 worker 方式运行后端（ProactorEventLoop），"
                "或在 Linux/WSL 上运行。",
                legacy_text=(
                    "Error: Docker sandbox unavailable: the event loop does not support "
                    "subprocesses (Windows SelectorEventLoop)"
                ),
            ) from e
        try:
            if max_output_bytes is not None:
                # 有上限时边读边丢弃：绝不把无界输出先全量缓冲进内存。
                # 多读 1 字节用于识别「确实超限」，随后由 _truncate_output 加标记。
                cap = max_output_bytes + 1
                stdout, stderr, _ = await asyncio.wait_for(
                    asyncio.gather(
                        _read_capped(proc.stdout, cap),
                        _read_capped(proc.stderr, cap),
                        proc.wait(),
                    ),
                    timeout=timeout,
                )
            else:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(),
                    timeout=timeout,
                )
        except TimeoutError:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            await _kill_named_container(container_name)
            if proc.returncode is None:
                with contextlib.suppress(BaseException):
                    await asyncio.shield(proc.wait())
            raise DockerSandboxTimeout(
                f"Docker 沙箱执行超时（{timeout}s）",
                legacy_text="Error: code execution timed out in Docker sandbox.",
            ) from None
        except BaseException:
            # 任务取消（客户端断连/关停）或任意异常：docker CLI 与命名容器
            # 都必须被回收（评审 M1 同源）。kill 同步发出，reap 放后台尽力完成。
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            with contextlib.suppress(BaseException):
                await asyncio.shield(_kill_named_container(container_name))
            if proc.returncode is None:
                with contextlib.suppress(BaseException):
                    await asyncio.shield(proc.wait())
            raise

        out = stdout.decode("utf-8", errors="replace").strip()
        err = stderr.decode("utf-8", errors="replace").strip()
        if max_output_bytes is not None:
            out = _truncate_output(out, max_output_bytes)
            err = _truncate_output(err, max_output_bytes)

        if proc.returncode != 0:
            detail = err or out
            raise DockerSandboxError(
                f"Docker 沙箱执行失败（exit {proc.returncode}）：{detail}",
                legacy_text=f"Error (exit {proc.returncode}):\n{detail}",
            )

        return out if out else "(Code executed successfully with no output)"

    except FileNotFoundError as e:
        raise DockerSandboxUnavailable(
            "Docker 不可用：宿主机上未找到 docker 可执行文件",
            legacy_text="Error: Docker not found — install Docker or switch sandbox_mode=ast",
        ) from e
    except DockerSandboxError:
        raise
    except Exception as e:
        raise DockerSandboxError(
            f"Docker sandbox failure: {type(e).__name__}: {e}",
            legacy_text=f"Error: Docker sandbox failure: {type(e).__name__}: {e}",
        ) from e
    finally:
        Path(script_path).unlink(missing_ok=True)


async def run_in_docker(
    code: str,
    *,
    image: str = _SANDBOX_IMAGE,
    memory_mb: int = 256,
    network: str = "none",
    timeout: int = 30,
    read_only: bool = True,
    raise_on_error: bool = False,
    workspace_dir: str | None = None,
    workspace_writable: bool = True,
    max_output_bytes: int | None = None,
) -> str:
    """Execute Python code in an isolated Docker container.

    Security guarantees:
        - No network access (--network=none)
        - Memory limit enforced by cgroups
        - Read-only rootfs, tmpfs /tmp only
        - No new privileges (cannot escalate via setuid)
        - No host volume mounts
        - 30s hard timeout

    Default contract (``raise_on_error=False``): return stdout on success, or a
    legacy ``"Error: ..."`` string on failure (consumed by workflow code nodes).
    ``raise_on_error=True`` raises :class:`DockerSandboxError` instead, so
    callers that need structured failures (execute_python) do not have error
    text wrapped as success by the tool registry.
    """
    try:
        return await _execute_in_docker(
            code,
            image=image,
            memory_mb=memory_mb,
            network=network,
            timeout=timeout,
            read_only=read_only,
            workspace_dir=workspace_dir,
            workspace_writable=workspace_writable,
            max_output_bytes=max_output_bytes,
        )
    except DockerSandboxError as e:
        if raise_on_error:
            raise
        return e.legacy_text
