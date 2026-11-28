"""供应商主数据与采购下拉数据领域服务及请求模型。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr, field_validator
from sqlalchemy import String, func, literal, select
from sqlalchemy import cast as sa_cast
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.db.schema import (
    ActionExecution,
    Approval,
    EntityVersion,
    Sku,
    Supplier,
    Warehouse,
)
from crosserp.iam.scope import apply_store_scope, apply_warehouse_scope
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import (
    caller_scope,
    current_http_scope,
    find_action_replay,
    scope_hash,
)
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

SUPPLIER_ACTIVE_STATUSES = frozenset({"active", "blocked"})
_PENDING_APPROVAL_STATES = ("pending", "awaiting_initiator")

_LOOKUP_SORT_COLUMNS = frozenset({"kind", "id", "label", "value"})
_SUPPLIER_SORT_FIELDS = frozenset({"id", "name", "currency", "status", "version", "updatedAt"})


def _strip_non_empty(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} 不能为空")
    return stripped


def _strip_optional_non_empty(value: str | None, field_name: str) -> str | None:
    return None if value is None else _strip_non_empty(value, field_name)


def _clean_aliases(value: list[str]) -> list[str]:
    cleaned: list[str] = []
    for item in value:
        stripped = item.strip()
        if not stripped or len(stripped) > 128:
            raise ValueError("aliases 每项必须为 1..128 个非空白字符")
        cleaned.append(stripped)
    return cleaned


class SupplierCreateInput(CamelModel):
    """新建供应商请求模型 (对应 OpenAPI SupplierCreateInput)。"""

    name: StrictStr = Field(min_length=1, max_length=255)
    currency: StrictStr = Field(pattern=r"^[A-Z]{3}$")
    tax_id: StrictStr | None = Field(default=None, alias="taxId", min_length=1, max_length=64)
    bank_account: StrictStr | None = Field(
        default=None, alias="bankAccount", min_length=1, max_length=64
    )
    aliases: list[StrictStr] = Field(default_factory=list, max_length=20)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _strip_non_empty(value, "name")

    @field_validator("tax_id")
    @classmethod
    def validate_tax_id(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "taxId")

    @field_validator("bank_account")
    @classmethod
    def validate_bank_account(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "bankAccount")

    @field_validator("aliases")
    @classmethod
    def validate_aliases(cls, value: list[str]) -> list[str]:
        return _clean_aliases(value)


class SupplierUpdateInput(CamelModel):
    """修改供应商请求模型 (对应 OpenAPI SupplierUpdateInput)。"""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    name: StrictStr | None = Field(default=None, min_length=1, max_length=255)
    currency: StrictStr | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    tax_id: StrictStr | None = Field(default=None, alias="taxId", min_length=1, max_length=64)
    bank_account: StrictStr | None = Field(
        default=None, alias="bankAccount", min_length=1, max_length=64
    )
    aliases: list[StrictStr] | None = Field(default=None, max_length=20)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "name")

    @field_validator("tax_id")
    @classmethod
    def validate_tax_id(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "taxId")

    @field_validator("bank_account")
    @classmethod
    def validate_bank_account(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "bankAccount")

    @field_validator("aliases")
    @classmethod
    def validate_aliases(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else _clean_aliases(value)


class SupplierStatusVersionItem(CamelModel):
    """批量修改供应商状态的逐条乐观锁版本条目。"""

    id: StrictStr = Field(min_length=1, max_length=64)
    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)


class SupplierStatusInput(CamelModel):
    """批量启用或停用供应商请求模型 (对应 OpenAPI SupplierStatusInput)。"""

    ids: list[StrictStr] = Field(min_length=1, max_length=200)
    status: Literal["active", "blocked"]
    versions: list[SupplierStatusVersionItem] = Field(min_length=1, max_length=200)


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


def _parse_supplier_id(raw_id: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message="供应商不存在") from exc


def _mask_sensitive(value: str) -> str:
    """无写权限时仅保留末四位掩码, 不超过 4 位则全掩码."""
    if len(value) > 4:
        return ("*" * (len(value) - 4)) + value[-4:]
    return "****"


def _can_read_sensitive(principal: Principal, permission_service: PermissionService) -> bool:
    return "supplier:write" in permission_service.current_permissions(principal)


def supplier_detail_dict(
    row: Supplier,
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """序列化已落表供应商详情, 对敏感字段执行脱敏并统一经过字段权限策略."""
    can_read_plain = _can_read_sensitive(principal, permission_service)
    record: dict[str, Any] = {
        "id": str(row.id),
        "version": int(row.version),
        "name": row.name,
        "currency": row.currency,
        "status": row.status,
        "aliases": list(row.aliases_json),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }
    if row.tax_id is not None:
        record["taxId"] = row.tax_id if can_read_plain else _mask_sensitive(row.tax_id)
    if row.bank_account is not None:
        record["bankAccount"] = (
            row.bank_account if can_read_plain else _mask_sensitive(row.bank_account)
        )
    return permission_service.serialize(principal, record, {})


def _supplier_draft_dict(
    approval: Approval,
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """将本人发起的未决 Supplier.create 审批投影为 draft 状态视图。"""
    assert approval.resolution is not None
    effect = approval.resolution["effect"]
    effect_payload = effect["payload"]
    can_read_plain = _can_read_sensitive(principal, permission_service)
    aliases_raw = (
        effect_payload["aliases"]
        if "aliases" in effect_payload and effect_payload["aliases"] is not None
        else []
    )
    record: dict[str, Any] = {
        "id": str(effect["entityId"]),
        "version": 0,
        "name": str(effect_payload["name"]),
        "currency": str(effect_payload["currency"]),
        "status": "draft",
        "aliases": [str(item) for item in aliases_raw],
        "updatedAt": approval.requested_at.astimezone(UTC).isoformat(),
    }
    if "taxId" in effect_payload and effect_payload["taxId"] is not None:
        raw_tax = str(effect_payload["taxId"])
        record["taxId"] = raw_tax if can_read_plain else _mask_sensitive(raw_tax)
    if "bankAccount" in effect_payload and effect_payload["bankAccount"] is not None:
        raw_bank = str(effect_payload["bankAccount"])
        record["bankAccount"] = raw_bank if can_read_plain else _mask_sensitive(raw_bank)
    return permission_service.serialize(principal, record, {})


def _supplier_audit_snapshot(row: Supplier, *, include_sensitive_bank: bool) -> dict[str, Any]:
    """构造写入 action_audit 的供应商脱敏快照, 银行账户变更附加 sensitiveFields 标记."""
    snapshot: dict[str, Any] = {
        "id": str(row.id),
        "version": int(row.version),
        "name": row.name,
        "currency": row.currency,
        "status": row.status,
        "aliases": list(row.aliases_json),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }
    if row.tax_id is not None:
        snapshot["taxId"] = _mask_sensitive(row.tax_id)
    if row.bank_account is not None:
        snapshot["bankAccount"] = _mask_sensitive(row.bank_account)
    if include_sensitive_bank:
        snapshot["sensitiveFields"] = ["bankAccount"]
    return snapshot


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
            EntityVersion.entity_type == "Supplier",
            EntityVersion.entity_id == str(entity_id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="Supplier",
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
                action_id="Supplier.create",
                before_json=None,
                after_json=after_json,
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _pending_own_create_approvals(session: Session, principal: Principal) -> list[Approval]:
    """仅返回当前调用人本人发起、尚未生效的 Supplier.create 待审记录."""
    caller_id = principal.effective_user_id
    if caller_id is None:
        return []
    caller_str = str(caller_id)
    rows = list(
        session.scalars(
            select(Approval).where(
                Approval.target_type == "Supplier",
                Approval.requested_by == caller_str,
                Approval.state.in_(_PENDING_APPROVAL_STATES),
            )
        )
    )
    matched: list[Approval] = []
    for approval in rows:
        if approval.resolution is None or "effect" not in approval.resolution:
            continue
        effect = approval.resolution["effect"]
        if effect["action"] == "Supplier.create" and effect["executed"] is not True:
            matched.append(approval)
    return matched


def _matches_supplier_query(item: dict[str, Any], needle: str) -> bool:
    lowered = needle.casefold()
    if lowered in str(item["name"]).casefold():
        return True
    if lowered in str(item["currency"]).casefold():
        return True
    if lowered in str(item["status"]).casefold():
        return True
    if "aliases" in item:
        for alias in item["aliases"]:
            if lowered in str(alias).casefold():
                return True
    return False


def _supplier_sort_key(item: dict[str, Any], field: str) -> tuple[Any, str]:
    if field == "version":
        return (int(item["version"]), str(item["id"]))
    return (str(item[field]).casefold(), str(item["id"]))


def _normalize_lookup_row(item: dict[str, Any]) -> dict[str, Any]:
    if item["kind"] in {"supplier", "warehouse"}:
        canonical_id = str(UUID(str(item["id"])))
        item["id"] = canonical_id
        item["value"] = canonical_id
    return item


def list_procurement_lookups(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询采购下拉选项, 聚合生效供应商、范围内实体仓及范围内有效内部 SKU."""
    permission_service.require(principal, "purchase_order:read")
    s_scope = permission_service.store_scope(principal, "ProcurementLookup")
    w_scope = permission_service.warehouse_scope(principal, "ProcurementLookup")

    supplier_rows = select(
        literal("supplier").label("kind"),
        sa_cast(Supplier.__table__.c.id, String(36)).label("id"),
        Supplier.__table__.c.name.label("label"),
        sa_cast(Supplier.__table__.c.id, String(36)).label("value"),
    ).where(Supplier.status == "active")

    scoped_warehouse = apply_warehouse_scope(
        select(Warehouse).where(Warehouse.status == "active", Warehouse.kind != "transit"),
        Warehouse.id,
        w_scope,
    ).subquery("scoped_proc_warehouse")
    warehouse_rows = select(
        literal("warehouse").label("kind"),
        sa_cast(scoped_warehouse.c.id, String(36)).label("id"),
        scoped_warehouse.c.name.label("label"),
        sa_cast(scoped_warehouse.c.id, String(36)).label("value"),
    )

    scoped_sku = apply_store_scope(
        select(Sku).where(Sku.active.is_(True)),
        Sku.store_id,
        s_scope,
    ).subquery("scoped_proc_sku")
    sku_rows = select(
        literal("sku").label("kind"),
        scoped_sku.c.internal_sku.label("id"),
        func.coalesce(func.min(scoped_sku.c.title), scoped_sku.c.internal_sku).label("label"),
        scoped_sku.c.internal_sku.label("value"),
    ).group_by(scoped_sku.c.internal_sku)

    lookup_rows = supplier_rows.union_all(warehouse_rows, sku_rows).subquery("proc_lookups")
    statement = select(lookup_rows)
    if q:
        pattern = f"%{q}%"
        statement = statement.where(
            lookup_rows.c.kind.like(pattern)
            | lookup_rows.c.label.like(pattern)
            | lookup_rows.c.value.like(pattern)
        )

    if sort is not None and sort != "":
        descending = sort.startswith("-")
        key = sort[1:] if descending else sort
        if key not in _LOOKUP_SORT_COLUMNS:
            raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
        sort_col = lookup_rows.c[key]
        statement = statement.order_by(
            sort_col.desc() if descending else sort_col.asc(),
            lookup_rows.c.id.desc() if descending else lookup_rows.c.id.asc(),
        )
    else:
        statement = statement.order_by(
            lookup_rows.c.kind.asc(),
            lookup_rows.c.label.asc(),
            lookup_rows.c.id.asc(),
        )

    total_scalar = session.scalar(
        select(func.count()).select_from(statement.order_by(None).subquery())
    )
    total = 0 if total_scalar is None else int(total_scalar)
    rows = (
        session.execute(statement.offset((page - 1) * page_size).limit(page_size)).mappings().all()
    )
    return {
        "items": [_normalize_lookup_row(dict(row)) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def list_suppliers(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询供应商列表, 包含当前调用人自己未决创建审批投影的 draft 记录."""
    permission_service.require(principal, "supplier:read")
    _check_proc_scopes(principal, permission_service, "Supplier")

    sort_field = "name"
    descending = False
    if sort is not None and sort != "":
        descending = sort.startswith("-")
        sort_field = sort[1:] if descending else sort
        if sort_field not in _SUPPLIER_SORT_FIELDS:
            raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)

    persisted_rows = list(session.scalars(select(Supplier)))
    persisted_ids = {str(row.id) for row in persisted_rows}
    items = [supplier_detail_dict(row, principal, permission_service) for row in persisted_rows]

    for approval in _pending_own_create_approvals(session, principal):
        draft_item = _supplier_draft_dict(approval, principal, permission_service)
        if draft_item["id"] not in persisted_ids:
            items.append(draft_item)

    if q:
        items = [item for item in items if _matches_supplier_query(item, q)]

    items.sort(key=lambda item: _supplier_sort_key(item, sort_field), reverse=descending)
    total = len(items)
    start = (page - 1) * page_size
    return {
        "items": items[start : start + page_size],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def get_supplier(
    session: Session,
    principal: Principal,
    supplier_id_raw: str,
    *,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """读取单个供应商详情; 未生效创建的草稿仅发起人本人可见, 其余用户返回 404."""
    permission_service.require(principal, "supplier:read")
    _check_proc_scopes(principal, permission_service, "Supplier")

    supplier_id = _parse_supplier_id(supplier_id_raw)
    row = session.get(Supplier, supplier_id)
    if row is not None:
        return supplier_detail_dict(row, principal, permission_service)

    target_id = str(supplier_id)
    for approval in _pending_own_create_approvals(session, principal):
        assert approval.resolution is not None
        if str(approval.resolution["effect"]["entityId"]) == target_id:
            return _supplier_draft_dict(approval, principal, permission_service)

    raise not_found(message="供应商不存在")


def _execute_supplier_create(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    *,
    supplier_id: UUID,
    payload: SupplierCreateInput,
) -> dict[str, Any]:
    now = datetime.now(UTC)
    row = Supplier(
        id=supplier_id,
        name=payload.name,
        currency=payload.currency,
        status="active",
        tax_id=payload.tax_id,
        bank_account=payload.bank_account,
        aliases_json=list(payload.aliases),
        provenance_json=_provenance(principal, "Supplier.create"),
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    detail = supplier_detail_dict(row, principal, permission_service)
    after_audit = _supplier_audit_snapshot(
        row, include_sensitive_bank=payload.bank_account is not None
    )
    return {
        **detail,
        **action_audit(before=None, after=after_audit),
    }


def create_supplier(
    session: Session,
    principal: Principal,
    payload: SupplierCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建供应商 (high 风险: 待审期间零落库且草稿仅发起人可见)."""
    permission_service.require(principal, "supplier:create")
    _check_proc_scopes(principal, permission_service, "Supplier")

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Supplier.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    new_id = uuid4()

    def business_action() -> dict[str, Any]:
        return _execute_supplier_create(
            session,
            principal,
            permission_service,
            supplier_id=new_id,
            payload=payload,
        )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="supplier:create",
            risk_tier=RiskTier.HIGH,
            action="Supplier.create",
            entity="Supplier",
            entity_id=new_id,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _execute_supplier_update(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    *,
    row: Supplier,
    payload: SupplierUpdateInput,
    payload_data: dict[str, Any],
) -> dict[str, Any]:
    before_audit = _supplier_audit_snapshot(row, include_sensitive_bank=False)
    if "name" in payload_data and payload.name is not None:
        row.name = payload.name
    if "currency" in payload_data and payload.currency is not None:
        row.currency = payload.currency
    if "taxId" in payload_data:
        row.tax_id = payload.tax_id
    if "bankAccount" in payload_data:
        row.bank_account = payload.bank_account
    if "aliases" in payload_data and payload.aliases is not None:
        row.aliases_json = list(payload.aliases)
        flag_modified(row, "aliases_json")
    row.version += 1
    row.updated_at = datetime.now(UTC)
    session.flush()
    detail = supplier_detail_dict(row, principal, permission_service)
    bank_touched = "bankAccount" in payload_data
    after_audit = _supplier_audit_snapshot(row, include_sensitive_bank=bank_touched)
    return {
        **detail,
        **action_audit(before=before_audit, after=after_audit),
    }


def update_supplier(
    session: Session,
    principal: Principal,
    supplier_id_raw: str,
    payload: SupplierUpdateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """修改供应商档案 (high 风险: 审批生效前原值与版本保持不变)."""
    permission_service.require(principal, "supplier:write")
    _check_proc_scopes(principal, permission_service, "Supplier")

    supplier_id = _parse_supplier_id(supplier_id_raw)
    stmt = select(Supplier).where(Supplier.id == supplier_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="供应商不存在")

    changed_fields = payload.model_fields_set - {"expected_version"}
    if "name" in changed_fields and payload.name is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "name 不能为空", status_code=422)
    if "currency" in changed_fields and payload.currency is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "currency 不能为空", status_code=422)
    if "aliases" in changed_fields and payload.aliases is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "aliases 不能为空", status_code=422)

    non_null_values = (
        payload.name,
        payload.currency,
        payload.tax_id,
        payload.bank_account,
        payload.aliases,
    )
    if not changed_fields or all(val is None for val in non_null_values):
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "除 expectedVersion 外至少需要修改一个非空字段",
            details={"rule": "EMPTY_UPDATE"},
            status_code=422,
        )

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Supplier.update",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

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
        after_json=_supplier_audit_snapshot(row, include_sensitive_bank=False),
    )

    def business_action() -> dict[str, Any]:
        return _execute_supplier_update(
            session,
            principal,
            permission_service,
            row=row,
            payload=payload,
            payload_data=payload_data,
        )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="supplier:write",
            risk_tier=RiskTier.HIGH,
            action="Supplier.update",
            entity="Supplier",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def batch_status_suppliers(
    session: Session,
    principal: Principal,
    payload: SupplierStatusInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """在同一事务内批量启用或停用供应商 (medium 风险, 支持 24h 撤销)."""
    permission_service.require(principal, "supplier:write")
    _check_proc_scopes(principal, permission_service, "Supplier")

    if payload.status not in SUPPLIER_ACTIVE_STATUSES:
        raise APIError(ErrorCode.VALIDATION_FAILED, "供应商状态无效", status_code=422)

    id_set = set(payload.ids)
    version_id_set = {item.id for item in payload.versions}
    if (
        len(id_set) != len(payload.ids)
        or len(version_id_set) != len(payload.versions)
        or id_set != version_id_set
    ):
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "ids 与 versions 必须一一对应且不能重复",
            status_code=422,
        )

    parsed_ids = [_parse_supplier_id(raw_id) for raw_id in payload.ids]
    expected_versions = {
        _parse_supplier_id(item.id): item.expected_version for item in payload.versions
    }

    stmt = select(Supplier).where(Supplier.id.in_(parsed_ids))
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    rows = list(session.scalars(stmt))
    rows_by_id = {row.id: row for row in rows}
    for supplier_id in parsed_ids:
        if supplier_id not in rows_by_id:
            raise not_found(message="供应商不存在")
        if rows_by_id[supplier_id].status == "draft":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "未生效的草稿供应商不可批量修改状态",
                status_code=409,
            )

    batch_payload = payload.model_dump(by_alias=True, mode="json")
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=batch_payload,
            action="Supplier.status",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    for supplier_id in parsed_ids:
        row = rows_by_id[supplier_id]
        expected_version = expected_versions[supplier_id]
        if row.version != expected_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "实体版本已变化",
                details={"expectedVersion": expected_version, "actualVersion": row.version},
            )
        _ensure_baseline_entity_version(
            session,
            entity_id=row.id,
            version=row.version,
            changed_at=row.created_at,
            after_json=_supplier_audit_snapshot(row, include_sensitive_bank=False),
        )

    dispatcher = _dispatcher(session, permission_service)
    items: list[dict[str, Any]] = []
    for index, supplier_id in enumerate(parsed_ids):
        row = rows_by_id[supplier_id]
        expected_version = expected_versions[supplier_id]

        def business_action(
            target_row: Supplier = row,
            target_status: str = payload.status,
        ) -> dict[str, Any]:
            prev_status = target_row.status
            prev_version = int(target_row.version)
            before = {
                **_supplier_audit_snapshot(target_row, include_sensitive_bank=False),
                "status": prev_status,
                "version": prev_version,
            }
            target_row.status = target_status
            target_row.version = prev_version + 1
            target_row.updated_at = datetime.now(UTC)
            session.flush()
            detail = supplier_detail_dict(target_row, principal, permission_service)
            after = _supplier_audit_snapshot(target_row, include_sensitive_bank=False)
            return {
                **detail,
                **action_audit(before=before, after=after),
            }

        item_key = idempotency_key if index == 0 else None
        item = cast(
            dict[str, Any],
            dispatcher.dispatch(
                principal=principal,
                permission="supplier:write",
                risk_tier=RiskTier.MEDIUM,
                action="Supplier.status",
                entity="Supplier",
                entity_id=row.id,
                payload=batch_payload,
                expected_version=expected_version,
                idempotency_key=item_key,
                request_id=request_id,
                tool_call_id=tool_call_id,
                business_action=business_action,
            ),
        )
        items.append(item)

    result = {
        "id": str(items[0]["id"]),
        "status": payload.status,
        "version": items[0]["version"],
        "updated": len(items),
        "items": items,
    }
    if idempotency_key:
        identity = caller_scope(principal)
        http = current_http_scope("Supplier.status")
        execution = session.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_scope_hash
                == scope_hash(
                    caller_identity=identity.caller_identity,
                    method=http.method,
                    route_template=http.route_template,
                    key=idempotency_key,
                )
            )
        )
        if execution is not None:
            execution.result_json = result
            session.flush()
    return result


def supplier_version(session: Session, entity_id: str) -> int:
    """高风险审批绑定与执行时的供应商当前版本号读取 (未落表返回 0)。"""
    row = session.get(Supplier, UUID(entity_id))
    if row is None:
        return 0
    return int(row.version)


def apply_supplier_create(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 Supplier.create。"""
    permission_service.require(principal, "supplier:create")
    payload = SupplierCreateInput.model_validate(effect["payload"])
    supplier_id = UUID(str(effect["entityId"]))
    if session.get(Supplier, supplier_id) is not None:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "供应商已存在",
            details={"expectedVersion": effect["boundVersion"], "actualVersion": 1},
        )
    return _execute_supplier_create(
        session,
        principal,
        permission_service,
        supplier_id=supplier_id,
        payload=payload,
    )


def apply_supplier_update(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 Supplier.update。"""
    permission_service.require(principal, "supplier:write")
    payload_data = dict(effect["payload"])
    payload = SupplierUpdateInput.model_validate(payload_data)
    supplier_id = UUID(str(effect["entityId"]))
    stmt = select(Supplier).where(Supplier.id == supplier_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="供应商不存在")
    bound_version = int(effect["boundVersion"])
    if row.version != bound_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": bound_version, "actualVersion": row.version},
        )
    return _execute_supplier_update(
        session,
        principal,
        permission_service,
        row=row,
        payload=payload,
        payload_data=payload_data,
    )


register_effect("Supplier.create", apply_supplier_create, supplier_version)
register_effect("Supplier.update", apply_supplier_update, supplier_version)

__all__ = [
    "SUPPLIER_ACTIVE_STATUSES",
    "SupplierCreateInput",
    "SupplierStatusInput",
    "SupplierStatusVersionItem",
    "SupplierUpdateInput",
    "apply_supplier_create",
    "apply_supplier_update",
    "batch_status_suppliers",
    "create_supplier",
    "get_supplier",
    "list_procurement_lookups",
    "list_suppliers",
    "supplier_detail_dict",
    "supplier_version",
    "update_supplier",
]
