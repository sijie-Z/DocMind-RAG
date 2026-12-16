"""工作流触发器服务（批次七十二）。

职责：
- Webhook 凭据的签发/轮换（明文仅返回一次；库内只存哈希 + 密文）；
- HMAC 验签（timestamp + body，5 分钟窗口）与防重放指纹；
- JSON 输入映射；
- 触发器执行（固定版本或 latest，配额、时间预算、重试由调度器负责）；
- 工作流停用/删除时的触发器联动停用。

时间口径：库内 naive UTC；cron 按 trigger.timezone 墙钟解释（复用
``app/services/scheduler/cron.py`` 的已验证实现）。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.time_utils import utcnow
from app.exceptions import AuthenticationError, PayloadTooLargeError, ValidationError
from app.models.organization import user_organization
from app.models.user import User
from app.models.workflow import Workflow, WorkflowExecution
from app.models.workflow_trigger import WorkflowTrigger, WorkflowTriggerRun
from app.schemas.workflow import WorkflowConfig
from app.services.scheduler.cron import CronError, load_timezone, next_fire, parse_cron
from app.services.workflow_provenance import (
    TRIGGER_CREATOR_MARKER,
    TRIGGER_ID_MARKER,
    TRIGGER_TEST_MARKER,
    strip_reserved_input_keys,
)
from app.services.workflow_run_service import (
    is_jsonable,
    record_node_run_on_session,
    session_factory_for,
)
from app.services.workflow_version_service import get_version_by_id, resolve_execution_version

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "wht_"
SECRET_PREFIX = "whs_"
SIGNATURE_HEADER = "x-docmind-signature"
TIMESTAMP_HEADER = "x-docmind-timestamp"
# 兼容既有客户端/生态的等价头名（值语义相同：Unix 秒 + HMAC 十六进制）。
_SIGNATURE_HEADER_ALIASES = (
    SIGNATURE_HEADER,
    "x-workflow-signature",
    "x-signature",
    "x-hub-signature-256",
)
_TIMESTAMP_HEADER_ALIASES = (
    TIMESTAMP_HEADER,
    "x-workflow-timestamp",
    "x-timestamp",
)
SIGNATURE_SCHEME = "sha256="

_fernet_cache: dict[str, Fernet] = {}


# ── 凭据 ────────────────────────────────────────────────────────────


def _fernet() -> Fernet:
    """Webhook secret 加密器：独立域分离派生（与 MFA/SMTP 密钥互不复用）。"""
    digest = hashlib.sha256(
        f"docmind:workflow-trigger:{getattr(settings, 'SECRET_KEY', '')}".encode()
    ).digest()
    key = base64.urlsafe_b64encode(digest).decode("ascii")
    cached = _fernet_cache.get(key)
    if cached is not None:
        return cached
    fernet = Fernet(key.encode("utf-8"))
    _fernet_cache[key] = fernet
    return fernet


def encrypt_secret(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(ciphertext: str) -> str:
    """解密失败（密钥轮换/密文损坏）按认证失败处理，绝不当明文用。"""
    try:
        return _fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeError) as exc:
        raise AuthenticationError("签名无效") from exc


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def issue_webhook_credentials() -> dict[str, str]:
    """生成一对新凭据；返回值含明文，只能出现在创建/轮换响应里。"""
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    secret = SECRET_PREFIX + secrets.token_urlsafe(32)
    return {
        "token": token,
        "secret": secret,
        "token_hash": sha256_hex(token),
        "token_hint": token[:12],
        "secret_hash": sha256_hex(secret),
        "secret_encrypted": encrypt_secret(secret),
    }


def _utcnow() -> datetime:
    """可注入时钟锚点（测试冻结时间，避免窗口边界 ±1s 抖动）。"""
    return datetime.now(UTC)


def build_signature(secret: str, timestamp: str, body: bytes) -> str:
    """``sha256=<hex(HMAC-SHA256(secret, timestamp + "." + body))>``。"""
    mac = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode() + body, hashlib.sha256)
    return SIGNATURE_SCHEME + mac.hexdigest()


def verify_webhook_signature(
    trigger: WorkflowTrigger,
    raw_body: bytes,
    headers: Any,
    *,
    now: datetime | None = None,
) -> str:
    """校验时间戳窗口与 HMAC；返回防重放指纹（replay_key）。

    失败一律抛 ``AuthenticationError``（401），不区分缺失/过期/错误，避免
    向调用方泄露时序或配置细节。
    """
    lower = {str(key).lower(): value for key, value in dict(headers).items()}
    timestamp_raw = next(
        (lower[name] for name in _TIMESTAMP_HEADER_ALIASES if lower.get(name)), None
    )
    signature_raw = next(
        (lower[name] for name in _SIGNATURE_HEADER_ALIASES if lower.get(name)), None
    )
    if not timestamp_raw or not signature_raw:
        raise AuthenticationError("签名无效")
    try:
        timestamp = int(str(timestamp_raw).strip())
    except (TypeError, ValueError) as exc:
        raise AuthenticationError("签名无效") from exc

    current = int((now or _utcnow()).timestamp())
    tolerance = max(1, int(settings.WORKFLOW_HOOK_TIMESTAMP_TOLERANCE_SECONDS))
    if abs(current - timestamp) > tolerance:
        raise AuthenticationError("签名无效")

    if trigger.secret_encrypted is None:
        raise AuthenticationError("签名无效")
    secret = decrypt_secret(trigger.secret_encrypted)
    # 兼容两种等价拼接：``timestamp + "." + body``（本仓出站约定）与
    # ``timestamp + body``。两者都绑定时间戳与原始 body，不降低安全性。
    mac_dot = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode() + raw_body, hashlib.sha256)
    mac_plain = hmac.new(secret.encode("utf-8"), str(timestamp).encode() + raw_body, hashlib.sha256)
    provided = str(signature_raw).strip()
    candidates = {
        SIGNATURE_SCHEME + mac_dot.hexdigest(): mac_dot.hexdigest(),
        SIGNATURE_SCHEME + mac_plain.hexdigest(): mac_plain.hexdigest(),
    }
    matched_hex = candidates.get(provided)
    if matched_hex is None and not provided.startswith(SIGNATURE_SCHEME):
        matched_hex = candidates.get(SIGNATURE_SCHEME + provided)
    if matched_hex is None:
        raise AuthenticationError("签名无效")

    # 防重放指纹必须是**规范形**，与客户端签名方案/编码无关：只绑定
    # (trigger, timestamp, 原始 body)。否则同一请求换一种等价签名方案
    # （``timestamp.body`` ↔ ``timestampbody``、裸 hex ↔ sha256=）即可绕过
    # 唯一键重放。
    return hashlib.sha256(
        f"workflow-hook:{trigger.id}:{timestamp}:".encode() + raw_body
    ).hexdigest()


async def read_body_with_limit(request: Any, limit: int) -> bytes:
    """同入站 webhook：先看 Content-Length，再逐块累计（不信任头部声明）。"""
    raw_length = request.headers.get("content-length")
    if raw_length is not None:
        try:
            declared = int(raw_length)
        except (TypeError, ValueError):
            declared = None
        if declared is not None and declared > limit:
            raise PayloadTooLargeError(detail={"max_body_bytes": limit, "received_bytes": declared})
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise PayloadTooLargeError(detail={"max_body_bytes": limit, "received_bytes": total})
        chunks.append(chunk)
    return b"".join(chunks)


# ── 调度规格 / 输入映射 ──────────────────────────────────────────────


def validate_schedule(cron: str, timezone_name: str, *, after: datetime | None = None) -> datetime:
    """解析 cron + 时区并计算下一次触发（naive UTC）；非法抛 ValidationError。"""
    try:
        parse_cron(cron)
        load_timezone(timezone_name)
        base = after or utcnow()
        if base.tzinfo is None:
            aware_after = base.replace(tzinfo=UTC)
        else:
            aware_after = base.astimezone(UTC)
        return next_fire(cron, aware_after, timezone_name).replace(tzinfo=None)
    except CronError as exc:
        raise ValidationError(detail=str(exc)) from exc


def next_run_after(cron: str, timezone_name: str, base: datetime) -> datetime | None:
    """从 base（naive UTC）之后找下一个 cron 时刻；运行期数据异常返回 None。"""
    try:
        return next_fire(cron, base.replace(tzinfo=UTC), timezone_name).replace(tzinfo=None)
    except CronError:
        return None


def resolve_dot_path(payload: Any, path: str) -> Any:
    """按 ``a.b.0.c`` 解析 JSON 点路径；缺失返回 None（不抛错）。"""
    current = payload
    for part in path.split("."):
        if isinstance(current, dict):
            if part not in current:
                return None
            current = current[part]
        elif isinstance(current, list):
            if not part.isdigit():
                return None
            index = int(part)
            if index < 0 or index >= len(current):
                return None
            current = current[index]
        else:
            return None
    return current


def apply_input_mapping(payload: Any, mapping: dict[str, str] | None) -> dict[str, Any]:
    """把 Webhook JSON 载荷映射为工作流 input。

    - ``mapping`` 为空/None：字典载荷原样作为 input；其它 JSON 包装为
      ``{"data": payload}``（历史/简单客户端兼容）；
    - 有映射：按 ``{输入键: 点路径}`` 生成新字典，缺路径落 None（显式可见）。
    """
    if mapping:
        return {key: resolve_dot_path(payload, path) for key, path in mapping.items()}
    if isinstance(payload, dict):
        return payload
    return {"data": payload}


def _workspace_session_from_input(input_data: Any) -> str | None:
    """代码节点工作区会话 id：只接受原始 id；归属由引擎挂载前校验。"""
    if not isinstance(input_data, dict):
        return None
    raw = input_data.get("session_id") or input_data.get("conversation_id")
    if isinstance(raw, str) and raw and len(raw) <= 36 and not raw.startswith("session:"):
        return raw
    return None


def _iter_string_values(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_string_values(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _iter_string_values(item)


def redact_sensitive_text(text: str | None, *payloads: Any) -> str | None:
    """错误摘要脱敏：触发输入（webhook 映射后的值）若被节点错误原样回显，
    一律替换为 ``[redacted]``。宁可少一段排障细节，也不把正文写进运行记录。"""
    if not text:
        return text
    redacted = text
    for payload in payloads:
        for value in _iter_string_values(payload):
            if len(value) >= 4 and value in redacted:
                redacted = redacted.replace(value, "[redacted]")
    return redacted


# ── 执行 ────────────────────────────────────────────────────────────


@dataclass
class TriggerExecutionOutcome:
    """一次触发器执行的终态（失败必带原因，不伪装成功）。"""

    status: str  # success / failed / paused / cancelled / quota_exceeded
    execution_id: int | None = None
    error: str | None = None


async def _resolve_trigger_version(db: AsyncSession, trigger: WorkflowTrigger):
    """固定版本优先（校验归属）；否则 published → current。"""
    if trigger.workflow_version_id is not None:
        return await get_version_by_id(db, trigger.workflow_id, trigger.workflow_version_id)
    workflow = await db.get(Workflow, trigger.workflow_id)
    if workflow is None:
        return None
    return await resolve_execution_version(db, workflow)


async def _finalize_execution(
    factory: async_sessionmaker[AsyncSession],
    execution_id: int,
    *,
    status: str,
    error: str | None,
    output: Any = None,
    node_results: Any = None,
    checkpoint: Any = None,
    resume_token: str | None = None,
    expected_lease_token: str | None = None,
) -> None:
    """条件写终态；``expected_lease_token`` 绑定本 worker 的租约（批次八十二）。

    租约过期被 resume 接管后，旧触发执行引擎的迟到终态写入 rowcount=0——
    只保留新执行的真实状态。
    """
    values: dict[str, Any] = {
        "status": status,
        "error_message": error,
        "completed_at": utcnow() if status != "paused" else None,
        "resume_token": resume_token,
    }
    if output is not None:
        values["output_data"] = output
    if node_results is not None:
        values["node_results"] = node_results
    if checkpoint is not None:
        values["checkpoint_json"] = checkpoint
        values["checkpoint_version"] = 1
    async with factory() as db:
        stmt = update(WorkflowExecution).where(
            WorkflowExecution.id == execution_id,
            WorkflowExecution.status.in_(("pending", "running", "paused")),
        )
        if expected_lease_token is None:
            stmt = stmt.where(WorkflowExecution.resume_token.is_(None))
        else:
            stmt = stmt.where(WorkflowExecution.resume_token == expected_lease_token)
        await db.execute(stmt.values(**values))
        await db.commit()


async def _claim_execution_start(
    factory: async_sessionmaker[AsyncSession],
    execution_id: int,
    *,
    workflow_id: int,
    lease_token: str,
) -> str | None:
    """CAS pending -> running；返回 None 表示领取成功，否则返回当前状态。

    批次八十复审：执行记录创建后、首跑租约落地前可能已被人工取消/拒绝。
    无条件 UPDATE 会把 cancelled 覆盖回 running 并继续执行副作用。
    """
    async with factory() as db:
        result = await db.execute(
            update(WorkflowExecution)
            .where(
                WorkflowExecution.id == execution_id,
                WorkflowExecution.status == "pending",
            )
            .values(
                status="running",
                started_at=utcnow(),
                resume_token=lease_token,
                checkpoint_json={
                    "status": "running",
                    "workflow_id": workflow_id,
                    "saved_at": datetime.now(UTC).isoformat(),
                },
            )
        )
        await db.commit()
        if result.rowcount:
            return None
        current_status = (
            await db.execute(
                select(WorkflowExecution.status).where(WorkflowExecution.id == execution_id)
            )
        ).scalar_one_or_none()
        return str(current_status) if current_status is not None else "missing"


def _execution_callbacks(
    factory: async_sessionmaker[AsyncSession],
    *,
    execution_id: int,
    workflow_id: int,
    lease_token: str,
) -> tuple[Any, Any, Any]:
    """触发执行的 checkpoint / node-run / heartbeat 回调（租约 fence）。

    批次八十二：heartbeat 使用原子条件 UPDATE（id + status + lease token），
    读写之间的接管会让 rowcount=0；node-run 先验租约再写，旧引擎不得为新
    租约追加节点运行行。抽成模块级函数便于直接做 TOCTOU 变异测试。
    """

    async def checkpoint_cb(checkpoint: dict[str, Any]) -> None:
        if not is_jsonable(checkpoint):
            return
        async with factory() as s:
            await s.execute(
                update(WorkflowExecution)
                .where(
                    WorkflowExecution.id == execution_id,
                    WorkflowExecution.resume_token == lease_token,
                )
                .values(checkpoint_json=checkpoint, checkpoint_version=1)
            )
            await s.commit()

    async def node_run_cb(payload: dict[str, Any]) -> None:
        merged = dict(payload)
        merged["execution_id"] = execution_id
        merged["workflow_id"] = workflow_id
        async with factory() as s:
            # 原子条件插入（lease token 与插入同一条 SQL）：无先读后写窗口。
            await record_node_run_on_session(s, merged, lease_token=lease_token)

    async def heartbeat_cb() -> None:
        async with factory() as s:
            row = await s.get(WorkflowExecution, execution_id)
            if row is None or row.status != "running":
                return
            if row.resume_token != lease_token:
                return
            checkpoint = dict(row.checkpoint_json) if isinstance(row.checkpoint_json, dict) else {}
            checkpoint["saved_at"] = datetime.now(UTC).isoformat()
            await s.execute(
                update(WorkflowExecution)
                .where(
                    WorkflowExecution.id == execution_id,
                    WorkflowExecution.status == "running",
                    WorkflowExecution.resume_token == lease_token,
                )
                .values(checkpoint_json=checkpoint)
            )
            await s.commit()

    return checkpoint_cb, node_run_cb, heartbeat_cb


async def _record_usage(
    engine: Any, factory: async_sessionmaker[AsyncSession], *, org_id: int | None, user_id: int
) -> None:
    """LLM 用量入账（失败只告警，不影响执行结果）。"""
    try:
        node_results = engine.get_node_results()
    except Exception:  # noqa: BLE001 — 记账旁路
        return
    totals: dict[str, list[int]] = {}
    for result in node_results:
        if not str(getattr(result, "node_type", "")).startswith("llm_"):
            continue
        tokens_in = getattr(result, "tokens_in", None)
        tokens_out = getattr(result, "tokens_out", None)
        if type(tokens_in) is not int:
            tokens_in = 0
        if type(tokens_out) is not int:
            tokens_out = 0
        if tokens_in <= 0 and tokens_out <= 0:
            continue
        model = getattr(result, "model", None)
        model = model if isinstance(model, str) and model else "unknown"
        bucket = totals.setdefault(model, [0, 0])
        bucket[0] += tokens_in
        bucket[1] += tokens_out
    if not totals:
        return
    try:
        from app.api.v1.endpoints.token_usage import record_token_usage

        async with factory() as db:
            for model, (tokens_in, tokens_out) in totals.items():
                await record_token_usage(
                    db=db,
                    user_id=user_id,
                    organization_id=org_id,
                    model=model,
                    source="workflow",
                    input_tokens=tokens_in,
                    output_tokens=tokens_out,
                    feature="workflow",
                )
    except Exception:  # noqa: BLE001
        logger.warning("触发器工作流 token 记账失败（不影响执行结果）")


async def execute_trigger(
    trigger_id: int,
    *,
    input_data: dict[str, Any],
    is_test: bool = False,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    trigger_run_id: int | None = None,
) -> TriggerExecutionOutcome:
    """执行一次触发器（同步等待工作流结束；调度器/Webhook/测试共用）。

    - 触发前复查 enabled / 工作流 active / 组织一致 / 固定版本存在；
    - 配额检查在建执行记录之前（QuotaExceededError 原样上抛，API → 429）；
    - 执行结果如实落 ``workflow_executions``（paused 保留 checkpoint 与恢复令牌）；
    - ``trigger_run_id``：若调用方已建好运行记录，执行记录创建时立即回填
      ``workflow_trigger_runs.execution_id``——H-04 的可见性判定从运行第一
      毫秒就生效，不给工作流作者留「运行尚未关联」的读取窗口。
    """
    factory = session_factory or AsyncSessionLocal
    try:
        async with factory() as db:
            trigger = await db.get(WorkflowTrigger, trigger_id)
            if trigger is None:
                return TriggerExecutionOutcome("failed", error="触发器不存在")
            if not trigger.enabled and not is_test:
                return TriggerExecutionOutcome("failed", error="触发器已停用")
            workflow = await db.get(Workflow, trigger.workflow_id)
            if workflow is None or not workflow.is_active:
                return TriggerExecutionOutcome("failed", error="工作流不存在或已停用")
            if workflow.organization_id != trigger.organization_id:
                return TriggerExecutionOutcome("failed", error="触发器与工作流组织不一致")

            version = await _resolve_trigger_version(db, trigger)
            if trigger.workflow_version_id is not None and version is None:
                return TriggerExecutionOutcome("failed", error="触发器绑定的工作流版本不存在")
            flow_data = version.flow_data if version is not None else workflow.flow_data
            if not flow_data:
                return TriggerExecutionOutcome("failed", error="工作流配置为空")
            try:
                config = WorkflowConfig(**flow_data)
            except Exception as exc:  # noqa: BLE001 — 快照非法是确定性失败
                return TriggerExecutionOutcome("failed", error=f"工作流配置非法: {exc}")

            creator = await db.get(User, trigger.created_by)
            # 自动化创建者被停用/软删后立即 fail-closed，与 scheduled_tasks
            # 的生命周期语义一致（扫描过滤 + 触发点复查）。
            if creator is None or not creator.is_active:
                return TriggerExecutionOutcome("failed", error="触发器创建者已停用")

            # 批次七十五 H-04：自动化以**工作流所有者**身份执行，而不是触发器
            # 创建者。管理员为成员工作流挂触发器时，创建者 ACL（可能包含管理员
            # 私有文档/子流程）不应被带进他人编写的图；工作流作者能读到执行
            # 记录，若以管理员身份运行即构成同组织 confused deputy。
            owner_id = workflow.created_by
            owner = await db.get(User, owner_id) if owner_id is not None else None
            if owner is None or not owner.is_active:
                return TriggerExecutionOutcome("failed", error="工作流所有者已停用")
            # 所有者必须仍属于触发器所在组织（成员关系或主组织一致），
            # 否则以「已离组用户」的残留 ACL 执行同样不成立。
            membership = await db.execute(
                select(user_organization.c.user_id).where(
                    user_organization.c.user_id == owner.id,
                    user_organization.c.organization_id == trigger.organization_id,
                )
            )
            if membership.first() is None and owner.organization_id != trigger.organization_id:
                return TriggerExecutionOutcome("failed", error="工作流所有者已不在该组织")

            from app.services.organization_settings_service import organization_settings_service

            # 自动化消费组织资源，按组织配额硬停；刻意不传 user（超管旁路
            # 只适用于人工交互请求，不应让触发器绕过租户预算）。
            await organization_settings_service.ensure_monthly_quota(
                db, trigger.organization_id, user=None
            )

            # V4-H1：先剥离调用方/映射携带的保留键，再写入服务端拥有的标记。
            raw_input = input_data if isinstance(input_data, dict) else {}
            execution_payload = dict(strip_reserved_input_keys(raw_input))
            # 持久归属标记：运行记录可能被删除/重试覆盖，可见性不能依赖它。
            execution_payload[TRIGGER_ID_MARKER] = trigger.id
            execution_payload[TRIGGER_CREATOR_MARKER] = trigger.created_by
            if is_test:
                execution_payload[TRIGGER_TEST_MARKER] = True
            execution = WorkflowExecution(
                workflow_id=trigger.workflow_id,
                workflow_version_id=version.id if version is not None else None,
                organization_id=trigger.organization_id,
                executed_by=owner.id,
                status="pending",
                input_data=execution_payload,
            )
            db.add(execution)
            await db.flush()
            execution_id = execution.id
            if trigger_run_id is not None:
                # 与执行记录同一事务回填运行关联：可见性判定从第一毫秒生效。
                await db.execute(
                    update(WorkflowTriggerRun)
                    .where(
                        WorkflowTriggerRun.id == int(trigger_run_id),
                        WorkflowTriggerRun.trigger_id == trigger.id,
                        WorkflowTriggerRun.execution_id.is_(None),
                    )
                    .values(execution_id=execution_id)
                )
            await db.commit()
            await db.refresh(execution)
            org_id = trigger.organization_id
            user_id = owner.id
            workflow_id = trigger.workflow_id
            factory = session_factory_for(db) if session_factory is None else factory
    except Exception:  # noqa: BLE001 — QuotaExceededError 等原样上抛
        raise

    async def _quota_check() -> None:
        from app.services.organization_settings_service import organization_settings_service

        async with factory() as qdb:
            await organization_settings_service.ensure_monthly_quota(qdb, org_id, user=None)

    # 首跑租约：暂停/恢复端点按既有语义识别 running 租约。批次八十二：回调与
    # 终态写入都绑定本 token，租约过期被 resume 接管后旧引擎不能再写。
    lease_token = f"lease:{secrets.token_urlsafe(16)}"
    checkpoint_cb, node_run_cb, heartbeat_cb = _execution_callbacks(
        factory,
        execution_id=execution_id,
        workflow_id=workflow_id,
        lease_token=lease_token,
    )

    async def cancel_check() -> bool:
        """取消/拒绝后尽快停止执行（与手动执行同一 cancel check 语义）。

        契约（批次八十）：返回 ``True`` 表示已取消。引擎两种契约都支持——
        手动路径抛 ``WorkflowCancelledError``，触发器路径返回 bool；引擎在
        每个超步前检查，返回 True 即抛取消错误并在 result 中给出
        ``status=cancelled``。
        """
        async with factory() as s:
            status = (
                await s.execute(
                    select(WorkflowExecution.status).where(WorkflowExecution.id == execution_id)
                )
            ).scalar_one_or_none()
        return status in {"cancelled", "rejected"}

    # 首跑租约已在上方生成（回调需要绑定同一 token）。
    start_status = await _claim_execution_start(
        factory,
        execution_id,
        workflow_id=workflow_id,
        lease_token=lease_token,
    )
    if start_status is not None:
        if start_status in {"cancelled", "rejected"}:
            return TriggerExecutionOutcome(
                "cancelled",
                execution_id,
                error="执行在启动前已被取消",
            )
        return TriggerExecutionOutcome(
            "failed",
            execution_id,
            error=f"执行状态不可启动（{start_status}）",
        )

    from app.services.workflow_engine import WorkflowEngine

    engine = WorkflowEngine(
        config,
        organization_id=org_id,
        user_id=user_id,
        session_id=_workspace_session_from_input(input_data),
        workflow_id=workflow_id,
        execution_id=execution_id,
        quota_check=_quota_check,
        checkpoint_callback=checkpoint_cb,
        node_run_callback=node_run_cb,
        cancel_check=cancel_check,
        # 批次八十 P1：知识库节点独立引用核验使用短会话（运行期间不占连接）。
        citation_session_factory=factory,
    )
    if hasattr(engine, "set_heartbeat_callback"):
        engine.set_heartbeat_callback(heartbeat_cb)

    # 子流程 runner 与手动执行同一套权限/版本/预算/取消语义（批次七十二复审）。
    # 批次七十七 P1：只在加载执行主体时开一个短会话，随后立即释放；runner 使用
    # ``factory`` 按需开短会话——工作流运行期间不再长期占用池化连接。
    from app.api.v1.endpoints.workflow import _make_subworkflow_runner

    try:
        async with factory() as user_db:
            subworkflow_user = await user_db.get(User, user_id)
        engine.set_subworkflow_runner(
            _make_subworkflow_runner(
                factory,
                current_user=subworkflow_user,
                effective_org_id=org_id,
                lock=asyncio.Lock(),
            )
        )
    except Exception:  # noqa: BLE001 — 接线失败按执行失败收口，避免运行无 runner 的引擎
        error_text = "子流程执行器接线失败"
        await _finalize_execution(
            factory,
            execution_id,
            status="failed",
            error=error_text,
            resume_token=None,
            expected_lease_token=lease_token,
        )
        return TriggerExecutionOutcome("failed", execution_id, error=error_text)

    timeout = max(1, int(settings.WORKFLOW_TRIGGER_MAX_RUNTIME_SECONDS))
    try:
        result = await asyncio.wait_for(engine.execute(dict(input_data or {})), timeout=timeout)
    except TimeoutError:
        await _finalize_execution(
            factory,
            execution_id,
            status="failed",
            error=f"触发执行超时（>{timeout}s）",
            resume_token=None,
            expected_lease_token=lease_token,
        )
        return TriggerExecutionOutcome("failed", execution_id, error=f"触发执行超时（>{timeout}s）")
    except asyncio.CancelledError:
        await _finalize_execution(
            factory,
            execution_id,
            status="cancelled",
            error="触发执行被取消",
            resume_token=None,
            expected_lease_token=lease_token,
        )
        raise
    except Exception as exc:  # noqa: BLE001 — 终态必须如实落库
        error_text = (
            redact_sensitive_text(f"{type(exc).__name__}: {exc}", input_data) or "工作流执行失败"
        )
        await _finalize_execution(
            factory,
            execution_id,
            status="failed",
            error=error_text,
            resume_token=None,
            expected_lease_token=lease_token,
        )
        return TriggerExecutionOutcome("failed", execution_id, error=error_text)
    finally:
        await _record_usage(engine, factory, org_id=org_id, user_id=user_id)

    try:
        node_results_payload = [r.model_dump(mode="json") for r in engine.get_node_results()]
    except Exception:  # noqa: BLE001
        node_results_payload = None

    status = result.get("status")
    if status == "paused":
        await _finalize_execution(
            factory,
            execution_id,
            status="paused",
            error=None,
            output=result,
            node_results=node_results_payload,
            checkpoint=getattr(engine, "last_checkpoint", None),
            resume_token=result.get("resume_token"),
            expected_lease_token=lease_token,
        )
        return TriggerExecutionOutcome("paused", execution_id, error=None)

    if status == "cancelled":
        cancelled_error = redact_sensitive_text(result.get("error"), input_data)
        await _finalize_execution(
            factory,
            execution_id,
            status="cancelled",
            error=cancelled_error,
            output=result,
            node_results=node_results_payload,
            resume_token=None,
            expected_lease_token=lease_token,
        )
        return TriggerExecutionOutcome("cancelled", execution_id, error=cancelled_error)

    success = result.get("success") is not False
    final_status = "completed" if success else "failed"
    error = (
        None
        if success
        else redact_sensitive_text(result.get("error") or "工作流节点执行失败", input_data)
    )
    await _finalize_execution(
        factory,
        execution_id,
        status=final_status,
        error=error,
        output=result,
        node_results=node_results_payload,
        resume_token=None,
        expected_lease_token=lease_token,
    )
    return TriggerExecutionOutcome("success" if success else "failed", execution_id, error=error)


_EXECUTION_TO_TRIGGER_STATUS = {
    "completed": "success",
    "failed": "failed",
    "rejected": "failed",
    "timed_out": "failed",
    "cancelled": "cancelled",
    "paused": "paused",
}


async def sync_trigger_run_status(
    db: AsyncSession,
    execution_id: int,
    execution_status: str,
    *,
    error: str | None = None,
) -> int | None:
    """把 HITL resume/reject/cancel 的执行终态同步回触发器运行记录。

    触发器执行进入 paused 后，人工操作只更新 ``workflow_executions``；没有
    这个反向联动，``workflow_trigger_runs`` 会永远停在 paused、并发槽也
    按 paused 显示。返回同步的 trigger_run id（无关联返回 None）。
    """
    run = (
        await db.execute(
            select(WorkflowTriggerRun)
            .where(WorkflowTriggerRun.execution_id == execution_id)
            .order_by(WorkflowTriggerRun.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if run is None:
        return None
    run_status = _EXECUTION_TO_TRIGGER_STATUS.get(execution_status)
    if run_status is None:
        return None
    run.status = run_status
    run.finished_at = None if run_status == "paused" else utcnow()
    if error:
        run.error = error[:2000]
    trigger = await db.get(WorkflowTrigger, run.trigger_id)
    if trigger is not None:
        trigger.last_status = run_status
    await db.commit()
    return run.id


async def disable_triggers_for_workflow(
    db: AsyncSession, workflow_id: int, *, reason: str = "workflow_disabled"
) -> int:
    """工作流停用/删除联动：停用其全部启用触发器（幂等）。"""
    result = await db.execute(
        select(WorkflowTrigger).where(
            WorkflowTrigger.workflow_id == workflow_id,
            WorkflowTrigger.enabled.is_(True),
        )
    )
    triggers = list(result.scalars().all())
    for trigger in triggers:
        trigger.enabled = False
        trigger.next_run_at = None
        trigger.last_status = "auto_disabled"
    if triggers:
        await db.commit()
        logger.info(
            "工作流 %s 停用，联动停用 %s 个触发器（%s）", workflow_id, len(triggers), reason
        )
    return len(triggers)


async def disable_triggers_for_creator(
    db: AsyncSession,
    user_id: int,
    *,
    organization_id: int | None = None,
    reason: str = "creator_offboarded",
) -> int:
    """创建者离组/停用联动：停用其创建的启用触发器（批次七十五 M-12）。

    - ``organization_id`` 非空：只处理该组织内的触发器（成员被移出组织）；
    - 为空：处理该用户全部触发器（账号停用/删除）。

    不负责 commit，由调用方事务管理；调度器对账仍会兜底（双保险）。
    """
    stmt = select(WorkflowTrigger).where(
        WorkflowTrigger.created_by == int(user_id),
        WorkflowTrigger.enabled.is_(True),
    )
    if organization_id is not None:
        stmt = stmt.where(WorkflowTrigger.organization_id == int(organization_id))
    triggers = list((await db.execute(stmt)).scalars().all())
    for trigger in triggers:
        trigger.enabled = False
        trigger.next_run_at = None
        trigger.last_status = "auto_disabled"
    if triggers:
        logger.info("用户 %s 离组/停用，联动停用 %s 个触发器（%s）", user_id, len(triggers), reason)
    return len(triggers)


__all__ = [
    "SIGNATURE_HEADER",
    "TIMESTAMP_HEADER",
    "TOKEN_PREFIX",
    "TriggerExecutionOutcome",
    "apply_input_mapping",
    "build_signature",
    "decrypt_secret",
    "disable_triggers_for_workflow",
    "encrypt_secret",
    "execute_trigger",
    "issue_webhook_credentials",
    "next_run_after",
    "read_body_with_limit",
    "resolve_dot_path",
    "sha256_hex",
    "validate_schedule",
    "verify_webhook_signature",
]
