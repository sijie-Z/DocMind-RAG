"""Static harness checks for the real-stack E2E gate (batch 62).

These are deliberately text-level assertions so that deleting a load-bearing
assertion, guard or health-check step turns them RED even when the runtime
tests happen to pass. They complement, not replace, the Playwright suite.

Usage:
    python scripts/e2e/check_harness.py [--root REPO_ROOT]
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REQUIRED: dict[str, list[str]] = {
    "frontend/e2e-real/01-auth.spec.ts": [
        "persisted session auto-login",
        "storageState: MAIN_STATE",
        "unauthenticated protected route redirects to login",
    ],
    "frontend/e2e-real/03-chat.spec.ts": [
        'data-testid="chat-citation"',
        "data-document-id",
        'data-testid="stopped-notice"',
        'data-testid="interrupted-notice"',
        'data-testid="streaming-cursor"',
        "generation-loading",
    ],
    "frontend/e2e-real/04-workflow.spec.ts": [
        "overlaps(",
        "workflow-execution-version",
        "workflow-publish-current",
        "workflow-version-rollback-1",
    ],
    "frontend/e2e-real/05-agent-runs.spec.ts": [
        "agent-run-cost",
        "agent-run-timeline-section",
        "usage?.total_tokens",
    ],
    "frontend/e2e-real/06-approvals.spec.ts": [
        'data-testid="approval-approve"',
        'data-testid="approval-reject"',
        "status=approved",
        "status=rejected",
    ],
    "frontend/e2e-real/07-workspace-settings.spec.ts": [
        "workspace-upload-input",
        "workspace-preview-text",
        "workspace-delete-",
        "im-gateway-card",
        "mcp-page",
    ],
    "frontend/e2e-real/08-failures.spec.ts": [
        "service-unavailable-page",
        "ORG_TOKEN_QUOTA_EXCEEDED",
        "backend 500",
        "knowledge-retry",
        "knowledge-upload-task-error",
    ],
    "frontend/playwright.real.config.ts": [
        "forbidOnly",
        "video: 'retain-on-failure'",
        "trace: 'retain-on-failure'",
    ],
    "frontend/src/views/workflow/composables/useWorkflowEditor.ts": [
        "saveInFlight",
        "loadingWorkflow",
        "if (loadingWorkflow) return",
    ],
    "scripts/demo_health_check.py": [
        '"database", "redis", "elasticsearch", "minio"',
        "expected_alembic_head",
        "check_stream_chat",
        "check_demo_login",
        "check_kb_list",
    ],
    "scripts/e2e/seed_e2e.py": [
        'if not db_name.endswith("_e2e"):',
        "refusing to truncate non-E2E database",
        "role_permission_association",
        "delete_by_query",
    ],
}

FORBIDDEN = ["test.only", "describe.only", ".skip(", "test.skip"]

# 批次八十八：03-chat 的停止按钮用例必须靠状态同步（chat-stop/流式光标可见后
# 立即点击），禁止再引入固定 waitForTimeout —— 回答流可能在其之前结束，导致
# 停止按钮消失/点击落空或只命中「完成后最短可见窗口」而假性通过。
FORBIDDEN_CALL_PATTERNS: dict[str, list[str]] = {
    "frontend/e2e-real/03-chat.spec.ts": [r"\bwaitForTimeout\s*\("],
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check real-stack E2E harness invariants")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    args = parser.parse_args(argv)
    root = Path(args.root)
    failures: list[str] = []

    for rel_path, needles in REQUIRED.items():
        path = root / rel_path
        if not path.exists():
            failures.append(f"missing harness file: {rel_path}")
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for needle in needles:
            if needle not in text:
                failures.append(f"{rel_path}: missing load-bearing marker {needle!r}")

    e2e_dir = root / "frontend/e2e-real"
    if not e2e_dir.exists():
        failures.append("missing frontend/e2e-real directory")
    else:
        for path in e2e_dir.glob("*.ts"):
            text = path.read_text(encoding="utf-8", errors="replace")
            for marker in FORBIDDEN:
                if marker in text:
                    failures.append(
                        f"{path.relative_to(root)}: forbidden disabled-test marker {marker!r}"
                    )

    if failures:
        print("[FAIL] E2E harness invariants:")
        for failure in failures:
            print(f"  - {failure}")
        return 1

    for rel_path, patterns in FORBIDDEN_CALL_PATTERNS.items():
        path = root / rel_path
        if not path.exists():
            failures.append(f"missing harness file: {rel_path}")
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for pattern in patterns:
            if re.search(pattern, text):
                failures.append(f"{rel_path}: forbidden fixed-wait pattern {pattern!r}")

    if failures:
        print("[FAIL] E2E harness invariants:")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print(f"[PASS] E2E harness invariants ({len(REQUIRED)} files checked)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
