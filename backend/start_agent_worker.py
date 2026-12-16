#!/usr/bin/env python
"""Agent Runtime worker entrypoint（批次四十八：durable Agent Runtime）。

独立于文档处理 worker（``start_worker.py``，Kafka）——两者消费不同的队列、
有不同的伸缩口径，刻意分开进程启动：

    python start_agent_worker.py

需要 ``AGENT_RUNTIME_MODE=queue`` 的 API 入队配合；worker 只消费
``agent:runs``（Redis Streams consumer group），不读取任何 HTTP 端口。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _run_agent_worker() -> int:
    from app.worker.agent_worker import main as agent_main

    return agent_main()


def main() -> int:
    """启动 Agent Runtime worker。

    不要设置 ``WindowsSelectorEventLoopPolicy``：Selector 循环不支持
    ``asyncio.create_subprocess_exec``，而 Agent 工具（code_execution /
    docker_sandbox）在 Windows 上走子进程；Windows 默认的 ProactorEventLoop
    支持子进程。
    """
    return _run_agent_worker()


if __name__ == "__main__":
    raise SystemExit(main())
