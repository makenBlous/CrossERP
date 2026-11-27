"""P2-01 仓库盘点 6 个接口全流程验收测试."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.inv_counts import (
    get_inventory_counts,
    get_inventory_counts_by_id,
    patch_inventory_counts_by_id_lines,
    post_inventory_counts,
    post_inventory_counts_by_id_post,
    post_inventory_counts_by_id_submit,
)
from crosserp.core.money import to_amount_minor
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentUndo,
    AuditLog,
    Batch,
    EntityEvent,
    EntityVersion,
    IamDataScopeRule,
    IamPermissionOverride,
    StockBalance,
    StockCount,
    StockCountLine,
    StockMovement,
    UserRole,
    UserWarehouseGrant,
    Voucher,
    Warehouse,
    WorkflowRule,
)
from crosserp.inv.posting import post_stock_movement
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...] = (),
    permissions: tuple[tuple[str, str], ...] = (),
    warehouse_ids: list[UUID] | None = None,
    granter_id: UUID | None = None,
) -> Principal:
    now = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    with Session(engine) as session, session.begin():
        user = create_user(session, username=username, password="Count-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission, effect in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect=effect,
                    reason="inv count api test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        if warehouse_ids is not None:
            for wh_id in warehouse_ids:
                session.add(
                    UserWarehouseGrant(
                        user_id=user.id,
                        warehouse_id=wh_id,
                        granted_by=granter_id or user.id,
                        granted_at=now,
                    )
                )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _login(client: TestClient, username: str, password: str = "Count-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def _seed_warehouses_and_batches(engine: Any) -> dict[str, UUID]:
    now = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    wh_a = Warehouse(
        id=uuid4(),
        name="华南盘点A仓",
        kind="domestic",
        country="CN",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    wh_b = Warehouse(
        id=uuid4(),
        name="美西盘点B仓",
        kind="overseas",
        country="US",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    wh_transit = Warehouse(
        id=uuid4(),
        name="自建在途仓",
        kind="transit",
        country="CN",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    batch_1 = Batch(
        id=uuid4(),
        batch_no="B-CNT-001",
        internal_sku="SKU-CNT-02",
        expires_at=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add_all([wh_a, wh_b, wh_transit, batch_1])
    return {
        "wh_a": wh_a.id,
        "wh_b": wh_b.id,
        "wh_transit": wh_transit.id,
        "batch_1": batch_1.id,
    }


def _balance_snapshot(
    engine: Any, warehouse_id: UUID, internal_sku: str, batch_id: UUID | None
) -> tuple[int, int]:
    batch_key = str(batch_id) if batch_id is not None else ""
    with Session(engine) as session:
        bal = session.scalar(
            select(StockBalance).where(
                StockBalance.warehouse_id == warehouse_id,
                StockBalance.internal_sku == internal_sku,
                StockBalance.batch_key == batch_key,
            )
        )
        if bal is None:
            return 0, 0
        return bal.on_hand, to_amount_minor(bal.balance_amount_minor)


def test_inv_count_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/inventory/counts",
            "get",
            get_inventory_counts,
            "StockCount",
            "StockCount.list",
            "stock_reconciliation:read",
            "none",
            "none",
        ),
        (
            "/api/v1/inventory/counts",
            "post",
            post_inventory_counts,
            "StockCount",
            "StockCount.create",
            "stock_reconciliation:create",
            "medium",
            "dispatcher",
        ),
        (
            "/api/v1/inventory/counts/{id}",
            "get",
            get_inventory_counts_by_id,
            "StockCount",
            "StockCount.get",
            "stock_reconciliation:read",
            "none",
            "none",
        ),
        (
            "/api/v1/inventory/counts/{id}/lines",
            "patch",
            patch_inventory_counts_by_id_lines,
            "StockCount",
            "StockCount.set_lines",
            "stock_reconciliation:create",
            "medium",
            "dispatcher",
        ),
        (
            "/api/v1/inventory/counts/{id}/submit",
            "post",
            post_inventory_counts_by_id_submit,
            "StockCount",
            "StockCount.submit",
            "stock_reconciliation:submit",
            "high",
            "dispatcher",
        ),
        (
            "/api/v1/inventory/counts/{id}/post",
            "post",
            post_inventory_counts_by_id_post,
            "StockCount",
            "StockCount.post",
            "stock_reconciliation:write",
            "critical",
            "dispatcher",
        ),
    ]
    for path, method, endpoint, entity, action, permission, risk_tier, idem in expected:
        actual_x = generated[path][method]["x-crosserp"]
        draft_x = draft_paths[path][method]["x-crosserp"]
        meta = ENDPOINT_METADATA[endpoint]
        assert actual_x["entity"] == entity == draft_x["entity"] == meta.entity
        assert actual_x["action"] == action == draft_x["action"] == meta.action
        assert actual_x["permission"] == permission == draft_x["permission"] == meta.permission
        assert actual_x["riskTier"] == risk_tier == draft_x["riskTier"] == meta.risk_tier
        assert meta.idempotency == idem
    app.state.database_engine.dispose()


def test_inv_count_auth_csrf_permissions_and_scopes(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_warehouses_and_batches(engine)

    admin = _make_user(engine, f"cnt-admin-{uuid4().hex[:8]}", roles=("owner_manager",))
    no_perm_name = f"cnt-noperm-{uuid4().hex[:8]}"
    _make_user(engine, no_perm_name, roles=("customer_service",))

    wh_a_user = _make_user(
        engine,
        f"cnt-wha-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=(
            ("stock_reconciliation:read", "allow"),
            ("stock_reconciliation:create", "allow"),
            ("stock_reconciliation:submit", "allow"),
            ("stock_reconciliation:write", "allow"),
        ),
        warehouse_ids=[seeded["wh_a"]],
        granter_id=admin.user_id,
    )
    empty_user = _make_user(
        engine,
        f"cnt-empty-{uuid4().hex[:8]}",
        roles=("store_operator",),
        permissions=(
            ("stock_reconciliation:read", "allow"),
            ("stock_reconciliation:create", "allow"),
            ("stock_reconciliation:submit", "allow"),
            ("stock_reconciliation:write", "allow"),
        ),
    )
    unimpl_user = _make_user(
        engine,
        f"cnt-unimpl-{uuid4().hex[:8]}",
        roles=("purchaser",),
        permissions=(
            ("stock_reconciliation:read", "allow"),
            ("stock_reconciliation:create", "allow"),
            ("stock_reconciliation:submit", "allow"),
            ("stock_reconciliation:write", "allow"),
        ),
    )

    with TestClient(app) as client:
        missing_id = str(uuid4())
        # 1. 未登录 401
        assert client.get("/api/v1/inventory/counts").status_code == 401
        assert client.get(f"/api/v1/inventory/counts/{missing_id}").status_code == 401
        assert (
            client.post(
                "/api/v1/inventory/counts", json={"warehouseId": str(seeded["wh_a"])}
            ).status_code
            == 401
        )
        assert (
            client.patch(
                f"/api/v1/inventory/counts/{missing_id}/lines",
                json={"expectedVersion": 1, "lines": [{"internalSku": "A", "countQty": 1}]},
            ).status_code
            == 401
        )
        assert client.post(f"/api/v1/inventory/counts/{missing_id}/submit").status_code == 401
        assert client.post(f"/api/v1/inventory/counts/{missing_id}/post").status_code == 401

        # 2. Cookie 登录但无 CSRF 被 _write_guard 拒绝 403 CSRF_INVALID
        csrf_no_perm = _login(client, no_perm_name)
        for method, path, body in (
            ("post", "/api/v1/inventory/counts", {"warehouseId": str(seeded["wh_a"])}),
            (
                "patch",
                f"/api/v1/inventory/counts/{missing_id}/lines",
                {"expectedVersion": 1, "lines": [{"internalSku": "A", "countQty": 1}]},
            ),
            ("post", f"/api/v1/inventory/counts/{missing_id}/submit", {}),
            ("post", f"/api/v1/inventory/counts/{missing_id}/post", {}),
        ):
            r = client.request(method, path, json=body)
            assert r.status_code == 403
            assert r.json()["code"] == "CSRF_INVALID"

        # 3. 带有效 CSRF 但无权返回 404
        assert client.get("/api/v1/inventory/counts").status_code == 404
        assert client.get(f"/api/v1/inventory/counts/{missing_id}").status_code == 404
        for method, path, body in (
            ("post", "/api/v1/inventory/counts", {"warehouseId": str(seeded["wh_a"])}),
            (
                "patch",
                f"/api/v1/inventory/counts/{missing_id}/lines",
                {"expectedVersion": 1, "lines": [{"internalSku": "A", "countQty": 1}]},
            ),
            ("post", f"/api/v1/inventory/counts/{missing_id}/submit", {}),
            ("post", f"/api/v1/inventory/counts/{missing_id}/post", {}),
        ):
            assert (
                client.request(
                    method, path, headers={"X-CSRF-Token": csrf_no_perm}, json=body
                ).status_code
                == 404
            )
        client.cookies.clear()

        # 4. 管理员创建盘点单, 以及校验不存在仓 404 与在途仓 422 KIND_TRANSIT_FORBIDDEN
        app.dependency_overrides[get_principal] = lambda: admin
        assert client.get(f"/api/v1/inventory/counts/{missing_id}").status_code == 404
        assert (
            client.post("/api/v1/inventory/counts", json={"warehouseId": missing_id}).status_code
            == 404
        )
        for transit_id in (TRANSIT_WAREHOUSE_ID, seeded["wh_transit"]):
            tr_resp = client.post("/api/v1/inventory/counts", json={"warehouseId": str(transit_id)})
            assert tr_resp.status_code == 422
            assert tr_resp.json()["details"]["rule"] == "KIND_TRANSIT_FORBIDDEN"

        b_cnt = client.post("/api/v1/inventory/counts", json={"warehouseId": str(seeded["wh_b"])})
        assert b_cnt.status_code == 201, b_cnt.text
        b_cnt_id = b_cnt.json()["id"]

        # 5. 部分仓库范围用户 (仅授权 wh_a)
        app.dependency_overrides[get_principal] = lambda: wh_a_user
        a_cnt = client.post("/api/v1/inventory/counts", json={"warehouseId": str(seeded["wh_a"])})
        assert a_cnt.status_code == 201, a_cnt.text
        a_cnt_id = a_cnt.json()["id"]

        # 越权写 403 DATA_SCOPE_DENIED
        for method, path, body in (
            ("post", "/api/v1/inventory/counts", {"warehouseId": str(seeded["wh_b"])}),
            (
                "patch",
                f"/api/v1/inventory/counts/{b_cnt_id}/lines",
                {"expectedVersion": 1, "lines": [{"internalSku": "A", "countQty": 1}]},
            ),
            ("post", f"/api/v1/inventory/counts/{b_cnt_id}/submit", {}),
            ("post", f"/api/v1/inventory/counts/{b_cnt_id}/post", {}),
        ):
            denied = client.request(method, path, json=body)
            assert denied.status_code == 403
            assert denied.json()["code"] == "DATA_SCOPE_DENIED"

        # 越权单条读 404, 列表过滤只见 wh_a
        assert client.get(f"/api/v1/inventory/counts/{b_cnt_id}").status_code == 404
        listed = client.get("/api/v1/inventory/counts")
        assert listed.status_code == 200
        assert [item["id"] for item in listed.json()["items"]] == [a_cnt_id]

        # 6. 空范围用户: 列表空, 单条 404, 写入 403 DATA_SCOPE_DENIED
        app.dependency_overrides[get_principal] = lambda: empty_user
        empty_list = client.get("/api/v1/inventory/counts")
        assert empty_list.status_code == 200
        assert empty_list.json()["items"] == []
        assert empty_list.json()["total"] == 0
        assert client.get(f"/api/v1/inventory/counts/{a_cnt_id}").status_code == 404
        assert (
            client.post(
                "/api/v1/inventory/counts", json={"warehouseId": str(seeded["wh_a"])}
            ).status_code
            == 403
        )

        # 7. 未实现维度用户 (purchaser 默认 department/self) -> 403 SCOPE_DIMENSION_UNIMPLEMENTED
        app.dependency_overrides[get_principal] = lambda: unimpl_user
        for resp in (
            client.get("/api/v1/inventory/counts"),
            client.get(f"/api/v1/inventory/counts/{a_cnt_id}"),
            client.post("/api/v1/inventory/counts", json={"warehouseId": str(seeded["wh_a"])}),
        ):
            assert resp.status_code == 403
            assert resp.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"
    engine.dispose()


def test_inv_count_state_machine_full_flow_and_errors(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_warehouses_and_batches(engine)
    now = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)

    admin = _make_user(engine, f"cnt-flow-admin-{uuid4().hex[:8]}", roles=("owner_manager",))
    approver = _make_user(
        engine,
        f"cnt-flow-fin-{uuid4().hex[:8]}",
        roles=("finance",),
        permissions=(("approval:approve", "allow"),),
    )
    wh_user = _make_user(
        engine,
        f"cnt-flow-wh-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=(
            ("stock_reconciliation:read", "allow"),
            ("stock_reconciliation:create", "allow"),
            ("stock_reconciliation:submit", "allow"),
            ("stock_reconciliation:write", "allow"),
        ),
        warehouse_ids=[seeded["wh_a"]],
        granter_id=admin.user_id,
    )

    with Session(engine) as session, session.begin():
        # 初始化库存: SKU-CNT-01 (10件), SKU-CNT-02+batch_1 (5件), SKU-CNT-03 先入后出清零
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku="SKU-CNT-01",
            batch_id=None,
            qty_delta=10,
            value_delta_minor=1_000_000,
            source_type="opening",
            source_id=uuid4(),
            posted_at=now,
        )
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku="SKU-CNT-02",
            batch_id=seeded["batch_1"],
            qty_delta=5,
            value_delta_minor=600_000,
            source_type="opening",
            source_id=uuid4(),
            posted_at=now,
        )
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku="SKU-CNT-03",
            batch_id=None,
            qty_delta=3,
            value_delta_minor=300_000,
            source_type="opening",
            source_id=uuid4(),
            posted_at=now,
        )
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku="SKU-CNT-03",
            batch_id=None,
            qty_delta=-3,
            value_delta_minor=None,
            source_type="issue",
            source_id=uuid4(),
            posted_at=now,
        )
        session.add(
            WorkflowRule(
                approval_type="stockcount",
                version=1,
                steps_json=[{"kind": "role", "role": "finance"}],
                enabled=True,
                updated_by=admin.user_id,
                updated_at=now,
            )
        )

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: wh_user

        # 1. 创建盘点单: 快照只含 balanceQty != 0 的 2 行, 状态 draft
        created = client.post("/api/v1/inventory/counts", json={"warehouseId": str(seeded["wh_a"])})
        assert created.status_code == 201, created.text
        body = created.json()
        cnt_id = body["id"]
        assert body["status"] == "draft"
        assert body["version"] == 1
        assert [line["internalSku"] for line in body["lines"]] == ["SKU-CNT-01", "SKU-CNT-02"]
        assert body["lines"][0] == {"internalSku": "SKU-CNT-01", "bookQty": 10}
        assert body["lines"][1] == {
            "internalSku": "SKU-CNT-02",
            "batchId": str(seeded["batch_1"]),
            "bookQty": 5,
        }

        # 2. 空行 -> 422 EMPTY_COUNT; 未知行 -> 422 COUNT_LINE_UNKNOWN; 版本冲突 -> 409
        empty_err = client.patch(
            f"/api/v1/inventory/counts/{cnt_id}/lines",
            json={"expectedVersion": 1, "lines": []},
        )
        assert empty_err.status_code == 422
        assert empty_err.json()["details"]["rule"] == "EMPTY_COUNT"

        unknown_err = client.patch(
            f"/api/v1/inventory/counts/{cnt_id}/lines",
            json={
                "expectedVersion": 1,
                "lines": [{"internalSku": "SKU-UNKNOWN", "countQty": 1}],
            },
        )
        assert unknown_err.status_code == 422
        assert unknown_err.json()["details"]["rule"] == "COUNT_LINE_UNKNOWN"

        unknown_batch_err = client.patch(
            f"/api/v1/inventory/counts/{cnt_id}/lines",
            json={
                "expectedVersion": 1,
                "lines": [{"internalSku": "SKU-CNT-02", "batchId": str(uuid4()), "countQty": 5}],
            },
        )
        assert unknown_batch_err.status_code == 422
        assert unknown_batch_err.json()["details"]["rule"] == "COUNT_LINE_UNKNOWN"

        stale_err = client.patch(
            f"/api/v1/inventory/counts/{cnt_id}/lines",
            json={
                "expectedVersion": 99,
                "lines": [{"internalSku": "SKU-CNT-01", "countQty": 0}],
            },
        )
        assert stale_err.status_code == 409
        assert stale_err.json()["code"] == "CONFLICT_VERSION"

        # 3. 先只录入第 1 行 (countQty == 0 也允许) -> counting, version=2
        partial_set = client.patch(
            f"/api/v1/inventory/counts/{cnt_id}/lines",
            json={
                "expectedVersion": 1,
                "lines": [{"internalSku": "SKU-CNT-01", "countQty": 0}],
            },
        )
        assert partial_set.status_code == 200, partial_set.text
        assert partial_set.json()["status"] == "counting"
        assert partial_set.json()["version"] == 2

        # 4. 漏填行提交 -> 422 COUNT_LINE_INCOMPLETE
        incomplete_submit = client.post(
            f"/api/v1/inventory/counts/{cnt_id}/submit",
            json={"expectedVersion": 2},
        )
        assert incomplete_submit.status_code == 422
        assert incomplete_submit.json()["details"]["rule"] == "COUNT_LINE_INCOMPLETE"

        # 5. 补填第 1 行为 8 (盘亏 2) 与第 2 行为 7 (盘盈 2) -> counting, version=3
        full_set = client.patch(
            f"/api/v1/inventory/counts/{cnt_id}/lines",
            json={
                "expectedVersion": 2,
                "lines": [
                    {"internalSku": "SKU-CNT-01", "countQty": 8},
                    {
                        "internalSku": "SKU-CNT-02",
                        "batchId": str(seeded["batch_1"]),
                        "countQty": 7,
                    },
                ],
            },
        )
        assert full_set.status_code == 200, full_set.text
        assert full_set.json()["version"] == 3

        # 6. 提交审批 -> pending, 底层保持 counting, 对外返回 submitted 且锁定 lines/submit/post
        sub1 = client.post(
            f"/api/v1/inventory/counts/{cnt_id}/submit",
            json={"expectedVersion": 3, "comment": "首次提交盘点"},
        )
        assert sub1.status_code == 200, sub1.text
        assert sub1.json()["applied"] is False
        assert sub1.json()["status"] == "pending"
        ap1_id = sub1.json()["approvalId"]

        detail_sub = client.get(f"/api/v1/inventory/counts/{cnt_id}")
        assert detail_sub.status_code == 200
        assert detail_sub.json()["status"] == "submitted"
        assert detail_sub.json()["version"] == 3

        list_sub = client.get("/api/v1/inventory/counts", params={"q": "submitted"})
        assert list_sub.status_code == 200
        assert [item["id"] for item in list_sub.json()["items"]] == [cnt_id]

        with Session(engine) as fresh:
            db_row = fresh.get(StockCount, UUID(cnt_id))
            assert db_row is not None and db_row.status == "counting" and db_row.version == 3

        assert (
            client.patch(
                f"/api/v1/inventory/counts/{cnt_id}/lines",
                json={
                    "expectedVersion": 3,
                    "lines": [{"internalSku": "SKU-CNT-01", "countQty": 9}],
                },
            ).status_code
            == 409
        )
        assert (
            client.post(
                f"/api/v1/inventory/counts/{cnt_id}/submit", json={"expectedVersion": 3}
            ).status_code
            == 409
        )
        assert (
            client.post(
                f"/api/v1/inventory/counts/{cnt_id}/post", json={"expectedVersion": 3}
            ).status_code
            == 409
        )

        # 7. 审批驳回 -> 自动退回 counting, 允许继续修改并重提
        app.dependency_overrides[get_principal] = lambda: approver
        rej = client.post(
            f"/api/v1/approvals/{ap1_id}/decide",
            json={"decision": "reject", "comment": "请复盘第一行"},
        )
        assert rej.status_code == 200, rej.text
        assert rej.json()["status"] == "rejected"

        app.dependency_overrides[get_principal] = lambda: wh_user
        detail_rej = client.get(f"/api/v1/inventory/counts/{cnt_id}")
        assert detail_rej.status_code == 200
        assert detail_rej.json()["status"] == "counting"
        assert detail_rej.json()["version"] == 3

        re_set = client.patch(
            f"/api/v1/inventory/counts/{cnt_id}/lines",
            json={
                "expectedVersion": 3,
                "lines": [{"internalSku": "SKU-CNT-01", "countQty": 8}],
            },
        )
        assert re_set.status_code == 200
        assert re_set.json()["version"] == 4

        sub2 = client.post(
            f"/api/v1/inventory/counts/{cnt_id}/submit",
            json={"expectedVersion": 4, "comment": "复盘重提"},
        )
        assert sub2.status_code == 200
        ap2_id = sub2.json()["approvalId"]

        # 8. 审批通过 -> approved, version=5
        app.dependency_overrides[get_principal] = lambda: approver
        ok = client.post(
            f"/api/v1/approvals/{ap2_id}/decide",
            json={"decision": "approve", "comment": "准予盘点生效"},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["status"] == "approved"

        app.dependency_overrides[get_principal] = lambda: wh_user
        detail_ap = client.get(f"/api/v1/inventory/counts/{cnt_id}")
        assert detail_ap.status_code == 200
        assert detail_ap.json()["status"] == "approved"
        assert detail_ap.json()["version"] == 5

        # 9. 真人过账 -> posted, version=6, 按 A-5.1/移动加权记账, 发 inventory.valuation.posted
        posted = client.post(
            f"/api/v1/inventory/counts/{cnt_id}/post",
            json={"expectedVersion": 5, "comment": "盘点过账"},
        )
        assert posted.status_code == 200, posted.text
        assert posted.json()["status"] == "posted"
        assert posted.json()["version"] == 6

        assert _balance_snapshot(engine, seeded["wh_a"], "SKU-CNT-01", None) == (8, 800_000)
        assert _balance_snapshot(engine, seeded["wh_a"], "SKU-CNT-02", seeded["batch_1"]) == (
            7,
            840_000,
        )

        # posted 后不可再改行/提交/过账
        assert (
            client.patch(
                f"/api/v1/inventory/counts/{cnt_id}/lines",
                json={
                    "expectedVersion": 6,
                    "lines": [{"internalSku": "SKU-CNT-01", "countQty": 8}],
                },
            ).status_code
            == 409
        )
        assert (
            client.post(
                f"/api/v1/inventory/counts/{cnt_id}/submit", json={"expectedVersion": 6}
            ).status_code
            == 409
        )
        assert (
            client.post(
                f"/api/v1/inventory/counts/{cnt_id}/post", json={"expectedVersion": 6}
            ).status_code
            == 409
        )

    with Session(engine) as fresh:
        db_cnt = fresh.get(StockCount, UUID(cnt_id))
        assert db_cnt is not None and db_cnt.posted_at is not None
        assert db_cnt.posted_at.tzinfo is not None
        mvs = list(
            fresh.scalars(
                select(StockMovement)
                .where(
                    StockMovement.source_type == "stock_count",
                    StockMovement.source_id == UUID(cnt_id),
                )
                .order_by(StockMovement.internal_sku.asc())
            )
        )
        assert len(mvs) == 2
        assert mvs[0].qty_delta == -2 and to_amount_minor(mvs[0].value_delta_minor) == -200_000
        assert mvs[1].qty_delta == 2 and to_amount_minor(mvs[1].value_delta_minor) == 240_000

        val_event = fresh.scalar(
            select(EntityEvent).where(
                EntityEvent.entity_type == "StockCount",
                EntityEvent.entity_id == cnt_id,
                EntityEvent.event_type == "inventory.valuation.posted",
            )
        )
        assert val_event is not None
        assert fresh.scalar(select(func.count()).select_from(Voucher)) == 0
    engine.dispose()


def test_inv_count_surplus_without_positive_balance_and_negative_stock_rollback(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_warehouses_and_batches(engine)
    now = datetime(2026, 11, 20, 11, 0, tzinfo=UTC)
    admin = _make_user(engine, f"cnt-rb-admin-{uuid4().hex[:8]}", roles=("owner_manager",))

    with Session(engine) as session, session.begin():
        # SKU-OK (5件 500_000) 与 SKU-ZERO (2件 200_000)
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku="SKU-OK",
            batch_id=None,
            qty_delta=5,
            value_delta_minor=500_000,
            source_type="opening",
            source_id=uuid4(),
            posted_at=now,
        )
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku="SKU-ZERO",
            batch_id=None,
            qty_delta=2,
            value_delta_minor=200_000,
            source_type="opening",
            source_id=uuid4(),
            posted_at=now,
        )

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: admin

        # 1. 创建盘点单并录行: SKU-OK 5->6 (盈1), SKU-ZERO 2->4 (盈2)
        c1 = client.post(
            "/api/v1/inventory/counts", json={"warehouseId": str(seeded["wh_a"])}
        ).json()
        c1_id = c1["id"]
        assert (
            client.patch(
                f"/api/v1/inventory/counts/{c1_id}/lines",
                json={
                    "expectedVersion": 1,
                    "lines": [
                        {"internalSku": "SKU-OK", "countQty": 6},
                        {"internalSku": "SKU-ZERO", "countQty": 4},
                    ],
                },
            ).status_code
            == 200
        )
        # 无审批规则时 admin 提交直接批准 (auto_effective -> approved)
        sub1 = client.post(f"/api/v1/inventory/counts/{c1_id}/submit", json={"expectedVersion": 2})
        assert sub1.status_code == 200
        assert sub1.json()["status"] == "approved"

        # 过账前把 SKU-ZERO 结存出库清零
        with Session(engine) as session, session.begin():
            post_stock_movement(
                session,
                warehouse_id=seeded["wh_a"],
                internal_sku="SKU-ZERO",
                batch_id=None,
                qty_delta=-2,
                value_delta_minor=None,
                source_type="issue",
                source_id=uuid4(),
                posted_at=now,
            )

        # 过账 -> 422 COUNT_COST_UNAVAILABLE, 且整单回滚 (SKU-OK 仍为 5 件, c1 仍为 approved)
        fail_surplus = client.post(
            f"/api/v1/inventory/counts/{c1_id}/post", json={"expectedVersion": 3}
        )
        assert fail_surplus.status_code == 422
        assert fail_surplus.json()["details"]["rule"] == "COUNT_COST_UNAVAILABLE"
        assert _balance_snapshot(engine, seeded["wh_a"], "SKU-OK", None) == (5, 500_000)
        assert _balance_snapshot(engine, seeded["wh_a"], "SKU-ZERO", None) == (0, 0)

        with Session(engine) as fresh:
            row1 = fresh.get(StockCount, UUID(c1_id))
            assert row1 is not None and row1.status == "approved" and row1.version == 3
            assert (
                fresh.scalar(
                    select(func.count())
                    .select_from(StockMovement)
                    .where(StockMovement.source_id == UUID(c1_id))
                )
                == 0
            )

        # 2. 盘亏触发负库存整单回滚: wh_b 快照 SKU-NEG=5, 出库4剩1, 实盘=2 (diff=-3)
        with Session(engine) as session, session.begin():
            post_stock_movement(
                session,
                warehouse_id=seeded["wh_b"],
                internal_sku="SKU-NEG",
                batch_id=None,
                qty_delta=5,
                value_delta_minor=500_000,
                source_type="opening",
                source_id=uuid4(),
                posted_at=now,
            )
            post_stock_movement(
                session,
                warehouse_id=seeded["wh_b"],
                internal_sku="SKU-NEG-OK",
                batch_id=None,
                qty_delta=4,
                value_delta_minor=400_000,
                source_type="opening",
                source_id=uuid4(),
                posted_at=now,
            )
        c2 = client.post(
            "/api/v1/inventory/counts", json={"warehouseId": str(seeded["wh_b"])}
        ).json()
        c2_id = c2["id"]
        assert (
            client.patch(
                f"/api/v1/inventory/counts/{c2_id}/lines",
                json={
                    "expectedVersion": 1,
                    "lines": [
                        {"internalSku": "SKU-NEG", "countQty": 2},
                        {"internalSku": "SKU-NEG-OK", "countQty": 5},
                    ],
                },
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/api/v1/inventory/counts/{c2_id}/submit", json={"expectedVersion": 2}
            ).status_code
            == 200
        )
        with Session(engine) as session, session.begin():
            post_stock_movement(
                session,
                warehouse_id=seeded["wh_b"],
                internal_sku="SKU-NEG",
                batch_id=None,
                qty_delta=-4,
                value_delta_minor=None,
                source_type="issue",
                source_id=uuid4(),
                posted_at=now,
            )
        fail_neg = client.post(
            f"/api/v1/inventory/counts/{c2_id}/post", json={"expectedVersion": 3}
        )
        assert fail_neg.status_code == 422
        assert fail_neg.json()["details"]["rule"] == "NEGATIVE_STOCK_DENIED"
        assert _balance_snapshot(engine, seeded["wh_b"], "SKU-NEG", None) == (1, 100_000)
        assert _balance_snapshot(engine, seeded["wh_b"], "SKU-NEG-OK", None) == (4, 400_000)
    engine.dispose()


def test_inv_count_ai_risk_tiers_undo_and_audit(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_warehouses_and_batches(engine)
    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)

    admin = _make_user(engine, f"cnt-ai-admin-{uuid4().hex[:8]}", roles=("owner_manager",))
    approver = _make_user(
        engine,
        f"cnt-ai-fin-{uuid4().hex[:8]}",
        roles=("finance",),
        permissions=(("approval:approve", "allow"),),
    )
    human_wh = _make_user(
        engine,
        f"cnt-ai-wh-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=(
            ("stock_reconciliation:read", "allow"),
            ("stock_reconciliation:create", "allow"),
            ("stock_reconciliation:submit", "allow"),
            ("stock_reconciliation:write", "allow"),
            ("agent_suggestion:create", "allow"),
            ("agent_suggestion:read", "allow"),
        ),
        warehouse_ids=[seeded["wh_a"]],
        granter_id=admin.user_id,
    )
    agent = Principal(
        user_id=human_wh.user_id,
        roles=human_wh.roles,
        actor_type=ActorType.AGENT,
        agent_id="invcount-agent",
        on_behalf_of=human_wh.user_id,
        delegation_id="dlg-cnt-1",
        channel="mcp",
    )

    with Session(engine) as session, session.begin():
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku="SKU-AI-CNT",
            batch_id=None,
            qty_delta=10,
            value_delta_minor=1_000_000,
            source_type="opening",
            source_id=uuid4(),
            posted_at=now,
        )
        session.add(
            WorkflowRule(
                approval_type="stockcount",
                version=1,
                steps_json=[{"kind": "role", "role": "finance"}],
                enabled=True,
                updated_by=admin.user_id,
                updated_at=now,
            )
        )

    with TestClient(app) as client:
        # 1. StockCount.create (medium): AI 自动执行并撤销草稿
        app.dependency_overrides[get_principal] = lambda: agent
        c_undo_resp = client.post(
            "/api/v1/inventory/counts",
            headers={"Idempotency-Key": "ag-cnt-c-undo", "X-Request-ID": "req-cnt-c-undo"},
            json={"warehouseId": str(seeded["wh_a"])},
        )
        assert c_undo_resp.status_code == 201, c_undo_resp.text
        c_undo_id = UUID(c_undo_resp.json()["id"])
        create_undo_id = c_undo_resp.json()["undoId"]

        app.dependency_overrides[get_principal] = lambda: human_wh
        undone_create = client.post(f"/api/v1/agent/suggestions/{create_undo_id}/undo")
        assert undone_create.status_code == 200, undone_create.text
        assert undone_create.json()["undone"] is True
        with Session(engine) as fresh:
            r_c = fresh.get(StockCount, c_undo_id)
            assert r_c is not None and r_c.status == "cancelled" and r_c.version == 2

        # 2. StockCount.set_lines (medium): AI 自动执行并可撤销恢复 count_qty 与 draft 状态
        app.dependency_overrides[get_principal] = lambda: agent
        c_main = client.post(
            "/api/v1/inventory/counts",
            headers={"Idempotency-Key": "ag-cnt-c-main", "X-Request-ID": "req-cnt-c-main"},
            json={"warehouseId": str(seeded["wh_a"])},
        )
        assert c_main.status_code == 201
        cnt_id = c_main.json()["id"]

        set1 = client.patch(
            f"/api/v1/inventory/counts/{cnt_id}/lines",
            headers={"Idempotency-Key": "ag-cnt-set-1", "X-Request-ID": "req-cnt-set-1"},
            json={
                "expectedVersion": 1,
                "lines": [{"internalSku": "SKU-AI-CNT", "countQty": 12}],
            },
        )
        assert set1.status_code == 200, set1.text
        set_undo_id = set1.json()["undoId"]

        app.dependency_overrides[get_principal] = lambda: human_wh
        undone_set = client.post(f"/api/v1/agent/suggestions/{set_undo_id}/undo")
        assert undone_set.status_code == 200, undone_set.text
        with Session(engine) as fresh:
            r_m = fresh.get(StockCount, UUID(cnt_id))
            assert r_m is not None and r_m.status == "draft" and r_m.version == 3
            l_m = fresh.scalar(
                select(StockCountLine).where(StockCountLine.count_id == UUID(cnt_id))
            )
            assert l_m is not None and l_m.count_qty is None

        # 3. AI 重新录行后提交 (high): 审批前不变, 审批通过后生效
        app.dependency_overrides[get_principal] = lambda: agent
        assert (
            client.patch(
                f"/api/v1/inventory/counts/{cnt_id}/lines",
                json={
                    "expectedVersion": 3,
                    "lines": [{"internalSku": "SKU-AI-CNT", "countQty": 8}],
                },
            ).status_code
            == 200
        )
        sub_ai = client.post(
            f"/api/v1/inventory/counts/{cnt_id}/submit",
            headers={"Idempotency-Key": "ag-cnt-sub-1", "X-Request-ID": "req-cnt-sub-1"},
            json={"expectedVersion": 4, "comment": "AI 提交盘点"},
        )
        assert sub_ai.status_code == 200, sub_ai.text
        assert sub_ai.json()["applied"] is False
        assert sub_ai.json()["status"] == "pending"
        approval_id = sub_ai.json()["approvalId"]

        with Session(engine) as fresh:
            r_before = fresh.get(StockCount, UUID(cnt_id))
            assert r_before is not None and r_before.status == "counting" and r_before.version == 4
            assert _balance_snapshot(engine, seeded["wh_a"], "SKU-AI-CNT", None) == (10, 1_000_000)

        app.dependency_overrides[get_principal] = lambda: approver
        dec = client.post(
            f"/api/v1/approvals/{approval_id}/decide",
            json={"decision": "approve", "comment": "同意盘点"},
        )
        assert dec.status_code == 200, dec.text
        assert dec.json()["status"] == "approved"

        # 4. StockCount.post (critical): AI 调用拒绝 403 AI_AUTONOMY_CAPPED; 只有真人可过账
        app.dependency_overrides[get_principal] = lambda: agent
        ai_post = client.post(
            f"/api/v1/inventory/counts/{cnt_id}/post",
            json={"expectedVersion": 5},
        )
        assert ai_post.status_code == 403
        assert ai_post.json()["code"] == "AI_AUTONOMY_CAPPED"
        assert _balance_snapshot(engine, seeded["wh_a"], "SKU-AI-CNT", None) == (10, 1_000_000)

        app.dependency_overrides[get_principal] = lambda: human_wh
        human_post = client.post(
            f"/api/v1/inventory/counts/{cnt_id}/post",
            headers={"Idempotency-Key": "hm-cnt-post-1", "X-Request-ID": "req-cnt-post-1"},
            json={"expectedVersion": 5},
        )
        assert human_post.status_code == 200, human_post.text
        assert human_post.json()["status"] == "posted"
        assert human_post.json()["version"] == 6
        assert _balance_snapshot(engine, seeded["wh_a"], "SKU-AI-CNT", None) == (8, 800_000)

    # 5. 全新 Session 校验审计、版本与事件
    with Session(engine) as fresh:
        create_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.action == "StockCount.create",
                AuditLog.request_id == "req-cnt-c-main",
            )
        )
        assert create_audit is not None
        assert create_audit.actor_type == "agent"
        assert create_audit.on_behalf_of == str(human_wh.user_id)

        post_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.action == "StockCount.post",
                AuditLog.request_id == "req-cnt-post-1",
            )
        )
        assert post_audit is not None
        assert post_audit.actor_type == "human"
        assert post_audit.request_id == "req-cnt-post-1"

        assert (
            fresh.scalar(
                select(func.count())
                .select_from(EntityVersion)
                .where(
                    EntityVersion.entity_type == "StockCount",
                    EntityVersion.entity_id == cnt_id,
                )
            )
            == 6
        )
        assert (
            fresh.scalar(
                select(func.count())
                .select_from(EntityEvent)
                .where(
                    EntityEvent.entity_type == "StockCount",
                    EntityEvent.entity_id == cnt_id,
                    EntityEvent.event_type == "inventory.valuation.posted",
                )
            )
            == 1
        )
        assert (
            fresh.scalar(
                select(func.count())
                .select_from(AgentUndo)
                .where(AgentUndo.entity_type == "StockCount")
            )
            == 4
        )
    engine.dispose()


def test_inv_count_idempotency_isolation_conflict_and_permission_revoke(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_warehouses_and_batches(engine)
    now = datetime(2026, 11, 20, 13, 0, tzinfo=UTC)

    user_a = _make_user(
        engine,
        f"cnt-idem-a-{uuid4().hex[:8]}",
        permissions=(
            ("stock_reconciliation:read", "allow"),
            ("stock_reconciliation:create", "allow"),
            ("stock_reconciliation:submit", "allow"),
            ("stock_reconciliation:write", "allow"),
        ),
    )
    user_b = _make_user(
        engine,
        f"cnt-idem-b-{uuid4().hex[:8]}",
        permissions=(
            ("stock_reconciliation:read", "allow"),
            ("stock_reconciliation:create", "allow"),
            ("stock_reconciliation:submit", "allow"),
            ("stock_reconciliation:write", "allow"),
        ),
    )
    with Session(engine) as session, session.begin():
        session.add(
            IamDataScopeRule(
                name="cnt-idem-all-wh",
                entity="*",
                scope_type="all",
                values=[],
                updated_at=now,
            )
        )
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku="SKU-IDEM-CNT",
            batch_id=None,
            qty_delta=5,
            value_delta_minor=500_000,
            source_type="opening",
            source_id=uuid4(),
            posted_at=now,
        )

    create_body = {"warehouseId": str(seeded["wh_a"])}
    with TestClient(app) as client:
        # 1. A 创建盘点单 & 同键同体回放
        app.dependency_overrides[get_principal] = lambda: user_a
        c1 = client.post(
            "/api/v1/inventory/counts",
            headers={"Idempotency-Key": "cnt-create-k1"},
            json=create_body,
        )
        assert c1.status_code == 201, c1.text
        c_replay = client.post(
            "/api/v1/inventory/counts",
            headers={"Idempotency-Key": "cnt-create-k1"},
            json=create_body,
        )
        assert c_replay.status_code == 201
        assert c_replay.json() == c1.json()

        # 2. A 同键不同体 -> 409
        c_mismatch = client.post(
            "/api/v1/inventory/counts",
            headers={"Idempotency-Key": "cnt-create-k1"},
            json={"warehouseId": str(seeded["wh_b"])},
        )
        assert c_mismatch.status_code == 409
        assert c_mismatch.json()["code"] in {"IDEMPOTENCY_CONFLICT", "IDEMPOTENCY_REPLAY_MISMATCH"}

        # 3. B 使用相同键独立执行, 不回放 A 的 id
        app.dependency_overrides[get_principal] = lambda: user_b
        c_other = client.post(
            "/api/v1/inventory/counts",
            headers={"Idempotency-Key": "cnt-create-k1"},
            json=create_body,
        )
        assert c_other.status_code == 201
        assert c_other.json()["id"] != c1.json()["id"]

        # 4. A 录行、提交、过账幂等回放
        app.dependency_overrides[get_principal] = lambda: user_a
        cnt_a_id = c1.json()["id"]
        assert (
            client.patch(
                f"/api/v1/inventory/counts/{cnt_a_id}/lines",
                json={
                    "expectedVersion": 1,
                    "lines": [{"internalSku": "SKU-IDEM-CNT", "countQty": 3}],
                },
            ).status_code
            == 200
        )
        sub1 = client.post(
            f"/api/v1/inventory/counts/{cnt_a_id}/submit",
            headers={"Idempotency-Key": "cnt-sub-k1"},
            json={"expectedVersion": 2},
        )
        assert sub1.status_code == 200
        sub_replay = client.post(
            f"/api/v1/inventory/counts/{cnt_a_id}/submit",
            headers={"Idempotency-Key": "cnt-sub-k1"},
            json={"expectedVersion": 2},
        )
        assert sub_replay.status_code == 200
        assert sub_replay.json() == sub1.json()

        p1 = client.post(
            f"/api/v1/inventory/counts/{cnt_a_id}/post",
            headers={"Idempotency-Key": "cnt-post-k1"},
            json={"expectedVersion": 3},
        )
        assert p1.status_code == 200
        p_replay = client.post(
            f"/api/v1/inventory/counts/{cnt_a_id}/post",
            headers={"Idempotency-Key": "cnt-post-k1"},
            json={"expectedVersion": 3},
        )
        assert p_replay.status_code == 200
        assert p_replay.json() == p1.json()
        assert _balance_snapshot(engine, seeded["wh_a"], "SKU-IDEM-CNT", None) == (3, 300_000)

        # 5. 收回 A 权限后回放 -> 404
        with Session(engine) as session, session.begin():
            overrides = list(
                session.scalars(
                    select(IamPermissionOverride).where(
                        IamPermissionOverride.user_id == user_a.user_id
                    )
                )
            )
            for ov in overrides:
                session.delete(ov)

        assert (
            client.post(
                "/api/v1/inventory/counts",
                headers={"Idempotency-Key": "cnt-create-k1"},
                json=create_body,
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/inventory/counts/{cnt_a_id}/submit",
                headers={"Idempotency-Key": "cnt-sub-k1"},
                json={"expectedVersion": 2},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/inventory/counts/{cnt_a_id}/post",
                headers={"Idempotency-Key": "cnt-post-k1"},
                json={"expectedVersion": 3},
            ).status_code
            == 404
        )
    engine.dispose()
