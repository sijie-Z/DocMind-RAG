"""End-to-end health checks for the one-click local demo stack.

Each check prints ``[PASS] step`` or ``[FAIL] step`` plus an actionable fix.
Exit code is non-zero on the first failure (no silent continue).

Usage (normally invoked by scripts/demo-up.ps1 / scripts/demo-up.sh):
    python scripts/demo_health_check.py \
        --base-url http://127.0.0.1:8010 \
        --database-url 'mysql+aiomysql://docmind:***@127.0.0.1:3308/docmind_demo' \
        --redis-host 127.0.0.1 --redis-port 6390 \
        --es-url http://127.0.0.1:9200 \
        --minio-endpoint 127.0.0.1:9000 \
        --minio-access-key *** --minio-secret-key *** --minio-bucket docmind-demo \
        --demo-username docmind_demo --demo-password *** \
        --alembic-dir backend/alembic/versions
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests


class CheckFailed(RuntimeError):
    def __init__(self, message: str, fix: str) -> None:
        super().__init__(message)
        self.fix = fix


def step(name: str, fn: Callable[[], Any], fix: str) -> Any:
    try:
        result = fn()
    except CheckFailed as exc:
        print(f"[FAIL] {name}: {exc}")
        print(f"       fix: {exc.fix or fix}")
        raise SystemExit(1)
    except Exception as exc:  # noqa: BLE001 - diagnostics are the point
        print(f"[FAIL] {name}: {type(exc).__name__}: {exc}")
        print(f"       fix: {fix}")
        raise SystemExit(1)
    print(f"[PASS] {name}")
    return result


def wait_http(url: str, timeout: float = 60.0) -> requests.Response:
    deadline = time.time() + timeout
    last: Exception | None = None
    while time.time() < deadline:
        try:
            resp = requests.get(url, timeout=5)
            if resp.status_code < 500:
                return resp
        except requests.RequestException as exc:
            last = exc
        time.sleep(1)
    raise CheckFailed(
        f"no response from {url} after {timeout:.0f}s", f"last error: {last}"
    )


def check_health(base: str) -> dict[str, Any]:
    resp = wait_http(f"{base}/health", timeout=120)
    if resp.status_code != 200:
        raise CheckFailed(f"/health returned {resp.status_code}", "check backend logs")
    data = resp.json()
    services = data.get("services") or {}
    required = ("database", "redis", "elasticsearch", "minio")
    bad = {
        name: services.get(name) for name in required if services.get(name) != "healthy"
    }
    if bad:
        raise CheckFailed(
            f"services not healthy: {bad}",
            "docker compose ps; check container logs and the service ports in backend/.env",
        )
    if not data.get("ready"):
        raise CheckFailed("/health ready=false", "inspect /readyz and backend logs")
    return data


def expected_alembic_head(versions_dir: Path) -> str:
    revisions: set[str] = set()
    referenced: set[str] = set()
    for path in versions_dir.glob("*.py"):
        text = path.read_text(encoding="utf-8", errors="replace")
        rev = re.search(
            r'^revision(?::\s*str)?\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE
        )
        if not rev:
            continue
        revisions.add(rev.group(1))
        down = re.search(
            r"^down_revision(?::[^=]*)?\s*=\s*(?:\(\s*)?([^#\n]+)", text, re.MULTILINE
        )
        if down:
            for value in re.findall(r'["\']([^"\']+)["\']', down.group(1)):
                referenced.add(value)
    heads = revisions - referenced
    if len(heads) != 1:
        raise CheckFailed(
            f"expected exactly one alembic head, found {sorted(heads)}", ""
        )
    return heads.pop()


def check_migration(database_url: str, versions_dir: Path) -> str:
    expected = expected_alembic_head(versions_dir)
    try:
        from sqlalchemy import create_engine, text
    except ImportError as exc:  # pragma: no cover
        raise CheckFailed(
            f"sqlalchemy missing: {exc}", "install backend requirements"
        ) from exc
    sync_url = database_url.replace("+aiomysql", "+pymysql").replace(
        "+asyncmy", "+pymysql"
    )
    engine = create_engine(sync_url, pool_pre_ping=True)
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            row = conn.execute(
                text("SELECT version_num FROM alembic_version")
            ).fetchone()
    finally:
        engine.dispose()
    current = row[0] if row else None
    if current != expected:
        raise CheckFailed(
            f"database at {current!r}, code head is {expected!r}",
            "cd backend && alembic upgrade head",
        )
    return str(current)


def check_redis(host: str, port: int, password: str | None) -> None:
    try:
        import redis
    except ImportError as exc:  # pragma: no cover
        raise CheckFailed(
            f"redis package missing: {exc}", "install backend requirements"
        ) from exc
    client = redis.Redis(
        host=host, port=port, password=password or None, socket_connect_timeout=3
    )
    if not client.ping():
        raise CheckFailed("PING failed", "docker compose ps redis")


def check_es(url: str) -> str:
    resp = requests.get(url, timeout=5)
    if resp.status_code != 200:
        raise CheckFailed(f"HTTP {resp.status_code}", "docker compose ps elasticsearch")
    return str(resp.json().get("version", {}).get("number", "unknown"))


def check_minio(endpoint: str, access: str, secret: str, bucket: str) -> None:
    try:
        from minio import Minio
    except ImportError as exc:  # pragma: no cover
        raise CheckFailed(
            f"minio package missing: {exc}", "install backend requirements"
        ) from exc
    client = Minio(
        endpoint, access_key=access, secret_key=secret, secure=False, region=None
    )
    if not client.bucket_exists(bucket):
        raise CheckFailed(
            f"bucket {bucket!r} missing",
            "the first document upload creates it; otherwise create the bucket in MinIO console :9001",
        )


def check_demo_login(base: str, username: str, password: str) -> dict[str, Any]:
    resp = requests.post(
        f"{base}/api/v1/auth/login/json",
        json={"username": username, "password": password},
        timeout=15,
    )
    if resp.status_code != 200:
        raise CheckFailed(
            f"login HTTP {resp.status_code}: {resp.text[:160]}",
            "run the demo seed (scripts/demo-up.ps1) or check DEMO_PASSWORD in .scratch/demo-local/demo.env",
        )
    data = resp.json().get("data") or {}
    if not data.get("access_token"):
        raise CheckFailed(
            "login response has no access_token", "check backend auth logs"
        )
    return data


def check_kb_list(base: str, token: str) -> int:
    resp = requests.get(
        f"{base}/api/v1/knowledge/",
        headers={"Authorization": f"Bearer {token}"},
        timeout=15,
    )
    if resp.status_code != 200:
        raise CheckFailed(
            f"HTTP {resp.status_code}: {resp.text[:160]}", "check backend logs"
        )
    data = resp.json().get("data") or {}
    items = data.get("data") or data.get("items") or []
    if not items:
        raise CheckFailed(
            "knowledge list is empty",
            "wait for the demo seed/worker, or run deploy/demo/seed_demo.py manually",
        )
    return len(items)


def check_stream_chat(base: str, token: str) -> int:
    resp = requests.post(
        f"{base}/api/v1/chat/stream",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "text/event-stream",
        },
        json={"content": "合同付款条件是什么？", "payload": {}},
        stream=True,
        timeout=120,
    )
    if resp.status_code != 200:
        raise CheckFailed(
            f"HTTP {resp.status_code}: {resp.text[:160]}",
            "check DEEPSEEK/EMBEDDING provider and backend logs",
        )
    event = "message"
    chunks = 0
    sources = 0
    error: dict[str, Any] | None = None
    try:
        for raw in resp.iter_lines(decode_unicode=True):
            if raw is None:
                continue
            line = raw.strip()
            if not line:
                continue
            if line.startswith("event:"):
                event = line[len("event:") :].strip()
            elif line.startswith("data:"):
                try:
                    data = json.loads(line[len("data:") :].strip())
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict) and data.get("sources"):
                    sources = max(sources, len(data["sources"]))
                if event == "chunk":
                    chunks += 1
                elif event == "error":
                    error = data
                    break
                elif event == "message":
                    break
    finally:
        resp.close()
    if error:
        raise CheckFailed(
            f"stream error {error.get('code')}: {error.get('content')}",
            "check provider connectivity and backend logs",
        )
    if chunks == 0:
        raise CheckFailed("no chunk events received", "check provider and chat logs")
    if sources == 0:
        raise CheckFailed(
            "answer streamed but no citation sources",
            "worker indexing may be incomplete; check /knowledge/ and /health knowledge_base",
        )
    return chunks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DocMind demo health checks")
    parser.add_argument("--base-url", default="http://127.0.0.1:8010")
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--redis-host", default="127.0.0.1")
    parser.add_argument("--redis-port", type=int, default=6390)
    parser.add_argument("--redis-password", default="")
    parser.add_argument("--es-url", default="http://127.0.0.1:9200")
    parser.add_argument("--minio-endpoint", default="127.0.0.1:9000")
    parser.add_argument("--minio-access-key", default="")
    parser.add_argument("--minio-secret-key", default="")
    parser.add_argument("--minio-bucket", default="docmind-demo")
    parser.add_argument("--demo-username", default="docmind_demo")
    parser.add_argument("--demo-password", required=True)
    parser.add_argument("--alembic-dir", default="backend/alembic/versions")
    parser.add_argument("--skip-chat", action="store_true")
    args = parser.parse_args(argv)

    base = args.base_url.rstrip("/")
    health = step(
        "/health (DB/Redis/ES/MinIO healthy, ready=true)",
        lambda: check_health(base),
        "docker compose ps; inspect backend log",
    )
    index = (health.get("knowledge_base") or {}).get("index_name")
    step(
        f"migration head ({args.alembic_dir})",
        lambda: check_migration(args.database_url, Path(args.alembic_dir)),
        "cd backend && alembic upgrade head",
    )
    step(
        "Redis PING",
        lambda: check_redis(
            args.redis_host, args.redis_port, args.redis_password or None
        ),
        "docker compose ps redis; check REDIS_PORT",
    )
    step(
        f"Elasticsearch ({args.es_url})",
        lambda: check_es(args.es_url),
        "docker compose ps elasticsearch; wait for yellow/green",
    )
    step(
        f"MinIO bucket {args.minio_bucket}",
        lambda: check_minio(
            args.minio_endpoint,
            args.minio_access_key,
            args.minio_secret_key,
            args.minio_bucket,
        ),
        "check MinIO creds/bucket; open http://127.0.0.1:9001",
    )
    login = step(
        f"demo login ({args.demo_username})",
        lambda: check_demo_login(base, args.demo_username, args.demo_password),
        "rerun seed or fix DEMO_PASSWORD",
    )
    token = login["access_token"]
    count = step(
        "knowledge list",
        lambda: check_kb_list(base, token),
        "run deploy/demo/seed_demo.py and wait for worker indexing",
    )
    if not args.skip_chat:
        chunks = step(
            "streaming chat + citation",
            lambda: check_stream_chat(base, token),
            "check provider connectivity, worker indexing, and backend logs",
        )
        print(f"[INFO] stream chunks={chunks}, knowledge docs={count}, index={index}")
    print("RESULT: all demo health checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
