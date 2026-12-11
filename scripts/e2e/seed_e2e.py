"""Seed and clean the real-stack E2E fixture data for DocMind.

This script talks to the real API only (plus a guarded DB truncate for
cleanup). It never mocks DocMind endpoints. The LLM/embedding provider is the
deterministic local stub started by the harness.

Usage
-----
Seed:
    python scripts/e2e/seed_e2e.py \
        --base-url http://127.0.0.1:8010 \
        --frontend-origin http://127.0.0.1:5180 \
        --state-dir frontend/e2e-real/.state \
        --run-id batch62

Cleanup (safe only for a database whose name ends with ``_e2e``):
    python scripts/e2e/seed_e2e.py --cleanup \
        --database-url mysql+pymysql://.../docmind_e2e \
        --state-dir frontend/e2e-real/.state
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import requests


def _now_ms() -> int:
    return int(time.time() * 1000)


def _sse_events(resp: requests.Response) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    event = "message"
    for raw in resp.iter_lines(decode_unicode=True, chunk_size=1):
        if raw is None:
            continue
        line = raw.strip()
        if not line:
            continue
        if line.startswith("event:"):
            event = line[len("event:") :].strip()
        elif line.startswith("data:"):
            payload = line[len("data:") :].strip()
            try:
                data = json.loads(payload)
            except json.JSONDecodeError:
                data = {"raw": payload}
            events.append((event, data))
            if event in ("done", "error"):
                break
    return events


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"[seed] FAILED: {message}")


def health_check(session: requests.Session, base: str) -> dict[str, Any]:
    last: dict[str, Any] = {}
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            resp = session.get(f"{base}/health", timeout=10)
            if resp.status_code == 200:
                last = resp.json()
                services = last.get("services") or {}
                if services.get("database") == "healthy" and last.get("ready"):
                    return last
        except requests.RequestException:
            pass
        time.sleep(1)
    raise SystemExit(
        f"[seed] backend not ready: {json.dumps(last, ensure_ascii=False)[:500]}"
    )


def register(
    session: requests.Session, base: str, username: str, password: str
) -> dict[str, Any]:
    payload = {
        "username": username,
        "email": f"{username}@example.com",
        "password": password,
        "full_name": f"E2E {username}",
    }
    resp = session.post(f"{base}/api/v1/auth/register", json=payload, timeout=30)
    if resp.status_code == 200:
        return resp.json()["data"]
    login = session.post(
        f"{base}/api/v1/auth/login/json",
        json={"username": username, "password": password},
        timeout=30,
    )
    _check(
        login.status_code == 200,
        f"register/login failed for {username}: {login.text[:200]}",
    )
    return login.json()["data"]


def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/json"}


def upload_document(
    session: requests.Session,
    base: str,
    token: str,
    *,
    title: str,
    filename: str,
    text: str,
) -> str:
    resp = session.post(
        f"{base}/api/v1/documents/upload",
        headers={"Authorization": f"Bearer {token}"},
        files={"file": (filename, text.encode("utf-8"), "text/plain")},
        data={"title": title, "description": "DocMind E2E synthetic fixture"},
        timeout=60,
    )
    _check(
        resp.status_code == 201, f"upload failed: {resp.status_code} {resp.text[:300]}"
    )
    return resp.json()["data"]["id"]


def wait_indexed(
    session: requests.Session, base: str, token: str, doc_id: str, timeout: int = 180
) -> dict[str, Any]:
    deadline = time.time() + timeout
    last: dict[str, Any] = {}
    while time.time() < deadline:
        resp = session.get(
            f"{base}/api/v1/documents/{doc_id}",
            headers=auth_headers(token),
            timeout=30,
        )
        if resp.status_code == 200:
            last = resp.json().get("data") or {}
            if (
                last.get("status") == "indexed"
                and int(last.get("chunk_count") or 0) > 0
            ):
                return last
            if last.get("status") == "failed":
                raise SystemExit(
                    f"[seed] document indexing failed: {last.get('parse_error')}"
                )
        time.sleep(1.5)
    raise SystemExit(f"[seed] document {doc_id} not indexed in {timeout}s: {last}")


def create_session(session: requests.Session, base: str, token: str, title: str) -> str:
    resp = session.post(
        f"{base}/api/v1/agent/sessions",
        headers=auth_headers(token),
        json={"title": title},
        timeout=30,
    )
    _check(resp.status_code == 200, f"create agent session failed: {resp.text[:300]}")
    return resp.json()["data"]["id"]


def write_workspace_file(
    session: requests.Session,
    base: str,
    token: str,
    session_id: str,
    path: str,
    content: str,
) -> None:
    resp = session.post(
        f"{base}/api/v1/workspaces/{session_id}/files",
        headers=auth_headers(token),
        json={"path": path, "content": content, "mime_type": "text/plain"},
        timeout=30,
    )
    _check(resp.status_code in (200, 201), f"workspace write failed: {resp.text[:300]}")


def run_agent(
    session: requests.Session,
    base: str,
    token: str,
    query: str,
    *,
    session_id: str | None = None,
    approval_mode: str | None = None,
    timeout: int = 180,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "query": query,
        "enable_planning": True,
        "enable_reflection": False,
        "enable_memory": False,
        "enable_thinking": True,
    }
    if session_id:
        body["session_id"] = session_id
    if approval_mode:
        body["approval_mode"] = approval_mode
    resp = session.post(
        f"{base}/api/v1/agent/chat",
        headers={**auth_headers(token), "Accept": "text/event-stream"},
        json=body,
        stream=True,
        timeout=timeout,
    )
    _check(
        resp.status_code == 200,
        f"agent chat failed: {resp.status_code} {resp.text[:300]}",
    )
    events = _sse_events(resp)
    resp.close()
    result: dict[str, Any] = {"events": [e for e, _ in events]}
    for event, data in events:
        if isinstance(data, dict):
            if data.get("task_id"):
                result.setdefault("task_id", data["task_id"])
            if event == "approval_required":
                result["approval_required"] = data
            if event == "done":
                result["done"] = data
            if event == "error":
                result["error"] = data
    _check(bool(result.get("task_id")), f"agent run produced no task id: {result}")
    return result


def create_workflow(session: requests.Session, base: str, token: str, name: str) -> int:
    flow = {
        "nodes": [
            {
                "id": "input_1",
                "type": "input",
                "position": {"x": 120, "y": 160},
                "data": {"prompt": "E2E", "label": "输入"},
            },
            {
                "id": "transform_1",
                "type": "transform",
                "position": {"x": 360, "y": 160},
                "data": {
                    "transformType": "text_slice",
                    "inputSource": "last",
                    "startIndex": 0,
                    "endIndex": 20,
                    "label": "截取",
                },
            },
            {
                "id": "output_1",
                "type": "output",
                "position": {"x": 620, "y": 160},
                "data": {"label": "输出"},
            },
        ],
        "edges": [
            {"id": "e1", "source": "input_1", "target": "transform_1"},
            {"id": "e2", "source": "transform_1", "target": "output_1"},
        ],
    }
    resp = session.post(
        f"{base}/api/v1/workflows/",
        headers=auth_headers(token),
        json={"name": name, "description": "DocMind E2E workflow", "flow_data": flow},
        timeout=30,
    )
    _check(resp.status_code == 200, f"workflow create failed: {resp.text[:300]}")
    return int(resp.json()["data"]["id"])


def execute_workflow(
    session: requests.Session, base: str, token: str, workflow_id: int
) -> dict:
    resp = session.post(
        f"{base}/api/v1/workflows/{workflow_id}/execute",
        headers=auth_headers(token),
        params={"stream": "false"},
        json={"input_data": {"query": "E2E workflow execution"}},
        timeout=120,
    )
    _check(resp.status_code == 200, f"workflow execute failed: {resp.text[:300]}")
    return resp.json().get("data") or {}


def create_im_channel(
    session: requests.Session, base: str, token: str, name: str
) -> str | None:
    resp = session.post(
        f"{base}/api/v1/im/channels",
        headers=auth_headers(token),
        json={
            "provider": "slack",
            "name": name,
            "app_secret": "e2e-app-secret",
            "signing_secret": "e2e-signing-secret",
            "enabled": True,
        },
        timeout=30,
    )
    if resp.status_code in (200, 201):
        data = resp.json().get("data") or {}
        return str(data.get("id") or "") or None
    print(
        f"[seed] IM channel skipped ({resp.status_code}): {resp.text[:160]}",
        file=sys.stderr,
    )
    return None


def set_quota_zero(
    session: requests.Session, base: str, token: str, org_id: int
) -> None:
    resp = session.put(
        f"{base}/api/v1/organizations/{org_id}/settings",
        headers=auth_headers(token),
        json={"monthly_token_quota": 0},
        timeout=30,
    )
    _check(
        resp.status_code == 200,
        f"set quota failed: {resp.status_code} {resp.text[:300]}",
    )


def fetch_me(session: requests.Session, base: str, token: str) -> dict[str, Any]:
    resp = session.get(
        f"{base}/api/v1/users/me", headers=auth_headers(token), timeout=30
    )
    _check(resp.status_code == 200, f"users/me failed: {resp.text[:200]}")
    return resp.json()


def storage_state(
    origin: str, login_data: dict[str, Any], user_info: dict[str, Any]
) -> dict[str, Any]:
    expires = _now_ms() + int(login_data.get("expires_in") or 3600) * 1000
    values = {
        "docmind_token": login_data["access_token"],
        "docmind_token_expires": str(expires),
        "docmind_refresh_token": login_data.get("refresh_token") or "",
        "user_info": json.dumps(user_info, ensure_ascii=False),
        "language": "zh",
    }
    return {
        "cookies": [],
        "origins": [
            {
                "origin": origin,
                "localStorage": [
                    {"name": key, "value": value} for key, value in values.items()
                ],
            }
        ],
    }


def seed(args: argparse.Namespace) -> int:
    base = args.base_url.rstrip("/")
    origin = args.frontend_origin.rstrip("/")
    run_id = args.run_id or f"e2e_{uuid.uuid4().hex[:10]}"
    state_dir = Path(args.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    health = health_check(session, base)
    print(
        "[seed] health ready:",
        json.dumps(
            {
                "status": health.get("status"),
                "services": health.get("services"),
                "index": (health.get("knowledge_base") or {}).get("index_name"),
            },
            ensure_ascii=False,
        ),
    )

    main_username = f"e2e_main_{run_id}"
    quota_username = f"e2e_quota_{run_id}"
    # Fixture credential comes from the process environment; never persist it
    # (CodeQL: seed.json is a state artifact that must not store clear text).
    password = os.environ.get("E2E_PASSWORD", "").strip()
    if not password:
        raise SystemExit(
            "[seed] E2E_PASSWORD is required; the fixture password is never "
            "written to seed.json"
        )
    main_login = register(session, base, main_username, password)
    quota_login = register(session, base, quota_username, password)
    main_token = main_login["access_token"]
    quota_token = quota_login["access_token"]
    main_me = fetch_me(session, base, main_token)
    quota_me = fetch_me(session, base, quota_token)
    main_org = int(main_me["organization_id"])
    quota_org = int(quota_me["organization_id"])

    doc_text = (
        f"采购合同（DocMind E2E {run_id}）\n"
        "第3条 付款条件：甲方应在验收合格后30日内支付货款。\n"
        "第4条 验收：乙方交付后10个工作日内完成验收。\n"
        "第8条 预付款采购须单独审批，并由财务与法务复核。\n"
    )
    doc_id = upload_document(
        session,
        base,
        main_token,
        title=f"E2E-{run_id}-采购合同",
        filename=f"e2e-{run_id}-contract.txt",
        text=doc_text,
    )
    doc_detail = wait_indexed(session, base, main_token, doc_id)
    print(f"[seed] document indexed: {doc_id} chunks={doc_detail.get('chunk_count')}")

    agent_session_id = create_session(
        session, base, main_token, f"E2E workspace {run_id}"
    )
    workspace_path = f"e2e-{run_id}-notes.txt"
    write_workspace_file(
        session,
        base,
        main_token,
        agent_session_id,
        workspace_path,
        f"DocMind E2E workspace file {run_id}\n付款条件：验收合格后30日内支付。\n",
    )

    completed = run_agent(
        session,
        base,
        main_token,
        f"E2E_COMPLETED {run_id} 请简单介绍 DocMind",
        session_id=agent_session_id,
    )
    print(f"[seed] completed agent run: {completed.get('task_id')}")

    approvals = []
    for idx in (1, 2):
        run = run_agent(
            session,
            base,
            main_token,
            f"E2E_APPROVAL {run_id} #{idx} 请检索付款条件",
            session_id=agent_session_id,
            approval_mode="always",
        )
        approval = run.get("approval_required") or {}
        approvals.append(
            {
                "task_id": run["task_id"],
                "approval_id": approval.get("args_hash"),
                "tool_name": approval.get("tool_name"),
            }
        )
    print(f"[seed] pending approvals: {[a['task_id'] for a in approvals]}")

    workflow_id = create_workflow(session, base, main_token, f"E2E workflow {run_id}")
    execution = execute_workflow(session, base, main_token, workflow_id)
    print(
        f"[seed] workflow {workflow_id} executed version={execution.get('version_number')} "
        f"status={execution.get('status')}"
    )

    im_channel_id = create_im_channel(session, base, main_token, f"E2E IM {run_id}")

    set_quota_zero(session, base, quota_token, quota_org)

    main_state = storage_state(origin, main_login, main_me)
    quota_state = storage_state(origin, quota_login, quota_me)
    (state_dir / "main.storage.json").write_text(
        json.dumps(main_state, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (state_dir / "quota.storage.json").write_text(
        json.dumps(quota_state, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    seed_state = {
        "run_id": run_id,
        "base_url": base,
        "frontend_origin": origin,
        "main": {
            "username": main_username,
            "org_id": main_org,
            "user_id": main_me["id"],
            "token": main_token,
            "is_org_admin": main_me.get("is_org_admin"),
            "is_superuser": main_me.get("is_superuser"),
        },
        "quota": {
            "username": quota_username,
            "org_id": quota_org,
            "user_id": quota_me["id"],
        },
        "document": {
            "id": doc_id,
            "title": f"E2E-{run_id}-采购合同",
            "chunks": doc_detail.get("chunk_count"),
        },
        "agent_session_id": agent_session_id,
        "workspace_path": workspace_path,
        "completed_task_id": completed.get("task_id"),
        "approvals": approvals,
        "workflow_id": workflow_id,
        "workflow_execution": execution,
        "im_channel_id": im_channel_id,
        "created_at": time.time(),
        "llm_stub_url": args.llm_stub_url,
    }
    (state_dir / "seed.json").write_text(
        json.dumps(seed_state, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        json.dumps(
            {"ok": True, "state_dir": str(state_dir), "run_id": run_id},
            ensure_ascii=False,
        )
    )
    return 0


def cleanup(args: argparse.Namespace) -> int:
    """Best-effort external cleanup + guarded clearing of the dedicated E2E DB."""
    database_url = args.database_url or os.environ.get("DATABASE_URL") or ""
    match = re.search(r"/([A-Za-z0-9_\-]+)(?:\?|$)", database_url)
    db_name = match.group(1) if match else ""
    if not db_name.endswith("_e2e"):
        raise SystemExit(
            f"[cleanup] refusing to truncate non-E2E database {db_name!r} "
            "(name must end with _e2e)"
        )

    # ES cleanup: the index is dedicated to this E2E database (guard below).
    # Deleting every document avoids cross-run contamination when MySQL
    # TRUNCATE/DELETE resets ids and a new org reuses an old organization_id.
    es_url = (
        args.es_url or os.environ.get("E2E_ES_URL") or "http://127.0.0.1:9200"
    ).rstrip("/")
    index = (
        args.es_index
        or os.environ.get("ELASTICSEARCH_INDEX_NAME")
        or "docmind_knowledge_e2e"
    )
    if index.endswith("_e2e"):
        try:
            requests.post(
                f"{es_url}/{index}/_delete_by_query?refresh=true&conflicts=proceed",
                json={"query": {"match_all": {}}},
                timeout=30,
            )
        except requests.RequestException as exc:
            print(f"[cleanup] ES cleanup skipped for {index}: {exc}", file=sys.stderr)

    try:
        import importlib.util

        if importlib.util.find_spec("pymysql") is None:
            raise ImportError("pymysql is not installed")
        from sqlalchemy import create_engine, text
    except ImportError as exc:  # pragma: no cover - harness dependency
        raise SystemExit(f"[cleanup] missing dependency: {exc}") from exc

    sync_url = database_url.replace("+aiomysql", "+pymysql").replace(
        "+asyncmy", "+pymysql"
    )
    engine = create_engine(sync_url, pool_pre_ping=True)
    # Global RBAC catalogs are process-startup seeds shared by every org. Wiping
    # them makes the next registration lack document:upload until a backend
    # restart, so they are intentionally preserved (test users/associations are
    # still removed because user_organization_role_association is truncated).
    preserved = {
        "alembic_version",
        "permissions",
        "roles",
        "role_permission_association",
    }
    with engine.begin() as conn:
        conn.execute(text("SET FOREIGN_KEY_CHECKS=0"))
        tables = [
            row[0]
            for row in conn.execute(text("SHOW TABLES")).fetchall()
            if row[0] not in preserved
        ]
        # DELETE (not TRUNCATE) keeps AUTO_INCREMENT counters: reusing ids after
        # a truncate can collide with object/ES data that outlived the test.
        for table in tables:
            conn.execute(text(f"DELETE FROM `{table}`"))
        conn.execute(text("SET FOREIGN_KEY_CHECKS=1"))
    engine.dispose()
    print(
        f"[cleanup] cleared {len(tables)} tables in {db_name} "
        f"(preserved {', '.join(sorted(preserved))}); E2E ES docs removed"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DocMind real-stack E2E seed/cleanup")
    parser.add_argument(
        "--base-url", default=os.environ.get("E2E_API_URL", "http://127.0.0.1:8010")
    )
    parser.add_argument(
        "--frontend-origin",
        default=os.environ.get("E2E_FRONTEND_ORIGIN", "http://127.0.0.1:5180"),
    )
    parser.add_argument("--state-dir", default="frontend/e2e-real/.state")
    parser.add_argument("--run-id", default=os.environ.get("E2E_RUN_ID", ""))
    parser.add_argument(
        "--llm-stub-url",
        default=os.environ.get("E2E_LLM_STUB_URL", "http://127.0.0.1:8011"),
    )
    parser.add_argument("--cleanup", action="store_true")
    parser.add_argument("--database-url", default="")
    parser.add_argument("--es-url", default="")
    parser.add_argument("--es-index", default="")
    args = parser.parse_args(argv)
    if args.cleanup:
        return cleanup(args)
    return seed(args)


if __name__ == "__main__":
    sys.exit(main())
