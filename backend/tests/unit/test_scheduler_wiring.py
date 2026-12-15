"""定时任务调度器 lifespan 接线回归（模式与 issue #242 的 ENABLE_MONITORING 一致）。

- ENABLE_SCHEDULER=false → 调度循环不启动；
- ENABLE_SCHEDULER=true（默认）→ 调度循环启动；
- 默认值锚点（钉类默认，防运行时 monkeypatch 用例全绿但部署静默关闭）。
"""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def _lifespan_infra(monkeypatch):
    """把 lifespan 的外部依赖全部打桩，只保留被测的开关逻辑；并保护 .backend-port。"""
    from app import main as main_mod

    for name in ("init_db", "init_redis", "init_elasticsearch", "close_redis", "close_db"):
        monkeypatch.setattr(main_mod, name, AsyncMock())
    monkeypatch.setattr(main_mod.kafka_producer, "start", AsyncMock())
    monkeypatch.setattr(main_mod.kafka_producer, "stop", AsyncMock())
    monkeypatch.setattr(main_mod, "es_client", None)
    monkeypatch.setattr(
        "app.services.permission_service.permission_service"
        ".initialize_default_permissions_and_roles",
        AsyncMock(),
    )
    monkeypatch.setattr("app.dependencies.wire_memory_embedding_provider", AsyncMock())
    monkeypatch.setattr(main_mod.settings, "ENABLE_DEMO_ACCOUNT", False)

    # 隔离 lifespan 的其它启动/关闭依赖与后台循环：本套件只验证 scheduler /
    # outbox 等开关接线，不让 DB 对账、embedding 探测、MCP shutdown、终端/工作区
    # reaper、hooks 排空或默认开启的邮件 outbox 循环在事件循环里真实等待。
    from app.agent.mcp import store as mcp_store
    from app.agent.mcp.manager import mcp_manager
    from app.services.terminal_service import terminal_service

    monkeypatch.setattr(
        "app.services.embedding_service.verify_embedding_consistency",
        AsyncMock(return_value={"skipped": True}),
    )
    monkeypatch.setattr(
        "app.services.local_processing.reconcile_local_jobs",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        "app.services.prompt_playground_service.reconcile_interrupted_experiments",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(mcp_store, "import_legacy_json", AsyncMock())
    monkeypatch.setattr(mcp_store, "delete_audit_older_than", AsyncMock())
    monkeypatch.setattr(mcp_store, "load_runtime_configs", AsyncMock(return_value=([], {})))
    monkeypatch.setattr(mcp_manager, "initialize", AsyncMock())
    monkeypatch.setattr(mcp_manager, "shutdown", AsyncMock())
    monkeypatch.setattr(terminal_service, "startup", AsyncMock())
    monkeypatch.setattr(terminal_service, "stop", AsyncMock())
    monkeypatch.setattr("app.services.eval_online_loop_service.drain_pending_hooks", AsyncMock())
    monkeypatch.setattr("app.services.email_service.outbox_drain_loop", AsyncMock())
    monkeypatch.setattr("app.services.workspace_service.reaper_loop", AsyncMock())
    monkeypatch.setattr(main_mod, "scheduled_tasks_loop", AsyncMock())
    monkeypatch.setattr(main_mod, "workflow_triggers_loop", AsyncMock())

    port_file = Path(main_mod.__file__).resolve().parent.parent / ".backend-port"
    saved = port_file.read_text(encoding="utf-8") if port_file.exists() else None
    yield
    if saved is None:
        port_file.unlink(missing_ok=True)
    else:
        port_file.write_text(saved, encoding="utf-8")


def _fake_loop_recorder():
    started: list[bool] = []

    async def fake_loop():
        started.append(True)

    return started, fake_loop


@pytest.mark.asyncio
async def test_lifespan_skips_scheduler_when_disabled(monkeypatch, _lifespan_infra):
    from app import main as main_mod

    started, fake = _fake_loop_recorder()
    trigger_started, trigger_fake = _fake_loop_recorder()
    monkeypatch.setattr(main_mod, "scheduled_tasks_loop", fake)
    monkeypatch.setattr(main_mod, "workflow_triggers_loop", trigger_fake)
    monkeypatch.setattr(main_mod.settings, "ENABLE_SCHEDULER", False)

    async with main_mod.lifespan(main_mod.app):
        await asyncio.sleep(0)
        assert started == [], "ENABLE_SCHEDULER=false 时不应启动定时任务调度器"
        assert trigger_started == [], "ENABLE_SCHEDULER=false 时不应启动工作流触发器调度器"


@pytest.mark.asyncio
async def test_lifespan_starts_scheduler_when_enabled(monkeypatch, _lifespan_infra):
    from app import main as main_mod

    started, fake = _fake_loop_recorder()
    trigger_started, trigger_fake = _fake_loop_recorder()
    monkeypatch.setattr(main_mod, "scheduled_tasks_loop", fake)
    monkeypatch.setattr(main_mod, "workflow_triggers_loop", trigger_fake)
    monkeypatch.setattr(main_mod.settings, "ENABLE_SCHEDULER", True)

    async with main_mod.lifespan(main_mod.app):
        for _ in range(100):
            if started and trigger_started:
                break
            await asyncio.sleep(0.01)
        assert started == [True], "ENABLE_SCHEDULER=true 时应启动定时任务调度器"
        assert trigger_started == [True], "ENABLE_SCHEDULER=true 时应启动工作流触发器调度器"


def test_enable_scheduler_default_is_true():
    """默认值锚点：`ENABLE_SCHEDULER` 默认必须是 True（与 ENABLE_MONITORING 同模式）。"""
    from app.core.config.base import BaseAppSettings

    assert BaseAppSettings.model_fields["ENABLE_SCHEDULER"].default is True


def test_scheduler_settings_defaults():
    from app.core.config.base import BaseAppSettings

    assert BaseAppSettings.model_fields["SCHEDULER_POLL_SECONDS"].default == 30
    assert BaseAppSettings.model_fields["SCHEDULER_DEFAULT_TIMEZONE"].default == "UTC"


def test_scheduled_tasks_loop_delegates_to_engine(monkeypatch):
    """main.scheduled_tasks_loop 必须委托给 engine 单例的 run_loop（防接线漂移）。"""
    from app import main as main_mod
    from app.services.scheduler import engine as engine_mod

    called = []

    async def fake_run_loop(self):
        called.append(True)

    monkeypatch.setattr(engine_mod.SchedulerEngine, "run_loop", fake_run_loop)
    asyncio.run(main_mod.scheduled_tasks_loop())
    assert called == [True]


def test_workflow_triggers_loop_delegates_to_engine(monkeypatch):
    """main.workflow_triggers_loop 必须委托给触发器调度器单例（批次七十二）。"""
    from app import main as main_mod
    from app.services import workflow_trigger_scheduler as scheduler_mod

    called = []

    async def fake_run_loop(self):
        called.append(True)

    monkeypatch.setattr(scheduler_mod.WorkflowTriggerScheduler, "run_loop", fake_run_loop)
    asyncio.run(main_mod.workflow_triggers_loop())
    assert called == [True]


def test_workflow_trigger_settings_defaults():
    """批次七十二配置锚点：轮询/重试/并发/时间预算/Webhook 窗口。"""
    from app.core.config.base import BaseAppSettings

    fields = BaseAppSettings.model_fields
    assert fields["WORKFLOW_TRIGGER_POLL_SECONDS"].default == 30
    assert fields["WORKFLOW_TRIGGER_MAX_RETRIES"].default == 2
    assert fields["WORKFLOW_TRIGGER_MAX_CONCURRENT_PER_WORKFLOW"].default == 1
    assert fields["WORKFLOW_TRIGGER_MAX_RUNTIME_SECONDS"].default == 900
    assert fields["WORKFLOW_HOOK_TIMESTAMP_TOLERANCE_SECONDS"].default == 300
    assert fields["WORKFLOW_HOOK_RATE_LIMIT_PER_MINUTE"].default == 60
    assert fields["WORKFLOW_HOOK_MAX_BODY_BYTES"].default == 262_144
