"""P1 全接口 × 21 角色 × AI 开关矩阵与数据范围/脱敏回归测试。"""

# 中文注释、文档字符串与提示文本沿用项目中文标点口径。
# ruff: noqa: RUF001, RUF002, RUF003

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.routers import _platform_common
from crosserp.approval.gateway import ApprovalGatewayImpl
from crosserp.auth.roles import Role
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.db.repo.imports import (
    insert_import_batch,
    insert_order_line,
    insert_raw_row,
    insert_settlement,
    insert_settlement_line,
)
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentUndo,
    AppUser,
    Brand,
    Bundle,
    Category,
    CleansingIssue,
    DedupCandidate,
    EntityVersion,
    FxRate,
    IamDataScopeRule,
    IamPermissionOverride,
    ImportBatch,
    Issue,
    Listing,
    MappingRule,
    ProfitSnapshot,
    ReconRun,
    Sku,
    SkuCost,
    SkuMapping,
    Store,
    UserRole,
    UserStoreGrant,
)
from crosserp.iam.catalog import load_role_templates
from crosserp.iam.service import IAMService
from crosserp.platform.audit import DefaultAuditRecorder
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app

P1_PREFIXES = (
    "/api/v1/catalog",
    "/api/v1/ingest",
    "/api/v1/entities",
    "/api/v1/finance",
)
_ORIGINAL_GET_PRINCIPAL = _platform_common.get_principal
_TEST_PASSWORD = "Matrix-test-password-123"
_OWNED_STORE_ROLES = frozenset(
    {"store_operator", "advertising", "customer_service", "external_viewer"}
)
_EMPTY_STORE_SCOPE_ROLES = frozenset(
    {
        "operations_manager",
        "product_developer",
        "purchaser",
        "warehouse_logistics",
        "cashier",
        "hr_admin",
        "employee",
        "department_manager",
    }
)


@dataclass(frozen=True)
class PreparedRequest:
    """单次 HTTP 请求参数包。"""

    path: str
    json: dict[str, Any] | None = None
    headers: dict[str, str] | None = None


@dataclass(frozen=True)
class OperationDriver:
    """单个 P1 OpenAPI 操作的泛化测试驱动配置。"""

    method: str
    path: str
    permission: str
    risk_tier: str
    success_status: int
    prepare: Callable[[Session, SeedContext, bool], PreparedRequest]
    scope_mode: str = "global"
    target_model: type[Any] | None = None
    extra_permissions: tuple[str, ...] = ()


@dataclass
class SeedContext:
    """测试基础种子与自增唯一计数上下文。"""

    store_a_id: UUID
    store_b_id: UUID
    brand_id: UUID
    category_id: UUID
    sku_a_id: UUID
    sku_a_code: str
    listing_a_id: UUID
    mapping_a_id: UUID
    bundle_a_id: UUID
    batch_a_id: UUID
    batch_clean_id: UUID
    cleansing_issue_a_id: UUID
    column_rule_id: UUID
    fee_rule_id: UUID
    settlement_a_id: UUID
    order_line_a_id: UUID
    recon_run_a_id: UUID
    recon_issue_a_id: UUID
    admin_user_id: UUID
    counter: int = 0

    def next_seq(self) -> int:
        self.counter += 1
        return self.counter

    def next_period(self) -> str:
        seq = self.next_seq()
        year = 2030 + (seq // 12)
        month = (seq % 12) + 1
        return f"{year:04d}-{month:02d}"


def _set_principal(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, principal: Principal | None
) -> None:
    if principal is None:
        app.dependency_overrides.pop(get_principal, None)
        monkeypatch.setattr(_platform_common, "get_principal", _ORIGINAL_GET_PRINCIPAL)
        return
    app.dependency_overrides[get_principal] = lambda: principal
    monkeypatch.setattr(_platform_common, "get_principal", lambda _request: principal)


def _create_role_user(
    session: Session,
    *,
    username: str,
    role_slug: str,
    granted_stores: tuple[UUID, ...] = (),
) -> AppUser:
    now = datetime.now(UTC)
    user = create_user(session, username=username, password=_TEST_PASSWORD, roles=())
    session.add(UserRole(user_id=user.id, role=role_slug, granted_at=now))
    for store_id in granted_stores:
        session.add(
            UserStoreGrant(
                user_id=user.id,
                store_id=store_id,
                granted_by=user.id,
                granted_at=now,
            )
        )
    session.flush()
    return user


def _allow_permissions(session: Session, user_id: UUID, *permissions: str) -> None:
    now = datetime.now(UTC)
    session.add_all(
        IamPermissionOverride(
            user_id=user_id,
            permission=permission,
            effect="allow",
            reason="matrix test grant",
            data_scopes=[],
            created_at=now,
        )
        for permission in permissions
    )


def _make_principal(
    user: AppUser,
    role_slug: str,
    *,
    agent: bool = False,
    agent_id: str = "p1-matrix-agent",
) -> Principal:
    return Principal(
        user_id=user.id,
        roles=frozenset({role_slug}),
        actor_type=ActorType.AGENT if agent else ActorType.HUMAN,
        agent_id=agent_id if agent else None,
        on_behalf_of=user.id if agent else None,
        channel="mcp" if agent else "web",
        run_id=f"run-{user.id.hex[:8]}" if agent else None,
    )


def _seed_store_data(session: Session, store: Store, prefix: str, owner_id: UUID) -> dict[str, Any]:
    now = datetime.now(UTC)
    sku_code = f"{prefix}-SKU"
    sku = Sku(
        id=uuid4(),
        store_id=store.id,
        platform_sku=f"{prefix}-PSKU",
        internal_sku=sku_code,
        title=f"{prefix} 商品",
        aliases_json=[],
        active=True,
        created_at=now,
        updated_at=now,
    )
    cost = SkuCost(
        id=uuid4(),
        internal_sku=sku_code,
        valid_from=datetime(2026, 10, 1, tzinfo=UTC),
        valid_to=datetime(2026, 11, 1, tzinfo=UTC),
        unit_cost=Decimal("15.5000"),
        currency="CNY",
        freight_per_unit=Decimal("2.2500"),
        period="2026-10",
        source="manual",
        status="effective",
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    listing = Listing(
        id=uuid4(),
        store_id=store.id,
        platform_sku=f"{prefix}-LIST",
        price=Decimal("29.9900"),
        currency=store.currency,
        status="active",
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    mapping = SkuMapping(
        id=uuid4(),
        store_id=store.id,
        platform_sku=f"{prefix}-MAP",
        internal_sku=sku_code,
        confidence="high",
        source="ai",
        state="suggested",
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    bundle = Bundle(
        id=uuid4(),
        bundle_sku=f"{prefix}-BND",
        components_json=[{"internalSku": sku_code, "qty": 1}],
        active=True,
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    batch = insert_import_batch(
        session,
        connector_id="sku",
        connector_version="v1",
        file_name=f"{prefix.lower()}.csv",
        file_sha256=uuid4().hex + uuid4().hex,
        imported_at=now,
    )
    batch.kind = "sku"
    batch.status = "cleansed"
    batch.mapping_rule_version = "matrix-sku-v1"
    batch.created_by = owner_id
    batch.landed_count = 1
    batch.valid_count = 1
    batch.row_count = 1
    raw = insert_raw_row(
        session,
        batch_id=batch.id,
        row_no=1,
        payload={
            "id": str(uuid4()),
            "storeId": str(store.id),
            "platformSku": f"{prefix}-RAW-P",
            "internalSku": f"{prefix}-RAW-I",
            "title": f"{prefix} 投射",
            "active": True,
        },
    )
    cleansing_issue = CleansingIssue(
        id=uuid4(),
        batch_id=batch.id,
        raw_record_id=raw.id,
        row_no=1,
        kind="sku_unmapped",
        field="sku",
        message=f"{prefix} 缺失映射",
        suggestion_json={"storeId": str(store.id)},
        status="open",
        money_impact=False,
        version=0,
        created_at=now,
        updated_at=now,
    )
    settlement = insert_settlement(
        session,
        store_id=store.id,
        platform="amazon",
        external_id=f"{prefix}-SET",
        period_start=datetime(2026, 10, 1, tzinfo=UTC),
        period_end=datetime(2026, 10, 14, tzinfo=UTC),
        deposit_date=None,
        total=Decimal("88.8800"),
        currency=store.currency,
        source_batch_id=batch.id,
    )
    insert_settlement_line(
        session,
        settlement_id=settlement.id,
        transaction_type="Order",
        order_id=f"{prefix}-ORD-1",
        order_item_code=None,
        sku=sku_code,
        qty=1,
        amount_type="ItemPrice",
        amount_description="Principal",
        amount=Decimal("88.8800"),
        posted_at=now,
        raw_row_id=raw.id,
    )
    order_line = insert_order_line(
        session,
        store_id=store.id,
        platform_order_id=f"{prefix}-ORD-1",
        order_item_id=None,
        platform_sku=f"{prefix}-PSKU",
        qty=1,
        order_date=now,
        item_price=Decimal("45.6700"),
        currency=store.currency,
        source_batch_id=batch.id,
        raw_row_id=raw.id,
    )
    snapshot = ProfitSnapshot(
        id=uuid4(),
        store_id=store.id,
        period="2026-10",
        internal_sku=sku_code,
        revenue=Decimal("100.0000"),
        fees=Decimal("10.0000"),
        refunds=Decimal("0.0000"),
        promotion=Decimal("0.0000"),
        cogs=Decimal("20.0000"),
        freight=Decimal("5.0000"),
        ads=Decimal("2.0000"),
        profit=Decimal("63.0000"),
        currency=store.currency,
        calc_version="profit-v1",
        inputs_hash=uuid4().hex + uuid4().hex,
        qty_sold=2,
        qty_refunded=0,
        qty_net=2,
        fx_rate=Decimal("7.2000"),
        profit_cny=Decimal("453.6000"),
        ads_included=True,
        status="ok",
    )
    recon_run = ReconRun(
        id=uuid4(),
        store_id=store.id,
        period="2026-10",
        as_of=now.date(),
        rule_set_version="v1",
        started_at=now,
        finished_at=now,
        status="done",
        groups_total=1,
        groups_matched=1,
        non_order_lines=0,
        created_by=str(owner_id),
    )
    recon_issue = Issue(
        id=uuid4(),
        kind="AMOUNT_MISMATCH",
        severity="error",
        detail_json={
            "store_id": str(store.id),
            "period": "2026-10",
            "diff": "3.4500",
            "source_ref": f"{prefix}-REF",
            "order_id": f"{prefix}-ORD-1",
            "sku": sku_code,
        },
        status="open",
        created_at=now,
        recon_run_id=recon_run.id,
    )
    session.add_all([sku, cost, listing, mapping, bundle, cleansing_issue, snapshot, recon_run])
    session.flush()
    session.add(recon_issue)
    for entity_type, entity_id in (
        ("Sku", sku.id),
        ("Listing", listing.id),
        ("SkuMapping", mapping.id),
        ("Bundle", bundle.id),
    ):
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type=entity_type,
                entity_id=str(entity_id),
                version=1,
                changed_at=now,
                actor_type="human",
                actor_id=owner_id,
                action_id=f"{entity_type}.create",
                after_json={"id": str(entity_id), "version": 1},
            )
        )
    session.flush()
    return {
        "sku": sku,
        "listing": listing,
        "mapping": mapping,
        "bundle": bundle,
        "batch": batch,
        "cleansing_issue": cleansing_issue,
        "settlement": settlement,
        "order_line": order_line,
        "recon_run": recon_run,
        "recon_issue": recon_issue,
    }


def _seed_context(session: Session) -> SeedContext:
    now = datetime.now(UTC)
    admin = _create_role_user(session, username="seed-admin", role_slug=Role.ADMIN.value)
    store_a = Store(
        id=uuid4(), platform="amazon", marketplace="US", name="Matrix-Store-A", currency="USD"
    )
    store_b = Store(
        id=uuid4(), platform="amazon", marketplace="DE", name="Matrix-Store-B", currency="EUR"
    )
    brand = Brand(
        id=uuid4(), name="MatrixBrand", active=True, version=1, created_at=now, updated_at=now
    )
    category = Category(
        id=uuid4(), name="MatrixCategory", active=True, version=1, created_at=now, updated_at=now
    )
    sku_rule = MappingRule(
        id=uuid4(),
        rule_key="matrix-sku",
        rule_version="matrix-sku-v1",
        kind="sku",
        body_json={"projection": {"entity": "Sku", "action": "Sku.create"}},
        status="active",
        verified=True,
        version=1,
        created_at=now,
        updated_at=now,
    )
    column_rule = MappingRule(
        id=uuid4(),
        rule_key="matrix-col",
        rule_version="v1",
        kind="column",
        body_json={"columns": {"orderId": "Order ID"}},
        status="active",
        verified=False,
        version=1,
        created_at=now,
        updated_at=now,
    )
    fee_rule = MappingRule(
        id=uuid4(),
        rule_key="matrix-fee",
        rule_version="v1",
        kind="fee",
        body_json={
            "amountType": "ItemFees",
            "amountDescription": "Commission",
            "feeCategory": "commission",
        },
        status="active",
        verified=False,
        version=1,
        created_at=now,
        updated_at=now,
    )
    brand_version = EntityVersion(
        id=uuid4(),
        entity_type="Brand",
        entity_id=str(brand.id),
        version=1,
        changed_at=now,
        actor_type="human",
        actor_id=admin.id,
        action_id="Brand.create",
        after_json={"id": str(brand.id), "name": brand.name},
    )
    category_version = EntityVersion(
        id=uuid4(),
        entity_type="Category",
        entity_id=str(category.id),
        version=1,
        changed_at=now,
        actor_type="human",
        actor_id=admin.id,
        action_id="Category.create",
        after_json={"id": str(category.id), "name": category.name},
    )
    session.add_all(
        [
            store_a,
            store_b,
            brand,
            category,
            sku_rule,
            column_rule,
            fee_rule,
            brand_version,
            category_version,
        ]
    )
    session.flush()
    a_data = _seed_store_data(session, store_a, "A", admin.id)
    clean_batch = insert_import_batch(
        session,
        connector_id="sku",
        connector_version="v1",
        file_name="clean-sku.csv",
        file_sha256=uuid4().hex + uuid4().hex,
        imported_at=now,
    )
    clean_batch.kind = "sku"
    clean_batch.status = "cleansed"
    clean_batch.mapping_rule_version = "matrix-sku-v1"
    clean_batch.created_by = admin.id
    clean_batch.landed_count = 1
    clean_batch.valid_count = 1
    clean_batch.row_count = 1
    insert_raw_row(
        session,
        batch_id=clean_batch.id,
        row_no=1,
        payload={
            "id": str(uuid4()),
            "storeId": str(store_a.id),
            "platformSku": "CLEAN-RAW-P",
            "internalSku": "CLEAN-RAW-I",
            "title": "无异常待投射",
            "active": True,
        },
    )
    session.flush()
    return SeedContext(
        store_a_id=store_a.id,
        store_b_id=store_b.id,
        brand_id=brand.id,
        category_id=category.id,
        sku_a_id=a_data["sku"].id,
        sku_a_code=a_data["sku"].internal_sku,
        listing_a_id=a_data["listing"].id,
        mapping_a_id=a_data["mapping"].id,
        bundle_a_id=a_data["bundle"].id,
        batch_a_id=a_data["batch"].id,
        batch_clean_id=clean_batch.id,
        cleansing_issue_a_id=a_data["cleansing_issue"].id,
        column_rule_id=column_rule.id,
        fee_rule_id=fee_rule.id,
        settlement_a_id=a_data["settlement"].id,
        order_line_a_id=a_data["order_line"].id,
        recon_run_a_id=a_data["recon_run"].id,
        recon_issue_a_id=a_data["recon_issue"].id,
        admin_user_id=admin.id,
    )


def _add_version(session: Session, entity_type: str, entity_id: UUID, owner_id: UUID) -> None:
    session.add(
        EntityVersion(
            id=uuid4(),
            entity_type=entity_type,
            entity_id=str(entity_id),
            version=1,
            changed_at=datetime.now(UTC),
            actor_type="human",
            actor_id=owner_id,
            action_id=f"{entity_type}.create",
            after_json={"id": str(entity_id), "version": 1},
        )
    )


def _mint_brand(session: Session, ctx: SeedContext) -> Brand:
    now = datetime.now(UTC)
    row = Brand(
        id=uuid4(),
        name=f"Brand-{ctx.next_seq()}",
        active=True,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    _add_version(session, "Brand", row.id, ctx.admin_user_id)
    session.flush()
    return row


def _mint_category(session: Session, ctx: SeedContext) -> Category:
    now = datetime.now(UTC)
    row = Category(
        id=uuid4(),
        name=f"Cat-{ctx.next_seq()}",
        active=True,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    _add_version(session, "Category", row.id, ctx.admin_user_id)
    session.flush()
    return row


def _mint_bundle(session: Session, ctx: SeedContext) -> Bundle:
    now = datetime.now(UTC)
    row = Bundle(
        id=uuid4(),
        bundle_sku=f"BND-M-{ctx.next_seq()}",
        components_json=[{"internalSku": ctx.sku_a_code, "qty": 1}],
        active=True,
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    _add_version(session, "Bundle", row.id, ctx.admin_user_id)
    session.flush()
    return row


def _mint_listing(session: Session, ctx: SeedContext) -> Listing:
    now = datetime.now(UTC)
    row = Listing(
        id=uuid4(),
        store_id=ctx.store_a_id,
        platform_sku=f"LIST-M-{ctx.next_seq()}",
        price=Decimal("19.9900"),
        currency="USD",
        status="active",
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    _add_version(session, "Listing", row.id, ctx.admin_user_id)
    session.flush()
    return row


def _mint_sku(session: Session, ctx: SeedContext) -> Sku:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    row = Sku(
        id=uuid4(),
        store_id=ctx.store_a_id,
        platform_sku=f"PSKU-M-{seq}",
        internal_sku=f"ISKU-M-{seq}",
        title=f"Sku-{seq}",
        aliases_json=[],
        active=True,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    _add_version(session, "Sku", row.id, ctx.admin_user_id)
    session.flush()
    return row


def _mint_mapping(session: Session, ctx: SeedContext) -> SkuMapping:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    row = SkuMapping(
        id=uuid4(),
        store_id=ctx.store_a_id,
        platform_sku=f"MAP-M-{seq}",
        internal_sku=ctx.sku_a_code,
        confidence="high",
        source="ai",
        state="suggested",
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    _add_version(session, "SkuMapping", row.id, ctx.admin_user_id)
    session.flush()
    return row


def _mint_rule(session: Session, ctx: SeedContext, kind: str) -> MappingRule:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    body = (
        {"columns": {"orderId": "Order ID"}}
        if kind == "column"
        else {
            "amountType": "ItemFees",
            "amountDescription": "Commission",
            "feeCategory": "commission",
        }
    )
    row = MappingRule(
        id=uuid4(),
        rule_key=f"rule-{kind}-{seq}",
        rule_version="v1",
        kind=kind,
        body_json=body,
        status="active",
        verified=False,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _mint_cleansing_batch(
    session: Session, ctx: SeedContext, *, with_issue: bool = False
) -> tuple[ImportBatch, CleansingIssue | None]:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    batch = insert_import_batch(
        session,
        connector_id="sku",
        connector_version="v1",
        file_name=f"batch-{seq}.csv",
        file_sha256=uuid4().hex + uuid4().hex,
        imported_at=now,
    )
    batch.kind = "sku"
    batch.status = "cleansed"
    batch.mapping_rule_version = "matrix-sku-v1"
    batch.created_by = ctx.admin_user_id
    batch.landed_count = 1
    batch.valid_count = 1
    batch.row_count = 1
    raw = insert_raw_row(
        session,
        batch_id=batch.id,
        row_no=1,
        payload={
            "id": str(uuid4()),
            "storeId": str(ctx.store_a_id),
            "platformSku": f"PRJ-P-{seq}",
            "internalSku": f"PRJ-I-{seq}",
            "title": f"投射-{seq}",
            "active": True,
        },
    )
    issue: CleansingIssue | None = None
    if with_issue:
        issue = CleansingIssue(
            id=uuid4(),
            batch_id=batch.id,
            raw_record_id=raw.id,
            row_no=1,
            kind="sku_unmapped",
            field="sku",
            message=f"清洗问题-{seq}",
            suggestion_json={"storeId": str(ctx.store_a_id)},
            status="open",
            money_impact=False,
            version=0,
            created_at=now,
            updated_at=now,
        )
        session.add(issue)
    session.flush()
    return batch, issue


def _mint_recon_issue(session: Session, ctx: SeedContext) -> Issue:
    seq = ctx.next_seq()
    issue = Issue(
        id=uuid4(),
        kind="AMOUNT_MISMATCH",
        severity="error",
        detail_json={
            "store_id": str(ctx.store_a_id),
            "period": "2026-10",
            "diff": "2.5000",
            "source_ref": f"ISSUE-{seq}",
            "order_id": f"ORD-{seq}",
            "sku": ctx.sku_a_code,
        },
        status="open",
        created_at=datetime.now(UTC),
        recon_run_id=ctx.recon_run_a_id,
    )
    session.add(issue)
    session.flush()
    return issue


def _static_get(
    path_builder: Callable[[SeedContext], str],
) -> Callable[[Session, SeedContext, bool], PreparedRequest]:
    def prepare(_session: Session, ctx: SeedContext, _authorized: bool) -> PreparedRequest:
        return PreparedRequest(path=path_builder(ctx))

    return prepare


def _prepare_brand_create(
    _session: Session, ctx: SeedContext, _authorized: bool
) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/catalog/brands",
        json={"name": f"NewBrand-{ctx.next_seq()}"},
        headers={"Idempotency-Key": f"idem-brand-c-{ctx.next_seq()}"},
    )


def _prepare_brand_update(session: Session, ctx: SeedContext, authorized: bool) -> PreparedRequest:
    brand_id = _mint_brand(session, ctx).id if authorized else ctx.brand_id
    return PreparedRequest(
        path=f"/api/v1/catalog/brands/{brand_id}",
        json={"name": f"UpdBrand-{ctx.next_seq()}", "expectedVersion": 1},
        headers={"Idempotency-Key": f"idem-brand-u-{ctx.next_seq()}"},
    )


def _prepare_brand_status(session: Session, ctx: SeedContext, authorized: bool) -> PreparedRequest:
    brand_id = _mint_brand(session, ctx).id if authorized else ctx.brand_id
    return PreparedRequest(
        path="/api/v1/catalog/brands/status",
        json={"ids": [str(brand_id)], "active": False, "expectedVersion": 1},
        headers={"Idempotency-Key": f"idem-brand-s-{ctx.next_seq()}"},
    )


def _prepare_bundle_create(
    _session: Session, ctx: SeedContext, _authorized: bool
) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/catalog/bundles",
        json={
            "bundleSku": f"BND-NEW-{ctx.next_seq()}",
            "components": [{"internalSku": ctx.sku_a_code, "qty": 1}],
        },
        headers={"Idempotency-Key": f"idem-bnd-c-{ctx.next_seq()}"},
    )


def _prepare_bundle_update(session: Session, ctx: SeedContext, authorized: bool) -> PreparedRequest:
    bundle_id = _mint_bundle(session, ctx).id if authorized else ctx.bundle_a_id
    return PreparedRequest(
        path=f"/api/v1/catalog/bundles/{bundle_id}",
        json={"bundleSku": f"BND-UPD-{ctx.next_seq()}", "expectedVersion": 1},
        headers={"Idempotency-Key": f"idem-bnd-u-{ctx.next_seq()}"},
    )


def _prepare_bundle_deactivate(
    session: Session, ctx: SeedContext, authorized: bool
) -> PreparedRequest:
    bundle_id = _mint_bundle(session, ctx).id if authorized else ctx.bundle_a_id
    return PreparedRequest(
        path="/api/v1/catalog/bundles/deactivate",
        json={"ids": [str(bundle_id)], "expectedVersion": 1},
        headers={"Idempotency-Key": f"idem-bnd-d-{ctx.next_seq()}"},
    )


def _prepare_category_create(
    _session: Session, ctx: SeedContext, _authorized: bool
) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/catalog/categories",
        json={"name": f"NewCat-{ctx.next_seq()}"},
        headers={"Idempotency-Key": f"idem-cat-c-{ctx.next_seq()}"},
    )


def _prepare_category_update(
    session: Session, ctx: SeedContext, authorized: bool
) -> PreparedRequest:
    cat_id = _mint_category(session, ctx).id if authorized else ctx.category_id
    return PreparedRequest(
        path=f"/api/v1/catalog/categories/{cat_id}",
        json={"name": f"UpdCat-{ctx.next_seq()}", "expectedVersion": 1},
        headers={"Idempotency-Key": f"idem-cat-u-{ctx.next_seq()}"},
    )


def _prepare_category_status(
    session: Session, ctx: SeedContext, authorized: bool
) -> PreparedRequest:
    cat_id = _mint_category(session, ctx).id if authorized else ctx.category_id
    return PreparedRequest(
        path="/api/v1/catalog/categories/status",
        json={"id": str(cat_id), "status": "inactive", "expectedVersion": 1},
        headers={"Idempotency-Key": f"idem-cat-s-{ctx.next_seq()}"},
    )


def _prepare_cost_create(_session: Session, ctx: SeedContext, _authorized: bool) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/catalog/costs",
        json={
            "internalSku": ctx.sku_a_code,
            "period": ctx.next_period(),
            "unitCost": {"amountMinor": 180000, "currency": "CNY"},
            "source": "manual",
        },
        headers={"Idempotency-Key": f"idem-cost-c-{ctx.next_seq()}"},
    )


def _prepare_listing_create(
    _session: Session, ctx: SeedContext, _authorized: bool
) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/catalog/listings",
        json={
            "storeId": str(ctx.store_a_id),
            "platformSku": f"LIST-NEW-{ctx.next_seq()}",
            "price": {"amountMinor": 250000, "currency": "USD"},
            "status": "active",
        },
        headers={"Idempotency-Key": f"idem-list-c-{ctx.next_seq()}"},
    )


def _prepare_listing_update(
    session: Session, ctx: SeedContext, authorized: bool
) -> PreparedRequest:
    listing_id = _mint_listing(session, ctx).id if authorized else ctx.listing_a_id
    return PreparedRequest(
        path=f"/api/v1/catalog/listings/{listing_id}",
        json={"status": "inactive", "expectedVersion": 1},
        headers={"Idempotency-Key": f"idem-list-u-{ctx.next_seq()}"},
    )


def _prepare_listing_status(
    session: Session, ctx: SeedContext, authorized: bool
) -> PreparedRequest:
    listing_id = _mint_listing(session, ctx).id if authorized else ctx.listing_a_id
    return PreparedRequest(
        path="/api/v1/catalog/listings/status",
        json={"ids": [str(listing_id)], "status": "inactive", "expectedVersion": 1},
        headers={"Idempotency-Key": f"idem-list-s-{ctx.next_seq()}"},
    )


def _prepare_mapping_create(
    _session: Session, ctx: SeedContext, _authorized: bool
) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/catalog/mappings",
        json={
            "storeId": str(ctx.store_a_id),
            "platformSku": f"MAP-NEW-{ctx.next_seq()}",
            "internalSku": ctx.sku_a_code,
            "confidence": "high",
        },
        headers={"Idempotency-Key": f"idem-map-c-{ctx.next_seq()}"},
    )


def _prepare_mapping_confirm(
    session: Session, ctx: SeedContext, authorized: bool
) -> PreparedRequest:
    mapping_id = _mint_mapping(session, ctx).id if authorized else ctx.mapping_a_id
    return PreparedRequest(
        path="/api/v1/catalog/mappings/confirm",
        json={"id": str(mapping_id), "expectedVersion": 1},
        headers={"Idempotency-Key": f"idem-map-cf-{ctx.next_seq()}"},
    )


def _prepare_sku_create(_session: Session, ctx: SeedContext, _authorized: bool) -> PreparedRequest:
    seq = ctx.next_seq()
    return PreparedRequest(
        path="/api/v1/catalog/skus",
        json={
            "storeId": str(ctx.store_a_id),
            "internalSku": f"NEW-ISKU-{seq}",
            "platformSku": f"NEW-PSKU-{seq}",
            "title": f"新商品-{seq}",
            "active": True,
        },
        headers={"Idempotency-Key": f"idem-sku-c-{seq}"},
    )


def _prepare_sku_update(session: Session, ctx: SeedContext, authorized: bool) -> PreparedRequest:
    sku_id = _mint_sku(session, ctx).id if authorized else ctx.sku_a_id
    return PreparedRequest(
        path=f"/api/v1/catalog/skus/{sku_id}",
        json={"title": f"已改商品-{ctx.next_seq()}"},
        headers={"Idempotency-Key": f"idem-sku-u-{ctx.next_seq()}"},
    )


def _prepare_sku_status(session: Session, ctx: SeedContext, authorized: bool) -> PreparedRequest:
    sku_id = _mint_sku(session, ctx).id if authorized else ctx.sku_a_id
    return PreparedRequest(
        path="/api/v1/catalog/skus/status",
        json={"ids": [str(sku_id)], "active": False},
        headers={"Idempotency-Key": f"idem-sku-s-{ctx.next_seq()}"},
    )


def _prepare_column_rule_update(
    session: Session, ctx: SeedContext, authorized: bool
) -> PreparedRequest:
    rule_id = _mint_rule(session, ctx, "column").id if authorized else ctx.column_rule_id
    return PreparedRequest(
        path=f"/api/v1/finance/column-maps/{rule_id}",
        json={"expectedVersion": 1, "body": {"columns": {"orderId": "订单号"}}},
        headers={"Idempotency-Key": f"idem-col-u-{ctx.next_seq()}"},
    )


def _prepare_ingest_rule_update(
    session: Session, ctx: SeedContext, authorized: bool
) -> PreparedRequest:
    rule_id = _mint_rule(session, ctx, "column").id if authorized else ctx.column_rule_id
    return PreparedRequest(
        path=f"/api/v1/ingest/mapping-rules/{rule_id}",
        json={"expectedVersion": 1, "body": {"columns": {"orderId": "订单号"}}},
        headers={"Idempotency-Key": f"idem-ing-u-{ctx.next_seq()}"},
    )


def _prepare_fee_map_confirm(
    session: Session, ctx: SeedContext, authorized: bool
) -> PreparedRequest:
    rule_id = _mint_rule(session, ctx, "fee").id if authorized else ctx.fee_rule_id
    return PreparedRequest(
        path=f"/api/v1/finance/fee-map/{rule_id}/confirm",
        json={"expectedVersion": 1},
        headers={"Idempotency-Key": f"idem-fee-cf-{ctx.next_seq()}"},
    )


def _prepare_fx_rate_create(
    _session: Session, ctx: SeedContext, _authorized: bool
) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/finance/fx-rates",
        json={
            "period": ctx.next_period(),
            "fromCcy": "USD",
            "toCcy": "CNY",
            "rate": "7.2345",
            "source": "pboc",
        },
        headers={"Idempotency-Key": f"idem-fx-c-{ctx.next_seq()}"},
    )


def _prepare_recon_run_create(
    _session: Session, ctx: SeedContext, _authorized: bool
) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/finance/recon-runs",
        json={"storeId": str(ctx.store_a_id), "period": "2026-10"},
        headers={"Idempotency-Key": f"idem-recon-c-{ctx.next_seq()}"},
    )


def _prepare_recon_issue_resolve(
    session: Session, ctx: SeedContext, authorized: bool
) -> PreparedRequest:
    issue_id = _mint_recon_issue(session, ctx).id if authorized else ctx.recon_issue_a_id
    return PreparedRequest(
        path=f"/api/v1/finance/issues/{issue_id}/resolve",
        json={"resolution": "explained", "reason": "平台差异已人工核对", "expectedVersion": 0},
        headers={"Idempotency-Key": f"idem-ri-r-{ctx.next_seq()}"},
    )


def _prepare_recon_issue_draft(
    session: Session, ctx: SeedContext, authorized: bool
) -> PreparedRequest:
    issue_id = _mint_recon_issue(session, ctx).id if authorized else ctx.recon_issue_a_id
    return PreparedRequest(
        path=f"/api/v1/finance/issues/{issue_id}/draft-voucher",
        json={"expectedVersion": 0, "reason": "生成调整凭证草稿"},
        headers={"Idempotency-Key": f"idem-ri-dv-{ctx.next_seq()}"},
    )


def _prepare_cleansing_resolve(
    session: Session, ctx: SeedContext, authorized: bool
) -> PreparedRequest:
    if authorized:
        batch, issue = _mint_cleansing_batch(session, ctx, with_issue=True)
        assert issue is not None
        batch_id, issue_id = batch.id, issue.id
    else:
        batch_id, issue_id = ctx.batch_a_id, ctx.cleansing_issue_a_id
    return PreparedRequest(
        path=f"/api/v1/ingest/batches/{batch_id}/issues/{issue_id}/resolve",
        json={"decision": "duplicate", "reason": "重复行忽略", "expectedVersion": 0},
        headers={"Idempotency-Key": f"idem-ci-r-{ctx.next_seq()}"},
    )


def _prepare_cleansing_escalate(
    session: Session, ctx: SeedContext, authorized: bool
) -> PreparedRequest:
    if authorized:
        batch, issue = _mint_cleansing_batch(session, ctx, with_issue=True)
        assert issue is not None
        batch_id, issue_id = batch.id, issue.id
    else:
        batch_id, issue_id = ctx.batch_a_id, ctx.cleansing_issue_a_id
    return PreparedRequest(
        path=f"/api/v1/ingest/batches/{batch_id}/issues/{issue_id}/escalate",
        json={"reason": "需人工核实", "expectedVersion": 0},
        headers={"Idempotency-Key": f"idem-ci-e-{ctx.next_seq()}"},
    )


def _prepare_batch_project(session: Session, ctx: SeedContext, authorized: bool) -> PreparedRequest:
    if authorized:
        batch, _ = _mint_cleansing_batch(session, ctx, with_issue=False)
        batch_id = batch.id
    else:
        batch_id = ctx.batch_clean_id
    return PreparedRequest(
        path=f"/api/v1/ingest/batches/{batch_id}/project",
        json={},
        headers={"Idempotency-Key": f"idem-prj-{ctx.next_seq()}"},
    )


def _prepare_batch_supersede(
    session: Session, ctx: SeedContext, authorized: bool
) -> PreparedRequest:
    if authorized:
        old_batch, _ = _mint_cleansing_batch(session, ctx, with_issue=False)
        old_batch.status = "projected"
        new_batch, _ = _mint_cleansing_batch(session, ctx, with_issue=False)
        session.flush()
        old_id, new_id = old_batch.id, new_batch.id
    else:
        old_id, new_id = ctx.batch_a_id, ctx.batch_a_id
    return PreparedRequest(
        path=f"/api/v1/ingest/batches/{old_id}/supersede",
        json={"newBatchId": str(new_id), "expectedVersion": 1},
        headers={"Idempotency-Key": f"idem-sup-{ctx.next_seq()}"},
    )


OPERATION_DRIVERS: dict[tuple[str, str], OperationDriver] = {
    # catalog (28)
    ("GET", "/api/v1/catalog/brands"): OperationDriver(
        "GET",
        "/api/v1/catalog/brands",
        "brand:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/catalog/brands"),
    ),
    ("POST", "/api/v1/catalog/brands"): OperationDriver(
        "POST", "/api/v1/catalog/brands", "brand:create", "medium", 201, _prepare_brand_create
    ),
    ("PATCH", "/api/v1/catalog/brands/{id}"): OperationDriver(
        "PATCH", "/api/v1/catalog/brands/{id}", "brand:write", "medium", 200, _prepare_brand_update
    ),
    ("POST", "/api/v1/catalog/brands/status"): OperationDriver(
        "POST", "/api/v1/catalog/brands/status", "brand:write", "medium", 200, _prepare_brand_status
    ),
    ("GET", "/api/v1/catalog/bundles"): OperationDriver(
        "GET",
        "/api/v1/catalog/bundles",
        "item:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/catalog/bundles"),
    ),
    ("POST", "/api/v1/catalog/bundles"): OperationDriver(
        "POST", "/api/v1/catalog/bundles", "item:write", "medium", 201, _prepare_bundle_create
    ),
    ("PATCH", "/api/v1/catalog/bundles/{id}"): OperationDriver(
        "PATCH",
        "/api/v1/catalog/bundles/{id}",
        "item:write",
        "medium",
        200,
        _prepare_bundle_update,
        scope_mode="store_detail",
    ),
    ("POST", "/api/v1/catalog/bundles/deactivate"): OperationDriver(
        "POST",
        "/api/v1/catalog/bundles/deactivate",
        "item:delete",
        "critical",
        200,
        _prepare_bundle_deactivate,
        scope_mode="store_detail",
    ),
    ("GET", "/api/v1/catalog/categories"): OperationDriver(
        "GET",
        "/api/v1/catalog/categories",
        "item_group:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/catalog/categories"),
    ),
    ("POST", "/api/v1/catalog/categories"): OperationDriver(
        "POST",
        "/api/v1/catalog/categories",
        "item_group:create",
        "medium",
        201,
        _prepare_category_create,
    ),
    ("PATCH", "/api/v1/catalog/categories/{id}"): OperationDriver(
        "PATCH",
        "/api/v1/catalog/categories/{id}",
        "item_group:write",
        "medium",
        200,
        _prepare_category_update,
    ),
    ("POST", "/api/v1/catalog/categories/status"): OperationDriver(
        "POST",
        "/api/v1/catalog/categories/status",
        "item_group:write",
        "medium",
        200,
        _prepare_category_status,
    ),
    ("GET", "/api/v1/catalog/costs"): OperationDriver(
        "GET",
        "/api/v1/catalog/costs",
        "item:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/catalog/costs"),
    ),
    ("POST", "/api/v1/catalog/costs"): OperationDriver(
        "POST",
        "/api/v1/catalog/costs",
        "item:write",
        "high",
        201,
        _prepare_cost_create,
        scope_mode="store_write",
        target_model=SkuCost,
    ),
    ("GET", "/api/v1/catalog/listings"): OperationDriver(
        "GET",
        "/api/v1/catalog/listings",
        "listing:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/catalog/listings"),
    ),
    ("GET", "/api/v1/catalog/listings/{id}"): OperationDriver(
        "GET",
        "/api/v1/catalog/listings/{id}",
        "listing:read",
        "none",
        200,
        _static_get(lambda ctx: f"/api/v1/catalog/listings/{ctx.listing_a_id}"),
        scope_mode="store_detail",
    ),
    ("POST", "/api/v1/catalog/listings"): OperationDriver(
        "POST",
        "/api/v1/catalog/listings",
        "listing:create",
        "medium",
        201,
        _prepare_listing_create,
        scope_mode="store_write",
    ),
    ("PATCH", "/api/v1/catalog/listings/{id}"): OperationDriver(
        "PATCH",
        "/api/v1/catalog/listings/{id}",
        "listing:write",
        "medium",
        200,
        _prepare_listing_update,
        scope_mode="store_detail",
    ),
    ("POST", "/api/v1/catalog/listings/status"): OperationDriver(
        "POST",
        "/api/v1/catalog/listings/status",
        "listing:write",
        "medium",
        200,
        _prepare_listing_status,
        scope_mode="store_detail",
    ),
    ("GET", "/api/v1/catalog/lookups"): OperationDriver(
        "GET",
        "/api/v1/catalog/lookups",
        "item:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/catalog/lookups"),
    ),
    ("GET", "/api/v1/catalog/mappings"): OperationDriver(
        "GET",
        "/api/v1/catalog/mappings",
        "listing:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/catalog/mappings"),
    ),
    ("POST", "/api/v1/catalog/mappings"): OperationDriver(
        "POST",
        "/api/v1/catalog/mappings",
        "item:write",
        "medium",
        201,
        _prepare_mapping_create,
        scope_mode="store_detail",
    ),
    ("POST", "/api/v1/catalog/mappings/confirm"): OperationDriver(
        "POST",
        "/api/v1/catalog/mappings/confirm",
        "item:write",
        "high",
        200,
        _prepare_mapping_confirm,
        scope_mode="store_write",
        target_model=SkuMapping,
    ),
    ("GET", "/api/v1/catalog/skus"): OperationDriver(
        "GET",
        "/api/v1/catalog/skus",
        "item:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/catalog/skus"),
    ),
    ("GET", "/api/v1/catalog/skus/{id}"): OperationDriver(
        "GET",
        "/api/v1/catalog/skus/{id}",
        "item:read",
        "none",
        200,
        _static_get(lambda ctx: f"/api/v1/catalog/skus/{ctx.sku_a_id}"),
        scope_mode="store_detail",
    ),
    ("POST", "/api/v1/catalog/skus"): OperationDriver(
        "POST",
        "/api/v1/catalog/skus",
        "item:create",
        "medium",
        201,
        _prepare_sku_create,
        scope_mode="store_write",
    ),
    ("PATCH", "/api/v1/catalog/skus/{id}"): OperationDriver(
        "PATCH",
        "/api/v1/catalog/skus/{id}",
        "item:write",
        "medium",
        200,
        _prepare_sku_update,
        scope_mode="store_write",
    ),
    ("POST", "/api/v1/catalog/skus/status"): OperationDriver(
        "POST",
        "/api/v1/catalog/skus/status",
        "item:write",
        "medium",
        200,
        _prepare_sku_status,
        scope_mode="store_write",
    ),
    # entities (3)
    ("GET", "/api/v1/entities/{type}/{id}/lineage"): OperationDriver(
        "GET",
        "/api/v1/entities/{type}/{id}/lineage",
        "authenticated",
        "none",
        200,
        _static_get(lambda ctx: f"/api/v1/entities/Brand/{ctx.brand_id}/lineage"),
    ),
    ("GET", "/api/v1/entities/{type}/{id}/versions"): OperationDriver(
        "GET",
        "/api/v1/entities/{type}/{id}/versions",
        "authenticated",
        "none",
        200,
        _static_get(lambda ctx: f"/api/v1/entities/Brand/{ctx.brand_id}/versions"),
    ),
    ("GET", "/api/v1/entities/{type}/{id}/versions/{version}"): OperationDriver(
        "GET",
        "/api/v1/entities/{type}/{id}/versions/{version}",
        "authenticated",
        "none",
        200,
        _static_get(lambda ctx: f"/api/v1/entities/Brand/{ctx.brand_id}/versions/1"),
    ),
    # finance (23 in matrix + 1 in NON_APPLICABLE_OPERATIONS)
    ("GET", "/api/v1/finance/accounts"): OperationDriver(
        "GET",
        "/api/v1/finance/accounts",
        "report:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/finance/accounts"),
    ),
    ("GET", "/api/v1/finance/column-maps"): OperationDriver(
        "GET",
        "/api/v1/finance/column-maps",
        "integration:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/finance/column-maps"),
    ),
    ("GET", "/api/v1/finance/column-maps/{id}"): OperationDriver(
        "GET",
        "/api/v1/finance/column-maps/{id}",
        "integration:read",
        "none",
        200,
        _static_get(lambda ctx: f"/api/v1/finance/column-maps/{ctx.column_rule_id}"),
    ),
    ("PUT", "/api/v1/finance/column-maps/{id}"): OperationDriver(
        "PUT",
        "/api/v1/finance/column-maps/{id}",
        "integration:write",
        "high",
        200,
        _prepare_column_rule_update,
        target_model=MappingRule,
    ),
    ("GET", "/api/v1/finance/exports"): OperationDriver(
        "GET",
        "/api/v1/finance/exports",
        "report:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/finance/exports"),
    ),
    ("GET", "/api/v1/finance/fee-map"): OperationDriver(
        "GET",
        "/api/v1/finance/fee-map",
        "integration:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/finance/fee-map"),
    ),
    ("POST", "/api/v1/finance/fee-map/{id}/confirm"): OperationDriver(
        "POST",
        "/api/v1/finance/fee-map/{id}/confirm",
        "integration:write",
        "high",
        200,
        _prepare_fee_map_confirm,
        target_model=MappingRule,
    ),
    ("GET", "/api/v1/finance/fx-rates"): OperationDriver(
        "GET",
        "/api/v1/finance/fx-rates",
        "report:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/finance/fx-rates"),
    ),
    ("POST", "/api/v1/finance/fx-rates"): OperationDriver(
        "POST",
        "/api/v1/finance/fx-rates",
        "integration:write",
        "high",
        200,
        _prepare_fx_rate_create,
        target_model=FxRate,
    ),
    ("GET", "/api/v1/finance/imports"): OperationDriver(
        "GET",
        "/api/v1/finance/imports",
        "integration:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/finance/imports"),
    ),
    ("GET", "/api/v1/finance/imports/{id}"): OperationDriver(
        "GET",
        "/api/v1/finance/imports/{id}",
        "integration:read",
        "none",
        200,
        _static_get(lambda ctx: f"/api/v1/finance/imports/{ctx.batch_a_id}"),
        scope_mode="store_detail",
    ),
    ("GET", "/api/v1/finance/issues"): OperationDriver(
        "GET",
        "/api/v1/finance/issues",
        "report:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/finance/issues"),
    ),
    ("GET", "/api/v1/finance/issues/{id}"): OperationDriver(
        "GET",
        "/api/v1/finance/issues/{id}",
        "report:read",
        "none",
        200,
        _static_get(lambda ctx: f"/api/v1/finance/issues/{ctx.recon_issue_a_id}"),
        scope_mode="store_detail",
    ),
    ("POST", "/api/v1/finance/issues/{id}/draft-voucher"): OperationDriver(
        "POST",
        "/api/v1/finance/issues/{id}/draft-voucher",
        "journal_entry:create",
        "high",
        200,
        _prepare_recon_issue_draft,
        scope_mode="store_write",
        target_model=Issue,
    ),
    ("POST", "/api/v1/finance/issues/{id}/resolve"): OperationDriver(
        "POST",
        "/api/v1/finance/issues/{id}/resolve",
        "integration:write",
        "medium",
        200,
        _prepare_recon_issue_resolve,
        scope_mode="store_write",
    ),
    ("GET", "/api/v1/finance/profit"): OperationDriver(
        "GET",
        "/api/v1/finance/profit",
        "report:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/finance/profit"),
    ),
    ("GET", "/api/v1/finance/profit/sku/{internalSku}"): OperationDriver(
        "GET",
        "/api/v1/finance/profit/sku/{internalSku}",
        "report:read",
        "none",
        200,
        _static_get(lambda ctx: f"/api/v1/finance/profit/sku/{ctx.sku_a_code}"),
        scope_mode="store_detail",
    ),
    ("GET", "/api/v1/finance/recon-runs"): OperationDriver(
        "GET",
        "/api/v1/finance/recon-runs",
        "report:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/finance/recon-runs"),
    ),
    ("POST", "/api/v1/finance/recon-runs"): OperationDriver(
        "POST",
        "/api/v1/finance/recon-runs",
        "integration:write",
        "low",
        200,
        _prepare_recon_run_create,
        scope_mode="period_and_store_write",
    ),
    ("GET", "/api/v1/finance/recon-runs/{id}"): OperationDriver(
        "GET",
        "/api/v1/finance/recon-runs/{id}",
        "report:read",
        "none",
        200,
        _static_get(lambda ctx: f"/api/v1/finance/recon-runs/{ctx.recon_run_a_id}"),
        scope_mode="period_and_store_detail",
    ),
    ("GET", "/api/v1/finance/rows/{table}/{id}"): OperationDriver(
        "GET",
        "/api/v1/finance/rows/{table}/{id}",
        "integration:read",
        "none",
        200,
        _static_get(lambda ctx: f"/api/v1/finance/rows/order_line/{ctx.order_line_a_id}"),
        scope_mode="store_detail",
    ),
    ("GET", "/api/v1/finance/settlements"): OperationDriver(
        "GET",
        "/api/v1/finance/settlements",
        "report:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/finance/settlements"),
    ),
    ("GET", "/api/v1/finance/settlements/{id}"): OperationDriver(
        "GET",
        "/api/v1/finance/settlements/{id}",
        "report:read",
        "none",
        200,
        _static_get(lambda ctx: f"/api/v1/finance/settlements/{ctx.settlement_a_id}"),
        scope_mode="store_detail",
    ),
    # ingest (11 in matrix + 1 in NON_APPLICABLE_OPERATIONS)
    ("GET", "/api/v1/ingest/batches"): OperationDriver(
        "GET",
        "/api/v1/ingest/batches",
        "integration:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/ingest/batches"),
    ),
    ("GET", "/api/v1/ingest/batches/{id}"): OperationDriver(
        "GET",
        "/api/v1/ingest/batches/{id}",
        "integration:read",
        "none",
        200,
        _static_get(lambda ctx: f"/api/v1/ingest/batches/{ctx.batch_a_id}"),
    ),
    ("GET", "/api/v1/ingest/batches/{id}/issues"): OperationDriver(
        "GET",
        "/api/v1/ingest/batches/{id}/issues",
        "integration:read",
        "none",
        200,
        _static_get(lambda ctx: f"/api/v1/ingest/batches/{ctx.batch_a_id}/issues"),
    ),
    ("POST", "/api/v1/ingest/batches/{id}/issues/{issueId}/escalate"): OperationDriver(
        "POST",
        "/api/v1/ingest/batches/{id}/issues/{issueId}/escalate",
        "integration:import",
        "medium",
        200,
        _prepare_cleansing_escalate,
    ),
    ("POST", "/api/v1/ingest/batches/{id}/issues/{issueId}/resolve"): OperationDriver(
        "POST",
        "/api/v1/ingest/batches/{id}/issues/{issueId}/resolve",
        "integration:import",
        "medium",
        200,
        _prepare_cleansing_resolve,
    ),
    ("POST", "/api/v1/ingest/batches/{id}/project"): OperationDriver(
        "POST",
        "/api/v1/ingest/batches/{id}/project",
        "integration:import",
        "medium",
        200,
        _prepare_batch_project,
        extra_permissions=("item:create",),
    ),
    ("GET", "/api/v1/ingest/batches/{id}/raw-records"): OperationDriver(
        "GET",
        "/api/v1/ingest/batches/{id}/raw-records",
        "integration:read",
        "none",
        200,
        _static_get(lambda ctx: f"/api/v1/ingest/batches/{ctx.batch_a_id}/raw-records"),
    ),
    ("POST", "/api/v1/ingest/batches/{id}/supersede"): OperationDriver(
        "POST",
        "/api/v1/ingest/batches/{id}/supersede",
        "integration:import",
        "critical",
        200,
        _prepare_batch_supersede,
    ),
    ("GET", "/api/v1/ingest/dedup-candidates"): OperationDriver(
        "GET",
        "/api/v1/ingest/dedup-candidates",
        "integration:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/ingest/dedup-candidates"),
    ),
    ("GET", "/api/v1/ingest/mapping-rules"): OperationDriver(
        "GET",
        "/api/v1/ingest/mapping-rules",
        "integration:read",
        "none",
        200,
        _static_get(lambda _ctx: "/api/v1/ingest/mapping-rules"),
    ),
    ("PUT", "/api/v1/ingest/mapping-rules/{id}"): OperationDriver(
        "PUT",
        "/api/v1/ingest/mapping-rules/{id}",
        "integration:write",
        "high",
        200,
        _prepare_ingest_rule_update,
        target_model=MappingRule,
    ),
}

NON_APPLICABLE_OPERATIONS: dict[tuple[str, str], str] = {
    ("POST", "/api/v1/ingest/dedup-candidates/{id}/merge"): (
        "除 integration:write 外还依赖具体实体写权限(如 sku:write)，21 个预置角色均不含 sku:write，"
        "需通过 IamPermissionOverride 单独授权后在专向真实 HTTP 测试中验证。"
    ),
    ("POST", "/api/v1/finance/imports"): (
        "需上传 multipart/form-data 结算原件并经由唯一 fileSha256 去重与连接器格式识别，"
        "需在专向真实 HTTP 测试中构造真实 TSV 原件并校验权限/店铺范围/AI/撤销。"
    ),
}


_P3_FINANCE_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/v1/finance/settlements/{id}/split"),
        ("POST", "/api/v1/finance/settlements/{id}/split/draft-voucher"),
        ("POST", "/api/v1/finance/issues/{id}/tag"),
        ("GET", "/api/v1/finance/ar"),
        ("GET", "/api/v1/finance/ar/aging"),
        ("GET", "/api/v1/finance/ap"),
        ("GET", "/api/v1/finance/ap/aging"),
        ("GET", "/api/v1/finance/clearing"),
        ("POST", "/api/v1/finance/clearing/submit"),
        ("GET", "/api/v1/finance/cash"),
        ("GET", "/api/v1/finance/vouchers"),
        ("GET", "/api/v1/finance/vouchers/{id}"),
        ("PATCH", "/api/v1/finance/vouchers/{id}"),
        ("POST", "/api/v1/finance/vouchers/{id}/submit"),
        ("POST", "/api/v1/finance/vouchers/from-profit"),
        ("POST", "/api/v1/finance/vouchers/from-order"),
        ("GET", "/api/v1/finance/voucher-rules"),
        ("POST", "/api/v1/finance/vouchers/{id}/exports"),
        ("POST", "/api/v1/finance/vouchers/{id}/reverse"),
    }
)


def _discover_p1_operations(api_database: str) -> dict[tuple[str, str], dict[str, Any]]:
    app = create_app(api_database)
    spec = app.openapi()
    discovered: dict[tuple[str, str], dict[str, Any]] = {}
    for path, path_item in spec["paths"].items():
        if not path.startswith(P1_PREFIXES):
            continue
        for method in ("get", "post", "put", "patch", "delete"):
            if method in path_item:
                key = (method.upper(), path)
                if key in _P3_FINANCE_OPERATIONS:
                    continue
                operation = path_item[method]
                discovered[key] = operation["x-crosserp"]
    return discovered


def _expected_status(
    driver: OperationDriver, role_slug: str, role_permissions: frozenset[str], *, is_agent: bool
) -> int:
    has_permission = (
        driver.permission == "authenticated" or driver.permission in role_permissions
    ) and all(perm in role_permissions for perm in driver.extra_permissions)
    if not has_permission:
        return 404
    if is_agent and driver.risk_tier == "critical":
        return 403
    if driver.scope_mode == "store_detail" and role_slug in _EMPTY_STORE_SCOPE_ROLES:
        return 404
    if driver.scope_mode == "store_write" and role_slug in _EMPTY_STORE_SCOPE_ROLES:
        return 403
    if driver.scope_mode == "period_and_store_detail" and (
        role_slug in _EMPTY_STORE_SCOPE_ROLES or role_slug in _OWNED_STORE_ROLES
    ):
        return 404
    if driver.scope_mode == "period_and_store_write" and (
        role_slug in _EMPTY_STORE_SCOPE_ROLES or role_slug in _OWNED_STORE_ROLES
    ):
        return 403
    return driver.success_status


def _send(client: TestClient, method: str, req: PreparedRequest):
    kwargs: dict[str, Any] = {}
    if req.json is not None:
        kwargs["json"] = req.json
    if req.headers is not None:
        kwargs["headers"] = req.headers
    return client.request(method, req.path, **kwargs)


def test_p1_operations_inventory_complete(api_database: str) -> None:
    """RF-1: 全部 67 个 P1 接口均有 x-crosserp 元数据并被显式覆盖。"""
    discovered = _discover_p1_operations(api_database)
    assert len(discovered) >= 64
    assert len(discovered) == 67
    by_prefix = {
        prefix: sum(1 for _m, path in discovered if path.startswith(prefix))
        for prefix in P1_PREFIXES
    }
    assert by_prefix == {
        "/api/v1/catalog": 28,
        "/api/v1/ingest": 12,
        "/api/v1/entities": 3,
        "/api/v1/finance": 24,
    }
    for key, meta in discovered.items():
        assert meta["entity"], f"缺少 entity: {key}"
        assert meta["action"], f"缺少 action: {key}"
        assert meta["permission"], f"缺少 permission: {key}"
        assert meta["riskTier"] in {"none", "low", "medium", "high", "critical"}, key
    driver_keys = set(OPERATION_DRIVERS)
    non_app_keys = set(NON_APPLICABLE_OPERATIONS)
    assert driver_keys.isdisjoint(non_app_keys)
    assert driver_keys | non_app_keys == set(discovered)
    for key, reason in NON_APPLICABLE_OPERATIONS.items():
        assert reason.strip(), f"NON_APPLICABLE_OPERATIONS 缺少理由: {key}"
    assert len(_P3_FINANCE_OPERATIONS) == 19
    assert _P3_FINANCE_OPERATIONS.isdisjoint(driver_keys | non_app_keys)


_ACCOUNTS_YAML = """
accounts:
  sales_revenue: {code: "6001", name: "销售收入", direction: credit}
  platform_fee: {code: "6601", name: "平台费用", direction: debit}
  ad_cost: {code: "6602", name: "广告费", direction: debit}
  fx_diff: {code: "6603", name: "汇兑差", direction: either}
  platform_receivable: {code: "1122", name: "平台应收", direction: either}
  bank_deposit: {code: "1002", name: "银行存款", direction: debit}
  refund_revenue: {code: "600101", name: "主营业务收入冲减", direction: debit}
  refund_fee: {code: "660101", name: "平台费用冲回", direction: credit}
"""


def test_p1_21_roles_and_ai_http_matrix(
    json_client: TestClient, api_engine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """全 P1 接口 × 21 角色 × 真人/AI 开启/AI 关闭真实 HTTP 与执行器回归矩阵。"""
    accounts_path = tmp_path / "accounts.yaml"
    accounts_path.write_text(_ACCOUNTS_YAML, encoding="utf-8")
    monkeypatch.setenv("CROSSERP_ACCOUNTS_FILE", str(accounts_path))
    app = json_client.app
    iam = IAMService(api_engine)
    expected_roles = {role.value for role in Role} | set(load_role_templates())
    assert len(expected_roles) == 21
    assert set(iam.roles) == expected_roles

    with Session(api_engine) as session, session.begin():
        ctx = _seed_context(session)
        seeded_users: dict[str, AppUser] = {}
        for slug in sorted(expected_roles):
            granted = (ctx.store_a_id,) if slug in _OWNED_STORE_ROLES else ()
            user = _create_role_user(
                session, username=f"m-{slug}", role_slug=slug, granted_stores=granted
            )
            seeded_users[slug] = user
            session.expunge(user)
    role_users: dict[str, tuple[AppUser, frozenset[str]]] = {
        slug: (user, iam.current_permissions(_make_principal(user, slug)))
        for slug, user in seeded_users.items()
    }

    # 1) 未登录 401 检查（全部 65 个矩阵接口）
    _set_principal(app, monkeypatch, None)
    fallback_reqs: dict[tuple[str, str], PreparedRequest] = {}
    with Session(api_engine) as session:
        for key, driver in OPERATION_DRIVERS.items():
            req = driver.prepare(session, ctx, False)
            fallback_reqs[key] = req
            resp = _send(json_client, driver.method, req)
            assert resp.status_code == 401, (driver.method, driver.path, resp.text)
            assert resp.json()["code"] == "AUTH_REQUIRED"

    # 2) 21 角色 × 真人(Human) & AI 开启(Agent, on_behalf_of=user.id)
    for slug in sorted(expected_roles):
        user, perms = role_users[slug]
        for is_agent in (False, True):
            principal = _make_principal(user, slug, agent=is_agent)
            _set_principal(app, monkeypatch, principal)
            for key, driver in OPERATION_DRIVERS.items():
                expected = _expected_status(driver, slug, perms, is_agent=is_agent)
                needs_fresh = expected in {200, 201} or (is_agent and expected == 403)
                undo_before = 0
                target_count_before: int | None = None
                if needs_fresh:
                    with Session(api_engine) as session, session.begin():
                        req = driver.prepare(session, ctx, True)
                        if is_agent and driver.risk_tier == "medium":
                            undo_before = int(
                                session.scalar(select(func.count()).select_from(AgentUndo)) or 0
                            )
                        if (
                            is_agent
                            and driver.risk_tier == "high"
                            and driver.target_model is not None
                        ):
                            target_count_before = int(
                                session.scalar(
                                    select(func.count()).select_from(driver.target_model)
                                )
                                or 0
                            )
                else:
                    req = fallback_reqs[key]
                resp = _send(json_client, driver.method, req)
                assert resp.status_code == expected, (
                    slug,
                    is_agent,
                    driver.method,
                    driver.path,
                    resp.status_code,
                    resp.text,
                )
                if expected == 403:
                    body = resp.json()
                    if is_agent and driver.risk_tier == "critical":
                        assert body["code"] == "AI_AUTONOMY_CAPPED", body
                    else:
                        assert body["code"] == "DATA_SCOPE_DENIED", body
                elif expected in {200, 201}:
                    if is_agent and driver.risk_tier == "medium":
                        with Session(api_engine) as check:
                            undo_after = int(
                                check.scalar(select(func.count()).select_from(AgentUndo)) or 0
                            )
                        assert undo_after >= undo_before + 1, (slug, driver.method, driver.path)
                    elif is_agent and driver.risk_tier == "high":
                        payload = resp.json()
                        assert payload["applied"] is False, (driver.path, payload)
                        assert payload["state"] == "awaiting_initiator", (driver.path, payload)
                        if driver.target_model is not None and target_count_before is not None:
                            with Session(api_engine) as check:
                                target_count_after = int(
                                    check.scalar(
                                        select(func.count()).select_from(driver.target_model)
                                    )
                                    or 0
                                )
                            if driver.method == "POST" and driver.target_model in {SkuCost, FxRate}:
                                assert target_count_after == target_count_before

    # 3) 中风险 Agent 执行后通过真实 HTTP 撤销，并确认 Agent 自己无权调用撤销
    admin_user, _ = role_users[Role.ADMIN.value]
    admin_agent = _make_principal(admin_user, Role.ADMIN.value, agent=True)
    admin_human = _make_principal(admin_user, Role.ADMIN.value, agent=False)
    _set_principal(app, monkeypatch, admin_agent)
    with Session(api_engine) as session, session.begin():
        undo_brand = _mint_brand(session, ctx)
        undo_brand_id = undo_brand.id
        old_name = undo_brand.name
    patched = json_client.patch(
        f"/api/v1/catalog/brands/{undo_brand_id}",
        json={"name": "AI暂改品牌名", "expectedVersion": 1},
        headers={"Idempotency-Key": "p1-matrix-undo-brand"},
    )
    assert patched.status_code == 200, patched.text
    undo_id = patched.json()["undoId"]
    agent_undo_blocked = json_client.post(f"/api/v1/agent/suggestions/{undo_id}/undo")
    assert agent_undo_blocked.status_code == 403
    assert agent_undo_blocked.json()["code"] == "AI_AUTONOMY_CAPPED"
    _set_principal(app, monkeypatch, admin_human)
    undone = json_client.post(f"/api/v1/agent/suggestions/{undo_id}/undo")
    assert undone.status_code == 200, undone.text
    assert undone.json()["undone"] is True
    with Session(api_engine) as check:
        restored = check.get(Brand, undo_brand_id)
        assert restored is not None and restored.name == old_name

    # 4) 高风险 Agent 提交审批后未确认前不变，发起人确认后生效
    _set_principal(app, monkeypatch, admin_agent)
    high_period = ctx.next_period()
    cost_resp = json_client.post(
        "/api/v1/catalog/costs",
        json={
            "internalSku": ctx.sku_a_code,
            "period": high_period,
            "unitCost": {"amountMinor": 333000, "currency": "CNY"},
            "source": "manual",
        },
        headers={"Idempotency-Key": "p1-matrix-high-cost"},
    )
    assert cost_resp.status_code == 201, cost_resp.text
    assert cost_resp.json()["applied"] is False
    approval_id = cost_resp.json()["approvalId"]
    with Session(api_engine) as check:
        assert (
            check.scalar(
                select(SkuCost).where(
                    SkuCost.internal_sku == ctx.sku_a_code, SkuCost.period == high_period
                )
            )
            is None
        )
    _set_principal(app, monkeypatch, admin_human)
    confirmed = json_client.post(
        f"/api/v1/approvals/{approval_id}/initiator-confirm",
        json={"comment": "发起人确认生效"},
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "initiator_confirmed"
    with Session(api_engine) as check:
        saved = check.scalar(
            select(SkuCost).where(
                SkuCost.internal_sku == ctx.sku_a_code, SkuCost.period == high_period
            )
        )
        assert saved is not None and saved.unit_cost == Decimal("33.3000")

    # 5) AI 关闭态（Ruling 口径）：ActionDispatcher(ai_enabled=False, ai_mode="off")
    # 拒绝 Agent 非 none 动作（ErrorCode.AI_MODE_OFF），放行真人 HTTP 与 none 只读动作
    with Session(api_engine) as session, session.begin():
        dispatcher = ActionDispatcher(
            session=session,
            permission_service=app.state.permission_service,
            audit_recorder=DefaultAuditRecorder(session),
            approval_gateway=ApprovalGatewayImpl(session),
            undo_restore=CATALOG_UNDO_RESTORE,
            ai_enabled=False,
            ai_mode="off",
        )
        for tier in (RiskTier.LOW, RiskTier.MEDIUM, RiskTier.HIGH, RiskTier.CRITICAL):
            with pytest.raises(APIError) as exc_info:
                dispatcher.dispatch(
                    principal=admin_agent,
                    permission="brand:write",
                    risk_tier=tier,
                    action="Brand.update",
                    entity="Brand",
                    entity_id=ctx.brand_id,
                    business_action=lambda: {"shouldNotRun": True},
                )
            assert exc_info.value.code is ErrorCode.AI_MODE_OFF
        read_res = dispatcher.dispatch(
            principal=admin_agent,
            permission="brand:read",
            risk_tier=RiskTier.NONE,
            action="Brand.list",
            entity="Brand",
            business_action=lambda: {"ok": True},
        )
        assert read_res == {"ok": True}
        human_res = dispatcher.dispatch(
            principal=admin_human,
            permission="brand:write",
            risk_tier=RiskTier.MEDIUM,
            action="Brand.update",
            entity="Brand",
            entity_id=uuid4(),
            payload={"name": "AI关闭态真人可执行"},
            business_action=lambda: {"before": {"name": "a"}, "after": {"name": "b"}, "diff": {}},
        )
        assert human_res["after"] == {"name": "b"}

    _set_principal(app, monkeypatch, admin_human)
    assert json_client.get("/api/v1/catalog/brands").status_code == 200
    assert (
        json_client.post(
            "/api/v1/catalog/brands",
            json={"name": f"HumanOffMode-{ctx.next_seq()}"},
        ).status_code
        == 201
    )
    _set_principal(app, monkeypatch, admin_agent)
    assert json_client.get("/api/v1/catalog/brands").status_code == 200


def test_p1_non_applicable_dedup_merge_http(
    json_client: TestClient, api_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """专向真实 HTTP 验证 POST /api/v1/ingest/dedup-candidates/{id}/merge。"""
    app = json_client.app
    with Session(api_engine) as session, session.begin():
        ctx = _seed_context(session)
        store_b = session.get(Store, ctx.store_b_id)
        assert store_b is not None
        b_data = _seed_store_data(session, store_b, "DEDUP-B", ctx.admin_user_id)
        now = datetime.now(UTC)

        def _make_candidate(sku_1: UUID, sku_2: UUID) -> DedupCandidate:
            cand = DedupCandidate(
                id=uuid4(),
                entity_type="Sku",
                ids=[str(sku_1), str(sku_2)],
                reason="同名重复SKU",
                confidence="high",
                status="open",
                version=1,
                provenance={},
                created_at=now,
                updated_at=now,
            )
            session.add(cand)
            session.add(
                EntityVersion(
                    id=uuid4(),
                    entity_type="DedupCandidate",
                    entity_id=str(cand.id),
                    version=1,
                    changed_at=now,
                    actor_type="human",
                    actor_id=ctx.admin_user_id,
                    action_id="DedupCandidate.open",
                    after_json={"status": "open", "version": 1},
                )
            )
            return cand

        sku_a2 = Sku(
            id=uuid4(),
            store_id=ctx.store_a_id,
            platform_sku="DEDUP-A-P2",
            internal_sku=ctx.sku_a_code,
            title="DEDUP-A-2",
            aliases_json=[],
            active=True,
            created_at=now,
            updated_at=now,
        )
        sku_a3 = Sku(
            id=uuid4(),
            store_id=ctx.store_a_id,
            platform_sku="DEDUP-A-P3",
            internal_sku=ctx.sku_a_code,
            title="DEDUP-A-3",
            aliases_json=[],
            active=True,
            created_at=now,
            updated_at=now,
        )
        sku_b2 = Sku(
            id=uuid4(),
            store_id=ctx.store_b_id,
            platform_sku="DEDUP-B-P2",
            internal_sku=b_data["sku"].internal_sku,
            title="DEDUP-B-2",
            aliases_json=[],
            active=True,
            created_at=now,
            updated_at=now,
        )
        session.add_all([sku_a2, sku_a3, sku_b2])
        session.flush()
        cand_a_human = _make_candidate(ctx.sku_a_id, sku_a2.id)
        cand_a_agent = _make_candidate(ctx.sku_a_id, sku_a3.id)
        cand_b = _make_candidate(b_data["sku"].id, sku_b2.id)

        admin = session.get(AppUser, ctx.admin_user_id)
        assert admin is not None
        _allow_permissions(session, admin.id, "sku:write")
        scoped_user = _create_role_user(
            session,
            username="dedup-scoped",
            role_slug="store_operator",
            granted_stores=(ctx.store_a_id,),
        )
        _allow_permissions(session, scoped_user.id, "integration:write", "sku:write")
        viewer = _create_role_user(session, username="dedup-viewer", role_slug=Role.VIEWER.value)
        session.flush()
        admin_id = admin.id
        scoped_id = scoped_user.id
        viewer_id = viewer.id
        cand_a_human_id = cand_a_human.id
        cand_a_agent_id = cand_a_agent.id
        cand_b_id = cand_b.id
        target_b_id = b_data["sku"].id

    # 未登录 401
    _set_principal(app, monkeypatch, None)
    unauth = json_client.post(
        f"/api/v1/ingest/dedup-candidates/{cand_a_human_id}/merge",
        json={"expectedVersion": 1, "targetId": str(ctx.sku_a_id)},
    )
    assert unauth.status_code == 401

    # 无权 404
    _set_principal(
        app, monkeypatch, Principal(user_id=viewer_id, roles=frozenset({Role.VIEWER.value}))
    )
    denied = json_client.post(
        f"/api/v1/ingest/dedup-candidates/{cand_a_human_id}/merge",
        json={"expectedVersion": 1, "targetId": str(ctx.sku_a_id)},
    )
    assert denied.status_code == 404

    # 范围外 403 DATA_SCOPE_DENIED
    _set_principal(
        app, monkeypatch, Principal(user_id=scoped_id, roles=frozenset({"store_operator"}))
    )
    out_scope = json_client.post(
        f"/api/v1/ingest/dedup-candidates/{cand_b_id}/merge",
        json={"expectedVersion": 1, "targetId": str(target_b_id)},
    )
    assert out_scope.status_code == 403
    assert out_scope.json()["code"] == "DATA_SCOPE_DENIED"

    # 真人有权限成功 200
    _set_principal(
        app, monkeypatch, Principal(user_id=admin_id, roles=frozenset({Role.ADMIN.value}))
    )
    ok_human = json_client.post(
        f"/api/v1/ingest/dedup-candidates/{cand_a_human_id}/merge",
        json={"expectedVersion": 1, "targetId": str(ctx.sku_a_id)},
        headers={"Idempotency-Key": "dedup-human-1"},
    )
    assert ok_human.status_code == 200, ok_human.text
    assert ok_human.json()["version"] == 2

    # Agent 开启态（中风险）成功并生成可撤销 AgentUndo 记录
    _set_principal(
        app,
        monkeypatch,
        Principal(
            user_id=admin_id,
            roles=frozenset({Role.ADMIN.value}),
            actor_type=ActorType.AGENT,
            agent_id="dedup-agent",
            on_behalf_of=admin_id,
            channel="mcp",
        ),
    )
    ok_agent = json_client.post(
        f"/api/v1/ingest/dedup-candidates/{cand_a_agent_id}/merge",
        json={"expectedVersion": 1, "targetId": str(ctx.sku_a_id)},
        headers={"Idempotency-Key": "dedup-agent-1"},
    )
    assert ok_agent.status_code == 200, ok_agent.text
    undo_id = ok_agent.json()["undoId"]
    _set_principal(
        app, monkeypatch, Principal(user_id=admin_id, roles=frozenset({Role.ADMIN.value}))
    )
    undone = json_client.post(f"/api/v1/agent/suggestions/{undo_id}/undo")
    assert undone.status_code == 200, undone.text
    assert undone.json()["undone"] is True


def test_p1_non_applicable_finance_imports_http(
    json_client: TestClient, api_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """专向真实 HTTP 验证 POST /api/v1/finance/imports。"""
    app = json_client.app

    def _tsv_bytes(settlement_id: str, marketplace: str = "Amazon.com") -> bytes:
        header = (
            "settlement-id\tsettlement-start-date\tsettlement-end-date\tdeposit-date\t"
            "total-amount\tcurrency\ttransaction-type\torder-id\tmerchant-order-id\t"
            "adjustment-id\tshipment-id\tmarketplace-name\tamount-type\tamount-description\t"
            "amount\tfulfillment-id\tposted-date\tposted-date-time\torder-item-code\t"
            "merchant-order-item-id\tsku\tquantity-purchased\tpromotion-id"
        )
        row1 = (
            f"{settlement_id}\t2026-10-01 00:00:00 UTC\t2026-10-14 00:00:00 UTC\t\t"
            f"10.00\tUSD\t\t\t\t\t\t\t\t\t\t\t\t\t\t\t\t\t"
        )
        row2 = (
            f"{settlement_id}\t\t\t\t\tUSD\tOrder\tORD-{settlement_id}\t\t\t\t"
            f"{marketplace}\tItemPrice\tPrincipal\t10.00\tAFN\t2026-10-02\t"
            f"2026-10-02 10:00:00 UTC\tITEM-1\t\tSKU-1\t1\t"
        )
        return "\n".join([header, row1, row2]).encode("utf-8")

    with Session(api_engine) as session, session.begin():
        store_a = Store(
            id=uuid4(),
            platform="amazon",
            marketplace="Amazon.com",
            name="Imp-US",
            currency="USD",
        )
        store_b = Store(
            id=uuid4(),
            platform="amazon",
            marketplace="Amazon.de",
            name="Imp-DE",
            currency="EUR",
        )
        session.add_all([store_a, store_b])
        session.flush()
        admin = _create_role_user(session, username="imp-admin", role_slug=Role.ADMIN.value)
        viewer = _create_role_user(session, username="imp-viewer", role_slug=Role.VIEWER.value)
        empty_importer = _create_role_user(
            session, username="imp-empty", role_slug="store_operator"
        )
        _allow_permissions(session, empty_importer.id, "integration:import")
        admin_id = admin.id
        viewer_id = viewer.id
        empty_id = empty_importer.id

    # 未登录 401
    _set_principal(app, monkeypatch, None)
    unauth = json_client.post(
        "/api/v1/finance/imports",
        files={"file": ("s1.tsv", _tsv_bytes("SET-M-1"), "text/tab-separated-values")},
    )
    assert unauth.status_code == 401

    # 无权 404
    _set_principal(
        app, monkeypatch, Principal(user_id=viewer_id, roles=frozenset({Role.VIEWER.value}))
    )
    denied = json_client.post(
        "/api/v1/finance/imports",
        files={"file": ("s2.tsv", _tsv_bytes("SET-M-2"), "text/tab-separated-values")},
    )
    assert denied.status_code == 404

    # 空店铺范围越界写入 403 DATA_SCOPE_DENIED
    _set_principal(
        app, monkeypatch, Principal(user_id=empty_id, roles=frozenset({"store_operator"}))
    )
    out_scope = json_client.post(
        "/api/v1/finance/imports",
        files={"file": ("s3.tsv", _tsv_bytes("SET-M-3"), "text/tab-separated-values")},
        headers={"Idempotency-Key": "imp-empty-1"},
    )
    assert out_scope.status_code == 403
    assert out_scope.json()["code"] == "DATA_SCOPE_DENIED"

    # 真人有权限成功 201
    _set_principal(
        app, monkeypatch, Principal(user_id=admin_id, roles=frozenset({Role.ADMIN.value}))
    )
    ok_human = json_client.post(
        "/api/v1/finance/imports",
        files={"file": ("s4.tsv", _tsv_bytes("SET-M-4"), "text/tab-separated-values")},
        headers={"Idempotency-Key": "imp-human-1"},
    )
    assert ok_human.status_code == 201, ok_human.text

    # Agent 开启态（中风险）成功并生成 AgentUndo
    _set_principal(
        app,
        monkeypatch,
        Principal(
            user_id=admin_id,
            roles=frozenset({Role.ADMIN.value}),
            actor_type=ActorType.AGENT,
            agent_id="imp-agent",
            on_behalf_of=admin_id,
            channel="mcp",
        ),
    )
    with Session(api_engine) as session:
        undo_before = int(session.scalar(select(func.count()).select_from(AgentUndo)) or 0)
    ok_agent = json_client.post(
        "/api/v1/finance/imports",
        files={"file": ("s5.tsv", _tsv_bytes("SET-M-5"), "text/tab-separated-values")},
        headers={"Idempotency-Key": "imp-agent-1"},
    )
    assert ok_agent.status_code == 201, ok_agent.text
    with Session(api_engine) as session:
        undo_after = int(session.scalar(select(func.count()).select_from(AgentUndo)) or 0)
    assert undo_after == undo_before + 1


def test_p1_store_scope_empty_and_out_of_scope(
    json_client: TestClient, api_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RF-2: 验证 store_operator 空店铺范围与单店（store_a）越界隔离。"""
    app = json_client.app
    with Session(api_engine) as session, session.begin():
        ctx = _seed_context(session)
        store_b = session.get(Store, ctx.store_b_id)
        assert store_b is not None
        b_data = _seed_store_data(session, store_b, "B", ctx.admin_user_id)

        empty_user = _create_role_user(
            session, username="scope-empty-op", role_slug="store_operator"
        )
        single_user = _create_role_user(
            session,
            username="scope-single-op",
            role_slug="store_operator",
            granted_stores=(ctx.store_a_id,),
        )
        # 补齐跨列/写入动作所需功能权限点，确保被测边界纯为店铺范围而非功能权限 404
        needed = (
            "listing:create",
            "listing:write",
            "integration:read",
            "integration:write",
        )
        _allow_permissions(session, empty_user.id, *needed)
        _allow_permissions(session, single_user.id, *needed)
        # 为 single_user 补充 periods=all 以确保 ReconRun 测试仅聚焦店铺边界
        session.add(
            IamDataScopeRule(
                name="single-op-periods",
                entity="ReconRun",
                scope_type="periods",
                values=["2026-10"],
                updated_by=ctx.admin_user_id,
                updated_at=datetime.now(UTC),
            )
        )
        empty_id = empty_user.id
        single_id = single_user.id
        b_sku_id = b_data["sku"].id
        b_sku_code = b_data["sku"].internal_sku
        b_listing_id = b_data["listing"].id
        b_listing_psku = b_data["listing"].platform_sku
        b_settlement_id = b_data["settlement"].id
        b_settlement_ext = b_data["settlement"].external_id
        b_issue_id = b_data["recon_issue"].id
        b_order_line_id = b_data["order_line"].id
        b_batch_id = b_data["batch"].id

    list_paths = (
        "/api/v1/catalog/skus",
        "/api/v1/catalog/listings",
        "/api/v1/catalog/mappings",
        "/api/v1/catalog/bundles",
        "/api/v1/catalog/costs",
        "/api/v1/finance/settlements",
        "/api/v1/finance/profit",
        "/api/v1/finance/issues",
        "/api/v1/finance/imports",
    )
    a_detail_paths = (
        f"/api/v1/catalog/skus/{ctx.sku_a_id}",
        f"/api/v1/catalog/listings/{ctx.listing_a_id}",
        f"/api/v1/finance/settlements/{ctx.settlement_a_id}",
        f"/api/v1/finance/profit/sku/{ctx.sku_a_code}",
        f"/api/v1/finance/issues/{ctx.recon_issue_a_id}",
        f"/api/v1/finance/rows/order_line/{ctx.order_line_a_id}",
        f"/api/v1/finance/imports/{ctx.batch_a_id}",
    )
    b_detail_paths = (
        f"/api/v1/catalog/skus/{b_sku_id}",
        f"/api/v1/catalog/listings/{b_listing_id}",
        f"/api/v1/finance/settlements/{b_settlement_id}",
        f"/api/v1/finance/profit/sku/{b_sku_code}",
        f"/api/v1/finance/issues/{b_issue_id}",
        f"/api/v1/finance/rows/order_line/{b_order_line_id}",
        f"/api/v1/finance/imports/{b_batch_id}",
    )

    # A) 空店铺范围：列表必须返回 200 且为空，读取单条返回 404，写入任意店返回 403 DATA_SCOPE_DENIED
    _set_principal(
        app, monkeypatch, Principal(user_id=empty_id, roles=frozenset({"store_operator"}))
    )
    for path in list_paths:
        resp = json_client.get(path)
        assert resp.status_code == 200, (path, resp.text)
        body = resp.json()
        assert body["items"] == [], (path, body)
        assert body["total"] == 0, (path, body)
    for path in a_detail_paths + b_detail_paths:
        resp = json_client.get(path)
        assert resp.status_code == 404, (path, resp.status_code, resp.text)

    for write_method, write_path, write_json, write_headers in (
        (
            "POST",
            "/api/v1/catalog/skus",
            {
                "storeId": str(ctx.store_a_id),
                "internalSku": "EMPTY-SKU",
                "platformSku": "EMPTY-P",
                "title": "空范围禁止写",
                "active": True,
            },
            None,
        ),
        (
            "POST",
            "/api/v1/catalog/listings",
            {
                "storeId": str(ctx.store_a_id),
                "platformSku": "EMPTY-LIST",
                "price": {"amountMinor": 10000, "currency": "USD"},
            },
            None,
        ),
        (
            "POST",
            "/api/v1/catalog/costs",
            {
                "internalSku": ctx.sku_a_code,
                "period": "2027-01",
                "unitCost": {"amountMinor": 10000, "currency": "CNY"},
                "source": "manual",
            },
            None,
        ),
        (
            "POST",
            "/api/v1/finance/recon-runs",
            {"storeId": str(ctx.store_a_id), "period": "2026-10"},
            {"Idempotency-Key": "empty-recon-1"},
        ),
        (
            "POST",
            f"/api/v1/finance/issues/{ctx.recon_issue_a_id}/resolve",
            {"resolution": "explained", "reason": "空范围禁止写", "expectedVersion": 0},
            {"Idempotency-Key": "empty-issue-1"},
        ),
    ):
        resp = json_client.request(write_method, write_path, json=write_json, headers=write_headers)
        assert resp.status_code == 403, (write_path, resp.status_code, resp.text)
        assert resp.json()["code"] == "DATA_SCOPE_DENIED", resp.json()

    # B) 单店范围（仅 store_a）：列表只含 store_a，读 store_b 返回 404，写 store_b 返回 403
    _set_principal(
        app, monkeypatch, Principal(user_id=single_id, roles=frozenset({"store_operator"}))
    )
    for path in list_paths:
        resp = json_client.get(path)
        assert resp.status_code == 200, (path, resp.text)
        items = resp.json()["items"]
        assert len(items) >= 1, (path, items)
        serialized = str(items)
        assert str(ctx.store_b_id) not in serialized
        assert b_sku_code not in serialized
        assert b_listing_psku not in serialized
        assert b_settlement_ext not in serialized
    for path in a_detail_paths:
        resp = json_client.get(path)
        assert resp.status_code == 200, (path, resp.status_code, resp.text)
    for path in b_detail_paths:
        resp = json_client.get(path)
        assert resp.status_code == 404, (path, resp.status_code, resp.text)

    for write_method, write_path, write_json, write_headers in (
        (
            "POST",
            "/api/v1/catalog/skus",
            {
                "storeId": str(ctx.store_b_id),
                "internalSku": "B-WRITE-DENY",
                "platformSku": "B-P",
                "title": "跨店禁止写",
                "active": True,
            },
            None,
        ),
        (
            "POST",
            "/api/v1/catalog/listings",
            {
                "storeId": str(ctx.store_b_id),
                "platformSku": "B-LIST-DENY",
                "price": {"amountMinor": 10000, "currency": "EUR"},
            },
            None,
        ),
        (
            "POST",
            "/api/v1/catalog/costs",
            {
                "internalSku": b_sku_code,
                "period": "2027-02",
                "unitCost": {"amountMinor": 10000, "currency": "CNY"},
                "source": "manual",
            },
            None,
        ),
        (
            "POST",
            "/api/v1/finance/recon-runs",
            {"storeId": str(ctx.store_b_id), "period": "2026-10"},
            {"Idempotency-Key": "single-b-recon-1"},
        ),
        (
            "POST",
            f"/api/v1/finance/issues/{b_issue_id}/resolve",
            {"resolution": "explained", "reason": "跨店禁止写", "expectedVersion": 0},
            {"Idempotency-Key": "single-b-issue-1"},
        ),
    ):
        resp = json_client.request(write_method, write_path, json=write_json, headers=write_headers)
        assert resp.status_code == 403, (write_path, resp.status_code, resp.text)
        assert resp.json()["code"] == "DATA_SCOPE_DENIED", resp.json()


def test_p1_cost_field_level_redaction(
    json_client: TestClient, api_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 sku.cost:read 字段级脱敏：无权限角色脱敏隐藏，有权限角色完整可见。"""
    app = json_client.app
    with Session(api_engine) as session, session.begin():
        ctx = _seed_context(session)
        no_cost_user = _create_role_user(
            session, username="redact-no-cost", role_slug=Role.FINANCE.value
        )
        _allow_permissions(session, no_cost_user.id, "item:read", "integration:read")
        cost_user = _create_role_user(session, username="redact-with-cost", role_slug="accountant")
        _allow_permissions(session, cost_user.id, "item:read")
        no_cost_id = no_cost_user.id
        cost_id = cost_user.id

    # 无 sku.cost:read（finance）：成本与财务敏感字段必须被 PermissionService.serialize 裁剪
    _set_principal(
        app, monkeypatch, Principal(user_id=no_cost_id, roles=frozenset({Role.FINANCE.value}))
    )
    sku_list_hidden = json_client.get("/api/v1/catalog/skus").json()["items"][0]
    sku_detail_hidden = json_client.get(f"/api/v1/catalog/skus/{ctx.sku_a_id}").json()
    assert "unitCost" not in sku_list_hidden
    assert "freightPerUnit" not in sku_list_hidden
    assert "unitCost" not in sku_detail_hidden
    assert "freightPerUnit" not in sku_detail_hidden

    settle_list_hidden = json_client.get("/api/v1/finance/settlements").json()["items"][0]
    settle_detail_hidden = json_client.get(
        f"/api/v1/finance/settlements/{ctx.settlement_a_id}"
    ).json()
    assert "netPayout" not in settle_list_hidden
    assert "netPayout" not in settle_detail_hidden
    assert "amount" not in settle_detail_hidden["lines"][0]
    assert "total" not in settle_detail_hidden["lineSummary"]

    profit_list_hidden = json_client.get("/api/v1/finance/profit").json()["items"][0]
    profit_sku_hidden = json_client.get(f"/api/v1/finance/profit/sku/{ctx.sku_a_code}").json()[
        "row"
    ]
    assert "cogs" not in profit_list_hidden
    assert "freight" not in profit_list_hidden
    assert "cogs" not in profit_sku_hidden
    assert "freight" not in profit_sku_hidden

    row_hidden = json_client.get(f"/api/v1/finance/rows/order_line/{ctx.order_line_a_id}").json()
    assert "itemPrice" not in row_hidden["fields"]

    issue_list_hidden = json_client.get("/api/v1/finance/issues").json()["items"][0]
    issue_detail_hidden = json_client.get(f"/api/v1/finance/issues/{ctx.recon_issue_a_id}").json()
    assert "amount" not in issue_list_hidden
    assert "amount" not in issue_detail_hidden

    # 有 sku.cost:read（accountant）：上述成本与财务字段全部完整可见
    _set_principal(app, monkeypatch, Principal(user_id=cost_id, roles=frozenset({"accountant"})))
    sku_list_visible = json_client.get("/api/v1/catalog/skus").json()["items"][0]
    sku_detail_visible = json_client.get(f"/api/v1/catalog/skus/{ctx.sku_a_id}").json()
    assert sku_list_visible["unitCost"] == {"amountMinor": 155000, "currency": "CNY"}
    assert sku_list_visible["freightPerUnit"] == {"amountMinor": 22500, "currency": "CNY"}
    assert sku_detail_visible["unitCost"] == {"amountMinor": 155000, "currency": "CNY"}
    assert sku_detail_visible["freightPerUnit"] == {"amountMinor": 22500, "currency": "CNY"}

    settle_list_visible = json_client.get("/api/v1/finance/settlements").json()["items"][0]
    settle_detail_visible = json_client.get(
        f"/api/v1/finance/settlements/{ctx.settlement_a_id}"
    ).json()
    assert settle_list_visible["netPayout"] == {"amountMinor": 888800, "currency": "USD"}
    assert settle_detail_visible["netPayout"] == {"amountMinor": 888800, "currency": "USD"}
    assert settle_detail_visible["lines"][0]["amount"] == {"amountMinor": 888800, "currency": "USD"}
    assert settle_detail_visible["lineSummary"]["total"] == {
        "amountMinor": 888800,
        "currency": "USD",
    }

    profit_list_visible = json_client.get("/api/v1/finance/profit").json()["items"][0]
    profit_sku_visible = json_client.get(f"/api/v1/finance/profit/sku/{ctx.sku_a_code}").json()[
        "row"
    ]
    assert profit_list_visible["cogs"] == {"amountMinor": 200000, "currency": "USD"}
    assert profit_list_visible["freight"] == {"amountMinor": 50000, "currency": "USD"}
    assert profit_sku_visible["cogs"] == {"amountMinor": 200000, "currency": "USD"}
    assert profit_sku_visible["freight"] == {"amountMinor": 50000, "currency": "USD"}

    row_visible = json_client.get(f"/api/v1/finance/rows/order_line/{ctx.order_line_a_id}").json()
    assert row_visible["fields"]["itemPrice"] == {"amountMinor": 456700, "currency": "USD"}

    issue_list_visible = json_client.get("/api/v1/finance/issues").json()["items"][0]
    issue_detail_visible = json_client.get(f"/api/v1/finance/issues/{ctx.recon_issue_a_id}").json()
    assert issue_list_visible["amount"] == {"amountMinor": 34500, "currency": "USD"}
    assert issue_detail_visible["amount"] == {"amountMinor": 34500, "currency": "USD"}
