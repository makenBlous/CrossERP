"""物流追踪事件 JSON API (查询与白名单归类)."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.logi.tracking import (
    TrackingClassifyInput,
    classify_tracking_event,
    list_tracking_events,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["物流与头程"])


@router.get("/logistics/tracking")
@api_endpoint(
    entity="TrackingEvent",
    action="TrackingEvent.list",
    permission="shipment:read",
    risk_tier="none",
    idempotency="none",
)
def get_logistics_tracking(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """按关联头程运单的双仓范围分页查询物流追踪事件."""
    with Session(request.app.state.database_engine) as session:
        return list_tracking_events(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/logistics/tracking/{id}/classify")
@api_endpoint(
    entity="TrackingEvent",
    action="TrackingEvent.classify",
    permission="shipment:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_logistics_tracking_by_id_classify(
    request: Request,
    id: str = Path(...),
    body: TrackingClassifyInput | None = Body(default=None),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """物流轨迹状态白名单归类 (low 风险, 异常标签幂等联动生成 OrderException)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return classify_tracking_event(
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
    "get_logistics_tracking",
    "post_logistics_tracking_by_id_classify",
    "router",
]
