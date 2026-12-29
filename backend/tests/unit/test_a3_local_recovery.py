"""A3-P0：进程内 fallback 持久化——先落 DB 标记，进程重启后启动对账回收。

事故形态：Kafka 不可用时只用 ``asyncio.create_task`` 调度，进程在任务完成前
退出 = 任务凭空消失，文档永久 PENDING/PARSING（没有任何恢复路径）。

修后：调度前先把 ``knowledge_processing_jobs.local_fallback=True`` 落库；
进程启动时按「local_fallback 且状态 ∈ {QUEUED, PROCESSING}」对账，重新调度。
任务终局由 ``_mark_success`` / ``_mark_failed`` 写入，终局任务不再被回收。

变异点：去掉上传/重建/文件服务里的 local_fallback 标记 → 标记用例红；去掉
启动对账调用/查询条件 → 对账用例红。
"""

import asyncio
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.core.security import get_current_user
from app.models.knowledge_job import KnowledgeJobStatus, KnowledgeProcessingJob


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _Session:
    def __init__(self, rows, captured):
        self._rows = rows
        self._captured = captured

    async def execute(self, stmt):
        self._captured.append(stmt)
        return _Result(self._rows)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class TestStartupReconciliation:
    @pytest.mark.asyncio
    async def test_dispatch_pending_local_jobs_and_filter_query(self):
        """模拟进程重启：对账查询命中未终局本机任务并逐条重新调度。"""
        from app.services.local_processing import reconcile_local_jobs

        jobs = [
            SimpleNamespace(document_id="doc-1", id=11),
            SimpleNamespace(document_id="doc-2", id=12),
        ]
        captured = []
        processed = []

        async def fake_process(document_id, job_id):
            processed.append((document_id, job_id))
            return True

        recovered = await reconcile_local_jobs(
            process=fake_process,
            session_factory=lambda: _Session(jobs, captured),
        )
        await asyncio.sleep(0)  # 让 create_task 调度出的协程真正执行

        assert recovered == 2
        assert processed == [("doc-1", 11), ("doc-2", 12)]

        assert captured, "对账必须查询知识任务表"
        compiled = captured[0].compile()
        rendered = str(compiled)
        assert "knowledge_processing_jobs.local_fallback" in rendered
        assert "is true" in rendered.lower() or "is 1" in rendered.lower(), (
            f"查询必须限定 local_fallback = true: {rendered}"
        )
        params = compiled.params.values()
        statuses = [v for v in params if isinstance(v, list)]
        assert statuses and set(statuses[0]) == {
            KnowledgeJobStatus.QUEUED,
            KnowledgeJobStatus.PROCESSING,
        }, "只回收未终局状态：QUEUED / PROCESSING"

    @pytest.mark.asyncio
    async def test_terminal_jobs_are_not_dispatched_by_query(self):
        """回归对照：查询条件本身排除终局任务（SQL 侧过滤，不靠调度侧兜底）。"""
        from app.services.local_processing import reconcile_local_jobs

        captured = []

        async def fake_process(document_id, job_id):  # pragma: no cover
            raise AssertionError("终局任务不应被调度")

        recovered = await reconcile_local_jobs(
            process=fake_process,
            session_factory=lambda: _Session([], captured),
        )

        assert recovered == 0
        compiled = captured[0].compile()
        statuses = [v for v in compiled.params.values() if isinstance(v, list)]
        assert KnowledgeJobStatus.SUCCESS not in statuses[0]
        assert KnowledgeJobStatus.FAILED not in statuses[0]


def _upload_user():
    user = MagicMock()
    user.id = 1
    user.username = "testuser"
    user.organization_id = 1
    user.is_superuser = True
    user.is_active = True
    return user


class TestUploadFallbackMarker:
    def test_marker_persisted_before_scheduling_task(self):
        """上传兜底：create_task 时 job.local_fallback 已为 True 且已 commit。"""
        from app.main import app

        events = []
        captured = []
        user = _upload_user()

        db = MagicMock()
        db.add = MagicMock(
            side_effect=lambda obj: (events.append(("add", obj)), captured.append(obj))
        )
        db.flush = AsyncMock()

        def _commit():
            # 记录「这次 commit 时，是否已有 local_fallback=True 的 job 被加入」
            events.append(
                (
                    "commit",
                    any(
                        isinstance(o, KnowledgeProcessingJob) and o.local_fallback for o in captured
                    ),
                )
            )

        db.commit = AsyncMock(side_effect=_commit)
        db.refresh = AsyncMock()
        db.rollback = AsyncMock()
        db.close = AsyncMock()
        db.merge = AsyncMock(return_value=user)
        db.get = AsyncMock(return_value=user)
        db.execute = AsyncMock(return_value=MagicMock())

        async def _db():
            yield db

        async def _user():
            return user

        snapshot = {}

        def _boom(coro):
            jobs = [o for o in captured if isinstance(o, KnowledgeProcessingJob)]
            snapshot["local_fallback"] = jobs[0].local_fallback if jobs else None
            snapshot["events"] = list(events)
            coro.close()
            raise RuntimeError("no running event loop")

        app.dependency_overrides[get_db] = _db
        app.dependency_overrides[get_current_user] = _user

        try:
            with (
                patch("app.api.v1.endpoints.documents.minio_client") as mock_minio,
                patch(
                    "app.api.v1.endpoints.documents.kafka_producer.send_message",
                    AsyncMock(return_value=False),  # Kafka 不可用 → 本机兜底
                ),
                patch("app.api.v1.endpoints.documents.asyncio.create_task", _boom),
            ):
                mock_minio.stat_object.side_effect = Exception("not found")
                mock_minio.put_object = MagicMock()

                response = TestClient(app).post(
                    "/api/v1/documents/upload",
                    files={
                        "file": (
                            "test.pdf",
                            io.BytesIO(b"%PDF-1.4 fake"),
                            "application/pdf",
                        )
                    },
                    data={"title": "Marker"},
                    headers={"Authorization": "Bearer test_token"},
                )
        finally:
            app.dependency_overrides.pop(get_db, None)
            app.dependency_overrides.pop(get_current_user, None)

        assert response.status_code == 201
        assert snapshot["local_fallback"] is True, (
            "调度前必须已把本机处理标记写到 job 上（进程重启对账的依据）"
        )
        assert ("commit", True) in snapshot["events"], (
            "必须有一次「job 已带 local_fallback=True」的 commit 发生在 create_task 之前"
            "（独立对抗评审 M2：只断言‘发生过某次 commit’没有判别力）"
        )


class TestLifespanWiring:
    @pytest.mark.asyncio
    async def test_lifespan_invokes_startup_reconciliation(self, monkeypatch):
        """独立对抗评审 M3：启动对账必须真的接在 lifespan 上（删掉调用应红）。"""
        import app.agent.mcp.manager as mcp_mod
        import app.agent.mcp.store as mcp_store_mod
        import app.core.database as db_mod
        import app.dependencies as deps_mod
        import app.main as main_mod
        import app.services.local_processing as lp_mod
        import app.services.prompt_playground_service as pp_mod
        from app.core.config import settings
        from app.services.permission_service import permission_service

        called = []

        async def fake_reconcile():
            called.append(True)
            return 0

        class _DummySessionCtx:
            async def __aenter__(self):
                return MagicMock()

            async def __aexit__(self, *args):
                return False

        monkeypatch.setattr(settings, "EMBEDDING_STARTUP_PROBE", False)
        monkeypatch.setattr(settings, "EMAIL_OUTBOX_DRAIN_ENABLED", False)
        monkeypatch.setattr(settings, "WORKSPACE_REAPER_ENABLED", False)
        monkeypatch.setattr(settings, "MCP_SERVER_ENABLED", False)
        monkeypatch.setattr(settings, "HOOKS_ENABLED", False)
        monkeypatch.setattr(settings, "ENABLE_DEMO_ACCOUNT", False)

        monkeypatch.setattr(lp_mod, "reconcile_local_jobs", fake_reconcile)
        monkeypatch.setattr(pp_mod, "reconcile_interrupted_experiments", AsyncMock(return_value=0))
        monkeypatch.setattr(db_mod, "AsyncSessionLocal", lambda: _DummySessionCtx())
        monkeypatch.setattr(mcp_store_mod, "import_legacy_json", AsyncMock(return_value=False))
        monkeypatch.setattr(mcp_store_mod, "delete_audit_older_than", AsyncMock(return_value=0))
        monkeypatch.setattr(mcp_store_mod, "load_runtime_configs", AsyncMock(return_value=([], {})))

        monkeypatch.setattr(main_mod, "resolve_backend_port", lambda: 8000)
        monkeypatch.setattr(main_mod, "init_db", AsyncMock())
        monkeypatch.setattr(main_mod, "init_redis", AsyncMock())
        monkeypatch.setattr(main_mod, "init_elasticsearch", AsyncMock())
        monkeypatch.setattr(
            main_mod,
            "kafka_producer",
            SimpleNamespace(start=AsyncMock(), stop=AsyncMock()),
        )
        monkeypatch.setattr(main_mod, "es_client", None)
        monkeypatch.setattr(main_mod, "close_redis", AsyncMock())
        monkeypatch.setattr(main_mod, "close_db", AsyncMock())
        monkeypatch.setattr(
            permission_service,
            "initialize_default_permissions_and_roles",
            AsyncMock(),
        )
        monkeypatch.setattr(deps_mod, "wire_memory_embedding_provider", AsyncMock())
        monkeypatch.setattr(mcp_mod.mcp_manager, "initialize", AsyncMock())
        monkeypatch.setattr(mcp_mod.mcp_manager, "shutdown", AsyncMock())

        async with main_mod.lifespan(main_mod.app):
            pass

        assert called == [True], "lifespan 必须在启动时调用本机任务对账"


class TestFileServiceMarker:
    @pytest.mark.asyncio
    async def test_upload_persists_local_job_before_async_shell(self):
        """file_service 上传：先落 local_fallback job，再调度处理壳。"""
        import app.services.file_service as fs_mod

        added = []
        events = []

        class _FakeSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def execute(self, *a, **k):
                return MagicMock()

            def add(self, obj):
                added.append(obj)

            async def commit(self):
                events.append("commit")

            async def refresh(self, obj):
                from datetime import UTC, datetime

                if getattr(obj, "created_at", None) is None:
                    obj.created_at = datetime.now(UTC)

        service = fs_mod.FileUploadService()
        shell_calls = []

        async def fake_shell(document_id, job_id=None):
            shell_calls.append((document_id, job_id))

        file = MagicMock()
        file.filename = "doc.txt"
        file.content_type = "text/plain"
        file.read = AsyncMock(return_value=b"hello world")
        file.file = io.BytesIO(b"hello world")

        with (
            patch.object(fs_mod, "AsyncSessionLocal", lambda: _FakeSession()),
            patch.object(service, "_upload_to_minio", AsyncMock(return_value="1/x.txt")),
            patch.object(
                fs_mod.FileUploadService,
                "_process_document_async",
                side_effect=fake_shell,
            ),
        ):
            result = await service.upload_file(file=file, user_id=1, organization_id=1)

        assert result["document_id"]
        await asyncio.sleep(0)  # 让 create_task 调度出的处理壳真正执行
        jobs = [o for o in added if isinstance(o, KnowledgeProcessingJob)]
        assert len(jobs) == 1, "必须先创建一个本机任务标记"
        assert jobs[0].local_fallback is True
        assert events and events[0] == "commit", "标记必须先 commit"
        assert len(shell_calls) == 1, "随后才调度处理壳"


class _FakeRedisStreamPublisher:
    """Minimal async Redis client stub aligned with redis-py 8.2.1 StreamCommands."""

    def __init__(self, *, fail_xadd: Exception | None = None, group_error: Exception | None = None):
        self.fail_xadd = fail_xadd
        self.group_error = group_error
        self.added: list[tuple[str, dict, int | None, bool]] = []
        self.groups_created: list[tuple[str, str, str, bool]] = []
        self.ping_count = 0

    async def xadd(self, name, fields, *, maxlen=None, approximate=True):
        if self.fail_xadd is not None:
            raise self.fail_xadd
        entry_id = f"{len(self.added) + 1}-0"
        self.added.append((name, dict(fields), maxlen, approximate))
        return entry_id

    async def xgroup_create(self, name, groupname, id="$", mkstream=False):
        self.groups_created.append((name, groupname, id, mkstream))
        if self.group_error is not None:
            raise self.group_error
        return True

    async def ping(self):
        self.ping_count += 1
        return True


def _make_upload_db(jobs, events):
    class _FakeDb:
        def add(self, obj):
            if isinstance(obj, KnowledgeProcessingJob):
                if getattr(obj, "id", None) is None:
                    obj.id = 42
                jobs.append(obj)

        async def execute(self, *a, **k):
            res = MagicMock()
            res.scalar_one_or_none.return_value = None
            res.scalars.return_value.first.return_value = None
            return res

        async def flush(self):
            events.append(("flush", jobs[0].local_fallback if jobs else None))

        async def commit(self):
            events.append(("commit", jobs[0].local_fallback if jobs else None))

        async def refresh(self, obj):
            from datetime import UTC, datetime

            if getattr(obj, "id", None) is None:
                obj.id = 42
            if getattr(obj, "created_at", None) is None:
                obj.created_at = datetime.now(UTC)

        async def rollback(self):
            events.append(("rollback", None))

        async def merge(self, obj):
            return obj

        async def get(self, model, ident):
            return None

        async def close(self):
            return None

    return _FakeDb()


class TestDocumentQueueTransport:
    """Phase 2B-2: Kafka primary + Redis Streams Lite/fallback transport."""

    def test_resolve_queue_transport_mode_defaults_dedup_and_bounds(self, caplog):
        import logging

        from pydantic import ValidationError

        from app.core.config.database import DatabaseSettings
        from app.core.document_queue import (
            _warned_invalid_transports,
            resolve_queue_transport_mode,
        )

        # Verify default is strictly kafka and Field bounds reject invalid values.
        base_url = "sqlite+aiosqlite:///:memory:"
        assert DatabaseSettings(DATABASE_URL=base_url).QUEUE_TRANSPORT == "kafka"
        with pytest.raises(ValidationError):
            DatabaseSettings(DATABASE_URL=base_url, DOCUMENT_QUEUE_REDIS_MAXLEN=50)
        with pytest.raises(ValidationError):
            DatabaseSettings(DATABASE_URL=base_url, DOCUMENT_QUEUE_REDIS_RECLAIM_IDLE_MS=500)

        assert resolve_queue_transport_mode("kafka") == "kafka"
        assert resolve_queue_transport_mode("  REDIS_STREAMS ") == "redis_streams"
        assert resolve_queue_transport_mode("Auto") == "auto"
        assert resolve_queue_transport_mode("") == "kafka"
        assert resolve_queue_transport_mode("   ") == "kafka"

        _warned_invalid_transports.discard("bogus_mode_dedup")
        with caplog.at_level(logging.WARNING):
            assert resolve_queue_transport_mode("bogus_mode_dedup") == "kafka"
            assert resolve_queue_transport_mode("bogus_mode_dedup") == "kafka"
        warnings = [r for r in caplog.records if "bogus_mode_dedup" in r.message]
        assert len(warnings) == 1, "repeated invalid mode checks must warn only once"

    def test_decode_stream_fields_handles_bytes_keys_and_values(self):
        from app.core.document_queue import decode_stream_fields

        decoded = decode_stream_fields({b"payload": b'{"document_id":"d1"}', "k": b"v"})
        assert decoded == {"payload": '{"document_id":"d1"}', "k": "v"}

    @pytest.mark.asyncio
    async def test_ensure_group_idempotent_busygroup_and_propagates_other_errors(self):
        from app.core.document_queue import RedisStreamsDocumentQueueTransport

        ok_redis = _FakeRedisStreamPublisher()
        await RedisStreamsDocumentQueueTransport(
            redis_client=ok_redis, stream_key="s", group_name="g"
        ).ensure_group(ok_redis)
        assert ok_redis.groups_created == [("s", "g", "0", True)]

        busy_redis = _FakeRedisStreamPublisher(
            group_error=RuntimeError("BUSYGROUP Consumer Group name already exists")
        )
        await RedisStreamsDocumentQueueTransport(
            redis_client=busy_redis, stream_key="s", group_name="g"
        ).ensure_group(busy_redis)

        broken_redis = _FakeRedisStreamPublisher(group_error=RuntimeError("NOPERM denied"))
        with pytest.raises(RuntimeError, match="NOPERM"):
            await RedisStreamsDocumentQueueTransport(
                redis_client=broken_redis, stream_key="s", group_name="g"
            ).ensure_group(broken_redis)

    @pytest.mark.asyncio
    async def test_redis_streams_publish_serializes_bounded_and_hides_file_path(self, caplog):
        import json
        import logging

        from app.core.document_queue import RedisStreamsDocumentQueueTransport

        fake_redis = _FakeRedisStreamPublisher()
        transport = RedisStreamsDocumentQueueTransport(
            redis_client=fake_redis,
            stream_key="test:file-processing",
            maxlen=500,
        )
        assert await transport.publish("not-a-dict") is False  # type: ignore[arg-type]
        assert fake_redis.added == []

        msg = {
            "document_id": "doc-99",
            "job_id": 7,
            "file_path": "org/secret-internal/path.pdf",
            "action": "process",
        }
        with caplog.at_level(logging.INFO):
            ok = await transport.publish(msg)

        assert ok is True
        assert len(fake_redis.added) == 1
        stream, fields, maxlen, approximate = fake_redis.added[0]
        assert stream == "test:file-processing"
        assert maxlen == 500
        assert approximate is True
        assert json.loads(fields["payload"]) == msg
        assert fields["document_id"] == "doc-99"
        assert fields["job_id"] == "7"
        assert fields["transport"] == "redis_streams"
        assert fields["enqueued_at"]
        combined_logs = " ".join(r.getMessage() for r in caplog.records)
        assert "secret-internal/path.pdf" not in combined_logs

    @pytest.mark.asyncio
    async def test_redis_streams_publish_returns_false_on_error(self):
        from app.core.document_queue import RedisStreamsDocumentQueueTransport

        fake_redis = _FakeRedisStreamPublisher(fail_xadd=RuntimeError("redis down"))
        transport = RedisStreamsDocumentQueueTransport(redis_client=fake_redis)
        ok = await transport.publish({"document_id": "doc-1", "job_id": 1})
        assert ok is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kafka_outcome", [False, RuntimeError("kafka down")])
    async def test_publish_kafka_mode_never_touches_redis(self, kafka_outcome):
        from app.core.document_queue import publish_document_task

        fake_redis = _FakeRedisStreamPublisher()
        send_mock = (
            AsyncMock(side_effect=kafka_outcome)
            if isinstance(kafka_outcome, Exception)
            else AsyncMock(return_value=kafka_outcome)
        )
        kafka_client = SimpleNamespace(send_message=send_mock)
        ok, backend = await publish_document_task(
            {"document_id": "doc-k", "job_id": 2},
            kafka_client=kafka_client,
            topic="file-processing",
            redis_client=fake_redis,
            mode="kafka",
        )
        assert (ok, backend) == (False, "kafka")
        send_mock.assert_awaited_once()
        assert fake_redis.added == []

    @pytest.mark.asyncio
    async def test_publish_redis_streams_mode_skips_kafka(self):
        from app.core.document_queue import publish_document_task

        fake_redis = _FakeRedisStreamPublisher()
        send_mock = AsyncMock(side_effect=AssertionError("kafka must not be called"))
        kafka_client = SimpleNamespace(send_message=send_mock)
        ok, backend = await publish_document_task(
            {"document_id": "doc-r", "job_id": 3},
            kafka_client=kafka_client,
            topic="file-processing",
            redis_client=fake_redis,
            mode="redis_streams",
        )
        assert (ok, backend) == (True, "redis_streams")
        assert len(fake_redis.added) == 1
        assert send_mock.await_count == 0

        down_redis = _FakeRedisStreamPublisher(fail_xadd=RuntimeError("redis down"))
        ok2, backend2 = await publish_document_task(
            {"document_id": "doc-r2", "job_id": 4},
            kafka_client=kafka_client,
            topic="file-processing",
            redis_client=down_redis,
            mode="redis_streams",
        )
        assert (ok2, backend2) == (False, "redis_streams")

    @pytest.mark.asyncio
    async def test_publish_auto_mode_primary_fallback_and_both_down(self):
        from app.core.document_queue import publish_document_task

        fake_redis = _FakeRedisStreamPublisher()
        kafka_ok = SimpleNamespace(send_message=AsyncMock(return_value=True))
        ok1, backend1 = await publish_document_task(
            {"document_id": "doc-a1", "job_id": 1},
            kafka_client=kafka_ok,
            topic="file-processing",
            redis_client=fake_redis,
            mode="auto",
        )
        assert (ok1, backend1) == (True, "kafka")
        assert fake_redis.added == []

        kafka_down = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError("broker off")))
        ok2, backend2 = await publish_document_task(
            {"document_id": "doc-a2", "job_id": 2},
            kafka_client=kafka_down,
            topic="file-processing",
            redis_client=fake_redis,
            mode="auto",
        )
        assert (ok2, backend2) == (True, "redis_streams")
        assert len(fake_redis.added) == 1

        down_redis = _FakeRedisStreamPublisher(fail_xadd=RuntimeError("redis off"))
        ok3, backend3 = await publish_document_task(
            {"document_id": "doc-a3", "job_id": 3},
            kafka_client=kafka_down,
            topic="file-processing",
            redis_client=down_redis,
            mode="auto",
        )
        assert (ok3, backend3) == (False, "none")

    @pytest.mark.parametrize(
        (
            "mode",
            "kafka_result",
            "redis_fail",
            "expect_local",
            "expect_redis_calls",
            "expect_kafka_calls",
        ),
        [
            ("kafka", RuntimeError("kafka down"), None, True, 0, 1),
            ("redis_streams", RuntimeError("must not call"), None, False, 1, 0),
            ("auto", True, None, False, 0, 1),
            ("auto", RuntimeError("kafka down"), None, False, 1, 1),
            ("auto", RuntimeError("kafka down"), RuntimeError("redis down"), True, 0, 1),
        ],
    )
    def test_documents_upload_respects_queue_transport_modes(
        self,
        monkeypatch,
        mode,
        kafka_result,
        redis_fail,
        expect_local,
        expect_redis_calls,
        expect_kafka_calls,
    ):
        import json

        from app.core.config import settings
        from app.main import app

        jobs: list[KnowledgeProcessingJob] = []
        events: list[tuple[str, object]] = []
        local_calls: list[bool] = []
        fake_db = _make_upload_db(jobs, events)
        fake_redis = _FakeRedisStreamPublisher(fail_xadd=redis_fail)
        send_mock = (
            AsyncMock(side_effect=kafka_result)
            if isinstance(kafka_result, Exception)
            else AsyncMock(return_value=kafka_result)
        )

        async def _db():
            yield fake_db

        def _capture_task(coro):
            local_calls.append(True)
            coro.close()
            return MagicMock()

        monkeypatch.setattr(settings, "QUEUE_TRANSPORT", mode)
        monkeypatch.setattr("app.core.redis.get_redis", AsyncMock(return_value=fake_redis))
        app.dependency_overrides[get_db] = _db
        app.dependency_overrides[get_current_user] = _upload_user
        try:
            with (
                patch("app.api.v1.endpoints.documents.minio_client") as mock_minio,
                patch("app.api.v1.endpoints.documents.kafka_producer.send_message", send_mock),
                patch("app.api.v1.endpoints.documents.asyncio.create_task", _capture_task),
            ):
                mock_minio.stat_object.side_effect = Exception("not found")
                mock_minio.put_object = MagicMock()
                response = TestClient(app).post(
                    "/api/v1/documents/upload",
                    files={"file": ("test.pdf", io.BytesIO(b"%PDF-1.4 fake"), "application/pdf")},
                    data={"title": "DualQueue"},
                    headers={"Authorization": "Bearer test_token"},
                )
        finally:
            app.dependency_overrides.pop(get_db, None)
            app.dependency_overrides.pop(get_current_user, None)

        assert response.status_code == 201
        assert jobs and jobs[0].local_fallback is expect_local
        assert len(fake_redis.added) == expect_redis_calls
        assert send_mock.await_count == expect_kafka_calls
        assert bool(local_calls) is expect_local
        if not expect_local:
            assert ("commit", False) in events, (
                "local_fallback=False must be committed after broker enqueue"
            )
        if expect_redis_calls == 1:
            _stream, fields, maxlen, approximate = fake_redis.added[0]
            payload = json.loads(fields["payload"])
            assert payload["document_id"]
            assert payload["job_id"] == 42
            assert payload["action"] == "process"
            assert "parse_profile" in payload
            assert maxlen == settings.DOCUMENT_QUEUE_REDIS_MAXLEN
            assert approximate is True

    @pytest.mark.parametrize(
        (
            "mode",
            "kafka_result",
            "redis_fail",
            "expect_local",
            "expect_redis_calls",
            "expect_kafka_calls",
        ),
        [
            ("kafka", RuntimeError("kafka down"), None, True, 0, 1),
            ("redis_streams", RuntimeError("must not call"), None, False, 1, 0),
            ("auto", True, None, False, 0, 1),
            ("auto", RuntimeError("kafka down"), None, False, 1, 1),
            ("auto", RuntimeError("kafka down"), RuntimeError("redis down"), True, 0, 1),
        ],
    )
    def test_knowledge_rebuild_respects_queue_transport_modes(
        self,
        monkeypatch,
        mode,
        kafka_result,
        redis_fail,
        expect_local,
        expect_redis_calls,
        expect_kafka_calls,
    ):
        import json

        import app.api.v1.endpoints.knowledge as knowledge_mod
        from app.core.config import settings
        from app.models.document import DocumentStatus, DocumentType

        jobs: list[KnowledgeProcessingJob] = []
        commits: list[bool | None] = []
        local_calls: list[bool] = []
        doc = SimpleNamespace(
            id="doc-rebuild-1",
            organization_id=1,
            file_path="1/doc.pdf",
            filename="doc.pdf",
            title="Doc",
            file_type=DocumentType.PDF,
            status=DocumentStatus.INDEXED,
            index_progress=100,
        )

        class _RebuildDb:
            async def execute(self, *a, **k):
                res = MagicMock()
                res.scalar_one_or_none.return_value = doc
                res.scalars.return_value.first.return_value = doc
                res.rowcount = 1
                return res

            def add(self, obj):
                if isinstance(obj, KnowledgeProcessingJob):
                    if getattr(obj, "id", None) is None:
                        obj.id = 88
                    jobs.append(obj)

            async def flush(self):
                return None

            async def commit(self):
                commits.append(jobs[0].local_fallback if jobs else None)

            async def refresh(self, obj):
                if getattr(obj, "id", None) is None:
                    obj.id = 88

            async def rollback(self):
                return None

        fake_redis = _FakeRedisStreamPublisher(fail_xadd=redis_fail)
        send_mock = (
            AsyncMock(side_effect=kafka_result)
            if isinstance(kafka_result, Exception)
            else AsyncMock(return_value=kafka_result)
        )

        def _capture_task(coro):
            local_calls.append(True)
            coro.close()
            return MagicMock()

        monkeypatch.setattr(settings, "QUEUE_TRANSPORT", mode)
        monkeypatch.setattr("app.core.redis.get_redis", AsyncMock(return_value=fake_redis))
        monkeypatch.setattr("app.rag.cache.clear_all_for_org", AsyncMock())
        with (
            patch.object(knowledge_mod.kafka_producer, "send_message", send_mock),
            patch.object(knowledge_mod.asyncio, "create_task", _capture_task),
            patch(
                "app.api.v1.endpoints.knowledge.get_document_for_user",
                AsyncMock(return_value=doc),
            ),
            patch("app.api.v1.endpoints.knowledge.create_notification", AsyncMock()),
        ):
            result = asyncio.run(
                knowledge_mod.rebuild_document_knowledge(
                    document_id="doc-rebuild-1",
                    current_user=_upload_user(),
                    db=_RebuildDb(),
                )
            )

        assert result.success is True
        assert jobs and jobs[0].local_fallback is expect_local
        assert len(fake_redis.added) == expect_redis_calls
        assert send_mock.await_count == expect_kafka_calls
        assert bool(local_calls) is expect_local
        if not expect_local:
            assert False in commits, "rebuild must commit local_fallback=False after enqueue"
        if expect_redis_calls == 1:
            payload = json.loads(fake_redis.added[0][1]["payload"])
            assert payload["document_id"] == "doc-rebuild-1"
            assert payload["job_id"] == 88
            assert payload["action"] == "process"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("mode", "expect_starts"),
        [("kafka", 1), ("auto", 1), ("redis_streams", 0)],
    )
    async def test_lifespan_kafka_start_respects_queue_transport(
        self, monkeypatch, mode, expect_starts
    ):
        import app.agent.mcp.manager as mcp_mod
        import app.agent.mcp.store as mcp_store_mod
        import app.core.database as db_mod
        import app.dependencies as deps_mod
        import app.main as main_mod
        import app.services.local_processing as lp_mod
        import app.services.prompt_playground_service as pp_mod
        from app.core.config import settings
        from app.services.permission_service import permission_service

        kafka_start = AsyncMock()
        kafka_stop = AsyncMock()

        class _DummySessionCtx:
            async def __aenter__(self):
                return MagicMock()

            async def __aexit__(self, *args):
                return False

        monkeypatch.setattr(settings, "QUEUE_TRANSPORT", mode)
        monkeypatch.setattr(settings, "EMBEDDING_STARTUP_PROBE", False)
        monkeypatch.setattr(settings, "EMAIL_OUTBOX_DRAIN_ENABLED", False)
        monkeypatch.setattr(settings, "WORKSPACE_REAPER_ENABLED", False)
        monkeypatch.setattr(settings, "MCP_SERVER_ENABLED", False)
        monkeypatch.setattr(settings, "HOOKS_ENABLED", False)
        monkeypatch.setattr(settings, "ENABLE_DEMO_ACCOUNT", False)
        monkeypatch.setattr(lp_mod, "reconcile_local_jobs", AsyncMock(return_value=0))
        monkeypatch.setattr(pp_mod, "reconcile_interrupted_experiments", AsyncMock(return_value=0))
        monkeypatch.setattr(db_mod, "AsyncSessionLocal", lambda: _DummySessionCtx())
        monkeypatch.setattr(mcp_store_mod, "import_legacy_json", AsyncMock(return_value=False))
        monkeypatch.setattr(mcp_store_mod, "delete_audit_older_than", AsyncMock(return_value=0))
        monkeypatch.setattr(mcp_store_mod, "load_runtime_configs", AsyncMock(return_value=([], {})))
        monkeypatch.setattr(main_mod, "resolve_backend_port", lambda: 8000)
        monkeypatch.setattr(main_mod, "init_db", AsyncMock())
        monkeypatch.setattr(main_mod, "init_redis", AsyncMock())
        monkeypatch.setattr(main_mod, "init_elasticsearch", AsyncMock())
        monkeypatch.setattr(
            main_mod,
            "kafka_producer",
            SimpleNamespace(start=kafka_start, stop=kafka_stop),
        )
        monkeypatch.setattr(main_mod, "es_client", None)
        monkeypatch.setattr(main_mod, "close_redis", AsyncMock())
        monkeypatch.setattr(main_mod, "close_db", AsyncMock())
        monkeypatch.setattr(
            permission_service, "initialize_default_permissions_and_roles", AsyncMock()
        )
        monkeypatch.setattr(deps_mod, "wire_memory_embedding_provider", AsyncMock())
        monkeypatch.setattr(mcp_mod.mcp_manager, "initialize", AsyncMock())
        monkeypatch.setattr(mcp_mod.mcp_manager, "shutdown", AsyncMock())

        async with main_mod.lifespan(main_mod.app):
            pass

        assert kafka_start.await_count == expect_starts

    def test_describe_queue_transport_truthful_without_pinging_redis(self, monkeypatch):
        import app.core.redis as redis_mod
        from app.core.document_queue import describe_queue_transport

        ping_spy = AsyncMock(side_effect=AssertionError("describe must not ping redis"))
        monkeypatch.setattr(redis_mod, "redis_client", SimpleNamespace(ping=ping_spy))

        cases = [
            ("kafka", "healthy", "healthy", "kafka", False, False),
            ("kafka", "disabled", "healthy", "local_fallback", False, True),
            ("redis_streams", "disabled", "healthy", "redis_streams", False, False),
            ("redis_streams", "disabled", "degraded", "local_fallback", False, True),
            ("auto", "healthy", "degraded", "kafka", True, False),
            ("auto", "disabled", "healthy", "redis_streams", True, True),
            ("auto", "degraded", "degraded", "local_fallback", True, True),
        ]
        for mode, kafka_s, redis_s, expect_active, expect_fb, expect_deg in cases:
            info = describe_queue_transport(kafka_status=kafka_s, redis_status=redis_s, mode=mode)
            assert info == {
                "configured": mode,
                "active_backend": expect_active,
                "fallback_enabled": expect_fb,
                "degraded": expect_deg,
            }
        assert ping_spy.call_count == 0
        assert ping_spy.await_count == 0

    def test_health_endpoint_exposes_queue_transport_without_changing_services(self, monkeypatch):
        from app import bootstrap
        from app.core.config import settings
        from app.main import app

        services_stub = {
            "database": "healthy",
            "redis": "healthy",
            "elasticsearch": "healthy",
            "minio": "healthy",
            "kafka": "disabled",
            "knowledge_base": "healthy",
        }
        monkeypatch.setattr(settings, "QUEUE_TRANSPORT", "auto")
        monkeypatch.setattr(
            bootstrap, "_run_health_checks", AsyncMock(return_value=(services_stub, {}))
        )
        monkeypatch.setattr(
            bootstrap, "_citation_inventory_health", AsyncMock(return_value={"status": "unknown"})
        )

        resp = TestClient(app).get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["services"] == services_stub
        assert body["queue_transport"] == {
            "configured": "auto",
            "active_backend": "redis_streams",
            "fallback_enabled": True,
            "degraded": True,
        }

    def test_upload_and_rebuild_handle_publish_exception_without_unbound_transport(
        self, monkeypatch
    ):
        import app.api.v1.endpoints.knowledge as knowledge_mod
        from app.main import app
        from app.models.document import DocumentStatus, DocumentType

        jobs: list[KnowledgeProcessingJob] = []
        events: list[tuple[str, object]] = []
        local_calls: list[bool] = []
        fake_db = _make_upload_db(jobs, events)

        async def _db():
            yield fake_db

        def _capture_task(coro):
            local_calls.append(True)
            coro.close()
            return MagicMock()

        monkeypatch.setattr(
            "app.core.document_queue.publish_document_task",
            AsyncMock(side_effect=RuntimeError("unexpected publish crash")),
        )
        app.dependency_overrides[get_db] = _db
        app.dependency_overrides[get_current_user] = _upload_user
        try:
            with (
                patch("app.api.v1.endpoints.documents.minio_client") as mock_minio,
                patch("app.api.v1.endpoints.documents.asyncio.create_task", _capture_task),
            ):
                mock_minio.stat_object.side_effect = Exception("not found")
                mock_minio.put_object = MagicMock()
                resp = TestClient(app).post(
                    "/api/v1/documents/upload",
                    files={"file": ("test.pdf", io.BytesIO(b"%PDF-1.4 fake"), "application/pdf")},
                    data={"title": "Boom"},
                    headers={"Authorization": "Bearer test_token"},
                )
        finally:
            app.dependency_overrides.pop(get_db, None)
            app.dependency_overrides.pop(get_current_user, None)

        assert resp.status_code == 201
        assert resp.json()["success"] is True
        assert jobs and jobs[0].local_fallback is True
        assert local_calls == [True]

        doc = SimpleNamespace(
            id="doc-r-boom",
            organization_id=1,
            file_path="1/doc.pdf",
            filename="doc.pdf",
            title="Doc",
            file_type=DocumentType.PDF,
            status=DocumentStatus.INDEXED,
            index_progress=100,
        )
        rebuild_jobs: list[KnowledgeProcessingJob] = []
        rebuild_local: list[bool] = []

        class _RebuildDb:
            async def execute(self, *a, **k):
                res = MagicMock()
                res.scalar_one_or_none.return_value = doc
                res.scalars.return_value.first.return_value = doc
                res.rowcount = 1
                return res

            def add(self, obj):
                if isinstance(obj, KnowledgeProcessingJob):
                    if getattr(obj, "id", None) is None:
                        obj.id = 91
                    rebuild_jobs.append(obj)

            async def flush(self):
                return None

            async def commit(self):
                return None

            async def refresh(self, obj):
                if getattr(obj, "id", None) is None:
                    obj.id = 91

            async def rollback(self):
                return None

        def _capture_rebuild(coro):
            rebuild_local.append(True)
            coro.close()
            return MagicMock()

        with (
            patch.object(knowledge_mod.asyncio, "create_task", _capture_rebuild),
            patch(
                "app.api.v1.endpoints.knowledge.get_document_for_user",
                AsyncMock(return_value=doc),
            ),
            patch("app.api.v1.endpoints.knowledge.create_notification", AsyncMock()),
        ):
            result = asyncio.run(
                knowledge_mod.rebuild_document_knowledge(
                    document_id="doc-r-boom",
                    current_user=_upload_user(),
                    db=_RebuildDb(),
                )
            )

        assert result.success is True
        assert rebuild_jobs and rebuild_jobs[0].local_fallback is True
        assert rebuild_local == [True]
