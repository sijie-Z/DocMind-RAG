"""批次三十三：CI 契约、哨兵门控元测试与清理 spy（全部无真实服务）。

## 覆盖

1. `ci-fast.yml` / `ci-nightly.yml` 的 MinIO/Kafka 契约：镜像 digest、凭据与
   service env 一致、端口/env 名不漂移、job-wide 私网开关已移除、ci-fast job
   名称不变、nightly 名称包含 MinIO/Kafka。
2. **哨兵元测试**：在子进程中以 ``REQUIRE_MINIO_KAFKA=1``、**不设**
   ``RUN_INTEGRATION``、服务指向不可达端口运行哨兵节点，必须返回非零并输出
   服务/DB 不可达原因——证明哨兵没有被 ``RUN_INTEGRATION`` 门挡住。
3. 清理 spy：`_cleanup_bucket` 删除对象+bucket 并记录失败；`_delete_topic_best_effort`
   只删给定 topic 并记录失败；`_delete_test_rows` 在 SQLite 上删除 org/source/
   kb/user 行。
"""

from __future__ import annotations

import inspect
import logging
import os
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  # 注册全部表
import tests.integration.test_minio_kafka_e2e as e2e_mod
from app.core.database import Base
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_source import (
    ITEM_ACTIVE,
    KnowledgeSource,
    KnowledgeSourceItem,
    KnowledgeSourceSyncRun,
)
from app.models.organization import Organization
from app.models.user import User
from tests.integration.test_minio_kafka_e2e import (
    _cleanup_bucket,
    _delete_test_rows,
    _delete_topic_best_effort,
    _run_e2e_with_bucket_cleanup,
    _topic_absence_problem,
    _topic_absent_best_effort,
)

MINIO_DIGEST = "sha256:8eab66bc22c945ec72d421773d6d382ed03637fe1f66f604bc3e7d0119fdcec0"
KAFKA_DIGEST = "sha256:4ceccc577f03f51f6af8dbfda55194d0d892f4fa7913ffbded567ce3895622ed"
MINIO_IMAGE = f"cgr.dev/chainguard/minio:latest-dev@{MINIO_DIGEST}"
KAFKA_IMAGE = f"apache/kafka:3.9.1@{KAFKA_DIGEST}"

REPO_ROOT = Path(__file__).resolve().parents[3]


def _workflow(relative: str) -> dict:
    return yaml.safe_load((REPO_ROOT / relative).read_text(encoding="utf-8"))


def test_ci_fast_minio_kafka_service_contract():
    workflow = _workflow(".github/workflows/ci-fast.yml")
    job = workflow["jobs"]["integration"]
    # 必需检查名不能改；服务可以变，job 名不行。
    assert job["name"] == "Integration Tests (MySQL + Redis + ES)"

    services = job["services"]
    minio = services["minio"]
    kafka = services["kafka"]

    assert minio["image"] == MINIO_IMAGE
    assert minio["command"] == "server /data --console-address :9001"
    assert "wget" in minio["options"] and "/minio/health/live" in minio["options"]
    assert "9000:9000" in minio["ports"]

    assert kafka["image"] == KAFKA_IMAGE
    assert "kafka-topics.sh" in kafka["options"]
    assert "127.0.0.1:9092" in kafka["options"]
    assert "9092:9092" in kafka["ports"]

    env = job["env"]
    assert env["MINIO_ACCESS_KEY"] == minio["env"]["MINIO_ROOT_USER"]
    assert env["MINIO_SECRET_KEY"] == minio["env"]["MINIO_ROOT_PASSWORD"]
    assert env["MINIO_ENDPOINT"] == "localhost:9000"
    assert env["MINIO_SECURE"] == "false"
    assert env["KAFKA_BOOTSTRAP_SERVERS"] == "localhost:9092"
    assert env["RUN_INTEGRATION"] == "1"
    assert env["REQUIRE_MINIO_KAFKA"] == "1"
    # 生产默认保持 false；E2E fixture 在进程内 monkeypatch，不写进 workflow。
    assert "CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS" not in env


def test_ci_nightly_integration_contract_synced():
    workflow = _workflow(".github/workflows/ci-nightly.yml")
    job = workflow["jobs"]["backend-integration"]
    # nightly job 不是 branch-protection 必需检查，可更新名称以反映真实服务。
    assert "MinIO" in job["name"] and "Kafka" in job["name"]

    services = job["services"]
    minio = services["minio"]
    kafka = services["kafka"]
    assert minio["image"] == MINIO_IMAGE
    assert minio["command"] == "server /data --console-address :9001"
    assert kafka["image"] == KAFKA_IMAGE

    env = job["env"]
    assert env["MINIO_ACCESS_KEY"] == minio["env"]["MINIO_ROOT_USER"]
    assert env["MINIO_SECRET_KEY"] == minio["env"]["MINIO_ROOT_PASSWORD"]
    assert env["REQUIRE_MINIO_KAFKA"] == "1"
    assert "CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS" not in env


def test_sentinel_fails_with_require_and_without_run_integration(tmp_path):
    """元测试：REQUIRE=1 + 无服务 + **无 RUN_INTEGRATION** 时哨兵必须失败。"""
    backend = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env.pop("RUN_INTEGRATION", None)
    env.update(
        {
            "REQUIRE_MINIO_KAFKA": "1",
            "MINIO_ACCESS_KEY": "sentinel-meta-access",
            "MINIO_SECRET_KEY": "sentinel-meta-secret",
            "MINIO_ENDPOINT": "127.0.0.1:1",
            "MINIO_SECURE": "false",
            "KAFKA_BOOTSTRAP_SERVERS": "127.0.0.1:1",
            "DATABASE_URL": f"sqlite+aiosqlite:///{(tmp_path / 'sentinel.db').as_posix()}",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    command = [
        sys.executable,
        "-m",
        "pytest",
        "tests/integration/test_minio_kafka_e2e.py::test_ci_services_not_silently_skipped",
        "-q",
        "-p",
        "no:cacheprovider",
        f"--basetemp={tmp_path / 'basetemp'}",
    ]
    completed = subprocess.run(
        command,
        cwd=backend,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    output = completed.stdout + completed.stderr
    assert completed.returncode != 0, (
        "哨兵在 REQUIRE=1 且无服务/无 RUN_INTEGRATION 时应失败，但 pytest 返回 0：\n"
        + output[-2000:]
    )
    assert "CI 所需真实服务/数据库不可用" in output, output[-3000:]


class _FakeRaw:
    def __init__(self, *, fail_remove: bool = False) -> None:
        self.fail_remove = fail_remove
        self.removed: list[tuple[str, str]] = []
        self.buckets: list[str] = []

    def list_objects(self, bucket: str, recursive: bool = True):
        return [
            SimpleNamespace(object_name="prefix/a.txt"),
            SimpleNamespace(object_name="prefix/b.md"),
        ]

    def remove_object(self, bucket: str, object_name: str) -> None:
        if self.fail_remove:
            raise RuntimeError("remove failed")
        self.removed.append((bucket, object_name))

    def remove_bucket(self, bucket: str) -> None:
        self.buckets.append(bucket)


def test_cleanup_bucket_removes_objects_then_bucket():
    raw = _FakeRaw()

    _cleanup_bucket(raw, "e2e-bucket")

    assert raw.removed == [("e2e-bucket", "prefix/a.txt"), ("e2e-bucket", "prefix/b.md")]
    assert raw.buckets == ["e2e-bucket"]


def test_cleanup_bucket_logs_failures_and_still_removes_bucket(caplog):
    raw = _FakeRaw(fail_remove=True)

    with caplog.at_level(logging.WARNING, logger="tests.integration.test_minio_kafka_e2e"):
        _cleanup_bucket(raw, "e2e-bucket")

    assert raw.buckets == ["e2e-bucket"]
    assert "清理对象失败" in caplog.text


class _FakeAdmin:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.deleted: list[list[str]] = []

    async def delete_topics(self, topics, timeout_ms: int = 0) -> None:
        if self.fail:
            raise RuntimeError("delete failed")
        self.deleted.append(list(topics))


@pytest.mark.asyncio
async def test_delete_topic_spy_deletes_only_given_topic():
    admin = _FakeAdmin()

    await _delete_topic_best_effort(admin, "docmind-e2e-test")

    assert admin.deleted == [["docmind-e2e-test"]]


@pytest.mark.asyncio
async def test_delete_topic_spy_logs_failure(caplog):
    admin = _FakeAdmin(fail=True)

    with caplog.at_level(logging.WARNING, logger="tests.integration.test_minio_kafka_e2e"):
        await _delete_topic_best_effort(admin, "docmind-e2e-test")

    assert "清理 Kafka topic 失败" in caplog.text


@pytest.mark.asyncio
async def test_bucket_cleanup_call_site_invoked_with_unique_bucket(monkeypatch):
    """fake 级调用点测试：E2E 使用的 wrapper 必须用**唯一 bucket** 调清理。"""
    calls: list[tuple[object, str]] = []
    monkeypatch.setattr(e2e_mod, "_cleanup_bucket", lambda raw, bucket: calls.append((raw, bucket)))
    raw = object()
    ran: list[bool] = []

    async def body() -> None:
        ran.append(True)

    await _run_e2e_with_bucket_cleanup(raw, "b33-unique-bucket", body)

    assert ran == [True]
    assert calls == [(raw, "b33-unique-bucket")]


@pytest.mark.asyncio
async def test_bucket_cleanup_call_site_runs_on_body_failure(monkeypatch):
    calls: list[tuple[object, str]] = []
    monkeypatch.setattr(e2e_mod, "_cleanup_bucket", lambda raw, bucket: calls.append((raw, bucket)))
    raw = object()

    async def body() -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await _run_e2e_with_bucket_cleanup(raw, "b33-unique-bucket", body)

    assert calls == [(raw, "b33-unique-bucket")]


def test_e2e_tests_invoke_bucket_cleanup_wrapper():
    """静态调用点守卫：删除 E2E 中的 wrapper 调用会让此测试变红。"""
    for function_name in (
        "test_minio_storage_round_trip_and_lazy_bucket",
        "test_s3_connector_real_minio_lifecycle",
    ):
        source = inspect.getsource(getattr(e2e_mod, function_name))
        assert "_run_e2e_with_bucket_cleanup(raw, bucket, _body)" in source, function_name


class _FakeTopicAdmin:
    def __init__(self, responses: list[list[str]]) -> None:
        self.responses = responses
        self.closed = False

    async def start(self) -> None:
        return None

    async def list_topics(self) -> set[str]:
        value = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return set(value)

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_topic_absent_helper_true_when_deleted(monkeypatch):
    fake = _FakeTopicAdmin([[]])
    monkeypatch.setattr(e2e_mod, "_kafka_ready", lambda: True)
    monkeypatch.setattr(e2e_mod, "AIOKafkaAdminClient", lambda **kwargs: fake)

    result = await _topic_absent_best_effort(
        ["localhost:9092"], "t", timeout_seconds=0.01, poll_interval=0.001
    )

    assert result is True
    assert fake.closed is True


@pytest.mark.asyncio
async def test_topic_absent_helper_false_while_topic_still_present(monkeypatch):
    fake = _FakeTopicAdmin([["t"]])
    monkeypatch.setattr(e2e_mod, "_kafka_ready", lambda: True)
    monkeypatch.setattr(e2e_mod, "AIOKafkaAdminClient", lambda **kwargs: fake)

    result = await _topic_absent_best_effort(
        ["localhost:9092"], "t", timeout_seconds=0.01, poll_interval=0.001
    )

    assert result is False
    assert fake.closed is True


@pytest.mark.asyncio
async def test_topic_absent_helper_none_when_broker_unreachable(monkeypatch):
    monkeypatch.setattr(e2e_mod, "_kafka_ready", lambda: False)

    result = await _topic_absent_best_effort(["localhost:9092"], "t")

    assert result is None


def test_topic_absence_problem_strict_in_ci():
    assert _topic_absence_problem(None, require=True, platform_name="linux") is not None


def test_topic_absence_problem_allows_windows_platform_limitation():
    assert _topic_absence_problem(None, require=True, platform_name="win32") is None


def test_topic_absence_problem_defers_outside_ci():
    assert _topic_absence_problem(None, require=False, platform_name="linux") is None


def test_topic_absence_problem_absent_topic_is_fine():
    assert _topic_absence_problem(True, require=True, platform_name="linux") is None


@pytest.mark.asyncio
async def test_delete_test_rows_removes_source_kb_org_user():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        suffix = uuid.uuid4().hex[:8]
        async with maker() as db:
            user = User(
                username=f"b33c-{suffix}",
                email=f"b33c-{suffix}@example.com",
                hashed_password="x",
                role="user",
                is_active=True,
            )
            db.add(user)
            await db.flush()
            org = Organization(name=f"b33c-org-{suffix}", owner_id=user.id)
            db.add(org)
            await db.flush()
            kb = KnowledgeBase(
                id=str(uuid.uuid4()),
                organization_id=org.id,
                name=f"b33c-kb-{suffix}",
                created_by=user.id,
            )
            db.add(kb)
            await db.flush()
            source = KnowledgeSource(
                id=str(uuid.uuid4()),
                organization_id=org.id,
                knowledge_base_id=kb.id,
                name="b33c-source",
                urls=[],
                interval_minutes=60,
                enabled=True,
                created_by=user.id,
            )
            db.add(source)
            await db.flush()
            db.add(
                KnowledgeSourceItem(
                    source_id=source.id,
                    normalized_url="s3://bucket/key",
                    url_hash=uuid.uuid4().hex,
                    status=ITEM_ACTIVE,
                )
            )
            db.add(
                KnowledgeSourceSyncRun(
                    source_id=source.id,
                    organization_id=org.id,
                    trigger="manual",
                    status="success",
                    started_at=datetime.utcnow(),
                )
            )
            await db.commit()
            org_id, kb_id, user_id = org.id, kb.id, user.id

        await _delete_test_rows(maker, org_id=org_id, kb_id=kb_id, user_id=user_id)

        async with maker() as db:
            counts = {
                "sources": (
                    await db.execute(
                        select(func.count()).where(KnowledgeSource.organization_id == org_id)
                    )
                ).scalar(),
                "items": (
                    await db.execute(select(func.count()).select_from(KnowledgeSourceItem))
                ).scalar(),
                "runs": (
                    await db.execute(
                        select(func.count()).where(KnowledgeSourceSyncRun.organization_id == org_id)
                    )
                ).scalar(),
                "kbs": (
                    await db.execute(select(func.count()).where(KnowledgeBase.id == kb_id))
                ).scalar(),
                "orgs": (
                    await db.execute(select(func.count()).where(Organization.id == org_id))
                ).scalar(),
                "users": (
                    await db.execute(select(func.count()).where(User.id == user_id))
                ).scalar(),
            }
        assert counts == {key: 0 for key in counts}, counts
    finally:
        await engine.dispose()
