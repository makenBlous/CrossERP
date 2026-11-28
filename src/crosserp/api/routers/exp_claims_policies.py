"""费用报销单与费用标准 JSON API (9 个接口)."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any, cast

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from pydantic import Field
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.api.schemas import PageParams
from crosserp.exp.claims_policies import (
    ExpenseClaimActionBody,
    ExpenseClaimCreateBody,
    ExpenseClaimUpdateBody,
    ExpensePolicyCreateBody,
    ExpensePolicyUpdateBody,
    create_expense_claim,
    create_expense_policy,
    get_expense_claim,
    list_expense_claims,
    list_expense_policies,
    pay_expense_claim,
    submit_expense_claim,
    update_expense_claim,
    update_expense_policy,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["费用报销与预算"])


class ExpClaimsPageParams(PageParams):
    """分页参数 (默认 pageSize=20)."""

    page_size: int = Field(default=20, alias="pageSize", ge=1, le=200)


def _engine(request: Request) -> Engine:
    return cast(Engine, request.app.state.database_engine)


@router.get("/expense/claims")
@api_endpoint(
    entity="ExpenseClaim",
    action="ExpenseClaim.list",
    permission="expense_claim:read",
    risk_tier="none",
    idempotency="none",
)
def get_expense_claims(
    request: Request,
    params: ExpClaimsPageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询报销单列表 (本人/部门/全部按数据范围)."""
    with Session(_engine(request)) as session:
        return list_expense_claims(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/expense/claims", status_code=201)
@api_endpoint(
    entity="ExpenseClaim",
    action="ExpenseClaim.create",
    permission="expense_claim:create",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_expense_claims(
    request: Request,
    body: ExpenseClaimCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建报销单草稿."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return create_expense_claim(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/expense/claims/{id}")
@api_endpoint(
    entity="ExpenseClaim",
    action="ExpenseClaim.get",
    permission="expense_claim:read",
    risk_tier="none",
    idempotency="none",
)
def get_expense_claims_by_id(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询报销单详情."""
    with Session(_engine(request)) as session:
        return get_expense_claim(
            session,
            principal=principal,
            permission_service=permission_service,
            claim_id_raw=id,
        )


@router.patch("/expense/claims/{id}")
@api_endpoint(
    entity="ExpenseClaim",
    action="ExpenseClaim.update",
    permission="expense_claim:write",
    risk_tier="high",
    idempotency="http",
)
def patch_expense_claims_by_id(
    request: Request,
    id: str = Path(...),
    body: ExpenseClaimUpdateBody = Body(default_factory=ExpenseClaimUpdateBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """修改草稿或被驳回的报销单."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return update_expense_claim(
            session,
            principal=principal,
            permission_service=permission_service,
            claim_id_raw=id,
            body=body,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/expense/claims/{id}/submit")
@api_endpoint(
    entity="ExpenseClaim",
    action="ExpenseClaim.submit",
    permission="expense_claim:submit",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_expense_claims_by_id_submit(
    request: Request,
    id: str = Path(...),
    body: ExpenseClaimActionBody = Body(default_factory=ExpenseClaimActionBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """报销单提交审批 (默认单级不设金额门槛, 保留职责分离)."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return submit_expense_claim(
            session,
            principal=principal,
            permission_service=permission_service,
            claim_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/expense/claims/{id}/pay")
@api_endpoint(
    entity="ExpenseClaim",
    action="ExpenseClaim.pay",
    permission="payment_entry:submit",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_expense_claims_by_id_pay(
    request: Request,
    id: str = Path(...),
    body: ExpenseClaimActionBody = Body(default_factory=ExpenseClaimActionBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """出纳确认打款 (仅审批通过后, 生成平衡凭证草稿; AI 禁用)."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return pay_expense_claim(
            session,
            principal=principal,
            permission_service=permission_service,
            claim_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/expense/policies")
@api_endpoint(
    entity="ExpensePolicy",
    action="ExpensePolicy.list",
    permission="expense_claim_type:read",
    risk_tier="none",
    idempotency="none",
)
def get_expense_policies(
    request: Request,
    params: ExpClaimsPageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询费用标准列表."""
    with Session(_engine(request)) as session:
        return list_expense_policies(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/expense/policies", status_code=201)
@api_endpoint(
    entity="ExpensePolicy",
    action="ExpensePolicy.create",
    permission="expense_claim_type:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_expense_policies(
    request: Request,
    body: ExpensePolicyCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建费用标准 (critical 风险, 仅真人)."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return create_expense_policy(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.patch("/expense/policies/{id}")
@api_endpoint(
    entity="ExpensePolicy",
    action="ExpensePolicy.update",
    permission="expense_claim_type:write",
    risk_tier="critical",
    idempotency="http",
)
def patch_expense_policies_by_id(
    request: Request,
    id: str = Path(...),
    body: ExpensePolicyUpdateBody = Body(default_factory=ExpensePolicyUpdateBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """修改费用标准 (critical 风险, 仅真人, http 幂等)."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return update_expense_policy(
            session,
            principal=principal,
            permission_service=permission_service,
            policy_id_raw=id,
            body=body,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


__all__ = ["router"]
