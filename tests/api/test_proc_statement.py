"""P2-02-statement 供应商对账单 4 接口、北京自然月边界、24h 撤销、高风险审批与审计测试."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.proc_statements import (
    get_procurement_statements,
    post_procurement_statements,
    post_procurement_statements_by_id_dispute,
    post_procurement_statements_by_id_submit,
)
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    Approval,
    AuditLog,
    EntityEvent,
    EntityVersion,
    IamPermissionOverride,
    PurchaseOrder,
    PurchaseReceipt,
    PurchaseReturn,
    Supplier,
    SupplierStatement,
    UserRole,
    Voucher,
    Warehouse,
    WorkflowRule,
)
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...] = (),
    permissions: tuple[str, ...] = (),
) -> Principal:
    now = datetime.now(UTC)
    with Session(engine, expire_on_commit=False) as session, session.begin():
        user = create_user(session, username=username, password="Statement-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="statement api test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _login(client: TestClient, username: str, password: str = "Statement-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def _seed_supplier(
    engine: Any,
    *,
    name: str,
    currency: str = "CNY",
    status: str = "active",
) -> UUID:
    now = datetime.now(UTC)
    supplier_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            Supplier(
                id=supplier_id,
                name=name,
                currency=currency,
                status=status,
                tax_id=None,
                bank_account=None,
                aliases_json=[],
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
    return supplier_id


def _seed_warehouse(engine: Any, *, name: str) -> UUID:
    now = datetime.now(UTC)
    warehouse_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            Warehouse(
                id=warehouse_id,
                name=name,
                kind="domestic",
                country="CN",
                owner="ops",
                status="active",
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
    return warehouse_id


def _seed_po(
    engine: Any,
    *,
    supplier_id: UUID,
    warehouse_id: UUID,
    currency: str,
) -> UUID:
    now = datetime.now(UTC)
    po_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            PurchaseOrder(
                id=po_id,
                supplier_id=supplier_id,
                warehouse_id=warehouse_id,
                currency=currency,
                fx_rate=None,
                status="approved",
                total_amount=Decimal("100.0000"),
                base_total_amount=Decimal("100.0000"),
                origin="human",
                from_plan_line_id=None,
                from_rfq_id=None,
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
    return po_id


def _seed_receipt(
    engine: Any,
    *,
    po_id: UUID,
    supplier_id: UUID,
    warehouse_id: UUID,
    status: str,
    occurred_at: datetime,
    currency: str,
    total_amount: Decimal,
    base_total_amount: Decimal,
) -> UUID:
    now = datetime.now(UTC)
    receipt_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            PurchaseReceipt(
                id=receipt_id,
                po_id=po_id,
                supplier_id=supplier_id,
                warehouse_id=warehouse_id,
                status=status,
                occurred_at=occurred_at,
                currency=currency,
                total_amount=total_amount,
                base_total_amount=base_total_amount,
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
    return receipt_id


def _seed_return(
    engine: Any,
    *,
    po_id: UUID,
    supplier_id: UUID,
    warehouse_id: UUID,
    status: str,
    confirmed_at: datetime | None,
    currency: str,
    total_amount: Decimal,
    base_total_amount: Decimal,
) -> UUID:
    now = datetime.now(UTC)
    return_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            PurchaseReturn(
                id=return_id,
                po_id=po_id,
                supplier_id=supplier_id,
                warehouse_id=warehouse_id,
                status=status,
                confirmed_at=confirmed_at,
                currency=currency,
                total_amount=total_amount,
                base_total_amount=base_total_amount,
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
    return return_id


def test_statement_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/procurement/statements",
            "get",
            "200",
            get_procurement_statements,
            "SupplierStatement",
            "SupplierStatement.list",
            "supplier:read",
            "none",
            "none",
        ),
        (
            "/api/v1/procurement/statements",
            "post",
            "201",
            post_procurement_statements,
            "SupplierStatement",
            "SupplierStatement.create",
            "supplier:create",
            "medium",
            "dispatcher",
        ),
        (
            "/api/v1/procurement/statements/{id}/submit",
            "post",
            "200",
            post_procurement_statements_by_id_submit,
            "SupplierStatement",
            "SupplierStatement.submit",
            "supplier:write",
            "high",
            "dispatcher",
        ),
        (
            "/api/v1/procurement/statements/{id}/dispute",
            "post",
            "200",
            post_procurement_statements_by_id_dispute,
            "SupplierStatement",
            "SupplierStatement.dispute",
            "supplier:write",
            "high",
            "dispatcher",
        ),
    ]
    for path, method, status_key, endpoint, entity, action, permission, risk_tier, idem in expected:
        actual_op = generated[path][method]
        actual_x = actual_op["x-crosserp"]
        draft_x = draft_paths[path][method]["x-crosserp"]
        meta = ENDPOINT_METADATA[endpoint]
        assert status_key in actual_op["responses"]
        assert actual_x["entity"] == entity == draft_x["entity"] == meta.entity
        assert actual_x["action"] == action == draft_x["action"] == meta.action
        assert actual_x["permission"] == permission == draft_x["permission"] == meta.permission
        assert actual_x["riskTier"] == risk_tier == draft_x["riskTier"] == meta.risk_tier
        assert meta.idempotency == idem
    app.state.database_engine.dispose()


def test_statement_auth_csrf_permissions_validation_and_draft_supplier(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    admin_name = f"stmt-admin-{uuid4().hex[:8]}"
    viewer_name = f"stmt-view-{uuid4().hex[:8]}"
    _make_user(engine, admin_name, roles=("owner_manager",))
    _make_user(engine, viewer_name, roles=("external_viewer",))

    sup_active = _seed_supplier(engine, name="对账有效供应商", currency="CNY", status="active")
    sup_draft_row = _seed_supplier(engine, name="库内草稿供应商", currency="CNY", status="draft")
    missing_id = str(uuid4())

    with TestClient(app) as client:
        # 1. 未登录 401
        assert client.get("/api/v1/procurement/statements").status_code == 401
        assert (
            client.post(
                "/api/v1/procurement/statements",
                json={"supplierId": str(sup_active), "period": "2026-04"},
            ).status_code
            == 401
        )
        assert (
            client.post(
                f"/api/v1/procurement/statements/{missing_id}/submit",
                json={"expectedVersion": 1},
            ).status_code
            == 401
        )
        assert (
            client.post(
                f"/api/v1/procurement/statements/{missing_id}/dispute",
                json={"expectedVersion": 1, "reason": "金额不符请核对"},
            ).status_code
            == 401
        )

        # 2. CSRF 校验
        csrf = _login(client, admin_name)
        assert (
            client.post(
                "/api/v1/procurement/statements",
                json={"supplierId": str(sup_active), "period": "2026-04"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/v1/procurement/statements/{missing_id}/submit",
                json={"expectedVersion": 1},
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/v1/procurement/statements/{missing_id}/dispute",
                json={"expectedVersion": 1, "reason": "金额不符请核对"},
            ).status_code
            == 403
        )

        # 3. 禁止客户端提交 balance / amount 等额外字段 (extra="forbid" -> 422)
        for bad_create in (
            {
                "supplierId": str(sup_active),
                "period": "2026-04",
                "balance": {"amountMinor": 9990000, "currency": "CNY"},
            },
            {
                "supplierId": str(sup_active),
                "period": "2026-04",
                "amount": "999.00",
            },
            {
                "supplierId": str(sup_active),
                "period": "2026-04",
                "extraField": "forbidden",
            },
            {"supplierId": str(sup_active), "period": "2026-13"},
            {"supplierId": str(sup_active), "period": "2026-00"},
            {"supplierId": str(sup_active), "period": "2026-4"},
            {"supplierId": str(sup_active), "period": "2026/04"},
            {"supplierId": "   ", "period": "2026-04"},
        ):
            r_bad = client.post(
                "/api/v1/procurement/statements",
                headers={"X-CSRF-Token": csrf, "Idempotency-Key": f"bad-{uuid4().hex[:8]}"},
                json=bad_create,
            )
            assert r_bad.status_code == 422, f"{bad_create} -> {r_bad.status_code}: {r_bad.text}"

        # 4. 供应商不存在 / 非 UUID / 库内 draft / Supplier.create 待审草稿均返 404
        sup_approver = _make_user(
            engine,
            f"stmt-sup-appr-{uuid4().hex[:8]}",
            roles=("admin",),
        )
        with Session(engine) as session, session.begin():
            session.add(
                WorkflowRule(
                    id=uuid4(),
                    approval_type="supplier",
                    version=1,
                    steps_json=[{"kind": "specific_user", "userId": str(sup_approver.user_id)}],
                    enabled=True,
                    updated_at=datetime.now(UTC),
                )
            )

        pending_sup_resp = client.post(
            "/api/v1/procurement/suppliers",
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": "stmt-pending-sup-1"},
            json={"name": "待审草稿供应商", "currency": "CNY"},
        )
        assert pending_sup_resp.status_code in {200, 201}, pending_sup_resp.text
        pending_sup_body = pending_sup_resp.json()
        assert pending_sup_body["state"] == "pending"
        pending_sup_id = pending_sup_body["resolution"]["effect"]["entityId"]

        for invalid_sup in (missing_id, "not-a-uuid", str(sup_draft_row), pending_sup_id):
            r_missing_sup = client.post(
                "/api/v1/procurement/statements",
                headers={"X-CSRF-Token": csrf, "Idempotency-Key": f"msup-{uuid4().hex[:8]}"},
                json={"supplierId": invalid_sup, "period": "2026-04"},
            )
            assert r_missing_sup.status_code == 404, (
                f"{invalid_sup} -> {r_missing_sup.status_code}: {r_missing_sup.text}"
            )

        # 5. submit 缺 expectedVersion / 非法 expectedVersion / extra -> 422; 不存在 -> 404
        for bad_submit in (
            None,
            {},
            {"expectedVersion": -1},
            {"expectedVersion": "1"},
            {"expectedVersion": 1, "extraField": "nope"},
        ):
            r_bad_sub = client.post(
                f"/api/v1/procurement/statements/{missing_id}/submit",
                headers={"X-CSRF-Token": csrf, "Idempotency-Key": f"bsub-{uuid4().hex[:8]}"},
                json=bad_submit,
            )
            assert r_bad_sub.status_code == 422, f"{bad_submit} -> {r_bad_sub.text}"

        assert (
            client.post(
                f"/api/v1/procurement/statements/{missing_id}/submit",
                headers={"X-CSRF-Token": csrf, "Idempotency-Key": "sub-missing-1"},
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/procurement/statements/not-a-uuid/submit",
                headers={"X-CSRF-Token": csrf, "Idempotency-Key": "sub-missing-2"},
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )

        # 6. dispute reason < 5 字符 / 纯空白 / 缺 expectedVersion / extra -> 422; 不存在 -> 404
        for bad_dispute in (
            {"expectedVersion": 1, "reason": "太短"},
            {"expectedVersion": 1, "reason": "     "},
            {"expectedVersion": 1, "reason": "  ab  "},
            {"reason": "缺少版本号原因"},
            {"expectedVersion": -1, "reason": "版本为负原因"},
            {"expectedVersion": 1, "reason": "合法异议原因", "extra": 1},
        ):
            r_bad_dis = client.post(
                f"/api/v1/procurement/statements/{missing_id}/dispute",
                headers={"X-CSRF-Token": csrf, "Idempotency-Key": f"bdis-{uuid4().hex[:8]}"},
                json=bad_dispute,
            )
            assert r_bad_dis.status_code == 422, f"{bad_dispute} -> {r_bad_dis.text}"

        assert (
            client.post(
                f"/api/v1/procurement/statements/{missing_id}/dispute",
                headers={"X-CSRF-Token": csrf, "Idempotency-Key": "dis-missing-1"},
                json={"expectedVersion": 1, "reason": "金额不符请核对"},
            ).status_code
            == 404
        )

        # 7. 成功生成对账单并核验列表查询、排序与详情字段结构
        created = client.post(
            "/api/v1/procurement/statements",
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": "stmt-create-ok"},
            json={"supplierId": str(sup_active), "period": "2026-04"},
        )
        assert created.status_code == 201, created.text
        created_body = created.json()
        assert created_body["supplierId"] == str(sup_active)
        assert created_body["period"] == "2026-04"
        assert created_body["balance"] == {"amountMinor": 0, "currency": "CNY"}
        assert created_body["status"] == "draft"
        assert created_body["version"] == 1
        assert "disputeReason" not in created_body
        assert datetime.fromisoformat(created_body["updatedAt"]).tzinfo is not None

        listed = client.get("/api/v1/procurement/statements?q=2026-04&sort=-period")
        assert listed.status_code == 200, listed.text
        assert listed.json()["total"] == 1
        item = listed.json()["items"][0]
        assert set(item.keys()) == {
            "id",
            "version",
            "supplierId",
            "period",
            "balance",
            "status",
            "updatedAt",
        }
        assert item["id"] == created_body["id"]

        assert client.get("/api/v1/procurement/statements?sort=badField").status_code == 422

        # 8. 无权用户 (external_viewer) 4 接口均返 404
        viewer_csrf = _login(client, viewer_name)
        assert client.get("/api/v1/procurement/statements").status_code == 404
        assert (
            client.post(
                "/api/v1/procurement/statements",
                headers={"X-CSRF-Token": viewer_csrf, "Idempotency-Key": "viewer-c"},
                json={"supplierId": str(sup_active), "period": "2026-05"},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/procurement/statements/{created_body['id']}/submit",
                headers={"X-CSRF-Token": viewer_csrf, "Idempotency-Key": "viewer-s"},
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/procurement/statements/{created_body['id']}/dispute",
                headers={"X-CSRF-Token": viewer_csrf, "Idempotency-Key": "viewer-d"},
                json={"expectedVersion": 1, "reason": "无权提出异议"},
            ).status_code
            == 404
        )

    engine.dispose()


def test_statement_unimplemented_scope_dimension_denied(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    sup_id = _seed_supplier(engine, name="维度拦截供应商", currency="CNY", status="active")
    stmt_id = uuid4()
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        session.add(
            SupplierStatement(
                id=stmt_id,
                supplier_id=sup_id,
                period="2026-04",
                balance_amount=Decimal("100.0000"),
                currency="CNY",
                status="confirmed",
                dispute_reason=None,
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
        )

    # purchaser 角色模板带 purchaseOrder 未实现维度; 补全权限确保拦截来自 scope
    purchaser = _make_user(
        engine,
        f"stmt-purchaser-{uuid4().hex[:8]}",
        roles=("purchaser",),
        permissions=("supplier:read", "supplier:create", "supplier:write"),
    )

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: purchaser

        r_list = client.get("/api/v1/procurement/statements")
        assert r_list.status_code == 403
        assert r_list.json()["code"] == "DATA_SCOPE_DENIED"
        assert r_list.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

        r_create = client.post(
            "/api/v1/procurement/statements",
            headers={"Idempotency-Key": "scope-stmt-create"},
            json={"supplierId": str(sup_id), "period": "2026-05"},
        )
        assert r_create.status_code == 403
        assert r_create.json()["code"] == "DATA_SCOPE_DENIED"
        assert r_create.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

        r_submit = client.post(
            f"/api/v1/procurement/statements/{stmt_id}/submit",
            headers={"Idempotency-Key": "scope-stmt-submit"},
            json={"expectedVersion": 1},
        )
        assert r_submit.status_code == 403
        assert r_submit.json()["code"] == "DATA_SCOPE_DENIED"
        assert r_submit.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

        r_dispute = client.post(
            f"/api/v1/procurement/statements/{stmt_id}/dispute",
            headers={"Idempotency-Key": "scope-stmt-dispute"},
            json={"expectedVersion": 1, "reason": "范围拦截测试原因"},
        )
        assert r_dispute.status_code == 403
        assert r_dispute.json()["code"] == "DATA_SCOPE_DENIED"
        assert r_dispute.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

    engine.dispose()


def test_statement_beijing_month_boundary_balance_currency_and_cancel_draft(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    wh_id = _seed_warehouse(engine, name="对账测试仓")
    sup_usd = _seed_supplier(engine, name="同币种USD供应商", currency="USD", status="active")
    sup_mixed = _seed_supplier(engine, name="跨币种供应商", currency="USD", status="active")
    sup_other = _seed_supplier(engine, name="干扰供应商", currency="USD", status="active")

    po_usd = _seed_po(engine, supplier_id=sup_usd, warehouse_id=wh_id, currency="USD")
    po_mixed = _seed_po(engine, supplier_id=sup_mixed, warehouse_id=wh_id, currency="USD")
    po_other = _seed_po(engine, supplier_id=sup_other, warehouse_id=wh_id, currency="USD")

    # 1. 同币种 USD 供应商在 2026-04 北京自然月 [2026-03-31 16:00:00Z, 2026-04-30 16:00:00Z)
    # 边界外: 2026-03-31 15:59:59Z (北京时间 2026-03-31 23:59:59) 不计入 2026-04
    _seed_receipt(
        engine,
        po_id=po_usd,
        supplier_id=sup_usd,
        warehouse_id=wh_id,
        status="confirmed",
        occurred_at=datetime(2026, 3, 31, 15, 59, 59, tzinfo=UTC),
        currency="USD",
        total_amount=Decimal("999.0000"),
        base_total_amount=Decimal("7192.8000"),
    )
    # 边界内: 2026-03-31 16:30:00Z (跨 UTC 零点但属于北京时间 2026-04-01 00:30:00) -> +120.50 USD
    _seed_receipt(
        engine,
        po_id=po_usd,
        supplier_id=sup_usd,
        warehouse_id=wh_id,
        status="confirmed",
        occurred_at=datetime(2026, 3, 31, 16, 30, 0, tzinfo=UTC),
        currency="USD",
        total_amount=Decimal("120.5000"),
        base_total_amount=Decimal("867.6000"),
    )
    # 边界内: 2026-04-30 15:59:59Z (北京时间 2026-04-30 23:59:59) 退货 -> -20.25 USD
    _seed_return(
        engine,
        po_id=po_usd,
        supplier_id=sup_usd,
        warehouse_id=wh_id,
        status="confirmed",
        confirmed_at=datetime(2026, 4, 30, 15, 59, 59, tzinfo=UTC),
        currency="USD",
        total_amount=Decimal("20.2500"),
        base_total_amount=Decimal("145.8000"),
    )
    # 边界外: 2026-04-30 16:00:00Z (北京时间 2026-05-01 00:00:00) 不计入 2026-04
    _seed_receipt(
        engine,
        po_id=po_usd,
        supplier_id=sup_usd,
        warehouse_id=wh_id,
        status="confirmed",
        occurred_at=datetime(2026, 4, 30, 16, 0, 0, tzinfo=UTC),
        currency="USD",
        total_amount=Decimal("500.0000"),
        base_total_amount=Decimal("3600.0000"),
    )
    # 区间内 draft 单据不计入
    _seed_receipt(
        engine,
        po_id=po_usd,
        supplier_id=sup_usd,
        warehouse_id=wh_id,
        status="draft",
        occurred_at=datetime(2026, 4, 15, 10, 0, 0, tzinfo=UTC),
        currency="USD",
        total_amount=Decimal("888.0000"),
        base_total_amount=Decimal("6393.6000"),
    )
    _seed_return(
        engine,
        po_id=po_usd,
        supplier_id=sup_usd,
        warehouse_id=wh_id,
        status="draft",
        confirmed_at=datetime(2026, 4, 16, 10, 0, 0, tzinfo=UTC),
        currency="USD",
        total_amount=Decimal("777.0000"),
        base_total_amount=Decimal("5594.4000"),
    )
    # 其他供应商区间内单据不计入
    _seed_receipt(
        engine,
        po_id=po_other,
        supplier_id=sup_other,
        warehouse_id=wh_id,
        status="confirmed",
        occurred_at=datetime(2026, 4, 10, 10, 0, 0, tzinfo=UTC),
        currency="USD",
        total_amount=Decimal("333.0000"),
        base_total_amount=Decimal("2397.6000"),
    )

    # 2. 跨币种供应商: USD 收货(base 720.00 CNY) - EUR 退货(base 160.00 CNY) = 560.00 CNY
    _seed_receipt(
        engine,
        po_id=po_mixed,
        supplier_id=sup_mixed,
        warehouse_id=wh_id,
        status="confirmed",
        occurred_at=datetime(2026, 4, 5, 8, 0, 0, tzinfo=UTC),
        currency="USD",
        total_amount=Decimal("100.0000"),
        base_total_amount=Decimal("720.0000"),
    )
    _seed_return(
        engine,
        po_id=po_mixed,
        supplier_id=sup_mixed,
        warehouse_id=wh_id,
        status="confirmed",
        confirmed_at=datetime(2026, 4, 12, 8, 0, 0, tzinfo=UTC),
        currency="EUR",
        total_amount=Decimal("20.0000"),
        base_total_amount=Decimal("160.0000"),
    )

    operator = _make_user(
        engine,
        f"stmt-op-{uuid4().hex[:8]}",
        roles=("operator",),
        permissions=(
            "supplier:read",
            "supplier:create",
            "supplier:write",
            "approval:create",
            "agent_suggestion:create",
            "agent_suggestion:read",
        ),
    )
    agent = Principal(
        user_id=operator.user_id,
        roles=operator.roles,
        actor_type=ActorType.AGENT,
        agent_id="proc-statement-agent",
        on_behalf_of=operator.user_id,
        delegation_id="dlg-stmt-boundary",
        channel="mcp",
    )

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: agent

        # 验证同币种原币净额 (120.50 - 20.25 = 100.25 USD -> 1002500)
        r_usd = client.post(
            "/api/v1/procurement/statements",
            headers={"Idempotency-Key": "stmt-usd-202604"},
            json={"supplierId": str(sup_usd), "period": "2026-04"},
        )
        assert r_usd.status_code == 201, r_usd.text
        usd_body = r_usd.json()
        assert usd_body["balance"] == {"amountMinor": 1002500, "currency": "USD"}
        assert usd_body["status"] == "draft"
        usd_undo_id = usd_body["undoId"]

        # 同 (supplierId, period) 重复建单 -> 409
        r_dup = client.post(
            "/api/v1/procurement/statements",
            headers={"Idempotency-Key": "stmt-usd-202604-dup"},
            json={"supplierId": str(sup_usd), "period": "2026-04"},
        )
        assert r_dup.status_code == 409
        assert r_dup.json()["code"] == "ILLEGAL_TRANSITION"

        # 验证跨币种按本位币 CNY 净额 (720 - 160 = 560 CNY -> 5600000)
        r_mixed = client.post(
            "/api/v1/procurement/statements",
            headers={"Idempotency-Key": "stmt-mixed-202604"},
            json={"supplierId": str(sup_mixed), "period": "2026-04"},
        )
        assert r_mixed.status_code == 201, r_mixed.text
        mixed_body = r_mixed.json()
        assert mixed_body["balance"] == {"amountMinor": 5600000, "currency": "CNY"}
        mixed_id = mixed_body["id"]
        mixed_undo_id = mixed_body["undoId"]

        # 24h 撤销草稿成功
        app.dependency_overrides[get_principal] = lambda: operator
        r_undo_ok = client.post(f"/api/v1/agent/suggestions/{usd_undo_id}/undo")
        assert r_undo_ok.status_code == 200, r_undo_ok.text
        assert r_undo_ok.json()["undone"] is True
        with Session(engine) as fresh:
            assert fresh.get(SupplierStatement, UUID(usd_body["id"])) is None

        # 提交审批后 (awaiting_initiator) 禁止 24h 撤销 (409)
        app.dependency_overrides[get_principal] = lambda: agent
        r_sub = client.post(
            f"/api/v1/procurement/statements/{mixed_id}/submit",
            headers={"Idempotency-Key": "stmt-mixed-sub"},
            json={"expectedVersion": 1},
        )
        assert r_sub.status_code == 200, r_sub.text
        assert r_sub.json()["state"] == "awaiting_initiator"
        mixed_app_id = r_sub.json()["approvalId"]

        app.dependency_overrides[get_principal] = lambda: operator
        r_undo_pending = client.post(f"/api/v1/agent/suggestions/{mixed_undo_id}/undo")
        assert r_undo_pending.status_code == 409
        assert r_undo_pending.json()["code"] == "ILLEGAL_TRANSITION"

        # 发起人确认后变为 confirmed, 仍然禁止 24h 撤销 (409)
        r_ic = client.post(
            f"/api/v1/approvals/{mixed_app_id}/initiator-confirm",
            json={"expectedVersion": 1, "id": mixed_id},
        )
        assert r_ic.status_code == 200, r_ic.text
        r_undo_confirmed = client.post(f"/api/v1/agent/suggestions/{mixed_undo_id}/undo")
        assert r_undo_confirmed.status_code == 409
        assert r_undo_confirmed.json()["code"] == "CONFLICT_VERSION"

    engine.dispose()


def test_statement_state_machine_high_risk_approval_idempotency_and_audit(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    wh_id = _seed_warehouse(engine, name="审批流测试仓")
    sup_id = _seed_supplier(engine, name="审批流供应商", currency="CNY", status="active")
    sup2_id = _seed_supplier(engine, name="他人独立供应商", currency="CNY", status="active")
    po_id = _seed_po(engine, supplier_id=sup_id, warehouse_id=wh_id, currency="CNY")
    _seed_receipt(
        engine,
        po_id=po_id,
        supplier_id=sup_id,
        warehouse_id=wh_id,
        status="confirmed",
        occurred_at=datetime(2026, 4, 20, 10, 0, 0, tzinfo=UTC),
        currency="CNY",
        total_amount=Decimal("250.0000"),
        base_total_amount=Decimal("250.0000"),
    )

    initiator = _make_user(
        engine,
        f"stmt-init-{uuid4().hex[:8]}",
        roles=("operator",),
        permissions=(
            "supplier:read",
            "supplier:create",
            "supplier:write",
            "approval:create",
            "agent_suggestion:create",
            "agent_suggestion:read",
        ),
    )
    approver = _make_user(
        engine,
        f"stmt-approver-{uuid4().hex[:8]}",
        roles=("admin",),
        permissions=("supplier:read",),
    )
    other_user = _make_user(
        engine,
        f"stmt-other-{uuid4().hex[:8]}",
        roles=("operator",),
        permissions=("supplier:read", "supplier:create", "supplier:write"),
    )
    agent_initiator = Principal(
        user_id=initiator.user_id,
        roles=initiator.roles,
        actor_type=ActorType.AGENT,
        agent_id="proc-stmt-agent",
        on_behalf_of=initiator.user_id,
        delegation_id="dlg-stmt-flow",
        channel="mcp",
    )

    with TestClient(app) as client:
        # 1. Agent 创建草稿对账单 (medium) + 幂等回放/冲突/他人隔离
        app.dependency_overrides[get_principal] = lambda: agent_initiator
        ai_create = client.post(
            "/api/v1/procurement/statements",
            headers={"Idempotency-Key": "ai-stmt-c1", "X-Request-ID": "req-ai-stmt-c1"},
            json={"supplierId": str(sup_id), "period": "2026-04"},
        )
        assert ai_create.status_code == 201, ai_create.text
        stmt_id = ai_create.json()["id"]
        assert ai_create.json()["balance"] == {"amountMinor": 2500000, "currency": "CNY"}
        assert ai_create.json()["status"] == "draft"
        assert ai_create.json()["version"] == 1

        ai_replay = client.post(
            "/api/v1/procurement/statements",
            headers={"Idempotency-Key": "ai-stmt-c1"},
            json={"supplierId": str(sup_id), "period": "2026-04"},
        )
        assert ai_replay.status_code == 201
        assert ai_replay.json() == ai_create.json()

        ai_conflict = client.post(
            "/api/v1/procurement/statements",
            headers={"Idempotency-Key": "ai-stmt-c1"},
            json={"supplierId": str(sup_id), "period": "2026-05"},
        )
        assert ai_conflict.status_code == 409
        assert ai_conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

        app.dependency_overrides[get_principal] = lambda: other_user
        other_create = client.post(
            "/api/v1/procurement/statements",
            headers={"Idempotency-Key": "ai-stmt-c1", "X-Request-ID": "req-other-stmt-c1"},
            json={"supplierId": str(sup2_id), "period": "2026-04"},
        )
        assert other_create.status_code == 201
        assert other_create.json()["id"] != stmt_id

        # 2. draft 直接 dispute 必须被 409 ILLEGAL_TRANSITION 拒
        app.dependency_overrides[get_principal] = lambda: agent_initiator
        draft_dispute = client.post(
            f"/api/v1/procurement/statements/{stmt_id}/dispute",
            headers={"Idempotency-Key": "ai-stmt-bad-dispute"},
            json={"expectedVersion": 1, "reason": "草稿不允许直接异议"},
        )
        assert draft_dispute.status_code == 409
        assert draft_dispute.json()["code"] == "ILLEGAL_TRANSITION"

        # 3. submit 版本冲突 409
        bad_ver_sub = client.post(
            f"/api/v1/procurement/statements/{stmt_id}/submit",
            headers={"Idempotency-Key": "ai-stmt-bad-ver"},
            json={"expectedVersion": 99},
        )
        assert bad_ver_sub.status_code == 409
        assert bad_ver_sub.json()["code"] == "CONFLICT_VERSION"

        # 4. 配置 WorkflowRule: Agent 提交 submit -> pending -> 审批前不变 -> 驳回 -> 重提批准
        with Session(engine) as session, session.begin():
            session.add(
                WorkflowRule(
                    id=uuid4(),
                    approval_type="supplierstatement",
                    version=1,
                    steps_json=[{"kind": "specific_user", "userId": str(approver.user_id)}],
                    enabled=True,
                    updated_at=datetime.now(UTC),
                )
            )

        ai_submit = client.post(
            f"/api/v1/procurement/statements/{stmt_id}/submit",
            headers={"Idempotency-Key": "ai-stmt-sub1", "X-Request-ID": "req-ai-stmt-sub1"},
            json={"expectedVersion": 1, "comment": "AI提交月度对账单"},
        )
        assert ai_submit.status_code == 200, ai_submit.text
        assert ai_submit.json()["state"] == "pending"
        assert ai_submit.json()["applied"] is False
        sub_app_id = ai_submit.json()["approvalId"]

        # 审批前保持 draft 与 version=1
        with Session(engine) as fresh:
            row = fresh.get(SupplierStatement, UUID(stmt_id))
            assert row is not None and row.status == "draft" and row.version == 1

        # 驳回后仍为 draft 与 version=1
        app.dependency_overrides[get_principal] = lambda: approver
        r_reject = client.post(
            f"/api/v1/approvals/{sub_app_id}/decide",
            json={"decision": "reject", "comment": "需补充对账明细"},
        )
        assert r_reject.status_code == 200, r_reject.text
        with Session(engine) as fresh:
            row = fresh.get(SupplierStatement, UUID(stmt_id))
            assert row is not None and row.status == "draft" and row.version == 1

        # 重新提交并审批通过 -> confirmed, version=2
        app.dependency_overrides[get_principal] = lambda: initiator
        hum_submit = client.post(
            f"/api/v1/procurement/statements/{stmt_id}/submit",
            headers={"Idempotency-Key": "hum-stmt-sub2", "X-Request-ID": "req-hum-stmt-sub2"},
            json={"expectedVersion": 1},
        )
        assert hum_submit.status_code == 200, hum_submit.text
        sub_app_id2 = hum_submit.json()["approvalId"]

        app.dependency_overrides[get_principal] = lambda: approver
        r_approve_sub = client.post(
            f"/api/v1/approvals/{sub_app_id2}/decide",
            json={"decision": "approve", "comment": "对账一致"},
        )
        assert r_approve_sub.status_code == 200, r_approve_sub.text
        assert r_approve_sub.json()["status"] == "approved"

        with Session(engine) as fresh:
            row = fresh.get(SupplierStatement, UUID(stmt_id))
            assert row is not None and row.status == "confirmed" and row.version == 2

        # confirmed 再 submit -> 409 ILLEGAL_TRANSITION
        app.dependency_overrides[get_principal] = lambda: initiator
        resubmit = client.post(
            f"/api/v1/procurement/statements/{stmt_id}/submit",
            headers={"Idempotency-Key": "stmt-resubmit-confirmed"},
            json={"expectedVersion": 2},
        )
        assert resubmit.status_code == 409
        assert resubmit.json()["code"] == "ILLEGAL_TRANSITION"

        # 5. confirmed -> dispute (版本冲突 409, 审批前不变, 审批后 disputed + reason)
        bad_ver_dispute = client.post(
            f"/api/v1/procurement/statements/{stmt_id}/dispute",
            headers={"Idempotency-Key": "stmt-bad-ver-dispute"},
            json={"expectedVersion": 1, "reason": "版本过期测试"},
        )
        assert bad_ver_dispute.status_code == 409
        assert bad_ver_dispute.json()["code"] == "CONFLICT_VERSION"

        app.dependency_overrides[get_principal] = lambda: agent_initiator
        ai_dispute = client.post(
            f"/api/v1/procurement/statements/{stmt_id}/dispute",
            headers={"Idempotency-Key": "ai-stmt-dis1", "X-Request-ID": "req-ai-stmt-dis1"},
            json={"expectedVersion": 2, "reason": "  退货批次少计 50 元, 请核查  "},
        )
        assert ai_dispute.status_code == 200, ai_dispute.text
        assert ai_dispute.json()["state"] == "pending"
        assert ai_dispute.json()["applied"] is False
        dis_app_id = ai_dispute.json()["approvalId"]

        # 审批前保持 confirmed, dispute_reason 为空, version=2
        with Session(engine) as fresh:
            row = fresh.get(SupplierStatement, UUID(stmt_id))
            assert (
                row is not None
                and row.status == "confirmed"
                and row.dispute_reason is None
                and row.version == 2
            )

        # 审批通过 -> disputed, dispute_reason 写入, version=3
        app.dependency_overrides[get_principal] = lambda: approver
        r_approve_dis = client.post(
            f"/api/v1/approvals/{dis_app_id}/decide",
            json={"decision": "approve", "comment": "确认进入争议核查"},
        )
        assert r_approve_dis.status_code == 200, r_approve_dis.text
        assert r_approve_dis.json()["status"] == "approved"

        with Session(engine) as fresh:
            row = fresh.get(SupplierStatement, UUID(stmt_id))
            assert (
                row is not None
                and row.status == "disputed"
                and row.dispute_reason == "退货批次少计 50 元, 请核查"
                and row.version == 3
            )

        # disputed 再次 dispute 或 submit -> 409 ILLEGAL_TRANSITION
        app.dependency_overrides[get_principal] = lambda: initiator
        r_redispute = client.post(
            f"/api/v1/procurement/statements/{stmt_id}/dispute",
            headers={"Idempotency-Key": "stmt-redispute"},
            json={"expectedVersion": 3, "reason": "已争议不可再争议"},
        )
        assert r_redispute.status_code == 409
        assert r_redispute.json()["code"] == "ILLEGAL_TRANSITION"

        r_disputed_sub = client.post(
            f"/api/v1/procurement/statements/{stmt_id}/submit",
            headers={"Idempotency-Key": "stmt-disputed-sub"},
            json={"expectedVersion": 3},
        )
        assert r_disputed_sub.status_code == 409
        assert r_disputed_sub.json()["code"] == "ILLEGAL_TRANSITION"

        # 详情列表验证包含 disputeReason
        app.dependency_overrides[get_principal] = lambda: approver
        listed_after = client.get(f"/api/v1/procurement/statements?q={stmt_id}")
        assert listed_after.status_code == 200
        assert listed_after.json()["total"] == 1
        assert listed_after.json()["items"][0]["status"] == "disputed"
        assert listed_after.json()["items"][0]["disputeReason"] == "退货批次少计 50 元, 请核查"

        # 6. 权限收回后回放返 404
        with Session(engine) as session, session.begin():
            for override in session.scalars(
                select(IamPermissionOverride).where(
                    IamPermissionOverride.user_id == initiator.user_id
                )
            ):
                session.delete(override)

        app.dependency_overrides[get_principal] = lambda: agent_initiator
        revoked_replay = client.post(
            "/api/v1/procurement/statements",
            headers={"Idempotency-Key": "ai-stmt-c1"},
            json={"supplierId": str(sup_id), "period": "2026-04"},
        )
        assert revoked_replay.status_code == 404

    # 7. 全新 Session 核验 AuditLog, EntityVersion, EntityEvent 且 P2 不生成应付凭证
    with Session(engine) as fresh:
        ai_audits = list(
            fresh.scalars(
                select(AuditLog).where(
                    AuditLog.target_type == "SupplierStatement",
                    AuditLog.request_id.in_(
                        ("req-ai-stmt-c1", "req-ai-stmt-sub1", "req-ai-stmt-dis1")
                    ),
                )
            )
        )
        assert len(ai_audits) >= 3
        for audit in ai_audits:
            assert audit.actor_type == "agent"
            assert audit.on_behalf_of == str(initiator.user_id)

        max_ev = fresh.scalar(
            select(func.max(EntityVersion.version)).where(
                EntityVersion.entity_type == "SupplierStatement",
                EntityVersion.entity_id == stmt_id,
            )
        )
        assert max_ev == 3

        events = list(
            fresh.scalars(
                select(EntityEvent.event_type).where(
                    EntityEvent.entity_type == "SupplierStatement",
                    EntityEvent.entity_id == stmt_id,
                )
            )
        )
        assert "supplier_statement.created" in events
        assert "supplier_statement.submitted" in events
        assert "supplier_statement.dispute.done" in events
        assert "notification.daily_summary" in events
        assert "approval.decided" in events

        voucher_count = fresh.scalar(select(func.count()).select_from(Voucher))
        assert voucher_count == 0

        approved_count = fresh.scalar(
            select(func.count())
            .select_from(Approval)
            .where(
                Approval.target_type == "SupplierStatement",
                Approval.target_id == stmt_id,
                Approval.state == "approved",
            )
        )
        assert approved_count == 2

    engine.dispose()
