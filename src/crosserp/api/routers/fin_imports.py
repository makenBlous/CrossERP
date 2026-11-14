"""财务导入批次 JSON API。"""

# FastAPI 依赖声明需要在参数默认值调用 Depends。
# ruff: noqa: B008

from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, Header, Query, Request, UploadFile
from sqlalchemy import func, or_, select, union
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _page, _principal_db, _require, _write_guard
from crosserp.api.schemas import PageParams
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.connectors.importer import ImportResult, import_file_as
from crosserp.connectors.registry import detect
from crosserp.core.errors import DuplicateImportError, ImportInProgressError
from crosserp.db.repo.imports import get_successful_import_by_sha256
from crosserp.db.schema import ImportBatch, OrderLine, Settlement
from crosserp.iam.scope import AllStores, StoreScope, apply_store_scope, store_contains
from crosserp.platform.dispatcher import RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal

router = APIRouter()

_SORT_FIELDS = {
    "createdAt": (ImportBatch.imported_at, ImportBatch.id, False, False),
    "-createdAt": (ImportBatch.imported_at, ImportBatch.id, True, False),
    "status": (ImportBatch.status, ImportBatch.id, False, True),
    "-status": (ImportBatch.status, ImportBatch.id, True, True),
}
_MAX_UPLOAD_SIZE = 50 * 1024 * 1024


def _visible_batch_ids(scope: StoreScope) -> Any:
    settlements = apply_store_scope(
        select(Settlement.source_batch_id),
        Settlement.store_id,
        scope,
    )
    orders = apply_store_scope(
        select(OrderLine.source_batch_id),
        OrderLine.store_id,
        scope,
    )
    return union(settlements, orders)


def _filtered(scope: StoreScope, q: str | None) -> Any:
    statement = select(ImportBatch)
    if not isinstance(scope, AllStores):
        statement = statement.where(ImportBatch.id.in_(_visible_batch_ids(scope)))
    if q:
        pattern = f"%{q}%"
        statement = statement.where(
            or_(
                ImportBatch.file_name.ilike(pattern),
                ImportBatch.kind.ilike(pattern),
                ImportBatch.status.ilike(pattern),
            )
        )
    return statement


def _batch_visible(session: Session, batch_id: UUID, scope: StoreScope) -> bool:
    if isinstance(scope, AllStores):
        return True
    found = session.scalar(
        select(ImportBatch.id).where(
            ImportBatch.id == batch_id,
            ImportBatch.id.in_(_visible_batch_ids(scope)),
        )
    )
    return found is not None


def _require_produced_in_scope(session: Session, batch_id: UUID, scope: StoreScope) -> None:
    if isinstance(scope, AllStores):
        return
    produced = [
        *session.scalars(select(Settlement.store_id).where(Settlement.source_batch_id == batch_id)),
        *session.scalars(select(OrderLine.store_id).where(OrderLine.source_batch_id == batch_id)),
    ]
    if not produced or any(not store_contains(scope, store_id) for store_id in produced):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "数据范围外无法导入", status_code=403)


def _batch_payload(row: ImportBatch) -> dict[str, Any]:
    counts = {
        "landed": row.landed_count,
        "valid": row.valid_count,
        "duplicate": row.duplicate_count,
        "quarantined": row.quarantined_count,
        "projected": row.projected_count,
    }
    return {
        "id": str(row.id),
        "source": row.source,
        "kind": row.kind,
        "status": row.status,
        "fileSha256": row.file_sha256,
        "mappingRuleVersion": row.mapping_rule_version,
        "counts": counts,
        "supersedes": str(row.supersedes_id) if row.supersedes_id else None,
        "createdBy": str(row.created_by) if row.created_by else None,
        "onBehalfOf": str(row.on_behalf_of) if row.on_behalf_of else None,
        "createdAt": (row.received_at or row.imported_at).isoformat(),
        "version": row.version,
    }


def _owned_duplicate_payload(batch: ImportBatch) -> dict[str, Any]:
    return {
        "batchId": str(batch.id),
        "fileSha256": batch.file_sha256,
        "rowCount": batch.row_count,
        "errorCount": batch.error_count,
        "status": batch.status,
        "message": None,
    }


def _created_payload(imported: ImportResult, batch: ImportBatch) -> dict[str, Any]:
    return {
        "batchId": str(batch.id),
        "fileSha256": imported.file_sha256,
        "rowCount": imported.row_count,
        "errorCount": imported.error_count,
        "status": imported.status.value,
        "message": imported.message,
        **action_audit(
            before={},
            after={"status": batch.status, "version": batch.version},
        ),
        "undo": {"action": "IngestBatch.supersede", "payload": {"id": str(batch.id)}},
    }


def _owner_id(principal: Principal) -> UUID:
    owner_id = principal.effective_user_id
    if owner_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")
    return owner_id


@router.get("/finance/imports")
@api_endpoint(
    entity="IngestBatch",
    action="IngestBatch.list",
    permission="integration:read",
    risk_tier="none",
    idempotency="none",
)
def list_imports(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(None),
    sort: str = Query("-createdAt"),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    principal, session = _principal_db(request)
    try:
        _require(request, principal, "integration:read", entity="IngestBatch")
        scope = permission_service.store_scope(principal, "IngestBatch")
        if sort not in _SORT_FIELDS:
            raise APIError(ErrorCode.VALIDATION_ERROR, "sort 参数无效")
        filtered = _filtered(scope, q)
        total = session.scalar(select(func.count()).select_from(filtered.subquery()))
        if total is None:
            raise APIError(ErrorCode.INTERNAL_ERROR, "导入批次计数失败")
        col_primary, col_secondary, desc_primary, desc_secondary = _SORT_FIELDS[sort]
        rows = list(
            session.scalars(
                filtered.order_by(
                    col_primary.desc() if desc_primary else col_primary.asc(),
                    col_secondary.desc() if desc_secondary else col_secondary.asc(),
                )
                .offset((params.page - 1) * params.page_size)
                .limit(params.page_size)
            )
        )
        return _page(params, [_batch_payload(row) for row in rows], int(total))
    finally:
        session.close()


@router.get("/finance/imports/{id}")
@api_endpoint(
    entity="IngestBatch",
    action="IngestBatch.get",
    permission="integration:read",
    risk_tier="none",
    idempotency="none",
)
def get_import(
    request: Request,
    id: UUID,
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    principal, session = _principal_db(request)
    try:
        _require(request, principal, "integration:read", entity="IngestBatch")
        scope = permission_service.store_scope(principal, "IngestBatch")
        batch = session.get(ImportBatch, id)
        if batch is None or not _batch_visible(session, batch.id, scope):
            raise not_found()
        return _batch_payload(batch)
    finally:
        session.close()


@router.post("/finance/imports", status_code=201)
@api_endpoint(
    entity="IngestBatch",
    action="IngestBatch.create",
    permission="integration:import",
    risk_tier="medium",
    idempotency="dispatcher",
)
async def create_import(
    request: Request,
    file: Annotated[UploadFile, File(...)],
    permission_service: PermissionService = Depends(get_permission_service),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    principal, session = _principal_db(request)
    try:
        _write_guard(request, principal, csrf)
        filename = file.filename
        if filename is None:
            raise APIError(ErrorCode.VALIDATION_ERROR, "文件名不能为空", status_code=422)
        content = await file.read()
        if not content:
            raise APIError(ErrorCode.VALIDATION_ERROR, "文件不能为空", status_code=422)
        if len(content) > _MAX_UPLOAD_SIZE:
            raise APIError(ErrorCode.VALIDATION_ERROR, "文件超过 50MB 限制", status_code=422)
        _require(request, principal, "integration:import", entity="IngestBatch")
        owner_id = _owner_id(principal)
        scope = permission_service.store_scope(principal, "IngestBatch")
        file_sha256 = hashlib.sha256(content).hexdigest()
        batch_id = uuid4()
        session.rollback()

        with tempfile.TemporaryDirectory() as tmp:
            temp_path = Path(tmp) / filename
            temp_path.write_bytes(content)

            def work() -> dict[str, Any]:
                try:
                    imported = import_file_as(session, temp_path, detect(temp_path), batch_id)
                except (DuplicateImportError, ImportInProgressError):
                    raise not_found() from None
                _require_produced_in_scope(session, batch_id, scope)
                batch = session.get(ImportBatch, batch_id)
                if batch is None:
                    raise not_found()
                batch.created_by = owner_id
                batch.on_behalf_of = principal.on_behalf_of
                return _created_payload(imported, batch)

            with session.begin():
                existing = get_successful_import_by_sha256(session, file_sha256)
                if existing is not None:
                    if existing.created_by != owner_id:
                        raise not_found()
                    _require_produced_in_scope(session, existing.id, scope)
                    return _owned_duplicate_payload(existing)
                result = make_action_dispatcher(
                    session,
                    request.app.state.permission_service,
                    undo_restore=CATALOG_UNDO_RESTORE,
                ).dispatch(
                    principal=principal,
                    permission="integration:import",
                    risk_tier=RiskTier.MEDIUM,
                    action="IngestBatch.create",
                    entity="IngestBatch",
                    entity_id=batch_id,
                    payload={
                        "fileName": filename,
                        "fileSha256": file_sha256,
                        "fileSize": len(content),
                    },
                    idempotency_key=idempotency_key,
                    source_file=filename,
                    request_id=request.state.request_id,
                    business_action=work,
                )
            return dict(result)
    finally:
        session.close()


__all__ = ["router"]
