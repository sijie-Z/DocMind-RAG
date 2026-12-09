"""SSE 单一编码器与 Redis ring buffer（issue #480 §5.2）。

- :func:`format_sse`：``event:`` / ``id:`` / ``data:`` 段的唯一编码入口；
- :class:`SSEStream`：按 ``stream_id`` 维护 ``INCR sse:seq:{id}`` 与
  ``LPUSH sse:buf:{id}`` ring buffer（``LTRIM 0 SSE_BUFFER_MAXLEN-1``，
  TTL ``SSE_BUFFER_TTL_SECONDS``），并提供 ``Last-Event-ID`` 回放；
- :func:`keepalive_stream`：断连保留包装器——客户端断开时不让生成器立即
  终止（pipeline 继续跑并继续写 ring buffer），最长保留
  ``SSE_ORPHAN_TTL_SECONDS`` 秒后取消；开关关闭时保持旧行为（立即取消）。

降级语义：Redis 不可用时事件照常输出但不带 ``id``（无法续传），只记 warning，
绝不因可观测性组件故障打断主流程。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator

from app.core.config import settings
from app.core.redis import redis_client

logger = logging.getLogger(__name__)

SEQ_KEY = "sse:seq:{stream_id}"
BUF_KEY = "sse:buf:{stream_id}"

# 批次四十九（性能 P0）：每个 token 的 5 次串行 Redis 往返合并为一次 Lua EVAL。
# 脚本原子完成「分配序号 → 写入带 id 的 ring buffer 记录 → 裁剪 → 刷新 TTL」，
# 事件顺序由 Redis 单线程执行顺序保证，Last-Event-ID 回放格式不变。
# ARGV: 1=stream_id 2=event 3=data JSON 4=buffer maxlen 5=TTL seconds。
_EMIT_SCRIPT = """
local seq = redis.call('INCR', KEYS[1])
local id = ARGV[1] .. ':' .. seq
local record = '{"id":' .. cjson.encode(id) ..
  ',"event":' .. cjson.encode(ARGV[2]) ..
  ',"data":' .. ARGV[3] .. '}'
redis.call('LPUSH', KEYS[2], record)
redis.call('LTRIM', KEYS[2], 0, tonumber(ARGV[4]))
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[5]))
redis.call('EXPIRE', KEYS[2], tonumber(ARGV[5]))
return seq
"""


def format_sse(event: str, data: dict, event_id: str | None = None) -> str:
    """编码一个 SSE 帧：``event:`` / ``id:``（可选）/ ``data:``（多行逐行前缀）。

    字段顺序按 issue §5.2 契约（event → id → data）；前端解析器按行状态机消费，
    依赖 event 行先于 data 行。
    """
    lines: list[str] = [f"event: {event}"]
    if event_id is not None:
        lines.append(f"id: {event_id}")
    payload = json.dumps(data, ensure_ascii=False)
    lines.extend(f"data: {line}" for line in payload.splitlines() or [""])
    return "\n".join(lines) + "\n\n"


def _parse_event_id(event_id: str) -> tuple[str, int] | None:
    """``{stream_id}:{seq}`` → (stream_id, seq)；非法格式返回 None。"""
    stream_id, sep, seq_text = event_id.rpartition(":")
    if not sep or not stream_id:
        return None
    try:
        seq = int(seq_text)
    except ValueError:
        return None
    if seq < 0:
        return None
    return stream_id, seq


class SSEStream:
    """单个逻辑流的 SSE 发射器（事件 id = ``{stream_id}:{seq}``）。

    ``stream_id`` 允许首次事件前绑定（聊天入口无 session 时用首个事件的
    ``task_id``，见 issue §5.2 的解析规则）。
    """

    def __init__(self, stream_id: str | None = None, *, scope: str | None = None) -> None:
        self.stream_id = stream_id
        # 调用者隔离命名空间（如 ``u{user_id}``）：Redis 键加前缀，事件 id 仍是
        # ``{stream_id}:{seq}``（issue 契约不变）。没有它，知道会话 UUID 的他人
        # 可以向同一 buffer 键注入事件/回放（跨租户完整性破坏）。
        self.scope = scope

    def bind(self, stream_id: str | None) -> None:
        """首次未绑定且传入非空值时绑定；已绑定不覆盖（同一流只认一个键）。"""
        if self.stream_id is None and stream_id:
            self.stream_id = stream_id

    async def emit(self, event: str, data: dict) -> str:
        """分配序号、写入 ring buffer，返回完整 SSE 帧。"""
        if self.stream_id is None:
            # 尚未绑定流键（极端兜底）：无 id 输出，避免把事件写到共享键。
            return format_sse(event, data)

        stream_id = self.stream_id
        seq_key = SEQ_KEY.format(stream_id=self._key_id(stream_id))
        buf_key = BUF_KEY.format(stream_id=self._key_id(stream_id))
        event_id: str | None = None
        try:
            # 单次往返：序号分配、LPUSH、LTRIM、两条 EXPIRE 在 Lua 内原子执行。
            seq = int(
                await redis_client.eval(
                    _EMIT_SCRIPT,
                    2,
                    seq_key,
                    buf_key,
                    stream_id,
                    event,
                    json.dumps(data, ensure_ascii=False),
                    max(int(settings.SSE_BUFFER_MAXLEN) - 1, 0),
                    int(settings.SSE_BUFFER_TTL_SECONDS),
                )
            )
            event_id = f"{stream_id}:{seq}"
        except Exception as exc:  # noqa: BLE001 - 可观测性降级，绝不打断主流程
            logger.warning("SSE ring buffer unavailable, event has no id: %s", exc)
            event_id = None
        return format_sse(event, data, event_id)

    def _key_id(self, stream_id: str) -> str:
        return f"{self.scope}:{stream_id}" if self.scope else stream_id

    async def replay(self, last_event_id: str) -> tuple[list[str], bool]:
        """回放 ``seq > last`` 的缓冲事件。

        Returns:
            (frames, gone)：gone=True 表示缓冲区不连续/流键不匹配/序号已淘汰，
            调用方应发送 ``SSE_RESUME_GONE`` 后关闭（HTTP 层仍为 200）。
        """
        parsed = _parse_event_id(last_event_id)
        if parsed is None:
            return [], True
        resume_stream_id, last_seq = parsed
        if self.stream_id is None:
            # 未绑定流键（无法证明该流属于当前调用者）⇒ 拒绝任意流回放。
            return [], True
        if resume_stream_id != self.stream_id:
            return [], True

        stream_id = resume_stream_id
        seq_key = SEQ_KEY.format(stream_id=self._key_id(stream_id))
        buf_key = BUF_KEY.format(stream_id=self._key_id(stream_id))
        try:
            # 回放读取同样合并为一次 pipeline（LRANGE + GET），减少重连路径往返。
            pipe = redis_client.pipeline(transaction=False)
            pipe.lrange(buf_key, 0, -1)
            pipe.get(seq_key)
            raw_entries, raw_seq = await pipe.execute()
            current_seq = int(raw_seq or 0)
        except Exception as exc:  # noqa: BLE001
            logger.warning("SSE resume unavailable (redis): %s", exc)
            return [], False

        if current_seq < last_seq:
            # 重连点超出已知序号：伪造/未来 id，按不可续传处理。
            return [], True

        records: list[tuple[int, dict]] = []
        for raw in raw_entries or []:
            try:
                record = json.loads(raw)
                seq = int(str(record["id"]).rpartition(":")[2])
            except (ValueError, KeyError, TypeError):
                continue
            if seq > last_seq:
                records.append((seq, record))
        records.sort(key=lambda item: item[0])

        if not records:
            # 没有待回放条目：序号已前进但缓冲为空 ⇒ 已被淘汰（GONE）；
            # 否则说明重连点就是最新点，无事可回放。
            return ([], True) if current_seq > last_seq else ([], False)

        first_seq = records[0][0]
        if first_seq > last_seq + 1:
            return [], True
        frames = [
            format_sse(
                str(record.get("event", "message")), record.get("data") or {}, str(record["id"])
            )
            for _, record in records
        ]
        return frames, False


async def keepalive_stream(
    source: AsyncIterator[str],
    *,
    ttl_seconds: int | None,
) -> AsyncIterator[str]:
    """断连保留包装器。

    正常消费时逐帧转发；客户端断开（生成器被 close）时：
    - ``ttl_seconds is None``（开关关闭）→ 立即取消 producer（旧行为）；
    - 否则 producer 继续消费 ``source``（事件仍写入 Redis ring buffer），
      最长 ``ttl_seconds`` 秒后取消。

    producer 的本地队列只服务当前连接；断开后队列积压被丢弃（帧已在
    Redis），不会无限增长。
    """
    queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=256)

    async def _pump() -> None:
        try:
            async for frame in source:
                try:
                    queue.put_nowait(frame)
                except asyncio.QueueFull:
                    # 慢消费者/已断连：本地丢弃，ring buffer 已保存。
                    pass
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - producer 异常不应成为未取回任务异常
            logger.warning("SSE producer failed", exc_info=True)
        finally:
            try:
                await queue.put(None)
            except asyncio.CancelledError:
                raise

    task = asyncio.create_task(_pump())

    try:
        while True:
            frame = await queue.get()
            if frame is None:
                break
            yield frame
    finally:
        if not task.done():
            if ttl_seconds is not None:
                # 用 loop.call_later 而不是后台协程：定时器不产生
                # "Task was destroyed but it is pending" 噪音，且在事件循环
                # 关闭时自动失效。
                loop = asyncio.get_running_loop()

                def _cancel_task() -> None:
                    if not task.done():
                        logger.info(
                            "SSE orphan stream TTL reached, cancelling pipeline (ttl=%ss)",
                            ttl_seconds,
                        )
                        task.cancel()

                handle = loop.call_later(float(ttl_seconds), _cancel_task)
                task.add_done_callback(lambda _t: handle.cancel())
            else:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
