"""头程运单 JSON API."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.logi.shipments import (
    ShipmentArriveInput,
    ShipmentChargesInput,
    ShipmentCreateInput,
    ShipmentDepartInput,
    arrive_shipment,
    create_shipment,
    depart_shipment,
    get_shipment,
    list_shipments,
    record_shipment_charges,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["物流与头程"])


@router.get("/logistics/shipments")
@api_endpoint(
    entity="Shipment",
    action="Shipment.list",
    permission="shipment:read",
    risk_tier="none",
    idempotency="none",
)
def get_logistics_shipments(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询头程运单列表。"""
    with Session(request.app.state.database_engine) as session:
        return list_shipments(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/logistics/shipments", status_code=201)
@api_endpoint(
    entity="Shipment",
    action="Shipment.create",
    permission="shipment:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_logistics_shipments(
    request: Request,
    body: ShipmentCreateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建头程运单。"""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_shipment(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/logistics/shipments/{id}")
@api_endpoint(
    entity="Shipment",
    action="Shipment.get",
    permission="shipment:read",
    risk_tier="none",
    idempotency="none",
)
def get_logistics_shipments_by_id(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询头程运单详情。"""
    with Session(request.app.state.database_engine) as session:
        return get_shipment(
            session,
            principal,
            id,
            permission_service=permission_service,
        )


@router.post("/logistics/shipments/{id}/charges")
@api_endpoint(
    entity="Shipment",
    action="Shipment.charges",
    permission="shipment:write",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_logistics_shipments_by_id_charges(
    request: Request,
    id: str = Path(...),
    body: ShipmentChargesInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """录入头程费用。"""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return record_shipment_charges(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/logistics/shipments/{id}/depart")
@api_endpoint(
    entity="Shipment",
    action="Shipment.depart",
    permission="shipment:write",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_logistics_shipments_by_id_depart(
    request: Request,
    id: str = Path(...),
    body: ShipmentDepartInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """头程发运转在途。"""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return depart_shipment(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/logistics/shipments/{id}/arrive")
@api_endpoint(
    entity="Shipment",
    action="Shipment.arrive",
    permission="shipment:write",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_logistics_shipments_by_id_arrive(
    request: Request,
    id: str = Path(...),
    body: ShipmentArriveInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """头程到仓入库。"""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return arrive_shipment(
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
