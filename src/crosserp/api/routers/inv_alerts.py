"""库存预警 JSON API (对应 OpenAPI 2 个预警端点)."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.inv.alerts import (
    InventoryAlertAckRequest,
    ack_inventory_alert,
    list_inventory_alerts,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["库存与补货"])


@router.get("/inventory/alerts")
@api_endpoint(
    entity="InventoryAlert",
    action="InventoryAlert.list",
    permission="stock_ledger:read",
    risk_tier="none",
    idempotency="none",
)
def get_inventory_alerts(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
    kind: str | None = Query(None),
    status: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询当前用户仓库范围内的库存预警."""
    with Session(request.app.state.database_engine) as session, session.begin():
        return list_inventory_alerts(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            kind=kind,
            status=status,
            permission_service=permission_service,
        )


@router.post("/inventory/alerts/{id}/ack")
@api_endpoint(
    entity="InventoryAlert",
    action="InventoryAlert.ack",
    permission="stock_ledger:read",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_inventory_alerts_by_id_ack(
    request: Request,
    id: str = Path(...),
    body: InventoryAlertAckRequest = Body(default_factory=InventoryAlertAckRequest),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """确认/已读单条库存预警 (low 风险, AI 可直接执行)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return ack_inventory_alert(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


__all__ = [
    "get_inventory_alerts",
    "post_inventory_alerts_by_id_ack",
    "router",
]
