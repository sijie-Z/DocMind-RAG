"""技能优先级解析（批次六十 B）——单一真源，文档与测试共同固定。

三层技能来源：

1. **个人草稿**（``user_skill_drafts``）：作者私有工作区；**永不进入运行时**。
   只有提交 → 组织评审通过 → 管理员启用后，才会以组织技能身份生效。
2. **curated 全局技能**（``skills/*/SKILL.md``）：文件系统加载的背景索引，
   作为全局基线，按需经 ``load_skill_reference`` 渐进加载。
3. **组织已批准技能**（``org_skill`` approved + enabled）：按触发短语命中，
   向规划步骤注入工具序列；代表组织治理后的显式覆盖。

优先级（数值越大越优先）：

- personal draft = 0（无运行时效果）
- curated global = 1（背景索引）
- org approved = 2（触发覆盖；同名冲突时组织技能胜出，curated 条目被遮蔽）

冲突时记录来源：返回 ``shadowed_curated`` 列出被组织技能遮蔽的 curated
名称，``personal_drafts_applied`` 恒为 False，便于审计/测试断言。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

PRECEDENCE_PERSONAL_DRAFT = 0
PRECEDENCE_CURATED = 1
PRECEDENCE_ORG_APPROVED = 2

SOURCE_PERSONAL_DRAFT = "personal_draft"
SOURCE_CURATED = "curated"
SOURCE_ORG_APPROVED = "org_approved"


@dataclass(frozen=True)
class EffectiveSkill:
    """解析后的有效技能条目（只含目录展示所需字段）。"""

    name: str
    source: str
    precedence: int
    description: str = ""
    reference_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "source": self.source,
            "precedence": self.precedence,
            "description": self.description,
            "reference_count": self.reference_count,
        }


def merge_effective_catalog(
    *,
    org_skills: list[dict[str, Any]],
    curated_skills: list[dict[str, Any]],
    personal_drafts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """合并三层目录并应用优先级。

    ``org_skills`` 必须已由调用方过滤为 approved + enabled（本函数不读库、
    不猜测审核状态）。``personal_drafts`` 只用于显式证明「不生效」：即使传入，
    也绝不进入 ``effective``。
    """
    org_names = {
        str(item.get("name") or "").casefold()
        for item in org_skills
        if str(item.get("name") or "").strip()
    }
    effective: list[EffectiveSkill] = []
    shadowed: list[str] = []
    for item in org_skills:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        effective.append(
            EffectiveSkill(
                name=name,
                source=SOURCE_ORG_APPROVED,
                precedence=PRECEDENCE_ORG_APPROVED,
                description=str(item.get("description") or ""),
            )
        )
    curated_seen: set[str] = set()
    for item in curated_skills:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        key = name.casefold()
        if key in curated_seen:
            continue
        curated_seen.add(key)
        if key in org_names:
            # 组织治理后的显式技能优先；curated 同名词条被遮蔽并留痕。
            shadowed.append(name)
            continue
        effective.append(
            EffectiveSkill(
                name=name,
                source=SOURCE_CURATED,
                precedence=PRECEDENCE_CURATED,
                description=str(item.get("description") or ""),
                reference_count=int(item.get("reference_count") or 0),
            )
        )
    effective.sort(key=lambda entry: (-entry.precedence, entry.name.casefold()))

    drafts = personal_drafts or []
    return {
        "effective": [entry.to_dict() for entry in effective],
        "shadowed_curated": shadowed,
        # 个人草稿永远是作者私有工作区：即使传入也不参与有效目录。
        "personal_drafts_applied": False,
        "personal_draft_count": len(drafts),
    }


async def get_effective_catalog(
    session: AsyncSession,
    *,
    organization_id: int,
    personal_drafts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """读取运行时有效目录（组织已启用技能 + curated），应用优先级合并。"""
    from app.agent.curated_skills import curated_skill_registry
    from app.services import org_skill_service

    org_skills = await org_skill_service.list_runtime_skills(
        session, organization_id=organization_id
    )
    curated_skill_registry.load_all()
    curated = curated_skill_registry.list_summaries()
    return merge_effective_catalog(
        org_skills=org_skills,
        curated_skills=curated,
        personal_drafts=personal_drafts,
    )


__all__ = [
    "PRECEDENCE_CURATED",
    "PRECEDENCE_ORG_APPROVED",
    "PRECEDENCE_PERSONAL_DRAFT",
    "EffectiveSkill",
    "get_effective_catalog",
    "merge_effective_catalog",
]
