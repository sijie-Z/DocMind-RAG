"""批次五十二：ES bulk 写入边界 / 逐项重试 / 终局失败。

契约：
- 按 action 数量与近似字节数切批（单条超限时单独成批，不丢数据）；
- 429/503 等瞬时逐项失败只重试**失败项**，成功项不重复写；
- mapping 冲突等不可重试错误立即抛 ``BulkIndexTerminalError``；
- 重试有界（``ES_BULK_MAX_RETRIES``），耗尽后抛错——调用方不得标记 INDEXED。

变异点：把逐项失败当整体成功 → 重试用例红；把终局错误也重试 → 终局用例红；
去掉字节边界 → 字节切批用例红。
"""

import pytest

from app.core.elasticsearch import (
    BulkIndexTerminalError,
    bulk_index_with_item_retry,
    split_bulk_actions,
)


def _action(i: int, pad: int = 0) -> dict:
    return {
        "_index": "unit",
        "_id": f"doc-{i}",
        "_source": {"content": "x" * pad, "i": i},
    }


def _ok_item(action: dict) -> dict:
    return {"index": {"_id": action["_id"], "status": 201}}


def _err_item(action: dict, status: int, error_type: str) -> dict:
    return {
        "index": {
            "_id": action["_id"],
            "status": status,
            "error": {"type": error_type, "reason": "unit-test"},
        }
    }


class _ScriptedES:
    """按脚本返回 bulk 响应；记录每次请求展开后的 action id 与原始 NDJSON 行。"""

    def __init__(self, scripts: list):
        self.scripts = list(scripts)
        self.requests: list[list[str]] = []
        self.raw_operations: list[list] = []
        self.kwargs: list[dict] = []

    async def bulk(self, operations=None, **kwargs):
        ops = list(operations or [])
        ids: list[str] = []
        for op in ops:
            if isinstance(op, dict) and len(op) == 1:
                name, meta = next(iter(op.items()))
                if name in {"index", "create", "update", "delete"} and isinstance(meta, dict):
                    ids.append(meta.get("_id"))
        self.requests.append(ids)
        self.raw_operations.append(ops)
        self.kwargs.append(dict(kwargs))
        if not self.scripts:
            raise AssertionError("unexpected extra bulk request")
        response = self.scripts.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def test_split_by_count_preserves_order():
    actions = [_action(i) for i in range(5)]
    batches = split_bulk_actions(actions, chunk_size=2, max_bytes=10_000_000)

    assert [[a["_id"] for a in batch] for batch in batches] == [
        ["doc-0", "doc-1"],
        ["doc-2", "doc-3"],
        ["doc-4"],
    ]


def test_split_by_bytes_and_single_oversized_action():
    small = _action(0, pad=10)
    medium = _action(1, pad=400)
    huge = _action(2, pad=5000)

    batches = split_bulk_actions([small, medium, huge], chunk_size=100, max_bytes=400)

    # small(80B) 与 medium(470B) 合批会超 400B → 分开；huge(5070B) 单独成批
    # （单条自身超限也不拆分/丢弃）。
    assert [[a["_id"] for a in batch] for batch in batches] == [
        ["doc-0"],
        ["doc-1"],
        ["doc-2"],
    ]


@pytest.mark.asyncio
async def test_retryable_item_failure_is_retried_alone():
    actions = [_action(i) for i in range(3)]
    client = _ScriptedES(
        [
            {
                "errors": True,
                "items": [
                    _ok_item(actions[0]),
                    _err_item(actions[1], 429, "es_rejected_execution_exception"),
                    _ok_item(actions[2]),
                ],
            },
            {"errors": False, "items": [_ok_item(actions[1])]},
        ]
    )
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    stats = await bulk_index_with_item_retry(
        client, actions, chunk_size=10, max_bytes=1_000_000, max_retries=2, sleep=fake_sleep
    )

    assert stats == {"indexed": 3, "batches": 1, "retried": 1}
    assert client.requests == [["doc-0", "doc-1", "doc-2"], ["doc-1"]], (
        "第二轮只能重试失败项，成功项不得重复写"
    )
    assert len(sleeps) == 1


@pytest.mark.asyncio
async def test_terminal_item_error_raises_immediately_without_retry():
    actions = [_action(0), _action(1)]
    client = _ScriptedES(
        [
            {
                "errors": True,
                "items": [
                    _ok_item(actions[0]),
                    _err_item(actions[1], 400, "mapper_parsing_exception"),
                ],
            }
        ]
    )

    async def fail_sleep(_seconds):  # pragma: no cover - 不应被调用
        raise AssertionError("terminal error must not sleep/retry")

    with pytest.raises(BulkIndexTerminalError, match="不可重试"):
        await bulk_index_with_item_retry(
            client, actions, chunk_size=10, max_bytes=1_000_000, max_retries=3, sleep=fail_sleep
        )

    assert client.requests == [["doc-0", "doc-1"]]


@pytest.mark.asyncio
async def test_retry_budget_is_bounded_then_raises():
    actions = [_action(0)]
    failing = {
        "errors": True,
        "items": [_err_item(actions[0], 503, "unavailable_shards_exception")],
    }
    client = _ScriptedES([failing, failing, failing])
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    with pytest.raises(BulkIndexTerminalError, match="重试"):
        await bulk_index_with_item_retry(
            client, actions, chunk_size=10, max_bytes=1_000_000, max_retries=2, sleep=fake_sleep
        )

    assert len(client.requests) == 3  # 首次 + 2 轮重试
    assert len(sleeps) == 2


@pytest.mark.asyncio
async def test_batches_are_bounded_by_chunk_size_in_one_call():
    actions = [_action(i) for i in range(450)]
    responses = [
        {"errors": False, "items": [_ok_item(a) for a in actions[0:200]]},
        {"errors": False, "items": [_ok_item(a) for a in actions[200:400]]},
        {"errors": False, "items": [_ok_item(a) for a in actions[400:450]]},
    ]
    client = _ScriptedES(responses)

    stats = await bulk_index_with_item_retry(
        client, actions, chunk_size=200, max_bytes=100_000_000, max_retries=1
    )

    assert stats["indexed"] == 450
    assert stats["batches"] == 3
    assert [len(request) for request in client.requests] == [200, 200, 50]
    assert all(kwargs.get("refresh") is False for kwargs in client.kwargs), (
        "bulk 本身不得逐次 refresh；刷新与回读校验由调用方统一执行"
    )


@pytest.mark.asyncio
async def test_empty_actions_make_no_request():
    client = _ScriptedES([])
    stats = await bulk_index_with_item_retry(client, [], chunk_size=10, max_bytes=1000)
    assert stats == {"indexed": 0, "batches": 0, "retried": 0}


@pytest.mark.asyncio
async def test_actions_are_expanded_to_ndjson_lines():
    """wire 格式守卫：client.bulk 的每个元素必须是一行 NDJSON。

    helpers 风格 ``{"_index","_id","_source"}`` 扁平 dict 直接传给 client.bulk
    会被序列化成一行非法 metadata + 一行裸 source，ES 以 malformed action 400
    拒绝（真实 ES 集成才会暴露）。这里钉住展开后的行形状。
    """
    actions = [_action(7)]
    client = _ScriptedES([{"errors": False, "items": [_ok_item(actions[0])]}])

    await bulk_index_with_item_retry(
        client, actions, chunk_size=10, max_bytes=1_000_000, max_retries=1
    )

    raw = client.raw_operations[0]
    assert len(raw) == 2, "一个 index action = metadata 行 + source 行"
    assert raw[0] == {"index": {"_index": "unit", "_id": "doc-7"}}
    assert raw[1] == {"content": "", "i": 7}


class _RetryableRequestError(Exception):
    status_code = 429


class _TerminalRequestError(Exception):
    status_code = 400


@pytest.mark.asyncio
async def test_request_level_retryable_error_is_retried():
    actions = [_action(0)]
    client = _ScriptedES(
        [
            _RetryableRequestError("429 too many requests"),
            {"errors": False, "items": [_ok_item(actions[0])]},
        ]
    )
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    stats = await bulk_index_with_item_retry(
        client, actions, chunk_size=10, max_bytes=1_000_000, max_retries=2, sleep=fake_sleep
    )

    assert stats["indexed"] == 1
    assert len(client.requests) == 2
    assert sleeps == [pytest.approx(0.5)]


@pytest.mark.asyncio
async def test_request_level_terminal_error_is_not_retried():
    actions = [_action(0)]
    client = _ScriptedES([_TerminalRequestError("400 bad request")])

    with pytest.raises(_TerminalRequestError):
        await bulk_index_with_item_retry(
            client, actions, chunk_size=10, max_bytes=1_000_000, max_retries=3
        )

    assert len(client.requests) == 1
