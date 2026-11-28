"""P3-02-twin-scenarios 7 接口全量测试: 快照、零正式库写入与转草稿."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.audit.log import verify_chain
from crosserp.auth.roles import Role
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AccountingPeriod,
    Approval,
    CashTransaction,
    Clearing,
    DemandFactor,
    EmployeeAdvance,
    ExpenseClaim,
    IamDataScopeRule,
    IamPermissionOverride,
    IamRole,
    InventoryDoc,
    InventoryDocLine,
    Listing,
    MappingRule,
    PurchaseOrder,
    PurchaseOrderLine,
    ReplenishmentPlan,
    ReplenishmentPlanLine,
    SalesOrder,
    SalesOrderLine,
    Settlement,
    Sku,
    SkuCost,
    StockBalance,
    StockCount,
    StockCountLine,
    StockMovement,
    Store,
    Supplier,
    TwinScenario,
    UserRole,
    UserWarehouseGrant,
    Voucher,
    VoucherLine,
    Warehouse,
    WorkflowRule,
)
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.principal import ActorType, Principal, get_principal

_PASSWORD = "P3-twin-scenarios-test-123"

_FORMAL_TABLES: tuple[type[Any], ...] = (
    AccountingPeriod,
    CashTransaction,
    Clearing,
    DemandFactor,
    EmployeeAdvance,
    ExpenseClaim,
    InventoryDoc,
    InventoryDocLine,
    Listing,
    MappingRule,
    PurchaseOrder,
    PurchaseOrderLine,
    ReplenishmentPlan,
    ReplenishmentPlanLine,
    SalesOrder,
    SalesOrderLine,
    Settlement,
    Sku,
    SkuCost,
    StockBalance,
    StockCount,
    StockCountLine,
    StockMovement,
    Store,
    Supplier,
    Voucher,
    VoucherLine,
    Warehouse,
)


def _setup_user(
    engine: Any,
    *,
    role: str | None = Role.ADMIN.value,
    extra_permissions: tuple[str, ...] = (),
    warehouse_ids: tuple[UUID, ...] = (),
) -> UUID:
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        user = create_user(
            session,
            username=f"p3twin-{uuid4().hex[:10]}",
            password=_PASSWORD,
        )
        if role is not None:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for perm in extra_permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=perm,
                    effect="allow",
                    reason="p3 twin test grant",
                    data_scopes=[],
                    created_at=now,
                )
            )
        for wh_id in warehouse_ids:
            session.add(
                UserWarehouseGrant(
                    user_id=user.id,
                    warehouse_id=wh_id,
                    granted_by=user.id,
                    granted_at=now,
                )
            )
        return user.id


def _use_principal(
    client: TestClient,
    user_id: UUID,
    *,
    roles: frozenset[str] = frozenset({Role.ADMIN.value}),
    agent: bool = False,
) -> Principal:
    principal = Principal(
        user_id=user_id,
        roles=roles,
        actor_type=ActorType.AGENT if agent else ActorType.HUMAN,
        agent_id="p3-twin-agent" if agent else None,
        on_behalf_of=user_id if agent else None,
        channel="mcp" if agent else "web",
        run_id="p3-twin-run" if agent else None,
    )
    client.app.dependency_overrides[get_principal] = lambda: principal
    return principal


def _formal_tables_fingerprint(session: Session) -> dict[str, tuple[int, str]]:
    """计算全部正式业务表的行数与内容 SHA-256 指纹, 用于验证零写入."""
    snapshot: dict[str, tuple[int, str]] = {}
    for model in _FORMAL_TABLES:
        rows = list(session.scalars(select(model).order_by(model.id.asc())))
        serialized: list[dict[str, Any]] = []
        for row in rows:
            item: dict[str, Any] = {}
            for col in model.__table__.columns:
                val = getattr(row, col.name)
                if isinstance(val, datetime):
                    item[col.name] = val.astimezone(UTC).isoformat()
                elif isinstance(val, (UUID, Decimal)):
                    item[col.name] = str(val)
                else:
                    item[col.name] = val
            serialized.append(item)
        digest = hashlib.sha256(
            json.dumps(serialized, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        ).hexdigest()
        snapshot[model.__tablename__] = (len(rows), digest)
    return snapshot


def _seed_business_baseline(session: Session) -> dict[str, Any]:
    now = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
    store = Store(
        id=uuid4(),
        platform="amazon",
        marketplace="US",
        name="孪生测试店铺",
        currency="USD",
    )
    wh_a = Warehouse(
        id=uuid4(),
        name="美西主仓A",
        kind="fba",
        country="US",
        status="active",
        version=1,
        created_at=now,
        updated_at=now,
    )
    wh_b = Warehouse(
        id=uuid4(),
        name="美东备仓B",
        kind="3pl",
        country="US",
        status="active",
        version=1,
        created_at=now,
        updated_at=now,
    )
    supplier = Supplier(
        id=uuid4(),
        name="孪生测试供应商",
        currency="CNY",
        status="active",
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    sku = Sku(
        id=uuid4(),
        store_id=store.id,
        platform_sku="PSKU-TWIN-1",
        internal_sku="SKU-TWIN-001",
        title="孪生测试商品",
        active=True,
        created_at=now,
        updated_at=now,
    )
    listing = Listing(
        id=uuid4(),
        store_id=store.id,
        platform_sku="PSKU-TWIN-1",
        price=Decimal("100.0000"),
        currency="CNY",
        status="active",
        version=1,
        created_at=now,
        updated_at=now,
    )
    balance = StockBalance(
        id=uuid4(),
        warehouse_id=wh_a.id,
        internal_sku="SKU-TWIN-001",
        batch_id=None,
        batch_key="",
        on_hand=20,
        reserved=0,
        balance_amount_minor=Decimal("800.0000"),
        currency="CNY",
        moving_avg_unit_cost="40.0000",
        is_sellable=True,
        version=1,
        updated_at=now,
    )
    cash = CashTransaction(
        id=uuid4(),
        store_id=store.id,
        account_id="BANK-CNY-01",
        currency="CNY",
        amount=Decimal("5000.0000"),
        base_amount=Decimal("5000.0000"),
        value_date=now.date(),
        counterparty="期初资金",
        reference_no="CASH-INIT-1",
        status="matched",
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    period = AccountingPeriod(
        id=uuid4(),
        period="2026-11",
        status="open",
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add_all([store, wh_a, wh_b, supplier, period])
    session.flush()
    session.add_all([sku, listing, balance, cash])
    session.flush()
    return {
        "store_id": store.id,
        "wh_a_id": wh_a.id,
        "wh_b_id": wh_b.id,
        "supplier_id": supplier.id,
        "listing_id": listing.id,
        "internal_sku": "SKU-TWIN-001",
    }


def test_p3_twin_scenarios_openapi_metadata_and_auth_guards(
    json_client: TestClient, api_engine: Any
) -> None:
    """校验 7 接口的 OpenAPI x-crosserp 元数据、401 未登录与 404 无权访问."""
    paths = json_client.app.openapi()["paths"]
    expected = {
        "/api/v1/twin/snapshots": (
            "post",
            "TwinSnapshot",
            "TwinSnapshot.create",
            "report:create",
            "low",
        ),
        "/api/v1/twin/scenarios": (
            "post",
            "TwinScenario",
            "TwinScenario.create",
            "report:create",
            "low",
        ),
        "/api/v1/twin/scenarios/{id}": (
            "get",
            "TwinScenario",
            "TwinScenario.get",
            "report:read",
            "none",
        ),
        "/api/v1/twin/scenarios/{id}/simulate": (
            "post",
            "TwinScenario",
            "TwinScenario.simulate",
            "report:create",
            "low",
        ),
        "/api/v1/twin/scenarios/{id}/diff": (
            "get",
            "TwinScenario",
            "TwinScenario.read_diff",
            "report:read",
            "none",
        ),
        "/api/v1/twin/scenarios/{id}/promote": (
            "post",
            "TwinScenario",
            "TwinScenario.promote",
            "report:submit",
            "high",
        ),
        "/api/v1/twin/scenarios/{id}/archive": (
            "post",
            "TwinScenario",
            "TwinScenario.archive",
            "report:write",
            "low",
        ),
    }
    for path, (method, entity, action, perm, risk) in expected.items():
        assert paths[path][method]["x-crosserp"] == {
            "entity": entity,
            "action": action,
            "permission": perm,
            "riskTier": risk,
        }

    # 401 未登录与 404 无权访问(传入各端点最小合法请求体, 确保先过参数校验进入鉴权)
    valid_bodies: dict[str, dict[str, Any]] = {
        "/api/v1/twin/snapshots": {},
        "/api/v1/twin/scenarios": {"name": "auth-guard-test"},
        "/api/v1/twin/scenarios/{id}/simulate": {
            "actions": [{"actionId": "StockCount.create", "params": {}}]
        },
        "/api/v1/twin/scenarios/{id}/promote": {"actionIndexes": [0]},
        "/api/v1/twin/scenarios/{id}/archive": {},
    }
    for path, (method, *_rest) in expected.items():
        url = path.replace("{id}", str(uuid4()))
        resp = (
            json_client.get(url)
            if method == "get"
            else json_client.post(
                url,
                json=valid_bodies[path],
                headers={"Idempotency-Key": f"anon-{path}"},
            )
        )
        assert resp.status_code == 401
        assert resp.json()["code"] == "AUTH_REQUIRED"

    # 404 无权访问
    nobody_id = _setup_user(api_engine, role=None)
    _use_principal(json_client, nobody_id, roles=frozenset())
    for path, (method, *_rest) in expected.items():
        url = path.replace("{id}", str(uuid4()))
        resp = (
            json_client.get(url)
            if method == "get"
            else json_client.post(
                url,
                json=valid_bodies[path],
                headers={"Idempotency-Key": f"noperm-{path}"},
            )
        )
        assert resp.status_code == 404
        assert resp.json()["code"] == "FORBIDDEN"


def test_snapshot_simulate_zero_formal_writes_diff_and_read_only_guards(
    json_client: TestClient, api_engine: Any
) -> None:
    """校验快照、派生推演、确定性 diff 万分位计算、零正式表写入与 409 SCENARIO_READ_ONLY."""
    admin_id = _setup_user(api_engine, role=Role.ADMIN.value)
    _use_principal(json_client, admin_id)

    with Session(api_engine) as session, session.begin():
        refs = _seed_business_baseline(session)

    with Session(api_engine) as before_sess:
        before_fp = _formal_tables_fingerprint(before_sess)

    # 1. 手工打快照
    snap_resp = json_client.post(
        "/api/v1/twin/snapshots",
        json={"kind": "manual", "scope": ["all"]},
        headers={"Idempotency-Key": "snap-create-1"},
    )
    assert snap_resp.status_code == 200
    snap_data = snap_resp.json()
    assert snap_data["kind"] == "manual"
    assert len(snap_data["hash"]) == 64
    assert snap_data["scope"] == ["all"]
    snap_id = snap_data["id"]

    # 幂等重放
    snap_replay = json_client.post(
        "/api/v1/twin/snapshots",
        json={"kind": "manual", "scope": ["all"]},
        headers={"Idempotency-Key": "snap-create-1"},
    )
    assert snap_replay.status_code == 200
    assert snap_replay.json()["id"] == snap_id

    # 禁止传入 float
    float_bad = json_client.post(
        "/api/v1/twin/scenarios",
        json={"name": "浮点拒绝", "assumptions": {"feeRate": 0.12}},
        headers={"Idempotency-Key": "scen-float"},
    )
    assert float_bad.status_code == 422

    # 2. 基于快照派生推演
    scen_resp = json_client.post(
        "/api/v1/twin/scenarios",
        json={
            "name": "补货与调价推演",
            "baseSnapshotId": snap_id,
            "assumptions": {"horizonDays": 30},
        },
        headers={"Idempotency-Key": "scen-create-1"},
    )
    assert scen_resp.status_code == 200
    scen_data = scen_resp.json()
    assert scen_data["status"] == "draft"
    assert scen_data["baseSnapshotId"] == snap_id
    assert scen_data["version"] == 1
    scen_id = scen_data["id"]

    # 3. 执行隔离模拟动作: 补货 +30 (40元/件), 调价到 120元, 费率调为 0.10
    sim_resp = json_client.post(
        f"/api/v1/twin/scenarios/{scen_id}/simulate",
        json={
            "expectedVersion": 1,
            "actions": [
                {
                    "actionId": "PurchaseOrder.create",
                    "params": {
                        "supplierId": str(refs["supplier_id"]),
                        "warehouseId": str(refs["wh_a_id"]),
                        "currency": "CNY",
                        "lines": [
                            {
                                "internalSku": refs["internal_sku"],
                                "qty": 30,
                                "unitPrice": "40.0000",
                            }
                        ],
                    },
                },
                {
                    "actionId": "Listing.update",
                    "params": {"listingId": str(refs["listing_id"]), "price": "120.0000"},
                },
                {
                    "actionId": "MappingRule.update",
                    "params": {"feeRate": "0.1000"},
                },
            ],
        },
        headers={"Idempotency-Key": "scen-sim-1"},
    )
    assert sim_resp.status_code == 200
    sim_data = sim_resp.json()
    assert sim_data["status"] == "simulated"
    assert sim_data["version"] == 2
    assert len(sim_data["simulatedActions"]) == 3

    # 4. 读取详情与对比 diff (验证 Decimal/万分位精度与变化方向)
    get_resp = json_client.get(f"/api/v1/twin/scenarios/{scen_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["status"] == "simulated"

    diff_resp = json_client.get(f"/api/v1/twin/scenarios/{scen_id}/diff")
    assert diff_resp.status_code == 200
    diff_data = diff_resp.json()
    # 基线: 20件, 日销1 => 20天; 补货30件 => 50天, stockDaysDelta = 30.0000
    assert diff_data["stockDaysDelta"] == "30.0000"
    assert diff_data["totalStockQtyDelta"] == 30
    # 现金与毛利均以万分位 Money 返回
    assert diff_data["cashDelta"]["currency"] == "CNY"
    assert diff_data["cashDelta"]["amountMinor"] == diff_data["cashDeltaMinor"]
    assert diff_data["grossProfitDelta"]["currency"] == "CNY"
    assert diff_data["grossProfitDelta"]["amountMinor"] == diff_data["grossProfitDeltaMinor"]
    assert diff_data["grossProfitDeltaMinor"] > 0

    # 5. 禁止在推演中执行写账/过账/付款动作 -> 409 SCENARIO_READ_ONLY
    forbidden_actions = (
        "Voucher.create",
        "Voucher.post",
        "AccountingPeriod.close",
        "ExpenseClaim.pay",
        "EmployeeAdvance.pay",
        "EmployeeAdvance.repay",
        "InventoryDoc.post",
        "StockCount.post",
    )
    for idx, act_id in enumerate(forbidden_actions):
        bad_sim = json_client.post(
            f"/api/v1/twin/scenarios/{scen_id}/simulate",
            json={"actions": [{"actionId": act_id, "params": {}}]},
            headers={"Idempotency-Key": f"sim-forbidden-{idx}"},
        )
        assert bad_sim.status_code == 409, f"{act_id} 应返回 409"
        assert bad_sim.json()["code"] == "SCENARIO_READ_ONLY"

    # 6. 校验截至目前(打快照+建推演+模拟+拦截), 全部正式业务表行数与哈希完全不变
    with Session(api_engine) as after_sim_sess:
        after_sim_fp = _formal_tables_fingerprint(after_sim_sess)
        assert after_sim_fp == before_fp

    # 7. 新 Session 读取持久化状态
    with Session(api_engine) as fresh:
        persisted = fresh.get(TwinScenario, UUID(scen_id))
        assert persisted is not None
        assert persisted.status == "simulated"
        assert len(persisted.simulated_actions_json) == 3

    # 8. 归档后禁止 simulate 与 promote (409 SCENARIO_READ_ONLY)
    arch_resp = json_client.post(
        f"/api/v1/twin/scenarios/{scen_id}/archive",
        json={"expectedVersion": 2, "comment": "推演完成归档"},
        headers={"Idempotency-Key": "scen-arch-1"},
    )
    assert arch_resp.status_code == 200
    assert arch_resp.json()["status"] == "archived"

    sim_after_arch = json_client.post(
        f"/api/v1/twin/scenarios/{scen_id}/simulate",
        json={"actions": [{"actionId": "StockCount.create", "params": {"deltaQty": 5}}]},
        headers={"Idempotency-Key": "sim-after-arch"},
    )
    assert sim_after_arch.status_code == 409
    assert sim_after_arch.json()["code"] == "SCENARIO_READ_ONLY"

    promote_after_arch = json_client.post(
        f"/api/v1/twin/scenarios/{scen_id}/promote",
        json={"actionIndexes": [0]},
        headers={"Idempotency-Key": "prom-after-arch"},
    )
    assert promote_after_arch.status_code == 409
    assert promote_after_arch.json()["code"] == "SCENARIO_READ_ONLY"

    # 在途仓禁止参与推演 (422)
    scen2_resp = json_client.post(
        "/api/v1/twin/scenarios",
        json={"name": "在途仓校验"},
        headers={"Idempotency-Key": "scen-transit"},
    )
    assert scen2_resp.status_code == 200
    scen2_id = scen2_resp.json()["id"]
    transit_resp = json_client.post(
        f"/api/v1/twin/scenarios/{scen2_id}/simulate",
        json={
            "actions": [
                {
                    "actionId": "StockCount.create",
                    "params": {"warehouseId": str(TRANSIT_WAREHOUSE_ID), "deltaQty": 1},
                }
            ]
        },
        headers={"Idempotency-Key": "sim-transit"},
    )
    assert transit_resp.status_code == 422


def test_promote_per_action_permission_scope_ai_and_approval_draft_only(
    json_client: TestClient, api_engine: Any
) -> None:
    """校验 promote 对所有有 report:submit 角色开放、逐条重验权限与范围、AI 双轨及只建草稿."""
    with Session(api_engine) as session, session.begin():
        refs = _seed_business_baseline(session)

    # 1. 非主管角色(warehouse_logistics)授予 report:create/read/submit + 仅仓A范围
    purchaser_id = _setup_user(
        api_engine,
        role="warehouse_logistics",
        extra_permissions=(
            "report:read",
            "report:create",
            "report:submit",
            "purchase_order:create",
            "stock_reconciliation:create",
        ),
        warehouse_ids=(refs["wh_a_id"],),
    )
    approver_id = _setup_user(api_engine, role=Role.FINANCE.value)

    admin_id = _setup_user(api_engine, role=Role.ADMIN.value)
    _use_principal(json_client, purchaser_id, roles=frozenset({"warehouse_logistics"}))
    scen_resp = json_client.post(
        "/api/v1/twin/scenarios",
        json={"name": "采购员权限复核推演", "assumptions": {"warehouseId": str(refs["wh_a_id"])}},
        headers={"Idempotency-Key": "pur-scen-1"},
    )
    assert scen_resp.status_code == 200
    scen_id = scen_resp.json()["id"]

    # purchaser 在自己权限内模拟两条动作: 0=PO(wh_a), 1=StockCount(wh_a)
    sim_resp = json_client.post(
        f"/api/v1/twin/scenarios/{scen_id}/simulate",
        json={
            "actions": [
                {
                    "actionId": "PurchaseOrder.create",
                    "params": {
                        "supplierId": str(refs["supplier_id"]),
                        "warehouseId": str(refs["wh_a_id"]),
                        "currency": "CNY",
                        "lines": [
                            {
                                "internalSku": refs["internal_sku"],
                                "qty": 15,
                                "unitPrice": "40.0000",
                            }
                        ],
                    },
                },
                {
                    "actionId": "StockCount.create",
                    "params": {"warehouseId": str(refs["wh_a_id"]), "deltaQty": 2},
                },
            ]
        },
        headers={"Idempotency-Key": "pur-sim-1"},
    )
    assert sim_resp.status_code == 200

    # 越权 1: 有 report:submit 但无 purchase_order:create -> promote 被 404 FORBIDDEN 拒绝
    no_po_user_id = _setup_user(
        api_engine,
        role=Role.OPERATOR.value,
        extra_permissions=("report:submit", "report:read", "report:create"),
    )
    # 赋予 all 数据范围以便能看见场景, 但依然缺 purchase_order:create 权限
    with Session(api_engine) as session, session.begin():
        role_row = session.scalar(select(IamRole).where(IamRole.slug == Role.OPERATOR.value))
        assert role_row is not None
        session.add(
            IamDataScopeRule(
                id=uuid4(),
                name="operator-twin-scenario-all",
                role_id=role_row.id,
                entity="TwinScenario",
                scope_type="all",
                values=[],
                updated_at=datetime.now(UTC),
            )
        )
    _use_principal(json_client, no_po_user_id, roles=frozenset({Role.OPERATOR.value}))
    denied_perm = json_client.post(
        f"/api/v1/twin/scenarios/{scen_id}/promote",
        json={"actionIndexes": [0]},
        headers={"Idempotency-Key": "prom-no-po-perm"},
    )
    assert denied_perm.status_code == 404
    assert denied_perm.json()["code"] == "FORBIDDEN"

    # 越权 2: 仓库范围不足 (仅 wh_b 范围成员尝试 promote 含 wh_a 动作) -> 403 DATA_SCOPE_DENIED
    other_pur_id = _setup_user(
        api_engine,
        role="warehouse_logistics",
        extra_permissions=(
            "report:create",
            "report:submit",
            "report:read",
            "purchase_order:create",
        ),
        warehouse_ids=(refs["wh_b_id"],),
    )
    # 让 admin 建场景并模拟一条 wh_a 动作, 然后让 other_pur_id promote
    _use_principal(json_client, admin_id)
    mix_scen = json_client.post(
        "/api/v1/twin/scenarios",
        json={"name": "跨仓范围校验"},
        headers={"Idempotency-Key": "mix-scen"},
    ).json()
    mix_scen_id = mix_scen["id"]
    json_client.post(
        f"/api/v1/twin/scenarios/{mix_scen_id}/simulate",
        json={
            "actions": [
                {
                    "actionId": "PurchaseOrder.create",
                    "params": {
                        "supplierId": str(refs["supplier_id"]),
                        "warehouseId": str(refs["wh_a_id"]),
                        "currency": "CNY",
                        "qty": 5,
                    },
                }
            ]
        },
        headers={"Idempotency-Key": "mix-sim"},
    )
    # 给 warehouse_logistics 开放 TwinScenario 读范围但保留 PO 仓库限制 -> promote 必拒 403
    with Session(api_engine) as session, session.begin():
        pur_role = session.scalar(select(IamRole).where(IamRole.slug == "warehouse_logistics"))
        assert pur_role is not None
        session.add(
            IamDataScopeRule(
                id=uuid4(),
                name="wh-logistics-twin-scenario-all",
                role_id=pur_role.id,
                entity="TwinScenario",
                scope_type="all",
                values=[],
                updated_at=datetime.now(UTC),
            )
        )
    _use_principal(json_client, other_pur_id, roles=frozenset({"warehouse_logistics"}))
    denied_scope = json_client.post(
        f"/api/v1/twin/scenarios/{mix_scen_id}/promote",
        json={"actionIndexes": [0]},
        headers={"Idempotency-Key": "prom-scope-denied"},
    )
    assert denied_scope.status_code == 403
    assert denied_scope.json()["code"] == "DATA_SCOPE_DENIED"

    # 2. 配置 WorkflowRule 审批规则后, 非主管角色发起 promote -> 进入 pending
    with Session(api_engine) as session, session.begin():
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type="twinscenario",
                version=1,
                steps_json=[{"kind": "specific_user", "userId": str(approver_id)}],
                enabled=True,
                updated_at=datetime.now(UTC),
            )
        )

    _use_principal(json_client, purchaser_id, roles=frozenset({"warehouse_logistics"}))
    pending_resp = json_client.post(
        f"/api/v1/twin/scenarios/{scen_id}/promote",
        json={"actionIndexes": [0, 1], "comment": "转为真实采购与盘点草稿", "expectedVersion": 2},
        headers={"Idempotency-Key": "pur-prom-1"},
    )
    assert pending_resp.status_code == 200
    pending_data = pending_resp.json()
    assert pending_data["state"] == "pending"
    assert pending_data["applied"] is False
    approval_id = pending_data["approvalId"]

    # 审批未通过前: 未生成任何真实草稿
    with Session(api_engine) as fresh:
        assert fresh.scalar(select(func.count()).select_from(PurchaseOrder)) == 0
        assert fresh.scalar(select(func.count()).select_from(StockCount)) == 0
        assert fresh.get(TwinScenario, UUID(scen_id)).status == "simulated"

    # 3. 审批人同意 -> 触发 register_effect 回调, 仅创建草稿, 绝不过账
    _use_principal(json_client, approver_id, roles=frozenset({Role.FINANCE.value}))
    decide_resp = json_client.post(
        f"/api/v1/approvals/{approval_id}/decide",
        json={"decision": "approve", "comment": "同意生成草稿"},
        headers={"Idempotency-Key": "pur-prom-approve"},
    )
    assert decide_resp.status_code == 200
    assert decide_resp.json()["status"] == "approved"

    with Session(api_engine) as fresh:
        scen_after = fresh.get(TwinScenario, UUID(scen_id))
        assert scen_after is not None
        assert scen_after.status == "promoted"
        assert len(scen_after.promoted_refs_json) == 2

        po_rows = list(fresh.scalars(select(PurchaseOrder)))
        sc_rows = list(fresh.scalars(select(StockCount)))
        assert len(po_rows) == 1
        assert po_rows[0].status == "draft"
        assert len(sc_rows) == 1
        assert sc_rows[0].status == "draft"
        # 绝不产生库存流水或过账凭证
        assert fresh.scalar(select(func.count()).select_from(StockMovement)) == 0
        assert fresh.scalar(select(func.count()).select_from(Voucher)) == 0
        assert verify_chain(fresh).ok

    # 4. 审批等待期间权限/范围被收回 -> 审批通过回调必须再次校验并拦截!
    _use_principal(json_client, purchaser_id, roles=frozenset({"warehouse_logistics"}))
    revoke_scen = json_client.post(
        "/api/v1/twin/scenarios",
        json={"name": "审批前收权校验"},
        headers={"Idempotency-Key": "rev-scen"},
    ).json()
    rev_id = revoke_scen["id"]
    json_client.post(
        f"/api/v1/twin/scenarios/{rev_id}/simulate",
        json={
            "actions": [
                {
                    "actionId": "StockCount.create",
                    "params": {"warehouseId": str(refs["wh_a_id"]), "deltaQty": 3},
                }
            ]
        },
        headers={"Idempotency-Key": "rev-sim"},
    )
    rev_prom = json_client.post(
        f"/api/v1/twin/scenarios/{rev_id}/promote",
        json={"actionIndexes": [0]},
        headers={"Idempotency-Key": "rev-prom"},
    ).json()
    rev_app_id = rev_prom["approvalId"]

    # 收回发起人的 stock_reconciliation:create 权限
    with Session(api_engine) as session, session.begin():
        session.add(
            IamPermissionOverride(
                user_id=purchaser_id,
                permission="stock_reconciliation:create",
                effect="deny",
                reason="revoked before approval",
                data_scopes=[],
                created_at=datetime.now(UTC),
            )
        )
    _use_principal(json_client, approver_id, roles=frozenset({Role.FINANCE.value}))
    rev_decide = json_client.post(
        f"/api/v1/approvals/{rev_app_id}/decide",
        json={"decision": "approve", "comment": "尝试审批"},
        headers={"Idempotency-Key": "rev-decide"},
    )
    assert rev_decide.status_code == 404
    assert rev_decide.json()["code"] == "FORBIDDEN"

    with Session(api_engine) as fresh:
        assert fresh.get(Approval, UUID(rev_app_id)).state == "pending"
        assert fresh.get(TwinScenario, UUID(rev_id)).status == "simulated"
        assert fresh.scalar(select(func.count()).select_from(StockCount)) == 1

    # 5. Agent 双轨审批 + 凭证草稿路径 (ReconIssue.draft_voucher -> create_balanced_voucher_draft)
    with Session(api_engine) as session, session.begin():
        wf = session.scalar(
            select(WorkflowRule).where(WorkflowRule.approval_type == "twinscenario")
        )
        assert wf is not None
        wf.enabled = False

    _use_principal(json_client, admin_id, agent=True)
    agent_scen = json_client.post(
        "/api/v1/twin/scenarios",
        json={"name": "AI 推演转草稿"},
        headers={"Idempotency-Key": "agent-scen"},
    ).json()
    agent_scen_id = agent_scen["id"]
    json_client.post(
        f"/api/v1/twin/scenarios/{agent_scen_id}/simulate",
        json={
            "actions": [
                {
                    "actionId": "ReconIssue.draft_voucher",
                    "params": {
                        "storeId": str(refs["store_id"]),
                        "period": "2026-11",
                        "amount": "88.0000",
                    },
                }
            ]
        },
        headers={"Idempotency-Key": "agent-sim"},
    )
    agent_prom = json_client.post(
        f"/api/v1/twin/scenarios/{agent_scen_id}/promote",
        json={"actionIndexes": [0]},
        headers={"Idempotency-Key": "agent-prom"},
    )
    assert agent_prom.status_code == 200
    assert agent_prom.json()["state"] == "awaiting_initiator"
    assert agent_prom.json()["applied"] is False
    agent_app_id = agent_prom.json()["approvalId"]

    # 发起人真人确认后, 才生成 state='draft' 凭证草稿 (docstatus=0, 绝不过账)
    _use_principal(json_client, admin_id, agent=False)
    confirm_resp = json_client.post(
        f"/api/v1/approvals/{agent_app_id}/initiator-confirm",
        json={"confirmed": True},
        headers={"Idempotency-Key": "agent-confirm"},
    )
    assert confirm_resp.status_code == 200
    assert confirm_resp.json()["status"] == "initiator_confirmed"

    with Session(api_engine) as fresh:
        vouchers = list(fresh.scalars(select(Voucher)))
        assert len(vouchers) == 1
        assert vouchers[0].state == "draft"
        assert vouchers[0].docstatus == 0
        assert vouchers[0].total_debit == Decimal("88.0000")
        assert vouchers[0].total_credit == Decimal("88.0000")
        assert fresh.get(TwinScenario, UUID(agent_scen_id)).status == "promoted"

    # 6. Agent 尝试把 critical / L0 动作 promote -> 403 AI_AUTONOMY_CAPPED
    _use_principal(json_client, admin_id, agent=True)
    ai_cap_scen = json_client.post(
        "/api/v1/twin/scenarios",
        json={"name": "AI 风险档拦截"},
        headers={"Idempotency-Key": "ai-cap-scen"},
    ).json()
    ai_cap_id = ai_cap_scen["id"]
    sim_cap = json_client.post(
        f"/api/v1/twin/scenarios/{ai_cap_id}/simulate",
        json={
            "actions": [
                {
                    "actionId": "DemandFactor.approve",
                    "params": {},
                }
            ]
        },
        headers={"Idempotency-Key": "ai-cap-sim"},
    )
    assert sim_cap.status_code == 200
    # DemandFactor.approve 在 catalog 中为 critical / L0
    ai_cap_prom = json_client.post(
        f"/api/v1/twin/scenarios/{ai_cap_id}/promote",
        json={"actionIndexes": [0]},
        headers={"Idempotency-Key": "ai-cap-prom"},
    )
    assert ai_cap_prom.status_code == 403
    assert ai_cap_prom.json()["code"] == "AI_AUTONOMY_CAPPED"
