"""Batch 53 — runtime observability metrics are registered and safe.

The worker is not scraped directly; the metric families must exist on the API
registry (worker in-process counters share the same module) and the recording
helpers must never raise into the state machine.
"""

from __future__ import annotations

import pytest

from app.core import prometheus


def test_batch53_runtime_metrics_are_registered():
    real = prometheus._get_real()
    if real is None:
        pytest.skip("Prometheus metrics disabled in this environment")
    expected = {
        "AGENT_RUN_STATE_TOTAL",
        "AGENT_APPROVAL_WAIT_SECONDS",
        "AGENT_APPROVAL_RESUME_TOTAL",
        "AGENT_LEASE_EXPIRY_TOTAL",
        "AGENT_RECONCILE_TOTAL",
        "AGENT_WORKER_INFLIGHT_RUNS",
    }
    missing = expected - set(real)
    assert not missing, f"missing batch-53 metric families: {sorted(missing)}"


def test_batch53_metric_exports_and_recorders_are_total():
    for name in (
        "AGENT_RUN_STATE_TOTAL",
        "AGENT_APPROVAL_WAIT_SECONDS",
        "AGENT_APPROVAL_RESUME_TOTAL",
        "AGENT_LEASE_EXPIRY_TOTAL",
        "AGENT_RECONCILE_TOTAL",
        "AGENT_WORKER_INFLIGHT_RUNS",
    ):
        assert hasattr(prometheus, name), name

    from app.agent import checkpoint

    # These helpers are used on every decision/wait path; they must swallow a
    # metrics backend failure instead of breaking the state machine.
    checkpoint._record_run_state("waiting_approval")
    checkpoint._record_approval_wait({"requested_at": "not-a-number"})
    checkpoint._record_approval_resume(mode="queue", decision="approve")
