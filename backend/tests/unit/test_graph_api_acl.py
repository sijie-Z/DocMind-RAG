"""批次五十四：图谱 API 的 ACL 接线与统计字段（不启真实 HTTP/DB）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.api.v1.endpoints import knowledge as knowledge_endpoint


@pytest.mark.asyncio
async def test_graph_stats_exposes_counts_and_last_build(monkeypatch):
    async def fake_require_org(user, db):
        return 1

    async def fake_analytics(org_id):
        assert org_id == 1
        return {
            "total_entities": 3,
            "total_relations": 2,
            "total_mentions": 5,
            "last_build_at": "2026-12-10T00:00:00",
            "type_distribution": {"PERSON": 1, "CONCEPT": 2},
            "entity_types": {"PERSON": "人物", "CONCEPT": "概念"},
        }

    monkeypatch.setattr(knowledge_endpoint, "require_organization", fake_require_org)
    from app.services.graph_rag_service import graph_rag_service

    monkeypatch.setattr(graph_rag_service, "get_analytics", fake_analytics)

    payload = await knowledge_endpoint.get_graph_rag_stats(
        current_user=SimpleNamespace(id=7, is_superuser=False), db=object()
    )
    assert payload["success"] is True
    data = payload["data"]
    assert data["total_entities"] == 3
    assert data["total_relations"] == 2
    assert data["total_mentions"] == 5
    assert data["last_build_at"] == "2026-12-10T00:00:00"


@pytest.mark.asyncio
async def test_graph_endpoint_applies_viewer_acl_and_returns_retrieval_path(monkeypatch):
    async def fake_require_org(user, db):
        return 1

    async def fake_blocked(db, organization_id, viewer_user_id):
        assert (organization_id, viewer_user_id) == (1, 7)
        return ["private-doc"]

    snapshot_calls: list[dict] = []
    explain_calls: list[dict] = []

    async def fake_snapshot(org_id, **kwargs):
        snapshot_calls.append({"org_id": org_id, **kwargs})
        return {
            "nodes": [{"id": "张伟", "type": "PERSON", "description": "", "occurrences": 1}],
            "edges": [],
            "analytics": {"total_entities": 1},
        }

    async def fake_explain(query, org_id, **kwargs):
        explain_calls.append({"query": query, "org_id": org_id, **kwargs})
        return {
            "enabled": False,
            "query_entities": ["张伟"],
            "seeds": [],
            "max_hops": 2,
            "visited_entities": 1,
            "evidence": [],
            "truncated": False,
        }

    monkeypatch.setattr(knowledge_endpoint, "require_organization", fake_require_org)
    monkeypatch.setattr("app.services.document_acl.get_blocked_document_ids", fake_blocked)
    from app.services.graph_rag_service import graph_rag_service

    monkeypatch.setattr(graph_rag_service, "get_graph_snapshot", fake_snapshot)
    monkeypatch.setattr(graph_rag_service, "explain_retrieval_path", fake_explain)

    payload = await knowledge_endpoint.get_knowledge_graph(
        query="张伟负责的项目",
        max_nodes=50,
        organization_id=1,
        current_user=SimpleNamespace(id=7, is_superuser=False),
        db=object(),
    )

    assert snapshot_calls[0]["blocked_document_ids"] == ["private-doc"]
    assert explain_calls[0]["blocked_document_ids"] == ["private-doc"]
    assert payload["nodes"][0]["id"] == "张伟"
    assert payload["retrieval_path"]["query_entities"] == ["张伟"]
