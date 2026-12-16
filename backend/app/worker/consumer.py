import asyncio
import inspect
import json
import logging
import os
import sys
import time

# 确保 backend 目录在 path 中，以便能导入 app 模块
sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from aiokafka import AIOKafkaConsumer, TopicPartition
from aiokafka.structs import OffsetAndMetadata

from app.core.config import settings
from app.worker.doc_processor import DEFERRED, processor
from app.worker.heartbeat import touch_heartbeat
from app.worker.loop_resources import shutdown_loop_resources

# 配置日志
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

# 空闲时也要周期性回到循环里刷新心跳：getmany 即使没有消息也最多阻塞这么久
POLL_TIMEOUT_MS = 5000

# A3-P0：锁竞争（processor 返回 DEFERRED）时的延迟重投间隔。这类消息既不提交
# 偏移、也不消耗重试预算；回卷到该条偏移后等一小段时间再拉取，避免热循环。
DEFER_RETRY_DELAY_SECONDS = 5.0

# issue #301 批 D（#30）：文档级失败的消息允许的投递尝试次数（含首次）。
# 失败 → 不提交偏移、停住消费（RedeliveryHalt）→ 容器重启后从上次提交点重投；
# 尝试数用 job.retry_count 记账（_record_failed_attempt），达到上限后终局提交
# （死信语义），避免毒消息把 worker 卡进无限重启循环。
MAX_DELIVERY_ATTEMPTS = 3


class RedeliveryHalt(Exception):
    """文档级处理失败且重试预算未尽：不提交该条偏移、停住消费等重投。

    位点语义（评审 B1 修订）：本循环对**每条处理成功**的消息显式提交
    ``{tp: msg.offset + 1}``，绝不使用无参 ``commit()``——aIoKafka 的 ``getmany``
    在**返回批次**时就把消费位点推进到批尾+1（``consumer/fetcher.py`` 的
    ``_update_position``），无参 commit 提交的正是这个位点，会把同批中尚未处理
    （或处理失败）的消息一并划过：批内 k≥1 的失败消息不会重投、批尾未处理消息
    被静默丢弃（修前版本的真实缺陷）。按条提交 + 失败即停之后：重启从
    「最后一条成功消息」的下一格重投——失败消息与其后所有未处理消息一条不丢，
    "不提交"才成为可验证的承诺。本异常穿出消费循环 → 进程非零退出 → 由容器
    重启策略（compose ``restart: unless-stopped``）接住。
    """


async def _record_failed_attempt(job_id: int | None) -> int:
    """为一条失败消息记账并返回当前尝试数（job.retry_count += 1）。

    返回值即决策依据（与 ``MAX_DELIVERY_ATTEMPTS`` 比较）：

    - 正常：已持久化的累计失败尝试数；
    - ``job_id`` 缺失或 job 行不存在：没有账本 → 返回上限值（终局提交，不做
      无限重投——重投需要账目可查，这是本策略的显式边界）；
    - 读写失败（DB 抖动）：返回 0（保守视为"预算未尽"→ 不提交、重投；
      DB 恢复后账目恢复、重试自然收敛到上限）。
    """
    if job_id is None:
        return MAX_DELIVERY_ATTEMPTS
    try:
        from app.core.database import AsyncSessionLocal
        from app.models.knowledge_job import KnowledgeProcessingJob

        async with AsyncSessionLocal() as session:
            job = await session.get(KnowledgeProcessingJob, job_id)
            if job is None:
                return MAX_DELIVERY_ATTEMPTS
            job.retry_count = (job.retry_count or 0) + 1
            await session.commit()
            return int(job.retry_count)
    except Exception as e:
        logger.error("[CONSUMER] failed to record attempt for job %s: %s", job_id, e)
        return 0


async def _defer_message(consumer, msg) -> None:
    """A3-P0：把「未了结」的消息回卷到自身偏移，延迟后重投。

    调用方必须停止处理**本分区**本批的后续消息（它们会随回卷一起重投）；
    若先处理并提交后续消息，按条提交的位点会越过这条未了结消息，等于把它丢掉。
    """
    if DEFER_RETRY_DELAY_SECONDS > 0:
        await asyncio.sleep(DEFER_RETRY_DELAY_SECONDS)
    tp = TopicPartition(msg.topic, msg.partition)
    # aiokafka 0.14 的 seek() 是同步方法（只更新本地订阅位点，不返回协程）——
    # 绝不能 await（A3 独立对抗评审 blocker：await 同步 seek 必抛 TypeError）。
    consumer.seek(tp, msg.offset)
    logger.warning(
        "[CONSUMER] deferred topic=%s partition=%s offset=%s (another worker holds "
        "the document lock); offset NOT committed, will be redelivered",
        msg.topic,
        msg.partition,
        msg.offset,
    )


async def run_consume_loop(
    consumer,
    process=None,
    touch=None,
    record_attempt=None,
    concurrency=None,
    on_settled=None,
):
    """消费循环：每次 Kafka 轮询返回后刷新心跳（issue #156）。

    用 ``while True`` + ``getmany(timeout_ms=...)`` 而不是 ``async for``：
    ``async for`` 在没有消息时会一直挂起，空闲（正常）状态反而刷不了心跳；
    ``getmany`` 即使没有消息也会按超时返回，于是空闲时心跳照常刷新，
    而进程冻结 / 事件循环停摆 / 消费推进被挂住时心跳停止刷新，
    容器健康检查（worker_healthcheck.py）即可判红。

    ``process`` / ``touch`` / ``record_attempt`` 仅用于测试注入，默认真实实现。

    失败处理（issue #301 批 D / #30，评审 B1 修订；``processor.process`` 的返回值
    契约见 ``doc_processor.py``）：每条成功消息**按条显式提交**（``{tp: offset+1}``）；
    ``False`` 或抛异常 = 文档级失败 → **不提交该条偏移**；重试预算未尽时抛
    ``RedeliveryHalt`` 停住（重启从最后成功点重投——失败消息与批内未处理消息
    一条不丢），预算耗尽时响亮记录并按条提交（终局/死信语义：文档/任务已 FAILED，
    手动重试入口 = 知识库重建端点）。

    ``DEFERRED``（A3-P0）= 锁被另一处理者持有：**不提交、不记账、不停驻**，回卷
    到该条偏移延迟重投；本分区本批后续消息一并留给重投（见 ``_defer_message``）。

    批次五十二：**分区级并行**（``DOC_PROCESSING_CONCURRENCY``）。每个 partition
    的批次仍由单个任务**顺序**处理（同分区顺序与按条提交语义不变）；不同分区
    可并发推进，因此吞吐随分区数/受并发上限放大。``concurrency`` 仅供测试注入。
    """
    beat = touch or touch_heartbeat
    record = record_attempt or _record_failed_attempt
    callback = process or (
        lambda doc_id, job_id, **kwargs: processor.process(
            doc_id, job_id, on_progress=beat, **kwargs
        )
    )
    # 兼容只接受 (doc_id, job_id) 的测试替身/旧回调：这类替身无法消费档位。
    # 用签名探测而不是捕获 TypeError，避免把 processor 内部真实 TypeError
    # 误判成"不支持 parse_profile"后重复执行整个处理流程。
    try:
        callback_params = inspect.signature(callback).parameters
        accepts_parse_profile = "parse_profile" in callback_params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in callback_params.values()
        )
    except (TypeError, ValueError):
        accepts_parse_profile = False

    # 每个 (topic, partition) 已提交到的最末 offset（仅用于 halt 文案与诊断）。
    last_committed: dict[tuple[str, int], int] = {}
    # aiokafka 的 commit 调用串行化：分区任务并发时也不并发调用同一个 client。
    commit_lock = asyncio.Lock()
    max_concurrency = max(
        1,
        int(concurrency if concurrency is not None else settings.DOC_PROCESSING_CONCURRENCY),
    )

    async def handle_partition(records) -> None:
        """顺序处理**同一个 partition** 的一批消息（保序 + 按条提交）。"""

        async def commit_handled(msg) -> None:
            """按条显式提交：只把「这一条」的位点推进一格（``msg.offset + 1``）。

            为什么必须显式按条提交（评审 B1）：aIoKafka 的 ``getmany`` 在返回批次时
            已把 position 推到批尾+1，无参 ``commit()`` 会把本批中尚未处理/失败的消息
            一并划过（失败不重投 + 批尾静默丢弃）。显式提交后"每条成功才推进一格"
            成为可验证事实——失败停住即从最后成功点重投。
            """
            tp = TopicPartition(msg.topic, msg.partition)
            async with commit_lock:
                await consumer.commit({tp: OffsetAndMetadata(msg.offset + 1, "")})
            last_committed[(msg.topic, msg.partition)] = msg.offset
            # 进度信号：提交成功 = 一条消息已了结（成功或终局死信），供 supervise
            # 重置「连续无进展 halt」计数（多个坏文档不得耗尽进程级预算）。
            if on_settled is not None:
                on_settled()

        for msg in records:
            logger.info(f"Received task: {msg.value}")
            data = msg.value
            if not isinstance(data, dict):
                # 非 dict 消息直接跳过并提交偏移，避免 AttributeError 杀死循环
                logger.warning(f"Skipping non-dict message: {type(data).__name__}")
                await commit_handled(msg)
                continue

            doc_id = data.get("document_id")
            job_id = data.get("job_id")
            parse_profile = data.get("parse_profile")

            if not doc_id:
                logger.warning("Received message without document_id")
                await commit_handled(msg)
                continue

            try:
                # 档位必须按关键字传入：默认 DocumentProcessor.process
                # 的第三位置参是 on_progress，位置传参会让它变成字符串，
                # 后续 notify() TypeError（评审 REQUEST CHANGES）。
                if parse_profile and accepts_parse_profile:
                    processed = await callback(doc_id, job_id, parse_profile=parse_profile)
                else:
                    processed = await callback(doc_id, job_id)
            except Exception as e:
                # 未分类异常（防御网；真实 processor 内部已兜底）：按失败处理，
                # 绝不允许把异常当成"处理过了"提交偏移，也不允许静默吞掉。
                processed = False
                logger.error(f"Error processing message: {e}", exc_info=True)

            if processed is DEFERRED:
                # A3-P0：未了结（锁竞争）——不提交、不记账；回卷该分区
                # 偏移做延迟重投。须停止本分区本批后续消息：否则按条
                # 提交会越过这条未了结消息，把它永久跳过。
                await _defer_message(consumer, msg)
                return

            if processed is False:
                # 文档级失败：不提交该条偏移。重试预算见 _record_failed_attempt。
                attempts = await record(job_id)
                if attempts >= MAX_DELIVERY_ATTEMPTS:
                    logger.error(
                        "[CONSUMER] document %s failed %d time(s); giving up on "
                        "this message (terminal commit, dead-letter semantics): "
                        "doc/job already marked FAILED; manual retry: "
                        "POST /api/v1/knowledge/rebuild/%s",
                        doc_id,
                        attempts,
                        doc_id,
                    )
                    await commit_handled(msg)
                    continue
                last = last_committed.get((msg.topic, msg.partition))
                raise RedeliveryHalt(
                    f"document {doc_id} (job {job_id}) processing failed at "
                    f"topic={msg.topic} partition={msg.partition} "
                    f"offset={msg.offset} (attempt {attempts}/"
                    f"{MAX_DELIVERY_ATTEMPTS}); "
                    + (
                        f"last committed offset = {last}"
                        if last is not None
                        else "no offset committed in this process run"
                    )
                    + "; this message and any messages after it in this batch "
                    "were NOT committed and will be redelivered after restart"
                )

            # True（或其他真值）：消息已了结，按条提交
            await commit_handled(msg)

    while True:
        batches = await consumer.getmany(timeout_ms=POLL_TIMEOUT_MS)
        beat()
        partition_batches = [records for records in batches.values() if records]
        if not partition_batches:
            continue
        # 同一 partition 一个任务（顺序处理）；不同 partition 并发，受
        # DOC_PROCESSING_CONCURRENCY 限制（背压，避免同时吃满 CPU/内存）。
        semaphore = asyncio.Semaphore(max_concurrency)

        async def run_limited(records, _sem=semaphore) -> None:
            async with _sem:
                await handle_partition(records)

        results = await asyncio.gather(
            *(run_limited(records) for records in partition_batches),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                # RedeliveryHalt 向上抛给 supervise()/容器重启；其它 Kafka/DB 异常
                # 由 consume() 记录并结束本进程（未经处理的消息偏移未提交，
                # 重启后从已提交位点重投）。其余已完成的分区提交保持有效。
                raise result


def start_email_outbox_drain() -> asyncio.Task | None:
    """worker 入口的邮件 outbox 自动排空接线（批次七十八 F6）。

    worker 不进入 FastAPI lifespan，必须在这里单独启动；多副本领取租约保证
    与 web 进程并发时不会重复投递。开关关闭时返回 None。
    """
    if not bool(getattr(settings, "EMAIL_OUTBOX_DRAIN_ENABLED", True)):
        return None
    from app.services.email_service import outbox_drain_loop

    return asyncio.create_task(outbox_drain_loop())


async def consume(progress: "ProgressTracker | None" = None):
    """Kafka 消费者主循环

    ``progress`` 可选：每提交（了结）一条消息调用 ``progress.mark()``，
    让进程内 ``supervise()`` 能区分「持续进展中的坏文档重试」与「无进展崩溃循环」。
    缺省使用模块级 ``_DEFAULT_PROGRESS``，因此直接
    ``supervise(lambda: asyncio.run(consume()))`` 的调用方也能自动获得进展重置。

    退出（含 ``RedeliveryHalt`` 抛出）时在 ``finally`` 中、仍处于当前事件循环
    时收口绑定本循环的全局异步资源（DB/Redis/ES/OpenAI 连接池与 asyncio 锁）；
    否则同进程的下一次 ``asyncio.run`` 会复用已关闭循环上的资源。
    """
    progress = progress if progress is not None else _DEFAULT_PROGRESS
    logger.info(f"Connecting to Kafka at {settings.KAFKA_BOOTSTRAP_SERVERS}...")

    drain_task = start_email_outbox_drain()
    if drain_task is not None:
        logger.info("worker 入口邮件 outbox 自动排空已启动")

    consumer = AIOKafkaConsumer(
        settings.KAFKA_FILE_PROCESSING_TOPIC,
        bootstrap_servers=settings.KAFKA_BOOTSTRAP_SERVERS,
        group_id="doc_processor_group",
        value_deserializer=lambda m: json.loads(m.decode("utf-8")),
        auto_offset_reset="earliest",
        enable_auto_commit=False,  # 手动提交：处理成功后显式 commit，失败的消息可重新消费
    )

    try:
        # start() 也纳入 try/finally：启动失败时同样执行 stop()，避免连接泄漏
        await consumer.start()
        # 消费者就绪后立即落第一次心跳，健康检查从此刻开始盯存活性
        touch_heartbeat()
        logger.info("Kafka Consumer started. Waiting for messages...")

        await run_consume_loop(
            consumer,
            # 把心跳刷新作为处理阶段回调传入：单篇大文档的解析/向量化可能
            # 远超心跳阈值，阶段级刷新避免把"长耗时处理"误判为"卡死"。
            process=lambda doc_id, job_id, parse_profile=None: processor.process(
                doc_id, job_id, on_progress=touch_heartbeat, parse_profile=parse_profile
            ),
            on_settled=progress.mark if progress is not None else None,
        )

    except RedeliveryHalt as e:
        # issue #301 批 D（#30）：受限重投——偏移未提交，进程退出让容器重启
        # 从上次提交点重投该消息。显式 re-raise：非零退出 + 完整日志（不做静默退出）。
        logger.error("[CONSUMER] halting for redelivery: %s", e)
        raise
    except Exception as e:
        logger.error(f"Consumer crashed: {e}")
    finally:
        logger.info("Stopping consumer...")
        if drain_task is not None:
            drain_task.cancel()
            # gather(return_exceptions=True)：即使 drain_task 已因非 CancelledError
            # 异常死亡（或恰好抛错），也不得跳过 consumer.stop()/资源收口或掩盖
            # 原始 RedeliveryHalt。
            drain_results = await asyncio.gather(drain_task, return_exceptions=True)
            drain_error = drain_results[0] if drain_results else None
            if isinstance(drain_error, BaseException) and not isinstance(
                drain_error, asyncio.CancelledError
            ):
                logger.warning(
                    "worker 入口邮件 outbox 自动排空异常退出: %s: %s",
                    type(drain_error).__name__,
                    drain_error,
                )
            logger.info("worker 入口邮件 outbox 自动排空已取消")
        try:
            await consumer.stop()
        except Exception as e:
            logger.error(f"Error stopping consumer: {e}")
        # 必须在事件循环仍存活时释放 DB/Redis/ES/OpenAI 连接池与进程级锁：
        # supervise() 会用新的 asyncio.run(consume()) 重投，跨循环复用已关闭
        # 循环上的客户端会报 "Event loop is closed" 并遗留幻影文档锁。
        await shutdown_loop_resources()


class ProgressTracker:
    """已提交（了结）消息计数：``supervise`` 据此重置连续 halt 预算。"""

    __slots__ = ("settled",)

    def __init__(self) -> None:
        self.settled = 0

    def mark(self) -> None:
        self.settled += 1


# consume() 未显式传入 progress 时的默认计数器（supervise 默认读取同一个）。
_DEFAULT_PROGRESS = ProgressTracker()


MAX_CONSECUTIVE_HALTS = 5
HALT_BACKOFF_SECONDS = 3


def supervise(
    runner,
    *,
    max_halts: int = MAX_CONSECUTIVE_HALTS,
    backoff: float = HALT_BACKOFF_SECONDS,
    sleep=time.sleep,
    progress: ProgressTracker | None = None,
) -> int:
    """在进程内重投，直到成功或连续失败超预算。

    背景（2026-11-14 实测）：单个坏文档触发 ``RedeliveryHalt`` → 进程退出，
    原设计假设容器会重启它。没有 supervisor 时（本地、裸进程、崩溃重启被关掉的部署），
    一份解析失败的文件就会让**该租户所有后续文档永久停在 PENDING**，
    用户侧只看到一直转圈。实测需手动重启 3 次队列才越过那一个坏文件。

    这里保留位点语义（失败仍不提交偏移），只是把"靠外部重启"变成"进程内重投"：
    每条消息的重试预算仍由 ``MAX_DELIVERY_ATTEMPTS`` 记账，耗尽后死信跳过。
    ``max_halts`` 是**连续无进展**兜底：每份坏文档消耗 2 次 halt（首次+第二次
    失败，第三次终局提交后继续），若不重置，进程内第 3 份坏文档就会耗尽预算
    并让 worker 退出。``progress`` 记录了已提交（成功或死信）的消息数——观察到
    进展即重置连续计数；只有在完全无进展（如 DB 记账失败导致同一消息反复 halt）
    时才真正退出，防止无限循环。
    """
    halts = 0
    tracker = progress if progress is not None else _DEFAULT_PROGRESS
    last_settled = tracker.settled
    while True:
        try:
            runner()
            return 0
        except RedeliveryHalt as e:
            settled = tracker.settled
            if settled > last_settled:
                logger.info(
                    "[CONSUMER] 检测到消息进展（新增 %d 条已提交），重置连续 halt 计数"
                    "（此前累计 %d 次）",
                    settled - last_settled,
                    halts,
                )
                halts = 0
                last_settled = settled
            halts += 1
            if halts > max_halts:
                logger.error(
                    "[CONSUMER] 连续 %d 次文档处理失败，放弃重投并退出（需人工介入）: %s", halts, e
                )
                return 1
            logger.warning(
                "[CONSUMER] 文档处理失败，%.0fs 后重投（连续第 %d 次，上限 %d）: %s",
                backoff,
                halts,
                max_halts,
                e,
            )
            sleep(backoff)


def main() -> int:
    """``python -m app.worker.consumer`` 入口。

    Windows 上不强制 ``WindowsSelectorEventLoopPolicy``：Selector 循环不支持
    ``asyncio.create_subprocess_exec``，而 ``parse_pdf_isolated`` 对每个 PDF
    都在独立子进程中解析；Python 3.12 的默认 Windows 策略（ProactorEventLoop）
    支持子进程。强制 Selector 会让 Windows worker 的所有 PDF 解析失败。
    """
    progress = ProgressTracker()
    try:
        return supervise(
            lambda: asyncio.run(consume(progress=progress)),
            progress=progress,
        )
    except KeyboardInterrupt:
        logger.info("Consumer stopped manually")
        return 0


if __name__ == "__main__":
    sys.exit(main())
