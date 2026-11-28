"""P5-02b 广告投放模块 6 接口 JSON API 路由。"""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Body。
# ruff: noqa: B008, RUF002

from __future__ import annotations

from datetime import date
from typing import Any, cast

from fastapi import APIRouter, Body, Depends, Header, Query, Request
from pydantic import ValidationError
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from crosserp.ads.service import (
    AdAllocationSetBody,
    AdImportMetaBody,
    create_ad_import,
    list_ad_imports,
    list_allocations,
    list_campaigns,
    list_performance,
    set_campaign_allocation,
)
from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.api.schemas import PageParams
from crosserp.platform.file_storage import FileStorage
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["广告"])


def _engine(request: Request) -> Engine:
    return cast(Engine, request.app.state.database_engine)


def _file_storage(request: Request) -> FileStorage:
    return cast(FileStorage, request.app.state.file_storage)


@router.get("/ads/campaigns")
@api_endpoint(
    entity="AdCampaign",
    action="AdCampaign.list",
    permission="advertisement:read",
    risk_tier="none",
    idempotency="none",
)
def get_ads_campaigns_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    store_id: str | None = Query(default=None, alias="storeId"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """按店铺范围分页查询广告活动列表。"""
    with Session(_engine(request)) as session:
        return list_campaigns(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
            store_id_raw=store_id,
        )


@router.get("/ads/imports")
@api_endpoint(
    entity="IngestBatch",
    action="IngestBatch.list",
    permission="advertisement:read",
    risk_tier="none",
    idempotency="none",
)
def get_ads_imports_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """按店铺范围分页查询广告花费导入批次。"""
    with Session(_engine(request)) as session:
        return list_ad_imports(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/ads/imports", status_code=201)
@api_endpoint(
    entity="IngestBatch",
    action="IngestBatch.create",
    permission="advertisement:import",
    risk_tier="medium",
    idempotency="dispatcher",
)
async def post_ads_imports_route(
    request: Request,
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """导入广告花费报表（multipart/form-data: file + meta，按文件哈希去重幂等，24h 可撤销）。"""
    _write_guard(request, principal, csrf)
    raw_ct = request.headers.get("content-type")
    content_type = "" if raw_ct is None else raw_ct
    if not content_type.casefold().startswith("multipart/form-data"):
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "广告花费导入必须使用 multipart/form-data 上传文件",
            status_code=422,
        )
    form = await request.form()
    uploaded = form.get("file")
    if isinstance(uploaded, UploadFile):
        raw_filename = uploaded.filename
    else:
        raise APIError(ErrorCode.VALIDATION_ERROR, "缺少上传文件 file", status_code=422)
    if raw_filename is None or not raw_filename.strip():
        raise APIError(ErrorCode.VALIDATION_ERROR, "上传文件名不能为空", status_code=422)
    file_content = await uploaded.read()

    raw_meta = form.get("meta")
    meta: AdImportMetaBody | None
    meta = None
    if raw_meta is not None and type(raw_meta) is str:
        meta_text = raw_meta.strip()
        if meta_text:
            try:
                meta = AdImportMetaBody.model_validate_json(meta_text)
            except ValidationError as exc:
                raise APIError(
                    ErrorCode.VALIDATION_ERROR,
                    "导入元数据 meta 校验失败",
                    status_code=422,
                ) from exc

    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return create_ad_import(
            session,
            principal=principal,
            permission_service=permission_service,
            file_storage=_file_storage(request),
            file_name=raw_filename,
            file_content=file_content,
            meta=meta,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/ads/performance")
@api_endpoint(
    entity="AdPerformance",
    action="AdPerformance.list",
    permission="advertisement:read",
    risk_tier="none",
    idempotency="none",
)
def get_ads_performance_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    store_id: str | None = Query(default=None, alias="storeId"),
    date_from: date | None = Query(default=None, alias="dateFrom"),
    date_to: date | None = Query(default=None, alias="dateTo"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询广告效果（ACoS/ROAS/CTR，纯 Decimal 计算，按店铺范围隔离）。"""
    with Session(_engine(request)) as session:
        return list_performance(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
            store_id_raw=store_id,
            date_from=date_from,
            date_to=date_to,
        )


@router.get("/ads/allocations")
@api_endpoint(
    entity="AdAllocation",
    action="AdAllocation.list",
    permission="advertisement:read",
    risk_tier="none",
    idempotency="none",
)
def get_ads_allocations_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    period: str | None = Query(default=None),
    campaign_id: str | None = Query(default=None, alias="campaignId"),
    store_id: str | None = Query(default=None, alias="storeId"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """按店铺范围分页查询广告费分摊结果。"""
    with Session(_engine(request)) as session:
        return list_allocations(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
            period=period,
            campaign_id_raw=campaign_id,
            store_id_raw=store_id,
        )


@router.put("/ads/campaigns/{id}/allocation")
@api_endpoint(
    entity="AdCampaign",
    action="AdCampaign.set_allocation",
    permission="advertisement:write",
    risk_tier="high",
    idempotency="dispatcher",
)
def put_ads_campaign_allocation_route(
    id: str,
    request: Request,
    body: AdAllocationSetBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """保存广告活动按 SKU 分摊比例（高风险 L2 审批生效）。"""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return set_campaign_allocation(
            session,
            principal=principal,
            permission_service=permission_service,
            campaign_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


__all__ = ["router"]
