"""P2-02-reports 自定义报表定义、范围运行与敏感导出 5 接口测试."""

from __future__ import annotations

import csv
import hashlib
import io
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.dash_reports import (
    get_reports,
    get_reports_by_id,
    get_reports_runs_by_run_id_export,
    post_reports,
    post_reports_by_id_run,
)
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AuditAlert,
    AuditLog,
    Carrier,
    EntityEvent,
    EntityVersion,
    FileObject,
    IamDataScopeRule,
    IamPermissionOverride,
    IamRole,
    PurchaseOrder,
    PurchaseReceipt,
    Report,
    ReportRun,
    SalesOrder,
    Shipment,
    StockBalance,
    StockMovement,
    Store,
    Supplier,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    Warehouse,
)
from crosserp.iam.service import IAMService
from crosserp.platform.permissions import DefaultPermissionService
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...] = (),
    permissions: tuple[str, ...] = (),
    store_ids: list[UUID] | None = None,
    warehouse_ids: list[UUID] | None = None,
) -> Principal:
    now = datetime.now(UTC)
    with Session(engine, expire_on_commit=False) as session, session.begin():
        user = create_user(session, username=username, password="Report-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="dash report api test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        if store_ids is not None:
            for store_id in store_ids:
                session.add(
                    UserStoreGrant(
                        user_id=user.id,
                        store_id=store_id,
                        granted_by=user.id,
                        granted_at=now,
                    )
                )
        if warehouse_ids is not None:
            for wh_id in warehouse_ids:
                session.add(
                    UserWarehouseGrant(
                        user_id=user.id,
                        warehouse_id=wh_id,
                        granted_by=user.id,
                        granted_at=now,
                    )
                )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _create_scoped_report_role(
    engine: Any,
    *,
    slug: str,
    with_cost_read: bool,
) -> None:
    now = datetime.now(UTC)
    perms: dict[str, str] = {
        "report:read": "allow",
        "report:write": "allow",
        "report:export": "allow",
        "agent_suggestion:create": "allow",
    }
    if with_cost_read:
        perms["sku.cost:read"] = "allow"
    with Session(engine) as session, session.begin():
        role = IamRole(
            slug=slug,
            name=slug,
            parent_ids=[],
            permissions=perms,
            data_scopes=["ownedStores", "warehouse"],
            is_active=True,
            is_template=False,
            created_at=now,
            updated_at=now,
        )
        session.add(role)
        session.flush()
        session.add_all(
            [
                IamDataScopeRule(
                    name=f"{slug}-stores",
                    entity="*",
                    scope_type="ownedStores",
                    values=[],
                    role_id=role.id,
                    updated_at=now,
                ),
                IamDataScopeRule(
                    name=f"{slug}-warehouses",
                    entity="*",
                    scope_type="warehouse",
                    values=[],
                    role_id=role.id,
                    updated_at=now,
                ),
            ]
        )


def _assert_matches_report_detail(payload: dict[str, Any], spec: dict[str, Any]) -> None:
    schema = spec["components"]["schemas"]["ReportDetail"]
    assert schema["additionalProperties"] is False
    allowed_keys = set(schema["properties"].keys())
    required_keys = set(schema["required"])
    assert required_keys <= set(payload.keys())
    assert set(payload.keys()) <= allowed_keys
    assert isinstance(payload["columns"], list)
    assert len(payload["columns"]) >= 1
    assert all(isinstance(col, str) for col in payload["columns"])


def _seed_report_dataset(engine: Any) -> dict[str, Any]:
    now = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    with Session(engine, expire_on_commit=False) as session, session.begin():
        store_a = Store(
            id=uuid4(), platform="amazon", marketplace="US", name="RepStoreA", currency="USD"
        )
        store_b = Store(
            id=uuid4(), platform="shopify", marketplace="UK", name="RepStoreB", currency="GBP"
        )
        session.add_all([store_a, store_b])

        wh1 = Warehouse(
            id=uuid4(),
            name="报表一号仓",
            kind="domestic",
            country="CN",
            owner=None,
            status="active",
            version=1,
            created_at=now,
            updated_at=now,
        )
        wh2 = Warehouse(
            id=uuid4(),
            name="报表二号仓",
            kind="overseas",
            country="US",
            owner=None,
            status="active",
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add_all([wh1, wh2])

        carrier = Carrier(
            id=uuid4(),
            name="报表承运商",
            status="active",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(carrier)

        sup1 = Supplier(
            id=uuid4(),
            name="报表供应商甲",
            currency="CNY",
            status="active",
            tax_id="TAX-SECRET-001",
            bank_account="BANK-SECRET-001",
            aliases_json=["甲别名"],
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(sup1)
        session.flush()

        so_a1 = SalesOrder(
            id=uuid4(),
            store_id=store_a.id,
            order_no="ORD-A1",
            ordered_at=now,
            status="shipped",
            fulfillment="Merchant",
            warehouse_id=wh1.id,
            tracking_no="TRK-A1",
            shipped_at=now + timedelta(hours=2),
            refund_amount_minor=Decimal("10.0000"),
            currency="USD",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        so_a2 = SalesOrder(
            id=uuid4(),
            store_id=store_a.id,
            order_no="ORD-A2-WH2",
            ordered_at=now + timedelta(hours=1),
            status="pending",
            fulfillment="Merchant",
            warehouse_id=wh2.id,
            tracking_no=None,
            shipped_at=None,
            refund_amount_minor=Decimal("20.0000"),
            currency="USD",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        so_b1 = SalesOrder(
            id=uuid4(),
            store_id=store_b.id,
            order_no="ORD-B1",
            ordered_at=now + timedelta(hours=2),
            status="shipped",
            fulfillment="Merchant",
            warehouse_id=wh1.id,
            tracking_no="TRK-B1",
            shipped_at=now + timedelta(hours=3),
            refund_amount_minor=Decimal("30.0000"),
            currency="GBP",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add_all([so_a1, so_a2, so_b1])

        sb_wh1 = StockBalance(
            id=uuid4(),
            warehouse_id=wh1.id,
            internal_sku="SKU-R1",
            batch_id=None,
            batch_key="",
            on_hand=10,
            reserved=0,
            balance_amount_minor=Decimal("100.0000"),
            currency="CNY",
            moving_avg_unit_cost="10.0000",
            is_sellable=True,
            version=1,
            updated_at=now,
        )
        sb_wh2 = StockBalance(
            id=uuid4(),
            warehouse_id=wh2.id,
            internal_sku="SKU-R2",
            batch_id=None,
            batch_key="",
            on_hand=20,
            reserved=0,
            balance_amount_minor=Decimal("400.0000"),
            currency="CNY",
            moving_avg_unit_cost="20.0000",
            is_sellable=True,
            version=1,
            updated_at=now,
        )
        session.add_all([sb_wh1, sb_wh2])

        sm_wh1 = StockMovement(
            id=uuid4(),
            warehouse_id=wh1.id,
            internal_sku="SKU-R1",
            batch_id=None,
            qty_delta=10,
            value_delta_minor=Decimal("100.0000"),
            currency="CNY",
            balance_qty=10,
            balance_value_minor=Decimal("100.0000"),
            moving_avg_unit_cost="10.0000",
            source_type="purchase_receipt",
            source_id=uuid4(),
            posted_at=now,
        )
        sm_wh2 = StockMovement(
            id=uuid4(),
            warehouse_id=wh2.id,
            internal_sku="SKU-R2",
            batch_id=None,
            qty_delta=20,
            value_delta_minor=Decimal("400.0000"),
            currency="CNY",
            balance_qty=20,
            balance_value_minor=Decimal("400.0000"),
            moving_avg_unit_cost="20.0000",
            source_type="purchase_receipt",
            source_id=uuid4(),
            posted_at=now,
        )
        session.add_all([sm_wh1, sm_wh2])

        po_wh1 = PurchaseOrder(
            id=uuid4(),
            supplier_id=sup1.id,
            warehouse_id=wh1.id,
            currency="CNY",
            fx_rate=Decimal("1.0000"),
            status="approved",
            total_amount=Decimal("500.0000"),
            base_total_amount=Decimal("500.0000"),
            origin="human",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        po_wh2 = PurchaseOrder(
            id=uuid4(),
            supplier_id=sup1.id,
            warehouse_id=wh2.id,
            currency="USD",
            fx_rate=Decimal("7.2000"),
            status="approved",
            total_amount=Decimal("100.0000"),
            base_total_amount=Decimal("720.0000"),
            origin="human",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add_all([po_wh1, po_wh2])

        pr_wh1 = PurchaseReceipt(
            id=uuid4(),
            po_id=po_wh1.id,
            supplier_id=sup1.id,
            warehouse_id=wh1.id,
            status="confirmed",
            occurred_at=now,
            currency="CNY",
            total_amount=Decimal("500.0000"),
            base_total_amount=Decimal("500.0000"),
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        pr_wh2 = PurchaseReceipt(
            id=uuid4(),
            po_id=po_wh2.id,
            supplier_id=sup1.id,
            warehouse_id=wh2.id,
            status="confirmed",
            occurred_at=now,
            currency="USD",
            total_amount=Decimal("100.0000"),
            base_total_amount=Decimal("720.0000"),
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add_all([pr_wh1, pr_wh2])

        ship_same = Shipment(
            id=uuid4(),
            carrier_id=carrier.id,
            origin_warehouse_id=wh1.id,
            destination_warehouse_id=wh1.id,
            status="in_transit",
            eta=date(2026, 12, 5),
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        ship_cross = Shipment(
            id=uuid4(),
            carrier_id=carrier.id,
            origin_warehouse_id=wh1.id,
            destination_warehouse_id=wh2.id,
            status="planned",
            eta=date(2026, 12, 10),
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add_all([ship_same, ship_cross])

        return {
            "store_a": store_a.id,
            "store_b": store_b.id,
            "wh1": wh1.id,
            "wh2": wh2.id,
            "sup1": sup1.id,
            "so_a1": so_a1.id,
            "so_a2": so_a2.id,
            "so_b1": so_b1.id,
            "po_wh1": po_wh1.id,
            "po_wh2": po_wh2.id,
            "pr_wh1": pr_wh1.id,
            "pr_wh2": pr_wh2.id,
            "ship_same": ship_same.id,
            "ship_cross": ship_cross.id,
        }


def test_dash_reports_metadata_matches_openapi_draft() -> None:
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    expected = [
        (get_reports, "/api/v1/reports", "get", "none"),
        (post_reports, "/api/v1/reports", "post", "dispatcher"),
        (get_reports_by_id, "/api/v1/reports/{id}", "get", "none"),
        (post_reports_by_id_run, "/api/v1/reports/{id}/run", "post", "dispatcher"),
        (
            get_reports_runs_by_run_id_export,
            "/api/v1/reports/runs/{runId}/export",
            "get",
            "none",
        ),
    ]
    for fn, path, method, idempotency in expected:
        meta = ENDPOINT_METADATA[fn]
        draft_x = spec["paths"][path][method]["x-crosserp"]
        assert meta.entity == draft_x["entity"]
        assert meta.action == draft_x["action"]
        assert meta.permission == draft_x["permission"]
        assert meta.risk_tier == draft_x["riskTier"]
        assert meta.idempotency == idempotency


def test_dash_reports_auth_csrf_validation_and_unimplemented_scope(tmp_path: Path) -> None:
    db_path = tmp_path / "reports-auth.db"
    app = create_app(f"sqlite:///{db_path}")
    engine = app.state.database_engine
    try:
        no_perm_user = _make_user(engine, "rep-noperm", roles=())
        purchaser = _make_user(
            engine,
            "rep-purchaser",
            roles=("purchaser",),
            permissions=("report:read", "report:write", "report:export", "sku.cost:read"),
        )
        full_user = _make_user(
            engine,
            "rep-full",
            roles=("accountant",),
            permissions=("report:read", "report:write", "report:export", "sku.cost:read"),
        )

        client = TestClient(app)

        # 1. 未登录 -> 401
        assert client.get("/api/v1/reports").status_code == 401
        assert client.post("/api/v1/reports", json={}).status_code == 401
        assert client.get(f"/api/v1/reports/{uuid4()}").status_code == 401
        assert client.post(f"/api/v1/reports/{uuid4()}/run", json={}).status_code == 401
        assert client.get(f"/api/v1/reports/runs/{uuid4()}/export").status_code == 401

        # 2. CSRF 校验
        login_resp = client.post(
            "/api/v1/auth/login",
            json={"username": "rep-full", "password": "Report-test-password-123"},
        )
        assert login_resp.status_code == 200
        csrf_resp = client.post(
            "/api/v1/reports",
            json={
                "name": "CSRF拦截报表",
                "sourceEntity": "Supplier",
                "columns": [{"field": "id"}],
            },
        )
        assert csrf_resp.status_code == 403
        assert csrf_resp.json()["code"] == "CSRF_INVALID"
        client.cookies.clear()

        # 3. 无权 404
        app.dependency_overrides[get_principal] = lambda: no_perm_user
        assert client.get("/api/v1/reports").status_code == 404
        assert (
            client.post(
                "/api/v1/reports",
                json={
                    "name": "无权",
                    "sourceEntity": "Supplier",
                    "columns": [{"field": "id"}],
                },
            ).status_code
            == 404
        )
        assert client.get(f"/api/v1/reports/{uuid4()}").status_code == 404
        assert client.post(f"/api/v1/reports/{uuid4()}/run", json={}).status_code == 404
        assert client.get(f"/api/v1/reports/runs/{uuid4()}/export").status_code == 404

        # 4. 未实现维度拦截: purchaser 5 个接口一律 403 SCOPE_DIMENSION_UNIMPLEMENTED
        app.dependency_overrides[get_principal] = lambda: purchaser
        for call_fn in (
            lambda: client.get("/api/v1/reports"),
            lambda: client.post(
                "/api/v1/reports",
                json={
                    "name": "未实现维度",
                    "sourceEntity": "Supplier",
                    "columns": [{"field": "id"}],
                },
            ),
            lambda: client.get(f"/api/v1/reports/{uuid4()}"),
            lambda: client.post(f"/api/v1/reports/{uuid4()}/run", json={}),
            lambda: client.get(f"/api/v1/reports/runs/{uuid4()}/export"),
        ):
            resp = call_fn()
            assert resp.status_code == 403
            assert resp.json()["code"] == "DATA_SCOPE_DENIED"
            assert resp.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

        # 5. extra="forbid" / 不存在 UUID 404
        app.dependency_overrides[get_principal] = lambda: full_user
        extra_resp = client.post(
            "/api/v1/reports",
            json={
                "name": "额外字段",
                "sourceEntity": "Supplier",
                "columns": [{"field": "id"}],
                "unexpected": True,
            },
        )
        assert extra_resp.status_code == 422
        assert client.get("/api/v1/reports/not-a-uuid").status_code == 404
        assert client.get(f"/api/v1/reports/{uuid4()}").status_code == 404
        assert client.post("/api/v1/reports/not-a-uuid/run", json={}).status_code == 404
        assert client.post(f"/api/v1/reports/{uuid4()}/run", json={}).status_code == 404
        assert client.get("/api/v1/reports/runs/not-a-uuid/export").status_code == 404
        assert client.get(f"/api/v1/reports/runs/{uuid4()}/export").status_code == 404
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_dash_reports_whitelist_and_cost_field_permissions(tmp_path: Path) -> None:
    db_path = tmp_path / "reports-whitelist.db"
    app = create_app(f"sqlite:///{db_path}")
    engine = app.state.database_engine
    try:
        _create_scoped_report_role(engine, slug="rep_nocost", with_cost_read=False)
        _create_scoped_report_role(engine, slug="rep_cost", with_cost_read=True)
        seeded = _seed_report_dataset(engine)

        nocost_user = _make_user(
            engine,
            "rep-nocost-user",
            roles=("rep_nocost",),
            store_ids=[seeded["store_a"]],
            warehouse_ids=[seeded["wh1"]],
        )
        cost_user = _make_user(
            engine,
            "rep-cost-user",
            roles=("rep_cost",),
            store_ids=[seeded["store_a"]],
            warehouse_ids=[seeded["wh1"]],
        )
        agent_narrowed = Principal(
            user_id=cost_user.user_id,
            roles=frozenset({"rep_cost"}),
            actor_type=ActorType.AGENT,
            agent_id="rep-agent",
            on_behalf_of=cost_user.user_id,
            channel="mcp",
            represented_permissions=frozenset({"report:read", "report:write", "report:export"}),
        )

        client = TestClient(app)

        # 1. 白名单拦截: Supplier 禁 bankAccount / taxId; SalesOrder 禁 buyerEmail / 未知字段
        app.dependency_overrides[get_principal] = lambda: cost_user
        for entity, bad_field in (
            ("Supplier", "bankAccount"),
            ("Supplier", "taxId"),
            ("SalesOrder", "buyerEmail"),
            ("InventoryPosition", "unknownCol"),
            ("StockMovement", "costHack"),
            ("PurchaseOrder", "origin"),
            ("Shipment", "notes"),
            ("PurchaseReceipt", "taxId"),
        ):
            r_col = client.post(
                "/api/v1/reports",
                json={
                    "name": f"非法列-{entity}-{bad_field}",
                    "sourceEntity": entity,
                    "columns": [{"field": bad_field}],
                },
            )
            assert r_col.status_code == 422
            assert r_col.json()["code"] == "VALIDATION_FAILED"
            assert r_col.json()["details"]["rule"] == "REPORT_FIELD_NOT_ALLOWED"

            r_flt = client.post(
                "/api/v1/reports",
                json={
                    "name": f"非法过滤-{entity}-{bad_field}",
                    "sourceEntity": entity,
                    "columns": [
                        {"field": "warehouseId" if entity == "InventoryPosition" else "id"}
                    ],
                    "filters": [{"field": bad_field, "op": "eq", "value": "x"}],
                },
            )
            assert r_flt.status_code == 422
            assert r_flt.json()["details"]["rule"] == "REPORT_FIELD_NOT_ALLOWED"

        # 重复列 / groupBy 不在 columns / 非数值 sum 均 422
        assert (
            client.post(
                "/api/v1/reports",
                json={
                    "name": "重复列",
                    "sourceEntity": "Supplier",
                    "columns": [{"field": "id"}, {"field": "id"}],
                },
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/v1/reports",
                json={
                    "name": "非数值sum",
                    "sourceEntity": "Supplier",
                    "columns": [{"field": "name", "aggregate": "sum"}],
                },
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/v1/reports",
                json={
                    "name": "groupBy缺失",
                    "sourceEntity": "SalesOrder",
                    "columns": [{"field": "id", "aggregate": "count"}],
                    "groupBy": "status",
                },
            ).status_code
            == 422
        )

        # 2. 成本敏感列: 无 sku.cost:read 在 create -> 403 FIELD_FORBIDDEN (含 Agent 收窄)
        for denied_actor in (nocost_user, agent_narrowed):
            app.dependency_overrides[get_principal] = lambda actor=denied_actor: actor
            for entity, cost_col in (
                ("InventoryPosition", "balanceValue"),
                ("InventoryPosition", "movingAverageUnitCost"),
                ("StockMovement", "valueDelta"),
            ):
                resp = client.post(
                    "/api/v1/reports",
                    json={
                        "name": f"成本拒绝-{cost_col}",
                        "sourceEntity": entity,
                        "columns": [{"field": "warehouseId"}, {"field": cost_col}],
                    },
                )
                assert resp.status_code == 403
                assert resp.json()["code"] == "FIELD_FORBIDDEN"

        # 3. cost_user 创建敏感报表 (balanceValue + movingAverageUnitCost) 与 (valueDelta)
        app.dependency_overrides[get_principal] = lambda: cost_user
        sens_create = client.post(
            "/api/v1/reports",
            headers={"Idempotency-Key": "rep-sens-c1"},
            json={
                "name": "库存成本敏感报表",
                "sourceEntity": "InventoryPosition",
                "columns": [
                    {"field": "warehouseId"},
                    {"field": "internalSku"},
                    {"field": "balanceQty"},
                    {"field": "balanceValue"},
                    {"field": "movingAverageUnitCost"},
                ],
            },
        )
        assert sens_create.status_code == 201, sens_create.text
        sens_id = sens_create.json()["id"]

        # 4. nocost_user 与被收窄 Agent 尝试 run 该敏感报表 -> 403 FIELD_FORBIDDEN
        for denied_actor in (nocost_user, agent_narrowed):
            app.dependency_overrides[get_principal] = lambda actor=denied_actor: actor
            run_denied = client.post(
                f"/api/v1/reports/{sens_id}/run",
                headers={"Idempotency-Key": f"run-denied-{uuid4()}"},
                json={},
            )
            assert run_denied.status_code == 403
            assert run_denied.json()["code"] == "FIELD_FORBIDDEN"

        # 5. cost_user 成功 run 敏感报表, 撤销其 sku.cost:read 后 export -> 403 FIELD_FORBIDDEN
        app.dependency_overrides[get_principal] = lambda: cost_user
        run_ok = client.post(
            f"/api/v1/reports/{sens_id}/run",
            headers={"Idempotency-Key": "rep-sens-r1"},
            json={},
        )
        assert run_ok.status_code == 200, run_ok.text
        sens_run_id = run_ok.json()["runId"]
        assert run_ok.json()["containsSensitive"] is True

        with Session(engine) as session, session.begin():
            session.add(
                IamPermissionOverride(
                    user_id=cost_user.user_id,
                    permission="sku.cost:read",
                    effect="deny",
                    reason="revoke cost read before export",
                    data_scopes=[],
                    created_at=datetime.now(UTC),
                )
            )
        exp_denied = client.get(f"/api/v1/reports/runs/{sens_run_id}/export")
        assert exp_denied.status_code == 403
        assert exp_denied.json()["code"] == "FIELD_FORBIDDEN"

        # agent_narrowed (被收窄掉 sku.cost:read) 代理 cost_user 尝试 export -> 403 FIELD_FORBIDDEN
        app.dependency_overrides[get_principal] = lambda: agent_narrowed
        narrowed_exp = client.get(f"/api/v1/reports/runs/{sens_run_id}/export")
        assert narrowed_exp.status_code == 403
        assert narrowed_exp.json()["code"] == "FIELD_FORBIDDEN"
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_dash_reports_scope_filter_aggregate_export_audit_undo_and_idempotency(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "reports-full.db"
    app = create_app(f"sqlite:///{db_path}")
    engine = app.state.database_engine
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    try:
        _create_scoped_report_role(engine, slug="rep_scoped_role", with_cost_read=True)
        seeded = _seed_report_dataset(engine)

        user_a = _make_user(
            engine,
            "rep-user-a",
            roles=("rep_scoped_role",),
            store_ids=[seeded["store_a"]],
            warehouse_ids=[seeded["wh1"]],
        )
        user_b = _make_user(
            engine,
            "rep-user-b",
            roles=("rep_scoped_role",),
            store_ids=[seeded["store_b"]],
            warehouse_ids=[seeded["wh2"]],
        )
        empty_user = _make_user(
            engine,
            "rep-user-empty",
            roles=("rep_scoped_role",),
            store_ids=[],
            warehouse_ids=[],
        )
        agent_a = Principal(
            user_id=user_a.user_id,
            roles=frozenset({"rep_scoped_role"}),
            actor_type=ActorType.AGENT,
            agent_id="rep-agent-a",
            on_behalf_of=user_a.user_id,
            channel="mcp",
        )

        client = TestClient(app)

        # 1. Agent 创建 7 实体中多个报表, 验证 201、ReportDetail、list/get 与 24h 撤销
        app.dependency_overrides[get_principal] = lambda: agent_a
        undo_target_resp = client.post(
            "/api/v1/reports",
            headers={"Idempotency-Key": "rep-undo-c1", "X-Request-ID": "req-rep-undo-c1"},
            json={
                "name": "待撤销草稿报表",
                "sourceEntity": "Supplier",
                "columns": [{"field": "id"}, {"field": "name"}, {"field": "status"}],
            },
        )
        assert undo_target_resp.status_code == 201, undo_target_resp.text
        undo_target_body = undo_target_resp.json()
        undo_target_id = undo_target_body["id"]
        undo_id = undo_target_body["undoId"]

        # GET /reports/{id} 与 GET /reports 严格符合 ReportDetail
        get_resp = client.get(f"/api/v1/reports/{undo_target_id}")
        assert get_resp.status_code == 200
        _assert_matches_report_detail(get_resp.json(), spec)
        assert get_resp.json()["columns"] == ["id", "name", "status"]

        list_resp = client.get("/api/v1/reports?page=1&pageSize=20&q=待撤销&sort=-updatedAt")
        assert list_resp.status_code == 200
        assert list_resp.json()["total"] == 1
        _assert_matches_report_detail(list_resp.json()["items"][0], spec)

        # 24h 由本人 user_a 撤销 Agent 创建的未运行报表 -> 成功 200 且 GET 返回 404
        app.dependency_overrides[get_principal] = lambda: user_a
        undo_ok = client.post(
            f"/api/v1/agent/suggestions/{undo_id}/undo",
            headers={"Idempotency-Key": "rep-undo-exec1"},
        )
        assert undo_ok.status_code == 200, undo_ok.text
        assert undo_ok.json()["undone"] is True
        assert client.get(f"/api/v1/reports/{undo_target_id}").status_code == 404

        # 2. 再次由 Agent 创建销售订单与敏感流水报表, 测试幂等回放/冲突/他人隔离
        app.dependency_overrides[get_principal] = lambda: agent_a
        so_payload = {
            "name": "单店单仓订单报表",
            "sourceEntity": "SalesOrder",
            "columns": [
                {"field": "orderNo"},
                {"field": "storeId"},
                {"field": "warehouseId"},
                {"field": "refund"},
            ],
            "filters": [{"field": "status", "op": "in", "value": "shipped,pending"}],
        }
        so_create = client.post(
            "/api/v1/reports",
            headers={"Idempotency-Key": "rep-so-c1", "X-Request-ID": "req-rep-so-c1"},
            json=so_payload,
        )
        assert so_create.status_code == 201, so_create.text
        so_report_id = so_create.json()["id"]
        so_undo_id = so_create.json()["undoId"]

        # 幂等回放
        so_replay = client.post(
            "/api/v1/reports",
            headers={"Idempotency-Key": "rep-so-c1"},
            json=so_payload,
        )
        assert so_replay.status_code == 201
        assert so_replay.json()["id"] == so_report_id

        # 同键不同体 -> 409
        so_mismatch = client.post(
            "/api/v1/reports",
            headers={"Idempotency-Key": "rep-so-c1"},
            json={**so_payload, "name": "篡改名称"},
        )
        assert so_mismatch.status_code == 409

        # 他人同键各自独立执行, 看不到首次结果
        app.dependency_overrides[get_principal] = lambda: user_b
        so_other = client.post(
            "/api/v1/reports",
            headers={"Idempotency-Key": "rep-so-c1"},
            json=so_payload,
        )
        assert so_other.status_code == 201
        assert so_other.json()["id"] != so_report_id

        # 3. user_a (store_a + wh1) 运行 SalesOrder 报表 -> 仅导出 so_a1, 排除 so_a2 与 so_b1
        app.dependency_overrides[get_principal] = lambda: user_a
        so_run = client.post(
            f"/api/v1/reports/{so_report_id}/run",
            headers={"Idempotency-Key": "rep-so-r1", "X-Request-ID": "req-rep-so-r1"},
            json={},
        )
        assert so_run.status_code == 200, so_run.text
        so_run_body = so_run.json()
        assert so_run_body["status"] == "succeeded"
        assert so_run_body["rowCount"] == 1
        assert so_run_body["containsSensitive"] is False
        so_run_id = so_run_body["runId"]

        # 幂等回放 run
        so_run_replay = client.post(
            f"/api/v1/reports/{so_report_id}/run",
            headers={"Idempotency-Key": "rep-so-r1"},
            json={},
        )
        assert so_run_replay.status_code == 200
        assert so_run_replay.json()["runId"] == so_run_id

        # 已运行报表禁止撤销 -> 真人 HTTP undo 返回 409 且 Report.cancel_draft 返回 409
        app.dependency_overrides[get_principal] = lambda: user_a
        undo_after_run = client.post(f"/api/v1/agent/suggestions/{so_undo_id}/undo")
        assert undo_after_run.status_code == 409

        with Session(engine) as check_sess:
            perm_svc = DefaultPermissionService()
            perm_svc.bind(IAMService(engine))
            with pytest.raises(APIError) as exc_info:
                CATALOG_UNDO_RESTORE.apply_reverse(
                    check_sess,
                    action="Report.cancel_draft",
                    entity_id=so_report_id,
                    payload={"permission": "report:write"},
                    principal=user_a,
                    permission_service=perm_svc,
                )
            assert exc_info.value.code is ErrorCode.ILLEGAL_TRANSITION
            assert exc_info.value.status_code == 409

        # user_a 导出非敏感 CSV -> application/octet-stream, 仅含 ORD-A1, 不产生 AuditAlert
        app.dependency_overrides[get_principal] = lambda: user_a
        so_exp = client.get(
            f"/api/v1/reports/runs/{so_run_id}/export",
            headers={"X-Request-ID": "req-rep-so-exp"},
        )
        assert so_exp.status_code == 200
        assert so_exp.headers["content-type"].startswith("application/octet-stream")
        so_csv_rows = list(csv.reader(io.StringIO(so_exp.content.decode("utf-8"))))
        assert so_csv_rows[0] == ["orderNo", "storeId", "warehouseId", "refund"]
        assert len(so_csv_rows) == 2
        assert so_csv_rows[1][0] == "ORD-A1"
        assert so_csv_rows[1][3] == "100000"  # 10.0000 -> 万分位 100000

        # user_b 跨用户导出 user_a 的 runId -> 404
        app.dependency_overrides[get_principal] = lambda: user_b
        assert client.get(f"/api/v1/reports/runs/{so_run_id}/export").status_code == 404

        # empty_user (空范围) 运行 SalesOrder 报表 -> 0 行 CSV
        app.dependency_overrides[get_principal] = lambda: empty_user
        empty_run = client.post(
            f"/api/v1/reports/{so_report_id}/run",
            headers={"Idempotency-Key": "rep-so-empty-r1"},
            json={},
        )
        assert empty_run.status_code == 200
        assert empty_run.json()["rowCount"] == 0
        empty_exp = client.get(f"/api/v1/reports/runs/{empty_run.json()['runId']}/export")
        assert empty_exp.status_code == 200
        empty_csv_rows = list(csv.reader(io.StringIO(empty_exp.content.decode("utf-8"))))
        assert empty_csv_rows == [["orderNo", "storeId", "warehouseId", "refund"]]

        # 4. 其余实体 (InventoryPosition/StockMovement/PurchaseOrder/Shipment/PurchaseReceipt)
        #    验证范围先过滤再聚合及敏感导出 AuditAlert 落库
        app.dependency_overrides[get_principal] = lambda: user_a
        sm_create = client.post(
            "/api/v1/reports",
            headers={"Idempotency-Key": "rep-sm-c1"},
            json={
                "name": "流水成本汇总",
                "sourceEntity": "StockMovement",
                "columns": [
                    {"field": "warehouseId"},
                    {"field": "qtyDelta", "aggregate": "sum"},
                    {"field": "valueDelta", "aggregate": "sum"},
                    {"field": "id", "aggregate": "count"},
                ],
                "filters": [{"field": "qtyDelta", "op": "gte", "value": "5"}],
                "groupBy": "warehouseId",
            },
        )
        assert sm_create.status_code == 201
        sm_run = client.post(
            f"/api/v1/reports/{sm_create.json()['id']}/run",
            headers={"Idempotency-Key": "rep-sm-r1"},
        )
        assert sm_run.status_code == 200
        assert sm_run.json()["rowCount"] == 1
        assert sm_run.json()["containsSensitive"] is True
        sm_run_id = sm_run.json()["runId"]

        sm_exp = client.get(
            f"/api/v1/reports/runs/{sm_run_id}/export",
            headers={"X-Request-ID": "req-rep-sm-exp"},
        )
        assert sm_exp.status_code == 200
        sm_csv_rows = list(csv.reader(io.StringIO(sm_exp.content.decode("utf-8"))))
        assert sm_csv_rows == [
            ["warehouseId", "qtyDelta", "valueDelta", "id"],
            [str(seeded["wh1"]), "10", "1000000", "1"],
        ]

        # Shipment 双仓范围: user_a 仅 wh1 -> 仅匹配 ship_same(wh1->wh1), 排除 ship_cross(wh1->wh2)
        ship_create = client.post(
            "/api/v1/reports",
            headers={"Idempotency-Key": "rep-ship-c1"},
            json={
                "name": "运单双仓范围",
                "sourceEntity": "Shipment",
                "columns": [{"field": "id"}, {"field": "status"}, {"field": "eta"}],
                "filters": [{"field": "eta", "op": "lte", "value": "2026-12-31"}],
            },
        )
        assert ship_create.status_code == 201
        ship_run = client.post(
            f"/api/v1/reports/{ship_create.json()['id']}/run",
            headers={"Idempotency-Key": "rep-ship-r1"},
        )
        assert ship_run.status_code == 200
        assert ship_run.json()["rowCount"] == 1

        # PurchaseOrder & PurchaseReceipt & InventoryPosition
        for entity, cols in (
            ("InventoryPosition", [{"field": "warehouseId"}, {"field": "balanceQty"}]),
            ("PurchaseOrder", [{"field": "id"}, {"field": "total"}, {"field": "rate"}]),
            ("PurchaseReceipt", [{"field": "id"}, {"field": "baseTotal"}]),
        ):
            c_resp = client.post(
                "/api/v1/reports",
                headers={"Idempotency-Key": f"rep-{entity}-c1"},
                json={"name": f"{entity}-范围", "sourceEntity": entity, "columns": cols},
            )
            assert c_resp.status_code == 201
            r_resp = client.post(
                f"/api/v1/reports/{c_resp.json()['id']}/run",
                headers={"Idempotency-Key": f"rep-{entity}-r1"},
            )
            assert r_resp.status_code == 200
            assert r_resp.json()["rowCount"] == 1

        # 5. SHA-256 篡改检测: 修改磁盘文件后 export 返回 409 AUDIT_EXPORT_INTEGRITY_ERROR
        with Session(engine) as fresh_pre:
            sm_run_obj = fresh_pre.get(ReportRun, UUID(sm_run_id))
            assert sm_run_obj is not None
            file_obj = fresh_pre.get(FileObject, sm_run_obj.file_id)
            assert file_obj is not None
            stored_path = Path(file_obj.storage_path)
            assert hashlib.sha256(stored_path.read_bytes()).hexdigest() == file_obj.sha256
            stored_path.write_bytes(b"tampered-csv")

        tamper_resp = client.get(f"/api/v1/reports/runs/{sm_run_id}/export")
        assert tamper_resp.status_code == 409
        assert tamper_resp.json()["code"] == "AUDIT_EXPORT_INTEGRITY_ERROR"

        # 6. 撤权后幂等回放 404
        with Session(engine) as session, session.begin():
            session.add(
                IamPermissionOverride(
                    user_id=user_a.user_id,
                    permission="report:read",
                    effect="deny",
                    reason="revoke report read",
                    data_scopes=[],
                    created_at=datetime.now(UTC),
                )
            )
        revoked_run_replay = client.post(
            f"/api/v1/reports/{so_report_id}/run",
            headers={"Idempotency-Key": "rep-so-r1"},
            json={},
        )
        assert revoked_run_replay.status_code == 404
    finally:
        app.dependency_overrides.clear()

    # 7. 全新 Session 核验 AuditLog, AuditAlert(sensitive_report_export), EntityVersion, EntityEvent
    with Session(engine) as fresh:
        saved_report = fresh.get(Report, UUID(so_report_id))
        assert saved_report is not None
        assert saved_report.version == 3

        create_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.target_type == "Report",
                AuditLog.action == "Report.create",
                AuditLog.request_id == "req-rep-so-c1",
            )
        )
        assert create_audit is not None
        assert create_audit.actor_type == "agent"
        assert create_audit.on_behalf_of == str(user_a.user_id)

        non_sens_export_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.target_type == "Report",
                AuditLog.action == "Report.read_runs_export",
                AuditLog.request_id == "req-rep-so-exp",
            )
        )
        assert non_sens_export_audit is not None
        assert non_sens_export_audit.actor_type == "human"

        sens_export_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.target_type == "Report",
                AuditLog.action == "Report.read_runs_export",
                AuditLog.request_id == "req-rep-sm-exp",
            )
        )
        assert sens_export_audit is not None

        alerts = list(
            fresh.scalars(select(AuditAlert).where(AuditAlert.kind == "sensitive_report_export"))
        )
        assert len(alerts) == 1
        assert alerts[0].status == "open"
        assert alerts[0].audit_log_id == sens_export_audit.id
        assert alerts[0].detail_json["runId"] == sm_run_id

        versions = list(
            fresh.scalars(
                select(EntityVersion)
                .where(
                    EntityVersion.entity_type == "Report",
                    EntityVersion.entity_id == so_report_id,
                )
                .order_by(EntityVersion.version.asc())
            )
        )
        assert len(versions) == 3

        events = list(
            fresh.scalars(
                select(EntityEvent).where(
                    EntityEvent.entity_type == "Report",
                    EntityEvent.entity_id == so_report_id,
                )
            )
        )
        event_types = {ev.event_type for ev in events}
        assert "report.created" in event_types
        assert "report.ran" in event_types

    engine.dispose()
