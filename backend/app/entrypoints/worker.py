"""worker 入口：Kafka 消费循环，无 HTTP、不启动进程内调度器（issue #479 §0.3）。

调度器只在 web 入口启动：``ENABLE_SCHEDULER`` 默认 true，若 worker 也启动，
标准 compose 部署（backend + worker）会双实例重复执行定时任务。此偏离见
``docs/decisions/ADR-003-profiles-bundles-patch.md``。
"""

from __future__ import annotations

import argparse
import asyncio

from app.core.logging import setup_logging


def run(args: argparse.Namespace | None = None, profile: str = "worker") -> int:
    setup_logging()
    from app.worker.consumer import ProgressTracker, consume, supervise

    # docker-compose 的 worker 入口也走进程内 supervisor：单文档失败按重试预算
    # 重投/死信，不退出进程；每次 asyncio.run 结束前 consume 的 finally 会收口
    # 绑定旧事件循环的客户端。「连续无进展 halt」预算由同一个 ProgressTracker
    # 在观察到已提交进展后重置，与 start_worker.py / consumer.main() 同口径。
    #
    # 必须返回 supervise() 的退出码（0=正常结束 / 1=连续无进展放弃重投）：
    # ``app/__main__.py`` 将 None 映射为 exit 0；丢弃非零码会让 compose worker
    # 静默以 0 退出并停在 dead 状态（restart: unless-stopped 不再拉起）。
    progress = ProgressTracker()
    return supervise(
        lambda: asyncio.run(consume(progress=progress)),
        progress=progress,
    )
