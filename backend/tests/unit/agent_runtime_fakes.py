"""Shared test doubles for the batch-48 Agent Runtime tests.

Not a test module (no ``test_`` prefix): imported by the runtime test files.

``FakeRedis`` implements only the commands the runtime uses, with real Redis
Stream / consumer-group semantics for the paths under test (append-only ids,
``XREAD ">"`` delivery once, ``XACK``, MAXLEN trimming).  No external Redis is
required for unit tests; the live 127.0.0.1:6390 instance is only used by the
separate integration probe documented in the batch report.
"""

from __future__ import annotations

from typing import Any


def _id_tuple(entry_id: str) -> tuple[int, int]:
    if entry_id in ("0", "0-0"):
        return (0, 0)
    left, _, right = entry_id.partition("-")
    try:
        return int(left), int(right or 0)
    except ValueError:
        return (0, 0)


class FakeRedis:
    """Minimal async Redis double for runtime store tests."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.streams: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self.groups: dict[str, dict[str, Any]] = {}
        self.expires: dict[str, int] = {}
        self._clock = 1_700_000_000_000

    def __bool__(self) -> bool:  # noqa: D401 - mirror redis proxy truthiness
        return True

    # ── ids ──
    def _next_id(self) -> str:
        self._clock += 1
        return f"{self._clock}-0"

    # ── strings / counters ──
    async def set(
        self,
        key: str,
        value: Any,
        nx: bool = False,
        px: int | None = None,
        ex: int | None = None,
    ) -> bool | None:
        if nx and key in self.values:
            return None
        self.values[key] = str(value)
        if px is not None:
            self.expires[key] = int(px)
        elif ex is not None:
            self.expires[key] = int(ex)
        return True

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def delete(self, *keys: str) -> int:
        deleted = 0
        for key in keys:
            had = key in self.values or key in self.streams
            self.values.pop(key, None)
            self.streams.pop(key, None)
            self.expires.pop(key, None)
            deleted += 1 if had else 0
        return deleted

    async def setex(self, key: str, ttl: int, value: Any) -> bool:
        self.values[key] = str(value)
        self.expires[key] = int(ttl)
        return True

    async def incr(self, key: str) -> int:
        value = int(self.values.get(key, "0")) + 1
        self.values[key] = str(value)
        return value

    async def decr(self, key: str) -> int:
        value = int(self.values.get(key, "0")) - 1
        self.values[key] = str(value)
        return value

    async def pexpire(self, key: str, ttl: int) -> bool:
        if key in self.values or key in self.streams:
            self.expires[key] = int(ttl)
            return True
        return False

    async def expire(self, key: str, ttl: int) -> bool:
        if key in self.values or key in self.streams:
            self.expires[key] = int(ttl)
            return True
        return False

    async def exists(self, key: str) -> int:
        return 1 if key in self.values or key in self.streams else 0

    # ── Lua (compare-and-renew / compare-and-delete lease scripts) ──
    async def eval(self, script: str, numkeys: int, *args: Any) -> int:
        keys = args[:numkeys]
        argv = args[numkeys:]
        if "PEXPIRE" in script:
            key, token, ttl = keys[0], str(argv[0]), int(argv[1])
            if self.values.get(key) == token:
                self.expires[key] = ttl
                return 1
            return 0
        if "DEL" in script:
            key, token = keys[0], str(argv[0])
            if self.values.get(key) == token:
                self.values.pop(key, None)
                self.expires.pop(key, None)
                return 1
            return 0
        raise NotImplementedError(f"unexpected Lua script in fake: {script!r}")

    # ── streams ──
    async def xadd(
        self,
        name: str,
        fields: dict[str, Any],
        maxlen: int | None = None,
        approximate: bool = True,
        **kwargs: Any,
    ) -> str:
        entry_id = self._next_id()
        self.streams.setdefault(name, []).append(
            (entry_id, {str(k): str(v) for k, v in fields.items()})
        )
        if maxlen is not None:
            entries = self.streams[name]
            if len(entries) > maxlen:
                self.streams[name] = entries[-maxlen:]
        return entry_id

    async def xlen(self, name: str) -> int:
        return len(self.streams.get(name, []))

    async def xgroup_create(
        self, name: str, groupname: str, id: str = "0", mkstream: bool = False
    ) -> bool:
        if mkstream:
            self.streams.setdefault(name, [])
        groups = self.groups.setdefault(name, {})
        if groupname in groups:
            raise RuntimeError("BUSYGROUP Consumer Group name already exists")
        groups[groupname] = {"pending": {}, "delivered": set()}
        return True

    async def xreadgroup(
        self,
        groupname: str,
        consumername: str,
        streams: dict[str, str],
        count: int | None = None,
        block: int | None = None,
    ) -> list[Any] | None:
        out: list[Any] = []
        for name, cursor in streams.items():
            group = self.groups.get(name, {}).get(groupname)
            if group is None:
                raise RuntimeError("NOGROUP No such consumer group")
            entries = [
                (entry_id, fields)
                for entry_id, fields in self.streams.get(name, [])
                if cursor in (">", "0", "0-0")
                and entry_id not in group["delivered"]
                or (cursor not in (">", "0", "0-0") and _id_tuple(entry_id) > _id_tuple(cursor))
            ]
            if cursor == ">":
                entries = [
                    (entry_id, fields)
                    for entry_id, fields in entries
                    if entry_id not in group["delivered"]
                ]
            if count is not None:
                entries = entries[:count]
            if not entries:
                continue
            group["pending"].setdefault(consumername, {})
            for entry_id, fields in entries:
                group["pending"][consumername][entry_id] = fields
                group["delivered"].add(entry_id)
            out.append([name, entries])
        return out or None

    async def xack(self, name: str, groupname: str, *entry_ids: str) -> int:
        group = self.groups.get(name, {}).get(groupname)
        if group is None:
            return 0
        acked = 0
        for entry_id in entry_ids:
            for pending in group["pending"].values():
                if entry_id in pending:
                    pending.pop(entry_id, None)
                    acked += 1
        return acked

    async def xautoclaim(
        self,
        name: str,
        groupname: str,
        consumername: str,
        min_idle_time: int,
        start_id: str = "0-0",
        count: int | None = None,
        **kwargs: Any,
    ) -> list[Any]:
        # Reclaim is covered by the DB reconciliation path in unit tests; the
        # stream-level idle tracking is out of scope for this double.
        return ["0-0", [], []]

    async def xread(
        self,
        streams: dict[str, str],
        count: int | None = None,
        block: int | None = None,
    ) -> list[Any] | None:
        out: list[Any] = []
        for name, cursor in streams.items():
            entries = [
                (entry_id, fields)
                for entry_id, fields in self.streams.get(name, [])
                if _id_tuple(entry_id) > _id_tuple(cursor)
            ]
            if count is not None:
                entries = entries[:count]
            if entries:
                out.append([name, entries])
        return out or None

    async def xrange(
        self,
        name: str,
        min: str = "-",
        max: str = "+",
        count: int | None = None,
    ) -> list[tuple[str, dict[str, str]]]:
        entries = list(self.streams.get(name, []))
        if min not in ("-",):
            entries = [e for e in entries if _id_tuple(e[0]) >= _id_tuple(min)]
        if max not in ("+",):
            entries = [e for e in entries if _id_tuple(e[0]) <= _id_tuple(max)]
        if count is not None:
            entries = entries[:count]
        return entries

    async def xrevrange(
        self,
        name: str,
        max: str = "+",
        min: str = "-",
        count: int | None = None,
    ) -> list[tuple[str, dict[str, str]]]:
        entries = list(reversed(self.streams.get(name, [])))
        if max not in ("+",):
            entries = [e for e in entries if _id_tuple(e[0]) <= _id_tuple(max)]
        if min not in ("-",):
            entries = [e for e in entries if _id_tuple(e[0]) >= _id_tuple(min)]
        if count is not None:
            entries = entries[:count]
        return entries


async def install_runtime_fakes(monkeypatch, *, redis: FakeRedis | None = None):
    """Wire the fake Redis into every module that imported the client/proxy."""
    fake = redis or FakeRedis()
    from app.agent import checkpoint as checkpoint_module
    from app.agent.runtime import store as store_module

    monkeypatch.setattr(store_module, "redis_client", fake)
    monkeypatch.setattr(checkpoint_module, "redis_client", fake)
    return fake


async def make_runtime_db(monkeypatch, path):
    """Build an isolated sqlite DB and point every runtime writer at it.

    Returns ``(session_factory, engine)``; callers dispose the engine.
    """
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import app.models  # noqa: F401 — register all tables
    from app.agent import checkpoint as checkpoint_module
    from app.agent import service as service_module
    from app.agent import tool_ledger as tool_ledger_module
    from app.agent.runtime import claim as claim_module
    from app.agent.runtime import reconcile as reconcile_module
    from app.core.database import Base
    from app.worker import agent_worker as worker_module

    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(checkpoint_module, "AsyncSessionLocal", factory)
    monkeypatch.setattr(service_module, "AsyncSessionLocal", factory)
    monkeypatch.setattr(tool_ledger_module, "AsyncSessionLocal", factory)
    monkeypatch.setattr(claim_module, "AsyncSessionLocal", factory)
    monkeypatch.setattr(reconcile_module, "AsyncSessionLocal", factory)
    monkeypatch.setattr(worker_module, "AsyncSessionLocal", factory)
    return factory, engine
