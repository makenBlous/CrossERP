"""总账与成本核算 JSON API (P3-01-cost 8 个接口)."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.gl.cost_accounting import (
    CogsRunCreateInput,
    LandedCostActionInput,
    LandedCostVoucherCreateInput,
    create_cogs_run,
    create_landed_cost_voucher,
    get_landed_cost_voucher,
    list_cogs_runs,
    list_grni_balances,
    list_inventory_reconciliation,
    list_landed_cost_vouchers,
    submit_landed_cost_voucher,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["总账与成本核算"])


@router.get("/accounting/landed-cost-vouchers")
@api_endpoint(
    entity="LandedCostVoucher",
    action="LandedCostVoucher.list",
    permission="landed_cost_voucher:read",
    risk_tier="none",
    idempotency="none",
)
def get_accounting_landed_cost_vouchers(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询到岸成本分摊单列表."""
    with Session(request.app.state.database_engine) as session:
        return list_landed_cost_vouchers(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/accounting/landed-cost-vouchers", status_code=201)
@api_endpoint(
    entity="LandedCostVoucher",
    action="LandedCostVoucher.create",
    permission="landed_cost_voucher:create",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_accounting_landed_cost_vouchers(
    request: Request,
    body: LandedCostVoucherCreateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """由头程费用新建到岸成本分摊单草稿."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_landed_cost_voucher(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/accounting/landed-cost-vouchers/{id}")
@api_endpoint(
    entity="LandedCostVoucher",
    action="LandedCostVoucher.get",
    permission="landed_cost_voucher:read",
    risk_tier="none",
    idempotency="none",
)
def get_accounting_landed_cost_vouchers_by_id(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询单条到岸成本分摊单详情."""
    with Session(request.app.state.database_engine) as session:
        return get_landed_cost_voucher(
            session,
            principal,
            id,
            permission_service=permission_service,
        )


@router.post("/accounting/landed-cost-vouchers/{id}/submit")
@api_endpoint(
    entity="LandedCostVoucher",
    action="LandedCostVoucher.submit",
    permission="landed_cost_voucher:submit",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_accounting_landed_cost_vouchers_by_id_submit(
    request: Request,
    id: str = Path(...),
    body: LandedCostActionInput = Body(default_factory=LandedCostActionInput),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """到岸成本分摊单提交审批并在批准后过账."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return submit_landed_cost_voucher(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/accounting/cogs-runs")
@api_endpoint(
    entity="CogsRun",
    action="CogsRun.list",
    permission="stock_ledger:read",
    risk_tier="none",
    idempotency="none",
)
def get_accounting_cogs_runs(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询成本结转运行列表."""
    with Session(request.app.state.database_engine) as session:
        return list_cogs_runs(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/accounting/cogs-runs")
@api_endpoint(
    entity="CogsRun",
    action="CogsRun.create",
    permission="journal_entry:create",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_accounting_cogs_runs(
    request: Request,
    body: CogsRunCreateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """运行成本结转并生成结转凭证草稿."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_cogs_run(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/accounting/grni")
@api_endpoint(
    entity="LedgerView",
    action="LedgerView.list",
    permission="purchase_receipt:read",
    risk_tier="none",
    idempotency="none",
)
def get_accounting_grni(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """查询暂估应付余额与票到冲销进度."""
    with Session(request.app.state.database_engine) as session:
        return list_grni_balances(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.get("/accounting/inventory-reconciliation")
@api_endpoint(
    entity="LedgerView",
    action="LedgerView.list",
    permission="stock_ledger:report",
    risk_tier="none",
    idempotency="none",
)
def get_accounting_inventory_reconciliation(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """核对库存台账余额与已过账库存科目余额."""
    with Session(request.app.state.database_engine) as session:
        return list_inventory_reconciliation(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


__all__ = [
    "get_accounting_cogs_runs",
    "get_accounting_grni",
    "get_accounting_inventory_reconciliation",
    "get_accounting_landed_cost_vouchers",
    "get_accounting_landed_cost_vouchers_by_id",
    "post_accounting_cogs_runs",
    "post_accounting_landed_cost_vouchers",
    "post_accounting_landed_cost_vouchers_by_id_submit",
    "router",
]
