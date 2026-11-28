"""P3-01-loans-trips-budgets 员工借款、差旅申请与预算管理 JSON API."""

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
from crosserp.exp.loans_trips_budgets import (
    BudgetAdjustmentInput,
    BudgetUpdateInput,
    LoanCreateInput,
    LoanOffsetInput,
    LoanPayInput,
    LoanRepayInput,
    TripCreateInput,
    TripMatchInput,
    TripMatchSuggestionInput,
    TripSubmitInput,
    create_loan,
    create_trip,
    get_budget,
    get_loan,
    list_budgets,
    list_loans,
    list_trips,
    match_suggestion_trip,
    match_trip,
    offset_loan,
    pay_loan,
    repay_loan,
    submit_budget_adjustment,
    submit_trip,
    update_budget,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["费用报销与预算"])


class ExpPageParams(PageParams):
    """费用与预算 OpenAPI 默认 pageSize=20."""

    page_size: int = Field(default=20, alias="pageSize", ge=1, le=200)


# ------------------------------------------------------------------------------
# 1-6: 员工借款 (EmployeeAdvance)
# ------------------------------------------------------------------------------


@router.get("/expense/loans")
@api_endpoint(
    entity="EmployeeAdvance",
    action="EmployeeAdvance.list",
    permission="employee_advance:read",
    risk_tier="none",
    idempotency="none",
)
def get_expense_loans(
    request: Request,
    params: ExpPageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询员工借款单列表."""
    with Session(request.app.state.database_engine) as session:
        return list_loans(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/expense/loans", status_code=201)
@api_endpoint(
    entity="EmployeeAdvance",
    action="EmployeeAdvance.create",
    permission="employee_advance:create",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_expense_loans(
    request: Request,
    body: LoanCreateInput = Body(default_factory=LoanCreateInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建员工借款单 (high 风险, 审批通过后生效)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_loan(
            session,
            principal=principal,
            permission_service=permission_service,
            payload=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/expense/loans/{id}")
@api_endpoint(
    entity="EmployeeAdvance",
    action="EmployeeAdvance.get",
    permission="employee_advance:read",
    risk_tier="none",
    idempotency="none",
)
def get_expense_loan_by_id(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询借款单详情."""
    with Session(request.app.state.database_engine) as session:
        return get_loan(
            session,
            principal=principal,
            permission_service=permission_service,
            loan_id_raw=id,
        )


@router.post("/expense/loans/{id}/repay")
@api_endpoint(
    entity="EmployeeAdvance",
    action="EmployeeAdvance.repay",
    permission="employee_advance:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_expense_loan_repay(
    request: Request,
    id: str = Path(...),
    body: LoanRepayInput = Body(default_factory=LoanRepayInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """登记员工借款还款 (critical 危动作, AI 禁用)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return repay_loan(
            session,
            principal=principal,
            permission_service=permission_service,
            loan_id_raw=id,
            payload=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/expense/loans/{id}/offset")
@api_endpoint(
    entity="EmployeeAdvance",
    action="EmployeeAdvance.offset",
    permission="employee_advance:write",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_expense_loan_offset(
    request: Request,
    id: str = Path(...),
    body: LoanOffsetInput = Body(default_factory=LoanOffsetInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """借款冲抵报销单 (high 风险, 审批通过后生效)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return offset_loan(
            session,
            principal=principal,
            permission_service=permission_service,
            loan_id_raw=id,
            payload=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/expense/loans/{id}/pay")
@api_endpoint(
    entity="EmployeeAdvance",
    action="EmployeeAdvance.pay",
    permission="employee_advance:submit",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_expense_loan_pay(
    request: Request,
    id: str = Path(...),
    body: LoanPayInput = Body(default_factory=LoanPayInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """借款付款并生成付款凭证草稿 (high 风险, 审批通过后生效)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return pay_loan(
            session,
            principal=principal,
            permission_service=permission_service,
            loan_id_raw=id,
            payload=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


# ------------------------------------------------------------------------------
# 7-11: 差旅申请 (TravelRequest)
# ------------------------------------------------------------------------------


@router.get("/expense/trips")
@api_endpoint(
    entity="TravelRequest",
    action="TravelRequest.list",
    permission="travel_request:read",
    risk_tier="none",
    idempotency="none",
)
def get_expense_trips(
    request: Request,
    params: ExpPageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询差旅申请列表."""
    with Session(request.app.state.database_engine) as session:
        return list_trips(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/expense/trips", status_code=201)
@api_endpoint(
    entity="TravelRequest",
    action="TravelRequest.create",
    permission="travel_request:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_expense_trips(
    request: Request,
    body: TripCreateInput = Body(default_factory=TripCreateInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建差旅申请 (medium 风险, 自动生效并支持 24h 撤销)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_trip(
            session,
            principal=principal,
            permission_service=permission_service,
            payload=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/expense/trips/{id}/submit")
@api_endpoint(
    entity="TravelRequest",
    action="TravelRequest.submit",
    permission="travel_request:submit",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_expense_trip_submit(
    request: Request,
    id: str = Path(...),
    body: TripSubmitInput = Body(default_factory=TripSubmitInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """差旅申请提交审批 (high 风险, 审批通过后置为 approved)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return submit_trip(
            session,
            principal=principal,
            permission_service=permission_service,
            trip_id_raw=id,
            payload=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/expense/trips/{id}/match-suggestion")
@api_endpoint(
    entity="TravelRequest",
    action="TravelRequest.match_suggestion",
    permission="travel_request:read",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_expense_trip_match_suggestion(
    request: Request,
    id: str = Path(...),
    body: TripMatchSuggestionInput = Body(default_factory=TripMatchSuggestionInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """AI 建议匹配报销单 (low 风险, 只读不写业务单据)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return match_suggestion_trip(
            session,
            principal=principal,
            permission_service=permission_service,
            trip_id_raw=id,
            payload=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/expense/trips/{id}/match")
@api_endpoint(
    entity="TravelRequest",
    action="TravelRequest.match",
    permission="travel_request:write",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_expense_trip_match(
    request: Request,
    id: str = Path(...),
    body: TripMatchInput = Body(default_factory=TripMatchInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """确认差旅申请与报销单匹配 (high 风险, 审批通过后生效)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return match_trip(
            session,
            principal=principal,
            permission_service=permission_service,
            trip_id_raw=id,
            payload=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


# ------------------------------------------------------------------------------
# 12-15: 预算管理 (Budget)
# ------------------------------------------------------------------------------


@router.get("/budget/budgets")
@api_endpoint(
    entity="Budget",
    action="Budget.list",
    permission="budget:read",
    risk_tier="none",
    idempotency="none",
)
def get_budget_budgets(
    request: Request,
    params: ExpPageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询部门期间预算列表."""
    with Session(request.app.state.database_engine) as session:
        return list_budgets(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.get("/budget/budgets/{id}")
@api_endpoint(
    entity="Budget",
    action="Budget.get",
    permission="budget:read",
    risk_tier="none",
    idempotency="none",
)
def get_budget_by_id(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询预算详情及执行占用情况."""
    with Session(request.app.state.database_engine) as session:
        return get_budget(
            session,
            principal=principal,
            permission_service=permission_service,
            budget_id_raw=id,
        )


@router.patch("/budget/budgets/{id}")
@api_endpoint(
    entity="Budget",
    action="Budget.update",
    permission="budget:write",
    risk_tier="critical",
    idempotency="http",
)
def patch_budget_by_id(
    request: Request,
    id: str = Path(...),
    body: BudgetUpdateInput = Body(default_factory=BudgetUpdateInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """编制或修改预算 (critical 危动作, AI 禁用, HTTP 幂等)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return update_budget(
            session,
            principal=principal,
            permission_service=permission_service,
            budget_id_raw=id,
            payload=body,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/budget/budgets/{id}/adjustments")
@api_endpoint(
    entity="Budget",
    action="Budget.adjustments",
    permission="budget:submit",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_budget_adjustments(
    request: Request,
    id: str = Path(...),
    body: BudgetAdjustmentInput = Body(default_factory=BudgetAdjustmentInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """提交预算调整申请 (high 风险, 审批通过前不改写 Budget.amount)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return submit_budget_adjustment(
            session,
            principal=principal,
            permission_service=permission_service,
            budget_id_raw=id,
            payload=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


__all__ = ["router"]
