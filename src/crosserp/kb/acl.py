"""知识库空间 ACL、来源实体权限过滤与敏感读审计共享模块."""

# ruff: noqa: RUF002

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode
from crosserp.db.schema import IntegrationImportStaging, KbPage, KbSpace
from crosserp.ontology.catalog import load_catalog
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

_CATALOG = load_catalog()
REDACTED_SOURCE_TITLE = "无权查看"


class SpaceAclModel(BaseModel):
    """知识空间访问控制列表结构."""

    model_config = ConfigDict(extra="forbid")

    view_roles: list[str] = Field(default_factory=list, alias="viewRoles")
    edit_roles: list[str] = Field(default_factory=list, alias="editRoles")
    download_roles: list[str] = Field(default_factory=list, alias="downloadRoles")
    finance_only: bool = Field(default=False, alias="financeOnly")
    department: str | None = Field(default=None)


class SourceRefModel(BaseModel):
    """知识页来源引用条目."""

    model_config = ConfigDict(extra="forbid")

    kind: str
    ref: str
    row_no: int | None = Field(default=None, alias="rowNo")
    sha256: str | None = Field(default=None)
    title: str | None = Field(default=None)
    permission: str | None = Field(default=None)


def parse_space_acl(raw: Any) -> SpaceAclModel:
    """将数据库 acl_json 规范化为 SpaceAclModel."""
    return SpaceAclModel.model_validate(raw)


def can_view_space(principal: Principal, space: KbSpace) -> bool:
    """判定登录人或智能体对知识空间是否具备可见权限."""
    uid = principal.effective_user_id
    if uid is None:
        return False
    acl = parse_space_acl(space.acl_json)
    user_roles = set(principal.roles)
    is_admin = "admin" in user_roles
    if is_admin:
        return True
    uid_str = str(uid)
    members = {str(m) for m in space.members_json}
    if acl.finance_only or space.visibility == "finance_only":
        return "finance" in user_roles or "accountant" in user_roles or uid_str in members
    if space.visibility == "public" and not acl.view_roles:
        return True
    if uid_str in members or str(space.created_by) == uid_str:
        return True
    return bool(acl.view_roles and (user_roles & set(acl.view_roles)))


def can_edit_space(principal: Principal, space: KbSpace) -> bool:
    """判定登录人或智能体对知识空间是否具备编辑权限."""
    if not can_view_space(principal, space):
        return False
    user_roles = set(principal.roles)
    if "admin" in user_roles:
        return True
    acl = parse_space_acl(space.acl_json)
    uid = str(principal.effective_user_id)
    if acl.edit_roles:
        return bool(user_roles & set(acl.edit_roles)) or uid == str(space.created_by)
    return True


def require_space_view(session: Session, principal: Principal, space_id: UUID) -> KbSpace:
    """读取并校验空间可见权限，无权与不存在共用 404."""
    space = session.get(KbSpace, space_id)
    if space is None or not can_view_space(principal, space):
        raise APIError(ErrorCode.NOT_FOUND, "知识空间不存在", status_code=404)
    return space


def require_space_edit(session: Session, principal: Principal, space_id: UUID) -> KbSpace:
    """读取并校验空间编辑权限."""
    space = session.get(KbSpace, space_id)
    if space is None or not can_view_space(principal, space):
        raise APIError(ErrorCode.NOT_FOUND, "知识空间不存在", status_code=404)
    if not can_edit_space(principal, space):
        raise APIError(ErrorCode.FORBIDDEN, "无权编辑该知识空间", status_code=404)
    return space


def _required_permission_for_source(source: SourceRefModel) -> str | None:
    if source.permission is not None and source.permission.strip():
        return source.permission.strip()
    if source.kind == "raw_record":
        return "settlement:read"
    if source.kind == "file":
        return "document:read"
    if source.kind == "entity":
        entity_key = (
            source.ref.split(":", 1)[0].strip() if ":" in source.ref else source.ref.strip()
        )
        entity_def = _CATALOG.entity_by_id.get(entity_key)
        if entity_def is not None and entity_def.actions:
            perm_raw = entity_def.actions[0].permission
            return str(perm_raw[0]) if perm_raw != str(perm_raw) else str(perm_raw)
        return "system:read"
    return None


def filter_sources_for_principal(
    principal: Principal,
    permission_service: PermissionService,
    raw_sources: list[Any],
) -> list[dict[str, Any]]:
    """过滤知识页来源列表; 无权查看的来源统一屏蔽明文并仅返回 '无权查看'."""
    live_perms = permission_service.current_permissions(principal)
    filtered: list[dict[str, Any]] = []
    for item in raw_sources:
        source = SourceRefModel.model_validate(item)
        needed = _required_permission_for_source(source)
        has_access = needed is None or needed == "authenticated" or needed in live_perms
        if has_access:
            filtered.append(
                {
                    "kind": source.kind,
                    "ref": source.ref,
                    "rowNo": source.row_no,
                    "sha256": source.sha256,
                    "title": source.title,
                    "visible": True,
                }
            )
        else:
            filtered.append(
                {
                    "kind": source.kind,
                    "ref": REDACTED_SOURCE_TITLE,
                    "rowNo": None,
                    "sha256": None,
                    "title": REDACTED_SOURCE_TITLE,
                    "visible": False,
                }
            )
    return filtered


def ensure_entity_read_access(
    principal: Principal,
    permission_service: PermissionService,
    entity_type: str,
) -> None:
    """实体页双层权限首层: 先校验调用人是否拥有目标业务实体的读权限."""
    entity_def = _CATALOG.entity_by_id.get(entity_type)
    if entity_def is None:
        raise APIError(ErrorCode.NOT_FOUND, "实体类型不存在", status_code=404)
    read_perm: str | None
    read_perm = None
    for action_def in entity_def.actions:
        if action_def.kind == "查询":
            raw_p = action_def.permission
            read_perm = str(raw_p[0]) if raw_p != str(raw_p) else str(raw_p)
            break
    if read_perm is not None:
        permission_service.require(principal, read_perm)


def filter_pages_visible(
    session: Session,
    principal: Principal,
    pages: list[KbPage],
) -> list[KbPage]:
    """按空间可见性过滤知识页集合."""
    space_cache: dict[UUID, KbSpace | None] = {}
    visible: list[KbPage] = []
    for page in pages:
        if page.space_id not in space_cache:
            space_cache[page.space_id] = session.get(KbSpace, page.space_id)
        space = space_cache[page.space_id]
        if space is not None and can_view_space(principal, space):
            visible.append(page)
    return visible


def staging_summary(row: IntegrationImportStaging) -> dict[str, Any]:
    """构建平台导入草稿的审计摘要."""
    return {
        "id": str(row.id),
        "platform": row.platform,
        "connectorId": row.connector_id,
        "status": row.status,
    }


__all__ = [
    "REDACTED_SOURCE_TITLE",
    "SourceRefModel",
    "SpaceAclModel",
    "can_edit_space",
    "can_view_space",
    "ensure_entity_read_access",
    "filter_pages_visible",
    "filter_sources_for_principal",
    "parse_space_acl",
    "require_space_edit",
    "require_space_view",
    "staging_summary",
]
