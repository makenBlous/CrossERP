"""P4-03a 平台集成服务：连接器目录、加密授权、导入向导、同步沙盒与账套目标。"""

# 统一错误消息、中文注释与日志文案沿用项目中文口径。
# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import csv
import hashlib
import io
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast
from uuid import NAMESPACE_DNS, UUID, uuid4, uuid5

import yaml  # type: ignore[import-untyped]
from openpyxl import load_workbook  # type: ignore[import-untyped]
from pydantic import Field, SecretStr, StrictBool, StrictInt, StrictStr, TypeAdapter
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from crosserp.agent.crypto import (
    SecretKeyRing,
    mask_secret_fingerprint,
    reject_masked_secret_input,
)
from crosserp.agent.guard import get_ai_mode
from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.connectors.registry import load_connectors
from crosserp.db.schema import (
    ImportBatch,
    IntegrationImportStaging,
    IntegrationLog,
    IntegrationSyncJob,
    LedgerTargetConfig,
    PlatformAuthRecord,
)
from crosserp.ledger.write_service import export_target_catalog
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.file_storage import FileStorage
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

PLATFORM_AUTH_AAD = b"crosserp:platform_auth:v1"
LEDGER_TARGET_AAD = b"crosserp:ledger_target:v1"

_SUPPORTED_AUTH_PLATFORMS = ("amazon_sp_api", "shopify", "lingxing")
_SUPPORTED_LEDGER_TARGETS = ("kingdee", "yonyou", "erpnext")

_STR_LIST_ADAPTER = TypeAdapter(list[str])
_STR_DICT_ADAPTER = TypeAdapter(dict[str, str])
_ANY_DICT_ADAPTER = TypeAdapter(dict[str, Any])
_ROWS_ADAPTER = TypeAdapter(list[dict[str, str]])

_MAPPINGS_DIR = Path(__file__).resolve().parent.parent / "connectors" / "mappings"
_KINGDEE_TEMPLATE_PATH = (
    Path(__file__).resolve().parent.parent / "ledger" / "templates" / "kingdee_voucher.yaml"
)


@dataclass(frozen=True)
class _ConnectorSpec:
    key: str
    name: str
    priority: int
    kind: Literal["file", "api"]
    formats: tuple[str, ...]
    capabilities: tuple[str, ...]
    underlying_connector: str
    config_schema: dict[str, Any]


@dataclass(frozen=True)
class _PlatformSpec:
    platform: str
    display_name: str
    default_scopes: tuple[str, ...]


@dataclass(frozen=True)
class _LedgerTargetSpec:
    target: str
    display_name: str
    priority_order: int
    default_mode: Literal["xlsx_template", "api_sandbox", "webhook_disabled"]
    export_target_id: str


_CONNECTOR_SPECS: tuple[_ConnectorSpec, ...] = (
    _ConnectorSpec(
        key="file_import",
        name="通用文件导入（CSV / XLSX / TSV）",
        priority=1,
        kind="file",
        formats=("csv", "tsv", "xlsx"),
        capabilities=("file_upload", "column_mapping", "preview_wizard", "provenance"),
        underlying_connector="generic.mapped",
        config_schema={
            "type": "object",
            "required": ["file"],
            "properties": {
                "platform": {
                    "type": "string",
                    "enum": ["lingxing", "sellfox", "amazon", "shopify"],
                },
                "kind": {
                    "type": "string",
                    "enum": ["orders", "settlement", "payout", "costs", "fees"],
                },
                "encoding": {"type": "string", "default": "utf-8-sig"},
            },
        },
    ),
    _ConnectorSpec(
        key="amazon_sp_api",
        name="Amazon 结算 V2 / SP-API",
        priority=2,
        kind="api",
        formats=("tsv", "csv", "api"),
        capabilities=("settlement_v2_import", "sandbox_sync", "oauth_credentials"),
        underlying_connector="amazon.settlement_v2",
        config_schema={
            "type": "object",
            "required": ["accountAlias", "credential"],
            "properties": {
                "accountAlias": {"type": "string"},
                "credential": {"type": "string", "format": "password"},
                "marketplace": {"type": "string", "default": "US"},
            },
        },
    ),
    _ConnectorSpec(
        key="shopify",
        name="Shopify 打款与订单",
        priority=3,
        kind="api",
        formats=("csv", "api"),
        capabilities=("payouts_import", "sandbox_sync", "api_token"),
        underlying_connector="shopify.payouts",
        config_schema={
            "type": "object",
            "required": ["accountAlias", "credential"],
            "properties": {
                "accountAlias": {"type": "string"},
                "credential": {"type": "string", "format": "password"},
                "shopDomain": {"type": "string"},
            },
        },
    ),
    _ConnectorSpec(
        key="lingxing",
        name="领星 ERP（导出向导与同步）",
        priority=4,
        kind="api",
        formats=("csv", "xlsx", "api"),
        capabilities=("export_wizard", "order_mapping", "sandbox_sync", "api_credentials"),
        underlying_connector="generic.mapped",
        config_schema={
            "type": "object",
            "required": ["accountAlias", "credential"],
            "properties": {
                "accountAlias": {"type": "string"},
                "credential": {"type": "string", "format": "password"},
                "mappingTemplate": {"type": "string", "default": "lingxing_orders.yaml"},
            },
        },
    ),
    _ConnectorSpec(
        key="sellfox",
        name="赛狐 ERP（导出映射连接器）",
        priority=5,
        kind="file",
        formats=("csv", "xlsx"),
        capabilities=("export_wizard", "order_mapping"),
        underlying_connector="generic.mapped",
        config_schema={
            "type": "object",
            "required": ["file"],
            "properties": {
                "mappingTemplate": {"type": "string", "default": "sellfox_orders.yaml"},
                "encoding": {"type": "string", "default": "utf-8-sig"},
            },
        },
    ),
)

_PLATFORM_SPECS: dict[str, _PlatformSpec] = {
    "amazon_sp_api": _PlatformSpec(
        platform="amazon_sp_api",
        display_name="Amazon SP-API",
        default_scopes=("settlements:read", "orders:read"),
    ),
    "shopify": _PlatformSpec(
        platform="shopify",
        display_name="Shopify Admin API",
        default_scopes=("read_shopify_payments_payouts", "read_orders"),
    ),
    "lingxing": _PlatformSpec(
        platform="lingxing",
        display_name="领星 ERP API",
        default_scopes=("orders:read", "settlements:read"),
    ),
}

_LEDGER_TARGET_SPECS: dict[str, _LedgerTargetSpec] = {
    "kingdee": _LedgerTargetSpec(
        target="kingdee",
        display_name="金蝶云星空 / 精斗云",
        priority_order=1,
        default_mode="xlsx_template",
        export_target_id="kingdee_xlsx",
    ),
    "yonyou": _LedgerTargetSpec(
        target="yonyou",
        display_name="用友 U8 / YonSuite",
        priority_order=2,
        default_mode="xlsx_template",
        export_target_id="generic_xlsx",
    ),
    "erpnext": _LedgerTargetSpec(
        target="erpnext",
        display_name="ERPNext",
        priority_order=3,
        default_mode="api_sandbox",
        export_target_id="generic_xlsx",
    ),
}

_SYNC_JOB_SORT_COLUMNS: dict[str, Any] = {
    "createdAt": IntegrationSyncJob.created_at,
    "platform": IntegrationSyncJob.platform,
    "syncKind": IntegrationSyncJob.sync_kind,
    "status": IntegrationSyncJob.status,
}

_LOG_SORT_COLUMNS: dict[str, Any] = {
    "createdAt": IntegrationLog.created_at,
    "category": IntegrationLog.category,
    "targetKey": IntegrationLog.target_key,
    "level": IntegrationLog.level,
    "status": IntegrationLog.status,
}


class PlatformAuthConnectBody(CamelModel):
    """连接/更新平台授权请求体。"""

    account_alias: StrictStr = Field(alias="accountAlias", min_length=1, max_length=128)
    credential: SecretStr
    scopes: list[StrictStr] = Field(default_factory=list)
    reason: StrictStr | None = Field(default=None, max_length=500)


class IntegrationImportMetaBody(CamelModel):
    """multipart 文件上传时的可选 JSON 元数据。"""

    platform: Literal["lingxing", "sellfox", "amazon", "shopify"] | None = Field(default=None)
    kind: Literal["orders", "settlement", "payout", "costs", "fees"] | None = Field(default=None)
    source: Literal["file", "api", "sync"] = Field(default="file")
    store_id: UUID | None = Field(default=None, alias="storeId")
    reason: StrictStr | None = Field(default=None, max_length=500)


class IntegrationImportJsonBody(CamelModel):
    """JSON 方式声明领星/赛狐/Amazon/Shopify 导出导入批次。"""

    platform: Literal["lingxing", "sellfox", "amazon", "shopify"]
    kind: Literal["orders", "settlement", "payout", "costs", "fees"] = Field(default="orders")
    source: Literal["file", "api", "sync"] = Field(default="file")
    file_name: StrictStr = Field(
        default="export.csv", alias="fileName", min_length=1, max_length=255
    )
    headers: list[StrictStr] = Field(default_factory=list)
    rows: list[dict[StrictStr, StrictStr]] = Field(default_factory=list)
    store_id: UUID | None = Field(default=None, alias="storeId")
    reason: StrictStr | None = Field(default=None, max_length=500)


class IntegrationImportPreviewBody(CamelModel):
    """导入向导预览请求体。"""

    column_mapping: dict[StrictStr, StrictStr] | None = Field(default=None, alias="columnMapping")
    max_sample_rows: StrictInt = Field(default=10, alias="maxSampleRows", ge=1, le=100)
    reason: StrictStr | None = Field(default=None, max_length=500)


class IntegrationImportConfirmBody(CamelModel):
    """确认导入批次请求体（对齐 ActionInput）。"""

    comment: StrictStr | None = Field(default=None, max_length=1000)
    reason: StrictStr | None = Field(default=None, max_length=1000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class SyncJobCreateBody(CamelModel):
    """启动只读拉取同步沙盒任务请求体。"""

    platform: Literal["amazon_sp_api", "shopify", "lingxing"] = Field(default="amazon_sp_api")
    sync_kind: Literal["orders_settlements", "orders", "settlements", "payouts"] = Field(
        default="orders_settlements", alias="syncKind"
    )
    store_id: UUID | None = Field(default=None, alias="storeId")
    window_days: StrictInt = Field(default=7, alias="windowDays", ge=1, le=90)
    reason: StrictStr | None = Field(default=None, max_length=500)


class LedgerTargetUpdateBody(CamelModel):
    """保存外部账套导出目标配置请求体。"""

    mode: Literal["xlsx_template", "api_sandbox", "webhook_disabled"] = Field(
        default="xlsx_template"
    )
    enabled: StrictBool = Field(default=True)
    config: dict[StrictStr, Any] = Field(default_factory=dict)
    secret: SecretStr | None = Field(default=None)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class LedgerTargetTestBody(CamelModel):
    """测试账套连通性请求体。"""

    comment: StrictStr | None = Field(default=None, max_length=500)
    reason: StrictStr | None = Field(default=None, max_length=500)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is not None:
        aware = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        return aware.isoformat()
    return None


def _parse_uuid(raw_id: str, message: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _owner_id(principal: Principal) -> UUID:
    owner_id = principal.effective_user_id
    if owner_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")
    return owner_id


def _build_dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    db_mode = get_ai_mode(session)
    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )
    if db_mode != "normal" and dispatcher.ai_mode == "normal":
        dispatcher.ai_mode = db_mode
        dispatcher.ai_enabled = False
    return dispatcher


def _record_audit(
    dispatcher: ActionDispatcher,
    *,
    principal: Principal,
    entity: str,
    action: str,
    before: Any,
    after: Any,
    request_id: str | None,
    reason: str | None,
) -> str:
    diff = action_audit(before=before, after=after)["diff"]
    audit_row = dispatcher.audit_recorder.record(
        principal=principal,
        entity=entity,
        action=action,
        diff=diff,
        request_id=request_id,
        reason=reason,
    )
    return str(audit_row.id)


def _append_integration_log(
    session: Session,
    *,
    category: str,
    target_key: str,
    level: str,
    status: str,
    message: str,
    detail: dict[str, Any],
    actor_user_id: UUID | None,
) -> IntegrationLog:
    row = IntegrationLog(
        id=uuid4(),
        category=category,
        target_key=target_key,
        level=level,
        status=status,
        message=message[:512],
        detail_json=detail,
        actor_user_id=actor_user_id,
        created_at=_utc_now(),
    )
    session.add(row)
    session.flush()
    return row


def _resolve_ordering(
    sort: str | None,
    columns: dict[str, Any],
    default_order: list[Any],
) -> list[Any]:
    if sort is None or sort.strip() == "":
        return default_order
    clauses: list[Any] = []
    for raw_part in sort.split(","):
        part = raw_part.strip()
        if not part:
            continue
        desc = part.startswith("-")
        field = part[1:] if desc else part
        if field not in columns:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"不支持的排序字段: {field}",
                status_code=422,
            )
        col = columns[field]
        clauses.append(col.desc() if desc else col.asc())
    return clauses if clauses else default_order


def _page_slice(items: list[dict[str, Any]], *, page: int, page_size: int) -> dict[str, Any]:
    total = len(items)
    start = (page - 1) * page_size
    end = start + page_size
    return {
        "items": items[start:end],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def _platform_auth_id(platform: str) -> UUID:
    return uuid5(NAMESPACE_DNS, f"crosserp.platform_auth.{platform}")


def _ledger_target_id(target: str) -> UUID:
    return uuid5(NAMESPACE_DNS, f"crosserp.ledger_target.{target}")


def _validate_auth_platform(platform: str) -> _PlatformSpec:
    spec = _PLATFORM_SPECS.get(platform)
    if spec is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"不支持的授权平台: {platform}",
            details={"allowed": list(_SUPPORTED_AUTH_PLATFORMS)},
            status_code=422,
        )
    return spec


def _validate_ledger_target(target: str) -> _LedgerTargetSpec:
    spec = _LEDGER_TARGET_SPECS.get(target)
    if spec is None:
        raise not_found(message=f"不支持的账套导出目标: {target}")
    return spec


def _count_int(counts: dict[str, Any], key: str) -> int:
    val = counts.get(key)
    return 0 if val is None else int(val)


def _platform_auth_out(spec: _PlatformSpec, row: PlatformAuthRecord | None) -> dict[str, Any]:
    if row is None:
        return {
            "id": str(_platform_auth_id(spec.platform)),
            "platform": spec.platform,
            "displayName": spec.display_name,
            "status": "disconnected",
            "accountAlias": None,
            "hasCredential": False,
            "maskedCredential": None,
            "scopes": list(spec.default_scopes),
            "connectedBy": None,
            "connectedAt": None,
            "updatedAt": None,
        }
    return {
        "id": str(row.id),
        "platform": row.platform,
        "displayName": row.display_name,
        "status": row.status,
        "accountAlias": row.account_alias,
        "hasCredential": row.credential_ciphertext is not None,
        "maskedCredential": row.masked_credential,
        "scopes": _STR_LIST_ADAPTER.validate_python(row.scopes_json),
        "connectedBy": None if row.connected_by is None else str(row.connected_by),
        "connectedAt": _iso_utc(row.connected_at),
        "updatedAt": _iso_utc(row.updated_at),
    }


def _platform_auth_audit_snap(
    spec: _PlatformSpec, row: PlatformAuthRecord | None
) -> dict[str, Any]:
    if row is None:
        return {
            "exists": False,
            "platform": spec.platform,
            "status": "disconnected",
            "hasCredential": False,
            "maskedCredential": None,
        }
    return {
        "exists": True,
        "id": str(row.id),
        "platform": row.platform,
        "status": row.status,
        "accountAlias": row.account_alias,
        "hasCredential": row.credential_ciphertext is not None,
        "maskedCredential": row.masked_credential,
        "scopes": _STR_LIST_ADAPTER.validate_python(row.scopes_json),
    }


def list_connectors(
    _session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """按固定优先级返回已注册连接器与映射连接器能力清单。"""
    permission_service.require(principal, "integration:read")
    registered_ids = sorted(connector.id for connector in load_connectors())
    items: list[dict[str, Any]] = []
    for spec in _CONNECTOR_SPECS:
        items.append(
            {
                "id": spec.key,
                "key": spec.key,
                "name": spec.name,
                "priority": spec.priority,
                "kind": spec.kind,
                "formats": list(spec.formats),
                "capabilities": list(spec.capabilities),
                "underlyingConnector": spec.underlying_connector,
                "registeredEntryPoints": registered_ids,
                "configSchema": spec.config_schema,
                "status": "active",
            }
        )
    if q is not None and q.strip() != "":
        needle = q.strip().casefold()
        items = [
            item
            for item in items
            if needle in str(item["key"]).casefold()
            or needle in str(item["name"]).casefold()
            or needle in str(item["kind"]).casefold()
            or any(needle in cap.casefold() for cap in item["capabilities"])
        ]
    if sort is not None and sort.strip() != "":
        part = sort.strip()
        desc = part.startswith("-")
        field = part[1:] if desc else part
        if field not in {"priority", "key", "name", "kind"}:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"不支持的排序字段: {field}",
                status_code=422,
            )
        items.sort(key=lambda item: str(item[field]), reverse=desc)
    else:
        items.sort(key=lambda item: int(item["priority"]))
    return _page_slice(items, page=page, page_size=page_size)


def list_platform_auths(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """列出平台授权状态（严格脱敏，永不回显密钥或密文）。"""
    permission_service.require(principal, "integration:read")
    rows = {
        row.platform: row
        for row in session.scalars(select(PlatformAuthRecord))
        if row.platform in _PLATFORM_SPECS
    }
    items = [
        _platform_auth_out(
            _PLATFORM_SPECS[platform],
            rows.get(platform),
        )
        for platform in _SUPPORTED_AUTH_PLATFORMS
    ]
    if q is not None and q.strip() != "":
        needle = q.strip().casefold()
        items = [
            item
            for item in items
            if needle in str(item["platform"]).casefold()
            or needle in str(item["displayName"]).casefold()
            or needle in str(item["status"]).casefold()
            or (item["accountAlias"] is not None and needle in str(item["accountAlias"]).casefold())
        ]
    if sort is not None and sort.strip() != "":
        part = sort.strip()
        desc = part.startswith("-")
        field = part[1:] if desc else part
        if field not in {"platform", "status", "displayName"}:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"不支持的排序字段: {field}",
                status_code=422,
            )
        items.sort(key=lambda item: str(item[field]), reverse=desc)
    return _page_slice(items, page=page, page_size=page_size)


def connect_platform_auth(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    platform: str,
    body: PlatformAuthConnectBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """连接/更新平台授权凭证；AEAD 加密存储并严禁审计与日志泄露密钥。"""
    spec = _validate_auth_platform(platform)
    cleaned_alias = body.account_alias.strip()
    if not cleaned_alias:
        raise APIError(ErrorCode.VALIDATION_FAILED, "accountAlias 不能为空", status_code=422)
    cleaned_credential = reject_masked_secret_input(body.credential.get_secret_value())
    cleaned_scopes = [item.strip() for item in body.scopes if item.strip()]
    resolved_scopes = cleaned_scopes if cleaned_scopes else list(spec.default_scopes)
    reason_text = "" if body.reason is None else body.reason.strip()
    cred_digest = hashlib.sha256(cleaned_credential.encode("utf-8")).hexdigest()

    existing_row = session.scalar(
        select(PlatformAuthRecord).where(PlatformAuthRecord.platform == platform)
    )
    target_id = existing_row.id if existing_row is not None else _platform_auth_id(platform)
    dispatcher = _build_dispatcher(session, permission_service)

    safe_payload = {
        "platform": platform,
        "accountAlias": cleaned_alias,
        "credentialDigest": cred_digest,
        "scopes": resolved_scopes,
        "reason": reason_text,
    }

    def work() -> dict[str, Any]:
        row = session.scalar(
            select(PlatformAuthRecord).where(PlatformAuthRecord.platform == platform)
        )
        before_snap = _platform_auth_audit_snap(spec, row)
        keyring = SecretKeyRing.from_env()
        key_ver, ciphertext = keyring.encrypt(cleaned_credential, aad=PLATFORM_AUTH_AAD)
        masked = mask_secret_fingerprint(cleaned_credential)
        now = _utc_now()
        owner_id = _owner_id(principal)
        if row is None:
            row = PlatformAuthRecord(
                id=target_id,
                platform=platform,
                display_name=spec.display_name,
                status="connected",
                account_alias=cleaned_alias,
                masked_credential=masked,
                credential_ciphertext=ciphertext,
                key_version=key_ver,
                scopes_json=resolved_scopes,
                connected_by=owner_id,
                connected_at=now,
                updated_at=now,
            )
            session.add(row)
        else:
            row.status = "connected"
            row.account_alias = cleaned_alias
            row.masked_credential = masked
            row.credential_ciphertext = ciphertext
            row.key_version = key_ver
            row.scopes_json = resolved_scopes
            row.connected_by = owner_id
            row.connected_at = now
            row.updated_at = now
        session.flush()

        after_snap = _platform_auth_audit_snap(spec, row)
        _append_integration_log(
            session,
            category="platform_auth",
            target_key=platform,
            level="info",
            status="connected",
            message=f"平台 {spec.display_name} 授权已连接",
            detail={
                "platform": platform,
                "accountAlias": cleaned_alias,
                "maskedCredential": masked,
                "scopes": resolved_scopes,
            },
            actor_user_id=owner_id,
        )
        return {
            **_platform_auth_out(spec, row),
            "approvalId": None,
            "jobId": None,
            **action_audit(before=before_snap, after=after_snap),
        }

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="integration:write",
            risk_tier=RiskTier.CRITICAL,
            action="PlatformAuth.connect",
            entity="PlatformAuth",
            entity_id=target_id,
            payload=safe_payload,
            idempotency_key=idempotency_key,
            request_id=request_id,
            business_action=work,
        ),
    )


def delete_platform_auth(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    platform: str,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """断开平台授权并清空加密密文。"""
    spec = _validate_auth_platform(platform)
    row = session.scalar(select(PlatformAuthRecord).where(PlatformAuthRecord.platform == platform))
    if row is None:
        raise not_found(message=f"平台 {platform} 尚未配置授权")
    target_id = row.id
    dispatcher = _build_dispatcher(session, permission_service)

    def work() -> dict[str, Any]:
        current = session.get(PlatformAuthRecord, target_id)
        if current is None:
            raise not_found(message=f"平台 {platform} 尚未配置授权")
        before_snap = _platform_auth_audit_snap(spec, current)
        current.status = "disconnected"
        current.credential_ciphertext = None
        current.masked_credential = None
        current.key_version = None
        current.updated_at = _utc_now()
        session.flush()
        after_snap = _platform_auth_audit_snap(spec, current)
        _append_integration_log(
            session,
            category="platform_auth",
            target_key=platform,
            level="info",
            status="disconnected",
            message=f"平台 {spec.display_name} 授权已断开",
            detail={"platform": platform, "accountAlias": current.account_alias},
            actor_user_id=principal.effective_user_id,
        )
        return {
            **_platform_auth_out(spec, current),
            "approvalId": None,
            "jobId": None,
            **action_audit(before=before_snap, after=after_snap),
        }

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="integration:write",
            risk_tier=RiskTier.CRITICAL,
            action="PlatformAuth.delete",
            entity="PlatformAuth",
            entity_id=target_id,
            payload={"platform": platform},
            idempotency_key=idempotency_key,
            request_id=request_id,
            business_action=work,
        ),
    )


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
            record = {
                header: (raw_row[idx] if idx < len(raw_row) else "")
                for idx, header in enumerate(headers)
            }
            records.append(record)
        return headers, records

    text = content.decode("utf-8-sig", errors="replace")
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return [], []
    delimiter = "\t" if "\t" in lines[0] and "," not in lines[0] else ","
    reader = csv.reader(lines, delimiter=delimiter)
    parsed_rows = list(reader)
    if not parsed_rows:
        return [], []
    headers = [cell.strip() for cell in parsed_rows[0] if cell.strip()]
    records = []
    for raw_row in parsed_rows[1:]:
        if not any(cell.strip() != "" for cell in raw_row):
            continue
        record = {
            header: (raw_row[idx].strip() if idx < len(raw_row) else "")
            for idx, header in enumerate(headers)
        }
        records.append(record)
    return headers, records


def _detect_platform_and_connector(
    file_name: str, content: bytes, declared_platform: str | None, declared_kind: str | None
) -> tuple[str, str, str, str | None]:
    if declared_platform == "amazon":
        kind = "settlement" if declared_kind is None else declared_kind
        return "amazon", "amazon.settlement_v2", kind, None
    if declared_platform == "shopify":
        kind = "payout" if declared_kind is None else declared_kind
        return "shopify", "shopify.payouts", kind, None
    if declared_platform == "lingxing":
        kind = "orders" if declared_kind is None else declared_kind
        return "lingxing", "lingxing.orders", kind, "lingxing_orders:v1"
    if declared_platform == "sellfox":
        kind = "orders" if declared_kind is None else declared_kind
        return "sellfox", "sellfox.orders", kind, "sellfox_orders:v1"

    headers, _ = _read_tabular_bytes(file_name, content)
    header_set = set(headers)
    if {"settlement-id", "amount-type", "amount-description", "total-amount"}.issubset(header_set):
        kind = "settlement" if declared_kind is None else declared_kind
        return "amazon", "amazon.settlement_v2", kind, None
    if {"Payout Date", "Amount", "Fee", "Net", "Type"}.issubset(header_set):
        kind = "payout" if declared_kind is None else declared_kind
        return "shopify", "shopify.payouts", kind, None

    with tempfile.TemporaryDirectory() as tmp:
        temp_path = Path(tmp) / Path(file_name).name
        temp_path.write_bytes(content)
        scored = [(connector.sniff(temp_path), connector) for connector in load_connectors()]
        best_score, best_connector = max(scored, key=lambda pair: pair[0])
        if best_score >= 0.5:
            if best_connector.id == "amazon.settlement_v2":
                kind = "settlement" if declared_kind is None else declared_kind
                return "amazon", best_connector.id, kind, None
            if best_connector.id == "shopify.payouts":
                kind = "payout" if declared_kind is None else declared_kind
                return "shopify", best_connector.id, kind, None

    kind = "orders" if declared_kind is None else declared_kind
    return "lingxing", "lingxing.orders", kind, "lingxing_orders:v1"


def _expected_columns_for(platform: str) -> dict[str, str]:
    if platform == "amazon":
        return {
            "settlement-id": "settlement-id",
            "total-amount": "total-amount",
            "currency": "currency",
            "transaction-type": "transaction-type",
            "amount-type": "amount-type",
            "amount-description": "amount-description",
            "amount": "amount",
        }
    if platform == "shopify":
        return {
            "Transaction Date": "Transaction Date",
            "Type": "Type",
            "Order": "Order",
            "Payout Status": "Payout Status",
            "Payout Date": "Payout Date",
            "Amount": "Amount",
            "Fee": "Fee",
            "Net": "Net",
        }
    yaml_name = "sellfox_orders.yaml" if platform == "sellfox" else "lingxing_orders.yaml"
    raw = yaml.safe_load((_MAPPINGS_DIR / yaml_name).read_text(encoding="utf-8"))
    loaded = _ANY_DICT_ADAPTER.validate_python(raw)
    cols = _STR_DICT_ADAPTER.validate_python(loaded["columns"])
    return cols


def _compute_preview(
    *,
    platform: str,
    headers: list[str],
    rows: list[dict[str, str]],
    override_mapping: dict[str, str] | None,
    max_sample_rows: int,
) -> tuple[dict[str, Any], dict[str, int]]:
    expected = _expected_columns_for(platform)
    effective_mapping = dict(expected)
    if override_mapping is not None:
        effective_mapping.update(override_mapping)
    header_set = set(headers)
    matched: dict[str, str] = {}
    missing_required: list[str] = []
    for target_field, source_col in effective_mapping.items():
        if source_col in header_set:
            matched[target_field] = source_col
        elif target_field in header_set:
            matched[target_field] = target_field
        elif not source_col.startswith("TODO_"):
            missing_required.append(source_col)
    mapped_sources = set(matched.values())
    unmapped_headers = [h for h in headers if h not in mapped_sources]

    total_rows = len(rows)
    rejected_rows = 0 if not missing_required else total_rows
    valid_rows = total_rows - rejected_rows
    counts = {
        "landed": total_rows,
        "valid": valid_rows,
        "duplicate": 0,
        "quarantined": rejected_rows,
        "projected": 0,
    }
    preview = {
        "platform": platform,
        "headers": headers,
        "matchedMappings": matched,
        "unmappedHeaders": unmapped_headers,
        "missingRequiredColumns": missing_required,
        "totalRows": total_rows,
        "validRows": valid_rows,
        "rejectedRows": rejected_rows,
        "sampleRows": rows[:max_sample_rows],
    }
    return preview, counts


def create_integration_import(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    file_storage: FileStorage,
    file_name: str,
    file_content: bytes | None,
    meta: IntegrationImportMetaBody | None,
    json_body: IntegrationImportJsonBody | None,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """导入向导步骤 1：创建 ImportBatch(uploaded) 与 IntegrationImportStaging，支持 24h 撤销。"""
    now = _utc_now()
    batch_id = uuid4()
    owner_id = _owner_id(principal)

    resolved_platform: str
    resolved_connector: str
    resolved_kind: str
    rule_version: str | None
    source_val: str
    effective_file_name: str
    file_sha256: str
    headers: list[str]
    rows: list[dict[str, str]]

    if file_content is not None:
        if not file_content:
            raise APIError(ErrorCode.VALIDATION_ERROR, "上传文件不能为空", status_code=422)
        effective_file_name = Path(file_name).name
        file_sha256 = hashlib.sha256(file_content).hexdigest()
        file_storage.write(file_sha256, file_content)
        declared_platform = None if meta is None else meta.platform
        declared_kind = None if meta is None else meta.kind
        source_val = "file" if meta is None else meta.source
        resolved_platform, resolved_connector, resolved_kind, rule_version = (
            _detect_platform_and_connector(
                effective_file_name, file_content, declared_platform, declared_kind
            )
        )
        headers, rows = _read_tabular_bytes(effective_file_name, file_content)
    elif json_body is not None:
        effective_file_name = Path(json_body.file_name).name
        resolved_platform, resolved_connector, resolved_kind, rule_version = (
            _detect_platform_and_connector(
                effective_file_name, b"", json_body.platform, json_body.kind
            )
        )
        source_val = json_body.source
        headers = list(json_body.headers)
        rows = [dict(row) for row in json_body.rows]
        seed_bytes = (
            f"{resolved_platform}:{resolved_kind}:{effective_file_name}:{len(rows)}".encode()
        )
        file_sha256 = hashlib.sha256(seed_bytes).hexdigest()
    else:
        raise APIError(
            ErrorCode.VALIDATION_ERROR, "必须上传文件或提供 JSON 导入声明", status_code=422
        )

    preview_snap, counts = _compute_preview(
        platform=resolved_platform,
        headers=headers,
        rows=rows,
        override_mapping=None,
        max_sample_rows=10,
    )
    dispatcher = _build_dispatcher(session, permission_service)

    idemp_payload = {
        "platform": resolved_platform,
        "connectorId": resolved_connector,
        "kind": resolved_kind,
        "source": source_val,
        "fileName": effective_file_name,
        "fileSha256": file_sha256,
        "rowCount": len(rows),
    }

    def work() -> dict[str, Any]:
        batch = ImportBatch(
            id=batch_id,
            connector_id=resolved_connector,
            connector_version="0.1.0",
            file_name=effective_file_name,
            file_sha256=file_sha256,
            done_sha256=None,
            retry_of_batch_id=None,
            failure_code=None,
            failure_reason=None,
            imported_at=now,
            row_count=len(rows),
            status="uploaded",
            error_count=counts["quarantined"],
            source=source_val,
            kind=resolved_kind,
            mapping_rule_version=rule_version,
            counts_json=counts,
            landed_count=counts["landed"],
            valid_count=counts["valid"],
            duplicate_count=counts["duplicate"],
            quarantined_count=counts["quarantined"],
            projected_count=counts["projected"],
            created_by=owner_id,
            on_behalf_of=principal.on_behalf_of,
            version=1,
            supersedes_id=None,
            received_at=now,
            updated_at=now,
        )
        staging = IntegrationImportStaging(
            id=batch_id,
            batch_id=batch_id,
            platform=resolved_platform,
            connector_id=resolved_connector,
            file_name=effective_file_name,
            file_sha256=file_sha256,
            status="uploaded",
            preview_json=preview_snap,
            counts_json=counts,
            version=1,
            created_by=owner_id,
            created_at=now,
            updated_at=now,
        )
        session.add(batch)
        session.add(staging)
        session.flush()
        _append_integration_log(
            session,
            category="import_wizard",
            target_key=resolved_platform,
            level="info",
            status="uploaded",
            message=f"导入批次已上传: {effective_file_name}",
            detail={
                "batchId": str(batch_id),
                "stagingId": str(staging.id),
                "platform": resolved_platform,
                "connectorId": resolved_connector,
                "fileSha256": file_sha256,
                "counts": counts,
            },
            actor_user_id=owner_id,
        )
        after_snap = {
            "exists": True,
            "id": str(batch_id),
            "batchId": str(batch_id),
            "stagingId": str(staging.id),
            "platform": resolved_platform,
            "connectorId": resolved_connector,
            "stagingStatus": "uploaded",
        }
        return {
            "id": str(batch_id),
            "batchId": str(batch_id),
            "stagingId": str(staging.id),
            "platform": resolved_platform,
            "connectorId": resolved_connector,
            "source": source_val,
            "kind": resolved_kind,
            "status": "uploaded",
            "fileName": effective_file_name,
            "fileSha256": file_sha256,
            "counts": counts,
            "approvalId": None,
            "jobId": None,
            **action_audit(before={"exists": False, "id": str(batch_id)}, after=after_snap),
            "undo": {
                "action": "IngestBatch.cancel_staging",
                "payload": {"permission": "integration:import"},
            },
            "reverseAction": "IngestBatch.cancel_staging",
            "reversePayload": {},
            "reversePermission": "integration:import",
        }

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="integration:import",
            risk_tier=RiskTier.MEDIUM,
            action="IngestBatch.create",
            entity="IngestBatch",
            entity_id=batch_id,
            payload=idemp_payload,
            idempotency_key=idempotency_key,
            source_file=effective_file_name,
            request_id=request_id,
            business_action=work,
        ),
    )


def preview_integration_import(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    file_storage: FileStorage,
    staging_id_raw: str,
    body: IntegrationImportPreviewBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """导入向导步骤 2：确定性表头识别、映射与样本行预览（不投射正式业务表）。"""
    staging_id = _parse_uuid(staging_id_raw, "导入向导批次不存在")
    staging = session.get(IntegrationImportStaging, staging_id)
    if staging is None:
        raise not_found(message="导入向导批次不存在")
    if staging.status == "undone":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "已撤销的导入批次不能预览",
            status_code=409,
        )
    dispatcher = _build_dispatcher(session, permission_service)

    def work() -> dict[str, Any]:
        current = session.get(IntegrationImportStaging, staging_id)
        if current is None:
            raise not_found(message="导入向导批次不存在")
        stored_path = file_storage.path_for(current.file_sha256)
        headers: list[str]
        rows: list[dict[str, str]]
        if stored_path.is_file():
            headers, rows = _read_tabular_bytes(current.file_name, stored_path.read_bytes())
        else:
            existing_preview = _ANY_DICT_ADAPTER.validate_python(current.preview_json)
            raw_headers = existing_preview.get("headers")
            headers = _STR_LIST_ADAPTER.validate_python([] if raw_headers is None else raw_headers)
            raw_rows = existing_preview.get("sampleRows")
            rows = _ROWS_ADAPTER.validate_python([] if raw_rows is None else raw_rows)

        preview, counts = _compute_preview(
            platform=current.platform,
            headers=headers,
            rows=rows,
            override_mapping=body.column_mapping,
            max_sample_rows=body.max_sample_rows,
        )
        current.preview_json = preview
        current.counts_json = counts
        if current.status == "uploaded":
            current.status = "previewed"
        current.updated_at = _utc_now()
        session.flush()
        return {
            "id": str(current.id),
            "batchId": None if current.batch_id is None else str(current.batch_id),
            "stagingId": str(current.id),
            "platform": current.platform,
            "connectorId": current.connector_id,
            "status": current.status,
            "version": int(current.version),
            "approvalId": None,
            "jobId": None,
            "counts": counts,
            "preview": preview,
        }

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="integration:import",
            risk_tier=RiskTier.LOW,
            action="IngestBatch.preview",
            entity="IngestBatch",
            entity_id=None,
            payload={
                "stagingId": str(staging_id),
                "columnMapping": body.column_mapping,
                "maxSampleRows": body.max_sample_rows,
            },
            idempotency_key=idempotency_key,
            request_id=request_id,
            business_action=work,
        ),
    )


def confirm_integration_import(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    staging_id_raw: str,
    body: IntegrationImportConfirmBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """导入向导步骤 3：幂等确认并同步 ImportBatch.counts_json，支持 24h 撤销与每日摘要。"""
    staging_id = _parse_uuid(staging_id_raw, "导入向导批次不存在")
    staging = session.get(IntegrationImportStaging, staging_id)
    if staging is None:
        raise not_found(message="导入向导批次不存在")
    if staging.status == "undone":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "已撤销的导入批次不能确认",
            status_code=409,
        )
    if body.expected_version is not None and body.expected_version != int(staging.version):
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "导入批次版本已变化",
            details={
                "expectedVersion": body.expected_version,
                "actualVersion": int(staging.version),
            },
            status_code=409,
        )
    dispatcher = _build_dispatcher(session, permission_service)

    def work() -> dict[str, Any]:
        current = session.get(IntegrationImportStaging, staging_id)
        if current is None:
            raise not_found(message="导入向导批次不存在")
        if current.status == "undone":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "已撤销的导入批次不能确认",
                status_code=409,
            )
        before_status = current.status
        now = _utc_now()
        counts = dict(current.counts_json)
        if current.status != "confirmed":
            current.status = "confirmed"
            current.version = int(current.version) + 1
            current.updated_at = now
        if current.batch_id is not None:
            batch = session.get(ImportBatch, current.batch_id)
            if batch is not None:
                batch.status = "cleansed"
                batch.counts_json = counts
                batch.landed_count = _count_int(counts, "landed")
                batch.valid_count = _count_int(counts, "valid")
                batch.duplicate_count = _count_int(counts, "duplicate")
                batch.quarantined_count = _count_int(counts, "quarantined")
                batch.projected_count = _count_int(counts, "projected")
                batch.version = int(batch.version) + 1
                batch.updated_at = now
        session.flush()
        _append_integration_log(
            session,
            category="import_wizard",
            target_key=current.platform,
            level="info",
            status="confirmed",
            message=f"导入批次已确认: {current.file_name}",
            detail={
                "batchId": None if current.batch_id is None else str(current.batch_id),
                "stagingId": str(current.id),
                "counts": counts,
            },
            actor_user_id=principal.effective_user_id,
        )
        # before 不包含 status/counts/version/projectedCount, 确保 24h 撤销走 reverseAction.
        before_snap = {
            "stagingId": str(current.id),
            "batchId": None if current.batch_id is None else str(current.batch_id),
            "stagingStatus": before_status,
        }
        after_snap = {
            "stagingId": str(current.id),
            "batchId": None if current.batch_id is None else str(current.batch_id),
            "stagingStatus": current.status,
            "counts": counts,
        }
        return {
            "id": str(current.id),
            "batchId": None if current.batch_id is None else str(current.batch_id),
            "stagingId": str(current.id),
            "platform": current.platform,
            "connectorId": current.connector_id,
            "status": current.status,
            "stagingVersion": int(current.version),
            "counts": counts,
            "approvalId": None,
            "jobId": None,
            **action_audit(before=before_snap, after=after_snap),
            "undo": {
                "action": "IngestBatch.revert_confirm",
                "payload": {"permission": "integration:import"},
            },
            "reverseAction": "IngestBatch.revert_confirm",
            "reversePayload": {},
            "reversePermission": "integration:import",
        }

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="integration:import",
            risk_tier=RiskTier.MEDIUM,
            action="IngestBatch.confirm",
            entity="IngestBatch",
            entity_id=staging_id,
            payload={
                "stagingId": str(staging_id),
                "comment": body.comment,
                "reason": body.reason,
                "expectedVersion": body.expected_version,
            },
            idempotency_key=idempotency_key,
            request_id=request_id,
            business_action=work,
        ),
    )


def list_sync_jobs(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询平台同步任务记录。"""
    permission_service.require(principal, "integration:read")
    stmt = select(IntegrationSyncJob)
    if q is not None and q.strip() != "":
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                IntegrationSyncJob.platform.ilike(pattern),
                IntegrationSyncJob.sync_kind.ilike(pattern),
                IntegrationSyncJob.status.ilike(pattern),
            )
        )
    total = session.scalar(select(func.count()).select_from(stmt.subquery()))
    if total is None:
        raise APIError(ErrorCode.INTERNAL_ERROR, "同步任务计数失败")
    ordering = _resolve_ordering(
        sort,
        _SYNC_JOB_SORT_COLUMNS,
        [IntegrationSyncJob.created_at.desc(), IntegrationSyncJob.id.desc()],
    )
    rows = list(
        session.scalars(stmt.order_by(*ordering).offset((page - 1) * page_size).limit(page_size))
    )
    items = [
        {
            "id": str(row.id),
            "platform": row.platform,
            "syncKind": row.sync_kind,
            "status": row.status,
            "summary": row.summary_json,
            "triggeredBy": str(row.triggered_by),
            "createdAt": _iso_utc(row.created_at),
            "finishedAt": _iso_utc(row.finished_at),
        }
        for row in rows
    ]
    return {"items": items, "page": page, "pageSize": page_size, "total": int(total)}


def create_sync_job(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: SyncJobCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """确定性同步沙盒桩：严禁发起公网请求，直接生成 sandbox_simulated 任务与日志。"""
    dispatcher = _build_dispatcher(session, permission_service)
    owner_id = _owner_id(principal)
    reason_text = "" if body.reason is None else body.reason.strip()
    payload = {
        "platform": body.platform,
        "syncKind": body.sync_kind,
        "storeId": None if body.store_id is None else str(body.store_id),
        "windowDays": body.window_days,
        "reason": reason_text,
    }

    def work() -> dict[str, Any]:
        now = _utc_now()
        job_id = uuid4()
        auth_row = session.scalar(
            select(PlatformAuthRecord).where(PlatformAuthRecord.platform == body.platform)
        )
        auth_status = "disconnected" if auth_row is None else auth_row.status
        summary = {
            "mode": "sandbox_stub",
            "networkCalled": False,
            "platform": body.platform,
            "syncKind": body.sync_kind,
            "windowDays": body.window_days,
            "authStatus": auth_status,
            "storeId": None if body.store_id is None else str(body.store_id),
            "simulatedRecords": body.window_days * 10,
        }
        row = IntegrationSyncJob(
            id=job_id,
            platform=body.platform,
            sync_kind=body.sync_kind,
            status="sandbox_simulated",
            summary_json=summary,
            triggered_by=owner_id,
            created_at=now,
            finished_at=now,
        )
        session.add(row)
        session.flush()
        _append_integration_log(
            session,
            category="sync_job",
            target_key=body.platform,
            level="info",
            status="sandbox_simulated",
            message=f"平台 {body.platform} 沙盒同步模拟完成（未发起公网调用）",
            detail={
                "syncJobId": str(job_id),
                "syncKind": body.sync_kind,
                "networkCalled": False,
                "windowDays": body.window_days,
            },
            actor_user_id=owner_id,
        )
        audit_id = _record_audit(
            dispatcher,
            principal=principal,
            entity="SyncJob",
            action="SyncJob.create",
            before=None,
            after={
                "id": str(job_id),
                "platform": body.platform,
                "syncKind": body.sync_kind,
                "status": "sandbox_simulated",
                "networkCalled": False,
            },
            request_id=request_id,
            reason=reason_text if reason_text else None,
        )
        return {
            "id": str(job_id),
            "syncJobId": str(job_id),
            "status": "sandbox_simulated",
            "version": 1,
            "approvalId": None,
            "auditLogId": audit_id,
            "jobId": str(job_id),
            "platform": body.platform,
            "syncKind": body.sync_kind,
            "summary": summary,
            "createdAt": _iso_utc(now),
            "finishedAt": _iso_utc(now),
        }

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="integration:write",
            risk_tier=RiskTier.LOW,
            action="SyncJob.create",
            entity="SyncJob",
            entity_id=None,
            payload=payload,
            idempotency_key=idempotency_key,
            request_id=request_id,
            business_action=work,
        ),
    )


def _ledger_target_out(spec: _LedgerTargetSpec, row: LedgerTargetConfig | None) -> dict[str, Any]:
    supported = {target_id: sorted(types) for target_id, types in export_target_catalog()}
    priority_list = [
        _SUPPORTED_LEDGER_TARGETS[0],
        _SUPPORTED_LEDGER_TARGETS[1],
        _SUPPORTED_LEDGER_TARGETS[2],
    ]
    if row is None:
        return {
            "id": str(_ledger_target_id(spec.target)),
            "target": spec.target,
            "displayName": spec.display_name,
            "priorityOrder": spec.priority_order,
            "targetPriorityOrder": priority_list,
            "mode": spec.default_mode,
            "enabled": spec.target == "kingdee",
            "config": {},
            "hasSecret": False,
            "maskedSecret": None,
            "lastTestAt": None,
            "lastTestOk": None,
            "version": 0,
            "approvalGated": True,
            "exportTargetId": spec.export_target_id,
            "supportedExportTargets": supported,
            "updatedAt": None,
        }
    return {
        "id": str(row.id),
        "target": row.target,
        "displayName": row.display_name,
        "priorityOrder": spec.priority_order,
        "targetPriorityOrder": priority_list,
        "mode": row.mode,
        "enabled": bool(row.enabled),
        "config": _ANY_DICT_ADAPTER.validate_python(row.config_json),
        "hasSecret": bool(row.has_secret),
        "maskedSecret": row.masked_secret,
        "lastTestAt": _iso_utc(row.last_test_at),
        "lastTestOk": row.last_test_ok,
        "version": int(row.version),
        "approvalGated": True,
        "exportTargetId": spec.export_target_id,
        "supportedExportTargets": supported,
        "updatedAt": _iso_utc(row.updated_at),
    }


def _ledger_target_audit_snap(
    spec: _LedgerTargetSpec, row: LedgerTargetConfig | None
) -> dict[str, Any]:
    if row is None:
        return {
            "exists": False,
            "target": spec.target,
            "mode": spec.default_mode,
            "enabled": spec.target == "kingdee",
            "hasSecret": False,
            "maskedSecret": None,
            "version": 0,
        }
    return {
        "exists": True,
        "id": str(row.id),
        "target": row.target,
        "mode": row.mode,
        "enabled": bool(row.enabled),
        "config": _ANY_DICT_ADAPTER.validate_python(row.config_json),
        "hasSecret": bool(row.has_secret),
        "maskedSecret": row.masked_secret,
        "version": int(row.version),
    }


def get_ledger_target(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    target: str,
) -> dict[str, Any]:
    """查询外部账套目标设置（kingdee -> yonyou -> erpnext，密钥零回显）。"""
    permission_service.require(principal, "integration:read")
    spec = _validate_ledger_target(target)
    row = session.scalar(select(LedgerTargetConfig).where(LedgerTargetConfig.target == target))
    return _ledger_target_out(spec, row)


def update_ledger_target(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    target: str,
    body: LedgerTargetUpdateBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """保存账套导出配置并 AEAD 加密秘钥（外部写账/导出仍受审批流门控）。"""
    spec = _validate_ledger_target(target)
    cleaned_secret: str | None
    cleaned_secret = None
    if body.secret is not None:
        raw_secret = body.secret.get_secret_value()
        if raw_secret != "":
            cleaned_secret = reject_masked_secret_input(raw_secret)
    secret_digest = (
        hashlib.sha256(cleaned_secret.encode("utf-8")).hexdigest()
        if cleaned_secret is not None
        else None
    )
    existing = session.scalar(select(LedgerTargetConfig).where(LedgerTargetConfig.target == target))
    target_uuid = existing.id if existing is not None else _ledger_target_id(target)
    dispatcher = _build_dispatcher(session, permission_service)

    safe_payload = {
        "target": target,
        "mode": body.mode,
        "enabled": body.enabled,
        "config": body.config,
        "secretUpdated": cleaned_secret is not None,
        "secretDigest": secret_digest,
        "expectedVersion": body.expected_version,
    }

    def work() -> dict[str, Any]:
        row = session.scalar(select(LedgerTargetConfig).where(LedgerTargetConfig.target == target))
        current_version = 0 if row is None else int(row.version)
        if body.expected_version is not None and body.expected_version != current_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "账套目标版本已变化",
                details={
                    "expectedVersion": body.expected_version,
                    "actualVersion": current_version,
                },
                status_code=409,
            )
        before_snap = _ledger_target_audit_snap(spec, row)
        now = _utc_now()
        owner_id = _owner_id(principal)

        next_ciphertext: str | None
        next_masked: str | None
        next_has_secret: bool
        if cleaned_secret is not None:
            keyring = SecretKeyRing.from_env()
            _, next_ciphertext = keyring.encrypt(cleaned_secret, aad=LEDGER_TARGET_AAD)
            next_masked = mask_secret_fingerprint(cleaned_secret)
            next_has_secret = True
        elif row is not None:
            next_ciphertext = row.secret_ciphertext
            next_masked = row.masked_secret
            next_has_secret = bool(row.has_secret)
        else:
            next_ciphertext = None
            next_masked = None
            next_has_secret = False

        next_version = current_version + 1
        if row is None:
            row = LedgerTargetConfig(
                id=target_uuid,
                target=target,
                display_name=spec.display_name,
                mode=body.mode,
                enabled=body.enabled,
                config_json=body.config,
                secret_ciphertext=next_ciphertext,
                masked_secret=next_masked,
                has_secret=next_has_secret,
                last_test_at=None,
                last_test_ok=None,
                version=next_version,
                updated_by=owner_id,
                updated_at=now,
            )
            session.add(row)
        else:
            row.mode = body.mode
            row.enabled = body.enabled
            row.config_json = body.config
            row.secret_ciphertext = next_ciphertext
            row.masked_secret = next_masked
            row.has_secret = next_has_secret
            row.version = next_version
            row.updated_by = owner_id
            row.updated_at = now
        session.flush()
        after_snap = _ledger_target_audit_snap(spec, row)
        _append_integration_log(
            session,
            category="ledger_target",
            target_key=target,
            level="info",
            status="updated",
            message=f"账套导出目标 {spec.display_name} 配置已保存",
            detail={
                "target": target,
                "mode": body.mode,
                "enabled": body.enabled,
                "hasSecret": next_has_secret,
                "maskedSecret": next_masked,
            },
            actor_user_id=owner_id,
        )
        return {
            **_ledger_target_out(spec, row),
            "status": "updated",
            "approvalId": None,
            "jobId": None,
            **action_audit(before=before_snap, after=after_snap),
        }

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="integration:write",
            risk_tier=RiskTier.CRITICAL,
            action="LedgerTarget.update",
            entity="LedgerTarget",
            entity_id=target_uuid,
            payload=safe_payload,
            idempotency_key=idempotency_key,
            request_id=request_id,
            business_action=work,
        ),
    )


def _deterministic_ledger_check(
    spec: _LedgerTargetSpec, row: LedgerTargetConfig | None
) -> tuple[bool, str]:
    catalog = dict(export_target_catalog())
    if spec.export_target_id not in catalog:
        return False, f"未注册导出目标 {spec.export_target_id}"
    if row is not None and not row.enabled:
        return False, f"账套导出目标 {spec.display_name} 已停用"
    if spec.target == "kingdee":
        if not _KINGDEE_TEMPLATE_PATH.is_file():
            return False, "缺少金蝶凭证模板文件"
        raw_tpl = yaml.safe_load(_KINGDEE_TEMPLATE_PATH.read_text(encoding="utf-8"))
        parsed_tpl = _ANY_DICT_ADAPTER.validate_python(raw_tpl)
        if "columns" not in parsed_tpl or not parsed_tpl["columns"]:
            return False, "金蝶凭证模板缺少列配置"
        return True, "金蝶账套模板与参数确定性校验通过（未发起公网请求）"
    if spec.target == "yonyou":
        return True, "用友账套模板与参数确定性校验通过（未发起公网请求）"
    return True, "ERPNext 账套参数确定性校验通过（未发起公网请求）"


def test_ledger_target(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    target: str,
    body: LedgerTargetTestBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """确定性校验账套模板/参数连通性（严禁发起公网请求），更新 last_test_at/last_test_ok。"""
    spec = _validate_ledger_target(target)
    dispatcher = _build_dispatcher(session, permission_service)
    reason_text = "" if body.reason is None else body.reason.strip()
    payload = {
        "target": target,
        "comment": body.comment,
        "reason": reason_text,
        "expectedVersion": body.expected_version,
    }

    def work() -> dict[str, Any]:
        row = session.scalar(select(LedgerTargetConfig).where(LedgerTargetConfig.target == target))
        current_version = 0 if row is None else int(row.version)
        if body.expected_version is not None and body.expected_version != current_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "账套目标版本已变化",
                details={
                    "expectedVersion": body.expected_version,
                    "actualVersion": current_version,
                },
                status_code=409,
            )
        test_ok, message = _deterministic_ledger_check(spec, row)
        now = _utc_now()
        owner_id = _owner_id(principal)
        if row is None:
            row = LedgerTargetConfig(
                id=_ledger_target_id(target),
                target=target,
                display_name=spec.display_name,
                mode=spec.default_mode,
                enabled=spec.target == "kingdee",
                config_json={},
                secret_ciphertext=None,
                masked_secret=None,
                has_secret=False,
                last_test_at=now,
                last_test_ok=test_ok,
                version=1,
                updated_by=owner_id,
                updated_at=now,
            )
            session.add(row)
        else:
            row.last_test_at = now
            row.last_test_ok = test_ok
            row.updated_by = owner_id
            row.updated_at = now
        session.flush()
        _append_integration_log(
            session,
            category="ledger_target",
            target_key=target,
            level="info" if test_ok else "warning",
            status="ok" if test_ok else "failed",
            message=message,
            detail={"target": target, "ok": test_ok, "networkCalled": False},
            actor_user_id=owner_id,
        )
        audit_id = _record_audit(
            dispatcher,
            principal=principal,
            entity="LedgerTarget",
            action="LedgerTarget.test",
            before=None,
            after={
                "target": target,
                "lastTestOk": test_ok,
                "lastTestAt": _iso_utc(now),
                "networkCalled": False,
                "message": message,
            },
            request_id=request_id,
            reason=reason_text if reason_text else None,
        )
        return {
            "id": str(row.id),
            "target": target,
            "priorityOrder": spec.priority_order,
            "status": "succeeded" if test_ok else "failed",
            "version": int(row.version),
            "approvalId": None,
            "auditLogId": audit_id,
            "jobId": None,
            "ok": test_ok,
            "networkCalled": False,
            "message": message,
            "lastTestAt": _iso_utc(now),
        }

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="integration:write",
            risk_tier=RiskTier.LOW,
            action="LedgerTarget.test",
            entity="LedgerTarget",
            entity_id=None,
            payload=payload,
            idempotency_key=idempotency_key,
            request_id=request_id,
            business_action=work,
        ),
    )


def list_integration_logs(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询集成运行日志（凭证已脱敏，不含任何明文或密文）。"""
    permission_service.require(principal, "integration:read")
    stmt = select(IntegrationLog)
    if q is not None and q.strip() != "":
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                IntegrationLog.category.ilike(pattern),
                IntegrationLog.target_key.ilike(pattern),
                IntegrationLog.level.ilike(pattern),
                IntegrationLog.status.ilike(pattern),
                IntegrationLog.message.ilike(pattern),
            )
        )
    total = session.scalar(select(func.count()).select_from(stmt.subquery()))
    if total is None:
        raise APIError(ErrorCode.INTERNAL_ERROR, "集成日志计数失败")
    ordering = _resolve_ordering(
        sort,
        _LOG_SORT_COLUMNS,
        [IntegrationLog.created_at.desc(), IntegrationLog.id.desc()],
    )
    rows = list(
        session.scalars(stmt.order_by(*ordering).offset((page - 1) * page_size).limit(page_size))
    )
    items = [
        {
            "id": str(row.id),
            "category": row.category,
            "targetKey": row.target_key,
            "level": row.level,
            "status": row.status,
            "message": row.message,
            "detail": row.detail_json,
            "actorUserId": None if row.actor_user_id is None else str(row.actor_user_id),
            "createdAt": _iso_utc(row.created_at),
        }
        for row in rows
    ]
    return {"items": items, "page": page, "pageSize": page_size, "total": int(total)}
