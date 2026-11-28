"""税务跟踪与出口退税单证 JSON API."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Body/File.
# ruff: noqa: B008

from __future__ import annotations

from typing import Annotated, Any, cast

from fastapi import APIRouter, Body, Depends, File, Header, Query, Request, UploadFile
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile as StarletteUploadFile

from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.api.schemas import PageParams
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal
from crosserp.tax.service import (
    ExportRebateFileBody,
    ExportRebateValidateBody,
    VatReturnSubmitBody,
    file_export_rebate,
    list_export_rebates,
    list_vat_returns,
    submit_vat_return,
    upload_rebate_document,
    validate_export_rebate,
)

router = APIRouter(tags=["税务"])


def _engine(request: Request) -> Engine:
    return cast(Engine, request.app.state.database_engine)


@router.get("/tax/vat-returns")
@api_endpoint(
    entity="VatReturn",
    action="VatReturn.list",
    permission="vat_return:read",
    risk_tier="none",
    idempotency="none",
)
def get_tax_vat_returns(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询 VAT 申报跟踪列表."""
    with Session(_engine(request)) as session:
        return list_vat_returns(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/tax/vat-returns/{id}/submit")
@api_endpoint(
    entity="VatReturn",
    action="VatReturn.submit",
    permission="vat_return:write",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_tax_vat_returns_submit(
    request: Request,
    id: str,
    body: VatReturnSubmitBody = Body(default_factory=VatReturnSubmitBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """提交 VAT 申报记录审核 (平台代扣只写备查不生凭证, 卖家自负生成销项计提草稿)."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return submit_vat_return(
            session,
            principal=principal,
            permission_service=permission_service,
            vat_return_id=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.get("/tax/export-rebates")
@api_endpoint(
    entity="ExportRebateCase",
    action="ExportRebateCase.list",
    permission="export_tax_rebate:read",
    risk_tier="none",
    idempotency="none",
)
def get_tax_export_rebates(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询出口退税/免税资料与进度列表."""
    with Session(_engine(request)) as session:
        return list_export_rebates(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/tax/export-rebates/{id}/documents")
@api_endpoint(
    entity="ExportRebateCase",
    action="ExportRebateCase.documents",
    permission="export_tax_rebate:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
async def post_tax_export_rebates_documents(
    request: Request,
    id: str,
    file: Annotated[UploadFile, File(...)],
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """上传出口退税单证 (报关单、发票等), 中风险 24h 可撤销."""
    _write_guard(request, principal, csrf)
    form_data = await request.form()
    meta_text: str | None
    if "meta" in form_data:
        raw_meta = form_data["meta"]
        if isinstance(raw_meta, StarletteUploadFile):
            raise APIError(ErrorCode.VALIDATION_ERROR, "meta 字段必须是字符串", status_code=422)
        meta_text = str(raw_meta)
    else:
        meta_text = None
    filename = file.filename
    if filename is None:
        raise APIError(ErrorCode.VALIDATION_ERROR, "文件名不能为空", status_code=422)
    content = await file.read()
    with Session(_engine(request)) as session, session.begin():
        return upload_rebate_document(
            session,
            principal=principal,
            permission_service=permission_service,
            case_id=id,
            filename=filename,
            content_type=file.content_type,
            content=content,
            meta_raw=meta_text,
            file_storage=request.app.state.file_storage,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/tax/export-rebates/{id}/validate")
@api_endpoint(
    entity="ExportRebateCase",
    action="ExportRebateCase.validate",
    permission="export_tax_rebate:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_tax_export_rebates_validate(
    request: Request,
    id: str,
    body: ExportRebateValidateBody = Body(default_factory=ExportRebateValidateBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """出口退税单证齐套校验 (低风险)."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return validate_export_rebate(
            session,
            principal=principal,
            permission_service=permission_service,
            case_id=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/tax/export-rebates/{id}/file")
@api_endpoint(
    entity="ExportRebateCase",
    action="ExportRebateCase.file",
    permission="export_tax_rebate:submit",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_tax_export_rebates_file(
    request: Request,
    id: str,
    body: ExportRebateFileBody = Body(default_factory=ExportRebateFileBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """登记出口退税已向税务申报 (critical 危动作, 仅真人)."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return file_export_rebate(
            session,
            principal=principal,
            permission_service=permission_service,
            case_id=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


__all__ = ["router"]
