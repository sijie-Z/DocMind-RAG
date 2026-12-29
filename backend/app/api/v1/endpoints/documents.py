# backend/app/api/v1/endpoints/documents.py

import asyncio
import hashlib
import json
import logging
import uuid
from datetime import timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete as sa_delete
from sqlalchemy import select as sa_select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.tools.doc_navigation import render_stored_pdf_page
from app.core.config import settings
from app.core.database import get_db
from app.core.elasticsearch import ElasticsearchTools
from app.core.kafka_client import kafka_producer
from app.core.log_safety import log_safe
from app.core.minio_client import minio_client, normalize_object_name
from app.core.security import (
    get_current_user,
    get_document_for_user,
    is_org_admin,
    permission_required,
    require_organization,
    require_scope,
)
from app.core.time_utils import utcnow
from app.exceptions import (
    AppError,
    AuthorizationError,
    ConflictError,
    NotFoundError,
    PayloadTooLargeError,
    ServiceUnavailableError,
    ValidationError,
)
from app.models.document import (
    Document,
    DocumentAcl,
    DocumentStatus,
    DocumentType,
    DocumentVisibility,
)
from app.models.knowledge_job import KnowledgeJobStatus, KnowledgeProcessingJob
from app.models.rbac import PermissionType
from app.models.user import User
from app.rag.source_provenance import SourceProvenanceUnavailableError
from app.schemas.knowledge import DocumentDownloadUrl, DocumentDownloadUrlResponse
from app.schemas.review import ReviewMetaUpsert
from app.services.audit_service import audit_service
from app.services.chunk_override_service import (
    browse_chunks,
    reset_chunk_override,
    set_chunk_enabled,
    upsert_chunk_override,
)
from app.services.document_parser import normalize_parse_profile
from app.services.document_preview import load_document_chunk, load_document_preview_text
from app.services.file_service import file_service
from app.services.index_progress import (
    IndexErrorCode,
    build_error_detail,
    pipeline_payload,
)
from app.services.review_document_service import (
    ReviewMetaInput,
    compute_readiness,
    evidence_to_dict,
    meta_to_dict,
    query_evidence,
    readiness_to_dict,
    upsert_review_meta,
)

router = APIRouter()
logger = logging.getLogger(__name__)


def _is_private(doc: Document) -> bool:
    v = getattr(doc, "visibility", None)
    return v == DocumentVisibility.PRIVATE or (
        isinstance(v, str) and v == DocumentVisibility.PRIVATE.value
    )


# 与既有 MinIO 默认一致的一小时短签名；新旧下载入口共用，避免过期语义漂移。
DOCUMENT_DOWNLOAD_URL_EXPIRES = timedelta(hours=1)

# 持有后台任务引用，避免 asyncio 在任务完成前将其当作垃圾回收
_background_tasks: set[asyncio.Task] = set()


def get_document_type(filename: str) -> DocumentType:
    ext = filename.split(".")[-1].lower() if "." in filename else ""
    if ext == "pdf":
        return DocumentType.PDF
    if ext in ["doc", "docx"]:
        return DocumentType.WORD
    if ext in ["xls", "xlsx"]:
        return DocumentType.EXCEL
    if ext in ["ppt", "pptx"]:
        return DocumentType.PPT
    if ext == "txt":
        return DocumentType.TXT
    return DocumentType.OTHER


async def calculate_md5(file: UploadFile) -> str:
    md5_hash = hashlib.md5(usedforsecurity=False)
    while chunk := await file.read(8192):
        md5_hash.update(chunk)
    await file.seek(0)
    return md5_hash.hexdigest()


def build_brief_summary(content: str) -> str:
    parts = [line.strip() for line in content.splitlines() if line.strip()]
    if not parts:
        return "暂无可用简介"
    focus_words = ["计划", "安排", "课程", "学习", "出行", "旅游", "实践", "时间", "目标", "注意"]
    noise_words = ["比赛", "竞赛", "宣传", "广告", "赞助", "规则说明"]
    scored_parts = []
    for idx, part in enumerate(parts):
        score = 0
        for w in focus_words:
            if w in part:
                score += 2
        for w in noise_words:
            if w in part:
                score -= 1
        if len(part) > 180:
            score -= 1
        scored_parts.append((score, idx, part))
    scored_parts.sort(key=lambda x: (x[0], -x[1]), reverse=True)
    picked = [p for s, _, p in scored_parts if s > 0][:5]
    if len(picked) < 3:
        picked.extend(parts[-3:])
    merged = []
    for p in picked:
        if p not in merged:
            merged.append(p)
        if len(merged) >= 5:
            break
    summary = "；".join(merged)
    return summary[:420]


def build_suggested_tags(content: str) -> list[str]:
    text = (content or "").strip()
    if not text:
        return []
    tag_rules = [
        ("每日计划", ["计划", "日程", "安排", "时间表"]),
        ("课程学习", ["课程", "学习", "复习", "训练"]),
        ("出行游玩", ["旅游", "出行", "游玩", "景点"]),
        ("竞赛相关", ["比赛", "竞赛", "算法赛", "赛程"]),
        ("执行清单", ["任务", "清单", "待办", "目标"]),
    ]
    tags: list[str] = []
    for tag, words in tag_rules:
        if any(w in text for w in words):
            tags.append(tag)
    return tags[:6]


@router.post(
    "/upload",
    response_model=dict,
    status_code=status.HTTP_201_CREATED,
    # issue #496：上传是写路径 → knowledge:write；scope 检查排在最前，先于 RBAC。
    dependencies=[
        Depends(require_scope("knowledge:write")),
        Depends(permission_required([PermissionType.DOCUMENT_UPLOAD])),
    ],
)
async def upload_document(
    file: UploadFile = File(...),
    title: str | None = Form(None),
    description: str | None = Form(None),
    tags: str | None = Form(None),
    visibility: str | None = Form(None),
    parse_profile: str | None = Form(None),
    knowledge_base_id: str | None = Form(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    上传文档并存入 MinIO 和 数据库

    组织归属由调用者上下文（require_organization）决定，不接受请求体里的
    organization_id：此前声明的同名 Form 参数在函数体里从未被使用，
    留一个永远被忽略的 API 参数会误导调用方，已删除（issue #168 §顺带清理）。
    """
    try:
        # 1. 核心修复：合并用户 Session 防止 Persistent 错误
        current_user = await db.merge(current_user)

        # 2. 确定组织 ID
        # S3 安全加固：fail closed —— 无组织用户不得上传文档，
        # 不再兜底到最低 ID 的组织或自动创建 Default 组织；
        # 无组织的超管解析到库里真实存在的组织（无组织则 403，issue #168）
        org_id = await require_organization(current_user, db)

        # 3. 解析标签为列表
        keywords_list = []
        if tags:
            try:
                # 前端可能传 JSON 字符串 ["tag1", "tag2"]
                keywords_list = json.loads(tags)
            except (json.JSONDecodeError, TypeError):
                # 也可能传普通逗号分隔字符串 "tag1,tag2"
                keywords_list = [t.strip() for t in tags.split(",") if t.strip()]

        # 解析档位：非法值在上传入口就拒绝，避免非法策略进入 Kafka/后台任务。
        try:
            effective_parse_profile = normalize_parse_profile(parse_profile)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        # 扩展名前置校验：旧版二进制 Office 解析链不支持，收下只会在异步
        # 解析阶段失败——入口直接 400 并提示可操作路径（与 /files/upload 同口径）。
        filename = file.filename or ""
        ext = Path(filename).suffix.lower()
        allowed_ext = file_service.allowed_extensions
        if ext in {".doc", ".xls"}:
            raise ValidationError("暂不支持旧版 .doc/.xls，请另存为 .docx/.xlsx 后上传")
        if ext not in allowed_ext:
            raise ValidationError(f"不支持的文件格式。支持的格式: {', '.join(sorted(allowed_ext))}")

        # 文档级 ACL：只接受两种可见性；放在文件格式/大小校验之后，
        # 保持既有 4xx 错误优先级（旧格式/超大文件仍报原来的可操作文案）
        # 直接函数调用（单测）会拿到 Form(...) 描述对象而非字符串：非 str 一律
        # 按默认值 organization 处理，不把测试替身误判为非法可见性。
        effective_visibility = (
            visibility
            if isinstance(visibility, str) and visibility
            else DocumentVisibility.ORGANIZATION.value
        )
        if effective_visibility not in (
            DocumentVisibility.ORGANIZATION.value,
            DocumentVisibility.PRIVATE.value,
        ):
            raise ValidationError("visibility 必须为 organization 或 private")

        # P2 多库归属：可选，且必须是**本组织**的知识库；跨组织/不存在的 id
        # 在上传入口拒绝，不能借上传挂到别人的库上。
        effective_kb_id: str | None = None
        if isinstance(knowledge_base_id, str) and knowledge_base_id.strip():
            from app.services.knowledge_base_service import knowledge_base_service

            await knowledge_base_service.get(db, org_id, knowledge_base_id.strip())
            effective_kb_id = knowledge_base_id.strip()

        # 限制上传大小后再读文件，避免超大文件先占满内存
        file.file.seek(0, 2)
        declared_size = file.file.tell()
        await file.seek(0)
        if declared_size > settings.MAX_FILE_SIZE:
            # 413（不是基类 AppError 的 500）：超限是客户端可修正的错误，
            # 且 detail 必须让调用方知道实际上限（与 webhook 超限同口径）。
            raise PayloadTooLargeError(
                f"文件过大，最大支持 {settings.MAX_FILE_SIZE // (1024 * 1024)}MB",
                detail={
                    "max_body_bytes": settings.MAX_FILE_SIZE,
                    "received_bytes": declared_size,
                },
            )

        # 4. 计算 MD5 和 文件大小
        md5 = await calculate_md5(file)
        file.file.seek(0, 2)
        file_size = file.file.tell()
        await file.seek(0)

        filename = file.filename or "upload.bin"
        file_ext = filename.rsplit(".", 1)[-1] if "." in filename else "bin"
        object_name = f"{org_id}/{md5}.{file_ext}"

        # 5. 上传到 MinIO
        try:
            # 异步线程执行同步的 minio 客户端方法
            await asyncio.to_thread(minio_client.stat_object, object_name)
            logger.info(f"File {object_name} already exists, skipping upload.")
        except Exception:
            await asyncio.to_thread(
                minio_client.put_object,
                object_name=object_name,
                data=file.file,
                length=file_size,
                content_type=file.content_type or "application/octet-stream",
            )

        # 6. 写入数据库 (核心修复点：tags -> keywords)
        doc_id = str(uuid.uuid4())
        new_doc = Document(
            id=doc_id,
            filename=file.filename,
            file_path=object_name,
            file_size=file_size,
            file_type=get_document_type(file.filename),
            md5_hash=md5,
            status=DocumentStatus.PENDING,
            organization_id=org_id,
            uploaded_by=current_user.id,
            title=title or file.filename,
            description=description,
            keywords=keywords_list,  # ✅ 已修正字段名！
            visibility=DocumentVisibility(effective_visibility),
            knowledge_base_id=effective_kb_id,
        )

        db.add(new_doc)

        # 7. Document 与 Job 在同一事务落库，再发送 Kafka 消息
        job = KnowledgeProcessingJob(
            document_id=doc_id,
            organization_id=org_id,
            trigger_type="upload",
            status=KnowledgeJobStatus.QUEUED,
            retry_count=0,
            # A3-P0：先按「本机兜底候选」落库（与 Document、Job 同一次 commit）；
            # Kafka 投递确认后清除。若进程在投递/清除之间退出，启动对账
            # 最多多重跑一次（文档锁互斥、处理幂等），任务不会丢。
            local_fallback=True,
        )
        db.add(job)
        # flush 只负责取得自增 job.id；Document+Job 只能由这一次联合 commit
        # 持久化，避免第二个 commit 故障留下永远没有 Job 的 PENDING Document。
        await db.flush()
        await db.commit()

        # 批次四十九：文档创建即推进组织 ACL 代次，使任何在途/既有检索缓存键
        # 立即退出（可见文档集合变了）。这里**只 bump 代次、不 SCAN 缓存**：
        # v4 键含代次，旧键物理残留也不可达，按 TTL 自然过期即可。
        try:
            from app.rag.cache import bump_acl_generation

            await bump_acl_generation(org_id)
        except Exception as cache_err:
            logger.warning("文档创建后推进 ACL 代次失败（org=%s）: %s", org_id, cache_err)

        sent = False
        _transport = "unknown"
        schedule_local = False
        try:
            message = {
                "document_id": doc_id,
                "organization_id": org_id,
                "job_id": job.id,
                "file_path": object_name,
                "filename": file.filename,
                "file_type": new_doc.file_type.value
                if hasattr(new_doc.file_type, "value")
                else str(new_doc.file_type),
                "action": "process",
                "parse_profile": effective_parse_profile,
            }
            from app.core.document_queue import publish_document_task

            sent, _transport = await publish_document_task(
                message,
                kafka_client=kafka_producer,
                topic=settings.KAFKA_FILE_PROCESSING_TOPIC,
            )
        except Exception as kafka_err:
            logger.warning(f"Document queue send failed, will process in-process: {kafka_err}")

        if sent:
            # A3-P0：投递已确认 → 清除本机兜底标记（防止启动对账重复调度
            # 在途 Kafka 任务）；清除前崩溃则最多多重跑一次，任务不丢。
            job.local_fallback = False
            await db.commit()
        else:
            # 标记已在任务落库时写入（local_fallback=True），此处只需调度；
            # 进程若在任务完成前退出，启动对账按标记回收该任务。
            schedule_local = True

        if schedule_local:
            try:
                from app.worker.doc_processor import processor

                # 先建协程再装成 task：create_task 失败时显式 close()，避免
                # "coroutine was never awaited" 泄漏（失败分支的干净收尾）。
                coro = processor.process(doc_id, job.id, parse_profile=effective_parse_profile)
                try:
                    task = asyncio.create_task(coro)
                except Exception:
                    coro.close()
                    raise
                _background_tasks.add(task)
                task.add_done_callback(_background_tasks.discard)
                logger.info(
                    "Document queue unavailable (transport=%s); scheduled in-process processing",
                    _transport,
                )
            except Exception as proc_err:
                # issue #301 批 D（#23）：此前只把 job 置 FAILED——doc 永远卡 PENDING、
                # 响应仍是 success:true「上传成功」，状态机与事实脱节（没有消费者会再
                # 推进这件事）。现在 doc 同步置 FAILED（带原因），响应如实返回
                # success:false + 失败语义，客户端可见（文件本身已保存，故仍为 201）。
                logger.error(f"In-process processing setup failed: {proc_err}")
                job.status = KnowledgeJobStatus.FAILED
                job.error_message = f"本地处理任务启动失败: {str(proc_err)}"
                job.finished_at = utcnow()
                new_doc.status = DocumentStatus.FAILED
                new_doc.parse_error = f"本地处理任务启动失败: {str(proc_err)}"
                # 结构化字段：稳定码 + 脱敏详情；原异常文本只在 parse_error/error_message。
                new_doc.index_stage = "parse"
                new_doc.index_progress = 0
                new_doc.index_error_code = IndexErrorCode.JOB_SCHEDULE_FAILED.value
                new_doc.index_error_detail = build_error_detail("parse", proc_err)
                job.index_stage = "parse"
                job.index_progress = 0
                job.index_error_code = IndexErrorCode.JOB_SCHEDULE_FAILED.value
                job.index_error_detail = build_error_detail("parse", proc_err)
                await db.commit()
                return {
                    "success": False,
                    "message": "文件已保存，但文档处理任务启动失败（文档已标记为失败，可稍后重建）",
                    "data": {
                        "id": new_doc.id,
                        "filename": new_doc.filename,
                        "title": new_doc.title,
                        "status": new_doc.status.value
                        if hasattr(new_doc.status, "value")
                        else str(new_doc.status),
                        "parse_error": new_doc.parse_error,
                        "index_pipeline": pipeline_payload(new_doc),
                    },
                }

        # 8. 返回，防止 refresh 导致的懒加载报错，使用 to_dict
        return {
            "success": True,
            "message": "上传成功",
            "data": {
                "id": new_doc.id,
                "filename": new_doc.filename,
                "title": new_doc.title,
                "status": new_doc.status.value
                if hasattr(new_doc.status, "value")
                else str(new_doc.status),
            },
        }

    except AppError:
        raise
    except Exception as e:
        logger.error(f"Upload failed trace: {str(e)}", exc_info=True)
        raise AppError(f"上传失败: {str(e)}" if settings.EXPOSE_EXCEPTION_DETAIL else "上传失败")


@router.get(
    "/{document_id}",
    response_model=dict,
    # issue #496 读路径 scope 在前；RBAC 补在 scope 之后（与上传/知识库列表同口径）。
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.DOCUMENT_READ])),
    ],
)
async def get_document_status(
    document_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    获取单个文档状态及详情
    """
    try:
        doc = await get_document_for_user(db, current_user, document_id)

        # 状态映射：将内部状态转换为前端期望的状态
        status_map = {
            DocumentStatus.PENDING: "pending",
            DocumentStatus.UPLOADED: "uploaded",
            DocumentStatus.PARSING: "parsing",
            DocumentStatus.PARSED: "parsed",
            DocumentStatus.INDEXED: "indexed",
            DocumentStatus.FAILED: "failed",
        }
        raw_status = doc.status.value if hasattr(doc.status, "value") else str(doc.status)
        display_status = (
            status_map.get(doc.status, raw_status)
            if isinstance(doc.status, str)
            else status_map.get(raw_status, raw_status)
        )

        is_chat_upload = bool(
            doc.description
            and ("来自聊天" in doc.description or "uploaded from chat" in doc.description.lower())
        )
        return {
            "success": True,
            "data": {
                "id": doc.id,
                "title": doc.title or doc.filename,
                "filename": doc.filename,
                "file_size": doc.file_size,
                "file_type": doc.file_type.value
                if hasattr(doc.file_type, "value")
                else str(doc.file_type),
                "status": display_status,
                "raw_status": raw_status,
                "parse_error": doc.parse_error,
                # 结构化索引进度/错误码：与 status/parse_error 并行，语义不变。
                "index_pipeline": pipeline_payload(doc),
                "created_at": doc.created_at.isoformat() if doc.created_at else None,
                "updated_at": doc.updated_at.isoformat() if doc.updated_at else None,
                "parsed_at": doc.parsed_at.isoformat() if doc.parsed_at else None,
                "indexed_at": doc.indexed_at.isoformat() if doc.indexed_at else None,
                "chunk_count": doc.chunk_count,
                "description": doc.description,
                "keywords": doc.keywords or [],
                # upload_source 是中文展示文案（历史契约）；新客户端按稳定 code
                # 映射 i18n，避免在视图层比较中文字面量。
                "upload_source": "聊天上传" if is_chat_upload else "知识库上传",
                "upload_source_code": "chat" if is_chat_upload else "knowledge",
            },
        }
    except (NotFoundError, AuthorizationError):
        raise
    except Exception as e:
        logger.error(f"Get document failed: {str(e)}")
        raise AppError("获取文档状态失败")


@router.get(
    "/{document_id}/content",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.DOCUMENT_READ])),
    ],
)
async def get_document_full_content(
    document_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    获取文档全文内容（用于预览）

    预览正文原文优先（``original_text``），旧分块回退检索文本但显式标记
    ``legacy_unverified``；返回实际覆盖的分块计数与 ``truncated``，不再静默
    截断在 1000 个 ES hit。详见 ``app/services/document_preview.py``。
    """
    try:
        doc = await get_document_for_user(db, current_user, document_id)

        preview = await load_document_preview_text(db, document_id)
        full_text = preview.content

        return {
            "success": True,
            "data": {
                "id": document_id,
                "filename": doc.filename,
                "content": full_text,
                "summary": build_brief_summary(full_text),
                "suggested_tags": build_suggested_tags(full_text),
                "text_provenance": preview.text_provenance,
                "original_chunk_count": preview.original_chunk_count,
                "legacy_chunk_count": preview.legacy_chunk_count,
                "total_chunks": preview.total_chunks,
                "returned_chunks": preview.returned_chunks,
                "truncated": preview.truncated,
            },
        }
    except (NotFoundError, AuthorizationError):
        raise
    except Exception as e:
        logger.error(f"Get document content failed: {str(e)}")
        raise AppError("获取文档内容失败")


@router.get(
    "/{document_id}/chunk",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.DOCUMENT_READ])),
    ],
)
async def get_document_chunk(
    document_id: str,
    chunk_id: str = Query(
        ...,
        min_length=1,
        max_length=80,
        description="分块 id：原始 UUID 或 {document_id}_{uuid} 复合 id",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """按分块 id 取回引用片段原文（聊天引用定位用）。

    文本口径与 ``/documents/{id}/content`` 完全一致：``parser_original`` 才
    标记为原文，旧分块回退检索文本并显式标 ``legacy_unverified``。只按
    ``document_id + id`` 查询，chunk id 不能跨文档读取。
    """
    try:
        doc = await get_document_for_user(db, current_user, document_id)
        chunk = await load_document_chunk(db, doc.id, chunk_id)
        if chunk is None:
            raise NotFoundError("文档分块不存在")
        return {
            "success": True,
            "data": {
                "chunk_id": chunk.chunk_id,
                "chunk_index": chunk.chunk_index,
                "page_number": chunk.page_number,
                "text": chunk.text,
                "text_provenance": chunk.text_provenance,
                "start_pos": chunk.start_pos,
                "end_pos": chunk.end_pos,
                "section_title": chunk.section_title,
                "section_path": chunk.section_path,
                "anchor_bboxes": chunk.anchor_bboxes,
            },
        }
    except (NotFoundError, AuthorizationError):
        raise
    except Exception as e:
        logger.error(f"Get document chunk failed: {type(e).__name__}: {e}")
        raise AppError("获取文档分块失败") from e


@router.get(
    "/{document_id}/page-image",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.DOCUMENT_READ])),
    ],
)
async def get_document_page_image(
    document_id: str,
    page: int = Query(1, ge=1, le=5000, description="1-based PDF 页码"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Render a single PDF page as PNG base64 for citation bbox preview."""
    try:
        doc = await get_document_for_user(db, current_user, document_id)
        file_type = getattr(doc, "file_type", None)
        filename = str(getattr(doc, "filename", "") or "")
        is_pdf = (
            file_type == DocumentType.PDF
            or (isinstance(file_type, str) and file_type.lower() == DocumentType.PDF.value)
            or filename.lower().endswith(".pdf")
        )
        if not is_pdf:
            raise ValidationError("仅支持 PDF 文档原页预览", error_code="NOT_A_PDF_DOCUMENT")

        meta, err_code, _err_msg = await render_stored_pdf_page(doc.file_path, page)
        if err_code is not None or meta is None:
            if err_code == "page_out_of_range":
                raise ValidationError(
                    "页码超出 PDF 总页数范围",
                    error_code="PAGE_OUT_OF_RANGE",
                )
            if err_code == "validation_error":
                raise ValidationError(
                    "页码或 PDF 参数无效",
                    error_code="VALIDATION_ERROR",
                )
            if err_code == "payload_too_large":
                raise PayloadTooLargeError(
                    "PDF 文件过大或资源超限，无法渲染原页预览",
                    error_code="PDF_TOO_LARGE",
                )
            if err_code == "render_busy":
                raise ServiceUnavailableError(
                    "PDF 渲染服务繁忙，请稍后重试",
                    error_code="PDF_RENDER_BUSY",
                )
            logger.error(
                "PDF page render failed for doc=%s page=%s code=%s",
                log_safe(doc.id),
                log_safe(page),
                log_safe(err_code),
            )
            raise AppError("PDF 页面渲染失败，请稍后重试", error_code="PDF_RENDER_FAILED")

        return {
            "success": True,
            "data": {
                "document_id": doc.id,
                "page_number": meta["page_number"],
                "page_count": meta["page_count"],
                "width": meta["width"],
                "height": meta["height"],
                "content_type": "image/png",
                "image_base64": meta["png_b64"],
            },
        }
    except (
        NotFoundError,
        AuthorizationError,
        ValidationError,
        PayloadTooLargeError,
        ServiceUnavailableError,
        AppError,
    ):
        raise
    except Exception as e:
        logger.error(
            "Get document page image failed for doc=%s: %s",
            log_safe(document_id),
            log_safe(type(e).__name__),
        )
        raise AppError("PDF 页面渲染失败，请稍后重试", error_code="PDF_RENDER_FAILED") from e


class ChunkOverrideUpdate(BaseModel):
    """人工修正请求体；viewer / org / document 均从服务端上下文派生。"""

    chunk_id: str = Field(..., min_length=1, max_length=36)
    text: str | None = Field(None, max_length=100_000)
    apply_to_retrieval: bool = False


class ChunkEnabledUpdate(BaseModel):
    chunk_id: str = Field(..., min_length=1, max_length=36)
    enabled: bool


@router.get(
    "/{document_id}/chunks",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.DOCUMENT_READ])),
    ],
)
async def list_document_chunks(
    document_id: str,
    page: int = Query(1, ge=1, le=1_000_000),
    page_size: int = Query(20, ge=1, le=100),
    enabled: bool | None = Query(None),
    override_state: str | None = Query(None, pattern="^(active|draft|disabled)$"),
    q: str | None = Query(None, max_length=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """分页浏览单篇文档的 chunk；组织/ACL 与 viewer 上下文一律服务端派生。"""
    try:
        return await browse_chunks(
            db,
            current_user,
            document_id,
            page=page,
            page_size=page_size,
            enabled=enabled,
            override_state=override_state,
            query=q,
        )
    except (NotFoundError, AuthorizationError, ValidationError):
        raise
    except Exception as e:
        logger.error(f"List document chunks failed: {type(e).__name__}: {e}")
        raise AppError("获取文档分块列表失败") from e


@router.put(
    "/{document_id}/chunks/override",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:write")),
        Depends(permission_required([PermissionType.DOCUMENT_UPDATE])),
    ],
)
async def put_chunk_override(
    document_id: str,
    body: ChunkOverrideUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """人工修正检索文本（独立 override 记录，不覆盖 parser 原文/证据哈希）。"""
    try:
        item = await upsert_chunk_override(
            db,
            current_user,
            document_id,
            body.chunk_id,
            text=body.text,
            apply_to_retrieval=body.apply_to_retrieval,
        )
        return {"success": True, "data": item}
    except (NotFoundError, AuthorizationError, ValidationError):
        raise
    except Exception as e:
        logger.error(f"Upsert chunk override failed: {type(e).__name__}: {e}")
        raise AppError("保存分块人工修正失败") from e


@router.patch(
    "/{document_id}/chunks/enabled",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:write")),
        Depends(permission_required([PermissionType.DOCUMENT_UPDATE])),
    ],
)
async def patch_chunk_enabled(
    document_id: str,
    body: ChunkEnabledUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """分块级启停：同步刷 ES 字段，立即影响检索。"""
    try:
        item = await set_chunk_enabled(
            db, current_user, document_id, body.chunk_id, enabled=body.enabled
        )
        return {"success": True, "data": item}
    except (NotFoundError, AuthorizationError, ValidationError):
        raise
    except Exception as e:
        logger.error(f"Set chunk enabled failed: {type(e).__name__}: {e}")
        raise AppError("更新分块启停状态失败") from e


@router.delete(
    "/{document_id}/chunks/override",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:write")),
        Depends(permission_required([PermissionType.DOCUMENT_UPDATE])),
    ],
)
async def delete_chunk_override(
    document_id: str,
    chunk_id: str = Query(..., min_length=1, max_length=36),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """撤销人工修正，恢复 parser 检索文本与 provenance 标记。"""
    try:
        item = await reset_chunk_override(db, current_user, document_id, chunk_id)
        return {"success": True, "data": item}
    except (NotFoundError, AuthorizationError, ValidationError):
        raise
    except Exception as e:
        logger.error(f"Reset chunk override failed: {type(e).__name__}: {e}")
        raise AppError("撤销分块人工修正失败") from e


class DocumentEnableUpdate(BaseModel):
    """文档启停请求体。"""

    enabled: bool


@router.patch(
    "/{document_id}/enabled",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:write")),
        Depends(permission_required([PermissionType.DOCUMENT_UPDATE])),
    ],
)
async def set_document_enabled(
    document_id: str,
    body: DocumentEnableUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """启用 / 停用文档（停用后不参与检索召回，内容与索引保留）。

    对标 RAGFlow / Dify / FastGPT 的文档启停：合同旧版本、过期制度需要
    「留档但不污染召回」。只改 PostgreSQL/MySQL 的 ``is_enabled`` 与 ES
    的 chunk 字段，不触碰解析产物与向量。
    """
    try:
        doc = await get_document_for_user(db, current_user, document_id)

        # ES 先行：检索 filter 读的是 **ES 字段**（不是 DB）。若先改 DB 再刷 ES
        # 而 ES 失败，用户会看到「已停用」但文档仍被召回——正是本功能要消灭的
        # 状态。故 ES 失败即整体失败（DB 不动），让用户重试。
        try:
            await ElasticsearchTools.update_documents_by_query(
                query={"term": {"document_id": document_id}},
                script={
                    "source": "ctx._source.is_enabled = params.enabled",
                    "params": {"enabled": bool(body.enabled)},
                },
            )
        except Exception as es_err:
            raise AppError(f"同步检索索引失败，请稍后重试: {es_err}") from es_err

        doc.is_enabled = bool(body.enabled)
        await db.commit()

        # 清本组织检索缓存并 bump ACL 代次：停用/启用必须立刻生效，不能等
        # TTL。batch49：viewer 分域键含组织代次，仅清空 Redis 前缀不足以保证
        # 多 worker 的旧键不可达——必须推进代次。
        try:
            from app.rag.cache import clear_all_for_org

            await clear_all_for_org(doc.organization_id)
        except Exception as cache_err:
            logger.warning(
                "文档启停后清理检索缓存失败（org=%s）: %s", doc.organization_id, cache_err
            )

        return {
            "success": True,
            "data": {"id": document_id, "is_enabled": bool(body.enabled)},
        }
    except (AppError, NotFoundError, AuthorizationError):
        raise
    except Exception as e:
        raise AppError(f"更新文档启停状态失败: {str(e)}") from e


@router.put(
    "/{document_id}/review-meta",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:write")),
        Depends(permission_required([PermissionType.DOCUMENT_UPDATE])),
    ],
)
async def put_document_review_meta(
    document_id: str,
    body: ReviewMetaUpsert,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """注册/更新文档核验身份（角色/版本族/版本序/哈希）。

    content_sha256 由服务端从 MinIO 对象流式计算，客户端不可伪造。
    """
    try:
        doc = await get_document_for_user(db, current_user, document_id)
        meta = await upsert_review_meta(
            db,
            doc,
            ReviewMetaInput(**body.model_dump()),
            current_user.id,
        )
        return {"success": True, "data": meta_to_dict(meta)}
    except (NotFoundError, AuthorizationError):
        raise
    except AppError:
        raise
    except Exception as e:
        logger.error(f"Register review meta failed: {type(e).__name__}: {e}")
        raise AppError("注册文档核验身份失败") from e


@router.get(
    "/{document_id}/readiness",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.DOCUMENT_READ])),
    ],
)
async def get_document_review_readiness(
    document_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """说明文档能否用于核验：reviewable/blocked + 原因码与覆盖率。"""
    try:
        doc = await get_document_for_user(db, current_user, document_id)
        readiness = await compute_readiness(db, doc)
        return {"success": True, "data": readiness_to_dict(readiness)}
    except (NotFoundError, AuthorizationError):
        raise
    except AppError:
        raise
    except Exception as e:
        logger.error(f"Compute review readiness failed: {type(e).__name__}: {e}")
        raise AppError("获取文档核验可用性失败") from e


@router.get(
    "/{document_id}/evidence",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.DOCUMENT_READ])),
    ],
)
async def get_document_evidence(
    document_id: str,
    clause_no: int | None = Query(None, ge=1, description="条款号（第 N 条定义位）"),
    section_no: str | None = Query(None, max_length=32, description="章节号（如 2.3）"),
    q: str | None = Query(None, max_length=200, description="原文关键字"),
    limit: int = Query(5, ge=1, le=20),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """只读 parser 原文证据；legacy 文档显式 409，绝不回退检索文本。"""
    try:
        doc = await get_document_for_user(db, current_user, document_id)
        result = await query_evidence(
            db,
            doc,
            clause_no=clause_no,
            section_no=section_no,
            query=q,
            limit=limit,
            offset=offset,
        )
        return {"success": True, "data": evidence_to_dict(result)}
    except (NotFoundError, AuthorizationError):
        raise
    except SourceProvenanceUnavailableError as e:
        raise ConflictError(
            "知识库原文尚未完成迁移，无法提供原文证据；请先重建相关文档",
            error_code="SOURCE_ORIGINAL_UNAVAILABLE",
            detail=e.as_dict(),
        ) from e
    except AppError:
        raise
    except Exception as e:
        logger.error(f"Query document evidence failed: {type(e).__name__}: {e}")
        raise AppError("获取文档原文证据失败") from e


async def _get_document_download_url(
    db: AsyncSession,
    current_user: User,
    document_id: str,
) -> tuple[Document, str]:
    """在同一辅助内完成文档授权与短签名，防止新旧入口权限漂移。"""
    doc = await get_document_for_user(db, current_user, document_id)
    url = minio_client.get_presigned_url(
        normalize_object_name(doc.file_path),
        expires=DOCUMENT_DOWNLOAD_URL_EXPIRES,
    )
    return doc, url


@router.get(
    "/{document_id}/download-url",
    response_model=DocumentDownloadUrlResponse,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.DOCUMENT_READ])),
    ],
)
async def get_document_download_url(
    document_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        doc, url = await _get_document_download_url(db, current_user, document_id)
        return DocumentDownloadUrlResponse(
            data=DocumentDownloadUrl(
                downloadUrl=url,
                filename=doc.filename,
                expiresIn=int(DOCUMENT_DOWNLOAD_URL_EXPIRES.total_seconds()),
            )
        )
    except (NotFoundError, AuthorizationError):
        raise
    except Exception as e:
        logger.error(f"Get document download URL failed: {str(e)}")
        raise AppError("获取下载链接失败")


@router.get(
    "/{document_id}/download",
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.DOCUMENT_READ])),
    ],
)
async def download_document(
    document_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        _doc, url = await _get_document_download_url(db, current_user, document_id)
        return RedirectResponse(url=url)
    except (NotFoundError, AuthorizationError):
        raise
    except Exception as e:
        logger.error(f"Download document failed: {str(e)}")
        raise AppError("下载文档失败")


class AuthorizedUsersUpdate(BaseModel):
    """私有文档的授权名单（全量替换语义，避免并发增删产生竞态）。"""

    user_ids: list[int] = Field(default_factory=list, max_length=200)


def _can_manage_document_acl(user: User, doc: Document, is_admin: bool) -> bool:
    """文档所有者或组织管理员可管理授权名单（超管由 is_admin 覆盖）。"""
    return bool(is_admin or doc.uploaded_by == user.id)


@router.get(
    "/{document_id}/authorized-users",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.DOCUMENT_READ])),
    ],
)
async def get_document_authorized_users(
    document_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """列出私有文档的显式授权用户（公共文档返回空名单）。"""
    try:
        doc = await get_document_for_user(db, current_user, document_id)
        if not _is_private(doc):
            return {"success": True, "data": {"document_id": document_id, "users": []}}
        admin = await is_org_admin(db, current_user, doc.organization_id)
        if not _can_manage_document_acl(current_user, doc, admin):
            raise AuthorizationError("仅文档所有者或组织管理员可查看授权名单")

        rows = (
            await db.execute(
                sa_select(User.id, User.username)
                .join(DocumentAcl, DocumentAcl.subject_id == User.id)
                .where(DocumentAcl.document_id == document_id)
            )
        ).all()
        return {
            "success": True,
            "data": {
                "document_id": document_id,
                "users": [{"id": r.id, "username": r.username} for r in rows],
            },
        }
    except (NotFoundError, AuthorizationError):
        raise
    except Exception as e:
        raise AppError(f"获取文档授权名单失败: {str(e)}") from e


@router.put(
    "/{document_id}/authorized-users",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:write")),
        Depends(permission_required([PermissionType.DOCUMENT_UPDATE])),
    ],
)
async def put_document_authorized_users(
    document_id: str,
    body: AuthorizedUsersUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """全量替换私有文档的授权用户名单；公共文档拒绝（先切为私有再授权）。"""
    try:
        doc = await get_document_for_user(db, current_user, document_id)
        admin = await is_org_admin(db, current_user, doc.organization_id)
        if not _can_manage_document_acl(current_user, doc, admin):
            raise AuthorizationError("仅文档所有者或组织管理员可修改授权名单")
        if not _is_private(doc):
            raise AppError("公共文档无需授权，请先将可见性改为私有")

        # 去重 + 排除所有者自身（所有者天然可见，不需要授权行）
        wanted = {uid for uid in body.user_ids if uid and uid != doc.uploaded_by}
        existing = set(
            (
                await db.execute(
                    sa_select(DocumentAcl.subject_id).where(
                        DocumentAcl.document_id == document_id,
                        DocumentAcl.subject_type == "user",
                    )
                )
            )
            .scalars()
            .all()
        )
        to_remove = existing - wanted
        to_add = wanted - existing
        if to_remove:
            await db.execute(
                sa_delete(DocumentAcl).where(
                    DocumentAcl.document_id == document_id,
                    DocumentAcl.subject_type == "user",
                    DocumentAcl.subject_id.in_(to_remove),
                )
            )
        for uid in to_add:
            db.add(
                DocumentAcl(
                    id=str(uuid.uuid4()),
                    document_id=document_id,
                    subject_type="user",
                    subject_id=uid,
                )
            )
        from app.services.document_acl import (
            build_document_acl_principals,
            sync_document_acl_in_es,
        )

        old_principals = build_document_acl_principals(
            doc.organization_id, doc.visibility, doc.uploaded_by, existing
        )
        new_principals = build_document_acl_principals(
            doc.organization_id, doc.visibility, doc.uploaded_by, wanted
        )
        strict_acl_sync = bool(getattr(settings, "ES_IN_PLACE_ACL_ENABLED", False))
        # C3: flush before touching ES so FK/unique violations abort cleanly without ES divergence.
        await db.flush()
        try:
            synced = await sync_document_acl_in_es(
                document_id,
                new_principals,
                strict=strict_acl_sync,
            )
        except Exception:
            await db.rollback()
            if strict_acl_sync:
                from app.core.log_safety import log_safe

                granted_added = set(new_principals) - set(old_principals)
                if granted_added:
                    comp_ok = await sync_document_acl_in_es(
                        document_id,
                        old_principals,
                        strict=False,
                        skip_if_uninitialized=False,
                        require_no_conflicts=True,
                    )
                    if not comp_ok:
                        logger.error(
                            "文档授权 ES 严格同步失败且补偿回滚失败，可能存在部分授权漂移，请立即对账（document_id=%s）",
                            log_safe(document_id),
                        )
                else:
                    logger.error(
                        "文档授权 ES 严格同步失败，已回滚 DB；若存在部分批次写入请立即对账（document_id=%s）",
                        log_safe(document_id),
                    )
            raise
        try:
            await db.commit()
        except Exception:
            await db.rollback()
            if synced:
                comp_ok = await sync_document_acl_in_es(
                    document_id,
                    old_principals,
                    strict=False,
                    skip_if_uninitialized=False,
                    require_no_conflicts=True,
                )
                if not comp_ok:
                    from app.core.log_safety import log_safe

                    logger.error(
                        "文档授权 DB 提交失败且 ES 补偿回滚失败，请立即对账（document_id=%s）",
                        log_safe(document_id),
                    )
            raise

        # ACL 撤权/授权后必须让旧检索与答案缓存退出命中：无 viewer 的组织级
        # 条目此前只靠 TTL 过期，撤权后仍可能命中含私有 chunk 的结果。
        try:
            from app.rag.cache import clear_all_for_org

            await clear_all_for_org(doc.organization_id)
        except Exception as cache_err:
            logger.warning(
                "文档授权变更后清理缓存失败（org=%s）: %s", doc.organization_id, cache_err
            )

        # 授权变更必须留痕（管理员可替换他人私有文档的授权名单，需可审计）
        try:
            await audit_service.log_activity(
                user_id=current_user.id,
                action="update_document_acl",
                target_type="document",
                target_id=document_id,
                detail=f"authorized_user_ids={sorted(wanted)}",
                db=db,
            )
        except Exception:
            # 静态日志：document_id 来自请求路径，异常可回显 user_ids ——
            # 一律不拼进日志，避免日志注入告警。
            logger.warning("文档授权审计写入失败")

        return await get_document_authorized_users(document_id, db, current_user)
    except (NotFoundError, AuthorizationError):
        raise
    except AppError:
        raise
    except Exception as e:
        raise AppError(f"更新文档授权名单失败: {str(e)}") from e
