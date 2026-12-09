"""批次五十二（性能审计 #5）：embedding 批处理/并发/限速/有界重试契约。

钉住的行为：
- 批大小可配，按输入顺序回填（并发完成顺序不影响结果）；
- **不再有固定 0.25s 批间 sleep**：未配置 RPM 限速时零 sleep；
- RPM 限速只约束调用起始节奏；
- 瞬态错误有界重试、非瞬态错误立即失败、维度漂移不重试。

变异点：把 ``get_embeddings`` 改回逐批 ``await asyncio.sleep(0.25)`` → 第二个
用例红；去掉 semaphore/顺序回填 → 第一个用例红；把重试上限去掉 → 有界重试
用例挂起/次数断言红。
"""

import asyncio
from types import SimpleNamespace

import pytest

import app.services.embedding_service as emb_mod
from app.services.embedding_service import (
    EmbeddingConfig,
    EmbeddingDimensionMismatchError,
    EmbeddingService,
)


class _FakeEmbeddingClient:
    def __init__(
        self,
        dims: int = 2,
        failures: list[Exception | None] | None = None,
        call_delays: list[float] | None = None,
    ):
        self.dims = dims
        self.failures = list(failures or [])
        self.call_delays = list(call_delays or [])
        self.calls: list[list[str]] = []
        self.embeddings = SimpleNamespace(create=self._create)

    async def _create(self, **kwargs):
        inputs = list(kwargs["input"])
        self.calls.append(inputs)
        if self.call_delays:
            await asyncio.sleep(self.call_delays.pop(0))
        if self.failures:
            failure = self.failures.pop(0)
            if failure is not None:
                raise failure
        return SimpleNamespace(
            data=[
                SimpleNamespace(
                    embedding=[float(len(text)), float(index)] + [1.0] * (self.dims - 2)
                )
                for index, text in enumerate(inputs)
            ]
        )


def _make_service(client: _FakeEmbeddingClient, *, dims: int = 2) -> EmbeddingService:
    config = EmbeddingConfig(
        client=client,
        model="fake-batch52",
        dimension=dims,
        source="online",
        send_dimensions=False,
    )
    return EmbeddingService(config=config)


@pytest.mark.asyncio
async def test_batches_respect_configured_size_and_preserve_order():
    # 越早的批次越慢：若实现按“完成顺序”回填，顺序断言会红。
    client = _FakeEmbeddingClient(call_delays=[0.03, 0.025, 0.02, 0.015, 0.01, 0.005, 0])
    service = _make_service(client)
    service.batch_size = 10
    service.max_concurrency = 3
    texts = [f"t{i:02d}" for i in range(65)]

    vectors = await service.get_embeddings(texts)

    assert [len(call) for call in client.calls] == [10, 10, 10, 10, 10, 10, 5]
    assert len(vectors) == 65
    # 向量第二维是批次内序号；第一维是该条文本长度。按输入顺序回填后，
    # 第 i 条必须是 texts[i] 的向量（长度匹配）。
    assert [int(v[0]) for v in vectors] == [len(t) for t in texts]


@pytest.mark.asyncio
async def test_no_fixed_sleep_when_rate_limit_disabled(monkeypatch):
    client = _FakeEmbeddingClient()
    service = _make_service(client)
    service.batch_size = 8
    service.rate_limit_rpm = 0
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(emb_mod.asyncio, "sleep", fake_sleep)

    await service.get_embeddings([f"text-{i}" for i in range(40)])

    assert len(client.calls) == 5
    assert sleeps == [], "未启用 RPM 限速时不得有任何固定批间 sleep"


@pytest.mark.asyncio
async def test_rate_limit_spaces_call_starts():
    import time

    client = _FakeEmbeddingClient()
    service = _make_service(client)
    service.batch_size = 1
    service.rate_limit_rpm = 600  # 0.1s/次
    service.max_concurrency = 1

    started = time.perf_counter()
    await service.get_embeddings(["a", "b", "c"])
    elapsed = time.perf_counter() - started

    assert len(client.calls) == 3
    # 每次调用起始间隔 0.1s；三次调用至少跨 0.2s。
    assert elapsed >= 0.18


@pytest.mark.asyncio
async def test_transient_error_retries_then_succeeds(monkeypatch):
    client = _FakeEmbeddingClient(failures=[RuntimeError("429 rate limit")])
    service = _make_service(client)
    service.max_retries = 3
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(emb_mod.asyncio, "sleep", fake_sleep)

    vectors = await service.get_embeddings(["hello"])

    assert len(client.calls) == 2
    assert len(vectors) == 1
    assert len(sleeps) == 1 and sleeps[0] == pytest.approx(0.8)


@pytest.mark.asyncio
async def test_retry_is_bounded_and_then_raises(monkeypatch):
    client = _FakeEmbeddingClient(failures=[RuntimeError("429") for _ in range(10)])
    service = _make_service(client)
    service.max_retries = 3
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(emb_mod.asyncio, "sleep", fake_sleep)

    with pytest.raises(RuntimeError, match="failed after retries"):
        await service.get_embeddings(["hello"])

    assert len(client.calls) == 3, "总尝试次数必须等于 max_retries（有界）"
    assert len(sleeps) == 2  # 最后一次失败不再 sleep


@pytest.mark.asyncio
async def test_non_retryable_error_is_not_retried(monkeypatch):
    client = _FakeEmbeddingClient(failures=[RuntimeError("invalid request payload")])
    service = _make_service(client)
    service.max_retries = 5
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(emb_mod.asyncio, "sleep", fake_sleep)

    with pytest.raises(RuntimeError, match="invalid request"):
        await service.get_embeddings(["hello"])

    assert len(client.calls) == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_dimension_mismatch_is_not_retried():
    client = _FakeEmbeddingClient(dims=3)
    service = _make_service(client, dims=2)
    service.max_retries = 5

    with pytest.raises(EmbeddingDimensionMismatchError):
        await service.get_embeddings(["hello"])

    assert len(client.calls) == 1


class _HangingEmbeddingClient:
    """首条立即失败、其余挂起；用于验证失败会取消兄弟批次。"""

    def __init__(self):
        self.started = 0
        self.cancelled = 0
        self.embeddings = SimpleNamespace(create=self._create)

    async def _create(self, **kwargs):
        inputs = list(kwargs["input"])
        self.started += 1
        if any("boom" in text for text in inputs):
            raise RuntimeError("invalid request payload")
        try:
            await asyncio.Event().wait()  # 永不返回，等待被取消
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        return SimpleNamespace(data=[])


@pytest.mark.asyncio
async def test_batch_failure_cancels_sibling_batches():
    client = _HangingEmbeddingClient()
    service = _make_service(client)
    service.batch_size = 1
    service.max_concurrency = 2
    service.max_retries = 1

    with pytest.raises(RuntimeError, match="invalid request"):
        await asyncio.wait_for(
            service.get_embeddings(["boom", "slow-1", "slow-2", "slow-3", "slow-4"]),
            timeout=2.0,
        )

    assert client.cancelled >= 1, "首批失败后，其余在途/排队批次必须被取消"
    assert client.started < 5, "失败后不应继续把全部批次都发出去"
