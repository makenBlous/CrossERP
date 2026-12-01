"""P4-02b 知识检索、编译、体检、实体页、图谱、个人档案与新人上手服务层."""

# 统一错误消息和实体名称沿用项目中文口径。
# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import Field, ValidationError
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.agent.guard import get_ai_mode
from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel, PageParams
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.db.dialects import uuid_text_match
from crosserp.db.schema import (
    AppUser,
    EntityEvent,
    FileObject,
    KbCompileRun,
    KbLintFinding,
    KbPage,
    KbQaPair,
    KbSpace,
    OnboardingChecklist,
    PersonalFileRecord,
    Sku,
    Store,
    Supplier,
)
from crosserp.kb.acl import (
    SourceRefModel,
    can_view_space,
    ensure_entity_read_access,
    filter_pages_visible,
    filter_sources_for_principal,
    require_space_edit,
    require_space_view,
)
from crosserp.platform.audit import DefaultAuditRecorder
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.file_storage import FileStorage
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

MAX_PERSONAL_FILE_BYTES = 10 * 1024 * 1024
_DOC_LINK_RE = re.compile(r"/kb/docs/([0-9a-fA-F-]{36})")
_WIKI_SLUG_RE = re.compile(r"\[\[([A-Za-z0-9_.-]+)\]\]")


class QaSuggestInput(CamelModel):
    """由工单或经验提炼问答草稿入参."""

    space_id: UUID
    question: str | None = Field(default=None, min_length=1, max_length=512)
    answer_md: str | None = Field(default=None, min_length=1)
    page_id: UUID | None = Field(default=None)
    ticket_id: str | None = Field(default=None, min_length=1, max_length=128)


class IndexRebuildInput(CamelModel):
    """重建知识检索索引入参."""

    space_id: UUID | None = Field(default=None)


class CompileRunCreateInput(CamelModel):
    """发起知识编译运行入参."""

    space_id: UUID | None = Field(default=None)
    trigger: Literal["source", "entity_event", "manual"] = Field(default="manual")


class LintRunCreateInput(CamelModel):
    """发起知识体检入参."""

    space_id: UUID | None = Field(default=None)


class LintDismissInput(CamelModel):
    """忽略体检问题入参."""

    reason: str | None = Field(default=None, max_length=500)


class PersonalFileMetaInput(CamelModel):
    """multipart 上传个人档案附带的 JSON 元数据."""

    title: str | None = Field(default=None, min_length=1, max_length=255)
    category: Literal["contract", "id_copy", "certificate", "other"] = Field(default="contract")


class PersonalFileJsonInput(CamelModel):
    """JSON 方式登记个人档案文件入参."""

    title: str = Field(min_length=1, max_length=255)
    category: Literal["contract", "id_copy", "certificate", "other"] = Field(default="contract")
    file_name: str = Field(min_length=1, max_length=255)
    sha256: str | None = Field(default=None, min_length=64, max_length=64)
    size_bytes: int = Field(default=0, ge=0)
    file_id: UUID | None = Field(default=None)
    content_type: str | None = Field(default=None, max_length=255)
    content_base64: str | None = Field(default=None)


class PersonalFileDownloadInput(CamelModel):
    """下载个人档案记录审计备注入参."""

    reason: str | None = Field(default=None, max_length=500)


class OnboardingItemInput(CamelModel):
    """上手清单引导步骤条目."""

    id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=1000)
    route: str | None = Field(default=None, max_length=255)
    done: bool = Field(default=False)
    doc_id: UUID | None = Field(default=None)


class OnboardingChecklistUpdateInput(CamelModel):
    """维护分角色上手清单入参."""

    title: str | None = Field(default=None, min_length=1, max_length=128)
    role_slug: str | None = Field(default=None, min_length=1, max_length=64)
    items: list[OnboardingItemInput] | None = Field(default=None)
    progress: dict[str, Any] | None = Field(default=None)
    expected_version: int | None = Field(default=None, ge=1)


class OnboardingAskInput(CamelModel):
    """新人上手只读问答入参."""

    question: str = Field(min_length=1, max_length=1000)
    role_slug: str | None = Field(default=None, max_length=64)


class _OnboardingItemStored(CamelModel):
    """数据库中存储的上手清单条目校验模型."""

    id: str
    title: str
    description: str | None = Field(default=None)
    route: str | None = Field(default=None)
    done: bool = Field(default=False)
    doc_id: str | None = Field(default=None)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )
    db_mode = get_ai_mode(session)
    dispatcher.ai_mode = db_mode
    dispatcher.ai_enabled = db_mode == "normal"
    return dispatcher


def _require_effective_user(session: Session, principal: Principal) -> AppUser:
    effective_id = principal.effective_user_id
    if effective_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
    user = session.get(AppUser, effective_id)
    if user is None or not user.is_active:
        raise APIError(ErrorCode.AUTH_REQUIRED, "用户未登录或已停用", status_code=401)
    return user


def _parse_uuid_or_not_found(raw_id: str, message: str = "资源不存在") -> UUID:
    try:
        return UUID(str(raw_id).strip())
    except ValueError as exc:
        raise not_found(message=message) from exc


def _visible_spaces(session: Session, principal: Principal) -> dict[UUID, KbSpace]:
    spaces = list(session.scalars(select(KbSpace)))
    return {space.id: space for space in spaces if can_view_space(principal, space)}


def _apply_sort(
    stmt: Any,
    sort: str | None,
    mapping: dict[str, Any],
    default_col: Any,
    *,
    default_desc: bool = True,
) -> Any:
    if sort is None or not sort.strip():
        return stmt.order_by(default_col.desc() if default_desc else default_col.asc())
    cleaned = sort.strip()
    desc = cleaned.startswith("-")
    field_name = cleaned[1:] if desc else cleaned
    if field_name not in mapping:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"不支持的排序字段: {field_name}",
            details={"allowedFields": sorted(mapping)},
            status_code=422,
        )
    col = mapping[field_name]
    return stmt.order_by(col.desc() if desc else col.asc())


def _paginate_query(session: Session, stmt: Any, params: PageParams) -> tuple[list[Any], int]:
    total = int(session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    offset = (params.page - 1) * params.page_size
    rows = list(session.scalars(stmt.offset(offset).limit(params.page_size)))
    return rows, total


def _excerpt_for(content: str, needle: str | None) -> str:
    compact = " ".join(content.split())
    if not compact:
        return ""
    if needle is not None and needle.strip():
        idx = compact.casefold().find(needle.strip().casefold())
        if idx >= 0:
            start = max(idx - 40, 0)
            end = min(idx + 120, len(compact))
            return compact[start:end]
    return compact[:160]


def _serialize_search_hit(
    page: KbPage,
    space: KbSpace,
    principal: Principal,
    permission_service: PermissionService,
    needle: str | None,
) -> dict[str, Any]:
    excerpt = _excerpt_for(page.content_md, needle)
    sources = filter_sources_for_principal(principal, permission_service, list(page.sources_json))
    return {
        "id": str(page.id),
        "docId": str(page.id),
        "pageId": str(page.id),
        "spaceId": str(page.space_id),
        "spaceName": space.name,
        "slug": page.slug,
        "title": page.title,
        "status": page.status,
        "version": int(page.current_version_no),
        "paragraph": excerpt,
        "excerpt": excerpt,
        "tags": list(page.tags_json),
        "sources": sources,
        "entityType": page.entity_type,
        "entityId": page.entity_id,
        "updatedAt": page.updated_at.isoformat(),
    }


def _serialize_qa(row: KbQaPair, space_name: str) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "qaId": str(row.id),
        "spaceId": str(row.space_id),
        "spaceName": space_name,
        "question": row.question,
        "answerMd": row.answer_md,
        "pageId": str(row.page_id) if row.page_id is not None else None,
        "status": row.status,
        "version": int(row.version),
        "createdBy": str(row.created_by),
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
    }


def _serialize_compile_run(row: KbCompileRun, entries: list[Any]) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "runId": str(row.id),
        "spaceId": str(row.space_id) if row.space_id is not None else None,
        "status": row.status,
        "compiledCount": int(row.compiled_count),
        "ruleEntries": entries,
        "triggeredBy": str(row.triggered_by),
        "createdAt": row.created_at.isoformat(),
        "finishedAt": row.finished_at.isoformat() if row.finished_at is not None else None,
    }


def _serialize_lint_finding(row: KbLintFinding, space_name: str) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "findingId": str(row.id),
        "spaceId": str(row.space_id),
        "spaceName": space_name,
        "pageId": str(row.page_id) if row.page_id is not None else None,
        "findingKind": row.finding_kind,
        "severity": row.severity,
        "message": row.message,
        "entityRef": row.entity_ref_json,
        "status": row.status,
        "dismissedBy": str(row.dismissed_by) if row.dismissed_by is not None else None,
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
    }


def _serialize_personal_file(row: PersonalFileRecord) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "employeeId": str(row.employee_user_id),
        "fileId": str(row.file_id) if row.file_id is not None else None,
        "title": row.title,
        "category": row.category,
        "fileName": row.file_name,
        "sha256": row.sha256,
        "sizeBytes": int(row.size_bytes),
        "uploadedBy": str(row.uploaded_by),
        "createdAt": row.created_at.isoformat(),
    }


def _serialize_checklist(row: OnboardingChecklist) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "checklistId": str(row.id),
        "roleSlug": row.role_slug,
        "userId": str(row.user_id) if row.user_id is not None else None,
        "title": row.title,
        "items": list(row.items_json),
        "progress": dict(row.progress_json),
        "version": int(row.version),
        "updatedBy": str(row.updated_by) if row.updated_by is not None else None,
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
    }


def search_kb(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    params: PageParams,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """按空间 ACL 检索知识页（Web 与 Agent 共用同一检索与过滤入口）."""
    permission_service.require(principal, "document:read")
    _require_effective_user(session, principal)
    visible = _visible_spaces(session, principal)
    if not visible:
        return {"items": [], "page": params.page, "pageSize": params.page_size, "total": 0}

    stmt = select(KbPage).where(
        KbPage.space_id.in_(list(visible.keys())),
        KbPage.status != "archived",
    )
    needle: str | None
    if q is not None and q.strip():
        needle = q.strip()
        stmt = stmt.where(
            or_(
                KbPage.title.ilike(f"%{needle}%"),
                KbPage.content_md.ilike(f"%{needle}%"),
                KbPage.slug.ilike(f"%{needle}%"),
                uuid_text_match(KbPage.id, needle),
            )
        )
    else:
        needle = None
    stmt = _apply_sort(
        stmt,
        sort,
        {
            "createdAt": KbPage.created_at,
            "updatedAt": KbPage.updated_at,
            "title": KbPage.title,
            "status": KbPage.status,
            "version": KbPage.current_version_no,
        },
        KbPage.updated_at,
    )
    rows, total = _paginate_query(session, stmt, params)
    items = [
        _serialize_search_hit(row, visible[row.space_id], principal, permission_service, needle)
        for row in rows
    ]
    return {"items": items, "page": params.page, "pageSize": params.page_size, "total": total}


def list_kb_qa(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    params: PageParams,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """按空间可见权分页查询问答沉淀列表."""
    permission_service.require(principal, "document:read")
    _require_effective_user(session, principal)
    visible = _visible_spaces(session, principal)
    if not visible:
        return {"items": [], "page": params.page, "pageSize": params.page_size, "total": 0}

    stmt = select(KbQaPair).where(
        KbQaPair.space_id.in_(list(visible.keys())),
        KbQaPair.status != "archived",
    )
    if q is not None and q.strip():
        needle = q.strip()
        stmt = stmt.where(
            or_(
                KbQaPair.question.ilike(f"%{needle}%"),
                KbQaPair.answer_md.ilike(f"%{needle}%"),
                KbQaPair.status.ilike(f"%{needle}%"),
                uuid_text_match(KbQaPair.id, needle),
            )
        )
    stmt = _apply_sort(
        stmt,
        sort,
        {
            "createdAt": KbQaPair.created_at,
            "updatedAt": KbQaPair.updated_at,
            "status": KbQaPair.status,
            "question": KbQaPair.question,
        },
        KbQaPair.updated_at,
    )
    rows, total = _paginate_query(session, stmt, params)
    return {
        "items": [_serialize_qa(row, visible[row.space_id].name) for row in rows],
        "page": params.page,
        "pageSize": params.page_size,
        "total": total,
    }


def suggest_kb_qa(
    session: Session,
    principal: Principal,
    body: QaSuggestInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """提炼问答草稿（medium 风险，经 ActionDispatcher 支持 24h 撤销与每日摘要）."""
    permission_service.require(principal, "document:create")
    user = _require_effective_user(session, principal)
    space = require_space_edit(session, principal, body.space_id)

    if body.page_id is not None:
        linked_page = session.get(KbPage, body.page_id)
        if linked_page is None or linked_page.space_id != space.id:
            raise not_found(message="关联知识页不存在")

    question_text = body.question.strip() if body.question is not None else ""
    answer_text = body.answer_md.strip() if body.answer_md is not None else ""
    if body.ticket_id is not None and not question_text:
        ticket = body.ticket_id.strip()
        question_text = f"工单 {ticket} 常见问题排查指南"
        if not answer_text:
            answer_text = f"基于已解决工单 {ticket} 提炼的标准处理流程与核查要点。"
    if not question_text or not answer_text:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "必须提供 question 与 answerMd，或提供有效的 ticketId",
            status_code=422,
        )

    qa_id = uuid4()
    payload_dump = body.model_dump(mode="json", by_alias=True, exclude_none=True)

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        row = KbQaPair(
            id=qa_id,
            space_id=space.id,
            question=question_text,
            answer_md=answer_text,
            page_id=body.page_id,
            status="suggested",
            version=1,
            created_by=user.id,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        detail = _serialize_qa(row, space.name)
        return {
            **detail,
            **action_audit(before={"exists": False, "id": str(qa_id)}, after=detail),
            "undo": {
                "action": "KnowledgeQa.cancel_draft",
                "payload": {"permission": "document:create"},
            },
            "reverseAction": "KnowledgeQa.cancel_draft",
            "reversePayload": {},
            "reversePermission": "document:create",
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="document:create",
            risk_tier=RiskTier.MEDIUM,
            action="KnowledgeQa.suggest",
            entity="KnowledgeQa",
            entity_id=qa_id,
            payload=payload_dump,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def list_expiring_kb(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    params: PageParams,
    q: str | None,
    sort: str | None,
    days: int,
) -> dict[str, Any]:
    """列出可见空间下已过期或 days 天内即将到期的知识页."""
    permission_service.require(principal, "document:read")
    _require_effective_user(session, principal)
    visible = _visible_spaces(session, principal)
    if not visible:
        return {"items": [], "page": params.page, "pageSize": params.page_size, "total": 0}

    now = _utc_now()
    cutoff = now + timedelta(days=days)
    stmt = select(KbPage).where(
        KbPage.space_id.in_(list(visible.keys())),
        KbPage.status != "archived",
        KbPage.expires_at.is_not(None),
        KbPage.expires_at <= cutoff,
    )
    if q is not None and q.strip():
        needle = q.strip()
        stmt = stmt.where(
            or_(
                KbPage.title.ilike(f"%{needle}%"),
                KbPage.slug.ilike(f"%{needle}%"),
                uuid_text_match(KbPage.id, needle),
            )
        )
    stmt = _apply_sort(
        stmt,
        sort,
        {
            "expiresAt": KbPage.expires_at,
            "updatedAt": KbPage.updated_at,
            "createdAt": KbPage.created_at,
            "title": KbPage.title,
        },
        KbPage.expires_at,
        default_desc=False,
    )
    rows, total = _paginate_query(session, stmt, params)
    items: list[dict[str, Any]] = []
    for row in rows:
        assert row.expires_at is not None
        expires_utc = _ensure_utc(row.expires_at)
        days_remaining = (expires_utc.date() - now.date()).days
        expiry_status = "expired" if expires_utc <= now else "upcoming"
        items.append(
            {
                "id": str(row.id),
                "docId": str(row.id),
                "spaceId": str(row.space_id),
                "spaceName": visible[row.space_id].name,
                "title": row.title,
                "slug": row.slug,
                "status": row.status,
                "expiryStatus": expiry_status,
                "expiresAt": expires_utc.isoformat(),
                "daysRemaining": days_remaining,
                "updatedAt": row.updated_at.isoformat(),
            }
        )
    return {"items": items, "page": params.page, "pageSize": params.page_size, "total": total}


def rebuild_kb_index(
    session: Session,
    principal: Principal,
    body: IndexRebuildInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """确定性统计并重建可见空间知识索引（low 风险）."""
    permission_service.require(principal, "document:write")
    _require_effective_user(session, principal)
    if body.space_id is not None:
        target_space = require_space_view(session, principal, body.space_id)
        space_ids = [target_space.id]
    else:
        space_ids = list(_visible_spaces(session, principal).keys())

    payload_dump = body.model_dump(mode="json", by_alias=True, exclude_none=True)

    def business_action() -> dict[str, Any]:
        if space_ids:
            pages_count = int(
                session.scalar(
                    select(func.count(KbPage.id)).where(
                        KbPage.space_id.in_(space_ids), KbPage.status != "archived"
                    )
                )
                or 0
            )
            qa_count = int(
                session.scalar(
                    select(func.count(KbQaPair.id)).where(
                        KbQaPair.space_id.in_(space_ids), KbQaPair.status != "archived"
                    )
                )
                or 0
            )
        else:
            pages_count = 0
            qa_count = 0
        summary = {
            "applied": True,
            "spaceCount": len(space_ids),
            "rebuiltPages": pages_count,
            "rebuiltQa": qa_count,
            "indexedTotal": pages_count + qa_count,
            "rebuiltAt": _utc_now().isoformat(),
        }
        audit = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="KbIndex",
            action="KbIndex.rebuild",
            diff={"before": None, "after": summary},
            request_id=request_id,
            tool_call_id=tool_call_id,
        )
        session.add(
            EntityEvent(
                id=uuid4(),
                event_type="kb_index.rebuild.done",
                entity_type="KbIndex",
                entity_id=str(body.space_id) if body.space_id is not None else "all_visible",
                action_id="KbIndex.rebuild",
                payload_json={"result": summary, "riskTier": RiskTier.LOW.value},
                created_at=_utc_now(),
            )
        )
        return {**summary, "auditLogId": str(audit.id)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="document:write",
            risk_tier=RiskTier.LOW,
            action="KbIndex.rebuild",
            entity="KbIndex",
            entity_id=None,
            payload=payload_dump,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def get_kb_doc_sources(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    doc_id: str,
    params: PageParams,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """查询知识页引用来源; 无权限来源严格脱敏为 '无权查看'."""
    permission_service.require(principal, "document:read")
    _require_effective_user(session, principal)
    parsed = _parse_uuid_or_not_found(doc_id, message="知识页不存在")
    page = session.get(KbPage, parsed)
    if page is None:
        raise not_found(message="知识页不存在")
    require_space_view(session, principal, page.space_id)

    filtered = filter_sources_for_principal(principal, permission_service, list(page.sources_json))
    if q is not None and q.strip():
        needle = q.strip().casefold()
        filtered = [
            item
            for item in filtered
            if item["visible"]
            and (
                needle in str(item["ref"]).casefold()
                or needle in str(item["kind"]).casefold()
                or (item["title"] is not None and needle in str(item["title"]).casefold())
            )
        ]

    if sort is not None and sort.strip():
        cleaned = sort.strip()
        desc = cleaned.startswith("-")
        field_name = cleaned[1:] if desc else cleaned
        allowed = {"kind", "ref", "title", "visible"}
        if field_name not in allowed:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"不支持的排序字段: {field_name}",
                details={"allowedFields": sorted(allowed)},
                status_code=422,
            )
        filtered = sorted(
            filtered,
            key=lambda item: str(item[field_name]) if item[field_name] is not None else "",
            reverse=desc,
        )

    total = len(filtered)
    offset = (params.page - 1) * params.page_size
    paged = filtered[offset : offset + params.page_size]
    return {
        "docId": str(page.id),
        "items": paged,
        "page": params.page,
        "pageSize": params.page_size,
        "total": total,
    }


def create_compile_run(
    session: Session,
    principal: Principal,
    body: CompileRunCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """增量编译当前可见空间下 published 知识页并落库 KbCompileRun."""
    permission_service.require(principal, "document:write")
    user = _require_effective_user(session, principal)
    if body.space_id is not None:
        target = require_space_edit(session, principal, body.space_id)
        space_ids = [target.id]
    else:
        space_ids = list(_visible_spaces(session, principal).keys())

    payload_dump = body.model_dump(mode="json", by_alias=True, exclude_none=True)

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        if space_ids:
            pages = list(
                session.scalars(
                    select(KbPage)
                    .where(KbPage.space_id.in_(space_ids), KbPage.status == "published")
                    .order_by(KbPage.updated_at.asc(), KbPage.id.asc())
                )
            )
        else:
            pages = []

        rule_entries: list[dict[str, Any]] = []
        for page in pages:
            sources = filter_sources_for_principal(
                principal, permission_service, list(page.sources_json)
            )
            rule_entries.append(
                {
                    "pageId": str(page.id),
                    "spaceId": str(page.space_id),
                    "slug": page.slug,
                    "title": page.title,
                    "versionNo": int(page.current_version_no),
                    "entityType": page.entity_type,
                    "entityId": page.entity_id,
                    "trigger": body.trigger,
                    "sources": sources,
                }
            )

        run_id = uuid4()
        row = KbCompileRun(
            id=run_id,
            space_id=body.space_id,
            status="finished",
            compiled_count=len(rule_entries),
            rule_entries_json=rule_entries,
            triggered_by=user.id,
            created_at=now,
            finished_at=now,
        )
        session.add(row)
        session.flush()
        serialized = {
            **_serialize_compile_run(row, rule_entries),
            "trigger": body.trigger,
            "applied": True,
        }
        audit = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="KbCompileRun",
            action="KbCompileRun.create",
            diff={"before": None, "after": serialized},
            request_id=request_id,
            tool_call_id=tool_call_id,
        )
        session.add(
            EntityEvent(
                id=uuid4(),
                event_type="kb_compile_run.created",
                entity_type="KbCompileRun",
                entity_id=str(run_id),
                action_id="KbCompileRun.create",
                payload_json={"result": serialized, "riskTier": RiskTier.LOW.value},
                created_at=now,
            )
        )
        return {**serialized, "auditLogId": str(audit.id)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="document:write",
            risk_tier=RiskTier.LOW,
            action="KbCompileRun.create",
            entity="KbCompileRun",
            entity_id=None,
            payload=payload_dump,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def get_compile_run(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    run_id: str,
) -> dict[str, Any]:
    """查询编译运行详情（仅返回当前人可见空间的条目）."""
    permission_service.require(principal, "document:read")
    user = _require_effective_user(session, principal)
    parsed = _parse_uuid_or_not_found(run_id, message="编译运行记录不存在")
    row = session.get(KbCompileRun, parsed)
    if row is None:
        raise not_found(message="编译运行记录不存在")

    if row.space_id is not None:
        require_space_view(session, principal, row.space_id)
        return _serialize_compile_run(row, list(row.rule_entries_json))

    visible_space_ids = {str(sid) for sid in _visible_spaces(session, principal)}
    filtered_entries = [
        entry for entry in list(row.rule_entries_json) if str(entry["spaceId"]) in visible_space_ids
    ]
    if (
        "admin" not in principal.roles
        and row.triggered_by != user.id
        and list(row.rule_entries_json)
        and not filtered_entries
    ):
        raise not_found(message="编译运行记录不存在")
    return _serialize_compile_run(row, filtered_entries)


def list_lint_findings(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    params: PageParams,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """按空间可见权分页查询知识体检问题列表."""
    permission_service.require(principal, "document:read")
    _require_effective_user(session, principal)
    visible = _visible_spaces(session, principal)
    if not visible:
        return {"items": [], "page": params.page, "pageSize": params.page_size, "total": 0}

    stmt = select(KbLintFinding).where(KbLintFinding.space_id.in_(list(visible.keys())))
    if q is not None and q.strip():
        needle = q.strip()
        stmt = stmt.where(
            or_(
                KbLintFinding.finding_kind.ilike(f"%{needle}%"),
                KbLintFinding.severity.ilike(f"%{needle}%"),
                KbLintFinding.message.ilike(f"%{needle}%"),
                KbLintFinding.status.ilike(f"%{needle}%"),
                uuid_text_match(KbLintFinding.id, needle),
            )
        )
    stmt = _apply_sort(
        stmt,
        sort,
        {
            "createdAt": KbLintFinding.created_at,
            "updatedAt": KbLintFinding.updated_at,
            "severity": KbLintFinding.severity,
            "status": KbLintFinding.status,
            "findingKind": KbLintFinding.finding_kind,
        },
        KbLintFinding.created_at,
    )
    rows, total = _paginate_query(session, stmt, params)
    return {
        "items": [_serialize_lint_finding(row, visible[row.space_id].name) for row in rows],
        "page": params.page,
        "pageSize": params.page_size,
        "total": total,
    }


def _check_broken_links_for_page(
    session: Session,
    page: KbPage,
    active_ids: set[str],
    active_slugs_by_space: dict[UUID, set[str]],
) -> str | None:
    for raw_source in list(page.sources_json):
        source = SourceRefModel.model_validate(raw_source)
        if source.kind in {"page", "kb_page"} and source.ref not in active_ids:
            return f"来源引用知识页 {source.ref} 不存在或已归档"
    for match in _DOC_LINK_RE.finditer(page.content_md):
        target_id = match.group(1)
        if target_id not in active_ids:
            return f"正文引用的知识页链接 /kb/docs/{target_id} 已失效或已归档"
    space_slugs = active_slugs_by_space[page.space_id]
    for match in _WIKI_SLUG_RE.finditer(page.content_md):
        slug = match.group(1)
        if slug not in space_slugs:
            return f"正文引用了不存在的知识页标识 [[{slug}]]"
    return None


def _check_entity_mismatch_for_page(
    session: Session,
    page: KbPage,
    raw_entity_type: str,
    raw_entity_id: str,
) -> tuple[str, dict[str, Any]] | None:
    etype = raw_entity_type.strip()
    eid = raw_entity_id.strip()
    if etype == "Sku":
        try:
            sku_uuid = UUID(eid)
        except ValueError:
            return (
                f"知识页「{page.title}」绑定的 Sku ID {eid} 非法",
                {"entityType": "Sku", "entityId": eid, "reason": "invalid_uuid"},
            )
        sku = session.get(Sku, sku_uuid)
        if sku is None:
            return (
                f"知识页「{page.title}」绑定的 Sku {eid} 不存在",
                {"entityType": "Sku", "entityId": eid, "reason": "missing"},
            )
        if not sku.active:
            return (
                f"知识页「{page.title}」绑定的 Sku {sku.internal_sku} 已停用",
                {"entityType": "Sku", "entityId": eid, "reason": "inactive"},
            )
        if sku.merged_into_id is not None:
            merged_id = sku.merged_into_id
            return (
                f"知识页「{page.title}」绑定的 Sku {sku.internal_sku} 已合并至 {merged_id}",
                {"entityType": "Sku", "entityId": eid, "reason": "merged"},
            )
    elif etype == "Supplier":
        try:
            sup_uuid = UUID(eid)
        except ValueError:
            return (
                f"知识页「{page.title}」绑定的 Supplier ID {eid} 非法",
                {"entityType": "Supplier", "entityId": eid, "reason": "invalid_uuid"},
            )
        supplier = session.get(Supplier, sup_uuid)
        if supplier is None:
            return (
                f"知识页「{page.title}」绑定的供应商 {eid} 不存在",
                {"entityType": "Supplier", "entityId": eid, "reason": "missing"},
            )
        if supplier.status != "active":
            return (
                f"知识页「{page.title}」绑定的供应商「{supplier.name}」状态为 {supplier.status}",
                {"entityType": "Supplier", "entityId": eid, "reason": f"status:{supplier.status}"},
            )
    elif etype == "Store":
        try:
            store_uuid = UUID(eid)
        except ValueError:
            return (
                f"知识页「{page.title}」绑定的 Store ID {eid} 非法",
                {"entityType": "Store", "entityId": eid, "reason": "invalid_uuid"},
            )
        store = session.get(Store, store_uuid)
        if store is None:
            return (
                f"知识页「{page.title}」绑定的店铺 {eid} 不存在",
                {"entityType": "Store", "entityId": eid, "reason": "missing"},
            )
    return None


def run_kb_lint(
    session: Session,
    principal: Principal,
    body: LintRunCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """运行确定性知识体检（过期页、断链引用及与 Sku/Supplier/Store 实体状态不一致）."""
    permission_service.require(principal, "document:write")
    _require_effective_user(session, principal)
    visible = _visible_spaces(session, principal)
    if body.space_id is not None:
        target = require_space_edit(session, principal, body.space_id)
        target_spaces = {target.id: target}
    else:
        target_spaces = visible

    payload_dump = body.model_dump(mode="json", by_alias=True, exclude_none=True)

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        if not target_spaces:
            summary = {"applied": True, "checkedPages": 0, "createdCount": 0, "items": []}
            audit = DefaultAuditRecorder(session).record(
                principal=principal,
                entity="KbLintFinding",
                action="KbLintFinding.create",
                diff={"before": None, "after": summary},
                request_id=request_id,
                tool_call_id=tool_call_id,
            )
            return {**summary, "auditLogId": str(audit.id)}

        space_ids = list(target_spaces.keys())
        pages = list(
            session.scalars(
                select(KbPage)
                .where(KbPage.space_id.in_(space_ids), KbPage.status != "archived")
                .order_by(KbPage.created_at.asc())
            )
        )
        all_active_pages = list(session.scalars(select(KbPage).where(KbPage.status != "archived")))
        active_ids = {str(p.id) for p in all_active_pages}
        active_slugs_by_space: dict[UUID, set[str]] = {sid: set() for sid in space_ids}
        for p in pages:
            active_slugs_by_space[p.space_id].add(p.slug)

        existing_open = list(
            session.scalars(
                select(KbLintFinding).where(
                    KbLintFinding.space_id.in_(space_ids), KbLintFinding.status == "open"
                )
            )
        )
        open_by_key: dict[tuple[UUID | None, str], KbLintFinding] = {
            (item.page_id, item.finding_kind): item for item in existing_open
        }

        detected_keys: set[tuple[UUID, str]] = set()
        created_items: list[KbLintFinding] = []

        def _record_finding(
            page: KbPage,
            kind: str,
            severity: str,
            message: str,
            entity_ref: dict[str, Any],
        ) -> None:
            key = (page.id, kind)
            detected_keys.add(key)
            if key in open_by_key:
                existing = open_by_key[key]
                existing.message = message[:512]
                existing.severity = severity
                existing.entity_ref_json = entity_ref
                existing.updated_at = now
                flag_modified(existing, "entity_ref_json")
                return
            finding = KbLintFinding(
                id=uuid4(),
                space_id=page.space_id,
                page_id=page.id,
                finding_kind=kind,
                severity=severity,
                message=message[:512],
                entity_ref_json=entity_ref,
                status="open",
                dismissed_by=None,
                created_at=now,
                updated_at=now,
            )
            session.add(finding)
            created_items.append(finding)

        for page in pages:
            if page.expires_at is not None and _ensure_utc(page.expires_at) <= now:
                _record_finding(
                    page,
                    "stale",
                    "high",
                    f"知识页「{page.title}」已过期",
                    {"expiresAt": _ensure_utc(page.expires_at).isoformat()},
                )
            broken_msg = _check_broken_links_for_page(
                session, page, active_ids, active_slugs_by_space
            )
            if broken_msg is not None:
                _record_finding(
                    page,
                    "broken_link",
                    "medium",
                    broken_msg,
                    {"pageId": str(page.id)},
                )
            if page.entity_type is not None and page.entity_id is not None:
                mismatch = _check_entity_mismatch_for_page(
                    session, page, page.entity_type, page.entity_id
                )
                if mismatch is not None:
                    msg, ref = mismatch
                    _record_finding(page, "entity_mismatch", "high", msg, ref)

        fixed_count = 0
        for (pid, kind), finding in open_by_key.items():
            if pid is not None and (pid, kind) not in detected_keys:
                finding.status = "fixed"
                finding.updated_at = now
                fixed_count += 1

        session.flush()
        all_open = list(
            session.scalars(
                select(KbLintFinding)
                .where(KbLintFinding.space_id.in_(space_ids), KbLintFinding.status == "open")
                .order_by(KbLintFinding.created_at.desc())
            )
        )
        serialized_items = [
            _serialize_lint_finding(item, target_spaces[item.space_id].name) for item in all_open
        ]
        summary = {
            "applied": True,
            "checkedPages": len(pages),
            "createdCount": len(created_items),
            "fixedCount": fixed_count,
            "openCount": len(serialized_items),
            "items": serialized_items,
        }
        audit = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="KbLintFinding",
            action="KbLintFinding.create",
            diff={
                "before": None,
                "after": {"createdCount": len(created_items), "fixedCount": fixed_count},
            },
            request_id=request_id,
            tool_call_id=tool_call_id,
        )
        session.add(
            EntityEvent(
                id=uuid4(),
                event_type="kb_lint_finding.created",
                entity_type="KbLintFinding",
                entity_id=str(body.space_id) if body.space_id is not None else "all_visible",
                action_id="KbLintFinding.create",
                payload_json={"createdCount": len(created_items), "riskTier": RiskTier.LOW.value},
                created_at=now,
            )
        )
        return {**summary, "auditLogId": str(audit.id)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="document:write",
            risk_tier=RiskTier.LOW,
            action="KbLintFinding.create",
            entity="KbLintFinding",
            entity_id=None,
            payload=payload_dump,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def dismiss_lint_finding(
    session: Session,
    principal: Principal,
    finding_id: str,
    body: LintDismissInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """忽略知识体检问题（仅对当前可见且可编辑空间内 open 状态告警生效）."""
    permission_service.require(principal, "document:write")
    user = _require_effective_user(session, principal)
    parsed = _parse_uuid_or_not_found(finding_id, message="体检问题不存在")
    finding = session.get(KbLintFinding, parsed)
    if finding is None:
        raise not_found(message="体检问题不存在")
    space = require_space_edit(session, principal, finding.space_id)
    if finding.status != "open":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅 open 状态的体检问题可忽略",
            status_code=409,
        )

    payload_dump = body.model_dump(mode="json", by_alias=True, exclude_none=True)

    def business_action() -> dict[str, Any]:
        before_snap = _serialize_lint_finding(finding, space.name)
        now = _utc_now()
        finding.status = "dismissed"
        finding.dismissed_by = user.id
        finding.updated_at = now
        if body.reason is not None and body.reason.strip():
            updated_ref = dict(finding.entity_ref_json)
            updated_ref["dismissReason"] = body.reason.strip()
            finding.entity_ref_json = updated_ref
            flag_modified(finding, "entity_ref_json")
        session.flush()
        after_snap = _serialize_lint_finding(finding, space.name)
        audit = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="KbLintFinding",
            action="KbLintFinding.dismiss",
            diff={"before": before_snap, "after": after_snap},
            reason=body.reason.strip() if body.reason is not None else None,
            request_id=request_id,
            tool_call_id=tool_call_id,
        )
        session.add(
            EntityEvent(
                id=uuid4(),
                event_type="kb_lint_finding.dismissed",
                entity_type="KbLintFinding",
                entity_id=str(finding.id),
                action_id="KbLintFinding.dismiss",
                payload_json={"result": after_snap, "riskTier": RiskTier.LOW.value},
                created_at=now,
            )
        )
        return {**after_snap, "applied": True, "auditLogId": str(audit.id)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="document:write",
            risk_tier=RiskTier.LOW,
            action="KbLintFinding.dismiss",
            entity="KbLintFinding",
            entity_id=None,
            payload=payload_dump,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _business_entity_exists(session: Session, entity_type: str, entity_id: str) -> bool:
    try:
        parsed = UUID(entity_id)
    except ValueError:
        return False
    if entity_type == "Sku":
        return session.get(Sku, parsed) is not None
    if entity_type == "Supplier":
        return session.get(Supplier, parsed) is not None
    if entity_type == "Store":
        return session.get(Store, parsed) is not None
    return False


def get_entity_pages(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    entity_type: str,
    entity_id: str,
) -> dict[str, Any]:
    """实体页双层权限: 先验目标实体读权限，再按空间 ACL 过滤关联知识页与图谱摘要."""
    _require_effective_user(session, principal)
    ensure_entity_read_access(principal, permission_service, entity_type)

    all_pages = list(
        session.scalars(
            select(KbPage)
            .where(
                KbPage.entity_type == entity_type,
                KbPage.entity_id == entity_id,
                KbPage.status != "archived",
            )
            .order_by(KbPage.updated_at.desc())
        )
    )
    visible_pages = filter_pages_visible(session, principal, all_pages)
    entity_exists = _business_entity_exists(session, entity_type, entity_id)
    if not visible_pages and not entity_exists:
        raise not_found(message="实体不存在或无可见知识页")

    visible_spaces = _visible_spaces(session, principal)
    serialized_pages: list[dict[str, Any]] = []
    nodes: list[dict[str, Any]] = [
        {
            "id": f"entity:{entity_type}:{entity_id}",
            "kind": "entity",
            "entityType": entity_type,
            "entityId": entity_id,
            "label": f"{entity_type}:{entity_id}",
        }
    ]
    edges: list[dict[str, Any]] = []
    for page in visible_pages:
        space = visible_spaces[page.space_id]
        sources = filter_sources_for_principal(
            principal, permission_service, list(page.sources_json)
        )
        serialized_pages.append(
            {
                "id": str(page.id),
                "spaceId": str(page.space_id),
                "spaceName": space.name,
                "slug": page.slug,
                "title": page.title,
                "status": page.status,
                "version": int(page.current_version_no),
                "contentMd": page.content_md,
                "sources": sources,
                "tags": list(page.tags_json),
                "updatedAt": page.updated_at.isoformat(),
            }
        )
        nodes.append(
            {
                "id": f"page:{page.id}",
                "kind": "page",
                "label": page.title,
                "spaceId": str(page.space_id),
                "status": page.status,
            }
        )
        edges.append(
            {
                "source": f"page:{page.id}",
                "target": f"entity:{entity_type}:{entity_id}",
                "relation": "about",
            }
        )

    return {
        "entityType": entity_type,
        "entityId": entity_id,
        "pages": serialized_pages,
        "total": len(serialized_pages),
        "graphSummary": {
            "nodes": nodes,
            "edges": edges,
            "nodeCount": len(nodes),
            "edgeCount": len(edges),
        },
    }


def get_kb_graph(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    q: str | None,
) -> dict[str, Any]:
    """生成仅包含调用人可见空间下知识页、实体与引用关系的知识关联图."""
    permission_service.require(principal, "document:read")
    _require_effective_user(session, principal)
    visible = _visible_spaces(session, principal)
    if not visible:
        return {"nodes": [], "edges": [], "nodeCount": 0, "edgeCount": 0}

    stmt = (
        select(KbPage)
        .where(KbPage.space_id.in_(list(visible.keys())), KbPage.status != "archived")
        .order_by(KbPage.updated_at.desc())
    )
    if q is not None and q.strip():
        needle = q.strip()
        stmt = stmt.where(or_(KbPage.title.ilike(f"%{needle}%"), KbPage.slug.ilike(f"%{needle}%")))
    pages = list(session.scalars(stmt))

    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    seen_nodes: set[str] = set()
    visible_page_ids = {str(p.id) for p in pages}

    for space_id, space in visible.items():
        s_node_id = f"space:{space_id}"
        if s_node_id not in seen_nodes:
            seen_nodes.add(s_node_id)
            nodes.append(
                {
                    "id": s_node_id,
                    "kind": "space",
                    "label": space.name,
                    "spaceId": str(space_id),
                }
            )

    for page in pages:
        p_node_id = f"page:{page.id}"
        if p_node_id not in seen_nodes:
            seen_nodes.add(p_node_id)
            nodes.append(
                {
                    "id": p_node_id,
                    "kind": "page",
                    "label": page.title,
                    "spaceId": str(page.space_id),
                    "status": page.status,
                }
            )
        edges.append(
            {
                "source": f"space:{page.space_id}",
                "target": p_node_id,
                "relation": "contains",
            }
        )
        if page.entity_type is not None and page.entity_id is not None:
            e_node_id = f"entity:{page.entity_type}:{page.entity_id}"
            if e_node_id not in seen_nodes:
                seen_nodes.add(e_node_id)
                nodes.append(
                    {
                        "id": e_node_id,
                        "kind": "entity",
                        "entityType": page.entity_type,
                        "entityId": page.entity_id,
                        "label": f"{page.entity_type}:{page.entity_id}",
                    }
                )
            edges.append({"source": p_node_id, "target": e_node_id, "relation": "about"})
        for raw_src in list(page.sources_json):
            src = SourceRefModel.model_validate(raw_src)
            if src.kind in {"page", "kb_page"} and src.ref in visible_page_ids:
                edges.append(
                    {
                        "source": p_node_id,
                        "target": f"page:{src.ref}",
                        "relation": "cites",
                    }
                )

    return {
        "nodes": nodes,
        "edges": edges,
        "nodeCount": len(nodes),
        "edgeCount": len(edges),
    }


def _is_hr_or_admin(principal: Principal, permission_service: PermissionService) -> bool:
    roles = set(principal.roles)
    if roles & {"hr", "hr_admin", "admin"}:
        return True
    return "employee_record:write" in permission_service.current_permissions(principal)


def _require_personal_read_access(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    employee_id: str,
) -> UUID:
    user = _require_effective_user(session, principal)
    is_self = str(user.id) == employee_id
    perms = permission_service.current_permissions(principal)
    if is_self:
        if "employee_record:read" not in perms and "employee_record:read_own" not in perms:
            permission_service.require(principal, "employee_record:read")
    else:
        permission_service.require(principal, "employee_record:read")
        if not _is_hr_or_admin(principal, permission_service):
            raise not_found(message="个人档案不存在")

    emp_uuid = _parse_uuid_or_not_found(employee_id, message="员工不存在")
    target_user = session.get(AppUser, emp_uuid)
    if target_user is None:
        raise not_found(message="员工不存在")
    return emp_uuid


def get_personal_files(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    employee_id: str,
    *,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """查询员工个人档案（仅本人或 HR/admin 可读，成功读取写入敏感读审计）."""
    emp_uuid = _require_personal_read_access(session, principal, permission_service, employee_id)
    rows = list(
        session.scalars(
            select(PersonalFileRecord)
            .where(PersonalFileRecord.employee_user_id == emp_uuid)
            .order_by(PersonalFileRecord.created_at.desc())
        )
    )
    DefaultAuditRecorder(session).record(
        principal=principal,
        entity="PersonalFile",
        action="PersonalFile.get",
        diff={"employeeId": employee_id, "sensitiveRead": True, "count": len(rows)},
        request_id=request_id,
        tool_call_id=tool_call_id,
    )
    return {
        "employeeId": employee_id,
        "files": [_serialize_personal_file(row) for row in rows],
        "total": len(rows),
    }


def _store_file_object(
    session: Session,
    *,
    file_storage: FileStorage,
    filename: str,
    content_type: str | None,
    content: bytes,
    uploaded_by: UUID,
) -> FileObject:
    digest = hashlib.sha256(content).hexdigest()
    existing = session.scalar(select(FileObject).where(FileObject.sha256 == digest))
    if existing is not None:
        return existing
    path = file_storage.write(digest, content)
    row = FileObject(
        id=uuid4(),
        sha256=digest,
        filename=filename[:512],
        content_type=content_type,
        size=len(content),
        storage_path=str(path),
        uploaded_by=uploaded_by,
        created_at=_utc_now(),
    )
    session.add(row)
    session.flush()
    return row


def upload_personal_file_multipart(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    employee_id: str,
    *,
    filename: str,
    content_type: str | None,
    content: bytes,
    meta_raw: str | None,
    file_storage: FileStorage,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """multipart 上传员工个人档案文件（Critical 档）."""
    permission_service.require(principal, "employee_record:write")
    actor = _require_effective_user(session, principal)
    emp_uuid = _parse_uuid_or_not_found(employee_id, message="员工不存在")
    if session.get(AppUser, emp_uuid) is None:
        raise not_found(message="员工不存在")

    if not content:
        raise APIError(ErrorCode.VALIDATION_ERROR, "上传文件内容不能为空", status_code=422)
    if len(content) > MAX_PERSONAL_FILE_BYTES:
        raise APIError(ErrorCode.VALIDATION_ERROR, "上传文件超过大小限制", status_code=422)

    if meta_raw is not None and meta_raw.strip():
        try:
            meta = PersonalFileMetaInput.model_validate_json(meta_raw)
        except ValidationError as exc:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "meta 元数据格式无效",
                details={"errors": str(exc)},
                status_code=422,
            ) from exc
    else:
        meta = PersonalFileMetaInput()

    clean_name = filename.strip()
    if not clean_name:
        raise APIError(ErrorCode.VALIDATION_ERROR, "文件名不能为空", status_code=422)
    title = meta.title.strip() if meta.title is not None else clean_name[:255]
    record_id = uuid4()
    digest = hashlib.sha256(content).hexdigest()
    payload_dump = {
        "mode": "multipart",
        "employeeId": employee_id,
        "fileName": clean_name,
        "sha256": digest,
        "sizeBytes": len(content),
        "title": title,
        "category": meta.category,
    }

    def business_action() -> dict[str, Any]:
        file_obj = _store_file_object(
            session,
            file_storage=file_storage,
            filename=clean_name,
            content_type=content_type,
            content=content,
            uploaded_by=actor.id,
        )
        rec = PersonalFileRecord(
            id=record_id,
            employee_user_id=emp_uuid,
            file_id=file_obj.id,
            title=title[:255],
            category=meta.category,
            file_name=clean_name[:255],
            sha256=file_obj.sha256,
            size_bytes=file_obj.size,
            uploaded_by=actor.id,
            created_at=_utc_now(),
        )
        session.add(rec)
        session.flush()
        detail = _serialize_personal_file(rec)
        return {
            **detail,
            "applied": True,
            **action_audit(before={"exists": False, "id": str(record_id)}, after=detail),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="employee_record:write",
            risk_tier=RiskTier.CRITICAL,
            action="PersonalFile.files",
            entity="PersonalFile",
            entity_id=record_id,
            payload=payload_dump,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def upload_personal_file_json(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    employee_id: str,
    body: PersonalFileJsonInput,
    *,
    file_storage: FileStorage,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """JSON 元数据方式登记员工个人档案文件（Critical 档）."""
    permission_service.require(principal, "employee_record:write")
    actor = _require_effective_user(session, principal)
    emp_uuid = _parse_uuid_or_not_found(employee_id, message="员工不存在")
    if session.get(AppUser, emp_uuid) is None:
        raise not_found(message="员工不存在")

    record_id = uuid4()
    payload_dump = {
        "mode": "json",
        "employeeId": employee_id,
        **body.model_dump(mode="json", by_alias=True, exclude_none=True),
    }

    def business_action() -> dict[str, Any]:
        file_obj: FileObject
        if body.file_id is not None:
            loaded_obj = session.get(FileObject, body.file_id)
            if loaded_obj is None:
                raise not_found(message="引用文件对象不存在")
            file_obj = loaded_obj
        elif body.content_base64 is not None:
            try:
                raw_bytes = base64.b64decode(body.content_base64, validate=True)
            except binascii.Error as exc:
                raise APIError(
                    ErrorCode.VALIDATION_ERROR,
                    "contentBase64 不是有效的 Base64 数据",
                    status_code=422,
                ) from exc
            if len(raw_bytes) > MAX_PERSONAL_FILE_BYTES:
                raise APIError(ErrorCode.VALIDATION_ERROR, "文件超过大小限制", status_code=422)
            file_obj = _store_file_object(
                session,
                file_storage=file_storage,
                filename=body.file_name.strip(),
                content_type=body.content_type,
                content=raw_bytes,
                uploaded_by=actor.id,
            )
        else:
            raw_seed = json.dumps(
                {
                    "employeeId": employee_id,
                    "title": body.title.strip(),
                    "fileName": body.file_name.strip(),
                },
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
            digest = (
                body.sha256.lower()
                if body.sha256 is not None
                else hashlib.sha256(raw_seed).hexdigest()
            )
            existing = session.scalar(select(FileObject).where(FileObject.sha256 == digest))
            if existing is not None:
                file_obj = existing
            else:
                path = file_storage.write(digest, raw_seed)
                file_obj = FileObject(
                    id=uuid4(),
                    sha256=digest,
                    filename=body.file_name.strip()[:512],
                    content_type=body.content_type,
                    size=body.size_bytes if body.size_bytes > 0 else len(raw_seed),
                    storage_path=str(path),
                    uploaded_by=actor.id,
                    created_at=_utc_now(),
                )
                session.add(file_obj)
                session.flush()

        final_size = body.size_bytes if body.size_bytes > 0 else int(file_obj.size)
        rec = PersonalFileRecord(
            id=record_id,
            employee_user_id=emp_uuid,
            file_id=file_obj.id,
            title=body.title.strip(),
            category=body.category,
            file_name=body.file_name.strip(),
            sha256=body.sha256.lower() if body.sha256 is not None else file_obj.sha256,
            size_bytes=final_size,
            uploaded_by=actor.id,
            created_at=_utc_now(),
        )
        session.add(rec)
        session.flush()
        detail = _serialize_personal_file(rec)
        return {
            **detail,
            "applied": True,
            **action_audit(before={"exists": False, "id": str(record_id)}, after=detail),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="employee_record:write",
            risk_tier=RiskTier.CRITICAL,
            action="PersonalFile.files",
            entity="PersonalFile",
            entity_id=record_id,
            payload=payload_dump,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def download_personal_file(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    employee_id: str,
    file_record_id: str,
    body: PersonalFileDownloadInput,
    *,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """下载个人档案文件（校验本人/人事范围 + Critical 档 + 敏感下载审计）."""
    emp_uuid = _require_personal_read_access(session, principal, permission_service, employee_id)
    rec_uuid = _parse_uuid_or_not_found(file_record_id, message="个人档案文件不存在")
    rec = session.get(PersonalFileRecord, rec_uuid)
    if rec is None or rec.employee_user_id != emp_uuid:
        raise not_found(message="个人档案文件不存在")

    perms = permission_service.current_permissions(principal)
    required_perm = (
        "employee_record:read"
        if "employee_record:read" in perms or principal.is_agent
        else "employee_record:read_own"
    )
    payload_dump = {
        "employeeId": employee_id,
        "fileRecordId": str(rec.id),
        **body.model_dump(mode="json", by_alias=True, exclude_none=True),
    }

    def business_action() -> dict[str, Any]:
        detail = {
            **_serialize_personal_file(rec),
            "downloadUrl": f"/api/v1/files/{rec.file_id}" if rec.file_id is not None else None,
            "sensitiveDownload": True,
            "applied": True,
        }
        return {
            **detail,
            **action_audit(
                before={"id": str(rec.id), "employeeId": employee_id, "sensitiveDownload": False},
                after={"id": str(rec.id), "employeeId": employee_id, "sensitiveDownload": True},
            ),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission=required_perm,
            risk_tier=RiskTier.CRITICAL,
            action="PersonalFile.files_download",
            entity="PersonalFile",
            entity_id=rec.id,
            payload=payload_dump,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def get_onboarding_me(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """返回当前登录人所属主角色或个人的上手清单及可读入门文档推荐."""
    permission_service.require(principal, "document:read")
    user = _require_effective_user(session, principal)
    roles_sorted = sorted(principal.roles)
    primary_role = roles_sorted[0] if roles_sorted else "employee"

    personal_list = session.scalar(
        select(OnboardingChecklist)
        .where(OnboardingChecklist.user_id == user.id)
        .order_by(OnboardingChecklist.updated_at.desc())
    )
    template_list = session.scalar(
        select(OnboardingChecklist)
        .where(
            OnboardingChecklist.user_id.is_(None),
            OnboardingChecklist.role_slug == primary_role,
        )
        .order_by(OnboardingChecklist.updated_at.desc())
    )
    if template_list is None and roles_sorted:
        template_list = session.scalar(
            select(OnboardingChecklist)
            .where(
                OnboardingChecklist.user_id.is_(None),
                OnboardingChecklist.role_slug.in_(roles_sorted),
            )
            .order_by(OnboardingChecklist.updated_at.desc())
        )

    chosen = personal_list if personal_list is not None else template_list
    if chosen is not None:
        checklist_payload = _serialize_checklist(chosen)
    else:
        checklist_payload = {
            "id": None,
            "checklistId": None,
            "roleSlug": primary_role,
            "userId": str(user.id),
            "title": f"{primary_role} 上手清单",
            "items": [],
            "progress": {},
            "version": 1,
            "updatedBy": None,
            "createdAt": None,
            "updatedAt": None,
        }

    visible = _visible_spaces(session, principal)
    recommended: list[dict[str, Any]] = []
    if visible:
        pages = list(
            session.scalars(
                select(KbPage)
                .where(
                    KbPage.space_id.in_(list(visible.keys())),
                    KbPage.status == "published",
                )
                .order_by(KbPage.updated_at.desc())
                .limit(10)
            )
        )
        for page in pages:
            recommended.append(
                {
                    "id": str(page.id),
                    "docId": str(page.id),
                    "spaceId": str(page.space_id),
                    "spaceName": visible[page.space_id].name,
                    "title": page.title,
                    "slug": page.slug,
                    "tags": list(page.tags_json),
                    "href": f"/kb/docs/{page.id}",
                    "updatedAt": page.updated_at.isoformat(),
                }
            )

    return {
        "roleSlug": primary_role,
        "checklist": checklist_payload,
        "recommendedDocs": recommended,
    }


def update_onboarding_checklist(
    session: Session,
    principal: Principal,
    checklist_id: str,
    body: OnboardingChecklistUpdateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """维护分角色上手清单与引导条目（Critical 档，支持乐观锁）."""
    permission_service.require(principal, "document:write")
    user = _require_effective_user(session, principal)
    parsed = _parse_uuid_or_not_found(checklist_id, message="上手清单不存在")
    row = session.get(OnboardingChecklist, parsed)
    if row is None:
        raise not_found(message="上手清单不存在")

    if body.expected_version is not None and body.expected_version != int(row.version):
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "上手清单版本已变化",
            details={"expectedVersion": body.expected_version, "actualVersion": int(row.version)},
            status_code=409,
        )

    payload_dump = {
        "checklistId": str(row.id),
        **body.model_dump(mode="json", by_alias=True, exclude_none=True),
    }

    def business_action() -> dict[str, Any]:
        before_snap = _serialize_checklist(row)
        now = _utc_now()
        if body.title is not None:
            row.title = body.title.strip()
        if body.role_slug is not None:
            row.role_slug = body.role_slug.strip()
        if body.items is not None:
            row.items_json = [item.model_dump(mode="json", by_alias=True) for item in body.items]
            flag_modified(row, "items_json")
        if body.progress is not None:
            row.progress_json = dict(body.progress)
            flag_modified(row, "progress_json")
        row.version = int(row.version) + 1
        row.updated_by = user.id
        row.updated_at = now
        session.flush()
        after_snap = _serialize_checklist(row)
        return {
            **after_snap,
            "applied": True,
            **action_audit(before=before_snap, after=after_snap),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="document:write",
            risk_tier=RiskTier.CRITICAL,
            action="OnboardingChecklist.set_checklists",
            entity="OnboardingChecklist",
            entity_id=row.id,
            payload=payload_dump,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def ask_onboarding(
    session: Session,
    principal: Principal,
    body: OnboardingAskInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """上手只读问答: 仅基于当前人可见空间与角色上手清单检索回答并附带路由引导."""
    permission_service.require(principal, "document:read")
    user = _require_effective_user(session, principal)
    question_clean = body.question.strip()
    roles_sorted = sorted(principal.roles)
    primary_role = (
        body.role_slug.strip()
        if body.role_slug is not None and body.role_slug.strip()
        else (roles_sorted[0] if roles_sorted else "employee")
    )
    payload_dump = body.model_dump(mode="json", by_alias=True, exclude_none=True)

    def business_action() -> dict[str, Any]:
        visible = _visible_spaces(session, principal)
        tokens = [tok for tok in re.split(r"\s+", question_clean.casefold()) if tok]
        citations: list[dict[str, Any]] = []
        snippets: list[str] = []
        recommended_routes: list[dict[str, str]] = []

        if visible:
            space_ids = list(visible.keys())
            pages = list(
                session.scalars(
                    select(KbPage)
                    .where(KbPage.space_id.in_(space_ids), KbPage.status != "archived")
                    .order_by(KbPage.updated_at.desc())
                )
            )
            for page in pages:
                haystack = f"{page.title}\n{page.content_md}\n{page.slug}".casefold()
                if question_clean.casefold() in haystack or any(tok in haystack for tok in tokens):
                    excerpt = _excerpt_for(page.content_md, question_clean)
                    snippets.append(f"《{page.title}》: {excerpt}")
                    citations.append(
                        {
                            "sourceType": "kb_page",
                            "id": str(page.id),
                            "docId": str(page.id),
                            "spaceId": str(page.space_id),
                            "title": page.title,
                            "label": f"{visible[page.space_id].name} · {page.title}",
                            "href": f"/kb/docs/{page.id}",
                            "version": int(page.current_version_no),
                        }
                    )
                    if len(citations) >= 5:
                        break

            qa_rows = list(
                session.scalars(
                    select(KbQaPair)
                    .where(KbQaPair.space_id.in_(space_ids), KbQaPair.status != "archived")
                    .order_by(KbQaPair.updated_at.desc())
                )
            )
            for qa in qa_rows:
                haystack = f"{qa.question}\n{qa.answer_md}".casefold()
                if question_clean.casefold() in haystack or any(tok in haystack for tok in tokens):
                    snippets.append(
                        f"问答「{qa.question}」: {_excerpt_for(qa.answer_md, question_clean)}"
                    )
                    citations.append(
                        {
                            "sourceType": "kb_qa",
                            "id": str(qa.id),
                            "docId": str(qa.page_id) if qa.page_id is not None else str(qa.id),
                            "spaceId": str(qa.space_id),
                            "title": qa.question,
                            "label": f"问答 · {qa.question}",
                            "href": f"/kb/docs/{qa.page_id}"
                            if qa.page_id is not None
                            else "/kb/qa",
                            "version": int(qa.version),
                        }
                    )

        checklists = list(
            session.scalars(
                select(OnboardingChecklist).where(
                    or_(
                        OnboardingChecklist.user_id == user.id,
                        OnboardingChecklist.role_slug == primary_role,
                    )
                )
            )
        )
        for cl in checklists:
            for raw_item in list(cl.items_json):
                parsed_item = _OnboardingItemStored.model_validate(raw_item)
                desc = parsed_item.description if parsed_item.description is not None else ""
                haystack = f"{parsed_item.title} {desc}".casefold()
                if (
                    (
                        question_clean.casefold() in haystack
                        or any(tok in haystack for tok in tokens)
                    )
                    and parsed_item.route is not None
                    and parsed_item.route.strip()
                ):
                    recommended_routes.append(
                        {"title": parsed_item.title, "route": parsed_item.route.strip()}
                    )

        if snippets:
            dedup_snippets = list(dict.fromkeys(snippets))
            answer = "\n".join(dedup_snippets)
        elif recommended_routes:
            answer = "已为您匹配上手引导步骤，请通过下方引导链接前往操作。"
        else:
            answer = (
                "当前权限范围内暂未检索到匹配的入门指引，请联系管理员完善对应知识空间或上手清单。"
            )

        return {
            "question": question_clean,
            "roleSlug": primary_role,
            "answer": answer,
            "citations": citations,
            "recommendedRoutes": recommended_routes,
            "applied": True,
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="document:read",
            risk_tier=RiskTier.NONE,
            action="OnboardingChecklist.ask",
            entity="OnboardingChecklist",
            entity_id=None,
            payload=payload_dump,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


__all__ = [
    "CompileRunCreateInput",
    "IndexRebuildInput",
    "LintDismissInput",
    "LintRunCreateInput",
    "OnboardingAskInput",
    "OnboardingChecklistUpdateInput",
    "OnboardingItemInput",
    "PersonalFileDownloadInput",
    "PersonalFileJsonInput",
    "PersonalFileMetaInput",
    "QaSuggestInput",
    "ask_onboarding",
    "create_compile_run",
    "dismiss_lint_finding",
    "download_personal_file",
    "get_compile_run",
    "get_entity_pages",
    "get_kb_doc_sources",
    "get_kb_graph",
    "get_onboarding_me",
    "get_personal_files",
    "list_expiring_kb",
    "list_kb_qa",
    "list_lint_findings",
    "rebuild_kb_index",
    "run_kb_lint",
    "search_kb",
    "suggest_kb_qa",
    "update_onboarding_checklist",
    "upload_personal_file_json",
    "upload_personal_file_multipart",
]
