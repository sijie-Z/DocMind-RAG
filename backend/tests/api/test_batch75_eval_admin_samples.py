"""批次七十五 H-03：在线采样数据是管理员专属，普通成员不得导入/推进。

变异点：删除 ``add_cases_from_source`` 的 online+admin 检查或
``promote_samples`` 的 admin 检查 → 普通成员读取到组织采样 payload（红）。
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.exceptions import AuthorizationError
from app.models import Base
from app.models.eval_platform import EvalOnlineSample
from app.services import eval_platform_service as service


@pytest.fixture()
async def eval_env(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'eval75.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        db.add_all(
            [
                EvalOnlineSample(
                    organization_id=1,
                    source="chat",
                    sample_rate=0.5,
                    status="pending",
                    payload_json={"input": "org secret question", "context": "admin-only"},
                    payload_hash="hash-1",
                    source_ref="chat:1",
                ),
                EvalOnlineSample(
                    organization_id=1,
                    source="agent",
                    sample_rate=0.5,
                    status="pending",
                    payload_json={"input": "another secret", "context": "admin-only"},
                    payload_hash="hash-2",
                    source_ref="agent:1",
                ),
            ]
        )
        await db.commit()
    yield factory
    await engine.dispose()


async def _personal_dataset(factory, *, user_id: int = 7) -> int:
    async with factory() as db:
        dataset = await service.create_dataset(
            db,
            organization_id=1,
            user_id=user_id,
            is_admin=False,
            name=f"personal-{user_id}",
            description=None,
            scope="personal",
        )
        return dataset["id"]


@pytest.mark.asyncio
async def test_member_cannot_import_online_samples(eval_env):
    factory = eval_env
    dataset_id = await _personal_dataset(factory)

    async with factory() as db:
        with pytest.raises(AuthorizationError):
            await service.add_cases_from_source(
                db,
                organization_id=1,
                dataset_id=dataset_id,
                user_id=7,
                is_admin=False,
                source="online",
                source_ids=None,
                limit=10,
            )
        await db.rollback()

    # 普通成员自己的数据集里不应出现任何在线采样内容。
    async with factory() as db:
        listing = await service.list_cases(
            db,
            organization_id=1,
            dataset_id=dataset_id,
            user_id=7,
            is_admin=False,
            page=1,
            page_size=50,
        )
    assert listing["total"] == 0


@pytest.mark.asyncio
async def test_member_cannot_promote_online_samples(eval_env):
    factory = eval_env
    dataset_id = await _personal_dataset(factory)

    async with factory() as db:
        sample_ids = [
            row.id for row in (await db.execute(select(EvalOnlineSample))).scalars().all()
        ]
        assert sample_ids
        with pytest.raises(AuthorizationError):
            await service.promote_samples(
                db,
                organization_id=1,
                dataset_id=dataset_id,
                sample_ids=sample_ids,
                user_id=7,
                is_admin=False,
            )
        await db.rollback()

    async with factory() as db:
        samples = (await db.execute(select(EvalOnlineSample))).scalars().all()
        assert all(sample.dataset_case_id is None for sample in samples)


@pytest.mark.asyncio
async def test_admin_can_import_and_promote_online_samples(eval_env):
    factory = eval_env
    async with factory() as db:
        dataset = await service.create_dataset(
            db,
            organization_id=1,
            user_id=1,
            is_admin=True,
            name="org-dataset",
            description=None,
            scope="org",
        )
    imported = None
    async with factory() as db:
        imported = await service.add_cases_from_source(
            db,
            organization_id=1,
            dataset_id=dataset["id"],
            user_id=1,
            is_admin=True,
            source="online",
            source_ids=None,
            limit=10,
        )
    assert imported["imported"] == 2

    # 管理员仍可推进另一数据集中的样本（同一 case_key 已在首个数据集存在，
    # 这里换一个目标数据集避免唯一键冲突）。
    async with factory() as db:
        target = await service.create_dataset(
            db,
            organization_id=1,
            user_id=1,
            is_admin=True,
            name="org-dataset-2",
            description=None,
            scope="org",
        )
    async with factory() as db:
        sample = (await db.execute(select(EvalOnlineSample).limit(1))).scalar_one()
    async with factory() as db:
        promoted = await service.promote_samples(
            db,
            organization_id=1,
            dataset_id=target["id"],
            sample_ids=[sample.id],
            user_id=1,
            is_admin=True,
        )
    assert promoted["promoted"] == 1


@pytest.mark.asyncio
async def test_org_deletion_blocked_by_eval_tables(eval_env):
    """批次七十五 M-16：组织删除预检必须覆盖批次七十三评测表。"""
    from app.exceptions import ConflictError
    from app.models.organization import Organization
    from app.services.organization_service import organization_service

    factory = eval_env
    async with factory() as db:
        db.add(Organization(id=11, name="Eval Org", owner_id=1))
        await db.commit()
    async with factory() as db:
        db.add(
            EvalOnlineSample(
                organization_id=11,
                source="chat",
                sample_rate=0.5,
                status="pending",
                payload_json={"input": "x"},
                payload_hash="org-delete-hash",
                source_ref="chat:2",
            )
        )
        await db.commit()

    async with factory() as db:
        with pytest.raises(ConflictError) as exc:
            await organization_service.delete_organization_thoroughly(db, 11)
        assert "在线采样样本" in str(exc.value)
        await db.rollback()
