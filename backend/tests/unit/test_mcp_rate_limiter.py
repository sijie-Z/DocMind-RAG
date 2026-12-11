"""FixedWindowRateLimiter：可注入时钟下的确定性行为。

变异判别：
- 改成全局单桶（不按 key 隔离）→ key-b 首次命中断言红；
- 去掉窗口重置 → 时钟前进 60s 后仍 429 断言红；
- 忽略 ``limit <= 0`` → 不限流断言红。

生产使用 ``time.monotonic``；测试通过注入时钟消除固定窗口恰好翻页的抖动。
"""

from app.mcp_server.auth import FixedWindowRateLimiter


class _Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_per_key_buckets_and_window_reset_are_deterministic():
    clock = _Clock()
    limiter = FixedWindowRateLimiter(window_seconds=60, clock=clock)

    assert limiter.hit("key-a", 2) == (True, 0)
    assert limiter.hit("key-a", 2) == (True, 0)
    allowed, retry_after = limiter.hit("key-a", 2)
    assert allowed is False
    assert 1 <= retry_after <= 60

    # 同一窗口内另一把 key 的桶独立存在（不是按 user/IP 共享）。
    assert limiter.hit("key-b", 2) == (True, 0)
    assert limiter.hit("key-b", 2) == (True, 0)
    assert limiter.hit("key-b", 2)[0] is False

    # 时钟前进一个完整窗口后重置。
    clock.now += 60
    assert limiter.hit("key-a", 2) == (True, 0)
    assert limiter.hit("key-a", 2) == (True, 0)
    assert limiter.hit("key-a", 2)[0] is False

    # limit <= 0 表示不限流，也不建立桶。
    assert limiter.hit("key-c", 0) == (True, 0)
    assert limiter.hit("key-c", -1) == (True, 0)
