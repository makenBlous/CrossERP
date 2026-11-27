"""订单异常领域服务: 双维数据范围、打标签(low)与处置关闭(medium)动作."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr
from sqlalchemy import Text, func, or_, select
from sqlalchemy import cast as sa_cast
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.db.schema import EntityVersion, OrderException
from crosserp.iam.scope import (
    AllWarehouses,
    StoreScope,
    WarehouseScope,
    apply_store_scope,
    store_contains,
    warehouse_contains,
)
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.sales.orders import sales_scopes

_SORT_COLUMNS: dict[str, Any] = {
    "createdAt": OrderException.created_at,
    "updatedAt": OrderException.updated_at,
    "status": OrderException.status,
    "kind": OrderException.kind,
}

_ACTIVE_STATUSES = frozenset({"open", "tagged"})


class OrderExceptionTagInput(CamelModel):
    """异常订单打标签请求模型(对应 OpenAPI ActionInput 扩展标签参数)."""

    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)
    tags: list[StrictStr] | None = Field(default=None)
    comment: StrictStr | None = Field(default=None, max_length=2000)
    reason: StrictStr | None = Field(default=None, max_length=2000)


class OrderExceptionResolveInput(CamelModel):
    """异常订单关闭处置请求模型(对齐 OpenAPI ActionInput 与 08 §15.1 乐观锁要求)."""

    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)
    comment: StrictStr | None = Field(default=None, max_length=2000)
    reason: StrictStr | None = Field(default=None, max_length=2000)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _parse_exception_uuid(raw_id: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message="异常订单不存在") from exc


def exception_in_scope(
    row: OrderException,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
) -> bool:
    """判定单条异常订单是否落在店铺与仓库双维数据范围之内。"""
    if not store_contains(s_scope, row.store_id):
        return False
    return not (row.warehouse_id is not None and not warehouse_contains(w_scope, row.warehouse_id))


def _apply_order_exception_scopes(
    statement: Any,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
) -> Any:
    scoped = apply_store_scope(statement, OrderException.store_id, s_scope)
    if isinstance(w_scope, AllWarehouses):
        return scoped
    if not w_scope:
        return scoped.where(OrderException.warehouse_id.is_(None))
    return scoped.where(
        or_(OrderException.warehouse_id.is_(None), OrderException.warehouse_id.in_(w_scope))
    )


def _resolve_ordering(sort: str | None) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return (OrderException.created_at.desc(), OrderException.id.desc())
    descending = sort.startswith("-")
    key = sort[1:] if descending else sort
    if key not in _SORT_COLUMNS:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    col = _SORT_COLUMNS[key]
    return (
        col.desc() if descending else col.asc(),
        OrderException.id.desc() if descending else OrderException.id.asc(),
    )


def order_exception_dict(row: OrderException) -> dict[str, Any]:
    """将 OrderException 序列化为 OpenAPI camelCase 字典。"""
    return {
        "id": str(row.id),
        "orderId": str(row.order_id),
        "storeId": str(row.store_id),
        "warehouseId": None if row.warehouse_id is None else str(row.warehouse_id),
        "kind": row.kind,
        "status": row.status,
        "tags": list(row.tags_json),
        "resolutionNote": row.resolution_note,
        "version": row.version,
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def _ensure_baseline_entity_version(session: Session, row: OrderException) -> None:
    """为投射或种子写入的异常订单补齐基线 EntityVersion, 保证乐观锁与撤销一致."""
    existing = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == "OrderException",
            EntityVersion.entity_id == str(row.id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="OrderException",
                entity_id=str(row.id),
                version=int(row.version),
                changed_at=row.created_at,
                actor_type="human",
                actor_id=None,
                on_behalf_of=None,
                delegation_id=None,
                run_id=None,
                is_subagent=False,
                channel="system",
                action_id="OrderException.create",
                before_json=None,
                after_json=order_exception_dict(row),
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _clean_tags_from_input(payload: OrderExceptionTagInput, existing_tags: list[str]) -> list[str]:
    if payload.tags is not None:
        if not payload.tags:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "标签列表不能为空",
                details={"field": "tags"},
                status_code=422,
            )
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in payload.tags:
            stripped = item.strip()
            if not stripped:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "标签内容不能为空白",
                    details={"field": "tags"},
                    status_code=422,
                )
            if stripped not in seen:
                seen.add(stripped)
                cleaned.append(stripped)
        return cleaned

    comment_clean = "" if payload.comment is None else payload.comment.strip()
    reason_clean = "" if payload.reason is None else payload.reason.strip()
    fallback = comment_clean if comment_clean else reason_clean
    if fallback:
        return [fallback]

    preserved = list(dict.fromkeys(tag.strip() for tag in existing_tags if tag.strip()))
    if not preserved:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "打标签必须提供有效的 tags、comment 或 reason",
            details={"field": "tags"},
            status_code=422,
        )
    return preserved


def _clean_resolution_note(payload: OrderExceptionResolveInput) -> str:
    reason_clean = "" if payload.reason is None else payload.reason.strip()
    comment_clean = "" if payload.comment is None else payload.comment.strip()
    note = reason_clean if reason_clean else comment_clean
    if not note:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "关闭异常必须提供有效的 reason 或 comment 处理说明",
            details={"field": "reason"},
            status_code=422,
        )
    return note


def _action_response(
    session: Session,
    entity_id: UUID,
    dispatched: dict[str, Any],
) -> dict[str, Any]:
    version_num = int(dispatched["version"])
    audit_log_uuid = session.scalar(
        select(EntityVersion.audit_log_id).where(
            EntityVersion.entity_type == "OrderException",
            EntityVersion.entity_id == str(entity_id),
            EntityVersion.version == version_num,
        )
    )
    response: dict[str, Any] = {
        "id": str(entity_id),
        "status": str(dispatched["status"]),
        "version": version_num,
        "tags": list(dispatched["tags"]),
        "resolutionNote": dispatched["resolutionNote"],
        "approvalId": None,
        "jobId": None,
    }
    if audit_log_uuid is not None:
        response["auditLogId"] = str(audit_log_uuid)
    if "undoId" in dispatched:
        response["undoId"] = dispatched["undoId"]
    return response


def list_order_exceptions(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """按店铺与仓库双维范围分页查询异常订单列表。"""
    permission_service.require(principal, "sales_order:read")
    s_scope, w_scope = sales_scopes(principal, permission_service, "OrderException")
    statement = _apply_order_exception_scopes(select(OrderException), s_scope, w_scope)
    if q is not None and q != "":
        pattern = f"%{q}%"
        tags_text = sa_cast(OrderException.tags_json, Text)
        predicates: list[Any] = [
            OrderException.kind.ilike(pattern),
            OrderException.resolution_note.ilike(pattern),
            tags_text.ilike(pattern),
        ]
        # SQLite/MySQL JSON 默认按 ASCII 转义存储非 ASCII 标签, 追加转义片段匹配中文标签.
        escaped_q = json.dumps(q, ensure_ascii=True)[1:-1]
        if escaped_q != q:
            predicates.append(tags_text.ilike(f"%{escaped_q}%"))
        statement = statement.where(or_(*predicates))
    ordering = _resolve_ordering(sort)
    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    return {
        "items": [order_exception_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def tag_order_exception(
    session: Session,
    principal: Principal,
    raw_exception_id: str,
    payload: OrderExceptionTagInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """为异常订单打标签/归类(low 风险, 可撤销)."""
    permission_service.require(principal, "sales_order:write")
    s_scope, w_scope = sales_scopes(principal, permission_service, "OrderException")
    exc_id = _parse_exception_uuid(raw_exception_id)
    row = session.get(OrderException, exc_id)
    if row is None:
        raise not_found(message="异常订单不存在")
    if not exception_in_scope(row, s_scope, w_scope):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出数据范围", status_code=403)

    _ensure_baseline_entity_version(session, row)
    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)

    def business_action() -> dict[str, Any]:
        stmt = select(OrderException).where(OrderException.id == exc_id)
        if session.bind is not None and session.bind.dialect.name != "sqlite":
            stmt = stmt.with_for_update()
        locked = session.scalar(stmt)
        if locked is None:
            raise not_found(message="异常订单不存在")
        if locked.status not in _ACTIVE_STATUSES:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "已关闭的异常订单不能打标签",
                status_code=409,
            )

        next_tags = _clean_tags_from_input(payload, list(locked.tags_json))
        before = order_exception_dict(locked)
        locked.tags_json = next_tags
        flag_modified(locked, "tags_json")
        locked.status = "tagged"
        locked.version += 1
        locked.updated_at = datetime.now(UTC)
        session.flush()
        after = order_exception_dict(locked)
        return {**after, **action_audit(before=before, after=after)}

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="sales_order:write",
            risk_tier=RiskTier.LOW,
            action="OrderException.tag",
            entity="OrderException",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )
    return _action_response(session, row.id, dispatched)


def resolve_order_exception(
    session: Session,
    principal: Principal,
    raw_exception_id: str,
    payload: OrderExceptionResolveInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """关闭异常订单并记录处理结论(medium 风险, 写入 AgentUndo 与每日摘要)."""
    permission_service.require(principal, "sales_order:write")
    s_scope, w_scope = sales_scopes(principal, permission_service, "OrderException")
    exc_id = _parse_exception_uuid(raw_exception_id)
    row = session.get(OrderException, exc_id)
    if row is None:
        raise not_found(message="异常订单不存在")
    if not exception_in_scope(row, s_scope, w_scope):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出数据范围", status_code=403)
    if payload.expected_version is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "关闭异常必须提供 expectedVersion",
            details={"field": "expectedVersion"},
            status_code=422,
        )

    _ensure_baseline_entity_version(session, row)
    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)

    def business_action() -> dict[str, Any]:
        stmt = select(OrderException).where(OrderException.id == exc_id)
        if session.bind is not None and session.bind.dialect.name != "sqlite":
            stmt = stmt.with_for_update()
        locked = session.scalar(stmt)
        if locked is None:
            raise not_found(message="异常订单不存在")
        if locked.status not in _ACTIVE_STATUSES:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "当前状态的异常订单不能重复关闭",
                status_code=409,
            )

        note = _clean_resolution_note(payload)
        before = order_exception_dict(locked)
        locked.status = "resolved"
        locked.resolution_note = note
        locked.version += 1
        locked.updated_at = datetime.now(UTC)
        session.flush()
        after = order_exception_dict(locked)
        return {**after, **action_audit(before=before, after=after)}

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="sales_order:write",
            risk_tier=RiskTier.MEDIUM,
            action="OrderException.resolve",
            entity="OrderException",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )
    return _action_response(session, row.id, dispatched)


__all__ = [
    "OrderExceptionResolveInput",
    "OrderExceptionTagInput",
    "exception_in_scope",
    "list_order_exceptions",
    "order_exception_dict",
    "resolve_order_exception",
    "tag_order_exception",
]
