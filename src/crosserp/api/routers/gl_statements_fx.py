"""总账查询、试算平衡、三大报表与汇兑重估 JSON API (对应 OpenAPI 5 个端点)."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.gl.statements_fx import (
    FxRevaluationDraftInput,
    draft_fx_revaluation,
    get_statement,
    get_trial_balance,
    list_fx_revaluations,
    list_gl_entries,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["总账与成本核算"])


@router.get("/accounting/gl")
@api_endpoint(
    entity="LedgerView",
    action="LedgerView.list",
    permission="report:read",
    risk_tier="none",
    idempotency="none",
)
def get_accounting_gl(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
    period: str | None = Query(None),
    voucher_id: str | None = Query(None, alias="voucherId"),
    account_key: str | None = Query(None, alias="accountKey"),
) -> dict[str, Any]:
    """查询已过账总账/明细账分录及逐笔余额."""
    with Session(request.app.state.database_engine) as session:
        return list_gl_entries(
            session,
            principal,
            permission_service=permission_service,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            period=period,
            voucher_id=voucher_id,
            account_key=account_key,
        )


@router.get("/accounting/trial-balance")
@api_endpoint(
    entity="LedgerView",
    action="LedgerView.list",
    permission="report:read",
    risk_tier="none",
    idempotency="none",
)
def get_accounting_trial_balance(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
    period: str | None = Query(None),
) -> dict[str, Any]:
    """查询已过账科目余额表与试算平衡结果."""
    with Session(request.app.state.database_engine) as session:
        return get_trial_balance(
            session,
            principal,
            permission_service=permission_service,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            period=period,
        )


@router.get("/accounting/statements/{kind}")
@api_endpoint(
    entity="LedgerView",
    action="LedgerView.get",
    permission="report:read",
    risk_tier="none",
    idempotency="none",
)
def get_accounting_statements_by_kind(
    request: Request,
    kind: str = Path(...),
    period: str | None = Query(None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询利润表/资产负债表/现金流量表 (income/balance/cashflow) 与利润差异桥."""
    with Session(request.app.state.database_engine) as session:
        return get_statement(
            session,
            principal,
            permission_service=permission_service,
            kind=kind,
            period=period,
        )


@router.get("/accounting/fx-revaluations")
@api_endpoint(
    entity="FxRevaluation",
    action="FxRevaluation.list",
    permission="exchange_rate_revaluation:read",
    risk_tier="none",
    idempotency="none",
)
def get_accounting_fx_revaluations(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
    period: str | None = Query(None),
    currency: str | None = Query(None),
    status: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询期末汇兑损益重估单."""
    with Session(request.app.state.database_engine) as session:
        return list_fx_revaluations(
            session,
            principal,
            permission_service=permission_service,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            period=period,
            currency=currency,
            status=status,
        )


@router.post("/accounting/fx-revaluations/{id}/draft", status_code=200)
@api_endpoint(
    entity="FxRevaluation",
    action="FxRevaluation.draft",
    permission="exchange_rate_revaluation:create",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_accounting_fx_revaluations_by_id_draft(
    request: Request,
    id: str = Path(...),
    body: FxRevaluationDraftInput = Body(default_factory=FxRevaluationDraftInput),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """生成未实现汇兑损益凭证草稿 (high 风险, 默认 no_reversal)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return draft_fx_revaluation(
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
    "get_accounting_fx_revaluations",
    "get_accounting_gl",
    "get_accounting_statements_by_kind",
    "get_accounting_trial_balance",
    "post_accounting_fx_revaluations_by_id_draft",
    "router",
]
