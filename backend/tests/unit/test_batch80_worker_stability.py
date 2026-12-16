"""批次八十 HIGH：损坏 PDF 不得让 worker 退出、demo 队列停摆。

修复前 ``start_worker.py`` 直接 ``asyncio.run(consume())``：单个坏文档触发
``RedeliveryHalt`` 即进程退出；demo-up 不监督 worker，后续文档永久 PENDING。
现在入口走 ``supervise``：进程内按重试预算重投，耗尽后死信提交并继续。

变异点：
- 启动入口去掉 supervise → 入口用例 RED；
- supervise 不重试 RedeliveryHalt → 损坏 PDF 用例 RED。
"""

from __future__ import annotations

import start_worker
from app.worker.consumer import RedeliveryHalt, supervise


def test_start_worker_entry_is_supervised(monkeypatch):
    calls: list[object] = []

    def fake_supervise(runner, **kwargs):
        calls.append(runner)
        return 0

    monkeypatch.setattr(start_worker, "supervise", fake_supervise)
    monkeypatch.setattr(start_worker, "consume", lambda **kwargs: None)
    assert start_worker.main() == 0
    assert calls, "start_worker 必须通过 supervise 运行 consume"


def test_supervise_retries_corrupt_pdf_and_continues():
    outcomes = iter([RedeliveryHalt("corrupt pdf"), None])
    sleeps: list[float] = []

    def runner() -> None:
        item = next(outcomes)
        if item is not None:
            raise item

    code = supervise(runner, max_halts=5, backoff=0, sleep=sleeps.append)
    assert code == 0, "一次坏文档 halt 后必须重投并继续，而不是退出"
    assert sleeps == [0]
