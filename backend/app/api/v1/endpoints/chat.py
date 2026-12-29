import asyncio
import contextlib
import json
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.api.v1.endpoints.openai_compat import register_openai_compat_routes
from app.core.config import settings
from app.core.database import AsyncSessionLocal, get_db
from app.core.error_mapping import (
    public_agent_event_content,
    public_diagnostic_content,
    public_exception_message,
    public_rag_error_content,
    resolve_request_id,
)
from app.core.log_safety import log_safe
from app.core.redis import redis_client
from app.core.security import (
    get_current_user,
    get_user_org_id,
    is_platform_admin_unbound,
    permission_required,
    require_organization,
    require_scope,
)
from app.core.sse import SSEStream, format_sse, keepalive_stream
from app.core.ws_auth import (
    WS_CLOSE_AUTH_FAILED,
    WS_REASON_USER_INVALID,
    authenticate_ws,
    close_ws,
    extract_ws_subprotocol,
    load_active_ws_user,
)
from app.exceptions import (
    AppError,
    AuthorizationError,
    NotFoundError,
    PayloadTooLargeError,
    QuotaExceededError,
    ValidationError,
)
from app.models.chat import (
    ChatMessage,
    ChatSession,
    ChatSessionStatus,
    DeletedChatSession,
    MessageType,
)
from app.models.document import Document
from app.models.rbac import PermissionType
from app.models.user import User
from app.rag.source_provenance import (
    LEGACY_UNVERIFIED,
    PARSER_ORIGINAL,
    original_text_of,
)
from app.schemas.chat import ChatSessionCreate, ChatShareCreate, ChatStreamRequest, FeedbackRequest
from app.services import eval_online_loop_service
from app.services.audit_service import audit_service
from app.services.chat_service import RAGEvent, run_rag_pipeline
from app.services.citation_state_service import enrich_message_sources, parse_message_meta
from app.services.document_preview import TEXT_PROVENANCE_MIXED
from app.services.llm_settings_service import cache_scope, resolve_for_user
from app.services.organization_settings_service import organization_settings_service
from app.services.rag_service import rag_service
from app.services.session_service import (
    SessionAccessScope,
    load_accessible_session,
    resolve_session_access_scope,
    resolve_session_scope,
    save_session_interaction,
    session_access_org_conditions,
    session_matches_scope,
    session_visibility_conditions,
)
from app.services.share_link_service import new_share_token, share_token_digest

router = APIRouter()
logger = logging.getLogger(__name__)

# H-04：/chat/parse-upload 的解析并发上限（每个解析任务占用独立线程池 worker
# 与内存；不限并发时多名成员可同时上传大文档把进程内存打满）。超过上限的
# 请求排队等待，不额外创建线程/子进程。
_PARSE_UPLOAD_CONCURRENCY = 2
_PARSE_UPLOAD_SEMAPHORE = asyncio.Semaphore(_PARSE_UPLOAD_CONCURRENCY)
# 单次解析的墙钟上限（秒）：卡死的畸形文件不得永久占住并发槽位。
_PARSE_UPLOAD_TIMEOUT_SECONDS = 300.0


# ── 批次五十九：RAGEvent → SSE/WS 载荷投影（单一入口，可单测）──────────────
# 降级/引用校验/流中断都必须以**结构化字段**下发；只要 content 或 debug_data
# 的原始错误正文混进帧里，就会出现「结构化面说降级、人读面泄露异常」的分裂。
# 纯函数、无 IO；WS 在此之上加 "type" 键。
def rag_warning_sse_payload(event: RAGEvent) -> dict[str, Any]:
    """warning 帧投影：固定 content + 可选结构化 degradation/citation 字段。"""
    payload: dict[str, Any] = {
        "content": event.content,
        "conversationId": event.conversation_id,
    }
    debug_data = event.debug_data if isinstance(event.debug_data, dict) else {}
    degradation = debug_data.get("degradation")
    if isinstance(degradation, dict) and degradation:
        payload["degradation"] = degradation
    citation_validation = debug_data.get("citation_validation")
    if isinstance(citation_validation, str) and citation_validation:
        payload["citationValidation"] = citation_validation
    if debug_data.get("best_effort"):
        payload["bestEffort"] = True
    return payload


def rag_error_sse_payload(event: RAGEvent) -> dict[str, Any]:
    """error 帧投影：白名单 content + 机器码 + 中断已产出字符数（无原始异常）。"""
    payload: dict[str, Any] = {"content": public_rag_error_content(event.content)}
    debug_data = event.debug_data if isinstance(event.debug_data, dict) else {}
    error_code = debug_data.get("error_code")
    if isinstance(error_code, str) and error_code:
        payload["code"] = error_code
    partial_chars = debug_data.get("partial_chars")
    if isinstance(partial_chars, int) and not isinstance(partial_chars, bool):
        payload["partial_chars"] = max(0, partial_chars)
    return payload


def _guard_enabled_from_env(value: str | None) -> bool:
    """解析 ``CHAT_DEEP_ANALYSIS_GUARD``：缺省/空串 = 开启（生产默认拒绝旧客户端）。

    关闭值仅接受 ``0/false/off/no``（大小写不敏感）——部署窗口期回滚用。
    注意：本开关读取**真实环境变量**（导入期求值，需重启）；不经过 pydantic
    ``.env`` 文件（与 #232 的配置口径有意区分：安全守卫只认显式环境变量）。
    """
    if value is None or not value.strip():
        return True
    return value.strip().lower() not in ("0", "false", "off", "no")


# issue #508（方案 B）：深度分析（Agent/PER）已迁至 /agent 工作台（审批/计划
# 审批/取消/回放 UI 完整）。旧客户端若仍发 useAgent=true，必须收到显式错误码
# DEEP_ANALYSIS_MOVED_TO_AGENT——既不静默跑「Chat 里没有审批 UI」的 Agent 链路，
# 也不静默降级成普通 RAG。默认开启；部署窗口期可用环境变量
# CHAT_DEEP_ANALYSIS_GUARD=false 临时放行旧链路（回滚阀，非长期配置）。
DEEP_ANALYSIS_GUARD_ENABLED = _guard_enabled_from_env(os.getenv("CHAT_DEEP_ANALYSIS_GUARD"))


def _extract_agent_sources(tool_result: str, sources: list[dict]) -> None:
    """Parse retrieval tool output and append document references to sources list.

    T4（来源伪造隔离）：检索工具的输出是结构化 JSON 信封——``sources`` 段承载
    来源元数据、``content`` 段承载正文。这里**只读 ``sources`` 段**，不再对整段
    输出跑逐行正则：修复前文档正文里构造一行 "[3] (0.99) 假.pdf" 即可伪造一张
    引用卡（documentId 为空，前端无从分辨）。

    兼容：旧纯文本格式（"[i] (score) filename" 行）保留一个 minor 版本的兜底
    解析，供滚动升级期间旧格式输出使用。DEPRECATED — 下一个 minor 移除。
    """
    from app.agent.core_tools import SEARCH_RESULTS_PAYLOAD_KIND
    from app.rag.source_provenance import provenance_of

    try:
        payload = json.loads(tool_result)
    except (TypeError, ValueError):
        payload = None
    if (
        isinstance(payload, dict)
        and payload.get("kind") == SEARCH_RESULTS_PAYLOAD_KIND
        and isinstance(payload.get("sources"), list)
    ):
        for item in payload["sources"]:
            if not isinstance(item, dict):
                continue
            filename = str(item.get("filename") or "").strip()
            if not filename:
                continue
            # Deduplicate by filename
            if not any(s.get("filename") == filename for s in sources):
                # issue #185：relevanceScore 只喂重排绝对分（可能为 None）；
                # 工具信封里的 score 是相对排序分，落到 rankScore。
                relevance = item.get("relevanceScore")
                score = item.get("score")
                sources.append(
                    {
                        "filename": filename,
                        "relevanceScore": float(relevance) if relevance is not None else None,
                        "rankScore": float(score) if score is not None else None,
                        "rank": len(sources) + 1,
                        "content": "",
                        "documentId": str(item.get("documentId") or ""),
                        "chunkId": str(item.get("chunkId") or ""),
                        "textProvenance": provenance_of(item),
                        # 批次 66：Agent 工具信封若携带稳定引用字段则原样透传；
                        # 缺字段时显式 verified=false，不冒充可核验引用。
                        **{
                            key: item[key]
                            for key in (
                                "documentVersion",
                                "pageNumber",
                                "clauseNo",
                                "startPos",
                                "endPos",
                                "parentChunkId",
                                "parentStartPos",
                                "parentEndPos",
                                "quote",
                                "quoteSha256",
                                "chunkSha256",
                                "documentProcessFingerprint",
                                "liveSourceStale",
                            )
                            if key in item
                        },
                        "stale": bool(item.get("stale", False)),
                        "verified": bool(item.get("verified", False)),
                    }
                )
        return

    # DEPRECATED（legacy plain-text tool output，保留一个 minor）：旧格式无法
    # 区分来源行与正文行（这正是 T4 的缺陷），仅作滚动升级期的兜底兼容。
    import re

    for match in re.finditer(r"^\[(\d+)\]\s+\(([\d.]+)\)\s+(.+?)$", tool_result, re.MULTILINE):
        score = float(match.group(2))
        filename = match.group(3).strip()
        # Deduplicate by filename
        if not any(s.get("filename") == filename for s in sources):
            # 旧格式的分数不可辨尺度：只作为相对排序分，不冒充相关度（#185）。
            sources.append(
                {
                    "filename": filename,
                    "relevanceScore": None,
                    "rankScore": score,
                    "rank": len(sources) + 1,
                    "content": "",
                    "documentId": "",
                    "chunkId": "",
                    "textProvenance": provenance_of({}),
                    # 批次 66：旧纯文本格式没有可核验身份，显式标记。
                    "quote": "",
                    "documentProcessFingerprint": None,
                    "stale": False,
                    "liveSourceStale": False,
                    "verified": False,
                }
            )


# ============================================================
# REST endpoints
# ============================================================


@router.post(
    "/messages/{message_id}/feedback", response_model=dict, dependencies=[Depends(get_current_user)]
)
async def update_message_feedback(
    message_id: str,
    body: FeedbackRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # W0-3 / T4 补漏：反馈是**写路径**——按 id 的消息访问必须与详情/删除
    # 同一 org 口径。多组织用户切到 B 组织后不得改写 A 组织会话里消息的
    # 反馈；历史 NULL 组织会话仍可反馈（属本人）。组织条件直接进 JOIN：
    # 跨组织消息视同「不存在」（404），绝不静默写入。
    scope = await resolve_session_access_scope(current_user, db)
    try:
        stmt = (
            select(ChatMessage)
            .join(ChatSession)
            .where(
                ChatMessage.id == message_id,
                ChatSession.user_id == current_user.id,
                *session_access_org_conditions(scope),
            )
        )
        message_obj = (await db.execute(stmt)).scalar_one_or_none()
        if not message_obj:
            raise NotFoundError("消息不存在或无权评价")
        message_obj.feedback = body.feedback
        if body.note is not None:
            message_obj.feedback_note = body.note
        await db.commit()
        return {"success": True, "message": "感谢您的反馈！"}
    except NotFoundError:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Update feedback error: {e}")
        raise ValidationError(f"操作失败: {str(e)}")


@router.delete(
    "/conversations/{conversation_id}/clear",
    response_model=dict,
    dependencies=[Depends(get_current_user)],
)
async def clear_conversation_messages(
    conversation_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # T4：按 id 访问与列表同一 org 口径（超管旁路 / 组织 + 历史 NULL）。
    scope = await resolve_session_access_scope(current_user, db)
    try:
        session = await load_accessible_session(db, conversation_id, current_user, scope)
        if not session:
            raise NotFoundError("会话不存在")
        # 与在途运行/保存串行化：先锁会话行，再删消息并推进清空水位。
        # 迟到保存看到 messages_cleared_at > 运行开始时间时不得追加旧问答。
        await db.execute(
            select(ChatSession).where(ChatSession.id == conversation_id).with_for_update()
        )
        delete_stmt = delete(ChatMessage).where(ChatMessage.session_id == conversation_id)
        await db.execute(delete_stmt)
        session.messages_cleared_at = datetime.now(UTC)
        await db.commit()
        return {"success": True, "message": "会话已清空"}
    except NotFoundError:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Clear conversation error: {e}")
        raise ValidationError(f"清空失败: {str(e)}")


@router.get("/conversations", response_model=dict, dependencies=[Depends(get_current_user)])
async def get_conversations(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: str | None = Query(None, max_length=100, description="按标题模糊过滤"),
    # 普通默认值即为查询参数；不用 Query(None)，否则直接调用（单测）会拿到
    # Query 对象而不是 None（issue #476 评审口径）。
    parent_session_id: str | None = None,
    # issue #496：读取会话列表需要 chat:read（JWT 用户无 api_key_scopes → 全量）。
    current_user: User = Depends(require_scope("chat:read")),
    db: AsyncSession = Depends(get_db),
):
    # B2 / D3：与 /agent/sessions 共用同一套 org + user 可见范围（A2 口径：
    # 非超管 fail-closed（无组织 403），超管保留旁路）。解析放在 try 之外——
    # AuthorizationError 必须原样 403，不能被下面的 `except Exception` 包装成 400。
    org_id = await resolve_session_scope(current_user, db)
    try:
        skip = (page - 1) * page_size
        conditions = session_visibility_conditions(current_user, org_id)
        # issue #476：列表支持按母会话过滤（前端谱系/分支视图）。
        if parent_session_id:
            conditions.append(ChatSession.parent_session_id == parent_session_id)
        # B30：前端搜索框一直发送 search 参数（A_sweep CONV-2 实测），端点此前
        # 未声明该参数、被 FastAPI 静默忽略 → 列表恒全量。对标题做大小写不敏感
        # LIKE；%/_/\ 转义防止通配注入（escape 字符为反斜杠）。max_length=100 校验。
        if search and search.strip():
            pattern = search.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            conditions.append(ChatSession.title.ilike(f"%{pattern}%", escape="\\"))

        total_query = select(func.count(ChatSession.id)).where(*conditions)
        total = (await db.execute(total_query)).scalar() or 0

        query = (
            select(ChatSession)
            .where(*conditions)
            .order_by(desc(ChatSession.updated_at))
            .offset(skip)
            .limit(page_size)
        )
        sessions = (await db.execute(query)).scalars().all()

        session_ids = [s.id for s in sessions]
        msg_counts: dict[str, int] = {}
        last_messages: dict[str, ChatMessage] = {}

        if session_ids:
            count_stmt = (
                select(ChatMessage.session_id, func.count(ChatMessage.id))
                .where(ChatMessage.session_id.in_(session_ids))
                .group_by(ChatMessage.session_id)
            )
            for sid, count in (await db.execute(count_stmt)).all():
                msg_counts[sid] = count

            subq = (
                select(
                    ChatMessage.session_id,
                    func.max(ChatMessage.created_at).label("max_created_at"),
                )
                .where(ChatMessage.session_id.in_(session_ids))
                .group_by(ChatMessage.session_id)
                .subquery()
            )
            last_msg_stmt = select(ChatMessage).join(
                subq,
                (ChatMessage.session_id == subq.c.session_id)
                & (ChatMessage.created_at == subq.c.max_created_at),
            )
            for msg in (await db.execute(last_msg_stmt)).scalars().all():
                last_messages[msg.session_id] = msg

        data = []
        for s in sessions:
            msg_count = msg_counts.get(s.id, 0)
            last_msg = last_messages.get(s.id)
            last_msg_content = "暂无消息"
            if last_msg:
                last_msg_content = (
                    last_msg.content[:50] + "..."
                    if len(last_msg.content) > 50
                    else last_msg.content
                )
            data.append(
                {
                    "id": s.id,
                    "title": s.title,
                    "uuid": s.id,
                    "isEdit": False,
                    "message_count": msg_count,
                    "last_message": last_msg_content,
                    "created_at": s.created_at.isoformat() if s.created_at else "",
                    "updated_at": s.updated_at.isoformat() if s.updated_at else "",
                    # issue #476：谱系字段（前端徽标 / 分支过滤）
                    "parent_session_id": s.parent_session_id,
                    "root_session_id": s.root_session_id or s.id,
                    "fork_point_message_id": s.fork_point_message_id,
                    "fork_reason": s.fork_reason,
                    "is_fork": s.parent_session_id is not None,
                    "is_seeded": bool(
                        isinstance(s.settings, dict)
                        and isinstance(s.settings.get("fork"), dict)
                        and s.settings["fork"].get("is_seeded")
                    ),
                }
            )

        return {
            "success": True,
            "message": "获取成功",
            "data": {"data": data, "total": total, "page": page, "page_size": page_size},
        }
    except Exception as e:
        logger.error(f"Get conversations error: {e}")
        raise ValidationError(f"获取失败: {str(e)}")


@router.post("/conversations", response_model=dict, dependencies=[Depends(get_current_user)])
async def create_conversation(
    data: ChatSessionCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        title = (data.title or "新的对话")[:80]
        conv_id = str(uuid.uuid4())
        new_session = ChatSession(
            id=conv_id,
            user_id=current_user.id,
            title=title,
            status=ChatSessionStatus.ACTIVE,
            # issue #476：根会话 = 自身（fork 子会话才指向最初会话）。
            root_session_id=conv_id,
            # T4：与按 id 访问/<agent/sessions> 同一有效组织口径（含 token
            # 组织回退），不用裸 organization_id——否则回退用户的新会话落
            # NULL，随后按「历史会话」规则对任意组织上下文可见。
            organization_id=get_user_org_id(current_user),
        )
        db.add(new_session)
        await db.commit()
        await db.refresh(new_session)

        return {
            "success": True,
            "message": "创建成功",
            "data": {
                "id": new_session.id,
                "title": new_session.title,
                "created_at": new_session.created_at.isoformat()
                if new_session.created_at
                else None,
                "updated_at": new_session.updated_at.isoformat()
                if new_session.updated_at
                else None,
                "message_count": 0,
            },
        }
    except Exception as e:
        logger.error(f"Create conversation error: {e}")
        raise ValidationError(f"创建失败: {str(e)}")


@router.put(
    "/conversations/{conversation_id}",
    response_model=dict,
    dependencies=[Depends(get_current_user)],
)
async def update_conversation(
    conversation_id: str,
    data: ChatSessionCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # T4：写路径——跨组织会话明确拒绝（404），不得静默更新。
    scope = await resolve_session_access_scope(current_user, db)
    try:
        session = await load_accessible_session(db, conversation_id, current_user, scope)
        if not session:
            raise NotFoundError("对话不存在")

        if data.title:
            session.title = data.title[:80]
        await db.commit()

        return {
            "success": True,
            "message": "更新成功",
            "data": {"id": session.id, "title": session.title},
        }
    except NotFoundError:
        raise
    except Exception as e:
        logger.error(f"Update conversation error: {e}")
        raise ValidationError(f"更新失败: {str(e)}")


@router.delete(
    "/conversations/{conversation_id}",
    response_model=dict,
    dependencies=[Depends(get_current_user)],
)
async def delete_conversation(
    conversation_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # T4：跨组织会话与不存在同样处理（404），不得删除他人组织的数据行。
    scope = await resolve_session_access_scope(current_user, db)
    try:
        session = await load_accessible_session(db, conversation_id, current_user, scope)
        if not session:
            raise NotFoundError("会话不存在或无权删除")
        # 与迟到保存串行化：先锁会话行；删除提交后保存侧会看到缺失行 + 墓碑。
        await db.execute(
            select(ChatSession).where(ChatSession.id == conversation_id).with_for_update()
        )
        # Delete messages first (FK constraint), then the session
        await db.execute(delete(ChatMessage).where(ChatMessage.session_id == conversation_id))
        await db.delete(session)
        # 墓碑与硬删除同事务：任何迟到的 finalize 都不得按原 id 复活会话。
        await db.execute(
            delete(DeletedChatSession).where(DeletedChatSession.session_id == conversation_id)
        )
        db.add(
            DeletedChatSession(
                session_id=conversation_id,
                user_id=session.user_id,
                organization_id=session.organization_id,
            )
        )
        # 批次五十八：会话删除钩子（同事务释放工作区配额；对象提交后清理）。
        workspace_cleanup = None
        if session.organization_id is not None:
            from app.services import workspace_service

            workspace_cleanup = await workspace_service.delete_session_workspace(
                db,
                organization_id=int(session.organization_id),
                session_id=conversation_id,
            )
        await db.commit()
        if workspace_cleanup and workspace_cleanup["file_ids"]:
            try:
                await workspace_service.purge_tombstones(db, file_ids=workspace_cleanup["file_ids"])
                await db.commit()
            except Exception:  # noqa: BLE001
                await db.rollback()
        return {"success": True, "message": "会话删除成功"}
    except NotFoundError:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Delete conversation error: {e}")
        raise ValidationError(f"删除失败: {str(e)}")


# ============================================================
# 会话只读分享链接（read-only snapshot）
#
# 取舍：公开端点只凭 token 授权，**超管也不绕过私有会话**——没有 token
# 就没有任何读取途径，包括超管；token 即完整权限，但权限范围被严格限制为
# 一次性的只读消息快照（无反馈、无文件、无 Agent、无原会话写入）。
# 原会话的管理始终走 require_scope + load_accessible_session；分享管理
# 则额外收紧为 session.user_id == current_user.id，超管同样需要是所有者。
# ============================================================

# 公开分享快照中检索来源的字段白名单（批次 66 扩为引用完整性 DTO）。
# 保留可核验引用所需的定位/页码/范围/quote/hash/stale；不携带完整正文、
# 文件名、内部分数以外的路径/组织/上传者信息。
_PUBLIC_SOURCE_FIELDS = frozenset(
    {
        "score",
        "rank",
        "relevanceScore",
        "rankScore",
        "documentId",
        "documentVersion",
        "chunkId",
        "pageNumber",
        "clauseNo",
        "startPos",
        "endPos",
        "parentChunkId",
        "parentStartPos",
        "parentEndPos",
        "quote",
        "quoteSha256",
        "chunkSha256",
        "documentProcessFingerprint",
        "stale",
        "liveSourceStale",
        "stale_reasons",
        "verified",
        "textProvenance",
        "cited",
    }
)


def _share_digest(token: str) -> str:
    """分享 token 的稳定摘要；不记录原文，避免日志/数据库泄露链接。

    批次八：算法抽到 ``share_link_service``，会话树分享端点复用同一实现，
    避免两套 token 摘要悄悄漂移。
    """
    return share_token_digest(token)


async def _load_owned_session(
    db: AsyncSession, conversation_id: str, current_user: User
) -> ChatSession:
    """严格按所有者 + **当前组织作用域**取会话：非所有者（含超管）一律 404。

    批次七十五 H-06：此前只校验 ``user_id``。成员离开组织/切换主组织后，
    详情端点已按组织作用域 404，但分享端点仍能把旧组织会话发布为永久匿名
    链接。分享管理必须复用详情端点的 ``resolve_session_access_scope`` +
    ``load_accessible_session`` 口径（历史 NULL 组织会话保留给本人）。
    """
    scope = await resolve_session_access_scope(current_user, db)
    session = await load_accessible_session(db, conversation_id, current_user, scope)
    if not session:
        raise NotFoundError("会话不存在或无权分享")
    return session


def _as_utc(value: datetime | None) -> datetime | None:
    """时间统一按 UTC 解释。

    SQLite / MySQL ``DATETIME`` 回读可能是 naive；若不归一，过期比较会因
    naive/aware 混用抛 TypeError，或按本地时区误判。
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _share_expires_at_iso(expires_at: datetime | None) -> str | None:
    normalized = _as_utc(expires_at)
    return normalized.isoformat() if normalized else None


def _share_is_expired(session: ChatSession, now: datetime) -> bool:
    """token 命中但已过期：公开端点与撤销/不存在同一 404，不泄露失效原因。"""
    expires_at = _as_utc(session.share_expires_at)
    return expires_at is not None and expires_at <= now


def _share_audit_detail(conversation_id: str, expires_at: datetime | None) -> str:
    """审计 detail：只含会话定位与过期时间；绝不落 token 原文/摘要。"""
    return json.dumps(
        {
            "conversation_id": conversation_id,
            "expires_at": _share_expires_at_iso(expires_at),
        },
        ensure_ascii=False,
        sort_keys=True,
    )


async def _audit_share_action(
    *,
    user_id: int,
    action: str,
    conversation_id: str,
    expires_at: datetime | None,
) -> None:
    """分享审计（best-effort）：失败只告警，不影响业务响应。"""
    try:
        await audit_service.log_activity(
            user_id=user_id,
            action=action,
            target_type="chat_session",
            target_id=conversation_id,
            detail=_share_audit_detail(conversation_id, expires_at),
        )
    except Exception as e:  # noqa: BLE001 — 审计是旁路，任何失败都不得反噬请求
        logger.warning(f"Audit conversation share action failed: {type(e).__name__}: {e}")


@router.post(
    "/conversations/{conversation_id}/share",
    response_model=dict,
    dependencies=[Depends(get_current_user)],
)
async def create_conversation_share(
    conversation_id: str,
    response: Response,
    body: ChatShareCreate | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """创建/轮换只读分享链接；原文 token 仅本次响应返回。

    批次十二：可选 ``expires_in_days``（1-90）；缺省/null = 永不过期，
    与批次十一及更早的旧链接语义一致。再次调用即轮换，过期时间随新链接重置。
    """
    session = await _load_owned_session(db, conversation_id, current_user)
    rotated = session.share_token_hash is not None
    now = datetime.now(UTC)
    expires_at = (
        now + timedelta(days=body.expires_in_days)
        if body is not None and body.expires_in_days is not None
        else None
    )
    token = new_share_token()
    session.share_token_hash = _share_digest(token)
    session.share_created_at = now
    session.share_expires_at = expires_at
    await db.commit()
    await _audit_share_action(
        user_id=current_user.id,
        action="rotate_conversation_share" if rotated else "share_conversation",
        conversation_id=session.id,
        expires_at=expires_at,
    )
    # token 属于凭证：响应不得被任何中间缓存留存。
    response.headers["Cache-Control"] = "no-store"
    return {
        "success": True,
        "message": "分享链接已创建",
        "data": {
            "token": token,
            "url": f"/share/{token}",
            "createdAt": now.isoformat(),
            "expiresAt": _share_expires_at_iso(expires_at),
        },
    }


@router.get(
    "/conversations/{conversation_id}/share",
    response_model=dict,
    dependencies=[Depends(get_current_user)],
)
async def get_conversation_share_status(
    conversation_id: str,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """查询本人会话的分享状态（不返回 token，token 仅在创建时给一次）。

    ``shared`` 表示 token 仍存在（含已过期）；``expired`` 由服务端时钟判定，
    前端不必依赖本机时钟。状态响应同样 ``no-store``。
    """
    session = await _load_owned_session(db, conversation_id, current_user)
    shared = session.share_token_hash is not None
    response.headers["Cache-Control"] = "no-store"
    return {
        "success": True,
        "message": "获取成功",
        "data": {
            "shared": shared,
            "createdAt": session.share_created_at.isoformat() if session.share_created_at else None,
            "expiresAt": _share_expires_at_iso(session.share_expires_at),
            "expired": bool(shared and _share_is_expired(session, datetime.now(UTC))),
        },
    }


@router.delete(
    "/conversations/{conversation_id}/share",
    response_model=dict,
    dependencies=[Depends(get_current_user)],
)
async def revoke_conversation_share(
    conversation_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """撤销分享；撤销后旧 token 立即失效（包括已打开的页面刷新时）。

    撤销必须同时清空 token/created/expires 三列：只清 token 会留下过期时间
    残值，后续状态查询可能把「已撤销」误报成「已过期」。
    """
    session = await _load_owned_session(db, conversation_id, current_user)
    session.share_token_hash = None
    session.share_created_at = None
    session.share_expires_at = None
    await db.commit()
    await _audit_share_action(
        user_id=current_user.id,
        action="revoke_conversation_share",
        conversation_id=session.id,
        expires_at=None,
    )
    return {"success": True, "message": "分享已撤销", "data": {"shared": False}}


@router.get(
    "/shares/{token}",
    response_model=dict,
)
async def get_shared_conversation(
    token: str,
    db: AsyncSession = Depends(get_db),
):
    """匿名只读快照。唯一入口是 token；不存在/已撤销/已过期/会话已删除均为 404。"""
    if not token or len(token) > 128:
        raise NotFoundError("分享链接不存在或已失效")
    # 只对摘要做等值查询，token 原文不进入 SQL 绑定参数以外的任何位置。
    session = (
        await db.execute(
            select(ChatSession).where(ChatSession.share_token_hash == _share_digest(token))
        )
    ).scalar_one_or_none()
    if not session:
        raise NotFoundError("分享链接不存在或已失效")
    # 变异点：删除本检查 → 过期链接仍返回 200，批次十二判别测试必须红。
    if _share_is_expired(session, datetime.now(UTC)):
        raise NotFoundError("分享链接不存在或已失效")

    messages = (
        (
            await db.execute(
                select(ChatMessage)
                .where(ChatMessage.session_id == session.id)
                .order_by(ChatMessage.seq.asc(), ChatMessage.created_at.asc())
            )
        )
        .scalars()
        .all()
    )

    snapshot = []
    for msg in messages:
        item = {
            "id": msg.id,
            "content": msg.content,
            "messageType": msg.message_type.value,
            "createdAt": msg.created_at.isoformat() if msg.created_at else "",
            # 只带已是消息自身的检索来源，且只保留无隐私的排序信号：
            # 生产者 meta_data.sources 含 filename / documentId / chunkId 与正文
            # 片段，必须按字段 allowlist 过滤后再给链接持有者。
            "sources": [],
        }
        if msg.meta_data and msg.message_type == MessageType.ASSISTANT:
            # 批次 79：dict 形状的 legacy meta_data 也必须解析；此前按 JSON
            # 字符串强解会静默丢掉整张来源卡。
            meta = parse_message_meta(msg.meta_data)
            if isinstance(meta.get("sources"), list):
                item["sources"] = [source for source in meta["sources"] if isinstance(source, dict)]
        snapshot.append(item)

    # 批次 66：对旧记录补 legacy 标记，并按当前 chunk hash/版本标记 stale；
    # 然后才应用公开字段白名单（不泄露完整正文/文件名/路径）。
    snapshot = await enrich_message_sources(db, snapshot)
    for item in snapshot:
        item["sources"] = [
            {k: v for k, v in source.items() if k in _PUBLIC_SOURCE_FIELDS}
            for source in item["sources"]
            if isinstance(source, dict)
        ]

    return {
        "success": True,
        "message": "获取成功",
        "data": {
            "id": session.id,
            "title": session.title,
            "messages": snapshot,
            "createdAt": session.created_at.isoformat() if session.created_at else "",
        },
    }


@router.post(
    "/conversations/{conversation_id}/unbind-docs",
    response_model=dict,
    dependencies=[Depends(get_current_user)],
)
async def unbind_conversation_docs(
    conversation_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # T4：跨组织会话明确拒绝（403），不得改写他人组织的会话设置。
    scope = await resolve_session_access_scope(current_user, db)
    try:
        session_obj = await load_accessible_session(db, conversation_id, current_user, scope)
        if not session_obj:
            raise AuthorizationError("无权访问该会话")
        settings_json = session_obj.settings or {}
        if not isinstance(settings_json, dict):
            settings_json = {}
        settings_json.pop("bound_document_ids", None)
        session_obj.settings = settings_json
        flag_modified(session_obj, "settings")
        await db.commit()
        return {"success": True, "message": "已清除会话文档绑定"}
    except (AuthorizationError, NotFoundError):
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Unbind docs error: {e}")
        raise ValidationError(f"操作失败: {str(e)}")


@router.get(
    "/conversations/{conversation_id}",
    response_model=dict,
    dependencies=[Depends(get_current_user)],
)
async def get_conversation(
    conversation_id: str,
    before_seq: int | None = Query(
        None, ge=1, description="keyset：只取 seq < before_seq 的更早消息"
    ),
    limit: int = Query(200, ge=1, le=500, description="本页消息上限（默认 200）"),
    # issue #496：按 id 读取会话同样需要 chat:read。
    current_user: User = Depends(require_scope("chat:read")),
    db: AsyncSession = Depends(get_db),
):
    # T4：按 id 读取与列表同一 org 口径。此处先按 id + user 取行，再区分
    # 「不存在」（保留既有软失败形状）与「跨组织」（显式 404，不得静默返回
    # 其他组织会话的内容）。
    # 批次七十七 P1：历史消息改为 keyset 分页（默认最近 200 条），不再无界
    # 全量加载；附件 ACL 每次请求只扫描一次，所有消息的 file_ids 合并查询。
    scope = await resolve_session_access_scope(current_user, db)
    try:
        stmt = select(ChatSession).where(
            ChatSession.id == conversation_id,
            ChatSession.user_id == current_user.id,
        )
        session = (await db.execute(stmt)).scalar_one_or_none()
        if not session:
            return {"success": False, "message": "无权访问"}
        if not session_matches_scope(session, scope):
            raise NotFoundError("会话不存在或无权访问")

        msg_stmt = select(ChatMessage).where(ChatMessage.session_id == conversation_id)
        if before_seq is not None:
            msg_stmt = msg_stmt.where(ChatMessage.seq < int(before_seq))
        # 先按 seq 倒序取最近一页（+1 判 has_more），返回前再按升序展示。
        msg_stmt = msg_stmt.order_by(ChatMessage.seq.desc(), ChatMessage.created_at.desc()).limit(
            int(limit) + 1
        )
        fetched = list((await db.execute(msg_stmt)).scalars().all())
        has_more = len(fetched) > int(limit)
        messages = fetched[: int(limit)]
        next_before_seq = (
            int(messages[-1].seq)
            if has_more and messages and messages[-1].seq is not None
            else None
        )
        messages.sort(key=lambda item: (int(item.seq or 0), str(item.created_at or "")))

        # 安全（T3）：历史附件回填只允许回读调用者**有效组织**内的文档。
        # effective org 经 require_organization 解析（非超管与列表端点同口径；
        # 无组织超管回源库中真实存在的组织，并兼容 token_organization_id）。
        # 无组织上下文时 fail closed：只跳过附件回填，不影响历史消息本身
        # （会话归属已由 user_id 校验）。
        try:
            effective_org_id: int | None = await require_organization(current_user, db)
        except AuthorizationError:
            effective_org_id = None
            logger.warning(
                "历史附件回填跳过：调用者无组织上下文（user=%s, conversation=%s）",
                current_user.id,
                log_safe(conversation_id),
            )

        # 先解析所有消息元数据并收集 file_ids，再一次性做 ACL/文档查询。
        parsed_messages: list[tuple[ChatMessage, Any]] = []
        all_file_ids: set[str] = set()
        for msg in messages:
            # 批次 79：同时接受已反序列化的 dict 与 JSON 字符串；字符串解析失败
            # 仍必须带堆栈留痕（不得把坏元数据静默降级）。
            meta: Any = None
            if msg.meta_data:
                if isinstance(msg.meta_data, dict):
                    meta = msg.meta_data
                else:
                    try:
                        meta = json.loads(msg.meta_data)
                    except Exception:
                        # 单条消息的脏元数据（非 JSON、file_ids 形状异常等）不得拖垮
                        # 整段历史 —— 保留逐消息隔离，但必须带堆栈留痕。
                        logger.exception(
                            "解析历史消息元数据失败（message=%s, conversation=%s），"
                            "该条消息的附件/来源降级为空",
                            log_safe(msg.id),
                            log_safe(conversation_id),
                        )
            parsed_messages.append((msg, meta))
            if (
                isinstance(meta, dict)
                and msg.message_type == MessageType.USER
                and "file_ids" in meta
            ):
                for fid in meta.get("file_ids") or []:
                    if fid:
                        all_file_ids.add(str(fid))

        blocked: set[str] = set()
        doc_map: dict[str, Document] = {}
        if all_file_ids and effective_org_id is not None:
            # issue #511：同组织内的私有文档文件名同样属于元数据，客户端自填
            # file_ids 不得借此回读他人私有文档。ACL 扫描每次请求只做一次。
            from app.services.document_acl import get_blocked_document_ids

            blocked = {
                str(doc_id)
                for doc_id in await get_blocked_document_ids(db, effective_org_id, current_user.id)
            }
            visible_ids = [fid for fid in all_file_ids if fid not in blocked]
            if visible_ids:
                docs_result = await db.execute(
                    select(Document).where(
                        Document.id.in_(visible_ids),
                        Document.organization_id == effective_org_id,
                    )
                )
                doc_map = {str(doc.id): doc for doc in docs_result.scalars().all()}

        formatted_messages = []
        for msg, meta in parsed_messages:
            msg_dict = {
                "id": msg.id,
                "content": msg.content,
                "messageType": msg.message_type.value,
                "createdAt": msg.created_at.isoformat() if msg.created_at else "",
                "sources": [],
                "feedback": msg.feedback,
                "feedbackNote": msg.feedback_note,
            }
            if isinstance(meta, dict):
                if msg.message_type == MessageType.USER and "file_ids" in meta:
                    files_info = []
                    for fid in meta.get("file_ids") or []:
                        doc = doc_map.get(str(fid))
                        if doc:
                            files_info.append(
                                {
                                    "id": str(doc.id),
                                    "name": doc.filename,
                                    "status": "done",
                                }
                            )
                    msg_dict["files"] = files_info
                elif msg.message_type == MessageType.ASSISTANT:
                    if "sources" in meta:
                        msg_dict["sources"] = meta["sources"]
                    if "is_cached" in meta:
                        msg_dict["isCached"] = meta["is_cached"]
                    if isinstance(meta.get("claim_grounding"), dict):
                        msg_dict["claimGrounding"] = meta["claim_grounding"]
            formatted_messages.append(msg_dict)

        # 批次 66：历史引用按当前 chunk hash/版本标注 stale；旧记录显式
        # legacy_unverified，绝不把旧文本静默当成当前证据。
        formatted_messages = await enrich_message_sources(db, formatted_messages)

        fork_meta = session.settings.get("fork") if isinstance(session.settings, dict) else None
        if not isinstance(fork_meta, dict):
            fork_meta = {}
        return {
            "success": True,
            "message": "获取成功",
            "data": {
                "id": session.id,
                "title": session.title,
                "messages": formatted_messages,
                # 批次七十七：keyset 分页元数据。has_more=true 时用
                # next_before_seq 作为下一次请求的 before_seq 拉取更早消息。
                "has_more": has_more,
                "next_before_seq": next_before_seq,
                "page_size": int(limit),
                # 文档绑定真值存于 ChatSession.settings（chat_service.bind_docs_to_session
                # 写 bound_document_ids、get_or_create_session 读回；B35）。此前会话响应
                # 不含 settings —— 前端 isBoundMode 恒 false，「仅文档模式」标签与解绑
                # 入口永不出现。此处如实下发（非 dict 时给 {}）。
                "settings": session.settings if isinstance(session.settings, dict) else {},
                # issue #476：谱系元数据（前端消息级分叉入口 / 谱系徽标）
                "parent_session_id": session.parent_session_id,
                "root_session_id": session.root_session_id or session.id,
                "fork_point_message_id": session.fork_point_message_id,
                "fork_reason": session.fork_reason,
                "is_fork": session.parent_session_id is not None,
                "is_seeded": bool(fork_meta.get("is_seeded")),
                "created_at": session.created_at.isoformat() if session.created_at else "",
                "updated_at": session.updated_at.isoformat() if session.updated_at else "",
            },
        }
    except NotFoundError:
        # T4：跨组织访问显式 404，不得被下面的宽 except 吞成 200 软失败。
        raise
    except Exception as e:
        # T3：此前这里静默返回失败文案、服务端零留痕。补上堆栈日志，
        # 避免端点级的编程错误再次无声无息。
        logger.exception("Get conversation error")
        return {"success": False, "message": f"获取失败: {str(e)}"}


# ============================================================
# WebSocket endpoint
# ============================================================


class ConnectionManager:
    def __init__(self):
        self.active_connections: dict[int, list[WebSocket]] = {}

    async def connect(self, websocket: WebSocket, user_id: int, subprotocol: str | None = None):
        # 原样回显客户端请求的 auth.* 子协议（issue #258）：浏览器在"请求了子协议
        # 而 101 响应未回显"时强制判定握手失败（close 1006）。提取不到时传 None，
        # 与裸 accept() 语义一致。
        await websocket.accept(subprotocol=subprotocol)
        self.active_connections.setdefault(user_id, []).append(websocket)

    def disconnect(self, websocket: WebSocket):
        for uid, conns in list(self.active_connections.items()):
            if websocket in conns:
                conns.remove(websocket)
                if not conns:
                    del self.active_connections[uid]
                break

    async def send_personal_message(self, message: str, websocket: WebSocket):
        await websocket.send_text(message)

    async def broadcast_to_user(self, user_id: int, message: str):
        for ws in self.active_connections.get(user_id, []):
            await ws.send_text(message)


manager = ConnectionManager()


@router.get("/metrics", response_model=dict)
async def get_rag_metrics(
    window_seconds: int = Query(0, ge=0, le=86400),
    current_user: User = Depends(get_current_user),
):
    return {
        "success": True,
        "data": rag_service.get_metrics(window_seconds=window_seconds),
    }


@router.websocket("/ws")
async def websocket_endpoint(
    websocket: WebSocket,
    conversation_id: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    # 安全加固：握手阶段必须查库。JWT 只证明令牌本身有效——用户被删除或禁用后
    # 仍可能持有未过期的令牌，此时不得建立连接（见 issue #82）。
    user = await authenticate_ws(websocket, db)
    if user is None:
        return
    user_id = user.id

    # 原样回显客户端请求的 auth.* 子协议（issue #258）：不回显时浏览器强制判定
    # 握手失败（close 1006）。提取不到时保持裸 accept() 语义。
    subprotocol = extract_ws_subprotocol(websocket)
    await manager.connect(websocket, user_id, subprotocol)

    # 安全加固：跟踪当前 pipeline 任务，客户端断连时取消，防止孤儿任务继续烧 LLM 费用
    pipeline_task: asyncio.Task | None = None

    try:
        while True:
            data = await websocket.receive_text()
            try:
                msg_data = json.loads(data)
                user_content = msg_data.get("content", "")
                current_conv_id = msg_data.get("conversationId") or conversation_id
                file_ids = msg_data.get("fileIds", [])
                payload_data = msg_data.get("payload", {})
                # B3：payload.systemPrompt 是历史死字段（后端从未读取，前端已停发）。
                # 旧客户端若仍携带，继续忽略；勿接线。
                strict_mode = (
                    payload_data.get("strictMode", False)
                    if isinstance(payload_data, dict)
                    else False
                )
                privacy_mode = (
                    payload_data.get("privacyMode", True)
                    if isinstance(payload_data, dict)
                    else True
                )
                # 重新生成走与 SSE 相同的原地替换契约；内容以库中 user 行为准。
                regenerate = bool(msg_data.get("regenerate", False))
                raw_kb_id = msg_data.get("knowledgeBaseId")
                if raw_kb_id is None and isinstance(payload_data, dict):
                    raw_kb_id = payload_data.get("knowledgeBaseId")
                if raw_kb_id is not None and (
                    not isinstance(raw_kb_id, str) or len(raw_kb_id) > 64
                ):
                    await manager.send_personal_message(
                        json.dumps(
                            {
                                "type": "error",
                                "content": "目标知识库参数无效",
                                "conversationId": current_conv_id or "",
                            },
                            ensure_ascii=False,
                        ),
                        websocket,
                    )
                    continue
                knowledge_base_id = (
                    raw_kb_id.strip() if isinstance(raw_kb_id, str) and raw_kb_id.strip() else None
                )

                if not user_content and not regenerate:
                    continue

                async with AsyncSessionLocal() as session:
                    # 安全加固：每条消息都重新校验用户状态——连接建立后用户被删除
                    # 或禁用时，既不回退组织继续跑 RAG，也不静默降级，直接断开。
                    user_state = await load_active_ws_user(session, user_id)
                    if user_state is None:
                        logger.warning(f"WebSocket 用户 {user_id} 已被删除或禁用，关闭连接")
                        await close_ws(websocket, WS_CLOSE_AUTH_FAILED, WS_REASON_USER_INVALID)
                        return

                    # 安全加固（issue #268）：此前 `or 1` 把无组织用户的检索静默放进
                    # 1 号组织（语义缓存与 RAG 检索双重命中原生组织数据）。现在如实
                    # 传 None，由 run_rag_pipeline 显式拒绝（不检索、不碰缓存）。
                    # W0-3 注记：WS 逐消息只复查库中用户状态（issue #82），**不**携带
                    # token 组织回退（与 SSE RAG 分支的 get_user_org_id 有效组织口径
                    # 有意不同）：无主组织用户在这里保持 fail-closed 显式拒绝，绝不放宽
                    # 到未在消息级复查成员关系的 token 组织。该差异由
                    # tests/api/test_w0_3_session_feedback_org.py::TestWebSocketOrgSemantics
                    # 锁定。
                    search_org_id = user_state.organization_id
                    org_id = user_state.organization_id or None

                    # 批次十四 C4：月度 token 配额在**任何 LLM 调用之前**检查。
                    # WS 没有 HTTP 状态码：超限用结构化 error 帧（code +
                    # detail）告知并继续循环，绝不让异常逃逸成未处理错误/断连。
                    try:
                        await organization_settings_service.ensure_monthly_quota(
                            session, org_id, user=user_state
                        )
                    except QuotaExceededError as quota_exc:
                        await manager.send_personal_message(
                            json.dumps(
                                {
                                    "type": "error",
                                    "code": quota_exc.error_code,
                                    "content": quota_exc.message,
                                    "detail": quota_exc.detail,
                                },
                                ensure_ascii=False,
                            ),
                            websocket,
                        )
                        continue

                    # 个人 AI 模型设置（本批）：WS 与 SSE 同源解析；未配置/无效
                    # 时 source=server，传 None 保持全局默认行为。
                    llm_resolution = await resolve_for_user(session, user_state)
                    llm_cache_scope = cache_scope(llm_resolution, user_state.id)

                    # Use an asyncio.Queue to collect pipeline events
                    queue: asyncio.Queue = asyncio.Queue()
                    ws_sample_message: RAGEvent | None = None
                    ws_sample_had_error = False

                    # Run pipeline in background, collect events concurrently
                    pipeline_task = asyncio.create_task(
                        run_rag_pipeline(
                            session=session,
                            user_content=user_content,
                            user_id=user_id,
                            search_org_id=search_org_id,
                            organization_id=org_id,
                            conversation_id=current_conv_id,
                            file_ids=file_ids,
                            strict_mode=strict_mode,
                            privacy_mode=privacy_mode,
                            event_queue=queue,
                            regenerate=regenerate,
                            llm_client=(
                                llm_resolution.client if llm_resolution.source == "user" else None
                            ),
                            llm_model=(
                                llm_resolution.model if llm_resolution.source == "user" else None
                            ),
                            cache_scope=llm_cache_scope,
                            knowledge_base_id=knowledge_base_id,
                        )
                    )

                    # Drain events and send via WebSocket
                    while True:
                        try:
                            event: RAGEvent = await asyncio.wait_for(queue.get(), timeout=0.1)
                            if event.type in ("chunk",):
                                payload = {
                                    "type": event.type,
                                    "content": event.content,
                                    "conversationId": event.conversation_id,
                                    "messageId": event.message_id,
                                }
                                if event.sources:
                                    payload["sources"] = event.sources
                                await manager.send_personal_message(
                                    json.dumps(payload),
                                    websocket,
                                )
                            elif event.type == "message":
                                ws_sample_message = event
                                ws_msg_payload: dict = {
                                    "type": "message",
                                    "content": event.content,
                                    "conversationId": event.conversation_id,
                                    "messageId": event.message_id,
                                    "sources": event.sources,
                                    "is_cached": event.is_cached,
                                }
                                if event.claim_grounding is not None:
                                    ws_msg_payload["claimGrounding"] = event.claim_grounding
                                await manager.send_personal_message(
                                    json.dumps(ws_msg_payload),
                                    websocket,
                                )
                            elif event.type == "warning":
                                # 回答已生成但落库失败：如实告知，不把未保存说成已保存。
                                # 批次五十九：结构化降级/引用字段由统一投影给出。
                                await manager.send_personal_message(
                                    json.dumps(
                                        {"type": "warning", **rag_warning_sse_payload(event)},
                                        ensure_ascii=False,
                                    ),
                                    websocket,
                                )
                            elif event.type == "error":
                                # issue #268：RAG 链路的显式拒绝（如无组织）经此事件
                                # 转发。此前无此 case，错误事件会被静默丢弃、客户端
                                # 只等到一个无回应的空转。
                                # W0-5：RAG error 内容同样过白名单（与 SSE 同口径）；
                                # 批次五十九：机器码/中断字符数由统一投影附加。
                                ws_sample_had_error = True
                                await manager.send_personal_message(
                                    json.dumps(
                                        {
                                            "type": "error",
                                            "conversationId": event.conversation_id,
                                            **rag_error_sse_payload(event),
                                        },
                                        ensure_ascii=False,
                                    ),
                                    websocket,
                                )
                        except TimeoutError:
                            if pipeline_task.done():
                                # Drain remaining events
                                while not queue.empty():
                                    event = queue.get_nowait()
                                    if event.type == "message":
                                        ws_sample_message = event
                                        ws_drain_payload: dict = {
                                            "type": "message",
                                            "content": event.content,
                                            "conversationId": event.conversation_id,
                                            "messageId": event.message_id,
                                            "sources": event.sources,
                                            "is_cached": event.is_cached,
                                        }
                                        if event.claim_grounding is not None:
                                            ws_drain_payload["claimGrounding"] = (
                                                event.claim_grounding
                                            )
                                        await manager.send_personal_message(
                                            json.dumps(ws_drain_payload),
                                            websocket,
                                        )
                                    elif event.type == "warning":
                                        await manager.send_personal_message(
                                            json.dumps(
                                                {
                                                    "type": "warning",
                                                    **rag_warning_sse_payload(event),
                                                },
                                                ensure_ascii=False,
                                            ),
                                            websocket,
                                        )
                                    elif event.type == "error":
                                        ws_sample_had_error = True
                                        await manager.send_personal_message(
                                            json.dumps(
                                                {
                                                    "type": "error",
                                                    "conversationId": event.conversation_id,
                                                    **rag_error_sse_payload(event),
                                                },
                                                ensure_ascii=False,
                                            ),
                                            websocket,
                                        )
                                break

                    await pipeline_task
                    if (
                        ws_sample_message is not None
                        and not ws_sample_had_error
                        and (ws_sample_message.content or "").strip()
                    ):
                        ws_ref = ws_sample_message.message_id or ws_sample_message.conversation_id
                        eval_online_loop_service.schedule_production_sample(
                            organization_id=org_id,
                            source="chat",
                            run_ref=f"chat:{ws_ref or uuid.uuid4().hex}",
                            source_ref=ws_ref or None,
                            user_id=user_id,
                            payload=eval_online_loop_service.sanitize_sample_payload(
                                input_text=user_content,
                                answer=ws_sample_message.content,
                                context=ws_sample_message.sources,
                            ),
                        )

            except json.JSONDecodeError:
                await manager.send_personal_message(
                    json.dumps({"type": "error", "content": "无效的JSON格式"}),
                    websocket,
                )
            except Exception as e:
                logger.error(f"Error processing message: {e}", exc_info=True)
                await manager.send_personal_message(
                    json.dumps({"type": "error", "content": "服务器处理出错"}),
                    websocket,
                )

    except WebSocketDisconnect:
        pass
    finally:
        # 安全加固：客户端断连时取消正在运行的 pipeline 任务（LLM 流/DB 会话随之释放）；
        # 服务端主动关闭（认证失效）同样走这条收尾路径，连接表不会残留死连接。
        if pipeline_task is not None and not pipeline_task.done():
            pipeline_task.cancel()
            try:
                await asyncio.gather(pipeline_task, return_exceptions=True)
            except Exception:
                logger.warning("Cancelling orphan pipeline task failed", exc_info=True)
        manager.disconnect(websocket)


# ============================================================
# SSE endpoint
# ============================================================


@router.post("/parse-upload")
async def chat_parse_upload(
    file: UploadFile = File(...),
    parse_profile: str | None = Form(None),
    current_user: User = Depends(require_scope("knowledge:write")),
    db: AsyncSession = Depends(get_db),
    _upload_permission: None = Depends(permission_required([PermissionType.DOCUMENT_UPLOAD])),
):
    """
    上传文件并立即解析文本内容，用于聊天上下文。
    不经过完整的 RAG 链路（不向量化、不索引 ES），直接返回纯文本。

    安全（H-04）：与 /documents/upload 同一权限口径（knowledge:write scope +
    DOCUMENT_UPLOAD RBAC）；月度组织配额在解析/摘要 LLM 之前检查；解析库工作
    在线程池执行且全局限流，资源超限返回明确 4xx。
    """
    import inspect
    import os
    import tempfile
    from pathlib import Path

    from app.services.document_parser import (
        DocumentParseFailedError,
        DocumentResourceLimitError,
        document_service,
        normalize_parse_profile,
    )

    # 非法档位直接 400，不静默按 auto 跑（调用方可据错误修正）
    try:
        effective_parse_profile = normalize_parse_profile(parse_profile)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    # W0-6：解析结果必须携带真实组织上下文。无组织用户显式 403（与检索链路
    # 的 require_organization 口径一致），不再把空串 / "0" 传给解析器。
    org_id = await require_organization(current_user, db)

    # 批次六十一：parse_local_file 会对长文本调用 LLM 生成背景摘要——解析/摘要
    # 之前先过组织预算闸门；拒绝时不落临时文件、不调用解析器。
    await organization_settings_service.ensure_monthly_quota(db, org_id, user=current_user)

    if not file.filename:
        raise ValidationError("文件名不能为空")

    ext = Path(file.filename).suffix.lower() or ".tmp"
    # 与 /documents/upload 同口径前置拒绝：旧版二进制 Office 解析链不支持，
    # 收下只会在解析阶段 500；这里直接给可操作 400。
    if ext in {".doc", ".xls"}:
        raise ValidationError("暂不支持旧版 .doc/.xls，请另存为 .docx/.xlsx 后上传")
    if ext not in document_service.supported_extensions:
        raise ValidationError(
            f"不支持的文件格式。支持的格式: {', '.join(sorted(document_service.supported_extensions))}"
        )
    fd, temp_path = tempfile.mkstemp(suffix=ext)
    os.close(fd)

    try:
        file.file.seek(0, 2)
        declared_size = file.file.tell()
        await file.seek(0)
        if declared_size > settings.MAX_FILE_SIZE:
            raise ValidationError(f"文件过大，最大支持 {settings.MAX_FILE_SIZE // (1024 * 1024)}MB")

        raw = await file.read()
        with open(temp_path, "wb") as f:
            f.write(raw)

        parse_kwargs = {"organization_id": str(org_id)}
        parse_fn = document_service.parse_local_file
        # 兼容旧测试替身/外部实现：仅在解析器真的接受 parse_profile / user_id
        # （或 **kwargs）时传新参数；否则保持旧调用，避免新增参数变成破坏性变更。
        try:
            signature = inspect.signature(parse_fn)
            parameters = signature.parameters
            accepts_kwargs = any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
            )
            accepts_parse_profile = "parse_profile" in parameters or accepts_kwargs
            accepts_user_id = "user_id" in parameters or accepts_kwargs
        except (TypeError, ValueError):
            accepts_parse_profile = False
            accepts_user_id = False
        if accepts_parse_profile:
            parse_kwargs["parse_profile"] = effective_parse_profile
        if accepts_user_id:
            # M-10：文档背景摘要 usage 归因到真实发起者。
            parse_kwargs["user_id"] = current_user.id

        # H-04：解析并发有界 + 单次墙钟上限——恶意/畸形文档不得无限占用
        # 解析线程与内存；超时/资源超限均为明确 4xx，不是 500。
        async with _PARSE_UPLOAD_SEMAPHORE:
            result = await asyncio.wait_for(
                parse_fn(temp_path, **parse_kwargs),
                timeout=_PARSE_UPLOAD_TIMEOUT_SECONDS,
            )

        chunks = result.get("chunks", [])
        original_chunk_count = 0
        legacy_chunk_count = 0
        if chunks:
            # 附件内容 = 逐块原文 O；只有缺 O 的旧块才回退检索增强文本 E，
            # 并且必须如实标注 legacy_unverified/mixed，不能把 E 冒充文件内容。
            parts: list[str] = []
            for chunk in chunks:
                original = original_text_of(chunk)
                if original is None:
                    legacy_chunk_count += 1
                    parts.append(str(chunk.get("chunk_text") or ""))
                else:
                    original_chunk_count += 1
                    parts.append(original)
            full_text = "\n".join(parts)
            if legacy_chunk_count == 0:
                text_provenance = PARSER_ORIGINAL
            elif original_chunk_count == 0:
                text_provenance = LEGACY_UNVERIFIED
            else:
                text_provenance = TEXT_PROVENANCE_MIXED
        else:
            # 无分块结构时没有可验证的原文声明，按 legacy 处理
            full_text = result.get("content", "")
            text_provenance = LEGACY_UNVERIFIED

        return {
            "success": True,
            "data": {
                "filename": file.filename,
                "content": full_text,
                "chunk_count": len(chunks),
                "file_size": result.get("file_size", 0),
                "text_provenance": text_provenance,
                "original_chunk_count": original_chunk_count,
                "legacy_chunk_count": legacy_chunk_count,
                "parse_profile_used": result.get("parse_profile_used", effective_parse_profile),
            },
        }
    except DocumentParseFailedError as exc:
        # 批次七十五复审：PDF 子进程崩溃/OOM/异常退出是执行面失败，但对上传
        # 端点仍是可判别的 413（DOCUMENT_PARSE_FAILED），不得落成 500。
        raise PayloadTooLargeError(
            str(exc),
            error_code="DOCUMENT_PARSE_FAILED",
            detail={"reason": exc.reason},
        ) from exc
    except DocumentResourceLimitError as exc:
        # H-04：zip bomb / 页数 / 行数 / 字符数超限是客户端可修正的输入问题，
        # 必须以 413 + 可判别的 limit_type 返回，绝不落入 500。
        raise PayloadTooLargeError(
            str(exc),
            error_code="DOCUMENT_RESOURCE_LIMIT",
            detail={"limit_type": exc.limit_type, "limit": exc.limit},
        ) from exc
    except TimeoutError as exc:
        raise PayloadTooLargeError(
            f"文件解析超过 {int(_PARSE_UPLOAD_TIMEOUT_SECONDS)} 秒上限，已中止",
            error_code="DOCUMENT_PARSE_TIMEOUT",
            detail={"timeout_seconds": _PARSE_UPLOAD_TIMEOUT_SECONDS},
        ) from exc
    except AppError:
        # issue #98：ValidationError（如文件过大 → 400）等控制流异常自带正确状态码，
        # 先放行；否则会被下面的 except Exception 重新包装成 500。
        raise
    except Exception as e:
        logger.error(f"[parse-upload] 解析失败: {e}", exc_info=True)
        raise AppError(f"文件解析失败: {str(e)}")
    finally:
        # F4：wait_for 超时只取消协程，工作线程可能仍短暂持有临时文件
        # （Windows unlink 会 PermissionError）。清理失败不得把已确定的
        # 413/业务错误覆盖成 500；孤儿临时文件由 OS 临时目录策略回收。
        with contextlib.suppress(OSError):
            if os.path.exists(temp_path):
                os.unlink(temp_path)


@router.post("/stream")
async def chat_stream_endpoint(
    body: ChatStreamRequest,
    request: Request,
    current_user: User = Depends(require_scope("chat:write")),
    db: AsyncSession = Depends(get_db),
):
    # 批次十四 C4：月度 token 配额在**返回 StreamingResponse 之前**检查——
    # 一旦开始 SSE 就只剩 200，配额拒绝必须是真正的 HTTP 429（前端据此提示，
    # 不产生半截流）。组织口径与下方持久化/检索共用 get_user_org_id。
    #
    # 两类请求不调用 LLM，不应被配额拦截：
    # - Last-Event-ID 续传：只回放缓冲帧，零 token 成本（会话归属/连续性校验
    #   仍在生成器内照常执行）；
    # - 旧客户端 useAgent 重定向：只返回 DEEP_ANALYSIS_MOVED_TO_AGENT 指引，
    #   应得到该错误码而不是配额错误。
    # 防御式读取：直接调用端点的测试替身可能没有 headers 属性。
    replay_headers = getattr(request, "headers", None)
    is_replay_request = bool(replay_headers.get("Last-Event-ID") if replay_headers else None)
    payload_kb: str | None = None
    if (
        body.knowledgeBaseId is None
        and isinstance(body.payload, dict)
        and "knowledgeBaseId" in body.payload
    ):
        raw_payload_kb = body.payload.get("knowledgeBaseId")
        if raw_payload_kb is not None and (
            not isinstance(raw_payload_kb, str) or len(raw_payload_kb) > 64
        ):
            raise HTTPException(status_code=422, detail="目标知识库参数无效")
        payload_kb = raw_payload_kb
    effective_kb_id = body.knowledgeBaseId if body.knowledgeBaseId is not None else payload_kb
    is_deep_analysis_redirect = DEEP_ANALYSIS_GUARD_ENABLED and body.useAgent
    if not is_replay_request and not is_deep_analysis_redirect:
        await organization_settings_service.ensure_monthly_quota(
            db,
            get_user_org_id(current_user),
            user=current_user,
            request=request,
        )

    async def event_generator():
        # 安全加固：跟踪 pipeline 任务；断连时按 SSE_KEEPALIVE_ON_DISCONNECT 决定
        # 立即取消还是保留到 SSE_ORPHAN_TTL_SECONDS（issue #480 §5.2）。
        pipeline_task: asyncio.Task | None = None
        # issue #480：所有 SSE 输出经单一编码器（event/id/data），流键优先
        # conversationId，无会话时由任务 id 兜底（此处用请求级 uuid）。
        stream_id = body.conversationId or str(uuid.uuid4())
        emitter = SSEStream(stream_id, scope=f"u{current_user.id}")
        # W0-5 错误脱敏：请求编号优先取 W0-9 的 get_request_id contextvar，
        # 回退到既有 RequestIDMiddleware 写入的 request.state（不另造中间件）。
        # 完整异常/堆栈只进日志，客户端只见通用文案。
        request_id = resolve_request_id(request)
        try:
            # issue #508（方案 B）：深度分析入口已迁至 /agent 工作台。旧客户端
            # 仍发 useAgent=true 时显式拒绝（错误码 + 跳转提示），绝不静默进入
            # 无审批 UI 的 Agent 链路，也不静默降级为 RAG。放在续传处理之前：
            # 旧客户端的重连同样得到明确指引，而不是回放一条它无法完整消费的流。
            if DEEP_ANALYSIS_GUARD_ENABLED and body.useAgent:
                yield await emitter.emit(
                    "error",
                    {
                        "code": "DEEP_ANALYSIS_MOVED_TO_AGENT",
                        "content": "深度分析已移至 Agent 工作台（支持审批/回放），请前往 /agent 使用",
                        "redirect": "/agent",
                    },
                )
                return

            # issue #480 §5.2：Last-Event-ID 续传。B2：回放前必须先做会话归属
            # 校验——buffer 键只含会话 id，会话 UUID 不是授权凭证。
            last_event_id = request.headers.get("Last-Event-ID")
            if last_event_id:
                if body.conversationId:
                    replay_scope = await resolve_session_access_scope(current_user, db)
                    accessible = await load_accessible_session(
                        db, body.conversationId, current_user, replay_scope
                    )
                    if accessible is None:
                        yield format_sse("error", {"content": "会话不存在或无权访问"})
                        return
                frames, gone = await emitter.replay(last_event_id)
                if gone:
                    yield format_sse("error", {"code": "SSE_RESUME_GONE"})
                    return
                # B4：续传请求只回放缓冲事件，绝不重跑 pipeline
                # （避免重复回答、重复落库与双份 LLM 成本）。
                for frame in frames:
                    yield frame
                return

            user_content = body.content
            file_ids = body.fileIds or []
            payload_data = body.payload or {}
            # B3：payload.systemPrompt 是历史死字段（后端从未读取，前端已停发）。
            # 旧客户端若仍携带，继续忽略；勿接线。
            strict_mode = payload_data.get("strictMode", False)
            privacy_mode = payload_data.get("privacyMode", True)
            # 重新生成：只允许对现有会话的最新一轮原地重写；解析/权限由
            # run_rag_pipeline 统一执行（SSE/WS 共用同一契约）。
            regenerate = bool(payload_data.get("regenerate", False))

            if not user_content:
                yield await emitter.emit("error", {"content": "消息内容不能为空"})
                return

            # ── Agent mode: delegate to PER agent ──────────────────────────
            run_started_at = datetime.now(UTC)
            if body.useAgent:
                from app.agent.config import AgentConfig
                from app.agent.service import agent_service

                # B2 / D3：会话入口合并——聊天页的「深度分析（Agent）」与 /agent/chat
                # 同源：未带 conversationId 时生成并随流回传（刷新后按 id 可寻回），
                # 走完 PER 后统一落库（与 /agent 同一实现），刷新不丢本轮问答。
                conversation_id = body.conversationId or stream_id
                persist_org_id = get_user_org_id(current_user)

                # User Commands（issue #475）：与 /agent/chat 同源短路——"/" 前缀的
                # 文本走命令通道，绝不作为 prompt 漏给模型、不落库、不进入 PER。
                # 命令通道按多租户 fail-closed 要求真实组织（无组织显式拒绝，
                # 与普通聊天对本入口的宽松语义有意不同）。
                if settings.COMMANDS_ENABLED and user_content.strip().startswith("/"):
                    from app.agent.commands import (
                        CommandContext,
                        command_registry,
                        iter_command_events,
                        resolve_is_admin,
                        resolve_session_scope_for_command,
                    )

                    try:
                        command_org_id = await require_organization(current_user, db)
                    except AuthorizationError as org_err:
                        error_text = org_err.message
                        yield await emitter.emit(
                            "command_error",
                            {"content": error_text, "type": "command_error"},
                        )
                        yield await emitter.emit(
                            "message",
                            {
                                "content": error_text,
                                "conversationId": conversation_id,
                                "messageId": f"command-{uuid.uuid4()}",
                                "sources": None,
                                "is_cached": False,
                            },
                        )
                        return

                    # 纵深防御：命令作用域不得使用调用者不可见的会话 id（与
                    # POST /commands/execute 同口径）。
                    session_ok, _session_scope = await resolve_session_scope_for_command(
                        db, current_user, body.conversationId
                    )
                    if not session_ok:
                        error_text = "会话不存在或无权访问"
                        yield await emitter.emit(
                            "command_error",
                            {
                                "content": error_text,
                                "type": "command_error",
                                "errorCode": "session_not_found",
                            },
                        )
                        yield await emitter.emit(
                            "message",
                            {
                                "content": error_text,
                                "conversationId": conversation_id,
                                "messageId": f"command-{uuid.uuid4()}",
                                "sources": None,
                                "is_cached": False,
                            },
                        )
                        return

                    if file_ids:
                        # 命令通道不进入模型、不处理附件——如实提示，绝不静默忽略。
                        yield await emitter.emit(
                            "warning",
                            {"content": "命令通道不处理附件，本次附件已忽略"},
                        )
                    command_ctx = CommandContext(
                        user_id=current_user.id,
                        organization_id=command_org_id,
                        session_id=body.conversationId,
                        is_admin=await resolve_is_admin(db, current_user, command_org_id),
                        is_superuser=is_platform_admin_unbound(current_user),
                        db=db,
                    )
                    command_content = ""
                    async for command_event in iter_command_events(
                        command_ctx, user_content, registry=command_registry
                    ):
                        yield await emitter.emit(command_event.type, command_event.to_sse_dict())
                        if command_event.type in ("command_result", "command_error"):
                            command_content = command_event.content
                    # 既有消息通道口径：聊天页现有渲染只认 message 事件——命令结果
                    # 同时以 message 外发（command_* 事件供新客户端消费）。
                    yield await emitter.emit(
                        "message",
                        {
                            "content": command_content,
                            "conversationId": conversation_id,
                            "messageId": f"command-{uuid.uuid4()}",
                            "sources": None,
                            "is_cached": False,
                        },
                    )
                    return

                # issue #480 §5.4：REST 侧幂等——与 JSON-RPC session/prompt 同键
                # （rpc:msg:{session}:{clientMessageId}，TTL 24h）。重复请求直接
                # 返回同一 messageId 的 done，不产生第二条用户消息、不重跑 LLM。
                client_message_id = payload_data.get("clientMessageId")
                if client_message_id:
                    dedup_key = f"rest:msg:{conversation_id}:{client_message_id}"
                    dedup_payload = json.dumps(
                        {
                            "messageId": f"agent-{conversation_id}",
                            "sessionId": conversation_id,
                        }
                    )
                    try:
                        created = await redis_client.set(
                            dedup_key, dedup_payload, nx=True, ex=86400
                        )
                        if created is None:
                            yield await emitter.emit(
                                "done",
                                {
                                    "type": "done",
                                    "content": "",
                                    "conversationId": conversation_id,
                                    "messageId": f"agent-{conversation_id}",
                                    "duplicate": True,
                                },
                            )
                            return
                    except Exception as dedup_exc:  # noqa: BLE001 - 幂等是增强
                        logger.warning("chat idempotency unavailable: %s", dedup_exc)

                config = AgentConfig(
                    enable_tools=True,
                    enable_planning=True,
                    enable_reflection=True,
                    enable_memory=True,
                    enable_thinking=payload_data.get("enableThinking", True),
                )
                # 个人 AI 模型设置：Agent PER loop 与 Chat 同源生效（服务端默认回退）。
                llm_resolution = await resolve_for_user(db, current_user)
                full_response = ""
                agent_sources: list[dict] = []
                # 修复：agent 模式下加载会话历史，支持多轮对话（原实现恒传空 history）
                agent_history: list[dict[str, str]] = []
                if body.conversationId:
                    try:
                        from app.api.v1.endpoints.agent import _load_session_messages

                        # T4：历史加载与落库同一 org 口径（超管保持旁路）。
                        history_scope = SessionAccessScope(
                            bypass_org=is_platform_admin_unbound(current_user),
                            org_id=persist_org_id,
                        )
                        agent_history = await _load_session_messages(
                            body.conversationId, current_user.id, history_scope
                        )
                    except Exception as hist_err:
                        logger.warning(f"加载 agent 会话历史失败（继续无历史对话）: {hist_err}")
                last_event_type = ""
                # done 事件盖的任务态：failed 的 run 不得把占位/半截回答落库。
                terminal_task_state = ""
                last_agent_task_id = ""
                async for agent_event in agent_service.chat(
                    query=user_content,
                    history=agent_history,
                    # 安全加固（issue #257）：此前 `... or 1` 会把无组织用户静默放进
                    # 1 号组织的 agent 上下文（1 号组织甚至未必存在）。现在如实传
                    # None：休闲对话不受影响，需要组织上下文的工具由注册表 auth
                    # 钩子 fail-closed（与 knowledge.py 检索路径 403 加固同语义）。
                    organization_id=persist_org_id,
                    user_id=current_user.id,
                    session_id=conversation_id,
                    config=config,
                    llm_client=(llm_resolution.client if llm_resolution.source == "user" else None),
                    llm_model=(llm_resolution.model if llm_resolution.source == "user" else None),
                    # 批次十四 C4：复用请求会话读取组织工具白名单
                    db=db,
                ):
                    last_event_type = agent_event.type
                    if getattr(agent_event, "task_id", None):
                        last_agent_task_id = str(agent_event.task_id)
                    if agent_event.type == "chunk":
                        full_response += agent_event.content
                        yield await emitter.emit(
                            "chunk",
                            {
                                "content": agent_event.content,
                                "conversationId": conversation_id,
                                "messageId": f"agent-{conversation_id}",
                            },
                        )
                    elif agent_event.type == "thinking":
                        # W0-5：thinking 可能承载重试上下文（上一条错误的原文），
                        # 外发前做内部特征脱敏（traceback/路径/SQL/类名）。
                        yield await emitter.emit(
                            "thinking",
                            {
                                "content": public_diagnostic_content(agent_event.content),
                                "thinkingType": agent_event.thinking_type,
                                "planId": agent_event.plan_id,
                                "planStepId": agent_event.plan_step_id,
                                "planProgress": agent_event.plan_progress
                                if agent_event.plan_progress >= 0
                                else None,
                            },
                        )
                    elif agent_event.type == "tool_call":
                        yield await emitter.emit(
                            "tool_call",
                            {
                                "toolName": agent_event.tool_name,
                                "toolArgs": agent_event.tool_args,
                                "toolCallId": agent_event.tool_call_id,
                                "planId": agent_event.plan_id,
                                "planStepId": agent_event.plan_step_id,
                            },
                        )
                    elif agent_event.type == "tool_result":
                        yield await emitter.emit(
                            "tool_result",
                            {
                                "toolName": agent_event.tool_name,
                                "toolCallId": agent_event.tool_call_id,
                                "content": agent_event.content[:500],
                                "toolDurationMs": agent_event.tool_duration_ms,
                                "planStepId": agent_event.plan_step_id,
                                "planProgress": agent_event.plan_progress
                                if agent_event.plan_progress >= 0
                                else None,
                            },
                        )
                        if agent_event.tool_name in ("search_knowledge_base", "vector_search"):
                            _extract_agent_sources(agent_event.content, agent_sources)
                    elif agent_event.type == "artifact":
                        # 批次七：显式工件载荷已持久化——投影为独立事件（结构与
                        # /agent 出口同形），前端右栏据此刷新工件列表；普通工具
                        # 结果仍按上面的 500 字符截断，不受影响。
                        yield await emitter.emit(
                            "artifact",
                            {
                                "artifactId": agent_event.artifact_id,
                                "title": agent_event.artifact_title,
                                "kind": agent_event.artifact_kind,
                                "version": agent_event.artifact_version,
                                "sourceTool": agent_event.artifact_source_tool,
                                "origin": agent_event.artifact_origin,
                                "created": agent_event.artifact_created,
                                "contentUrl": f"/api/v1/artifacts/{agent_event.artifact_id}/content",
                                "toolCallId": agent_event.tool_call_id,
                                "planStepId": agent_event.plan_step_id,
                            },
                        )
                    elif agent_event.type == "tool_error":
                        # W0-5：工具失败文本按白名单/映射外发（原始异常与内部
                        # 类名只进日志；工具名属于可对外上下文）。
                        yield await emitter.emit(
                            "tool_error",
                            {
                                "toolName": agent_event.tool_name,
                                "content": public_agent_event_content(
                                    "tool_error",
                                    agent_event.content,
                                    agent_event.tool_name,
                                )[:300],
                                "toolCallId": agent_event.tool_call_id,
                            },
                        )
                    elif agent_event.type == "plan_start":
                        yield await emitter.emit(
                            "plan_start",
                            {
                                "planId": agent_event.plan_id,
                                "content": agent_event.content,
                            },
                        )
                    elif agent_event.type == "plan_step":
                        yield await emitter.emit(
                            "plan_step",
                            {
                                "planId": agent_event.plan_id,
                                "planStepId": agent_event.plan_step_id,
                                "content": agent_event.content,
                                "toolHint": agent_event.tool_hint,
                                "dependencies": agent_event.dependencies,
                            },
                        )
                    elif agent_event.type == "plan_complete":
                        yield await emitter.emit(
                            "plan_complete",
                            {
                                "planId": agent_event.plan_id,
                                "content": agent_event.content,
                            },
                        )
                    elif agent_event.type == "reflection":
                        yield await emitter.emit(
                            "reflection",
                            {
                                "content": agent_event.content,
                                "result": agent_event.reflection_result,
                            },
                        )
                    elif agent_event.type == "done":
                        # 末态 done 携带 task_state：failed 的 run 后续不得落库
                        # （旧实现只看 last_event_type，会把失败占位当回答保存）。
                        terminal_task_state = getattr(agent_event, "task_state", "")
                    elif agent_event.type == "error":
                        # W0-5：error 事件内容过白名单——无组织拒绝等既有诚实
                        # 文案放行；含原始异常/内部类名的内容降级为通用文案。
                        # 机器码（如 USER_LLM_REQUEST_FAILED）与 SSE RAG 同口径透传，
                        # 前端据此四语化并给出可操作指引。
                        legacy_error_payload: dict[str, object] = {
                            "content": public_agent_event_content("error", agent_event.content),
                        }
                        if agent_event.code:
                            legacy_error_payload["code"] = agent_event.code
                        yield await emitter.emit("error", legacy_error_payload)
                        return
                    elif agent_event.type == "execution_context":
                        # issue #222：PER 循环收尾时真的会发出它，此前无 case 被静默丢弃。
                        # 该事件带结构性字段，投影风格与上面各分支保持一致。
                        # W0-5：诊断载荷里的失败/异常片段脱敏后再外发。
                        yield await emitter.emit(
                            "execution_context",
                            {
                                "content": public_diagnostic_content(agent_event.content),
                                "planId": agent_event.plan_id,
                                "planProgress": agent_event.plan_progress
                                if agent_event.plan_progress >= 0
                                else None,
                            },
                        )
                    else:
                        # issue #222：这里是白名单式 if/elif，缺 case 的事件（如
                        # run_report——PER 循环真的会发出）会**静默消失**，而 /agent 出口
                        # 是全量转发的——同一个 run 从两个入口看到的流不一致。未知类型
                        # 统一原样转发 content，客户端按需忽略（SSE 按 event 名分发，
                        # 没有监听器的类型是安全的）；宁可在流里多一个没人听的事件，
                        # 也不要静默丢数据。
                        # W0-5：诊断类事件（run_report 等）可能内嵌失败/异常文本，
                        # 外发前做内部特征脱敏（结构与可观测字段保持不变）。
                        logger.debug("chat SSE 转发未投影的事件类型: %s", agent_event.type)
                        content = agent_event.content
                        if agent_event.type in (
                            "run_report",
                            "execution_context",
                            "execution_step_result",
                        ):
                            content = public_diagnostic_content(content)
                        yield await emitter.emit(agent_event.type, {"content": content})

                # 批次八十三：Agent 成功完成 → 后台在线采样（失败/暂停/取消不采）。
                if (
                    terminal_task_state != "failed"
                    and last_event_type
                    not in (
                        "approval_required",
                        "run_cancelled",
                        "plan_approval_required",
                        "error",
                    )
                    and full_response.strip()
                ):
                    agent_ref = last_agent_task_id or conversation_id
                    eval_online_loop_service.schedule_production_sample(
                        organization_id=persist_org_id,
                        source="agent",
                        run_ref=f"agent:{agent_ref}",
                        source_ref=agent_ref,
                        user_id=current_user.id,
                        payload=eval_online_loop_service.sanitize_sample_payload(
                            input_text=user_content,
                            answer=full_response,
                            context=agent_sources,
                        ),
                    )

                # B2 / D3：统一会话落库（与 /agent/chat 同一实现）。HITL 暂停/取消
                # 不是"完成"——不写半成品回答（真完成由审批/恢复流收尾时补写）。
                # 落库失败不静默（issue #301 批 D 口径）：warning 事件如实告知，
                # 回答本身照常完成。
                save_error: str | None = None
                if terminal_task_state != "failed" and last_event_type not in (
                    "approval_required",
                    "run_cancelled",
                    "plan_approval_required",
                    "error",
                ):
                    try:
                        saved_id = await save_session_interaction(
                            conversation_id,
                            current_user.id,
                            user_content,
                            persist_org_id,
                            full_response,
                            bypass_org=is_platform_admin_unbound(current_user),
                            run_started_at=run_started_at,
                        )
                        if full_response and saved_id is None:
                            # 会话已删除/无权写：不得静默当作已保存；空回复不是失败。
                            save_error = "session_not_saved"
                    except Exception as save_exc:
                        save_error = log_safe(save_exc)
                        logger.error(
                            "Failed to persist chat agent interaction (session=%s user=%s): %s",
                            conversation_id,
                            current_user.id,
                            save_error,
                            exc_info=True,
                        )
                if save_error is not None:
                    yield await emitter.emit(
                        "warning",
                        {
                            "content": "回答已生成，但会话记录保存失败，刷新后本轮对话可能不可见",
                        },
                    )

                yield await emitter.emit(
                    "message",
                    {
                        "content": full_response,
                        "conversationId": conversation_id,
                        "messageId": f"agent-{conversation_id}",
                        "sources": agent_sources if agent_sources else None,
                        "is_cached": False,
                    },
                )
                return

            # ── RAG mode (original) ────────────────────────────────────────
            async with AsyncSessionLocal() as session:
                # 安全加固（issue #268 / W0-3）：会话落库与检索使用**有效组织**
                # （get_user_org_id 含 token 组织回退）。修前这里用裸
                # current_user.organization_id 而 search_org_id 取库中主组织：
                # 对 token 组织回退用户（库中主组织为空）二者皆为 None，RAG 在
                # run_rag_pipeline 入口即被显式拒绝——本次与 /agent/chat、
                # create_conversation 的有效组织口径对齐，使这类用户按其已校验的
                # token 组织正常问答。无组织如实传 None，仍由 run_rag_pipeline
                # 显式拒绝（不检索、不碰缓存）。
                effective_org_id = get_user_org_id(current_user)
                search_org_id = effective_org_id
                org_id = effective_org_id

                # 个人 AI 模型设置（本批）：Chat/RAG 答案生成使用 per-user
                # provider/model/key；未配置或配置无效 → 服务端默认。
                llm_resolution = await resolve_for_user(session, current_user)
                llm_cache_scope = cache_scope(llm_resolution, current_user.id)

                queue: asyncio.Queue = asyncio.Queue()
                # 批次八十三：只在成功 message 事件且无 error 时后台采样一次。
                sample_message: RAGEvent | None = None
                sample_had_error = False

                pipeline_task = asyncio.create_task(
                    run_rag_pipeline(
                        session=session,
                        user_content=user_content,
                        user_id=current_user.id,
                        search_org_id=search_org_id,
                        organization_id=org_id,
                        conversation_id=body.conversationId,
                        file_ids=file_ids,
                        strict_mode=strict_mode,
                        privacy_mode=privacy_mode,
                        event_queue=queue,
                        debug=body.debug,
                        regenerate=regenerate,
                        llm_client=(
                            llm_resolution.client if llm_resolution.source == "user" else None
                        ),
                        llm_model=(
                            llm_resolution.model if llm_resolution.source == "user" else None
                        ),
                        cache_scope=llm_cache_scope,
                        knowledge_base_id=effective_kb_id,
                    )
                )

                # Drain events and convert to SSE
                while True:
                    try:
                        event: RAGEvent = await asyncio.wait_for(queue.get(), timeout=0.1)
                        if event.type == "debug" and event.debug_data:
                            yield await emitter.emit(
                                "debug",
                                {
                                    "data": event.debug_data,
                                    "conversationId": event.conversation_id,
                                },
                            )
                        elif event.type == "chunk":
                            sse_data: dict = {
                                "content": event.content,
                                "conversationId": event.conversation_id,
                                "messageId": event.message_id,
                            }
                            if event.sources:
                                sse_data["sources"] = event.sources
                            yield await emitter.emit("chunk", sse_data)
                        elif event.type == "message":
                            sample_message = event
                            sse_msg_payload: dict = {
                                "content": event.content,
                                "conversationId": event.conversation_id,
                                "messageId": event.message_id,
                                "sources": event.sources,
                                "is_cached": event.is_cached,
                            }
                            if event.claim_grounding is not None:
                                sse_msg_payload["claimGrounding"] = event.claim_grounding
                            yield await emitter.emit("message", sse_msg_payload)
                        elif event.type == "warning":
                            # 回答已生成但落库失败：如实告知，不静默。
                            # 批次五十九：结构化降级/引用字段由统一投影给出。
                            yield await emitter.emit("warning", rag_warning_sse_payload(event))
                        elif event.type == "error":
                            # issue #268：RAG 链路的显式拒绝（如无组织）经此事件
                            # 转发（与 WS 路径同一语义）。此前无此 case，错误会被
                            # 静默丢弃。W0-5：内容过 RAG 白名单（白名单外通用文案）；
                            # 批次五十九：机器码/中断字符数由统一投影附加。
                            sample_had_error = True
                            yield await emitter.emit("error", rag_error_sse_payload(event))
                    except TimeoutError:
                        if pipeline_task.done():
                            # Drain remaining events
                            while not queue.empty():
                                event = queue.get_nowait()
                                if event.type == "message":
                                    sample_message = event
                                    sse_drain_payload: dict = {
                                        "content": event.content,
                                        "conversationId": event.conversation_id,
                                        "messageId": event.message_id,
                                        "sources": event.sources,
                                        "is_cached": event.is_cached,
                                    }
                                    if event.claim_grounding is not None:
                                        sse_drain_payload["claimGrounding"] = event.claim_grounding
                                    yield await emitter.emit("message", sse_drain_payload)
                                elif event.type == "warning":
                                    yield await emitter.emit(
                                        "warning", rag_warning_sse_payload(event)
                                    )
                                elif event.type == "error":
                                    sample_had_error = True
                                    yield await emitter.emit("error", rag_error_sse_payload(event))
                            break

                await pipeline_task
                if (
                    sample_message is not None
                    and not sample_had_error
                    and (sample_message.content or "").strip()
                ):
                    chat_ref = sample_message.message_id or sample_message.conversation_id
                    eval_online_loop_service.schedule_production_sample(
                        organization_id=org_id,
                        source="chat",
                        run_ref=f"chat:{chat_ref or uuid.uuid4().hex}",
                        source_ref=chat_ref or None,
                        user_id=current_user.id,
                        payload=eval_online_loop_service.sanitize_sample_payload(
                            input_text=user_content,
                            answer=sample_message.content,
                            context=sample_message.sources,
                        ),
                    )

        except Exception as e:
            # W0-5：完整异常/堆栈只进服务端日志（带 request_id，供排障关联）；
            # 客户端只收映射后的用户可读文案——绝不出现 str(e)、文件路径、SQL、
            # 堆栈或内部类名。无组织等可预期拒绝映射为 403 语义文案；其余未预期
            # 异常为通用文案 + 请求编号。日志不记录 org。
            logger.error(
                "SSE stream error (request_id=%s user=%s): %s",
                log_safe(request_id),
                # codeql[py/clear-text-logging-sensitive-data] 数值审计 ID 非凭据
                current_user.id,
                log_safe(e),
                exc_info=True,
            )
            yield await emitter.emit(
                "error",
                {
                    "content": public_exception_message(e, request_id),
                },
            )
        finally:
            # 该 finally 只在生成器真正被关闭时执行：正常完成、或 keepalive
            # 包装器在 TTL 到期/开关关闭时取消 pump 后（issue #480 §5.2）。
            if pipeline_task is not None and not pipeline_task.done():
                pipeline_task.cancel()
                try:
                    await asyncio.gather(pipeline_task, return_exceptions=True)
                except Exception:
                    logger.warning("Cancelling orphan SSE pipeline task failed", exc_info=True)

    orphan_ttl = (
        int(settings.SSE_ORPHAN_TTL_SECONDS) if settings.SSE_KEEPALIVE_ON_DISCONNECT else None
    )
    return StreamingResponse(
        keepalive_stream(event_generator(), ttl_seconds=orphan_ttl),
        media_type="text/event-stream",
    )


# 批次十五：OpenAI 兼容入口。与既有 chat 路由共用 /chat 前缀与模块，
# 不新增 ROUTER_SPECS 模块（issue #479 的 37 模块结构契约保持不变）。
register_openai_compat_routes(router)
