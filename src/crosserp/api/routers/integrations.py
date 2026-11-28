"""P4-03a 平台连接器、平台授权、导入向导、同步沙盒与外部账套目标 13 接口 JSON API 路由。"""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Body。
# ruff: noqa: B008, RUF002

from __future__ import annotations

from typing import Any, cast

from fastapi import APIRouter, Body, Depends, Header, Query, Request
from pydantic import ValidationError
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.api.schemas import PageParams
from crosserp.integrations.service import (
    IntegrationImportConfirmBody,
    IntegrationImportJsonBody,
    IntegrationImportMetaBody,
    IntegrationImportPreviewBody,
    LedgerTargetTestBody,
    LedgerTargetUpdateBody,
    PlatformAuthConnectBody,
    SyncJobCreateBody,
    confirm_integration_import,
    connect_platform_auth,
    create_integration_import,
    create_sync_job,
    delete_platform_auth,
    get_ledger_target,
    list_connectors,
    list_integration_logs,
    list_platform_auths,
    list_sync_jobs,
    preview_integration_import,
    test_ledger_target,
    update_ledger_target,
)
from crosserp.platform.file_storage import FileStorage
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["平台集成"])


def _engine(request: Request) -> Engine:
    return cast(Engine, request.app.state.database_engine)


def _file_storage(request: Request) -> FileStorage:
    return cast(FileStorage, request.app.state.file_storage)


@router.get("/integrations/connectors")
@api_endpoint(
    entity="Connector",
    action="Connector.list",
    permission="integration:read",
    risk_tier="none",
    idempotency="none",
)
def get_integrations_connectors_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询已注册连接器与映射连接器能力目录。"""
    with Session(_engine(request)) as session:
        return list_connectors(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.get("/integrations/platform-auths")
@api_endpoint(
    entity="PlatformAuth",
    action="PlatformAuth.list",
    permission="integration:read",
    risk_tier="none",
    idempotency="none",
)
def get_integrations_platform_auths_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询平台授权状态（只显示连接状态与脱敏指纹）。"""
    with Session(_engine(request)) as session:
        return list_platform_auths(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/integrations/platform-auths/{platform}/connect")
@api_endpoint(
    entity="PlatformAuth",
    action="PlatformAuth.connect",
    permission="integration:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_integrations_platform_auth_connect_route(
    request: Request,
    platform: str,
    body: PlatformAuthConnectBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """发起平台授权并 AEAD 加密存储凭证。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return connect_platform_auth(
            session,
            principal=principal,
            permission_service=permission_service,
            platform=platform,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.delete("/integrations/platform-auths/{platform}")
@api_endpoint(
    entity="PlatformAuth",
    action="PlatformAuth.delete",
    permission="integration:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def delete_integrations_platform_auth_route(
    request: Request,
    platform: str,
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """断开平台授权并清空存储的加密密文。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return delete_platform_auth(
            session,
            principal=principal,
            permission_service=permission_service,
            platform=platform,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.post("/integrations/imports", status_code=201)
@api_endpoint(
    entity="IngestBatch",
    action="IngestBatch.create",
    permission="integration:import",
    risk_tier="medium",
    idempotency="dispatcher",
)
async def post_integrations_imports_route(
    request: Request,
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """导入向导上传接口：支持 multipart 文件或 JSON 声明导出批次。"""
    _write_guard(request, principal, csrf)
    raw_ct = request.headers.get("content-type")
    content_type = "" if raw_ct is None else raw_ct
    file_name = "export.csv"
    file_content: bytes | None
    file_content = None
    meta: IntegrationImportMetaBody | None
    meta = None
    json_body: IntegrationImportJsonBody | None
    json_body = None

    if content_type.casefold().startswith("multipart/form-data"):
        form = await request.form()
        uploaded = form.get("file")
        if isinstance(uploaded, UploadFile):
            raw_filename = uploaded.filename
            if raw_filename is None or not raw_filename.strip():
                raise APIError(ErrorCode.VALIDATION_ERROR, "上传文件名不能为空", status_code=422)
            file_name = raw_filename
            file_content = await uploaded.read()
        else:
            raise APIError(ErrorCode.VALIDATION_ERROR, "缺少上传文件 file", status_code=422)
        raw_meta = form.get("meta")
        if raw_meta is None or isinstance(raw_meta, UploadFile):
            meta = None
        else:
            meta_text = str(raw_meta).strip()
            if meta_text:
                try:
                    meta = IntegrationImportMetaBody.model_validate_json(meta_text)
                except ValidationError as exc:
                    raise APIError(
                        ErrorCode.VALIDATION_ERROR,
                        "导入元数据 meta 校验失败",
                        status_code=422,
                    ) from exc
    else:
        raw_body = await request.body()
        if not raw_body.strip():
            raise APIError(ErrorCode.VALIDATION_ERROR, "请求体不能为空", status_code=422)
        json_body = IntegrationImportJsonBody.model_validate_json(raw_body)

    with Session(_engine(request)) as session, session.begin():
        return create_integration_import(
            session,
            principal=principal,
            permission_service=permission_service,
            file_storage=_file_storage(request),
            file_name=file_name,
            file_content=file_content,
            meta=meta,
            json_body=json_body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.post("/integrations/imports/{id}/preview")
@api_endpoint(
    entity="IngestBatch",
    action="IngestBatch.preview",
    permission="integration:import",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_integrations_import_preview_route(
    request: Request,
    id: str,
    body: IntegrationImportPreviewBody = Body(default_factory=IntegrationImportPreviewBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """导入向导预览：确定性表头识别、映射与样本预览（不投射正式业务表）。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return preview_integration_import(
            session,
            principal=principal,
            permission_service=permission_service,
            file_storage=_file_storage(request),
            staging_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.post("/integrations/imports/{id}/confirm")
@api_endpoint(
    entity="IngestBatch",
    action="IngestBatch.confirm",
    permission="integration:import",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_integrations_import_confirm_route(
    request: Request,
    id: str,
    body: IntegrationImportConfirmBody = Body(default_factory=IntegrationImportConfirmBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """确认导入批次（幂等更新 Staging 与 ImportBatch.counts_json，支持 24h 撤销）。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return confirm_integration_import(
            session,
            principal=principal,
            permission_service=permission_service,
            staging_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.get("/integrations/sync-jobs")
@api_endpoint(
    entity="SyncJob",
    action="SyncJob.list",
    permission="integration:read",
    risk_tier="none",
    idempotency="none",
)
def get_integrations_sync_jobs_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询平台同步任务记录。"""
    with Session(_engine(request)) as session:
        return list_sync_jobs(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/integrations/sync-jobs")
@api_endpoint(
    entity="SyncJob",
    action="SyncJob.create",
    permission="integration:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_integrations_sync_jobs_route(
    request: Request,
    body: SyncJobCreateBody = Body(default_factory=SyncJobCreateBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """启动只读拉取同步沙盒任务（确定性桩，不发起公网 HTTP 调用）。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return create_sync_job(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.get("/integrations/ledger-targets/{target}")
@api_endpoint(
    entity="LedgerTarget",
    action="LedgerTarget.get",
    permission="integration:read",
    risk_tier="none",
    idempotency="none",
)
def get_integrations_ledger_target_route(
    request: Request,
    target: str,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """获取外部账套导出目标配置（kingdee -> yonyou -> erpnext，密钥零回显）。"""
    with Session(_engine(request)) as session:
        return get_ledger_target(
            session,
            principal=principal,
            permission_service=permission_service,
            target=target,
        )


@router.put("/integrations/ledger-targets/{target}")
@api_endpoint(
    entity="LedgerTarget",
    action="LedgerTarget.update",
    permission="integration:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def put_integrations_ledger_target_route(
    request: Request,
    target: str,
    body: LedgerTargetUpdateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """保存外部账套导出目标配置并 AEAD 加密存储秘钥。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return update_ledger_target(
            session,
            principal=principal,
            permission_service=permission_service,
            target=target,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.post("/integrations/ledger-targets/{target}/test")
@api_endpoint(
    entity="LedgerTarget",
    action="LedgerTarget.test",
    permission="integration:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_integrations_ledger_target_test_route(
    request: Request,
    target: str,
    body: LedgerTargetTestBody = Body(default_factory=LedgerTargetTestBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """确定性校验外部账套模板与参数连通性（不发公网请求）。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return test_ledger_target(
            session,
            principal=principal,
            permission_service=permission_service,
            target=target,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.get("/integrations/logs")
@api_endpoint(
    entity="IntegrationLog",
    action="IntegrationLog.list",
    permission="integration:read",
    risk_tier="none",
    idempotency="none",
)
def get_integrations_logs_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询集成日志（已脱敏，不含任何明文凭据）。"""
    with Session(_engine(request)) as session:
        return list_integration_logs(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


__all__ = ["router"]
