"""Security settings — JWT, CORS, secret keys."""

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class SecuritySettings(BaseSettings):
    """Authentication, authorization, and CORS settings.

    SECRET_KEY and JWT_SECRET_KEY must be set in .env — empty defaults
    cause a startup-time validation error to prevent accidental insecure deploys.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=True,
        extra="ignore",
    )

    # JWT
    # 部署契约 + 回退加密密钥源（批次八十更正）：除下方 validator 的非空启动
    # 校验外，SECRET_KEY 还被多个服务**实际消费**为加密密钥来源——当各专用
    # 加密密钥为空时，MFA secret（mfa_service）、SMTP 口令/邮件 outbox payload
    # （email_service）与工作流触发器 secret（workflow_trigger_service）都用它
    # 域分离派生 Fernet 密钥；个人 LLM key（llm_settings_service）始终由它派生。
    # 轮换会让既有密文不可解密；生产应优先配置各自的专用加密密钥，并谨慎轮换本值。
    SECRET_KEY: str = ""
    JWT_SECRET_KEY: str = ""
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440  # 24 hours
    REFRESH_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7 days

    # Webhook secret 的 Fernet 加密密钥（issue #478）。
    # **独立**于 JWT SECRET_KEY，绝不混用；生成：
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    # 仅当 WEBHOOKS_ENABLED=true 时强制非空（bootstrap lifespan 启动校验，
    # fail-closed）；关闭时不消费该字段，避免给现有部署增加必填项。
    WEBHOOK_ENCRYPTION_KEY: str = ""

    # 企业 SSO client secret 的 Fernet 加密密钥（批次十九）。
    # **独立**于 JWT SECRET_KEY / WEBHOOK_ENCRYPTION_KEY，绝不混用；仅当
    # SSO_ENABLED=true 时强制非空且合法（config loader 启动校验，fail-closed）。
    # 生成：python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    SSO_ENCRYPTION_KEY: str = ""

    # IM 网关（飞书/钉钉/Slack）渠道密钥/事件正文的 Fernet 加密密钥（批次五十七）。
    # **独立**于 JWT / WEBHOOK / SSO 密钥，绝不混用；仅当 IM_GATEWAY_ENABLED=true
    # 时强制非空且合法（config loader 启动校验，fail-closed）。
    IM_ENCRYPTION_KEY: str = ""

    # CORS
    ALLOWED_ORIGINS: list[str] = [
        "http://localhost:3000",
        "http://localhost:5173",
        "http://localhost:5174",
        "http://localhost:5175",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:5174",
        "http://127.0.0.1:5175",
    ]

    @model_validator(mode="after")
    def _check_secrets(self) -> "SecuritySettings":
        if not self.SECRET_KEY:
            raise ValueError(
                "SECRET_KEY must be set in .env "
                '(generate with: python -c "import secrets; print(secrets.token_hex(32))")'
            )
        if not self.JWT_SECRET_KEY:
            raise ValueError(
                "JWT_SECRET_KEY must be set in .env "
                '(generate with: python -c "import secrets; print(secrets.token_hex(32))")'
            )
        return self
