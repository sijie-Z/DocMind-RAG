"""Unified exception hierarchy — maps domain errors to HTTP status codes.

Usage:
    raise NotFoundError("文档不存在", resource="document", resource_id="abc123")
    raise AuthenticationError("令牌已过期")
    raise ValidationError("文件大小超出限制", field="file", max_mb=50)
"""

from typing import Any


class AppError(Exception):
    """Base application error. All domain exceptions inherit from this."""

    status_code: int = 500
    error_code: str = "INTERNAL_ERROR"
    message: str = "服务器内部错误"

    def __init__(
        self,
        message: str | None = None,
        *,
        error_code: str | None = None,
        detail: Any = None,
        **kwargs: Any,
    ):
        self.message = message or self.__class__.message
        self.error_code = error_code or self.__class__.error_code
        self.detail = detail
        self.extra = kwargs
        super().__init__(self.message)


# ---- 4xx Client Errors ----


class ValidationError(AppError):
    """400 — request payload or parameter validation failed."""

    status_code = 400
    error_code = "VALIDATION_ERROR"
    message = "请求参数校验失败"


class UnprocessableEntityError(ValidationError):
    """422 — payload shape is valid but a value violates a business limit.

    与 400 ``ValidationError`` 区分：连接器配额/URL 长度/间隔上下限等
    “字段合法但超出运营上限”的场景按批次二十二口径返回 422。继承
    ``ValidationError`` 以便既有 ``except ValidationError`` 调用方仍能捕获。
    """

    status_code = 422
    error_code = "UNPROCESSABLE_ENTITY"
    message = "请求内容无法处理"


class AuthenticationError(AppError):
    """401 — missing or invalid credentials."""

    status_code = 401
    error_code = "AUTHENTICATION_ERROR"
    message = "认证失败"


class TokenExpiredError(AuthenticationError):
    """401 — token has expired."""

    error_code = "TOKEN_EXPIRED"
    message = "令牌已过期，请重新登录"


class TokenBlacklistedError(AuthenticationError):
    """401 — token has been revoked."""

    error_code = "TOKEN_REVOKED"
    message = "令牌已失效，请重新登录"


class AccountLockedError(AuthenticationError):
    """401 — too many failed login attempts."""

    error_code = "ACCOUNT_LOCKED"
    message = "登录尝试次数过多，请稍后再试"


class MFARequiredError(AuthenticationError):
    """401 — password accepted but a second factor is required（批次六十八）。

    与普通认证失败区分：客户端据此展示验证码输入框并重试登录，而不是提示
    「用户名或密码错误」。 ``detail`` 固定包含 ``mfa_required=True``。
    """

    error_code = "MFA_REQUIRED"
    message = "请输入两步验证码"


class MFAEnrollmentRequiredError(AppError):
    """403 — 组织强制 MFA 且当前受限会话尚未完成绑定（批次七十八）。

    与 ``MFARequiredError``（已有 MFA、缺第二因子）区分：本错误表示账号
    只持有受限会话——可以访问 MFA 绑定/状态端点，不能访问任何业务 API。
    客户端据此跳转到强制绑定引导页。``detail`` 固定包含
    ``mfa_enrollment_required=True``。
    """

    status_code = 403
    error_code = "MFA_ENROLLMENT_REQUIRED"
    message = "当前组织要求绑定两步验证，请先完成绑定"


class AuthorizationError(AppError):
    """403 — authenticated but insufficient permissions."""

    status_code = 403
    error_code = "AUTHORIZATION_ERROR"
    message = "权限不足"


class NotFoundError(AppError):
    """404 — requested resource does not exist."""

    status_code = 404
    error_code = "NOT_FOUND"
    message = "资源不存在"


class ConflictError(AppError):
    """409 — resource state conflict (duplicate, concurrent edit, etc.)."""

    status_code = 409
    error_code = "CONFLICT"
    message = "资源冲突"


class PayloadTooLargeError(AppError):
    """413 — request body exceeds the configured limit (issue #478).

    ``detail`` 必须携带 ``max_body_bytes``：调用方需要知道实际上限，而不是
    只看到一句"太大"。
    """

    status_code = 413
    error_code = "PAYLOAD_TOO_LARGE"
    message = "请求体超过大小限制"


class RateLimitError(AppError):
    """429 — too many requests."""

    status_code = 429
    error_code = "RATE_LIMIT_EXCEEDED"
    message = "请求过于频繁，请稍后再试"


class QuotaExceededError(AppError):
    """429 — organization monthly token quota exhausted（批次十四 C4）。

    ``detail`` 必须携带 ``used`` / ``quota`` / ``reset_at``：调用方（前端
    i18n、管理端排障）需要给出真实用量与重置时间，而不是只看到一句「超限」。
    与 ``RateLimitError`` 分开：限流是「稍后重试」，配额是「本月不再放行」，
    客户端不得把两者都当作退避重试信号。
    """

    status_code = 429
    error_code = "ORG_TOKEN_QUOTA_EXCEEDED"
    message = "组织本月 token 配额已用尽"


class OrgCostQuotaExceededError(QuotaExceededError):
    """429 — organization monthly cost quota exhausted（批次六十一）。

    与 token 配额同语义、同响应形状（``detail`` 带 ``used`` / ``quota`` /
    ``reset_at``），只有 ``error_code`` 区分成本口径。继承
    ``QuotaExceededError``：既有入口的 ``except QuotaExceededError`` 无需逐个
    改造也能把两种硬停都拦在 LLM 调用之前；客户端按 error_code 选择文案。
    """

    error_code = "ORG_COST_QUOTA_EXCEEDED"
    message = "组织本月成本配额已用尽"


class PublicKbChatBudgetError(AppError):
    """429 — 单个公开知识库发布的每日 token 预算用尽（批次十七）。

    与组织月度配额分开：``detail`` 携带 ``used`` / ``budget`` / ``reset_at``
    （次日 00:00 UTC）。前端必须显示「今日额度已用完」而不是可退避的限流。
    """

    status_code = 429
    error_code = "PUBLIC_KB_CHAT_BUDGET_EXCEEDED"
    message = "该公开知识库今日聊天额度已用尽"


class SubagentBudgetExceededError(QuotaExceededError):
    """429 — 父 run 的多 Agent 共享子任务预算已用尽（批次七十四）。

    ``detail`` 携带 ``used`` / ``budget``：调用方需要知道共享池的消耗，而不是
    只看到一句"超限"。与组织月度配额分开：这是单个父 run 的子任务预算。
    """

    error_code = "SUBAGENT_BUDGET_EXCEEDED"
    message = "子任务共享 token 预算已用尽"


class SubagentFailedError(AppError):
    """409 — failure_policy=fail 且至少一个子任务失败（批次七十四）。"""

    status_code = 409
    error_code = "SUBAGENT_FAILED"
    message = "子任务失败，父运行按策略终止"


class SubagentCancelledError(AppError):
    """409 — 父 run 已取消，子任务取消传播完成（批次七十四）。"""

    status_code = 409
    error_code = "SUBAGENT_CANCELLED"
    message = "父运行已取消，子任务已取消"


# ---- 5xx Server Errors ----


class ExternalServiceError(AppError):
    """502 — upstream service (LLM, ES, Redis) returned an error."""

    status_code = 502
    error_code = "EXTERNAL_SERVICE_ERROR"
    message = "外部服务调用失败"


class ServiceUnavailableError(AppError):
    """503 — a dependency the **decision requires** is unavailable.

    用于「查不了」必须与「不存在」/「失败」区分的场合（issue #291 吊销链）：
    依赖不可用导致无法做出安全判定时，宁可拒绝也不放行。语义是
    「暂时不可用、可重试」，不得被伪装成 401（会诱导客户端清 token 重登，
    而重登后同样的判定依然不可用）或 200。
    """

    status_code = 503
    error_code = "SERVICE_UNAVAILABLE"
    message = "服务暂时不可用，请稍后重试"


class PipelineError(AppError):
    """500 — RAG pipeline execution failed."""

    status_code = 500
    error_code = "PIPELINE_ERROR"
    message = "检索管道执行失败"


class StorageError(AppError):
    """500 — file storage (MinIO) operation failed."""

    status_code = 500
    error_code = "STORAGE_ERROR"
    message = "文件存储操作失败"
