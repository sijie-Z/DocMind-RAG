"""批次七十七：ci-pass 必须汇聚 integration，且 ADR-009 解耦后不丢覆盖。

审计：``integration`` 超时已由 60 分钟收紧为 30 分钟（ADR-009 解耦，不再在
integration 内重跑 8,100+ 快速测试），必须仍在 ``ci-pass.needs``/检查循环里，
且仅 ``integration`` 允许 ``skipped`` 豁免；同时必须在单个 ``pytest`` 进程内
依次执行 ``tests/integration/``（含 issue #161 实际回归守护
``test_alembic_env_logging.py``）、依赖真实 MySQL ``information_schema`` 的
``tests/api/test_api_surface_no_5xx.py``（issue #169），以及两个日志共存守护
单测（``test_init_db_create_all_gating.py`` / ``test_schema_guard.py``；两者自带
局部 logger 收集器以抵抗 ``fileConfig`` 副作用）。
"""

from __future__ import annotations

import shlex
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]

EXPECTED_INTEGRATION_TARGETS = [
    "tests/integration",
    "tests/api/test_api_surface_no_5xx.py",
    "tests/unit/test_init_db_create_all_gating.py",
    "tests/unit/test_schema_guard.py",
]

_SAFE_PYTEST_VALUE_FLAGS = frozenset({"--tb", "--cov", "--cov-report"})
_SAFE_PYTEST_BOOL_FLAGS = frozenset({"-v", "-vv", "-q", "-s", "--no-header"})


def _workflow() -> dict:
    return yaml.safe_load((REPO_ROOT / ".github/workflows/ci-fast.yml").read_text(encoding="utf-8"))


def _active_shell_lines(script: str) -> list[str]:
    return [
        line.strip()
        for line in script.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def _extract_pytest_invocations(steps: list[dict]) -> list[tuple[dict, list[str]]]:
    invocations: list[tuple[dict, list[str]]] = []
    for step in steps:
        run = step.get("run") or ""
        for line in _active_shell_lines(run):
            lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|")
            lexer.whitespace_split = True
            lexer.commenters = "#"
            tokens = list(lexer)
            segments: list[list[str]] = []
            current: list[str] = []
            for tok in tokens:
                if tok in {";", "&&", "||", "|"}:
                    if current:
                        segments.append(current)
                        current = []
                else:
                    current.append(tok)
            if current:
                segments.append(current)
            for idx, cmd in enumerate(segments):
                is_pytest = cmd[0] == "pytest" or cmd[0].endswith("/pytest")
                is_mod_pytest = (
                    len(cmd) >= 3
                    and cmd[0] in {"python", "python3"}
                    and cmd[1:3] == ["-m", "pytest"]
                )
                if not (is_pytest or is_mod_pytest):
                    continue
                # 拒绝 `|| true` 等吞掉退出码的尾接逻辑。
                trailing = segments[idx + 1 :]
                assert not any(t[0] == "true" for t in trailing if t), (
                    f"pytest 命令不得吞掉失败退出码: {line!r}"
                )
                args = cmd[3:] if is_mod_pytest else cmd[1:]
                invocations.append((step, args))
    return invocations


def extract_integration_pytest_targets(job: dict) -> list[str]:
    """返回 integration job 唯一 pytest 调用的规范化目标路径（拒绝危险选项）。"""
    invocations = _extract_pytest_invocations(job["steps"])
    assert len(invocations) == 1, (
        f"integration job 必须且只能有一个 pytest 调用，实际为 {len(invocations)} 个"
    )
    step, args = invocations[0]
    assert step.get("working-directory") == "backend", (
        "pytest 步骤必须设置 working-directory: backend"
    )
    assert not step.get("continue-on-error"), "pytest 步骤不得设置 continue-on-error"
    step_if = str(step.get("if", "")).strip().lower()
    assert step_if not in {"false", "${{ false }}"}, "pytest 步骤不得被 if: false 禁用"

    targets: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok in _SAFE_PYTEST_BOOL_FLAGS:
            i += 1
            continue
        if "=" in tok and tok.split("=", 1)[0] in _SAFE_PYTEST_VALUE_FLAGS:
            i += 1
            continue
        if tok in _SAFE_PYTEST_VALUE_FLAGS:
            assert i + 1 < len(args), f"pytest 参数缺少值: {tok}"
            i += 2
            continue
        if tok.startswith("-"):
            raise AssertionError(f"integration pytest 出现未允许选项（可能裁剪覆盖或跳过）: {tok}")
        targets.append(tok.rstrip("/") or tok)
        i += 1
    return targets


def test_ci_pass_gates_integration_job():
    workflow = _workflow()
    integration = workflow["jobs"]["integration"]
    # ADR-009 解耦后不再在 integration 内重跑整套 8,100+ 快速测试，超时从 60 收紧为 30。
    assert integration["timeout-minutes"] == 30
    gate = workflow["jobs"]["ci-pass"]
    assert "integration" in gate["needs"], "ci-pass 必须依赖 integration"
    active_lines = _active_shell_lines("\n".join(step.get("run", "") for step in gate["steps"]))
    active_script = "\n".join(active_lines)
    assert '"integration=${{ needs.integration.result }}"' in active_script, (
        "ci-pass 必须显式检查未被注释的 integration 结果"
    )
    skipped_lines = [line for line in active_lines if "skipped" in line]
    assert skipped_lines == ['if [ "$name" = "integration" ] && [ "$result" = "skipped" ]; then'], (
        f"skipped 豁免只允许 integration，实际为: {skipped_lines}"
    )
    assert any(
        'if [ "$result" != "success" ]' in line and "failed=1" in line for line in active_lines
    ), "ci-pass 必须在非 success 时置 failed=1"


def test_integration_job_still_develop_scoped():
    workflow = _workflow()
    condition = workflow["jobs"]["integration"]["if"]
    assert "refs/heads/develop" in condition
    assert "base_ref == 'develop'" in condition


def test_integration_job_targets_and_same_process_order():
    workflow = _workflow()
    targets = extract_integration_pytest_targets(workflow["jobs"]["integration"])
    assert targets == EXPECTED_INTEGRATION_TARGETS
