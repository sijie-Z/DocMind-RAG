"""Liveness probe for the Agent Runtime worker (batch 53).

The worker does not listen on a port; it touches a heartbeat file once per
consume-loop iteration (idle iterations included).  Compose/Kubernetes run this
script as the healthcheck/probe:

- exit 0  -> heartbeat exists and is fresh
- exit 1  -> missing/stale heartbeat (or invalid configuration)

Environment:
- ``AGENT_WORKER_HEARTBEAT_FILE``: explicit path (empty = OS temp dir default)
- ``AGENT_WORKER_HEARTBEAT_MAX_AGE_SECONDS``: freshness window (default 60)
"""

from __future__ import annotations

import os
import tempfile
import time

DEFAULT_NAME = "docmind_agent_worker.heartbeat"


def heartbeat_path() -> str:
    configured = os.environ.get("AGENT_WORKER_HEARTBEAT_FILE", "").strip()
    if configured:
        return configured
    return os.path.join(tempfile.gettempdir(), DEFAULT_NAME)


def max_age_seconds() -> float:
    raw = os.environ.get("AGENT_WORKER_HEARTBEAT_MAX_AGE_SECONDS", "60").strip()
    try:
        value = float(raw)
    except ValueError:
        return 60.0
    return value if value > 0 else 60.0


def main() -> int:
    path = heartbeat_path()
    try:
        age = time.time() - os.path.getmtime(path)
    except OSError:
        print(f"agent worker heartbeat missing: {path}")
        return 1
    window = max_age_seconds()
    if age > window:
        print(f"agent worker heartbeat stale: {path} age={age:.1f}s window={window:.0f}s")
        return 1
    print(f"agent worker heartbeat ok: {path} age={age:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
