"""承运商与运价卡 JSON API."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.logi.carriers import (
    CarrierCreateInput,
    CarrierStatusInput,
    CarrierUpdateInput,
    RateCardCreateInput,
    RateCardUpdateInput,
    batch_status_carriers,
    create_carrier,
    create_rate_card,
    list_carriers,
    list_rate_cards,
    update_carrier,
    update_rate_card,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["物流与头程"])


@router.get("/logistics/carriers")
@api_endpoint(
    entity="Carrier",
    action="Carrier.list",
    permission="shipment:read",
    risk_tier="none",
    idempotency="none",
)
def get_logistics_carriers(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询承运商列表。"""
    with Session(request.app.state.database_engine) as session:
        return list_carriers(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/logistics/carriers", status_code=201)
@api_endpoint(
    entity="Carrier",
    action="Carrier.create",
    permission="shipment:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_logistics_carriers(
    request: Request,
    body: CarrierCreateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建承运商。"""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_carrier(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/logistics/carriers/status")
@api_endpoint(
    entity="Carrier",
    action="Carrier.status",
    permission="shipment:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_logistics_carriers_status(
    request: Request,
    body: CarrierStatusInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """在同一事务内批量启用或停用承运商。"""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return batch_status_carriers(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.patch("/logistics/carriers/{id}")
@api_endpoint(
    entity="Carrier",
    action="Carrier.update",
    permission="shipment:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def patch_logistics_carriers_by_id(
    request: Request,
    id: str = Path(...),
    body: CarrierUpdateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """按乐观锁版本修改承运商名称。"""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return update_carrier(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/logistics/rate-cards")
@api_endpoint(
    entity="RateCard",
    action="RateCard.list",
    permission="shipment:read",
    risk_tier="none",
    idempotency="none",
)
def get_logistics_rate_cards(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询运价卡列表。"""
    with Session(request.app.state.database_engine) as session:
        return list_rate_cards(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/logistics/rate-cards", status_code=201)
@api_endpoint(
    entity="RateCard",
    action="RateCard.create",
    permission="shipment:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_logistics_rate_cards(
    request: Request,
    body: RateCardCreateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建运价卡。"""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_rate_card(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.patch("/logistics/rate-cards/{id}")
@api_endpoint(
    entity="RateCard",
    action="RateCard.update",
    permission="shipment:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def patch_logistics_rate_cards_by_id(
    request: Request,
    id: str = Path(...),
    body: RateCardUpdateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """按乐观锁版本修改运价卡。"""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return update_rate_card(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


__all__ = ["router"]
