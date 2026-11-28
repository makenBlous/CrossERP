"""P2-02-supplier 供应商与采购下拉数据 JSON API、权限范围、脱敏、高风险审批与撤销测试。"""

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
from crosserp.api.routers.proc_suppliers import (
    get_procurement_lookups,
    get_procurement_suppliers,
    get_procurement_suppliers_by_id,
    patch_procurement_suppliers_by_id,
    post_procurement_suppliers,
    post_procurement_suppliers_status,
)
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    Approval,
    AuditLog,
    EntityVersion,
    IamFieldPolicy,
    IamPermissionOverride,
    Sku,
    Store,
    Supplier,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    Warehouse,
    WorkflowRule,
)
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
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
    with Session(engine) as session, session.begin():
        user = create_user(session, username=username, password="Supplier-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="supplier api test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _login(client: TestClient, username: str, password: str = "Supplier-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def test_supplier_and_lookup_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/procurement/lookups",
            "get",
            get_procurement_lookups,
            "ProcurementLookup",
            "ProcurementLookup.list",
            "purchase_order:read",
            "none",
            "none",
        ),
        (
            "/api/v1/procurement/suppliers",
            "get",
            get_procurement_suppliers,
            "Supplier",
            "Supplier.list",
            "supplier:read",
            "none",
            "none",
        ),
        (
            "/api/v1/procurement/suppliers",
            "post",
            post_procurement_suppliers,
            "Supplier",
            "Supplier.create",
            "supplier:create",
            "high",
            "dispatcher",
        ),
        (
            "/api/v1/procurement/suppliers/{id}",
            "get",
            get_procurement_suppliers_by_id,
            "Supplier",
            "Supplier.get",
            "supplier:read",
            "none",
            "none",
        ),
        (
            "/api/v1/procurement/suppliers/{id}",
            "patch",
            patch_procurement_suppliers_by_id,
            "Supplier",
            "Supplier.update",
            "supplier:write",
            "high",
            "dispatcher",
        ),
        (
            "/api/v1/procurement/suppliers/status",
            "post",
            post_procurement_suppliers_status,
            "Supplier",
            "Supplier.status",
            "supplier:write",
            "medium",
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


def test_supplier_auth_csrf_permissions_validation_and_not_found(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    admin_name = f"sup-admin-{uuid4().hex[:8]}"
    viewer_name = f"sup-view-{uuid4().hex[:8]}"
    admin = _make_user(engine, admin_name, roles=("owner_manager",))
    _make_user(engine, viewer_name, roles=("external_viewer",))

    with TestClient(app) as client:
        # 1. 未登录 401
        missing_id = str(uuid4())
        assert client.get("/api/v1/procurement/lookups").status_code == 401
        assert client.get("/api/v1/procurement/suppliers").status_code == 401
        assert client.get(f"/api/v1/procurement/suppliers/{missing_id}").status_code == 401
        assert (
            client.post(
                "/api/v1/procurement/suppliers",
                json={"name": "未登录", "currency": "CNY"},
            ).status_code
            == 401
        )
        assert (
            client.patch(
                f"/api/v1/procurement/suppliers/{missing_id}",
                json={"expectedVersion": 1, "name": "x"},
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/v1/procurement/suppliers/status",
                json={
                    "ids": [missing_id],
                    "status": "blocked",
                    "versions": [{"id": missing_id, "expectedVersion": 1}],
                },
            ).status_code
            == 401
        )

        # 2. CSRF 校验
        csrf = _login(client, admin_name)
        assert (
            client.post(
                "/api/v1/procurement/suppliers",
                json={"name": "无CSRF", "currency": "CNY"},
            ).status_code
            == 403
        )

        # 3. 合法创建 (无审批人 -> 直接生效) 与基本参数校验
        created = client.post(
            "/api/v1/procurement/suppliers",
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": "sup-basic-c1"},
            json={
                "name": "华南优质工厂",
                "currency": "CNY",
                "taxId": "91440300MA5D12345X",
                "bankAccount": "6222021001123456789",
                "aliases": ["华南厂", "HN-01"],
            },
        )
        assert created.status_code == 201, created.text
        sup_id = created.json()["id"]
        assert created.json()["status"] == "active"
        assert created.json()["version"] == 1

        # extra="forbid" / 无效货币 / 空名 -> 422
        assert (
            client.post(
                "/api/v1/procurement/suppliers",
                headers={"X-CSRF-Token": csrf},
                json={"name": "多余字段", "currency": "CNY", "unknown": 1},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/v1/procurement/suppliers",
                headers={"X-CSRF-Token": csrf},
                json={"name": "   ", "currency": "CNY"},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/v1/procurement/suppliers",
                headers={"X-CSRF-Token": csrf},
                json={"name": "错误币种", "currency": "cny"},
            ).status_code
            == 422
        )

        # 不存在 UUID 与非法 UUID -> 404
        assert client.get(f"/api/v1/procurement/suppliers/{missing_id}").status_code == 404
        assert client.get("/api/v1/procurement/suppliers/not-a-uuid").status_code == 404
        assert (
            client.patch(
                f"/api/v1/procurement/suppliers/{missing_id}",
                headers={"X-CSRF-Token": csrf},
                json={"expectedVersion": 1, "name": "x"},
            ).status_code
            == 404
        )

        # 空更新 EMPTY_UPDATE 与显式 null -> 422
        empty_patch = client.patch(
            f"/api/v1/procurement/suppliers/{sup_id}",
            headers={"X-CSRF-Token": csrf},
            json={"expectedVersion": 1},
        )
        assert empty_patch.status_code == 422
        assert empty_patch.json()["details"]["rule"] == "EMPTY_UPDATE"

        null_name = client.patch(
            f"/api/v1/procurement/suppliers/{sup_id}",
            headers={"X-CSRF-Token": csrf},
            json={"expectedVersion": 1, "name": None},
        )
        assert null_name.status_code == 422

        null_ccy = client.patch(
            f"/api/v1/procurement/suppliers/{sup_id}",
            headers={"X-CSRF-Token": csrf},
            json={"expectedVersion": 1, "currency": None},
        )
        assert null_ccy.status_code == 422

        # 4. 批量状态校验与整批原子回滚
        second = client.post(
            "/api/v1/procurement/suppliers",
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": "sup-basic-c2"},
            json={"name": "华东包装厂", "currency": "USD"},
        )
        assert second.status_code == 201
        sup2_id = second.json()["id"]

        # ids 与 versions 不匹配 / 重复 -> 422
        assert (
            client.post(
                "/api/v1/procurement/suppliers/status",
                headers={"X-CSRF-Token": csrf},
                json={
                    "ids": [sup_id, sup2_id],
                    "status": "blocked",
                    "versions": [{"id": sup_id, "expectedVersion": 1}],
                },
            ).status_code
            == 422
        )

        # 第二条版本号错误 -> 整批 409 回滚, 第一条状态与版本保持不变
        conflict_batch = client.post(
            "/api/v1/procurement/suppliers/status",
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": "sup-batch-conflict"},
            json={
                "ids": [sup_id, sup2_id],
                "status": "blocked",
                "versions": [
                    {"id": sup_id, "expectedVersion": 1},
                    {"id": sup2_id, "expectedVersion": 99},
                ],
            },
        )
        assert conflict_batch.status_code == 409
        with Session(engine) as fresh:
            r1 = fresh.get(Supplier, UUID(sup_id))
            r2 = fresh.get(Supplier, UUID(sup2_id))
            assert r1 is not None and r1.status == "active" and r1.version == 1
            assert r2 is not None and r2.status == "active" and r2.version == 1

        # 5. 无权用户全部 404
        viewer_csrf = _login(client, viewer_name)
        assert client.get("/api/v1/procurement/lookups").status_code == 404
        assert client.get("/api/v1/procurement/suppliers").status_code == 404
        assert client.get(f"/api/v1/procurement/suppliers/{sup_id}").status_code == 404
        assert (
            client.post(
                "/api/v1/procurement/suppliers",
                headers={"X-CSRF-Token": viewer_csrf},
                json={"name": "越权", "currency": "CNY"},
            ).status_code
            == 404
        )
        assert (
            client.patch(
                f"/api/v1/procurement/suppliers/{sup_id}",
                headers={"X-CSRF-Token": viewer_csrf},
                json={"expectedVersion": 1, "name": "越权改"},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/procurement/suppliers/status",
                headers={"X-CSRF-Token": viewer_csrf},
                json={
                    "ids": [sup_id],
                    "status": "blocked",
                    "versions": [{"id": sup_id, "expectedVersion": 1}],
                },
            ).status_code
            == 404
        )

        # 数据库存在 draft 记录时, 批量改状态拒绝 409
        client.cookies.clear()
        app.dependency_overrides[get_principal] = lambda: admin
        draft_row_id = uuid4()
        now = datetime.now(UTC)
        with Session(engine) as session, session.begin():
            session.add(
                Supplier(
                    id=draft_row_id,
                    name="库内草稿",
                    currency="CNY",
                    status="draft",
                    tax_id=None,
                    bank_account=None,
                    aliases_json=[],
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
        draft_status = client.post(
            "/api/v1/procurement/suppliers/status",
            json={
                "ids": [str(draft_row_id)],
                "status": "active",
                "versions": [{"id": str(draft_row_id), "expectedVersion": 1}],
            },
        )
        assert draft_status.status_code == 409

    engine.dispose()


def test_supplier_unimplemented_scope_and_procurement_lookups(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    now = datetime.now(UTC)

    # 1. 准备基础数据: 2 供应商 (1 active, 1 blocked)、2 实体仓 + 1 在途仓、2 店铺 + 3 SKU
    sup_active = uuid4()
    sup_blocked = uuid4()
    wh1 = uuid4()
    wh2 = uuid4()
    wh_inactive = uuid4()
    store1 = uuid4()
    store2 = uuid4()
    with Session(engine) as session, session.begin():
        session.add_all(
            [
                Supplier(
                    id=sup_active,
                    name="A级活跃供应商",
                    currency="CNY",
                    status="active",
                    tax_id="9111000011111111",
                    bank_account="6222000011112222",
                    aliases_json=["A厂"],
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                Supplier(
                    id=sup_blocked,
                    name="已停用供应商",
                    currency="CNY",
                    status="blocked",
                    tax_id=None,
                    bank_account=None,
                    aliases_json=[],
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                Warehouse(
                    id=wh1,
                    name="深圳仓",
                    kind="domestic",
                    country="CN",
                    status="active",
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                Warehouse(
                    id=wh2,
                    name="美西仓",
                    kind="overseas",
                    country="US",
                    status="active",
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                Warehouse(
                    id=wh_inactive,
                    name="停用仓",
                    kind="domestic",
                    country="CN",
                    status="inactive",
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                Store(
                    id=store1,
                    name="US-1",
                    platform="amazon",
                    marketplace="US",
                    currency="USD",
                ),
                Store(
                    id=store2,
                    name="EU-1",
                    platform="amazon",
                    marketplace="DE",
                    currency="EUR",
                ),
            ]
        )
        session.flush()
        session.add_all(
            [
                Sku(
                    id=uuid4(),
                    store_id=store1,
                    platform_sku="AMZ-CUP-1",
                    internal_sku="INT-CUP-01",
                    title="不锈钢保温杯",
                    aliases_json=[],
                    source_refs_json=[],
                    active=True,
                    created_at=now,
                    updated_at=now,
                ),
                Sku(
                    id=uuid4(),
                    store_id=store2,
                    platform_sku="AMZ-CUP-EU",
                    internal_sku="INT-CUP-01",
                    title="不锈钢保温杯",
                    aliases_json=[],
                    source_refs_json=[],
                    active=True,
                    created_at=now,
                    updated_at=now,
                ),
                Sku(
                    id=uuid4(),
                    store_id=store2,
                    platform_sku="AMZ-LID-EU",
                    internal_sku="INT-LID-02",
                    title="硅胶杯盖",
                    aliases_json=[],
                    source_refs_json=[],
                    active=True,
                    created_at=now,
                    updated_at=now,
                ),
                Sku(
                    id=uuid4(),
                    store_id=store1,
                    platform_sku="AMZ-OLD-9",
                    internal_sku="INT-OLD-99",
                    title="已下架旧品",
                    aliases_json=[],
                    source_refs_json=[],
                    active=False,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )

    # 未实现维度用户: purchaser (拥有 purchaseOrder 未实现维度) 与 department 维度用户
    purchaser = _make_user(
        engine,
        f"proc-purchaser-{uuid4().hex[:8]}",
        roles=("purchaser",),
        permissions=(
            "purchase_order:read",
            "supplier:read",
            "supplier:create",
            "supplier:write",
        ),
    )
    dept_user = _make_user(
        engine,
        f"proc-dept-{uuid4().hex[:8]}",
        roles=("operations_manager",),
        permissions=(
            "purchase_order:read",
            "supplier:read",
            "supplier:create",
            "supplier:write",
        ),
    )

    # 有范围限制的用户 (仅授权 store1 和 wh1)
    scoped_user = _make_user(
        engine,
        f"proc-scoped-{uuid4().hex[:8]}",
        roles=("warehouse_logistics", "store_operator"),
        permissions=("purchase_order:read",),
    )
    with Session(engine) as session, session.begin():
        session.add(
            UserWarehouseGrant(
                user_id=scoped_user.user_id,
                warehouse_id=wh1,
                granted_by=scoped_user.user_id,
                granted_at=now,
            )
        )
        session.add(
            UserStoreGrant(
                user_id=scoped_user.user_id,
                store_id=store1,
                granted_by=scoped_user.user_id,
                granted_at=now,
            )
        )

    # 空范围用户 (store_operator: 空仓、空店)
    empty_scope_user = _make_user(
        engine,
        f"proc-empty-{uuid4().hex[:8]}",
        roles=("store_operator",),
        permissions=("purchase_order:read",),
    )
    full_user = _make_user(engine, f"proc-full-{uuid4().hex[:8]}", roles=("owner_manager",))

    with TestClient(app) as client:
        # 2. 未实现维度在全部 6 个接口一律 403 SCOPE_DIMENSION_UNIMPLEMENTED
        for bad_principal in (purchaser, dept_user):
            app.dependency_overrides[get_principal] = lambda p=bad_principal: p
            calls = [
                client.get("/api/v1/procurement/lookups"),
                client.get("/api/v1/procurement/suppliers"),
                client.post(
                    "/api/v1/procurement/suppliers",
                    json={"name": "受阻", "currency": "CNY"},
                ),
                client.get(f"/api/v1/procurement/suppliers/{sup_active}"),
                client.patch(
                    f"/api/v1/procurement/suppliers/{sup_active}",
                    json={"expectedVersion": 1, "name": "受阻"},
                ),
                client.post(
                    "/api/v1/procurement/suppliers/status",
                    json={
                        "ids": [str(sup_active)],
                        "status": "blocked",
                        "versions": [{"id": str(sup_active), "expectedVersion": 1}],
                    },
                ),
            ]
            for resp in calls:
                assert resp.status_code == 403, resp.text
                assert resp.json()["code"] == "DATA_SCOPE_DENIED"
                assert resp.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

        # 3. 全范围用户的 lookups: 只含 active 供应商、active 非 transit 仓、去重后的 active SKU
        app.dependency_overrides[get_principal] = lambda: full_user
        full_lk = client.get("/api/v1/procurement/lookups", params={"pageSize": 100})
        assert full_lk.status_code == 200, full_lk.text
        full_items = full_lk.json()["items"]
        sup_items = [x for x in full_items if x["kind"] == "supplier"]
        wh_items = [x for x in full_items if x["kind"] == "warehouse"]
        sku_items = [x for x in full_items if x["kind"] == "sku"]

        assert [x["id"] for x in sup_items] == [str(sup_active)]
        assert "taxId" not in sup_items[0] and "bankAccount" not in sup_items[0]
        assert {x["id"] for x in wh_items} == {str(wh1), str(wh2)}
        assert str(TRANSIT_WAREHOUSE_ID) not in {x["id"] for x in wh_items}
        assert {x["value"] for x in sku_items} == {"INT-CUP-01", "INT-LID-02"}

        # q 搜索与 sort 排序
        q_lk = client.get("/api/v1/procurement/lookups", params={"q": "深圳", "sort": "-label"})
        assert q_lk.status_code == 200
        assert [x["id"] for x in q_lk.json()["items"]] == [str(wh1)]
        assert client.get("/api/v1/procurement/lookups", params={"sort": "bad"}).status_code == 422

        # 4. 范围受限用户 (仅 store1 + wh1)
        app.dependency_overrides[get_principal] = lambda: scoped_user
        scoped_lk = client.get("/api/v1/procurement/lookups", params={"pageSize": 100})
        assert scoped_lk.status_code == 200
        scoped_items = scoped_lk.json()["items"]
        assert {x["id"] for x in scoped_items if x["kind"] == "warehouse"} == {str(wh1)}
        assert {x["value"] for x in scoped_items if x["kind"] == "sku"} == {"INT-CUP-01"}
        assert {x["id"] for x in scoped_items if x["kind"] == "supplier"} == {str(sup_active)}

        # 5. 空仓/空店用户 -> 仅返回对应空集 + active 供应商
        app.dependency_overrides[get_principal] = lambda: empty_scope_user
        empty_lk = client.get("/api/v1/procurement/lookups", params={"pageSize": 100})
        assert empty_lk.status_code == 200
        empty_items = empty_lk.json()["items"]
        assert [x for x in empty_items if x["kind"] == "warehouse"] == []
        assert [x for x in empty_items if x["kind"] == "sku"] == []
        assert [x["id"] for x in empty_items if x["kind"] == "supplier"] == [str(sup_active)]

    engine.dispose()


def test_supplier_sensitive_field_masking_policy_and_audit(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    writer = _make_user(
        engine,
        f"sup-writer-{uuid4().hex[:8]}",
        roles=("operator",),
        permissions=("supplier:read", "supplier:create", "supplier:write"),
    )
    reader_only = _make_user(
        engine,
        f"sup-reader-{uuid4().hex[:8]}",
        roles=("operator",),
        permissions=("supplier:read",),
    )

    with TestClient(app) as client:
        # 1. 有写权限用户新建带 taxId 与 bankAccount 的供应商
        app.dependency_overrides[get_principal] = lambda: writer
        created = client.post(
            "/api/v1/procurement/suppliers",
            headers={"Idempotency-Key": "sens-c1", "X-Request-ID": "req-sens-c1"},
            json={
                "name": "精密电子厂",
                "currency": "USD",
                "taxId": "9131000012345678",
                "bankAccount": "6222021001123458899",
                "aliases": ["精密"],
            },
        )
        assert created.status_code == 201, created.text
        sup_id = created.json()["id"]
        assert created.json()["taxId"] == "9131000012345678"
        assert created.json()["bankAccount"] == "6222021001123458899"

        # 2. 无 supplier:write 的 supplier:read 用户读取到脱敏掩码
        app.dependency_overrides[get_principal] = lambda: reader_only
        got_masked = client.get(f"/api/v1/procurement/suppliers/{sup_id}")
        assert got_masked.status_code == 200
        assert got_masked.json()["taxId"] == "************5678"
        assert got_masked.json()["bankAccount"] == "***************8899"

        listed_masked = client.get("/api/v1/procurement/suppliers")
        assert listed_masked.status_code == 200
        assert listed_masked.json()["items"][0]["taxId"] == "************5678"
        assert listed_masked.json()["items"][0]["bankAccount"] == "***************8899"

        # 3. 写入端修改 bankAccount, 验证审计标记 sensitiveFields=["bankAccount"]
        app.dependency_overrides[get_principal] = lambda: writer
        updated = client.patch(
            f"/api/v1/procurement/suppliers/{sup_id}",
            headers={"Idempotency-Key": "sens-u1", "X-Request-ID": "req-sens-u1"},
            json={"expectedVersion": 1, "bankAccount": "6228480012349900"},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["version"] == 2
        assert updated.json()["bankAccount"] == "6228480012349900"

        # 4. 配置 IamFieldPolicy 对 bankAccount 要求 admin:manage, 仅保留有权限字段
        with Session(engine) as session, session.begin():
            session.add(
                IamFieldPolicy(
                    id=uuid4(),
                    field_key="bankAccount",
                    permission="admin:manage",
                    updated_by=writer.user_id,
                    updated_at=datetime.now(UTC),
                )
            )
        app.dependency_overrides[get_principal] = lambda: writer
        hidden_writer = client.get(f"/api/v1/procurement/suppliers/{sup_id}")
        assert hidden_writer.status_code == 200
        assert "bankAccount" not in hidden_writer.json()
        assert hidden_writer.json()["taxId"] == "9131000012345678"

        app.dependency_overrides[get_principal] = lambda: reader_only
        hidden_reader = client.get("/api/v1/procurement/suppliers")
        assert hidden_reader.status_code == 200
        assert "bankAccount" not in hidden_reader.json()["items"][0]
        assert hidden_reader.json()["items"][0]["taxId"] == "************5678"

    # 5. 全新 Session 核验 EntityVersion 与 AuditLog 的 sensitiveFields 标记且无明文银行账号
    with Session(engine) as fresh:
        versions = list(
            fresh.scalars(
                select(EntityVersion)
                .where(EntityVersion.entity_type == "Supplier", EntityVersion.entity_id == sup_id)
                .order_by(EntityVersion.version.asc())
            )
        )
        assert len(versions) == 2
        for ev in versions:
            assert ev.after_json is not None
            assert ev.after_json["sensitiveFields"] == ["bankAccount"]
            assert ev.after_json["bankAccount"].startswith("*")

        audits = list(
            fresh.scalars(
                select(AuditLog)
                .where(AuditLog.action.in_(("Supplier.create", "Supplier.update")))
                .order_by(AuditLog.seq.asc())
            )
        )
        assert len(audits) == 2
        assert {a.request_id for a in audits} == {"req-sens-c1", "req-sens-u1"}
        for audit in audits:
            assert audit.diff_json is not None
            assert "sensitiveFields" in str(audit.diff_json)
            assert "6222021001123458899" not in str(audit.diff_json)
            assert "6228480012349900" not in str(audit.diff_json)

    engine.dispose()


def test_supplier_high_risk_lifecycle_invisible_draft_idempotency_and_medium_undo(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    initiator = _make_user(
        engine,
        f"sup-init-{uuid4().hex[:8]}",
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
        f"sup-approver-{uuid4().hex[:8]}",
        roles=("admin",),
        permissions=("supplier:read",),
    )
    other_reader = _make_user(
        engine,
        f"sup-other-{uuid4().hex[:8]}",
        roles=("operator",),
        permissions=("supplier:read", "supplier:create"),
    )
    agent_initiator = Principal(
        user_id=initiator.user_id,
        roles=initiator.roles,
        actor_type=ActorType.AGENT,
        agent_id="proc-agent",
        on_behalf_of=initiator.user_id,
        delegation_id="dlg-proc-1",
        channel="mcp",
    )

    with TestClient(app) as client:
        # 1. AI 无审批人发起 Supplier.create -> awaiting_initiator, 表零写入, 草稿仅发起人可见
        app.dependency_overrides[get_principal] = lambda: agent_initiator
        ai_create = client.post(
            "/api/v1/procurement/suppliers",
            headers={"Idempotency-Key": "ai-sup-c1", "X-Request-ID": "req-ai-sup-c1"},
            json={
                "name": "AI拟建供应商",
                "currency": "USD",
                "taxId": "TAX-AI-9999",
                "bankAccount": "BANK-AI-8888",
                "aliases": ["AI草稿"],
            },
        )
        assert ai_create.status_code == 201, ai_create.text
        assert ai_create.json()["state"] == "awaiting_initiator"
        assert ai_create.json()["applied"] is False
        ai_approval_id = ai_create.json()["approvalId"]
        ai_sup_id = ai_create.json()["resolution"]["effect"]["entityId"]

        with Session(engine) as fresh:
            assert fresh.scalar(select(func.count()).select_from(Supplier)) == 0
            app_row = fresh.get(Approval, UUID(ai_approval_id))
            assert app_row is not None and app_row.target_id == ai_sup_id

        # 幂等: 同人同键同体回放; 同键不同体 409; 他人同键独立执行
        ai_replay = client.post(
            "/api/v1/procurement/suppliers",
            headers={"Idempotency-Key": "ai-sup-c1"},
            json={
                "name": "AI拟建供应商",
                "currency": "USD",
                "taxId": "TAX-AI-9999",
                "bankAccount": "BANK-AI-8888",
                "aliases": ["AI草稿"],
            },
        )
        assert ai_replay.status_code == 201
        assert ai_replay.json() == ai_create.json()

        ai_mismatch = client.post(
            "/api/v1/procurement/suppliers",
            headers={"Idempotency-Key": "ai-sup-c1"},
            json={"name": "篡改名字", "currency": "USD"},
        )
        assert ai_mismatch.status_code == 409
        assert ai_mismatch.json()["code"] == "IDEMPOTENCY_CONFLICT"

        # 发起人本人 (人类/Agent) get/list 可见 status="draft", version=0
        app.dependency_overrides[get_principal] = lambda: initiator
        own_get = client.get(f"/api/v1/procurement/suppliers/{ai_sup_id}")
        assert own_get.status_code == 200, own_get.text
        assert own_get.json()["status"] == "draft"
        assert own_get.json()["version"] == 0
        assert own_get.json()["name"] == "AI拟建供应商"
        own_list = client.get("/api/v1/procurement/suppliers")
        assert own_list.status_code == 200
        assert [x["id"] for x in own_list.json()["items"]] == [ai_sup_id]

        # 其他人 get 返回 404, list 不包含
        app.dependency_overrides[get_principal] = lambda: other_reader
        assert client.get(f"/api/v1/procurement/suppliers/{ai_sup_id}").status_code == 404
        assert client.get("/api/v1/procurement/suppliers").json()["items"] == []

        # 他人用相同 Idempotency-Key 各自独立执行
        other_create = client.post(
            "/api/v1/procurement/suppliers",
            headers={"Idempotency-Key": "ai-sup-c1", "X-Request-ID": "req-other-sup-c1"},
            json={"name": "他人独立供应商", "currency": "EUR"},
        )
        assert other_create.status_code == 201
        assert other_create.json()["id"] != ai_sup_id
        assert other_create.json()["applied"] is True

        # 发起人确认后, AI 拟建供应商真正落表为 active, version=1, 所有人可见
        app.dependency_overrides[get_principal] = lambda: initiator
        confirm = client.post(
            f"/api/v1/approvals/{ai_approval_id}/initiator-confirm",
            json={"expectedVersion": 0, "id": ai_sup_id},
        )
        assert confirm.status_code == 200, confirm.text
        with Session(engine) as fresh:
            row = fresh.get(Supplier, UUID(ai_sup_id))
            assert row is not None and row.status == "active" and row.version == 1

        app.dependency_overrides[get_principal] = lambda: other_reader
        other_now_sees = client.get(f"/api/v1/procurement/suppliers/{ai_sup_id}")
        assert other_now_sees.status_code == 200
        assert other_now_sees.json()["status"] == "active"
        assert other_now_sees.json()["version"] == 1

        # 2. 配置审批工作流规则后, 人类发起 Supplier.create -> pending -> 审批通过生效
        with Session(engine) as session, session.begin():
            session.add(
                WorkflowRule(
                    id=uuid4(),
                    approval_type="supplier",
                    version=1,
                    steps_json=[{"kind": "specific_user", "userId": str(approver.user_id)}],
                    enabled=True,
                    updated_at=datetime.now(UTC),
                )
            )

        app.dependency_overrides[get_principal] = lambda: initiator
        human_pending = client.post(
            "/api/v1/procurement/suppliers",
            headers={"Idempotency-Key": "hum-sup-pending", "X-Request-ID": "req-hum-pending"},
            json={"name": "待审人类供应商", "currency": "CNY"},
        )
        assert human_pending.status_code == 201, human_pending.text
        assert human_pending.json()["state"] == "pending"
        assert human_pending.json()["applied"] is False
        pending_app_id = human_pending.json()["approvalId"]
        pending_sup_id = human_pending.json()["resolution"]["effect"]["entityId"]

        # 审批前审批人也看不到未生效创建单 (404)
        app.dependency_overrides[get_principal] = lambda: approver
        assert client.get(f"/api/v1/procurement/suppliers/{pending_sup_id}").status_code == 404

        # 审批通过后落库 active
        decide_create = client.post(
            f"/api/v1/approvals/{pending_app_id}/decide",
            json={"decision": "approve", "comment": "同意新建"},
        )
        assert decide_create.status_code == 200, decide_create.text
        assert decide_create.json()["status"] == "approved"
        with Session(engine) as fresh:
            created_row = fresh.get(Supplier, UUID(pending_sup_id))
            assert created_row is not None and created_row.status == "active"

        # 3. 高风险 Supplier.update: 审批前原值与版本不变, 审批通过后更新
        app.dependency_overrides[get_principal] = lambda: initiator
        upd_pending = client.patch(
            f"/api/v1/procurement/suppliers/{pending_sup_id}",
            headers={"Idempotency-Key": "hum-sup-upd", "X-Request-ID": "req-hum-upd"},
            json={"expectedVersion": 1, "name": "已更名供应商", "bankAccount": "6222999900001234"},
        )
        assert upd_pending.status_code == 200, upd_pending.text
        assert upd_pending.json()["state"] == "pending"
        assert upd_pending.json()["applied"] is False
        upd_app_id = upd_pending.json()["approvalId"]

        with Session(engine) as fresh:
            unchanged = fresh.get(Supplier, UUID(pending_sup_id))
            assert unchanged is not None
            assert unchanged.name == "待审人类供应商"
            assert unchanged.bank_account is None
            assert unchanged.version == 1

        app.dependency_overrides[get_principal] = lambda: approver
        decide_upd = client.post(
            f"/api/v1/approvals/{upd_app_id}/decide",
            json={"decision": "approve", "comment": "同意变更"},
        )
        assert decide_upd.status_code == 200, decide_upd.text
        with Session(engine) as fresh:
            changed = fresh.get(Supplier, UUID(pending_sup_id))
            assert changed is not None
            assert changed.name == "已更名供应商"
            assert changed.bank_account == "6222999900001234"
            assert changed.version == 2

        # 4. 中风险 Supplier.status: AI 直接执行并 24h 撤销还原
        app.dependency_overrides[get_principal] = lambda: agent_initiator
        st_resp = client.post(
            "/api/v1/procurement/suppliers/status",
            headers={"Idempotency-Key": "ai-sup-status-1", "X-Request-ID": "req-ai-sup-st1"},
            json={
                "ids": [pending_sup_id],
                "status": "blocked",
                "versions": [{"id": pending_sup_id, "expectedVersion": 2}],
            },
        )
        assert st_resp.status_code == 200, st_resp.text
        assert st_resp.json()["status"] == "blocked"
        assert st_resp.json()["version"] == 3
        undo_id = st_resp.json()["items"][0]["undoId"]

        # 幂等回放整个 batch 结果
        st_replay = client.post(
            "/api/v1/procurement/suppliers/status",
            headers={"Idempotency-Key": "ai-sup-status-1"},
            json={
                "ids": [pending_sup_id],
                "status": "blocked",
                "versions": [{"id": pending_sup_id, "expectedVersion": 2}],
            },
        )
        assert st_replay.status_code == 200
        assert st_replay.json() == st_resp.json()

        # 人类发起撤销 -> 状态还原为 active, version=4
        app.dependency_overrides[get_principal] = lambda: initiator
        undo_resp = client.post(f"/api/v1/agent/suggestions/{undo_id}/undo")
        assert undo_resp.status_code == 200, undo_resp.text
        assert undo_resp.json()["undone"] is True
        with Session(engine) as fresh:
            restored = fresh.get(Supplier, UUID(pending_sup_id))
            assert restored is not None and restored.status == "active" and restored.version == 4

        # 5. 权限收回后回放返 404
        with Session(engine) as session, session.begin():
            for row in session.scalars(
                select(IamPermissionOverride).where(
                    IamPermissionOverride.user_id == initiator.user_id
                )
            ):
                session.delete(row)
        app.dependency_overrides[get_principal] = lambda: agent_initiator
        revoked = client.post(
            "/api/v1/procurement/suppliers/status",
            headers={"Idempotency-Key": "ai-sup-status-1"},
            json={
                "ids": [pending_sup_id],
                "status": "blocked",
                "versions": [{"id": pending_sup_id, "expectedVersion": 2}],
            },
        )
        assert revoked.status_code == 404

    # 6. 全新 Session 核验 AuditLog 的 actor_type, on_behalf_of, request_id 与待审审批单状态
    with Session(engine) as fresh:
        ai_audits = list(
            fresh.scalars(
                select(AuditLog).where(
                    AuditLog.action.in_(("Supplier.create", "Supplier.status")),
                    AuditLog.request_id.in_(("req-ai-sup-c1", "req-ai-sup-st1")),
                )
            )
        )
        assert len(ai_audits) == 2
        for audit in ai_audits:
            assert audit.actor_type == "agent"
            assert audit.on_behalf_of == str(initiator.user_id)
        approved_count = fresh.scalar(
            select(func.count())
            .select_from(Approval)
            .where(
                Approval.target_type == "Supplier",
                Approval.state.in_(("approved", "initiator_confirmed")),
            )
        )
        assert approved_count == 3

    engine.dispose()
