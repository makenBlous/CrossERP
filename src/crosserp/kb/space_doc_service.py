"""P4-02a 知识空间、ACL、文件夹、文档版本、附件与发布审核核心服务."""

# 统一错误消息与实体名称沿用项目中文口径.
# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import (
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
    model_validator,
)
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.agent.guard import get_ai_mode
from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.approval.gateway import ApprovalGatewayImpl
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.db.schema import (
    Approval,
    AppUser,
    FileObject,
    KbFolder,
    KbPage,
    KbPageVersion,
    KbReview,
    KbSpace,
)
from crosserp.kb.acl import (
    SourceRefModel,
    SpaceAclModel,
    can_view_space,
    filter_pages_visible,
    filter_sources_for_principal,
    parse_space_acl,
    require_space_edit,
    require_space_view,
)
from crosserp.platform.audit import DefaultAuditRecorder
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.file_storage import FileStorage
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

MAX_KB_ATTACHMENT_BYTES = 10 * 1024 * 1024
_SLUG_SANITIZE_RE = re.compile(r"[^a-z0-9-]+")

_SPACE_SORT_COLUMNS: dict[str, Any] = {
    "code": KbSpace.code,
    "name": KbSpace.name,
    "visibility": KbSpace.visibility,
    "sensitivity": KbSpace.sensitivity,
    "createdAt": KbSpace.created_at,
    "updatedAt": KbSpace.updated_at,
}

_DOC_SORT_COLUMNS: dict[str, Any] = {
    "title": KbPage.title,
    "status": KbPage.status,
    "currentVersionNo": KbPage.current_version_no,
    "createdAt": KbPage.created_at,
    "updatedAt": KbPage.updated_at,
    "expiresAt": KbPage.expires_at,
}

_VERSION_SORT_COLUMNS: dict[str, Any] = {
    "versionNo": KbPageVersion.version_no,
    "createdAt": KbPageVersion.created_at,
    "title": KbPageVersion.title,
}

_REVIEW_SORT_COLUMNS: dict[str, Any] = {
    "createdAt": KbReview.created_at,
    "updatedAt": KbReview.updated_at,
    "decidedAt": KbReview.decided_at,
    "status": KbReview.status,
    "versionNo": KbReview.version_no,
}


class SpaceAclUpdateBody(CamelModel):
    """更新知识空间可见、编辑、下载权限与审核配置请求体."""

    view_roles: list[StrictStr] = Field(default_factory=list, alias="viewRoles")
    edit_roles: list[StrictStr] = Field(default_factory=list, alias="editRoles")
    download_roles: list[StrictStr] = Field(default_factory=list, alias="downloadRoles")
    finance_only: StrictBool = Field(default=False, alias="financeOnly")
    department: StrictStr | None = Field(default=None, max_length=128)
    visibility: Literal["public", "restricted", "private", "finance_only"] | None = Field(
        default=None
    )
    sensitivity: Literal["normal", "sensitive"] | None = Field(default=None)
    reviewer_user_ids: list[UUID] | None = Field(default=None, alias="reviewerUserIds")
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class SpaceMembersUpdateBody(CamelModel):
    """更新知识空间成员与角色可见范围请求体."""

    members: list[UUID] = Field(default_factory=list)
    view_roles: list[StrictStr] | None = Field(default=None, alias="viewRoles")
    edit_roles: list[StrictStr] | None = Field(default=None, alias="editRoles")
    download_roles: list[StrictStr] | None = Field(default=None, alias="downloadRoles")
    reviewer_user_ids: list[UUID] | None = Field(default=None, alias="reviewerUserIds")
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class FolderCreateBody(CamelModel):
    """新建知识空间文件夹请求体."""

    name: StrictStr = Field(min_length=1, max_length=128)
    parent_id: UUID | None = Field(default=None, alias="parentId")
    sort_order: StrictInt = Field(default=0, alias="sortOrder", ge=0)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("文件夹名称不能为空")
        return cleaned


def _strip_optional(value: str | None, empty_message: str) -> str | None:
    if value is not None:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError(empty_message)
        return cleaned
    return None


class FolderUpdateBody(CamelModel):
    """重命名或调整文件夹排序请求体."""

    name: StrictStr | None = Field(default=None, min_length=1, max_length=128)
    sort_order: StrictInt | None = Field(default=None, alias="sortOrder", ge=0)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)

    @field_validator("name")
    @classmethod
    def _validate_optional_name(cls, value: str | None) -> str | None:
        return _strip_optional(value, "文件夹名称不能为空")

    @model_validator(mode="after")
    def _require_any_change(self) -> FolderUpdateBody:
        if self.name is None and self.sort_order is None:
            raise ValueError("至少需要提供 name 或 sortOrder")
        return self


class DocCreateBody(CamelModel):
    """新建知识库文档草稿请求体."""

    space_id: UUID = Field(alias="spaceId")
    folder_id: UUID | None = Field(default=None, alias="folderId")
    title: StrictStr = Field(min_length=1, max_length=255)
    slug: StrictStr | None = Field(default=None, min_length=1, max_length=128)
    content_md: StrictStr = Field(default="", alias="contentMd")
    entity_type: StrictStr | None = Field(default=None, alias="entityType", max_length=64)
    entity_id: StrictStr | None = Field(default=None, alias="entityId", max_length=128)
    expires_at: datetime | None = Field(default=None, alias="expiresAt")
    sources: list[SourceRefModel] = Field(default_factory=list)
    tags: list[StrictStr] = Field(default_factory=list)

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("文档标题不能为空")
        return cleaned

    @field_validator("slug")
    @classmethod
    def _validate_slug(cls, value: str | None) -> str | None:
        return _strip_optional(value, "slug 不能为空白字符串")


class DocVersionCreateBody(CamelModel):
    """保存知识库文档新版本请求体."""

    title: StrictStr | None = Field(default=None, min_length=1, max_length=255)
    content_md: StrictStr = Field(alias="contentMd")
    change_note: StrictStr | None = Field(default=None, alias="changeNote", max_length=512)
    sources: list[SourceRefModel] | None = Field(default=None)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str | None) -> str | None:
        return _strip_optional(value, "文档标题不能为空")


class DocActionInputBody(CamelModel):
    """提交发布或归档文档的通用动作输入体."""

    comment: StrictStr | None = Field(default=None, max_length=2000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class DocAttachmentJsonBody(CamelModel):
    """JSON 方式上传文档附件请求体."""

    file_name: StrictStr = Field(alias="fileName", min_length=1, max_length=255)
    content_type: StrictStr = Field(
        default="application/octet-stream", alias="contentType", max_length=255
    )
    content: StrictStr = Field(min_length=1)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)

    @field_validator("file_name")
    @classmethod
    def _validate_file_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("文件名不能为空")
        return cleaned


class DocAttachmentMetaBody(CamelModel):
    """multipart 上传附件时的可选 meta JSON 对象."""

    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class ReviewDecideBody(CamelModel):
    """发布审核决定请求体."""

    decision: Literal["approve", "reject"]
    comment: StrictStr | None = Field(default=None, max_length=512)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is not None:
        aware = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        return aware.isoformat()
    return None


def _normalize_utc(dt: datetime | None) -> datetime | None:
    if dt is not None:
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return None


def _parse_uuid(raw_id: str, message: str) -> UUID:
    try:
        return UUID(str(raw_id).strip())
    except ValueError as exc:
        raise not_found(message=message) from exc


def _build_dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    db_mode = get_ai_mode(session)
    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )
    if db_mode != "normal" and dispatcher.ai_mode == "normal":
        dispatcher.ai_mode = db_mode
        dispatcher.ai_enabled = False
    return dispatcher


def _require_actor_uid(principal: Principal) -> UUID:
    uid = principal.effective_user_id
    if uid is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
    return uid


def _resolve_ordering(
    sort: str | None,
    columns: dict[str, Any],
    default_order: list[Any],
) -> list[Any]:
    if sort is None or sort.strip() == "":
        return default_order
    clauses: list[Any] = []
    for raw_part in sort.split(","):
        part = raw_part.strip()
        if not part:
            continue
        desc = part.startswith("-")
        field = part[1:] if desc else part
        if field not in columns:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"不支持的排序字段: {field}",
                status_code=422,
            )
        col = columns[field]
        clauses.append(col.desc() if desc else col.asc())
    return clauses if clauses else default_order


def _dedup_str_list(items: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in items:
        cleaned = raw.strip()
        if not cleaned:
            raise APIError(
                ErrorCode.VALIDATION_FAILED, "角色或标签元素不能为空白字符串", status_code=422
            )
        if cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return ordered


def _dedup_uuid_list(items: list[UUID]) -> list[UUID]:
    seen: set[UUID] = set()
    ordered: list[UUID] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def _validate_active_users(session: Session, user_ids: list[UUID]) -> list[UUID]:
    deduped = _dedup_uuid_list(user_ids)
    if not deduped:
        return []
    found = set(
        session.scalars(
            select(AppUser.id).where(AppUser.id.in_(deduped), AppUser.is_active.is_(True))
        )
    )
    missing = [str(uid) for uid in deduped if uid not in found]
    if missing:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "存在无效或已停用的用户账号",
            details={"userIds": missing},
            status_code=422,
        )
    return deduped


def _folder_out(row: KbFolder) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "folderId": str(row.id),
        "spaceId": str(row.space_id),
        "parentId": str(row.parent_id) if row.parent_id is not None else None,
        "name": row.name,
        "sortOrder": row.sort_order,
        "isActive": row.is_active,
        "version": row.version,
        "createdAt": _iso_utc(row.created_at),
        "updatedAt": _iso_utc(row.updated_at),
    }


def _space_out(session: Session, space: KbSpace) -> dict[str, Any]:
    acl = parse_space_acl(space.acl_json)
    folders = list(
        session.scalars(
            select(KbFolder)
            .where(KbFolder.space_id == space.id, KbFolder.is_active.is_(True))
            .order_by(KbFolder.sort_order.asc(), KbFolder.created_at.asc())
        )
    )
    return {
        "id": str(space.id),
        "code": space.code,
        "name": space.name,
        "visibility": space.visibility,
        "sensitivity": space.sensitivity,
        "reviewerUserIds": [str(uid) for uid in space.reviewer_user_ids_json],
        "acl": acl.model_dump(mode="json", by_alias=True),
        "members": [str(uid) for uid in space.members_json],
        "folders": [_folder_out(item) for item in folders],
        "version": space.version,
        "createdBy": str(space.created_by),
        "createdAt": _iso_utc(space.created_at),
        "updatedAt": _iso_utc(space.updated_at),
    }


def _page_out(
    page: KbPage,
    *,
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    return {
        "id": str(page.id),
        "spaceId": str(page.space_id),
        "folderId": str(page.folder_id) if page.folder_id is not None else None,
        "slug": page.slug,
        "title": page.title,
        "status": page.status,
        "currentVersionNo": page.current_version_no,
        "contentMd": page.content_md,
        "entityType": page.entity_type,
        "entityId": page.entity_id,
        "expiresAt": _iso_utc(page.expires_at),
        "sources": filter_sources_for_principal(principal, permission_service, page.sources_json),
        "tags": list(page.tags_json),
        "attachments": list(page.attachments_json),
        "approvalId": str(page.approval_id) if page.approval_id is not None else None,
        "version": page.version,
        "createdBy": str(page.created_by),
        "createdAt": _iso_utc(page.created_at),
        "updatedAt": _iso_utc(page.updated_at),
    }


def _version_out(row: KbPageVersion) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "pageId": str(row.page_id),
        "versionNo": row.version_no,
        "title": row.title,
        "contentMd": row.content_md,
        "changeNote": row.change_note,
        "sources": list(row.sources_json),
        "isActive": row.is_active,
        "createdBy": str(row.created_by),
        "createdAt": _iso_utc(row.created_at),
    }


def _review_out(row: KbReview, page: KbPage) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "pageId": str(row.page_id),
        "spaceId": str(page.space_id),
        "pageTitle": page.title,
        "pageStatus": page.status,
        "versionNo": row.version_no,
        "status": row.status,
        "reviewerUserId": str(row.reviewer_user_id) if row.reviewer_user_id is not None else None,
        "submittedBy": str(row.submitted_by),
        "decisionNote": row.decision_note,
        "decidedAt": _iso_utc(row.decided_at),
        "createdAt": _iso_utc(row.created_at),
        "updatedAt": _iso_utc(row.updated_at),
    }


def _resolve_valid_reviewers(
    session: Session,
    space: KbSpace,
    *,
    exclude_user_id: UUID,
) -> list[UUID]:
    candidate_ids: list[UUID] = []
    for raw_uid in space.reviewer_user_ids_json:
        try:
            parsed = UUID(str(raw_uid).strip())
        except ValueError:
            continue
        if parsed != exclude_user_id and parsed not in candidate_ids:
            candidate_ids.append(parsed)
    if not candidate_ids:
        return []
    active_ids = set(
        session.scalars(
            select(AppUser.id).where(
                AppUser.id.in_(candidate_ids),
                AppUser.is_active.is_(True),
            )
        )
    )
    return [uid for uid in candidate_ids if uid in active_ids]


def _make_slug(title: str, page_id: UUID) -> str:
    lowered = title.strip().casefold()
    cleaned = _SLUG_SANITIZE_RE.sub("-", lowered).strip("-")
    prefix = cleaned[:64] if cleaned else "doc"
    return f"{prefix}-{page_id.hex[:8]}"


def list_spaces(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """1. GET /kb/spaces — 分页查询当前调用人可见的知识空间."""
    permission_service.require(principal, "document:read")
    ordering = _resolve_ordering(
        sort, _SPACE_SORT_COLUMNS, [KbSpace.created_at.asc(), KbSpace.code.asc()]
    )
    stmt = select(KbSpace)
    if q is not None and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(KbSpace.code.ilike(like), KbSpace.name.ilike(like)))
    rows = list(session.scalars(stmt.order_by(*ordering)))
    visible = [space for space in rows if can_view_space(principal, space)]
    total = len(visible)
    offset = (page - 1) * page_size
    sliced = visible[offset : offset + page_size]
    return {
        "items": [_space_out(session, item) for item in sliced],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def get_space(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    space_id_raw: str,
) -> dict[str, Any]:
    """2. GET /kb/spaces/{id} — 获取空间详情（无权与不存在共用 404）."""
    permission_service.require(principal, "document:read")
    space_id = _parse_uuid(space_id_raw, "知识空间不存在")
    space = require_space_view(session, principal, space_id)
    return _space_out(session, space)


def set_space_acl(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    space_id_raw: str,
    body: SpaceAclUpdateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """3. PUT /kb/spaces/{id}/acl — 更新空间可见/编辑/下载权限（Critical, 仅真人）."""
    permission_service.require(principal, "document:write")
    space_id = _parse_uuid(space_id_raw, "知识空间不存在")
    space = require_space_edit(session, principal, space_id)
    dispatcher = _build_dispatcher(session, permission_service)

    view_roles = _dedup_str_list(body.view_roles)
    edit_roles = _dedup_str_list(body.edit_roles)
    download_roles = _dedup_str_list(body.download_roles)
    reviewer_ids: list[UUID] | None = (
        _validate_active_users(session, body.reviewer_user_ids)
        if body.reviewer_user_ids is not None
        else None
    )

    new_acl = SpaceAclModel(
        viewRoles=view_roles,
        editRoles=edit_roles,
        downloadRoles=download_roles,
        financeOnly=body.finance_only,
        department=body.department.strip() if body.department is not None else None,
    )
    payload_data = {
        "spaceId": str(space.id),
        "acl": new_acl.model_dump(mode="json", by_alias=True),
        "visibility": body.visibility,
        "sensitivity": body.sensitivity,
        "reviewerUserIds": [str(uid) for uid in reviewer_ids] if reviewer_ids is not None else None,
        "expectedVersion": body.expected_version,
    }

    def business_action() -> dict[str, Any]:
        target = require_space_edit(session, principal, space.id)
        if body.expected_version is not None and body.expected_version != target.version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "知识空间版本已变化",
                details={"expectedVersion": body.expected_version, "actualVersion": target.version},
            )
        before = _space_out(session, target)
        target.acl_json = new_acl.model_dump(mode="json", by_alias=True)
        flag_modified(target, "acl_json")
        if body.visibility is not None:
            target.visibility = body.visibility
        elif body.finance_only:
            target.visibility = "finance_only"
        elif target.visibility == "finance_only":
            target.visibility = "public"
        if body.sensitivity is not None:
            target.sensitivity = body.sensitivity
        elif body.finance_only:
            target.sensitivity = "sensitive"
        if reviewer_ids is not None:
            target.reviewer_user_ids_json = [str(uid) for uid in reviewer_ids]
            flag_modified(target, "reviewer_user_ids_json")
        target.version += 1
        target.updated_at = _utc_now()
        session.flush()
        after = _space_out(session, target)
        return {**after, **action_audit(before=before, after=after)}

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="document:write",
            risk_tier=RiskTier.CRITICAL,
            action="KbSpace.set_acl",
            entity="KbSpace",
            entity_id=space.id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def set_space_members(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    space_id_raw: str,
    body: SpaceMembersUpdateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """4. PUT /kb/spaces/{id}/members — 更新空间成员与可见角色（Critical, 仅真人）."""
    permission_service.require(principal, "document:write")
    space_id = _parse_uuid(space_id_raw, "知识空间不存在")
    space = require_space_edit(session, principal, space_id)
    dispatcher = _build_dispatcher(session, permission_service)

    member_ids = _validate_active_users(session, body.members)
    reviewer_ids = (
        _validate_active_users(session, body.reviewer_user_ids)
        if body.reviewer_user_ids is not None
        else None
    )
    view_roles = _dedup_str_list(body.view_roles) if body.view_roles is not None else None
    edit_roles = _dedup_str_list(body.edit_roles) if body.edit_roles is not None else None
    download_roles = (
        _dedup_str_list(body.download_roles) if body.download_roles is not None else None
    )

    payload_data = {
        "spaceId": str(space.id),
        "members": [str(uid) for uid in member_ids],
        "viewRoles": view_roles,
        "editRoles": edit_roles,
        "downloadRoles": download_roles,
        "reviewerUserIds": [str(uid) for uid in reviewer_ids] if reviewer_ids is not None else None,
        "expectedVersion": body.expected_version,
    }

    def business_action() -> dict[str, Any]:
        target = require_space_edit(session, principal, space.id)
        if body.expected_version is not None and body.expected_version != target.version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "知识空间版本已变化",
                details={"expectedVersion": body.expected_version, "actualVersion": target.version},
            )
        before = _space_out(session, target)
        target.members_json = [str(uid) for uid in member_ids]
        flag_modified(target, "members_json")
        current_acl = parse_space_acl(target.acl_json)
        if view_roles is not None or edit_roles is not None or download_roles is not None:
            updated_acl = SpaceAclModel(
                viewRoles=view_roles if view_roles is not None else current_acl.view_roles,
                editRoles=edit_roles if edit_roles is not None else current_acl.edit_roles,
                downloadRoles=(
                    download_roles if download_roles is not None else current_acl.download_roles
                ),
                financeOnly=current_acl.finance_only,
                department=current_acl.department,
            )
            target.acl_json = updated_acl.model_dump(mode="json", by_alias=True)
            flag_modified(target, "acl_json")
        if reviewer_ids is not None:
            target.reviewer_user_ids_json = [str(uid) for uid in reviewer_ids]
            flag_modified(target, "reviewer_user_ids_json")
        target.version += 1
        target.updated_at = _utc_now()
        session.flush()
        after = _space_out(session, target)
        return {**after, **action_audit(before=before, after=after)}

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="document:write",
            risk_tier=RiskTier.CRITICAL,
            action="KbSpace.set_members",
            entity="KbSpace",
            entity_id=space.id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def create_space_folder(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    space_id_raw: str,
    body: FolderCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """5. POST /kb/spaces/{id}/folders — 新建文件夹（中风险 24h 可撤销）."""
    permission_service.require(principal, "document:write")
    space_id = _parse_uuid(space_id_raw, "知识空间不存在")
    space = require_space_edit(session, principal, space_id)
    if body.parent_id is not None:
        parent = session.get(KbFolder, body.parent_id)
        if parent is None or parent.space_id != space.id or not parent.is_active:
            raise APIError(ErrorCode.VALIDATION_FAILED, "父文件夹不存在或已停用", status_code=422)

    dispatcher = _build_dispatcher(session, permission_service)
    folder_id = uuid4()
    payload_data = {
        "spaceId": str(space.id),
        "parentId": str(body.parent_id) if body.parent_id is not None else None,
        "name": body.name,
        "sortOrder": body.sort_order,
    }

    def business_action() -> dict[str, Any]:
        target = require_space_edit(session, principal, space.id)
        now = _utc_now()
        folder = KbFolder(
            id=folder_id,
            space_id=target.id,
            parent_id=body.parent_id,
            name=body.name,
            sort_order=body.sort_order,
            is_active=True,
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(folder)
        target.version += 1
        target.updated_at = now
        session.flush()
        before = {"exists": False, "folderId": str(folder.id)}
        after = _folder_out(folder)
        reverse_payload = {"folderId": str(folder.id)}
        return {
            **after,
            **action_audit(before=before, after=after),
            "undo": {
                "action": "KbSpace.revert_folder_create",
                "payload": {**reverse_payload, "permission": "document:write"},
            },
            "reverseAction": "KbSpace.revert_folder_create",
            "reversePayload": reverse_payload,
            "reversePermission": "document:write",
        }

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="document:write",
            risk_tier=RiskTier.MEDIUM,
            action="KbSpace.folders",
            entity="KbSpace",
            entity_id=space.id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def update_folder(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    folder_id_raw: str,
    body: FolderUpdateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """6. PATCH /kb/folders/{id} — 重命名或调整排序（中风险 24h 可撤销）."""
    permission_service.require(principal, "document:write")
    folder_id = _parse_uuid(folder_id_raw, "文件夹不存在")
    folder = session.get(KbFolder, folder_id)
    if folder is None or not folder.is_active:
        raise not_found(message="文件夹不存在")
    space = require_space_edit(session, principal, folder.space_id)
    dispatcher = _build_dispatcher(session, permission_service)

    payload_data = {
        "folderId": str(folder.id),
        "name": body.name,
        "sortOrder": body.sort_order,
        "expectedVersion": body.expected_version,
    }

    def business_action() -> dict[str, Any]:
        target_folder = session.get(KbFolder, folder.id)
        if target_folder is None or not target_folder.is_active:
            raise not_found(message="文件夹不存在")
        target_space = require_space_edit(session, principal, target_folder.space_id)
        if body.expected_version is not None and body.expected_version != target_folder.version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "文件夹版本已变化",
                details={
                    "expectedVersion": body.expected_version,
                    "actualVersion": target_folder.version,
                },
            )
        old_name = target_folder.name
        old_sort = target_folder.sort_order
        before = {
            "folderId": str(target_folder.id),
            "name": old_name,
            "sortOrder": old_sort,
        }
        now = _utc_now()
        if body.name is not None:
            target_folder.name = body.name
        if body.sort_order is not None:
            target_folder.sort_order = body.sort_order
        target_folder.version += 1
        target_folder.updated_at = now
        target_space.version += 1
        target_space.updated_at = now
        session.flush()
        after = _folder_out(target_folder)
        reverse_payload = {
            "folderId": str(target_folder.id),
            "name": old_name,
            "sortOrder": old_sort,
        }
        return {
            **after,
            **action_audit(before=before, after=after),
            "undo": {
                "action": "KbSpace.revert_folder_update",
                "payload": {**reverse_payload, "permission": "document:write"},
            },
            "reverseAction": "KbSpace.revert_folder_update",
            "reversePayload": reverse_payload,
            "reversePermission": "document:write",
        }

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="document:write",
            risk_tier=RiskTier.MEDIUM,
            action="KbSpace.update",
            entity="KbSpace",
            entity_id=space.id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def list_docs(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    space_id_raw: str | None,
    status: str | None,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """7. GET /kb/docs — 文档列表（严格按 can_view_space 过滤）."""
    permission_service.require(principal, "document:read")
    ordering = _resolve_ordering(
        sort, _DOC_SORT_COLUMNS, [KbPage.updated_at.desc(), KbPage.created_at.desc()]
    )
    stmt = select(KbPage)
    if space_id_raw is not None and space_id_raw.strip():
        parsed_space_id = _parse_uuid(space_id_raw, "知识空间不存在")
        stmt = stmt.where(KbPage.space_id == parsed_space_id)
    if status is not None and status.strip():
        stmt = stmt.where(KbPage.status == status.strip())
    if q is not None and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                KbPage.title.ilike(like),
                KbPage.slug.ilike(like),
                KbPage.content_md.ilike(like),
            )
        )
    all_pages = list(session.scalars(stmt.order_by(*ordering)))
    visible = filter_pages_visible(session, principal, all_pages)
    total = len(visible)
    offset = (page - 1) * page_size
    sliced = visible[offset : offset + page_size]
    return {
        "items": [
            _page_out(item, principal=principal, permission_service=permission_service)
            for item in sliced
        ],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def create_doc(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: DocCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """8. POST /kb/docs — 新建文档草稿及初始版本 v1（中风险 24h 可撤销）."""
    permission_service.require(principal, "document:create")
    actor_uid = _require_actor_uid(principal)
    space = require_space_edit(session, principal, body.space_id)
    if body.folder_id is not None:
        folder = session.get(KbFolder, body.folder_id)
        if folder is None or folder.space_id != space.id or not folder.is_active:
            raise APIError(ErrorCode.VALIDATION_FAILED, "目标文件夹不存在或已停用", status_code=422)

    dispatcher = _build_dispatcher(session, permission_service)
    page_id = uuid4()
    slug = body.slug if body.slug is not None else _make_slug(body.title, page_id)
    sources_json = [src.model_dump(mode="json", by_alias=True) for src in body.sources]
    tags_json = _dedup_str_list(body.tags)
    expires_at = _normalize_utc(body.expires_at)

    payload_data = {
        "spaceId": str(space.id),
        "folderId": str(body.folder_id) if body.folder_id is not None else None,
        "title": body.title,
        "slug": body.slug,
        "contentMd": body.content_md,
        "entityType": body.entity_type,
        "entityId": body.entity_id,
        "expiresAt": _iso_utc(expires_at),
        "sources": sources_json,
        "tags": tags_json,
    }

    def business_action() -> dict[str, Any]:
        target_space = require_space_edit(session, principal, space.id)
        now = _utc_now()
        page_row = KbPage(
            id=page_id,
            space_id=target_space.id,
            folder_id=body.folder_id,
            slug=slug,
            title=body.title,
            status="draft",
            current_version_no=1,
            content_md=body.content_md,
            entity_type=body.entity_type,
            entity_id=body.entity_id,
            expires_at=expires_at,
            sources_json=sources_json,
            tags_json=tags_json,
            attachments_json=[],
            approval_id=None,
            version=1,
            created_by=actor_uid,
            created_at=now,
            updated_at=now,
        )
        ver_row = KbPageVersion(
            id=uuid4(),
            page_id=page_id,
            version_no=1,
            title=body.title,
            content_md=body.content_md,
            change_note="初始草稿",
            sources_json=sources_json,
            is_active=True,
            created_by=actor_uid,
            created_at=now,
        )
        session.add(page_row)
        session.add(ver_row)
        session.flush()
        before = {"exists": False, "id": str(page_id)}
        after = _page_out(page_row, principal=principal, permission_service=permission_service)
        return {
            **after,
            **action_audit(before=before, after=after),
            "undo": {
                "action": "KnowledgePage.cancel_draft",
                "payload": {"permission": "document:create"},
            },
            "reverseAction": "KnowledgePage.cancel_draft",
            "reversePayload": {},
            "reversePermission": "document:create",
        }

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="document:create",
            risk_tier=RiskTier.MEDIUM,
            action="KnowledgePage.create",
            entity="KnowledgePage",
            entity_id=page_id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def get_doc(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page_id_raw: str,
    request_id: str | None,
) -> dict[str, Any]:
    """9. GET /kb/docs/{id} — 获取文档详情（sensitive/finance_only 空间写敏感读审计）."""
    permission_service.require(principal, "document:read")
    page_id = _parse_uuid(page_id_raw, "知识页不存在")
    page = session.get(KbPage, page_id)
    if page is None:
        raise not_found(message="知识页不存在")
    space = require_space_view(session, principal, page.space_id)
    audit_log_id: str | None
    if space.sensitivity == "sensitive" or space.visibility == "finance_only":
        audit_row = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="KnowledgePage",
            action="KnowledgePage.get",
            diff={
                "pageId": str(page.id),
                "spaceId": str(space.id),
                "sensitivity": space.sensitivity,
                "visibility": space.visibility,
                "sensitiveRead": True,
            },
            request_id=request_id,
        )
        audit_log_id = str(audit_row.id)
    else:
        audit_log_id = None
    return {
        **_page_out(page, principal=principal, permission_service=permission_service),
        "auditLogId": audit_log_id,
    }


def list_doc_versions(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page_id_raw: str,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """10. GET /kb/docs/{id}/versions — 分页查询文档版本历史."""
    permission_service.require(principal, "document:read")
    page_id = _parse_uuid(page_id_raw, "知识页不存在")
    doc = session.get(KbPage, page_id)
    if doc is None:
        raise not_found(message="知识页不存在")
    require_space_view(session, principal, doc.space_id)
    ordering = _resolve_ordering(sort, _VERSION_SORT_COLUMNS, [KbPageVersion.version_no.desc()])
    stmt = select(KbPageVersion).where(
        KbPageVersion.page_id == doc.id,
        KbPageVersion.is_active.is_(True),
    )
    if q is not None and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                KbPageVersion.title.ilike(like),
                KbPageVersion.change_note.ilike(like),
                KbPageVersion.content_md.ilike(like),
            )
        )
    all_versions = list(session.scalars(stmt.order_by(*ordering)))
    total = len(all_versions)
    offset = (page - 1) * page_size
    sliced = all_versions[offset : offset + page_size]
    return {
        "items": [_version_out(item) for item in sliced],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def create_doc_version(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page_id_raw: str,
    body: DocVersionCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """11. POST /kb/docs/{id}/versions — 保存文档新版本（中风险 24h 可撤销）."""
    permission_service.require(principal, "document:write")
    actor_uid = _require_actor_uid(principal)
    page_id = _parse_uuid(page_id_raw, "知识页不存在")
    doc = session.get(KbPage, page_id)
    if doc is None:
        raise not_found(message="知识页不存在")
    require_space_edit(session, principal, doc.space_id)
    dispatcher = _build_dispatcher(session, permission_service)

    sources_json = (
        [src.model_dump(mode="json", by_alias=True) for src in body.sources]
        if body.sources is not None
        else None
    )
    payload_data = {
        "pageId": str(doc.id),
        "title": body.title,
        "contentMd": body.content_md,
        "changeNote": body.change_note,
        "sources": sources_json,
        "expectedVersion": body.expected_version,
    }

    def business_action() -> dict[str, Any]:
        target = session.get(KbPage, doc.id)
        if target is None:
            raise not_found(message="知识页不存在")
        require_space_edit(session, principal, target.space_id)
        if target.status == "archived":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "已归档文档不能新增版本",
                status_code=409,
            )
        if body.expected_version is not None and body.expected_version != target.version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "文档版本已变化",
                details={"expectedVersion": body.expected_version, "actualVersion": target.version},
            )
        old_no = target.current_version_no
        before = {
            "id": str(target.id),
            "currentVersionNo": old_no,
            "title": target.title,
        }
        max_ver = session.scalar(
            select(func.max(KbPageVersion.version_no)).where(KbPageVersion.page_id == target.id)
        )
        new_no = (int(max_ver) if max_ver is not None else 0) + 1
        new_title = body.title if body.title is not None else target.title
        next_sources = sources_json if sources_json is not None else list(target.sources_json)
        now = _utc_now()
        ver_row = KbPageVersion(
            id=uuid4(),
            page_id=target.id,
            version_no=new_no,
            title=new_title,
            content_md=body.content_md,
            change_note=body.change_note,
            sources_json=next_sources,
            is_active=True,
            created_by=actor_uid,
            created_at=now,
        )
        session.add(ver_row)
        target.current_version_no = new_no
        target.title = new_title
        target.content_md = body.content_md
        target.sources_json = next_sources
        flag_modified(target, "sources_json")
        target.version += 1
        target.updated_at = now
        session.flush()
        after = _page_out(target, principal=principal, permission_service=permission_service)
        reverse_payload = {"addedVersionNo": new_no, "previousVersionNo": old_no}
        return {
            **after,
            "addedVersionNo": new_no,
            "previousVersionNo": old_no,
            **action_audit(before=before, after=after),
            "undo": {
                "action": "KnowledgePage.revert_version",
                "payload": {**reverse_payload, "permission": "document:write"},
            },
            "reverseAction": "KnowledgePage.revert_version",
            "reversePayload": reverse_payload,
            "reversePermission": "document:write",
        }

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="document:write",
            risk_tier=RiskTier.MEDIUM,
            action="KnowledgePage.versions",
            entity="KnowledgePage",
            entity_id=doc.id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def submit_doc(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page_id_raw: str,
    body: DocActionInputBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """12. POST /kb/docs/{id}/submit — 提交发布审核（08 v4 第 12.1 节审核人规则）."""
    permission_service.require(principal, "document:submit")
    submitter_id = _require_actor_uid(principal)
    page_id = _parse_uuid(page_id_raw, "知识页不存在")
    doc = session.get(KbPage, page_id)
    if doc is None:
        raise not_found(message="知识页不存在")
    space = require_space_edit(session, principal, doc.space_id)
    dispatcher = _build_dispatcher(session, permission_service)

    payload_data = {
        "pageId": str(doc.id),
        "versionNo": doc.current_version_no,
        "comment": body.comment,
        "expectedVersion": body.expected_version,
    }

    def business_action() -> dict[str, Any]:
        target = session.get(KbPage, doc.id)
        if target is None:
            raise not_found(message="知识页不存在")
        target_space = require_space_edit(session, principal, target.space_id)
        if target.status != "draft":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "仅草稿状态文档可提交发布审核",
                status_code=409,
            )
        if body.expected_version is not None and body.expected_version != target.version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "文档版本已变化",
                details={"expectedVersion": body.expected_version, "actualVersion": target.version},
            )
        before = _page_out(target, principal=principal, permission_service=permission_service)
        valid_reviewers = _resolve_valid_reviewers(
            session, target_space, exclude_user_id=submitter_id
        )
        now = _utc_now()
        review_id = uuid4()
        if valid_reviewers or principal.is_agent:
            approval_sub = ApprovalGatewayImpl(session).submit(
                principal=principal,
                entity="KnowledgePage",
                action="KnowledgePage.submit",
                payload=payload_data,
                risk_tier=RiskTier.HIGH.value,
                approval_type="knowledgepage",
                target_id=str(target.id),
                effect={"action": "KnowledgePage.submit", "pageId": str(target.id)},
                request_id=request_id,
            )
            review_row = KbReview(
                id=review_id,
                page_id=target.id,
                version_no=target.current_version_no,
                status="pending",
                reviewer_user_id=valid_reviewers[0] if valid_reviewers else None,
                submitted_by=submitter_id,
                decision_note=body.comment,
                decided_at=None,
                created_at=now,
                updated_at=now,
            )
            session.add(review_row)
            target.status = "in_review"
            target.approval_id = approval_sub.approval_id
            target.version += 1
            target.updated_at = now
            session.flush()
            after = _page_out(target, principal=principal, permission_service=permission_service)
            return {
                **after,
                "reviewId": str(review_row.id),
                "reviewStatus": review_row.status,
                "applied": False,
                **action_audit(before=before, after=after),
            }

        review_row = KbReview(
            id=review_id,
            page_id=target.id,
            version_no=target.current_version_no,
            status="auto_published",
            reviewer_user_id=None,
            submitted_by=submitter_id,
            decision_note="未配置审核人，提交即发布并留痕",
            decided_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(review_row)
        target.status = "published"
        target.version += 1
        target.updated_at = now
        session.flush()
        after = _page_out(target, principal=principal, permission_service=permission_service)
        return {
            **after,
            "reviewId": str(review_row.id),
            "reviewStatus": review_row.status,
            "applied": True,
            **action_audit(before=before, after=after),
        }

    dispatched = cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="document:submit",
            risk_tier=RiskTier.HIGH,
            action="KnowledgePage.submit",
            entity="KnowledgePage",
            entity_id=doc.id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )

    if principal.is_agent and dispatched.get("applied") is False and "approvalId" in dispatched:
        approval_uuid = UUID(str(dispatched["approvalId"]))
        existing_review = session.scalar(
            select(KbReview)
            .where(
                KbReview.page_id == doc.id,
                KbReview.version_no == doc.current_version_no,
                KbReview.status == "pending",
            )
            .order_by(KbReview.created_at.desc())
        )
        if doc.approval_id == approval_uuid and existing_review is not None:
            return {
                **dispatched,
                "pageId": str(doc.id),
                "pageStatus": doc.status,
                "reviewId": str(existing_review.id),
                "reviewStatus": existing_review.status,
            }
        if doc.status != "draft":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "仅草稿状态文档可提交发布审核",
                status_code=409,
            )
        if body.expected_version is not None and body.expected_version != doc.version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "文档版本已变化",
                details={"expectedVersion": body.expected_version, "actualVersion": doc.version},
            )
        valid_reviewers = _resolve_valid_reviewers(session, space, exclude_user_id=submitter_id)
        now = _utc_now()
        review_row = KbReview(
            id=uuid4(),
            page_id=doc.id,
            version_no=doc.current_version_no,
            status="pending",
            reviewer_user_id=valid_reviewers[0] if valid_reviewers else None,
            submitted_by=submitter_id,
            decision_note=body.comment,
            decided_at=None,
            created_at=now,
            updated_at=now,
        )
        session.add(review_row)
        doc.status = "in_review"
        doc.approval_id = approval_uuid
        doc.version += 1
        doc.updated_at = now
        session.flush()
        return {
            **dispatched,
            "pageId": str(doc.id),
            "pageStatus": doc.status,
            "reviewId": str(review_row.id),
            "reviewStatus": review_row.status,
        }

    return dispatched


def archive_doc(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page_id_raw: str,
    body: DocActionInputBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """13. POST /kb/docs/{id}/archive — 撤回/归档文档（Critical, 仅真人）."""
    permission_service.require(principal, "document:write")
    page_id = _parse_uuid(page_id_raw, "知识页不存在")
    doc = session.get(KbPage, page_id)
    if doc is None:
        raise not_found(message="知识页不存在")
    require_space_edit(session, principal, doc.space_id)
    dispatcher = _build_dispatcher(session, permission_service)

    payload_data = {
        "pageId": str(doc.id),
        "comment": body.comment,
        "expectedVersion": body.expected_version,
    }

    def business_action() -> dict[str, Any]:
        target = session.get(KbPage, doc.id)
        if target is None:
            raise not_found(message="知识页不存在")
        require_space_edit(session, principal, target.space_id)
        if target.status == "archived":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "文档已处于归档状态",
                status_code=409,
            )
        if body.expected_version is not None and body.expected_version != target.version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "文档版本已变化",
                details={"expectedVersion": body.expected_version, "actualVersion": target.version},
            )
        before = _page_out(target, principal=principal, permission_service=permission_service)
        now = _utc_now()
        pending_reviews = list(
            session.scalars(
                select(KbReview).where(KbReview.page_id == target.id, KbReview.status == "pending")
            )
        )
        for review in pending_reviews:
            review.status = "cancelled"
            review.decision_note = body.comment if body.comment is not None else "文档已撤回归档"
            review.decided_at = now
            review.updated_at = now
        target.status = "archived"
        target.version += 1
        target.updated_at = now
        session.flush()
        after = _page_out(target, principal=principal, permission_service=permission_service)
        return {**after, **action_audit(before=before, after=after)}

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="document:write",
            risk_tier=RiskTier.CRITICAL,
            action="KnowledgePage.archive",
            entity="KnowledgePage",
            entity_id=doc.id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _save_file_object(
    session: Session,
    *,
    file_storage: FileStorage,
    filename: str,
    content_type: str | None,
    content: bytes,
    uploaded_by: UUID,
) -> FileObject:
    size = len(content)
    if size == 0:
        raise APIError(ErrorCode.VALIDATION_ERROR, "附件内容不能为空", status_code=422)
    if size > MAX_KB_ATTACHMENT_BYTES:
        raise APIError(ErrorCode.VALIDATION_ERROR, "附件超过 10MB 大小限制", status_code=422)
    digest = hashlib.sha256(content).hexdigest()
    existing = session.scalar(select(FileObject).where(FileObject.sha256 == digest))
    if existing is not None:
        return existing
    storage_path = file_storage.write(digest, content)
    row = FileObject(
        id=uuid4(),
        sha256=digest,
        filename=filename,
        content_type=content_type,
        size=size,
        storage_path=str(storage_path),
        uploaded_by=uploaded_by,
        created_at=_utc_now(),
    )
    session.add(row)
    session.flush()
    return row


def _attach_file_to_doc(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page_id_raw: str,
    filename: str,
    content_type: str | None,
    content: bytes,
    expected_version: int | None,
    file_storage: FileStorage,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    permission_service.require(principal, "document:write")
    actor_uid = _require_actor_uid(principal)
    page_id = _parse_uuid(page_id_raw, "知识页不存在")
    doc = session.get(KbPage, page_id)
    if doc is None:
        raise not_found(message="知识页不存在")
    require_space_edit(session, principal, doc.space_id)
    dispatcher = _build_dispatcher(session, permission_service)

    digest = hashlib.sha256(content).hexdigest()
    payload_data = {
        "pageId": str(doc.id),
        "fileName": filename,
        "contentType": content_type,
        "sha256": digest,
        "size": len(content),
        "expectedVersion": expected_version,
    }
    att_id = uuid4()

    def business_action() -> dict[str, Any]:
        target = session.get(KbPage, doc.id)
        if target is None:
            raise not_found(message="知识页不存在")
        require_space_edit(session, principal, target.space_id)
        if target.status == "archived":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "已归档文档不能上传附件",
                status_code=409,
            )
        if expected_version is not None and expected_version != target.version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "文档版本已变化",
                details={"expectedVersion": expected_version, "actualVersion": target.version},
            )
        file_obj = _save_file_object(
            session,
            file_storage=file_storage,
            filename=filename,
            content_type=content_type,
            content=content,
            uploaded_by=actor_uid,
        )
        now = _utc_now()
        before_attachments = list(target.attachments_json)
        before = {"id": str(target.id), "attachments": before_attachments}
        entry = {
            "id": str(att_id),
            "fileId": str(file_obj.id),
            "fileName": filename,
            "contentType": content_type if content_type is not None else "application/octet-stream",
            "size": file_obj.size,
            "sha256": file_obj.sha256,
            "uploadedBy": str(actor_uid),
            "uploadedAt": _iso_utc(now),
        }
        updated_attachments = [*before_attachments, entry]
        target.attachments_json = updated_attachments
        flag_modified(target, "attachments_json")
        target.version += 1
        target.updated_at = now
        session.flush()
        after = _page_out(target, principal=principal, permission_service=permission_service)
        reverse_payload = {"attachmentId": str(att_id)}
        return {
            **after,
            "attachmentId": str(att_id),
            "fileId": str(file_obj.id),
            **action_audit(before=before, after=after),
            "undo": {
                "action": "KnowledgePage.revert_attachment",
                "payload": {**reverse_payload, "permission": "document:write"},
            },
            "reverseAction": "KnowledgePage.revert_attachment",
            "reversePayload": reverse_payload,
            "reversePermission": "document:write",
        }

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="document:write",
            risk_tier=RiskTier.MEDIUM,
            action="KnowledgePage.attachments",
            entity="KnowledgePage",
            entity_id=doc.id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def add_doc_attachment_upload(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page_id_raw: str,
    filename: str,
    content_type: str | None,
    content: bytes,
    meta_raw: str | None,
    file_storage: FileStorage,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """14a. POST /kb/docs/{id}/attachments — multipart 文件上传附件."""
    cleaned_name = filename.strip()
    if not cleaned_name:
        raise APIError(ErrorCode.VALIDATION_ERROR, "文件名不能为空", status_code=422)
    expected_version: int | None
    if meta_raw is not None and meta_raw.strip():
        try:
            loaded_meta = json.loads(meta_raw)
        except json.JSONDecodeError as exc:
            raise APIError(
                ErrorCode.VALIDATION_ERROR, "meta 不是合法 JSON", status_code=422
            ) from exc
        if type(loaded_meta) is not dict:
            raise APIError(ErrorCode.VALIDATION_ERROR, "meta 必须是 JSON 对象", status_code=422)
        try:
            parsed_meta = DocAttachmentMetaBody.model_validate(loaded_meta)
        except ValidationError as exc:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "meta 参数校验失败",
                details={"errors": str(exc)},
                status_code=422,
            ) from exc
        expected_version = parsed_meta.expected_version
    else:
        expected_version = None
    return _attach_file_to_doc(
        session,
        principal=principal,
        permission_service=permission_service,
        page_id_raw=page_id_raw,
        filename=cleaned_name,
        content_type=content_type,
        content=content,
        expected_version=expected_version,
        file_storage=file_storage,
        idempotency_key=idempotency_key,
        request_id=request_id,
        tool_call_id=tool_call_id,
    )


def add_doc_attachment_json(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page_id_raw: str,
    body: DocAttachmentJsonBody,
    file_storage: FileStorage,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """14b. POST /kb/docs/{id}/attachments — JSON 上传附件."""
    return _attach_file_to_doc(
        session,
        principal=principal,
        permission_service=permission_service,
        page_id_raw=page_id_raw,
        filename=body.file_name,
        content_type=body.content_type,
        content=body.content.encode("utf-8"),
        expected_version=body.expected_version,
        file_storage=file_storage,
        idempotency_key=idempotency_key,
        request_id=request_id,
        tool_call_id=tool_call_id,
    )


def list_reviews(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    status: str | None,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """15. GET /kb/reviews — 分页查询可见空间下的发布审核记录."""
    permission_service.require(principal, "document:approve")
    ordering = _resolve_ordering(sort, _REVIEW_SORT_COLUMNS, [KbReview.created_at.desc()])
    stmt = select(KbReview, KbPage).join(KbPage, KbReview.page_id == KbPage.id)
    if status is not None and status.strip():
        stmt = stmt.where(KbReview.status == status.strip())
    if q is not None and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                KbPage.title.ilike(like),
                KbPage.slug.ilike(like),
                KbReview.decision_note.ilike(like),
            )
        )
    rows = list(session.execute(stmt.order_by(*ordering)).all())
    space_cache: dict[UUID, KbSpace | None] = {}
    visible: list[tuple[KbReview, KbPage]] = []
    for review, doc in rows:
        if doc.space_id not in space_cache:
            space_cache[doc.space_id] = session.get(KbSpace, doc.space_id)
        space = space_cache[doc.space_id]
        if space is not None and can_view_space(principal, space):
            visible.append((review, doc))
    total = len(visible)
    offset = (page - 1) * page_size
    sliced = visible[offset : offset + page_size]
    return {
        "items": [_review_out(review, doc) for review, doc in sliced],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def decide_review(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    review_id_raw: str,
    body: ReviewDecideBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """16. POST /kb/reviews/{id}/decide — 审核发布或驳回（Critical, 仅真人, 禁止自审）."""
    permission_service.require(principal, "document:approve")
    reviewer_uid = _require_actor_uid(principal)
    review_id = _parse_uuid(review_id_raw, "审核单不存在")
    review = session.get(KbReview, review_id)
    if review is None:
        raise not_found(message="审核单不存在")
    doc = session.get(KbPage, review.page_id)
    if doc is None:
        raise not_found(message="知识页不存在")
    require_space_view(session, principal, doc.space_id)
    dispatcher = _build_dispatcher(session, permission_service)

    payload_data = {
        "reviewId": str(review.id),
        "decision": body.decision,
        "comment": body.comment,
    }

    def business_action() -> dict[str, Any]:
        target_review = session.get(KbReview, review.id)
        if target_review is None:
            raise not_found(message="审核单不存在")
        target_doc = session.get(KbPage, target_review.page_id)
        if target_doc is None:
            raise not_found(message="知识页不存在")
        require_space_view(session, principal, target_doc.space_id)
        if target_review.status != "pending":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "该审核单已处理，不可重复审核",
                status_code=409,
            )
        if target_review.submitted_by == reviewer_uid:
            raise APIError(
                ErrorCode.SELF_APPROVAL_FORBIDDEN,
                "提交人本人不能审核自己提交的文档",
                status_code=409,
            )

        before = {
            **_review_out(target_review, target_doc),
            "pageStatus": target_doc.status,
        }
        now = _utc_now()
        if body.decision == "approve":
            target_review.status = "approved"
            target_doc.status = "published"
        else:
            target_review.status = "rejected"
            target_doc.status = "draft"
        target_review.reviewer_user_id = reviewer_uid
        target_review.decision_note = body.comment
        target_review.decided_at = now
        target_review.updated_at = now
        target_doc.version += 1
        target_doc.updated_at = now

        if target_doc.approval_id is not None:
            approval_row = session.get(Approval, target_doc.approval_id)
            if (
                approval_row is not None
                and approval_row.state == "pending"
                and str(reviewer_uid)
                not in {
                    approval_row.requested_by,
                    str(approval_row.on_behalf_of) if approval_row.on_behalf_of else "",
                }
            ):
                ApprovalGatewayImpl(session).decide(
                    approval_row.id,
                    principal=principal,
                    decision=body.decision,
                    comment=body.comment,
                    request_id=request_id,
                )

        session.flush()
        after = _review_out(target_review, target_doc)
        return {**after, **action_audit(before=before, after=after)}

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="document:approve",
            risk_tier=RiskTier.CRITICAL,
            action="KnowledgePage.decide",
            entity="KnowledgePage",
            entity_id=doc.id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


__all__ = [
    "DocActionInputBody",
    "DocAttachmentJsonBody",
    "DocCreateBody",
    "DocVersionCreateBody",
    "FolderCreateBody",
    "FolderUpdateBody",
    "ReviewDecideBody",
    "SpaceAclUpdateBody",
    "SpaceMembersUpdateBody",
    "add_doc_attachment_json",
    "add_doc_attachment_upload",
    "archive_doc",
    "create_doc",
    "create_doc_version",
    "create_space_folder",
    "decide_review",
    "get_doc",
    "get_space",
    "list_doc_versions",
    "list_docs",
    "list_reviews",
    "list_spaces",
    "set_space_acl",
    "set_space_members",
    "submit_doc",
    "update_folder",
]
