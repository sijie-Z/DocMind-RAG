"""Batch 53 — execution-plane deployment manifests + worker health probe.

Static validation (no Docker/Kubernetes required):

- Compose has an ``agent-worker`` service on the same image, queue-mode env,
  MySQL/Redis/migrate dependencies, a heartbeat healthcheck, restart policy and
  resource limits — and the worker is NOT the API container.
- Kubernetes has a separate worker Deployment with queue mode, schema guard,
  exec readiness/liveness probes, graceful termination and replicas.
- The health script reports missing/stale/fresh heartbeats correctly.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import yaml

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PROJECT_ROOT = BACKEND_ROOT.parent


def _load_one(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _env_names(container: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in container.get("env") or []:
        if isinstance(item, dict) and item.get("name"):
            out[item["name"]] = str(item.get("value", ""))
    return out


def _service_env(service: dict) -> dict[str, str]:
    env = service.get("environment") or {}
    if isinstance(env, dict):
        return {str(k): str(v) for k, v in env.items()}
    out: dict[str, str] = {}
    for item in env:
        key, _, value = str(item).partition("=")
        out[key] = value
    return out


# ── Compose ────────────────────────────────────────────────────────────────


def test_compose_agent_worker_service_is_complete():
    compose = _load_one(BACKEND_ROOT / "docker-compose.yml")
    services = compose["services"]
    assert "agent-worker" in services, "compose must ship the execution-plane worker"
    worker = services["agent-worker"]

    assert worker["command"] == ["python", "start_agent_worker.py"]
    assert worker.get("build") == "."
    assert worker.get("restart") == "unless-stopped"
    assert "ports" not in worker and "volumes" not in worker

    env = _service_env(worker)
    assert env.get("AGENT_RUNTIME_MODE", "").startswith("${AGENT_RUNTIME_MODE")
    assert env.get("AGENT_WORKER_HEARTBEAT_FILE") == "/tmp/agent_worker.heartbeat"

    depends = worker["depends_on"]
    assert depends["migrate"]["condition"] == "service_completed_successfully"
    assert depends["mysql"]["condition"] == "service_healthy"
    assert depends["redis"]["condition"] == "service_healthy"

    healthcheck = worker["healthcheck"]
    assert healthcheck["test"] == ["CMD", "python", "scripts/check_agent_worker_health.py"]

    # Compose's stop grace must outlast the worker's in-flight grace (25s).
    assert worker.get("stop_grace_period") == "45s"

    resources = worker["deploy"]["resources"]
    assert resources["limits"]["cpus"]
    assert resources["limits"]["memory"]
    assert resources["reservations"]["cpus"]
    assert resources["reservations"]["memory"]


def test_compose_backend_shares_the_runtime_mode_switch():
    compose = _load_one(BACKEND_ROOT / "docker-compose.yml")
    backend_env = _service_env(compose["services"]["backend"])
    assert "AGENT_RUNTIME_MODE" in backend_env
    assert backend_env["AGENT_RUNTIME_MODE"] == "${AGENT_RUNTIME_MODE:-inline}"


# ── Kubernetes ─────────────────────────────────────────────────────────────


def test_k8s_agent_worker_deployment_is_separate_and_graceful():
    docs = [
        doc
        for doc in yaml.safe_load_all(
            (PROJECT_ROOT / "deploy" / "k8s" / "10-agent-worker-deployment.yaml").open(
                "r", encoding="utf-8"
            )
        )
        if doc
    ]
    deployments = [doc for doc in docs if doc.get("kind") == "Deployment"]
    assert len(deployments) == 1
    deploy = deployments[0]
    assert deploy["metadata"]["name"] == "docmind-agent-worker"
    assert deploy["metadata"]["namespace"] == "docmind"

    spec = deploy["spec"]
    assert int(spec["replicas"]) >= 1
    assert spec["strategy"]["rollingUpdate"]["maxUnavailable"] == 0
    assert int(spec["template"]["spec"]["terminationGracePeriodSeconds"]) >= 30

    pod = spec["template"]["spec"]
    init_names = [c["name"] for c in pod.get("initContainers") or []]
    assert "schema-check" in init_names

    containers = pod["containers"]
    assert len(containers) == 1
    container = containers[0]
    assert container["command"] == ["python", "start_agent_worker.py"]
    assert not container.get("ports"), "worker must not be exposed like the API"
    env = _env_names(container)
    assert env.get("AGENT_RUNTIME_MODE") == "queue"

    for probe_name in ("livenessProbe", "readinessProbe"):
        probe = container[probe_name]
        assert probe["exec"]["command"][-1] == "scripts/check_agent_worker_health.py"
        assert probe["periodSeconds"] >= 10

    assert container["resources"]["requests"]["memory"]
    assert container["resources"]["limits"]["memory"]


def test_k8s_configmap_enables_queue_mode_and_heartbeat():
    configmap = _load_one(PROJECT_ROOT / "deploy" / "k8s" / "01-configmap.yaml")
    data = configmap["data"]
    assert data["AGENT_RUNTIME_MODE"] == "queue"
    assert data["AGENT_WORKER_HEARTBEAT_FILE"] == "/tmp/agent_worker.heartbeat"
    assert int(data["AGENT_WORKER_HEARTBEAT_MAX_AGE_SECONDS"]) >= 10


def test_worker_health_script_reports_freshness(tmp_path):
    script = BACKEND_ROOT / "scripts" / "check_agent_worker_health.py"
    assert script.is_file()
    heartbeat = tmp_path / "agent_worker.heartbeat"
    env = os.environ.copy()
    env["AGENT_WORKER_HEARTBEAT_FILE"] = str(heartbeat)
    env["AGENT_WORKER_HEARTBEAT_MAX_AGE_SECONDS"] = "60"

    def run() -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(script)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    assert run().returncode == 1, "missing heartbeat must fail the probe"

    heartbeat.write_text("fresh\n", encoding="utf-8")
    assert run().returncode == 0

    old = time.time() - 120
    os.utime(heartbeat, (old, old))
    assert run().returncode == 1, "stale heartbeat must fail the probe"
