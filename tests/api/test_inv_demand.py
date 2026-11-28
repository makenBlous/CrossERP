"""P2-02-demand 需求因子 3 接口、三类 scope 隔离、24h 撤销与关键动作防自批测试."""

from __future__ import annotations

from datetime import UTC, datetime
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
from crosserp.api.routers.inv_demand_factors import (
    get_inventory_replenishment_demand_factors,
    post_inventory_replenishment_demand_factors,
    post_inventory_replenishment_demand_factors_by_id_approve,
)
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AuditLog,
    DemandFactor,
    EntityEvent,
    EntityVersion,
    IamPermissionOverride,
    Sku,
    Store,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    Warehouse,
)
from crosserp.platform.permissions import DefaultPermissionService
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...] = (),
    permissions: tuple[tuple[str, str], ...] = (),
    store_ids: list[UUID] | None = None,
    warehouse_ids: list[UUID] | None = None,
) -> Principal:
    now = datetime(2026, 11, 28, 8, 0, tzinfo=UTC)
    with Session(engine) as session, session.begin():
        user = create_user(session, username=username, password="Demand-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission, effect in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect=effect,
                    reason="demand factor api test",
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


def _login(client: TestClient, username: str, password: str = "Demand-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def _seed_fixtures(engine: Any) -> dict[str, Any]:
    now = datetime(2026, 11, 28, 9, 0, tzinfo=UTC)
    wh_a = Warehouse(
        id=uuid4(),
        name="华南需求因子A仓",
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
        name="美西需求因子B仓",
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
        name="在途需求因子仓",
        kind="transit",
        country="CN",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    store_a = Store(
        id=uuid4(),
        name="美区旗舰店A",
        platform="amazon",
        marketplace="US",
        currency="USD",
        legal_entity="CN-01",
    )
    store_b = Store(
        id=uuid4(),
        name="欧区旗舰店B",
        platform="amazon",
        marketplace="DE",
        currency="EUR",
        legal_entity="CN-01",
    )
    sku_a = Sku(
        id=uuid4(),
        store_id=store_a.id,
        platform_sku="PLT-DF-A",
        internal_sku="SKU-DF-A",
        title="需求因子测试SKU-A",
        active=True,
        created_at=now,
        updated_at=now,
    )
    sku_b = Sku(
        id=uuid4(),
        store_id=store_b.id,
        platform_sku="PLT-DF-B",
        internal_sku="SKU-DF-B",
        title="需求因子测试SKU-B",
        active=True,
        created_at=now,
        updated_at=now,
    )
    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add_all([wh_a, wh_b, wh_transit, store_a, store_b])
        session.flush()
        session.add_all([sku_a, sku_b])
    return {
        "wh_a": wh_a.id,
        "wh_b": wh_b.id,
        "wh_transit": wh_transit.id,
        "store_a": store_a.id,
        "store_b": store_b.id,
        "sku_a_id": sku_a.id,
        "sku_a_code": sku_a.internal_sku,
        "sku_b_code": sku_b.internal_sku,
    }


def test_inv_demand_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/inventory/replenishment/demand-factors",
            "get",
            get_inventory_replenishment_demand_factors,
            "DemandFactor",
            "DemandFactor.list",
            "material_request:read",
            "none",
            "none",
        ),
        (
            "/api/v1/inventory/replenishment/demand-factors",
            "post",
            post_inventory_replenishment_demand_factors,
            "DemandFactor",
            "DemandFactor.create",
            "material_request:write",
            "medium",
            "dispatcher",
        ),
        (
            "/api/v1/inventory/replenishment/demand-factors/{id}/approve",
            "post",
            post_inventory_replenishment_demand_factors_by_id_approve,
            "DemandFactor",
            "DemandFactor.approve",
            "material_request:approve",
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
        assert set(draft_paths[path][method]["responses"].keys()) & {"200", "201"}

    create_responses = generated["/api/v1/inventory/replenishment/demand-factors"]["post"][
        "responses"
    ]
    approve_responses = generated["/api/v1/inventory/replenishment/demand-factors/{id}/approve"][
        "post"
    ]["responses"]
    assert "201" in create_responses
    assert "200" in approve_responses
    app.state.database_engine.dispose()


def test_inv_demand_auth_csrf_permissions_and_validation(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_fixtures(engine)

    admin_name = f"df-admin-{uuid4().hex[:8]}"
    viewer_name = f"df-view-{uuid4().hex[:8]}"
    _make_user(engine, admin_name, roles=("owner_manager",))
    _make_user(engine, viewer_name, roles=("external_viewer",))

    missing_id = str(uuid4())
    valid_body = {
        "scope": f"warehouse:{seeded['wh_a']}",
        "multiplier": "1.25",
        "validFrom": "2026-12-01",
        "validTo": "2026-12-31",
    }

    with TestClient(app) as client:
        # 1. 未登录 401
        assert client.get("/api/v1/inventory/replenishment/demand-factors").status_code == 401
        assert (
            client.post(
                "/api/v1/inventory/replenishment/demand-factors", json=valid_body
            ).status_code
            == 401
        )
        assert (
            client.post(
                f"/api/v1/inventory/replenishment/demand-factors/{missing_id}/approve"
            ).status_code
            == 401
        )

        # 2. CSRF 校验 403
        csrf = _login(client, admin_name)
        assert (
            client.post(
                "/api/v1/inventory/replenishment/demand-factors", json=valid_body
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/v1/inventory/replenishment/demand-factors/{missing_id}/approve"
            ).status_code
            == 403
        )

        # 3. 不存在 404 (非法 UUID 与不存在 UUID)
        for bad_target in (missing_id, "not-a-uuid"):
            miss_create = client.post(
                "/api/v1/inventory/replenishment/demand-factors",
                headers={"X-CSRF-Token": csrf},
                json={
                    "scope": f"warehouse:{bad_target}",
                    "multiplier": "1.25",
                    "validFrom": "2026-12-01",
                    "validTo": "2026-12-31",
                },
            )
            assert miss_create.status_code == 404
            miss_store = client.post(
                "/api/v1/inventory/replenishment/demand-factors",
                headers={"X-CSRF-Token": csrf},
                json={
                    "scope": f"store:{bad_target}",
                    "multiplier": "1.25",
                    "validFrom": "2026-12-01",
                    "validTo": "2026-12-31",
                },
            )
            assert miss_store.status_code == 404
            miss_approve = client.post(
                f"/api/v1/inventory/replenishment/demand-factors/{bad_target}/approve",
                headers={"X-CSRF-Token": csrf},
            )
            assert miss_approve.status_code == 404

        miss_sku = client.post(
            "/api/v1/inventory/replenishment/demand-factors",
            headers={"X-CSRF-Token": csrf},
            json={
                "scope": "sku:SKU-NOT-EXIST",
                "multiplier": "1.25",
                "validFrom": "2026-12-01",
                "validTo": "2026-12-31",
            },
        )
        assert miss_sku.status_code == 404

        # 4. 校验失败 422: extra="forbid" / scope 格式 / multiplier / validTo < validFrom / 日期类型
        assert (
            client.post(
                "/api/v1/inventory/replenishment/demand-factors",
                headers={"X-CSRF-Token": csrf},
                json={**valid_body, "extraField": "forbidden"},
            ).status_code
            == 422
        )
        for bad_scope in (
            "",
            "   ",
            "wh_a",
            "region:US",
            "warehouse:",
            "warehouse:   ",
            f" store:{seeded['store_a']}",
        ):
            assert (
                client.post(
                    "/api/v1/inventory/replenishment/demand-factors",
                    headers={"X-CSRF-Token": csrf},
                    json={
                        "scope": bad_scope,
                        "multiplier": "1.25",
                        "validFrom": "2026-12-01",
                        "validTo": "2026-12-31",
                    },
                ).status_code
                == 422
            )
        for bad_mult in ("0", "0.000", "-1.5", "1e2", "NaN", "Infinity", "1.123456789", 1.5, True):
            assert (
                client.post(
                    "/api/v1/inventory/replenishment/demand-factors",
                    headers={"X-CSRF-Token": csrf},
                    json={
                        "scope": f"warehouse:{seeded['wh_a']}",
                        "multiplier": bad_mult,
                        "validFrom": "2026-12-01",
                        "validTo": "2026-12-31",
                    },
                ).status_code
                == 422
            )
        for bad_date in (True, 1700000000, "2026-12-01T00:00:00Z"):
            assert (
                client.post(
                    "/api/v1/inventory/replenishment/demand-factors",
                    headers={"X-CSRF-Token": csrf},
                    json={
                        "scope": f"warehouse:{seeded['wh_a']}",
                        "multiplier": "1.25",
                        "validFrom": bad_date,
                        "validTo": "2026-12-31",
                    },
                ).status_code
                == 422
            )
        assert (
            client.post(
                "/api/v1/inventory/replenishment/demand-factors",
                headers={"X-CSRF-Token": csrf},
                json={
                    "scope": f"warehouse:{seeded['wh_a']}",
                    "multiplier": "1.25",
                    "validFrom": "2026-12-31",
                    "validTo": "2026-12-01",
                },
            ).status_code
            == 422
        )

        # 5. transit 仓 KIND_TRANSIT_FORBIDDEN 422
        transit_resp = client.post(
            "/api/v1/inventory/replenishment/demand-factors",
            headers={"X-CSRF-Token": csrf},
            json={
                "scope": f"warehouse:{seeded['wh_transit']}",
                "multiplier": "1.25",
                "validFrom": "2026-12-01",
                "validTo": "2026-12-31",
            },
        )
        assert transit_resp.status_code == 422
        assert transit_resp.json()["code"] == "VALIDATION_FAILED"
        assert transit_resp.json()["details"]["rule"] == "KIND_TRANSIT_FORBIDDEN"

        # 6. 无权角色 404
        viewer_csrf = _login(client, viewer_name)
        assert client.get("/api/v1/inventory/replenishment/demand-factors").status_code == 404
        assert (
            client.post(
                "/api/v1/inventory/replenishment/demand-factors",
                headers={"X-CSRF-Token": viewer_csrf},
                json=valid_body,
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/inventory/replenishment/demand-factors/{missing_id}/approve",
                headers={"X-CSRF-Token": viewer_csrf},
            ).status_code
            == 404
        )
    app.state.database_engine.dispose()


def test_inv_demand_unimplemented_dims_and_three_scope_filtering(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_fixtures(engine)

    admin = _make_user(engine, f"df-all-{uuid4().hex[:8]}", roles=("owner_manager",))
    purchaser = _make_user(
        engine,
        f"df-purch-{uuid4().hex[:8]}",
        roles=("purchaser",),
        permissions=(
            ("material_request:read", "allow"),
            ("material_request:write", "allow"),
            ("material_request:approve", "allow"),
        ),
    )
    ops_mgr = _make_user(
        engine,
        f"df-ops-{uuid4().hex[:8]}",
        roles=("operations_manager",),
        permissions=(
            ("material_request:read", "allow"),
            ("material_request:write", "allow"),
            ("material_request:approve", "allow"),
        ),
    )
    scoped_user = _make_user(
        engine,
        f"df-scoped-{uuid4().hex[:8]}",
        roles=("store_operator", "warehouse_logistics"),
        permissions=(
            ("material_request:read", "allow"),
            ("material_request:write", "allow"),
            ("material_request:approve", "allow"),
        ),
        store_ids=[seeded["store_a"]],
        warehouse_ids=[seeded["wh_a"]],
    )
    empty_scope_user = _make_user(
        engine,
        f"df-empty-{uuid4().hex[:8]}",
        roles=("store_operator", "warehouse_logistics"),
        permissions=(
            ("material_request:read", "allow"),
            ("material_request:write", "allow"),
            ("material_request:approve", "allow"),
        ),
    )

    with TestClient(app) as client:
        # 1. admin 创建范围外(wh_b/store_b/sku_b)及范围内(wh_a/store_a/sku_a)需求因子
        app.dependency_overrides[get_principal] = lambda: admin
        created_ids: dict[str, str] = {}
        for label, scope_str in (
            ("wh_a", f"warehouse:{seeded['wh_a']}"),
            ("wh_b", f"warehouse:{seeded['wh_b']}"),
            ("store_a", f"store:{seeded['store_a']}"),
            ("store_b", f"store:{seeded['store_b']}"),
            ("sku_a_by_id", f"sku:{seeded['sku_a_id']}"),
            ("sku_b", f"sku:{seeded['sku_b_code']}"),
        ):
            resp = client.post(
                "/api/v1/inventory/replenishment/demand-factors",
                json={
                    "scope": scope_str,
                    "multiplier": "1.15",
                    "validFrom": "2026-12-01",
                    "validTo": "2026-12-15",
                },
            )
            assert resp.status_code == 201, resp.text
            created_ids[label] = resp.json()["id"]
            if label == "sku_a_by_id":
                # 验证按 Sku.id 创建会规范为 sku:<internal_sku>
                assert resp.json()["scope"] == f"sku:{seeded['sku_a_code']}"

        # 2. 未实现维度 (purchaser/operations_manager) 3 接口均返回 SCOPE_DIMENSION_UNIMPLEMENTED
        for blocked_principal in (purchaser, ops_mgr):
            app.dependency_overrides[get_principal] = lambda p=blocked_principal: p
            r_list = client.get("/api/v1/inventory/replenishment/demand-factors")
            assert r_list.status_code == 403
            assert r_list.json()["code"] == "DATA_SCOPE_DENIED"
            assert r_list.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

            r_create = client.post(
                "/api/v1/inventory/replenishment/demand-factors",
                json={
                    "scope": f"warehouse:{seeded['wh_a']}",
                    "multiplier": "1.2",
                    "validFrom": "2026-12-01",
                    "validTo": "2026-12-10",
                },
            )
            assert r_create.status_code == 403
            assert r_create.json()["code"] == "DATA_SCOPE_DENIED"
            assert r_create.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

            r_approve = client.post(
                f"/api/v1/inventory/replenishment/demand-factors/{created_ids['wh_a']}/approve"
            )
            assert r_approve.status_code == 403
            assert r_approve.json()["code"] == "DATA_SCOPE_DENIED"
            assert r_approve.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

        # 3. 空范围用户: 列表返回空; 写(create/approve)返回 403 DATA_SCOPE_DENIED
        app.dependency_overrides[get_principal] = lambda: empty_scope_user
        empty_list = client.get("/api/v1/inventory/replenishment/demand-factors")
        assert empty_list.status_code == 200
        assert empty_list.json()["items"] == []
        assert empty_list.json()["total"] == 0
        for scope_str in (
            f"warehouse:{seeded['wh_a']}",
            f"store:{seeded['store_a']}",
            f"sku:{seeded['sku_a_code']}",
        ):
            r_empty_create = client.post(
                "/api/v1/inventory/replenishment/demand-factors",
                json={
                    "scope": scope_str,
                    "multiplier": "1.2",
                    "validFrom": "2026-12-01",
                    "validTo": "2026-12-10",
                },
            )
            assert r_empty_create.status_code == 403
            assert r_empty_create.json()["code"] == "DATA_SCOPE_DENIED"
        for factor_key in ("wh_a", "store_a", "sku_a_by_id"):
            r_empty_app = client.post(
                f"/api/v1/inventory/replenishment/demand-factors/{created_ids[factor_key]}/approve"
            )
            assert r_empty_app.status_code == 403
            assert r_empty_app.json()["code"] == "DATA_SCOPE_DENIED"

        # 4. scoped_user (仅 store_a & wh_a): 列表只见 3 条范围内因子; 跨范围写 403; 范围内可建可批
        app.dependency_overrides[get_principal] = lambda: scoped_user
        scoped_list = client.get("/api/v1/inventory/replenishment/demand-factors?pageSize=50")
        assert scoped_list.status_code == 200
        returned_ids = {item["id"] for item in scoped_list.json()["items"]}
        assert returned_ids == {
            created_ids["wh_a"],
            created_ids["store_a"],
            created_ids["sku_a_by_id"],
        }
        assert scoped_list.json()["total"] == 3

        # q 搜索与 sort 排序
        q_resp = client.get(
            "/api/v1/inventory/replenishment/demand-factors?q=SKU-DF-A&sort=-createdAt"
        )
        assert q_resp.status_code == 200
        assert q_resp.json()["total"] == 1
        assert q_resp.json()["items"][0]["id"] == created_ids["sku_a_by_id"]
        assert (
            client.get("/api/v1/inventory/replenishment/demand-factors?sort=badCol").status_code
            == 422
        )

        # 跨范围创建与批准 403
        for cross_scope in (
            f"warehouse:{seeded['wh_b']}",
            f"store:{seeded['store_b']}",
            f"sku:{seeded['sku_b_code']}",
        ):
            r_cross = client.post(
                "/api/v1/inventory/replenishment/demand-factors",
                json={
                    "scope": cross_scope,
                    "multiplier": "1.3",
                    "validFrom": "2026-12-01",
                    "validTo": "2026-12-10",
                },
            )
            assert r_cross.status_code == 403
            assert r_cross.json()["code"] == "DATA_SCOPE_DENIED"
        for cross_id in (created_ids["wh_b"], created_ids["store_b"], created_ids["sku_b"]):
            r_cross_app = client.post(
                f"/api/v1/inventory/replenishment/demand-factors/{cross_id}/approve"
            )
            assert r_cross_app.status_code == 403
            assert r_cross_app.json()["code"] == "DATA_SCOPE_DENIED"

        # 范围内批准 (admin 提议, scoped_user 批准, 且验证无体请求兼容) 成功
        ok_app = client.post(
            f"/api/v1/inventory/replenishment/demand-factors/{created_ids['sku_a_by_id']}/approve"
        )
        assert ok_app.status_code == 200, ok_app.text
        assert ok_app.json()["status"] == "approved"
        assert ok_app.json()["version"] == 2
        assert ok_app.json()["approvedBy"] == str(scoped_user.user_id)

        # 撤范围 403 (严格前置 find_action_replay): 收回仓库授权后同键重放仍返回 DATA_SCOPE_DENIED
        ok_wh_app = client.post(
            f"/api/v1/inventory/replenishment/demand-factors/{created_ids['wh_a']}/approve",
            headers={"Idempotency-Key": "df-scoped-wh-app"},
            json={},
        )
        assert ok_wh_app.status_code == 200, ok_wh_app.text
        with Session(engine) as session, session.begin():
            grant = session.scalar(
                select(UserWarehouseGrant).where(
                    UserWarehouseGrant.user_id == scoped_user.user_id,
                    UserWarehouseGrant.warehouse_id == seeded["wh_a"],
                )
            )
            assert grant is not None
            session.delete(grant)
        revoked_scope_replay = client.post(
            f"/api/v1/inventory/replenishment/demand-factors/{created_ids['wh_a']}/approve",
            headers={"Idempotency-Key": "df-scoped-wh-app"},
            json={},
        )
        assert revoked_scope_replay.status_code == 403
        assert revoked_scope_replay.json()["code"] == "DATA_SCOPE_DENIED"
    app.state.database_engine.dispose()


def test_inv_demand_lifecycle_ai_cap_self_approval_undo_idempotency_and_audit(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_fixtures(engine)

    proposer = _make_user(
        engine,
        f"df-prop-{uuid4().hex[:8]}",
        roles=("operator",),
        permissions=(
            ("material_request:read", "allow"),
            ("material_request:write", "allow"),
            ("material_request:approve", "allow"),
            ("agent_suggestion:create", "allow"),
            ("agent_suggestion:read", "allow"),
        ),
        store_ids=[seeded["store_a"]],
        warehouse_ids=[seeded["wh_a"]],
    )
    approver = _make_user(
        engine,
        f"df-approver-{uuid4().hex[:8]}",
        roles=("admin",),
        permissions=(
            ("material_request:read", "allow"),
            ("material_request:write", "allow"),
            ("material_request:approve", "allow"),
            ("agent_suggestion:create", "allow"),
        ),
    )
    other_user = _make_user(
        engine,
        f"df-other-{uuid4().hex[:8]}",
        roles=("operator",),
        permissions=(
            ("material_request:read", "allow"),
            ("material_request:write", "allow"),
        ),
        store_ids=[seeded["store_a"]],
        warehouse_ids=[seeded["wh_a"]],
    )
    agent_proposer = Principal(
        user_id=proposer.user_id,
        roles=proposer.roles,
        actor_type=ActorType.AGENT,
        agent_id="inv-demand-agent",
        on_behalf_of=proposer.user_id,
        delegation_id="dlg-df-1",
        channel="mcp",
    )

    with TestClient(app) as client:
        # 1. Agent 中风险 create -> draft + undoId
        app.dependency_overrides[get_principal] = lambda: agent_proposer
        ai_create = client.post(
            "/api/v1/inventory/replenishment/demand-factors",
            headers={"Idempotency-Key": "df-ai-c1", "X-Request-ID": "req-df-ai-c1"},
            json={
                "scope": f"warehouse:{seeded['wh_a']}",
                "multiplier": "1.50",
                "validFrom": "2026-12-01",
                "validTo": "2026-12-20",
            },
        )
        assert ai_create.status_code == 201, ai_create.text
        c1_body = ai_create.json()
        f1_id = c1_body["id"]
        undo1_id = c1_body["undoId"]
        assert c1_body["status"] == "draft"
        assert c1_body["version"] == 1
        assert c1_body["proposedBy"] == str(proposer.user_id)
        assert "approvedBy" not in c1_body
        assert "approvedAt" not in c1_body

        # 幂等: 同人同键同体回放; 同键不同体 409; 他人同键独立执行
        replay = client.post(
            "/api/v1/inventory/replenishment/demand-factors",
            headers={"Idempotency-Key": "df-ai-c1"},
            json={
                "scope": f"warehouse:{seeded['wh_a']}",
                "multiplier": "1.50",
                "validFrom": "2026-12-01",
                "validTo": "2026-12-20",
            },
        )
        assert replay.status_code == 201
        assert replay.json() == c1_body

        conflict = client.post(
            "/api/v1/inventory/replenishment/demand-factors",
            headers={"Idempotency-Key": "df-ai-c1"},
            json={
                "scope": f"warehouse:{seeded['wh_a']}",
                "multiplier": "2.00",
                "validFrom": "2026-12-01",
                "validTo": "2026-12-20",
            },
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

        app.dependency_overrides[get_principal] = lambda: other_user
        other_create = client.post(
            "/api/v1/inventory/replenishment/demand-factors",
            headers={"Idempotency-Key": "df-ai-c1", "X-Request-ID": "req-df-other-c1"},
            json={
                "scope": f"warehouse:{seeded['wh_a']}",
                "multiplier": "1.50",
                "validFrom": "2026-12-01",
                "validTo": "2026-12-20",
            },
        )
        assert other_create.status_code == 201
        assert other_create.json()["id"] != f1_id

        # 2. 24h 撤销删除 draft (先验证无仓库范围者撤销拒绝 403, 再由 proposer 撤销成功)
        no_wh_user = _make_user(
            engine,
            f"df-nowh-{uuid4().hex[:8]}",
            roles=("warehouse_logistics",),
            permissions=(
                ("material_request:write", "allow"),
                ("agent_suggestion:create", "allow"),
            ),
        )
        app.dependency_overrides[get_principal] = lambda: no_wh_user
        undo_denied = client.post(f"/api/v1/agent/suggestions/{undo1_id}/undo")
        assert undo_denied.status_code == 403
        assert undo_denied.json()["code"] == "DATA_SCOPE_DENIED"

        app.dependency_overrides[get_principal] = lambda: proposer
        undo_ok = client.post(
            f"/api/v1/agent/suggestions/{undo1_id}/undo",
            headers={"X-Request-ID": "req-df-undo-1"},
        )
        assert undo_ok.status_code == 200, undo_ok.text
        assert undo_ok.json()["undone"] is True
        with Session(engine) as fresh:
            assert fresh.get(DemandFactor, UUID(f1_id)) is None

        # 3. 重建因子 -> critical Agent approve 拦截 403 AI_AUTONOMY_CAPPED
        re_create = client.post(
            "/api/v1/inventory/replenishment/demand-factors",
            headers={"Idempotency-Key": "df-human-c2", "X-Request-ID": "req-df-human-c2"},
            json={
                "scope": f"store:{seeded['store_a']}",
                "multiplier": "1.8",
                "validFrom": "2026-12-05",
                "validTo": "2026-12-25",
            },
        )
        assert re_create.status_code == 201, re_create.text
        f2_id = re_create.json()["id"]
        undo2_id = re_create.json()["undoId"]

        app.dependency_overrides[get_principal] = lambda: agent_proposer
        ai_approve = client.post(
            f"/api/v1/inventory/replenishment/demand-factors/{f2_id}/approve",
            headers={"Idempotency-Key": "df-ai-app2"},
            json={},
        )
        assert ai_approve.status_code == 403
        assert ai_approve.json()["code"] == "AI_AUTONOMY_CAPPED"

        # 4. 原提议人 (真人) 自批 approve -> 403 SELF_APPROVAL_FORBIDDEN
        app.dependency_overrides[get_principal] = lambda: proposer
        self_app = client.post(
            f"/api/v1/inventory/replenishment/demand-factors/{f2_id}/approve",
            headers={"Idempotency-Key": "df-self-app2"},
            json={"expectedVersion": 1, "comment": "尝试自批"},
        )
        assert self_app.status_code == 403
        assert self_app.json()["code"] == "SELF_APPROVAL_FORBIDDEN"

        # 5. 另一有权限真人 approve: expectedVersion 冲突 409, 然后正确批准成功
        app.dependency_overrides[get_principal] = lambda: approver
        ver_conflict = client.post(
            f"/api/v1/inventory/replenishment/demand-factors/{f2_id}/approve",
            headers={"Idempotency-Key": "df-bad-ver2"},
            json={"expectedVersion": 99},
        )
        assert ver_conflict.status_code == 409
        assert ver_conflict.json()["code"] == "CONFLICT_VERSION"

        app_ok = client.post(
            f"/api/v1/inventory/replenishment/demand-factors/{f2_id}/approve",
            headers={"Idempotency-Key": "df-ok-app2", "X-Request-ID": "req-df-ok-app2"},
            json={"expectedVersion": 1, "reason": "双十二活动核准"},
        )
        assert app_ok.status_code == 200, app_ok.text
        app_body = app_ok.json()
        assert app_body["status"] == "approved"
        assert app_body["version"] == 2
        assert app_body["approvedBy"] == str(approver.user_id)
        assert datetime.fromisoformat(app_body["approvedAt"]).tzinfo is not None
        assert "undoId" not in app_body

        # 批准幂等回放
        app_replay = client.post(
            f"/api/v1/inventory/replenishment/demand-factors/{f2_id}/approve",
            headers={"Idempotency-Key": "df-ok-app2"},
            json={"expectedVersion": 1, "reason": "双十二活动核准"},
        )
        assert app_replay.status_code == 200
        assert app_replay.json() == app_body

        # 6. 再次 approve -> 409 ILLEGAL_TRANSITION
        re_approve = client.post(
            f"/api/v1/inventory/replenishment/demand-factors/{f2_id}/approve",
            headers={"Idempotency-Key": "df-reapp2"},
            json={"expectedVersion": 2},
        )
        assert re_approve.status_code == 409
        assert re_approve.json()["code"] == "ILLEGAL_TRANSITION"

        # 7. 尝试撤销已批准因子 -> 409 (HTTP undo 与直接 DemandFactor.cancel_draft 均拒绝)
        undo_approved = client.post(f"/api/v1/agent/suggestions/{undo2_id}/undo")
        assert undo_approved.status_code == 409
        with Session(engine) as check_sess:
            perm_svc = DefaultPermissionService()
            from crosserp.iam.service import IAMService

            perm_svc.bind(IAMService(engine))
            with pytest.raises(APIError) as exc_info:
                CATALOG_UNDO_RESTORE.apply_reverse(
                    check_sess,
                    action="DemandFactor.cancel_draft",
                    entity_id=f2_id,
                    payload={"permission": "material_request:write"},
                    principal=approver,
                    permission_service=perm_svc,
                )
            assert exc_info.value.code is ErrorCode.ILLEGAL_TRANSITION
            assert exc_info.value.status_code == 409

        # 8. 撤权后幂等回放返回 404
        with Session(engine) as session, session.begin():
            session.add(
                IamPermissionOverride(
                    user_id=approver.user_id,
                    permission="material_request:approve",
                    effect="deny",
                    reason="revoke approve",
                    data_scopes=[],
                    created_at=datetime.now(UTC),
                )
            )
        revoked_replay = client.post(
            f"/api/v1/inventory/replenishment/demand-factors/{f2_id}/approve",
            headers={"Idempotency-Key": "df-ok-app2"},
            json={"expectedVersion": 1, "reason": "双十二活动核准"},
        )
        assert revoked_replay.status_code == 404

    # 9. 全新 Session 审计与版本/事件链核验
    with Session(engine) as fresh:
        saved = fresh.get(DemandFactor, UUID(f2_id))
        assert saved is not None
        assert saved.status == "approved"
        assert saved.version == 2
        assert saved.approved_by == approver.user_id
        assert saved.approved_at is not None

        audit_approve = fresh.scalar(
            select(AuditLog).where(
                AuditLog.target_type == "DemandFactor",
                AuditLog.action == "DemandFactor.approve",
                AuditLog.request_id == "req-df-ok-app2",
            )
        )
        assert audit_approve is not None
        assert audit_approve.actor_type == "human"
        assert audit_approve.request_id == "req-df-ok-app2"

        audit_create = fresh.scalar(
            select(AuditLog).where(
                AuditLog.target_type == "DemandFactor",
                AuditLog.action == "DemandFactor.create",
                AuditLog.request_id == "req-df-ai-c1",
            )
        )
        assert audit_create is not None
        assert audit_create.actor_type == "agent"
        assert audit_create.on_behalf_of == str(proposer.user_id)
        assert audit_create.request_id == "req-df-ai-c1"

        ver_rows = list(
            fresh.scalars(
                select(EntityVersion)
                .where(
                    EntityVersion.entity_type == "DemandFactor",
                    EntityVersion.entity_id == f2_id,
                )
                .order_by(EntityVersion.version.asc())
            )
        )
        assert len(ver_rows) == 2
        assert ver_rows[1].audit_log_id == audit_approve.id

        events = list(
            fresh.scalars(
                select(EntityEvent)
                .where(
                    EntityEvent.entity_type == "DemandFactor",
                    EntityEvent.entity_id == f2_id,
                )
                .order_by(EntityEvent.created_at.asc())
            )
        )
        event_types = {ev.event_type for ev in events}
        assert "demand_factor.created" in event_types
        assert "demand_factor.approved" in event_types

    app.state.database_engine.dispose()
