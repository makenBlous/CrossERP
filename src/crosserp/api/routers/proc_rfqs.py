"""询价单 (RFQ)、报价、定标与登记发送 JSON API (对应 OpenAPI 6 个端点)."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal
from crosserp.proc.rfqs import (
    RfqAwardInput,
    RfqCreateInput,
    RfqQuoteInput,
    RfqSendInput,
    award_rfq,
    create_rfq,
    get_rfq,
    list_rfqs,
    record_rfq_quote,
    send_rfq,
)

router = APIRouter(tags=["采购与供应商"])


@router.get("/procurement/rfqs")
@api_endpoint(
    entity="Rfq",
    action="Rfq.list",
    permission="request_for_quotation:read",
    risk_tier="none",
    idempotency="none",
)
def get_procurement_rfqs(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询询价单列表."""
    with Session(request.app.state.database_engine) as session:
        return list_rfqs(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/procurement/rfqs", status_code=201)
@api_endpoint(
    entity="Rfq",
    action="Rfq.create",
    permission="request_for_quotation:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_procurement_rfqs(
    request: Request,
    body: RfqCreateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建询价单草稿 (中风险, 支持 24h 撤销删除草稿)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_rfq(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/procurement/rfqs/{id}")
@api_endpoint(
    entity="Rfq",
    action="Rfq.get",
    permission="request_for_quotation:read",
    risk_tier="none",
    idempotency="none",
)
def get_procurement_rfqs_by_id(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询单个询价单详情."""
    with Session(request.app.state.database_engine) as session:
        return get_rfq(
            session,
            principal,
            id,
            permission_service=permission_service,
        )


@router.post("/procurement/rfqs/{id}/quotes", status_code=201)
@api_endpoint(
    entity="Rfq",
    action="Rfq.quotes",
    permission="request_for_quotation:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_procurement_rfqs_by_id_quotes(
    request: Request,
    id: str = Path(...),
    body: RfqQuoteInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """录入供应商报价 (201, 中风险, 支持 24h 撤销还原)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return record_rfq_quote(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/procurement/rfqs/{id}/award")
@api_endpoint(
    entity="Rfq",
    action="Rfq.award",
    permission="request_for_quotation:submit",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_procurement_rfqs_by_id_award(
    request: Request,
    id: str = Path(...),
    body: RfqAwardInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """定标并生成采购单草稿 (中风险, 支持 24h 撤销清理衍生草稿)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return award_rfq(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/procurement/rfqs/{id}/send")
@api_endpoint(
    entity="Rfq",
    action="Rfq.send",
    permission="request_for_quotation:submit",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_procurement_rfqs_by_id_send(
    request: Request,
    id: str = Path(...),
    body: RfqSendInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """登记发送询价 (高风险, 审批生效后更新 delivery=not_sent 并写站内通知)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return send_rfq(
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
    "get_procurement_rfqs",
    "get_procurement_rfqs_by_id",
    "post_procurement_rfqs",
    "post_procurement_rfqs_by_id_award",
    "post_procurement_rfqs_by_id_quotes",
    "post_procurement_rfqs_by_id_send",
    "router",
]
