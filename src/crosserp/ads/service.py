"""广告投放领域服务：广告活动、花费报表导入（幂等/24h撤销）、纯 Decimal 效果与 SKU 分摊。"""

# ruff: noqa: RUF001, RUF002, RUF003

from __future__ import annotations

import csv
import hashlib
import io
import json
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

from openpyxl import load_workbook  # type: ignore[import-untyped]
from pydantic import Field, StrictInt, StrictStr, field_validator
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from crosserp.agent.guard import get_ai_mode
from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.core.errors import AmountParseError
from crosserp.core.money import parse_amount, to_amount_minor
from crosserp.db.dialects import lock_for_update, uuid_text_match
from crosserp.db.schema import (
    AdAllocation,
    AdCampaign,
    AdSpendDaily,
    EntityVersion,
    ImportBatch,
    RawRow,
    Store,
)
from crosserp.iam.scope import AllStores, StoreScope, apply_store_scope, store_contains
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.file_storage import FileStorage
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

_MINOR_SCALE = Decimal(10000)
_MINOR_QUANTUM = Decimal("0.0001")
_RATIO_QUANTUM = Decimal("0.00000001")
_MAX_UPLOAD_SIZE = 50 * 1024 * 1024

_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "store_id": ("store_id", "storeid", "店铺id"),
    "campaign_code": ("campaign_code", "campaigncode", "活动编码", "campaign_id"),
    "campaign_name": ("campaign_name", "campaignname", "campaign", "活动名称"),
    "platform": ("platform", "平台"),
    "spend_date": ("spend_date", "spenddate", "date", "日期"),
    "currency": ("currency", "币种"),
    "spend_amount": ("spend_amount", "spendamount", "spend", "花费"),
    "sales_revenue_amount": (
        "sales_revenue_amount",
        "salesrevenueamount",
        "sales_revenue",
        "salesrevenue",
        "sales",
        "销售额",
    ),
    "impressions": ("impressions", "曝光", "曝光量"),
    "clicks": ("clicks", "点击", "点击量"),
}


class AdImportMetaBody(CamelModel):
    """广告花费导入元数据 JSON。"""

    store_id: UUID | None = Field(default=None, alias="storeId")
    platform: StrictStr = Field(default="amazon", min_length=1, max_length=32)
    currency: StrictStr | None = Field(default=None, min_length=3, max_length=3)

    @field_validator("currency")
    @classmethod
    def _upper_currency(cls, value: str | None) -> str | None:
        if value is not None:
            stripped = value.strip().upper()
            if len(stripped) != 3 or not stripped.isalpha():
                raise ValueError("币种必须是 3 位大写字母")
            return stripped
        return None


class AdAllocationItemInput(CamelModel):
    """单个 SKU 广告分摊比例项（严禁 float）。"""

    internal_sku: StrictStr = Field(alias="internalSku", min_length=1, max_length=64)
    ratio: StrictStr | Decimal
    store_id: UUID | None = Field(default=None, alias="storeId")

    @field_validator("internal_sku")
    @classmethod
    def _strip_sku(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("internalSku 不能为空")
        return stripped

    @field_validator("ratio", mode="before")
    @classmethod
    def _validate_ratio_no_float(cls, value: Any) -> Decimal:
        if type(value) is float or type(value) is bool:
            raise ValueError("分摊比例禁止使用 float 或 bool，请使用字符串或 Decimal")
        try:
            dec = value if type(value) is Decimal else Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("分摊比例格式无效") from exc
        if not dec.is_finite() or dec <= Decimal("0") or dec > Decimal("1"):
            raise ValueError("分摊比例必须大于 0 且小于等于 1")
        return dec


class AdAllocationSetBody(CamelModel):
    """设置广告活动分摊比例请求体（高风险 L2 审批生效）。"""

    period: StrictStr = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    items: list[AdAllocationItemInput] = Field(min_length=1)
    source: StrictStr = Field(default="manual", min_length=1, max_length=32)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    db_mode = get_ai_mode(session)
    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )
    if db_mode != "normal" and dispatcher.ai_mode == "normal":
        dispatcher.ai_mode = db_mode
        dispatcher.ai_enabled = False
    return dispatcher


def _owner_id(principal: Principal) -> UUID:
    uid = principal.effective_user_id
    if uid is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
    return uid


def _parse_uuid(raw: str, *, message: str) -> UUID:
    try:
        return UUID(raw)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _parse_optional_uuid(raw: str | None, *, field_name: str) -> UUID | None:
    if raw is not None and raw.strip() != "":
        try:
            return UUID(raw.strip())
        except ValueError as exc:
            raise APIError(
                ErrorCode.VALIDATION_ERROR, f"{field_name} 不是有效的 UUID", status_code=422
            ) from exc
    return None


def _money_dict(amount: Decimal, currency: str) -> dict[str, Any]:
    return {"amountMinor": to_amount_minor(amount), "currency": currency}


def _provenance(
    principal: Principal, action_id: str, extra: dict[str, Any] | None
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "actionId": action_id,
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": None if principal.user_id is None else str(principal.user_id),
        "onBehalfOf": None if principal.on_behalf_of is None else str(principal.on_behalf_of),
    }
    if extra is not None:
        base.update(extra)
    return base


def _resolve_ordering(
    sort: str | None,
    columns: dict[str, Any],
    *,
    default_order: tuple[Any, ...],
    tie_breaker: Any,
) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return default_order
    descending = sort.startswith("-")
    field_name = sort[1:] if descending else sort
    if field_name not in columns:
        raise APIError(
            ErrorCode.VALIDATION_ERROR, f"sort 字段不支持: {field_name}", status_code=422
        )
    col = columns[field_name]
    if descending:
        return (col.desc(), tie_breaker.desc())
    return (col.asc(), tie_breaker.asc())


def _campaign_dict(row: AdCampaign) -> dict[str, Any]:
    acos = _compute_acos(row.spend_amount, row.sales_revenue_amount)
    roas = _compute_roas(row.spend_amount, row.sales_revenue_amount)
    ctr = _compute_ctr(int(row.clicks), int(row.impressions))
    return {
        "id": str(row.id),
        "storeId": str(row.store_id),
        "campaignCode": row.campaign_code,
        "name": row.name,
        "platform": row.platform,
        "currency": row.currency,
        "spend": _money_dict(row.spend_amount, row.currency),
        "salesRevenue": _money_dict(row.sales_revenue_amount, row.currency),
        "impressions": int(row.impressions),
        "clicks": int(row.clicks),
        "acos": None if acos is None else format(acos, "f"),
        "roas": None if roas is None else format(roas, "f"),
        "ctr": None if ctr is None else format(ctr, "f"),
        "status": row.status,
        "version": int(row.version),
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def _import_batch_dict(row: ImportBatch) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "batchId": str(row.id),
        "connectorId": row.connector_id,
        "source": row.source,
        "kind": row.kind,
        "status": row.status,
        "fileName": row.file_name,
        "fileSha256": row.file_sha256,
        "rowCount": int(row.row_count),
        "errorCount": int(row.error_count),
        "counts": dict(row.counts_json),
        "createdBy": None if row.created_by is None else str(row.created_by),
        "onBehalfOf": None if row.on_behalf_of is None else str(row.on_behalf_of),
        "createdAt": (row.received_at or row.imported_at).astimezone(UTC).isoformat(),
        "version": int(row.version),
    }


def _allocation_dict(row: AdAllocation, campaign_name: str | None) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "campaignId": str(row.campaign_id),
        "campaignName": campaign_name,
        "storeId": str(row.store_id),
        "period": row.period,
        "internalSku": row.internal_sku,
        "ratio": format(row.ratio.normalize(), "f"),
        "allocatedSpend": _money_dict(row.allocated_spend_amount, row.currency),
        "currency": row.currency,
        "source": row.source,
        "version": int(row.version),
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def _compute_acos(spend: Decimal, sales: Decimal) -> Decimal | None:
    if sales <= Decimal("0"):
        return None
    return (spend / sales).quantize(_MINOR_QUANTUM, rounding=ROUND_HALF_UP)


def _compute_roas(spend: Decimal, sales: Decimal) -> Decimal | None:
    if spend <= Decimal("0"):
        return None
    return (sales / spend).quantize(_MINOR_QUANTUM, rounding=ROUND_HALF_UP)


def _compute_ctr(clicks: int, impressions: int) -> Decimal | None:
    if impressions <= 0:
        return None
    return (Decimal(clicks) / Decimal(impressions)).quantize(_MINOR_QUANTUM, rounding=ROUND_HALF_UP)


def _require_store_scope_filter(scope: StoreScope, store_id_raw: str | None) -> UUID | None:
    store_id = _parse_optional_uuid(store_id_raw, field_name="storeId")
    if store_id is not None and not store_contains(scope, store_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    return store_id


# ---------------------------------------------------------------------------
# 1. 广告活动列表
# ---------------------------------------------------------------------------

_CAMPAIGN_SORT = {
    "name": AdCampaign.name,
    "campaignCode": AdCampaign.campaign_code,
    "spend": AdCampaign.spend_amount,
    "salesRevenue": AdCampaign.sales_revenue_amount,
    "createdAt": AdCampaign.created_at,
}


def list_campaigns(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    store_id_raw: str | None,
) -> dict[str, Any]:
    """按店铺范围分页查询广告活动。"""
    permission_service.require(principal, "advertisement:read")
    scope = permission_service.store_scope(principal, "AdCampaign")
    filter_store_id = _require_store_scope_filter(scope, store_id_raw)

    stmt = apply_store_scope(select(AdCampaign), AdCampaign.store_id, scope)
    if filter_store_id is not None:
        stmt = stmt.where(AdCampaign.store_id == filter_store_id)
    if q:
        pattern = f"%{q}%"
        stmt = stmt.where(
            or_(
                uuid_text_match(AdCampaign.id, q),
                AdCampaign.campaign_code.ilike(pattern),
                AdCampaign.name.ilike(pattern),
                AdCampaign.platform.ilike(pattern),
                AdCampaign.status.ilike(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _CAMPAIGN_SORT,
        default_order=(AdCampaign.created_at.desc(), AdCampaign.id.asc()),
        tie_breaker=AdCampaign.id,
    )
    total_val = session.scalar(select(func.count()).select_from(stmt.subquery()))
    total = 0 if total_val is None else int(total_val)
    rows = list(
        session.scalars(stmt.order_by(*ordering).offset((page - 1) * page_size).limit(page_size))
    )
    return {
        "items": [_campaign_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


# ---------------------------------------------------------------------------
# 2. 广告花费导入列表与上传导入 (IngestBatch + RawRow + AdSpendDaily)
# ---------------------------------------------------------------------------

_IMPORT_SORT = {
    "createdAt": ImportBatch.imported_at,
    "status": ImportBatch.status,
    "fileName": ImportBatch.file_name,
}


def list_ad_imports(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """按店铺范围分页查询广告花费导入批次。"""
    permission_service.require(principal, "advertisement:read")
    scope = permission_service.store_scope(principal, "IngestBatch")
    stmt = select(ImportBatch).where(ImportBatch.kind == "ads")
    if not isinstance(scope, AllStores):
        visible_batches = apply_store_scope(
            select(AdSpendDaily.import_batch_id),
            AdSpendDaily.store_id,
            scope,
        )
        stmt = stmt.where(ImportBatch.id.in_(visible_batches))
    if q:
        pattern = f"%{q}%"
        stmt = stmt.where(
            or_(
                uuid_text_match(ImportBatch.id, q),
                ImportBatch.file_name.ilike(pattern),
                ImportBatch.status.ilike(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _IMPORT_SORT,
        default_order=(ImportBatch.imported_at.desc(), ImportBatch.id.asc()),
        tie_breaker=ImportBatch.id,
    )
    total_val = session.scalar(select(func.count()).select_from(stmt.subquery()))
    total = 0 if total_val is None else int(total_val)
    rows = list(
        session.scalars(stmt.order_by(*ordering).offset((page - 1) * page_size).limit(page_size))
    )
    return {
        "items": [_import_batch_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def _read_tabular_bytes(file_name: str, content: bytes) -> tuple[list[str], list[dict[str, str]]]:
    lowered = file_name.casefold()
    if lowered.endswith(".xlsx"):
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        sheet = wb.active
        all_rows = [
            ["" if cell is None else str(cell).strip() for cell in row]
            for row in sheet.iter_rows(values_only=True)
        ]
        wb.close()
        if not all_rows:
            return [], []
        headers = [col for col in all_rows[0] if col]
        records: list[dict[str, str]] = []
        for raw_row in all_rows[1:]:
            if not any(cell != "" for cell in raw_row):
                continue
            records.append(
                {
                    header: (raw_row[idx] if idx < len(raw_row) else "")
                    for idx, header in enumerate(headers)
                }
            )
        return headers, records

    text = content.decode("utf-8-sig", errors="replace")
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return [], []
    delimiter = "\t" if "\t" in lines[0] and "," not in lines[0] else ","
    parsed_rows = list(csv.reader(lines, delimiter=delimiter))
    if not parsed_rows:
        return [], []
    headers = [cell.strip() for cell in parsed_rows[0] if cell.strip()]
    records = []
    for raw_row in parsed_rows[1:]:
        if not any(cell.strip() != "" for cell in raw_row):
            continue
        records.append(
            {
                header: (raw_row[idx].strip() if idx < len(raw_row) else "")
                for idx, header in enumerate(headers)
            }
        )
    return headers, records


def _extract_col(normalized_row: dict[str, str], field: str) -> str:
    aliases = _HEADER_ALIASES[field]
    for alias in aliases:
        if alias in normalized_row and normalized_row[alias] != "":
            return normalized_row[alias]
    return ""


def _parse_non_negative_decimal(raw_text: str, *, field_name: str, row_no: int) -> Decimal:
    try:
        value = parse_amount(raw_text, "us")
    except (AmountParseError, InvalidOperation, ValueError) as exc:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            f"第 {row_no} 行字段 {field_name} 金额无效: {raw_text}",
            status_code=422,
        ) from exc
    if value < Decimal("0"):
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            f"第 {row_no} 行字段 {field_name} 不能为负数",
            status_code=422,
        )
    return value


def _parse_non_negative_int(raw_text: str, *, field_name: str, row_no: int) -> int:
    if raw_text == "":
        return 0
    try:
        value = int(Decimal(raw_text))
    except (InvalidOperation, ValueError) as exc:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            f"第 {row_no} 行字段 {field_name} 整数无效: {raw_text}",
            status_code=422,
        ) from exc
    if value < 0:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            f"第 {row_no} 行字段 {field_name} 不能为负数",
            status_code=422,
        )
    return value


def _parse_ad_rows(
    session: Session,
    *,
    raw_rows: list[dict[str, str]],
    meta: AdImportMetaBody | None,
    scope: StoreScope,
) -> list[dict[str, Any]]:
    if not raw_rows:
        raise APIError(ErrorCode.VALIDATION_ERROR, "广告花费导入文件不包含数据行", status_code=422)
    parsed: list[dict[str, Any]] = []
    store_cache: dict[UUID, Store] = {}
    for index, raw_row in enumerate(raw_rows, start=1):
        normalized = {key.strip().casefold(): val.strip() for key, val in raw_row.items()}
        raw_store = _extract_col(normalized, "store_id")
        if raw_store != "":
            store_id = _parse_optional_uuid(raw_store, field_name="store_id")
            assert store_id is not None
        elif meta is not None and meta.store_id is not None:
            store_id = meta.store_id
        else:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                f"第 {index} 行缺少 store_id",
                status_code=422,
            )

        if store_id not in store_cache:
            store = session.get(Store, store_id)
            if store is None:
                raise not_found(message=f"第 {index} 行店铺不存在")
            store_cache[store_id] = store
        else:
            store = store_cache[store_id]

        if not store_contains(scope, store_id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)

        campaign_code = _extract_col(normalized, "campaign_code")
        if campaign_code == "":
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                f"第 {index} 行缺少 campaign_code",
                status_code=422,
            )
        campaign_name = _extract_col(normalized, "campaign_name") or campaign_code
        platform = _extract_col(normalized, "platform") or (
            meta.platform if meta is not None else store.platform
        )
        raw_date = _extract_col(normalized, "spend_date")
        if raw_date == "":
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                f"第 {index} 行缺少 spend_date",
                status_code=422,
            )
        try:
            spend_date = date.fromisoformat(raw_date[:10])
        except ValueError as exc:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                f"第 {index} 行 spend_date 日期无效: {raw_date}",
                status_code=422,
            ) from exc

        raw_spend = _extract_col(normalized, "spend_amount")
        if raw_spend == "":
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                f"第 {index} 行缺少 spend_amount",
                status_code=422,
            )
        spend_amount = _parse_non_negative_decimal(
            raw_spend, field_name="spend_amount", row_no=index
        )
        raw_sales = _extract_col(normalized, "sales_revenue_amount")
        sales_amount = (
            Decimal("0.0000")
            if raw_sales == ""
            else _parse_non_negative_decimal(
                raw_sales, field_name="sales_revenue_amount", row_no=index
            )
        )
        impressions = _parse_non_negative_int(
            _extract_col(normalized, "impressions"), field_name="impressions", row_no=index
        )
        clicks = _parse_non_negative_int(
            _extract_col(normalized, "clicks"), field_name="clicks", row_no=index
        )
        raw_currency = _extract_col(normalized, "currency")
        if raw_currency != "":
            currency = raw_currency.upper()
        elif meta is not None and meta.currency is not None:
            currency = meta.currency
        else:
            currency = store.currency

        parsed.append(
            {
                "rowNo": index,
                "rawPayload": dict(raw_row),
                "storeId": store_id,
                "campaignCode": campaign_code,
                "campaignName": campaign_name,
                "platform": platform,
                "spendDate": spend_date,
                "currency": currency,
                "spendAmount": spend_amount,
                "salesRevenueAmount": sales_amount,
                "impressions": impressions,
                "clicks": clicks,
            }
        )
    return parsed


def create_ad_import(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    file_storage: FileStorage,
    file_name: str,
    file_content: bytes,
    meta: AdImportMetaBody | None,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """导入广告花费报表(multipart/form-data, 按文件 SHA256 去重幂等, 24h 可撤销)."""
    permission_service.require(principal, "advertisement:import")
    owner_id = _owner_id(principal)
    scope = permission_service.store_scope(principal, "IngestBatch")
    if meta is not None and meta.store_id is not None:
        if session.get(Store, meta.store_id) is None:
            raise not_found(message="店铺不存在")
        if not store_contains(scope, meta.store_id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)

    if not file_content:
        raise APIError(ErrorCode.VALIDATION_ERROR, "上传文件不能为空", status_code=422)
    if len(file_content) > _MAX_UPLOAD_SIZE:
        raise APIError(ErrorCode.VALIDATION_ERROR, "文件超过 50MB 限制", status_code=422)

    effective_file_name = Path(file_name).name
    file_sha256 = hashlib.sha256(file_content).hexdigest()

    existing = session.scalar(
        select(ImportBatch)
        .where(
            ImportBatch.kind == "ads",
            ImportBatch.file_sha256 == file_sha256,
            ImportBatch.status.notin_(("superseded", "failed")),
        )
        .order_by(ImportBatch.imported_at.desc(), ImportBatch.id.desc())
        .limit(1)
    )
    if existing is not None:
        existing_stores = list(
            session.scalars(
                select(AdSpendDaily.store_id).where(AdSpendDaily.import_batch_id == existing.id)
            )
        )
        if not existing_stores or any(not store_contains(scope, s_id) for s_id in existing_stores):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
        return {**_import_batch_dict(existing), "deduplicated": True}

    _headers, raw_rows = _read_tabular_bytes(effective_file_name, file_content)
    parsed_rows = _parse_ad_rows(session, raw_rows=raw_rows, meta=meta, scope=scope)

    payload_data = {
        "fileName": effective_file_name,
        "fileSha256": file_sha256,
        "rowCount": len(parsed_rows),
        "metaStoreId": None if meta is None or meta.store_id is None else str(meta.store_id),
    }
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="IngestBatch.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    batch_id = uuid4()

    def work() -> dict[str, Any]:
        now = datetime.now(UTC)
        file_storage.write(file_sha256, file_content)
        counts = {
            "landed": len(parsed_rows),
            "valid": len(parsed_rows),
            "duplicate": 0,
            "quarantined": 0,
            "projected": len(parsed_rows),
        }
        batch = ImportBatch(
            id=batch_id,
            connector_id="ads.spend_daily_v1",
            connector_version="0.1.0",
            file_name=effective_file_name,
            file_sha256=file_sha256,
            done_sha256=None,
            retry_of_batch_id=None,
            failure_code=None,
            failure_reason=None,
            imported_at=now,
            row_count=len(parsed_rows),
            status="projected",
            error_count=0,
            source="file",
            kind="ads",
            mapping_rule_version="ads.v1",
            counts_json=counts,
            landed_count=len(parsed_rows),
            valid_count=len(parsed_rows),
            duplicate_count=0,
            quarantined_count=0,
            projected_count=len(parsed_rows),
            created_by=owner_id,
            on_behalf_of=principal.on_behalf_of,
            version=1,
            supersedes_id=None,
            received_at=now,
            updated_at=now,
        )
        session.add(batch)
        session.flush()

        campaign_cache: dict[tuple[UUID, str], AdCampaign] = {}
        for item in parsed_rows:
            raw_payload = item["rawPayload"]
            encoded = json.dumps(
                raw_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            session.add(
                RawRow(
                    batch_id=batch.id,
                    row_no=int(item["rowNo"]),
                    payload_json=raw_payload,
                    sha256=hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
                    received_at=now,
                )
            )
            store_id: UUID = item["storeId"]
            camp_code: str = item["campaignCode"]
            cache_key = (store_id, camp_code)
            if cache_key not in campaign_cache:
                camp = session.scalar(
                    select(AdCampaign).where(
                        AdCampaign.store_id == store_id,
                        AdCampaign.campaign_code == camp_code,
                    )
                )
                if camp is None:
                    camp = AdCampaign(
                        id=uuid4(),
                        store_id=store_id,
                        campaign_code=camp_code,
                        name=item["campaignName"],
                        platform=item["platform"],
                        currency=item["currency"],
                        spend_amount=Decimal("0.0000"),
                        sales_revenue_amount=Decimal("0.0000"),
                        impressions=0,
                        clicks=0,
                        status="active",
                        version=1,
                        created_by=owner_id,
                        created_at=now,
                        updated_at=now,
                        provenance_json=_provenance(
                            principal, "IngestBatch.create", {"batchId": str(batch.id)}
                        ),
                    )
                    session.add(camp)
                    session.flush()
                campaign_cache[cache_key] = camp
            camp = campaign_cache[cache_key]
            spend_dec: Decimal = item["spendAmount"]
            sales_dec: Decimal = item["salesRevenueAmount"]
            imp_val = int(item["impressions"])
            clk_val = int(item["clicks"])
            camp.spend_amount = camp.spend_amount + spend_dec
            camp.sales_revenue_amount = camp.sales_revenue_amount + sales_dec
            camp.impressions = int(camp.impressions) + imp_val
            camp.clicks = int(camp.clicks) + clk_val
            camp.version = int(camp.version) + 1
            camp.updated_at = now

            session.add(
                AdSpendDaily(
                    id=uuid4(),
                    campaign_id=camp.id,
                    store_id=store_id,
                    import_batch_id=batch.id,
                    spend_date=item["spendDate"],
                    currency=item["currency"],
                    spend_amount=spend_dec,
                    sales_revenue_amount=sales_dec,
                    impressions=imp_val,
                    clicks=clk_val,
                    source_file=effective_file_name,
                    row_no=int(item["rowNo"]),
                    version=1,
                    created_at=now,
                    updated_at=now,
                    provenance_json=_provenance(
                        principal, "IngestBatch.create", {"batchId": str(batch.id)}
                    ),
                )
            )
        session.flush()
        after = _import_batch_dict(batch)
        return {
            **after,
            "deduplicated": False,
            # 注意: before 不能含 status/projectedCount/counts/version,
            # 否则触发普通字段恢复而非 cancel_ad_import
            **action_audit(
                before={"exists": False, "id": str(batch.id), "kind": "ads"},
                after=after,
            ),
            "undo": {
                "action": "IngestBatch.cancel_ad_import",
                "payload": {"permission": "advertisement:import"},
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="advertisement:import",
            risk_tier=RiskTier.MEDIUM,
            action="IngestBatch.create",
            entity="IngestBatch",
            entity_id=batch_id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            source_file=effective_file_name,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=work,
        ),
    )


# ---------------------------------------------------------------------------
# 3. 广告效果 (ACoS / ROAS，纯 Decimal，零 float)
# ---------------------------------------------------------------------------


def list_performance(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    store_id_raw: str | None,
    date_from: date | None,
    date_to: date | None,
) -> dict[str, Any]:
    """查询广告投放效果（纯 Decimal 计算 ACoS/ROAS/CTR，严格店铺隔离）。"""
    permission_service.require(principal, "advertisement:read")
    scope = permission_service.store_scope(principal, "AdCampaign")
    filter_store_id = _require_store_scope_filter(scope, store_id_raw)
    if date_from is not None and date_to is not None and date_from > date_to:
        raise APIError(ErrorCode.VALIDATION_ERROR, "dateFrom 不能晚于 dateTo", status_code=422)

    camp_stmt = apply_store_scope(select(AdCampaign), AdCampaign.store_id, scope)
    if filter_store_id is not None:
        camp_stmt = camp_stmt.where(AdCampaign.store_id == filter_store_id)
    if q:
        pattern = f"%{q}%"
        camp_stmt = camp_stmt.where(
            or_(
                uuid_text_match(AdCampaign.id, q),
                AdCampaign.campaign_code.ilike(pattern),
                AdCampaign.name.ilike(pattern),
                AdCampaign.platform.ilike(pattern),
            )
        )
    campaigns = list(
        session.scalars(camp_stmt.order_by(AdCampaign.created_at.desc(), AdCampaign.id.asc()))
    )

    daily_stmt = apply_store_scope(select(AdSpendDaily), AdSpendDaily.store_id, scope)
    if filter_store_id is not None:
        daily_stmt = daily_stmt.where(AdSpendDaily.store_id == filter_store_id)
    if date_from is not None:
        daily_stmt = daily_stmt.where(AdSpendDaily.spend_date >= date_from)
    if date_to is not None:
        daily_stmt = daily_stmt.where(AdSpendDaily.spend_date <= date_to)
    daily_rows = list(session.scalars(daily_stmt))

    daily_by_campaign: dict[UUID, list[AdSpendDaily]] = {}
    for d_row in daily_rows:
        daily_by_campaign.setdefault(d_row.campaign_id, []).append(d_row)

    has_date_filter = date_from is not None or date_to is not None
    items: list[dict[str, Any]] = []
    for camp in campaigns:
        camp_dailies = (
            daily_by_campaign[camp.id] if camp.id in daily_by_campaign else []  # noqa: SIM401
        )
        if camp_dailies:
            spend = sum((item.spend_amount for item in camp_dailies), Decimal("0.0000"))
            sales = sum((item.sales_revenue_amount for item in camp_dailies), Decimal("0.0000"))
            impressions = sum(int(item.impressions) for item in camp_dailies)
            clicks = sum(int(item.clicks) for item in camp_dailies)
        elif has_date_filter:
            spend = Decimal("0.0000")
            sales = Decimal("0.0000")
            impressions = 0
            clicks = 0
        else:
            spend = camp.spend_amount
            sales = camp.sales_revenue_amount
            impressions = int(camp.impressions)
            clicks = int(camp.clicks)

        acos = _compute_acos(spend, sales)
        roas = _compute_roas(spend, sales)
        ctr = _compute_ctr(clicks, impressions)
        items.append(
            {
                "campaignId": str(camp.id),
                "storeId": str(camp.store_id),
                "campaignCode": camp.campaign_code,
                "campaignName": camp.name,
                "platform": camp.platform,
                "currency": camp.currency,
                "spend": _money_dict(spend, camp.currency),
                "salesRevenue": _money_dict(sales, camp.currency),
                "impressions": impressions,
                "clicks": clicks,
                "acos": None if acos is None else format(acos, "f"),
                "roas": None if roas is None else format(roas, "f"),
                "ctr": None if ctr is None else format(ctr, "f"),
                "_spendDec": spend,
                "_salesDec": sales,
            }
        )

    if sort is not None and sort != "":
        descending = sort.startswith("-")
        sort_key = sort[1:] if descending else sort
        if sort_key not in {
            "campaignCode",
            "campaignName",
            "spend",
            "salesRevenue",
            "impressions",
            "clicks",
        }:
            raise APIError(
                ErrorCode.VALIDATION_ERROR, f"sort 字段不支持: {sort_key}", status_code=422
            )
        if sort_key == "spend":
            items.sort(key=lambda it: cast(Decimal, it["_spendDec"]), reverse=descending)
        elif sort_key == "salesRevenue":
            items.sort(key=lambda it: cast(Decimal, it["_salesDec"]), reverse=descending)
        elif sort_key in {"impressions", "clicks"}:
            items.sort(key=lambda it: int(it[sort_key]), reverse=descending)
        else:
            items.sort(key=lambda it: str(it[sort_key]), reverse=descending)

    total = len(items)
    start = (page - 1) * page_size
    paged: list[dict[str, Any]] = []
    for entry in items[start : start + page_size]:
        cleaned = {key: val for key, val in entry.items() if not key.startswith("_")}
        paged.append(cleaned)

    return {
        "items": paged,
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


# ---------------------------------------------------------------------------
# 4. 广告费分摊查询与保存 (AdAllocation / AdCampaign.set_allocation)
# ---------------------------------------------------------------------------

_ALLOC_SORT = {
    "period": AdAllocation.period,
    "internalSku": AdAllocation.internal_sku,
    "ratio": AdAllocation.ratio,
    "allocatedSpend": AdAllocation.allocated_spend_amount,
    "createdAt": AdAllocation.created_at,
}


def list_allocations(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    period: str | None,
    campaign_id_raw: str | None,
    store_id_raw: str | None,
) -> dict[str, Any]:
    """按店铺范围分页查询广告费分摊结果。"""
    permission_service.require(principal, "advertisement:read")
    scope = permission_service.store_scope(principal, "AdAllocation")
    filter_store_id = _require_store_scope_filter(scope, store_id_raw)
    filter_campaign_id = _parse_optional_uuid(campaign_id_raw, field_name="campaignId")

    stmt = select(AdAllocation, AdCampaign.name).join(
        AdCampaign, AdCampaign.id == AdAllocation.campaign_id
    )
    stmt = apply_store_scope(stmt, AdAllocation.store_id, scope)
    if filter_store_id is not None:
        stmt = stmt.where(AdAllocation.store_id == filter_store_id)
    if filter_campaign_id is not None:
        stmt = stmt.where(AdAllocation.campaign_id == filter_campaign_id)
    if period is not None and period != "":
        stmt = stmt.where(AdAllocation.period == period)
    if q:
        pattern = f"%{q}%"
        stmt = stmt.where(
            or_(
                uuid_text_match(AdAllocation.id, q),
                AdAllocation.internal_sku.ilike(pattern),
                AdAllocation.period.ilike(pattern),
                AdCampaign.name.ilike(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _ALLOC_SORT,
        default_order=(AdAllocation.period.desc(), AdAllocation.internal_sku.asc()),
        tie_breaker=AdAllocation.id,
    )
    total_val = session.scalar(select(func.count()).select_from(stmt.subquery()))
    total = 0 if total_val is None else int(total_val)
    rows = session.execute(
        stmt.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
    ).all()
    return {
        "items": [_allocation_dict(alloc, camp_name) for alloc, camp_name in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def _validate_allocation_items(
    campaign: AdCampaign,
    scope: StoreScope,
    body: AdAllocationSetBody,
) -> None:
    seen_skus: set[str] = set()
    ratio_sum = Decimal("0")
    for item in body.items:
        if item.internal_sku in seen_skus:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                f"存在重复的 SKU 分摊项: {item.internal_sku}",
                status_code=422,
            )
        seen_skus.add(item.internal_sku)
        item_store_id = campaign.store_id if item.store_id is None else item.store_id
        if not store_contains(scope, item_store_id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
        if item_store_id != campaign.store_id:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "分摊明细 storeId 必须与广告活动所属店铺一致",
                status_code=422,
            )
        ratio_dec = item.ratio if type(item.ratio) is Decimal else Decimal(str(item.ratio))
        ratio_sum += ratio_dec

    if ratio_sum != Decimal("1"):
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            f"分摊比例之和必须精确等于 1，当前为 {ratio_sum}",
            details={"rule": "AD_ALLOCATION_RATIO_SUM_NOT_ONE", "ratioSum": str(ratio_sum)},
            status_code=422,
        )


def _period_date_bounds(period: str) -> tuple[date, date]:
    year, month = (int(part) for part in period.split("-"))
    start = date(year, month, 1)
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return start, end


def _execute_set_allocation(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    *,
    campaign_id: UUID,
    body: AdAllocationSetBody,
) -> dict[str, Any]:
    scope = permission_service.store_scope(principal, "AdCampaign")
    locked = session.scalar(
        lock_for_update(session, select(AdCampaign).where(AdCampaign.id == campaign_id))
    )
    if locked is None:
        raise not_found(message="广告活动不存在")
    if not store_contains(scope, locked.store_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    _validate_allocation_items(locked, scope, body)

    existing_rows = list(
        session.scalars(
            select(AdAllocation)
            .where(AdAllocation.campaign_id == locked.id, AdAllocation.period == body.period)
            .order_by(AdAllocation.internal_sku.asc())
        )
    )
    before = {
        "campaignId": str(locked.id),
        "period": body.period,
        "items": [_allocation_dict(item, locked.name) for item in existing_rows],
    }

    start_date, end_date = _period_date_bounds(body.period)
    daily_spends = list(
        session.scalars(
            select(AdSpendDaily.spend_amount).where(
                AdSpendDaily.campaign_id == locked.id,
                AdSpendDaily.spend_date >= start_date,
                AdSpendDaily.spend_date < end_date,
            )
        )
    )
    if daily_spends:
        base_spend = sum(daily_spends, Decimal("0.0000"))
    else:
        any_daily = session.scalar(
            select(AdSpendDaily.id).where(AdSpendDaily.campaign_id == locked.id).limit(1)
        )
        base_spend = locked.spend_amount if any_daily is None else Decimal("0.0000")

    session.execute(
        delete(AdAllocation).where(
            AdAllocation.campaign_id == locked.id,
            AdAllocation.period == body.period,
        )
    )
    session.flush()

    now = datetime.now(UTC)
    owner_id = _owner_id(principal)
    new_rows: list[AdAllocation] = []
    for item in body.items:
        ratio_dec = (
            item.ratio if type(item.ratio) is Decimal else Decimal(str(item.ratio))
        ).quantize(_RATIO_QUANTUM, rounding=ROUND_HALF_UP)
        allocated = (base_spend * ratio_dec).quantize(_MINOR_QUANTUM, rounding=ROUND_HALF_UP)
        alloc_row = AdAllocation(
            id=uuid4(),
            campaign_id=locked.id,
            store_id=locked.store_id,
            period=body.period,
            internal_sku=item.internal_sku,
            ratio=ratio_dec,
            currency=locked.currency,
            allocated_spend_amount=allocated,
            source=body.source,
            version=1,
            created_by=owner_id,
            created_at=now,
            updated_at=now,
            provenance_json=_provenance(principal, "AdCampaign.set_allocation", None),
        )
        session.add(alloc_row)
        new_rows.append(alloc_row)

    locked.version = int(locked.version) + 1
    locked.updated_at = now
    session.flush()

    after = {
        "campaignId": str(locked.id),
        "storeId": str(locked.store_id),
        "period": body.period,
        "baseSpend": _money_dict(base_spend, locked.currency),
        "version": int(locked.version),
        "items": [_allocation_dict(item, locked.name) for item in new_rows],
    }
    return {**after, **action_audit(before=before, after=after)}


def _sync_campaign_entity_version(session: Session, campaign: AdCampaign) -> None:
    """按需将由导入创建/累加的 AdCampaign.version 同步至 EntityVersion 基线。"""
    max_ev = session.scalar(
        select(func.max(EntityVersion.version)).where(
            EntityVersion.entity_type == "AdCampaign",
            EntityVersion.entity_id == str(campaign.id),
        )
    )
    current_ev = 0 if max_ev is None else int(max_ev)
    target_ver = int(campaign.version)
    if current_ev < target_ver:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="AdCampaign",
                entity_id=str(campaign.id),
                version=target_ver,
                changed_at=campaign.updated_at,
                actor_type="human",
                actor_id=campaign.created_by,
                on_behalf_of=None,
                delegation_id=None,
                run_id=None,
                is_subagent=False,
                channel="system",
                action_id="IngestBatch.create",
                before_json=None,
                after_json=_campaign_dict(campaign),
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def set_campaign_allocation(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    campaign_id_raw: str,
    body: AdAllocationSetBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """保存广告活动按 SKU 分摊比例（高风险 L2 审批生效后写入 AdAllocation）。"""
    permission_service.require(principal, "advertisement:write")
    _owner_id(principal)
    scope = permission_service.store_scope(principal, "AdCampaign")
    campaign_id = _parse_uuid(campaign_id_raw, message="广告活动不存在")
    campaign = session.get(AdCampaign, campaign_id)
    if campaign is None:
        raise not_found(message="广告活动不存在")
    if not store_contains(scope, campaign.store_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    _validate_allocation_items(campaign, scope, body)

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="AdCampaign.set_allocation",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    _sync_campaign_entity_version(session, campaign)

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="advertisement:write",
            risk_tier=RiskTier.HIGH,
            action="AdCampaign.set_allocation",
            entity="AdCampaign",
            entity_id=campaign.id,
            payload=payload_data,
            expected_version=body.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_set_allocation(
                session,
                principal,
                permission_service,
                campaign_id=campaign.id,
                body=body,
            ),
        ),
    )


def ad_campaign_version(session: Session, entity_id: str) -> int:
    """高风险审批绑定时的广告活动版本号读取。"""
    row = session.get(AdCampaign, UUID(entity_id))
    if row is None:
        raise not_found(message="广告活动不存在")
    return int(row.version)


def apply_ad_campaign_set_allocation(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 AdCampaign.set_allocation。"""
    permission_service.require(principal, "advertisement:write")
    body = AdAllocationSetBody.model_validate(effect["payload"])
    return _execute_set_allocation(
        session,
        principal,
        permission_service,
        campaign_id=UUID(str(effect["entityId"])),
        body=body,
    )


register_effect("AdCampaign.set_allocation", apply_ad_campaign_set_allocation, ad_campaign_version)
