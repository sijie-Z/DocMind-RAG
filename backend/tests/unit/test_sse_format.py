"""SSE 编码器 / ring buffer / 续传判定的单元测试（issue #480 §5.2）。"""

import asyncio
import json

import pytest

import app.core.sse as sse_module
from app.core.sse import _EMIT_SCRIPT, SSEStream, format_sse, keepalive_stream


class _FakePipeline:
    def __init__(self, redis: "FakeRedis") -> None:
        self._redis = redis
        self._calls: list[tuple[str, tuple]] = []

    def lrange(self, *args):
        self._calls.append(("lrange", args))
        return self

    def get(self, *args):
        self._calls.append(("get", args))
        return self

    async def execute(self):
        return [await getattr(self._redis, name)(*args) for name, args in self._calls]


class FakeRedis:
    """SSE 所需最小 Redis 面（eval/pipeline/get/lrange + 旧单命令兜底）。"""

    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}
        self.expires: dict[str, int] = {}
        self.eval_calls = 0
        self.pipeline_calls = 0

    async def incr(self, key: str) -> int:
        self.kv[key] = str(int(self.kv.get(key, "0")) + 1)
        return int(self.kv[key])

    async def get(self, key: str):
        return self.kv.get(key)

    async def lpush(self, key: str, value: str) -> int:
        self.lists.setdefault(key, []).insert(0, value)
        return len(self.lists[key])

    async def ltrim(self, key: str, start: int, end: int) -> None:
        values = self.lists.get(key, [])
        self.lists[key] = values[start:] if end == -1 else values[start : end + 1]

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        values = self.lists.get(key, [])
        return values[start:] if end == -1 else values[start : end + 1]

    async def expire(self, key: str, ttl: int) -> None:
        self.expires[key] = ttl

    def pipeline(self, transaction: bool = False):
        self.pipeline_calls += 1
        return _FakePipeline(self)

    async def eval(self, script: str, numkeys: int, *args):
        """模拟 `_EMIT_SCRIPT` 的原子语义（单测不加载真实 Lua 运行时）。"""
        assert numkeys == 2
        seq_key, buf_key, stream_id, event, data_json, maxlen, ttl = args
        self.eval_calls += 1
        seq = await self.incr(seq_key)
        record = json.dumps(
            {"id": f"{stream_id}:{seq}", "event": event, "data": json.loads(data_json)},
            ensure_ascii=False,
        )
        await self.lpush(buf_key, record)
        await self.ltrim(buf_key, 0, int(maxlen))
        await self.expire(seq_key, int(ttl))
        await self.expire(buf_key, int(ttl))
        return seq


@pytest.fixture
def fake_redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(sse_module, "redis_client", fake)
    return fake


def test_format_sse_without_id():
    frame = format_sse("chunk", {"content": "hi"})
    assert frame == 'event: chunk\ndata: {"content": "hi"}\n\n'


def test_format_sse_with_id_and_multiline_data():
    frame = format_sse("error", {"content": "a\nb"}, event_id="s:3")
    lines = frame.split("\n")
    assert lines[0] == "event: error"
    assert lines[1] == "id: s:3"
    assert lines[2].startswith("data: ")
    assert frame.count("data: ") == 1, "json.dumps 会把换行转义成 \\n，保持单行 data"
    payload = json.loads(lines[2][len("data: ") :])
    assert payload == {"content": "a\nb"}
    assert frame.endswith("\n\n")


@pytest.mark.asyncio
async def test_emit_assigns_increasing_ids_and_trims(fake_redis, monkeypatch):
    monkeypatch.setattr(sse_module.settings, "SSE_BUFFER_MAXLEN", 3, raising=False)
    stream = SSEStream("sess-1")
    ids = []
    for i in range(5):
        await stream.emit("chunk", {"content": str(i)})
        ids.append(stream.stream_id)
    assert fake_redis.kv["sse:seq:sess-1"] == "5"
    buffered = fake_redis.lists["sse:buf:sess-1"]
    assert len(buffered) == 3, "LTRIM 必须限制缓冲区长度"
    # 最新在前：seq 5,4,3。
    for entry, seq in zip(buffered, (5, 4, 3), strict=True):
        assert f'"id": "sess-1:{seq}"' in entry
    assert fake_redis.expires["sse:seq:sess-1"] > 0
    assert fake_redis.expires["sse:buf:sess-1"] > 0


@pytest.mark.asyncio
async def test_replay_returns_only_newer_in_order(fake_redis):
    stream = SSEStream("sess-1")
    for i in range(5):
        await stream.emit("chunk", {"content": str(i)})

    frames, gone = await stream.replay("sess-1:2")
    assert gone is False
    assert len(frames) == 3
    assert [f.split("\n")[1] for f in frames] == [
        "id: sess-1:3",
        "id: sess-1:4",
        "id: sess-1:5",
    ]


@pytest.mark.asyncio
async def test_replay_gone_when_buffer_evicted(fake_redis):
    stream = SSEStream("sess-1")
    for i in range(5):
        await stream.emit("chunk", {"content": str(i)})
    # 模拟淘汰：只剩 4,5（第一条 seq > last+1）。
    fake_redis.lists["sse:buf:sess-1"] = fake_redis.lists["sse:buf:sess-1"][:2]

    frames, gone = await stream.replay("sess-1:2")
    assert frames == []
    assert gone is True


@pytest.mark.asyncio
async def test_replay_gone_on_stream_mismatch_and_empty_advance(fake_redis):
    stream = SSEStream("sess-1")
    await stream.emit("chunk", {"content": "0"})

    frames, gone = await stream.replay("other:1")
    assert (frames, gone) == ([], True)

    # 缓冲为空但 seq 已前进到重连点之后 ⇒ 已淘汰（GONE）。
    fake_redis.lists["sse:buf:sess-1"] = []
    fake_redis.kv["sse:seq:sess-1"] = "5"
    frames, gone = await stream.replay("sess-1:2")
    assert (frames, gone) == ([], True)

    # 缓冲为空且 seq 未超过重连点 ⇒ 只是没有新事件，不是 GONE。
    fake_redis.kv["sse:seq:sess-1"] = "1"
    frames, gone = await stream.replay("sess-1:1")
    assert (frames, gone) == ([], False)


@pytest.mark.asyncio
async def test_scoped_stream_writes_namespaced_keys_but_event_id_unchanged(fake_redis):
    stream = SSEStream("s", scope="u7")
    await stream.emit("chunk", {"content": "x"})
    assert "sse:seq:u7:s" in fake_redis.kv
    assert "sse:buf:u7:s" in fake_redis.lists
    assert "sse:buf:s" not in fake_redis.lists
    entry = fake_redis.lists["sse:buf:u7:s"][0]
    assert '"id": "s:1"' in entry, "事件 id 仍必须是 {stream_id}:{seq}"


@pytest.mark.asyncio
async def test_replay_rejected_for_unbound_stream_and_future_seq(fake_redis):
    # 未绑定流键：拒绝任意流回放（B2）。
    assert await SSEStream().replay("s:1") == ([], True)

    # 未来 seq（last > current）：不可续传。
    stream = SSEStream("s", scope="u7")
    await stream.emit("chunk", {"content": "0"})
    assert await stream.replay("s:5") == ([], True)


@pytest.mark.asyncio
async def test_emit_uses_one_redis_round_trip_and_replay_stays_ordered(fake_redis):
    """批次四十九：每 token 一次 EVAL（而非 5 次串行命令），回放顺序/id 不变。"""
    stream = SSEStream("sess-1")
    for i in range(5):
        await stream.emit("chunk", {"content": str(i)})

    assert fake_redis.eval_calls == 5, "每个事件只允许一次 Redis EVAL 往返"
    frames, gone = await stream.replay("sess-1:2")
    assert gone is False
    assert [f.split("\n")[1] for f in frames] == [
        "id: sess-1:3",
        "id: sess-1:4",
        "id: sess-1:5",
    ]
    assert fake_redis.pipeline_calls >= 1, "回放读取必须走 pipeline（LRANGE+GET 合并）"


@pytest.mark.asyncio
async def test_emit_degrades_to_no_id_when_redis_eval_fails(fake_redis, monkeypatch):
    """Redis/EVAL 故障时事件照常输出（仅无 id），不得打断流。"""

    async def _boom(*args, **kwargs):
        raise RuntimeError("redis down")

    monkeypatch.setattr(fake_redis, "eval", _boom)
    stream = SSEStream("sess-1")
    frame = await stream.emit("chunk", {"content": "x"})
    assert "id: " not in frame
    assert frame == 'event: chunk\ndata: {"content": "x"}\n\n'


def test_emit_script_is_atomic_and_keeps_trim_and_both_ttls():
    """M09a/M09b 变异守卫：Lua 脚本必须原子包含 LPUSH/LTRIM/两条 EXPIRE。

    FakeRedis.eval 是脚本语义的内存替身，不执行真实 Lua；因此这里直接钉住
    脚本形状与命令数。删掉 LTRIM 或任一 EXPIRE → 本用例 RED。
    """
    assert _EMIT_SCRIPT.count("redis.call('INCR'") == 1
    assert "redis.call('LPUSH', KEYS[2], record)" in _EMIT_SCRIPT
    assert "redis.call('LTRIM', KEYS[2], 0, tonumber(ARGV[4]))" in _EMIT_SCRIPT
    assert _EMIT_SCRIPT.count("redis.call('EXPIRE'") == 2, "seq/buf 两个键都必须刷新 TTL"
    assert "redis.call('EXPIRE', KEYS[1], tonumber(ARGV[5]))" in _EMIT_SCRIPT
    assert "redis.call('EXPIRE', KEYS[2], tonumber(ARGV[5]))" in _EMIT_SCRIPT
    assert _EMIT_SCRIPT.count("redis.call(") == 5, "INCR+LPUSH+LTRIM+2x EXPIRE 恰好五条"


@pytest.mark.asyncio
async def test_emit_passes_maxlen_and_ttl_to_atomic_script(fake_redis, monkeypatch):
    """参数顺序契约：ARGV[4]=LTRIM end（maxlen-1），ARGV[5]=TTL。"""
    monkeypatch.setattr(sse_module.settings, "SSE_BUFFER_MAXLEN", 3, raising=False)
    monkeypatch.setattr(sse_module.settings, "SSE_BUFFER_TTL_SECONDS", 42, raising=False)
    calls: list[tuple[str, int, tuple]] = []

    async def _eval(script, numkeys, *args):
        calls.append((script, numkeys, args))
        return 7

    monkeypatch.setattr(fake_redis, "eval", _eval)
    frame = await SSEStream("sess-1").emit("chunk", {"content": "x"})

    assert len(calls) == 1
    script, numkeys, args = calls[0]
    assert script == _EMIT_SCRIPT
    assert numkeys == 2
    assert args == (
        "sse:seq:sess-1",
        "sse:buf:sess-1",
        "sess-1",
        "chunk",
        '{"content": "x"}',
        2,
        42,
    )
    assert "id: sess-1:7" in frame


@pytest.mark.asyncio
async def test_keepalive_immediate_cancel_when_disabled():
    cancelled = asyncio.Event()

    async def source():
        try:
            while True:
                yield "x"
                await asyncio.sleep(0.01)
        finally:
            cancelled.set()

    agen = keepalive_stream(source(), ttl_seconds=None)
    assert await agen.__anext__() == "x"
    await agen.aclose()
    await asyncio.sleep(0.05)
    assert cancelled.is_set(), "开关关闭时必须立即取消 pipeline"


@pytest.mark.asyncio
async def test_keepalive_defers_cancel_until_ttl():
    cancelled = asyncio.Event()

    async def source():
        try:
            while True:
                yield "x"
                await asyncio.sleep(0.01)
        finally:
            cancelled.set()

    agen = keepalive_stream(source(), ttl_seconds=0.1)
    assert await agen.__anext__() == "x"
    await agen.aclose()
    await asyncio.sleep(0.05)
    assert not cancelled.is_set(), "TTL 未到前 pipeline 必须继续运行"
    await asyncio.sleep(0.3)
    assert cancelled.is_set(), "TTL 到期后必须取消 pipeline"
