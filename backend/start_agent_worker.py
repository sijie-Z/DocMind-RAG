#!/usr/bin/env python
"""Agent Runtime worker entrypoint（批次四十八：durable Agent Runtime）。

独立于文档处理 worker（``start_worker.py``，Kafka）——两者消费不同的队列、
有不同的伸缩口径，刻意分开进程启动：

    python start_agent_worker.py

需要 ``AGENT_RUNTIME_MODE=queue`` 的 API 入队配合；worker 只消费
``agent:runs``（Redis Streams consumer group），不读取任何 HTTP 端口。
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.worker.agent_worker import main  # noqa: E402

if __name__ == "__main__":
    if sys.platform == "win32":
        # Windows 上 asyncio 的 loop policy 问题（与 start_worker.py 一致）
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    raise SystemExit(main())
