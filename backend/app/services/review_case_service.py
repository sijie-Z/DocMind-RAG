"""核验案件、核验项与证据快照（合同核验场景 Batch 2）。

口径（与 ``_scratch/orchestration/audit_contract_review_gap_20261027.md`` 对齐）：

- 建案只接受同组织、角色正确、同版本族且版本序递增的三份文档；任一份
  readiness 不是 ``reviewable``（legacy/未索引/解析失败/缺核验身份）时案件以
  ``blocked`` 落库并带原因码；``blocked`` 不允许选择证据，更不可能完成；
- 证据快照只从 ``DocumentChunk.original_text`` 抓取（写入方标记必须是
  ``parser_original``），行内固化 quote / quote_sha256 / document_sha256 与
  clause/page/字符区间；文档 rebuild 后按实时正文哈希比对标注
  ``live_source_stale``，绝不用新正文悄悄替换快照；
- 建案时的候选证据是确定性关键词发现，不是条款抽取/对齐（Batch 3 才做），
  也不是法律判断；人工改选/确认在后续批次的工作台完成；
- 本模块不依赖 ES/LLM，全部从 DB 分块行读取。
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import case, func, or_, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db_conflicts import is_retryable_mysql_conflict
from app.core.security import get_user_org_id, is_platform_admin_unbound
from app.exceptions import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from app.models.document import Document, DocumentChunk
from app.models.organization import user_organization
from app.models.review import (
    REVIEW_CASE_STATUSES,
    REVIEW_SIDES,
    ReviewCase,
    ReviewEvidence,
    ReviewItem,
)
from app.models.user import User
from app.models.user_audit import UserActivityLog
from app.rag.source_provenance import PARSER_ORIGINAL, SourceProvenanceUnavailableError
from app.services.clause_refs import extract_clause_fields
from app.services.review_checklist import load_checklist
from app.services.review_document_service import (
    MAX_EVIDENCE_SCAN_CHUNKS,
    READINESS_REVIEWABLE,
    chunk_original_text,
    compute_readiness,
    get_review_meta,
    iter_chunks,
    meta_to_dict,
)
from app.services.review_explanation_service import derive_explanation, derive_severity
from app.services.review_rule_snapshot import attach_snapshot, case_rule_metadata

CHECKLIST_VERSIONS = ("v1",)
# 允许选择/改选证据的案件状态；blocked 必须先把文档/身份问题修好。
SELECTABLE_CASE_STATUSES = ("ready", "in_review")
# 归档出口（Batch 7）：只有终态可归档；归档后写操作冻结、不再阻止文档删除。
ARCHIVABLE_CASE_STATUSES = ("blocked", "completed")
# 每个（核验项, 文档侧）建案时最多抓多少条候选证据：候选只是发现线索，
# 人工选择由后续工作台完成；上限保证建案扫描有界。
EVIDENCE_CANDIDATES_PER_ITEM_SIDE = 3
# 人工可选择/改选的证据角色（candidate 只由建案抓取产生）。
HUMAN_EVIDENCE_ROLES = ("main", "condition", "exception", "cross_ref")
# 关键词是「候选发现」而非条款抽取：宁多勿漏，只做原文 contains 匹配，
# 命中结果一律以 candidate 身份落库，不宣称为某个条款的定论。
ITEM_KEYWORDS: dict[str, tuple[str, ...]] = {
    "payment_term": ("付款", "支付", "账期", "价款", "货款", "结算"),
    "start_condition": ("起算", "起计", "自收到", "收到发票", "对账单", "验收合格"),
    "acceptance_invoice": ("验收", "发票", "对账"),
    "exception": ("例外", "暂缓", "除外", "另行约定", "补充协议", "不可抗力"),
}


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _quote_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _case_document_id(case: ReviewCase, side: str) -> str:
    return {
        "policy": case.policy_document_id,
        "base": case.base_document_id,
        "revised": case.revised_document_id,
    }[side]


async def _user_in_organization(session: AsyncSession, user_id: int, org_id: int) -> bool:
    """用户的主组织或多组织成员关系之一命中即可（与组织成员语义一致）。"""
    primary = (
        await session.execute(
            select(User.id).where(User.id == user_id, User.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if primary is not None:
        return True
    membership = (
        await session.execute(
            select(user_organization.c.user_id).where(
                user_organization.c.user_id == user_id,
                user_organization.c.organization_id == org_id,
            )
        )
    ).scalar_one_or_none()
    return membership is not None


async def get_case_for_user(session: AsyncSession, current_user: User, case_id: str) -> ReviewCase:
    """按 id 加载案件并做组织隔离；非未绑定平台超管跨组织一律 403。

    V4-H3：组织绑定超管 Key 不是全局旁路——它必须按绑定组织做组织
    相等性校验，并继续执行私有文档 ACL 检查。
    """
    case = await session.get(ReviewCase, case_id)
    if case is None:
        raise NotFoundError("核验案件不存在", resource="review_case", resource_id=case_id)
    if not is_platform_admin_unbound(current_user):
        org_id = get_user_org_id(current_user)
        if org_id is None or case.organization_id != org_id:
            raise AuthorizationError("无权访问该核验案件")

        # 文档级 ACL：案件引用三份文档的原文证据快照，读取/导出都必须
        # 确认当前用户对三份文档均有可见权（否则可经案件导出拿到他人
        # 私有条款原文）。文档已删除时快照仍可读，跳过校验。
        from app.services.document_acl import get_blocked_document_ids

        doc_ids = {
            case.policy_document_id,
            case.base_document_id,
            case.revised_document_id,
        }
        blocked = set(
            await get_blocked_document_ids(session, case.organization_id, current_user.id)
        )
        if doc_ids & blocked:
            raise NotFoundError("核验案件不存在", resource="review_case", resource_id=case_id)
    return case


async def create_case(
    session: AsyncSession,
    *,
    docs: dict[str, Document],
    title: str,
    checklist_version: str,
    created_by: int,
    assignee_id: int | None = None,
    template_id: str | None = None,
    template_version_no: int | None = None,
) -> ReviewCase:
    """建案：校验三份文档身份/readiness，生成核验项并快照候选证据。

    校验失败不让请求失败，而是把案件以 ``blocked`` 落库并记录原因码——
    用户需要看到「为什么不能核验」，而不是一个报错后什么都没有。

    规则来源二选一：
    - 指定 ``template_id``（可选 ``template_version_no``，缺省取最新版）：
      规则项来自该不可变版本，并**继续**固化为 ``ReviewRuleSet`` 快照；
      案件同时记录模板/版本溯源指针。后续模板编辑不影响本案件。
    - 未指定模板：沿用进程级 checklist（默认 4 项 + ``REVIEW_CHECKLIST_JSON``），
      行为与父版本完全一致。
    """
    if not title or not title.strip():
        raise ValidationError("案件标题不能为空", field="title")
    if checklist_version not in CHECKLIST_VERSIONS:
        raise ValidationError(
            f"未知核验清单版本: {checklist_version!r}",
            field="checklist_version",
        )
    if set(docs) != set(REVIEW_SIDES):
        raise ValidationError("必须同时提供 policy/base/revised 三份文档")
    document_ids = [docs[side].id for side in REVIEW_SIDES]
    if len(set(document_ids)) != len(REVIEW_SIDES):
        raise ValidationError("政策/基准/修订三份文档必须互不相同")
    org_id = docs["base"].organization_id
    if any(doc.organization_id != org_id for doc in docs.values()):
        raise ValidationError("三份文档必须属于同一组织")
    if assignee_id is not None:
        assignee = await session.get(User, assignee_id)
        if (
            assignee is None
            or not assignee.is_active
            or not await _user_in_organization(session, assignee_id, org_id)
        ):
            # 统一文案：不区分「不存在 / 外组织 / 停用」，避免跨租户用户 id 探测。
            raise ValidationError("assignee_id 指向的用户不存在或不属于本组织", field="assignee_id")

    # 模板版本规则在建案前解析（组织隔离、归档与内容哈希校验都在服务层完成）；
    # 未指定模板时走进程级 checklist，行为与父版本一致。
    selected_template = None
    selected_version = None
    if template_id is not None:
        from app.services.review_template_service import resolve_template_items

        selected_template, selected_version, checklist = await resolve_template_items(
            session,
            organization_id=org_id,
            template_id=template_id,
            version_no=template_version_no,
        )
    else:
        checklist = load_checklist()

    metas = {side: await get_review_meta(session, docs[side].id) for side in REVIEW_SIDES}
    readiness = {side: await compute_readiness(session, docs[side]) for side in REVIEW_SIDES}

    blocking_reasons = _collect_blocking_reasons(metas, readiness)
    snapshot = {
        side: _document_snapshot(docs[side], metas[side], readiness[side]) for side in REVIEW_SIDES
    }

    # Batch 5 并发收口：在插入案件行之前对三份文档做加锁复核（当前读）。
    # 先锁 documents 再写 review_case，与删除侧的锁序一致（documents →
    # review_case），避免与并发删除形成锁环；锁持有到 commit 保证互斥。
    try:
        # 强制走 PRIMARY：若锁定读由任一二级索引驱动（如 ix_documents_status），
        # InnoDB 会先锁二级索引条目再锁主键行，而并发 DELETE 持主键行后要删
        # 二级索引条目——两者锁序相反即 1213（Batch 10 在真实 MySQL 上实测，
        # 去掉冗余 ix_documents_id 后优化器改用 ix_documents_status 复现同一死锁）。
        # 只锁主键行后，建案与删除在同一个锁对象上排队，等待方向唯一。
        locked_ids = set(
            (
                await session.execute(
                    select(Document.id)
                    .where(Document.id.in_([docs[side].id for side in REVIEW_SIDES]))
                    .with_hint(Document, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        missing = [side for side in REVIEW_SIDES if docs[side].id not in locked_ids]
        if missing:
            await session.rollback()
            raise ConflictError(
                "案件引用的文档已被删除，请重新选择文档建案",
                error_code="REVIEW_DOCUMENT_UNAVAILABLE",
                detail={"missing_sides": missing},
            )
        case = ReviewCase(
            id=str(uuid.uuid4()),
            organization_id=org_id,
            title=title.strip(),
            policy_document_id=docs["policy"].id,
            base_document_id=docs["base"].id,
            revised_document_id=docs["revised"].id,
            checklist_version=checklist_version,
            # 模板溯源指针：规则内容已在下方的不可变快照中冻结，这两列只用于
            # 回溯「这个案件来自哪个模板版本」，不参与读取/分析/导出决策。
            template_id=selected_template.id if selected_template is not None else None,
            template_version_no=(
                int(selected_version.version_no) if selected_version is not None else None
            ),
            status="blocked" if blocking_reasons else "ready",
            blocking_reasons=blocking_reasons,
            readiness_snapshot=snapshot,
            created_by=created_by,
            assignee_id=assignee_id,
            lock_version=1,
        )
        session.add(case)
        # 规则快照与建案在同一事务落库：旧规则配置变更不影响此案件的复现/审计。
        # 模板建案同样走 attach_snapshot：模板只提供规则内容，冻结方式不变。
        await attach_snapshot(session, case, checklist)
        items = {}
        for ordinal, entry in enumerate(checklist, start=1):
            item = ReviewItem(
                id=str(uuid.uuid4()),
                case_id=case.id,
                item_key=entry.key,
                ordinal=ordinal,
                status="pending",
            )
            session.add(item)
            items[entry.key] = item
        if case.status == "ready":
            await _capture_candidates(
                session, case, items, docs, metas, {e.key: e.keywords for e in checklist}
            )
        await session.commit()
    except ConflictError:
        raise
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError("核验案件创建冲突，请重试", error_code="REVIEW_CASE_CONFLICT") from exc
    except OperationalError as exc:
        # 防御性映射：即使未来出现新的索引锁序颠倒（1213），也返回可重试的
        # 409 而不是 500。根因修复见迁移 025（去掉冗余 ix_documents_id）。
        if not is_retryable_mysql_conflict(exc):
            raise
        await session.rollback()
        raise ConflictError(
            "建案与并发操作冲突，请重试", error_code="REVIEW_CASE_CONFLICT"
        ) from exc
    await session.refresh(case)
    return case


def _collect_blocking_reasons(metas: dict[str, Any], readiness: dict[str, Any]) -> list[str]:
    """把身份/readiness 问题统一成 ``side:reason`` 原因码（保持顺序去重）。"""
    reasons: list[str] = []

    def _add(code: str) -> None:
        if code not in reasons:
            reasons.append(code)

    for side in REVIEW_SIDES:
        meta = metas[side]
        if meta is None:
            _add(f"{side}:missing_version_meta")
        else:
            allowed_roles = ("policy", "template") if side == "policy" else ("contract",)
            if meta.doc_role not in allowed_roles:
                _add(f"{side}:wrong_role")
        if readiness[side].status != READINESS_REVIEWABLE:
            for reason in readiness[side].blocking_reasons:
                _add(f"{side}:{reason}")

    base_meta, revised_meta = metas["base"], metas["revised"]
    if (
        base_meta is not None
        and revised_meta is not None
        and base_meta.doc_role == "contract"
        and revised_meta.doc_role == "contract"
    ):
        if base_meta.family_key != revised_meta.family_key:
            _add("family_mismatch")
        elif (
            base_meta.version_seq is not None
            and revised_meta.version_seq is not None
            and base_meta.version_seq >= revised_meta.version_seq
        ):
            _add("version_order")
    return reasons


def _document_snapshot(doc: Document, meta: Any, readiness: Any) -> dict[str, Any]:
    meta_dict = meta_to_dict(meta)
    return {
        "document_id": doc.id,
        "filename": doc.filename,
        "doc_role": meta_dict["doc_role"] if meta_dict else None,
        "family_key": meta_dict["family_key"] if meta_dict else None,
        "version_label": meta_dict["version_label"] if meta_dict else None,
        "version_seq": meta_dict["version_seq"] if meta_dict else None,
        "effective_from": meta_dict["effective_from"] if meta_dict else None,
        "effective_to": meta_dict["effective_to"] if meta_dict else None,
        "content_sha256": meta_dict["content_sha256"] if meta_dict else None,
        # 文档处理指纹：即使某一侧没有任何证据行，rebuild 也能被发现。
        "parsed_at": _iso(doc.parsed_at),
        "indexed_at": _iso(doc.indexed_at),
        "readiness": {
            "status": readiness.status,
            "blocking_reasons": readiness.blocking_reasons,
            "warnings": readiness.warnings,
            "total_chunks": readiness.total_chunks,
            "original_text_chunks": readiness.original_text_chunks,
            "page_number_chunks": readiness.page_number_chunks,
            "clause_candidate_chunks": readiness.clause_candidate_chunks,
            "legacy_chunk_count": readiness.legacy_chunk_count,
        },
    }


def _new_evidence_row(
    *,
    case: ReviewCase,
    item_id: str,
    side: str,
    role: str,
    selected: bool,
    document_id: str,
    meta: Any,
    chunk_id: str,
    chunk_index: int,
    quote: str,
    page_number: int | None,
    char_start: int | None,
    char_end: int | None,
) -> ReviewEvidence:
    fields = extract_clause_fields(quote)
    return ReviewEvidence(
        id=str(uuid.uuid4()),
        case_id=case.id,
        item_id=item_id,
        side=side,
        role=role,
        selected=selected,
        document_id=document_id,
        doc_role=meta.doc_role,
        doc_version_label=meta.version_label,
        doc_version_seq=meta.version_seq,
        document_sha256=meta.content_sha256,
        chunk_id_at_capture=chunk_id,
        chunk_index=chunk_index,
        clause_no=fields["clause_no"],
        section_no=fields["section_no"],
        page_number=page_number,
        char_start=char_start,
        char_end=char_end,
        quote_text=quote,
        quote_sha256=_quote_sha256(quote),
        text_provenance=PARSER_ORIGINAL,
        captured_at=_now(),
    )


async def _capture_candidates(
    session: AsyncSession,
    case: ReviewCase,
    items: dict[str, ReviewItem],
    docs: dict[str, Document],
    metas: dict[str, Any],
    keywords_by_item: dict[str, tuple[str, ...]] | None = None,
) -> None:
    """建案时做一次有界的关键词发现，把命中原文快照成 candidate 证据行。

    只对 reviewable 的三份文档执行（ready 案件才走到这里），每份文档一次
    顺序扫描，命中数达到上限或扫到硬上限即停。
    """

    async def _scan_side(side: str) -> None:
        counters = {key: EVIDENCE_CANDIDATES_PER_ITEM_SIDE for key in items}
        async for chunk in iter_chunks(session, docs[side].id, max_chunks=MAX_EVIDENCE_SCAN_CHUNKS):
            quote = chunk_original_text(chunk)
            if quote is None:
                continue
            lowered = quote.lower()
            keyword_source = keywords_by_item or ITEM_KEYWORDS
            for item_key in items:
                if counters.get(item_key, 0) <= 0:
                    continue
                keywords = keyword_source.get(item_key) or ITEM_KEYWORDS.get(item_key) or ()
                if not keywords or not any(keyword in lowered for keyword in keywords):
                    continue
                counters[item_key] -= 1
                session.add(
                    _new_evidence_row(
                        case=case,
                        item_id=items[item_key].id,
                        side=side,
                        role="candidate",
                        selected=False,
                        document_id=docs[side].id,
                        meta=metas[side],
                        chunk_id=chunk.id,
                        chunk_index=chunk.chunk_index,
                        quote=quote,
                        page_number=chunk.page_number,
                        char_start=chunk.start_pos,
                        char_end=chunk.end_pos,
                    )
                )
            if all(value <= 0 for value in counters.values()):
                return

    # 顺序执行：SQLite 单连接/网关场景下并发扫描没有收益，还会让 ORM 会话
    # 的加分页游标相互穿插。三份文档的扫描规模由 MAX_EVIDENCE_SCAN_CHUNKS 限定。
    for side in REVIEW_SIDES:
        await _scan_side(side)


async def select_evidence(
    session: AsyncSession,
    case: ReviewCase,
    item: ReviewItem,
    *,
    side: str,
    chunk_id: str,
    role: str,
    selected: bool,
) -> ReviewEvidence:
    """人工选择/改选某条证据：从 realtime 分块抓原文并快照（legacy 显式拒绝）。"""
    # 与其他写路径一致：当前读锁定案件行后再校验，避免「载入时未归档、写入前被归档」
    # 的窄竞态绕过只读不变量；锁持有到本次证据写入 commit。
    case = await _lock_case_current(session, case)
    if case.archived_at is not None:
        raise ConflictError(
            "案件已归档：不能再选择证据",
            error_code="REVIEW_CASE_ARCHIVED",
            detail={"case_id": case.id, "status": case.status},
        )
    if case.status not in SELECTABLE_CASE_STATUSES:
        raise ConflictError(
            "当前案件状态不允许选择证据",
            error_code="REVIEW_CASE_NOT_READY",
            detail={"status": case.status},
        )
    if side not in REVIEW_SIDES:
        raise ValidationError(f"未知证据侧: {side!r}", field="side")
    if role not in HUMAN_EVIDENCE_ROLES:
        raise ValidationError(f"未知证据角色: {role!r}", field="role")

    document_id = _case_document_id(case, side)
    document = await session.get(Document, document_id)
    if document is None or document.organization_id != case.organization_id:
        raise ConflictError(
            "案件引用的文档已不存在，无法再选择证据",
            error_code="REVIEW_DOCUMENT_UNAVAILABLE",
            detail={"document_id": document_id, "side": side},
        )
    chunk = await session.get(DocumentChunk, chunk_id)
    if chunk is None or chunk.document_id != document_id:
        raise NotFoundError("文档分块不存在", resource="document_chunk", resource_id=chunk_id)
    quote = chunk_original_text(chunk)
    if quote is None:
        raise SourceProvenanceUnavailableError([document_id], unverified_count=1)
    meta = await get_review_meta(session, document_id)
    if meta is None:
        raise ConflictError(
            "文档缺少核验身份，无法快照证据",
            error_code="REVIEW_META_MISSING",
            detail={"document_id": document_id},
        )

    existing = (
        await session.execute(
            select(ReviewEvidence).where(
                ReviewEvidence.item_id == item.id,
                ReviewEvidence.side == side,
                ReviewEvidence.chunk_id_at_capture == chunk_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.selected = selected
        if selected:
            existing.role = role
        existing.updated_at = _now()
        row = existing
    else:
        row = _new_evidence_row(
            case=case,
            item_id=item.id,
            side=side,
            role=role,
            selected=selected,
            document_id=document_id,
            meta=meta,
            chunk_id=chunk.id,
            chunk_index=chunk.chunk_index,
            quote=quote,
            page_number=chunk.page_number,
            char_start=chunk.start_pos,
            char_end=chunk.end_pos,
        )
        session.add(row)
    try:
        await session.commit()
    except IntegrityError as exc:
        # 并发请求同时选择同一分块：DB 唯一约束是最后防线，映射为 409。
        await session.rollback()
        raise ConflictError("证据选择冲突，请重试", error_code="REVIEW_EVIDENCE_CONFLICT") from exc
    await session.refresh(row)
    return row


async def ensure_candidate_evidence(
    session: AsyncSession,
    case: ReviewCase,
    item: ReviewItem,
    *,
    side: str,
    document_id: str,
    meta: Any,
    chunk_id: str,
    chunk_index: int,
    quote: str,
    page_number: int | None,
    char_start: int | None,
    char_end: int | None,
) -> ReviewEvidence:
    """确保 (item, side, chunk) 有一条 candidate 证据；已存在则原样返回。

    供 Batch 3 分析在快照主条款时调用；不 commit（由调用方统一提交）。
    """
    existing = (
        await session.execute(
            select(ReviewEvidence).where(
                ReviewEvidence.item_id == item.id,
                ReviewEvidence.side == side,
                ReviewEvidence.chunk_id_at_capture == chunk_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    row = _new_evidence_row(
        case=case,
        item_id=item.id,
        side=side,
        role="candidate",
        selected=False,
        document_id=document_id,
        meta=meta,
        chunk_id=chunk_id,
        chunk_index=chunk_index,
        quote=quote,
        page_number=page_number,
        char_start=char_start,
        char_end=char_end,
    )
    session.add(row)
    return row


async def get_item_for_case(session: AsyncSession, case: ReviewCase, item_id: str) -> ReviewItem:
    item = await session.get(ReviewItem, item_id)
    if item is None or item.case_id != case.id:
        raise NotFoundError("核验项不存在", resource="review_item", resource_id=item_id)
    return item


async def get_evidence_for_user(
    session: AsyncSession, current_user: User, evidence_id: str
) -> tuple[ReviewEvidence, ReviewCase, ReviewItem]:
    """按证据 id 加载快照并做案件组织隔离（证据本身无 org 字段）。"""
    evidence = await session.get(ReviewEvidence, evidence_id)
    if evidence is None:
        raise NotFoundError("证据不存在", resource="review_evidence", resource_id=evidence_id)
    case = await get_case_for_user(session, current_user, evidence.case_id)
    item = await get_item_for_case(session, case, evidence.item_id)
    return evidence, case, item


async def evidence_detail(
    session: AsyncSession,
    evidence: ReviewEvidence,
    case: ReviewCase,
    item: ReviewItem,
) -> dict[str, Any]:
    """证据永久链接详情：快照为主体，当前 chunk/文档状态只描述、不改写快照。

    ``replay.can_highlight_current_chunk`` 为 false 时前端不得把当前文本当作
    证据高亮（stale 但 chunk 仍在时，新文本不能冒充旧证据）。
    """
    chunk = await session.get(DocumentChunk, evidence.chunk_id_at_capture)
    chunk_found = chunk is not None and chunk.document_id == evidence.document_id
    current_text = chunk.original_text if chunk_found else None
    chunk_matches = bool(
        current_text is not None and _quote_sha256(current_text) == evidence.quote_sha256
    )
    document = await session.get(Document, evidence.document_id)
    meta = await get_review_meta(session, evidence.document_id)
    states = await _document_states(session, case)
    state = states.get(evidence.side) or {}
    missing = document is None
    hash_changed = bool(meta is not None and meta.content_sha256 != evidence.document_sha256)
    version_changed = bool(
        meta is not None
        and (
            meta.doc_role != evidence.doc_role
            or meta.version_label != evidence.doc_version_label
            or meta.version_seq != evidence.doc_version_seq
        )
    )
    reasons: list[str] = []
    if not chunk_found:
        reasons.append("chunk_missing")
    elif not current_text:
        reasons.append("chunk_text_empty")
    elif not chunk_matches:
        reasons.append("chunk_text_changed")
    if missing:
        reasons.append("document_missing")
    if hash_changed:
        reasons.append("document_hash_changed")
    if version_changed:
        reasons.append("document_version_changed")
    if state.get("identity_changed"):
        reasons.append("document_identity_changed")

    evidence_data = evidence_to_dict(evidence, stale=bool(reasons))
    evidence_data["stale_reasons"] = reasons
    return {
        "evidence": evidence_data,
        "case": {
            "id": case.id,
            "title": case.title,
            "status": case.status,
            "archived_at": _iso(case.archived_at),
            "created_at": _iso(case.created_at),
        },
        "item": {
            "id": item.id,
            "item_key": item.item_key,
            "ordinal": item.ordinal,
            "change_type": item.change_type,
            "status": item.status,
        },
        "document": {
            "document_id": evidence.document_id,
            "filename": document.filename if document is not None else None,
            "missing": missing,
            "live_status": document.status.value if document is not None else None,
            "identity_changed": bool(state.get("identity_changed")),
            "document_hash_changed": hash_changed,
            "document_version_changed": version_changed,
            "document_sha256_live": meta.content_sha256 if meta is not None else None,
            "version_label_live": meta.version_label if meta is not None else None,
            "version_seq_live": meta.version_seq if meta is not None else None,
        },
        "live_chunk": {
            "found": chunk_found,
            "chunk_index": chunk.chunk_index if chunk_found else None,
            "text": current_text,
            "matches_snapshot": chunk_matches,
        },
        "replay": {
            # 徽标只表达「证据文本是否仍与当前分块一致」；文档版本/哈希/重处理
            # 等来源漂移通过 warnings 单独提示，不能把 same quote 说成已变化。
            "quote_unchanged": chunk_matches,
            "can_highlight_current_chunk": chunk_found and chunk_matches and not missing,
            "warnings": reasons,
        },
    }


async def _lock_case_current(session: AsyncSession, case: ReviewCase) -> ReviewCase:
    """当前读锁定案件行并返回最新值（MySQL RR 的 read view 规避）。

    先 commit 结束只读事务重建 read view，再 FOR UPDATE 读取最新行（与 Batch 4
    ``_lock_case`` 同一原因：普通 SELECT 建立旧快照后 FOR UPDATE 仍可能读到旧行）。
    """
    case_id = case.id
    await session.commit()
    fresh = (
        await session.execute(select(ReviewCase).where(ReviewCase.id == case_id).with_for_update())
    ).scalar_one_or_none()
    if fresh is None:
        raise ConflictError("核验案件已被删除", error_code="REVIEW_CASE_NOT_FOUND")
    await session.refresh(fresh)
    return fresh


async def archive_case(session: AsyncSession, case: ReviewCase, *, user_id: int) -> ReviewCase:
    """归档案件（只读终态）。仅 blocked/completed 可归档；归档不删除任何快照。"""
    fresh = await _lock_case_current(session, case)
    if fresh.archived_at is not None:
        raise ConflictError(
            "案件已归档",
            error_code="REVIEW_CASE_ALREADY_ARCHIVED",
            detail={"case_id": fresh.id, "archived_at": _iso(fresh.archived_at)},
        )
    if fresh.status not in ARCHIVABLE_CASE_STATUSES:
        raise ConflictError(
            "当前状态不允许归档（仅 blocked/completed 可归档）",
            error_code="REVIEW_CASE_NOT_ARCHIVABLE",
            detail={"case_id": fresh.id, "status": fresh.status},
        )
    fresh.archived_at = datetime.now(UTC)
    fresh.archived_by = user_id
    fresh.lock_version = (fresh.lock_version or 1) + 1
    # 审计与归档同事务（与 review_export_service 的 _audit 同模式）：独立
    # audit_service 会话在测试/多库环境下与请求会话不同源，且归档审计不应
    # 与状态变更脱节。
    session.add(
        UserActivityLog(
            user_id=user_id,
            action="archive_review_case",
            target_type="review_case",
            target_id=fresh.id,
            detail=f"status={fresh.status}; title={fresh.title}",
        )
    )
    await session.commit()
    await session.refresh(fresh)
    return fresh


_DECIDED_STATUSES = ("verified", "needs_human", "not_applicable")
# 与详情页「有变更」筛选同口径：仅条号变化（renumbered）也是差异。
_CHANGED_TYPES = ("modified", "added", "removed", "renumbered")


def _escape_like(value: str) -> str:
    """转义 LIKE 元字符，关键词里的 % / _ 只按字面匹配。"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def _item_stats_for_cases(
    session: AsyncSession, case_ids: list[str]
) -> dict[str, dict[str, Any]]:
    """一次分组查询取回当前页各案件的核验项进度与差异计数。"""
    if not case_ids:
        return {}
    rows = (
        await session.execute(
            select(
                ReviewItem.case_id,
                func.count(ReviewItem.id),
                func.sum(case((ReviewItem.status.in_(_DECIDED_STATUSES), 1), else_=0)),
                func.sum(case((ReviewItem.change_type.in_(_CHANGED_TYPES), 1), else_=0)),
                func.sum(case((ReviewItem.change_type == "unidentified", 1), else_=0)),
                func.sum(case((ReviewItem.status == "needs_human", 1), else_=0)),
                func.sum(case((ReviewItem.change_type.is_(None), 1), else_=0)),
            )
            .where(ReviewItem.case_id.in_(case_ids))
            .group_by(ReviewItem.case_id)
        )
    ).all()
    stats: dict[str, dict[str, Any]] = {}
    for (
        case_id,
        item_count,
        decided_count,
        changed_count,
        unidentified_count,
        needs_human_count,
        analysis_pending_count,
    ) in rows:
        stats[str(case_id)] = {
            "item_count": int(item_count or 0),
            "decided_count": int(decided_count or 0),
            "changed_count": int(changed_count or 0),
            "unidentified_count": int(unidentified_count or 0),
            "needs_human_count": int(needs_human_count or 0),
            "analysis_pending_count": int(analysis_pending_count or 0),
        }
    return stats


async def list_cases(
    session: AsyncSession,
    *,
    organization_id: int,
    status: str | None = None,
    archived: str = "active",
    q: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    if status is not None and status not in REVIEW_CASE_STATUSES:
        raise ValidationError(f"未知案件状态: {status!r}", field="status")
    if archived not in ("active", "archived", "all"):
        raise ValidationError(f"未知归档过滤: {archived!r}", field="archived")
    query_text = (q or "").strip()
    if len(query_text) > 200:
        raise ValidationError("搜索关键词不能超过 200 个字符", field="q")

    # 状态计数按「组织 + 归档 + 关键词」统计（不含状态本身），
    # 这样下拉里的数字始终表示其它筛选下的可选案件数。
    base_conditions = [ReviewCase.organization_id == organization_id]
    if archived == "active":
        base_conditions.append(ReviewCase.archived_at.is_(None))
    elif archived == "archived":
        base_conditions.append(ReviewCase.archived_at.is_not(None))
    if query_text:
        pattern = _escape_like(query_text)
        base_conditions.append(
            or_(
                ReviewCase.title.like(f"%{pattern}%", escape="\\"),
                ReviewCase.id.like(f"{pattern}%", escape="\\"),
            )
        )
    status_counts = {value: 0 for value in REVIEW_CASE_STATUSES}
    for row_status, row_count in (
        await session.execute(
            select(ReviewCase.status, func.count(ReviewCase.id))
            .where(*base_conditions)
            .group_by(ReviewCase.status)
        )
    ).all():
        if row_status in status_counts:
            status_counts[row_status] = int(row_count or 0)

    conditions = list(base_conditions)
    if status is not None:
        conditions.append(ReviewCase.status == status)
    total = int(
        (await session.execute(select(func.count(ReviewCase.id)).where(*conditions))).scalar() or 0
    )
    rows = (
        (
            await session.execute(
                select(ReviewCase)
                .where(*conditions)
                .order_by(ReviewCase.created_at.desc(), ReviewCase.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    item_stats = await _item_stats_for_cases(session, [row.id for row in rows])
    return {
        "items": [_case_summary(row, item_stats.get(row.id)) for row in rows],
        "status_counts": status_counts,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def _case_summary(case: ReviewCase, item_stats: dict[str, Any] | None = None) -> dict[str, Any]:
    snapshot = case.readiness_snapshot or {}
    stats = item_stats or {}
    item_count = int(stats.get("item_count", 0))
    analysis_pending_count = int(stats.get("analysis_pending_count", 0))
    return {
        "id": case.id,
        "title": case.title,
        "status": case.status,
        "checklist_version": case.checklist_version,
        "policy_document_id": case.policy_document_id,
        "base_document_id": case.base_document_id,
        "revised_document_id": case.revised_document_id,
        # 模板溯源（可空）：规则内容真源仍是 rule_snapshot_sha256，不是模板。
        "template_id": case.template_id,
        "template_version_no": case.template_version_no,
        "base_version_label": (snapshot.get("base") or {}).get("version_label"),
        "revised_version_label": (snapshot.get("revised") or {}).get("version_label"),
        "blocking_reasons": case.blocking_reasons or [],
        "item_count": item_count,
        "decided_count": int(stats.get("decided_count", 0)),
        "changed_count": int(stats.get("changed_count", 0)),
        "unidentified_count": int(stats.get("unidentified_count", 0)),
        "needs_human_count": int(stats.get("needs_human_count", 0)),
        "analysis_pending_count": analysis_pending_count,
        "all_analyzed": item_count > 0 and analysis_pending_count == 0,
        "created_by": case.created_by,
        "assignee_id": case.assignee_id,
        "created_at": _iso(case.created_at),
        "completed_at": _iso(case.completed_at),
        "archived_at": _iso(case.archived_at),
        "archived_by": case.archived_by,
    }


def summarize_items(items: list[ReviewItem]) -> dict[str, Any]:
    """按 change_type 汇总，并给出「能否宣称无差异」的判据。

    `has_undetermined` 为 True 时（存在 unidentified 或尚未分析项），
    界面/导出**不得**把案件呈现成"没有差异"——那正是把不确定说成没问题。
    """
    changed = added = removed = unidentified = undetermined = unchanged = 0
    undetermined_items: list[dict[str, Any]] = []
    for item in items:
        change_type = item.change_type
        if change_type is None:
            undetermined += 1
        elif change_type in ("modified", "renumbered"):
            changed += 1
        elif change_type == "added":
            added += 1
        elif change_type == "removed":
            removed += 1
        elif change_type == "unidentified":
            unidentified += 1
        elif change_type == "unchanged":
            # 「明确比过、没有差异」是判定结果，**不是**无法判定。
            # 漏掉这一支会让"已判清楚"的案件被算成 undetermined，
            # 界面于是对干净案件显示「需人工复核 / N 项无法判定」（逆向误报）。
            unchanged += 1
        else:
            # 未知取值按"未判定"处理，宁可保守也不当成无变化
            undetermined += 1

        if change_type is None or change_type == "unidentified":
            undetermined_items.append(
                {
                    "item_key": item.item_key,
                    "change_type": change_type,
                    "reasons": _undetermined_reasons(item.facts if change_type else None),
                }
            )
    return {
        "item_count": len(items),
        "changed_count": changed,
        "added_count": added,
        "removed_count": removed,
        "unchanged_count": unchanged,
        "unidentified_count": unidentified,
        "undetermined_count": undetermined,
        "has_undetermined": (unidentified + undetermined) > 0,
        # 带原因：审核人要知道"为什么判不了"，而不是只看到一个数字
        "undetermined_items": undetermined_items,
    }


def _undetermined_reasons(facts: Any) -> list[str]:
    """从 facts 里提炼"为什么判不了"：`{side}:{status}` 或 `{side}:{status}:{reason}`。"""
    if not isinstance(facts, dict):
        return ["not_analyzed"]
    reasons: list[str] = []
    for side in ("policy", "base", "revised"):
        entry = facts.get(side)
        if not isinstance(entry, dict):
            continue
        status = entry.get("status")
        if not status:
            continue
        reason = entry.get("reason")
        reasons.append(f"{side}:{status}:{reason}" if reason else f"{side}:{status}")
    return reasons or ["no_reason_recorded"]


async def case_detail(session: AsyncSession, case: ReviewCase) -> dict[str, Any]:
    """案件详情：文档快照/readiness + 4 个核验项 + 证据快照 + 实时漂移标记。"""
    items = (
        (
            await session.execute(
                select(ReviewItem)
                .where(ReviewItem.case_id == case.id)
                .order_by(ReviewItem.ordinal.asc(), ReviewItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    evidence_rows = (
        (
            await session.execute(
                select(ReviewEvidence)
                .where(ReviewEvidence.case_id == case.id)
                .order_by(ReviewEvidence.chunk_index.asc(), ReviewEvidence.id.asc())
            )
        )
        .scalars()
        .all()
    )

    stale_by_evidence = await _stale_evidence_ids(session, evidence_rows)
    documents = await _document_states(session, case)

    evidence_by_item: dict[str, dict[str, list[dict[str, Any]]]] = {
        item.id: {side: [] for side in REVIEW_SIDES} for item in items
    }
    for row in evidence_rows:
        bucket = evidence_by_item.get(row.item_id)
        if bucket is None or row.side not in bucket:
            continue
        bucket[row.side].append(evidence_to_dict(row, stale=row.id in stale_by_evidence))

    live_source_stale = (
        bool(stale_by_evidence)
        or any(entry["missing"] for entry in documents.values())
        or any(entry["identity_changed"] for entry in documents.values())
    )
    item_dicts = [_item_to_dict(item, evidence_by_item.get(item.id, {})) for item in items]
    return {
        "id": case.id,
        "title": case.title,
        "status": case.status,
        "checklist_version": case.checklist_version,
        "organization_id": case.organization_id,
        # 模板溯源（可空）：仅描述建案时选用的模板版本，不替代规则快照哈希。
        "template_id": case.template_id,
        "template_version_no": case.template_version_no,
        **await case_rule_metadata(session, case, item_dicts),
        "blocking_reasons": case.blocking_reasons or [],
        "created_by": case.created_by,
        "assignee_id": case.assignee_id,
        "created_at": _iso(case.created_at),
        "updated_at": _iso(case.updated_at),
        "completed_at": _iso(case.completed_at),
        "completed_by": case.completed_by,
        "archived_at": _iso(case.archived_at),
        "archived_by": case.archived_by,
        "lock_version": case.lock_version,
        "documents": documents,
        "items": item_dicts,
        "summary": summarize_items(items),
        "live_source_stale": live_source_stale,
        "stale_evidence_count": len(stale_by_evidence),
    }


async def _document_states(session: AsyncSession, case: ReviewCase) -> dict[str, dict[str, Any]]:
    snapshot = case.readiness_snapshot or {}
    states: dict[str, dict[str, Any]] = {}
    for side in REVIEW_SIDES:
        entry = dict(snapshot.get(side) or {})
        document_id = _case_document_id(case, side)
        entry["document_id"] = document_id
        document = await session.get(Document, document_id)
        entry["missing"] = document is None
        entry["live_status"] = document.status.value if document is not None else None
        entry["identity_changed"] = False
        if document is not None:
            entry["live_filename"] = document.filename
            if "indexed_at" in entry:
                # 解析/索引时间在建案后变化 → 文档被重新处理过；即使这一侧
                # 没有证据行（关键词零命中），也必须提示复核，不能静默当没变。
                entry["identity_changed"] = _iso(document.indexed_at) != entry.get(
                    "indexed_at"
                ) or _iso(document.parsed_at) != entry.get("parsed_at")
        states[side] = entry
    return states


async def _stale_evidence_ids(
    session: AsyncSession, evidence_rows: list[ReviewEvidence]
) -> set[str]:
    """实时正文与快照不一致的证据 id 集合。

    判定：捕获时的 chunk 行已不存在（rebuild/删除会重新生成 chunk id）、
    原文为空、或原文的 sha256 与 quote_sha256 不等。快照本身永不改写。
    """
    if not evidence_rows:
        return set()
    chunk_ids = {row.chunk_id_at_capture for row in evidence_rows}
    live = {
        row.id: row.original_text
        for row in (
            await session.execute(
                select(DocumentChunk.id, DocumentChunk.original_text).where(
                    DocumentChunk.id.in_(chunk_ids)
                )
            )
        ).all()
    }
    stale: set[str] = set()
    for row in evidence_rows:
        text = live.get(row.chunk_id_at_capture)
        if text is None or _quote_sha256(text) != row.quote_sha256:
            stale.add(row.id)
    return stale


def evidence_to_dict(row: ReviewEvidence, *, stale: bool) -> dict[str, Any]:
    return {
        "id": row.id,
        "item_id": row.item_id,
        "side": row.side,
        "role": row.role,
        "selected": row.selected,
        "document_id": row.document_id,
        "doc_role": row.doc_role,
        "doc_version_label": row.doc_version_label,
        "doc_version_seq": row.doc_version_seq,
        "document_sha256": row.document_sha256,
        "chunk_id_at_capture": row.chunk_id_at_capture,
        "chunk_index": row.chunk_index,
        "clause_no": row.clause_no,
        "section_no": row.section_no,
        "page_number": row.page_number,
        "char_start": row.char_start,
        "char_end": row.char_end,
        "quote": row.quote_text,
        "quote_sha256": row.quote_sha256,
        "text_provenance": row.text_provenance,
        "captured_at": _iso(row.captured_at),
        "stale": stale,
    }


def _item_to_dict(item: ReviewItem, evidence: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    # 派生值不读旧值：facts 可能被重新分析改写，必须从当前状态重算。
    severity = derive_severity(
        item.facts,
        item_key=item.item_key,
        change_type=item.change_type,
    )
    explanation = derive_explanation(
        item.facts,
        item_key=item.item_key,
        change_type=item.change_type,
        evidence=evidence,
    )
    return {
        "id": item.id,
        "item_key": item.item_key,
        "ordinal": item.ordinal,
        "change_type": item.change_type,
        "status": item.status,
        "facts": item.facts,
        "severity": severity,
        "explanation": explanation,
        "decided_by": item.decided_by,
        "decided_at": _iso(item.decided_at),
        "decision_note": item.decision_note,
        "evidence_count": sum(len(rows) for rows in evidence.values()),
        "selected_evidence_count": sum(
            1 for rows in evidence.values() for row in rows if row["selected"]
        ),
        "evidence": evidence,
    }
