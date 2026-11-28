"""P2-01-freight 运费核对 2 接口、高风险审批、双仓范围、外部账单投射隔离与幂等测试。"""

from __future__ import annotations

from dataclasses import replace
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
from crosserp.api.routers.logi_freight import (
    get_logistics_fee_checks,
    post_logistics_fee_checks_by_id_submit,
)
from crosserp.catalog import ingest_project
from crosserp.core.money import to_amount_minor
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentUndo,
    Approval,
    AuditLog,
    Carrier,
    CleansingIssue,
    EntityEvent,
    EntityVersion,
    FreightCheck,
    IamDataScopeRule,
    IamPermissionOverride,
    ImportBatch,
    IngestProjection,
    MappingRule,
    RateCard,
    RawRow,
    Shipment,
    ShipmentLine,
    UserRole,
    UserWarehouseGrant,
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
    warehouse_ids: list[UUID] | None = None,
) -> Principal:
    now = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    with Session(engine, expire_on_commit=False) as session, session.begin():
        user = create_user(session, username=username, password="Freight-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="freight api test",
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
                        granted_by=user.id,
                        granted_at=now,
                    )
                )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _login(client: TestClient, username: str, password: str = "Freight-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def _switch_principal(client: TestClient, monkeypatch: Any, principal: Principal) -> None:
    client.cookies.clear()
    client.app.dependency_overrides[get_principal] = lambda: principal
    monkeypatch.setattr(
        "crosserp.api.routers._platform_common.get_principal", lambda _req: principal
    )


def _seed_freight_env(engine: Any) -> dict[str, Any]:
    now = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    wh_origin = Warehouse(
        id=uuid4(),
        name="深圳头程发出仓",
        kind="domestic",
        country="CN",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    wh_dest = Warehouse(
        id=uuid4(),
        name="美西FBA目的仓",
        kind="FBA",
        country="US",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    wh_other = Warehouse(
        id=uuid4(),
        name="欧洲海外仓",
        kind="overseas",
        country="DE",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    carrier = Carrier(
        id=uuid4(),
        name="中远海运",
        status="active",
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    rate_card_us_cny = RateCard(
        id=uuid4(),
        carrier_id=carrier.id,
        charge_basis="qty",
        currency="CNY",
        zone="US",
        bands_json=[
            {"minInclusive": 0, "maxExclusive": 10, "unitPrice": "15.00"},
            {"minInclusive": 10, "unitPrice": "12.50"},
        ],
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    ship_in_matched = Shipment(
        id=uuid4(),
        carrier_id=carrier.id,
        origin_warehouse_id=wh_origin.id,
        destination_warehouse_id=wh_dest.id,
        status="planned",
        eta=None,
        last_tracking_at=None,
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    ship_in_diff = Shipment(
        id=uuid4(),
        carrier_id=carrier.id,
        origin_warehouse_id=wh_origin.id,
        destination_warehouse_id=wh_dest.id,
        status="in_transit",
        eta=None,
        last_tracking_at=None,
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    ship_in_nobill = Shipment(
        id=uuid4(),
        carrier_id=carrier.id,
        origin_warehouse_id=wh_origin.id,
        destination_warehouse_id=wh_dest.id,
        status="planned",
        eta=None,
        last_tracking_at=None,
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    ship_oob_dest = Shipment(
        id=uuid4(),
        carrier_id=carrier.id,
        origin_warehouse_id=wh_origin.id,
        destination_warehouse_id=wh_other.id,
        status="planned",
        eta=None,
        last_tracking_at=None,
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    ship_oob_origin = Shipment(
        id=uuid4(),
        carrier_id=carrier.id,
        origin_warehouse_id=wh_other.id,
        destination_warehouse_id=wh_dest.id,
        status="planned",
        eta=None,
        last_tracking_at=None,
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    ship_no_rate = Shipment(
        id=uuid4(),
        carrier_id=carrier.id,
        origin_warehouse_id=wh_origin.id,
        destination_warehouse_id=wh_other.id,
        status="planned",
        eta=None,
        last_tracking_at=None,
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )

    fc_matched = FreightCheck(
        id=uuid4(),
        shipment_id=ship_in_matched.id,
        expected_amount=Decimal("100.0000"),
        expected_currency="CNY",
        billed_amount=Decimal("100.0000"),
        billed_currency="CNY",
        status="open",
        resolution_note=None,
        provenance_json={"actionId": "Shipment.charges"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    fc_diff = FreightCheck(
        id=uuid4(),
        shipment_id=ship_in_diff.id,
        expected_amount=Decimal("200.0000"),
        expected_currency="CNY",
        billed_amount=Decimal("250.0000"),
        billed_currency="CNY",
        status="open",
        resolution_note=None,
        provenance_json={"actionId": "Shipment.charges"},
        version=1,
        created_at=datetime(2026, 11, 20, 10, 0, tzinfo=UTC),
        updated_at=datetime(2026, 11, 20, 10, 0, tzinfo=UTC),
    )
    fc_oob_dest = FreightCheck(
        id=uuid4(),
        shipment_id=ship_oob_dest.id,
        expected_amount=Decimal("300.0000"),
        expected_currency="CNY",
        billed_amount=Decimal("300.0000"),
        billed_currency="CNY",
        status="open",
        resolution_note=None,
        provenance_json={"actionId": "Shipment.charges"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    fc_oob_origin = FreightCheck(
        id=uuid4(),
        shipment_id=ship_oob_origin.id,
        expected_amount=Decimal("400.0000"),
        expected_currency="CNY",
        billed_amount=Decimal("400.0000"),
        billed_currency="CNY",
        status="open",
        resolution_note=None,
        provenance_json={"actionId": "Shipment.charges"},
        version=1,
        created_at=now,
        updated_at=now,
    )

    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add_all([wh_origin, wh_dest, wh_other, carrier])
        session.flush()
        session.add_all(
            [
                rate_card_us_cny,
                ship_in_matched,
                ship_in_diff,
                ship_in_nobill,
                ship_oob_dest,
                ship_oob_origin,
                ship_no_rate,
            ]
        )
        session.flush()
        session.add_all(
            [
                ShipmentLine(
                    id=uuid4(),
                    shipment_id=ship_in_nobill.id,
                    line_no=1,
                    internal_sku="SKU-FRT-01",
                    batch_id=None,
                    qty=10,
                    move_amount_minor=None,
                ),
                fc_matched,
                fc_diff,
                fc_oob_dest,
                fc_oob_origin,
            ]
        )

    return {
        "wh_origin": wh_origin.id,
        "wh_dest": wh_dest.id,
        "wh_other": wh_other.id,
        "carrier_id": carrier.id,
        "ship_in_matched": ship_in_matched.id,
        "ship_in_diff": ship_in_diff.id,
        "ship_in_nobill": ship_in_nobill.id,
        "ship_oob_dest": ship_oob_dest.id,
        "ship_oob_origin": ship_oob_origin.id,
        "ship_no_rate": ship_no_rate.id,
        "fc_matched": fc_matched.id,
        "fc_diff": fc_diff.id,
        "fc_oob_dest": fc_oob_dest.id,
        "fc_oob_origin": fc_oob_origin.id,
    }


def test_freight_openapi_contract_alignment() -> None:
    spec_path = Path("docs/design/08/openapi-draft.yaml")
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    paths = spec["paths"]

    checks = [
        (
            "get",
            "/api/v1/logistics/fee-checks",
            get_logistics_fee_checks,
            "FreightCheck.list",
            "none",
        ),
        (
            "post",
            "/api/v1/logistics/fee-checks/{id}/submit",
            post_logistics_fee_checks_by_id_submit,
            "FreightCheck.submit",
            "dispatcher",
        ),
    ]
    for method, path, endpoint_fn, expected_action, expected_idem in checks:
        draft_meta = paths[path][method]["x-crosserp"]
        actual = ENDPOINT_METADATA[endpoint_fn]
        assert actual.entity == draft_meta["entity"] == "FreightCheck"
        assert actual.action == draft_meta["action"] == expected_action
        assert actual.permission == draft_meta["permission"]
        assert actual.risk_tier == draft_meta["riskTier"]
        assert actual.idempotency == expected_idem


def test_freight_auth_csrf_permissions_validation_and_dual_scope(
    api_database: str, monkeypatch: Any
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_freight_env(engine)

    no_perm = _make_user(
        engine,
        f"frt-noperm-{uuid4().hex[:8]}",
        roles=("viewer",),
        warehouse_ids=[seeded["wh_origin"], seeded["wh_dest"]],
    )
    scoped_rw = _make_user(
        engine,
        f"frt-rw-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:write"),
        warehouse_ids=[seeded["wh_origin"], seeded["wh_dest"]],
    )
    only_origin = _make_user(
        engine,
        f"frt-orig-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:write"),
        warehouse_ids=[seeded["wh_origin"]],
    )
    empty_wh = _make_user(
        engine,
        f"frt-empty-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:write"),
        warehouse_ids=[],
    )

    with TestClient(app) as client:
        # 1. 未登录 401
        assert client.get("/api/v1/logistics/fee-checks").status_code == 401
        assert (
            client.post(
                f"/api/v1/logistics/fee-checks/{seeded['fc_matched']}/submit",
                json={"expectedVersion": 1},
            ).status_code
            == 401
        )

        # 2. Cookie 登录缺 CSRF -> 403
        csrf_user = f"frt-csrf-{uuid4().hex[:8]}"
        _make_user(
            engine,
            csrf_user,
            roles=("warehouse_logistics",),
            permissions=("shipment:read", "shipment:write"),
            warehouse_ids=[seeded["wh_origin"], seeded["wh_dest"]],
        )
        csrf = _login(client, csrf_user)
        no_csrf = client.post(
            f"/api/v1/logistics/fee-checks/{seeded['fc_matched']}/submit",
            json={"expectedVersion": 1},
        )
        assert no_csrf.status_code == 403
        assert no_csrf.json()["code"] == "CSRF_INVALID"
        assert csrf

        # 3. 无权用户 404
        _switch_principal(client, monkeypatch, no_perm)
        assert client.get("/api/v1/logistics/fee-checks").status_code == 404
        assert (
            client.post(
                f"/api/v1/logistics/fee-checks/{seeded['fc_matched']}/submit",
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )

        # 4. 有权双仓用户: 列表仅返回双仓均在范围内的核对单, 缺一仓不可见
        _switch_principal(client, monkeypatch, scoped_rw)
        list_resp = client.get("/api/v1/logistics/fee-checks?sort=-createdAt")
        assert list_resp.status_code == 200, list_resp.text
        items = list_resp.json()["items"]
        returned_ids = {item["id"] for item in items}
        assert returned_ids == {str(seeded["fc_matched"]), str(seeded["fc_diff"])}
        assert list_resp.json()["total"] == 2
        first = items[0]
        assert set(first.keys()) == {
            "id",
            "shipmentId",
            "expected",
            "billed",
            "status",
            "resolutionNote",
            "version",
            "createdAt",
            "updatedAt",
        }
        assert type(first["expected"]["amountMinor"]) is int
        assert type(first["billed"]["amountMinor"]) is int

        # q 筛选与非法 sort
        q_resp = client.get(f"/api/v1/logistics/fee-checks?q={seeded['ship_in_diff']}")
        assert q_resp.status_code == 200
        assert [item["id"] for item in q_resp.json()["items"]] == [str(seeded["fc_diff"])]
        assert client.get("/api/v1/logistics/fee-checks?sort=badField").status_code == 422

        # 不存在/无效 UUID -> 404; extra="forbid" -> 422
        assert (
            client.post(
                "/api/v1/logistics/fee-checks/not-a-uuid/submit",
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/logistics/fee-checks/{uuid4()}/submit",
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/logistics/fee-checks/{seeded['fc_matched']}/submit",
                json={"expectedVersion": 1, "extraField": "nope"},
            ).status_code
            == 422
        )

        # 范围外单据提交 -> 403 DATA_SCOPE_DENIED (缺目的仓 & 缺发出仓)
        for oob_id in (seeded["fc_oob_dest"], seeded["fc_oob_origin"]):
            oob_resp = client.post(
                f"/api/v1/logistics/fee-checks/{oob_id}/submit",
                json={"expectedVersion": 1},
            )
            assert oob_resp.status_code == 403
            assert oob_resp.json()["code"] == "DATA_SCOPE_DENIED"

        # 5. 仅单仓 / 空仓用户
        _switch_principal(client, monkeypatch, only_origin)
        assert client.get("/api/v1/logistics/fee-checks").json()["items"] == []
        assert (
            client.post(
                f"/api/v1/logistics/fee-checks/{seeded['fc_matched']}/submit",
                json={"expectedVersion": 1},
            ).status_code
            == 403
        )

        _switch_principal(client, monkeypatch, empty_wh)
        empty_list = client.get("/api/v1/logistics/fee-checks")
        assert empty_list.status_code == 200
        assert empty_list.json() == {"items": [], "page": 1, "pageSize": 20, "total": 0}
        empty_submit = client.post(
            f"/api/v1/logistics/fee-checks/{seeded['fc_matched']}/submit",
            json={"expectedVersion": 1},
        )
        assert empty_submit.status_code == 403
        assert empty_submit.json()["code"] == "DATA_SCOPE_DENIED"

        # 6. 未实现范围维度 -> 403 SCOPE_DIMENSION_UNIMPLEMENTED
        with Session(engine, expire_on_commit=False) as session, session.begin():
            session.add(
                IamDataScopeRule(
                    name="frt-unimpl-po",
                    entity="FreightCheck",
                    scope_type="purchaseOrder",
                    values=[],
                    updated_by=scoped_rw.user_id,
                    updated_at=datetime.now(UTC),
                )
            )
        _switch_principal(client, monkeypatch, scoped_rw)
        unimpl_list = client.get("/api/v1/logistics/fee-checks")
        assert unimpl_list.status_code == 403
        assert unimpl_list.json()["code"] == "DATA_SCOPE_DENIED"
        assert unimpl_list.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

        unimpl_submit = client.post(
            f"/api/v1/logistics/fee-checks/{seeded['fc_matched']}/submit",
            headers={"Idempotency-Key": "unimpl-key-1"},
            json={"expectedVersion": 1},
        )
        assert unimpl_submit.status_code == 403
        assert unimpl_submit.json()["code"] == "DATA_SCOPE_DENIED"
        assert unimpl_submit.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

    engine.dispose()


def test_freight_submit_high_risk_approval_and_shipment_charges_baseline(
    api_database: str, monkeypatch: Any
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_freight_env(engine)

    initiator = _make_user(
        engine,
        f"frt-init-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:write"),
        warehouse_ids=[seeded["wh_origin"], seeded["wh_dest"]],
    )
    approver = _make_user(
        engine,
        f"frt-app-{uuid4().hex[:8]}",
        roles=("finance",),
        permissions=("approval:decide",),
    )
    agent = Principal(
        user_id=initiator.user_id,
        roles=initiator.roles,
        actor_type=ActorType.AGENT,
        agent_id="freight-agent",
        on_behalf_of=initiator.user_id,
        channel="mcp",
        run_id="run-frt-1",
    )

    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add(
            WorkflowRule(
                approval_type="freightcheck",
                version=1,
                steps_json=[{"kind": "role", "role": "finance"}],
                enabled=True,
                updated_by=initiator.user_id,
                updated_at=datetime.now(UTC),
            )
        )

    with TestClient(app) as client:
        # 1. AI 提交金额相等的核对单 -> 审批前保持 open 且 version=1 不变
        _switch_principal(client, monkeypatch, agent)
        sub_matched = client.post(
            f"/api/v1/logistics/fee-checks/{seeded['fc_matched']}/submit",
            headers={"Idempotency-Key": "frt-sub-m-1", "X-Request-ID": "req-frt-sub-m"},
            json={"expectedVersion": 1, "reason": "  对账一致  "},
        )
        assert sub_matched.status_code == 200, sub_matched.text
        body_m = sub_matched.json()
        assert body_m["applied"] is False
        assert body_m["version"] == 1
        app_m_id = body_m["approvalId"]

        with Session(engine) as fresh:
            fc_row = fresh.get(FreightCheck, seeded["fc_matched"])
            assert fc_row is not None
            assert fc_row.status == "open"
            assert fc_row.version == 1

        # 审批通过 -> 自动判定为 matched, version=2, resolutionNote="对账一致"
        _switch_principal(client, monkeypatch, approver)
        dec_m = client.post(
            f"/api/v1/approvals/{app_m_id}/decide",
            json={"decision": "approve", "comment": "核对通过"},
        )
        assert dec_m.status_code == 200, dec_m.text

        with Session(engine) as fresh:
            fc_row = fresh.get(FreightCheck, seeded["fc_matched"])
            assert fc_row is not None
            assert fc_row.status == "matched"
            assert fc_row.version == 2
            assert fc_row.resolution_note == "对账一致"
            ev = fresh.scalar(
                select(EntityEvent).where(
                    EntityEvent.entity_type == "FreightCheck",
                    EntityEvent.entity_id == str(seeded["fc_matched"]),
                    EntityEvent.event_type == "freight_check.submitted",
                )
            )
            assert ev is not None

        # 已 matched 再次提交 -> 409 ILLEGAL_TRANSITION; 版本冲突 -> 409 CONFLICT_VERSION
        _switch_principal(client, monkeypatch, initiator)
        again = client.post(
            f"/api/v1/logistics/fee-checks/{seeded['fc_matched']}/submit",
            headers={"Idempotency-Key": "frt-sub-again"},
            json={"expectedVersion": 2},
        )
        assert again.status_code == 409
        assert again.json()["code"] == "ILLEGAL_TRANSITION"

        stale = client.post(
            f"/api/v1/logistics/fee-checks/{seeded['fc_diff']}/submit",
            headers={"Idempotency-Key": "frt-sub-stale"},
            json={"expectedVersion": 99},
        )
        assert stale.status_code == 409
        assert stale.json()["code"] == "CONFLICT_VERSION"

        # 2. 真人提交金额不等的核对单 -> 审批前仍保持 open, 批准后自动变为 disputed
        sub_diff = client.post(
            f"/api/v1/logistics/fee-checks/{seeded['fc_diff']}/submit",
            headers={"Idempotency-Key": "frt-sub-d-1"},
            json={"expectedVersion": 1, "comment": "  账单超重附加费  "},
        )
        assert sub_diff.status_code == 200, sub_diff.text
        assert sub_diff.json()["applied"] is False
        app_d_id = sub_diff.json()["approvalId"]

        _switch_principal(client, monkeypatch, approver)
        dec_d = client.post(
            f"/api/v1/approvals/{app_d_id}/decide",
            json={"decision": "approve"},
        )
        assert dec_d.status_code == 200, dec_d.text
        with Session(engine) as fresh:
            fc_diff_row = fresh.get(FreightCheck, seeded["fc_diff"])
            assert fc_diff_row is not None
            assert fc_diff_row.status == "disputed"
            assert fc_diff_row.version == 2
            assert fc_diff_row.resolution_note == "账单超重附加费"

        # 3. 由 Shipment.charges 直接创建的 FreightCheck (缺 EntityVersion) 首调 submit 不受阻断
        #    无审批规则时真人直通生效, 且显式传 result="disputed" 覆盖自动 matched 判定
        with Session(engine, expire_on_commit=False) as session, session.begin():
            for rule in session.scalars(
                select(WorkflowRule).where(WorkflowRule.approval_type == "freightcheck")
            ):
                rule.enabled = False

        _switch_principal(client, monkeypatch, initiator)
        chg_resp = client.post(
            f"/api/v1/logistics/shipments/{seeded['ship_in_nobill']}/charges",
            headers={"Idempotency-Key": "frt-ship-chg-1"},
            json={
                "expectedVersion": 1,
                "charges": [
                    {"chargeType": "freight", "amount": {"amountMinor": 1250000, "currency": "CNY"}}
                ],
            },
        )
        assert chg_resp.status_code == 200, chg_resp.text
        with Session(engine) as fresh:
            created_fc = fresh.scalar(
                select(FreightCheck).where(FreightCheck.shipment_id == seeded["ship_in_nobill"])
            )
            assert created_fc is not None
            created_fc_id = created_fc.id
            assert (
                fresh.scalar(
                    select(EntityVersion).where(
                        EntityVersion.entity_type == "FreightCheck",
                        EntityVersion.entity_id == str(created_fc_id),
                    )
                )
                is None
            )

        sub_created = client.post(
            f"/api/v1/logistics/fee-checks/{created_fc_id}/submit",
            headers={"Idempotency-Key": "frt-sub-explicit-dispute"},
            json={"expectedVersion": 1, "result": "disputed", "reason": "人工复核有异议"},
        )
        assert sub_created.status_code == 200, sub_created.text
        assert sub_created.json()["applied"] is True
        assert sub_created.json()["status"] == "disputed"
        assert sub_created.json()["version"] == 2

    engine.dispose()


def test_freight_billed_ingest_projection_quarantine_scope_and_undo(
    api_database: str, monkeypatch: Any
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_freight_env(engine)

    human = _make_user(
        engine,
        f"frt-proj-h-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=(
            "integration:import",
            "shipment:read",
            "shipment:write",
            "agent_suggestion:create",
        ),
        warehouse_ids=[seeded["wh_origin"], seeded["wh_dest"]],
    )
    agent = Principal(
        user_id=human.user_id,
        roles=human.roles,
        actor_type=ActorType.AGENT,
        agent_id="freight-ingest-agent",
        on_behalf_of=human.user_id,
        channel="mcp",
        run_id="run-frt-proj",
    )
    assert human.user_id is not None

    with Session(engine, expire_on_commit=False) as session, session.begin():
        now = datetime.now(UTC)
        session.add(
            MappingRule(
                id=uuid4(),
                rule_key="freight_bill",
                rule_version="v-freight-1",
                kind="freight_bill",
                body_json={
                    "projection": {"entity": "FreightCheck", "action": "FreightCheck.billed"}
                },
                status="active",
                verified=True,
                created_at=now,
            )
        )

    assert ("FreightCheck", "IngestBatch.project") in ingest_project._ACTION_DEFINITIONS
    assert ("FreightCheck", "FreightCheck.billed") in ingest_project._ACTION_DEFINITIONS

    def _create_bill_batch(rows_payload: list[dict[str, Any]], creator_id: UUID) -> UUID:
        now = datetime.now(UTC)
        with Session(engine, expire_on_commit=False) as session, session.begin():
            batch = ImportBatch(
                id=uuid4(),
                connector_id="freight_bill",
                connector_version="v1",
                file_name="freight_bill.json",
                file_sha256=uuid4().hex + uuid4().hex,
                imported_at=now,
                row_count=len(rows_payload),
                status="cleansed",
                error_count=0,
                source="file",
                kind="freight_bill",
                mapping_rule_version="v-freight-1",
                counts_json={},
                landed_count=len(rows_payload),
                valid_count=len(rows_payload),
                created_by=creator_id,
                received_at=now,
            )
            session.add(batch)
            session.flush()
            for idx, payload_json in enumerate(rows_payload, start=1):
                session.add(
                    RawRow(
                        batch_id=batch.id,
                        row_no=idx,
                        payload_json=payload_json,
                        received_at=now,
                    )
                )
            return batch.id

    with TestClient(app) as client:
        # 1. 混合批次: 第1行未知 shipmentId, 第2行无效 UUID shipmentId,
        #    第3行更新已有 FreightCheck, 第4行匹配尚无 FreightCheck 的运单(按运价卡算 expected)
        unknown_ship_id = str(uuid4())
        mixed_batch = _create_bill_batch(
            [
                {
                    "shipmentId": unknown_ship_id,
                    "billed": {"amountMinor": 880000, "currency": "CNY"},
                },
                {
                    "shipmentId": "not-a-valid-uuid",
                    "billed": {"amountMinor": 990000, "currency": "CNY"},
                },
                {
                    "shipmentId": str(seeded["ship_in_diff"]),
                    "billed": {"amountMinor": 2100000, "currency": "CNY"},
                },
                {
                    "shipmentId": str(seeded["ship_in_nobill"]),
                    "billed": {"amountMinor": 1300000, "currency": "CNY"},
                },
            ],
            human.user_id,
        )

        with Session(engine) as fresh:
            shipment_count_before = fresh.scalar(select(func.count()).select_from(Shipment))

        _switch_principal(client, monkeypatch, agent)
        proj_resp = client.post(
            f"/api/v1/ingest/batches/{mixed_batch}/project",
            headers={"Idempotency-Key": "frt-proj-mixed-1", "X-Request-ID": "req-frt-proj-1"},
        )
        assert proj_resp.status_code == 200, proj_resp.text
        proj_body = proj_resp.json()
        assert proj_body["projected"] == 2
        assert len(proj_body["items"]) == 2
        undo_update_id = proj_body["items"][0]["result"]["undoId"]
        undo_create_id = proj_body["items"][1]["result"]["undoId"]

        with Session(engine) as fresh:
            # 未知运单绝不新建 Shipment
            assert fresh.scalar(select(func.count()).select_from(Shipment)) == shipment_count_before
            batch_row = fresh.get(ImportBatch, mixed_batch)
            assert batch_row is not None
            assert batch_row.quarantined_count == 2
            assert batch_row.projected_count == 2
            assert batch_row.counts_json["quarantined"] == 2
            assert batch_row.counts_json["projected"] == 2

            issues = list(
                fresh.scalars(
                    select(CleansingIssue)
                    .where(CleansingIssue.batch_id == mixed_batch)
                    .order_by(CleansingIssue.row_no.asc())
                )
            )
            assert len(issues) == 2
            for issue in issues:
                assert issue.status == "open"
                assert issue.kind == "unmatched_shipment"
                assert issue.field == "shipmentId"
                assert issue.money_impact is True

            # 第3行更新已有 FreightCheck
            fc_updated = fresh.get(FreightCheck, seeded["fc_diff"])
            assert fc_updated is not None
            assert to_amount_minor(fc_updated.billed_amount) == 2_100_000
            assert fc_updated.billed_currency == "CNY"
            assert fc_updated.version == 2

            # 第4行新建 FreightCheck 且按 RateCard 计算 expected = 10 * 12.50 * 10000 = 1_250_000
            fc_created = fresh.scalar(
                select(FreightCheck).where(FreightCheck.shipment_id == seeded["ship_in_nobill"])
            )
            assert fc_created is not None
            assert to_amount_minor(fc_created.expected_amount) == 1_250_000
            assert fc_created.expected_currency == "CNY"
            assert to_amount_minor(fc_created.billed_amount) == 1_300_000
            assert fc_created.billed_currency == "CNY"
            assert fc_created.status == "open"
            assert fc_created.version == 1
            created_fc_id = fc_created.id

            # IngestProjection 与 EntityVersion 锚定 FreightCheck.id
            proj_rows = list(
                fresh.scalars(
                    select(IngestProjection).where(IngestProjection.batch_id == mixed_batch)
                )
            )
            assert {r.entity_id for r in proj_rows} == {str(seeded["fc_diff"]), str(created_fc_id)}

        # 2. 撤销测试:
        #    (a) 双仓外用户撤销 -> 403 DATA_SCOPE_DENIED
        oob_human = _make_user(
            engine,
            f"frt-undo-oob-{uuid4().hex[:8]}",
            roles=("warehouse_logistics",),
            permissions=("integration:import", "shipment:write", "agent_suggestion:create"),
            warehouse_ids=[seeded["wh_origin"]],
        )
        _switch_principal(client, monkeypatch, oob_human)
        undo_oob = client.post(
            f"/api/v1/agent/suggestions/{undo_update_id}/undo",
            headers={"Idempotency-Key": "frt-undo-oob-1"},
        )
        assert undo_oob.status_code == 403
        assert undo_oob.json()["code"] == "DATA_SCOPE_DENIED"

        #    (b) 合法双仓用户撤销更新 -> 还原旧账单金额/币种并推进版本
        _switch_principal(client, monkeypatch, human)
        undo_upd = client.post(
            f"/api/v1/agent/suggestions/{undo_update_id}/undo",
            headers={"Idempotency-Key": "frt-undo-upd-1"},
        )
        assert undo_upd.status_code == 200, undo_upd.text
        assert undo_upd.json()["undone"] is True
        with Session(engine) as fresh:
            fc_restored = fresh.get(FreightCheck, seeded["fc_diff"])
            assert fc_restored is not None
            assert to_amount_minor(fc_restored.billed_amount) == 2_500_000
            assert fc_restored.billed_currency == "CNY"
            assert fc_restored.version == 3
            undo_row = fresh.get(AgentUndo, UUID(undo_update_id))
            assert undo_row is not None
            assert undo_row.undone_at is not None

        #    (c) 合法双仓用户撤销新建 -> 删除新建 FreightCheck
        undo_crt = client.post(
            f"/api/v1/agent/suggestions/{undo_create_id}/undo",
            headers={"Idempotency-Key": "frt-undo-crt-1"},
        )
        assert undo_crt.status_code == 200, undo_crt.text
        assert undo_crt.json()["undone"] is True
        with Session(engine) as fresh:
            assert fresh.get(FreightCheck, created_fc_id) is None

        # 3. 范围外已有运单投射 -> 403 DATA_SCOPE_DENIED
        oob_proj_batch = _create_bill_batch(
            [
                {
                    "shipmentId": str(seeded["ship_oob_dest"]),
                    "billed": {"amountMinor": 500000, "currency": "CNY"},
                }
            ],
            human.user_id,
        )
        oob_proj_resp = client.post(
            f"/api/v1/ingest/batches/{oob_proj_batch}/project",
            headers={"Idempotency-Key": "frt-proj-oob-1"},
        )
        assert oob_proj_resp.status_code == 403
        assert oob_proj_resp.json()["code"] == "DATA_SCOPE_DENIED"

        # 4. 无匹配同币种运价卡 (USD) -> expected 回退 0.0000 USD; 已关闭核对单拒绝投射与撤销
        usd_batch = _create_bill_batch(
            [
                {
                    "shipmentId": str(seeded["ship_in_nobill"]),
                    "billed": {"amountMinor": 750000, "currency": "USD"},
                }
            ],
            human.user_id,
        )
        usd_resp = client.post(
            f"/api/v1/ingest/batches/{usd_batch}/project",
            headers={"Idempotency-Key": "frt-proj-usd-0"},
        )
        assert usd_resp.status_code == 200, usd_resp.text
        usd_undo_id = usd_resp.json()["items"][0]["result"]["undoId"]
        with Session(engine) as fresh:
            usd_fc = fresh.scalar(
                select(FreightCheck).where(FreightCheck.shipment_id == seeded["ship_in_nobill"])
            )
            assert usd_fc is not None
            assert to_amount_minor(usd_fc.expected_amount) == 0
            assert usd_fc.expected_currency == "USD"
            assert to_amount_minor(usd_fc.billed_amount) == 750_000
            assert usd_fc.billed_currency == "USD"
            usd_fc_id = usd_fc.id

        # 先提交审批(使 status 变为 disputed) -> 再撤销或二次投射均报 409
        _switch_principal(client, monkeypatch, human)
        sub_usd = client.post(
            f"/api/v1/logistics/fee-checks/{usd_fc_id}/submit",
            headers={"Idempotency-Key": "frt-sub-usd-1"},
            json={"expectedVersion": 1},
        )
        assert sub_usd.status_code == 200, sub_usd.text
        assert sub_usd.json()["status"] == "disputed"

        undo_closed = client.post(
            f"/api/v1/agent/suggestions/{usd_undo_id}/undo",
            headers={"Idempotency-Key": "frt-undo-closed-1"},
        )
        assert undo_closed.status_code == 409

        reproject_closed = _create_bill_batch(
            [
                {
                    "shipmentId": str(seeded["ship_in_nobill"]),
                    "billed": {"amountMinor": 760000, "currency": "USD"},
                }
            ],
            human.user_id,
        )
        assert (
            client.post(
                f"/api/v1/ingest/batches/{reproject_closed}/project",
                headers={"Idempotency-Key": "frt-reproj-closed-1"},
            ).status_code
            == 409
        )

        # 5. 权限收回后投射 -> 404
        with Session(engine, expire_on_commit=False) as session, session.begin():
            session.add(
                IamPermissionOverride(
                    user_id=human.user_id,
                    permission="shipment:write",
                    effect="deny",
                    reason="revoke shipment:write",
                    data_scopes=[],
                    created_at=datetime.now(UTC),
                )
            )
        no_perm_batch = _create_bill_batch(
            [
                {
                    "shipmentId": str(seeded["ship_in_matched"]),
                    "billed": {"amountMinor": 1000000, "currency": "CNY"},
                }
            ],
            human.user_id,
        )
        assert (
            client.post(
                f"/api/v1/ingest/batches/{no_perm_batch}/project",
                headers={"Idempotency-Key": "frt-proj-noperm-1"},
            ).status_code
            == 404
        )

    engine.dispose()


def test_freight_submit_idempotency_isolation_revocation_and_audit(
    api_database: str, monkeypatch: Any
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_freight_env(engine)

    user1 = _make_user(
        engine,
        f"frt-idem-u1-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:write"),
        warehouse_ids=[seeded["wh_origin"], seeded["wh_dest"]],
    )
    user2 = _make_user(
        engine,
        f"frt-idem-u2-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:write"),
        warehouse_ids=[seeded["wh_origin"], seeded["wh_dest"]],
    )
    agent1 = replace(
        user1,
        actor_type=ActorType.AGENT,
        agent_id="freight-idem-agent",
        on_behalf_of=user1.user_id,
        channel="mcp",
        run_id="run-frt-idem",
    )

    body_1 = {"expectedVersion": 1, "reason": "自动核对通过"}
    with TestClient(app) as client:
        _switch_principal(client, monkeypatch, agent1)
        r1 = client.post(
            f"/api/v1/logistics/fee-checks/{seeded['fc_matched']}/submit",
            headers={"Idempotency-Key": "frt-idem-key", "X-Request-ID": "req-frt-idem-1"},
            json=body_1,
        )
        assert r1.status_code == 200, r1.text
        assert r1.json()["applied"] is False

        # 同人同键同体回放
        r1_replay = client.post(
            f"/api/v1/logistics/fee-checks/{seeded['fc_matched']}/submit",
            headers={"Idempotency-Key": "frt-idem-key"},
            json=body_1,
        )
        assert r1_replay.status_code == 200
        assert r1_replay.json() == r1.json()

        # 同键不同体 -> 409 IDEMPOTENCY_CONFLICT
        r1_mismatch = client.post(
            f"/api/v1/logistics/fee-checks/{seeded['fc_matched']}/submit",
            headers={"Idempotency-Key": "frt-idem-key"},
            json={"expectedVersion": 1, "reason": "篡改原因"},
        )
        assert r1_mismatch.status_code == 409
        assert r1_mismatch.json()["code"] == "IDEMPOTENCY_CONFLICT"

        # 他人同键隔离: user2 看不到 agent1 回放, 独立生成自己的审批或生效
        _switch_principal(client, monkeypatch, user2)
        r2 = client.post(
            f"/api/v1/logistics/fee-checks/{seeded['fc_matched']}/submit",
            headers={"Idempotency-Key": "frt-idem-key", "X-Request-ID": "req-frt-idem-u2"},
            json=body_1,
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["applied"] is True
        assert r2.json()["status"] == "matched"
        assert r2.json()["version"] == 2

        # 撤回 agent1(user1) 单侧 UserWarehouseGrant 后同键回放 -> 403 DATA_SCOPE_DENIED
        _switch_principal(client, monkeypatch, agent1)
        with Session(engine, expire_on_commit=False) as session, session.begin():
            dest_grant = session.scalar(
                select(UserWarehouseGrant).where(
                    UserWarehouseGrant.user_id == user1.user_id,
                    UserWarehouseGrant.warehouse_id == seeded["wh_dest"],
                )
            )
            assert dest_grant is not None
            session.delete(dest_grant)

        revoked_scope = client.post(
            f"/api/v1/logistics/fee-checks/{seeded['fc_matched']}/submit",
            headers={"Idempotency-Key": "frt-idem-key"},
            json=body_1,
        )
        assert revoked_scope.status_code == 403
        assert revoked_scope.json()["code"] == "DATA_SCOPE_DENIED"

        # 撤回功能权限点后同键回放 -> 404
        with Session(engine, expire_on_commit=False) as session, session.begin():
            session.add(
                IamPermissionOverride(
                    user_id=user1.user_id,
                    permission="shipment:write",
                    effect="deny",
                    reason="revoke permission for freight idempotency test",
                    data_scopes=[],
                    created_at=datetime.now(UTC),
                )
            )
        revoked_perm = client.post(
            f"/api/v1/logistics/fee-checks/{seeded['fc_matched']}/submit",
            headers={"Idempotency-Key": "frt-idem-key"},
            json=body_1,
        )
        assert revoked_perm.status_code == 404

        # 全新 Session 核验 AuditLog 与 Approval
        with Session(engine) as fresh:
            audit_agent = fresh.scalar(
                select(AuditLog).where(
                    AuditLog.target_type == "FreightCheck",
                    AuditLog.action == "FreightCheck.submit",
                    AuditLog.request_id == "req-frt-idem-1",
                )
            )
            assert audit_agent is not None
            assert audit_agent.actor_type == "agent"
            assert audit_agent.on_behalf_of == str(user1.user_id)

            audit_human = fresh.scalar(
                select(AuditLog).where(
                    AuditLog.target_type == "FreightCheck",
                    AuditLog.action == "FreightCheck.submit",
                    AuditLog.request_id == "req-frt-idem-u2",
                )
            )
            assert audit_human is not None
            assert audit_human.actor_type == "human"
            assert audit_human.on_behalf_of is None
            assert fresh.scalar(select(func.count()).select_from(Approval)) >= 1

    engine.dispose()
