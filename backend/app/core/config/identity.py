"""Identity / notification settings（批次六十八）。

MFA、自助密码重置、SMTP 与组织邀请的配置面。所有字段都有安全默认值：
- SMTP 未配置时邮件功能显式禁用（``/auth/forgot-password`` 返回 503
  ``SMTP_NOT_CONFIGURED``），绝不假装发送成功；
- ``MFA_ENCRYPTION_KEY`` / ``SMTP_ENCRYPTION_KEY`` 为空时从 ``SECRET_KEY``
  做域分离派生（SHA-256 → urlsafe base64），让开发/测试无需新增必填环境变量；
  生产建议显式配置独立 Fernet key（见 docs/METRICS.md 与部署说明）。
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class IdentitySettings(BaseSettings):
    """MFA / 密码重置 / SMTP / 邀请配置。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=True,
        extra="ignore",
    )

    # ── MFA（TOTP） ─────────────────────────────────────────────────────
    # 全局功能开关：关闭时 MFA 端点 404、登录不再要求 TOTP。默认开启。
    MFA_ENABLED: bool = True
    # TOTP secret 的 Fernet 加密密钥（独立于 JWT/其它密钥；留空则从
    # SECRET_KEY 域分离派生）。生成：
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    MFA_ENCRYPTION_KEY: str = ""
    # otpauth URI 中展示的 issuer 名。
    MFA_ISSUER_NAME: str = "DocMind"
    MFA_TOTP_DIGITS: int = 6
    MFA_TOTP_PERIOD_SECONDS: int = 30
    # 允许的时钟漂移步数（±1 → 共 3 个窗口）。
    MFA_TOTP_WINDOW_STEPS: int = 1
    MFA_RECOVERY_CODE_COUNT: int = 10
    # 恢复码逐码加盐哈希（bcrypt）的成本因子。恢复码本身 ≥128 bit，
    # bcrypt 主要防御数据库泄露后的离线比对（批次七十五 M-05）。
    MFA_RECOVERY_HASH_ROUNDS: int = 10
    # 登录时验证 TOTP/恢复码的限流（每用户每分钟）。
    MFA_VERIFY_MAX_PER_MINUTE: int = 10

    # ── 自助密码重置 ────────────────────────────────────────────────────
    PASSWORD_RESET_TTL_MINUTES: int = 30
    # 每邮箱每小时最多申请次数 / 每 IP 每小时最多申请次数。
    PASSWORD_RESET_EMAIL_PER_HOUR: int = 3
    PASSWORD_RESET_IP_PER_HOUR: int = 10
    # 重置提交（兑换 token）每 IP 每小时上限。
    PASSWORD_RESET_SUBMIT_PER_HOUR: int = 10
    # `forgot-password` 响应最小耗时（秒）：存在/不存在账号都补足到该下限，
    # 避免「是否注册」通过响应时间差异泄漏（防枚举的时序侧信道）。
    PASSWORD_RESET_MIN_RESPONSE_SECONDS: float = 0.05

    # ── 组织邀请 ────────────────────────────────────────────────────────
    INVITATION_TTL_DAYS: int = 7
    INVITATION_MAX_PER_HOUR: int = 30

    # ── SMTP（组织级配置回退到以下平台默认值） ──────────────────────────
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM_EMAIL: str = ""
    SMTP_FROM_NAME: str = "DocMind"
    SMTP_USE_TLS: bool = True
    SMTP_TIMEOUT_SECONDS: int = 10
    # 组织 SMTP 密码的 Fernet 加密密钥；留空则从 SECRET_KEY 域分离派生。
    SMTP_ENCRYPTION_KEY: str = ""
    # 管理员可配置的 SMTP 主机必须通过 DNS/IP 校验（拒绝私网/环回/链路本地/
    # 云元数据）；逗号分隔的 allowlist 仅用于明确可信的内部中继。
    SMTP_ALLOWED_HOSTS: str = ""

    # ── 通知 outbox ─────────────────────────────────────────────────────
    EMAIL_OUTBOX_MAX_ATTEMPTS: int = 5
    EMAIL_OUTBOX_RETRY_BASE_SECONDS: int = 60
    EMAIL_OUTBOX_BATCH_SIZE: int = 20
    # 批次七十八：lifespan 后台自动排空。默认开启，web/worker 入口都启动；
    # 多副本靠原子领取租约互斥，不会重复投递。
    EMAIL_OUTBOX_DRAIN_ENABLED: bool = True
    EMAIL_OUTBOX_DRAIN_INTERVAL_SECONDS: int = 15
    # 领取租约：处理中（SMTP 网络 IO）其它副本跳过；进程崩溃后到期重领。
    EMAIL_OUTBOX_CLAIM_LEASE_SECONDS: int = 120
    # 没有任何 SMTP 配置时，保持 pending 并按该间隔重新检查（不累加 attempts，
    # 不形成错误风暴；配置好后下一轮自动投递）。
    EMAIL_OUTBOX_NO_CONFIG_RETRY_SECONDS: int = 300

    # ── 管理员 MFA 重置 ─────────────────────────────────────────────────
    # 批次七十八：管理员为他人重置 MFA 时可要求 step-up（当前密码或管理员
    # 自己的 TOTP）。默认关闭以兼容 SSO-only 管理员；开启后必须提供其一。
    MFA_ADMIN_RESET_STEP_UP_REQUIRED: bool = False
