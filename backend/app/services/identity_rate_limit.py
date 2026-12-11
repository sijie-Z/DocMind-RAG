"""身份相关固定窗口限流（批次六十八）。

复用 SSO/IM 的既有做法：Redis INCR + EXPIRE；Redis 不可用时降级到进程内
计数（登录/找回密码可用性优先，仍保留基本防护）。键按窗口取整，窗口结束
自动换键，无需清理。
"""

from __future__ import annotations

import logging
import time

from app.core.redis import redis_client
from app.exceptions import RateLimitError

logger = logging.getLogger(__name__)

_BUCKETS: dict[str, tuple[int, int]] = {}
_MAX_BUCKET_KEYS = 20_000


def _memory_consume(key: str) -> int:
    current = _BUCKETS.get(key)
    count = 1 if current is None else current[1] + 1
    _BUCKETS[key] = (int(time.time()), count)
    if len(_BUCKETS) > _MAX_BUCKET_KEYS:
        # 粗暴收敛：只保留当前窗口附近的键，避免进程内存无界增长。
        cutoff = int(time.time()) - 3600
        for bucket_key, (started_at, _count) in list(_BUCKETS.items()):
            if started_at < cutoff:
                _BUCKETS.pop(bucket_key, None)
        while len(_BUCKETS) > _MAX_BUCKET_KEYS:
            _BUCKETS.pop(next(iter(_BUCKETS)))
    return count


async def enforce(
    scope: str,
    identifier: str,
    *,
    limit: int,
    window_seconds: int,
) -> None:
    """固定窗口限流；超限抛 ``RateLimitError``（429）。"""
    if limit <= 0 or window_seconds <= 0:
        return
    now = int(time.time())
    window = now // int(window_seconds)
    key = f"identity:rl:{scope}:{identifier}:{window}"
    count: int
    try:
        if redis_client is None:
            raise RuntimeError("redis unavailable")
        count = int(await redis_client.incr(key))
        if count == 1:
            await redis_client.expire(key, int(window_seconds) + 5)
    except Exception:  # noqa: BLE001 - 降级到进程内计数
        count = _memory_consume(key)
    if count > int(limit):
        retry_after = int(window_seconds) - (now % int(window_seconds))
        raise RateLimitError(detail={"limit": int(limit), "retry_after": retry_after})


def reset_caches() -> None:
    """测试辅助：清空进程内计数桶。"""
    _BUCKETS.clear()
