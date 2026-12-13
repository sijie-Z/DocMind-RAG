"""批次七十二：Webhook token 不得进入 /metrics 路由标签（泄露 + 基数）。"""

from __future__ import annotations

from app.core.middleware import MetricsCollector


def test_workflow_hook_token_is_normalized_in_metrics_route():
    normalized = MetricsCollector._normalize_route_path(
        "/api/v1/workflow-hooks/wht_abcdefghijklmnopqrstuvwxyz0123456789"
    )
    assert normalized == "/api/v1/workflow-hooks/{token}"
    assert "wht_" not in normalized


def test_workflow_hook_normalization_keeps_existing_id_rules():
    assert (
        MetricsCollector._normalize_route_path("/api/v1/workflows/123/triggers/456")
        == "/api/v1/workflows/{id}/triggers/{id}"
    )
    # 非 hook 前缀不做 token 归一化（避免误伤普通资源名）。
    assert (
        MetricsCollector._normalize_route_path("/api/v1/workflow-hooks") == "/api/v1/workflow-hooks"
    )
