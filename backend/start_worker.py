#!/usr/bin/env python
"""Worker启动脚本 - 用于Docker容器内启动Kafka消费者"""

import asyncio
import sys

sys.path.insert(0, "/app")

from app.worker.consumer import consume, supervise


def main() -> int:
    """Supervised worker entry.

    批次八十 HIGH：此前直接 ``asyncio.run(consume())``，单个损坏 PDF 的
    ``RedeliveryHalt`` 会直接退出进程；demo-up 不监督 worker，后续文档永久
    PENDING。``supervise`` 在进程内按文档重试预算重投（耗尽后死信提交），
    连续 halt 超上限才退出。
    """
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    return supervise(lambda: asyncio.run(consume()))


if __name__ == "__main__":
    sys.exit(main())
