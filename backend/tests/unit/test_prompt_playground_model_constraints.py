"""Prompt Playground 模型层唯一约束（Base.metadata.create_all，不经 Alembic）。

覆盖变异 m9b：只检查 Alembic 迁移 schema 时，删除 ORM 模型上的
``(variant_id, case_id)`` 唯一约束仍会全绿；本用例直接在模型元数据建表
（与测试/本地 SQLite 同路径）验证重复插入被数据库拒绝。
"""

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.core.database import Base
from app.models.organization import Organization
from app.models.prompt_playground import (
    PromptExperiment,
    PromptExperimentPromotion,
    PromptVariant,
    PromptVariantRun,
)
from app.models.user import User

ORG = 1
USER = 1


@pytest.mark.asyncio
async def test_variant_case_unique_constraint_rejects_duplicate(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'model-unique.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as db:
            db.add(Organization(id=ORG, name="Org", owner_id=0))
            db.add(
                User(
                    id=USER,
                    username="model-user",
                    email="model@example.com",
                    hashed_password="x",
                    is_active=True,
                    organization_id=ORG,
                )
            )
            db.add(
                PromptExperiment(
                    id="exp-1",
                    organization_id=ORG,
                    name="唯一约束实验",
                    description=None,
                    dataset_json={"kind": "custom", "cases": [{"case_id": "c1", "question": "q"}]},
                    dataset_hash="h" * 64,
                    dataset_case_count=1,
                    status="draft",
                    created_by=USER,
                )
            )
            db.add(
                PromptVariant(
                    id="var-1",
                    experiment_id="exp-1",
                    organization_id=ORG,
                    name="v1",
                    prompt_text="p",
                    model="deepseek-chat",
                    params={"temperature": 0.7, "top_p": 1.0, "max_tokens": 64},
                    created_by=USER,
                )
            )
            await db.commit()

        async with maker() as db:
            db.add(
                PromptVariantRun(
                    id="run-1",
                    organization_id=ORG,
                    variant_id="var-1",
                    case_id="c1",
                    case_index=0,
                    status="completed",
                )
            )
            await db.commit()

        # 同一 (variant_id, case_id) 第二次插入必须被数据库拒绝。
        async with maker() as db:
            db.add(
                PromptVariantRun(
                    id="run-2",
                    organization_id=ORG,
                    variant_id="var-1",
                    case_id="c1",
                    case_index=0,
                    status="completed",
                )
            )
            with pytest.raises(IntegrityError):
                await db.commit()
            await db.rollback()

        # 同一变体的不同 case 正常可插（约束不是过度收紧）。
        async with maker() as db:
            db.add(
                PromptVariantRun(
                    id="run-3",
                    organization_id=ORG,
                    variant_id="var-1",
                    case_id="c2",
                    case_index=1,
                    status="completed",
                )
            )
            await db.commit()
            count = (await db.execute(select(func.count(PromptVariantRun.id)))).scalar()
        assert count == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_promotion_ledger_unique_constraint_rejects_duplicate(tmp_path):
    """提升台账模型层唯一键：重复 (experiment_id, variant_id) 必须被拒绝。

    并发提升测试依赖调度顺序；这里直接对模型元数据建表并顺序插入，确定性
    证明唯一约束存在（删除模型约束的变异每次都会 RED）。
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'promotion-unique.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as db:
            db.add(Organization(id=ORG, name="Org", owner_id=0))
            db.add(
                User(
                    id=USER,
                    username="promo-user",
                    email="promo@example.com",
                    hashed_password="x",
                    is_active=True,
                    organization_id=ORG,
                )
            )
            db.add(
                PromptExperiment(
                    id="exp-1",
                    organization_id=ORG,
                    name="台账实验",
                    description=None,
                    dataset_json={"kind": "custom", "cases": [{"case_id": "c1", "question": "q"}]},
                    dataset_hash="h" * 64,
                    dataset_case_count=1,
                    status="completed",
                    created_by=USER,
                )
            )
            for variant_id, name in (("var-1", "v1"), ("var-2", "v2")):
                db.add(
                    PromptVariant(
                        id=variant_id,
                        experiment_id="exp-1",
                        organization_id=ORG,
                        name=name,
                        prompt_text="p",
                        model="deepseek-chat",
                        params={"temperature": 0.7, "top_p": 1.0, "max_tokens": 64},
                        created_by=USER,
                    )
                )
            await db.commit()

        async with maker() as db:
            db.add(
                PromptExperimentPromotion(
                    id="promo-1",
                    organization_id=ORG,
                    experiment_id="exp-1",
                    variant_id="var-1",
                    template_id=None,
                    version=2,
                    created_new_template=False,
                    created_by=USER,
                )
            )
            await db.commit()

        # 同一 (experiment_id, variant_id) 第二次插入必须被拒绝。
        async with maker() as db:
            db.add(
                PromptExperimentPromotion(
                    id="promo-2",
                    organization_id=ORG,
                    experiment_id="exp-1",
                    variant_id="var-1",
                    template_id=None,
                    version=2,
                    created_new_template=False,
                    created_by=USER,
                )
            )
            with pytest.raises(IntegrityError):
                await db.commit()
            await db.rollback()

        # 不同 variant 的台账行正常可插（约束不是过度收紧）。
        async with maker() as db:
            db.add(
                PromptExperimentPromotion(
                    id="promo-3",
                    organization_id=ORG,
                    experiment_id="exp-1",
                    variant_id="var-2",
                    template_id=None,
                    version=2,
                    created_new_template=False,
                    created_by=USER,
                )
            )
            await db.commit()
            count = (await db.execute(select(func.count(PromptExperimentPromotion.id)))).scalar()
        assert count == 2
    finally:
        await engine.dispose()
