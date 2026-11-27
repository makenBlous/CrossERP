"""平台 SKU 映射 JSON 接口。"""

# FastAPI 依赖声明需要在参数默认值调用 Depends。
# ruff: noqa: B008

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, cast

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.metadata import api_endpoint
from crosserp.catalog.mapping import (
    MappingConfirmInput,
    MappingCreateInput,
    confirm_mapping,
    create_mapping,
    mapping_dict,
    require_mapping_store_scope,
)
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.db.schema import SkuMapping
from crosserp.iam.scope import apply_store_scope
from crosserp.platform.dispatcher import RiskTier
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["商品与主数据"])


def get_permission_service(request: Request) -> PermissionService:
    return cast(PermissionService, request.app.state.permission_service)


def get_session(request: Request) -> Iterator[Session]:
    with Session(request.app.state.database_engine) as session, session.begin():
        yield session


@router.get("/catalog/mappings")
@api_endpoint(
    entity="SkuMapping",
    action="SkuMapping.list",
    permission="listing:read",
    risk_tier="none",
    idempotency="none",
)
def list_mappings(
    session: Session = Depends(get_session),
    service: PermissionService = Depends(get_permission_service),
    principal: Principal = Depends(get_principal),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, alias="pageSize", ge=1, le=200),
    q: str | None = None,
    sort: str | None = None,
) -> dict[str, Any]:
    service.require(principal, "listing:read")
    statement = apply_store_scope(
        select(SkuMapping),
        SkuMapping.store_id,
        service.store_scope(principal, "SkuMapping"),
    )
    if q:
        term = f"%{q}%"
        statement = statement.where(
            or_(SkuMapping.platform_sku.like(term), SkuMapping.internal_sku.like(term))
        )
    count = session.scalar(select(func.count()).select_from(statement.subquery())) or 0
    field_name = (sort or "platformSku").lstrip("-")
    field = {
        "platformSku": SkuMapping.platform_sku,
        "internalSku": SkuMapping.internal_sku,
        "createdAt": SkuMapping.created_at,
        "updatedAt": SkuMapping.updated_at,
    }.get(field_name)
    if field is None:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持")
    ordering = field.desc() if sort and sort.startswith("-") else field.asc()
    rows = list(
        session.scalars(
            statement.order_by(ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    return {
        "items": [mapping_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": int(count),
    }


@router.post("/catalog/mappings", status_code=201)
@api_endpoint(
    entity="SkuMapping",
    action="SkuMapping.create",
    permission="item:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_mapping(
    request: Request,
    response: Response,
    body: MappingCreateInput,
    session: Session = Depends(get_session),
    service: PermissionService = Depends(get_permission_service),
    principal: Principal = Depends(get_principal),
) -> dict[str, Any]:
    dispatcher = make_action_dispatcher(session, service, undo_restore=CATALOG_UNDO_RESTORE)
    payload = body.model_dump(mode="json", by_alias=True, exclude_none=True, exclude={"id"})
    result = cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="item:write",
            risk_tier=RiskTier.MEDIUM,
            action="SkuMapping.create",
            entity="SkuMapping",
            entity_id=body.id,
            payload=payload,
            idempotency_key=request.headers.get("Idempotency-Key"),
            request_id=request.state.request_id,
            business_action=lambda: create_mapping(
                session,
                principal,
                body,
                permission_service=service,
            ),
        ),
    )
    response.status_code = 201
    return result


@router.post("/catalog/mappings/confirm")
@api_endpoint(
    entity="SkuMapping",
    action="SkuMapping.confirm",
    permission="item:write",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_mapping_confirm(
    request: Request,
    body: MappingConfirmInput,
    session: Session = Depends(get_session),
    service: PermissionService = Depends(get_permission_service),
    principal: Principal = Depends(get_principal),
) -> dict[str, Any]:
    service.require(principal, "item:write")
    row = session.get(SkuMapping, body.id)
    if row is None:
        raise not_found(message="映射不存在")
    require_mapping_store_scope(principal, service, row.store_id)
    dispatcher = make_action_dispatcher(session, service, undo_restore=CATALOG_UNDO_RESTORE)
    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="item:write",
            risk_tier=RiskTier.HIGH,
            action="SkuMapping.confirm",
            entity="SkuMapping",
            entity_id=body.id,
            expected_version=body.expected_version,
            payload=body.model_dump(mode="json", by_alias=True, exclude_none=True),
            idempotency_key=request.headers.get("Idempotency-Key"),
            request_id=request.state.request_id,
            business_action=lambda: confirm_mapping(
                session,
                principal,
                body.id,
                permission_service=service,
                expected_version=body.expected_version,
            ),
        ),
    )


__all__ = ["router"]
