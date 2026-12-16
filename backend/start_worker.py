#!/usr/bin/env python
"""Worker启动脚本 - 用于Docker容器内启动Kafka消费者"""

import asyncio
import sys

sys.path.insert(0, "/app")

from app.worker.consumer import ProgressTracker, consume, supervise


def main() -> int:
    """Supervised worker entry.

    批次八十 HIGH：此前直接 ``asyncio.run(consume())``，单个损坏 PDF 的
    ``RedeliveryHalt`` 会直接退出进程；demo-up 不监督 worker，后续文档永久
    PENDING。``supervise`` 在进程内按文档重试预算重投（耗尽后死信提交），
    连续无进展 halt 超上限才退出。

    批次八十八 HIGH（Windows PDF 回归）：不要设置
    ``WindowsSelectorEventLoopPolicy`` —— Selector 循环不支持
    ``asyncio.create_subprocess_exec``，而 ``parse_pdf_isolated`` 对每个 PDF
    都走子进程隔离，会全部抛 ``NotImplementedError``。Windows 默认的
    ProactorEventLoop 支持子进程，保持默认策略即可。
    """
    progress = ProgressTracker()
    return supervise(
        lambda: asyncio.run(consume(progress=progress)),
        progress=progress,
    )


if __name__ == "__main__":
    sys.exit(main())
