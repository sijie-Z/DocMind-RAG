"""批次四十九：SSE Lua 脚本的真实 Redis 集成验证（LRANGE/LTRIM/TTL）。

CI 的 integration job 带 Redis；本地设置 RUN_INTEGRATION=1 并确保 Redis 可达。
本用例写入的键使用短 TTL（30s）并随测试自然过期，不删除任何持久数据。

变异守卫：
- 删掉 Lua 里的 LTRIM → buffer 长度变为 5（期望 3）→ RED；
- 删掉任一 EXPIRE → 对应键 ttl = -1 → RED；
- 回放读取在裁剪后从 seq 2 开始 → 判定 GONE（不能被裁掉的事件伪装成可续传）。
"""

import json
import os
import socket
import uuid

import pytest

from app.core.config import settings

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_INTEGRATION") != "1",
    reason="需要真实 Redis（设置 RUN_INTEGRATION=1，并确保 Redis 可达）",
)


def _redis_reachable() -> bool:
    try:
        with socket.create_connection((settings.REDIS_HOST, int(settings.REDIS_PORT)), timeout=2):
            return True
    except OSError:
        return False


if not _redis_reachable():
    pytestmark = [
        pytestmark,
        pytest.mark.skip(reason="Redis 不可达（本地未起 Redis 时整体跳过）"),
    ]


@pytest.mark.asyncio
async def test_lua_emit_trims_buffer_and_sets_ttl_on_real_redis(monkeypatch):
    import redis.asyncio as redis

    import app.core.sse as sse_module
    from app.core.sse import SSEStream

    client = redis.Redis(
        host=settings.REDIS_HOST,
        port=int(settings.REDIS_PORT),
        db=int(settings.REDIS_DB),
        password=settings.REDIS_PASSWORD,
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=5,
    )
    assert await client.ping()
    monkeypatch.setattr(sse_module, "redis_client", client)
    monkeypatch.setattr(settings, "SSE_BUFFER_MAXLEN", 3)
    monkeypatch.setattr(settings, "SSE_BUFFER_TTL_SECONDS", 30)

    stream_id = f"b49-sse-it-{uuid.uuid4().hex[:12]}"
    stream = SSEStream(stream_id)
    try:
        for index in range(5):
            await stream.emit("chunk", {"content": str(index)})

        buf_key = f"sse:buf:{stream_id}"
        seq_key = f"sse:seq:{stream_id}"
        entries = await client.lrange(buf_key, 0, -1)
        assert len(entries) == 3, f"LTRIM 必须把 ring buffer 限制在 3 条，实际 {len(entries)}"
        ids = [json.loads(entry)["id"] for entry in entries]
        assert ids == [f"{stream_id}:5", f"{stream_id}:4", f"{stream_id}:3"]

        seq_ttl = await client.ttl(seq_key)
        buf_ttl = await client.ttl(buf_key)
        assert 0 < seq_ttl <= 30, f"seq 键必须带 TTL，实际 {seq_ttl}"
        assert 0 < buf_ttl <= 30, f"buffer 键必须带 TTL，实际 {buf_ttl}"

        frames, gone = await stream.replay(f"{stream_id}:1")
        assert frames == [] and gone is True, "已裁剪的序号必须判定为 GONE，不得伪装可续传"
    finally:
        await client.aclose()
