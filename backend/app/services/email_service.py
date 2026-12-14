"""SMTP 配置、四语邮件模板与通知 outbox（批次六十八）。

设计要点：
- **配置来源**：组织级 ``organization_settings.smtp_*`` 优先；未配置回退平台
  ``SMTP_*`` 环境设置。密码只存 Fernet 密文，接口只返回掩码。
- **outbox**：``send_email`` 先落库再尽力投递；任何失败都不抛给调用方
  （业务旁路），失败原因只记固定 code，绝不记录凭据/正文。
- **模板**：四语（zh/en/ja/fr）、纯文本 + HTML；HTML 上下文逐值
  ``html.escape``（防注入），主题去除换行（防 header 注入）。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html as html_lib
import json
import logging
import smtplib
import socket
import ssl
from dataclasses import dataclass
from datetime import timedelta
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any

from sqlalchemy import exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.prometheus import (
    EMAIL_OUTBOX_CLAIMED_TOTAL,
    EMAIL_OUTBOX_DRAIN_ERRORS_TOTAL,
    EMAIL_OUTBOX_FAILED_TOTAL,
    EMAIL_OUTBOX_NO_CONFIG_TOTAL,
    EMAIL_OUTBOX_SENT_TOTAL,
)
from app.core.time_utils import utcnow
from app.exceptions import ValidationError
from app.models.notification_outbox import NotificationOutbox
from app.models.organization_settings import OrganizationSettings
from app.models.user_settings import UserSettings

logger = logging.getLogger(__name__)

SUPPORTED_LOCALES = ("zh", "en", "ja", "fr")
DEFAULT_LOCALE = "zh"

_fernet_cache: dict[str, Any] = {}


# ── 加密与掩码 ──────────────────────────────────────────────────────────────


def _fernet():
    from cryptography.fernet import Fernet

    configured = (getattr(settings, "SMTP_ENCRYPTION_KEY", "") or "").strip()
    if configured:
        key = configured
    else:
        digest = hashlib.sha256(
            f"docmind:smtp:{getattr(settings, 'SECRET_KEY', '')}".encode()
        ).digest()
        key = base64.urlsafe_b64encode(digest).decode("ascii")
    cached = _fernet_cache.get(key)
    if cached is not None:
        return cached
    fernet = Fernet(key.encode("utf-8"))
    _fernet_cache[key] = fernet
    return fernet


def encrypt_password(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_password(ciphertext: str) -> str:
    try:
        return _fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except Exception as exc:  # noqa: BLE001 - 密文/密钥损坏一律 fail-closed
        raise ValidationError("SMTP 密码无法解密，请重新保存配置") from exc


def mask_password(has_password: bool) -> str:
    """接口只返回掩码：不暴露密码长度/密文。"""
    return "********" if has_password else ""


# ── outbox 载荷加密 ────────────────────────────────────────────────────────
# 邮件正文可能包含一次性重置/邀请 token 的链接；outbox 行落库时整体加密，
# 库里（以及管理端列表）看不到任何原始 token/正文。投递时内存中解密。

_payload_fernet_cache: dict[str, Any] = {}


def _payload_fernet():
    from cryptography.fernet import Fernet

    base = (getattr(settings, "SMTP_ENCRYPTION_KEY", "") or "").strip()
    if not base:
        base = str(getattr(settings, "SECRET_KEY", ""))
    digest = hashlib.sha256(f"docmind:outbox:{base}".encode()).digest()
    key = base64.urlsafe_b64encode(digest).decode("ascii")
    cached = _payload_fernet_cache.get(key)
    if cached is not None:
        return cached
    fernet = Fernet(key.encode("utf-8"))
    _payload_fernet_cache[key] = fernet
    return fernet


def encrypt_outbox_payload(data: dict[str, Any]) -> str:
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True)
    return _payload_fernet().encrypt(raw.encode("utf-8")).decode("ascii")


def decrypt_outbox_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    """解密 outbox 载荷；损坏/缺字段返回空 dict（投递将按失败处理）。"""
    if not isinstance(payload, dict):
        return {}
    ciphertext = payload.get("encrypted")
    if not isinstance(ciphertext, str) or not ciphertext:
        return {}
    try:
        raw = _payload_fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 — 损坏载荷 fail-closed
        return {}


def reset_caches() -> None:
    _fernet_cache.clear()


# ── SMTP 配置解析 ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    username: str
    password: str
    from_email: str
    from_name: str
    use_tls: bool
    timeout: int
    source: str  # organization / environment

    def masked(self) -> dict[str, Any]:
        return {
            "configured": True,
            "source": self.source,
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "from_email": self.from_email,
            "from_name": self.from_name,
            "use_tls": self.use_tls,
            "password": mask_password(bool(self.password)),
        }


def _env_config() -> SmtpConfig | None:
    host = (getattr(settings, "SMTP_HOST", "") or "").strip()
    from_email = (getattr(settings, "SMTP_FROM_EMAIL", "") or "").strip()
    if not host or not from_email:
        return None
    return SmtpConfig(
        host=host,
        port=int(getattr(settings, "SMTP_PORT", 587) or 587),
        username=(getattr(settings, "SMTP_USERNAME", "") or "").strip(),
        password=getattr(settings, "SMTP_PASSWORD", "") or "",
        from_email=from_email,
        from_name=(getattr(settings, "SMTP_FROM_NAME", "") or "DocMind").strip(),
        use_tls=bool(getattr(settings, "SMTP_USE_TLS", True)),
        timeout=int(getattr(settings, "SMTP_TIMEOUT_SECONDS", 10) or 10),
        source="environment",
    )


async def validate_smtp_host(host: str) -> None:
    """管理员配置的 SMTP 主机 SSRF 防护（批次六十八评审 R5）。

    - 显式 allowlist（`SMTP_ALLOWED_HOSTS`）跳过 DNS 校验；
    - localhost/云元数据主机名一律拒绝；
    - 其余主机必须可解析，且解析出的所有 IP 都不得是私网/环回/链路本地/
      保留/组播/未指定地址（与 SSO 出站校验共用 `is_disallowed_ip`）。
    """
    from app.core.outbound_url import is_disallowed_hostname, is_disallowed_ip

    normalized = (host or "").strip().lower().rstrip(".")
    if not normalized:
        raise ValidationError("SMTP 主机不能为空")
    allowlist = {
        item.strip().lower().rstrip(".")
        for item in (getattr(settings, "SMTP_ALLOWED_HOSTS", "") or "").split(",")
        if item.strip()
    }
    if normalized in allowlist:
        return
    if is_disallowed_hostname(normalized):
        raise ValidationError("SMTP 主机不允许使用本机或云元数据地址")
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, normalized, None, 0, socket.SOCK_STREAM)
    except (socket.gaierror, OSError) as exc:
        raise ValidationError("SMTP 主机无法解析") from exc
    addresses = {info[4][0] for info in infos if info[4]}
    if not addresses or any(is_disallowed_ip(address) for address in addresses):
        raise ValidationError("SMTP 主机指向私网或保留地址")


async def get_smtp_settings_row(
    db: AsyncSession, organization_id: int | None
) -> OrganizationSettings | None:
    if organization_id is None:
        return None
    return (
        await db.execute(
            select(OrganizationSettings).where(
                OrganizationSettings.organization_id == int(organization_id)
            )
        )
    ).scalar_one_or_none()


async def get_settings_row(
    db: AsyncSession, organization_id: int | None
) -> OrganizationSettings | None:
    if organization_id is None:
        return None
    return (
        await db.execute(
            select(OrganizationSettings).where(
                OrganizationSettings.organization_id == int(organization_id)
            )
        )
    ).scalar_one_or_none()


async def resolve_smtp_config(
    db: AsyncSession, organization_id: int | None, *, validate_host: bool = True
) -> SmtpConfig | None:
    """组织配置优先；字段不全（host/from 任一空）视为未配置并回退 env。

    ``validate_host=True`` 时对**组织级**主机重新做 DNS/IP SSRF 校验；
    平台 env 主机属于部署方配置，不在管理员可写面，故不重复校验。
    """
    row = await get_settings_row(db, organization_id)
    if row is not None:
        host = (row.smtp_host or "").strip()
        from_email = (row.smtp_from_email or "").strip()
        if host and from_email:
            if validate_host:
                await validate_smtp_host(host)
            password = ""
            if row.smtp_password_encrypted:
                password = decrypt_password(row.smtp_password_encrypted)
            return SmtpConfig(
                host=host,
                port=int(row.smtp_port or 587),
                username=(row.smtp_username or "").strip(),
                password=password,
                from_email=from_email,
                from_name=(row.smtp_from_name or "DocMind").strip(),
                use_tls=True if row.smtp_use_tls is None else bool(row.smtp_use_tls),
                timeout=int(getattr(settings, "SMTP_TIMEOUT_SECONDS", 10) or 10),
                source="organization",
            )
    return _env_config()


async def any_smtp_configured(db: AsyncSession) -> bool:
    """平台是否存在任何可用 SMTP（env 或任一组织配置）。

    刻意不按用户邮箱查组织：那会把「该邮箱属于某组织」变成 503/200 枚举
    oracle。这里只回答全局「邮件能力是否可用」。
    """
    if _env_config() is not None:
        return True
    try:
        stmt = select(
            exists().where(
                OrganizationSettings.smtp_host.is_not(None),
                OrganizationSettings.smtp_host != "",
                OrganizationSettings.smtp_from_email.is_not(None),
                OrganizationSettings.smtp_from_email != "",
            )
        )
        return bool((await db.execute(stmt)).scalar())
    except Exception:  # noqa: BLE001 — 配置表异常按未配置处理（fail-closed）
        return False


async def save_smtp_config(
    db: AsyncSession,
    organization_id: int,
    *,
    host: str,
    port: int,
    username: str | None,
    password: str | None,
    from_email: str,
    from_name: str | None,
    use_tls: bool,
) -> OrganizationSettings:
    """保存组织 SMTP 配置；``password=None`` 表示保留原密文。"""
    await validate_smtp_host(host)
    row = await get_settings_row(db, organization_id)
    if row is None:
        row = OrganizationSettings(organization_id=int(organization_id))
        db.add(row)
        await db.flush()
    row.smtp_host = host.strip()
    row.smtp_port = int(port)
    row.smtp_username = (username or "").strip() or None
    if password is not None:
        row.smtp_password_encrypted = encrypt_password(password) if password else None
    row.smtp_from_email = from_email.strip()
    row.smtp_from_name = (from_name or "").strip() or None
    row.smtp_use_tls = bool(use_tls)
    row.updated_at = utcnow()
    await db.flush()
    return row


# ── 模板 ────────────────────────────────────────────────────────────────────

_TEMPLATES: dict[str, dict[str, dict[str, str]]] = {
    "password_reset": {
        "zh": {
            "subject": "重置你的 DocMind 密码",
            "text": (
                "{user_name}，你好：\n\n"
                "我们收到了一次重置密码的请求。请在 {expires_minutes} 分钟内打开以下链接：\n"
                "{action_url}\n\n"
                "如果这不是你本人的操作，请忽略本邮件，你的密码不会被修改。\n"
            ),
            "html": (
                "<p>{user_name}，你好：</p>"
                "<p>我们收到了一次重置密码的请求。请在 <strong>{expires_minutes} 分钟</strong>内打开以下链接：</p>"
                '<p><a href="{action_url}">{action_url}</a></p>'
                "<p>如果这不是你本人的操作，请忽略本邮件，你的密码不会被修改。</p>"
            ),
        },
        "en": {
            "subject": "Reset your DocMind password",
            "text": (
                "Hello {user_name},\n\n"
                "We received a request to reset your password. Open this link within "
                "{expires_minutes} minutes:\n{action_url}\n\n"
                "If you did not request this, ignore this email; your password will not change.\n"
            ),
            "html": (
                "<p>Hello {user_name},</p>"
                "<p>We received a request to reset your password. Open this link within "
                "<strong>{expires_minutes} minutes</strong>:</p>"
                '<p><a href="{action_url}">{action_url}</a></p>'
                "<p>If you did not request this, ignore this email; your password will not change.</p>"
            ),
        },
        "ja": {
            "subject": "DocMind パスワードの再設定",
            "text": (
                "{user_name} 様\n\n"
                "パスワード再設定のリクエストを受け付けました。{expires_minutes} 分以内に次のリンクを開いてください：\n"
                "{action_url}\n\n"
                "心当たりがない場合はこのメールを無視してください。パスワードは変更されません。\n"
            ),
            "html": (
                "<p>{user_name} 様</p>"
                "<p>パスワード再設定のリクエストを受け付けました。<strong>{expires_minutes} 分</strong>以内に次のリンクを開いてください：</p>"
                '<p><a href="{action_url}">{action_url}</a></p>'
                "<p>心当たりがない場合はこのメールを無視してください。パスワードは変更されません。</p>"
            ),
        },
        "fr": {
            "subject": "Réinitialisez votre mot de passe DocMind",
            "text": (
                "Bonjour {user_name},\n\n"
                "Nous avons reçu une demande de réinitialisation de mot de passe. Ouvrez ce lien dans "
                "{expires_minutes} minutes :\n{action_url}\n\n"
                "Si vous n'êtes pas à l'origine de cette demande, ignorez cet e-mail ; votre mot de passe restera inchangé.\n"
            ),
            "html": (
                "<p>Bonjour {user_name},</p>"
                "<p>Nous avons reçu une demande de réinitialisation de mot de passe. Ouvrez ce lien dans "
                "<strong>{expires_minutes} minutes</strong> :</p>"
                '<p><a href="{action_url}">{action_url}</a></p>'
                "<p>Si vous n'êtes pas à l'origine de cette demande, ignorez cet e-mail ; votre mot de passe restera inchangé.</p>"
            ),
        },
    },
    "org_invitation": {
        "zh": {
            "subject": "邀请你加入 {org_name}",
            "text": (
                "{inviter_name} 邀请你以「{role_label}」身份加入组织 {org_name}。\n"
                "请在 {expires_days} 天内打开以下链接完成加入：\n{action_url}\n"
            ),
            "html": (
                "<p><strong>{inviter_name}</strong> 邀请你以「{role_label}」身份加入组织 "
                "<strong>{org_name}</strong>。</p>"
                "<p>请在 {expires_days} 天内打开以下链接完成加入：</p>"
                '<p><a href="{action_url}">{action_url}</a></p>'
            ),
        },
        "en": {
            "subject": "You are invited to join {org_name}",
            "text": (
                "{inviter_name} invited you to join {org_name} as {role_label}.\n"
                "Open this link within {expires_days} days to accept:\n{action_url}\n"
            ),
            "html": (
                "<p><strong>{inviter_name}</strong> invited you to join "
                "<strong>{org_name}</strong> as {role_label}.</p>"
                "<p>Open this link within {expires_days} days to accept:</p>"
                '<p><a href="{action_url}">{action_url}</a></p>'
            ),
        },
        "ja": {
            "subject": "{org_name} への招待",
            "text": (
                "{inviter_name} さんから {org_name} へ「{role_label}」として招待されました。\n"
                "{expires_days} 日以内に次のリンクを開いて参加してください：\n{action_url}\n"
            ),
            "html": (
                "<p><strong>{inviter_name}</strong> さんから <strong>{org_name}</strong> へ"
                "「{role_label}」として招待されました。</p>"
                "<p>{expires_days} 日以内に次のリンクを開いて参加してください：</p>"
                '<p><a href="{action_url}">{action_url}</a></p>'
            ),
        },
        "fr": {
            "subject": "Invitation à rejoindre {org_name}",
            "text": (
                "{inviter_name} vous invite à rejoindre {org_name} en tant que {role_label}.\n"
                "Ouvrez ce lien dans les {expires_days} jours pour accepter :\n{action_url}\n"
            ),
            "html": (
                "<p><strong>{inviter_name}</strong> vous invite à rejoindre "
                "<strong>{org_name}</strong> en tant que {role_label}.</p>"
                "<p>Ouvrez ce lien dans les {expires_days} jours pour accepter :</p>"
                '<p><a href="{action_url}">{action_url}</a></p>'
            ),
        },
    },
    "approval_waiting": {
        "zh": {
            "subject": "Agent 任务等待审批",
            "text": (
                "{user_name}，你好：\n\n"
                "任务「{task_query}」已进入等待审批状态。请打开以下链接处理：\n{action_url}\n"
            ),
            "html": (
                "<p>{user_name}，你好：</p>"
                "<p>任务「{task_query}」已进入等待审批状态。请打开以下链接处理：</p>"
                '<p><a href="{action_url}">{action_url}</a></p>'
            ),
        },
        "en": {
            "subject": "Agent task awaiting approval",
            "text": (
                "Hello {user_name},\n\n"
                'Task "{task_query}" is waiting for approval. Open this link to review:\n{action_url}\n'
            ),
            "html": (
                "<p>Hello {user_name},</p>"
                '<p>Task "{task_query}" is waiting for approval. Open this link to review:</p>'
                '<p><a href="{action_url}">{action_url}</a></p>'
            ),
        },
        "ja": {
            "subject": "Agent タスクの承認待ち",
            "text": (
                "{user_name} 様\n\n"
                "タスク「{task_query}」が承認待ちになりました。次のリンクから処理してください：\n{action_url}\n"
            ),
            "html": (
                "<p>{user_name} 様</p>"
                "<p>タスク「{task_query}」が承認待ちになりました。次のリンクから処理してください：</p>"
                '<p><a href="{action_url}">{action_url}</a></p>'
            ),
        },
        "fr": {
            "subject": "Tâche Agent en attente d'approbation",
            "text": (
                "Bonjour {user_name},\n\n"
                "La tâche « {task_query} » est en attente d'approbation. Ouvrez ce lien pour la traiter :\n{action_url}\n"
            ),
            "html": (
                "<p>Bonjour {user_name},</p>"
                "<p>La tâche « {task_query} » est en attente d'approbation. Ouvrez ce lien pour la traiter :</p>"
                '<p><a href="{action_url}">{action_url}</a></p>'
            ),
        },
    },
    "budget_alert": {
        "zh": {
            "subject": "组织预算告警：{period} {kind_label} 达到 {threshold}%",
            "text": (
                "组织 {org_name} 在 {period} 的{kind_label}用量为 {used}，配额 {quota}，"
                "已用 {percent}%，达到告警阈值 {threshold}%。\n请前往组织设置的成本控制台查看。\n"
            ),
            "html": (
                "<p>组织 <strong>{org_name}</strong> 在 {period} 的{kind_label}用量为 {used}，"
                "配额 {quota}，已用 {percent}%，达到告警阈值 {threshold}%。</p>"
                "<p>请前往组织设置的成本控制台查看。</p>"
            ),
        },
        "en": {
            "subject": "Budget alert: {period} {kind_label} reached {threshold}%",
            "text": (
                "Organization {org_name} used {used} of {quota} {kind_label} in {period} "
                "({percent}%), reaching the {threshold}% alert threshold.\n"
                "Review it in the organization cost console.\n"
            ),
            "html": (
                "<p>Organization <strong>{org_name}</strong> used {used} of {quota} {kind_label} "
                "in {period} ({percent}%), reaching the {threshold}% alert threshold.</p>"
                "<p>Review it in the organization cost console.</p>"
            ),
        },
        "ja": {
            "subject": "組織予算アラート：{period} {kind_label} が {threshold}% に到達",
            "text": (
                "組織 {org_name} の {period} の{kind_label}使用量は {used}、割当は {quota}、"
                "使用率 {percent}% でアラートしきい値 {threshold}% に達しました。\n"
                "組織設定のコストコンソールを確認してください。\n"
            ),
            "html": (
                "<p>組織 <strong>{org_name}</strong> の {period} の{kind_label}使用量は {used}、"
                "割当は {quota}、使用率 {percent}% でアラートしきい値 {threshold}% に達しました。</p>"
                "<p>組織設定のコストコンソールを確認してください。</p>"
            ),
        },
        "fr": {
            "subject": "Alerte budget : {period} {kind_label} a atteint {threshold} %",
            "text": (
                "L'organisation {org_name} a utilisé {used} sur {quota} ({kind_label}) en {period} "
                "({percent} %), atteignant le seuil d'alerte de {threshold} %.\n"
                "Consultez la console de coûts de l'organisation.\n"
            ),
            "html": (
                "<p>L'organisation <strong>{org_name}</strong> a utilisé {used} sur {quota} "
                "({kind_label}) en {period} ({percent} %), atteignant le seuil d'alerte de "
                "{threshold} %.</p><p>Consultez la console de coûts de l'organisation.</p>"
            ),
        },
    },
    "eval_regression_alert": {
        "zh": {
            "subject": "评测回归告警：{metric_label} 低于基线（{window_start}）",
            "text": (
                "组织 {org_name} 在线评测的{metric_label}在 {window_start} 起的窗口"
                "（{sample_count} 条样本）为 {current}，基线为 {baseline}"
                "（{baseline_count} 条），相对下降 {drop_percent}%，达到阈值 {threshold_percent}%。\n"
                "请前往通用评测平台查看在线看板。\n"
            ),
            "html": (
                "<p>组织 <strong>{org_name}</strong> 在线评测的{metric_label}在 {window_start} 起的窗口"
                "（{sample_count} 条样本）为 {current}，基线为 {baseline}"
                "（{baseline_count} 条），相对下降 {drop_percent}%，达到阈值 {threshold_percent}%。</p>"
                "<p>请前往通用评测平台查看在线看板。</p>"
            ),
        },
        "en": {
            "subject": "Eval regression alert: {metric_label} below baseline ({window_start})",
            "text": (
                "Organization {org_name} online evaluation {metric_label} for the window from "
                "{window_start} ({sample_count} samples) is {current} vs baseline {baseline} "
                "({baseline_count} samples), a relative drop of {drop_percent}% "
                "(threshold {threshold_percent}%).\n"
                "Review it on the evaluation platform online dashboard.\n"
            ),
            "html": (
                "<p>Organization <strong>{org_name}</strong> online evaluation {metric_label} for the "
                "window from {window_start} ({sample_count} samples) is {current} vs baseline "
                "{baseline} ({baseline_count} samples), a relative drop of {drop_percent}% "
                "(threshold {threshold_percent}%).</p>"
                "<p>Review it on the evaluation platform online dashboard.</p>"
            ),
        },
        "ja": {
            "subject": "評価回帰アラート：{metric_label} がベースラインを下回りました（{window_start}）",
            "text": (
                "組織 {org_name} のオンライン評価の{metric_label}は {window_start} からのウィンドウ"
                "（サンプル {sample_count} 件）で {current}、ベースラインは {baseline}"
                "（{baseline_count} 件）、相対低下 {drop_percent}%、しきい値 {threshold_percent}% に達しました。\n"
                "評価プラットフォームのオンラインダッシュボードを確認してください。\n"
            ),
            "html": (
                "<p>組織 <strong>{org_name}</strong> のオンライン評価の{metric_label}は "
                "{window_start} からのウィンドウ（サンプル {sample_count} 件）で {current}、"
                "ベースラインは {baseline}（{baseline_count} 件）、相対低下 {drop_percent}%、"
                "しきい値 {threshold_percent}% に達しました。</p>"
                "<p>評価プラットフォームのオンラインダッシュボードを確認してください。</p>"
            ),
        },
        "fr": {
            "subject": "Alerte de régression d'évaluation : {metric_label} sous la référence ({window_start})",
            "text": (
                "L'évaluation en ligne de l'organisation {org_name} pour {metric_label} sur la fenêtre "
                "depuis {window_start} ({sample_count} échantillons) est de {current} contre une "
                "référence de {baseline} ({baseline_count} échantillons), soit une baisse relative de "
                "{drop_percent} % (seuil {threshold_percent} %).\n"
                "Consultez le tableau de bord en ligne de la plateforme d'évaluation.\n"
            ),
            "html": (
                "<p>L'évaluation en ligne de l'organisation <strong>{org_name}</strong> pour "
                "{metric_label} sur la fenêtre depuis {window_start} ({sample_count} échantillons) "
                "est de {current} contre une référence de {baseline} ({baseline_count} échantillons), "
                "soit une baisse relative de {drop_percent} % (seuil {threshold_percent} %).</p>"
                "<p>Consultez le tableau de bord en ligne de la plateforme d'évaluation.</p>"
            ),
        },
    },
    "smtp_test": {
        "zh": {
            "subject": "DocMind SMTP 测试邮件",
            "text": "这是一封来自 DocMind 的 SMTP 配置测试邮件（{timestamp}）。收到即表示配置可用。\n",
            "html": "<p>这是一封来自 DocMind 的 SMTP 配置测试邮件（{timestamp}）。收到即表示配置可用。</p>",
        },
        "en": {
            "subject": "DocMind SMTP test email",
            "text": "This is a DocMind SMTP configuration test email ({timestamp}). Receipt means the configuration works.\n",
            "html": "<p>This is a DocMind SMTP configuration test email ({timestamp}). Receipt means the configuration works.</p>",
        },
        "ja": {
            "subject": "DocMind SMTP テストメール",
            "text": "これは DocMind の SMTP 設定テストメールです（{timestamp}）。受信できれば設定は有効です。\n",
            "html": "<p>これは DocMind の SMTP 設定テストメールです（{timestamp}）。受信できれば設定は有効です。</p>",
        },
        "fr": {
            "subject": "E-mail de test SMTP DocMind",
            "text": "Ceci est un e-mail de test de la configuration SMTP DocMind ({timestamp}). Sa réception confirme que la configuration fonctionne.\n",
            "html": "<p>Ceci est un e-mail de test de la configuration SMTP DocMind ({timestamp}). Sa réception confirme que la configuration fonctionne.</p>",
        },
    },
}

ROLE_LABELS = {
    "member": {"zh": "成员", "en": "member", "ja": "メンバー", "fr": "membre"},
    "admin": {"zh": "管理员", "en": "admin", "ja": "管理者", "fr": "administrateur"},
}


def normalize_locale(value: str | None) -> str:
    candidate = (value or "").strip().lower().split("-")[0]
    return candidate if candidate in SUPPORTED_LOCALES else DEFAULT_LOCALE


def _sanitize_header(value: str) -> str:
    return " ".join(str(value).replace("\r", " ").replace("\n", " ").split())


def render_template(
    template: str, locale: str | None, context: dict[str, Any]
) -> tuple[str, str, str]:
    """渲染 (subject, text, html)；HTML 上下文逐值转义。"""
    bundles = _TEMPLATES.get(template)
    if bundles is None:
        raise ValidationError(f"未知邮件模板: {template}")
    lang = normalize_locale(locale)
    pack = bundles.get(lang) or bundles[DEFAULT_LOCALE]
    raw_ctx = {key: "" if value is None else str(value) for key, value in context.items()}
    text = pack["text"].format_map(raw_ctx)
    html_ctx = {key: html_lib.escape(value, quote=True) for key, value in raw_ctx.items()}
    body_html = pack["html"].format_map(html_ctx)
    subject = _sanitize_header(pack["subject"].format_map(raw_ctx))
    return subject, text, body_html


# ── SMTP 发送 ───────────────────────────────────────────────────────────────


def _smtp_send(config: SmtpConfig, recipient: str, subject: str, text: str, html: str) -> None:
    message = EmailMessage()
    message["From"] = formataddr((config.from_name or "DocMind", config.from_email))
    message["To"] = _sanitize_header(recipient)
    message["Subject"] = subject
    message.set_content(text)
    message.add_alternative(html, subtype="html")

    if config.port == 465:
        with smtplib.SMTP_SSL(
            config.host, config.port, timeout=config.timeout, context=ssl.create_default_context()
        ) as smtp:
            if config.username:
                smtp.login(config.username, config.password)
            smtp.send_message(message)
        return
    with smtplib.SMTP(config.host, config.port, timeout=config.timeout) as smtp:
        smtp.ehlo()
        if config.use_tls:
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
        if config.username:
            smtp.login(config.username, config.password)
        smtp.send_message(message)


def _smtp_error_code(exc: BaseException) -> str:
    """失败原因归一为固定 code：不记录服务器原文（可能含收件人/主机细节）。"""
    name = type(exc).__name__
    mapping = {
        "SMTPAuthenticationError": "smtp_auth_failed",
        "SMTPConnectError": "smtp_connect_failed",
        "SMTPServerDisconnected": "smtp_disconnected",
        "SMTPRecipientsRefused": "smtp_recipient_refused",
        "SMTPResponseException": "smtp_error",
        "TimeoutError": "smtp_timeout",
        "OSError": "smtp_network_error",
    }
    return mapping.get(name, f"smtp_{name.lower()[:40]}")


# ── outbox ──────────────────────────────────────────────────────────────────
# 批次七十八：领取租约 + 原子条件 UPDATE。``next_retry_at`` 是「到期时间」，
# ``claimed_until`` 是「处理租约」——两者分离，重试退避与多副本互斥不互相
# 污染。领取必须同时满足：pending、到期、无有效租约；UPDATE 的 WHERE 带同样
# 条件并以 rowcount 判定，因此 SQLite（忽略 FOR UPDATE）与 MySQL 都只有
# 一个副本能领到同一行。进程在领取后崩溃时租约到期，行会被重新领取
# （投递语义为 at-least-once；SMTP 本身不提供跨副本 exactly-once）。


def _claim_lease_seconds() -> int:
    return max(1, int(getattr(settings, "EMAIL_OUTBOX_CLAIM_LEASE_SECONDS", 120) or 120))


def _no_config_retry_seconds() -> int:
    return max(1, int(getattr(settings, "EMAIL_OUTBOX_NO_CONFIG_RETRY_SECONDS", 300) or 300))


def build_due_outbox_claim_stmt(
    now,
    *,
    limit: int | None = None,
    organization_id: int | None = None,
):
    """到期 pending 行领取语句；MySQL 下携带 ``FOR UPDATE SKIP LOCKED``。

    独立成函数便于单测对 MySQL 方言编译并断言锁子句（SQLite 方言会忽略）。
    """
    batch = int(limit or getattr(settings, "EMAIL_OUTBOX_BATCH_SIZE", 20))
    stmt = (
        select(NotificationOutbox.id)
        .where(
            NotificationOutbox.channel == "email",
            NotificationOutbox.status == "pending",
            or_(
                NotificationOutbox.next_retry_at.is_(None),
                NotificationOutbox.next_retry_at <= now,
            ),
            or_(
                NotificationOutbox.claimed_until.is_(None),
                NotificationOutbox.claimed_until <= now,
            ),
        )
        .order_by(NotificationOutbox.next_retry_at.asc(), NotificationOutbox.id.asc())
        .limit(max(1, min(batch, 100)))
        .with_for_update(skip_locked=True)
    )
    if organization_id is not None:
        stmt = stmt.where(NotificationOutbox.organization_id == int(organization_id))
    return stmt


async def _claim_outbox_ids(db: AsyncSession, row_ids: list[int], *, now=None) -> list[int]:
    """对候选行执行带租约条件的原子 UPDATE；返回真正领取成功的 id（F7）。

    WHERE 同时校验 status=pending、到期与 ``claimed_until`` 空闲；只有 rowcount=1
    才算领取成功。即使两个副本同时 SELECT 到同一候选，这里也只有一个能更新，
    第二个 rowcount=0。公开给单测以钉住 UPDATE 的租约条件（去掉即重复投递）。
    """
    claim_time = now or utcnow()
    lease_until = claim_time + timedelta(seconds=_claim_lease_seconds())
    claimed: list[int] = []
    for row_id in row_ids:
        result = await db.execute(
            update(NotificationOutbox)
            .where(
                NotificationOutbox.id == int(row_id),
                NotificationOutbox.status == "pending",
                or_(
                    NotificationOutbox.next_retry_at.is_(None),
                    NotificationOutbox.next_retry_at <= claim_time,
                ),
                or_(
                    NotificationOutbox.claimed_until.is_(None),
                    NotificationOutbox.claimed_until <= claim_time,
                ),
            )
            .values(claimed_until=lease_until)
        )
        if result.rowcount == 1:
            claimed.append(int(row_id))
    await db.commit()
    if claimed:
        EMAIL_OUTBOX_CLAIMED_TOTAL.inc(len(claimed))
    return claimed


async def claim_due_outbox(
    db: AsyncSession,
    *,
    limit: int | None = None,
    organization_id: int | None = None,
    now=None,
) -> list[int]:
    """领取到期邮件，返回成功领取的行 id（已提交租约）。"""
    claim_time = now or utcnow()
    rows = (
        (
            await db.execute(
                build_due_outbox_claim_stmt(
                    claim_time, limit=limit, organization_id=organization_id
                )
            )
        )
        .scalars()
        .all()
    )
    return await _claim_outbox_ids(db, list(rows), now=claim_time)


async def _claim_outbox_row(db: AsyncSession, outbox_id: int, now=None) -> bool:
    """按 id 原子领取单行（即时投递与后台排空互斥）。"""
    claim_time = now or utcnow()
    result = await db.execute(
        update(NotificationOutbox)
        .where(
            NotificationOutbox.id == int(outbox_id),
            NotificationOutbox.status == "pending",
            or_(
                NotificationOutbox.next_retry_at.is_(None),
                NotificationOutbox.next_retry_at <= claim_time,
            ),
            or_(
                NotificationOutbox.claimed_until.is_(None),
                NotificationOutbox.claimed_until <= claim_time,
            ),
        )
        .values(claimed_until=claim_time + timedelta(seconds=_claim_lease_seconds()))
    )
    await db.commit()
    if result.rowcount == 1:
        EMAIL_OUTBOX_CLAIMED_TOTAL.inc()
        return True
    return False


async def _attempt_delivery(db: AsyncSession, row: NotificationOutbox) -> bool:
    payload = decrypt_outbox_payload(row.payload if isinstance(row.payload, dict) else None)
    if not payload:
        row.attempts = int(row.attempts or 0) + 1
        row.last_error = "payload_undecryptable"
        row.status = "failed"
        row.next_retry_at = None
        row.claimed_until = None
        await db.commit()
        EMAIL_OUTBOX_FAILED_TOTAL.inc()
        logger.warning("email_payload_undecryptable outbox_id=%s", row.id)
        return False
    subject = str(payload.get("subject") or "")
    text = str(payload.get("text") or "")
    body_html = str(payload.get("html") or "")
    try:
        config = await resolve_smtp_config(db, row.organization_id)
    except ValidationError:
        config = None
        code = "smtp_host_rejected"
    else:
        code = "smtp_not_configured" if config is None else ""
    exc: BaseException | None = None
    if config is None:
        # 批次七十八：无任何 SMTP 配置时保持 pending —— 不累加 attempts、
        # 不标记 failed、不打 warning。配置补好后下一轮自动投递；用固定
        # 间隔重查避免 15s 轮询形成错误风暴。
        row.last_error = code
        row.status = "pending"
        row.next_retry_at = utcnow() + timedelta(seconds=_no_config_retry_seconds())
        row.claimed_until = None
        await db.commit()
        EMAIL_OUTBOX_NO_CONFIG_TOTAL.inc()
        logger.debug("email_delivery_deferred outbox_id=%s code=%s", row.id, code)
        return False
    try:
        await asyncio.to_thread(_smtp_send, config, row.recipient, subject, text, body_html)
        row.status = "sent"
        row.sent_at = utcnow()
        row.attempts = int(row.attempts or 0) + 1
        row.last_error = None
        row.next_retry_at = None
        row.claimed_until = None
        await db.commit()
        EMAIL_OUTBOX_SENT_TOTAL.inc()
        return True
    except Exception as send_exc:  # noqa: BLE001 — 邮件失败不阻断业务
        code = _smtp_error_code(send_exc)
        exc = send_exc
    row.attempts = int(row.attempts or 0) + 1
    row.last_error = code
    row.claimed_until = None
    max_attempts = max(1, int(getattr(settings, "EMAIL_OUTBOX_MAX_ATTEMPTS", 5)))
    if row.attempts >= max_attempts:
        row.status = "failed"
        row.next_retry_at = None
    else:
        base = max(1, int(getattr(settings, "EMAIL_OUTBOX_RETRY_BASE_SECONDS", 60)))
        row.status = "pending"
        row.next_retry_at = utcnow() + timedelta(seconds=base * (2 ** (row.attempts - 1)))
    await db.commit()
    EMAIL_OUTBOX_FAILED_TOTAL.inc()
    logger.warning(
        "email_delivery_failed outbox_id=%s attempts=%s code=%s",
        row.id,
        row.attempts,
        code,
    )
    if exc is not None:
        logger.debug("email_delivery_exception outbox_id=%s type=%s", row.id, type(exc).__name__)
    return False


async def queue_email(
    db: AsyncSession,
    *,
    organization_id: int | None,
    recipient: str,
    template: str,
    locale: str | None,
    context: dict[str, Any],
    commit: bool = True,
) -> NotificationOutbox:
    """落库一封邮件（不投递）。``commit=False`` 由调用方统一提交。

    载荷整体 Fernet 加密：正文里的重置/邀请 token 不以明文落库。行创建时
    ``next_retry_at=now``，即使进程在立即投递前崩溃，后台重试也能领取该行
    （此前 NULL 会让 pending 行永远不被重试）。
    """
    subject, text, body_html = render_template(template, locale, context)
    row = NotificationOutbox(
        channel="email",
        organization_id=organization_id,
        recipient=recipient.strip()[:320],
        payload={
            "encrypted": encrypt_outbox_payload(
                {
                    "subject": subject,
                    "text": text,
                    "html": body_html,
                    "template": template,
                    "locale": normalize_locale(locale),
                }
            ),
            # 非敏感元数据保留明文，供管理端列表筛选/展示。
            "template": template,
            "locale": normalize_locale(locale),
        },
        status="pending",
        attempts=0,
        next_retry_at=utcnow(),
    )
    db.add(row)
    if commit:
        await db.commit()
    else:
        await db.flush()
    return row


async def send_email(
    db: AsyncSession,
    *,
    organization_id: int | None,
    recipient: str,
    template: str,
    locale: str | None,
    context: dict[str, Any],
) -> NotificationOutbox | None:
    """落库并立即尝试投递；任何异常只记日志，不抛给业务调用方。"""
    if not recipient or "@" not in recipient:
        return None
    try:
        row = await queue_email(
            db,
            organization_id=organization_id,
            recipient=recipient,
            template=template,
            locale=locale,
            context=context,
            commit=True,
        )
        # 即时投递与后台排空共享同一领取租约：另一副本先领走时这里直接返回，
        # 由领取者负责投递（避免同一封邮件被两条路径各发一次）。
        if await _claim_outbox_row(db, row.id):
            await db.refresh(row)
            await _attempt_delivery(db, row)
        return row
    except Exception as exc:  # noqa: BLE001 — 邮件是旁路，绝不反噬业务
        logger.warning("email_queue_failed template=%s type=%s", template, type(exc).__name__)
        return None


async def deliver_outbox_row(outbox_id: int) -> None:
    """后台投递单封 outbox 邮件（fire-and-forget；任何失败不外抛）。

    用途：忘记密码等「响应时间不得泄漏账号是否存在」的端点——先落库并立即
    返回，再由后台任务投递 SMTP，响应时间与账号存在性无关。

    批次七十八：先领取租约再投递；与 lifespan 排空循环并发时不会重复发送。
    """
    try:
        from app.core.database import AsyncSessionLocal

        async with AsyncSessionLocal() as db:
            if not await _claim_outbox_row(db, int(outbox_id)):
                return
            row = await db.get(NotificationOutbox, int(outbox_id))
            if row is not None and row.status == "pending":
                await _attempt_delivery(db, row)
    except Exception as exc:  # noqa: BLE001 — 后台邮件是旁路
        logger.warning(
            "email_background_delivery_failed outbox_id=%s type=%s", outbox_id, type(exc).__name__
        )


async def process_due_outbox(
    db: AsyncSession, *, limit: int | None = None, organization_id: int | None = None
) -> int:
    """领取并投递到期的 pending 邮件；返回尝试条数（管理端/测试可主动触发）。

    批次七十八：多副本安全。领取是「SELECT ... FOR UPDATE SKIP LOCKED +
    条件 UPDATE + rowcount」的两步组合；租约写入后其它副本看到
    ``claimed_until > now`` 会跳过。投递完成后释放租约，失败按指数退避
    推进 ``next_retry_at``。
    """
    claimed_ids = await claim_due_outbox(db, limit=limit, organization_id=organization_id)
    attempted = 0
    for outbox_id in claimed_ids:
        row = await db.get(NotificationOutbox, int(outbox_id))
        if row is None or row.status != "pending":
            continue
        await _attempt_delivery(db, row)
        attempted += 1
    return attempted


async def outbox_drain_loop(*, session_factory=None) -> None:
    """lifespan 后台排空循环：按间隔领取 due 邮件并投递。

    - 单轮异常隔离：任何失败只计数/告警，不终止循环；
    - 无 SMTP 配置时 ``_attempt_delivery`` 保持 pending 且不累加 attempts，
      本循环不会形成错误风暴；
    - 关闭由 lifespan cancel；领取租约让在途/崩溃处理可恢复。
    """
    interval = max(1, int(getattr(settings, "EMAIL_OUTBOX_DRAIN_INTERVAL_SECONDS", 15) or 15))
    while True:
        try:
            factory = session_factory
            if factory is None:
                from app.core.database import AsyncSessionLocal

                factory = AsyncSessionLocal
            async with factory() as db:
                await process_due_outbox(db)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — 单轮失败不终止循环
            EMAIL_OUTBOX_DRAIN_ERRORS_TOTAL.inc()
            logger.warning("email_outbox_drain_failed type=%s", type(exc).__name__)
        await asyncio.sleep(interval)


async def send_test_email(db: AsyncSession, organization_id: int | None, recipient: str) -> None:
    """管理员测试发送（同步语义：失败如实抛 ValidationError，不假装成功）。"""
    from app.core.time_utils import utcnow as _utcnow

    config = await resolve_smtp_config(db, organization_id)
    if config is None:
        raise ValidationError("SMTP 未配置")
    subject, text, body_html = render_template(
        "smtp_test",
        DEFAULT_LOCALE,
        {"timestamp": _utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")},
    )
    try:
        await asyncio.to_thread(_smtp_send, config, recipient, subject, text, body_html)
    except Exception as exc:  # noqa: BLE001 — 只回固定 code，不泄露服务器原文
        raise ValidationError(
            "SMTP 测试发送失败", detail={"reason": _smtp_error_code(exc)}
        ) from exc


async def user_locale(db: AsyncSession, user_id: int) -> str:
    """用户界面语言 → 邮件语言；查询失败回退默认。"""
    try:
        row = (
            await db.execute(select(UserSettings).where(UserSettings.user_id == int(user_id)))
        ).scalar_one_or_none()
        if row is not None:
            return normalize_locale(getattr(row, "language", None))
    except Exception:  # noqa: BLE001
        pass
    return DEFAULT_LOCALE


# ── 通知偏好（批次七十八） ──────────────────────────────────────────────────
# 审批/预算邮件受两层开关约束：组织允许 AND 用户允许（NULL/True=允许）。
# 关闭只影响邮件；预算告警等既有站内通知不受影响。注意：WAITING_APPROVAL
# 当前只发邮件，不会创建站内通知（批次八十更正文档口径）。读取失败按允许
# 处理（邮件是旁路，偏保守地保持既有行为）。


async def email_notifications_allowed(
    db: AsyncSession,
    user_id: int,
    kind: str,
    organization_id: int | None,
) -> bool:
    """该用户当前是否允许接收 ``kind``（approval/budget）邮件。"""
    if kind not in ("approval", "budget"):
        return True
    column = f"email_notify_{kind}"
    try:
        if organization_id is not None:
            org_row = await get_settings_row(db, organization_id)
            if org_row is not None and getattr(org_row, column, None) is False:
                return False
        user_row = (
            await db.execute(select(UserSettings).where(UserSettings.user_id == int(user_id)))
        ).scalar_one_or_none()
        if user_row is not None and getattr(user_row, column, None) is False:
            return False
    except Exception:  # noqa: BLE001 — 偏好读取失败不阻断邮件旁路
        logger.warning("email_notification_pref_read_failed user_id=%s kind=%s", user_id, kind)
    return True


def frontend_base_url() -> str:
    """邮件深链基址：FRONTEND_URL 优先，其次 PUBLIC_BASE_URL。"""
    for field in ("FRONTEND_URL", "PUBLIC_BASE_URL"):
        value = (getattr(settings, field, "") or "").strip().rstrip("/")
        if value:
            return value
    return "http://localhost:5180"


async def notify_approval_waiting(task_id: str) -> None:
    """审批进入 WAITING_APPROVAL 的邮件通知（best-effort，批次六十八）。

    收件人：任务所属组织的组织管理员；组织无管理员时回退任务发起人。
    自带会话；任何失败只 warning——审批暂停链路绝不能因邮件失败而回滚。
    """
    if not task_id:
        return
    try:
        from app.core.database import AsyncSessionLocal
        from app.models.agent_task import AgentTask
        from app.models.rbac import (
            ORG_ADMIN_ROLE_NAME,
            Role,
            user_organization_role_association,
        )
        from app.models.user import User

        async with AsyncSessionLocal() as db:
            task = await db.get(AgentTask, task_id)
            if task is None:
                return
            recipients: list[User] = []
            if task.organization_id is not None:
                admin_ids = (
                    select(user_organization_role_association.c.user_id)
                    .join(Role, Role.id == user_organization_role_association.c.role_id)
                    .where(
                        user_organization_role_association.c.organization_id
                        == int(task.organization_id),
                        Role.name == ORG_ADMIN_ROLE_NAME,
                    )
                )
                recipients = list(
                    (
                        await db.execute(
                            select(User).where(
                                User.id.in_(admin_ids),
                                User.is_active.is_(True),
                                User.email.is_not(None),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            if not recipients:
                owner = (
                    await db.execute(
                        select(User).where(
                            User.id == int(task.user_id),
                            User.is_active.is_(True),
                            User.email.is_not(None),
                        )
                    )
                ).scalar_one_or_none()
                if owner is not None:
                    recipients = [owner]
            if not recipients:
                return
            query_part = " ".join((task.query or "").split())[:80]
            action_url = f"{frontend_base_url()}/agent?id={task_id}"
            for user in recipients:
                # 批次七十八：组织/用户邮件偏好（站内通知不受影响）。
                if not await email_notifications_allowed(
                    db, user.id, "approval", task.organization_id
                ):
                    continue
                locale = await user_locale(db, user.id)
                await send_email(
                    db,
                    organization_id=task.organization_id,
                    recipient=str(user.email),
                    template="approval_waiting",
                    locale=locale,
                    context={
                        "user_name": user.full_name or user.username,
                        "task_query": query_part,
                        "action_url": action_url,
                    },
                )
    except Exception as exc:  # noqa: BLE001 — 审批邮件是旁路
        logger.warning("approval_email_failed task_id=%s type=%s", task_id, type(exc).__name__)
