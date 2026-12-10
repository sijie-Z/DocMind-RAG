"""配置加载器：base → bundles → profile → patch → 环境层（issue #479）。

合并优先级（低 → 高）::

    代码默认值 < config/base.yaml < profile 声明的 bundles（按序）
    < config/profiles/<profile>.yaml < --patch（按 CLI 顺序） < 环境层

环境层内部：``.env`` 文件 < 真实环境变量（pydantic-settings 的既有语义）。
把 ``.env`` 归入环境层（而不是 YAML 之上、env 之下的独立层）是有意裁定：
现状部署把 100+ 变量放在 ``backend/.env``，若发行版 YAML 能压过它，部署方
的显式配置会被静默覆盖（与 issue #232 同类问题）。

加载结果缓存；``reset_settings()`` 供测试清理。模块级 ``settings`` 是惰性
代理（:mod:`app.core.config.proxy`），import 不触发本模块的任何 I/O。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from app.core.config import Settings
from app.core.config.ai import _auto_tier_defaults
from app.core.config.schema import (
    ConfigError,
    PatchOp,
    ProfileSpec,
    apply_patches,
    deep_merge,
    validate_profile_name,
    validate_settings_map,
)

logger = logging.getLogger(__name__)

BACKEND_DIR = Path(__file__).resolve().parents[3]
# 测试可 monkeypatch 本常量指向临时目录（loader 内所有文件定位都经它）。
CONFIG_DIR = BACKEND_DIR / "config"

_SECRET_SUFFIXES = ("_KEY", "_SECRET", "_PASSWORD", "_TOKEN")
_URL_SECRET_FIELDS = ("DATABASE_URL", "REDIS_URL")
# 值本身是 JSON 且内嵌密钥的字段：整体打码（键名不以 secret 后缀结尾，
# 不能依赖上面的后缀规则）。批次四十七：LLM_FAILOVER_CHAIN 的每个 provider
# 都带 api_key，--dump-config / config_hash 绝不能输出原文。
_JSON_SECRET_FIELDS = ("LLM_FAILOVER_CHAIN",)
_URL_PASSWORD_RE = re.compile(r"(://[^:/@\s]+:)([^@/\s]+)(@)")

_settings: Settings | None = None
_active_profile: str | None = None
_active_spec: ProfileSpec | None = None
_active_patches: list[str] = []


# ──────────────────────────────────────────────────────────────
# YAML 读取与分层
# ──────────────────────────────────────────────────────────────


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ConfigError(str(path), f"配置文件不存在: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(str(path), f"无法解析 YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(str(path), "YAML 顶层必须是映射（mapping）")
    return data


def _load_layer_settings(path: Path) -> dict[str, Any]:
    """读取一层 YAML 的 ``settings:`` 映射并校验（键闭集 + secret 拒绝）。"""
    data = _read_yaml(path)
    settings_map = data.get("settings", {})
    if not isinstance(settings_map, dict):
        raise ConfigError(f"{path}.settings", "settings 必须是映射（mapping）")
    validate_settings_map(settings_map, origin=str(path))
    return settings_map


def _load_profile_spec(profile: str) -> ProfileSpec:
    path = CONFIG_DIR / "profiles" / f"{profile}.yaml"
    data = _read_yaml(path)
    try:
        return ProfileSpec.model_validate(data)
    except ConfigError:
        raise
    except ValidationError as exc:
        raise _validation_error_to_config_error(
            exc, path_prefix="profile", origin=str(path)
        ) from exc


def _load_patches(paths: list[str]) -> list[PatchOp]:
    ops: list[PatchOp] = []
    for raw_path in paths:
        path = Path(raw_path)
        data = _read_yaml(path)
        raw_ops = data.get("patch", [])
        if not isinstance(raw_ops, list):
            raise ConfigError(str(path), "patch 必须是列表")
        for index, item in enumerate(raw_ops):
            if not isinstance(item, dict):
                raise ConfigError(f"{path}[{index}]", "patch 项必须是映射（mapping）")
            try:
                ops.append(PatchOp.model_validate(item))
            except ConfigError:
                raise
            except ValidationError as exc:
                raise _validation_error_to_config_error(
                    exc, path_prefix=f"{path}[{index}]", origin=str(path)
                ) from exc
    return ops


def _validation_error_to_config_error(
    exc: ValidationError, *, path_prefix: str, origin: str
) -> ConfigError:
    errors = exc.errors()
    if errors:
        first = errors[0]
        loc = ".".join(str(part) for part in first.get("loc", ()) if part != "__root__")
        message = str(first.get("msg", exc))
    else:  # pragma: no cover - pydantic 的 ValidationError 至少含一条 error
        loc, message = "", str(exc)
    path = f"{path_prefix}.{loc}" if loc else path_prefix
    return ConfigError(path, f"{origin}: {message}")


# ──────────────────────────────────────────────────────────────
# 环境层
# ──────────────────────────────────────────────────────────────


def _environment_layer() -> dict[str, Any]:
    """用一次纯环境构造找出「环境层显式设置」的字段及其值。

    ``model_fields_set`` 同时覆盖 ``.env`` 与真实环境变量（后者优先），
    这正是本 issue 想要的「``.env`` 属于环境层」语义。
    """
    try:
        env_settings = Settings()
    except ValidationError as exc:
        raise _validation_error_to_config_error(
            exc, path_prefix="settings", origin="environment"
        ) from exc
    return {name: getattr(env_settings, name) for name in env_settings.model_fields_set}


# ──────────────────────────────────────────────────────────────
# 构造与硬件档位
# ──────────────────────────────────────────────────────────────


def _build_settings(values: dict[str, Any]) -> Settings:
    try:
        return Settings(**values)
    except ValidationError as exc:
        raise _validation_error_to_config_error(
            exc, path_prefix="settings", origin="merged config"
        ) from exc


def _apply_hardware_tier(settings_obj: Settings) -> None:
    """对最终对象中「所有来源都未显式设置」的字段套用硬件档位默认值。

    应用过的字段以 ``hardware_tier_applied=[...]`` 打进启动日志。只对
    ``model_fields_set`` 之外的字段生效——这与 issue #232 的教训一致：
    ``.env`` 显式配置不得被硬件探测静默覆盖。
    """
    try:
        detected = _auto_tier_defaults(
            explicitly_set=settings_obj.model_fields_set,
            local_embedding=bool(settings_obj.ENABLE_LOCAL_EMBEDDING),
        )
    except Exception:  # pragma: no cover - 硬件探测失败时保持默认值
        return
    applied: list[str] = []
    for key, value in detected.items():
        if key in settings_obj.model_fields_set or not hasattr(settings_obj, key):
            continue
        object.__setattr__(settings_obj, key, value)
        applied.append(key)
    if applied:
        logger.info("hardware_tier_applied=%s", sorted(applied))


def _derive_es_index_name(database_url: str) -> str:
    """按数据库名派生 ES 索引名：docmind → docmind_knowledge，docmind_rc → docmind_knowledge_rc。

    同一个 ES 上挂多个库（主库 / RC / 测试库）时必须各用各的索引：共享索引会让
    检索跨库串数据（不同库的 organization_id 会重号），也会让「本库文档 vs 全索引
    内容」的健康对账必然误报。显式配置 ``ELASTICSEARCH_INDEX_NAME`` 时优先使用显式值；
    未配置或留空才走派生。

    库名经过大小写/非法字符归一后若已与原库名不同，追加原库名短哈希——否则
    ``docmind-rc`` 与 ``docmind_rc``、``DocMind_RC`` 与 ``docmind_rc`` 会映射到同一
    索引，正好制造 T1 要消除的静默串库。sqlite/非法 URL 没有有意义的库名，退回
    通用名（此类部署本来也不共享 MySQL 索引语义）。
    """
    try:
        from sqlalchemy.engine import make_url

        url = make_url(database_url)
        backend = url.get_backend_name()
        db = url.database or ""
    except Exception:  # 非法 URL 不阻断启动；退化为通用名
        return "docmind_knowledge"
    if backend == "sqlite" or not db:
        return "docmind_knowledge"
    safe = re.sub(r"[^0-9a-zA-Z_]+", "_", db).strip("_").lower()
    if not safe:
        digest = hashlib.sha256(db.encode("utf-8")).hexdigest()[:8]
        return f"db_{digest}_knowledge"
    if safe != db:
        safe = f"{safe}_{hashlib.sha256(db.encode('utf-8')).hexdigest()[:8]}"
    # 沿用既有命名：主库 docmind → docmind_knowledge；同前缀的副本库
    # （docmind_rc/docmind_it/...）→ docmind_knowledge_<后缀>；其它库名 → <db>_knowledge。
    if safe == "docmind":
        return "docmind_knowledge"
    if safe.startswith("docmind_"):
        return f"docmind_knowledge_{safe.removeprefix('docmind_')}"
    return f"{safe}_knowledge"


def _apply_es_index_name(settings_obj: Settings) -> None:
    """未显式配置（或显式留空）时，按当前数据库名派生本库专属 ES 索引名。"""
    explicit = "ELASTICSEARCH_INDEX_NAME" in settings_obj.model_fields_set
    value = (settings_obj.ELASTICSEARCH_INDEX_NAME or "").strip()
    if explicit and value:
        logger.info("ELASTICSEARCH_INDEX_NAME=%s（显式配置）", value)
        return
    derived = _derive_es_index_name(settings_obj.DATABASE_URL)
    object.__setattr__(settings_obj, "ELASTICSEARCH_INDEX_NAME", derived)
    logger.info("ELASTICSEARCH_INDEX_NAME=%s（按库名派生）", derived)


def validate_webhook_runtime(settings_obj: Settings) -> None:
    """Webhook fail-closed 启动校验（issue #478）。

    放在 load_settings 的最终对象上，而不是任何单个入口：``python -m app
    --profile worker/headless/sdk/acp``、``uvicorn app.main:app``、
    ``start_worker.py`` 与测试临时库都会经过这里。``WEBHOOKS_ENABLED=true``
    时必须有合法的独立 Fernet key；否则抛 ``ConfigError``（CLI 退出码 2 /
    web 启动失败），绝不带着"启用了但无法加解密 secret"的状态运行。
    """
    if not getattr(settings_obj, "WEBHOOKS_ENABLED", False):
        return
    key = (getattr(settings_obj, "WEBHOOK_ENCRYPTION_KEY", "") or "").strip()
    if not key:
        raise ConfigError(
            "settings.WEBHOOK_ENCRYPTION_KEY",
            "WEBHOOKS_ENABLED=true 时必须配置 WEBHOOK_ENCRYPTION_KEY（独立 Fernet key，fail-closed）",
        )
    try:
        from cryptography.fernet import Fernet

        Fernet(key.encode("utf-8"))
    except Exception as exc:
        raise ConfigError(
            "settings.WEBHOOK_ENCRYPTION_KEY",
            f"不是合法的 Fernet key: {exc}",
        ) from exc


def validate_outbound_webhook_runtime(settings_obj: Settings) -> None:
    """出站 Webhook fail-closed 启动校验（批次四十）。

    ``OUTBOUND_WEBHOOKS_ENABLED=true`` 时必须配置合法 Fernet key
    （复用入站 webhook 的 ``WEBHOOK_ENCRYPTION_KEY``）。出站签名 secret 只存
    密文；密钥缺失时宁可启动失败，也不带着"启用了但无法加密 secret"的状态运行。

    关闭时（默认）不消费该字段，不给既有部署增加必填项。
    """
    if not getattr(settings_obj, "OUTBOUND_WEBHOOKS_ENABLED", False):
        return
    key = (getattr(settings_obj, "WEBHOOK_ENCRYPTION_KEY", "") or "").strip()
    if not key:
        raise ConfigError(
            "settings.WEBHOOK_ENCRYPTION_KEY",
            "OUTBOUND_WEBHOOKS_ENABLED=true 时必须配置 WEBHOOK_ENCRYPTION_KEY"
            "（出站 webhook secret 的 Fernet key，fail-closed）",
        )
    try:
        from cryptography.fernet import Fernet

        Fernet(key.encode("utf-8"))
    except Exception as exc:
        raise ConfigError(
            "settings.WEBHOOK_ENCRYPTION_KEY",
            f"不是合法的 Fernet key: {exc}",
        ) from exc


def validate_im_runtime(settings_obj: Settings) -> None:
    """IM 网关 fail-closed 启动校验（批次五十七）。

    ``IM_GATEWAY_ENABLED=true`` 时必须配置合法且**独立**的 Fernet key
    （``IM_ENCRYPTION_KEY``）：渠道密钥与事件正文加密都依赖它，缺失/非法时
    宁可启动失败，也不带着“启用了但无法加解密”的状态运行。

    关闭时（默认）不消费该字段，不给既有部署增加必填项。
    """
    if not getattr(settings_obj, "IM_GATEWAY_ENABLED", False):
        return
    key = (getattr(settings_obj, "IM_ENCRYPTION_KEY", "") or "").strip()
    if not key:
        raise ConfigError(
            "settings.IM_ENCRYPTION_KEY",
            "IM_GATEWAY_ENABLED=true 时必须配置 IM_ENCRYPTION_KEY（独立 Fernet key，fail-closed）",
        )
    try:
        from cryptography.fernet import Fernet

        Fernet(key.encode("utf-8"))
    except Exception as exc:
        raise ConfigError(
            "settings.IM_ENCRYPTION_KEY",
            f"不是合法的 Fernet key: {exc}",
        ) from exc
    # 独立密钥纪律：IM key 不得与 JWT/webhook/SSO key 复用。
    for other_field in (
        "JWT_SECRET_KEY",
        "SECRET_KEY",
        "WEBHOOK_ENCRYPTION_KEY",
        "SSO_ENCRYPTION_KEY",
    ):
        other = (getattr(settings_obj, other_field, "") or "").strip()
        if other and key == other:
            raise ConfigError(
                "settings.IM_ENCRYPTION_KEY",
                f"IM_ENCRYPTION_KEY 不得与 {other_field} 复用（独立数据密钥纪律）",
            )


def validate_sso_runtime(settings_obj: Settings) -> None:
    """企业 SSO fail-closed 启动校验（批次十九）。

    ``SSO_ENABLED=true`` 时必须同时具备：

    - 合法且独立的 Fernet key（``SSO_ENCRYPTION_KEY``）：否则 client secret
      无法加解密，宁可启动失败；
    - ``PUBLIC_BASE_URL`` / ``FRONTEND_URL``：均为绝对 http(s) URL，且生产
      环境必须 HTTPS（localhost 开发例外）。前者用于固定 OIDC redirect_uri
      ——绝不从请求 Host 头拼接；后者是回调成功后唯一允许的跳转目标；
    - 可选的 ``SSO_ALLOWED_ISSUERS``：逗号分隔的 HTTPS issuer allowlist，
      任一非法条目直接失败（避免拼写错误让 allowlist 静默失效）。

    关闭时（默认）不消费这些字段，不给既有部署增加必填项。
    """
    if not getattr(settings_obj, "SSO_ENABLED", False):
        return

    from app.core.outbound_url import OutboundUrlError, parse_outbound_url

    key = (getattr(settings_obj, "SSO_ENCRYPTION_KEY", "") or "").strip()
    if not key:
        raise ConfigError(
            "settings.SSO_ENCRYPTION_KEY",
            "SSO_ENABLED=true 时必须配置 SSO_ENCRYPTION_KEY（独立 Fernet key，fail-closed）",
        )
    try:
        from cryptography.fernet import Fernet

        Fernet(key.encode("utf-8"))
    except Exception as exc:
        raise ConfigError(
            "settings.SSO_ENCRYPTION_KEY",
            f"不是合法的 Fernet key: {exc}",
        ) from exc

    # 独立密钥纪律：SSO key 绝不能与 JWT / webhook key 复用（任一泄露会横向扩散）。
    for other_field in ("JWT_SECRET_KEY", "SECRET_KEY", "WEBHOOK_ENCRYPTION_KEY"):
        other = (getattr(settings_obj, other_field, "") or "").strip()
        if other and key == other:
            raise ConfigError(
                "settings.SSO_ENCRYPTION_KEY",
                f"SSO_ENCRYPTION_KEY 不得与 {other_field} 相同（必须独立）",
            )

    allow_localhost = bool(getattr(settings_obj, "SSO_ALLOW_LOCALHOST", False))
    for field in ("PUBLIC_BASE_URL", "FRONTEND_URL"):
        value = (getattr(settings_obj, field, "") or "").strip()
        if not value:
            raise ConfigError(
                f"settings.{field}",
                f"SSO_ENABLED=true 时必须配置 {field}（绝对 URL）",
            )
        try:
            # 默认严格 HTTPS；只有显式 SSO_ALLOW_LOCALHOST=true 才允许本地 http。
            parse_outbound_url(value, allow_localhost_http=allow_localhost)
        except OutboundUrlError as exc:
            raise ConfigError(f"settings.{field}", f"不是合法的 HTTPS URL: {exc}") from exc

    allowlist = (getattr(settings_obj, "SSO_ALLOWED_ISSUERS", "") or "").strip()
    for item in (part.strip() for part in allowlist.split(",")):
        if not item:
            continue
        try:
            parse_outbound_url(item)
        except OutboundUrlError as exc:
            raise ConfigError(
                "settings.SSO_ALLOWED_ISSUERS",
                f"allowlist 条目 {item!r} 非法: {exc}",
            ) from exc


# ──────────────────────────────────────────────────────────────
# 打码与 hash
# ──────────────────────────────────────────────────────────────


def _mask_url_password(value: str) -> str:
    return _URL_PASSWORD_RE.sub(r"\1***\3", value)


def mask_secrets(values: dict[str, Any]) -> dict[str, Any]:
    """返回打码后的新映射：secret 字段 → ``***``；URL 密码段 → ``***``。"""
    masked: dict[str, Any] = {}
    for key, value in values.items():
        is_nonempty_str = isinstance(value, str) and bool(value)
        if is_nonempty_str and (key.endswith(_SECRET_SUFFIXES) or key in _JSON_SECRET_FIELDS):
            masked[key] = "***"
        elif key in _URL_SECRET_FIELDS and is_nonempty_str:
            masked[key] = _mask_url_password(value)
        else:
            masked[key] = value
    return masked


def config_hash(payload: dict[str, Any]) -> str:
    """配置组装 hash（sha256 前 12 位）；入参必须已打码。

    约定入参为 ``{"profile": ..., "bundles": [...], "settings": {...}}``，
    使不同 profile/bundle 组合即使 settings 相同也能区分。
    """
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


# ──────────────────────────────────────────────────────────────
# 公开 API
# ──────────────────────────────────────────────────────────────


def load_settings(profile: str | None = None, patches: list[str] | None = None) -> Settings:
    """按优先级合并并构造 ``Settings``；结果缓存。``profile=None`` → ``web``。"""
    global _settings, _active_profile, _active_spec, _active_patches

    name = validate_profile_name(profile or "web")
    requested_patches = list(patches or [])
    if _settings is not None:
        if _active_profile != name:
            raise ConfigError(
                f"profile.{name}",
                f"配置已按 profile={_active_profile} 加载，同一进程不能切换 profile",
            )
        # patches=None 表示「调用方未指定」，不参与一致性检查（如 build_app 的内部调用）；
        # 显式传入的 patch 列表与已应用的不一致时必须失败，绝不静默返回旧对象。
        if patches is not None and requested_patches != _active_patches:
            raise ConfigError(
                "patch",
                "配置已加载，本次传入的 patch 列表与已应用的不一致"
                f"（已应用 {_active_patches}，本次 {requested_patches}）",
            )
        return _settings

    spec = _load_profile_spec(name)

    merged = _load_layer_settings(CONFIG_DIR / "base.yaml")
    for bundle in spec.bundles:
        merged = deep_merge(merged, _load_layer_settings(CONFIG_DIR / "bundles" / f"{bundle}.yaml"))
    merged = deep_merge(merged, spec.settings)

    merged = apply_patches(merged, _load_patches(requested_patches))
    # 补丁可以 insert 新键：最终 YAML 层键必须仍落在 Settings.model_fields 内
    # （否则 Settings 的 extra="ignore" 会静默吞掉拼写错误）。
    validate_settings_map(merged, origin="merged profile")

    merged = deep_merge(merged, _environment_layer())
    settings_obj = _build_settings(merged)
    _apply_hardware_tier(settings_obj)
    _apply_es_index_name(settings_obj)
    validate_webhook_runtime(settings_obj)
    validate_outbound_webhook_runtime(settings_obj)
    validate_im_runtime(settings_obj)
    validate_sso_runtime(settings_obj)

    _settings = settings_obj
    _active_profile = name
    _active_spec = spec
    _active_patches = requested_patches

    assembly = {
        "profile": name,
        "bundles": list(spec.bundles),
        "settings": mask_secrets(settings_obj.model_dump()),
    }
    logger.info(
        "config profile=%s bundles=%s config_hash=%s",
        name,
        ",".join(spec.bundles),
        config_hash(assembly),
    )
    return settings_obj


def get_settings() -> Settings:
    """返回缓存设置；未加载时按默认 profile（web）加载。"""
    if _settings is None:
        return load_settings()
    return _settings


def reset_settings() -> None:
    """清缓存并重置惰性代理（仅测试与显式重载使用）。"""
    global _settings, _active_profile, _active_spec, _active_patches
    _settings = None
    _active_profile = None
    _active_spec = None
    _active_patches = []
    from app.core.config import settings as _proxy

    reset = getattr(_proxy, "_reset", None)
    if callable(reset):
        reset()


def get_active_profile() -> str:
    """已加载的 profile 名；未加载时默认 ``web``（与 ``--profile`` 缺省一致）。"""
    return _active_profile or "web"


def get_active_entrypoint() -> str:
    """已加载 profile 的入口类型；未加载时默认 ``web``。"""
    return _active_spec.entrypoint if _active_spec is not None else "web"


def get_active_bundles() -> list[str]:
    """已加载 profile 的 bundle 列表；未加载时返回 web 的默认组合。"""
    if _active_spec is not None:
        return list(_active_spec.bundles)
    return ["core", "rag", "agent", "observability"]


__all__ = [
    "BACKEND_DIR",
    "CONFIG_DIR",
    "config_hash",
    "get_active_bundles",
    "get_active_entrypoint",
    "get_active_profile",
    "get_settings",
    "load_settings",
    "mask_secrets",
    "reset_settings",
    "validate_im_runtime",
    "validate_outbound_webhook_runtime",
    "validate_webhook_runtime",
]
