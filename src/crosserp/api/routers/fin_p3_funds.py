"""P3-01-funds 结算清分, 异常打标, AR/AP 账龄, 核销与资金流水 JSON API."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from pydantic import Field
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.api.schemas import PageParams
from crosserp.fin.clearing_ar_ap import (
    ClearingSubmitInput,
    IssueTagInput,
    SettlementSplitDraftInput,
    draft_settlement_split_voucher,
    list_ap,
    list_ar,
    list_cash_transactions,
    list_clearing_candidates,
    read_ap_aging,
    read_ar_aging,
    read_settlement_split,
    submit_clearing,
    tag_recon_issue,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["平台结算对账与资金"])


class FundsPageParams(PageParams):
    """P3-01-funds OpenAPI 默认 pageSize=20."""

    page_size: int = Field(default=20, alias="pageSize", ge=1, le=200)


@router.get("/finance/settlements/{id}/split")
@api_endpoint(
    entity="Settlement",
    action="Settlement.read_split",
    permission="payment_reconciliation:read",
    risk_tier="none",
    idempotency="none",
)
def get_finance_settlement_split(
    request: Request,
    id: str = Path(...),
    params: FundsPageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询结算单清分桶与统一汇率详情."""
    with Session(request.app.state.database_engine) as session:
        return read_settlement_split(
            session,
            principal=principal,
            permission_service=permission_service,
            settlement_id_raw=id,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/finance/settlements/{id}/split/draft-voucher")
@api_endpoint(
    entity="Settlement",
    action="Settlement.split_draft_voucher",
    permission="journal_entry:create",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_finance_settlement_split_draft_voucher(
    request: Request,
    id: str = Path(...),
    body: SettlementSplitDraftInput = Body(default_factory=SettlementSplitDraftInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """按结算清分结果生成凭证草稿."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return draft_settlement_split_voucher(
            session,
            principal=principal,
            permission_service=permission_service,
            settlement_id_raw=id,
            payload=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/finance/issues/{id}/tag")
@api_endpoint(
    entity="ReconIssue",
    action="ReconIssue.tag",
    permission="integration:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_finance_issue_tag(
    request: Request,
    id: str = Path(...),
    body: IssueTagInput = Body(default_factory=IssueTagInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """对账异常白名单打标签(low 风险)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return tag_recon_issue(
            session,
            principal=principal,
            permission_service=permission_service,
            issue_id_raw=id,
            payload=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/finance/ar")
@api_endpoint(
    entity="ReceivableView",
    action="ReceivableView.list",
    permission="report:read",
    risk_tier="none",
    idempotency="none",
)
def get_finance_ar(
    request: Request,
    params: FundsPageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询未完全核销平台应收列表."""
    with Session(request.app.state.database_engine) as session:
        return list_ar(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.get("/finance/ar/aging")
@api_endpoint(
    entity="ReceivableView",
    action="ReceivableView.read_aging",
    permission="report:read",
    risk_tier="none",
    idempotency="none",
)
def get_finance_ar_aging(
    request: Request,
    params: FundsPageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询平台应收账龄分桶汇总."""
    with Session(request.app.state.database_engine) as session:
        return read_ar_aging(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.get("/finance/ap")
@api_endpoint(
    entity="PayableView",
    action="PayableView.list",
    permission="accounts_payable:read",
    risk_tier="none",
    idempotency="none",
)
def get_finance_ap(
    request: Request,
    params: FundsPageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询已确认应付账款列表."""
    with Session(request.app.state.database_engine) as session:
        return list_ap(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.get("/finance/ap/aging")
@api_endpoint(
    entity="PayableView",
    action="PayableView.read_aging",
    permission="accounts_payable:read",
    risk_tier="none",
    idempotency="none",
)
def get_finance_ap_aging(
    request: Request,
    params: FundsPageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询应付账龄分桶汇总."""
    with Session(request.app.state.database_engine) as session:
        return read_ap_aging(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.get("/finance/clearing")
@api_endpoint(
    entity="Clearing",
    action="Clearing.list",
    permission="payment_entry:read",
    risk_tier="none",
    idempotency="none",
)
def get_finance_clearing(
    request: Request,
    params: FundsPageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询收付款核销候选与已有核销单."""
    with Session(request.app.state.database_engine) as session:
        return list_clearing_candidates(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/finance/clearing/submit")
@api_endpoint(
    entity="Clearing",
    action="Clearing.submit",
    permission="approval:create",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_finance_clearing_submit(
    request: Request,
    body: ClearingSubmitInput = Body(default_factory=ClearingSubmitInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """提交收付款核销审批并经 write_service 过账."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return submit_clearing(
            session,
            principal=principal,
            permission_service=permission_service,
            payload=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/finance/cash")
@api_endpoint(
    entity="CashTransaction",
    action="CashTransaction.list",
    permission="payment_entry:read",
    risk_tier="none",
    idempotency="none",
)
def get_finance_cash(
    request: Request,
    params: FundsPageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询资金流水."""
    with Session(request.app.state.database_engine) as session:
        return list_cash_transactions(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


__all__ = ["router"]
