"""应用组装：build_app(profile) 与 build_router(bundles)（issue #479）。

本模块承载原 ``app/main.py`` 的 FastAPI 构造、middleware 栈、异常处理器、
健康检查端点、静态目录与 API 路由挂载；``app/main.py`` 收敛为兼容薄壳
（uvicorn ``app.main:app`` 与 ``python -m app.main`` 仍可用）。

``build_lifespan(deps)`` 接受一份依赖快照：生产路径使用
:data:`DEFAULT_LIFESPAN_DEPS`；``app/main.py`` 的兼容壳在进入 lifespan 时
按模块级绑定生成自己的快照，保证既有接线测试的
``monkeypatch.setattr(app.main, "<name>", ...)`` 语义继续成立。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import sys
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from minio.error import S3Error

from app.api.v1.router import build_router
from app.core.api_key_policy import enforce_api_key_route_scope
from app.core.config import settings
from app.core.config.loader import (
    get_active_bundles,
    get_active_entrypoint,
    load_settings,
)
from app.core.database import close_db, init_db
from app.core.elasticsearch import es_client, init_elasticsearch
from app.core.kafka_client import kafka_producer
from app.core.middleware import (
    OutboundWebhookGateMiddleware,
    PerformanceASGIMiddleware,
    PublicKbSecurityHeadersMiddleware,
    RateLimitASGIMiddleware,
    ScimGateMiddleware,
    metrics_collector,
)
from app.core.minio_client import minio_client
from app.core.notification_ws import notification_ws_manager
from app.core.redis import close_redis, init_redis
from app.core.request_id import RequestIDMiddleware, request_id_var
from app.core.security import get_user_org_id, is_platform_admin, optional_current_user
from app.core.system_metrics import system_metrics_sampler
from app.core.tracing import setup_opentelemetry
from app.exceptions import AppError
from app.models.user import User
from app.scim.errors import ScimAPIError, scim_error_handler
from app.scim.router import router as scim_router

# 日志 logger 名保持 "app.main"：本模块承接原 app/main.py 的启动/健康检查/文件代理
# 日志，改名会让既有日志管道与 caplog 断言（例如 test_issue301_misc_api）失配。
logger = logging.getLogger("app.main")


# ── 启动 schema guard（issue #495）──────────────────────────────────────────
# 数据库 schema 是否已到迁移 head，由 Alembic 脚本（代码侧 heads）与数据库
# alembic_version（库侧 current）共同判定：
#   - SCHEMA_GUARD=true（默认）且 current ≠ heads → 拒绝启动（exit 2）；
#   - AUTO_MIGRATE=true 时才在启动期兜底执行一次 alembic upgrade head；
#   - SCHEMA_GUARD=false 是显式逃生门（迁移由外部流程负责）。
# 迁移本身**不**由 backend/worker 各自执行：compose 用一次性 migrate 服务、
# K8s 用 deploy/k8s/09-migrate-job.yaml，保证串行、只跑一次。

BACKEND_DIR = Path(__file__).resolve().parents[1]
ALEMBIC_INI = BACKEND_DIR / "alembic.ini"
ALEMBIC_SCRIPT_DIR = BACKEND_DIR / "alembic"
ALEMBIC_VERSION_TABLE = "alembic_version"


class SchemaOutdatedError(RuntimeError):
    """数据库 schema 未处于迁移 head（issue #495）；启动路径据此退出码 2。"""

    #: critical 日志是否已在抛出前写入（避免退出路径重复记录）。
    logged: bool = False

    def __init__(self, current: set[str] | None, heads: set[str]) -> None:
        self.current = current
        self.heads = heads
        super().__init__(render_schema_mismatch(current, heads))


def render_schema_mismatch(current: set[str] | None, heads: set[str]) -> str:
    """统一 mismatch 文案（日志与异常共用；必须含 current / head / 修复命令）。"""
    current_text = ",".join(sorted(current)) if current else "(none)"
    head_text = ",".join(sorted(heads)) if heads else "(none)"
    adopt_hint = ""
    if not current:
        adopt_hint = (
            "（该库没有迁移版本记录——alembic_version 表不存在或为空：若它是 create_all "
            "建的，先用 alembic stamp <与库现状一致的 revision> 纳入迁移管理，再 upgrade）"
        )
    return (
        f"数据库 schema 未处于迁移 head：current={current_text} head={head_text}。"
        "请先运行 alembic upgrade head"
        "（compose: docker compose run --rm migrate；"
        "K8s: kubectl apply -f deploy/k8s/09-migrate-job.yaml 并等待 Job 完成），"
        "或仅在明确接受并发风险时设置 AUTO_MIGRATE=true 由启动期兜底迁移。"
        f"{adopt_hint}"
    )


def get_alembic_heads() -> set[str]:
    """读取迁移脚本的 head 集合（纯本地操作，不连库）。"""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("script_location", str(ALEMBIC_SCRIPT_DIR))
    return set(ScriptDirectory.from_config(cfg).get_heads())


async def read_db_revision(engine: Any) -> set[str] | None:
    """读取库里的 alembic_version 集合；表不存在返回 None（= 迁移从未跑过）。

    按方言区分表存在性查询（MySQL information_schema / SQLite sqlite_master），
    与 scripts/check_schema.py 同口径。连接失败不吞：fail-closed 交给调用方。
    """
    from sqlalchemy import text

    async with engine.connect() as conn:
        if conn.dialect.name == "mysql":
            exists = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM information_schema.tables "
                        "WHERE table_schema = DATABASE() AND table_name = :t"
                    ),
                    {"t": ALEMBIC_VERSION_TABLE},
                )
            ).scalar()
        else:
            exists = (
                await conn.execute(
                    text("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name = :t"),
                    {"t": ALEMBIC_VERSION_TABLE},
                )
            ).scalar()
        if not exists:
            return None
        rows = await conn.execute(
            text(f"SELECT version_num FROM {ALEMBIC_VERSION_TABLE}")  # nosec B608  # noqa: S608
        )
        return {row[0] for row in rows}


async def read_db_business_table_count(engine: Any) -> int:
    """只读统计业务表数量，供 AUTO_MIGRATE 区分真空库与无版本 legacy 库。

    排除 Alembic 自己的版本表和 SQLite 内部表；连接/查询异常不吞，fail-closed。
    """
    from sqlalchemy import text

    async with engine.connect() as conn:
        if conn.dialect.name == "mysql":
            count = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM information_schema.tables "
                        "WHERE table_schema = DATABASE() AND table_name <> :t"
                    ),
                    {"t": ALEMBIC_VERSION_TABLE},
                )
            ).scalar()
        else:
            count = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM sqlite_master "
                        "WHERE type = 'table' AND name <> :t AND name NOT LIKE 'sqlite_%'"
                    ),
                    {"t": ALEMBIC_VERSION_TABLE},
                )
            ).scalar()
    return int(count or 0)


def _run_alembic_upgrade() -> None:
    """同步执行 alembic upgrade head（供 asyncio.to_thread 在工作线程调用）。

    不能直接在事件循环里调用：alembic/env.py 内部用 asyncio.run() 建自己的
    事件循环，在已运行 loop 的线程里会抛 RuntimeError。放到工作线程执行是
    Alembic 程序内调用的可用方式。
    """
    from alembic.config import Config

    from alembic import command

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("script_location", str(ALEMBIC_SCRIPT_DIR))
    # 不让 alembic/env.py 调 fileConfig 重置宿主日志管线（评审 F1）：
    # fileConfig 会把 root 重置为 WARN 并替换 handler，AUTO_MIGRATE 的审计日志
    # 与启动期 JSON 日志会从此被吞。config_file_name=None 时 env.py 跳过该分支。
    cfg.config_file_name = None
    command.upgrade(cfg, "head")


async def enforce_schema_guard(
    *,
    engine: Any | None = None,
    auto_migrate: bool | None = None,
) -> None:
    """启动期 schema 校验（issue #495）：不在 head 时按策略迁移或抛错。

    - ``SCHEMA_GUARD=false``：显式跳过（逃生门，写日志）；
    - current == heads：通过；
    - current ≠ heads 且 ``AUTO_MIGRATE=true``：线程内执行一次 upgrade（审计
      日志），随后**重新校验**，仍不一致则抛 ``SchemaOutdatedError``；
    - 否则：``logger.critical`` 输出 current / head / 修复命令后抛错，由 lifespan
      转换为进程退出码 2。

    ``engine`` / ``auto_migrate`` 参数用于单测注入（默认取 app 的异步引擎与
    ``settings.AUTO_MIGRATE``）。
    """
    if not settings.SCHEMA_GUARD:
        logger.info("SCHEMA_GUARD=false，跳过启动期 schema 校验（迁移须由外部流程保证）")
        return

    heads = get_alembic_heads()
    if not heads:
        raise RuntimeError("Alembic 迁移脚本没有任何 head（仓库状态异常），拒绝启动")

    if engine is None:
        from app.core.database import engine as db_engine

        engine = db_engine

    current = await read_db_revision(engine)
    if current == heads:
        logger.info("Schema guard：数据库处于迁移 head（%s）", ",".join(sorted(heads)))
        return

    do_auto_migrate = settings.AUTO_MIGRATE if auto_migrate is None else auto_migrate
    if do_auto_migrate:
        legacy_table_count = 0
        if not current:
            legacy_table_count = await read_db_business_table_count(engine)
        if legacy_table_count:
            logger.warning(
                "AUTO_MIGRATE=true：库中没有 revision 但存在 %s 张业务表，"
                "拒绝自动收养非空 legacy 库；请按提示显式 stamp/迁移",
                legacy_table_count,
            )
        else:
            logger.warning(
                "AUTO_MIGRATE=true：schema 不在 head（current=%s head=%s），启动期兜底执行 "
                "alembic upgrade head（审计）",
                ",".join(sorted(current)) if current else "(none)",
                ",".join(sorted(heads)),
            )
            await asyncio.to_thread(_run_alembic_upgrade)
            current = await read_db_revision(engine)
            if current == heads:
                logger.info(
                    "AUTO_MIGRATE 完成：数据库已升级到迁移 head（%s）（审计）",
                    ",".join(sorted(heads)),
                )
                return

    exc = SchemaOutdatedError(current, heads)
    logger.critical("%s", exc)
    exc.logged = True  # 避免 _exit_for_schema_outdated 重复打日志
    raise exc


def _exit_for_schema_outdated(exc: SchemaOutdatedError) -> None:
    """启动期 schema 落后：以退出码 2 结束进程。

    uvicorn 的 LifespanOn 会把启动期异常/SystemExit 折叠成 STARTUP_FAILURE=3
    （Server.startup → sys.exit(3)），而 issue #495 要求明确退出码 2，因此这里
    直接 os._exit(2)。此时仅进行了数据库连接/guard，其它服务尚未初始化，无需优雅清理。
    critical 日志已在 enforce_schema_guard 抛出前写入（含 current/head）；若异常
    从别处构造（未被记录），这里补一条。
    """
    if not getattr(exc, "logged", False):
        logger.critical("%s", exc)
    os._exit(2)


async def metrics_snapshot_task():
    """定期记录性能指标快照（应用指标 + 系统指标）"""
    while True:
        try:
            await metrics_collector.take_snapshot()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Failed to take metrics snapshot: {e}")
        try:
            # 系统指标采样（round2/sampling）：CPU%/内存% → dashboard trends.system
            # 与 /monitoring/metrics/system 的数据源。与应用快照各自独立兜异常，
            # 一侧失败不吞另一侧；无 Redis 时仅内存环形缓冲。
            await system_metrics_sampler.record_sample()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Failed to record system metrics sample: {e}")
        await asyncio.sleep(max(5, int(settings.MONITORING_INTERVAL)))


async def scheduled_tasks_loop():
    """进程内定时任务调度循环（ENABLE_SCHEDULER 门控，见 lifespan）。

    循环体 = services/scheduler/engine.SchedulerEngine.run_loop（tick 内部
    自带异常隔离，单次失败不终止调度器）；关闭时由 lifespan cancel，
    在途运行随事件循环终止（其 agent_tasks 行保持 RUNNING，可经 /agent 恢复）。
    """
    from app.services.scheduler.engine import scheduler_engine

    await scheduler_engine.run_loop()


async def workflow_triggers_loop():
    """工作流原生触发器调度循环（批次七十二；与 ENABLE_SCHEDULER 同门控）。

    循环体 = services/workflow_trigger_scheduler.WorkflowTriggerScheduler.run_loop。
    领取靠数据库唯一约束 + 条件 UPDATE，多实例同时运行也不会重复执行同一
    scheduled_for。
    """
    from app.services.workflow_trigger_scheduler import workflow_trigger_scheduler

    await workflow_trigger_scheduler.run_loop()


async def connector_sync_loop():
    """URL/网站连接器同步循环（CONNECTOR_ENABLED 门控，见 lifespan）。

    到期领取使用 ``FOR UPDATE SKIP LOCKED``，因此 web/worker 多入口同时启动
    也不会重复领取同一数据源；关闭时由 lifespan cancel。
    """
    from app.services.connector_service import connector_scheduler

    await connector_scheduler.run_loop()


async def email_outbox_drain_loop():
    """邮件 outbox 自动排空循环（批次七十八，EMAIL_OUTBOX_DRAIN_ENABLED 门控）。

    多副本靠领取租约（条件 UPDATE + claimed_until）互斥；无 SMTP 配置时保持
    pending 不累加 attempts。关闭时由 lifespan cancel。
    """
    from app.services.email_service import outbox_drain_loop

    await outbox_drain_loop()


async def terminal_service_startup():
    """持久终端启动接线（issue #477）：注册 worker 心跳 → 清理孤儿 → 回收循环。

    ``TERMINAL_ENABLED=false``（默认）时内部直接 no-op，不触碰 Docker/Redis。
    """
    from app.services.terminal_service import terminal_service

    await terminal_service.startup()


async def terminal_service_stop():
    """持久终端关闭接线：停止回收循环并关闭本进程内的全部终端会话。"""
    from app.services.terminal_service import terminal_service

    await terminal_service.stop()


def _parse_cli_port(argv: list[str]) -> int | None:
    """从命令行参数中提取 ``--port``（支持 ``--port 8000`` 与 ``--port=8000``）。

    重复出现时取最后一次（与 uvicorn 的 click CLI 语义一致）；
    缺值 / 非法值 / 越界一律视为未指定，返回 None。
    """
    port: int | None = None
    for i, arg in enumerate(argv):
        value: str | None = None
        if arg == "--port" and i + 1 < len(argv):
            value = argv[i + 1]
        elif arg.startswith("--port="):
            value = arg.split("=", 1)[1]
        if value is None:
            continue
        try:
            parsed = int(value)
        except ValueError:
            continue
        if 0 < parsed < 65536:
            port = parsed
    return port


def _port_from_env(name: str) -> int | None:
    """读取环境变量中的端口；未设置 / 空串 / 非法值返回 None（不抛异常）。"""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        parsed = int(raw)
    except ValueError:
        return None
    return parsed if 0 < parsed < 65536 else None


def resolve_backend_port() -> int:
    """解析本进程实际监听的端口，供 ``.backend-port`` 同步使用（issue #170）。

    优先级（前三级都是「真实端口」来源，最后一级才是配置兜底）：

    1. 命令行 ``--port``：uvicorn 按它绑定。``--reload`` 模式下 lifespan 跑在
       spawn 出的子进程里，但 stdlib ``multiprocessing.spawn`` 会把父进程的
       ``sys.argv`` 传给子进程（``spawn.py`` 的 ``sys_argv``），因此子进程里同样
       能看到 ``--port``；
    2. ``DOCMIND_PORT``：``run.py`` 启动时设置（且同时传 ``--port``），
       作为 argv 不可得时的后备通道；
    3. ``UVICORN_PORT``：uvicorn CLI 的 click ``auto_envvar_prefix="UVICORN"``，
       未传 ``--port`` 时它才是实际绑定端口；
    4. ``settings.PORT``：以上都没有时落回配置值。

    不要把 ``settings.PORT`` 提前 —— 「配置端口 ≠ 实际绑定端口」正是 issue #170
    的根因：README 教的 ``uvicorn ... --port 8000`` 配 ``.env`` 里的 ``PORT=8010``，
    旧实现把 8010 写进文件，前端代理因此打到无人监听的端口。
    """
    port = _parse_cli_port(sys.argv)
    if port is not None:
        return port
    for name in ("DOCMIND_PORT", "UVICORN_PORT"):
        port = _port_from_env(name)
        if port is not None:
            return port
    return int(settings.PORT)


def default_mcp_inbound_lifespan() -> Any:
    """惰性解析入站 MCP Server 的 session-manager lifespan。

    放在函数里避免 import 期构造 MCP SDK 对象；只有 ``MCP_SERVER_ENABLED=true``
    时 lifespan 才会调用它。
    """
    from app.mcp_server.server import get_inbound_mcp_server

    return get_inbound_mcp_server().session_lifespan()


@dataclass(frozen=True)
class LifespanDeps:
    """lifespan 启动/关闭所需的进程级依赖快照（便于测试注入与兼容壳转发）。"""

    init_db: Callable[[], Any]
    init_redis: Callable[[], Any]
    init_elasticsearch: Callable[[], Any]
    close_redis: Callable[[], Any]
    close_db: Callable[[], Any]
    kafka_producer: Any
    es_client: Any
    resolve_backend_port: Callable[[], int]
    metrics_snapshot_task: Callable[[], Any]
    scheduled_tasks_loop: Callable[[], Any]
    # 批次七十二：工作流原生触发器调度循环（与 ENABLE_SCHEDULER 同门控）。
    workflow_triggers_loop: Callable[[], Any] = workflow_triggers_loop
    # 批次二十：URL/网站连接器同步循环（CONNECTOR_ENABLED 门控）。
    connector_sync_loop: Callable[[], Any] = connector_sync_loop
    # 批次七十八：邮件 outbox 自动排空（EMAIL_OUTBOX_DRAIN_ENABLED 门控）。
    email_outbox_drain_loop: Callable[[], Any] = email_outbox_drain_loop
    # issue #477：持久终端生命周期（有默认值，app/main.py 兼容壳无需改动）。
    terminal_service_startup: Callable[[], Any] = terminal_service_startup
    terminal_service_stop: Callable[[], Any] = terminal_service_stop
    # issue #495：启动期 schema guard（默认 None = 不校验——显式构造 LifespanDeps 的
    # 测试与 app.main 兼容壳保持原行为；统一入口 python -m app 经
    # DEFAULT_LIFESPAN_DEPS 绑定 enforce_schema_guard）。
    schema_guard: Callable[[], Any] | None = None
    # 批次十六：入站 MCP Server 的 Session Manager lifespan（默认解析真实单例；
    # 测试可注入替身，验证接线而不启动 SDK 任务组）。
    mcp_inbound_lifespan: Callable[[], Any] = default_mcp_inbound_lifespan


DEFAULT_LIFESPAN_DEPS = LifespanDeps(
    init_db=init_db,
    init_redis=init_redis,
    init_elasticsearch=init_elasticsearch,
    close_redis=close_redis,
    close_db=close_db,
    kafka_producer=kafka_producer,
    es_client=es_client,
    resolve_backend_port=resolve_backend_port,
    metrics_snapshot_task=metrics_snapshot_task,
    scheduled_tasks_loop=scheduled_tasks_loop,
    connector_sync_loop=connector_sync_loop,
    schema_guard=enforce_schema_guard,
)


def build_lifespan(deps: LifespanDeps):
    """构造 lifespan 上下文管理器；依赖全部经 ``deps`` 解析。"""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """应用生命周期管理"""
        logger.info(f"DocMind v{settings.APP_VERSION} starting up...")

        # 自动同步端口到 .backend-port 文件，Vite 代理依赖此文件。
        # 必须写入本进程实际监听的端口（issue #170），而不是配置里的端口。
        actual_port = deps.resolve_backend_port()
        backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        port_file = os.path.join(backend_dir, ".backend-port")
        with open(port_file, "w") as f:
            f.write(str(actual_port))
        logger.info(f"后端端口已同步到 .backend-port: {actual_port}")

        # 批次十六：入站 MCP Server 的 Session Manager 必须由父应用 lifespan 进出
        # （Starlette 不会自动运行 sub-app 的 lifespan）。AsyncExitStack 统一收尾，
        # 进程退出时即使中途启动失败也不会留下悬空任务组。
        mcp_exit_stack = AsyncExitStack()

        try:
            # issue #495：guarded 入口必须先校验/迁移，再让 init_db 考虑 create_all。
            # 真空库 + AUTO_MIGRATE=true 时由 Alembic 独占建表；升级后 init_db 看到
            # revision 会跳过 create_all。AUTO_MIGRATE=false 则在写业务表前拒绝。
            # SCHEMA_GUARD=false 时 guard 直接返回，兼容入口仍能由 create_all 引导空库。
            if deps.schema_guard is not None:
                try:
                    guard_result = deps.schema_guard()
                    if inspect.isawaitable(guard_result):
                        await guard_result
                except SchemaOutdatedError as exc:
                    _exit_for_schema_outdated(exc)
                except Exception as e:
                    logger.error("数据库初始化失败（schema guard）: %s", e)
                    raise

            await deps.init_db()
            logger.info("数据库连接成功")

            try:
                await deps.init_redis()
            except Exception as e:
                logger.warning(f"Redis初始化失败: {e} - 应用将继续启动")

            try:
                await deps.init_elasticsearch()
                if deps.es_client:
                    logger.info("Elasticsearch连接成功")
            except Exception as e:
                logger.warning(f"Elasticsearch初始化失败: {e} - 应用将继续启动")

            # issue #196：embedding 模型/维度一致性启动校验。
            # - 服务可达但返回维度 ≠ VECTOR_DIMENSION → fail fast
            #   （继续运行只会把错误维度的向量写进索引/查询，数据正确性优先）
            # - 服务不可达/超时 → 显式告警后继续（离线开发属预期；检索向量臂
            #   已有结构化降级信号 #292）
            from app.services.embedding_service import (
                EmbeddingDimensionMismatchError,
                verify_embedding_consistency,
            )

            try:
                embedding_info = await verify_embedding_consistency()
                if embedding_info.get("skipped"):
                    logger.info("Embedding 启动校验已跳过（EMBEDDING_STARTUP_PROBE=false）")
                else:
                    logger.info(
                        "Embedding 一致性校验通过: model=%s source=%s dimension=%s",
                        embedding_info.get("model"),
                        embedding_info.get("source"),
                        embedding_info.get("dimension"),
                    )
            except EmbeddingDimensionMismatchError as e:
                logger.critical("[EMBEDDING] 维度漂移，拒绝启动: %s", e)
                raise
            except Exception as e:
                logger.warning("[EMBEDDING] 启动探测未完成（服务不可达时属预期，继续启动）: %s", e)

            # 批次六十九：重排部署真实性——启动即检测本地依赖，缺失不报错但必须
            # 显式告警真实 fallback provider（/health、/readyz 同口径暴露）。
            reranker_status = _reranker_status_payload()
            if reranker_status.get("rerank_degraded"):
                logger.warning(
                    "Reranker deployment degraded: provider=%s reason=%s missing_deps=%s",
                    reranker_status.get("rerank_provider"),
                    reranker_status.get("reason"),
                    ",".join(reranker_status.get("local_missing_deps") or []) or "none",
                )
            else:
                logger.info(
                    "Reranker deployment: provider=%s model=%s local_available=%s",
                    reranker_status.get("rerank_provider"),
                    reranker_status.get("model"),
                    reranker_status.get("local_available"),
                )

            from app.core.document_queue import resolve_queue_transport_mode

            if resolve_queue_transport_mode() == "redis_streams":
                logger.info("QUEUE_TRANSPORT=redis_streams: skipping Kafka producer startup")
            else:
                try:
                    await deps.kafka_producer.start()
                    logger.info("Kafka连接成功")
                except Exception as e:
                    logger.warning(f"Kafka初始化失败: {e} - 应用将继续启动")

            from app.services.permission_service import permission_service

            await permission_service.initialize_default_permissions_and_roles()

            # Wire embedding provider for agent memory system
            from app.dependencies import wire_memory_embedding_provider

            await wire_memory_embedding_provider()

            # A3-P0：本机处理任务启动对账——上次进程退出时未完成的本机任务
            # （local_fallback=true 且非终局）在此重新调度，避免永久 PENDING/PARSING。
            # 对账失败只告警，不阻塞启动（任务行仍在，下次启动继续回收）。
            try:
                from app.services.local_processing import reconcile_local_jobs

                recovered = await reconcile_local_jobs()
                if recovered:
                    logger.info("本机处理任务启动对账：已重新调度 %s 个任务", recovered)
            except Exception as e:
                logger.warning(f"本机处理任务对账失败（不影响启动）: {e}")

            # 批次六十三：Prompt Playground 运行对账——上次进程退出时仍 running
            # 的实验复位为 draft、遗留 running 行标 failed(INTERRUPTED)。
            # 对账失败只告警，不阻塞启动（管理员的 reset 端点仍可手工恢复）。
            try:
                from app.core.database import AsyncSessionLocal
                from app.services.prompt_playground_service import (
                    reconcile_interrupted_experiments,
                )

                recovered_experiments = await reconcile_interrupted_experiments(AsyncSessionLocal)
                if recovered_experiments:
                    logger.info(
                        "Prompt Playground 启动对账：已复位 %s 个实验",
                        recovered_experiments,
                    )
            except Exception as e:
                logger.warning(f"Prompt Playground 对账失败（不影响启动）: {e}")

            # MCP client（动态外部工具）：批次五十五起配置真源 = DB（迁移 070）。
            # 旧 backend/mcp_servers.json 仅在 DB 为空时一次性导入（不删除旧文件）；
            # DB 读取失败（迁移未跑/库不可用）则回退旧 JSON 加载，保持可启动。
            # 任何 server 起不来只 warning，不阻塞主启动；无配置 = 零行为变化。
            try:
                from app.agent.mcp import store as mcp_store
                from app.agent.mcp.manager import mcp_manager
                from app.core.config import settings as _mcp_settings
                from app.core.database import AsyncSessionLocal

                try:
                    async with AsyncSessionLocal() as mcp_db:
                        if bool(getattr(_mcp_settings, "MCP_LEGACY_JSON_IMPORT", True)):
                            try:
                                await mcp_store.import_legacy_json(mcp_db)
                            except Exception as import_exc:  # noqa: BLE001
                                logger.warning(
                                    "MCP 旧 JSON 导入失败（DB 真源不变）: %s", import_exc
                                )
                        # 有界保留：启动时清理超过保留期的出站 MCP 审计（0 = 不清理）。
                        _retention_days = int(
                            getattr(_mcp_settings, "MCP_AUDIT_RETENTION_DAYS", 30)
                        )
                        if _retention_days > 0:
                            try:
                                from datetime import timedelta

                                from app.core.time_utils import utcnow as _mcp_utcnow

                                await mcp_store.delete_audit_older_than(
                                    mcp_db, _mcp_utcnow() - timedelta(days=_retention_days)
                                )
                            except Exception as cleanup_exc:  # noqa: BLE001
                                logger.warning(
                                    "MCP 审计保留清理失败（不影响启动）: %s", cleanup_exc
                                )
                        mcp_configs, mcp_policies = await mcp_store.load_runtime_configs(mcp_db)
                    mcp_manager.set_org_policies(mcp_policies)
                    await mcp_manager.initialize(mcp_configs)
                except Exception as db_exc:  # noqa: BLE001
                    logger.warning("MCP DB 配置加载失败，回退旧 mcp_servers.json: %s", db_exc)
                    await mcp_manager.initialize()
            except Exception as e:
                logger.warning(f"MCP 初始化失败（不影响启动）: {e}")

            # 批次十六：入站 MCP Server（只读知识库）。默认关闭；开启时在这里
            # 进入 SDK Session Manager 的 run()，路由在 /api/v1/mcp/server。
            # 启动失败只告警（路由会以 503 诚实失败），不阻塞主启动。
            if settings.MCP_SERVER_ENABLED:
                try:
                    await mcp_exit_stack.enter_async_context(deps.mcp_inbound_lifespan())
                    logger.info("MCP 入站 Server session manager 已启动")
                except Exception as e:
                    logger.warning(f"MCP 入站 Server 启动失败（不影响启动）: {e}")
            else:
                logger.info("MCP_SERVER_ENABLED=false，MCP 入站 Server 不启动")

            # Hooks（issue #474）：HOOKS_ENABLED=false（默认）时零读取、零行为变化；
            # true 时启动期加载并严格校验——非法配置 fail-closed 抛错，进程退出
            # （hook 会改写/阻断执行，带病运行比不启动更危险）。
            # 启动加载在 bootstrap lifespan（web/worker/headless/sdk/acp 统一入口），
            # app.main 兼容壳不重复接线。
            if settings.HOOKS_ENABLED:
                from app.agent.hooks import initialize_from_settings

                await initialize_from_settings(settings)
                logger.info("Hooks 扩展点已启用（%s）", settings.HOOKS_CONFIG_PATH)

            # 演示账号（issue #246）：只做创建/补齐（ensure_demo_user 内部自带日志）。
            # 先前版本在此处以固定口令 "123456" 真登录做"自检"——加固后该口令永不可能正确，
            # 每次启动都会给 login:fail:guest +1；锁死后 AccountLockedError 直接打崩启动。
            # 启动路径不得再产生登录尝试；任何自检都必须不阻塞启动。
            if settings.ENABLE_DEMO_ACCOUNT:
                from app.core.ensure_demo_user import ensure_demo_user

                await ensure_demo_user()

            # 启动指标监控快照任务（issue #242：ENABLE_MONITORING 此前被静默忽略——
            # .env 样例、CI、测试都按预期设过它）。默认 true，行为与接线前一致；
            # 置 false 才不启动。该开关只管后台快照任务：/metrics 端点与
            # PROMETHEUS_ENABLED 均独立，不受影响。
            metrics_task: asyncio.Task | None = None
            if settings.ENABLE_MONITORING:
                metrics_task = asyncio.create_task(deps.metrics_snapshot_task())
            else:
                logger.info("ENABLE_MONITORING=false，指标快照任务不启动")

            # 启动定时任务调度器（ENABLE_SCHEDULER 门控，模式同 ENABLE_MONITORING）：
            # 只控制进程内调度循环；/api/v1/scheduled-tasks 的 CRUD 与 run-now 独立。
            # 单实例语义：多 worker 部署会各跑一份调度（已知边界，需外部调度器）。
            scheduler_task: asyncio.Task | None = None
            # issue #479 裁定：进程内调度器只在 web 入口启动（worker 会与 web 重复执行定时任务）。
            workflow_trigger_task: asyncio.Task | None = None
            if get_active_entrypoint() == "web" and settings.ENABLE_SCHEDULER:
                scheduler_task = asyncio.create_task(deps.scheduled_tasks_loop())
                workflow_trigger_task = asyncio.create_task(deps.workflow_triggers_loop())
            else:
                logger.info("ENABLE_SCHEDULER=false，定时任务/触发器调度器不启动")

            # 批次七十八：邮件 outbox 自动排空（默认开启）。web/worker 入口
            # 都启动；多副本靠领取租约互斥，不会重复投递同一封邮件。
            email_outbox_task: asyncio.Task | None = None
            if settings.EMAIL_OUTBOX_DRAIN_ENABLED and get_active_entrypoint() in (
                "web",
                "worker",
            ):
                email_outbox_task = asyncio.create_task(deps.email_outbox_drain_loop())
                logger.info(
                    "邮件 outbox 自动排空已启动（entrypoint=%s, interval=%ss）",
                    get_active_entrypoint(),
                    settings.EMAIL_OUTBOX_DRAIN_INTERVAL_SECONDS,
                )
            else:
                logger.info(
                    "EMAIL_OUTBOX_DRAIN_ENABLED=false 或入口不适用，邮件 outbox 自动排空不启动"
                )

            # 批次二十：URL/网站连接器同步循环（CONNECTOR_ENABLED 门控）。
            # web 与 worker 入口都启动；到期领取用 FOR UPDATE SKIP LOCKED 互斥，
            # 不会重复同步同一数据源。无新 Kafka topic：文档走本机处理。
            connector_task: asyncio.Task | None = None
            if settings.CONNECTOR_ENABLED and get_active_entrypoint() in ("web", "worker"):
                connector_task = asyncio.create_task(deps.connector_sync_loop())
                logger.info("URL 连接器同步循环已启动（entrypoint=%s）", get_active_entrypoint())
            else:
                logger.info("CONNECTOR_ENABLED=false 或入口不适用，URL 连接器同步循环不启动")

            # issue #478：Webhook outbox poll 循环。issue #497：``web`` 与
            # ``worker`` 入口都启动（worker 部署也能消费投递；两入口/多实例
            # 并行时靠 ``FOR UPDATE SKIP LOCKED`` 互斥，领取后立即提交租约
            # token，fencing 保证不会双写）。启用时**任何入口**都先过
            # fail-closed 的 key 校验（配置错误不应因入口不同而被静默容忍）。
            webhook_task: asyncio.Task | None = None
            if settings.WEBHOOKS_ENABLED:
                from app.services.webhook_service import (
                    validate_webhook_settings,
                    webhook_service,
                )

                validate_webhook_settings()
                if get_active_entrypoint() in ("web", "worker"):
                    webhook_task = asyncio.create_task(webhook_service.poll_loop())
                    logger.info(
                        "Webhook outbox poll 已启动（entrypoint=%s, interval=%ss）",
                        get_active_entrypoint(),
                        settings.WEBHOOK_WORKER_POLL_SECONDS,
                    )
                else:
                    logger.info(
                        "Webhook outbox poll 仅在 web/worker 入口启动（当前 entrypoint=%s）",
                        get_active_entrypoint(),
                    )
            else:
                logger.info("WEBHOOKS_ENABLED=false，Webhook outbox poll 不启动")

            # 批次四十：组织出站 Webhook 投递 poll 循环（OUTBOUND_WEBHOOKS_ENABLED
            # 门控，默认关）。web/worker 入口都启动；多实例靠 FOR UPDATE SKIP
            # LOCKED + attempts fencing 互斥，不会重复写回。入队由连接器同步失败
            # 旁路触发，本循环只负责领取与发送，绝不阻塞同步链路。
            outbound_webhook_task: asyncio.Task | None = None
            if settings.OUTBOUND_WEBHOOKS_ENABLED and get_active_entrypoint() in ("web", "worker"):
                from app.services.outbound_webhook_service import outbound_webhook_service

                outbound_webhook_task = asyncio.create_task(outbound_webhook_service.poll_loop())
                logger.info(
                    "出站 Webhook 投递 poll 已启动（entrypoint=%s, interval=%ss）",
                    get_active_entrypoint(),
                    settings.OUTBOUND_WEBHOOK_POLL_SECONDS,
                )
            else:
                logger.info(
                    "OUTBOUND_WEBHOOKS_ENABLED=false 或入口不适用，出站 Webhook poll 不启动"
                )

            # 批次五十七：IM 网关 outbox poll（IM_GATEWAY_ENABLED 门控，默认关）。
            # 入站端点只验签登记（202），本循环负责绑定解析/Agent 运行/回复发送；
            # web/worker 入口都启动，多实例靠 FOR UPDATE SKIP LOCKED + token fencing
            # 互斥（与入站 webhook 同语义）。启用时先做 fail-closed key 校验。
            im_gateway_task: asyncio.Task | None = None
            if settings.IM_GATEWAY_ENABLED:
                from app.services.im_gateway.crypto import validate_im_settings
                from app.services.im_gateway.service import im_gateway_service

                validate_im_settings()
                if get_active_entrypoint() in ("web", "worker"):
                    im_gateway_task = asyncio.create_task(im_gateway_service.poll_loop())
                    logger.info(
                        "IM 网关 outbox poll 已启动（entrypoint=%s, interval=%ss）",
                        get_active_entrypoint(),
                        settings.IM_WORKER_POLL_SECONDS,
                    )
                else:
                    logger.info(
                        "IM 网关 outbox poll 仅在 web/worker 入口启动（当前 entrypoint=%s）",
                        get_active_entrypoint(),
                    )
            else:
                logger.info("IM_GATEWAY_ENABLED=false，IM 网关 outbox poll 不启动")

            logger.info("所有服务初始化完成")

            # issue #477：持久终端回收循环（web 入口；worker 不跑）。
            # TERMINAL_ENABLED=false 时 terminal_service.startup() 直接 no-op；
            # 启动失败（Redis/Docker 抖动）不影响主启动——终端 API 自身会 503。
            if get_active_entrypoint() == "web":
                try:
                    await deps.terminal_service_startup()
                except Exception as e:
                    logger.warning(f"持久终端回收循环启动失败（不影响启动）: {e}")
            else:
                logger.info("worker 入口不启动终端回收循环")

            # 批次五十八：会话工作区 TTL/tombstone reaper（web 入口；默认开启）。
            # 多实例靠 tombstone 条件状态与幂等对象删除收敛；失败只告警。
            workspace_reaper_task: asyncio.Task | None = None
            if (
                get_active_entrypoint() in ("web", "worker")
                and getattr(settings, "WORKSPACE_ENABLED", True)
                and getattr(settings, "WORKSPACE_REAPER_ENABLED", True)
            ):
                try:
                    from app.services.workspace_service import reaper_loop

                    workspace_reaper_task = asyncio.create_task(reaper_loop())
                    logger.info(
                        "会话工作区 reaper 已启动（entrypoint=%s, interval=%ss）",
                        get_active_entrypoint(),
                        getattr(settings, "WORKSPACE_REAPER_INTERVAL_SECONDS", 3600),
                    )
                except Exception as e:
                    logger.warning(f"会话工作区 reaper 启动失败（不影响启动）: {e}")
            else:
                logger.info("会话工作区 reaper 未启用")

        except Exception as e:
            logger.error(f"服务初始化失败: {str(e)}")
            try:
                await mcp_exit_stack.aclose()
            except Exception as close_error:  # noqa: BLE001 — 收尾失败不掩盖原始启动错误
                logger.warning(f"MCP 入站 Server 启动失败后的收尾异常: {close_error}")
            raise

        try:
            yield
        finally:
            # 先摘入站 MCP（Session Manager 任务组 + 连接）。放在 finally 里，
            # 即使 lifespan 被取消/异常打断也不会留下悬空任务组。
            try:
                await mcp_exit_stack.aclose()
                logger.info("MCP 入站 Server session manager 已关闭")
            except Exception as e:
                logger.warning(f"MCP 入站 Server 关闭失败: {e}")

        # 关闭服务
        logger.info("DocMind 文档问答与合同核验平台 关闭中...")

        # 再关出站 MCP client：注销动态工具 + 关闭常驻子进程/会话（内部自兜异常）
        try:
            from app.agent.mcp.manager import mcp_manager

            await mcp_manager.shutdown()
        except Exception as e:
            logger.warning(f"MCP 关闭失败: {e}")

        # 取消指标监控快照任务
        try:
            if metrics_task:
                metrics_task.cancel()
                logger.info("指标监控快照任务已取消")
        except Exception as e:
            logger.warning(f"取消指标监控快照任务失败: {e}")

        # 取消定时任务调度器（在途运行随事件循环终止；其任务行保持 RUNNING 可恢复）
        try:
            if scheduler_task:
                scheduler_task.cancel()
                logger.info("定时任务调度器已取消")
            if workflow_trigger_task:
                workflow_trigger_task.cancel()
                logger.info("工作流触发器调度器已取消")
        except Exception as e:
            logger.warning(f"取消定时任务调度器失败: {e}")

        # 取消邮件 outbox 自动排空（在途投递随事件循环终止；领取租约到期后
        # 下一轮可重新领取，不丢邮件）
        try:
            if email_outbox_task:
                email_outbox_task.cancel()
                logger.info("邮件 outbox 自动排空已取消")
        except Exception as e:
            logger.warning(f"取消邮件 outbox 自动排空失败: {e}")

        # 取消 URL 连接器同步循环（在途同步随事件循环终止；next_sync_at 已
        # 在领取时推进，下一轮按间隔重试）
        try:
            if connector_task:
                connector_task.cancel()
                logger.info("URL 连接器同步循环已取消")
        except Exception as e:
            logger.warning(f"取消 URL 连接器同步循环失败: {e}")

        # 取消 Webhook outbox poll（在途处理随事件循环终止；processing 行由
        # 10 分钟租约超时后重新领取，不丢事件）
        try:
            if webhook_task:
                webhook_task.cancel()
                logger.info("Webhook outbox poll 已取消")
        except Exception as e:
            logger.warning(f"取消 Webhook outbox poll 失败: {e}")

        # 取消出站 Webhook 投递 poll（在途发送随事件循环终止；领取时已把
        # next_attempt_at 推到 60s 租约到期后，下一轮可重新领取）
        try:
            if outbound_webhook_task:
                outbound_webhook_task.cancel()
                logger.info("出站 Webhook 投递 poll 已取消")
        except Exception as e:
            logger.warning(f"取消出站 Webhook 投递 poll 失败: {e}")

        # 取消 IM 网关 outbox poll（在途处理随事件循环终止；processing/replying
        # 行由租约超时后重新领取，不丢事件）
        try:
            if im_gateway_task:
                im_gateway_task.cancel()
                logger.info("IM 网关 outbox poll 已取消")
        except Exception as e:
            logger.warning(f"取消 IM 网关 outbox poll 失败: {e}")

        # 批次八十三：关闭前有界排空在线评测采样/自动评委后台任务（避免丢样本；
        # 任务自身吞异常，失败只告警，不阻断关机）。
        try:
            from app.services.eval_online_loop_service import drain_pending_hooks

            await asyncio.wait_for(drain_pending_hooks(), timeout=5.0)
        except Exception as e:
            logger.warning(f"排空在线评测后台任务失败（不影响关闭）: {e}")

        # 持久终端收尾（issue #477）：停回收循环 + 关闭本地会话（尽力而为）
        try:
            await deps.terminal_service_stop()
        except Exception as e:
            logger.warning(f"关闭终端服务失败: {e}")

        # 批次五十八：取消工作区 reaper（在途单轮随事件循环终止，tombstone 可重试）
        try:
            if workspace_reaper_task:
                workspace_reaper_task.cancel()
                logger.info("会话工作区 reaper 已取消")
        except Exception as e:
            logger.warning(f"取消会话工作区 reaper 失败: {e}")

        # 关闭Kafka Producer
        await deps.kafka_producer.stop()

        # 关闭Elasticsearch连接
        try:
            if deps.es_client:
                await deps.es_client.close()
        except Exception as e:
            logger.error(f"关闭Elasticsearch连接失败: {e}")

        # 关闭Redis连接
        try:
            await deps.close_redis()
        except Exception as e:
            logger.error(f"关闭Redis连接失败: {e}")

        # 关闭MinIO客户端
        try:
            if minio_client:
                pass  # MinIO sync client - no explicit close needed
        except Exception as e:
            logger.error(f"关闭MinIO连接失败: {e}")

        # 关闭数据库连接
        try:
            await deps.close_db()
        except Exception as e:
            logger.error(f"关闭数据库连接失败: {e}")

    return lifespan


lifespan = build_lifespan(DEFAULT_LIFESPAN_DEPS)


# ── 健康检查（模块级；app.main 兼容导出，单测可直接调用）──────────

# ── Application start time for health check uptime ──────────────
_APP_START_TIME: float = time.time()

# 知识库对账阈值（issue #223）：索引 chunk 覆盖率低于该值判 unhealthy；
# [阈值, 1.0) 判 degraded（部分 chunk 缺失，尚可服务但需告警）。
_KB_COVERAGE_THRESHOLD: float = 0.95

# ES cardinality 在 precision_threshold（见下方查询，取 ES 允许的最大值 40000）
# 以内近似精确；超过后是 HLL 估计值（p=16，标准误约 0.4%）。大库按 2%（约 5σ）
# 容差判断「文档数变少」，且估计值对同一索引快照是确定性的 —— 容差放窄会让
# 一次 bad draw 持续摘流直到索引数据变化，而不是靠 failureThreshold 自愈。
_KB_DOC_CARDINALITY_EXACT_LIMIT: int = 40000
_KB_DOC_COUNT_TOLERANCE: float = 0.98
# 作用域对账上限：按本库 document_id 做 terms 查询，文档数过大时退回全索引口径
# （查询数与内存随文档数线性增长；>2 万的部署应使用独立索引而非共享索引）。
_KB_SCOPE_MAX_DOCS: int = 20000
_KB_SCOPE_BATCH: int = 2000


async def _knowledge_base_health() -> tuple[str, dict]:
    """检查知识库**索引的内容**，而不只是 ES 进程活着。

    `_check_elasticsearch` 查的是集群健康（green/yellow）—— **一个全新的空集群同样
    healthy**，所以它对「索引里一篇都没有」完全沉默。issue #183 就是这个缺口：
    文档表里 10 篇标着 INDEXED、ES 里 0 篇，而 `/health` 五项全绿。

    issue #223 起按**内容对账**，能抓出四类不一致：

    1. 索引配置错误（维度不匹配等，见 `get_index_error`）→ `unhealthy`
    2. 有文档声称已索引，但索引里一条 chunk 都没有 → `unhealthy`（#183 的「假状态」）
    3. **部分丢失**：索引里出现的去重 document_id 数 < 文档表声称 INDEXED 的文档数
       → `unhealthy`（旧口径 `indexed_chunks == 0` 对「10 篇只进 1 篇」完全沉默）
    4. **chunk 覆盖率不足**：ES chunk 总数 / 文档表 `SUM(chunk_count)` < 0.95
       → `unhealthy`；0.95–1.0 → `degraded`（可服务，但要告警）

    索引为空且没有文档声称已索引 → `healthy`（全新部署，合法）。

    对账基线**排除有未终局处理任务（QUEUED/PROCESSING）的文档**：重建接口会先删
    ES 旧 chunk、但让文档保持 INDEXED 直到 worker 接单（见 `/knowledge/rebuild`
    与 worker 的 PARSING 接管）。不排除的话，一次正常的单文档重建就会让所有副本
    `/readyz` 摘流（worker 积压时窗口无上界）。

    `details` 暴露 `indexed_chunks` / `indexed_documents` / `documents_marked_indexed` /
    `expected_chunks` / `coverage_ratio` / `document_coverage_ratio` / `mismatch`；
    索引中多出的陈旧/在途文档与 chunk（`extra_documents` / `extra_chunks`）会虚增
    统计、可能掩盖部分丢失，一并暴露便于诊断。

    抽成模块级函数是为了能独立测试 —— 埋在 `/health` 的闭包里就只能整端点测。
    """
    from app.core.elasticsearch import get_elasticsearch, get_index_error

    details: dict = {}

    cfg_err = get_index_error()
    if cfg_err:
        details["index_error"] = cfg_err
        return "unhealthy", details

    # ES 查询同时取 chunk 总数与去重 document_id 数。只看 count 不够 ——
    # 1 条 chunk 也能让「10 篇声称 INDEXED」看起来有数据（#223）。
    # 带 query 时用于「本库 document_id 集合」的作用域查询（共享索引安全）。
    client = await get_elasticsearch()

    async def _search_stats(query: dict | None = None) -> tuple[int, int]:
        kwargs: dict = {
            "index": settings.ELASTICSEARCH_INDEX_NAME,
            "size": 0,
            "track_total_hits": True,
        }
        if query is not None:
            kwargs["query"] = query
        res = await asyncio.wait_for(
            client.search(
                **kwargs,
                aggs={
                    "documents": {
                        # 精度阈值设高：对账要的是「文档数是否变少」，近似误差会误报。
                        "cardinality": {
                            "field": "document_id",
                            "precision_threshold": _KB_DOC_CARDINALITY_EXACT_LIMIT,
                        }
                    }
                },
            ),
            timeout=3,
        )
        hits_total = (res.get("hits") or {}).get("total") or {}
        documents_agg = (res.get("aggregations") or {}).get("documents") or {}
        return int(hits_total.get("value") or 0), int(documents_agg.get("value") or 0)

    total_chunks, total_docs = await _search_stats()
    details["index_name"] = settings.ELASTICSEARCH_INDEX_NAME
    details["index_total_chunks"] = total_chunks
    details["index_total_documents"] = total_docs
    indexed_chunks, indexed_docs = total_chunks, total_docs
    details["indexed_chunks"] = indexed_chunks
    details["indexed_documents"] = indexed_docs

    # 与数据库对账：有多少文档**声称**已索引、按 chunk_count 应有多少 chunk。
    # 有未终局处理任务的文档从基线中排除（重建窗口：ES chunk 已删、状态仍 INDEXED，
    # 直到 worker 接单才变 PARSING —— 见 `/knowledge/rebuild`）。
    from sqlalchemy import func, select

    # 局部导入是**有意的**（勿"顺手清理"）：测试以 patch("app.core.database.AsyncSessionLocal")
    # 替换会话工厂，需在调用时重新解析；模块级绑定会绕过 patch（见 test_index_visibility）。
    from app.core.database import AsyncSessionLocal
    from app.models.document import Document, DocumentStatus
    from app.models.knowledge_job import KnowledgeJobStatus, KnowledgeProcessingJob

    # 只排除**最新**处理任务未终局的文档：更早的 task 可能永远停在 QUEUED
    # （STALE_RUN 不回写旧 job），若按「存在任一未终局 job」排除，该文档会永久
    # 退出对账基线，后续真实丢失就再也发现不了。
    latest_job_id = (
        select(func.max(KnowledgeProcessingJob.id))
        .where(KnowledgeProcessingJob.document_id == Document.id)
        .correlate(Document)
        .scalar_subquery()
    )
    active_job = (
        select(KnowledgeProcessingJob.id)
        .where(
            KnowledgeProcessingJob.id == latest_job_id,
            KnowledgeProcessingJob.status.in_(
                [KnowledgeJobStatus.QUEUED, KnowledgeJobStatus.PROCESSING]
            ),
        )
        .exists()
    )

    async with AsyncSessionLocal() as sess:
        q = await sess.execute(
            select(
                func.count(),
                func.coalesce(func.sum(Document.chunk_count), 0),
            )
            .select_from(Document)
            .where(Document.status == DocumentStatus.INDEXED)
            .where(~active_job)
            .where(Document.chunk_count > 0)
        )
        claimed, expected_chunks = q.one()
        empty_claimed = (
            await sess.execute(
                select(func.count())
                .select_from(Document)
                .where(Document.status == DocumentStatus.INDEXED)
                .where(~active_job)
                .where(Document.chunk_count == 0)
            )
        ).scalar() or 0
        details["empty_indexed_documents"] = int(empty_claimed)
    claimed = int(claimed or 0)
    expected_chunks = int(expected_chunks or 0)
    details["documents_marked_indexed"] = claimed
    details["expected_chunks"] = expected_chunks
    # 索引中不属于对账基线的多余文档/chunk（失败任务残留、在途文档、陈旧数据）
    # 会虚增统计并可能掩盖部分丢失 —— 暴露出来，便于定位「为何覆盖率看起来是满的」。
    details["extra_documents"] = max(0, indexed_docs - claimed)
    if expected_chunks > 0:
        details["extra_chunks"] = max(0, indexed_chunks - expected_chunks)

    # 作用域对账：按「本库文档 id 集合」过滤 ES。共享索引里其它库的文档既不能
    # 补平本库的缺失（假绿），也不该让本库的完整索引被误判（假红）。
    if 0 < claimed <= _KB_SCOPE_MAX_DOCS:
        async with AsyncSessionLocal() as sess:
            ids_result = await sess.execute(
                select(Document.id)
                .select_from(Document)
                .where(Document.status == DocumentStatus.INDEXED)
                .where(~active_job)
                .where(Document.chunk_count > 0)
            )
            doc_ids = [str(doc_id) for doc_id in ids_result.scalars().all()]
        if doc_ids:
            scoped_chunks = 0
            scoped_docs = 0
            for start in range(0, len(doc_ids), _KB_SCOPE_BATCH):
                batch = doc_ids[start : start + _KB_SCOPE_BATCH]
                chunks, docs = await _search_stats({"terms": {"document_id": batch}})
                scoped_chunks += chunks
                scoped_docs += docs
            indexed_chunks, indexed_docs = scoped_chunks, scoped_docs
            details["scope"] = "document_ids"
            details["indexed_chunks"] = indexed_chunks
            details["indexed_documents"] = indexed_docs
            details["extra_documents"] = max(0, total_docs - indexed_docs)
            details["extra_chunks"] = max(0, total_chunks - indexed_chunks)
    else:
        details["scope"] = "index_global"

    # 共享索引里多出的「非本库」文档：作用域模式下已被排除；全索引模式下仅提示。
    extra_docs = int(details.get("extra_documents") or 0)
    if extra_docs:
        if claimed == 0:
            details["scope_note"] = (
                f"索引 {settings.ELASTICSEARCH_INDEX_NAME} 中另有 {extra_docs} 篇文档，"
                "但本库没有声称 INDEXED 的文档（不计入缺失判定）"
            )
        elif details.get("scope") == "document_ids":
            details["scope_note"] = (
                f"索引 {settings.ELASTICSEARCH_INDEX_NAME} 中另有 {extra_docs} 篇不属于本库"
                "状态基线的文档（共享索引/陈旧数据），已按本库 document_id 作用域排除"
            )
        else:
            details["scope_note"] = (
                f"索引 {settings.ELASTICSEARCH_INDEX_NAME} 中另有 {extra_docs} 篇不属于本库"
                "状态基线的文档；当前按全索引口径对账（本库文档数超过作用域上限）"
            )
    if details.get("empty_indexed_documents"):
        details["empty_notice"] = (
            f"另有 {details['empty_indexed_documents']} 篇文档状态为 INDEXED 但 chunk_count=0"
            "（无内容可索引），未计入本库缺失判定"
        )

    if claimed == 0:
        # 全新部署（或索引里只有未被声称的陈旧数据）：没有「状态 vs 现实」矛盾。
        return "healthy", details

    if indexed_chunks == 0:
        # 状态在撒谎 —— 这正是「检索恒返回 0 条却没人在意」的根源（#183）
        details["mismatch"] = (
            f"{claimed} 篇文档状态为 INDEXED，但索引 {settings.ELASTICSEARCH_INDEX_NAME} "
            f"中找不到这些文档的任何 chunk"
        )
        return "unhealthy", details

    # 按 document_id 去重数对账：部分文档整篇丢失时，chunk 总数可能仍然"够"（#223）。
    # cardinality 在 precision_threshold 以内近似精确；超过后允许 2% 的 HLL 估计误差。
    # 用 max(claimed, indexed_docs) 判定是否进入近似区间 —— 多余/在途文档可能让
    # 真实基数超过阈值，而 claimed 本身还在阈值以内。
    doc_coverage_ratio = min(indexed_docs / claimed, 1.0)
    details["document_coverage_ratio"] = round(doc_coverage_ratio, 4)
    if max(claimed, indexed_docs) > _KB_DOC_CARDINALITY_EXACT_LIMIT:
        doc_shortfall = indexed_docs < claimed * _KB_DOC_COUNT_TOLERANCE
    else:
        doc_shortfall = indexed_docs < claimed

    if doc_shortfall:
        details["mismatch"] = (
            f"{claimed} 篇文档状态为 INDEXED，索引 {settings.ELASTICSEARCH_INDEX_NAME} 中"
            f"只找到 {indexed_docs} 篇的 chunk —— {claimed - indexed_docs} 篇文档完全检索不到"
            + (f"（索引另有 {extra_docs} 篇非本库文档，已排除）" if extra_docs else "")
        )
        return "unhealthy", details

    # chunk 覆盖率：ES chunk 总数 / 文档表 chunk_count 之和。
    # 历史数据未回填 chunk_count（expected_chunks == 0）时退回文档覆盖率。
    if expected_chunks > 0:
        coverage_ratio = indexed_chunks / expected_chunks
    else:
        coverage_ratio = min(indexed_docs / claimed, 1.0)
    details["coverage_ratio"] = round(coverage_ratio, 4)

    if coverage_ratio < _KB_COVERAGE_THRESHOLD:
        details["mismatch"] = (
            f"索引 {settings.ELASTICSEARCH_INDEX_NAME} chunk 覆盖率 "
            f"{coverage_ratio:.1%} 低于阈值 {_KB_COVERAGE_THRESHOLD:.0%}"
            f"（文档表声称 {expected_chunks} 个 chunk，索引中 {indexed_chunks} 个）"
        )
        return "unhealthy", details

    if coverage_ratio < 1.0:
        details["mismatch"] = (
            f"索引 {settings.ELASTICSEARCH_INDEX_NAME} chunk 覆盖率 {coverage_ratio:.1%}"
            f"（文档表声称 {expected_chunks} 个 chunk，索引中 {indexed_chunks} 个）—— "
            f"部分 chunk 未入索引"
        )
        return "degraded", details

    return "healthy", details


# ── 探针检查项（issue #223：从 /health 闭包里抽出来，供 /health 与 /readyz 复用）──
# 每个函数返回状态字符串；知识库检查额外返回细节 dict。
# 函数内**局部导入**依赖是有意的：测试通过 patch("app.core.database.AsyncSessionLocal")
# 等目标替换全局对象，模块级绑定会绕过 patch。
async def _check_database() -> str:
    try:
        from app.core.database import AsyncSessionLocal

        async with AsyncSessionLocal() as sess:
            from sqlalchemy import text

            await sess.execute(text("SELECT 1"))
        return "healthy"
    except Exception as e:
        logger.warning("Health check — database: %s", e)
        return "unhealthy"


async def _check_redis() -> str:
    try:
        from app.core.redis import redis_client as _rc

        if _rc:
            await asyncio.wait_for(_rc.ping(), timeout=2)
            return "healthy"
        return "disabled"
    except TimeoutError:
        return "degraded"
    except Exception as e:
        logger.debug("Health check — redis: %s", e)
        return "degraded"


async def _check_elasticsearch() -> str:
    try:
        from app.core.elasticsearch import es_client as _ec

        if _ec:
            health = await asyncio.wait_for(_ec.cluster.health(), timeout=3)
            es_status = health.get("status", "unknown")
            return "healthy" if es_status in ("green", "yellow") else "unhealthy"
        return "disabled"
    except TimeoutError:
        return "degraded"
    except Exception as e:
        logger.debug("Health check — elasticsearch: %s", e)
        return "degraded"


def _reranker_status_payload() -> dict:
    """部署真实性：/health、/readyz 与启动日志共用的 reranker 真状态。

    本地交叉编码器依赖不在默认镜像里；缺失时必须显式报告 provider/degraded，
    不允许把「默认 local」当成实际运行路径。状态探测失败本身按 degraded 暴露
    （fail-closed 的可观测性，不影响检索可用性/就绪判定）。
    """
    try:
        from app.rag.reranker import rerank_runtime_status

        return rerank_runtime_status()
    except Exception as e:  # noqa: BLE001 — 诊断端点不得因探测失败整体 500
        logger.warning("Reranker status probe failed: %s", e)
        return {
            "enabled": True,
            "use_local": True,
            "local_available": False,
            "local_missing_deps": [],
            "local_model": None,
            "provider": "degraded",
            "rerank_provider": "degraded",
            "degraded": True,
            "rerank_degraded": True,
            "reason": f"status_probe_failed: {type(e).__name__}",
            "model": None,
        }


async def _check_minio() -> str:
    try:
        from app.core.minio_client import minio_client as _mc

        if _mc and _mc.client:
            bucket = _mc.bucket_name
            exists = await asyncio.wait_for(
                asyncio.get_event_loop().run_in_executor(None, _mc.client.bucket_exists, bucket),
                timeout=3,
            )
            return "healthy" if exists else "degraded"
        return "disabled"
    except TimeoutError:
        return "degraded"
    except Exception as e:
        logger.debug("Health check — minio: %s", e)
        return "degraded"


async def _check_kafka() -> str:
    try:
        from app.core.kafka_client import kafka_producer as _kp

        if _kp and _kp.producer:
            # Kafka producer doesn't have a great liveness check without sending,
            # just report if it was started successfully
            return "healthy"
        return "disabled"
    except Exception as e:
        logger.debug("Health check — kafka: %s", e)
        return "degraded"


async def _check_knowledge_base(
    health_check: Callable[[], Any] | None = None,
) -> tuple[str, dict]:
    """薄封装 —— 真正的判断在模块级 `_knowledge_base_health()` 里（便于单测）。"""
    from elasticsearch import ApiError, NotFoundError

    try:
        return await (health_check or _knowledge_base_health)()
    except TimeoutError:
        # 瞬时超时：保留告警语义（/health degraded），不因此摘流。
        return "degraded", {}
    except NotFoundError as e:
        # 索引被带外删除 / 别名丢失：不是抖动，检索已完全不可用 → unhealthy。
        # 若吞成 degraded，/readyz 会在检索全挂时仍返回 200（fail-open）。
        return "unhealthy", {"index_error": f"知识库索引不存在或不可读: {e}"}
    except ApiError as e:
        # 确定性客户端错误（mapping 400、鉴权 401/403、索引 404）不是抖动，
        # 同样 fail-closed；429/5xx 等瞬时错误留给 degraded。
        if e.status_code in (400, 401, 403, 404):
            return "unhealthy", {"index_error": f"知识库索引查询失败（HTTP {e.status_code}）: {e}"}
        logger.debug("Health check — knowledge_base: %s", e)
        return "degraded", {}
    except Exception as e:
        logger.debug("Health check — knowledge_base: %s", e)
        return "degraded", {}


async def _collect_checks(checks: dict) -> tuple[dict, dict]:
    """并发执行一组检查并归一化结果（异常不拖垮整个端点）。

    检查返回 ``str`` 或 ``(str, dict)``；意外异常按 fail-closed 记为 ``unhealthy``。
    """
    names = list(checks)
    results = await asyncio.gather(*checks.values(), return_exceptions=True)
    services: dict[str, str] = {}
    details: dict = {}
    for name, result in zip(names, results, strict=True):
        if isinstance(result, BaseException):
            services[name] = "unhealthy"
            logger.warning("Health check — %s: %s", name, result)
        elif isinstance(result, tuple):
            status, extra = result
            services[name] = status
            details.update(extra or {})
        else:
            services[name] = result
    return services, details


async def _run_health_checks() -> tuple[dict, dict]:
    """`/health` 的六项依赖检查（含 redis/minio/kafka 等非关键项）。"""
    return await _collect_checks(
        {
            "database": _check_database(),
            "redis": _check_redis(),
            "elasticsearch": _check_elasticsearch(),
            "minio": _check_minio(),
            "kafka": _check_kafka(),
            "knowledge_base": _check_knowledge_base(),
        }
    )


async def _run_readiness_checks() -> tuple[dict, dict]:
    """`/readyz` 的四项就绪检查：DB + Redis + ES 集群健康 + 知识库对账。"""
    return await _collect_checks(
        {
            "database": _check_database(),
            "redis": _check_redis(),
            "elasticsearch": _check_elasticsearch(),
            "knowledge_base": _check_knowledge_base(),
        }
    )


def _is_ready(services: dict) -> bool:
    """就绪口径：DB、Redis 与 ES 必须 healthy，知识库对账不得为 unhealthy。

    Redis 是认证黑名单的硬依赖：disabled/degraded（含 ping 超时）都不能接流量，
    否则已注销 Token 的黑名单查询会 fail-closed 503。不得改成黑名单失败放行。
    ES 的 ``disabled`` 与 ``degraded`` 同样视为不可用。
    KB 的 ``degraded``（如 95%–100% 的 chunk 覆盖率）只告警、不摘流：索引抖动时
    整批 Pod 被摘流的代价大于少量 chunk 暂时缺失。
    """
    if services.get("database") != "healthy":
        return False
    if services.get("redis") != "healthy":
        return False
    if services.get("elasticsearch") != "healthy":
        return False
    return services.get("knowledge_base") != "unhealthy"


def _overall_status(services: dict) -> str:
    """Overall status: all healthy -> healthy, any unhealthy -> unhealthy, else degraded."""
    status_values = list(services.values())
    if all(v == "healthy" for v in status_values):
        return "healthy"
    if any(v == "unhealthy" for v in status_values):
        return "unhealthy"
    return "degraded"


# ── 批次 79：引用 rollout 健康口径 ─────────────────────────────
# strict 迁移期间最重要的运维事实是「还有多少分块没有 parser 原文」。
# /health 只做诊断（恒 200），60 秒缓存避免高频探针反复全表计数；
# 查询失败返回 unknown，绝不把「查不到」伪装成 0。
_CITATION_INVENTORY_TTL_SECONDS = 60.0
_citation_inventory_cache: tuple[float, dict] | None = None


async def _citation_inventory_health() -> dict:
    global _citation_inventory_cache
    now = time.time()
    if _citation_inventory_cache is not None:
        cached_at, cached = _citation_inventory_cache
        if now - cached_at < _CITATION_INVENTORY_TTL_SECONDS:
            return dict(cached)

    payload: dict
    try:
        # 局部导入是有意的：测试通过 patch("app.core.database.AsyncSessionLocal")
        # 隔离 DB；模块级导入会让 patch 失效。
        from sqlalchemy import func, or_, select

        from app.core.config import settings as _settings
        from app.core.database import AsyncSessionLocal
        from app.models.document import Document, DocumentChunk

        async with AsyncSessionLocal() as sess:
            total_chunks = int(
                (await sess.execute(select(func.count()).select_from(DocumentChunk))).scalar_one()
                or 0
            )
            legacy_chunks = int(
                (
                    await sess.execute(
                        select(func.count())
                        .select_from(DocumentChunk)
                        .where(
                            or_(
                                DocumentChunk.original_text.is_(None),
                                DocumentChunk.original_text == "",
                            )
                        )
                    )
                ).scalar_one()
                or 0
            )
            legacy_documents = int(
                (
                    await sess.execute(
                        select(func.count())
                        .select_from(Document)
                        .where(
                            or_(
                                Document.content_sha256.is_(None),
                                Document.content_sha256 == "",
                            )
                        )
                    )
                ).scalar_one()
                or 0
            )
        ratio = (legacy_chunks / total_chunks) if total_chunks else 0.0
        payload = {
            # 文档缺 content_sha256 同样意味着未对齐批次 66/79 的引用契约；
            # 只看 chunk 会把「文档级 legacy」误报成 ok。
            "status": "needs_reindex" if (legacy_chunks or legacy_documents) else "ok",
            "provenance_mode": _settings.RAG_SOURCE_PROVENANCE_MODE,
            "total_chunks": total_chunks,
            "legacy_chunks": legacy_chunks,
            "legacy_documents": legacy_documents,
            "legacy_ratio": round(ratio, 6),
        }
    except Exception as exc:  # noqa: BLE001 — 诊断视图不得因计数失败而 500
        logger.warning("citation inventory health unavailable: %s", exc)
        payload = {
            "status": "unknown",
            "provenance_mode": getattr(settings, "RAG_SOURCE_PROVENANCE_MODE", "unknown"),
        }
    _citation_inventory_cache = (now, dict(payload))
    return payload


# ── 异常处理器（模块级）──────────────────────────────────────────


# 异常处理
def _public_response_headers(
    request: Request, headers: dict[str, str] | None = None
) -> dict[str, str] | None:
    """合并端点登记的统一安全头（批次十七公开面）；其它端点保持原样。"""
    merged: dict[str, str] = dict(headers or {})
    public_headers = getattr(getattr(request, "state", None), "public_headers", None)
    if isinstance(public_headers, dict):
        merged.update(public_headers)
    return merged or None


async def app_error_handler(request: Request, exc: AppError):
    """Domain exception handler — converts AppError subclasses to JSON."""
    request_id = getattr(getattr(request, "state", None), "request_id", None)
    # RFC 9110：401 MUST 携带 `WWW-Authenticate`。`AuthenticationError` 及其子类
    # 走的是这条 handler，此前同样没有该头（issue #82）。
    base_headers: dict[str, str] = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else {}
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "success": False,
            "code": exc.status_code,
            "error_code": exc.error_code,
            "message": exc.message,
            "detail": exc.detail,
            "request_id": request_id,
            "data": None,
        },
        headers=_public_response_headers(request, base_headers),
    )


async def http_exception_handler(request: Request, exc: HTTPException):
    """HTTP异常处理：同时返回 message 和 detail，便于前端展示"""
    request_id = getattr(getattr(request, "state", None), "request_id", None)
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "success": False,
            "code": exc.status_code,
            "message": exc.detail if isinstance(exc.detail, str) else str(exc.detail),
            "detail": exc.detail,
            "request_id": request_id,
            "data": None,
        },
        # 必须透传：RFC 9110 规定 401 MUST 携带 `WWW-Authenticate`。
        # 原先没传这一项，导致 auth_service 里显式设置的 `WWW-Authenticate: Bearer`
        # 全部到不了客户端（issue #82）。
        headers=_public_response_headers(request, exc.headers),
    )


async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """请求参数验证异常处理"""
    request_id = getattr(getattr(request, "state", None), "request_id", None)

    # 提取错误信息中友好的提示
    errors = exc.errors()
    error_messages = []
    safe_errors = []
    for error in errors:
        field = ".".join(str(loc) for loc in error.get("loc", []))
        msg = error.get("msg", "")
        error_messages.append(f"字段 '{field}' 错误: {msg}")
        # 只回显定位/提示/类型：Pydantic 的 ``input``/``ctx`` 会带原始请求值，
        # 可能把答案/上下文正文回显到客户端与代理日志（隐私边界）。
        safe_errors.append({key: error[key] for key in ("loc", "msg", "type") if key in error})

    error_msg = "; ".join(error_messages)

    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={
            "success": False,
            "code": status.HTTP_422_UNPROCESSABLE_ENTITY,
            "message": f"参数校验失败: {error_msg}",
            "detail": safe_errors,
            "request_id": request_id,
            "data": None,
        },
        headers=_public_response_headers(request),
    )


async def general_exception_handler(request: Request, exc: Exception):
    """通用异常处理"""
    import traceback

    err_msg = f"{type(exc).__name__}: {str(exc)}"
    request_id = getattr(getattr(request, "state", None), "request_id", None)

    # 这条 handler 由 ServerErrorMiddleware（RequestIDMiddleware 外层）调用：
    # contextvar 此时已被 reset，`get_request_id()` 在这里返回 None。为了 5xx
    # 日志也能关联请求，只用 state 里的 id 临时绑定，写完立即复位。
    token = request_id_var.set(request_id) if request_id else None
    try:
        logger.error(f"未处理的异常: {err_msg}\n{traceback.format_exc()}")
    finally:
        if token is not None:
            request_id_var.reset(token)

    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "success": False,
            "code": status.HTTP_500_INTERNAL_SERVER_ERROR,
            "message": "服务器内部错误，请稍后重试或联系管理员",
            "detail": err_msg if settings.EXPOSE_EXCEPTION_DETAIL else "internal_server_error",
            "request_id": request_id,
            "data": None,
        },
        # 该响应由最外层的 ServerErrorMiddleware 直接发出，不经过
        # RequestIDMiddleware 的 send_wrapper，故这里显式补响应头。
        headers=_public_response_headers(
            request, {"X-Request-ID": request_id} if request_id else None
        ),
    )


OPENAPI_TAGS = [
    {"name": "认证", "description": "用户注册、登录、Token 管理、密码修改"},
    {"name": "用户管理", "description": "用户 CRUD、个人资料、会话管理、审计日志"},
    {"name": "文件管理", "description": "文件上传、下载、MinIO 存储"},
    {"name": "文档管理", "description": "文档解析、向量化、知识库构建（RAG 管线）"},
    {"name": "聊天", "description": "会话管理、消息发送、WebSocket/SSE 流式问答"},
    {"name": "知识库", "description": "知识库 CRUD、检索、统计"},
    {"name": "组织管理", "description": "组织 CRUD、成员管理、角色权限"},
    {"name": "系统监控", "description": "性能指标、健康检查、告警、RAG 质量评估"},
    {"name": "通知管理", "description": "通知 CRUD、已读标记、WebSocket 推送"},
    {"name": "提示词管理", "description": "提示词模板 CRUD"},
    {"name": "操作手册", "description": "系统操作手册管理"},
    {"name": "Agent工作流", "description": "工作流 CRUD、执行、调试"},
    {"name": "Agent记忆", "description": "短期/长期/工作记忆管理"},
    {"name": "智能Agent", "description": "PER Agent 对话、工具调用、组织技能库（评审门控）"},
    {"name": "会话分叉", "description": "会话 fork / seed / 谱系（issue #476）"},
    {"name": "定时任务", "description": "定时 agent 任务的 CRUD、暂停/恢复、立即触发"},
    {
        "name": "Webhook",
        "description": "入站 Webhook 规则管理、HMAC 验签投递与 outbox 处理（issue #478）",
    },
]


def build_app(
    profile: str | None = None,
    *,
    lifespan_override: Callable[[FastAPI], Any] | None = None,
) -> FastAPI:
    """构造 FastAPI 应用；profile 决定挂载哪些 bundle 的路由。

    ``profile=None`` 时使用当前已加载的 profile（未加载则等价 web）。
    """
    if profile is not None:
        load_settings(profile)
    bundles = get_active_bundles()

    app = FastAPI(
        title=settings.APP_NAME,
        version=settings.APP_VERSION,
        description="基于 DeepSeek 的企业级 AI Agent 系统（PER 架构），支持自主推理、工具调用、记忆学习、文档管理、混合检索与流式问答",
        lifespan=lifespan_override or lifespan,
        openapi_tags=OPENAPI_TAGS,
        contact={"name": "DocMind Team", "url": "https://github.com/docmind"},
        license_info={"name": "MIT"},
        openapi_url="/api/v1/openapi.json",
        # 批次六十四 / H-01：API Key 路由级默认拒绝。dm_ key 只能进入显式
        # 声明了 require_scope / require_jwt_user 的端点；JWT 与匿名请求不变。
        dependencies=[Depends(enforce_api_key_route_scope)],
    )

    # ---------------------------------------------------------------------------
    # Middleware stack (order matters — outermost runs first)
    # ---------------------------------------------------------------------------

    # 1. Request ID — registered first ⇒ innermost of this stack (Starlette 的
    #    add_middleware 插到列表头部、构建时反向包裹，最后注册的最外层)。因此它
    #    在 CORS 之后执行，下游代码都能拿到 request.state.request_id 与
    #    get_request_id()。
    app.add_middleware(RequestIDMiddleware)

    # 2. CORS
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.ALLOWED_ORIGINS,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
    )

    # 3. GZip compression
    app.add_middleware(GZipMiddleware, minimum_size=1000)

    # 4. Rate-limit + performance metrics (pure ASGI — no BaseHTTPMiddleware).
    #    Deliberately no global success-envelope middleware (T11 / 方案 B): success
    #    payloads keep their per-endpoint shapes (bare / {data} / {data:{data}}),
    #    the frontend unwraps tolerantly (utils/apiUnwrap.ts), and error paths use
    #    the unified envelope from the exception handlers below. The old wrapper
    #    (app/core/response_middleware.py) was never registered and could not have
    #    worked — responses from call_next expose no `.body`, so it always passed
    #    through unchanged — and is removed as dead code.
    if settings.ENABLE_RATE_LIMIT:
        app.add_middleware(RateLimitASGIMiddleware)
    app.add_middleware(PerformanceASGIMiddleware)

    # 5. 公开知识库安全头（纯 ASGI，不缓冲 SSE）：必须在最外层用户中间件，
    #    覆盖 Pydantic 422 / 限流 429 / 404 等不经端点体的响应。
    app.add_middleware(PublicKbSecurityHeadersMiddleware)

    # 6. SCIM 门控（批次二十五，纯 ASGI）：关闭时必须在 FastAPI 请求体校验
    #    之前对 SCIM 路径返回 404，避免非法 JSON 先得到 422 暴露端点形状。
    #    只匹配 /scim/v2 与 /api/v1/organizations/{id}/scim/*。
    app.add_middleware(ScimGateMiddleware)

    # 7. 出站 Webhook 门控（批次四十，纯 ASGI）：关闭时同样先于请求体校验
    #    对 /api/v1/organizations/{id}/outbound-webhooks* 返回 404。
    app.add_middleware(OutboundWebhookGateMiddleware)

    # 异常处理（handler 定义在模块级：app.main 兼容导出，且可被单测直接调用）
    app.add_exception_handler(AppError, app_error_handler)
    app.add_exception_handler(HTTPException, http_exception_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(Exception, general_exception_handler)
    # 批次二十五：SCIM 错误体（application/scim+json）独立于统一错误信封。
    app.add_exception_handler(ScimAPIError, scim_error_handler)

    # 健康检查端点 — enhanced with per-service dependency checks
    @app.get("/health")
    async def health_check():
        """Enhanced health check with per-service dependency status.

        **诊断视图，恒 200** —— 编排探针请用 `/livez`（存活）与 `/readyz`（就绪）：
        让 200/503 决定摘流，而不是让「能返回一份 JSON」被误当成「一切正常」（#223）。

        Returns overall status, readiness flag, individual service health, version,
        and uptime. Each service check has a short timeout and does not block the
        full check on a single failure.
        """
        services, kb_details = await _run_health_checks()

        uptime = time.time() - _APP_START_TIME if _APP_START_TIME > 0 else 0
        reranker = _reranker_status_payload()

        from app.core.document_queue import describe_queue_transport

        return {
            "status": _overall_status(services),
            # 与 /readyz 同口径；老调用方（前端 api/health.ts）继续读 status/version。
            "ready": _is_ready(services),
            "version": settings.APP_VERSION,
            "services": services,
            "uptime_seconds": round(uptime, 1),
            # 批次 79：引用 rollout 健康（legacy 分块计数；查询失败显式 unknown）。
            "citations": await _citation_inventory_health(),
            # 批次六十九：重排部署真相（provider=local/zhipu/llm/degraded/none）。
            "rerank_provider": reranker.get("rerank_provider"),
            "rerank_degraded": bool(reranker.get("rerank_degraded")),
            "reranker": reranker,
            # Phase 2B-2：双轨文档队列状态（纯派生元数据，不额外 ping Redis）。
            "queue_transport": describe_queue_transport(
                kafka_status=services.get("kafka"),
                redis_status=services.get("redis"),
            ),
            # 仅在有内容时出现，避免给老调用方增加噪音
            **({"knowledge_base": kb_details} if kb_details else {}),
        }

    @app.get("/livez")
    async def liveness_check():
        """K8s liveness：只证明进程/事件循环还活着，**恒 200**。

        不要在这里检查 DB/ES —— 依赖故障应摘流（readiness），而不是重启 Pod（#223）。
        """
        return {"status": "alive"}

    @app.get("/readyz")
    async def readiness_check():
        """K8s readiness / compose healthcheck：依赖不可用 → 503。

        检查 DB `SELECT 1`、Redis `PING`、ES 集群健康与知识库索引对账。
        DB、Redis、ES 的不可用（unhealthy / disabled / degraded）都会摘流；
        知识库的 degraded（≥95% 覆盖率的部分缺失）只告警。
        """
        services, kb_details = await _run_readiness_checks()
        ready = _is_ready(services)
        reranker = _reranker_status_payload()
        payload = {
            "ready": ready,
            "status": "ready" if ready else "not_ready",
            "services": services,
            # 批次六十九：重排部署真相（可选增强；degraded 不摘流）。
            "rerank_provider": reranker.get("rerank_provider"),
            "rerank_degraded": bool(reranker.get("rerank_degraded")),
            "reranker": reranker,
            **({"knowledge_base": kb_details} if kb_details else {}),
        }
        return JSONResponse(status_code=200 if ready else 503, content=payload)

    # 系统信息端点
    @app.get("/info")
    async def system_info():
        """系统信息。

        `description` / `features` 是服务对外声明"我是什么"，必须与 `APP_NAME`、
        README、首屏 `tagline`、`docs/product-definition.md` 同一口径。
        原先这里写的是「基于DeepSeek的AI知识库系统」—— 与同一响应里的 `name`
        （「文档问答与合同核验平台」）自相矛盾，且用的是已经下线的旧定位。
        """
        return {
            "name": settings.APP_NAME,
            "version": settings.APP_VERSION,
            "description": "文档问答与合同核验平台：混合检索 + PER Agent + 合同核验，回答带出处、核验带证据",
            "features": [
                "文档上传与管理",
                "多格式文档解析",
                "向量嵌入与存储",
                "混合搜索（关键词+向量）",
                "知识问答",
                "多轮对话",
                "合同核验（版本身份 + 证据快照 + 差异对齐）",
                "PER Agent（规划-执行-反思，工具调用）",
                "TextToSQL",
                "WebSocket实时通信",
            ],
        }

    @app.get("/metrics", response_class=PlainTextResponse)
    async def prometheus_metrics(request: Request):
        """Prometheus 指标导出 — HTTP + WebSocket + RAG 管线指标"""
        # 安全加固：配置了 METRICS_TOKEN 时要求 Bearer 认证，防止内部运行数据泄露
        if settings.METRICS_TOKEN:
            auth_header = request.headers.get("authorization", "")
            expected = f"Bearer {settings.METRICS_TOKEN}"
            if auth_header != expected:
                raise HTTPException(status_code=401, detail="unauthorized")
        http_metrics = await metrics_collector.get_prometheus_text()
        ws_stats = notification_ws_manager.get_stats()

        ws_lines = [
            "# HELP app_ws_active_connections Current active websocket connections",
            "# TYPE app_ws_active_connections gauge",
            f"app_ws_active_connections {ws_stats['active_connections']}",
            "# HELP app_ws_active_users Current active websocket users",
            "# TYPE app_ws_active_users gauge",
            f"app_ws_active_users {ws_stats['active_users']}",
            "# HELP app_ws_connect_total Total websocket connects",
            "# TYPE app_ws_connect_total counter",
            f"app_ws_connect_total {ws_stats['connect_total']}",
            "# HELP app_ws_disconnect_total Total websocket disconnects",
            "# TYPE app_ws_disconnect_total counter",
            f"app_ws_disconnect_total {ws_stats['disconnect_total']}",
            "# HELP app_ws_push_total Total websocket push operations",
            "# TYPE app_ws_push_total counter",
            f"app_ws_push_total {ws_stats['push_total']}",
            "# HELP app_ws_deliver_total Total websocket successful deliveries",
            "# TYPE app_ws_deliver_total counter",
            f"app_ws_deliver_total {ws_stats['deliver_total']}",
            "# HELP app_ws_send_fail_total Total websocket send failures",
            "# TYPE app_ws_send_fail_total counter",
            f"app_ws_send_fail_total {ws_stats['send_fail_total']}",
        ]

        # RAG pipeline metrics (prometheus_client registry)
        from app.core.prometheus import get_prometheus_metrics

        rag_metrics = get_prometheus_metrics().decode("utf-8")

        return http_metrics + "\n" + "\n".join(ws_lines) + "\n" + rag_metrics

    # OpenTelemetry 链路追踪（通过 ENABLE_TRACING 环境变量启用）
    setup_opentelemetry(app)

    # 注册API路由
    app.include_router(build_router(bundles), prefix="/api/v1")
    # 批次二十五：SCIM 2.0 挂载在应用根（RFC 7644 惯例），门控在路由依赖里。
    app.include_router(scim_router, prefix="/scim/v2")

    # 静态文件服务
    static_dir = "static"
    if not os.path.exists(static_dir):
        os.makedirs(static_dir)

    try:
        app.mount("/static", StaticFiles(directory=static_dir), name="static")
    except Exception as e:
        logger.warning(f"静态文件挂载失败: {e}")

    @app.get("/files/{file_path:path}")
    async def get_minio_file(
        file_path: str,
        current_user: User | None = Depends(optional_current_user),
    ):
        """
        资源代理：允许浏览器通过后端访问 MinIO 文件
        例如：http://localhost:8000/files/avatars/1.png
        """
        # 路径穿越防护
        import os
        from urllib.parse import unquote

        file_path = unquote(file_path)
        if file_path.startswith("/"):
            raise HTTPException(status_code=400, detail="无效的文件路径")
        normalized = os.path.normpath(file_path).replace("\\", "/")
        if normalized.startswith("..") or ".." in file_path:
            raise HTTPException(status_code=400, detail="无效的文件路径")

        # 头像和演示文件保持公开；其他对象需要登录后才能通过代理访问。
        if not normalized.startswith(("avatars/", "demo/")) and current_user is None:
            raise HTTPException(status_code=401, detail="需要登录")

        # 安全加固：按对象名前缀校验组织归属，防止跨租户读取其他组织的文件。
        # 对象命名规范：documents/{org_id}/{uuid}.ext（file_service 路径）或 {org_id}/{md5}.ext（documents 路径）
        # W0-1：跨组织文件旁路只留给显式平台管理员（is_superuser）；组织管理员与
        # users.role='admin' 一律按本组织前缀校验。
        if current_user is not None and not is_platform_admin(current_user):
            org_prefix: str | None = None
            if normalized.startswith("documents/"):
                parts = normalized.split("/")
                if len(parts) >= 2:
                    org_prefix = parts[1]
            else:
                first_seg = normalized.split("/", 1)[0]
                if first_seg.isdigit():
                    org_prefix = first_seg
            if org_prefix is not None:
                # 安全加固（issue #268）：此前 `... or 1` 把无组织用户算作 1 号组织的
                # 阅读者——`documents/1/…` 与 `1/…` 前缀的对象对他直接放行（跨租户读取）。
                # 现在无组织（且非超管）显式 403，绝不按 1 号组织授权。
                user_org = get_user_org_id(current_user)
                if user_org is None or not org_prefix.isdigit() or int(org_prefix) != int(user_org):
                    raise HTTPException(status_code=403, detail="无权访问该文件")

        try:
            response = minio_client.get_object(normalized)
        except S3Error as exc:
            # issue #301：此前非 NoSuchKey 的故障（MinIO 宕机/凭证错/NoSuchBucket 等）
            # 也一律伪装 404「文件不存在」，监控面永远只有 4xx。现在只有「对象确实
            # 不存在」才是 404，其余存储故障如实 503 + 日志。
            if exc.code in ("NoSuchKey", "NoSuchObject"):
                raise HTTPException(status_code=404, detail="文件不存在") from exc
            logger.error(
                "MinIO 读取对象失败（存储故障，非对象缺失）: object=%s code=%s message=%s",
                normalized,
                exc.code,
                exc.message,
            )
            raise HTTPException(status_code=503, detail="文件存储暂不可用，请稍后重试") from exc
        except Exception as exc:
            logger.error(
                "MinIO 读取对象异常（存储故障）: object=%s %s: %s",
                normalized,
                type(exc).__name__,
                exc,
            )
            raise HTTPException(status_code=503, detail="文件存储暂不可用，请稍后重试") from exc

        media_type = "application/octet-stream"
        if normalized.endswith(".png"):
            media_type = "image/png"
        elif normalized.endswith((".jpg", ".jpeg")):
            media_type = "image/jpeg"
        elif normalized.endswith(".gif"):
            media_type = "image/gif"
        elif normalized.endswith(".webp"):
            media_type = "image/webp"
        # 安全加固：非图片对象一律作为附件下载，且禁用 MIME 嗅探，防存储型 XSS
        headers = {"X-Content-Type-Options": "nosniff"}
        if media_type == "application/octet-stream":
            headers["Content-Disposition"] = "attachment"
        return StreamingResponse(response, media_type=media_type, headers=headers)

    return app
