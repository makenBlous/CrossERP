"""P5-02b 行政模块 15 接口 JSON API 路由。"""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Body。
# ruff: noqa: B008, RUF002

from __future__ import annotations

from typing import Any, cast

from fastapi import APIRouter, Body, Depends, Header, Query, Request
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.api.schemas import PageParams
from crosserp.office.service import (
    AnnouncementCreateBody,
    AnnouncementPublishBody,
    AssetCheckoutBody,
    AssetCreateBody,
    AssetDisposeBody,
    AssetReturnBody,
    DepreciationRunCreateBody,
    OfficeContractCreateBody,
    OfficeContractUpdateBody,
    SupplyRequestCreateBody,
    checkout_asset,
    create_announcement,
    create_asset,
    create_contract,
    create_depreciation_run,
    create_supply_request,
    dispose_asset,
    get_asset,
    list_announcements,
    list_assets,
    list_contracts,
    list_supplies,
    publish_announcement,
    return_asset,
    update_contract,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["行政"])


def _engine(request: Request) -> Engine:
    return cast(Engine, request.app.state.database_engine)


# ---------------------------------------------------------------------------
# 1. 行政合同 (3 接口)
# ---------------------------------------------------------------------------


@router.get("/office/contracts")
@api_endpoint(
    entity="OfficeContract",
    action="OfficeContract.list",
    permission="contract:read",
    risk_tier="none",
    idempotency="none",
)
def get_office_contracts_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询行政合同列表。"""
    with Session(_engine(request)) as session:
        return list_contracts(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/office/contracts", status_code=201)
@api_endpoint(
    entity="OfficeContract",
    action="OfficeContract.create",
    permission="contract:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_office_contracts_route(
    request: Request,
    body: OfficeContractCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建行政合同草稿（中风险 24h 可撤销）。"""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return create_contract(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.patch("/office/contracts/{id}")
@api_endpoint(
    entity="OfficeContract",
    action="OfficeContract.update",
    permission="contract:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def patch_office_contract_by_id_route(
    id: str,
    request: Request,
    body: OfficeContractUpdateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """修改行政合同（中风险 24h 可撤销）。"""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return update_contract(
            session,
            principal=principal,
            permission_service=permission_service,
            contract_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


# ---------------------------------------------------------------------------
# 2. 固定资产与折旧 (7 接口)
# ---------------------------------------------------------------------------


@router.get("/office/assets")
@api_endpoint(
    entity="Asset",
    action="Asset.list",
    permission="asset:read",
    risk_tier="none",
    idempotency="none",
)
def get_office_assets_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询固定资产列表。"""
    with Session(_engine(request)) as session:
        return list_assets(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/office/assets", status_code=201)
@api_endpoint(
    entity="Asset",
    action="Asset.create",
    permission="asset:create",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_office_assets_route(
    request: Request,
    body: AssetCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新增固定资产（高风险 L2 审批生效）。"""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return create_asset(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/office/assets/depreciation-runs")
@api_endpoint(
    entity="DepreciationRun",
    action="DepreciationRun.create",
    permission="journal_entry:create",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_office_assets_depreciation_runs_route(
    request: Request,
    body: DepreciationRunCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """计提月度折旧并生成借贷平衡折旧凭证草稿（高风险 L2 审批生效）。"""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return create_depreciation_run(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/office/assets/{id}")
@api_endpoint(
    entity="Asset",
    action="Asset.get",
    permission="asset:read",
    risk_tier="none",
    idempotency="none",
)
def get_office_asset_by_id_route(
    id: str,
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询固定资产详情。"""
    with Session(_engine(request)) as session:
        return get_asset(
            session,
            principal=principal,
            permission_service=permission_service,
            asset_id_raw=id,
        )


@router.post("/office/assets/{id}/checkout")
@api_endpoint(
    entity="Asset",
    action="Asset.checkout",
    permission="asset:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_office_asset_checkout_route(
    id: str,
    request: Request,
    body: AssetCheckoutBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """固定资产领用（中风险 24h 可撤销）。"""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return checkout_asset(
            session,
            principal=principal,
            permission_service=permission_service,
            asset_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/office/assets/{id}/return")
@api_endpoint(
    entity="Asset",
    action="Asset.return",
    permission="asset:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_office_asset_return_route(
    id: str,
    request: Request,
    body: AssetReturnBody = Body(default_factory=AssetReturnBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """固定资产归还（中风险 24h 可撤销）。"""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return return_asset(
            session,
            principal=principal,
            permission_service=permission_service,
            asset_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/office/assets/{id}/dispose")
@api_endpoint(
    entity="Asset",
    action="Asset.dispose",
    permission="asset:submit",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_office_asset_dispose_route(
    id: str,
    request: Request,
    body: AssetDisposeBody = Body(default_factory=AssetDisposeBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """固定资产处置申请（高风险 L2 审批生效后生成处置凭证草稿）。"""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return dispose_asset(
            session,
            principal=principal,
            permission_service=permission_service,
            asset_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


# ---------------------------------------------------------------------------
# 3. 公告 (3 接口)
# ---------------------------------------------------------------------------


@router.get("/office/announcements")
@api_endpoint(
    entity="Announcement",
    action="Announcement.list",
    permission="notification:read",
    risk_tier="none",
    idempotency="none",
)
def get_office_announcements_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询行政公告列表。"""
    with Session(_engine(request)) as session:
        return list_announcements(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/office/announcements", status_code=201)
@api_endpoint(
    entity="Announcement",
    action="Announcement.create",
    permission="notification:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_office_announcements_route(
    request: Request,
    body: AnnouncementCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建公告草稿（中风险 24h 可撤销）。"""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return create_announcement(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.post("/office/announcements/{id}/publish")
@api_endpoint(
    entity="Announcement",
    action="Announcement.publish",
    permission="notification:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_office_announcement_publish_route(
    id: str,
    request: Request,
    body: AnnouncementPublishBody = Body(default_factory=AnnouncementPublishBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """发布公告（critical 仅真人）。"""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return publish_announcement(
            session,
            principal=principal,
            permission_service=permission_service,
            announcement_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


# ---------------------------------------------------------------------------
# 4. 办公用品与领用申请 (2 接口)
# ---------------------------------------------------------------------------


@router.get("/office/supplies")
@api_endpoint(
    entity="OfficeSupply",
    action="OfficeSupply.list",
    permission="office_supply:read",
    risk_tier="none",
    idempotency="none",
)
def get_office_supplies_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询办公用品库存列表。"""
    with Session(_engine(request)) as session:
        return list_supplies(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/office/supply-requests", status_code=201)
@api_endpoint(
    entity="SupplyRequest",
    action="SupplyRequest.create",
    permission="office_supply:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_office_supply_requests_route(
    request: Request,
    body: SupplyRequestCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """提交办公用品领用申请（中风险 24h 可撤销回加库存）。"""
    _write_guard(request, principal, csrf)
    tool_call_id = request.headers.get("X-Tool-Call-ID")
    with Session(_engine(request)) as session, session.begin():
        return create_supply_request(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


__all__ = ["router"]
