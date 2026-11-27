"""平台 SKU 映射业务动作。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import Field
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.db.schema import SkuMapping, Store
from crosserp.iam.scope import AllStores
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import action_audit
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal


class MappingCreateInput(CamelModel):
    """创建 SKU 映射的 JSON 输入。"""

    id: UUID = Field(default_factory=uuid4)
    store_id: UUID
    platform_sku: str = Field(min_length=1, max_length=128)
    internal_sku: str = Field(min_length=1, max_length=128)
    confidence: str = Field(default="medium", min_length=1, max_length=32)
    source: Literal["rule", "ai", "human"] | None = None
    state: Literal["suggested", "confirmed"] | None = None

    model_config = CamelModel.model_config | {"str_strip_whitespace": True}


class MappingConfirmInput(CamelModel):
    """确认 SKU 映射的 JSON 输入。"""

    id: UUID
    expected_version: int | None = Field(default=None, ge=0)
    comment: str | None = None
    reason: str | None = None


def apply_sku_mapping_confirm(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    return confirm_mapping(
        session,
        principal,
        UUID(effect["entityId"]),
        permission_service=permission_service,
        expected_version=effect["boundVersion"],
    )


def sku_mapping_version(session: Session, entity_id: str) -> int:
    row = session.get(SkuMapping, UUID(entity_id))
    if row is None:
        raise not_found(message="映射不存在")
    return row.version


def _scope_store_allowed(
    principal: Principal, permission_service: PermissionService, store_id: UUID
) -> bool:
    scope = permission_service.store_scope(principal, "SkuMapping")
    return isinstance(scope, AllStores) or store_id in scope


def require_mapping_store_scope(
    principal: Principal, permission_service: PermissionService, store_id: UUID
) -> None:
    if not _scope_store_allowed(principal, permission_service, store_id):
        raise APIError(
            ErrorCode.DATA_SCOPE_DENIED,
            "超出店铺数据范围",
            details={"entity": "SkuMapping", "storeId": str(store_id)},
        )


def mapping_dict(row: SkuMapping) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "platformSku": row.platform_sku,
        "storeId": str(row.store_id),
        "internalSku": row.internal_sku,
        "confidence": row.confidence,
        "source": row.source,
        "state": row.state,
        "version": row.version,
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
        "provenance": row.provenance_json,
    }


def create_mapping(
    session: Session,
    principal: Principal,
    payload: MappingCreateInput,
    *,
    permission_service: PermissionService,
    action_id: str = "SkuMapping.create",
) -> dict[str, Any]:
    store_id = payload.store_id
    platform_sku = payload.platform_sku
    internal_sku = payload.internal_sku
    if session.get(Store, store_id) is None or not _scope_store_allowed(
        principal, permission_service, store_id
    ):
        raise not_found(message="店铺不存在")
    source = payload.source or ("ai" if principal.is_agent else "human")
    confidence = payload.confidence
    mapping_id = payload.id or uuid4()
    now = datetime.now(UTC)
    state = payload.state or ("suggested" if source == "ai" else "confirmed")
    provenance = {
        "actionId": action_id,
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": str(principal.user_id) if principal.user_id else None,
        "onBehalfOf": str(principal.on_behalf_of) if principal.on_behalf_of else None,
    }
    row = SkuMapping(
        id=mapping_id,
        store_id=store_id,
        platform_sku=platform_sku,
        internal_sku=internal_sku,
        confidence=confidence,
        source=source,
        state=state,
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json=provenance,
    )
    session.add(row)
    session.flush()
    after = mapping_dict(row)
    result = {
        **after,
        **action_audit(before={"storeId": str(store_id)}, after=after),
    }
    result["undoPayload"] = {
        "action": "SkuMapping.delete",
        "permission": "item:write",
        "id": str(mapping_id),
    }
    return result


def confirm_mapping(
    session: Session,
    principal: Principal,
    mapping_id: UUID,
    *,
    permission_service: PermissionService,
    expected_version: int | None,
) -> dict[str, Any]:
    row = session.get(SkuMapping, mapping_id)
    if row is None:
        raise not_found(message="映射不存在")
    require_mapping_store_scope(principal, permission_service, row.store_id)
    if expected_version is not None and expected_version != row.version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": row.version},
        )
    before = mapping_dict(row)
    row.state = "confirmed"
    row.version += 1
    row.updated_at = datetime.now(UTC)
    row.provenance_json = {
        **row.provenance_json,
        "actionId": "SkuMapping.confirm",
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": str(principal.user_id) if principal.user_id else None,
        "onBehalfOf": str(principal.on_behalf_of) if principal.on_behalf_of else None,
    }
    session.flush()
    after = mapping_dict(row)
    return {**after, **action_audit(before=before, after=after)}


register_effect("SkuMapping.confirm", apply_sku_mapping_confirm, sku_mapping_version)

__all__ = [
    "MappingConfirmInput",
    "MappingCreateInput",
    "apply_sku_mapping_confirm",
    "confirm_mapping",
    "create_mapping",
    "mapping_dict",
    "require_mapping_store_scope",
    "sku_mapping_version",
]
