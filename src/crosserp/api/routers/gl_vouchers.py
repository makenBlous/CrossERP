"""总账凭证生命周期、规则、导出与红字冲销 JSON API."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any, cast

from fastapi import APIRouter, Body, Depends, Header, Query, Request
from pydantic import Field
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.api.schemas import PageParams
from crosserp.gl.vouchers import (
    VoucherExportBody,
    VoucherFromOrderBody,
    VoucherFromProfitBody,
    VoucherReverseBody,
    VoucherSubmitBody,
    VoucherUpdateBody,
    create_voucher_from_order,
    create_voucher_from_profit,
    export_voucher,
    get_voucher,
    list_reversal_candidates,
    list_voucher_rules,
    list_vouchers,
    reverse_voucher,
    submit_voucher,
    update_voucher_draft,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["总账与成本核算"])


class VoucherPageParams(PageParams):
    """OpenAPI PageSize 的默认值是 20."""

    page_size: int = Field(default=20, alias="pageSize", ge=1, le=200)


def _engine(request: Request) -> Engine:
    return cast(Engine, request.app.state.database_engine)


def _require_idempotency_key(idempotency_key: str | None) -> str:
    if idempotency_key is None or idempotency_key.strip() == "":
        raise APIError(ErrorCode.VALIDATION_FAILED, "缺少 Idempotency-Key", status_code=422)
    return idempotency_key


@router.get("/finance/vouchers")
@api_endpoint(
    entity="Voucher",
    action="Voucher.list",
    permission="journal_entry:read",
    risk_tier="none",
    idempotency="none",
)
def get_finance_vouchers(
    request: Request,
    params: VoucherPageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    with Session(_engine(request)) as session:
        return list_vouchers(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.get("/finance/vouchers/{id}")
@api_endpoint(
    entity="Voucher",
    action="Voucher.get",
    permission="journal_entry:read",
    risk_tier="none",
    idempotency="none",
)
def get_finance_voucher_by_id(
    request: Request,
    id: str,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    with Session(_engine(request)) as session:
        return get_voucher(
            session,
            principal=principal,
            permission_service=permission_service,
            voucher_id=id,
        )


@router.patch("/finance/vouchers/{id}")
@api_endpoint(
    entity="Voucher",
    action="Voucher.update",
    permission="journal_entry:write",
    risk_tier="high",
    idempotency="dispatcher",
)
def patch_finance_voucher_by_id(
    request: Request,
    id: str,
    body: VoucherUpdateBody,
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return update_voucher_draft(
            session,
            principal=principal,
            permission_service=permission_service,
            voucher_id=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.post("/finance/vouchers/{id}/submit")
@api_endpoint(
    entity="Voucher",
    action="Voucher.submit",
    permission="journal_entry:submit",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_finance_voucher_submit(
    request: Request,
    id: str,
    body: VoucherSubmitBody = Body(default_factory=VoucherSubmitBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    _write_guard(request, principal, csrf)
    key = _require_idempotency_key(idempotency_key)
    with Session(_engine(request)) as session, session.begin():
        return submit_voucher(
            session,
            principal=principal,
            permission_service=permission_service,
            voucher_id=id,
            body=body,
            idempotency_key=key,
            request_id=request.state.request_id,
        )


@router.post("/finance/vouchers/from-profit")
@api_endpoint(
    entity="Voucher",
    action="Voucher.from_profit",
    permission="journal_entry:create",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_finance_vouchers_from_profit(
    request: Request,
    body: VoucherFromProfitBody,
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    _write_guard(request, principal, csrf)
    key = _require_idempotency_key(idempotency_key)
    with Session(_engine(request)) as session, session.begin():
        return create_voucher_from_profit(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=key,
            request_id=request.state.request_id,
        )


@router.post("/finance/vouchers/from-order")
@api_endpoint(
    entity="Voucher",
    action="Voucher.from_order",
    permission="journal_entry:create",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_finance_vouchers_from_order(
    request: Request,
    body: VoucherFromOrderBody,
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    _write_guard(request, principal, csrf)
    key = _require_idempotency_key(idempotency_key)
    with Session(_engine(request)) as session, session.begin():
        return create_voucher_from_order(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=key,
            request_id=request.state.request_id,
        )


@router.get("/finance/voucher-rules")
@api_endpoint(
    entity="Voucher",
    action="Voucher.list",
    permission="journal_entry:read",
    risk_tier="none",
    idempotency="none",
)
def get_finance_voucher_rules(
    params: VoucherPageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    return list_voucher_rules(
        principal=principal,
        permission_service=permission_service,
        page=params.page,
        page_size=params.page_size,
        q=q,
        sort=sort,
    )


@router.post("/finance/vouchers/{id}/exports")
@api_endpoint(
    entity="Voucher",
    action="Voucher.exports",
    permission="journal_entry:export",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_finance_voucher_exports(
    request: Request,
    id: str,
    body: VoucherExportBody = Body(default_factory=VoucherExportBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    _write_guard(request, principal, csrf)
    key = _require_idempotency_key(idempotency_key)
    with Session(_engine(request)) as session, session.begin():
        return export_voucher(
            session,
            principal=principal,
            permission_service=permission_service,
            voucher_id=id,
            body=body,
            idempotency_key=key,
            request_id=request.state.request_id,
        )


@router.post("/finance/vouchers/{id}/reverse")
@api_endpoint(
    entity="Voucher",
    action="Voucher.reverse",
    permission="journal_entry:write",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_finance_voucher_reverse(
    request: Request,
    id: str,
    body: VoucherReverseBody = Body(default_factory=VoucherReverseBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    _write_guard(request, principal, csrf)
    key = _require_idempotency_key(idempotency_key)
    with Session(_engine(request)) as session, session.begin():
        return reverse_voucher(
            session,
            principal=principal,
            permission_service=permission_service,
            voucher_id=id,
            body=body,
            idempotency_key=key,
            request_id=request.state.request_id,
        )


@router.get("/accounting/reversals/candidates")
@api_endpoint(
    entity="Voucher",
    action="Voucher.read_candidates",
    permission="journal_entry:write",
    risk_tier="none",
    idempotency="none",
)
def get_accounting_reversals_candidates(
    request: Request,
    params: VoucherPageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    with Session(_engine(request)) as session:
        return list_reversal_candidates(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


__all__ = ["router"]
