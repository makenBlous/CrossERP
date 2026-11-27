"""仓库盘点领域服务、未决审批状态投射与高风险审批生效回调."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr, field_validator
from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.core.money import to_amount_minor
from crosserp.db.schema import (
    Approval,
    EntityEvent,
    StockBalance,
    StockCount,
    StockCountLine,
    Warehouse,
)
from crosserp.iam.scope import (
    AllWarehouses,
    WarehouseScope,
    apply_warehouse_scope,
    warehouse_contains,
)
from crosserp.inv.posting import post_stock_movement
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

_PENDING_APPROVAL_STATES = ("pending", "awaiting_initiator")

_SORT_COLUMNS: dict[str, Any] = {
    "id": StockCount.id,
    "warehouseId": StockCount.warehouse_id,
    "status": StockCount.status,
    "version": StockCount.version,
    "createdAt": StockCount.created_at,
    "updatedAt": StockCount.updated_at,
    "postedAt": StockCount.posted_at,
}


def _strip_required_text(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} 不能为空")
    return cleaned


class StockCountCreateRequest(CamelModel):
    """创建盘点单请求模型 (对应 OpenAPI StockCountCreateInput)."""

    warehouse_id: StrictStr = Field(alias="warehouseId", min_length=1, max_length=64)

    @field_validator("warehouse_id")
    @classmethod
    def validate_warehouse_id(cls, value: str) -> str:
        return _strip_required_text(value, "warehouseId")


class StockCountLineInput(CamelModel):
    """实盘录入行请求模型 (对应 OpenAPI StockCountSetLinesInput.lines[])."""

    internal_sku: StrictStr = Field(alias="internalSku", min_length=1, max_length=64)
    batch_id: StrictStr | None = Field(default=None, alias="batchId", min_length=1, max_length=64)
    count_qty: StrictInt = Field(alias="countQty", ge=0)

    @field_validator("internal_sku")
    @classmethod
    def validate_sku(cls, value: str) -> str:
        return _strip_required_text(value, "internalSku")

    @field_validator("batch_id")
    @classmethod
    def validate_batch_id(cls, value: str | None) -> str | None:
        return None if value is None else _strip_required_text(value, "batchId")


class StockCountSetLinesRequest(CamelModel):
    """录入实盘数量请求模型 (对应 OpenAPI StockCountSetLinesInput)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    lines: list[StockCountLineInput]


class StockCountActionRequest(CamelModel):
    """盘点提交与过账请求模型 (对应 OpenAPI ActionInput)."""

    comment: StrictStr | None = Field(default=None)
    reason: StrictStr | None = Field(default=None)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _parse_path_uuid(raw: str, *, message: str) -> UUID:
    try:
        return UUID(raw)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _parse_input_uuid(raw: str, *, field_name: str) -> UUID:
    try:
        return UUID(raw)
    except ValueError as exc:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"{field_name} 必须是合法 UUID",
            details={"field": field_name},
            status_code=422,
        ) from exc


def _assert_not_transit_warehouse(session: Session, warehouse_id: UUID) -> Warehouse | None:
    if warehouse_id == TRANSIT_WAREHOUSE_ID:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "盘点仓库不得指定系统在途仓",
            details={"rule": "KIND_TRANSIT_FORBIDDEN"},
            status_code=422,
        )
    row = session.get(Warehouse, warehouse_id)
    if row is not None and row.kind == "transit":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "盘点仓库不得指定在途类型仓库",
            details={"rule": "KIND_TRANSIT_FORBIDDEN"},
            status_code=422,
        )
    return row


def _require_count_scope(
    scope: WarehouseScope,
    warehouse_id: UUID,
    *,
    for_read: bool,
) -> None:
    if isinstance(scope, AllWarehouses) or warehouse_contains(scope, warehouse_id):
        return
    if for_read:
        raise not_found(message="盘点单不存在")
    raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围")


def _is_pending_submit_approval(row: Approval) -> bool:
    if row.state not in _PENDING_APPROVAL_STATES:
        return False
    resolution = row.resolution
    if isinstance(resolution, Mapping) and "effect" in resolution:
        effect = resolution["effect"]
        return isinstance(effect, Mapping) and effect["action"] == "StockCount.submit"
    return False


def has_pending_submit_approval(session: Session, count_id: UUID) -> bool:
    """判断盘点单是否存在未决的 StockCount.submit 高风险审批."""
    approvals = session.scalars(
        select(Approval).where(
            Approval.target_type == "StockCount",
            Approval.target_id == str(count_id),
            Approval.state.in_(_PENDING_APPROVAL_STATES),
        )
    )
    return any(_is_pending_submit_approval(item) for item in approvals)


def _pending_submit_count_ids(session: Session, count_ids: list[UUID]) -> set[UUID]:
    if not count_ids:
        return set()
    approvals = session.scalars(
        select(Approval).where(
            Approval.target_type == "StockCount",
            Approval.target_id.in_([str(cid) for cid in count_ids]),
            Approval.state.in_(_PENDING_APPROVAL_STATES),
        )
    )
    pending: set[UUID] = set()
    for item in approvals:
        if _is_pending_submit_approval(item):
            pending.add(UUID(item.target_id))
    return pending


def _projected_status(session: Session, row: StockCount) -> str:
    if has_pending_submit_approval(session, row.id):
        return "submitted"
    return row.status


def _load_count_lines(session: Session, count_id: UUID) -> list[StockCountLine]:
    return list(
        session.scalars(
            select(StockCountLine)
            .where(StockCountLine.count_id == count_id)
            .order_by(StockCountLine.line_no.asc())
        )
    )


def _line_dict(line: StockCountLine) -> dict[str, Any]:
    record: dict[str, Any] = {
        "internalSku": line.internal_sku,
        "bookQty": line.book_qty,
    }
    if line.batch_id is not None:
        record["batchId"] = str(line.batch_id)
    if line.count_qty is not None:
        record["countQty"] = line.count_qty
    return record


def stock_count_detail_dict(
    row: StockCount,
    lines: list[StockCountLine],
    projected_status: str,
) -> dict[str, Any]:
    """序列化盘点单详情为严格匹配 OpenAPI StockCountDetail 的 camelCase 字典."""
    return {
        "id": str(row.id),
        "version": row.version,
        "warehouseId": str(row.warehouse_id),
        "status": projected_status,
        "lines": [_line_dict(line) for line in lines],
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def list_stock_counts(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询当前用户仓库数据范围内的盘点单列表."""
    permission_service.require(principal, "stock_reconciliation:read")
    scope = permission_service.warehouse_scope(principal, "StockCount")
    if isinstance(scope, AllWarehouses):
        statement = apply_warehouse_scope(select(StockCount), StockCount.warehouse_id, scope)
    elif len(scope) == 0:
        return {"items": [], "page": page, "pageSize": page_size, "total": 0}
    else:
        statement = apply_warehouse_scope(select(StockCount), StockCount.warehouse_id, scope)

    if q:
        pattern = f"%{q}%"
        has_matching_line = exists().where(
            StockCountLine.count_id == StockCount.id,
            StockCountLine.internal_sku.ilike(pattern),
        )
        filters: list[Any] = [
            StockCount.status.ilike(pattern),
            has_matching_line,
        ]
        if q.strip().casefold() in "submitted":
            # 未决审批期间底层保持 counting, 搜索 submitted 时同步匹配存在未决审批的单据.
            pending_rows = session.scalars(
                select(Approval).where(
                    Approval.target_type == "StockCount",
                    Approval.state.in_(_PENDING_APPROVAL_STATES),
                )
            )
            pending_ids = [
                UUID(item.target_id) for item in pending_rows if _is_pending_submit_approval(item)
            ]
            if pending_ids:
                filters.append(StockCount.id.in_(pending_ids))
        statement = statement.where(or_(*filters))

    if sort is None:
        ordering: tuple[Any, ...] = (StockCount.updated_at.desc(), StockCount.id.desc())
    else:
        descending = sort.startswith("-")
        sort_key = sort[1:] if descending else sort
        if sort_key not in _SORT_COLUMNS:
            raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
        column = _SORT_COLUMNS[sort_key]
        ordering = (
            column.desc() if descending else column.asc(),
            StockCount.id.desc() if descending else StockCount.id.asc(),
        )

    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    if not rows:
        return {"items": [], "page": page, "pageSize": page_size, "total": total}

    count_ids = [row.id for row in rows]
    pending_ids_set = _pending_submit_count_ids(session, count_ids)
    all_lines = list(
        session.scalars(
            select(StockCountLine)
            .where(StockCountLine.count_id.in_(count_ids))
            .order_by(StockCountLine.count_id.asc(), StockCountLine.line_no.asc())
        )
    )
    lines_by_count: dict[UUID, list[StockCountLine]] = {cid: [] for cid in count_ids}
    for line in all_lines:
        lines_by_count[line.count_id].append(line)

    items = [
        stock_count_detail_dict(
            row,
            lines_by_count[row.id],
            "submitted" if row.id in pending_ids_set else row.status,
        )
        for row in rows
    ]
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def get_stock_count(
    session: Session,
    principal: Principal,
    count_id_raw: str,
    *,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询单条盘点单详情, 范围外读返回 404, 存在未决审批时对外状态为 submitted."""
    permission_service.require(principal, "stock_reconciliation:read")
    scope = permission_service.warehouse_scope(principal, "StockCount")
    count_id = _parse_path_uuid(count_id_raw, message="盘点单不存在")
    row = session.get(StockCount, count_id)
    if row is None:
        raise not_found(message="盘点单不存在")
    _require_count_scope(scope, row.warehouse_id, for_read=True)
    lines = _load_count_lines(session, row.id)
    return stock_count_detail_dict(row, lines, _projected_status(session, row))


def create_stock_count(
    session: Session,
    principal: Principal,
    payload: StockCountCreateRequest,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """创建盘点单并快照该仓库所有 on_hand != 0 的账面行 (medium 风险, 24h 可撤销)."""
    permission_service.require(principal, "stock_reconciliation:create")
    scope = permission_service.warehouse_scope(principal, "StockCount")
    warehouse_id = _parse_input_uuid(payload.warehouse_id, field_name="warehouseId")
    wh_row = _assert_not_transit_warehouse(session, warehouse_id)
    _require_count_scope(scope, warehouse_id, for_read=False)
    if wh_row is None:
        raise not_found(message="仓库不存在")

    count_id = uuid4()
    payload_data = payload.model_dump(by_alias=True, mode="json")

    def business_action() -> dict[str, Any]:
        balances = list(
            session.scalars(
                select(StockBalance)
                .where(StockBalance.warehouse_id == warehouse_id, StockBalance.on_hand != 0)
                .order_by(
                    StockBalance.internal_sku.asc(),
                    StockBalance.batch_key.asc(),
                    StockBalance.id.asc(),
                )
            )
        )
        now = datetime.now(UTC)
        row = StockCount(
            id=count_id,
            warehouse_id=warehouse_id,
            status="draft",
            note=None,
            version=1,
            created_by=principal.effective_user_id,
            created_at=now,
            updated_at=now,
            posted_at=None,
        )
        session.add(row)
        line_rows: list[StockCountLine] = []
        for index, bal in enumerate(balances, start=1):
            line_row = StockCountLine(
                id=uuid4(),
                count_id=count_id,
                line_no=index,
                internal_sku=bal.internal_sku,
                batch_id=bal.batch_id,
                book_qty=bal.on_hand,
                count_qty=None,
            )
            line_rows.append(line_row)
            session.add(line_row)
        session.flush()

        # before 仅保留 warehouseId 供 AgentUndo 复核范围, 不含 status/lines 以走 cancel_draft.
        undo_scope_before = {"warehouseId": str(warehouse_id)}
        detail = stock_count_detail_dict(row, line_rows, row.status)
        return {
            **detail,
            **action_audit(before=undo_scope_before, after=detail),
            "undo": {
                "action": "StockCount.cancel_draft",
                "payload": {"permission": "stock_reconciliation:create"},
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="stock_reconciliation:create",
            risk_tier=RiskTier.MEDIUM,
            action="StockCount.create",
            entity="StockCount",
            entity_id=count_id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _parse_line_batch_uuid(raw: str | None, *, internal_sku: str) -> UUID | None:
    if raw is not None:
        try:
            return UUID(raw)
        except ValueError as exc:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "未知盘点行批次",
                details={"rule": "COUNT_LINE_UNKNOWN", "internalSku": internal_sku, "batchId": raw},
                status_code=422,
            ) from exc
    return None


def set_stock_count_lines(
    session: Session,
    principal: Principal,
    count_id_raw: str,
    payload: StockCountSetLinesRequest,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """录入盘点实盘数量 (medium 风险, 24h 可撤销)."""
    permission_service.require(principal, "stock_reconciliation:create")
    scope = permission_service.warehouse_scope(principal, "StockCount")
    count_id = _parse_path_uuid(count_id_raw, message="盘点单不存在")
    row = session.get(StockCount, count_id)
    if row is None:
        raise not_found(message="盘点单不存在")
    _require_count_scope(scope, row.warehouse_id, for_read=False)

    if not payload.lines:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "盘点实盘行不能为空",
            details={"rule": "EMPTY_COUNT"},
            status_code=422,
        )

    payload_data = payload.model_dump(by_alias=True, mode="json")

    def business_action() -> dict[str, Any]:
        stmt = select(StockCount).where(StockCount.id == count_id)
        if session.bind is not None and session.bind.dialect.name != "sqlite":
            stmt = stmt.with_for_update()
        locked = session.scalar(stmt)
        if locked is None:
            raise not_found(message="盘点单不存在")
        if locked.version != payload.expected_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "实体版本已变化",
                details={
                    "expectedVersion": payload.expected_version,
                    "actualVersion": locked.version,
                },
            )
        if locked.status not in {"draft", "counting"} or has_pending_submit_approval(
            session, locked.id
        ):
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "当前盘点单状态不可录入实盘数量",
                status_code=409,
            )

        existing_lines = _load_count_lines(session, locked.id)
        by_key: dict[tuple[str, UUID | None], StockCountLine] = {
            (line.internal_sku, line.batch_id): line for line in existing_lines
        }
        seen_keys: set[tuple[str, UUID | None]] = set()
        updates: list[tuple[StockCountLine, int]] = []
        for item in payload.lines:
            parsed_batch_id = _parse_line_batch_uuid(item.batch_id, internal_sku=item.internal_sku)
            key = (item.internal_sku, parsed_batch_id)
            if key in seen_keys:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "盘点实盘行存在重复 SKU 与批次",
                    details={"rule": "COUNT_LINE_UNKNOWN", "internalSku": item.internal_sku},
                    status_code=422,
                )
            if key not in by_key:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "盘点行不在账面快照中",
                    details={"rule": "COUNT_LINE_UNKNOWN", "internalSku": item.internal_sku},
                    status_code=422,
                )
            seen_keys.add(key)
            updates.append((by_key[key], item.count_qty))

        before_snapshot = {
            "warehouseId": str(locked.warehouse_id),
            "status": locked.status,
            "lines": [
                {
                    "lineId": str(line.id),
                    "countQty": line.count_qty,
                }
                for line in existing_lines
            ],
        }
        now = datetime.now(UTC)
        for target_line, count_qty in updates:
            target_line.count_qty = count_qty
        locked.status = "counting"
        locked.version += 1
        locked.updated_at = now
        session.flush()

        after_view = stock_count_detail_dict(locked, existing_lines, locked.status)
        return {
            **after_view,
            **action_audit(before=before_snapshot, after=after_view),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="stock_reconciliation:create",
            risk_tier=RiskTier.MEDIUM,
            action="StockCount.set_lines",
            entity="StockCount",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _execute_stock_count_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    count_id: UUID,
    *,
    expected_version: int,
) -> dict[str, Any]:
    stmt = select(StockCount).where(StockCount.id == count_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="盘点单不存在")

    scope = permission_service.warehouse_scope(principal, "StockCount")
    _require_count_scope(scope, row.warehouse_id, for_read=False)

    if row.version != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": row.version},
        )
    if row.status != "counting":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅盘点中状态且已录齐实盘的盘点单可提交审批",
            status_code=409,
        )

    lines = _load_count_lines(session, row.id)
    missing_line = next((line for line in lines if line.count_qty is None), None)
    if missing_line is not None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "存在未录入实盘数量的账面行",
            details={"rule": "COUNT_LINE_INCOMPLETE", "internalSku": missing_line.internal_sku},
            status_code=422,
        )

    before = stock_count_detail_dict(row, lines, row.status)
    now = datetime.now(UTC)
    row.status = "approved"
    row.version += 1
    row.updated_at = now
    session.flush()

    after = stock_count_detail_dict(row, lines, row.status)
    return {**after, **action_audit(before=before, after=after)}


def submit_stock_count(
    session: Session,
    principal: Principal,
    count_id_raw: str,
    payload: StockCountActionRequest,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """提交盘点单审批 (high 风险)."""
    permission_service.require(principal, "stock_reconciliation:submit")
    scope = permission_service.warehouse_scope(principal, "StockCount")
    count_id = _parse_path_uuid(count_id_raw, message="盘点单不存在")
    row = session.get(StockCount, count_id)
    if row is None:
        raise not_found(message="盘点单不存在")
    _require_count_scope(scope, row.warehouse_id, for_read=False)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="StockCount.submit",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.status != "counting" or has_pending_submit_approval(session, row.id):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前盘点单状态不可提交审批",
            status_code=409,
        )

    lines = _load_count_lines(session, row.id)
    missing_line = next((line for line in lines if line.count_qty is None), None)
    if missing_line is not None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "存在未录入实盘数量的账面行",
            details={"rule": "COUNT_LINE_INCOMPLETE", "internalSku": missing_line.internal_sku},
            status_code=422,
        )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="stock_reconciliation:submit",
            risk_tier=RiskTier.HIGH,
            action="StockCount.submit",
            entity="StockCount",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_stock_count_submit(
                session,
                principal,
                permission_service,
                row.id,
                expected_version=row.version,
            ),
        ),
    )


def _resolve_surplus_gain_minor(
    session: Session,
    *,
    warehouse_id: UUID,
    internal_sku: str,
    batch_id: UUID | None,
    qty_gain: int,
) -> int:
    """按 08 §15.5 使用该仓该 SKU 当前正结存移动加权计算盘盈入库金额; 无正结存时直接拒绝."""
    batch_key = str(batch_id) if batch_id is not None else ""
    exact = session.scalar(
        select(StockBalance).where(
            StockBalance.warehouse_id == warehouse_id,
            StockBalance.internal_sku == internal_sku,
            StockBalance.batch_key == batch_key,
        )
    )
    if exact is not None and exact.on_hand > 0:
        exact_amount = to_amount_minor(exact.balance_amount_minor)
        if exact_amount > 0:
            return (exact_amount * qty_gain + exact.on_hand // 2) // exact.on_hand

    positive_rows = list(
        session.scalars(
            select(StockBalance).where(
                StockBalance.warehouse_id == warehouse_id,
                StockBalance.internal_sku == internal_sku,
                StockBalance.on_hand > 0,
            )
        )
    )
    sum_qty = sum(item.on_hand for item in positive_rows)
    sum_amount = sum(to_amount_minor(item.balance_amount_minor) for item in positive_rows)
    if sum_qty <= 0 or sum_amount <= 0:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "盘盈入库缺少正结存移动加权成本",
            details={"rule": "COUNT_COST_UNAVAILABLE", "internalSku": internal_sku},
            status_code=422,
        )
    return (sum_amount * qty_gain + sum_qty // 2) // sum_qty


def _execute_stock_count_post(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    count_id: UUID,
) -> dict[str, Any]:
    stmt = select(StockCount).where(StockCount.id == count_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="盘点单不存在")

    scope = permission_service.warehouse_scope(principal, "StockCount")
    _require_count_scope(scope, row.warehouse_id, for_read=False)

    if row.status != "approved" or has_pending_submit_approval(session, row.id):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅已批准状态的盘点单可过账",
            status_code=409,
        )

    lines = _load_count_lines(session, row.id)
    before = stock_count_detail_dict(row, lines, row.status)
    now = datetime.now(UTC)

    for line in lines:
        if line.count_qty is None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "存在未录入实盘数量的账面行",
                details={"rule": "COUNT_LINE_INCOMPLETE", "internalSku": line.internal_sku},
                status_code=422,
            )
        diff = line.count_qty - line.book_qty
        if diff == 0:
            continue
        if diff > 0:
            gain_minor = _resolve_surplus_gain_minor(
                session,
                warehouse_id=row.warehouse_id,
                internal_sku=line.internal_sku,
                batch_id=line.batch_id,
                qty_gain=diff,
            )
            post_stock_movement(
                session,
                warehouse_id=row.warehouse_id,
                internal_sku=line.internal_sku,
                batch_id=line.batch_id,
                qty_delta=diff,
                value_delta_minor=gain_minor,
                source_type="stock_count",
                source_id=row.id,
                posted_at=now,
                currency="CNY",
                is_sellable=True,
            )
        else:
            post_stock_movement(
                session,
                warehouse_id=row.warehouse_id,
                internal_sku=line.internal_sku,
                batch_id=line.batch_id,
                qty_delta=diff,
                value_delta_minor=None,
                source_type="stock_count",
                source_id=row.id,
                posted_at=now,
                currency="CNY",
                is_sellable=True,
            )

    row.status = "posted"
    row.posted_at = now
    row.updated_at = now
    row.version += 1
    session.flush()

    session.add(
        EntityEvent(
            id=uuid4(),
            event_type="inventory.valuation.posted",
            entity_type="StockCount",
            entity_id=str(row.id),
            action_id="StockCount.post",
            payload_json={
                "warehouseId": str(row.warehouse_id),
                "countId": str(row.id),
                "postedAt": now.isoformat(),
                "lineCount": len(lines),
            },
            created_at=now,
        )
    )
    session.flush()

    after = stock_count_detail_dict(row, lines, row.status)
    return {**after, **action_audit(before=before, after=after)}


def post_stock_count(
    session: Session,
    principal: Principal,
    count_id_raw: str,
    payload: StockCountActionRequest,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """盘点批准后过账 (critical 风险, 仅真人可执行)."""
    permission_service.require(principal, "stock_reconciliation:write")
    scope = permission_service.warehouse_scope(principal, "StockCount")
    count_id = _parse_path_uuid(count_id_raw, message="盘点单不存在")
    row = session.get(StockCount, count_id)
    if row is None:
        raise not_found(message="盘点单不存在")
    _require_count_scope(scope, row.warehouse_id, for_read=False)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="stock_reconciliation:write",
            risk_tier=RiskTier.CRITICAL,
            action="StockCount.post",
            entity="StockCount",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_stock_count_post(
                session,
                principal,
                permission_service,
                row.id,
            ),
        ),
    )


def stock_count_version(session: Session, entity_id: str) -> int:
    """供高风险审批绑定与校验的当前盘点单版本号读取."""
    row = session.get(StockCount, UUID(entity_id))
    if row is None:
        raise not_found(message="盘点单不存在")
    return row.version


def apply_stock_count_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 StockCount.submit."""
    return _execute_stock_count_submit(
        session,
        principal,
        permission_service,
        UUID(effect["entityId"]),
        expected_version=int(effect["boundVersion"]),
    )


register_effect("StockCount.submit", apply_stock_count_submit, stock_count_version)

__all__ = [
    "StockCountActionRequest",
    "StockCountCreateRequest",
    "StockCountLineInput",
    "StockCountSetLinesRequest",
    "apply_stock_count_submit",
    "create_stock_count",
    "get_stock_count",
    "has_pending_submit_approval",
    "list_stock_counts",
    "post_stock_count",
    "set_stock_count_lines",
    "stock_count_detail_dict",
    "stock_count_version",
    "submit_stock_count",
]
