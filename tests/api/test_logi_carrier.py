"""P2-01-carrier 承运商与运价卡 JSON API、权限范围、校验、幂等与 24h 撤销测试。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.logi_carriers import (
    get_logistics_carriers,
    get_logistics_rate_cards,
    patch_logistics_carriers_by_id,
    patch_logistics_rate_cards_by_id,
    post_logistics_carriers,
    post_logistics_carriers_status,
    post_logistics_rate_cards,
)
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AuditLog,
    Carrier,
    IamDataScopeRule,
    IamPermissionOverride,
    RateCard,
    UserRole,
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
    with Session(engine) as session, session.begin():
        user = create_user(session, username=username, password="Carrier-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="carrier api test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _login(client: TestClient, username: str, password: str = "Carrier-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def test_carrier_and_rate_card_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/logistics/carriers",
            "get",
            get_logistics_carriers,
            "Carrier",
            "Carrier.list",
            "shipment:read",
            "none",
            "none",
        ),
        (
            "/api/v1/logistics/carriers",
            "post",
            post_logistics_carriers,
            "Carrier",
            "Carrier.create",
            "shipment:create",
            "medium",
            "dispatcher",
        ),
        (
            "/api/v1/logistics/carriers/{id}",
            "patch",
            patch_logistics_carriers_by_id,
            "Carrier",
            "Carrier.update",
            "shipment:write",
            "medium",
            "dispatcher",
        ),
        (
            "/api/v1/logistics/carriers/status",
            "post",
            post_logistics_carriers_status,
            "Carrier",
            "Carrier.status",
            "shipment:write",
            "medium",
            "dispatcher",
        ),
        (
            "/api/v1/logistics/rate-cards",
            "get",
            get_logistics_rate_cards,
            "RateCard",
            "RateCard.list",
            "shipment:read",
            "none",
            "none",
        ),
        (
            "/api/v1/logistics/rate-cards",
            "post",
            post_logistics_rate_cards,
            "RateCard",
            "RateCard.create",
            "shipment:create",
            "medium",
            "dispatcher",
        ),
        (
            "/api/v1/logistics/rate-cards/{id}",
            "patch",
            patch_logistics_rate_cards_by_id,
            "RateCard",
            "RateCard.update",
            "shipment:write",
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


def test_carrier_auth_csrf_permissions_and_not_found(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    admin = _make_user(engine, f"car-admin-{uuid4().hex[:8]}", roles=("owner_manager",))
    no_perm_name = f"car-noperm-{uuid4().hex[:8]}"
    _make_user(engine, no_perm_name, roles=("customer_service",))

    with TestClient(app) as client:
        # 1. 未登录 401
        assert client.get("/api/v1/logistics/carriers").status_code == 401
        assert client.post("/api/v1/logistics/carriers", json={"name": "DHL"}).status_code == 401
        assert (
            client.patch(
                f"/api/v1/logistics/carriers/{uuid4()}",
                json={"name": "DHL-2", "expectedVersion": 1},
            ).status_code
            == 401
        )
        missing_id = str(uuid4())
        assert (
            client.post(
                "/api/v1/logistics/carriers/status",
                json={
                    "ids": [missing_id],
                    "status": "inactive",
                    "versions": [{"id": missing_id, "expectedVersion": 1}],
                },
            ).status_code
            == 401
        )
        assert client.get("/api/v1/logistics/rate-cards").status_code == 401
        assert (
            client.post(
                "/api/v1/logistics/rate-cards",
                json={
                    "carrierId": missing_id,
                    "chargeBasis": "chargeable_weight",
                    "currency": "USD",
                    "zone": "US-WEST",
                    "bands": [{"minInclusive": 0, "unitPrice": "12.50"}],
                },
            ).status_code
            == 401
        )
        assert (
            client.patch(
                f"/api/v1/logistics/rate-cards/{missing_id}",
                json={"expectedVersion": 1, "zone": "US-EAST"},
            ).status_code
            == 401
        )

        # 2. Cookie 登录且无有效 CSRF -> 403 CSRF_INVALID
        csrf_no_perm = _login(client, no_perm_name)
        no_csrf_create = client.post("/api/v1/logistics/carriers", json={"name": "缺CSRF"})
        assert no_csrf_create.status_code == 403
        assert no_csrf_create.json()["code"] == "CSRF_INVALID"

        bad_csrf_rc = client.post(
            "/api/v1/logistics/rate-cards",
            headers={"X-CSRF-Token": "bad-csrf"},
            json={
                "carrierId": missing_id,
                "chargeBasis": "qty",
                "currency": "CNY",
                "zone": "CN-SZ",
                "bands": [{"minInclusive": 0, "unitPrice": "5.00"}],
            },
        )
        assert bad_csrf_rc.status_code == 403
        assert bad_csrf_rc.json()["code"] == "CSRF_INVALID"

        # 3. 带有效 CSRF 但无权限 -> 404
        assert client.get("/api/v1/logistics/carriers").status_code == 404
        assert client.get("/api/v1/logistics/rate-cards").status_code == 404
        assert (
            client.post(
                "/api/v1/logistics/carriers",
                headers={"X-CSRF-Token": csrf_no_perm},
                json={"name": "无权承运商"},
            ).status_code
            == 404
        )
        assert (
            client.patch(
                f"/api/v1/logistics/carriers/{missing_id}",
                headers={"X-CSRF-Token": csrf_no_perm},
                json={"name": "无权更新", "expectedVersion": 1},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/logistics/carriers/status",
                headers={"X-CSRF-Token": csrf_no_perm},
                json={
                    "ids": [missing_id],
                    "status": "inactive",
                    "versions": [{"id": missing_id, "expectedVersion": 1}],
                },
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/logistics/rate-cards",
                headers={"X-CSRF-Token": csrf_no_perm},
                json={
                    "carrierId": missing_id,
                    "chargeBasis": "qty",
                    "currency": "CNY",
                    "zone": "CN",
                    "bands": [{"minInclusive": 0, "unitPrice": "3.00"}],
                },
            ).status_code
            == 404
        )
        assert (
            client.patch(
                f"/api/v1/logistics/rate-cards/{missing_id}",
                headers={"X-CSRF-Token": csrf_no_perm},
                json={"expectedVersion": 1, "zone": "US"},
            ).status_code
            == 404
        )

        # 4. 有权用户操作不存在或非法 UUID 目标 -> 404
        client.cookies.clear()
        app.dependency_overrides[get_principal] = lambda: admin
        assert (
            client.patch(
                f"/api/v1/logistics/carriers/{uuid4()}",
                json={"name": "不存在", "expectedVersion": 1},
            ).status_code
            == 404
        )
        assert (
            client.patch(
                "/api/v1/logistics/carriers/not-a-uuid",
                json={"name": "非法UUID", "expectedVersion": 1},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/logistics/carriers/status",
                json={
                    "ids": [missing_id],
                    "status": "inactive",
                    "versions": [{"id": missing_id, "expectedVersion": 1}],
                },
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/logistics/rate-cards",
                json={
                    "carrierId": missing_id,
                    "chargeBasis": "qty",
                    "currency": "USD",
                    "zone": "US",
                    "bands": [{"minInclusive": 0, "unitPrice": "8.00"}],
                },
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/logistics/rate-cards",
                json={
                    "carrierId": "invalid-uuid",
                    "chargeBasis": "qty",
                    "currency": "USD",
                    "zone": "US",
                    "bands": [{"minInclusive": 0, "unitPrice": "8.00"}],
                },
            ).status_code
            == 404
        )
        assert (
            client.patch(
                f"/api/v1/logistics/rate-cards/{uuid4()}",
                json={"expectedVersion": 1, "zone": "EU"},
            ).status_code
            == 404
        )
        assert (
            client.patch(
                "/api/v1/logistics/rate-cards/invalid-uuid",
                json={"expectedVersion": 1, "zone": "EU"},
            ).status_code
            == 404
        )
    engine.dispose()


def test_carrier_and_rate_card_crud_validation_and_batch_rollback(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    admin = _make_user(engine, f"car-crud-{uuid4().hex[:8]}", roles=("owner_manager",))
    app.dependency_overrides[get_principal] = lambda: admin

    with TestClient(app) as client:
        # 1. 创建承运商与 extra="forbid"
        extra_car = client.post(
            "/api/v1/logistics/carriers",
            json={"name": "多余字段", "unexpected": True},
        )
        assert extra_car.status_code == 422
        assert extra_car.json()["code"] == "VALIDATION_ERROR"

        c1_res = client.post("/api/v1/logistics/carriers", json={"name": "  顺丰国际  "})
        assert c1_res.status_code == 201, c1_res.text
        c1 = c1_res.json()
        assert c1["name"] == "顺丰国际"
        assert c1["status"] == "active"
        assert c1["version"] == 1

        c2_res = client.post("/api/v1/logistics/carriers", json={"name": "UPS 全球"})
        assert c2_res.status_code == 201, c2_res.text
        c2 = c2_res.json()

        # 列表查询、搜索、排序
        listed_car = client.get("/api/v1/logistics/carriers?page=1&pageSize=1&q=顺丰&sort=-name")
        assert listed_car.status_code == 200
        assert listed_car.json()["total"] == 1
        assert listed_car.json()["items"][0]["id"] == c1["id"]

        # 修改承运商 & 版本冲突
        upd_car = client.patch(
            f"/api/v1/logistics/carriers/{c1['id']}",
            json={"expectedVersion": 1, "name": "顺丰跨境物流"},
        )
        assert upd_car.status_code == 200
        assert upd_car.json()["name"] == "顺丰跨境物流"
        assert upd_car.json()["version"] == 2

        conflict_car = client.patch(
            f"/api/v1/logistics/carriers/{c1['id']}",
            json={"expectedVersion": 1, "name": "旧版本冲突"},
        )
        assert conflict_car.status_code == 409
        assert conflict_car.json()["code"] == "CONFLICT_VERSION"

        # 批量改状态: ids 与 versions 不一致 -> 422
        mismatch_ids = client.post(
            "/api/v1/logistics/carriers/status",
            json={
                "ids": [c1["id"], c2["id"]],
                "status": "inactive",
                "versions": [{"id": c1["id"], "expectedVersion": 2}],
            },
        )
        assert mismatch_ids.status_code == 422
        assert mismatch_ids.json()["code"] == "VALIDATION_FAILED"

        # 批量改状态: 任意版本冲突整批回滚 409
        batch_conflict = client.post(
            "/api/v1/logistics/carriers/status",
            json={
                "ids": [c1["id"], c2["id"]],
                "status": "inactive",
                "versions": [
                    {"id": c1["id"], "expectedVersion": 2},
                    {"id": c2["id"], "expectedVersion": 99},
                ],
            },
        )
        assert batch_conflict.status_code == 409
        assert batch_conflict.json()["code"] == "CONFLICT_VERSION"
        with Session(engine) as fresh:
            row1 = fresh.get(Carrier, UUID(c1["id"]))
            assert row1 is not None and row1.status == "active" and row1.version == 2

        # 批量改状态成功
        batch_ok = client.post(
            "/api/v1/logistics/carriers/status",
            json={
                "ids": [c1["id"], c2["id"]],
                "status": "inactive",
                "versions": [
                    {"id": c1["id"], "expectedVersion": 2},
                    {"id": c2["id"], "expectedVersion": 1},
                ],
            },
        )
        assert batch_ok.status_code == 200, batch_ok.text
        assert batch_ok.json()["updated"] == 2

        # 2. 运价卡字段与区间校验
        # 浮点单价被 StrictStr 拒绝 422
        float_price = client.post(
            "/api/v1/logistics/rate-cards",
            json={
                "carrierId": c1["id"],
                "chargeBasis": "chargeable_weight",
                "currency": "USD",
                "zone": "US-WEST",
                "bands": [{"minInclusive": 0, "unitPrice": 12.5}],
            },
        )
        assert float_price.status_code == 422
        assert float_price.json()["code"] == "VALIDATION_ERROR"

        # extra="forbid"
        extra_rc = client.post(
            "/api/v1/logistics/rate-cards",
            json={
                "carrierId": c1["id"],
                "chargeBasis": "chargeable_weight",
                "currency": "USD",
                "zone": "US-WEST",
                "bands": [{"minInclusive": 0, "unitPrice": "12.5", "extra": 1}],
            },
        )
        assert extra_rc.status_code == 422
        assert extra_rc.json()["code"] == "VALIDATION_ERROR"

        invalid_bands_cases = [
            # 科学计数法
            [{"minInclusive": 0, "unitPrice": "1e2"}],
            # unitPrice <= 0
            [{"minInclusive": 0, "unitPrice": "0"}],
            [{"minInclusive": 0, "unitPrice": "-1.25"}],
            # 超 8 位小数
            [{"minInclusive": 0, "unitPrice": "1.123456789"}],
            # 非末尾段缺失 maxExclusive
            [
                {"minInclusive": 0, "unitPrice": "10.00"},
                {"minInclusive": 1000, "unitPrice": "8.00"},
            ],
            # maxExclusive <= minInclusive
            [{"minInclusive": 500, "maxExclusive": 500, "unitPrice": "10.00"}],
            [{"minInclusive": 500, "maxExclusive": 200, "unitPrice": "10.00"}],
            # 重叠区间
            [
                {"minInclusive": 0, "maxExclusive": 1000, "unitPrice": "10.00"},
                {"minInclusive": 800, "maxExclusive": 2000, "unitPrice": "8.00"},
            ],
            # 非升序
            [
                {"minInclusive": 1000, "maxExclusive": 2000, "unitPrice": "8.00"},
                {"minInclusive": 0, "maxExclusive": 500, "unitPrice": "10.00"},
            ],
        ]
        for bad_bands in invalid_bands_cases:
            bad_res = client.post(
                "/api/v1/logistics/rate-cards",
                json={
                    "carrierId": c1["id"],
                    "chargeBasis": "chargeable_weight",
                    "currency": "USD",
                    "zone": "US-WEST",
                    "bands": bad_bands,
                },
            )
            assert bad_res.status_code == 422, f"expected 422 for {bad_bands}, got {bad_res.text}"
            assert bad_res.json()["code"] == "VALIDATION_FAILED"

        # 正常创建运价卡 (支持 8 位小数 & 连续区间 & 末尾无上界)
        rc_res = client.post(
            "/api/v1/logistics/rate-cards",
            json={
                "carrierId": c1["id"],
                "chargeBasis": "chargeable_weight",
                "currency": "USD",
                "zone": "US-WEST",
                "bands": [
                    {"minInclusive": 0, "maxExclusive": 1000, "unitPrice": "0.05500001"},
                    {"minInclusive": 1000, "unitPrice": "0.045"},
                ],
            },
        )
        assert rc_res.status_code == 201, rc_res.text
        rc = rc_res.json()
        assert rc["version"] == 1
        assert rc["currency"] == "USD"
        assert len(rc["bands"]) == 2

        # 运价卡列表查询
        listed_rc = client.get(
            "/api/v1/logistics/rate-cards?page=1&pageSize=10&q=US-WEST&sort=zone"
        )
        assert listed_rc.status_code == 200
        assert listed_rc.json()["total"] == 1
        assert listed_rc.json()["items"][0]["id"] == rc["id"]

        # EMPTY_UPDATE 拒绝
        empty_rc_upd = client.patch(
            f"/api/v1/logistics/rate-cards/{rc['id']}",
            json={"expectedVersion": 1},
        )
        assert empty_rc_upd.status_code == 422
        assert empty_rc_upd.json()["code"] == "VALIDATION_FAILED"
        assert empty_rc_upd.json()["details"]["rule"] == "EMPTY_UPDATE"

        # 显式 null 更新必填字段拒绝
        null_rc_upd = client.patch(
            f"/api/v1/logistics/rate-cards/{rc['id']}",
            json={"expectedVersion": 1, "zone": None},
        )
        assert null_rc_upd.status_code == 422
        assert null_rc_upd.json()["code"] == "VALIDATION_FAILED"

        # 修改运价卡传入非法 bands 拒绝
        bad_rc_upd = client.patch(
            f"/api/v1/logistics/rate-cards/{rc['id']}",
            json={
                "expectedVersion": 1,
                "bands": [
                    {"minInclusive": 0, "maxExclusive": 500, "unitPrice": "1.0"},
                    {"minInclusive": 400, "unitPrice": "0.8"},
                ],
            },
        )
        assert bad_rc_upd.status_code == 422
        assert bad_rc_upd.json()["code"] == "VALIDATION_FAILED"

        # 正常修改运价卡
        rc_upd = client.patch(
            f"/api/v1/logistics/rate-cards/{rc['id']}",
            json={
                "expectedVersion": 1,
                "chargeBasis": "volume",
                "currency": "EUR",
                "zone": "EU-CENTRAL",
                "bands": [{"minInclusive": 0, "maxExclusive": 5000, "unitPrice": "1.25"}],
            },
        )
        assert rc_upd.status_code == 200, rc_upd.text
        assert rc_upd.json()["version"] == 2
        assert rc_upd.json()["chargeBasis"] == "volume"
        assert rc_upd.json()["currency"] == "EUR"
        assert rc_upd.json()["zone"] == "EU-CENTRAL"

        # 运价卡版本冲突 409
        rc_conflict = client.patch(
            f"/api/v1/logistics/rate-cards/{rc['id']}",
            json={"expectedVersion": 1, "zone": "EU-WEST"},
        )
        assert rc_conflict.status_code == 409
        assert rc_conflict.json()["code"] == "CONFLICT_VERSION"

    engine.dispose()


def test_carrier_unimplemented_scope_dimension_and_normal_config_access(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    admin = _make_user(engine, f"car-adm-{uuid4().hex[:8]}", roles=("owner_manager",))
    # 无未实现维度的物流专员 (虽然只有空仓库授权, 但法人级 config 主数据应允许)
    wh_worker = _make_user(
        engine,
        f"car-wh-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:create", "shipment:write"),
    )
    # 含未实现维度的采购员 -> 必须 403 SCOPE_DIMENSION_UNIMPLEMENTED
    purchaser = _make_user(
        engine,
        f"car-pur-{uuid4().hex[:8]}",
        roles=("purchaser",),
        permissions=("shipment:read", "shipment:create", "shipment:write"),
    )

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: admin
        carrier_id = client.post("/api/v1/logistics/carriers", json={"name": "FedEx"}).json()["id"]
        rc_id = client.post(
            "/api/v1/logistics/rate-cards",
            json={
                "carrierId": carrier_id,
                "chargeBasis": "qty",
                "currency": "USD",
                "zone": "US",
                "bands": [{"minInclusive": 0, "unitPrice": "2.50"}],
            },
        ).json()["id"]

        # 无未实现维度角色可正常访问
        app.dependency_overrides[get_principal] = lambda: wh_worker
        assert client.get("/api/v1/logistics/carriers").status_code == 200
        assert client.get("/api/v1/logistics/rate-cards").status_code == 200

        # 未实现维度在全部 7 个接口触发 403 SCOPE_DIMENSION_UNIMPLEMENTED
        app.dependency_overrides[get_principal] = lambda: purchaser
        for call in (
            lambda: client.get("/api/v1/logistics/carriers"),
            lambda: client.post("/api/v1/logistics/carriers", json={"name": "拒绝"}),
            lambda: client.patch(
                f"/api/v1/logistics/carriers/{carrier_id}",
                json={"expectedVersion": 1, "name": "拒绝"},
            ),
            lambda: client.post(
                "/api/v1/logistics/carriers/status",
                json={
                    "ids": [carrier_id],
                    "status": "inactive",
                    "versions": [{"id": carrier_id, "expectedVersion": 1}],
                },
            ),
            lambda: client.get("/api/v1/logistics/rate-cards"),
            lambda: client.post(
                "/api/v1/logistics/rate-cards",
                json={
                    "carrierId": carrier_id,
                    "chargeBasis": "qty",
                    "currency": "USD",
                    "zone": "US",
                    "bands": [{"minInclusive": 0, "unitPrice": "3.00"}],
                },
            ),
            lambda: client.patch(
                f"/api/v1/logistics/rate-cards/{rc_id}",
                json={"expectedVersion": 1, "zone": "EU"},
            ),
        ):
            resp = call()
            assert resp.status_code == 403
            assert resp.json()["code"] == "DATA_SCOPE_DENIED"
            assert resp.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"
    engine.dispose()


def test_carrier_idempotency_isolation_and_permission_revoke(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    user_a = _make_user(
        engine,
        f"car-idem-a-{uuid4().hex[:8]}",
        permissions=("shipment:read", "shipment:create", "shipment:write"),
    )
    user_b = _make_user(
        engine,
        f"car-idem-b-{uuid4().hex[:8]}",
        permissions=("shipment:read", "shipment:create", "shipment:write"),
    )
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        session.add(
            IamDataScopeRule(
                name="idem-all-carrier",
                entity="*",
                scope_type="all",
                values=[],
                updated_at=now,
            )
        )

    with TestClient(app) as client:
        # 1. A 新建承运商 + 回放 + 同键不同体冲突
        app.dependency_overrides[get_principal] = lambda: user_a
        c_first = client.post(
            "/api/v1/logistics/carriers",
            headers={"Idempotency-Key": "car-idem-1"},
            json={"name": "幂等物流"},
        )
        assert c_first.status_code == 201, c_first.text

        c_replay = client.post(
            "/api/v1/logistics/carriers",
            headers={"Idempotency-Key": "car-idem-1"},
            json={"name": "幂等物流"},
        )
        assert c_replay.status_code == 201
        assert c_replay.json() == c_first.json()

        c_mismatch = client.post(
            "/api/v1/logistics/carriers",
            headers={"Idempotency-Key": "car-idem-1"},
            json={"name": "另一名称"},
        )
        assert c_mismatch.status_code == 409
        assert c_mismatch.json()["code"] in {
            "IDEMPOTENCY_CONFLICT",
            "IDEMPOTENCY_REPLAY_MISMATCH",
        }

        # 2. B 用相同键独立执行, 不可见 A 的结果, 也不返 404
        app.dependency_overrides[get_principal] = lambda: user_b
        c_other = client.post(
            "/api/v1/logistics/carriers",
            headers={"Idempotency-Key": "car-idem-1"},
            json={"name": "幂等物流"},
        )
        assert c_other.status_code == 201
        assert c_other.json()["id"] != c_first.json()["id"]

        # 3. A 新建运价卡幂等 + 批量改状态幂等
        app.dependency_overrides[get_principal] = lambda: user_a
        rc_payload = {
            "carrierId": c_first.json()["id"],
            "chargeBasis": "actual_weight",
            "currency": "CNY",
            "zone": "CN-EAST",
            "bands": [{"minInclusive": 0, "unitPrice": "6.50"}],
        }
        rc_first = client.post(
            "/api/v1/logistics/rate-cards",
            headers={"Idempotency-Key": "rc-idem-1"},
            json=rc_payload,
        )
        assert rc_first.status_code == 201
        rc_replay = client.post(
            "/api/v1/logistics/rate-cards",
            headers={"Idempotency-Key": "rc-idem-1"},
            json=rc_payload,
        )
        assert rc_replay.status_code == 201
        assert rc_replay.json() == rc_first.json()

        st_payload = {
            "ids": [c_first.json()["id"]],
            "status": "inactive",
            "versions": [{"id": c_first.json()["id"], "expectedVersion": 1}],
        }
        st_first = client.post(
            "/api/v1/logistics/carriers/status",
            headers={"Idempotency-Key": "st-idem-1"},
            json=st_payload,
        )
        assert st_first.status_code == 200
        st_replay = client.post(
            "/api/v1/logistics/carriers/status",
            headers={"Idempotency-Key": "st-idem-1"},
            json=st_payload,
        )
        assert st_replay.status_code == 200
        assert st_replay.json() == st_first.json()

        # 4. 收回 A 权限后回放 -> 404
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
                "/api/v1/logistics/carriers",
                headers={"Idempotency-Key": "car-idem-1"},
                json={"name": "幂等物流"},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/logistics/rate-cards",
                headers={"Idempotency-Key": "rc-idem-1"},
                json=rc_payload,
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/logistics/carriers/status",
                headers={"Idempotency-Key": "st-idem-1"},
                json=st_payload,
            ).status_code
            == 404
        )
    engine.dispose()


def test_carrier_and_rate_card_agent_medium_undo_all_five_actions_and_audit(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    human = _make_user(
        engine,
        f"car-human-{uuid4().hex[:8]}",
        roles=("owner_manager",),
        permissions=("agent_suggestion:create", "agent_suggestion:read"),
    )
    agent = Principal(
        user_id=human.user_id,
        roles=human.roles,
        actor_type=ActorType.AGENT,
        agent_id="logi-agent",
        on_behalf_of=human.user_id,
        delegation_id="dlg-logi-1",
        channel="mcp",
    )

    with TestClient(app) as client:
        # 1. Agent 执行 Carrier.create (medium) 并验证撤销 -> 状态变为 inactive
        app.dependency_overrides[get_principal] = lambda: agent
        c_only_create = client.post(
            "/api/v1/logistics/carriers",
            headers={"Idempotency-Key": "ag-car-c0", "X-Request-ID": "req-ag-car-c0"},
            json={"name": "待撤新建承运商"},
        )
        assert c_only_create.status_code == 201, c_only_create.text
        c0_id = UUID(c_only_create.json()["id"])
        c0_undo_id = c_only_create.json()["undoId"]

        app.dependency_overrides[get_principal] = lambda: human
        summary1 = client.get("/api/v1/agent/daily-summary")
        assert summary1.status_code == 200
        assert summary1.json()["count"] == 1

        undo_c0 = client.post(f"/api/v1/agent/suggestions/{c0_undo_id}/undo")
        assert undo_c0.status_code == 200, undo_c0.text
        assert undo_c0.json()["undone"] is True
        with Session(engine) as fresh:
            row_c0 = fresh.get(Carrier, c0_id)
            assert row_c0 is not None and row_c0.status == "inactive" and row_c0.version == 2

        # 2. Agent 新建主承运商 c1, 执行 Carrier.update 并撤销 -> 名称还原
        app.dependency_overrides[get_principal] = lambda: agent
        c1 = client.post(
            "/api/v1/logistics/carriers",
            headers={"Idempotency-Key": "ag-car-c1", "X-Request-ID": "req-ag-car-c1"},
            json={"name": "原承运商名称"},
        ).json()
        c1_id = UUID(c1["id"])

        u1 = client.patch(
            f"/api/v1/logistics/carriers/{c1_id}",
            headers={"Idempotency-Key": "ag-car-u1", "X-Request-ID": "req-ag-car-u1"},
            json={"expectedVersion": 1, "name": "改后承运商名称"},
        )
        assert u1.status_code == 200, u1.text
        u1_undo_id = u1.json()["undoId"]

        app.dependency_overrides[get_principal] = lambda: human
        undo_u1 = client.post(f"/api/v1/agent/suggestions/{u1_undo_id}/undo")
        assert undo_u1.status_code == 200, undo_u1.text
        assert undo_u1.json()["undone"] is True
        with Session(engine) as fresh:
            row_c1 = fresh.get(Carrier, c1_id)
            assert row_c1 is not None
            assert row_c1.name == "原承运商名称"
            assert row_c1.version == 3

        # 3. Agent 执行 Carrier.status 并撤销 -> 状态恢复 active
        app.dependency_overrides[get_principal] = lambda: agent
        st1 = client.post(
            "/api/v1/logistics/carriers/status",
            headers={"Idempotency-Key": "ag-car-s1", "X-Request-ID": "req-ag-car-s1"},
            json={
                "ids": [str(c1_id)],
                "status": "inactive",
                "versions": [{"id": str(c1_id), "expectedVersion": 3}],
            },
        )
        assert st1.status_code == 200, st1.text
        st1_undo_id = st1.json()["items"][0]["undoId"]

        app.dependency_overrides[get_principal] = lambda: human
        undo_st1 = client.post(f"/api/v1/agent/suggestions/{st1_undo_id}/undo")
        assert undo_st1.status_code == 200, undo_st1.text
        assert undo_st1.json()["undone"] is True
        with Session(engine) as fresh:
            row_c1 = fresh.get(Carrier, c1_id)
            assert row_c1 is not None and row_c1.status == "active" and row_c1.version == 5

        # 4. Agent 执行 RateCard.create 并撤销 -> 数据库记录删除
        app.dependency_overrides[get_principal] = lambda: agent
        rc_only_create = client.post(
            "/api/v1/logistics/rate-cards",
            headers={"Idempotency-Key": "ag-rc-c0", "X-Request-ID": "req-ag-rc-c0"},
            json={
                "carrierId": str(c1_id),
                "chargeBasis": "qty",
                "currency": "USD",
                "zone": "US-TEMP",
                "bands": [{"minInclusive": 0, "unitPrice": "3.20"}],
            },
        )
        assert rc_only_create.status_code == 201, rc_only_create.text
        rc0_id = UUID(rc_only_create.json()["id"])
        rc0_undo_id = rc_only_create.json()["undoId"]

        app.dependency_overrides[get_principal] = lambda: human
        undo_rc0 = client.post(f"/api/v1/agent/suggestions/{rc0_undo_id}/undo")
        assert undo_rc0.status_code == 200, undo_rc0.text
        assert undo_rc0.json()["undone"] is True
        with Session(engine) as fresh:
            assert fresh.get(RateCard, rc0_id) is None

        # 5. Agent 新建主运价卡 rc1, 执行 RateCard.update 并撤销 -> 所有字段与 bands 还原
        app.dependency_overrides[get_principal] = lambda: agent
        orig_bands = [
            {"minInclusive": 0, "maxExclusive": 1000, "unitPrice": "10.00"},
            {"minInclusive": 1000, "unitPrice": "8.50"},
        ]
        rc1 = client.post(
            "/api/v1/logistics/rate-cards",
            headers={"Idempotency-Key": "ag-rc-c1", "X-Request-ID": "req-ag-rc-c1"},
            json={
                "carrierId": str(c1_id),
                "chargeBasis": "chargeable_weight",
                "currency": "CNY",
                "zone": "CN-ORIG",
                "bands": orig_bands,
            },
        ).json()
        rc1_id = UUID(rc1["id"])

        rc_u1 = client.patch(
            f"/api/v1/logistics/rate-cards/{rc1_id}",
            headers={"Idempotency-Key": "ag-rc-u1", "X-Request-ID": "req-ag-rc-u1"},
            json={
                "expectedVersion": 1,
                "chargeBasis": "volume",
                "currency": "EUR",
                "zone": "EU-NEW",
                "bands": [{"minInclusive": 0, "unitPrice": "99.99"}],
            },
        )
        assert rc_u1.status_code == 200, rc_u1.text
        rc_u1_undo_id = rc_u1.json()["undoId"]

        app.dependency_overrides[get_principal] = lambda: human
        summary_all = client.get("/api/v1/agent/daily-summary")
        assert summary_all.status_code == 200
        assert summary_all.json()["count"] == 7

        undo_rc_u1 = client.post(f"/api/v1/agent/suggestions/{rc_u1_undo_id}/undo")
        assert undo_rc_u1.status_code == 200, undo_rc_u1.text
        assert undo_rc_u1.json()["undone"] is True
        with Session(engine) as fresh:
            row_rc1 = fresh.get(RateCard, rc1_id)
            assert row_rc1 is not None
            assert row_rc1.charge_basis == "chargeable_weight"
            assert row_rc1.currency == "CNY"
            assert row_rc1.zone == "CN-ORIG"
            assert row_rc1.bands_json == orig_bands
            assert row_rc1.version == 3

    # 请求结束后全新 Session 验证 AuditLog (actor_type, on_behalf_of, request_id)
    with Session(engine) as fresh:
        audits = list(
            fresh.scalars(
                select(AuditLog).where(
                    AuditLog.action.in_(
                        (
                            "Carrier.create",
                            "Carrier.update",
                            "Carrier.status",
                            "RateCard.create",
                            "RateCard.update",
                        )
                    )
                )
            )
        )
        assert len(audits) == 7
        request_ids = {item.request_id for item in audits}
        assert request_ids == {
            "req-ag-car-c0",
            "req-ag-car-c1",
            "req-ag-car-u1",
            "req-ag-car-s1",
            "req-ag-rc-c0",
            "req-ag-rc-c1",
            "req-ag-rc-u1",
        }
        for audit in audits:
            assert audit.actor_type == "agent"
            assert audit.on_behalf_of == str(human.user_id)
    engine.dispose()
