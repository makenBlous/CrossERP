"""P2-01 仓库主数据 JSON API、权限范围、在途仓限制、幂等与撤销测试。"""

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
from crosserp.api.routers.inv_warehouses import (
    get_inventory_warehouses,
    patch_inventory_warehouses_by_id,
    post_inventory_warehouses,
    post_inventory_warehouses_status,
)
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentUndo,
    AuditLog,
    EntityEvent,
    EntityVersion,
    IamDataScopeRule,
    IamPermissionOverride,
    UserRole,
    UserWarehouseGrant,
    Warehouse,
)
from crosserp.iam.scope import AllWarehouses
from crosserp.iam.service import IAMService
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...] = (),
    permissions: tuple[str, ...] = (),
    warehouse_ids: list[UUID] | None = None,
    granter_id: UUID | None = None,
) -> Principal:
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        user = create_user(session, username=username, password="Wh-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="warehouse api test",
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


def _login(client: TestClient, username: str, password: str = "Wh-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def test_warehouse_openapi_contract_and_transit_seed(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/inventory/warehouses",
            "get",
            get_inventory_warehouses,
            "Warehouse",
            "Warehouse.list",
            "warehouse:read",
            "none",
            "none",
        ),
        (
            "/api/v1/inventory/warehouses",
            "post",
            post_inventory_warehouses,
            "Warehouse",
            "Warehouse.create",
            "warehouse:create",
            "medium",
            "dispatcher",
        ),
        (
            "/api/v1/inventory/warehouses/{id}",
            "patch",
            patch_inventory_warehouses_by_id,
            "Warehouse",
            "Warehouse.update",
            "warehouse:write",
            "medium",
            "dispatcher",
        ),
        (
            "/api/v1/inventory/warehouses/status",
            "post",
            post_inventory_warehouses_status,
            "Warehouse",
            "Warehouse.status",
            "warehouse:write",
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

    with Session(app.state.database_engine) as session:
        transit = session.get(Warehouse, TRANSIT_WAREHOUSE_ID)
        assert transit is not None
        assert transit.kind == "transit"
        assert transit.name == "系统在途仓"
        assert transit.country == "CN"
        assert transit.status == "active"
        assert transit.version == 1
    app.state.database_engine.dispose()


def test_warehouse_auth_permissions_csrf_and_not_found(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    admin = _make_user(engine, f"wh-admin-{uuid4().hex[:8]}", roles=("owner_manager",))
    no_perm_name = f"wh-noperm-{uuid4().hex[:8]}"
    _make_user(engine, no_perm_name, roles=("customer_service",))

    with TestClient(app) as client:
        # 1. 未登录 401
        assert client.get("/api/v1/inventory/warehouses").status_code == 401
        assert (
            client.post(
                "/api/v1/inventory/warehouses",
                json={"name": "深圳仓", "kind": "domestic", "country": "CN"},
            ).status_code
            == 401
        )
        assert (
            client.patch(
                f"/api/v1/inventory/warehouses/{uuid4()}",
                json={"name": "改名", "expectedVersion": 1},
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/v1/inventory/warehouses/status",
                json={
                    "ids": [str(uuid4())],
                    "status": "inactive",
                    "versions": [{"id": str(uuid4()), "expectedVersion": 1}],
                },
            ).status_code
            == 401
        )

        # 2. Cookie 登录且不带有效 CSRF 被 _write_guard 拒绝 403 CSRF_INVALID
        csrf_no_perm = _login(client, no_perm_name)
        no_csrf_res = client.post(
            "/api/v1/inventory/warehouses",
            json={"name": "缺CSRF", "kind": "domestic", "country": "CN"},
        )
        assert no_csrf_res.status_code == 403
        assert no_csrf_res.json()["code"] == "CSRF_INVALID"

        bad_csrf_patch = client.patch(
            f"/api/v1/inventory/warehouses/{uuid4()}",
            headers={"X-CSRF-Token": "wrong-token"},
            json={"name": "错CSRF", "expectedVersion": 1},
        )
        assert bad_csrf_patch.status_code == 403
        assert bad_csrf_patch.json()["code"] == "CSRF_INVALID"

        bad_csrf_status = client.post(
            "/api/v1/inventory/warehouses/status",
            json={
                "ids": [str(uuid4())],
                "status": "inactive",
                "versions": [{"id": str(uuid4()), "expectedVersion": 1}],
            },
        )
        assert bad_csrf_status.status_code == 403
        assert bad_csrf_status.json()["code"] == "CSRF_INVALID"

        # 3. 带有效 CSRF 但无权限返回 404
        assert client.get("/api/v1/inventory/warehouses").status_code == 404
        assert (
            client.post(
                "/api/v1/inventory/warehouses",
                headers={"X-CSRF-Token": csrf_no_perm},
                json={"name": "无权", "kind": "domestic", "country": "CN"},
            ).status_code
            == 404
        )
        assert (
            client.patch(
                f"/api/v1/inventory/warehouses/{TRANSIT_WAREHOUSE_ID}",
                headers={"X-CSRF-Token": csrf_no_perm},
                json={"name": "无权", "expectedVersion": 1},
            ).status_code
            == 404
        )
        missing_id = str(uuid4())
        assert (
            client.post(
                "/api/v1/inventory/warehouses/status",
                headers={"X-CSRF-Token": csrf_no_perm},
                json={
                    "ids": [missing_id],
                    "status": "inactive",
                    "versions": [{"id": missing_id, "expectedVersion": 1}],
                },
            ).status_code
            == 404
        )

        # 4. 有权用户操作不存在仓库返回 404 (清理 Cookie 走非 Cookie 调用路径)
        client.cookies.clear()
        app.dependency_overrides[get_principal] = lambda: admin
        assert (
            client.patch(
                f"/api/v1/inventory/warehouses/{uuid4()}",
                json={"name": "不存在", "expectedVersion": 1},
            ).status_code
            == 404
        )
        assert (
            client.patch(
                "/api/v1/inventory/warehouses/not-a-uuid",
                json={"name": "非法UUID", "expectedVersion": 1},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/inventory/warehouses/status",
                json={
                    "ids": [missing_id],
                    "status": "inactive",
                    "versions": [{"id": missing_id, "expectedVersion": 1}],
                },
            ).status_code
            == 404
        )
    engine.dispose()


def test_warehouse_crud_transit_forbidden_empty_update_and_batch_transaction(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    admin = _make_user(engine, f"wh-crud-{uuid4().hex[:8]}", roles=("owner_manager",))
    app.dependency_overrides[get_principal] = lambda: admin

    with TestClient(app) as client:
        # 创建两个仓库
        c1 = client.post(
            "/api/v1/inventory/warehouses",
            headers={"Idempotency-Key": "wh-c1"},
            json={"name": "深圳主仓", "kind": "domestic", "country": "CN", "owner": "张三"},
        )
        assert c1.status_code == 201, c1.text
        wh1 = c1.json()
        assert wh1["version"] == 1
        assert wh1["status"] == "active"
        assert wh1["kind"] == "domestic"

        c2 = client.post(
            "/api/v1/inventory/warehouses",
            headers={"Idempotency-Key": "wh-c2"},
            json={"name": "美西海外仓", "kind": "overseas", "country": "US"},
        )
        assert c2.status_code == 201, c2.text
        wh2 = c2.json()

        # 禁止新建 transit
        bad_transit = client.post(
            "/api/v1/inventory/warehouses",
            json={"name": "伪造在途仓", "kind": "transit", "country": "CN"},
        )
        assert bad_transit.status_code == 422
        assert bad_transit.json()["code"] == "VALIDATION_FAILED"
        assert bad_transit.json()["details"]["rule"] == "KIND_TRANSIT_FORBIDDEN"

        # 未知多余字段被 extra="forbid" 拒绝
        extra_field = client.post(
            "/api/v1/inventory/warehouses",
            json={"name": "多余字段", "kind": "FBA", "country": "DE", "unexpected": 1},
        )
        assert extra_field.status_code == 422
        assert extra_field.json()["code"] == "VALIDATION_ERROR"

        # 列表支持分页、搜索、排序, 且只读不写审计
        listed = client.get("/api/v1/inventory/warehouses?page=1&pageSize=2&q=仓&sort=-name")
        assert listed.status_code == 200
        body = listed.json()
        assert body["total"] == 3  # 系统在途仓 + 深圳主仓 + 美西海外仓
        assert len(body["items"]) == 2
        assert body["items"][0]["name"] == "美西海外仓"

        # 禁止修改系统在途仓
        patch_transit = client.patch(
            f"/api/v1/inventory/warehouses/{TRANSIT_WAREHOUSE_ID}",
            json={"name": "改在途仓", "expectedVersion": 1},
        )
        assert patch_transit.status_code == 422
        assert patch_transit.json()["code"] == "VALIDATION_FAILED"
        assert patch_transit.json()["details"]["rule"] == "KIND_TRANSIT_FORBIDDEN"

        # 禁止把普通仓改为 transit
        to_transit = client.patch(
            f"/api/v1/inventory/warehouses/{wh1['id']}",
            json={"kind": "transit", "expectedVersion": 1},
        )
        assert to_transit.status_code == 422
        assert to_transit.json()["code"] == "VALIDATION_FAILED"
        assert to_transit.json()["details"]["rule"] == "KIND_TRANSIT_FORBIDDEN"

        # 空 PATCH 拒绝 422 EMPTY_UPDATE
        empty_patch = client.patch(
            f"/api/v1/inventory/warehouses/{wh1['id']}",
            json={"expectedVersion": 1},
        )
        assert empty_patch.status_code == 422
        assert empty_patch.json()["code"] == "VALIDATION_FAILED"
        assert empty_patch.json()["details"]["rule"] == "EMPTY_UPDATE"

        # 正常 PATCH 递增版本
        updated = client.patch(
            f"/api/v1/inventory/warehouses/{wh1['id']}",
            json={"name": "深圳一号仓", "kind": "FBA", "expectedVersion": 1},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["name"] == "深圳一号仓"
        assert updated.json()["kind"] == "FBA"
        assert updated.json()["version"] == 2

        # 版本冲突 409 CONFLICT_VERSION
        conflict = client.patch(
            f"/api/v1/inventory/warehouses/{wh1['id']}",
            json={"name": "旧版本冲突", "expectedVersion": 1},
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "CONFLICT_VERSION"

        # /status 包含在途仓 -> 422 KIND_TRANSIT_FORBIDDEN, 正常仓不变
        status_transit = client.post(
            "/api/v1/inventory/warehouses/status",
            json={
                "ids": [wh1["id"], str(TRANSIT_WAREHOUSE_ID)],
                "status": "inactive",
                "versions": [
                    {"id": wh1["id"], "expectedVersion": 2},
                    {"id": str(TRANSIT_WAREHOUSE_ID), "expectedVersion": 1},
                ],
            },
        )
        assert status_transit.status_code == 422
        assert status_transit.json()["code"] == "VALIDATION_FAILED"
        assert status_transit.json()["details"]["rule"] == "KIND_TRANSIT_FORBIDDEN"

        # /status 一条版本冲突 -> 整批回滚 409, wh1 (version=2) 也不变
        status_conflict = client.post(
            "/api/v1/inventory/warehouses/status",
            json={
                "ids": [wh1["id"], wh2["id"]],
                "status": "inactive",
                "versions": [
                    {"id": wh1["id"], "expectedVersion": 2},
                    {"id": wh2["id"], "expectedVersion": 99},
                ],
            },
        )
        assert status_conflict.status_code == 409
        assert status_conflict.json()["code"] == "CONFLICT_VERSION"
        with Session(engine) as fresh:
            row1 = fresh.get(Warehouse, UUID(wh1["id"]))
            assert row1 is not None and row1.status == "active" and row1.version == 2

        # /status 正常批量停用
        status_ok = client.post(
            "/api/v1/inventory/warehouses/status",
            headers={"Idempotency-Key": "wh-batch-status"},
            json={
                "ids": [wh1["id"], wh2["id"]],
                "status": "inactive",
                "versions": [
                    {"id": wh1["id"], "expectedVersion": 2},
                    {"id": wh2["id"], "expectedVersion": 1},
                ],
            },
        )
        assert status_ok.status_code == 200, status_ok.text
        assert status_ok.json()["updated"] == 2

    # 全新 Session 验证持久化与审计
    with Session(engine) as fresh:
        row1 = fresh.get(Warehouse, UUID(wh1["id"]))
        row2 = fresh.get(Warehouse, UUID(wh2["id"]))
        assert row1 is not None and row1.name == "深圳一号仓" and row1.status == "inactive"
        assert row1.version == 3
        assert row2 is not None and row2.status == "inactive" and row2.version == 2
        audits = list(fresh.scalars(select(AuditLog).where(AuditLog.action.like("Warehouse.%"))))
        assert len(audits) == 5  # 2 create + 1 update + 2 status
    engine.dispose()


def test_warehouse_data_scope_isolation_unimplemented_and_universe_deny(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    admin = _make_user(engine, f"wh-scope-adm-{uuid4().hex[:8]}", roles=("owner_manager",))

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: admin
        wh_a = UUID(
            client.post(
                "/api/v1/inventory/warehouses",
                json={"name": "A仓", "kind": "domestic", "country": "CN"},
            ).json()["id"]
        )
        wh_b = UUID(
            client.post(
                "/api/v1/inventory/warehouses",
                json={"name": "B仓", "kind": "overseas", "country": "US"},
            ).json()["id"]
        )

        # 仅授予 wh_a 的 warehouse_logistics
        worker_a = _make_user(
            engine,
            f"wh-worker-a-{uuid4().hex[:8]}",
            roles=("warehouse_logistics",),
            warehouse_ids=[wh_a],
            granter_id=admin.user_id,
        )
        # 空仓库范围用户 (有 warehouse:read/create/write 但无任何仓库授权)
        empty_user = _make_user(
            engine,
            f"wh-empty-{uuid4().hex[:8]}",
            roles=("warehouse_logistics",),
            warehouse_ids=[],
        )
        # 含未实现维度用户 (purchaser 附带 warehouse 权限)
        purchaser = _make_user(
            engine,
            f"wh-purchaser-{uuid4().hex[:8]}",
            roles=("purchaser",),
            permissions=("warehouse:read", "warehouse:create", "warehouse:write"),
        )

        # worker_a 只能看到 wh_a
        app.dependency_overrides[get_principal] = lambda: worker_a
        res_a = client.get("/api/v1/inventory/warehouses")
        assert res_a.status_code == 200
        assert [item["id"] for item in res_a.json()["items"]] == [str(wh_a)]

        # worker_a 越权 PATCH wh_b -> 403 DATA_SCOPE_DENIED
        denied_patch = client.patch(
            f"/api/v1/inventory/warehouses/{wh_b}",
            json={"name": "越权改B", "expectedVersion": 1},
        )
        assert denied_patch.status_code == 403
        assert denied_patch.json()["code"] == "DATA_SCOPE_DENIED"

        # worker_a 批量 /status 含 wh_a 和 wh_b -> 整批 403, wh_a 也不变
        denied_status = client.post(
            "/api/v1/inventory/warehouses/status",
            json={
                "ids": [str(wh_a), str(wh_b)],
                "status": "inactive",
                "versions": [
                    {"id": str(wh_a), "expectedVersion": 1},
                    {"id": str(wh_b), "expectedVersion": 1},
                ],
            },
        )
        assert denied_status.status_code == 403
        assert denied_status.json()["code"] == "DATA_SCOPE_DENIED"
        with Session(engine) as fresh:
            row_a = fresh.get(Warehouse, wh_a)
            assert row_a is not None and row_a.status == "active" and row_a.version == 1

        # 部分范围用户拥有 warehouse:create 创建新仓后不自扩 IAM 范围 (确定性边界)
        created_by_a = client.post(
            "/api/v1/inventory/warehouses",
            json={"name": "A新建仓", "kind": "domestic", "country": "CN"},
        )
        assert created_by_a.status_code == 201, created_by_a.text
        wh_new_id = created_by_a.json()["id"]
        assert [
            item["id"] for item in client.get("/api/v1/inventory/warehouses").json()["items"]
        ] == [str(wh_a)]
        assert (
            client.patch(
                f"/api/v1/inventory/warehouses/{wh_new_id}",
                json={"name": "未经授权不可改", "expectedVersion": 1},
            ).status_code
            == 403
        )

        # 空集合用户: 列表空, 写 403 DATA_SCOPE_DENIED
        app.dependency_overrides[get_principal] = lambda: empty_user
        empty_list = client.get("/api/v1/inventory/warehouses")
        assert empty_list.status_code == 200
        assert empty_list.json()["items"] == []
        assert empty_list.json()["total"] == 0
        assert (
            client.post(
                "/api/v1/inventory/warehouses",
                json={"name": "空范围建仓", "kind": "domestic", "country": "CN"},
            ).status_code
            == 403
        )
        assert (
            client.patch(
                f"/api/v1/inventory/warehouses/{wh_a}",
                json={"name": "空范围改仓", "expectedVersion": 1},
            ).status_code
            == 403
        )

        # 含未实现维度用户 -> 403 SCOPE_DIMENSION_UNIMPLEMENTED
        app.dependency_overrides[get_principal] = lambda: purchaser
        for call in (
            lambda: client.get("/api/v1/inventory/warehouses"),
            lambda: client.post(
                "/api/v1/inventory/warehouses",
                json={"name": "未实现维度", "kind": "domestic", "country": "CN"},
            ),
            lambda: client.patch(
                f"/api/v1/inventory/warehouses/{wh_a}",
                json={"name": "未实现维度", "expectedVersion": 1},
            ),
            lambda: client.post(
                "/api/v1/inventory/warehouses/status",
                json={
                    "ids": [str(wh_a)],
                    "status": "inactive",
                    "versions": [{"id": str(wh_a), "expectedVersion": 1}],
                },
            ),
        ):
            r = call()
            assert r.status_code == 403
            assert r.json()["code"] == "DATA_SCOPE_DENIED"
            assert r.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

    # 验证 IAMService.warehouse_scope 全集取自数据库 warehouse 表
    deny_user = _make_user(engine, f"wh-deny-{uuid4().hex[:8]}", roles=("owner_manager",))
    with Session(engine) as session, session.begin():
        session.add(
            IamPermissionOverride(
                user_id=deny_user.user_id,
                permission="warehouse:read",
                effect="deny",
                reason="exclude wh_b",
                data_scopes=[f"warehouse:{wh_b}"],
                created_at=datetime.now(UTC),
            )
        )
    iam_service = IAMService(engine)
    assert isinstance(iam_service.warehouse_scope(admin, "Warehouse"), AllWarehouses)
    resolved = iam_service.warehouse_scope(deny_user, "Warehouse")
    assert isinstance(resolved, frozenset)
    assert wh_a in resolved
    assert TRANSIT_WAREHOUSE_ID in resolved
    assert wh_b not in resolved
    engine.dispose()


def test_warehouse_idempotency_isolation_and_permission_revoke(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    user_a = _make_user(
        engine,
        f"wh-idem-a-{uuid4().hex[:8]}",
        permissions=("warehouse:read", "warehouse:create", "warehouse:write"),
    )
    user_b = _make_user(
        engine,
        f"wh-idem-b-{uuid4().hex[:8]}",
        permissions=("warehouse:read", "warehouse:create", "warehouse:write"),
    )
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        session.add(
            IamDataScopeRule(
                name="idem-all-wh",
                entity="*",
                scope_type="all",
                values=[],
                updated_at=now,
            )
        )

    with TestClient(app) as client:
        # 1. A 创建仓
        app.dependency_overrides[get_principal] = lambda: user_a
        first = client.post(
            "/api/v1/inventory/warehouses",
            headers={"Idempotency-Key": "shared-wh-key"},
            json={"name": "幂等仓", "kind": "domestic", "country": "CN"},
        )
        assert first.status_code == 201, first.text

        # 2. A 同键同体回放
        replay = client.post(
            "/api/v1/inventory/warehouses",
            headers={"Idempotency-Key": "shared-wh-key"},
            json={"name": "幂等仓", "kind": "domestic", "country": "CN"},
        )
        assert replay.status_code == 201
        assert replay.json() == first.json()

        # 3. A 同键不同体 409
        mismatch = client.post(
            "/api/v1/inventory/warehouses",
            headers={"Idempotency-Key": "shared-wh-key"},
            json={"name": "不同请求体", "kind": "domestic", "country": "CN"},
        )
        assert mismatch.status_code == 409
        assert mismatch.json()["code"] in {"IDEMPOTENCY_CONFLICT", "IDEMPOTENCY_REPLAY_MISMATCH"}

        # 4. B 用相同键独立执行, 不返回 404 也不回放 A 的 id
        app.dependency_overrides[get_principal] = lambda: user_b
        other = client.post(
            "/api/v1/inventory/warehouses",
            headers={"Idempotency-Key": "shared-wh-key"},
            json={"name": "幂等仓", "kind": "domestic", "country": "CN"},
        )
        assert other.status_code == 201
        assert other.json()["id"] != first.json()["id"]

        # 5. A 批量状态回放
        app.dependency_overrides[get_principal] = lambda: user_a
        st_payload = {
            "ids": [first.json()["id"]],
            "status": "inactive",
            "versions": [{"id": first.json()["id"], "expectedVersion": 1}],
        }
        st1 = client.post(
            "/api/v1/inventory/warehouses/status",
            headers={"Idempotency-Key": "shared-status-key"},
            json=st_payload,
        )
        assert st1.status_code == 200
        st_replay = client.post(
            "/api/v1/inventory/warehouses/status",
            headers={"Idempotency-Key": "shared-status-key"},
            json=st_payload,
        )
        assert st_replay.status_code == 200
        assert st_replay.json() == st1.json()

        # 6. 收回 A 的权限后回放 -> 404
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
        revoked_create = client.post(
            "/api/v1/inventory/warehouses",
            headers={"Idempotency-Key": "shared-wh-key"},
            json={"name": "幂等仓", "kind": "domestic", "country": "CN"},
        )
        assert revoked_create.status_code == 404
        revoked_status = client.post(
            "/api/v1/inventory/warehouses/status",
            headers={"Idempotency-Key": "shared-status-key"},
            json=st_payload,
        )
        assert revoked_status.status_code == 404
    engine.dispose()


def test_warehouse_agent_medium_undo_daily_summary_and_audit(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    human = _make_user(
        engine,
        f"wh-human-{uuid4().hex[:8]}",
        roles=("owner_manager",),
        permissions=("agent_suggestion:create", "agent_suggestion:read"),
    )
    agent = Principal(
        user_id=human.user_id,
        roles=human.roles,
        actor_type=ActorType.AGENT,
        agent_id="wh-agent",
        on_behalf_of=human.user_id,
        delegation_id="dlg-wh-1",
        channel="mcp",
    )

    with TestClient(app) as client:
        # 1. AI 执行 Warehouse.create (medium)
        app.dependency_overrides[get_principal] = lambda: agent
        created = client.post(
            "/api/v1/inventory/warehouses",
            headers={"Idempotency-Key": "ag-wh-c1", "X-Request-ID": "req-ag-c1"},
            json={"name": "AI新建仓", "kind": "domestic", "country": "CN", "owner": "李四"},
        )
        assert created.status_code == 201, created.text
        c_undo_id = created.json()["undoId"]
        wh_c_id = UUID(created.json()["id"])

        # 2. AI 执行 Warehouse.update (medium) 并测试撤销回退字段
        updated = client.patch(
            f"/api/v1/inventory/warehouses/{wh_c_id}",
            headers={"Idempotency-Key": "ag-wh-u1", "X-Request-ID": "req-ag-u1"},
            json={"name": "AI改名仓", "country": "US", "expectedVersion": 1},
        )
        assert updated.status_code == 200, updated.text
        u_undo_id = updated.json()["undoId"]

        # 真人检查每日摘要
        app.dependency_overrides[get_principal] = lambda: human
        summary = client.get("/api/v1/agent/daily-summary")
        assert summary.status_code == 200
        assert summary.json()["count"] == 2

        # 撤销 Warehouse.update -> 恢复原名称和国家, 版本变为 3
        undone_u = client.post(f"/api/v1/agent/suggestions/{u_undo_id}/undo")
        assert undone_u.status_code == 200, undone_u.text
        assert undone_u.json()["undone"] is True
        with Session(engine) as fresh:
            row = fresh.get(Warehouse, wh_c_id)
            assert row is not None
            assert row.name == "AI新建仓"
            assert row.country == "CN"
            assert row.version == 3

        # 3. AI 执行 Warehouse.status (medium) 并测试撤销恢复 active
        app.dependency_overrides[get_principal] = lambda: agent
        st = client.post(
            "/api/v1/inventory/warehouses/status",
            headers={"Idempotency-Key": "ag-wh-s1", "X-Request-ID": "req-ag-s1"},
            json={
                "ids": [str(wh_c_id)],
                "status": "inactive",
                "versions": [{"id": str(wh_c_id), "expectedVersion": 3}],
            },
        )
        assert st.status_code == 200, st.text
        s_undo_id = st.json()["items"][0]["undoId"]

        app.dependency_overrides[get_principal] = lambda: human
        undone_s = client.post(f"/api/v1/agent/suggestions/{s_undo_id}/undo")
        assert undone_s.status_code == 200, undone_s.text
        with Session(engine) as fresh:
            row = fresh.get(Warehouse, wh_c_id)
            assert row is not None and row.status == "active" and row.version == 5

        # 4. 另建一个只做 create 的仓库并测试 Warehouse.create 撤销 (置为 inactive 并递增 version)
        app.dependency_overrides[get_principal] = lambda: agent
        c2 = client.post(
            "/api/v1/inventory/warehouses",
            headers={"Idempotency-Key": "ag-wh-c2", "X-Request-ID": "req-ag-c2"},
            json={"name": "AI待撤新建仓", "kind": "FBA", "country": "JP"},
        )
        assert c2.status_code == 201
        c2_id = UUID(c2.json()["id"])
        c2_undo_id = c2.json()["undoId"]

        app.dependency_overrides[get_principal] = lambda: human
        undone_c2 = client.post(f"/api/v1/agent/suggestions/{c2_undo_id}/undo")
        assert undone_c2.status_code == 200, undone_c2.text
        with Session(engine) as fresh:
            row2 = fresh.get(Warehouse, c2_id)
            assert row2 is not None and row2.status == "inactive" and row2.version == 2
            # c_undo_id 因后续版本变化不能再撤销 -> 409 CONFLICT_VERSION
            assert client.post(f"/api/v1/agent/suggestions/{c_undo_id}/undo").status_code == 409

        # 5. 越权撤销仓库 (失去 warehouse_scope 后返回 403 DATA_SCOPE_DENIED)
        scoped_human = _make_user(
            engine,
            f"wh-undo-scoped-{uuid4().hex[:8]}",
            roles=("warehouse_logistics",),
            permissions=("agent_suggestion:create",),
            warehouse_ids=[wh_c_id],
            granter_id=human.user_id,
        )
        scoped_agent = Principal(
            user_id=scoped_human.user_id,
            roles=scoped_human.roles,
            actor_type=ActorType.AGENT,
            agent_id="wh-scoped-agent",
            on_behalf_of=scoped_human.user_id,
            channel="mcp",
        )
        app.dependency_overrides[get_principal] = lambda: scoped_agent
        upd_scoped = client.patch(
            f"/api/v1/inventory/warehouses/{wh_c_id}",
            json={"name": "范围缩水前", "expectedVersion": 5},
        )
        assert upd_scoped.status_code == 200
        scoped_undo_id = upd_scoped.json()["undoId"]

        # 移除 scoped_human 的仓库授权
        with Session(engine) as session, session.begin():
            grants = list(
                session.scalars(
                    select(UserWarehouseGrant).where(
                        UserWarehouseGrant.user_id == scoped_human.user_id
                    )
                )
            )
            for g in grants:
                session.delete(g)
        app.dependency_overrides[get_principal] = lambda: scoped_human
        denied_undo = client.post(f"/api/v1/agent/suggestions/{scoped_undo_id}/undo")
        assert denied_undo.status_code == 403
        assert denied_undo.json()["code"] == "DATA_SCOPE_DENIED"

    # 审计字段 actor_type / on_behalf_of / request_id / agent_undo / daily_summary 核验
    with Session(engine) as fresh:
        create_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.action == "Warehouse.create", AuditLog.request_id == "req-ag-c1"
            )
        )
        assert create_audit is not None
        assert create_audit.actor_type == "agent"
        assert create_audit.on_behalf_of == str(human.user_id)
        assert create_audit.request_id == "req-ag-c1"
        assert (
            fresh.scalar(
                select(func.count())
                .select_from(AgentUndo)
                .where(AgentUndo.entity_type == "Warehouse")
            )
            == 5
        )
        assert (
            fresh.scalar(
                select(func.count())
                .select_from(EntityEvent)
                .where(
                    EntityEvent.entity_type == "Warehouse",
                    EntityEvent.event_type == "notification.daily_summary",
                )
            )
            == 5
        )
        assert (
            fresh.scalar(
                select(func.count())
                .select_from(EntityVersion)
                .where(
                    EntityVersion.entity_type == "Warehouse",
                    EntityVersion.entity_id == str(wh_c_id),
                )
            )
            == 6
        )
    engine.dispose()
