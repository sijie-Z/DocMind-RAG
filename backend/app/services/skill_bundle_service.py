"""技能包导入/导出（批次六十 C）。

包格式（JSON；zip 是同构容器）：

    {
      "manifest": {
        "format": "docmind.skill.bundle",
        "schema_version": 1,
        "name": "...", "description": "...", "version": 3,
        "triggers": ["..."], "tools": ["..."],
        "payload_sha256": "<64 hex>",
        "script": {"entry": "main.py", "sha256": "<64 hex>"} | null
      },
      "skill_md": "---\\nname: ...\\n---\\n...",
      "script": {"entry": "main.py", "source": "..."} | null
    }

安全边界：

- **有界**：导入请求体 ≤8MB（端点读取原始字节后先判长再解析 JSON）；整包
  ≤5MB；guide ≤512KB；脚本 ≤60KB；zip 解压总量 ≤1MB、条目 ≤10、脚本条目
  恰好 0 或 1 个；zip 条目名白名单（``manifest.json`` / ``SKILL.md`` /
  ``scripts/<safe>.py``），拒绝绝对路径、``..``、反斜杠与重复条目
  （zip-slip / zip-bomb）；损坏/不受支持的 zip 一律收敛为 400；
- **完整性**：manifest 的 payload sha256 必须等于服务端规范化重算值；脚本
  哈希同理；SKILL.md 必须与结构化 payload 确定性生成的内容完全一致；
- **不自动启用**：导入只创建/追加 **pending** 版本，绝不写 enabled 指针；
- **秘密**：名称/说明/触发词/脚本均经过现有秘密扫描；导出时再复验一次，
  命中即拒绝导出（不静默脱敏）；
- **跨组织**：目标组织由端点显式解析并授权；本服务只接收已授权的 org id。
"""

from __future__ import annotations

import io
import json
import re
import zipfile
import zlib
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.org_skill import OrgSkill, OrgSkillVersion
from app.services import org_skill_service as skill_service
from app.services.organization_settings_service import organization_settings_service

BUNDLE_FORMAT = "docmind.skill.bundle"
BUNDLE_SCHEMA_VERSION = 1
MAX_BUNDLE_BYTES = 5 * 1024 * 1024
# 导入 HTTP 请求体上限（JSON 或 base64 zip）。端点必须在 Pydantic/JSON 解析
# 之前按原始字节拒绝，避免超大体在解析阶段吃满内存。
MAX_IMPORT_REQUEST_BYTES = 8 * 1024 * 1024
# SKILL.md 在 zip 内允许到 512KB；导入仍会与结构化 payload 的确定性投影
# 逐字节比对，超出实际生成大小的指南必然被拒绝。上限留足余量是为了让
# 「解压总量 ≤1MB」的 zip-bomb 守卫对 8 个合法脚本 + 1 份较大指南的组合
# 可达、可测（见 test_zip_bomb_total_uncompressed_guard）。
MAX_GUIDE_BYTES = 512 * 1024
MAX_MANIFEST_BYTES = 256 * 1024
MAX_ZIP_ENTRIES = 10
MAX_ZIP_UNCOMPRESSED = 1024 * 1024

_ZIP_ENTRY_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}\.py$")
_MANIFEST_KEYS = frozenset(
    {
        "format",
        "schema_version",
        "name",
        "description",
        "version",
        "triggers",
        "tools",
        "payload_sha256",
        "script",
    }
)
_SCRIPT_MANIFEST_KEYS = frozenset({"entry", "sha256"})
_BUNDLE_KEYS = frozenset({"manifest", "skill_md", "script"})


class SkillBundleError(ValidationError):
    """技能包校验失败（机器码 SKILL_BUNDLE_INVALID）。"""

    error_code = "SKILL_BUNDLE_INVALID"


def _canonical_size(value: Any) -> int:
    return len(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )


def build_skill_md(*, name: str, description: str | None, payload: dict[str, Any]) -> str:
    """从结构化 payload 确定性生成 SKILL.md（导入时逐字节复验）。"""
    triggers = list(payload.get("trigger_phrases") or [])
    tools = [
        item.get("tool_name")
        for item in (payload.get("tool_sequence") or [])
        if isinstance(item, dict) and item.get("tool_name")
    ]
    description_line = json.dumps(description or "", ensure_ascii=False)
    lines = [
        "---",
        f"name: {json.dumps(name, ensure_ascii=False)}",
        f"description: {description_line}",
        "---",
        "",
        f"# {name}",
        "",
        "## 触发短语",
        "",
    ]
    lines.extend(f"- {phrase}" for phrase in triggers)
    lines.extend(["", "## 工具序列", ""])
    lines.extend(f"{index + 1}. `{tool}`" for index, tool in enumerate(tools))
    lines.append("")
    return "\n".join(lines)


def _validate_manifest(manifest: Any) -> dict[str, Any]:
    if not isinstance(manifest, dict):
        raise SkillBundleError("manifest 必须是对象", field="manifest")
    if set(manifest) != _MANIFEST_KEYS:
        extra = sorted(set(manifest) - _MANIFEST_KEYS)
        missing = sorted(_MANIFEST_KEYS - set(manifest))
        raise SkillBundleError(
            f"manifest 键集非法（多余: {extra or '无'}；缺失: {missing or '无'}）",
            field="manifest",
        )
    if manifest.get("format") != BUNDLE_FORMAT:
        raise SkillBundleError("不支持的技能包格式", field="manifest.format")
    if manifest.get("schema_version") != BUNDLE_SCHEMA_VERSION:
        raise SkillBundleError(
            f"schema_version 必须为 {BUNDLE_SCHEMA_VERSION}", field="manifest.schema_version"
        )
    version = manifest.get("version")
    if version is not None and (
        not isinstance(version, int) or isinstance(version, bool) or version < 1
    ):
        raise SkillBundleError("manifest.version 必须是正整数或 null", field="manifest.version")
    digest = manifest.get("payload_sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise SkillBundleError(
            "payload_sha256 必须是 64 位小写十六进制", field="manifest.payload_sha256"
        )
    script_meta = manifest.get("script")
    if script_meta is not None:
        if not isinstance(script_meta, dict) or set(script_meta) != _SCRIPT_MANIFEST_KEYS:
            raise SkillBundleError(
                "manifest.script 必须是 {entry, sha256}", field="manifest.script"
            )
        entry = script_meta.get("entry")
        script_sha = script_meta.get("sha256")
        if not isinstance(entry, str) or not _ZIP_ENTRY_RE.match(entry):
            raise SkillBundleError("manifest.script.entry 非法", field="manifest.script.entry")
        if not isinstance(script_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", script_sha):
            raise SkillBundleError(
                "manifest.script.sha256 必须是 64 位小写十六进制",
                field="manifest.script.sha256",
            )
    return manifest


def export_bundle(
    *,
    skill: OrgSkill,
    version: OrgSkillVersion,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """构造可分发包；任何秘密/非法内容命中即拒绝导出（fail-closed）。"""
    # 再复验一次存储内容：旧行/带外写入也不允许把秘密导出。
    try:
        name = skill_service.normalize_name(skill.name)
        description = skill_service.normalize_description(skill.description)
        normalized = skill_service.normalize_payload(payload)
    except ValidationError as exc:
        raise ConflictError(
            "技能内容不再满足导出校验规则，拒绝导出",
            error_code="SKILL_EXPORT_REJECTED",
        ) from exc
    script_bundle = None
    script_manifest = None
    if version.script_entry is not None:
        try:
            script = skill_service.normalize_script(
                {"entry": version.script_entry, "source": version.script_source}
            )
        except ValidationError as exc:
            raise ConflictError(
                "技能脚本不再满足导出校验规则，拒绝导出",
                error_code="SKILL_EXPORT_REJECTED",
            ) from exc
        script = skill_service.normalize_script(
            {"entry": version.script_entry, "source": version.script_source}
        )
        if script is None:  # pragma: no cover — entry 非空时 normalize 必返回
            raise ConflictError("技能脚本内容为空", error_code="SKILL_EXPORT_REJECTED")
        script_bundle = {"entry": script["entry"], "source": script["source"]}
        script_manifest = {"entry": script["entry"], "sha256": script["sha256"]}
    skill_md = build_skill_md(name=name, description=description, payload=normalized)
    if len(skill_md.encode("utf-8")) > MAX_GUIDE_BYTES:
        raise ConflictError("生成的技术说明超出导出上限", error_code="SKILL_EXPORT_TOO_LARGE")
    manifest = {
        "format": BUNDLE_FORMAT,
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "name": name,
        "description": description,
        "version": version.version_no,
        "triggers": list(normalized["trigger_phrases"]),
        "tools": [step["tool_name"] for step in normalized["tool_sequence"]],
        "payload_sha256": version.payload_sha256,
        "script": script_manifest,
    }
    return {"manifest": manifest, "skill_md": skill_md, "script": script_bundle}


async def export_skill_bundle(
    session: AsyncSession,
    *,
    organization_id: int,
    skill_id: str,
    version_no: int | None = None,
) -> dict[str, Any]:
    """导出指定版本；缺省 = 当前启用版本，否则最近 approved，否则 409。"""
    skill = (
        await session.execute(
            select(OrgSkill).where(
                OrgSkill.id == skill_id,
                OrgSkill.organization_id == organization_id,
            )
        )
    ).scalar_one_or_none()
    if skill is None:
        raise NotFoundError("技能不存在", resource="org_skill", resource_id=skill_id)
    target = version_no
    if target is None:
        target = skill.enabled_version_no
    if target is None:
        # 最近 approved 版本（不导出 pending/rejected）。
        stmt = (
            select(OrgSkillVersion.version_no)
            .where(
                OrgSkillVersion.skill_id == skill.id,
                OrgSkillVersion.organization_id == organization_id,
                OrgSkillVersion.review_status == "approved",
            )
            .order_by(OrgSkillVersion.version_no.desc())
            .limit(1)
        )
        target = (await session.execute(stmt)).scalar_one_or_none()
    if target is None:
        raise ConflictError("没有可导出的已批准版本", error_code="SKILL_EXPORT_NO_APPROVED_VERSION")
    _, version, normalized = await skill_service.load_version(
        session,
        organization_id=organization_id,
        skill_id=skill.id,
        version_no=target,
    )
    return export_bundle(skill=skill, version=version, payload=normalized)


def bundle_to_zip(bundle: dict[str, Any]) -> bytes:
    """把包序列化为 zip；条目名固定/白名单，不拼接用户路径。"""
    manifest = bundle.get("manifest") or {}
    script = bundle.get("script")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "manifest.json",
            json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode("utf-8"),
        )
        archive.writestr("SKILL.md", str(bundle.get("skill_md") or "").encode("utf-8"))
        if isinstance(script, dict) and script.get("entry"):
            entry = script["entry"]
            if not _ZIP_ENTRY_RE.match(str(entry)):
                raise SkillBundleError("脚本入口文件名非法", field="script.entry")
            archive.writestr(f"scripts/{entry}", str(script.get("source") or "").encode("utf-8"))
    return buffer.getvalue()


def parse_bundle_archive(data: bytes) -> dict[str, Any]:
    """解析 zip 包（zip-slip / zip-bomb 防护；条目名严格白名单）。

    损坏、截断、加密或不支持的压缩算法一律收敛为 :class:`SkillBundleError`
    （端点映射 400），绝不把 ``BadZipFile``/``zlib.error`` 漏成 500。
    """
    if len(data) > MAX_BUNDLE_BYTES:
        raise SkillBundleError("技能包超过 5MB 上限", field="archive")
    if not zipfile.is_zipfile(io.BytesIO(data)):
        raise SkillBundleError("上传内容不是合法 zip 包", field="archive")
    bundle: dict[str, Any] = {"manifest": None, "skill_md": None, "script": None}
    seen: set[str] = set()
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise SkillBundleError("zip 条目数超限", field="archive")
            for info in infos:
                name = info.filename
                if (
                    not name
                    or name in seen
                    or "\\" in name
                    or name.startswith("/")
                    or ".." in name.split("/")
                ):
                    raise SkillBundleError("zip 包含非法/重复条目", field="archive")
                seen.add(name)
                if name == "manifest.json":
                    if info.file_size > MAX_MANIFEST_BYTES:
                        raise SkillBundleError("manifest 超出上限", field="archive")
                elif name == "SKILL.md":
                    if info.file_size > MAX_GUIDE_BYTES:
                        raise SkillBundleError("SKILL.md 超出上限", field="archive")
                elif name.startswith("scripts/"):
                    entry = name[len("scripts/") :]
                    if "/" in entry or not _ZIP_ENTRY_RE.match(entry):
                        raise SkillBundleError("脚本条目名非法", field="archive")
                    if info.file_size > skill_service.MAX_SCRIPT_BYTES:
                        raise SkillBundleError("脚本超出上限", field="archive")
                else:
                    raise SkillBundleError(f"zip 包含未知条目: {name}", field="archive")
                total += info.file_size
                if total > MAX_ZIP_UNCOMPRESSED:
                    raise SkillBundleError("zip 解压总量超限", field="archive")
            if "manifest.json" not in seen or "SKILL.md" not in seen:
                raise SkillBundleError("zip 缺少 manifest.json 或 SKILL.md", field="archive")
            script_names = [name for name in seen if name.startswith("scripts/")]
            if len(script_names) > 1:
                # 不允许「多个脚本里悄悄挑一个」：歧义即拒绝。
                raise SkillBundleError("zip 只能包含一个脚本条目", field="archive")
            with archive.open("manifest.json") as handle:
                try:
                    bundle["manifest"] = json.loads(handle.read().decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise SkillBundleError(
                        "manifest.json 不是合法 UTF-8 JSON", field="archive"
                    ) from exc
            with archive.open("SKILL.md") as handle:
                try:
                    bundle["skill_md"] = handle.read().decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise SkillBundleError("SKILL.md 不是合法 UTF-8", field="archive") from exc
            if script_names:
                with archive.open(script_names[0]) as handle:
                    try:
                        source = handle.read().decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise SkillBundleError("脚本不是合法 UTF-8", field="archive") from exc
                    bundle["script"] = {
                        "entry": script_names[0][len("scripts/") :],
                        "source": source,
                    }
    except SkillBundleError:
        raise
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        EOFError,
        RuntimeError,
        NotImplementedError,
        OSError,
        ValueError,
        zlib.error,
    ) as exc:
        raise SkillBundleError("zip 包损坏或不受支持", field="archive") from exc
    return bundle


async def import_bundle(
    session: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    bundle: Any,
    commit: bool = True,
) -> tuple[OrgSkill, OrgSkillVersion, bool]:
    """导入技能包 → 只写 pending 版本；返回 (skill, version, created_new)。

    目标组织由调用方（端点）显式解析并完成跨组织授权；这里不再猜测归属。
    """
    if not isinstance(bundle, dict):
        raise SkillBundleError("技能包必须是对象", field="bundle")
    if set(bundle) != _BUNDLE_KEYS:
        extra = sorted(set(bundle) - _BUNDLE_KEYS)
        missing = sorted(_BUNDLE_KEYS - set(bundle))
        raise SkillBundleError(
            f"技能包键集非法（多余: {extra or '无'}；缺失: {missing or '无'}）", field="bundle"
        )
    size = _canonical_size(bundle)
    if size > MAX_BUNDLE_BYTES:
        raise SkillBundleError("技能包超过 5MB 上限", field="bundle")
    manifest = _validate_manifest(bundle.get("manifest"))

    payload = skill_service.normalize_payload(
        {
            "schema_version": 1,
            "trigger_phrases": manifest.get("triggers"),
            "tool_sequence": [{"tool_name": name} for name in (manifest.get("tools") or [])],
        }
    )
    digest = skill_service.payload_digest(payload)
    if digest != manifest["payload_sha256"]:
        raise SkillBundleError(
            "技能包内容哈希不符（manifest.payload_sha256）",
            field="manifest.payload_sha256",
        )

    name = skill_service.normalize_name(manifest.get("name"))
    description = skill_service.normalize_description(manifest.get("description"))

    skill_md = bundle.get("skill_md")
    if not isinstance(skill_md, str):
        raise SkillBundleError("skill_md 必须是字符串", field="skill_md")
    if len(skill_md.encode("utf-8")) > MAX_GUIDE_BYTES:
        raise SkillBundleError("skill_md 超出上限", field="skill_md")
    expected_md = build_skill_md(name=name, description=description, payload=payload)
    if skill_md != expected_md:
        raise SkillBundleError("SKILL.md 与结构化 payload 不一致（拒绝隐藏内容）", field="skill_md")

    script_payload = bundle.get("script")
    manifest_script = manifest.get("script")
    normalized_script = None
    if script_payload is None:
        if manifest_script is not None:
            raise SkillBundleError("manifest 声明了脚本但包内缺少脚本", field="script")
    else:
        if manifest_script is None:
            raise SkillBundleError("包内脚本缺少 manifest 元数据", field="script")
        normalized_script = skill_service.normalize_script(script_payload)
        if (
            normalized_script is None
            or normalized_script["entry"] != manifest_script["entry"]
            or normalized_script["sha256"] != manifest_script["sha256"]
        ):
            raise SkillBundleError("脚本哈希/入口与 manifest 不符", field="script")
        if not await organization_settings_service.skill_scripts_enabled(session, organization_id):
            raise SkillBundleError(
                "目标组织未开启技能脚本（skill_scripts_enabled），不能导入脚本",
                field="script",
            )

    # 工具白名单：注册/非 hidden/非高风险已由 normalize_payload 保证；这里再叠加
    # 目标组织的 tool_whitelist 设置（NULL=不限制）。
    effective = await organization_settings_service.get_effective_settings(session, organization_id)
    whitelist = effective.get("tool_whitelist", {}).get("value")
    if whitelist is not None:
        allowed = set(whitelist)
        offending = [
            step["tool_name"]
            for step in payload["tool_sequence"]
            if step["tool_name"] not in allowed
        ]
        if offending:
            raise SkillBundleError(
                f"技能包含组织工具白名单之外的调用: {', '.join(offending)}",
                field="manifest.tools",
            )

    target_skill_id = await skill_service.find_skill_id_by_name(
        session, organization_id=organization_id, name=name
    )
    skill, version = await skill_service.create_proposal(
        session,
        organization_id=organization_id,
        user_id=user_id,
        payload=payload,
        skill_id=target_skill_id,
        name=name if target_skill_id is None else None,
        description=description if target_skill_id is None else None,
        script=(
            {"entry": normalized_script["entry"], "source": normalized_script["source"]}
            if normalized_script
            else None
        ),
        provenance_extra={
            "import": {
                "format": BUNDLE_FORMAT,
                "schema_version": BUNDLE_SCHEMA_VERSION,
                "source_version": manifest.get("version"),
                "payload_sha256": manifest["payload_sha256"],
            }
        },
        commit=commit,
    )
    return skill, version, target_skill_id is None


__all__ = [
    "BUNDLE_FORMAT",
    "BUNDLE_SCHEMA_VERSION",
    "MAX_BUNDLE_BYTES",
    "SkillBundleError",
    "bundle_to_zip",
    "build_skill_md",
    "export_bundle",
    "export_skill_bundle",
    "import_bundle",
    "parse_bundle_archive",
]
