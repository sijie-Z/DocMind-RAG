"""批次七十七：ci-pass 必须汇聚 integration（此前缺失）。

审计：``integration`` 有 60 分钟超时，但不在 ``ci-pass.needs``/检查循环里，
红灯或超时不会阻止合并。变异点：从 needs 或循环中删除 integration → RED。
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]


def _workflow() -> dict:
    return yaml.safe_load((REPO_ROOT / ".github/workflows/ci-fast.yml").read_text(encoding="utf-8"))


def test_ci_pass_gates_integration_job():
    workflow = _workflow()
    integration = workflow["jobs"]["integration"]
    assert integration["timeout-minutes"] == 60
    gate = workflow["jobs"]["ci-pass"]
    assert "integration" in gate["needs"], "ci-pass 必须依赖 integration"
    script = "\n".join(step.get("run", "") for step in gate["steps"])
    assert "needs.integration.result" in script, "ci-pass 必须显式检查 integration 结果"
    # skipped 只允许 integration（develop-only 条件），其它 job 仍必须 success。
    assert 'if [ "$name" = "integration" ] && [ "$result" = "skipped" ]' in script
    assert 'if [ "$result" != "success" ]' in script


def test_integration_job_still_develop_scoped():
    workflow = _workflow()
    condition = workflow["jobs"]["integration"]["if"]
    assert "refs/heads/develop" in condition
    assert "base_ref == 'develop'" in condition
