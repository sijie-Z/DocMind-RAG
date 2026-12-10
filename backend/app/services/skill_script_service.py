"""技能脚本执行（批次六十 D）——仅 Docker 沙箱，失败即关闭。

执行前置条件（全部满足才执行）：

1. 组织 ``skill_scripts_enabled`` 显式为 True（默认关闭）；
2. 版本已批准（approved）且 payload/脚本哈希复验通过；
3. ``resolve_sandbox_mode()`` 解析为 **docker**；``ast``（进程内）与 Docker
   不可用一律拒绝——脚本绝不在宿主进程内执行，也不降级到 AST；
4. 执行参数固定：network=none、只读 rootfs、非 root、cap-drop=ALL、
   pids/mem/cpu 上限、硬超时、输出截断；不挂载任何宿主工作区。

审计（端点层写）只含 skill/version/entry/sha256/耗时/退出码/是否截断，
**不含脚本内容、输出正文或任何密钥**。
"""

from __future__ import annotations

import logging
import time
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.tools.docker_sandbox import (
    DockerSandboxError,
    DockerSandboxTimeout,
    SandboxUnavailableError,
    resolve_sandbox_mode,
    run_in_docker,
)
from app.core.config import settings
from app.exceptions import (
    ConflictError,
    ExternalServiceError,
    ServiceUnavailableError,
    ValidationError,
)
from app.services import org_skill_service as skill_service
from app.services.organization_settings_service import organization_settings_service

logger = logging.getLogger(__name__)

MAX_SCRIPT_OUTPUT_BYTES = 32 * 1024
SCRIPT_TIMEOUT_SECONDS = 10
SCRIPT_MEMORY_MB = 128
SCRIPT_REVIEW_APPROVED = "approved"


async def execute_skill_script(
    session: AsyncSession,
    *,
    organization_id: int,
    skill_id: str,
    version_no: int,
    timeout_seconds: int = SCRIPT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """执行已批准版本的脚本；返回输出与元数据（失败抛结构化错误）。"""
    if not await organization_settings_service.skill_scripts_enabled(session, organization_id):
        raise ValidationError(
            "组织未开启技能脚本（skill_scripts_enabled）",
            error_code="SKILL_SCRIPTS_DISABLED",
        )
    skill, version, _ = await skill_service.load_version(
        session,
        organization_id=organization_id,
        skill_id=skill_id,
        version_no=version_no,
    )
    if version.review_status != SCRIPT_REVIEW_APPROVED:
        raise ConflictError(
            "只能执行已批准版本的脚本", error_code="SKILL_SCRIPT_VERSION_NOT_APPROVED"
        )
    if version.script_entry is None or version.script_source is None:
        raise ValidationError("该版本没有脚本", error_code="SKILL_SCRIPT_MISSING")

    try:
        mode = resolve_sandbox_mode()
    except SandboxUnavailableError as exc:
        raise ServiceUnavailableError(
            "Docker 沙箱不可用，脚本执行已拒绝（不降级到宿主）",
            error_code="SKILL_SCRIPT_SANDBOX_UNAVAILABLE",
        ) from exc
    if mode != "docker":
        # AST = 进程内执行面；技能脚本明确拒绝。
        raise ServiceUnavailableError(
            "当前沙箱模式不支持技能脚本（仅 Docker）",
            error_code="SKILL_SCRIPT_SANDBOX_UNAVAILABLE",
        )

    timeout = max(1, min(int(timeout_seconds), SCRIPT_TIMEOUT_SECONDS))
    started = time.perf_counter()
    try:
        output = await run_in_docker(
            version.script_source,
            image=settings.SANDBOX_DOCKER_IMAGE,
            memory_mb=SCRIPT_MEMORY_MB,
            network="none",
            timeout=timeout,
            read_only=True,
            raise_on_error=True,
            max_output_bytes=MAX_SCRIPT_OUTPUT_BYTES,
        )
    except DockerSandboxTimeout as exc:
        logger.warning(
            "Skill script timed out (skill=%s v%s entry=%s)",
            skill.id,
            version.version_no,
            version.script_entry,
        )
        raise ExternalServiceError("脚本执行超时", error_code="SKILL_SCRIPT_TIMEOUT") from exc
    except DockerSandboxError as exc:
        logger.warning(
            "Skill script failed (skill=%s v%s entry=%s code=%s)",
            skill.id,
            version.version_no,
            version.script_entry,
            exc.code,
        )
        raise ExternalServiceError(
            "脚本执行失败", error_code="SKILL_SCRIPT_EXECUTION_FAILED"
        ) from exc
    duration_ms = int((time.perf_counter() - started) * 1000)
    truncated = "[output truncated]" in output
    return {
        "skill_id": skill.id,
        "version_no": version.version_no,
        "script_entry": version.script_entry,
        "script_sha256": version.script_sha256,
        "exit_code": 0,
        "output": output,
        "truncated": truncated,
        "duration_ms": duration_ms,
        "network": "none",
        "read_only_rootfs": True,
        "non_root": True,
    }


__all__ = [
    "MAX_SCRIPT_OUTPUT_BYTES",
    "SCRIPT_TIMEOUT_SECONDS",
    "execute_skill_script",
]
