"""
DocMind 文档问答与合同核验平台 - API路由模块

issue #479：路由按 bundle 分组。``ROUTER_SPECS`` 是唯一的路由清单，
``build_router(bundles)`` 按 profile 声明的 bundle 集合挂载模块；
``api_router = build_router(ALL_BUNDLES)`` 保留为全量兼容导出（行为不变）。

``backend/scripts/check_doc_facts.py`` 的 ``endpoint_modules`` 派生口径优先
解析本文件的 ``ROUTER_SPECS`` 键（声明顺序），不再依赖 ``include_router``
调用数——新增/删除模块只改这一张表。

issue #499：``/agent/sessions/{id}/fork|lineage`` 兼容别名并入 agent bundle 的
同一挂载载体（``_agent_router_with_fork_compat``，前缀仍只有 ``/agent``），
别名 ``include_in_schema=False`` + 响应 ``Deprecation`` 头；它不是独立端点模块，
刻意不进 ``ROUTER_SPECS``。
"""

from fastapi import APIRouter

from app.api.v1.endpoints import (
    agent,
    answer_quality_eval,
    api_keys,
    artifacts,
    auth,
    chat,
    commands,
    curated_skills,
    demo,
    documents,
    eval_rubrics,
    evaluation,
    files,
    im_gateway,
    knowledge,
    knowledge_bases,
    knowledge_sources,
    llm_config,
    manuals,
    mcp,
    memory,
    monitoring,
    notifications,
    org_skills,
    organization_settings,
    organizations,
    prompt_playground,
    prompts,
    public_artifacts,
    public_kb,
    reviews,
    scheduled_tasks,
    sessions,
    skill_drafts,
    terminal,
    token_usage,
    user_settings,
    users,
    webhooks,
    workflow,
    workflow_hooks,
    workflow_triggers,
    workspaces,
)
from app.rpc.http import router as rpc_http_router

# 模块名 → (router, prefix, tags, bundle)。顺序尽量保持历史 include 顺序，
# 保证 OpenAPI 输出稳定。
ROUTER_SPECS: dict[str, tuple[APIRouter, str, list[str], str]] = {
    "auth": (auth.router, "/auth", ["认证"], "core"),
    "users": (users.router, "/users", ["用户管理"], "core"),
    # issue #480：API Key 管理（core bundle，JWT 与 dm_ key 均可管理自己的 key）。
    "api_keys": (api_keys.router, "/api-keys", ["API Key"], "core"),
    "files": (files.router, "/files", ["文件管理"], "rag"),
    "documents": (documents.router, "/documents", ["文档管理(RAG)"], "rag"),
    "chat": (chat.router, "/chat", ["聊天"], "rag"),
    "knowledge": (knowledge.router, "/knowledge", ["知识库"], "rag"),
    # P2 多知识库实体 CRUD（与现有文档型 /knowledge 端点分开前缀）。
    "knowledge_bases": (
        knowledge_bases.router,
        "/knowledge-bases",
        ["知识库管理"],
        "rag",
    ),
    # 批次二十：URL/网站连接器（数据源 CRUD + 手动/定时增量同步）。
    "knowledge_sources": (
        knowledge_sources.router,
        "/knowledge-sources",
        ["数据源"],
        "rag",
    ),
    # 合同核验案件（Batch 2）：建案/列表/详情/证据选择；证据只读 parser 原文。
    "reviews": (reviews.router, "/reviews", ["合同核验"], "rag"),
    # Rubric 评测（评分表 + 不可变版本 + 判定/校准）：评的是**答案**是否满足
    # 用户可编辑的加权 yes/no 评分表，与 /knowledge/eval/*（检索 recall@k）
    # 是两套判定对象，刻意独立成模块、独立前缀。
    "eval_rubrics": (eval_rubrics.router, "/eval", ["Rubric 评测"], "rag"),
    # 答案质量评测历史（批次八）：复用 app.rag.evaluator 的固定维度连续分
    # 评委，把运行快照固化为可比较的历史；与 /eval/rubrics（用户可编辑
    # yes/no 评分表）和 /knowledge/eval（检索 recall@k）是三套判定对象。
    "answer_quality_eval": (
        answer_quality_eval.router,
        "/eval/answer-quality",
        ["答案质量评测"],
        "rag",
    ),
    # 批次七十三：通用评测平台（数据集 / 标注队列 / 在线采样 / A-B 实验）。
    # 与 /knowledge/eval（检索）、/eval/rubrics（评分表）、/eval/answer-quality
    # （三维分）是不同判定对象，独立前缀 /evaluation。
    "evaluation": (evaluation.router, "/evaluation", ["通用评测平台"], "rag"),
    "organizations": (organizations.router, "/organizations", ["组织管理"], "core"),
    # 批次十：评审门控的组织技能库（提议/审核/启用/回滚/归档）。
    "org_skills": (org_skills.router, "/org-skills", ["组织技能"], "agent"),
    # 批次六十：个人技能草稿（作者私有；提交 → 组织 pending 评审）。
    "skill_drafts": (skill_drafts.router, "/skill-drafts", ["个人技能草稿"], "agent"),
    "organization_settings": (
        organization_settings.router,
        "/organizations",
        ["组织设置"],
        "core",
    ),
    "monitoring": (monitoring.router, "/monitoring", ["系统监控"], "observability"),
    "notifications": (notifications.router, "/notifications", ["通知管理"], "core"),
    "prompts": (prompts.router, "/prompts", ["提示词管理"], "rag"),
    # 批次六十三：Prompt Playground（实验创建/后台运行/评分/对比/导出/提升）。
    "prompt_playground": (
        prompt_playground.router,
        "/prompt-playground",
        ["提示词实验"],
        "rag",
    ),
    "token_usage": (token_usage.router, "/token-usage", ["Token用量"], "agent"),
    "manuals": (manuals.router, "/manuals", ["操作手册"], "rag"),
    "workflow": (workflow.router, "/workflows", ["Agent工作流"], "agent"),
    # 批次七十二：工作流原生触发器（CRUD/启用/轮换/测试触发/运行历史）。
    "workflow_triggers": (
        workflow_triggers.router,
        "/workflows",
        ["工作流触发器"],
        "agent",
    ),
    # 批次七十二：签名 Webhook 公开入口（token 定位 + HMAC 验签，无 JWT）。
    "workflow_hooks": (workflow_hooks.router, "/workflow-hooks", ["工作流触发器"], "agent"),
    "llm_config": (llm_config.router, "/llm-config", ["智能Agent"], "agent"),
    "curated_skills": (curated_skills.router, "/curated-skills", ["智能Agent"], "agent"),
    "memory": (memory.router, "/memory", ["Agent记忆"], "rag"),
    "agent": (agent.router, "/agent", ["智能Agent"], "agent"),
    # 批次七：Agent 工件（版本化产出物）的创建/列表/详情/正文下载。
    "artifacts": (artifacts.router, "/artifacts", ["Agent工件"], "agent"),
    # 批次五十八：会话工作区（虚拟相对路径 + 认证代理下载 + 配额/TTL）。
    "workspaces": (workspaces.router, "/workspaces", ["会话工作区"], "agent"),
    # 批次九：工件只读分享的公开面（凭 token，无 JWT）。management 端点仍在
    # /artifacts/{id}/share；公开读取独立前缀 /public，语义上不属于登录用户 API。
    "public_artifacts": (public_artifacts.router, "/public", ["公开工件"], "agent"),
    # 批次十三：公开知识库只读检索。管理面（发布/轮换/撤销/白名单）仍属登录
    # 用户 API；公开面同挂 /public（与 public_artifacts 共存，路径再带 /kb）。
    "public_kb": (public_kb.router, "/kb-publications", ["公开知识库"], "rag"),
    "public_kb_public": (public_kb.public_router, "/public", ["公开知识库"], "rag"),
    # issue #477：容器持久终端（HTTP 会话管理 + 一次性票据 + PTY WebSocket）。
    "terminal": (terminal.router, "/terminal", ["终端"], "agent"),
    # issue #476：会话 fork / 谱系。与 /agent/sessions 共用同一批数据行与可见范围
    # （session_service），独立前缀是 issue 指定的 API 形态。
    "sessions": (sessions.router, "/sessions", ["会话分叉"], "agent"),
    "commands": (commands.router, "/commands", ["Agent命令"], "agent"),
    "mcp": (mcp.router, "/mcp", ["MCP"], "agent"),
    # issue #480：HTTP JSON-RPC（仅 web profile 的 agent bundle；端点内按
    # RPC_HTTP_ENABLED 门控，关闭时 404）。sdk profile 只提供 stdio，不跑 HTTP。
    "rpc": (rpc_http_router, "/rpc", ["JSON-RPC"], "agent"),
    "scheduled_tasks": (scheduled_tasks.router, "/scheduled-tasks", ["定时任务"], "agent"),
    "demo": (demo.router, "/demo", ["示例数据"], "agent"),
    "user_settings": (user_settings.router, "/user", ["用户设置"], "core"),
    # issue #478：入站 webhook + 规则管理。入站端点无需 JWT（HMAC 验签），
    # 管理端点 require_org_admin；归 agent bundle（投递最终跑 Agent 会话）。
    "webhooks": (webhooks.router, "/webhooks", ["Webhook"], "agent"),
    # 批次五十七：IM 网关（飞书/钉钉/Slack）。入站端点只认证 provider 签名 +
    # channel 绑定（无 JWT）；管理端点 require_org_admin；归 agent bundle。
    "im_gateway": (im_gateway.router, "/im", ["IM网关"], "agent"),
}

ALL_BUNDLES: list[str] = ["core", "rag", "agent", "observability"]


def _agent_router_with_fork_compat() -> APIRouter:
    """agent bundle 的挂载载体：``agent.router`` + fork 兼容别名共享 ``/agent``。

    issue #499：兼容别名最终 URL 必须是 ``/api/v1/agent/sessions/{id}/fork|lineage``。
    FastAPI ≥0.142 的 ``include_router`` 是惰性节点（每个调用一个），若把别名
    作为额外的 include 挂在 ``/agent/sessions``，会让挂载前缀/节点数超出
    ``ROUTER_SPECS``（issue #479 的结构断言）；这里把两者合成同一个载体，
    挂载前缀仍只有 ``/agent``，别名 ``include_in_schema=False`` 不进 OpenAPI。
    """
    combined = APIRouter()
    combined.include_router(agent.router)
    combined.include_router(sessions.compat_router)
    return combined


def build_router(bundles: list[str]) -> APIRouter:
    """按 bundle 集合挂载路由；未知 bundle 名抛 ``ValueError``。"""
    unknown = [name for name in bundles if name not in ALL_BUNDLES]
    if unknown:
        raise ValueError(f"未知 bundle: {', '.join(unknown)}（可选: {', '.join(ALL_BUNDLES)}）")
    selected = set(bundles)
    router = APIRouter()
    for name, (module_router, prefix, tags, bundle) in ROUTER_SPECS.items():
        if bundle not in selected:
            continue
        if name == "agent":
            module_router = _agent_router_with_fork_compat()
        router.include_router(module_router, prefix=prefix, tags=tags)
    return router


# 兼容导出：全量路由（现有 `from app.api.v1.router import api_router` 不变）。
api_router = build_router(ALL_BUNDLES)
