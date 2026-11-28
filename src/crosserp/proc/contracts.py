"""采购合同领域服务及请求模型。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr, field_validator
from sqlalchemy import String, func, select
from sqlalchemy import cast as sa_cast
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.db.schema import (
    Approval,
    EntityVersion,
    FileObject,
    PurchaseContract,
    Supplier,
)
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

_PENDING_APPROVAL_STATES = ("pending", "awaiting_initiator")

_CONTRACT_SORT_COLUMNS: dict[str, Any] = {
    "id": PurchaseContract.id,
    "supplierId": PurchaseContract.supplier_id,
    "title": PurchaseContract.title,
    "status": PurchaseContract.status,
    "validFrom": PurchaseContract.valid_from,
    "validTo": PurchaseContract.valid_to,
    "version": PurchaseContract.version,
    "updatedAt": PurchaseContract.updated_at,
}


def _strip_non_empty(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} 不能为空")
    return stripped


def _strip_optional_non_empty(value: str | None, field_name: str) -> str | None:
    return None if value is None else _strip_non_empty(value, field_name)


class PurchaseContractCreateInput(CamelModel):
    """新建采购合同草稿请求模型 (对应 OpenAPI PurchaseContractCreateInput)."""

    supplier_id: StrictStr = Field(alias="supplierId", min_length=1, max_length=64)
    title: StrictStr = Field(min_length=1, max_length=255)
    valid_from: date = Field(alias="validFrom")
    valid_to: date = Field(alias="validTo")
    file_id: StrictStr | None = Field(default=None, alias="fileId", min_length=1, max_length=64)

    @field_validator("supplier_id")
    @classmethod
    def validate_supplier_id(cls, value: str) -> str:
        return _strip_non_empty(value, "supplierId")

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str) -> str:
        return _strip_non_empty(value, "title")

    @field_validator("valid_from", "valid_to", mode="before")
    @classmethod
    def validate_calendar_date(cls, value: Any) -> Any:
        if isinstance(value, (bool, int, datetime)):
            raise ValueError("日期必须是有效的日历日")
        return value

    @field_validator("file_id")
    @classmethod
    def validate_file_id(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "fileId")


class PurchaseContractSubmitInput(CamelModel):
    """采购合同提交审批请求模型 (带乐观锁 expectedVersion)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    comment: StrictStr | None = Field(default=None)
    reason: StrictStr | None = Field(default=None)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _check_proc_scopes(
    principal: Principal, permission_service: PermissionService, entity: str
) -> None:
    """触发店铺与仓库范围校验, 确保存在未实现维度时立即拒绝 403 SCOPE_DIMENSION_UNIMPLEMENTED."""
    permission_service.store_scope(principal, entity)
    permission_service.warehouse_scope(principal, entity)


def _provenance(principal: Principal, action_id: str) -> dict[str, Any]:
    return {
        "actionId": action_id,
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": None if principal.user_id is None else str(principal.user_id),
        "onBehalfOf": None if principal.on_behalf_of is None else str(principal.on_behalf_of),
    }


def _parse_uuid(raw_id: str, *, message: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message=message) from exc


def purchase_contract_detail_dict(row: PurchaseContract) -> dict[str, Any]:
    """序列化采购合同详情 (严格匹配 OpenAPI PurchaseContractDetail)."""
    record: dict[str, Any] = {
        "id": str(row.id),
        "version": int(row.version),
        "supplierId": str(row.supplier_id),
        "title": row.title,
        "status": row.status,
        "validFrom": row.valid_from.isoformat(),
        "validTo": row.valid_to.isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }
    if row.file_id is not None:
        record["fileId"] = str(row.file_id)
    return record


def _ensure_baseline_entity_version(
    session: Session,
    *,
    entity_id: UUID,
    version: int,
    changed_at: datetime,
    after_json: dict[str, Any],
) -> None:
    existing = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == "PurchaseContract",
            EntityVersion.entity_id == str(entity_id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="PurchaseContract",
                entity_id=str(entity_id),
                version=int(version),
                changed_at=changed_at,
                actor_type="human",
                actor_id=None,
                on_behalf_of=None,
                delegation_id=None,
                run_id=None,
                is_subagent=False,
                channel="system",
                action_id="PurchaseContract.create",
                before_json=None,
                after_json=after_json,
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _has_pending_submit_approval(session: Session, contract_id: UUID) -> bool:
    pending_id = session.scalar(
        select(Approval.id).where(
            Approval.target_type == "PurchaseContract",
            Approval.target_id == str(contract_id),
            Approval.state.in_(_PENDING_APPROVAL_STATES),
        )
    )
    return pending_id is not None


def _resolve_ordering(sort: str | None) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return (PurchaseContract.updated_at.desc(), PurchaseContract.id.asc())
    descending = sort.startswith("-")
    key = sort[1:] if descending else sort
    if key not in _CONTRACT_SORT_COLUMNS:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    column = _CONTRACT_SORT_COLUMNS[key]
    return (
        column.desc() if descending else column.asc(),
        PurchaseContract.id.desc() if descending else PurchaseContract.id.asc(),
    )


def list_purchase_contracts(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询采购合同列表."""
    permission_service.require(principal, "contract:read")
    _check_proc_scopes(principal, permission_service, "PurchaseContract")

    statement = select(PurchaseContract)
    if q:
        needle = f"%{q.casefold()}%"
        statement = statement.where(
            func.lower(PurchaseContract.title).like(needle)
            | func.lower(PurchaseContract.status).like(needle)
            | func.lower(sa_cast(PurchaseContract.__table__.c.supplier_id, String(36))).like(needle)
            | func.lower(sa_cast(PurchaseContract.__table__.c.id, String(36))).like(needle)
        )

    ordering = _resolve_ordering(sort)
    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    return {
        "items": [purchase_contract_detail_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def get_purchase_contract(
    session: Session,
    principal: Principal,
    contract_id_raw: str,
    *,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询单个采购合同详情."""
    permission_service.require(principal, "contract:read")
    _check_proc_scopes(principal, permission_service, "PurchaseContract")

    contract_id = _parse_uuid(contract_id_raw, message="采购合同不存在")
    row = session.get(PurchaseContract, contract_id)
    if row is None:
        raise not_found(message="采购合同不存在")
    return purchase_contract_detail_dict(row)


def create_purchase_contract(
    session: Session,
    principal: Principal,
    payload: PurchaseContractCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建采购合同草稿 (medium 风险, 24h 可撤销删除草稿)."""
    permission_service.require(principal, "contract:create")
    _check_proc_scopes(principal, permission_service, "PurchaseContract")

    supplier_id = _parse_uuid(payload.supplier_id, message="供应商不存在")
    supplier_row = session.get(Supplier, supplier_id)
    if supplier_row is None:
        raise not_found(message="供应商不存在")
    if supplier_row.status == "blocked":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "已停用的供应商不可新建采购合同",
            status_code=422,
        )
    if payload.valid_to < payload.valid_from:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "合同结束日期不能早于开始日期",
            status_code=422,
        )

    file_uuid = (
        None
        if payload.file_id is None
        else _parse_uuid(payload.file_id, message="合同附件文件不存在")
    )
    if file_uuid is not None and session.get(FileObject, file_uuid) is None:
        raise not_found(message="合同附件文件不存在")

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="PurchaseContract.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    contract_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = PurchaseContract(
            id=contract_id,
            supplier_id=supplier_id,
            title=payload.title,
            status="draft",
            valid_from=payload.valid_from,
            valid_to=payload.valid_to,
            file_id=file_uuid,
            provenance_json=_provenance(principal, "PurchaseContract.create"),
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        detail = purchase_contract_detail_dict(row)
        return {
            **detail,
            **action_audit(before={}, after=detail),
            "undo": {
                "action": "PurchaseContract.cancel_draft",
                "payload": {"permission": "contract:create"},
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="contract:create",
            risk_tier=RiskTier.MEDIUM,
            action="PurchaseContract.create",
            entity="PurchaseContract",
            entity_id=contract_id,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _execute_purchase_contract_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    contract_id: UUID,
    *,
    expected_version: int,
) -> dict[str, Any]:
    permission_service.require(principal, "contract:submit")
    _check_proc_scopes(principal, permission_service, "PurchaseContract")

    stmt = select(PurchaseContract).where(PurchaseContract.id == contract_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="采购合同不存在")
    if row.version != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": row.version},
        )
    if row.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅草稿状态的采购合同可提交审批",
            status_code=409,
        )

    before = purchase_contract_detail_dict(row)
    row.status = "active"
    row.version += 1
    row.updated_at = datetime.now(UTC)
    session.flush()
    after = purchase_contract_detail_dict(row)
    return {**after, **action_audit(before=before, after=after)}


def submit_purchase_contract(
    session: Session,
    principal: Principal,
    contract_id_raw: str,
    payload: PurchaseContractSubmitInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """提交采购合同审批 (high 风险: 审批生效前保持 draft 与原版本不变)."""
    permission_service.require(principal, "contract:submit")
    _check_proc_scopes(principal, permission_service, "PurchaseContract")

    contract_id = _parse_uuid(contract_id_raw, message="采购合同不存在")
    stmt = select(PurchaseContract).where(PurchaseContract.id == contract_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="采购合同不存在")

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="PurchaseContract.submit",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.status != "draft" or _has_pending_submit_approval(session, row.id):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前采购合同状态不可提交审批",
            status_code=409,
        )
    if row.version != payload.expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": payload.expected_version, "actualVersion": row.version},
        )
    _ensure_baseline_entity_version(
        session,
        entity_id=row.id,
        version=row.version,
        changed_at=row.created_at,
        after_json=purchase_contract_detail_dict(row),
    )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="contract:submit",
            risk_tier=RiskTier.HIGH,
            action="PurchaseContract.submit",
            entity="PurchaseContract",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_purchase_contract_submit(
                session,
                principal,
                permission_service,
                row.id,
                expected_version=payload.expected_version,
            ),
        ),
    )


def purchase_contract_version(session: Session, entity_id: str) -> int:
    """高风险审批绑定与执行时的采购合同版本号读取."""
    row = session.get(PurchaseContract, UUID(entity_id))
    if row is None:
        raise not_found(message="采购合同不存在")
    return int(row.version)


def apply_purchase_contract_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 PurchaseContract.submit."""
    return _execute_purchase_contract_submit(
        session,
        principal,
        permission_service,
        UUID(str(effect["entityId"])),
        expected_version=int(effect["boundVersion"]),
    )


register_effect(
    "PurchaseContract.submit",
    apply_purchase_contract_submit,
    purchase_contract_version,
)

__all__ = [
    "PurchaseContractCreateInput",
    "PurchaseContractSubmitInput",
    "apply_purchase_contract_submit",
    "create_purchase_contract",
    "get_purchase_contract",
    "list_purchase_contracts",
    "purchase_contract_detail_dict",
    "purchase_contract_version",
    "submit_purchase_contract",
]
